"""The shared `TestClient` quiesce seam must be DEFINED once and APPLIED where it is needed.

WHY THIS FILE EXISTS
--------------------
It is the one assertion rescued from `tests/test_8920_harness_pointer.py` when that file was
removed with the rest of the documentation-measuring pins (the #8920 pointer-resolution family:
it graded `tests.<module>.<symbol>` spellings written into production comments and docstrings,
and red whenever code moved). This test is NOT of that kind — it grades no prose, no `path:LINE`
citation and no word count. It asserts a code-shape invariant by NAME (the repo's own standard in
`docs/architecture/S2-DECISION-SEAM.md`, the "assertions by NAME" rule: never by line number, and
never by row ordinal — which is why that rule is cited here by name and not by `:line`): the helper
is DEFINED exactly once, its consumers IMPORT it, and each named fixture CALLS it.

THE DEFECT IT PINS
------------------
PR #8920 moved the `TestClient` background-work quiesce into `tests/_http_fixtures.py` as
`quiesce_testclient_background_work`. The reason it must be ONE shared helper rather than a
per-file copy is the #3472/#3505 overlap: a `TestClient(app)` entered under a monkeypatched fake
control plane still runs the lifespan's boot sweep, which records `metering_repair_period_bounds`
into `fake.rpc_calls`. A pin that reads `rpc_calls` by index therefore races the sweep (#4816, a
1-in-N flake that looked like a product defect — measured: a `PUT /v1/graphs/{graph_id}/packs`
answered `{"detail":"Unknown organization"}` with `hosted_api.py` byte-identical to `main`).

So: a per-consumer COPY silently stops being updated when `_lifespan` grows a new background
caller, and a fixture that LOSES its call silently returns to that 1-in-N flake. Both are invisible
without this check — the failing run looks like a flaky test, not like a missing call.

WHY THE ENUMERATION IS SAFE TO REMOVE A NAME FROM
-------------------------------------------------
`CONSUMER_FIXTURES` is a FIXTURE-granular list on purpose. A module-level check (does the module
import and call the seam somewhere?) stays green when a module keeps one quiescing fixture and
loses another — and the lost fixture's index pin goes back to the flake. A name that is dropped
here must have been shown to need no quiesce (no pin that reads `rpc_calls`); a name that is
renamed reds this test, which is the intended prompt to re-measure, not an obstacle.

Static: no network, no DB, no graph — it parses source.
"""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "tests"

SHARED_MODULE = "_http_fixtures"
HELPER = "quiesce_testclient_background_work"

#: The specific FIXTURE that must apply the seam, per consumer module. The index is the fixture
#: FUNCTION name; every one of these is where `TestClient(app)` is entered.
#: `test_export_delete.py` carries two (`sb_client` seeds, `reg_client` reads back);
#: `test_pack_state.py`'s `supabase_client` is the same shape; `sel_client` in
#: `test_pack_selection_by_graph.py` EXCLUSIVELY owns the store the entry's armed sweeps write;
#: `test_writer_inventory.py`'s `client` enters a real `TestClient(app)` under `FakeControlPlane`,
#: so the sweep lands in its `fake.rpc_calls` too — it simply never had a pin that noticed.
CONSUMER_FIXTURES: dict[str, tuple[str, ...]] = {
    "test_export_delete.py": ("sb_client", "reg_client"),
    "test_pack_state.py": ("supabase_client",),
    "test_pack_selection_by_graph.py": ("sel_client",),
    "test_writer_inventory.py": ("client",),
}

#: The consumer MODULES — the modules above, in a stable order, for the cheaper module-level half
#: of the check (does the module import the seam at all).
CONSUMERS = tuple(CONSUMER_FIXTURES)


def test_the_seam_is_defined_once_and_imported_by_its_consumers():
    shared = importlib.import_module(f"tests.{SHARED_MODULE}")
    assert callable(getattr(shared, HELPER, None)), (
        f"tests.{SHARED_MODULE}.{HELPER} must exist and be callable — "
        "tortoise/hosted_api.py records it as the canonical harness pattern"
    )

    define = re.compile(rf"^[ \t]*def[ \t]+{HELPER}[ \t]*\(", re.MULTILINE)
    definers = [
        path.name
        for path in sorted(TESTS_DIR.rglob("*.py"))
        if define.search(path.read_text(encoding="utf-8"))
    ]
    assert definers == [f"{SHARED_MODULE}.py"], (
        f"{HELPER} must be DEFINED exactly once (tests/{SHARED_MODULE}.py); "
        f"found definitions in {definers}. A per-consumer copy stops being "
        "updated when `_lifespan` grows a new background caller — the "
        "#3472/#3505 defect."
    )

    missing: list[str] = []
    for consumer in CONSUMERS:
        source = (TESTS_DIR / consumer).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = any(
            isinstance(node, ast.ImportFrom)
            and node.module == f"tests.{SHARED_MODULE}"
            and any(alias.name == HELPER for alias in node.names)
            for node in ast.walk(tree)
        )
        # AST, not a grep: a commented-out call, or a docstring code sample,
        # would satisfy a substring search and pass a fixture that imports the
        # seam and never applies it — the exact inert-patch shape this exists
        # to prevent.
        called = any(
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == HELPER)
                or (isinstance(node.func, ast.Attribute)
                    and node.func.attr == HELPER)
            )
            for node in ast.walk(tree)
        )
        if not imported or not called:
            missing.append(f"{consumer}: imported={imported} called={called}")
    assert not missing, (
        "these fixtures must IMPORT the shared quiesce and apply it:\n  "
        + "\n  ".join(missing)
    )

    # FIXTURE-granular half (a review caught the hole): the loop above is
    # satisfied by ONE call anywhere in the module, so a consumer that keeps
    # `reg_client`'s call and loses `sb_client`'s stays green — and that lost
    # fixture's index pin silently returns to the #4816 1-in-N flake. Each
    # named fixture must itself call the seam.
    unquiesced: list[str] = []
    for module, fixtures in CONSUMER_FIXTURES.items():
        tree = ast.parse((TESTS_DIR / module).read_text(encoding="utf-8"))
        bodies = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        for fixture in fixtures:
            node = bodies.get(fixture)
            if node is None:
                unquiesced.append(f"{module}:{fixture} — fixture not found")
                continue
            applies = any(
                isinstance(call, ast.Call)
                and (
                    (isinstance(call.func, ast.Name)
                     and call.func.id == HELPER)
                    or (isinstance(call.func, ast.Attribute)
                        and call.func.attr == HELPER)
                )
                for call in ast.walk(node)
            )
            if not applies:
                unquiesced.append(f"{module}:{fixture} — does not call {HELPER}")
    assert not unquiesced, (
        "these fixtures open `TestClient(app)` on a shared store and must each "
        "apply the quiesce themselves (a module-level call is not enough):\n  "
        + "\n  ".join(unquiesced)
    )
