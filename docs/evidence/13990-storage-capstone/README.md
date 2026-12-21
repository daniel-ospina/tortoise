---
title: "#13990 — Storage capstone C1–C12 scripted E2E acceptance (solo + team)"
type: evidence
domain: platform
doc_status: live
created: 2026-12-20
subjects.team: epistemic-team
aboutSubjects: working-set residency, projection eviction, record lexical leg, traversal hydration, capacity notices, storage cost
aboutObjects: "#13990, #13989, #13082, #14000, #13998, #14015, #12186, product/pricing.json"
---

# `#13990` — storage capstone acceptance (C1–C12, solo + team)

**Run:** `uv run python tools/capstone_13990_verify.py --profile lane --out docs/evidence/13990-storage-capstone/measurement.json`
**Measured:** 2026-12-20T23:04:20Z on throwaway FalkorDB (`falkordb/falkordb-server:v4.20.6`) + throwaway Postgres (`pgvector/pgvector:pg16`), never production (`measurement.json.git_head` `e7a1f52` was the base `main` commit before this PR's commit was created). Machine-readable artifact: [`measurement.json`](./measurement.json).

## Verdict (lane profile — 10× configured per-graph allowance)

| Criterion | solo | team |
|---|---|---|
| C1 — no capacity refusals | **PASS** | **PASS** |
| C2 — bounded residency, unbounded truth, recall floor | **PASS** | **PASS** |
| C3 — usage-recency eviction | **PASS** | **PASS** |
| C4 — class booster is not absolute | **PASS** | **PASS** |
| C5 — partiality names keyword vs connectivity | **PASS** | **PASS** |
| C6 — 80 % / 100 % threshold notices | **PASS** | **PASS** |
| C7 — working-set allowance from measurement | **PASS** | **PASS** |
| C8 — per-graph allowance configuration | **PASS** | **PASS** |
| C9 — keyword tokenisation / BM25 / evicted-term search | **PASS** | **PASS** |
| C10 — hub eviction safety | **PASS** | **PASS** |
| C11 — traversal miss hydration | **PASS** | **PASS** |
| C12 — cost claim | **PASS** | **PASS** |

This PR ships the C1–C12 harness, deterministic pytest suite, and lane-profile evidence (`tier_scale_executed: false`); issue `#13990` remains **OPEN** until a literal `--profile tier` (`750 MB solo / 6 GB team`) execution completes.

**Preregistered before the measurement** (stored in `measurement.json.preregistration`): C2 recall@3 margin **≤ 5.0 pp** vs the complete-graph arm on the same population and query set; C2 working-set band **≤ 153 MB**, headroom target **~102 MB** (owner ruling 2026-12-18 on `#13990`). The 5.0 pp margin is justified by M2's ≤ 1.0 pp reproducibility spread and M3's measured ±1.33 pp scorer error; the observed no-fault-in drop (88.3 → 46.0 %, 42.3 pp) is far outside it.

## Scale disclosure (not silent)

The committed artifact was produced with `--profile lane`, i.e. **configured per-graph allowances 4 MB (solo) / 8 MB (team)** via the C8 per-graph-configuration seam, and a **10×** corpus against each configured allowance (40.00 MB / 80.00 MB). `measurement.json.scale.tier_scale_executed` is **`false`**.

The published tier allowances from `product/pricing.json` are **75 / 100 / 600 MB** (`solo / pro / team`), and the same harness supports `--profile tier` for literal tier allowances and 10× tier corpora (750 MB / 6 GB). That run is not executed here: the guarded Cypher write door measures ~1.5 MB/s on this box (`cypher_guard` scans the inlined statement text), making the 6 GB team corpus ~1 hour. The lane-profile run still proves zero refusals at 10× a configured per-graph allowance, bounded residency, record truth, and all counters; it is **not** reported as a literal tier-scale execution.

## Measured numbers

### C1 — no write refused by capacity (normal doors)

| leg | configured allowance | corpus written | measured text bytes | nodes | record rows | capacity refusals |
|---|---:|---:|---:|---:|---:|---:|
| solo | 4.0 MB | 10.0× | 40,000,038 | 401 | 401 | **0** |
| team | 8.0 MB | 10.0× | 80,000,038 | 801 | 801 | **0** |

### C2 — bounded residency, unbounded truth, recall floor

| leg | max / final graph MB | record holds | evicted nodes | record-restore sample | recall@3 complete | recall@3 windowed + fault-in | recall@3 fault-in disabled | resident share | Δ vs complete |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| solo | 5.0 / 1.0 | 401 / 401 (100 %) | 394 | 5/5 restored, evicted ids returned | 100.0 % | **100.0 %** | **42.0 %** | 42.0 % | 0.0 pp |
| team | 12.0 / 10.0 | 801 / 801 (100 %) | 710 | 5/5 restored, evicted ids returned | 100.0 % | **100.0 %** | **39.0 %** | 39.0 % | 0.0 pp |

- Both legs are inside the **≤ 153 MB** band and the **published tier allowance** (5 ≤ 75 MB, 12 ≤ 600 MB).
- **Fault-in path, per leg:** keyword search is served first by the **Postgres record lexical leg** (`TORTOISE_RECORD_TEXT_LEG=1`, `TORTOISE_RECORD_LEXICAL_ENGINE=tsvector`; `#14000`/`#15597`). The dense pgvector leg was not exercised (embedder off / keyword-only); hydrate-on-miss (`TORTOISE_CACHE_REHYDRATE=1`) is separately armed for traversal/seed misses (C11). The fault-in recall queries returned 100 % with **no graph hydration** (`resident_count_after_fault_in` stays 42 / 78).
- **Counter-test:** with the record text leg disabled on the same windowed population, recall drops to the resident share (42.0 % / 39.0 %), `found_deep_of_demoted_when_disabled = 0` on both legs, and the degradation reproduces. The test is not void.
- Preregistered margin met: 100.0 % vs 100.0 % = **0.0 pp ≤ 5.0 pp**.

### C3 — usage-recency eviction (not creation recency)

| leg | main (old searched A vs newer unsearched) | counter-test (A created last unsearched, older B searched) |
|---|---|---|
| solo | A survived; newer unsearched left; 1 removed | B survived; A left; 1 removed |
| team | A survived; newer unsearched left; 1 removed | B survived; A left; 1 removed |

### C4 — class booster at equal recency, not absolute

| leg | equal-recency (Point vs Object/Subject/Source) | counter-test (cold Object vs fresher Point) |
|---|---|---|
| solo | Point evicted; Object, Subject, **Source** survived; scores Point 0.01263 vs Source 0.03789 vs Subject/Object 0.07577 (heat 0.00263, boosters 1.0 / 3.0) | fresher Point outranked cold Object; Object evicted; Point survived |
| team | same: Point evicted; Object, Subject, Source survived | same: more-recent Point survived; cold Object evicted |

### C5 — specific partiality declaration in one response

Both legs: one composite response carries the **actual product** declarations for the same query, with distinct legs and distinct fields:

- keyword: `_tortoise_fts_query(..., read_status_out=..., leg_trace=...)` returns `{residency: "not-hot", status: "degraded", retrieval: "keyword_only"}` with FTS `empty_results` and no keyword row;
- connectivity: `_get_confidence(kw_id, require_calibration=False)` returns `{confidence: null, degraded: "insufficient_graph", residency: "not-hot", ...}` for the record-resident claim absent from the graph.

The `partial` booleans are derived from those actual product responses (never passed in), and the two legs are named `keyword/fts` vs `ep-confidence`. Record leg also finds the evicted-but-record-resident term (`record_leg_finds_evicted_term = true`), satisfying C9.3.

### C6 — 80 % and 100 % threshold notices

Both legs: golden fixtures match for subject/text/HTML (80 and 100), vocabulary guard passes, public docs page exists at the canonical URL with `#storage`, 14 simulated days produce **exactly 1** 80 % send and **exactly 1** 100 % send, and an unreadable gauge sends **0** (fail-closed). Gauge source: `quota.resolve_org_limits` + `allowance_gate.read_dimension`.

### C7 — allowance is a measured working-set budget

- M5 measured windows: **solo 77 MB, pro 102 MB, team 615 MB** (`docs/evidence/14015-m5-miss-rate/measurement.json`); M5 artifact generated 2026-12-18T22:34:55Z before Option B pricing landed at 22:35Z, after which `product/pricing.json` publishes owner-confirmed **75 / 100 / 600 MB**. No downward re-derivation for margin.
- Arming fixture (`docs/evidence/13989-eviction-arming/measurement.json`): cap 20 MB, org sum 68 MB, 29 → 23 MB shrunk, 6 MB freed.
- M2 (`docs/evidence/12186-m2-windowed-quality/measurement.json`): solo Object recall@3 0.8833 complete vs 0.46 at `tail@0.5` (source of the 42.3 pp degradation quoted in C2).

### C8 — per-graph allowance configuration

Both legs: one account resolves two different limits (`graph-a = 2 MB`, `graph-b = 5 MB`); both admit under their own allowance, `graph-a` refuses 3.5 MB while `graph-b` admits it. Pricing remains account-scoped (`#11758`); per-graph is a configuration seam, not a price unit.

### C9 — keyword search

| check | measured |
|---|---|
| `#8933` identifier fixture on live throwaway Postgres tsvector | **5 / 5** |
| BM25 constant-term recall@3 (M3 artifact) | shipped 0.7133 vs Postgres BM25 0.7267 = **+1.33 pts** (McNemar p = 0.34375) — within ±1.33 pts |
| tokenisation recovery (M3 artifact) | **+25.0 pts** (0.7133 → 0.9633 when `_`-preserving runs added) |
| `pg_search` posture in throwaway Postgres | extension absent → **declared** `pg_search_unavailable_fallback_tsvector` (never silent) |
| evicted-but-record-resident term | found via record leg (C5) |

### C10 — hub eviction safety

Both legs: the evicted Object hub resolved from the record (`_recall_subgraph(hub)` → `residency: faulted-in`, `servedFrom: record`, `fallbackReason: record-not-resident`). With the hub/neighbour evicted from the graph, a traversal from the surviving seed without hydration returns the short chain (seed only), and the actual product connectivity read `_get_confidence(seed, require_calibration=False)` declares the gap with `degraded: truncated_boundary`. No silent amputation.

### C11 — traversal miss hydration

| leg | first traversal | second traversal | fan-out bound | write-back to record | hydration-off counter-test |
|---|---|---|---|---|---|
| solo | hydrated, complete closure (3 nodes, 3 edges), 0.2672 s | hit, no hydrate, 0.0410 s (**6.52×**) | bound 2 → 3 nodes, truncation declared | **none**: point rows 12, relation rows 179, journal lines 26 before **and** after the hydration pass | short chain (seed only, `faulted-in`) + product `_get_confidence` gap (`degraded: insufficient_graph`, `residency: not-hot`) |
| team | hydrated, complete closure (3 nodes, 3 edges), 0.2584 s | hit, no hydrate, 0.0387 s (**6.67×**) | bound 2 → 3 nodes, truncation declared | **none**: point rows 12, relation rows 179, journal lines 26 before **and** after | short chain (seed only, `faulted-in`) + product gap (`insufficient_graph`, `not-hot`) |

### C12 — cost claim

`product/pricing.json` (owner-confirmed 2026-12-18) prices `graph_storage` at **$100.00/GB-mo** vs `postgres_storage` at **$0.50/GB-mo** (**200×**). Model: before `#14000` the searchable text corpus is resident in the graph; after `#14000` the record holds 100 % and the graph holds the resident working set.

| leg | corpus text bytes | resident text bytes | resident share | before $/month | after $/month | saved |
|---|---:|---:|---:|---:|---:|---:|
| solo | 40,000,038 | 600,038 | 1.50 % | $4.000004 | $0.080004 | **98.00 %** |
| team | 80,000,038 | 9,000,038 | 11.25 % | $8.000004 | $0.940004 | **88.25 %** |

Cost per GB of searchable text: graph-complete **$100.00/GB-mo**, record **$0.50/GB-mo**.

## Contradictions found and resolution

1. **C12 rate quote vs live artifact.** Issue `#13990` quotes `graph_storage $85.00/GB-mo` vs `postgres_storage $0.30/GB-mo` (283×). `product/pricing.json` (owner-confirmed 2026-12-18) now publishes **$100.00** vs **$0.50** (200×). The artifact quotes the live artifact and flags the issue text as stale; the artifact was not edited.
2. **C2 153 MB band vs Option B tier allowances.** 153 MB was the pre-Option-B pro hard stop (102×1.5). Option B publishes solo 75 / pro 100 / team 600 MB (stops 112.5/150/900). Both legs stay under 153 MB and under their published tier allowances.
3. **C8 per-graph config vs `#11758` per-account scope.** Per-graph configuration is a builder/gate seam only; the published price remains per-account and adds no per-graph price unit.

## Research mandate — what was read

Internal:

- `docs/ONTOLOGY.md` (core types, §2 state-centric model, §4.6 Source, §8)
- `docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 / §8 / §15
- `docs/architecture/SEARCH-ARCHITECTURE.md` §7 / §9 / §9.1 / §9.2
- `product/pricing.json`
- `docs/evidence/12186-m2-windowed-quality/`
- `docs/research/2026-11-13-12298-m3-fts-leg/` (artifact + repeat + brief)
- `docs/evidence/13989-eviction-arming/`
- `docs/evidence/14000-postgres-keyword-cost/`
- `docs/evidence/14015-m5-miss-rate/`

External (RUNG 3 `web_fetch`; no rung-1/2 MCP search configured in this shell):

- PostgreSQL 16 §12.9 *Preferred Index Types for Text Search* — GIN is the preferred inverted index over `tsvector`: <https://www.postgresql.org/docs/16/textsearch-indexes.html>
- ParadeDB README — BM25 scoring and pgvector compatibility inside Postgres: <https://raw.githubusercontent.com/paradedb/paradedb/main/README.md>
- pgvector README — Postgres vector similarity search for the record dense leg: <https://raw.githubusercontent.com/pgvector/pgvector/master/README.md>
- **Failed URLs:** `https://docs.paradedb.com/index/advanced/bm25`, `https://docs.paradedb.com/index/overview`, `https://docs.paradedb.com/index/advanced` all returned HTTP 404; the GitHub README was used as the primary source instead.

## Reproduce

```bash
# full lane-profile E2E (starts/removes throwaway Docker containers)
uv run python tools/capstone_13990_verify.py --profile lane \
    --out docs/evidence/13990-storage-capstone/measurement.json

# literal tier allowances (750 MB solo / 6 GB team corpora; ~1 hour team)
uv run python tools/capstone_13990_verify.py --profile tier

# deterministic pytest suite
TORTOISE_TEST_CARVE_OUT=1 uv run pytest \
    tests/test_13990_storage_capstone.py \
    tests/test_entry_point_python_guard.py \
    tests/test_13998_capacity_notice.py
```

The pytest live E2E test runs the same script at a 2 MB configured allowance under throwaway Docker containers (or explicit loopback-only `TORTOISE_CAPSTONE_DB_URI` / `TORTOISE_CAPSTONE_RECORD_DSN`), and skips when neither those loopback stores nor the local pinned Docker images are available.
