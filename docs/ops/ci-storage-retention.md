---
title: "CI storage retention — what actually bills a PUBLIC repo, and the four levers that bound it (#15851)"
type: operations
domain: platform
doc_status: live
subjects.team: epistemic-team
aboutSubjects: ci-runner-pool, ci-headroom-guards, ci-storage-retention
aboutObjects: tortoise, tools/ci_storage_prune.py, .github/workflows/ci-storage-retention.yml
created: 2026-12-11
updated: 2026-12-15
---

# CI storage retention — what actually bills a PUBLIC repo

Owner ruling (Daniel Ospina, 2026-12-10, on #15851) approved researching, fixing, and
**overriding** the prior fallback-only CI posture (#5215 / #9878) to eliminate the
`$100+`/month GitHub Actions overage. This document is the measurement, the levers, the
tool contract, and the residuals — so the next reader re-derives instead of re-guessing.

> **OVERRIDES:** `#5215` / `#9878` fallback-only local-runner posture and the
> default 90-day artifact retention / unrestricted Actions cron cadence — the owner
> approved shifting CI and cron load off GitHub-hosted Actions and enforcing strict
> artifact/cache/storage limits to eliminate the overage.

## 1. What bills, and what does not

`daniel-ospina/tortoise` is **PUBLIC** (`isPrivate: false`, measured 2026-12-11). GitHub
makes standard hosted runner-minutes free for public repositories, so `/timing` reports
`0.0` billable minutes even during a 0.90M-minute month (#14515). **Runner minutes are
therefore a THROTTLING risk, not a billing line.** What bills on a public repo:

| surface | meter | measured 2026-12-10/11 | cost |
|---|---|---|---|
| **Actions artifacts** | stored bytes over the 500 MB included | **350,349 active artifacts**, ~85 KB average across sampled pages (60.6 KB / 112.3 KB / 84.5 KB on pages 1, 5, 9) ≈ **~30 GB** | `$0.25/GB-month` |
| **Actions cache** | active bytes over the **10 GB** free per-repo allowance | **10.54 GB / 247 caches**, then **10.74 GB** on 2026-12-11 | `$0.07/GB-month` |
| **GHCR container storage** | stored bytes per package | **unreadable with the repo token** (`403`, needs `read:packages`) — see §7 | `$0.25/GB-month` |
| private-repo compute | hosted minutes | unreadable (`users/…/billing/actions` → `404`, needs `user` scope) | `$0.008/min` |

⛔ **The artifact number is not a 90-day tail waiting to expire on its own — it IS the
90-day tail of ~4,000 artifacts/day.** Measured: pages 1→10 of the artifact listing span
2026-12-11T01:02 → 2026-12-10T19:18, i.e. ~1,000 artifacts per ~5.8 h. At ~85 KB that is
~340 MB/day, ~31 GB resident. Nothing expires early; it drains on its own only at each
artifact's own 90-day deadline.

**Root cause — nothing declared a policy.** The tree holds eighteen `actions/upload-artifact@v4`
steps, and sixteen of them omitted `retention-days` entirely (the platform default is the repo
ceiling, 90 days). The two that did declare one did not help: `test-graph-reaper.yml` — a `*/15`
cron — *explicitly* pinned `retention-days: 90`, the ceiling itself, and `skills-parity.yml`
carried 14. Every green shard of every run uploaded logs for weeks.

## 2. Lever 1 — a declared window on every upload

`retention-days` is now declared on **every** upload step (asserted by
`tests/test_ci_storage_retention.py`, so a new step cannot land without one):

| workflow | step | days | why that number |
|---|---|---|---|
| `python-ci.yml` | 8 shard/diagnostic log uploads (`pytest.log`, `junit.xml`, `expected-nodeids.txt`, `step_wall.txt`) | **3** | only cross-run consumer is `ci-timing.yml`'s weekly sample of the **latest completed push run** — hours old, not weeks |
| `python-ci.yml` | `pytest-canary-producer` | **3** | consumed by `canary-streak` in the SAME run |
| `python-ci.yml` | `testdb-canary-streak` | **7** | the one genuinely cross-run artifact: the next post-merge run walks the 5 most recent push runs for it |
| `ci-timing.yml` | `ci-timing`, `ci-durations-map` | **3** | consumed by the `refresh` job of the same run; the committed `docs/ci-timing.json` is the record |
| `publish-pypi.yml` | `dist`, `dist-client`, `publish-canary-log` | **7** | same-run consumers; PyPI is the durable home |
| `release-artifact-canary.yml` | `published-artifact-canary-log` | **7** | daily cron, small log, read within days |
| `skills-parity.yml` | `skills-parity-report` (failure-only) | **7** | was 14; failure-only upload of a drift report |
| `test-graph-reaper.yml` | three JSON reports | **7** | was **90**; a `*/30` cron yielding three reports per run |

⛔ **Do NOT convert the shard logs to `if: failure()`.** It reads like the obvious win and
it silently breaks the one thing they are for: `ci-timing.yml` samples a **green** run to
recover per-FILE durations (`tools/ci_timing.py --pick-run`), so a green-only upload policy
would leave the weekly measurement with nothing to read — and its own "assert the download
matched" step would red. The window is the lever; the upload condition is not.

## 3. Lever 2 — the repo-level retention setting

`GET /repos/{owner}/{repo}/actions/permissions/artifact-and-log-retention` read
`{"days": 90, "maximum_allowed_days": 90}` on 2026-12-11 and was lowered to **7** (owner-
authorised by #15851's ruling; re-read it before assuming either value). This is the
backstop for any upload step that forgets `retention-days`, and it covers **logs** as
well as artifacts — neither of which the per-step key reaches.

It does **not** retroactively shorten artifacts that already exist: their expiry was
fixed at creation. That is why there is a drain.

## 4. Lever 3 — the drain (`tools/ci_storage_prune.py`)

```bash
uv run python tools/ci_storage_prune.py --scope runs --scope caches          # plan only
uv run python tools/ci_storage_prune.py --scope runs --scope caches --apply  # the drain
```

**It deletes workflow RUNS, not artifacts, and that is the whole reason it is affordable.**
`DELETE /actions/runs/{id}` removes the run's artifacts, logs and check-runs in ONE request,
and the run listing takes a `created=<cutoff` filter — so the work is proportional to RUNS
(thousands) rather than artifacts (hundreds of thousands). An artifact-at-a-time sweep is
~350k requests **and could not enumerate its own backlog**: the artifact listing stops
resolving past ~page 10 (measured — page 10 answers, page 100 does not).

Contract, because a cleanup that can cancel CI is worse than the bill:

- **Dry run is the default; `--apply` is the only arming flag; there is no `--force`.**
- **A run whose `status` is not `completed` is never touched** — deleting a queued or
  in-progress run *cancels* it.
- `--run-keep-days 7` keeps everything newer than a week (>1,700x the window the only
  cross-run artifact consumer needs). **Every open pull request's head SHA is exempt**
  (`skipped_open_pr`): deleting a run takes its check-runs with it, which mutates a live
  PR's check state, and a check-run the merge rail cannot resolve is UNKNOWN — which
  BLOCKS. Measured 2026-12-11: four open PRs were already past the cutoff.
- `--max-deletes 300` per pass, every 30 minutes while the backlog exists. ⛔ That cap is
  set by **`GITHUB_TOKEN`'s 1,000 requests/hour per repository** — *not* the 5,000/hour a
  PAT gets, and this job deliberately runs on the repo token. 300 × 2 ticks ≈ 600 run
  deletions/hour + ~40 listing reads ≈ 650 requests/hour ≈ 65 % of the bucket, leaving
  ~35 % headroom for every other job in the repo that draws on `github.token`. ⛔ The ~650
  counts RUN deletions plus listings only — a tick also issues the cache arm's paced
  `DELETE`s (ceiling `total − keep_min`, 207 on the measured tree), which is not reachable
  in the measured state (`would evict=1`). `--max-seconds` bounds a tick under the job
  timeout, and this is a run-deletion budget, not the pass's whole cost. The backlog
  arithmetic, measured 2026-12-11: the run listing's `total_count` caps at **2,500 per
  window**, and every window tried (a day, a month, three months) returns exactly 2,500 —
  so ≥2,500 runs/day for ≥90 days, i.e. **≥225,000 runs** older than 7 days, each carrying
  its artifacts and logs. At ~14.4k runs/day the drain converges in **~16 days**; after
  that a pass is a handful of API calls and finishes in seconds, and the cadence should
  drop back to a daily tick (re-measure `total_count` first). `truncated: true` in the
  report means "more to do, re-run"; a rate-limit soft-stop (`rate_limited: true`) also
  stops deleting and records `rate_limit_detail` so the next tick continues rather than
  hammering the exhausted bucket.
  **A `user`-scoped PAT would raise the budget 5× and cut this to ~2 days** — an owner
  decision (the same credential is what §7.2 needs to read the billing line items).
- Cache eviction is **largest-STALE-first, not LRU**, and that is a measurement: the LRU
  tail of this repo is a churn of per-run `pytest-lastfailed-*` caches ~88 KB each, so an
  oldest-first sweep freed **8.8 MB across 100 deletions** while the overage was **1.03
  GB**. The bytes are carried by a handful of large `uv`/`pip` caches; the byte bound is
  met by evicting the biggest stale entries first. `--cache-keep-minutes 60` protects a
  cache a live job just restored, and `--cache-keep-min 40` caps how many may ever go.
- Exit codes are a contract: `0` measured and applied, **`3` a scope was UNMEASURED**
  (a refusal is not a clean result — this is the fail-open the repo keeps rediscovering),
  `1` a delete was refused after being attempted, and **`2` is argparse's own usage code
  and never a verdict** (a bad flag or a non-integer `--run-keep-days`). ⛔ The distinction
  is load-bearing: the workflow warns on `3` and REDS on everything else, because greening
  `2` is how a renamed flag becomes a drain that reports success and deletes nothing —
  the same trap `tools/gh_write_preflight.py` records.

`.github/workflows/ci-storage-retention.yml` runs `runs` + `caches` with `--apply` every
30 minutes (`:23,:53`) and on dispatch, and **uploads no artifact of its own** — a retention sweep
that minted a 90-day artifact per run would be the defect it exists to fix. Its report is
the job summary.

## 5. Lever 4 — cron cadence and runner routing

Measured 7-day run counts (to 2026-12-10): `availability-watchdog` 871, `ci-queue-health`
829, `inbound-relay-sweep` 661, `test-graph-reaper` 642, `consent-key-drift` 338,
`deploy-staleness` 335, `ci-check-repair` 334, `availability-liveness` 339 — ~4,350 runs
in a week from eight internal crons. Three were throttled in this change, each with its
own arithmetic recorded in the workflow:

| cron | was | now | why that is still safe |
|---|---|---|---|
| `ci-queue-health` | `3,13,23,33,43,53` (6/h) | `3,23,43` (3/h) | the governor re-measures every tick and cancels QUEUED excess; the cadence only bounds how long a jam survives — 20 min against job bounds measured in tens of minutes |
| `inbound-relay-sweep` | `*/15` | `*/30` | the incident behind it (#9883) was a matrix re-run ~8 h after open; 30 min stays an order of magnitude inside that |
| `test-graph-reaper` | `*/15` | `*/30` | 1.2 graphs/min measured ⇒ ~36 graphs ≈ 53 MB between sweeps, ~5.5x under the 200-graph / 292 MB band it enforces; hourly (~70 graphs) is what the original rejected |

⛔ **`availability-watchdog` keeps its `*/5` cadence.** It is the *external failure-domain*
probe for a single-machine Fly deployment (#2850): it runs on GitHub Actions precisely so it
survives a Fly outage, and its alerting thresholds are stated in RUNS derived from the
measured ~15-minute delivery rate (33 % of intent). Cutting its cadence to save hosted
minutes would trade free minutes for outage-detection latency — the wrong trade, and minutes
are free here. Its offload target is a zero-cost external check, tracked as remaining work.

**Runner pool (measured 2026-12-11 via `/actions/runners`): 9 of 19 `pi-runner-*` are OFFLINE**
— all five ARM64 VMs (`pi-runner-vm-2..6`), `pi-runner-c2-x64-1`, `pi-runner-c2-x64-3`,
`pi-runner-cell4-x64-1`, `pi-runner-x64-5` — and **no runner advertises `ubuntu-24.04`**,
which is the label 11 jobs use, so those 11 are GitHub-hosted by construction (and
`ubuntu-latest`, 83 jobs, spills to hosted whenever the 10 online runners are saturated).
This is an **ops** repair, not a repo change: `docs/ops/ci-runner-x64.md` owns the label
contract, and the gate is `scripts/ci_runner_gate.sh` (`--fallback on|off` attaches/detaches
`ubuntu-latest`; `tools/runner_autoscale.py --repair-labels` re-attaches `ubuntu-24.04`
where the run's resolution claims it). Re-measure the live label set rather than trusting
this paragraph.

## 6. Verification / re-measure

```bash
# artifacts + cache, the two billing surfaces this doc bounds
gh api repos/daniel-ospina/tortoise/actions/artifacts?per_page=1 --jq .total_count
gh api repos/daniel-ospina/tortoise/actions/cache/usage \
  --jq '{bytes:.active_caches_size_in_bytes, n:.active_caches_count}'
gh api repos/daniel-ospina/tortoise/actions/permissions/artifact-and-log-retention

# the plan, before any mutation
uv run python tools/ci_storage_prune.py --scope runs --scope caches

# every upload step declares a window, and the retention workflow is armed
uv run pytest tests/test_ci_storage_retention.py -v
```

**Targets** (from #15851): `< 5,000` active artifacts (`< 1 GB` stored), cache `< 9.0 GB`,
every upload step declaring `retention-days`, GHCR untagged tail bounded, internal crons
offloaded or slowed with `availability-watchdog` independent.

## 7. Stated residuals — named, not hidden

1. **GHCR could not be MEASURED with the repo token** (`403`, needs `read:packages`; the
   same call to `users/…/packages` fails). `publish-selfhost.yml` and `mirror-images.yml`
   therefore prune **their own** package versions with `packages: write`, and a refused
   LIST is reported as a `::warning::` naming the scope — never as a clean pass. An
   operator with a scoped PAT can run `--scope packages` by hand.
2. **The `$100+` line-item split is still unaccounted.** Artifacts (~30 GB) price at
   ~$7.50/month and cache overage at cents, so the headline is NOT explained by these two
   alone: private-repo compute (`daniel-ospina/DMeer`, `premise-labs`, `eldato`) and GHCR
   storage remain unreadable with the current scopes. Closing this needs a `user` +
   `read:packages` credential — an owner action, not something a lane can mint.
3. **A disabled schedule is silently absent.** GitHub disables schedules on a repo
   inactive ~60 days; a disabled sweep makes no request and pages nobody. The same residual
   `billing-reconcile-cron` and `test-graph-reaper` record. Closing it needs a run-stamp
   plus an out-of-band staleness check.
4. **Deep pages stop resolving.** The artifact listing answers page 10 and fails page 100
   (measured); the run listing is bounded to 30 pages by the tool. A drain therefore
   converges over several passes rather than in one.
5. **The repo-level retention setting is not retroactive**, so the existing ~350k artifacts
   drain only through §4 (or their own 90-day expiry).
6. **Released container images are RETAINED, not bounded.** `_PROTECTED_TAG` keeps every
   semver / `latest` / `release-*` version, so `prune-packages` bounds only the UNTAGGED
   tail (interrupted pushes, re-pushed digests, the moving-`latest` leftovers in
   `mirror-images`). A release image is what a compose file pins, so deleting one breaks a
   pull; the decision to keep them is deliberate, and the per-release storage is therefore
   unbounded by this change. A retention policy for superseded releases (keep the newest N
   semver minors, say) is a product decision, not a cleanup knob.
7. **Two tools read the run record with a 90-day assumption, and the window is now 7 days.**
   `tools/ci_catch_history.py` (`DEFAULT_DAYS = 90`, bounded by artifact retention) and
   `tools/ci_import_closure.py`'s `validate --prs` both describe a 90-day reachability that
   the drain removes: after it, a PR older than a week lands on their "artifact listing was
   empty/unread" path rather than a clean or red verdict. Both docstrings now say so, and
   both already REPORT the truncation rather than shrinking the sample quietly — but the
   effective audit horizon of those two tools is 7 days, and that is a consequence of the
   owner's ruling, not an accident of this implementation. Anyone auditing an older PR must
   read it from the git history/PR record, not from Actions artifacts.
