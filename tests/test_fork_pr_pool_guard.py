"""Outsider (fork) code must never run on a pool-eligible runner (#15267 A, widened #15408).

WHY THIS IS A TEST AND NOT A CONVENTION
---------------------------------------
The repository is PUBLIC (8 forks at the time of the decision), and a `pull_request` run
checks out the PR's own head. #15267 landed the guard for the three jobs that named the pool
LITERALLY:

    redis-guard.yml     :: redis-guard      — runs `python tools/redis-guard.py` FROM THE
                                             PR CHECKOUT, and the job's own `paths:` filter
                                             lists that file, so a fork can both trigger
                                             the job and supply the script
    closes-coherence.yml:: closes-coherence — `tools/closes_landing.py`, `tools/issue_process_lint.py`
    ci.yml              :: repo-harnesses    — the repo's `*.test.sh` harnesses

#15408 widened it to EVERY `pull_request`-reachable job that checks this repo out, because the
literal `self-hosted` spelling is not the only route to the pool: all 18 pool runners also carry
`ubuntu-latest`, and under `CI_SHARD_ROUTING=pool-split` the selector emits
`[self-hosted, self-hosted-x64]` for five of the twelve required fast shards
(`tools/ci_selection.py`, `SHARD_RUNNER_X64`). So `runs-on: ubuntu-latest` and
`runs-on: ${{ fromJSON(matrix.runner) }}` are both pool-eligible, and the guard is a property of
the JOB (does it run outsider code), not of its label.

The fix is a SKIP, not a rejection: a fork PR must not display a red X, and the landing
rail treats skipped/neutral as non-red, so a contribution can still be adopted — it is
simply not auto-checked until a member pushes it.

⛔ THE `github.event_name != 'pull_request' ||` ARM IS THE WHOLE RISK OF THIS GUARD.
A predicate that tests only the fork condition is TRUE-or-empty on every other event:
`push`, `schedule`, `workflow_dispatch` and `workflow_call` runs have no
`github.event.pull_request`, so `head.repo.full_name` is empty, the comparison is false,
and the job would be skipped on MAIN as well — silently turning the job off everywhere
while the workflow file still reads as if it runs. So the arm is not decoration, and
`test_a_guard_without_the_non_pull_request_arm_does_not_count` pins that the detector
refuses a half-guard.

⛔ AND IT MUST BE `&&`-ED INTO AN EXISTING PREDICATE, NEVER SUBSTITUTED FOR IT — and the
existing predicate must be PARENTHESISED. GitHub's expression operators bind `&&` tighter than
`||`, so folding into `A || B` without parentheses yields `A || (B && guard)`: a fork PR whose
`A` holds still runs the job. `test_the_guard_cannot_be_outranked_by_an_or…` is that arm.

WHAT THIS DOES NOT POLICE
-------------------------
Whether the pool ANSWERS a label at all is governed by `scripts/ci_runner_gate.sh` and the label
contract in `docs/ops/ci-runner-x64.md`, not by this file — this change touches no `runs-on:` and
no scheduling policy (pinned by `test_no_runs_on_value_changed_against_the_base_ref` and
`test_only_the_recorded_jobs_name_the_self_hosted_pool`).

The population here is "every job a `pull_request` event can REACH that steps an
`actions/checkout`". `pull_request_target` workflows are outside it by construction — they run
the DEFAULT branch's code, never the PR's, so guarding them would break the review gate and
protect nothing (`RECORDED_EXEMPTIONS` records that boundary rather than leaving it implied).
A reusable-workflow caller (`uses:`) has no steps of its own here, so its code runs in the
called workflow, where the same scan applies if that workflow is in this repo.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"

from tests._fork_guard import (  # noqa: E402
    FORK_GUARD_CORE,
    GUARD_ARMS,
    admits_pull_request,
    is_guard,
    normalise,
    without_fork_guard,
)

#: A `pull_request`-reachable job that may NOT carry the guard, keyed `file:job`, each with the
#: one-line reason it is safe to reach the pool from `pull_request`. DECLARED rather than
#: omitted: an undeclared gap and a covered job look identical from the workflow file, and the
#: scan below reports every such job, so this map cannot quietly grow. Every entry is a
#: recorded CONTRACT (a pin or a scheduling fact), never a convenience — there is no entry
#: here whose only argument is "the job would otherwise go red".
RECORDED_EXEMPTIONS: dict[str, str] = {
    # ── the five the #15408 census names ────────────────────────────────────────────────
    "ci.yml:agent-infra-ci": "`uses:` a reusable workflow — the calling job has no steps, "
                             "no checkout and no code of this repo to run",
    "ci.yml:drift-check": "`uses:` a reusable workflow — same shape as agent-infra-ci",
    "ci.yml:dashboard-js-tests": "`uses:` a reusable workflow — same shape as agent-infra-ci",
    "python-ci.yml:python-ci-gate": "the REQUIRED aggregate: `needs:` and `-` selectors only, "
                                    "no checkout and no repo code",
    "ai-review-gate.yml:ai-review-gate": "`pull_request_target` + REST only: runs the DEFAULT "
                                         "branch's code, never the PR's",
    "inbound-relay.yml:relay": "`pull_request_target` + REST only: same boundary as the gate",
    # ── measured additions: each one a pin that would otherwise be reversed ─────────────
    "security.yml:secrets": "`tests/test_15251_security_baseline.py` pins this job REACHABLE on "
                            "pull_request (its resolver refuses a compound `if:`), and it runs "
                            "nothing from the checkout — a checksum-pinned gitleaks binary SCANS it",
    "security.yml:dependencies": "same pin, and it runs only the pinned dependency-review action "
                                 "over the API diff — no repo code is executed",
    "ci.yml:legal-e2e": "`tests/test_e2e_wrangler_prewarm.py` requires one UNGATED ci.yml job "
                        "carrying the wrangler install-and-verify step; this is the only one",
    "python-ci.yml:canary-streak": "push-only by its OWN predicate (`github.event_name == "
                                   "'push'`), so no `pull_request` event can reach it — the same "
                                   "reason python-ci-gate leaves it out of `needs:`",
    "python-ci.yml:ci-introduced-failure": "pinned to a LITERAL `if: always()` by "
                                           "`tests/test_ci_new_failure_gate.py`: a skipped verdict "
                                           "job REDs the required aggregate (#10911), so guarding "
                                           "it would give every fork PR a red X — the opposite of A",
}

#: The jobs that named the pool LITERALLY before #15408. Pinned by NAME so a rename cannot make
#: the self-hosted scan below vacuous, and so the three the earlier decision reviewed stay
#: reviewable.
LITERAL_POOL_JOBS = frozenset({
    ("ci.yml", "repo-harnesses"),
    ("closes-coherence.yml", "closes-coherence"),
    ("redis-guard.yml", "redis-guard"),
    # Push/dispatch-only publishing jobs — they name the pool by design and no `pull_request`
    # event can reach them (the workflow's triggers), so they are not part of the guard's
    # population; pinned here so the set cannot change silently.
    ("publish-selfhost.yml", "build-and-publish"),
    ("publish-selfhost.yml", "smoke"),
})

#: Each guarded job's PRE-EXISTING predicate, by a substring that must survive. This is the
#: "ANDed in, not substituted" contract as data: the guard is additive, and a job whose own
#: gate was replaced would run on every PR (a cost regression) or never (a silent disable).
_GATING_CORES: dict[str, str] = {
    "ci.yml:repo-harnesses": "!cancelled()",
    "ci.yml:schema-drill": "needs.changes.outputs.pglite == 'true'",
    "python-ci.yml:test": "needs.changes.outputs.python == 'true'",
    "python-ci.yml:test-slow": "needs.changes.outputs.slow_run == 'true'",
    "python-ci.yml:test-carve-out": "carve_out_run == 'true'",
    "ci.yml:ops-harnesses": "needs.changes.outputs.watchdog_scripts == 'true'",
}

#: A `push`-only job: it must keep running on `push`. The guard's first arm is what makes that
#: true (a fork comparison alone would skip it on main), so this is also the "first arm is
#: satisfiable" datum, evaluated rather than asserted as prose.
_PUSH_ONLY_JOB = "python-ci.yml:canary-streak"

#: Every non-`pull_request` event the workflows in this tree listen to. The first arm must admit
#: ALL of them: `ci.yml` is `workflow_call`-able (main-health-nightly), `drift-guard.yml` and
#: `cypher-diff.yml` are dispatchable, `python-ci.yml` is push-triggered, and a schedule run is
#: one line away from any of them.
_NON_PR_EVENTS = ("push", "schedule", "workflow_dispatch", "workflow_call")

#: The issue's measured census (#15408): 37 jobs with a checkout in a `pull_request`-triggered
#: workflow. This file's population is 38, because `security.yml` landed after that census and
#: adds `secrets` + `dependencies` (+2) while the census counted two jobs no PR can reach:
#: `canary-streak` (push-only by its own `if:`) and `security.yml:dependency-audit`
#: (schedule/dispatch only) — both are now excluded by reachability, not by list. A FLOOR, not
#: a ceiling — a new job is welcome (it must carry the guard); a SHRINKING scan is not.
_MEASURED_CENSUS = 37

_FIRST_ARM_RE = re.compile(r"github\.event_name\s*(!=|==)\s*'([^']*)'")


def _triggers(workflow: dict) -> set[str]:
    """The event names a workflow listens to.

    `on` is a YAML 1.1 boolean (`True`) under some parsers, so both spellings are read —
    the same trap `tests/test_runner_tool_contract.py` documents.
    """
    raw = workflow.get(True) if True in workflow else workflow.get("on")
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, dict):
        return set(raw.keys())
    return set(raw or ())


def _has_checkout(job: dict) -> bool:
    steps = job.get("steps") or []
    return any(
        isinstance(step, dict) and "actions/checkout" in str(step.get("uses", ""))
        for step in steps
    )


def _guard_arm(predicate: object, event_name: str) -> bool:
    """Does the guard's FIRST arm admit `event_name`? Evaluated, not pattern-matched.

    A guard whose arm reads `!= 'push'` (or `== 'pull_request'`) would satisfy the substring
    contract in `GUARD_ARMS` while skipping the job on main, so the comparison is carried out
    here as data. The arm is read from the GUARD SPELLING inside the predicate — never from the
    first `github.event_name` comparison in the whole expression, which may be the job's own
    gate (`always() && github.event_name == 'push'`).
    """
    text = normalise(predicate)
    guard_at = text.find(FORK_GUARD_CORE)
    assert guard_at != -1, f"no fork guard in the predicate: {predicate!r}"
    match = _FIRST_ARM_RE.match(text[guard_at:])
    assert match is not None, f"the guard does not open with an event comparison: {text!r}"
    operator, literal = match.groups()
    return (event_name != literal) if operator == "!=" else (event_name == literal)


def _workflow_docs() -> dict[str, dict]:
    docs: dict[str, dict] = {}
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        try:
            doc = yaml.safe_load(path.read_text())
        except yaml.YAMLError:
            # A workflow this file cannot parse is not a pass — `tests/test_workflow_*.py`
            # own syntax. Skipping keeps THIS scan's failures about the guard, not YAML.
            continue
        if isinstance(doc, dict):
            docs[path.name] = doc
    return docs


def _all_jobs() -> list[tuple[str, str, str, bool]]:
    """`(file, job, normalised if:, has_checkout)` for every job in every workflow."""
    found: list[tuple[str, str, str, bool]] = []
    for name, doc in _workflow_docs().items():
        for job_id, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            found.append((name, job_id, normalise(job.get("if")), _has_checkout(job)))
    return found


def _job_if(key: str) -> str | None:
    """The `if:` of a `file:job`, or None when the job does not exist."""
    for name, job_id, predicate, _checkout in _all_jobs():
        if f"{name}:{job_id}" == key:
            return predicate or None
    return None


def _pull_request_jobs() -> list[tuple[str, str, str, bool]]:
    """`(file, job, normalised if:, has_checkout)` for every job `pull_request` can reach.

    TWO reachability conditions, and both are needed. The workflow must listen to
    `pull_request` — a `pull_request_target` workflow never enters the population, it runs the
    DEFAULT branch's code, not the PR's — AND the job's own `if:` must admit that event, or a
    push-only job inside a PR-triggered file (`canary-streak`) would be judged for a guard its
    own predicate makes unnecessary.
    """
    found: list[tuple[str, str, str, bool]] = []
    for name, doc in _workflow_docs().items():
        if "pull_request" not in _triggers(doc):
            continue
        for job_id, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            predicate = normalise(job.get("if"))
            # The fork guard is stripped FIRST: it exists precisely so a member PR still
            # reaches the job, so reading its `event_name != 'pull_request'` arm as "a PR
            # cannot reach this" would exclude every job the guard was just added to.
            if not admits_pull_request(without_fork_guard(predicate)):
                continue
            found.append((name, job_id, predicate, _has_checkout(job)))
    return found


def _guarded_jobs() -> dict[str, str]:
    """`file:job` → `if:` for every job that carries both arms."""
    return {
        f"{file}:{job}": predicate
        for file, job, predicate, _checkout in _pull_request_jobs()
        if is_guard(predicate)
    }


def _checkout_population() -> dict[str, str]:
    """`file:job` → `if:` for every `pull_request`-reachable job that checks this repo out."""
    return {
        f"{file}:{job}": predicate
        for file, job, predicate, has_checkout in _pull_request_jobs()
        if has_checkout
    }


def test_every_pull_request_reachable_checkout_job_carries_the_skip_guard():
    """The scan: a `pull_request`-reachable job with a checkout either guards or is declared.

    Fails when a guard is REMOVED from a job (the shape #15267/#15408 fixed), when a NEW job
    arrives without one, and when the scan goes BLIND (an empty or shrunken population) —
    all three are the same hazard: outsider code on a fleet box, or a false clean bill.
    """
    population = _checkout_population()
    assert population, (
        "the scan found no `pull_request`-reachable job with an `actions/checkout` step — "
        "either the marker changed or this scan stopped reading the workflows, and an "
        "empty population is NOT a clean bill of health"
    )
    assert len(population) >= _MEASURED_CENSUS, (
        f"the population is {len(population)} jobs but #15408 measured {_MEASURED_CENSUS} — a "
        "scan that shrank cannot certify the jobs it stopped seeing"
    )

    unguarded = [
        f"{key} — if: {predicate or '<none>'}"
        for key, predicate in population.items()
        if not is_guard(predicate) and key not in RECORDED_EXEMPTIONS
    ]
    assert not unguarded, (
        "these jobs check out this repo on a `pull_request` and can be answered by the "
        "self-hosted pool (either by naming `self-hosted`, or through `ubuntu-latest`, which all "
        "18 pool runners also carry), so a fork PR's own code would execute on a fleet box. Add "
        "the skip guard "
        "(`github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository`) to the job's "
        "`if:`, ANDing it into (and parenthesising) any existing predicate, or record the job in "
        "RECORDED_EXEMPTIONS with its reason:\n  " + "\n  ".join(unguarded)
    )

    # Each of the six files the #15408 census measured must actually contribute, so a rename
    # of the directory or a trigger edit cannot leave one silently unscanned.
    for name in ("ci.yml", "closes-coherence.yml", "cypher-diff.yml",
                 "drift-guard.yml", "python-ci.yml", "redis-guard.yml"):
        assert any(key.startswith(f"{name}:") for key in population), (
            f"{name} contributes no job to the population — the scan stopped seeing it"
        )


def test_recorded_exemptions_are_live_and_none_is_a_stale_gap():
    """Every exemption names a real job, gives a reason, and is still a gap.

    An exemption whose job vanished (rename, moved file) is a hole nobody can see; an
    exemption for a job that DOES carry the guard is worse — it reads as a recorded decision to
    let outsider code onto the fleet when the guard is in fact in place.
    """
    docs = _workflow_docs()
    guarded = _guarded_jobs()
    problems: list[str] = []
    for key, reason in RECORDED_EXEMPTIONS.items():
        file, _, job = key.partition(":")
        if file not in docs:
            problems.append(f"{key}: no workflow file named {file!r}")
            continue
        if job not in (docs[file].get("jobs") or {}):
            problems.append(f"{key}: {file} defines no job {job!r}")
            continue
        if not reason.strip():
            problems.append(f"{key}: no reason recorded")
        if key in guarded:
            problems.append(f"{key}: exempted but it DOES carry the guard — drop the exemption")
    assert not problems, (
        "RECORDED_EXEMPTIONS is out of date:\n  " + "\n  ".join(problems))


def test_a_push_only_job_still_runs_and_every_first_arm_admits_every_non_pull_request_event():
    """The load-bearing arm as an EVALUATED property, not a substring.

    Two claims. (1) `canary-streak` — the one job in the tree whose own predicate is
    `github.event_name == 'push'` — still runs on `push`: it carries NO fork guard (a guard
    there could only ever be redundant, its own predicate already excludes PRs) and its
    push-only predicate is intact. (2) Every GUARDED job's first arm admits EVERY
    non-`pull_request` event: a `push`, a `schedule`, a `workflow_dispatch` and a
    `workflow_call` (main-health-nightly calls `ci.yml`). A fork comparison alone would skip
    all four and the file would still look guarded, which is the failure this whole test file
    exists to refuse.
    """
    guarded = _guarded_jobs()
    push_only = without_fork_guard(_job_if(_PUSH_ONLY_JOB))
    assert push_only is not None, f"{_PUSH_ONLY_JOB} is gone — re-anchor this pin"
    assert "github.event_name == 'push'" in push_only, (
        f"{_PUSH_ONLY_JOB}'s push-only predicate is no longer what holds it to `push`: "
        f"{push_only!r} — on a PR it would now run repo code"
    )
    assert not is_guard(push_only), (
        f"{_PUSH_ONLY_JOB} carries a fork guard it cannot need — its own `if:` already excludes "
        "PRs, so the guard must be recorded as an exemption rather than added as noise"
    )
    for key, predicate in guarded.items():
        for event in _NON_PR_EVENTS:
            assert _guard_arm(predicate, event), (
                f"{key}: the guard's first arm is FALSE on a `{event}` event, so this job — and "
                f"anything that `needs:` it — silently stops running off the PR path. "
                f"if: {predicate!r}"
            )


def test_an_existing_if_is_and_ed_into_rather_than_replaced():
    """The pre-existing predicates survive the guard — substitution is the quiet regression.

    Replacing `needs.changes.outputs.python == 'true'` (the obvious mistake when folding a new
    condition in) would run every matrix job on every PR: a cost regression dressed as a
    security fix. Replacing `!cancelled()` or `always()` drops the arm the job's own steps
    depend on. Both are invisible to a presence-only guard scan, so the cores are pinned.
    """
    guarded = _guarded_jobs()
    for key, core in _GATING_CORES.items():
        assert key in guarded, f"{key} no longer carries the guard (or was renamed)"
        assert core in guarded[key], (
            f"{key} lost its pre-existing `{core}` predicate — the fork guard must be ANDed "
            f"into it, never substituted for it. Got: {guarded[key]!r}"
        )


def test_the_guard_cannot_be_outranked_by_an_or_in_the_existing_predicate():
    """`A || B && guard` is `A || (B && guard)` — GitHub binds `&&` tighter than `||`.

    So folding the guard into an unparenthesised `||` predicate leaves the job RUNNING for a
    fork PR whose `A` holds, which is the defect this change exists to close, dressed as a
    guard. Reproduced while landing #15408: `ci.yml:schema-drill`'s
    `migrations == 'true' || pglite == 'true'` needed the extra parentheses.
    """
    guarded = _guarded_jobs()
    offenders: list[str] = []
    for key, predicate in guarded.items():
        first_arm = predicate.find(f" && {FORK_GUARD_CORE}")
        if first_arm == -1:
            continue  # a bare guard: nothing to be outranked
        core = predicate[:first_arm].strip()
        if "||" not in core:
            continue
        balanced = core.startswith("(") and core.endswith(")")
        if not balanced:
            offenders.append(f"{key}: if: {predicate!r}")
    assert not offenders, (
        "the guard is a conjunct of a predicate containing a bare `||`, and `&&` binds tighter "
        "than `||` — a fork PR whose left arm holds still runs the job. Parenthesise the "
        "existing predicate before ANDing the guard in:\n  " + "\n  ".join(offenders)
    )


def test_a_guard_without_the_non_pull_request_arm_does_not_count():
    """Non-vacuity of the DETECTOR: a half-guard must not read as a guard.

    A predicate that only tests the fork condition skips `push` / `schedule` / `dispatch`
    / `workflow_call` runs too (no `pull_request` payload ⇒ an empty
    `head.repo.full_name`), which silently disables the job on main. If the detector
    accepted it, the whole file would certify a guard that turns the job off — so the
    half-guard is refused here as data, not argued about.
    """
    fork_arm_only = "github.event.pull_request.head.repo.full_name == github.repository"
    assert not is_guard(fork_arm_only), (
        "the detector accepted a predicate with only the fork arm — that predicate skips "
        "the job on push/schedule/dispatch as well, so it must never count as the guard"
    )
    assert not is_guard(""), "an absent `if:` is not a guard"

    # …and the full guard, in both spellings the workflows use (folded and one-line), is.
    folded = (
        "github.event_name != 'pull_request' ||\n"
        "      github.event.pull_request.head.repo.full_name == github.repository"
    )
    one_line = (
        "!cancelled() && (github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository)"
    )
    assert is_guard(folded), folded
    assert is_guard(one_line), one_line


def test_a_guard_with_a_swapped_operator_does_not_count():
    """Non-vacuity of the DETECTOR against the OPERATOR, not just the operands.

    The two arms are pinned as substrings, so a detector that ignores the operator accepts
    `… && …`: both operands are present and the predicate still reads as a guard, while
    its meaning is inverted. On a `push` / `schedule` / `workflow_call` run
    `github.event.pull_request` is absent, so a LEADING fork comparison is false, the whole
    `&&` is false, and the job is skipped on main — the precise failure the
    `event_name != 'pull_request' ||` arm exists to prevent (measured: this file stayed
    `4 passed` with `redis-guard.yml`'s `||` flipped to `&&` before the operator was
    folded into the arm).
    """
    swapped_folded = (
        "github.event.pull_request.head.repo.full_name == github.repository &&\n"
        "      github.event_name != 'pull_request'"
    )
    swapped_one_line = (
        "!cancelled() && (github.event.pull_request.head.repo.full_name == "
        "github.repository && github.event_name != 'pull_request')"
    )
    for swapped in (swapped_folded, swapped_one_line):
        assert not is_guard(swapped), (
            "the detector accepted a guard whose operator was swapped for `&&` — that "
            f"predicate skips the job on every non-pull_request run. Got: {swapped!r}"
        )


def test_only_the_recorded_jobs_name_the_self_hosted_pool():
    """No job may ACQUIRE a literal pool label in this change — the dangerous direction.

    #15408 is about which CODE a job may run, not where it is scheduled: `runs-on:` is
    untouched, and `scripts/ci_runner_gate.sh` / `CI_SHARD_ROUTING` / the fallback policy are
    not this file's to edit. Pinned by name too, so a rename cannot empty the scan.
    """
    literal = {
        (name, job_id)
        for name, doc in _workflow_docs().items()
        for job_id, job in (doc.get("jobs") or {}).items()
        if isinstance(job, dict) and "self-hosted" in str(job.get("runs-on"))
    }
    assert literal, (
        "no workflow names a `self-hosted` runs-on any more — this scan is blind, and the "
        "pool-literal population it certifies is empty"
    )
    assert literal == set(LITERAL_POOL_JOBS), (
        "the set of jobs naming the self-hosted pool changed: "
        f"added {sorted(literal - set(LITERAL_POOL_JOBS))}, "
        f"removed {sorted(set(LITERAL_POOL_JOBS) - literal)}. Scheduling is out of scope for "
        "the fork-pr guard (#15408 constraint) — re-anchor this pin only with a decision."
    )


def _base_ref() -> str | None:
    """A resolvable ref to diff `runs-on:` against, or None when the checkout has no history."""
    candidates = []
    if os.environ.get("GITHUB_BASE_REF"):
        candidates.append(f"origin/{os.environ['GITHUB_BASE_REF']}")
    candidates += ["origin/main", "main", "HEAD~1"]
    for ref in candidates:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=REPO, capture_output=True, text=True,
        )
        if proc.returncode == 0:
            return ref
    return None


def test_no_runs_on_value_changed_against_the_base_ref():
    """`runs-on:` is byte-identical to the base — the change is about code, not scheduling.

    A fork-PR guard that quietly moved a job onto (or off) the pool would be a different
    decision wearing this one's clothes; the issue forbids it twice. Compared per JOB, from the
    base blob, so a reformat elsewhere cannot hide a value change.
    """
    ref = _base_ref()
    if ref is None:
        pytest.skip("no base ref resolvable in this checkout — nothing to diff runs-on against")
    problems: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        rel = f".github/workflows/{path.name}"
        proc = subprocess.run(["git", "show", f"{ref}:{rel}"], cwd=REPO,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            continue  # new workflow: nothing to compare
        try:
            base_doc = yaml.safe_load(proc.stdout) or {}
            head_doc = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:  # pragma: no cover — other pins own syntax
            continue
        base_jobs = base_doc.get("jobs") or {}
        for job_id, job in (head_doc.get("jobs") or {}).items():
            if not isinstance(job, dict) or job_id not in base_jobs:
                continue
            before = base_jobs[job_id].get("runs-on")
            after = job.get("runs-on")
            if before != after:
                problems.append(f"{path.name}:{job_id}: {before!r} → {after!r}")
    assert not problems, (
        f"`runs-on:` changed against {ref} — the fork-pr guard must not move a job's runner "
        "(#15408 constraint; scheduling is governed by scripts/ci_runner_gate.sh):\n  "
        + "\n  ".join(problems)
    )
