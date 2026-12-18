"""Gauss-Jacobi quadrature on [0,1] for Beta-weighted and Tilted-Beta integrals.

Used by TortoiseEP for numerical moment projection of the three epistemic
mechanisms' factors (ONTOLOGY v3.47 §8, #12067, #16507): support (`IMPL`),
attack (`NAND`), and dependency (`coherence`).

phi_nand = exp(-w * ca * cb): contradiction potential — penalizes both
claims being simultaneously true, exact dual of phi_impl under cb <-> 1 - cb.

phi_impl = exp(-w * ca * (1 - cb)): asymmetric support potential — lifts
target when supporter is true and removes boost cleanly (without dragging
below baseline) when supporter is disproven.

phi_coherence = exp(-w * max(0, 1 - 2 * ca) * cb): necessary-condition
dependency potential — neutral when dependency is >= 50%, penalizes target
when dependency falls below 50%.

scipy.special.roots_jacobi uses weight (1-x)^a * (1+x)^b on [-1,1].
For Beta(α,β) weight x^(α-1)*(1-x)^(β-1) on [0,1]:
  Transform: x_01 = (x_jac + 1) / 2, w_01 = w_jac / 2
  Mapping: scipy a = β-1, scipy b = α-1 (swapped convention)

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
import math
from functools import lru_cache

import numpy as np

from tortoise.heavy_imports import import_scipy_special

# #7014: a cold scipy import must not overlap an in-process torch import, or
# scipy's array-API dispatch raises on a partially-initialized ``torch`` — the
# exact race the TF-IDF fallback swallowed and returned ``[]`` for. Imported at
# module level as before, just through the shared lock-taking helper instead of
# a bare ``from scipy.special import roots_jacobi`` (see
# ``tortoise/heavy_imports.py``).
roots_jacobi = import_scipy_special().roots_jacobi


@lru_cache(maxsize=4096)
def _gauss_jacobi_01_cached(
    n: int, alpha: float, beta: float
) -> tuple[np.ndarray, np.ndarray, tuple[float, ...], tuple[float, ...]]:
    """Cached Gauss-Jacobi nodes/weights on [0, 1] as read-only arrays + float tuples.

    EP iterations evaluate ``tilted_beta_moments`` thousands of times against
    the same claim priors ``(alpha_0, beta_0)`` (overwhelmingly ``(1.0, 1.0)``);
    caching the tridiagonal eigenvalue solve removes ~95% of quadrature CPU
    (#16586).
    """
    x_jac, w_jac = roots_jacobi(n, beta - 1.0, alpha - 1.0)
    x = (x_jac + 1.0) / 2.0
    w = w_jac / 2.0
    x.setflags(write=False)
    w.setflags(write=False)
    return x, w, tuple(float(v) for v in x), tuple(float(v) for v in w)


def gauss_jacobi_01(n: int, alpha: float, beta: float):
    """Gauss-Jacobi nodes and weights on [0,1] for weight x^(alpha-1)*(1-x)^(beta-1)."""
    x, w, _, _ = _gauss_jacobi_01_cached(int(n), float(alpha), float(beta))
    return x, w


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

    Uses log-sum-exp shifted 1D Gauss-Jacobi quadrature (with adaptive order
    and Laplace/Gamma asymptotics for extreme |lam| > 200) and centered
    variance accumulation so large fan-in tilts never overflow, saturate at
    quadrature endpoints, or suffer catastrophic m2 - m1^2 cancellation.
    At lam == 0 (or non-finite lam) returns exact analytical Beta moments.
    """
    _a_raw = float(alpha_0)
    _b_raw = float(beta_0)
    a0 = max(_a_raw, 0.01) if math.isfinite(_a_raw) else 1.0
    b0 = max(_b_raw, 0.01) if math.isfinite(_b_raw) else 1.0
    lam_f = float(lam)
    if not math.isfinite(lam_f) or abs(lam_f) < 1e-12:
        total = a0 + b0
        m1 = a0 / total
        m2 = m1 * (a0 + 1.0) / (total + 1.0)
        return (m1, m2)
    abs_lam = abs(lam_f)
    if abs_lam > max(200.0, 10.0 * (a0 + b0)):
        # Asymptotic Gamma tail: for lam >> 1, (1 - c) ~ Gamma(b0, lam);
        # for lam << -1, c ~ Gamma(a0, |lam|). Avoids top-node quadrature pin.
        denom = abs_lam + a0 + b0
        if lam_f > 0.0:
            m1 = 1.0 - b0 / denom
            var = b0 / (denom * denom)
        else:
            m1 = a0 / denom
            var = a0 / (denom * denom)
        m1 = min(max(m1, 1e-9), 1.0 - 1e-9)
        var = min(max(var, 1e-12), m1 * (1.0 - m1) * 0.999)
        return (m1, m1 * m1 + var)
    n_q = max(int(n_quad), 8)
    if abs_lam > 80.0:
        n_q = max(n_q, 64)
    elif abs_lam > 25.0:
        n_q = max(n_q, 32)
    _, _, xt, wt_base = _gauss_jacobi_01_cached(n_q, a0, b0)
    max_ex = lam_f * (xt[-1] if lam_f >= 0.0 else xt[0])
    _exp = math.exp
    Z = 0.0
    s1 = 0.0
    ws: list[float] = []
    for xi, wi in zip(xt, wt_base, strict=True):
        w_i = wi * _exp(lam_f * xi - max_ex)
        ws.append(w_i)
        Z += w_i
        s1 += w_i * xi
    if not math.isfinite(Z) or Z < 1e-300:
        total = a0 + b0
        m1 = a0 / total
        m2 = m1 * (a0 + 1.0) / (total + 1.0)
        return (m1, m2)
    m1 = s1 / Z
    v_sum = 0.0
    for xi, w_i in zip(xt, ws, strict=True):
        d = xi - m1
        v_sum += w_i * d * d
    var = v_sum / Z
    m2 = m1 * m1 + max(var, 0.0)
    return (m1, m2)


def tilted_beta_mean(alpha_0: float, beta_0: float, lam: float, n_quad: int = 12) -> float:
    """Compute E[c] under the 1D Tilted-Beta distribution on [0, 1].

    Fast single-pass companion to :func:`tilted_beta_moments` for cavity-mean
    callers that do not need the second moment (#16586).
    """
    _a_raw = float(alpha_0)
    _b_raw = float(beta_0)
    a0 = max(_a_raw, 0.01) if math.isfinite(_a_raw) else 1.0
    b0 = max(_b_raw, 0.01) if math.isfinite(_b_raw) else 1.0
    lam_f = float(lam)
    if not math.isfinite(lam_f) or abs(lam_f) < 1e-12:
        return a0 / (a0 + b0)
    abs_lam = abs(lam_f)
    if abs_lam > max(200.0, 10.0 * (a0 + b0)):
        denom = abs_lam + a0 + b0
        m1 = (1.0 - b0 / denom) if lam_f > 0.0 else (a0 / denom)
        return min(max(m1, 1e-9), 1.0 - 1e-9)
    n_q = max(int(n_quad), 8)
    if abs_lam > 80.0:
        n_q = max(n_q, 64)
    elif abs_lam > 25.0:
        n_q = max(n_q, 32)
    _, _, xt, wt_base = _gauss_jacobi_01_cached(n_q, a0, b0)
    max_ex = lam_f * (xt[-1] if lam_f >= 0.0 else xt[0])
    _exp = math.exp
    Z = 0.0
    s1 = 0.0
    for xi, wi in zip(xt, wt_base, strict=True):
        w_i = wi * _exp(lam_f * xi - max_ex)
        Z += w_i
        s1 += w_i * xi
    if not math.isfinite(Z) or Z < 1e-300:
        return a0 / (a0 + b0)
    return s1 / Z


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
