<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/15914#issuecomment-7677407100 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->
# Bounded org eviction implementation plan

> Use executing-plans for this work.

## Scope + Plan — #15914, automatic multi-graph drain

**Goal** — Restore progress when no one graph can absorb the org excess. Keep automatic eviction enabled and Postgres authoritative per Daniel’s #13989 decision. No operator CLI, restore, search, production actions or hosted graph access in this change.

**Team** — epistemic-team

1. **Confirmed problem [high]** — At base 91de642984 all four 127 MB graphs refuse a 406 MB excess. The generic probe cannot read three scanned labels and Point can consume the scan. Falsifier from research: an unchanged hook drains this case with individually servable cold nodes.
2. **Alternatives** — Clamping the write graph alone cannot reach cold siblings. Independent full passes multiply work, race on stale totals and can drain past target. Coordinate a bounded round across measured active graphs, rechecking total under a nonblocking transaction lock before each graph. Keep the single-graph feasibility function for shadow tools.
3. **Complexity + domains** — Complex backend storage, concurrency and tenancy. No SDK or MCP change.

### Integration Surface Map

| Surface | Flow and contract | Test layer and failure modes |
| --- | --- | --- |
| Control plane and live meter | Inbound active org, namespace, stable ID and bytes | Hook integration with controlled metadata. Refuse incomplete counts, foreign rows, duplicate identities, missing write graph, default alias and mismatched handles |
| Usage, pin and lease gates | Inbound cold order for one org with per-graph protection | Unit and hook checks for dense Point, hot, held, absent and timed-out candidates |
| Postgres and FalkorDB | Read scoped layer rows through app role, mutate only matching cache nodes | Four disposable graphs and real record, wrong graph, id reuse, lease, partial markers and invalidations |
| Concurrent workers | Contested org total | Simultaneous attempts, held advisory lock, released lock, fresh remeasurement and shared budgets |

### Verification Plan

High architecture risk. Run unit and full local integration, plus write-door smoke via the existing gate. No UI or SQL business function changes. Flag races, repeated per-node probes and silent holds. Bound work per invocation, explicitly roll back the lock transaction and retain the gate’s independent admission decision.

**Research** — [Research and pinned source locators](https://github.com/daniel-ospina/tortoise/issues/15914#issuecomment-7677407100). The merged research stage supersedes writing-plans Step B. Recheck the sources at 91de642984. Relevant additional contracts at that base are `tortoise/graph_identity.py:149` (`def accepts_as_namespace(org_id: str, graph_id: str | None, name: Any) -> bool:`), `tortoise/record_writer.py:1550` (`"""Return the handle to the pool. Idempotent, and never raises.`) and `tortoise/cache_evictor.py:712` (`f"UNWIND $rows AS r MATCH (n) WHERE id(n) = r.id AND n.{quote} = r.key "`).

### Wiring

| Caller | Action |
| --- | --- |
| `quota._graph_storage_write_seams → build_production_make_room → _run_production_pass` | Retain arming, independent meter re-read, nonblocking org mutex and triggering-graph cooldown. Refuse org and carried/explicit tenant conflicts. |
| `_run_production_pass → hosted control plane query_with_total + measure_org_live_storage` | Require one complete active snapshot matching measured names and the write tenant. Validate stable IDs, active status, exact canonical or supported legacy locator and unique names. Never infer IDs from names, never use the default sentinel. Outside hosted mode use only the explicitly bound write graph, never registry IDs as sibling authority. |
| `coordinator → rank_from_usage_signal → make_room` | Rotate measured nonempty graphs over attempts, bounded to four graph slots, share 5,000 scan rows, four 250-candidate batches and one monotonic deadline. Give labels separate shares and reserve graph slots so a held graph cannot starve siblings. If a ranked batch is entirely held, advance a bounded per-graph continuation over the cold candidates next time, resetting after exhaustion. A full unservable Point batch must not block a later eligible label forever. No per-graph reset of the overall budgets. Use guarded sibling handles on the same DB. |
| `_open_record_probe → scope_connection → read_node` | Take pg_try_advisory_xact_lock on an org-derived key before refreshing the full org and revalidating identity. Keep it through that graph’s work and invalidation, roll back before pool return. Recompute remaining target as max(0, graph size minus current org excess). Stop under target, on bad measurement or unknown mutation. A failed SQL probe can abort the lock transaction. Cancel the entire pending batch and halt on probe exception or lost transaction, including earlier positive probes. Verify transaction health just before mutation. No lock acquisition past the deadline. |
| `make_room → cache_evictor.evict_selected → _delete_nodes` | Require unique label/key resolution (read up to two IDs and reject duplicates), keep pins, existing executor-level leases, PARTIAL, snapshot invalidation. Require a single matching label alongside internal ID and record key in the delete for this path only. Check the deadline during planning and before mutation. Keep census callers unchanged. Lease coverage is confined to the executor when supplied a registry, as at base (cache_evictor.py:1769, `held_leased = ReadLeases() if leases is None else leases`). Test a lease acquired during probing there. |
| tools/projection_eviction_shadow.py, tools/fault_in_13103.py and direct make_room callers | Keep independent arithmetic and generic executor defaults compatible. |

### Task 1 — Bound scans and validate deletes

**Intent** — Keep each candidate in the identity domain the record can answer.
**Acceptance** — All five eligible labels get a scan share. Unsupported labels, conflicting identities and expired batches survive.
**Files** — Modify `tortoise/projection_eviction.py`, `tortoise/cache_evictor.py` and `tests/test_13989_live_eviction_wiring.py`.

1. Write dense-label and identity-race behavior tests and run them red.
2. Limit the production scan to Point, Event, Source, Object and Subject. Bind identity at deletion and test again.

### Task 2 — Coordinate the org pass

**Intent** — Reduce a four-graph org under target safely across attempts.
**Acceptance** — The gate sees fresh bytes, protected keys stay resident and peer workers cannot both act on one excess.
**Files** — Modify `tortoise/projection_eviction.py` and `tests/test_13989_live_eviction_wiring.py`.

1. Add failing four-graph and contention checks with disposable Postgres and FalkorDB plus invalid metadata cases.
2. Wire the coordinator and scoped probes as above. Run `uv run --extra postgres python tools/test_lane.py run -- tests/test_13989_live_eviction_wiring.py tests/test_13989_projection_eviction.py tests/test_13989_eviction_arming.py -q` with disposable TEST_RECORD_DB_URI via worktree_report. Expect green. Mutate refusal branches, restore and repeat, lint and typecheck.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 Multi-graph stall or stale excess → four-graph before/after storage and gate re-read, stop once under target.
- R2 Unlicensed deletion → wrong org/graph, invalid active identity, missing record, two identical single-label keys, executor lease taken during probe, ambiguous or recycled node, hot and pinned survivors.
- R3 Unsupported or starved labels → dense Point and real record-backed eligible labels, excluded populations untouched, progress beyond a full batch of held Points.
- R4 Overlap or budget overrun → concurrent calls, two DB sessions including a SQL failure after a successful probe and lock acquisition by a peer with zero deletes, cooldown, candidate cap and expired deadline before delete.
- R5 Stale views after mutation → partial markers and meter/snapshot invalidation including unknown delete outcomes.

**Threat classes** — (not adversarial).

**Out of scope** — Existing unrelated defects, prose preference, alternate architectures, test shape, operator CLI, restore #16070, search #15546 and production verification.

**Acceptance** — Each risk has evidence and no open finding remains on the declared surface.
