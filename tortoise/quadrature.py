"""Gauss-Jacobi quadrature on [0,1] for Beta-weighted integrals.

Used by TortoiseEP for numerical moment projection of the three epistemic
mechanisms' factors (#12067): support (`IMPL`), attack (`NAND`), coherence.

phi_nand = exp(-w * ca * cb): contradiction potential — penalizes both
claims being simultaneously true, compatible with NAND semantics.

phi_impl = exp(-w * (ca - cb)^2): difference (level-matching) coupling —
the target is pulled toward the source's LEVEL, so a strong source raises
a weak target AND a weakened source's damage cascades downstream (#855).
Directionality is enforced structurally by EP's back-message guard.

phi_coherence = exp(-w * (1 - ca) * cb): NECESSARY-CONDITION potential —
charges only the corner "b is asserted while a is absent" (#12067).
Directionality is enforced structurally, exactly as for the other two.

scipy.special.roots_jacobi uses weight (1-x)^a * (1+x)^b on [-1,1].
For Beta(α,β) weight x^(α-1)*(1-x)^(β-1) on [0,1]:
  Transform: x_01 = (x_jac + 1) / 2, w_01 = w_jac / 2
  Mapping: scipy a = β-1, scipy b = α-1 (swapped convention)
"""
import numpy as np

from tortoise.heavy_imports import import_scipy_special

# #7014: a cold scipy import must not overlap an in-process torch import, or
# scipy's array-API dispatch raises on a partially-initialized ``torch`` — the
# exact race the TF-IDF fallback swallowed and returned ``[]`` for. Imported at
# module level as before, just through the shared lock-taking helper instead of
# a bare ``from scipy.special import roots_jacobi`` (see
# ``tortoise/heavy_imports.py``).
roots_jacobi = import_scipy_special().roots_jacobi


def gauss_jacobi_01(n: int, alpha: float, beta: float):
    """Gauss-Jacobi nodes and weights on [0,1] for weight x^(alpha-1)*(1-x)^(beta-1)."""
    x_jac, w_jac = roots_jacobi(n, beta - 1, alpha - 1)
    return (x_jac + 1) / 2, w_jac / 2


def tilted_moments(alpha_a, beta_a, alpha_b, beta_b, w, phi_fn, n_quad=8):
    """Compute E[c_a], E[c_a²], E[c_b], E[c_b²] under tilted distribution.
    
    P̃ ∝ Beta(c_a;α_a,β_a) × Beta(c_b;α_b,β_b) × φ(c_a, c_b)
    
    Returns ((m1_a, m2_a), (m1_b, m2_b)) where m1=E[c], m2=E[c²].
    """
    x_a, w_a = gauss_jacobi_01(n_quad, alpha_a, beta_a)
    x_b, w_b = gauss_jacobi_01(n_quad, alpha_b, beta_b)

    # Vectorized: compute phi matrix via numpy broadcasting (n_quad × n_quad)
    ca_grid = x_a.reshape(-1, 1)  # (n_quad, 1)
    cb_grid = x_b.reshape(1, -1)  # (1, n_quad)
    weight_grid = w_a.reshape(-1, 1) * w_b.reshape(1, -1)
    phi_grid = phi_fn(ca_grid, cb_grid, w)
    weighted = weight_grid * phi_grid
    Z = np.sum(weighted)

    if Z < 1e-30:
        tw_a = np.sum(w_a)
        tw_b = np.sum(w_b)
        m1_a = np.sum(w_a * x_a) / tw_a
        m2_a = np.sum(w_a * x_a * x_a) / tw_a
        m1_b = np.sum(w_b * x_b) / tw_b
        m2_b = np.sum(w_b * x_b * x_b) / tw_b
        return (m1_a, m2_a), (m1_b, m2_b)

    # Vectorized moments: sum over both dimensions
    m1_a = np.sum(weighted * ca_grid) / Z
    m2_a = np.sum(weighted * ca_grid * ca_grid) / Z
    m1_b = np.sum(weighted * cb_grid) / Z
    m2_b = np.sum(weighted * cb_grid * cb_grid) / Z
    return (m1_a, m2_a), (m1_b, m2_b)


def moments_to_beta(m1, m2):
    """Convert E[c] and E[c²] to Beta(α, β) parameters."""
    var = max(m2 - m1 * m1, 1e-12)
    if var >= m1 * (1 - m1) * 0.999:
        return (1.0, 1.0)
    total = m1 * (1 - m1) / var - 1
    if total <= 0:
        return (1.0, 1.0)
    alpha = max(total * m1, 0.01)
    beta = max(total * (1 - m1), 0.01)
    return (alpha, beta)


def tilted_beta_moments(alpha_0: float, beta_0: float, lam: float, n_quad: int = 12):
    """Compute (E[c], E[c²]) under the 1D Tilted-Beta distribution on [0, 1].

        p(c) ∝ c^(alpha_0 - 1) * (1 - c)^(beta_0 - 1) * exp(lam * c)

    Uses log-sum-exp shifted 1D Gauss-Jacobi quadrature so large |lam| never
    overflows. At lam == 0 returns exact analytical Beta moments with zero
    quadrature error (exact 0.500000 for symmetric priors).
    """
    a0 = max(float(alpha_0), 0.01)
    b0 = max(float(beta_0), 0.01)
    lam_f = float(lam)
    if abs(lam_f) < 1e-12:
        total = a0 + b0
        m1 = a0 / total
        m2 = m1 * (a0 + 1.0) / (total + 1.0)
        return (m1, m2)
    x, w = gauss_jacobi_01(max(int(n_quad), 8), a0, b0)
    ex = lam_f * x
    ex = ex - np.max(ex)
    wt = w * np.exp(ex)
    Z = float(np.sum(wt))
    if Z < 1e-300:
        total = a0 + b0
        m1 = a0 / total
        m2 = m1 * (a0 + 1.0) / (total + 1.0)
        return (m1, m2)
    m1 = float(np.sum(wt * x) / Z)
    m2 = float(np.sum(wt * x * x) / Z)
    return (m1, m2)


def phi_nand(ca, cb, w=4.0):
    """NAND contradiction factor: penalizes both claims being simultaneously true.

    Symmetric product coupling exp(-w * ca * cb): exact dual of phi_impl under
    cb -> 1 - cb, so equal support and attack cancel cleanly to neutral.
    """
    return np.exp(-w * ca * cb)


def phi_impl(ca, cb, w=4.0):
    """IMPL support factor: lifts target proportional to supporter confidence.

    Asymmetric 3-corner dual exp(-w * ca * (1 - cb)): exact dual of phi_nand
    under cb -> 1 - cb. Support only lifts; a disproven supporter (ca -> 0)
    gives phi -> 1 (boost removed, never inverted into an attack).
    """
    return np.exp(-w * ca * (1.0 - cb))


def phi_coherence(ca, cb, w=4.0):
    """Coherence (necessary-condition) factor: neutral at ca >= 0.5, loss below.

    exp(-w * max(0, 1 - 2*ca) * cb): an un-attacked default (50%) prerequisite
    imposes zero penalty (no documentation penalty); only when the prerequisite
    falls below 50% does downside flow smoothly to the dependent.
    """
    return np.exp(-w * np.maximum(0.0, 1.0 - 2.0 * ca) * cb)
