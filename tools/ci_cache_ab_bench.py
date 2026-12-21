#!/usr/bin/env python3
"""Controlled CI cache A/B benchmark and Actions timing reader (#14515 / #11994).

Two modes, both standard-library only:

``--mode local``
    Compare a cold dependency install against a warm one inside throwaway
    ``tempfile.TemporaryDirectory`` trees.  ``PIP_CACHE_DIR``, ``UV_CACHE_DIR``
    and the uv project environment all live under that temporary root; nothing
    touches ``~/.cache/pip``, ``~/.cache/uv`` or the checkout's ``.venv``.
    ``--dry-run`` emits the planned commands and isolated paths without running
    anything (used by hermetic tests).

``--mode runs``
    Aggregate ``python-ci.yml`` job JSON (from ``--input`` or live ``gh api``)
    into per-runner-class step medians / p95 / max and queue wait, plus the
    GitHub-hosted job minutes.
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/ci_cache_ab_bench.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/ci_cache_ab_bench.py --help`"
    )

import argparse
import contextlib
import json
import math
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

STEP_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Restore pip", ("restore pip",)),
    ("Restore uv", ("restore uv",)),
    ("install-cpu-torch", ("install-cpu-torch", "install cpu torch")),
    ("Install package + test extras", ("install package + test extras",)),
    ("Restore HF", ("restore hf", "cache hf", "hf embedding model")),
)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration_s(start: str | None, end: str | None) -> float | None:
    a, b = _parse_ts(start), _parse_ts(end)
    if a is None or b is None:
        return None
    return max(0.0, (b - a).total_seconds())


def _stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "median": None, "p95": None, "max": None}
    ordered = sorted(values)
    # Nearest-rank p95: `ceil(0.95 * n)` — never `round`, which reports the p95
    # one rank LOW for most n (measured: n=12 with eleven 1 s and one 100 s
    # samples gives round(0.95*11)=10 -> p95 of 1 s instead of 100 s). The
    # canonical rule is tools/acceptance_14232_drain.py::_percentile.
    p95_index = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return {
        "n": len(values),
        "median": round(statistics.median(ordered), 3),
        "p95": round(ordered[p95_index], 3),
        "max": round(ordered[-1], 3),
    }


def _step_group(name: str) -> str | None:
    lowered = (name or "").lower()
    for label, needles in STEP_GROUPS:
        if any(needle in lowered for needle in needles):
            return label
    return None


def _runner_class(job: dict[str, Any]) -> str:
    labels = [str(x).lower() for x in (job.get("labels") or [])]
    if "self-hosted" in labels:
        return "self-hosted"
    runner_name = str(job.get("runner_name") or "")
    if "self-hosted" in str(job.get("runner_group_name") or "").lower():
        return "self-hosted"
    if runner_name.startswith("GitHub Actions"):
        return "github-hosted"
    # A job with no runner recorded yet is not hosted spillover.
    if not runner_name:
        return "self-hosted"
    return "self-hosted" if labels else "github-hosted"


def _job_minutes(job: dict[str, Any]) -> float:
    seconds = _duration_s(job.get("started_at"), job.get("completed_at"))
    if seconds is not None:
        return seconds / 60.0
    seconds = _duration_s(job.get("created_at"), job.get("completed_at"))
    return (seconds or 0.0) / 60.0


def aggregate_jobs(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate jobs API records into per-runner-class timing statistics."""
    by_class: dict[str, dict[str, Any]] = {
        "self-hosted": {
            "jobs": 0,
            "steps": {label: [] for label, _ in STEP_GROUPS},
            "queue_wait_s": [],
            "job_minutes": [],
        },
        "github-hosted": {
            "jobs": 0,
            "steps": {label: [] for label, _ in STEP_GROUPS},
            "queue_wait_s": [],
            "job_minutes": [],
        },
    }
    for job in jobs:
        cls = _runner_class(job)
        bucket = by_class[cls]
        bucket["jobs"] += 1
        wait = _duration_s(job.get("created_at"), job.get("started_at"))
        if wait is not None and job.get("started_at") != job.get("created_at"):
            bucket["queue_wait_s"].append(wait)
        bucket["job_minutes"].append(_job_minutes(job))
        for step in job.get("steps") or []:
            label = _step_group(str(step.get("name") or ""))
            if label is None:
                continue
            seconds = _duration_s(step.get("started_at"), step.get("completed_at"))
            if seconds is not None:
                bucket["steps"][label].append(seconds)

    out: dict[str, Any] = {"runner_classes": {}}
    hosted_minutes = 0.0
    for cls, bucket in by_class.items():
        minutes = bucket["job_minutes"]
        hosted_minutes += sum(minutes) if cls == "github-hosted" else 0.0
        out["runner_classes"][cls] = {
            "jobs": bucket["jobs"],
            "steps": {label: _stats(vals) for label, vals in bucket["steps"].items()},
            "queue_wait_s": _stats(bucket["queue_wait_s"]),
            "job_minutes": round(sum(minutes), 3),
        }
    out["hosted_spillover_minutes"] = round(hosted_minutes, 3)
    return out


def _load_jobs_from_input(path: str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        jobs = data
    elif isinstance(data, dict) and "jobs" in data:
        jobs = data["jobs"]
    elif isinstance(data, dict) and "workflow_runs" in data:
        jobs = []
        for run in data["workflow_runs"]:
            jobs.extend(run.get("jobs") or [])
    else:
        raise ValueError("--input must be a jobs list, or an object with a 'jobs' key")
    if not isinstance(jobs, list):
        raise ValueError("jobs payload is not a list")
    return jobs


class BenchError(RuntimeError):
    """A live read failed in a way the CLI reports instead of tracebacking."""


def _gh(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["gh", *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise BenchError(f"gh {' '.join(args)} timed out after 120 s") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()[-400:]
        raise BenchError(f"gh {' '.join(args)} failed (rc={exc.returncode}): {detail}") from exc
    except OSError as exc:
        raise BenchError(f"gh is not runnable: {exc}") from exc
    return proc.stdout or ""


def _live_jobs(repo: str, limit: int) -> list[dict[str, Any]]:
    """Read recent completed python-ci.yml runs and return their jobs.

    A queued or cancelled run can have zero expanded jobs, so inspect a wider
    candidate window and stop once ``limit`` runs with jobs were collected.
    """
    candidate_limit = max(limit * 20, 100)
    runs = _gh(
        "run",
        "list",
        "--repo",
        repo,
        "--workflow",
        "python-ci.yml",
        "--limit",
        str(candidate_limit),
        "--json",
        "databaseId,status,conclusion",
    )
    candidates = [
        str(r["databaseId"])
        for r in json.loads(runs or "[]")
        if r.get("status") == "completed" and r.get("conclusion") != "cancelled"
    ]
    jobs: list[dict[str, Any]] = []
    used = 0
    for run_id in candidates:
        if used >= limit:
            break
        payload = json.loads(
            _gh("api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=all")
            or "{}"
        )
        run_jobs = payload.get("jobs") or []
        if not run_jobs:
            continue
        jobs.extend(run_jobs)
        used += 1
    return jobs


def _isolated_env(root: Path, *, cache_dir: Path, venv_dir: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PIP_CACHE_DIR",
            "UV_CACHE_DIR",
            "UV_PROJECT_ENVIRONMENT",
            "VIRTUAL_ENV",
            "PIPENV_VENV_IN_PROJECT",
        }
    }
    env.update(
        {
            "PIP_CACHE_DIR": str(cache_dir / "pip"),
            "UV_CACHE_DIR": str(cache_dir / "uv"),
            "UV_PROJECT_ENVIRONMENT": str(venv_dir),
            "HOME": str(root / "home"),
        }
    )
    return env


def _dir_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += (Path(root) / name).lstat().st_size
    return total


def _run_pass(
    *,
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_s: float,
    dry_run: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "command": command,
        "cwd": str(cwd),
        "env": {
            "PIP_CACHE_DIR": env["PIP_CACHE_DIR"],
            "UV_CACHE_DIR": env["UV_CACHE_DIR"],
            "UV_PROJECT_ENVIRONMENT": env["UV_PROJECT_ENVIRONMENT"],
        },
        "dry_run": dry_run,
        "returncode": 0 if dry_run else None,
        "timed_out": False,
        "wall_s": 0.0,
    }
    if dry_run:
        return record
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        record["returncode"] = proc.returncode
        record["stdout_tail"] = proc.stdout[-4000:]
        record["stderr_tail"] = proc.stderr[-4000:]
    except subprocess.TimeoutExpired as exc:
        record["timed_out"] = True
        record["returncode"] = None
        record["stdout_tail"] = (exc.stdout or "")[-4000:] if isinstance(exc.stdout, str) else ""
        record["stderr_tail"] = (exc.stderr or "")[-4000:] if isinstance(exc.stderr, str) else ""
    except OSError as exc:
        record["returncode"] = None
        record["error"] = str(exc)
    record["wall_s"] = round(time.monotonic() - started, 3)
    return record


def run_local_benchmark(
    *, project_root: Path = REPO_ROOT, timeout_s: float = 900.0, dry_run: bool = False
) -> dict[str, Any]:
    """Run cold-vs-warm uv sync inside one isolated temporary directory."""
    project_root = project_root.resolve()
    with tempfile.TemporaryDirectory(prefix="ci-cache-ab-") as tmp:
        root = Path(tmp)
        cache_dir = root / "cache"
        pip_dir = cache_dir / "pip"
        uv_dir = cache_dir / "uv"
        pip_dir.mkdir(parents=True, exist_ok=True)
        uv_dir.mkdir(parents=True, exist_ok=True)
        (root / "home").mkdir(parents=True, exist_ok=True)
        workspace = root / "workspace"
        workspace.mkdir()
        for rel in ("pyproject.toml", "uv.lock"):
            src = project_root / rel
            if src.is_file():
                shutil.copy2(src, workspace / rel)

        passes: dict[str, Any] = {}
        for name, venv_name in (("cold", "venv-cold"), ("warm", "venv-warm")):
            venv_dir = root / venv_name
            env = _isolated_env(root, cache_dir=cache_dir, venv_dir=venv_dir)
            rec = _run_pass(
                command=["uv", "sync", "--frozen", "--no-install-project"],
                cwd=workspace,
                env=env,
                timeout_s=timeout_s,
                dry_run=dry_run,
            )
            rec["pip_cache_bytes"] = _dir_bytes(pip_dir)
            rec["uv_cache_bytes"] = _dir_bytes(uv_dir)
            passes[name] = rec

        home_cache = (Path.home() / ".cache").resolve()
        isolated_paths = {
            key: passes["cold"]["env"][key] for key in ("PIP_CACHE_DIR", "UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT")
        }
        for value in isolated_paths.values():
            resolved = Path(value).resolve()
            if resolved == home_cache or home_cache in resolved.parents:
                raise AssertionError(f"isolated environment escapes to the home cache: {value}")
        cold_wall = passes["cold"]["wall_s"]
        warm_wall = passes["warm"]["wall_s"]
        return {
            "mode": "local",
            "dry_run": dry_run,
            "timeout_s": timeout_s,
            "project_root": str(project_root),
            "isolated_root": str(root),
            "isolated_paths": isolated_paths,
            "passes": passes,
            "comparison": {
                "cold_wall_s": cold_wall,
                "warm_wall_s": warm_wall,
                "saved_s": round(cold_wall - warm_wall, 3) if not dry_run else 0.0,
                "cold_uv_cache_bytes": passes["cold"]["uv_cache_bytes"],
                "warm_uv_cache_bytes": passes["warm"]["uv_cache_bytes"],
            },
            "ok": all(p["returncode"] == 0 and not p["timed_out"] for p in passes.values()),
        }


def _render_text(report: dict[str, Any]) -> str:
    if report.get("mode") == "local":
        lines = [
            "ci_cache_ab_bench — local isolated A/B (#14515)",
            f"dry_run={report['dry_run']} timeout_s={report['timeout_s']} ok={report['ok']}",
        ]
        for name in ("cold", "warm"):
            p = report["passes"][name]
            lines.append(
                f"  {name}: wall_s={p['wall_s']} rc={p['returncode']} "
                f"timed_out={p['timed_out']} uv_cache_bytes={p['uv_cache_bytes']}"
            )
        cmp_ = report["comparison"]
        lines.append(
            f"  saved_s={cmp_['saved_s']} uv_cache_bytes "
            f"{cmp_['cold_uv_cache_bytes']} -> {cmp_['warm_uv_cache_bytes']}"
        )
        lines.append(f"  isolated_paths={report['isolated_paths']}")
        return "\n".join(lines)

    lines = ["ci_cache_ab_bench — python-ci.yml step timings"]
    for cls, bucket in report["runner_classes"].items():
        lines.append(f"[{cls}] jobs={bucket['jobs']} job_minutes={bucket['job_minutes']}")
        q = bucket["queue_wait_s"]
        lines.append(f"  queue_wait_s: n={q['n']} median={q['median']} p95={q['p95']} max={q['max']}")
        for label, stats in bucket["steps"].items():
            lines.append(
                f"  {label}: n={stats['n']} median={stats['median']} "
                f"p95={stats['p95']} max={stats['max']}"
            )
    lines.append(f"hosted_spillover_minutes={report['hosted_spillover_minutes']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("local", "runs"), required=True)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout-s", type=float, default=900.0)
    parser.add_argument("--project-root", default=str(REPO_ROOT))
    parser.add_argument("--input", help="jobs JSON file for --mode runs")
    parser.add_argument("--repo", default="daniel-ospina/tortoise")
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args(argv)

    if args.mode == "local":
        report = run_local_benchmark(
            project_root=Path(args.project_root),
            timeout_s=args.timeout_s,
            dry_run=args.dry_run,
        )
        exit_code = 0 if report["ok"] else 1
    else:
        if args.input:
            jobs = _load_jobs_from_input(args.input)
        else:
            try:
                jobs = _live_jobs(args.repo, args.limit)
            except BenchError as exc:
                print(f"ci_cache_ab_bench: {exc}", file=sys.stderr)
                return 2
        report = {"mode": "runs", "jobs": len(jobs), **aggregate_jobs(jobs)}
        exit_code = 0

    print(json.dumps(report, indent=2, sort_keys=True) if args.as_json else _render_text(report))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
