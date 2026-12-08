"""The gate `evals/mcp-selection/README.md` promises, for the two properties that can rot.

`evals/mcp-selection/run.py` is a measurement instrument: it labels tool-selection cases and
scores which door an agent reaches for. Two things about it can silently stop being true, and
both are the failures an instrument must not have:

1. **The self-checks can stop running.** They assert that every live door is labelled, that
   every item has >=2 wordings, that the distractor set is fixed, and that the scorer CAN
   report a miss. A figure nothing runs is a measurement wearing the language of a gate
   (`tests/test_14924_nand_constraint.py::TestTheDeterministicEvalIsAGateNotAMeasurementInProse`).

2. **A failed model call can be printed as 0% accuracy.** The graded transport shells out to a
   model; before this gate, a `pi` that exited non-zero produced a full table of misses and
   exit 0 — indistinguishable from a real graded run that scored nothing.

Deliberately three tests, all driving the CLI as a user does, so the assertions are about
outputs and behaviours rather than about the scorer's internals. The scripted run is the cheap
one (`--transport pi` costs money and is never invoked here).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN = REPO / "evals" / "mcp-selection" / "run.py"


def _run(*args: str, path_prefix: Path | None = None) -> subprocess.CompletedProcess:
    import os

    env = dict(os.environ)
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
    return subprocess.run([sys.executable, str(RUN), *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=600)


def test_the_self_checks_run_and_pass():
    """The properties the README says are gated: live coverage, wording count, fixed
    distractors, and a scorer that can report a miss."""
    proc = _run("--check")
    assert proc.returncode == 0, f"self-checks failed:\n{proc.stdout}\n{proc.stderr}"
    assert "self-checks OK" in proc.stdout


def test_the_table_builds_all_four_conditions():
    """The scripted transport is the mode CI can always afford; if it cannot build the table,
    nothing downstream means anything."""
    proc = _run()
    assert proc.returncode == 0, f"the scripted run failed:\n{proc.stdout}\n{proc.stderr}"
    long_row = next(ln for ln in proc.stdout.splitlines() if ln.startswith("long "))
    assert "/24" in long_row and "/38" in long_row, long_row
    # Both variants and both distractor conditions must appear, or a comparison is missing.
    for condition in ("long", "long+distractors", "short", "short+distractors"):
        assert any(ln.startswith(condition) for ln in proc.stdout.splitlines()), condition
    # The scripted number must never be presented as a selection accuracy.
    assert "NOT a selection accuracy" in proc.stdout


def test_a_dead_or_misaligned_transport_is_not_reported_as_a_score(tmp_path):
    """A transport that answers nothing must not render as 0% accuracy at exit 0.

    Two shapes, both plausible: the model call FAILS (non-zero exit), and the model answers
    with 0-based indices so every answer falls outside the 1-based batch range. Neither may
    produce a table a reader could quote.
    """
    failing = tmp_path / "pi"
    failing.write_text("#!/bin/sh\necho 'provider auth failed' >&2\nexit 1\n")
    failing.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=tmp_path)
    assert proc.returncode != 0, f"a dead transport exited 0:\n{proc.stdout}"
    assert "TRANSPORT FAILED" in proc.stderr
    assert "/24" not in proc.stdout, "a dead transport still printed a scored table"

    off_by_one = tmp_path / "zero-based" / "pi"
    off_by_one.parent.mkdir()
    off_by_one.write_text(
        "#!/usr/bin/env python3\n"
        "import json, re, sys\n"
        "n = len(re.findall(r'^\\\\d+\\\\. ', sys.argv[-1], re.M))\n"
        "print(json.dumps({'answers': [{'i': i, 'tool': 'tortoise_search_knowledge',"
        " 'args': {}} for i in range(n)]}))\n"
    )
    off_by_one.chmod(0o755)
    proc = _run("--transport", "pi", path_prefix=off_by_one.parent)
    assert proc.returncode != 0, f"dropped answers exited 0:\n{proc.stdout}"
    assert "INCOMPLETE" in proc.stderr


@pytest.mark.parametrize("args", [("--short-file", "/nonexistent.json")])
def test_a_bad_short_file_is_refused_rather_than_ignored(args):
    """`--short-file` is where lane E1's authored descriptions enter. A path that does not
    exist must fail loudly instead of silently falling back to the projection."""
    proc = _run(*args)
    assert proc.returncode != 0
