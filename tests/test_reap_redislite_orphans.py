"""#3653: the CI redislite cleanup must never reap a live peer's server.

The defect these pin: `python-ci.yml` reclaimed stale embedded-redis litter by
running a host-global, unconditional ``pkill -f "redis-server unixsocket"`` in
the setup of every embedded leg. `pkill -f` matches *every* process on the box,
and this repo's own orphan gate measured ten other live pytest suites on the
same host (`other_suites=10`), so a leg that started later killed a concurrent
leg's live instance. redislite unlinks its socket on that SIGTERM, so the
victim's next connect raised ``Error 2 connecting to <socket>. No such file or
directory`` — ENOENT, not ECONNREFUSED — and the victim leg reddened with
assertions that had nothing to do with its diff.

Two things are pinned here:

* the DECISION TABLE of the replacement (``.github/scripts/reap-redislite-orphans.py``):
  a server is reaped only on a proof that no running leg can own it, and every
  unmeasurable case keeps it;
* the WORKFLOW SHAPE — no leg may reap by process name again. That half fails
  on the pre-fix tree, which is what makes the guard non-vacuous rather than a
  restatement of the fix.
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "reap-redislite-orphans.py"
PYTHON_CI = REPO_ROOT / ".github" / "workflows" / "python-ci.yml"

# The legs that install the package and then clean up before their suite — the
# four that carried the blind `pkill`.
EMBEDDED_LEGS = ("test", "test-slow", "test-concurrency-falkor", "test-carve-out")


def _load_module():
    spec = importlib.util.spec_from_file_location("reap_redislite_orphans", SCRIPT)
    assert spec is not None and spec.loader is not None, SCRIPT
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def reaper():
    return _load_module()


def _age_bound_s(reaper) -> float:
    """The SHIPPED age bound in seconds — never a second literal for it.

    Round 15 of the PR review: every boundary test used to pass `45 * 60` by hand,
    so the suite stayed green while the shipped default disagreed with the repo's
    own watchdog policy. The bound is read from the module under test here, and
    its two SOURCES are pinned by `test_the_age_arm_clears_every_embedded_lane_job_outer_timeout`
    and `test_the_age_arm_clears_the_widest_permitted_leg_watchdog` below — the
    tests that actually fail when the constant drifts out of safety.
    """
    return reaper.DEFAULT_MAX_AGE_MINUTES * 60.0


def _view_evidence(
    reaper,
    socket_path,
    *,
    kind="socket",
    dir_state="exists",
    final_state=None,
    pid_self=(1, 1),
    pid_peer=None,
    mnt_self=(2, 2),
    mnt_peer=None,
    root_self=(100, 200, 7),
    root_peer=None,
    walk=None,
):
    """Explicit matching local evidence for a unit-level decision/action row."""
    if final_state is None:
        final_state = "present" if dir_state == "exists" else "not_checked"
    if walk is None:
        walk = ("dir:/:1:2",) if dir_state == "exists" else ("missing:0:gone",)
    return reaper.ViewEvidence(
        pid_self,
        pid_self if pid_peer is None else pid_peer,
        mnt_self,
        mnt_self if mnt_peer is None else mnt_peer,
        root_self,
        root_self if root_peer is None else root_peer,
        str(socket_path),
        kind,
        dir_state,
        final_state,
        tuple(walk),
    )


def _row_for(
    reaper,
    pid,
    path,
    age_seconds,
    *,
    kind="socket",
    dir_state="exists",
    final_state=None,
    evidence=None,
    socket_dir=None,
    argv=None,
    start_ticks=12345,
    identified_by="comm",
    evidence_error="",
    socket_path_error=None,
):
    path = str(path)
    return {
        "pid": pid,
        "argv": argv if argv is not None else ["redis-server", f"unixsocket:{path}"],
        "socket_dir": socket_dir if socket_dir is not None else os.path.dirname(path),
        "age_seconds": age_seconds,
        "identified_by": identified_by,
        "socket_path": path,
        "socket_path_kind": kind,
        "socket_path_error": socket_path_error,
        "start_ticks": start_ticks,
        "evidence": evidence
        if evidence is not None
        else _view_evidence(
            reaper, path, kind=kind, dir_state=dir_state, final_state=final_state
        ),
        "evidence_error": evidence_error,
    }


def _snapshot_for_row(reaper, row, **overrides):
    values = dict(
        start_ticks=row["start_ticks"],
        argv=tuple(row["argv"]),
        identity_source=row["identified_by"],
        socket_path=row["socket_path"],
        socket_path_kind=row["socket_path_kind"],
        evidence=row["evidence"],
        age_seconds=row["age_seconds"],
        evidence_error="",
    )
    values = {**values, **overrides}
    return reaper.CurrentProcessSnapshot(**values)


# ── the decision table ────────────────────────────────────────────────────


def test_a_live_peers_young_server_is_kept(reaper, tmp_path):
    """THE #3653 REGRESSION: a young server with a live socket dir is a peer's."""
    row = _row_for(reaper, 1, tmp_path / "redis.socket", 90)
    reap, reason = reaper.classify(row, max_age_s=_age_bound_s(reaper))
    assert reap is False, reason
    assert "concurrent leg" in reason


def test_an_aged_server_is_reaped(reaper, tmp_path):
    """Past the widest OUTER cancel bound nothing running can own it."""
    bound = _age_bound_s(reaper)
    row = _row_for(reaper, 1, tmp_path / "redis.socket", bound + 60)
    reap, reason = reaper.classify(row, max_age_s=bound)
    assert reap is True, reason
    assert "no running leg can own it" in reason


def test_a_server_whose_socket_dir_is_gone_is_reaped(reaper, tmp_path):
    """The #1005 residue: the dir is gone, so the instance can serve nothing."""
    gone = tmp_path / "vanished"
    row = _row_for(reaper, 1, gone / "redis.socket", 1, dir_state="missing")
    reap, reason = reaper.classify(row, max_age_s=_age_bound_s(reaper))
    assert reap is True, reason
    assert "is gone" in reason


def test_an_unmeasurable_age_on_a_live_dir_is_kept(reaper, tmp_path):
    """Fail CLOSED: no age is not evidence of abandonment."""
    row = _row_for(reaper, 1, tmp_path / "redis.socket", None)
    reap, reason = reaper.classify(row, max_age_s=_age_bound_s(reaper))
    assert reap is False, reason
    assert "fail closed" in reason


def test_undeterminable_ownership_is_kept(reaper):
    """An argv this code cannot read must never authorise a kill."""
    row = {"pid": 1, "socket_dir": None, "age_seconds": 10 * 60 * 60}
    reap, reason = reaper.classify(row, max_age_s=_age_bound_s(reaper))
    assert reap is False, reason
    assert "undeterminable" in reason


# ── the age arm's two SOURCES, pinned ────────────────────────────────────────
#
# The age arm's whole claim is a safety proof: "older than this, no live leg can
# own it". Round 15 of the PR review found the shipped 45-minute default did not
# clear the repo's own numbers — the docstring measured a 27-minute widest
# watchdog while `tools/ci_selection.py::WATCHDOG_CEILING_MIN` permits 55, and
# the widest JOB cap among the legs that run this step is 90. Nothing failed when
# the numbers moved, because every boundary test passed `45 * 60` in by hand.
# These two pins bind the constant to its sources, so drift REDS instead of
# silently restoring the live-peer kill (#3653).
#
# ROUND 2 (#10327 review, ISSUE 1): the first population was "jobs that invoke
# the reaper", but the proof quantifies over "jobs that can OWN a redislite
# server" — the tool reads the HOST's process table, and ownership is argv +
# age, never which workflow started the server. `ci.yml::flip-gate` sits in the
# gap: it runs `verify-cutover`, which runs ten pytest files on FalkorDBLite
# from inside a shell script, on a host that `python-ci.yml`'s legs also use —
# and it had NO job-level cap, i.e. GitHub's 360-minute default, so no age arm
# could cover it. Both assertions below stayed green while the proof was false
# for that job. The population is now the embedded lanes (see
# `_embedded_lane_job_outer_timeouts`), and `flip-gate` is capped at 30 in the
# workflow and named in `expected` so it cannot lose that cap silently.

# Jobs that set the embedded opt-in for a suite that owns NO server. Both run
# `tests/e2e/…` request-only suites (no redislite import anywhere under
# `tests/e2e/` outside `tests/e2e/hosted`, which runs in its own 15-minute job)
# and say so in the workflow (`deploy-pages.yml`: "this suite is requests-only
# (no embedded DB server)"). Exempted BY NAME, not by a pattern: the exemption
# is a CLAIM, so it is written where a reviewer can check it, and a job that
# later grows an embedded server has to be taken off this list by hand.
_NO_EMBEDDED_SERVER_JOBS = frozenset(
    {
        "deploy-pages.yml:verify-legal",
        "deploy-pages.yml:verify-blog",
    }
)

# `tests/_embedded.py::_carve_out_opted_in` accepts these spellings (the #4097
# contract); a workflow that opts in with any of them runs URI-less embedded.
# Read from the YAML, not an indent scan: workflows set it at STEP level
# (`ci.yml::flip-gate`) AND at WORKFLOW level (`perf-lane.yml:68`,
# `evals-on-demand.yml:110`), where every job inherits it. An indent scan sees
# neither the inheritance nor the jobs underneath it — it reads the workflow
# `env:` block and the `on:` triggers as if they were JOBS.
_CARVE_OUT = "TORTOISE_TEST_CARVE_OUT"


def _truthy(value: object) -> bool:
    """The `is_truthy` spellings `tests/_embedded.py` accepts (#4097).

    Kept local rather than imported from `tests._embedded`: that module starts
    the redislite hygiene machinery on import, and this pin must stay a pure
    text/reasoning test.
    """
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _opts_in(value: object) -> bool:
    """Whether a `TORTOISE_TEST_CARVE_OUT` value says "URI-less embedded".

    TWO spellings count, because both are in the tree:

    * a literal truthy spelling — `_truthy` above, which is how `ci.yml`,
      `deploy-pages.yml`, `evals-on-demand.yml` and `perf-lane.yml` set it;
    * a non-empty EXPRESSION — `TORTOISE_TEST_CARVE_OUT: ${{ env.CARVE_OUT }}`,
      which is how `python-ci.yml`'s two matrix legs set it at step scope
      (`:1789` in `test`, `:2730` in `test-slow`): the variable is exported at
      step scope and is EMPTY on the docker lane, so the expression is all a text
      scan ever sees. (The JOIN-WIDEST embedded jobs are `test` and
      `evals-on-demand.yml::evals`, and `evals` opts in with a literal — so this
      is the form used by the python-ci matrix, not the form the widest uses.)

    An expression is admitted DELIBERATELY, and the direction is fail-closed: a
    job that sets one MAY run URI-less, so it joins the population whose cap
    must clear the age arm. Admission can only ADD jobs to the `uncapped` and
    `widest` assertions — never excuse one from them — so "maybe opted in" is
    strictly safer here than "no". (Review @ `1e9b96be5`, ISSUE 2: with
    `_truthy` alone those two jobs were admitted only through the
    reaper-invocation half, and a future expression-only job would have been
    admitted by nothing — invisible to `uncapped == []`, which is the direction
    that lets the proof go false silently.)
    """
    text = str(value).strip()
    return True if "${{" in text else _truthy(text)


def _workflow_files(workflows_dir: Path | None = None) -> list[Path]:
    """Every workflow file — BOTH `.yml` and `.yaml`.

    GitHub accepts either extension (workflow syntax: "Workflow files use YAML
    syntax, and must have either a `.yml` or `.yaml` file extension"), so a
    `.yml`-only glob makes every "EVERY workflow" claim in this file quietly
    false for the other half. This repo has no `.yaml` workflow today, which is
    exactly why the `.yaml` half needs its own test — the same trap, and the
    same remedy, as `tests/test_ci_selection.py::_workflow_files`. Handing every
    scan below through this one function is what makes dropping an extension
    visible instead of silent. `workflows_dir` is injectable so the extension
    pin can point it at a fixture without touching the real workflows.
    """
    wf_dir = workflows_dir if workflows_dir is not None else REPO_ROOT / ".github" / "workflows"
    return sorted({*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")})


def _job_strings(node: object) -> list[str]:
    """Every scalar under a job, so `run:` bodies are searched too."""
    if isinstance(node, dict):
        return [s for k, v in node.items() for s in (str(k), *_job_strings(v))]
    if isinstance(node, list):
        return [s for item in node for s in _job_strings(item)]
    return [] if node is None else [str(node)]


def _embedded_lane_job_outer_timeouts(
    workflows_dir: Path | None = None,
) -> dict[str, int | None]:
    """Job-level `timeout-minutes` for every job that can OWN a redislite server.

    Keyed `<workflow>:<job>`. GitHub cancels a job at its OWN `timeout-minutes`
    (workflow syntax: "the maximum number of minutes to let a job run before
    GitHub automatically cancels it", default 360), so that cap — not any inner
    pytest watchdog — bounds how long a live leg's redislite server can possibly
    exist.

    A job is admitted on either of the two signals this repo's CI uses to own
    one: it invokes this reaper, or it opts into the URI-less embedded lane — at
    workflow `env:` level (inherited by every job), at job level, or at step
    level, and in either spelling `_opts_in` accepts (a truthy literal, or a
    non-empty `${{ … }}` expression). The marker is the
    carve-out env var rather than the string "pytest" deliberately —
    `ci.yml::flip-gate` runs pytest from inside `verify-cutover`, so a `pytest`
    scan cannot see the exact job this population was widened for. The residual
    (a URI-set job whose suite constructs embedded anyway, through the
    `tests/_embedded.py` `TEST_NO_REDIRECT_STEMS` registry) is recorded in the
    module's derivation block, not silently absorbed: the reaper-invoking half
    covers today's such jobs, and every one of them is capped below the arm.
    """
    found: dict[str, int | None] = {}
    for path in _workflow_files(workflows_dir):
        workflow = yaml.safe_load(path.read_text()) or {}
        workflow_env = workflow.get("env") or {}
        for name, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):  # e.g. `jobs: <id>:` with a null body
                continue
            key = f"{path.name}:{name}"
            if key in _NO_EMBEDDED_SERVER_JOBS:
                continue
            strings = _job_strings(job)
            invokes_reaper = any("reap-redislite-orphans.py" in s for s in strings)
            envs = [workflow_env, job.get("env")]
            envs.extend(
                step.get("env") for step in job.get("steps") or [] if isinstance(step, dict)
            )
            opted_in = any(_opts_in((env or {}).get(_CARVE_OUT)) for env in envs)
            if not (invokes_reaper or opted_in):
                continue
            cap = job.get("timeout-minutes")
            found[key] = None if cap is None else int(cap)
    return found


def test_the_age_arm_clears_every_embedded_lane_job_outer_timeout(reaper):
    """NON-VACUOUS, twice over.

    On the pre-fix arm (`DEFAULT_MAX_AGE_MINUTES = 45`) this reds: 45 clears
    neither `python-ci.yml::test`'s 90-minute outer cancel bound nor the 55-min
    watchdog ceiling the sibling pin covers.

    On the pre-fix POPULATION (`jobs that invoke the reaper` only) it also reds,
    which is the #10327 review's ISSUE 1: `ci.yml::flip-gate` carries no
    job-level `timeout-minutes`, so it inherits GitHub's 360-minute default and
    no age bound can prove ownership of a server it still owns. Widening the
    admission rule is exactly what makes that case visible instead of keeping
    both assertions green while the proof is false for that job.
    """
    caps = _embedded_lane_job_outer_timeouts()

    expected = {f"python-ci.yml:{leg}" for leg in EMBEDDED_LEGS}
    expected.add("post-merge-validation.yml:validate")
    # The carve-out half of the population: named so a job that loses its
    # discovery (a moved script, a renamed env var) reds instead of quietly
    # narrowing the proof. `flip-gate` is the one ISSUE 1 was filed for.
    expected.update(
        {
            "ci.yml:flip-gate",
            "python-ci.yml:test-carve-out",
            "python-ci.yml:test-d14-hosted-api",
            "evals-on-demand.yml:evals",
            "perf-lane.yml:perf-lane",
        }
    )
    assert expected <= set(caps), (
        "a job that can own an embedded redislite server was not discovered — this "
        f"pin would otherwise go vacuous: missing {sorted(expected - set(caps))}"
    )

    uncapped = sorted(job for job, cap in caps.items() if cap is None)
    assert uncapped == [], (
        "an embedded-lane job carries no job-level `timeout-minutes`, so it inherits "
        "GitHub's 360-minute default and no age bound can prove ownership: " + ", ".join(uncapped)
    )

    widest = max(c for c in caps.values() if c is not None)
    assert widest == reaper.WIDEST_EMBEDDED_JOB_TIMEOUT_MINUTES, (
        f"`WIDEST_EMBEDDED_JOB_TIMEOUT_MINUTES` mirrors a stale measurement: it says "
        f"{reaper.WIDEST_EMBEDDED_JOB_TIMEOUT_MINUTES} min, the workflows now cap the "
        f"widest embedded-lane job at {widest} min "
        f"({sorted(j for j, c in caps.items() if c == widest)}) — re-derive the "
        "constant and its comment instead of trusting the stored number"
    )
    assert widest < reaper.DEFAULT_MAX_AGE_MINUTES, (
        f"the age arm ({reaper.DEFAULT_MAX_AGE_MINUTES} min) does not clear the widest "
        f"job cancel bound ({widest} min): a leg can still be RUNNING with a server "
        "that old, so the SIGTERM is the #3653 live-peer kill, not a proof"
    )


def test_the_embedded_lane_scan_reads_every_workflow_extension(tmp_path):
    """NON-VACUOUS: reds if either half of the glob goes missing.

    GitHub accepts `.yml` AND `.yaml`, so the population's claim to cover EVERY
    workflow is only true while the scan keeps both. The repo has no `.yaml`
    workflow today — which is precisely why this hole is invisible in the real
    tree, and why the fixture below carries one embedded job per extension and
    points the scan at it. `yaml-leg.yaml` is deliberately UNCAPPED: that is the
    state the age arm cannot prove ownership under (GitHub's 360-minute
    default), so a scan that missed it would keep reporting `uncapped == []`
    while a real workflow sat in the gap — the drift class of #10327 review
    round 2, one file-extension wide.
    """
    (tmp_path / "yml-leg.yml").write_text(
        "jobs:\n"
        "  yml-lane:\n"
        "    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 20\n"
        "    steps:\n"
        "      - run: .github/scripts/reap-redislite-orphans.py --apply\n"
    )
    (tmp_path / "yaml-leg.yaml").write_text(
        "env:\n"
        "  TORTOISE_TEST_CARVE_OUT: '1'\n"
        "jobs:\n"
        "  yaml-lane:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: pytest -q\n"
    )

    found = _embedded_lane_job_outer_timeouts(tmp_path)
    assert found == {"yml-leg.yml:yml-lane": 20, "yaml-leg.yaml:yaml-lane": None}, (
        "the population scan did not read every workflow extension, so a `.yaml` "
        "workflow that can own an embedded redislite server is invisible to the "
        f"age-arm proof: {found}"
    )


def test_an_expression_valued_carve_out_is_admitted(tmp_path):
    """NON-VACUOUS: reds if `_opts_in` falls back to literal spellings only.

    `python-ci.yml`'s two matrix legs opt in the way a text scan cannot spell:
    `TORTOISE_TEST_CARVE_OUT: ${{ env.CARVE_OUT }}` (`python-ci.yml:1762` in
    `test`, `:2730` in `test-slow`). They are admitted today by the
    reaper-invocation half, so this hole is INVISIBLE on the real tree — which is
    exactly why it needs its own fixture: a job that sets the expression and does
    not run the reaper would otherwise be admitted by nothing (or by a
    `TEST_NO_REDIRECT_STEMS` suite, which the scan cannot see either), and if it
    were uncapped the age-arm proof would go false while `uncapped == []` kept
    reporting green (review @ `1e9b96be5`, ISSUE 2).

    The fixture job is deliberately UNCAPPED and the expected value is `None`:
    admission is what this pins, and `None` is the state the assertions above
    refuse — so reading the expression as "not opted in" drops the job instead of
    mis-reading its cap.
    """
    (tmp_path / "expr-leg.yml").write_text(
        "jobs:\n"
        "  expr-lane:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: pytest -q\n"
        "        env:\n"
        "          TORTOISE_TEST_CARVE_OUT: ${{ env.CARVE_OUT }}\n"
    )

    found = _embedded_lane_job_outer_timeouts(tmp_path)
    assert found == {"expr-leg.yml:expr-lane": None}, (
        "an expression-valued `TORTOISE_TEST_CARVE_OUT` is not admitted, so a job "
        "that opts into the URI-less embedded lane this way — the form both "
        f"widest embedded jobs use — is invisible to the age-arm proof: {found}"
    )


def test_the_age_arm_clears_the_widest_permitted_leg_watchdog(reaper):
    """NON-VACUOUS: this reds on the pre-fix arm (45 < `WATCHDOG_CEILING_MIN`=55).

    `tools/ci_selection.py` derives a `test` leg's pytest watchdog as
    `min(max(ceil(est * WATCHDOG_HEADROOM), WATCHDOG_FLOOR_MIN), WATCHDOG_CEILING_MIN)`
    and emits it per leg, so 55 is a budget the policy PERMITS a live leg to run
    with. An age arm at or below it can fire on a leg that is still inside its own
    sanctioned budget — the case that stayed green before this pin existed.
    """
    sys.path.insert(0, str(REPO_ROOT))
    from tools.ci_selection import WATCHDOG_CEILING_MIN, shard_watchdog_minutes

    assert shard_watchdog_minutes(10 * 60 * 60) == WATCHDOG_CEILING_MIN, (
        "the ceiling is no longer reachable through the producer this pin reasons "
        f"about (got {shard_watchdog_minutes(10 * 60 * 60)}, want {WATCHDOG_CEILING_MIN}); "
        "re-derive the age arm against whatever replaces `shard_watchdog_minutes`"
    )
    assert reaper.DEFAULT_MAX_AGE_MINUTES > WATCHDOG_CEILING_MIN, (
        f"the age arm ({reaper.DEFAULT_MAX_AGE_MINUTES} min) does not clear the widest "
        f"leg watchdog the policy permits ({WATCHDOG_CEILING_MIN} min) — a leg inside "
        "its sanctioned budget can own a server this old"
    )


#: What the derivation block must SAY about the sibling 30-minute dir-litter
#: `find` floor, and the sentence it must no longer say.
_DIR_FLOOR_RISK_PROSE = ("3653", "CAN unlink a running peer's socket directory")
_DIR_FLOOR_REFUTED_PROSE = "no live-process risk"


def _derivation_block() -> str:
    """The comment block that derives the age arm, as shipped in the script."""
    text = SCRIPT.read_text()
    return text[text.index("the age arm: DERIVED") : text.index("WIDEST_EMBEDDED_JOB_TIMEOUT")]


def test_the_derivation_block_names_the_dir_floor_as_open_risk():
    """NON-VACUOUS: reds on the block the pre-fix diff shipped.

    That block stated the 30-minute dir-litter floor is safe because "a directory
    carries no live-process risk, a SIGTERM to a live server does" — the one claim
    the block's OWN arithmetic two paragraphs above disproves. The sibling `find
    ... -mmin +30 -exec rm -rf` deletes by mtime alone, with no liveness check, so
    its 30 minutes sit below both the 55-minute watchdog ceiling and the
    90-minute job cap this arm is derived from, and it can unlink a running
    peer's `mkdtemp` socket directory — which is exactly arm 1's "socket dir
    gone" input, not harmless litter. It is #3653's remaining half (the issue's
    own "Candidates for the deleter" names that `find`). The block is the
    authority a maintainer recomputes the arm from, so a sentence calling that
    floor harmless can get the floor raised — or this arm lowered back toward it
    — on the strength of a claim the same block refutes (#10327 review, ISSUE 1
    at `3d0f0ce06`).
    """
    block = _derivation_block()
    assert _DIR_FLOOR_REFUTED_PROSE not in block, (
        "the derivation block calls the 30-minute dir-litter floor safe again — its "
        "own arithmetic shows that floor is BELOW both the 55-minute watchdog "
        "ceiling and the 90-minute job cap, so it can unlink a live peer's socket "
        "directory; state it as #3653's remaining half instead"
    )
    missing = [marker for marker in _DIR_FLOOR_RISK_PROSE if marker not in block]
    assert missing == [], (
        "the derivation block no longer names what the sibling `find` floor costs "
        f"(missing {missing}) — a maintainer who meets that `find` with no warning "
        "here has only the false reading this pin replaced"
    )


@pytest.mark.parametrize(
    "argv,expected",
    [
        # inline colon form (macOS / redislite config directive)
        (["redis-server", "unixsocket:/tmp/tt_ab/tmpcd/redis.socket"], "/tmp/tt_ab/tmpcd"),
        # long-form flag with the path as the next argv element
        (["redis-server", "--unixsocket", "/tmp/tt_ab/tmpcd/redis.socket"], "/tmp/tt_ab/tmpcd"),
        # space-separated directive (no dashes)
        (["redis-server", "unixsocket", "/tmp/tt_ab/tmpcd/redis.socket"], "/tmp/tt_ab/tmpcd"),
        # config-file form redislite uses on macOS
        (["redis-server", "/tmp/tt_ab/tmpcd/redis.config", "--port", "0"], "/tmp/tt_ab/tmpcd"),
        # no socket at all -> unknown, never a kill
        (["redis-server", "/etc/redis/redis.conf"], None),
        ([], None),
    ],
)
def test_socket_dir_from_argv_covers_every_emitter_shape(reaper, argv, expected):
    assert reaper.socket_dir_from_argv(argv) == expected


# ── the action: dry run signals nothing, apply signals only the reaped rows ──


def test_a_dry_run_never_signals(reaper, tmp_path, monkeypatch):
    killed: list[int] = []
    delivered: list[tuple[int, int]] = []
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(
        reaper, "_send_signal_fd", lambda fd, sig: delivered.append((fd, sig))
    )
    rows = [
        _row_for(reaper, 4242, tmp_path / "gone" / "redis.socket", 1, dir_state="missing")
    ]
    assert reaper.run(rows, max_age_s=_age_bound_s(reaper), apply=False) == 0
    assert killed == [], "a dry run must never signal"
    assert delivered == [], "a dry run must never reach the descriptor sink"


def test_apply_signals_exactly_the_reapable_rows(reaper, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(reaper, "_action_mechanism_error", lambda: None)
    bound = _age_bound_s(reaper)
    rows = [
        _row_for(reaper, 11, tmp_path / "redis.socket", 60),  # live peer
        _row_for(
            reaper, 22, tmp_path / "gone" / "redis.socket", 60, dir_state="missing"
        ),  # litter
        _row_for(reaper, 33, tmp_path / "redis.socket", bound + 60),  # aged
    ]
    snapshots = {row["pid"]: _snapshot_for_row(reaper, row) for row in rows}
    numeric: list[tuple[int, int]] = []
    signals: list[tuple[int, int]] = []
    fd_pid: dict[int, int] = {}
    fds: list[int] = []
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: numeric.append((pid, sig)))
    monkeypatch.setattr(reaper, "_probe_current_process", lambda pid: snapshots[pid])

    def _open(pid):
        fd = os.open(os.devnull, os.O_RDONLY)
        fd_pid[fd] = pid
        fds.append(fd)
        return fd

    monkeypatch.setattr(reaper, "_open_process_descriptor", _open)

    def _send(fd, sig):
        signals.append((fd_pid[fd], sig))

    monkeypatch.setattr(reaper, "_send_signal_fd", _send)
    assert reaper.run(rows, max_age_s=bound, apply=True) == 0
    assert signals == [(22, signal.SIGTERM), (33, signal.SIGTERM)], signals
    assert numeric == [], "no numeric kill fallback"
    assert "applied: 3 candidate(s), 2 reaped" in capsys.readouterr().out
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd), "the action descriptor must be closed on every path"


def test_the_cli_reads_its_inventory_from_the_proc_json_seam(tmp_path):
    """End-to-end through `main()`: the seam is what CI-side tests can drive."""
    gone = tmp_path / "gone"
    inventory = tmp_path / "proc.json"
    inventory.write_text(
        json.dumps(
            [
                {"pid": 7, "socket_dir": str(tmp_path), "age_seconds": 60},
                {"pid": 8, "socket_dir": str(gone), "age_seconds": 60},
            ]
        )
    )
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--proc-json", str(inventory)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert re.search(r"^KEEP pid=7\b", out.stdout, re.M), out.stdout
    assert re.search(r"^REAP pid=8\b", out.stdout, re.M), out.stdout
    assert "dry-run" in out.stdout


def test_an_unreadable_inventory_is_exit_2_not_a_silent_zero(reaper, monkeypatch):
    """NON-VACUOUS: this reds on the pre-fix code, which returned `[]` here.

    The module documents exactly one failure signal — exit 2, "the inventory could not
    be read at all" — and it could not fire on the host path: `_iter_proc_inventory()`
    returned an empty list both when it had looked and found no redis-server and when
    it had never been able to look at all, so `run()` printed `0 candidate(s), 0
    reaped` and exited 0. "Measured the host, no litter" and "never saw the host" are
    different facts about a cleanup step, and only one of them is safe to call success
    (PR #10254 review, round 13).
    """
    # no /proc (the `ps` branch), and `ps` itself unavailable
    monkeypatch.setattr(reaper.os.path, "isdir", lambda _p: False)

    def _no_ps(*_a, **_k):
        raise OSError("ps: not found")

    monkeypatch.setattr(subprocess, "run", _no_ps)
    assert reaper._iter_proc_inventory() is None, (
        "an unreadable inventory must be None (exit 2), never an empty list — the "
        "empty list is what let a blind run report success"
    )
    assert reaper.main([]) == 2, "the documented failure signal must reach the exit code"


def test_an_unlistable_proc_is_exit_2_too(reaper, monkeypatch):
    """`/proc` present but unlistable is the same "never saw the host" case."""
    monkeypatch.setattr(reaper.os.path, "isdir", lambda _p: True)

    def _no_listdir(_p):
        raise OSError("Permission denied")

    monkeypatch.setattr(reaper.os, "listdir", _no_listdir)
    assert reaper._iter_proc_inventory() is None


def test_a_ps_that_runs_and_fails_is_exit_2_too(reaper, monkeypatch):
    """NON-VACUOUS: this reds on the pre-fix `ps` branch, which read stdout only.

    `ps` EXISTS and EXITS NON-ZERO — denied, a broken binary, an unsupported
    `-eo` — is the third shape of "never saw the host", and it was the one arm
    the round-13 fix left open: the branch passed `check=False` and read
    `.stdout` without ever inspecting `returncode`, so a failing `ps` produced
    `rows == []`, `run()` printed `0 candidate(s), 0 reaped`, and `main()` exited
    **0** — the exact `[]`-for-both-cases confusion that the None/exit-2
    distinction was introduced to remove (PR #10254 review, P3).
    """
    monkeypatch.setattr(reaper.os.path, "isdir", lambda _p: False)

    def _ps_fails(*_a, **_k):
        return subprocess.CompletedProcess(
            args=["ps", "-eo", "pid=,args="],
            returncode=1,
            stdout="",
            stderr="ps: illegal option -- e",
        )

    monkeypatch.setattr(subprocess, "run", _ps_fails)
    assert reaper._iter_proc_inventory() is None, (
        "a `ps` that ran and FAILED measured nothing, so the inventory must be "
        "None (exit 2) — never an empty list, which reports as 'measured, no litter'"
    )
    assert reaper.main([]) == 2, "the documented failure signal must reach the exit code"


def test_inventory_drops_evidence_when_generation_changes_mid_scan(
    reaper, tmp_path, monkeypatch
):
    """R1/T2: a candidate whose start tick changes during scanning gets no evidence."""
    path = "/nonexistent-tt-16275-generation/redis.socket"
    _seed_proc_scan(
        reaper,
        monkeypatch,
        {4242: ([f"{REDIS_BIN} unixsocket:{path}"], "redis-server", None)},
    )
    ticks = iter([100, 200, 300, 400])
    monkeypatch.setattr(reaper, "_proc_start_ticks", lambda _pid: next(ticks, 500))
    inventory = reaper._iter_proc_inventory()
    assert inventory is not None and len(inventory.rows) == 1
    row = inventory.rows[0]
    assert row["start_ticks"] is None
    assert row["evidence"] is None
    assert "generation changed" in row["evidence_error"]
    bound = _age_bound_s(reaper)
    reap, reason = reaper.classify(row, max_age_s=bound)
    assert reap is False and "unproven" in reason, reason
    delivered = []
    monkeypatch.setattr(reaper, "_action_mechanism_error", lambda: None)
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: delivered.append((pid, sig)))
    monkeypatch.setattr(
        reaper, "_send_signal_fd", lambda fd, sig: delivered.append((fd, sig))
    )
    assert reaper.run([row], max_age_s=bound, apply=True) == 0
    assert delivered == []


def test_the_ps_branch_identifies_by_comm_and_parses_every_shape(reaper, monkeypatch):
    """The non-`/proc` branch (macOS) has the SAME identity rule and the same census.

    No CI job runs on macOS, so this branch can only be pinned at the seam: the
    real `/proc` probe is forced off and `ps` is answered with a synthetic
    snapshot. What is pinned here is exactly what the branch's own parsing decides
    — a wrapper's `comm` is the identity, a plain TCP server is an excluded census
    member, a process with no args is KEPT and accounted for, and (for `ps`
    snapshots whose `comm` field contains a space, which shifts the argv boundary)
    nothing crashes and no gap is invented.
    """
    snapshot = (
        "\n".join(
            [
                # 1: wrapper-exec'd server — argv[0] is the WRAPPER, so only
                # the kernel's `comm` field can identify it
                f"101 redis-server /opt/gh-runner/bin/python3 {REDIS_BIN} "
                "unixsocket:/tmp/tt_ab/tmpcd/redis.socket",
                # 2: plain TCP server — excluded, counted
                "102 redis-server redis-server --port 6379",
                # 3: a server with no args at all — kept and accounted for
                "103 redis-server",
                # 4: not a server, and its argv merely NAMES the binary
                f"104 python3 /usr/bin/python3 -m pytest {REDIS_BIN}",
                # 5: a `setproctitle` server — `ps` prints its `comm` with a space
                # in it, so the argv boundary shifts by one token; must not crash,
                # must stay a census member, and must not invent a gap
                "105 redis-server *: redis-server *:6379",
            ]
        )
        + "\n"
    )

    real_isdir = os.path.isdir
    monkeypatch.setattr(
        reaper.os.path,
        "isdir",
        lambda p: False if str(p) == "/proc/self" else real_isdir(p),
    )

    def _fake_ps(*_a, **_k):
        return subprocess.CompletedProcess(
            args=["ps", "-eo", "pid=,comm=,args="], returncode=0, stdout=snapshot, stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_ps)
    monkeypatch.setattr(reaper, "_process_age", lambda _pid: 60.0)

    inventory = reaper._iter_proc_inventory()
    assert inventory is not None, "a `ps` that answered must never read as unmeasured"
    assert inventory.source == "ps"
    rows = {row["pid"]: row for row in inventory.rows}
    assert set(rows) == {101, 103}, sorted(rows)
    assert rows[101]["identified_by"] == "comm"
    assert rows[101]["socket_dir"] == "/tmp/tt_ab/tmpcd"
    assert rows[103]["socket_dir"] is None, "no argv is not authority to kill"
    assert inventory.census == 4, (
        "101, 102, 103 and 105 are named redis-server by the kernel (105 through "
        "the first field of its space-containing `comm`, even though the shifted "
        "argv boundary loses it as a candidate); 104 is not"
    )
    assert inventory.unaccounted == 0, (
        "every census member must be a row or a stated exclusion — a non-zero here "
        "on a well-formed snapshot would be a false census gap"
    )
    assert all(
        row["evidence"] is None and row["evidence_error"] for row in inventory.rows
    ), inventory.rows
    bound = _age_bound_s(reaper)
    aged_ps = dict(rows[101], age_seconds=bound + 60)
    reap, reason = reaper.classify(aged_ps, max_age_s=bound)
    assert reap is False and "unproven" in reason, reason
    delivered = []
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: delivered.append((pid, sig)))
    monkeypatch.setattr(
        reaper, "_send_signal_fd", lambda fd, sig: delivered.append((fd, sig))
    )
    with monkeypatch.context() as m:
        m.setattr(reaper, "_action_mechanism_error", lambda: None)
        assert reaper.run([aged_ps], max_age_s=bound, apply=True) == 0
    assert delivered == []


def test_a_measured_empty_host_is_still_exit_0(reaper, tmp_path, monkeypatch):
    """The other direction: an inventory that WAS read and held no litter is exit 0."""
    inventory = tmp_path / "proc.json"
    inventory.write_text("[]")
    assert reaper.main(["--proc-json", str(inventory)]) == 0
    monkeypatch.setattr(reaper, "_action_mechanism_error", lambda: None)
    assert reaper.run([], max_age_s=_age_bound_s(reaper), apply=True) == 0


# ── #10502: identity is the kernel's name, never the wrapper's argv[0] ──────
#
# The measured defect: a wrapper-exec'd server has `argv[0]` pointing at the
# WRAPPER, so `_IS_REDIS.search(argv[0])` matched no row, `_iter_proc_inventory()`
# returned an empty list, and the tool printed `applied: 0 candidate(s), 0 reaped`
# and exited 0 on a cell carrying 1,555 `redis-server` processes, 1,537 of them
# orphaned. Zero `REAP`/`KEEP` lines is the tell: it classified nothing at all.
#
# The scan is driven through its three `/proc` seams (`_read_proc_cmdline`,
# `_read_proc_name`, `_read_proc_exe_name`) so the exact shapes are pinned
# deterministically on every platform; the shapes themselves are the ones MEASURED
# on the runner, not invented here.

#: `<bin>/redis-server` — the binary the runner actually executes, at a
#: `redislite` site-packages path, so a wrapper-shaped argv is realistic.
REDIS_BIN = "/opt/gh-runner/_work/_tool/Python/3.12.15/x64/lib/python3.12/site-packages/redislite/bin/redis-server"


def _seed_proc_scan(
    reaper,
    monkeypatch,
    procs: dict[int, tuple[list[str] | None, str | None, str | None]],
    age_seconds: float = 60.0,
) -> None:
    """Seed `_iter_proc_inventory()` with `{pid: (argv, comm, exe)}`.

    `argv` is what `/proc/<pid>/cmdline` yields — the kernel hands back exactly
    the argv the process was exec'd with, which for a wrapper-exec'd server is
    NOT the server's binary. `comm`/`exe` are the kernel's own answers.
    """
    real_isdir = os.path.isdir
    # Only `/proc` is faked: `classify()` must still see the REAL filesystem, or
    # a socket-dir arm would silently pass here and fail in CI.
    monkeypatch.setattr(
        reaper.os.path, "isdir", lambda p: True if str(p) == "/proc/self" else real_isdir(p)
    )
    monkeypatch.setattr(reaper.os, "listdir", lambda _p: [str(pid) for pid in procs] + ["self"])
    monkeypatch.setattr(reaper, "_read_proc_cmdline", lambda pid: procs[pid][0])
    monkeypatch.setattr(reaper, "_read_proc_name", lambda pid: procs[pid][1])
    monkeypatch.setattr(reaper, "_read_proc_exe_name", lambda pid: procs[pid][2])
    monkeypatch.setattr(reaper, "_process_age", lambda _pid: age_seconds)


@pytest.mark.parametrize(
    "argv,comm,exe,expected_socket_dir,identified_by,census",
    [
        # THE MEASURED SHAPE (issue #10502, `pi-runner-x64-2`): ONE argv element
        # carrying the whole command line, so `redis-server` is not at end-of-
        # string and the pre-fix `_IS_REDIS` filter matches nothing. Pre-fix this
        # row does not exist at all.
        (
            [f"{REDIS_BIN} unixsocket:/tmp/tt_pcfpx8kg/tmpjo77yr86/redis.socket"],
            "redis-server",
            REDIS_BIN,
            "/tmp/tt_pcfpx8kg/tmpjo77yr86",
            # Post-fix identity is `argv[0]` — because the ONE element has been
            # tokenised, so `argv[0]` IS the binary. Before the fix the element
            # was never split, and no row existed at all.
            "argv[0]",
            1,
        ),
        # The wrapper-shape the brief names: `argv[0]` IS the wrapper's path.
        (
            [
                "/opt/gh-runner/_work/_tool/Python/3.12.15/x64/bin/python3",
                REDIS_BIN,
                "unixsocket:/tmp/tt_ab/tmpcd/redis.socket",
            ],
            "redis-server",
            None,
            "/tmp/tt_ab/tmpcd",
            "comm",
            1,
        ),
        # Comm renamed away (`prctl`), binary on disk still the server.
        (
            ["redis-server@wrapper", "unixsocket:/tmp/tt_ab/tmpcd/redis.socket"],
            "redis-server:6379",
            REDIS_BIN,
            "/tmp/tt_ab/tmpcd",
            "comm",
            1,
        ),
        # The fast path is UNCHANGED: a directly-started server still resolves
        # from argv[0] without a /proc/<pid>/comm read.
        (
            [REDIS_BIN, "unixsocket:/tmp/tt_ab/tmpcd/redis.socket"],
            None,
            None,
            "/tmp/tt_ab/tmpcd",
            "argv[0]",
            # The census is the KERNEL-Named population (`comm`), read before any
            # filter. This process is identified from argv alone, so it is a row
            # that exists outside the census arithmetic — by design.
            0,
        ),
        # `comm` renamed AND unreadable → the resolved exe is the last authority.
        (
            ["/usr/bin/env", "unixsocket:/tmp/tt_ab/tmpcd/redis.socket"],
            "some-renamed-name",
            REDIS_BIN,
            "/tmp/tt_ab/tmpcd",
            "exe",
            0,
        ),
    ],
    # ⛔ EXPLICIT ids, not the auto-generated ones (PR #14182 CI red). The auto-id
    # for a row embeds the PARAM VALUES, so it embedded `REDIS_BIN` — and what
    # pytest renders for a long string parameter is a PYTEST-VERSION decision, not
    # a fact about this repo: pytest 9.1.1 printed the whole path, pytest 9.2.0
    # (what CI installs) prints `exe{idx}`. That silently changed 3 nodeids between
    # the lane's `--collect-only` manifest and the run's junit, and
    # `config/ci-expected-nodeids/platform-gated.txt` is a FROZEN set of nodeids —
    # so the mismatch reads as "these tests never ran" (which is exactly what the
    # #4215 guard exists to catch, and what it caught here). Literal ids make the
    # nodeids a property of THIS file, stable across pytest upgrades.
    ids=[
        "argc1-measured",  # the measured wrapper shape: ONE argv element
        "wrapper-comm",  # argv[0] is the wrapper; only `comm` identifies
        "renamed-comm",  # `comm` renamed to a setproctitle form
        "direct-argv0",  # fast path unchanged: argv[0] IS the binary
        "renamed-exe",  # `comm` renamed and unreadable -> resolved `exe`
    ],
)
def test_a_wrapper_execd_server_is_enumerated(
    reaper, monkeypatch, argv, comm, exe, expected_socket_dir, identified_by, census
):
    """THE #10502 REGRESSION: every one of these counts ZERO on the pre-fix code.

    Non-vacuous in the strict sense: with `_IS_REDIS`-on-`argv[0]` for identity,
    cases 1-3 and 5 are dropped before `classify()` is ever reached, so the
    inventory is empty and `main()` prints `0 candidate(s), 0 reaped` and exits 0
    — the exact output that read as a clean host over 1,537 orphans.
    """
    _seed_proc_scan(reaper, monkeypatch, {4242: (argv, comm, exe)})
    inventory = reaper._iter_proc_inventory()
    assert inventory is not None, "a readable host must never be None"
    rows = {row["pid"]: row for row in inventory.rows}
    assert 4242 in rows, (
        "a server whose argv[0] is not the binary must still be enumerated — "
        f"identity {identified_by!r} is the kernel's, not the wrapper's"
    )
    assert rows[4242]["socket_dir"] == expected_socket_dir
    assert rows[4242]["identified_by"] == identified_by
    assert inventory.census == census, (
        "the census counts processes the KERNEL names redis-server (comm), "
        "independently of how this row was identified"
    )


def test_the_seeded_wrapper_row_reaches_the_decision_table(reaper, tmp_path, monkeypatch, capsys):
    """End-to-end: enumeration → classify → a printed REAP line, not a silent zero."""
    # `socket_dir` names a directory that does not exist, i.e. the #1005 residue.
    path = "/nonexistent-tt-10502/redis.socket"
    _seed_proc_scan(
        reaper,
        monkeypatch,
        {
            4242: (
                [f"{REDIS_BIN} unixsocket:{path}"],
                "redis-server",
                None,
            )
        },
    )
    monkeypatch.setattr(reaper, "_proc_start_ticks", lambda _pid: 999)
    monkeypatch.setattr(
        reaper,
        "_collect_view_evidence",
        lambda _pid, socket_path, kind: (
            _view_evidence(
                reaper, socket_path, kind=kind, dir_state="missing", final_state="not_checked"
            ),
            "",
        ),
    )
    assert reaper.main([]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^REAP pid=4242\b", out, re.M), out
    assert "0 candidate(s)" not in out, (
        "the pre-fix output — and the one that read as a clean host over 1,537 "
        f"orphans — must be impossible here:\n{out}"
    )
    assert "1 candidate(s)" in out, out


@pytest.mark.parametrize(
    "name,is_server",
    [
        # Accepted: the kernel name of a redis server, in the forms redis and the
        # kernel actually produce — including the `setproctitle` title and the
        # 15-byte `comm` truncation of it.
        ("redis-server", True),
        ("redis-server *:6379", True),
        ("redis-server *:", True),
        ("redis-server:6379", True),
        # Refused: other Redis binaries, and names that merely START the same.
        # A widening here would make the reaper classify `redis-cli` /
        # `redis-sentinel` as servers and hand them to the kill decision.
        ("redis-cli", False),
        ("redis-sentinel", False),
        ("redis-serverish", False),
        ("redis-server-x", False),
        ("redis-serve", False),
        ("not-redis-server", False),
        ("Redis-Server", False),
        ("", False),
    ],
)
def test_the_kernel_name_predicate_accepts_only_redis_server(reaper, name, is_server):
    """A widening here is a WRONG-KILL class, so it is pinned in both directions.

    Identity is now taken from `comm`/`exe`, which means this predicate decides
    which processes reach `classify()`. Peer review flagged that only the positive
    shapes were pinned: a future `^redis` would start feeding `redis-cli` and
    `redis-sentinel` to the kill decision with no test going red. Same class as
    the pre-fix bug — an identity predicate that admits the wrong population —
    just in the other direction.
    """
    assert bool(reaper._REDIS_KERNEL_NAME.search(name)) is is_server, name


def test_the_pre_fix_identity_filter_is_what_dropped_the_measured_shape(reaper):
    """The root cause, pinned as a FACT about the two predicates.

    The measured `argv[0]` on the runner was ONE element holding the whole
    command line, so the pre-fix identity filter could not match it — not
    "classified and declined", but never matched. If a future edit loosens
    `_IS_REDIS` in a way that would silently change this, the mechanism the fix
    describes stops being true and this reds.
    """
    measured_argv0 = f"{REDIS_BIN} unixsocket:/tmp/tt_pcfpx8kg/tmpjo77yr86/redis.socket"
    assert reaper._IS_REDIS.search(measured_argv0) is None, (
        "the pre-fix filter matched this element — then #10502's root cause was "
        "something else and this fix describes it wrongly"
    )
    assert reaper._split_one_arg_line([measured_argv0])[0] == REDIS_BIN
    assert reaper.socket_dir_from_argv([measured_argv0]) == "/tmp/tt_pcfpx8kg/tmpjo77yr86"


def test_a_process_that_only_NAMES_the_binary_is_not_a_server(reaper, monkeypatch):
    """Identity is about the EXECUTED binary, never a string in someone's args.

    A client, a test helper, or a launcher whose CHILD is the server is not the
    server. Reaping one on "its argv mentions redis-server" would be the
    live-peer kill #3653 removed, so `_redis_identity` deliberately does not scan
    argv for the name — this pins that narrowing.
    """
    _seed_proc_scan(
        reaper,
        monkeypatch,
        {
            900: (
                ["/usr/bin/python3", "-m", "pytest", REDIS_BIN],
                "python3",
                "/usr/bin/python3.12",
            ),
            901: (
                ["/bin/sh", "-c", f"{REDIS_BIN} unixsocket:/tmp/tt_ab/tmpcd/redis.socket"],
                "sh",
                "/usr/bin/dash",
            ),
        },
    )
    inventory = reaper._iter_proc_inventory()
    assert inventory is not None
    assert inventory.rows == [], inventory.rows
    assert inventory.census == 0, "neither process IS a redis server, so neither is census"


def test_a_plain_tcp_redis_is_excluded_with_a_stated_reason(reaper, monkeypatch, capsys):
    """A measured zero of REDISLITE litter: a redis server with no unix socket.

    This is the case a naive "the census is non-zero, so refuse to call it a
    measured zero" would turn into a false red on any host that runs a plain
    TCP `redis-server` for something else. It is EXCLUDED and COUNTED, and the
    run is still a measured zero — exit 0 with the census line saying so.
    """
    _seed_proc_scan(
        reaper, monkeypatch, {777: (["redis-server", "--port", "6379"], "redis-server", None)}
    )
    assert reaper.main([]) == 0
    out = capsys.readouterr().out
    assert "census: 1 redis-server process(es)" in out, out
    assert "0 accounted for as candidate(s); 1 excluded: no unix socket in argv" in out, out
    assert "0 not accounted for" in out, out
    assert "0 candidate(s)" in out, out


def test_a_census_the_inventory_cannot_account_for_is_exit_3(reaper, monkeypatch, capsys):
    """NON-VACUOUS: the pre-fix run printed `0 candidate(s)` and exited 0 here.

    `census=1555, accounted=0, excluded=0` is the measured shape of #10502: 1,555
    processes named `redis-server`, none of them enumerated. A parse/filter gap
    must say so and exit non-zero; only a genuine measured zero may exit 0.
    """
    inventory = reaper.ProcInventory(
        rows=[], census=1555, census_accounted=0, census_excluded=0, source="/proc"
    )
    assert inventory.unaccounted == 1555
    monkeypatch.setattr(reaper, "_iter_proc_inventory", lambda: inventory)
    assert reaper.main([]) == 3, "a gap must not exit 0 — that is the whole defect"
    err = capsys.readouterr().err
    assert "census gap: 1555" in err, err
    assert "NOT a measured zero" in err, err


def test_the_census_fires_when_the_identity_gate_matches_nothing(reaper, monkeypatch, capsys):
    """THE GUARD IS NOT INERT: a gate that matches nothing now REDS.

    This is the shape of #10502 itself — the identity gate drops every server —
    and it is the reason the census is read from the kernel's name BEFORE any
    filter, rather than counted from the rows: a census derived from the gate
    would collapse to 0 with it and report the same clean-looking zero. The
    servers here are real `comm` census members, so an identity gate that returns
    nothing leaves them unaccounted.
    """
    _seed_proc_scan(
        reaper,
        monkeypatch,
        {
            4242: ([REDIS_BIN, "unixsocket:/tmp/tt_ab/tmpcd/redis.socket"], "redis-server", None),
            4243: ([f"{REDIS_BIN} unixsocket:/tmp/tt_ab/tmpcd/redis.socket"], "redis-server", None),
        },
    )
    monkeypatch.setattr(reaper, "_redis_identity", lambda _pid, _argv, _comm=None: None)
    assert reaper.main([]) == 3, (
        "a gate that matches nothing must NOT report a measured zero — that is "
        "exactly the output that read as a clean host over 1,537 orphans"
    )
    out = capsys.readouterr()
    assert "census gap: 2" in out.err, (out.out, out.err)
    assert "census: 2 redis-server process(es)" in out.out, out.out


def test_an_accounted_census_is_not_a_gap(reaper):
    """The other direction, so the guard cannot fire on a healthy measurement."""
    assert (
        reaper.ProcInventory(
            rows=[{"pid": 1}], census=1, census_accounted=1, census_excluded=0, source="/proc"
        ).unaccounted
        == 0
    )
    assert (
        reaper.ProcInventory(
            rows=[], census=2, census_accounted=0, census_excluded=2, source="/proc"
        ).unaccounted
        == 0
    )
    assert (
        reaper.ProcInventory(
            rows=[], census=0, census_accounted=0, census_excluded=0, source="/proc"
        ).unaccounted
        == 0
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_a_non_utf8_process_name_cannot_kill_the_run(reaper):
    """Peer-review finding: any process can set a non-UTF-8 name, and that must
    not abort the scan.

    `_read_proc_name()` read `/proc/<pid>/comm` in text mode, so a name carrying
    a non-UTF-8 byte (`prctl(PR_SET_NAME)`, unprivileged) raised
    `UnicodeDecodeError` — a ValueError, not an OSError — out of
    `_iter_proc_inventory()`: exit 1, no census line, nothing reaped, and (under
    the shipped `... --apply || true` call sites) a GREEN cleanup step that did
    nothing. Reading it with `errors="replace"` makes an undecodable name simply
    "not redis-server".
    """
    setter = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import ctypes,time; "
            "libc=ctypes.CDLL(None, use_errno=True); "
            "libc.prctl(15, ctypes.c_char_p(b'\\xff\\xfe-bad'), 0, 0, 0); "
            "time.sleep(60)",
        ]
    )
    try:
        raw = b""
        for _ in range(200):
            try:
                with open(f"/proc/{setter.pid}/comm", "rb") as fh:
                    raw = fh.read()
            except OSError:
                raw = b""
            if raw.startswith(b"\xff\xfe"):
                break
            time.sleep(0.02)
        assert raw.startswith(b"\xff\xfe"), (
            "the fixture never carried a non-UTF-8 name, so this test proves nothing"
        )
        # The reader must return a string instead of raising...
        assert isinstance(reaper._read_proc_name(setter.pid), str)
        # ...and the whole run must survive it: a real measurement (exit 0, or 3
        # if this host's census genuinely cannot be accounted for), never a crash.
        assert reaper.main([]) in (0, 3)
    finally:
        setter.kill()
        setter.wait(timeout=30)


#: Shells usable as the `argv0`-wrapper stand-in, in PREFERENCE ORDER. `bash` and
#: `dash` are plain, non-multicall binaries; `/bin/sh` is LAST because on a busybox
#: box it IS a multicall applet — the very #14335 failure this fixture avoids.
_ARGV0_STAND_IN_SHELLS = ("/bin/bash", "/bin/dash", "/bin/sh")


def _argv0_stand_in_source() -> Path:
    """The binary to copy to `redis-server` — see the fixture's own docstring.

    A SHELL, for the three properties the stand-in needs: it does not dispatch on
    `argv[0]`, it needs no data files beside itself, and with `argc == 1` it reads
    its program from stdin and blocks on the open pipe.

    An interpreter was the previous stand-in and is not relocatable (#14335): a
    python-build-standalone copy dies `No module named 'encodings'`, and a
    wrapper-script interpreter loses the custom `argv[0]` to its shebang exec.

    Asserted, NOT skipped ON ANY BOX THAT REACHES IT: this file's frozen manifest declares no
    `allow-skipped` budget, so a box with no suitable shell reds here instead of passing
    silently. ⚠️ BOTH of this helper's callers are platform-gated (each needs a
    plain-ELF shell), so on a box whose platform gate excludes them — macOS ships Mach-O and no
    `/bin/dash` — this refusal is not reached and those rows skip by design; the guarantee
    above is about the boxes that DO run them, and is not a claim the gate contradicts. (The
    file's THIRD platform gate, `test_a_non_utf8_process_name_cannot_kill_the_run`, never calls
    this helper — it uses `sys.executable` — so it is not a caller.)

    A candidate qualifies only if it resolves to a REAL SHELL and is a plain
    **ELF regular file**. The two checks exclude two DIFFERENT hazards, and an
    earlier revision credited the ELF test with both (#14287 review, P3):

      * the ELF test excludes only the WRAPPER-SCRIPT hazard. A `bash` that is a
        `#!/bin/sh` shim keeps `comm == redis-server` for a sample and then lets
        its shebang `exec` replace it, so the fixture passes its `seen` loop and
        the dwell guard, then reds with a census-shaped message — #14335
        re-worded.
      * the BASENAME test excludes the MULTICALL hazard. Busybox is itself an ELF
        regular file, so the magic test ACCEPTS it; on a box with neither
        `/bin/bash` nor `/bin/dash` an Alpine-style `/bin/sh` resolves to
        `/bin/busybox`, which dispatches on `basename(argv[0])`, exits at once,
        and redded the shard with the misleading "fixture child exited" message
        instead of the deliberate refusal below. Requiring the resolved name to be
        a real shell makes that box take the refusal instead.
    """
    for candidate in _ARGV0_STAND_IN_SHELLS:
        path = Path(candidate)
        if not path.exists():
            continue
        resolved = path.resolve()
        # ⛔ A REAL SHELL BY NAME, not merely an ELF file: `busybox` is an ELF
        # regular file AND a multicall applet, so the magic test alone accepts the
        # very binary #14335 is about (#14287 review, P3).
        if resolved.name not in {"bash", "dash", "sh"}:
            continue
        try:
            if resolved.read_bytes()[:4] == b"\x7fELF":
                return resolved
        except OSError:
            continue
    raise AssertionError(
        f"none of {list(_ARGV0_STAND_IN_SHELLS)} is a plain ELF binary — a wrapper "
        "script's shebang exec replaces the custom argv[0] mid-run, and a busybox "
        "multicall applet is #14335 itself. The argv0-wrapper fixture needs a "
        "self-contained shell, and refusing here is deliberate: a skip in this "
        "file is a gate evasion, not an absorbable substrate limit (#14335)"
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_a_real_argv0_wrapper_process_is_enumerated(reaper, tmp_path):
    """The kernel's own answer, no seams: a live `argc == 1` server shape.

    A real process is exec'd with ONE argv element carrying the whole command
    line (the shape measured on the runner) and a binary file named
    `redis-server`, so `/proc/<pid>/comm` is `redis-server` while
    `/proc/<pid>/cmdline` holds a string that does not end in it. The pre-fix
    filter drops this process; the inventory must list it.

    ⛔ THE SOURCE BINARY MUST NOT BE A MULTICALL APPLET (#14335). This fixture
    copies a binary to the name `redis-server` and relies on the copy still
    RUNNING under that name. That held for a standalone `cat` and it is false on
    `ubuntu-26.04`, where coreutils is uutils' multicall binary: it dispatches on
    the basename of `argv[0]` and refuses an applet it does not know, so the copy
    exited at once (`coreutils: unknown program 'redis-server'`, in the job's own
    stderr) and the test enumerated a ZOMBIE — `/proc` keeps the dead child's
    `comm` but empties its `cmdline`, so `socket_dir` read `None` and a required
    shard false-redded on every PR. The copy must therefore be a binary that
    does not dispatch on `argv[0]` — the next paragraph says what qualifies, and
    why the INTERPRETER was tried first and then abandoned.

    ⛔ THE COPY MUST BE A PLAIN, SELF-CONTAINED, NON-MULTICALL BINARY (#14335).
    It has to run under the name `redis-server`, stay ALIVE with `argc == 1`, and
    not dispatch on `argv[0]`. Two candidates fail one of those on real boxes:
      * a MULTICALL applet — `cat` from uutils' coreutils on `ubuntu-26.04`
        refuses an applet name it does not know. That is the original #14335 red.
      * the INTERPRETER, which this fixture used instead, is not relocatable. A
        python-build-standalone build — what `uv sync` installs, the documented
        dev path on a fresh cell — finds `encodings` from its INSTALL PREFIX, so
        a bare copy dies `ModuleNotFoundError: No module named 'encodings'`; and
        a WRAPPER-SCRIPT interpreter (`/usr/local/bin/python3.12` is 54 bytes of
        `#!/bin/sh` + `exec /opt/freestyle/python/bin/python3 "$@"`) cannot
        carry the name at all, because the shebang exec DISCARDS the custom
        `argv[0]` and `comm` would read `python3`.
    A SHELL satisfies all three: it does not dispatch on a name (an unknown
    `argv[0]` is simply normal shell mode), it needs no data files beside itself,
    and with `argc == 1` it reads its program from stdin and BLOCKS on the open
    pipe — the exact shape under test.
    The source is therefore a shell, and `/bin/sh` is deliberately not the first
    choice: on a busybox box `/bin/sh` IS a multicall applet, i.e. #14335 again.
    ⛔ NEITHER the interpreter NOR a skip is an option here. This file's frozen
    manifest (`config/ci-expected-nodeids/platform-gated.txt`) declares no
    `allow-skipped` budget — "a skip here is a gate evasion and must red rather
    than be absorbed" — so a substrate limitation must be REMOVED, not skipped.
    """
    # ⛔ THE BINARY MUST SURVIVE AN ARBITRARY `argv[0]`, and `cat` does not.
    # GNU coreutils' *multi-call* build dispatches on `basename(argv[0])`, so a
    # copy of it renamed `redis-server` REFUSES and exits: the failing run's own
    # output carries the child's message, `coreutils: unknown program
    # 'redis-server'` ("Captured stderr call"), and a SIGTERM never prints
    # anything. The child is then a ZOMBIE — `comm` still reads `redis-server`
    # (the kernel sets `comm` from the EXEC'D FILENAME), `/proc/<pid>/cmdline` is
    # EMPTY — so `_iter_proc_inventory` returns its documented KEEP row with
    # `socket_dir: None` and the assertion below fails as `None == …`, i.e. on a
    # fixture that never ran. Reproduced locally by copying `/bin/true` as
    # `redis-server`: same row (`socket_dir: None`), same ASSERTION text — though
    # `/bin/true` prints nothing, so the child's message is a property of the
    # multi-call binary and not of every exiting one. `sh`/`dash`/`bash` are real
    # ELFs that read stdin with `argc == 1` and do not dispatch on their own name,
    # so they carry the shape this test needs on the hosts this suite runs on —
    # and if one ever does dispatch by name, the liveness guard below names the
    # fixture instead of blaming the reaper.
    # BOTH sides of the 2026-11-23 merge of `origin/main` fixed this fixture, and
    # they are complementary rather than duplicative: main (#14335/#14347, landed
    # independently) picked the shell by `shutil.which` and added a stability
    # window; this branch added `_argv0_stand_in_source()`, which additionally
    # REFUSES a busybox applet and a wrapper script by name. The helper is the
    # strictly stronger selector (it is main's choice PLUS the two exclusions the
    # #14287 review asked for), so it supplies `source`; the guard below keeps
    # main's window, whose message names the fixture binary that exited.
    source = _argv0_stand_in_source()
    binary = tmp_path / "redis-server"
    binary.write_bytes(source.read_bytes())
    binary.chmod(0o755)
    # ⛔ AND THE SOCKET DIR MUST EXIST, or the fixture is a legitimately REAPABLE
    # process and this repo's own cleanup kills it (#14347 CI red, measured).
    # `reap-redislite-orphans.py --apply` runs in the setup of EVERY leg
    # (`python-ci.yml` ×4, `ci.yml`, `post-merge-validation.yml`) on shared
    # self-hosted runners whose own orphan gate measures `other_suites=10`. A
    # process named `redis-server` whose socket dir is ABSENT is classified
    # `REAP — socket dir … is gone`, so a leg booting while this test runs
    # SIGTERMs it; the dead child's `/proc/<pid>/cmdline` is then EMPTY, the
    # inventory returns its row with `socket_dir: None` (the documented KEEP
    # arm), and the assertion below fails as `None == …` — the same end state
    # the coreutils arm above produces, from the opposite direction. With
    # the dir present the same row classifies `KEEP — could be a concurrent
    # leg's live instance` (age ~0s), so no reaper can take it. Nothing this
    # test asserts changes: identity is still `comm`, and the socket dir is
    # still read out of the one-element `argv[0]` line.
    sockdir = tmp_path / "socket-dir"
    sockdir.mkdir()
    # ⛔ THE FIRST TOKEN IS A LAUNCHER, NOT THE BINARY, ON PURPOSE (PR #14287
    # review follow-up). This row must witness the KERNEL-NAME identity path, and
    # the binary-first shape does not: `_split_one_arg_line` tokenises
    # `<bin>/redis-server unixsocket:<dir>/…` into an `argv[0]` that still ENDS in
    # `redis-server`, so `_redis_identity` answers `"argv[0]"` and never reaches
    # `/proc/<pid>/comm`. Measured: with that shape, `_redis_identity`'s `comm`
    # and `exe` fallbacks replaced by `return None` left this row GREEN — the
    # kernel-name branch, which is what a wrapper-exec'd server relies on, was
    # graded only by rows that STUB the `/proc` readers. A launcher-named first
    # token cannot match `_IS_REDIS` (end-anchored), so the row below resolves
    # through `comm` for real. Nothing else moves: the process is still exec'd as
    # `binary`, the socket dir still EXISTS (the #14347 constraint above), and it
    # is still read out of the split line.
    launcher = tmp_path / "launcher"
    line = f"{launcher} redis-server unixsocket:{sockdir}/redis.socket"
    child = subprocess.Popen(
        [line],
        executable=str(binary),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        seen = False
        for _ in range(200):
            try:
                with open(f"/proc/{child.pid}/comm") as fh:
                    seen = fh.read().strip() == "redis-server"
            except OSError:
                seen = False
            if seen:
                break
            time.sleep(0.02)
        assert seen, "the fixture process never came up with comm == redis-server"
        # ⛔ ALIVE, NOT A CORPSE — AND NOT MERELY "NOT YET DEAD" (#14335). The
        # runner failure enumerated a process that had already exited: `comm`
        # survives death, `cmdline` does not, so `child.pid in rows` stayed true
        # while `socket_dir` was None — the test could not tell "a live server the
        # inventory listed" from "a reaped child it listed anyway".
        # A STABILITY WINDOW, not a single poll: a stand-in that exits at once can
        # still answer `poll() is None` before its exit lands — measured with a
        # copy of `/bin/true`, which exits in ~2 ms. A bare poll reads "alive" and
        # the assertion below then reds as `assert None == '/tmp/…'`, i.e. exactly
        # the confusing red this guard exists to replace. A fixture that BLOCKS on
        # stdin is still running after the window; one that dies at once is not.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and child.poll() is None:
            time.sleep(0.02)
        assert child.poll() is None, (
            f"the fixture binary ({source}) exited (rc={child.returncode}) instead of "
            "staying alive on stdin, so the inventory below could only enumerate a "
            "CORPSE — a zombie keeps its `comm` but loses its `cmdline`, which is how "
            "this fixture false-redded on uutils' multicall coreutils (#14335). The "
            "stand-in binary must stay alive for the row it asserts to mean anything"
        )
        inventory = reaper._iter_proc_inventory()
        assert inventory is not None
        # Written against the rows ALONE, so the pre-fix tree fails on the FACT
        # (the process is missing) rather than on the newer return type.
        rows_list = inventory.rows if hasattr(inventory, "rows") else inventory
        rows = {row["pid"]: row for row in rows_list}
        assert child.pid in rows, (
            "a live server whose argv[0] carries the WHOLE command line — so that "
            "element does not END in `redis-server` — must still be enumerated; "
            f"the pre-fix filter dropped it — inventory held {sorted(rows)}"
        )
        assert rows[child.pid]["socket_dir"] == str(sockdir)
        # ⛔ THE RESOLUTION PATH, NOT JUST THE ROW (#14287 review). `comm` is what the
        # kernel set at execve() from the executed file's name (proc(5)), so it is the
        # one source a wrapper cannot disguise from its own argv; asserting it here is
        # what makes the `comm`/`exe` fallbacks load-bearing in this fixture instead of
        # unreachable behind the `argv[0]` fast path.
        assert rows[child.pid]["identified_by"] == "comm", (
            "identity must resolve from /proc/<pid>/comm — argv[0] here is a "
            f"launcher name and must not match; got {rows[child.pid]['identified_by']!r}"
        )
        # …and the fixture is not itself reapable litter. This is the half that
        # makes the fix above non-vacuous: drop the `sockdir.mkdir()` and this
        # row REDs with `REAP — socket dir … is gone`, i.e. it names the state
        # in which the repo's own cleanup is entitled to kill the fixture
        # mid-assertion — the shape that flaked this test on CI.
        assert reaper.classify(rows[child.pid], reaper.DEFAULT_MAX_AGE_MINUTES * 60.0)[0] is False, (
            "the fixture must never be a reap candidate, or a concurrent leg's "
            "cleanup can SIGTERM it mid-assertion (#14347)"
        )
    finally:
        child.kill()
        child.wait(timeout=30)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the stand-in must be a plain-ELF shell (macOS ships Mach-O, and has no /bin/dash)",
)
def test_argv0_stand_in_selection_rejects_both_hazards(monkeypatch, tmp_path):
    """`_argv0_stand_in_source` skips the two hazards, and refuses when bereft.

    ⛔ THIS TEST EXISTS BECAUSE THE GUARDS WERE UNPINNED (#14287 review). On a box
    with a normal `/bin/bash`, BOTH guards in the helper are inert: every shipped
    candidate is already a real ELF shell, so deleting either guard left the
    suite at 58 passed. A guard that no row can redden is dead weight — the next
    reader sees "the multicall hazard is handled" and no revert can contradict
    it. Each hazard is therefore INJECTED here, so the row that pins it fails by
    behaviour rather than by inspection.

    Asserted, never skipped ON THE RUNNERS: this file's frozen manifest declares no
    `allow-skipped` budget, and the point of the row is to be able to fail. ⚠️ The
    decorator above gates it off non-Linux boxes — its real dependency is
    `_argv0_stand_in_source()` requiring a plain-ELF shell, NOT `/proc` (this row
    never reads `/proc`, unlike the two rows that carry the `/proc` reason), because
    on macOS every candidate is Mach-O and the helper would refuse and red.
    """
    # An ELF regular file named `busybox` — accepted by the magic test alone, and
    # the very binary #14335 is about. `comm` of a copy is `busybox`, not a shell.
    multicall = tmp_path / "busybox"
    multicall.write_bytes(b"\x7fELF" + b"\x00" * 60)
    multicall.chmod(0o755)
    # A `#!/bin/sh` shim NAMED bash: passes the basename guard, fails the magic
    # test, and if accepted would lose the custom argv[0] to its shebang exec.
    shim = tmp_path / "bash"
    shim.write_text("#!/bin/sh\nexec /bin/dash \"$@\"\n")
    shim.chmod(0o755)
    # The control: a real shell, last in preference order, so both hazards must be
    # stepped over before it is reached.
    # ⛔ TAKE IT FROM THE BOX'S OWN ANSWER, NOT A HARDCODED PATH (#14287 review, P2).
    # `Path("/bin/dash")` is Debian-only, and `_ARGV0_STAND_IN_SHELLS` itself treats
    # dash as OPTIONAL — so on macOS or a dash-less Linux (Fedora/RHEL/Arch/NixOS)
    # this row raised `FileNotFoundError` before pinning either guard, redding a
    # required shard on a box the rest of this file deliberately supports. Deriving
    # the control from `_argv0_stand_in_source()` keeps both guards discriminating:
    # the basename guard still rejects the `busybox` fixture and the ELF guard still
    # rejects the shim.
    real = tmp_path / "dash"
    real.write_bytes(_argv0_stand_in_source().read_bytes())
    real.chmod(0o755)

    hazard_order = (str(multicall), str(shim), str(real))
    monkeypatch.setattr(
        sys.modules[__name__], "_ARGV0_STAND_IN_SHELLS", hazard_order
    )
    assert _argv0_stand_in_source() == real.resolve(), (
        "both guards must be stepped over: `busybox` is an ELF multicall applet "
        "and `bash` here is a wrapper script — accepting either re-creates the "
        "#14335 red this fixture exists to avoid"
    )

    # Delete the basename guard's effect: with `busybox` first and no control,
    # accepting it is exactly what a revert of that guard does.
    monkeypatch.setattr(
        sys.modules[__name__], "_ARGV0_STAND_IN_SHELLS", (str(multicall),)
    )
    with pytest.raises(AssertionError, match=r"none of .* is a plain ELF binary"):
        _argv0_stand_in_source()

    # …and the ELF guard's effect, alone.
    monkeypatch.setattr(
        sys.modules[__name__], "_ARGV0_STAND_IN_SHELLS", (str(shim),)
    )
    with pytest.raises(AssertionError, match=r"none of .* is a plain ELF binary"):
        _argv0_stand_in_source()

    # The refusal is a RED on a box with no usable shell — never a skip.
    monkeypatch.setattr(
        sys.modules[__name__], "_ARGV0_STAND_IN_SHELLS", (str(tmp_path / "absent"),)
    )
    with pytest.raises(AssertionError, match="refusing here is deliberate"):
        _argv0_stand_in_source()


class _UnixSocketServer:
    """A tiny responding service on a Unix socket for the peer-visibility pins."""

    def __init__(self, path: Path):
        self.path = path
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(path))
        self._sock.listen(5)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.recv(1024)
                    conn.sendall(b"+PONG\r\n")
                except OSError:
                    pass

    def ping(self) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(self.path))
            client.sendall(b"*1\r\n$4\r\nPING\r\n")
            return client.recv(64)

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=2)


def _spawn_redis_fixture(tmp_path: Path, socket_arg: str, cwd: Path | None = None):
    """An owned live process named `redis-server` with an absolute socket argv."""
    binary = tmp_path / "redis-server"
    binary.write_bytes(_argv0_stand_in_source().read_bytes())
    binary.chmod(0o755)
    line = f"{tmp_path / 'launcher'} redis-server unixsocket:{socket_arg}"
    child = subprocess.Popen(
        [line],
        executable=str(binary),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(cwd) if cwd is not None else None,
    )
    for _ in range(200):
        try:
            with open(f"/proc/{child.pid}/comm") as fh:
                if fh.read().strip() == "redis-server":
                    return child
        except OSError:
            pass
        time.sleep(0.02)
    child.kill()
    child.wait(timeout=30)
    raise AssertionError("fixture process never came up named redis-server")


def _stop_fixture(child) -> None:
    try:
        if child.stdin is not None:
            child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=30)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_a_live_peer_behind_a_caller_relative_path_is_kept_and_answers(
    reaper, tmp_path, monkeypatch
):
    """R1/T1: a live socket reached through a caller-relative link is never reaped.

    The same absolute text resolves in the owning process's working directory and
    differs in the cleanup process's. On the pre-fix tree `os.path.isdir` followed
    the magic link in the CLEANUP process, saw no directory, and attempted a
    numeric SIGTERM; the live socket answered a real request before and after.
    """
    unique = f"u{os.getpid()}"
    owner_parent = tmp_path
    owner_dir = owner_parent / unique
    owner_dir.mkdir(parents=True)
    socket_path = owner_dir / "redis.socket"
    server = _UnixSocketServer(socket_path)
    child = None
    try:
        assert server.ping().startswith(b"+PONG")
        child = _spawn_redis_fixture(
            tmp_path, f"/proc/self/cwd/{unique}/redis.socket", cwd=owner_parent
        )
        real_listdir = os.listdir

        def _proc_only_fixture(path):
            if str(path) == "/proc":
                return [str(child.pid)]
            return real_listdir(path)

        monkeypatch.setattr(reaper.os, "listdir", _proc_only_fixture)
        numeric_attempts = []
        descriptor_attempts = []
        monkeypatch.setattr(
            reaper.os, "kill", lambda pid, sig: numeric_attempts.append((pid, sig))
        )
        monkeypatch.setattr(
            reaper,
            "_send_signal_fd",
            lambda fd, sig: descriptor_attempts.append((fd, sig)),
            raising=False,
        )

        inventory = reaper._iter_proc_inventory()
        assert inventory is not None
        rows = [row for row in inventory.rows if row["pid"] == child.pid]
        assert len(rows) == 1, rows
        assert inventory.census >= 1
        assert reaper.run(
            rows, max_age_s=reaper.DEFAULT_MAX_AGE_MINUTES * 60.0, apply=True
        ) == 0
        assert numeric_attempts == [], "no numeric signal may be attempted"
        assert descriptor_attempts == [], "an unproven caller-relative peer must be kept"
        assert Path(socket_path).exists()
        assert server.ping().startswith(b"+PONG")
        # Even an old process behind the same unproven path must stay retained.
        reap, reason = reaper.classify(rows[0], max_age_s=0.0)
        assert reap is False, reason
    finally:
        if child is not None:
            _stop_fixture(child)
        server.close()


def test_view_evidence_rejects_unproven_identity_mount_and_pid_mapping_cases(
    reaper, tmp_path, monkeypatch
):
    """R1/T1: every unproven identity, mount-ID or PID-mapping case stays KEPT."""
    path = tmp_path / "redis.socket"
    bound = _age_bound_s(reaper)
    assert reaper.classify(_row_for(reaper, 1, path, 10), max_age_s=bound)[0] is False
    assert reaper.classify(_row_for(reaper, 1, path, bound + 60), max_age_s=bound)[0] is True
    assert reaper.classify(_row_for(reaper, 1, path, bound), max_age_s=bound)[0] is True
    assert reaper.classify(_row_for(reaper, 1, path, bound - 1), max_age_s=bound)[0] is False
    gone = _row_for(
        reaper, 1, tmp_path / "gone" / "redis.socket", 10, dir_state="missing"
    )
    assert reaper.classify(gone, max_age_s=bound)[0] is True

    for root_peer in [(100, 200, 8), (100, 200, 0), (101, 200, 7), (100, 201, 7), (100, 200, None)]:
        ev = _view_evidence(reaper, path, root_peer=root_peer)
        row = _row_for(reaper, 1, path, bound + 60, evidence=ev)
        reap, reason = reaper.classify(row, max_age_s=bound)
        assert reap is False, (root_peer, reason)
    for kwargs in ({"mnt_peer": (3, 3)}, {"pid_peer": (4, 4)}):
        ev = _view_evidence(reaper, path, **kwargs)
        row = _row_for(reaper, 1, path, bound + 60, evidence=ev)
        assert reaper.classify(row, max_age_s=bound)[0] is False, kwargs
    row = _row_for(reaper, 1, path, bound + 60)
    row["evidence"] = None
    reap, reason = reaper.classify(row, max_age_s=bound)
    assert reap is False and "unproven" in reason

    # The SAME evidence gate must sit ahead of the missing-directory arm too.
    gone_path = tmp_path / "gone" / "redis.socket"
    for bad_ev in (
        _view_evidence(reaper, gone_path, dir_state="missing", root_peer=(100, 200, 8)),
        _view_evidence(reaper, gone_path, dir_state="missing", root_peer=(100, 200, 0)),
        _view_evidence(reaper, gone_path, dir_state="missing", mnt_peer=(3, 3)),
        _view_evidence(reaper, gone_path, dir_state="missing", pid_peer=(4, 4)),
    ):
        row = _row_for(
            reaper, 1, gone_path, 10, dir_state="missing", evidence=bad_ev
        )
        reap, reason = reaper.classify(row, max_age_s=bound)
        assert reap is False and "unproven" in reason, (bad_ev, reason)
    with monkeypatch.context() as m:
        delivered = []
        m.setattr(reaper.os, "kill", lambda pid, sig: delivered.append((pid, sig)))
        m.setattr(reaper, "_send_signal_fd", lambda fd, sig: delivered.append((fd, sig)))
        m.setattr(reaper, "_action_mechanism_error", lambda: None)
        bad_row = _row_for(
            reaper,
            1,
            gone_path,
            10,
            dir_state="missing",
            evidence=_view_evidence(
                reaper, gone_path, dir_state="missing", root_peer=(100, 200, 8)
            ),
        )
        assert reaper.run([bad_row], max_age_s=bound, apply=True) == 0
        assert delivered == []

    # Permission denial / non-directory parent is never absence; root open failure
    # refuses evidence rather than treating it as matching self.
    if sys.platform.startswith("linux"):
        with monkeypatch.context() as m:
            m.setattr(reaper, "_open_root_handle", lambda _path: (None, None))
            ev, why = reaper._collect_view_evidence(os.getpid(), str(path), "socket")
            assert ev is None and why, why

    assert reaper._pid_mapping_from("NStgid:\t123\n", "123", 123) is True
    assert reaper._pid_mapping_from("NStgid:\t123\t456\n", "123", 123) is False
    assert reaper._pid_mapping_from("NStgid:\t124\n", "123", 123) is False
    assert reaper._pid_mapping_from("Name:\tx\n", "123", 123) is False
    assert reaper._pid_mapping_from("NStgid:\t123\n", "999", 123) is False
    with monkeypatch.context() as m:
        m.setattr(reaper, "_pid_mapping_ok", lambda: False)
        ev, why = reaper._collect_view_evidence(os.getpid(), str(path), "socket")
        assert ev is None and "PID mapping" in why, why

    assert (
        reaper._parse_fdinfo_mount_id("pos:\t0\nflags:\t02300000\nmnt_id:\t20\nino:\t2\n")
        == 20
    )
    for bad in (
        "pos:\t0\n",
        "pos:\t0\nmnt_id:\tabc\n",
        "mnt_id:\t0\n",
        "mnt_id:\t1\nmnt_id:\t2\n",
        "mnt_id:\t-1\n",
        "mnt_id:\t\n",
    ):
        assert reaper._parse_fdinfo_mount_id(bad) is None, bad

    cfg = tmp_path / "gone" / "redis.config"
    ev = _view_evidence(reaper, cfg, kind="config", dir_state="missing")
    row = _row_for(reaper, 1, cfg, bound + 60, kind="config", evidence=ev)
    reap, reason = reaper.classify(row, max_age_s=bound)
    assert reap is False and "config" in reason, reason


def test_path_parser_and_component_walk_refuse_ambiguous_or_linked_paths(
    reaper, tmp_path, monkeypatch
):
    """R1/T1: ambiguous/malformed paths and link components are refused."""
    good = [
        (["redis-server", "unixsocket:/tmp/a/redis.socket"], "/tmp/a/redis.socket", "socket"),
        (["redis-server", "--unixsocket", "/tmp/a/redis.socket"], "/tmp/a/redis.socket", "socket"),
        (["redis-server", "unixsocket", "/tmp/a/redis.socket"], "/tmp/a/redis.socket", "socket"),
        (["redis-server", "/tmp/a/redis.config"], "/tmp/a/redis.config", "config"),
        (
            ["redis-server", "/tmp/a/redis.config", "unixsocket:/tmp/a/redis.socket"],
            "/tmp/a/redis.socket",
            "socket",
        ),
    ]
    for argv, path, kind in good:
        target = reaper.socket_target_from_argv(argv)
        assert (target.path, target.kind, target.error) == (path, kind, None), (argv, target)
    bad = [
        ["redis-server", "/tmp/a/redis.config", "unixsocket:/tmp/b/redis.socket"],
        [
            "redis-server",
            "unixsocket:/tmp/a/redis.socket",
            "unixsocket:/tmp/b/redis.socket",
        ],
        ["redis-server", "/tmp/a/one.config", "/tmp/a/two.config"],
        ["redis-server", "unixsocket:rel/redis.socket"],
        ["redis-server", "unixsocket:/tmp/a/../redis.socket"],
        ["redis-server", "unixsocket:/tmp/./redis.socket"],
        ["redis-server", "unixsocket:/tmp//redis.socket"],
        ["redis-server", "unixsocket:/tmp/a/redis.socket/"],
        ["redis-server", "--unixsocket"],
        ["redis-server", "--unixsocket", ""],
        ["redis-server", "unixsocket:/tmp/a/\ufffd.socket"],
        ["redis-server", "-c", "redis-server unixsocket:/tmp/a/redis.socket"],
    ]
    for argv in bad:
        target = reaper.socket_target_from_argv(argv)
        assert target.path is None and target.error, (argv, target)

    # Single-element wrapper lines with whitespace paths / suffix tokens are
    # ambiguous or lossy: never silently split/trim them into a truncation.
    whitespace_and_suffix = [
        [f"redis-server unixsocket:{tmp_path}/my link/redis.socket"],
        [f"redis-server unixsocket:{tmp_path}/link/redis.socket extra"],
        [f"redis-server unixsocket:{tmp_path}/a unixsocket:{tmp_path}/a"],
        [f"redis-server unixsocket {tmp_path}/a unixsocket:{tmp_path}/a"],
        [f"redis-server --unixsocket {tmp_path}/a unixsocket:{tmp_path}/a"],
        [f"redis-server unixsocket:{tmp_path}/a {tmp_path}/a.config"],
        [f" redis-server unixsocket:{tmp_path}/redis.socket"],
        ["redis-server", "unixsocket:/tmp/a/redis.socket "],
    ]
    bound = _age_bound_s(reaper)
    for argv in whitespace_and_suffix:
        target = reaper.socket_target_from_argv(argv)
        assert target.path is None and target.error, (argv, target)
        for age in (1, bound + 60):
            bad_row = {
                "pid": 1,
                "argv": argv,
                "socket_dir": f"{tmp_path}/gone-for-wrapper",
                "age_seconds": age,
                "identified_by": "comm",
                "socket_path": target.path,
                "socket_path_kind": target.kind,
                "socket_path_error": target.error,
                "start_ticks": None,
                "evidence": None,
                "evidence_error": target.error or "",
            }
            reap, reason = reaper.classify(bad_row, max_age_s=bound)
            assert reap is False and "unproven" in reason, (argv, age, reason)
    ok_multi = reaper.socket_target_from_argv(
        ["redis-server", f"unixsocket:{tmp_path}/my link/redis.socket"]
    )
    assert ok_multi.path == f"{tmp_path}/my link/redis.socket", ok_multi

    if not sys.platform.startswith("linux"):
        return
    root_fd, _ = reaper._open_root_handle("/proc/self/root")
    assert root_fd is not None
    try:
        real = tmp_path / "real"
        real.mkdir()
        dir_state, final_state, _, _ = reaper._walk_path_from_root(
            root_fd, str(real / "redis.socket")
        )
        assert (dir_state, final_state) == ("exists", "missing")
        dir_state, final_state, _, _ = reaper._walk_path_from_root(
            root_fd, str(tmp_path / "gone" / "redis.socket")
        )
        assert (dir_state, final_state) == ("missing", "not_checked")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        dir_state, final_state, _, reason = reaper._walk_path_from_root(
            root_fd, str(link / "redis.socket")
        )
        assert dir_state == "unprovable" or final_state == "unprovable", reason
        sock_link = real / "socklink"
        sock_link.symlink_to(real / "other")
        dir_state, final_state, _, reason = reaper._walk_path_from_root(root_fd, str(sock_link))
        assert final_state == "unprovable", reason
        dir_state, final_state, _, reason = reaper._walk_path_from_root(
            root_fd, "/proc/self/cwd/redis.socket"
        )
        assert dir_state == "unprovable" or final_state == "unprovable", reason
        live = real / "live.socket"
        server = _UnixSocketServer(live)
        try:
            dir_state, final_state, _, reason = reaper._walk_path_from_root(
                root_fd, str(live)
            )
            assert (dir_state, final_state) == ("exists", "present"), reason
            assert server.ping().startswith(b"+PONG")
        finally:
            server.close()
    finally:
        os.close(root_fd)

    if sys.platform.startswith("linux"):
        ok_root, _ = reaper._open_root_handle("/proc/self/root")
        assert ok_root is not None
        try:
            real = tmp_path / "perm_real"
            real.mkdir()
            notdir = tmp_path / "notdir"
            notdir.write_text("not a directory")
            dir_state, final_state, _, reason = reaper._walk_path_from_root(
                ok_root, str(notdir / "redis.socket")
            )
            assert dir_state == "unprovable" or final_state == "unprovable", reason

            real_open = reaper.os.open

            def _deny(name, *args, **kwargs):
                if name == "deny_me":
                    raise PermissionError(errno.EACCES, "denied")
                return real_open(name, *args, **kwargs)

            with monkeypatch.context() as m:
                m.setattr(reaper.os, "open", _deny)
                dir_state, final_state, _, reason = reaper._walk_path_from_root(
                    ok_root, f"{tmp_path}/deny_me/redis.socket"
                )
                assert dir_state == "unprovable" or final_state == "unprovable", reason
                dir_state, final_state, _, reason = reaper._walk_path_from_root(
                    ok_root, str(tmp_path / "deny_me")
                )
                assert dir_state == "exists" and final_state == "unprovable", reason
        finally:
            os.close(ok_root)

    # Real kernel view: local existing dir (aged) vs missing dir vs config-only.
    real = tmp_path / "real"
    sock = real / "redis.socket"
    ev, why = reaper._collect_view_evidence(os.getpid(), str(sock), "socket")
    assert ev is not None and ev.dir_state == "exists" and ev.final_state == "missing", why
    assert reaper.classify(
        _row_for(reaper, 1, sock, _age_bound_s(reaper) + 60, evidence=ev),
        max_age_s=_age_bound_s(reaper),
    )[0] is True
    gone_sock = tmp_path / "gone" / "redis.socket"
    ev, why = reaper._collect_view_evidence(os.getpid(), str(gone_sock), "socket")
    assert ev is not None and ev.dir_state == "missing", why
    assert reaper.classify(
        _row_for(reaper, 1, gone_sock, 1, dir_state="missing", evidence=ev),
        max_age_s=_age_bound_s(reaper),
    )[0] is True
    cfg = tmp_path / "gone" / "redis.config"
    ev, why = reaper._collect_view_evidence(os.getpid(), str(cfg), "config")
    assert ev is not None and ev.dir_state == "missing", why
    assert reaper.classify(
        _row_for(reaper, 1, cfg, _age_bound_s(reaper) + 60, kind="config", evidence=ev),
        max_age_s=_age_bound_s(reaper),
    )[0] is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_legitimate_same_view_reap_actions_use_descriptor_sink_selectively(
    reaper, tmp_path, monkeypatch, capsys
):
    """R2/T2: both legitimate reasons still select only proven local fixtures."""
    children = []
    try:
        gone_dir = tmp_path / "case_gone"
        aged_dir = tmp_path / "case_aged"
        peer_dir = tmp_path / "case_peer"
        for d in (aged_dir, peer_dir):
            d.mkdir()
        fixtures = {}
        for name, sock in (
            ("gone", gone_dir / "redis.socket"),
            ("aged", aged_dir / "redis.socket"),
            ("peer", peer_dir / "redis.socket"),
        ):
            case_dir = tmp_path / f"fixture_{name}"
            case_dir.mkdir()
            child = _spawn_redis_fixture(case_dir, str(sock))
            children.append(child)
            fixtures[name] = child
        real_listdir = os.listdir
        pids = [child.pid for child in children]
        monkeypatch.setattr(
            reaper.os,
            "listdir",
            lambda p: [str(pid) for pid in pids]
            if str(p) == "/proc"
            else real_listdir(p),
        )
        numeric = []
        signals = []
        fd_pid = {}
        fds = []
        real_open = reaper._open_process_descriptor

        def _open(pid):
            fd = real_open(pid)
            fd_pid[fd] = pid
            fds.append(fd)
            return fd

        monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: numeric.append((pid, sig)))
        monkeypatch.setattr(reaper, "_open_process_descriptor", _open)
        monkeypatch.setattr(
            reaper, "_send_signal_fd", lambda fd, sig: signals.append((fd_pid[fd], sig))
        )
        inventory = reaper._iter_proc_inventory()
        assert inventory is not None
        rows = {row["pid"]: row for row in inventory.rows}
        assert set(rows) == set(pids), sorted(rows)
        assert inventory.census == 3, inventory.census
        bound = _age_bound_s(reaper)

        capsys.readouterr()
        assert reaper.run(list(rows.values()), max_age_s=bound, apply=False) == 0
        out = capsys.readouterr().out
        assert re.search(rf"^REAP pid={fixtures['gone'].pid}\b", out, re.M), out
        assert re.search(rf"^KEEP pid={fixtures['aged'].pid}\b", out, re.M), out
        assert re.search(rf"^KEEP pid={fixtures['peer'].pid}\b", out, re.M), out
        assert signals == [] and numeric == [] and fds == []

        capsys.readouterr()
        assert reaper.run([rows[fixtures["gone"].pid]], max_age_s=bound, apply=True) == 0
        assert "applied: 1 candidate(s), 1 reaped" in capsys.readouterr().out
        assert signals == [(fixtures["gone"].pid, signal.SIGTERM)], signals
        assert reaper.run([rows[fixtures["aged"].pid]], max_age_s=0.0, apply=True) == 0
        assert "applied: 1 candidate(s), 1 reaped" in capsys.readouterr().out
        assert signals == [
            (fixtures["gone"].pid, signal.SIGTERM),
            (fixtures["aged"].pid, signal.SIGTERM),
        ], signals
        assert reaper.run([rows[fixtures["peer"].pid]], max_age_s=bound, apply=True) == 0
        assert "applied: 1 candidate(s), 0 reaped" in capsys.readouterr().out
        assert len(signals) == 2
        assert numeric == [], "descriptor action must never fall back to numeric kill"
        for fd in fds:
            with pytest.raises(OSError):
                os.fstat(fd)
        assert all(child.poll() is None for child in children)
    finally:
        for child in children:
            _stop_fixture(child)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_a_link_inserted_between_decision_and_action_blocks_delivery(
    reaper, tmp_path, monkeypatch, capsys
):
    """R3/T2: a component link appearing after classification stops action."""
    case_dir = tmp_path / "fixture_link"
    case_dir.mkdir()
    sock_dir = tmp_path / "case_link"
    sock_dir.mkdir()
    sock = sock_dir / "redis.socket"
    child = _spawn_redis_fixture(case_dir, str(sock))
    try:
        real_listdir = os.listdir
        monkeypatch.setattr(
            reaper.os,
            "listdir",
            lambda p: [str(child.pid)] if str(p) == "/proc" else real_listdir(p),
        )
        inventory = reaper._iter_proc_inventory()
        assert inventory is not None and len(inventory.rows) == 1
        row = inventory.rows[0]
        assert row["evidence"] is not None
        signals = []
        monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: signals.append((pid, sig)))
        monkeypatch.setattr(
            reaper, "_send_signal_fd", lambda fd, sig: signals.append((fd, sig))
        )
        sock.symlink_to(sock_dir / "other")
        capsys.readouterr()
        assert reaper.run([row], max_age_s=0.0, apply=True) == 0
        out = capsys.readouterr().out
        assert f"KEEP pid={child.pid}" in out and "1 candidate(s), 0 reaped" in out, out
        assert signals == [], "a link inserted before action must prevent delivery"
        assert child.poll() is None
    finally:
        _stop_fixture(child)


def test_action_revalidation_retains_changed_proof_or_failed_delivery(
    reaper, tmp_path, monkeypatch, capsys
):
    """R3/T2: every revalidation/delivery failure keeps the recipient inert."""
    monkeypatch.setattr(reaper, "_action_mechanism_error", lambda: None)
    numeric: list[tuple[int, int]] = []
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: numeric.append((pid, sig)))
    bound = _age_bound_s(reaper)
    path = tmp_path / "redis.socket"
    row = _row_for(reaper, 55, path, bound + 60)
    base_snapshot = _snapshot_for_row(reaper, row)
    cases = [
        ("changed generation", {"start_ticks": 99999}),
        ("missing generation", {"start_ticks": None, "argv": None}),
        ("missing redis identity", {"identity_source": None}),
        ("changed redis identity", {"identity_source": "argv[0]"}),
        ("age unmeasurable at action", {"age_seconds": None}),
        ("age below bound at action", {"age_seconds": 0.0}),
        (
            "pid mapping unverifiable at action",
            {
                "evidence": None,
                "evidence_error": "proc filesystem and caller PID mapping is ambiguous or unreadable",
            },
        ),
        ("changed argv", {"argv": ("redis-server", "unixsocket:/tmp/other.socket")}),
        (
            "changed socket path basename",
            {"socket_path": str(path.parent / "other.socket")},
        ),
        (
            "changed root mount id",
            {"evidence": _view_evidence(reaper, path, root_peer=(100, 200, 9))},
        ),
        (
            "changed component walk",
            {"evidence": _view_evidence(reaper, path, walk=("dir:/:1:99",))},
        ),
        (
            "newly inserted link",
            {
                "evidence": None,
                "evidence_error": "final component 'redis.socket' is a symlink or magic link",
            },
        ),
    ]
    for label, overrides in cases:
        snapshot = base_snapshot._replace(**overrides)
        signals = []
        fd_pid = {}
        fds = []

        def _open(pid, fd_pid=fd_pid, fds=fds):
            fd = os.open(os.devnull, os.O_RDONLY)
            fd_pid[fd] = pid
            fds.append(fd)
            return fd

        def _send(fd, sig, signals=signals, fd_pid=fd_pid):
            signals.append((fd_pid[fd], sig))

        with monkeypatch.context() as m:
            m.setattr(reaper, "_probe_current_process", lambda _pid, s=snapshot: s)
            m.setattr(reaper, "_open_process_descriptor", _open)
            m.setattr(reaper, "_send_signal_fd", _send)
            capsys.readouterr()
            assert reaper.run([row], max_age_s=bound, apply=True) == 0, label
            out = capsys.readouterr().out
            assert "KEEP pid=55" in out and "1 candidate(s), 0 reaped" in out, (label, out)
            assert signals == [], (label, signals)
            assert numeric == [], (label, numeric)
            for fd in fds:
                with pytest.raises(OSError):
                    os.fstat(fd)

    # Candidate disappeared before the descriptor could be opened: kept.
    with monkeypatch.context() as m:
        m.setattr(
            reaper,
            "_open_process_descriptor",
            lambda _pid: (_ for _ in ()).throw(OSError(errno.ESRCH, "gone")),
        )
        m.setattr(reaper, "_send_signal_fd", lambda fd, sig: (_ for _ in ()).throw(AssertionError()))
        capsys.readouterr()
        assert reaper.run([row], max_age_s=bound, apply=True) == 0
        out = capsys.readouterr().out
        assert "KEEP pid=55" in out and "1 candidate(s), 0 reaped" in out, out
        assert numeric == []

    # Unsupported descriptor mechanism and failed delivery: nonzero, 0 reaped.
    for label, excuse in (("descriptor unsupported", errno.ENOSYS), ("signal denied", errno.EPERM)):
        fds = []
        deliveries = []

        def _open(pid, fds=fds):
            fd = os.open(os.devnull, os.O_RDONLY)
            fds.append(fd)
            return fd

        def _raise_descriptor(_pid, code=excuse):
            raise OSError(code, "unsupported")

        def _raise_delivery(_fd, _sig, code=excuse, deliveries=deliveries):
            deliveries.append(code)
            raise OSError(code, "denied")

        with monkeypatch.context() as m:
            m.setattr(reaper, "_probe_current_process", lambda _pid: base_snapshot)
            m.setattr(reaper, "_open_process_descriptor", _open)
            m.setattr(reaper, "_send_signal_fd", _raise_delivery)
            if label == "descriptor unsupported":
                m.setattr(reaper, "_open_process_descriptor", _raise_descriptor)
            capsys.readouterr()
            assert reaper.run([row], max_age_s=bound, apply=True) == 1, label
            out = capsys.readouterr().out
            assert "1 candidate(s), 0 reaped" in out, (label, out)
            assert numeric == [], (label, numeric)
            if label == "descriptor unsupported":
                assert deliveries == [], deliveries
            else:
                assert deliveries == [excuse], deliveries
            for fd in fds:
                with pytest.raises(OSError):
                    os.fstat(fd)

    # Success path releases the descriptor too.
    signals = []
    fds = []

    def _open(pid):
        fd = os.open(os.devnull, os.O_RDONLY)
        fds.append(fd)
        return fd

    with monkeypatch.context() as m:
        m.setattr(reaper, "_probe_current_process", lambda _pid: base_snapshot)
        m.setattr(reaper, "_open_process_descriptor", _open)
        m.setattr(reaper, "_send_signal_fd", lambda fd, sig: signals.append(sig))
        capsys.readouterr()
        assert reaper.run([row], max_age_s=bound, apply=True) == 0
        assert "applied: 1 candidate(s), 1 reaped" in capsys.readouterr().out
    assert signals == [signal.SIGTERM]
    assert numeric == []
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_fixture_and_platform_limitations_refuse_untrusted_or_unavailable_apply(
    reaper, tmp_path, monkeypatch, capsys
):
    """R4/T3: fixture input, unverified rows and missing mechanisms cannot act."""
    inventory = tmp_path / "proc.json"
    gone_dir = tmp_path / "gone"
    inventory.write_text(
        json.dumps(
            [
                {
                    "pid": 8,
                    "socket_dir": str(gone_dir),
                    "age_seconds": 60,
                    "evidence": {"root": [1, 2, 3]},
                }
            ]
        )
    )
    signals = []
    monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(
        reaper, "_send_signal_fd", lambda fd, sig: signals.append((fd, sig))
    )
    monkeypatch.setattr(
        reaper,
        "_open_process_descriptor",
        lambda _pid: (_ for _ in ()).throw(AssertionError("no descriptor may be opened")),
    )
    assert reaper.main(["--proc-json", str(inventory), "--apply"]) == 2
    assert signals == []
    assert "cannot authorize --apply" in capsys.readouterr().err
    assert reaper.run([{}], max_age_s=60.0, apply=True, require_evidence=False) == 2

    # An unverified live row is counted and kept, never acted on.
    path = tmp_path / "redis.socket"
    row = _row_for(reaper, 3, path, _age_bound_s(reaper) + 60)
    row["evidence"] = None
    row["evidence_error"] = "non-/proc inventory carries no kernel view proof"
    with monkeypatch.context() as m:
        m.setattr(reaper, "_action_mechanism_error", lambda: None)
        capsys.readouterr()
        assert reaper.run([row], max_age_s=_age_bound_s(reaper), apply=True) == 0
        out = capsys.readouterr().out
        assert "KEEP pid=3" in out and "1 candidate(s), 0 reaped" in out
        assert signals == []

    # Missing proc/evidence metadata is itself a platform limitation for apply.
    eligible = _row_for(reaper, 3, path, _age_bound_s(reaper) + 60)
    with monkeypatch.context() as m:
        m.setattr(reaper, "_pid_mapping_ok", lambda: False)
        mechanism_error = reaper._action_mechanism_error() or ""
        if sys.platform.startswith("linux"):
            assert "PID mapping" in mechanism_error
        else:
            assert "Linux-only" in mechanism_error
        capsys.readouterr()
        assert reaper.run([eligible], max_age_s=_age_bound_s(reaper), apply=True) == 1
        captured = capsys.readouterr()
        assert "apply mechanism unavailable" in captured.err
        assert "KEEP pid=3" in captured.out and "0 reaped" in captured.out
        assert signals == []

    # A platform without a usable live action mechanism reports it and exits nonzero
    # even for an otherwise proven, eligible row.
    with monkeypatch.context() as m:
        m.setattr(reaper, "_action_mechanism_error", lambda: "simulated unsupported platform")
        capsys.readouterr()
        assert reaper.run([eligible], max_age_s=_age_bound_s(reaper), apply=True) == 1
        captured = capsys.readouterr()
        assert "apply mechanism unavailable" in captured.err
        assert "KEEP pid=3" in captured.out and "0 reaped" in captured.out
        assert signals == []
        assert reaper.run([], max_age_s=_age_bound_s(reaper), apply=True) == 1


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_cli_apply_reaps_only_proven_local_fixture_with_inert_sink(
    reaper, tmp_path, monkeypatch, capsys
):
    """R2/R3: main(--apply) wires inventory -> decision -> intercepted delivery."""
    children = []
    try:
        gone_sock = tmp_path / "cli_gone" / "redis.socket"
        peer_dir = tmp_path / "cli_peer"
        peer_dir.mkdir()
        fixtures = {}
        for name, sock in (("gone", gone_sock), ("peer", peer_dir / "redis.socket")):
            case_dir = tmp_path / f"cli_fixture_{name}"
            case_dir.mkdir()
            child = _spawn_redis_fixture(case_dir, str(sock))
            children.append(child)
            fixtures[name] = child
        pids = [child.pid for child in children]
        real_listdir = os.listdir
        monkeypatch.setattr(
            reaper.os,
            "listdir",
            lambda p: [str(pid) for pid in pids] if str(p) == "/proc" else real_listdir(p),
        )
        numeric = []
        signals = []
        fds = []
        fd_pid = {}
        real_open = reaper._open_process_descriptor

        def _open(pid):
            fd = real_open(pid)
            fd_pid[fd] = pid
            fds.append(fd)
            return fd

        monkeypatch.setattr(reaper.os, "kill", lambda pid, sig: numeric.append((pid, sig)))
        monkeypatch.setattr(reaper, "_open_process_descriptor", _open)
        monkeypatch.setattr(
            reaper, "_send_signal_fd", lambda fd, sig: signals.append((fd_pid[fd], sig))
        )
        capsys.readouterr()
        assert reaper.main(["--apply"]) == 0
        out = capsys.readouterr().out
        assert signals == [(fixtures["gone"].pid, signal.SIGTERM)], signals
        assert numeric == [], "CLI apply must not fall back to numeric kill"
        assert f"REAP pid={fixtures['gone'].pid}" in out, out
        assert f"KEEP pid={fixtures['peer'].pid}" in out, out
        assert "applied: 2 candidate(s), 1 reaped" in out, out
        for fd in fds:
            with pytest.raises(OSError):
                os.fstat(fd)
        assert all(child.poll() is None for child in children)
    finally:
        for child in children:
            _stop_fixture(child)


# ── the workflow shape: the blind, host-global reap must not come back ──────


def test_no_ci_step_reaps_embedded_redis_by_process_name():
    """NON-VACUOUS: this reds on the pre-fix workflow.

    `pkill -f "redis-server unixsocket"` cannot distinguish a leaked server
    from a concurrent leg's live one — that indistinguishability IS #3653. It is
    scanned across EVERY workflow, because the same step was parity-ported
    (`post-merge-validation.yml`, #1439) and a fix to one copy alone would leave
    the other killing peers.
    """
    offenders: list[str] = []
    for path in _workflow_files():
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if re.search(r"pkill\b.*redis-server", line):
                offenders.append(f"{path.name}:{i}")
    assert offenders == [], (
        'the host-global `pkill -f "redis-server unixsocket"` reaps a concurrent '
        "leg's live instance (#3653); use .github/scripts/reap-redislite-orphans.py: "
        + ", ".join(offenders)
    )


def test_every_cleaning_job_invokes_the_scoped_reaper():
    """Every workflow that reaps redislite litter must call the scoped tool."""
    for name in ("python-ci.yml", "post-merge-validation.yml"):
        text = (REPO_ROOT / ".github" / "workflows" / name).read_text()
        assert "reap-redislite-orphans.py --apply" in text, (
            f"{name} no longer reclaims redislite litter at all — the #1005 "
            "accumulation guard is gone with the blind pkill"
        )


#: The population the age proof quantifies over, in the two halves the shipped
#: diff states it in: the WIDE set ("jobs that can OWN one") and the part of it a
#: call site cannot see (every job that opts into the URI-less embedded lane).
#: Read off `reap-redislite-orphans.py:104-112`.
_POPULATION_PROSE = ("can OWN one", "URI-less embedded lane")

#: The narrowed reading the call-site comments carried before this pin existed —
#: "the jobs that run it", i.e. the five callers, which round 2 of #10327's own
#: review rejected: this tool enumerates the HOST's process table, so it can meet
#: a server belonging to a job that never installs it.
_NARROW_POPULATION_PROSE = "jobs that run it"


def _reaper_call_site_comments() -> list[tuple[str, str]]:
    """`(where, comment block)` for every step that actually RUNS the reaper.

    The block is the contiguous comment run immediately above the step's `run:`
    key (one non-comment line back, because `run: |` sits between them). It is
    anchored on the INVOCATION, not on a step name or a heading: a heading scan
    goes vacuous the moment the heading is reworded — the very failure this pin
    exists to catch one line over.
    """
    sites: list[tuple[str, str]] = []
    for path in _workflow_files():
        lines = path.read_text().splitlines()
        for i, line in enumerate(lines):
            if "reap-redislite-orphans.py --apply" not in line:
                continue
            if line.lstrip().startswith("#"):  # prose ABOUT the call, not the call
                continue
            block: list[str] = []
            j = i - 1
            if j >= 0 and not lines[j].lstrip().startswith("#"):
                j -= 1  # step over the `run:` key
            while j >= 0 and lines[j].lstrip().startswith("#"):
                block.append(lines[j])
                j -= 1
            sites.append((f"{path.name}:{i + 1}", "\n".join(reversed(block))))
    return sites


def test_every_reaper_call_site_states_the_real_population():
    """NON-VACUOUS: this reds on all five comments the pre-fix diff shipped.

    The module says the opposite of "the jobs that run it" in two places
    (`reap-redislite-orphans.py:44-45`, `:104-105`), and `ci.yml`'s `flip-gate`
    comment gets it right — so a tree that says both ships two contradictory
    statements of one fact, and the prose ones sit on the DISPROVED side. It is
    not cosmetic: a maintainer recomputing the arm from the shipped comment
    derives it over the five callers, which happens to yield the same 90 today
    only because `python-ci.yml::test` is in both sets — while omitting
    `evals-on-demand.yml::evals` (90) and `ci.yml::flip-gate` (30), the jobs this
    PR's widening exists for. The next job to move would then derive a false arm
    from a green tree (#10327 review, ISSUE 1 — raised at `32b56f99e` and again
    at `0bc5529c3`, and dropped by a fixer lane that read the head as clean).
    """
    sites = _reaper_call_site_comments()
    assert len(sites) >= 5, (
        "the call-site scan found fewer steps than the five that run the reaper "
        f"({[where for where, _ in sites]}) — a scan that reads nothing would "
        "pass over the comments it exists to check, so fail instead"
    )
    narrow = [where for where, block in sites if _NARROW_POPULATION_PROSE in block]
    thin = [
        where for where, block in sites if not all(marker in block for marker in _POPULATION_PROSE)
    ]
    assert narrow == [], (
        'a call-site comment still names "the jobs that run it", the population '
        "round 2 of #10327's review rejected (the reaper reads the HOST's process "
        "table, so a job that never installs it can own a server):\n  " + "\n  ".join(narrow)
    )
    assert thin == [], (
        "a call-site comment does not state the population the age proof quantifies "
        'over — every one must name a job that "can OWN one" and the URI-less '
        "embedded opt-in that widens it past the call sites "
        "(`reap-redislite-orphans.py:104-112`):\n  " + "\n  ".join(thin)
    )


#: the three logical lines of the tempdir cleanup that follows the scoped reaper
_CLEANUP_MARKERS = ("gettempdir())", "-mmin +30", 'echo "tempdir cleaned"')


def _cleanup_runs(text):
    """Every maximal run of consecutive tempdir-cleanup lines in `text`."""
    runs, cur = [], []
    for line in text.splitlines():
        if any(m in line for m in _CLEANUP_MARKERS) and not line.lstrip().startswith("#"):
            cur.append(line.strip())
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return runs


def test_no_ci_step_duplicates_its_tempdir_cleanup():
    """The tempdir trio is ONE cleanup; a second copy is a mechanical artifact.

    NON-VACUOUS: this reds on the pre-fix tree, naming all five steps that carried
    the trio twice — `python-ci.yml` x4 and `post-merge-validation.yml` x1. That is
    the shape `0e32f415c` produced by inserting the scoped-reaper lines ABOVE the
    existing cleanup instead of replacing it: the commands are idempotent, so
    nothing fails, but the duplicate reads as intentional to the next editor and
    the step's body then claims two cleanups it does not need (#10254 round-13
    note). The invariant is per STEP, which is why it is asserted over runs of
    consecutive cleanup lines rather than over the file's total count.
    """
    offenders: list[str] = []
    for path in _workflow_files():
        for run in _cleanup_runs(path.read_text()):
            if len(run) != 3:
                offenders.append(
                    f"{path.name}: {len(run)} cleanup lines starting at {run[0][:52]!r}"
                )
    assert offenders == [], (
        "the tempdir cleanup is emitted more than once in a single step — the trio "
        '(`TMPD=…`, `find … -mmin +30`, `echo "tempdir cleaned"`) is one cleanup, '
        "and a second copy is a mechanical-edit artifact that reads as intentional:\n  "
        + "\n  ".join(offenders)
    )


@pytest.mark.parametrize("leg", EMBEDDED_LEGS)
def test_every_embedded_leg_invokes_the_scoped_reaper(leg):
    """Each of the four cleaning legs must call the scoped tool, not nothing."""
    text = PYTHON_CI.read_text()
    start = text.index(f"\n  {leg}:\n")
    # The next top-level job key, or end of file.
    nxt = re.search(r"\n  [A-Za-z0-9_-]+:\n", text[start + 1 :])
    block = text[start : start + 1 + nxt.start()] if nxt else text[start:]
    assert "reap-redislite-orphans.py" in block, (
        f"{leg} no longer reclaims redislite litter at all — the #1005 "
        "accumulation guard is gone with the blind pkill"
    )
