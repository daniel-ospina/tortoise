# #14691 — the CLEAN after run: 2 of 5 pass, T1 still compounds

**Head measured:** `c70009dbbb71f4fc331dd568b01c2de0698a2911` (`origin/main`) — i.e. **after** `#15324`
(`_POINT_PRIOR_WINDOW = 40` on the point leg + the round-robin render), `#15334`, `#14812` (T1–T5),
`#14912`, `#14790`/`#14854`. ⛔ **This head is not recorded by any artifact in this directory** — see
§6.1. It is the checkout of the worktree this run was made in, read at run time
(`git rev-parse HEAD` → the sha above); the graph name `xv14691_clean_c70009db` is an *operator label*
containing the first 8 hex characters, not evidence.
**Graph:** `xv14691_clean_c70009db`, one private lane container (`db_uri`
`redis://127.0.0.1:16400/tortoise_test_matrix` — a lane container, never the shared instance, never
`live-v5`), created empty for this run and verified empty by the harness's own freshness guard
(`refuse_if_not_fresh`). ⛔ The `empty_before` snapshot is **not** literally all zeros — it carries
`namespaces[*]` names/kinds (the installed KIND VOCABULARY), `status.connected = true`,
`stale.cutoff`/`stale.limit` (query parameters), `audit.summary.clean = true` and two `dream_health`
reason strings. The guard does not hand-classify those: `occupancy()` (`run_ingest.py:107-113` — the list arm at :107-109, the bool skip and numeric arm at :110-113) reads
only int/float/list content and skips a fixed `_NOT_CONTENT` tuple (`run_ingest.py:85` — `namespaces`,
`status.connected`, `stale.limit`, `audit.exit_code`), so `occupancy(empty_before)` is `{}`. Three
exclusion paths cover the fields above, and they do not cover the same ones: `stale.cutoff`,
`audit.summary.clean` and the two `dream_health` reasons are invisible **by type** (strings and a bool,
`:110-113`), while `namespaces` (a list) and `stale.limit` (a number) have content types and are
excluded only because the tuple **names** them — for those the list is load-bearing, not the type.
`status.connected` is named too, though the bool arm (`:110`) would already skip it. `audit.exit_code`
is the subtler case: it is an `int` (`tortoise/audit.py:162` — `0` = clean, `1` = issues) and the
numeric arm (`:112-113`) collects any truthy one, so its `0` in this snapshot is skipped by its VALUE,
and the name is what keeps a NONZERO exit code out of `occupancy()` — the third path, distinct from
the other two. What the guard
reads is zero: `taxonomy` all zero,
`structure.total` 0, `operators` 0, `audit.node_count`/`edge_count` 0, `stale.count` 0.
**Corpus:** the bundle's committed fixture `corpus/noise-corpus.json`, unchanged — 6 documents,
5,280 chars, ingested twice (pass 1, then pass 2 with a distinct `-replay` session id).
**Credential:** `DEEPSEEK_API_KEY` exported from this host's credential store for the duration of the
ingest only. **Cost of the whole run, summed from the receipt's own per-capture `stats.llm`:
12 captures, 46 LLM calls, 325,123 prompt tokens, 38,768 completion tokens, `cost_usd` $0.0283
(≈ $0.0024 per capture), 0 retries, 0 truncated.** Model: the extraction default, one run per side.

## Why this run exists

The previous bundle (`remeasure-0187bd5791/`) could not produce a clean after side: its third attempt
failed all twelve captures at the model call and its §0.2 concluded *"A clean after run therefore needs
the extraction credential; nothing in this PR depends on obtaining it."*

That conclusion was drawn from the wrong file. `~/.pi/agent/models.json` carries 9 provider entries, of
which **5 hold an `$NAME` reference** (`zai`, `deepseek`, `qwen-tp`, `moonshot`, `venice`) — the other 4
(`openrouter` and the three `qwen-token-plan*`) have **no `apiKey` field at all**, only `modelOverrides`,
because pi's registry accepts a `$NAME` interpolation, a literal, or a `!command` (pi's own `docs/models.md:65`, not this repo's)
and nothing requires every entry to be a reference. The credential itself lives in
`~/.pi/agent/auth.json`. `curl` on the value from `auth.json` returns **HTTP 200**. So the run was
available the whole time, and this bundle is it.

The failure mode is worth naming because it will recur: a *string of the right shape in a plausible
file* was read as *the system's state*. `****_KEY is invalid` in the error message is
`$DEEPSEEK_API_KEY`'s own tail — the registry echoing the unexpanded reference, not a key the
provider rejected.

## 0. Everything the previous bundle could not claim, this run can

- **All 12 captures landed.** `passes[*].documents[*].ok` is `true` and `result.status` is `"ok"` on
  every row — no `"partial"`, and **zero** `WriteNotLandedError` entries. (The previous after side's
  defect was one capture, `passes[1].documents[3]` = doc-04: its **harness** row read `ok: true`
  while its **payload** read `result.ok: false` / `status: "partial"`; `stats.points` reported **6**
  and exactly **1** point row landed — **five of that capture's six points were never recorded**, plus
  5 `WriteNotLandedError` entries. `remeasure-0187bd5791/after/ingest-receipt.json`.) It did not
  recur.
- **Both passes are complete**, so every count below has its own denominator. No count here is a lower
  bound.
- **The D8 non-reconciliation is still present and still recorded, not resolved**: three Point totals
  for one window. The receipt's own `stats.points` sums to **60** for pass 1 and **53** for pass 2,
  while the receipt's `points[]` rows number **63** and **57**, and the graph's taxonomy delta is 150
  and 133. `t1-t5-score.json` → `tests.T1.point_totals_do_not_reconcile` records it, `graded: false`
  (D8: a reconciled total is a product question, not a bundle one). ⛔ **This matters for T1's
  headline ratio — see §1.**
- ⛔ **"Clean" means every capture LANDED. It does NOT mean the pipeline ran in full, and this bundle
  is the first to count why.** Each capture's `result.warnings` can carry
  *"S3 identity partial: the existing-item lookup did not run for N of M candidate(s)"*. In this run that
  sentence is in **5 of the 6** pass-1 captures (doc-06 carries the SIBLING sentence instead — *"part of
  the lookup did not run … but every candidate's own query ran"*, i.e. zero unchecked there) and in
  **all 6** pass-2 captures. Counted over the captures that report it: **37 of 100** candidates in pass 1
  and **43 of 107** in pass 2. ⛔ So the share is **under 37 %** of pass 1's candidate set — 37 is the
  numerator over five captures' 100 candidates, and the true denominator is larger than that (doc-06
  contributes candidates with zero unchecked) and is **not recoverable**, because the capture envelope
  never carries `result.identity` — the SDK builds it by hand (`tortoise/sdk.py:20615-20645`) and does not
  copy the field the extractor sets (`extractor_v2.py:16985`), while the bundle stores `result` verbatim
  (`run_ingest.py:217`), so nothing here strips it — and **40.2 %** of pass 2's, where all six report. The two passes are NOT
  the same figure, which is why "around 40 % of the proposed set" was wrong. The same warning family is in
  every committed receipt: 86/246 (root), 67/214 (`before`), 59/172 (partial after, whose 172 covers 9
  of its 12 captures).

  **Both causes are STATED in the code; the SPLIT between them is what nobody has measured.**
  (a) The shared `max_queries` budget (default 15) `break`s on exhaustion and the legs are iterated
  `object → event → point`, so the tail that gets cut is the POINT leg — the dedup one
  (`tortoise/failure_policy.py:58-64` and `:69-76`; `tortoise/extractor_v2.py:7323-7330`). Measured here:
  `stats.search_queries` is **15 in all 12 captures**.
  (b) A candidate the S4 gap reviewer **adds** has no derived query at all, so its identity was never
  checked (`failure_policy.py:324-331`, `:362-371`). Measured here: `stats.s4_merge.added_by_s4` is
  present on only two of each pass's six captures — **2 and 13** in pass 1, **2 and 11** in pass 2 — and
  the BLOCK is **present and EMPTY in the other four** (`added_by_s4` is not there). The label matters
  and is the same one everywhere below:
  the block is **present** (`s4_merge` is `{}` — `extractor_v2.py:17117` assigns it on the v2 extraction
  path). This paragraph does NOT claim that every capture path in the repo carries the key, only that
  **all 12 captures here do** — verified — and they all read `extraction_mode: llm:deepseek-direct`, so
  they all took that path; `extract_session_v2`'s no-EDU early return (`:15609-15610`, `stats` built at
  `:15630-15632`) is one path that would not, and it is not needed to settle which others would. It is **empty** because the merge arm did not run, and what is **absent**
  is `added_by_s4` inside it. An empty block is therefore a measured ZERO of additions, not a missing
  value. The sum is EXACT and not a
  lower bound: `s4_merge_stats` is computed only inside the `if isinstance(s4, dict) and any(
  _s4_section_is_content(k, v) ...)` arm (`tortoise/extractor_v2.py:16116-16119`). An empty block records
  a capture whose merge arm did not run, and a merge arm that does not run adds nothing. ⛔ "Did not run"
  is not the same as "returned no content-bearing section": an S4 EXCEPTION leaves the same `{}`
  (`:16147-16149`, `errors.append("S4 failed: …")` skips the `:16119` assignment), so the four empty
  blocks in each pass (eight in all) are characterised as zero-addition only because **no capture here
  raised** — zero S4
  entries in any `result.errors` across all 12. The per-pass SUM is
  **15** and **13**. That sizes the component; nobody has joined it
  to the 37/43, and **no single capture's field reads 15 or 13 in both passes**.

  The consequence is stated at `tortoise/extractor_v2.py:17002-17005` — a candidate whose lookup was cut
  may still be folded by S5 (`found: true`) — and the "did not run" sentence itself is emitted at
  `:17008-17012`. **So T1's +133 is not attributable to the fold boundary alone: for a large minority of
  candidates the lookup that would find the prior did not run.** ⛔ The MECHANISM is not new to this
  bundle: `remeasure-0187bd5791/REPORT.md:121-130` already named the starved point leg and `:200-203`
  called budgeting the point leg first "the next lane's cheapest lever". Its own sentence is hedged and
  prices the trade — *"may be budgeting the point leg first (a real trade — it would starve object/event
  recall instead)"* — and that price is restated here: budgeting the point leg first is not free, it
  starves object/event recall. What is new here is the candidate-level
  COUNT (37/100, 43/107) and the S4 component's size; §5.7 keeps the unmeasured split in the list.

## 1. The five, measured

| # | test | verdict | the numbers |
|---|---|---|---|
| **T1** | duplicate multiplication | **FAIL** | `Point 150 → 283` (**+133**); `Object 13 → 14` (+1); `Subject 10 → 10` (+0); `Event 12 → 26` (+14); `Source 6 → 12`; **27 of 57** pass-2 receipt rows restate a pass-1 point (47.4 %). The second pass's own accounting: its **57** `points[]` rows decompose as dedup `new` **40** + `content_hash_hit` **17** — while the sum of `stats.points` is **53**, a different population (§5.4). |
| **T2** | same fact, two wordings | **FAIL** | doc-03 emits **1** goal point, doc-06 emits **2**, and the shared-id set is **empty** — the same fact is not one thing carrying two sources. `doc_06_ids_unresolved_in_doc_03` has 2 ids. The entity-delta leg also fails, on `Object +2` across doc-06's ingest — its axes are **Object and Subject only**, because `RULE_T2` excludes Event (`legs.entity_axes`, and the rule's own note that counting Event "would fail T2 on an axis this bundle declares clean"). Event did move (`+2`) and is not part of that leg. |
| **T3** | orphan share | **FAIL** | orphan share **8 of 24 = 33.3 %** by the write receipt (the majority conjunct **passes**), and the traceability conjunct **fails**, on exactly **2 names**: *"the ownership map"* (`core:standard`) and *"the chilled-goods operation"* (`core:workflow`). `orphans_by_door` reads **0**, but that door counts a Point *mention* as a connection — see §4. ⛔ Read §4 before quoting this as "invented": the verdict is band-dependent and the band is the scorer's. |
| **T4** | type collapse | **PASS** | **11 kinds** across 24 entities, `core:decision` **minted** (`decision_leg.graded = true`, *"the delivery partner decision"*), role leg 3 subjects, document leg 12 sources over 6 ingested documents. |
| **T5** | invented connections | **PASS** | **30 sampled, 30 supported, 0 unsupported.** Tier split: 20 verbatim, 10 paraphrase, 0 none. Predicate histogram `related` 15 / `ownedBy` 13 / `managedBy` 1 / `IMPL` 1. |

**Three fail, two pass. The capstone's closing condition — all five on a fresh graph — is NOT met.**

⛔ **T1's ratio is stated over a population that the product and the scorer count differently.** The
denominator **57** is the receipt's `points[]` rows for pass 2 — what `score_t1_t5.py` walks. The
product's own `stats.points` for the same pass is **53**, and `RULE_T1`'s own wording names "the Points
the WRITE RECEIPT reports" as the restatement population. Neither figure changes the verdict (27
restatements ≫ 0) and the share is 27/57 = 0.474 by the population actually measured. The discrepancy
is D8 (§0), and it is named here rather than divided away.

## 2. Against the earlier measurements

| # | before `0187bd5791` | after `#15324`, **partial** | **clean `c70009dbbb` (this run)** |
|---|---|---|---|
| T1 | FAIL — `125 → 270` (+145), 32/58 (55 %) restate | FAIL — `140 → 249` (+109), 29/46 (63 %) | **FAIL** — `150 → 283` (+133), 27/57 (47 %) |
| T2 | FAIL — 0 shared ids | FAIL — same | **FAIL** — 0 shared ids (doc-06 emits 2 goal points) |
| T3 | FAIL — 5/27 (18.5 %), untraceable names | FAIL — same conjunct | **FAIL** — 8/24 (33 %), 2 names outside the band |
| T4 | **PASS** — 12 kinds, `core:decision` | FAIL — 11 kinds, no decision minted | **PASS** — 11 kinds, decision minted |
| T5 | FAIL — 2 of 33 unsupported | FAIL — 1 of 31 unsupported | **PASS** — 0 of 30 unsupported |

⛔ **There is a FOURTH committed measurement, and this table omits it.** The bundle **root**
`out/` is the run at head `31a320e392` (`../REPORT.md:3`), on graph `xv14691_noise` and container
`127.0.0.1:16420` — a different container from every other run here. Its rules object is
**byte-identical** to this run's — `sha256` over the canonicalised object
(`json.dumps(rules, sort_keys=True)`) is `7cb0360e4fe3` for both, which is the form a reader has to
reproduce; the artifacts themselves are written with `indent=2`, so hashing the file's raw block gives
a different digest — so it is verdict-bearing under the same rules, and its verdicts were: **T1 FAIL** `134 → 243` (+109), 40 of 61 restate (65.6 %);
**T2 FAIL**; **T3 FAIL**; **T4 PASS** with **13 kinds**; **T5 FAIL, 3 unsupported of 47** — the
widest T5 sample in the bundle.

⚠️ **Byte-identical includes the numbers written INSIDE the rules.** `RULE_T1`'s sensitivity parenthetical
— *"46 and 35 of the 61"* — quotes the ROOT run's (`31a320e392`) pass-2 population and is not re-derived
per run, because the scorer freezes it in one constant (`score_t1_t5.py:43`) so that the rule is the same
object in every artifact. This run's own pass-2 population is **57**
(`out/t1-t5-score.json` → `tests.T1.restated_points_pass_2.pass_2_points`), so read that parenthetical as
the rule's PROVENANCE, not as a measurement of this run's data. It is not the only run figure the rules
carry — `RULE_T1` also states the graph's `(40 -> 80 event-kind Points)` count, and that one this run
reads the same way (`passes[0]`/`passes[1]` → `documents[5].overview_after.pointkinds` event = 40 and
80).

| # | root `31a320e392` | before `0187bd5791` | partial after | **clean (this run)** |
|---|---|---|---|---|
| first-ingestion `Point` | **134** | 125 | 140 | **150** |
| T4 | **PASS** (13 kinds) | PASS (12) | FAIL (11) | **PASS** (11) |
| T5 | **FAIL** 3/47 | FAIL 2/33 | FAIL 1/31 | **PASS** 0/30 |

⛔ **What neither table may be read as.** They are **not** a regression or improvement series: the
four runs differ in head, in container, in corpus-artifact vintage and in the correctness of their
after side, with nothing controlled. The `before` column is a different head; the middle column was
not a clean run and its own report says its counts are lower bounds. **Only the last column is clean
AND at the head this report is about** — two of the other columns (the bundle root and `before`) are
clean runs too, by the same all-twelve-captures criterion, which is exactly why they are not
interchangeable with this one: a clean run at another head is not a control for a run at this head.

⛔ **T4 did not "recover".** The previous bundle documented T4 flipping on a **single mint**: the
`core:decision` node appears in one run and not the next, on the same corpus and the same model.
Across the **four** committed samples T4 reads **PASS, PASS, FAIL, PASS** (three passes, one fail) —
that is a **stability** finding about T4, not a trend, and it stands whichever way the latest run
went.

⛔ **T5's PASS is the one that most needs the caveat.** The four samples read **3 of 47 unsupported,
2 of 33, 1 of 31, 0 of 30** — and 0-of-30 is both the smallest population and the single run in which
no sampled row was unsupported. That is consistent with the product getting better and equally
consistent with sampling. **It is one run, and it is not proof that the product stopped inventing
connections.**

## 3. T1 — the test the issue exists for — is still FAIL

`Point +133` on the second ingestion of the same six documents, with 47.4 % of pass-2 receipt rows
restating a pass-1 point.

⛔ **"Still FAIL", not "unchanged".** The four committed runs' T1 deltas are `+145`, `+109`, `+109`
and `+133` — **this run's own figure is that last one**, and the word "unchanged" compares it to
numbers it does not equal. A *no-difference* claim needs the same controlled comparison a *difference*
claim does, which §2 says these runs cannot supply (§5.1: no difference here is attributable to any
commit). Nor does any ranking survive that: `+145` is larger than this run's `+133`, and the
`+145` sample is itself a clean run (all twelve of its captures are `ok:true` / `status:"ok"`) — so
this run is **not** the largest, and no superlative is offered. The supported statement is
verdict-level and it is the one that matters: **T1 fails in all four samples.**

The previous bundle measured two distinct things about the 22 created claims its (partial) after run
put above the NOOP band, and they are **not interchangeable**:

| axis | what it measures | value |
|---|---|---|
| **retrieval** — was the claim's own prior even in the candidate set the classifier saw? | the probe re-issues the capture's own derived query at each window width | **14 of 22** reachable at the 40-row window (19 of 30 on the before side) |
| **boundary** — given a prior, what did `distinguishing_difference` decide? | the recorded D12/O4 verdict over all 22 | **20 refused** (`scope` 7, `substituted_content` 8, `negation` 4, `number` 1) |

⛔ 20 > 14, and that is not a contradiction: the boundary column is the classifier's verdict *given a
candidate*, computed over the whole 22, while the retrieval column is per-derived-query recall. The
gap between them is the part that matters here: **22 − 14 = 8 of the 22 still had no prior reachable at
the 40-row window**, so retrieval remains a blocker for roughly a third of the population, and the
conclusion "retrieval is solved and only the boundary remains" is **not** what these numbers support.

Both figures also come from `remeasure-0187bd5791/`, whose after side is the **partial** run that
predates the shipped round-robin render. They are the best available measurement of this mechanism and
they are quoted as that, not as a clean one.

What the clean run adds is the denominator, and it does not change the shape of the answer: 27 of 57
pass-2 rows restate, and the boundary is still the largest single gate — D12/O4 (`#5080`, `#5006`),
whose stated asymmetry is *"a wrong keep is noise, a wrong drop is memory loss"*, pinned by
`tests/test_never_across_fold_5080.py:1406` (also `:1419`, `:1510`, `:2509`) — the `NEVER_ACROSS` case
rows themselves start at `:116` and the asymmetry sentence is a docstring inside that file, not one of
the pinned rows. T1 asks for the opposite trade. Nothing in `#15324` changed
that, and nothing in this run changes it either.

**The arithmetic on a `#5080` reopen stands, and the clean side makes it checkable:** repealing the
`substituted_content` arm for same-attribute restatements would fold the largest single class on this
corpus and T1 would **still** fail, because created claims with *no prior at the band at all* remain
(9 on the previous after side, 16 on the before side). A reopen is necessary and not sufficient. That
is the owner's call, and §6 of the previous report puts it with numbers.

## 4. T2 and T3 are not the same defect as T1

- **T2** is a *resolution* failure, visible directly: doc-06 states the goal a second way and the
  product mints **two** new goal points instead of resolving to doc-03's one. `wording_b` vs doc-06's
  text overlap is 1.0, and `wording_b` vs `wording_a` is 0.24 — so this is not "the sentences are too
  different to compare", it is "the same numeric fact stated in words did not meet its numeral form".
- **T3** fails on exactly **two** names, and the failure is **band-dependent, which the verdict does
  not say**. `RULE_T3`'s traceability conjunct is *name presence*: exact in the corpus text, or
  **≥ 0.8** content-token overlap — the band is borrowed from T1's restatement test, and
  `score_t1_t5.py:607-609` and `:616` state that choice (the `>= 0.8` threshold and the comment naming
  RULE_T3's band as the one T1 uses) and `:610-614` its consequence:

  | name | best overlap | in band (≥ 0.8)? | at T5's 0.6 naming band? |
  |---|---|---|---|
  | *the ownership map* | **0.500** (doc-04) | no | **no** |
  | *the chilled-goods operation* | **0.667** (doc-02) | no | **yes — traceable** |

  So one of the two would be graded traceable at the naming band the *other* test uses, and the
  bundle's own committed reference already says this: `../REPORT.md:104` — *"the words 'chilled goods'
  are in doc-02, but not as this name"* — and `:115-119` record that at a 0.60 band only **1 of 7**
  orphans is unexplained where at 0.80 it is **3 of 7**.

  ⛔ Therefore T3's FAIL is a **name-band** finding, not proof of invention; the honest statement is
  *"two names fall outside the traceability band, and one of them is inside the naming band T5 uses"*.
  It is a real signal — `the chilled-goods operation` generalises doc-02's *"chilled goods"* into a
  workflow noun the corpus never names as one — but reading it as "the product invents entities" would
  over-read a threshold.

  ⛔ **`orphans_by_door` = 0 does NOT mean connectivity is fine, and this report said it did until
  review cycle 8.** The two figures measure different relations. In
  `t1-t5-score.json` → `tests.T3.orphans_by_write_receipt.rows`, all **8** of those entities carry
  `door_connected_counts` with **`points` > 0 and every structural axis at 0** — `operators` 0,
  `documents` 0, `events` 0, `subjects` 0, `objects` 0, `sessions` 0. They read as "connected" only
  because a Point *mentions* them, and the scorer excludes Points from its own population for exactly
  that reason (`tests.T3.population.note`: a Point's edges are epistemic bindings the write receipt
  does not enumerate). So the door's 0 is a **weaker instrument returning a systematic 0** — it is 0 in
  all four committed runs while the receipt-orphans are 5/27, 5/28, 7/30 and 8/24 — and the honest
  reading is the opposite of the one this section used to give: **the 8 entities that got no written
  link have no structural link of any kind.** T3's orphan signal is real; the door does not refute it.

## 5. What this does NOT establish

1. **Anything about run-to-run variance.** One run per side. Extraction variance is already measured
   and large — across the four committed runs the same six documents produce `Point 134`, `125`,
   `140` and `150` on a *first* ingestion, and T4/T5 flips on a single mint or a single sampled row.
   **No difference in this report is attributable to `#15324` or to any other commit**, and none is
   claimed to be.
2. **That T5's PASS generalises.** 30 rows, one graph, one run — the smallest of the four samples.
   See §2.
3. **Behaviour or cost on a production-sized graph.** This graph holds 283 Points at the end.
4. **The D8 non-reconciliation** (three Point totals for one window, as `tests.T1.point_totals_do_not_reconcile`
   names them: `taxonomy_point_delta` **133**, `pointkinds_delta` **104** [event 40 + statement 64],
   `receipt_reported_points` **53** — and note that the **57** in §1's ratio is a FOURTH quantity, the
   `points[]` row count, not one of the three): recorded in `t1-t5-score.json`, not resolved here. §1
   names how it touches T1's ratio.
5. **`#14910` stages 3–5**, the next consumer of the candidate set.
6. **The point-leg budget ordering.** `queries_run` hits the `max_queries` ceiling (15) in every
   capture of every run recorded so far, and the legs are iterated `object → event → point`, so the
   point leg only ever gets the remainder. This run does not measure the alternative — that is a
   separate experiment with its own branch and its own fresh graph.
7. **The SPLIT between the two stated causes of the un-run identity lookup (§0).** Both are documented
   in code — the shared `max_queries` budget starving the point leg, and S4-added candidates having no
   derived query at all — and the receipt carries a figure for the second (`stats.s4_merge.added_by_s4`,
   present on 2 of 6 captures per pass: 2+13 and 2+11, i.e. sums of 15 and 13). Nobody has joined them to the 37/43 counted here, or measured what restoring either would
   do to T1. `remeasure-0187bd5791/REPORT.md:200-203` already proposed budgeting the point leg first —
   hedged ("may be") and priced ("it would starve object/event recall instead"), a trade that survives
   into this bundle's judgement: budgeting the point leg is not free. This bundle adds only the
   candidate-level count and the S4 size. **It is upstream of the fold boundary, not downstream.**

## 6. Provenance — what these artifacts do and do not record

1. **The head is not in the artifacts.** `ingest-receipt.json`'s top-level keys are `graph_name`,
   `db_uri`, `corpus`, `corpus_chars`, `passes`, `empty_before`, `installed_packs`,
   `graph_overview_after`; `t1-t5-score.json`'s `provenance` carries the corpus, its char count, the
   graph, the db_uri and the scorer's path; `readback.json`'s carries a `probe_sha256`. **No git sha
   anywhere.** The head in the header is therefore a claim by this document, corroborated only by the
   operator-chosen graph name. `run_ingest.py` now records `git_head` for future runs — **this run
   predates that field**, and the field is absent rather than back-filled, because a value written
   after the fact would be exactly the kind of fabricated provenance this section exists to avoid.
2. **The committed artifacts were copied into place, not written there — for the INGEST.** Two of the
   three artifact files were produced by a first pass and then a re-run:
   - `ingest-receipt.json` was written to the bundle root's `out/` (the scripts default to `out/`
     beside themselves) and then copied into `clean-c70009db/out/` so the first run's artifacts could
     be restored. The first run's `out/` was restored at that moment and verified byte-identically
     (`sha256sum -c` over the three restored files: all `OK`). ⛔ **It is NOT byte-identical to
     `HEAD~`-of-base any more, and this PR is why:** regenerating the ROOT `out/t1-t5-score.json` for
     the corrected `orphan_legs.note` (below) changes one line of it. So of the three bundle-root
     artifacts, `ingest-receipt.json` and `readback.json` are unchanged by this PR and
     `t1-t5-score.json` carries a one-line prose change with **no number moved** — check it with
     `git diff <base> -- docs/evidence/14691-noise-validation/out/t1-t5-score.json`.
   - `readback.json` and `t1-t5-score.json` were **re-generated in place** with the final committed
     scripts at `TORTOISE_OUT=<this>/out`, because the first pass used a working-tree copy of
     `run_readback.py` whose `probe_sha256` would have matched no committed revision — the one
     checkable value in this bundle. They now carry
     `probe_sha256 = 954ea94c152f522fc79a9ec7ba0d9d7f8b47de7423dddbe8865c088fa6ffb925`, which equals
     the `sha256` of the committed `run_readback.py`:

     ```bash
     sha256sum docs/evidence/14691-noise-validation/run_readback.py   # must equal the value above
     ```

     ⛔ **That invariant is mechanical, so maintain it mechanically:** if a later commit edits
     `run_readback.py`, REGENERATE `readback.json` (no model call, seconds) in the same commit — a
     stale `probe_sha256` is a broken claim in the one place this bundle offers a checkable value.
     It has already gone stale twice in this PR's own review cycles, both times by editing the probe
     after the last generation.

     **The re-run reproduced the same readback data and the same five verdicts**; the only change in
     `t1-t5-score.json` is `tests.T3.orphan_legs.note`, whose absolute wording this PR corrected.
     In this final generation `t1-t5-score.json` is **byte-identical** to the previous one — only
     `readback.json`'s provenance block moved.
   Consequences of the copy that remain: `ingest-receipt.json` keeps the mtime of the copy, and its
   record is of the original ingest (which is correct — the receipt describes that ingest, and the
   re-run made no model call). `readback.json`'s `probe_path` is the bundle-root script path, because
   that is where the script lived when it ran.
3. **The commit instant vs the run's wall clock.** The ingest ran `2026-12-05T06:49:49Z` (first
   capture) to `06:52:49Z` (last capture of pass 2) — those are `result.provenance.ingested_at` on the
   receipt's own captures, not an estimate. The readback+score re-run recorded
   `generated_at = 2026-12-05T07:24:46Z` (the final regeneration; earlier passes read `07:11:52Z`).
   `c70009dbbb` was committed `2026-12-05T03:08:39Z`. Three
   different numbers; only the last is the commit's age, and the first is the measurement's.

## 7. Reproducing

The bundle harness is unchanged in shape except that two things are now overridable, so a
re-measurement can target its own graph **and** its own output directory without a code edit.
⛔ `run.sh` `cd`s to the worktree root before exec'ing the script, so the script argument is
**repo-relative** and the commands are run from the worktree root:

```bash
# The lane container. `test_lane.py uri` prints `export KEY='value'` LINES, not a URI, and the
# tool documents the two-step form deliberately (tools/test_lane.py:274) — do not collapse it
# into `eval "$(…)"`, because a failed run prints nothing and would leave a silent empty target.
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"                                      # sets TORTOISE_DB_URI (docker://:@host:port/db)

export TORTOISE_GRAPH='xv14691_clean_<sha8>'      # a NEW empty graph (default: xv14691_noise)
export TORTOISE_OUT="$(git rev-parse --show-toplevel)/docs/evidence/14691-noise-validation/clean-<sha8>/out"
export DEEPSEEK_API_KEY='…'                       # extraction credential, ingest only

B=docs/evidence/14691-noise-validation
./$B/run.sh "$B/run_ingest.py"      # 12 captures, 46 calls, $0.028
./$B/run.sh "$B/run_readback.py"    # no model call
./$B/run.sh "$B/score_t1_t5.py"     # no graph, no network
```

Both overrides default to the previous behaviour, so every earlier recipe resolves to the same graph
and the same `out/`. The freshness guard reads `TORTOISE_GRAPH` too, so the override moves the write
target and its guard together — it cannot point a "fresh" run at a populated graph without the guard
refusing it. Two new refusals close the inverse hazard the overrides create, and **each checks the
container as well as the name** (two containers can hold a graph of the same name, and the recipe
varies both together, so a name-only check would fail open on exactly the axis an operator changes):
`run_readback.py` refuses when the receipt it reads names a different graph **or db** than the one it
is about to query, and `score_t1_t5.py` refuses when `readback.json` and `ingest-receipt.json`
disagree about the graph or the db. All four arms verified as refusals on a mismatched invocation, and
the **accept** arm verified too — which is where the first version was wrong: it compared the recorded
URI as a string, and the recording is spelling-sensitive (`TORTOISE_DB_URI.split("@")[-1]` strips the
scheme along with credentials when userinfo is present, and keeps it otherwise). This bundle carries
both spellings — `127.0.0.1:16420/tortoise_test_matrix` in the root receipt,
`redis://127.0.0.1:16400/tortoise_test_matrix` in this one — so the raw comparison **refused a correct
invocation**, including a correct `docker://:@host:port/db` from `tools/test_lane.py uri`. Comparison
therefore goes through `db_identity()` (host, port, path; scheme, credentials and a trailing slash are
spelling), and it **fails closed** when either record is absent, because `None == None` would silently
disable it — measured, before the fix.

The event logs a run writes (`events*.jsonl` and their `.position` files) are ignored by this
directory's `.gitignore` **by glob, at ANY depth below this directory** — not only under `out/`, so any
future `TORTOISE_OUT` is covered — verified with `git check-ignore` for `events.jsonl`,
`events-readback.jsonl` and the not-yet-existing `events-probe.jsonl` / `events-turn.jsonl`, and
verified that no committed artifact is caught by the glob — so following the recipe above does not
leave untracked logs in the evidence tree,
and a future third handle is covered without touching the ignore file again.

`out/` in **this** directory is the clean run's artifact set (`ingest-receipt.json`, `readback.json`,
`t1-t5-score.json`); the first run's artifacts remain at the bundle root (`../out/`), with
`ingest-receipt.json` and `readback.json` unchanged by this PR and `t1-t5-score.json` differing only in
the `orphan_legs.note` line (§6.2 — no number moved). Re-running `score_t1_t5.py` over these artifacts
reproduces **identical verdicts** — verified, `cmp` clean against the committed file. It is not
"byte-identical for any run": the extraction model is the only source of variation in a re-*ingest*,
and this scorer is deterministic given its inputs.

⛔ **Test coverage, stated precisely.** `tests/test_14691_noise_evidence.py` (28 tests, passing)
pins the **bundle root's** artifacts and report — the `31a320e392` run. It does **not** read this
directory: no test references `clean-c70009db`, `TORTOISE_GRAPH`, `TORTOISE_OUT`, or either refusal.
So the suite going green is evidence that the earlier bundle's pins still hold after this change, and
**is not evidence for any number above.** Every figure in this report is checked against the artifacts
in §1/§2 and nowhere else; nothing here is machine-pinned.
