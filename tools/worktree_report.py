#!/usr/bin/env python3
"""#10220 — a lane's outcome must survive a reply that never arrives.

THE PROBLEM THIS TOOL EXISTS FOR
--------------------------------
A dispatched lane whose reply is truncated, killed at a silence threshold, or
queued behind a rate limit leaves *nothing* behind: the work is real, green and
on disk, but the parent sees only silence, and "no report" cannot be told apart
from "still working" or "failed". Two measured incidents (#8933 stage 1, #10122)
had complete, green work recovered only because a human guessed to run
`git status` inside `.worktrees/`.

The owner ruling relayed on #10220 (2026-10-28) makes the fix an ARTIFACT rather
than a message, in the ruling's own words:

    every lane writes `WORKTREE-REPORT.md` before it exits: worktree + branch,
    files changed, each suite run with pass/fail/skip counts, the commands used,
    and anything it could not do … include the suite commands verbatim (the
    verifier has no other way to tell "ran 37 tests" from "wrote 37").

WHY A TOOL AND NOT A TEMPLATE
-----------------------------
A template makes "37 passed" and "37 passed" identical text, so the verifier the
ruling asks for (#2977) would have nothing to read. This tool therefore closes
the three ways a report can lie, mechanically:

1. **There is no input path for a count.** `run` executes the command, streams the
   child's stdout/stderr straight to `.worktree-report/logs/NN-<slug>.log`, and
   derives the numbers BY PARSING THAT LOG. No `--passed`/`--counts` flag exists
   (`tests/test_worktree_report.py` pins its absence), so a number cannot be typed.
2. **The log must exist and be unmodified.** `check` re-hashes the cited log;
   deleting it fails `suite-log-missing`, editing it fails `suite-log-hash-mismatch`.
3. **The numbers are re-derived, not trusted.** `check` re-parses the log and
   compares it with the recorded counts (`suite-counts-differ`), so a count edited
   in the record is caught by the log it cites.

   ⛔ 2 AND 3 GRADE THE ROWS IN `suites` — the CURRENT evidence — AND ONLY THOSE (#4157).
   A row a re-run replaced is moved to `superseded_suites`, where it is the AUDIT TRAIL:
   its log is not re-hashed, its counts are not re-derived, and its existence is not
   checked. That is deliberate — grading retired rows would restore the permanent
   INVALID that re-running a corrected command is supposed to clear, which is the whole
   of #4157 — so the guarantee here is "the rows this report merges on", never "every log
   this report ever cited".

4. **The human-readable half is sealed.** Every render ends with a digest of the
   markdown it produced, and `check` recomputes it (`report-digest-mismatch`), so
   the numbers a REVIEWER reads cannot be edited away from the numbers the logs
   support.

   Stated limit, so nobody reads more into this than it does: a lane that rewrites
   the log, then its sha256, then the recorded counts produces an internally
   consistent artifact that nothing on this disk can tell from a real run. No
   on-disk scheme closes that — the merge path's fresh-context reviewer
   (`agent-infra#2977`) is the remaining guarantee, and the point of this artifact
   is that a reviewer now has something checkable to read

A red suite is *valid evidence* and is recorded honestly — `check` exits `3` for
it, never `0`, so a caller can never read red evidence as a pass.

WHAT LIVES WHERE (all inside the worktree, none of it product source)
--------------------------------------------------------------------
    WORKTREE-REPORT.md                      the human- and parent-readable artifact
    .worktree-report/state.json             the machine record the checker reads
    .worktree-report/logs/NN-<slug>.log     verbatim child output, one file per run

`init` writes the skeleton BEFORE the first test run, so a lane killed mid-run
still leaves its worktree, branch and file list behind — that is indicator (2) of
#10220, and it is why the report is rendered again before each command starts.

SCOPE — the split the issue body demands (no duplicate implementation)
---------------------------------------------------------------------
This tool is the PRODUCER + FORMAT AUTHORITY. The merge-path consumer that
refuses an unevidenced report is `agent-infra#2977` (`merge-one.sh`); it calls
`worktree_report.py check` instead of writing a second parser for a format it
does not own. Nothing here gates a merge on its own.

USAGE
-----
    uv run python tools/worktree_report.py init --issue 10220
    uv run python tools/worktree_report.py run --cmd 'uv run pytest tests/x.py -q'
    uv run python tools/worktree_report.py run --name lint --cmd 'uv run ruff check tools/x.py'
    uv run python tools/worktree_report.py note --not-done 'docker lane unavailable'
    uv run python tools/worktree_report.py write        # re-render (refreshes files changed)
    uv run python tools/worktree_report.py check [--json]

EXIT CODES
----------
`run`   exits with the first non-zero suite code it recorded (0 = every command
        exited 0) — the report is written either way, so a red suite is recorded,
        not hidden.
`check` 0 = report is valid evidence AND every recorded suite exited 0 ·
        3 = report is valid evidence but records a failing suite (the honest red;
               never conflate this with 0) ·
        1 = the report is missing, empty, incomplete or fabricated (rules named) ·
        2 = usage/environment error.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import (`from datetime import UTC`) would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/worktree_report.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/worktree_report.py`"
    )

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

REPORT_NAME = "WORKTREE-REPORT.md"
TMP_PREFIX = ".worktree-report.tmp."
STATE_DIR = ".worktree-report"
STATE_NAME = "state.json"
LOGS_DIR = "logs"
STATE_VERSION = 1
TAIL_LINES = 15
# The sections a reader (and the #2977 verifier) is promised. A report missing one
# of these is not the artifact the ruling describes, however long it is.
REQUIRED_SECTIONS = ("## Files changed", "## Suites run", "## Could not do")

# pytest's canonical summary counter. Deliberately the SAME pattern as
# `tools/ci_timing.py::COUNT_RE` (the fleet's one authority for reading counts out
# of pytest output) — pinned by
# `tests/test_worktree_report.py::test_count_regex_stays_the_single_authority`
# rather than imported, so this tool pays no import cost for a 5k-line module.
COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|error|skipped|xfailed|xpassed)")
# Only pytest's SUMMARY line is a count, never a line of a test's own output: a
# test that prints "3 passed" must not become the lane's evidence. The shape
# pytest emits is `<counters> in <D>.<D>s`, optionally wrapped in `=` rules.
# pytest appends ` (0:07:33)` once a run passes a minute, so the tail is optional —
# dropping it made every suite longer than 60 s record "no counts parsed" (measured on
# tests/test_ci_selection.py: `346 passed, 1 skipped, 4 warnings in 453.21s (0:07:33)`).
PYTEST_SUMMARY_RE = re.compile(
    r"^(?P<body>(?:\d+\s+[a-z]+(?:,\s*)?)+)\s+in\s+[\d.]+s(?:\s*\([^)]*\))?$"
)
_TOTAL_KEYS = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed")
# The render's own tamper seal (`state_digest`), verified by `check`.
DIGEST_RE = re.compile(r"<!-- report-digest: ([0-9a-f]{64}) -->\n?$")


# ── small helpers ────────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git(wt: Path, *args: str) -> str | None:
    """Run git in `wt`; None on any failure (a non-git dir is a usage error, not a traceback)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(wt), *args], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _target(args: argparse.Namespace) -> Path:
    """The worktree an invocation acts on: `--worktree`, else the current directory."""
    return Path(args.worktree) if args.worktree else Path.cwd()


def worktree_root(path: Path) -> Path:
    """The git worktree containing `path` (a linked worktree resolves to ITSELF, not the hub)."""
    resolved = Path(path).expanduser().resolve()
    top = _git(resolved, "rev-parse", "--show-toplevel")
    if top:
        return Path(top)
    if not resolved.is_dir():
        raise SystemExit(f"worktree_report: {resolved} is not a directory")
    return resolved


def _branch(wt: Path) -> str:
    name = _git(wt, "rev-parse", "--abbrev-ref", "HEAD") or ""
    if name and name != "HEAD":
        return name
    sha = _git(wt, "rev-parse", "--short", "HEAD") or "unknown"
    return f"DETACHED@{sha}"


def _head(wt: Path) -> str:
    return _git(wt, "rev-parse", "HEAD") or ""


def _base_sha(wt: Path) -> str:
    """What "files changed" is measured against: merge-base with origin/main, else the root commit.

    The fallback matters: a worktree whose remote-tracking ref is missing (a fresh
    clone of a fork, a detached repro) must still produce a file list rather than
    an empty one that reads as "nothing changed".
    """
    for ref in ("origin/main", "origin/master", "origin/HEAD"):
        base = _git(wt, "merge-base", ref, "HEAD")
        if base:
            return base
    return _git(wt, "rev-list", "--max-parents=0", "HEAD") or ""


def files_changed(wt: Path, base: str) -> list[tuple[str, str]]:
    """Tracked changes against `base` PLUS untracked files — a lane's new test file is untracked.

    This report's own artifacts are excluded: a report that lists itself as one of the
    lane's changed files is noise, and it would also read as a change in a repo that
    has not gitignored them (#10220 ships that gitignore entry, the exclusion does not
    depend on it).
    """
    rows: list[tuple[str, str]] = []
    if base:
        diff = _git(wt, "diff", "--name-status", base) or ""
        for line in diff.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                rows.append((parts[0], parts[-1]))
    untracked = _git(wt, "ls-files", "--others", "--exclude-standard") or ""
    rows.extend(("??", line) for line in untracked.splitlines() if line)
    return [row for row in rows if not _is_own_artifact(row[1])]


def _is_own_artifact(path: str) -> bool:
    return (
        path in (REPORT_NAME, STATE_DIR)
        or path.startswith(f"{STATE_DIR}/")
        or Path(path).name.startswith(TMP_PREFIX)
    )



def parse_counts(text: str) -> dict[str, int] | None:
    """Counts from the LAST pytest summary line in `text`, or None when the command is not pytest.

    None is a legitimate answer (a lint or markdown run has no counts): the proof
    for such a command is its exit code and the verbatim log, not a number.
    """
    for raw in reversed(text.splitlines()):
        line = raw.strip().strip("=").strip()
        if not line:
            continue
        match = PYTEST_SUMMARY_RE.match(line)
        if not match:
            continue
        pairs = COUNT_RE.findall(match.group("body"))
        if not pairs:
            continue
        counts: dict[str, int] = {}
        for number, word in pairs:
            key = "errors" if word == "error" else word
            counts[key] = counts.get(key, 0) + int(number)
        return counts
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _slug(command: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", command.lower()).strip("-")
    return (slug[:40].rstrip("-")) or "suite"


def _log_tail(path: Path) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-TAIL_LINES:]


# ── state ────────────────────────────────────────────────────────────────────


def _state_path(wt: Path) -> Path:
    return wt / STATE_DIR / STATE_NAME


def load_state(wt: Path) -> dict[str, Any] | None:
    path = _state_path(wt)
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return None
    state.setdefault("suites", [])
    state.setdefault("superseded_suites", [])
    state.setdefault("not_done", [])
    return state


@contextmanager
def _state_lock(wt: Path) -> Iterator[None]:
    # Lock a stable inode: replacing state.json must not let a second writer in.
    path = _state_path(wt).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _atomic_write(path: Path, text: str) -> None:
    # mkstemp creates 0o600, and os.replace would make that the published file's mode
    # — narrowing an artifact Path.write_text left readable (#7957 H2). Create the temp
    # with 0o666 so the kernel applies the umask, and keep an existing file's mode.
    try:
        existing_mode: int | None = path.stat().st_mode & 0o777
    except FileNotFoundError:
        existing_mode = None
    fd = -1
    tmp = Path()
    for seq in range(8):
        tmp = path.parent / f"{TMP_PREFIX}{path.name}.{os.getpid()}.{seq}"
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            break
        except FileExistsError:
            continue
    if fd < 0:
        raise FileExistsError(f"could not create a unique temp beside {path}")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        try:
            if existing_mode is not None:
                os.fchmod(f.fileno(), existing_mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class _GitContext(NamedTuple):
    head: str
    branch: str
    base: str
    changed_files: list[tuple[str, str]]


def _collect_git_context(wt: Path, state: dict[str, Any] | None) -> _GitContext:
    base = (state.get("base_sha") or "") if state is not None else _base_sha(wt)
    branch = state["branch"] if state is not None else _branch(wt)
    return _GitContext(_head(wt), branch, base, files_changed(wt, base))


@contextmanager
def _report_update(
    wt: Path, *, force: bool = False
) -> Iterator[tuple[dict[str, Any] | None, _GitContext]]:
    # The unlocked read only selects the diff base. Always edit the latest locked
    # state, retrying Git outside the lock if a concurrent reset changed the base.
    while True:
        snapshot = None if force else load_state(wt)
        git_ctx = _collect_git_context(wt, snapshot)
        with _state_lock(wt):
            state = None if force else load_state(wt)
            if (state is None) != (snapshot is None):
                continue
            if state is not None and (state.get("base_sha") or "") != git_ctx.base:
                continue
            yield state, git_ctx
            return


def resolve_state(
    wt: Path, issue: str | None, state: dict[str, Any] | None, git_ctx: _GitContext
) -> dict[str, Any]:
    """Load the recorded state, or start one — never silently discarding a READABLE state.

    A missing state is the normal first run. An UNREADABLE one (truncated JSON, a
    version this tool does not know) is replaced, but LOUDLY: the suites it held are
    gone, and a lane must not be able to believe it re-ran everything when it did not.
    """
    if state is not None:
        if issue and not state.get("issue"):
            state["issue"] = issue
        return state
    if _state_path(wt).exists():
        print(
            f"worktree_report: ⚠ {_state_path(wt)} is unreadable (not version "
            f"{STATE_VERSION}) — starting a fresh record; any suite it held is gone",
            file=sys.stderr,
        )
    return new_state(wt, issue, git_ctx)


def new_state(wt: Path, issue: str | None, git_ctx: _GitContext) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "issue": issue or "",
        "worktree": str(wt),
        "branch": git_ctx.branch,
        "base_sha": git_ctx.base,
        "started_at": _now(),
        "suites": [],
        # ⛔ EARLIER RUNS OF A RE-RUN COMMAND LIVE HERE, NEVER IN `suites` (#4157).
        # `suites` is THE CURRENT STATEMENT of this lane's evidence — one row per command —
        # and every consumer of it (the merge gate's staleness arm, `check`, the rendered
        # report) reads it that way. This key is the audit trail: rows are MOVED here with a
        # `superseded_by` pointer, timestamps and log paths intact, and the log FILE stays on
        # disk (`run` never deletes one). Only `run` writes here, so a bare `write`/`note`/
        # `init` re-render still cannot retire a row — the anti-laundering property the gate's
        # `any()` arm exists for is preserved by construction, not relaxed.
        "superseded_suites": [],
        "not_done": [],
    }


# ── render ───────────────────────────────────────────────────────────────────


def _cell(text: str) -> str:
    """Escape a value for a markdown table cell (a command may contain `|`, or a newline)."""
    return " ".join(text.splitlines()).replace("|", "\\|")


def _counts_cell(counts: dict[str, int] | None, key: str) -> str:
    if counts is None:
        return "—"
    return str(counts.get(key, 0))


def _verdict_line(state: dict[str, Any]) -> str:
    suites = state["suites"]
    failed = [s for s in suites if s.get("exit") not in (0, None)]
    running = [s for s in suites if s.get("exit") is None]
    parts = [f"**{len(suites)} suite(s) recorded**"]
    if running:
        parts.append(f"**{len(running)} still running/incomplete**")
    parts.append(f"**{len(failed)} failed**")
    superseded = state.get("superseded_suites") or []
    if superseded:
        parts.append(f"**{len(superseded)} superseded re-run(s), kept below**")
    if state["not_done"]:
        parts.append(f"**{len(state['not_done'])} noted as not done**")
    return " · ".join(parts)


def render(wt: Path, state: dict[str, Any], git_ctx: _GitContext) -> str:
    head = git_ctx.head
    out: list[str] = []
    out.append(f"# WORKTREE-REPORT — `{state['branch']}`")
    out.append("")
    out.append(
        "<!-- #10220: generated by `tools/worktree_report.py`. The counts below are parsed from the"
    )
    out.append(
        "     cited logs and are re-derived by `check`, so a hand-written number cannot pass."
    )
    out.append("     Do not hand-edit: run `write` (or another `run`) instead. -->")
    out.append("")
    if state.get("issue"):
        out.append(f"- **Issue:** #{state['issue']}")
    out.append(f"- **Worktree:** `{state['worktree']}`")
    out.append(f"- **Branch:** `{state['branch']}`")
    base = (state.get("base_sha") or "")[:12]
    out.append(f"- **Base:** `{base or 'unknown'}` → **head at write:** `{head[:12]}`")
    out.append(f"- **Started:** {state['started_at']} · **Written:** {_now()}")
    out.append(f"- {_verdict_line(state)}")
    out.append("")
    out.append("## Files changed")
    out.append("")
    rows = git_ctx.changed_files
    if rows:
        out.append("| status | path |")
        out.append("|---|---|")
        out.extend(f"| `{_cell(status)}` | `{_cell(path)}` |" for status, path in rows)
    else:
        out.append(f"_No files changed against `{base or 'HEAD'}`._")
    out.append("")
    out.append("## Suites run")
    out.append("")
    if not state["suites"]:
        out.append(
            "_None recorded yet. A report with no suite is NOT evidence of a green change — "
            "`check` refuses it (`no-suites`)._"
        )
    else:
        out.append(
            "| # | exit | passed | failed | skipped | other | duration | command | log (sha256) |"
        )
        out.append("|---|---|---|---|---|---|---|---|---|")
        for suite in state["suites"]:
            counts = suite.get("counts")
            other = "—"
            if counts is not None:
                other = ", ".join(
                    f"{key}={counts[key]}" for key in ("errors", "xfailed", "xpassed") if counts.get(key)
                ) or "—"
            exit_code = "…running" if suite.get("exit") is None else str(suite["exit"])
            duration = (
                "—" if suite.get("duration_s") is None else f"{suite['duration_s']:.1f}s"
            )
            sha = (suite.get("log_sha256") or "")[:12] or "—"
            out.append(
                f"| {suite['n']} | {exit_code} | {_counts_cell(counts, 'passed')} | "
                f"{_counts_cell(counts, 'failed')} | {_counts_cell(counts, 'skipped')} | "
                f"{other} | {duration} | {_cell(suite['command'])} | "
                f"`{_cell(suite['log'])}` ({sha}) |"
            )
        out.append("")
        for suite in state["suites"]:
            out.append(f"### Suite {suite['n']} — {suite.get('label') or suite['n']}")
            out.append("")
            exit_code = "not finished" if suite.get("exit") is None else f"exit {suite['exit']}"
            out.append(f"- **{exit_code}** · log `{_cell(suite['log'])}`")
            out.append("")
            out.append("Command, verbatim as executed:")
            out.append("")
            out.append("````text")
            out.append(str(suite["command"]))
            out.append("````")
            tail = _log_tail(wt / suite["log"]) if suite.get("log") else []
            if tail:
                out.append("")
                out.append(f"Output, last {TAIL_LINES} lines:")
                out.append("")
                out.append("````text")
                out.extend(tail)
                out.append("````")
            out.append("")
    superseded = state.get("superseded_suites") or []
    if superseded:
        # ⛔ AN AUDIT TRAIL, NOT EVIDENCE (#4157). Rendered BELOW `## Suites run` — never in the
        # header, whose fixed layout the merge gate validates positionally — and never graded by
        # `check`: a re-run of the same command replaced these rows as the current statement of
        # that suite. The log files stay on disk, so the older output is still readable.
        out.append("## Superseded re-runs")
        out.append("")
        out.append(
            "_Earlier runs of the SAME verbatim command. A re-run supersedes the row it "
            "replaces: the newer run is the current statement of that suite's evidence, and "
            "only `run` can retire a row — a bare `write`/`note`/`init` re-render never does. "
            "`run` never deletes these logs._"
        )
        out.append("")
        out.append("| # | superseded by | exit | finished | command | log (sha256) |")
        out.append("|---|---|---|---|---|---|")
        for suite in superseded:
            exit_code = "not finished" if suite.get("exit") is None else str(suite["exit"])
            sha = (suite.get("log_sha256") or "")[:12] or "—"
            out.append(
                f"| {suite.get('n', '?')} | {suite.get('superseded_by', '?')} | {exit_code} | "
                f"{_cell(str(suite.get('finished_at') or '—'))} | "
                f"{_cell(str(suite.get('command') or ''))} | "
                f"`{_cell(str(suite.get('log') or '—'))}` ({sha}) |"
            )
        out.append("")
    out.append("## Could not do")
    out.append("")
    if state["not_done"]:
        out.extend(f"- {item}" for item in state["not_done"])
    else:
        out.append("_Nothing recorded._")
    out.append("")
    out.append("## How to verify this report")
    out.append("")
    out.append("```bash")
    out.append("uv run python tools/worktree_report.py check")
    out.append("```")
    out.append("")
    return "\n".join(out)


def report_digest(body: str) -> str:
    """The seal over the rendered markdown, so a hand-edited report is detectable.

    The md is the half a human (and a reviewer) reads. Without a seal, a lane could leave
    the log and the state truthful and edit only the markdown it is judged on — which is
    exactly the "wrote 37 vs ran 37" failure at the human-facing layer. The digest covers
    every byte render() produced, and `check` recomputes it from the file it was given.
    """
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_report(wt: Path, state: dict[str, Any], git_ctx: _GitContext) -> Path:
    """Render the report and record which head it describes (the checker's staleness signal)."""
    state["head_at_write"] = git_ctx.head
    body = render(wt, state, git_ctx)
    path = wt / REPORT_NAME
    _atomic_write(_state_path(wt), json.dumps(state, indent=2, sort_keys=True) + "\n")
    _atomic_write(path, f"{body}<!-- report-digest: {report_digest(body)} -->\n")
    return path


# ── subcommands ──────────────────────────────────────────────────────────────


def cmd_init(args: argparse.Namespace) -> int:
    wt = worktree_root(_target(args))
    with _report_update(wt, force=args.force) as (existing, git_ctx):
        state = existing or new_state(wt, args.issue, git_ctx)
        if args.issue and not state.get("issue"):
            state["issue"] = args.issue
        path = write_report(wt, state, git_ctx)
    if existing:
        print(f"worktree_report: kept existing state, re-rendered {path}")
        print(f"worktree_report: {len(state['suites'])} suite(s) already recorded")
        return 0
    print(f"worktree_report: wrote skeleton {path}")
    print(
        "worktree_report: run each suite THROUGH this tool "
        "(`run --cmd '<verbatim command>'`) so the counts come from real output"
    )
    return 0


def _kill_process_group(pid: int) -> None:
    """SIGKILL the process GROUP led by ``pid`` (POSIX), never just the shell.

    ⛔ A timed-out suite is a TREE, not a process: `sh -c` → `uv run` → `pytest` →
    xdist workers. `subprocess.run(timeout=)` kills only the first, and every one
    below it keeps the log's file descriptor open and keeps writing — so the bytes
    this function's caller hashes are not the bytes on disk a second later, and
    `check` reports `suite-log-hash-mismatch` on a lane that did nothing wrong
    (#10220 / agent-infra#2977).

    `os.killpg` is used through the standard library only, and a group that is
    already gone is success: `ProcessLookupError` means the whole tree exited
    between the timeout and this call, which is the outcome we want.
    """
    import contextlib
    import signal

    # `pid` IS the group id when the leader is already gone: `start_new_session=True`
    # made it a session leader, so nothing else could have taken that id in between.
    group = pid
    with contextlib.suppress(ProcessLookupError, OSError):
        group = os.getpgid(pid)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(group, signal.SIGKILL)


def _await_group_gone(pid: int, timeout_s: float = 60.0) -> bool:
    """Wait (bounded) until no process remains in ``pid``'s group.

    A SIGKILLED process in uninterruptible sleep (`D`) can outlive the signal and
    finish its write afterwards — measured 2026-12-01, a pytest child stayed in `D`
    for minutes after SIGKILL and kept appending to the log. The hash is taken
    AFTER this returns, so the wait is what makes the evidence stable; the bound
    is what keeps an unfkillable writer from hanging the lane forever (the caller
    proceeds and the log is simply what survives).
    """
    import contextlib
    import signal

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except (ProcessLookupError, OSError):
            return True
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGKILL)
        time.sleep(0.2)
    return False


def _register_suite(wt: Path, args: argparse.Namespace, command: str) -> tuple[int, str]:
    with _report_update(wt) as (existing, git_ctx):
        state = resolve_state(wt, args.issue, existing, git_ctx)
        # ⛔ NEXT number from the MAXIMUM already used, never from the COUNT. A lane
        # that loses a suite entry (an interrupted `run`, a state repaired by hand)
        # leaves a GAP in `n` — this repo's own #10474 lane held 1,2,3,4,6,7 — and
        # `len(suites) + 1` then re-mints an EXISTING n: the new command's output
        # overwrites that suite's log (`{n:02d}-{slug}.log`), and `check`
        # re-derives the earlier suite's hash against the overwritten file and
        # reports `suite-log-hash-mismatch` on evidence it has just destroyed. That
        # is a false INVALID on honest work, and the merge path refuses on it
        # (agent-infra#2977) — a fault of the instrument, not of the lane.
        # ⛔ ACROSS SUPERSEDED ROWS TOO (`_suite_numbers`): a retired row keeps its log file,
        # so its number is still in use and re-minting it would overwrite that log.
        number = max(_suite_numbers(state), default=0) + 1
        # ⛔ THE REMEDY MUST CONVERGE (#4157). Retire the rows this run replaces BEFORE the new
        # row is appended, so the state carries ONE current row per command and the gate's
        # per-suite staleness arm (`suites[*].finished_at`) sees the head's evidence, not the
        # pre-head row the lane has since re-run.
        slug = _slug(command)
        logs = wt / STATE_DIR / LOGS_DIR
        logs.mkdir(parents=True, exist_ok=True)
        # A force-init can reset numbering while an old command still owns its log.
        while True:
            log_path = logs / f"{number:02d}-{slug}.log"
            try:
                log_path.touch(exist_ok=False)
                break
            except FileExistsError:
                number += 1
        log_rel = str(log_path.relative_to(wt))
        _supersede_prior_runs(state, command, number)
        entry: dict[str, Any] = {
            "n": number,
            "label": (args.name if args.name and len(args.cmd) == 1 else slug),
            "command": command,
            "exit": None,
            "counts": None,
            "duration_s": None,
            "log": log_rel,
            "log_sha256": None,
            "started_at": _now(),
            "finished_at": None,
        }
        state["suites"].append(entry)
        # ⛔ Rendered BEFORE the child starts: this is the line that makes a lane
        # killed at the silence threshold recoverable — the command and the worktree
        # are on disk even though the suite (and the reply) never finished.
        write_report(wt, state, git_ctx)
        return number, log_rel


def cmd_run(args: argparse.Namespace) -> int:
    wt = worktree_root(_target(args))
    first_nonzero = 0
    for command in args.cmd:
        number, log_rel = _register_suite(wt, args, command)
        log_path = wt / log_rel
        started = time.monotonic()
        with log_path.open("w", encoding="utf-8") as handle:
            # ⛔ `shell=True` on purpose: the command IS the artifact, and it is the
            # lane's own verbatim invocation — re-parsing it into argv would
            # stop the report from showing what the lane actually ran.
            # ⛔ AND `start_new_session=True` IS LOAD-BEARING (#10220/#2977): a
            # timed-out suite must be killed as a PROCESS GROUP. `subprocess.run(timeout=)`
            # kills only the direct child — the shell — so a grandchild (`uv run` →
            # `pytest`, or `pytest-xdist`'s workers) SURVIVES, keeps the log's file
            # descriptor open and KEEPS WRITING after this function hashed it. The
            # recorded `log_sha256` then no longer matches the file, and `check`
            # reports `suite-log-hash-mismatch` — a FALSE INVALID on honest work, the
            # exact class the comment above the suite numbering calls "a fault of the
            # instrument, not of the lane". MEASURED 2026-12-01 in this worktree: a
            # 90-file selection timed out at 5400 s, `uv run pytest` (pid 2161327) and
            # its pytest child (2161492) were still alive 1 h 46 m later and still
            # appending to the log.
            # S602 suppressed below: `command` is the exact string a lane passed to
            # `run --cmd '<command>'`. Parsing it as a shell line IS the documented
            # interface — the lane wants the command it would have typed — and the lane
            # runs this on its own machine as its own user.
            process = subprocess.Popen(  # noqa: S602
                command,
                shell=True,
                cwd=str(wt),
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                process.wait(timeout=args.timeout)
                exit_code = process.returncode
            except subprocess.TimeoutExpired:
                # SIGKILL the GROUP (the shell is its session leader, so every
                # descendant is in it), then wait for the group to be GONE before the
                # log is read — an unfkillable `D`-state writer would otherwise append
                # between the hash and the verdict. `killpg(pgid, 0)` is the
                # existence probe and needs no library.
                _kill_process_group(process.pid)
                process.wait()
                _await_group_gone(process.pid, timeout_s=60.0)
                handle.write(f"\n[worktree_report] TIMEOUT after {args.timeout}s\n")
                handle.flush()
                exit_code = 124
        text = log_path.read_text(encoding="utf-8", errors="replace")
        counts = parse_counts(text)
        result = {
            "exit": exit_code,
            "counts": counts,
            "duration_s": round(time.monotonic() - started, 1),
            "log_sha256": _sha256(log_path),
            "finished_at": _now(),
        }
        with _report_update(wt) as (state, git_ctx):
            # An identical command may have retired this row, or init --force discarded it.
            if state is not None:
                for entry in state["suites"] + state["superseded_suites"]:
                    if entry.get("n") == number and entry.get("log") == log_rel:
                        entry.update(result)
                        write_report(wt, state, git_ctx)
                        break
        summary = "no counts parsed (not a pytest-shaped suite)" if counts is None else ", ".join(
            f"{counts[key]} {key}" for key in _TOTAL_KEYS if counts.get(key)
        ) or "no tests"
        print(f"worktree_report: suite {number} exit {exit_code} — {summary} — log {log_rel}")
        if exit_code != 0 and first_nonzero == 0:
            first_nonzero = exit_code
    return first_nonzero


def cmd_note(args: argparse.Namespace) -> int:
    wt = worktree_root(_target(args))
    with _report_update(wt) as (existing, git_ctx):
        state = resolve_state(wt, args.issue, existing, git_ctx)
        state["not_done"].extend(args.not_done)
        path = write_report(wt, state, git_ctx)
    print(f"worktree_report: recorded {len(args.not_done)} note(s) in {path}")
    return 0


def cmd_write(args: argparse.Namespace) -> int:
    wt = worktree_root(_target(args))
    with _report_update(wt) as (state, git_ctx):
        if state is None:
            print(
                "worktree_report: no state at "
                f"{_state_path(wt)} — run `init` first (a hand-written report is refused by `check`)"
            )
            return 2
        path = write_report(wt, state, git_ctx)
    print(f"worktree_report: re-rendered {path}")
    return 0


def _check_report(wt: Path, report: Path) -> list[str]:
    rules: list[str] = []
    if not report.exists():
        return ["report-missing"]
    text = report.read_text(encoding="utf-8", errors="replace")
    if len(text.strip()) < 80:
        return ["report-empty"]
    missing = [section for section in REQUIRED_SECTIONS if section not in text]
    if missing:
        rules.append("report-sections:" + ",".join(section.lstrip("# ").strip() for section in missing))
    return rules


def _check_digest(text: str) -> list[str]:
    """The markdown must be exactly what was rendered — a hand-edited report is refused."""
    match = DIGEST_RE.search(text)
    if not match:
        return ["report-digest-missing"]
    if match.group(1) != report_digest(text[: match.start()]):
        return ["report-digest-mismatch"]
    return []


def _suite_numbers(state: dict[str, Any]) -> list[int]:
    """Every suite number this state has ever minted, CURRENT and SUPERSEDED.

    The log filename is derived from `n` (`{n:02d}-{slug}.log`), so a number that only a
    retired row used must never be re-minted — that would overwrite the retired row's log,
    which is exactly the clobber #10474 pinned for gaps in the numbering.
    """
    numbers: list[int] = []
    for key in ("suites", "superseded_suites"):
        for suite in state.get(key) or []:
            if not isinstance(suite, dict):
                continue
            try:
                numbers.append(int(suite["n"]))
            except (KeyError, TypeError, ValueError):
                continue
    return numbers


def _supersede_prior_runs(
    state: dict[str, Any], command: str, new_n: int
) -> list[dict[str, Any]]:
    """Retire every CURRENT row that records this byte-identical command.

    ⛔ WHY THIS EXISTS (#4157, P0). The merge gate refuses a report whose evidence
    `predates` the merging commit, and its code-4 remedy is *"Re-run the suites AT THE HEAD
    ON THE BRANCH through the tool … `run --cmd <the exact command>` for each suite"*. `run`
    only ever APPENDED, so following that remedy exactly could never converge: the pre-head
    row stayed in `suites`, the gate's `any()` kept reading its `finished_at`, and the lane
    was refused forever — one lane consumed per pass, and `ai-review-gate` never minted, so
    the PR could not converge by any action available to it.

    THE KEY IS THE COMMAND, NOT THE LABEL, and that difference is load-bearing. A label is
    reusable over a DIFFERENT command (`--name smoke --cmd 'true'`), so a label-keyed
    supersede would let a lane retire a real pre-head suite by re-running a trivial one —
    the laundering hole, reopened by the fix. The byte-identical command string is the
    action's identity (the same key `_superseded_by_later_run` uses, and the same one a
    build cache keys on): re-running the identical action supersedes the record it replaces,
    because the newer run is the current statement of that evidence.

    ⛔ WHAT THIS DOES NOT DO: it does not decide that a report is green. A DIFFERENT command
    supersedes nothing, so a lane that re-runs only one of three suites still holds the other
    two pre-head rows and is still refused — the gate's per-suite semantic is preserved
    (`any()`, not newest-only), and its own remedy says to re-run each one.
    """
    key = command.strip()
    if not key:
        return []
    keep: list[dict[str, Any]] = []
    retired: list[dict[str, Any]] = []
    for suite in state["suites"]:
        if str(suite.get("command") or "").strip() == key:
            suite["superseded_by"] = new_n
            suite["superseded_at"] = _now()
            retired.append(suite)
        else:
            keep.append(suite)
    if retired:
        state["suites"] = keep
        state.setdefault("superseded_suites", []).extend(retired)
    return retired


def _superseded_by_later_run(suites: list[dict[str, Any]], idx: int) -> bool:
    """A killed record (`exit: None`) is superseded when the SAME command was
    re-run to completion LATER in this report.

    This is the resumed-lane case the artifact exists FOR. A lane killed at its
    cap leaves `exit: None` records; the lane that picks the worktree up
    re-runs those exact commands (the ON RESUME discipline), and without this
    rule the stale killed record alone holds `check` at exit 1 however green
    every re-run is, so the merge path (`agent-infra#2977`) refuses a report
    whose every command has real captured evidence. Measured on tortoise#10452:
    three killed records from a predecessor lane, five completed re-runs,
    verdict still INVALID.

    ⚠️ `init --force` was the strict-rule escape hatch that existed, so the
    resumed lane was never literally stuck (an earlier draft of this docstring
    said "can NEVER produce a valid report"; that was overstated). It discards
    the recorded suites and starts over — which throws away `base_sha`, the
    files-changed snapshot and the predecessor's own suite evidence. This rule
    keeps all of it and adds only the re-run, so it is the better shape, not
    the only one. `--force` itself has no test; treat it as untested.

    Only a LATER completed record of the byte-identical command counts — a
    different command supersedes nothing, and neither does an earlier run (the
    killed one is the newer statement of that command). The superseding record
    still passes every other rule on its own iteration, so a fabricated or
    unhashable one is refused there.

    ⚠️ THE KEY IS NARROWER THAN THE ANALOGY. This is the identity-of-the-action
    principle a build cache uses (Bazel's action cache keys a result on the
    action — the command line AND its inputs), and the direction is the same:
    a re-run of the identical action supersedes, a different one does not. But
    this tool records NO inputs, so the key here is the command STRING alone: a
    later run of the same command at a different head supersedes a killed
    record captured from an earlier tree. That is accepted rather than fixed
    (`head_at_write` is a warning, not part of the key) because the artifact's
    contract is the operator's own verbatim command, and a lane that re-runs a
    command is answering for the tree it is sitting in.
    """
    cmd = str(suites[idx].get("command") or "").strip()
    if not cmd:
        return False
    return any(
        str(later.get("command") or "").strip() == cmd
        and later.get("exit") is not None
        and later.get("log")
        for later in suites[idx + 1:])


def _check_suites(wt: Path, state: dict[str, Any]) -> tuple[list[str], int]:
    rules: list[str] = []
    red = 0
    if not state["suites"]:
        rules.append("no-suites")
    for idx, suite in enumerate(state["suites"]):
        tag = f"suite-{suite.get('n', '?')}"
        if not str(suite.get("command") or "").strip():
            rules.append(f"suite-command-missing:{tag}")
        if suite.get("exit") is None:
            if _superseded_by_later_run(state["suites"], idx):
                continue
            rules.append(f"suite-incomplete:{tag}")
            continue
        if suite["exit"] != 0:
            red += 1
        counts = suite.get("counts")
        if suite["exit"] == 0 and counts and (counts.get("failed") or counts.get("errors")):
            # A summary that reports failures on a zero exit is contradictory evidence,
            # and the safe reading of a contradiction is never "green".
            rules.append(f"suite-exit-contradicts-counts:{tag}")
        log_rel = suite.get("log") or ""
        if not log_rel:
            rules.append(f"suite-log-missing:{tag}")
            continue
        log_path = wt / log_rel
        if not log_path.exists():
            rules.append(f"suite-log-missing:{tag}")
            continue
        recorded = suite.get("log_sha256") or ""
        if not recorded:
            rules.append(f"suite-log-hash-missing:{tag}")
            continue
        if _sha256(log_path) != recorded:
            # ⛔ A SUPERSEDED ROW'S LOG IS NOT THE EVIDENCE (#10220/#2977). When a later
            # `run` of the SAME command COMPLETED, that later row is what grades this
            # suite — and the earlier row's log can legitimately have kept growing,
            # because a timeout used to kill only the shell and leave the tree writing
            # (fixed in `_kill_process_group`, but a state file written BEFORE that fix
            # still carries the stale hash). Grading the dead row made the refusal
            # PERMANENT: re-running the command could not repair the report, which is
            # the one thing an honest lane can do. `suite-incomplete` above already
            # uses exactly this predicate; a hash mismatch is the same situation.
            if _superseded_by_later_run(state["suites"], idx):
                continue
            rules.append(f"suite-log-hash-mismatch:{tag}")
            continue
        derived = parse_counts(log_path.read_text(encoding="utf-8", errors="replace"))
        if derived != counts:
            rules.append(f"suite-counts-differ:{tag}")
    return rules, red


def cmd_check(args: argparse.Namespace) -> int:
    wt = worktree_root(_target(args))
    report = Path(args.report).expanduser().resolve() if args.report else wt / REPORT_NAME
    rules = _check_report(wt, report)
    state = load_state(wt)
    if state is None:
        rules.append("state-missing" if not _state_path(wt).exists() else "state-malformed")
        red = 0
    else:
        suite_rules, red = _check_suites(wt, state)
        rules.extend(suite_rules)
        if report.exists():
            rules.extend(_check_digest(report.read_text(encoding="utf-8", errors="replace")))
    stale = False
    if state is not None:
        current = _head(wt)
        recorded = state.get("head_at_write") or ""
        stale = bool(current and recorded and current != recorded)
        if not state.get("branch"):
            rules.append("report-branch-missing")
    code = 1 if rules else (3 if red else 0)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": code == 0,
                    "report": str(report),
                    "rules": rules,
                    "suites": len(state["suites"]) if state else 0,
                    "failing_suites": red,
                    "head": _head(wt),
                    "head_moved_since_write": stale,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return code
    print(f"worktree_report: {report}")
    if rules:
        print(f"VERDICT: INVALID ({len(rules)} rule(s) failed)")
        for rule in rules:
            print(f"  - {rule}")
    elif red:
        print(f"VERDICT: VALID EVIDENCE, {red} FAILING SUITE(S) RECORDED (exit 3 — not a pass)")
    else:
        print(f"VERDICT: VALID ({len(state['suites']) if state else 0} suite(s), all exit 0)")
    if stale:
        print(
            "  ⚠ head moved since the report was written — re-run the affected suites "
            "so the report describes the tree you are actually shipping"
        )
    return code


# ── cli ──────────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--worktree",
        default=None,
        help="worktree to report on (default: the current directory's git worktree)",
    )
    common.add_argument("--issue", default=None, help="issue number this lane addresses")
    parser = argparse.ArgumentParser(
        prog="worktree_report.py",
        description="Write/verify the durable lane report #10220 mandates (WORKTREE-REPORT.md).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", parents=[common], help="write the skeleton report")
    init.add_argument("--force", action="store_true", help="discard recorded suites and start over")
    init.set_defaults(func=cmd_init)

    run = sub.add_parser(
        "run",
        parents=[common],
        help="execute a suite, capture its verbatim output, parse its counts, record it",
    )
    # ⛔ There is deliberately NO `--passed` / `--failed` / `--counts` option: the
    # numbers are parsed from the log this command produces (see module docstring).
    run.add_argument("--cmd", action="append", required=True, help="the exact command (repeatable)")
    run.add_argument("--name", default=None, help="label for this suite (default: a slug of --cmd)")
    run.add_argument("--timeout", type=int, default=None, help="kill the command after N seconds")
    run.set_defaults(func=cmd_run)

    note = sub.add_parser("note", parents=[common], help="record something the lane could not do")
    note.add_argument("--not-done", action="append", required=True, help="repeatable")
    note.set_defaults(func=cmd_note)

    write = sub.add_parser("write", parents=[common], help="re-render the report from state")
    write.set_defaults(func=cmd_write)

    check = sub.add_parser(
        "check",
        parents=[common],
        help="verify a report is un-fabricated evidence (exit 0 green, 3 red, 1 invalid)",
    )
    check.add_argument(
        "--report",
        default=None,
        help=f"path to the report (default: <worktree>/{REPORT_NAME})",
    )
    check.add_argument("--json", action="store_true", help="machine-readable verdict")
    check.set_defaults(func=cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
