---
title: "#14691 T1–T5 — clean run at a8bba737 (Wave 3 T1+T2)"
type: log
domain: platform
doc_status: live
created: 2026-12-20
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, Rung 0 document fingerprint, merge write seam, Rung 3c batched deduplication adjudicator, write-time token amplification
aboutObjects: "#14691, noise-corpus.json, xv14691_wave3_a8bba737"
---

# #14691 T1–T5 — clean run at `a8bba737` (Wave 3 T1+T2)

**Head measured:** `a8bba73741959ff8e6f74454879d1ef452d216fd` (`origin/main` `8ea0334eb4` plus Wave 3: Rung 0 document fingerprint default-ON on public `TortoiseSDK.ingest_knowledge(conversation=...)`, completed `MERGE_ATTACHMENTS` write seam with journaled source attach, cross-loop `_failed_source_read_ids` propagation, and `write_links` recording, hardened `#5080`/`#5139` guard refinements for pair-aware temporal `"from"`, value-subset/reordered multi-value `"so"`/`"and"` and dateless paraphrases, unit-aware currency/percent checks, and Rung 3c batched closed-choice deduplication adjudicator). Recorded in `out/ingest-receipt.json` → `git_head`.
**Graph:** `xv14691_wave3_a8bba737` on this lane's ephemeral FalkorDB container (`127.0.0.1:16399/tortoise_test_matrix`, `tools/test_lane.py`), created empty and torn down immediately after scoring. Ambient production credentials were unset.
**Corpus:** `corpus/noise-corpus.json`, 6 documents, 5,280 chars (`1,320.0` estimated tokens at 4 chars/token), ingested twice (pass 1 and pass 2 with distinct `-replay` session IDs).
**Completeness:** 12 of 12 captures landed (`ok: true`); 101 `write_links` entries recorded across the 12 captures (`[31, 3, 10, 8, 38, 5, 1, 1, 1, 1, 1, 1]`).

## Write-time Token Amplification (measured only — no hard cap)

Per owner ruling on `#14691` (2026-12-19), write-time token amplification is measured and reported visibly without imposing a destructive hard token cap:

| Pass | LLM calls | Prompt tokens | Completion tokens | Total tokens | Ratio vs single corpus (1,320 est.) | Cost (USD) | Calls without cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pass 1 | 55 | 225,517 | 17,504 | 243,021 | 184.11x | $0.017700 | 0 |
| Pass 2 | 0 | 0 | 0 | 0 | 0.00x | $0.000000 | 0 |
| **Total** | **55** | **225,517** | **17,504** | **243,021** | **184.11x (avg 92.05x/pass)** | **$0.017700** | **0** |

### Per-Stage Breakdown (Pass 1 + Pass 2)

| Stage | LLM calls | Prompt tokens | Completion tokens | Cost (USD) |
| --- | ---: | ---: | ---: | ---: |
| `s1` | 6 | 13,763 | 1,443 | $0.000610 |
| `s2` | 6 | 80,891 | 12,588 | $0.004068 |
| `s4` | 6 | 97,325 | 3,208 | $0.008341 |
| `resolve` | 4 | 6,529 | 145 | $0.000884 |
| `dispatch_escalate` | 32 | 26,691 | 54 | $0.003752 |
| `dedup_adjudicate` | 1 | 318 | 66 | $0.000045 |
| **Total** | **55** | **225,517** | **17,504** | **$0.017700** |

`dedup_adjudicate` accounted for **1 call** and **$0.000045** (~0.25% of total run cost), while Rung 0 eliminated all **75 pass-2 LLM calls** seen in Eval B (261,544 tokens saved on pass 2 alone).

## Verdicts (`score_t1_t5.py`)

| # | test | verdict | key numbers |
|---|---|---|---|
| **T1** | duplicate multiplication | **PASS** | pass 1 → `Point 97 · Event 10 · Subject 10 · Object 16 · Source 6`; pass 2 → `Point 137 · Event 16 · Subject 10 · Object 16 · Source 12`. Delta pass 2: `Object +0`, `Subject +0`, `statement +0`, `operators +0`, `Event +6`, `Point +40` (turn events only), `Source +6`. `restating_new_points`: **0 of 35** (**0.0%**); `restating_a_pass_1_point`: **35 of 35** (`100.0%`, all `35` folded as `content_hash_hit`); `same_name_entities_after_both_passes: {}`. |
| **T2** | same fact, two wordings | **FAIL** | `doc-06` ingest added `Object +1`, `Subject +0` (`entity_delta_zero: false`), `Event +1`, `Point +10` (`6` turn events, `4` statements, `0` operators), `Source +1`. `goal_point_candidates` rows: `doc-03: 1`, `doc-06: 2`; `goal_point_ids` unique IDs: `doc-03: 1`, `doc-06: 2`, `shared: 0` (`2` unresolved in `doc-03`). `doc-06` stats: `noops: 1`, `merges: 0`, `points: 4`, `entities: 4`, `sources_attached: 1`, `write_links: 5`. See Residual `T2` Diagnosis below. |
| **T3** | orphan share | **PASS** | **2 of 39** resolved entities orphaned by write receipt (**5.1%**) and **2 of 39** orphaned by graph readback door (**5.1%**): `delivery partner` (`core:organization`, `best_overlap: 1.0`) and `food safety auditor` (`core:role`, `best_overlap: 1.0`). `majority_are_not_orphans: true`, `every_orphan_explained_in_corpus: true`, `0` unexplained. |
| **T4** | type collapse | **PASS** | flat `Point 137 · Event 16 · Subject 10 · Object 16 · Source 12`; **12** distinct entity kinds (`core:agreement`, `core:goal`, `core:indicator`, `core:rule`, `core:standard`, `core:workflow`, `core:naturalPerson`, `core:organization`, `core:role`, `core:decision`, `core:occurrence`, `core:sessionCaptured`); 2 `core:decision` Events, 4 Subject roles, 6/6 documents carry a `Source` (12/12 `Sources` with `Points`). |
| **T5** | invented connections | **PASS** | 26 sampled relations (`relation_write` only; `write_links` excluded from T5): 22 verbatim, 4 paraphrase, **0 unsupported**. |

## Eval A → Eval B → Wave 3 (`a8bba737`) Progression

`restating_new_points` (newly minted duplicates) and `restating_a_pass_1_point` (all pass-2 rows overlapping pass 1, including folded `content_hash_hit` rows) are reported on separate rows so metrics are never mixed across runs:

| Metric | Eval A (`clean-53ed465c`) | Eval B (`clean-a3154e51`) | Wave 3 (`clean-a8bba737`) |
| --- | --- | --- | --- |
| **T1** verdict | FAIL | FAIL | **PASS** |
| **T1** `restating_new_points` (newly restated) | *not recorded* (legacy scorer) | 9 / 37 (24.3%) | **0 / 35 (0.0%)** |
| **T1** `restating_a_pass_1_point` (incl. folded hits) | 31 / 40 (77.5%) | 23 / 37 (62.2%; 14 folded) | 35 / 35 (100.0%; **35 folded**) |
| **T2** verdict / `doc-06` entity delta | FAIL (`Object +1`, `Subject +0`) | FAIL (`Object +0`, `Subject +0`) | FAIL (`Object +1`, `Subject +0`) |
| **T2** `goal_point_candidates` rows (`doc-03` / `doc-06`) | 1 / 1 | 1 / 2 | 1 / 2 |
| **T2** `goal_point_ids` unique (`doc-03` / `doc-06` / `shared`) | 1 / 1 / 0 | 1 / 2 / 0 | 1 / 2 / 0 |
| **T3** verdict / write-receipt orphans / door orphans | FAIL (25/49, 51.0% / 3/49, 6.1%) | **PASS (0/44, 0.0% / 0/44, 0.0%)** | **PASS (2/39, 5.1% / 2/39, 5.1%)** |
| **T4** verdict / distinct entity kinds | PASS (13) | PASS (11) | **PASS (12)** |
| **T5** verdict (sampled / unsupported) | PASS (53 / 0) | PASS (42 / 0) | **PASS (26 / 0)** |
| Pass-2 LLM calls / tokens / cost | 72 / 234,810 / $0.018353 | 75 / 261,544 / $0.020791 | **0 / 0 / $0.000000** |
| Total LLM calls / tokens / cost (USD) | 145 / 464,280 / $0.037627 | 149 / 514,616 / $0.042189 | **55 / 243,021 / $0.017700** |
| Token amplification (vs 1,320 est. corpus tokens) | 351.73x | 389.86x | **184.11x** |

## Honest Residual `T2` Diagnosis

Wave 3 ships as `Refs #14691` (not `Fixes #14691`) because `T2` still failed in this hardened run on two distinct causes outside this PR's safe scope:

1. **Point-fold leg (`goal_resolves_to_one_thing: false`, `shared_count: 0`, 2 unresolved in `doc-03`):**
   - `doc-03` phrased the claim as `"The company's goal is to reach 40 restaurant accounts by December, against a current base of 18 restaurant accounts — a gap of 22 more accounts to close."` (`_possessives` = `frozenset({'companys'})`).
   - Neither `doc-05` (`"The goal of 40 restaurant accounts by December stands unchanged"`) nor `doc-06` (`"Eighteen restaurant accounts are held today, leaving twenty-two outstanding against the target of forty."`) carried `"company's"`.
   - `#5080`'s `_possessives` guard refused both `(doc-03, doc-05)` and `(doc-03, doc-06 pt 2)` as `substituted_content` before Rung 3c adjudication could run; `doc-06 pt 1` then folded onto `doc-05` (`pt_fe15198d...`, `content_hash_hit`) rather than `doc-03`. We deliberately did **not** weaken `#5080`'s possessive guard without an explicit owner ruling.
2. **Entity-delta leg (`entity_delta_zero: false`, `Object +1`):**
   - `doc-04` demoted `"restaurant account pipeline"` during S2 admission (`not_typed, ungrounded_entity`), so `doc-06` created `restaurant account pipeline` (`1a29596e853-353149738c8b`) for the first time. Across Wave 3 runs, `doc-06`'s `Object` delta varied with `doc-04`'s admission output (`+0` in Eval B and `0d116e71`, `+2` in `3904de7d`, `+1` in `aceafd1d` and `a8bba737`).

Across all 4 Wave 3 live runs (`3904de7d`, `0d116e71`, `aceafd1d`, `a8bba737`), `T1`, `T3`, `T4`, and `T5` passed **4/4** (`0` pass-2 LLM calls and `$0.00` pass-2 cost on every run). Intermediate run `0d116e71` scored `5/5 PASS` prior to Round 1 guard hardening when neither stochastic leg fired; intermediate outputs (`3904de7d`, `0d116e71`, `aceafd1d`) were removed and are not committed.

Artifacts: `out/ingest-receipt.json`, `out/readback.json`, `out/t1-t5-score.json`.
Raw event logs (`events*.jsonl`, `events.jsonl.position`) are excluded from git.
