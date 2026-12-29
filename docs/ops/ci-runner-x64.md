---
title: "x86_64 CI runners — the fallback pool's second architecture (#5215)"
type: operations
domain: platform
doc_status: live
subjects.team: epistemic-team
aboutSubjects: ci-runner-pool, ci-headroom-guards
aboutObjects: tortoise, tools/install-ci-runner-x64.sh, scripts/ci_runner_gate.sh
created: 2026-10-22
updated: 2026-12-20
---

# x86_64 CI runners — the fallback pool's second architecture

Operator runbook for the `pi-runner-x64-*` self-hosted Actions runners. They exist to add
capacity to the SAME fallback pool the five ARM64 runners serve, without renaming a job,
changing a `runs-on:`, or narrowing which jobs may use the ARM64 pool (#5215).

## The finding: ARM64 was never a requirement

Every pool-eligible job in this repo asks for a **label**, never an architecture:

| `runs-on:` | count | who claims it |
| --- | --- | --- |
| `ubuntu-latest` | 83 | GitHub-hosted **and** (while the fallback is engaged) the self-hosted pool — was 76 until `release-artifact-canary` added its `canary` + `report` jobs (#12422, which did not re-derive this row: 78), then the `consent-key-drift` scheduled job (#12464), then `cypher-diff.yml`'s `differential` job (#13098), and now `closes-coherence.yml`'s `closes-coherence` and `redis-guard.yml`'s `redis-guard` have LEFT this row for the fleet's x64 pool (#13596, departures 3 and 4 below), `test-graph-reaper.yml`'s `reap` job ADDED one (#14559: the empty-test-graph reaper's schedule), `fly-secret-declaration-drift.yml`'s `report` job ADDED one more (#14585: the hourly read-only drift report, which did not re-derive this row either — it left the page at 79 against a measured 80 — and `sweep` is the resolve body INSIDE that job, not a job id; measured at this head: the file's only job key is `report`, `:187`), `publish-selfhost.yml`'s `build-and-publish` + `smoke` have LEFT it too (#14733, departure 5 below: the image they build and run is single-platform, so an `ubuntu-latest` landing on the ARM64 side published — or tried to run — an image of the wrong architecture), and `python-ci.yml`'s `ruff` job ADDED one (#15475, the lint leg that became a required shard: one `runs-on: ubuntu-latest` line, no label-quoting comment, so the `N / M` figure below moved by one with it). That workflow contributes TWO pre-strip lines against ONE job — its job's `runs-on:` plus the single whole-line comment below it that quotes the label — which is why the `N / M` figure below moves by two while this row moved by one. (`fly-secret-declaration-drift.yml` is that case; `publish-selfhost.yml`'s departure below contributes two pre-strip lines against TWO jobs — one `runs-on:` each, no label-quoting comment — so both figures fell by two with it), and `security.yml`'s `secrets`, `dependencies` and `dependency-audit` ADDED THREE (#15287, the machine-enforced security baseline: three checkout-only jobs, one `runs-on: ubuntu-latest` line each with no label-quoting comment, so the `N / M` figure below moved by three with this row rather than against it), and `ci-storage-retention.yml`'s `prune` job ADDED one (#15851, the storage-retention sweep: one `runs-on:` line, and this row was not re-derived in that change — the row and the census paragraph below were corrected together on 2026-12-11) |
| `ubuntu-24.04` | 11 | **GitHub-hosted only — pinned to hosted on purpose (#6897/#7867).** The 2026-10-29 temporary mitigation let the self-hosted pool claim it too, but as re-measured 2026-12-16 **0 of 19** self-hosted runners advertise `ubuntu-24.04` and `CI_RUNNER_OS_LABEL=off` holds: `test-slow` hits the measured 5.49× watchdog kills and `mirror-images` burns the fleet's shared Docker Hub egress quota (see the label contract). |

Counts are JOBS (not files), re-measured 2026-12-07 at this head (`yaml.safe_load` each workflow,
count each job's `runs-on`): **83 / 11** — re-derived the same way on 2026-12-11 after #15851 added one job to each class (`ci-storage-retention.yml`'s `prune` at `ubuntu-latest`, `mirror-images.yml`'s `prune` at `ubuntu-24.04`), which is why this figure now agrees with the `all **eleven**` sentence below — the label classes `--status`'s `label-coverage` block
measures, though that block reports RUNNER counts per label, not job counts: measured on the live
pool on 2026-12-16, 19 runners are registered — all 19 advertise `ubuntu-latest` (9 of 9 online)
and **0** advertise `ubuntu-24.04`, so on a static tree the block would show
`ubuntu-24.04 = 0 of 9 online runner(s)` on the online x64 sub-pool (only ONLINE runners are
counted — an offline runner cannot be handed a job). ⛔ On THIS tree that block refuses instead —
`exit 4` and NO row — because one job has no static label set at all (see *Verify it*); it counted
93 / 13 before it stripped whole-line comments. Both rows count only jobs whose `runs-on` names
a single `ubuntu-*` label, so NINE jobs
here whose `runs-on:` names no `ubuntu-*` label are in neither — `python-ci.yml`'s `test` (`${{ fromJSON(matrix.runner) }}`, the refusal below),
`ci.yml`'s `repo-harnesses` (the #10237 canary), the two #13596 housekeeping pins
(`closes-coherence.yml`, `redis-guard.yml`), the two #14733 selfhost pins (`publish-selfhost.yml`), the #13946 partial-close guard's `guard` (departure 6 below), `record-backup.yml`'s `record-backup` (departure 7 below), and `memory-feedback-retention.yml`'s `purge` (departure 8 below) — none of whose `runs-on` names an `ubuntu-*` label; `--status` reads every documented `runs-on` form (scalar, array, block
sequence, and a `group:`/`labels:` mapping) and refuses with `exit 4` rather than guess on an
expression it cannot resolve to a static label set — including when the expression is only ONE
member of a list that otherwise parses, since a parsed sibling must not answer for an unparsed
one (GitHub documents both the combined `group:`/`labels:` form and expressions in `labels:`). The
refusal is a **content** test, not a prefix one: the expression may be the whole value
(`${{ matrix.os }}`), one member of a list (`[self-hosted, "${{ matrix.arch }}"]`) or only PART of
a label (`ubuntu-24.04-${{ matrix.arch }}`), and a token this parser cannot carry as one static
label — a space-bearing scalar, or a YAML alias (`runs-on: *pool`) — is refused for the same
reason: the `runs-on:` has no static label set, so there is nothing to verdict. The `ubuntu-latest`
row was previously written as 83 against a then-measured 79, so treat both rows as a dated measurement
and re-derive them rather than trusting the numbers.

The architecture labels are **derived by GitHub from the host at registration** and cannot be
set by hand: the ARM64 VMs register `self-hosted, Linux, ARM64, self-hosted-arm64, ubuntu-latest`,
and this box registers `self-hosted, Linux, X64, self-hosted-x64, ubuntu-latest`. So:

- `ARM64`/`X64` are **ornaments in DEFAULT routing** — exactly eight jobs in the default tree name
  one (`ci.yml`'s `repo-harnesses`, the #10237 canary below, the two #13596 housekeeping pins
  `closes-coherence` + `redis-guard`, the two #14733 selfhost pins `build-and-publish` + `smoke` — departure 5 below — `partial-close-guard.yml`'s `guard` — departure 6 below — `record-backup.yml`'s `record-backup` — departure 7 below — and `memory-feedback-retention.yml`'s `purge` — departure 8 below), and nothing else in the tree is class-sensitive today.
  They are NOT unroutable: labels match cumulatively and a custom label routes on its own (that is
  how `ubuntu-latest` reaches the pool, next bullet), so a bare `runs-on: self-hosted-x64` DOES
  select this box. What the repo refuses **as a default** is not a spelling but a CLASS — any
  POOL-ONLY label: `self-hosted`, and equally the bare custom `self-hosted-x64` above, since no
  GitHub-hosted runner carries either. The `test-slow` pin's
  header in `.github/workflows/python-ci.yml:2196` is "Do NOT change it back to `ubuntu-latest`, and
  never to `self-hosted`", and the reason is recorded at `:2140-2170` — a `self-hosted` pin removes
  the GitHub-hosted half of the race, so during a hosted outage the required leg WAITS and "the
  aggregate stays pending — not answered yet" instead of being answered by the pool.
  **Eight departures are recorded below** — `CI_SHARD_ROUTING=pool-split` names
  `[self-hosted, self-hosted-x64]` on the ODD rows (OPT-IN), the #10237 canary pins it by DEFAULT on a non-required job, the two #13596 housekeeping pins do the same on non-required legs, the #14733 selfhost pair does it because it is arch-coupled end to end, the #13946 partial-close guard's `guard` job does it because it must run inside the runner pool, the #11193 `record-backup` job does it for IPv6 reachability of the Supabase direct host, and the #17224 `memory-feedback-retention` `purge` job does the same (all carry `OVERRIDES:` + outage-wait exposure).
- `ubuntu-latest` is a **custom label** on the pool. `scripts/ci_runner_gate.sh:289`
  (`fallback_on`) attaches it, `:292` (`fallback_off`) detaches it.
- The ARM64-ness is an accident of the first runner's hardware (OrbStack VMs on an
  Apple-Silicon Mac — `mirror-images.yml:104` records `orbctl run -m pi-runner uname -m` →
  `aarch64`). Arch-coupled jobs are NOT only `mirror-images` (a **manifest list** copy, pinned to a
  hosted label for a fresh egress IP): `publish-selfhost.yml`'s `build-and-publish` + `smoke` BUILD
  and RUN a single-platform image — pinned to the x64 pool (#14733, departure 5 below).

**Contradiction test.** The recorded decision is that the local pool is **fallback-only**
(`scripts/ci_runner_gate.sh:1-30`: jobs landing on local hardware compete with the agent fleet
and the Tortoise graph — a local pytest run crashed FalkorDB, 178 restarts, 2026-10-12). Nothing
here reverses it: the installer does not bake `ubuntu-latest` in at registration. `--fallback
auto` (the default) reads the ARM64 pool's own state and attaches the fallback label to these
runners **only if that pool is carrying it right now**; `--fallback on|off` overrides explicitly,
and an unreadable state is a refusal (exit 2), never a guess. The gate's state stays the source
of truth for when the pool serves CI. What changes is only *which architecture* may serve the
fallback — which the decision never specified. The separate decision that pins legs to
`ubuntu-<version>` (the pool is ~2x slower and killed `test-slow` at its watchdog, #6897/#7867)
is **not** reversed by this section — it is **suspended while it deadlocks**, and only for the
legs it starves. The installer's default stays `off`, so it still does **not** claim any
`ubuntu-<version>` label unless an operator passes `CI_RUNNER_OS_LABEL=on|auto` (`auto` claims it only
on a 24.04 x86_64 host); the live pool re-measured 2026-12-16 has **0 of 19** runners carrying
`ubuntu-24.04` (`CI_RUNNER_OS_LABEL=off` holds per #6897) — see the label contract above; the arm64 spellings GitHub also publishes (`ubuntu-24.04-arm`,
`ubuntu-22.04-arm`, `ubuntu-26.04-arm`) are never emitted. `tools/runner_autoscale.py::
_preserve_labels` DROPS the whole class on re-registration — reading NO flag, the way it always
has — so an attachment survives a repair that re-applies it (`--repair-labels` keeps only the box's own
label, and only where **this run's resolution** claims it — `on`, or `auto` on a host whose
`/etc/os-release` reports 24.04; a DECLINING `auto` drops it with the rest of the family, see "TWO
NAMED CARVE-OUTS" below) and does NOT survive a re-registration. That is NOT
the same as "cannot become
permanent": `scripts/ci_runner_gate.sh` treats any non-auto label as `extra` (`:224`) and re-emits
it in its whole-set `PUT` body on every fallback transition (`:234`), and a runner nobody
re-registers keeps whatever label it was given — so re-measure.

⚠️ **The BARE `ubuntu-24.04` is the pin this whole contract is about, and `_preserve_labels` still
DROPS it.** That is deliberate, not an oversight: it is the label a leg pins to ESCAPE this pool, so
preserving it on re-registration is how an attachment out of band becomes permanent. ⛔ THE COST IS
NAMED RATHER THAN HIDDEN: while the #6897 mitigation is engaged this pool legitimately carries it, so
a runner the autoscaler RE-registers loses a pin it had, and nothing in `runner_autoscale.py`
re-attaches it. `--repair-labels` does (it KEEPS `ubuntu-24.04` only where **this run's resolution**
claims it — `on`, or `auto` on a 24.04 host — and drops the rest of the family, plus the whole class
under `off`/unset or a DECLINING `auto`), a fresh install does
(the installer's `resolve_labels` emits it), the ORPHANED derivation does (`_os_labels`, below), and
`--status`' `label-coverage` exits **5** when the pool is ASKED for the label and answers with none —
so the loss is REPORTED, not silent. Nothing ASSERTS the LIVE label set — `read_pool()` reads it on
every autoscale pass, but no test and no gate compares it to the invariant above — so re-measure
`gh api repos/<owner>/<repo>/actions/runners` if a runner's labels are re-cut.

⚠️ **The OTHER half of the same erasure: capacity ADDS runners without the label.** A re-registration
path only ever reaches a runner that already exists. The autoscaler's FILL leg shells out to
`install-ci-runner-x64.sh --count N --fallback auto` (`runner_autoscale.py`'s `_run` passes no
`env=`), and the installer's default is `off` — so on a box whose timer carries no
`CI_RUNNER_OS_LABEL`, every runner the schedule **adds** joins without `ubuntu-24.04`. The pool then
drifts back to zero answers one fill at a time, and `--status` used to print "covered" at every step
until the last carrier was replaced. **Three pins** close it: `tools/install-runner-autoscale-schedule.sh`
renders `CI_RUNNER_OS_LABEL` into the timer (systemd unit, launchd plist, cron entry — the two
structured ones via `Environment=`/`EnvironmentVariables`, the cron entry via an explicit `export`, since a bare `NAME=value` before its `;` is only a shell variable of cron's `/bin/sh`) **and** its
probe, captured from the operator's environment at install time and defaulting to `off`, so the
install command is the opt-in. The render is **unconditional**: gating it on a provisioner that
resolved left the third pin below inert on the boxes where it is the only repair there is.

```bash
CI_RUNNER_OS_LABEL=on tools/install-runner-autoscale-schedule.sh   # the FILL leg then attaches it
```

and `--status` now reports `⚠️ PARTIAL` for any label only part of the pool answers, which is the
read that sees the drift before it reaches zero. The **third** pin is the ORPHANED re-registration
path, which used to be open: `runner_autoscale.py::resolve_labels` derived `arch[,ubuntu-latest]`
and never the OS fact, so a runner ABSENT from the pool — the one case with no labels to preserve —
was re-registered without `ubuntu-24.04`, silently, with no error and no log line. It now applies
the installer's own rule from the same `CI_RUNNER_OS_LABEL` (`_os_labels`), and a test runs the real
installer's `--print-labels` beside it across every arm so the mirror cannot drift again.
**Restore after a drift**, on each affected box:

```bash
CI_RUNNER_OS_LABEL=on tools/install-ci-runner-x64.sh --repair-labels --count <N>
```

⛔ `--repair-labels` **UNIONS** — it adds labels and cannot strip `ubuntu-latest` or a custom label
a workflow targets (see *`--repair-labels` UNIONS* below) — but the version pin is one of its two
NAMED carve-outs, and that carve-out is this flag's `off` state. So the same command with the
variable **unset** — hence `off` — does **not** re-apply `ubuntu-24.04`, and it *removes* the pin from
every runner it touches. That is why the restore command above spells the flag out.

## The label contract — a label no runner answers silently blocks EVERY PR

**The rule, scoped — it is not "every label any workflow names".** Every `runs-on:` label that this
pool is **asked to serve** — `ubuntu-latest` (always, via the gate's fallback) and `ubuntu-24.04`
(while the OS-label mitigation below is on) — must have at least one **self-hosted** runner answering
it. Not "usually", not "when hosted is healthy": such a label can then only be served by GitHub-
**hosted**, and on this account hosted is effectively unavailable. ⛔ The absolute reading ("every
label must be answerable here") is wrong and out of scope for the labels this pool can never serve —
`ubuntu-24.04-arm` (an ARM64 image, on an x64 box: a false architecture claim, see
`_preserve_labels`), `macos-14`, `windows-2022`. Those are hosted-only by design and nobody is
starved by their not being answered here; `--status` reports them as measured
(`0 of N online self-hosted runner(s) answer it`) rather than claiming a cause it did not measure.

> **OVERRIDES:** "a version-pinned hosted label (`ubuntu-<version>`) is claimed by no self-hosted
> runner" — the #6897/#7867 pin — is **suspended while hosted deadlocks**, for the labels this pool
> is asked to serve, because the alternative cost is a required aggregate that is never dispatched:
> no red, no green, no merges at all. The short version, for the lane that reads this before tidying
> it away: this departure is INTENTIONAL, it is recorded here and re-stated in `MEMORY.md`
> (`[ci-runners]`), and the revert is `CI_RUNNER_OS_LABEL=off` plus `--repair-labels`.
>
> **⚠️ INTENTIONAL IS NOT SETTLED.** #6897's freshest owner record (`2026-10-29T04:49:36Z`) measures
> this pool at **5.49×** hosted on `test-slow` with three watchdog kills and two `steps: 0` false
> reds in one 8-hour window, and recommends taking the label off the pool again — 13 minutes BEFORE
> the departure record on #9878 (`05:02:45Z`) that this marker is copied from, which does not answer
> it. Both are quoted and reconciled in *The decision this forces* above. Do not read this marker as
> a ruling that the suspension is right, and do not make it permanent: the default stays `off`, an
> explicit operator flag turns it on, and clearing the flag reverts it.

**Measured 2026-10-28**, in jobs completed by the runner that ran them: **one 60-minute window had 25
on self-hosted and 1 on hosted**; a later 30-minute window completed 92 jobs (3.1 jobs/min) with the
queue still holding 200+ jobs against ~12 runner slots and the oldest run waiting **8 hours**. Hosted
is not "slow here" — at that rate it cannot carry a required matrix at all.

**The incident it explains.** `workflow-lint` and `test-slow (a–e)` in `.github/workflows/python-ci.yml`
say `runs-on: ubuntu-24.04`. The self-hosted pool advertised `self-hosted-x64,ubuntu-latest` only, so
those six legs were *unschedulable*. `python-ci-gate` is the **required** aggregate whose `needs:`
includes every one of them, and a `needs:` job that never runs is never dispatched — so the gate never
reported, and **every tortoise PR stayed `BLOCKED`** for the whole day: no red, no green, nothing to
merge on. The gate was found queued **8 hours** on a run whose every other job had completed.

**The decision this forces, stated as a decision — re-measured 2026-12-16.** Serving those legs from
this pool costs a **red on healthy code**; leaving them pinned costs a gate that is **never
dispatched**: no red, no green, and **no merges at all**. On 2026-10-28 the second cost was the one
being paid, so the pool carried `ubuntu-24.04` as a temporary, explicitly-flagged mitigation; the
live state is now **0 of 19** self-hosted runners carrying it (`CI_RUNNER_OS_LABEL=off`, #6897 holds).

⛔ **The measurement the departure is built on is FAVOURABLE, and the freshest owner record is
not.** On **#6897**, "The pool is ~2x slower" above is the 2026-10-28 reading. Re-measured like for
like on the same 365 nodeids (#6897, `daniel-ospina`, `2026-10-29T04:49:36Z`):

| leg | nodeids | class | pytest wall | job wall | conclusion |
| --- | --- | --- | --- | --- | --- |
| `test-slow (a)` | 365 | **GitHub-hosted** | **246.5 s** | 6.08 min | success |
| `test-slow (a)` | 365 | **pool** (`pi-runner-x64-1`) | **1352.5 s** — **5.49×** | 24.52 min | success |
| `test-slow (e)` | 850 | GitHub-hosted | 331.9–354.1 s | 7.57–7.98 min | success |
| `test-slow (e)` | 850 | pool | **killed at 2402 s, 375 of 850 nodeids done** | 41.48 min | **failure** |

plus three verbatim watchdog kills in one 8-hour window (`WATCHDOG: pytest killed after 40m (335
passed, 0 failed, 0 errored so far)` → `pytest exit code: 124`; `rc=137`; `41.27 min`) and two jobs
that held a pool runner for 10–11 minutes and executed **zero steps** before failing — a false red
of exactly the class #6897 was filed to remove. That comment closes: *"`test-slow` cannot be
scheduled onto the pool"*, *"Recommendation: take `ubuntu-24.04` off the x64 pool again and keep the
pin."*

**OVERRIDES:** `#5215`/`#9878` are overridden for `ubuntu-latest` and `CI_SHARD_ROUTING=pool-split`
(#15851), while `#6897` **stands** for `ubuntu-24.04` — re-measured 2026-12-16, **0 of 19**
self-hosted runners advertise it, so the pool runs `CI_RUNNER_OS_LABEL=off` on that label.

- **The mitigation is TEMPORARY and reversible, and nothing in this change may entrench it.** The
  installer's default is `off`; `CI_RUNNER_OS_LABEL` is a per-box choice an operator sets, never a
  repo default; the capacity recipe below does not prescribe `on`; and the revert is one command
  (`CI_RUNNER_OS_LABEL=off … --repair-labels`, below). A lane that reads this page as licence to
  make the label permanent has misread it — that question belongs on #6897.
- **For `test-slow` the mitigation buys nothing.** It does not make the leg dispatchable; it turns a
  pending leg into a watchdog kill. What that leg needs is a budget matching the class (≥91 min
  measured, against a 60 min job cap) or a move — #6897's open question, and not something a label
  can fix.
- **`workflow-lint` is the leg this actually rescues** — measured indistinguishable on the pool
  (10–15 s, 5/5 success, against a 5 min cap) — and even that one is rescued at the Docker Hub quota
  cost listed below.

If the owner takes the recorded recommendation instead, the pool revert is
`CI_RUNNER_OS_LABEL=off` plus `--repair-labels` — still one command.

⛔ **The mitigation is label-WIDE, and TEN of the eleven legs it would make servable are pinned for
reasons that are NOT speed.** A label cannot be scoped to "the legs it starves": the moment the pool
carries `ubuntu-24.04`, all **eleven** `runs-on: ubuntu-24.04` jobs become eligible for it. Nine of
those pins exist to keep the job OFF the fleet, and none is about the watchdog — `test-slow` is the
only leg whose pin is about speed, and the mitigation buys it nothing (above):

- `.github/workflows/mirror-images.yml` — *"a hosted runner has its own egress IP, so these pulls
  cannot spend the quota the self-hosted fleet shares; running it on the fleet would spend the very
  quota it exists to stop spending."* The pool paying this cost gets **no** deadlock relief in
  return: `mirror-images` is a nightly cron/`workflow_dispatch` job, starved by nothing. Its
  in-file comment asserted that guarantee as current and was corrected in the same change.
- `.github/workflows/python-ci.yml` (`workflow-lint`) — its comment used to reason that
  *"`ubuntu-24.04` is claimed by no self-hosted runner"*, which this mitigation makes **false**;
  it was corrected in the same change. The leg pulls `rhysd/actionlint` by a single literal
  reference, so on the pool it spends the fleet's shared anonymous Docker Hub quota — a rate-limit
  red on healthy code, a failure class the #6897 analysis does not cover.
- **The four fleet OBSERVERS** — `.github/workflows/availability-liveness.yml`,
  `availability-watchdog.yml`, `ci-check-repair.yml`, `ci-queue-health.yml` — are pinned for a third
  and distinct reason: **topology, not egress or quota**. A guard whose job is to report on a full
  pool must not run ON that pool; they can sit in `actions/checkout` behind the very backlog they
  measure and then die at their own `timeout-minutes` with the measuring step skipped. GitHub's
  label matching is cumulative and unscoped (`github/docs`, *using self-hosted runners in a
  workflow*: *"You can create custom labels and assign them to your self-hosted runners at any
  time"*; *"These labels operate cumulatively"*), so a runner carrying `ubuntu-24.04` is eligible for
  them with no other token required. During a hosted outage — the ONLY window in which the
  mitigation is engaged — the instruments that exist to surface that outage become pool-eligible and
  go quiet precisely when they matter. Their four in-file comment blocks asserted the invariant this
  change reverses and were corrected in the same change.
- `.github/workflows/finding-provenance.yml` — **both** of its jobs (`classify`, `provenance`) are
  pinned on a fourth reason: **the runner tool contract (#9018)**, not egress, quota or topology.
  The pool's service `PATH` is a minimal non-login one with no `gh`, so a pool-served run reds as
  `gh: command not found` / 127 — a red that reads as a product failure and is not. Measured
  2026-10-24: 38 of the 39 `classify` failures were on `pi-runner-vm-*` holding this same label
  (run 40141219586). Both jobs now carry `runner-tools.sh ensure gh`, which provides the tool or
  fails NAMING it — so the tool gap is closed by that step, and the pin is defence in depth, not the
  mitigation of it. Its in-file comment also stated the
  invariant as current ("a version-pinned label no self-hosted runner claims") and was corrected in
  the same change.

- `.github/workflows/python-ci.yml` (`test-record-postgres`) — pinned on a **fifth** reason:
  **artifact determinism — not egress, quota, topology or the runner tool contract.** The job's
  PostgreSQL **client major** is part of the drill's artifact contract: the D8 archive is dumped by
  whatever `pg_dump` PATH resolves, and that major must equal the
  `pgvector/pgvector:pg16` servers' (#12051). MEASURED 2026-11-12: `ubuntu-latest` had moved to
  `ubuntu-26.04`, whose archive ships only `postgresql-client-18`, so the pin's install died with an
  opaque `E: Unable to locate package` (exit 100) before a single test ran. The job now names 24.04 and
  installs the client from PGDG (`16.15-1.pgdg24.04+2` measured on noble), and asserts that
  apt.postgresql.org LISTS this major — because `apt-get update` only WARNS (exit 0) when a repo cannot
  be fetched, so without that origin check an egress failure would quietly fall back to the image's
  archive. ⚠️ It proves apt KNOWS apt.postgresql.org and carries the major — not that this run
  FETCHED that index (a failed fetch keeps the previous lists), and not that PGDG's build is the one
  installed: on a release whose own archive carries a higher revision of the same major, apt takes the
  archive's build — a valid state, since the contract is the major (held by the in-step assertion). ⛔ It does NOT fail closed on a release that is not the one the label names: MEASURED, the step exits 0 on `ubuntu-26.04` (`16.15-1.pgdg26.04+2`), because PGDG publishes PG16 for every supported release, so a supported box simply RUNS (that is the fix).
  What still fails closed with a NAMED `::error::` is AMONG: a key fetch that fails (egress/DNS/503, or
  no `curl`), an `/etc/os-release` that cannot be READ or carries no codename (two states, two
  messages — the SOURCE itself is guarded, because `.` on a box without the file aborts with bash's
  own text and no `::error::`), a release PGDG does not publish (a HARD `apt-get update` failure), an
  index that never loaded (a SOFT failure, which the update's own exit status cannot see — the ORIGIN
  check catches it), and a suite that resolves without this major — the `=on` routing drift that can
  put an unexpected box here is #10289.

  The step also undoes its own apt configuration: it writes its OWN files —
  `/etc/apt/sources.list.d/tortoise-12051-pgdg.list` and `/etc/apt/keyrings/tortoise-12051-pgdg.asc` — and an
  `EXIT` trap removes exactly those plus the `mktemp`'d key file. ⚠️ STEP-PRIVATE ON PURPOSE: keying removal
  on "did it pre-exist" inverted it (an operator `pgdg.list` lost its key). ⚠️ TWO LIMITS, because the trap is
  not a restore: it removes apt CONFIGURATION only, so the installed `postgresql-client-16` and its dependency
  closure STAY on the box, and a later job keeps a pg16 client available; and a box that ALREADY configures
  PGDG is reused, not duplicated (a second stanza with a different `Signed-By` makes apt refuse the whole
  list). That stanza is TRUSTED AS-IS: an unreadable `Signed-By` reds the `apt-get update` guard, NOT the
  ORIGIN check, and nothing self-heals — the box stays red until repaired. The trap exists because the job is
  POOL-ELIGIBLE: a leftover sources file changes apt resolution for every later job on the box.

These are **accepted costs of the temporary mitigation while engaged, stated as costs**, and all ten
revert with it — re-measured 2026-12-16 the live pool carries `ubuntu-24.04` on **0 of 19** runners. If
the mitigation becomes permanent, the scoping fix is to put the starved required legs on a label the pool
answers and leave `mirror-images` / `workflow-lint` / the four observers / `finding-provenance` / `test-record-postgres` on one only hosted answers.

**The escape hatch, and the proof it works.** `ubuntu-24.04` is an **OS fact**, not a fallback label:
`CI_RUNNER_OS_LABEL=on` (or `=auto`, which derives it from `/etc/os-release`) rides it on every label
arm, so `--fallback off` cannot drop it. The 8-hour-stuck gate **dispatched within a minute** of the
label being added, on `pi-runner-cmux-x64-6`, and completed in 6 s.

**Verify it — do not assume it.** `tools/install-ci-runner-x64.sh --status` now ends with a
`label-coverage` block: it reads every `runs-on:` label out of the workflows and prints
`<label> = <n> of <m> online runner(s)` — `m` being the ONLINE runners that COULD answer it (the
x64 pool for a bare `ubuntu-<version>`, the arm64 pool for an `-arm` spelling, the whole pool
otherwise), so a two-architecture pool is not misread as erosion. When `0 < n < m` the line also
prints `⚠️ PARTIAL`. ⛔ **An OFFLINE runner is not an answer** — GitHub defines it as "not connected
to GitHub", so it cannot be handed a job — so offline carriers are excluded from BOTH sides of the
ratio and printed as context instead (``Offline, so NOT counted as an answer: K runner(s) in the pool
are not `online`, J of them carrying <label>``). Without that split, 7 carriers all offline
printed `7 of 7` and exited 0 under `CI_RUNNER_OS_LABEL=on`: the incident this block exists to
surface, reported green.

⛔ **On THIS tree that read refuses — `exit 4`, and ZERO `<label> = <n> of <m>` rows — and that is
the instrument working, not a broken check.** The no-verdict arms run BEFORE any per-label verdict,
so `.github/workflows/python-ci.yml:727`'s `runs-on: ${{ fromJSON(matrix.runner) }}` (#10186 — the
selector emits the per-row label array) makes the whole block no-verdict here: it prints
`⛔ label-coverage could not read 1 runs-on: block(s) as a STATIC label set`, then exits `4`. The
inventory above is therefore a HAND measurement, never this read's transcript, and a `--status && …`
gate on this tree stops at that refusal rather than reporting coverage. Teaching the extractor to
resolve the expression is not a parser fix: the label array is computed by
`tools/ci_selection.py::fast_matrix_include`, not written in the workflow, so resolving it would mean
executing the selector inside the instrument. The two reads that still answer — neither of them a
read of workflow syntax:

- **the refused job's label set** — the selector's default routing (`hosted-only`) gives every row
  `["ubuntu-latest"]`; the opt-in `pool-split` also alternates `["self-hosted", "self-hosted-x64"]`
  in. Either way that job sits inside the `ubuntu-latest` class, so the refusal leaves no class
  unmeasured;
- **who answers a label** — the pool-side read the block itself makes,
  `gh api --paginate repos/daniel-ospina/tortoise/actions/runners`, which reads the pool and is
  unaffected by how a workflow spells its `runs-on:`.

Re-run the block on a tree whose `runs-on:` values are all static (or after #10186's `fromJSON` row
is reverted) to get the `<label> = <n> of <m>` rows back.

The EXIT is decided per CLASS, not "any zero-answer label":

- a bare `ubuntu-<version>` with **no** answer is verdicted **only when this pool is asked to serve
  it** — the per-label line prints `⛔ <label> = 0 of <m> online self-hosted runner(s) answer it.` and the
  block-level remedy then prints `⛔ UNCOVERED label(s) above`, with exit `5` (a verdict, and it is
  bad). "Asked" is read from `CI_RUNNER_OS_LABEL` through the installer's own `resolve_os_label`, so
  `on` — and `auto` on a matching host — asks, while `off` (the shipped default, and `auto`
  declining) does not.
  ⛔ **THAT READ IS THIS SHELL'S INTENT, NOT THE POOL'S — so it can only ADD a verdict, never
  subtract one.** The bare `--status` this section tells you to verify with has the variable unset
  (⇒ `off`), and a shell variable cannot say what the last installer pass, the autoscaler timer, or
  a peer lane asked for. Two consequences, both of which this block now states instead of papering
  over:
  - **`n == 0` with the flag off cannot be NAMED.** It is consistent with BOTH "the #6897 pin
    applied correctly" (nothing to do) and "asked and gone" — the pool eroded to zero one fill at a
    time, which is the incident state. The block reports the measurement plus both readings, exit
    `0`. It used to assert the harmless one (`NOT the incident state`), which cleared exactly the
    erosion this block exists to surface — a fail-open in the blocking direction, in the default
    invocation. To get the verdict anyway, run `CI_RUNNER_OS_LABEL=on --status` (read-only).
  - **`n > 0` OUTVOTES THE FLAG.** A self-hosted runner's labels are explicitly assigned — GitHub's
    REST surface is *Add custom labels* / *Set custom labels* / *Remove all custom labels*, and
    registration labels come from `config.sh --labels`, so a runner never acquires one on its own.
    A measured carrier is therefore proof that SOME actor asked the pool to serve the label, and a
    shell variable cannot un-ask it;
- `ubuntu-latest` at zero is a **report** (exit `0`): while the gate is not routing here, a pool
  carrying no `ubuntu-latest` IS the healthy state;
- an `-arm` spelling, `macos-*` / `windows-*`, and a **custom** label at zero are reports (`0`) too —
  their hosted availability was never measured, so a zero there is not this block's verdict. A
  custom label that merely starts `ubuntu-<digits>` (`ubuntu-2204-tools`) is NOT the bare-version
  class: it is measured against the whole pool and reported, never verdicted. **The intent is also
  per LABEL, not per block:** `resolve_os_label` can only ever set `ubuntu-24.04`, so any OTHER bare
  pin (`ubuntu-22.04`) is a report even with the flag `on` — this script cannot apply it, and a red
  whose printed remedy cannot work is the false-red class this block refuses to create.

The remedy is class- AND intent-correct for the `⚠️ PARTIAL` arm too. A half-covered `ubuntu-24.04`
is "re-apply with `--repair-labels`" **only while the pool is asked to serve it**. With the flag off
the block does **not** prescribe either side: reaching that arm means it just MEASURED carriers, so
both readings fit — a leftover from an earlier `on` period (the revert removes it) or erosion while
the pool is still asked (re-apply). `--repair-labels` cannot settle it either, because the version
pin is a NAMED carve-out of its union and that carve-out is this flag's `off` state: run it with the
variable unset and it removes the pin from the **last** carriers, run it with `on` and it re-applies
them. The block says so out loud and leaves the choice to you.

**Settling which one it is.** The pool's recorded intent is the environment the *scheduled* pass
runs with, not your shell's: `grep -n CI_RUNNER_OS_LABEL /etc/systemd/system/runner-autoscale.service`
(the systemd path; `SYSTEMD_UNIT_DIR` if you installed elsewhere) or the `CI_RUNNER_OS_LABEL` key in
`$HOME/Library/LaunchAgents/*runner-autoscale*.plist` on macOS. That line is rendered by
`tools/install-runner-autoscale-schedule.sh` from the mode the fill leg will actually use, and it is
rendered **unconditionally** — a provisioner plays no part in whether it is recorded, because the
same variable also decides the ORPHANED re-registration on the REPAIR leg, which needs none. A unit
with no such line is a unit installed before that pin existed; re-run the schedule installer.

(The class is decided ONCE, in the same awk that computes the denominator, so the two cannot
disagree — they used to, and a zero-carrier custom label exited `5` claiming every PR was blocked.)
The read-nothing state is exit `4` and lives in the exit-code list below.

Run it from the repo root. A fresh
box, a re-provisioned pool, or a new workflow with a new `runs-on:` value all show up there instead
of as an unexplained all-PR block — and so does the erosion below, **before** the last carrier of a
label is replaced: `3 of 12 runners answer it` is the shape that reaches zero answers one fill at a
time with nothing red in between. One read is one `--paginate`d pool listing, so a pool larger than
`per_page` cannot read as uncovered.

**Adding capacity (the second half).** One runner instance = one concurrent job, so extra instances
are the only lever on throughput besides trimming the matrix. ⛔ **There is one path that ADDS a
runner, and it is the installer** — `runner_autoscale.py` calls it "the one registration path" and
refuses to improvise a second, divergent one. **Re-registering an EXISTING runner is a second path,
and it does not go through the installer:** `tools/runner_autoscale.py::register()` invokes
`config.sh --unattended … --labels <labels>` directly for every DEAD/ORPHANED re-registration. That
is exactly why its label derivation (`resolve_labels` / `_os_labels`) is pinned against the
installer's by `test_resolve_labels_matches_the_installer_on_every_os_label_arm`, and why neither
side may grow a labelling rule the other does not have — the drift already happened once here,
silently.

```bash
# on the box: ensure slots 1..N exist, carrying the label set the contract requires.
# ⛔ CI_RUNNER_OS_LABEL is the BOX's existing choice, not part of the command: unset means `off`,
# which is the #6897 pin intact. Export it only on a box that is already carrying the temporary
# mitigation — the autoscaler's timer pins whatever the box was installed with (see the FILL leg
# above), so a scheduled fill needs no help here.
tools/install-ci-runner-x64.sh --count <N>
```

⛔ **NEVER hand-write a `config.sh --labels …` registration.** The 2026-10-28 mitigation was applied
that way, and this section used to print it as a procedure; it breaks three of the statements this
document makes. It bypasses `--print-labels`' resolution and the `CI_RUNNER_OS_LABEL` validation, so
a typo or an extra label is accepted there and refused everywhere else; it claims `ubuntu-24.04` with
the flag **unset**, so no `--status` read can tell that runner apart from one an operator opted in;
and it writes `ubuntu-latest` in **permanently**, when the fallback label is the gate's to attach and
detach. That day is reproducible from this paragraph and is not a recipe for the next one. It is
stickier than it looks, too: a hand-written `ubuntu-latest` is a label GitHub has no record of
detaching for you, `--repair-labels` only ever ADDS (its two named carve-outs are the only removals
it performs), and a runner nobody re-registers keeps whatever it was given — so a mistake made there
outlives every pass that is supposed to correct it. `_preserve_labels` is the one path that re-derives
a set, and it DROPS the whole `ubuntu-<version>` class on the way through.

⛔ **If a runner directory is ever copied by hand** (the shape the dismissed recipe used),
`.runner_migrated` counts as "already configured": a copied directory that keeps it (or `.runner`)
makes `config.sh` refuse with *"Cannot configure the runner because it is already configured"*.
Remove `.runner`, `.runner_migrated`, `.credentials`, `.credentials_rsaparams`, `.service`, `.env`,
`.path`, `_work` and `_diag` — not just `.runner`.

⛔ **Never start the same registration twice.** A `nohup`'d `run.sh` plus the systemd unit means two
listeners polling under one name: they steal each other's jobs and one exits mid-job. After
installing the unit, confirm **one** `Runner.Listener` per directory and kill the other.

## What is installed

| | |
| --- | --- |
| Runner names | `pi-runner-x64-1`, `pi-runner-x64-2` |
| Labels | `self-hosted`, `Linux`, `X64` (host-derived) + `self-hosted-x64` (custom, this arch's own) + `ubuntu-latest` while the fallback is engaged + `ubuntu-24.04` **only** when an operator opts in with `CI_RUNNER_OS_LABEL=on\|auto` (default `off`; measured 2026-12-16 **0 of 19** live runners carry it, so the pool is NOT opted in) |
| Directories | `/opt/gh-runner-x64` (instance 1), `/opt/gh-runner-x64-2` (instance 2) |
| Service units | `actions.runner.daniel-ospina-tortoise.pi-runner-x64-<N>.service` (system mode, **enabled**) |
| Version | pinned to the pool's `2.337.0`, tarball sha256 pinned in the installer |
| Concurrency | one job per runner instance (that is how the Actions agent works) |

## Sizing — why 2, not 1 and not 4

Measured on a real job on this box (2026-10-22, `legal-e2e`, job `119852676052`): a single
`python` process saturates one core (99.3%) with `apt` at 46% alongside, i.e. **~1.0–1.5 cores
per concurrent job**, plus the per-job docker/FalkorDB it starts. Measured at install time:
8 vCPU, load 0.30–1.78, 85–94% idle, 74–80 GB free, ~9 GB memory available.

| count | cores for CI | cores left for agent lanes (8 total) | verdict |
| --- | --- | --- | --- |
| 1 | ~1.5 | ~6.5 | works, leaves measured headroom unused while 120+ runs queue |
| **2** | **~3** | **~5** | **chosen** — doubles local capacity, keeps a wide margin for the lanes |
| 4 | ~6 | ~2 | refused by the installer's guard: would starve the lanes |

The installer encodes this as a **capacity guard** on CPU — `CORES_PER_RUNNER=2` +
`CORES_RESERVED_FOR_AGENT_LANES=2`, checked after fork headroom and disk in the harness's own
order. On this box `--count 4` refuses with *"4 runners need 4x2 cores + 2 reserved for agent
lanes = 10, this box has 8"*. This is a bound on **this box's CPU**, not a cap on the agent
lanes — no lane limit is set anywhere.

The CPU guard is a capacity bound; **the memory leg is not** — it reads `MemAvailable`
(`/proc/meminfo`), so it IS a live-load reading and it can refuse on a busy box (measured
2026-10-22: 6G available refused `--count 2`, which needs 8G). That is deliberate fail-closed —
two runners starting into 6G would OOM-kill the lanes' FalkorDB — but state it for what it is: of
the four legs (forks, disk, cpu, memory), memory is the one whose reading moves with load. Every
sizing unit is env-overridable (`CI_RUNNER_{CORES_PER_RUNNER,CORES_RESERVED,DISK_PER_RUNNER_GB,
DISK_RESERVE_GB,MEM_PER_RUNNER_GB,MEM_RESERVE_GB,FORKS_PER_RUNNER}`) so a bound can
be exercised on its own; such a value that is present and unparseable is refused as a usage
error (exit 1), never coerced to zero. The three HOST readings (`CI_RUNNER_FORK_CAP`,
`CI_RUNNER_NCPU`, `CI_RUNNER_MEM_AVAILABLE_GB` — seams for `ulimit -u`, the core count and
`MemAvailable`) are read, not sized; an unparseable one is a GUARD refusal (exit 2), like an unreadable bound.

## Recreate from scratch / after a reboot

The runner is a **systemd service**, enabled at install, so a reboot needs no human step.
Verify only:

```bash
systemctl is-enabled actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service   # enabled
systemctl is-active  actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service   # active
tools/install-ci-runner-x64.sh --status                                              # + the repo-side view
```

If a runner is gone (box rebuilt, disk lost, runner deleted), re-create it — this is the whole
procedure, and it is idempotent: an already-configured dir is reused, and the systemd unit is
re-INSTALLED only when `/etc/systemd/system/<unit>` is absent (`svc.sh install` runs
conditionally), then STARTED. Re-running therefore recovers a stopped service and a missing unit;
it does not call `systemctl enable` — the enable happened at the original install, and a unit that
was explicitly disabled by hand stays disabled until someone enables it):

```bash
tools/install-ci-runner-x64.sh --count 2            # what was run here
# → fallback: ENGAGED on the ARM64 pool now → labels=self-hosted-x64,ubuntu-latest
tools/install-ci-runner-x64.sh --count 2 --dry-run  # plan + headroom arithmetic only
```

On the day this was recorded the gate was in fallback mode (all five ARM64 runners carried
`ubuntu-latest`), so the new runners were registered with it too — which is why they took jobs
within twenty seconds. That is a **state read, not a default**: with GitHub-hosted healthy the
same command registers `self-hosted-x64` only, and the gate attaches the fallback label when it
falls back.

- `--count N` → `tools/install-ci-runner-x64.sh:1871` (the scale loop) · the two mode blocks the
  paragraphs below cite: `install` `:1611` (arch refusal dies at `:1616`) and `uninstall` `:1670` ·
  guards at `:1611-1667` (forks `:1619`, disk `:1639`, cpu/memory `:1646`) · sha256 pin +
  registration at `:1879-1892` (verify `:1882`, token `:1885`, one argv `:1890`,
  `config.sh` `:1892`; the run at `:1874` is the dry-run echo) · systemd install/start at `:1941-1955` · label
  resolution at `:598-699` (`fallback_engaged` `:602`, `resolve_os_label` `:630`, `resolve_labels`
  `:662`, whose body ends at its `}` on `:699`) · the union's label algebra at `:701-741` and the
  repair that uses it, `repair` `:1380` · the label-coverage block `:783-1358` (its header `say` at
  `:783`, its three no-verdict arms at `:1123`, `:1131` and `:1140`, the uncovered verdict at `:1358`)
  and the `--status` block that contains it `:753-1360` · `--print-labels` `:1584`.
- `--count` is validated ONCE, before the mode dispatch, for EVERY mode (`:281`): a `--count 0
  --uninstall` is a usage error (exit 1), not a silent no-op that reports success having deregistered
  nothing. `CI_RUNNER_OS_LABEL` is validated in the same place (:625-628), so a typo is refused in
  `--status` and `--uninstall` too — not only in the three modes that resolve labels.
- **`--repair-labels` UNIONS — it can ADD a label, and the ONLY labels it removes are the two named
  carve-outs below; never `ubuntu-latest` or a custom label a workflow targets** (:1380-1573). The
  absolute form of that sentence was wrong one bullet later — `test-slow` and `workflow-lint` name
  the version pin, and the version-pin carve-out removes it — so the carve-outs are named here as the
  removals they are. It reads the runner's CURRENT labels and PUTs `current ∪ computed`, because the old
  body was the computed set alone, i.e. a REPLACE: with the ARM64 pool stripped of `ubuntu-latest`
  (#6897) `--fallback auto` computes `self-hosted-x64` alone, so a repair removed the label the
  REQUIRED `python-ci-gate` aggregate is pinned to and the run sat `pending` with ZERO materialised
  jobs — no red, no green, every PR blocked (measured 2026-10-27: runs 40898791192 / 40901844458,
  `jobs=0`; a hand-restored label was gone within ~25 minutes, twice). Only the host-derived labels
  GitHub owns (`self-hosted`, `Linux`/`macOS`/`Windows`, `X64`/`ARM64`/`ARM` — refused by the API with
  HTTP 422) are left out of the body, and the before/after sets plus the derived `removed=[…]` list
  are printed BEFORE the PUT, so a removal would be visible in the output instead of inferred from a
  queue that never moves. An unreadable current label set is a REFUSAL (:1405) — never "use
  the computed set", which is the same strip through a different door — but it refuses THAT RUNNER,
  not the batch: it reports exit 3 and continues, because with `--count 2` an earlier runner's PUT
  may already have succeeded and exit 2 promises "nothing was changed" (`:123-155`). The same holds
  for the loop's illegal-label and empty-union guards.
  ⛔ **OVERRIDES:** `PUT …/runners/<id>/labels` is GitHub's **Set custom labels** verb, whose own
  description is "Remove all previous custom labels and set the new custom labels" — a REPLACE of
  the runner's custom set, and exactly what `resolve_labels` alone computed here. A repair PUTs
  `current ∪ computed` instead, because a replace cannot tell "this label is not wanted" from "a
  workflow targets it": it stripped `ubuntu-latest` from the only pool answering the REQUIRED
  `python-ci-gate` aggregate (runs 40898791192 / 40901844458 — `jobs=0`, every PR blocked). The only
  removals left are the two named carve-outs below, and both are PRINTED.
  ⛔ **`relabelled …` IS A CLAIM ABOUT THE SERVER, NOT ABOUT THE PUT'S EXIT STATUS** (:1552): the
  Set verb's own 200 carries the runner's resulting label set, and every label the repair asked for
  must be in it. A pool has already reported `set_labels ok=16 fail=0` for a label that was never
  attached (#6897), so a write that is accepted but not reflected is exit 3 with the returned set in
  the warning — never a `relabelled` line over a state nobody looked at.
  ⛔ **`--repair-labels --fallback off` is REFUSED (exit 2, before any read or PUT)** (:1387-1389):
  a union cannot DETACH `ubuntu-latest`, so that invocation used to be accepted, print `removed=[]`,
  say `relabelled …` and exit 0 while the label it was asked to remove stayed attached. Detaching is
  the gate's writer; by hand it is `DELETE repos/<repo>/actions/runners/<id>/labels/ubuntu-latest`.
- **⚠️ TWO NAMED CARVE-OUTS from that union, and neither is the fallback label** (:725-741).
  `foreign-arch` is ALWAYS dropped; the version pin only where **this run's resolution** claims it —
  `CI_RUNNER_OS_LABEL=on`, or `auto` on a host whose `/etc/os-release` reports the pinned release —
  so in the claiming state **the one spelling this box may claim (`ubuntu-24.04`) joins the union and
  the rest of the family stays dropped** (printed `version-pinned, kept=[…]`, see sub-bullet 1). Under
  `off`/unset **and** under an `auto` that DECLINED on this host, the whole class is dropped. The
  reader is the RESOLUTION (`$OS_LABELS`), never the flag's spelling: reading the spelling let a
  declining `auto` print `auto DECLINED … not claimed` and then keep and re-PUT the pin, which a
  union makes permanent, while `--status` (same script, same flag) reported the pool as not asked
  (#10275). Both classes are PRINTED, never silently skipped — keeping either makes a false PASS
  permanent — and
  `_preserve_labels` drops both on re-registration, reading NO flag. The WRITERS that can put the
  class back are the repair above and `tools/install-ci-runner-x64.sh::resolve_os_label` (`:630`) on
  the install side. ⛔ WHICH STATE A BOX IS IN CANNOT BE READ OFF THIS PAGE — the flag is an
  environment value on the box, so `systemctl show -p Environment runner-autoscale.service` (or just
  `env`) is the measurement, and the LIVE label set is read back with
  `gh api …/actions/runners`, never off this page.
  1. **`ubuntu-<version>`** (`ubuntu-24.04`, `ubuntu-22.04-arm`, …): the label a leg pins to ESCAPE
     this pool. Preserving it would un-pin `test-slow` / `workflow-lint` / `finding-provenance` /
     `mirror-images` onto a bare box whose `PATH` lacks their tools — the measured 2026-10-24
     failures (exit 127, `gh: command not found`). `ubuntu-latest` is NOT in the class (no version)
     and is always kept, as is a custom label that merely starts `ubuntu-<digits>` (the boundary
     case is `ubuntu-2204-tools`).
     ⛔ **THIS CARVE-OUT IS THE FLAG'S RESOLVED STATE, NOT AN UNCONDITIONAL DROP.** It drops the pin
     where **this run's resolution** claimed nothing — `CI_RUNNER_OS_LABEL` `off`/unset, **or** `auto`
     on a host whose `/etc/os-release` does not report the pinned release (the decline
     `resolve_os_label` prints as `os-label: auto DECLINED …`) — and KEEPS it where the resolution
     claims it (`on`, or `auto` on a matching host), printed `version-pinned, kept=[…]`. The repair
     reads `$OS_LABELS`, the value `resolve_labels` computed in the same run; reading the FLAG
     SPELLING instead made a declining `auto` keep and re-PUT a claim the box had just declined, and
     a union made it permanent (#10275). Export `CI_RUNNER_OS_LABEL=on` to keep the pin; the removal
     is printed as `version-pinned, not kept=[…]` / `removed=[…]` before the PUT, and the `removed=`
     line prints the resolution (`resolved claim=none` / `resolved claim=ubuntu-24.04`) that decided
     it. An unrecognised value never reaches this carve-out at all — the flag is validated once,
     before the mode dispatch.
     ⛔ **AND THE KEEP IS NARROWED TO THE LABEL THIS BOX CAN CLAIM, NOT THE WHOLE CLASS.** A claiming
     resolution
     keeps `ubuntu-24.04` — the only spelling `resolve_os_label` can emit — and nothing else in the
     family: a label names an IMAGE, so a repair that kept `ubuntu-24.04-arm` would let an x86_64
     runner serve an ARM64 job and make a false PASS permanent (a repair UNIONS, so a kept pin
     survives until an explicit `off` repair). `ubuntu-22.04`, `ubuntu-24.04-arm` and every other
     version pin are printed on `version-pinned, not kept=[…]` / `removed=[…]` with a
     `NOT KEPT: '<label>' …` line naming the reason — the same class `_preserve_labels` drops on
     re-registration, on every arch.
  2. **A foreign arch marker** (`self-hosted-*` other than `self-hosted-x64`): the pre-#2327 stamp
     this repair is supposed to HEAL. Keeping `self-hosted-arm64` on an x86 box makes an
     arch-specific job routable to it and produces a wrong artifact.
     ⛔ **AND THE KEEP-HALF IS ARCH-AWARE, which is what stops the union re-creating #6897's own
     defect.** A repair may run from any host against any install; if the runner's READ-ONLY host
     label says `ARM64`/`ARM` it is refused (exit 3, nothing written) instead of being PUT
     `self-hosted-x64` and KEPT on `ubuntu-latest` — that keep is exactly the measured false red (an
     arm64 box wins an `ubuntu-latest` job and dies in "Set up job", one shard per run). The
     host-derived label is the one witness a caller cannot talk the script out of.
- **`--status` answers "who answers this `runs-on:` label"** (:783-1358): per label the workflows
  name, it counts the ONLINE self-hosted runners that CAN answer it (the sub-pool for that label's
  architecture, so a two-arch pool is not misread as erosion), prints `N of M online runner(s)` —
  and only ONLINE carriers count, with the offline ones printed as context — and reports
  any label with no self-hosted answer. A label nobody answers does not fail — it does not run: the
  run stays `pending` with zero jobs forever, so the queue has to be READ. The label set is parsed
  from BOTH `.github/workflows/*.yml` and `*.yaml`, in every documented `runs-on:` form (a scalar, a
  flow array in either quoting, a block sequence, and a `group:`/`labels:` mapping — a runner GROUP
  is consumed, never counted as a label), and a `runs-on:` it cannot read as a STATIC label set is
  refused (`:1131`), never cleared: a partial read is not a coverage verdict. It reads nothing at all
  → `:1123`; it parses the files but finds no label to check → `:1140`. All three are exit **4**.
  ⛔ **`0` is not a verdict on its own.** A zero answer is the incident ONLY when this pool is ASKED
  to serve that label — read from `CI_RUNNER_OS_LABEL` in the invoking shell, which is why the
  intent read can only ADD a verdict, never subtract one: `n > 0` (a measured carrier) outvotes a
  shell, because a runner's labels are explicitly assigned, and the intent is per LABEL
  (`resolve_os_label` can only ever set `ubuntu-24.04`, so another bare pin is a report even under
  `on`). Under the shipped default (`off`) a zero-answer `ubuntu-24.04` exits **0** and prints BOTH
  readings — #6897's pin applied correctly, or erosion to zero — because one shell cannot tell them
  apart; `ubuntu-latest` at zero is likewise a report (that is the healthy state). `0 < n < M` is
  `⚠️ PARTIAL`, and its remedy is class-correct: only the bare pin is re-applied by this script.
  Exit **5** when the pool IS asked for a required label and answers with none (:1358).
- **`--uninstall` deletes only what it can PROVE is a runner install, and only after its unit is
  gone** (`:1669-1796`; the proof is `is_runner_install` at `:594`, which accepts `.runner` or  `bin/Runner.Listener` — a lone `config.sh` is NOT proof): one of those must exist in the directory, every target is validated BEFORE the first
  deletion, and every removal token is minted BEFORE the first deletion — so a refusal in any of
  those phases leaves every directory untouched, never a half-uninstalled set. `CI_RUNNER_BASE` is
  operator input, so "a directory exists at this path" is not evidence of a runner — the earlier
  gate was exactly that, and `CI_RUNNER_BASE=/opt --uninstall` would have run `sudo rm -rf /opt`.
  A validation refusal is exit 2 and nothing is removed. A target whose systemd unit cannot be
  removed (`svc.sh uninstall` fails while the unit is still installed, or the unit is installed and
  the directory has no `svc.sh`), **or whose `config.sh remove` fails**, is **left intact,
  registration and all**, and reported (exit 3): the unit would otherwise survive pointing at a
  deleted working directory, and a still-registered runner would lose the only local record that a
  retry — and `--status` — can read, so `--uninstall` reported a clean removal while exiting 0.
- **Exit codes** (`:123-155`; `--help` prints the same block): `0` ok · `1` usage · `2` guard
  refused — headroom, arch, an undecidable fallback, an explicit `--repair-labels --fallback off`
  (the repair only unions, so it cannot detach the fallback label), or an uninstall target that is
  not provably a runner, with nothing downloaded or registered,
  so re-run with a smaller `--count` · `3`
  operation failed — download, sha256 verify, extract, token mint, `config.sh`, `svc.sh` (including
  a unit removal that failed, whose target directory is then left intact, or a deregistration that
  failed, likewise left intact), a tool missing from PATH, a failed remote read, **or a per-runner
  refusal inside the repair loop** (an unreadable label set, an illegal label, an empty union): that
  runner is skipped and the rest of the batch still runs, so the code cannot be 2 · `4`
  label-coverage could not read the workflows, so it has no verdict — no
  `.github/workflows/*.yml|*.yaml` where `--status` was run, workflows that name no
  single-label `runs-on:` at all, or a `runs-on:` whose labels are not a static label set (a
  `${{ … }}` expression in the value OR in any single member of a list, an unquoted spelling this
  parser cannot carry as one label, a block-scalar indicator). Nothing was read, so nothing was
  cleared — and on a partial read the block prints NO per-label verdict and NO remedy, because a `4`
  that follows a `⛔ UNCOVERED` line contradicts itself: re-run `--status` from the directory holding
  `.github/workflows`, because an empty read is not a coverage verdict — and neither is a PARTIAL
  one · `5` label-coverage WAS read and found a required label that **this pool is asked to serve**
  with no self-hosted answer — the erosion state: the operator opted in (`CI_RUNNER_OS_LABEL=on`,
  or `auto` resolving to this host), so the mitigation is silently absent. A zero-answer label the
  pool is **not** asked to serve (`off`, the shipped default, or `auto` declining) is a report, not
  a verdict: that is either #6897's pin applied correctly OR erosion to zero, which one shell cannot
  tell apart, so it reports both. **`0` does not mean "covered":** `0` is what a report with no ⛔
  line exits with, and a `0`-runner label the pool IS asked to serve is the `5` case, not a clean
  bill of health. Nothing in the tree keys on `--status`'s status today, so this is a signal for an
  operator or a future `--status && …` guard, not a change any caller currently reads.
- `--print-labels` answers BEFORE the arch and headroom guards, so the label invariant is
  checkable on any host (including the Apple-Silicon dev box and the ARM64 pool runners); the
  arch refusal still governs every INSTALL — and only an install (`:1611`, the `MODE = install`
  block; the refusal itself dies at `:1616`). `--status`, `--repair-labels` and `--print-labels` are
  **not** gated by the host's architecture: they reach only `gh`, download nothing and run no local
  binary, so a runner can be inspected or relabelled from any host.

  ⚠️ **`--uninstall` is only HALF arch-free, and that matters when decommissioning.** The arch guard
  does not refuse it, but the deregistration step is `./config.sh remove`, and the runner package's
  own `config.sh` execs the listener for that verb — `./bin/Runner.Listener "$@"` — and that binary
  is the x64 ELF the tarball extracts into the runner directory. On a foreign arch the exec fails
  ("Exec format error"), the unit has already been removed (deliberately, first), and the runner
  stays REGISTERED: the box is left half-decommissioned, and the failure is reported as exit 3 with
  the captured `config.sh` output in the warning. So to remove a runner from a non-x86_64 host: let
  it remove the unit, then deregister from an x86_64 host or delete the runner through the API.
  (Measured on an unpacked `actions-runner-linux-x64` tarball, whose `config.sh:76-81` is that exec;
  the version is a measurement detail, and the installed file is `$RUNNER_BASE/config.sh`.) (The
  guard used to sit above the uninstall block too, which refused decommissioning on exactly the
  ARM64 hosts the fallback pool runs on; `CI_RUNNER_ARCH` remains the seam if a host's arch must be
  asserted by hand.)
- `--fallback auto|on|off` decides whether `ubuntu-latest` is attached (auto follows the ARM64
  pool). `--print-labels` answers "which labels would a runner get" without touching a guard,
  token or the network — that is the seam the label invariant is tested through. `--repair-labels`
  re-applies the label set to already-registered runners: the repair for residual 1, needing no
  re-download and no re-registration. It is also **the restore verb for the OS label** — if
  `ubuntu-24.04` is missing from an already-registered runner (turned off, dropped by a fresh
  install, or removed by hand), `CI_RUNNER_OS_LABEL=on tools/install-ci-runner-x64.sh
  --repair-labels` puts it back on every runner in `CI_RUNNER_BASE`, and
  `CI_RUNNER_OS_LABEL=off … --repair-labels` takes it away again — both without re-downloading or
  re-registering anything.
- Requires: `gh` authenticated with admin on the repo (mints the registration and removal tokens),
  `curl`/`tar`/`sha256sum` for the pinned tarball, `sudo` for the system units — and `gh`, `unzip`
  and `docker` **on the runner's own PATH**, because the lane jobs need them (#9018: a pool runner
  missing them fails with exit 2, a false red rather than a queue delay). The installer warns
  about a missing job tool instead of silently installing a runner that will redden CI.
- Removing: `tools/install-ci-runner-x64.sh --uninstall --count 2` (deregisters, then deletes
  the dirs; `--dry-run` first).

## Verify it is actually serving

```bash
gh api repos/daniel-ospina/tortoise/actions/runners \
  --jq '.runners[]|select(.name|startswith("pi-runner-x64"))|{name,status,busy,labels:[.labels[].name]}'
```

A queued job proves nothing on its own — the artifact is the **job detail naming the runner**:

```bash
gh api "repos/daniel-ospina/tortoise/actions/runs/<RUN>/jobs?per_page=100&filter=all" \
  --jq '.jobs[]|select(.runner_name|test("x64"))|[.id,.name,.status,.conclusion,.runner_name]|@tsv'
```

Recorded on 2026-10-22 (queue: 75 tortoise + 48 agent-infra runs waiting, 5/5 ARM64 runners busy):

| run | job | job id | result | runner |
| --- | --- | --- | --- | --- |
| 39787188701 | `test-isolation` | 119853473239 | success | `pi-runner-x64-1` |
| 39787188701 | `license-surface` | 119853473352 | success | `pi-runner-x64-1` |
| 39787791937 | `sigpipe-guard` | 119855408820 | success | `pi-runner-x64-1` |
| 39786848662 | `legal-e2e` | 119852676052 | success | `pi-runner-x64-1` |
| 39786088684 | `test (c)` | 119851988988 | success | `pi-runner-x64-2` |

## The pool's own identity and the unit sandbox (#15267 B)

Until #15267 the pool ran its jobs as **whatever login account ran the installer**
(`svc.sh install "${GITHUB_ACTOR:-cmux}"`) — the same account that holds this box's fleet
checkouts, credentials and agent state. `--user` (default `ci-runner`) changes that, and the unit
gains the sandbox keys that make the identity mean something.

```bash
# the plan: prints the resolved service user, and creates NOTHING
tools/install-ci-runner-x64.sh --count 1 --dry-run

# the install: creates the account if absent, hands it the runner dir, installs the unit FOR IT
tools/install-ci-runner-x64.sh --count 1 --user ci-runner

# the proof: systemd's own record of which account is serving — not what the last plan intended
tools/install-ci-runner-x64.sh --status    # `… user=ci-runner` beside each unit
systemctl show -p User --value actions.runner.daniel-ospina-tortoise.pi-runner-x64-1.service
```

What the unit carries, and what each part buys:

| Part | What it does | What it does NOT do |
| --- | --- | --- |
| `svc.sh install ci-runner` + `chown -R` | jobs run as the dedicated account, which owns only its own runner dir | it is not a container: the account still shares the kernel, network and `/tmp`-adjacent state |
| `_work` at mode 0700 | a job's checkout is writable by the service user and nobody else | it does not clear the checkout between jobs on its own (that is `ExecStartPre`) |
| `ProtectHome=yes`, `ProtectSystem=strict` | `/home`, `/root`, `/run/user` and `/usr`, `/boot`, `/etc` are out of reach; `ReadWritePaths=<runner dir> /tmp` is the only write surface | a path under a home dir as `CI_RUNNER_BASE` is REFUSED (exit 2) — the unit could not start |
| `NoNewPrivileges`, `RestrictSUIDSGID`, `RestrictRealtime`, `ProtectKernel*`, `ProtectControlGroups`, `PrivateTmp`, `RemoveIPC`, `LockPersonality` | no setuid escalation, no RT starvation, no sysctl/module/cgroup access, a private `/tmp` | none of it survives a `docker` socket — see the residual below |
| `ExecStartPre=<runner dir>/_work` clear | a (re)start cannot inherit the previous job's checkout | `_actions` / `_tool` are deliberately KEPT: they are caches, and wiping them makes every start re-download |

### Staged rollout — one box, then the fleet

⛔ **This is an ops run, not a `git push`.** The installer changes nothing by landing; applying it to
18 boxes needs box access. Do it in this order, and write the revert down BEFORE step 2.

1. **Plan on one box.** `--dry-run` (above) — paste the printed `service user:` line and the unit
   plan into the PR/issue for the ops run. A dry run creates nothing, so this step is free.
2. **One runner only**, on a canary box: `--count 1 --user ci-runner`. Everything is per-instance, so
   instance 1 (only) gains the rewritten drop-in now; its identity still waits for step 3.
3. ⛔ **RE-POINT THE UNIT AND HAND IT THE DIRECTORY — the installer will NOT do either, and says so.** Every fleet box's unit
   already exists, and a re-run prints `WARNING: … already exists and its unit runs as '<old>',
   not 'ci-runner'`. That is deliberate: `runner_autoscale.py` calls this installer **on a
   schedule**, and a restart from a repair run would kill whatever job the runner is serving — and
   reassigning the directory on that pass would break the account the unit still runs as. So the
   migration is one explicit step, on a box you have decided to take out of service, and it carries
   **both** halves:

   ```bash
   cd /opt/gh-runner-x64                    # /opt/gh-runner-x64-<n> for instance n
   sudo ./svc.sh stop                       # this IS the maintenance window
   sudo ./svc.sh uninstall                  # removes the systemd unit; the REGISTRATION survives
   sudo ./svc.sh install ci-runner          # writes the unit with the new User=
   sudo chown -R ci-runner:ci-runner /opt/gh-runner-x64   # ownership follows the identity
   sudo chmod 700 /opt/gh-runner-x64/_work || true        # absent on a fresh box; ExecStartPre creates it
   sudo systemctl daemon-reload && sudo ./svc.sh start
   ```

4. **Prove it, on the artifact.** Three reads, all required:
   - `--status` shows `user=ci-runner` for THAT unit (systemd's record, not the plan);
   - a job actually **schedules to that runner and passes** — `gh api
     "repos/daniel-ospina/tortoise/actions/runs/<RUN>/jobs?per_page=100&filter=all"` and read
     `runner_name` (§*Verify it is actually serving*);
   - the runner is not in the wedged state below. **A runner that is ONLINE and IDLE and serves
     nothing reads exactly like a healthy idle one** — §*A runner can be ONLINE, IDLE and serve
     NOTHING — the wedged work dir*.
5. **The rest, one box at a time.** Re-run the same three reads per box. `--status` on each is
   cheap; a box that skipped step 4 is the one that will fail silently.

⚠️ **A fresh install takes step 3 automatically** — the installer runs `svc.sh install
"$SERVICE_USER"` when the unit is ABSENT (a rebuilt box), and only the already-installed case needs
the manual step above. The drop-in is written on every run either way; the `chown -R` and the
`_work` mode are applied **only** where the unit does not exist yet or already runs as
`$SERVICE_USER`. On a mismatched box those, and `User=`, are reported and left alone — assign
ownership on purpose as step 3, never on a scheduled pass.

**Revert (write it down before step 2).** The SAME TWO HALVES, reversed — re-pointing the
unit without handing the directory back leaves the old account unable to start it: the tree is
`ci-runner`-owned (`_work` at 0700) after the forward step, so the drop-in's own
`ExecStartPre` would fail as the old user and the unit would not start:

```bash
cd /opt/gh-runner-x64          # or /opt/gh-runner-x64-<n> for instance n
sudo ./svc.sh stop
sudo ./svc.sh uninstall
sudo ./svc.sh install <the-old-login-user>   # e.g. the account that ran the pre-#15267 install
sudo chown -R <the-old-login-user>:<the-old-login-user> /opt/gh-runner-x64   # ownership follows the identity
sudo systemctl daemon-reload && sudo ./svc.sh start
tools/install-ci-runner-x64.sh --status      # `user=<the-old-login-user>` AND a live unit
```

Re-running the installer with `--user <the-old-login-user> --allow-login-user` after that keeps the
script's own view consistent — it prints the partial-isolation warning, which is correct: that IS
what the old state was. The sandbox keys and the `ExecStartPre` clear stay in place either way; they
are independent of which account serves.

### Residual: `--ephemeral` is deliberately NOT implemented — the pool would drain to zero (#15267 B4)

A runner registered `--ephemeral` serves **one** job and then deregisters. Without something minting
replacements, that is not isolation — it is a countdown: 18 runners, 18 jobs, **zero capacity**, and
the failure mode reads as "the pool is up" right up until the last job. It is the exact
"damaged fleet" outcome this change exists to avoid, so it is not in this change.

Two designs, neither decided here (each is its own change):

- **Autoscaler-minted ephemerals** — `tools/runner_autoscale.py` already reconciles the pool size
  (`converge`, DEAD/ORPHANED re-registration); that loop would mint a fresh one-job registration per
  completion. Requires the autoscaler to be authoritative over registration, which it is not today.
- **A systemd re-registration loop** — a unit that runs `config.sh` with `--ephemeral`, and
  re-registers on exit. Simpler to reason about per box, but it puts a token-minting loop on every
  runner and has to survive the same start-limit bounds the drop-in sets.

Until one lands, **`_work` is cleared on every (re)start instead** (`ExecStartPre` above), which
covers the carry-over a job restart can cause — not the drive-by a long-lived runner allows.

### Residual: `docker` group membership is ROOT-EQUIVALENT, so the sandbox is partial for docker jobs (#15267 B2)

`JOB_TOOLS` expects `docker` on a pool box, and a container job is the normal case here. Membership
of the `docker` group grants the daemon socket, and **the socket can mount `/` and start a
privileged container** — so for any job that touches docker every key in the table above is
decorative. `NoNewPrivileges`, `ProtectSystem`, `ProtectHome` and the rest bound the *runner
process*; they do not bound a root container started on its behalf.

That is why the installer does **not** add the account to `docker` implicitly:

- `--allow-docker` is required to do it, is **off by default**, and prints a warning that says
  isolation is now PARTIAL. Use it on a box whose jobs need containers, knowing what it costs.
- ⛔ **Without `--allow-docker`, docker-requiring legs on that runner will FAIL** (`docker: command
  not found`, or a permission error on the socket) — a red job, not a silent skip. That is the
  honest trade and it is why the flag exists rather than a default.
- The real fix is a separate decision, with three known shapes: **rootless docker** (per-user
  daemon), **a per-job daemon** the runner starts and discards, or **keeping docker-requiring
  shards off the pool** entirely. None is implemented here; do not treat `--allow-docker` as the
  answer to it.

## Known residuals

The installer's invariants are pinned by `tests/test_ci_runner_x64_install.py` (registered in
`config/ci-surfaces.yml`'s `core` surface AND in `carve_out:`, which is the URI-unset leg it
belongs to). It drives the script as a subprocess in a hermetic env — a temp base dir, a stub
`gh`, no network — and every case runs on any host and any architecture; there is no skip path.

1. **A stamped runner now HEALS on the next gate tick — #2327 is FIXED; what remains is when the
   gate re-runs, and the manual re-sync.** The pre-#2327 gate rewrote the labels of *every* runner
   it could enumerate, which is what stamped `self-hosted-arm64` onto an x86 box and dropped
   `self-hosted-x64` — a false architecture claim a future arch-specific job could be routed into,
   with nothing in the API distinguishing it from an ARM64 box. `daniel-ospina/agent-infra#2327`
   landed as PR #2338 (gate commit `63b768f6d`, on `agent-infra` `main`): `managed_ids`
   (`scripts/ci_runner_gate.sh:187`) selects only runners carrying a pool marker, `labels_for`
   (`:214`) derives each body from THAT runner's own GitHub host label (`ARM64`/`X64`), and the
   legacy `self-hosted-arm64` stamp is deliberately NOT consulted — so an already-stamped x86
   runner is repaired rather than re-stamped. `ubuntu-latest` is the only label the gate owns and
   the only one it toggles (`fallback_on`/`fallback_off` `:291-292`).

   ⛔ **The trigger is still the next gate TICK, not the next transition, and that is the part that
   stays a risk.** The gate re-applies labels when `mode != want || prev != want` (`:381`), and
   `current_mode` (`:294`) counts *any* runner carrying `ubuntu-latest` as `local` — while these
   runners carry that label the gate cannot read `github`, so on a day GitHub-hosted is healthy it
   runs `fallback_off`, which post-#2327 strips `ubuntu-latest` from an x64 runner and emits
   `{self-hosted-x64}` (plus any custom label that runner already carried, which the gate never
   removes — `labels_for` `:220-235`). `tools/install-ci-runner-x64.sh --repair-labels` re-applies
   this arch's marker and, on an engaged pool, **adds** `ubuntu-latest` back — it is ADD-ONLY, so it
   cannot detach the label and `--repair-labels --fallback off` is REFUSED (exit 2, with the
   `DELETE …/labels/ubuntu-latest` call named in the refusal). Detaching is the gate's own writer
   below (`fallback_off`, agent-infra); the repair is the additive half.

   ⛔ **WHAT THE UNION DOES AND DOES NOT BUY, stated plainly so the next stall is not read as
   closed.** The repair hardening fixed the *manual* and *provisioner-adjacent* path only: a repair
   can no longer strip `ubuntu-latest`, and nothing else in this repo calls `--repair-labels`
   (`tools/runner_autoscale.py:1351` invokes the installer as `--count … --fallback auto`, never
   `--repair-labels`, and its own `_preserve_labels` already kept the label). It does NOT stop the
   remover above: the gate's `fallback_off` still strips `ubuntu-latest` from this pool on its next
   tick, from `scripts/ci_runner_gate.sh` in **agent-infra**, which is not in this checkout. So the
   label can still disappear within one tick after a hand repair — the gate-side removal is its own
   follow-up, tracked by open **#10237** — and re-measuring (`--status`, then `gh api …/runners`) is
   still the way to know.
2. **The pool is still the slower class for long legs.** These runners are not pinned off the
   fast matrix (`test (a)…(k)`), so a 28m watchdog leg can still be killed here if this box
   turns out slower than hosted under load. That is the #6897 measurement, unchanged — and while hosted
   is unavailable the version-pinned legs are exactly the ones this pool now has to serve, at that
   measured risk. The rest of the fast matrix is unaffected.
3. **`ubuntu-latest` remains ambiguous by design.** Any job asking for it can land on
   GitHub-hosted, an ARM64 runner, or one of these — that ambiguity is what the fallback is
   for, and why the legs that need a specific class are version-pinned.
4. **The OPT-IN split (`CI_SHARD_ROUTING=pool-split`) makes the pool a PIN on 9 of 19 required legs,
   and that exposure is deliberate but uncomfortable.** It is off as a DEFAULT and it is recorded in
   its own section, with an `OVERRIDES:` line (`→ The fast-matrix split is OPT-IN`). In one line:
   under `pool-split`, `test (b)`, `(d)`, `(f)`, `(h)`, `(j)`, `(l)`, `(n)`, `(p)` and `(r)` name `[self-hosted, self-hosted-x64]`,
   so a pool outage or a contended box holds those required checks **pending** rather than answering
   them from GitHub-hosted — the exact trade the "any POOL-ONLY label" rule refuses, taken
   deliberately for those nine rows and nowhere else. ⛔ Restored to hosted-only 2026-12-20: see the EOF record.
5. **Two housekeeping jobs are POOL-ONLY pins too (#13596).** `closes-coherence` and `redis-guard`
   now name `[self-hosted, self-hosted-x64]` — neither is a required context, and both carry their
   own `OVERRIDES:` record with the three failure modes and the idling measurement (`→ Residual: the
   two #13596 housekeeping pins`). The one difference that matters: `closes-coherence` has NO
   `paths:` filter, so a red there sits on every PR's tree, and the rail blocks on any red.

## The box's own choice: `CI_RUNNER_OS_LABEL`

One flag decides whether a box claims a version-pinned hosted label (`ubuntu-24.04`). **Both sides
now live in this tree and read the same three values.** The WRITERS: `resolve_os_label` in
`tools/install-ci-runner-x64.sh` (`:630`), reached from `resolve_labels` — so install, repair and
`--print-labels` all emit it, and `--status` calls it to READ the intent (it registers nothing) —
plus `runner_autoscale.py::_os_labels` for the ORPHANED re-registration path, and `tools/install-runner-autoscale-schedule.sh`, which renders the value into
the timer so a scheduled fill inherits the box's choice. The READER that decides the version-pin
carve-out is the `case` in the repair block. An unexported shell therefore still takes the `off` row
below — which is #6897's recorded revert, not a no-op. ⛔ WHICH ROW IS LIVE IS A MEASUREMENT, not a
fact this page holds (see *Re-measure, never assume*): a box whose unit carries `on` KEEPS the pin,
and `systemctl show -p Environment runner-autoscale.service` is what says which it is.

| `CI_RUNNER_OS_LABEL` | the box claims `ubuntu-24.04` | `--repair-labels` on a runner that carries it |
| --- | --- | --- |
| `off`, or unset | no — the pre-departure invariant | DROPS it, prints `version-pinned, not kept=[…]` |
| `on` | yes | KEEPS it — and ONLY it (`ubuntu-24.04-arm` etc. stay dropped) — prints `version-pinned, kept=[…]` |
| `auto` on a host whose `/etc/os-release` reports 24.04 | yes, derived | KEEPS it and only it (the box may claim one) |
| `auto` on ANY OTHER host (22.04, no `/etc/os-release`, non-Linux) | no — `os-label: auto DECLINED …` | DROPS it, prints `version-pinned, not kept=[…]` |
| anything else | REFUSED before any mode runs (exit 1) | — nothing is read, and nothing is PUT |

The repair row follows the **resolution**, not the flag's spelling: the pre-#10275 code read
`case "${CI_RUNNER_OS_LABEL:-off}" in on|auto)`, so a declining `auto` printed the DECLINED line and
then kept and re-PUT the pin — permanent, because a union only adds — while `--status` reported the
pool as not asked. The `removed=` line now prints the resolution (`resolved claim=none` /
`resolved claim=ubuntu-24.04`) beside the flag, so the log cannot disagree with `--status`.

- **Why the repair has to read it.** #6897's `OVERRIDES:` marker suspends the version-pin invariant
  and records the revert as `CI_RUNNER_OS_LABEL=off` **plus** `--repair-labels`. The repair honours
  that switch, and the honest consequence is that an UNSET flag IS `off` — which is what a hand-run
  command has, since the only WRITER is the SCHEDULE (`tools/install-runner-autoscale-schedule.sh`,
  which renders the value into the timer; a manual invocation inherits no such environment). So the
  next manual heal on the live pool — re-measured 2026-12-16: **0 of 19** runners carry
  `ubuntu-24.04` (9 online / 10 offline; previously 7 of 7 on 2026-10-29) — performs that revert unless the operator exports `CI_RUNNER_OS_LABEL=on` first. It is a PRINTED removal (`version-pinned, not kept=[…]`,
  `removed=[…]`, both before the PUT), never a silent one; and a repair that ignored the flag would
  make the recorded revert path unreachable instead.
- **What the UNION does with it.** `resolve_labels` appends `$OS_LABELS` on EVERY arm, after its
  `case` (`LABELS="$LABELS$OS_LABELS"` — the one append point), so where the resolution CLAIMED the
  pin (`on`, or `auto` on a matching host) the computed set CARRIES `ubuntu-24.04`: the repair
  therefore ADDS it to a runner that lacks it, not merely preserves an attached one. Under
  `off`/unset — and under an `auto` that declined on this host — the same carve-out removes it, and
  the repair does not re-assert an attached one. The `kept=` / `not kept=` lines say which half ran,
  the `removed=` line prints the resolution that decided it, and `--print-labels` prints the set
  before anything is PUT.
- **The one place this rests on the repair.** `tools/runner_autoscale.py::_preserve_labels` DROPS
  every `ubuntu-<version>`, including the bare spelling, so a runner RE-registered by the scheduled
  pass loses a pin it legitimately carried (`docs/ops/ci-runner-x64.md:25-26` is the invariant it
  restores). That is a NAMED residual, not an oversight: the function's docstring records it, and
  nothing there re-attaches the label — `--repair-labels` does. `--status`' `label-coverage` exit 5
  is what makes the gap visible instead of silent, and it is why a pin you meant to KEEP is removed
  with `CI_RUNNER_OS_LABEL=off --repair-labels`, never by a bare repair.
- **Re-measure, never assume.** The state is per-box and the fleet has moved twice in two days:
  `systemctl show -p Environment runner-autoscale.service` (the systemd path — an empty answer means
  the schedule was installed with the flag unset, i.e. the `off` row), then
  `gh api repos/<owner>/<repo>/actions/runners --jq '.runners[]|select(.name|startswith("pi-runner-x64"))|{name,labels:[.labels[].name]}'`.

## The fast-matrix split is OPT-IN (`CI_SHARD_ROUTING=pool-split`)

**Decision relay (PR #10186, 2026-10-30).** #6897's ruling is *use the compute capacity wherever
it is, throughput first*. An earlier cut of #10186 read that as *route 4 of 9 gated fast shards to
the pool by default* — which is an adoption over the `fallback-only` decision above, and not a
lane's to take. It was rejected on measurement, not on taste:

| run | what ran | result |
| --- | --- | --- |
| `40981781885` (`main`, plain `ubuntu-latest`) | pool won 5 of 9 legs by the fallback race | **5 of 5 pool legs killed**; 4 of 4 hosted legs passed in 10-12 m of a 20 m budget |
| `40986603502` (head `5a2ae6aa1`, split ON) | odd → `self-hosted-x64`, even/canary → `ubuntu-latest` | 3 of 4 pool legs failed — two on `redis ConnectionError 111 localhost:6384`, not on the budget; `test (i)` (**the canary**) was taken by `pi-runner-vm-5` (ARM64) and killed at 32 m 12 s |

So the split ships **available and off**: `tools/ci_selection.py::resolve_shard_routing()` is the one
decision point, `CI_SHARD_ROUTING=pool-split` opts in, and **unset / empty / `hosted-only` / any
other value resolves to hosted-only** — every fast row back on `ubuntu-latest`, exactly what main
does. A typo or a fork with no `vars` therefore fails SAFE, never onto the contended class.
`python-ci.yml`'s `test` job takes its class from `matrix.runner` only, so there is no second copy
of the mode to drift.

The lever is carried by **both emitter STEPS** on `python-ci.yml`'s `changes` job — `push-matrix`
(`--emit-push-matrix`, every event) and `split` (`--split`, tier-2 PRs, where its output OVERRIDES
the push matrix) — and by nothing else. Scoped to ONE step the variable is silently absent on the
other and the PR surface never splits (measured on head `3db8f7d78`, where only the push step
carried it); `tests/test_ci_selection.py::test_the_changes_job_carries_no_job_scope_env` DISCOVERS
the emitters from their `run:` commands and requires each to carry it, so a third cannot miss it.

⛔ **Not job scope, and that is a pin, not a preference.** An earlier cut of this lever sat on the
`changes` JOB; that job also owns both matrix emitters, and
`tests/test_ci_selection.py`'s job-scope rule refuses ANY `env:` key above them: one there can
hook the `python3` that computes the emitted matrix (`BASH_ENV`, a `PYTHONPATH` `sitecustomize.py`,
`LD_PRELOAD`, `PATH`), so a required leg drops out of the set the aggregate certifies. Measured at
head `3eaf43fda`, the job-scope form red
a REQUIRED fast shard (run `41002293616`, `test (e)`). `tests/test_ci_selection.py::test_the_changes_job_carries_no_job_scope_env`
now forbids the job-scope form, so "put it back on the job" is a red check, not a simplification.

### Residual: under `pool-split` the pool is a PIN on 9 of 19 required legs

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `pool-split` names
`[self-hosted, self-hosted-x64]` on the odd rows (`test (b)`, `(d)`, `(f)`, `(h)`, `(j)`, `(l)`, `(n)`, `(p)`, `(r)`), because a mode
whose odd rows still raced for a hosted label would not route at all; the departure is OPT-IN, off as a
DEFAULT — ⛔ engaged 2026-11-18..2026-12-20 (restored to hosted-only; when engaged its cost is LIVE); EOF record.

Label matching is cumulative — a runner must carry EVERY label named in `runs-on` — so the pair
`[self-hosted, self-hosted-x64]` matches only these x64 runners, which carry both; a bare
`self-hosted-x64` would select them too. What that costs is exactly the trade the rule refuses:

- **No hosted half on those nine legs.** With the gate in `fallback_off` (the normal state on a
  healthy day), or the box simply down, a `self-hosted` pin does not degrade to anything — it
  WAITS. `test (b)`, `(d)`, `(f)`, `(h)`, `(j)`, `(l)`, `(n)`, `(p)`, `(r)` sit `queued`/`pending` with no hosted runner able to
  answer them, so `python-ci-gate` stays pending and the PR does not merge until the pool is back.
  This is what turns "the pool is slower" (residual 2 above) into "the gate is blocked": measured
  2026-10-27..30, three pool legs were killed at their own watchdogs while hosted legs finished in
  10-12 m of a 20 m budget (the table above).
- **The even rows keep the opposite residual.** `ubuntu-latest` is answered by GitHub-hosted *or* by
  the pool while the gate carries the fallback label, so a pool runner can take an even shard:
  `test (i)` — the canary — was taken by `pi-runner-vm-5` (ARM64) and killed at 32 m 12 s in run
  `40986603502`. Neither half is class-safe in either mode; that is why the split's DEFAULT is off.

Changing the DEFAULT is a decision, and its home is #6897: it needs idle pool capacity at schedule
time **and** a pool job wall within ~1.2x hosted on these rows, neither of which the runs above
show. Do not set `pool-split` to "try it out" — a killed leg is a required check.

### The lint's label list is DECLARED, not discovered

`workflow-lint` (the REQUIRED `python-ci-gate` leg) runs `rhysd/actionlint:1.7.12`, and actionlint
verdicts a `runs-on:` label against a **baked-in list of GitHub-hosted labels**. The arch markers
above are CUSTOM, so the first workflow that pins one is a hard error — measured on the #10237 canary
job's first run, which redded the required aggregate for a diff that was correct:

```text
.github/workflows/ci.yml:1534:28: label "self-hosted-x64" is unknown. … set list of labels in
actionlint.yaml config file [runner-label]
```

`.github/actionlint.yaml` therefore declares `self-hosted-x64` and `self-hosted-arm64`, spelled in
full (a `self-hosted-*` glob would swallow the typo that check exists to catch).
`tests/test_ci_selection.py::test_every_custom_runs_on_label_is_declared_to_actionlint` pins it: any
new literal custom label in any workflow reds at TEST time instead of on the gate (case-FOLDED —
actionlint's presets match case-insensitively, so `[self-hosted, Linux, X64, …]` is accepted there).

⛔ Deleting that file does not "clean up stray config" — it reds `python-ci-gate` on every head that
pins a pool label. And declaring a label is **not** a schedule: it changes the linter only, so
everything this runbook says about a pool PIN — WAITS instead of degrading, no hosted half — still
holds for a label named there. Re-measure `actions/runners` before pinning anything to one.

### Residual: the #10237 canary is a POOL-ONLY pin — and it is non-required on purpose

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `repo-harnesses`
(`ci.yml:1623`) now reads `runs-on: [self-hosted, self-hosted-x64]`. Its accepted cost is a WAIT with
no hosted half — and ⛔ that IS a landing cost: the rail (`admin-merge.sh`) merges with `--admin`, so
required-ness decides nothing, every code-measuring red on the PR's tree BLOCKS, and this job is on
that tree. `.mergify.yml` names it in neither `queue_conditions` nor `merge_conditions` and
`needs: repo-harnesses` appears nowhere — none of which helps: a pool-connectivity red blocks the
head until someone re-runs. What the green buys is scheduling + the shell contract, not ask 1's proof list.

Why it was taken: `ubuntu-latest` is answered by **0 of the pool's 12 runners** (measured
2026-11-01T16:41Z, `actions/runners`), so every `ubuntu-latest` job is served only by GitHub-hosted,
and job queue waits in run `41320964047` were 15.3, 17.8, 19.0, 25.5, 33.7, 34.5, 37.6 and 39.0
**minutes** while 10 of 12 pool runners sat idle. The required legs cannot absorb that fix: a
`self-hosted` pin on them removes the GitHub-hosted half of the race, which the refusal recorded at
`python-ci.yml:2196` and above forbids.

The residual recorded there is a WAIT, which is only one of its two modes — both measured on this
job itself:

- **QUEUED** — a label set no runner carries: no red, no annotation, no alarm (GitHub holds the job
  to the 24h limit). That is the silent mis-registration mode.
- **RED with ZERO steps** — a runner that CLAIMED the job and then dropped it does not wait. At
  `99e899f3b`, run `41367201398` / job `125030350732`: `repo-harnesses` on `pi-runner-cmux-x64-8`
  (the same runner that had carried this job green — 15 steps, 1 m 38 s — in run `41343233944`)
  started 00:29:10Z, ended 00:40:10Z, reported **no steps at all**, and annotated *"The
  self-hosted runner lost communication with the server"*. The zero-step count is the
  discriminator: none of the job's own steps ran, so none of them caused it. Re-run before
  investigating a harness — a red here READS as a harness defect, which is #9018's misdiagnosis one
  layer up. Absence from the required aggregate's `needs:` (`python-ci-gate.needs` in `.github/workflows/python-ci.yml`) buys no landing:
  the rail blocks on any red on the PR's tree, so this one costs a re-run.

⛔ **Do not copy this pin onto a required leg.** The override is scoped to NON-REQUIRED jobs whose red
costs a re-run before that head can land — `repo-harnesses` here, and the two #13596 housekeeping
pins recorded in *Residual: the two #13596 housekeeping pins* below. A required leg's red also
reddens the aggregate, which is why
no required leg is pinned **by default**: the one exception is `pool-split`, which is OPT-IN, pins
the ODD rows of a REQUIRED shard (`test (b)`, `(d)`, `(f)`, `(h)`, `(j)`, `(l)`, `(n)`, `(p)`, `(r)`), and records its own cost
under its `OVERRIDES:` block above (`:1043-1068`). It bypasses the label attachment
`scripts/ci_runner_gate.sh` performs, so it has no hosted fallback at all — see the EOF record.

### Scope of the #10237 canary's proof — scheduling only; the ask's proof list is NOT discharged

Ask 1 of #10237 is two-part: a canary on one NON-required job, **and** a proof list taken on it —
*"docker available, the FalkorDB image pullable, `uv sync --extra embeddings --extra parity`
working, and a representative test file green"*. `repo-harnesses` runs STUBBED shell harnesses: no
docker, no `uv`, no pytest, no DB, and they make no network calls themselves. So its `success` on
`pi-runner-cmux-x64-8` (run `41328630369`) discharges:

- the job **schedules** on the pool's own labels with no GitHub-hosted queue wait; and
- the **minimal-`PATH` shell contract** holds on the pool — `python3` and the `agent-infra-guard`
  checkout are provisioned ahead of the harnesses, and both provisioners now carry
  `if: ${{ !cancelled() }}` so one upstream red cannot SKIP them while the harnesses below (which
  all run under `!cancelled()`) still execute against a missing interpreter and a missing guard tree.
  Note what that costs honesty-wise: the JOB does need **egress** on a bare pool box, because
  `actions/setup-python` fetches a toolchain when the tool cache has none and the guard checkout
  fetches from GitHub — "needs no network" is true of the HARNESSES, not of the job.

It does **NOT** discharge the proof list on the CANARY (docker / image pull / `uv sync` / a real test
file green) — but that list is no longer met only by hope: it is MEASURED GREEN on pool hardware at
the job class the required legs run in. The 2026-11-18 pool-split engagement that pinned required legs
is itself restored to `hosted-only` (2026-12-20), so "no required leg is pinned to the pool" holds again — see the EOF record.

Two further facts measured on the canary, so the next author copies the right premise:

- **`jq` resolves on the ONE x64 runner this canary has landed on — not pool-wide.** The
  measurement is `pi-runner-cmux-x64-8` (run `41328630369`, at a head carrying the assert
  unconditionally); an unsatisfied assertion exits 1 and reds the job, so that green proves jq
  resolves THERE. The pin selects ~10 x64 agents across more than one host family
  (`runner-tools.sh:10`), and `tools/install-ci-runner-x64.sh` installs no `jq` — its nine `jq`
  hits are all `gh api --jq` — so nothing in the tree makes its presence pool-wide by
  construction. `runner-tools.sh ensure_one` (`:197-213`) installs `gh` and nothing else, so
  `ensure jq` can never repair an absent jq — it fails closed with
  `reason=absent-not-provisionable` on any box that lacks it. It is therefore an ASSERTION, and
  the premise it was first justified with — "the hosted image ships both; the pool does not" —
  is false for jq and was corrected in `ci.yml`.
- **It is gated the way its consumer is.** The real jq surface in that job is
  `registry-cron.test.sh:280` **plus every call in the driver it executes** (`:572` runs the real
  `registry-cron.sh`; the harness stubs no `jq`), and that whole script is gated on the
  `driver_scripts` surface, so the assert carries the same gate. Ungated it would red every PR —
  including the large majority that cannot touch the driver — naming a tool nothing would have used.

### Residual: the two #13596 housekeeping pins are POOL-ONLY too — departures 3 and 4

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `closes-coherence.yml`'s
`closes-coherence` job and `redis-guard.yml`'s `redis-guard` job now read
`runs-on: [self-hosted, self-hosted-x64]` (#13596), because both were queueing on the hosted pool
while the fleet's own capacity sat idle — measured at the owner's 2026-11-18 decision on that PR:
**151 runs queued, 8 in progress, 21 self-hosted runners online with only 3 busy**, so 18 pool
runners were idle while the hosted pool backed up. Neither is a required context
(`docs/ci/required-contexts.json`'s `required_contexts` lists all nine, and neither job is among
them; `redis-guard.yml`'s own header records the same), so the departure is scoped exactly like
the #10237 canary above: a pin whose red costs a WAIT and a re-run, never a required leg.

What it costs, stated rather than inherited, in the three modes this page records. A "WAIT with no
hosted half" is only the first (`:1096-1097` states it as the canary's accepted cost, and `:1110` records
it as "one of its two modes"; the canary measures TWO — QUEUED and RED with ZERO steps
(`:1113-1123`); the third, a red from a missing tool, is the #9018 mode recorded at `:269-272`). While
the pool is down or the label is detached, `closes-coherence` never advises on **any** PR (that
workflow carries no `paths:` filter) and `redis-guard`'s `push: main` run never measures — a QUEUED
job with no red and no annotation.

⛔ The other two modes are not a missing measurement, which is why this pin is not free: a pool box
without `gh` reds `closes-coherence` by design (the `Ensure gh` bullet below fails closed), and a
runner that claims the job and drops it reports ZERO steps (the canary's recorded mode above,
`:1115-1123`). `closes-coherence` is unfiltered, so either red sits on every PR's tree, and the rail
merges with `--admin` — required-ness decides nothing, so any red on that tree blocks the head's
landing until someone re-runs it (`:1097-1101`). Non-required is what keeps this work out of the
aggregate; it is NOT what makes its red free.

`redis-guard` is the cheaper half: it is filtered both ways (`paths:` on `pull_request` and on
`push: main`, `redis-guard.yml:19,26`), so its red can only reach a PR that touches `tortoise/**`,
`graph-scripts/**`, the guard itself, or that workflow.

Two things this pin keeps TRUE, which is why it is safe on a pool runner:

- `closes-coherence` carries the #9018 tool contract (`Ensure gh` from
  `.github/scripts/runner-tools.sh`, no `continue-on-error`), so a pool box without `gh` REDS this
  leg instead of silently reporting the advisory as measured — the property
  `tests/test_runner_tool_contract.py` pins for the `gh`-using jobs that can land on the pool (its
  `GH_JOBS` literal, **23 jobs across 21 workflows** — count it from the literal), and DECLARES the
  rest as gaps in `KNOWN_UNCOVERED` — each with a stated reason and no owning issue (four jobs
  across two workflows; #9942's `ai-review-gate` gap closed, so a green run does NOT certify an
  owner for the population) rather than pretending to a gap-free population. A job
  that calls no `gh` is outside the sweep by construction, which is why `redis-guard` needs no step.
- `redis-guard` needs no contract step: its only `run:` is `python tools/redis-guard.py`, whose only
  subprocess is `git rev-parse --show-toplevel`, and the job pins `actions/setup-python@v5` / `3.12`
  itself, so moving off `ubuntu-latest` cannot change the interpreter.

`tests/test_ci_runner_x64_install.py::test_every_pool_only_pin_is_named_in_the_runbooks_departure_record`
pins this: a new static pool-only `runs-on:` that is not named in one of these `OVERRIDES:` blocks
reds at TEST time instead of drifting into the tree unrecorded — the defect this section exists to
repair, one layer up. ⛔ Its limit, stated so it is not over-read: it checks that a pin's file and
job are BOTH NAMED in some departure record, not that the record attributed them correctly (the
page could swap the two jobs between their files and stay green). Attribution is the reviewer's
job; the guard's job is that an unrecorded pin cannot land silently.

### Residual: the #14733 selfhost publish + smoke pins are POOL-ONLY — departure 5

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `publish-selfhost.yml`'s
`build-and-publish` job and its `smoke` job now read `runs-on: [self-hosted, self-hosted-x64]`
(#14733), because the artifact they build and run is published **single-platform**
(`platforms: linux/amd64`, pinned in the same change) and the label they used to name,
`ubuntu-latest`, is answered by **both** architectures in this fleet. An arch-coupled pair cannot be
split across a dice roll: the job that RUNS the image must be the architecture the job that BUILT it
published for.

Measured 2026-12-02 — three pushes, one workflow, the same file each time:

| push | `build-and-publish` ran on | published | `smoke` ran on | verdict |
| --- | --- | --- | --- | --- |
| `94d9d7c3f3d3` | `pi-runner-vm-5` (**aarch64**) | arm64-only `:latest` | GitHub-hosted (x64) | **RED** — `no matching manifest for linux/amd64` |
| `f0753381ca09` | GitHub-hosted (x64) | amd64-only `:latest` | GitHub-hosted (x64) | green |
| `ace9ddaf9498` | GitHub-hosted (x64) | amd64-only `:latest` | `pi-runner-vm-6` (**aarch64**) | **RED** — `no matching manifest for linux/arm64/v8` |

Both reds are the same coin landing twice, from opposite sides — and the tag's platform is whatever
built last. Read at ~03:05Z on 2026-12-02, `:latest` was an OCI index (its own digest
`f53c969c…`) holding exactly ONE platform manifest (`linux/amd64`, `c963ba2a…`) plus an attestation
entry. It had been written by the amd64 push at `02:14:38Z`, which replaced the amd64 index
`d8796fb3…` pushed at `00:45:10Z` — which had in turn replaced the **arm64-only** index `973ea32f…`
the `pi-runner-vm-5` push wrote at `00:09:57Z`: three different indexes — two architectures, three
commits — owned one tag in just over two hours. That is a **consumer** defect and not only a CI
one: this workflow's own header says the tag exists "for the README quickstart", so a merge that
built on the ARM64 pool published an image an amd64 user cannot pull — and the reverse. #14733
scoped this class to `smoke` and declared `build-and-publish` "not affected" because it "neither
pulls a platform-specific manifest"; that PREMISE is true and its VERDICT is not — a build that does
not pull one still WRITES one, and the local build is precisely what tagged the wrong arch.

What the pin costs, in the modes this page records. **No hosted half**: the pin names only pool
labels, so while the x64 pool is down or those labels are detached, `build-and-publish` waits with
no hosted half to race and `smoke` is never dispatched. ⛔ Price it exactly, because both directions
are easy to overstate.

- A **never-dispatched** `smoke` freezes NOTHING, and it is not a pending check: `admin-merge.sh`
  reports the base's pending/absent surface as "CONTEXT ONLY: it never blocks", and
  `tools/merge_throughput.py::base_blocking_reds` filters REDS only. The cost of a pool outage is the
  loss of the verdict — the self-host publish path goes dark with nothing red to show for it.
- A **red** `smoke` IS a code-measuring base red (`push` is not in `NON_CODE_EVENTS`), so every lane
  is told it is a base red the PR must not certify without measuring — the loop actually observed on
  2026-12-02 ("Base red(s) this PR has not measured: smoke"). It does not freeze main outright: 56
  commits landed between the 2026-11-26 red and this change, and the rail deliberately still lands a
  PR that REPAIRS a red base. #14733's "no commit has landed on `main` since" was true AT ITS FILING
  (`2026-11-26T14:25Z`, ~90 minutes after that red); quote it as that filing-time observation, never
  as a standing property.

What the pin buys is not a smaller blast radius but an EARNED verdict: before it, `smoke` reddened on
an ambient property (which runner won the label) that no operator action could fix — 3 of this
workflow's last 50 runs failed on EXACTLY that mismatch (measured 2026-12-02; two more failed
elsewhere: a pool-side `buildx`/`pip` timeout in `packaging-smoke` that skipped `smoke` entirely, and
one `docker: invalid reference format`), and with the pair drawn independently from a pool two architectures answer, the
conditional mismatch rate once BOTH halves land on pool hardware is about half. ⛔ It is NOT free
either: `smoke` **pulls** the image, measured at **3.44 GB compressed** (~10 GB on disk, 15 layers)
onto a pool runner whose sizing unit is 8 GB (`tools/install-ci-runner-x64.sh`,
`DISK_PER_RUNNER_GB`); the daemon caches layers, so only a cold box pays the pull — and NOTHING in
this tree prunes images (`tools/container_reaper.py` reaps containers only, and `docker system prune
-a` is recorded there as never attempted), so the boxes accumulate them. Size the disks accordingly
rather than assuming a reclaimer that does not exist.

Why this is not the regression it resembles: it REMOVES the ARM64 leg instead of adding one. On the
same image, `build-and-publish` took **~71 minutes** on `pi-runner-vm-5` (`22:58:24Z` start →
`00:09:57Z` manifest push) against **~6 minutes** on a GitHub-hosted x64 runner (a ~9½-minute job) —
so the heavy build
no longer lands on the ARM64 pool at all, and no run can publish an image for an architecture its
`smoke` cannot run.

⛔ The alternative that needs NO pin is a MULTI-ARCH publish (`platforms: linux/amd64,linux/arm64`,
with `docker/setup-qemu-action` for the emulated leg), which makes the tag arch-independent and lets
`smoke` stay on `ubuntu-latest`. It is rejected **on measurement, not taste**: every code merge would add a second,
EMULATED leg to an image whose native arm64 build already took ~71 minutes, and the queue is this
fleet's binding constraint (the 8-hour waits recorded above). If that cost is ever paid down, this
departure is the thing to revisit — the pin exists because single-platform publishing forces the
pair onto one architecture, not because the pool is the preferred home for a docker build.

**The audit rule this leaves behind** (the reason the pinned pair is not a one-off): *The finding*
above used to say "No workflow depends on an arm64 binary, container image, or wheel" — TRUE while
every job that publishes or runs such an image does so on ONE host it shares an architecture with
(`packaging-smoke` builds and runs on the same runner, so the label cannot split it), and FALSE the
moment the two halves are scheduled by a label two architectures answer. Audit a new arch-sensitive
job against THAT shape, not against the absence of an `arm64` string in its `runs-on:`.

### Residual: the #13946 partial-close guard is POOL-ONLY — departure 6

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `partial-close-guard.yml`'s `guard`
job reads `runs-on: [self-hosted, self-hosted-x64]` (#13946), under the SAME premise as the two
housekeeping pins of #13596: it is housekeeping on an `issues: closed` event, not a required context
(it produces no check on any PR at all), and the owner's 2026-11-18 measurement — **151 runs
queued, 8 in progress, 21 self-hosted runners online with 3 busy** — is the reason housekeeping does
not queue behind the hosted pool.

⛔ **What it costs is worse here than for any advisory pin on this page, and it is stated rather than
inherited.** `tools/partial_close_guard.py` is the only surface that reverses a row-scoped `Closes`
(#13946) — the reader warns on the PR and is read by nobody once the PR merges — so its verdict is
worth something only in the minutes after the close. A **WAIT with no hosted half** therefore loses
the guard's whole effect, not a report: while the x64 pool is down or the label is detached, the
close is not guarded, no red is produced (an `issues`-event run is not on any PR's tree), and the
issue stays closed looking finished. The recovery is manual and it exists on purpose:

```bash
gh workflow run partial-close-guard.yml -f issue=<N>
```

That is the one non-pool option, and it is a *dispatch*, not a hosted fallback: it re-decides the
issue from artifacts, so it is idempotent against an already-handled close (the marker in the reopen
comment is what makes it so) and it cannot double-post.

The other two modes this page records, priced for THIS job: an **`Ensure gh` red** is fail-closed by
design (a pool box without `gh` reds the run instead of reporting a clean guard — that is the
reading that would hide the defect), and a **ZERO-step run** on a runner that claims and drops the
job loses the same verdict as a WAIT. Neither can block a merge: nothing in `.mergify.yml`, the
branch protection contexts, or the `required_contexts` list in `docs/ci/required-contexts.json` names
this job, and a workflow that only listens to `issues` cannot put a check on a PR tree.
⛔ **AND THE SAME FILE'S `emitters` MAP DOES NAME IT — that is not a contradiction, and reading it as
one would make the re-cut look like a mistake.** That map is the whole entry-gate projection (every
job of every workflow, by effective check name), and `gate_digest` is a hash over it, so adding ANY
workflow re-cuts the digest — the shape `91ff165f43` took for its two `prune` jobs. The guard job
appears in `emitters` and is absent from `required_contexts`; those two facts are the record working
as designed, which is why the re-cut belongs in the same commit as the pin.

### Residual: the #11193 record backup is POOL-ONLY — departure 7

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `record-backup.yml`'s `record-backup`
job reads `runs-on: [self-hosted, self-hosted-x64]` (#11193), because the Supabase direct host it
backs up (`db.<ref>.supabase.co:5432`) is IPv6-only and GitHub-hosted `ubuntu-latest` has no
outbound IPv6 (run `52112673146` failed at connect with the same saved DSN that authenticated from
the pool). The workflow is `workflow_dispatch`-only — no `pull_request` event reaches it, so no fork
PR code runs on the pool.

**What it costs:** a WAIT with no hosted half. The workflow is manual-dispatch only and produces no
PR check, so while the x64 pool is down or the labels are detached the backup/restore drill simply
does not run; the recovery is to dispatch again when the pool is back, not a hosted fallback.
`tests/test_fork_pr_pool_guard.py` records this pin in `LITERAL_POOL_JOBS`.

### Residual: the #17224 memory-feedback retention purge is POOL-ONLY — departure 8

**OVERRIDES:** the "any POOL-ONLY label" rule recorded above — `memory-feedback-retention.yml`'s
`purge` job reads `runs-on: [self-hosted, self-hosted-x64]` (#17224), because it connects via
`TORTOISE_RECORD_BACKUP_DSN` to the same IPv6-only Supabase direct host
(`db.<ref>.supabase.co:5432`) and GitHub-hosted `ubuntu-latest` lacks outbound IPv6 (runs
`51898533115`, `52058512692`, and `52226464786` all failed with `Network is unreachable`). The
workflow is `schedule` / `workflow_dispatch`-only — no `pull_request` event reaches it, so no fork
PR code runs on the pool.

**What it costs:** a WAIT with no hosted half. The retention window is 180 days on a daily cadence
and produces no PR check, so a pool outage delays cleanup by at most a day without risking any
merge gate; recovery is the next scheduled tick or manual dispatch.
`tests/test_fork_pr_pool_guard.py` records this pin in `LITERAL_POOL_JOBS`.

## A runner can be `active (running)` and OFFLINE — the zero-byte `.runner` (CONFIG-LOST)

⛔ **`systemctl is-active` is never evidence a runner is serving.** A unit can read
`active (running)` for days while the listener inside it crash-loops every 5 s and GitHub's
runner list says **`offline`**. Measured on cell `cmux` 2026-12-05: five units
(`/opt/gh-runner-x64-{4..8}`) reported `active (running)` with 3 h 44 m of CPU each, while
every one of their `.runner` files was **0 bytes** and the listener threw:

```text
runsvc.sh: Unhandled exception. System.ArgumentNullException: Value cannot be null.
  (Parameter 'File /opt/gh-runner-x64-5/.runner is empty')
```

`runsvc.sh` is the **supervisor** (its `ExecStart`), not the listener: it never exits, so
systemd has no exit code to observe at any layer. The only authoritative reading is
`gh api repos/daniel-ospina/tortoise/actions/runners` — `status` and `busy`.

A 0-byte `.runner` (with `.credentials`/`.credentials_rsaparams` emptied in the same breath) is
what a disk that fills mid-write leaves behind — the repair path itself produced the first
instance when its `config.sh --replace` put-back failed with `ENOSPC`. That install has **lost
its identity**: the file holds no `agentName` and no URL, so nothing can re-register it under
its old name, and nothing may guess one.

**How the converger reports it.** `tools/runner_autoscale.py` classifies the slot
`CONFIG-LOST` — named per install in `runners[]`, in the class-level `config_lost[]`, and in
`notes` — and **never repairs it**. A REAL pass (`runner-autoscale.timer`) reports
`verdict=config-lost` and exits **7** when nothing else about the pass has already decided the
code; a `--status`/`--dry-run` plan reports the same verdict and exits **0** (a no-change pass
cannot be a failed pass — the installer probes `--json --status`).

⛔ **A single 0-byte `.runner` used to abort the whole pass (`UNMEASURABLE`, exit 2)**, so the
box was never measured and no other slot was repaired — measured 2026-11-03 on `cmux`: 42
consecutive failed passes over ~6 h while 111 jobs sat queued, and `--status` printed nothing.
The slot is now reported instead, and its listener is still counted in `running`/`live` (a
truncated config does not stop a process that is already up).

**Repair (order matters — a human step).** The empty config cannot be restored in place. FIRST
prove the installer will accept this slot, THEN stop that slot's unit (its config is gone but its
listener is not), THEN move the 0-byte `.runner` aside, THEN re-register. ⛔ **The unit cannot be
derived from a slot number** — the install's own name lives inside the destroyed `.runner` (the
measured box has a registration named plain `cmux` at `/opt/gh-runner-x64-4`) — so read `dir` from
`config_lost[]` and resolve the unit by its `WorkingDirectory=`:

```bash
# run ON the box that hosts the install
# 1. `dir` comes from the tool's own report — never from a guessed slot or name. `SLOT` is the
#    instance number of that directory: instance 1 is /opt/gh-runner-x64, instance N is
#    /opt/gh-runner-x64-N (the incident above was SLOT=4..8).
uv run python tools/runner_autoscale.py --repo daniel-ospina/tortoise --status --json \
  | jq -r '.config_lost[]'
dir=/opt/gh-runner-x64-5          # ← one of config_lost[]; the lost agentName is not recovered
SLOT=5                            # ← this dir's instance number
# 2. ⛔ PROVE THE INSTALLER ACCEPTS THIS SLOT BEFORE STOPPING OR MOVING ANYTHING. `--dry-run`
#    runs the same headroom guards and exits 2 on a refusal. A box whose ceiling is below $SLOT
#    cannot be repaired by the installer at all — and stopping + moving first would leave the
#    slot unregistered AND stop `config_lost[]` reporting it (discover() skips a dir with no
#    .runner), so the outage would go silent.
if ! tools/install-ci-runner-x64.sh --count "$SLOT" --dry-run; then
  echo "installer refuses --count $SLOT — STOP: nothing was stopped or moved" >&2
else
  # 3. Stop THIS slot's unit FIRST (its config is gone, its listener is still up). The unit
  #    still exists and systemd keys it to the directory by WorkingDirectory= (its NAME is the
  #    agent's name, which is not derivable from the slot).
  unit=$(systemctl list-units --all --plain --no-legend --type=service \
           'actions.runner.daniel-ospina-tortoise.*' | awk '{print $1}' \
         | while read -r u; do
             [ "$(systemctl show -p WorkingDirectory --value "$u")" = "$dir" ] && echo "$u"
           done)
  echo "unit=$unit"               # ⛔ empty -> STOP: do not move .runner under a live listener
  if [ -z "$unit" ]; then
    echo "no unit runs in $dir — STOP, nothing done" >&2
  else
    sudo systemctl stop "$unit"
    # ⛔ DISABLE AN OLD-NAMED UNIT (e.g. `cmux`): the installer installs the slot-named unit
    #    ENABLED, so an old unit left enabled starts a SECOND listener in this directory on the
    #    next reboot. (When the name already IS the slot's, leave it enabled — the installer does
    #    not re-enable, so disabling it would cost the unit its reboot survival.)
    [ "$unit" = "actions.runner.daniel-ospina-tortoise.pi-runner-x64-$SLOT.service" ] \
      || sudo systemctl disable "$unit"
    # 4. THEN move the 0-byte .runner aside and re-register — GATED on the stop: with the file
    #    still there the installer prints `already configured ... reusing` and exits 0, a repair
    #    that reports success and changes nothing.
    if [ "$(systemctl show -p ActiveState --value "$unit")" != inactive ]; then
      echo "$unit is not inactive — STOP, nothing done" >&2
    else
      sudo mv "$dir/.runner" "$dir/.runner_dead-$(date +%Y%m%d)-empty"
      # ⛔ THE INSTALL TREE IS OWNED BY THE SERVICE ACCOUNT, and the installer's missing-.runner
      #    branch chowns only the TOP dir back to you and then untars into the rest
      #    (tools/install-ci-runner-x64.sh — chown at :1878, `tar xzf` at :1884), which fails and
      #    leaves the slot stopped with NO .runner: `discover()` then skips the dir, config_lost[]
      #    empties and the outage goes silent. Hand it the whole tree; the installer re-chowns to
      #    the service user after config.sh. If the old unit runs as some OTHER account, uninstall
      #    it first (`( cd "$dir" && sudo ./svc.sh uninstall )`) so the installer installs a fresh
      #    slot unit as its own service user.
      sudo chown -R "$(id -un):$(id -gn)" "$dir"
      tools/install-ci-runner-x64.sh --count "$SLOT"
    fi
  fi
fi
```

⛔ **Only EXACTLY 0 bytes is CONFIG-LOST.** A `.runner` truncated mid-write to a NON-empty
invalid document (a lone `{`, a partial JSON line) still raises `UNMEASURABLE` and aborts the
whole pass with exit 2 — it may still describe a live registration, so it is not exempt.

⛔ **The lost install's OLD REGISTRATION survives in the pool.** The new registration is
`--replace`d under `pi-runner-x64-<SLOT>`, which only adopts a registration of the SAME name; when
the old one was named differently (e.g. `cmux`) it stays in
`repos/daniel-ospina/tortoise/actions/runners` as an `offline` phantom. Delete it by id:
`gh api -X DELETE repos/daniel-ospina/tortoise/actions/runners/<id>`.

⛔ **`--count N` IS AN INSTANCE CEILING, NOT A SLOT SELECTOR — AND THE HEADROOM GUARD CAPS IT.**
The installer loops instances `1..N` (slots already configured are reused), so `--count` must be
at least this slot's instance number: `--count 2` reaches only slots 1–2 (creating them if they
are absent) and exits 0 without touching a lost slot 4–8. ⛔ It also CREATES every missing slot
below N — where the headroom guard allows the count at all, a box with 4..8 and none of 1..3
registers three NEW runners as well as re-adding slot 5; check that is what you want. On the
8-vCPU / ~9 GB-available box (the sizing table above) the guards allow at most `--count 2` —
`--count 3` is refused by the memory leg (3×2+4 = 10 GB) and `--count 4` by the CPU leg
(4×2+2 = 10 cores on 8). So a lost slot numbered **above the box's headroom ceiling** (the
measured `cmux` cell carried slots 4–8 on an 8-core box) cannot be re-registered by the installer
while the box is that size: size the box to carry that instance number first, or take the
over-ceiling slot out of service by hand. `--uninstall --count N` loops `1..N` the same way and is
not a per-slot delete. ⛔ Do not lower the `CI_RUNNER_*` sizing seams to sneak past the guard — the
headroom bound is fail-closed on purpose.

The four headroom guards are checked in the harness's own order — fork, then disk
(`COUNT*8 + 20 GB`, the leg a full-disk box hits first), then `COUNT*2 + 2 <= vCPU` and
`COUNT*2 + 4 GB` memory — and every leg is sized against COUNT, not against what the box already
hosts.

⛔ **Do not remove the `.runner` while the listener is still up.** The installer treats any
`.runner` file as an OCCUPIED slot; removing it while the process runs makes the slot look FREE
to the provisioner, which then installs a SECOND runner into the directory that live listener
is running from.

## A runner can be ONLINE, IDLE and serve NOTHING — the wedged work dir

⛔ **`status=online` and `busy=false` are both true of a runner that fails every job in one
second.** A job that dies at setup leaves the runner idle almost all of the time, so a pool census
built on those two booleans calls the BROKEN runner the *idlest and healthiest* one on the box.

Measured 2026-11-03 on `/opt/gh-runner-x64-{4,6,7,8}`: **16 of that run's 29 jobs** died 6–21 s in,
before any step, with

```text
Complete job name: <job>
##[error]Access to the path '/opt/gh-runner-x64-7/_work/_temp/_github_workflow' is denied.
```

The measured triple, stated ONCE here because `tools/runner_autoscale.py` and its tests quote it:
of run `41578276118`'s **29 jobs**, 11 were GitHub-hosted (**11 green**) and 17 self-hosted
(**16 red**), plus 1 skipped (`canary-streak`, never materialised) — so every one of the 16
failures was a self-hosted job, and exactly one self-hosted job succeeded. Because
`python-ci-gate` aggregates both halves, the required check was red on every PR while the *code* was
fine, `scripts/admin-merge.sh` could not attribute the failures (they are PR-unique by
construction), and 100 consecutive `python-ci` runs produced **zero** successes. It read as
"main is broken" for three days.

**Diagnose it from job history, not from the pool census** — `tools/runner_autoscale.py` now does
this on every pass and reports `verdict=wedged` instead of `at-ceiling`/`converged` (a **real**
pass exits 6 **unless it also reports a failure of its own** — `under-target` with
`problem_kind=no-listener` keeps **4**, `fill-refused-by-provisioner` keeps **5**, and the tool's
EXIT block says which wins; the `--status` plan below returns the same verdict and a note, and
exits **0** — a no-change pass cannot be a failed pass, because the autoscaler installer's
install-time probe runs exactly this mode and reads a non-zero exit as "the guard cannot MEASURE").

```bash
uv run python tools/runner_autoscale.py --repo daniel-ospina/tortoise --status --json \
  | jq '{verdict, wedged, notes, runners: [.runners[] | {name, dir}]}'
```

⛔ **THE INSTALL DIRECTORY COMES FROM `runners[]`, NEVER FROM THE NAME.** The section below used to
say `dir=/opt/gh-runner-x64-<n>`, deriving `<n>` from the name — and the pool read is REPO-WIDE, so a
wedged name need not have an `-<n>` at all: the measured pool's first wedged registration is named
plain **`cmux`** (instance 4, `/opt/gh-runner-x64-4`; it served 6 of that run's 16 failures), and
`/opt/gh-runner-x64-cmux` does not exist — so the obvious `rm -rf` **exits 0 having touched
nothing** while the operator believes the wedge is repaired. `runners[]` (also `local[]`) carries the
name→directory pair the box itself reported, which is the only authoritative source.

**Before repairing, name the cause** — ⛔ **THE TUPLE ABOVE IS A SIGNATURE, NOT A CAUSE, AND THE
TWO KNOWN CAUSES NEED DIFFERENT REPAIRS.** `(runner_name, failure, ≤ 30 s, no success in the window)` is exactly what a
**host OOM** produces as well: measured on `pi-runner-x64-2` in #10591
(`started_at 10:04:05Z`, `completed_at 10:04:10Z`, annotation **`Out of memory`**). The jobs
endpoint's `steps` array does **not** separate them (empty/zero for both), so the discriminator is
the job's own message — read it before choosing a repair:

```bash
# the failing job's own annotation (an OOM is reported here; `job_id` from the run's jobs list)
gh api repos/daniel-ospina/tortoise/check-runs/<job_id>/annotations --jq '.[].message'
```

- **`Access to the path '…/_work/_temp/_github_workflow' is denied.`** → the work dir. Take the
  repair below.
- **`Out of memory`** (or the runner's own shutdown-signal line) → the **HOST** is memory-starved:
  the `rm -rf` below is a **no-op** there and the wedge simply persists. Give the box memory (or
  take runners off it) before re-checking; #10591 is the recorded case.

**Repair (work-dir cause)** (per wedged instance; the work dir is the runner's own scratch space,
nothing else lives there, and a running job must not be interrupted — check `busy=false` on that
registration first):

```bash
# Run ON the box that hosts the registration. `name` comes from `--status --json` -> `wedged[]`,
# and the directory MUST be read from `runners[]` (the box's own report) — NOT derived from the
# name: `cmux` is a wedged registration with no `-<n>` suffix (it is /opt/gh-runner-x64-4), so
# `/opt/gh-runner-x64-$suffix` would `rm -rf` a path that does not exist and exit 0.
name=pi-runner-cmux-x64-7        # from wedged[]
dir=/opt/gh-runner-x64-7         # from runners[] -> {name, dir}; verify it is THIS box's
# ⛔ a wedged name from ANOTHER box appears in this repo's pool read but not in `runners[]` — its
# repair belongs on that box, and no local `rm -rf` can touch it.
unit="actions.runner.daniel-ospina-tortoise.$name"
sudo systemctl stop "$unit.service"
sudo rm -rf "$dir/_work/_temp/_github_workflow"
sudo systemctl start "$unit.service"
```

Stop serving from a wedged registration **while it is broken** rather than reverting the pool's
role: detaching the fallback label (`ubuntu-latest`) from it takes it out of the scheduler's reach
and is reversible — `--repair-labels` re-derives the set from the gate's condition.

⛔ **AND IT IS NOT A DURABLE STATE — the gate re-applies the label on its NEXT TICK.** The paragraph
at the top of this file that this section's neighbour edits records it plainly: the pool gate
re-derives the label set every tick and `current_mode` counts *any* runner carrying `ubuntu-latest`
as `local`, so a hand detach survives only until that tick. Record it as a **time-boxed** action —
taken for the duration of the repair — and re-read the runner's labels afterwards instead of
assuming it is still out of the scheduler's reach.

```bash
gh api -X DELETE "repos/daniel-ospina/tortoise/actions/runners/<ID>/labels/ubuntu-latest"
```

Restore it once the box is repaired. ⛔ **Two things the restore command must get right, and the
obvious-looking form gets both wrong:**

```bash
# The installer is BASH (`#!/usr/bin/env bash`) — invoke it DIRECTLY. `uv run python` in front of
# a .sh is a SyntaxError, and the "fixed to bash but no --count" form is worse: a silent no-op
# that exits 0 (see below).
tools/install-ci-runner-x64.sh --repair-labels --count 8
```

- **`--count` must reach every instance you detached.** `--repair-labels` loops `1..COUNT` and the
  installer's `DEFAULT_COUNT` is **2**, so a bare `--repair-labels` visits instances 1-2 only,
  prints `skip: … is not configured` for the rest and **exits 0** — a success code over a repair
  that touched nothing. The registrations this section tells you to detach are
  `/opt/gh-runner-x64-{4,6,7,8}`, i.e. none of the first two. Pass a count at or above the highest
  instance number on the box.
- **The label comes back only while the gate still ASKS for it.** `--fallback auto` (the default)
  computes the set from the ARM64 pool's live state and the repair only UNIONS it in, so with the
  fallback not engaged the computed set is `self-hosted-x64` alone and `ubuntu-latest` stays off
  until the gate attaches it again. It cannot *detach* either — an explicit `--fallback off` is
  refused (exit 2) precisely because a repair cannot remove a label.

## The unit's survival drop-in — a death is retried, and one unit's memory is bounded (#13774)

GitHub's `svc.sh install` writes a unit with **no `Restart=` at all** (its template carries only
`ExecStart`, `User`, `WorkingDirectory`, `KillMode=process`, `KillSignal=SIGTERM`, `TimeoutStopSec`), so
systemd's default `Restart=no` applies. Measured consequence on this fleet: a runner that died for any
reason other than a clean `0` — an OOM kill included — exited, systemd logged *"no retry needed"*, and the
unit sat `failed` until a human started it. The job it was serving reported nothing.

The installer therefore writes ONE drop-in per unit it installs,
`$UNIT_DIR/<unit>.d/10-restart-and-memory.conf`, **between `svc.sh install` and `svc.sh start`**, so a
fresh unit's first start already carries it and an already-installed unit picks it up from the
`daemon-reload` that follows the write:

```ini
[Unit]
StartLimitIntervalSec=1h
StartLimitBurst=20
[Service]
Restart=on-failure
RestartSec=30s
OOMPolicy=stop
MemoryMax=8G
```

- **`daemon-reload` APPLIES THESE TO A RUNNING UNIT, immediately, with no restart** (measured on systemd
  255: a live unit's runtime `memory.max` flips on reload, `MainPID` unchanged). That is what makes the fix
  safe on a serving runner — and it is also why a too-tight `MemoryMax` would kill in-flight jobs, so the
  default sits above the worst case we have and the knob exists.
- ⛔ **`StartLimitIntervalSec`/`StartLimitBurst` are `[Unit]` keys** (systemd ≥ v229). Under `[Service]` the
  burst still applies and the INTERVAL is silently ignored, leaving the 10 s default window — a guard that
  reads as configured and is not. Verify with `systemctl show -p StartLimitIntervalUSec`, never by reading
  the file back.
- **`MemoryMax` bounds ONE unit and nothing else.** `MEM_PER_RUNNER_GB` is the box SIZING unit (the
  `mem_need_gb=` headroom arithmetic) **and this bound's operand** (`MEM_MAX_GB=` is the product computed from it), so lowering it for headroom lowers a live cap too; `× CI_RUNNER_MEM_MAX_FACTOR` (default 4) is a per-unit cap, so a
  single runaway job dies inside its own cgroup instead of the kernel picking among co-tenants. Docker
  containers run in `docker-*.scope` — a SIBLING of the unit's cgroup — so they are **not** bounded by this
  key and the box-level arbiter still chooses. `CI_RUNNER_MEM_PER_RUNNER_GB=0` means "do not size from
  memory", and the installer OMITS `MemoryMax=` for it. (⚠️ measured, and it corrects an earlier claim in
  this doc: systemd 255 reads `MemoryMax=0G` as UNSET — `MemoryMax: infinity`, cgroup `memory.max` =
  `max` — so omitting and writing `0G` are the same runtime state. The omission is still right: a written
  `0G` reads as a bound to every later reader, and a bound that is not one is the class this whole change
  exists to remove.)
- **A hand-written drop-in sorts AFTER ours and wins every shared key.** `restart.conf` > `10-…conf`
  lexicographically, so a box carrying a manual one ignores a later installer change. When the installer
  starts writing on such a box, remove the manual file: `sudo rm
  /etc/systemd/system/<unit>.service.d/restart.conf && sudo systemctl daemon-reload`. `--uninstall` removes
  **only** `10-restart-and-memory.conf`, and the `.d/` directory only if that leaves it EMPTY
  (`sudo rmdir --ignore-fail-on-non-empty`, `:580`) — a drop-in another operator wrote is left where
  it is, which is why the directory survives on a box that carries one.
- **`Restart=on-failure` does NOT cover the wrapper's `exit 0` deaths.** `run-helper.sh.template` exits `0`
  for listener codes 0/1/5 and for unknown codes; code 5 is *"Session Conflict — stop the service, no retry
  needed"*, so retrying it would be a loop (`Restart=always` would do exactly that). Those units end
  `inactive`, not `failed`, and still need a human — a documented residual, not a covered case. What
  `on-failure` DOES cover is the OOM/timeout/signal class, including `Result=oom-kill`
  (`systemctl show -p Result`, not `Status=`).

Knobs (all validated at startup; a value systemd would silently drop is REFUSED): `CI_RUNNER_RESTART_SEC`
(30s), `CI_RUNNER_START_LIMIT_INTERVAL` (1h), `CI_RUNNER_START_LIMIT_BURST` (20),
`CI_RUNNER_MEM_MAX_FACTOR` (4).

## Measured 2026-11-27 — `pool-split` was LIVE then (restored to hosted-only 2026-12-20), and #10237's ask-1 capability list is discharged

Appended at EOF on purpose: this page's cited `:NNN` references are read by name, so the corrections
in the body above keep their line count and any NEW record lands here.

### The state that is RUNNING, not the state the page describes

`CI_SHARD_ROUTING` is a repo variable, so nothing in this checkout can read it — the tree can state
the DEFAULT only. Measured 2026-11-27T09:0xZ:

```text
$ gh api repos/daniel-ospina/tortoise/actions/variables \
    --jq '.variables[]|"\(.name)=\(.value)  set \(.created_at)"'
CI_SHARD_ROUTING=pool-split  set 2026-11-18T16:41:44Z
```

So the split is **engaged**, and the `test` job's own matrix shows it — five required fast shards ask
for `[self-hosted, self-hosted-x64]` and seven for `ubuntu-latest`:

```text
run 45969747799 — every job of the run, grouped by the label class it asked for
  5x self-hosted,self-hosted-x64 -> in_progress=2 queued=3      test (b) (d) (f) (h) (j)
  7x ubuntu-24.04               -> completed=5 in_progress=2
 16x ubuntu-latest              -> completed=11 in_progress=1 queued=4
```

Every sentence above that says "off by default", "4 of 9", or "no required leg is pinned to the
pool" describes the SHIP state and the shard set as it stood at 9 shards. Both moved without the
prose moving with them: the variable was set 2026-11-18, and `config/ci-surfaces.yml::fast_shards`
is now **12**, which silently added `test (j)` to the pool-routed set — the departure-count drift this
page has been corrected for once already (#13596), one layer over.
`tests/test_ci_runner_x64_install.py::test_the_pool_split_rows_are_counted_and_named_in_the_departure_record`
now derives the pool-routed set from the real selector (`fast_matrix_include(..., routing="pool-split")`)
and reds when the record disagrees, which is why "4 of 9" above reads "5 of 12".

### Ask 1's capability list — MEASURED GREEN on pool hardware

Ask 1 of #10237 waits for *"docker available, the FalkorDB image pullable, `uv sync --extra
embeddings --extra parity` working, and a representative test file green"*, taken on a NON-required
canary. The canary (`repo-harnesses`) can discharge SCHEDULING only — it runs stubbed shell harnesses
with no docker, no `uv`, no pytest, no DB. The capability list itself is measured on the class the
required legs actually run in, and it is green:

`test (b)` — job `140402179039` (run `45967751519`), runner **`pi-runner-x64-6`**, labels
`["self-hosted", "self-hosted-x64"]`, `conclusion: success`, 18 m 50 s:

| proof item | evidence in that job's own log |
| --- | --- |
| docker available | `#6673 starting passworded service from falkordb/falkordb-server:v4.20.6` — a container was started on the box |
| FalkorDB image pullable | `#6673 image falkordb/falkordb-server:v4.20.6 already present locally (requested …)` → `#6673 provisioned …` |
| `uv sync` incl. the extras | step `Install package + test extras` = **success** |
| a representative test file green | `= 4280 passed, 85 skipped, 1 xfailed, 16 warnings, 241 subtests passed in 965.72s (0:16:05) =` |

The live-FalkorDB guard also ran and passed (`Skip-fail guard: live-FalkorDB tests must run, never
skip (#1436)` = success). That step is what makes this a GREEN and not an empty one: it reds if the
DB is absent and the DB-backed tests skipped silently.

### ⛔ The residual this does NOT close: capability is not headroom

Three pool legs completed green in the same hour, each cited with the run it actually ran in — `test (b)` on
`pi-runner-x64-6` (run `45967751519`) and `test (d)` on `pi-runner-c5-x64-3` (run `45964954107`), `test (b)`
on `pi-runner-c5-x64-4` (run `45964252900`) — and **one was killed at its own watchdog with ZERO test failures**:

```text
job 140392397172  test (b)  pi-runner-cell3-x64-1  conclusion: failure
  WATCHDOG: pytest killed after 28m (3856 passed, 0 failed, 0 errored so far)
  runner class 'self-hosted' (pi-runner-cell3-x64-1/Linux-X64)
```

28 m was that shard's committed budget — `WATCHDOG_HEADROOM` 2.0x its estimate, above the 19 m
floor — and every one of the twelve fast rows currently derives **27 m** (11 rows at 28 m when that kill was recorded). The same shard finished in
**16 m 05 s of pytest** on `pi-runner-x64-6`, so this is not the class: it is ONE box taking about
twice as long under load, killed at 88% of its population.

The budget is per-SHARD and class-blind by construction (`tools/ci_selection.py::shard_watchdog_minutes()`
takes the estimate and nothing else), and the repair is deliberately NOT a bigger budget: sizing for
the slowest box needs >55 m (`WATCHDOG_CEILING_MIN`) on a required leg, and a budget built for the
slowest class would also let a genuinely hung HOSTED leg hold the aggregate red for 55 m — the
regression #6135/#6145 exists to prevent. The leg names its own class and its own kill, so the red is
attributable rather than silent; what it is not is free, because the rail merges with `--admin` and
any red on the PR's tree blocks that head until it is re-run.

⚠️ **The 2026-11-18 engagement was itself an unrecorded adoption (restored to hosted-only 2026-12-20), and this page does not ratify it.** The only
recorded decision on this departure is #6897 (2026-10-30): *"Making the pool a primary class for those
legs is still **this issue's decision** … it is not a side effect of #10186, which ships the split off."*
The variable measured above (`CI_SHARD_ROUTING=pool-split`, 2026-11-18) **was** that adoption already
running in production at that measurement, and the 28 m kill recorded in this section is #6897's own precondition — "a pool
job wall within ~1.2× hosted on these rows" — coming out unmet. So the engagement is a state this page
*records* because it is live and its cost is real; the decision that would authorise it belongs to issue #6897, and the measurement is relayed there
(2026-11-27) rather than assumed here.

## Measured 2026-12-20 — #15293: split-mode window deadlock fixed, unratified engagement restored

`#15293` (P1) recorded `python-ci-gate` never posting because the live
`CI_SHARD_ROUTING=pool-split` engagement pinned required fast shards
(`test (b)`, `(d)`, `(f)`, `(h)`, `(j)`, `(l)`, `(n)`) to `[self-hosted,
self-hosted-x64]`, a class with no GitHub-hosted half. Two defects, both fixed:

- **The engagement was an unrecorded adoption.** The recorded decision is the
  fallback-only pool and the hosted-only default (`#6897` / `#10186`); the repo
  variable set 2026-11-18 was never authorised on `#6897`. Restoring the
  recorded default is `hosted-only`; measured 2026-12-20 the repo variable now
  reads `hosted-only`, so every required fast row keeps `ubuntu-latest`
  (GitHub-hosted or the fallback pool) with a hosted half that can answer the
  check — unlike a pool-only pin, which can only wait for the pool.
- **Split mode also had a max-parallel window deadlock independent of pool
  state.** GitHub admits the first `strategy.max-parallel` rows of the emitted
  matrix; a pool-only leg waiting for a runner still holds its slot (measured
  2026-12-10 on `#15719`, run `48441251554`: three pool legs filled the
  three-wide window and every later `ubuntu-latest` leg sat queued while hosted
  capacity was idle). `tools/ci_selection.py::fast_matrix_include` now emits
  every hosted-label row BEFORE every pool-only row under `pool-split`, so a
  re-enabled split can delay only its own pool rows and never the hosted half.
  The default emission is unchanged and the split remains opt-in and off; this
  does not reopen `#6897`'s decision.

Correction to the dated 2026-11-27 record above: its sentence "which is why '4 of 9'
above reads '5 of 12'" is superseded by this record — the page now reads 9 of 19
(9 pool rows of 19 required legs).
