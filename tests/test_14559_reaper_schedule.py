"""#14559 — the empty-test-graph reaper has a SCHEDULE, and the schedule is bounded.

The tool (`tools/reap_empty_test_graphs.py`) already refuses correctly; what the
issue asked for is something that runs it unattended. The failure modes that
matter are therefore all about the DRIVER, one level up from the tool:

1. **It must never widen a gate.** A schedule is where a `--test-org` "just for
   the noisy ones" gets added, and the tool's docstring says that widener must
   never exist. The scheduled invocations are asserted to pass NO such flag.
2. **An empty credential must not read as a clean sweep.** With no
   `TORTOISE_DB_URI` the tool falls back to an EMBEDDED database, which on a
   fresh runner answers `list_graphs() == []` — "0 graphs, nothing to reap,
   exit 0". The guard step is executed here with each credential missing in
   turn, so that shape is a RED run, not a silent one (#2140's deaf monitor).
3. **A dead sweep must not look green.** The verdict step is executed against
   fixtures for every arm that has to fail: a plan that refused, a target that
   answered with 0 graphs, deletions that did not take, an unreadable emptiness
   read, and a count above the stated band.
4. **It must not run on a PR or a push.** This job MUTATES production data; as a
   check-run it would red `main` or an unrelated PR — the same rule the sibling
   monitors record (`test_consent_key_check`).

Everything here runs offline: the scripts are executed as shell, never against a
database, and the JSON fixtures are the tool's own report shape.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "test-graph-reaper.yml"
TOOL = ROOT / "tools" / "reap_empty_test_graphs.py"


def _doc() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> dict[str, dict]:
    return {s.get("name", s.get("uses", "?")): s for s in _doc()["jobs"]["reap"]["steps"]}


def _run_scripts() -> list[str]:
    return [s["run"] for s in _doc()["jobs"]["reap"]["steps"] if "run" in s]


def _script(prefix: str) -> str:
    for name, step in _steps().items():
        if "run" in step and name.startswith(prefix):
            return step["run"]
    raise AssertionError(f"no run step starting with {prefix!r}; have {sorted(_steps())}")


def _bash(script: str, *, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("TORTOISE_", "SUPABASE_", "REAPER_", "GH_", "PLAN_",
                                 "EXECUTE_", "VERIFY_"))}
    base["PATH"] = os.environ.get("PATH", "")
    merged = {**base, **env}
    return subprocess.run(["bash", "-c", script], cwd=str(cwd), env=merged,
                          capture_output=True, text=True, timeout=120)


# ── 1. the schedule's SHAPE ──────────────────────────────────────────────────

class TestScheduleShape:
    def test_the_workflow_exists_and_is_the_one_the_tool_points_at(self):
        assert WORKFLOW.is_file(), "the schedule #14559 asked for is missing"
        # The tool's own docstring names the driver, so a rename cannot silently
        # orphan the reference.
        assert "test-graph-reaper.yml" in TOOL.read_text(encoding="utf-8")

    def test_scopes_are_exactly_checkout_plus_issue_write(self):
        """An EQUALITY, not a presence check: an added `contents: write` is a real
        widening of what an unattended job may do to the repo (#14559's
        reviewers should see it)."""
        assert _doc()["permissions"] == {"contents": "read", "issues": "write"}

    def test_triggers_are_schedule_and_dispatch_only(self):
        """⛔ This job DELETES graphs in production. As a `push`/`pull_request`
        check-run it would red `main` or an unrelated PR for a condition no merge
        caused — and it would run against prod from PR branches."""
        triggers = _doc()[True]  # `on:` parses as the boolean True under YAML 1.1
        assert set(triggers) == {"schedule", "workflow_dispatch"}, sorted(map(str, triggers))

    def test_the_cadence_is_30_minutes(self):
        """The stated cadence is the leak's own arithmetic: a measured burst banks
        ~1.2 graphs/min, so 30 min bounds a run's batch at ~36 graphs ≈ 53 MB —
        ~5.5x under the 200-graph / 292 MB band this workflow enforces — while
        hourly would bank ~70 graphs ≈ 100 MB against a 1 GB instance that
        already carried 138. #15851 halved the original 15-minute tick because
        the extra ~26 MB of headroom (18 graphs x 1.46 MB, measured by DELETE —
        the same figure `.github/workflows/test-graph-reaper.yml`'s own cron comment
        records) cost a hosted-runner wake every quarter
        hour; the 30-minute value is the deliberate midpoint, not the cheapest
        tick."""
        triggers = _doc()[True]
        assert triggers["schedule"] == [{"cron": "*/30 * * * *"}]

    def test_a_tick_is_never_cancelled(self):
        """A cancelled tick reports nothing while having deleted something, and the
        next run's `used_memory` delta would silently absorb it."""
        assert _doc()["concurrency"] == {
            "group": "test-graph-reaper", "cancel-in-progress": False}

    def test_the_band_is_a_single_stated_number(self):
        env = _doc()["jobs"]["reap"]["env"]
        assert env["REAPER_TOTAL_BAND"] == "${{ vars.REAPER_TOTAL_BAND || '200' }}"
        # The band's derivation must travel with it, or the next reader raises it
        # to silence a finding.
        header = WORKFLOW.read_text(encoding="utf-8")
        assert "1.46 MB" in header and "292 MB" in header

    # The contexts GitHub permits in `jobs.<job_id>.env` — actionlint's own list,
    # quoted from a live failure: "context \"runner\" is not allowed here.
    # available contexts are \"github\", \"inputs\", \"matrix\", \"needs\",
    # \"secrets\", \"strategy\", \"vars\"" (plus `env`, which the docs allow).
    JOB_ENV_CONTEXTS = frozenset(
        {"github", "env", "vars", "inputs", "matrix", "needs", "secrets", "strategy"})

    def test_job_level_env_uses_only_contexts_that_are_legal_there(self):
        """⛔ `runner` is NOT one of them (actions/runner#2204).

        `REAPER_WORKDIR: ${{ runner.temp }}` in a job-level `env:` block does not
        fall back to an empty string — the expression is refused when the run is
        SET UP, so every tick dies before the plan pass and the feature never runs
        at all. Measured red on PR #14565 (actionlint 1.7.12, `workflow-lint`):
        ".github/workflows/test-graph-reaper.yml:152:27: context \"runner\" is not
        allowed here". This grades the WHOLE block, so the next such line is caught
        before it ships rather than on the first scheduled tick.
        """
        for key, value in _doc()["jobs"]["reap"]["env"].items():
            for expr in re.findall(r"\$\{\{(.*?)\}\}", str(value), re.S):
                for ctx in re.findall(r"\b([a-z_][a-z0-9_]*)\s*\.", expr):
                    assert ctx in self.JOB_ENV_CONTEXTS, (
                        f"{key}: `{ctx}.` is not an allowed context in a job-level "
                        f"`env:` block — the run is refused at setup ({value})")

    def test_the_report_directory_seam_is_populated_where_its_value_exists(self):
        """The seam must still be ONE directory the artifact step names, set from
        `RUNNER_TEMP` (a real environment variable on every step) and inherited by
        every consumer — not repeated per step, and never left to a bare `/tmp`."""
        job = _doc()["jobs"]["reap"]
        assert "REAPER_WORKDIR" not in job["env"], (
            "REAPER_WORKDIR is back in the job-level env: — `runner` is not a legal "
            "context there, so the schedule would die at setup")
        steps = job["steps"]
        names = [s.get("name", s.get("uses", "?")) for s in steps]
        populated = [i for i, s in enumerate(steps)
                     if "REAPER_WORKDIR=$RUNNER_TEMP" in str(s.get("run", ""))
                     and "GITHUB_ENV" in str(s.get("run", ""))]
        assert len(populated) == 1, names
        # Every step that READS the seam must come after the step that sets it.
        for reader, needle in {
                "Plan (dry run": "$REAPER_WORKDIR",
                "Execute (": "$REAPER_WORKDIR",
                "Verify (": "$REAPER_WORKDIR",
                "Verdict ": "REAPER_WORKDIR",
        }.items():
            at = next(i for i, n in enumerate(names) if n.startswith(reader))
            assert at > populated[0], (reader, at, populated[0], names)
            assert needle in str(steps[at].get("run", "")), (reader, needle)

    def test_an_unset_report_directory_fails_closed(self, tmp_path):
        """The seam step's guard, EXECUTED in both directions.

        Without it an unset `RUNNER_TEMP` writes `/reaper-plan.json` at the root of
        the runner's filesystem, where nothing uploads it — so the durable record
        vanishes and `if-no-files-found: warn` keeps the run green. No other test
        executed this body, so deleting the guard reddened nothing (#14565 review).
        """
        script = _script("Report directory")
        gh_env = tmp_path / "github_env"
        unset = _bash(script, env={"RUNNER_TEMP": "", "GITHUB_ENV": str(gh_env)},
                      cwd=tmp_path)
        assert unset.returncode != 0, "an unset report directory read as a clean run"
        assert "RUNNER_TEMP is unset" in unset.stdout
        assert not gh_env.exists(), "the seam was populated from an empty RUNNER_TEMP"

        work = tmp_path / "runner"
        work.mkdir()
        setdir = _bash(script, env={"RUNNER_TEMP": str(work), "GITHUB_ENV": str(gh_env)},
                       cwd=tmp_path)
        assert setdir.returncode == 0, setdir.stdout + setdir.stderr
        assert gh_env.read_text().strip() == f"REAPER_WORKDIR={work}"


# ── 2. the schedule must not widen a gate ────────────────────────────────────

class TestNoWidener:
    def test_no_scheduled_invocation_names_an_org(self):
        """`--test-org` is the tool's explicit-naming escape; in a schema it would
        be the "any org" flag the docstring says must never exist."""
        for script in _run_scripts():
            assert "--test-org" not in script, script

    def test_no_force_or_yes_flag_appears(self):
        for script in _run_scripts():
            for flag in ("--force", "--yes", "--all", "--no-verify"):
                assert flag not in script, (flag, script)

    def test_the_plan_pass_is_a_dry_run_and_precedes_the_execute_pass(self):
        names = list(_steps())
        plan_at = names.index("Plan (dry run — the retained rehearsal)")
        execute_at = names.index("Execute (GRAPH.DELETE on the reapable set only)")
        assert plan_at < execute_at
        plan = _steps()["Plan (dry run — the retained rehearsal)"]["run"]
        assert "--execute" not in plan, "the plan pass must not delete"
        execute = _steps()["Execute (GRAPH.DELETE on the reapable set only)"]["run"]
        assert "--execute" in execute
        # And the execute pass only runs when the plan produced a report.
        assert "steps.plan.outputs.rc == '0'" in (
            _steps()["Execute (GRAPH.DELETE on the reapable set only)"].get("if", ""))

    def test_a_verify_pass_follows_the_sweep(self):
        """The retained dry-run report per run (#14559 acceptance) is the PLAN
        artifact; the verify pass is what proves the deletions took."""
        steps = _steps()
        verify = steps["Verify (post-run dry run — the sweep's invariant)"]
        assert "--execute" not in verify["run"]
        assert "steps.plan.outputs.rc == '0'" in verify.get("if", "")

    def test_the_reports_are_uploaded_with_a_retention_window(self):
        upload = [s for s in _doc()["jobs"]["reap"]["steps"]
                  if str(s.get("uses", "")).startswith("actions/upload-artifact")]
        assert len(upload) == 1
        # #15851: 7 days, not 90 — a */30 cron yielding three JSON reports per
        # run was ~4,300 artifacts of pure billing at the repo default. The
        # window is NOT the durability path: anything a human must act on is
        # filed as an issue by the verdict step.
        assert upload[0]["with"]["retention-days"] == 7
        assert "reaper-plan.json" in upload[0]["with"]["path"]
        # ⛔ `warn` here is a fail-OPEN: the artifact IS the durable record, so a run
        # that uploaded NOTHING must not stay green.
        assert upload[0]["with"]["if-no-files-found"] == "error", (
            "an upload that finds no reports is a red run, not a warning")
        # ...and it must read the ONE seam the steps populate, never a second
        # spelling of it: a re-pointed REAPER_WORKDIR would leave the record where
        # nothing uploads it, and the run would still be green.
        assert "runner.temp" not in upload[0]["with"]["path"], (
            "the artifact path hard-codes runner.temp instead of the seam")
        assert "env.REAPER_WORKDIR" in upload[0]["with"]["path"]

    def test_secrets_are_bound_in_env_never_interpolated_into_a_run_body(self):
        """#4361: `${{ secrets.X }}` in a `run:` body is substituted into the shell
        SOURCE before bash parses it, so the value is code, not data."""
        for script in _run_scripts():
            assert "${{ secrets." not in script
            assert "${{ vars." not in script


# ── 3. the credential guard (fail-closed) ────────────────────────────────────

CREDS = {
    "TORTOISE_DB_URI": "rediss://tortoise:s3cr3t-9f@falkordb.example:6379/tortoise",
    "SUPABASE_URL": "https://project.supabase.co",
    "SUPABASE_SERVICE_KEY": "service-role-key",
    "REAPER_EXECUTE": "true",
    "REAPER_TOTAL_BAND": "200",
}

#: The password from the URI above, spelled so a leak is unmistakable. It is
#: asserted ABSENT from the guard's output as a literal: a shape-based check
#: (`"pw" not in out.replace("pw@", "")`) is vacuous — it strips exactly the
#: occurrence it is looking for, and stayed green when the URI was printed whole.
SECRET_PASSWORD = "s3cr3t-9f"


class TestCredentialGuard:
    def _guard(self, tmp_path, **overrides):
        env = {**CREDS, **overrides}
        return _bash(_script("Guard the target"), env=env, cwd=tmp_path)

    def test_a_complete_target_passes_and_prints_the_host_not_the_credential(
            self, tmp_path):
        done = self._guard(tmp_path)
        assert done.returncode == 0, done.stderr
        assert "rediss://falkordb.example" in done.stdout
        assert SECRET_PASSWORD not in done.stdout
        assert SECRET_PASSWORD not in done.stderr

    @pytest.mark.parametrize("missing", ["TORTOISE_DB_URI", "SUPABASE_URL",
                                         "SUPABASE_SERVICE_KEY"])
    def test_a_missing_credential_is_a_red_run(self, tmp_path, missing):
        """⛔ THE FAIL-OPEN THIS EXISTS FOR: with no `TORTOISE_DB_URI` the tool
        falls back to an EMBEDDED database, and a fresh runner's empty local store
        reports `0 graphs, nothing to reap, exit 0` — a green sweep of a database
        that is not production."""
        done = self._guard(tmp_path, **{missing: ""})
        assert done.returncode != 0
        assert "::error::" in done.stdout
        if missing == "TORTOISE_DB_URI":
            assert "EMBEDDED" in done.stdout

    def test_a_non_falkordb_scheme_is_refused(self, tmp_path):
        done = self._guard(tmp_path, TORTOISE_DB_URI="sqlite:///tmp/x.db")
        assert done.returncode != 0
        assert "not a FalkorDB server URI" in done.stdout


# ── 4. the verdict (a dead sweep must not look green) ────────────────────────

#: The reserved control-plane names as the tool sees them: one literal from
#: `RESERVED_GRAPH_NAMES` and two `registry_*` prefixes (the predicate is
#: `name in RESERVED_GRAPH_NAMES or name.startswith("registry_")`).
RESERVED_GRAPH_FIXTURES = ("tortoise", "registry_control_plane", "registry_ops")

def _plan(reapable: int = 1, total: int | None = None, unresolved: int = 0,
          unreadable: int = 0, reserved: int = 0) -> dict:
    """The tool's own `build_report` shape, including the `reserved` flag the row
    carries (`build_report` stamps it from the SAME predicate `classify_graph`
    refuses on). A reserved graph buckets `refused-unresolved` like an orphan, so
    the flag — not the bucket — is what a consumer can discriminate on."""
    graphs = []
    for i in range(reapable):
        graphs.append({"graph": f"org_a{i}", "bucket": "reapable", "org_id": f"a{i}",
                       "org_name": f"agent-{i}", "gid": None, "node_count": 0,
                       "reserved": False})
    for i in range(unresolved):
        graphs.append({"graph": f"orphan{i}", "bucket": "refused-unresolved",
                       "org_id": None, "org_name": None, "gid": None,
                       "node_count": None, "reserved": False})
    for name in RESERVED_GRAPH_FIXTURES[:reserved]:
        graphs.append({"graph": name, "bucket": "refused-unresolved",
                       "org_id": None, "org_name": None, "gid": None,
                       "node_count": None, "reserved": True})
    for i in range(unreadable):
        graphs.append({"graph": f"org_u{i}", "bucket": "refused-unreadable",
                       "org_id": f"u{i}", "org_name": f"e2e-{i}", "gid": None,
                       "node_count": None, "reserved": False})
    counts: dict[str, int] = {}
    for g in graphs:
        counts[g["bucket"]] = counts.get(g["bucket"], 0) + 1
    return {"graphs": graphs,
            "counts": counts,
            "total": len(graphs) if total is None else total}


def _execute(deleted: int, failed: int = 0, freed: int | None = 3_000_000) -> dict:
    outcome = [{"graph": f"org_a{i}", "org_id": f"a{i}", "deleted": True,
                "error": None} for i in range(deleted)]
    outcome += [{"graph": f"org_b{i}", "org_id": f"b{i}", "deleted": False,
                 "error": "GRAPH.DELETE failed"}
                for i in range(failed)]
    return {"report": {}, "outcome": outcome, "failed": failed,
            "memory": {"used_before": None if freed is None else 800_000_000,
                       "used_after": None if freed is None else 800_000_000 - freed,
                       "bytes_freed": freed}}


def _verdict(tmp_path, *, plan, verify, execute=None, plan_rc=0, verify_rc=0,
             execute_rc="0", band=200):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    if plan is not None:
        (work / "reaper-plan.json").write_text(json.dumps(plan))
    if verify is not None:
        (work / "reaper-verify.json").write_text(json.dumps(verify))
    if execute is not None:
        (work / "reaper-execute.json").write_text(json.dumps(execute))
    summary = work / "summary.md"
    done = _bash(_script("Verdict"), env={
        "REAPER_WORKDIR": str(work),
        "PLAN_RC": str(plan_rc),
        "VERIFY_RC": str(verify_rc),
        "EXECUTE_RC": execute_rc,
        "REAPER_TOTAL_BAND": str(band),
        "GITHUB_STEP_SUMMARY": str(summary),
    }, cwd=tmp_path)
    record = json.loads((work / "reaper-verdict.json").read_text())
    return done, record, (summary.read_text() if summary.exists() else "")


class TestVerdict:
    def test_a_converged_sweep_is_green_and_records_the_numbers(self, tmp_path):
        done, record, summary = _verdict(
            tmp_path, plan=_plan(reapable=2), verify=_plan(reapable=0),
            execute=_execute(deleted=2))
        assert done.returncode == 0, done.stdout + done.stderr
        assert record["verdict"] == "green"
        assert record["deleted"] == 2
        assert record["bytes_freed"] == 3_000_000
        # The MB figure is freed, which is the only reading the delete-measured
        # cost is honest about.
        assert "used_memory freed: 2.9 MB" in summary

    # ⛔ `freed` is a CLAIM, and `used_memory` is an INSTANCE-WIDE reading: at the
    # steady state the delta is concurrent tenant churn, and a busy window makes
    # it NEGATIVE. Claiming a reclaim the sweep did not perform is a false PASS in
    # the durable ledger — the only place a human reads this — so the label is
    # graded here rather than trusted.
    def test_a_zero_deletion_tick_never_claims_a_reclaim(self, tmp_path):
        """The common case every 15 min deletes nothing; the delta is churn."""
        done, record, summary = _verdict(
            tmp_path, plan=_plan(reapable=0, total=120),
            verify=_plan(reapable=0, total=120),
            execute=_execute(deleted=0, freed=5_000_000))
        assert done.returncode == 0, done.stdout + done.stderr
        assert record["deleted"] == 0
        assert "used_memory freed" not in summary, (
            "a sweep that deleted NOTHING claimed a reclaim; the delta it read is "
            f"concurrent tenant churn. summary={summary!r}")
        assert "NOT a reclaim" in summary
        assert "nothing deleted" in summary

    def test_a_growing_instance_reads_as_a_delta_not_a_negative_free(self, tmp_path):
        """`freed -11.4 MB` is not a sentence — growth must read as growth."""
        done, _record, summary = _verdict(
            tmp_path, plan=_plan(reapable=1), verify=_plan(reapable=0),
            execute=_execute(deleted=1, freed=-12_000_000))
        assert done.returncode == 0, done.stdout + done.stderr
        assert "used_memory freed" not in summary, (
            f"a GROWTH was reported as a free. summary={summary!r}")
        assert "the instance grew" in summary
        assert "-11.4 MB" in summary

    def test_a_residue_after_the_sweep_is_a_failure(self, tmp_path):
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=1), verify=_plan(reapable=1),
            execute=_execute(deleted=0))
        assert done.returncode != 0
        assert any("still reapable AFTER" in r for r in record["reasons"])

    def test_a_failed_deletion_is_a_failure(self, tmp_path):
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=1), verify=_plan(reapable=0),
            execute=_execute(deleted=0, failed=1))
        assert done.returncode != 0
        assert any("FAILED" in r for r in record["reasons"])

    def test_a_refused_plan_is_a_failure(self, tmp_path):
        done, record, _ = _verdict(
            tmp_path, plan=None, verify=None, plan_rc=2, verify_rc=-1,
            execute_rc="")
        assert done.returncode != 0
        assert any("no report" in r for r in record["reasons"])

    def test_a_target_that_answers_with_zero_graphs_is_a_failure(self, tmp_path):
        """A wrong target that ANSWERS is indistinguishable from an empty one."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=0, total=0),
            verify=_plan(reapable=0, total=0), execute=_execute(deleted=0))
        assert done.returncode != 0
        assert any("0 graphs" in r for r in record["reasons"])

    def test_an_unreadable_emptiness_read_is_a_failure(self, tmp_path):
        """`refused-unreadable` means the sweep is partly BLIND — a defect in the
        sweep, so it fails. `refused-unresolved` is the tool working as designed,
        so it is a WARNING and the run stays green."""
        done, record, _summary = _verdict(
            tmp_path, plan=_plan(reapable=1, unreadable=1),
            verify=_plan(reapable=0, unreadable=1), execute=_execute(deleted=1))
        assert done.returncode != 0
        assert any("refused-unreadable" in r or "partly blind" in r
                   for r in record["reasons"])

    def test_an_unresolved_refusal_is_reported_not_failed(self, tmp_path):
        done, record, summary = _verdict(
            tmp_path, plan=_plan(reapable=1, unresolved=3),
            verify=_plan(reapable=0, unresolved=3), execute=_execute(deleted=1))
        assert done.returncode == 0, record["reasons"]
        assert record["verdict"] == "green"
        assert any("REFUSED as unresolved" in n for n in record["notes"])
        assert "refused-unresolved: 3" in summary
        assert "::warning::" in done.stdout

    def test_a_count_above_the_band_is_a_failure(self, tmp_path):
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=1, total=201),
            verify=_plan(reapable=0, total=200), execute=_execute(deleted=1), band=200)
        assert done.returncode != 0
        assert any("above the stated band" in r for r in record["reasons"])

    def test_a_rehearsal_deletes_nothing_and_is_not_failed_for_it(self, tmp_path):
        """`workflow_dispatch` with execute=false runs plan + verify only. The
        residue invariant is meaningless there, and reporting it would file an
        issue on every rehearsal."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=4), verify=_plan(reapable=4),
            execute=None, execute_rc="")
        assert done.returncode == 0, record["reasons"]
        assert record["execute_ran"] is False
        assert record["deleted"] == 0

    def test_an_unmeasured_memory_delta_is_never_zero(self, tmp_path):
        """A 0 would be read downstream as 'freed nothing', which is the opposite
        of 'not measured'."""
        done, record, summary = _verdict(
            tmp_path, plan=_plan(reapable=1), verify=_plan(reapable=0),
            execute=_execute(deleted=1, freed=None))
        assert done.returncode == 0
        assert record["bytes_freed"] is None
        assert "unmeasured" in summary


# ── 5. the arms the first review found missing ───────────────────────────────

class TestReviewFindings:
    """Each case here is a state that was GREEN before this class existed.

    They are kept together (rather than folded into `TestVerdict`) so the reader
    can see the shape they share: **a sweep that did nothing, or could not be
    read, must never look like a sweep that worked.**
    """

    def test_a_control_plane_that_resolves_NOTHING_is_a_failure(self, tmp_path):
        """⛔ The `total == 0` guard's mirror image. A control plane that ANSWERS
        (a restored/empty project, a key scoped elsewhere, namespace drift) turns
        EVERY graph into `refused-unresolved`: `reapable` is 0, the total is
        healthy, every other arm passes — and the sweep silently deletes nothing
        forever while the leak keeps running. Measured green before this arm."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(unresolved=138, total=138),
            verify=_plan(unresolved=138, total=138), execute=_execute(deleted=0))
        assert done.returncode != 0, "an all-unresolved control plane read as clean"
        assert any("resolved none" in r for r in record["reasons"])

    def test_a_CLUSTER_of_unresolved_orphans_is_still_only_a_warning(self, tmp_path):
        """The discriminator for the arm above: SOME orphans is the tool working as
        designed (adjudication), so it must not turn red."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=2, unresolved=3),
            verify=_plan(reapable=0, unresolved=3), execute=_execute(deleted=2))
        assert done.returncode == 0, record["reasons"]

    def test_a_RESERVED_only_estate_is_green(self, tmp_path):
        """⛔ The CONVERGED state, and the arm that did not exist.

        Reserved control-plane graphs (`tortoise`, `registry_*`) are
        `refused-unresolved` BY DESIGN — `classify_graph` refuses them before any
        owner lookup, so they can never resolve. Once the test orgs are
        deprovisioned (#13218) the estate is legitimately reserved-only, so an arm
        that counts them as evidence of a control-plane fault reds EVERY tick
        forever, filing on a dedupe key the resolve step can never close (resolve
        needs green). Measured red before the `reserved` discriminator.
        """
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=0, reserved=3),
            verify=_plan(reapable=0, reserved=3), execute=_execute(deleted=0))
        assert done.returncode == 0, record["reasons"]
        assert record["verdict"] == "green"
        assert record["counts"].get("refused-unresolved") == 3
        assert not any("resolved none" in r for r in record["reasons"]), (
            "a reserved-only estate read as a control-plane fault")
        # Still VISIBLE (a note, never silence) — and labelled for what it is.
        assert any("REFUSED as unresolved" in n and "reserved control-plane" in n
                   for n in record["notes"]), record["notes"]

    def test_ONE_orphan_among_reserved_rows_reds_the_run(self, tmp_path):
        """The other half of the discriminator: the flag must not swallow the case
        the arm exists for. A tenant-shaped unresolved row (no `reserved` stamp)
        means the control plane answered and resolved nothing, and that stays a
        FAILURE even when every other unresolved row is reserved."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=0, unresolved=1, reserved=2),
            verify=_plan(reapable=0, unresolved=1, reserved=2),
            execute=_execute(deleted=0))
        assert done.returncode != 0, "an orphan among reserved rows read as clean"
        assert any("resolved none" in r and "orphan-shaped" in r
                   for r in record["reasons"]), record["reasons"]

    def test_the_report_stamps_reserved_on_each_row(self, monkeypatch):
        """The DISCRIMINATOR'S SOURCE. The arm above reads `row["reserved"]`, so the
        tool has to stamp it — otherwise every row reads as orphan-shaped and the
        reserved-only estate reds forever again while the workflow tests (which use
        fixtures) all stay green. Pinned against the real `build_report`, with only
        the control plane and the node-count read faked.
        """
        from tools import reap_empty_test_graphs as reaper

        class _Proj:
            db = type("D", (), {"list_graphs": lambda self: [
                "tortoise", "registry_ops", "orphan0"]})()

        counts: list[str] = []
        monkeypatch.setattr(reaper, "_namespace_index", lambda cp: {})
        monkeypatch.setattr(reaper, "_node_count",
                            lambda proj, name: counts.append(name))
        report = reaper.build_report(proj=_Proj(), cp=object())
        assert {r["graph"]: r["reserved"] for r in report["graphs"]} == {
            "tortoise": True, "registry_ops": True, "orphan0": False}, report["graphs"]
        assert counts == [], "a reserved graph had its node count read"

    def test_a_killed_execute_pass_is_a_failure_even_with_a_clean_verify(
            self, tmp_path):
        """A pass killed by the runner (137) or by `timeout` writes NO document, and
        the tool had already deleted some graphs — so `deleted` would read 0 while
        `verify` reads 0 reapable. Verified green before this arm: plan reapable=3,
        verify reapable=0, EXECUTE_RC=137, no execute document."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=3), verify=_plan(reapable=0),
            execute=None, execute_rc="137")
        assert done.returncode != 0, "a killed reap read as a clean sweep"
        assert any("execute pass produced no report" in r for r in record["reasons"])

    def test_an_execute_exit_outside_the_reap_verdicts_is_a_failure(self, tmp_path):
        """Exit 2 IS reachable on the execute path (`main` re-runs `build_report`),
        so a refused reap must be read, not assumed impossible."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=1), verify=_plan(reapable=0),
            execute=_execute(deleted=0), execute_rc="2")
        assert done.returncode != 0
        assert any("exited 2" in r for r in record["reasons"])

    def test_a_refused_VERIFY_pass_is_a_failure_even_on_a_rehearsal(self, tmp_path):
        """The residue invariant is rehearsal-exempt; the verify pass's own health
        is NOT — a partial view is never a clean one, and a rehearsal that cannot
        read the estate must not read as green (it would also close the incident)."""
        done, record, _ = _verdict(
            tmp_path, plan=_plan(reapable=4), verify=None, execute=None,
            execute_rc="", verify_rc=2)
        assert done.returncode != 0, "a refused verify read as clean on a rehearsal"
        assert any("verify pass produced no report" in r for r in record["reasons"])

    def test_a_rehearsal_cannot_CLOSE_the_incident_issue(self, tmp_path):
        """⛔ A rehearsal is green by construction, so gating the resolve arm on the
        verdict alone let a manual `execute: false` run close a live incident and
        comment "a clean scheduled run" about a run that never swept anything.

        Behaves without the network: the resolve arm sources
        `.github/scripts/auto-file-issue.sh`, whose dedupe search uses `gh`.

        ⛔ The event under test is the ATTEMPT, not the exit code. Since #13192 a
        failed ledger search is a WARNING on a green run (bookkeeping never reds a
        healthy sweep), so BOTH outcomes now exit 0 and a `gh` stub that merely
        fails can no longer tell them apart — the discriminator would be vacuous
        exactly where it used to be load-bearing. The stub therefore RECORDS its
        own invocations and the assertion is on that record."""
        script = _script("Resolve the adjudication issue")
        for execute_ran, expect_attempt in ((False, False), (True, True)):
            stub = tmp_path / f"stub-{execute_ran}"
            stub.mkdir()
            calls = tmp_path / f"gh-calls-{execute_ran}.log"
            gh = stub / "gh"
            # Always fails (the dedupe search refuses, #3907) AND leaves a trace.
            gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\nexit 1\n')
            gh.chmod(0o755)
            work = tmp_path / f"work-{execute_ran}"
            work.mkdir()
            (work / "reaper-verdict.json").write_text(json.dumps({
                "verdict": "green", "reasons": [], "notes": [], "counts": {},
                "execute_ran": execute_ran}))
            env = {"REAPER_WORKDIR": str(work), "GH_TOKEN": "stub",
                   "RUN_URL": "https://example/run/1",
                   "PATH": f"{stub}:{os.environ.get('PATH', '')}"}
            done = _bash(script, env=env, cwd=ROOT)
            assert done.returncode == 0, (
                f"execute_ran={execute_ran}: the resolve arm must never red the "
                f"step on a green verdict (#13192); rc={done.returncode} "
                f"out={done.stdout} err={done.stderr}")
            attempted = calls.is_file()
            assert attempted is expect_attempt, (
                f"execute_ran={execute_ran}: expected "
                f"{'an attempt' if expect_attempt else 'a skip'} of the ledger "
                f"resolve; gh was called={attempted} out={done.stdout}")

    def test_a_failed_ledger_search_does_not_red_a_green_sweep(self, tmp_path):
        """⛔ #13192, propagated to this driver: the resolve arm is reached ONLY on
        a green verdict, so a bookkeeping failure must warn, never red.

        MEASURED on main `f0753381ca09` (run 46778831198, 2026-12-02T00:25:59Z):
        the sweep itself was `verdict=green total=54 band=200 deleted=0`, the file
        arm logged `verdict is green — nothing to file`, and the job still went
        `failure` —

            ##[error]issue search failed — refusing to file a possible duplicate
            ##[error]ledger search failed — NOT claiming 'test-graph-reaper: a run
                     needs adjudication (#14559)' is resolved; the issue stays OPEN
            ##[error]Process completed with exit code 1.

        Same shape on runs 46763801579 and 46751333483 (3 of 25 ticks). The
        substrate's own contract (`auto-file-issue.sh`): "a red run may fail
        loudly, a green run must not be reddened by bookkeeping".

        MUTANT that reverts this pin: the bare `bash … resolve` call under
        `set -e` — observed red = the three runs above."""
        script = _script("Resolve the adjudication issue")
        stub = tmp_path / "stub"
        stub.mkdir()
        gh = stub / "gh"
        gh.write_text("#!/bin/sh\nexit 1\n")   # the search cannot be read
        gh.chmod(0o755)
        work = tmp_path / "work"
        work.mkdir()
        (work / "reaper-verdict.json").write_text(json.dumps({
            "verdict": "green", "reasons": [], "notes": [],
            "counts": {"reapable": 0}, "execute_ran": True}))
        env = {"REAPER_WORKDIR": str(work), "GH_TOKEN": "stub",
               "RUN_URL": "https://example/run/1",
               "PATH": f"{stub}:{os.environ.get('PATH', '')}"}
        done = _bash(script, env=env, cwd=ROOT)
        assert done.returncode == 0, (
            "a green sweep was REDDENED by a ledger search failure — the exact "
            f"#13192 shape; rc={done.returncode} out={done.stdout} err={done.stderr}")
        # Silent-and-green would be the other fail-open direction: the failure must
        # still be VISIBLE on the run page.
        assert "::warning::" in done.stdout and "ledger" in done.stdout, (
            f"the failed resolve was swallowed instead of warned on: {done.stdout}")
        # …and the substrate's diagnostics must not arrive as `::error::` WORKFLOW
        # COMMANDS on a green run: the runner then annotates it "Error: … this
        # failing run IS the alert", which is the phantom red this fix exists to
        # remove, moved onto the annotations surface. The text must survive as
        # evidence; the command must not survive as a command.
        assert "issue search failed" in done.stderr, (
            f"the substrate's diagnostic was dropped entirely — the log must keep "
            f"the reason: {done.stderr!r}")
        # ⛔ THE RUNNER'S RULE, NOT `startswith`: `ActionCommand.TryParseV2` does
        # `message = message.TrimStart()` BEFORE it matches `::`, so a merely
        # INDENTED line still annotates. This assertion models `lstrip`, which is
        # why an indentation-only "fix" fails here instead of certifying a no-op.
        offenders = [ln for ln in done.stderr.splitlines()
                     if ln.lstrip().startswith("::")
                     and not ln.lstrip().startswith("::warning::")]
        assert not offenders, (
            f"a green run carries workflow-command annotations (a leading-whitespace "
            f"prefix is NOT inert — the runner trims it): {offenders}")


# ── 6. the file must actually RUN on the diffs it guards ─────────────────────

def test_a_reap_tool_only_change_selects_core_so_this_guard_actually_runs():
    """`tools/` is in `NON_PYTHON_PREFIXES`, so `_keep_changed` DROPS a tools-only
    path and `select()` takes the docs-only early return. MEASURED before the
    `CORE_ALSO` entry, on this PR's own head: `--changed-files
    tools/reap_empty_test_graphs.py` → `surfaces: []`, so the change to the tool's
    `used_memory` delta ran on NOTHING — and this is the fail-OPEN direction for
    this tool in particular: the workflow hands it a production FalkorDB instance
    with delete authority, so the diff most worth guarding is an edit to the code
    that decides what gets deleted. This pins the entry that closes it, in the
    file it protects (#1349/#3332/#3616 silent-drop class).
    """
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    selection = ci_selection.select(
        ["tools/reap_empty_test_graphs.py"], "pull_request", manifest)
    assert "core" in (selection.get("surfaces") or []), selection.get("surfaces")
    files = selection.get("test_files")
    # ⛔ NOT a bare `return`: a branch that asserts nothing cannot red anything, and
    # it would pass in exactly the state where the registration guarantee stops
    # holding. "ALL" is legal ONLY as the full selection — which is the state that
    # runs this file by definition, so assert that coupling instead of skipping.
    assert files != "ALL" or selection.get("full") is True, (
        "test_files == 'ALL' without full=True: an unscoped 'ALL' would make this "
        "pin vacuous")
    if files != "ALL":
        assert "test_14559_reaper_schedule.py" in files, (
            "a diff to tools/reap_empty_test_graphs.py no longer selects its own pin — "
            "the `CORE_ALSO` entry was dropped or the prefix behaviour changed")
