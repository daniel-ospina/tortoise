---
title: "CI Timing Measurement Artifact"
type: engineering
domain: capability
doc_status: live
created: 2026-08-18
subjects.team: epistemic-team
---

# CI Timing Measurement Artifact

> Measurement-only artifact (#1477). Refreshed weekly by the `ci-timing.yml`
> workflow, sampling one completed push-to-main Python CI run — the run is named in the `Sampled run` list below, not assumed to be the newest. Never a gate.

## Sampled run

- run_id: `(none — no eligible run found)`
- head_sha: `-`
- created_at: `-`
- conclusion: `-`
- sample_time: `2026-12-27T20:37:31Z`
- selection: `event=push&branch=main`, `exclude_pull_requests=true`, cancelled skipped; this sample IS run `-` (created `-`), and it is not re-labelled as a newer run
- schema_version: `1`

## Step timings (Jobs API — real run)

Second-granularity timestamps: sub-10s steps read 0s — do not alarm on those.

| Job | Step | Duration (s) |
|---|---|---|
| *no job data* | | |

## Per-file durations (aggregated from --durations=15, slowest tests only)

> Derived, not measured: top-15 slowest tests per job grouped by file. Files whose
> tests are all below the top-15 cutoff are invisible; red runs are truncated by
> `--maxfail=20`. Use for relative regression detection, not absolute budgets.

| File | Tests measured | Total (s) | Max (s) |
|---|---|---|---|
| *no per-file data (logs unavailable)* | | | |

## Outcome (suite totals across jobs)

- passed: **0** · failed: **0** · error: **0** · skipped: **0** · xfailed: 0 · xpassed: 0
- watchdog-killed mid-suite: no

## Flake signal

> Proxy: failed-test lists from consecutive weekly samples. A test that failed in one
> sample and is absent from the next sample's failed list is a *candidate flake*.
> Per-test rerun-based flake rate becomes exact once the retry protocol lands (#1477).

| Test | Failed (run) | Passed again (run) |
|---|---|---|
| `tests/test_13094_graphevent_home.py::test_the_export_scan_cites_open_on_the_statements_they_name` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_9399_search_path_claim_scope.py::test_the_quoted_command_is_true_over_the_files_it_names` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_ci_runs_the_ordering_half_on_full_history` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[`continue-on-error: true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[`if: false`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `; exit 0` tail]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `shell:` override]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a `working-directory:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a decoy `PIP_CONSTRAINT` value]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `LD_PRELOAD` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `container:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `continue-on-error: true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `defaults.run.shell`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `defaults.run.working-directory`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a job-level `if:`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a silenced gate step hidden behind a decoy]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a step-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a trailing `\|\| true`]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level PATH shim]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level `BASH_ENV` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| ``tests/test_capstone_preregistration_9075.py::test_the_ci_pin_rejects_every_silencing_idiom[a workflow-level `PYTHONPATH` hook]`` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_check_repair.py::test_the_floor_citations_RESOLVE_to_what_they_claim_at_this_head` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_runner_x64_install.py::test_the_correlated_probe_figure_is_the_same_naive_count_at_this_head` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_ci_runner_x64_install.py::test_the_runbook_inventory_matches_the_tree_and_says_the_read_refuses` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_fork_pr_pool_guard.py::test_every_pull_request_reachable_checkout_job_carries_the_skip_guard` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_fork_pr_pool_guard.py::test_no_runs_on_value_changed` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_mcp_surface_eval.py::test_the_tool_answers_what_its_contract_states[tortoise_review_link_candidates]` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_required_set_sync.py::test_the_real_gate_observes_exactly_the_legs_its_table_names` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_retention_promise.py::test_no_unlinked_retention_claims` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |
| `tests/test_substrate_map.py::test_the_move_lists_second_copy_cites_the_lines_that_carry_document` | `47714672133` | 2026-12-14T04:43:38Z (`49196071237`) |

## History (bounded to last 52 samples)

| Sample | Run | Conclusion | Passed | Failed | Error | Skipped | Steps max job (s) |
|---|---|---|---|---|---|---|---|
| 2026-12-27T20:37:31Z | - | - | 0 | 0 | 0 | 0 | 0 |
| 2026-12-14T04:43:38Z | 49196071237 | failure | 66544 | 59 | 0 | 360 | 1799 |
| 2026-12-07T04:38:01Z | 47714672133 | failure | 63842 | 32 | 0 | 372 | 1489 |
| 2026-11-30T04:38:33Z | 46297096840 | failure | 58125 | 0 | 0 | 359 | 2821 |
| 2026-11-23T05:52:50Z | 45071394329 | failure | 45904 | 27 | 10 | 324 | 1755 |
| 2026-11-16T04:44:19Z | 43792641690 | failure | 51282 | 23 | 0 | 257 | 1145 |
| 2026-11-09T04:46:24Z | 42546828652 | success | 49358 | 0 | 0 | 239 | 1694 |
| 2026-11-02T05:15:03Z | 41375596528 | success | 41514 | 0 | 0 | 185 | 893 |
| 2026-10-26T04:45:51Z | 40259128208 | failure | 36093 | 7 | 0 | 149 | 3377 |
| 2026-10-21T09:30:00Z | 39467226356 | failure | 35291 | 5 | 0 | 146 | 1346 |
| 2026-10-20T18:40:00Z | 39191149586 | failure | 30697 | 6 | 1 | 129 | 1300 |
| 2026-10-17T15:56:38Z | 39040632415 | success | 31284 | 0 | 0 | 139 | 1414 |
| 2026-10-13T03:18:43Z | 38337541559 | success | 28478 | 0 | 0 | 137 | 1232 |
| 2026-10-12T04:54:57Z | 38203397437 | success | 27677 | 0 | 0 | 137 | 1052 |
