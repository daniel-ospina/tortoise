---
title: "#14911 — NAND operator audit: every operator classified, nothing sampled"
type: evidence
domain: platform
doc_status: live
created: 2026-12-01
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, epistemic belief layer, NAND operators, mechanism conformance
aboutObjects: "#14911, #14922, #14910, nand_contradictions, docs/evidence/14911-nand-audit/nand-classification.json"
ownedBy: epistemic-team
---

# #14911 — NAND operator audit (evidence bundle)

Settles `#14922`'s finding that NAND contradiction operators reach *"44–50 across the two after
runs, in 10 of 13 tiers"* — measured as a rate instead of illustrated with two examples — and closes
the instrument hole that made the claim unfalsifiable. `#14922` is also explicit that the BEFORE arm
is **UNMEASURED** for that counter (it does not exist at that head), **never zero**; this bundle keeps
that distinction rather than rendering an absent key as `0`.

**Read [`REPORT.md`](REPORT.md) first.** [`TABLE.md`](TABLE.md) is the deliverable: every NAND operator
the two after runs wrote — 131 rows, nothing sampled — with both statements verbatim, the class it
carries and the sentence that justifies it.

| piece | what it does |
|---|---|
| `enumerate_nand.py` | builds the population from the committed artifacts of `../14911-rerun-stages14/` — **no graph, no socket, no model call**. Two populations, because they differ: `dispatch` (the rows `stats.nand_contradictions` counts — the report's 44 / 50) and `graph_only` (NAND operator points the read-back holds that no dispatch decision accounts for) |
| `classify_nand.py` | the classification — (a) stated alternative / (b) options of one decision / (c) spurious with a named subtype / **(d) constraint-derived incompatibility** (#14924) — from a **declared per-tier role matrix**, so the adjudication is auditable cell by cell. (d) is decided BEFORE the matrix and requires the operator's structured `constraint` record, because the class is defined as recording *which* constraint made the NAND true. An unresolved role fails the run rather than being bucketed |
| `sync_corpus_ground_truth.py` | writes that adjudication into `../14911-layered-eval/corpus/corpus.json` as each tier's `expect.nand_ground_truth`; `--check` fails if the corpus and the adjudication drift, so the audit and the instrument cannot disagree |
| `nand-operators.json`, `nand-classification.json` | the machine-readable population and labels |
| `rescored-{before,after-run1,after-run2}.json` | the **existing** run artifacts re-scored under the amended scorer (`score_tiers.py --artifacts … --out …`), so the instrument added after the runs produces a number for the runs already in hand |

**The headline numbers.** The counted population is **4.3 %** correct (4 of 94); the population the
counter cannot see is **70.3 %** correct (26 of 37). Class (b) — "the count is right and the
denominator was wrong because NAND also means mutually exclusive options" — is **zero in the counted
population** (the option pair was never written by the after runs), though not zero in the instrument:
the layered eval's own run scores one class-(b) operator (`out/scores.json` row 24, `by_class` b = 1),
so the class is real and the row's falsifier has an instance. The conclusion is unchanged, but the
count changes: **two** questions in the corpus pose competing answers, both with *k* = 2 — `T-nand`'s
palette and `T-evidence-ordering`'s (*"What colour is the dashboard palette, as far as we know?"*,
answered `red` then `blue`; its own `nand_pairs[0].why` calls it *"a second NAND opportunity"*) — so
the option reading supplies at most two correct operators per run, four across both runs, and even
granting all of them the most generous bound is **8 of 98 = 0.082**, against 90 spurious ones in the
counted population. `REPORT.md` §2.1 states the corrected arithmetic and the row-by-row evidence.

NAND precision over every operator written drops **0.609 → 0.286 / 0.231** across the
regression, and fails the new pre-registered bar (≥ 0.90) in every sample. ⚠️ The `before/` re-score is
**UNMEASURED**, not 0.565: the row-24 population guard refuses a sample in which one `(tier, profile)`
row wrote an operator whose role pair the declared matrix has no cell for
(`NIGHTLY_REWRITE|BELIEVED_ROUTINE`), so the pre-regression comparison rests on `#14913`'s graded
0.609 — see `REPORT.md` §3.1, which also states why the missing cell is not added here.
