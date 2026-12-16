---
title: "Reach the real shutdown check with the CPU model installed (#16342)"
type: engineering
domain: platform
doc_status: live
created: 2026-12-15
subjects.team: epistemic-team
ownedBy: epistemic-team
aboutSubjects: tortoise-infra, capture reliability
aboutObjects: tortoise, capture tests, temporary profiles
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733684756 -->
<!-- plan-review: cycles=2, status=clean, version=2.3.0 -->
<!-- doc_status: live -->

# Reach the real shutdown check with the CPU model installed

## Scope + Plan — #16342

### Confirmed problem

[Both CI cases](https://github.com/daniel-ospina/tortoise/actions/runs/49520294693/job/152458461736) died in setup with `seed failed rc=-11`, before any server started. [The controls](https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733684756) showed the seed ending with two model threads still running in all six instrumented defaults across Mac and Linux and none of six opted-out seeds. The signal did not recur there. Separately, [both real cases on a Mac with the model cached](https://github.com/daniel-ospina/tortoise/issues/11060#issuecomment-7733275389) hit HTTP 504 on the first reference save before SIGTERM. On Linux with Actions Python 3.12.16 all four initial HTTP successes preceded observed model readiness by more than five seconds. Confidence is high in both setup problems. The native fault site remains unknown.

**FALSIFIER:** Reject a change that leaves setup loading the model, accepts any in-progress or unreadable state, breaks the supported optional install, hides a nonzero seed, delays or bypasses SIGTERM, or lets the short case pass with the drain deliberately removed.

### Alternatives considered

1. Give the fixture creator the test suite's existing opt-out, then require a settled initial load on both real servers before returning from startup. This keeps the registry fixture small and preserves the real server settings and signal test. Use this option.
2. Opt out on all three processes. The first request can still start a cold load. [The delayed reference save](https://github.com/daniel-ospina/tortoise/issues/11060#issuecomment-7732034753) makes this unsafe for the test.
3. Require a working model on every host. The [missing dependency and offline cache controls](https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733684756) both completed the real shutdown scenarios. Preserve those layouts. Record model readiness separately in the cached run.
4. Retry a crashed seed, wait a fixed interval, enlarge the timeouts or drop the first save. Each could turn broken setup or shutdown into a green run without proving that the request was accepted and survived termination.

### Complexity and domains

Standard, code. One existing test file covers process setup, a local health response and shutdown integration. Include this plan. No new test file, runtime setting, dependency, API, CI selection, save policy or production change.

### Integration Surface Map

| Surface | Test layer | Evidence |
| --- | --- | --- |
| Fixture process → disposable database | Real seed with and without warm-up on CPU, with a temporary end-of-script observer | Successful usable fixture with no model initialization started. A forced nonzero exit even after creating it fails before any server starts. |
| First process and fresh process → local health | Real HTTP with cached model, library absent and offline empty cache. Disposable controlled startup responses | Both launches wait for completed loading. A live or unreadable response never authorizes work. Startup failure leaves no child behind. |
| Real receipt → SIGTERM → restart and replay | Both existing cases with the real database and a disposable missing-drain control | The short case sees completion before replay. The long case observes the bounded incomplete result. The reference stays complete. Check original roles, turn text and identities on both sides of replay. |

### Research

[Research and control results](https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733684756) distinguish signal evidence, unfinished work and a request sent too early. Keep the [#14280 requirements](https://github.com/daniel-ospina/tortoise/blob/192962ecae67ac9e426228faa2462f05751ec152/docs/plans/2026-12-14-issue-14280-capture-completion.md#L91) and [negative control](https://github.com/daniel-ospina/tortoise/blob/192962ecae67ac9e426228faa2462f05751ec152/docs/plans/2026-12-14-issue-14280-capture-completion.md#L111) and [#16339 import policy](https://github.com/daniel-ospina/tortoise/issues/16339#issuecomment-7730040132). This test can show successful shutdown with an unavailable optional model. It cannot certify model service in that layout.

### Wiring

References use `192962ecae67`. Recheck at the implementation parent before editing.

| Source | Participation |
| --- | --- |
| `tests/test_capture_shutdown_process.py:17–28,49–73,75–108` | Real database requirement, filtered imports, private environment, synthetic registry setup and return code. Add the opt-out only to the last function's child environment. |
| `tests/conftest.py:87`, `tortoise/sdk.py:17190–17197,17354`, `tortoise/embeddings.py:44–53,1350–1377` | The suite opts out. Opening the registry gets a projection that can start a daemon thread. The private allowlist does not inherit that setting. |
| `tests/test_capture_shutdown_process.py:162–204,258–285,329–337,385–390` | Both tests call the same two-process scenario. Its preparation invokes the seed once. Both initial and fresh launches call the same startup helper. Keep those callers and launch environments. Improve only the helper's readiness check and startup failure cleanup. |
| `tortoise/hosted_api.py:4423–4432,10339–10367,10737` | Server warm-up and the local health response. A health error can leave null fields. Consume only explicit states. |
| `tortoise/embeddings.py:1247,1803–1835,1932–1949,2045` | Availability, active attempt, cooldown, missing dependency, load failure and load timeout are distinct. Do not treat a timed-out attempt as settled. |
| `tests/test_capture_shutdown_process.py:207–219,238–255,284–382` and `tortoise/hosted_api.py:4794,15114` | No change to POST, acceptance, reporting delay, signal, process exit, status or replay. The shutdown wait is removed solely in a disposable control. |
| `config/ci-surfaces.yml:3944,11175,15069,15576` | The existing test file has registrations, a real database requirement and a weight. Keep all entries. |
| `tools/ci_selection.py:5377–5394,5459–5460,5750–5752` | The ordinary narrow selection excludes database-dependent files. The full push selection includes this file. Measure both with the actual diff. Require the isolated database run on the PR head independently of CI selection. |
| `tests/test_capture_shutdown_process.py:29–34,231–243,336–371`, `tortoise/hosted_api.py:31832–31854,31999,32027` and `tortoise/session_confirm.py:157–214` | The response has a count and turn rows with IDs, roles and text. Check the existing restarted responses using the original two turns and the session-specific expected IDs in the disposable observation. |

### Implementation and proof

1. Use one clean isolated cloud checkout after preflights. Record parent revision, file digest, test report, interpreter, CPU packages, cache layout and per-file wall time. Start from a disposable home before loading project code. Use the repository runner, e.g. `uv run --frozen --no-sync python tools/test_lane.py run -- tests/test_capture_shutdown_process.py -q -rs --durations=0`, with a prepared environment, private temporary directories, the runner's own local disposable database, mock extraction and offline local models. Require two real executions, no skips. Measure the parent even if it passes. Keep a disposable control checkout separate. Do not print credentials, session data or full response bodies in evidence.
2. In `_seed_database` only, explicitly set `TORTOISE_EMBEDDER_WARMUP=0` on the seed process. Keep its 120-second limit, existing key read and success requirement. In a source copy, use a temporary observer to record actual model loading from before registry setup through script end, including active thread frames. Run at least three paired seeds in both orders on CPU with normal and modified setup. Compare usable fixture and exit status. Removing just the opt-out must show model initialization again. A forced nonzero child exit after fixture creation must still fail immediately with no launch. A crash is a failure even if a key file exists. Do not commit the observer.
3. In `_start_server`, keep the existing single 90-second monotonic window for each launch. Continue polling the loopback health endpoint with bounded request timeout and polling interval capped to remaining time. Before success recheck that the child is alive and the window still open. Require HTTP 200, a decoded object with an `embedder` object, no status error, explicit `load_in_progress is False` and one coherent outcome below. Unknown, missing, inconsistent, timeout and in-progress responses cannot pass. A refused connection or unreadable response can be observed again only inside that original window. Avoid catching unrelated implementation exceptions. Reap only this child and close its log on any failed startup. Report exit or timeout and a bounded, non-sensitive reason. Never turn a forced stop into a valid shutdown result.
   - A ready model has `state == "ready"`, `available is True` and an explicitly null `failure_kind`.
   - A completed optional failure has `state == "cooldown"`, `available is False` and `failure_kind` equal to `not_installed` or `load_failed`. This is acceptable for testing the shutdown path. Require actual readiness on the cached-model proof run. A failed cached-model load cannot satisfy that proof.
4. Prove the returned behavior through the startup helper in a disposable copy. Delay the first actual model load past first HTTP success within the startup budget and check no return, POST or fresh read while pending. Removing the readiness check must fail that observation. Supply controlled sequences including a failed connection, bad JSON, null fields, incomplete and contradictory objects, a timeout still running and a completed timeout, then a valid result. Check the caller only gets the valid result. Show each supported completion unblocks. Keep a never-ready sequence, a valid answer arriving after the deadline and an early child exit as failing controls. Measure cleanup and verify no orphan. A controlled clock can exercise the bound. Do not introduce extra sleeps as a success condition or add unit tests of helper shape.
5. Run both actual scenarios on the final tree with cached CPU embeddings and in the two offline layouts above. Include one run without the project installed as in #16339. Record which final state both launches reached in each run. Require accepted receipt, zero active workers at the delayed read, truthful in-progress observation, a real SIGTERM and termination within the original bounds. The 1.5-second hold must complete with exit under ten seconds. The 12-second hold must exit under eight seconds with the existing warning free of identifiers. Check the reference, target and identical replay after restart under all original assertions. Never retry a POST. In a disposable copy only remove the call to `_drain_shutdown_work` at shutdown. Require the short case to start successfully, deliver SIGTERM and fail on missing completion before replay. Restore the candidate and repeat both. Keep the signal timing and the seed, client and shutdown limits unchanged.
6. [The selection and transcript controls](https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733902974) confirmed the proposed diff's ordinary exclusion and the feasibility of the saved-turn check. On both scenarios use a disposable observer around the existing fresh reads of reference and target before and after replay. Compare the declared count and actual row count to two, ordered roles and content to `_CONV`, and the ID-to-turn mapping from `turn_points` to `expected_turns` for each session. Confirm the two distinct IDs are stable before and after. Change one character of a role, then content, then ID in separate in-memory copies and require rejection of each. No additional POST, committed observer or change to the reply.
7. Require fresh independent code and test review, recorded mutation and execution proof, exact-head attestation, ordinary checks and a reviewed PR. Keep draft until the required evidence passes. Run both unskipped real cases with the database runner against the exact PR head. Record the actual PR selection and any exclusion. A skipped or unselected case is never evidence. No manual merge, release, restart or live operation. On the eventual merge recheck both and verify each full-suite case from the CI report before clearing the dependency for #16307. Report an unavailable result or any recurrence of signal 11 separately.

### Review Scope Contract

**Class:** code

#### Risk surface

- R1. The setup process still starts model work, hides failure or loses isolation. Demonstrate private homes, intended imports and working fixture, measured paired startup, opt-out deletion and a fatal nonzero exit after fixture creation.
- R2. Either server accepts a pending, malformed or late health result, fails on permitted optional absence or leaks a child. Prove the three layouts, delayed load, readiness deletion, sequence controls, deadline and failed-start cleanup in steps 3–5.
- R3. Setup changes weaken the shutdown test. Both real cases must exercise restart and replay within their current bounds on the exact PR head. An altered transcript must fail the comparison. A missing database execution cannot qualify as a pass. Deleting the actual shutdown wait must fail the short case on the persisted result.

**Threat classes:** (not adversarial).

**Out of scope — must NOT be raised** unless introduced by the change, newly reachable or defeating its purpose.

- Product search and save behavior, deploying or scaling, model policy, dependencies, general CI changes, modifying #16307, extraction, production crash attribution, and unrelated pull request failures.

**Acceptance:** Prove all three risks on the reviewed tree. Limit the diff to this document and the existing shutdown test file. The implementation evidence and CI follow-up remain separate from the planning verdict.

## Independent plan review

**Rounds:** 2 (verifiers: 1, class: code)

1. R3. The ordinary PR selection can exclude both cases. Extraction and replay checks alone can miss changes to the saved turns. [The follow-up](https://github.com/daniel-ospina/tortoise/issues/16342#issuecomment-7733902974) confirmed both gaps. Require the isolated database run on the exact PR head and post-merge CI evidence. Compare the original turn identities, ordered roles and text before and after replay and reject same-length changes.
2. A fresh verifier checked the corrected plan against the decision record, both source paths, the model states, selector and measured controls. NO ISSUES FOUND

This verdict covers the plan. Implementation, review and verification remain separate.
