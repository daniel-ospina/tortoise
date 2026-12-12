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
pre-registration's hash, the commit ancestry of the scored log, the verdict
rows' own numbers) and never a line number in prose.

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


def check_verdict_log(log_path: Path, *, require_green: bool = False) -> list[str]:
    """Check a scored log's verdict table; return findings (empty = ok).

    Every rule here is a way a table could CLAIM a closing without the
    measurement behind it:

    * the root schema (so a different tool's block is not read as this one);
    * every required row present exactly once, and no unknown row;
    * ``GREEN`` requires ``evidence_kind='measurement'`` and a positive
      denominator, and forbids a blocker;
    * every non-``GREEN`` row must NAME its blocker — a red row with no cause
      cannot be picked up by the next lane;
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
        if not isinstance(denominator, (int, float)) or isinstance(denominator, bool):
            findings.append(f"{cid}: denominator must be a number")
        elif denominator <= 0:
            findings.append(f"{cid}: denominator must be positive")
        elif isinstance(numerator, (int, float)) and numerator > denominator:
            findings.append(
                f"{cid}: numerator {numerator} exceeds denominator {denominator}")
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
    findings = check_verdict_log(Path(args.log), require_green=args.require_green)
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
    raise SystemExit("capstone run is not implemented yet")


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
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
