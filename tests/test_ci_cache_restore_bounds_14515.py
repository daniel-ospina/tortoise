"""Fail-closed pins for #14515 cache-restore bounds, telemetry and A/B bench."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "python-ci.yml"
BENCH = REPO_ROOT / "tools" / "ci_cache_ab_bench.py"


def _restore_steps(jobs: dict) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for job_id, job in jobs.items():
        for step in (job.get("steps") or []):
            uses = str(step.get("uses") or "")
            if uses.startswith("actions/cache/restore@"):
                found.append((job_id, step))
    return found


def _restore_step_problems(step: dict) -> list[str]:
    problems: list[str] = []
    if step.get("continue-on-error") is not True:
        problems.append("continue-on-error is not true")
    timeout = step.get("timeout-minutes")
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        problems.append(f"timeout-minutes missing or non-integer: {timeout!r}")
    elif not (0 < timeout <= 5):
        problems.append(f"timeout-minutes outside (0, 5]: {timeout!r}")
    return problems


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_every_restore_step_has_a_bounded_timeout_and_fails_open() -> None:
    steps = _restore_steps(_workflow()["jobs"])
    assert steps, "python-ci.yml carries no actions/cache/restore@ step — the scan is blind"
    problems = {
        f"{job}:{step.get('name') or step.get('uses')}": _restore_step_problems(step)
        for job, step in steps
        if _restore_step_problems(step)
    }
    assert not problems, f"unbounded or fail-closed cache restore step(s): {problems}"

    # The predicate above must not be vacuous: each mutation of a clean step is rejected.
    clean = {
        "name": "Restore pip",
        "uses": "actions/cache/restore@v4",
        "continue-on-error": True,
        "timeout-minutes": 3,
    }
    assert _restore_step_problems(clean) == []
    for mutation, label in (
        ({k: v for k, v in clean.items() if k != "timeout-minutes"}, "missing timeout"),
        ({**clean, "timeout-minutes": 10}, "timeout > 5"),
        ({**clean, "timeout-minutes": 0}, "timeout 0"),
        ({k: v for k, v in clean.items() if k != "continue-on-error"}, "fails closed"),
        ({**clean, "timeout-minutes": True}, "boolean timeout"),
    ):
        assert _restore_step_problems(mutation), label


def test_test_job_install_step_emits_cache_timing_through_step_env() -> None:
    test_job = _workflow()["jobs"]["test"]
    steps = test_job["steps"]
    installs = [s for s in steps if s.get("name") == "Install package + test extras"]
    assert len(installs) == 1, "expected one `Install package + test extras` step in `test`"
    install = installs[0]
    run = str(install.get("run") or "")
    env = install.get("env") or {}

    assert "CI_CACHE_TIMING" in run, "install step no longer emits the CI_CACHE_TIMING telemetry line"
    for field in (
        "runner_env=",
        "runner_name=",
        "pip_hit=",
        "uv_hit=",
        "pip_cache_bytes=",
        "uv_cache_bytes=",
        "pip_install_s=",
        "uv_sync_s=",
    ):
        assert field in run, f"CI_CACHE_TIMING line lost {field!r}"
    assert "${{" not in run, "step run interpolates ${{ ... }} directly into shell"
    step_ids = {str(s.get("id")) for s in steps if s.get("id")}
    for var in ("PIP_CACHE_HIT", "UV_CACHE_HIT"):
        expr = str(env.get(var) or "")
        match = re.fullmatch(r"\$\{\{\s*steps\.([A-Za-z0-9_-]+)\.outputs\.cache-hit\s*\}\}", expr)
        assert match, f"{var} must come from a restore step's cache-hit output, got {expr!r}"
        assert match.group(1) in step_ids, f"{var} references step id {match.group(1)!r} that does not exist"


def _bench(*args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(BENCH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return json.loads(proc.stdout)


def test_runs_mode_aggregates_by_runner_class_from_job_json(tmp_path: Path) -> None:
    jobs = [
        {
            "name": "test (b)",
            "labels": ["self-hosted", "self-hosted-x64"],
            "runner_name": "pi-runner-x64-1",
            "runner_group_name": "Default",
            "created_at": "2026-12-16T00:00:00Z",
            "started_at": "2026-12-16T00:01:00Z",
            "completed_at": "2026-12-16T00:10:00Z",
            "steps": [
                {"name": "Restore pip dependency cache", "started_at": "2026-12-16T00:01:00Z", "completed_at": "2026-12-16T00:01:10Z"},
                {"name": "Restore uv dependency cache", "started_at": "2026-12-16T00:01:10Z", "completed_at": "2026-12-16T00:01:20Z"},
                {"name": "Run ./.github/actions/install-cpu-torch", "started_at": "2026-12-16T00:01:20Z", "completed_at": "2026-12-16T00:01:30Z"},
                {"name": "Install package + test extras", "started_at": "2026-12-16T00:01:30Z", "completed_at": "2026-12-16T00:02:00Z"},
                {"name": "Restore HF embedding model", "started_at": "2026-12-16T00:02:00Z", "completed_at": "2026-12-16T00:02:05Z"},
            ],
        },
        {
            "name": "test (a)",
            "labels": ["ubuntu-latest"],
            "runner_name": "GitHub Actions 3",
            "runner_group_name": "GitHub Actions",
            "created_at": "2026-12-16T00:00:00Z",
            "started_at": "2026-12-16T00:00:00Z",
            "completed_at": "2026-12-16T00:05:00Z",
            "steps": [
                {"name": "Restore pip dependency cache", "started_at": "2026-12-16T00:00:00Z", "completed_at": "2026-12-16T00:00:05Z"},
                {"name": "Restore uv dependency cache", "started_at": "2026-12-16T00:00:05Z", "completed_at": "2026-12-16T00:00:08Z"},
                {"name": "Run ./.github/actions/install-cpu-torch", "started_at": "2026-12-16T00:00:08Z", "completed_at": "2026-12-16T00:00:28Z"},
                {"name": "Install package + test extras", "started_at": "2026-12-16T00:00:28Z", "completed_at": "2026-12-16T00:01:08Z"},
                {"name": "Restore HF embedding model", "started_at": "2026-12-16T00:01:08Z", "completed_at": "2026-12-16T00:01:10Z"},
            ],
        },
    ]
    fixture = tmp_path / "jobs.json"
    fixture.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    report = _bench("--mode", "runs", "--input", str(fixture), "--json")

    assert report["jobs"] == 2
    pool = report["runner_classes"]["self-hosted"]
    hosted = report["runner_classes"]["github-hosted"]
    assert pool["jobs"] == 1 and hosted["jobs"] == 1
    assert pool["steps"]["Restore pip"]["median"] == 10.0
    assert pool["steps"]["Restore uv"]["median"] == 10.0
    assert pool["steps"]["install-cpu-torch"]["median"] == 10.0
    assert pool["steps"]["Install package + test extras"]["median"] == 30.0
    assert pool["steps"]["Restore HF"]["median"] == 5.0
    assert pool["queue_wait_s"]["median"] == 60.0
    assert hosted["steps"]["Restore pip"]["median"] == 5.0
    assert hosted["steps"]["Install package + test extras"]["median"] == 40.0
    assert hosted["queue_wait_s"]["n"] == 0
    assert report["hosted_spillover_minutes"] == 5.0

    # Nearest-rank p95: eleven 1 s samples and one 100 s sample is a p95 of 100 s.
    # (`round(0.95 * 11)` reported 1 s — the lenient direction.)
    skewed = [
        {
            "name": "test (b)",
            "labels": ["self-hosted"],
            "runner_name": "pi-runner-x64-1",
            "created_at": "2026-12-16T00:00:00Z",
            "started_at": "2026-12-16T00:00:00Z",
            "completed_at": "2026-12-16T00:01:40Z" if i == 0 else "2026-12-16T00:00:01Z",
            "steps": [
                {
                    "name": "Restore pip dependency cache",
                    "started_at": "2026-12-16T00:00:00Z",
                    "completed_at": "2026-12-16T00:01:40Z" if i == 0 else "2026-12-16T00:00:01Z",
                }
            ],
        }
        for i in range(12)
    ]
    skewed_fixture = tmp_path / "skewed.json"
    skewed_fixture.write_text(json.dumps({"jobs": skewed}), encoding="utf-8")
    skewed_report = _bench("--mode", "runs", "--input", str(skewed_fixture), "--json")
    stats = skewed_report["runner_classes"]["self-hosted"]["steps"]["Restore pip"]
    assert stats["n"] == 12
    assert stats["median"] == 1.0
    assert stats["p95"] == 100.0 and stats["max"] == 100.0


def test_local_mode_dry_run_keeps_all_caches_outside_home() -> None:
    report = _bench("--mode", "local", "--dry-run", "--json", "--timeout-s", "5")
    assert report["dry_run"] is True
    assert report["ok"] is True
    assert report["timeout_s"] == 5.0
    isolated_root = Path(report["isolated_root"]).resolve()
    home_cache = (Path.home() / ".cache").resolve()
    for pass_name in ("cold", "warm"):
        rec = report["passes"][pass_name]
        assert rec["command"] == ["uv", "sync", "--frozen", "--no-install-project"]
        assert rec["wall_s"] == 0.0
        for key in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT"):
            target = Path(rec["env"][key]).resolve()
            assert target == isolated_root or isolated_root in target.parents, (
                f"{pass_name}.{key} escaped the temp root: {target}"
            )
            assert target != home_cache and home_cache not in target.parents, (
                f"{pass_name}.{key} points at the real home cache: {target}"
            )
