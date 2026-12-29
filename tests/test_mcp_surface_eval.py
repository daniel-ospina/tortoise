"""The MCP surface eval — drives `evals/mcp-surface/cases.py` over the real transport.

What this proves that `test_mcp_http.py` does not: that file proves the ADVERTISED
surface equals the SERVED one. This one asks the other question — **does each tool
answer correctly** — one line per tool, against the existing seeded fixture (it is
imported, not rebuilt, so there is one seed and one transport in this repo).

⛔ WHAT THIS IS NOT — and where the deeper row lives. `test_13036_capstone_v2.py` is
the per-arm DEPTH row over the same fixture: it drives 26 of the 29 live tools
`door.call` by `door.call` and records the other 3 in `UNDRIVEN`, each probed for the
`-32004` tenant-door refusal (measured at this head: 26 driven + 3 `UNDRIVEN` = 29).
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


def _lookup(obj, dotted, seed=None):
    """Walk `obj` by a dotted path; an integer segment indexes a list, `#` is its length.

    A `?key=value` segment **selects** instead of indexing: it takes the ONE row
    of a list whose `key` equals `value`, and refuses otherwise. That is the
    ordinal-free form for a collection whose ORDER the tool's contract does not
    pin — `_list_sources` orders by `points DESC`, so two rows tied at 0 points
    come back in whatever order the engine chooses, and an `0.` pin grades that
    choice rather than the row the line is about (#15717 leg 3). Prefer it
    whenever the `why` line names a *row* ("the seeded source") rather than a
    *position* ("the best hit").

    ⛔ THE SELECTOR IS FAIL-CLOSED ON BOTH ENDS. No matching row raises
    `LookupError` — never a silent fallback to element 0, which would turn every
    future payload change into a pass. And a key shared by MORE THAN ONE row
    raises too: `picked[0]` on an ambiguous key is the collection's order wearing
    a selector's clothes, i.e. the same defect one level in (#15717 review round
    1, raised independently by both reviewers). Add a discriminator; do not let
    the engine choose.

    ⛔ The path is split on `.` FIRST and each segment is then `_fill`-ed, so a
    selector VALUE may itself contain dots — which is what lets the identity
    field be the key (`?url=@source@`) instead of a short proxy such as
    `sourceKind`, whose uniqueness is the caller's assumption rather than the
    seed's guarantee.
    """
    for raw in dotted.split("."):
        part = _fill(raw, seed) if seed is not None else raw
        if part.startswith("?"):
            key, _, wanted = part[1:].partition("=")
            if not isinstance(obj, list):
                raise TypeError(
                    f"{dotted!r}: '?{key}=' selects from a list, got "
                    f"{type(obj).__name__} — write the list segment first")
            picked = [row for row in obj
                      if isinstance(row, dict) and row.get(key) == wanted]
            if not picked:
                raise LookupError(
                    f"{dotted!r}: no row with {key}={wanted!r} in {obj!r}"[:500])
            if len(picked) > 1:
                raise LookupError(
                    f"{dotted!r}: {key}={wanted!r} names {len(picked)} rows — "
                    f"this selector must name exactly one; add a discriminator "
                    f"(rows: {picked!r})"[:500])
            obj = picked[0]
        elif part == "#":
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


def test_lookup_selector_names_a_row_not_a_position():
    """`?key=value` is the ordinal-free `expect` form (#15717 leg 3).

    The gate this pins is the one that made the eval red: a positional path grades
    the row's ORDER, so a legitimate new row at position 0 reads as a contract
    change. A selector names the row — and it is fail-closed on BOTH ends, the
    review round 1 finding both reviewers raised independently: an ABSENT row must
    not fall back to element 0, and an AMBIGUOUS key must not silently take
    `picked[0]`, which is the collection's order again.
    """
    rows = [
        {"url": "decision:1a25d5aa461-17cf586b1526", "sourceKind": "document"},
        {"url": "https://example.test/a", "sourceKind": "web"},
    ]
    assert _lookup(rows, "?sourceKind=web.url") == "https://example.test/a"
    assert _lookup(rows, "0.url") == "decision:1a25d5aa461-17cf586b1526", (
        "the positional path names whatever is FIRST — the row that made #15717 red")
    with pytest.raises(LookupError):
        _lookup(rows, "?sourceKind=batch.url")
    with pytest.raises(TypeError):
        _lookup({"sourceKind": "web"}, "?sourceKind=web.url")

    # a marker in a selector VALUE is filled AFTER the path is split, so a URL's
    # own dots do not shred the path — this is what makes identity the key
    two_web = [*rows, {"url": "https://other.test/b", "sourceKind": "web"}]
    seed = {"source": "https://other.test/b"}
    assert _lookup(two_web, "?url=@source@.sourceKind", seed) == "web"
    with pytest.raises(LookupError):
        _lookup(two_web, "?sourceKind=web.url")  # ambiguous: refuses, never picked[0]


@pytest.mark.parametrize("case", CASES, ids=[c["tool"] for c in CASES])
def test_the_tool_answers_what_its_contract_states(seeded, case, monkeypatch):
    if case["tool"] == "tortoise_ingest":
        # Exercise extraction deterministically even on workers without provider keys.
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    door, seed, _sdk = seeded
    status, out = door.call(case["tool"], _fill(case["args"], seed))

    assert status == 200, f"{case['tool']}: transport status {status}, not a tool answer: {out!r}"
    assert case["expect"], f"{case['tool']}: a line with no `expect` asserts nothing"
    for dotted, wanted in case["expect"].items():
        got = _lookup(out, dotted, seed)
        assert got == _fill(wanted, seed), (
            f"{case['tool']}: expected {dotted}={wanted!r}, got {got!r}\n"
            f"  why this line exists: {case['why']}\n  answer was: {out!r}"[:2000])


def test_every_live_tool_has_a_line():
    """The accounting line: 29 tools in the registry, 29 lines in the table.

    A tool added without a line fails HERE — the surface cannot grow past this
    row — and so does a line whose tool was renamed away."""
    declared = {c["tool"] for c in CASES}
    assert declared == LIVE_TOOLS and len(CASES) == len(LIVE_TOOLS), (
        f"table and registry disagree — missing: {sorted(LIVE_TOOLS - declared)}, "
        f"stale: {sorted(declared - LIVE_TOOLS)}, lines: {len(CASES)}")
