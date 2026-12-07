"""#9984 — the required check's predicate: "did THIS PR introduce a failure?".

`python-ci-gate` is a single required check aggregating every shard, and its old
predicate was "does anything fail anywhere?". One pre-existing trunk red therefore
red'd the required check for EVERY PR in the repo (measured 2026-10-25: `main` green in
26 of 27 Python CI jobs, one red in `tests/test_cache_projection_live.py` — #9979 —
red'd all 11 open PRs, merge rate zero for ~8 hours). The rail already computes the
right predicate and exempts a failure main itself has; the gate asked a different
question about the same tree.

So the gate does not get a predicate of its own. It assembles the SAME two inputs the
rail feeds and hands them to the SAME decision function — `.github/scripts/
new-failure-gate.py` drives `scripts/ci-failure-set.sh` and `scripts/ci_exemption.py`
(#3756), which live in agent-infra behind the machine-local `scripts/` pointer
(#9475). Off a developer host that pointer is absent, so the decision cases below skip
with an ANNOUNCED reason (the `tests/test_pytest_attribution.py` pattern); the
fail-closed cases need no rail and always run.

WHAT THESE CASES PIN, against #9984's own acceptance list:
  * a PR whose only failures are main's pre-existing reds PASSES, naming them;
  * a PR that introduces one new failing test FAILS, naming it;
  * an unreadable baseline FAILS CLOSED (pointed at a nonexistent run / an empty
    window / an unwritten counters report);
  * a "quarantine" stops applying: the exemption IS the shared decision's own
    (main's id + an overlapping signature + main's row measured over >= min_runs), so
    when main heals the same PR failure becomes NEW and blocks;
  * the rail and the gate AGREE on the same fixture, proven by running the rail's own
    `decide` CLI and the gate over one fixture and comparing verdicts;
  * a leg that never ran is never exemptible (cancelled / no failing job in the
    listing / empty log is UNMEASURED, never CLEAN).

TWO HALVES, TWO KINDS OF EVIDENCE (#10202 review 5). The exempting half needs the real
shared decision, so those cases announce a SKIP when agent-infra is not checked out. The
BLOCKING half — `decide` says BLOCK ⇒ the required check FAILS — is pinned by cases that
need no rail at all (a stand-in CALLEE, `_decision_stub`), so it executes on every CI
runner. Which kind a case is, is stated in its own block, never inferred from a green run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fork_guard import without_fork_guard

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / ".github" / "scripts" / "new-failure-gate.py"
EXEMPTION_PY = REPO / "scripts" / "ci_exemption.py"

#: sha256 of `.github/scripts/new-failure-gate.py` — the file that AUTHORS the required
#: check's verdict (#10202 review 5, issue 1).
#:
#: ⛔ WHY A WHOLE-FILE DIGEST. `python-ci-gate` DELEGATES every deferrable `failure` to
#: `ci-introduced-failure` and reads that job's `success` as the certification, so this
#: module now authors the required check — and it sat outside EVERY pin. The repo
#: already treats exactly that as unacceptable for the aggregate's own step —
#: and did so with a pin (`tests/test_capstone_preregistration_9075.py`, #9075: "a
#: step in that job can export `BASH_ENV` and make the required check exit 0 over a
#: red leg") until that CI-shape pin was deleted as a re-cut treadmill. The property
#: is unchanged, and its live owner is
#: `tests/test_ci_selection.py::test_the_capstone_gate_and_the_required_aggregate_cannot_be_silenced`
#: (that test refuses an `env:`/`shell:`/`continue-on-error:` hook on the aggregate's one
#: step, and a second invoking step anywhere); this digest is the second half, and it covers
#: a DIFFERENT file (the verdict's author, not the workflow step). The blocking path is
#: pinned by execution (the `_decision_stub` cases below run in CI), so this digest is
#: the second half: it makes every edit to the verdict's author DELIBERATE rather than
#: silent, which is the property the `core` leg alone cannot give (`core` runs in the
#: `test` leg, and `test` is itself a deferrable leg — the module's own regression signal
#: would be adjudicated by the module under regression).
#:
#: Re-cut with: `sha256sum .github/scripts/new-failure-gate.py` after reading the diff.
#:   #9984 — first cut, from #10202 (the module as landed, 658 lines).
#:   #10289 — re-cut: the LEG dimension of measuredness (`main_leg_coverage`) — a leg main
#:            never EXECUTED is UNMEASURED, never clean. Nothing in the decision changed.
#:   #10564 (c561c2edc) — re-cut: the leg-coverage claim is scoped to the runs the probe
#:            actually READ (`no EXAMINED run executed this leg`), and the counter
#:            shortcut is documented as sufficient-not-necessary for a green run.
#:   #10564 (cfbd25685) — re-cut: the refusal NAMES the executed set, generated from
#:            `_EXECUTED_CONCLUSIONS` (`", ".join(sorted(...))`) so the words cannot drift
#:            from the constant.
#:   #10564 (91188fcfa) — re-cut: the MODULE's non-executing states are marked `e.g.`
#:            ILLUSTRATIVE (not exhaustive) and include `startup_failure` — the module's
#:            own `_UNCERTIFIABLE_CONCLUSIONS` member and the shape the probe most often
#:            reads; enumerating all six as final would re-seal the claim this line of
#:            review removed.
#:   #10564 (ebf0b5e6a) — this file only, so the digest is UNCHANGED from 91188fcfa:
#:            the test now also pins the `e.g.` / ILLUSTRATIVE MARKERS (until then a
#:            mutation that dropped them passed), and the history block was re-attributed
#:            line by line.
#:   #10564 (provenance-read wrap) — re-cut IN THE SAME COMMIT as the change it
#:            describes: `main_leg_coverage` now wraps its provenance read
#:            (`OSError`/`UnicodeDecodeError` -> `Unmeasured`), because an unreadable
#:            run set escaped `main()` as a traceback and exited 1 — the code that
#:            means "NEW FAILURE — introduced by this PR". This is the ONE re-cut that
#:            changes control flow (a `try/except` around an existing read); it adds no
#:            branch on a verdict, no exit code, and no polarity change.
#:   #10564 (usage seam inventory) — re-cut IN THE SAME COMMIT: the module's USAGE
#:            block now lists `--main-jobs-dir` as the third test seam and says it is
#:            not optional for a no-network run (without it the leg dimension calls
#:            `gh`). Docstring only — no executable line moved.
#:   #10564 (UP037 lint) — re-cut IN THE SAME COMMIT, as a LINT fix rather than a review
#:            one: `main_leg_coverage(runner: "Runner", …)` carried an unnecessary
#:            quoted annotation. The module has `from __future__ import annotations`
#:            (line 85), so the quotes changed nothing at runtime, `Runner` is defined
#:            above the function (line 213) so no forward reference needed them — but
#:            `ruff check .` reds UP037 on them, and that redded the REQUIRED
#:            `agent-infra-ci / lint` check on this PR's first head while every verdict
#:            case stayed green. Unquoted; no executable behaviour moved.
#:            No logic change in any other re-cut: no new branch, no exit-code change,
#:            no polarity change.
#:   #10564 (green-run shortcut) — re-cut IN THE SAME COMMIT: a `success` main run no
#:            longer credits EVERY leg. `python-ci-gate` reds a `skipped` leg whose
#:            selector is anything but `false`, so a run-level counter can only prove the
#:            UNCONDITIONAL rows (`-`), never a diff-gated one the selector may DECLINE —
#:            a declined leg that is skipped still passes the aggregate. The shortcut now
#:            credits `_UNCONDITIONAL_LEGS` only and the rest are PROBED; the basis is
#:            returned PER LEG. Verdict direction (fail-closed, exit 2) is unchanged.
#:   #13513 (budget) — re-cut IN THE SAME COMMIT: `Runner` gained the two bounds
#:            (`NFG_SUBPROCESS_TIMEOUT` per call, `NFG_TOTAL_BUDGET_S` across calls, both
#:            env-read at construction, a malformed value UNMEASURED) and the hardcoded
#:            `timeout=300` at both subprocess sites now asks `_bound()`. This ADDS a
#:            refusal path (an exhausted budget) and NARROWS nothing: every existing exit
#:            code keeps its meaning and a timeout is still UNMEASURED, never CLEAN. The
#:            job cap moved 15 -> 25 in the same change so the budget's own bound is
#:            reached before the runner's. Measured: the main-rate sweep exceeded 300 s on
#:            run 44308191683 attempt 2 and red'd the REQUIRED check over a tree it could
#:            certify.
#:   #15431 follow-up (ruff gate) — re-cut IN THE SAME COMMIT: `_UNCONDITIONAL_LEGS`
#:            gained `ruff`, the always-on lint leg added to the required aggregate. The
#:            verdict DIRECTION is untouched (fail-closed, exit 2 unchanged); the constant
#:            is re-cut because a leg joined the set the green-run shortcut may credit.
#:            Why that leg exists is in `python-ci.yml`'s `ruff` job header.
_GATE_MODULE_SHA256 = "b34f9583892d276f09eb8ec0346aecca8fed0ecb0c34b12f1bca419445db5d4c"

#: The shared decision, reached through the machine-local `scripts/` pointer
#: (`$AGENT_INFRA_PATH`, gitignored, NOT tracked — #9475). Missing off a developer box
#: that has never run `tools/link_agent_infra_scripts.py`, which is why the cases that
#: need it are skipped LOUDLY rather than deleted.
RAIL_AVAILABLE = EXEMPTION_PY.is_file()
RAIL_ABSENT_REASON = (
    "agent-infra rail not checked out: `scripts/ci_exemption.py` is reached through the "
    "machine-local `scripts/` pointer (#9475: gitignored, NOT tracked — materialised from "
    "$AGENT_INFRA_PATH by `tools/link_agent_infra_scripts.py`). The rail-and-gate "
    "agreement cases need the SHARED decision, and a vendored stand-in would be the "
    "second implementation #9984 constraint 7 forbids — so this skips instead of "
    "asserting against a copy. ⛔ AND NO CI JOB RUNS THEM: `python-ci.yml` is "
    "self-contained BY DECISION (#555 — no `scripts`/`agent-infra` symlink resolves on "
    "the runner), and the only job that checks agent-infra out (`ci-introduced-failure`, "
    "at `.ci-predicate`) runs no pytest at all. So on CI these cases SKIP BY NAME and a "
    "green leg means 'the structural pins held', never 'the decision path ran' — the "
    "wording `tests/test_pytest_attribution.py` uses for the same layer. This file used "
    "to claim the opposite ('the gate itself is exercised with the real module in CI'), "
    "which no job makes true (#10202 review 4)."
)


# ── fixtures: a realistic capture, not a synthetic one ──────────────────────
#
# ⛔ THE SHAPE IS THE PRODUCTION SHAPE (#10202 review 4). The gate reads its logs from
# `gh api repos/<r>/actions/jobs/<id>/logs`, which stamps EVERY line with a bare
# ISO-8601 instant (BOM on the first) — so a fixture of bare `FAILED` lines is text the
# endpoint never produces, and a defect in the fetch/de-stamp path stays invisible to
# every case built on it. That is exactly how the P0 below shipped green.
_ENDPOINT_STAMP = "2026-10-28T04:05:52.3005076Z"


def _api_capture(bare: str, *, stamp: str = _ENDPOINT_STAMP) -> str:
    """`bare` as the jobs endpoint delivers it: a `<ts>Z ` stamp on every line.

    Byte-for-byte the shape captured from job `122612288295` (#10202):
    `\ufeff2026-10-28T03:45:23.2665707Z Current runner version: '2.338.0'`.
    """
    return "".join(("\ufeff" if index == 0 else "") + stamp + " " + line
                   for index, line in enumerate(bare.splitlines(keepends=True)))


# The shape matters. `ci_exemption.py signatures` derives an id's SIGNATURE from
# pytest's failure block (`E   <ExceptionType>: …`) and the `FAILED <nodeid> - <detail>`
# short summary — a capture carrying only a bare `FAILED` line yields an UNSIGNED id,
# which the decision blocks. A fixture of bare `FAILED` lines would therefore have
# "proved" only the block path and never the exemption. Verified against the real
# module: both doors report ids=1 signed=1 on this text.
_BARE_MAIN_RED_LOG = """\
tests/test_cache_projection_live.py::test_a FAILED [ 10%]

=================================== FAILURES ===================================
_______________________________ test_a ________________________________

    def test_a():
>       assert row["id"] == expected
E       KeyError: 'id'

tests/test_cache_projection_live.py:42: KeyError
=========================== short test summary info ============================
FAILED tests/test_cache_projection_live.py::test_a - KeyError: 'id'
========================= 1 failed, 99 passed in 12.34s ========================
"""

_BARE_NEW_LOG = """\
tests/test_other.py::test_brand_new FAILED [ 20%]

=================================== FAILURES ===================================
_______________________________ test_brand_new ________________________________

    def test_brand_new():
>       assert 1 == 2
E       AssertionError: this PR broke it

tests/test_other.py:11: AssertionError
=========================== short test summary info ============================
FAILED tests/test_other.py::test_brand_new - AssertionError: this PR broke it
========================= 1 failed, 50 passed in 5.00s ========================
"""

#: The decision fixtures are the TEXT THE ENDPOINT DELIVERS, not the text the runner
#: wrote: every line stamped, first line BOM-prefixed (#10202 review 4). A fixture
#: without the stamp cannot see a defect in the fetch/de-stamp path — which is how the
#: `signatures` door defect below shipped green.
MAIN_RED_LOG = _api_capture(_BARE_MAIN_RED_LOG)
NEW_LOG = _api_capture(_BARE_NEW_LOG)

#: main's baseline tables, in the shared producers' own wire formats
#: (`--main-union-rates` 3 columns, `--main-union-signatures` 2 columns). main is red
#: for `test_a` at 8/10 over a 10-run window, with the same signature the PR's log
#: yields — exactly the #9979 shape.
MAIN_RATES = "tests/test_cache_projection_live.py::test_a\t8\t10\n"
MAIN_SIGS = "tests/test_cache_projection_live.py::test_a\tKeyError: 'id'\n"

#: A PYTHON-PATH PARAMETER — the shape the rate door EXCLUDED (agent-infra#3690).
#: `tests/test_entry_point_python_guard.py` is parametrised over `tools/*.py`, so its
#: failure ids carry `/` and `.` INSIDE the `[...]`. This id is the one measured on
#: PR #11508: main itself red on it (1/20), an unrelated diff on the PR, and the
#: predicate reporting main's own red as "introduced by this PR".
PATH_PARAM_ID = (
    "tests/test_entry_point_python_guard.py::"
    "test_entry_point_guards_the_interpreter_before_its_imports[tools/build_site_icons.py]"
)


def _jobs(*rows: tuple[int, str, str]) -> str:
    """A recorded jobs listing, in the `gh api --paginate --jq '.jobs[]'` JSONL shape."""
    return "".join(json.dumps({"id": i, "name": n, "conclusion": c}) + "\n"
                   for i, n, c in rows)


#: The default main-window run id (`Sandbox.env`'s provenance default names it).
_MAIN_RUN = "2001"

#: A main-window run that executed the FULL matrix — the push lane's shape. `python-ci.yml`
#: is `on: push: branches:[main]` + `pull_request`, and `push` selects `tools/ci_selection`'s
#: `_full_selection` (`slow_run`/`carve_out_run` true), so every leg runs. The rail fixtures
#: below are about the shared DECISION, not the leg dimension — but the leg dimension puts
#: its question first and refuses a window it cannot measure, so their recorded window has
#: to be one the producer could actually emit: an examined failing run whose own listing
#: shows each leg EXECUTED (this is what makes a diff-gated leg coverable at all — a
#: run-level counter never credits one, #10564 review P1).
_MAIN_PUSH_RUN_JOBS = _jobs(
    (1, "changes", "success"),
    (2, "manifest-integrity", "success"),
    (3, "workflow-lint", "success"),
    (4, "test (a)", "success"),
    (5, "test (d)", "success"),
    (6, "test (g)", "success"),
    (7, "test-slow (d)", "success"),
    (8, "test-carve-out (b)", "success"),
    (9, "test-concurrency-falkor", "success"),
    (10, "packs-compile", "success"),
    (11, "test-track-b", "success"),
    (12, "test-d14-hosted-api", "success"),
    (13, "test-record-postgres", "success"),
    (14, "surface-guard", "success"),
    (15, "ci-introduced-failure", "success"),
)


_STUB = """#!/usr/bin/env bash
# A recorded stand-in for `ci-failure-set.sh` (the rail's main-side producer). The
# REAL producer calls the GitHub API; the gate's comparison logic is what is under
# test here, and its wire formats are pinned by the shared module's own parsers.
set -u
mode=""; report=""; prov=""
while [ $# -gt 0 ]; do
  case "$1" in
    --main-union-rates) mode=rates; shift 2 ;;
    --main-union-signatures) mode=sigs; shift 2 ;;
    --runs-report) report="${2:-}"; shift 2 ;;
    --provenance) prov="${2:-}"; shift 2 ;;
    *) shift ;;
  esac
done
if [ -n "$report" ] && [ "${STUB_NO_REPORT:-0}" != "1" ]; then
  printf 'examined=%s\\nextracted=3\\ncompleted=12\\ntested=%s\\npending=0\\n' \\
    "${STUB_EXAMINED:-12}" "${STUB_TESTED:-10}" > "$report"
fi
# The examined FAILING runs of the same window (#10289) — the leg dimension's run set.
[ -n "$prov" ] && printf '%s' "${STUB_PROV:-}" > "$prov"
# An UNREADABLE run set: the file exists but is not valid UTF-8. The read must refuse
# with UNMEASURED — never traceback into exit 1 ("introduced by this PR").
# ⚠️ `\\x` is escaped in THIS Python source so the stub receives a single
# backslash and `printf` writes the raw 0xff byte (measured: bash, zsh and sh
# all agree, and the file is then INVALID UTF-8 — which is the point).
[ -n "$prov" ] && [ "${STUB_PROV_BAD_UTF8:-0}" = "1" ] && printf 'aaa:\\xff\\xfe\\n' > "$prov"
[ "${STUB_RC:-0}" = "0" ] || { echo "ci-failure-set: stub failure" >&2; exit "${STUB_RC}"; }
if [ "$mode" = "rates" ]; then printf '%s' "${STUB_RATES:-}"; else printf '%s' "${STUB_SIGS:-}"; fi
"""


class Sandbox:
    """A predicate dir + recorded fixtures, so the gate runs with no network at all."""

    def __init__(self, root: Path, *, rates: str = MAIN_RATES, sigs: str = MAIN_SIGS,
                 copy_exemption: bool = True):
        self.root = root
        self.agent_infra = root / "agent-infra"
        (self.agent_infra / "scripts").mkdir(parents=True)
        self.logs = root / "logs"
        self.logs.mkdir()
        stub = (self.agent_infra / "scripts" / "ci-failure-set.sh")
        stub.write_text(_STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.rates, self.sigs = rates, sigs
        if copy_exemption:
            shutil.copy2(EXEMPTION_PY, self.agent_infra / "scripts" / "ci_exemption.py")

    def env(self, **extra: str) -> dict[str, str]:
        import os
        env = dict(os.environ)
        env.update({"STUB_RATES": self.rates, "STUB_SIGS": self.sigs})
        # A DEFAULT main window that is SELF-CONSISTENT, because the leg dimension refuses
        # one it cannot measure: ONE examined failing run (so `examined` matches the
        # provenance the real producer writes in the same pass) whose own listing shows
        # the full matrix EXECUTED. An empty provenance + a non-empty rate table is a
        # shape the producer cannot emit (the rates come from the examined runs), so
        # leaving these unset would record a window that never exists in production and
        # let a pre-leg-dimension fixture pass by accident. `extra` still wins, so the
        # cases that pin a specific window are unaffected.
        env.update({"STUB_PROV": f"ddd:{_MAIN_RUN}\n", "STUB_EXAMINED": "1"})
        env.update(extra)
        return env

    def run(self, *, jobs: str, logs: dict[int, str], red_legs: str = "test",
            event: str = "pull_request", main_jobs: dict[str, str] | None = None,
            **extra: str) -> subprocess.CompletedProcess:
        jobs_path = self.root / "jobs.jsonl"
        jobs_path.write_text(jobs, encoding="utf-8")
        for job_id, text in logs.items():
            (self.logs / f"{job_id}.log").write_text(text, encoding="utf-8")
        # The main window's per-run job listings (the leg dimension). Always passed, so
        # a case that reaches the probe with no fixture records fails CLOSED instead of
        # calling the live API from a test. `None` means "the default full-matrix run";
        # an explicit `{}` is a window whose listings the case deliberately withholds.
        main_dir = self.root / "main-jobs"
        main_dir.mkdir(exist_ok=True)
        listings = {_MAIN_RUN: _MAIN_PUSH_RUN_JOBS} if main_jobs is None else main_jobs
        for run_id, listing in listings.items():
            (main_dir / f"{run_id}.jsonl").write_text(listing, encoding="utf-8")
        argv = [
            sys.executable, str(GATE), "evaluate",
            "--repo", "daniel-ospina/tortoise",
            "--run-id", "4242",
            "--head", "deadbeef" * 5,
            "--event", event,
            "--red-legs", red_legs,
            "--agent-infra", str(self.agent_infra),
            "--jobs-json", str(jobs_path),
            "--logs-dir", str(self.logs),
            "--main-jobs-dir", str(main_dir),
        ]
        return subprocess.run(argv, capture_output=True, text=True, timeout=120,
                              env=self.env(**extra))


# ── the gate's own structural guarantees (no rail needed) ───────────────────

def test_the_module_is_tracked_and_has_no_third_party_imports():
    """The gate job has no install step: stdlib only, or it cannot run at all."""
    source = GATE.read_text(encoding="utf-8")
    assert "import yaml" not in source and "import requests" not in source
    assert GATE.stat().st_mode & 0o111 or source.startswith("#!/usr/bin/env python3")


def test_the_verdicts_author_is_pinned_by_content():
    """#10202 review 5, issue 1: the module that AUTHORS the required check is pinned.

    A benign-looking early `return EXIT_CLEAN` in `evaluate` is invisible to every
    other guard: the workflow is unchanged, `gate_digest` projects workflows and
    settings only (`tools/mergify_config_guard.py::_gate_projection`), and the
    aggregate's step is covered by the ONE-step assertion in
    `tests/test_ci_selection.py`, which says nothing about this file. Re-cut the
    constant DELIBERATELY when the module changes, and say why in the re-cut history
    above it — a stale digest must be indistinguishable from a silencing edit.
    """
    import hashlib

    assert hashlib.sha256(GATE.read_bytes()).hexdigest() == _GATE_MODULE_SHA256, (
        "`.github/scripts/new-failure-gate.py` changed without re-cutting "
        "_GATE_MODULE_SHA256 in this file. That module authors the required check's "
        "verdict (python-ci-gate delegates every deferrable failure to it), so the edit "
        "is re-cut DELIBERATELY, with a line in the re-cut history, or not at all.")


def _ruff_binary() -> str:
    """The ruff binary the `agent-infra-ci / lint` leg runs, or a skip.

    Lint is not exercised anywhere else in this suite: the gate's own verdict cases drive
    the module as a SCRIPT, and a `ruff` error is invisible to every one of them.
    """
    pinned = REPO / ".venv" / "bin" / "ruff"
    if pinned.exists():
        return str(pinned)
    found = shutil.which("ruff")
    if not found:
        pytest.skip("ruff is not installed in this environment")
    return found


#: The paths THIS suite is responsible for: the module that authors the required
#: check's verdict, and this file. BOTH are touched by a change to this layer, so BOTH
#: must be linted for the case below to hold the claim it makes — a case that linted only
#: the module stayed green while the OTHER touched file redded the leg (#10564 review, P3:
#: this file gained ~490 lines, three local `import` blocks and a `shutil` use; a
#: `UP`/`E`/`I` violation in any of them was covered by nothing).
_LINTED_PATHS = (GATE, Path(__file__).resolve())


def test_the_gate_and_its_test_file_are_clean_under_the_required_lint_leg():
    """A lint error in EITHER file here reds a REQUIRED check, whatever the verdict does.

    `agent-infra-ci / lint` runs `ruff check .` over the whole tree
    (`.github/workflows/ci.yml`) and is a required check, so one UP037/E501-class
    violation in a file this change touches blocks the PR while all 36 verdict cases
    stay green. That is how #10564's first head redded: UP037 on
    `main_leg_coverage(runner: "Runner", …)`, a quoted annotation the module's own
    `from __future__ import annotations` makes unnecessary.

    Every path in `_LINTED_PATHS` is checked, under the same tree-wide config the leg
    uses: ruff resolves the `pyproject.toml` closest to EACH analyzed file, so an
    explicit path gets the identical config `ruff check .` would give it (the only
    difference — an explicit path is analyzed even if `exclude`/gitignore would have
    skipped it — is in the fail-closed direction, and `[tool.ruff]` sets no `exclude`
    here). That is what makes the local signal and the required leg agree about THESE
    files, and the claim is scoped to them rather than to the whole tree.

    It fails on the pre-fix module (rc=1, `UP037`) and on any violation introduced in
    `_LINTED_PATHS`, which is the non-vacuity this file's other cases get from their
    stubs.
    """
    for path in _LINTED_PATHS:
        proc = subprocess.run(
            [_ruff_binary(), "check", "--no-cache", str(path)],
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"{path.relative_to(REPO)} must be ruff-clean — the `agent-infra-ci / lint` "
            f"leg runs `ruff check .` over this path and is REQUIRED; got "
            f"rc={proc.returncode}:\n{proc.stdout}{proc.stderr}"
        )


def test_the_job_slug_matches_the_shared_producer():
    """`job-unreadable::` keys must slug identically on the PR and main sides.

    `ci-failure-set.sh::run_failed_job_ids` produces main's keys with a `sed` chain
    (`s/[^A-Za-z0-9_.-]/-/g; s/--*/-/g; s/^-//; s/-$//`). If the gate slugged a name
    differently, a (job)-level failure would silently miss main's row — a fail-closed
    miss, but a wrong REPORT. So the two are pinned to each other by execution, not by
    a comment.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("new_failure_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    names = ["test (d)", "test-slow (e)", "test-carve-out (b)", "manifest-integrity",
             "test--d-", "  weird  name !! ", "a", ""]
    shell = subprocess.run(
        ["bash", "-c",
         'for one in "$@"; do printf "%s" "$one" | '
         'sed \'s/[^A-Za-z0-9_.-]/-/g; s/--*/-/g; s/^-//; s/-$//\'; echo; done', "_",
         *names],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert [module.slug_job(n) for n in names] == shell


def test_a_leg_that_never_ran_is_never_exemptible(tmp_path):
    """`cancelled` and an empty listing are UNMEASURED (exit 2), never CLEAN."""
    box = Sandbox(tmp_path, copy_exemption=False)
    cancelled = box.run(
        jobs=_jobs((1, "test (d)", "cancelled")), logs={}, red_legs="test")
    assert cancelled.returncode == 2, cancelled.stdout + cancelled.stderr
    assert "without a verdict" in cancelled.stdout

    missing_job = box.run(
        jobs=_jobs((1, "test (g)", "success")), logs={}, red_legs="test")
    assert missing_job.returncode == 2, missing_job.stdout
    assert "NO failing job in the listing" in missing_job.stdout


def test_push_runs_do_not_get_the_predicate(tmp_path):
    """On push, "no new failure relative to main" is vacuous — and main's redness is
    the baseline every PR is compared against. Refused, not answered."""
    box = Sandbox(tmp_path, copy_exemption=False)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")),
                   logs={1: MAIN_RED_LOG}, event="push")
    assert proc.returncode == 2, proc.stdout
    assert "vacuous" in proc.stdout


def test_an_absent_shared_predicate_fails_closed(tmp_path):
    """No second implementation, ever: a missing rail is exit 2, not a local copy."""
    box = Sandbox(tmp_path, copy_exemption=False)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert proc.returncode == 2, proc.stdout
    assert "shared predicate is absent" in proc.stdout


# ── the BLOCKING direction, executable with no rail at all (runs in CI) ─────
#
# ⛔ WHY THIS BLOCK EXISTS (#10202 review 5, issue 1). Every case below that reaches
# `EXIT_NEW` needs `scripts/ci_exemption.py` — the SHARED decision — and `scripts/` is a
# machine-local, untracked pointer (#9475), so on a runner those cases SKIP by name and
# the code that BLOCKS a PR is executed by NOTHING on the merge path. #9984's whole
# safety claim is "a PR-caused failure still fails the gate exactly as today", and it
# was asserted only where CI cannot see it.
#
# The remedy stubs the CALLEE, never the predicate: `_decision_stub` answers the three
# subcommands the module invokes (`ids`, `signatures`, `decide`) with FIXED answers, so
# what is under test is the module's own reading of them — its exit code and its output —
# which is the half that blocks. That is not the second implementation #9984
# constraint 7 forbids (no parsing, no signature rule, no rate comparison); it is a
# recorded stand-in in the shape `test_a_decision_that_writes_no_verdict_is_never_clean`
# already uses. These cases run UNCONDITIONALLY, so a weakening of the blocking path
# reds the `core` leg instead of going green everywhere.

def _decision_stub(*, rc: int, verdict: str | None) -> str:
    """A stand-in `ci_exemption.py`: fixed ids/signature, and a fixed `decide` answer.

    `verdict=None` means "exits `rc` without writing `--verdict-out`" — the
    "decided nothing" shape; otherwise the text is written to the flag's path.
    """
    return (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "argv = sys.argv[1:]\n"
        "sub = argv[0] if argv else ''\n"
        "def opt(n):\n"
        "    return argv[argv.index(n) + 1] if n in argv else ''\n"
        "if sub == 'ids':\n"
        "    print('tests/test_other.py::test_brand_new')\n"
        "    raise SystemExit(0)\n"
        "if sub == 'signatures':\n"
        "    print('tests/test_other.py::test_brand_new\\tAssertionError: this PR broke it')\n"
        "    raise SystemExit(0)\n"
        "if sub == 'decide':\n"
        + ("    open(opt('--verdict-out'), 'w').write(" + repr(verdict) + ")\n"
           if verdict is not None else "")
        + f"    raise SystemExit({rc})\n"
        "raise SystemExit(2)\n"
    )


def _run_against_stub(tmp_path: Path, *, rc: int, verdict: str | None
                      ) -> subprocess.CompletedProcess:
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=rc, verdict=verdict), encoding="utf-8")
    return box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: NEW_LOG})


def test_a_shared_decision_that_blocks_makes_the_required_check_FAIL(tmp_path):
    """#9984 acceptance 2, on the merge path: `decide` rc 1 ⇒ exit 1, naming it.

    This is the one statement that makes "a PR-caused failure still fails" true
    (`new-failure-gate.py`'s `if code != 0: raise _Blocked`), and until this case
    existed a one-line `return EXIT_CLEAN` there left every CI-run test green.
    """
    proc = _run_against_stub(
        tmp_path, rc=1,
        verdict="VERDICT\tBLOCK\ttests/test_other.py::test_brand_new introduced it\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "VERDICT: NEW FAILURE" in proc.stdout
    # The decision's own words are echoed, so an appellant reads the rail's language.
    assert "BLOCK" in proc.stdout
    assert "introduced it" in proc.stdout


def test_a_blocking_verdict_is_not_undone_by_a_zero_exit_code(tmp_path):
    """Defence in depth: `decide` exiting 0 with a `BLOCK` verdict still fails.

    The module checks the exit code AND the verdict text, so weakening one of the two
    is not enough to open the hole — which is why both are pinned by execution.
    """
    proc = _run_against_stub(
        tmp_path, rc=0,
        verdict="VERDICT\tBLOCK\ttests/test_other.py::test_brand_new introduced it\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "VERDICT: NEW FAILURE" in proc.stdout


def test_a_stand_in_decision_that_writes_no_verdict_is_never_clean(tmp_path):
    """The rail's own rule, with no rail present: no `VERDICT` line ⇒ never CLEAN.

    Same stand-in, exits 0, writes nothing. The real `decide` always writes before
    returning (`--verdict-out` precedes `return 1 if gated else 0`), so this guards a
    path a future edit reaches silently rather than one reachable today.
    """
    proc = _run_against_stub(tmp_path, rc=0, verdict=None)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "VERDICT: CLEAN" not in proc.stdout
    assert "nothing was decided" in proc.stdout


# ── the decision cases: fail-closed baseline, exemption, new failure ────────

@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_pr_carrying_only_mains_red_PASSES_and_names_it(tmp_path):
    """#9984 acceptance 1: main's pre-existing red is not every PR's problem."""
    box = Sandbox(tmp_path)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")),
                   logs={1: MAIN_RED_LOG})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXEMPT: tests/test_cache_projection_live.py::test_a" in proc.stdout
    assert "VERDICT: CLEAN" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_pr_that_introduces_one_new_failing_test_FAILS_and_names_it(tmp_path):
    """#9984 acceptance 2: a PR-caused failure still fails, exactly as today."""
    box = Sandbox(tmp_path)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure"), (2, "test (g)", "failure")),
                   logs={1: MAIN_RED_LOG, 2: NEW_LOG})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "BLOCK : tests/test_other.py::test_brand_new" in proc.stdout
    assert "VERDICT: NEW FAILURE" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_decision_that_writes_no_verdict_is_never_clean(tmp_path):
    """#9984 review: mirror the rail — no `VERDICT` line is "nothing was decided".

    `admin-merge.sh` refuses when the verdict file is absent, empty, or lacks a
    leading `VERDICT` ("the VERDICT FILE is the only thing that tells 'the gate
    produced a decision' from 'the gate crashed'"). The module used to substitute
    `VERDICT\\tCLEAN` in exactly that case, so the two doors disagreed on the one
    input that means "nothing was decided" — the gate would certify a tree the merge
    path refuses to read.

    Fail-injection: a stand-in `ci_exemption.py` that exits 0 and writes nothing. The
    real one always writes (`--verdict-out` precedes `return 1 if gated else 0`), so
    this is a guard on an unreachable-today path — which is the point: it is the path
    a future edit reaches silently.
    """
    box = Sandbox(tmp_path)
    stub = box.agent_infra / "scripts" / "ci_exemption.py"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "# exits 0 WITHOUT writing the --verdict-out file: 'decided' with no verdict\n"
        "sys.exit(0)\n",
        encoding="utf-8")
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert proc.returncode != 0, (
        "a shared decision that produced no VERDICT line must never be read as CLEAN — "
        f"the gate would certify a tree the rail refuses; got {proc.stdout + proc.stderr!r}")
    assert "VERDICT: CLEAN" not in proc.stdout, (
        "the gate printed CLEAN without a decision to read; "
        f"got {proc.stdout!r}")


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_the_verdict_is_auditable(tmp_path):
    """#9984 design constraint 6: print the PR set, the baseline, and every exemption.

    A gate you cannot read is a gate nobody can appeal, so the three facts an
    appellant needs — which ids failed here, what main's window measured, and which
    ids were exempted with what reason — are asserted as OUTPUT, not inferred.
    """
    box = Sandbox(tmp_path)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    out = proc.stdout
    assert "PR failing set" in out and "tests/test_cache_projection_live.py::test_a" in out
    assert "main baseline: window" in out and "tested=10" in out
    assert "EXEMPT:" in out and "main 8/10 (80%)" in out
    assert "rejected=0" in out and "unsigned=0" in out


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_an_unreadable_baseline_fails_closed(tmp_path):
    """#9984 acceptance 3, all three unreadable shapes.

    The rail's producer writes NO `--runs-report` when its listing fails, `tested=0`
    when nothing in the window measured, and an empty table when main was never red.
    Each must exit 2 — a missing check is not a green check, and an empty baseline is
    not "no new failure either".
    """
    no_report = Sandbox(tmp_path / "a")
    proc = no_report.run(jobs=_jobs((1, "test (d)", "failure")),
                         logs={1: MAIN_RED_LOG}, STUB_NO_REPORT="1")
    assert proc.returncode == 2, proc.stdout
    assert "never MEASURED" in proc.stdout

    not_tested = Sandbox(tmp_path / "b")
    proc = not_tested.run(jobs=_jobs((1, "test (d)", "failure")),
                          logs={1: MAIN_RED_LOG}, STUB_TESTED="0")
    assert proc.returncode == 2, proc.stdout
    assert "no run that finished a measurement" in proc.stdout

    empty_table = Sandbox(tmp_path / "c", rates="", sigs="")
    proc = empty_table.run(jobs=_jobs((1, "test (d)", "failure")),
                           logs={1: MAIN_RED_LOG})
    assert proc.returncode == 2, proc.stdout
    assert "rate table is EMPTY" in proc.stdout

    producer_error = Sandbox(tmp_path / "d")
    proc = producer_error.run(jobs=_jobs((1, "test (d)", "failure")),
                              logs={1: MAIN_RED_LOG}, STUB_RC="3")
    assert proc.returncode == 2, proc.stdout
    assert "main's rate baseline" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_healed_main_stops_exempting(tmp_path):
    """#9984 acceptance 4 — "a quarantine entry with a closed issue stops applying".

    The exemption is the shared decision's own: main's id, an overlapping signature,
    and main's row measured over `>= min_runs` runs. So the moment main heals — the
    owning issue is fixed and main's window rolls past it — the SAME PR failure is
    absent from main and BLOCKS. Nothing has to remember to expire an entry, and
    nothing can forget to.
    """
    healed = Sandbox(tmp_path, sigs="", rates="tests/test_unrelated.py::test_c\t1\t10\n")
    proc = healed.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert proc.returncode == 1, proc.stdout
    assert "absent from main's failure set" in proc.stdout
    assert "VERDICT: NEW FAILURE" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_same_id_different_signature_is_not_exempt(tmp_path):
    """Same id on main, DIFFERENT failure: not exempt (the design's constraint 3/5).

    A quarantined red must not be able to hide a new one — and "same test name" is not
    "same failure". Here main fails `test_a` with a KeyError and the PR fails it with
    an AssertionError.
    """
    box = Sandbox(tmp_path)
    box.sigs = "tests/test_cache_projection_live.py::test_a\tAssertionError: other\n"
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert proc.returncode == 1, proc.stdout
    assert "signature differs from main's" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_an_unreadable_job_log_blocks_at_job_granularity(tmp_path):
    """The #7131 fallback: a leg we cannot attribute is NAMED and BLOCKED, never clean.

    Its key carries no signature, so the shared decision cannot exempt it however red
    main is — the fallback can only convert an unobservable refusal into a named block.
    """
    box = Sandbox(tmp_path)
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={})
    assert proc.returncode == 1, proc.stdout
    assert "job-unreadable::test-d" in proc.stdout
    assert "job granularity" in proc.stdout


#: A `gh` stand-in that reproduces the REAL step-log endpoint's refusal (#10202): exit
#: 1 with that exact message rather than print a log carrying terminal escape
#: sequences, unless `--allow-escape-sequences` is passed. Every other call is the job
#: listing. A recorded fixture cannot stand in for this — `--logs-dir` bypasses `gh`
#: entirely, which is exactly why the defect shipped green.
_STUB_GH = """#!/usr/bin/env bash
set -u
case "$*" in
  *--allow-escape-sequences*) cat "${STUB_GH_LOG:?}" ;;
  *"/logs") echo "the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway" >&2; exit 1 ;;
  *) printf '{"id": 1, "name": "test (d)", "conclusion": "failure"}\\n' ;;
esac
"""

#: `MAIN_RED_LOG` as `gh` actually returns it: the endpoint's `<ts>Z ` line stamp PLUS
#: the escape sequences this case is about (pytest colours). Verified against the
#: shared parser — `ci_exemption.py ids/signatures` still yield `test_a` +
#: `KeyError: 'id'` on it once the stamp is stripped — so what is under test is the
#: FETCH, not a degraded parse.
ESCAPED_RED_LOG = _api_capture(_BARE_MAIN_RED_LOG.replace(
    "FAILED tests/test_cache_projection_live.py::test_a - KeyError: 'id'",
    "\x1b[31mFAILED\x1b[0m tests/test_cache_projection_live.py::test_a - "
    "KeyError: 'id'\x1b[0m",
))


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_an_escaped_log_is_read_not_degraded_to_job_granularity(tmp_path):
    """#10202: `gh` refuses an escaped log unless asked, and that refusal is quiet.

    Measured on run 40578637580: all four failing jobs were unreadable "the response
    contains terminal escape sequences", so every one of them fell back to
    `job-unreadable::<slug>`. Those keys carry no signature and can never be exempted,
    so main's own reds blocked EVERY PR — #9984's defect wearing the fail-closed
    costume, and invisible to the fixture seam because that seam never runs `gh`.

    The gate must therefore ask for the escaped text (`--allow-escape-sequences`) and
    reach the same EXEMPT-bearing verdict a plain log does.
    """
    assert "\x1b" in ESCAPED_RED_LOG, "the fixture must carry real escape sequences"
    box = Sandbox(tmp_path)
    log = tmp_path / "gh-stdout.log"
    log.write_text(ESCAPED_RED_LOG, encoding="utf-8")
    stub = tmp_path / "gh"
    stub.write_text(_STUB_GH, encoding="utf-8")
    stub.chmod(0o755)
    argv = [
        sys.executable, str(GATE), "evaluate",
        "--repo", "daniel-ospina/tortoise",
        "--run-id", "4242",
        "--head", "deadbeef" * 5,
        "--event", "pull_request",
        "--agent-infra", str(box.agent_infra),
        "--gh", str(stub),
    ]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=120,
                          env=box.env(STUB_GH_LOG=str(log)))
    assert "log unreadable" not in proc.stdout, proc.stdout
    assert "job granularity" not in proc.stdout, proc.stdout
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXEMPT: tests/test_cache_projection_live.py::test_a" in proc.stdout


#: A `gh run view --log-failed` capture: the OTHER transport shape, with the
#: `<job>\t<step>\t<ts>Z ` head the shared parser attributes a failing STEP from.
_STEPPED_CAPTURE = (
    "test (d)\tRun pytest\t2026-10-28T04:05:52.3005076Z "
    "FAILED tests/test_cache_projection_live.py::test_a - KeyError: 'id'\n")


def _gate_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("new_failure_gate_stamp", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_endpoint_line_stamp_is_transport_never_content(tmp_path):
    """#10202 review 4 (P0): the jobs endpoint stamps EVERY line, and the shared
    `signatures` door cannot read a stamped record.

    Measured at head `06bde46d5`, run `40621960682`, job `122612288295`: the gate
    printed `VERDICT: UNMEASURED` and the REQUIRED check went red over three nodeids
    main was ALREADY red for (`ci-failure-set.sh --main-union-signatures` carries all
    three with identical signatures, verified). Root cause, reproduced with the pinned
    module on the bytes the job fetched: `ids` rc 0 ids=3, `signatures` rc 1 ids=0.
    The id door has a raw-log mode (`parse_failed_ids(raw_log=True)`) and mounts
    `_strip_log_prefix`, whose `_LOG_PREFIX_RE` REQUIRES a tab before the timestamp —
    so a bare `<ts>Z ` survives and `_SUMMARY_RE`'s `^FAILED` anchor never matches.

    This pins the de-stamp itself: it must restore the runner's own bytes exactly, and
    it must NOT touch the `<job>\t<step>\t` form (that head is evidence about WHICH
    STEP failed, and a strip that ate it would silently drop step attribution).
    """
    stamped = _api_capture(_BARE_MAIN_RED_LOG)
    assert stamped != _BARE_MAIN_RED_LOG, "the fixture must carry the endpoint shape"
    assert stamped.startswith("\ufeff"), "the endpoint BOMs the first line"
    unstamped_lines = [line for line in stamped.splitlines()[1:] if line.strip()]
    assert unstamped_lines and all(line.startswith(_ENDPOINT_STAMP)
                                  for line in unstamped_lines), (
        "every line — not just the first — carries the endpoint's stamp")

    module = _gate_module()
    assert module.strip_transport_stamps(stamped) == _BARE_MAIN_RED_LOG, (
        "de-stamping must restore the runner's own bytes exactly")
    assert module.strip_transport_stamps(_STEPPED_CAPTURE) == _STEPPED_CAPTURE, (
        "a `gh run view --log-failed` capture keeps its step head — the shared parser "
        "attributes the failing STEP from it")
    # And the strip is NOT a licence to keep a timestamp-shaped line: content that
    # merely begins with one (no separating space) keeps every character.
    near_miss = "2026-10-28T04:05:52.3005076Zsuffix"
    assert module.strip_transport_stamps(near_miss) == near_miss


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_a_stamped_capture_is_measurable_end_to_end(tmp_path):
    """#10202 review 4 (P0), both halves — the door refuses it, the GATE measures it.

    Half 1 is the root cause itself: the shared `signatures` door really does refuse a
    capture carrying the endpoint's stamp, so deleting the strip would put the
    required check straight back into `UNMEASURED`. Half 2 is the delivery #9984
    claims: the gate measures that SAME text and exempts main's own red.

    If half 1 ever starts passing, agent-infra has learned to read the stamp upstream
    — re-measure before removing the strip, and make this assertion the record of it.
    """
    raw = tmp_path / "stamped.log"
    raw.write_text(MAIN_RED_LOG, encoding="utf-8")
    door = subprocess.run(
        [sys.executable, str(EXEMPTION_PY), "signatures", "--log", str(raw)],
        capture_output=True, text=True, timeout=120)
    assert door.returncode != 0, (
        "the shared signature door now reads the endpoint's line stamp — the de-stamp "
        "in new-failure-gate.py may be removable, but re-measure first: "
        f"{door.stdout!r}")

    box = Sandbox(tmp_path / "box")
    proc = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXEMPT: tests/test_cache_projection_live.py::test_a" in proc.stdout
    assert "VERDICT: CLEAN" in proc.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_the_rail_and_the_gate_agree_on_the_same_fixture(tmp_path):
    """#9984 acceptance 5: ONE predicate, proven by running both over one fixture.

    The rail's own door is `ci_exemption.py decide` over `--pr-failures` / `--main-rates`
    / `--main-signatures`. The gate's door is `.github/scripts/new-failure-gate.py`.
    Both are driven here with the SAME tree — main red on `test_a`, the PR red on
    `test_a` and on a new `test_brand_new` — and their verdicts must match, case by
    case, for the exempt-only tree and for the tree with a new failure.
    """
    box = Sandbox(tmp_path)
    pr_rows = tmp_path / "pr-rows.tsv"
    pr_rows.write_text(
        "tests/test_cache_projection_live.py::test_a\t1\t1\tKeyError: 'id'\n", encoding="utf-8")
    rates = tmp_path / "rates.tsv"
    rates.write_text(MAIN_RATES, encoding="utf-8")
    sigs = tmp_path / "sigs.tsv"
    sigs.write_text(MAIN_SIGS, encoding="utf-8")
    rail = subprocess.run(
        [sys.executable, str(EXEMPTION_PY), "decide",
         "--pr-failures", str(pr_rows), "--main-rates", str(rates),
         "--main-signatures", str(sigs)],
        capture_output=True, text=True, timeout=120,
    )
    gate = box.run(jobs=_jobs((1, "test (d)", "failure")), logs={1: MAIN_RED_LOG})
    assert rail.returncode == 0 and gate.returncode == 0, (rail.stdout, gate.stdout)
    assert "VERDICT\tCLEAN" in rail.stdout and "VERDICT: CLEAN" in gate.stdout

    pr_rows.write_text(
        pr_rows.read_text(encoding="utf-8")
        + "tests/test_other.py::test_brand_new\t1\t1\tAssertionError: this PR broke it\n",
        encoding="utf-8")
    rail = subprocess.run(
        [sys.executable, str(EXEMPTION_PY), "decide",
         "--pr-failures", str(pr_rows), "--main-rates", str(rates),
         "--main-signatures", str(sigs)],
        capture_output=True, text=True, timeout=120,
    )
    gate = box.run(jobs=_jobs((1, "test (d)", "failure"), (2, "test (g)", "failure")),
                   logs={1: MAIN_RED_LOG, 2: NEW_LOG})
    assert rail.returncode == 1 and gate.returncode == 1, (rail.stdout, gate.stdout)
    assert "tests/test_other.py::test_brand_new" in rail.stdout
    assert "tests/test_other.py::test_brand_new" in gate.stdout


@pytest.mark.skipif(not RAIL_AVAILABLE, reason=RAIL_ABSENT_REASON)
def test_the_rate_door_admits_a_PATH_inside_the_pytest_parameter_space(tmp_path):
    r"""A main-red on a PATH-PARAMETRISED id must exempt, not read as PR-introduced.

    The measured false BLOCK (PR #11508, agent-infra#3690): `_NODEID_RE`'s `rest`
    class spelled the parameter-SYNTAX characters `[A-Za-z0-9_\[\]\-.:]` and carried
    no `/`, so main's union-rate row for `…[tools/build_site_icons.py]` matched the
    row shape, then was DROPPED as malformed. With the row gone, `decide` saw the id
    absent from `main_rates` and said *"absent from main's failure set … introduced
    by this PR"* — blocking a failure on a file the PR never touched, for every
    path-parametrised id.

    ⛔ THIS PINS ONE CHARACTER, NOT COMPLETENESS. `rest` is an allowlist of parameter
    SYNTAX, not the whole parameter space: a SPACE-bearing param
    (`[chromium-Claude Desktop]`), a `\`, or a non-ASCII test name is still dropped
    upstream and still yields the identical BLOCK (agent-infra#3691, open). So a red
    here naming some OTHER character is that residual, not a regression of this case.

    ⛔ THE ASYMMETRY IS WHAT HID IT: main's SIGNATURE row for the same id parses
    through `is_failure_key_loose`, which always admitted the path — so the signature
    gate passed and only the presence gate refused. A signature-only fixery would not
    have moved this, which is why the assertion is on the composed VERDICT.

    ⛔ THIS CASE OBSERVES THE RAIL THE POINTER RESOLVES, NOT THE WORKFLOW'S PIN, and
    no CI job runs it (see `RAIL_ABSENT_REASON`) — so it cannot by itself keep the pin
    ahead of `agent-infra@cb7de2572`. What it does is make the SHAPE executable: a
    checkout at or after that commit must pass it, and one before it fails here naming
    the cause instead of leaving the next lane to re-derive it from a CI log.
    """
    #: ONE signature on both sides: the shape is the ID's parameter space, not
    #: a signature difference. Identical text means the overlap gate passes and the
    #: PRESENCE gate is the only thing under test — the gate that actually misfired.
    SIG = "AssertionError: the #5128 interpreter guard is not the first statement"
    pr_rows = tmp_path / "pr-rows.tsv"
    pr_rows.write_text(f"{PATH_PARAM_ID}\t1\t1\t{SIG}\n", encoding="utf-8")
    rates = tmp_path / "rates.tsv"
    rates.write_text(f"{PATH_PARAM_ID}\t1\t20\n", encoding="utf-8")
    sigs = tmp_path / "sigs.tsv"
    sigs.write_text(f"{PATH_PARAM_ID}\t{SIG}\n", encoding="utf-8")
    rail = subprocess.run(
        [sys.executable, str(EXEMPTION_PY), "decide",
         "--pr-failures", str(pr_rows), "--main-rates", str(rates),
         "--main-signatures", str(sigs)],
        capture_output=True, text=True, timeout=120,
    )
    assert "VERDICT\tCLEAN" in rail.stdout, (
        "the shared decision did not exempt a main-red whose pytest parameter is a "
        "PATH. Only ONE thing can cause this: the `scripts/ci_exemption.py` this box "
        "resolves PREDATES agent-infra@cb7de2572 (#3690), or `rest` regressed again. "
        "⛔ The workflow's `.ci-predicate` pin is NOT a candidate — this case never "
        "reads it (see the docstring), so inspecting or moving that pin cannot change "
        "this assertion. Fix the thing that ran: update the agent-infra checkout this "
        "`scripts/` pointer resolves (`tools/link_agent_infra_scripts.py`).\n"
        + rail.stdout + rail.stderr
    )
    assert PATH_PARAM_ID in rail.stdout, (
        "the verdict must still NAME the id it exempted, not swallow it\n" + rail.stdout
    )

# ── the wiring contract: the verdict job and the aggregate cannot drift ─────

def test_the_deferrable_arms_are_exactly_the_verdict_jobs_needs():
    """One list, two readers — pinned against each other.

    The aggregate defers a failed arm to `ci-introduced-failure`; the verdict job only
    adjudicates arms it WAITED for. If the two lists drift:
      * a leg in the aggregate's set but not in the job's `needs:` is excused by a
        verdict that never looked at it — a FALSE PASS on the required check;
      * a leg in the job's `needs:` but not in the aggregate's set is waited for and
        never excused — the verdict becomes a no-op.
    Both are silent, so the equality is asserted here rather than trusted.
    """
    import re

    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    gate = jobs["python-ci-gate"]
    verdict = jobs["ci-introduced-failure"]

    assert "ci-introduced-failure" in (gate.get("needs") or []), (
        "the required check must consume the verdict as a need, or the predicate is "
        "asked by nothing")
    script = "\n".join(str(s.get("run") or "") for s in gate["steps"])
    found = re.search(r'^\s*DEFERRABLE_LEGS="([^"]+)"', script, re.MULTILINE)
    assert found, "the aggregate must declare DEFERRABLE_LEGS (#9984)"
    deferrable = set(found.group(1).split())
    assert deferrable == set(verdict["needs"]), (
        "the arms the aggregate excuses must be exactly the arms the verdict job waits "
        f"for; aggregate={sorted(deferrable)} verdict-needs={sorted(verdict['needs'])}")
    assert deferrable <= set(gate.get("needs") or []), (
        "a deferrable arm must also be a leg of the required check — otherwise the "
        "aggregate excuses something it does not observe")
    # The drift gate is deliberately NOT on the verdict job's path (#2656): a drift
    # failing must SKIP nothing on the way to the test matrix.
    assert "manifest-integrity" not in (verdict.get("needs") or []), (
        "the verdict job must not need `manifest-integrity`, or a drift would skip it "
        "instead of failing it (#2656)")
    # A `cancelled` verdict certifies nothing; the aggregate must never treat it as a
    # pass (the harness in tests/test_ci_selection.py asserts the rendered behaviour).
    # The guard that used to be asserted here was the literal string `always()`. The
    # PROPERTY it protected (not skipped on a red run) is real, and #10911 showed the
    # literal is load-bearing for a second reason — see
    # `test_the_required_aggregate_must_not_be_skippable_on_a_cancelled_run`.
    assert _condition_holds(without_fork_guard(verdict.get("if")) or None,
                            run_cancelled=False, legs_failed=True), (
        "the verdict job must RUN on exactly the red runs it exists for, or the "
        "predicate is never asked (default `success()` skips the red ones)")


def test_the_docs_point_the_aggregates_needs_citation_at_the_needs_line():
    """Docs cite the required aggregate's `needs:` BY LINE; every cite must land on it.

    `needs:` here IS the required-check surface (#5215 I5): a lane editing that list
    from a doc's anchor edits whatever line the anchor names. PR #11429 inserted 24
    lines above the aggregate, and only ONE of the two cites was re-cut —
    `docs/ops/ci-runner-x64.md` moved to `:4975`, while `docs/00_index.md`'s #5215 row
    stayed on `:4951`, which is the `python-ci-gate:` JOB HEADER. Nothing parses that
    row's number, so no check red, and the next reader is landed 24 lines early.

    Every cite is therefore pinned against the workflow itself — one row per
    (document, WORDING), because a row only inspects the lines ITS OWN phrase matches.
    A single phrase per document is how #13513's plan doc kept two hand-maintained
    cites that no pin ever read: it names this line in three different phrases, and
    only the one carrying `python-ci-gate.needs` was checked.

    Non-vacuity (measured at the pre-fix head, #11429 review cycle 5): the index row
    cited `:4951`, whose content is `python-ci-gate:` rather than `needs:` — the
    landing check reds on that line alone, before agreement is even considered.

    Mutation: add or remove a line above the aggregate in `python-ci.yml` without
    re-cutting the docs -> RED, naming each doc, the line it cites, what is actually
    there, and where the list really is.
    """
    import re

    workflow_lines = (REPO / ".github" / "workflows" / "python-ci.yml").read_text(
        encoding="utf-8").splitlines()

    # Located by CONTENT, not by a literal: a pin that knew the number already could
    # agree with a stale doc by accident, which is the defect this test exists for.
    header = next((i for i, line in enumerate(workflow_lines)
                   if re.fullmatch(r"\s*python-ci-gate:\s*", line)), None)
    assert header is not None, (
        "`python-ci-gate` is no longer a job in python-ci.yml — this pin's anchor is "
        "gone, so re-anchor it rather than deleting it")
    needs_at = next((i + 1 for i, line in enumerate(workflow_lines[header:], start=header)
                     if re.match(r"\s+needs:", line)), None)
    assert needs_at is not None, (
        "the aggregate carries no `needs:` under its header — the required-check "
        "surface this test locates no longer exists in the shape it reads")

    # (doc, a phrase on the SAME line that the cited number is there to support).
    # ONE ROW PER (DOC, WORDING) — the reader below only inspects the lines its own
    # phrase matches, so a document that names the same line in two or three different
    # words needs a row for each. #13513: the plan doc cites this `needs:` line three
    # times and no pin covered any of them, so it was ALREADY stale at the previous
    # head (it pointed at `python-ci.yml:5343`, a comment inside the predicate step,
    # not the `needs:` at all) and this change would have moved it again. Added here
    # rather than only re-cut by hand, because a hand-fix is exactly what drifts next
    # time — which is only true for the wordings that have a row.
    claims: list[tuple[str, str]] = [
        ("docs/00_index.md", r"python-ci-gate\.needs"),
        ("docs/ops/ci-runner-x64.md", r"required aggregate's `needs:`"),
        ("docs/plans/2026-09-26-5215-merge-throughput.md", r"python-ci-gate\.needs"),
        ("docs/plans/2026-09-26-5215-merge-throughput.md",
         r"required aggregate's `needs:` is load-bearing"),
        ("docs/plans/2026-09-26-5215-merge-throughput.md", r"required-ness is the aggregate"),
    ]
    cite = re.compile(r"python-ci\.yml:(\d+)")
    wrong: list[str] = []
    for rel, claim in claims:
        lines = (REPO / rel).read_text(encoding="utf-8").splitlines()
        found = [(n, int(m.group(1)))
                 for n, line in enumerate(lines, start=1) if re.search(claim, line)
                 for m in cite.finditer(line)]
        assert found, (
            f"{rel} no longer carries the claim this pin anchors ({claim!r}) — re-anchor "
            "the pin onto wherever the claim moved; deleting it leaves the number "
            "unchecked, which is the staleness #11429 review cycle 5 found")
        for doc_line, cited in found:
            landed = (workflow_lines[cited - 1].strip()
                      if 1 <= cited <= len(workflow_lines) else "")
            if not landed.startswith("needs:"):
                wrong.append(f"{rel}:{doc_line} cites python-ci.yml:{cited} "
                             f"({landed or 'past EOF'!r})")

    assert not wrong, (
        "the required aggregate's `needs:` list is at "
        f"python-ci.yml:{needs_at} on this head, but " + "; ".join(wrong) +
        f". Re-cut every cite to :{needs_at} — `needs:` is the required-check surface, "
        "so a lane editing the list from a stale anchor edits the wrong line (#11429).")


# --- #10911: the cancelled-run wedge, and why the obvious fix is a FALSE PASS ----

def _condition_holds(expr, *, run_cancelled: bool, legs_failed: bool) -> bool:
    """Evaluate a job-level `if:` over the two states this defect turns on.

    A tiny evaluator over the vocabulary these jobs use (`always()`, `cancelled()`,
    `success()`, `failure()`, `!`, and the `${{ }}` wrapper) rather than a string
    comparison. A string match cannot tell `always()` from `!cancelled()` in
    BEHAVIOUR, which is the only thing that matters here — and it is what let the
    original `== "always()"` pin outlive the reason it was written for.

    An expression using a function outside that vocabulary RAISES, so widening a
    condition is a deliberate act rather than a silent pass.
    """
    # `expr is None` (not `expr or ...`): a YAML `if: false` parses to a falsy non-string
    # and must reach the vocabulary check and RAISE, not be silently read as `success()`.
    text = "success()" if expr is None else str(expr).strip()
    if text.startswith("${{"):
        text = text[3:].strip()
    if text.endswith("}}"):
        text = text[:-2].strip()
    # On a CANCELLED run GitHub resolves the needs as `cancelled`, so `failure()` is
    # FALSE there — modelling it as `legs_failed` alone would report a correct
    # `if: ${{ failure() }}` as "runs on a cancelled run".
    state = {
        "always()": True,
        "cancelled()": run_cancelled,
        "success()": (not legs_failed) and (not run_cancelled),
        "failure()": legs_failed and (not run_cancelled),
    }
    text = text.strip()
    negate = text.startswith("!")
    if negate:
        text = text[1:].strip()
    if text not in state:
        raise AssertionError(
            f"unsupported job condition {text!r} — extend the evaluator deliberately "
            "(see the #10911 note above it)")
    value = state[text]
    return (not value) if negate else value


def test_both_jobs_stay_literal_always():
    """The exact-string pin for BOTH jobs — the behavioural check is not a substitute.

    No behavioural check covers `ci-introduced-failure`'s CANCELLED-run half, so its pin
    must be exact (the aggregate's cancelled-run half is covered by
    `::test_the_required_aggregate_must_not_be_skippable_on_a_cancelled_run`). Its
    red-run half IS covered behaviourally by
    `test_the_deferrable_arms_are_exactly_the_verdict_jobs_needs`,
    whose final assertion runs `_condition_holds` over this job's `if:` with
    `run_cancelled=False, legs_failed=True`. The aggregate's `-`-selectored row for this
    job then REDs the required check on a skipped verdict.
    """
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    for slug in ("ci-introduced-failure", "python-ci-gate"):
        cond = workflow["jobs"][slug].get("if")
        # #15408's fork-PR skip is the ONE thing that may be ANDed into `always()`: it is
        # TRUE on push/schedule/workflow_call and on every MEMBER PR, so it cannot turn this
        # job into a skip on any run that reaches the queue. Graded by STRIPPING it, so
        # `always()` and `always() && (guard)` compare equal — and any OTHER conjunct (a path
        # filter, `!cancelled()`, a needs output) strips to itself and still reds here.
        #
        # ⛔ EXCEPT THE AGGREGATE, WHICH IS GRADED BYTE-STRICT (#15408 review). #10911's
        # whole content is that `python-ci-gate` must be UNCONDITIONALLY non-skippable, and
        # this pin stopped enforcing that the moment it accepted `always() && (guard)` for
        # it: measured, setting `python-ci-gate.if` to `always() && (guard)` PASSED here
        # ("1 passed"), and only `test_ci_selection.py::test_drift_gate_cannot_skip_the_test_matrix`
        # caught it. A second pin that can no longer fail for its own subject is the shape
        # this branch exists to remove, so the strip applies only where the `if:` actually
        # changed (`ci-introduced-failure`) and the aggregate is compared literally.
        stripped = cond if slug == "python-ci-gate" else without_fork_guard(cond)
        suffix = "" if slug == "python-ci-gate" else " (optionally ANDed with #15408's fork guard)"
        assert stripped in ("always()", "${{ always() }}"), (
            f"{slug}'s `if:` must be `always()`{suffix} "
            f"(got {cond!r}, which strips to {stripped!r}). Skipping it is not a neutral "
            "no-op: a skipped required check reports Success to branch protection and is "
            "counted non-red by `admin-merge.sh` NON_RED_CONC, and a skipped verdict REDs "
            "the aggregate via its `-` row. See #10911 for the measured wedge and why "
            "`${{ !cancelled() }}` is refused.")


def test_the_required_aggregate_must_not_be_skippable_on_a_cancelled_run():
    """#10911 — a skipped REQUIRED check is a green check, so the gate must not skip.

    MEASURED 2026-11-04T12:03-12:22Z: 112 runs listed `queued` (286 jobs actually
    queued), 3 running jobs repo-wide, 15 of 18 self-hosted runners IDLE, 0 merges in
    ~2 h. Six runs were every-job-`cancelled` EXCEPT `ci-introduced-failure` sitting
    `queued`
    (oldest ~2.2 h); twelve more had it as their only remaining queued job.

    Mechanism: `concurrency:` cancels a superseded PR run, GitHub RE-EVALUATES job `if`
    conditions during cancellation, and `always()` is true there — so the cancelled run
    re-arms these jobs onto a run never scheduled again, and (per GitHub's own
    troubleshooting docs) a stuck run keeps blocking later runs in the same concurrency
    group. In the runs THIS LANE sampled, the re-armed job sits `queued` while its
    siblings are `cancelled`; the required context then never posts a conclusion. WHICH
    job lands in `queued` varies by run, so the required-context consequence is stated
    by effect while the sampled detail names the job it observed.
    The rail REFUSES BY NAME (`check-unresolved:<name>:<status>/<conclusion>`) at
    the bound `ADMIN_MERGE_CHECK_UNRESOLVED_BOUND` (default 3600 s; `admin-merge.sh`
    assigns `CHECK_UNRESOLVED_BOUND` from it — cite the CONSTANT, never a rail line:
    `tests/fixtures/rail_surface_tokens.json`'s `_read_at_rail_lines` records WHERE
    those sets were read; the live rail has since moved) — the bound written for exactly
    this shape, whose doc block notes a run "that is queued because the whole pool is
    saturated never stops moving, so no progress-based clock can ever reach it".

    ⛔ The obvious fix — `${{ !cancelled() }}` — is a FALSE PASS and is refused here.
    A job skipped by a conditional concludes `skipped`, which branch protection reports
    as Success, and this repo's rail counts as non-red
    (`agent-infra/scripts/admin-merge.sh` NON_RED_CONC = {success, neutral, skipped,
    cancelled, stale}). Making the required aggregate skippable on a cancelled run would
    therefore let the rail merge a tree whose Python CI never completed.

    So the property pinned is: on a CANCELLED run the aggregate still runs. The wedge
    must be fixed where the verdict is CONSUMED, not by making the gate skippable.
    """
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    gate = workflow["jobs"]["python-ci-gate"]

    assert _condition_holds(gate.get("if"), run_cancelled=True, legs_failed=True), (
        f"the REQUIRED aggregate is skippable on a cancelled run (if: {gate.get('if')!r}). "
        "A skipped required check reports Success to branch protection and is counted "
        "non-red by `admin-merge.sh` NON_RED_CONC, so this is a false PASS on the merge "
        "path, not a fix for the #10911 queue wedge.")

    # ...and it must still run on a RED run and on an all-GREEN run — either omission
    # means the required context never posts.
    for legs_failed, label in ((True, "a red run"), (False, "an all-green run")):
        assert _condition_holds(gate.get("if"), run_cancelled=False,
                                legs_failed=legs_failed), (
            f"the required aggregate must run on {label}, or its verdict never posts")


def test_the_workflow_hands_the_predicate_the_red_legs():
    """#9984 review: the fail-closed net is only real if the caller turns it on.

    `--red-legs` is the ONE argument that enables `failing_jobs()`'s "a red leg with
    no failing job in the listing is unobservable" refusal, and it is the ONE flag
    with a default (`""`) instead of `required=True` — so its omission is silent and
    fail-OPEN, unlike every other argument. With it empty, every job in the run is in
    scope and a delegated leg whose failed job is missing from the listing (or ends
    on a conclusion this module does not map) leaves `failed == []`, so `evaluate`
    takes its "nothing failed → CLEAN" branch and the required check certifies a red
    delegated leg.

    The set is DERIVED from `toJSON(needs)` — the same `needs` this job already
    waited on — so it is not a second copy of the aggregate's leg table and cannot
    drift from it. A literal leg list here would be the drift the module's own
    docstring warns about, so the test refuses that shape too.
    """
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    verdict = workflow["jobs"]["ci-introduced-failure"]
    steps = [s for s in (verdict.get("steps") or [])
             if "new-failure-gate.py" in str(s.get("run") or "")]
    assert len(steps) == 1, f"expected ONE predicate step, found {len(steps)}"
    step = steps[0]
    run = str(step.get("run") or "")
    assert "--red-legs" in run, (
        "the predicate must be invoked with `--red-legs`; without it the module's "
        "unobservable-red-leg refusal never runs and a delegated red leg can be "
        "certified CLEAN (#9984 review)")
    needs_env = str((step.get("env") or {}).get("NEEDS_JSON") or "")
    assert "toJSON(needs)" in needs_env.replace(" ", ""), (
        "`--red-legs` must be DERIVED from `toJSON(needs)`; a hand-kept leg list is a "
        f"second copy of the aggregate's table and will drift; got {needs_env!r}")
    # No literal leg list smuggled into the step: every leg the aggregate declares
    # must come from `needs`, not from a hard-coded word.
    assert "DEFERRABLE_LEGS" not in run, (
        "the verdict step must not carry its own leg list — derive it from needs")


def test_the_verdict_step_is_gated_on_every_class_the_aggregate_delegates():
    """#9984 review: a delegated class with NO adjudicator is a false PASS.

    The aggregate delegates `failure` AND `timed_out` for a deferrable leg, and it
    reads the verdict JOB's result as the certification. `contains()` over
    `needs.*.result` is exact-element membership, so a step gate naming only `failure`
    leaves a `timed_out` delegation with a job that still RUNS (`always()`), SKIPS its
    predicate step, and concludes `success` because every remaining step passed. The
    aggregate then prints "certified every failing id" and the required check goes
    GREEN on a PR whose shard timed out — with nothing compared against main.

    Measured pre-fix on the rendered aggregate (`test=timed_out`,
    `ci-introduced-failure=success`): rc=0, leg reported as delegated. The module was
    already correct (`_FAILED_CONCLUSIONS` holds `timed_out`); the hole was purely the
    step gate, which is why the two halves are pinned to each other here.
    """
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    aggregate = "\n".join(str(s.get("run") or "")
                          for s in workflow["jobs"]["python-ci-gate"]["steps"])
    verdict = workflow["jobs"]["ci-introduced-failure"]

    # The classes the aggregate delegates, read from its own `case` arm: that arm is the
    # authority, and it is ONE arm so the two halves cannot drift apart silently.
    assert "failure|timed_out)" in aggregate, (
        "the aggregate must delegate `failure|timed_out` test arms in one case arm; if "
        "that set changed, this pin and the verdict step's `if:` must be re-cut "
        "together — a class delegated with no adjudicating step is a false PASS")
    classes = ["failure", "timed_out"]

    steps = [s for s in (verdict.get("steps") or [])
             if "new-failure-gate.py" in str(s.get("run") or "")]
    assert len(steps) == 1, (
        f"the verdict job must run the predicate in exactly ONE step, found {len(steps)}"
        " — a second step makes the one that actually adjudicates unidentifiable")
    gate_if = str(steps[0].get("if") or "")
    assert "always()" in gate_if, (
        "the predicate step must be `always()`-guarded or the default `success()` "
        "skips it on exactly the red runs it exists for; got "
        f"{gate_if!r}")
    missing = [c for c in classes if f"'{c}'" not in gate_if]
    assert not missing, (
        f"the predicate step's `if:` must name EVERY class the aggregate delegates; "
        f"missing {missing} — a `{missing[0]}` leg would be delegated to a step that "
        "never runs, and this job's `success` would certify it (#9984 review); got "
        f"{gate_if!r}")


def test_the_verdict_job_is_pinned_and_bounded():
    """The two properties that keep this job from becoming a new single point of red."""
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    job = workflow["jobs"]["ci-introduced-failure"]
    pinned = [s for s in job["steps"]
              if (s.get("with") or {}).get("repository") == "daniel-ospina/agent-infra"]
    assert len(pinned) == 1, "the shared predicate must be checked out exactly once"
    ref = (pinned[0]["with"] or {}).get("ref") or ""
    assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), (
        f"the agent-infra checkout must be pinned to a full commit sha (got {ref!r}): "
        "unpinned, this job would track another repo's main on the surface every PR's "
        "merge depends on")
    assert isinstance(job.get("timeout-minutes"), int) and job["timeout-minutes"] <= 25, (
        "the verdict job feeds the REQUIRED aggregate: an unbounded job would hold "
        "python-ci-gate pending on every PR")
    assert set(job.get("permissions") or {}) == {"actions", "contents", "pull-requests"}, (
        "the job's token must be the three reads it needs, stated explicitly")


def test_the_verdict_job_cap_leaves_room_for_the_verification_budget():
    """The job's cap must EXCEED the budget the module enforces, with margin (#13513).

    Two bounds now govern this job and they are coupled: the module spends up to
    `NFG_TOTAL_BUDGET_S` across its subprocess calls and refuses (UNMEASURED, naming the
    budget) when it runs out, while the runner kills the job at `timeout-minutes`. If the
    cap is not comfortably above the budget, the RUNNER wins — and a job killed at its
    cap concludes `timed_out`, which the aggregate reds with no message naming what ran
    out. That is the failure this pin exists to prevent, and it is why the cap moved
    from 15 to 25 in the same change that introduced the budget.

    Measured (#13513, run 44308191683 attempt 2): the main-baseline sweep exceeded the
    old hardcoded 300 s per-call bound and the required `python-ci-gate` failed CLOSED
    over a tree the predicate could certify.
    """
    import yaml

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    job = workflow["jobs"]["ci-introduced-failure"]
    steps = [s for s in job["steps"]
             if (s.get("env") or {}).get("NFG_TOTAL_BUDGET_S") is not None
             or (s.get("env") or {}).get("NFG_SUBPROCESS_TIMEOUT") is not None]
    assert len(steps) == 1, (
        "exactly one step must declare the two timeout bounds; got "
        f"{len(steps)} — the module reads them once, at `Runner` construction")
    env = steps[0]["env"]
    per_call = float(env["NFG_SUBPROCESS_TIMEOUT"])
    budget = float(env["NFG_TOTAL_BUDGET_S"])
    cap_s = job["timeout-minutes"] * 60
    assert per_call > 0 and budget > 0
    assert per_call <= budget, (
        f"a per-call bound larger than the total budget ({per_call} > {budget}) can "
        "never be reached, so the workflow would declare a bound it does not have")
    assert cap_s - budget >= 60, (
        f"the job cap ({cap_s:.0f}s) must leave the script's budget ({budget:.0f}s) at "
        "least 60s of headroom, or the runner kills the job as `timed_out` before the "
        "module can reach its own UNMEASURED verdict and NAME the budget it spent "
        "(#13513)")


# ── the LEG dimension: did main ever EXECUTE the leg this run failed in? (#10289) ──
#
# `tested` is a RUN-level counter (`ci-failure-set.sh`: "FINISHED IS NOT TESTED"). A
# window whose runs each had `test-slow` SKIPPED — the shape a failing `changes` job
# produces, every dependent job skipped behind it — therefore reads `tested=3,
# measured`, and a PR failure from that leg was reported as NEW: "introduced by this
# PR" about a failure nothing on main ever measured. These cases assert the GATE'S
# VERDICT (its exit code and its words), never an internal helper.

#: main's window: three examined FAILING runs, each with `changes` red and every test
#: leg SKIPPED behind it. The suite never ran in this window at all.
_MAIN_WINDOW_LEG_SKIPPED = {
    run_id: _jobs((1, "changes", "failure"), (2, "test-slow (d)", "skipped"))
    for run_id in ("1001", "1002", "1003")
}

#: The same window with the leg `neutral` on main — one of the non-executing
#: conclusions. It exists so the refusal's own wording is pinned to the code: the EXECUTED
#: set it names is generated from `_EXECUTED_CONCLUSIONS`, and the non-executing states it
#: lists are ILLUSTRATIVE. A message that enumerates a few states as if that were the
#: complement states a fact narrower than what the code did (#10564 review).
_MAIN_WINDOW_LEG_NEUTRAL = {
    run_id: _jobs((1, "changes", "success"), (2, "test-slow (d)", "neutral"))
    for run_id in ("1001", "1002", "1003")
}

#: The same window with the leg EXECUTED (and clean) — the control: a leg that main
#: measured must still let a genuinely new PR failure block.
_MAIN_WINDOW_LEG_EXECUTED = {
    run_id: _jobs((1, "changes", "success"), (2, "test-slow (d)", "success"))
    for run_id in ("1001", "1002", "1003")
}

#: The window's counters and its examined failing runs. `tested=3` EQUALS the examined
#: count on purpose: `tested > len(examined)` is the SUFFICIENT proof that a GREEN run
#: exists, and a green run proves only the UNCONDITIONAL (selector-`-`) legs executed —
#: a diff-gated leg must be probed — so a window that fails the inequality is the shape
#: that probes every leg (it does not have to be all-red; a `startup_failure` or a
#: debited zero-job run is enough, which is why the refusal scopes its claim to the
#: EXAMINED runs).
_STUB_PROV = {"STUB_PROV": "aaa:1001\nbbb:1002\nccc:1003\n",
              "STUB_TESTED": "3", "STUB_EXAMINED": "3"}


def _leg_case(tmp_path: Path, *, main_jobs: dict[str, str]):
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    return box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow", main_jobs=main_jobs, **_STUB_PROV)


def test_a_leg_main_never_executed_is_Unmeasured_not_introduced(tmp_path):
    """The verdict that was WRONG before this change: it read `introduced` (exit 1).

    ⚠️ Read the pre-change delta exactly: the old module has no `--main-jobs-dir` flag, so
    re-running THIS test against it exits 2 from argparse, not from the leg dimension. The
    behavioural delta was reproduced by running the pre-change blob WITHOUT the seam flag
    on the same fixture — `rc=1, VERDICT: NEW FAILURE … this PR introduced it` — where
    this fixture now yields exit 2 naming the leg. The assertion below therefore pins the
    POST-change verdict; the pre-change one is reproduced out of band and in
    `/tmp/repro-unmeasured.py`'s transcript, not claimed by this test.

    The window is measured (`tested=3`) and its rate table is non-empty, so every
    pre-existing refusal passed — and the shared decision, correctly, found no main row
    for the PR's id. What was missing is the question this asserts: did the leg the
    failure came from ever EXECUTE on main? It did not. The honest verdict is
    UNMEASURED, which blocks too, but says "nothing compared against this leg" instead
    of emitting a confident, wrong attribution.
    """
    proc = _leg_case(tmp_path, main_jobs=_MAIN_WINDOW_LEG_SKIPPED)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "VERDICT: UNMEASURED" in proc.stdout
    assert "leg coverage: test-slow=NOT EXECUTED" in proc.stdout
    assert "NEW FAILURE" not in proc.stdout
    assert "'test-slow'" in proc.stdout, "the refusal must NAME the unmeasured leg"
    # ⛔ THE REFUSAL STATES ONLY WHAT IT READ (#10564 review, ISSUE 2). The probe scans
    # the EXAMINED (failing) runs; `tested <= len(examined)` is sufficient-but-not-
    # necessary for a green run, so a `success` run may exist in this window unprobed.
    # The words must therefore scope to the run set that was actually read — the
    # unscoped form ("the window holds no run in which the leg EXECUTED") is a claim
    # about runs nothing measured, the same class as the absent-provenance defect.
    assert "no EXAMINED run of main's" in proc.stdout, proc.stdout
    assert "window holds no" not in proc.stdout, (
        "the refusal must not claim the whole window; only the examined runs were read")


def test_the_refusal_names_the_conclusions_it_actually_treats_as_not_executed(tmp_path):
    """The refusal names the EXECUTED set (generated), and marks its examples as examples.

    A `neutral` (or `stale`, `startup_failure`) leg on main is `NOT EXECUTED` — the set
    the code uses is `{success, failure, timed_out}` — so a refusal that enumerates only
    some of the others describes a narrower thing than it did. The generated clause is
    the fix for drift; the `e.g.`-marked list is illustrative on purpose, because
    GitHub can add a conclusion and that must not make the message wrong.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("new_failure_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    proc = _leg_case(tmp_path, main_jobs=_MAIN_WINDOW_LEG_NEUTRAL)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "leg coverage: test-slow=NOT EXECUTED" in proc.stdout
    # ⛔ WHAT THIS ENFORCES, exactly: the message equals the join of the constant, so a
    # STALE or PARTIAL list reds the moment `_EXECUTED_CONCLUSIONS` moves. A hardcoded
    # literal that happens to match is behaviourally identical and passes — that is the
    # digest pin's job (any module byte moves it), not this assertion's. Claiming more
    # than that here is the same overstatement class this whole review pass is about.
    executed = ", ".join(sorted(module._EXECUTED_CONCLUSIONS))
    assert f"something other than {executed}" in proc.stdout, (
        "the refusal must name the conclusions that DO count as executed, generated "
        f"from `_EXECUTED_CONCLUSIONS` ({executed}); got: {proc.stdout!r}")
    # The named states are EXAMPLES of that complement, not a completeness claim — so
    # asserting them cannot certify a list as exhaustive the way the previous wording
    # did (#10564 review, F1). `action_required` is a real conclusion in this repo
    # (`tools/ci_verdict.py:NEGATIVE_CONCLUSIONS`).
    for state in ("skipped", "cancelled", "neutral", "stale", "startup_failure",
                  "action_required"):
        assert state in proc.stdout, f"{state!r} missing from the refusal: {proc.stdout!r}"
    # ...and the list must be MARKED as illustrative, or it reads as the exhaustive
    # enumeration F1 was raised about (a mutation that drops the marker passed this test
    # until this assertion existed — the docstring claimed the marker was checked).
    assert "ILLUSTRATIVE, not exhaustive" in proc.stdout, (
        f"the example list must be marked illustrative, not exhaustive: {proc.stdout!r}")
    assert "e.g. " in proc.stdout, (
        f"the state list must be introduced as examples: {proc.stdout!r}")
    assert "the complement of" not in proc.stdout, (
        "the message must not CERTIFY its example list as complete: the gate reads only "
        "the conclusions it observes, and `absent` is not a conclusion at all")


def test_a_leg_main_did_execute_still_blocks_a_genuinely_new_failure(tmp_path):
    """The control that keeps the change from becoming a blanket refusal.

    Same fixture, same BLOCK from the shared decision — only main's window differs: the
    leg ran. A gate that answered UNMEASURED here would be the over-block the module's
    own docstring refuses ("a gate that refuses everything is not a gate").
    """
    proc = _leg_case(tmp_path, main_jobs=_MAIN_WINDOW_LEG_EXECUTED)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "VERDICT: NEW FAILURE" in proc.stdout
    assert "leg coverage: test-slow=executed (probed)" in proc.stdout


def test_a_green_window_does_not_cover_a_diff_gated_leg(tmp_path):
    """A `success` main run is NO evidence for a leg the selector may DECLINE (#10564 P1).

    The pre-fix module returned `set(legs)` for `tested > len(examined)`: every leg the
    PR failed in printed `executed (green-run)` WITHOUT reading a single job, and the
    verdict reached the shared decision — `NEW FAILURE … this PR introduced it`, exit 1 —
    for a leg main never executed. The shape is not exotic: an all-green window (empty
    provenance) satisfies the inequality always.

    `python-ci-gate` reds only a `skipped` leg whose selector is anything but `false`, and
    `test-slow` is gated on `changes.outputs.slow_run` — a run whose selector DECLINED it
    is `skipped` and still green, which is why a run-level counter proves nothing here
    (GitHub's own docs: a job skipped by an `if:` still reports SUCCESS, so the run
    conclusion cannot distinguish ran from declined). The honest answer is UNMEASURED.

    `main_jobs={}` is load-bearing: the refusal must come from the leg dimension's own
    reading of the counter, NOT from the probe's missing-listing refusal — an all-green
    window must cost zero `gh api …/jobs` calls.
    """
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    proc = box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow", main_jobs={},
                   STUB_TESTED="4", STUB_EXAMINED="0", STUB_PROV="")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "VERDICT: UNMEASURED" in proc.stdout
    assert "leg coverage: test-slow=NOT EXECUTED" in proc.stdout
    assert "NEW FAILURE" not in proc.stdout
    assert "'test-slow'" in proc.stdout, "the refusal must NAME the unmeasured leg"
    # ...and it must say WHY the counter did not reach this leg, rather than leave a
    # reader to assume the probe looked and found nothing (it never ran).
    assert "may DECLINE a diff-gated leg" in proc.stdout, proc.stdout
    assert "no recorded job listing for run" not in proc.stdout, (
        "an all-green window must be refused from the counter alone, with no jobs call")


def test_a_green_run_beside_a_skipped_leg_run_does_not_credit_the_leg(tmp_path):
    """The reviewer's own reproduction (#10564 P1), pinned: green runs + `skipped` leg.

    Nine of ten main runs green with `test-slow` SKIPPED-BY-DECLINE and one unrelated red
    is a window the counter shortcut calls "a green run exists" — but no run in it ever
    executed the leg, so crediting it produced `NEW FAILURE … this PR introduced it`
    (exit 1) for a leg main never measured. Reproduced here with the failing run's own
    listing present (so the probe has something to READ and cannot refuse for a missing
    fixture): the leg is `skipped` there too, so the honest answer is UNMEASURED.
    """
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    proc = box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow", main_jobs=_MAIN_WINDOW_LEG_SKIPPED,
                   STUB_TESTED="10", STUB_EXAMINED="3",
                   STUB_PROV=_STUB_PROV["STUB_PROV"])
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "leg coverage: test-slow=NOT EXECUTED" in proc.stdout, proc.stdout
    assert "NEW FAILURE" not in proc.stdout
    assert "no EXAMINED run of main's" in proc.stdout, proc.stdout


def test_a_green_window_still_credits_a_selector_independent_leg(tmp_path):
    """The control: where the counter DOES prove execution, the shortcut still fires.

    The unconditional rows (`-`) cannot be passed by the aggregate when skipped (#5219),
    so a `success` run really did execute them — refusing those would be the over-block
    the module's own docstring rejects ("a gate that refuses everything is not a gate").
    Pinned separately from the diff-gated case so a fix cannot degenerate into "never
    credit anything from a counter", which would hide the distinction it exists for.
    """
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    proc = box.run(jobs=_jobs((900, "surface-guard", "failure")), logs={900: NEW_LOG},
                   red_legs="surface-guard", main_jobs={},
                   STUB_TESTED="4", STUB_EXAMINED="0", STUB_PROV="")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "leg coverage: surface-guard=executed (green-run)" in proc.stdout, proc.stdout


def test_a_green_run_no_longer_suppresses_the_probe_for_a_diff_gated_leg(tmp_path):
    """`tested > len(examined)` is no longer an early RETURN — the probe still measures.

    The pre-fix shortcut short-circuited the probe, so a window holding a failing run
    whose own listing PROVES the leg executed was answered by inference (`green-run`) and
    a green run that never ran the leg was answered the same way. Here `tested=4` exceeds
    the one examined run, and that run's listing shows `test-slow (d) = success` (the push
    lane's full selection): the leg IS measured, the basis says `probed`, and the
    genuinely-new PR failure is still BLOCKED (exit 1) — the adjudication the module
    exists for survives the fix.
    """
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    proc = box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow",
                   main_jobs={"1001": _jobs((1, "changes", "success"),
                                             (2, "test-slow (d)", "success"))},
                   STUB_TESTED="4", STUB_EXAMINED="1", STUB_PROV="aaa:1001\n")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "leg coverage: test-slow=executed (probed)" in proc.stdout, proc.stdout
    assert "NEW FAILURE" in proc.stdout


def test_the_unconditional_leg_set_matches_the_aggregates_leg_table():
    """`_UNCONDITIONAL_LEGS` is pinned to the table it claims to read.

    That set is what makes a run-level counter sound, so drift in EITHER direction
    re-opens #10564's P1 silently: a row that becomes diff-gated while staying in the set
    is credited from a green run that may have declined it (a false `executed`), and an
    unconditional row MISSING from the set makes the gate refuse a leg it could prove (an
    over-block). `ci-introduced-failure` is `-` in the table and deliberately absent: it
    is the verdict job itself.
    """
    import importlib.util
    import re

    import yaml

    spec = importlib.util.spec_from_file_location("new_failure_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    script = "\n".join(str(s.get("run") or "")
                       for s in workflow["jobs"]["python-ci-gate"]["steps"])
    found = re.search(r"cat > \"\$LEGS_FILE\" <<'LEGS'\n(.*?)\nLEGS\n", script, re.S)
    assert found, "the aggregate must declare its leg table as a LEGS heredoc"
    selectors: dict[str, str] = {}
    for row in found.group(1).splitlines():
        row = row.strip()
        if not row:
            continue
        leg, _result, selected = row.split("|")
        selectors[leg.strip()] = selected.strip()
    unconditional = {leg for leg, sel in selectors.items() if sel == "-"}
    unconditional.discard("ci-introduced-failure")
    assert unconditional, "the leg table must still carry selector-`-` rows"
    assert unconditional == set(module._UNCONDITIONAL_LEGS), (
        "a leg may be credited from a run-level counter ONLY while the aggregate runs it "
        f"unconditionally (selector `-`); table={sorted(unconditional)} "
        f"constant={sorted(module._UNCONDITIONAL_LEGS)}")
    # The diff-gated rows must NOT be in the set — that is the P1 this pins.
    for gated in ("test", "test-slow", "test-carve-out", "test-concurrency-falkor",
                  "packs-compile", "test-track-b"):
        assert selectors.get(gated, "-") != "-", (
            f"{gated!r} is expected to be diff-gated in the leg table; a row that became "
            "unconditional is fine, but then this test's expectation is stale")
        assert gated not in module._UNCONDITIONAL_LEGS, (
            f"{gated!r} is diff-gated, so a green run cannot prove it executed")


def test_an_unreadable_provenance_file_is_unmeasured_never_a_traceback(tmp_path):
    """A run set we cannot READ is UNMEASURED (exit 2) — never exit 1 ("introduced").

    The file exists, so the absent-file refusal does not cover this: a `PermissionError` or
    a `UnicodeDecodeError` would escape `main()`, which maps only `Unmeasured`/`_Blocked`,
    and the process would exit 1 — the code this whole gate exists to stop emitting about
    a measurement it never took. Every OTHER read this change adds is wrapped
    (`Runner.jobs`, `counter()`); this pins the third.
    """
    box = Sandbox(tmp_path, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=1, verdict="VERDICT\tBLOCK\ttest_brand_new introduced it\n"),
        encoding="utf-8")
    proc = box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow", main_jobs={},
                   STUB_TESTED="3", STUB_EXAMINED="3",
                   STUB_PROV=_STUB_PROV["STUB_PROV"], STUB_PROV_BAD_UTF8="1")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "VERDICT: UNMEASURED" in proc.stdout
    assert "is UNREADABLE" in proc.stdout
    assert "Traceback" not in proc.stderr, (
        "an unreadable run set must refuse, not crash: " + proc.stderr)


def test_a_missing_main_job_listing_is_unmeasured_never_unexecuted(tmp_path):
    """A missing listing is not "the run had no jobs" — it refuses (exit 2).

    Without this, the leg dimension could read a fixture gap as "the leg never ran" and
    manufacture a refusal from a recording bug rather than from a measurement.
    """
    proc = _leg_case(tmp_path, main_jobs={})          # provenance names runs, no listings
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "no recorded job listing for run" in proc.stdout


# ── the two timeout bounds (#13513) ─────────────────────────────────────────
#
# WHY THESE CASES EXIST AT ALL. `ci-introduced-failure` feeds the REQUIRED
# `python-ci-gate`, and until #13513 both of its subprocess sites carried ONE hardcoded
# `timeout=300`. The main-baseline sweep (`ci-failure-set.sh --main-union-rates 10`)
# queries ten main runs' failing sets and reads each failing job's log; measured on run
# 44308191683 attempt 2 it hit exactly 300 s, the module raised `Unmeasured`, and the
# required check failed CLOSED over a tree it could certify — a repo-wide merge block on
# a PR whose remaining reds were main's own (3 of 3 PRs that reached the predicate that
# morning). The bound is now ENV-DECLARED and paired with a total budget, so the two
# cases below pin the two ways that arrangement can go wrong: a bound nobody can read,
# and a budget spent before a verdict.

def _budget_case(root: Path) -> Sandbox:
    """A sandbox whose whole pipeline SUCCEEDS, so only a timeout bound can refuse it.

    The stand-in decision answers CLEAN and writes its verdict, and `Sandbox.env`'s
    default window is self-consistent (`STUB_PROV`/`STUB_EXAMINED` name the one examined
    run whose listing `Sandbox.run` always writes) — so pre-fix each case below exits 0
    with `VERDICT: CLEAN`, and `pytest` sees the assertion fail rather than an unrelated
    refusal. That is the non-vacuity: the cases fail on the OLD code by PASSING a tree
    the new code refuses to certify without a readable bound.
    """
    box = Sandbox(root, copy_exemption=False)
    (box.agent_infra / "scripts" / "ci_exemption.py").write_text(
        _decision_stub(rc=0, verdict="VERDICT\tCLEAN\texempt=1\n"), encoding="utf-8")
    return box


def _budget_run(box: Sandbox, **env: str) -> subprocess.CompletedProcess:
    return box.run(jobs=_jobs((900, "test-slow (d)", "failure")), logs={900: NEW_LOG},
                   red_legs="test-slow", **env)


@pytest.mark.parametrize("bad", ["not-a-number", "0", "-5", "inf", "nan"])
def test_an_unreadable_timeout_bound_is_unmeasured_never_defaulted(tmp_path, bad):
    """A bound that cannot be READ is UNMEASURED — never silently the 300 s default.

    This is the failure that would silently reinstate #13513: if `_seconds_env`
    defaulted on a parse error, a typo in the workflow's `NFG_SUBPROCESS_TIMEOUT` would
    leave the caller believing it had raised the bound while the gate kept dying at
    300 s — and the run would look like a generic UNMEASURED rather than a
    misconfiguration. The refusal must NAME the variable.
    """
    proc = _budget_run(_budget_case(tmp_path), NFG_SUBPROCESS_TIMEOUT=bad)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "NFG_SUBPROCESS_TIMEOUT" in proc.stdout, (
        f"the refusal must name the variable that could not be read ({bad!r}): "
        f"{proc.stdout!r}")
    assert "VERDICT: UNMEASURED" in proc.stdout
    assert "VERDICT: CLEAN" not in proc.stdout


def test_an_exhausted_verification_budget_names_the_budget_and_fails_closed(tmp_path):
    """The budget is enforced ACROSS calls, and running out is exit 2 that NAMES it.

    `NFG_TOTAL_BUDGET_S` exists because a per-call bound alone cannot bound the JOB: the
    calls are sequential, so N x per-call can exceed the job's `timeout-minutes`, and a
    job killed at its cap reports `timed_out` — which the aggregate reds with no message
    naming what ran out. The module must therefore refuse FIRST, in its own words. A
    budget too small to make one call is the cheapest case that proves it does.
    """
    proc = _budget_run(_budget_case(tmp_path), NFG_TOTAL_BUDGET_S="0.001")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "verification budget" in proc.stdout and "NFG_TOTAL_BUDGET_S" in proc.stdout, (
        f"the refusal must say the BUDGET ran out and name it: {proc.stdout!r}")
    assert "VERDICT: UNMEASURED" in proc.stdout
    assert "VERDICT: CLEAN" not in proc.stdout


def test_the_workflow_never_declares_a_bound_tighter_than_the_module_fallback():
    """The workflow's declared bounds are never TIGHTER than the module's fallbacks.

    DELIBERATELY not named "the defaults are the workflow's numbers" — they are not,
    and the difference is load-bearing: the module falls back to
    ``_DEFAULT_SUBPROCESS_BOUND_S`` / ``_DEFAULT_TOTAL_BUDGET_S``, which are knowingly
    TIGHTER than the ``NFG_SUBPROCESS_TIMEOUT`` / ``NFG_TOTAL_BUDGET_S`` this workflow
    declares (a missing env therefore degrades to the module's own numbers — that
    residual is real and is NOT what this test covers; an env that is present but
    unreadable is `UNMEASURED`, pinned by
    `test_an_unreadable_timeout_bound_is_unmeasured_never_defaulted`).

    What is asserted here is the direction that must never invert: the workflow — the
    door that decides this job's budget in practice — may not declare LESS time than
    the fallback. A per-call bound declared below the module's own default is tighter
    than the value #13513 was filed against (300 s, the sweep that timed out), i.e. it
    reintroduces the defect by configuration, and without this assertion every other
    pin in this file stays green through it (the cap test only checks
    `per_call <= budget`).

    ⛔ EQUALITY IS REFUSED, not merely "less". The comparison is `>` and not `>=`,
    because the fallback IS the 300 s literal that timed out on run `44308191683`
    attempt 2: an env declaring exactly 300 does not "match the fallback", it puts
    the measured-too-short bound back in the door that actually decides this job's
    budget. `>=` read that mutant GREEN — `300 >= 300` — and the `600 -> 300` mutant
    reddened no row anywhere in the tree (mutation-attributed on #13538's review).
    """
    import yaml

    module = _gate_module()
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "python-ci.yml")
                              .read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["ci-introduced-failure"]["steps"]
                if (s.get("env") or {}).get("NFG_TOTAL_BUDGET_S") is not None)
    assert module._DEFAULT_SUBPROCESS_BOUND_S <= module._DEFAULT_TOTAL_BUDGET_S, (
        "the module's default per-call bound must fit inside its default total budget")
    per_call = float(step["env"]["NFG_SUBPROCESS_TIMEOUT"])
    assert per_call > module._DEFAULT_SUBPROCESS_BOUND_S, (
        f"the workflow declares NFG_SUBPROCESS_TIMEOUT={per_call:.0f}s, not ABOVE the "
        f"module's own default ({module._DEFAULT_SUBPROCESS_BOUND_S:.0f}s) — that is "
        "a per-call bound AT OR BELOW the 300 s sweep that caused #13513, "
        "reintroducing it by configuration; raise the declared bound rather than "
        "lowering the default. `>=` is not enough: the fallback IS that 300 s "
        "literal, so an env declaring exactly it passed `>=` while putting the "
        "timed-out bound back in the door that decides the budget")
    assert float(step["env"]["NFG_TOTAL_BUDGET_S"]) >= module._DEFAULT_TOTAL_BUDGET_S, (
        "the workflow may not declare LESS budget than the module assumes by default: "
        "a caller that forgot the env would then be given more time than the job's own "
        "cap allows for")
