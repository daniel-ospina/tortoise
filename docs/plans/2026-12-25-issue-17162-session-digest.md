<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8064278071 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# Bound the Session delivery lookup

### Scope + Plan — #17162

1. **Confirmed problem** — High confidence for this contributor. The [measured binding probe](https://github.com/daniel-ospina/tortoise/issues/17162#issuecomment-8064278071) filtered 50,808 rows for a dated miss. Reject the change if a precise digest can match solely by alias or if the exact probe still scans that tenant.
2. **Alternatives considered** — Keep the existing alias test only when the requested digest equals the undated alias. Removing it outright breaks journal retries. A new index adds deployment work when the existing digest index already bounds exact matches.
3. **Complexity + domains** — Standard internal PostgreSQL query change. Preserve the [retry decision](https://github.com/daniel-ospina/tortoise/issues/16378#issuecomment-7756975724), schema, tenant isolation and delivery order.
4. **Integration Surface Map** — Unit tests cover generated SQL and parameters. PostgreSQL replay tests cover delivery semantics and restore. Read-only EXPLAIN measures index access.
5. **Research** — The alias arm at `tortoise/record_projection.py:5655-5657` can only produce the spelling defined at `tortoise/source_identity.py:343-345` for this payload. The existing index ends in digest at `supabase/migrations/20261217000000_record_session_delivery_binding.sql:31-32`.

### Wiring

| Caller | Consumer | Check |
| --- | --- | --- |
| `mutations_for` at record_projection.py:9327 | `_session_binding_plan` at 5966 | SessionRecorded and SessionDeleted enter before mutation |
| `_session_binding_plan` at 5985 | `_session_allow_new_sql` at 5630 | The same record supplies the digest at 5979–5980 |
| Unpositioned, numbered stable and numbered positional probes at 5666, 5820 and 5833 | Session binding predicate and parameters | Keep alias comparison only for the undated alias, preserving all other conditions |

### Implementation steps

1. Extend the lifecycle query matrix in `tests/test_16861_session_journal_lifecycle_index.py` and reproduce failure on the current SQL.
2. Choose the SQL predicate and parameter tuple together. Run the matrix and the session replay cases in `tests/test_9078_record_written_by_production_path.py` against isolated PostgreSQL.
3. Compare the precise lookup plan with the measured baseline. Monitor post-deploy errors separately and keep incident recovery open pending reconciliation.

**Rounds:** 1 (verifiers: 1, class: code)

### Review Scope Contract

**Class:** code

- R1 A precise lookup scans unrelated bindings. Assert exact SQL without the alias arm across dated and identified deliveries, and verify the digest index condition.
- R2 An anonymous retry loses its alias or refuses a fresh identified delivery. Assert the alias arm and run retry, restore and replacement tests.
- R3 Parameter shifts alter another condition. Check placeholder count, digest argument positions and PostgreSQL execution for both delivery modes.

**Threat classes** (not adversarial).

**Out of scope** — unrelated failures, new indexes, broader replay policy, prose preferences.

**Acceptance:** Each risk has passing evidence and no remaining in-scope findings.
