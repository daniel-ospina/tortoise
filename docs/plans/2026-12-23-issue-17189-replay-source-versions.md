---
title: Preserve source versions during replay
type: engineering
domain: product
doc_status: live
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: Journal replay, Point source versions
created: 2026-12-23
---
<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17189#issuecomment-8005988365 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->
# Preserve source versions during replay

**Team:** epistemic-team
**Goal:** Rebuild a statement's recorded sources and versions in journal order.
**Architecture:** Keep the two-pass graph reconstruction. Use the same per-file chronology and conditional field reporting that replay uses for other point properties.

## Implementation plan

### Scope + Plan — #17189

1. **Confirmed problem.** Two synthetic journals lost five of six recorded version pairs. The call at `tortoise/projection/__init__.py:18365` restores creation snapshots first. The promotion at `:18870` then overwrites them. High confidence from tracing actual writes and restoring all six pairs on both replays by withholding only the stale property. Reject the approach if it changes later promotions or source links or still loses version pairs.
2. **Alternatives.** Replaying every property in one chronological pass would change unrelated ordering. Ignoring every promotion would lose the only source writer in some journals. Guard each conditional property independently, keyed by Point identity and journal file. The existing chronology rule is at `tortoise/projection/__init__.py:17932-17936`.
3. **Complexity.** Standard backend task. No API, ontology, storage format or model changes.
4. **Integration Surface Map** below.
5. **Research.** [Replay evidence](https://github.com/daniel-ospina/tortoise/issues/17189#issuecomment-8005988365) supports the ordering boundary. No new dependencies. Standard workflow replaces the extra library research step.

### Integration Surface Map

| Surface | Flow | Layer | Failure |
| --- | --- | --- | --- |
| Journal snapshots | Inbound | Integration | A promotion overwrites a later conditional write or crosses files |
| Point properties and extractedFrom links | Database read and write | Integration | Lost pairs, stale ref lists, changed edge versions |
| Journal recreation | State | Integration | Resurrected versions, non-idempotent rebuild |

Conditional guards require both orders, absent and invalid values. No new queries, external clients or concurrent writers.

### Verification Plan

Run isolated SDK and projection integration tests on disposable graphs, including repeated rebuild. Compare exact pair lists and link anchors. Confirm the failure on the unchanged implementation and repeat both six-source journals. No UI, SQL function, migration or public API change.

### Wiring

| Caller | Behavior |
| --- | --- |
| `tortoise/projection/entities.py:3688,4073-4076,4199-4209,4353` | Report actual writes of extractedFrom, extractedFromAll and sourceVersionTransit via the existing returned key set. Allow replay to skip individual fields without changing input to the version validator. |
| `tortoise/projection/__init__.py:18365-18386` | Record the last actual write per property and same-file key in pass 1a. At the existing hard recreation boundary (18318–18320), clear extractedFrom alongside extractedFromAll and sourceVersionTransit. |
| `tortoise/projection/__init__.py:18870,18904` | In pass 1b omit only writes superseded by a later same-file write of that field or a subsequent hard deletion of that incarnation, for promotion snapshots of Points and operators. |
| `tortoise/projection/entities.py:5329` | Default live writer behavior unchanged. Leave edge construction and journal payloads unchanged. |

### Task 1 — Preserve provenance through promotion

**Intent:** Restore chronological precedence without changing how a source version is chosen.
**Acceptance:** Tests cover all risks below, including both recorded six-source cases.
**Files:** Modify `tortoise/projection/__init__.py`, `tortoise/projection/entities.py`, and `tests/test_source_version_extractedfrom_5038.py`.

1. Write failing regression tests in the existing provenance module. Run `python tools/test_lane.py run -- tests/test_source_version_extractedfrom_5038.py -q`.
2. Report actual property writes in the shared writer, then apply the same-file boundary at promotion. Preserve source reference validation against the intact original payload.
3. Run the same tests, promotion and replay controls, then rebuild both #14691 journals in fresh graphs and compare with live values.

**Rounds:** 3 (verifiers: 3, class: code)

The first review identified the missing reset of the primary reference. The second identified a promotion that creates the surviving statement before the next Add. The third found no issues with the revised checks.

### Review Scope Contract

**Class:** code

- R1 Earlier promotion clobbers later evidence → assert exact scalar, full ref list, version pairs and source edge anchors after repeated rebuild.
- R2 Later promotions or partial writes lose evidence → test reverse order, omitted and malformed carrier, later independent fields and separate files.
- R3 Old provenance leaks after hard recreation → test sourced creation, promotion, deletion and unsourced same-ID recreation. Assert absence of all three node properties on both rebuilds. Test both promotion types on each side of the delete. A promotion after deletion can itself create the surviving incarnation before the next Add. Keep its values when the Add omits them, using the actual hard-delete sequence (see kind_boundaries) instead of comparing promotion to Add. Separate pass-2 edge resurrection is outside this node change. Retain unrelated promotion properties and existing operator promotion behavior.
- R4 Synthetic result fails to transfer → repeat both #14691 journals and compare all six recorded versions per statement.

**Threat classes:** (not adversarial)

**Out of scope — must NOT be raised:** unrelated pre-existing defects, prose preference, other architectures, incidental fixture choices, and Postgres conversion. Any issue caused by this change or defeating its goal remains in scope.

**Acceptance:** Every risk has evidence and no open issue remains on this surface.
