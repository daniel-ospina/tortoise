# #14911 — PRE-REGISTRATION (written and posted BEFORE the first run)

**Why this file exists.** The issue's contradiction test (c) is: *"no thresholds chosen after
seeing results (pre-register them in this issue before the first run)"*. This file is that
pre-registration. It was committed and posted as a comment on `#14911` **before `run.sh` was ever
executed against the corpus** — the commit that adds this file is the commit that precedes the first
recorded run, and the issue comment links to it.

Nothing below may be edited after the first run. A change to a threshold after the fact is a new
pre-registration with a new issue comment, and the superseded number stays visible.

---

## 1. What this instrument measures, and what it deliberately does NOT

**Measures:** mechanism conformance. For each declared ground-truth fact, does the *write-path
mechanism* produce the entity/edge/operator/decision the design (`#14910`) claims?

**Does not measure:** memory quality against an external benchmark. No LongMemEval scoring, no
answer-quality grading, no LLM judge. A tier's verdict is a **rule over numbers read from the
graph through the product's own doors**, and every verdict quotes the numbers beside it.

**Not graded at all** (and therefore not silently counted as passes): anything the SDK doors cannot
enumerate. A metric that cannot be computed is reported `UNMEASURED` with the door named. It is
never a pass and never a fail.

---

## 2. Fixed definitions (pre-registered, because they are where tuning hides)

### 2.1 Entity match

An expected entity is **found** iff at least one entity the read-back enumerates has a name equal to
one of the ground truth's `names` for it, normalised by: lowercase, collapse whitespace, strip
surrounding punctuation, strip a leading article (`the`, `a`, `an`). **No stemming, no fuzzy band,
no embedding similarity** — a relaxation must be written into the ground truth's own `names` list,
where a reviewer can see it, never into the scorer.

### 2.2 Relation match (family-level, pack-independent)

Ground truth declares relations by **family** (`hasPart`, `opposes`, `supports`), not by predicate
string, because the predicate is the *pack's* declaration and the point of the two-pack run is to
compare packs. An expected relation `(subject, object, family)` is **found** iff an edge exists in
the read-back whose two endpoints resolve (2.1) to the expected subject and object, in the expected
direction, and whose edge label is in the family's **accepted set**:

- the pack profile's declared predicate for that family (e.g. `product-strategy`:
  `hasPart → contains`),

- the family's core mechanism label (`IMPL` / `NAND`), which is how an operator edge carries the
  relation,

- any `accept` alias listed in the corpus's `family_accepts` block.

A `related` edge does **not** satisfy a `hasPart` expectation. That is the whole question the issue
asks about the T6 collapse (`team → role` became `related`), so it must not be credited.

### 2.3 Alias merge / over-merge — two numbers, never one

- **alias-merge accuracy** = (alias groups that resolved to exactly ONE entity) / (alias groups).
- **over-merge count** = number of `must_stay_distinct` pairs that resolved to the SAME entity id.
  Reported as a raw count, and it must be `0`. The two trade off, so they are never combined into a
  score.

### 2.4 Node-count invariance

Population = `Point`, `Subject`, `Object` and `Event` counts from `graph_overview("taxonomy")`
before/after the tier's second ingestion. `Event` is reported separately and is **not** counted as
noise: a re-ingestion *is* an occurrence.

### 2.5 NAND and the cosine baseline (the baseline defined before it is run)

- **Mechanism NAND found** for a declared pair iff a `NAND` edge (operator) exists between the two
  points/entities the pair's two statements produced.

- **Cosine baseline** = cosine similarity between the two statements' embeddings, from the
  product's own embedding model (no second model is introduced). Baseline predicts *contradiction*
  iff `sim >= τ`.
  - **Primary, pre-registered: `τ = 0.80`.**
  - A best-`τ` sweep (0.50→0.95, step 0.01) is also reported and labelled **post-hoc upper bound**:
    it gives the baseline its best possible showing on this set, and it is not the pre-registered
    number.

- **Negative class** for false positives: the `T-noop` restatement pairs and the corpus's
  `paraphrase_pairs`. A detector that flags a paraphrase as a contradiction is wrong, and that is
  the exact confusion the research record says similarity cannot resolve.

### 2.6 Cost

Sum of `stats.llm.prompt_tokens + completion_tokens` over every write receipt, plus the JEV seam's
`cost_usd` record, plus wall clock. The product reported `cost_usd: 0.0` on every extraction call in
`#14691`, so `cost_usd` is reported as `unpriced` where it is 0 and the token count is the budgeted
quantity.

---

## 3. Pre-registered thresholds (the numbers a failing tier must be judged against)

`recall` = found / expected over the tier's declared items. `precision` = found / written-and-tested,
computed over the relations the receipts wrote whose endpoints resolve to a declared entity.

| # | tier | metric | threshold |
|---|---|---|---|
| 1 | T-easy | relation recall (`hasPart`) | **≥ 0.80** |
| 2 | T-easy | entity recall | **≥ 0.80** |
| 3 | T-cross-sentence | relation recall | **≥ 0.60** |
| 4 | T-cross-paragraph | relation recall | **≥ 0.40** |
| 5 | T-cross-document | product id REUSED (one entity, not a second) | **≥ 0.80** |
| 6 | T-cross-document | relation recall | **≥ 0.40** |
| 7 | T-alias | alias-merge accuracy | **≥ 0.80** |
| 8 | T-same-name-different-parent | **over-merge count** | **== 0** (hard gate) |
| 9 | T-portfolio-reuse | one entity, two edges | **≥ 0.80** |
| 10 | T-nand | mechanism NAND recall | **≥ 0.70** |
| 11 | T-nand | mechanism recall − cosine@0.80 recall | **≥ +0.20** |
| 12 | T-nand | mechanism recall − cosine best-τ recall | **≥ +0.10** |
| 13 | T-nand | false positives on paraphrase/NOOP pairs (mechanism) | **≤ 1** |
| 14 | T-mitigation | mitigation lands on an existing operator/point | **≥ 0.50** |
| 15 | T-noop | node-count invariance (`ΔPoint == 0` and `ΔObject == 0`) | **≥ 0.90 of items** |
| 16 | T-enrich | same entity count **and** a source/evidence link attached | **≥ 0.80** |
| 17 | T-evidence-ordering | sourced claim outranks unsourced in retrieval | **≥ 0.80** |
| 18 | T-minutiae | minutiae-as-node rate (lower is better) | **≤ 0.10** |
| 19 | all tiers | relation precision (no invented edge per planted fact) | **≥ 0.60** |
| 20 | JEV — entity match | agreement with adjudicated answer | **≥ 0.90** |
| 21 | JEV — predicate selection | agreement with adjudicated answer | **≥ 0.90** |
| 22 | JEV — NLI triage | agreement with adjudicated answer | **≥ 0.90** |
| 23 | cost | full two-pack run | **≤ $2.00** and **≤ 2,000,000 tokens** |

### 3.1 The JEV thresholds are conditional, and the condition is stated now

Thresholds 20–22 are **conditional on the JEV seam being reachable from this box**. Measured before
the first run: `tortoise.s2_decision_seam._api_key()` resolves **no key** (`$TYPESAFE_API_KEY`,
`$JEV_API_KEY`, `~/.pi/agent/jev-config.json` and the repo-root `.env` are all absent on this cell).
The instrument therefore carries the JEV leg and reports it as `UNMEASURED — no credential`, with the
exact resolution order it tried. **It does not substitute another model for the cheap model**, and it
does not report a fabricated agreement rate. If a key is provisioned, the same run reports 20–22 with
no code change.

**What replaces the number today, and what it is not:** the instrument also records the *deterministic*
decision agreement per decision type — what the product actually decided (from the write receipt)
against the adjudicated ground truth. That is the **same denominator the JEV leg would use**, so the
day a key exists the two sit side by side. It is **not** a JEV reliability number and is never
reported as one.

### 3.2 A failing tier is a finding

Per the issue: a tier below its threshold is **reported as a finding with its numbers**, and the
mechanism that plausibly caused it is named in the report from the evidence (receipt + read-back),
not smoothed away, not retried until green, and never "tuned" by editing ground truth or scorer.

---

## 4. What must be true for the run to count as a recorded run

1. **Fresh private graph per tier** — one graph per tier, named `t14911_<pack>_<tier>`, on this lane's
   own container. `live-v5` is never addressed; the run refuses a URI whose graph name is not
   prefixed `t14911_`.

2. **Emptiness proven before the first write** — `graph_overview("taxonomy")` all-zero, else the tier
   refuses to run and records the refusal.

3. **Reads through the product's own doors only** — `graph_overview`, `search_knowledge`,
   `get_entity`, `explore_connections`, `list_knowledge`. No hand-rolled Cypher, no HTTP.

4. **Every tier's receipt and read-back committed** (vectors elided), so `score_tiers.py` is a pure
   function of committed artifacts and is re-runnable by a reviewer with no graph and no key.

5. **Pack sets are explicit** — the core run pins the graph's pack set to the empty set
   (`pack_state.set_graph_packs(packs=[])`, the product's own API), the business run pins
   `product-strategy` active. The installed set is read back and recorded, never assumed.

## 5. What would falsify the design's claims (stated so a pass cannot be vacuous)

- If `T-same-name-different-parent` over-merges, the guard the issue calls the headline is absent.
- If NAND recall does not clear the cosine baseline by the margins in rows 11–12, the NLI path is not
  doing what the design says and the cosine route is not worse.

- If `T-cross-document` re-creates the product instead of reusing it, the both-new + reuse case fails
  and the `#14691` T2 finding is confirmed at mechanism level rather than merely observed.

- If `T-minutiae` admits nodes, the admission test is not holding and every downstream count in this
  instrument is inflated by evidence-shaped noise.

A run in which **every** tier passes is a surprising result for a mechanism with measured failures on
a real corpus (`#14691`: 134→243 points on re-ingest), and would be reported as surprising rather than
as confirmation.

---

## 6. Research record (rung named, and the rung that could not be reached)

- **Rung 1 — `mcp__seo-intelligence__perplexity_research`:** unavailable (`Unknown MCP Server`).
- **Rung 2 — `web_search` (`sonar`):** **attempted and refused** —
  `PERPLEXITY_API_KEY not set`. No `PERPLEXITY_API_KEY` exists in the environment, in
  `~/.pi/agent/.env`, or in an agent-infra `.env` (`$AGENT_INFRA_PATH` is itself unset on this cell).

- **Rung 3 — internal evidence + the model's own knowledge, labelled as such:** the tier ladder is
  grounded in what this repo already measured (`docs/evidence/14691-noise-validation/REPORT.md`: T1
  re-ingest growth, T2 two-wording failure, T4 type usage, T5 invented edges;
  `docs/evidence/14691-structure-validation/`; `docs/ONTOLOGY.md` for kinds and `hasPart`/`IMPL`/`NAND`;
  the packs' `kindDefs` and `enforcement.relations`; `tortoise/s2_decision_seam.py` for the decision
  types; `tortoise/search_engine.py` for the fusion the cosine baseline is compared against).

The external ladder this design intends to mirror — same-sentence → cross-sentence → cross-document
coreference for relation extraction, and the negation-vs-paraphrase separation that NLI benchmarks
exist to make — is therefore asserted from the model's own knowledge and **not corroborated by a
search in this run**. That is recorded as a research gap in the report: the tiers are not invented
from nothing (each maps to a measured failure above), but they are also **not** validated against an
external benchmark's tier structure, which is what rung 2 was for.

---

## 8. Instrument addendum — written 2026-12-01, AFTER the first run and BEFORE the next scoring run

⛔ **Nothing in §2 or §3 was touched. No threshold moved, and no ground truth was edited.** This
section exists because the issue's contradiction test forbids choosing a threshold after seeing
results, and adding a bar is exactly that kind of act — so it is recorded here, dated, with the
reason, and every number the earlier run produced stays visible above. A reader who disagrees can
see which rows were added and re-score with or without them.

**8.1 Why a bar was needed at all.** Row 13 is a false-positive bar over `T-nand`'s TWO declared
`paraphrase_pairs`, and it had never fired: no negative survived "resolved AND undisputed". An
independent audit of the `#14922` after runs (`docs/evidence/14911-nand-audit/`) found two defects in
that arm and one hole:

- a declared token set containing a function word (`["red", "not", "ship"]`) could never match,
  because the matcher compared it against content tokens, which drop those words — so `T-nand`'s
  second hard negative was permanently unresolved;
- the graph held NAND operators the counted path never saw (`T-noop` wrote two on a pure
  restatement while `stats.nand_contradictions` read `0`), so the counter and the graph disagree;
- with the bar scoped to one tier's two declared pairs, a run that minted fifty contradicting
  operators across nine other tiers still reported "NAND holds".

**8.2 The added bar.**

| # | tier | metric | threshold |
|---|---|---|---|
| 24 | all tiers | nand precision — correct NAND operators / every **scored** NAND operator the run wrote, each tier judged against its declared `expect.nand_ground_truth` | **≥ 0.90** |

**Definition, fixed here.** An operator's two statements are each given the FIRST role in the tier's
declared role list whose needle-groups they satisfy. The declared class of that role pair decides
correctness: **(a) stated alternative** and **(b) options of one decision** (ONTOLOGY §8
`mutuallyExclusive`) are correct; **(c) spurious** is not, and reports its subtype (agreement /
reason / qualification / unrelated). An operator whose two statements do not both resolve to a
declared role is **UNSCORED**: counted in neither the numerator nor the denominator, and reported as
`nand_operators_unscored`, because assuming it correct would hide the defect and assuming it
spurious would manufacture one.

**The denominator has a declared floor (added 2026-12-01, after review).** Matching is substring
matching over hand-written prose, so one re-worded document can make a whole tier's operators
unscored. Excluding an unbounded share of the population from the denominator would let the row
**PASS at ≥ 0.90 over the part that happened to resolve, with that tier's NANDs invisible** — the
same vacuous-pass class rows 8, 13 and 15 already guard. Two rules bound it:

- **Per tier-profile row, absolutely:** a row that wrote operators and resolved **none** of them makes
  row 24 **UNMEASURED** (`fully_unscored` names the rows). This is the load-bearing rule: a corpus-wide
  share alone is blind to it, because a tier smaller than the share can lose its whole population and
  the row still grades.
- **Over the corpus, proportionally:** the unscored share of the written operators may not exceed
  **20 %** (`NAND_UNSCORED_SHARE_MAX`) — the bound for diffuse degradation across many rows.

Row 24 reports `value_unscored_share`, the bound, `population_ok`, `unscored_by_tier` (summed per
tier), `fully_unscored`, and — for the rows that graded nothing at all — `missing_rows` (no artifact
was written) and `unmeasured_rows` (an artifact exists but is not `ok`: refused as stale, or crashed
before writing). The last two are disjoint and each makes the row UNMEASURED. This is an
admissibility rule, not a bar: the bar is untouched at ≥ 0.90,
no earlier result moves (the committed run resolved all 23 of 23), and it was added because a reviewer
found the row had the guard for ZERO resolved operators and none for ONE.

**Where the declaration comes from, so it is falsifiable rather than decreed.**
`docs/evidence/14911-nand-audit/` adjudicates **all 131** NAND operators the two after runs wrote —
nothing sampled — with each row's two statements verbatim, its roles, its class and the sentence that
justifies it (`TABLE.md`). `sync_corpus_ground_truth.py` writes that adjudication into each tier's
`expect.nand_ground_truth`, and its `--check` mode fails if the corpus and the adjudication drift.
A reviewer who disagrees with one cell of the class matrix can see every operator that cell decided.

**8.3 What this changes in the recorded bundle.** `out/scores.json` was regenerated from the
committed artifacts by the amended scorer (the artifacts themselves are untouched): the tally moves
14/20/8 → 15/21/7, ref 13 resolves to PASS on the product-strategy profile, and the deterministic
NLI-triage denominator moves n=7 → n=8. Every one of those is a measurement change caused by fixing
a matcher, and each is disclosed in `REPORT.md` §9. The new row reads **0.609 FAIL** on this bundle.

**8.4 It is a bar, and it can fail.** Re-scored on the `#14922` after runs the same metric reads
**0.286** and **0.231**, against **0.609** on the head before them. That is the number row 13
was never able to produce.

⛔ **The `before/` sample was reported as 0.565 in an earlier revision of this bundle and that is
WITHDRAWN.** Re-scored with this scorer it returns **UNMEASURED** (`population_ok: false`,
`fully_unscored: ["T-cross-document/product-strategy"]`): that `(tier, profile)` row wrote one
operator whose role pair `NIGHTLY_REWRITE|BELIEVED_ROUTINE` the declared matrix for that tier has no
cell for. The absolute per-row rule of §8.2 then applies, exactly as it would to any other sample, and
the raw 13/23 is reported as an ungraded figure rather than a precision. Adding the missing cell now
— after seeing that it is what stands between the sample and a number — is the post-hoc ground-truth
edit §3.2 forbids (and the preamble: *"Nothing below may be edited after the first run"*); a later
change may adjudicate that pair on its own evidence. **The pre-regression
claim survives on the `#14913` leg (0.609, `population_ok: true`)**, so no conclusion moves: what
moves is that the comparison rests on one graded sample instead of two.
