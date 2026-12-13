---
title: "Verify complete residency after repair (#16070)"
type: engineering
domain: platform
aboutSubjects: tortoise-infra
aboutObjects: falkordb, postgres
doc_status: live
subjects.team: epistemic-team
created: 2026-12-13
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16070#issuecomment-7677407306 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Verify complete residency after repair

> Use `executing-plans` for this task.

**Team:** epistemic-team
**Goal:** Let an operator finish recovery after a full refill, without wiping a graph or declaring a partial cache complete.
**Architecture:** Add an explicit offline mode to `record-reconcile`. Require all writers, rebuilds and evictors to be stopped throughout. Before opening, require `graph_identity.accepts_as_namespace` for the org and graph, rejecting a bare ID, foreign tenant or different embedded ID even when the control plane agrees. Require the exact control-plane namespace, selected graph and confirmation to agree. In this mode scan the entire scoped record against the projection, without the partial declaration's exclusion. After a clean, nonempty comparison, atomically transition only the original partial marker to explicit complete and verify by reading it back. Never repair graph data in this mode.

### Evidence and alternatives

[Findings at 91de642984](https://github.com/daniel-ospina/tortoise/issues/16070#issuecomment-7677407306) — re-open against that commit. Ordinary reconciliation excludes cold keys. Clearing on rebuild would override preserved operator state. A blind reset could suppress fault-in. Compare the complete sets and placed values instead. A missing key passing this mode falsifies the fix. The decision on #13989 keeps eviction enabled. This is a manual offline maintenance operation, never a startup or hot-path scan.

### Integration Surface Map

| Surface | Contract | Evidence |
|---|---|---|
| CLI and tenant lookup | Require explicit `--confirm-complete NAME` and `--writers-stopped` for mutation. Reject unknown, blank and mismatched names. Compare against the opened projection. | Exercise parser and namespace refusals |
| Postgres to FalkorDB | Use the existing scoped record view and full cache scan, including any requested journal result. No exclusions. | Real disposable graph with controlled record view, previously excluded missing key and exact match |
| Residency metadata | Strictly read zero or one valid marker before scan. Detect a replaced declaration with a unique revision written by every `declare_residency`, accepting legacy absence only if still absent. Match partial + revision + marker identity and singleton in one write. Set complete with empty hot keys, preserving unrelated metadata. Read back explicitly. | Re-declare partial during verification and assert refusal, then exercise success and repeat |

### Verification Plan

Code, complex. Use Docker integration and CLI tests, mutation checks and independent data and code review. No SQL or public SDK/MCP changes. No UI. A marker revision protects against replacement, not against active data writers. The operator must quiesce them first. Reject unreadable, malformed, duplicate or changed markers, never interpreting a read error as a successful reset. An absent or already complete marker yields a named no-op after a valid full comparison. Strictly re-read and compare even for no-ops. A timeout or failed readback after a write is an unknown outcome, exit 2 with no success claim.

### Wiring

| Change | Consumer |
|---|---|
| `tortoise/__main__.py` | parser, `_cmd_record_reconcile`, JSON and text reports. Normal invocations stay observational. Use `skip_health_check=True` and `ensure_indexes=False` together (projection/__init__.py at 91de642984, open-time health probe). Confirm existence before reads with GRAPH.LIST and use `ro_query` for the initial marker lookup. Use `ro_query` for maintenance scans via `tortoise/record_reconcile.py`. No other writer, drop or remapping during the maintenance window. |
| `tortoise/residency.py` | `declare_residency` through eviction and record projection. Extend `clear_residency` with a guarded mode for verified recovery. Preserve the existing no-argument behavior. |
| `docs/infra-runbook.md`, `fly.toml` | Document prerequisites, refusals, interrupted runs and the difference between marker repair and data restoration. No flag change. |

### Task 1 — Verified reset

**Intent:** Restore complete node residency only after independently verifying the refill.
**Acceptance:** A missing node, stale proof, or wrong namespace cannot authorize the change. A matching refill permits one transition, then a no-op.
**Files:**
- Modify: `tortoise/__main__.py`, `tortoise/record_reconcile.py`, `tortoise/residency.py`, `docs/infra-runbook.md`, `fly.toml`, recovery docstring in `tortoise/projection_eviction.py`
- Test: `tests/test_record_reconcile_trigger.py`

1. Add a CLI integration journey and a competing redeclaration. Run `uv run python tools/test_lane.py run -- tests/test_record_reconcile_trigger.py -k complete -q` and verify the new case fails before implementation.
2. Add the strict marker snapshot and conditional transition via the existing metadata write scope. Guard the full comparison with explicit confirmation and second namespace lookup before changing the marker. Expose the outcome and document recovery.
3. Run `uv run python tools/test_lane.py run -- tests/test_record_reconcile_trigger.py tests/test_residency_marker.py tests/test_13103_fault_in.py tests/test_rebuild_config_preservation.py -q`. Expect no new failures. Include mismatch of a placed value, requested journal lag and malformed singleton alongside cold-key, stale or duplicate marker, namespace and failed readback refusals. Require red on removal of each new guard, including namespace and readback. Reuse existing behavior coverage for unchanged guards. Bind proofs and fresh reviews to the final implementation SHA. Repeat review after edits.

### Review Scope Contract
**Class:** code
- R1 Wrong tenant or guessed graph changes state → failed confirmation, agreed but invalid locator and control-plane tests plus opened-name check. Prove an absent graph leaves GRAPH.LIST unchanged.
- R2 Cold keys or a vacuous comparison pass → partial, empty, mismatched placed value and requested journal lag refuse, exact refill succeeds.
- R3 Stale or invalid declaration is overwritten → malformed singleton, identical-payload replacement and duplicate marker tests against a real graph.
- R4 Ordinary reconciliation, repeated operation or rebuild changes state → default read, no-op and preservation tests. Assert `mark_residency(read_declaration(g), hits=0)` remains not-hot after refusal, then hot after recovery and repeat.
- R5 Report claims completion despite an unreadable result → strict readback failure test.

**Out of scope** — projection data repair, graph wipes, live concurrent reset, unrelated pre-existing defects and prose preferences.
**Acceptance:** Each risk has evidence and no open finding remains on the declared surface.
