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
``docs/architecture/DECISION-REVERSAL.md`` §4.2's ``P(B>A)`` recipe was reviewed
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
  metamorphic-identity   A relation that must hold whatever the value is:
                         coupling->0 reproduces the independent form; and
                         P(B>A)+P(A>B) = 1.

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
from scipy.special import betainc

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))

from tortoise.confidence_comparison import (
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


# ─────────────────────────────────────────────────────────────────────────────
# Scenario model
# ─────────────────────────────────────────────────────────────────────────────

DERIVATION_CLASSES = (
    "analytic-exact-sum",
    "analytic-symmetry",
    "analytic-closed-form",
    "normal-approximation",
    "independent-quadrature",
    "brute-force-2d",
    "metamorphic-identity",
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


def _ident_coupling_to_independent(candidate, baseline, coupling=0.0, tol=1e-6):
    """coupling -> 0 makes the potential flat, so the coupled form IS the independent one."""
    coupled_value = coupled_probability_of_superiority(
        candidate, baseline, coupling=coupling
    )
    independent_value = probability_of_superiority(candidate, baseline)
    return coupled_value, independent_value, tol


def _ident_complement(candidate, baseline, tol=1e-9):
    forward = probability_of_superiority(candidate, baseline)
    reverse = probability_of_superiority(baseline, candidate)
    return forward + reverse, 1.0, tol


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
        note="integer parameters, so the closed-form finite sum gives an exact rational (P is 1 minus ~1e-60).",
        tol=1e-12,
    ),
    Scenario(
        name="one-option-near-certain-reversed",
        candidate=(1.0, 200.0),
        baseline=(200.0, 1.0),
        expected=exact_sum((1, 200), (200, 1)),
        derivation="analytic-exact-sum",
        note="the same pair with the roles swapped — the low-probability side of the exact rational.",
        tol=1e-15,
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
        expected=0.917302147873,
        derivation="independent-quadrature",
        note="the design record's own worked example; adaptive quad with an explicit Beta weight, cross-checked against scipy.integrate.quad on the plain integrand to 8 digits in the #14909 review.",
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
        note="uniform baseline: INT a*x^(a-1) * x = a/(a+1) = 9/10 exactly — a value sitting ON the 0.90 bar.",
        tol=1e-12,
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
    # ── metamorphic anchors (no reference value needed) ──────────────────────
    Scenario(
        name="complement-identity",
        candidate=(8.1, 1.9),
        baseline=(5.4, 4.6),
        expected=None,
        derivation="metamorphic-identity",
        note="P(B>A) + P(A>B) must be 1: the two are complementary over a continuous pair.",
        identity=lambda: _ident_complement((8.1, 1.9), (5.4, 4.6)),
        tol=1e-9,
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


def _evaluate(scenario: Scenario) -> tuple[bool, float, float | None, str]:
    """(passed, observed, expected, detail)."""
    if scenario.identity is not None:
        left, right, tol = scenario.identity()
        return abs(left - right) <= tol, left, right, f"identity: {left:.12f} vs {right:.12f}"
    observed = _observed(scenario)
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
        if expected is not None:
            want = expected >= 0.90
            got = leader_credible(
                scenario.candidate,
                scenario.baseline,
                coupled=scenario.coupled,
                coupling=scenario.coupling,
            )
            label_ok = got == want
            label_detail = f"label={got} (expect {want})"
            passed = passed and label_ok
        rows.append((scenario, passed, observed, expected, detail, label_detail))

        if not args.quiet:
            mark = "PASS" if passed else "FAIL"
            target = (
                f"{expected:.12f}" if expected is not None else "identity"
            )
            extra = detail or f"{observed:.12f}"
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
                if abs(got - float(scenario.expected)) > scenario.tol:
                    misses.append(
                        f"{scenario.name}: {got:.6f} vs {scenario.expected:.6f}"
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
