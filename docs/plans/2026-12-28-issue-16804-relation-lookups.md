<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16804#issuecomment-8156469792 -->

# Bound conflict lookups for evidence writes

## Scope + Plan — #16804

1. **Confirmed problem** — Two conflict queries constrain endpoint keys without the label that precedes each key in its index. With six missing IDs, both exceeded a 3 s read budget. High confidence in this contributor. Reject the change if a legal endpoint disappears or a small lookup still scans the broad relation range at production scale.
2. **Alternatives considered** — Constrain the existing indexes using the complete label domain. A key-first index adds write cost and a migration. Guessing a single label from the caller loses same-key matches across labels. Increasing the deadline leaves the scans intact.
3. **Complexity + domains** — Standard, PostgreSQL and SDK. Preserve the closed-set conflict rules and tenant scope.
4. **Integration Surface Map** — Check query bindings through the scoped SDK. Check result parity with a real record database, and the query plan with six synthetic IDs at production scale.
5. **Research** — [DDL, query comparison and PostgreSQL documentation](https://github.com/daniel-ospina/tortoise/issues/16804#issuecomment-8156469792).

### Wiring

| Caller in tortoise/sdk.py at c82f9ab282 | Consumer | Change |
| --- | --- | --- |
| 17356, 50402, 54161 | _mechanism_conflicts_for_pairs | Individual, ingest and question callers share one check |
| 17212 | _mechanism_population_in_record | Preserve sorted IDs and JSONL path |
| 23531 | _mechanism_population_pg | Bind every target label for operator hits and every source label for bare edges |

### Implementation steps

1. Exercise both SQL statements via the tenant-scoped fake, asserting the identity domain and ID bindings. Run against the original code.
2. Bind the six record node labels plus Concept as an array in each matching WHERE clause. Leave operator expansion, joins and status filtering intact.
3. Verify the database domain and mixed labels against PostgreSQL. Compare execution plans under the app role. Run the question and mechanism suites.

**Rounds:** 1 (verifiers: 1, class: code)

### Review Scope Contract

**Class:** code

- R1 A missing or misordered label filter leaves the broad scan. Check the query predicates, arguments and read-only EXPLAIN with synthetic IDs.
- R2 A partial domain drops conflicts. Verify the domain against the migrated node_identity constraint and exercise same-key cross-label edges, Session and Concept in PostgreSQL.
- R3 The wrong alias narrows operator expansion or leaks scope. Check unrelated graphs, terminal status, multi-input expansion, bare edges, the tenant GUC and single-ID behavior.

**Threat classes** (not adversarial).

**Out of scope** — changes to the time limit, ranking, writes or public API. Measure overall question latency separately after deployment.

**Acceptance** — all three risks covered, bounded queries and no unresolved in-scope findings.
