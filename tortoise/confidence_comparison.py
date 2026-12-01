"""P(candidate > baseline) for two Beta beliefs — the VALIDATED arithmetic (#14923).

Why this module exists
----------------------
``docs/architecture/DECISION-REVERSAL.md`` §4.2 labels a log line
``leader_credible`` from ``P(leader_now > leader_prev)``. That is a Beta
"probability of superiority":

    P(candidate > baseline) = INTEGRAL_0^1 f_candidate(x) * F_baseline(x) dx

The document's recipe for it was reviewed and found scaled by the quadrature
weight sum (#14909 review, #14923). The reported scale factor was ONE symptom:
``eval/confidence-comparison/`` measures four independent traps in this class of
computation, and this module is the arithmetic that satisfies all four.

The four traps (each measured; each broken by a plausible implementation)
-----------------------------------------------------------------------
1. **The weights are UN-NORMALISED.** ``quadrature.gauss_jacobi_01`` returns the
   raw Beta-kernel weights, which sum to ``2**(a+b-2) * B(a,b)`` — not to 1. A
   plain weighted sum is not a probability. On the document's own fixture
   (``baseline=Beta(5.4,4.6)``, ``candidate=Beta(8.1,1.9)``) it returns
   ``3.8398587`` where the answer is ``0.9173021``. The factor is the
   *candidate's* own weight sum, so it lands on both sides of 1: a mid-mean
   ``Beta(6,6)`` candidate (sum ``0.369``) makes a true ``0.908`` read
   ``0.335`` — a silent miss, because a deflated value still looks like a
   probability. Dividing by ``sum(w)`` fixes it.

2. **The grid and the CDF must come from DIFFERENT distributions.**
   ``P(candidate > baseline) = INTEGRAL f_candidate * F_baseline``, so the nodes
   must be the CANDIDATE's and the CDF the BASELINE's. The inverted pairing
   returns ``1 - P`` (``0.0826978`` on the fixture) — a wrong verdict that still
   looks like a probability; pairing a distribution with itself returns exactly
   ``0.5``, which is the giveaway.

3. **A fixed node count silently breaks the identities.** At the document's
   ``n=8`` the estimator is not exact even where the answer is known: two
   IDENTICAL options must read exactly ``0.5`` by symmetry, and ``Beta(9,1.5)``
   reads ``0.50003335``; the complement identity ``P(B>A) + P(A>B) = 1`` is off
   by up to ``6.7e-5``, and the worst measured error on a steep pair is
   ``3.7e-4``. This module refines the node count until the value stops moving,
   so the identities hold to the stated tolerance.

4. **The coupled (NAND) form is a JOINT probability, not a comparison of
   marginal moments.** ``quadrature.tilted_moments`` returns the tilted
   MARGINAL moments of both nodes — there is no pairwise probability in its
   return value at all, so §7 step 6's "``tilted_moments`` + ``phi_nand``" cannot
   produce the number the step compares against the independent form. The
   quantity is instead

       P(c_b > c_a) = INTEGRAL INTEGRAL_{c_b > c_a} f_a f_b phi(c_a,c_b) / Z

   and the triangular region must NOT be taken as an upper-triangle sum on the
   product grid: the indicator's step is a kink the Gauss rule cannot resolve
   (measured ``~1e-2`` error at ``n=64``, and the ``phi -> 1`` limit then fails
   to reproduce the independent form). This module integrates ``c_b`` out over
   ``[c_a, 1]`` per outer node, which is smooth and converges.

What this module deliberately does NOT do
-----------------------------------------
* It does not change an EP potential (#12067), and it does not touch confidence
  propagation (#7813). It only computes a probability over a PAIR.
* It does not decide what the bar means. ``leader_credible`` is a pairwise
  measure; it is the field's standard answer for a TWO-option decision and is
  not, on its own, a rank-stability measure for a multi-option ranking.
* It does not apply to a comparison of the SAME option across two sweeps. Two
  posteriors of one option, one derived from the other's evidence, are not
  independent, so the independence integral does not answer that question.
  Callers must pass two DISTINCT options (a flip), which is the only case
  §4.2's ``leader_credible`` is read in.

Cost: the independent form is a few hundred ``betainc`` evaluations; the coupled
form is ``n * m`` exponentials (worst measured case ``256 * 1024``, a few
milliseconds). Both are per-pair, per-log-line.
"""
from __future__ import annotations

import numpy as np

from tortoise.heavy_imports import import_scipy_special
from tortoise.quadrature import gauss_jacobi_01

# The refinement bounds. `MIN_NODES` is the document's own convention (n_quad=8);
# it is a STARTING point, not the answer (trap 3). The caps bound the cost of a
# pathological pair; when a cap governs, the residual is the last measured
# increment, and the steepest pair measured here (`Beta(0.5,0.5)` against
# `Beta(30,1)`, whose CDF has a square-root singularity at the endpoints) lands
# at `1.3e-8` — five orders below anything a 0.90 label can notice.
MIN_NODES = 8
MAX_NODES = 512
DEFAULT_TOL = 1e-10

#: The coupled form's inner rule is refined over this range.
MIN_INNER = 64
MAX_INNER = 1024


def _scipy():
    return import_scipy_special()


def _validate(belief: tuple[float, float], role: str) -> tuple[float, float]:
    """A Beta posterior is ``alpha > 0`` and ``beta > 0`` — nothing else is a belief.

    A caller that passes a non-positive count gets a ``ValueError`` rather than a
    plausible-looking probability: `roots_jacobi` raises for these anyway, and a
    silent fallback (``_beta_mean`` answers 0.5 for a degenerate pair) would make
    an unrankable option look like a tie — the failure §4.2's
    ``insufficient_measured_options`` exists to prevent.
    """
    try:
        alpha, beta = (float(belief[0]), float(belief[1]))
    except (TypeError, IndexError, ValueError) as exc:  # pragma: no cover - shape misuse
        raise ValueError(f"{role} belief must be an (alpha, beta) pair, got {belief!r}") from exc
    if not (np.isfinite(alpha) and np.isfinite(beta)):
        raise ValueError(f"{role} belief has a non-finite parameter: {(alpha, beta)!r}")
    if alpha <= 0.0 or beta <= 0.0:
        raise ValueError(
            f"{role} belief has a non-positive parameter: {(alpha, beta)!r} "
            "(a Beta posterior requires alpha > 0 and beta > 0)"
        )
    return alpha, beta


def _independent_at(n: int, cand: tuple[float, float], base: tuple[float, float]) -> float:
    """One evaluation of ``P(candidate > baseline)`` on an ``n``-node grid.

    Trap 1: divide by ``sum(w)``. Trap 2: nodes from the CANDIDATE, CDF from the
    BASELINE.
    """
    a_c, b_c = cand
    a_b, b_b = base
    x, w = gauss_jacobi_01(n, a_c, b_c)
    return float(np.sum(w * _scipy().betainc(a_b, b_b, x)) / np.sum(w))


def probability_of_superiority(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    tol: float = DEFAULT_TOL,
    max_nodes: int = MAX_NODES,
) -> float:
    """``P(candidate > baseline)`` for independent Beta beliefs — the INDEPENDENT form.

    ``candidate`` is the option whose posterior is under test (the document's
    ``leader_now``); ``baseline`` is the reference it is compared against
    (``leader_prev``). Both are ``(alpha, beta)``.

    Returns a probability in ``[0, 1]``. Exactly ``0.5`` (to ``tol``) for two
    identical beliefs, and ``P(B>A) + P(A>B) == 1`` to ``tol`` — both are
    symmetry identities, not coincidences (trap 3).

    Raises ``ValueError`` for a belief that is not a Beta posterior.
    """
    cand = _validate(candidate, "candidate")
    base = _validate(baseline, "baseline")

    previous = _independent_at(MIN_NODES, cand, base)
    n = MIN_NODES
    while n < max_nodes:
        n = min(n * 2, max_nodes)
        current = _independent_at(n, cand, base)
        if abs(current - previous) <= tol * max(1.0, abs(current)):
            return float(min(1.0, max(0.0, current)))
        previous = current
    return float(min(1.0, max(0.0, previous)))


def coupled_probability_of_superiority(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    coupling: float = 8.0,
    tol: float = 1e-9,
    max_nodes: int = 256,
    max_inner: int = MAX_INNER,
) -> float:
    """``P(c_b > c_a)`` under a NAND contradiction potential — the COUPLED form.

    The joint belief over the pair is

        p(c_a, c_b)  PROPORTIONAL TO  f_a(c_a) f_b(c_b) phi(c_a, c_b)

    with ``phi(c_a, c_b) = exp(-coupling * c_a * c_b)`` — ``quadrature.phi_nand``'s
    own potential and default weight, so a caller that uses ``compute_operator_weight``
    passes its production weight here rather than re-spelling the exponential.

    Trap 4: this is a joint probability, and the ``c_b > c_a`` region is integrated
    by substituting ``c_b = c_a + (1 - c_a) u`` for ``u`` in ``[0, 1]``, which
    turns the triangle into a rectangle with a smooth integrand. The naive
    upper-triangle sum on the product grid is a step discontinuity in a Gauss rule
    and is measurably wrong (`~1e-2`), and it fails its own ``coupling -> 0``
    limit.

    With ``coupling=0`` the potential is flat and this reduces to
    :func:`probability_of_superiority` — the metamorphic anchor the eval asserts.

    Ties: ``P(c_a == c_b) = 0`` for continuous beliefs, so nothing is assigned to a
    diagonal. (A discrete grid that sums an upper triangle DOES assign positive
    weight to the diagonal and must give it half — otherwise two identical options
    read ``0.483`` instead of ``0.5``. This estimator never forms that diagonal.)

    Returns a probability in ``[0, 1]``.
    """
    cand = _validate(candidate, "candidate")
    base = _validate(baseline, "baseline")
    if not np.isfinite(coupling) or coupling < 0.0:
        raise ValueError(f"coupling must be finite and >= 0, got {coupling!r}")

    special = _scipy()
    a_c, b_c = cand
    a_b, b_b = base
    # The integrand is the CANDIDATE's density, so its normaliser is the one the
    # inner rule needs (through betaln, so a large effective_n does not underflow
    # B(a,b) to zero and turn the ratio into inf/0).
    log_norm_c = special.betaln(a_c, b_c)

    def value_at(n: int, m: int) -> float:
        # OUTER nodes are the BASELINE's: the outer integral pivots on the
        # baseline value c_a, and the candidate is integrated above it. (Getting
        # this backwards returns `1 - P`, the same inverted-verdict signature as
        # trap 2 — measured, 0.0827 instead of 0.9173 on the fixture.)
        xa, wa = gauss_jacobi_01(n, a_b, b_b)
        pa = wa / np.sum(wa)
        # Z: the full rectangle, on the same rule family. Both weight vectors
        # carry their own kernel, so the densities are NOT multiplied in again.
        xc, wc = gauss_jacobi_01(n, a_c, b_c)
        pc = wc / np.sum(wc)
        ca_col = xa.reshape(-1, 1)
        cc_row = xc.reshape(1, -1)
        z = float(np.sum(pa.reshape(-1, 1) * pc.reshape(1, -1) * np.exp(-coupling * ca_col * cc_row)))
        if z <= 0.0:  # pragma: no cover - a self-consistent potential cannot do this
            return 0.5

        # Numerator: integrate the CANDIDATE out over [c_a, 1] per outer node,
        # via c_c = c_a + (1 - c_a) u (so d c_c = (1 - c_a) du). The inner rule is
        # plain Gauss-Legendre: the candidate kernel is NOT inside its weights, so
        # it is evaluated explicitly.
        u, wu = special.roots_legendre(m)
        u = (u + 1.0) / 2.0
        wu = wu / 2.0
        u_row = u.reshape(1, -1)
        cc = ca_col + (1.0 - ca_col) * u_row
        with np.errstate(divide="ignore", invalid="ignore"):
            log_f_c = (a_c - 1.0) * np.log(cc) + (b_c - 1.0) * np.log1p(-cc) - log_norm_c
        f_c = np.exp(log_f_c)
        inner = wu.reshape(1, -1) * f_c * np.exp(-coupling * ca_col * cc) * (1.0 - ca_col)
        num = float(np.sum(pa.reshape(-1, 1) * inner))
        return num / z

    n = MIN_NODES * 2
    m = MIN_INNER
    previous = value_at(n, m)
    while n < max_nodes or m < max_inner:
        n = min(n * 2, max_nodes)
        m = min(m * 2, max_inner)
        current = value_at(n, m)
        if abs(current - previous) <= tol * max(1.0, abs(current)):
            return float(min(1.0, max(0.0, current)))
        previous = current
    return float(min(1.0, max(0.0, previous)))


def leader_credible(
    candidate: tuple[float, float],
    baseline: tuple[float, float],
    *,
    bar: float = 0.90,
    coupled: bool = False,
    coupling: float = 8.0,
    tol: float = DEFAULT_TOL,
) -> bool:
    """The document's ``leader_credible`` label: ``P(candidate > baseline) >= bar``.

    The comparison is ``>=``, and the bar is the caller's policy value
    (§4.2's ``superiority_min``), not a constant of the arithmetic. Pass
    ``coupled=True`` only for a NAND-LINKED pair: the independent form is the one
    the ranking gate uses (§7 step 6), and the coupled form is a calibration for
    an explicitly contradictory pair.
    """
    if coupled:
        p = coupled_probability_of_superiority(
            candidate, baseline, coupling=coupling, tol=max(tol, 1e-9)
        )
    else:
        p = probability_of_superiority(candidate, baseline, tol=tol)
    return bool(p >= bar)
