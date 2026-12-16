---
title: "Run the capture shutdown tests from the intended checkout (#16339)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, capture reliability
aboutObjects: tortoise, capture tests, temporary profiles
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7729907071 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Run the capture shutdown tests from the intended checkout

## Scope + Plan — #16339

### Confirmed problem

The [two CI failures](https://github.com/daniel-ospina/tortoise/actions/runs/49488461025/job/152357380573) occurred before the first server started. The seed script could not import Tortoise. This happened on [three isolated revisions](https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7729907071) with dependencies installed and the project omitted. With the project installed both tests passed on parent and PR. Supplying just the checkout repaired the dependency-only run on main. In a separate probe without child site initialization, that still lost FastAPI. Confidence is high in the faulty assumption that the child can always resolve the same modules as its parent. The failed runner's exact environment is unknown.

**FALSIFIER:** Reject if a child imports another checkout, loses a parent-only dependency, inherits the parent's profile, fails on a collected directory with a conflicting module, skips either case or reports success after a deliberately broken short shutdown.

### Alternatives considered

- Adding only the checkout fails if changing home also removes a dependency. Installing again in each child or changing the runner does not verify which checkout is exercised.
- Passing the environment or raw parent import paths can expose unrelated settings or bring in a directory that hides a standard library module. A temporary conflicting `types.py` broke both fresh interpreters in the probe.
- **Reuse the disclosure tests' existing filter.** Share the filter in a test utility and put the intended checkout first among the exported roots for shutdown. This keeps both consumers on the same tested rule without importing a collected test module into another one. The tradeoff is moving an existing helper across test files. Preserve disclosure behavior, including any explicit override.

### Complexity and domains

Standard, code. Child test startup and one exact test source mapping. The relevant domains are test isolation, import resolution and capture completion. No product change, customer settings, dependency, CI scheduling, release or public API change.

### Integration Surface Map

| Surface | Risk | Proof |
| --- | --- | --- |
| Absolute seed script and both launcher invocations | Wrong checkout, missing libraries or wrong profile | Run the existing live tests in both layouts. Observe the actual home and module origins of all three children per case. Include a competing checkout and a parent-only dependency in disposable controls. |
| Disclosure child and shared filter | Fresh interpreter fails, wrong standard library or changed disclosure | Keep the existing disclosure and name collision tests. Confirm that a future change to the shared helper still selects disclosure. Exercise the filter with a collected conflicting directory and a valid parent dependency. |
| Real SIGTERM, fresh status and retry | Early exit or weakened checks can pass without a save | Preserve both existing end-to-end cases. Remove the capture wait in a disposable copy and require a failure after the short case actually reaches shutdown. |

### Research

[The research and measurements](https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7729907071) support sharing the existing filter. The [original shutdown plan](2026-12-14-issue-14280-capture-completion.md) requires a fresh read before replay, correct short and cutoff outcomes, and a bounded real exit. [Selector measurements](https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7730040132) showed that extracting this helper without a source mapping would lose disclosure coverage on future PRs. Both consumers already belong to the API group. An API mapping selects disclosure on an ordinary PR and preserves the full run for database coverage. Adding an onboarding mapping as well would duplicate that selection. The two different policies described in the standard library name guard are intentional. Preserve them.

### Wiring

References use main `92ec37fcdafd`. Verify them again on the implementation parent.

| Source | Participation |
| --- | --- |
| `tests/test_capture_shutdown_process.py:19–27,42–65,68–110,155–177` | The real DB requirement stays. Both scripts have temporary absolute names. The seed and server call the same base environment builder and already check their expected home. Set the import path there, before either launch. |
| `tests/test_capture_shutdown_process.py:251–259,270–276,286–324,329–383` | Both tests call the same scenario. It seeds, launches, signals, restarts in a fresh profile and checks persisted outcomes and replay. Leave limits, cleanup and assertions unchanged. |
| `tests/test_capture_disclosure_template.py:47–156,503–630` | Its child environment calls the filtered root provider. The CLI render, redirected home, dependency, shadow and standard library controls must still use that behavior. Keep `sysconfig` where used. |
| New `tests/_child_imports.py` | Extract only the current standard library names, roots, shadow test and exportable roots from the disclosure test with their rationale. Both test modules import the helper from here. No dependency on either collected test file. |
| `tests/test_stdlib_shadow_guard.py:154–174,187–228` | Separate exact collision policy. Only correct the moved helper's reference in the explanatory comment. No executable change. |
| `tortoise/hosted_api.py:4794,15114–15184` | Shutdown awaits pending work. Only a disposable negative control may alter that wait. Never include it in the PR. |
| `tools/ci_selection.py:1342–1355,5154–5174,5439–5448,5514–5519,5601–5603` | An unmapped helper falls back to core, and has no test file registration. Add only the exact new helper to the API source tuple. Preserve the ordinary database exclusion and all existing rules. |
| `config/ci-surfaces.yml:3530,3944,11175,12621,15070` and `tests/test_ci_selection.py:1998,2081,15331–15334` | Existing API entries cover both tests. The shutdown file requires a database. Preserve registration and use the existing source pattern and file checks. No edits to the manifest or those tests. |

### Implementation and proof

1. Use one isolated cloud checkout after collision and pipeline preflights. Work from current main. Guard the parent with a disposable home before project or test startup. Do not read a real profile or connect to a hosted service. Use the repository report and test runner with a disposable local database, fake session model, offline caches and frozen dependencies. Establish the installed baseline on the three existing files. Then in a separate fresh environment run `uv sync --frozen --no-install-project` and `uv run --frozen --no-sync python tools/test_lane.py run -- tests/test_capture_shutdown_process.py` without ambient `PYTHONPATH`. Confirm both original failures at the seed. Check that the child cannot obtain the project from a leftover installation. No missing database or collection skip counts as a run.
2. Move the filter as described and use it unchanged for disclosure. On the shutdown path export the absolute checkout first, then the filtered absolute parent directories in resolution order. Deduplicate, dropping empty entries, relative directories and unrepresentable entries containing the path separator. Keep the existing explicit environment and private homes. Never transfer raw environment settings. Verify that the real seed and launcher import the expected checkout. Preserve setup errors. Add no new test of source layout, helper lists or call counts.
3. Repeat the two actual SIGTERM tests both with an installed project and with locked dependencies alone, no ambient path. In disposable observed copies verify all six child launches per layout. Assert the expected isolated home and exact checkout source for the hosted module in each child, no unrelated parent variable, no change to the outer disposable profile marker and no access to operator settings. Pass an innocuous sentinel only in the disposable parent. Exercise an extra competing temporary package earlier than other parent roots after the parent has imported the correct package. It must not win in a child. Remove checkout priority in a disposable copy and require that control to fail on the wrong checkout.
4. With the actual child environment, run a temporary absolute script with site initialization disabled (`-S`) as a controlled parent-only dependency case. Confirm the expected home, the current hosted module, FastAPI and a working standard library. Inject a temporary directory containing a conflicting `types.py` into the parent import roots after parent startup. Check the conflicting root separately from the parent-only case. In separate disposable copies drop the parent dependencies and then omit filtering. Require the first to fail on a missing dependency and the second to fail on the conflicting module. Break the seed import independently and require a visible failure before startup. Keep all such changes out of tracked files.
5. Run the whole shutdown, disclosure and standard library test files together on the final installed tree and report per-file times, skips and totals. On the short case require the save complete before replay and still complete after. For the long case keep the eight-second exit bound, warning without identifiers, unknown outcome before and after replay and successful reference. In a disposable copy remove the shutdown wait at the application call site. Require the short case to get through seed and server startup and fail on the missing saved outcome. Restore the unmodified candidate and confirm both pass. Report any inconclusive result without weakening the limits.
6. Add only the exact source path for the new helper to the API group. Check the current diff of [#16337](https://github.com/daniel-ospina/tortoise/pull/16337) before editing and stop if its scope has reached this mapping. In a fresh process use the real selector for the whole diff, helper-only PR and helper-only push. Require disclosure in the helper-only PR, continued exclusion of the URI-dependent shutdown test on that ordinary PR, and full coverage with both files in the fast pool on push. The combined diff must still cover both. Removing just this entry must drop disclosure on a helper-only PR. Use the two existing source pattern tests and compare any failures to the base. No new test of a mapping or its shape.
7. Record the actual diff, unchanged runtime, negative controls, current selector results, normal lint, type, surface and CI outcomes. Get fresh independent code and test review on the exact head with the ordinary signed evidence. Keep a draft until the required reviews and proof pass. Use normal review only, no manual merge or production operation. Verify both layouts again on the eventual merge.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. A child cannot see the intended checkout or dependency, or inherits the wrong settings. Prove both layouts with real children, competing package, actual module origin, temporary home and parent-only import checks. The broken priority, missing dependency and seed controls must fail.
- R2. Sharing the filter breaks disclosure or allows a conflicting standard library name. Run the existing CLI render and name collision cases, show correct child imports with the injected conflicting directory and failure with filtering removed. A helper-only PR must select disclosure and lose it on deleting the exact source mapping. Preserve full push coverage and the ordinary database exclusion.
- R3. The shutdown test silently loses the behavior it exists to test. Both real scenarios must reach shutdown and the fresh reads. The missing drain must fail the short case on persisted state.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless introduced by the change, newly reachable or defeating its purpose.

- New production shutdown behavior, forced crash recovery, deployment and capacity, dependency installation policy, other test migrations, unrelated CI failures, customer activity, extraction and connector behavior.

**Acceptance:** All three risks proven on the reviewed head, zero skipped scenarios, one shared test helper, the two consumers, the explanatory reference, the single API selector entry and this plan only. Keep #14280 open for its separate production risks.

## Independent plan review

**Rounds:** 2 (verifiers: 1, class: code)

1. R2. An edit to the shared helper alone would miss the existing disclosure tests. [Selector comparisons](https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7730040132) reproduced this. Added the one API mapping, the changed-file selection checks, the mapping deletion control and the requirement to keep the database exclusion.
2. The fresh verifier reviewed all three risks, the evidence, import and selector paths, the planned negative controls and the independent selector work. NO ISSUES FOUND.

This verdict covers the plan. Require implementation evidence and independent reviews on the exact PR head.
