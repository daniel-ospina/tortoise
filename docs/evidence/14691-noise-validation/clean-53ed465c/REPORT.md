---
title: "#14691 T1–T5 — clean run at 53ed465c"
type: log
domain: platform
doc_status: live
created: 2026-12-18
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, claim/Point dedup admission test
aboutObjects: "#14691, noise-corpus.json, xv14691_pr4_r1"
---

# #14691 T1–T5 — clean run at `53ed465c`

**Head measured:** `53ed465c12b234c0e964b62f98b682da5e9ee47e` (`origin/main` plus this PR's
extractor/admission changes). The head is recorded inside `out/ingest-receipt.json` → `git_head`.
**Graph:** `xv14691_pr4_r1` on this lane's own ephemeral FalkorDB container
(`TORTOISE_DB_URI=docker://:@127.0.0.1:16390/tortoise_test_matrix`, `tools/test_lane.py`), created
empty for the run and torn down immediately afterwards — never the shared 6379 instance, never the
dogfood/production tenant. Ambient production credentials were unset for the run.
**Corpus:** `corpus/noise-corpus.json`, 6 documents, 5,280 chars, ingested twice (pass 1, pass 2 with
distinct `-replay` session ids).
**Completeness:** 12 of 12 captures landed (`ok: true`); 0 retries, 0 truncated, 0 failed captures.
**Tokens/cost:** pass 1 — 73 calls, 211,877 prompt + 17,593 completion, **$0.019274**;
pass 2 — 72 calls, 217,224 prompt + 17,586 completion, **$0.018353**; total **145 calls,
$0.037627**, `calls_without_cost: 0` on both passes.

## Verdicts (`score_t1_t5.py`)

| # | test | verdict | key numbers |
|---|---|---|---|
| **T1** | duplicate multiplication | **FAIL** | pass 1 → `Point 100 · Event 11 · Subject 10 · Object 16 · Source 6`; pass 2 → `Point 181 · Event 22 · Subject 10 · Object 17 · Source 12`. Point `+81`, Object `+1`, Subject `+0`; **31 of 40** restated pass-2 point rows (77.5 %) re-state a pass-1 Point; 25 `content_hash_hit`, 15 `new`. |
| **T2** | same fact, two wordings | **FAIL** | doc-06 ingest added `Object +1`, `Event +1`, `Point +9`, `Source +1`; goal candidates `doc-03: 1`, `doc-06: 1`, **shared: 0**. |
| **T3** | orphan share | **FAIL** | 25 of 49 resolved entities orphaned (51.0 %); majority clause fails and 14 orphan names are below the 0.80 naming/traceability band. |
| **T4** | type collapse | **PASS** | flat `Point 181 · Event 22 · Subject 10 · Object 17 · Source 12`; 13 distinct entity kinds; `core:decision` entities present, 4 Subject roles, 6/6 documents carry a Source. |
| **T5** | invented connections | **PASS** | 53 sampled relations: 45 verbatim, 8 paraphrase, 0 unsupported. |

Artifacts: `out/ingest-receipt.json`, `out/readback.json`, `out/t1-t5-score.json`.
Raw event logs (`events*.jsonl`) are gitignored and not part of this bundle.
