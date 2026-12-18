<!-- research-path: https://github.com/daniel-ospina/tortoise/issues/10647#issuecomment-research -->
<!-- plan-review: cycles=1, status=clean, version=2.3.0 -->

# Issue #10647 — a pending run with ZERO jobs forever: prove and name the unborn pending-leg run

## Problem (re-measured 2026-12-18, not inherited from the body)

The body's original "sixth state in `tools/ci_queue_health.py`" was written
2026-11-02. Since then other PRs landed parts of it: #10762 names a zero-job run at
the head, #12037/#12046 put the `pending`/`requested` legs into the wait population,
and #13825/#13836 proved the `queued`-leg never-dispatched runs dead and excluded
them.
What is left is the exact residual recorded in
`docs/plans/2026-11-19-issue-13825-never-dispatched.md` §10.11 (lines 542-547):

> a pending-leg run with zero job records that its `updated_at` moved on is still
> counted as a waiter. Removing that needs a decidable signal this tool does not
> have (a job-less pending run's concurrency holder), and the arm for it would have
> to be a new probe, not a new predicate.

Measured live on 2026-12-18: `Python CI` run `42062387969` (branch
`combine/A-20261104`, `pending`, attempt 1, **0 jobs**, created 2026-11-05T16:14:34Z)
is the oldest wait witness. `ci_queue_health.py --json` returns
`PR-STARVED(queued=23, pr_running=0, pr_queued=18, pr_pending=3, oldest=3709645s,
never_dispatched=2)` with `congests_pr: true` — permanently, because no amount of
waiting will produce a job for that run. No other non-terminal run of the same
workflow+branch exists, so its concurrency group is provably unoccupied: it is this
issue's admission-stage "unborn" shape, not a concurrency hold.

## Change

`tools/ci_queue_health.py`:

1. `QueuedRun` carries `head_branch`, `status`, and `unborn: bool | None`.
2. `read_health` adds a bounded pending-leg probe phase (`--max-unborn-probes`,
   default 5, `--unborn-probe-deadline`, default 30 s): for each PR-event run in the
   `pending`/`requested` legs that is aged `>= UNBORN_MIN_AGE_SECONDS` (5400 s, pinned
   to the same calibration as `NEVER_DISPATCHED_MIN_AGE_SECONDS` /
   `ci_check_repair.ZERO_JOB_MIN_AGE_S`), has a reported attempt, a non-empty
   `head_branch`, and NO other non-terminal run of the same workflow+branch in any
   read leg (the concurrency-holder discriminator), read its job count. A MEASURED
   integer `0` proves it unborn. Probe failure abstains (`unread`); budget/deadline
   abstention is reported (`unprobed`); any truncated feed abstains (no absence claim
   off a cut feed).
3. An unborn run is excluded from `wait_runs` (so it cannot pin `oldest`/PR-STARVED
   forever), and its exclusion is named verbatim on the state line:
   `NO-VERDICT-WILL-ARRIVE(run <id>, <status>, 0 jobs, <age>s)`.
4. New verdict `NO-VERDICT-WILL-ARRIVE` (exit 0, warned): when no live PR wait
   remains and at least one pending-leg run is proved unborn, and whenever an `OK`
   would otherwise be reported with `pr_no_verdict > 0` (`unborn > 0` makes `OK`
   unavailable). `congests_pr` stays `None`; `congests_pr_apart_from` mirrors the
   `PR-NEVER-DISPATCHED` guarded clearance so the per-PR zero-job repair stays alive.

`tools/ci_check_repair.py`:

1. `queue_congestion_apart_from_measured` recognises the new verdict token so a
   `NO-VERDICT-WILL-ARRIVE` reading does not escalate every window to exit 1; the
   token is duplicated and pinned by a vocabulary test like the existing one.

## Alternatives considered

- **Exclude the pending leg on zero jobs alone (drop the probe):** rejected — #13825
  measured that a pending run held by a concurrency group also has 0 jobs (4 of 4
  sampled); that is a false proof on the destructive path. The holder probe is what
  makes zero jobs decidable.
- **Name only, keep the run in `wait_runs`:** rejected — the 43-day zombie would
  still pin `oldest=3709645s` and PR-STARVED/congests_pr forever; the issue's
  "unborn > 0 must make OK unavailable" only has content if the unborn run is
  separated from the ordinary wait population.
- **Add `workflow_dispatch` to `python-ci.yml`:** rejected as the primary fix — it
  is a manual remedy for one run and changes the workflow trigger surface; the
  diagnosis instrument gap is what this issue owns.

## Wiring

| Surface | Consumer | What changes |
|---|---|---|
| `tools/ci_queue_health.py` `read_health` | `main()`, `tools/ci_check_repair.py::read_queue_health` | new bounded probe phase + `max_unborn_probes`/`unborn_probe_deadline` kwargs |
| `classify_queue` / `QueueHealth` | `ci_check_repair` congestion gate, workflow annotation | new verdict, `pr_no_verdict`, `no_verdict_ids`, `no_verdict_runs`, abstention counts, state-line tokens |
| `ci_check_repair.queue_congestion_apart_from_measured` | `classify()` zero-job repair gate | accept `NO-VERDICT-WILL-ARRIVE` |
| `.github/workflows/ci-queue-health.yml` | scheduled run | warns on `NO-VERDICT-WILL-ARRIVE` (count/exclusion statement) and reports seven exit-0 shapes |

## Tests

`tests/test_ci_queue_health.py`:

- unborn proof requires zero jobs + no holder + age floor + untruncated + head_branch
  (each condition's absence abstains, mutation-provable);
- holder present → not unborn (the #9955/#14905 shape);
- state line names `NO-VERDICT-WILL-ARRIVE(run <id>, pending, 0 jobs, <age>s)` verbatim;
- unborn > 0 makes `OK` unavailable; ≥1 proved-unborn run → `NO-VERDICT-WILL-ARRIVE`
  exit 0 (the verdict does not claim the wait population is empty — a live waiter
  still reads in `oldest=`/`pr_queued`/`pr_pending`);
- probe budget/deadline truncation note;
- `congests_pr_apart_from` clearance.

`tests/test_ci_check_repair.py`:

- vocabulary pin for the new token;
- `queue_congestion_apart_from_measured` returns True on a `NO-VERDICT-WILL-ARRIVE`
  reading and None on a cut feed.

### Review Scope Contract

**Class:** gate-enforcement
**Risk surface** — what this change can break, each with the check that would catch it:

- R1 an unborn proof excludes a run that is genuinely still waiting, silencing the alarm or authorising a cancel → each eligibility guard tested by removing it (holder, truncation, attempt-reported, head_branch, age floor, measured int 0); unprobed/unread stay waiters
- R2 existing readings change byte-for-byte → existing `tests/test_ci_queue_health.py` suite stays green (new tokens emit only when a proof exists or a probe pass abstained)
- R3 the zero-job repair deadlocks/escalates on the new verdict → token pin + `queue_congestion_apart_from` / `queue_congestion_apart_from_measured` tests
**Threat classes:** T1 proof-from-absence on a cut/unread leg (must abstain → waiter); T2 proof-by-count alone without the concurrency-holder discriminator (must not exclude)
**Out of scope — must NOT be raised:**
- pre-existing defects outside the diff · style/prose preference with no behaviour change
- architectures the plan did not propose · incidental test/fixture shape
- `status=waiting`/`action_required` legs are not read by this tool (pre-existing documented scope, recorded as a residual)
**Acceptance:** every `R<n>` has its named evidence, and no open item remains on the declared surface.
