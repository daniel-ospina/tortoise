---
title: "Capacity and limits — measured, per deployment mode"
type: reference
domain: platform
doc_status: live
created: 2026-10-13
updated: 2026-12-18
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutSubjects: tortoise capacity and scaling characteristics
aboutObjects: README.md, website/self-hosted.html, benchmarks/, tortoise/capacity limits
---

# Capacity and limits

**Two rules decide what appears on this page.**

1. A number appears only if it was **measured** or enforced in code, and each
   row names the committed artifact or module it comes from.
2. A dimension with no measurement is listed **by name** as unmeasured — never
   estimated or extrapolated.

This page covers the capacity dimensions teams ask about most — write
concurrency, request rate limits, graph size, retrieval latency, storage
footprint, and belief-propagation cost — in that order.

## 1. Pick the deployment mode first

The three modes have materially different ceilings. Every limit below is per
mode.

| Mode | How it runs | Concurrent writers |
|---|---|---|
| **Embedded** (`TORTOISE_DB_PATH`) | One process, local FalkorDBLite file. **Evaluation only.** | None — single-writer by contract |
| **Self-hosted** (`TORTOISE_DB_URI`, docker compose) | Daemon plus a FalkorDB sidecar (AOF, named volume) | Verified (see §2) |
| **Hosted** (managed) | Shared service, one graph per team, per-plan caps | Per-org caps and per-key rate limits |

Embedded is for local evaluation and single-process runs, not multi-writer
deployments. Source: `README.md` (Self-host configuration),
`website/self-hosted.html`.

## 2. Write concurrency

| Dimension | Measured value | Source |
|---|---|---|
| Embedded concurrent writers | **0** — concurrent writers on one embedded file lose data | `README.md`, `website/self-hosted.html`, `tests/test_embedded_concurrency.py` |
| Self-hosted (docker/`bolt://`) concurrent writers | **5 writer processes on one graph, no lost writes** | `tests/test_embedded_concurrency.py` |
| Hosted concurrent writers | Not published | Unmeasured — see §8 |

The self-hosted figure is verified against a live FalkorDB sidecar: five
concurrent subprocesses each write ten Points to one graph and all fifty land
with no duplicates and no losses. Read that as a **verified floor, not a
ceiling**: the honest statement is "integration-tested to 5 concurrent writers"
and not a hard upper bound.

For embedded, the single-writer contract routes concurrent writes to the Docker
path; single-writer-plus-many-readers works on embedded, while concurrent
writers on one embedded file lose data.

## 3. Request rate limits

| Surface | Limit | Source |
|---|---|---|
| Hosted REST and MCP, per API key | **100 req/min** | `tortoise/hosted_api.py` |
| Hosted `POST /v1/sessions/commit`, per key | **300 req/min**, on its own bucket | `tortoise/hosted_api.py` |
| Hosted `POST /v1/sessions/commit` **and** `POST /v1/sessions`, **per team (org)**, per process | **10 MiB of writes per rolling 60 s, one shared window** (`TORTOISE_COMMIT_INGEST_BYTES_PER_MIN`) — each request is charged `max(payload bytes, declared write chain × 1024)`; over the allowance returns `429` + `Retry-After` (`detail.code = ingest_rate_limited`). A single request larger than the allowance is admitted once while the window is empty (up to the 16 MiB capture body cap) | `tortoise/quota.py` (`commit_ingest_admit`) |
| Hosted, unauthenticated or malformed key | **100 req/min per client IP** | `tortoise/hosted_api.py` |
| Self-hosted daemon | **100 req/min** (`TORTOISE_RATE_LIMIT`) — per API key when presented, otherwise per client IP | `tortoise/selfhost.py`, `README.md` |
| Rate-limit bucket store (hosted) | **10,000 buckets** per process (`MAX_BUCKETS`) | `tortoise/hosted_api.py` |
| Ingest-budget store | **10,000 team buckets** per process + one shared overflow bucket | `tortoise/quota.py` |

The commit endpoint gets its own 300 req/min bucket so catch-up commits after
offline capture neither consume nor are consumed by the 100 req/min general
budget.

The team-level ingest budget in `tortoise/quota.py` covers **both** session
write lanes (`POST /v1/sessions` and `POST /v1/sessions/commit`) in one rolling
60-second byte window. It is a transient `429` throttle with `Retry-After`, not
a hard cap. Bucket state is per process (`Dockerfile.hosted` runs a single
`uvicorn` worker).

Per-IP rate-limit buckets key IPv6 clients by their **`/64` network** (default,
configurable via `TORTOISE_IP_BUCKET_IPV6_PREFIX`) and map IPv4-mapped IPv6
addresses to plain IPv4, with a 10,000-bucket store cap plus a fail-closed
shared overflow bucket.

**Convert requests to tool calls before sizing:** one MCP tool call can emit
roughly 5–10 SSE requests, so the default 100 req/min is closer to **10–20 tool
calls/min** per key in practice.

## 4. Graph size (hosted node cap)

| Plan | `max_graph_nodes` | Source |
|---|---|---|
| anon | **1,000** | `product/pricing.json` |
| free | **10,000** | `product/pricing.json` |
| solo | **25,000** | `product/pricing.json` |
| pro | **100,000** | `product/pricing.json` |
| team | **600,000** | `product/pricing.json` |

This is an enforced cap: the plan's `max_graph_nodes` is applied as the
organization's `max_points`, and a write that would exceed it returns `402`
(`tortoise/quota.py`, `tortoise/hosted_api.py`).

Two properties of the cap:

- **It counts graph nodes, not episodes.** The count covers Points without
  `is_episodic=true` plus `Object`, `Subject`, and `Event` nodes. Episodic
  Points (`is_episodic=true`) are excluded, while a missing flag counts as
  non-episodic (fail-closed).
- **It does not count relationships.** Edge density grows resident memory
  independently of the node cap (see §6 for per-edge sizes).

Self-hosted and embedded deployments have **no node cap applied** — the bound
is your host's FalkorDB sizing.

### A held cap is not a defect — one tenant is refused on purpose

⚠️ **Before clearing a 402 from this cap, read this.** At least one org is
**deliberately held at its cap** by owner ruling: the nodes
`count_org_usage(org_id, "points")` counts are the *old* extractor's output, and
headroom would only accumulate more of it. The refusal is the correct state, not
an outage to remediate.

**OVERRIDES:** the default engineering reflex to treat a 402 refusal as a bug and
clear it — a `max_points` override, a refill of the capped graph, or "unblocking"
the tenant — is refused (owner ruling 2026-10-27). Three properties bind whoever
meets the refusal:

- **It is a stock, not a flow — so the refusal is terminal.** A rate limit
  answers `429` with a `Retry-After` and clears on its own (§3). This cap answers
  `402` — `count + est > max_points` in
  `tortoise/hosted_api.py::_capture_session_impl` — and the counted set only
  grows, so backoff is not a remedy and a retry cannot succeed. The two must not
  share a retry branch: a client that backs off on this 402 retries forever.
- **The capped graph stays, on the ruling's own terms.** It is the only sample of
  what the *old* extractor produced. The owner's 2026-11-02 amendment permits
  removing that one graph **only** after a count-verified export to durable local
  storage, and with a journalled delete; no journalled whole-graph delete path
  exists yet, so the graph stays. What the amendment leaves unchanged is the
  prohibition: no `max_points` override, no backfill of the old graph, and no
  reading of its 402 as a defect.
- **An override is reachable, and that is why it is refused.** The field is not
  out of an operator's hands: a stored `max_points` override column exists and
  is honoured *with precedence over* `graph_size_cap`, and
  `tortoise/sdk.py::org_update` accepts the field. The sanctioned lever is the
  **plan** — `tortoise/billing.py::apply_limits` sets the cap from the tier,
  `max_points := tier_limits(tier)["max_graph_nodes"]`, or `graph_size_cap` on
  the Supabase control plane — and it is sanctioned only on a **new org** (or
  the switchover's **new** graph), **never** on the held one: a tier change on
  this org *in place* is refused for the same reason an override is, because it
  puts the new headroom on the graph that must stay the old extractor's sample.

What lifts the hold is a conjunction, not a fix: the new extractor live, the
storage half of the switchover deployed, and a plan with unlimited graphs, after
which the switchover runs as a **new graph** promoted to default and is then
measured for extractor signal-vs-noise and byte-based hosting cost.

The storage limb **is satisfied today** — its local-only predecessor was closed
*not planned*, and the hosted record it deferred to is armed and writing
(`GET /health` reports `record.armed=true`, `record.ok=true`, `degraded=false`).
The hold stands while the remaining limbs are still in progress.

## 5. Retrieval latency

### 5.1 Pre-registered targets

These are the benchmark harness's acceptance bands — what a run is judged
against — not achieved results.

| Strategy | Target (isolation p95) | Source |
|---|---|---|
| FTS | **< 50 ms** | `benchmarks/bench_core.py`, `benchmarks/README.md` |
| Vector | **< 100 ms** | `benchmarks/bench_core.py`, `benchmarks/README.md` |
| Hybrid RRF | **< 200 ms** | `benchmarks/bench_core.py`, `benchmarks/README.md` |
| TF-IDF fallback | **< 500 ms** | `benchmarks/bench_core.py`, `benchmarks/README.md` |
| End-to-end (mix-weighted p95) | **≤ 300 ms** | `benchmarks/bench_core.py`, `benchmarks/README.md` |

The harness runs collective strategies under a 500 ms cap, with a 5,000 ms
elevated column that measures true completion. Runs above 300 ms are classified
as `cap-dominated` (>300 ms) or `tail` (>500 ms).

### 5.2 Measured read paths

| Dimension | Measured value | Source |
|---|---|---|
| Ask-lane total, 533-Point capture-shaped corpus, 12 queries, stub reader (no LLM), **embedded lane** | **p50 80 ms / p95 108 ms**; during heavier host load: **p50 ≈150 ms** | `docs/research/2026-09-19-m1-read-path-latency-profile.md` |
| End-to-end retrieval p95, E2E-8 gate, post-swap re-run (2026-08-21) — **contended benchmark laptop** under full-suite contention, not deployment-class; MiniLM control on the same box | **p95 345–460 ms across runs** (MiniLM control **418–464 ms** under identical conditions) | `docs/adr/ADR-009-embedder-selection.md` |

Caveats that govern how to read these numbers:

- **Embedded vs. Docker:** Embedded FalkorDBLite lacks FTS and HNSW indexes, so
  dense search runs brute-force; Docker/FalkorDB numbers can differ materially.
- **Host load variance:** Absolute latencies moved 2–3× with host load in the
  ask-lane profile; relative stage shares are the stable signal.
- **Environment-bound comparison:** The 345–460 ms E2E-8 p95 was measured on a
  contended laptop alongside a MiniLM control at 418–464 ms on the same box
  (showing the shipped bge-small embedder 15–25% faster under identical
  conditions). Deployment-class end-to-end p95 remains unmeasured (see §8).
- **No LLM in the stub path:** The ask-lane measurement excludes LLM call time.
- **Small corpus:** 533 Points is a shape benchmark, not a scale curve.

No corpus-scaling curve is published yet (the 1k / 10k / 100k harness arms are
committed in `benchmarks/`, but no run against them is published).

## 6. Storage footprint per element

| Dimension | Measured value | Source |
|---|---|---|
| Dressed keyword-only Point (`id`, `content`, `pointKind`, `status`, `confidence`, `createdAt`, `is_episodic`) | **≈ 354 B** marginal | `docs/research/2026-09-25-4503-edge-accounting/measurement.md` |
| Bare `:Point` (label and `id` only) | **102–174 B** (fixed per-instance overhead dominates at small graphs) | `docs/research/2026-09-25-4503-edge-accounting/measurement.md` |
| Dressed `IMPL` edge (direction, confidence, weight, label, batch_id) | **≈ 210 B** marginal | `docs/research/2026-09-25-4503-edge-accounting/measurement.md` |
| EP-bearing edge (dressed plus the four message slots) | **≈ 259 B** — 0.73× a dressed Point | `docs/research/2026-09-25-4503-edge-accounting/measurement.md` |
| Per-embedding vector (`vecf32`, 384-dim) | **≈ 1.50 KB stored** (fixed-width payload) + **≈ 0.55 KB HNSW share (derived)** = **≈ 2.05 KB resident** | `docs/architecture/STORAGE-ARCHITECTURE.md` |

The node and edge figures come from `tools/edge_census.py`'s isolated probe at
n=5,000. **Memory footprint per deployment tier is not published** — per-element
sizes (§6) and node caps (§4) exist, but no total-footprint-per-tier curve is
measured.

## 7. Belief propagation and dreaming

Belief propagation (EP) recomputes confidence over a bounded neighbourhood. Its
cost is bounded by explicit guards:

| Dimension | Value | Source |
|---|---|---|
| EP affected-claim frontier guard (new **claims** per hop) | **200** (`_EP_GUARD_FRONTIER_CAP`) | `tortoise/ep.py` |
| Operator-set cap on an explicit-k BFS (the ranking's operator input) | **200 operators**, truncated deterministically by id with a stderr warning and reported in the result (`truncated`, `operators_seen`, `operators_used`) | `tortoise/analyze.py` |
| EP pass query that aborts on engine query timeout | Raises **`EPSubgraphHopError`** (a `ResponseError` subclass) carrying hop index (`None` for pass-level queries), phase, and frontier size | `tortoise/ep.py` |
| EP id-anchored query planning | Every id-set statement emitted by EP and operator selection uses `Node By Index Scan` (anchored with `WITH *` barriers or per-label index sweeps) rather than full-graph label scans | `tortoise/ep.py`, `tortoise/analyze.py` |
| EP degenerate-run guard | Fires when the pass collects **≥ 50%** of the graph's claims on graphs of **≥ 500** claims | `tortoise/ep.py` |
| Dreaming per-pass window budget (stale-first) | **200** operators (`TORTOISE_DREAM_WINDOW_BUDGET`) | `tortoise/dream.py` |
| Dreaming full-mode operator cap (`dream_all`) | **200,000** (`max_total_operators`) | `tortoise/dream.py` |
| Dreaming window that raised a store timeout on a 5,001-claim synthetic graph | **5,000-claim window** — windows **≤ 2,000** completed | `tortoise/dream.py`, `graph-scripts/dream-scale-bench.py` |

### Key EP scaling characteristics

- **Index-anchored traversals:** On a 23,353-node / 160,000-edge fixture
  (FalkorDB 4.20.6), anchoring id-set traversals with `WITH *` barriers reduced
  a 30-id two-hop bridge from **1.15 s** (1,280,000 records walked via label
  scan) to **0.009 s** (1,445 records via index scan), and reduced
  `_bfs_select_operators` from **1,507 ms** to **98 ms** with identical results.
  At a 1,000-id frontier, the bridge hop dropped from **5.55 s** to **0.32 s**.
- **Explicit truncation and timeout reporting:** When an explicit-k ranking
  hits the 200-operator cap, `compute_confidence` reports `truncated: true`,
  `operators_seen`, and `operators_used` in its result. When a store query hits
  its timeout, EP raises `EPSubgraphHopError` with the hop, phase, and frontier
  size.
- **Dirty-flag retirement:** Targeted EP passes (`compute_confidence` with
  `factors` or `anchors`) clear `ep_dirty` on recomputed roots only when the
  pass converges cleanly without truncation and with at least one factor run.
- **Full-mode cap (`dream_all`):** Reaching the 200,000-operator cap is an
  explicit refusal (`converged_all: false`, warning logged, dirty-root sweep
  skipped) rather than a silent truncation. `TORTOISE_DREAM_WINDOW_BUDGET` can
  be tuned without a restart.

## 8. Explicitly unmeasured

Dimensions that are not yet backed by a published measurement:

| Dimension | Why it is unmeasured | Reference |
|---|---|---|
| Corpus-scaling latency curves (1k / 10k / 100k) | Harness and arms are committed; no run is published | `benchmarks/run_report.py` |
| Query throughput per tenant on a shared hosted instance | Only an in-process embedded-SDK load test (1,242 req/s at 15 concurrent on 6 points, no HTTP layer) exists; shared hosted throughput is unmeasured | — |
| Write throughput above 5 concurrent writers | Verified coverage is 5; above 5 is untested | `tests/test_embedded_concurrency.py` |
| EP cost per operator and belief divergence from exact at scale | Only the frontier guards and fixture benchmarks above are measured | — |
| Memory footprint per deployment tier | Per-element sizes exist; a per-tier curve does not | — |
| Hosted multi-tenant capacity (graphs per instance, isolation cost) | Not measured | — |
| Graph-size ceiling on self-hosted and embedded | No cap is applied; bound is host sizing | — |
| Exact HNSW-only RAM per embedding on FalkorDB | §6's ≈ 2.05 KB resident is a derived blend (payload + index share); HNSW-only split is unmeasured | `docs/research/2026-09-24-4333-node-volume-storage-cost/research-brief.md` |
| Deployment-class end-to-end p95 (≤ 300 ms band) | Only the contended-laptop E2E-8 run exists | — |
| Network latency between client and daemon | All figures above are measured at or near the store | — |

## 9. How these numbers stay accurate

Capacity numbers are verified automatically in CI:

- This page must stay linked from `README.md`, `website/self-hosted.html`, and
  `website/faq.html`.
- Every measured table row must cite an existing repository artifact or be
  labeled `unmeasured`.
- The published write-concurrency figure must match the live FalkorDB
  integration test's actual concurrency level (preventing drift such as an
  outdated "2 concurrent writers" claim when 5 are tested).
