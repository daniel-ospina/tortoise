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
`A` holds still runs the job. `test_the_guard_is_a_top_level_conjunct_of_every_guarded_job`
is that arm — it grades the guard's POSITION, so a disjunction either side is refused.

WHAT THIS DOES NOT POLICE
-------------------------
Whether the pool ANSWERS a label at all is governed by `scripts/ci_runner_gate.sh` and the label
contract in `docs/ops/ci-runner-x64.md`, not by this file — this change touches no `runs-on:` and
no scheduling policy (pinned by `test_no_runs_on_value_changed` and
`test_only_the_recorded_jobs_name_the_self_hosted_pool`).

The population here is "every job a `pull_request` event can REACH that steps an
`actions/checkout`". `pull_request_target` workflows are outside it by construction — they run
the DEFAULT branch's code, never the PR's, so guarding them would break the review gate and
protect nothing (`RECORDED_EXEMPTIONS` records that boundary rather than leaving it implied).
A reusable-workflow caller (`uses:`) has no steps of its own here, so its code runs in the
called workflow, where the same scan applies if that workflow is in this repo.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"

from tests._fork_guard import (  # noqa: E402
    FORK_GUARD_CORE,
    GUARD_ARMS,
    admits_pull_request,
    guard_is_a_conjunct,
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
    # ── measured additions: each one a pin that would otherwise be reversed ─────────────
    "security.yml:secrets": "`tests/test_15251_security_baseline.py` pins this job REACHABLE on "
                            "pull_request (its resolver refuses a compound `if:`), and the gitleaks "
                            "binary itself executes none of the checkout. ⛔ NOT 'runs nothing from "
                            "the checkout': two inline `python3 -P -c` TOML reads DO run with the "
                            "checkout as CWD (`.github/workflows/security.yml`), and `python -c` "
                            "puts the CWD on `sys.path` — so a plain `python3 -c` would import a "
                            "fork's `tomllib.py`. `-P` (`PYTHONSAFEPATH`) is what makes that "
                            "unreachable, and `test_every_exempted_job_that_runs_inline_python_pins_the_safe_path_"
                            "flag` keeps it that way — scoped to the EXEMPTED jobs on purpose, since a "
                            "repo-wide deny-list reds on `$RUNNER_TEMP`-only readers and on "
                            "`pull_request_target` jobs that never check out the PR head. "
                            "(An earlier cut of this reason named "
                            "`test_no_pull_request_job_runs_python_with_the_cwd_on_sys_path`, which "
                            "was never committed anywhere — a citation to a control that does not "
                            "exist is worse than none, because it reads as covered.)",
    "security.yml:dependencies": "same pin, and it runs only the pinned dependency-review action "
                                 "over the API diff — no repo code is executed",
}

#: `file:job` → why this job is NOT in `_checkout_population()` — the boundary DECLARED rather
#: than implied. Kept SEPARATE from `RECORDED_EXEMPTIONS` because the two make different claims:
#: an exemption says "the scan sees this job and it is safe", an entry here says "the scan does
#: not see it at all". Only the second kind is a fact about the scan, and it must stay TRUE: if one
#: of these ever lands in the population the reason has gone stale and the job must be graded as a
#: real gap, so the liveness test asserts membership in both directions.
OUT_OF_POPULATION: dict[str, str] = {
    # ── the #15408 census's `uses:` trio: visible to GitHub, invisible to the scan ──────
    "ci.yml:agent-infra-ci": "`uses:` a reusable workflow, so `_has_checkout` cannot see its "
                             "`actions/checkout` — and `needs: changes` (guarded) is what skips "
                             "the cascade on a fork PR, pinned by the cascade test below",
    "ci.yml:drift-check": "`uses:` a reusable workflow — same cascade pin as agent-infra-ci",
    "ci.yml:dashboard-js-tests": "`uses:` a reusable workflow — same cascade pin as "
                                 "agent-infra-ci",
    "python-ci.yml:python-ci-gate": "the REQUIRED aggregate: one shell step, NO checkout, so no "
                                    "repo code — it does read `github.event_name` and the fork "
                                    "expression to tell a fork-PR skip from a lost shard, which is "
                                    "why it is not itself guarded",
    "ai-review-gate.yml:ai-review-gate": "`pull_request_target` only, so no `pull_request` event "
                                         "reaches it and it runs the DEFAULT branch's code",
    "inbound-relay.yml:relay": "`pull_request_target` only — the same boundary as the gate",
    "python-ci.yml:canary-streak": "its OWN predicate is `github.event_name == 'push'`, so a "
                                   "`pull_request` event cannot reach it — the same reason "
                                   "python-ci-gate leaves it out of `needs:`",
}

#: The `uses:` jobs whose `actions/checkout` happens INSIDE the reusable workflow, where
#: `_has_checkout` cannot see it — so the scan is BLIND to them, not reassured about them. What
#: keeps fork code off the pool is the `needs: changes` cascade, and `changes` carries the guard,
#: so a fork PR skips the whole chain. Pinned as data so that reason is MEASURED by
#: `test_each_reusable_workflow_job_is_skipped_by_the_guarded_cascade` rather than resting on prose.
REUSABLE_WORKFLOW_CASCADE: tuple[str, ...] = (
    "ci.yml:agent-infra-ci",
    "ci.yml:drift-check",
    "ci.yml:dashboard-js-tests",
)

#: The jobs that named the pool LITERALLY before #15408. Pinned by NAME so a rename cannot make
#: the self-hosted scan below vacuous, and so the three the earlier decision reviewed stay
#: reviewable.
LITERAL_POOL_JOBS = frozenset({
    ("ci.yml", "repo-harnesses"),
    ("closes-coherence.yml", "closes-coherence"),
    # #13946 proposal 3: the partial-close WRITER. Same housekeeping pin as `closes-coherence`
    # (owner decision 2026-11-18: housekeeping jobs were queueing on the hosted pool while 18
    # self-hosted runners sat idle) and NOT part of this file's fork population — an `issues`
    # event reaches it and no `pull_request` does, so a fork cannot make it run repo code.
    ("partial-close-guard.yml", "guard"),
    ("redis-guard.yml", "redis-guard"),
    # Push/dispatch-only publishing jobs — they name the pool by design and no `pull_request`
    # event can reach them (the workflow's triggers), so they are not part of the guard's
    # population; pinned here so the set cannot change silently.
    ("publish-selfhost.yml", "build-and-publish"),
    ("publish-selfhost.yml", "smoke"),
    # #11193: the record backup/restore drill targets the IPv6-only Supabase direct
    # host; GitHub-hosted ubuntu-latest has no outbound IPv6 (run 52112673146).
    # `workflow_dispatch`-only, so no `pull_request` event reaches it and no fork
    # PR code runs on the pool; pinned so the set cannot change silently.
    ("record-backup.yml", "record-backup"),
    # #17224: the 180-day feedback retention purge uses TORTOISE_RECORD_BACKUP_DSN
    # targeting the same IPv6-only Supabase direct host; GitHub-hosted ubuntu-latest
    # has no outbound IPv6 (runs 51898533115, 52058512692, 52226464786).
    # `schedule`/`workflow_dispatch`-only, so no `pull_request` event reaches it.
    ("memory-feedback-retention.yml", "purge"),
})

#: Each guarded job's PRE-EXISTING predicate, by a substring that must survive — the
#: "ANDed in, not substituted" contract as data. A SPOT CHECK of six of the ~34 guarded jobs, not
#: the whole set: the predicate text is pinned where it has a behavioural consequence elsewhere
#: (`test_ci_selection.py` owns the path filters), and the universal arm is
#: `test_the_guard_is_a_top_level_conjunct_of_every_guarded_job`, which grades the guard's
#: position in EVERY guarded predicate. Stated so this map is not read as covering all of them.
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
#: workflow. This file's population is 38, and the arithmetic is `37 - canary-streak + secrets`
#: `+ dependencies`: the census counted `canary-streak` (push-only by its own `if:`, so no PR can
#: reach it), and `security.yml` landed AFTER that census with its two jobs — so `dependency-audit`
#: is not a second subtraction, it has simply never been in either count. Being schedule/dispatch
#: only, it is excluded by reachability like `canary-streak`. A FLOOR, not a ceiling — a new job is
#: welcome (it must carry the guard); a SHRINKING scan is not.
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
    """Every exemption names a real job, gives a reason, and is a gap THIS SCAN SEES.

    An exemption whose job vanished (rename, moved file) is a hole nobody can see; an
    exemption for a job that DOES carry the guard is worse — it reads as a recorded decision to
    let outsider code onto the fleet when the guard is in fact in place. And an exemption for a
    job the scan never reports is not an exemption at all: it is a boundary, and it belongs in
    `OUT_OF_POPULATION` where the claim being made is "the scan cannot see this", not "this is
    safe". That direction is asserted too, because a job that ENTERS the population makes its
    recorded boundary reason stale — silently, since nothing else reads it.
    """
    docs = _workflow_docs()
    guarded = _guarded_jobs()
    population = _checkout_population()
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
        if key in population:
            continue
        problems.append(
            f"{key}: NOT in the checkout population, so it is not a gap this exemption covers — "
            "move it to OUT_OF_POPULATION (or, if the scan should be seeing it, fix the scan)"
        )
    for key, reason in OUT_OF_POPULATION.items():
        file, _, job = key.partition(":")
        if file not in docs:
            problems.append(f"{key}: no workflow file named {file!r}")
        elif job not in (docs[file].get("jobs") or {}):
            problems.append(f"{key}: {file} defines no job {job!r}")
        if not reason.strip():
            problems.append(f"{key}: no reason recorded")
        if key in population:
            problems.append(
                f"{key}: declared OUT of the population but the scan now SEES it — the recorded "
                "reason has gone stale, so grade it as a real gap instead"
            )
    assert not problems, (
        "RECORDED_EXEMPTIONS / OUT_OF_POPULATION is out of date:\n  " + "\n  ".join(problems)
    )


def test_each_reusable_workflow_job_is_skipped_by_the_guarded_cascade():
    """The `uses:` jobs: the reason they are safe is a `needs:` chain, so pin the chain.

    Their `actions/checkout` lives inside the reusable workflow, where `_has_checkout` cannot
    see it, so the scan is BLIND to them rather than reassured — and the exemption's job is to
    say so. What actually keeps fork code off the pool is `needs: changes`: `changes` carries the
    guard, a skipped `needs:` skips the dependent job, and the whole cascade is therefore never
    dispatched on a fork PR. Asserted piece by piece, because a `needs:` removed in a refactor
    would leave three jobs whose recorded reason reads as satisfied while nothing gates them.
    """
    docs = _workflow_docs()
    problems: list[str] = []
    for key in REUSABLE_WORKFLOW_CASCADE:
        file, _, job_id = key.partition(":")
        job = (docs[file].get("jobs") or {}).get(job_id)
        if job is None:
            problems.append(f"{key}: no such job")
            continue
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        if "changes" not in needs:
            problems.append(
                f"{key}: does not `needs: changes`, so nothing skips it on a fork PR and the "
                f"reusable workflow's checkout runs fork code on the pool (needs: {needs!r})"
            )
            continue
        changes = (docs[file].get("jobs") or {}).get("changes") or {}
        if not is_guard(changes.get("if")):
            problems.append(
                f"{key}: `needs: changes`, but `changes` no longer carries the guard — the "
                "cascade no longer skips this job on a fork PR"
            )
    assert not problems, "reusable-workflow cascade is broken:\n  " + "\n  ".join(problems)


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


def _workflow_if(entry: str) -> object:
    """The `if:` of a `file:job` population entry."""
    file, _, job_id = entry.partition(":")
    job = (_workflow_docs()[file].get("jobs") or {}).get(job_id) or {}
    return job.get("if")


def _carries_both_arms(predicate: object) -> bool:
    """Raw containment of BOTH arms — the independent oracle the position pin selects on.

    Deliberately not `is_guard`: the pin grades a rule that `is_guard` also enforces, so a
    candidate set filtered by that function would be a tautology (measured: forcing it to False
    left the pin PASSING while the scan red). This shares no code with
    `guard_is_a_conjunct` — only the arm STRINGS, which are the contract.
    """
    text = " ".join(str(predicate or "").replace('"', "'").split())
    return all(arm in text for arm in GUARD_ARMS)


def test_the_guard_is_a_top_level_conjunct_of_every_guarded_job():
    """`is_guard` proves the arms are PRESENT and POSITIONED; this proves it for the whole tree.

    GitHub binds `&&` tighter than `||`, so the guard only subtracts fork PRs when it is a
    top-level CONJUNCT. Written as a disjunct it is defeated by the other operand:
    `A || (guard)` runs the job for a fork PR whose `A` holds, and `(guard) || A` likewise —
    both are the defect this change exists to close, dressed as a guard. Reproduced while
    landing #15408: `ci.yml:schema-drill`'s `migrations == 'true' || pglite == 'true'` needed the
    extra parentheses.

    The RULE lives in `tests/_fork_guard.guard_is_a_conjunct`. This pin deliberately does NOT
    take its candidate set from `is_guard` — that is the same function, so a pin filtered by it
    can never fail, and an earlier revision of this docstring claimed a sweep while measuring
    nothing. The population is the candidate set instead, selected with a RAW arm-containment
    test that shares no code with the rule under test, so a predicate that carries both arms but
    outranks them is still named here even if the detector's own notion of "a guard" changes.
    """
    offenders = [
        f"{entry}: if: {_workflow_if(entry)!r}"
        for entry in _checkout_population()
        if _carries_both_arms(_workflow_if(entry))
        and not guard_is_a_conjunct(_workflow_if(entry))
    ]
    assert not offenders, (
        "the guard is not a top-level conjunct of the `if:`, so `||` (or a nested group) can "
        "outrank it and a fork PR whose other operand holds still runs the job. Parenthesise the "
        "existing predicate and AND the guard in:\n  " + "\n  ".join(offenders)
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


#: `file:job` -> the `runs-on:` value every job in the guard's population carries, recorded at
#: the time #15408 landed. A committed snapshot, not a diff against a base ref: the CI checkout is
#: depth 1, where `origin/main` and `HEAD~1` do not resolve, so the diff arm went to
#: `pytest.skip` on every CI run — the one guarantee the issue states twice ("no `runs-on:`
#: value changed") was enforced only on a developer box, which is exactly where it does not
#: matter. A snapshot is hermetic and deterministic, and it fails in both directions: a job that
#: changes its runner AND a job that silently leaves the population (the key sets must match).
#: Re-anchor only with a scheduling decision — routing is `scripts/ci_runner_gate.sh`'s.
_RUNS_ON_SNAPSHOT: dict[str, str] = {
    "ci.yml:changes": 'ubuntu-latest',
    "ci.yml:client-build": 'ubuntu-latest',
    "ci.yml:dashboard-e2e": 'ubuntu-latest',
    "ci.yml:docs": 'ubuntu-latest',
    "ci.yml:flip-gate": 'ubuntu-latest',
    "ci.yml:hosted-e2e": 'ubuntu-latest',
    "ci.yml:legal-e2e": 'ubuntu-latest',
    "ci.yml:license-surface": 'ubuntu-latest',
    "ci.yml:migration-append-only": 'ubuntu-latest',
    "ci.yml:migration-unique-prefix": 'ubuntu-latest',
    "ci.yml:ops-harnesses": 'ubuntu-latest',
    "ci.yml:packaging-smoke": 'ubuntu-latest',
    "ci.yml:pricing-artifact": 'ubuntu-latest',
    "ci.yml:repo-harnesses": ['self-hosted', 'self-hosted-x64'],
    "ci.yml:schema-drill": 'ubuntu-latest',
    "ci.yml:test-isolation": 'ubuntu-latest',
    "ci.yml:uv-lock-check": 'ubuntu-latest',
    "ci.yml:website-functions-typecheck": 'ubuntu-latest',
    "ci.yml:welcome-e2e": 'ubuntu-latest',
    "closes-coherence.yml:closes-coherence": ['self-hosted', 'self-hosted-x64'],
    "cypher-diff.yml:differential": 'ubuntu-latest',
    "drift-guard.yml:drift-guard": 'ubuntu-latest',
    "python-ci.yml:changes": 'ubuntu-latest',
    "python-ci.yml:ci-introduced-failure": 'ubuntu-latest',
    "python-ci.yml:manifest-integrity": 'ubuntu-latest',
    "python-ci.yml:packs-compile": 'ubuntu-latest',
    # #15475's lint leg — added after the #15408 census, so it enters this snapshot here.
    "python-ci.yml:ruff": 'ubuntu-latest',
    "python-ci.yml:surface-guard": 'ubuntu-latest',
    "python-ci.yml:test": '${{ fromJSON(matrix.runner) }}',
    "python-ci.yml:test-carve-out": 'ubuntu-latest',
    "python-ci.yml:test-concurrency-falkor": 'ubuntu-latest',
    "python-ci.yml:test-d14-hosted-api": 'ubuntu-latest',
    "python-ci.yml:test-record-postgres": 'ubuntu-24.04',
    "python-ci.yml:test-slow": 'ubuntu-24.04',
    "python-ci.yml:test-track-b": 'ubuntu-latest',
    "python-ci.yml:workflow-lint": 'ubuntu-24.04',
    "redis-guard.yml:redis-guard": ['self-hosted', 'self-hosted-x64'],
    "security.yml:dependencies": 'ubuntu-latest',
    "security.yml:hygiene": 'ubuntu-latest',
    "security.yml:secrets": 'ubuntu-latest',
}


def test_no_runs_on_value_changed():
    """`runs-on:` is what it was — this change is about which CODE a job may run.

    A fork-PR guard that quietly moved a job onto (or off) the pool would be a different
    decision wearing this one's clothes; the issue forbids it twice, and the population it
    applies to is exactly the set this file already certifies. Asserted against a committed
    snapshot rather than a git base, because a depth-1 CI checkout has no base to diff and the
    skip that produced was invisible.
    """
    docs = _workflow_docs()
    actual: dict[str, object] = {}
    for key in _checkout_population():
        file, _, job_id = key.partition(":")
        job = (docs[file].get("jobs") or {}).get(job_id) or {}
        actual[key] = job.get("runs-on")
    problems = [
        f"{key}: {_RUNS_ON_SNAPSHOT[key]!r} -> {actual[key]!r}"
        for key in sorted(set(_RUNS_ON_SNAPSHOT) & set(actual))
        if _RUNS_ON_SNAPSHOT[key] != actual[key]
    ]
    problems += [
        f"{key}: new in the population, no recorded runner" for key in sorted(set(actual) - set(_RUNS_ON_SNAPSHOT))
    ]
    problems += [
        f"{key}: no longer in the population, but a runner is recorded"
        for key in sorted(set(_RUNS_ON_SNAPSHOT) - set(actual))
    ]
    assert not problems, (
        "`runs-on:` moved, or the population moved under it — the fork-pr guard must not change "
        "a job's runner (#15408 constraint; scheduling is governed by "
        "scripts/ci_runner_gate.sh):\n  " + "\n  ".join(problems)
    )


# ── the OTHER way an exempted job can run the checkout's code: the CWD ───────
# `RECORDED_EXEMPTIONS` certifies a job SAFE. One of the reasons in that map said
# the job "runs nothing from the checkout" — which was false: two inline
# `python3 -c` TOML reads run with the checkout as CWD (`.github/workflows/
# security.yml`), and for `-c` the interpreter puts `''` on `sys.path`, so a plain
# `import tomllib` loads a FORK's `tomllib.py` and executes its body on a pool
# runner (`-P` / `PYTHONSAFEPATH` is what removes that entry). An exemption is a
# claim the scanner cannot check, so the claim is graded here: every exempted job
# that shells out to inline Python must pin the safe-path flag, and the test names
# the job that stopped doing it rather than leaving it to the reason's prose.
# Scoped to the exempted jobs ON PURPOSE: a repo-wide deny-list would red on
# `$RUNNER_TEMP`-only readers and `pull_request_target` jobs that never check out
# the PR head, and a gate that cries wolf is the one that gets relaxed.
_INLINE_PY_RE = re.compile(r"\bpython3?(?:\s+[^\s|;&]+)*\s+-c\b")
_SAFEPATH_FLAGS = ("-P", "-I")


def test_every_exempted_job_that_runs_inline_python_pins_the_safe_path_flag():
    """An exemption saying "no checkout code runs" is graded, not believed."""
    docs = _workflow_docs()
    offenders: list[str] = []
    for key in RECORDED_EXEMPTIONS:
        file, _, job_id = key.partition(":")
        job = (docs.get(file, {}).get("jobs") or {}).get(job_id)
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            run = step.get("run") if isinstance(step, dict) else None
            if not isinstance(run, str):
                continue
            for line in run.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                match = _INLINE_PY_RE.search(line)
                if not match:
                    continue
                head = (line[: match.start()] + line[match.start() : match.end()]).split()
                if any(flag in head for flag in _SAFEPATH_FLAGS) or "PYTHONSAFEPATH" in line:
                    continue
                offenders.append(f"{key} — {line.strip()[:110]}")
    assert not offenders, (
        "an EXEMPTED job runs inline Python with the checkout as CWD, and `-c` puts "
        "`sys.path[0] = ''` — so a fork's own module is imported and executed. Either add "
        "`-P` (`PYTHONSAFEPATH`) / run it from `$RUNNER_TEMP`, or delete the exemption and "
        "guard the job (#15408):\n  " + "\n  ".join(offenders)
    )
