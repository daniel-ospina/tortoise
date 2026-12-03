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

- run_id: `46297096840`
- head_sha: `f8c750259cf24f7a2dd447895c4f3249edc84196`
- created_at: `2026-11-29T18:46:10Z`
- conclusion: `failure`
- sample_time: `2026-11-30T04:38:33Z`
- selection: `event=push&branch=main`, `exclude_pull_requests=true`, cancelled skipped; this sample IS run `46297096840` (created `2026-11-29T18:46:10Z`), and it is not re-labelled as a newer run
- schema_version: `1`

## Step timings (Jobs API — real run)

Second-granularity timestamps: sub-10s steps read 0s — do not alarm on those.

| Job | Step | Duration (s) |
|---|---|---|
| manifest-integrity | Set up job | 0.0 |
| manifest-integrity | Run actions/checkout@v4 | 13.0 |
| manifest-integrity | Run actions/setup-python@v5 | 1.0 |
| manifest-integrity | Install pyyaml | 1.0 |
| manifest-integrity | Manifest integrity (drift gate, #1262) | 2.0 |
| manifest-integrity | Deployment config STATES both switches (#12926 — why: tools/embed_switch_gate.py) | 1.0 |
| manifest-integrity | Mergify protection invariants (config guard, #5215) | 4.0 |
| manifest-integrity | Registry integrity (union merge fails closed, #5373) | 1.0 |
| manifest-integrity | Required-set sync (#6144) | 1.0 |
| manifest-integrity | Harness single source — operations/orchestrator-harness/ is a POINTER (#8246) | 0.0 |
| manifest-integrity | Post Run actions/setup-python@v5 | 0.0 |
| manifest-integrity | Post Run actions/checkout@v4 | 0.0 |
| manifest-integrity | Complete job | 0.0 |
| changes | Set up job | 0.0 |
| changes | Run actions/checkout@v4 | 42.0 |
| changes | Run actions/setup-python@v5 | 0.0 |
| changes | Install pyyaml | 1.0 |
| changes | Tiered selection | 2.0 |
| changes | Emit push matrix (#1472/#6135) | 1.0 |
| changes | Non-gating lanes — what this gate does NOT run (#10194) | 1.0 |
| changes | Tier-2 duration split (#1473) | 0.0 |
| changes | Capstone pre-registration gate — the ordering half (#9075) | 6.0 |
| changes | Secrets scan (evidence artifacts, | 0.0 |
| changes | Post Run actions/setup-python@v5 | 1.0 |
| changes | Post Run actions/checkout@v4 | 0.0 |
| changes | Complete job | 0.0 |
| surface-guard | Set up job | 1.0 |
| surface-guard | Run actions/checkout@v4 | 41.0 |
| surface-guard | Run actions/setup-python@v5 | 0.0 |
| surface-guard | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| surface-guard | Install | 20.0 |
| surface-guard | The baseline's recorded cut commit resolves | 24.0 |
| surface-guard | The archive's restore anchors resolve and hold their frozen bodies | 145.0 |
| surface-guard | The privatisation sweep's check reports no typed reference left | 53.0 |
| surface-guard | Pin the gate's tooling to the base ref | 0.0 |
| surface-guard | The surface cannot expand without an explicit human decision | 1.0 |
| surface-guard | The ordering lint (AC13), and the committed surface may only shrink with a record | 23.0 |
| surface-guard | The list is generated from the manifest and cannot drift from it | 0.0 |
| surface-guard | Surface target compliance (informational, | 1.0 |
| surface-guard | Post Run actions/setup-python@v5 | 0.0 |
| surface-guard | Post Run actions/checkout@v4 | 0.0 |
| surface-guard | Complete job | 0.0 |
| workflow-lint | Set up job | 2.0 |
| workflow-lint | Run actions/checkout@v4 | 16.0 |
| workflow-lint | actionlint (workflow syntax + Actions-expression errors) | 5.0 |
| workflow-lint | Post Run actions/checkout@v4 | 0.0 |
| workflow-lint | Complete job | 0.0 |
| packs-compile | Set up job | 1.0 |
| packs-compile | Run actions/checkout@v4 | 4.0 |
| packs-compile | Run actions/setup-python@v5 | 1.0 |
| packs-compile | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| packs-compile | Install package | 25.0 |
| packs-compile | Whole-registry compile (all packs, zero validation errors) | 1.0 |
| packs-compile | Post Run actions/setup-python@v5 | 0.0 |
| packs-compile | Post Run actions/checkout@v4 | 0.0 |
| packs-compile | Complete job | 0.0 |
| test-carve-out | Set up job | 0.0 |
| test-carve-out | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out | Run actions/checkout@v4 | 12.0 |
| test-carve-out | Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Restore pip dependency caches (#7612, RESTORE-ONLY — | 4.0 |
| test-carve-out | Run ./.github/actions/install-cpu-torch | 26.0 |
| test-carve-out | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out | Install package + test extras | 40.0 |
| test-carve-out | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-carve-out | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test-carve-out | Generate coverage manifest (carve-out — expected nodeids, epic | 16.0 |
| test-carve-out | Run carve-out suite (embedded, URI unset — E2E-4) | 499.0 |
| test-carve-out | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 7.0 |
| test-carve-out | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out | Assert no redislite orphans (issue | 0.0 |
| test-carve-out | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out | Post Run actions/checkout@v4 | 1.0 |
| test-carve-out | Complete job | 0.0 |
| test-concurrency-falkor | Set up job | 1.0 |
| test-concurrency-falkor | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-concurrency-falkor | Run actions/checkout@v4 | 12.0 |
| test-concurrency-falkor | Run actions/setup-python@v5 | 0.0 |
| test-concurrency-falkor | Restore pip dependency caches (#7612, RESTORE-ONLY — | 3.0 |
| test-concurrency-falkor | Run ./.github/actions/install-cpu-torch | 25.0 |
| test-concurrency-falkor | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-concurrency-falkor | Install package + test extras | 39.0 |
| test-concurrency-falkor | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-concurrency-falkor | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-concurrency-falkor | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-concurrency-falkor | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test-concurrency-falkor | Run live concurrency tests (real FalkorDB sidecar) | 28.0 |
| test-concurrency-falkor | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-concurrency-falkor | Upload pytest log (measurement artifact, | 0.0 |
| test-concurrency-falkor | Validate docker-compose.yml (ports + header edits) | 1.0 |
| test-concurrency-falkor | Docs-consistency guard (embedded must never be "default" again) | 0.0 |
| test-concurrency-falkor | Stop FalkorDB services (#6673) | 0.0 |
| test-concurrency-falkor | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-concurrency-falkor | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-concurrency-falkor | Post Run actions/setup-python@v5 | 1.0 |
| test-concurrency-falkor | Post Run actions/checkout@v4 | 0.0 |
| test-concurrency-falkor | Complete job | 0.0 |
| test-carve-out (c) | Set up job | 1.0 |
| test-carve-out (c) | Resolve per-job pytest artifact paths (#10280) | 0.0 |
| test-carve-out (c) | Run actions/checkout@v4 | 13.0 |
| test-carve-out (c) | Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 5.0 |
| test-carve-out (c) | Run ./.github/actions/install-cpu-torch | 20.0 |
| test-carve-out (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (c) | Install package + test extras | 32.0 |
| test-carve-out (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-carve-out (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-carve-out (c) | Generate coverage manifest (carve-out — expected nodeids, epic | 10.0 |
| test-carve-out (c) | Run carve-out suite (embedded, URI unset — E2E-4) | 468.0 |
| test-carve-out (c) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 5.0 |
| test-carve-out (c) | Skip-fail guard (carve-out, epic | 0.0 |
| test-carve-out (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (c) | Assert no redislite orphans (issue | 0.0 |
| test-carve-out (c) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (c) | Post Run actions/checkout@v4 | 0.0 |
| test-carve-out (c) | Complete job | 0.0 |
| test-track-b | Set up job | 0.0 |
| test-track-b | Resolve per-job pytest artifact paths (#10280) | 1.0 |
| test-track-b | Run actions/checkout@v4 | 12.0 |
| test-track-b | Run actions/setup-python@v5 | 2.0 |
| test-track-b | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-track-b | Install | 22.0 |
| test-track-b | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test-track-b | Generate coverage manifest (track-b, epic | 2.0 |
| test-track-b | Run Track B tests (explicit marker) | 6.0 |
| test-track-b | Skip-fail guard (track-b, epic | 0.0 |
| test-track-b | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-track-b | Upload track-b log (measurement artifact, | 1.0 |
| test-track-b | Stop FalkorDB services (#6673) | 1.0 |
| test-track-b | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-track-b | Post Run actions/setup-python@v5 | 0.0 |
| test-track-b | Post Run actions/checkout@v4 | 0.0 |
| test-track-b | Complete job | 0.0 |
| test-slow (a) | Set up job | 0.0 |
| test-slow (a) | Resolve per-job pytest artifact paths (#10028) | 1.0 |
| test-slow (a) | Run actions/checkout@v4 | 12.0 |
| test-slow (a) | Run actions/setup-python@v5 | 0.0 |
| test-slow (a) | Cache pip dependency caches (#7612) | 3.0 |
| test-slow (a) | Run ./.github/actions/install-cpu-torch | 18.0 |
| test-slow (a) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (a) | Install package + test extras | 27.0 |
| test-slow (a) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test-slow (a) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (a) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 0.0 |
| test-slow (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (a) | Compute docker URI (epic | 0.0 |
| test-slow (a) | Generate coverage manifest (slow legs — expected nodeids, epic | 9.0 |
| test-slow (a) | Run slow test suite — leg a (known-slow files, | 266.0 |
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
| test-d14-hosted-api | Set up job | 2.0 |
| test-d14-hosted-api | Run actions/checkout@v4 | 16.0 |
| test-d14-hosted-api | Run actions/setup-python@v5 | 0.0 |
| test-d14-hosted-api | Cache pip dependency caches (#7612) | 8.0 |
| test-d14-hosted-api | Run ./.github/actions/install-cpu-torch | 19.0 |
| test-d14-hosted-api | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-d14-hosted-api | Install package + test extras | 26.0 |
| test-d14-hosted-api | Run the embedded_only marker selection (URI unset — | 277.0 |
| test-d14-hosted-api | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-d14-hosted-api | Upload D14 log (measurement artifact, | 2.0 |
| test-d14-hosted-api | Post Cache pip dependency caches (#7612) | 0.0 |
| test-d14-hosted-api | Post Run actions/setup-python@v5 | 0.0 |
| test-d14-hosted-api | Post Run actions/checkout@v4 | 0.0 |
| test-d14-hosted-api | Complete job | 0.0 |
| test-record-postgres | Set up job | 2.0 |
| test-record-postgres | Run actions/checkout@v4 | 12.0 |
| test-record-postgres | Run actions/setup-python@v5 | 0.0 |
| test-record-postgres | Restore pip dependency caches (#7612, RESTORE-ONLY — | 3.0 |
| test-record-postgres | Heal the pip prefix (pool-runner stash residue, | 1.0 |
| test-record-postgres | Install package + the postgres extra | 23.0 |
| test-record-postgres | Pin the PostgreSQL CLIENT to the servers' major (#12051) | 10.0 |
| test-record-postgres | Provision a throwaway Postgres on an ephemeral host port (#9551) | 10.0 |
| test-record-postgres | Provision the DRILL's scratch Postgres — a SECOND server (#9567 D8) | 2.0 |
| test-record-postgres | Run the record's Postgres legs (armed — | 141.0 |
| test-record-postgres | The DB legs RAN, not skipped (#9551) | 0.0 |
| test-record-postgres | Upload record-postgres log (measurement artifact) | 1.0 |
| test-record-postgres | Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 5.0 |
| test-record-postgres | Run the cache-graph declaration's end-to-end legs (#13337 — both stores) | 4.0 |
| test-record-postgres | Stop FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Upload the cache-graph end-to-end log (#13337) | 1.0 |
| test-record-postgres | Stop Postgres (#9551) | 0.0 |
| test-record-postgres | Stop the drill's scratch Postgres (#9567 D8) | 0.0 |
| test-record-postgres | Post Provision FalkorDB for the cache-graph end-to-end legs (#13337) | 0.0 |
| test-record-postgres | Post Run actions/setup-python@v5 | 0.0 |
| test-record-postgres | Post Run actions/checkout@v4 | 1.0 |
| test-record-postgres | Complete job | 0.0 |
| test-carve-out (b) | Set up job | 2.0 |
| test-carve-out (b) | Resolve per-job pytest artifact paths (#10280) | 1.0 |
| test-carve-out (b) | Run actions/checkout@v4 | 14.0 |
| test-carve-out (b) | Run actions/setup-python@v5 | 0.0 |
| test-carve-out (b) | Restore pip dependency caches (#7612, RESTORE-ONLY — | 8.0 |
| test-carve-out (b) | Run ./.github/actions/install-cpu-torch | 22.0 |
| test-carve-out (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-carve-out (b) | Install package + test extras | 31.0 |
| test-carve-out (b) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-carve-out (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 3.0 |
| test-carve-out (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 3.0 |
| test-carve-out (b) | Generate coverage manifest (carve-out — expected nodeids, epic | 9.0 |
| test-carve-out (b) | Run carve-out suite (embedded, URI unset — E2E-4) | 398.0 |
| test-carve-out (b) | Temp-dir guard tests (TMPDIR unset — the GitHub-runner spelling condition, #3776) | 4.0 |
| test-carve-out (b) | Skip-fail guard (carve-out, epic | 1.0 |
| test-carve-out (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-carve-out (b) | Assert no redislite orphans (issue | 0.0 |
| test-carve-out (b) | Upload carve-out log (measurement artifact, | 1.0 |
| test-carve-out (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-carve-out (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-carve-out (b) | Post Run actions/checkout@v4 | 1.0 |
| test-carve-out (b) | Complete job | 0.0 |
| test-slow (e) | Set up job | 1.0 |
| test-slow (e) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (e) | Run actions/checkout@v4 | 3.0 |
| test-slow (e) | Run actions/setup-python@v5 | 1.0 |
| test-slow (e) | Cache pip dependency caches (#7612) | 3.0 |
| test-slow (e) | Run ./.github/actions/install-cpu-torch | 26.0 |
| test-slow (e) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (e) | Install package + test extras | 43.0 |
| test-slow (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (e) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-slow (e) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (e) | Compute docker URI (epic | 0.0 |
| test-slow (e) | Generate coverage manifest (slow legs — expected nodeids, epic | 13.0 |
| test-slow (e) | Run slow test suite — leg e (known-slow files, | 548.0 |
| test-slow (e) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (e) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (e) | Assert no redislite orphans (issue | 0.0 |
| test-slow (e) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (e) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (e) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test-slow (e) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (e) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (e) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (e) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (e) | Complete job | 0.0 |
| test-slow (d) | Set up job | 1.0 |
| test-slow (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (d) | Run actions/checkout@v4 | 4.0 |
| test-slow (d) | Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Cache pip dependency caches (#7612) | 3.0 |
| test-slow (d) | Run ./.github/actions/install-cpu-torch | 28.0 |
| test-slow (d) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (d) | Install package + test extras | 38.0 |
| test-slow (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (d) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test-slow (d) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (d) | Compute docker URI (epic | 0.0 |
| test-slow (d) | Generate coverage manifest (slow legs — expected nodeids, epic | 12.0 |
| test-slow (d) | Run slow test suite — leg d (known-slow files, | 659.0 |
| test-slow (d) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (d) | Assert no redislite orphans (issue | 0.0 |
| test-slow (d) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (d) | Stop FalkorDB services (#6673) | 1.0 |
| test-slow (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (d) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (d) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (d) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (d) | Post Run actions/checkout@v4 | 1.0 |
| test-slow (d) | Complete job | 0.0 |
| test-slow (c) | Set up job | 1.0 |
| test-slow (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test-slow (c) | Run actions/checkout@v4 | 11.0 |
| test-slow (c) | Run actions/setup-python@v5 | 0.0 |
| test-slow (c) | Cache pip dependency caches (#7612) | 5.0 |
| test-slow (c) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test-slow (c) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (c) | Install package + test extras | 34.0 |
| test-slow (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (c) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 2.0 |
| test-slow (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (c) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 1.0 |
| test-slow (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test-slow (c) | Compute docker URI (epic | 0.0 |
| test-slow (c) | Generate coverage manifest (slow legs — expected nodeids, epic | 12.0 |
| test-slow (c) | Run slow test suite — leg c (known-slow files, | 442.0 |
| test-slow (c) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (c) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (c) | Assert no redislite orphans (issue | 0.0 |
| test-slow (c) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (c) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test-slow (c) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (c) | Post Cache pip dependency caches (#7612) | 0.0 |
| test-slow (c) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (c) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (c) | Complete job | 0.0 |
| test-slow (b) | Set up job | 3.0 |
| test-slow (b) | Resolve per-job pytest artifact paths (#10028) | 1.0 |
| test-slow (b) | Run actions/checkout@v4 | 10.0 |
| test-slow (b) | Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Cache pip dependency caches (#7612) | 3.0 |
| test-slow (b) | Run ./.github/actions/install-cpu-torch | 23.0 |
| test-slow (b) | Heal the pip prefix (pool-runner stash residue, | 0.0 |
| test-slow (b) | Install package + test extras | 29.0 |
| test-slow (b) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test-slow (b) | Cache HF embedding model (BAAI/bge-small-en-v1.5) | 1.0 |
| test-slow (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test-slow (b) | Drift guard — the expanded legs cover the gating slow pool (#1471/#9539/#10194) | 0.0 |
| test-slow (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test-slow (b) | Compute docker URI (epic | 0.0 |
| test-slow (b) | Generate coverage manifest (slow legs — expected nodeids, epic | 12.0 |
| test-slow (b) | Run slow test suite — leg b (known-slow files, | 374.0 |
| test-slow (b) | Skip-fail guard (slow legs, epic | 0.0 |
| test-slow (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test-slow (b) | Assert no redislite orphans (issue | 0.0 |
| test-slow (b) | Upload pytest log (measurement artifact, | 1.0 |
| test-slow (b) | Stop FalkorDB services (#6673) | 0.0 |
| test-slow (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test-slow (b) | Post Cache HF embedding model (BAAI/bge-small-en-v1.5) | 0.0 |
| test-slow (b) | Post Cache pip dependency caches (#7612) | 1.0 |
| test-slow (b) | Post Run actions/setup-python@v5 | 0.0 |
| test-slow (b) | Post Run actions/checkout@v4 | 0.0 |
| test-slow (b) | Complete job | 0.0 |
| test (k) | Set up job | 2.0 |
| test (k) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (k) | Run actions/checkout@v4 | 13.0 |
| test (k) | Run actions/setup-python@v5 | 1.0 |
| test (k) | Run actions/setup-node@v4 | 4.0 |
| test (k) | Restore pip dependency cache (#7612, read-only — | 7.0 |
| test (k) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (k) | Run ./.github/actions/install-cpu-torch | 20.0 |
| test (k) | Install package + test extras | 28.0 |
| test (k) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (k) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (k) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (k) | Provision FalkorDB services on ephemeral host ports (#6673) | 14.0 |
| test (k) | Compute docker URI (epic | 0.0 |
| test (k) | Generate coverage manifest (expected nodeids, epic | 43.0 |
| test (k) | Canary producer (epic | 0.0 |
| test (k) | Restore pytest last-failed state (#6142) | 0.0 |
| test (k) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (k) | Run fast test suite (slow files run in the test-slow job) | 702.0 |
| test (k) | Save pytest last-failed state (#6142) | 0.0 |
| test (k) | Upload pytest log (measurement artifact, | 2.0 |
| test (k) | Upload canary-producer artifacts (producer shard only, | 1.0 |
| test (k) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (k) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (k) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (k) | Assert no redislite orphans (issue | 0.0 |
| test (k) | Stop FalkorDB services (#6673) | 1.0 |
| test (k) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (k) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (k) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (k) | Post Run actions/setup-node@v4 | 0.0 |
| test (k) | Post Run actions/setup-python@v5 | 0.0 |
| test (k) | Post Run actions/checkout@v4 | 0.0 |
| test (k) | Complete job | 0.0 |
| test (c) | Set up job | 1.0 |
| test (c) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (c) | Run actions/checkout@v4 | 12.0 |
| test (c) | Run actions/setup-python@v5 | 0.0 |
| test (c) | Run actions/setup-node@v4 | 1.0 |
| test (c) | Restore pip dependency cache (#7612, read-only — | 3.0 |
| test (c) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (c) | Run ./.github/actions/install-cpu-torch | 24.0 |
| test (c) | Install package + test extras | 41.0 |
| test (c) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (c) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (c) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (c) | Provision FalkorDB services on ephemeral host ports (#6673) | 8.0 |
| test (c) | Compute docker URI (epic | 0.0 |
| test (c) | Generate coverage manifest (expected nodeids, epic | 79.0 |
| test (c) | Canary producer (epic | 0.0 |
| test (c) | Restore pytest last-failed state (#6142) | 0.0 |
| test (c) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (c) | Run fast test suite (slow files run in the test-slow job) | 785.0 |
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
| test (c) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (c) | Post Run actions/setup-node@v4 | 0.0 |
| test (c) | Post Run actions/setup-python@v5 | 0.0 |
| test (c) | Post Run actions/checkout@v4 | 0.0 |
| test (c) | Complete job | 0.0 |
| test (j) | Set up job | 3.0 |
| test (j) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (j) | Run actions/checkout@v4 | 2.0 |
| test (j) | Run actions/setup-python@v5 | 1.0 |
| test (j) | Run actions/setup-node@v4 | 0.0 |
| test (j) | Restore pip dependency cache (#7612, read-only — | 12.0 |
| test (j) | Restore uv dependency cache (#7612, read-only — | 13.0 |
| test (j) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (j) | Install package + test extras | 3.0 |
| test (j) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (j) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (j) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 5.0 |
| test (j) | Provision FalkorDB services on ephemeral host ports (#6673) | 3.0 |
| test (j) | Compute docker URI (epic | 0.0 |
| test (j) | Generate coverage manifest (expected nodeids, epic | 71.0 |
| test (j) | Canary producer (epic | 0.0 |
| test (j) | Restore pytest last-failed state (#6142) | 0.0 |
| test (j) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (j) | Run fast test suite (slow files run in the test-slow job) | 1123.0 |
| test (j) | Save pytest last-failed state (#6142) | 0.0 |
| test (j) | Upload pytest log (measurement artifact, | 2.0 |
| test (j) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (j) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (j) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (j) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (j) | Assert no redislite orphans (issue | 1.0 |
| test (j) | Stop FalkorDB services (#6673) | 0.0 |
| test (j) | Prune the uv cache before saving it (#11063) | 3.0 |
| test (j) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (j) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (j) | Post Run actions/setup-node@v4 | 0.0 |
| test (j) | Post Run actions/setup-python@v5 | 0.0 |
| test (j) | Post Run actions/checkout@v4 | 1.0 |
| test (j) | Complete job | 0.0 |
| test (g) | Set up job | 3.0 |
| test (g) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (g) | Run actions/checkout@v4 | 15.0 |
| test (g) | Run actions/setup-python@v5 | 0.0 |
| test (g) | Run actions/setup-node@v4 | 3.0 |
| test (g) | Restore pip dependency cache (#7612, read-only — | 7.0 |
| test (g) | Restore uv dependency cache (#7612, read-only — | 5.0 |
| test (g) | Run ./.github/actions/install-cpu-torch | 19.0 |
| test (g) | Install package + test extras | 28.0 |
| test (g) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (g) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (g) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (g) | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test (g) | Compute docker URI (epic | 0.0 |
| test (g) | Generate coverage manifest (expected nodeids, epic | 49.0 |
| test (g) | Canary producer (epic | 0.0 |
| test (g) | Restore pytest last-failed state (#6142) | 0.0 |
| test (g) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (g) | Run fast test suite (slow files run in the test-slow job) | 795.0 |
| test (g) | Save pytest last-failed state (#6142) | 0.0 |
| test (g) | Upload pytest log (measurement artifact, | 2.0 |
| test (g) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (g) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (g) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (g) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (g) | Assert no redislite orphans (issue | 0.0 |
| test (g) | Stop FalkorDB services (#6673) | 0.0 |
| test (g) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (g) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (g) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (g) | Post Run actions/setup-node@v4 | 1.0 |
| test (g) | Post Run actions/setup-python@v5 | 0.0 |
| test (g) | Post Run actions/checkout@v4 | 0.0 |
| test (g) | Complete job | 0.0 |
| test (e) | Set up job | 2.0 |
| test (e) | Resolve per-job pytest artifact paths (#10028) | 1.0 |
| test (e) | Run actions/checkout@v4 | 15.0 |
| test (e) | Run actions/setup-python@v5 | 0.0 |
| test (e) | Run actions/setup-node@v4 | 4.0 |
| test (e) | Restore pip dependency cache (#7612, read-only — | 3.0 |
| test (e) | Restore uv dependency cache (#7612, read-only — | 3.0 |
| test (e) | Run ./.github/actions/install-cpu-torch | 21.0 |
| test (e) | Install package + test extras | 29.0 |
| test (e) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (e) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (e) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 3.0 |
| test (e) | Provision FalkorDB services on ephemeral host ports (#6673) | 13.0 |
| test (e) | Compute docker URI (epic | 0.0 |
| test (e) | Generate coverage manifest (expected nodeids, epic | 42.0 |
| test (e) | Canary producer (epic | 0.0 |
| test (e) | Restore pytest last-failed state (#6142) | 0.0 |
| test (e) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (e) | Run fast test suite (slow files run in the test-slow job) | 680.0 |
| test (e) | Save pytest last-failed state (#6142) | 0.0 |
| test (e) | Upload pytest log (measurement artifact, | 1.0 |
| test (e) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (e) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (e) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (e) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (e) | Assert no redislite orphans (issue | 0.0 |
| test (e) | Stop FalkorDB services (#6673) | 0.0 |
| test (e) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (e) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (e) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (e) | Post Run actions/setup-node@v4 | 0.0 |
| test (e) | Post Run actions/setup-python@v5 | 0.0 |
| test (e) | Post Run actions/checkout@v4 | 0.0 |
| test (e) | Complete job | 0.0 |
| test (h) | Set up job | 3.0 |
| test (h) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (h) | Run actions/checkout@v4 | 2.0 |
| test (h) | Run actions/setup-python@v5 | 0.0 |
| test (h) | Run actions/setup-node@v4 | 0.0 |
| test (h) | Restore pip dependency cache (#7612, read-only — | 12.0 |
| test (h) | Restore uv dependency cache (#7612, read-only — | 9.0 |
| test (h) | Run ./.github/actions/install-cpu-torch | 3.0 |
| test (h) | Install package + test extras | 4.0 |
| test (h) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (h) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (h) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (h) | Provision FalkorDB services on ephemeral host ports (#6673) | 3.0 |
| test (h) | Compute docker URI (epic | 0.0 |
| test (h) | Generate coverage manifest (expected nodeids, epic | 72.0 |
| test (h) | Canary producer (epic | 0.0 |
| test (h) | Restore pytest last-failed state (#6142) | 0.0 |
| test (h) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (h) | Run fast test suite (slow files run in the test-slow job) | 1050.0 |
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
| test (h) | Complete job | 1.0 |
| test (f) | Set up job | 21.0 |
| test (f) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (f) | Run actions/checkout@v4 | 10.0 |
| test (f) | Run actions/setup-python@v5 | 1.0 |
| test (f) | Run actions/setup-node@v4 | 2.0 |
| test (f) | Restore pip dependency cache (#7612, read-only — | 47.0 |
| test (f) | Restore uv dependency cache (#7612, read-only — | 81.0 |
| test (f) | Run ./.github/actions/install-cpu-torch | 25.0 |
| test (f) | Install package + test extras | 58.0 |
| test (f) | Reap ABANDONED redislite litter (#1005 / | 2.0 |
| test (f) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 25.0 |
| test (f) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 57.0 |
| test (f) | Provision FalkorDB services on ephemeral host ports (#6673) | 33.0 |
| test (f) | Compute docker URI (epic | 0.0 |
| test (f) | Generate coverage manifest (expected nodeids, epic | 677.0 |
| test (f) | Canary producer (epic | 1.0 |
| test (f) | Restore pytest last-failed state (#6142) | 0.0 |
| test (f) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (f) | Run fast test suite (slow files run in the test-slow job) | 1697.0 |
| test (f) | Save pytest last-failed state (#6142) | 0.0 |
| test (f) | Upload pytest log (measurement artifact, | 6.0 |
| test (f) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (f) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (f) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (f) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (f) | Assert no redislite orphans (issue | 3.0 |
| test (f) | Stop FalkorDB services (#6673) | 51.0 |
| test (f) | Prune the uv cache before saving it (#11063) | 11.0 |
| test (f) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (f) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 5.0 |
| test (f) | Post Run actions/setup-node@v4 | 0.0 |
| test (f) | Post Run actions/setup-python@v5 | 0.0 |
| test (f) | Post Run actions/checkout@v4 | 6.0 |
| test (f) | Complete job | 2.0 |
| test (d) | Set up job | 4.0 |
| test (d) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (d) | Run actions/checkout@v4 | 1.0 |
| test (d) | Run actions/setup-python@v5 | 0.0 |
| test (d) | Run actions/setup-node@v4 | 0.0 |
| test (d) | Restore pip dependency cache (#7612, read-only — | 21.0 |
| test (d) | Restore uv dependency cache (#7612, read-only — | 55.0 |
| test (d) | Run ./.github/actions/install-cpu-torch | 57.0 |
| test (d) | Install package + test extras | 4.0 |
| test (d) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (d) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 4.0 |
| test (d) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 6.0 |
| test (d) | Provision FalkorDB services on ephemeral host ports (#6673) | 4.0 |
| test (d) | Compute docker URI (epic | 0.0 |
| test (d) | Generate coverage manifest (expected nodeids, epic | 76.0 |
| test (d) | Canary producer (epic | 0.0 |
| test (d) | Restore pytest last-failed state (#6142) | 0.0 |
| test (d) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (d) | Run fast test suite (slow files run in the test-slow job) | 1110.0 |
| test (d) | Save pytest last-failed state (#6142) | 0.0 |
| test (d) | Upload pytest log (measurement artifact, | 2.0 |
| test (d) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (d) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (d) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (d) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (d) | Assert no redislite orphans (issue | 0.0 |
| test (d) | Stop FalkorDB services (#6673) | 1.0 |
| test (d) | Prune the uv cache before saving it (#11063) | 10.0 |
| test (d) | Save uv dependency cache (#11063, BOUNDED) | 7.0 |
| test (d) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (d) | Post Run actions/setup-node@v4 | 0.0 |
| test (d) | Post Run actions/setup-python@v5 | 0.0 |
| test (d) | Post Run actions/checkout@v4 | 1.0 |
| test (d) | Complete job | 0.0 |
| test (a) | Set up job | 2.0 |
| test (a) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (a) | Run actions/checkout@v4 | 11.0 |
| test (a) | Run actions/setup-python@v5 | 0.0 |
| test (a) | Run actions/setup-node@v4 | 4.0 |
| test (a) | Restore pip dependency cache (#7612, read-only — | 3.0 |
| test (a) | Restore uv dependency cache (#7612, read-only — | 2.0 |
| test (a) | Run ./.github/actions/install-cpu-torch | 21.0 |
| test (a) | Install package + test extras | 32.0 |
| test (a) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (a) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (a) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 3.0 |
| test (a) | Provision FalkorDB services on ephemeral host ports (#6673) | 10.0 |
| test (a) | Compute docker URI (epic | 0.0 |
| test (a) | Generate coverage manifest (expected nodeids, epic | 39.0 |
| test (a) | Canary producer (epic | 0.0 |
| test (a) | Restore pytest last-failed state (#6142) | 0.0 |
| test (a) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (a) | Run fast test suite (slow files run in the test-slow job) | 412.0 |
| test (a) | Save pytest last-failed state (#6142) | 0.0 |
| test (a) | Upload pytest log (measurement artifact, | 1.0 |
| test (a) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (a) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (a) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (a) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (a) | Assert no redislite orphans (issue | 0.0 |
| test (a) | Stop FalkorDB services (#6673) | 1.0 |
| test (a) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (a) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (a) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (a) | Post Run actions/setup-node@v4 | 0.0 |
| test (a) | Post Run actions/setup-python@v5 | 0.0 |
| test (a) | Post Run actions/checkout@v4 | 0.0 |
| test (a) | Complete job | 0.0 |
| test (i) | Set up job | 1.0 |
| test (i) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (i) | Run actions/checkout@v4 | 13.0 |
| test (i) | Run actions/setup-python@v5 | 0.0 |
| test (i) | Run actions/setup-node@v4 | 4.0 |
| test (i) | Restore pip dependency cache (#7612, read-only — | 3.0 |
| test (i) | Restore uv dependency cache (#7612, read-only — | 4.0 |
| test (i) | Run ./.github/actions/install-cpu-torch | 17.0 |
| test (i) | Install package + test extras | 30.0 |
| test (i) | Reap ABANDONED redislite litter (#1005 / | 0.0 |
| test (i) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 1.0 |
| test (i) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 4.0 |
| test (i) | Provision FalkorDB services on ephemeral host ports (#6673) | 12.0 |
| test (i) | Compute docker URI (epic | 0.0 |
| test (i) | Generate coverage manifest (expected nodeids, epic | 40.0 |
| test (i) | Canary producer (epic | 0.0 |
| test (i) | Restore pytest last-failed state (#6142) | 0.0 |
| test (i) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (i) | Run fast test suite (slow files run in the test-slow job) | 644.0 |
| test (i) | Save pytest last-failed state (#6142) | 0.0 |
| test (i) | Upload pytest log (measurement artifact, | 1.0 |
| test (i) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (i) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (i) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (i) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (i) | Assert no redislite orphans (issue | 0.0 |
| test (i) | Stop FalkorDB services (#6673) | 1.0 |
| test (i) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (i) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (i) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 0.0 |
| test (i) | Post Run actions/setup-node@v4 | 0.0 |
| test (i) | Post Run actions/setup-python@v5 | 0.0 |
| test (i) | Post Run actions/checkout@v4 | 1.0 |
| test (i) | Complete job | 0.0 |
| test (b) | Set up job | 3.0 |
| test (b) | Resolve per-job pytest artifact paths (#10028) | 0.0 |
| test (b) | Run actions/checkout@v4 | 2.0 |
| test (b) | Run actions/setup-python@v5 | 0.0 |
| test (b) | Run actions/setup-node@v4 | 1.0 |
| test (b) | Restore pip dependency cache (#7612, read-only — | 12.0 |
| test (b) | Restore uv dependency cache (#7612, read-only — | 11.0 |
| test (b) | Run ./.github/actions/install-cpu-torch | 4.0 |
| test (b) | Install package + test extras | 7.0 |
| test (b) | Reap ABANDONED redislite litter (#1005 / | 1.0 |
| test (b) | Restore HF embedding model (BAAI/bge-small-en-v1.5) (#11063) | 3.0 |
| test (b) | Embedding model REQUIRED (BAAI/bge-small-en-v1.5) — dense retrieval leg | 8.0 |
| test (b) | Provision FalkorDB services on ephemeral host ports (#6673) | 5.0 |
| test (b) | Compute docker URI (epic | 0.0 |
| test (b) | Generate coverage manifest (expected nodeids, epic | 73.0 |
| test (b) | Canary producer (epic | 0.0 |
| test (b) | Restore pytest last-failed state (#6142) | 0.0 |
| test (b) | Provide rsync for the deploy-step tests (#7026) | 0.0 |
| test (b) | Run fast test suite (slow files run in the test-slow job) | 780.0 |
| test (b) | Save pytest last-failed state (#6142) | 0.0 |
| test (b) | Upload pytest log (measurement artifact, | 2.0 |
| test (b) | Upload canary-producer artifacts (producer shard only, | 0.0 |
| test (b) | Skip-fail guard: live-FalkorDB tests must run, never skip (#1436) | 0.0 |
| test (b) | Dump redislite-hygiene end-sweep decision (issue | 0.0 |
| test (b) | Dump tolerated tempdir-cleanup leaks (issue | 0.0 |
| test (b) | Assert no redislite orphans (issue | 0.0 |
| test (b) | Stop FalkorDB services (#6673) | 1.0 |
| test (b) | Prune the uv cache before saving it (#11063) | 0.0 |
| test (b) | Save uv dependency cache (#11063, BOUNDED) | 0.0 |
| test (b) | Post Provision FalkorDB services on ephemeral host ports (#6673) | 1.0 |
| test (b) | Post Run actions/setup-node@v4 | 0.0 |
| test (b) | Post Run actions/setup-python@v5 | 0.0 |
| test (b) | Post Run actions/checkout@v4 | 0.0 |
| test (b) | Complete job | 1.0 |
| ci-introduced-failure | Set up job | 1.0 |
| ci-introduced-failure | Run actions/checkout@v4 | 13.0 |
| ci-introduced-failure | Check out the shared CI predicate (pinned, | 3.0 |
| ci-introduced-failure | Runner tool contract — provide gh (#9018) | 0.0 |
| ci-introduced-failure | Was a leg's failure introduced by this PR? (#9984) | 0.0 |
| ci-introduced-failure | Post Check out the shared CI predicate (pinned, | 1.0 |
| ci-introduced-failure | Post Run actions/checkout@v4 | 0.0 |
| ci-introduced-failure | Complete job | 0.0 |
| canary-streak | Set up job | 2.0 |
| canary-streak | Run actions/checkout@v4 | 13.0 |
| canary-streak | Run actions/setup-python@v5 | 0.0 |
| canary-streak | Runner tool contract — provide gh (#9018) | 0.0 |
| canary-streak | Download producer-shard artifacts (the P1-7 canary contract) | 1.0 |
| canary-streak | Download previous streak artifact (chain continuity) | 3.0 |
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
| test_oauth_consent_bridge.py | 2 | 19.4 | 15.9 |
| test_state_value_verbatim_10360.py | 2 | 16.7 | 14.4 |
| test_capture_secret_redaction_4911.py | 1 | 8.6 | 8.6 |
| test_decide.py | 1 | 5.1 | 5.1 |
| test_extractor_v4_citation_rot.py | 2 | 7.6 | 5.0 |
| test_13093_entity_door.py | 1 | 3.9 | 3.9 |
| test_registry_integrity.py | 1 | 3.5 | 3.5 |
| test_13035_goal_ending_consistency.py | 1 | 3.3 | 3.3 |
| test_12184_ranker_entity_signals.py | 1 | 3.1 | 3.1 |
| test_epic903_hosted.py | 1 | 2.7 | 2.7 |
| test_window_quality_m2.py | 1 | 2.4 | 2.4 |
| test_11691_vector_leg_budget.py | 1 | 2.3 | 2.3 |
| test_derived_names.py | 2 | 35.5 | 19.4 |
| test_10047_record_every_lane.py | 1 | 17.5 | 17.5 |
| test_quota.py | 1 | 16.6 | 16.6 |
| test_capture_loop_responsiveness.py | 2 | 18.4 | 13.3 |
| test_w4_why_enrichment.py | 1 | 12.8 | 12.8 |
| test_operator_alert.py | 1 | 8.3 | 8.3 |
| test_longmem_usage_e2e.py | 1 | 7.8 | 7.8 |
| test_mergify_config_guard.py | 1 | 7.3 | 7.3 |
| test_10017_cache_tier.py | 1 | 7.3 | 7.3 |
| test_acl_graph_users.py | 1 | 6.8 | 6.8 |
| test_export_cli.py | 1 | 6.7 | 6.7 |
| test_14186_embedder_seam_batching.py | 1 | 6.3 | 6.3 |
| test_onboarding_seed_endpoint.py | 1 | 5.8 | 5.8 |
| test_github_index_lifecycle.py | 1 | 17.0 | 17.0 |
| test_orchestrator_harness_retained.py | 2 | 28.6 | 14.3 |
| test_8447_truncation_marker.py | 4 | 38.0 | 13.3 |
| test_usage_signal.py | 3 | 20.5 | 8.2 |
| test_session_schema_3554.py | 1 | 7.8 | 7.8 |
| test_7949_capstone_verdict_check.py | 1 | 6.3 | 6.3 |
| test_batch_gate.py | 1 | 5.7 | 5.7 |
| test_10000_narrative_record_home.py | 1 | 5.3 | 5.3 |
| test_demo_session_read_exclusion_8290.py | 1 | 4.8 | 4.8 |
| test_smoke_embedded.py | 1 | 63.7 | 63.7 |
| test_embedded_lifecycle.py | 14 | 123.0 | 12.0 |
| test_embedded_concurrency.py | 5 | 76.3 | 37.7 |
| test_runner_tool_contract.py | 1 | 11.5 | 11.5 |
| test_longmem_runner.py | 3 | 24.3 | 10.8 |
| test_13528_read_never_blocks_on_embedder.py | 5 | 39.3 | 7.9 |
| test_fork_safety_3845.py | 1 | 6.0 | 6.0 |
| test_config.py | 1 | 4.0 | 4.0 |
| test_4921_construct_lock.py | 3 | 109.6 | 60.0 |
| test_reaper.py | 9 | 88.6 | 13.4 |
| test_guard.py | 3 | 24.6 | 9.9 |
| test_event_store.py | 2 | 9.7 | 6.9 |
| test_14232_ingest_ack_split.py | 1 | 61.6 | 61.6 |
| test_main_guards.py | 1 | 26.6 | 26.6 |
| test_pi_volunteer_seam.py | 7 | 94.8 | 17.4 |
| test_pi_capture_hooks.py | 1 | 16.6 | 16.6 |
| test_why_layer_rate.py | 3 | 34.6 | 11.8 |
| test_6211_ep_anchor.py | 1 | 9.4 | 9.4 |
| test_spa_dependency_overrides.py | 1 | 35.1 | 35.1 |
| test_destructive_wipe_guard.py | 1 | 22.3 | 22.3 |
| test_tmpdir_hygiene_4096.py | 1 | 20.4 | 20.4 |
| test_uri_env_mutations_declared.py | 2 | 36.0 | 18.7 |
| test_7948_about_object_read_sites.py | 3 | 44.6 | 16.9 |
| test_13629_entity_vector_retire.py | 3 | 36.4 | 14.2 |
| test_ci_preview_isolation.py | 4 | 41.2 | 10.3 |
| test_14125_retired_name_calls.py | 2 | 110.8 | 73.3 |
| test_website_static.py | 1 | 38.3 | 38.3 |
| test_deploy_workflow.py | 1 | 37.8 | 37.8 |
| test_embed_writer_register.py | 6 | 74.5 | 17.4 |
| test_9567_record_capstone.py | 1 | 16.4 | 16.4 |
| test_v4_declared_mechanisms.py | 1 | 14.3 | 14.3 |
| test_extractor_cost_measure.py | 2 | 17.1 | 9.9 |
| test_incident_kinds.py | 1 | 6.3 | 6.3 |
| test_openclaw_seam.py | 1 | 41.4 | 41.4 |
| test_11641_runtime_vector_label.py | 1 | 33.4 | 33.4 |
| test_9078_record_written_by_production_path.py | 2 | 59.8 | 30.1 |
| test_session_verify.py | 6 | 94.6 | 20.7 |
| test_4314_inert_hooks.py | 1 | 20.1 | 20.1 |
| test_rerank_pool.py | 1 | 17.9 | 17.9 |
| test_10892_served_liveness.py | 1 | 16.3 | 16.3 |
| test_entity_identity.py | 1 | 11.2 | 11.2 |
| test_battery_exposure_liveness.py | 1 | 10.9 | 10.9 |
| test_9124_declared_live_doors.py | 5 | 61.6 | 34.8 |
| test_9397_about_edge_properties.py | 1 | 34.8 | 34.8 |
| test_dod_5090_probe.py | 2 | 37.4 | 19.4 |
| test_11609_structural_blockers.py | 4 | 70.1 | 18.9 |
| test_retention_promise.py | 1 | 5.9 | 5.9 |
| test_ep_local_395.py | 1 | 5.7 | 5.7 |
| test_selfhost_health_probe_executor.py | 1 | 5.5 | 5.5 |
| test_8066_served_skill_relay_ratchet.py | 1 | 38.5 | 38.5 |
| test_ci_timing.py | 8 | 105.6 | 19.8 |
| test_11702_absent_belief_state.py | 1 | 16.1 | 16.1 |
| test_10000_turns_record_only.py | 1 | 9.5 | 9.5 |
| test_14192_read_wave_tool.py | 1 | 9.3 | 9.3 |
| test_10368_terminal_create_fold.py | 1 | 7.2 | 7.2 |
| test_9192_tenant_armed_by_request.py | 2 | 13.2 | 6.8 |
| test_uri_requiring_selection.py | 1 | 109.4 | 109.4 |
| test_13098_cypher_inventory.py | 2 | 48.4 | 38.3 |
| test_14002_record_only_journal.py | 3 | 47.4 | 35.2 |
| test_store_sync_worker.py | 5 | 94.8 | 19.2 |
| test_s4_reeemit_tax.py | 1 | 10.7 | 10.7 |
| test_battery_corpus.py | 1 | 8.5 | 8.5 |
| test_consolidation_4way.py | 2 | 10.1 | 5.3 |
| test_surface_manifest.py | 6 | 71.2 | 21.6 |
| test_11653_s3_hold_not_add.py | 4 | 21.5 | 8.9 |
| test_extractor_v2.py | 2 | 7.2 | 3.9 |
| test_index_cli.py | 2 | 5.9 | 3.0 |
| test_13685_entity_vector_backfill.py | 1 | 2.4 | 2.4 |
| test_client_surface.py | 1 | 12.8 | 12.8 |
| test_write_verb.py | 1 | 5.6 | 5.6 |
| test_hosted_api.py | 4 | 16.3 | 5.2 |
| test_commit_endpoint.py | 2 | 9.4 | 4.7 |
| test_billing.py | 1 | 4.2 | 4.2 |
| test_monitoring.py | 5 | 16.3 | 4.0 |
| test_embedded_evidence.py | 1 | 3.8 | 3.8 |
| test_ci_selection.py | 4 | 82.6 | 43.6 |
| test_pack_shipping_wheel.py | 1 | 40.7 | 22.2 |
| test_epic903_scheduler.py | 1 | 19.1 | 19.1 |
| test_skip_guard.py | 3 | 55.4 | 18.9 |
| test_12592_supersede_door.py | 1 | 5.1 | 5.1 |
| test_dr_endpoints.py | 1 | 4.1 | 4.1 |
| test_epic903_modes.py | 2 | 6.9 | 3.5 |
| test_index_directory.py | 1 | 3.4 | 3.4 |
| test_battery_setup.py | 4 | 178.9 | 88.0 |
| test_import_endpoint.py | 2 | 120.4 | 60.2 |
| test_source_inheritance_own.py | 1 | 54.5 | 54.5 |
| test_ep_selector.py | 1 | 27.6 | 27.6 |
| test_graph_diagnostics.py | 1 | 18.6 | 18.6 |
| test_markers.py | 2 | 22.9 | 12.9 |
| test_epic903_warmstart.py | 4 | 39.5 | 10.4 |
| test_platform_seams.py | 7 | 92.7 | 20.0 |
| test_ingest_v2_consolidation.py | 1 | 15.5 | 15.5 |
| test_relationships_bounded.py | 3 | 31.5 | 11.7 |
| test_hosted_volunteer_context.py | 1 | 9.6 | 9.6 |

## Outcome (suite totals across jobs)

- passed: **58125** · failed: **0** · error: **0** · skipped: **359** · xfailed: 14 · xpassed: 0
- watchdog-killed mid-suite: yes
- summary-less legs — no pytest summary line: `pytest-log-test-f/pytest.log`
  - their FAILURES are counted (from progress lines); their PASSES and SKIPS are not — a log without a summary cannot establish them. Read `passed` as a LOWER BOUND for the run, not as a total.

## Flake signal

> Proxy: failed-test lists from consecutive weekly samples. A test that failed in one
> sample and is absent from the next sample's failed list is a *candidate flake*.
> Per-test rerun-based flake rate becomes exact once the retry protocol lands (#1477).

| Test | Failed (run) | Passed again (run) |
|---|---|---|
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
| `tests/test_uri_env_mutations_declared.py::test_uri_env_mutations_declared` | `45071394329` | 2026-11-30T04:38:33Z (`46297096840`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_HOLD_NONE` (the clause is negated)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_HOLD_NONE`'s tail lookahead (a qualifier after `hold none`)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_ONE_ENTRY` (`re.escape` \u2014 the filename's `.` is a wildcard unescaped)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_ONE_ENTRY` (a qualifier AFTER the name)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_ONE_ENTRY` (a quantifier replaces the colon)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-`_ONE_ENTRY`'s tail lookahead (a qualifier between the name and the clause)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-neighbour loop (a number on a line naming the ENTRY)]` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the `sentence_numbers` arm (a number with NO cite separator)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the `slow_files:` leak arm]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the `surfaces:`-above-`carve_out:` ordering arm]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the absent-or-empty `slow_files:` arm]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the basename comparison (a PATH-PREFIXED entry in `slow_files:`)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the different-capstone arm (`elif carve != [ENTRY]:`)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the doc-wide `_MANIFEST_CITE` arm (a YEAR-shaped number the other two refuse)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the duplicate-key refusal]` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the empty-manifest refusal (`_parse_manifest` returns None)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the holds-one arm on the manifest side]` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| ``tests/test_7949_capstone_measure.py::test_each_block_arm_reds_on_the_mutation_it_guards[<lambda>-the non-list shape guard (a VALID mapping-shaped `slow_files:`)]`` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_measure.py::test_the_bundles_cites_resolve_where_the_bundle_says_they_do` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_measure.py::test_the_epic_bundle_cites_the_branch_rederived_resolve` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_verdict_check.py::test_the_probes_line_citations_resolve_too` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_7949_capstone_verdict_check.py::test_the_readmes_line_citations_resolve_to_the_symbols_they_name` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |
| `tests/test_demo_session_read_exclusion_8290.py::test_the_hosted_api_cite_notes_state_one_measurement_and_the_pivot` | `43792641690` | 2026-11-23T05:52:50Z (`45071394329`) |

## History (bounded to last 52 samples)

| Sample | Run | Conclusion | Passed | Failed | Error | Skipped | Steps max job (s) |
|---|---|---|---|---|---|---|---|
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
