#!/usr/bin/env python3
"""Select test files carrying ``record_postgres`` markers via AST (zero imports).

Used by the ``test-record-postgres`` job in ``.github/workflows/python-ci.yml``
so routine PRs register PostgreSQL record legs with ``@pytest.mark.record_postgres``
(or module-level ``pytestmark = pytest.mark.record_postgres``) without editing
the human-gated workflow file, and without importing unrelated test modules that
require optional extras (e.g. ``[embeddings]`` / ``torch``) absent from the
``[test,postgres]`` venv.

Ordering contract:
- Matched files are emitted in deterministic sorted POSIX relative order.
- ``tests/test_9567_record_capstone.py`` is always emitted strictly last because
  its D10 policy drill re-applies the tenancy migration last.
- Fails closed (non-zero exit) if zero files match or if the required capstone
  file is missing from the matched set.
- With ``--exclude-capstone``, still asserts that the capstone carries
  ``record_postgres`` (fail-closed) and omits it from stdout so callers that
  pass ``tests/test_9567_record_capstone.py`` explicitly at the tail of the
  ``pytest`` argv do not collect it twice.
"""
from __future__ import annotations

import sys

# #5128: refuse a <3.12 interpreter before the imports below — a module-level
# 3.11+-only import would fail first and unattributed (D9 shape).
if sys.version_info < (3, 12):  # noqa: UP036 — intentional RUNTIME guard
    raise SystemExit(
        f"tools/select_record_postgres_tests.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        f"`uv run python tools/select_record_postgres_tests.py`"
    )

import argparse
import ast
import warnings
from pathlib import Path

CAPSTONE_REL_PATH = "tests/test_9567_record_capstone.py"
MARKER_NAME = "record_postgres"


def _expr_references_marker(node: ast.AST, marker_name: str = MARKER_NAME) -> bool:
    """Return True iff an AST expression references ``*.mark.<marker_name>``."""
    for sub in ast.walk(node):
        if (
            isinstance(sub, ast.Attribute)
            and sub.attr == marker_name
            and isinstance(sub.value, ast.Attribute)
            and sub.value.attr == "mark"
        ):
            return True
    return False


def file_has_record_postgres_marker(path: Path) -> bool:
    """Inspect a test file via AST for module-level or decorator ``record_postgres`` marks."""
    try:
        source = path.read_text(encoding="utf-8")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False

    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "pytestmark"
                    and _expr_references_marker(node.value)
                ):
                    return True
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "pytestmark"
            and node.value is not None
            and _expr_references_marker(node.value)
        ):
            return True

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for dec in node.decorator_list:
                if _expr_references_marker(dec):
                    return True
    return False


def select_record_postgres_files(
    repo_root: Path,
    *,
    capstone_rel: str = CAPSTONE_REL_PATH,
    exclude_capstone: bool = False,
) -> list[str]:
    """Return deterministic POSIX relative test paths with capstone strictly last."""
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        raise RuntimeError(f"tests directory not found under {repo_root}")

    matched: list[str] = []
    for candidate in sorted(tests_dir.rglob("test_*.py")):
        if not candidate.is_file():
            continue
        if file_has_record_postgres_marker(candidate):
            matched.append(candidate.relative_to(repo_root).as_posix())

    if not matched:
        raise RuntimeError(
            f"no test files carrying pytest.mark.{MARKER_NAME} found under {tests_dir}"
        )
    if capstone_rel not in matched:
        raise RuntimeError(
            f"required capstone file {capstone_rel!r} is missing pytest.mark.{MARKER_NAME}"
        )

    ordered = [p for p in matched if p != capstone_rel]
    if not exclude_capstone:
        ordered.append(capstone_rel)
    return ordered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Emit test files carrying pytest.mark.record_postgres via AST."
    )
    parser.add_argument(
        "repo_root",
        nargs="?",
        default=str(Path(__file__).resolve().parent.parent),
        help="Repository root directory (default: parent of tools/).",
    )
    parser.add_argument(
        "--exclude-capstone",
        action="store_true",
        help=(
            "Still verify tests/test_9567_record_capstone.py is marked, then omit it "
            "from stdout so callers passing it explicitly at the tail do not duplicate it."
        ),
    )
    args = parser.parse_args(argv)
    try:
        selected = select_record_postgres_files(
            Path(args.repo_root).resolve(),
            exclude_capstone=args.exclude_capstone,
        )
    except RuntimeError as exc:
        print(f"select_record_postgres_tests: {exc}", file=sys.stderr)
        return 1
    for rel in selected:
        print(rel)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
