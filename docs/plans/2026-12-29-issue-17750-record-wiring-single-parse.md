---
title: "Parse each package module once per record wiring check"
type: engineering
domain: platform
doc_status: live
created: 2026-12-29
subjects.team: epistemic-team
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/17750#issuecomment-8181343012 -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# Parse each package module once per record wiring check

> **For Pi:** Use `executing-plans` to implement this plan task-by-task.

**Goal:** Remove the repeated AST analysis in `tools/record_wiring_check.py` so the required `test-record-postgres` invocation completes without changing any timeout, check verdict or capstone leg.

**Complexity:** Standard (tier=Standard)
**Team:** epistemic-team

## Scope + Plan — #17750

1. **Confirmed problem** — At base `7c2d8915ab`, `tools/record_wiring_check.py:305`, `:733`, `:764` and `:1457` each read and `ast.parse` every package module. `check()` at `:1464` invokes all four rules, so one `check()` parses the 414-file `tortoise/` package four times. Measured locally: `check()` 46.50s; the four scans total ≈42s; one read+parse pass over 412 non-record modules is 4.94s. The four test checks in the first `test-record-postgres` invocation (two from `test_9078`, two from `test_14002`) and the capstone subprocess D3 check each pay this. Confidence is high; the falsifier is that parse time is not dominant or that a single scan changes any verdict.
2. **Alternatives considered** — (a) Raise the 12m watchdog or the 300s pytest timeout: rejected — it hides the slow gate and the issue explicitly forbids a blanket timeout bump. (b) Process-global memoization of `check()`: rejected — `check()` deliberately reads fresh per call; tests mutate rule state and the tool must not return stale verdicts across calls. (c) Call `check()` once in each test: rejected — the control and mutant legs and the real-tree and stale-gap legs must stay independently observable, and it does not help the other callers. Chosen: one shared package scan per `check()` invocation, re-created each call, with the public rule functions still independently callable on synthetic/mutated input.
3. **Complexity + domains** — Standard test/CI tooling change in `tools/record_wiring_check.py` and two test files. No workflow timeout, storage, schema, public MCP/SDK surface or production write-path change.
4. **Integration Surface Map** — (i) `check()` verdict/exit code consumed by `main()` and the capstone subprocess → covered by `tests/test_9078_record_written_by_production_path.py`, `tests/test_14002_record_only_journal.py`, `tests/test_9567_record_capstone.py`; (ii) each per-module rule independently on synthetic/mutated trees → existing `test_9078`, `test_13043`, `test_14860`, `test_14002` rule tests; (iii) arming of all position rules inside `check()` → new probe test + existing cutover arming test; (iv) parse failure must still yield exit 2 `CANNOT ANSWER` → new unparseable-module test; (v) per-check parse cost → new parse-count test and measured `check()` duration; (vi) armed job incomplete-run guard and leg gates stay untouched → `.github/scripts/record-postgres-leg-gate.py` unchanged and local armed run.
5. **Research** — [Targeted Research Findings](https://github.com/daniel-ospina/tortoise/issues/17750#issuecomment-8181343012). Key internal evidence: four `ast.parse` sites at `tools/record_wiring_check.py:305,733,764,1457`; external primary docs: Python `ast.parse` has no cache, pytest fixture scoping does not avoid explicit `check()` calls.

### Wiring

| Caller at 7c2d8915ab | Consumer | Contract |
| --- | --- | --- |
| `check()` at tools/record_wiring_check.py:1464 | `find_production_callers`, `production_callers_defer_the_position`, `live_call_sites_pass_the_ordinal`, `live_call_sites_forward_the_journal_skip` | Must receive the same caller list and problem slices, computed from one read/parse per non-record package module in that invocation. |
| Each public rule function | tests calling it directly with `source=`/`module_path=`/synthetic `ast.AST` | Must keep working outside `check()`; no persistent cache across calls. |
| `check()` → `main()` / `test_9567` subprocess | exit code 0 WIRED, 1 NOT WIRED, 2 CANNOT ANSWER | Unchanged; parse errors still surface as `parse_problems` and exit 2. |
| `the_chokepoint_skips_the_append` and record-door rules | `live_call_sites_forward_the_journal_skip`, `check()` | Remain callable/monkeypatchable and still contribute their problems. |
| `.github/workflows/python-ci.yml` 12m watchdog and record-postgres leg gate | CI required leg | Unchanged; completion must come from less work, not a larger timeout. |

### Task 1 — Single shared package scan

**Files:**

- Modify: `tools/record_wiring_check.py`
- Test: `tests/test_9078_record_written_by_production_path.py`, `tests/test_14002_record_only_journal.py`

1. Add a parse-count capture to the existing `wiring` fixture and a test asserting `check()` parses `tortoise/sdk.py` and `tortoise/hosted_api.py` exactly once and every other module at most once except the directly-read record door files (`record_writer.py` ≤3, `live_write.py` ≤2). Run it red at base (4 parses per module). Also count a fresh second `check()` call after the fixture's call (on a tiny temp package, so it is cheap) and assert `sdk.py`/`hosted_api.py` are not cached across calls — a module-global cache would parse them zero times on the second call and fail.
2. Add an end-to-end `check()` test against a temp package (monkeypatch both `PACKAGE` and `REPO_ROOT`) containing one violating module for each scan-derived rule — a `write_records` call with no `position=False`, a `write_live_record` call with no `seq=`, and a `write_live_record` call with no `journal_skipped=` — and assert each rule's message appears in `report["position_problems"]` and exit is 1. Deleting any slice-extend branch must turn this check red. Include the caller list assertion from the same scan.
3. Add a two-call freshness test on a temp package (copies of real `record_writer.py`/`live_write.py` plus a valid minimal door): first `check()` returns WIRED; mutate the door in place to drop `journal_skipped=` and re-run `check()` → exit 1 NOT WIRED with that rule's message; restore the door, mutate the copied `live_write.py` cutover decision (`journal_skipped = _record_owns_position(...)` → `journal_skipped = False`) and re-run → exit 1 with the chokepoint message in `report["position_problems"]`, proving `the_chokepoint_skips_the_append` problems still flow through `live_call_sites_forward_the_journal_skip()`/`check()`. Also assert that after that temp-package `check()` and monkeypatch undo, a direct real-tree `find_production_callers()` reports `tortoise/sdk.py` and not the temp door — deleting the scope reset makes this read the leaked temp scope and fail.
4. Add a test that an unparseable package module still yields exit 2 `CANNOT ANSWER` with the parse problem reported, using a tiny temp package.
5. Add a probe test that every position rule in `check()` is consulted (each probe problem appears in `report["position_problems"]`, exit 1), while keeping the existing cutover arming and mutation tests.
6. Implement a per-`check()` scan scope (`_scan_package` + a context variable reset after each call) that reads/parses each non-record package module once and computes callers, parse problems, position problems, ordinal problems and journal-skip problems. Public functions return their slice (journal-skip also prepends the chokepoint rule); `check()` opens the scope, calls them in order, and never carries state across calls. Update the `check()` docstring to describe the per-invocation scope, not the old false "no cache" claim.
7. Run the targeted affected tests with durations, the full `record_wiring_check.py` invocation, the capstone D3 static leg, and the armed `test-record-postgres` first invocation against disposable Postgres to prove completion, zero skips and unchanged capstone checks. Record before/after `check()` timings in the PR.

### Review Scope Contract

**Class:** gate-enforcement
**Risk surface** — what this change can break, each with the check that would catch it:

- R1/T1 A shared scan drops a rule's per-module findings or the chokepoint prepend, turning a broken tree into a false WIRED → new end-to-end temp-package test asserting each rule's message and caller list flow through `check()`, new chokepoint `live_write.py` mutation through `check()`, new arming probe test, existing rule mutation tests (`test_9078`, `test_14002`, `test_13043`, `test_14860`).
- R2/T2 A cached tree crosses `check()` calls or mutated inputs, or a scope leaks into direct public calls, serving a stale verdict or making the control/mutant legs non-independent → new two-call temp-package mutation test (WIRED then mutated door → NOT WIRED), new fresh-call parse-count assertion, new direct real-tree `find_production_callers()` after temp `check()`, existing double-`check()` stale-gap and control/mutant arming tests.
- R3/T3 A parse/read failure is swallowed by the shared scan so CANNOT ANSWER (exit 2) is lost → new unparseable-module temp-package test and existing `parse_problems` report key.
- R4 The measured speedup is absent or made up by weakening coverage/timeout → before/after `check()` timing and parse-count test, plus full armed first-invocation run with unchanged workflow and leg gate.

**Threat classes** — `T1` dropped rule slice → false WIRED; `T2` stale cross-call tree or mutated-input conflation → false PASS/red; `T3` swallowed parse failure → lost CANNOT ANSWER.
**Out of scope — must NOT be raised**:

- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape
- #14788 per-test 300s timeout; other AST-using tools; timeout changes; test deletions.

**Acceptance:** every `R<n>`/`T<n>` has its named evidence, and no open item remains on the declared surface.
