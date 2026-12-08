# Evaluation design — #14936

**Stage:** Plan (first deliverable, per the owner's method redirect of 2026-12-07).
**Status:** design. No run has been executed. Every number below is either a **measured anchor** (cited) or
**PENDING** — there are no invented values.
**Supersedes:** the eval section of `2026-12-01-issue-14936-epic-scope.md` §7, on four points the owner has
since ruled on (dual track, per-stage attribution, steps 2/3 in scope, and **raw pieces for over-cap
documents** — `#7947` records it as "the no-summariser arm", a name §6 retires).

---

## 0. The one-line summary

**Two tracks, run cheaply and repeatedly.** A **LongMemEval subset** (10–50 questions) tells us we have not
broken general long-term memory. A **business operating-model set** — which is what Tortoise is supposed to
be good at, and which LongMemEval cannot measure — tells us whether the fix works. The experiment that comes
**first** is the one that decides *where the loss is caused*: **raw pieces for over-cap documents** (arm 1) —
map over every piece, so an over-cap source stops showing the mapper **nothing at all**. It is **not the cheapest
arm**: §4.2 prices it at ≈11 / ≈62 / ≈7 S2 calls for S1/S2/S3 and it is the only arm that *increases* per-document token
spend substantially. It is first because the owner's 2026-12-07 ruling (§4.3) makes it **the candidate fix** and
puts **every prompt edit behind it**.

---

## 1. Why two tracks, in the owner's words

> *"runnign 10-50 long mem eval questions helps us elanr more abiut what's workigna nd not. longmeme eval
> doens't help su elanr if we'r eproperly mappign the business oepraiton model, strategy, organsiaiton
> desing,e tc which is what torotise shoudl optimsie for (noting that if longmemeveal is not good then we'll
> have issues too, so dieally we do both while keepign speed fine and cost manageable)"*

| track | question it answers | what it CANNOT tell us |
|---|---|---|
| **A — LongMemEval subset** | Did we regress general long-term recall/QA? Are we still competitive externally? | Anything about the business operating model. It is chat-history QA. |
| **B — business operating model** | Are we actually capturing actors, processes, rules, cause-effect, decisions-with-reasoning? | Whether we broke general memory — it is a small, hand-built set. |

**Neither substitutes for the other.** A green Track A over a broken Track B is precisely the failure this
epic exists to prevent, and a good Track B with a red Track A means we fixed one thing by breaking another.

---

## 2. Track A — LongMemEval subset

**The machinery already ships — in two pieces, and they are not interchangeable.**

```bash
# 1. the MEASUREMENT slice: deterministic, type-stratified, 50 questions (step 3)
#    ⚠️ step 3 is a RUN step GATED on steps 1 and 2. On a fresh protocol state it refuses with
#    "earlier steps not passed (next pending: 1)" — record those gates first:
#      python -m tools.longmem_eval.run_protocol gate 1 --pass
#      python -m tools.longmem_eval.run_protocol gate 2 --pass
python -m tools.longmem_eval.run_protocol run 3
#    ⚠️ it writes to the protocol's RUN DIR, not the cwd:
#      .longmemeval_cache/runs/pilot_stratified_50.json      (DEFAULT_RUN_DIR)

# 2. run an arm against that slice — path is the one step 3 printed above
python -m tools.longmem_eval.run --data .longmemeval_cache/runs/pilot_stratified_50.json

# wiring smoke only — first-N-in-dataset-order, NOT a measurement subset
python -m tools.longmem_eval.run --split s --limit 10
```

⚠️ **`--limit N` is not the measurement subset.** It takes the first N in dataset order, so its composition
is an accident of file order. `run_protocol.py` is the stratified slice (see below), and
`tests/test_run_protocol.py:174-180` pins that the protocol uses it and **not** `--limit 50`.

**Speed — measured anchor, not an estimate.** The run report records a pilot at **4 m 16 s for 10 questions
at 3 workers** (`docs/benchmarks/longmemeval-500q/run-report.md` §6). ⇒ 10 questions ≈ 4 min; 50 ≈ 20 min.
That is fast enough to run per-arm, which is the whole point.

**Cost.** `HARD_STOP_USD = 10.00` is pre-registered for the **500-question** run, so a 10–50 question subset
is a small fraction of that. Read `tools/longmem_eval/costing.py` for the per-run figure; record the actual
per-run spend in the report rather than quoting a projection.

**⚠️ RULE — the subset baseline does not exist yet.** The 500-Q report has `run_status: PENDING` and every
metric `PENDING`; it has never been executed. So "did we regress" has nothing to compare against on the
subset. **Establish the subset baseline at the current head FIRST**, and pin it, before any arm is measured.
An arm compared to an empty baseline is not a comparison.

**Composition: the stratified slice ALREADY SHIPS — do not write one.** ⚠️ Two of this repo's own tools look
like the answer and one of them is not:

- **`tools/longmem_eval/build_cohorts.py` is NOT a stratified sampler.** Verified on `main`: it returns three
  **pinned fixed slices** — `tail` = `instances[150:250]` (100 questions), `head` = the first 50
  `single-session-user` items, `ms_tail` = the multi-session items inside the tail — and its CLI offers only
  `--cohort {tail,head,ms_tail,both}`. No random, sample or shuffle path exists in it.
- ✅ **`tools/longmem_eval/run_protocol.py` IS the stratified sampler, and it is deterministic.** It ships
  `stratified_slice_indices()` (round-robin across question types, no RNG, source order — `:556`),
  `_build_stratified_slice()` which emits `pilot_stratified_50.json` (`:635`), and it **refuses** a slice
  spanning fewer than `STRATIFIED_MIN_TYPES = 2` question types (`:126`, `:535`). Reach it with
  `python -m tools.longmem_eval.run_protocol run 3` (or `plan`).

**⇒ Use `run_protocol.py` for the 10–50 question slice.** `tests/test_run_protocol.py:174-180` pins that the
protocol's third step runs `--data pilot_stratified_50.json` and **explicitly not `--limit 50`** — which is
exactly this design's mistake, already pinned so it cannot recur. `--limit N` (first-N-in-dataset-order) is
acceptable only for a wiring smoke test, never for a measurement.

**Either way, record the exact question ids** in the report's provenance. A subset whose membership is not
pinned cannot be compared across arms, which would make every later number unfalsifiable.

**Also required by the existing protocol:** the belief layer must be armed (`--activate-beliefs`), or every
claim reads the neutral `0.50` of an unmeasured prior (`#2598`, `#8486`). An un-armed run is EP-inert and its
numbers do not mean what they appear to mean. Report the posture (`activated` / `partial` / `inert` /
`unknown`) and describe results as *"for the N of M questions whose claims carry a measured posterior"*.

---

## 3. Track B — the business operating model

**What it must measure.** Six classes, taken from the epic's own problem statement:

1. **actors and roles**, and what each is responsible for
2. **processes** — the steps, their order, their trigger, their outcome
3. **rules and constraints** — what must/must not happen, thresholds, approvals, exceptions
4. **cause and effect** — "when X happens we do Y, because Z"
5. **systems and artefacts** a process touches, by name
6. **decisions and their reasoning**, including the tradeoff

**⛔ The gold set is the bottleneck, and it is thin.** Stated honestly:

| what exists today | size | why it is not enough |
|---|---|---|
| the 150-row ladder | 3 source documents, **65 A-class rows** (A = 17 / 30 / 18) | **effective n = 3.** Items inside a document are not independent draws, so the usable sample is three documents, not 65 items |
| `eval/how-to-use-tortoise/step1/inputs.json` | **10 entries**, **143–440 chars each** | a **layer/kind classification** gold ("a subject vs an event"), not an operating-model gold. The epic reuses it as a **format reference** only |

**⇒ Before Track B can detect anything but gross change, it needs more business documents**, hand-annotated
for the six classes above. That annotation is the largest single cost in this plan and it is unavoidable —
the alternative is to grade against the ladder that was used to design the change, which is circular
(`§5`).

**Sources to annotate, in priority order:** (a) an approved procedure or operations manual with a real
approval chain; (b) a strategy document with explicit decisions and their reasoning; (c) an organisational
description with roles and reporting lines; (d) one deliberately **low-signal** document (boilerplate,
version history, repeated headers) as the over-retention control.

**A length control is mandatory.** The ten frozen inputs are all *under* the 8,000-character transcript cap,
so on those the mapping stage already receives the raw text and the summariser is not the only carrier —
**the defect cannot manifest there**. At least one Track B document must be **over** the cap, because that is
the regime the epic exists for.

---

## 4. Per-stage attribution — the owner's requirement

> *"we need the eval to record the middle steps so we can see where the loss happens so step 2 and 3 are also
> optimised"*

For **every** gold item, record its fate at each stage — one of *kept / dropped / fragmented / merged*:

| stage | what it is | what we record |
|---|---|---|
| **S1 — summarise** | the source becomes a narrative | is the item present in the S1 narrative text? (a substring/semantic containment check against the gold item) |
| **S2 — map** | the narrative becomes individual points | did an emitted point match the gold item? |
| **S4 — merge** | near-duplicates fold together | did the item survive merging as a distinct point? |

**This yields the stage-wise oracle**, which is what makes a loss actionable: *"if S2 were perfect, what would
we recover?"* — the upper bound each stage could contribute. Without it, a null end-to-end result cannot
distinguish *"the summary lost it"* from *"the mapper dropped what the summary kept"*, which is exactly the
situation the scope doc was in.

**⚠️ Every arm has the same three stages — S1, S2, S4.** Under arm 1 the summariser **stays** (§6): the
narrative is still produced and still reaches the mapper as an orientation layer, so an S1-borne loss can still
surface as an S2 drop. Attribution must therefore record **S1 survival on arm 1 too**; recording only S2/S4 would
attribute an S1 loss to the mapping stage — the misattribution §4 exists to prevent, on the one arm where §4.3
says the summary's contribution is still live. The report must state which stages it actually recorded.

**⚠️ A third deleter exists below S2.** `ANTI_ROUTINE_EXCLUSION` (`extractor_v2.py:439`, rendered into **both**
S2 and S4) can remove an item the summary kept, and a granularity change does not touch it. The attribution
record must include it, or "S2 lost it" will be attributed to the mapping prompt when a separate filter did it.

---

### 4.1 What the raw transcript cap actually does — it is a cliff, not a budget

Two mechanisms are easily confused, and they are not related:

| mechanism | what it is | who is affected |
|---|---|---|
| **chunking** (`chunk_transcript`, ~50 units per chunk) | splits the source so **S1** can summarise it in pieces, then stitches the pieces into one narrative | **S1 only** |
| **`_SOURCE_TRANSCRIPT_CAP = 8000`** | a ceiling on the *rendered raw transcript* offered to the **mapping** and **merge** stages. `_render_source_transcript` returns `""` when the text exceeds it — the block is **omitted**, not shortened | **S2 / S4** |

**⇒ The cap is not a chunking parameter. It is the point past which the stage that decides what to keep never sees the source at all.**

Verified on `main`: S2 is called **once per arm**, with `edus=edus` — the **whole** source unit list, not a chunk (`_arm_extract`: `chunks = chunk_transcript(edus, …)` for S1, then `run_s2(..., edus=edus)`).

**Measured magnitude — the ladder's own three sources:**

| source | chars | raw the mapping stage sees | uncapped cost |
|---|---|---|---|
| ladder **S1** — `product/2026-07-10-agent-coordination-layer-plan.md` | 85,225 | **0 %** | ≈ 21,300 tokens |
| ladder **S2** — `docs/architecture/STORAGE-ARCHITECTURE.md` | 492,933 | **0 %** | ≈ 123,200 tokens |
| ladder **S3** — `docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` | 54,779 | **0 %** | ≈ 13,700 tokens |

> The ordinals are the ladder's own (`docs/evidence/14936/granularity-ladder.md` §"The three sources");
> character counts are `wc -c` at this head. ⚠️ Earlier revisions of this document printed **55,000** for
> source 1 and **85,000** for source 3 — **the two were swapped**, which mispriced the source the ordinal
> names by ~40 % (≈7 S2 calls where it is ≈11). If a figure elsewhere disagrees, this table wins.

**⇒ For every realistic business document, the mapping stage sees 0 % of the raw text.** The S1 narrative is not "the main carrier" — for these sources it is the **only** carrier. Any earlier phrasing of "reduced" understates it: the split is binary at 8,000 characters.

### 4.2 Owner ruling: the cap must bound a PIECE, not the document

> *"ok that's retarded, we should maybe divide the document into pieces but not disacrd an arbitarry portion of it"*

**Ruled. Discarding everything above 8,000 characters is wrong in kind, not just in size.** The current behaviour
does not truncate to a budget — it omits the whole block, so a 492,000-character document shows the mapping
stage **nothing**. That is an arbitrary portion of the source disappearing, with no measurement of what it cost.

**⇒ The design becomes: split the source into length-bounded pieces and map over every piece. Nothing is
discarded for being long.** Concretely, `_SOURCE_TRANSCRIPT_CAP` stops being a gate on the whole document and
becomes a bound on **one piece**: split the EDU stream into contiguous segments whose rendered text stays under
it, and run the mapping stage once per segment.

**⚠️ The repo already contains the parts; do not invent them.**

| existing piece | what it gives us |
|---|---|
| `chunk_transcript(edus, target≈50)` | bounded **contiguous** segments of the EDU stream — **bounded by EDU COUNT, not by characters** (`extractor_v2.py:1729`: `[edus[i:i + target] for i in range(0, len(edus), target)]`, no character term anywhere) — an *input* to the piece splitter below, **not the bound itself** |
| `compile_stories()` + `_overlap_ratio` | cross-chunk **dedup** with a near-symmetric length guard, built for exactly this seam problem at S1 |
| `_document_sections()` (the v3 document path) | the *structural* split — markdown `##` headings — already shipped; note it is heading-based only, so one long section is still unbounded on its own |

**Pieces must be length-bounded, not heading-bounded.** `_document_sections` alone does not solve it: a document
with three `##` headings and 400,000 characters is still three enormous sections.

**⛔ So no existing piece bounds a piece by rendered characters — this is a NEW piece, and it must REFUSE, not report.**
Verified at `3b2c627d2f`: the only length bound in the tree is `_SOURCE_TRANSCRIPT_CAP = 8000`
(`extractor_v2.py:1849`) and its only use is a **gate** — `_render_source_transcript` renders `_edus_to_text(edus)`
and returns `""` when that exceeds the cap (`:2218`), so an over-cap block is *omitted*, never split. There is no
character-bounded segmenter to reuse (`rg 'target_chars|max_chars|_chunk_by|by_chars' tortoise/extractor_v2.py` →
no hits; `_document_sections` is heading-based), and `chunk_transcript` counts EDUs. This is therefore the one place
in this design where `#2034`'s *extend, never invent* cannot apply: the piece splitter is a new piece, and the
reason is that the existing one would let the plan report "pieces are bounded" while each piece is still dropped
whole by the gate. Its contract is a **refusal**:

- it accumulates EDUs over `_edus_to_text(edus)` and **flushes while the rendered piece stays `≤ _SOURCE_TRANSCRIPT_CAP`**,
  so every piece is under the gate **by construction** — a piece that would be dropped is never produced;
- **a single EDU whose rendered text alone exceeds the cap cannot be made to fit without cutting a turn in half**,
  and cutting a turn would break the `{index}:` markers that `source_turn_id` citation depends on. That case must
  **raise**, naming the EDU index and its rendered size — never emit an over-cap piece and never silently skip it
  (the current `return ""` is exactly the report-without-refusing shape this rule exists to remove, `#3268`);
- the splitter's bound is the **same constant the gate uses**, so the mechanism and the cost table below cannot
  drift apart.

**Cost, stated before anything is built.** Mapping over every piece multiplies the S2 call count by
`ceil(rendered_chars / piece_size)`. **The figures below price `piece_size = 8,000` rendered characters — the cap
itself, i.e. the cheapest piece size the bound permits**; a smaller piece costs proportionally more calls. (These
are `ceil(chars / 8_000)`, not `ceil(chars / 50 EDUs)` — an EDU-count splitter yields pieces of unbounded length
and so bounds nothing, which is why it is not the bound.)

| source | chars | S2 calls today | S2 calls if every piece is mapped |
|---|---|---|---|
| ladder **S1** (`…agent-coordination-layer-plan.md`) | 85,225 | 1 (raw omitted) | ≈ 11 |
| ladder **S2** (`STORAGE-ARCHITECTURE.md`) | 492,933 | 1 (raw omitted) | ≈ 62 |
| ladder **S3** (`…state-lifecycle-and-pipelines.md`) | 54,779 | 1 (raw omitted) | ≈ 7 |

(Source 1 costs ≈11 calls and source 3 ≈7 — see the ordinal warning in §4.1: an earlier revision had these
two swapped.)

**Extraction usage is customer-billed in tokens**, so this is a pricing decision as much as an engineering one:
the arm must report spend, and piece size is the lever that trades cost against how much of the source the
mapper ever sees.

**Seams are the known failure mode.** An item spanning a boundary can be emitted twice or split in half. The S1
path already handles this (`_overlap_ratio`) and S4 folds near-duplicates — but the arm must **measure** seam
duplication rather than assume the merge absorbs it, and criterion 2 already forbids dropping anything the
baseline kept, including at a boundary.

### 4.3 Owner ruling: process ALL the raw data — cost never buys a discard, and this reframes the epic

> *"we need to process all the raw data given to us. Discarding raw data si how we get memory with gaps and
> pissed off customers."* — owner, 2026-12-07

**This is a correctness requirement, not a tuning preference.** Every byte of source text given to us gets
processed. **Cost is managed by piece size, never by dropping a piece.** A run that discards raw to fit a
budget is a **failed run, not a cheaper one**, however good its score looks.

Combined with §4.2's ruling, the pipeline rule is: **piece it, map over every piece, and if the budget hurts,
shrink the pieces rather than delete one.**

**⛔ The reframing, which is the most important consequence of this epic so far.** If the raw source always
reaches the mapping stage in pieces, the S1 summary stops being the **only** carrier; it becomes an orientation
layer alongside the raw, not the sole surviving record of the document. That shrinks the blast radius of the
summariser's *"de-emphasise process"* instruction — the bug this issue was filed about — and two consequences
follow:

1. **The prompt fixes (arm 2's example de-bias, arm 3's word swap, arm 4's pack rule, arm 6's keep-side kinds)
   become a SECONDARY optimisation, not the fix.** They still matter — the summary is what the model reads first
   and it frames how the raw is read — but nothing is permanently lost without them.
2. **Arm 1 stops being a curiosity and becomes the candidate fix.** If raw reaching the mapper closes the loss,
   the architectural change dominates every prompt edit — **architecturally cheap** (one new refusing splitter
   plus a bound that already exists), **not cheap in tokens** (§4.2 prices the ≈11 / ≈62 / ≈7 multiplier
   for S1/S2/S3 on
   customer-billed extraction usage). "Cheap" here never means "free to run".

**⇒ The problem statement is restated, not deleted.** The loss is real and measured (150 rows, 65 A-class items,
28 % unclassified). What changes is **where it is caused**: today probably mostly by the 8,000-character
omission, and only secondarily by the summary's wording. **Nobody knows that split until arm 1 runs — and no
prompt edit should ship before it**, because a prompt edit that "works" while the raw is omitted may be
compensating for the omission in a way that vanishes once the raw reaches the mapper.

**This is what makes arm 1 first, not its cheapness.** §6's `#7947` evidence (raw present in both arms,
corpus under the cap) constrains only the **summariser-carrier** question; it says nothing about over-cap
sources, and it does not license deferring arm 1 behind the prompt arms.

## 5. The loss function and the gate

**Headline: `lost_evidence = 1 − recall(A)`.** Dropped, fragmented and merged all count as lost. A plain
accuracy score would not do: published re-analysis found plain and cost-weighted metrics disagree about which
system is best in **55 %** of cases, and the accuracy-best system had lost **63.3 %** of relevant items.

**Two gates.**

1. **Effect** — `lost_evidence` improves by at least a **pre-declared MDE**, document-paired, across ≥3
   repeats with non-overlapping ranges, **and it must hold on a blind held-out source that is GATING**.
2. **No regression — hard fail.** No arm may drop an item in the **baseline reference set**, in **any**
   repeat. The reference set is the **UNION** of what baseline kept in any of its repeats, because baseline
   is itself stochastic — union is the stricter choice, which is the direction the owner's asymmetry points.

**A run that satisfies (1) but violates (2) is a FAIL. (2) without (1) is a null result, not a win.**

**Circularity.** A second annotator on the same rows does not break it. What does: pre-register the arms, the
MDE and the tolerances **before** the held-out source is opened; grade **blind** (the grader is not the arm
designer); report the held-out result as **gating**.

**⚠️ Two different loss instruments appear in this document, and they are NOT interchangeable.**

| instrument | definition | where it is used |
|---|---|---|
| **`lost_evidence`** | `1 − recall(A)` over the annotated gold items | **this design's gate (§5)** — the metric the pre-declared MDE applies to |
| **qualifier loss** | fraction of the 25 planted qualifiers the run dropped | **§6's `#7947` table only** — the instrument those two runs actually recorded |

The same run can read very differently under the two: run 1 of `#7947` is **80.0 % qualifier loss** in §6's
table and **45.6 % `lost_evidence`** (`1 − 0.544`) from the same record. Neither number is wrong, and quoting
one as the other is. **`#7947`'s receipts must be re-expressed in `lost_evidence` terms before any of its gaps
is compared to an MDE declared here** — otherwise arm 1's anticipated effect is judged on one instrument while
its gate is applied on the other, and an MDE inside the band gives opposite verdicts for the same arm (§6 cites
a 4.0 pp qualifier-loss gap where the `lost_evidence` gap is 2.2 pp).

---

## 6. Arms — most decisive first, each priced

| # | arm | change | why it is worth a run |
|---|---|---|---|
| **1** | **RAW PIECES for over-cap documents** *(previously named **NO SUMMARISER** — that name is wrong and is retired: the summariser **stays**, only the mapper's raw input changes; see §4.3 for the owner's reframing)* | split the source into length-bounded pieces (§4.2) and let the mapping stage see **every** piece's raw text, so an over-cap document stops showing the mapper 0 % of its source | **The candidate fix (§4.3).** For documents over the cap the mapper currently sees no raw at all (§4.1), so this arm is the only measurement of whether supplying it moves recall — and the owner has ruled that if it does, it dominates every prompt edit. ⛔ **It does not test "is the summariser the loss carrier": that configuration has been run twice, and the raw was already in the prompt both times — see the block below before writing an expected direction.** **Cost:** the S2 call count multiplies by `ceil(chars / piece_size)` (≈11 / ≈62 / ≈7 for S1/S2/S3 at 8,000 chars), and extraction is customer-billed in tokens, so report spend and seam duplication, not only quality |
| **2** | core example-set de-bias | the `OPERATIONAL KNOWLEDGE` keep-examples get non-coding instances | keys on nothing; external evidence says example distribution is the strongest lever |
| **3** | word swap | `"logistics"` → a neutral term, everything else fixed | the cheapest discriminator of the "same word, two meanings" mechanism |
| **4** | pack durable rule (5a) | each domain's durable/ephemeral paragraph admits approvals/assignments/meetings | the permitted half of the pack edit |
| **5** | pack exclusions | per-domain exclusions, **weakest-wins** (another pack's inclusion removes the item from exclusion) | tests the owner's exclusion design, and whether exclusions are "too harsh" |
| **6** | keep-side kinds account | the instruction states the **kinds we want**, not only the kinds we drop | the owner's instruction-shape change |
| **7** | per-shape labels | parser-tagged `step/approval/role/rule/decision` steering one shared prompt | permitted by the ruling; nothing emits these labels yet |
| **8** | container-kind context | a modular paragraph keyed on document / chat log / agent session | **permitted but sequenced last** — and possibly the wrong instrument if signal-to-noise is the real axis |

### ⛔ What `#7947` measured — twice — and why it does NOT settle the summariser-carrier question

*(Scope: this block records a **negative** result about one specific configuration, not a verdict on the
carrier question. `#7947` could not decide it — `EXTRACTOR-V4-ARCHITECTURE.md` §9 D3 records "the measurement
cannot decide it" and stays **PROVISIONAL** after two runs. Arm 1 is a different question (over-cap coverage),
and §4.3 makes it the candidate fix. Read the last bullet before drawing an expected direction.)*

This configuration is in the repo's measured history. `#7947`, **pre-registered 2026-10-10**, ran two arms
differing in exactly one value — `story = compile_stories(chunk_stories)` (**narrative**) vs
`story = _edus_to_text(edus)` (**raw — the summariser bypassed**) — same pinned model, same `run_s2`, same
chunking, same `edus`, corpus `tests/eval/write_path/` wp01–wp07, 25 planted qualifiers. Record: decision row
**D3** in §9 (`:1415`) and the run blocks in §10 — run 1 at `:1519`, run 2 at `:1607`.

| run | artifact | raw (summariser bypassed) | narrative | holdout — the decision input |
|---|---|---|---|---|
| **1** — 2026-10-10 | `tests/eval/write_path/results/7947-score-all.json` ⚠️ a record, not re-derivable (run 1's per-session receipts were not retained) | loss **80.0 %** (20/25), recall 54.4 % | loss **48.0 %** (12/25), recall **80.0 %** | raw 100 % loss / 42.4 % recall; narrative 40 % / 66.7 % |
| **2** — 2026-10-18 | `tests/eval/write_path/results/7947-score-replication-2026-10-18.json` + receipts `tests/eval/write_path/receipts/7947-arms-2026-10-18/` — **re-derivable offline** | loss **52.0 %** (13/25), recall 78.9 % | loss **48.0 %** (12/25), recall 81.1 % | raw **60.0 %** loss / 66.7 % recall; narrative 70.0 % / 69.7 % — Δ **+10.0 pp against the narrative** (bound subset +16.7 pp) |

What those runs establish, and what they do not:

- **No run found bypassing the summariser winning on the registered metric.** Run 1 lost decisively (80 % vs 48 %
  loss). Run 2's pooled gap is 4 pp — inside what n=25 can resolve — and its holdout points the *other* way by
  10 pp; the sign flips across the split, which the arch doc reads as noise rather than a finding. D3 is recorded
  as **STILL PROVISIONAL after two runs**.
- **⛔ The raw was in the prompt in BOTH arms of BOTH runs, so neither run isolates the summariser.** Every #7947
  block is 3,801–5,311 chars — **under the 8,000 cap** — so `_render_source_transcript` appended the transcript to
  both arms (the raw arm received it twice). The measured 48 % loss was produced **with the raw already visible to
  the mapper**. "The mapper cannot see the raw" is therefore *not* the mechanism behind that loss, and this arm
  cannot test it either.
- **Conversely, #7947 says nothing about over-cap documents** — its corpus contains none. So arm 1's actual
  question is genuinely unmeasured: *for a document over the cap, does supplying the raw pieces change recall?*
- **⇒ On the summariser-carrier question the expected direction is small on the only evidence that exists** —
  adding raw to a narrative prompt produced **no detectable arm difference at n=25**: run 2's pooled gap is
  4 pp (48.0 % narrative vs 52.0 % raw), and its holdout **Δ +10.0 pp against the narrative** (`Δ = narrative
  loss − raw loss` = 70.0 − 60.0; the bound subset +16.7 pp). Signs are written in that convention throughout,
  and they flip across the split, which is why nothing here supports an expected direction **for the
  summariser-carrier question**. The arm must report what it buys in tokens (≈11 / ≈62 / ≈7 calls for S1/S2/S3, §4.2) and
  what it costs in seam duplication. It **cannot promote or kill D3** — that conclusion ("is the summariser the
  loss carrier") needs D3's registered two-arm experiment on clean receipts, and the two #7947 runs are its
  only evidence so far.
- **⛔ But epic SEQUENCING is not §6's to decide, and the owner has ruled it.** The 2026-12-07 ruling (§4.3)
  makes arm 1 the **candidate fix** and every prompt edit **secondary**, with nothing shipping before it. The
  prohibition above is scoped to the summariser-carrier question only: it forbids writing arm 1 up as settling
  *that*, and it does **not** license deferring arm 1 behind the prompt arms. Those two facts coexist — #7947
  says nothing about over-cap documents (its corpus had none), so its small arm difference does not bound what
  arm 1 can do on the documents this epic is about.
- **The mechanism does not depend on the arm.** §4.2's piece-bounded cap is the owner's ruling on its own merits;
  arm 1 prices its effect.

The registered way to settle the summariser question remains D3's own closing line — *two arms whose carriers
differ (narrative-replaces-transcript vs raw-transcript-suppressed), on clean receipts, with ~100 bound qualifiers
and independent sessions* — which is a **different, more expensive experiment** than arm 1, and is not run here.

**Arms are single-variable.** One change per run. Attribution (§4) is recorded on every arm, so a null
end-to-end result is still diagnostic.

**Cost of arm 1 is the one to watch.** It is the only arm that *increases* per-document token spend
substantially, and the extraction meter is customer-visible (`#4495`: extraction usage is billed in tokens).
A quality win there has to be priced.

---

## 7. Protocol

1. **Baseline first.** Track A subset baseline at the current head, pinned. Track B baseline on the annotated
   set.
2. **One arm, one run set.** ≥3 repeats, same sources, same render mode. Both `verbose` and `compact` —
   the compact render gates pack granularity on a fixed dev/product-strategy trigger list, so an arm measured
   only under compact would be reading the renderer, not the content.
3. **Attribution recorded every run** (§4).
4. **Cost and latency recorded every run** — `tools/longmem_eval/costing.py`.
5. **Arm 1 gates every prompt and pack edit.** Per §4.3, **no prompt edit ships before arm 1 has run**. That
   covers the four arms the ruling names (2, 3, 4, 6) and equally arms **5** (pack exclusions), **7** (per-shape
   labels steering one shared prompt) and **8** (the container-kind modular paragraph) — the ruling's rule is
   general, so naming a closed list here would let the rest ship ahead of the arm that orders them. A prompt edit
   that looks good on a tree where the raw is still omitted may be compensating for the omission.
6. **Direction, then confirmation.** A promising arm is confirmed on the larger Track B set and then promoted
   to Track A. **Promotion rule: a Track B winner that regresses the Track A subset does not ship.**
7. **Every number reproducible** from a committed command plus its output.

---

## 8. What this design explicitly does NOT do

- **It does not prove the loss is closed** — only that it shrinks on this set.
- **It does not use LongMemEval to judge business fidelity.** Two tracks, two jobs.
- **It does not let a summary-grade signal stand in for an extraction-grade one** on sources above the cap.
- **It does not begin until the subset baseline exists** — comparing an arm to nothing is not a measurement.

---

## 9. Open, and blocking

1. **Track B gold set size.** Currently 3 documents / effective n=3. Needs annotation before fine changes are
   detectable. **This is the critical path.**
2. **The Track A subset baseline** — never executed; the 500-Q report is `PENDING`.
3. **The MDE and tolerances** — set before the first run, not after.
4. **Whether arm 1 changes the epic — it does.** By the owner's ruling (§4.3) arm 1 is **the candidate fix**: if
   raw reaching the mapper closes the loss, the architectural change dominates every prompt edit — architecturally
   cheap, but the costliest arm in tokens (§4.2) — and the prompt arms — **2 (example de-bias), 3 (word swap),
   4 (pack durable rule), 6 (keep-side kinds)** — become a **secondary** optimisation. That is the ruling's own
   enumeration; **no prompt edit ships before arm 1 runs**, and §7 step 5 applies that gate to arms 5, 7 and 8 too.

   What arm 1 still **cannot** settle is narrower: it does not answer *"is the summariser the loss carrier"*,
   because the raw was already in the prompt in both #7947 arms (corpus under the cap). That question needs
   D3's registered two-arm experiment, and arm 1 neither promotes nor kills it.
