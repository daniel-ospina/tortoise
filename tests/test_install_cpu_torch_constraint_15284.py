"""The `install-cpu-torch` action's pip-constraint merge, RUN rather than text-scraped (#15284).

WHY THIS FILE EXISTS
    #15284 was a floated `fastapi`/`opentelemetry-api` pair in the CI pip prefix. The fix exports
    `.github/pip-constraints.txt` as workflow-level `PIP_CONSTRAINT`, and then has to survive the one
    thing in the tree that WRITES that variable: `.github/actions/install-cpu-torch/action.yml` sets
    it to its own torch-only file. `PIP_CONSTRAINT` is a SINGLE value, so a plain overwrite would drop
    the workflow's pins in the jobs that use the action — NINE on this tree (`test`, `test-slow`,
    `test-concurrency-falkor`, `test-carve-out`) — with every check green, which is the failure mode
    the whole PR exists to close.

    So the action now MERGES the inherited file, and the merge has two properties that no citation
    can prove and no text scan can pin: it must survive a SECOND invocation in the same job (the
    previous invocation's `$GITHUB_ENV` write means `${PIP_CONSTRAINT}` names the action's own
    output, so truncate-then-read would copy the file into itself after emptying it), and it must
    REFUSE rather than silently drop an inherited path it cannot read.

    ⛔ NOT A GREP. The block is extracted from the action's own `run:` and executed in `tmp_path`,
    so a reformat that preserves behaviour passes and a rewrite that loses it fails. The action is
    parsed, never string-matched, so the block can move within the file without reddening this.

WHAT IS PINNED
  1. ONE invocation keeps the inherited pins AND adds the torch pin.
  2. THREE consecutive invocations produce byte-identical output — the pins cannot be eaten by a
     re-entry, and a re-entry's own `torch==` line is replaced, not duplicated.
  3. `$GITHUB_ENV` names the merged file on every invocation, so the rest of the job resolves under
     both the workflow's pins and the torch pin.
  4. An unreadable inherited `PIP_CONSTRAINT` exits 1 with an `::error::` — the refusal, not a
     silent replacement.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
ACTION = ROOT / ".github" / "actions" / "install-cpu-torch" / "action.yml"

#: The merge block begins at this assignment and runs to the end of the action's `run:`.
#: Everything above it is the torch install (network, `uv.lock` read, `pip install`), which this
#: file does not exercise.
_MERGE_START = 'constraint="${RUNNER_TEMP:-/tmp}/torch-cpu-constraint.txt"'
#: …and ENDS at the action's closing informational echo. ⛔ A SUFFIX SLICE IS NOT A BLOCK: anything
#: the action gains BELOW the sentinel would be executed by a test whose docstring promises no
#: network and no torch install, so a behaviour-preserving reorder that moved the merge above the
#: `pip install --extra-index-url https://download.pytorch.org/whl/cpu` line would turn every run of
#: this file into a 190 MB download (#15284 review round 4, P2).
_MERGE_END = 'echo "Pinned torch=='


def _merge_block() -> str:
    """The action's merge logic, read from the parsed YAML — never from the raw file text."""
    doc = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    for step in doc["runs"]["steps"]:
        body = step.get("run") or ""
        if _MERGE_START in body:
            start = body.index(_MERGE_START)
            end = body.find(_MERGE_END, start)
            assert end != -1, (
                f"{ACTION} lost the closing `{_MERGE_END}…` line, so this file cannot tell where the "
                "merge block ends — refusing to execute an unbounded slice (it could reach a network "
                "`pip install`). Re-derive the block's extent and update _MERGE_END.")
            return body[start:end]
    raise AssertionError(
        f"{ACTION} no longer contains the constraint-merge block that starts with {_MERGE_START!r}. "
        "If the action was rewritten, re-derive #15284's guarantee — the workflow's pins must not "
        "be dropped in the NINE jobs that use it (five in python-ci.yml) — and update this file rather than deleting it."
    )


def _run_block(tmp_path: Path, inherited: Path | None, pin: str = "2.5.1") -> subprocess.CompletedProcess:
    """Run the merge block once, as the action does: bash -euo pipefail, inputs in the environment."""
    env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "pin": pin,
    }
    env.pop("PIP_CONSTRAINT", None)
    if inherited is not None:
        env["PIP_CONSTRAINT"] = str(inherited)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _merge_block()],
        env=env,
        capture_output=True,
        text=True,
    )


def _constraint(tmp_path: Path) -> Path:
    return tmp_path / "torch-cpu-constraint.txt"


def _github_env(tmp_path: Path) -> str:
    path = tmp_path / "github-env"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_the_merge_keeps_the_inherited_pins_and_adds_the_torch_one(tmp_path: Path):
    """Property 1: the workflow's pins are the reason the action merges instead of overwriting."""
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    r = _run_block(baseline, inherited=None)
    assert r.returncode == 0, r.stderr
    assert _constraint(baseline).read_text(encoding="utf-8") == "torch==2.5.1+cpu\n"

    inherited = tmp_path / "inherited.txt"
    inherited.write_text("fastapi==0.141.1\nopentelemetry-api==1.44.0\n", encoding="utf-8")
    merged_dir = tmp_path / "merged"
    merged_dir.mkdir()
    r = _run_block(merged_dir, inherited=inherited)
    assert r.returncode == 0, r.stderr
    merged = _constraint(merged_dir).read_text(encoding="utf-8")
    assert merged.splitlines() == ["fastapi==0.141.1", "opentelemetry-api==1.44.0", "torch==2.5.1+cpu"], (
        f"the inherited pins must survive the action's write — got {merged!r}. Dropping them reds "
        "the NINE jobs that use this action (five in python-ci.yml) with every other check green (#15284)"
    )
    assert f"PIP_CONSTRAINT={_constraint(merged_dir)}" in _github_env(merged_dir)


def test_three_invocations_are_idempotent(tmp_path: Path):
    """Property 2: a re-entry sees `${PIP_CONSTRAINT}` naming its OWN output — it must not eat it."""
    inherited = tmp_path / "inherited.txt"
    inherited.write_text("fastapi==0.141.1\nopentelemetry-api==1.44.0\n", encoding="utf-8")
    seen: list[str] = []
    output = _constraint(tmp_path)
    for _ in range(3):
        # Invocation 1 inherits the workflow file; 2 and 3 inherit the action's own output, which is
        # exactly what a second `uses:` step in the same job produces.
        r = _run_block(tmp_path, inherited=inherited if not seen else output)
        assert r.returncode == 0, f"invocation {len(seen) + 1} failed: {r.stderr}"
        seen.append(output.read_text(encoding="utf-8"))

    assert seen[0] == seen[1] == seen[2], (
        "the merged file changed across re-entries — truncate-then-read copies the file into "
        f"itself after emptying it. Invocations produced: {seen!r}"
    )
    assert seen[0].splitlines() == [
        "fastapi==0.141.1",
        "opentelemetry-api==1.44.0",
        "torch==2.5.1+cpu",
    ], seen[0]
    assert seen[0].count("torch==") == 1, f"a re-entry duplicated the torch pin: {seen[0]!r}"


def test_an_unreadable_inherited_constraint_is_refused(tmp_path: Path):
    """Property 3: the drop this PR exists to prevent must be a red, never a silent replacement."""
    r = _run_block(tmp_path, inherited=tmp_path / "does-not-exist.txt")
    assert r.returncode == 1, f"an unreadable inherited constraint must exit 1, got {r.returncode}: {r.stderr}"
    assert "::error::PIP_CONSTRAINT" in r.stdout + r.stderr
    assert not _constraint(tmp_path).exists(), (
        "the action produced a merged file despite refusing — the refusal must leave no output for "
        "a later step to pick up"
    )
