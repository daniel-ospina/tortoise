<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16191#issuecomment-7685327904 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# SKOS record upgrade without prolonged table locks

> Use `executing-plans` for this implementation.

**Team:** epistemic-team · **aboutSubjects:** epistemic-team · **aboutObjects:** tortoise, #16191 · **doc_status:** live

### Scope + Plan — #16191

1. **Confirmed problem** — [Run 49195439811](https://github.com/daniel-ospina/tortoise/actions/runs/49195439811/job/151340185040) timed out updating points under the locks acquired by earlier DDL. Confidence high from the incident and a local CLI 2.122.1 transaction probe. Reject the split if an independent read or write blocks during point backfill or an eligible historical row is missed on retry.
2. **Alternatives considered** — Extending the original timeout prolongs the lock. A loop inside one transaction keeps every changed row locked until completion. Concurrent builds can leave an invalid index on cancellation and cannot run in an explicit transaction. Keep each file transactional and isolate each table's index build.
3. **Complexity + domains** — Standard backend task with standard architecture, ontology and config ratings. Preserve #15783 semantics and the normal release workflow.

### Integration Surface Map

| Surface | Contract and failure | Test layer |
| --- | --- | --- |
| Supabase CLI → Postgres | Release DDL locks before DML. Error rolls back its version and retry resumes. | Disposable CLI upgrade and failure injection |
| Record rows, Concept, relations | Preserve non-null IDs, skip blanks, map legacy strings, join by org and graph, avoid stale edges and duplicates | Real PG16 upgrade, race and replay |
| Registry → wheel and probes | All SQL ships in order, fresh and existing installations reach the same schema | Pytest, wheel inspection and clean bootstrap |

### Verification Plan

Run record and SKOS pytest suites against disposable pgvector PG16, the migration prefix check, Git rename detection against the specified base, a CLI upgrade and replay, and Python syntax checks. No UI or new client dependency. Check contention, missing targets, nulls, duplicate graph-local keys and retries. The parent owns exact-head CI, including the live append-only verdict.

5. **Research** — [Findings](https://github.com/daniel-ospina/tortoise/issues/16191#issuecomment-7685327904) cover PostgreSQL lock lifetimes, Supabase migration history and rollback. Standard workflow replaces the separate pattern pass. The relevant anchors are `.github/workflows/supabase-deploy.yml:300`, `.github/scripts/check-migration-append-only:35` and `pyproject.toml:340`. The dispatcher observed only the old version pending before the failed apply and absent schema afterwards. The GitHub check must still confirm unapplied endpoints.

### Wiring

| Consumer | Change |
| --- | --- |
| Supabase deploy, PGlite | Discover ordered SQL automatically. Leave release and drift guards intact. |
| record_projection, setuptools, Docker | Register every forward record file. The existing wheel glob and image copies pick them up. |
| #9078 bootstrap, #7950 and #7983 probes | Apply in registry order, including the missing Concept foundation in all three probes (#16148). |
| SKOS resolver, seeder and #15783, schema placement tests | Keep mapping parity, refresh file references and retain later seeding of missing Concept edges. |

### Task 1: Reproduce blocked access

**Intent:** Demonstrate the outage on disposable Postgres.
**Acceptance:** Use a fresh throwaway database with the record migrations through Concept foundation. Hold a backfill transaction open after point DML. An independent session must read and write an unrelated row before commit, including retry. After metadata commits insert a new unknown kind, revise a historical statement to an unknown kind and assign an explicit mapping to another row. Verify the revised row retains the original statement ID and matching edge while the explicit mapping wins. Verify it stays null without an edge through rollback, retry and replay while a historical unknown maps to core:other. Verify mapping, validated status, indexes and graph-local edges after replay.
**Files:**
- Test: `tests/test_9078_record_written_by_production_path.py`

Add an integration case to the existing armed Postgres suite. Run it against the unsplit SQL first. Exercise interruption and restart with the pinned CLI separately.

### Task 2: Separate metadata, row updates and index scans

**Intent:** Limit lock lifetime while retaining transactional retry.
**Acceptance:** No missing eligible historical ID, no changed existing ID, six valid indexes, no duplicate or cross-tenant edges. A failure cannot advance the failed version.
**Files:**
- Modify: `supabase/migrations/20261213000010_record_skos_type_schemes.sql` via strict forward rename
- Create: `supabase/migrations/*_record_skos_*.sql` for the split phases

Use transaction-local timeouts. Add nullable columns and widen the check with NOT VALID under short lock waits. Validate separately. Freeze the historical population with one temporary text column per legacy field. Use a fast constant empty-string default only on first introduction of the target column. Drop the default in the same transaction so later inserts have NULL markers. With target columns already present, add NULL markers on full replay and preserve existing markers on partial replay. For each marked historical field, a temporary invoker trigger on the first actual kind revision snapshots the previous value into the marker (null or empty becomes NULL). Thus an empty marker means use the still-current legacy value, a nonempty marker supplies the original, and NULL is ineligible. In all cases an explicit non-null ID wins. This preserves an existing mapping on revision to an unmapped kind as required by tests/test_15783_skos_type_schemes.py:1999. Keep trigger installation atomic with metadata and remove triggers, markers and helpers in a separate short transaction after the final pass. This preserves the live writer’s null behavior (tortoise/record_projection.py:8098). Preserve CASEs, deterministic hashing and null guards. Use a migration-only invoker helper with execution revoked from public and API roles to update points in six separately committed passes of at most 50,000 eligible rows each, then finish all remaining eligible rows or abort. Key by full tenant identity, lock candidates and recheck null before writing. Remove the helper. No internal COMMIT, session state or history edits. Insert edges in a separate phase with row locks on matching entities and Concepts and conflict-safe inserts. Leave absent targets to the seeder. Use transactional partial index builds by table with short lock waits and finite statement limits. Each build can briefly block writes on its own table. Measure locally without extrapolating to hosted load.

### Task 3: Verify all consumers

**Intent:** Keep packaged bootstrap, upgrade and verification on the same schema.
**Acceptance:** Record registry, reapply, probes, SQL parity tests and built wheel agree. Git detects an R* above the base maximum.
**Files:**
- Modify: `tortoise/record_projection.py`, `tortoise/skos_kind_resolver.py`, `tortoise/skos_type_seeder.py`
- Modify: `docs/evidence/7950-capstone/probes/e2e_postgres_bootstrap.py`, `docs/evidence/7950-capstone/probes/e2e_chain_probe.py`, `docs/evidence/7983-cost-magnitudes/probes/record_read_cost.py`
- Test: `tests/test_15783_skos_type_schemes.py`, `tests/test_record_schema_placement.py`, `tests/test_9078_record_written_by_production_path.py`

Run targeted tests, prefix and packaging checks and inspect independent sessions during a scaled local replay.

**Rounds:** 3 (verifiers: 1, class: code)

1. R2 required distinguishing live inserts from historical unknowns. Added an atomic cutoff.
2. R2 required preserving the original kind on an interleaved revision. Added first-change capture.
3. NO ISSUES FOUND

### Review Scope Contract

**Class:** code

**Risk surface**
- R1 Read/write outage or stalled retry → concurrent PG probe, CLI interruption, transaction boundaries and time limits.
- R2 Misclassified interleaved custom kind, missing or overwritten mappings, invalid status/index or stale tenant relationships → live upgrade, replay, contention and catalog assertions plus existing exhaustive alias parity.
- R3 Unshipped SQL, broken fresh install or drift → bootstrap, probe, wheel, prefix, rename and CI applied-set checks.

**Threat classes** (not adversarial).

**Out of scope — must NOT be raised** — unrelated defects, different ontology or release architectures and style preferences. Newly caused or purpose-defeating issues always block.

**Acceptance:** Every risk has its named evidence and no unresolved in-scope findings.
