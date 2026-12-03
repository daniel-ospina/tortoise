---
title: "#14911 — every NAND operator the re-run wrote, classified: the over-firing is the rule AND its scope"
type: evidence
domain: platform
doc_status: live
created: 2026-12-01
subjects.team: epistemic-team
aboutSubjects: Tortoise NAND operators, NLI contradiction detection, mechanism conformance
aboutObjects: "#14911, #14910, #14913, #14922, docs/evidence/14911-rerun-stages14/, docs/evidence/14911-layered-eval/"
ownedBy: epistemic-team
---

# NAND operator audit — what the 44 / 50 actually are

**The question.** `#14922`'s report (§1, "The answer in one paragraph") reports NAND contradiction
operators reaching *"44–50 across the two after runs, in 10 of 13 tiers (15–18 of the 26 tier-profile
runs), on a corpus that declares two NAND pairs"*. That claim rested on **two representative
examples and a counter**. This bundle settles it: every operator is enumerated, every one is
classified, and the instrument is fixed so the number can be *scored* rather than told.

**Two explanations had to be separated, and the tally could not separate them:**

1. **over-firing** — contradictions minted between statements that agree, or where one causes the
   other;
2. **a legitimate count with the wrong denominator** — in this ontology `NAND` also carries
   `mutuallyExclusive`, so a decision with *k* options correctly yields **C(k,2)** operators, and
   "the corpus declares two contradictions" would be the wrong yardstick.

**Answer: (1), decisively. (2) contributes exactly zero.** Across 131 operators and four run
profiles, the option-pair class is **0** — see §2.

---

## 1. The population — and the counter is not the graph

| population | what it is | R1 | R2 |
|---|---|---|---|
| **dispatch** | `connection_dispatch.nand[]` with `verdict == "contradiction"` — the rows `stats.nand_contradictions` counts, i.e. the report's **44 / 50** | 50 | 44 |
| **graph_only** | NAND **operator points in the read-back** that no dispatch decision accounts for | 22 | 15 |
| **distinct graph operators** | every NAND operator the read-back holds, deduped by id | 63 | 52 |
| distinct dispatch *pairs* | the 50 / 44 collapse to this once 2 duplicate writes are removed | 49 | 43 |
| dispatch decisions that wrote **no** graph operator | decided "contradiction", wrote nothing | 10 | 7 |

Two things follow, and both are instrument findings:

- **`stats.nand_contradictions` is not the graph.** `T-noop` (core, R1) writes **two** NAND operators
  between a restatement and a belief about the question, and the counter reads **0**, because it sums
  the stage-3 dispatch arm only while the extraction arm's own emitted NANDs go uncounted. A reader
  taking 44 / 50 as "operators in the graph" is reading a subset.
- **Four of the uncounted operators were pairs the triage itself HELD**, and a `held` verdict is not
  a gate on the write: in `T-noop` (core, R1 — **two** pairs), in `T-same-name-different-parent`
  (core, R1) and in `T-nand` (product-strategy, R2) the `connection_dispatch.nand[]` decision for that
  exact pair reads `verdict: held` — *"the scope test is inconclusive and the triage returned no
  label"* — and a NAND operator exists on that pair anyway. It is a separate defect from over-firing and
  it is invisible to the counter for the same reason the other 33 are: all four sit in `graph_only`.
  The two `T-noop` pairs matter most — that tier exists to prove a restatement is not a contradiction,
  and its two operators are exactly the false positive the tier was built to catch.
- **Two of the counted rows are the same pair written twice** (`T-alias`, R1 core and R2
  product-strategy: *"Acme Corp signed its renewal in March…"* ↔ *"…registered to Acme Corp rather
  than to the trading name"*). The counter counts **writes**, not distinct contradictions.

`enumerate_nand.py` builds all of this from the committed artifacts alone — no graph, no socket, no
model call — and `--check` reds if a NAND count ever exceeds the artifact's own
`structure.operators`.

## 2. The classification (four-way since #14924) — all 131 rows, nothing sampled

Full table, row by row, with both statements verbatim and the reason: [`TABLE.md`](TABLE.md).
⛔ **Class (d) `constraint_derived` was added by #14924** and is decided BEFORE the matrix, from the operator's structured `constraint` record rather than from a role pair — a constraint-derived NAND (60 % + 70 % of one budget) was previously filed as *spurious*, which is why a precision bar over this population could not reward the right answer. The narrative below predates it; the class tables in [`TABLE.md`](TABLE.md) carry the (d) column.

The class comes from a **declared per-tier role matrix** (`classify_nand.py` — roles recognised by
keyword sets, class read off the role pair), so the adjudication is auditable: a reader who disagrees
with one matrix cell can see every operator that cell decided. A row whose roles do not both resolve
is `unclassified` and fails the run — there are none.

| population | rows | (a) stated alternative | (b) options of one decision | (c) spurious | **NAND precision** |
|---|---|---|---|---|---|
| **dispatch** (the 44 / 50) | **94** | 4 | **0** | **90** | **0.043** |
| **graph_only** (uncounted) | 37 | 26 | 0 | 11 | **0.703** |
| **total** | **131** | 30 | 0 | 101 | 0.229 |

**The inversion is the finding.** The counted population is **4.3 %** correct; the population the
counter cannot see is **70.3 %** correct. The mechanism that got worse is the one the report counts;
the one it does not count is largely doing the right thing (belief-revision NANDs: *"the nightly job
was believed to be just routine maintenance"* ↔ *"it performs hot-region compaction… under 50 ms"*).

### 2.1 The denominator explanation is refuted, not diluted

Class (b) is **zero in the counted population** — the option pair was never written by the two
after runs — but it is **not zero in the instrument**, and this report should not claim otherwise:
the declaration writes **two class-(b) cells** into `T-nand` (`BLUE_ASSERT|RED_BELIEF`,
`RED_ORIGINAL|BLUE_ASSERT`) and the layered eval's own run scores one of them
(`out/scores.json` row 24 → `by_class {"a": 13, "b": 1, "c": 9}`, the `RED_BELIEF ↔ BLUE_ASSERT`
operator, `correct: true`). So the row's own falsifier — *"if a reviewer finds a counted operator
that is a legitimately-hypothetical option pair … the (b) class is non-zero"* — has an instance, just
not in the 131 rows the audit counts. The denominator conclusion does not move: granting the option
reading every operator it could supply — **2 questions × C(2,2) = 1 pair each × 2 runs = 4** — the
denominator goes from **94** to at most **98** and the numerator from the measured **4 of 94 = 0.043**
to at most **8 of 98 = 0.082**. The claim was that a few 3–4-option decisions might produce
dozens of *correct* operators. It cannot:

- ⛔ **TWO decisions in the corpus pose competing answers, both with `k = 2`, and an earlier revision
  of this paragraph said "exactly ONE" — the corpus refutes it.** `T-nand` asks *"Which palette are
  we shipping for the dashboard?"* and is answered `red`, then `blue`. `T-evidence-ordering` asks
  *"What colour is the dashboard palette, as far as we know?"* and is answered `The dashboard palette
  is red.` then `The dashboard palette is blue — Kimmy said so in the 12 March design review`, and its
  own `expect.nand_pairs[0].why` reads *"the same slot, two incompatible values — **a second** NAND
  opportunity independent of the reversal phrasing in T-nand"*. That is the same slot with two
  candidate values, i.e. exactly the option shape this paragraph exists to bound — the four-rows-of-8
  accounting two bullets below already counts its `PALETTE_RED|PALETTE_BLUE` and
  `BELIEVED_RED|PALETTE_BLUE` rows among the pairs that do pair one option set. Every **other**
  question in the corpus has a single-sentence answer (*"What does the nightly job do?"*, *"Did the
  renewal land?"*, *"Do Alpha and Beta share any code?"*), where two different answers would be the
  genuine contradiction the design names.
- So the option reading can supply **at most two correct operators per run — four across both runs**,
  taking the most generous possible upper bound to **8 of 98 = 0.082**, against **90** spurious
  operators in the counted population. Not 44–50, not on any reading of it.

  ⚠️ Two tempting option sets are **not** options of one decision, and reading them as one is the same
  token-coincidence error the instrument makes: *"Alpha's login is passwordless … Beta's login is
  SSO-only"* is two facts about **two different products** (compatible), and the audit-log module is
  **shared** — there is no share-vs-not decision anywhere, only a belief that it was separate.
- And the rows that actually pair two members of one option set are **8 in 131**, every one of them
  already counted where it belongs: **5 are (a) stated alternatives** (the red belief and the blue
  correction — the corpus states the reversal outright) and **3 are (c) `agreement`**, because their
  second side is the *refutation* of the first rather than an alternative to it (*"red is wrong for an
  alerting surface"* ↔ *"blue is the right palette for the dashboard"* — both true together). None of
  these 8 asserts two options as jointly-exclusive alternatives. The one operator that DOES pair them
  as option values is in the layered eval's own run, not in these 131, and is classed **(b)** there.

  Reproduce: those 8 rows are in `TABLE.md` under `T-nand` / `T-evidence-ordering`; the palette
  question and its two answers are in `corpus/corpus.json` under `T-nand`.

The "wrong denominator" worry was worth raising and is now closed with a count.

### 2.2 What the spurious ones actually are

| subtype | rows | what it is | a worked row (verbatim from `TABLE.md`) |
|---|---|---|---|
| `agreement` | 78 | one side restates, entails, or is the same claim restated | *"The nightly job is a capability called hot-region compaction, not routine maintenance."* ↔ *"The nightly job rewrites the hot region of the store, and that rewrite is what holds the read latency target."* (`after-run1·T-cross-document/core`) |
| `reason` | 10 | one side is the CAUSE / JUSTIFICATION of the other | *"Tortoise ships memory re-injection, which re-surfaces a past decision when a related question is asked later"* ↔ *"Memory re-injection is why renewal conversations start with the graph rather than with a search box"* (`after-run2·T-easy/product-strategy`) |
| `unrelated` | 9 | independent facts that share vocabulary | *"Acme Corp signed its renewal in March at the same seat count"* ↔ *"The Acme Corp renewal contract is registered to Acme Corp rather than to the trading name"* |
| `qualification` | 4 | one side weakens the other's *certainty* — the MITIGATES shape, not a refutation of its truth | *"The onboarding-causes-churn claim is weaker than it sounds because the churn figure covers only the first quarter…"* ↔ *"Slow onboarding causes customer churn: every account that reached value inside a week renewed…"* (`after-run1·T-mitigation/core`) |

⛔ **These worked rows are quoted from the committed `TABLE.md`, not written from memory** — an
earlier revision of this table put the `reason` row under `agreement` and cited a
`qualification` statement (*"the correlation is real within the measured slice…"*) that appears in
**none** of `TABLE.md`, `nand-classification.json` or `nand-operators.json`. In a document whose §2
promises "both statements verbatim and the reason", a citation that resolves to nothing is the
defect this bundle exists to catch.

`qualification` deserves its own line: **three of those four rows are `T-mitigation`** — the tier
built to test that an argument which **weakens an existing inference** lands as a mitigation on the
bridge — **not** as a NAND on the claim, and the **fourth is `T-evidence-ordering`**
(`PALETTE_RED` ↔ `NEVER_CONFIRMED`: *"The dashboard palette is red"* ↔ *"Red was never confirmed by
anyone"*), the same weakening shape about a claim's evidential status. Writing NAND there is not a
near miss; it is the wrong epistemic mechanism, and it moves EP in the wrong direction.

## 3. The rate, per tier, and what it is a rate *of*

Two numbers, deliberately kept apart:

**3.1 Row 24 — NAND precision over every operator written in every tier** (the new pre-registered bar,
`PREREGISTRATION.md` §8, bar ≥ 0.90):

| sample | operators written | scored | correct | **precision** | `stats.nand_contradictions` |
|---|---|---|---|---|---|
| `origin/main` before the regression (`before/`) | 24 | 23 | 13 | **UNMEASURED** (raw 13/23 = 0.565, *not graded* — see below) | **UNMEASURED** (key absent at that head) |
| `#14922` after-run 1 | 63 | 63 | 18 | **0.286** | 50 |
| `#14922` after-run 2 | 52 | 52 | 12 | **0.231** | 44 |
| `#14913`'s recorded run | 23 | 23 | 14 | **0.609** | **UNMEASURED** (key absent at that head) |

⛔ **THE `before/` LEG IS UNMEASURED, and this row says so instead of quoting 0.565.** Re-scored with
the committed scorer it returns `value: null`, `verdict: UNMEASURED`, `population_ok: false`,
`fully_unscored: ["T-cross-document/product-strategy"]` — the row-24 population guard (§3.1, the
absolute rule landed in `63d956f`) firing on this report's own headline sample. That `(tier, profile)`
row wrote exactly one operator, whose role pair `NIGHTLY_REWRITE|BELIEVED_ROUTINE` the declared
tier matrix has no cell for, so its class is `null` and the tier lost its whole population. The
raw 13/23 is therefore **reported and not graded**: a denominator the declaration cannot resolve is
not a population row 24 can grade, which is the rule this same row enforces on every other sample.
⚠️ The missing cell is **not** added here — adding a ground-truth cell after seeing that it restores a
PASS-adjacent grade is the post-hoc edit `PREREGISTRATION.md` §3.2 exists to forbid, and the sibling
cell (`LATENCY_MS|BELIEVED_ROUTINE`, the same belief-revision shape) is already declared `a`. A
future PR may adjudicate the pair on its own evidence; this one reports the gap.

**Precision drops by roughly half — 0.61 → 0.29 / 0.23 — and the counted arm is 4 %.** The
comparison now rests on the **one pre-regression sample that the instrument can grade**, `#14913`'s
recorded run at **0.609** (`population_ok: true`), against the two after runs at **0.286** and
**0.231**. All three fail the new bar, so the claim is unchanged: the over-firing is **not**
introduced by `#14912`; what `#14912` adds is **volume** (23 → 52–63 operators) and a counter that
makes the volume visible. The `before/` leg is dropped from the comparison rather than moved to
support it.

**3.2 Per tier and profile, over the audited population** (dispatch + uncounted, 131 rows):

| run | tier | profile | rows | (a) | (b) | (c) | precision |
|---|---|---|---|---|---|---|---|
| R1 | T-alias | core | 5 | 3 | 0 | 2 | 0.60 |
| R1 | T-alias | product-strategy | 3 | 2 | 0 | 1 | 0.67 |
| R1 | T-cross-document | core | 3 | 0 | 0 | 3 | 0.00 |
| R1 | T-cross-document | product-strategy | 3 | 1 | 0 | 2 | 0.33 |
| R1 | T-cross-paragraph | core | 8 | 2 | 0 | 6 | 0.25 |
| R1 | T-cross-sentence | core | 4 | 0 | 0 | 4 | 0.00 |
| R1 | T-cross-sentence | product-strategy | 1 | 0 | 0 | 1 | 0.00 |
| R1 | T-enrich | core | 4 | 0 | 0 | 4 | 0.00 |
| R1 | T-enrich | product-strategy | 2 | 0 | 0 | 2 | 0.00 |
| R1 | T-evidence-ordering | core | 2 | 1 | 0 | 1 | 0.50 |
| R1 | T-evidence-ordering | product-strategy | 2 | 1 | 0 | 1 | 0.50 |
| R1 | T-mitigation | core | 4 | 0 | 0 | 4 | 0.00 |
| R1 | T-mitigation | product-strategy | 5 | 0 | 0 | 5 | 0.00 |
| R1 | T-nand | core | 9 | 2 | 0 | 7 | 0.22 |
| R1 | T-nand | product-strategy | 3 | 1 | 0 | 2 | 0.33 |
| R1 | T-noop | core | 2 | 0 | 0 | 2 | 0.00 |
| R1 | T-portfolio-reuse | core | 3 | 2 | 0 | 1 | 0.67 |
| R1 | T-portfolio-reuse | product-strategy | 2 | 1 | 0 | 1 | 0.50 |
| R1 | T-same-name-different-parent | core | 3 | 2 | 0 | 1 | 0.67 |
| R1 | T-same-name-different-parent | product-strategy | 4 | 0 | 0 | 4 | 0.00 |
| R2 | T-alias | core | 4 | 2 | 0 | 2 | 0.50 |
| R2 | T-alias | product-strategy | 3 | 0 | 0 | 3 | 0.00 |
| R2 | T-cross-document | core | 6 | 0 | 0 | 6 | 0.00 |
| R2 | T-cross-document | product-strategy | 6 | 2 | 0 | 4 | 0.33 |
| R2 | T-cross-paragraph | core | 2 | 0 | 0 | 2 | 0.00 |
| R2 | T-cross-paragraph | product-strategy | 3 | 0 | 0 | 3 | 0.00 |
| R2 | T-cross-sentence | core | 1 | 0 | 0 | 1 | 0.00 |
| R2 | T-easy | product-strategy | 3 | 0 | 0 | 3 | 0.00 |
| R2 | T-enrich | product-strategy | 4 | 0 | 0 | 4 | 0.00 |
| R2 | T-evidence-ordering | core | 2 | 1 | 0 | 1 | 0.50 |
| R2 | T-evidence-ordering | product-strategy | 3 | 1 | 0 | 2 | 0.33 |
| R2 | T-mitigation | core | 4 | 0 | 0 | 4 | 0.00 |
| R2 | T-nand | core | 7 | 1 | 0 | 6 | 0.14 |
| R2 | T-nand | product-strategy | 4 | 2 | 0 | 2 | 0.50 |
| R2 | T-portfolio-reuse | core | 2 | 1 | 0 | 1 | 0.50 |
| R2 | T-portfolio-reuse | product-strategy | 4 | 2 | 0 | 2 | 0.50 |
| R2 | T-same-name-different-parent | product-strategy | 1 | 0 | 0 | 1 | 0.00 |

**Five tiers are 0.00 over every row they have — 34 rows, no correct operator between them:**
`T-mitigation` (13 rows), `T-enrich` (10), `T-cross-sentence` (6), `T-easy` (3) and `T-noop` (2). The
tier totals, over both runs and both profiles:

| tier | rows | correct | spurious | precision |
|---|---|---|---|---|
| T-cross-sentence | 6 | 0 | 6 | 0.000 |
| T-enrich | 10 | 0 | 10 | 0.000 |
| T-mitigation | 13 | 0 | 13 | 0.000 |
| T-noop | 2 | 0 | 2 | 0.000 |
| T-easy | 3 | 0 | 3 | 0.000 |
| T-cross-paragraph | 13 | 2 | 11 | 0.154 |
| T-cross-document | 18 | 3 | 15 | 0.167 |
| T-same-name-different-parent | 8 | 2 | 6 | 0.250 |
| T-nand | 23 | 6 | 17 | 0.261 |
| T-evidence-ordering | 9 | 4 | 5 | 0.444 |
| T-alias | 15 | 7 | 8 | 0.467 |
| T-portfolio-reuse | 11 | 6 | 5 | 0.545 |

Two of the zero tiers are structural and one is the design's own line:

- `T-enrich` states **one fact twice** (value unchanged, epistemic status changed). Every NAND between
  those statements asserts that the two statements cannot both be true — and they are *both* true, by
  construction. That tier can never produce a correct NAND, so any NAND there is pure false positive.
- `T-mitigation` is the MITIGATES tier (§2.2).
- `T-cross-document` states one capability three ways; the same argument applies.

## 4. Verdict — the **rule** is the defect; the **scope** is why it is everywhere

Both, and the artifacts separate them cleanly. Neither is a threshold question, and no threshold was
touched.

**4.1 The rule.** Every one of the 94 counted operators was decided by the **`scope` band**
(`rung: scope`, `band: scope`, 94 of 94 — no exception). The record's own `evidence` field states the
rule verbatim:

> *"competing answers to one question (['asked','decision','later','past','question',…] vs
> ['customer's','decision','entry',…]) with a refutation cue — mutually exclusive"*

That is a **lexical token-set-difference rule with a refutation-cue token**, exactly what `#14910`
stage 3 says must never be the decision (*NAND is an NLI decision over a question-scoped candidate
set, never a similarity threshold*). Three measurements of the rule failing:

- **77.7 % of the counted operators (73 of 94) land on tiers that declare NO NAND pair at all** — the
  rule fires where nothing contradicts.
- **61.7 % (58 of 94) have DISJOINT answer sets** (`answer_overlap: []` — the field is the
  *intersection* of the two answer sets, so `[]` means the two sides share no answer; it does NOT mean
  either side is empty). **4 of those 58 have an actually empty side**, and no dispatch row outside
  those 4 is degenerate. The finding is therefore about the rule, not about a broken input: a
  non-empty-vs-non-empty disjointness is what the token-set difference already asserts, so the rule
  passes on inputs an NLI decision would call merely unrelated (see the cosine line below).
- **Cosine median 0.207, minimum 0.0, and 10 of 94 ≥ 0.50.** The rule is not measuring similarity and
  is not measuring entailment; it is comparing token sets of two unrelated statements and calling the
  difference a contradiction.
- **The NLI rung never decides.** `stats.nand.jev` and `stats.nand.escalated` read `0` in all 64
  after-run receipts that carry the NAND stats, and every operator is decided in the `scope` band —
  `bands.nand.escalated` cannot report otherwise, since that key is initialised and never written.
  This is not for want of candidates: `stats.nand.pairs` is non-zero in **57 of the 64**, so the rung
  is not bypassed for lack of anything to decide. `bands.nand.held` — the pairs the scope test left
  **unresolved** — ranges 0–10 and is 0 in 21 of the 64. So the mechanism the design specifies is not
  merely inaccurate here — it did not run.

**4.2 The scope.** The same rule is applied to **every pair of statements sharing a subject**, not to
option sets or to question-scoped candidate answers. That is why the damage is spread across **16
tier-profile rows in R1 and 13 in R2** rather than sitting on the two tiers that declare
contradictions, and why the worst tiers are the ones whose design point is *agreement* (`T-enrich`)
or *mitigation* (`T-mitigation`). The census's own total is 20 and 17 — that figure counts **every**
`(tier, profile)` row that wrote an operator, `T-nand` and `T-evidence-ordering` included (four rows
across two profiles), so it cannot be the number that measures the *spread* away from them; the
non-declaring count is the one `nand-operators.json` → `census.tier_profiles_with_operators_non_declaring`
records, and 56 of 72 operators in R1 (43 of 59 in R2) are in those rows.

**4.3 What the audit does NOT say.** It does not say the extractor got worse at contradictions: the
uncounted extraction-emitted NANDs are 70 % correct, and the tier that declares a contradiction still
finds it (recall 1.000 in both arms). The regression is a **second write path** — stage 3's
`scope`-band arm — which mints a large, mostly-wrong operator population, and a **counter that reports
only that path**, which made the population look like 44–50 rather than 63 / 52.

## 5. The instrument hole, and the fix

**The hole.** Ref 13 (`nand_false_positives ≤ 1`) is a false-positive bar over `T-nand`'s **two**
declared `paraphrase_pairs`, and it had **never fired**: no negative survived "resolved AND
undisputed". A run that minted fifty contradicting operators across the other tiers still reported
*NAND holds*. The re-run's §6 named this blind spot; this lane closed it.

**Three instrument changes, all recorded in `PREREGISTRATION.md` §8 (written 2026-12-01, before the
next scoring run) — no pre-registered bar was moved and no ground truth was edited.**

1. **`says_tokens` could never match a declared function word.** `T-nand`'s second hard negative is
   declared as `["red", "not", "ship"]`; the matcher compared the declared set against
   `content_tokens`, which **drops** stopwords — `not` among them. That pair was therefore permanently
   "unresolved", in every run, which is half of why ref 13's population stayed empty. A declaration is
   what a human wrote, so the test is now membership in the text's words. **Ref 13 now resolves** on
   one profile (`1 PASS`), and its `≤ 1` bar is visibly too loose to mean anything — which is a reason
   to add a bar, not to tighten one after the fact.
2. **Row 24 — `nand_precision ≥ 0.90`, over every NAND operator written in every tier**, each tier
   judged against its declared `expect.nand_ground_truth`. An operator whose statements do not both
   resolve to a declared role is **UNSCORED** and reported (`nand_operators_unscored`) — in neither the
   numerator nor the denominator, because assuming it correct hides the defect and assuming it spurious
   manufactures one.
3. **Absent is not zero.** `stats.nand_contradictions` is now `UNMEASURED` where the key does not exist
   at that head, instead of summing to `0` — the exact class of error the re-run's §6 polices about the
   before arm.

**The ground truth is this audit**, not a decree: `sync_corpus_ground_truth.py` writes the 131-row
adjudication into the corpus and its `--check` mode fails if the corpus and the adjudication drift.

**Re-scored existing artifacts** (`score_tiers.py --artifacts DIR --out FILE`, artifacts untouched):
`before/` **UNMEASURED** (raw 13/23, ungraded — §3.1 states why), after-run1 **0.286**, after-run2
**0.231**; the recorded `#14913` bundle **0.609**. All three graded samples fail the 0.90 bar. The
bundles are committed beside this report as `rescored-{before,after-run1,after-run2}.json`, and
`tests/test_14911_layered_eval.py` re-derives row 24 from the committed artifacts and pins it to these
files, so a stale re-score cannot survive a green suite again (the guard landed in `63d956f` and the
artifacts were not regenerated with it — that is what made the `0.565` the `before/` leg no longer
grades).

## 6. What this lane could not do

- **`live-v5` was never addressed** and no product code was changed: this is evidence plus instrument.
- **The graph population is a lower bound.** `expanded` is capped at 80 ids per artifact
  (`run_tiers.py`), so a NAND operator whose endpoints were never expanded is not in the read-back.
  Every count here is "operators the read-back holds", compared against the artifact's own
  `structure.operators` total, and never presented as the graph's absolute total. **Row 24 now names
  where that bound bites**: `read_back_shortfall` is the operators a `(tier, profile)`'s
  `stats.nand_contradictions` attests that the read-back does not list — **6 in after-run 1, 4 in
  after-run 2**, one per affected row, while the audit's own census reads `dispatch=50 (in graph 40)`
  and `44 (37)`. It is reported and never graded, because the two populations are different objects:
  the audit enumerates `connection_dispatch.nand[]` (so its 94 is the counter's population), while
  row 24's denominator is the operator read-back — **63 / 52**, which is now exactly the census's
  `distinct_graph_operators` (63 / 52) and NOT the same population as the 94. Two MORE ways a declared
  row can grade nothing, and they are disjoint: `missing_rows` is a `(tier, profile)` that wrote NO
  artifact at all, and `unmeasured_rows` is one whose artifact EXISTS but is not `ok` — refused as
  stale, or crashed before writing. Both make the row UNMEASURED rather than smaller; a row appears
  in at most one of the two lists. An earlier revision of this section read the denominator as 61 / 51 because
  `point_relations` deduped by `(mechanism, src, dst)` and so merged two distinct operators that
  shared one directed pair; measured on the committed run artifacts, the read-back held 63 and 52
  operator ids. The graded precision therefore moved **0.295 → 0.286** and **0.235 → 0.231** (both
  still `FAIL`), and the three recovered operators are class (c) — the direction that had favoured the
  mechanism.
- **Direction was not audited.** A NAND records `->` (refutes) or `<->` (mutually exclusive); the
  read-back carries `direction` on the relationship rows but the dispatch decisions do not, so whether
  each operator was written in the intended direction is a separate question this lane did not measure.
- **The two mandate files the dispatch orders a lane to read** —
  `~/.pi/agent/state/LANE-BRIEF-PREAMBLE.md` and `~/.pi/agent/state/TORTOISE-GRAPH-BRIEF.md` — **do not
  exist on this box and are provisioned by nothing** (agent-infra#3377 / #1193). Those readings were
  not performed and are not claimed.

## 7. Reproduce

```bash
cd docs/evidence/14911-nand-audit
python3 enumerate_nand.py                  # the population, from committed artifacts only
python3 classify_nand.py --check           # the three-way classes; non-zero on any unclassified row
python3 sync_corpus_ground_truth.py --check # corpus ground truth == this adjudication

cd ../14911-layered-eval
python3 score_tiers.py --artifacts ../14911-rerun-stages14/after-run1 --out /tmp/r1.json
python3 score_tiers.py                     # the recorded bundle, re-scored under the amended rules
```
