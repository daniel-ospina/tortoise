#!/usr/bin/env python3
"""Enumerate tests whose ASSERTION SUBJECT is the text or shape of a tracked document.

This is an ANALYSIS tool, not a check: it is never registered in CI and never fails a
build. It exists so the population behind the docs-pin retirement (agent-infra#4336,
tortoise#15351 / #15355 / #14924) is *reproducible* rather than grep-shaped: the next
lane re-runs one command and gets the same rows.

Mechanical rule, and the reason it is not a grep:

    A row exists when a test READS a file that git tracks as a document (.md/.rst/.txt)
    or as source text (.py/.sh/.yml), binds that text to a name, and then asserts a
    constraint on that name.

That excludes the two things a text grep gets wrong:
  * a `.md` string in a COMMENT or a docstring (not an AST literal operand);
  * a temp/fixture file the test wrote itself (not a tracked path).

It reports the *assertion* line plus the document it derives from. It deliberately does
not classify: pin-vs-canonical is an owner-permission question (agent-infra#4336), not a
syntactic one, so a human must answer it per row.

Usage:
    uv run python tools/audit_doc_pins.py              # markdown table of rows
    uv run python tools/audit_doc_pins.py --by-file     # per-file rollup
    uv run python tools/audit_doc_pins.py --json        # machine-readable rows
    uv run python tools/audit_doc_pins.py tests/foo.py  # restrict to paths
"""

from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter BEFORE the imports below — a module-level
# 3.12+-only construct would otherwise fail first, and it would fail with a
# traceback instead of this message. The gate that enforces this shape is
# tests/test_entry_point_python_guard.py, not a style rule: the guard was missing
# when this tool landed, and THIS FILE's diffs were not selected into that test
# file until the `CORE_ALSO` entry added with this tool (`tools/ci_selection.py`,
# #4336 Part A) — so the red would otherwise have landed on the next lane that
# touched it. ⛔ The entry is per-file and does NOT close the class: of the 242
# tracked `tools/**.py` paths, 127 still select the guard test nowhere (57 select
# no surface at all, 52 `eval`, 7 `api`, 6 `sdk`, 5 `onboarding`); the remaining 115 DO run it,
# 22 of them only because they take the full matrix and 93 through `core` — measured with
# `ci_selection.select([path], 'pull_request', manifest)`. `tools/ask_spotcheck.py`
# is one, and it carries its own guard. That residual is the documented
# #3261/#3362/#4115 silent-drop class, named in the guard test's own docstring.
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/audit_doc_pins.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/audit_doc_pins.py`"
    )

import argparse
import ast
import json
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

DOC_SUFFIXES = (".md", ".rst", ".txt")
SRC_SUFFIXES = (".py", ".sh", ".yml", ".yaml")
GRADED_SUFFIXES = DOC_SUFFIXES + SRC_SUFFIXES

# "give me this file's text"
TEXT_READS = {"read_text", "read", "readlines"}
SHAPE_METHODS = {"startswith", "endswith", "count", "split", "splitlines", "index",
                 "match", "search", "findall"}
PATH_TESTS = {"exists", "is_file", "is_dir", "resolve"}


def tracked_paths() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True,
                         text=True, check=True).stdout
    return out.split()


def _literals(node: ast.AST) -> list[str]:
    """String constants under `node`, in source order."""
    found = [(n.lineno, n.col_offset, n.value) for n in ast.walk(node)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    found.sort()
    return [value for _, _, value in found]


def resolve_document(node: ast.AST, tracked: list[str], tracked_set: set[str]) -> str | None:
    """Resolve a path expression (``ROOT / "docs" / "ONTOLOGY.md"``) to a tracked path."""
    lits = [s for s in _literals(node) if s and "\n" not in s and len(s) < 200]
    if not lits:
        return None
    candidates = [s for s in lits if s.lower().endswith(GRADED_SUFFIXES)]
    if not candidates:
        return None
    # A JOIN of the path literals IS the read path, so it is tried BEFORE any single
    # literal: ``ROOT / "archive" / "README.md"`` carries "README.md", which is
    # itself a tracked path, so the leaf rule credited the row to the ROOT README and
    # the verdict was decided against a document the assertion never reads.
    for start in range(len(lits)):
        joined = "/".join(lits[start:]).lstrip("./")
        if joined in tracked_set:
            return joined
    # Exact tracked path (the common ``Path("docs/X.md")`` form).
    for cand in candidates:
        cleaned = cand.lstrip("./")
        if cleaned in tracked_set:
            return cleaned
    # Otherwise the last graded literal is a filename: find tracked paths ending in it.
    leaf = candidates[-1].lstrip("./")
    matches = [p for p in tracked if p == leaf or p.endswith("/" + leaf)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # FAIL CLOSED. Several tracked files share this basename and nothing in the
        # expression says which one, so a shortest-path tie-break is a coin flip
        # unrelated to what the test read — measured on the previous head, it fired
        # on 77 doc rows and made `docs/epics/2026-08-24-test-db-migration/research-brief.md`
        # read as the most-pinned document in the repo (66 rows) when no test reads
        # it at all, while the four `docs/research/*/research-brief.md` files that ARE
        # pinned read as unpinned. The `artifact` cell is the only evidence a verdict
        # rests on, so a row whose document cannot be resolved is not an
        # authorisation: emit NO row rather than a plausible one.
        return None
    return None


def _path_expr(call: ast.Call) -> ast.AST:
    """The PATH expression of a read call — never the call's own arguments.

    ``(ROOT / "archive" / "README.md").read_text(encoding="utf-8")`` reads the
    receiver. Passing the whole call made ``"utf-8"`` one more literal to join and
    let the leaf ``README.md`` look like a top-level tracked path.
    """
    fn = call.func
    if isinstance(fn, ast.Attribute):
        return fn.value
    if call.args:
        return call.args[0]
    return call


def _is_text_read(call: ast.Call, tracked: list[str], tracked_set: set[str]) -> str | None:
    """If `call` reads a tracked file's text, return that path."""
    fn = call.func
    name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
    if name in TEXT_READS or name == "open":
        return resolve_document(_path_expr(call), tracked, tracked_set)
    return None


def _names_in(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


# Names that make an expression a SCRATCH location rather than the repo. A test that
# writes `tmp_path / "run-report.md"` and then asserts on that file is grading the
# product's OUTPUT; the basename merely happens to match a tracked document, and
# binding it to `docs/benchmarks/…/run-report.md` converts real coverage into a
# deletable "doc pin" — the one failure this audit must never make.
TEMP_ROOTS = {"tmp_path", "tmpdir", "tmp_path_factory", "tempfile", "mkdtemp"}


def _is_temp_expr(node: ast.AST, temp_names: set[str]) -> bool:
    """True when `node` is derived from a temp/scratch location."""
    return any(isinstance(n, ast.Name) and (n.id in TEMP_ROOTS or n.id in temp_names)
               for n in ast.walk(node))


def scan_python(path: Path, tracked: list[str], tracked_set: set[str]) -> list[dict]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (SyntaxError, ValueError, OSError):
        return []
    rel = str(path.relative_to(REPO))
    rows: list[dict] = []

    # name -> (document, kind) where kind is 'text' when the name holds the document's
    # CONTENT and 'path' when it merely holds an address the product is handed.
    # The distinction is the whole difference between a doc pin and a behaviour test:
    # `agents = AGENTS.read_text(); assert START in agents` grades the document's text,
    # while `result = select(STORAGE_PATH); assert result["surfaces"] == [...]` hands
    # the document to the product as INPUT and grades the product's answer. Only the
    # first is a pin; the second is behaviour that happens to mention a path.
    def bind(body: list[ast.stmt], into: dict[str, tuple[str, str]],
             temp: set[str]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                targets, value = [stmt.targets[0]], stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets, value = [stmt.target], stmt.value
            else:
                continue
            # A scratch artifact is not a document, whatever its basename says.
            # Recorded BEFORE any resolution and transitively (`out3 = out1 / "x"`
            # is scratch because `out1` is), so the leaf fallback cannot reach it.
            if _is_temp_expr(value, temp):
                for target in targets:
                    if isinstance(target, ast.Name):
                        temp.add(target.id)
                continue
            read = None
            for sub in ast.walk(value):
                if isinstance(sub, ast.Call):
                    read = read or _is_text_read(sub, tracked, tracked_set)
            kind = "text"
            if read is None:
                read = resolve_document(value, tracked, tracked_set)
                kind = "path"
            if read:
                for target in targets:
                    if isinstance(target, ast.Name):
                        into[target.id] = (read, kind)

    module_bindings: dict[str, tuple[str, str]] = {}
    module_temp: set[str] = set()
    bind(tree.body, module_bindings, module_temp)

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bindings = dict(module_bindings)
        temp = set(module_temp)
        bind(node.body, bindings, temp)
        if not bindings:
            continue
        for stmt in ast.walk(node):
            if not isinstance(stmt, ast.Assert):
                continue
            referenced = _names_in(stmt.test) & set(bindings)
            if not referenced:
                continue
            kind = _constraint(stmt.test)
            if kind is None:
                continue
            document, origin = bindings[sorted(referenced)[0]]
            # A path-only binding is a pin only when the assertion grades the ADDRESS
            # itself (exists / is_file). Everything else is the product consuming it.
            if origin == "path" and not kind.startswith("path:"):
                continue
            rows.append({
                "file": rel,
                "line": stmt.lineno,
                "test": node.name,
                "document": document,
                "kind": kind,
                "asserts": _excerpt(source, stmt.lineno),
            })
    return rows


def _constraint(test: ast.expr) -> str | None:
    """How the assertion constrains the document value."""
    if isinstance(test, bool):
        return None
    if isinstance(test, ast.UnaryOp):  # assert not X
        return _constraint(test.operand)
    if isinstance(test, ast.BoolOp):  # assert A and B
        for value in test.values:
            kind = _constraint(value)
            if kind:
                return kind
        return None
    if isinstance(test, ast.Compare):
        for op in test.ops:
            if isinstance(op, ast.In):
                return "substring"
            if isinstance(op, ast.Eq):
                return "equality"
            if isinstance(op, (ast.Gt, ast.GtE, ast.Lt, ast.LtE)):
                return "count-or-bound"
        return "comparison"
    names = {n.attr for n in ast.walk(test) if isinstance(n, ast.Attribute)}
    for probe in PATH_TESTS:
        if probe in names:
            return f"path:{probe}"
    for probe in SHAPE_METHODS:
        if probe in names:
            return f"shape:{probe}"
    for call in (n for n in ast.walk(test) if isinstance(n, ast.Call)):
        fn = call.func
        name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
        if name in {"len", "all", "any", "sorted", "min", "max"}:
            return f"aggregate:{name}"
        if name in {"startswith", "endswith", "exists", "is_file", "match", "search"}:
            return f"shape:{name}"
    if isinstance(test, ast.Call):
        return "call-truthiness"
    if isinstance(test, ast.Name):
        return "truthiness"
    return None


def _excerpt(source: str, lineno: int, width: int = 120) -> str:
    lines = source.splitlines()
    text = lines[lineno - 1].strip() if 1 <= lineno <= len(lines) else ""
    # Pipe escaping belongs to `code_span`, which knows the cell it is building.
    # Doing it here meant TWO owners of the same escape and double-escaped any
    # source line that already carried one.
    return text[:width]


def _escape_cell_pipes(text: str) -> str:
    r"""Escape `|` for a GFM table cell, keeping the backslash run before it ODD.

    A pipe splits a cell unless it is preceded by an ODD number of backslashes.
    Measured against the pinned linter (markdownlint 0.41.1 inside
    markdownlint-cli2@0.23.3, the version `.github/scripts/docs-markdownlint.sh`
    installs): `a|b` and `a\\|b` split a 5-column row into 6 cells
    (`MD056/table-column-count`), while `a\|b` and `a\\\|b` do not.

    So a blanket `.replace("|", "\\|")` is wrong: assertion source often holds an
    ALREADY-escaped pipe (a regex alternation `re.search(r"a\|b", text)`, or a
    shell `grep -E "a\|b"`), where adding one backslash turns an odd run even and
    the cell splits. Insert a backslash only when the run is even; when it is
    already odd the source's own escape holds the cell together.
    """
    out: list[str] = []
    for ch in text:
        if ch != "|":
            out.append(ch)
            continue
        run = 0
        for prev in reversed(out):
            if prev != "\\":
                break
            run += 1
        if run % 2 == 0:
            out.append("\\")
        out.append("|")
    return "".join(out)


def code_span(text: str) -> str:
    r"""Wrap `text` in a markdown code span that survives BACKTICKS in the text.

    A single-backtick fence is wrong for the very thing this tool reports: an
    assertion excerpt routinely quotes a literal with backticks in it
    (``assert "`edge_missing` ..."``), which closes the span early and leaves a
    space at the edge of the remnant — markdownlint MD038 — so the emitted table
    fails the required `docs` check on the excerpt's own punctuation.

    CommonMark closes a span on a run of backticks of exactly the opening
    length, so a fence one longer than the longest run inside is unambiguous and
    needs no padding. GFM also unescapes ``\|`` inside a span, so the table's
    own pipe escaping stays intact — but the escape must leave an ODD backslash
    run before the pipe or the row splits (MD056), which is why `_escape_cell_pipes`
    owns it rather than a blanket replace.

    Known, inherent loss: GFM consumes ONE backslash from every `\|` escape, so a
    source backslash that immediately precedes a pipe is not recoverable from the
    rendered cell. `tests/test_audit_doc_pins.py` pins that boundary rather than
    claiming a byte-exact round-trip the format cannot deliver.
    """
    text = _escape_cell_pipes(" ".join(str(text).split()))
    if not text:
        return ""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    # A fence placed directly against a backtick in the text MERGES with it:
    # `code_span("`x")` would open with a three-run and close with a two-run, which
    # is unbalanced and renders as literal text. CommonMark removes one space from
    # each side only when the content has a space on BOTH sides, so padding
    # symmetrically separates the runs without altering the content.
    if text.startswith("`") or text.endswith("`"):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def scan_shell(path: Path) -> list[dict]:
    rel = str(path.relative_to(REPO))
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        doc = next((t.rstrip(";,)") for t in
                    line.replace('"', " ").replace("'", " ").split()
                    if t.rstrip(";,)").lower().endswith(DOC_SUFFIXES)
                    # A temp path ($RUNNER_TEMP/…, $STUB_TMP/…) is an artifact the test
                    # WROTE and then graded — that is product output, not a document
                    # pin, so it must never enter the population.
                    and not t.startswith(("$", "/", "~"))), None)
        if not doc:
            continue
        if "grep" in stripped:
            rows.append({"file": rel, "line": i, "test": "<shell>", "document": doc,
                         "kind": "grep", "asserts": stripped[:120]})
        elif "[[" in stripped or "assert" in stripped:
            rows.append({"file": rel, "line": i, "test": "<shell>", "document": doc,
                         "kind": "shell-assert", "asserts": stripped[:120]})
    return rows


def repo_files(restrict: list[str]) -> list[Path]:
    if restrict:
        return [REPO / r for r in restrict if (REPO / r).is_file()]
    out = subprocess.run(
        ["git", "ls-files", "tests/test_*.py", "tests/*_test.py",
         ".github/scripts/*.sh", ".ci-checks/*.sh"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    return [REPO / f for f in out]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--by-file", action="store_true")
    args = parser.parse_args(argv)

    tracked = tracked_paths()
    tracked_set = set(tracked)

    rows: list[dict] = []
    for path in repo_files(args.paths):
        if path.suffix == ".py":
            rows += scan_python(path, tracked, tracked_set)
        elif path.suffix == ".sh":
            rows += scan_shell(path)
    rows.sort(key=lambda r: (r["file"], r["line"]))

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    if args.by_file:
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["file"]] = counts.get(row["file"], 0) + 1
        for file in sorted(counts, key=lambda f: (-counts[f], f)):
            print(f"{counts[file]:5d}  {file}")
        print(f"\n{len(rows)} rows across {len(counts)} files")
        return 0

    print("| file:line | test | asserts | document | kind |")
    print("|---|---|---|---|---|")
    for row in rows:
        where = code_span(f"{row['file']}:{row['line']}")
        print(f"| {where} | {code_span(row['test'])} "
              f"| {code_span(row['asserts'])} | {code_span(row['document'])} | {row['kind']} |")
    print(f"\n{len(rows)} rows across {len({r['file'] for r in rows})} files")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
