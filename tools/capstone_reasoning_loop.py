#!/usr/bin/env python3
"""The reasoning-loop capstone (#11935 / epic #11934) — L1–L7, pre-registered.

WHAT THIS IS
------------
One self-contained instrument with two halves, split on purpose:

* the **contract half** — ``REQUIRED_CRITERIA``, the frozen pre-registration
  bundle's validator, the squash-invariant git ORDERING gate, and the verdict
  block renderer/parser/checker. Pure, stdlib-only, and cheap, so CI can run it
  on every PR without a graph;
* the **scored half** — ``run_capstone`` executes L1–L7 end to end against a
  fresh disposable graph with a JSONL journal and emits the verdict block.

The split is the point: the run is expensive, the check is pure. A hand-edited
verdict table cannot pass ``check --require-green`` without a log whose rows
carry measurements, and a log cannot claim it was pre-registered unless the
pre-registration commit is a STRICT git ancestor of the log's add-commit.

WHY THE ORDERING GATE EXISTS (#7949's lesson, kept without its line pins)
------------------------------------------------------------------------
The capstone's whole value is that the bar was fixed BEFORE the numbers were
known. In a squash-merged repo that is exactly the property a reviewer cannot
see by eye: pre-registration and its scored log arrive on ``main`` as two
commits, and a branch that wrote the log first and the bar afterwards looks
identical in the final tree. So the gate resolves each file's ADD commit on
the base ref and requires ``prereg_add`` to be a strict ancestor of
``log_add``. A same-commit pair (a squash collapse, or one commit that wrote
both) and a predating log are both ``UNPREREGISTERED`` (exit 3). A shallow
clone cannot answer the question at all: it reports ``UNPROVABLE`` (exit 0
without ``--require-green``) rather than fabricating a PASS or falsely reding
every CI job that checks out with ``--depth=1``.

⛔ WHAT IS DELIBERATELY NOT HERE. ``tools/capstone_preregistration_check.py``
held #7949's version of this idea and pinned benchmark-document LINE NUMBERS;
it was retired in #15731 under #14948 ("measuring the artifact is not measuring
the product"), because every inserted line reddened it and its only repair was
re-pointing integers. This module pins the ARTIFACTS the run depends on (the
pre-registration's hash, the commit ancestry of the scored log, and each scored
row's ``denominator``/``comparator``/``threshold`` against the bar the FROZEN
bundle declares) and never a line number in prose.

USAGE
-----
    # validate the frozen pre-registration bundle (hash + required rows)
    uv run python tools/capstone_reasoning_loop.py check-prereg

    # check a scored log: every required row GREEN, and ordering provable
    uv run python tools/capstone_reasoning_loop.py check \\
        docs/evidence/11935-capstone/capstone-<sha>.log \\
        --require-green --check-ordering

    # run the scored capstone (a fresh disposable graph + JSONL journal)
    TORTOISE_TEST_CARVE_OUT=1 uv run python tools/capstone_reasoning_loop.py run \\
        --prereg "$(git log --diff-filter=A --format=%H -- \\
            docs/evidence/11935-capstone/PRE-REGISTRATION.md | tail -n 1)" \\
        --out docs/evidence/11935-capstone/capstone-<sha>.log

EXIT CODES
----------
0  clean — the bundle validates / the log carries every required row GREEN /
   the ordering is ORDERED (or UNPROVABLE, without ``--require-green``)
1  findings — a malformed or non-green verdict table, an invalid bundle
2  usage — an unreadable pre-registration or a log with no usable verdict block
3  ``UNPREREGISTERED`` — the scored log does not post-date the pre-registration
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below — a module-level
# 3.11+-only import would fail first with an unattributed error. Nothing may
# precede this guard except the docstring and the ``__future__`` import.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/capstone_reasoning_loop.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it with "
        "`uv run python tools/capstone_reasoning_loop.py`"
    )

import argparse
import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SCHEMA = "capstone-reasoning-loop-v1"
PREREG_SCHEMA = "capstone-preregistration-v1"

#: The closing set. An epic closes 7/7 or it does not close — a row is never
#: dropped because it is hard to measure.
REQUIRED_CRITERIA = ("L1", "L2", "L3", "L4", "L5", "L6", "L7")

VERDICTS = ("GREEN", "RED", "BLOCKED", "UNPREREGISTERED")

BEGIN = "=== CAPSTONE-VERDICT-BEGIN ==="
END = "=== CAPSTONE-VERDICT-END ==="

DEFAULT_PREREG_JSON = Path("docs/evidence/11935-capstone/preregistration.json")
PREREG_DOCUMENT = "docs/evidence/11935-capstone/PRE-REGISTRATION.md"

#: The three answers the ordering gate can give. ``UNPROVABLE`` is NOT a pass:
#: it says the question could not be asked (a shallow clone), and only
#: ``--require-green`` turns it into a refusal.
ORDERED = "ORDERED"
UNPREREGISTERED = "UNPREREGISTERED"
UNPROVABLE = "UNPROVABLE"

_GIT_TIMEOUT_S = 60.0


# ── pre-registration bundle ────────────────────────────────────────────────


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_preregistration(prereg_json: Path, *, repo_root: Path) -> list[str]:
    """Validate the frozen pre-registration bundle; return findings (empty = ok).

    What a finding means, row by row: a wrong schema, a required criterion that
    is missing or out of order, a placeholder bar, or a document whose bytes no
    longer hash to the pinned ``document_sha256``. The hash is the whole point
    of the bundle — editing the bar after the numbers are known must be
    detectable, and it is detectable only against a hash recorded in a
    DIFFERENT file that the same commit carries.
    """
    findings: list[str] = []
    prereg_json = Path(prereg_json)
    repo_root = Path(repo_root)
    if not prereg_json.is_file():
        return [f"pre-registration bundle not found: {prereg_json}"]
    try:
        doc = json.loads(prereg_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"pre-registration bundle is unreadable: {exc}"]
    if not isinstance(doc, dict):
        return ["pre-registration bundle must be a JSON object"]

    if doc.get("schema") != PREREG_SCHEMA:
        findings.append(
            f"schema must be {PREREG_SCHEMA!r}, got {doc.get('schema')!r}")

    required = doc.get("required_criteria")
    if not isinstance(required, list) or tuple(required) != REQUIRED_CRITERIA:
        findings.append(
            f"required_criteria must be exactly {list(REQUIRED_CRITERIA)!r} in "
            f"order, got {required!r}")

    criteria = doc.get("criteria")
    if not isinstance(criteria, list):
        findings.append("criteria must be a list of per-criterion objects")
        criteria = []
    seen: list[str] = []
    for row in criteria:
        if not isinstance(row, dict):
            findings.append(f"criteria row is not an object: {row!r}")
            continue
        cid = row.get("id")
        seen.append(cid)
        if cid not in REQUIRED_CRITERIA:
            findings.append(f"unknown criterion id {cid!r}")
            continue
        for key in ("metric", "denominator", "comparator", "threshold"):
            value = row.get(key)
            if value is None or value == "":
                findings.append(f"{cid} is missing {key!r}")
            elif "TBD" in str(value).upper():
                findings.append(f"{cid}.{key} still carries a placeholder")
    missing = [c for c in REQUIRED_CRITERIA if c not in seen]
    if missing:
        findings.append(f"criteria is missing required row(s): {missing}")
    duplicated = [c for c in REQUIRED_CRITERIA if seen.count(c) > 1]
    if duplicated:
        findings.append(f"criteria repeats row(s): {duplicated}")

    document = doc.get("document")
    if not isinstance(document, str) or not document:
        findings.append("document must be a repo-relative path")
    else:
        doc_path = (repo_root / document).resolve()
        if not doc_path.is_file():
            findings.append(f"document not found: {document}")
        else:
            actual = _sha256_file(doc_path)
            if doc.get("document_sha256") != actual:
                findings.append(
                    "document_sha256 mismatch — the document the bundle pins "
                    f"hashes to {actual}, bundle pins "
                    f"{doc.get('document_sha256')!r} ({document})")
    return findings


# ── the ordering gate (squash-invariant) ───────────────────────────────────


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(repo_root), text=True,
        capture_output=True, timeout=_GIT_TIMEOUT_S, check=False,
    )


def _is_shallow(repo_root: Path) -> bool:
    """True when this checkout cannot answer ancestry questions at all.

    TWO probes on purpose: ``rev-parse --is-shallow-repository`` (git >= 2.15)
    and the presence of the ``shallow`` file itself, resolved through
    ``--git-path`` so a linked worktree (whose ``.git`` is a file) is handled.
    A hook or an old git that cannot answer the first is not evidence of a
    full clone.
    """
    probe = _git(repo_root, "rev-parse", "--is-shallow-repository")
    if probe.returncode == 0 and probe.stdout.strip() == "true":
        return True
    git_path = _git(repo_root, "rev-parse", "--git-path", "shallow")
    if git_path.returncode == 0:
        shallow_file = Path(git_path.stdout.strip())
        if not shallow_file.is_absolute():
            shallow_file = repo_root / shallow_file
        if shallow_file.exists():
            return True
    return False


def _relpath(path: Path, repo_root: Path) -> str | None:
    """The repo-relative POSIX path of ``path``, or None when it is outside."""
    try:
        return Path(path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _add_commit(repo_root: Path, ref: str, relpath: str) -> str | None:
    """The commit that ADDED ``relpath`` on ``ref``'s history, or None.

    ``--diff-filter=A`` (not ``--follow``, not a content search) is what makes
    this squash-invariant: after a squash the file's only add-commit on main is
    the squash commit itself, so a log and a pre-registration written on the
    same branch both resolve to it and the gate answers ``UNPREREGISTERED``
    instead of a false PASS on branch-local history that main never received.
    """
    probe = _git(repo_root, "log", "--diff-filter=A", "--format=%H", ref,
                 "--", relpath)
    if probe.returncode != 0:
        return None
    lines = [line.strip() for line in probe.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    # `git log` is newest-first; the EARLIEST add is the last line.
    return lines[-1]


def check_preregistration_ordering(
    prereg_md: Path,
    scored_log: Path,
    *,
    repo_root: Path,
    base_ref: str = "origin/main",
) -> dict:
    """Is the scored log's add-commit a STRICT descendant of the prereg's?

    Returns a dict with ``status`` (one of ``ORDERED`` / ``UNPREREGISTERED`` /
    ``UNPROVABLE``), a human-readable ``reason``, and the resolved
    ``prereg_add`` / ``log_add`` shas when they could be resolved.

    ⛔ ``UNPREREGISTERED`` covers three distinct shapes, and they are NOT the
    same finding: the pre-registration is not committed on ``base_ref`` yet
    (the ordinary state before PR 1 merges), the log is not committed (a run
    whose artifact has not landed cannot be ordered), and a real ordering
    violation (same add-commit, or a log that predates the bar). All three
    exit 3 because the artifact cannot be claimed as pre-registered.
    """
    repo_root = Path(repo_root)
    prereg_md = Path(prereg_md)
    scored_log = Path(scored_log)
    result: dict = {
        "status": UNPROVABLE,
        "base_ref": base_ref,
        "prereg_add": None,
        "log_add": None,
        "reason": "",
    }

    inside = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        result["reason"] = f"{repo_root} is not a git working tree"
        return result
    if _is_shallow(repo_root):
        result["reason"] = (
            "shallow clone — ancestry is not available, so pre-registration "
            "ordering cannot be proven (fetch full history with `git fetch "
            "--unshallow`)")
        return result

    base_probe = _git(repo_root, "rev-parse", "--verify", "--quiet", base_ref)
    if base_probe.returncode != 0:
        result["status"] = UNPREREGISTERED
        result["reason"] = f"base ref {base_ref!r} does not resolve in this checkout"
        return result

    prereg_rel = _relpath(prereg_md, repo_root)
    log_rel = _relpath(scored_log, repo_root)
    if prereg_rel is None or log_rel is None:
        result["status"] = UNPREREGISTERED
        result["reason"] = (
            f"both artifacts must live inside {repo_root} — got "
            f"{prereg_md} and {scored_log}")
        return result

    prereg_add = _add_commit(repo_root, base_ref, prereg_rel)
    log_add = _add_commit(repo_root, base_ref, log_rel)
    result["prereg_add"] = prereg_add
    result["log_add"] = log_add

    if prereg_add is None:
        result["status"] = UNPREREGISTERED
        result["reason"] = (
            f"{prereg_rel} is not committed on {base_ref} — a scored run "
            "cannot claim a bar that has not landed first")
        return result
    if log_add is None:
        result["status"] = UNPREREGISTERED
        result["reason"] = (
            f"{log_rel} is not committed on {base_ref} — commit the scored run "
            "before asking the ordering gate about it")
        return result
    if log_add == prereg_add:
        result["status"] = UNPREREGISTERED
        result["reason"] = (
            "the pre-registration and the scored log share ONE add-commit "
            f"({prereg_add}) — a squash collapse (or one commit that wrote "
            "both) cannot show the bar preceded the numbers; land the "
            "pre-registration in its own PR first")
        return result

    ancestry = _git(repo_root, "merge-base", "--is-ancestor", prereg_add, log_add)
    if ancestry.returncode == 0:
        result["status"] = ORDERED
        result["reason"] = (
            f"pre-registration add-commit {prereg_add} is a strict ancestor of "
            f"the scored log's {log_add}")
        return result
    result["status"] = UNPREREGISTERED
    result["reason"] = (
        f"the scored log's add-commit {log_add} is NOT a descendant of the "
        f"pre-registration's {prereg_add} — the run predates (or is unrelated "
        "to) the bar it is scored against")
    return result


# ── verdict table ──────────────────────────────────────────────────────────

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DOC_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def render_verdict_log(
    *,
    rows: list[dict],
    prereg_sha: str,
    run_sha: str,
    prereg_doc_sha: str,
    header: dict | None = None,
) -> str:
    """Render the human log with ONE machine-readable verdict block embedded.

    The operator and the gate read the same artifact (one file, not two that can
    disagree). The block is JSON between two marker lines and carries exactly
    the rows the gate checks — nothing is recomputed from prose.
    """
    payload = {
        "schema": SCHEMA,
        "prereg": {"sha": prereg_sha, "document_sha256": prereg_doc_sha},
        "run": {"sha": run_sha, "status": "COMPLETED"},
        "header": header or {},
        "verdicts": rows,
    }
    counts: dict[str, int] = {}
    for row in rows:
        verdict = str(row.get("verdict") or "UNKNOWN")
        counts[verdict] = counts.get(verdict, 0) + 1
    lines = [
        "# Capstone #11935 — reasoning loop L1–L7",
        f"# run sha: {run_sha}",
        f"# pre-registration sha: {prereg_sha}",
        f"# pre-registration document sha256: {prereg_doc_sha}",
        "# verdicts: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
        "",
        BEGIN,
        json.dumps(payload, indent=2, sort_keys=True),
        END,
        "",
    ]
    return "\n".join(lines)


def parse_verdict_log(log_path: Path) -> dict:
    """Extract the ONE verdict block from a capstone log.

    A missing or malformed block is a usage error (exit 2), not a finding: a
    log with no table is not a red row, it is not a table. ``ValueError`` is
    raised for both shapes so the CLI has one arm to convert.

    ⛔ EXACTLY ONE block, because the gate reads one RUN. An appended re-run
    (``… | tee -a log``) would otherwise leave the newer table unread while the
    stale one decided the epic.
    """
    log_path = Path(log_path)
    text = log_path.read_text(encoding="utf-8")
    if BEGIN not in text or END not in text:
        raise ValueError(
            f"no verdict block in {log_path}: expected the markers "
            f"{BEGIN!r} / {END!r}")
    begins, ends = text.count(BEGIN), text.count(END)
    if begins != 1 or ends != 1:
        raise ValueError(
            f"expected exactly one verdict block in {log_path}, found "
            f"{begins} {BEGIN!r} and {ends} {END!r} marker(s) — write each run "
            "to its own file")
    start = text.index(BEGIN) + len(BEGIN)
    end = text.index(END)
    if end < start:
        raise ValueError(f"verdict block markers are out of order in {log_path}")
    try:
        payload = json.loads(text[start:end].strip())
    except RecursionError as exc:
        raise ValueError(
            f"the verdict block in {log_path} nests too deeply to parse"
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(f"the verdict block in {log_path} is not a JSON object")
    return payload


def _frozen_bars(prereg_json: Path | None = None,
                 repo_root: Path | None = None) -> dict[str, dict] | None:
    """The pre-registration's frozen per-criterion bars, keyed by criterion.

    ``None`` when the bundle cannot be read — a caller that is a GATE must then
    fail closed (a scored row may not be graded against a bar nobody declared).

    ⛔ WHY THE BARS TRAVEL WITH THE CHECK (review finding 2). Every rule inside
    ``check_verdict_log`` used to be internal to the ROW: numeric, positive, and
    ``numerator <= denominator``. A log could therefore claim ``7/7`` on
    denominators the pre-registration never declared — the checker never opened
    ``preregistration.json``. The convergent registered-report practice is the
    other half: freeze the plan under a content hash *and* compare the executed
    analysis against the declared bar (RegCheck, arXiv:2601.13330; the Friedman
    2026 registered-report template's SHA-256 freeze + deviation ledger).
    """
    path = Path(prereg_json) if prereg_json is not None else DEFAULT_PREREG_JSON
    if not path.is_absolute():
        path = Path(repo_root or ROOT) / path
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    criteria = doc.get("criteria") if isinstance(doc, dict) else None
    if not isinstance(criteria, list):
        return None
    bars: dict[str, dict] = {}
    for entry in criteria:
        if isinstance(entry, dict) and entry.get("id") in REQUIRED_CRITERIA:
            bars[str(entry["id"])] = entry
    return bars


def check_verdict_log(log_path: Path, *, require_green: bool = False,
                      prereg_json: Path | None = None,
                      repo_root: Path | None = None) -> list[str]:
    """Check a scored log's verdict table; return findings (empty = ok).

    Every rule here is a way a table could CLAIM a closing without the
    measurement behind it:

    * the root schema (so a different tool's block is not read as this one);
    * every required row present exactly once, and no unknown row;
    * ``GREEN`` requires ``evidence_kind='measurement'`` and a positive
      denominator, and forbids a blocker;
    * every non-``GREEN`` row must NAME its blocker — a red row with no cause
      cannot be picked up by the next lane;
    * every row must score against the bar the FROZEN bundle declares — the same
      ``denominator``/``metric``, and (on a measured row) the same
      ``comparator``/``threshold``. A row may not re-baseline the bar it is
      scored against; an edited bar therefore reds instead of closing;
    * ``--require-green`` then requires 7/7 ``GREEN``: the closing rule.
    """
    findings: list[str] = []
    try:
        payload = parse_verdict_log(log_path)
    except (OSError, ValueError) as exc:
        return [str(exc)]

    if payload.get("schema") != SCHEMA:
        findings.append(
            f"schema must be {SCHEMA!r}, got {payload.get('schema')!r}")

    prereg = payload.get("prereg") if isinstance(payload.get("prereg"), dict) else {}
    if not _GIT_SHA_RE.match(str(prereg.get("sha") or "")):
        findings.append(
            f"prereg.sha must be a 40-character commit sha, got "
            f"{prereg.get('sha')!r}")
    if not _DOC_SHA_RE.match(str(prereg.get("document_sha256") or "")):
        findings.append(
            "prereg.document_sha256 must be a 64-character sha256, got "
            f"{prereg.get('document_sha256')!r}")

    run = payload.get("run") if isinstance(payload.get("run"), dict) else {}
    if run.get("status") != "COMPLETED":
        findings.append(
            f"run.status must be 'COMPLETED', got {run.get('status')!r}")

    # The FROZEN bar, not the row's own claim about itself. An unreadable bundle
    # is a finding rather than a skip: this function is the closing gate, and a
    # gate that cannot read the bar must not return an empty finding list.
    bars = _frozen_bars(prereg_json, repo_root)
    if bars is None:
        findings.append(
            "the frozen pre-registration bundle is unreadable — no scored row "
            "can be checked against a bar nothing declares")
        bars = {}

    rows = payload.get("verdicts")
    if not isinstance(rows, list):
        findings.append("verdicts must be a list of per-criterion rows")
        rows = []
    seen: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            findings.append(f"verdict row is not an object: {row!r}")
            continue
        cid = row.get("criterion")
        seen.append(cid)
        if cid not in REQUIRED_CRITERIA:
            findings.append(f"unknown criterion row {cid!r}")
            continue
        verdict = row.get("verdict")
        if verdict not in VERDICTS:
            findings.append(f"{cid}: verdict {verdict!r} is not one of {VERDICTS}")
            continue
        if not row.get("details"):
            findings.append(f"{cid}: details must carry the measurement's evidence")
        numerator = row.get("numerator")
        denominator = row.get("denominator")
        if not isinstance(numerator, (int, float)) or isinstance(numerator, bool):
            findings.append(f"{cid}: numerator must be a number")
        denominator_known = (
            isinstance(denominator, (int, float))
            and not isinstance(denominator, bool))
        if not denominator_known:
            findings.append(f"{cid}: denominator must be a number")
        elif denominator <= 0:
            findings.append(f"{cid}: denominator must be positive")
        elif isinstance(numerator, (int, float)) and numerator > denominator:
            findings.append(
                f"{cid}: numerator {numerator} exceeds denominator {denominator}")

        bar = bars.get(cid) if isinstance(cid, str) else None
        if bar is None:
            if bars:
                findings.append(
                    f"{cid}: the frozen bundle declares no bar for this "
                    "criterion — a row cannot be scored against nothing")
        else:
            frozen_denominator = bar.get("denominator")
            if denominator_known and denominator != frozen_denominator:
                findings.append(
                    f"{cid}: denominator {denominator} is not the frozen bar's "
                    f"{frozen_denominator} — a scored row may not re-baseline the "
                    "bar the pre-registration declared")
            if row.get("metric") != bar.get("metric"):
                findings.append(
                    f"{cid}: metric {row.get('metric')!r} is not the frozen "
                    f"bar's {bar.get('metric')!r}")
            # A BLOCKED row is by definition UNMEASURED: it carries no comparator
            # or threshold (`_blocked_row`), so only a row that measured
            # something can be asked for the frozen pair.
            if verdict in ("GREEN", "RED"):
                if row.get("comparator") != bar.get("comparator"):
                    findings.append(
                        f"{cid}: comparator {row.get('comparator')!r} is not the "
                        f"frozen bar's {bar.get('comparator')!r}")
                if row.get("threshold") != bar.get("threshold"):
                    findings.append(
                        f"{cid}: threshold {row.get('threshold')!r} is not the "
                        f"frozen bar's {bar.get('threshold')!r}")

        if verdict == "GREEN":
            if row.get("evidence_kind") != "measurement":
                findings.append(
                    f"{cid}: GREEN requires evidence_kind='measurement', got "
                    f"{row.get('evidence_kind')!r}")
            if row.get("blocked_by"):
                findings.append(
                    f"{cid}: GREEN must not name a blocker, got "
                    f"{row.get('blocked_by')!r}")
        elif not row.get("blocked_by"):
            findings.append(
                f"{cid}: {verdict} must name `blocked_by` — an unexplained "
                "non-green row cannot be picked up by the next lane")
    missing = [c for c in REQUIRED_CRITERIA if c not in seen]
    if missing:
        findings.append(f"verdicts is missing required row(s): {missing}")
    duplicated = [c for c in REQUIRED_CRITERIA if seen.count(c) > 1]
    if duplicated:
        findings.append(f"verdicts repeats row(s): {duplicated}")

    if require_green:
        green = [
            row.get("criterion") for row in rows
            if isinstance(row, dict) and row.get("verdict") == "GREEN"
        ]
        if len(green) != len(REQUIRED_CRITERIA):
            blocked = [
                f"{row.get('criterion')}={row.get('verdict')}"
                for row in rows
                if isinstance(row, dict) and row.get("verdict") != "GREEN"
            ]
            findings.append(
                f"--require-green: {len(green)}/{len(REQUIRED_CRITERIA)} GREEN — "
                f"not closeable; non-green rows: {', '.join(blocked) or 'none'}")
    return findings



# ── the live probes (L1–L7) ────────────────────────────────────────────────
#
# Everything below imports `tortoise.*` LAZILY, inside the probe that needs it.
# The contract half above is imported by a DB-free tier-1 test, so a module-level
# graph import here would drag the whole engine into that job.

#: The derived properties a rebuilt `:Point` must reproduce byte for byte
#: (`ep_alpha`/`ep_beta`/`baseline_set`/`baseline_source` are the #11935 L6
#: hydration's whole subject).
_POINT_PARITY_PROPS = (
    "judgementState", "judgementReason", "judgementStrength",
    "comparator", "threshold", "dwell", "goalId", "indicatorId", "targetId",
    "readingId", "readingValue", "readingAsOf", "claimClass", "status",
    "validTo", "confidence", "posterior_alpha", "posterior_beta",
    "ep_alpha", "ep_beta", "baseline_set", "baseline_source",
)
_GOAL_PARITY_PROPS = ("goalState", "confidence", "posterior_alpha",
                      "posterior_beta")

_READING_AT_1 = "2026-11-11T10:00:00Z"
_READING_AT_2 = "2026-11-11T11:00:00Z"


def _new_sdk(work_dir: Path, name: str, db_uri: str | None = None):
    """A fresh throwaway graph + its own JSONL journal. Zero network keys."""
    from tortoise.sdk import TortoiseSDK

    d = Path(work_dir) / name
    d.mkdir(parents=True, exist_ok=True)
    target = db_uri or str(d / "graph.db")
    return TortoiseSDK(target, event_log_path=str(d / "events.jsonl")), d


def _world(sdk, *, tag: str, comparator: str = "<=", threshold: float = 10.0,
           dwell: int = 1, goal_text: str = "CI is fast"):
    """A measured thing, a target and a goal — the core kinds that exist today."""
    suffix = f" [{tag}]" if tag else ""
    indicator = sdk._create_object(f"CI pipeline duration{suffix}",
                                  objectKind="workflow")
    target_node = sdk._create_object(
        f"CI {comparator} {threshold:g}m{suffix}", objectKind="target",
        comparator=comparator, threshold=threshold, dwell=dwell,
    )
    goal = sdk._create_object(f"{goal_text}{suffix}", objectKind="goal",
                             goalState="active")
    return indicator, target_node, goal


def _reading(sdk, indicator, value, *, at: str, unit: str = "minutes"):
    return sdk._create_event(
        f"CI run at {at}", "measurement", value=value, unit=unit,
        startedAt=at, aboutObject=indicator["id"],
    )


def _mean(confidence: dict, node_id: str) -> float:
    """A node's posterior mean, or the graph's neutral 0.5 when absent.

    An unwired node (a goal no judgement reaches yet) is not IN the EP result at
    all — it has no factor to compute — and 0.5 is exactly what every read
    surface reports for it. Reading it as a KeyError instead would turn "not
    computed" into "the measurement failed".
    """
    row = (confidence.get("confidences") or {}).get(node_id) or {}
    value = row.get("mean")
    return 0.5 if value is None else float(value)


def _result_rows(payload) -> list[dict]:
    """The rows out of a read door's reply, whichever container it used.

    `search_knowledge`/`list_knowledge` answer `{results, total, hasMore}` on
    their paged arms and a bare list on others, and a leg that assumed one shape
    would crash on the other — a BLOCKED row where the read actually worked.
    """
    if isinstance(payload, dict):
        payload = payload.get("results") or []
    if not isinstance(payload, (list, tuple)):
        return []
    return [row for row in payload if isinstance(row, dict)]


def _row(criterion: str, *, passed: int, total: int, metric: str,
         threshold: object, comparator: str, details: dict,
         failures: list[str]) -> dict:
    """One verdict row. A failure list is a RED row that NAMES its cause."""
    return {
        "criterion": criterion,
        "verdict": "GREEN" if not failures else "RED",
        "evidence_kind": "measurement",
        "numerator": int(passed),
        "denominator": int(total),
        "metric": metric,
        "threshold": threshold,
        "comparator": comparator,
        "blocked_by": "; ".join(failures) if failures else None,
        "details": details,
    }


def _blocked_row(criterion: str, total: int, metric: str, error: Exception) -> dict:
    return {
        "criterion": criterion,
        "verdict": "BLOCKED",
        "evidence_kind": "measurement",
        "numerator": 0,
        "denominator": int(total),
        "metric": metric,
        "threshold": None,
        "comparator": None,
        "blocked_by": f"{type(error).__name__}: {error}",
        "details": {"error": f"{type(error).__name__}: {error}"},
    }


def _declared_total(criterion: str, fallback: int) -> int:
    """A BLOCKED row's denominator: the FROZEN bar, never a runner-table literal.

    The one path where the reader has nothing else to go on — the run raised — so
    publishing a denominator the pre-registration never declared is the worst
    time to invent a number (review finding 4: L3's blocked row published ``0/6``
    for a criterion the bundle freezes at 5). ``fallback`` is used only when the
    bundle itself cannot be read, where the row is already ``BLOCKED`` and the
    checker reports the unreadable bar separately.
    """
    bars = _frozen_bars() or {}
    declared = (bars.get(criterion) or {}).get("denominator")
    return int(declared) if declared is not None else int(fallback)


# ── L1: a reading moves the goal posterior, in BOTH directions ─────────────


def run_l1(work_dir: Path, db_uri: str | None = None) -> dict:
    """`IMPL` raises the goal by >= 0.10; `NAND` lowers a competing goal by >= 0.10.

    Both legs are measured on a FRESH graph, so neither can borrow the other's
    belief. The judgement's prior is the support it lends (`prior_for`), not a
    symmetric credence — the trap #11822 measured, where a symmetric prior moved
    the goal by exactly 0.0.
    """
    from tortoise.goal_judgement import Target, judge_and_record

    failures: list[str] = []
    details: dict = {}
    passed = 0

    sdk, _ = _new_sdk(work_dir, "l1-impl", db_uri)
    try:
        indicator, target_node, goal = _world(sdk, tag="l1-impl")
        _reading(sdk, indicator, 9.0, at=_READING_AT_1)
        judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                         target=Target.from_node(target_node))
        post = _mean(sdk._compute_confidence(), goal["id"])
        impl_delta = post - 0.5
        details["impl"] = {"pre": 0.5, "post": round(post, 6),
                           "delta": round(impl_delta, 6)}
        if impl_delta >= 0.10:
            passed += 1
        else:
            failures.append(
                f"IMPL moved the goal {post:.4f} (delta {impl_delta:+.4f}, "
                "needs >= +0.10)")
    finally:
        sdk.close()

    sdk, _ = _new_sdk(work_dir, "l1-nand", db_uri)
    try:
        # ⛔ The blocker target must be `>= 90`, so a 95 % reading makes the
        # blocker's judgement `met` (belief 0.9). A `<=` target here would make
        # it `unmet` (belief 0.1), and a NAND from a disbelieved source barely
        # moves its target — measured 0.500→0.4495, which is the sign trap this
        # leg exists to catch, not a passing measurement.
        blocker_ind, blocker_target, blocker_goal = _world(
            sdk, tag="l1-nand-blocker", comparator=">=", threshold=90.0,
            goal_text="On-call is quiet")
        _world(sdk, tag="l1-nand-subject")
        # The goal the NAND lands ON: a separate goal, so the drop is its own.
        nand_goal = sdk._create_object("Deploys are safe [l1-nand]",
                                       objectKind="goal", goalState="active")
        pre = _mean(sdk._compute_confidence(), nand_goal["id"])
        _reading(sdk, blocker_ind, 95.0, at=_READING_AT_1, unit="percent")
        made = judge_and_record(
            sdk, goal_id=blocker_goal["id"], indicator_id=blocker_ind["id"],
            target=Target.from_node(blocker_target))
        sdk._create_operator("NAND", made["point_id"], [nand_goal["id"]],
                             direction="->")
        post = _mean(sdk._compute_confidence(), nand_goal["id"])
        nand_drop = pre - post
        details["nand"] = {"pre": round(pre, 6), "post": round(post, 6),
                           "drop": round(nand_drop, 6)}
        if nand_drop >= 0.10:
            passed += 1
        else:
            failures.append(
                f"NAND moved the contradicted goal {post:.4f} (drop "
                f"{nand_drop:.4f}, needs >= 0.10)")
    finally:
        sdk.close()

    return _row("L1", passed=passed, total=2, metric="impl_up_and_nand_down_delta",
                threshold=0.10, comparator=">=", details=details,
                failures=failures)


# ── L2: the decision table is TOTAL over its input space ───────────────────


#: The reading-vs-threshold relations, including the malformed values `_num` must
#: normalise to `unknown` rather than crash on (a boolean is a number in Python,
#: which is exactly the trap the guard exists for).
_L2_RELATIONS = (
    ("below", 9.0),
    ("equal", 10.0),
    ("above", 11.0),
    ("none", None),
    ("nan", float("nan")),
    ("pos-inf", float("inf")),
    ("bool-true", True),
    ("bool-false", False),
    ("not-a-number", "n/a"),
)


def run_l2() -> dict:
    """576/576 cells answered by exactly ONE `DECISION_TABLE` row.

    Each LIVE cell drives the production `compare()` — the same function the
    graph read calls — and a cell where the table is not total raises there
    (`AssertionError`), so a gap cannot pass silently. The 36 abstract cells walk
    the `_Inputs` product directly and assert exactly one row applies with a
    valid state, which is the table's own completeness property independent of
    how a reading reaches it.
    """
    from tortoise.goal_judgement import (
        COMPARATORS,
        DECISION_TABLE,
        JUDGEMENT_STATES,
        Reading,
        Target,
        _Inputs,
        compare,
    )

    failures: list[str] = []
    details: dict = {"live_cells": 0, "abstract_cells": 0, "unhandled": 0,
                     "ambiguous": 0}
    passed = 0

    for spelling in COMPARATORS:
        for relation, value in _L2_RELATIONS:
            for previous in JUDGEMENT_STATES:
                for dwell in (1, 2):
                    readings = (
                        []
                        if relation == "none"
                        else [Reading(value=value, raw_value=value,
                                      reading_id=f"r-{relation}-{dwell}",
                                      started_at=_READING_AT_1)
                              for _ in range(dwell)]
                    )
                    target = Target(comparator=spelling, threshold=10.0,
                                    dwell=dwell, target_id="t-l2")
                    details["live_cells"] += 1
                    try:
                        judgement = compare(readings, target,
                                            previous_state=previous)
                    except AssertionError as exc:  # table not total
                        details["unhandled"] += 1
                        failures.append(
                            f"{spelling}/{relation}/{previous}/dwell={dwell}: "
                            f"{exc}")
                        continue
                    except Exception as exc:
                        details["unhandled"] += 1
                        failures.append(
                            f"{spelling}/{relation}/{previous}/dwell={dwell}: "
                            f"{type(exc).__name__}: {exc}")
                        continue
                    if judgement.state not in JUDGEMENT_STATES:
                        failures.append(
                            f"{spelling}/{relation}/{previous}: state "
                            f"{judgement.state!r} is not a judgement state")
                        continue
                    if not isinstance(judgement.flipped, bool):
                        failures.append(
                            f"{spelling}/{relation}/{previous}: flipped is not a "
                            f"bool ({judgement.flipped!r})")
                        continue
                    passed += 1

    for comparable in (True, False):
        for candidate in (None, "met", "unmet"):
            for previous in JUDGEMENT_STATES:
                for dwell_satisfied in (True, False):
                    inputs = _Inputs(comparable=comparable, candidate=candidate,
                                     previous=previous,
                                     dwell_satisfied=dwell_satisfied)
                    details["abstract_cells"] += 1
                    matches = [row for row in DECISION_TABLE if row.applies(inputs)]
                    if len(matches) != 1:
                        details["ambiguous"] += 1
                        failures.append(
                            f"_Inputs{inputs!r}: {len(matches)} rows matched "
                            "(expected exactly 1)")
                        continue
                    state, flipped = matches[0].outcome(inputs)
                    if state not in JUDGEMENT_STATES or not isinstance(flipped, bool):
                        failures.append(
                            f"_Inputs{inputs!r}: outcome ({state!r}, {flipped!r}) "
                            "is not a (state, bool) pair")
                        continue
                    passed += 1

    total = len(COMPARATORS) * len(_L2_RELATIONS) * len(JUDGEMENT_STATES) * 2
    total += 2 * 3 * len(JUDGEMENT_STATES) * 2
    # ⛔ THE BAR DOES NOT MOVE WITH THE CODE (review finding 2). `COMPARATORS` is a
    # mutable product mapping, so adding one spelling grows `total` and used to
    # make the row GREEN at the NEW count while `PRE-REGISTRATION.md` and the
    # frozen bundle still published 576 — an edited bar with nothing red. The row
    # is scored against the FROZEN denominator, so a growth REDS and forces a
    # re-cut of the bundle (a deliberate, visible act) instead of silently
    # re-baselining the bar after the numbers were known.
    frozen = _frozen_bars()
    frozen_total = (frozen or {}).get("L2", {}).get("denominator")
    if frozen_total is None:
        failures.append(
            "the frozen pre-registration bundle declares no L2 denominator — "
            f"the {total} cells measured here cannot be scored against a bar")
    elif total != frozen_total:
        failures.append(
            f"the decision table now spans {total} cells, but the "
            f"pre-registration froze {frozen_total} — re-cut the frozen bundle "
            "(PRE-REGISTRATION.md + preregistration.json) before scoring; a bar "
            "may not move after the numbers are known")
    return _row("L2", passed=passed, total=total,
                metric="decision_table_total_cells", threshold=total,
                comparator="==", details=details, failures=failures)


# ── L3: a flip retires the previous state, and EVERY read leg excludes it ──


def run_l3(work_dir: Path, db_uri: str | None = None) -> dict:
    """Five read legs, one retired judgement, zero sightings.

    The retired claim keeps its text, so a leg that forgot the status filter
    would still match it — and the ranking leg additionally proves the scenario
    arm refuses to price an ended claim rather than inventing a number for it.
    """
    from tortoise.goal_judgement import (
        Target,
        judge_and_record,
        latest_judgement,
        live_judgements,
    )

    failures: list[str] = []
    details: dict = {}
    passed = 0

    sdk, _ = _new_sdk(work_dir, "l3", db_uri)
    try:
        indicator, target_node, goal = _world(sdk, tag="l3")
        _reading(sdk, indicator, 9.0, at=_READING_AT_1)
        old = judge_and_record(sdk, goal_id=goal["id"],
                               indicator_id=indicator["id"],
                               target=Target.from_node(target_node))
        _reading(sdk, indicator, 12.0, at=_READING_AT_2)
        new = judge_and_record(sdk, goal_id=goal["id"],
                               indicator_id=indicator["id"],
                               target=Target.from_node(target_node))
        old_id, new_id = old["point_id"], new["point_id"]
        old_node = sdk.get_entity(old_id, cache_only=True)
        details["old"] = {"id": old_id, "status": old_node.get("status"),
                          "validTo": old_node.get("validTo"),
                          "goalState": sdk.get_entity(goal["id"],
                                                      cache_only=True).get("goalState")}
        # The retirement RECORD is the gate for the five read legs below: if the
        # previous claim was not actually retired, "the legs exclude it" is
        # either vacuous or a measurement of something else. It is NOT one of the
        # five legs (the pre-registered denominator is 5), so a break here fails
        # the row without inflating the numerator.
        retirement_ok = True
        if old_node.get("status") != "superseded":
            failures.append(f"old judgement status is {old_node.get('status')!r}, "
                            "expected 'superseded'")
            retirement_ok = False
        if not old_node.get("validTo"):
            failures.append("old judgement has no `validTo` window end")
            retirement_ok = False

        # 1. search
        hits = sdk.search_knowledge("CI pipeline duration [l3]", limit=50)
        ids = {row.get("id") for row in _result_rows(hits)}
        if old_id in ids:
            failures.append("search returned the retired judgement")
        elif new_id not in ids:
            failures.append("search did not return the LIVE successor — the leg "
                            "is vacuous without it")
        else:
            passed += 1
        details["search"] = {"returned": len(ids), "live_successor": new_id in ids}

        # 2. retrieval
        listed = sdk._list_knowledge(kind="claim", limit=200)
        listed_ids = {row.get("id") for row in _result_rows(listed)}
        live_now = live_judgements(sdk, goal_id=goal["id"])
        latest = latest_judgement(sdk, goal_id=goal["id"],
                                  indicator_id=indicator["id"],
                                  target_id=target_node["id"])
        problems = []
        if old_id in listed_ids:
            problems.append("list_knowledge returned it")
        if old_id in {row.get("id") for row in live_now}:
            problems.append("live_judgements returned it")
        if (latest or {}).get("id") == old_id:
            problems.append("latest_judgement returned it")
        if (latest or {}).get("id") != new_id:
            problems.append("latest_judgement does not name the live successor")
        if problems:
            failures.append("retrieval: " + "; ".join(problems))
        else:
            passed += 1
        details["retrieval"] = {"listed": len(listed_ids),
                                "live": len(live_now),
                                "latest": (latest or {}).get("id")}

        # 3. EP factors
        ep = sdk._get_ep()
        factors = ep._affected_claims([goal["id"], new_id], max_hops=None)
        if old_id in factors:
            failures.append("EP factors admitted the retired judgement")
        elif new_id not in factors:
            failures.append("EP factors did not admit the live successor")
        else:
            passed += 1
        details["ep_factors"] = {"size": len(factors),
                                 "contains_live": new_id in factors}

        # 4. ranking — a decision whose menu NAMES the retired claim
        decision = sdk._create_event("Choose CI strategy [l3]", "decision")
        sdk._create_edge("consideredIn", old_id, decision["id"])
        sdk._create_edge("consideredIn", new_id, decision["id"])
        ranked = sdk._rank_options(decision["id"])
        rows_by_id = {row["option_id"]: row for row in ranked["options"]}
        old_row = rows_by_id.get(old_id) or {}
        new_row = rows_by_id.get(new_id) or {}
        non_participating = {r for r in (ranked.get("non_participating") or [])}
        problems = []
        if old_row.get("confidence") is not None or old_row.get("rank") is not None:
            problems.append(
                f"the retired option was priced (confidence="
                f"{old_row.get('confidence')!r}, rank={old_row.get('rank')!r})")
        if old_id not in non_participating:
            problems.append("the retired option is not reported in "
                            "`non_participating`")
        if new_row.get("confidence") is None:
            problems.append("the live successor was not priced — the leg is "
                            "vacuous without it")
        if problems:
            failures.append("ranking: " + "; ".join(problems))
        else:
            passed += 1
        details["ranking"] = {"old_rank": old_row.get("rank"),
                              "old_confidence": old_row.get("confidence"),
                              "new_rank": new_row.get("rank"),
                              "non_participating": sorted(non_participating)}

        # 5. audit
        from tortoise.audit import audit_graph
        audit = audit_graph(sdk._get_proj())
        named = [issue for issue in audit.issues if issue.node_id == old_id]
        if named:
            failures.append("audit_graph reported the retired judgement: "
                            + ", ".join(i.issue_type for i in named))
        else:
            passed += 1
        details["audit"] = {"issues": len(audit.issues),
                            "naming_retired": len(named)}
        if not retirement_ok:
            # The claim under test was not retired, so no leg below can be
            # credited with excluding it.
            passed = 0
    finally:
        sdk.close()

    return _row("L3", passed=passed, total=5,
                metric="read_legs_excluding_retired", threshold=5,
                comparator="==", details=details, failures=failures)


# ── L4: eventual, not capped — and an HONEST denominator ───────────────────


def run_l4(work_dir: Path, db_uri: str | None = None) -> dict:
    """Three invariants: the 4-level cascade, the 6-level census, the exclusion."""
    from tortoise.goal_judgement import Target, judge_and_record

    failures: list[str] = []
    details: dict = {}
    passed = 0

    # (a) the 4-level goal cascade in ONE write + ONE pass, both directions.
    sdk, _ = _new_sdk(work_dir, "l4-cascade", db_uri)
    try:
        indicator, target_node, goal = _world(sdk, tag="l4-cascade")
        g2 = sdk._create_object("g2 [l4]", objectKind="goal", goalState="active")
        g3 = sdk._create_object("g3 [l4]", objectKind="goal", goalState="active")
        g4 = sdk._create_object("g4 [l4]", objectKind="goal", goalState="active")
        # Under ONTOLOGY v3.47 (P5/P13c), support (IMPL) only lifts while
        # mutual dependency (coherence <->) propagates both met (> 0.5) and
        # unmet (< 0.5) shifts neutrally from 50%.
        sdk._create_operator("coherence", goal["id"], [g2["id"]], direction="<->")
        sdk._create_operator("coherence", g2["id"], [g3["id"]], direction="<->")
        sdk._create_operator("coherence", g3["id"], [g4["id"]], direction="<->")
        _reading(sdk, indicator, 9.0, at=_READING_AT_1)
        judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                         target=Target.from_node(target_node))
        met_pass = sdk._compute_confidence()
        g4_met = _mean(met_pass, g4["id"])
        _reading(sdk, indicator, 12.0, at=_READING_AT_2)
        judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                         target=Target.from_node(target_node))
        unmet_pass = sdk._compute_confidence()
        g4_unmet = _mean(unmet_pass, g4["id"])
        details["cascade_4"] = {"met": round(g4_met, 6),
                               "unmet": round(g4_unmet, 6)}
        if g4_met > 0.5 and g4_unmet < 0.5:
            passed += 1
        else:
            failures.append(
                f"4-level cascade did not reach g4 in one pass: met={g4_met:.4f} "
                f"(needs > 0.5), unmet={g4_unmet:.4f} (needs < 0.5)")
    finally:
        sdk.close()

    # (b) the 6-level chain under a BOUNDED pass reports the GRAPH's reach.
    sdk, _ = _new_sdk(work_dir, "l4-census", db_uri)
    try:
        chain = [sdk._create_point("statement", f"p{i} [l4]",
                                   dedup=False, status="live")["id"]
                 for i in range(7)]
        for i in range(1, 7):
            sdk._create_operator("IMPL", chain[i], [chain[i - 1]],
                                 direction="->")
        # ⛔ NO baseline on this chain, deliberately: a chain that carries a prior
        # has every member's belief written by the pass, and `no_belief` would be
        # 0 — the invariant this leg pins is that a BOUNDED pass still reports the
        # GRAPH's reach as its denominator, and the gap it reports must be real.
        # With no prior nothing can supply a belief, so `no_belief > 0` is a fact
        # about the graph rather than about the pass's radius.
        # `budget=1` is the BOUND: the pass consumes one operator inside its
        # window, so the chain's far end is genuinely uncovered while the graph's
        # EP-reachable population stays 7. Without a bound EP walks the whole
        # connected component and `no_belief` is 0 — a fact about the component,
        # not about the denominator this leg pins.
        sdk._dream(mode="local", max_hops=2, budget=1,
                   require_calibration=False)
        prop = sdk._dream_health_check()["propagation"]
        last = prop.get("last_pass") or {}
        details["census_6"] = {
            "ep_reachable_claims": prop.get("ep_reachable_claims"),
            "graph_live_claims": prop.get("graph_live_claims"),
            "no_belief": prop.get("no_belief"),
            "max_hops": last.get("max_hops"),
            "graph_ep_reachable": last.get("graph_ep_reachable"),
        }
        problems = []
        if prop.get("ep_reachable_claims") != 7:
            problems.append(
                f"ep_reachable_claims is {prop.get('ep_reachable_claims')!r}, "
                "expected the graph's 7 (pass radius, not graph scope)")
        if last.get("max_hops") != 2:
            problems.append(f"the pass ran max_hops={last.get('max_hops')!r}, "
                            "expected the bounded 2")
        if last.get("graph_ep_reachable") != 7:
            problems.append(
                f"last_pass.graph_ep_reachable is "
                f"{last.get('graph_ep_reachable')!r}, expected 7")
        if not (prop.get("no_belief") or 0) > 0:
            problems.append("no_belief is not > 0 — a bounded pass over a 7-deep "
                            "chain must leave claims uncovered")
        if problems:
            failures.append("6-level census: " + "; ".join(problems))
        else:
            passed += 1
    finally:
        sdk.close()

    # (c) a retired claim does NOT inflate either population.
    sdk, _ = _new_sdk(work_dir, "l4-retired", db_uri)
    try:
        live = sdk._create_point("statement", "live [l4-retired]",
                                 dedup=False, status="live")["id"]
        partner = sdk._create_point("statement", "partner [l4-retired]",
                                    dedup=False, status="live")["id"]
        goal = sdk._create_object("retired goal [l4]", objectKind="goal",
                                  goalState="active")
        sdk._create_operator("IMPL", live, [partner], direction="->")
        before = sdk._dream_health_check()["propagation"]
        retired = sdk._create_point("statement", "retired [l4-retired]",
                                    dedup=False, status="live")["id"]
        sdk._set_point_baseline(retired, 9.0, 1.0, source="system-default")
        sdk._create_operator("IMPL", retired, [goal["id"]], direction="->")
        sdk._retract_point(retired)
        after = sdk._dream_health_check()["propagation"]
        details["retired_exclusion"] = {
            "live_before": before.get("graph_live_claims"),
            "live_after": after.get("graph_live_claims"),
            "reachable_before": before.get("ep_reachable_claims"),
            "reachable_after": after.get("ep_reachable_claims"),
        }
        if (after.get("graph_live_claims") == before.get("graph_live_claims")
                and after.get("ep_reachable_claims")
                == before.get("ep_reachable_claims")):
            passed += 1
        else:
            failures.append(
                "a retired claim moved the census: graph_live "
                f"{before.get('graph_live_claims')}->"
                f"{after.get('graph_live_claims')}, ep_reachable "
                f"{before.get('ep_reachable_claims')}->"
                f"{after.get('ep_reachable_claims')}")
    finally:
        sdk.close()

    return _row("L4", passed=passed, total=3,
                metric="cascade_and_honest_denominator_invariants", threshold=3,
                comparator="==", details=details, failures=failures)


# ── L5: a revised target invalidates the derived state and re-derives it ───


def run_l5(work_dir: Path, db_uri: str | None = None) -> dict:
    """Retire under `target-revised`, then derive the OPPOSITE state under the new bar."""
    from tortoise.derived_invalidation import invalidate_stale
    from tortoise.goal_judgement import Target, judge_and_record

    failures: list[str] = []
    details: dict = {}
    passed = 0

    sdk, _ = _new_sdk(work_dir, "l5", db_uri)
    try:
        indicator, target_node, goal = _world(sdk, tag="l5")
        _reading(sdk, indicator, 9.0, at=_READING_AT_1)
        first = judge_and_record(sdk, goal_id=goal["id"],
                                 indicator_id=indicator["id"],
                                 target=Target.from_node(target_node))

        # Revise the bar: 9.0 minutes now FAILS a `<= 8.0` target.
        sdk.update_knowledge(target_node["id"], threshold=8.0)
        report = invalidate_stale(sdk, goal_id=goal["id"])
        retired = sdk.get_entity(first["point_id"], cache_only=True)
        details["invalidate"] = {
            "retired": report["counts"].get("retired"),
            "reason": (report.get("stale") or [{}])[0].get("reason"),
            "status": retired.get("status"),
            "validTo": retired.get("validTo"),
            "goalState": sdk.get_entity(goal["id"],
                                        cache_only=True).get("goalState"),
        }
        problems = []
        if report["counts"].get("retired") != 1:
            problems.append(f"retired {report['counts'].get('retired')} claims, "
                            "expected 1")
        if (report.get("stale") or [{}])[0].get("reason") != "target-revised":
            problems.append(
                f"reason is {(report.get('stale') or [{}])[0].get('reason')!r}, "
                "expected 'target-revised'")
        if retired.get("status") != "retracted":
            problems.append(f"claim status is {retired.get('status')!r}, "
                            "expected 'retracted'")
        if not retired.get("validTo"):
            problems.append("the retracted claim carries no `validTo`")
        if sdk.get_entity(goal["id"], cache_only=True).get("goalState") is not None:
            problems.append("the goal still caches a judgement state after its "
                            "only judgment was retracted")
        if problems:
            failures.append("invalidation: " + "; ".join(problems))
        else:
            passed += 1

        # Derive the NEW state under the revised bar.
        revised = Target.from_node(sdk.get_entity(target_node["id"]))
        second = judge_and_record(sdk, goal_id=goal["id"],
                                  indicator_id=indicator["id"], target=revised)
        state = (second.get("judged") or {}).get("state")
        goal_state = sdk.get_entity(goal["id"], cache_only=True).get("goalState")
        details["rederive"] = {"state": state, "threshold": revised.threshold,
                               "goalState": goal_state}
        if state != "unmet" or revised.threshold != 8.0 or goal_state != "unmet":
            failures.append(
                f"re-derivation gave state={state!r} threshold="
                f"{revised.threshold!r} goalState={goal_state!r}; expected "
                "('unmet', 8.0, 'unmet')")
        else:
            passed += 1

        # The posterior follows into the NEW direction.
        after = sdk._compute_confidence()
        mean = _mean(after, goal["id"])
        details["posterior"] = round(mean, 6)
        if mean < 0.40:
            passed += 1
        else:
            failures.append(f"goal posterior is {mean:.4f} after the revision "
                            "(needs < 0.40 — the derived direction did not move "
                            "the belief)")
    finally:
        sdk.close()

    return _row("L5", passed=passed, total=3,
                metric="target_revision_invalidation_and_rederivation",
                threshold=3, comparator="==", details=details,
                failures=failures)



# ── L6: `rebuild_all` parity on every derived property ────────────────────


def _derived_snapshot(proj) -> str:
    """Every derived property of every judgement Point and goal Object.

    Serialised with `sort_keys=True` so the comparison is byte-for-byte: a
    replay that produced `Beta(9,1)` where the live graph held `Beta(8,2)`, or
    dropped `baseline_set`, reds on the value and names the property in the
    detail the caller builds from the two snapshots.
    """
    points = proj.g.ro_query(
        "MATCH (n:Point) WHERE n.claimClass = 'derived' "
        "RETURN n.id, properties(n) ORDER BY n.id").result_set
    goals = proj.g.ro_query(
        "MATCH (n:Object) RETURN n.id, properties(n) ORDER BY n.id").result_set
    snapshot = {"points": {}, "objects": {}}
    for node_id, props in points or ():
        snapshot["points"][node_id] = {k: props.get(k)
                                       for k in _POINT_PARITY_PROPS}
    for node_id, props in goals or ():
        snapshot["objects"][node_id] = {k: props.get(k)
                                        for k in _GOAL_PARITY_PROPS}
    return json.dumps(snapshot, sort_keys=True, default=str)


def _mutate_l1(sdk) -> dict:
    from tortoise.goal_judgement import Target, judge_and_record

    indicator, target_node, goal = _world(sdk, tag="l6-l1")
    _reading(sdk, indicator, 9.0, at=_READING_AT_1)
    made = judge_and_record(sdk, goal_id=goal["id"],
                            indicator_id=indicator["id"],
                            target=Target.from_node(target_node),
                            strength=0.8)
    sdk._compute_confidence()
    return {"goal_id": goal["id"], "judgement_id": made["point_id"]}


def _mutate_l3(sdk) -> dict:
    from tortoise.goal_judgement import Target, judge_and_record

    indicator, target_node, goal = _world(sdk, tag="l6-l3")
    _reading(sdk, indicator, 9.0, at=_READING_AT_1)
    judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                     target=Target.from_node(target_node))
    _reading(sdk, indicator, 12.0, at=_READING_AT_2)
    second = judge_and_record(sdk, goal_id=goal["id"],
                              indicator_id=indicator["id"],
                              target=Target.from_node(target_node))
    sdk._compute_confidence()
    return {"goal_id": goal["id"], "judgement_id": second["point_id"]}


def _mutate_l4(sdk) -> dict:
    from tortoise.goal_judgement import Target, judge_and_record

    indicator, target_node, goal = _world(sdk, tag="l6-l4")
    g2 = sdk._create_object("g2 [l6-l4]", objectKind="goal", goalState="active")
    g3 = sdk._create_object("g3 [l6-l4]", objectKind="goal", goalState="active")
    sdk._create_operator("IMPL", goal["id"], [g2["id"]], direction="->")
    sdk._create_operator("IMPL", g2["id"], [g3["id"]], direction="->")
    _reading(sdk, indicator, 9.0, at=_READING_AT_1)
    made = judge_and_record(sdk, goal_id=goal["id"],
                            indicator_id=indicator["id"],
                            target=Target.from_node(target_node))
    sdk._compute_confidence()
    sdk._dream(mode="local", max_hops=2, require_calibration=False)
    return {"goal_id": goal["id"], "judgement_id": made["point_id"]}


def _mutate_l5(sdk) -> dict:
    from tortoise.derived_invalidation import invalidate_stale
    from tortoise.goal_judgement import Target, judge_and_record

    indicator, target_node, goal = _world(sdk, tag="l6-l5")
    _reading(sdk, indicator, 9.0, at=_READING_AT_1)
    judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                     target=Target.from_node(target_node))
    sdk.update_knowledge(target_node["id"], threshold=8.0)
    invalidate_stale(sdk, goal_id=goal["id"])
    second = judge_and_record(
        sdk, goal_id=goal["id"], indicator_id=indicator["id"],
        target=Target.from_node(sdk.get_entity(target_node["id"])))
    sdk._compute_confidence()
    return {"goal_id": goal["id"], "judgement_id": second["point_id"]}


#: The mutating rows L6 replays, one fresh graph each — so a parity break is
#: attributable to the shape that produced it rather than to the last one.
_L6_MUTATIONS = (
    ("L1", _mutate_l1),
    ("L3", _mutate_l3),
    ("L4", _mutate_l4),
    ("L5", _mutate_l5),
)


def _verify_rebuild_parity(sdk, work_dir: Path, ctx: dict) -> tuple[list[str], dict]:
    """Rebuild from the journal and compare every derived property byte for byte.

    Returns ``(problems, notes)``: ``problems`` are parity/calibration failures,
    ``notes`` are measurements the row reports without failing on them (a
    PRE-EXISTING live divergence, which the rebuild neither caused nor can
    repair — `#15985`).
    """
    from tortoise.consistency import check_consistency

    problems: list[str] = []
    notes: dict = {}
    proj = sdk._get_proj()
    log_path = str(Path(work_dir) / "events.jsonl")
    before = _derived_snapshot(proj)
    # ⛔ MEASURED BEFORE THE REBUILD, because the property L6 exists for is
    # "the rebuild reproduces the journal", not "the journal is complete". A
    # PRE-EXISTING live divergence (`#15985`: EP state on a superseded claim,
    # which the live write resets without a fold that reproduces it) is
    # reported, never counted as a parity failure — counting it would red L6 for
    # a defect the rebuild did not introduce and cannot repair.
    pre_consistency = check_consistency(log_path, proj)
    report = proj.rebuild_all(str(work_dir), confirm_destructive=True)
    after = _derived_snapshot(proj)
    if before != after:
        pre, post = json.loads(before), json.loads(after)
        diffs = []
        for kind in ("points", "objects"):
            for node_id in sorted(set(pre[kind]) | set(post[kind])):
                a, b = pre[kind].get(node_id), post[kind].get(node_id)
                if a == b:
                    continue
                if a is None or b is None:
                    diffs.append(f"{kind}[{node_id}] present-before={a is not None} "
                                 f"present-after={b is not None}")
                    continue
                for key in sorted(set(a) | set(b)):
                    if a.get(key) != b.get(key):
                        diffs.append(f"{kind}[{node_id}].{key}: "
                                     f"live={a.get(key)!r} rebuilt={b.get(key)!r}")
        problems.append("rebuild_all diverged: " + "; ".join(diffs[:8]))
    hydrated = report.get("baselines_hydrated") or {}
    if not hydrated.get("derived_judgement"):
        problems.append(
            "rebuild_all reported no `derived_judgement` hydration "
            f"({hydrated!r}) — the L6 arm did not run")

    consistency = check_consistency(log_path, proj)
    pre_div = pre_consistency.get("divergence")
    post_div = consistency.get("divergence")
    if post_div != pre_div or (
            post_div is not None
            and consistency.get("divergent_points")
            != pre_consistency.get("divergent_points")):
        problems.append(
            "check_consistency reports a NEW divergence after the rebuild: "
            f"before={pre_div!r} after={post_div!r} "
            f"(points before={pre_consistency.get('divergent_points')!r}, "
            f"after={consistency.get('divergent_points')!r})")

    # A FRESH sdk against the rebuilt graph must hydrate its baseline and pass
    # fail-closed calibration — the failure #11935 found was a CalibrationError
    # on a post-rebuild run, with the goal posterior collapsed to 0.500.
    from tortoise.sdk import TortoiseSDK

    fresh = TortoiseSDK(str(Path(work_dir) / "graph.db"), event_log_path=log_path)
    try:
        fresh._mark_dirty([ctx["judgement_id"]])
        try:
            calibrated = fresh._compute_confidence(require_calibration=True)
        except Exception as exc:
            problems.append(f"post-rebuild require_calibration=True raised "
                            f"{type(exc).__name__}: {exc}")
        else:
            mean = _mean(calibrated, ctx["goal_id"])
            if mean == 0.5:
                problems.append(
                    "post-rebuild goal posterior collapsed to 0.500 — the derived "
                    "judgement's prior did not survive the replay")
    finally:
        fresh.close()
    if pre_div is not None:
        notes["pre_existing_divergence"] = {
            "divergence": pre_div,
            "divergent_points": pre_consistency.get("divergent_points"),
            "note": "reported, not introduced by this rebuild (#15985)",
        }
    return problems, notes


def run_l6(work_dir: Path, db_uri: str | None = None) -> dict:
    """Four mutating rows, each replayed and compared byte for byte."""
    failures: list[str] = []
    details: dict = {}
    passed = 0

    for name, mutate in _L6_MUTATIONS:
        sdk, d = _new_sdk(work_dir, f"l6-{name.lower()}", db_uri)
        try:
            ctx = mutate(sdk)
            problems, notes = _verify_rebuild_parity(sdk, d, ctx)
        finally:
            sdk.close()
        row_detail = {"parity": "exact", **notes}
        if problems:
            row_detail["problems"] = problems
        details[name] = row_detail
        if problems:
            failures.extend(f"{name}: {p}" for p in problems)
        else:
            passed += 1

    return _row("L6", passed=passed, total=len(_L6_MUTATIONS),
                metric="rebuild_all_derived_prop_parity_rows",
                threshold=len(_L6_MUTATIONS), comparator="==", details=details,
                failures=failures)


# ── L7: the explain surface names reading, target and comparison ───────────


_EXPLAIN_ASSESSMENT_KEYS = {
    "judgement_id", "state", "reason", "comparator", "threshold", "dwell",
    "indicator_id", "reading", "target", "evaluated_at",
}


def _check_explain(proj, goal_id: str, *, expect_state: str,
                   expect_threshold: float) -> list[str]:
    from tortoise.why import assemble_why_blocks

    problems: list[str] = []
    block = (assemble_why_blocks(proj, [goal_id]) or {}).get(goal_id)
    if not block:
        return [f"no why-block for the goal {goal_id}"]
    assessments = block.get("assessment") or []
    if len(assessments) != 1:
        return [f"expected exactly one live assessment, got {len(assessments)}"]
    assessment = assessments[0]
    missing = _EXPLAIN_ASSESSMENT_KEYS - set(assessment)
    if missing:
        problems.append(f"the assessment omits {sorted(missing)}")
        return problems
    if assessment["state"] != expect_state:
        problems.append(f"state is {assessment['state']!r}, expected "
                        f"{expect_state!r}")
    if assessment["threshold"] != expect_threshold:
        problems.append(f"threshold is {assessment['threshold']!r}, expected "
                        f"{expect_threshold!r}")
    reading = assessment["reading"] or {}
    for key in ("point_id", "content_snippet", "value", "unit", "as_of"):
        if reading.get(key) in (None, ""):
            problems.append(f"the reading does not name {key!r} ({reading!r})")
    target = assessment["target"] or {}
    for key in ("point_id", "content_snippet"):
        if target.get(key) in (None, ""):
            problems.append(f"the target does not name {key!r} ({target!r})")
    return problems


def run_l7(work_dir: Path, db_uri: str | None = None) -> dict:
    """Four phases of the same goal: green, flipped, re-derived, rebuilt."""
    from tortoise.derived_invalidation import invalidate_stale
    from tortoise.goal_judgement import Target, judge_and_record

    failures: list[str] = []
    details: dict = {}
    passed = 0

    sdk, d = _new_sdk(work_dir, "l7", db_uri)
    try:
        indicator, target_node, goal = _world(sdk, tag="l7")
        _reading(sdk, indicator, 9.0, at=_READING_AT_1)
        judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                         target=Target.from_node(target_node))
        sdk._compute_confidence()

        def _phase(name: str, *, expect_state: str,
                   expect_threshold: float) -> None:
            """Score ONE explain phase against the graph as it stands now."""
            nonlocal passed
            problems = _check_explain(sdk._get_proj(), goal["id"],
                                     expect_state=expect_state,
                                     expect_threshold=expect_threshold)
            details[name] = {"problems": problems} if problems else {"ok": True}
            if problems:
                failures.extend(f"{name}: {p}" for p in problems)
            else:
                passed += 1

        _phase("l1-green", expect_state="met", expect_threshold=10.0)

        _reading(sdk, indicator, 12.0, at=_READING_AT_2)
        judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator["id"],
                         target=Target.from_node(target_node))
        sdk._compute_confidence()
        _phase("l3-flipped", expect_state="unmet", expect_threshold=10.0)

        sdk.update_knowledge(target_node["id"], threshold=8.0)
        invalidate_stale(sdk, goal_id=goal["id"])
        judge_and_record(
            sdk, goal_id=goal["id"], indicator_id=indicator["id"],
            target=Target.from_node(sdk.get_entity(target_node["id"])))
        sdk._compute_confidence()
        _phase("l5-rederived", expect_state="unmet", expect_threshold=8.0)

        sdk._get_proj().rebuild_all(str(d), confirm_destructive=True)
        _phase("l6-rebuilt", expect_state="unmet", expect_threshold=8.0)
    finally:
        sdk.close()

    return _row("L7", passed=passed, total=4,
                metric="explain_surface_names_reading_target_comparison",
                threshold=4, comparator="==", details=details,
                failures=failures)


# ── the runner ─────────────────────────────────────────────────────────────


def run_capstone(work_dir: Path | None = None,
                 db_uri: str | None = None) -> dict:
    """Execute L1–L7 on throwaway graphs and return the verdict rows.

    Every criterion runs on its OWN fresh graph (and L6 on four), so a failure is
    attributable to one criterion instead of to whatever the previous one left
    behind. A criterion that RAISES becomes a `BLOCKED` row naming the exception
    — "we could not measure" is never folded into "we measured badly".

    ``db_uri`` overrides the backend (a URI-backed test lane); the default is a
    file-backed embedded graph per criterion. No network key is read.
    """
    import tempfile

    base = Path(work_dir) if work_dir is not None else Path(
        tempfile.mkdtemp(prefix="capstone-11935-"))
    base.mkdir(parents=True, exist_ok=True)

    runners = (
        ("L1", 2, "impl_up_and_nand_down_delta",
         lambda: run_l1(base, db_uri)),
        ("L2", 576, "decision_table_total_cells", lambda: run_l2()),
        ("L3", 5, "read_legs_excluding_retired",
         lambda: run_l3(base, db_uri)),
        ("L4", 3, "cascade_and_honest_denominator_invariants",
         lambda: run_l4(base, db_uri)),
        ("L5", 3, "target_revision_invalidation_and_rederivation",
         lambda: run_l5(base, db_uri)),
        ("L6", 4, "rebuild_all_derived_prop_parity_rows",
         lambda: run_l6(base, db_uri)),
        ("L7", 4, "explain_surface_names_reading_target_comparison",
         lambda: run_l7(base, db_uri)),
    )
    # The literal totals above are only a FALLBACK: a blocked row's denominator is
    # the bar the pre-registration declared, so a runner whose table drifted
    # cannot publish a count the bundle never froze (review finding 4: L3's
    # blocked row said 6 while the bundle says 5).
    rows: list[dict] = []
    for criterion, total, metric, runner in runners:
        try:
            rows.append(runner())
        except Exception as exc:
            rows.append(
                _blocked_row(criterion, _declared_total(criterion, total),
                             metric, exc))
    header = {
        "work_dir": str(base),
        "backend": db_uri or "embedded",
        "generated_at": _utc_now(),
        "network_keys_used": False,
    }
    return {"rows": rows, "header": header}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


# ── CLI ────────────────────────────────────────────────────────────────────


def _repo_root_default() -> Path:
    return ROOT


def cmd_check_prereg(args: argparse.Namespace) -> int:
    findings = check_preregistration(Path(args.prereg_json),
                                     repo_root=Path(args.repo_root))
    if findings:
        print("PRE-REGISTRATION: INVALID")
        for finding in findings:
            print(f"  - {finding}")
        return 1
    print(f"PRE-REGISTRATION: OK ({args.prereg_json})")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    findings = check_verdict_log(Path(args.log), require_green=args.require_green,
                                 prereg_json=Path(args.repo_root) / DEFAULT_PREREG_JSON,
                                 repo_root=Path(args.repo_root))
    print(f"VERDICT TABLE: {'FAIL' if findings else 'OK'} ({args.log})")
    for finding in findings:
        print(f"  - {finding}")
    if args.check_ordering:
        prereg_md = Path(args.repo_root) / PREREG_DOCUMENT
        ordering = check_preregistration_ordering(
            prereg_md, Path(args.log), repo_root=Path(args.repo_root),
            base_ref=args.base_ref,
        )
        print(f"ORDERING: {ordering['status']} — {ordering['reason']}")
        if ordering["status"] == UNPREREGISTERED:
            return 3
        if ordering["status"] == UNPROVABLE and args.require_green:
            print(
                "  (UNPROVABLE is not a pass under --require-green: fetch full "
                "history with `git fetch --unshallow` and re-run)")
            return 3
    return 1 if findings else 0


def cmd_run(args: argparse.Namespace) -> int:
    """Execute L1–L7 and emit the verdict log (+ its JSON sibling)."""
    result = run_capstone(work_dir=args.work_dir, db_uri=args.db_uri)
    rows = result["rows"]
    prereg_doc_sha = ""
    try:
        bundle = json.loads(
            (Path(args.repo_root) / DEFAULT_PREREG_JSON).read_text(encoding="utf-8"))
        prereg_doc_sha = str(bundle.get("document_sha256") or "")
    except (OSError, ValueError):
        prereg_doc_sha = ""
    run_sha = _git(Path(args.repo_root), "rev-parse", "HEAD")
    log_text = render_verdict_log(
        rows=rows,
        prereg_sha=args.prereg,
        run_sha=(run_sha.stdout.strip() if run_sha.returncode == 0 else "0" * 40),
        prereg_doc_sha=prereg_doc_sha or "0" * 64,
        header=result["header"],
    )
    print(log_text)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(log_text, encoding="utf-8")
        payload = parse_verdict_log(out)
        out.with_suffix(".json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        findings = check_verdict_log(out, require_green=True)
        print(f"VERDICT TABLE: {'FAIL' if findings else 'OK'} ({out})")
        for finding in findings:
            print(f"  - {finding}")
        return 1 if findings else 0
    green = sum(1 for row in rows if row.get("verdict") == "GREEN")
    print(f"VERDICT TABLE: {green}/{len(REQUIRED_CRITERIA)} GREEN")
    return 0 if green == len(REQUIRED_CRITERIA) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="capstone_reasoning_loop",
        description="Capstone #11935 — pre-registration gate + L1–L7 reasoning "
                    "loop end-to-end proof.")
    parser.add_argument("--repo-root", default=str(_repo_root_default()),
                        help="repo root (default: this checkout)")
    sub = parser.add_subparsers(dest="command", required=True)

    check_prereg = sub.add_parser(
        "check-prereg", help="validate the frozen pre-registration bundle")
    check_prereg.add_argument("--prereg-json", default=str(DEFAULT_PREREG_JSON))
    check_prereg.set_defaults(func=cmd_check_prereg)

    check = sub.add_parser("check", help="check a scored log's verdict table")
    check.add_argument("log")
    check.add_argument("--require-green", action="store_true")
    check.add_argument("--check-ordering", action="store_true")
    check.add_argument("--base-ref", default="origin/main")
    check.set_defaults(func=cmd_check)

    run = sub.add_parser("run", help="execute L1–L7 on a throwaway graph")
    run.add_argument("--prereg", required=True,
                     help="the pre-registration commit (sha) this run is scored against")
    run.add_argument("--out", default=None,
                     help="verdict log destination (default: stdout only)")
    run.add_argument("--work-dir", default=None,
                     help="scratch directory (default: a temp dir)")
    run.add_argument("--db-uri", default=None,
                     help="backend override (default: one embedded file graph "
                          "per criterion)")
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
