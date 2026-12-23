<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7958555296 -->
<!-- plan-review: cycles=1, status=clean, version=1.0.0 -->
# Cutting the close-reading fan-out in the selection write

**Team:** epistemic-team
**Goal:** Remove avoidable per-reading work from the `selectedIn` selection path while preserving the close record and its provenance exactly.

1. **Confirmed problem** — A six-option `tortoise_link_entities(relation="selectedIn")` on an existing decision issued 254 graph statements, 14 journal rows and, on hosted, one record transaction per row inside the 10 s wait bound. Measured on an embedded graph: six of those statements were 400-row connection advisory scans, 72 were a per-reading `link_entities("references")` re-write of an edge the reading's own `EventRecorded` payload already materialized, and six were per-reading provenance lookups.
2. **Alternatives considered** — Deferring `close_readings` off the request thread would change the echoed reply contract. Collapsing the reading plus its `about*` edge into one record needs a fold change. Rejected both; this change removes work that produces no new graph state.
3. **Complexity + domains** — Standard. Python decision-reading writer, shared by the selection door and the repair call. No decision, surface, quota, deadline, schema or persistence change.
4. **Integration Surface Map** — Direct service tests cover the selection door and the repair call. Existing close-reading, rebuild-parity and write-latency suites cover the same doors.
5. **Research** — [Live measurement and source lines](https://github.com/daniel-ospina/tortoise/issues/16700#issuecomment-7958555296).
6. **Wiring** — See the Wiring table below.
7. **Implementation steps** — Measure the selection path's statement counts. Drop the duplicate provenance write, batch the provenance verification, run the fan-out inside the existing composite-write scope, then re-measure and run the adjacent suites.
8. **Rounds:** 1 (verifier: 1, class: code). Returned NO ISSUES FOUND.

## Wiring

| Caller | Effect |
| --- | --- |
| tortoise/decision_readings.py `close_readings` | Removes the per-reading `link_entities("references")` write; the reading's `EventRecorded` payload (`sourceUrl`) stays the single writer |
| tortoise/decision_readings.py `_provenance_linked_many` | One lookup answers provenance for every reading this call wrote or already held |
| tortoise/decision_readings.py `_write_pending` | Runs the reading sub-writes inside the SDK composite-write scope, so no 400-row connection advisory scan per reading |
| tortoise/sdk.py `_composite_write_scope` | Reused as-is; it is restored before the selection door returns |

## Review Scope Contract

**Class:** code

### Risk surface

- R1 Provenance lost or unverified. Every reading must still carry `(Source)-[:references]->(Event)` live and after a rebuild, and a missing edge must still be reported in `provenance_unlinked` on both the writing exit and the already-recorded exit.
- R2 Advisory scope leaks. The composite-write scope must skip the connection scan only for the readings' internal sub-writes and must be restored before a later public door writes.
- R3 Close record drift. The written readings, their numbers, basis, `about*` link and skip/complete behaviour on repair calls must be unchanged.

**Threat classes** (not adversarial).

**Out of scope — must NOT be raised** — pre-existing latency in other stages, the record-writer transaction boundary, SKOS revision probes, style, alternative architectures.

**Acceptance** — Each risk has its named evidence and no unresolved in-scope finding.
