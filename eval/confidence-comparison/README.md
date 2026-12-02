# The confidence-comparison eval — on demand, deliberately not in CI

```bash
uv run python eval/confidence-comparison/run.py               # the eval
uv run python eval/confidence-comparison/run.py --show-legacy # + what the old recipes get wrong
```

**This is not a test, and it must not be wired into a per-commit gate.** It is not named
`test_*.py` and is not declared in `config/ci-surfaces.yml` on purpose: an arithmetic that
runs once per decision log line does not need to be re-run for changes that cannot touch it.
What it needs is to be **re-run when the maths or the model changes**, with answers that do
not come from the maths.

## Why it exists

`docs/architecture/SUPPORT-DRIFT.md` §4.2's `P(leader_now > leader_prev)` recipe was
reviewed *after* it merged and found scaled by the quadrature weight sum
(#14909 review, #14923). It reached `main` because **no artifact existed whose job was to
ask "does this computation produce the right answer?"**. A unit test pinning `0.917302` would not have
caught it either — it would have been written from the same misunderstanding.

## The guard against a fake eval

Every expected value is derived **independently of** `tortoise/confidence_comparison.py`.
A scenario with no stated derivation is **not counted**, and the eval fails if one appears.

| derivation class | what it is |
|---|---|
| `analytic-exact-sum` | closed-form finite sum for integer parameters, evaluated in `fractions.Fraction` — exact rationals, no floating point, no quadrature |
| `analytic-symmetry` | exactly `1/2` by symmetry (identical beliefs; a symmetric coupled joint) |
| `analytic-closed-form` | a pair whose integral collapses, e.g. a uniform baseline gives `P = E[candidate]` |
| `analytic-beta-moment` | a `Beta(A,1)` baseline has `F(x) = x**A`, so `P = B(a_c+A, b_c)/B(a_c, b_c)` — exact for ANY candidate, including the endpoint-singular ones that cap a Gauss rule |
| `normal-approximation` | large `alpha+beta`, so `P ≈ Phi(z)` with the belief's own mean and variance |
| `independent-quadrature` | scipy's adaptive `quad` with the candidate kernel as an explicit weight |
| `double-exponential` | tanh-sinh quadrature — a different rule family, stable at `1e-13` under `h`-halving, shares no nodes or subdivision logic with the system under test |
| `brute-force-2d` | independent `dblquad` of the coupled joint |
| `metamorphic-identity` | a relation that must hold whatever the value is |
| `documented-contract` | a non-numeric claim, labelled as one: a non-Beta pair must raise rather than be scored, a cap below the distinct-grid floor must raise rather than quietly answer `None` for every pair, and a refusal must name its REAL cause |

Agreement with another implementation is **supporting evidence only** — two implementations
can share a bug. That is why three `reference-calibration*` scenarios exist: each reference
rule must reproduce an **exact rational** value before it is licensed to stand in for the
non-integer scenarios. (The adaptive-quadrature one earned its place on the first run: the
reference was integrating the complement and the calibration scenario caught it.)

## Refusal is an outcome, and it is asserted

The system under test returns `None` — no value — when it cannot establish a probability, and
`leader_credible` returns `None` with it. A scenario marked `may_refuse` passes either by
agreeing with its reference OR by refusing; what it can never do is return a *wrong number*.
That is the whole point of the class: the defect this eval exists for was a value that looked
like a probability and was not, and a refusal is visible where an attenuation is not.

⛔ **The coupled form's refusal has FOUR causes, and they are NOT interchangeable** — grid-non-finite,
cap (a finite plateau that hits the refinement budget), resolution, and orientation disagreement. All
four are asserted: `coupled-cap-exit-refused` pins the cap arm; `coupled-inner-grid-ceiling-refuses`
and `coupled-refusal-cause-is-the-grid-not-convergence` pin the grid arm;
`coupled-resolution-limit-refused-on-mixed-path` pins the resolution arm; and
`orientation-disagreement-refused-coupled` pins disagreement. The grid arm has a measured CEILING on
the candidate's `beta`, and ⚠️ **that ceiling is ORDER-DEPENDENT and falls as the order rises**
(measured largest finite beta: ~`1034` at `m ≤ 256`, ~`518` at `m = 512`, ~`303` at `m = 1024`), so
the form's OPERATIVE ceiling is ~`303`, not ~`1034`, because the refinement doubles `m` up to 1024.
It is a CEILING, not a budget, and it is reported as what it is: the earlier code reported it as
"did not converge", which sends a caller to raise a cap that cannot help. The strict message names
the ONSET order and the real beta, and the eval re-derives that onset from `gauss_jacobi_01` rather
than matching a string. In that regime the independent form still answers and the coupled one does
not — measured, `(1200,1140)` against `(1176,1200)` is `0.890189` independently and `None` coupled,
and `(300,900)` refuses from `m = 512`.

## Bugs this class of implementation has actually had

Each is a carried scenario, and `--show-legacy` runs the historic recipes against the same
expectations to show the failure rather than asserting it:

| recipe | fails on | measured |
|---|---|---|
| un-normalised weights (as first merged) | `silent-miss-old-recipe` | `0.335` where the truth is `0.908` — the deflated number still looks like a probability |
| un-normalised weights | `false-claim-old-recipe` | `1.321` where the truth is `0.867` — reads credible, is not |
| un-normalised weights | `overflow-regime-skewed-candidate` | `inf` where the truth is `≈1`, and `0.0` after a naive clamp |
| normalised but **fixed n=8** (as on `main`) | `identical-options-extreme-skew` | `0.500033` where symmetry requires exactly `0.5` |
| normalised but **fixed n=8** | `endpoint-singular-candidate` | `0.102548` vs the exact `0.102578` — plateaued, and refinement cannot see it |
| coupled upper-triangle sum (§7 step 6) | `coupled-identical-marginals`, `coupled-contradictory-pair` | `0.483` vs `0.5`; `0.356425` vs `0.363832` |

The two `NaN`-regime figures are worth reading, because they are what convinced this lane to
refuse rather than refine. Both come from the SAME pair — `non-finite-grid-large-beta`'s
`(1.998, 997.002)` against `(0.01, 3.992)` — where the un-normalised recipe returns `1.3e+294`
and the fixed-`n=8` recipe returns a perfectly ordinary-looking `0.954512` where the tanh-sinh
reference is `0.954439`.

## Reading the output

It reports counts, not a vibe: scenarios declared, counted, passing, and the pass count per
derivation class, plus which scenarios are bug-class catchers. Exit code `0` = green, `1` = red —
including a scenario with no derivation, which is counted as a failure rather than as a separate
code (**`2` is argparse's usage error**, not a verdict of this harness).
