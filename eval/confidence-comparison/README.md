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

`docs/architecture/DECISION-REVERSAL.md` §4.2's `P(leader_now > leader_prev)` recipe was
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
| `normal-approximation` | large `alpha+beta`, so `P ≈ Phi(z)` with the belief's own mean and variance |
| `independent-quadrature` | scipy's adaptive `quad` with the candidate kernel as an explicit weight |
| `brute-force-2d` | independent `dblquad` of the coupled joint |
| `metamorphic-identity` | a relation that must hold whatever the value is |

Agreement with another implementation is **supporting evidence only** — two implementations
can share a bug. That is why `reference-calibration` exists: the adaptive-quadrature reference
must reproduce an **exact rational** value to `1e-15` before it is licensed to stand in for the
non-integer scenarios. (It earned its place on the first run: the reference was integrating
the complement and the calibration scenario caught it.)

## Bugs this class of implementation has actually had

Each is a carried scenario, and `--show-legacy` runs the historic recipes against the same
expectations to show the failure rather than asserting it:

| recipe | fails on | measured |
|---|---|---|
| un-normalised weights (as first merged) | `silent-miss-old-recipe` | `0.335` where the truth is `0.908` — the deflated number still looks like a probability |
| un-normalised weights | `false-claim-old-recipe` | `1.321` where the truth is `0.867` — reads credible, is not |
| normalised but **fixed n=8** (as on `main`) | `identical-options-extreme-skew` | `0.500033` where symmetry requires exactly `0.5` |
| coupled upper-triangle sum (§7 step 6) | `coupled-identical-marginals`, `coupled-contradictory-pair` | `0.483` vs `0.5`; `0.356425` vs `0.363832` |

## Reading the output

It reports counts, not a vibe: scenarios declared, counted, passing, and the pass count per
derivation class, plus which scenarios are bug-class catchers. Exit code `0` = green, `1` =
red, `2` = a scenario with no derivation (which is a red too).
