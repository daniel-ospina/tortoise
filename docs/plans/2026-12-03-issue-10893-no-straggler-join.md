---
title: "#10893 — a retrieval leg the read abandoned is not joined: implementation plan"
type: engineering
domain: platform
doc_status: draft
created: 2026-12-03
subjects.team: epistemic-team
aboutSubjects: search latency, degradation_chain, ThreadPoolExecutor join, dense-leg budget, P0 search
aboutObjects: "#10893, #6851, #11691, #10296, tortoise/search_engine.py, tests/bench/test_degradation_chain.py"
ownedBy: epistemic-team
---

<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/10893 (the `<!-- research: v1 -->` block; the governing decision is https://github.com/daniel-ospina/tortoise/issues/10893#issuecomment-7394461281) -->
<!-- plan-review: cycles=3, status=clean, version=2.3.0 -->

# #10893 — the read must not wait out a leg it already declined

**Issue:** `daniel-ospina/tortoise#10893` (P0-blocker, `complexity: standard`, domain `code`)
**Governing decision:** the owner ruling of 2026-12-03 (`#issuecomment-7394461281`):
*"keyword only is not viable. we need good and fast search."* — the gated `degraded / keyword_only`
declaration is **not** a remedy, and hybrid retrieval must stay. The same ruling names the
`degradation_chain` cancellation join as the prime suspect and calls it *"a latency bug that buys no
retrieval"*.
**Tier:** task / standard. One function, one seam, THREE new pins (a causal pin, its `wait=True` control, and the sealing pin for the collector-failure arm).

## Confirmed problem

`degradation_chain` gives every retrieval leg ONE collective deadline (`VECTOR_LEG_BUDGET_MS` = 500 ms,
`search_engine.py:2434`) and abandons a leg still running at it. `cancel()` cannot stop a worker that has
already started, and the `with concurrent.futures.ThreadPoolExecutor(max_workers=3)` block
(`search_engine.py:5337` at the parent head) then runs `__exit__` → `shutdown(wait=True)`, **joining the
very worker the call just declined to wait for**. The caller therefore pays the straggler's full latency
and discards the rows it waited for.

The module contradicts itself about this, and the contradiction is the strongest available evidence that
the join was never a design choice: the `degradation_chain` docstring promises *"a still-running worker is
never joined past the deadline"*, while the inline comment ~175 lines below it admits the opposite. The
hosted graph's own numbers put the cost at 1.37–1.56 s of leg against a 500 ms read
(`#10893#issuecomment-7383952432` §4).

**Falsification check.** If a leg could never finish after the deadline, the join would be free and this
change would buy nothing. Falsified by measurement: with a lower cap (100 ms, 30 k points) 9/10 reads were
classified `reason="timeout"` and the read's wall clock tracked the LEG, not the cap; at the production cap
and 68 k points the 30-way burst maximum was **1075–1414 ms across five runs** (median of the per-run
maxima 1176 ms) against a 500 ms cap (see §Measurement).
Confidence: high.

## Alternatives considered

1. **Make the leg honour its whole budget (`remaining_read_ms` at every round trip).** Would keep the
   rows AND bound the leg. Rejected for this change: it changes what each round trip is given, which is
   `#11691`'s single-home rule for the leg budget, and the brief governing this lane forbids "shortening a
   budget so the vector leg silently never runs". It is the right *follow-up*, not this fix.
2. **Raise `VECTOR_LEG_BUDGET_MS`.** Forbidden by the brief: raising a budget is not making search fast,
   and the constant has one home on purpose (`#11691`).
3. **Abandon the leg entirely (do not even run it) when the read is loaded.** That is the keyword_only
   degradation the owner's ruling rejects.
4. **A single shared, process-lifetime executor for the legs.** Avoids per-call thread creation, but it
   moves the threading model and touches `#10296`'s thread-pin territory for no measured gain. Not this fix.
5. ✅ **Do not join a worker the call has already abandoned.** A `contextlib.contextmanager` that computes
   `wait` from the futures themselves (`all(f.done())`) — so the ordinary path is byte-identical, and
   `shutdown(wait=False)` happens exactly when a worker is still running. Minimal, and it makes the
   docstring's existing promise true instead of retracting it.

## Complexity + domains

`complexity: standard`; domains: `code` (retrieval orchestration), and the measurement/reporting half is
`ops-infra`. Not `gate-enforcement` — nothing here decides a PASS/FAIL, so there is no adversarial domain
and no `Threat classes` sub-block.

## Integration Surface Map

| surface | why it is reachable | test layer |
|---|---|---|
| `degradation_chain` (all retrieval) | the executor seam | unit/bench — `tests/bench/test_degradation_chain.py` (6 pins: 3 pre-existing + 3 new) |
| `run_vector_query` / `run_fts_query` / `run_structural_query` | run on the workers; a worker outliving the call is the new condition | unit — the leg suites (`#11691`, `#8450`, `#13108`) |
| `graph` handle lifetime | a worker using a handle after the caller returns | reasoned + **DECLARED**: the hosted search route builds a FRESH SDK per call (`hosted_api.py:17362`) and closes it in a `finally` (`:17414` `sdk.close()`), so an abandoned worker's handle CAN be closed under it — inert, because its rows are discarded either way and its outcome is consumed |
| `leg_trace` merge | unchanged — the merge still runs inside the block, before the executor is shut down | `test_post_deadline_rescan_collects_a_late_leg` |

## Research

`<!-- research: v1 -->` comment on the issue (`internal` locators quoted there): the join, the docstring
contradiction, #6851's decision (rescan/discard — preserved), #11691's doctrine (a fallback is bounded by
the read), #10296 (unrelated: torch intra-op threads), and the handle-lifetime fact that decides what an
abandoned worker can touch (a per-call SDK closed in a `finally`).

## Wiring

| symbol | call site / consumer | what it does there |
|---|---|---|
| `search_engine._leg_executor` | `degradation_chain` (the ONLY caller) | supplies the 3-worker pool for the fused read and decides the join |
| `search_engine.degradation_chain` | `sdk.py:48041` (inside `_tortoise_fts_query`, i.e. every search/read) and `benchmarks/run_report.py:295` | unchanged signature, unchanged results, unchanged trace |
| `ThreadPoolExecutor.shutdown` | `_leg_executor`'s `finally` | `wait=True` when every future is done, `wait=False` when one is still running |
| `tests/bench/test_degradation_chain.py` | CI bench lane | 3 pre-existing pins unchanged + 3 new (the causal pin, its `wait=True` control, and the collector-failure sealing pin) |
| `#11691`'s AST budget register (`tests/test_11691_vector_leg_budget.py`) | scans the module for budget names | no budget name added or moved → unaffected |

## Implementation steps

1. Add `_leg_executor` and use it in `degradation_chain`; correct the two comments to what the code now
   does. Tests: `test_the_censored_read_does_not_wait_out_a_straggler` (causal, red before the change)
   and its `wait=True` control `test_a_read_that_abandoned_nothing_still_joins_its_workers`.
2. Extract the post-deadline rescan into `_seal_uncollected` and call it from BOTH failure arms, so a leg
   the collector never saw is never absent from the trace. Test:
   `test_a_leg_the_collector_never_saw_is_sealed_not_absent`.
3. Keep #6851's collection semantics. Test: `test_post_deadline_rescan_collects_a_late_leg` (unchanged, green).
4. Keep the ordinary path byte-identical. Test: `test_elevated_timeout_is_default_off` (unchanged, green).
5. Mutation proof, in both directions plus the sealing arm.
6. Measure before/after on a real FalkorDB at production corpus size and under constant contention.

**Rounds:** 7 (verifiers: 5 code-review rounds + 2 plan rounds, class: code)

### Review Scope Contract

**Class:** code
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 A worker still running after the caller returns (dangling thread / use-after-close on the graph) → **the handle is NOT process-lifetime, and this contract says so**: the hosted search route builds a FRESH SDK per call (`hosted_api.py:17362` `_data_sdk_offloaded(org, attach_projection=True)`) and closes it in a `finally` (`:17414` `sdk.close()` → `self._proj.close()`), so an abandoned worker's remaining round trip CAN be cut short by the caller's own teardown. That is INERT: its rows are discarded either way (this path exists because the read declined them), a failed query there cannot reach the caller's result, and its outcome is RETRIEVED by `search_engine._discard_abandoned_leg_outcome` — **defensive, not load-bearing**: on CPython ≥3.12 a `concurrent.futures` future has no `__del__`, the stdlib has no "never retrieved" path (that one is asyncio's) and `Future.exception()` clears no traceback, so the callback exists only to make an abandoned leg OBSERVABLE (a debug line); it is pinned so it cannot rot. Caught by `test_the_censored_read_does_not_wait_out_a_straggler`, which also pins that the released worker's thread EXITS — abandoning the join must not become a leak.
- R2 A leg that finished by the rescan is wrongly discarded → `test_post_deadline_rescan_collects_a_late_leg` (unchanged, green; the trace merge happens inside the block, before the shutdown).
- R3 The join decision drifts in EITHER direction → two boolean pins on `ThreadPoolExecutor.shutdown(wait=…)`: `test_the_censored_read_does_not_wait_out_a_straggler` requires `wait=False` for a read that abandoned a leg, and `test_a_read_that_abandoned_nothing_still_joins_its_workers` requires `wait=True` for one that abandoned nothing. Mutation-verified in both directions.
- R4 A leaked thread per abandoned leg grows unboundedly under load → each abandoned worker exits when its own round trip returns, PINNED by the worker-exit assertion in the same test (not inferred from a timing run). **Declared residual:** these are non-daemon `ThreadPoolExecutor` threads and `concurrent.futures` joins them at interpreter exit, so a graceful shutdown may now wait out **one straggler per leg still running at the deadline — up to three** (the pool is `max_workers=3` and all three legs are submitted together); pre-change the request thread had already waited them out. `hosted_api.py` records the same class for the offload pools: *"ThreadPoolExecutor workers can delay interpreter exit by up to ~85 s"*. **Second declared residual:** an abandoned leg's remaining store reads still run, and the `graph_ops` metering counter is a mutable object shared by reference, so a straggler's increments can land AFTER `degradation_chain` returns — a graph-op total captured around the read is not exactly reproducible (pre-change the join made it deterministic as a side effect of paying the latency).
- R6 A leg the collector never saw could be ABSENT from the **trace** → **`_seal_uncollected` now runs in BOTH failure arms**, so such a leg is sealed `reason="timeout"`, which is not one of `_ANSWERED_REASONS`, so `truncation.lost_leg_owners` counts it LOST and the read is not published `exact`. Pre-change the `__exit__` join made every leg finished by that point, so the collector-failure arm's silence was harmless; without it, absence was reachable and "Key ABSENCE cannot prove that" (`truncation.py`). Pinned by `test_a_leg_the_collector_never_saw_is_sealed_not_absent` (red if the sealing is removed) and `test_the_censored_read_does_not_wait_out_a_straggler` (pins the deadline arm's half). ⚠️ It does **not** address the #4028 `floored_legs` channel: a sealed leg is absent from `floored_legs` exactly as an unsealed one is, and the search surface fires its TF-IDF fallback on absence either way.
- R5 The `leg_trace` verdict changes → the new pin asserts the abandoned leg is still recorded `reason="timeout"` (not absent) and its rows are still absent from the fused result.

**Out of scope — must NOT be raised** (note, file, do not chase):

- the store-side queue (`/v1/points?limit=1` = 6.27 s; capture saturation) — a separate, larger cause, reported on the issue with evidence, not fixed here
- `VECTOR_LEG_BUDGET_MS` and any budget arithmetic (`#11691`)
- the embedder's thread pin / coalescing (`#10296`) and any capture concurrency decision
- style/prose preference with no behaviour change · architectures the plan did not propose

**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.

## Measurement

Real FalkorDB `falkordb/falkordb-server:v4.20.6` (the engine CI pins), real `degradation_chain`, real legs,
68,000 `:Point` with 384-dim `vecf32`, `VECTOR_LEG_BUDGET_MS` = 500, 8 background scanners holding the
store for the WHOLE measurement (the `/health`-reported production condition, so the arms are comparable).
Same seeded graph for both arms; BEFORE re-run after AFTER to rule out order drift.

| arm | runs | 30-way p50 (median) | 30-way p95 (median) | **30-way max (median)** | 30-way max RANGE |
|---|---|---|---|---|---|
| BEFORE | 5 | 518 ms | 1065 ms | **1176 ms** | **1075 – 1414 ms** |
| AFTER | 4 | 591 ms | 854 ms | **903 ms** | **779 – 919 ms** |

Interleaved B/A/B/A so host drift cannot favour one arm; the same seeded graph and the same contention
throughout. The two `max` RANGES do not overlap — every AFTER run's maximum is below every BEFORE run's
maximum — while `p50` moves by ±15 % in both directions across runs, which is the noise floor of a shared
box and is exactly what the mechanism predicts (at p50 the leg finishes inside the cap, so there is no
tail to pay).

BEFORE runs: 518/1070/1176, 503/1065/1216, 505/1002/1154, 817/1363/1414, 570/1052/1075 (p50/p95/max).
AFTER runs: 505/756/779, 631/878/919, 621/851/916, 561/857/890.

Read it honestly: the **tail** shrinks (max −23 %, p95 −20 % on the medians; the arms do not overlap at all on max) because that is where a leg overruns the cap;
**p50 does not move** because at p50 the leg finishes inside the cap and there is no tail to pay; and the
**store probe does not move** because this change stops the caller paying for a discarded tail — it does
not make the store less busy. The `p50` term of the owner's 6.27 s is the store queue, not this join.

## What this does NOT fix (stated, not inferred)

Production's `GET /v1/points?limit=1` at 6.27 s and the 30-way burst at p50 5.27 s are **not** explained by
this change and are not fixed by it. The evidence for the dominant term is `/health` at probe time:
`capture.in_flight 16/16`, `refusing: true`, `capacity_refused_total 124` in a 300 s window, and
`embed_seam.encode_ms p50 66.8 / p95 2154.2 / max 12085.9` with `median_batch 1.0` (no coalescing,
`max_wait_ms 0.0`). That is the store/encoder queue the ruling's `graph lane IS the queue` line describes,
and every lever on it is a recorded decision this lane may not reverse (`#10296` thread pin, the capture
concurrency gate) or an env/config change that is the owner's.
