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
