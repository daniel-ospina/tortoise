---
title: "Scoped semantic candidate retrieval for entity review"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-31
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: entity resolution, D4 Option F, ENTITY-VERDICT-BANDS.md
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17487#issuecomment-8259878854 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
# Scoped semantic candidate retrieval for #17487

The epistemic team owns this implementation under D4 Option F and Storage Architecture §14.3.
The first deliverable addresses the semantic cutoff independently of the later scoring and evaluation work.

## Confirmed problem

At d5acf768e830, `tortoise/entity_resolver.py:1020` tests
`if include_semantic and len(entities) <= SEMANTIC_MAX_ENTITIES:` and
`tortoise/entity_resolver.py:197` sets `SEMANTIC_MAX_ENTITIES = 2000`.
The full matrix (`sims = unit @ unit.T` in `_semantic_matrix` at `tortoise/entity_resolver.py:837`) stores scores for
pairs the lexical blocks never visit. Raising the limit retains quadratic storage.
Restricting search to a global nearest-neighbour index then filtering by caller
would let hidden records displace visible matches. Confidence in this diagnosis is high.

## Approach

Preserve the current multi-key union and rejection guards. Keep one normalized
vector per admitted entity and compute cosine only for pairs considered.
Use bounded encoder batches. A degraded TF-IDF vocabulary is local to a fit,
so fit it once as sparse rows over the admitted names if a batch degrades.
Use the record connection on hosted requests with an effective tenant. Build
transaction-local pgvector and pg_trgm indexes separately per label over the
already visible folded names. A scan-local index costs a build but preserves
the resolver's text, covers rows missing from record vectors and excludes
hidden competitors from the index entirely. Use bounded nearest-neighbour
pairs as extra blocks. A trigram neighbour alone confers no merge authority.
The existing spelling and external ID paths stay authoritative. If record
extensions are absent, log the degradation and retain the same embedded
blocked comparison path. Make no persistent schema changes at runtime.
Use disposable PostgreSQL with the extensions enabled. Provision pg_trgm in an idempotent record_entity_trgm migration in
`supabase/migrations/` and register it in `tests/test_9078_record_written_by_production_path.py`.
No production database is touched. Use the bounded `record_serve.open_record` and
tenant-verified `record_projection.scope_connection` doors. Missing tenant means embedded only.
An unavailable connection, timeout or absent index extension logs degradation and
discards all partial indexed pairs. Scope verification failure aborts. Graph read
failure still raises EntityScanUnavailable. Never send hidden names or IDs to SQL. No new MCP, SDK method, or ontology.

### Integration Surface Map

| Boundary | Test layer | Failure to catch |
| --- | --- | --- |
| Visibility to encoder and SQL | Integration | Hidden records entering a neighbourhood |
| PostgreSQL to candidate list | Disposable database | Unindexed all-pairs work, cross-label pairs, missing extension |
| Candidate list to approval | SDK integration | Recomputed winner differs or becomes automatically mergeable |
| Embedded encoder | Unit and scale | Dropped tail pair, inconsistent fallback vocabulary, invalid dimensions |

### Verification Plan

Exercise 2,501 or more visible entities with a semantic-only pair after the old cutoff.
Use the existing embedded test seam and a local disposable PostgreSQL instance.
Check the actual query plans, comparison boundaries and Python peak allocations. Use tracemalloc around
the already warmed 4,098-row scan of sparse blocks with short vectors and require
peak below 48 MiB (a 4,098-square float32 matrix alone exceeds 64 MiB).
The live test in `tests/test_11642_vector_move_live.py` runs under
`python-ci.yml` test-record-postgres, using TEST_RECORD_DB_URI and its
non-bypassing application role on pgvector/pgvector:pg16. On a configured
database require both extensions. Capture EXPLAIN on the production SQL
against 2,501 rows and assert both distance index scans. Check pg_class
on the same pooled connection after rollback, including the failure path.
Exercise list, explicit rejection and ordinary approval through the private
SDK methods with a carried tenant, contrasting a physically isolated fixture
with one containing a hidden competitor.
The separate #12296 result requires real independently labelled pairs, a baseline
and closure measurements. No synthetic result can satisfy that criterion.

### Wiring

| Caller | Action |
| --- | --- |
| SDK list and both entity verdict calls | Pass the carried tenant down both paths alongside ambient scope |
| entity_candidates and entity_pair_for | Share the same blocks, ordering and visible identifiers |
| Record writer | Reuse tenant resolution and connection, roll back temporary work before returning the connection |
| Existing BlockIndex | Preserve exact, fuzzy, rejected and never-merge behaviour, including missing model |

### Task 1 — Embedded comparison

**Intent** Keep the semantic rung available above 2,000.
**Acceptance** A semantic-only pair survives in a 2,501+ population, hidden rows
do not reach the encoder and a broken encoder preserves lexical results.
**Files** `tortoise/entity_resolver.py`, `tortoise/entity_semantic.py`, `tests/test_17487_entity_semantic.py`.
Write the scale test, see the missing pair, replace the matrix, then run
`TORTOISE_TEST_CARVE_OUT=1 uv run pytest -q tests/test_17487_entity_semantic.py tests/test_12047_entity_resolution.py`.

### Task 2 — Indexed neighbourhoods

**Intent** Add cross-block recall while preserving admission and human review.
**Acceptance** PostgreSQL can retrieve a pair absent from lexical blocks.
An unseen entity, rejected pair or other label cannot contribute. New pairs are
review-only and re-derived consistently. No temporary data survives a scan.
**Files** The same modules plus `tortoise/sdk.py`, `tests/test_11642_vector_move_live.py`,
`supabase/migrations/<stamp>_record_entity_trgm.sql` with its matching Migration header,
`tortoise/record_projection.py` (RECORD_MIGRATIONS) and
`tests/test_9078_record_written_by_production_path.py` (RECORD_REAPPLY_STEPS).
Register the unit test in `config/ci-surfaces.yml` and load pg_trgm in the PGlite
schema harness `supabase/tests/pglite/validate.mjs`. Run
`TORTOISE_TEST_CARVE_OUT=1 uv run pytest -q tests/test_9231_record_migrations_trigger.py tests/test_11642_vector_move_live.py`
with TEST_RECORD_DB_URI set to a disposable server and require the live cases to execute.
Run the failing indexed test, implement the scoped index path and run it again.
Check `uv run ruff check` on changed Python, `uv run python tools/ci_selection.py --integrity`
and `uv run python tools/sdk_privatise.py --check`.

### Review Scope Contract

**Class:** code

- R1 Missing recall or quadratic semantic storage → scale test, bounded encoder calls and 48 MiB allocation assertion.
- R2 Scope or label interference → compare scoped and physically isolated fixtures, including SDK outcomes, index plans and pooled cleanup.
- R3 New authority or rejected-pair revival → verify proposal flags, rejection and re-derivation.
- R4 Bad encoder, missing extension or query failure → logged fallback and preserved lexical rows. Reject unverified scope and preserve graph read errors.

**Threat classes** (not adversarial). This change consumes existing admission decisions.
**Out of scope** Independent scorer calibration, dashboard changes and publishing the real benchmark remain tracked by #17487.
**Acceptance** Every risk has test evidence and no open defect on this slice.
