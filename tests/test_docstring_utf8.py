"""CPython 3.14 can reject non-UTF-8 docstrings during compilation."""

from __future__ import annotations

import ast
from pathlib import Path


def test_package_docstrings_are_utf8() -> None:
    package = Path(__file__).resolve().parents[1] / "tortoise"
    for path in package.rglob("*.py"):
        source = path.read_bytes()
        compile(source, str(path), "exec")
        for node in ast.walk(ast.parse(source, filename=str(path))):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            doc = ast.get_docstring(node, clean=False)
            if doc is None:
                continue
            try:
                doc.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise AssertionError(f"{path}:{node.body[0].lineno}: {exc}") from exc

    from tortoise.hosted_api import capture_ingest_charge_bytes

    assert r"\ud800" in (capture_ingest_charge_bytes.__doc__ or "")
