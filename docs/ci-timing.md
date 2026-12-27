---
title: "CI Timing Measurement Artifact"
type: engineering
domain: capability
doc_status: live
created: 2026-08-18
subjects.team: epistemic-team
---

# CI Timing Measurement Artifact

> Measurement-only artifact (#1477). Refreshed weekly by the `ci-timing.yml`
> workflow, sampling one completed push-to-main Python CI run — the run is named in the `Sampled run` list below, not assumed to be the newest. Never a gate.

## Sampled run

- run_id: `52137417564`
- head_sha: `f365130244e304f18ca1d93a1a36c4d5fdb5db1e`
- created_at: `2026-12-27T16:26:02Z`
- conclusion: `failure`
- sample_time: `2026-12-27T20:36:46Z`
- selection: `event=push&branch=main`, `exclude_pull_requests=true`, cancelled skipped; this sample IS run `52137417564` (created `2026-12-27T16:26:02Z`), and it is not re-labelled as a newer run
- schema_version: `1`

## Step timings (Jobs API — real run)

Second-granularity timestamps: sub-10s steps read 0s — do not alarm on those.

| Job | Step | Duration (s) |
|---|---|---|
| ruff | Set up job | 3.0 |
| ruff | Run actions/checkout@v4 | 2.0 |
| ruff | Run actions/setup-python@v5 | 1.0 |
| ruff | Install ruff (CI-pinned == the version the baseline was measured on) | 0.0 |
| ruff | ruff check . (repo config — E/F/B/UP/I/SIM/RUF, | 1.0 |
| ruff | Post Run actions/setup-python@v5 | 0.0 |
| ruff | Post Run actions/checkout@v4 | 1.0 |
| ruff | Complete job | 0.0 |
| workflow-lint | Set up job | 1.0 |
| workflow-lint | Run actions/checkout@v4 | 17.0 |
| workflow-lint | actionlint (workflow syntax + Actions-expression errors) | 5.0 |
| workflow-lint | Post Run actions/checkout@v4 | 0.0 |
| workflow-lint | Complete job | 0.0 |
| surface-guard | Set up job | 1.0 |
| surface-guard | Run actions/checkout@v4 | 72.0 |
| surface-guard | Run actions/setup-python@v5 | 0.0 |
| surface-guard | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| surface-guard | Install | 19.0 |
| surface-guard | The baseline's recorded cut commit resolves | 38.0 |
| surface-guard | The archive's restore anchors resolve and hold their frozen bodies | 181.0 |
| surface-guard | The privatisation sweep's check reports no typed reference left | 83.0 |
| surface-guard | Pin the gate's tooling to the base ref | 0.0 |
| surface-guard | The surface cannot expand without an explicit human decision | 2.0 |
| surface-guard | The ordering lint (AC13), and the committed surface may only shrink with a record | 34.0 |
| surface-guard | The list is generated from the manifest and cannot drift from it | 1.0 |
| surface-guard | Surface target compliance (informational, | 1.0 |
| surface-guard | Post Run actions/setup-python@v5 | 0.0 |
| surface-guard | Post Run actions/checkout@v4 | 0.0 |
| surface-guard | Complete job | 0.0 |
| manifest-integrity | Set up job | 1.0 |
| manifest-integrity | Run actions/checkout@v4 | 15.0 |
| manifest-integrity | Run actions/setup-python@v5 | 0.0 |
| manifest-integrity | Install pyyaml | 1.0 |
| manifest-integrity | Manifest integrity (drift gate, #1262) | 2.0 |
| manifest-integrity | pip constraints agree with the lock (#15284) | 1.0 |
| manifest-integrity | Deployment config STATES both switches (#12926 — why: tools/embed_switch_gate.py) | 1.0 |
| manifest-integrity | Mergify protection invariants (config guard, #5215) | 6.0 |
| manifest-integrity | Registry integrity (union merge fails closed, #5373) | 1.0 |
| manifest-integrity | Required-set sync (#6144) | 2.0 |
| manifest-integrity | Harness single source — operations/orchestrator-harness/ is a POINTER (#8246) | 0.0 |
| manifest-integrity | Post Run actions/setup-python@v5 | 0.0 |
| manifest-integrity | Post Run actions/checkout@v4 | 0.0 |
| manifest-integrity | Complete job | 0.0 |
| changes | Set up job | 2.0 |
| changes | Run actions/checkout@v4 | 72.0 |
| changes | Run actions/setup-python@v5 | 0.0 |
| changes | Install pyyaml | 5.0 |
| changes | Tiered selection | 1.0 |
| changes | Emit push matrix (#1472/#6135) | 1.0 |
| changes | Non-gating lanes — what this gate does NOT run (#10194) | 1.0 |
| changes | Tier-2 duration split (#1473) | 0.0 |
| changes | Secrets scan (evidence artifacts, | 0.0 |
| changes | Post Run actions/setup-python@v5 | 0.0 |
| changes | Post Run actions/checkout@v4 | 0.0 |
| changes | Complete job | 0.0 |
| test-concurrency-falkor | Set up job | 3.0 |
| test-concurrency-falkor | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-concurrency-falkor | Run actions/checkout@v4 | 15.0 |
| test-concurrency-falkor | Run actions/setup-python@v5 | 0.0 |
| test-concurrency-falkor | Restore pip dependency caches (#7612, RESTORE-ONLY — | 22.0 |
| test-concurrency-falkor | Run ./.github/actions/install-cpu-torch | 8.0 |
| test-concurrency-falkor | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-concurrency-falkor | Install package + test extras | 8.0 |
| test-concurrency-falkor | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-concurrency-falkor | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 4.0 |
| test-concurrency-falkor | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 10.0 |
| test-concurrency-falkor | Provision FalkorDB services on ephemeral host ports (#6673) | 7.0 |
| test-concurrency-falkor | Run live concurrency tests (real FalkorDB sidecar) | 33.0 |
| test-concurrency-falkor | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-concurrency-falkor | Upload pytest log (measurement artifact, | 2.0 |
| test-concurrency-falkor | Validate docker-compose.yml (ports + header edits) | 0.0 |
| test-concurrency-falkor | Docs-consistency guard (embedded must never be "default" again) | 0.0 |
| test-concurrency-falkor | Stop FalkorDB services (#6673) | 5.0 |
| test-concurrency-falkor | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-concurrency-falkor | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-concurrency-falkor | Post Run actions/setup-python@v5 | 0.0 |
| test-concurrency-falkor | Post Run actions/checkout@v4 | 0.0 |
| test-concurrency-falkor | Complete job | 0.0 |
| test-d14-hosted-api | Set up job | 4.0 |
| test-d14-hosted-api | Run actions/checkout@v4 | 1.0 |
| test-d14-hosted-api | Run actions/setup-python@v5 | 1.0 |
| test-d14-hosted-api | Cache pip dependency caches (#7612) | 18.0 |
| test-d14-hosted-api | Run ./.github/actions/install-cpu-torch | 3.0 |
| test-d14-hosted-api | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| test-d14-hosted-api | Install package + test extras | 4.0 |
| test-d14-hosted-api | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-d14-hosted-api | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test-d14-hosted-api | Run the embedded_only marker selection (URI unset — | 708.0 |
| test-d14-hosted-api | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-d14-hosted-api | Upload D14 log (measurement artifact, | 2.0 |
| test-d14-hosted-api | Post Cache pip dependency caches (#7612) | 0.0 |
| test-d14-hosted-api | Post Run actions/setup-python@v5 | 0.0 |
| test-d14-hosted-api | Post Run actions/checkout@v4 | 1.0 |
| test-d14-hosted-api | Complete job | 0.0 |
| test-track-b | Set up job | 1.0 |
| test-track-b | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-track-b | Run actions/checkout@v4 | 4.0 |
| test-track-b | Run actions/setup-python@v5 | 1.0 |
| test-track-b | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-track-b | Install | 33.0 |
| test-track-b | Provision FalkorDB services on ephemeral host ports (#6673) | 14.0 |
| test-track-b | Generate coverage manifest (track-b, epic | 4.0 |
| test-track-b | Run Track B tests (explicit marker) | 9.0 |
| test-track-b | Skip-fail guard (track-b, epic | 0.0 |
| test-track-b | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-track-b | Upload track-b log (measurement artifact, | 1.0 |
| test-track-b | Stop FalkorDB services (#6673) | 1.0 |
| test-track-b | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-track-b | Post Run actions/setup-python@v5 | 2.0 |
| test-track-b | Post Run actions/checkout@v4 | 0.0 |
| test-track-b | Complete job | 0.0 |
| test-carve-out (c) | Set up job | 4.0 |
| test-carve-out (c) | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out (c) | Run actions/checkout@v4 | 2.0 |
| test-carve-out (c) | Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 24.0 |
| test-carve-out (c) | Run ./.github/actions/install-cpu-torch | 2.0 |
| test-carve-out (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (c) | Install package + test extras | 4.0 |
| test-carve-out (c) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-carve-out (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-carve-out (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test-carve-out (c) | Generate coverage manifest (carve-out — expected nodeids, epic | 28.0 |
| test-carve-out (c) | Run carve-out suite (embedded, URI unset — E2E-4) | 801.0 |
| test-carve-out (c) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 12.0 |
| test-carve-out (c) | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (c) | Assert no redislite orphans (issue | 1.0 |
| test-carve-out (c) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out (c) | Complete job | 0.0 |
| test-carve-out | Set up job | 4.0 |
| test-carve-out | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out | Run actions/checkout@v4 | 2.0 |
| test-carve-out | Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Restore pip dependency caches (#7612, RESTORE-ONLY — | 25.0 |
| test-carve-out | Run ./.github/actions/install-cpu-torch | 3.0 |
| test-carve-out | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out | Install package + test extras | 4.0 |
| test-carve-out | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 5.0 |
| test-carve-out | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-carve-out | Generate coverage manifest (carve-out — expected nodeids, epic | 25.0 |
| test-carve-out | Run carve-out suite (embedded, URI unset — E2E-4) | 918.0 |
| test-carve-out | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 10.0 |
| test-carve-out | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out | Assert no redislite orphans (issue | 0.0 |
| test-carve-out | Upload carve-out log (measurement artifact, | 3.0 |
| test-carve-out | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out | Complete job | 0.0 |
| test-record-postgres | Set up job | 1.0 |
| test-record-postgres | Run actions/checkout@v4 | 4.0 |
| test-record-postgres | Run actions/setup-python@v5 | 0.0 |
| test-record-postgres | Restore pip dependency caches (#7612, RESTORE-ONLY — | 8.0 |
| test-record-postgres | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| test-record-postgres | Install package + the postgres extra | 27.0 |
| test-record-postgres | Pin the PostgreSQL CLIENT to the servers' major (#12051) | 9.0 |
| test-record-postgres | Provision a throwaway Postgres on an ephemeral host port (#9551) | 19.0 |
| test-record-postgres | Provision the DRILL's scratch Postgres — a SECOND server (#9567 D8) | 1.0 |
| test-record-postgres | Run the record's Postgres legs (armed — | 527.0 |
| test-record-postgres | The DB legs RAN, not skipped (#9551) | 0.0 |
| test-record-postgres | Upload record-postgres log (measurement artifact) | 2.0 |
| test-record-postgres | Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 9.0 |
| test-record-postgres | Run the cache-graph declaration's end-to-end legs (#13337 — both stores) | 50.0 |
| test-record-postgres | Stop FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Upload the cache-graph end-to-end log (#13337) | 1.0 |
| test-record-postgres | Stop Postgres (#9551) | 0.0 |
| test-record-postgres | Stop the drill's scratch Postgres (#9567 D8) | 1.0 |
| test-record-postgres | Post Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Post Run actions/setup-python@v5 | 0.0 |
| test-record-postgres | Post Run actions/checkout@v4 | 0.0 |
| test-record-postgres | Complete job | 0.0 |
| test-slow (d) | Set up job | 1.0 |
| test-slow (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (d) | Run actions/checkout@v4 | 15.0 |
| test-slow (d) | Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Cache pip dependency caches (#7612) | 8.0 |
| test-slow (d) | Run ./.github/actions/install-cpu-torch | 25.0 |
| test-slow (d) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (d) | Install package + test extras | 42.0 |
| test-slow (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (d) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-slow (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-slow (d) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (d) | Compute docker URI (epic | 0.0 |
| test-slow (d) | Generate coverage manifest (slow legs — expected nodeids, epic | 16.0 |
| test-slow (d) | Run slow test suite — leg d (known-slow files, | 638.0 |
| test-slow (d) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (d) | Assert no redislite orphans (issue | 0.0 |
| test-slow (d) | Upload pytest log (measurement artifact, | 2.0 |
| test-slow (d) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test-slow (d) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (d) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (d) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (d) | Complete job | 0.0 |
| test-carve-out (b) | Set up job | 1.0 |
| test-carve-out (b) | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out (b) | Run actions/checkout@v4 | 5.0 |
| test-carve-out (b) | Run actions/setup-python@v5 | 0.0 |
| test-carve-out (b) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 7.0 |
| test-carve-out (b) | Run ./.github/actions/install-cpu-torch | 26.0 |
| test-carve-out (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (b) | Install package + test extras | 41.0 |
| test-carve-out (b) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-carve-out (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-carve-out (b) | Generate coverage manifest (carve-out — expected nodeids, epic | 19.0 |
| test-carve-out (b) | Run carve-out suite (embedded, URI unset — E2E-4) | 553.0 |
| test-carve-out (b) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 8.0 |
| test-carve-out (b) | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (b) | Assert no redislite orphans (issue | 0.0 |
| test-carve-out (b) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (b) | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out (b) | Complete job | 0.0 |
| packs-compile | Set up job | 1.0 |
| packs-compile | Run actions/checkout@v4 | 4.0 |
| packs-compile | Run actions/setup-python@v5 | 0.0 |
| packs-compile | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| packs-compile | Install package | 24.0 |
| packs-compile | Whole-registry compile (all packs, zero validation errors) | 1.0 |
| packs-compile | Post Run actions/setup-python@v5 | 0.0 |
| packs-compile | Post Run actions/checkout@v4 | 1.0 |
| packs-compile | Complete job | 0.0 |
| test-slow (a) | Set up job | 1.0 |
| test-slow (a) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (a) | Run actions/checkout@v4 | 5.0 |
| test-slow (a) | Run actions/setup-python@v5 | 0.0 |
| test-slow (a) | Cache pip dependency caches (#7612) | 6.0 |
| test-slow (a) | Run ./.github/actions/install-cpu-torch | 21.0 |
| test-slow (a) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (a) | Install package + test extras | 33.0 |
| test-slow (a) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-slow (a) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-slow (a) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 9.0 |
| test-slow (a) | Compute docker URI (epic | 0.0 |
| test-slow (a) | Generate coverage manifest (slow legs — expected nodeids, epic | 14.0 |
| test-slow (a) | Run slow test suite — leg a (known-slow files, | 363.0 |
| test-slow (a) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (a) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (a) | Assert no redislite orphans (issue | 0.0 |
| test-slow (a) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (a) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (a) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (a) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (a) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (a) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (a) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (a) | Complete job | 0.0 |
| test-slow (f) | Set up job | 1.0 |
| test-slow (f) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (f) | Run actions/checkout@v4 | 14.0 |
| test-slow (f) | Run actions/setup-python@v5 | 1.0 |
| test-slow (f) | Cache pip dependency caches (#7612) | 5.0 |
| test-slow (f) | Run ./.github/actions/install-cpu-torch | 18.0 |
| test-slow (f) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (f) | Install package + test extras | 32.0 |
| test-slow (f) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (f) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-slow (f) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (f) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 0.0 |
| test-slow (f) | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test-slow (f) | Compute docker URI (epic | 0.0 |
| test-slow (f) | Generate coverage manifest (slow legs — expected nodeids, epic | 10.0 |
| test-slow (f) | Run slow test suite — leg f (known-slow files, | 339.0 |
| test-slow (f) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (f) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (f) | Assert no redislite orphans (issue | 0.0 |
| test-slow (f) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (f) | Stop FalkorDB services (#6673) | 1.0 |
| test-slow (f) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (f) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (f) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (f) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (f) | Post Run actions/checkout@v4 | 1.0 |
| test-slow (f) | Complete job | 0.0 |
| test-slow (e) | Set up job | 1.0 |
| test-slow (e) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (e) | Run actions/checkout@v4 | 17.0 |
| test-slow (e) | Run actions/setup-python@v5 | 0.0 |
| test-slow (e) | Cache pip dependency caches (#7612) | 5.0 |
| test-slow (e) | Run ./.github/actions/install-cpu-torch | 20.0 |
| test-slow (e) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (e) | Install package + test extras | 29.0 |
| test-slow (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (e) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-slow (e) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 0.0 |
| test-slow (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (e) | Compute docker URI (epic | 0.0 |
| test-slow (e) | Generate coverage manifest (slow legs — expected nodeids, epic | 7.0 |
| test-slow (e) | Run slow test suite — leg e (known-slow files, | 374.0 |
| test-slow (e) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (e) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (e) | Assert no redislite orphans (issue | 0.0 |
| test-slow (e) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (e) | Stop FalkorDB services (#6673) | 1.0 |
| test-slow (e) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (e) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (e) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (e) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (e) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (e) | Complete job | 0.0 |
| test-slow (c) | Set up job | 1.0 |
| test-slow (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (c) | Run actions/checkout@v4 | 15.0 |
| test-slow (c) | Run actions/setup-python@v5 | 0.0 |
| test-slow (c) | Cache pip dependency caches (#7612) | 6.0 |
| test-slow (c) | Run ./.github/actions/install-cpu-torch | 19.0 |
| test-slow (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (c) | Install package + test extras | 30.0 |
| test-slow (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (c) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test-slow (c) | Compute docker URI (epic | 0.0 |
| test-slow (c) | Generate coverage manifest (slow legs — expected nodeids, epic | 14.0 |
| test-slow (c) | Run slow test suite — leg c (known-slow files, | 361.0 |
| test-slow (c) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (c) | Assert no redislite orphans (issue | 0.0 |
| test-slow (c) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (c) | Stop FalkorDB services (#6673) | 1.0 |
| test-slow (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (c) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (c) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (c) | Complete job | 0.0 |
| test-slow (b) | Set up job | 1.0 |
| test-slow (b) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (b) | Run actions/checkout@v4 | 14.0 |
| test-slow (b) | Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Cache pip dependency caches (#7612) | 9.0 |
| test-slow (b) | Run ./.github/actions/install-cpu-torch | 25.0 |
| test-slow (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (b) | Install package + test extras | 37.0 |
| test-slow (b) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-slow (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-slow (b) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 9.0 |
| test-slow (b) | Compute docker URI (epic | 0.0 |
| test-slow (b) | Generate coverage manifest (slow legs — expected nodeids, epic | 8.0 |
| test-slow (b) | Run slow test suite — leg b (known-slow files, | 447.0 |
| test-slow (b) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (b) | Assert no redislite orphans (issue | 0.0 |
| test-slow (b) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (b) | Stop FalkorDB services (#6673) | 1.0 |
| test-slow (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (b) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (b) | Complete job | 0.0 |
| test (d) | Set up job | 1.0 |
| test (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (d) | Run actions/checkout@v4 | 15.0 |
| test (d) | Run actions/setup-python@v5 | 0.0 |
| test (d) | Run actions/setup-node@v4 | 1.0 |
| test (d) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (d) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (d) | Run ./.github/actions/install-cpu-torch | 22.0 |
| test (d) | Install package + test extras | 38.0 |
| test (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (d) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test (d) | Compute docker URI (epic | 0.0 |
| test (d) | Generate coverage manifest (expected nodeids, epic | 43.0 |
| test (d) | Canary producer (epic | 0.0 |
| test (d) | Restore pytest last-failed state (#6142) | 0.0 |
| test (d) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (d) | Run fast test suite (slow files run in the test-slow job) | 828.0 |
| test (d) | Save pytest last-failed state (#6142) | 0.0 |
| test (d) | Upload pytest log (measurement artifact, | 1.0 |
| test (d) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (d) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (d) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (d) | Assert no redislite orphans (issue | 0.0 |
| test (d) | Stop FalkorDB services (#6673) | 0.0 |
| test (d) | Prune the uv cache before saving it (#11063) | 1.0 |
| test (d) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (d) | Post Run actions/setup-node@v4 | 0.0 |
| test (d) | Post Run actions/setup-python@v5 | 0.0 |
| test (d) | Post Run actions/checkout@v4 | 0.0 |
| test (d) | Complete job | 0.0 |
| test (g) | Set up job | 1.0 |
| test (g) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (g) | Run actions/checkout@v4 | 15.0 |
| test (g) | Run actions/setup-python@v5 | 0.0 |
| test (g) | Run actions/setup-node@v4 | 1.0 |
| test (g) | Restore pip dependency cache (#7612, read-only — | 5.0 |
| test (g) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (g) | Run ./.github/actions/install-cpu-torch | 24.0 |
| test (g) | Install package + test extras | 42.0 |
| test (g) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (g) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (g) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (g) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test (g) | Compute docker URI (epic | 0.0 |
| test (g) | Generate coverage manifest (expected nodeids, epic | 64.0 |
| test (g) | Canary producer (epic | 0.0 |
| test (g) | Restore pytest last-failed state (#6142) | 0.0 |
| test (g) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (g) | Run fast test suite (slow files run in the test-slow job) | 877.0 |
| test (g) | Save pytest last-failed state (#6142) | 0.0 |
| test (g) | Upload pytest log (measurement artifact, | 1.0 |
| test (g) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (g) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (g) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (g) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (g) | Assert no redislite orphans (issue | 0.0 |
| test (g) | Stop FalkorDB services (#6673) | 1.0 |
| test (g) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (g) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (g) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (g) | Post Run actions/setup-node@v4 | 0.0 |
| test (g) | Post Run actions/setup-python@v5 | 0.0 |
| test (g) | Post Run actions/checkout@v4 | 0.0 |
| test (g) | Complete job | 0.0 |
| test (m) | Set up job | 1.0 |
| test (m) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (m) | Run actions/checkout@v4 | 15.0 |
| test (m) | Run actions/setup-python@v5 | 0.0 |
| test (m) | Run actions/setup-node@v4 | 0.0 |
| test (m) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (m) | Restore uv dependency cache (#7612, read-only — | 4.0 |
| test (m) | Run ./.github/actions/install-cpu-torch | 26.0 |
| test (m) | Install package + test extras | 40.0 |
| test (m) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (m) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (m) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (m) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test (m) | Compute docker URI (epic | 0.0 |
| test (m) | Generate coverage manifest (expected nodeids, epic | 61.0 |
| test (m) | Canary producer (epic | 0.0 |
| test (m) | Restore pytest last-failed state (#6142) | 0.0 |
| test (m) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (m) | Run fast test suite (slow files run in the test-slow job) | 1172.0 |
| test (m) | Save pytest last-failed state (#6142) | 0.0 |
| test (m) | Upload pytest log (measurement artifact, | 1.0 |
| test (m) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (m) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (m) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (m) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (m) | Assert no redislite orphans (issue | 0.0 |
| test (m) | Stop FalkorDB services (#6673) | 1.0 |
| test (m) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (m) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (m) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (m) | Post Run actions/setup-node@v4 | 0.0 |
| test (m) | Post Run actions/setup-python@v5 | 0.0 |
| test (m) | Post Run actions/checkout@v4 | 1.0 |
| test (m) | Complete job | 0.0 |
| test (k) | Set up job | 4.0 |
| test (k) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (k) | Run actions/checkout@v4 | 2.0 |
| test (k) | Run actions/setup-python@v5 | 0.0 |
| test (k) | Run actions/setup-node@v4 | 0.0 |
| test (k) | Restore pip dependency cache (#7612, read-only — | 24.0 |
| test (k) | Restore uv dependency cache (#7612, read-only — | 10.0 |
| test (k) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (k) | Install package + test extras | 4.0 |
| test (k) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (k) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 5.0 |
| test (k) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (k) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (k) | Compute docker URI (epic | 0.0 |
| test (k) | Generate coverage manifest (expected nodeids, epic | 73.0 |
| test (k) | Canary producer (epic | 0.0 |
| test (k) | Restore pytest last-failed state (#6142) | 0.0 |
| test (k) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (k) | Run fast test suite (slow files run in the test-slow job) | 1541.0 |
| test (k) | Save pytest last-failed state (#6142) | 0.0 |
| test (k) | Upload pytest log (measurement artifact, | 2.0 |
| test (k) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (k) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (k) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (k) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (k) | Assert no redislite orphans (issue | 0.0 |
| test (k) | Stop FalkorDB services (#6673) | 1.0 |
| test (k) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (k) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (k) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (k) | Post Run actions/setup-node@v4 | 0.0 |
| test (k) | Post Run actions/setup-python@v5 | 0.0 |
| test (k) | Post Run actions/checkout@v4 | 0.0 |
| test (k) | Complete job | 0.0 |
| test (e) | Set up job | 1.0 |
| test (e) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (e) | Run actions/checkout@v4 | 19.0 |
| test (e) | Run actions/setup-python@v5 | 0.0 |
| test (e) | Run actions/setup-node@v4 | 0.0 |
| test (e) | Restore pip dependency cache (#7612, read-only — | 7.0 |
| test (e) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (e) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test (e) | Install package + test extras | 38.0 |
| test (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (e) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 2.0 |
| test (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 15.0 |
| test (e) | Compute docker URI (epic | 0.0 |
| test (e) | Generate coverage manifest (expected nodeids, epic | 69.0 |
| test (e) | Canary producer (epic | 0.0 |
| test (e) | Restore pytest last-failed state (#6142) | 0.0 |
| test (e) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (e) | Run fast test suite (slow files run in the test-slow job) | 921.0 |
| test (e) | Save pytest last-failed state (#6142) | 0.0 |
| test (e) | Upload pytest log (measurement artifact, | 1.0 |
| test (e) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (e) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (e) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (e) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (e) | Assert no redislite orphans (issue | 0.0 |
| test (e) | Stop FalkorDB services (#6673) | 1.0 |
| test (e) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (e) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (e) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (e) | Post Run actions/setup-node@v4 | 0.0 |
| test (e) | Post Run actions/setup-python@v5 | 0.0 |
| test (e) | Post Run actions/checkout@v4 | 0.0 |
| test (e) | Complete job | 0.0 |
| test (c) | Set up job | 2.0 |
| test (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (c) | Run actions/checkout@v4 | 4.0 |
| test (c) | Run actions/setup-python@v5 | 0.0 |
| test (c) | Run actions/setup-node@v4 | 0.0 |
| test (c) | Restore pip dependency cache (#7612, read-only — | 6.0 |
| test (c) | Restore uv dependency cache (#7612, read-only — | 4.0 |
| test (c) | Run ./.github/actions/install-cpu-torch | 21.0 |
| test (c) | Install package + test extras | 32.0 |
| test (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (c) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 2.0 |
| test (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 12.0 |
| test (c) | Compute docker URI (epic | 0.0 |
| test (c) | Generate coverage manifest (expected nodeids, epic | 37.0 |
| test (c) | Canary producer (epic | 0.0 |
| test (c) | Restore pytest last-failed state (#6142) | 0.0 |
| test (c) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (c) | Run fast test suite (slow files run in the test-slow job) | 840.0 |
| test (c) | Save pytest last-failed state (#6142) | 0.0 |
| test (c) | Upload pytest log (measurement artifact, | 1.0 |
| test (c) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (c) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (c) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (c) | Assert no redislite orphans (issue | 0.0 |
| test (c) | Stop FalkorDB services (#6673) | 0.0 |
| test (c) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (c) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (c) | Post Run actions/setup-node@v4 | 0.0 |
| test (c) | Post Run actions/setup-python@v5 | 0.0 |
| test (c) | Post Run actions/checkout@v4 | 0.0 |
| test (c) | Complete job | 1.0 |
| test (a) | Set up job | 1.0 |
| test (a) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (a) | Run actions/checkout@v4 | 14.0 |
| test (a) | Run actions/setup-python@v5 | 0.0 |
| test (a) | Run actions/setup-node@v4 | 1.0 |
| test (a) | Restore pip dependency cache (#7612, read-only — | 5.0 |
| test (a) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (a) | Run ./.github/actions/install-cpu-torch | 27.0 |
| test (a) | Install package + test extras | 46.0 |
| test (a) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (a) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test (a) | Compute docker URI (epic | 0.0 |
| test (a) | Generate coverage manifest (expected nodeids, epic | 63.0 |
| test (a) | Canary producer (epic | 0.0 |
| test (a) | Restore pytest last-failed state (#6142) | 0.0 |
| test (a) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (a) | Run fast test suite (slow files run in the test-slow job) | 907.0 |
| test (a) | Save pytest last-failed state (#6142) | 0.0 |
| test (a) | Upload pytest log (measurement artifact, | 1.0 |
| test (a) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (a) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (a) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (a) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (a) | Assert no redislite orphans (issue | 0.0 |
| test (a) | Stop FalkorDB services (#6673) | 0.0 |
| test (a) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (a) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (a) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (a) | Post Run actions/setup-node@v4 | 0.0 |
| test (a) | Post Run actions/setup-python@v5 | 0.0 |
| test (a) | Post Run actions/checkout@v4 | 0.0 |
| test (a) | Complete job | 0.0 |
| test (l) | Set up job | 1.0 |
| test (l) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (l) | Run actions/checkout@v4 | 15.0 |
| test (l) | Run actions/setup-python@v5 | 0.0 |
| test (l) | Run actions/setup-node@v4 | 0.0 |
| test (l) | Restore pip dependency cache (#7612, read-only — | 6.0 |
| test (l) | Restore uv dependency cache (#7612, read-only — | 4.0 |
| test (l) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test (l) | Install package + test extras | 41.0 |
| test (l) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (l) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (l) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (l) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test (l) | Compute docker URI (epic | 0.0 |
| test (l) | Generate coverage manifest (expected nodeids, epic | 61.0 |
| test (l) | Canary producer (epic | 0.0 |
| test (l) | Restore pytest last-failed state (#6142) | 0.0 |
| test (l) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (l) | Run fast test suite (slow files run in the test-slow job) | 1478.0 |
| test (l) | Save pytest last-failed state (#6142) | 0.0 |
| test (l) | Upload pytest log (measurement artifact, | 1.0 |
| test (l) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (l) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (l) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (l) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (l) | Assert no redislite orphans (issue | 0.0 |
| test (l) | Stop FalkorDB services (#6673) | 0.0 |
| test (l) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (l) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (l) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (l) | Post Run actions/setup-node@v4 | 0.0 |
| test (l) | Post Run actions/setup-python@v5 | 0.0 |
| test (l) | Post Run actions/checkout@v4 | 0.0 |
| test (l) | Complete job | 0.0 |
| test (b) | Set up job | 2.0 |
| test (b) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (b) | Run actions/checkout@v4 | 16.0 |
| test (b) | Run actions/setup-python@v5 | 0.0 |
| test (b) | Run actions/setup-node@v4 | 1.0 |
| test (b) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (b) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (b) | Run ./.github/actions/install-cpu-torch | 25.0 |
| test (b) | Install package + test extras | 38.0 |
| test (b) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (b) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test (b) | Compute docker URI (epic | 0.0 |
| test (b) | Generate coverage manifest (expected nodeids, epic | 48.0 |
| test (b) | Canary producer (epic | 0.0 |
| test (b) | Restore pytest last-failed state (#6142) | 0.0 |
| test (b) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (b) | Run fast test suite (slow files run in the test-slow job) | 550.0 |
| test (b) | Save pytest last-failed state (#6142) | 0.0 |
| test (b) | Upload pytest log (measurement artifact, | 1.0 |
| test (b) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (b) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (b) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (b) | Assert no redislite orphans (issue | 0.0 |
| test (b) | Stop FalkorDB services (#6673) | 0.0 |
| test (b) | Prune the uv cache before saving it (#11063) | 1.0 |
| test (b) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (b) | Post Run actions/setup-node@v4 | 0.0 |
| test (b) | Post Run actions/setup-python@v5 | 0.0 |
| test (b) | Post Run actions/checkout@v4 | 0.0 |
| test (b) | Complete job | 0.0 |
| test (i) | Set up job | 4.0 |
| test (i) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (i) | Run actions/checkout@v4 | 2.0 |
| test (i) | Run actions/setup-python@v5 | 0.0 |
| test (i) | Run actions/setup-node@v4 | 0.0 |
| test (i) | Restore pip dependency cache (#7612, read-only — | 20.0 |
| test (i) | Restore uv dependency cache (#7612, read-only — | 12.0 |
| test (i) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (i) | Install package + test extras | 6.0 |
| test (i) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (i) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (i) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 9.0 |
| test (i) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (i) | Compute docker URI (epic | 0.0 |
| test (i) | Generate coverage manifest (expected nodeids, epic | 69.0 |
| test (i) | Canary producer (epic | 0.0 |
| test (i) | Restore pytest last-failed state (#6142) | 0.0 |
| test (i) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (i) | Run fast test suite (slow files run in the test-slow job) | 1309.0 |
| test (i) | Save pytest last-failed state (#6142) | 0.0 |
| test (i) | Upload pytest log (measurement artifact, | 2.0 |
| test (i) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (i) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (i) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (i) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (i) | Assert no redislite orphans (issue | 1.0 |
| test (i) | Stop FalkorDB services (#6673) | 0.0 |
| test (i) | Prune the uv cache before saving it (#11063) | 3.0 |
| test (i) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (i) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (i) | Post Run actions/setup-node@v4 | 0.0 |
| test (i) | Post Run actions/setup-python@v5 | 0.0 |
| test (i) | Post Run actions/checkout@v4 | 0.0 |
| test (i) | Complete job | 0.0 |
| test (h) | Set up job | 4.0 |
| test (h) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (h) | Run actions/checkout@v4 | 2.0 |
| test (h) | Run actions/setup-python@v5 | 0.0 |
| test (h) | Run actions/setup-node@v4 | 1.0 |
| test (h) | Restore pip dependency cache (#7612, read-only — | 21.0 |
| test (h) | Restore uv dependency cache (#7612, read-only — | 10.0 |
| test (h) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (h) | Install package + test extras | 5.0 |
| test (h) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (h) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (h) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (h) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (h) | Compute docker URI (epic | 0.0 |
| test (h) | Generate coverage manifest (expected nodeids, epic | 85.0 |
| test (h) | Canary producer (epic | 0.0 |
| test (h) | Restore pytest last-failed state (#6142) | 0.0 |
| test (h) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (h) | Run fast test suite (slow files run in the test-slow job) | 1759.0 |
| test (h) | Save pytest last-failed state (#6142) | 0.0 |
| test (h) | Upload pytest log (measurement artifact, | 2.0 |
| test (h) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (h) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (h) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (h) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (h) | Assert no redislite orphans (issue | 0.0 |
| test (h) | Stop FalkorDB services (#6673) | 1.0 |
| test (h) | Prune the uv cache before saving it (#11063) | 11.0 |
| test (h) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (h) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (h) | Post Run actions/setup-node@v4 | 0.0 |
| test (h) | Post Run actions/setup-python@v5 | 0.0 |
| test (h) | Post Run actions/checkout@v4 | 1.0 |
| test (h) | Complete job | 0.0 |
| test (f) | Set up job | 1.0 |
| test (f) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (f) | Run actions/checkout@v4 | 15.0 |
| test (f) | Run actions/setup-python@v5 | 0.0 |
| test (f) | Run actions/setup-node@v4 | 1.0 |
| test (f) | Restore pip dependency cache (#7612, read-only — | 7.0 |
| test (f) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (f) | Run ./.github/actions/install-cpu-torch | 24.0 |
| test (f) | Install package + test extras | 39.0 |
| test (f) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (f) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 2.0 |
| test (f) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (f) | Provision FalkorDB services on ephemeral host ports (#6673) | 14.0 |
| test (f) | Compute docker URI (epic | 0.0 |
| test (f) | Generate coverage manifest (expected nodeids, epic | 46.0 |
| test (f) | Canary producer (epic | 0.0 |
| test (f) | Restore pytest last-failed state (#6142) | 0.0 |
| test (f) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (f) | Run fast test suite (slow files run in the test-slow job) | 887.0 |
| test (f) | Save pytest last-failed state (#6142) | 0.0 |
| test (f) | Upload pytest log (measurement artifact, | 1.0 |
| test (f) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (f) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (f) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (f) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (f) | Assert no redislite orphans (issue | 0.0 |
| test (f) | Stop FalkorDB services (#6673) | 1.0 |
| test (f) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (f) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (f) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (f) | Post Run actions/setup-node@v4 | 0.0 |
| test (f) | Post Run actions/setup-python@v5 | 0.0 |
| test (f) | Post Run actions/checkout@v4 | 0.0 |
| test (f) | Complete job | 0.0 |
| test (n) | Set up job | 4.0 |
| test (n) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (n) | Run actions/checkout@v4 | 3.0 |
| test (n) | Run actions/setup-python@v5 | 0.0 |
| test (n) | Run actions/setup-node@v4 | 1.0 |
| test (n) | Restore pip dependency cache (#7612, read-only — | 18.0 |
| test (n) | Restore uv dependency cache (#7612, read-only — | 11.0 |
| test (n) | Run ./.github/actions/install-cpu-torch | 5.0 |
| test (n) | Install package + test extras | 7.0 |
| test (n) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (n) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (n) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 8.0 |
| test (n) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (n) | Compute docker URI (epic | 0.0 |
| test (n) | Generate coverage manifest (expected nodeids, epic | 78.0 |
| test (n) | Canary producer (epic | 0.0 |
| test (n) | Restore pytest last-failed state (#6142) | 0.0 |
| test (n) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (n) | Run fast test suite (slow files run in the test-slow job) | 1224.0 |
| test (n) | Save pytest last-failed state (#6142) | 0.0 |
| test (n) | Upload pytest log (measurement artifact, | 2.0 |
| test (n) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (n) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (n) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (n) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (n) | Assert no redislite orphans (issue | 0.0 |
| test (n) | Stop FalkorDB services (#6673) | 1.0 |
| test (n) | Prune the uv cache before saving it (#11063) | 4.0 |
| test (n) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (n) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (n) | Post Run actions/setup-node@v4 | 0.0 |
| test (n) | Post Run actions/setup-python@v5 | 0.0 |
| test (n) | Post Run actions/checkout@v4 | 1.0 |
| test (n) | Complete job | 0.0 |
| test (j) | Set up job | 5.0 |
| test (j) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (j) | Run actions/checkout@v4 | 2.0 |
| test (j) | Run actions/setup-python@v5 | 0.0 |
| test (j) | Run actions/setup-node@v4 | 0.0 |
| test (j) | Restore pip dependency cache (#7612, read-only — | 20.0 |
| test (j) | Restore uv dependency cache (#7612, read-only — | 24.0 |
| test (j) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (j) | Install package + test extras | 6.0 |
| test (j) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (j) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (j) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 9.0 |
| test (j) | Provision FalkorDB services on ephemeral host ports (#6673) | 5.0 |
| test (j) | Compute docker URI (epic | 0.0 |
| test (j) | Generate coverage manifest (expected nodeids, epic | 91.0 |
| test (j) | Canary producer (epic | 0.0 |
| test (j) | Restore pytest last-failed state (#6142) | 0.0 |
| test (j) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (j) | Run fast test suite (slow files run in the test-slow job) | 740.0 |
| test (j) | Save pytest last-failed state (#6142) | 0.0 |
| test (j) | Upload pytest log (measurement artifact, | 2.0 |
| test (j) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (j) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (j) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (j) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (j) | Assert no redislite orphans (issue | 0.0 |
| test (j) | Stop FalkorDB services (#6673) | 1.0 |
| test (j) | Prune the uv cache before saving it (#11063) | 11.0 |
| test (j) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (j) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (j) | Post Run actions/setup-node@v4 | 0.0 |
| test (j) | Post Run actions/setup-python@v5 | 0.0 |
| test (j) | Post Run actions/checkout@v4 | 1.0 |
| test (j) | Complete job | 0.0 |
| test (p) | Set up job | 4.0 |
| test (p) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (p) | Run actions/checkout@v4 | 2.0 |
| test (p) | Run actions/setup-python@v5 | 0.0 |
| test (p) | Run actions/setup-node@v4 | 1.0 |
| test (p) | Restore pip dependency cache (#7612, read-only — | 17.0 |
| test (p) | Restore uv dependency cache (#7612, read-only — | 11.0 |
| test (p) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (p) | Install package + test extras | 6.0 |
| test (p) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (p) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (p) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test (p) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (p) | Compute docker URI (epic | 0.0 |
| test (p) | Generate coverage manifest (expected nodeids, epic | 76.0 |
| test (p) | Canary producer (epic | 0.0 |
| test (p) | Restore pytest last-failed state (#6142) | 0.0 |
| test (p) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (p) | Run fast test suite (slow files run in the test-slow job) | 1529.0 |
| test (p) | Save pytest last-failed state (#6142) | 0.0 |
| test (p) | Upload pytest log (measurement artifact, | 2.0 |
| test (p) | Upload canary-producer artifacts (producer shard only, | 2.0 |
| test (p) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (p) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (p) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (p) | Assert no redislite orphans (issue | 0.0 |
| test (p) | Stop FalkorDB services (#6673) | 1.0 |
| test (p) | Prune the uv cache before saving it (#11063) | 3.0 |
| test (p) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (p) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (p) | Post Run actions/setup-node@v4 | 0.0 |
| test (p) | Post Run actions/setup-python@v5 | 0.0 |
| test (p) | Post Run actions/checkout@v4 | 0.0 |
| test (p) | Complete job | 1.0 |
| test (o) | Set up job | 1.0 |
| test (o) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (o) | Run actions/checkout@v4 | 15.0 |
| test (o) | Run actions/setup-python@v5 | 0.0 |
| test (o) | Run actions/setup-node@v4 | 1.0 |
| test (o) | Restore pip dependency cache (#7612, read-only — | 6.0 |
| test (o) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (o) | Run ./.github/actions/install-cpu-torch | 24.0 |
| test (o) | Install package + test extras | 44.0 |
| test (o) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (o) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (o) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (o) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test (o) | Compute docker URI (epic | 0.0 |
| test (o) | Generate coverage manifest (expected nodeids, epic | 59.0 |
| test (o) | Canary producer (epic | 0.0 |
| test (o) | Restore pytest last-failed state (#6142) | 0.0 |
| test (o) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (o) | Run fast test suite (slow files run in the test-slow job) | 1093.0 |
| test (o) | Save pytest last-failed state (#6142) | 0.0 |
| test (o) | Upload pytest log (measurement artifact, | 1.0 |
| test (o) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (o) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (o) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (o) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (o) | Assert no redislite orphans (issue | 0.0 |
| test (o) | Stop FalkorDB services (#6673) | 1.0 |
| test (o) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (o) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (o) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (o) | Post Run actions/setup-node@v4 | 0.0 |
| test (o) | Post Run actions/setup-python@v5 | 0.0 |
| test (o) | Post Run actions/checkout@v4 | 0.0 |
| test (o) | Complete job | 0.0 |
| ci-introduced-failure | Set up job | 2.0 |
| ci-introduced-failure | Run actions/checkout@v4 | 2.0 |
| ci-introduced-failure | Check out the shared CI predicate (pinned, | 7.0 |
| ci-introduced-failure | Runner tool contract — provide gh (#9018) | 0.0 |
| ci-introduced-failure | Was a leg's failure introduced by this PR? (#9984) | 0.0 |
| ci-introduced-failure | Post Check out the shared CI predicate (pinned, | 0.0 |
| ci-introduced-failure | Post Run actions/checkout@v4 | 1.0 |
| ci-introduced-failure | Complete job | 0.0 |
| canary-streak | Set up job | 1.0 |
| canary-streak | Run actions/checkout@v4 | 16.0 |
| canary-streak | Run actions/setup-python@v5 | 0.0 |
| canary-streak | Runner tool contract — provide gh (#9018) | 0.0 |
| canary-streak | Download producer-shard artifacts (the P1-7 canary contract) | 0.0 |
| canary-streak | Download previous streak artifact (chain continuity) | 4.0 |
| canary-streak | Classify run + update the canary streak (epic | 0.0 |
| canary-streak | Upload canary streak artifact | 1.0 |
| canary-streak | Post canary-streak summary | 0.0 |
| canary-streak | Post Run actions/setup-python@v5 | 0.0 |
| canary-streak | Post Run actions/checkout@v4 | 1.0 |
| canary-streak | Complete job | 0.0 |
| python-ci-gate | Set up job | 0.0 |
| python-ci-gate | Aggregate matrix result | 0.0 |
| python-ci-gate | Complete job | 0.0 |

## Per-file durations (aggregated from --durations=15, slowest tests only)

> Derived, not measured: top-15 slowest tests per job grouped by file. Files whose
> tests are all below the top-15 cutoff are invisible; red runs are truncated by
> `--maxfail=20`. Use for relative regression detection, not absolute budgets.

| File | Tests measured | Total (s) | Max (s) |
|---|---|---|---|
| test_15761_slice2_documents_and_urls.py | 2 | 23.6 | 16.6 |
| test_13998_capacity_notice.py | 3 | 37.0 | 16.0 |
| test_metering_capture_usage_reader.py | 2 | 26.3 | 14.0 |
| test_operator_alert.py | 1 | 13.2 | 13.2 |
| test_13035_goal_ending_consistency.py | 1 | 12.7 | 12.7 |
| test_2124_gemini_opencode_cline_seams.py | 2 | 16.6 | 8.3 |
| test_10017_turn_carrier_replay.py | 1 | 7.9 | 7.9 |
| test_index_docs_api.py | 3 | 20.5 | 7.6 |
| test_14936_document_extraction.py | 3 | 24.4 | 15.3 |
| test_incident_kinds.py | 1 | 10.7 | 10.7 |
| test_9664_premise_census.py | 1 | 8.0 | 8.0 |
| test_pack_registry_gaps.py | 1 | 8.0 | 8.0 |
| test_kind_classifier.py | 2 | 12.0 | 6.3 |
| test_hermetic_egress_guard.py | 1 | 5.8 | 5.8 |
| test_1162_add_operator_local_svbp.py | 1 | 5.1 | 5.1 |
| test_codex_capture_hook.py | 1 | 4.2 | 4.2 |
| test_gh_write_preflight.py | 1 | 3.8 | 3.8 |
| test_write_ahead_mint.py | 1 | 3.5 | 3.5 |
| test_sense_making_perf_and_skos_broader.py | 2 | 6.6 | 3.4 |
| test_github_indexer.py | 11 | 236.2 | 73.4 |
| test_10000_turns_record_only.py | 1 | 10.5 | 10.5 |
| test_s4_reeemit_tax.py | 1 | 9.0 | 9.0 |
| test_retention_promise.py | 1 | 8.4 | 8.4 |
| test_cost_dimensions.py | 1 | 7.2 | 7.2 |
| test_smoke_embedded.py | 1 | 72.9 | 72.9 |
| test_longmem_runner.py | 11 | 159.5 | 49.2 |
| test_runner_tool_contract.py | 1 | 18.6 | 18.6 |
| test_fork_safety_3845.py | 1 | 8.3 | 8.3 |
| test_eval_resume_retry_failed.py | 1 | 6.0 | 6.0 |
| test_embedded_concurrency.py | 3 | 63.0 | 39.0 |
| test_embedded_lifecycle.py | 8 | 77.2 | 13.1 |
| test_13528_read_never_blocks_on_embedder.py | 5 | 39.2 | 8.0 |
| test_fork_pr_pool_guard.py | 1 | 89.2 | 89.2 |
| test_4921_construct_lock.py | 3 | 112.7 | 60.1 |
| test_10121_recency_tie.py | 1 | 19.6 | 19.6 |
| test_guard.py | 1 | 11.7 | 11.7 |
| test_reaper.py | 4 | 35.8 | 11.3 |
| test_migrate_db.py | 3 | 33.0 | 11.2 |
| test_graph_integrity_gate.py | 1 | 10.2 | 10.2 |
| test_12067_three_mechanisms.py | 1 | 7.9 | 7.9 |
| test_event_store.py | 2 | 16.0 | 10.3 |
| test_uri_requiring_selection.py | 1 | 147.5 | 147.5 |
| test_deploy_workflow.py | 2 | 99.0 | 49.9 |
| test_entity_identity.py | 3 | 22.2 | 12.9 |
| test_quota.py | 2 | 16.1 | 12.1 |
| test_org_graph_open_tripwire.py | 2 | 16.9 | 8.8 |
| test_8692_permission_vocabulary.py | 1 | 8.2 | 8.2 |
| test_w4_why_enrichment.py | 1 | 7.9 | 7.9 |
| test_embed_writer_register_contract.py | 1 | 7.5 | 7.5 |
| test_export_cli.py | 1 | 6.2 | 6.2 |
| test_10000_narrative_record_home.py | 1 | 4.9 | 4.9 |
| test_14002_record_only_journal.py | 3 | 115.1 | 83.2 |
| test_spa_dependency_overrides.py | 1 | 44.2 | 44.2 |
| test_destructive_wipe_guard.py | 1 | 37.5 | 37.5 |
| test_env_truthy.py | 2 | 37.9 | 19.0 |
| test_from_uri_userinfo.py | 1 | 12.8 | 12.8 |
| test_heavy_import_guard.py | 3 | 25.8 | 10.4 |
| test_11609_write_containers.py | 1 | 8.3 | 8.3 |
| test_15761_ingest_knowledge.py | 1 | 7.8 | 7.8 |
| test_pi_volunteer_seam.py | 2 | 13.6 | 6.8 |
| test_14125_retired_name_calls.py | 2 | 176.8 | 124.8 |
| test_9078_record_written_by_production_path.py | 2 | 81.7 | 41.9 |
| test_oauth_consent_bridge.py | 2 | 30.5 | 22.6 |
| test_derived_names.py | 2 | 29.7 | 16.4 |
| test_openclaw_seam.py | 1 | 15.9 | 15.9 |
| test_15736_identity_residuals.py | 1 | 13.7 | 13.7 |
| test_tool_registry.py | 2 | 22.7 | 13.3 |
| test_orchestrator_harness_retained.py | 2 | 25.1 | 12.7 |
| test_12901_wave2_control_plane.py | 1 | 9.3 | 9.3 |
| test_10893_pre_handler_parts.py | 4 | 40.4 | 23.1 |
| test_14192_read_wave_tool.py | 2 | 28.1 | 22.3 |
| test_extractor_cost_measure.py | 3 | 37.1 | 17.0 |
| test_10853_session_source_prose.py | 1 | 8.5 | 8.5 |
| test_analytic_feed_base.py | 2 | 12.8 | 7.1 |
| test_10017_cache_tier.py | 1 | 6.0 | 6.0 |
| test_run_affected.py | 1 | 5.2 | 5.2 |
| test_collision_preflight.py | 1 | 3.6 | 3.6 |
| test_ci_import_closure.py | 1 | 79.8 | 79.8 |
| test_tmpdir_hygiene_4096.py | 1 | 41.9 | 41.9 |
| test_capture_loop_responsiveness.py | 2 | 18.9 | 13.2 |
| test_decide.py | 1 | 12.4 | 12.4 |
| test_w7_publish.py | 1 | 11.8 | 11.8 |
| test_onboarding_endpoints.py | 1 | 10.9 | 10.9 |
| test_15703_sense_making_reads.py | 2 | 16.6 | 10.6 |
| test_pack_manifest_store_extraction.py | 1 | 8.7 | 8.7 |
| test_15948_continuity_harnesses.py | 1 | 8.4 | 8.4 |
| test_rebuild_turn_points_3947.py | 1 | 5.7 | 5.7 |
| test_11609_door_retirement.py | 1 | 5.5 | 5.5 |
| test_directional_impl_fix.py | 1 | 5.4 | 5.4 |
| test_13036_capstone_v2.py | 1 | 5.1 | 5.1 |
| test_archive.py | 2 | 138.8 | 71.0 |
| test_11641_runtime_vector_label.py | 1 | 49.9 | 49.9 |
| test_session_verify.py | 6 | 95.8 | 20.8 |
| test_why_layer_rate.py | 3 | 41.9 | 14.4 |
| test_15783_skos_type_schemes.py | 1 | 11.4 | 11.4 |
| test_9127_freshness_fixture_guard.py | 1 | 10.8 | 10.8 |
| test_9068_pack_gate_residuals.py | 1 | 10.6 | 10.6 |
| test_9124_declared_live_doors.py | 8 | 247.0 | 110.0 |
| test_10047_record_every_lane.py | 1 | 33.3 | 33.3 |
| test_14186_embedder_seam_batching.py | 2 | 17.6 | 10.5 |
| test_11682_quote_indexed.py | 1 | 9.4 | 9.4 |
| test_15525_decision_reachability.py | 1 | 8.1 | 8.1 |
| test_16596_ep_visibility_side_channels.py | 2 | 7.3 | 3.8 |
| test_github_index_lifecycle.py | 1 | 66.7 | 66.7 |
| test_selfhost_rest.py | 1 | 60.7 | 60.7 |
| test_14919_rest_ingest.py | 1 | 60.1 | 60.1 |
| test_14852_edge_direction.py | 1 | 36.5 | 36.5 |
| test_usage_signal.py | 2 | 33.3 | 17.5 |
| test_11656_endpoint_kind_binding_gate.py | 1 | 14.4 | 14.4 |
| test_13034_currency_rule_reads_position.py | 5 | 58.1 | 12.3 |
| test_retrieval.py | 1 | 11.4 | 11.4 |
| test_7950_capstone_probe.py | 1 | 11.2 | 11.2 |
| test_projection_version_gate.py | 1 | 10.7 | 10.7 |
| test_13173_write_idempotency_key.py | 1 | 60.2 | 60.2 |
| test_body_cap_sweep.py | 6 | 361.3 | 60.2 |
| test_13629_entity_vector_retire.py | 3 | 75.5 | 30.1 |
| test_main_guards.py | 1 | 28.6 | 28.6 |
| test_8447_truncation_marker.py | 1 | 22.6 | 22.6 |
| test_capture_shutdown.py | 1 | 22.2 | 22.2 |
| test_4314_inert_hooks.py | 1 | 20.1 | 20.1 |
| test_5142_ontology_record.py | 1 | 16.0 | 16.0 |
| test_13093_entity_door.py | 1 | 71.2 | 71.2 |
| test_11609_structural_blockers.py | 4 | 170.1 | 46.7 |
| test_8066_served_skill_relay_ratchet.py | 1 | 35.1 | 35.1 |
| test_capture_shutdown_process.py | 2 | 58.1 | 31.0 |
| test_rerank_pool.py | 1 | 24.0 | 24.0 |
| test_16833_coherence_operator_and_neutral_packs.py | 1 | 23.0 | 23.0 |
| test_11935_reasoning_loop_capstone.py | 1 | 17.3 | 17.3 |
| test_capture_secret_redaction_4911.py | 1 | 14.7 | 14.7 |
| test_longmem_reader_pinning.py | 2 | 18.2 | 12.1 |
| test_mergify_config_guard.py | 1 | 7.6 | 7.6 |
| test_11702_absent_belief_state.py | 2 | 62.5 | 54.6 |
| test_bounded_raw_clients_3065.py | 3 | 44.3 | 20.4 |
| test_ci_storage_retention.py | 1 | 20.0 | 20.0 |
| test_write_session_and_turns_3551.py | 1 | 9.4 | 9.4 |
| test_17245_connection_dispatch_perf.py | 1 | 9.3 | 9.3 |
| test_quantity_value.py | 1 | 8.0 | 8.0 |
| test_9208_change_feed_degraded.py | 1 | 6.9 | 6.9 |
| test_s2_decision_seam_5087.py | 1 | 6.6 | 6.6 |
| test_onboarding_w6_capture_disclosure.py | 3 | 17.6 | 6.5 |
| test_14910_pipeline_stages34.py | 1 | 6.3 | 6.3 |
| test_store_sync_worker.py | 5 | 97.3 | 19.9 |
| test_8057_probe_embedder_mask.py | 1 | 15.4 | 15.4 |
| test_7951_write_doors.py | 2 | 22.7 | 12.9 |
| test_session_schema_3554.py | 1 | 12.1 | 12.1 |
| test_waitlist_form.py | 1 | 6.8 | 6.8 |
| test_11691_vector_leg_budget.py | 1 | 6.7 | 6.7 |
| test_10180_promote_default_graph.py | 1 | 6.3 | 6.3 |
| test_longmem_reader_prompting.py | 1 | 4.9 | 4.9 |
| test_epic903_hosted.py | 1 | 4.1 | 4.1 |
| test_pointsuperseded_rebuild.py | 1 | 4.0 | 4.0 |
| test_dod_5090_probe.py | 3 | 103.4 | 50.9 |
| test_journal_embedding_5004.py | 1 | 40.1 | 40.1 |
| test_wipe_server.py | 2 | 42.3 | 21.4 |
| test_ci_timing.py | 5 | 82.2 | 21.0 |
| test_longmem_usage_e2e.py | 1 | 17.9 | 17.9 |
| test_10892_served_liveness.py | 1 | 16.3 | 16.3 |
| test_ep_write_hook_and_permission_migration.py | 1 | 14.5 | 14.5 |
| test_9192_tenant_armed_by_request.py | 1 | 13.4 | 13.4 |
| test_hosted_api.py | 7 | 33.1 | 6.2 |
| test_epic903_fixtures.py | 4 | 14.1 | 6.1 |
| test_cli_context.py | 1 | 5.5 | 5.5 |
| test_extractor_v2.py | 2 | 9.7 | 5.2 |
| test_oauth_mcp.py | 1 | 4.1 | 4.1 |
| test_surface_manifest.py | 9 | 149.4 | 42.7 |
| test_embedded_evidence.py | 4 | 19.7 | 6.1 |
| test_10371_nonpoint_lifecycle_guard.py | 2 | 9.4 | 5.6 |
| test_ci_selection.py | 5 | 39.0 | 16.1 |
| test_relationships_bounded.py | 3 | 31.7 | 14.6 |
| test_client_surface.py | 1 | 13.3 | 13.3 |
| test_12592_supersede_door.py | 1 | 4.8 | 4.8 |
| test_monitoring.py | 5 | 16.3 | 4.0 |
| test_skip_guard.py | 3 | 86.9 | 29.3 |
| test_abuse_integration.py | 4 | 30.7 | 9.7 |
| test_index_directory.py | 4 | 23.4 | 8.4 |
| test_about_edges.py | 1 | 7.5 | 7.5 |
| test_capture_session.py | 1 | 5.7 | 5.7 |
| test_dr_endpoints.py | 1 | 4.1 | 4.1 |
| test_write_verb.py | 1 | 3.8 | 3.8 |
| test_source_inheritance_own.py | 3 | 43.7 | 32.6 |
| test_platform_seams.py | 5 | 45.4 | 17.0 |
| test_ep_selector.py | 1 | 16.7 | 16.7 |
| test_ingest_v2_consolidation.py | 1 | 15.1 | 15.1 |
| test_markers.py | 2 | 16.6 | 9.2 |
| test_11653_s3_hold_not_add.py | 2 | 13.0 | 7.7 |
| test_ingest_mode.py | 1 | 7.7 | 7.7 |
| test_pack_shipping_wheel.py | 1 | 39.5 | 21.8 |
| test_graph_diagnostics.py | 2 | 21.9 | 14.5 |
| test_epic903_scheduler.py | 1 | 14.0 | 14.0 |
| test_commit_endpoint.py | 2 | 11.6 | 6.3 |
| test_epic903_warmstart.py | 7 | 30.3 | 5.3 |
| test_index_cli.py | 1 | 4.5 | 4.5 |

## Outcome (suite totals across jobs)

- passed: **67665** · failed: **153** · error: **0** · skipped: **456** · xfailed: 14 · xpassed: 0
- watchdog-killed mid-suite: yes

## Flake signal

> Proxy: failed-test lists from consecutive weekly samples. A test that failed in one
> sample and is absent from the next sample's failed list is a *candidate flake*.
> Per-test rerun-based flake rate becomes exact once the retry protocol lands (#1477).

| Test | Failed (run) | Passed again (run) |
|---|---|---|
| `tests/test_10084_graph_disclosure.py::test_a_safe_answered_failure_is_not_disclosed` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_11075_record_declared_type_contract.py::test_the_enumeration_accounts_for_every_declared_column` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_11609_door_retirement.py::TestTheClearedDoorsReasonsAreMeasured::test_the_approved_sdk_method_is_a_library_call_over_a_database` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_13207_point_baseline_projection.py::test_mitigation_create_and_remitigation_preserve_birth_markers_across_rebuild` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_14186_embedder_seam_batching.py::TestTheReadinessBoundsKnowWhereTheEncoderLives::test_the_engine_init_site_CONSULTS_the_gate` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_5140_d10_relabel_migration.py::test_two_documents_that_normalise_onto_one_identity_are_not_both_taken` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_7950_capstone_probe.py::test_every_probe_applies_the_record_migrations_the_shipped_read_uses` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_9079_edge_lane_declared.py::test_every_edge_minting_verb_is_declared_or_stated` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_9208_change_feed_degraded.py::test_an_unverifiable_append_is_reported_as_unverified_not_as_a_loss` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_a_SHIPPED_generation_is_frozen_and_the_bump_is_why` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_a_shipped_pi_read_seam_byte_change_moves_the_generation` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_a_shipped_pi_seam_byte_change_moves_the_generation` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_pi_seam_carries_exactly_one_canonical_marker` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_shipped_install_contract_generations[claude]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_shipped_install_contract_generations[codex]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_shipped_install_contract_generations[cursor]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_install.py::test_shipped_install_contract_generations[pi]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_secret_redaction_4911.py::test_control_lives_at_the_single_stored_text_chokepoint` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_capture_secret_redaction_4911.py::test_every_credential_the_product_mints_has_a_redaction_rule` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_ci_storage_retention.py::TestEveryUploadDeclaresAWindow::test_every_window_is_short` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_codex_capture_hook.py::test_hook_artifact_carries_the_version_marker` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_connector_sources.py::TestChokePointMaterialization::test_fallback_source_superseded_when_real_url_appears` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_connector_sources.py::TestChokePointMaterialization::test_shared_fallback_source_survives_supersession` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_create_point_content_9167.py::test_a_non_str_content_is_refused_by_name` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_create_point_content_9167.py::test_mcp_tortoise_create_point_returns_a_naming_validation_error` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_cursor_capture_hook.py::test_hook_artifact_carries_the_version_marker` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_cursor_capture_hook.py::test_upgrade_from_a_generation_3_install_adds_the_injection_half` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_dashboard_client_paths_resolve.py::test_every_hole_bearing_v1_path_matches_a_route_shape` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_demo_session_read_exclusion_8290.py::test_the_hosted_api_cite_notes_state_one_measurement_and_the_pivot` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_require_empty_is_opt_in_not_a_new_global_precondition` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_require_empty_passes_a_genuinely_empty_graph` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_server_test_graph_with_token_is_allowed[test_prod_tortoise]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_server_test_graph_with_token_is_allowed[test_team_x]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_server_test_graph_with_token_is_allowed[tortoise_test]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_destructive_wipe_guard.py::test_server_test_graph_with_token_is_allowed[tortoise_test_delta]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_evictor_invalidates_fallback_snapshot_13123.py::test_a_snapshot_that_is_still_valid_keeps_serving` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_extractor_cost_measure.py::test_the_documented_reproduce_command_regenerates_the_committed_bundle` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_graphcopy_boolean_index_3154.py::test_audit_helper_repairs_a_corrupted_copy` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_platform_seams.py::test_volunteer_turn_hook_cline_stdin_prompt_is_extracted` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_read_ledger.py::test_key_fields_match_the_record_identity_contract` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_record_serve.py::test_the_documented_coordinates_match_the_schema_reader` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_rerank_pool.py::test_a_caller_that_RE_OWNS_the_order_opts_the_rerank_out` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_rerank_pool.py::test_the_text_column_is_the_one_STEP_7_MATERIALISES[document-Source-elif entity_type == "document":-title]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_rerank_pool.py::test_the_text_column_is_the_one_STEP_7_MATERIALISES[event-Event-elif entity_type == "event":-subject]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_rerank_pool.py::test_the_text_column_is_the_one_STEP_7_MATERIALISES[point-Point-if entity_type == "point":-content]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_rerank_pool.py::test_the_text_column_is_the_one_STEP_7_MATERIALISES[subject-Subject-elif entity_type == "subject":-name]` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_runner_tool_contract.py::test_every_pool_eligible_gh_job_is_declared` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_session_schema_3554.py::test_the_newest_block_body_starts_at_its_header_line` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_uri_env_mutations_declared.py::test_uri_env_mutations_declared` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_vet_gate_5005.py::test_the_default_arm_arms_the_pass_and_witnesses_it` | `49196071237` | 2026-12-27T20:36:46Z (`52137417564`) |
| `tests/test_13094_graphevent_home.py::test_the_export_scan_cites_open_on_the_statements_they_name` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_9399_search_path_claim_scope.py::test_the_quoted_command_is_true_over_the_files_it_names` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_ci_runs_the_ordering_half_on_full_history` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[`continue-on-error: true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[`if: false`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `; exit 0` tail]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `shell:` override]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `working-directory:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a decoy `PIP_CONSTRAINT` value]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `LD_PRELOAD` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `container:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `continue-on-error: true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `defaults.run.shell`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `defaults.run.working-directory`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `if:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a silenced gate step hidden behind a decoy]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a step-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a trailing `\|\| true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level `BASH_ENV` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level `PYTHONPATH` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_check_repair.py::test_the_floor_citations_RESOLVE_to_what_they_claim_at_this_head` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_runner_x64_install.py::test_the_correlated_probe_figure_is_the_same_naive_count_at_this_head` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_runner_x64_install.py::test_the_runbook_inventory_matches_the_tree_and_says_the_read_refuses` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_fork_pr_pool_guard.py::test_every_pull_request_reachable_checkout_job_carries_the_skip_guard` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_fork_pr_pool_guard.py::test_no_runs_on_value_changed` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_mcp_surface_eval.py::test_the_tool_answers_what_its_contract_states[tortoise_review_link_candidates]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_required_set_sync.py::test_the_real_gate_observes_exactly_the_legs_its_table_names` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_retention_promise.py::test_no_unlinked_retention_claims` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_substrate_map.py::test_the_move_lists_second_copy_cites_the_lines_that_carry_document` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |

## History (bounded to last 52 samples)

| Sample | Run | Conclusion | Passed | Failed | Error | Skipped | Steps max job (s) |
|---|---|---|---|---|---|---|---|
| 2026-12-27T20:36:46Z | 52137417564 | failure | 67665 | 153 | 0 | 456 | 1919 |
| 2026-12-14T04:43:38Z | 49196071237 | failure | 66544 | 59 | 0 | 360 | 1799 |
| 2026-12-07T04:38:01Z | 47714672133 | failure | 63842 | 32 | 0 | 372 | 1489 |
| 2026-11-30T04:38:33Z | 46297096840 | failure | 58125 | 0 | 0 | 359 | 2821 |
| 2026-11-23T05:52:50Z | 45071394329 | failure | 45904 | 27 | 10 | 324 | 1755 |
| 2026-11-16T04:44:19Z | 43792641690 | failure | 51282 | 23 | 0 | 257 | 1145 |
| 2026-11-09T04:46:24Z | 42546828652 | success | 49358 | 0 | 0 | 239 | 1694 |
| 2026-11-02T05:15:03Z | 41375596528 | success | 41514 | 0 | 0 | 185 | 893 |
| 2026-10-26T04:45:51Z | 40259128208 | failure | 36093 | 7 | 0 | 149 | 3377 |
| 2026-10-21T09:30:00Z | 39467226356 | failure | 35291 | 5 | 0 | 146 | 1346 |
| 2026-10-20T18:40:00Z | 39191149586 | failure | 30697 | 6 | 1 | 129 | 1300 |
| 2026-10-17T15:56:38Z | 39040632415 | success | 31284 | 0 | 0 | 139 | 1414 |
| 2026-10-13T03:18:43Z | 38337541559 | success | 28478 | 0 | 0 | 137 | 1232 |
| 2026-10-12T04:54:57Z | 38203397437 | success | 27677 | 0 | 0 | 137 | 1052 |
