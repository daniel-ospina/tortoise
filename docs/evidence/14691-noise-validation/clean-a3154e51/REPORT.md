---
title: "#14691 T1–T5 — clean run at a3154e51 (Wave 2 PR-B)"
type: log
domain: platform
doc_status: live
created: 2026-12-20
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, Event provenance links, write_links receipt, write-time token amplification
aboutObjects: "#14691, noise-corpus.json, xv14691_wave2_prb"
---

# #14691 T1–T5 — clean run at `a3154e51` (Wave 2 PR-B)

**Head measured:** `a3154e51d54fbaf505af778e62da9cee559a01ea` (`origin/main` `e248435851` plus Wave 2 PR-B additive `(Source)-[:references]->(Event)` provenance, `write_links` receipt surface, and write-time token amplification reporting). Recorded in `out/ingest-receipt.json` → `git_head`.
**Graph:** `xv14691_wave2_prb` on this lane's ephemeral FalkorDB container (`127.0.0.1:16399/tortoise_test_matrix`, `tools/test_lane.py`), created empty and torn down immediately after scoring. Ambient production credentials were unset.
**Corpus:** `corpus/noise-corpus.json`, 6 documents, 5,280 chars (`1,320.0` estimated tokens at 4 chars/token), ingested twice (pass 1 and pass 2 with distinct `-replay` session IDs).
**Completeness:** 12 of 12 captures landed (`ok: true`); 203 `write_links` entries recorded across the 12 captures (`[22, 9, 9, 26, 27, 19, 31, 6, 11, 6, 29, 8]`).

## Write-time Token Amplification (measured only — no hard cap)

Per owner ruling on `#14691` (2026-12-19), write-time token amplification is measured and reported visibly without imposing a destructive hard token cap:

| Pass | LLM calls | Prompt tokens | Completion tokens | Total tokens | Ratio vs single corpus (1,320 est.) | Cost (USD) | Calls without cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pass 1 | 74 | 235,755 | 17,317 | 253,072 | 191.72x | $0.021398 | 0 |
| Pass 2 | 75 | 242,507 | 19,037 | 261,544 | 198.14x | $0.020791 | 0 |
| **Total** | **149** | **478,262** | **36,354** | **514,616** | **389.86x (avg 194.93x/pass)** | **$0.042189** | **0** |

## Verdicts (`score_t1_t5.py`)

| # | test | verdict | key numbers |
|---|---|---|---|
| **T1** | duplicate multiplication | **FAIL** | pass 1 → `Point 100 · Event 10 · Subject 10 · Object 15 · Source 6`; pass 2 → `Point 193 · Event 19 · Subject 11 · Object 18 · Source 12`. Delta pass 2: `Point +93` (`40` turn events, `33` statements, `20` operators), `Event +9`, `Object +3`, `Subject +1`, `Source +6`. **23 of 37** restated pass-2 point rows (62.2%) re-state a pass-1 Point (`23 new`, `14 content_hash_hit`). |
| **T2** | same fact, two wordings | **FAIL** | `doc-06` ingest added `Object +0`, `Subject +0` (`entity_delta_zero: true`), `Event +1`, `Point +16` (`6` turn events, `7` statements, `3` operators), `Source +1`. Goal candidates `doc-03: 1`, `doc-06: 2`, **shared: 0** (numeric `40 / 18 / 22` vs spelled-out `forty / eighteen / twenty-two`). |
| **T3** | orphan share | **PASS** | **0 of 44** resolved entities orphaned by write receipt (**0.0%**) and **0 of 44** orphaned by graph readback door (**0.0%**); `majority_are_not_orphans: true`, `every_orphan_explained_in_corpus: true`, `0` unexplained. |
| **T4** | type collapse | **PASS** | flat `Point 193 · Event 19 · Subject 11 · Object 18 · Source 12`; **11** distinct entity kinds (`core:agreement`, `core:goal`, `core:rule`, `core:standard`, `core:workflow`, `core:naturalPerson`, `core:organization`, `core:role`, `core:decision`, `core:occurrence`, `core:sessionCaptured`); 5 `core:decision` Events, 4 Subject roles, 6/6 documents carry a `Source` (12/12 `Sources` with `Points`). |
| **T5** | invented connections | **PASS** | 42 sampled relations (`relation_write` only; `write_links` excluded from T5): 40 verbatim, 2 paraphrase, 0 unsupported. |

## Delta vs Eval A (`clean-53ed465c`)

| Metric | Eval A (`53ed465c`) | Eval B (`a3154e51`) | Change |
| --- | --- | --- | --- |
| **T1** verdict / restated pass-2 share | FAIL (31/40, 77.5%) | FAIL (23/37, 62.2%) | -15.3 pp restated share; still FAIL |
| **T2** `doc-06` entity delta / shared goal IDs | FAIL (`Object +1`, shared 0) | FAIL (`Object +0`, `Subject +0`, shared 0) | `entity_delta_zero` now `true`; numeric-vs-word goal merge still open |
| **T3** orphans by write receipt | FAIL (25/49, 51.0%) | **PASS (0/44, 0.0%)** | **-25 orphans (-51.0 pp)** |
| **T3** orphans by graph readback door | 3/49 (6.1%) | **0/44 (0.0%)** | **-3 orphans (-6.1 pp)** |
| **T4** verdict | PASS | PASS | unchanged |
| **T5** verdict (sampled / unsupported) | PASS (53 / 0) | PASS (42 / 0) | unchanged (0 unsupported) |
| Cost (USD) | $0.037627 (145 calls) | $0.042189 (149 calls) | +$0.004562 (within $50 cap) |

Artifacts: `out/ingest-receipt.json`, `out/readback.json`, `out/t1-t5-score.json`.
Raw event logs (`events*.jsonl`, `events.jsonl.position`) are excluded from git.
