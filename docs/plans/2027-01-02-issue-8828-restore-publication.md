<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/8828#issuecomment-8244736019 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
# Publish verified restores without graph copies

Team — epistemic-team · Governing agreement — [restore recovery decision](https://github.com/daniel-ospina/tortoise/issues/8828), Option B, 2027-01-02.

## Problem and evidence

[Measurements](https://github.com/daniel-ospina/tortoise/issues/8828#issuecomment-8244736019) show FalkorDB 6.0.2 blocks bystanders during GRAPH.COPY. The 4.20.6 control served pings, so the CI timeout remains unattributed. At base 5b797811b4f9, tortoise/hosted_backup.py:4445–4503 conditionally copies live, deletes it and copies staging. A timeout cannot establish whether the server committed. [Disconnect experiments](https://github.com/daniel-ospina/tortoise/issues/8828#issuecomment-8244757586) also rule out blind overwrite. A larger timeout leaves the stall. A second build preserves staging at extra cost. The approved alternative uses the verified version directly and retains the previous version.

## Wiring

- Watch live before staging on a dedicated no-retry connection. Verify the authenticated payload, guard an empty backup, audit staging and check the watched keys before committing. Avoid reads that create a missing live graph.
- Use [Redis optimistic transactions](https://redis.io/docs/latest/develop/using-commands/transactions/) and [RENAMENX](https://redis.io/docs/latest/commands/renamenx/) to move existing live to a fresh rollback name and staging to live. Refuse unsupported permissions or collisions. Redis does not roll back execution errors. Check every result. Retain the previous version for explicit operator release. No destructive retry or success inferred from equal counts.
- Update the shared restore and import paths in tortoise/hosted_backup.py and tortoise/hosted_api.py, drill diagnostics, permissions and recovery runbooks. Preserve tenant checks and index rebuilds.

### Review Scope Contract

**Class:** code

- R1 Lost concurrent updates or overwrites → inject a same-count writer during staging, a competing create and an occupied rollback key. Live and competing data must survive.
- R2 False success on disconnect → interrupt before and after EXEC. Require safe refusal or proven publication, preserved recovery keys, no duplicate execution and no false metadata stamp.
- R3 Persistence → save and restart isolated servers, read actual old/new content under the correct names and verify the staging name was consumed. Rehearse rollback.
- R4 Data and availability → exercise empty, missing, existing, malformed, SKOS, boolean, sequence, legacy and drill restores. Verify the copy command count stays flat. Exercise a denied operation.
- R5 Disclosure → check route errors hide foreign errors and distinguish uncertain outcomes from verified failures.

**Threat classes** (not adversarial). Out of scope are changes to deployment topology, ontology, raw graph-key restore and the CI runner. Acceptance requires passing recovery tests and independent review before rollout.

### Integration Surface Map and verification steps

1. From all tracked Python modules under tortoise, enumerate AST loads of the shared swap, `restore_backup`, `_drill_execute` and `_scheduled_drill` including callbacks. Compare caller/callee pairs for exact equality against the following buckets. Fail on missing files, empty or unexpected members. Inject an unknown callback in memory as a negative control. Trash and raw key restores and the SQL record drill use separate functions and storage contracts.
2. `restore_backup` → shared swap, `import_org` → shared swap. Run embedded round trips and writer, competing-create, rollback-collision and disconnect tests. Verify old vector-indexed data survives and the live graph matches the payload. Keep the bounded no-retry pool and timeout setting. Retire copy settlement polling, fork fallback, settle setting and copy-only drill diagnostics.
3. `backups_restore` → `restore_backup`, `_drill_execute` → `restore_backup`, `backups_drill` and `_scheduled_drill` → `_drill_execute`, `backups_drill_scheduled` → `_scheduled_drill`. Run HTTP restore, import, manual and scheduled drill tests including transport failure and redaction. Verify success stamps only after acknowledgment.

## Operational recovery

### Review Scope Contract

**Class:** ops-infra

- R6 Recovery runbooks → list required permissions, distinguish before/after/interrupted publication by key presence and actual contents, rehearse restart and reversible rollback on disposable servers only. Verify access denial cannot publish and removal requires explicit release.
