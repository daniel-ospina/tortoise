"""P(candidate > baseline) for two Beta beliefs — the VALIDATED arithmetic (#14923).

Why this module exists
----------------------
``docs/architecture/SUPPORT-DRIFT.md`` §4.2 labels a log line
``leader_credible`` from ``P(leader_now > leader_prev)``. That is a Beta
"probability of superiority":

    P(candidate > baseline) = INTEGRAL_0^1 f_candidate(x) * F_baseline(x) dx

The document's recipe for it was reviewed and found scaled by the quadrature
weight sum (#14909 review, #14923). The reported scale factor was ONE symptom.
``eval/confidence-comparison/`` carries a scenario for each trap below, and each
expected value there is derived independently of this module.

The traps this module is built to survive (each measured)
---------------------------------------------------------
1. **The weights are UN-NORMALISED.** ``quadrature.gauss_jacobi_01`` returns the
   raw Beta-kernel weights, which sum to ``2**(a+b-2) * B(a,b)`` — not to 1. A
   plain weighted sum is not a probability. On the design record's fixture
   (``baseline=Beta(5.4,4.6)``, ``candidate=Beta(8.1,1.9)``) it returns
   ``3.8398587`` where the answer is ``0.9173021``. The factor is the
   *candidate's* own weight sum, so it lands on both sides of 1: a mid-mean
   ``Beta(6,6)`` candidate (sum ``0.369``) makes a true ``0.908`` read
   ``0.335`` — a silent miss, because a deflated value still looks like a
   probability.
2. **The grid and the CDF must come from DIFFERENT distributions.**
   ``P(candidate > baseline) = INTEGRAL f_candidate * F_baseline``. The inverted
   pairing returns ``1 - P`` (``0.0826978`` on the fixture), which still looks
   like a probability; pairing a distribution with itself returns exactly
   ``0.5``, which is the giveaway.
3. **A fixed node count is not convergence.** At ``n=8`` two IDENTICAL options
   read ``0.500033`` instead of ``0.5`` (``P(B>A) + P(A>B) = 1.0000667``, and
   ``1.0003892`` on ``Beta(80,1.5)``), and the error on a steep pair is not
   uniformly small: ``4.7e-3`` for ``candidate=Beta(3,1)`` against
   ``baseline=Beta(66.7574,1.9)`` (exact ``0.0796282``), ``2.1e-2`` for
   ``Beta(12,1)`` against ``Beta(300,1.2)`` — far more than the ``5.1e-5``
   separating a near-bar pair's ``n=8`` reading from the ``0.90`` bar.
4. **The raw weight sum itself overflows.** ``sum(w) = 2**(a+b-2) * B(a,b)``
   leaves the double range once ``a+b`` exceeds ~1035 for a skewed belief (a
   ``Beta(1500, 1)`` posterior — a perfectly ordinary well-evidenced certainty —
   gives ``sum(w) = inf``). Dividing by it yields ``inf/inf = nan``, and a naive
   ``min(1.0, max(0.0, nan))`` clamp turns that into ``0.0``: a credible option
   reported as certainly not credible. ⇒ two rules, in this order: a grid whose
   RAW weights are already ``inf`` cannot be rescued by any normalisation
   (``w / max(w)`` is ``inf/inf``), so it makes that orientation unusable; and a
   FINITE grid is converted to a probability measure by scaling on its maximum
   before summing, so the running sum cannot itself leave the double range.
5. **High-order grids go bad, silently.** ``roots_jacobi`` returns non-finite
   nodes/weights for large ``beta`` at high order (measured: first failing ``n``
   is 310 for ``(9, 991)`` and 204 for ``(2600, 2400)``). ⇒ every grid is
   checked for finiteness, and a bad grid is treated as "this orientation is
   unusable", never as a number.

The self-check, and why it REFUSES rather than guesses
------------------------------------------------------
A fixed-order rule cannot resolve an integrand with an endpoint singularity — a
baseline (or candidate) with ``a < 1`` makes its CDF's derivative infinite at 0 —
and no amount of refinement hides that: the sequence simply stops moving
somewhere wrong. So this module computes the probability in BOTH orientations,

    direct      = INTEGRAL f_candidate * F_baseline      (= the answer)
    complement  = INTEGRAL f_baseline  * F_candidate      (= 1 - the answer)

refines each until it stops moving, and then requires the two to agree. If
neither orientation converges, or they converge to values that are not
complementary, the answer is **not known** — and the module returns ``None``
(or raises, with ``strict=True``) instead of a plausible-looking probability.

⛔ **And when only ONE orientation converges, that value is returned with NO
agreement test at all** — there is nothing to agree it with. That mixed path is the
one answer route in this module that carries no cross-check, and it is stated here
rather than left to be inferred from the code: a caller who needs a verified number
must treat a single-orientation answer as a different grade of evidence. It is
reachable and measured — the coupled form on ``(0.7,1.0)`` against ``(0.5,3.0)``
returns ``0.7694053861`` where a 2-D ``dblquad`` of the same joint reads
``0.7694032325`` — ``2.2e-6`` apart, which is UNDER ``COUPLED_AGREEMENT_TOL`` (``1e-5``),
so even the both-orientations test would not have flagged it — and the independent form on
``(0.5,1.5)`` against ``(1.0,900.0)`` takes the same path and reads ``0.9624134545``
against an independent ``0.9624134545`` (``4.7e-12``). So the path is NOT systematically
wrong — it is simply unchecked, which is why the grade matters: ``2.2e-6`` of drift went
unseen on one pair and ``4.7e-12`` on another, and nothing in the return value
distinguishes them.

That is deliberate: the failure this lane was opened for was a number that looked
like a probability and was not. A refusal is visible; a deflation is not.

Measured reachable pairs this refuses, with the CAUSE named for each, because the
causes are not interchangeable:
``candidate=Beta(0.2,0.3)`` against ``baseline=Beta(0.1003,30.116)`` — the true
value is ``0.896765`` and neither orientation converges, so the module reports
nothing rather than the ``0.9007`` a cap-exit used to return. ⛔ The bound is
NOT ``alpha < 0.3``: ``Beta(0.5,0.5)`` against ``Beta(66.7574,1.9)`` also
refuses in both orientations, and every one of its four parameters is ≥ 0.5.

⛔ Two further causes, neither an endpoint singularity, and both measured.
``Beta(1,1e5)`` against ``Beta(1,1)`` is refused because its ``a+b`` is ``1e5``,
so the raw weights are ``inf`` at EVERY order and that orientation is unusable
outright (trap 4) — the surviving orientation then plateaus at exactly ``1.0``,
so the answer would have been ``0.0`` against a truth of ``1e-5``. And
``Beta(1,1000)`` against ``Beta(300,1)`` — every parameter ≥ 1, BOTH grids finite,
truth ``1000*B(301,1000) = 3.9e-304`` — is refused on the resolution rule alone,
because no figure at that scale can be certified above ``tol``. (``Beta(1,1e3)``
against ``Beta(1,1)`` is answered ``9.99000999e-4``: small is not the same as
unresolvable.)

⛔ A FOURTH cause, and it is the only one whose remedy is a LOOSER ``tol``: every grid
finite, every estimate agreeing with its neighbours, and ``tol`` still tighter than the
rule's own floating-point noise. ``candidate=(0.05,0.5)`` against ``Beta(1,1)`` is the
witness — truth ``0.0909090909090909``, the ``n=8`` estimate already exact to ``2e-15``,
and ``DEFAULT_TOL`` refuses it while ``tol=1e-10`` answers ``0.09090909092``. The refusal
says so, because a caller sent to "raise the node cap" for this class is sent to a knob
that cannot help. Measured over a 968-pair grid — candidate ``alpha``, ``beta`` ∈
{0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.7, 1, 2, 3, 5} x baseline ``Beta(A,1)``, ``A`` ∈
{1, 2, 3, 4, 6, 8, 10, 20}, truth by the closed-form Beta moment — **18** pairs are
refused at ``DEFAULT_TOL`` (17 of them with the noise-floor cause), all 18 answer at
``tol=1e-10``, and **none** of the 968 is answered wrongly at either tolerance.

The coupled (NAND) form
-----------------------
``P(c_b > c_a)`` under a joint belief ``p(c_a, c_b) PROPORTIONAL TO
f_a(c_a) f_b(c_b) phi(c_a, c_b)``. ``quadrature.tilted_moments`` cannot produce
it (it returns MARGINAL moments), and an upper-triangle sum on the product grid
is a step discontinuity in a Gauss rule (~1e-2 wrong). This module integrates the
candidate out over ``[c_a, 1]`` per outer node, in a variable that carries the
candidate kernel's ``(1-u)**(b_c-1)`` endpoint weight EXACTLY, so exponential
convergence survives a ``b_c < 1`` candidate. It calls ``quadrature.phi_nand``
rather than re-spelling the potential, so a change to the mechanism (#12067)
cannot leave this file computing a retired one.

What this module deliberately does NOT do
-----------------------------------------
* No EP potential changes (#12067), no confidence-propagation changes (#7813).
* No decision about what the bar means, and no rank-stability claim: a pairwise
  probability is the field's standard answer for a TWO-option decision and is not
  a stability measure for a multi-option ranking.
* It is not for comparing the SAME option across two sweeps. Two posteriors of
  one option, one derived from the other's evidence, are not independent, so the
  independence integral does not answer that question. Pass two DISTINCT options
  (a flip) — the only case §4.2 reads ``leader_credible`` in.

Cost: a few hundred ``betainc`` evaluations for the independent form. The coupled
form is ``n * m`` exponentials PER ORIENTATION, and its cost is quoted by case
because one figure does not cover it (measured here, min of 5 runs, load ~6):
**~17 ms** for a pair that accepts at ``n=128, m=256`` (the design fixture),
**~90 ms** when one partner is singular (``(0.5,0.5)`` against ``(1,37.8)``),
and **~135-150 ms** when BOTH orientations run to the caps — the refusal class,
e.g. ``(0.2,0.3)`` against ``(0.1003,30.116)``. ⛔ The ``n * m`` product is the
FINAL inner grid only: one accepted call builds sixteen phi grids — eight per
orientation, the ``n x n`` inner grid and the ``g`` kernel at each of the four
doublings — so the exponential count a caller pays is ``130,560`` at the design
fixture, not ``32,768``.
Both forms are per pair, and neither is on a hot path (the module has no product
caller).

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import math

import numpy as np

from tortoise.heavy_imports import import_scipy_special
from tortoise.quadrature import gauss_jacobi_01, phi_nand

_special = import_scipy_special()

#: Refinement bounds. `MIN_NODES` is the design record's own convention (n_quad=8);
#: it is a STARTING point, not the answer (trap 3). The caps bound the cost of a
#: pair the rule cannot resolve — and hitting a cap without convergence now
#: produces a refusal, never a number (see `_refine`).
MIN_NODES = 8
MAX_NODES = 512
#: A convergence test that compares only two CONSECUTIVE estimates can accept a
#: step that never had a chance to see the answer, and that is not a precision
#: limit — it is a wrong number. Measured on `(3,1)` vs `(6000,3)`, whose true
#: value is `1.4983e-3`: the `n=8` estimate is `2.9e-40` and `n=16` is `7.0e-12`,
#: whose DIFFERENCE (`7.0e-12`) satisfies the absolute `1e-11` test, so the loop
#: returned a value `2e8` times too small. A step from nothing to nothing is not
#: evidence of convergence, so this many doublings must pass before a convergence
#: test may be believed. It costs a few extra grids and removes the class.
MIN_REFINEMENTS = 3
DEFAULT_TOL = 1e-11
#: Two orientations must agree this closely before either is reported.
AGREEMENT_TOL = 1e-7
#: The coupled form's two orientations are compared more loosely: one partner being
#: singular (e.g. `Beta(0.5,0.5)` next to `Beta(1,37.8)`) costs its outer rule accuracy,
#: measured at 8.8e-7 of complement drift, while the well-conditioned pairs measured stay
#: under 3e-12. `1e-5` still refuses a pair whose orientations drift past the bound —
#: measured 2.7e-5 for `Beta(5,0.5)` against `Beta(20,0.5)` — so the looser bound buys the
#: singular case and keeps the refusal for anything that drifts further.
#: ⛔ Do NOT read a refusal here as "the two orientations computed different truths": on
#: that measured pair each orientation is within `1.5e-5` of an independent 2-D dblquad
#: (`0.10057627`) and their mean is within `7.3e-7`, so the drift is numerical noise at the
#: bound rather than a disagreement about the answer.
COUPLED_AGREEMENT_TOL = 1e-5

MIN_INNER = 32
MAX_INNER = 1024

#: A `tol` inside this band of the value, that the loop still never met, is reporting the
#: GRID's floating-point noise floor rather than an unresolved integrand — the estimates all
#: agree to this band while their step-to-step difference stays above `tol`. Measured on
#: `candidate=(0.05,0.5)` against `Beta(1,1)`, whose `n=8` estimate is already exact to
#: `2e-15` (truth `0.0909090909090909`): at `DEFAULT_TOL` the consecutive-n differences
#: read `1.5e-13  1.8e-12  1.6e-11  9.4e-11  1.2e-11  5.4e-9` (measured, in that order and
#: NOT monotone), so no step ever passes, and the module refused a pair it had already
#: answered correctly; at `tol=1e-10` the same call returns `0.09090909092`. Measuring the
#: SPREAD across orders is what separates this cause from a genuinely unresolved
#: integrand, whose estimates do not agree with each other at all.
NOISE_FLOOR_BAND = 1e-7


class SuperiorityUnverifiable(ArithmeticError):
    """Raised (with ``strict=True``) when the probability could not be established.

    The estimator refuses rather than return a value it cannot justify: the class of
    bug this lane exists for is a number that looked like a probability and was not.
    """


def _validate(belief, role: str) -> tuple[float, float]:
    """A Beta posterior is ``alpha > 0`` and ``beta > 0`` — nothing else is a belief.

    A caller that passes a non-positive count gets a ``ValueError`` rather than a
    plausible-looking probability. `roots_jacobi` raises for these anyway, and a
    silent fallback (``_beta_mean`` answers 0.5 for a degenerate pair) would make an
    unrankable option look like a tie — the failure §4.2's
    ``insufficient_measured_options`` exists to prevent.
    """
    try:
        alpha, beta = float(belief[0]), float(belief[1])
    except (TypeError, IndexError, ValueError) as exc:
        raise ValueError(f"{role} belief must be an (alpha, beta) pair, got {belief!r}") from exc
    if not (math.isfinite(alpha) and math.isfinite(beta)):
        raise ValueError(f"{role} belief has a non-finite parameter: {(alpha, beta)!r}")
    if alpha <= 0.0 or beta <= 0.0:
        raise ValueError(
            f"{role} belief has a non-positive parameter: {(alpha, beta)!r} "
            "(a Beta posterior requires alpha > 0 and beta > 0)"
        )
    return alpha, beta


def _probability_weights(n: int, alpha: float, beta: float) -> tuple[np.ndarray, np.ndarray] | None:
    """Gauss-Jacobi nodes and NORMALISED (probability) weights for ``Beta(alpha, beta)``.

    ``gauss_jacobi_01`` returns the raw kernel weights, which sum to
    ``2**(a+b-2) * B(a,b)`` — trap 1 — and that sum leaves the double range for a
    skewed belief with ``a+b`` over ~1035 — trap 4. ⛔ Scaling on the maximum only
    rescues a FINITE grid: when the raw weights are already ``inf`` the scale is
    ``inf`` too and ``w / max(w)`` is ``nan``, so the finiteness check below runs
    first and a non-finite grid is refused outright. For a finite grid, scaling
    before the sum keeps every intermediate bounded, and the result still
    satisfies ``E[g] = sum(p * g)`` because a common factor cancels in the ratio.

    Returns ``None`` for a grid that is not finite (trap 5) — the caller treats that
    orientation as unusable rather than as a number.

    ⛔ The FINITENESS/POSITIVITY refusals along the weight -> grid -> value path are LAYERED,
    and measured NO SINGLE MEMBER OF THAT CHAIN IS INDIVIDUALLY LOAD-BEARING: disabling any one
    of them changes no printed value and reddens no eval row. That covers the three refusals
    here, ``_at``'s refusal of a non-finite weighted sum, and ``_coupled_one``'s
    finite/positive/shape checks — each catches a class the others also catch, which is the
    point: they are mutually redundant by design. What IS pinned is the OBSERVABLE contract (an
    overflowing grid is refused, never a number), by ``non-finite-grid-large-beta``,
    ``overflow-regime-skewed-*`` and ``coupled-identical-overflowing-weights``. The checks are
    kept in this order so the refusal happens at the grid where the defect is detectable rather
    than after a ``nan`` has propagated through a ``betainc`` call.

    ⛔ ``_refine``'s CAP EXIT is NOT part of that chain and must never be read as one: it is a
    convergence-BUDGET refusal, not a finiteness check, and it is LOAD-BEARING twice over.
    Disabling the refusal alone (returning the plateau instead) reddens
    ``endpoint-singular-candidate`` and ``endpoint-singular-degenerate-candidate``; deleting the
    branch outright makes the eval HANG (measured: no termination, 8 scenarios never return),
    because it is also the loop's only other terminator — ``n`` saturates at ``max_nodes``, so
    ``n = min(n * 2, max_nodes)`` never advances.
    """
    x, w = gauss_jacobi_01(n, alpha, beta)
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(w))):
        return None
    largest = float(np.max(np.abs(w)))
    if not math.isfinite(largest) or largest <= 0.0:
        return None
    w = w / largest
    total = float(np.sum(w))
    if not math.isfinite(total) or total <= 0.0:
        return None
    return x, w / total


def _at(weight_side, cdf_side, n: int) -> float | None:
    """``P(cdf_side <= weight_side)`` on an ``n``-node grid, or ``None`` if unusable.

    ``P(candidate > baseline) = P(baseline <= candidate)``, so the ANSWER is
    ``_at(candidate, baseline, n)`` — the candidate supplies the nodes/weights and the
    baseline supplies only the CDF (trap 2).
    """
    grid = _probability_weights(n, weight_side[0], weight_side[1])
    if grid is None:
        return None
    x, p = grid
    value = float(np.sum(p * _special.betainc(cdf_side[0], cdf_side[1], x)))
    return value if math.isfinite(value) else None


def _refine(
    weight_side, cdf_side, *, tol: float, max_nodes: int
) -> tuple[float | None, int, str]:
    """Double ``n`` until the value stops moving. Returns ``(value, n, cause)``.

    ``cause`` is ``""`` on success, and otherwise names WHY there is no answer:
    ``"resolution"`` (converged, but at or below ``tol``), ``"noise-floor"`` (every grid
    finite, estimates mutually consistent inside :data:`NOISE_FLOOR_BAND`, but ``tol`` is
    tighter than the rule's own noise), or ``"cap"`` (the budget ran out and the estimates
    do not agree). The causes are not interchangeable: they send a caller to different
    remedies, and naming the wrong one is the defect
    ``coupled-refusal-cause-is-the-grid-not-convergence`` exists for.
    """
    previous = None
    history: list[float] = []
    n = MIN_NODES
    refinements = 0
    while True:
        current = _at(weight_side, cdf_side, n)
        if current is not None:
            history.append(current)
        if (
            current is not None
            and previous is not None
            and refinements >= MIN_REFINEMENTS
            and abs(current - previous) <= tol * max(1.0, abs(current))
        ):
            if abs(current) > tol:
                return current, n, ""
            # ⛔ NO ANSWER AT OR BELOW THE RESOLUTION LIMIT. A converged value that is
            # itself `<= tol` cannot be certified, and no finite confirmation can rescue
            # it: a sequence climbing from a plateau satisfies the absolute test at every
            # step (each step is smaller than `tol`), and a TEMPORARY plateau can satisfy
            # even a relative confirmation. Measured on `candidate=(3,2)` against
            # `baseline=(N,1)`, whose truth is `12/((N+3)(N+4))` exactly; the test first
            # fires at `n=64` (`MIN_NODES * 2**MIN_REFINEMENTS`) and the value it STOPS ON
            # there is:
            #   N=30000   stopped on 1.4866e-16   (truth 1.333e-8,   9e7 too small)
            #   N=60000   stopped on 1.5476e-27   (truth 3.3329e-9,  2.2e18 too small)
            #   N=300000  stopped on 2.1347e-115  (truth 1.3333e-10, 6.2e104 too small)
            # ⛔ ALL THREE COME FROM THIS ONE LOOP. An earlier implementation spent one
            # extra, FINER confirmation grid before returning, so it stopped one doubling
            # later, at `n=128`, on `2.0789e-12` and `4.76e-35`; the `1600x` ratio belongs
            # to THAT pair (`3.3329e-9 / 2.0789e-12`) and not to the `n=64` value above.
            # Those two are quoted as history by the eval's
            # `premature-convergence-deeper-climb` note — do not graft them onto this loop.
            # Every stopped figure is an unjustified number by this module's own
            # tolerance standard, i.e. exactly what the module exists to refuse. So the
            # answer is a REFUSAL: `tol` is the resolution of the instrument, and a
            # probability that cannot be shown to exceed it is not reported. (An exactly
            # symmetric pair is still answered `0.5` by the identity, before any grid.)
            return None, n, "resolution"
        if current is not None:
            previous = current
        if n >= max_nodes:
            # A cap exit is NOT an answer (trap 3, and both review passes on this
            # module measured a cap exit returning a plausible wrong probability).
            # ⛔ WHICH cap exit it is decides the message, and the two are NOT
            # interchangeable: estimates that AGREE with each other while `tol` cannot
            # fire mean the tolerance is under the rule's own noise floor (a LOOSER tol
            # answers it), whereas estimates that disagree mean the integrand is
            # genuinely unresolved. Measured: `(0.05,0.5)` against `Beta(1,1)` is refused
            # at `DEFAULT_TOL` on a value its first grid already had, and answers at
            # `tol=1e-10`. ⛔ The branch is a HEURISTIC and it is not complete: some
            # small-parameter pairs ALSO answer at a looser `tol` — measured on
            # `candidate=(0.2,0.2)` against `baseline=(1.5,1)`, which is refused at
            # `DEFAULT_TOL`, answers `0.456480440645` at `tol=1e-10`, and is answered by NO
            # node cap (1024/4096/16384 all refused) — which is why the cap message offers
            # `tol` as the second remedy instead of implying the cap is the lever.
            if len(history) >= 2:
                spread = max(history) - min(history)
                # ⛔ RELATIVE, with a floor only against a division by zero — `max(1.0, |v|)`
                # made this test ABSOLUTE for every probability (`v <= 1`), so a pair whose
                # estimates disagreed by 1e-2 RELATIVE was certified as "agreeing". Measured on
                # `candidate=(0.05, 600)` against `(1.5, 1)` (truth `3.1039675055e-06`): the
                # estimates span `3.070409e-06 .. 3.103882e-06`, an ABSOLUTE spread of
                # `3.35e-08` — under the old test that passed the band and the refusal told the
                # caller the estimates "agree to 1e-07 relative" while they disagreed by 1.1e-2.
                scale = max(abs(history[-1]), 1e-12)
                if spread > tol and spread <= NOISE_FLOOR_BAND * scale:
                    return None, n, "noise-floor"
            return None, n, "cap"
        n = min(n * 2, max_nodes)
        refinements += 1


def _estimate(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    tol: float,
    max_nodes: int,
) -> tuple[float | None, str]:
    """The cross-checked estimate, with the reason string for a refusal."""
    direct, n_direct, why_direct = _refine(candidate, baseline, tol=tol, max_nodes=max_nodes)
    complement, n_complement, why_complement = _refine(
        baseline, candidate, tol=tol, max_nodes=max_nodes
    )

    if direct is not None and complement is not None:
        drift = abs(direct + complement - 1.0)
        if drift > AGREEMENT_TOL:
            return None, (
                f"the two orientations disagree: P={direct:.12f} and 1-P={1.0 - complement:.12f} "
                f"differ by {drift:.2e} at n={n_direct}/{n_complement}"
            )
        # Both are consistent; average them, which cancels their residual errors.
        return 0.5 * (direct + (1.0 - complement)), "both orientations"
    if direct is not None:
        # ⛔ THE RESOLUTION RULE IS TWO-SIDED, and this path needs its TOP end. `_refine`
        # refuses a converged value at or below `tol`, but a plateau at exactly `1.0` moves by
        # ZERO, so it satisfies the convergence test trivially — and when the OTHER
        # orientation is unusable there is no cross-check at all. Measured, this returned a
        # confident wrong number: `(0.05,0.5)` against `Beta(1, 3e6)` answers
        # `0.9999999999999999` where the closed form `1 - B(a,b+B)/B(a,b)` gives `0.567443`,
        # an error of `4.3e-01` that also flips `leader_credible` True. The 968-pair grid
        # cannot see it (its baselines are `Beta(A,1)`, the mirror family whose plateau lands
        # near 0 and is therefore caught).
        # A value at the top is only credible when the other orientation CONFIRMED a zero
        # complement — a "resolution" cause, which is a measured zero, not an absence.
        # Measured as preserved: `(200,1)` against `(1,200)` still answers `1.0` (its complement
        # cause IS "resolution" — a confirmed zero). `(1500,1)` against `(2,3)` still answers
        # `0.9999999929313823`, but NOT through this branch: its direct orientation is itself a
        # cap exit, so the value comes from the COMPLEMENT branch as `1 - 7.0686e-09`, which has
        # its own bottom-end test.
        if direct >= 1.0 - tol and why_complement != "resolution":
            # \u26d4 THE TRADE, and the CLASS it costs — stated rather than implied. The refused
            # set is EXACTLY {direct saturated at 1.0} \u2227 {the complement's grid is unusable}.
            # The unusable branch is the RAW Gauss-Jacobi weight sum `2**(alpha+beta-2)*B(a,b)`
            # leaving the double range \u2014 for the `Beta(1,B)` / `Beta(A,1)` families measured
            # here that is `alpha+beta` past ~1035, but a SKEWED belief crosses earlier:
            # `Beta(0.05, 1030)` is already unusable at `alpha+beta = 1030.05`. So the cost is not a sample of
            # odd pairs, it is a REGIME \u2014 and the exact refused set is {direct saturated at 1.0
            # WITHIN tol} \u2227 {complement unusable}, which is narrower than "every certainty in
            # the regime": measured, `(5,5)` against `Beta(1,1036)` sits `1.2e-11` below the top
            # (below `1 - tol`), so the guard does not fire and it is answered `0.999999999987750`
            # with the correct label. Every certainty that DOES saturate is refused, and
            # `leader_credible` returns None where the truth is True.
            # Measured on 200 near-certain pairs (candidate alpha,beta in {0.05,0.5,1,2,5} x
            # {0.5,1,2,5}; baselines Beta(1,B) with B in {1e3..3e6} and Beta(A,1) with A in
            # {50..1e4}): 25 answers removed that were WRONG by up to 5.116e-01, and 27 removed
            # that were right to 1e-9 — every one of the 27 in the unusable-complement regime.
            # A broader sweep of that regime finds more, and none of them is recoverable by
            # asking the complement for a cheaper value: its GRID is what overflows, so
            # `_at(baseline, candidate, ...)` is `None` there too (an attempt at exactly that is
            # why this comment exists). The module's doctrine decides the trade: a refusal is
            # visible and a caller records the ABSENCE of a label, whereas a 1.0 that might be
            # 0.567 is the defect class this whole lane exists for.
            return None, (
                f"candidate-weighted only, at the TOP resolution limit (n={n_direct}) — the "
                "estimate saturated at 1.0 and the other orientation gave no confirming "
                "complement (its grid overflows, so the pair cannot be told from a certainty)"
            )
        return direct, f"candidate-weighted only (n={n_direct})"
    if complement is not None:
        # ⛔ The resolution test must apply to the value RETURNED, not only to the
        # orientation that produced it. A complement can plateau at exactly `1.0`
        # (zero movement satisfies the absolute test trivially), so `1.0 - complement`
        # is `0.0` — and measured, `P((1,1e5) > (1,1))` came back `0.0` against a truth
        # of `9.9999e-6`, i.e. a wrong number emitted by the one path that never looked
        # at its own answer.
        value = 1.0 - complement
        if abs(value) <= tol:
            return None, f"baseline-weighted only, at the resolution limit (n={n_complement})"
        return value, f"baseline-weighted only (n={n_complement})"
    # ⛔ NEITHER ORIENTATION ANSWERED — and WHY is not one thing. ``_refine`` names three
    # causes (resolution / noise-floor / cap), but it cannot name the fourth, because an
    # orientation whose raw Gauss-Jacobi weights are ``inf`` looks to the loop exactly like
    # one that is merely still moving: ``_at`` is ``None`` at every order, its history stays
    # empty, and the loop runs out of cap and reports ``"cap"``. So an unusable BELIEF is
    # reported as an unresolved INTEGRAND — sending the caller to a bigger cap that cannot
    # help, and (measured) to "typically a belief with alpha or beta below 1" when its alpha
    # is 100000. Measured before this branch, ``P((100000,1) > (1,1))`` said exactly that,
    # while the candidate-weighted weights were ``inf`` at n=8..512 and the survivor had
    # already stopped at n=64 below ``tol``. Usability is therefore probed at ``MIN_NODES``:
    # a grid that is not finite at the SMALLEST order cannot be rescued by any cap.
    # ⛔ This test runs BEFORE the noise-floor branch, because that branch's text asserts
    # "every grid was finite" — false when one orientation never had a finite grid at all.
    unusable = [
        name
        for name, (w, c) in (
            ("candidate-weighted", (candidate, baseline)),
            ("baseline-weighted", (baseline, candidate)),
        )
        if _probability_weights(MIN_NODES, w[0], w[1]) is None
    ]
    if unusable:
        if len(unusable) == 2:
            return None, (
                "neither orientation is USABLE at any order — each one's raw weight sum "
                f"overflows a double at n={MIN_NODES}, which is a property of the beliefs "
                "(`alpha+beta` past ~1035) and not of the order, so no cap can help"
            )
        # ⛔ The SURVIVOR is the other side. `unusable` names the orientation that failed, so a
        # candidate-weighted failure means the baseline-weighted (complement) run is the one that
        # answered — reading these two off the wrong branch reports the wrong orientation's n and
        # cause, which reads plausibly and is false.
        survivor_n = n_complement if "candidate-weighted" in unusable else n_direct
        survivor_cause = (
            why_complement if "candidate-weighted" in unusable else why_direct
        )
        # The survivor half is reported from ``_refine``'s OWN cause, never guessed — that is
        # the whole reason the cause channel exists.
        survivor = {
            "resolution": (
                f"the other orientation stopped at n={survivor_n} on a value at or below "
                f"tol={tol:g} (the instrument's RESOLUTION), so it refuses rather than report it"
            ),
            "noise-floor": (
                "the other orientation's estimates agreed with each other inside "
                f"{NOISE_FLOOR_BAND:.0e} relative but never met tol={tol:g} by n={survivor_n} — "
                "that class is answered by a LOOSER tol"
            ),
            "cap": (
                "the other orientation was still moving when the cap ran out at "
                f"n={survivor_n}, so the integrand is genuinely unresolved"
            ),
        }.get(
            survivor_cause,
            f"the other orientation produced no certifiable value by n={survivor_n}",
        )
        return None, (
            f"the {unusable[0]} orientation is UNUSABLE at every order — its raw weight sum "
            f"overflows a double at n={MIN_NODES}, which is a property of the belief "
            "(`alpha+beta` past ~1035) and not of the order, so no cap can help — and "
            f"{survivor}"
        )
    if "noise-floor" in (why_direct, why_complement):
        # \u26d4 This is NOT an unresolved integrand: every grid was finite and the estimates
        # AGREE with each other inside NOISE_FLOOR_BAND while `tol` stayed tighter than
        # their spread. Naming the integrand here would send the caller to a bigger cap
        # that cannot help, which is the defect this module's whole cause-naming doctrine
        # exists to prevent. The remedy is a LOOSER tol (down to the achievable floor), and
        # saying so is the point: raising tol is the fix for THIS class and the wrong move
        # for the resolution class, so the two messages must not be the same one.
        return None, (
            f"the estimates agree to within {NOISE_FLOOR_BAND:.0e} relative at every order "
            f"but never met tol={tol:.0e} by n={max_nodes} — this is the quadrature rule's "
            "own floating-point noise floor, not an unresolved integrand, so a LOOSER tol "
            "answers it (measured on candidate=(0.05,0.5) against Beta(1,1), which answers "
            "at tol=1e-10)"
        )
    return None, (
        f"neither orientation converged by n={max_nodes} — the integrand is not resolved "
        "at this order (typically a belief with alpha or beta below 1). A LARGER node cap "
        "cannot help; a LOOSER `tol` sometimes does — measured on candidate=(0.2,0.2) "
        "against baseline=(1.5,1), refused here and answered at tol=1e-10"
    )


def probability_of_superiority(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    tol: float = DEFAULT_TOL,
    max_nodes: int = MAX_NODES,
    strict: bool = False,
) -> float | None:
    """``P(candidate > baseline)`` for independent Beta beliefs — the INDEPENDENT form.

    ``candidate`` is the option whose posterior is under test (the design record's
    ``leader_now``); ``baseline`` is the reference (``leader_prev``). Both are
    ``(alpha, beta)``.

    Returns a probability in ``[0, 1]``, or ``None`` when the estimator cannot
    establish one (see the module docstring — a refusal is a result, and the caller
    must record it as one rather than as a label). Pass ``strict=True`` to raise
    :class:`SuperiorityUnverifiable` instead; either way no unjustified number is
    returned.

    Two identities hold to ``tol`` on a pair that converges: identical beliefs give
    ``0.5``, and ``P(B>A) + P(A>B) = 1``.

    ⛔ ``tol`` plays TWO roles, and they pull in OPPOSITE directions, so neither half may
    be read alone. (i) It is the RESOLUTION of the instrument: a probability at or below
    it is refused (the estimate cannot be shown to exceed its own tolerance), so raising
    ``tol`` suppresses SMALL answers. (ii) It is the CONVERGENCE criterion: a ``tol``
    tighter than the quadrature rule's own floating-point noise floor can never be met,
    so the refinement loop exhausts its budget and refuses a value it has already got
    right. Measured on ``candidate=(0.05, 0.5)`` against ``Beta(1,1)``, whose ``n=8``
    estimate is exact to ``2e-15``: at ``DEFAULT_TOL`` it refuses, and at ``tol=1e-10``
    it answers ``0.09090909092``. So for THAT class the remedy is a LOOSER ``tol`` (or a
    solver sized for the scale), while for a probability genuinely below ``tol`` no
    tolerance helps and the refusal is the answer. The refusal NAMES which of the two it
    hit — a caller must not read either as "the belief is badly shaped".

    Raises ``ValueError`` for a belief that is not a Beta posterior, and for a
    ``max_nodes`` below the minimum cap that lets the refinement test fire (a cap
    that small is not a tight budget, it is a silent disable).
    """
    cand = _validate(candidate, "candidate")
    base = _validate(baseline, "baseline")
    if cand == base:
        # Identical beliefs are symmetric, so the answer is EXACTLY one half by the
        # identity this function documents — and no grid should be trusted to
        # re-derive it. Measured: `Beta(1500,1)` against itself returned `None`
        # because its raw weights overflow, i.e. the estimator answered "cannot
        # tell" to a certainty. Short-circuit BEFORE the cap guard: an identity
        # needs no grid, so no node budget can make it unanswerable.
        return 0.5
    # A cap below the point where the refinement guard can accept is not a tight
    # budget, it is a silent disable: the estimator would answer `None` for every pair
    # it can still be ASKED ABOUT — the symmetry identity above answers BEFORE this
    # guard, so an identical pair is still `0.5` — and the refusal reason would blame
    # the caller's beliefs.
    # ⛔ The floor is the cap at which `MIN_REFINEMENTS` doublings still produce
    # DISTINCT grids, not `MIN_NODES * 2**MIN_REFINEMENTS`: the doubling CLAMPS at
    # the cap, so a cap inside the sequence makes the loop compare a grid with
    # ITSELF and report a vacuous convergence. Measured: the true minimum is 33
    # here (`_estimate(..., max_nodes=33)` returns the design fixture), while a
    # cap of 64 refused the legitimate range 33..63.
    minimum_cap = MIN_NODES * (2 ** (MIN_REFINEMENTS - 1)) + 1
    if max_nodes < minimum_cap:
        raise ValueError(
            f"max_nodes must be at least {minimum_cap} "
            f"(MIN_NODES * 2**(MIN_REFINEMENTS - 1) + 1 — the cap must admit "
            f"MIN_REFINEMENTS + 1 DISTINCT grids, or the loop converges against "
            f"itself), got {max_nodes!r}"
        )
    value, reason = _estimate(
        cand,
        base,
        tol=tol,
        # ⛔ HONOURED EXACTLY — no widening. `max_nodes` is validated above against the
        # minimum cap at which the refinement test can fire, so a cap in that range is a
        # legitimate budget and silently raising it to a larger one would make the
        # documented and the effective cap disagree (and would implement a different
        # policy than the coupled form, which honours its floors exactly).
        max_nodes=max_nodes,
    )
    if value is None:
        if strict:
            raise SuperiorityUnverifiable(
                f"P({cand} > {base}) could not be established: {reason}"
            )
        return None
    return float(min(1.0, max(0.0, value)))


def coupled_probability_of_superiority(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    coupling: float = 8.0,
    tol: float = DEFAULT_TOL,
    max_nodes: int = 128,
    max_inner: int = MAX_INNER,
    strict: bool = False,
) -> float | None:
    """``P(c_b > c_a)`` under a NAND contradiction potential — the COUPLED form.

    The joint belief over the pair is

        p(c_a, c_b)  PROPORTIONAL TO  f_a(c_a) f_b(c_b) phi(c_a, c_b)

    with ``phi`` from :func:`tortoise.quadrature.phi_nand` — the production potential
    and its default weight. A caller using ``compute_operator_weight`` passes that
    weight as ``coupling``.

    The region ``c_b > c_a`` is integrated by substituting
    ``c_b = c_a + (1 - c_a) * u`` for ``u`` in ``[0, 1]``, which turns the triangle
    into a rectangle, and the inner rule carries the candidate kernel's
    ``(1-u)**(b_c-1)`` endpoint weight in its WEIGHTS — so a ``b_c < 1`` candidate
    (whose density is singular at ``c_b = 1``) converges exponentially instead of
    biasing the answer. The naive upper-triangle sum this replaces is a step
    discontinuity in a Gauss rule and is measurably wrong (~1e-2) *and* fails the
    ``coupling -> 0`` limit below.

    Metamorphic anchors the eval asserts: ``coupling=0`` must reproduce
    :func:`probability_of_superiority` **where both forms' grids are finite**, and two
    IDENTICAL beliefs must give ``1/2`` exactly (the joint is symmetric).

    ⛔ **The form has a MEASURED CEILING on the candidate's `beta`, and it is a refusal rather than
    a wrong number.** The inner rule is a Gauss-Jacobi rule for the candidate's own endpoint factor,
    and `gauss_jacobi_01(m, 1, beta)` stops returning finite weights as `beta` grows. ⛔ **That
    ceiling is ORDER-DEPENDENT and FALLS with the order**, which is the part that is easy to get
    wrong: measured, the largest finite beta is ~1034 for `m <= 256`, ~518 at `m = 512` and ~303 at
    `m = 1024`. Since the refinement doubles `m` up to ``MAX_INNER`` (1024), the form's OPERATIVE
    ceiling is therefore **~303**, not ~1034 — a beta between those two refuses once the refinement
    reaches the higher orders, even though every grid the low orders built was finite. Consequence:
    the ``coupling=0`` anchor above is UNOBSERVABLE above that ceiling — the independent form still
    answers and this one does not (measured: candidate ``(1200,1140)`` against baseline
    ``(1176,1200)`` answers ``0.890189`` independently and ``None`` here; ``(300,900)`` against
    ``(1,1030)`` refuses the same way, at ``m = 512``). Raising ``max_inner`` cannot help and in
    fact LOWERS the ceiling. The refusal NAMES the order, the beta and the order-dependence; it is
    never reported as a convergence failure, and the two causes are not interchangeable.

    Returns a probability in ``[0, 1]``, or ``None`` (or a raise with
    ``strict=True``) when it cannot be established.
    """
    cand = _validate(candidate, "candidate")
    base = _validate(baseline, "baseline")
    if not (math.isfinite(coupling) and coupling >= 0.0):
        raise ValueError(f"coupling must be finite and >= 0, got {coupling!r}")
    if cand == base:
        # The joint is symmetric under swapping the two options, so the triangle
        # boundary has exactly half the mass: one half, from the identity this
        # function documents. Measured before this guard: identical
        # `Beta(1500,1)` (and `(0.01,0.01)`) returned `None` here while the
        # independent form answered `0.5` — the documented anchor says the two
        # must agree, so a grid must not get a vote on it.
        # ⛔ AND IT SITS BEFORE THE CAP GUARDS, exactly as in the independent
        # form (`probability_of_superiority` states the rule: "an identity needs no
        # grid, so no node budget can make it unanswerable"). It used to sit AFTER
        # them, so `coupled_probability_of_superiority((1,1),(1,1), max_nodes=1)`
        # raised `ValueError` on a certainty the independent form answers `0.5` — a
        # FALSE BLOCK, and a divergence between two forms whose docstring says the
        # identical-beliefs anchor is unconditional. Measured before this move:
        # independent `0.5` / coupled `ValueError` for the same pair at the same
        # cap; after it, both `0.5`. The caps still fire for every pair the identity
        # does not answer — `cap-floor-rejects-and-admits` asserts both directions on
        # a non-identical fixture, and `identity-precedes-the-cap-in-both-forms`
        # asserts this one, so neither rule can regress silently.
        return 0.5

    # Same unsatisfiable-cap guard as the independent form, on BOTH axes, and with
    # the same distinct-grid reasoning: the coupled loop doubles `n` from
    # `MIN_NODES*2` and `m` from `MIN_INNER`, so the floors are one past the third
    # grid on each axis (`MIN_REFINEMENTS - 1` doublings), not `2**MIN_REFINEMENTS`.
    # Measured: 65 / 129, while 128 / 256 refused legitimate caps.
    min_nodes_cap = MIN_NODES * 2 * (2 ** (MIN_REFINEMENTS - 1)) + 1
    min_inner_cap = MIN_INNER * (2 ** (MIN_REFINEMENTS - 1)) + 1
    if max_nodes < min_nodes_cap:
        raise ValueError(
            f"max_nodes must be at least {min_nodes_cap} "
            f"(MIN_NODES * 2 * 2**(MIN_REFINEMENTS - 1) + 1: the cap must admit "
            f"MIN_REFINEMENTS + 1 DISTINCT grids), got {max_nodes!r}"
        )
    if max_inner < min_inner_cap:
        raise ValueError(
            f"max_inner must be at least {min_inner_cap} "
            f"(MIN_INNER * 2**(MIN_REFINEMENTS - 1) + 1), got {max_inner!r}"
        )

    forward, forward_why = _coupled_one(cand, base, coupling, tol, max_nodes, max_inner)
    # The joint is the same object with the two options renamed, so the two
    # orientations must be complementary. Measured: agreement to under 3e-12 on the
    # well-conditioned pairs, and 8.8e-7 of drift when one partner is singular
    # (`Beta(0.5,0.5)` next to `Beta(1,37.8)`) — which is exactly the case the single
    # orientation cannot be trusted on — against 2.7e-5 for a pair that drifts further
    # (`Beta(5,0.5)` against `Beta(20,0.5)`), which is refused. That second pair's
    # orientations are each individually right (within `1.5e-5` of an independent 2-D
    # `dblquad`), so the refusal withholds a value accurate to 7.3e-7: the bound is a
    # filter for drift at the singular-partner scale, NOT a detector of disagreement.
    backward, backward_why = _coupled_one(base, cand, coupling, tol, max_nodes, max_inner)

    if forward is not None and backward is not None:
        drift = abs(forward + backward - 1.0)
        if drift > COUPLED_AGREEMENT_TOL:
            if strict:
                raise SuperiorityUnverifiable(
                    f"coupled P({cand} > {base}) is not self-consistent: the two orientations "
                    f"differ by {drift:.2e} (typically a singular partner belief)"
                )
            return None
        return float(min(1.0, max(0.0, 0.5 * (forward + (1.0 - backward)))))
    if forward is not None:
        return float(min(1.0, max(0.0, forward)))
    if backward is not None:
        # ⛔ The same resolution test the independent form's mixed path carries, and for the
        # same reason: `backward` legitimately converges to `0.99999999999985`, ABOVE `tol`,
        # and the subtraction then produces a value BELOW it. Measured: `P((2,100) > (10,1))`
        # returned `1.5332e-13` against a truth of `2.2422e-13` — 32% low, and below this
        # module's own resolution — while the FORWARD orientation had already computed
        # `2.2422e-13` and was discarded for being sub-`tol`. Below the instrument's
        # resolution the answer is not known, so it is refused rather than reported, which
        # is also what stops `leader_credible(..., coupled=True)` returning a `False` where
        # its own contract promises a refusal.
        value = 1.0 - backward
        if abs(value) <= tol:
            if strict:
                raise SuperiorityUnverifiable(
                    f"coupled P({cand} > {base}) is at or below the resolution limit: "
                    f"{value:.2e} <= tol={tol:.1e}"
                )
            return None
        return float(min(1.0, max(0.0, value)))
    if strict:
        # ⛔ The CAUSE is stated, never assumed. `_coupled_one` returns why it produced no
        # value, so this form's distinct causes are never interchanged: "no grid exists at
        # this order" (a non-finite Gauss-Jacobi rule, above alpha+beta ~1035) is a
        # different fact from "the grid was fine and the refinement budget ran out", and
        # only the second is a convergence failure. Reporting the first as the second sends
        # a caller to tune a cap that cannot help.
        raise SuperiorityUnverifiable(
            f"coupled P({cand} > {base}) could not be established by n={max_nodes}, "
            f"m={max_inner}: forward: {forward_why}; backward: {backward_why}"
        )
    return None


def _coupled_one(
    cand: tuple[float, float],
    base: tuple[float, float],
    coupling: float,
    tol: float,
    max_nodes: int,
    max_inner: int,
) -> tuple[float | None, str]:
    """One orientation of the coupled probability: ``P(candidate > baseline)``.

    Returns ``(value, reason)``: ``(p, "")`` on success, or ``(None, why)`` with the
    cause stated, so the public function never reports one cause as another.
    """
    a_c, b_c = cand
    a_b, b_b = base
    log_beta_c = float(_special.betaln(a_c, b_c))

    def outer_and_inner(n: int, m: int) -> tuple[float | None, str]:
        outer = _probability_weights(n, a_b, b_b)
        if outer is None:
            return None, (
                f"the baseline's grid Beta({a_b:g}, {b_b:g}) is not finite — its raw "
                f"Gauss-Jacobi weights overflow the double range"
            )
        ca, pa = outer
        ca_col = ca.reshape(-1, 1)

        # Z = E_{c_a} [ E_{c_b ~ Beta(a_c,b_c)} [ phi ] ] — the full joint mass.
        inner_full = _probability_weights(n, a_c, b_c)
        if inner_full is None:
            return None, (
                f"the candidate's own grid Beta({a_c:g}, {b_c:g}) is not finite (the same "
                f"overflow class)"
            )
        cb_row, pb = inner_full
        joint = phi_nand(ca.reshape(-1, 1), cb_row.reshape(1, -1), coupling)
        z = float(np.sum(pa.reshape(-1, 1) * pb.reshape(1, -1) * joint))
        if not math.isfinite(z) or z <= 0.0:
            return None, "the joint normaliser Z is not finite and positive"

        # The candidate, integrated out over [c_a, 1] in u. The measure
        # `_probability_weights(m, 1, b_c)` is proportional to `(1-u)**(b_c-1) du`,
        # which is exactly the candidate kernel's endpoint factor, so the remaining
        # integrand `c_b**(a_c-1) * phi` is smooth.
        inner_rule = _probability_weights(m, 1.0, b_c)
        if inner_rule is None:
            return None, (
                f"the INNER rule for the candidate's endpoint factor is not finite at m={m} "
                f"(the candidate's beta is {b_c:g}) — gauss_jacobi_01({m}, 1, {b_c:g}) returns "
                f"non-finite weights, so no inner grid exists at this order. ⛔ The beta ceiling "
                f"is ORDER-DEPENDENT and falls as the order grows (largest finite beta "
                f"measured: ~1034 for m <= 256, ~518 at m = 512, ~303 at m = 1024), so raising "
                f"the order cannot help. The top of that range is the form's OPERATIVE "
                f"ceiling, not ~1034"
            )
        u, pu = inner_rule
        u_row = u.reshape(1, -1)
        cb = ca_col + (1.0 - ca_col) * u_row
        with np.errstate(divide="ignore", invalid="ignore"):
            # f_c(c_b) * (1 - c_a) du, with the (1-u)**(b_c-1) factor carried by pu.
            #   INT_0^1 f_c(c_b) (1-c_a) phi du
            #     = (1-c_a)**b_c / (B(a_c,b_c) * b_c) * E_mu[c_b**(a_c-1) * phi]
            # The 1/b_c is `INT_0^1 (1-u)**(b_c-1) du`, and it must NOT be dropped:
            # without it num is b_c times too large, which on the fixture reads 1.77
            # and clamps to a confident-looking 1.0 (measured on the first run of
            # this rewrite — the metamorphic anchors catch it).
            log_scale = b_c * np.log1p(-ca_col) - log_beta_c - math.log(b_c)
            log_g = (a_c - 1.0) * np.log(cb)
        g = np.exp(log_g + log_scale) * phi_nand(ca_col, cb, coupling)
        if not np.all(np.isfinite(g)):
            return None, (
                "the integrand overflows the double range: the prefactor "
                "(1-c_a)**b_c / (B(a_c,b_c)*b_c) and the kernel c_b**(a_c-1) each leave it "
                "even where their product is finite"
            )
        # NOTE: `pa` is 1-D here on purpose. `pa.reshape(-1, 1) * (g @ pu)` — with
        # `g @ pu` also 1-D — silently broadcasts to an (n, n) OUTER PRODUCT and the
        # ratio comes out ~n times too large (measured: 49.8 on the design fixture,
        # where the answer is 0.933). Pin the shapes.
        row = g @ pu
        if row.shape != pa.shape:
            return None, "internal shape error: the inner rule's row does not match the grid"
        num = float(np.sum(pa * row))
        if not math.isfinite(num) or num < 0.0:
            return None, "the numerator is not finite and non-negative"
        value = num / z
        if not math.isfinite(value):
            return None, "the ratio is not finite"
        return value, ""

    previous = None
    n, m = MIN_NODES * 2, MIN_INNER
    refinements = 0
    # The most recent UNUSABLE-GRID refusal, so the caller is told which ceiling it hit:
    # a grid that never existed, or a budget that ran out. `""` means every grid tried was
    # finite, so a refusal at the cap is a genuine convergence failure.
    grid_refusal = ""
    while True:
        current, why = outer_and_inner(n, m)
        if (
            current is not None
            and previous is not None
            and refinements >= MIN_REFINEMENTS
            and abs(current - previous) <= tol * max(1.0, abs(current))
        ):
            if abs(current) > tol:
                return float(min(1.0, max(0.0, current))), ""
            # Same resolution-limit rule as `_refine`: a converged value at or below
            # `tol` cannot be certified (a climb from a plateau satisfies the absolute
            # test at every step), so this form refuses it too rather than reporting an
            # unjustified number.
            return None, (
                f"converged to {current:.2e}, at or below the resolution limit "
                f"tol={tol:.1e} — the value cannot be shown to exceed the instrument"
            )
        if current is not None:
            previous = current
        else:
            # Record the FIRST order at which the grid went non-finite, not the last: the
            # onset is what a caller can act on, and `m` only ever grows.
            if not grid_refusal:
                grid_refusal = why
        if n >= max_nodes and m >= max_inner:
            # A cap exit is not an answer here either (see `_refine`). ⛔ But WHICH cap
            # was hit decides the message: a non-finite grid is not a convergence
            # failure, and naming it as one sends the caller to raise a bound that
            # cannot help.
            if grid_refusal:
                return None, grid_refusal
            return None, (
                f"did not converge by n={max_nodes}, m={max_inner} — the integrand is "
                f"not resolved at this order (every grid tried was finite)"
            )
        n = min(n * 2, max_nodes)
        m = min(m * 2, max_inner)
        refinements += 1


def leader_credible(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    bar: float = 0.90,
    coupled: bool = False,
    coupling: float = 8.0,
    tol: float = DEFAULT_TOL,
) -> bool | None:
    """The design record's ``leader_credible`` label: ``P(candidate > baseline) >= bar``.

    Returns ``None`` when the probability could not be established — a caller must
    then record the absence of a label, never a ``False`` (``False`` asserts "the
    leader changed but too thinly to stand behind", which is a different claim from
    "we do not know"). Note that for the INDEPENDENT form ``tol`` is passed through and
    is the estimator's RESOLUTION: a probability at or below it is refused, so a
    coarsened ``tol`` can turn a ``False`` into ``None`` rather than merely a less
    precise number. ⛔ The COUPLED form is the exception and this is not pass-through:
    its effective resolution is ``max(tol, 1e-9)``, a floor applied because that rule's
    own accuracy is ~1e-9 (its two orientations are only required to agree to
    ``COUPLED_AGREEMENT_TOL``). Measured at ``tol=1e-12``: the coupled estimator answers
    ``2.54e-11`` for ``(2,100)`` against ``(8,1)`` while this label refuses it — the
    floor, not the caller's tolerance, decided — whereas the independent form honours
    ``1e-12`` exactly on the same pair. Neither path widens ``max_nodes``/``max_inner``;
    those are honoured exactly, as ``coupled_probability_of_superiority`` documents.

    ⛔ The floor moves the CONVERGENCE test as well as the resolution, so ``None`` from
    the coupled ESTIMATOR does not mean this label refuses the pair: a pair the
    estimator refuses at ``DEFAULT_TOL`` — a cap exit, which the module's contract
    calls "not an answer" — can still be retried at ``1e-9`` and labelled. Measured:
    ``(0.4,0.4)`` against ``(0.7,0.7)`` is ``None`` at the estimator's default and
    ``0.39218903001631417`` at ``tol=1e-9``, so this function answers ``False`` where
    the estimator refuses. A caller must therefore read ``label is None`` as "this
    function could not establish it", never as "the estimator refused it".

    The comparison is ``>=`` and the bar is the caller's policy value (§4.2's
    ``superiority_min``), not a constant of the arithmetic. Pass ``coupled=True``
    only for a NAND-LINKED pair: the independent form is the one the ranking gate
    uses (§7 step 6), the coupled form is a calibration for an explicitly
    contradictory pair.
    """
    if coupled:
        p = coupled_probability_of_superiority(
            candidate, baseline, coupling=coupling, tol=max(tol, 1e-9)
        )
    else:
        p = probability_of_superiority(candidate, baseline, tol=tol)
    return None if p is None else bool(p >= bar)
