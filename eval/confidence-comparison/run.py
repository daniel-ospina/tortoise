#!/usr/bin/env python3
"""On-demand eval for the confidence comparison — #14923. **NOT a CI test.**

Run it by hand when the arithmetic, the posteriors, or the decision rule change:

    uv run python eval/confidence-comparison/run.py
    uv run python eval/confidence-comparison/run.py --show-legacy   # + the old recipes' failures

It is deliberately NOT named ``test_*.py`` and is NOT declared in
``config/ci-surfaces.yml``: an arithmetic that runs once per decision line does not
need to gate every commit, and a per-commit gate on it would be re-run for changes
that cannot touch it. What it needs is a way to be re-run when the maths changes,
with answers that do not come from the maths.

WHY THIS FILE EXISTS AT ALL
---------------------------
``docs/architecture/SUPPORT-DRIFT.md`` §4.2's ``P(B>A)`` recipe was reviewed
AFTER it merged and found scaled by the quadrature weight sum. It reached ``main``
because no artifact existed whose job was to ask "does this computation produce the
right answer?". A unit test pinning ``0.917302`` would not have caught it either: it
would have been written from the same misunderstanding.

THE GUARD AGAINST A FAKE EVAL
-----------------------------
Every expected value below is derived INDEPENDENTLY of
``tortoise.confidence_comparison``. The derivation classes, strongest first:

  analytic-exact-sum     A closed-form finite sum for integer parameters, evaluated
                         in ``fractions.Fraction`` arithmetic — exact rationals, no
                         floating point, no quadrature, no scipy.
                         P(B>A) = 1/B(a_b,b_b) * sum_j C(n,j) B(a_b+j, b_b+n-j),
                         n = a_A+b_A-1, j over [a_A, a_A+b_A), where A's regularised
                         incomplete beta is expanded as
                         I_x(a,b) = sum_j C(a+b-1,j) x^j (1-x)^(a+b-1-j).
  analytic-symmetry      Exactly 1/2 by symmetry: two identical beliefs, and the
                         coupled joint with identical marginals and a symmetric
                         potential.
  analytic-closed-form   A pair whose integral collapses: e.g. a uniform baseline
                         gives P = E[candidate] = a/(a+b) directly.
  analytic-beta-moment   A value that reduces to a closed-form Beta moment, e.g.
                         the baseline having a lower support bound, or a ratio of
                         complete beta functions — no quadrature, no special-function
                         sum.
  normal-approximation   For large alpha+beta both beliefs are near-normal, so
                         P ~ Phi((mu_b-mu_a)/sqrt(sd_a^2+sd_b^2)) — a derivation that
                         shares no code with the quadrature.
  independent-quadrature scipy's adaptive ``quad`` with the Beta kernel as an
                         explicit weight — a different algorithm at a different
                         order. It is CALIBRATED in this eval: the
                         ``reference-calibration`` scenario checks it reproduces an
                         exact-sum value to 1e-15, so it is licensed for the
                         non-integer pairs where no exact form exists.
  brute-force-2d         Independent 2-D ``dblquad`` of the coupled joint.
  double-exponential     A tanh-sinh (double-exponential) rule on the transformed
                         integral — a different quadrature family from both the
                         Gauss-Jacobi grid under test and ``quad``, with its own
                         convergence behaviour. It is CALIBRATED in this eval like
                         ``independent-quadrature``: a ``reference-calibration`` row
                         pins it against an exact-sum value, which is what licenses
                         it for the pairs that have no closed form.
  metamorphic-identity   A relation that must hold whatever the value is:
                         coupling->0 reproduces the independent form; and
                         P(B>A)+P(A>B) = 1.
  documented-contract    Not a numeric reference but a CONTRACT the module states
                         and must keep: a refusal where no answer is certified, a
                         floor on the caller's cap, a refusal cause that names the
                         real cause, an orientation-agreement check, or the label
                         following the form the caller selected. Its ``expected``
                         is the documented behaviour, not a probability.

A scenario with no derivation class is NOT COUNTED (and the eval fails if one
appears). Agreement with another implementation is supporting evidence only: two
implementations can share a bug, so every value-bearing class above is anchored on
something that is not another quadrature.

The ``--show-legacy`` flag runs the historic recipes against the SAME expectations.
Those three are the old recipes, never a source of an expected value.
"""
from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import numpy as np
from scipy.integrate import dblquad, quad
from scipy.special import beta as beta_fn
from scipy.special import betainc, betaln

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))

from tortoise.confidence_comparison import (
    SuperiorityUnverifiable,
    coupled_probability_of_superiority,
    leader_credible,
    probability_of_superiority,
)

# ─────────────────────────────────────────────────────────────────────────────
# Independent references. None of these may import the system under test.
# ─────────────────────────────────────────────────────────────────────────────


def exact_sum(candidate: tuple[int, int], baseline: tuple[int, int]) -> float:
    """``P(candidate > baseline)`` for INTEGER parameters, exactly.

    ``Fraction`` arithmetic throughout: this is a closed form, not an estimate.
    """
    a_b, b_b = candidate
    a_a, b_a = baseline
    n = a_a + b_a - 1
    total = Fraction(0)
    for j in range(a_a, a_a + b_a):
        p, q = j, n - j
        beta_j = Fraction(
            math.factorial(a_b + p - 1) * math.factorial(b_b + q - 1),
            math.factorial(a_b + b_b + p + q - 1),
        )
        total += Fraction(math.comb(n, j)) * beta_j
    denom = Fraction(
        math.factorial(a_b - 1) * math.factorial(b_b - 1),
        math.factorial(a_b + b_b - 1),
    )
    return float(total / denom)


def quad_reference(candidate: tuple[float, float], baseline: tuple[float, float]) -> float:
    """Adaptive quadrature with the CANDIDATE kernel as an explicit weight.

    ``P(candidate > baseline) = INTEGRAL f_candidate(x) F_baseline(x) dx``, so the
    adaptive rule carries the CANDIDATE's kernel in ``wvar`` and the integrand is
    the BASELINE's CDF. (Getting that pair backwards returns the complement — this
    function did exactly that on the first run, and ``reference-calibration``
    caught it: 0.1515 where the exact rational is 0.8485. That is the calibration
    scenario earning its place.)

    Calibrated in-eval by ``reference-calibration`` against an exact rational value.
    """
    a_c, b_c = candidate
    a_b, b_b = baseline
    value, _ = quad(
        lambda t: betainc(a_b, b_b, t),
        0.0,
        1.0,
        weight="alg",
        wvar=(a_c - 1.0, b_c - 1.0),
        epsabs=1e-15,
        epsrel=1e-14,
        limit=800,
    )
    return value / beta_fn(a_c, b_c)


def normal_approximation(candidate, baseline) -> float:
    """``Phi((mu_c - mu_b) / sqrt(sd_c^2 + sd_b^2))`` — valid as alpha+beta grows."""

    def moments(ab):
        a, b = ab
        s = a + b
        mu = a / s
        var = a * b / (s * s * (s + 1.0))
        return mu, var

    mu_c, var_c = moments(candidate)
    mu_b, var_b = moments(baseline)
    z = (mu_c - mu_b) / math.sqrt(var_c + var_b)
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def coupled_reference(candidate, baseline, coupling: float = 8.0) -> float:
    """Independent 2-D ``dblquad`` of the coupled joint, normalised by its own Z."""
    a_c, b_c = candidate
    a_b, b_b = baseline

    def joint(cb, ca):
        return (
            ca ** (a_b - 1.0)
            * (1.0 - ca) ** (b_b - 1.0)
            / beta_fn(a_b, b_b)
            * (cb ** (a_c - 1.0) * (1.0 - cb) ** (b_c - 1.0) / beta_fn(a_c, b_c))
            * math.exp(-coupling * ca * cb)
        )

    z, _ = dblquad(joint, 0.0, 1.0, lambda _: 0.0, lambda _: 1.0, epsabs=1e-13)
    num, _ = dblquad(joint, 0.0, 1.0, lambda x: x, lambda _: 1.0, epsabs=1e-13)
    return num / z


def beta_moment_reference(candidate, baseline) -> float:
    """``P(candidate > baseline)`` in CLOSED FORM when the baseline is ``Beta(A, 1)``.

    ``Beta(A,1)`` has ``F(x) = x**A``, so the probability is a raw moment of the
    candidate:

        P = E[X**A] = B(a_c + A, b_c) / B(a_c, b_c)

    Exact for ANY candidate parameters — including the endpoint-singular ones
    (``a_c`` or ``b_c`` below 1) that double-precision quadrature struggles with, and
    for arbitrarily large ``A``. Carries no quadrature at all.
    """
    a_c, b_c = candidate
    a_b, b_b = baseline
    if b_b != 1.0:
        raise ValueError("beta_moment_reference requires a baseline with beta == 1")
    return math.exp(float(betaln(a_c + a_b, b_c)) - float(betaln(a_c, b_c)))


def double_exponential_reference(
    candidate, baseline, h: float = 0.005, span: float = 12.0
) -> float:
    """Double-exponential (tanh-sinh) quadrature of the same integral — an independent rule.

    ``x = (1 + tanh((pi/2) sinh t)) / 2`` maps ``t in (-inf, inf)`` onto ``(0, 1)`` and
    collapses both endpoint singularities at once, so this rule converges on
    integrands where a Gauss rule plateaus. It shares no machinery with the system
    under test (no Gauss-Jacobi nodes, no ``roots_jacobi``, no adaptive subdivision).

    Calibrated in-eval by `reference-calibration-de`, which makes it reproduce an
    exact rational value — a reference is only licensed to judge once it has been
    shown to agree with something already known.
    """
    a_c, b_c = candidate
    a_b, b_b = baseline
    t = np.arange(-span, span + h / 2.0, h)
    s = np.sinh((math.pi / 2.0) * t)
    x = 0.5 * (1.0 + np.tanh(s))
    jacobian = 0.5 * (math.pi / 2.0) * np.cosh((math.pi / 2.0) * t) / np.cosh(s) ** 2 * h
    # At the tails `cosh(s)**2` overflows to inf and the ratio is 0, which is the
    # correct weight; make that explicit instead of letting 0*inf become nan.
    jacobian = np.where(np.isfinite(jacobian), jacobian, 0.0)
    xs = np.clip(x, 1e-300, 1.0 - 1e-17)
    with np.errstate(divide="ignore", invalid="ignore"):
        log_density = (
            (a_c - 1.0) * np.log(xs)
            + (b_c - 1.0) * np.log1p(-xs)
            - float(betaln(a_c, b_c))
        )
    integrand = np.where(
        (x > 0.0) & (x < 1.0), np.exp(log_density) * betainc(a_b, b_b, xs), 0.0
    )
    return float(np.sum(integrand * jacobian))


# ─────────────────────────────────────────────────────────────────────────────
# Scenario model
# ─────────────────────────────────────────────────────────────────────────────

DERIVATION_CLASSES = (
    "analytic-exact-sum",
    "analytic-symmetry",
    "analytic-closed-form",
    "analytic-beta-moment",
    "normal-approximation",
    "independent-quadrature",
    "double-exponential",
    "brute-force-2d",
    "metamorphic-identity",
    "documented-contract",
)


@dataclass
class Scenario:
    """One check of desired behaviour.

    ``expected`` is the DERIVED value (or ``None`` for a metamorphic identity, which
    asserts a relation instead). ``derivation`` must name a class from
    ``DERIVATION_CLASSES`` and ``note`` must say how the number was obtained — a
    scenario missing either is not counted.
    """

    name: str
    candidate: tuple[float, float]
    baseline: tuple[float, float]
    expected: float | None
    derivation: str
    note: str
    tol: float = 1e-9
    coupled: bool = False
    coupling: float = 8.0
    identity: Callable[[], tuple[float, float, float]] | None = None
    bug_class_catcher: bool = False
    #: ``True`` when returning NO value is a correct outcome for this scenario. Used
    #: only where the pair is beyond what double-precision quadrature can certify: the
    #: assertion is then "agree with the reference, or refuse" — never "guess".
    may_refuse: bool = False
    #: ``True`` (the default) also asserts that `leader_credible` agrees with the derived
    #: value. Set ``False`` where the bar itself is undecidable — a value sitting exactly
    #: ON the bar (`0.9 >= 0.90`) is decided by the last bit of the computed probability,
    #: and no arithmetic can promise which way it falls — or where the pair is not a
    #: belief at all.
    #: ⛔ It applies to VALUE-BEARING rows ONLY, and that is enforced rather than assumed:
    #: an ``identity`` row has no derived value, so the gate below skips it whatever this
    #: flag says. Before that check existed the flag was silently inert on seven identity
    #: rows (`complement-identity`, `reference-calibration*`, `coupled-complement-identity`,
    #: …) which read as coverage and asserted nothing.
    label_check: bool = True


def _ident_coupling_to_independent(candidate, baseline, coupling=0.0, tol=1e-6):
    """coupling -> 0 makes the potential flat, so the coupled form IS the independent one."""
    coupled_value = coupled_probability_of_superiority(
        candidate, baseline, coupling=coupling
    )
    independent_value = probability_of_superiority(candidate, baseline)
    return coupled_value, independent_value, tol


def _ident_coupled_ceiling_cause() -> tuple[float, float, float]:
    """The coupled refusal must name the non-finite grid at its ONSET ORDER, with the real beta.

    ⛔ The cause has two halves and BOTH are asserted from the primary source, not from a typed
    string: the message must (a) name the inner rule rather than a convergence failure, and
    (b) name the ORDER at which `gauss_jacobi_01` actually stops returning finite weights for this
    beta — which is re-derived here from the rule itself, so a fabricated threshold reddens the
    row. The witness is a pair whose grid is finite at m <= 256 and non-finite from m = 512: the
    ceiling is ORDER-DEPENDENT, and a message that quotes one flat number is wrong for it.
    """
    beta = 900.0
    from tortoise.quadrature import gauss_jacobi_01

    onset = None
    for m in (32, 64, 128, 256, 512, 1024):
        _, w = gauss_jacobi_01(m, 1.0, beta)
        if not np.all(np.isfinite(w)):
            onset = m
            break
    try:
        coupled_probability_of_superiority(
            (300.0, beta), (1.0, 1030.0), coupling=0.0, strict=True
        )
    except SuperiorityUnverifiable as exc:
        reason = str(exc)
        names_the_grid = "INNER rule" in reason
        claims_non_convergence = "did not converge" in reason
        names_onset = onset is not None and f"m={onset}" in reason
        names_beta = f"beta is {beta:g}" in reason
        return (
            float(names_the_grid and not claims_non_convergence and names_onset and names_beta),
            1.0,
            0.0,
        )
    # Answered, or raised something else: the contract under test did not hold.
    return 0.0, 1.0, 0.0


def _ident_independent_unusable_cause() -> tuple[float, float, float]:
    """The INDEPENDENT refusal must name the UNUSABLE orientation, its survivor, and its order.

    ⛔ The three refusal causes are not interchangeable, and this is the row that says so for the
    independent form — its coupled counterpart has had one (`coupled-refusal-cause-is-the-grid-not-
    convergence`), while this form's whole `unusable` branch could be DELETED, or its survivor read
    off the WRONG orientation, with the eval left green, because every other row asserts only
    `... is None` and both the right and the reverted cause still return `None`.

    Nothing here is a typed expectation. Three facts are re-derived from the primary source and all
    three must appear: (a) `_probability_weights` at `MIN_NODES` refuses the CANDIDATE orientation
    and admits the baseline one, so the cause really is a property of the belief and no cap can
    help; (b) `_refine`'s own return for the SURVIVING orientation fixes the `n` the message must
    quote — the failure this branch's own comment warns is "plausible and false" is reporting the
    other orientation's `n`, and for this pair the two differ (64 vs 512); and (c) the message must
    NOT fall back on the convergence or endpoint-singularity text, which would send a caller to
    raise a cap that cannot help.
    """
    from tortoise.confidence_comparison import (
        DEFAULT_TOL,
        MAX_NODES,
        MIN_NODES,
        _probability_weights,
        _refine,
    )

    candidate, baseline = (100000.0, 1.0), (1.0, 1.0)
    candidate_unusable = _probability_weights(MIN_NODES, *candidate) is None
    baseline_usable = _probability_weights(MIN_NODES, *baseline) is not None
    survivor_n = _refine(baseline, candidate, tol=DEFAULT_TOL, max_nodes=MAX_NODES)[1]
    try:
        probability_of_superiority(candidate, baseline, strict=True)
    except SuperiorityUnverifiable as exc:
        reason = str(exc)
        return (
            float(
                candidate_unusable
                and baseline_usable
                and "UNUSABLE" in reason
                and "candidate-weighted" in reason
                and f"n={survivor_n}" in reason
                # The survivor's CAUSE and the ORIENTATION NAMES are asserted too: without
                # these two, reading `survivor_cause` off the wrong orientation (which swaps
                # `resolution` for `cap`, i.e. "unresolved" for the truth) or naming the
                # WRONG orientation as unusable both leave every row green — measured, both
                # mutants passed this row before these two conditions were added.
                and "RESOLUTION" in reason
                and "baseline-weighted" not in reason
                and "alpha+beta" in reason
                and f"tol={DEFAULT_TOL:g}" in reason
                and "not resolved" not in reason
                and "did not converge" not in reason
                and "below 1" not in reason
            ),
            1.0,
            0.0,
        )
    # Answered, or raised something else: the contract under test did not hold.
    return 0.0, 1.0, 0.0


def _ident_top_resolution_rule() -> tuple[float, float, float]:
    """A saturated plateau at `1.0` is REFUSED unless the other orientation confirms a zero.

    ⛔ This is the class the PR exists for, found in the PR: the resolution rule was applied
    only at the BOTTOM of the range, and a plateau at exactly `1.0` moves by ZERO, so it
    satisfies the convergence test trivially. With the other orientation unusable there was no
    cross-check, and the module returned a confident wrong number:

        P((0.05,0.5), Beta(1, 3e6))  -> 0.9999999999999999
        closed form 1 - B(a,b+B)/B(a,b) -> 0.567442593472091      (error 4.3e-01)
        leader_credible(..., 0.90)   -> True   where the truth is False

    The 968-pair grid cannot see it: its baselines are `Beta(A,1)`, the mirror family whose
    plateau lands near `0` and is therefore caught. Asserts BOTH directions by identity, so a
    guard that refuses everything (including legitimate certainties) reddens it too.
    """
    held = 0.0
    saturated = probability_of_superiority((0.05, 0.5), (1.0, 3e6))
    held += 1.0 if saturated is None else 0.0
    held += 1.0 if leader_credible((0.05, 0.5), (1.0, 3e6)) is None else 0.0
    legitimate = probability_of_superiority((200.0, 1.0), (1.0, 200.0))
    held += 1.0 if legitimate is not None and abs(legitimate - 1.0) <= 1e-9 else 0.0
    return held, 3.0, 0.0


def _ident_independent_both_unusable_cause() -> tuple[float, float, float]:
    """The BOTH-unusable arm must say "neither", not fall through to a survivor claim.

    ⛔ `_estimate`'s `unusable` branch has TWO messages, and the first row written for it
    (`independent-refusal-cause-is-the-unusable-grid`) is hardcoded to a one-unusable pair, so the
    `len(unusable) == 2` arm was pinned by nothing: mutating that test to `if False:` left the eval
    FULLY GREEN, while the fall-through emitted "the candidate-weighted orientation is UNUSABLE …
    and the other orientation was still moving when the cap ran out … the integrand is genuinely
    unresolved" — a convergence claim about an orientation that never had a finite grid at all, and
    exactly the "raise a cap that cannot help" misdirection this branch exists to prevent.

    Both sides are re-derived from `_probability_weights` at `MIN_NODES` rather than assumed, and the
    survivor clause is forbidden outright: a message that mentions "the other orientation" is the
    fall-through, not this arm.
    """
    from tortoise.confidence_comparison import MIN_NODES, _probability_weights

    candidate, baseline = (100000.0, 1.0), (200000.0, 1.0)
    both_unusable = (
        _probability_weights(MIN_NODES, *candidate) is None
        and _probability_weights(MIN_NODES, *baseline) is None
    )
    try:
        probability_of_superiority(candidate, baseline, strict=True)
    except SuperiorityUnverifiable as exc:
        reason = str(exc)
        return (
            float(
                both_unusable
                and "neither orientation is USABLE" in reason
                and "the other orientation" not in reason
                and "alpha+beta" in reason
            ),
            1.0,
            0.0,
        )
    # Answered, or raised something else: the contract under test did not hold.
    return 0.0, 1.0, 0.0


def _ident_noise_floor_cause() -> tuple[float, float, float]:
    """The noise-floor refusal NAMES its own cause, and a looser ``tol`` answers the pair.

    Asserts by identity (1.0 = held, 0.0 = not held) so a wrong message or a lost answer
    reddens the row rather than passing a tolerance. The exact value comes from a uniform
    baseline: ``P = E[candidate] = 0.05/0.55``.
    """
    held = 0.0
    try:
        probability_of_superiority((0.05, 0.5), (1.0, 1.0), strict=True)
    except SuperiorityUnverifiable as exc:
        message = str(exc)
        # Both halves: it must name the noise floor, and must NOT blame the integrand.
        held += 1.0 if "noise floor" in message else 0.0
        held += 1.0 if "not resolved" not in message else 0.0
    else:
        return 0.0, 1.0, 0.0
    looser = probability_of_superiority((0.05, 0.5), (1.0, 1.0), tol=1e-10)
    exact = 0.05 / 0.55
    held += 1.0 if looser is not None and abs(looser - exact) <= 1e-8 else 0.0
    # ⛔ A FOURTH half: the band must be RELATIVE, or the cause is certified for estimates that
    # DISAGREE. This half exists because the relative-band fix shipped with NO row — mutating
    # `scale` back to the absolute `max(1.0, |v|)` left every row GREEN while `(0.05,600)` vs
    # `(1.5,1)` (truth `3.1039675055e-06`) was told its estimates "agree to within 1e-07
    # relative" when they span `3.070409e-06 .. 3.103882e-06`, i.e. `1.08e-02` relative. An
    # absolute band cannot see that, so this pair reddens the moment the band regresses.
    try:
        probability_of_superiority((0.05, 600.0), (1.5, 1.0), strict=True)
    except SuperiorityUnverifiable as exc:
        held += 1.0 if "noise floor" not in str(exc) else 0.0
    else:
        return 0.0, 1.0, 0.0
    return held, 4.0, 0.0


def _ident_complement(candidate, baseline, tol=1e-9):
    """Complementarity on the ANSWERED path, REFUSAL SYMMETRY on the refused one.

    ⛔ The refusal half is not decoration: `forward + reverse` raised a `TypeError` when BOTH
    orientations refused, so the row aborted the whole eval without naming a scenario — and
    the note claimed a symmetry the code could not report at all. A pair must be answered in
    BOTH orientations or in NEITHER; a one-sided answer is the mixed path, which the module's
    own rows pin separately.
    """
    forward = probability_of_superiority(candidate, baseline)
    reverse = probability_of_superiority(baseline, candidate)
    if forward is None or reverse is None:
        return float(forward is None and reverse is None), 1.0, 0.0
    return forward + reverse, 1.0, tol


def _ident_rejects_bad_coupling() -> tuple[float, float, float]:
    """``coupling`` must be finite and ``>= 0`` on the coupled path.

    ⛔ Disabling that guard reddened none of the eval rows and silently SCORED a negative
    NAND weight — measured, ``coupling=-8.0`` returned ``0.9027225147367491`` where the
    contract requires a raise. A negative ``phi_nand`` weight is not a stronger contradiction,
    it is a different model, so a silent number here is the failure class this module refuses
    everywhere else.

    ⛔ Three shapes, not one: a guard that checks only ``coupling < 0`` lets ``nan`` through
    (``nan < 0`` is False), and ``inf`` is not a coupling either.
    """
    rejected = 0
    shapes = [(-8.0,), (math.nan,), (math.inf,)]
    for (coupling,) in shapes:
        try:
            coupled_probability_of_superiority(
                (8.1, 1.9), (5.4, 4.6), coupling=coupling
            )
        except ValueError:
            rejected += 1
    return float(rejected), float(len(shapes)), 0.0


def _ident_rejects_non_beta() -> tuple[float, float, float]:
    """``_validate`` must reject a non-Beta pair on EITHER side, on either parameter.

    ⛔ Eight shapes, not one: a guard that checks only ``alpha``, or only the candidate,
    passes a single-shape row while leaving the other half of the contract unasserted —
    the same "a guard no row can redden" class this file keeps having to close.

    ⛔ The last two are IDENTICAL on both sides, and they are the shapes that make this
    row redden DELETION of the guard rather than only a wrong exception type. Without
    them the mutation "delete ``_validate``" left all 37 rows green: `roots_jacobi`
    raises for a non-positive parameter by itself, so the six one-sided shapes were
    satisfied by scipy's own ``ValueError``. But an IDENTICAL pair is short-circuited to
    ``0.5`` before any grid is built, so the guard is the only thing standing between an
    unrankable option and a confident coin flip — measured with `_validate` deleted in
    memory: ``P((0,3),(0,3))`` and ``P((inf,3),(inf,3))`` both returned ``0.5``.
    """
    shapes = [
        ((0.0, 3.0), (2.0, 3.0)),  # candidate alpha
        ((2.0, 0.0), (2.0, 3.0)),  # candidate beta
        ((2.0, -1.0), (2.0, 3.0)),  # candidate beta, negative
        ((2.0, 3.0), (0.0, 3.0)),  # baseline alpha
        ((2.0, 3.0), (2.0, 0.0)),  # baseline beta
        ((2.0, 3.0), (2.0, -1.0)),  # baseline beta, negative
        ((0.0, 3.0), (0.0, 3.0)),  # IDENTICAL and unrankable — no grid, so no scipy raise
        ((math.inf, 3.0), (math.inf, 3.0)),  # identical and non-finite, same trap
    ]
    rejected = 0
    for candidate, baseline in shapes:
        try:
            probability_of_superiority(candidate, baseline)
        except ValueError:
            rejected += 1
    return float(rejected), float(len(shapes)), 0.0


def _ident_cap_floor_both_ways() -> tuple[float, float, float]:
    """The refinement caps must REFUSE an unsatisfiable budget and ACCEPT a satisfiable one.

    ⛔ **Both directions**, because the guard's first version was a FALSE BLOCK: it
    demanded `MIN_NODES * 2**MIN_REFINEMENTS` (64) while the doubling CLAMPS, so the
    true minimum is `MIN_NODES * 2**(MIN_REFINEMENTS-1) + 1` (33) — every legitimate
    cap in 33..63 was rejected, and the commit that added the guard cited
    `max_nodes=33` as its OWN evidence for the bug it was fixing. A row asserting
    only the rejection passes on that broken guard.

    The same clamp is why the floor must be one past the third grid: a cap INSIDE the
    doubling sequence makes the loop compare a grid with itself and report a vacuous
    convergence (measured: `max_nodes=48` "converges" on the coupled fixture).
    """
    fixture = ((8.1, 1.9), (5.4, 4.6))
    checks = (  # (callable, kwargs, must_raise)
        (probability_of_superiority, {"max_nodes": 32}, True),
        (probability_of_superiority, {"max_nodes": 33}, False),
        (coupled_probability_of_superiority, {"max_nodes": 64}, True),
        (coupled_probability_of_superiority, {"max_nodes": 65}, False),
        (coupled_probability_of_superiority, {"max_inner": 128}, True),
        (coupled_probability_of_superiority, {"max_inner": 129}, False),
    )
    agreed = 0
    for fn, kwargs, must_raise in checks:
        try:
            value = fn(fixture[0], fixture[1], **kwargs)
            if not must_raise and isinstance(value, float):
                agreed += 1
        except ValueError:
            if must_raise:
                agreed += 1
    return float(agreed), float(len(checks)), 0.0


def _ident_identity_precedes_cap() -> tuple[float, float, float]:
    """The symmetry identity answers BEFORE either form's cap guard — and the caps still fire.

    ⛔ A certainty is not a budget question. An identical-belief pair is `0.5` by symmetry, and
    both forms' comments state the rule: *"an identity needs no grid, so no node budget can make
    it unanswerable"* (independent) / *"a grid must not get a vote on it"* (coupled). The
    coupled form nevertheless guarded its caps FIRST, so `((1,1),(1,1), max_nodes=1)` raised
    `ValueError` on a certainty the independent form answered `0.5` for at `max_nodes=0` — a
    FALSE BLOCK, and a divergence between two forms whose docstring states the identical-beliefs
    anchor unconditionally.

    ⛔ BOTH halves are asserted. A row checking only the exemption would stay green if someone
    deleted the cap guards outright, and a row using only the symmetric pair would pass on a
    guard that had been moved rather than kept.
    """
    pair = ((1.0, 1.0), (1.0, 1.0))
    exempt = (
        (probability_of_superiority, {"max_nodes": 0}),
        (probability_of_superiority, {"max_nodes": 1}),
        (coupled_probability_of_superiority, {"max_nodes": 1}),
        (coupled_probability_of_superiority, {"max_inner": 1}),
    )
    # A NON-identical pair must still hit the same caps: the exemption is about the identity,
    # never about the budget.
    fixture = ((8.1, 1.9), (5.4, 4.6))
    capped = (
        (probability_of_superiority, {"max_nodes": 32}),
        (coupled_probability_of_superiority, {"max_nodes": 64}),
        (coupled_probability_of_superiority, {"max_inner": 128}),
    )
    agreed = 0
    for fn, kwargs in exempt:
        try:
            value = fn(*pair, **kwargs)
        except Exception:  # a raise here is the defect this row exists to catch
            continue
        if isinstance(value, float) and value == 0.5:
            agreed += 1
    for fn, kwargs in capped:
        try:
            fn(fixture[0], fixture[1], **kwargs)
        except ValueError:
            agreed += 1
    return float(agreed), float(len(exempt) + len(capped)), 0.0


def _ident_bar_policy(candidate, baseline) -> tuple[float, float, float]:
    """``leader_credible`` must honour the CALLER's bar, not a baked-in one.

    The pair's value is ~0.9173 — far enough from either bar that no ulp can decide
    the answer — so this asserts the POLICY rather than the float. A mutant that
    ignores ``bar``, hardcodes it, or inverts ``>=`` into ``<`` reddens it; the eval
    previously passed no ``bar`` at all, so none of those were visible.

    ⛔ The exact-equality case (``P == bar``) is deliberately NOT asserted: the pair
    tuned to the bar computes ``0.8999999999999988``, and which side of ``0.90`` that
    falls on is the last bit of the quadrature rather than a claim about policy. What
    is asserted here is that the label MOVES with the caller's bar.
    """
    honoured = int(leader_credible(candidate, baseline, bar=0.91) is True)
    honoured += int(leader_credible(candidate, baseline, bar=0.92) is False)
    return float(honoured), 2.0, 0.0


SCENARIOS: list[Scenario] = [
    # ── the shapes that break naive implementations ──────────────────────────
    Scenario(
        name="identical-options-extreme-skew",
        candidate=(9.0, 1.5),
        baseline=(9.0, 1.5),
        expected=0.5,
        derivation="analytic-symmetry",
        note="two identical beliefs: P(X>X) = 1/2 exactly, because P(X=X) = 0. No integration needed.",
        tol=1e-9,
        bug_class_catcher=True,
    ),
    Scenario(
        name="identical-options-overflowing-weights",
        candidate=(1500.0, 1.0),
        baseline=(1500.0, 1.0),
        expected=0.5,
        derivation="analytic-symmetry",
        note=(
            "the same identity in the regime where the raw weights are themselves `inf` "
            "(2**1499/1500 = 1.17e448). Trap (iv)'s grid check marks the orientation "
            "unusable, and with BOTH sides unusable the estimator used to answer `None` "
            "— 'cannot tell' for a certainty that is exactly one half. The symmetry "
            "short-circuit answers it before any weights are built; a grid must never "
            "get a vote on an identity."
        ),
        tol=0.0,
        bug_class_catcher=True,
    ),
    Scenario(
        name="identical-options-uniform",
        candidate=(1.0, 1.0),
        baseline=(1.0, 1.0),
        expected=0.5,
        derivation="analytic-symmetry",
        note="identical Beta(1,1): 1/2 by symmetry; also the alpha+beta=2 boundary case.",
        tol=1e-12,
    ),
    Scenario(
        name="degenerate-zero-evidence-pair",
        candidate=(0.01, 0.01),
        baseline=(0.01, 0.01),
        expected=0.5,
        derivation="analytic-symmetry",
        note="the smallest pair moments_to_beta can emit (0.01 clamp), identical on both sides: 1/2 by symmetry.",
        tol=1e-6,
    ),
    Scenario(
        name="one-option-near-certain",
        candidate=(200.0, 1.0),
        baseline=(1.0, 200.0),
        expected=exact_sum((200, 1), (1, 200)),
        derivation="analytic-exact-sum",
        note="integer parameters, so the closed-form finite sum gives an exact rational (P is 1 minus ~1e-120).",
        tol=1e-12,
    ),
    Scenario(
        name="one-option-near-certain-reversed",
        candidate=(1.0, 200.0),
        baseline=(200.0, 1.0),
        expected=exact_sum((1, 200), (200, 1)),
        derivation="analytic-exact-sum",
        note=(
            "the same pair with the roles swapped — the low-probability side of the exact "
            "rational. ⛔ This value is ~1e-119, far below the estimator's resolution, so the "
            "module REFUSES it rather than reporting a sub-resolution number: `tol` is the "
            "resolution of the instrument. This row PERMITS that refusal (`may_refuse`) and "
            "is not by itself a guard on it — an absolute comparison at `1e-15` against an "
            "expected `~1e-120` cannot separate a refusal from a returned `0.0`. The "
            "refusal itself is asserted by `resolution-limit-refused-on-mixed-path` below."
        ),
        tol=1e-15,
        may_refuse=True,
    ),
    Scenario(
        name="extreme-skew-mid-mean",
        candidate=(0.7, 3.0),
        baseline=(12.0, 1.2),
        expected=quad_reference((0.7, 3.0), (12.0, 1.2)),
        derivation="independent-quadrature",
        note="non-integer and steep at one endpoint: adaptive quad with the Beta kernel as an explicit weight; the method is calibrated by `reference-calibration`.",
        tol=1e-6,
    ),
    Scenario(
        name="silent-miss-old-recipe",
        candidate=(6.0, 6.0),
        baseline=(1.0, 4.0),
        expected=exact_sum((6, 6), (1, 4)),
        derivation="analytic-exact-sum",
        note="integer parameters -> exact rational. The candidate's own weight sum is 0.369, so the un-normalised recipe deflates a true 0.908 to 0.335 and MISSES the bar.",
        tol=1e-12,
        bug_class_catcher=True,
    ),
    Scenario(
        name="false-claim-old-recipe",
        candidate=(6.0, 2.0),
        baseline=(4.0, 4.0),
        expected=exact_sum((6, 2), (4, 4)),
        derivation="analytic-exact-sum",
        note="integer parameters -> exact rational. The candidate's weight sum is 1.524, so the un-normalised recipe inflates a true 0.867 over the bar and CLAIMS credibility.",
        tol=1e-12,
        bug_class_catcher=True,
    ),
    Scenario(
        name="doc-fixture",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        # ⛔ DERIVED, not a typed literal. This row used to carry `0.917302147873` as a
        # constant under `derivation="independent-quadrature"`, so it asserted a
        # derivation it never ran and could not re-derive its own expectation from the
        # reference it names — the eval's stated contract (every expected value derived
        # independently of the module) was unenforced for one of its bug-class catchers.
        # `quad_reference` reproduces the literal to 4.9e-14, so nothing moves.
        expected=quad_reference((8.1, 1.9), (5.4, 4.6)),
        derivation="independent-quadrature",
        note="the design record's own worked example; adaptive quad with an explicit Beta weight, cross-checked against scipy.integrate.quad on the plain integrand to 8 digits in the #14909 review. The expectation is derived by `quad_reference` (calibrated by `reference-calibration`), and reads 0.9173021478730489 — the literal this row used to carry agrees to 4.9e-14.",
        tol=1e-8,
        bug_class_catcher=True,
    ),
    # ── the alpha+beta = 2 boundary, in closed form ──────────────────────────
    Scenario(
        name="boundary-uniform-baseline-unit-candidate",
        candidate=(2.0, 1.0),
        baseline=(1.0, 1.0),
        expected=2.0 / 3.0,
        derivation="analytic-closed-form",
        note="a uniform baseline has F_A(x) = x and the candidate Beta(2,1) has density 2x, so the integral is INT 2x*x = 2/3 exactly.",
        tol=1e-12,
    ),
    Scenario(
        name="boundary-bar-exactly-nine-tenths",
        candidate=(9.0, 1.0),
        baseline=(1.0, 1.0),
        expected=0.9,
        derivation="analytic-closed-form",
        note="uniform baseline: INT a*x^(a-1) * x = a/(a+1) = 9/10 exactly — a value sitting ON the 0.90 bar. The VALUE is asserted; the LABEL is not, because `P >= 0.90` at exact equality is decided by the last bit of a floating-point probability (measured at this head: the estimator returns 0.8999999999999988, so the label reads False). A caller that needs a definite answer at the bar needs a policy for equality, not a different integral.",
        tol=1e-12,
        label_check=False,
    ),
    Scenario(
        name="boundary-zero-evidence-baseline",
        candidate=(5.0, 5.0),
        baseline=(1.0, 1.0),
        expected=0.5,
        derivation="analytic-closed-form",
        note="uniform baseline: P = E[candidate] = a/(a+b) = 5/10 exactly. A `Beta(1,1)` option is 0.5 to lose to, not 0.5 to beat.",
        tol=1e-12,
    ),
    # ── degenerate / zero-evidence against a real belief ─────────────────────
    Scenario(
        name="zero-evidence-baseline-vs-real-candidate",
        candidate=(30.0, 1.0),
        baseline=(1.0, 1.0),
        expected=30.0 / 31.0,
        derivation="analytic-closed-form",
        note="uniform baseline again: P = a/(a+b) = 30/31 exactly.",
        tol=1e-12,
    ),
    # ── large effective_n: where a well-evidenced posterior actually lives ───
    Scenario(
        name="large-effective-n",
        candidate=(2600.0, 2400.0),
        baseline=(2500.0, 2500.0),
        expected=normal_approximation((2600.0, 2400.0), (2500.0, 2500.0)),
        derivation="normal-approximation",
        note="both beliefs are near-normal at alpha+beta=5000, so P ~ Phi(z) with z = (mu_c-mu_a)/sqrt(sd_c^2+sd_a^2) — no quadrature anywhere in the derivation.",
        tol=1e-3,
    ),
    # ── the resolution rule is TWO-SIDED: a saturated plateau is not a certainty ──
    Scenario(
        name="top-resolution-rule-refuses-a-saturated-plateau",
        candidate=(0.05, 0.5),
        baseline=(1.0, 3e6),
        expected=None,
        derivation="analytic-beta-moment",
        note=(
            "\u26d4 A `1.0` PLATEAU MOVES BY ZERO, so it satisfies the convergence test trivially — "
            "and the module's resolution rule was applied only at the BOTTOM of the range, so with "
            "the other orientation unusable this returned a confident wrong number: "
            "P((0.05,0.5) > Beta(1,3e6)) read 0.9999999999999999 against the exact closed form "
            "1 - B(a,b+B)/B(a,b) = 0.567442593472091 (error 4.3e-01), and `leader_credible` answered "
            "True where the truth is False. The independent derivation is exact for ANY candidate "
            "against a `Beta(1,B)` baseline, whose CDF is 1-(1-x)**B. The row also asserts the OTHER "
            "direction — (200,1) against (1,200) must still answer 1.0, because its complement "
            "resolves to a CONFIRMED zero — so a guard that refuses every certainty reddens it too. "
            "The 968-pair grid cannot see this class: its baselines are Beta(A,1), the mirror "
            "family whose plateau lands near 0. \u26d4 THE GUARD IS NOT FREE and this row records "
            "the price: over 200 near-certain pairs it removes 25 answers that were WRONG by up "
            "to 5.116e-01 and also 27 that were right to 1e-9, and that second half is NOT "
            "avoidable by asking the complement for a cheaper value \u2014 in exactly those cases "
            "the complement's GRID is what overflows. A refusal is visible and a caller records "
            "the absence of a label; a 1.0 that may be 0.567 is the defect class this lane "
            "exists for."
        ),
        identity=_ident_top_resolution_rule,
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── metamorphic anchors (no reference value needed) ──────────────────────
    Scenario(
        name="complement-identity",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="metamorphic-identity",
        note=(
            "P(B>A) + P(A>B) must be 1. ⛔ STATE WHAT THIS CATCHES AND WHAT IT CANNOT: "
            "`_estimate` returns `0.5 * (direct + 1 - complement)` and the swapped call returns "
            "`0.5 * (complement + 1 - direct)`, so the sum is EXACTLY 1 whenever both orientations "
            "converge, whatever those numbers are. Measured: with both estimators replaced by a "
            "constant 0.5 (a fully broken system under test) this row still reads "
            "`identity: 1.000000000000 vs 1.000000000000`, and it survives an "
            "`_estimate -> return direct only` mutant too. So it pins REFUSAL and MIXED-PATH "
            "SYMMETRY — a pair must be answered in both orientations or in neither — and NOT "
            "the numeric value, which the value-bearing rows carry against independent "
            "references."
        ),
        identity=lambda: _ident_complement((8.1, 1.9), (5.4, 4.6)),
        tol=1e-9,
    ),
    Scenario(
        name="bar-policy-is-the-callers",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="metamorphic-identity",
        note=(
            "the doc-fixture value (~0.9173) judged against TWO bars it straddles: "
            "`P >= 0.91` must be True and `P >= 0.92` must be False. The label must "
            "move with the caller's bar (§4.2's `superiority_min` is a policy value), "
            "so a constant bar — or an inverted comparison — cannot pass."
        ),
        identity=lambda: _ident_bar_policy((8.1, 1.9), (5.4, 4.6)),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="large-effective-n-complement",
        candidate=(2600.0, 2400.0),
        baseline=(2500.0, 2500.0),
        expected=None,
        derivation="metamorphic-identity",
        note="the complement identity at alpha+beta=5000, where B(a,b) itself underflows a double — the estimator must not.",
        identity=lambda: _ident_complement((2600.0, 2400.0), (2500.0, 2500.0)),
        tol=1e-9,
    ),
    # ── the coupled (NAND) form ──────────────────────────────────────────────
    Scenario(
        name="coupled-identical-marginals",
        candidate=(4.0, 4.0),
        baseline=(4.0, 4.0),
        expected=0.5,
        derivation="analytic-symmetry",
        note="identical marginals and a symmetric potential make the joint symmetric, so P(c_b>c_a) = 1/2 exactly. Catches a diagonal/ties handling bug.",
        tol=1e-9,
        coupled=True,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-identical-overflowing-weights",
        candidate=(1500.0, 1.0),
        baseline=(1500.0, 1.0),
        expected=0.5,
        derivation="analytic-symmetry",
        note=(
            "the symmetry anchor in the regime where the grid cannot answer: identical "
            "`Beta(1500,1)` has raw weights of `inf`, so `_coupled_one` returns `None` in "
            "BOTH orientations and the coupled form used to answer `None` where the joint "
            "is symmetric and the boundary must carry exactly half the mass. ⛔ The "
            "`coupled-identical-marginals` row above CANNOT catch this: `(4,4)` has finite "
            "weights and passes on the grid alone (`0.4999999999999904` at tol 1e-9), so "
            "deleting the short-circuit leaves it green. `phi_nand = exp(-w*ca*cb)` is "
            "exactly symmetric, so `0.5` is the identity, not an approximation."
        ),
        tol=0.0,
        coupled=True,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-contradictory-pair",
        candidate=(2.667, 7.333),
        baseline=(3.294, 6.706),
        expected=coupled_reference((2.667, 7.333), (3.294, 6.706), 8.0),
        derivation="brute-force-2d",
        note="a NAND-linked pair in the shape the corpus carries (means 0.2667 / 0.3294): independent 2-D dblquad of the joint, normalised by its own Z.",
        tol=1e-7,
        coupled=True,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-zero-coupling-is-independent",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="metamorphic-identity",
        note="coupling=0 means a flat potential, so the coupled form must reproduce the independent form — this is the relation the naive upper-triangle sum fails.",
        identity=lambda: _ident_coupling_to_independent((8.1, 1.9), (5.4, 4.6)),
        tol=1e-6,
        coupled=True,
    ),
    # ── the coupled form's measured CEILING, and that it names the real cause ─
    Scenario(
        name="coupled-inner-grid-ceiling-refuses",
        candidate=(1200.0, 1140.0),
        baseline=(1176.0, 1200.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE COUPLED FORM HAS A CEILING AND IT IS A REFUSAL, not a wrong number. Its "
            "inner rule is a Gauss-Jacobi rule for the candidate's endpoint factor, and "
            "`gauss_jacobi_01(m, 1, beta)` stops returning finite weights as beta grows. "
            "Measured, the largest finite beta is ORDER-DEPENDENT and FALLS with the order: "
            "~1034 for m <= 256, ~518 at m = 512, ~303 at m = 1024. Since the refinement doubles "
            "m up to MAX_INNER (1024), the form's OPERATIVE ceiling is ~303, not ~1034 — so the "
            "`coupling=0` anchor above is UNOBSERVABLE there: the independent form answers "
            "0.890189 and this one must answer None. Raising max_inner cannot help, and in fact "
            "LOWERS the ceiling. Asserted by IDENTITY so that a plausible-looking number reddens "
            "the row rather than passing a tolerance."
        ),
        identity=lambda: (
            float(coupled_probability_of_superiority((1200.0, 1140.0), (1176.0, 1200.0)) is None),
            1.0,
            0.0,
        ),
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-refusal-cause-is-the-grid-not-convergence",
        candidate=(1200.0, 1140.0),
        baseline=(1176.0, 1200.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE TWO REFUSAL CAUSES ARE NOT INTERCHANGEABLE, and this row is the witness. "
            "Before this row the coupled form raised \"did not converge by n=128, m=1024 (the "
            "integrand is not resolved at this order)\" for a pair whose integrand was never "
            "the problem — every order failed because the inner grid was non-finite. That "
            "message sends a caller to raise a cap that cannot help, and the module's own "
            "doctrine (`_estimate`'s three enumerated causes) forbids the swap. ⛔ And a first "
            "attempt at this fix still GUESSED the mechanism, quoting a flat `~1035` threshold "
            "that its own `beta=900` witness contradicted — so the assertion is not a string "
            "match: the ONSET ORDER is re-derived from `gauss_jacobi_01` here and must appear in "
            "the message, with the real beta, and the message must NOT claim a convergence "
            "failure. The witness is deliberately a pair that is finite at m <= 256 and "
            "non-finite from m = 512, so a one-number ceiling cannot pass. The "
            "`coupled-cap-exit-refused` row pins the other arm — a finite plateau at the cap "
            "still reads as a convergence failure — so neither cause can drift into the other."
        ),
        identity=_ident_coupled_ceiling_cause,
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="independent-refusal-cause-is-the-unusable-grid",
        candidate=(100000.0, 1.0),
        baseline=(1.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE INDEPENDENT FORM'S `unusable` BRANCH, which no row reddened. Mutating it away "
            "(reverting to the generic `did not converge ... typically a belief with alpha or beta "
            "below 1`) left the eval FULLY GREEN, and so did reading the SURVIVOR off the wrong "
            "orientation — the swap its own comment calls \"plausible and false\". Every other "
            "row here asserts only `... is None`, which both the right and the reverted cause "
            "satisfy. The message must name the candidate-weighted orientation, the belief "
            "property (`alpha+beta` past the double range), and the SURVIVING orientation's own "
            "`n` from `_refine` — measured 64 here, where the candidate orientation reaches 512 — "
            "and it must NOT blame the integrand or a sub-1 parameter, which would send a caller "
            "to raise a cap that cannot help. Asserted by identity, so a wrong message reddens it."
        ),
        identity=_ident_independent_unusable_cause,
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="independent-refusal-both-orientations-unusable",
        candidate=(100000.0, 1.0),
        baseline=(200000.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE OTHER ARM OF THE SAME BRANCH, which the row above cannot reach: `_estimate` "
            "has TWO messages under `if unusable:`, and `independent-refusal-cause-is-the-unusable-"
            "grid` is hardcoded to a pair where only the CANDIDATE orientation is unusable. "
            "Mutating `if len(unusable) == 2:` to `if False:` left the eval fully green, and the "
            "fall-through then reported a CONVERGENCE failure for an orientation that never had a "
            "finite grid — measured on `Beta(100000,1)` vs `Beta(200000,1)`: \"the candidate-"
            "weighted orientation is UNUSABLE … and the other orientation was still moving when "
            "the cap ran out at n=512\", which sends a caller to raise a cap that cannot help. "
            "Both sides' non-finiteness is re-derived from `_probability_weights(MIN_NODES, …)` "
            "here, and any mention of \"the other orientation\" reddens the row because that "
            "clause belongs to the other arm."
        ),
        identity=_ident_independent_both_unusable_cause,
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── calibrates the quadrature reference itself ───────────────────────────
    Scenario(
        name="reference-calibration",
        candidate=(6.0, 2.0),
        baseline=(3.0, 3.0),
        expected=None,
        derivation="metamorphic-identity",
        note="the ADAPTIVE-QUADRATURE reference must reproduce an EXACT rational value to 1e-15; only then is it licensed to stand in for the non-integer scenarios. (Not a test of the system under test.)",
        identity=lambda: (
            quad_reference((6.0, 2.0), (3.0, 3.0)),
            exact_sum((6, 2), (3, 3)),
            1e-15,
        ),
        tol=1e-15,
    ),
    # ── trap 4: the raw weight sum itself overflows a double ─────────────────
    Scenario(
        name="overflow-regime-skewed-candidate",
        candidate=(1500.0, 1.0),
        baseline=(2.0, 3.0),
        expected=exact_sum((1500, 1), (2, 3)),
        derivation="analytic-exact-sum",
        note=(
            "integer parameters -> exact rational. The candidate's RAW weight sum is "
            "2**1499/1500 = 1.17e448, past the double range, so `inf/inf` makes the naive "
            "normalised recipe return nan and a `min(1,max(0,x))` clamp turn that into 0.0 "
            "— a certain winner reported as certainly not credible. The tolerance is "
            "`1e-12`, not `1e-7`, for the SAME reason its baseline-side sibling gives: the "
            "surviving orientation resolves this value to ~1.8e-17 absolute error, so "
            "`1e-12` still admits the real module, while an UPPER clamp to exactly `1.0` "
            "sits 7.07e-9 away (`1 - 0.9999999929313823`) and a `1e-7` tolerance exceeds "
            "that signal, so the row could not redden it."
        ),
        tol=1e-12,
        bug_class_catcher=True,
    ),
    Scenario(
        name="overflow-regime-skewed-baseline",
        candidate=(2.0, 3.0),
        baseline=(1500.0, 1.0),
        expected=1.0 - exact_sum((1500, 1), (2, 3)),
        derivation="analytic-exact-sum",
        note=(
            "the same pair with the overflowing belief on the BASELINE side, where it is "
            "the grid's own weight sum that overflows rather than the CDF's — the answer "
            "must still come out, from whichever orientation survives. The tolerance is "
            "1e-12, not 1e-7: the surviving orientation resolves this complement to 1.8e-17 "
            "absolute error, so 1e-12 still admits the real module — while a `0.0` clamp, "
            "which is the WRONG answer this row exists to catch, sits 7.07e-9 away and "
            "therefore fails. A 1e-7 tolerance exceeds the signal (7.07e-9) and let that "
            "clamp pass, so the row could not redden."
        ),
        tol=1e-12,
        bug_class_catcher=True,
    ),
    Scenario(
        name="premature-convergence-small-answer",
        candidate=(3.0, 1.0),
        baseline=(6000.0, 3.0),
        expected=exact_sum((3, 1), (6000, 3)),
        derivation="analytic-exact-sum",
        note=(
            "⛔ THE TOLERANCE-FLOOR TRAP, and it is why the two rows above are not enough: "
            "both of them have an expected value of ~7e-9 at tol 1e-7, so returning 0.0 "
            "passes them. Here the exact answer is O(1e-3). The doubling rule compared "
            "only two CONSECUTIVE estimates, and on this pair n=8 gives ~3e-40 while "
            "n=16 gives ~7e-12 — a difference of 7e-12, which satisfies the absolute "
            "1e-11 test, so the loop stopped at n=16 and returned a value 2e8 times too "
            "small while the module's contract said it refuses rather than guessing. "
            "A step from nothing to nothing is not convergence: `MIN_REFINEMENTS` now "
            "requires three doublings first. Reference is an exact rational "
            "(`exact_sum`), not another estimate."
        ),
        tol=1e-12,
        bug_class_catcher=True,
    ),
    Scenario(
        name="premature-convergence-delayed-climb",
        candidate=(3.0, 2.0),
        baseline=(30000.0, 1.0),
        expected=exact_sum((3, 2), (30000, 1)),
        derivation="analytic-exact-sum",
        note=(
            "⛔ THE PLATEAU-NEAR-ZERO TRAP, which `MIN_REFINEMENTS` does NOT close: the "
            "sequence climbs 1.2e-151 -> 7.6e-46 -> 1.5e-16 -> 1.4e-9 -> 1.3e-8, so every "
            "step from a near-zero plateau is itself smaller than the absolute `1e-11` "
            "test and the loop declares convergence on a value 9e7 too small (measured "
            "before the fix: `1.486618e-16` against the exact `1.3330223e-8`). A value AT "
            "OR BELOW the tolerance scale is now REFUSED outright — `tol` is the "
            "instrument's resolution, and a probability that cannot be shown to exceed it "
            "is not reported. So this row passes by returning the exact value or by "
            "REFUSING, never by returning the plateau. Reference is an exact rational "
            "(`exact_sum`), not another estimate."
        ),
        tol=1e-12,
        may_refuse=True,
        bug_class_catcher=True,
    ),
    Scenario(
        name="premature-convergence-deeper-climb",
        candidate=(3.0, 2.0),
        baseline=(60000.0, 1.0),
        # E[c^N] for c ~ Beta(3,2) and a Beta(N,1) baseline whose CDF is x**N:
        #   integral_0^1 12 c^2 (1-c) c^N dc = 12 * (1/(N+3) - 1/(N+4)) = 12/((N+3)(N+4)).
        expected=12.0 / ((60000 + 3) * (60000 + 4)),
        derivation="analytic-closed-form",
        note=(
            "⛔ THE SAME TRAP ONE DECADE DEEPER, and the row that defeated the first fix: "
            "a CONFIRMING refinement compared absolutely is fooled here too, because the "
            "plateau sits far below `tol` and the climb steps (`1.5e-27` -> `2.08e-12`) are "
            "below it as well — that version returned `2.0789e-12` against a truth of "
            "`3.3329e-9` (1600x too small). The resolution-limit refusal is what closes it. "
            "Derivation is the closed form `12/((N+3)(N+4))` — no quadrature, no estimator."
        ),
        tol=1e-15,
        may_refuse=True,
        bug_class_catcher=True,
    ),
    Scenario(
        name="non-finite-grid-large-beta",
        candidate=(1.998, 997.002),
        baseline=(0.01, 3.992),
        expected=double_exponential_reference((1.998, 997.002), (0.01, 3.992)),
        derivation="double-exponential",
        note=(
            "`roots_jacobi` stops returning finite nodes for this pair well below the "
            "512-node cap, so a naive implementation silently averages NaNs. Reference: "
            "tanh-sinh, whose h-halving deltas measure 3.4e-13 and 6.8e-13 here (so it is stable to "
            "~7e-13, NOT the 1e-13 this note used to claim). Refusal is an "
            "allowed outcome; a WRONG number is not."
        ),
        tol=1e-7,
        may_refuse=True,
        bug_class_catcher=True,
    ),
    # ── endpoint singularities, certified by a closed form ───────────────────
    Scenario(
        name="endpoint-singular-candidate",
        candidate=(0.5, 0.5),
        baseline=(30.0, 1.0),
        expected=beta_moment_reference((0.5, 0.5), (30.0, 1.0)),
        derivation="analytic-beta-moment",
        note=(
            "a Beta(A,1) baseline has F(x)=x**A, so P = B(a_c+A, b_c)/B(a_c,b_c) exactly "
            "— a raw moment, no quadrature. The candidate's density is singular at BOTH "
            "endpoints, which is what caps a fixed Gauss rule."
        ),
        tol=1e-9,
        bug_class_catcher=True,
    ),
    Scenario(
        name="endpoint-singular-degenerate-candidate",
        candidate=(0.2, 0.3),
        baseline=(12.0, 1.0),
        expected=beta_moment_reference((0.2, 0.3), (12.0, 1.0)),
        derivation="analytic-beta-moment",
        note="the same closed form at the near-zero-evidence clamp (0.2, 0.3): P = B(12.2, 0.3)/B(0.2, 0.3) exactly.",
        tol=1e-9,
    ),
    # ── calibrates the second reference rule ─────────────────────────────────
    Scenario(
        name="reference-calibration-de",
        candidate=(6.0, 2.0),
        baseline=(3.0, 3.0),
        expected=None,
        derivation="metamorphic-identity",
        note=(
            "the TANH-SINH reference must reproduce an EXACT rational to 1e-12 before it "
            "is licensed to judge the non-integer scenarios. (Not a test of the system "
            "under test.)"
        ),
        identity=lambda: (
            double_exponential_reference((6.0, 2.0), (3.0, 3.0)),
            exact_sum((6, 2), (3, 3)),
            1e-12,
        ),
        tol=1e-12,
    ),
    Scenario(
        name="reference-calibration-beta-moment",
        candidate=(7.0, 4.0),
        baseline=(5.0, 1.0),
        expected=None,
        derivation="metamorphic-identity",
        note=(
            "the CLOSED-FORM moment reference must reproduce the exact rational on an "
            "integer pair, so a mistake in the Beta-ratio identity cannot pass as a "
            "reference for the singular scenarios."
        ),
        identity=lambda: (
            beta_moment_reference((7.0, 4.0), (5.0, 1.0)),
            exact_sum((7, 4), (5, 1)),
            1e-12,
        ),
        tol=1e-12,
    ),
    # ── the coupled form's own self-check ────────────────────────────────────
    Scenario(
        name="coupled-complement-identity",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="metamorphic-identity",
        note=(
            "the joint is the same object with the options renamed, so "
            "P(c_b>c_a) + P(c_a>c_b) must be 1 for the SAME coupling — the check the "
            "upper-triangle recipe cannot pass at any node count. \u26d4 STATE WHAT THIS CATCHES "
            "AND WHAT IT CANNOT, as its independent sibling does: the coupled form also "
            "returns `0.5 * (forward + 1 - backward)`, so the two calls sum to EXACTLY 1 by "
            "construction whenever both orientations converge. Measured: mutating `_coupled_one` "
            "to `return 0.5` (a fully broken estimator) reddens eight rows and leaves THIS one "
            "green. So it pins REFUSAL and MIXED-PATH SYMMETRY, not the numeric value."
        ),
        identity=lambda: (
            coupled_probability_of_superiority((8.1, 1.9), (5.4, 4.6))
            + coupled_probability_of_superiority((5.4, 4.6), (8.1, 1.9)),
            1.0,
            1e-9,
        ),
        tol=1e-9,
        coupled=True,
    ),
    # ── the bar comparison is `>=`, which nothing pinned ─────────────────────
    Scenario(
        name="bar-comparison-is-inclusive",
        candidate=(9.0, 1.5),
        baseline=(9.0, 1.5),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE `>=` IN THE RULE ITSELF, which no row pinned: mutating `bool(p >= bar)` "
            "to `bool(p > bar)` reddened none of the eval's rows, because every other value-bearing "
            "row sits AWAY from its bar — including the deliberately-at-the-bar pair, which "
            "reads `0.8999999999999988` against a `0.90` bar, so `>` and `>=` agree there. "
            "Two identical options give `P = 0.5` EXACTLY (the identity shortcut, before any "
            "grid), so at `bar = 0.5` the two comparisons must disagree; the documented "
            "polarity is `>=`, so the label must be `True`. Measured: `True` as shipped, "
            "`False` under the mutant."
        ),
        identity=lambda: (
            float(leader_credible((9.0, 1.5), (9.0, 1.5), bar=0.5) is True),
            1.0,
            0.0,
        ),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── a belief that is not a Beta posterior is refused, not scored ─────────
    Scenario(
        name="coupling-must-be-finite-and-non-negative",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ A PUBLIC `ValueError` CONTRACT that nothing pinned. Disabling the coupling guard "
            "reddened none of the eval rows and silently scored a negative NAND weight — "
            "measured, `coupling=-8.0` returned `0.9027225147367491` where the contract requires "
            "a raise. A negative `phi_nand` weight is a different model, not a stronger "
            "contradiction, so a silent number is exactly what this module exists to refuse. "
            "Three shapes (negative, `nan`, `inf`) because a guard written as `coupling < 0` "
            "lets `nan` through, since `nan < 0` is False."
        ),
        identity=_ident_rejects_bad_coupling,
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-label-honours-the-resolution-floor",
        candidate=(2.0, 100.0),
        baseline=(8.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE FLOOR THE DOCSTRING DOCUMENTS AND NOTHING PINNED. `leader_credible`'s coupled "
            "branch passes `tol=max(tol, 1e-9)`, so at a caller `tol=1e-12` the effective "
            "resolution is `1e-9` and this `2.5419e-11` answer must be REFUSED. Removing the "
            "floor (passing the caller's `tol` straight through) reddened none of the eval rows "
            "and turned this `None` into a `False` — the `None`-vs-`False` distinction §4.2 is "
            "built on. Measured: shipped `None`, floor removed `False`."
        ),
        identity=lambda: (
            float(
                leader_credible((2.0, 100.0), (8.0, 1.0), coupled=True, tol=1e-12)
                is None
            ),
            1.0,
            0.0,
        ),
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="non-beta-belief-rejected",
        candidate=(0.0, 3.0),
        baseline=(2.0, 3.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "a zero or negative parameter is not a belief. The module must raise "
            "ValueError rather than fall back to a plausible probability (a `_beta_mean`-style "
            "fallback answers 0.5 for a degenerate pair, making an unrankable option look "
            "like a tie)."
        ),
        identity=_ident_rejects_non_beta,
        tol=0.0,
        label_check=False,
    ),
    Scenario(
        name="resolution-limit-refused-on-mixed-path",
        candidate=(1.0, 1e5),
        baseline=(1.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE REGRESSION GUARD for the mixed path. When one orientation refuses and the "
            "other converges, `_estimate` returns `1.0 - complement`; a complement that "
            "plateaus at exactly `1.0` (zero movement satisfies the absolute test "
            "trivially) makes that `0.0` — measured: `P((1,1e5) > (1,1))` returned `0.0` "
            "against a truth of `1.0e-5`, a confident zero where the truth is decidedly not "
            "zero. The resolution rule now applies to the value RETURNED, so this "
            "documented refusal is asserted by an IDENTITY (1.0 when the call refuses, "
            "0.0 when it returns anything) rather than by a value comparison, because an "
            "absolute comparison at the truth's own scale cannot tell a refusal from a "
            "returned zero. Reverting the fix reddens this row."
        ),
        identity=lambda: (
            float(probability_of_superiority((1.0, 1e5), (1.0, 1.0)) is None),
            1.0,
            0.0,
        ),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="resolution-limit-refused-by-refine",
        candidate=(100000.0, 1.0),
        baseline=(1.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ PINS `_refine`'s RESOLUTION REFUSAL on a pair where no other test can "
            "substitute. Measured with the mutant `if abs(current) > tol` -> `if True:` applied "
            "to the SOURCE (every entry point rebound, eval run through its own `main()`): it "
            "reddens `premature-convergence-delayed-climb`, `premature-convergence-deeper-climb` "
            "and THIS row, and leaves `one-option-near-certain-reversed` green — that row's "
            "`may_refuse` plus a `1e-15` band accepts the mutant's `4.8566e-120` against an "
            "expected `9.71e-120`. What neither of those two covers is a pair whose PUBLIC "
            "ANSWER flips: here the candidate's raw weights overflow so its orientation is "
            "unusable, and the surviving orientation plateaus at `7.19e-19` at n=64 — so "
            "`1.0 - plateau` is exactly `1.0`, no test on the RETURNED value fires, and only "
            "`_refine`'s own test refuses. The mutant answers `1.0` against a truth of "
            "`0.9999900001`, flipping `leader_credible` from `None` to `True`. Asserted by "
            "identity so a returned number reddens the row. ⛔ METHODOLOGY: patch the SOURCE, "
            "not one entry point — patching only `probability_of_superiority` leaves "
            "`leader_credible` real and manufactures a FALSE red on "
            "`one-option-near-certain-reversed`."
        ),
        identity=lambda: (
            float(
                probability_of_superiority((100000.0, 1.0), (1.0, 1.0)) is None
            ),
            1.0,
            0.0,
        ),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="coupled-resolution-limit-refused-on-mixed-path",
        candidate=(2.0, 100.0),
        baseline=(10.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE COUPLED FORM'S MIXED PATH, which lacked the resolution test its independent "
            "sibling already carried. `_coupled_one` legitimately converges on one orientation "
            "to a value ABOVE `tol`, and `1.0 - backward` then lands BELOW it: measured, "
            "`1.0 - 0.99999999999985 = 1.5332e-13` against a truth of `2.2422e-13`, i.e. 32% low "
            "and under the module's own resolution — while the FORWARD orientation had already "
            "computed `2.2422e-13` (measured at `tol=1e-14`) and was discarded for being "
            "sub-`tol`. A sub-resolution value is not known, so it must be REFUSED: reverting "
            "the test returns `1.5332e-13`, and `leader_credible(..., coupled=True)` returns a "
            "`False` where its contract promises a refusal. Asserted by identity so a returned "
            "number reddens the row."
        ),
        identity=lambda: (
            float(
                coupled_probability_of_superiority((2.0, 100.0), (10.0, 1.0)) is None
            ),
            1.0,
            0.0,
        ),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── the FOURTH refusal cause, and the only one a LOOSER tol fixes ──────────
    Scenario(
        name="noise-floor-refusal-names-the-noise-floor",
        candidate=(0.05, 0.5),
        baseline=(1.0, 1.0),
        expected=None,
        derivation="analytic-closed-form",
        note=(
            "\u26d4 A REFUSAL THAT NAMES THE WRONG CAUSE SENDS THE CALLER TO A KNOB THAT CANNOT HELP. "
            "A uniform baseline makes the answer EXACT: P = E[candidate] = 0.05/0.55 = "
            "0.0909090909090909 — an independent closed form, no quadrature. The module's "
            "`n=8` estimate is already that value to `2e-15`, yet `DEFAULT_TOL = 1e-11` sits "
            "below the rule's own floating-point noise floor, so the successive estimates drift "
            "(`1.5e-11 -> 9.4e-11 -> 1.2e-11 -> 5.4e-9` — the four consecutive steps from "
            "`n=32` to `n=512`, the `128 -> 256` one included), no step passes the test, and the "
            "pair is refused. "
            "Before this row the message claimed \"the integrand is not resolved at this order\" — "
            "false, and it points at a bigger node cap that cannot help. The row pins BOTH "
            "halves: the refusal must NAME the noise floor (and must NOT blame the integrand), "
            "and the same pair must ANSWER at a looser `tol` — which is the opposite remedy to "
            "the resolution class, so the two causes can never share a message. Measured over "
            "a 968-pair grid — candidate `alpha`, `beta` ∈ {0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.7, 1, 2, 3, 5} x baseline `Beta(A,1)`, `A` ∈ {1, 2, 3, 4, 6, 8, 10, 20}, truth by the closed-form Beta moment: "
            "**18** pairs are refused at `DEFAULT_TOL` (17 of them with the noise-floor cause); all 18 answer at `tol=1e-10`, and **none** of the 968 is answered wrongly at either tolerance. An earlier draft of this note carried a DIFFERENT grid’s 54-of-317 "
            "figure for what it called the same grid — the count is entirely grid-dependent, so "
            "the lists are stated rather than described."
        ),
        identity=_ident_noise_floor_cause,
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── the refinement caps must refuse an impossible budget AND admit a real one ──
    Scenario(
        name="coupled-cap-exit-refused",
        candidate=(0.4, 0.4),
        baseline=(0.7, 0.7),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE COUPLED FORM'S CAP EXIT, which no row reddened while the INDEPENDENT "
            "form's counterpart was already pinned (`endpoint-singular-candidate`). A cap "
            "exit is not an answer: this pair's orientations reach the cap with a FINITE "
            "plateau, so returning it ships a plausible-looking number the loop never "
            "resolved. Measured: mutating `_coupled_one`'s cap exit from `return None` to "
            "`return current` reddens none of the other rows and changes this pair's public "
            "answer from `None` to `0.39218903001631417`. ⛔ And NOT the label: "
            "`leader_credible(..., coupled=True)` answers `False` both before AND after that "
            "mutant, because its `max(tol, 1e-9)` floor retries the pair at an order the cap "
            "exit never reached — the floor's second direction, documented at "
            "`leader_credible`. The row therefore asserts the ESTIMATOR by identity, which is "
            "the surface the mutant moves; a label-based assertion here would pass on the "
            "mutant and pin nothing. "
            "Finite-plateau cap exits are reachable (280 over a 7^4 parameter "
            "grid), so the refusal is not theoretical. Asserted by identity so a returned "
            "number reddens the row."
        ),
        identity=lambda: (
            float(coupled_probability_of_superiority((0.4, 0.4), (0.7, 0.7)) is None),
            1.0,
            0.0,
        ),
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="cap-floor-rejects-and-admits",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="documented-contract",
        note=(
            "a cap below the distinct-grid floor must raise rather than answer `None` for "
            "every pair (`None` with a reason blaming the caller's beliefs is the silent "
            "disable this guard exists to prevent) — and a cap AT the floor must still "
            "answer, because the first version of this guard refused the legitimate range "
            "33..63 and called 64 the minimum."
        ),
        identity=_ident_cap_floor_both_ways,
        tol=0.0,
        label_check=False,
    ),
    Scenario(
        name="identity-precedes-the-cap-in-both-forms",
        candidate=(1.0, 1.0),
        baseline=(1.0, 1.0),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ a symmetry identity is not a budget question, so it must be answered before "
            "either form's cap guard — and the two forms must agree on that. The coupled form "
            "guarded its caps first and raised `ValueError` on `((1,1),(1,1))` at "
            "`max_nodes=1`, while the independent form answered `0.5` for the same pair at "
            "`max_nodes=0`; the docstring states the identical-beliefs anchor unconditionally, "
            "so the raise was the defect and both forms answer `0.5` now. The same row also "
            "requires the caps to STILL fire on a non-identical pair, so moving the guards "
            "cannot pass it. Derived from the identity `P(X>X) = 1/2` — no quadrature, no grid."
        ),
        identity=_ident_identity_precedes_cap,
        tol=0.0,
        label_check=False,
    ),
    # ── the "the two orientations disagree" refusal, in BOTH forms ───────────
    Scenario(
        name="orientation-disagreement-refused-independent",
        candidate=(1.0, 37.8),
        baseline=(0.5, 0.5),
        expected=None,
        derivation="documented-contract",
        note=(
            "⛔ THE AGREEMENT TEST IS THE DOCSTRING'S STATED SELF-CHECK — `requires the two "
            "orientations to agree; otherwise the answer is not known` — and before this row NO "
            "scenario asserted it: disarming `if drift > AGREEMENT_TOL` left all rows green. With "
            "a coarse caller `tol` the singular partner's two orientations converge to "
            "0.0914672 and 0.9085375, a drift of 4.7e-6, above `AGREEMENT_TOL = 1e-7`, so the "
            "call must refuse. Asserted by IDENTITY (1.0 when it refuses, 0.0 when it returns "
            "anything) so that a returned 0.09146 — the wrong answer — reddens the row rather "
            "than passing a value comparison. At the default `tol` the same pair answers "
            "0.0914625, which is why the coarse `tol` is the witness."
        ),
        identity=lambda: (
            float(
                probability_of_superiority((1.0, 37.8), (0.5, 0.5), tol=1e-3) is None
            ),
            1.0,
            0.0,
        ),
        tol=0.0,
        label_check=False,
        bug_class_catcher=True,
    ),
    Scenario(
        name="orientation-disagreement-refused-coupled",
        candidate=(5.0, 0.5),
        baseline=(20.0, 0.5),
        expected=None,
        derivation="documented-contract",
        note=(
            "the coupled form's counterpart of the row above, and the witness that "
            "`COUPLED_AGREEMENT_TOL = 1e-5` refuses rather than merely tolerates: the two "
            "orientations measure a drift of 2.7135e-5, so the call must refuse. Disarming "
            "`if drift > COUPLED_AGREEMENT_TOL` left every row green before this one; returning "
            "the averaged value reddens it by identity."
        ),
        identity=lambda: (
            float(
                coupled_probability_of_superiority((5.0, 0.5), (20.0, 0.5)) is None
            ),
            1.0,
            0.0,
        ),
        tol=0.0,
        coupled=True,
        label_check=False,
        bug_class_catcher=True,
    ),
    # ── `leader_credible`'s `coupled=` dispatch: the one behaviour whose mutant
    #    reddened nothing, and the only route from the design record's label to the
    #    coupled estimator ────────────────────────────────────────────────────────
    Scenario(
        name="label-follows-the-coupled-form",
        candidate=(9.0, 1.0),
        baseline=(1.0, 1.0),
        expected=coupled_reference((9.0, 1.0), (1.0, 1.0), 8.0),
        derivation="brute-force-2d",
        note=(
            "⛔ THE DISPATCH ROW. `leader_credible` is the API §4.2 actually consumes, and "
            "`coupled=True` is the only route from it to the coupled estimator — yet no row "
            "distinguished the two forms across the bar, so mutating `if coupled:` to "
            "`if False:` left the eval GREEN. This pair is chosen because it straddles the "
            "bar in OPPOSITE directions: coupled is 0.9956979672 (credible) while the "
            "independent form is 0.8999999999999988 (exactly the `0.9` representation "
            "boundary, so not credible), so disarming the dispatch hands a caller on the "
            "calibration path the opposite label. Expected value is a 2-D dblquad of the "
            "joint, independent of the module."
        ),
        tol=1e-7,
        coupled=True,
        bug_class_catcher=True,
    ),
]


# ─────────────────────────────────────────────────────────────────────────────
# The historic recipes — used ONLY to demonstrate what this class of bug loses.
# ─────────────────────────────────────────────────────────────────────────────


def _grid(a: float, b: float, n: int):
    from tortoise.quadrature import gauss_jacobi_01

    return gauss_jacobi_01(n, a, b)


def legacy_un_normalised(candidate, baseline, n: int = 8) -> float:
    """§4.2 as FIRST merged: un-normalised weights, grid from the candidate."""
    x, w = _grid(candidate[0], candidate[1], n)
    return float(np.sum(w * betainc(baseline[0], baseline[1], x)))


def legacy_fixed_n8(candidate, baseline, n: int = 8) -> float:
    """§4.2 as corrected on main: normalised, correctly paired, but a FIXED 8 nodes."""
    x, w = _grid(candidate[0], candidate[1], n)
    return float(np.sum(w * betainc(baseline[0], baseline[1], x)) / np.sum(w))


def legacy_coupled_upper_triangle(candidate, baseline, coupling: float = 8.0, n: int = 64) -> float:
    """§7 step 6's coupled form as written: an upper-triangle sum on the product grid."""
    xa, wa = _grid(baseline[0], baseline[1], n)
    xc, wc = _grid(candidate[0], candidate[1], n)
    ca = xa.reshape(-1, 1)
    cc = xc.reshape(1, -1)
    joint = (wa.reshape(-1, 1) * wc.reshape(1, -1)) * np.exp(-coupling * ca * cc)
    return float(joint[np.triu_indices(n, 1)].sum() / joint.sum())


LEGACY = {
    "un-normalised (as first merged)": legacy_un_normalised,
    "normalised but fixed n=8 (as on main)": legacy_fixed_n8,
    "coupled upper-triangle sum (§7 step 6)": legacy_coupled_upper_triangle,
}


# ─────────────────────────────────────────────────────────────────────────────
# Runner
# ─────────────────────────────────────────────────────────────────────────────


def _observed(scenario: Scenario):
    if scenario.coupled:
        return coupled_probability_of_superiority(
            scenario.candidate, scenario.baseline, coupling=scenario.coupling
        )
    return probability_of_superiority(scenario.candidate, scenario.baseline)


def _evaluate(scenario: Scenario) -> tuple[bool, float | None, float | None, str]:
    """(passed, observed, expected, detail)."""
    if scenario.identity is not None:
        # \u26d4 A helper that does ARITHMETIC on the module's `None` (e.g. two coupled calls added
        # together) raises before it returns, so a guard on the RESULT cannot see it. Measured:
        # mutating `_coupled_one` to return `None` for every pair killed the suite with
        # `TypeError: unsupported operand type(s) for +: 'NoneType' and 'NoneType'` inside
        # `coupled-complement-identity`'s lambda — no summary, no scenario named. The raise is a
        # RED for that row, not a reason to abort the eval.
        try:
            left, right, tol = scenario.identity()
        except (TypeError, ValueError) as exc:
            return False, None, None, f"identity raised {exc!r} — a refusal must be a row, not an abort"
        # ⛔ `right` is the OTHER SIDE OF A RELATION, not a probability: an identity row
        # carries no derived value, and returning `right` as `expected` let the label check
        # compare it against the 0.90 bar — measured, `reference-calibration` (whose note says
        # "not a test of the system under test") called `leader_credible` on a pair whose
        # 0.848484 was a quadrature calibration figure, so a SUT change could redden a
        # CALIBRATION row while the failure printed an unrelated identity. `None` says
        # "no derived value", which is what an identity row has.
        # ⛔ A helper that returns `None` (a refused estimate) must REDDEN the row, not kill the
        # suite: `abs(None - x)` raised `TypeError` mid-run, so the eval died with no summary and
        # no scenario named — measured by mutating `_coupled_one` to return `None` for every pair.
        if left is None or right is None:
            return False, None, None, f"identity: a side returned None ({(left, right)!r})"
        return abs(left - right) <= tol, left, None, f"identity: {left:.12f} vs {right:.12f}"
    observed = _observed(scenario)
    if observed is None:
        if scenario.may_refuse:
            return (
                True,
                None,
                scenario.expected,
                f"refused — no value it can justify (allowed; derived {scenario.expected:.12f})",
            )
        return False, None, scenario.expected, "returned NO value, and this scenario requires one"
    expected = float(scenario.expected)
    passed = abs(observed - expected) <= scenario.tol
    return passed, observed, expected, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--show-legacy",
        action="store_true",
        help="also run the three historic recipes against the same expectations",
    )
    parser.add_argument("--quiet", action="store_true", help="only print the summary")
    args = parser.parse_args(argv)

    counted = [s for s in SCENARIOS if s.derivation in DERIVATION_CLASSES and s.note.strip()]
    uncounted = [s for s in SCENARIOS if s not in counted]

    rows = []
    for scenario in counted:
        passed, observed, expected, detail = _evaluate(scenario)
        # `leader_credible` is the label the design record actually consumes; assert
        # the label agrees with the value on every value-bearing scenario.
        label_ok = True
        label_detail = ""
        if scenario.identity is None and expected is not None and scenario.label_check:
            want = expected >= 0.90
            got = leader_credible(
                scenario.candidate,
                scenario.baseline,
                coupled=scenario.coupled,
                coupling=scenario.coupling,
            )
            if observed is None:
                # A refused probability must yield a refused LABEL — not False. A False
                # asserts "the leader changed but too thinly", which is a different
                # claim from "we cannot tell".
                label_ok = got is None
                label_detail = f"label={got} (expect None)"
            else:
                label_ok = got == want
                label_detail = f"label={got} (expect {want})"
            passed = passed and label_ok
        rows.append((scenario, passed, observed, expected, detail, label_detail))

        if not args.quiet:
            mark = "PASS" if passed else "FAIL"
            target = (
                f"{expected:.12f}" if isinstance(expected, float) else "identity"
            )
            if detail:
                extra = detail
            elif observed is None:
                extra = "None"
            else:
                extra = f"{observed:.12f}"
            print(f"  [{mark}] {scenario.name:<42} {scenario.derivation:<24} {extra}")
            if not passed:
                print(f"         derived {target}  tolerance {scenario.tol:g}")

    passing = sum(1 for row in rows if row[1])
    failures = [row for row in rows if not row[1]]

    by_class: dict[str, list[int]] = {}
    for scenario, passed, *_ in rows:
        bucket = by_class.setdefault(scenario.derivation, [0, 0])
        bucket[0] += 1
        bucket[1] += int(passed)

    print()
    print("=" * 78)
    print(f"scenarios declared : {len(SCENARIOS)}")
    print(f"counted (derivation): {len(counted)}")
    if uncounted:
        print(f"NOT COUNTED        : {len(uncounted)} -> {[s.name for s in uncounted]}")
    print(f"passing            : {passing}/{len(counted)}")
    print("by derivation class:")
    for name in DERIVATION_CLASSES:
        if name in by_class:
            total, ok = by_class[name]
            print(f"  {name:<24} {ok}/{total}")
    catchers = [s.name for s in counted if s.bug_class_catcher]
    print(f"bug-class catchers : {len(catchers)} -> {catchers}")

    legacy_failures: dict[str, list[str]] = {}
    if args.show_legacy and counted:
        print()
        print("=" * 78)
        print("THE SAME EXPECTATIONS AGAINST THE HISTORIC RECIPES")
        print("(these recipes are never a source of an expected value)")
        for label, fn in LEGACY.items():
            misses: list[str] = []
            for scenario in counted:
                if scenario.identity is not None:
                    continue
                if scenario.coupled and "coupled" not in label:
                    continue
                if not scenario.coupled and "coupled" in label:
                    continue
                try:
                    got = float(fn(scenario.candidate, scenario.baseline))
                except Exception as exc:  # a recipe that cannot produce the number at all
                    misses.append(f"{scenario.name} (raised {type(exc).__name__})")
                    continue
                # ⛔ POLARITY, not `>`. `abs(nan - expected) > tol` is FALSE, so a legacy
                # recipe returning NaN was silently counted as a PASS and dropped from the
                # demonstrator — the one number this section exists to show failing (the
                # `inf/inf` -> NaN of TRAP 4, the raw weight sum overflowing: e.g.
                # `(1500,1)` against `(2,3)` at a fixed n=8) simply vanished. `not (a <= tol)`
                # makes NaN a miss, which is the same allow-list polarity `_evaluate` uses.
                if not (abs(got - float(scenario.expected)) <= scenario.tol):
                    misses.append(
                        f"{scenario.name}: {got:.6g} vs {scenario.expected:.6g}"
                    )
            legacy_failures[label] = misses
            print(f"\n  {label}:")
            for miss in misses:
                print(f"    FAILS {miss}")
            if not misses:
                print("    (passes every applicable scenario)")

    print()
    if failures or uncounted:
        print(f"EVAL RED — {len(failures)} carried scenario(s) failed.")
        return 1
    print("EVAL GREEN — every counted scenario has an independent derivation and passes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
