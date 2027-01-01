---
title: "Keep merge writes on the selected identity"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-31
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: entity resolution, STORAGE-ARCHITECTURE.md
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/12095#issuecomment-8263134702 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
# Keep merge writes on the selected identity (#12095)

**Team** epistemic-team · **Agreement** [Repository conventions](../../AGENTS.md) · **Epic** #17497, Wave 2, Gap 3

1. **Confirmed problem** — High confidence. A candidate and survivor can each share an ID with a different node. On c10a1892dac6 the strict regression failed, and the two-endpoint probe also found a Point patch in the PostgreSQL plan. Any write to another label or disagreement between the selected identity, live graph and replay falsifies the fix.
2. **Alternatives considered** — A global first-match break breaks the Source and Event update tested in `tests/test_15691_props_door_marks_dirty.py::test_a_re_keyed_label_does_not_lend_its_address_to_a_sibling_label`. A public selector changes the contract. Use the existing private `_update_entity(..., _target_label=...)` for fixed, internally constructed merge maps. Preserve permissions, provenance scopes and timestamp behavior. Never fall back to an unrestricted write.
3. **Complexity and domains** — Standard, single task. Entity resolution, SDK writes and journal projection.
4. **Integration Surface Map** — Exercise approval through FalkorDB and the journal, compare rebuilt rows and PostgreSQL record patches, and run reversal, access control, generic update and SDK surface checks.
5. **Research** — [Reproduction and caller audit](https://github.com/daniel-ospina/tortoise/issues/12095#issuecomment-8263134702). The alias policy in #2730 and reversible merge in #16644 both require keeping distinct nodes intact.

## Wiring

| Caller or consumer at c10a1892dac6 | Required behavior |
| --- | --- |
| `sdk.py` `_approve_merge` → `_approve_entity_merge` → `entity_resolver.py` `apply_entity_merge` | Keep Object before Subject as in `_identity_row` and `_entity_label` (1431, 1448). Route the entity reject at sdk.py:42880 through the label already probed at 42343. Keep the no-verdict content fallback unchanged. Pass selected candidate and survivor labels (2084, 2107) through canonical repair and receipt writes (2400, 2418, 2464). |
| `entity_resolver.py` `_internal_entity_update` and `_write_merge_provenance` | Restrict partner and dependent writes (2430, 2463) to their own identity. Preserve the original label when shortening a dependent redirect. Keep the existing ID list for receipts and reconciliation. |
| `reverse_entity_merge` and `entity_hold.py` | Apply the same restriction to the shared helpers on reversal (2799, 2818, 2833, 2855), the unmerge guard (382) and rollback (638, 732). Guard writes retain ordinary access checks. |
| `sdk.py` `_update_entity` and `_update_entity_any` | Replace the unrestricted `_update_merge_provenance` relay (98462) with a label-required private writer for known merge maps. Reuse the private filter (83659, 83701, 86569, 87433). Keep generic relay rejection of caller-supplied `_target_label`. Leave content verdicts, unrelated generic updates and public signatures alone. |
| `record_projection.py` and `projection/entities.py` | EntityMutated targets the selected table (8080). EntityMerged replays edge transfers (10666). No schema or journal format change. |

## 6. Discovery check

Search all tracked sources for `update_entity`, `_update_entity`, `_update_entity_any`, `update_knowledge` and merge helpers. Classify runtime calls as targeted, generic or merge-specific. Inspect all mutation calls in merge, reversal and guard helpers. Run `uv run python .worktree-report/check_calls.py` in this checkout. Its Python syntax-tree scan requires the SDK, resolver, hold and sense-making files. Treat generic `update_knowledge` outside the merge paths as unaffected. The five sense-making writes must be targeted. Only the normal SDK relay can call `_update_entity` without a label. Only generic SDK entry points (34811, 35956) may call `_update_entity_any`. Check all merge helpers for required label arguments. Reject unknown writers and demonstrate failure with an injected bare `update_knowledge` and a missing label in `_internal_entity_update`. Exclude docs, tests, retired names and unrelated serializers from runtime counts.

## 7. Implementation steps

Remove the strict expected failure. Add failing journaled collisions on both endpoints, including Subject-only targets and a sibling Subject beside an Object. Route each merge write through its selected label. Exercise a shared-ID reject and the existing content fallback. Put colliding Points on the partner and dependent as well as both endpoints. Verify them after merge and reversal. Add colliding Points with sentinel guard or alias values to both forced-failure rollback tests in tests/test_17488_hold_vetoed_reversible_unmerge.py (1059 and 1366). Adapt the fake in tests/test_11642_vector_move_live.py::test_entity_indexed_review_is_scoped_and_rederived (1669, 1678) to record the targeted reject and assert the Subject label. Move test_unmerge_retries_each_guard_write (2336, 2348) fault injection to the label-scoped guard writer, retaining both failure positions and successful retry. Re-run the negative controls and the original failure. Run focused suites and surface checks before independent staged and head reviews.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1 Wrong endpoint or collateral write → original regression and shared-ID Object/Subject/Point assertions on both endpoints plus the shared-ID reject case and indexed review fake.
- R2 Wrong record or replay → compare EntityMutated labels, PostgreSQL replay targets and rebuilt graph state to live merge and reversal.
- R3 Lost redirect or guard isolation → shared-ID partner and dependent checks across merge and reversal, both rollback sentinel checks, unmerge retry, mixed-visibility tests and the discovery negative controls.
- R4 Changed generic or public contract → Source/Event re-key regression, URL-keyed Source tests, reserved label refusal and sdk_privatise check.

**Threat classes** (not adversarial)

**Out of scope** — historical data repair, resolver scoring, new public controls, unrelated generic mutations and edge model changes.

**Acceptance** — Evidence covers R1–R4 at the reviewed head with no unresolved findings.
