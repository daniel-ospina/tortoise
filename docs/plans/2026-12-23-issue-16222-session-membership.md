<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16222#issuecomment-8012005960 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
### Scope + Plan — #16222

1. **Confirmed problem** — A second conversation can legitimately refer to a surviving statement. On ede9faf99f, both merge captures lost that association on a journal-only rebuild. The empty control preserved both turns. High confidence on those fixtures. The falsifier is any missing successful membership or any extra failed, deleted or unrelated membership after either restore.
2. **Alternatives** — Adding a field to the original PointAdded cannot express reuse without a new point. Reconstructing from text or ID guesses ownership. Instead record the actual session and point as an EntityLinked event after matching both. Keep the public surface and ontology unchanged. No historical edits.
3. **Complexity** — Complex backend integration. No new dependencies, UI, migration or customer configuration.
4. **Integration Surface Map** — SDK and hosted writes → live graph and typed journal (capture integration). Deferred graph replay → SDK session detail (cold, warm and deletion tests). Scoped record → Postgres relation and table restore (real disposable Postgres). Multiple sessions and retry → exact IDs, multiplicities and content. No new SQL functions.
5. **Research** — [Measured failures and alternatives](https://github.com/daniel-ospina/tortoise/issues/16222#issuecomment-8012005960), with a local copy in the worktree report. The existing EntityLinked mutation and the accepted session deletion boundary govern recovery.

### Wiring

| Surface at ede9faf99f | Change and check |
| --- | --- |
| tortoise/sdk.py:29160,29535,30394,30605 | Route legacy creation, fingerprint, v2 accepted and NOOP membership through the same checked writer. Preserve the document guard. |
| tortoise/hosted_api.py:35559 and tortoise/near_dup_merge.py:492 | Also persist the hosted session identity (raw node creation at tortoise/hosted_api.py:34846, SessionRecorded fold at tortoise/projection/entities.py:5027) before recording resolved hosted points. For merge use the surviving point. Preserve missing-endpoint counts. |
| tortoise/session_link.py:439, tortoise/sdk.py:23500 and tortoise/projection/entities.py:4614 | Record a typed Session→Point CONTAINS triple and replay only that combination. Use a dedicated internal writer with MATCH and counted MERGE. Emit even on existing edges for retry. Check the durable result directly, since the about-edge emitter is best effort. False or exceptions must propagate to existing error reporting, with no successful membership count. Keep journal-less operation unchanged. |
| tortoise/projection/entities.py:4660 and `tortoise/projection/__init__.py:19550` | Fold membership in journal order at all replay entry points (also tortoise/backup.py:786 and tortoise/consistency.py:5923), keeping forward references for existing about links. No stale membership after an accepted delete then reuse. Compare incremental and full replay, avoiding suppression by refused stale deliveries. |
| tortoise/record_projection.py:2268,6347 and tortoise/sdk.py:83203 | Refuse malformed membership labels and endpoints before the defaults at tortoise/record_projection.py:6144. Check existing typed upsert with real scoped rows, restore from tables and journal, compare to session detail. |
| tortoise/hosted_api.py:38835,38853,38935 | Actual delete must retain points still contained in another session and avoid deleting that session's event. Keep removing the deleted session's own source, turns, event and unshared statements. |

### Implementation steps

**Intent** — Retain session evidence for new writes without inferring any association. **Files** — wiring above, capture and replay tests, and CI registration for the Postgres test. **Acceptance** — write failing round trips first, replace the direct writes, verify both replay routes and repeat against adjacent controls. Revert the change in an isolated experiment and require a red regression.

**Rounds:** 2 (verifiers: 2, class: code)

Round one identified the standalone hosted session prerequisite, refusal handling, wrong labels and shared deletion. Both fresh reviewers found no issues with the revised plan in round two.

### Review Scope Contract

**Class:** code

- R1 Missing or duplicated membership → compare actual statement IDs, text, turns and multiplicities across creation, reuse, merge, retry and cold and in-place recovery.
- R2 Phantom membership → empty, absent endpoint, partial capture, unrelated document, wrong and missing labels with existing endpoints on both stores, and deletion/recreation controls. No membership from a point property.
- R3 Divergence across stores → compare scoped Postgres relation rows, restored graph and journal graph on one fixture, including tenant isolation.
- R4 Missed producer → require hosted commit without prior Session or narrative (journal and tables), legacy extraction, fingerprint and v2 writes.
- R5 Replay chronology → check hard-deleted point and session, same ID recreated, later deliberate link, stale retry. Delete B via the hosted endpoint after cold restoration of A and B sharing a point. Verify A's point and provenance event survive both recovery paths and B vanishes. Also verify last-owner deletion.
- R6 Refused membership → inject a false durable result and a raised failure. Require a visible failure and an idempotent retry even when the live link exists.

Threat classes (not adversarial). Out of scope are pre-existing unrelated defects, style, alternative architectures, historical backfills, model behavior and fixture shape. Acceptance requires evidence for every risk.
