"""The schema↔app co-move window (#3627) — guard for the Supabase deploy path.

``.github/workflows/supabase-deploy.yml`` applies migrations, deploys the three
edge functions and, until #3627, STOPPED there: flipping the Fly app
(``deploy-hosted.yml``) was a SECOND operator dispatch. The tenancy rename
(``supabase/migrations/20260915000001_tenancy_team_to_org.sql``, #3543) is a
hard cut at the wire level — ``provision_team`` is dropped and recreated with
``p_org_id``, and PostgREST resolves RPCs by PARAMETER NAME — so no single app
revision is compatible with both schemas. The schema therefore always landed
alone, and the app was guaranteed stale for the whole inter-run window: every
tenant-scoped read returned 0 rows and provisioning failed closed.

The file's own header comment asserted the co-move step existed (``3. DISPATCH
deploy-hosted …``) while no such step did — which is why the gap read as closed.

These tests pin the properties that make the claim true, against the PARSED
document and the workflow's ACTUAL ``run:`` text (no duplicated copy to drift),
following this repo's existing workflow guards (``tests/test_deploy_workflow.py``,
``tests/test_ai_review_gate_contract.py``):

1. the app-flip dispatch EXISTS, is the LAST step of the ``deploy`` job, and
   shares that job with the applies — so a failed apply skips it via GitHub's
   implicit ``success()``;
2. it is reachable only from a ``workflow_dispatch`` and only under the same
   secret gate as the applies — it can never fire on a push, and never fire
   when the applies were skipped;
3. it FAILS CLOSED: a refused API call (`gh` non-zero), and a 2xx carrying a
   body this step cannot read, both exit non-zero. A dispatch that silently
   no-ops looks like a closed window while leaving the gap, which is the defect
   #3627 exists to remove. The RESPONSE BODY is not the contract, though —
   GitHub has answered this endpoint with `204 No Content` and with `200` +
   run details at different times, so an empty body is a SUCCESS (requiring a
   run id there would red every successful co-move run and send the operator to
   re-dispatch a deploy that already happened);
4. the credential it relies on is GRANTED (workflow-level
   ``permissions: actions: write`` + ``GH_TOKEN: ${{ github.token }}``): the
   repo default is ``read``, so without the grant the API answers 403.

The behavioural tests execute the workflow's own ``run:`` block with a stubbed
``gh`` on ``PATH`` — hermetic, no network, no workflow state touched.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "supabase-deploy.yml"

# Step names, selected by NAME (never position): a rename or a deletion must
# fail loudly here rather than silently point these tests at another step.
_DISPATCH_STEP = "Dispatch deploy-hosted (the app flip)"
_REF_GUARD_STEP = "Refuse a non-main dispatch (the co-move is main-only)"
_APPLY_STEP = "Apply migrations"
_FUNCTION_STEPS = (
    "Deploy waitlist-subscribe edge function",
    "Deploy deck-view edge function",
    "Deploy tenant-provision edge function",
)

# The gate every apply step and the dispatch share. A dispatch that loses any
# clause of this can fire when the applies did not.
_APPLY_GATE = "github.event_name == 'workflow_dispatch' && env.SUPABASE_ACCESS_TOKEN != ''"

# GitHub's status-check functions. Their presence in `if:` would REPLACE the
# implicit success() ("A default status check of success() is applied unless
# you include one of these functions"), so the dispatch step must name none of
# them — that is what makes a failed apply skip it.
_STATUS_FUNCTIONS = ("always()", "failure()", "cancelled()", "success()")

# ── #7907: `gh api -f` is ALWAYS a string; typed fields need `-F` ──────────
# A request field that is a boolean or an integer in the endpoint's schema must
# be sent with `-F`, which coerces a bare literal to the typed JSON value. `-f`
# posts a STRING, and the API rejects the body before acting: the dispatches
# endpoint answered the flip with `HTTP 422 — For 'properties/
# return_run_details', "true" is not a boolean`, so no dispatch was ever
# created and the step's fail-closed message blamed the credential grant.
_TYPED_LITERAL = re.compile(r"^(?:true|false|-?\d+)$")
# `-f` is the shorthand for `--raw-field`; BOTH are the STRING field flag, and
# a guard that reads only the shorthand stops guarding the class the moment a
# call site spells it the long way (`gh api` accepts either). The `(?:\s+|=)`
# separator covers `--raw-field "x=1"` and `--raw-field=x=1`; the lookbehind
# keeps `--field` (the long form of the TYPED `-F`) from matching.
_STRING_FLAG = re.compile(
    r"""(?<![\w-])(?:-f|--raw-field)
        (?:\s+|=)
        (?:
            "(?P<qname>[A-Za-z_][A-Za-z0-9_\[\]]*)=(?P<qval>[^"]*)"
          | '(?P<sname>[A-Za-z_][A-Za-z0-9_\[\]]*)=(?P<sval>[^']*)'
          | (?P<name>[A-Za-z_][A-Za-z0-9_\[\]]*)=(?P<val>\S+)
        )""",
    re.VERBOSE,
)


@lru_cache(maxsize=1)
def _doc() -> dict:
    assert _WORKFLOW.is_file(), f"workflow not found: {_WORKFLOW}"
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _doc()["jobs"]["deploy"]["steps"]


def _step(name: str) -> dict:
    for step in _steps():
        if step.get("name") == name:
            return step
    raise AssertionError(
        f"{name!r} is not a step of the `deploy` job in {_WORKFLOW.name} — "
        "the guard these tests express no longer has anything to guard"
    )


def _index(name: str) -> int:
    return [s.get("name") for s in _steps()].index(name)


# ── Behavioural harness: run the step's own `run:` block offline ───────────


def _run_step(
    name: str,
    tmp_path: Path,
    *,
    gh_stdout: str = "",
    gh_rc: int = 0,
    watch_rc: int = 0,
    api_stdout: str = "",
    api_rc: int = 0,
    polls: tuple[str, ...] = (),
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute the named step's run block with a stubbed ``gh`` on PATH.

    The stub logs its argv to ``tmp_path/gh-argv.log`` (so a test can assert the
    request the step actually makes, not the one its comments claim).

    ``watch_rc`` is the exit status of ``gh run watch`` specifically, so a test
    can hold the dispatch SUCCEEDING while the flip FAILS — the #3627 P0 state,
    where the POST is accepted and the run is cancelled before the app flips.

    ``api_stdout`` / ``api_rc`` answer the step's READ of the run's own state
    (``gh api repos/<slug>/actions/runs/<id> --jq '[.status, (.conclusion //
    "-")] | @tsv'``). That read exists because `gh run watch` exits non-zero for
    a failed POLL as well as for a failed run, so the two arms must be
    distinguishable here: a test that could not answer the read would pin the
    old behaviour whatever the code did. ``api_rc`` non-zero models the API
    being unreadable.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    argv_log = tmp_path / "gh-argv.log"
    # Advance a scripted API timeline without waiting on the runner clock.
    timeline = tmp_path / "polls"
    timeline.write_text("".join(f"{poll}\n" for poll in polls))
    sleep = bindir / "sleep"
    sleep.write_text('#!/bin/bash\necho "$1" >> "$SLEEPS"\nexit "$SLEEP_RC"\n')
    sleep.chmod(0o755)
    gh = bindir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$@\" >> {shlex.quote(str(argv_log))}\n"
        'if [ "$1" = "run" ]; then\n'
        '  if (( $HTTP_404 )); then echo "failed to get run: HTTP 404" >&2; fi\n'
        f"  exit {watch_rc}\n"
        "fi\n"
        'if [ "$1" = "api" ]; then\n'
        '  case " $* " in\n'
        '    *"/actions/runs/"*)\n'
        '      if read -r poll < "$TIMELINE"; then\n'
        '        sed -i "1d" "$TIMELINE"\n'
        '        if [[ $poll == HTTP* ]]; then echo "$poll" >&2; exit 1; fi\n'
        '        echo "$poll"; exit 0\n'
        "      fi\n"
        f"      printf '%s\\n' {shlex.quote(api_stdout)}\n"
        f"      exit {api_rc}\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        f"printf '%s\\n' {shlex.quote(gh_stdout)}\n"
        f"exit {gh_rc}\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    script = tmp_path / "run.sh"
    script.write_text(_step(name)["run"], encoding="utf-8")

    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bindir}{os.pathsep}{env['PATH']}",
            "TIMELINE": str(timeline),
            "HTTP_404": str(int(bool(polls))),
            "SLEEPS": str(tmp_path / "sleeps"),
            "SLEEP_RC": "0",
            "GH_TOKEN": "stub-token-never-used",
            "REPO_SLUG": "daniel-ospina/tortoise",
            "APP_REF": "main",
            "RUN_REF": "refs/heads/main",
        }
    )
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, timeout=10
    )


def _argv(tmp_path: Path) -> str:
    log = tmp_path / "gh-argv.log"
    return log.read_text(encoding="utf-8") if log.is_file() else ""


def _run_blocks() -> list[tuple[str, str, str]]:
    """(job id, step name, `run:` text) for EVERY job in the workflow.

    The class guard must read the whole FILE, not only the `deploy` job: a
    typed `gh api -f` literal in another job is the same defect, and a guard
    that scanned only `deploy` while its own docstring promised the workflow
    would assert less than it says. `_steps()` stays deploy-only because the
    co-move tests are about that job.
    """
    blocks: list[tuple[str, str, str]] = []
    for job_id, job in (_doc().get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for step in (job.get("steps") or []):
            run = step.get("run")
            if run:
                blocks.append((job_id, step.get("name") or "", run))
    return blocks


def _string_flags() -> list[tuple[str, str, str]]:
    """`gh api -f`/`--raw-field` flags as (step, name, value), every job.

    Read from the ACTUAL `run:` text (never a duplicated copy that could drift
    from the workflow), the same source the other guards in this file parse.
    """
    found: list[tuple[str, str, str]] = []
    for _job, step_name, run in _run_blocks():
        for match in _STRING_FLAG.finditer(run):
            name = next(
                g for g in (match.group("qname"), match.group("sname"), match.group("name"))
                if g is not None
            )
            value = next(
                (g for g in (match.group("qval"), match.group("sval"), match.group("val"))
                 if g is not None),
                "",
            )
            found.append((step_name, name, value))
    return found


@pytest.fixture(scope="module", autouse=True)
def _require_tools() -> None:
    """`bash` and `jq` are what the run blocks execute (and what the ubuntu
    runner provides). Missing tools must fail, never silently skip."""
    missing = [t for t in ("bash", "jq") if shutil.which(t) is None]
    if missing:
        pytest.fail(f"the co-move guards need {missing} on PATH")


# ── 1. The dispatch exists, last, and shares the applies' job ──────────────


def test_app_flip_is_dispatched_and_is_the_last_step_of_the_deploy_job() -> None:
    """#3627's whole deliverable: the app flip must be a step of THIS workflow.

    Fails when the dispatch step is deleted (the regression this issue is), and
    when any step is appended AFTER it — a later step could run after the app
    flipped, and the co-move promise ('the last thing this run does is close the
    window') would be prose again.
    """
    names = [s.get("name") for s in _steps()]
    assert _DISPATCH_STEP in names, (
        f"{_WORKFLOW.name} no longer dispatches the app flip — the schema would "
        f"land alone and the Fly app stay stale (#3627)"
    )
    assert names[-1] == _DISPATCH_STEP, (
        f"the app-flip dispatch must be the LAST step of the `deploy` job, "
        f"found {names[-1]!r} after it"
    )


def test_app_flip_shares_the_job_with_every_apply_step() -> None:
    """Implicit `success()` is per-JOB: the dispatch must sit after the applies
    in the SAME job, or the ordering guarantee is not expressed at all.

    Fails when the dispatch is moved into its own job without `needs` (a
    separate job starts unconditionally) or ahead of an apply.
    """
    dispatch = _index(_DISPATCH_STEP)
    for name in (_APPLY_STEP, *_FUNCTION_STEPS):
        assert _index(name) < dispatch, (
            f"{name!r} runs after the app-flip dispatch — the app would flip "
            f"onto a schema that had not been applied yet (#3627)"
        )


def test_dispatch_if_relies_on_the_implicit_success_check() -> None:
    """A failed apply must SKIP the dispatch (implicit success()).

    Fails when the step's `if:` gains `always()`/`failure()`/`cancelled()`
    (which replaces the default status check) or `continue-on-error: true`
    (which would let the fail-closed `exit 1` colour nothing).
    """
    step = _step(_DISPATCH_STEP)
    condition = step.get("if", "")
    for fn in _STATUS_FUNCTIONS:
        assert fn not in condition, (
            f"the dispatch's `if:` names {fn}, which REPLACES GitHub's implicit "
            f"success() — the app could then flip with a failed apply (#3627): "
            f"{condition!r}"
        )
    assert not step.get("continue-on-error"), (
        "`continue-on-error: true` on the dispatch makes its fail-closed exit "
        "non-blocking — the window would look closed while the app stayed stale"
    )


# ── 2. Reachable only from a dispatch, under the applies' own gate ─────────


def test_dispatch_is_unreachable_from_a_push_and_uses_the_applies_gate() -> None:
    """A push must never deploy, and a no-op job must never dispatch.

    Fails when the dispatch's `if:` diverges from the applies' gate (e.g. it
    loses `env.SUPABASE_ACCESS_TOKEN != ''`, so it fires while the applies were
    SKIPPED for a missing secret) or when the `deploy` job's own gate stops
    being workflow_dispatch-only.
    """
    job = _doc()["jobs"]["deploy"]
    assert job.get("if") == "github.event_name == 'workflow_dispatch'", (
        f"the `deploy` job must stay workflow_dispatch-only (#771 flip gating): "
        f"{job.get('if')!r}"
    )
    assert _step(_DISPATCH_STEP).get("if") == _APPLY_GATE, (
        f"the dispatch must carry the applies' EXACT gate, else it can fire "
        f"when the applies were skipped: {_step(_DISPATCH_STEP).get('if')!r}"
    )
    for name in (_APPLY_STEP, *_FUNCTION_STEPS):
        assert _step(name).get("if") == _APPLY_GATE, (
            f"the gate expression moved on {name!r}: the dispatch's pin is stale"
        )


def test_trigger_set_has_no_second_dispatch_lane() -> None:
    """The trigger set is `workflow_dispatch` + the push that only records (#771).

    Fails when a `repository_dispatch`/`workflow_call`/`schedule` trigger is
    added, which would add a lane into the `deploy` job other than the operator
    dispatch the flip sequence is built on.
    """
    triggers = _doc()[True]  # YAML parses the bare `on:` key as boolean True
    assert set(triggers) == {"push", "workflow_dispatch"}, (
        f"unexpected trigger set on the schema deploy: {sorted(triggers)}"
    )


# ── 3. The credential the dispatch depends on ─────────────────────────────


def test_app_flip_dispatch_is_granted_actions_write() -> None:
    """The dispatch authenticates with the workflow token, which needs
    `actions: write` (the repo default is `read`, so the default alone 403s).

    Fails when the `permissions:` block is dropped or downgraded, when a PAT
    secret replaces `github.token`, or when `GH_TOKEN` is not bound at all.
    """
    perms = _doc().get("permissions") or {}
    assert perms.get("actions") == "write", (
        "the app-flip dispatch calls the workflow-dispatches endpoint, which "
        "requires 'Actions' write; the repo default workflow permission is "
        f"`read`, so this grant is load-bearing (#3627): {perms!r}"
    )
    assert perms.get("contents") == "read", (
        "specifying any permission sets every unspecified one to `none` — "
        f"`contents: read` must be spelled out or checkout loses its token: {perms!r}"
    )
    env = _step(_DISPATCH_STEP).get("env") or {}
    assert env.get("GH_TOKEN") == "${{ github.token }}", (
        f"the dispatch must authenticate as the workflow token, not a PAT "
        f"secret (a second long-lived credential on the flip path): {env!r}"
    )
    assert env.get("APP_REF") == "main", (
        f"the app half is dispatched at `main`, which is what makes the "
        f"main-only ref guard load-bearing: {env!r}"
    )


def test_non_main_run_is_refused_before_any_apply() -> None:
    """The schema comes from this run's ref and the app from `main`, so the
    pair matches only when this run is main.

    Fails when the guard is deleted, moved after an apply step, or stops
    testing `refs/heads/main`.
    """
    assert _steps()[0].get("name") == _REF_GUARD_STEP, (
        "the main-only refusal must be the FIRST step of the `deploy` job, so a "
        f"non-main dispatch writes nothing: first step is {_steps()[0].get('name')!r}"
    )
    assert "refs/heads/main" in _step(_REF_GUARD_STEP)["run"], (
        "the ref guard no longer tests for refs/heads/main"
    )
    # The guard's INPUT, not just its logic: an unbound RUN_REF expands to the
    # empty string, which the test above reads as "not main" — so a dropped
    # binding reds every dispatch rather than silently allowing a branch run.
    assert (_step(_REF_GUARD_STEP).get("env") or {}).get("RUN_REF") == "${{ github.ref }}", (
        "the ref guard must read the run's own ref from RUN_REF: "
        f"{_step(_REF_GUARD_STEP).get('env')!r}"
    )
    # The refusal's `if:` — pinned as an EXPRESSION, not merely a polarity. The
    # assertions above run the step's `run:` body directly, so a step that never
    # EXECUTES is invisible to them. Measured (#11104 review P2): inverting
    # either operand (`event_name == 'push'`, or `ACCESS_TOKEN == ''`) left the
    # whole battery green while the refusal was skipped on every real dispatch —
    # a branch dispatch would then apply that branch's migrations to the linked
    # PRODUCTION project and flip main's app, the mismatched pair #3627 exists to
    # prevent. Same gate as the applies, for the same reason as the dispatch.
    assert _step(_REF_GUARD_STEP).get("if") == _APPLY_GATE, (
        "the main-only refusal must carry the applies' EXACT gate, else it can be "
        f"skipped on a real dispatch: {_step(_REF_GUARD_STEP).get('if')!r}"
    )


# ── 3b. Behaviour: the dispatch fails closed, and the guard refuses ────────


def test_dispatch_fails_closed_when_the_api_refuses(tmp_path: Path) -> None:
    """State that fails it: `gh` exits non-zero (what an `actions: read` token
    produces — 403). Reachable: the stub's exit status IS that state."""
    proc = _run_step(_DISPATCH_STEP, tmp_path, gh_rc=1)
    assert proc.returncode != 0, (
        "a refused dispatch exited 0 — the run would report a closed window "
        f"while the app stayed stale (#3627)\n{proc.stdout}"
    )
    assert "has NOT flipped" in proc.stdout, (
        f"the failure must name the open window: {proc.stdout!r}"
    )


def test_an_unobserved_run_is_refused_even_when_the_post_was_accepted(
    tmp_path: Path,
) -> None:
    """State that fails it: `gh` exits 0 with an EMPTY body.

    With `return_run_details=true` requested, an empty body means the API
    accepted the dispatch and did NOT name the run — so the flip cannot be
    observed. Accepting it (the PREVIOUS contract, which this test used to
    assert) is exactly the #3627 P0: the co-move reported a closed window on a
    POST alone, while the dispatched run may have been cancelled by a
    concurrent push to main and the app never flipped.
    """
    proc = _run_step(_DISPATCH_STEP, tmp_path, gh_stdout="", gh_rc=0)
    assert proc.returncode != 0, (
        "an accepted dispatch with no run id exited 0 — the window is reported "
        f"closed while the flip is unobserved (#3627)\n{proc.stdout}"
    )
    assert "UNOBSERVED" in proc.stdout, proc.stdout


def test_dispatch_fails_closed_on_a_body_without_a_run_id(tmp_path: Path) -> None:
    """State that fails it: a 2xx whose non-empty body carries no digits-only
    run id — a payload this step cannot read. (`0` is accepted: the acceptance
    set is a non-empty all-digit string, matching the workflow's own "digits-only"
    wording, and a live run id is never 0.)

    Reachable whenever the response shape drifts, and distinguishable from the
    204 case above precisely by the body being non-empty: a body means the API
    chose to answer with detail, and a body we cannot parse is not a success.
    """
    for body in ('{"message": "Accepted"}', "{}", '{"workflow_run_id": null}',
                 '{"workflow_run_id": "nope"}', "not-json-at-all"):
        proc = _run_step(_DISPATCH_STEP, tmp_path, gh_stdout=body, gh_rc=0)
        assert proc.returncode != 0, (
            f"a dispatch whose response body carried no run id exited 0 for "
            f"{body!r} — that is the 'looks closed, is not' failure (#3627)\n{proc.stdout}"
        )
        # `not-json-at-all` is the unreadable sub-case: jq fails, so the step
        # must translate that into its own operator-facing error, not jq's.
        assert "UNOBSERVED" in proc.stdout or "UNCONFIRMED" in proc.stdout, proc.stdout


def test_a_dispatch_whose_flip_fails_is_refused(tmp_path: Path) -> None:
    """The #3627 P0, in the direction the old contract could not see.

    State that fails it: the POST is ACCEPTED (`gh` exits 0 with a run id in the
    body) but the dispatched run does not reach success. That is reachable, not
    hypothetical — `deploy-hosted.yml` triggers on `push: branches: [main]` for
    `tortoise/**` and serialises EVERY run in one constant `concurrency` group,
    so a merge landing while the co-move flip is still PENDING supersedes it (a
    shared group holds one pending run; `cancel-in-progress` is `false` there
    now, which stops a RUNNING deploy being cancelled but cannot save a pending
    one). Without the watch the step reported a closed window on an accepted
    POST, leaving the schema applied and the app stale.
    """
    proc = _run_step(
        _DISPATCH_STEP, tmp_path,
        gh_stdout='{"workflow_run_id": 4242}', gh_rc=0, watch_rc=1,
        # A REAL failure: the run reached a terminal state and did not succeed.
        # The step reads this before claiming anything, because the same non-zero
        # exit also covers a failed poll (see the two tests below).
        api_stdout="completed\tfailure",
    )
    assert proc.returncode != 0, (
        "a dispatch whose run never succeeded exited 0 — the schema is applied "
        f"and the app is stale while the window reads closed (#3627)\n{proc.stdout}"
    )
    assert "did NOT flip" in proc.stdout, proc.stdout


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
def test_dispatch_waits_through_missing_run_and_mid_deploy_error(
    tmp_path: Path, conclusion: str
) -> None:
    polls = ("HTTP 404", "queued\t-", "HTTP 503", "in_progress\t-", f"completed\t{conclusion}")
    proc = _run_step(
        _DISPATCH_STEP,
        tmp_path,
        gh_stdout='{"workflow_run_id": 4242}',
        watch_rc=1,
        polls=polls,
    )
    argv = _argv(tmp_path)
    assert argv.count("/dispatches") == 1
    assert argv.count("/actions/runs/4242") == len(polls)
    assert proc.returncode == (0 if conclusion == "success" else 1)
    assert (
        "app flip completed" if conclusion == "success" else f"conclusion={conclusion}"
    ) in proc.stdout


def test_dispatch_bounds_persistent_404(tmp_path: Path) -> None:
    proc = _run_step(
        _DISPATCH_STEP,
        tmp_path,
        gh_stdout='{"workflow_run_id": 4242}',
        watch_rc=1,
        polls=("HTTP 404",) * 20,
    )
    assert proc.returncode == 1
    assert "UNKNOWN" in proc.stdout and "Do NOT re-dispatch" in proc.stdout
    assert "HTTP 404" in proc.stderr
    assert _argv(tmp_path).count("/dispatches") == 1
    assert _argv(tmp_path).count("/actions/runs/4242") == 6
    assert (tmp_path / "sleeps").read_text().splitlines() == ["2", "4", "8", "16", "32"]


def test_a_watch_that_exhausts_its_bound_reports_unknown(tmp_path: Path) -> None:
    """Exhausting the wait is NOT evidence the flip failed (#10155).

    The wait is runner-QUEUE-dominated and queue latency is not ours to bound —
    measured on a SUCCESSFUL deploy-hosted run (40458809781): 167.3 min wall
    clock against 16.8 min of job execution. So the step has TWO non-zero arms,
    and only one of them may claim a failure:

      * `timeout` expired (124) → the run may still be queued or mid-deploy.
        Saying "did NOT flip" here is a false claim, and its remediation
        (re-dispatch / flip by hand) is now actively wrong: both queue behind
        the run being given up on and supersede its pending slot.
      * any other non-zero → a terminal run that did not succeed.

    This test exists because deleting the 124 arm — the whole distinction — kept
    every other test green: the sibling above asserts only a non-zero exit. So
    the assertions below pin the arm's OWN text and, just as importantly, assert
    the FALL-THROUGH message is absent: without that, deleting the arm would
    stay green, because the non-terminal arm of the `-ne 0` branch also exits
    non-zero, also says UNKNOWN, also says "Do NOT re-dispatch", and also omits
    "did not reach success". The two messages are told apart by their own
    sentences, and they must not be confused: the fall-through blames "the watch
    most likely lost the API on one of its polls", which would send an operator
    whose 330-minute window expired hunting a network error instead of learning
    that the bound expired.
    """
    proc = _run_step(
        _DISPATCH_STEP, tmp_path,
        gh_stdout='{"workflow_run_id": 4242}', gh_rc=0, watch_rc=124,
    )
    assert proc.returncode != 0, (
        "an exhausted watch exited 0 — that claims a closed window the RUN has "
        f"not closed (#3627)\n{proc.stdout}"
    )
    assert "UNKNOWN" in proc.stdout, (
        "an exhausted wait did not say the outcome is UNKNOWN — the operator is "
        f"left to infer a failure that was never observed\n{proc.stdout}"
    )
    assert "did not reach success" not in proc.stdout, (
        "an exhausted wait claimed the run 'did not reach success' — it never "
        f"reached a terminal state, so nothing about the flip is known\n{proc.stdout}"
    )
    assert "Do NOT re-dispatch" in proc.stdout, (
        "the exhaustion message must forbid the remediations that are wrong for "
        f"a merely-queued run\n{proc.stdout}"
    )
    # The arm's own text — the whole point of the arm, and nothing else produces
    # it. Deleting the `watch_rc -eq 124` branch previously left this test GREEN
    # because every assertion above is also satisfied by the non-terminal arm of
    # the `-ne 0` branch; these two are what tell the exhaustion verdict apart
    # from a suspected poll error (verified by mutation: delete the arm and this
    # test reds).
    assert "did not FINISH within the 330-minute wait" in proc.stdout, (
        "an exhausted wait must say the WAIT BOUND expired — the message an "
        "operator reads to know the run may still be queued, not broken\n"
        f"{proc.stdout}"
    )
    assert "lost the API" not in proc.stdout, (
        "an exhausted wait was reported as a suspected poll/API error — with the "
        "124 arm deleted a 124 falls through to the non-terminal arm, so this "
        "assertion is what makes its removal fail instead of pass\n"
        f"{proc.stdout}"
    )


def test_a_failed_poll_is_not_reported_as_a_failed_flip(tmp_path: Path) -> None:
    """A non-zero `gh run watch` is not evidence the flip failed (#10155 review).

    The CLI returns the same non-zero exit in two unrelated cases: the run
    reached a non-success CONCLUSION, or ANY poll failed — it calls `GetRun`
    every 3 s and returns `failed to get run: %w` on a transport/5xx/auth error.
    Over a 330-minute window that is ~6,600 polls, so a transient error is a
    realistic event, and before this fix the step asserted a definite product
    conclusion on it ("the app did NOT flip") plus the two remediations the 124
    arm exists to forbid (re-dispatch / flip by hand), both of which queue behind
    the run and supersede its pending slot.

    State that fails it: the step claims a failure without reading the run's own
    `status`/`conclusion`. This test models the poll-failure shape — the watch
    exits non-zero while the API says the run is still running.
    """
    proc = _run_step(
        _DISPATCH_STEP, tmp_path,
        gh_stdout='{"workflow_run_id": 4242}', gh_rc=0, watch_rc=1,
        api_stdout="in_progress\t-",
        env_extra={"SLEEP_RC": "124"},  # Simulate deadline expiry during recovery.
    )
    assert proc.returncode != 0, (
        "a non-terminal run exited 0 — an unobserved flip must fail closed\n"
        f"{proc.stdout}"
    )
    assert "did NOT flip" not in proc.stdout, (
        "the step claimed the app did NOT flip while the run was still running — "
        f"the exit code it read was a poll error, not a conclusion\n{proc.stdout}"
    )
    assert "UNKNOWN" in proc.stdout, (
        f"the non-terminal case must name the outcome as UNKNOWN\n{proc.stdout}"
    )
    assert "Do NOT re-dispatch" in proc.stdout, (
        "the non-terminal case must forbid the remediations that are wrong while "
        f"the run may still be live\n{proc.stdout}"
    )


def test_an_unreadable_run_state_is_not_reported_as_a_failed_flip(
    tmp_path: Path,
) -> None:
    """The API read itself can fail — that is `I do not know`, never `it failed`.

    A 5xx/rate-limit/auth error on the state read leaves nothing observed. The
    step must fail closed with the UNKNOWN arm rather than falling through to
    "the app did NOT flip", which is a conclusion it has no evidence for.
    """
    proc = _run_step(
        _DISPATCH_STEP, tmp_path,
        gh_stdout='{"workflow_run_id": 4242}', gh_rc=0, watch_rc=1,
        api_stdout="", api_rc=1,
    )
    assert proc.returncode != 0, proc.stdout
    assert "did NOT flip" not in proc.stdout, (
        "an unreadable run state was reported as a failed flip — that is a "
        f"conclusion the step never observed\n{proc.stdout}"
    )
    assert "UNKNOWN" in proc.stdout, proc.stdout


def test_a_transient_watch_error_on_a_successful_run_is_not_a_failure(
    tmp_path: Path,
) -> None:
    """A poll error AFTER the run succeeded must not send an operator to re-deploy.

    The run's own conclusion is what `--exit-status` reads, so it is the stronger
    signal: `completed` + `success` with a non-zero watch exit is a watch that
    lost the API, not a failed flip. Reporting failure here would queue (or
    hand-flip) a deploy that already landed.
    """
    proc = _run_step(
        _DISPATCH_STEP, tmp_path,
        gh_stdout='{"workflow_run_id": 4242}', gh_rc=0, watch_rc=1,
        api_stdout="completed\tsuccess",
    )
    assert proc.returncode == 0, (
        "a run the API reports as completed/success was failed on a watch poll "
        f"error — the flip DID complete\n{proc.stdout}"
    )
    assert "did NOT flip" not in proc.stdout, proc.stdout
    assert "app flip completed" in proc.stdout, proc.stdout


def test_the_flip_is_awaited_and_the_request_asks_for_the_run_id(
    tmp_path: Path,
) -> None:
    """Asserted on the argv the step ACTUALLY ran, not on its comments.

    State that fails it: the POST omits `return_run_details=true` (so the run id
    can never be learned, and the response is always the empty 204) or the run
    is never watched (so an accepted POST is again the whole acceptance signal).
    """
    _run_step(_DISPATCH_STEP, tmp_path, gh_stdout='{"workflow_run_id": 7}', gh_rc=0)
    argv = _argv(tmp_path)
    assert "return_run_details=true" in argv, argv
    assert "watch" in argv, argv
    assert "7" in argv, argv
    assert "--exit-status" in argv, argv


def test_the_run_id_request_uses_a_typed_flag_not_a_string_flag(tmp_path: Path) -> None:
    """The flag that ASKS for the run id must be `-F`, not `-f` (#7907).

    Asserted on the argv the step ACTUALLY ran. This is the property the sibling
    argv test above could not see: that one asserts the request NAMES
    `return_run_details=true`, which a string-typed `-f` also does — the request
    was well-formed and the ANSWER was a 422, so "asks for the run id" held
    while the step was dead. `gh api -f` always sends a string; the field is a
    boolean, so only `-F` (which coerces a bare `true`) is accepted.

    State that fails it: the flag reverts to `-f`, or loses its coercion — the
    endpoint then rejects the body with HTTP 422 before any dispatch exists.
    """
    _run_step(_DISPATCH_STEP, tmp_path, gh_stdout='{"workflow_run_id": 7}', gh_rc=0)
    args = [a for a in _argv(tmp_path).split("\n") if a != ""]
    assert "return_run_details=true" in args, args
    i = args.index("return_run_details=true")
    assert args[i - 1] == "-F", (
        "the typed `return_run_details` field must be sent with `-F`, which "
        "coerces a bare `true` to a JSON boolean; `-f` sends the STRING \"true\" "
        f"and the dispatches endpoint answers HTTP 422 before dispatching (#7907): {args}"
    )


def test_no_string_flag_carries_a_typed_literal_in_the_workflow() -> None:
    """The CLASS guard for #7907 — not only the one line that was wrong.

    Scans every `run:` block for `gh api -f <name>=<bare true|false|integer>`
    and fails on any: `-f` sends the value as a STRING, so the request posts
    `"true"` where the schema wants a boolean and the API rejects it with a
    422. The defect was invisible to the whole check-run surface for eight days
    because the step is `workflow_dispatch`-only — nothing executes it on a PR,
    so nothing could notice. This guard needs no dispatch; it reads the file.

    Scoped to THIS workflow (the file these co-move guards own) rather than the
    repo: a repo-wide scan would have to tell a typed field from a string field
    whose value merely LOOKS numeric (`-f title=2024`), which needs the
    endpoint's schema, not a regex. Within this file the scan is workflow-WIDE —
    every job's `run:` block, not only the `deploy` job.
    """
    flags = _string_flags()
    # Non-vacuity: the scan must actually reach the dispatch's `gh api` call.
    # `ref` is a genuine string field and correctly stays `-f` — its presence
    # proves the pattern is looking at the call and not at nothing.
    assert any(name == "ref" for _, name, _ in flags), (
        "the scan found no `-f ref=` flag, so it is not reaching the dispatch's "
        f"`gh api` call and is asserting nothing: {flags}"
    )
    offenders = [
        (step, name, value)
        for step, name, value in flags
        if _TYPED_LITERAL.match(value)
    ]
    assert not offenders, (
        "`gh api -f` sends its value as a STRING unconditionally; a typed field "
        "(boolean/integer) needs `-F`, which coerces it. These flags would post "
        f"a string and get HTTP 422 (#7907): {offenders}"
    )


def test_the_class_guard_reads_both_string_flag_spellings() -> None:
    """`-f` has a documented long form, `--raw-field` — both are the STRING flag.

    Fails when the matcher is narrowed back to `-f` alone: `gh api` accepts
    either spelling, so a call site switched to the long form would carry a
    typed literal straight past a guard whose whole job is to catch that class
    (#7907).
    """
    for spelling in ('-f "x=true"', '--raw-field "x=true"', "--raw-field=x=true"):
        match = _STRING_FLAG.search(spelling)
        assert match, spelling
        name = next(
            g for g in (match.group("qname"), match.group("sname"), match.group("name"))
            if g is not None
        )
        value = next(
            (g for g in (match.group("qval"), match.group("sval"), match.group("val"))
             if g is not None),
            "",
        )
        assert (name, value) == ("x", "true"), (spelling, name, value)


def test_the_class_guard_scans_every_job_not_only_deploy(monkeypatch) -> None:
    """The guard claims workflow-wide coverage; `_steps()` is deploy-only.

    Pins the SCAN PATH, not just the helper: the class guard calls
    `_string_flags()`, so a test that asserted only on `_run_blocks()` would
    stay green while `_string_flags()` was narrowed back to `_steps()` — and a
    typed `gh api -f` literal in the `check-drift` job (which owns a `run:`
    block) would then slip past a guard that says it reads the whole file.
    """
    run_jobs = {job for job, _name, _run in _run_blocks()}
    assert "deploy" in run_jobs
    assert "check-drift" in run_jobs, (
        "the check-drift job has no scanned run block — the assertion below "
        f"would be vacuous: {sorted(run_jobs)}"
    )

    # Drive the REAL scan path with a synthetic non-deploy block carrying a
    # typed literal. A `_string_flags()` narrowed to `jobs.deploy.steps` never
    # consults `_run_blocks()` and so would not see it.
    monkeypatch.setattr(
        f"{__name__}._run_blocks",
        lambda: [("some-other-job", "synthetic", '-f "x=true"\n')],
    )
    assert ("synthetic", "x", "true") in _string_flags(), (
        "`_string_flags()` no longer consumes `_run_blocks()` — the class "
        "guard has been narrowed off the workflow-wide scan it advertises"
    )


def test_dispatch_succeeds_and_names_the_created_run(tmp_path: Path) -> None:
    """State that fails it: a 200 whose body DOES name the run. Reachable — the
    same stub — and load-bearing: without it the fail-closed tests above would
    pass for the trivial reason that the block always fails."""
    proc = _run_step(
        _DISPATCH_STEP, tmp_path, gh_stdout='{"workflow_run_id": 4242}', gh_rc=0
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    assert "4242" in proc.stdout, proc.stdout


def test_dispatch_targets_the_deploy_hosted_workflow_at_main(tmp_path: Path) -> None:
    """Asserted on the argv the step ACTUALLY ran, not on its comments.

    State that fails it: the request is not a POST to deploy-hosted's
    dispatches endpoint with `ref=main` — e.g. the `-f ref=` field is dropped
    (the dispatch then defaults to the default branch, which is not the ref the
    schema in this run came from) or the workflow id is misspelled (404 → red).
    """
    _run_step(_DISPATCH_STEP, tmp_path, gh_stdout='{"workflow_run_id": 7}')
    argv = _argv(tmp_path)
    assert "POST" in argv, argv
    assert "repos/daniel-ospina/tortoise/actions/workflows/deploy-hosted.yml/dispatches" in argv, argv
    assert "ref=main" in argv, argv


def test_ref_guard_refuses_a_non_main_run_and_allows_main(tmp_path: Path) -> None:
    """Both states of the guard. A branch dispatch is reachable (an operator
    can pass --ref), and it is refused BEFORE any write; main is allowed."""
    branch = _run_step(_REF_GUARD_STEP, tmp_path, env_extra={"RUN_REF": "refs/heads/fix/x"})
    assert branch.returncode != 0, (
        f"a branch dispatch was allowed — it would apply branch migrations to "
        f"production and flip main's app (#3627)\n{branch.stdout}"
    )
    assert "Nothing was applied" in branch.stdout, branch.stdout

    main = _run_step(_REF_GUARD_STEP, tmp_path, env_extra={"RUN_REF": "refs/heads/main"})
    assert main.returncode == 0, f"{main.stdout}\n{main.stderr}"


# ── 4. The header comment describes the file that exists ──────────────────


def test_header_step_three_names_the_step_that_implements_it() -> None:
    """The divergence #3627 was filed about: the header asserted a step
    (`3. DISPATCH deploy-hosted …`) the workflow did not implement.

    Fails when step 3 stops naming the real step (e.g. reverts to describing an
    operator action), which is how the gap stopped being visible.
    """
    text = _WORKFLOW.read_text(encoding="utf-8")
    header = text.split("\nname:", 1)[0]
    lines = header.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("#   3.")), None)
    assert start is not None, "the flip sequence no longer has a step 3"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("#   4.")), len(lines))
    step_three = "\n".join(lines[start:end])
    assert _DISPATCH_STEP in step_three, (
        "header step 3 must name the step that actually performs it "
        f"({_DISPATCH_STEP!r}), else the header claims a guarantee the file does "
        f"not provide:\n{step_three}"
    )
    # …and the named step must EXIST: naming a step is the header's half of
    # the contract, and this raises AssertionError if the step was deleted.
    _step(_DISPATCH_STEP)
    assert re.search(r"DISPATCHED BY THIS\s*\n?#\s*RUN", step_three), (
        "header step 3 must say the dispatch happens IN THIS RUN (not as a "
        f"second operator action):\n{step_three}"
    )
