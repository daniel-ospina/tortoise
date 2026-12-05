"""Outsider (fork) code must never run on the self-hosted pool (#15267 A).

WHY THIS IS A TEST AND NOT A CONVENTION
---------------------------------------
The repository is PUBLIC (8 forks at the time of the decision), and a `pull_request`
run checks out the PR's own head. Three jobs name the pool explicitly
(`runs-on: [self-hosted, self-hosted-x64]`) and are reachable from `pull_request`, so
each of them hangs the *fork's own code* off the boxes that also hold the agent fleet's
checkouts, credentials and state:

    redis-guard.yml     :: redis-guard      — runs `python tools/redis-guard.py` FROM THE
                                             PR CHECKOUT, and the job's own `paths:`
                                             filter lists that file, so a fork can both
                                             trigger the job and supply the script
    closes-coherence.yml:: closes-coherence — `tools/closes_landing.py`, `tools/issue_process_lint.py`
    ci.yml             :: repo-harnesses    — the repo's `*.test.sh` harnesses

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

WHAT THIS DOES NOT POLICE
-------------------------
`ubuntu-latest` jobs are out of scope ON PURPOSE. Whether the fallback pool answers that
label is governed by `scripts/ci_runner_gate.sh` and the label contract in
`docs/ops/ci-runner-x64.md`, not by this file — and a lint that flagged every
`ubuntu-latest` job would red every workflow in the tree for a property it does not own.
The population here is exactly "a `runs-on` that names `self-hosted` LITERALLY". That is
NOT the only way a fork's code can reach a fleet box, and this file must not be read as
saying it is: `python-ci.yml`'s matrix form (`runs-on: ${{ fromJSON(matrix.runner) }}`)
emits `[self-hosted, self-hosted-x64]` on the pooled rows under `CI_SHARD_ROUTING=pool-split`,
and a job naming `ubuntu-latest` can be answered by a pool runner through the fallback label.
The `ubuntu-latest` route is governed by `scripts/ci_runner_gate.sh` and the label contract;
the split route BYPASSES that gate — the selector emits the pair literally
(`tools/ci_selection.py`, `SHARD_RUNNER_X64`) and so has no hosted fallback (the runbook says
the same at its pool-split residual). `_runs_on_names_pool` is a text reader
(`"self-hosted" in str(runs_on)`) and cannot see either shape. Widening this scan to
matrix-derived labels is deliberately NOT in this change — it would remove automatic PR checks
for fork PRs across the whole matrix — and the PR body records that as a follow-up.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"

#: The two arms a pool guard must carry, spelled exactly. Normalised whitespace, so the
#: YAML's folded `>-` and a single-line `if:` compare equal — the spelling is the
#: contract, because both arms are expressions GitHub evaluates, not prose.
#: ⛔ THE `||` IS PART OF THE FIRST ARM, NOT PUNCTUATION. Pinned without it, the detector
#: asked only whether both OPERANDS appear, and swapping the operator for `&&` keeps both
#: substrings while inverting the guard into the exact defect it exists to prevent: a
#: `push` / `schedule` / `workflow_call` run carries no `pull_request` payload, so a
#: leading fork comparison is false and the whole predicate is false — the job is
#: silently off on main. `test_a_guard_with_a_swapped_operator_does_not_count` is the arm.
GUARD_ARMS = (
    "github.event_name != 'pull_request' ||",
    "github.event.pull_request.head.repo.full_name == github.repository",
)

#: A pool job that may NOT carry the guard, keyed `file:job`, each with the one-line
#: reason it is safe to reach the pool from `pull_request`. DECLARED rather than
#: omitted: an undeclared gap and a covered job look identical from the workflow file,
#: and the scan below reports every such job, so this map cannot quietly grow.
#:
#: ⛔ EMPTY IS THE CURRENT, MEASURED STATE — all three pool jobs carry the guard. An
#: entry here is a decision to let outsider code onto the fleet, and it must say why
#: that is safe (e.g. the job never executes anything from the checkout).
RECORDED_EXEMPTIONS: dict[str, str] = {}


def _normalise(predicate: object) -> str:
    """Whitespace-fold an `if:` value so a folded scalar and a one-liner compare equal."""
    return re.sub(r"\s+", " ", str(predicate or "")).strip()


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


def _runs_on_names_pool(runs_on: object) -> bool:
    return "self-hosted" in str(runs_on)


def _is_guard(predicate: object) -> bool:
    """True only when BOTH arms are present in the job's `if:`.

    Both, not either: see the module docstring — the non-pull_request arm is what keeps
    the job alive on main.
    """
    text = _normalise(predicate)
    return all(arm in text for arm in GUARD_ARMS)


def _pool_jobs() -> list[tuple[str, str, str]]:
    """`(workflow file, job id, normalised if:)` for every pool job reachable from a fork.

    "Reachable from a fork" is `pull_request` in the workflow's triggers. A reusable
    workflow has no triggers of its own, so it is reached through its caller — measured
    at this head, the only such caller is `main-health-nightly.yml` → `ci.yml`, whose
    `repo-harnesses` job is scanned from `ci.yml` itself.
    """
    found: list[tuple[str, str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        try:
            workflow = yaml.safe_load(path.read_text())
        except yaml.YAMLError:
            # A workflow this file cannot parse is not a pass — `tests/test_workflow_*.py`
            # own syntax. Skipping keeps THIS scan's failures about the guard, not YAML.
            continue
        if not isinstance(workflow, dict) or "pull_request" not in _triggers(workflow):
            continue
        for job_id, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            if _runs_on_names_pool(job.get("runs-on")):
                found.append((path.name, job_id, _normalise(job.get("if"))))
    return found


def test_every_pool_job_reachable_from_a_fork_pull_request_carries_the_skip_guard():
    """The scan: a `pull_request`-reachable `self-hosted` job either guards or is declared.

    Fails when a guard is REMOVED from a job (the shape this change fixed) and when a NEW
    pool job is added without one — both are the same hazard: outsider code on a fleet box.
    """
    pool_jobs = _pool_jobs()
    assert pool_jobs, (
        "the scan found no `pull_request`-reachable job with a `self-hosted` runs-on — "
        "either the marker changed or this scan stopped reading the workflows, and an "
        "empty population is NOT a clean bill of health"
    )

    unguarded = [
        f"{file}:{job} — if: {predicate or '<none>'}"
        for file, job, predicate in pool_jobs
        if not _is_guard(predicate) and f"{file}:{job}" not in RECORDED_EXEMPTIONS
    ]
    assert not unguarded, (
        "these jobs run on the self-hosted pool and are reachable from a `pull_request`, "
        "so a fork PR's own code would execute on a fleet box. Add the skip guard "
        "(`github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository`) to the job's "
        "`if:`, ANDing it into any existing predicate, or record the job in "
        "RECORDED_EXEMPTIONS with its reason:\n  " + "\n  ".join(unguarded)
    )


def test_the_three_jobs_the_decision_names_carry_the_guard():
    """The named population, pinned by name — so a rename cannot make the scan vacuous.

    `test_every_pool_job_…` above is satisfied by an EMPTY population of the three; this
    one fails if any of the three disappears from the scan (renamed job, changed
    `runs-on`, lost trigger) even though the remaining workflows still pass.
    """
    pool_jobs = {(file, job): predicate for file, job, predicate in _pool_jobs()}
    expected = {
        ("redis-guard.yml", "redis-guard"),
        ("closes-coherence.yml", "closes-coherence"),
        ("ci.yml", "repo-harnesses"),
    }
    missing = expected - set(pool_jobs)
    assert not missing, (
        "the pool jobs this decision names are no longer discoverable as "
        f"`self-hosted` + `pull_request` — re-anchor this pin: {sorted(missing)}; "
        f"found {sorted(pool_jobs)}"
    )

    unguarded = {key: pool_jobs[key] for key in expected if not _is_guard(pool_jobs[key])}
    assert not unguarded, (
        "the guard is missing (or only half-present) on a job this decision names: "
        f"{unguarded}"
    )


def test_an_existing_if_is_and_ed_into_rather_than_replaced():
    """`ci.yml::repo-harnesses` carried `!cancelled()` before this guard, so it survives.

    The guard was ANDed into that predicate. Replacing it (the obvious mistake) would
    drop the cancellation arm the job's own steps depend on, and every other assertion in
    this file would still pass.
    """
    pool_jobs = {(file, job): predicate for file, job, predicate in _pool_jobs()}
    predicate = pool_jobs.get(("ci.yml", "repo-harnesses"))
    assert predicate is not None, "ci.yml::repo-harnesses is no longer a pool job"
    assert "!cancelled()" in predicate, (
        "ci.yml::repo-harnesses lost its pre-existing `!cancelled()` predicate — the fork "
        f"guard must be ANDed into it, not substituted for it. Got: {predicate!r}"
    )
    assert _is_guard(predicate), f"the fork guard is not on the job: {predicate!r}"


def test_a_guard_without_the_non_pull_request_arm_does_not_count():
    """Non-vacuity of the DETECTOR: a half-guard must not read as a guard.

    A predicate that only tests the fork condition skips `push` / `schedule` / `dispatch`
    / `workflow_call` runs too (no `pull_request` payload ⇒ an empty
    `head.repo.full_name`), which silently disables the job on main. If the detector
    accepted it, the whole file would certify a guard that turns the job off — so the
    half-guard is refused here as data, not argued about.
    """
    fork_arm_only = "github.event.pull_request.head.repo.full_name == github.repository"
    assert not _is_guard(fork_arm_only), (
        "the detector accepted a predicate with only the fork arm — that predicate skips "
        "the job on push/schedule/dispatch as well, so it must never count as the guard"
    )
    assert not _is_guard(""), "an absent `if:` is not a guard"

    # …and the full guard, in both spellings the workflows use (folded and one-line), is.
    folded = (
        "github.event_name != 'pull_request' ||\n"
        "      github.event.pull_request.head.repo.full_name == github.repository"
    )
    one_line = (
        "!cancelled() && (github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository)"
    )
    assert _is_guard(folded), folded
    assert _is_guard(one_line), one_line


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
        assert not _is_guard(swapped), (
            "the detector accepted a guard whose operator was swapped for `&&` — that "
            f"predicate skips the job on every non-pull_request run. Got: {swapped!r}"
        )
