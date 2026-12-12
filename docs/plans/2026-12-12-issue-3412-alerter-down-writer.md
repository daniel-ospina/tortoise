# #3412 — give `ALERTER_DOWN` a real writer

**Issue:** [#3412](https://github.com/daniel-ospina/tortoise/issues/3412) · `complexity:standard` · `P1-severe` · `dr:backup`
**Branch:** `feat/3412-tm` · **Plan date:** 2026-12-12

## 1. Confirmed problem

`ALERTER_DOWN` was documented, tabled in the runbook and unit-tested, but **no
code in either language emitted it** (#3033). The #596 plan assumed `/status`
would expose `gh_ok: false` when the daemon's GitHub PAT died; no such field was
ever built, so the driver had nothing to read.

PR #3405 made the gap sharp: when the alert store's GitHub **search** fails,
`_become_filer` now refuses to file (#3029 — a failed search is not "no
incident") and logs at `ERROR`. Nothing human-visible fires, so a persistent
search failure (the search API's ~30 req/min quota exhausting under a per-graph
incident burst) leaves **the entire app-side alert path deaf** while the watcher
heartbeat stays perfectly healthy. The failure mode is "the channel that phones
the human is dead, and only the channel knows".

**Falsification check:** if an app-side alert-path health signal already existed
somewhere the driver reads, this work re-derives an existing answer. Measured
2026-12-12: `rg alert_deferred tortoise/` found only the `alert_store.py` comment
naming #3412 as the tracked follow-up, and the issue's own 2026-11-23 comment
measured `grep -c ALERTER_DOWN .github/scripts/registry-cron.sh` → 0. Neither
exists. **Confidence: high.**

## 2. Alternatives considered

| # | Alternative | Verdict |
|---|---|---|
| A | **Publish the app's deferred-filing counter on `/status`; the driver files/resolves `ALERTER_DOWN` from it** (chosen) | The one shape that keeps the *filer* out of the deaf process and reuses the existing internal endpoint. The measurement (`age_s`) and the policy window (`window_s`) travel together, so the two sides cannot disagree — the `ANALYTICS_SINK_DEGRADED` (#3944) precedent. |
| B | App files `ALERTER_DOWN` itself | Rejected on evidence: the app's filing channel is the thing that is broken. An alerter cannot report its own deafness (`_become_filer` would defer this incident too). The external dead-man's-switch pattern exists precisely because of this. |
| C | Driver actively PROBES GitHub search every run | Rejected: the probe spends the very quota whose exhaustion is the failure being measured (30 req/min shared with the real dedup search), so the monitor would amplify the outage. |
| D | Durable (R2) counter so it survives a deploy / multiple machines | Rejected for this change: the object store is one of the dependencies whose failure must not blind this signal, and a per-poll write would put a write path *inside* the channel being measured. The hosted app is one machine (`fly.toml` `min_machines_running = 1`, single-attach volume); the residual is stated in the runbook rather than hidden. |

## 3. Complexity + domains

`complexity:standard` (as labelled). Domains: `code` (Python), `gate-enforcement`
(the driver's file/resolve arms + the taxonomy's emitted-invariant),
`docs-product` (the runbook's triage contract).

## 4. Integration Surface Map

| Surface | Layer | Proof |
|---|---|---|
| `AlertStore._become_filer` → `record_deferred_filing` | unit | `tests/test_alert_store.py::test_a_deferred_filing_is_recorded_as_alert_path_health` |
| `GET /v1/internal/backups/status` (normal + storage-error return) | integration | `tests/test_dr_endpoints.py::test_status_publishes_the_alert_path_block` |
| Driver arm: `.alert_deferred` → `file_alert` / `resolve_global` | shell harness | `.github/scripts/registry-cron.test.sh` cases 141–145 |
| Taxonomy invariants (owner, emitted, recovery window) | contract, cross-language | `tests/test_incident_kinds.py` (three pins: emitted scan, recovery plane, driver mirror) |

## 5. Research

The checked artifact is the `<!-- research: v1 -->` comment on #3412 (the seam,
the collision map against in-flight PR #15952, and three external sources on
alerting-path self-health). It supports: (a) the signal's shape (a published
deferred-state with count/timestamp, not the boolean `gh_ok` the #596 plan
assumed), and (b) the direction of the fix (external reader files it, never the
deaf process).

## 6. Wiring

| Changed thing | Call site / consumer | What it does |
|---|---|---|
| `alert_store.record_deferred_filing()` | `AlertStore._become_filer` (`tortoise/alert_store.py`, the only caller) | Records count/last_at/kind/exception-type before the sentinel write |
| `alert_store.alert_path_health()` | `hosted_api._alert_deferred_block()` (`tortoise/hosted_api.py`, the only caller) | Builds the `/status` block (count, last_at, age_s, kinds, last_error, window_s) |
| `alert_store.reset_alert_path_health_for_tests()` | `tests/test_alert_store.py`, `tests/test_dr_endpoints.py` | Drops the process-wide counters between tests |
| `.alert_deferred` on `/status` | `.github/scripts/registry-cron.sh` §1d (search `alert path DEFERRED`) | The DRIVER's input: files `ALERTER_DOWN` when `age_s <= window_s + one observation cycle`, resolves beyond that |
| `KIND_ALERTER_DOWN` spec | `alert_store.KIND_OWNERS` (derived), `incident_kinds.resolve_streak_for`, `tests/test_incident_kinds.py` pins | Now `WRITER_DRIVER`, `emitted=True`, `resolve_streak=DR_RECOVERY_STREAK` |
| Driver `kind_owner()` / `recovery_streak_declared()` mirrors | `resolve_global` (the authority gate), the cross-language contract test | Must name `ALERTER_DOWN` as driver-owned / window 2, or `resolve_global` refuses it |
| Runbook rows (the `ALERTER_DOWN` triage row, the `.alert_deferred` diagnostic block, and "Kinds with no writer") | Operators, `tests/test_incident_kinds.py::_runbook_rows` | Triage row is live, `/status` block documented, "Kinds with no writer" now names only `LIVENESS_NO_WORK` |

## 7. Implementation steps

1. Record the deferral in the alert store; assert count/kind/type/age/window and
   the bounded kind map (`test_a_deferred_filing_is_recorded_as_alert_path_health`).
2. Publish `.alert_deferred` on both `/status` returns; assert the block and the
   degraded-path arm (`test_status_publishes_the_alert_path_block`).
3. Flip the taxonomy declaration; the three `tests/test_incident_kinds.py` pins
   must move with it (they fail otherwise — that is the gate).
4. Add the driver arm + its owner/window mirrors; harness cases 141–145 prove
   file, resolve, absent block, null age, sweep-off and unusable window.
5. Runbook: triage row, `/status` block section, "Kinds with no writer",
   close-failure note.

## 8. Rounds

**Rounds:** review is the harness's at the pushed head (`merge-one.sh` dispatches
a fresh-context reviewer and `record-review.sh` mints the attestation); this plan
does not self-attest. Plan/implementation review findings are recorded on the PR.
