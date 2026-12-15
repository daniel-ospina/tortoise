"""Narrow selection of the hosted ``GET /v1/search`` route's read call.

Shared by ``tests/test_14192_read_wave_tool.py`` and
``tests/test_rerank_pool.py``.  The hosted route may call
``sdk._tortoise_fts_query`` directly, in a lambda, or inside a local helper
nested in the route; the selection is by the module-level route's registered
path (``/v1/search``) and walks the whole route subtree, so it does not depend
on a local helper's name and cannot grant another endpoint's bare function
name.  Callers count the returned reads before granting anything.
"""
from __future__ import annotations

import ast

_READ_NAMES = ("tortoise_fts_query", "_tortoise_fts_query")


def _is_search_route_decorator(decorator: ast.AST) -> bool:
    if not isinstance(decorator, ast.Call) or not decorator.args:
        return False
    arg = decorator.args[0]
    return isinstance(arg, ast.Constant) and arg.value == "/v1/search"


def is_read_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = (getattr(node.func, "attr", None)
            or getattr(node.func, "id", None))
    return name in _READ_NAMES


def search_route(tree: ast.AST) -> ast.FunctionDef | ast.AsyncFunctionDef:
    """The unique module-level ``/v1/search`` route definition."""
    routes = [
        node for node in getattr(tree, "body", ())
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(_is_search_route_decorator(d) for d in node.decorator_list)
    ]
    assert len(routes) == 1, (
        f"expected exactly one module-level `/v1/search` route, found {len(routes)}")
    return routes[0]


def search_route_reads(tree: ast.AST) -> list[ast.Call]:
    """Every read call in the search route, including nested definitions."""
    route = search_route(tree)
    return [node for node in ast.walk(route) if is_read_call(node)]


def single_search_route_read(tree: ast.AST) -> ast.Call:
    calls = search_route_reads(tree)
    assert len(calls) == 1, (
        f"`/v1/search` route holds {len(calls)} read calls — expected exactly one")
    return calls[0]
