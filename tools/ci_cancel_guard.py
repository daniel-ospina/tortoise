#!/usr/bin/env python3
"""ci_cancel_guard.py — the gate in front of `POST /actions/runs/<id>/cancel`.

⛔ WHY THIS EXISTS (measured 2026-11-04, daniel-ospina/tortoise).
Two `queue-dequeue` lanes were dispatched to cancel `SUPERSEDED` queued runs. In
the window from 13:15Z, 42 runs were `cancelled`; 5 of them sat on a head that
WAS the open PR's current head, and one of those (`41840910128`, PR #10668,
`d5faf9ea07`) was cancelled **4 s after it was created** with no successor run
at its sha and no tool in this repo that would have authorised it. A cancelled
run can never produce a completed verdict, so a single wrong cancel re-arms the
`BLOCKED-CI-UNTESTED` outage #10753 exists to close.

⛔ THE RULE, AND WHY IT IS EXECUTABLE HERE RATHER THAN WRITTEN IN A BRIEF.
A rule in a brief binds only the lanes that read it, and the failure is a
*decision made from a stale reading* — which no prose prevents. So the rule is a
program that refuses:

  PERMIT a cancel only when ALL of these hold, measured in ONE shot:
    1. the run is `queued`/`pending`/`waiting`/`requested` (never `in_progress`)
       — all four are documented run statuses GitHub itself sets, and this clause
       must name every member of `CANCELLABLE_STATUSES`: a rule that omits one
       leaves a value the code allows that the stated rule does not (`requested`
       was omitted once — round-7 review F2);
    2. NO UNFINISHED job of it has STARTED — decided by WORK, never by a
       timestamp (a `queued` run whose JOB is still in flight is a run whose work
       would be DESTROYED — 32 of the 42 cancels in that window had started jobs).
       A job that has `completed` is FINISHED, so it is not work at risk: the
       measured wedge is a superseded run with 30 `completed` jobs and ONE
       unclaimed queue-waiter (`python-ci-gate`) holding the PR's concurrency
       group (#12437, measured 2026-11-13 on run 43460904804).
       ⛔ A STAMPED `started_at` IS NOT EVIDENCE OF WORK: GitHub stamps it when
       the job is QUEUED, so a job no runner has ever claimed carries it too.
       The predicates are `job_has_started()` — a runner assigned, or the job
       completed, or a conclusion present, or a status outside the unstarted set
       (four arms, ORED; the `conclusion` arm arrived with rev12421 review cycle 4
       F2 — `job_has_started`'s own strictness paragraph is what promised that arm
       while the code never read the field) — and `job_at_risk()`, which asks that
       question of the job's UNFINISHED work: a job whose status is literally
       `completed` is finished and cannot be destroyed by a cancel. Reading
       `started_at` here made this guard refuse EVERY run it was given, i.e. an
       inert enforcer with a dead permit path (#11045);
    3. the branch is not the default branch (a `main` push run is never
       superseded — main's history is what shipped);
    4. exactly one OPEN PR owns (head repository, branch) and its head repository
       is THIS repo — a branch name is not an identity, so two PRs on one branch,
       a fork's head, or no PR at all are all unprovable and refuse;
    5. `run.head_sha` is NOT that PR's `headRefOid` — the two shas are printed
       either way, so a refusal is auditable;
    6. the comparison was made LESS THAN `MAX_COMPARISON_AGE_S` (60 s) before
       the POST — the age is measured around the read pair and re-checked in
       `main` immediately before `act`. A decision table built minutes ago is a
       decision about a different queue; this is the TOCTOU that produced the
       defect — the reading and the POST must be one act.

  Every other outcome REFUSES. A surface that cannot be read is fail-closed
  (exit 2), never "assume superseded".

⛔ WHAT THIS GUARD DOES *NOT* PROVE. It proves "this run is not the head the PR's
open PR points at, as of ≤60 s ago". It does not walk ancestry, so it cannot tell
a superseded head from a *sideways* one; and it says nothing about whether the
head still has a live run of the same workflow elsewhere (a concurrency supersede
leaves one, and cancelling then is still correct — the replacement is the verdict).
`scripts/ci-queue-hygiene.sh` (agent-infra) owns the multi-run queue sweep; this
guard owns the single SUPERSEDE act. ⛔ It is the only GATED path, not yet the only
path: THREE other call sites in this repo POST the same endpoint on their own
decisions and none routes through here — `tools/ci_queue_health.py::cancel_run` (a
FLOOD trim limited to `finding-provenance` `issue_comment` runs),
`tools/ci_check_repair.py::_cancel` (a re-read zero-job stall that then reruns the
same head), and `tools/run_reaper.py` (a verified-in-progress wedge) — plus
agent-infra's sweep, which is not in this index (four in total). Wiring them in is
the follow-up.

⛔ CLAUSE 2 ASKS "IS ANY WORK STILL AT RISK?", NOT "HAS ANY JOB STARTED?" (#12437).
The narrower question was a declared gap: it refused a FINISHED job, and so refused
the dominant shape of a superseded concurrency-group holder. MEASURED 2026-11-13:
run `43460904804` — 30 jobs `completed`, 1 `python-ci-gate` `queued` with
`runner_name: ""` and `steps: 0` — refused with "job(s) already started (30 of
31)", while clauses 1/3/4/5 all held, and across 27 live dry runs that minute the
verdict was 0 PERMIT. A run in that state is what holds the concurrency group
while the LIVE head's run sits `pending` with ZERO jobs, so the required
`python-ci-gate` never starts (`python-ci.yml` keys its group on
`${{ github.ref }}` = `refs/pull/N/merge`; `cancel-in-progress` only cancels
`in_progress` runs, never a `queued` predecessor — tortoise#9955, #11446, #11126,
#10905). `job_at_risk()` therefore refuses only on UNFINISHED work that has
started: an `in_progress` job, a runner-assigned unfinished job, or a row whose
status/evidence is contradictory or unreadable all still REFUSE. Pinned by
`test_a_COMPLETED_matrix_with_one_unclaimed_waiter_is_PERMITTED` and its inverse.

⛔ THE SWEEP (`--sweep`) AND WHY IT IS SCHEDULED. A per-run gate does not act by
itself, and nothing in this repo cancelled a superseded `queued` predecessor, so
tortoise#10905 reproduced for weeks with every instrument reporting it. The
`sweep` mode reads the unfinished PR-event runs, pre-filters candidates from the
LIST — a superseded run of this repo on a branch owned by exactly one open PR,
ONLY while a run of the same workflow+branch at that PR's LIVE head sits `pending`
(waiting for the group) — and calls the SAME gate. It is scheduled by
`.github/workflows/ci-queue-health.yml --sweep --apply` every 20 minutes, bounded
by `--max` per pass. ⛔ The list is an index only: every candidate is re-decided by
`evaluate()` on fresh single-run reads inside the 60 s window before any POST; a
candidate that has already settled is never selected; a run whose PR is MERGED or
CLOSED, or whose branch is not owned by exactly one open PR, is REFUSED by clause 4
exactly as before; and a superseded run with NO live pending waiter is not offered
(that is queue hygiene, not this wedge — see `sweep_candidates`).

⛔ THE `started_at` MISREADING WAS CROSS-CHECKED AT ALL THREE (#11045 item 3,
2026-11-13). Only `tools/run_reaper.py` carried it, and it is fixed in the same
commit (`job_work_start`). The other two read no work-start signal at all:
`ci_queue_health.py::cancel_run` is a bare POST over a workflow/event allow-list,
and `ci_check_repair.py::_cancel` re-reads the run and refuses unless the status is
queued AND the job count is a MEASURED zero — zero jobs means there is no job row to
misread. So the defect was in exactly two of the four sites, not one and not all.

Usage:
  uv run python tools/ci_cancel_guard.py <run-id> [--repo owner/name] [--apply] [--json]
  uv run python tools/ci_cancel_guard.py --sweep [--max N] [--repo owner/name] [--apply] [--json]
  uv run python tools/ci_cancel_guard.py --self-test

  --apply        issue the cancel (default is a DRY RUN that only decides)
  --sweep        judge every superseded predecessor that HOLDS a live head's pending
                 run (an index of candidates, not a decision) and act on each
                 PERMIT; each run is re-decided in full by the same gate. Bounded by
                 --max (default SWEEP_DEFAULT_MAX, ceiling SWEEP_MAX_CEILING) per
                 pass. `--fake-elapsed` is refused with `--sweep`.
  --max N        the number of candidate runs one --sweep pass may evaluate
                 (a terminal /cancel refusal does not consume this budget; a
                 pass evaluates at most SWEEP_MAX_CEILING candidates total)
  --repo         owner/name (default: this repo)
  --max-age S    the comparison window in seconds (default 60; do not raise it
                 to make a slow read pass — re-measure instead). A value above
                 60 is REFUSED (64): the window is the only gate between a
                 verdict and the POST, so it is not caller-widenable.
  --self-test    run tests/test_ci_cancel_guard.py

Exit (single run):
      0 = permitted (and, with --apply, the cancel landed)
      3 = REFUSED (the run may not be cancelled; the reason names which clause)
      2 = FAIL-CLOSED (a surface could not be read; nothing was cancelled)
      1 = the cancel POST failed (nothing is claimed about the run's state)
     70 = `--self-test` ran and the guard's own suite is RED
     64 = usage error

Exit (--sweep):
      0 = the sweep completed; every cancel POST it issued was accepted and the
          run was OBSERVED `completed` — EXCEPT a candidate whose `/cancel` the
          API refused TERMINALLY (the frozen zero-job residue, #12906), which is
          recorded as `terminal_refusal`, counted in the JSON `terminal_refused`
          list and the summary line, and is deliberately not an alarm (nothing
          permitted is also 0 — the JSON names every run it read)
      1 = at least one cancel POST failed, or an accepted cancel was observed
          still non-completed after the force-cancel fallback — the run may
          still hold its concurrency group (the JSON names which)
      2 = a surface could not be read (the feed, the open-PR map, a candidate's
          decision read, or a post-cancel settle read) — no run is claimed to
          have been released on that basis

⛔ Every code above is distinct ON PURPOSE. `1` means "a cancel was attempted and the
POST failed"; pytest's own `1` ("a case failed") therefore may NOT be returned from
`--self-test`, or a caller switching on the exit code cannot tell a red suite from a
failed cancel. `70` is `EX_SOFTWARE` (sysexits) — this tool's own software is wrong —
and collides with no pytest code either (pytest's `5` is "no tests collected").
"""
from __future__ import annotations

import sys

# #5128 (same class as every other tools/ entry point): refuse a <3.12 interpreter
# HERE, before the rest of the imports, so a stale local `python3` fails LOUDLY with a
# remedy instead of with whichever 3.12-only construct happens to trip first — an
# unattributed `AttributeError` while the docstring above tells the operator to run it.
# Exit 70, not 1: `1` means "the cancel POST failed", and `2` is FAIL-CLOSED for an
# unreadable SURFACE; refusing to run on this interpreter is neither.
if sys.version_info < (3, 12):  # noqa: UP036 -- intentional RUNTIME guard
    print(f"tools/ci_cancel_guard.py requires Python >= 3.12 (got "
          f"{sys.version_info[0]}.{sys.version_info[1]}) -- run it as "
          f"`uv run python tools/ci_cancel_guard.py`", file=sys.stderr)
    raise SystemExit(70)

import argparse
import json
import math
import os
import re
import subprocess
import time
from typing import Any

MAX_COMPARISON_AGE_S = 60
#: Re-measure at most this many times when a read pair straddles the window. A
#: read pair is two `gh` calls, so a straddle is rare; a run that cannot be
#: measured inside the window without re-reading is a slow network, not a reason
#: to act on a stale comparison.
MAX_REMEASURE = 3
DEFAULT_REPO = "daniel-ospina/tortoise"
#: Run statuses a cancel may act on. EVERY member must be named by clause 1 of the
#: module docstring — pinned by `test_the_docstring_rule_names_every_cancellable_status`,
#: because a rule narrower than the code is how `requested` went unlisted once.
CANCELLABLE_STATUSES = frozenset({"queued", "pending", "waiting", "requested"})
#: A commit OID as GitHub emits it: 40 hex (SHA-1) today, 64 if SHA-256 repos arrive.
#: Anything else — an abbreviation, `unknown`, a placeholder — is NOT a head, and two
#: non-OIDs must never be "compared": `"a7ba718" != "a7ba718e84…"` is True, which
#: reads as "the head moved on" and permits a cancel of the actual head (round-5
#: review). Fail closed instead.
_OID_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$", re.IGNORECASE)
#: A job that has NOT started can only be in one of these. The polarity is an
#: ALLOW-LIST, not a deny-list: an unrecognised job status must read as "may have
#: started", never as "no work to destroy" — the same allow-list rule the rail's
#: check-run reader uses (a status GitHub has not documented yet falls through a
#: deny-list silently).
#:
#: ⛔ THIS SET IS NECESSARY AND NOT SUFFICIENT (#11045). A job whose status is in
#: here can still have been claimed by a runner, so `job_has_started()` refuses on
#: ANY of four signals (runner assigned, completed, conclusion present, begun
#: status); a status-only test would be a deny-list of one field.
UNSTARTED_JOB_STATUSES = frozenset({"queued", "waiting", "requested", "pending"})
PR_LIMIT = 500
#: The test seam, as a COMMAND-LINE argument only. ⛔ There is deliberately no
#: environment variable: acting on a stale comparison is the defect this tool exists
#: to prevent, and an ambient knob is indistinguishable from configuration.
_FAKE_ELAPSED_SEAM = "--fake-elapsed"


class Unreadable(Exception):
    """A surface the decision depends on could not be read COMPLETELY."""


def gh_bin() -> str:
    return os.environ.get("GH_BIN", "gh")


def _gh(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([gh_bin(), *args], capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:  # pragma: no cover - transport
        raise Unreadable(f"{gh_bin()} {args[0]}: {exc}") from exc


def gh_json(args: list[str], timeout: int = 60) -> Any:
    proc = _gh(args, timeout=timeout)
    if proc.returncode != 0:
        raise Unreadable(f"{' '.join(args[:3])} → {(proc.stderr or proc.stdout).strip()[:200]}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise Unreadable(f"{' '.join(args[:3])} → unparseable JSON: {exc}") from exc


# --------------------------------------------------------------------------- surfaces
def read_run(repo: str, run_id: int) -> dict[str, Any]:
    data = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}"])
    if not isinstance(data, dict) or not isinstance(data.get("head_sha"), str) \
            or not data.get("head_sha", "").strip():
        # An absent head is nothing to compare, and cancelling on an unknown is
        # the fail-open direction. A NON-STRING head is the same defect one shape
        # further out (VGATE cycle 3 residual): `12345 == "<sha>"` is simply False,
        # so a non-string head would sail through the equality check into PERMIT.
        raise Unreadable(f"run {run_id} carries no usable head_sha")
    return data


def read_jobs(repo: str, run_id: int) -> list[dict[str, Any]]:
    data = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"])
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise Unreadable(f"run {run_id} jobs could not be read")
    if "total_count" not in data:
        # "Absent field defaults to a match" is the shape the head_repository arm
        # already had to close; the job list is the clause that protects running work
        # (review cycle 1, R5).
        raise Unreadable(f"run {run_id} jobs payload carries no total_count")
    total = data.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool):
        # `1.0` and "5" both pass `isinstance(total, int)` in neither direction and
        # would silently disable the partial-list refusal below (cycle 3 residual).
        raise Unreadable(f"run {run_id} total_count is not an integer ({total!r})")
    if total < 0 or total > len(jobs):
        # Partial job list: "no job started" would be a claim about a list we did
        # not read. Refuse rather than under-count.
        raise Unreadable(f"run {run_id} job list is partial ({len(jobs)} of {total})")
    return jobs


def job_has_started(job: dict[str, Any]) -> bool:
    """Has this job actually done any work? PURE, and deliberately NOT age-based.

    ⛔ `started_at` IS NOT AN INPUT, AND THAT IS THE WHOLE POINT (#11045). GitHub
    stamps `started_at` when the job is QUEUED, not when a runner picks it up, so
    every job of a never-run workflow carries it. The guard's previous clause read
    `j.get("started_at") or …`, which therefore refused EVERY run it was ever given
    — including runs about to be cancelled correctly — and its PERMIT path was dead
    code: an instrument that reads as protection and is in fact an inert enforcer.

    MEASURED 2026-11-13 on daniel-ospina/tortoise, across the 63 non-completed runs
    that had jobs at that moment: **19** carried `started_at` on EVERY job while
    `runner_name` was empty on every job and every status was `queued`/`pending` —
    no runner had claimed any of them, and the old clause refused all 19 with
    "job(s) already started (N of N): cancelling would destroy the work".

    The four signals, ORED, each of which alone means work may be lost:
      1. `runner_name` non-empty — a runner HAS claimed the job (the direct
         evidence `started_at` was standing in for);
      2. `completed_at` non-null — it ran and finished. ⛔ `is not None`, NOT a
         truthiness test (rev12421 review cycle 4 F3): an empty-string stamp is a
         contradictory payload and reads as FINISHED, which is the REFUSE side;
      3. `conclusion` non-null — GitHub sets a conclusion only on a job that RAN,
         so a queued-by-status row carrying one is contradictory and refuses
         (rev12421 review cycle 4 F2: this docstring promised that arm and the code
         never read the field, so `status: queued` + `conclusion: "success"` was
         CANCELLED — benign direction, but a guarantee stated and not given);
      4. `status` outside `UNSTARTED_JOB_STATUSES` — an allow-list, so an
         unrecognised status reads as started.

    The strictness is the point: a job can only be declared untouched when it is
    queued-by-status AND unclaimed AND unfinished. Anything unreadable, unknown or
    contradictory falls on the REFUSE side, which is the direction that cannot lose
    a verdict — so an ABSENT or non-string `status` reads as started rather than
    raising (membership on an unhashable status would `TypeError` out of a pure
    predicate, and a second caller would inherit that as an aborted pass).

    ⛔ `steps` IS DELIBERATELY NOT READ HERE, AND THE ASYMMETRY WITH
    `run_reaper.job_work_start` IS INTENTIONAL (#12421 review, cycle 1 F2). That
    function reads `steps` because its question is WHEN this attempt's work began;
    this one's question is whether the RUN's work is still at risk, and a `steps`
    list on an UNCLAIMED job belongs to a PREVIOUS attempt, whose work is already
    gone — what a cancel would destroy is the requeued attempt, and no runner has
    claimed it. Both tools gate `steps` the same way (it can never establish that a
    job began); only the clock uses them. Pinned by
    `test_a_requeued_unclaimed_job_with_steps_is_PERMITTED`.

    ⛔ AND THE `runner_name` ARM STAYS HERE EVEN THOUGH `run_reaper.job_work_start`
    NO LONGER READS THE FIELD (rev12421 review cycle 4 F1, closed in cycle 5). The
    two tools point in opposite directions on purpose: a claim is not a work CLOCK
    (so the reaper must not cancel on it), but it IS evidence that work may be at
    risk (so the guard must not cancel over it). A claim therefore refuses here and
    is clockless there; both answers fail safe.

    ⛔ AND THE `runner_name` ARM IS A THREE-WAY, NOT A TRUTHINESS TEST (rev12421
    review cycle 5, I3). GitHub types the field as a string and sends `""` for "no
    runner", so `""`, `None` and an ABSENT field are the only permit shapes. Every
    OTHER value refuses: it is either a claim (`"pi-runner-x64-1"`) or UNREADABLE
    (`" "`, or a degraded dict/list/int/bool), and `truthiness` let the unreadable
    half through — contradicting the strictness paragraph above. Measured on the
    truthiness form: `runner_name: []`, `{}`,
    `0` and `False` all returned False ("untouched") for a `queued` job, i.e. the
    guard would CANCEL on a payload it could not read.
    """
    runner = job.get("runner_name")
    if runner is not None and runner != "":
        return True
    if job.get("completed_at") is not None:
        return True
    if job.get("conclusion") is not None:
        return True
    status = job.get("status")
    if not isinstance(status, str):
        return True
    return status not in UNSTARTED_JOB_STATUSES


def job_at_risk(job: dict[str, Any]) -> bool:
    """Is this job's WORK still in flight, i.e. would a cancel destroy it? (#12437)

    THE QUESTION CLAUSE 2 IS FOR, and it is narrower than `job_has_started`.
    `job_has_started` answers "did this job ever run?" — and a job that has
    `completed` DID run, but its work is FINISHED: cancelling the run cannot
    destroy a job that already concluded. Counting a `completed` job as work at
    risk refused the dominant shape of a superseded concurrency-group holder
    (MEASURED 2026-11-13 on run 43460904804: 30 `completed` jobs + 1 `queued`
    `python-ci-gate` with `runner_name: ""` — refused "job(s) already started
    (30 of 31)", 0 PERMIT across 27 live dry runs), which is the shape that holds
    the PR's concurrency group so the live head's run never expands (#10905,
    #9955, #11446, #11126).

    PURE, and fail-closed in the same direction as `job_has_started`:
      * a job whose status is literally the string `completed` is FINISHED → not
        at risk, whatever its `runner_name` now reads (GitHub keeps the field on
        a completed job) or whichever conclusion it carries;
      * ANY other job for which `job_has_started` is True is UNFINISHED work that
        started → at risk (an `in_progress` job, a runner-claimed still-`queued`
        job, a row carrying `completed_at`/`conclusion` while its status still
        says queued — contradictory evidence refuses);
      * an unrecognised / non-string status is not the string `completed` → at
        risk (never fall through a deny-list);
      * a run whose jobs are ALL `completed` has NO job at risk → permitted, as
        it must be: every job finished and the run object merely still reads
        `queued`.
    """
    if not job_has_started(job):
        return False
    status = job.get("status")
    return not (isinstance(status, str) and status == "completed")


def read_pr_map(repo: str) -> dict[tuple[str, str], list[tuple[int, str]]]:
    """(head repository, branch) → [(PR number, headRefOid)].

    ⛔ THE KEY IS THE HEAD REPOSITORY, NOT THE OWNER, and never the bare branch.
    A fork's `patch-1` and ours collide freely; an owner-keyed map cannot tell
    `o/r` from `o/r-fork`. A row whose head repository cannot be named is
    UNKEYABLE and refuses everything on its branch (it cannot be matched, so it
    must not silently decide).
    """
    prs = gh_json(["pr", "list", "--repo", repo, "--state", "open",
                   "--limit", str(PR_LIMIT),
                   "--json", "number,headRefName,headRefOid,headRepository"])
    if not isinstance(prs, list):
        raise Unreadable("open-PR list is not a list")
    out: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for p in prs:
        if not isinstance(p, dict):
            raise Unreadable("open-PR row is not an object")
        branch = p.get("headRefName") or ""
        sha = p.get("headRefOid") or ""
        number = p.get("number")
        # ⛔ BOTH OPERANDS OF THE EQUALITY MUST TYPECHECK (VGATE cycle 4). D1 guarded
        # `run.head_sha`; the PR side was left untyped, so `headRefOid: 12345` made
        # `run_sha == pr_sha` vacuously False and the guard cancelled a current head
        # it had printed as `12345`. A dict did worse: TypeError → exit 1.
        if not isinstance(sha, str) or not isinstance(branch, str) \
                or not sha.strip() or not branch.strip():
            raise Unreadable(f"open-PR row headRefOid/headRefName is not a string: {p!r:.200}")
        if not isinstance(number, int):
            raise Unreadable(f"open-PR row is missing a branch/head/number: {p!r:.200}")
        hrepo = p.get("headRepository")
        if hrepo is not None and not isinstance(hrepo, dict):
            raise Unreadable(f"open-PR row headRepository is not an object: {hrepo!r:.120}")
        full = (hrepo or {}).get("nameWithOwner") or ""
        if not isinstance(full, str) or full.count("/") != 1:
            # Unkeyable: record it against a sentinel key so the branch refuses.
            out.setdefault(("", branch), []).append((number, ""))
            continue
        out.setdefault((full.lower(), branch), []).append((number, sha))
    if len(prs) >= PR_LIMIT:
        # A capped list is not a complete list: a duplicate branch key past the cap
        # would be invisible, and the duplicate branch key is a REFUSAL arm.
        raise Unreadable(f"open-PR list hit the {PR_LIMIT} cap — refusing to reason about a "
                         "possibly truncated list")
    return out


# --------------------------------------------------------------------------- decision
def decide(repo: str, run_id: int) -> tuple[str, dict[str, Any]]:
    """Return (verdict, detail). verdict ∈ {PERMIT, CURRENT-HEAD, REFUSE}.

    One measurement, then the POST: the caller re-checks the age immediately
    before acting, which is the whole point (`evaluate` below).
    """
    run = read_run(repo, run_id)
    branch = run.get("head_branch") or ""
    run_sha = run["head_sha"]
    status = run.get("status") or ""
    if not isinstance(branch, str) or not isinstance(status, str):
        # A non-string here is unhashable at the PR-map key / the status set, which
        # raised TypeError -> exit 1 (documented as "the POST failed") instead of the
        # fail-closed 2 (review cycle 1, R3).
        raise Unreadable(f"run {run_id} head_branch/status is not a string")
    jobj = run.get("head_repository")
    if jobj is not None and not isinstance(jobj, dict):
        raise Unreadable(f"run {run_id} head_repository is not an object")
    head_repo = (jobj or {}).get("full_name") or ""
    if not isinstance(head_repo, str):
        raise Unreadable(f"run {run_id} head_repository name is not a string")
    detail: dict[str, Any] = {
        "run": run_id, "workflow": run.get("name"), "branch": branch,
        "run_sha": run_sha, "status": status, "head_repo": head_repo,
    }

    if not branch:
        return "REFUSE", {**detail, "why": "the run carries no head_branch"}
    if not head_repo:
        # ⛔ AN ABSENT head_repository IS NOT "OURS" (VGATE cycle 1, F1). The old
        # `if head_repo and ...` treated a missing field as a match, so a run whose
        # identity could not be read was judged on its branch name alone — the exact
        # "assume superseded" direction the module docstring forbids, and it defeated
        # the fork-head refusal whenever GitHub omitted the field.
        raise Unreadable(f"run {run_id} carries no head_repository — ownership is unprovable")
    if head_repo.lower() != repo.lower():
        return "REFUSE", {**detail, "why": f"foreign-head-repo({head_repo})"}

    repo_meta = gh_json(["api", f"repos/{repo}"])
    default_branch = (repo_meta.get("default_branch") or "") if isinstance(repo_meta, dict) else ""
    if not isinstance(default_branch, str) or not default_branch:
        raise Unreadable("default branch came back empty")
    detail["default_branch"] = default_branch
    if branch == default_branch:
        return "REFUSE", {**detail, "why": f"default-branch({default_branch}): never superseded"}

    if status not in CANCELLABLE_STATUSES:
        return "REFUSE", {**detail, "why": f"status({status}) is not cancellable "
                                            f"(allowed: {sorted(CANCELLABLE_STATUSES)})"}

    jobs = read_jobs(repo, run_id)
    if not all(isinstance(j, dict) for j in jobs):
        # A malformed row must not be read as "no job started" (cycle 3 residual:
        # `.get()` on a non-object raised AttributeError → exit 1, the POST-failed code).
        raise Unreadable(f"run {run_id} job list carries a non-object row")
    if any("status" in j and not isinstance(j["status"], str) for j in jobs):
        # The status is a set member, so a dict/list raises TypeError → exit 1, which the
        # exit table reserves for "the POST failed" (review round 3).
        raise Unreadable(f"run {run_id} job status is not a string")
    at_risk = [j for j in jobs if job_at_risk(j)]
    detail["jobs"] = len(jobs)
    detail["jobs_started"] = sum(1 for j in jobs if job_has_started(j))
    detail["jobs_at_risk"] = len(at_risk)
    if at_risk:
        return "REFUSE", {**detail, "why": f"job(s) started and UNFINISHED "
                                            f"({len(at_risk)} of {len(jobs)}): cancelling "
                                            "would destroy the work"}

    prs = read_pr_map(repo)
    key = (repo.lower(), branch)
    rows = prs.get(key, [])
    sentinel = prs.get(("", branch), [])
    if sentinel:
        # ⛔ THE SENTINEL REFUSES THE BRANCH, PERIOD (VGATE cycle 2, blocking). The
        # cycle-1 code refused only `if sentinel and not rows`, so an unkeyable PR row
        # (a DELETED fork's PR carries `headRepository: null`) was silently dropped
        # whenever a readable row existed on the same branch — and the guard reached a
        # POST while `read_pr_map`'s own invariant said the key "refuses everything on
        # its branch". Measured: rc=0 with one POST.
        return "REFUSE", {**detail, "why": "unkeyable-pr-head-repo: ownership unprovable"}
    if not rows:
        return "REFUSE", {**detail, "why": f"no-open-pr-on-branch({branch}): unprovable"}
    heads = {sha for _, sha in rows}
    if len(rows) > 1:
        # ⛔ ANY duplicate branch key refuses, not only one carrying two different
        # heads (VGATE cycle 1, F2). Two PRs on one branch cannot say which one the
        # run belongs to, and a branch name is not an identity — the code now matches
        # the clause the docstring states instead of the narrower one it happened to
        # implement.
        return "REFUSE", {**detail, "why": f"ambiguous-branch({branch}): {len(rows)} open PRs, "
                                            f"{len(heads)} different head(s)"}
    pr_number, pr_sha = rows[0]
    detail["pr"] = pr_number
    detail["pr_head"] = pr_sha
    if not pr_sha:
        return "REFUSE", {**detail, "why": "open PR carries no head sha"}
    if not _OID_RE.match(run_sha.strip()) or not _OID_RE.match(pr_sha.strip()):
        # Say it BEFORE the compare: two non-OIDs are not a comparison (round-5 review).
        # `"a7ba718" != "a7ba718e84…"` is True, which reads as "the head moved on" and
        # permits a cancel of the actual head.
        raise Unreadable(f"run {run_id} head {run_sha!r} / PR head {pr_sha!r} are not commit "
                         "OIDs — nothing can be compared")
    if run_sha.strip().lower() == pr_sha.strip().lower():
        # Normalised: an upper-cased or padded spelling of the SAME commit is the same
        # head, and a raw compare let it through to PERMIT + POST (review cycle 1, R4).
        return "CURRENT-HEAD", {**detail, "why": "run.head_sha IS the open PR's current head"}
    return "PERMIT", {**detail, "why": "run.head_sha is not the open PR's current head"}


def _elapsed_override(raw: str | None) -> float | None:
    """The declared test seam. Refuses a value it cannot honestly represent.

    ⛔ THE VALUE ARRIVES AS A PARAMETER, NEVER FROM THE ENVIRONMENT (round-4 review).
    With it read from `os.environ`, ANY caller could run
    `CI_CANCEL_GUARD_FAKE_ELAPSED_S=5 ci_cancel_guard.py <run> --apply` and issue a real
    POST on a reading of ANY age — clause 6, the anti-TOCTOU property this tool exists
    for, bypassed by a variable the comment below only *asked* operators not to set.
    This module's own thesis is that prose cannot prevent that (see the header): so the
    seam is a parameter, reachable only by an explicit `--fake-elapsed` on the command
    line, and no ambient environment can reach the check at all.

    ⛔ `nan >= 60` is False, so an un-validated seam made the ONLY staleness check
    vacuous (`--fake-elapsed nan` -> PERMIT + POST) while the audit line printed
    `comparison age: nans`. A negative value did the same and printed a negative age.
    Both are refused here, and `render` says UNMEASURED instead of printing a number the
    tool did not measure (review cycle 1, R1).

    ⛔ AND THE SEAM CANNOT REACH A POST AT ALL: `main` refuses `--fake-elapsed`
    together with `--apply` (exit 64) before `evaluate` is called, because the one
    thing this seam can do is satisfy the staleness comparison with a number it was
    handed. The seam stays useful for the READ path (rendering, `--json`, the dry
    run); it is not a way to act.

    The value is taken as the RAW STRING argparse handed over (not `type=float`), so a
    typo'd seam reaches THIS refusal instead of being rejected by argparse with the
    same exit code the exit table reserves for `a surface could not be read` — which is
    what made the round-3 pin vacuous (round-4 review, F2).
    """
    if raw is None or not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        # A typo'd seam must not be silently ignored: it would take the real path and
        # still be rendered as if the seam had been used.
        # ⛔ `ValueError`, NOT `Unreadable`: the caller's argv is wrong and no surface was
        # read. `Unreadable` means "a surface the decision depends on could not be read
        # COMPLETELY" and is what the readers raise; reusing it here would make a typo'd
        # seam indistinguishable from an unreadable GitHub, IN PROCESS — the same
        # argv-vs-surface conflation the CLI already refuses (review of #10963).
        raise ValueError(f"{_FAKE_ELAPSED_SEAM} {raw!r} is not a number") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{_FAKE_ELAPSED_SEAM} {raw!r} is not a representable age")
    return value


def evaluate(repo: str, run_id: int, max_age: int,
             fake_elapsed: str | None = None) -> tuple[str, dict[str, Any], float, bool]:
    """Decide, and refuse if the comparison is older than `max_age` when it is used.

    The age is MEASURED around each read pair inside this function: a pair that takes
    longer than `max_age` is re-measured (up to MAX_REMEASURE), and one that still
    does is returned with its over-window elapsed so `main` refuses it before the
    POST (there is deliberately no fresh measurement AFTER the last read — the
    comparison IS the reading, and re-reading again would just be another
    measurement of the same kind). Only `act` issues the POST, so no caller can
    skip the check by calling `decide` directly.
    """
    if not (0 < max_age <= MAX_COMPARISON_AGE_S):
        # ⛔ THE PREDICATE MUST BE TOTAL, AND `max_age > MAX_COMPARISON_AGE_S` IS NOT.
        # `nan > 60` is False, so a NaN window sailed through the ceiling; `elapsed <
        # nan` is False and `elapsed >= nan` is False, so EVERY staleness expression
        # downstream became vacuous and the verdict fell through to PERMIT (review of
        # #10963, measured in-process). That is precisely the mechanism this module
        # already documents for the age seam (`nan >= 60` is False, so an unvalidated
        # seam made the ONLY staleness check vacuous) — it was just left open on the
        # window side. Written as a positive range, `0 < max_age <= 60`, so NaN and a
        # negative window are rejected by the same clause rather than by luck.
        #
        # ⛔ THE BOUND LIVES WITH THE MEASUREMENT, NOT WITH ONE CALLER. THE WINDOW IS
        # THE ONLY GATE BETWEEN A VERDICT AND THE POST, so a caller-supplied window may
        # no more widen it than a caller-supplied age may satisfy it. `main` refuses a
        # widened `--max-age` with 64 BEFORE calling this function; this arm is the
        # in-process half, which this module's doctrine requires ("no caller can skip
        # the check by calling `decide` directly"). Measured without it: `evaluate(...
        # 10**6)` returns the identical widened PERMIT the pre-fix CLI produced.
        #
        # ⛔ `ValueError`, NOT `Unreadable`. `Unreadable` means "a surface the decision
        # depends on could not be read COMPLETELY" and is what the readers raise
        # (handled at the `evaluate` call as exit 2, and at `act` as exit 1). Nothing is
        # read here and no surface is at fault — the CALLER's contract is violated — so
        # reusing it would reintroduce, one layer down, the exact argv-vs-surface
        # conflation this module fixed for the typo'd `--fake-elapsed` (review of
        # #10963). A programming error should be loud.
        raise ValueError(
            f"max_age {max_age!r} is not a usable window — this guard acts only on a "
            f"measurement taken less than {MAX_COMPARISON_AGE_S}s ago, so the window "
            "must be a number in (0, 60]. A caller-supplied window may neither widen "
            "nor neutralise the staleness check")
    fake = _elapsed_override(fake_elapsed)
    if fake is not None:
        verdict, detail = decide(repo, run_id)
        return verdict, detail, fake, False
    for _ in range(MAX_REMEASURE):
        t0 = time.monotonic()
        verdict, detail = decide(repo, run_id)
        elapsed = time.monotonic() - t0
        if elapsed < max_age:
            return verdict, detail, elapsed, True
    return verdict, detail, elapsed, True


def act(repo: str, run_id: int) -> tuple[int, str]:
    proc = _gh(["api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/cancel"])
    if proc.returncode != 0:
        return 1, (proc.stderr or proc.stdout or "").strip()[:300] or "cancel POST failed"
    return 0, ""


def act_force_cancel(repo: str, run_id: int) -> tuple[int, str]:
    """`POST /actions/runs/<id>/force-cancel` — the endpoint that SETTLES a queued run.

    Measured in tortoise#9955 / #11126 / #11446: `POST /cancel` on a run whose
    remaining job is `queued` answers 202 and the run stays `queued` for minutes
    (or for ever), while `/force-cancel` settles it in seconds. Used ONLY as the
    fallback after `/cancel` was accepted and the run was OBSERVED still
    non-completed — never as a first choice.
    """
    proc = _gh(["api", "-X", "POST", f"repos/{repo}/actions/runs/{run_id}/force-cancel"])
    if proc.returncode != 0:
        return 1, (proc.stderr or proc.stdout or "").strip()[:300] or "force-cancel POST failed"
    return 0, ""


#: How long `release` waits for an accepted `/cancel` to be OBSERVED as completed
#: before falling back to `/force-cancel`, and how long it then observes. The
#: success signal is the OBSERVED run state, never the 202 (#10760).
SWEEP_SETTLE_POLLS = 3
SWEEP_SETTLE_SLEEP_S = 1.0

#: The API's refusal for a run that cannot be cancelled at all — the frozen
#: never-dispatched residue this repo measured (#12906): `/cancel` answers
#: "Cannot cancel a workflow run that is completed" while the same id reads
#: `status=queued`, or "has not been queued yet" (orgs/community#206436).
#: That is a TERMINAL refusal, not a transient POST failure: it is recorded and
#: reported, but it must not alarm as "a cancel POST failed" on every pass.
_TERMINAL_CANCEL_REFUSAL_RE = re.compile(
    r"cannot cancel a workflow run that is (?:completed|not in progress)"
    r"|has not been queued yet", re.I)


def _observed_run_status(repo: str, run_id: int) -> str | None:
    """The run's status read back, or None when the read failed/unreadable."""
    try:
        data = gh_json(["api", f"repos/{repo}/actions/runs/{run_id}"])
    except Unreadable:
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) and status else None


def _settle(repo: str, run_id: int) -> str | None:
    """Poll the run up to SWEEP_SETTLE_POLLS times; return its last status read."""
    status = None
    for i in range(max(1, SWEEP_SETTLE_POLLS)):
        status = _observed_run_status(repo, run_id)
        if status == "completed" or status is None:
            return status
        if i + 1 < SWEEP_SETTLE_POLLS:
            time.sleep(SWEEP_SETTLE_SLEEP_S)
    return status


def release(repo: str, run_id: int) -> dict[str, Any]:
    """Cancel a PERMITTED run and OBSERVE it settle, with a force-cancel fallback.

    Returns a record of what was DONE and what was SEEN: `post_rc` is the `/cancel`
    POST's result (`0` accepted), `terminal_refusal` says the API answered that the
    run cannot be cancelled at all (the frozen residue), `force_cancel_rc` the
    fallback's (or None when not needed), `final_status` the run status read back,
    `settled` whether the run was observed `completed`, and `unreadable` when a
    status read after an accepted cancel could not be performed. ⛔ `settled` —
    not the 202 — is the outcome, because `/cancel` on a queued run returns 202
    without landing (#10760). ⛔ BOTH POSTs are transport-guarded: `_gh` raises
    `Unreadable` on a timeout/OSError, and one stalled POST must not abort the
    whole pass and discard its audit record (the single-run path guards `act` the
    same way).
    """
    rec: dict[str, Any] = {
        "post_rc": None, "post_detail": "", "terminal_refusal": False,
        "force_cancel_rc": None, "force_cancel_detail": "",
        "final_status": None, "settled": False, "unreadable": False,
    }
    try:
        rc, detail = act(repo, run_id)
    except Unreadable as exc:  # a transport failure on the POST itself
        rc, detail = 1, str(exc)
    rec["post_rc"] = rc
    rec["post_detail"] = detail
    if rc != 0:
        rec["terminal_refusal"] = bool(_TERMINAL_CANCEL_REFUSAL_RE.search(detail or ""))
        return rec
    status = _settle(repo, run_id)
    if status == "completed":
        rec["final_status"] = status
        rec["settled"] = True
        return rec
    if status is None:
        # The read surface is unreadable: never escalate to /force-cancel on a run
        # whose state cannot be observed. Reported as unreadable, never as done.
        rec["unreadable"] = True
        return rec
    try:
        frc, fdetail = act_force_cancel(repo, run_id)
    except Unreadable as exc:
        frc, fdetail = 1, str(exc)
    rec["force_cancel_rc"] = frc
    rec["force_cancel_detail"] = fdetail
    if frc == 0:
        status = _settle(repo, run_id)
        if status is None:
            rec["unreadable"] = True
    else:
        # The run may have COMPLETED between the last read and this POST: a non-2xx
        # on a run that is already completed is not a cancel failure.
        status = _observed_run_status(repo, run_id)
        if status is None:
            # The re-read after the failed fallback could not be performed: the
            # run's state is UNKNOWN (exit 2), not "settled" and not claimed
            # released.
            rec["unreadable"] = True
    rec["final_status"] = status
    rec["settled"] = status == "completed"
    return rec


# ------------------------------------------------------------------- the sweep
#: The PR-event kinds whose runs belong to a PR's concurrency group. A `schedule`,
#: `push` or `workflow_dispatch` run is never selected here — `decide` would refuse
#: `push` on the default branch anyway, but the sweep must not even offer one.
SWEEP_EVENTS = frozenset({"pull_request", "pull_request_target"})
#: The run statuses a sweep feed reads. `queued` is the holder that blocks a
#: concurrency group; `pending` is a waiter on that group. Both may be superseded.
SWEEP_FEED_STATUSES = ("queued", "pending")
#: How many candidate runs ONE `--sweep` pass may evaluate (each costs a full
#: `evaluate()` round of API reads inside the 60 s window plus at most one POST).
SWEEP_DEFAULT_MAX = 5
#: A ceiling on `--max`: the workflow's 10-minute job budget and a bounded blast
#: radius per pass, not a quality knob.
SWEEP_MAX_CEILING = 25


def read_unfinished_pr_runs(repo: str) -> tuple[list[dict[str, Any]], bool]:
    """The unfinished PR-EVENT runs, from the `queued` and `pending` feeds.

    Returns `(rows, truncated)`. `truncated` is True when any feed reported more runs
    than the page carried: a truncated feed loses candidates (never a wrong decision —
    every candidate is re-decided independently), so it is REPORTED rather than read
    as "nothing more to sweep".

    ⛔ AN INDEX ONLY. Every row here is a CANDIDATE: `evaluate()` re-reads the run
    individually, re-reads its jobs, re-reads the open-PR map and re-checks every
    clause inside the 60 s window before any POST. A row is never acted on from
    this list.
    """
    rows: list[dict[str, Any]] = []
    truncated = False
    for status in SWEEP_FEED_STATUSES:
        data = gh_json(["api", f"repos/{repo}/actions/runs?status={status}&per_page=100"])
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise Unreadable(f"runs?status={status} payload carries no workflow_runs list")
        runs = data["workflow_runs"]
        total = data.get("total_count")
        if type(total) is int and total > len(runs):
            truncated = True
        for row in runs:
            if not isinstance(row, dict):
                raise Unreadable(f"runs?status={status} row is not an object")
            rows.append(row)
    return rows, truncated


def _owning_pr(row: dict[str, Any],
               prs: dict[tuple[str, str], list[tuple[int, str]]],
               repo: str) -> tuple[str, int, str] | None:
    """(branch, PR number, live PR head) for a feed row owned by ONE open PR.

    FAIL-CLOSED, from the LIST row + the open-PR map (an INDEX only — never a
    decision): the head repository must be THIS repo, the head an OID, the branch
    must map to exactly one open PR with no unkeyable sentinel row, and that PR's
    head must be a valid OID. Anything else is None.
    """
    branch = row.get("head_branch")
    sha = row.get("head_sha")
    if not isinstance(branch, str) or not branch or not isinstance(sha, str):
        return None
    if not _OID_RE.match(sha.strip()):
        return None
    hrepo = row.get("head_repository")
    full = hrepo.get("full_name") if isinstance(hrepo, dict) else None
    if not isinstance(full, str) or full.lower() != repo.lower():
        return None
    if prs.get(("", branch)):
        return None
    entries = prs.get((repo.lower(), branch), [])
    if len(entries) != 1:
        return None
    pr_number, pr_sha = entries[0]
    if not isinstance(pr_sha, str) or not _OID_RE.match(pr_sha.strip()):
        return None
    return branch, pr_number, pr_sha


def _sweep_band(row: dict[str, Any]) -> int:
    """Ordering band for the bounded `--max` slice: the most likely REAL holder
    first — 0 = the run object has MOVED since creation, 1 = it never moved.

    ⛔ ORDERING IS THE ONLY BOUND ON THE UNCANCELLABLE RESIDUE (#10905 review P2).
    There is no state between passes, and a run whose `/cancel` is terminally
    refused (the frozen never-dispatched population, #12906) stays in the feed and
    is re-selected every pass. Sorted oldest-first it could occupy every `--max`
    slot while a live head's real holder waits behind it. A run whose `updated_at`
    moved since creation has been driven by GitHub (jobs created/completed); the
    frozen residue's object never moved (`updated_at == created_at`, #13825's
    corroborating condition). ⛔ THIS NEVER EXCLUDES A RUN: a never-moved candidate
    is still selected when budget is left (and the tie-break is NEWEST first —
    the holder of a live pending head is the most recent predecessor), so a
    genuine queued holder that has not moved yet is never dropped — it only yields
    its slot to a more likely holder.
    """
    created = str(row.get("created_at") or "")
    updated = str(row.get("updated_at") or "")
    return 1 if (created and updated and updated == created) else 0


def sweep_candidates(rows: list[dict[str, Any]], prs: dict[tuple[str, str], list[tuple[int, str]]],
                     repo: str) -> list[dict[str, Any]]:
    """The runs to judge: superseded predecessors HOLDING a live head's pending run.

    ⛔ TARGETED AT #10905'S WEDGE, NOT GENERAL QUEUE HYGIENE. The failure this sweep
    exists to clear is a live head's run stuck `pending` (waiting for its concurrency
    group) behind an earlier head's run on the same workflow+branch. So a row is
    offered only when BOTH hold, from the list rows + the open-PR map (an INDEX —
    `evaluate()` re-decides every candidate from fresh single-run reads):
      1. the row is a PR-event run, status in CANCELLABLE_STATUSES, of this repo, on
         a branch owned by EXACTLY ONE open PR, and its head_sha DIFFERS from that
         PR's live head (superseded); AND
      2. there is a row in the `pending` leg of the SAME workflow name + branch whose
         head_sha IS that PR's live head — the live head's run waiting for the group.
    A merely superseded run with NO live pending waiter is NOT offered: it costs a
    queue slot, not the required check (agent-infra's `ci-queue-hygiene.sh` owns the
    whole-queue supersession sweep).

    ⛔ ORDER: moved-run band first, then NEWEST first (`_sweep_band`). A frozen
    residue run that `/cancel` terminally refuses stays in the feed and is
    re-selected every pass, so ordering — not a persisted skip list — is what keeps
    it from consuming the whole `--max` slice while a real holder waits. Nothing is
    excluded by it: a never-moved candidate is still judged when budget remains.
    """
    live_pending: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("status") != "pending":
            continue
        event = row.get("event")
        if not isinstance(event, str) or event not in SWEEP_EVENTS:
            continue
        owned = _owning_pr(row, prs, repo)
        if owned is None:
            continue
        branch, _pr, pr_head = owned
        if row["head_sha"].strip().lower() != pr_head.strip().lower():
            continue
        name = row.get("name")
        if isinstance(name, str) and name:
            live_pending.add((name, branch))
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        rid = row.get("id")
        if type(rid) is not int or rid in seen:
            continue
        event = row.get("event")
        if not isinstance(event, str) or event not in SWEEP_EVENTS:
            continue
        status = row.get("status")
        if not isinstance(status, str) or status not in CANCELLABLE_STATUSES:
            continue
        owned = _owning_pr(row, prs, repo)
        if owned is None:
            continue
        branch, _pr, pr_head = owned
        if row["head_sha"].strip().lower() == pr_head.strip().lower():
            continue
        name = row.get("name")
        if not isinstance(name, str) or (name, branch) not in live_pending:
            continue
        seen.add(rid)
        out.append(row)
    out.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    out.sort(key=_sweep_band)
    return out


def _sweep(repo: str, max_runs: int, max_age: int, apply: bool, as_json: bool) -> int:
    """Run one bounded sweep pass. Returns the `--sweep` exit code."""
    try:
        rows, truncated = read_unfinished_pr_runs(repo)
        prs = read_pr_map(repo)
    except Unreadable as exc:
        print(f"ci_cancel_guard: FAIL-CLOSED on the sweep: {exc} — cancelling NOTHING",
              file=sys.stderr)
        return 2
    candidates = sweep_candidates(rows, prs, repo)
    records: list[dict[str, Any]] = []
    saw_unreadable = False
    post_failed = False
    charged = 0
    # A candidate whose /cancel the API refuses as TERMINAL (the frozen zero-job
    # residue, #12906) CANNOT be released and stays in the queued feed. Charging
    # it against --max would let the oldest `max_runs` frozen rows occupy every
    # pass forever and starve the cancellable holder the sweep exists for. A
    # terminal refusal therefore does not consume the --max budget — the pass is
    # bounded by the SWEEP_MAX_CEILING total evaluations instead.
    for row in candidates:
        if charged >= max_runs or len(records) >= SWEEP_MAX_CEILING:
            break
        run_id = row["id"]
        try:
            verdict, detail, elapsed, measured = evaluate(repo, run_id, max_age)
        except Unreadable as exc:
            saw_unreadable = True
            charged += 1
            records.append({"run": run_id, "verdict": "UNREADABLE", "why": str(exc)})
            continue
        if verdict == "PERMIT" and elapsed >= max_age:
            verdict = "REFUSE"
            detail["why"] = f"stale comparison ({elapsed:.1f}s ≥ {max_age}s)"
        rec: dict[str, Any] = {
            "run": run_id, "verdict": verdict, "elapsed_s": round(elapsed, 3) if measured else None,
            **detail,
        }
        if verdict == "PERMIT" and apply:
            rel = release(repo, run_id)
            rec.update(rel)
            # `applied` means the cancel LANDED — the run was OBSERVED completed,
            # not merely that the POST answered 202 (#10760).
            rec["applied"] = rel.get("post_rc") == 0 and rel.get("settled") is True
            if rel.get("unreadable"):
                saw_unreadable = True
            if rel.get("post_rc") != 0:
                if not rel.get("terminal_refusal"):
                    post_failed = True
            elif not rel.get("settled") and not rel.get("unreadable"):
                # Accepted (and force-cancelled if needed), but the run was
                # OBSERVED still non-completed (#10760): it may still hold its
                # concurrency group, so this is NOT a successful release.
                post_failed = True
        records.append(rec)
        if not rec.get("terminal_refusal"):
            charged += 1
    payload = {
        "sweep": True,
        "feed_truncated": truncated,
        "candidates": len(candidates),
        "evaluated": len(records),
        "permitted": sum(1 for r in records if r.get("verdict") == "PERMIT"),
        "cancelled": [r["run"] for r in records
                      if r.get("verdict") == "PERMIT" and r.get("applied")],
        "unsettled": [r["run"] for r in records
                      if r.get("verdict") == "PERMIT" and r.get("post_rc") == 0
                      and not r.get("settled") and not r.get("unreadable")],
        "terminal_refused": [r["run"] for r in records
                             if r.get("verdict") == "PERMIT"
                             and r.get("terminal_refusal")],
        "records": records,
    }
    lines = [f"ci_cancel_guard sweep: {len(candidates)} candidate(s), "
             f"{payload['evaluated']} evaluated, {payload['permitted']} permitted, "
             f"{len(payload['cancelled'])} cancelled-and-observed-completed, "
             f"{len(payload['unsettled'])} accepted-but-unsettled, "
             f"{len(payload['terminal_refused'])} terminal-refusal"
             + (" [feed TRUNCATED — more runs than one page]" if truncated else "")]
    for r in records:
        tail = ""
        if r.get("verdict") == "PERMIT" and apply:
            tail = (f" — POST rc={r.get('post_rc')}, settled={r.get('settled')}, "
                    f"final={r.get('final_status')}, force_cancel_rc={r.get('force_cancel_rc')}"
                    + (", terminal_refusal" if r.get("terminal_refusal") else "")
                    + (", unreadable" if r.get("unreadable") else ""))
        lines.append(f"  run {r['run']}: {r.get('verdict')} — {r.get('why', '')}{tail}")
    text = "\n".join(lines)
    if as_json:
        print(text, file=sys.stderr)
        print(json.dumps(payload))
    else:
        print(text)
    if post_failed:
        return 1
    if saw_unreadable:
        return 2
    return 0



#: `--self-test`'s own failure code (`EX_SOFTWARE`, sysexits). NEVER pytest's `1`: this
#: tool's `1` means "the cancel POST failed", so a red suite returning it would make a
#: caller switching on the exit code unable to tell the two apart.
SELF_TEST_FAILED = 70


def _self_test() -> int:
    """Run this tool's own suite, and report a red suite as ITS OWN exit code.

    ⛔ THE CHILD GETS THE CARVE-OUT, because the suite this spawns is HERMETIC (a stub
    `gh`, no graph, no DB) while `tests/conftest.py` installs a SESSION-scoped autouse
    fixture that fails before any case runs when `TORTOISE_DB_URI` is unset and
    `TORTOISE_TEST_CARVE_OUT` is not opted in (epic #1647 P4). Inheriting the ambient
    environment unchanged made the documented `--self-test` verb report that ENVIRONMENT
    gate as "the guard's tests fail" — 40-odd red cases that are not the guard's — on
    exactly the boxes this tool runs on (round-6 review, P2). The author's own
    documented commands carry the same opt-in; this makes the built-in verb agree.

    `TORTOISE_DB_URI` is POPPED rather than trusted: this file must not use a database,
    and leaving a set-but-wedged URI in place would let the #6073 tripwire fail the
    session, reintroducing the same misattribution from the other direction.

    ⛔ AND THE LANE SIGNAL GOES WITH IT. Popping the URI while KEEPING
    `TORTOISE_TEST_EXPECT_URI=1` (CI's docker halves export it, `python-ci.yml`) leaves
    an environment that asserts a contradiction — "this session must run against the
    server" with no server configured — so `tests/conftest.py::_assert_backend_identity`
    fails the child session before any case runs and this verb reports that ENVIRONMENT
    contradiction as "the guard's tests fail". Measured on `test (d)` run 41930448389:
    `test_self_test_passes_on_a_host_with_no_database` and
    `test_a_red_self_test_is_70_never_the_post_failure_1` both red, with `--self-test`
    exiting 70 over an `ERROR at setup` naming the URI gate. `EXPECT_URI` is the
    workflow's `$GITHUB_ENV` spelling of the same declaration and it IS read: the reader
    is `tools/skip-guard.py::lane_expects_live_uri()` (`_LANE_EXPECT_URI_ENV_ALIASES`,
    `tools/skip-guard.py:377`), reached by `tests/_live_gate.py:203`, so BOTH are
    dropped: a child that declares itself URI-less
    (`TORTOISE_TEST_CARVE_OUT=1`) must not also carry a promise it cannot keep.
    """
    env = dict(os.environ)
    env.pop("TORTOISE_DB_URI", None)
    env.pop("TORTOISE_TEST_EXPECT_URI", None)
    env.pop("EXPECT_URI", None)
    env["TORTOISE_TEST_CARVE_OUT"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest",
         str(os.path.join(os.path.dirname(__file__), os.pardir,
                          "tests", "test_ci_cancel_guard.py")), "-q"],
        check=False, env=env)
    return 0 if proc.returncode == 0 else SELF_TEST_FAILED


# --------------------------------------------------------------------------- render
def render(run_id: int, verdict: str, detail: dict[str, Any], elapsed: float,
           applied: bool, post_rc: int | None, post_detail: str,
           max_age: int = MAX_COMPARISON_AGE_S, measured: bool = True) -> str:
    lines = [f"ci_cancel_guard: run {run_id} ({detail.get('workflow')}) on "
             f"{detail.get('branch')} status={detail.get('status')}"]
    if verdict == "CURRENT-HEAD":
        lines.append(f"  run.head_sha  {detail.get('run_sha')}")
        lines.append(f"  PR #{detail.get('pr')} head   {detail.get('pr_head')}")
        lines.append("  verdict: CURRENT-HEAD — ⛔ REFUSED. This run is on the head the open PR "
                     "points at; a cancelled run can never test it (BLOCKED-CI-UNTESTED).")
    elif verdict == "PERMIT":
        lines.append(f"  run.head_sha  {detail.get('run_sha')}")
        lines.append(f"  PR #{detail.get('pr')} head   {detail.get('pr_head')}")
        lines.append(f"  verdict: SUPERSEDED — the head moved on "
                     f"({detail.get('jobs_at_risk', 0)} of {detail.get('jobs', 0)} job(s) "
                     f"unfinished-and-started; {detail.get('jobs_started', 0)} started).")
    else:
        lines.append(f"  verdict: REFUSED — {detail.get('why')}")
    if not measured:
        # Never print a number the tool did not measure: a fabricated age in the audit
        # line is a false attestation, which is the defect class this file exists for.
        lines.append(f"  comparison age: UNMEASURED (test seam) — window {max_age}s")
    else:
        lines.append(f"  comparison age: {elapsed:.3f}s (window {max_age}s)")
    if elapsed >= max_age:
        lines.append("  STALE: the comparison is older than the window — re-measure, never act")
        if verdict == "PERMIT":
            return "\n".join(lines)
    if verdict == "PERMIT":
        if not applied:
            lines.append("  DRY-RUN: WOULD-CANCEL (pass --apply to issue the cancel)")
        elif post_rc == 0:
            lines.append("  cancelled: POST /cancel accepted; observe the run to `completed`")
        else:
            lines.append(f"  cancel FAILED for run {run_id}: {post_detail}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=True, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_id", nargs="?", help="the workflow run id to judge")
    parser.add_argument("--repo", default=os.environ.get("CI_CANCEL_GUARD_REPO", DEFAULT_REPO))
    parser.add_argument("--apply", action="store_true", help="issue the cancel")
    parser.add_argument("--json", action="store_true")
    #: Sweep mode (#10905): judge the pre-filtered unresolved PR-event runs.
    parser.add_argument("--sweep", action="store_true",
                        help="judge every pre-filtered unresolved PR-event run")
    parser.add_argument("--max", dest="max_runs", default=str(SWEEP_DEFAULT_MAX),
                        help=f"candidates one --sweep pass may evaluate "
                             f"(default {SWEEP_DEFAULT_MAX}, ceiling {SWEEP_MAX_CEILING})")
    # ⛔ `--max-age` is a STRING argparse does not type-check, for the same reason as the
    # seam below: `type=int` makes argparse exit `2` on a typo, and `2` is the code the
    # exit table reserves for FAIL-CLOSED ("a surface could not be read") — so
    # `--max-age abc` was indistinguishable from an unreadable GitHub surface to any
    # caller that switches on the exit code (round-4 review, "related, same root").
    parser.add_argument("--max-age", default=str(MAX_COMPARISON_AGE_S))
    parser.add_argument("--self-test", action="store_true")
    # ⛔ The seam is a STRING, parsed and validated by `_elapsed_override` — not
    # `type=float`, which would let argparse exit `2` ("a surface could not be read")
    # on a typo and make the guard's own refusal unreachable (round-4 review).
    # ⛔ Refused together with `--apply` (see `main`): the seam exists to exercise the
    # READ path, and the one property it must never be able to satisfy is the
    # measurement that authorises a POST.
    parser.add_argument("--fake-elapsed", default=None,
                        help=argparse.SUPPRESS)  # test seam; see _elapsed_override
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if "*" in args.repo or "/" not in args.repo or args.repo.count("/") != 1:
        print(f"--repo must be owner/name (got {args.repo!r})", file=sys.stderr)
        return 64
    if args.sweep:
        if args.fake_elapsed is not None:
            print(f"{_FAKE_ELAPSED_SEAM} is a test seam and cannot be combined with "
                  "--sweep: a caller-supplied age would satisfy the staleness check "
                  "this tool measures.", file=sys.stderr)
            return 64
        try:
            max_runs = int(args.max_runs)
        except ValueError:
            print(f"--max must be a whole number (got {args.max_runs!r})", file=sys.stderr)
            return 64
        if max_runs <= 0 or max_runs > SWEEP_MAX_CEILING:
            print(f"--max must be in 1..{SWEEP_MAX_CEILING} (got {max_runs})", file=sys.stderr)
            return 64
        try:
            max_age = int(args.max_age)
        except ValueError:
            print(f"--max-age must be a whole number of seconds (got {args.max_age!r})",
                  file=sys.stderr)
            return 64
        if not (0 < max_age <= MAX_COMPARISON_AGE_S):
            print(f"--max-age must be in 1..{MAX_COMPARISON_AGE_S} (got {max_age})",
                  file=sys.stderr)
            return 64
        return _sweep(args.repo, max_runs, max_age, args.apply, args.json)

    if not args.run_id or not args.run_id.isascii() or not args.run_id.isdigit():
        # `isdigit()` alone accepts Unicode digits ('²'), which then blow up in `int()`
        # as exit 1 instead of the documented usage error (review round 3).
        print("usage: ci_cancel_guard.py <run-id> [--repo owner/name] [--apply]", file=sys.stderr)
        return 64
    # ⛔ THE SEAM AND THE MUTATION ARE MUTUALLY EXCLUSIVE (review of #10929).
    # `--fake-elapsed` short-circuits `evaluate` BEFORE it measures, and the only
    # gate between a verdict and a real `POST /cancel` is `elapsed >= max_age`.
    # Accepting both flags let a caller supply the age that clause 6 (the
    # anti-TOCTOU staleness check — the property this tool exists for) is supposed
    # to measure: measured pre-fix, `--fake-elapsed 59.9 --apply` reported
    # `verdict: SUPERSEDED`, issued the POST and exited 0, while the honest path
    # refused at `2.1s >= 1s` with no POST. A caller-supplied number may never
    # satisfy a measurement, so the combination is refused as a USAGE error, and
    # `64` is used rather than `2` because `2` means "a surface could not be read"
    # (the seam is perfectly readable; the argv is wrong).
    if args.fake_elapsed is not None and args.apply:
        print(f"{_FAKE_ELAPSED_SEAM} is a test seam and cannot be combined with "
              "--apply: a caller-supplied age would satisfy the staleness check "
              "this tool measures. Run the seam without --apply (dry run), or "
              "drop the seam and let the tool measure.", file=sys.stderr)
        return 64
    if args.fake_elapsed is not None:
        # ⛔ A TYPO'D SEAM IS A USAGE ERROR (64), NOT AN UNREADABLE SURFACE (2).
        # `_elapsed_override` raises `ValueError`; without this arm it escapes `evaluate`
        # uncaught and the tool dies on a traceback (exit 1, nothing cancelled), so the
        # operator gets neither a usage message nor a verdict. Validated HERE, before any
        # read, so the 64 names the ARGV instead of a surface that nothing read — the
        # conflation this tool already refuses for `--max-age`'s identical typo
        # (review of #10963). Measured, not assumed: the mutation exits 1.
        try:
            _elapsed_override(args.fake_elapsed)
        except ValueError as exc:
            print(f"ci_cancel_guard: {exc} — the argv is wrong, so nothing was read "
                  "and NOTHING was cancelled", file=sys.stderr)
            return 64
    try:
        max_age = int(args.max_age)
    except ValueError:
        print(f"--max-age must be a whole number of seconds (got {args.max_age!r})",
              file=sys.stderr)
        return 64
    if max_age <= 0:
        print("--max-age must be positive", file=sys.stderr)
        return 64
    if max_age > MAX_COMPARISON_AGE_S:
        # ⛔ THE WINDOW IS THE ONLY GATE BETWEEN A VERDICT AND THE POST, so a
        # caller-supplied window may no more widen it than a caller-supplied age may
        # satisfy it. Pre-fix, `--apply --max-age 100000` issued the POST on a reading
        # of ANY age — clause 6 (the anti-TOCTOU property this tool exists for) was one
        # flag away from being unbounded, while `--fake-elapsed` was refused for exactly
        # that reason (review of #10963, P2). Lower it, or let the tool RE-MEASURE.
        print(f"--max-age {max_age}s is wider than the {MAX_COMPARISON_AGE_S}s this "
              "guard is built on. A caller-supplied window may not widen the staleness "
              "check — lower it, or re-run and let the tool measure.", file=sys.stderr)
        return 64
    run_id = int(args.run_id)
    try:
        verdict, detail, elapsed, measured = evaluate(args.repo, run_id, max_age,
                                                      args.fake_elapsed)
    except Unreadable as exc:
        print(f"ci_cancel_guard: FAIL-CLOSED for run {run_id}: {exc} — cancelling NOTHING",
              file=sys.stderr)
        return 2

    if verdict == "PERMIT" and elapsed >= max_age:
        verdict = "REFUSE"
        detail["why"] = f"stale comparison ({elapsed:.1f}s ≥ {max_age}s)"

    post_rc: int | None = None
    post_detail = ""
    if verdict == "PERMIT" and args.apply:
        try:
            post_rc, post_detail = act(args.repo, run_id)
        except Unreadable as exc:  # a transport failure on the POST itself
            post_rc, post_detail = 1, str(exc)

    text = render(run_id, verdict, detail, elapsed, args.apply, post_rc, post_detail,
                  max_age, measured)
    if args.json:
        # ⛔ ONE JSON DOCUMENT ON STDOUT, EVERY HUMAN LINE ON STDERR. `--json` exists to
        # be consumed by a program, and the human report was printed to stdout first, so
        # `json.loads(stdout)` failed on the prose ahead of the document and every
        # consumer had to scan for the last `{`-prefixed line (review of #10963, P2).
        # The repo states this convention explicitly: `tools/served_skills_parity.py`
        # ("ONE JSON document on stdout, every human line on stderr").
        print(text, file=sys.stderr)
        print(json.dumps({"run": run_id, "verdict": verdict,
                          # `applied` means the cancel LANDED, not that --apply was passed.
                          "applied": post_rc == 0,
                          "post_rc": post_rc,
                          # never attest an age the tool did not measure
                          "elapsed_s": round(elapsed, 3) if measured else None,
                          **detail}))
    else:
        print(text)

    if post_rc is not None:
        return post_rc
    return 0 if verdict == "PERMIT" else 3


if __name__ == "__main__":
    sys.exit(main())
