---
title: "#14911 re-run — does #14912 (stages 1–4) actually move the pre-registered tiers?"
type: evidence
domain: platform
doc_status: live
created: 2026-12-01
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, mechanism conformance, write-path integration
aboutObjects: "#14911, #14910, #14912, #14913, docs/evidence/14911-rerun-stages14/TABLES.md"
ownedBy: epistemic-team
---

# #14911 re-run: stages 1–4 against the pre-registered instrument

**The question.** `#14912` (`feat/14910-integration-12`, head `c0a8cd02ada`) adds batch
normalisation, the identity outcome, a type-dispatched connection and an admission test to the write
path, and its own evidence bundle reports the eval's tiers moving. The pre-registered instrument from
`#14911`/`#14913` is the thing that decides whether they did. **This lane ran that instrument — not a
second runner, not a re-scoring, not a threshold edit — against the PR head.**

| | |
|---|---|
| **Instrument** | `docs/evidence/14911-layered-eval/` — corpus, two pack profiles, `run_tiers.py`, `score_tiers.py`, 42 pre-registered thresholds |
| **Instrument identity** | `git diff origin/main -- docs/evidence/14911-layered-eval/ tests/test_14911_layered_eval.py` is **empty**: the harness, corpora and thresholds are byte-identical to the merged `#14913` |
| **BEFORE** | `origin/main` @ **`5aa5ea49506`** — the PR's own branch point, i.e. the mechanism *without* stages 1–4. **Two samples**: `#14913`'s recorded run (`baseline-committed/`, the one the issue cites) and a **fresh run of this lane** (`before/`) |
| **AFTER** | `origin/feat/14910-integration-12` @ **`c0a8cd02ada`** — **two fresh runs** (`after-run1/`, `after-run2/`) from a detached worktree at that head |
| **Isolation** | one fresh graph per (profile, tier), `t14911_<profile>_<tier>`, on this lane's own containers (`fdb-lane-79d3730ffa` :16397 for BEFORE, `fdb-lane-3d7864ed97` :16398 for AFTER). **Never `live-v5`**, never the shared 6379 instance |
| **Model** | the extractor default (`deepseek-v4-flash`; the provider serves `deepseek-flash`, which the product records as a substitution) — the same on every sample |
| **Cost** | **2,449,483 tokens, 331 calls, `cost_usd` 0.1208** over the three fresh runs (see §9) |
| **Thresholds** | untouched. Carried verbatim from `PREREGISTRATION.md`; every value below is the scorer's |

The full generated comparison — all 42 rows per sample, the stability table, every measured metric —
is [`TABLES.md`](TABLES.md), produced by [`compare_runs.py`](compare_runs.py) from the committed
`scores.json` bundles. It reads artifacts only: no graph, no socket, no model call.

---

## 1. The answer in one paragraph

**Stages 1–4 fix one mechanism, and it is the one the last report called the hardest: the reversed
arrow.** `T-cross-sentence` and `T-cross-paragraph` go from **FAIL 0.000 (stored backwards)** to
**PASS 1.000** on the business pack, in **both** after samples, and the `relation_reversed` flag goes
1 → 0; the dispatch record names the rung that did it (`part_of`, `band`). That is a real, stable,
pre-registered win, and it lifts `hasPart` precision **0.8 / 0.6 → 1.0** and recall **0.1875 / 0.0625 →
0.3125** (recorded / fresh BEFORE, against 1.0 and 0.3125 in both after runs).
**Beyond that arrow, nothing moves.** Alias merge is still 0.000 (one entity, but `Acme Corp`
unaddressable — surface-form coverage 0.5, unchanged), NOOP and ENRICH are still 0.000 on both
profiles (a restatement still multiplies the claim layer in **all eight** tier-profile runs — `Point`
reads 4→6, 4→8 recorded; 7→11, 4→9 fresh BEFORE; 5→12, 4→8, 4→7, 5→9 after — and lands as a
*supersession* in 3 of the 6 runs that record the counter, the NOOP arm firing in exactly one; a
second source attaches nothing in **67 of the 68 after receipts** (34 of 34 in run 1, 33 of 34 in
run 2) — the `sources_attached` key is
**absent from every BEFORE receipt**, so before is UNMEASURED for it, and the one after receipt that
attaches a source is `after-run2` / core `T-noop`, `1`, whose
`points[1].identity_outcome.reason` reads `"same fact, new source"` (§4)),
`T-portfolio-reuse` is still 0/1 with **`band_reuse: 0` in both after runs** (`connection_dispatch`
is absent at the BEFORE head) — the reuse arm never fired on the sentence it was written for — `T-cross-document`
still never links the feature to the product, `T-minutiae` is still vacuous (the tier creates **zero**
entity nodes, so the admission test has nothing to admit), and the core profile still mints almost no
entities, which fails six rows for a reason stages 1–4 do not address. Raw tally **14 → 16–17 PASS**,
but **two** of those rows (refs 3 and 4) survive the noise band and the rest are indistinguishable
from run-to-run variance (§3). **And there is a regression the instrument does not score: NAND
contradiction operators reach **44–50** across the two after runs, in 10 of 13 tiers (15–18 of the
26 tier-profile runs), on a corpus that declares two NAND pairs (four per run, one per profile) —
and the counter that counts them **does not exist at the BEFORE head**, so the before arm is
UNMEASURED for it, never zero** (§6). The design's *contradiction*
claim — the strongest thing this eval ever measured — is now over-firing, and by the issue's own
falsifier logic a NAND operator is not a cosmetic error: it moves EP.

---

## 2. Tallies

| sample | PASS | FAIL | UNMEASURED |
|---|---|---|---|
| BEFORE — `#14913`'s recorded run (as committed) | 14 | 20 | 8 |
| BEFORE — this lane, fresh run of `origin/main` | 14 | 19 | 9 |
| AFTER — run 1 (`c0a8cd02ada`) | **17** | 17 | 8 |
| AFTER — run 2 (`c0a8cd02ada`) | **16** | 18 | 8 |

⛔ **The baseline is 14/20/8, not the 16/20/6 quoted in `#14913`'s PR title and body.** The committed
`scores.json` — the artifact that carries the verdicts — sums to 14 PASS / 20 FAIL / 8 UNMEASURED, and
`REPORT.md` §2 of that bundle says the same. The PR title disagrees with its own artifact. No verdict
below depends on which number a reader starts from; the discrepancy is recorded because a lane that
quotes the title would report a **2-row gain that does not exist**.

---

## 3. The noise band, measured — this is why the comparison is two samples per arm

The extractor is an LLM call. The same code does not produce the same numbers twice, and a
single-sample before→after cannot distinguish a result from variance. So each arm was run twice and
the flips inside one arm are the yardstick:

- **BEFORE arm: 4 of 42 rows flip their verdict between two runs of identical code** — ref 8
  (`over_merge_count`, PASS ↔ UNMEASURED), ref 14 core (`mitigation_lands`, 0 ↔ 1.0), and ref 17
  **in opposite directions on the two profiles** (`ep_order_correct`).
- **AFTER arm: 3 of 42 rows flip** — ref 14 on both profiles (`mitigation_lands`, 1.0 → 0 in run 2)
  and ref 17 product-strategy (0 → 1.0).

So **±3 rows of tally movement is inside the instrument's own variance**, and only rows whose AFTER
samples are disjoint from the BEFORE samples are treated as moved. Two rows pass that test:
**ref 3** and **ref 4** (`relation_recall` on `T-cross-sentence` / `T-cross-paragraph`,
product-strategy) — and **ref 19** moves in value (precision 0.200 / 0.136 → 0.269 / 0.273,
recorded / fresh BEFORE) while its verdict
stays FAIL. Everything else that looks like movement (refs 8, 14, 17) flips in the *other* arm too,
in the opposite direction, or both; none of them is evidence about stages 1–4.

**The AFTER arm is also much more reproducible than the BEFORE arm on the metrics that matter**:
`hasPart` found = 5 in both after runs (aggregate precision 1.000, recall 0.3125 in both);
deterministic predicate-selection agreement 0.3125 in both; the BEFORE arm gave 3 and 1 found,
**0.1875 / 0.0625** agreement (recorded / fresh). That is a property worth naming: the deterministic band replaced a
model-dependent choice with a declared one, so the *same text* now yields the *same edge*.

---

## 4. Per tier, before → after

Counts are over that tier's pre-registered rows (`P` PASS · `F` FAIL · `U` UNMEASURED). The row-level
detail is in [`TABLES.md`](TABLES.md).

| tier | BEFORE (recorded) | BEFORE (fresh) | AFTER run 1 | AFTER run 2 |
|---|---|---|---|---|
| **T-easy** | 2P 2F | 2P 2F | 2P 2F | 2P 2F |
| **T-cross-sentence** | 0P 2F | 0P 2F | **1P 1F** | **1P 1F** |
| **T-cross-paragraph** | 0P 2F | 0P 2F | **1P 1F** | **1P 1F** |
| **T-cross-document** | 1P 3F | 1P 3F | 1P 3F | 1P 3F |
| **T-alias** | 0P 2F | 0P 2F | 0P 2F | 0P 2F |
| **T-same-name-different-parent** | 1P 1U | 0P 2U | 1P 1U | 1P 1U |
| **T-portfolio-reuse** | 0P 2F | 0P 2F | 0P 2F | 0P 2F |
| **T-nand** | 6P 2U | 6P 2U | 6P 2U | 6P 2U |
| **T-mitigation** | 1P 1F | 2P | 2P | 0P 2F |
| **T-noop** | 0P 2F | 0P 2F | 0P 2F | 0P 2F |
| **T-enrich** | 0P 2F | 0P 2F | 0P 2F | 0P 2F |
| **T-evidence-ordering** | 1P 1F | 1P 1F | 1P 1F | 2P |
| **T-minutiae** | 2U | 2U | 2U | 2U |
| **(all tiers)** | 2P 1F 3U | 2P 1F 3U | 2P 1F 3U | 2P 1F 3U |

**Which tiers moved:** `T-cross-sentence` and `T-cross-paragraph`, on the business pack only. Both
fixed *the same* defect (orientation), and both now beat their bars (0.6 and 0.4) at **1.000**.

**Which did not, and the mechanism, from the artifacts:**

| tier | number | mechanism, named from the run |
|---|---|---|
| `T-alias` | 0.000, coverage 0.500, both profiles, all four samples | The nodes **do** fold (one entity), but only one of the two surface forms resolves — `alias_surface_form_coverage` 0.5 means `Acme Corp` is **unaddressable** after the fold. A merge a later document cannot address is not a merge the design can use. Stage 1's binding rungs reach it only through D3's choice band (a legal-form match is `evidence 0.90`, deliberately *not* bound), and the capture path's escalation rung has no caller. |
| `T-noop` | 0.000, both profiles, all samples | Second ingestion of the same document multiplies the claim layer in **all eight** runs — `Point` 4→6, 4→8 recorded; 7→11, 4→9 fresh BEFORE; 5→12, 4→8 (`after-run1` core / product-strategy), 4→7, 5→9 after — and lands as a *supersession* in 3 of the 6 runs that record the counter (the recorded bundle does not carry it). The **widest** is `after-run1` / core, `supersessions: 2`, Points **5 → 12**. ⚠️ **One run contradicts "the NOOP arm never fired"**: `after-run2` / core records `noops: 1`, `supersessions: 0`, `admission_demoted: 1` — the NOOP arm **did** fire, and that receipt's admission test abstained (every mention demoted, so it carries a demotion count but no `evidence` row, §5.3) — and the claim layer still grows 4 → 7. ⚠️ **The decision path is only partly legible.** `identity_outcome` appears on **exactly one** record in the whole bundle — `after-run2` / core `T-noop`, `result.points[1].identity_outcome = {outcome: attach_source, prior_id: pt_a3b7…, band: attach, overlap: 0.0, reason: "same fact, new source", source_state: absent, evidence: "D1 consolidation verdict"}`, quoted whole — note `reason` lives on `identity_outcome`, not on the receipt — and at no decision level anywhere else (§5.3). On the other runs the reading rests on `supersessions ≥ 1` in three of the six; two (`before` / product-strategy, `after-run2` / product-strategy) grow with *neither* a supersession nor a NOOP, and their decision path is unrecorded. What **is not** supported is that D1 voted **UPDATE** per run: no artifact carries an `UPDATE` outcome. The node multiplication `#14691` measured survives in every run. |
| `T-enrich` | 0.000, both profiles, all samples | Second source on an existing fact: `sources_attached: 0` in **both after runs** — the key is absent from **every** BEFORE receipt (0 of 34), so the before arm is UNMEASURED for it, never zero — while the claim layer grows in all eight runs, `Point` 5→12, 5→12 recorded; 4→12, 4→12 fresh BEFORE; 5→16, 4→10, 3→9, 4→15 after. The attach-source arm attaches nothing on the tier built to test it. |
| `T-portfolio-reuse` | 0/1 on both profiles, all samples | `connection_dispatch.stats.bands.impl.band_reuse = 0` in **both after runs** (the whole `connection_dispatch` object is absent from the BEFORE receipts, so before is UNMEASURED for it) — the reuse arm **never fired**, on the sentence it was written for (*"Both Alpha and Beta use the same audit-log module … consumed by both"*). The module is typed `module`, which `product-strategy` **does not declare**, so admission demotes it and then restores it only because an item references it (`"RESTORED as nodes … the audit-log module"`), and the tier's declared-kind scan never sees it — `audit-log` resolves **false**. One module, two edges is still unexpressible. |
| `T-cross-document` | `relation_recall` 0.000, all samples | The product id **is** reused (`reuse_ok` 1.000) and the feature is still re-created with no edge to it. This is `#14912`'s own stated residual ("stays stage 1's store binding, not stage 3's candidate generation") — measured here as unchanged. |
| `T-minutiae` | UNMEASURED (0 entities), all samples | The tier creates **zero** entity nodes on **both** profiles, so `minutiae_as_node_rate` is 0/0. Stage 4's admission test cannot be credited or blamed: a rate over an empty population is not a pass, and the pre-registered verdict is right to say so. |
| `T-easy` (core), `T-cross-*` (core), `T-portfolio-reuse` (core) | 0.000 | The core profile still mints almost no entities — `entity_recall` 0.000 on `T-easy`/`T-cross-sentence`/`T-cross-paragraph`, 0.500 on `T-cross-document`. Nothing in stages 1–4 gives a pack-less install anywhere to put a `product`/`feature`. Six failing rows have this one cause. |
| `T-evidence-ordering` | flips, both arms | Not measurable at N=2: 1P 1F, 0P 2F and 2P all appear across the four samples, in both arms. Reporting a direction here would be reporting noise. |
| `T-mitigation` | 1P 1F → 2P → 0P 2F | Same instability, mirrored. The *recorded* run and the fresh BEFORE run disagree; the two AFTER runs disagree with each other. No conclusion is available from this instrument at this N. |

---

## 5. The three headline numbers

### 5.1 `T-nand` recall vs the cosine baseline — **1.000 vs 0.000, unchanged by stages 1–4**

| sample | NAND recall | cosine similarity of the declared pair | τ = 0.80 | recall − cosine |
|---|---|---|---|---|
| BEFORE (recorded) | 1.000 | 0.3953 | misses | +1.000 **PASS** |
| BEFORE (fresh) | 1.000 | 0.4518 | misses | +1.000 **PASS** |
| AFTER run 1 | 1.000 | 0.4518 / 0.4677 *(core / product-strategy)* | misses | +1.000 **PASS** |
| AFTER run 2 | 1.000 | 0.4518 | misses | +1.000 **PASS** |

The design's claim — an NLI path beats similarity on contradiction — **holds on this tier and did
before stages 1–4**. The mechanism that catches it is the model's own stated contradiction (the
operator is in the receipt on every sample), not stage 3's triage: the tier's `nand_recall` is 1.000 in
the BEFORE arm, where stage 3 does not exist. What stage 3 adds is **not** recall here (there is
nothing left to recall) but **false positives** — see §6.

**Caveats, stated because the row is a PASS:** the tier declares **one** pair per profile, and the
`nand_false_positives ≤ 1` row (ref 13, both profiles) is **UNMEASURED in every sample** — no
negative in the corpus resolved *and* stayed undisputed, so the false-positive bar has never been
tested. §6 is what that blind spot was hiding.

### 5.2 `T-same-name-different-parent` — **two `login`s stay two, and now both resolve**

| sample | `ids_a` | `ids_b` | both resolved | over-merges |
|---|---|---|---|---|
| BEFORE (recorded) | `1a22e45ca96-…` | `1a22e45caa6-…` | **true** | 0 |
| BEFORE (fresh) | — | — | **false** (guard unexercised → UNMEASURED) | 0 |
| AFTER run 1 | `1a231cb4b48-…` | `1a231cb4b57-…` | **true** | **0** |
| AFTER run 2 | `1a231d399a6-…` | `1a231d399e5-…` | **true** | **0** |

**Zero over-merges, with both sides resolved, in both after samples** — the headline gate of the
issue holds on the business pack. It also held in the recorded baseline; what the fresh BEFORE run
shows is that it can go **UNMEASURED** (one side unresolved) in the same code, so "the guard held" is
a claim that has to be read off `both_resolved`, never off `over_merge_count == 0` alone. The core
profile is still UNMEASURED here, because that tier mints no `login` entities at all.

### 5.3 Per-decision JEV reliability — **UNMEASURED, and now provably unreachable**

The three pre-registered rows (refs 20–22, bar ≥ 0.90) are **UNMEASURED on every sample**, for the
same reason as before: `TYPESAFE_API_KEY` / `JEV_API_KEY` / `~/.pi/agent/jev-config.json` /
`<repo>/.env` all resolve nothing on this box, and the run records the probe
(`run-index.json::jev_probe.api_key_resolves = false`) rather than guessing. The lane did not
substitute another model.

Two further findings make "where must the cascade escalate?" answerable in a way it was not last time:

1. **The cascade never reached the cheap rung.** In every after receipt that carries a `bands`
   object (32 of 34 in each after run, 64 of the 68; `T-minutiae` records no `connection_dispatch`
   decisions at all, so there is no
   band to read and it is not a zero),
   `connection_dispatch.stats.bands.*` is `choice: 0, escalated: 0`, with `held` non-zero in **55 of
   those 64** (e.g. `impl.held: 5` on `T-portfolio-reuse`, `nand.held: 1–10`) — the remaining 9 held
   nothing to hold (all five bands `held: 0`). Ambiguous decisions were **held**, not
   decided: the JEV rung is armed only by `TORTOISE_S3_DISPATCH_JEV=1` (off by default) and the
   `escalate` rung has **no caller** in the capture path (`#14912`'s own residual 0). So a
   credential would not have measured anything — the per-decision question is not "is JEV good
   enough here", it is "there is no path from this decision to JEV at all".
2. **Stage 1 has aggregate counters, but no per-decision record.** The eval's write receipt carries
   `admission` and `connection_dispatch` (stages 3–4) — `connection_dispatch` **with per-decision
   rows** (`connection_dispatch.decisions` is non-empty in 51 of the 68 after receipts) and
   `admission` with **counts** (`stats`) plus an anomaly row per demoted mention **when the test
   applies** (`admission.evidence`, non-empty in 8 of the 68 — 5 of 34 in run 1, 3 of 34 in run 2,
   11 rows against **52** demoted mentions; `tortoise/admission.py:365` builds the list from
   `demoted`, but the abstain branch at `:351` (its `return` at `:363`) emits `evidence: []` *after*
   `stats.demoted` was
   counted at `:349`, so the 14 receipts whose whole batch demoted — `applied: false`, "not one
   entity in this batch types into a declared kind" — carry a demotion count and no row, and an
   *admitted* mention emits none) — and stage 1's five `stats.batch_norm_*` counters (34 of 34 in each after run),
   but **no per-decision breakdown of stage 1** — and `identity_outcome` sits on one nested point
   record in the whole bundle (§4) rather than at the decision level. So even the *deterministic proxy*
   below cannot be broken down per entity-match decision; the gap is stage 1's, and it is in the
   receipt surface, not in the scorer.

**Deterministic decision agreement** (what the product decided vs adjudicated ground truth, on the
same denominators) is reported on the same rows and is **never labelled JEV**:

| decision type | BEFORE (recorded) | BEFORE (fresh) | AFTER run 1 | AFTER run 2 |
|---|---|---|---|---|
| entity match | 0.333 (n=3) | 0.000 (n=2) | 0.333 (n=3) | 0.333 (n=3) |
| predicate selection | 0.188 (n=16) | 0.0625 (n=16) | **0.3125 (n=16)** | **0.3125 (n=16)** |
| NLI triage | 0.571 (n=7) | 0.750 (n=8) | 0.750 (n=8) | 0.750 (n=8) |

**Where the cheap model is good enough, therefore, is still unanswerable — and that is the finding.**
The one number that moves on a full n=16 denominator is predicate selection, **0.1875 / 0.0625 →
0.3125** in both after runs — a **1.7×–5×** lift, *not* a stable one: the spread is **inside** the
BEFORE arm (§3), so which factor is quoted depends on which BEFORE sample is privileged. Either way
it remains **0.59 below the bar** (0.90): the declared-relation band gets the arrow right and still
picks the wrong — or never writes — no edge three times in four. On entity match the
denominator is 2–3 rows, which cannot support a reliability claim in either direction.

---

## 6. The finding the pre-registered thresholds could not catch: NAND goes over-firing

⛔ **The counter this section reads does not exist at the BEFORE head, so the before arm is
UNMEASURED for it — not zero.** `stats.nand_contradictions` is introduced by `#14912` itself
(`git grep nand_contradictions origin/main -- tortoise/` → no match; at `c0a8cd02ada` →
`tortoise/extractor_v2.py`), so a run of `origin/main` cannot carry the key at all. Measured: **0 of
26** BEFORE tier artifacts contain it; **26 of 26** contain it in each after run. An absent key
rendered as a measured `0` is exactly the class this report polices elsewhere, so it is not used here.

| arm | tier/profile rows with ≥1 contradiction | total |
|---|---|---|
| BEFORE (fresh) | **UNMEASURED** — the field does not exist at that head | **UNMEASURED** |
| AFTER run 1 | 18 of 26 | **50** |
| AFTER run 2 | 15 of 26 | **44** |

**The symmetric evidence that IS present in both arms says the same thing without the missing-key
hazard.** `stats.operators`, summed over every tier, is a key both heads emit: **68 (BEFORE fresh) →
142 (run 1) / 143 (run 2)** — and `T-nand` alone **1 → 13 / 11** on core (**5 → 17 / 16** across both
profiles). The write path thus mints roughly **twice** the operators after stages 1–4, and the
contradictions are the largest single component of that growth: **39 of the 50** (run 1) and **34 of
the 44** (run 2) sit on tiers that declare **no** NAND pair at all — 11 and 10 respectively land on
the two tiers that do.

The corpus declares **two** NAND pairs (`T-nand`, one; `T-evidence-ordering`, one), each exercised on
both profiles — **four per run**. Examples from the artifacts:

- `T-easy` (business pack, run 2) writes **three** contradiction operators out of six, between
  statements that agree — *"Tortoise ships memory re-injection…"*, *"Memory re-injection is why
  renewal conversations start with the graph…"*, *"the graph, not search, is the entry point…"*.
  The dispatch record's own `evidence` field says what happened: *"competing answers to one question
  (['asked','decision','later','past','question',…] vs ['customer's','decision','entry',…])"* — a
  **token-set-difference rule**, at cosine 0.09–0.19, flagged as `band: scope`.
- `T-portfolio-reuse`: *"a fix to the shared audit-log module ships to both"* vs *"…single point of
  blast radius…"* → `contradiction`. Two consistent statements.

This is the mechanism the design says must **never** be a similarity threshold, behaving as a lexical
one. It is out of reach of the pre-registered instrument **by construction** — ref 13's
false-positive bar is UNMEASURED because no negative resolved (§5.1) — so a run whose tally improved
would have reported "NAND holds" while the write path minted up to 50 contradicting operators on
non-contradicting text. Per the issue's own falsifier logic, that is the same class as admitting nodes
on `T-minutiae`: it is not a cosmetic miss, because a NAND operator moves EP.

**No threshold was changed to say this, and none could have been:** it is reported from the
artifacts as a finding, outside the 42 rows, precisely because the 42 rows do not test it.

---

## 7. The thresholds that remain failing, each with a named mechanism

| ref | row | value | mechanism from this run |
|---|---|---|---|
| 1, 2 | `T-easy` core relation/entity recall | 0.000 | The core profile has no kind for `product`/`feature`; the extractor recognises both endpoints and the write finds nowhere to put them. `#14913`'s finding 3.1, unchanged. |
| 3, 4 | `T-cross-*` **core** | 0.000 | Same cause (zero entities), not the orientation defect the business pack had. |
| 5, 6 | `T-cross-document` core / relation | 0.000 | Core mints nothing; the product id is not reused across documents without a pack. |
| 7 | `T-alias` | 0.000 | Fold without a recorded surface form (§4). |
| 8 | `T-same-name-different-parent` core | UNMEASURED | Zero `login` entities to tell apart. |
| 9 | `T-portfolio-reuse` | 0.000 | The module's kind is undeclared → demoted/restored, never scanned; `band_reuse` 0 (§4). |
| 13 | `nand_false_positives` | UNMEASURED | No resolved, undisputed negative in the corpus — **and §6 is what that hides.** |
| 15 | `T-noop` | 0.000 | A restatement multiplies the claim layer in all eight runs, and `supersessions ≥ 1` in 3 of the 6 that record it; the identity ladder refines a verdict, so it cannot overrule one. |
| 16 | `T-enrich` | 0.000 | `sources_attached: 0` in both after runs (the key is absent before); the source axis reads UNKNOWN and UNKNOWN never licenses an attach. |
| 18 | `T-minutiae` | UNMEASURED | Zero entity nodes → 0/0. Stage 4 is neither credited nor blamed. |
| 19 | relation precision | 0.269 / 0.273 (bar 0.60) | Improved, still failing. The unplanted population is now **16–19 of 22–26 edges**; `related` (the `#14691` T6 collapse) is still written 5–6 times per run and `IMPL` 7–10 times. |
| 20–22 | JEV reliability | UNMEASURED | No credential **and** no reachable rung (§5.3). |
| 14, 17 | mitigation / EP ordering | flips in both arms | Not measurable at N=2 (§3). |

---

## 8. Did stages 1–4 do what the design says?

**Partly — one mechanism out of four, and it is the one that was hardest to fix by prompt.** The
type-dispatched connection (stage 3) earns its place: a declared relation now lands with the
**declared** orientation, deterministically, and it does so reproducibly (both after samples, same
`hasPart` precision 1.000 and recall 0.3125, `relation_reversed` 0). Stage 1's normalisation does not
move the alias tier, stage 2's identity outcome does not move NOOP or ENRICH, and stage 4's admission
test cannot be evaluated on its own tier because that tier creates no nodes at all. The two rows the
design most needs to be true for the product model — *a shared module binds twice* and *a restatement
does not multiply the claim layer* — are still 0.000, with the mechanisms named above, and neither is
a threshold problem: they are missing wiring (`band_reuse` never fires in either after run — before is
unmeasured for it; the escalate rung has no caller; the source axis reads UNKNOWN).

**And the one regression is where the design is most confident.** The contradiction path — the thing
`#14913` called the mechanism's strongest result — now writes 44–50 NAND operators across a corpus
that declares two NAND pairs (four pair-exercises per run), using a token-overlap rule at cosine 0.09–0.19, while minting
twice the operators overall (68 → 142/143). That is worse than not measuring it: the pre-registered
false-positive row is UNMEASURED, so the tally moved up while the write path got less trustworthy in
the dimension the product sells. ⚠️ The attribution is **one-sided**: the BEFORE arm never carried a
`nand_contradictions` counter, so this is an after-arm measurement and a symmetric operator count,
not a before→after delta on that counter.

**For `#14912` specifically:** the arrow fix is real and should not be lost. The NAND over-firing
should block the merge until it is either fixed or gated off — it is a write-path behaviour change
with an EP consequence, and it currently arrives with no failing pre-registered row to announce it.
The alias/NOOP/ENRICH/reuse claims in the PR's own acceptance table are **not** reproduced by this
instrument, and the PR's evidence bundle (`docs/evidence/14910-type-dispatch/`) should be read as
measuring something narrower than the eval's tiers.

---

## 9. Cost, and what this lane could not do

| run | prompt | completion | tokens | calls | `cost_usd` |
|---|---|---|---|---|---|
| BEFORE (fresh) | 767,745 | 46,308 | 814,053 | 111 | 0.040013 |
| AFTER run 1 | 771,662 | 48,982 | 820,644 | 110 | 0.041303 |
| AFTER run 2 | 767,618 | 47,168 | 814,786 | 110 | 0.039471 |
| **total** | | | **2,449,483** | **331** | **0.1208** |

Against the pre-registered ceiling of $2.00 / 2,000,000 tokens **for one two-pack run**; this lane ran
three, so it spent 1.22× the token ceiling and 6% of the dollar ceiling. `#14913`'s single run was
814,834 tokens / $0.0411 — the per-run cost is stable (814k–821k) across arms.

**Not done, and why (no workaround was substituted):**

- **Per-decision JEV reliability** — no credential resolves on this box, and the seam has no reachable
  primitive for the three decision types from the capture path (§5.3). The lane did not simulate a key.
- **The dense cosine baseline** — `torch`/`sentence-transformers` are not installed, so the NAND
  baseline is token-cosine (the *harder* baseline to beat), exactly as in `#14913`. Installing
  `--extra embeddings` would have changed the instrument between arms, so both arms ran without it.
- **The two mandate files the dispatch orders a lane to read** —
  `~/.pi/agent/state/LANE-BRIEF-PREAMBLE.md` and `~/.pi/agent/state/TORTOISE-GRAPH-BRIEF.md` — **do not
  exist on this box and are provisioned by nothing** (agent-infra#3377 / #1193). Those readings were
  not performed and are not claimed.
- **The `#14691` T2 real-corpus cross-check** — out of scope for this lane; the synthetic tiers answer
  the mechanism question the brief asked.

---

## 10. Reproduce

```bash
# the instrument, unmodified, at the head measured
git diff origin/main -- docs/evidence/14911-layered-eval/     # empty

# one run against a private lane container (never live-v5)
eval "$(uv run python tools/test_lane.py uri)"
cd docs/evidence/14911-layered-eval
DEEPSEEK_API_KEY=… ./run.sh run_tiers.py --probe-jev
DEEPSEEK_API_KEY=… ./run.sh run_tiers.py
TORTOISE_DB_URI="docker://:@127.0.0.1:PORT/x" ./run.sh score_tiers.py

# the comparison this report is built from — artifacts only, no graph, no model call
cd ../14911-rerun-stages14
python compare_runs.py            # or: python compare_runs.py --out TABLES.md
```

The bundle's own suite pins the instrument's claims and was run in this lane's worktree:
`TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_14911_layered_eval.py -q` → **45 passed**.
