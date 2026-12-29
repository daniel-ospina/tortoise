"""#10220 — the durable lane report, and the checker that refuses a fabricated one.

The owner ruling relayed on #10220 (2026-10-28) makes every lane write
`WORKTREE-REPORT.md`, *"include the suite commands verbatim (the verifier has no other
way to tell 'ran 37 tests' from 'wrote 37')"*. `tools/worktree_report.py` is the
producer and the format authority; `agent-infra#2977` wires the merge path to its
`check`.

These cases are hermetic — a throwaway git repo in `tmp_path`, no DB, no network —
and they are written as PAIRS wherever it matters, because a checker tested only on
the reject path would pass equally if it rejected everything:

* a real report is VALID (exit 0) *and* a fabricated one is refused;
* a red suite is VALID EVIDENCE (exit 3) *and* is never reported as a pass (0);
* counts are derived from the log *and* there is no flag that could replace them.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "worktree_report.py"
REPORT_NAME = "WORKTREE-REPORT.md"
STATE_REL = Path(".worktree-report") / "state.json"
# A pytest-SHAPED summary, emitted by `printf` so the case is hermetic. The point is
# that the tool reads the summary out of real captured output, not that pytest ran.
GREEN = r"printf 'ok\n===== 37 passed, 2 skipped in 1.23s =====\n'"
RED = r"printf '1 failed, 3 passed in 1.00s\n'; exit 1"
# Failures reported ON A ZERO EXIT are contradictory evidence (a wrapper swallowing rc).
GREEN_EXIT_RED_COUNTS = r"printf '1 failed, 3 passed in 1.00s\n'"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )


@pytest.fixture()
def wt(tmp_path: Path) -> Path:
    repo = tmp_path / "wt"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "lane@example.invalid")
    _git(repo, "config", "user.name", "lane")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "fix/10220-x")
    return repo


def tool(wt: Path | None, *args: str) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, str(TOOL), *args]
    if wt is not None:
        argv += ["--worktree", str(wt)]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def state_of(wt: Path) -> dict:
    return json.loads((wt / STATE_REL).read_text(encoding="utf-8"))


def put_state(wt: Path, state: dict) -> None:
    (wt / STATE_REL).write_text(json.dumps(state, indent=2), encoding="utf-8")


# ── the skeleton: survives a lane that is killed before it can reply ─────────


def test_init_writes_the_skeleton_before_any_suite(wt: Path) -> None:
    """Indicator (2): a killed lane still leaves worktree + branch + files behind."""
    result = tool(wt, "init", "--issue", "10220")
    assert result.returncode == 0, result.stderr
    report = (wt / REPORT_NAME).read_text(encoding="utf-8")
    assert "fix/10220-x" in report, "the branch must be in the skeleton"
    assert str(wt) in report, "the worktree path must be in the skeleton"
    assert "#10220" in report
    for section in ("## Files changed", "## Suites run", "## Could not do"):
        assert section in report, section
    # …and the skeleton alone is NOT a pass: nothing has run yet.
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "no-suites" in check.stdout


def test_a_missing_report_is_refused(wt: Path) -> None:
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "report-missing" in check.stdout


def test_init_is_idempotent_and_never_discards_recorded_suites(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    assert tool(wt, "init").returncode == 0
    assert len(state_of(wt)["suites"]) == 1
    assert tool(wt, "check").returncode == 0


def test_overlapping_runs_finalize_out_of_order(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    cases = [
        (GREEN, 0, {"passed": 37, "skipped": 2}),
        (RED, 1, {"failed": 1, "passed": 3}),
        ("echo '9 passed in 0.1s'", 0, {"passed": 9}),
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        runs = {}
        for i, (command, _, _) in enumerate(cases):
            cmd = f"touch ready{i}; while ! test -f go{i}; do sleep 0.01; done; {command}"
            runs[i] = pool.submit(
                tool, wt, "run", "--name", str(i), "--timeout", "10", "--cmd", cmd
            )
        try:
            deadline = time.monotonic() + 5
            while not all((wt / f"ready{i}").exists() for i in runs):
                assert time.monotonic() < deadline, "commands did not overlap"
                time.sleep(0.01)
            assert tool(wt, "note", "--not-done", "during runs").returncode == 0
            # Finish in reverse registration order, regardless of process scheduling.
            for row in reversed(state_of(wt)["suites"]):
                i = int(row["label"])
                (wt / f"go{i}").touch()
                assert runs[i].result(timeout=5).returncode == cases[i][1]
        finally:
            for i in runs:
                (wt / f"go{i}").touch()

    state = state_of(wt)
    suites = state["suites"]
    assert [s["n"] for s in suites] == [1, 2, 3]
    assert len({s["log"] for s in suites}) == 3
    assert state["not_done"] == ["during runs"]
    for command, code, counts in cases:
        (suite,) = [s for s in suites if s["command"].endswith(command)]
        assert suite["finished_at"] and suite["exit"] == code and suite["counts"] == counts
    check = tool(wt, "check", "--json")
    result = json.loads(check.stdout)
    assert check.returncode == 3 and result["rules"] == [], result
    assert result["suites"] == 3 and result["failing_suites"] == 1


def test_identical_commands_can_meet_at_a_barrier(wt: Path) -> None:
    cmd = "if mkdir first; then until test -f second; do sleep 0.01; done; else touch second; fi"
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(tool, wt, "run", "--timeout", "5", "--cmd", cmd) for _ in range(2)]
        assert [run.result(timeout=15).returncode for run in runs] == [0, 0]
    state = state_of(wt)
    (current,) = state["suites"]
    (prior,) = state["superseded_suites"]
    assert prior["superseded_by"] == current["n"] == 2
    assert prior["exit"] == current["exit"] == 0
    assert tool(wt, "check").returncode == 0


def test_force_init_preserves_the_new_identical_runs_result(wt: Path) -> None:
    cmd = (
        "if mkdir first 2>/dev/null; then "
        "until test -f finish; do sleep 0.01; done; echo older; exit 1; "
        "else echo newer; fi"
    )
    with ThreadPoolExecutor() as pool:
        older = pool.submit(tool, wt, "run", "--timeout", "10", "--cmd", cmd)
        try:
            deadline = time.monotonic() + 5
            while not (wt / "first").exists():
                assert time.monotonic() < deadline, "older command did not start"
                time.sleep(0.01)
            assert tool(wt, "init", "--force").returncode == 0
            assert tool(wt, "run", "--cmd", cmd).returncode == 0
            (newer,) = state_of(wt)["suites"]
        finally:
            (wt / "finish").touch()
        assert older.result(timeout=5).returncode == 1

    assert state_of(wt)["suites"] == [newer]
    assert newer["exit"] == 0
    assert (wt / newer["log"]).read_text() == "newer\n"
    assert tool(wt, "check").returncode == 0


def test_git_does_not_block_another_writer(wt: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from tools import worktree_report as report

    lock_path = (wt / STATE_REL).with_suffix(".lock")
    lock_path.parent.mkdir(exist_ok=True)
    git = report._git

    def acquire_lock() -> None:
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    with ThreadPoolExecutor() as pool:

        def paused_git(path: Path, *args: str) -> str | None:
            # Hold each Git call until a second thread has taken the writer lock.
            pool.submit(acquire_lock).result(timeout=5)
            return git(path, *args)

        monkeypatch.setattr(report, "_git", paused_git)
        for args in (
            ["init"],
            ["note", "--not-done", "pending"],
            ["run", "--cmd", GREEN],
            ["write"],
        ):
            assert report.main([*args, "--worktree", str(wt)]) == 0


def test_state_update_locks_before_reading_and_replaces_snapshot(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    path = wt / STATE_REL
    with path.open() as reader, path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with ThreadPoolExecutor() as pool:
            try:
                note = pool.submit(tool, wt, "note", "--not-done", "second")
                with pytest.raises(TimeoutError):
                    note.result(timeout=0.5)
                state = state_of(wt)
                state["not_done"].append("first")
                put_state(wt, state)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            assert note.result(timeout=5).returncode == 0
        assert json.load(reader)["not_done"] == ["first"]
        assert state_of(wt)["not_done"] == ["first", "second"]


# ── the counts come from the log, and only from the log ─────────────────────


def test_run_derives_counts_from_the_verbatim_log(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    run = tool(wt, "run", "--cmd", GREEN, "--name", "tests")
    assert run.returncode == 0, run.stderr
    suite = state_of(wt)["suites"][0]
    assert suite["command"] == GREEN, "the command is stored verbatim"
    assert suite["counts"] == {"passed": 37, "skipped": 2}
    assert suite["exit"] == 0
    log = wt / suite["log"]
    assert log.exists(), "the raw output must be on disk, not only summarised"
    assert suite["log_sha256"] and len(suite["log_sha256"]) == 64
    assert tool(wt, "check").returncode == 0
    report = (wt / REPORT_NAME).read_text(encoding="utf-8")
    assert GREEN in report, "the report carries the command verbatim"


def test_a_lane_cannot_supply_its_own_counts(wt: Path) -> None:
    """The ruling's core requirement: 'ran 37' and 'wrote 37' must not be the same text."""
    help_text = tool(None, "run", "--help").stdout
    for forbidden in ("--passed", "--failed", "--skipped", "--counts", "--verified"):
        assert forbidden not in help_text, forbidden
    assert tool(wt, "init").returncode == 0
    rejected = tool(wt, "run", "--cmd", GREEN, "--passed", "37")
    assert rejected.returncode == 2, "an attempt to assert a count must be a usage error"


def test_only_the_summary_line_is_a_count(wt: Path) -> None:
    """A test that PRINTS '9 failed' must not become the lane's evidence."""
    assert tool(wt, "init").returncode == 0
    cmd = r"printf 'a test said 9 failed\n===== 5 passed in 1.00s =====\n'"
    assert tool(wt, "run", "--cmd", cmd).returncode == 0
    assert state_of(wt)["suites"][0]["counts"] == {"passed": 5}


def test_a_suite_longer_than_a_minute_still_yields_its_counts(wt: Path) -> None:
    """pytest appends `(0:07:33)` past one minute — a real, measured shape (453.21s run)."""
    assert tool(wt, "init").returncode == 0
    cmd = r"printf '346 passed, 1 skipped, 4 warnings in 453.21s (0:07:33)\n'"
    assert tool(wt, "run", "--cmd", cmd).returncode == 0
    assert state_of(wt)["suites"][0]["counts"] == {"passed": 346, "skipped": 1}


def test_a_command_without_counts_records_none_and_stays_valid(wt: Path) -> None:
    """A lint run has no counts — its evidence is the exit code plus the log."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", "echo lint clean; exit 0").returncode == 0
    assert state_of(wt)["suites"][0]["counts"] is None
    assert tool(wt, "check").returncode == 0


# ── a red suite is evidence, never a pass ───────────────────────────────────


def test_a_red_suite_is_valid_evidence_but_is_never_exit_zero(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", RED).returncode == 1, "run reports the suite's own failure"
    check = tool(wt, "check", "--json")
    assert check.returncode == 3, check.stdout
    payload = json.loads(check.stdout)
    assert payload["ok"] is False
    assert payload["failing_suites"] == 1
    assert payload["rules"] == [], "a red suite is recorded honestly, not a rule violation"


def test_a_zero_exit_that_reports_failures_is_refused(wt: Path) -> None:
    """Contradictory evidence is never read as green."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN_EXIT_RED_COUNTS).returncode == 0
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-exit-contradicts-counts" in check.stdout


# ── the log is the proof: it must exist, be unmodified, and match ───────────


def test_deleting_the_log_is_refused(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    (wt / state_of(wt)["suites"][0]["log"]).unlink()
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-log-missing" in check.stdout


def test_editing_the_log_is_refused(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    log = wt / state_of(wt)["suites"][0]["log"]
    with log.open("a", encoding="utf-8") as handle:
        handle.write("===== 99 passed in 1.00s =====\n")
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-log-hash-mismatch" in check.stdout


def test_a_gap_in_the_numbering_does_not_clobber_an_earlier_suite_log(wt: Path) -> None:
    """The next suite number comes from the MAXIMUM in use, not from the COUNT.

    Measured on #10474's own lane: its state held suites 1,2,3,4,6,7 (a gap at 5, left
    by an interrupted `run`), so `len(suites) + 1` re-minted **7** — the new command's
    output overwrote suite 7's log, and `check` re-derived the earlier suite's hash
    against that overwritten file and refused the whole report with
    `suite-log-hash-mismatch`. Honest evidence was reported INVALID by the instrument,
    and the merge path refuses on that verdict (agent-infra#2977).

    Vary the command prefix so distinct log slugs cannot mask a duplicate number
    by forcing a retry during exclusive log creation.
    """
    assert tool(wt, "init").returncode == 0
    # ⛔ DISTINCT COMMANDS, one per suite: three runs of the SAME verbatim command are a
    # re-run, which #4157 makes supersede the row it replaces (`superseded_suites`), so they
    # would not build the numbering gap this case is about.
    for name in ("one", "two", "three"):
        assert tool(wt, "run", "--cmd", f"echo {name}; {GREEN}", "--name", name).returncode == 0

    # Drop the middle ENTRY but keep its log: exactly what a lost suite leaves behind.
    state = state_of(wt)
    dropped = state["suites"].pop(1)
    put_state(wt, state)
    assert (wt / dropped["log"]).exists()

    assert tool(wt, "run", "--cmd", f"echo four; {GREEN}", "--name", "four").returncode == 0

    suites = state_of(wt)["suites"]
    numbers = [suite["n"] for suite in suites]
    assert numbers == [1, 3, 4]
    logs = [suite["log"] for suite in suites]
    assert len(set(logs)) == len(logs), f"two suites share one log file: {logs}"

    check = tool(wt, "check")
    assert check.returncode == 0, check.stdout


def test_a_retired_suites_number_is_never_re_minted(wt: Path) -> None:
    """A number that only a RETIRED row used still owns its log file.

    `_suite_numbers` takes the max across `suites` AND `superseded_suites` for exactly
    this shape: a state whose highest-numbered row was retired out of `suites` while its
    log stayed on disk (a hand-repaired state, or one written by a writer that retired
    last). Numbering from `suites` alone would re-mint that number and overwrite the
    retired row's log — the #10474 clobber, one list over. The tool's own call order
    (number first, then retire) already keeps the max above every retired row for states
    it writes itself, so this case builds the shape directly, which is the one the code
    claims to cover.
    """
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", f"{GREEN}; echo one", "--name", "one").returncode == 0
    assert tool(wt, "run", "--cmd", f"{GREEN}; echo two", "--name", "two").returncode == 0

    state = state_of(wt)
    retired = state["suites"].pop()  # the HIGHEST number, retired out of `suites`
    retired_log = wt / retired["log"]
    retired_bytes = retired_log.read_bytes()
    state["superseded_suites"] = [retired]
    put_state(wt, state)

    assert tool(wt, "run", "--cmd", f"{GREEN}; echo three", "--name", "three").returncode == 0

    suites = state_of(wt)["suites"]
    numbers = [suite["n"] for suite in suites]
    assert suites[-1]["n"] > retired["n"], (
        "the new run re-minted a number a retired row still owns, so its log is "
        f"overwritten: {numbers} vs retired {retired['n']}")
    assert len(set(numbers)) == len(numbers), f"duplicate suite number(s): {numbers}"
    assert retired_log.read_bytes() == retired_bytes, "a retired row's log was overwritten"
    assert tool(wt, "check").returncode == 0


def test_counts_edited_in_the_state_are_refused_by_re_derivation(wt: Path) -> None:
    """'wrote 37' vs 'ran 37': the numbers are re-derived from the log, so an edit is caught.

    LIMIT, stated rather than implied: a lane that rewrites the log, THEN its sha256, THEN
    the recorded counts produces an internally consistent artifact that nothing on this
    disk can distinguish from a real run — that residual is the merge gate's fresh-context
    reviewer (`agent-infra#2977`), not this checker's. What IS closed here is the naive
    case this issue measured: numbers asserted in a report with no output behind them.
    """
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", RED).returncode == 1
    state = state_of(wt)
    state["suites"][0]["counts"] = {"passed": 42}
    state["suites"][0]["exit"] = 0
    put_state(wt, state)
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-counts-differ" in check.stdout


def test_editing_the_markdown_to_claim_green_is_refused(wt: Path) -> None:
    """The human-readable half is tamper-evident: the numbers a reviewer reads are the recorded ones."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", RED).returncode == 1
    report = wt / REPORT_NAME
    text = report.read_text(encoding="utf-8")
    report.write_text(text.replace("| 1 | 1 |", "| 1 | 0 |").replace("1 failed", "0 failed"),
                      encoding="utf-8")
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "report-digest-mismatch" in check.stdout


def test_a_fresh_render_keeps_the_digest_valid(wt: Path) -> None:
    """Every legitimate re-render refreshes the seal — the rule can never false-block a lane."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    assert tool(wt, "write").returncode == 0
    assert tool(wt, "note", "--not-done", "could not run the docker lane").returncode == 0
    assert tool(wt, "check").returncode == 0


def test_a_hand_written_report_is_refused(wt: Path) -> None:
    """The artifact must be produced by the tool; a prose report is exactly a claim."""
    (wt / REPORT_NAME).write_text(
        "# WORKTREE-REPORT\n\n## Files changed\n\n- a.txt\n\n## Suites run\n\n"
        "37 passed, tests are green, verified.\n\n## Could not do\n\nnothing\n",
        encoding="utf-8",
    )
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "state-missing" in check.stdout


def test_an_unfinished_suite_is_refused(wt: Path) -> None:
    """A lane killed mid-suite leaves the command on disk — and no verdict to merge on."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    state = state_of(wt)
    state["suites"][0]["exit"] = None
    put_state(wt, state)
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-incomplete" in check.stdout


def test_a_killed_suite_is_superseded_by_a_green_re_run_of_the_same_command(
        wt: Path) -> None:
    """The RESUMED-LANE case, which is the one the artifact exists for.

    A lane killed at its cap leaves `exit: None` records (`test_an_unfinished_
    suite_is_refused` is that half). The lane that picks the worktree up re-runs
    those exact commands — and it used to be unable to produce a valid report at
    all: the stale killed record held `check` at exit 1 however green every
    re-run was, so the merge path refused a report whose every command had real
    captured evidence (measured on tortoise#10452: 3 killed records from a
    predecessor lane, 5 completed re-runs, verdict still INVALID).

    FAIL-ON: drop `_superseded_by_later_run` and the PRE-FIX arm below returns 1 again;
    the pair keeps it from becoming "incomplete records are fine now" — a re-run of a
    DIFFERENT command supersedes nothing.

    ⛔ TWO ARMS, because the writer changed (#4157). A state written by TODAY's writer never
    carries both rows in `suites` (the re-run MOVES the killed row to `superseded_suites`,
    which is the first arm), but a state file written by the PRE-#4157 writer still does —
    files on disk are never migrated — and `check` must keep grading that shape. The second
    arm builds that shape directly, so the predicate stays pinned rather than passing for a
    reason it no longer owns."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    state = state_of(wt)
    state["suites"][0]["exit"] = None  # the killed runner's record
    put_state(wt, state)
    assert tool(wt, "check").returncode == 1  # …and nothing re-ran it yet

    # A DIFFERENT command finishing does NOT supersede it.
    other = r"printf 'ok\n===== 2 passed in 0.10s =====\n'"
    assert tool(wt, "run", "--cmd", other).returncode == 0
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "suite-incomplete:suite-1" in check.stdout

    # The SAME command, completed, does — and then the report is valid.
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    check = tool(wt, "check")
    assert check.returncode == 0, check.stdout
    assert "suite-incomplete" not in check.stdout
    assert "37 passed" in (wt / REPORT_NAME).read_text(encoding="utf-8")

    # ⛔ THE PRE-FIX STATE SHAPE: both rows in `suites` (what an older writer left on disk).
    legacy = state_of(wt)
    killed = dict(legacy["suites"][0], n=99, exit=None)
    legacy["suites"].insert(0, killed)
    put_state(wt, legacy)
    legacy_check = tool(wt, "check")
    assert legacy_check.returncode == 0, (
        "a state written before #4157 still holds the killed row AND its later completed "
        f"re-run in `suites`; `check` must grade it (measured, real tool): {legacy_check.stdout}")
    assert "suite-incomplete" not in legacy_check.stdout


def test_a_corrupt_state_is_reported_not_silently_trusted(wt: Path) -> None:
    """A record this tool cannot read is refused by `check` and replaced LOUDLY by `run`."""
    assert tool(wt, "init").returncode == 0
    (wt / STATE_REL).write_text("{not json", encoding="utf-8")
    check = tool(wt, "check")
    assert check.returncode == 1, check.stdout
    assert "state-malformed" in check.stdout
    run = tool(wt, "run", "--cmd", GREEN)
    assert run.returncode == 0, run.stderr
    assert "unreadable" in run.stderr, "replacing a corrupt record must not be silent"


# ── the report is about the lane, not about itself ──────────────────────────


def test_the_tools_own_artifacts_are_not_listed_as_lane_changes(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    (wt / "b.py").write_text("new\n", encoding="utf-8")
    assert tool(wt, "write").returncode == 0
    report = (wt / REPORT_NAME).read_text(encoding="utf-8")
    files_section = report.split("## Files changed")[1].split("## Suites run")[0]
    assert "b.py" in files_section, "an untracked new file IS a lane change"
    assert "a.txt" not in files_section, "a.txt is unmodified against the base"
    assert REPORT_NAME not in files_section, "the report must not list itself"
    assert ".worktree-report" not in files_section, "its own state is not a lane change"


def test_published_files_keep_a_readable_mode(wt: Path) -> None:
    """Atomic publication must not narrow the artifacts to owner-only (#7957 H2).

    mkstemp creates 0o600 and `os.replace` carries that mode onto the published path,
    so a non-owner reader that could read the pre-change 0o644 report would fail later.
    """
    old_umask = os.umask(0o022)
    try:
        assert tool(wt, "init").returncode == 0
    finally:
        os.umask(old_umask)
    for rel in (REPORT_NAME, STATE_REL):
        assert (wt / rel).stat().st_mode & 0o777 == 0o644, rel

    # An overwrite keeps the mode the file already had, as Path.write_text did.
    markdown = wt / REPORT_NAME
    markdown.chmod(0o640)
    assert tool(wt, "write").returncode == 0
    assert markdown.stat().st_mode & 0o777 == 0o640


def test_overlapping_publication_omits_temporary_files(
    wt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from tools import worktree_report as report

    assert tool(wt, "init").returncode == 0
    replace = report.os.replace
    files_changed = report.files_changed
    publishing, collected = Event(), Event()
    markdown = wt / REPORT_NAME

    def pause_replace(src: Path, dst: Path) -> None:
        if dst == markdown and not publishing.is_set():
            publishing.set()
            assert collected.wait(timeout=5)
        replace(src, dst)

    def collect(path: Path, base: str) -> list[tuple[str, str]]:
        rows = files_changed(path, base)
        collected.set()
        return rows

    monkeypatch.setattr(report.os, "replace", pause_replace)
    args = ["write", "--worktree", str(wt)]
    with ThreadPoolExecutor() as pool:
        first = pool.submit(report.main, args)
        assert publishing.wait(timeout=5)
        (wt / "real.py").touch()
        monkeypatch.setattr(report, "files_changed", collect)
        assert report.main(args) == 0
        assert first.result(timeout=5) == 0

    files = markdown.read_text().split("## Files changed")[1].split("## Suites run")[0]
    assert "real.py" in files
    assert files.count("??") == 1, files


def test_notes_render_in_the_could_not_do_section(wt: Path) -> None:
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "note", "--not-done", "docker lane unavailable").returncode == 0
    report = (wt / REPORT_NAME).read_text(encoding="utf-8")
    could_not = report.split("## Could not do")[1]
    assert "docker lane unavailable" in could_not


def test_a_moved_head_is_a_warning_not_a_failure(wt: Path) -> None:
    """Staleness is reported for the consumer to judge; it does not silently invalidate."""
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    (wt / "c.txt").write_text("later\n", encoding="utf-8")
    _git(wt, "add", "c.txt")
    _git(wt, "commit", "-m", "later")
    check = tool(wt, "check", "--json")
    payload = json.loads(check.stdout)
    assert payload["head_moved_since_write"] is True
    assert check.returncode == 0, check.stdout


def test_count_regex_stays_the_single_authority() -> None:
    """Two parsers for pytest counts is how a report and CI disagree about 'passed'."""
    sys.path.insert(0, str(REPO_ROOT))
    from tools.ci_timing import COUNT_RE as fleet_count_re
    from tools.worktree_report import COUNT_RE

    assert COUNT_RE.pattern == fleet_count_re.pattern


# ── a timed-out suite is a TREE, and killing only the shell makes a false INVALID ──


def test_a_timed_out_suite_kills_its_descendants_so_the_log_stops_moving(
        wt: Path, tmp_path: Path) -> None:
    """The instrument's own failure mode, reproduced and pinned (#10220/#2977).

    ⛔ WHAT WENT WRONG, MEASURED. `run --timeout` used `subprocess.run(timeout=)`, which
    kills only the DIRECT child — the `sh -c` wrapper. A suite is a tree
    (`sh` → `uv run` → `pytest` → workers), so the grandchildren survived the timeout,
    kept the log's file descriptor open and KEPT WRITING. The hash recorded at timeout
    time then no longer matched the file, and `check` reported
    `suite-log-hash-mismatch` — an INVALID verdict, and the merge path refuses on it,
    against a lane whose only fault was running a suite too big for its budget.
    Measured 2026-12-01: `uv run pytest` (pid 2161327) and its pytest child (2161492)
    were still alive 1 h 46 m after a 5400 s timeout.

    The assertion is the CONSEQUENCE, not the mechanism: a grandchild that would keep
    appending must be dead, and the report must verify. A `sleep`-based tree is the
    smallest reproduction of the shape — `sh -c` parent, a writer below it.
    """
    marker = tmp_path / "late-writes.txt"
    # The outer shell spawns a BACKGROUND writer (a grandchild, exactly like `uv` is to
    # `sh`) that appends forever, then sleeps. Killing only the outer shell leaves the
    # writer alive; killing the group stops it.
    command = (
        f"( while true; do printf 'x' >> {marker}; sleep 0.05; done ) & sleep 300"
    )
    state = tool(wt, "run", "--cmd", command, "--timeout", "2")
    assert state.returncode == 124, (
        f"a timed-out suite must exit 124, got {state.returncode}: {state.stdout}")
    entry = state_of(wt)["suites"][-1]
    assert entry["exit"] == 124, entry
    # ⛔ THE PIN: no writer survives the timeout. Sampled twice, because the defect was
    # that a writer appends LATER — the log looked complete at timeout time and grew
    # after the hash was taken.
    settled = marker.stat().st_size if marker.exists() else 0
    import time as _time

    _time.sleep(0.6)
    after = marker.stat().st_size if marker.exists() else 0
    assert after == settled, (
        "a descendant of the timed-out suite is STILL WRITING after `run` returned — "
        f"the log grew from {settled} to {after} bytes. `check` would record "
        "`suite-log-hash-mismatch` and refuse a lane that did nothing wrong (#10220).")
    verdict = tool(wt, "check")
    assert verdict.returncode in (0, 3), (
        f"a timed-out suite is VALID EVIDENCE (red, never invalid), got "
        f"{verdict.returncode}: {verdict.stdout}")


def test_a_superseded_rows_stale_log_hash_cannot_invalidate_the_report(wt: Path) -> None:
    """A lane must be able to REPAIR its own report by re-running the command.

    ⛔ THE DEAD END THIS CLOSES. A timeout used to kill only the shell and leave the
    suite's descendants writing to the log (`_kill_process_group` now kills the group),
    so a row written BEFORE this fix has a `log_sha256` that does not match its file.
    `suite-log-hash-mismatch` is an INVALID verdict — and the merge path refuses on it —
    but the remedy an honest lane has (run the same command again) did not clear it:
    the stale row was still graded, so the report stayed INVALID forever. That is
    exactly the permanent refusal this file's own `_superseded_by_later_run` exists to
    prevent for `suite-incomplete`; a hash mismatch is the same situation, so it uses
    the same predicate.

    The pair: the same report is INVALID while the bad row is UNSUPERSEDED, and valid
    once a later run of the same command completes — the log corruption is unchanged
    in both halves, so the only variable is the supersede.

    ⛔ TWO ARMS, because the writer changed (#4157). A state written by TODAY's writer
    never holds both rows in `suites` (the re-run MOVES the stale row into
    `superseded_suites`, where `check` no longer grades it — the last arm below), but a
    state file written by the PRE-#4157 writer does, and files on disk are never
    migrated. Without the pre-fix arm the `suite-log-hash-mismatch` skip at the
    `_superseded_by_later_run` site is unpinned: measured, deleting it leaves this whole
    file green, and the lanes it repairs (a stale hash from the pre-
    `_kill_process_group` writer) go back to a permanent INVALID.
    """
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    log = wt / state_of(wt)["suites"][-1]["log"]
    with log.open("a", encoding="utf-8") as handle:
        handle.write("bytes written after the hash was taken\n")

    # (a) unsuperseded ⇒ the mismatch is a real INVALID (the arm is not inert).
    alone = tool(wt, "check", "--json")
    assert alone.returncode == 1, alone.stdout
    assert "suite-log-hash-mismatch:suite-1" in alone.stdout, alone.stdout

    # (b) the SAME report, with a later completed run of the same command ⇒ valid.
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    repaired = tool(wt, "check", "--json")
    assert repaired.returncode in (0, 3), (
        "re-running the command did not supersede the stale row, so an honest lane "
        f"can never clear its own INVALID: {repaired.stdout}")
    assert "suite-log-hash-mismatch" not in repaired.stdout, repaired.stdout

    # (c) THE PRE-FIX STATE SHAPE: the stale row and its later completed re-run BOTH in
    # `suites`, which is what an older writer left on disk. `check` must still grade it.
    legacy = state_of(wt)
    legacy["suites"] = list(legacy["superseded_suites"]) + legacy["suites"]
    legacy["superseded_suites"] = []
    put_state(wt, legacy)
    legacy_check = tool(wt, "check", "--json")
    assert legacy_check.returncode in (0, 3), (
        "a state written before #4157 holds the stale-hash row AND its later completed "
        f"re-run in `suites`; `check` must grade it: {legacy_check.stdout}")
    assert "suite-log-hash-mismatch" not in legacy_check.stdout, legacy_check.stdout


# ── #4157 (P0): the gate's own printed remedy must CONVERGE ──────────────────
# The merge gate refuses a report whose evidence finished at or before the merging
# commit, and its code-4 remedy is "re-run the suites AT THE HEAD through the tool,
# `run --cmd <the exact command>` for each suite". `run` used to only APPEND, so the
# pre-head row stayed in `suites`, the gate's per-suite `any()` kept reading it, and the
# refusal was PERMANENT: measured on tortoise PR #15098 at 8312800794 — `VERDICT=STALE
# reason=evidence-not-produced-after-the-merging-commit`, `rc=4`, no `ai-review-gate`,
# one lane consumed per pass. These two cases pin the tool half of that contract.


def test_a_rerun_supersedes_the_row_it_replaces_and_keeps_its_log(wt: Path) -> None:
    """The remedy converges: one CURRENT row per command, the old one kept as audit trail.

    Asserted at the grain the gate reads — `state["suites"]` — because that list IS the
    current statement of the lane's evidence. A pre-head row left in it is what made the
    remedy unable to ever converge.
    """
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN).returncode == 0
    first_log = wt / state_of(wt)["suites"][0]["log"]

    assert tool(wt, "run", "--cmd", GREEN).returncode == 0

    state = state_of(wt)
    assert [suite["n"] for suite in state["suites"]] == [2], (
        "the re-run must REPLACE the row it re-ran as current evidence, not stack a second "
        f"one beside it — the merge gate grades every row in `suites`: {state['suites']}")
    (old,) = state["superseded_suites"]
    assert (old["n"], old["superseded_by"]) == (1, 2), old
    assert old["finished_at"], "the audit trail keeps the evidence it recorded"
    assert first_log.exists(), "retiring a row must never delete the output behind it"

    # The rendered report shows the audit trail, and `check` still verifies the seal.
    report = (wt / REPORT_NAME).read_text(encoding="utf-8")
    assert "## Superseded re-runs" in report, report
    assert tool(wt, "check").returncode == 0


def test_a_failing_suite_rerun_green_retires_the_red_row(wt: Path) -> None:
    """The gate's OTHER non-converging remedy converges too (rc=3, RED).

    `lane-report-gate.sh` refuses with `RED … reason=recorded-suites-did-not-pass` (rc=3)
    when any row in `suites` records a non-zero exit, and its remedy is again a re-run of
    the failing command. A red row left in `suites` therefore held the report INVALID after
    an honest green re-run — the same category-A loop #4157 is about, one arm over — so a
    re-run must retire a RED row exactly as it retires a killed one.

    The key is still the byte-identical command, so this does not become "any green run
    clears a red suite": the anti-laundering case above covers the opposite direction.
    """
    assert tool(wt, "init").returncode == 0
    # A command whose exit depends on the TREE, exactly like a real suite: red until the
    # lane fixes the code, then green — run twice with no edit to the command itself.
    command = f"test -f {wt / 'fixed'} && {GREEN}"
    assert tool(wt, "run", "--cmd", command).returncode == 1, "run reports the suite's failure"

    red = tool(wt, "check")
    assert red.returncode == 3, f"a recorded red suite is not red evidence: {red.stdout}"

    (wt / "fixed").write_text("\n", encoding="utf-8")
    assert tool(wt, "run", "--cmd", command).returncode == 0

    state = state_of(wt)
    assert [(suite["n"], suite["exit"]) for suite in state["suites"]] == [(2, 0)], (
        "the green re-run must REPLACE the red row it re-ran — the gate refuses while any "
        f"row in `suites` records a non-zero exit: {state['suites']}")
    (old,) = state["superseded_suites"]
    assert (old["n"], old["exit"], old["superseded_by"]) == (1, 1, 2), old
    assert tool(wt, "check").returncode == 0, "the repaired report must now be VALID"


def test_a_reused_label_over_a_different_command_does_not_supersede(wt: Path) -> None:
    """The anti-laundering guard on the KEY: a label is reusable, the command is the action.

    If supersession keyed on `--name` instead, a lane could retire a real pre-head suite by
    re-running a trivial command under the same label — the exact hole the gate's `any()`
    arm exists to close, reopened by the fix. A DIFFERENT command supersedes nothing.
    """
    assert tool(wt, "init").returncode == 0
    assert tool(wt, "run", "--cmd", GREEN, "--name", "smoke").returncode == 0
    assert tool(wt, "run", "--cmd", "printf 'ok\n'", "--name", "smoke").returncode == 0

    state = state_of(wt)
    assert [suite["n"] for suite in state["suites"]] == [1, 2], (
        "a different command under a reused label must NOT retire the earlier suite: "
        f"{state['suites']}")
    assert state["superseded_suites"] == []
