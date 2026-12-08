"""The MCP surface eval — drives `evals/mcp-surface/cases.py` over the real transport.

What this proves that `test_mcp_http.py` does not: that file proves the ADVERTISED
surface equals the SERVED one. This one asks the other question — **does each tool
answer correctly** — one line per tool, against the existing seeded fixture (it is
imported, not rebuilt, so there is one seed and one transport in this repo).

⛔ WHAT THIS IS NOT — and where the deeper row lives. `test_13036_capstone_v2.py` is
the per-arm DEPTH row over the same fixture: it drives 25 of the 28 live tools
`door.call` by `door.call` and records the other 3 in `UNDRIVEN`, each probed for the
`-32004` tenant-door refusal (measured at this head: 25 driven + 3 `UNDRIVEN` = 28).
That row's own `answered:` figure is one lower again (24/28) because `approve_merge`
is DRIVEN and answers a documented refusal — driven and answered are different counts.
This file is the coarse per-TOOL contract index over it — one line per tool, the
cheapest assertion that still names the tool and its answer, so a contract change
that moves a payload reds HERE first and with the tool's name. They are not two
copies of one behaviour: V2 asserts each discriminator arm separately and can afford
several cases per tool; this table cannot, and says so in each `why`. ⛔ A future
contract change must update BOTH — the per-arm depth in V2 and the one line here —
and the overlap is deliberate, not drift: it is the only way the coarse table stays
complete while the depth row stays cheap to run on every `core`-selected PR.

Two assertions, no third: every line's `expect` holds, and the table covers the
live registry exactly (`TOOL_REGISTRY`), so tool #28 fails here until it gets a
line. A failure names the tool, and it means one of two things, which the `why`
line distinguishes: the tool stopped answering what its contract states, or the
contract changed and the line is now stale.

A red here is NOT "the transport rejected the call" — a refusal is a valid answer
and three tools' correct answer IS a refusal (`-32004`, HTTP-excluded by design).
The runner asserts the answer as returned, whatever it says.
"""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

# 67: TORTOISE_SECRET_PEPPER is mandatory for auth module import.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import pytest

# The seeded fixture is REUSED, never rebuilt (#13036 amendment): one seed for the
# capstone row and for this table, so the two cannot drift into different worlds.
# Aliased and re-exported so the fixture is not shadowed by each test's parameter.
from tests.test_13036_capstone_v2 import seeded as _capstone_seeded
from tortoise.tool_registry import TOOL_REGISTRY

seeded = _capstone_seeded

_CASES_PATH = Path(__file__).resolve().parents[1] / "evals" / "mcp-surface" / "cases.py"


def _load_cases():
    """The table lives in `evals/` (a directory, not a package — hence the loader)."""
    spec = importlib.util.spec_from_file_location("mcp_surface_cases", _CASES_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CASES


CASES = _load_cases()
_MARKER = re.compile(r"@[A-Za-z0-9_.]+@")
LIVE_TOOLS = frozenset(t.name for t in TOOL_REGISTRY)


def _lookup(obj, dotted):
    """Walk `obj` by a dotted path; an integer segment indexes a list, `#` is its length."""
    for part in dotted.split("."):
        if part == "#":
            obj = len(obj)
        elif isinstance(obj, list):
            obj = obj[int(part)]
        else:
            obj = obj[part]
    return obj


def _fill(obj, seed):
    """Replace `@dotted.seed.path@` in an argument, an expectation or a path.

    A marker may be the whole string (`"@claim@"` — an id) or embedded in wording
    (`"Point '@claim@' is not a candidate"` — a refusal that names the id it got),
    because a refusal's exact text is part of its contract.
    """
    if isinstance(obj, str):
        for marker in _MARKER.findall(obj):
            obj = obj.replace(marker, str(_lookup(seed, marker[1:-1])))
        return obj
    if isinstance(obj, list):
        return [_fill(i, seed) for i in obj]
    if isinstance(obj, dict):
        return {k: _fill(v, seed) for k, v in obj.items()}
    return obj


@pytest.mark.parametrize("case", CASES, ids=[c["tool"] for c in CASES])
def test_the_tool_answers_what_its_contract_states(seeded, case):
    door, seed, _sdk = seeded
    status, out = door.call(case["tool"], _fill(case["args"], seed))

    assert status == 200, f"{case['tool']}: transport status {status}, not a tool answer: {out!r}"
    assert case["expect"], f"{case['tool']}: a line with no `expect` asserts nothing"
    for dotted, wanted in case["expect"].items():
        got = _lookup(out, _fill(dotted, seed))
        assert got == _fill(wanted, seed), (
            f"{case['tool']}: expected {dotted}={wanted!r}, got {got!r}\n"
            f"  why this line exists: {case['why']}\n  answer was: {out!r}"[:2000])


def test_every_live_tool_has_a_line():
    """The accounting line: 28 tools in the registry, 28 lines in the table.

    A tool added without a line fails HERE — the surface cannot grow past this
    row — and so does a line whose tool was renamed away."""
    declared = {c["tool"] for c in CASES}
    assert declared == LIVE_TOOLS and len(CASES) == len(LIVE_TOOLS), (
        f"table and registry disagree — missing: {sorted(LIVE_TOOLS - declared)}, "
        f"stale: {sorted(declared - LIVE_TOOLS)}, lines: {len(CASES)}")
