---
title: Preserve the selected entity when reading drift signals
type: engineering
domain: platform
doc_status: draft
created: 2026-12-29
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: "Tortoise canonical drift, #16682, #17495, #17754"
---

<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17754#issuecomment-8181995767 -->

# Preserve the selected entity when reading drift signals

<!-- issue-scoping: merged scope+plan -->
## Scope + Plan — #17754

1. **Confirmed problem** — High confidence in the static failure. The relationship match reuses the filtered node without a query boundary. Reject the fix if the drift finding persists or the test graph returns a foreign, missing, hidden or terminal signal or wrong provenance.
2. **Alternatives considered** — A single MATCH with combined filters would also avoid the shape, but would move both sets of predicates. Relying on the automatic rewrite alone leaves the guard red. Project only the matched node with `WITH n` so both filters remain intact.
3. **Complexity + domains** — Standard task, graph reads and drift reconciliation. Preserve #17495 caller visibility.
4. **Integration Surface Map** — Exercise the real signal reader with a private FalkorDB graph and run the existing drift and isolation suites. The unchanged repository scanner detects removal of the boundary even on engines where the original query works.
5. **Research** — [Scope and existing protections](https://github.com/daniel-ospina/tortoise/issues/17754#issuecomment-8181995767). One research pass covers both the query design and the source guard.

### Wiring

| Consumer | What it reads |
| --- | --- |
| `read_visible_drift_state` | Signals for one visible entity |
| `list_drift_queue` | Signals for each visible queue candidate |
| `fetch_entity_signals` | Adjacent signals, filtered before inheriting visible source metadata |

### Implementation steps

First exercise disjoint neighborhoods by primary ID, event ID and URL, including secondary identifiers on nodes with primary IDs. Include a missing ID, a hidden current neighbor, a visible terminal neighbor and a source whose visibility changes. Add the one-line query boundary and rerun the tests and guard.

### Review Scope Contract

**Class:** code

- R1 The lookup could expand from the wrong node or miss a secondary ID. Check exact results on disjoint neighborhoods and an absent ID, plus the unchanged predicate guard.
- R2 Hidden or terminal signals or hidden source metadata could contribute. Check scoped and unrestricted results, inherited tier and observation date.
- R3 Either drift caller could regress. Run the canonical drift and mixed visibility suites.

**Out of scope** — #17752, #17746, engine changes and public contracts.

**Acceptance** — All three risks have evidence. Identify any remaining unrelated guard result separately.

**Rounds:** 1 (verifiers: 1, class: code). NO ISSUES FOUND. Report the change in guard findings explicitly because #17752 is independent.
