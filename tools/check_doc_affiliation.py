#!/usr/bin/env python3
"""Changed-set doc-affiliation guard for the REQUIRED `docs` job (#13396).

The population test (`tests/test_doc_affiliation_frontmatter.py`) grades every
doc in its globs and runs in a `test` shard of `python-ci-gate`. That shard is
deferred to `ci-introduced-failure`, whose verdict is per test-node-id: the
moment ONE offender sits on `main`, that node id is in main's failure set, so
the NEXT offender riding under the same id is excused as pre-existing. That is
why a new bundle could land green while reddening every other PR afterwards.

This tool asks the narrower question the REQUIRED `docs` job can answer and
`docs` is NOT a deferrable leg: does THIS diff's changed set carry the required
affiliation block? It grades every changed in-scope path, not only added ones —
a PR that strips the block from an already-affiliated doc reds too, and a
pre-existing offender a PR modifies must carry the block (the remedy is the
same 6-line block the rule asks of every doc).

The rule mirrors the pytest guard's presence arm exactly — same keys, the same
populations (COMPANIONS, the one-level dirs, evidence READMEs, PINNED_DOCS) and
the same GRANDFATHERED exemption — and both import it from here so the two
cannot disagree.
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/check_doc_affiliation.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/check_doc_affiliation.py`"
    )

import argparse
from pathlib import Path

#: The required `docs/` affiliation fields (AGENTS.md -> document-conventions).
REQUIRED_KEYS = ("type", "domain", "doc_status", "created")
TEAM_KEYS = ("subjects.team", "ownedBy")

#: The changelog companions the affiliation rule also covers.
COMPANIONS = (
    "docs/ONTOLOGY-CHANGELOG.md",
    "docs/architecture/EXTRACTOR-V4-ARCHITECTURE-CHANGELOG.md",
    "docs/architecture/STORAGE-ARCHITECTURE-CHANGELOG.md",
)

#: `docs/` file that predates the affiliation rule. Listed, never silently
#: skipped — the population test asserts it still HAS no block, so this
#: exemption cannot outlive its reason.
GRANDFATHERED = "docs/evidence/3770-embedded-lane-preexisting-failures/README.md"

#: Populations the affiliation guard grades, mirroring the pytest arms:
#: docs/architecture/*.md, docs/ops/*.md, docs/evidence/*/README.md (one level
#: deep — a nested bundle README is #14044's separate gap), COMPANIONS and the
#: individual docs pinned by their own pytest arm (PINNED_DOCS).
_ONE_LEVEL_DIRS = ("architecture", "ops")

#: Individual docs pinned outside a directory glob; the changed-set guard grades
#: them too so stripping one reds the REQUIRED `docs` job.
PINNED_DOCS = ("docs/evidence/7949-capstone/E1-E2.md",)


def frontmatter_lines(path: Path) -> list[str]:
    """Return the lines of the leading YAML block (empty list if there is none)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines[1:i]
    return []


def missing_fields(path: Path) -> list[str]:
    """The required affiliation fields absent as top-level lines in the block."""
    fm = frontmatter_lines(path)
    missing = [
        key for key in REQUIRED_KEYS if not any(ln.startswith(f"{key}:") for ln in fm)
    ]
    if not any(any(ln.startswith(f"{key}:") for ln in fm) for key in TEAM_KEYS):
        missing.append("subjects.team|ownedBy")
    return missing


def in_scope(rel: str) -> bool:
    """Whether a repo-relative POSIX path is in the guard's population."""
    if rel == GRANDFATHERED:
        return False
    if rel in COMPANIONS or rel in PINNED_DOCS:
        return True
    parts = rel.split("/")
    if len(parts) == 3 and parts[0] == "docs" and parts[1] in _ONE_LEVEL_DIRS:
        return parts[2].endswith(".md")
    return (
        len(parts) == 4
        and parts[0] == "docs"
        and parts[1] == "evidence"
        and parts[3] == "README.md"
    )


def _changed_paths(files_from: list[str], files: list[str] | None) -> list[str]:
    paths: list[str] = list(files or [])
    for source in files_from:
        paths.extend(Path(source).read_text(encoding="utf-8").splitlines())
    seen: set[str] = set()
    unique: list[str] = []
    for raw in paths:
        rel = raw.strip()
        while rel.startswith("./"):
            rel = rel[2:]
        if rel and rel not in seen:
            seen.add(rel)
            unique.append(rel)
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Require affiliation frontmatter on changed docs files (#13396)."
    )
    parser.add_argument(
        "--files-from",
        action="append",
        default=[],
        help="file holding one changed path per line (e.g. $RUNNER_TEMP/pr-md.txt)",
    )
    parser.add_argument("--files", nargs="*", help="changed paths on the command line")
    parser.add_argument("--root", default=".", help="repository root (default: cwd)")
    args = parser.parse_args(argv)

    try:
        candidates = _changed_paths(args.files_from, args.files)
    except OSError as exc:
        print(
            f"check_doc_affiliation: cannot read the changed-file list: {exc}",
            file=sys.stderr,
        )
        return 2

    root = Path(args.root)
    offenders: dict[str, list[str]] = {}
    checked = 0
    for rel in candidates:
        if not in_scope(rel):
            continue
        path = root / rel
        if not path.is_file():
            continue
        checked += 1
        missing = missing_fields(path)
        if missing:
            offenders[rel] = missing

    if offenders:
        print(
            "ERROR: changed doc(s) missing the required affiliation frontmatter "
            "(AGENTS.md -> Documentation Filing Protocol):",
            file=sys.stderr,
        )
        for rel, missing in sorted(offenders.items()):
            print(f"  {rel}: missing {missing}", file=sys.stderr)
        print(
            "Copy the block from docs/evidence/7950-capstone/README.md.",
            file=sys.stderr,
        )
        return 1

    print(f"doc-affiliation: {checked} in-scope changed file(s) clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
