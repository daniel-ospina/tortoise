<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8065094099 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->

# Avoid rewriting unchanged capture turns

## Scope + Plan — #17162

1. **Confirmed problem** — [The production sample](https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8065094099) had 179 identical repeats among 198 repeated turn IDs. The unqualified update at `tortoise/record_projection.py:9134-9142,9214-9215` on c77d1a24ec rewrites them. High confidence in the redundant work. Reject this optimization if identical rows already keep their tuple versions or replay diverges.
2. **Alternatives considered** — Compare the locked row with the proposed update inside the existing upsert. A prior SDK read can become stale and skipping the carrier would remove journal history. Further reducing batch size still rewrites every row.
3. **Complexity + domains** — Standard PostgreSQL projection change. Preserve #10017 record storage, delivery order, trigger effects and the capture API.
4. **Integration Surface Map** — Exercise real PostgreSQL under the tenant role. Test generated statements including adaptive splits, mixed shapes and duplicate IDs.
5. **Research** — Compare supplied columns and the merged properties expression. Preserve work for missing or stale derived state per `supabase/migrations/20261214022242_record_skos_columns.sql:551-598`, `20261219010000_record_skos_legacy_kind_map_16871.sql:33-54` and `20261223030000_record_point_search_tsv_and_autovacuum.sql:70-89`.

### Wiring

| Caller in record_projection.py at base | Consumer | Effect |
| --- | --- | --- |
| _turn_row_statements 8991–9012 | _batch_turn_rows_statements | Keep duplicate fallback, identities and CONTAINS unchanged |
| _batch_turn_rows_statements 9134–9142 | _render_turn_row_chunk_statement | Attach one null-safe condition per column shape using the existing merged props expression |
| _AdaptiveTurnPointBatch.statements 9163–9169 | Same renderer | Keep the condition during splits |

### Implementation steps

1. Prove identical replay changes PostgreSQL xmin today in the production-path suite.
2. Guard only ordinary typed turns on a schema with the derived columns. Retain the update for explicit or historical kind provenance, changed inferred mappings, missing or stale kind links and stale text search state.
3. Verify edits, NULLs, property merges, replay, relationship repair, adaptive batches and a repeat capture on isolated PostgreSQL.

**Rounds:** 2 (verifiers: 1, class: code)

Round 1 identified missing coverage for an extra stale link and an obsolete inferred ID. Round 2 verified the expanded R3 cases.

### Review Scope Contract

**Class:** code

- R1 Unchanged rows still rewrite. Assert stable xmin across transactions for actual pointKind event turns (sdk.py:4737–4744), including a NULL inferred ID without a link, on repeat and check split statements.
- R2 Changed values or property removals disappear. Verify content, embedding, optional columns, merged properties and tier changes.
- R3 Skipping an update suppresses trigger repair. Test a missing kind edge, a correct edge plus an extra stale edge, an outdated inferred ID with its corresponding edge intact, and stale search projection under the tenant role. Assert the current inferred ID and only its correct edge survive. Leave unusual provenance on the original path.
- R4 Batching changes order or drops relations. Run mixed-shape, duplicate-ID, CONTAINS and split tests.

**Threat classes** (not adversarial).

**Out of scope** — broader incident recovery, schema or timeout changes and unrelated producer behavior.

**Acceptance:** Each risk has passing evidence and no open in-scope findings.
