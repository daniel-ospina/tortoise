---
title: "Verify partial coverage before projection eviction (#16165)"
type: engineering
domain: platform
doc_status: live
subjects.team: epistemic-team
aboutSubjects: tortoise-infra
aboutObjects: falkordb, postgres
created: 2026-12-13
---

<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
# Verify partial coverage before projection eviction

## Decision

The owner approved keeping automatic eviction and requiring verified partial
residency before the first eligible deletion. [Issue and scope](https://github.com/daniel-ospina/tortoise/issues/16165).
At #16164 head `851389c606`, a crash after deleting and before writing the
marker can leave a graph claiming complete coverage. A finally block cannot
repair a killed process. A failed declaration must leave candidates resident.

## Wiring

| Change | Consumer | Evidence |
|---|---|---|
| `projection_eviction.make_room` | Require a partial declaration and strict singleton readback before the first eligible deletion on this graph. Stop on uncertainty. | Read misses route to Postgres after a lost delete reply. |
| `cache_evictor.evict_selected` | Prepare only for live eligible projection batches. Keep the final lease, lock and deadline checks. | Held and dry runs leave markers alone. |
| `cache_evictor._delete_nodes` | Require the marker in the same statement as the projection delete. Leave census traffic unchanged. | A later reset prevents deletion. |

Both strict readback and the DELETE predicate must require exactly one
`:Meta {key:'residency'}` with `coverage='partial'` and `hot_keys=[]`.
Exercise a competing writer adding the candidate to hot keys while retaining
partial coverage. A lease acquired during marker I/O must hold that node,
even though the marker may conservatively remain partial. Batches already
held before preparation must preserve the existing marker.

## Verification Plan

Run the three `test_13989_*` files and cache eviction executor, pin and CLI
tests with disposable FalkorDB and Postgres. Use the existing four-graph
case to check tenant isolation and the real record probes. Inject failures
around marker writes, readback and deletion on a disposable graph. Verify
the actual graph and reader-visible result after each refusal. Rerun
independent reviews and verify final hashes. No production actions.

## Review Scope Contract

**Class:** code

- R1. Failed or ambiguous marker operations cannot delete data.
- R2. Record checks, transaction checks, deadlines, leases and pins remain effective.
- R3. Dry and all-held batches stay observational. Existing census behavior stays intact.
- R4. A changed or duplicated marker cannot authorize the delete. An interrupted
  or failed delete can conservatively leave the marker partial. Only verified
  refill can safely undo that declaration.

Out of scope — recovery, live rollout and changes to search ranking.
