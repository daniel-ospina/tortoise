---
title: "#14691 T1–T5 — clean run at 0d116e71 (Wave 3 T1+T2)"
type: log
domain: platform
doc_status: live
created: 2026-12-20
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, Rung 0 document fingerprint, merge write seam, Rung 3c batched deduplication adjudicator, write-time token amplification
aboutObjects: "#14691, noise-corpus.json, xv14691_wave3_0d116e71"
---

# #14691 T1–T5 — clean run at `0d116e71` (Wave 3 T1+T2)

**Head measured:** `0d116e718ecdaac7e406035bae8b53c25e063edd` (`origin/main` `8ea0334eb4` plus Wave 3: Rung 0 document fingerprint default-ON on public `TortoiseSDK.ingest_knowledge(conversation=...)`, completed `MERGE_ATTACHMENTS` write seam with journaled source attach and `write_links` recording, temporal `"from the start"` + value-anchored/subset multi-value `so`/`and` guard precision, and Rung 3c batched closed-choice deduplication adjudicator). Recorded in `out/ingest-receipt.json` → `git_head`.
**Graph:** `xv14691_wave3_0d116e71` on this lane's ephemeral FalkorDB container (`127.0.0.1:16399/tortoise_test_matrix`, `tools/test_lane.py`), created empty and torn down immediately after scoring. Ambient production credentials were unset.
**Corpus:** `corpus/noise-corpus.json`, 6 documents, 5,280 chars (`1,320.0` estimated tokens at 4 chars/token), ingested twice (pass 1 and pass 2 with distinct `-replay` session IDs).
**Completeness:** 12 of 12 captures landed (`ok: true`); 138 `write_links` entries recorded across the 12 captures (`[40, 13, 29, 12, 30, 8, 1, 1, 1, 1, 1, 1]`).

## Write-time Token Amplification (measured only — no hard cap)

Per owner ruling on `#14691` (2026-12-19), write-time token amplification is measured and reported visibly without imposing a destructive hard token cap:

| Pass | LLM calls | Prompt tokens | Completion tokens | Total tokens | Ratio vs single corpus (1,320 est.) | Cost (USD) | Calls without cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pass 1 | 86 | 252,138 | 18,107 | 270,245 | 204.73x | $0.021558 | 0 |
| Pass 2 | 0 | 0 | 0 | 0 | 0.00x | $0.000000 | 0 |
| **Total** | **86** | **252,138** | **18,107** | **270,245** | **204.73x (avg 102.37x/pass)** | **$0.021558** | **0** |

### Per-Stage Breakdown (Pass 1 + Pass 2)

| Stage | LLM calls | Prompt tokens | Completion tokens | Cost (USD) |
| --- | ---: | ---: | ---: | ---: |
| `s1` | 6 | 13,763 | 1,341 | $0.000582 |
| `s2` | 6 | 80,786 | 15,249 | $0.004796 |
| `s4` | 6 | 101,154 | 777 | $0.008179 |
| `resolve` | 4 | 6,579 | 288 | $0.000931 |
| `dispatch_escalate` | 61 | 48,612 | 152 | $0.006847 |
| `dedup_adjudicate` | 3 | 1,244 | 300 | $0.000223 |
| **Total** | **86** | **252,138** | **18,107** | **$0.021558** |

`dedup_adjudicate` accounted for **3 calls** and **$0.000223** (~1.0% of total run cost), while Rung 0 eliminated all **75 pass-2 LLM calls** seen in Eval B (261,544 tokens saved on pass 2 alone).

## Verdicts (`score_t1_t5.py`)

| # | test | verdict | key numbers |
|---|---|---|---|
| **T1** | duplicate multiplication | **PASS** | pass 1 → `Point 109 · Event 10 · Subject 11 · Object 16 · Source 6`; pass 2 → `Point 149 · Event 16 · Subject 11 · Object 16 · Source 12`. Delta pass 2: `Object +0`, `Subject +0`, `statement +0`, `operators +0`, `Event +6`, `Point +40` (turn events only), `Source +6`. **0 of 38** newly restated pass-2 points (**0.0%**; `38/38` `content_hash_hit`); `same_name_entities_after_both_passes: {}`. |
| **T2** | same fact, two wordings | **PASS** | `doc-06` ingest added `Object +0`, `Subject +0` (`entity_delta_zero: true`), `Event +1`, `Point +9` (`6` turn events, `2` statements, `1` operator), `Source +1`. Goal candidates `doc-03: 1`, `doc-06: 1` (`2` goal statements folded onto `pt_9b977234a44672c7d9ed4eeca338073f256cb65f0b01d81ae06e276a4d31a1`), `doc_06_ids_unresolved_in_doc_03: []`, `goal_resolves_to_one_thing: true`, `shared_count: 1`. `doc-06` stats: `noops: 2`, `merges: 1`, `sources_attached: 1`, `write_links: 8`. |
| **T3** | orphan share | **PASS** | **0 of 36** resolved entities orphaned by write receipt (**0.0%**) and **0 of 36** orphaned by graph readback door (**0.0%**); `majority_are_not_orphans: true`, `every_orphan_explained_in_corpus: true`, `0` unexplained. |
| **T4** | type collapse | **PASS** | flat `Point 149 · Event 16 · Subject 11 · Object 16 · Source 12`; **11** distinct entity kinds (`core:agreement`, `core:goal`, `core:rule`, `core:standard`, `core:workflow`, `core:naturalPerson`, `core:organization`, `core:role`, `core:decision`, `core:occurrence`, `core:sessionCaptured`); 3 `core:decision` Events, 4 Subject roles, 6/6 documents carry a `Source` (12/12 `Sources` with `Points`). |
| **T5** | invented connections | **PASS** | 29 sampled relations (`relation_write` only; `write_links` excluded from T5): 27 verbatim, 2 paraphrase, **0 unsupported**. |

## Eval A → Eval B → Wave 3 (`0d116e71`) Progression

| Metric | Eval A (`clean-53ed465c`) | Eval B (`clean-a3154e51`) | Wave 3 (`clean-0d116e71`) |
| --- | --- | --- | --- |
| **T1** verdict / newly restated pass-2 share | FAIL (31/40, 77.5%) | FAIL (23/37, 62.2%) | **PASS (0/38, 0.0%)** |
| **T2** verdict / `doc-06` entity delta / unresolved goal IDs | FAIL (`Object +1`, 1 unresolved) | FAIL (`Object +0`, `Subject +0`, 2 unresolved) | **PASS (`Object +0`, `Subject +0`, 0 unresolved)** |
| **T3** verdict / write-receipt orphans / door orphans | FAIL (25/49, 51.0% / 3/49, 6.1%) | **PASS (0/44, 0.0% / 0/44, 0.0%)** | **PASS (0/36, 0.0% / 0/36, 0.0%)** |
| **T4** verdict | PASS | PASS | **PASS** |
| **T5** verdict (sampled / unsupported) | PASS (53 / 0) | PASS (42 / 0) | **PASS (29 / 0)** |
| Pass-2 LLM calls / tokens / cost | 72 / 234,810 / $0.018353 | 75 / 261,544 / $0.020791 | **0 / 0 / $0.000000** |
| Total LLM calls / tokens / cost (USD) | 145 / 464,280 / $0.037627 | 149 / 514,616 / $0.042189 | **86 / 270,245 / $0.021558** |
| Token amplification (vs 1,320 est. corpus tokens) | 351.73x | 389.86x | **204.73x** |

Note: An intermediate Eval C run at `3904de7d` (cost `$0.023203`, 4/5 PASS: `T1`/`T3`/`T4`/`T5` PASS, `T2` FAIL) surfaced the missing `allow_value_subset` branch in `_so_and_ok`, fixed in `0d116e71`. That intermediate output directory was removed and not committed.

Artifacts: `out/ingest-receipt.json`, `out/readback.json`, `out/t1-t5-score.json`.
Raw event logs (`events*.jsonl`, `events.jsonl.position`) are excluded from git.
