---
title: "Oracle kind test — `component` + `interface` against the counterfactual (#15643)"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-09
updated: 2026-12-09
ownedBy: epistemic-team
aboutObjects: "#15643, #14936, product-strategy:component, product-strategy:interface"
aboutSubjects: tortoise-extractor
governingAgreement: "#15643"
---

# Oracle kind test, controlled A/B at one commit (#15643)

The owner ruling on **#15643** requires the measurement to be re-taken, not asserted: *"re-run
the oracle arm with `component`/`interface` replacing `architecture`"*. This is that run.

## ⛔ How this number may be read — and how it may not

**It is agreement with a reference list, and that list's kind column is literally headed
"likely kind"** (`docs/evidence/14936/granularity-ladder.md`, columns
`| # | source | item | lane | why | likely kind |`). It is **not** a correctness score:

- The list is one person's judgement, not ground truth. The owner has **already overruled three
  of its labels** (rows where the model was right and the gold was wrong — `learnings.md` §1).
- `—` is a legitimate gold value for 11 of the 45 rows (the "is this a fact at all?" rows), so
  **45 is not the denominator**; 34 rows carry a kind.
- A higher number is not proof that a kind is better, and a lower one is not disproof.

## Why this is a CONTROLLED A/B and not a before/after across commits

The first attempt at this measurement compared the committed baseline
(`docs/evidence/14936/runs/kind-oracle.json`, menu 48) with a run at this branch's own head.
A fresh-context reviewer falsified it, and the review was right: **`#15666` had already changed
the menu** — it moved `documentKind`s out of the claim menu (`#14964`), so `dev:architectureDoc`
is no longer offered at all — which means a cross-commit before/after measures two variables at
once and the observed "relocation into `architectureDoc`" was a property of the OLD menu shape,
not of this change.

So both arms run **at this head**, on the same 45 rows, the same model route, the same prompt:
the only variable is whether `product-strategy:architecture` is on the menu.

Both arms are run by ONE committed wrapper, which injects the retired kind (with its shipped
description) for the control arm and leaves the menu untouched for the after arm. It is a wrapper,
not a change to `tools/kind_oracle.py` — it calls that tool's own `adjudicate()` and
`s1_survival`'s own `parse_ladder` / `GATED_LANES` / `_provider_model`, so no measurement logic is
re-implemented here:

```bash
uv run python docs/evidence/14936/oracle_ab_15643.py
```

| arm | menu | kind matches | gated (A/B) |
|---|---|---|---|
| **control** — this head's menu **plus** `product-strategy:architecture` | 48 | **20/45 (44 %)** | **15/25 (60 %)** |
| **after** — this head's menu (`component` + `interface`, no `architecture`) | 47 | **24/45 (53 %)** | **18/25 (72 %)** |

Assigned kinds, same 45 rows:

| arm | assignments |
|---|---|
| control | `rule` 19 · `statement` 13 · **`architecture` 8** · `risk` 3 · `epic` 1 · `issue` 1 |
| after | **`rule` 24** · `statement` 12 · `workflow` 3 · `risk` 3 · **`component` 1** · `epic` 1 · `issue` 1 |

The control arm's **20/45 reproduces the committed baseline exactly**, which is what makes the
two arms comparable: the instrument and the model route are unchanged, and only the menu differs.

### Every row that moved — 11 changed, 6 flipped (5 to a match, 1 away)

| row | gold ("likely kind") | control | after | matched? |
|---|---|---|---|---|
| 1 | `rule` | `architecture` | **`component`** | no → no |
| 2 | `rule` | `architecture` | `workflow` | no → no |
| 7 | `rule` | `rule` | `workflow` | **yes → NO** |
| 13 | `rule` | `architecture` | `rule` | **no → yes** |
| 14 | `rule` | `architecture` | `rule` | **no → yes** |
| 15 | `decision` | `architecture` | `rule` | no → no |
| 18 | `rule` | `architecture` | `rule` | **no → yes** |
| 24 | `rule` | `architecture` | `rule` | **no → yes** |
| 32 | `rule` | `statement` | `workflow` | no → no |
| 38 | `rule` | `statement` | `rule` | **no → yes** |
| 44 | `—` | `architecture` | `statement` | no → no |

## The finding, stated as the measurement supports it

1. **Removing `architecture` did not just leave the score alone — it improved it**, and by more
   than one row: **+4 matches (20 → 24)** and **+3 gated (15 → 18)** on the same instrument. Six
   rows flipped, five of them from miss to match. That is the opposite of the earlier
   cross-commit reading, and it is the reading the controlled design licenses.
2. **`architecture` was assigned 8 of 45 times in the control and got NONE of them right** — the
   largest label with a zero match rate (`rule` took 19 assignments for 17 matches, `statement` 13
   for 1). It is NOT the largest RECIPIENT of assignments, and an earlier revision of this sentence
   said it was; the 8-and-0 figure is the measured one. With it gone, **four of them moved to their
   own row's reference word** (`rule`; rows 13, 14, 18 and 24). A fifth (row 15) also went to `rule`,
   but that row's reference word is `decision`, so it is **still a miss** and is not counted as a
   recovery — five assignments went to `rule`, four are recoveries. This is the plausible mechanism
   the ruling asserts — the label the model reaches for because it is vague — and the arm measures
   it rather than repeating it.
3. **One row moved the wrong way** (row 7: `rule` → `workflow`). A single-run A/B cannot say
   whether that is the change or the model; it is reported because a net gain that hides a
   regression is not a measurement.
4. **`component` was chosen ONCE and `interface` never** — and that is not evidence against them.
   All 45 rows are drawn from an **agent-coordination plan**: a process document of rules,
   thresholds and ladders, with almost no statement about a built solution's parts. A kind whose
   identity is *"its job and its interface"* has nothing to attach to on this source. The arm
   where they have material is `S2` (`STORAGE-ARCHITECTURE.md`), which was **not** run.
5. **⛔ The claim this arm still does NOT support:** *"replacing a non-sortal with count nouns
   improves kind accuracy"* as a general law. It supports the narrower, weaker and sufficient
   claim the ruling makes: on this gold set, with this instrument, the retired label was a net
   loss and removing it is a net gain. The case for the change rests on the identity criterion —
   a kind offered for items must answer *how many* and *is this the same one* — which this
   instrument does not test.

## Residuals and what was not done

- **One run per arm, both at the same head.** The ladder's §2 records a baseline swinging 3×
  across six repeats on a different metric (S1 A/B retention), so ±1 row on 45 is inside what one
  repeat pair cannot resolve. A ≥3-repeat median is the instrument the learnings prescribe; it
  was not run (model budget). The +4/+3 direction is larger than that band's per-repeat noise on
  *this* metric, but it is not proven to be.
- **The `S2` arm was not run** — the arm where `component`/`interface` have material.
- **`kind_oracle.py` records no provenance field** (no commit sha, no menu list) in its output
  JSON. The wrapper's artifact therefore carries `head_menu_size` explicitly and the per-arm
  `assigned_counts`, and the arms are both from one commit by construction. Adding a sha to the
  tool is #14936's business, not this change's.
- **The historical committed baseline** (`runs/kind-oracle.json`, menu 48 with
  `architectureDoc` offered) is **not** the control arm here: it differs in two variables
  (`architecture` AND the document-kind menu). It is quoted only as the reason the control arm's
  `20/45` is a reproduction of a known figure, never as the comparison.

## The wrapper

`docs/evidence/14936/oracle_ab_15643.py` — committed beside this file, so the control arm is
re-runnable. The one variable that matters most is inlined there as a constant rather than
re-derived: `RETIRED_DESC` is the retired kind's SHIPPED description, verbatim from
`packs/product-strategy/manifest.yaml` at `8274d407fa^`. A re-run with different wording is a
DIFFERENT control, not this one — which is exactly why it is a constant with a comment, not a
recomputation.

Raw per-row output for both arms: `oracle-component-interface-ab.json` beside this file.
