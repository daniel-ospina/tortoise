---
title: "#14911 — the layered synthetic eval set: mechanism conformance, measured"
type: evidence
domain: platform
doc_status: live
created: 2026-11-30
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, epistemic belief layer, mechanism conformance
aboutObjects: "#14911, #14910, ingest_knowledge (retired forward from mine_knowledge_from_session), graph_overview, search_knowledge, explore_connections, docs/evidence/14911-layered-eval/out/scores.json"
ownedBy: epistemic-team
---

# #14911 — the layered synthetic eval set

A **mechanism-conformance** instrument: does the write path do what the design
(`#14910`) says — connections found, aliases merged, NAND caught, NOOP quiet, EP ordered by
evidence — **before** anyone asks whether that helps an external benchmark.

It is not a memory-quality benchmark. There is no LongMemEval scoring here, no LLM judge, and no
answer-quality grading: every verdict is a rule over numbers read back **through the product's own
doors**.

- **What it measured, and what it found:** [`REPORT.md`](REPORT.md) — the recorded run, the 42
  pre-registered verdicts (36 per-tier over 13 tiers × 2 profiles, plus precision, cost, tokens and
  three JEV rows emitted as UNMEASURED), the five findings, and the gaps.
- **The thresholds, fixed before the run:** [`PREREGISTRATION.md`](PREREGISTRATION.md), also posted
  on the issue before the first execution.
- **The corpus:** [`corpus/corpus.json`](corpus/corpus.json) — 13 tiers, each document carrying its
  declared ground truth — and [`corpus/packs.json`](corpus/packs.json), the two pack profiles the
  same corpus is run under.

## The shape

| piece | what it does |
|---|---|
| `corpus/corpus.json` | 13 tiers × declared ground truth: entities + legal surface forms, relations by **family**, alias groups, the two `login`s that must stay distinct, the shared module that must not, NAND pairs, paraphrase hard negatives, NOOP/ENRICH invariance specs, the EP-ordering probe, the minutiae that must not become nodes |
| `corpus/packs.json` | the two profiles: `core` (the graph's pack set pinned to the explicit EMPTY set) and `product-strategy` (that pack `active`). Same text both runs, so the pack declaration is the only variable |
| `run_tiers.py` | one fresh graph per (profile, tier), emptiness proven before the first write, writes via `ingest_knowledge` (the door `mine_knowledge_from_session` was retired forward into, #15842 — the recorded run below predates the rename and used the old spelling), reads via `graph_overview` / `search_knowledge` / `get_entity` / `explore_connections` / `list_knowledge` |
| `score_tiers.py` | pure function of the committed artifacts — no graph, no network, no model call — plus ONE pack-catalog read (`declared_constraints()`) for the class-(d) credit, which resolves `TORTOISE_PACKS_DIR` first, so a scorer host with a custom pack dir can credit a different declared set than the committed corpus does |
| `out/` | the recorded run — 26 tier artifacts + `scores.json` + `run.log` |

## Run it

```bash
# 1. a private lane container — never the shared 6379 instance, never live-v5
eval "$(uv run python tools/test_lane.py uri)"

cd docs/evidence/14911-layered-eval

# 2. the run (DEEPSEEK_API_KEY in the environment; this script reads no credential store)
DEEPSEEK_API_KEY=… ./run.sh run_tiers.py

# 3. the score — no key, no graph, no network
TORTOISE_DB_URI="docker://:@127.0.0.1:PORT/x" ./run.sh score_tiers.py

# 4. the bundle's own claims, pinned
TORTOISE_TEST_CARVE_OUT=1 uv run pytest tests/test_14911_layered_eval.py -v
```

`run.sh` needs `TORTOISE_DB_URI`; `score_tiers.py` needs the variable set but never reaches the
database (it is required only because `run.sh` refuses to guess a target). A single tier:

```bash
./run.sh run_tiers.py --profile product-strategy --only T-nand
```

### Isolation, in the code rather than in the operator's care

- Every graph this runner writes is named `t14911_<profile>_<tier>` and the prefix is asserted in
  `graph_name()` — the only target ever handed to the SDK.
- `refusable_uri()` refuses a `TORTOISE_DB_URI` whose own graph is `live-v5`.
  ⛔ It does **not** apply the prefix rule to the URI: a private lane's URI legitimately ends in
  `tortoise_test_matrix` and the per-tier graph is passed as a verbatim `graph_name=` override.
  Applying the prefix there would refuse every correct lane.
- A tier refuses to run on a graph that already holds content (`refuse_if_not_fresh`), so a second
  run of a tier cannot silently measure the first run's residue.

## Reading the numbers

- `relation_recall` is **directional** — the pre-registered metric. A miss is accompanied by
  `relation_recall_orientation_agnostic` and `relation_reversed`, because "the arrow is backwards" is
  a different defect from "the edge is missing" and this run found both.
- `alias_merge_accuracy` requires **every** declared surface form to resolve *and* one entity. The
  companion `alias_surface_form_coverage` says which leg failed.
- `over_merge_count` is a **hard gate**, and its verdict is `UNMEASURED` when either side of a
  must-stay-distinct pair fails to resolve: a guard that never ran is not a guard that held.
- `UNMEASURED` is a third outcome beside PASS and FAIL, used wherever a metric could not be computed
  (a door that cannot enumerate, a credential that does not resolve, a model that is not installed).
  It is never counted as a pass.
