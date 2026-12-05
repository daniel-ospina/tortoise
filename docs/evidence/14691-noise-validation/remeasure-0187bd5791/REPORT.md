# #14691 re-measurement — the second ingestion still creates what it already holds

**Head measured:** `0187bd579141e6c63c705c065a602774e2261c37` (`origin/main`, 2026-12-04) — i.e. **after**
`#14812` (T1–T5), `#14912` (`#14910` stages 1+2: `tortoise/batch_normalise.py`, the SDK stage-2
source attach) and `#14790`/`#14854`.
**Graphs:** two private graphs on one lane container, never the shared instance, never `live-v5` —
`xv14691_noise` (before) and `xv14691_noise_fix` (after the change in this PR), both recorded under
`db_uri` `127.0.0.1:16400/tortoise_test_matrix` with different graph names. ⛔ What the committed
artifacts evidence is **two graphs**, not two containers: they record one `db_uri` and differ only in
`graph`, which a container recreated on the same port between runs is consistent with but does not
show. (An earlier draft of this header claimed "two private lane containers"; the artifact never said
that.)
**Corpus:** the bundle's own committed fixture, `corpus/noise-corpus.json`, unchanged (6 documents,
5,280 chars). **Model:** the extraction default, one run per side.
**Method note.** The bundle's rule is that writes go through `mine_knowledge_from_session` and reads
through the SDK's doors (`graph_overview` / `search_knowledge` / `get_entity` / `explore_connections` /
`list_knowledge`). `probe_claim_priors.py` is the deliberate exception: it re-issues **the capture's own**
`_tortoise_fts_query` call, because the question is what that exact call returns at each window, and no
public door exposes it. It is a read-only re-issue of the same query with the same kwargs.

This directory holds the artifacts: `before/` (main, no diff) and `after/` (this PR), each with the
ingest receipt, the score, and `claim-priors.json` — the decomposition produced by
`probe_claim_priors.py`, which re-derives the numbers below from the receipt and the graph.

## 0. ⛔ READ THIS FIRST — what these two runs can and cannot support

1. **The after run is PARTIAL, and the report does not treat it as clean.** `after/ingest-receipt.json`,
   `passes[1].documents[3]` (doc-04 — index **3**, not 4: `documents[4]` is doc-05, `ok:true`,
   `status:"ok"`, 10 points) has `result.ok:false`, `status:"partial"`, with **five**
   `WriteNotLandedError` entries (*"the Point … was not committed on graph 'xv14691_noise_fix'"* — a
   journal append failure at the write chokepoint) and **1 receipt row against `stats.points` = 6**.
   Five of that capture's six points were never recorded. The harness row for the same capture is
   `ok:true` (the SDK call did not raise), which is the discrepancy in §5.4. **So every "after" count
   below is a LOWER BOUND, and no after/before count difference is used as evidence for the change.**
2. **The after side was not re-run clean.** The re-run was attempted on a third fresh graph
   (`xv14691_noise_fix2`) and **all twelve captures failed identically at the model call**
   (`llm.calls:1`, `prompt_tokens:0`, `failed_chunks:1` — from that run's own output, **not committed
here**: the failed run left no artifact in this bundle). The cause was diagnosed, not worked around:
   the only `DEEPSEEK_API_KEY` on this host is the **literal placeholder** in
   `~/.pi/agent/models.json` (`curl` → `HTTP 401 authentication_error`, *"Your api key: ****_KEY is
   invalid"*), and the credential the first after run used was in that lane's shell environment, not
   on disk. **A clean after run therefore needs the extraction credential**; nothing in this PR
   depends on obtaining it.
3. **Both sides are re-derivable from this directory.** `before/` and `after/` each carry the ingest
   receipt, the readback, the score and the probe's decomposition (the `before/readback.json` was missing
   from an earlier revision of this bundle, which made §1's before column — whose T3/T4 legs are
   door-derived — unreproducible). Re-running `score_t1_t5.py` over the committed `before/` artifacts
   reproduces **identical verdicts**; only the `provenance` block differs, by run path.
4. **The after run predates the round-robin render.** It was produced at `fb509ff8dd`, whose
   `_render_search_results` still rendered `points[:40]`; the round-robin landed later. So the after
   column's prompt composition — and therefore its `supersessions`/`noops` counts in §5.3, which are
   stated as direction-only corroboration — reflects the **prefix** render, not the shipped one. No
   after count is a reading of the shipped render.
5. **Consequence:** the change in this PR is justified by **§3 only** — a *deterministic* measurement
   of the capture path's own query, re-derived from the committed receipt + graph. **No run-to-run
   count in §1 or §2 is attributable to this diff**, and none is claimed to be.

## 1. The five, re-measured

| # | test | before (`0187bd5791`) | after (this PR, **partial** — §0.1) |
|---|---|---|---|
| **T1** | duplicate multiplication | **FAIL** — `Point 125 → 270` (**+145**); `Object 14 → 19`; `Subject +0`; 32 of 58 pass-2 rows restate a pass-1 point (55 %) | **FAIL** — `Point 140 → 249` (**+109**); `Object 17 → 18`; `Subject +0`; 29 of 46 rows restate (63 %) |
| **T2** | same fact, two wordings | **FAIL** — 0 shared ids between doc-03's and doc-06's goal facts | **FAIL** — same |
| **T3** | orphan share | **FAIL** — share leg passes (5 of 27 = 18.5 %), the untraceable-name conjunct fails | **FAIL** — same conjunct |
| **T4** | type collapse | **PASS** — 12 kinds; `core:decision` minted (`decision_leg.graded=true`) | **FAIL** — **11 kinds; no `core:decision` entity minted this run** (`decision_leg.graded=false`) |
| **T5** | invented connections | **FAIL** — 2 unsupported of 33 sampled | **FAIL** — 1 unsupported of 31 sampled |

⛔ **T4 is not a regression of this diff** (the diff touches the POINT prior leg only): the decision
leg rests on **one** entity, so its verdict flips with a single mint. Two runs of the same corpus and
model, and the `core:decision` node appears in one and not the other (12 kinds vs 11). That
instability is itself a finding, and it is not addressed here.

⛔ **The higher restatement SHARE on the after side is not read as a regression either** — for the
same reason as the after counts in §0.1 (that run is missing five of doc-04's points, so the
denominator is wrong), and because pass 1 itself differs between runs (`Point 125` vs `140`).

## 2. Why a second ingestion still creates claims

Of the **58** rows the second pass reported (`before/claim-priors.json`, all twelve captures landed):

| class | count | what it means |
|---|---|---|
| folded (`content_hash_hit`, id reused, no node) | 12 | byte-identical content resolved by the write seam |
| created, **and a pass-1 claim exists at the band in the graph** | **30** | a pass-1 claim is at the committed `NOOP_MIN_OVERLAP` (0.45) band — measured by the probe over **every** pass-1 point, *not* over the classifier's candidate set (§3) |
| created, no pass-1 claim above the band | 16 | a genuinely different sentence, or a reword below the band (8 of the 16 sit at 0.30–0.45) |

`12 + 30 + 16 = 58` = `pass2_receipt_rows`. ✔

For those 30, the committed boundary's own verdict (`extractor_v2.distinguishing_difference`) is:
`substituted_content` **15** · `scope` **6** · `negation` **4** · `condition` **3** · `number` 1 ·
**none 1**.

So **one** of the 30 has no *identity difference* — and that is necessary, not sufficient, for a
fold: the prior must also be RETRIEVED (§3: 3 of 30 at the window in use), `_attachments_preserved`
(#5006) must hold, and the gates must pass. The probe evaluates none of those. **29 are refused by a
recorded, pinned decision** — `tests/test_never_across_fold_5080.py:242` pins that a one-sided name is
`substituted_content` (`"The deploy failed for Alice"` vs `"The deploy failed"`), and the
`only_a and only_b` arm (`extractor_v2.py`, `_identity_differences`) refuses every two-way reword.
That is D12/O4 (`#5080`, `#5006`), whose stated asymmetry is *"a wrong keep is noise, a wrong drop is
memory loss"*. **T1 asks for the opposite trade.** Nothing in this PR changes it.

## 3. The defect this PR fixes: the prior never ARRIVED

For the same 30 claims, re-running the capture path's own derived query
(`_candidate_query_text` → `_tortoise_fts_query`) against the same graph at several window widths
shows the prior was **not in the candidate set the classifier saw**:

| window (rows per derived query) | prior returned | after this PR |
|---|---|---|
| **3 — what `_fts_rows` used for every leg** | **3 of 30** | **1 of 22** |
| 10 | 6 of 30 | 8 of 22 |
| **40 — what this PR uses for the POINT leg** | **19 of 30** | **14 of 22** (partial run, §0.1) |
| 120 | 27 of 30 | 19 of 22 |

⛔ **Two limits of this column, both measured, neither previously stated.**

1. It is a **per-derived-query** measurement — one query per claim (`_candidate_query_text`, sanitised
   as the leg sanitises it). The leg issues one point query per claim and the classifier then sees the
   **union** of the point queries that ran, so the classifier-facing recall is **≥** this column on that
   axis. Nobody measured the union; this column is not it.
2. **The point leg is starved, and that is a second cause the window cannot reach.** The derived queries
   are iterated `object → event → point` (dict order declared in `_derive_queries`; `search_graph`'s
   `for entity_type, qs in queries` loop is where it is spent), the budget is `max_queries` (15) and
   the loop `break`s on the `q_run >= budget` guard — so the point leg only
   ever gets the *remainder* of the budget. Measured in the artifact: **`queries_run` is 15 in all
   twelve captures**, i.e. the ceiling was hit every time. For any claim whose own prior query never
   ran, no window width helps: 3 rows and 40 rows both return nothing. How many point queries actually
   ran is **not recorded** in this bundle (the leg's `query_coverage` is not in the receipt), so the
   size of this second cause is unquantified here — but it is structural, from the ordering and the
   measured exhaustion, not a guess.

This is a *deterministic* property: the same receipt text, the same graph, the same query builder and **the same call shape the leg issues** — `include_terminal=False`, `_record_reads=False`, the read-path valid-time selection off (`_valid_time_rerank=False`), and this capture's own session excluded so the echo drop happens before the cut (`_fts_rows` — the echo-exclusion kwarg it builds and the `[:limit]` cut whose ORDER it controls) — with one parameter varied. It is the whole of the change's justification, and it does not depend on the partially-failed after run.

⛔ The probe's call shape was CORRECTED after review cycle 3, which caught that it had been issuing a bare
`_tortoise_fts_query(q, limit=w)` — no echo exclusion, selection not disabled — i.e. a *different
ranking* than the leg. Re-derived under the exact shape, `before/claim-priors.json` and
`after/claim-priors.json` **reproduced the same numbers exactly** (3/6/19/27 and 1/8/14/19, unchanged),
so the table above is unchanged and now measures the query the capture actually issues. (The
byte-identity was observed in the lane; only the re-derived files are committed, so it is not
independently checkable from the tree.) The echo omission had biased the
column *low*; the correct shape did not move a single case on this corpus.

The NOOP/ATTACH_SOURCE ladder (`#14912`) was therefore adjudicating a claim against a candidate set
that, at the window it used, contained the claim it duplicates 10 % of the time. The entity/event legs
ask *"does this NAME exist"* (3 rows answers it); the point leg asks *"is this CLAIM already here"*,
where the candidate is a near-duplicate **sentence** competing against every other long sentence in
the graph.

## 4. The change

- `tortoise/extractor_v2.py`: **`_POINT_PRIOR_WINDOW = 40`**, applied to the point leg in
  `search_graph` only (`leg_limit`); the entity and event legs keep the caller's `limit`.
- 40 is not a new number: the render's cap was already 40 (`_render_search_results` applied
  `points[:40]` before this change; it is now `_round_robin_points`'s `cap` default, still 40), so the
  S4 prompt cannot grow past a window it already declares, and rows above 40 are provably never
  rendered there.
- Comments beside the pin (§2) record *why* the boundary is not touched, so the next lane does not
  re-derive it. Nothing marks a prior attempt as reverted in this branch: the code change is one commit
  (plus three review-fix commits), and the reverted attempts exist only in this lane's history, not in
  the tree.
- The points section of the S4 prompt is rendered **round-robin across the point queries**
  (`_round_robin_points`), so one query's wide window cannot starve the other queries' priors out of
  the 40-row render (§5, prompt-composition item). `search_graph` still returns the query-major union
  to the classifier. The render is not part of the #14691 measurement: it changes what S4 is *shown*,
  and the fold decision never read it.

### ⛔ What this change does NOT establish (corrected after review)

- **It does not establish that any test moves.** §0.1 and §1 explain why the after run cannot carry
  that claim, and no such claim is made.
- **A fold it newly enables is NOT "correct by construction".** The classifier is handed
  `search["points"]` — the **full union** of every row the legs returned, not the 40-row render slice
  — so widening the leg also widens the candidate set for the NOOP band (`>= NOOP_MIN_OVERLAP`), for
  the `value_signature_equal` arm (which folds at *any* overlap), for UPDATE supersession and for
  MERGE. A newly reachable pair folds only if `_boundary` (D12/O4) finds **no identity difference**
  and `_attachments_preserved` (#5006) finds **no attachment loss**. Those two functions are the
  guard; byte-identity is the write seam's `content_hash_hit`, which is content-addressed and
  **independent of this window** — which is also why the 12 → 15 fold count in the after run is not
  attributable to this diff.
- **The fold population's response is UNMEASURED.** That was the purpose of the after run, and it
  ended partial (§0.1).

## 5. Risks disclosed, not resolved

1. **Wider candidate net → memory-loss direction.** Per D12/O4 a wrong fold is worse than a wrong
   keep, and this change admits more pairs to the fold guards. **The criterion and both guards are
   unchanged, but selection is max-overlap over the whole union** (`best_update` /
   `best_noop` in `extractor_v2.classify_consolidation` — cited by symbol, not line, because these
   numbers have drifted twice under review edits), so the change does more than admit *new* pairs: it can **re-target**
   a fold — and, in the UPDATE arm, the point that gets **superseded/retired** — for a claim that
   already had a qualifying candidate at 3 rows (the band prior sat outside the 3-row window for **27**
   of the 30 on the before side — `before/claim-priors.json` `window_recall["3"] = 3` of
   `window_recall_of = 30`, the same figure §3's table carries; `16` is the *other* §2 population,
   *created, no pass-1 claim above the band* — and 16 of those 27 become reachable at 40 rows
   (19 − 3), so re-targeting is the ordinary case, not the corner). Both guards are
   re-evaluated for the new winner, and **neither the re-targeting frequency nor its correctness is
   measured**. §3's band population says 2 of the 22 carry verdict `none`; how many of those two the
   40-row window actually returns is **not recorded** (the probe counts recall per window, not per
   claim), so the exposure is small but unquantified — and not zero.
2. **A budget the change does not touch.** §3's second limit: point queries run last under a shared 15-query budget
   that was exhausted in all twelve captures. Any measurement of this PR's effect is therefore bounded
   by how many point queries ran at all, and the next lane's cheapest lever may be budgeting the point
   leg first (a real trade — it would starve object/event recall instead) rather than reopening a band.
3. **Prompt composition — FIXED in this PR (#14691 round 3).** Rows accumulate query-major and were
   rendered as `search["points"][:40]`, so one query's 40 rows filled the rendered section and starved
   every later query's priors out of the text the S4 gap reviewer sees. That was not a corner: with
   `max_queries=15` and the object/event legs consuming the budget first, the point leg only ever gets
   the remainder. ⛔ That remainder is **inferred, not persisted**: the receipt records only the TOTAL
   (`stats.step_witness.search.queries_run` = 15 in all twelve captures); the per-leg split is computed
   (`query_coverage`) but never written. Inferring it from `stats.step_witness.map.items` (entities +
   events are queried before points), **ten of the twelve before captures and nine of the twelve after
   leave ≥2 point queries to run**,
   and three of S4's output rules read those rows (*"a point that already exists → lifecycle
   unchanged"*, *"when the search results contain the superseded item, emit `supersedes`"*, *"never
   invent an id … copy from the search results only"*). The render is now a **round-robin slice across
   the point queries** (`extractor_v2.py::_round_robin_points`, fed by `search_graph`'s
   `point_query_groups`), so a 40-row section is a share of every query (≈20/20 for two, ≈13 each for
   three) instead of the first query's fill. The **union the classifier reads is untouched** (still
   query-major, so no fold decision moves), and a search dict without the group metadata keeps its
   plain prefix.
   **Direction-only corroboration, stated as direction and NOT as attribution** (the §0.3 rule
   stands): `stats.supersessions` sums **10 → 4** across the twelve captures while `stats.noops` sums
   **2 → 9**, which is the direction the render mechanism predicts — a claim whose prior stopped being
   rendered cannot be marked `supersedes=<id>`. Neither figure is used as evidence for or against the
   window change; the mechanism is §3's deterministic measurement, and this pair is context.
   **Still disclosed, not fixed:** the 40-row cap itself — with more than ~13 point queries in a run,
   even a round-robin share is thinner than the per-claim neighbourhood, and the cap is unchanged by
   this PR. ⛔ **Scope of what the render fix leaves alone: FOLD and MERGE.** `classify_consolidation`
   never reads `_render_search_results`, so both are render-independent — verified, not assumed. A
   **SUPERSESSION** is the exception and IS render-dependent (it is the `supersedes=<id>` sentence
   above, and the `supersessions` 10 → 4 direction is its evidence), which is why that direction is
   disclosed as an exposure rather than claimed harmless. The fix restores a prompt input, not a
   guard — but a prompt input that one memory outcome (retiring a prior point) depends on.
4. **Cost is bounded per query, not globally.** 40 rows/query instead of 3, and
   `classify_consolidation` scans the whole prior list per candidate claim with no
   `_MAX_PARAPHRASE_CANDIDATES`-style bound on this path. On this ~250-Point graph the per-document ack
   did not move materially. Two different clocks are in the receipts and both are quoted so neither can
   be read as the other: **wall `ack_seconds`** 10.53–17.80 s before → 10.29–20.05 s after (slowest
   document 17.80 s → 20.05 s); **extractor `stats.elapsed_s`** 9.4–15.9 s before → 9.5–17.8 s after.
   ⛔ The after sample did **LESS work** (one capture landed 1 of its 6 points), so these figures are
   **optimistic**. **A production-sized graph is untested.**
5. **A failed capture is itself a product defect.** The doc-04 `WriteNotLandedError` (§0.1) is a
   journal-append failure that discarded five points, on a capture whose **harness** row reads
   `ok:true` while its **payload** reads `result.ok:false`/`partial` (both committed in
   `after/ingest-receipt.json`; the run's stdout log line prints the harness flag, which is not
   committed). A caller that reads the harness flag alone sees a success. Recorded here; not
   diagnosed or fixed in this PR.

## 6. What this does NOT fix, and the decision it needs

1. **T1's remaining growth is a decision, not a defect.** Of the 22 created claims the after run put
   above the band (the band population — 14 of the 22 are actually reachable at 40 rows, §3), the
   boundary refuses 20 — `scope` 7, `substituted_content` 8, `negation` 4, `number` 1 — and the 2 with
   verdict `none` are still *necessary-not-sufficient*: retrieval, `_attachments_preserved` (#5006) and
   the gates all also apply, and the probe evaluates none of them.
   Repealing the `substituted_content` arm for same-attribute restatements would fold the largest
   single class on this corpus — and T1 would **still** fail, because **9** created claims on the after
   side (16 on the before side) have no prior at the band at all. So a `#5080` reopen is **necessary but
   not sufficient**; it is put in front of the owner with these numbers rather than taken here.
2. **Extraction variance is the other half.** The same six documents, same model, produce
   `Point 125` vs `140` on a *first* ingestion, and `core:decision` in one run and not the other. No
   dedup pass can remove a claim the extractor did not emit the first time, or restore one it did not
   mint.
3. **The decision pending:** whether to reopen D12/O4's one-sided-name rule (#5080) for
   same-attribute restatements — trading the "wrong drop is memory loss" asymmetry for a materially
   smaller T1 — is the owner's. This lane does not take it.

## 7. Reproducing

```bash
# both sides are the SAME bundle harness, only the graph name and the checked-out head differ
export TORTOISE_DB_URI='…'      # a PRIVATE lane container — never the shared instance, never live-v5
./run.sh run_ingest.py          # needs DEEPSEEK_API_KEY — see §0.2 for how this run lost it
./run.sh run_readback.py
./run.sh score_t1_t5.py
# the decomposition in §2/§3, from the receipt + the graph:
./run.sh probe_claim_priors.py out/ingest-receipt.json --graph <graph>
```

`before/claim-priors.json` and `after/claim-priors.json` are its committed output. Its overlap measure
is the committed `NOOP_MIN_OVERLAP`; its boundary column is the committed
`distinguishing_difference`; its window column re-runs the capture's own derived query at each width.

## 8. Not verified

- Whether the change moves any of T1–T5 (**the after run is partial — §0.1**).
- Whether a newly enabled fold is a correct one (§5.1).
- Behaviour and cost on a production-sized graph (this graph holds ~250 Points).
- The `#14910` stages 3–5, which are the next consumer of a candidate set that is now populated.
