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

- run_id: `49196071237`
- head_sha: `ca25138a7ee5fed41b95029525b0136ca3e9b726`
- created_at: `2026-12-14T02:05:55Z`
- conclusion: `failure`
- sample_time: `2026-12-14T04:43:38Z`
- selection: `event=push&branch=main`, `exclude_pull_requests=true`, cancelled skipped; this sample IS run `49196071237` (created `2026-12-14T02:05:55Z`), and it is not re-labelled as a newer run
- schema_version: `1`

## Step timings (Jobs API — real run)

Second-granularity timestamps: sub-10s steps read 0s — do not alarm on those.

| Job | Step | Duration (s) |
|---|---|---|
| changes | Set up job | 0.0 |
| changes | Run actions/checkout@v4 | 63.0 |
| changes | Run actions/setup-python@v5 | 1.0 |
| changes | Install pyyaml | 2.0 |
| changes | Tiered selection | 2.0 |
| changes | Emit push matrix (#1472/#6135) | 1.0 |
| changes | Non-gating lanes — what this gate does NOT run (#10194) | 1.0 |
| changes | Tier-2 duration split (#1473) | 0.0 |
| changes | Secrets scan (evidence artifacts, | 0.0 |
| changes | Post Run actions/setup-python@v5 | 0.0 |
| changes | Post Run actions/checkout@v4 | 0.0 |
| changes | Complete job | 0.0 |
| workflow-lint | Set up job | 1.0 |
| workflow-lint | Run actions/checkout@v4 | 13.0 |
| workflow-lint | actionlint (workflow syntax + Actions-expression errors) | 4.0 |
| workflow-lint | Post Run actions/checkout@v4 | 0.0 |
| workflow-lint | Complete job | 0.0 |
| ruff | Set up job | 3.0 |
| ruff | Run actions/checkout@v4 | 12.0 |
| ruff | Run actions/setup-python@v5 | 0.0 |
| ruff | Install ruff (CI-pinned == the version the baseline was measured on) | 8.0 |
| ruff | ruff check . (repo config — E/F/B/UP/I/SIM/RUF, | 1.0 |
| ruff | Post Run actions/setup-python@v5 | 0.0 |
| ruff | Post Run actions/checkout@v4 | 0.0 |
| ruff | Complete job | 0.0 |
| surface-guard | Set up job | 3.0 |
| surface-guard | Run actions/checkout@v4 | 54.0 |
| surface-guard | Run actions/setup-python@v5 | 0.0 |
| surface-guard | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| surface-guard | Install | 24.0 |
| surface-guard | The baseline's recorded cut commit resolves | 30.0 |
| surface-guard | The archive's restore anchors resolve and hold their frozen bodies | 161.0 |
| surface-guard | The privatisation sweep's check reports no typed reference left | 60.0 |
| surface-guard | Pin the gate's tooling to the base ref | 0.0 |
| surface-guard | The surface cannot expand without an explicit human decision | 2.0 |
| surface-guard | The ordering lint (AC13), and the committed surface may only shrink with a record | 26.0 |
| surface-guard | The list is generated from the manifest and cannot drift from it | 1.0 |
| surface-guard | Surface target compliance (informational, | 1.0 |
| surface-guard | Post Run actions/setup-python@v5 | 0.0 |
| surface-guard | Post Run actions/checkout@v4 | 0.0 |
| surface-guard | Complete job | 0.0 |
| manifest-integrity | Set up job | 1.0 |
| manifest-integrity | Run actions/checkout@v4 | 14.0 |
| manifest-integrity | Run actions/setup-python@v5 | 0.0 |
| manifest-integrity | Install pyyaml | 1.0 |
| manifest-integrity | Manifest integrity (drift gate, #1262) | 2.0 |
| manifest-integrity | pip constraints agree with the lock (#15284) | 1.0 |
| manifest-integrity | Deployment config STATES both switches (#12926 — why: tools/embed_switch_gate.py) | 0.0 |
| manifest-integrity | Mergify protection invariants (config guard, #5215) | 6.0 |
| manifest-integrity | Registry integrity (union merge fails closed, #5373) | 1.0 |
| manifest-integrity | Required-set sync (#6144) | 1.0 |
| manifest-integrity | Harness single source — operations/orchestrator-harness/ is a POINTER (#8246) | 0.0 |
| manifest-integrity | Post Run actions/setup-python@v5 | 1.0 |
| manifest-integrity | Post Run actions/checkout@v4 | 0.0 |
| manifest-integrity | Complete job | 0.0 |
| test-track-b | Set up job | 0.0 |
| test-track-b | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-track-b | Run actions/checkout@v4 | 4.0 |
| test-track-b | Run actions/setup-python@v5 | 3.0 |
| test-track-b | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-track-b | Install | 22.0 |
| test-track-b | Provision FalkorDB services on ephemeral host ports (#6673) | 12.0 |
| test-track-b | Generate coverage manifest (track-b, epic | 3.0 |
| test-track-b | Run Track B tests (explicit marker) | 8.0 |
| test-track-b | Skip-fail guard (track-b, epic | 0.0 |
| test-track-b | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-track-b | Upload track-b log (measurement artifact, | 1.0 |
| test-track-b | Stop FalkorDB services (#6673) | 1.0 |
| test-track-b | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-track-b | Post Run actions/setup-python@v5 | 0.0 |
| test-track-b | Post Run actions/checkout@v4 | 0.0 |
| test-track-b | Complete job | 0.0 |
| test-d14-hosted-api | Set up job | 1.0 |
| test-d14-hosted-api | Run actions/checkout@v4 | 4.0 |
| test-d14-hosted-api | Run actions/setup-python@v5 | 0.0 |
| test-d14-hosted-api | Cache pip dependency caches (#7612) | 8.0 |
| test-d14-hosted-api | Run ./.github/actions/install-cpu-torch | 21.0 |
| test-d14-hosted-api | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-d14-hosted-api | Install package + test extras | 35.0 |
| test-d14-hosted-api | Run the embedded_only marker selection (URI unset — | 690.0 |
| test-d14-hosted-api | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-d14-hosted-api | Upload D14 log (measurement artifact, | 1.0 |
| test-d14-hosted-api | Post Cache pip dependency caches (#7612) | 2.0 |
| test-d14-hosted-api | Post Run actions/setup-python@v5 | 0.0 |
| test-d14-hosted-api | Post Run actions/checkout@v4 | 0.0 |
| test-d14-hosted-api | Complete job | 0.0 |
| packs-compile | Set up job | 0.0 |
| packs-compile | Run actions/checkout@v4 | 4.0 |
| packs-compile | Run actions/setup-python@v5 | 0.0 |
| packs-compile | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| packs-compile | Install package | 24.0 |
| packs-compile | Whole-registry compile (all packs, zero validation errors) | 1.0 |
| packs-compile | Post Run actions/setup-python@v5 | 0.0 |
| packs-compile | Post Run actions/checkout@v4 | 0.0 |
| packs-compile | Complete job | 0.0 |
| test-concurrency-falkor | Set up job | 1.0 |
| test-concurrency-falkor | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-concurrency-falkor | Run actions/checkout@v4 | 5.0 |
| test-concurrency-falkor | Run actions/setup-python@v5 | 0.0 |
| test-concurrency-falkor | Restore pip dependency caches (#7612, RESTORE-ONLY — | 5.0 |
| test-concurrency-falkor | Run ./.github/actions/install-cpu-torch | 24.0 |
| test-concurrency-falkor | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-concurrency-falkor | Install package + test extras | 36.0 |
| test-concurrency-falkor | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-concurrency-falkor | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-concurrency-falkor | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-concurrency-falkor | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test-concurrency-falkor | Run live concurrency tests (real FalkorDB sidecar) | 28.0 |
| test-concurrency-falkor | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-concurrency-falkor | Upload pytest log (measurement artifact, | 1.0 |
| test-concurrency-falkor | Validate docker-compose.yml (ports + header edits) | 2.0 |
| test-concurrency-falkor | Docs-consistency guard (embedded must never be "default" again) | 0.0 |
| test-concurrency-falkor | Stop FalkorDB services (#6673) | 0.0 |
| test-concurrency-falkor | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test-concurrency-falkor | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-concurrency-falkor | Post Run actions/setup-python@v5 | 0.0 |
| test-concurrency-falkor | Post Run actions/checkout@v4 | 0.0 |
| test-concurrency-falkor | Complete job | 0.0 |
| test-slow (e) | Set up job | 3.0 |
| test-slow (e) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (e) | Run actions/checkout@v4 | 17.0 |
| test-slow (e) | Run actions/setup-python@v5 | 0.0 |
| test-slow (e) | Cache pip dependency caches (#7612) | 5.0 |
| test-slow (e) | Run ./.github/actions/install-cpu-torch | 22.0 |
| test-slow (e) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (e) | Install package + test extras | 30.0 |
| test-slow (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (e) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (e) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 9.0 |
| test-slow (e) | Compute docker URI (epic | 0.0 |
| test-slow (e) | Generate coverage manifest (slow legs — expected nodeids, epic | 10.0 |
| test-slow (e) | Run slow test suite — leg e (known-slow files, | 421.0 |
| test-slow (e) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (e) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (e) | Assert no redislite orphans (issue | 0.0 |
| test-slow (e) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (e) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (e) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (e) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (e) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (e) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (e) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (e) | Complete job | 0.0 |
| test-record-postgres | Set up job | 2.0 |
| test-record-postgres | Run actions/checkout@v4 | 17.0 |
| test-record-postgres | Run actions/setup-python@v5 | 1.0 |
| test-record-postgres | Restore pip dependency caches (#7612, RESTORE-ONLY — | 9.0 |
| test-record-postgres | Heal the pip prefix (pool-runner stash residue, | 2.0 |
| test-record-postgres | Install package + the postgres extra | 22.0 |
| test-record-postgres | Pin the PostgreSQL CLIENT to the servers' major (#12051) | 13.0 |
| test-record-postgres | Provision a throwaway Postgres on an ephemeral host port (#9551) | 13.0 |
| test-record-postgres | Provision the DRILL's scratch Postgres — a SECOND server (#9567 D8) | 1.0 |
| test-record-postgres | Run the record's Postgres legs (armed — | 210.0 |
| test-record-postgres | The DB legs RAN, not skipped (#9551) | 0.0 |
| test-record-postgres | Upload record-postgres log (measurement artifact) | 1.0 |
| test-record-postgres | Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 6.0 |
| test-record-postgres | Run the cache-graph declaration's end-to-end legs (#13337 — both stores) | 6.0 |
| test-record-postgres | Stop FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Upload the cache-graph end-to-end log (#13337) | 2.0 |
| test-record-postgres | Stop Postgres (#9551) | 0.0 |
| test-record-postgres | Stop the drill's scratch Postgres (#9567 D8) | 0.0 |
| test-record-postgres | Post Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Post Run actions/setup-python@v5 | 0.0 |
| test-record-postgres | Post Run actions/checkout@v4 | 0.0 |
| test-record-postgres | Complete job | 1.0 |
| test-carve-out (b) | Set up job | 1.0 |
| test-carve-out (b) | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out (b) | Run actions/checkout@v4 | 4.0 |
| test-carve-out (b) | Run actions/setup-python@v5 | 1.0 |
| test-carve-out (b) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 4.0 |
| test-carve-out (b) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test-carve-out (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (b) | Install package + test extras | 37.0 |
| test-carve-out (b) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-carve-out (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-carve-out (b) | Generate coverage manifest (carve-out — expected nodeids, epic | 16.0 |
| test-carve-out (b) | Run carve-out suite (embedded, URI unset — E2E-4) | 455.0 |
| test-carve-out (b) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 7.0 |
| test-carve-out (b) | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (b) | Assert no redislite orphans (issue | 0.0 |
| test-carve-out (b) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (b) | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out (b) | Complete job | 0.0 |
| test-slow (d) | Set up job | 2.0 |
| test-slow (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (d) | Run actions/checkout@v4 | 16.0 |
| test-slow (d) | Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Cache pip dependency caches (#7612) | 4.0 |
| test-slow (d) | Run ./.github/actions/install-cpu-torch | 19.0 |
| test-slow (d) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (d) | Install package + test extras | 27.0 |
| test-slow (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (d) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (d) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test-slow (d) | Compute docker URI (epic | 0.0 |
| test-slow (d) | Generate coverage manifest (slow legs — expected nodeids, epic | 12.0 |
| test-slow (d) | Run slow test suite — leg d (known-slow files, | 521.0 |
| test-slow (d) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (d) | Assert no redislite orphans (issue | 0.0 |
| test-slow (d) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (d) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (d) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (d) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (d) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (d) | Complete job | 0.0 |
| test-slow (a) | Set up job | 1.0 |
| test-slow (a) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (a) | Run actions/checkout@v4 | 3.0 |
| test-slow (a) | Run actions/setup-python@v5 | 0.0 |
| test-slow (a) | Cache pip dependency caches (#7612) | 6.0 |
| test-slow (a) | Run ./.github/actions/install-cpu-torch | 17.0 |
| test-slow (a) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (a) | Install package + test extras | 29.0 |
| test-slow (a) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (a) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (a) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test-slow (a) | Compute docker URI (epic | 0.0 |
| test-slow (a) | Generate coverage manifest (slow legs — expected nodeids, epic | 6.0 |
| test-slow (a) | Run slow test suite — leg a (known-slow files, | 349.0 |
| test-slow (a) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (a) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (a) | Assert no redislite orphans (issue | 0.0 |
| test-slow (a) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (a) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (a) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (a) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (a) | Post Cache pip dependency caches (#7612) | 4.0 |
| test-slow (a) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (a) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (a) | Complete job | 0.0 |
| test-carve-out | Set up job | 1.0 |
| test-carve-out | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out | Run actions/checkout@v4 | 4.0 |
| test-carve-out | Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Restore pip dependency caches (#7612, RESTORE-ONLY — | 7.0 |
| test-carve-out | Run ./.github/actions/install-cpu-torch | 16.0 |
| test-carve-out | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out | Install package + test extras | 27.0 |
| test-carve-out | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-carve-out | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 3.0 |
| test-carve-out | Generate coverage manifest (carve-out — expected nodeids, epic | 10.0 |
| test-carve-out | Run carve-out suite (embedded, URI unset — E2E-4) | 548.0 |
| test-carve-out | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 4.0 |
| test-carve-out | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out | Assert no redislite orphans (issue | 0.0 |
| test-carve-out | Upload carve-out log (measurement artifact, | 2.0 |
| test-carve-out | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out | Complete job | 0.0 |
| test-slow (b) | Set up job | 2.0 |
| test-slow (b) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (b) | Run actions/checkout@v4 | 4.0 |
| test-slow (b) | Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Cache pip dependency caches (#7612) | 8.0 |
| test-slow (b) | Run ./.github/actions/install-cpu-torch | 27.0 |
| test-slow (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (b) | Install package + test extras | 41.0 |
| test-slow (b) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-slow (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-slow (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-slow (b) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (b) | Compute docker URI (epic | 0.0 |
| test-slow (b) | Generate coverage manifest (slow legs — expected nodeids, epic | 16.0 |
| test-slow (b) | Run slow test suite — leg b (known-slow files, | 689.0 |
| test-slow (b) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (b) | Dump tolerated tempdir-cleanup leaks (issue | 1.0 |
| test-slow (b) | Assert no redislite orphans (issue | 0.0 |
| test-slow (b) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (b) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test-slow (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (b) | Post Cache pip dependency caches (#7612) | 2.0 |
| test-slow (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (b) | Complete job | 0.0 |
| test-slow (c) | Set up job | 3.0 |
| test-slow (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (c) | Run actions/checkout@v4 | 7.0 |
| test-slow (c) | Run actions/setup-python@v5 | 1.0 |
| test-slow (c) | Cache pip dependency caches (#7612) | 10.0 |
| test-slow (c) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test-slow (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (c) | Install package + test extras | 29.0 |
| test-slow (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-slow (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (c) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 100.0 |
| test-slow (c) | Compute docker URI (epic | 0.0 |
| test-slow (c) | Generate coverage manifest (slow legs — expected nodeids, epic | 9.0 |
| test-slow (c) | Run slow test suite — leg c (known-slow files, | 510.0 |
| test-slow (c) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (c) | Assert no redislite orphans (issue | 0.0 |
| test-slow (c) | Upload pytest log (measurement artifact, | 2.0 |
| test-slow (c) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (c) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (c) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (c) | Complete job | 0.0 |
| test-carve-out (c) | Set up job | 1.0 |
| test-carve-out (c) | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out (c) | Run actions/checkout@v4 | 3.0 |
| test-carve-out (c) | Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 5.0 |
| test-carve-out (c) | Run ./.github/actions/install-cpu-torch | 19.0 |
| test-carve-out (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (c) | Install package + test extras | 29.0 |
| test-carve-out (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-carve-out (c) | Generate coverage manifest (carve-out — expected nodeids, epic | 9.0 |
| test-carve-out (c) | Run carve-out suite (embedded, URI unset — E2E-4) | 554.0 |
| test-carve-out (c) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 5.0 |
| test-carve-out (c) | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (c) | Assert no redislite orphans (issue | 0.0 |
| test-carve-out (c) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out (c) | Complete job | 0.0 |
| test (e) | Set up job | 1.0 |
| test (e) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (e) | Run actions/checkout@v4 | 14.0 |
| test (e) | Run actions/setup-python@v5 | 0.0 |
| test (e) | Run actions/setup-node@v4 | 0.0 |
| test (e) | Restore pip dependency cache (#7612, read-only — | 7.0 |
| test (e) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (e) | Run ./.github/actions/install-cpu-torch | 25.0 |
| test (e) | Install package + test extras | 42.0 |
| test (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (e) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test (e) | Compute docker URI (epic | 0.0 |
| test (e) | Generate coverage manifest (expected nodeids, epic | 75.0 |
| test (e) | Canary producer (epic | 0.0 |
| test (e) | Restore pytest last-failed state (#6142) | 0.0 |
| test (e) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (e) | Run fast test suite (slow files run in the test-slow job) | 1238.0 |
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
| test (e) | Post Run actions/checkout@v4 | 1.0 |
| test (e) | Complete job | 0.0 |
| test (f) | Set up job | 5.0 |
| test (f) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (f) | Run actions/checkout@v4 | 2.0 |
| test (f) | Run actions/setup-python@v5 | 0.0 |
| test (f) | Run actions/setup-node@v4 | 1.0 |
| test (f) | Restore pip dependency cache (#7612, read-only — | 37.0 |
| test (f) | Restore uv dependency cache (#7612, read-only — | 18.0 |
| test (f) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (f) | Install package + test extras | 4.0 |
| test (f) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (f) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 5.0 |
| test (f) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test (f) | Provision FalkorDB services on ephemeral host ports (#6673) | 5.0 |
| test (f) | Compute docker URI (epic | 0.0 |
| test (f) | Generate coverage manifest (expected nodeids, epic | 75.0 |
| test (f) | Canary producer (epic | 0.0 |
| test (f) | Restore pytest last-failed state (#6142) | 0.0 |
| test (f) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (f) | Run fast test suite (slow files run in the test-slow job) | 1620.0 |
| test (f) | Save pytest last-failed state (#6142) | 0.0 |
| test (f) | Upload pytest log (measurement artifact, | 2.0 |
| test (f) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (f) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (f) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (f) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (f) | Assert no redislite orphans (issue | 0.0 |
| test (f) | Stop FalkorDB services (#6673) | 4.0 |
| test (f) | Prune the uv cache before saving it (#11063) | 10.0 |
| test (f) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (f) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (f) | Post Run actions/setup-node@v4 | 0.0 |
| test (f) | Post Run actions/setup-python@v5 | 0.0 |
| test (f) | Post Run actions/checkout@v4 | 1.0 |
| test (f) | Complete job | 0.0 |
| test (c) | Set up job | 1.0 |
| test (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (c) | Run actions/checkout@v4 | 4.0 |
| test (c) | Run actions/setup-python@v5 | 0.0 |
| test (c) | Run actions/setup-node@v4 | 1.0 |
| test (c) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (c) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (c) | Run ./.github/actions/install-cpu-torch | 24.0 |
| test (c) | Install package + test extras | 39.0 |
| test (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (c) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 0.0 |
| test (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 14.0 |
| test (c) | Compute docker URI (epic | 0.0 |
| test (c) | Generate coverage manifest (expected nodeids, epic | 48.0 |
| test (c) | Canary producer (epic | 1.0 |
| test (c) | Restore pytest last-failed state (#6142) | 0.0 |
| test (c) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (c) | Run fast test suite (slow files run in the test-slow job) | 951.0 |
| test (c) | Save pytest last-failed state (#6142) | 0.0 |
| test (c) | Upload pytest log (measurement artifact, | 1.0 |
| test (c) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (c) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (c) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (c) | Assert no redislite orphans (issue | 0.0 |
| test (c) | Stop FalkorDB services (#6673) | 0.0 |
| test (c) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (c) | Save uv dependency cache (#11063, BOUNDED) | 3.0 |
| test (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (c) | Post Run actions/setup-node@v4 | 0.0 |
| test (c) | Post Run actions/setup-python@v5 | 0.0 |
| test (c) | Post Run actions/checkout@v4 | 0.0 |
| test (c) | Complete job | 0.0 |
| test (a) | Set up job | 3.0 |
| test (a) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (a) | Run actions/checkout@v4 | 8.0 |
| test (a) | Run actions/setup-python@v5 | 0.0 |
| test (a) | Run actions/setup-node@v4 | 5.0 |
| test (a) | Restore pip dependency cache (#7612, read-only — | 10.0 |
| test (a) | Restore uv dependency cache (#7612, read-only — | 6.0 |
| test (a) | Run ./.github/actions/install-cpu-torch | 20.0 |
| test (a) | Install package + test extras | 30.0 |
| test (a) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (a) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 2.0 |
| test (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 12.0 |
| test (a) | Compute docker URI (epic | 0.0 |
| test (a) | Generate coverage manifest (expected nodeids, epic | 37.0 |
| test (a) | Canary producer (epic | 0.0 |
| test (a) | Restore pytest last-failed state (#6142) | 0.0 |
| test (a) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (a) | Run fast test suite (slow files run in the test-slow job) | 583.0 |
| test (a) | Save pytest last-failed state (#6142) | 0.0 |
| test (a) | Upload pytest log (measurement artifact, | 2.0 |
| test (a) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (a) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (a) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (a) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (a) | Assert no redislite orphans (issue | 0.0 |
| test (a) | Stop FalkorDB services (#6673) | 0.0 |
| test (a) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (a) | Save uv dependency cache (#11063, BOUNDED) | 5.0 |
| test (a) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (a) | Post Run actions/setup-node@v4 | 0.0 |
| test (a) | Post Run actions/setup-python@v5 | 0.0 |
| test (a) | Post Run actions/checkout@v4 | 0.0 |
| test (a) | Complete job | 0.0 |
| test (h) | Set up job | 5.0 |
| test (h) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (h) | Run actions/checkout@v4 | 1.0 |
| test (h) | Run actions/setup-python@v5 | 1.0 |
| test (h) | Run actions/setup-node@v4 | 0.0 |
| test (h) | Restore pip dependency cache (#7612, read-only — | 21.0 |
| test (h) | Restore uv dependency cache (#7612, read-only — | 16.0 |
| test (h) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (h) | Install package + test extras | 4.0 |
| test (h) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (h) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (h) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (h) | Provision FalkorDB services on ephemeral host ports (#6673) | 6.0 |
| test (h) | Compute docker URI (epic | 0.0 |
| test (h) | Generate coverage manifest (expected nodeids, epic | 72.0 |
| test (h) | Canary producer (epic | 0.0 |
| test (h) | Restore pytest last-failed state (#6142) | 0.0 |
| test (h) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (h) | Run fast test suite (slow files run in the test-slow job) | 1545.0 |
| test (h) | Save pytest last-failed state (#6142) | 0.0 |
| test (h) | Upload pytest log (measurement artifact, | 2.0 |
| test (h) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (h) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (h) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (h) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (h) | Assert no redislite orphans (issue | 0.0 |
| test (h) | Stop FalkorDB services (#6673) | 1.0 |
| test (h) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (h) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (h) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (h) | Post Run actions/setup-node@v4 | 0.0 |
| test (h) | Post Run actions/setup-python@v5 | 0.0 |
| test (h) | Post Run actions/checkout@v4 | 0.0 |
| test (h) | Complete job | 0.0 |
| test (d) | Set up job | 5.0 |
| test (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (d) | Run actions/checkout@v4 | 2.0 |
| test (d) | Run actions/setup-python@v5 | 0.0 |
| test (d) | Run actions/setup-node@v4 | 0.0 |
| test (d) | Restore pip dependency cache (#7612, read-only — | 23.0 |
| test (d) | Restore uv dependency cache (#7612, read-only — | 15.0 |
| test (d) | Run ./.github/actions/install-cpu-torch | 2.0 |
| test (d) | Install package + test extras | 6.0 |
| test (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (d) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 5.0 |
| test (d) | Compute docker URI (epic | 0.0 |
| test (d) | Generate coverage manifest (expected nodeids, epic | 84.0 |
| test (d) | Canary producer (epic | 1.0 |
| test (d) | Restore pytest last-failed state (#6142) | 0.0 |
| test (d) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (d) | Run fast test suite (slow files run in the test-slow job) | 1485.0 |
| test (d) | Save pytest last-failed state (#6142) | 0.0 |
| test (d) | Upload pytest log (measurement artifact, | 2.0 |
| test (d) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (d) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (d) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (d) | Assert no redislite orphans (issue | 0.0 |
| test (d) | Stop FalkorDB services (#6673) | 1.0 |
| test (d) | Prune the uv cache before saving it (#11063) | 10.0 |
| test (d) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (d) | Post Run actions/setup-node@v4 | 0.0 |
| test (d) | Post Run actions/setup-python@v5 | 0.0 |
| test (d) | Post Run actions/checkout@v4 | 0.0 |
| test (d) | Complete job | 0.0 |
| test (i) | Set up job | 2.0 |
| test (i) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (i) | Run actions/checkout@v4 | 17.0 |
| test (i) | Run actions/setup-python@v5 | 0.0 |
| test (i) | Run actions/setup-node@v4 | 4.0 |
| test (i) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (i) | Restore uv dependency cache (#7612, read-only — | 2.0 |
| test (i) | Run ./.github/actions/install-cpu-torch | 20.0 |
| test (i) | Install package + test extras | 32.0 |
| test (i) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (i) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (i) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (i) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test (i) | Compute docker URI (epic | 0.0 |
| test (i) | Generate coverage manifest (expected nodeids, epic | 47.0 |
| test (i) | Canary producer (epic | 0.0 |
| test (i) | Restore pytest last-failed state (#6142) | 0.0 |
| test (i) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (i) | Run fast test suite (slow files run in the test-slow job) | 830.0 |
| test (i) | Save pytest last-failed state (#6142) | 0.0 |
| test (i) | Upload pytest log (measurement artifact, | 1.0 |
| test (i) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (i) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (i) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (i) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (i) | Assert no redislite orphans (issue | 0.0 |
| test (i) | Stop FalkorDB services (#6673) | 0.0 |
| test (i) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (i) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (i) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (i) | Post Run actions/setup-node@v4 | 0.0 |
| test (i) | Post Run actions/setup-python@v5 | 0.0 |
| test (i) | Post Run actions/checkout@v4 | 1.0 |
| test (i) | Complete job | 0.0 |
| test (g) | Set up job | 2.0 |
| test (g) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (g) | Run actions/checkout@v4 | 16.0 |
| test (g) | Run actions/setup-python@v5 | 1.0 |
| test (g) | Run actions/setup-node@v4 | 3.0 |
| test (g) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (g) | Restore uv dependency cache (#7612, read-only — | 4.0 |
| test (g) | Run ./.github/actions/install-cpu-torch | 26.0 |
| test (g) | Install package + test extras | 43.0 |
| test (g) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (g) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (g) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (g) | Provision FalkorDB services on ephemeral host ports (#6673) | 9.0 |
| test (g) | Compute docker URI (epic | 0.0 |
| test (g) | Generate coverage manifest (expected nodeids, epic | 70.0 |
| test (g) | Canary producer (epic | 0.0 |
| test (g) | Restore pytest last-failed state (#6142) | 0.0 |
| test (g) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (g) | Run fast test suite (slow files run in the test-slow job) | 1224.0 |
| test (g) | Save pytest last-failed state (#6142) | 0.0 |
| test (g) | Upload pytest log (measurement artifact, | 1.0 |
| test (g) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (g) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (g) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (g) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (g) | Assert no redislite orphans (issue | 0.0 |
| test (g) | Stop FalkorDB services (#6673) | 0.0 |
| test (g) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (g) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (g) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (g) | Post Run actions/setup-node@v4 | 0.0 |
| test (g) | Post Run actions/setup-python@v5 | 0.0 |
| test (g) | Post Run actions/checkout@v4 | 0.0 |
| test (g) | Complete job | 0.0 |
| test (j) | Set up job | 6.0 |
| test (j) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (j) | Run actions/checkout@v4 | 2.0 |
| test (j) | Run actions/setup-python@v5 | 0.0 |
| test (j) | Run actions/setup-node@v4 | 0.0 |
| test (j) | Restore pip dependency cache (#7612, read-only — | 23.0 |
| test (j) | Restore uv dependency cache (#7612, read-only — | 13.0 |
| test (j) | Run ./.github/actions/install-cpu-torch | 2.0 |
| test (j) | Install package + test extras | 4.0 |
| test (j) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (j) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (j) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 7.0 |
| test (j) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (j) | Compute docker URI (epic | 0.0 |
| test (j) | Generate coverage manifest (expected nodeids, epic | 70.0 |
| test (j) | Canary producer (epic | 0.0 |
| test (j) | Restore pytest last-failed state (#6142) | 0.0 |
| test (j) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (j) | Run fast test suite (slow files run in the test-slow job) | 1406.0 |
| test (j) | Save pytest last-failed state (#6142) | 0.0 |
| test (j) | Upload pytest log (measurement artifact, | 2.0 |
| test (j) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (j) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (j) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (j) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (j) | Assert no redislite orphans (issue | 0.0 |
| test (j) | Stop FalkorDB services (#6673) | 1.0 |
| test (j) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (j) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (j) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (j) | Post Run actions/setup-node@v4 | 0.0 |
| test (j) | Post Run actions/setup-python@v5 | 0.0 |
| test (j) | Post Run actions/checkout@v4 | 0.0 |
| test (j) | Complete job | 0.0 |
| test (k) | Set up job | 1.0 |
| test (k) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (k) | Run actions/checkout@v4 | 14.0 |
| test (k) | Run actions/setup-python@v5 | 1.0 |
| test (k) | Run actions/setup-node@v4 | 0.0 |
| test (k) | Restore pip dependency cache (#7612, read-only — | 6.0 |
| test (k) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (k) | Run ./.github/actions/install-cpu-torch | 26.0 |
| test (k) | Install package + test extras | 45.0 |
| test (k) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (k) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 2.0 |
| test (k) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (k) | Provision FalkorDB services on ephemeral host ports (#6673) | 7.0 |
| test (k) | Compute docker URI (epic | 0.0 |
| test (k) | Generate coverage manifest (expected nodeids, epic | 87.0 |
| test (k) | Canary producer (epic | 0.0 |
| test (k) | Restore pytest last-failed state (#6142) | 0.0 |
| test (k) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (k) | Run fast test suite (slow files run in the test-slow job) | 1238.0 |
| test (k) | Save pytest last-failed state (#6142) | 0.0 |
| test (k) | Upload pytest log (measurement artifact, | 1.0 |
| test (k) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (k) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (k) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (k) | Dump tolerated tempdir-cleanup leaks (issue | 1.0 |
| test (k) | Assert no redislite orphans (issue | 0.0 |
| test (k) | Stop FalkorDB services (#6673) | 0.0 |
| test (k) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (k) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (k) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (k) | Post Run actions/setup-node@v4 | 0.0 |
| test (k) | Post Run actions/setup-python@v5 | 0.0 |
| test (k) | Post Run actions/checkout@v4 | 1.0 |
| test (k) | Complete job | 0.0 |
| test (l) | Set up job | 3.0 |
| test (l) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (l) | Run actions/checkout@v4 | 16.0 |
| test (l) | Run actions/setup-python@v5 | 0.0 |
| test (l) | Run actions/setup-node@v4 | 4.0 |
| test (l) | Restore pip dependency cache (#7612, read-only — | 4.0 |
| test (l) | Restore uv dependency cache (#7612, read-only — | 2.0 |
| test (l) | Run ./.github/actions/install-cpu-torch | 21.0 |
| test (l) | Install package + test extras | 31.0 |
| test (l) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (l) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 0.0 |
| test (l) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (l) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test (l) | Compute docker URI (epic | 0.0 |
| test (l) | Generate coverage manifest (expected nodeids, epic | 45.0 |
| test (l) | Canary producer (epic | 0.0 |
| test (l) | Restore pytest last-failed state (#6142) | 0.0 |
| test (l) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (l) | Run fast test suite (slow files run in the test-slow job) | 1098.0 |
| test (l) | Save pytest last-failed state (#6142) | 0.0 |
| test (l) | Upload pytest log (measurement artifact, | 1.0 |
| test (l) | Upload canary-producer artifacts (producer shard only, | 1.0 |
| test (l) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (l) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (l) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (l) | Assert no redislite orphans (issue | 0.0 |
| test (l) | Stop FalkorDB services (#6673) | 0.0 |
| test (l) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (l) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (l) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (l) | Post Run actions/setup-node@v4 | 0.0 |
| test (l) | Post Run actions/setup-python@v5 | 0.0 |
| test (l) | Post Run actions/checkout@v4 | 0.0 |
| test (l) | Complete job | 0.0 |
| test (b) | Set up job | 5.0 |
| test (b) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (b) | Run actions/checkout@v4 | 3.0 |
| test (b) | Run actions/setup-python@v5 | 1.0 |
| test (b) | Run actions/setup-node@v4 | 0.0 |
| test (b) | Restore pip dependency cache (#7612, read-only — | 27.0 |
| test (b) | Restore uv dependency cache (#7612, read-only — | 16.0 |
| test (b) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (b) | Install package + test extras | 5.0 |
| test (b) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (b) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 8.0 |
| test (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 8.0 |
| test (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 11.0 |
| test (b) | Compute docker URI (epic | 0.0 |
| test (b) | Generate coverage manifest (expected nodeids, epic | 74.0 |
| test (b) | Canary producer (epic | 0.0 |
| test (b) | Restore pytest last-failed state (#6142) | 0.0 |
| test (b) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (b) | Run fast test suite (slow files run in the test-slow job) | 1375.0 |
| test (b) | Save pytest last-failed state (#6142) | 0.0 |
| test (b) | Upload pytest log (measurement artifact, | 3.0 |
| test (b) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (b) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (b) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (b) | Assert no redislite orphans (issue | 0.0 |
| test (b) | Stop FalkorDB services (#6673) | 1.0 |
| test (b) | Prune the uv cache before saving it (#11063) | 10.0 |
| test (b) | Save uv dependency cache (#11063, BOUNDED) | 6.0 |
| test (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (b) | Post Run actions/setup-node@v4 | 0.0 |
| test (b) | Post Run actions/setup-python@v5 | 0.0 |
| test (b) | Post Run actions/checkout@v4 | 0.0 |
| test (b) | Complete job | 1.0 |
| ci-introduced-failure | Set up job | 0.0 |
| ci-introduced-failure | Run actions/checkout@v4 | 14.0 |
| ci-introduced-failure | Check out the shared CI predicate (pinned, | 4.0 |
| ci-introduced-failure | Runner tool contract — provide gh (#9018) | 0.0 |
| ci-introduced-failure | Was a leg's failure introduced by this PR? (#9984) | 0.0 |
| ci-introduced-failure | Post Check out the shared CI predicate (pinned, | 0.0 |
| ci-introduced-failure | Post Run actions/checkout@v4 | 0.0 |
| ci-introduced-failure | Complete job | 0.0 |
| canary-streak | Set up job | 1.0 |
| canary-streak | Run actions/checkout@v4 | 14.0 |
| canary-streak | Run actions/setup-python@v5 | 0.0 |
| canary-streak | Runner tool contract — provide gh (#9018) | 1.0 |
| canary-streak | Download producer-shard artifacts (the P1-7 canary contract) | 1.0 |
| canary-streak | Download previous streak artifact (chain continuity) | 2.0 |
| canary-streak | Classify run + update the canary streak (epic | 0.0 |
| canary-streak | Upload canary streak artifact | 2.0 |
| canary-streak | Post canary-streak summary | 0.0 |
| canary-streak | Post Run actions/setup-python@v5 | 0.0 |
| canary-streak | Post Run actions/checkout@v4 | 0.0 |
| canary-streak | Complete job | 0.0 |
| python-ci-gate | Set up job | 0.0 |
| python-ci-gate | Aggregate matrix result | 0.0 |
| python-ci-gate | Complete job | 1.0 |

## Per-file durations (aggregated from --durations=15, slowest tests only)

> Derived, not measured: top-15 slowest tests per job grouped by file. Files whose
> tests are all below the top-15 cutoff are invisible; red runs are truncated by
> `--maxfail=20`. Use for relative regression detection, not absolute budgets.

| File | Tests measured | Total (s) | Max (s) |
|---|---|---|---|
| test_main_guards.py | 3 | 24.9 | 16.1 |
| test_w4_why_enrichment.py | 1 | 8.2 | 8.2 |
| test_longmem_usage_e2e.py | 1 | 8.2 | 8.2 |
| test_battery_corpus.py | 1 | 7.9 | 7.9 |
| test_incident_kinds.py | 1 | 7.0 | 7.0 |
| test_session_schema_3554.py | 1 | 6.8 | 6.8 |
| test_15761_slice2_documents_and_urls.py | 2 | 11.2 | 5.6 |
| test_10017_turn_carrier_replay.py | 1 | 5.3 | 5.3 |
| test_boot_regressions.py | 1 | 5.2 | 5.2 |
| test_2952_write_path_determinism.py | 2 | 8.3 | 4.4 |
| test_15948_continuity_harnesses.py | 1 | 4.2 | 4.2 |
| test_projection_version_gate.py | 1 | 40.0 | 40.0 |
| test_ci_storage_retention.py | 1 | 20.0 | 20.0 |
| test_battery_exposure_liveness.py | 1 | 15.3 | 15.3 |
| test_webhook_delivery.py | 1 | 10.8 | 10.8 |
| test_13998_capacity_notice.py | 3 | 24.9 | 10.0 |
| test_10017_cache_tier.py | 1 | 9.9 | 9.9 |
| test_longmem_rerank.py | 3 | 27.2 | 9.8 |
| test_embed_writer_register_contract.py | 1 | 9.2 | 9.2 |
| test_pack_manifest_store_extraction.py | 2 | 15.5 | 8.7 |
| test_mergify_config_guard.py | 1 | 8.2 | 8.2 |
| test_github_indexer.py | 10 | 188.1 | 59.6 |
| test_oauth_consent_bridge.py | 1 | 21.9 | 21.9 |
| test_derived_names.py | 2 | 27.6 | 15.2 |
| test_injection_eval_verdict.py | 2 | 15.7 | 8.1 |
| test_fork_pr_pool_guard.py | 1 | 39.3 | 39.3 |
| test_embedded_lifecycle.py | 9 | 87.2 | 12.1 |
| test_guard.py | 1 | 8.1 | 8.1 |
| test_13528_read_never_blocks_on_embedder.py | 4 | 31.3 | 7.8 |
| test_smoke_embedded.py | 1 | 43.9 | 43.9 |
| test_embedded_concurrency.py | 4 | 72.3 | 38.7 |
| test_reaper.py | 11 | 85.9 | 14.4 |
| test_4921_construct_lock.py | 3 | 106.8 | 60.0 |
| test_longmem_runner.py | 5 | 54.8 | 23.9 |
| test_runner_tool_contract.py | 1 | 11.6 | 11.6 |
| test_10121_recency_tie.py | 1 | 9.3 | 9.3 |
| test_graph_integrity_gate.py | 1 | 6.6 | 6.6 |
| test_fork_safety_3845.py | 1 | 6.4 | 6.4 |
| test_migrate_db.py | 3 | 18.1 | 6.4 |
| test_event_store.py | 2 | 9.8 | 6.9 |
| test_dod_5090_probe.py | 4 | 92.1 | 40.5 |
| test_9567_record_capstone.py | 1 | 33.7 | 33.7 |
| test_bounded_raw_clients_3065.py | 3 | 32.6 | 14.4 |
| test_capture_loop_responsiveness.py | 1 | 13.3 | 13.3 |
| test_rerank_pool.py | 1 | 12.4 | 12.4 |
| test_14192_read_wave_tool.py | 1 | 11.9 | 11.9 |
| test_cost_dimensions.py | 1 | 9.4 | 9.4 |
| test_10368_terminal_create_fold.py | 1 | 8.1 | 8.1 |
| test_gmm_proofs.py | 2 | 15.5 | 8.1 |
| test_body_cap_sweep.py | 2 | 120.5 | 60.2 |
| test_14002_record_only_journal.py | 3 | 75.9 | 57.7 |
| test_quota.py | 1 | 21.4 | 21.4 |
| test_4314_inert_hooks.py | 1 | 20.1 | 20.1 |
| test_11702_absent_belief_state.py | 1 | 19.5 | 19.5 |
| test_10000_turns_record_only.py | 1 | 11.6 | 11.6 |
| test_usage_signal.py | 3 | 24.4 | 9.4 |
| test_writer_inventory.py | 1 | 7.1 | 7.1 |
| test_epic903_staleness.py | 1 | 6.1 | 6.1 |
| test_s2_decision_seam_5087.py | 1 | 5.9 | 5.9 |
| test_uri_requiring_selection.py | 1 | 206.0 | 206.0 |
| test_14232_ingest_ack_split.py | 1 | 62.2 | 62.2 |
| test_11641_runtime_vector_label.py | 1 | 36.0 | 36.0 |
| test_11609_structural_blockers.py | 4 | 122.5 | 33.4 |
| test_wipe_server.py | 2 | 41.7 | 22.2 |
| test_orchestrator_harness_retained.py | 2 | 38.4 | 20.1 |
| test_10892_served_liveness.py | 1 | 16.3 | 16.3 |
| test_tool_registry.py | 1 | 11.6 | 11.6 |
| test_11808_capture_relation_receipt.py | 1 | 8.8 | 8.8 |
| test_metering_capture_usage_reader.py | 1 | 8.3 | 8.3 |
| test_14125_retired_name_calls.py | 2 | 177.5 | 120.7 |
| test_deploy_workflow.py | 1 | 43.8 | 43.8 |
| test_extractor_cost_measure.py | 3 | 37.2 | 16.7 |
| test_pi_capture_hooks.py | 1 | 15.8 | 15.8 |
| test_longmem_reader_pinning.py | 1 | 15.6 | 15.6 |
| test_8447_truncation_marker.py | 4 | 46.2 | 15.2 |
| test_acl_graph_users.py | 1 | 12.2 | 12.2 |
| test_15736_identity_residuals.py | 1 | 10.7 | 10.7 |
| test_ep_local_395.py | 1 | 9.5 | 9.5 |
| test_ci_import_closure.py | 1 | 61.6 | 61.6 |
| test_uri_env_mutations_declared.py | 3 | 78.4 | 40.8 |
| test_8066_served_skill_relay_ratchet.py | 1 | 38.9 | 38.9 |
| test_pi_volunteer_seam.py | 8 | 100.0 | 16.4 |
| test_kind_eval_set.py | 1 | 12.4 | 12.4 |
| test_10000_source_prose.py | 1 | 11.7 | 11.7 |
| test_9078_record_written_by_production_path.py | 2 | 50.2 | 25.3 |
| test_destructive_wipe_guard.py | 1 | 25.3 | 25.3 |
| test_github_index_lifecycle.py | 1 | 15.0 | 15.0 |
| test_ci_timing.py | 7 | 57.0 | 11.9 |
| test_env_truthy.py | 2 | 20.6 | 10.6 |
| test_cypher_inventory_write_safety.py | 1 | 7.5 | 7.5 |
| test_12901_wave2_control_plane.py | 1 | 5.9 | 5.9 |
| test_openclaw_seam.py | 1 | 23.9 | 23.9 |
| test_session_verify.py | 5 | 85.3 | 21.0 |
| test_store_sync_worker.py | 5 | 97.4 | 19.9 |
| test_retrieval.py | 1 | 12.6 | 12.6 |
| test_14936_document_extraction.py | 1 | 12.4 | 12.4 |
| test_retention_promise.py | 1 | 11.9 | 11.9 |
| test_ci_preview_isolation.py | 1 | 10.5 | 10.5 |
| test_13093_entity_door.py | 1 | 68.1 | 68.1 |
| test_9124_declared_live_doors.py | 4 | 110.6 | 64.0 |
| test_tmpdir_hygiene_4096.py | 1 | 32.6 | 32.6 |
| test_state_value_verbatim_10360.py | 1 | 20.5 | 20.5 |
| test_13629_entity_vector_retire.py | 3 | 49.8 | 18.4 |
| test_capture_secret_redaction_4911.py | 1 | 14.3 | 14.3 |
| test_why_layer_rate.py | 3 | 37.1 | 12.5 |
| test_5142_ontology_record.py | 1 | 12.3 | 12.3 |
| test_14919_rest_ingest.py | 2 | 120.2 | 60.1 |
| test_11935_reasoning_loop_capstone.py | 1 | 16.3 | 16.3 |
| test_10047_record_every_lane.py | 1 | 13.0 | 13.0 |
| test_website_static.py | 1 | 11.9 | 11.9 |
| test_entity_identity.py | 1 | 8.8 | 8.8 |
| test_8057_probe_embedder_mask.py | 1 | 8.8 | 8.8 |
| test_tripwire.py | 1 | 8.3 | 8.3 |
| test_from_uri_userinfo.py | 1 | 6.3 | 6.3 |
| test_7951_write_doors.py | 1 | 5.9 | 5.9 |
| test_decide.py | 1 | 5.9 | 5.9 |
| test_archive.py | 2 | 11.1 | 5.8 |
| test_6211_ep_anchor.py | 1 | 5.5 | 5.5 |
| test_epic903_lifecycle.py | 1 | 5.2 | 5.2 |
| test_surface_manifest.py | 7 | 88.0 | 26.5 |
| test_ep_selector.py | 1 | 17.4 | 17.4 |
| test_9649_update_entity_point_lifecycle.py | 1 | 4.6 | 4.6 |
| test_extractor_v2.py | 2 | 8.2 | 4.4 |
| test_embedded_evidence.py | 4 | 12.8 | 3.4 |
| test_graph_diagnostics.py | 2 | 30.5 | 20.5 |
| test_ingest_v2_consolidation.py | 1 | 18.0 | 18.0 |
| test_11653_s3_hold_not_add.py | 2 | 18.0 | 11.7 |
| test_ingest_mode.py | 1 | 11.5 | 11.5 |
| test_epic903_warmstart.py | 7 | 66.3 | 11.5 |
| test_hosted_api.py | 2 | 15.3 | 9.0 |
| test_battery_setup.py | 5 | 124.8 | 55.3 |
| test_pack_shipping_wheel.py | 1 | 38.2 | 20.1 |
| test_epic903_scheduler.py | 1 | 17.7 | 17.7 |
| test_client_surface.py | 1 | 14.8 | 14.8 |
| test_graphcopy_boolean_index_3154.py | 1 | 10.1 | 10.1 |
| test_commit_endpoint.py | 1 | 6.0 | 6.0 |
| test_abuse_integration.py | 3 | 14.8 | 5.4 |
| test_10371_nonpoint_lifecycle_guard.py | 1 | 4.2 | 4.2 |
| test_source_inheritance_own.py | 4 | 53.3 | 38.6 |
| test_ci_selection.py | 5 | 39.5 | 16.0 |
| test_index_directory.py | 3 | 12.8 | 6.6 |
| test_capture_session.py | 1 | 5.2 | 5.2 |
| test_12592_supersede_door.py | 1 | 4.7 | 4.7 |
| test_13685_entity_vector_backfill.py | 1 | 3.4 | 3.4 |
| test_skip_guard.py | 3 | 49.0 | 16.5 |
| test_platform_seams.py | 4 | 43.9 | 13.6 |
| test_relationships_bounded.py | 3 | 28.3 | 10.0 |
| test_hosted_volunteer_context.py | 1 | 9.6 | 9.6 |
| test_markers.py | 2 | 15.3 | 8.5 |

## Outcome (suite totals across jobs)

- passed: **66544** · failed: **59** · error: **0** · skipped: **360** · xfailed: 16 · xpassed: 0
- watchdog-killed mid-suite: yes

## Flake signal

> Proxy: failed-test lists from consecutive weekly samples. A test that failed in one
> sample and is absent from the next sample's failed list is a *candidate flake*.
> Per-test rerun-based flake rate becomes exact once the retry protocol lands (#1477).

| Test | Failed (run) | Passed again (run) |
|---|---|---|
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
| `tests/test_12184_shifted_cites.py::test_every_pinned_cite_lands_on_the_content_the_document_quotes` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_12184_shifted_cites.py::test_the_main_set_enumeration_names_the_group_it_was_missing` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_7948_about_object_read_sites.py::test_every_customer_callable_row_reaches_a_declared_door` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_7948_about_object_read_sites.py::test_the_empty_pattern_class_is_derived_and_declared` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_7948_about_object_read_sites.py::test_the_module_filter_admits_a_split_traversal` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_abuse_integration.py::TestIntrospection::test_no_write_tool_counted_as_read` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_ask_eval_only.py::test_n2_mcp_tools_list_serves_no_ask_tool` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_bounded_raw_clients_3065.py::test_every_tool_surface_client_is_constructed_with_a_read_bound` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_ci_preview_isolation.py::test_a_raising_job_a_spawn_still_reaps_the_peer_decoy` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_ci_preview_isolation.py::test_a_raising_ps_poll_still_reaps_the_peer_decoy` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_ci_preview_isolation.py::test_a_raising_stop_all_still_reaps_the_tree_and_the_peer_decoy` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_ci_preview_isolation.py::test_stop_all_leaves_a_peer_jobs_decoy_workerd_alone` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::BundledToolDefectTests::test_a_same_cwd_process_that_is_NOT_my_child_still_blocks` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::BundledToolDefectTests::test_the_callers_OWN_subagent_in_its_own_worktree_does_not_block` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::BundledToolDefectTests::test_the_cwd_arm_sees_a_peer_in_a_sibling_worktree` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::CollisionPreflightTest::test_a_live_lane_in_ANOTHER_repository_is_not_a_claim_on_this_one` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::CollisionPreflightTest::test_a_live_process_in_the_worktree_still_blocks` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::CollisionPreflightTest::test_a_pruned_moved_checkout_with_a_live_lane_is_not_demoted` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_collision_preflight.py::CollisionPreflightTest::test_a_zero_ahead_branch_with_a_live_process_in_its_worktree_still_blocks` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_consumed_sdk_binding_3904.py::test_entry_consumes_its_declared_sdk_binding[tortoise_link_entities]` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_entry_point_python_guard.py::test_guard_refuses_an_old_interpreter_and_passes_the_floor[tools/read_wave_latency.py]` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_mcp_server.py::TestEventsHttpSurface::test_events_tools_in_http_allowed` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_mcp_server.py::TestEventsTools::test_tools_exist_and_registered` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_mcp_server.py::TestStdioEntrypointToolRegistration::test_stdio_entrypoint_serves_full_registry` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_mcp_wrap_envelope_error_8482.py::test_every_wrap_envelope_tool_cannot_satisfy_a_failed_payload` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_mcp_wrap_envelope_error_8482.py::test_no_registry_tool_can_deliver_a_payload_its_schema_rejects` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_a_def_inside_a_docstring_is_not_a_function_start` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_a_fixture_decorator_inside_a_docstring_is_not_a_fixture` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_an_unterminated_literal_does_not_swallow_the_rest_of_the_file` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_bare_monkeypatch_without_undo_reds` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_code_only_carries_a_backslash_continued_literal` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_code_only_stays_column_aligned_after_a_mid_line_triple_close` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_disagreeing_passes_resolve_to_module_scope` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_module_scoped_pop_without_restore_reds` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_pep701_nested_quote_is_a_KNOWN_limitation` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| `tests/test_uri_env_mutations_declared.py::test_scope_map_ignores_an_escaped_brace_in_an_fstring` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |

## History (bounded to last 52 samples)

| Sample | Run | Conclusion | Passed | Failed | Error | Skipped | Steps max job (s) |
|---|---|---|---|---|---|---|---|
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
