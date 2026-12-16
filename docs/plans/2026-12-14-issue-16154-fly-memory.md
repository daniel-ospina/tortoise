---
title: "Hosted API memory and release checks (#16154)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-14
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, hosted availability
aboutObjects: tortoise, fly.toml, hosted API
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7712185602 -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Give the hosted API 8 GB on the current four shared CPUs

## Scope + Plan — #16154

### Confirmed problem

[Six memory kills](https://github.com/daniel-ospina/tortoise/issues/13722#issuecomment-7710989599) interrupted the only API machine. At the sixth exit Fly reported OOM and exit 137, with 51 MiB available at the lowest nearby sample. The same build restarted. A graceful shutdown cannot handle this exit. Confidence is high that 4 GB has been exhausted. How fast the workload will fill 8 GB and why memory grew are open. This is containment for availability, with no claim about query latency or the cause of an individual customer's errors.

If a fresh machine event check contradicts the memory exits, the same CPU preset cannot accept 8192 MB within the allowance, or the candidate changes any second runtime field, stop before publication and reopen the remedy. Further kills or memory exhaustion after a verified release would disprove sufficiency and require a growth investigation.

### Alternatives considered

- [Owner decision](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7711934874). Keep four shared CPUs, current region, writer, volume and deployment process. Raise only declared memory from 4096 to 8192 MB. See the [private comparison](https://github.com/daniel-ospina/premise-labs/issues/646) for the cost calculation.
- 6144 MB halves the extra headroom and would still need a release. Both sizes are unproven under load.
- A dedicated 8 GB machine also changes CPU allocation. [CPU sequencing](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7711193351) stays separate. Database scaling leaves application allocations unchanged. A [provider migration](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7703978517) requires a recovery rehearsal and would confound this comparison. A manual resize risks drift on the next deploy (fly.toml, #13665 history).

### Complexity and domains

The parent is complex. This is one standard change to runtime configuration with one behavioral guard and one descriptive correction. Use the standard workflow and one fresh plan verifier per round. No SDK, MCP, model, storage, deployment logic, secrets or public contract change. The approval covers a reviewed **draft only**. A normal release would restart the only API machine.

### Integration Surface Map

| Surface | Evidence before handoff |
| --- | --- |
| Hosted Fly VM and storage | Independent before/after TOML comparison and existing allocation contract in an isolated checkout. Local strict Fly validation by controller on both revisions with an explicit file. |
| Build action | Parsed action equality after excluding its description. No runner behavior changes. |
| Release | Inspect both queue predicates and the actual draft. Check CI and review on that head. Leave any release and post-release proof pending. |

### Research

[Targeted findings and raw notes](https://github.com/daniel-ospina/tortoise/issues/16154#issuecomment-7712185602) at `d54dd66ee4dc`. [Fly rates](https://fly.io/pricing/), [shared sizes](https://fly.io/learn/heroku-alternatives/) and [deployment precedence](https://fly.io/docs/apps/scale-machine/) support versioning the change. Disposable local files passed strict and normal validation for 4096, 6144 and 8192 MB. Validation is not a live provisioning test. [Fly CPU limits](https://fly.io/docs/machines/cpu-performance/) remain.

### Wiring

| Consumer | Role and check |
| --- | --- |
| `fly.toml` 274–277, 321–323 | One VM declaration, four shared CPUs and one data mount. Update only memory. Describe the reason for the memory step and keep calculations private. Preserve the dated CPU and memory decisions. |
| `tests/test_fly_secret_drift.py` 4778–4805 | The real TOML reader and existing allocation test protect the resource and billing contract. Revise only its memory expectation and diagnostic. |
| `.github/actions/install-cpu-torch/action.yml` 14–18 | The description cites 4096 as current. Preserve the CPU explanation and remove the allocation number. No change to inputs, outputs or steps. |
| `.github/workflows/deploy-hosted.yml` 59–62, 92, 1451 | A main push changing fly.toml can run the Fly deploy. No workflow edit, merge, manual provisioning, deploy or release action in this task. |
| `.mergify.yml` 173–175, 359–365 and agent-infra `scripts/pr-doctor.py` 6019 at `2ff954c22714` | Both queue paths exclude drafts and the repair scan filters drafts. Verify the hold independently at creation. |

### Implementation steps

1. Use a single new remote checkout under orchestrator MCP. Recheck the base, allocation, other open work and the decision. Keep the separately owned search changes out. Run the allocation test as a baseline using a disposable home. Change its memory expectation first and show the 4096 vs 8192 failure on the original configuration.
2. Change only the VM field and related prose as specified. Prove R1 to R3 below on the reviewed head with the official test runner. Keep the plan under its own filename. No CLI login, provisioning, live probing or credential copying in the cell. Return the reviewed branch and review evidence for controller validation before opening a PR.
3. The controller checks the exact head against the base, strictly validates local files and verifies that the queue and deployment predicates still hold. Create a draft with an explicit release hold and `Refs #16154`, no closing keyword for the parent. Record independent evidence against that head, inspect CI, and verify draft, no auto-merge and no queue. Any failure or unverified prerequisite blocks promotion.
4. Maintain the hold. The storage owner must clear #16253 and #16191. The release owner must reconcile #16196, verify backup currency and a usable restore path including #8040, resolve or account for interrupted saves, and prove accepted work has safely drained including pending tails, without relying on a single zero capture count. Only the normal release owner may advance after those checks. Revalidate the exact revision, costs and safety at that point. A manual restart, rollback or replay requires its own decision.
5. After a normal release verify actual allocation, build, health, mount, recovery and saves. Compare like traffic over sustained ingestion and more than the previous inter-kill interval. Record sample sizes, memory minima and trend, OOM exits, CPU throttling, wait breaches, write throughput, failures and recovery. Compare search and issue lookup p50/p95, errors, order, recall and freshness on the approved synthetic corpus. Track bill impact separately. Report an inconclusive result if samples are missing. Escalate further exhaustion, lost writes or a regression to the release owner rather than reverting through another restart.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. Wrong capacity or changed CPU, storage or runtime settings. Parse complete before and after TOML independently. Require that changing just the original sole VM memory from 4096 to 8192 makes the documents equal. Deliberately alter a second field, such as CPU count, in a disposable copy to show the comparison rejects it.
- R2. Silent resource revert. Run the existing VM contract test red on 4096 with the corrected expectation, green on 8192, and verify the whole test file, collecting wall time. Exercise a temporary revert and restore exactly. No new tests of comments or source text.
- R3. Build or validation regression. Compare parsed action content other than description, reject an altered step in a disposable copy. Run local `fly config validate --strict --config <file>` on both controller copies. A malformed local TOML control must fail. Supply no cloud credentials to the worker.
- R4. Accidental release. Verify a draft is excluded by both Mergify predicates and by the pinned repair scan. A synthetic ready record must lose draft protection. Verify actual creation with draft true, auto-merge off and no queue. An unknown state is a hold. Keep this PR separate from any normally mergeable PR.

**Threat classes:** (not adversarial).

**Out of scope:** optimizing encoding, changing CPU or timeout, moving provider, patching storage or secret drift, changing the historical engineering decisions, enabling release, moving real customer data, adding tests of prose, and incidental refactors.

**Acceptance:** Independent plan, code and test review, evidence for R1–R4 on the relevant revision, CI state recorded and one held draft. No production or billing claim from the draft.

## Independent plan review

**Rounds:** 1 (verifiers: 1 per round, class: code)

Round 1 — `NO ISSUES FOUND`. The verifier checked the six-exit report, owner scope, base configuration, existing allocation guard, build action, release triggers, both draft exclusions, pinned repair scan, size limits, pricing and mutation controls. Independent code and test review and actual draft verification remain required. The open storage draft #16173 at `a7d0e6549983` touches separate search settings lower in fly.toml. Leave those untouched.
