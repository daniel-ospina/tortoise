"""#15429: a search result row is the WIRE shape, never `properties(n)`.

Every Point-row read on the search door shipped the node's STORED VECTOR: each row
carried its 384-float ``embedding`` array plus the vector's bookkeeping
(``embedding_verbatim``, ``embeddingText``, ``embedding_width``, …). Measured
2026-12-06 on the hosted graph — ~5 vectors in a page the caller never asked for.

Two costs, both paid on EVERY search: a large useless token bill, and a disclosure
of a derived representation of the stored text to a caller who asked for text. It
is also what made #15429's wrong-answer page unreadable rather than merely wrong.

Pinned here: the vector family does not reach a served row on ANY of the
boundaries the search door serves Point rows through —

  * ``list_knowledge(kind="claim")`` and ``search_knowledge(mode="full_text")`` —
    ONE seam, because `full_text` is a delegation, which is why the two approved
    names for that read cannot disagree;
  * ``search_knowledge(mode="tag")``;
  * the deprecated ``tortoise_query_points_by_tag`` alias, which is the other door
    those same accessor rows leave by.

⛔ A DOUBLE graph is enough here, and it is the honest grain: the defect is not
what Cypher returns, it is what LEAVES the door, and the served row is exactly what
these cases assert. The row the double returns DOES carry the vector, so a
projection that stopped being applied reds them — they cannot pass vacuously. That
the vector stays ON THE NODE is the write path's business: `_drop_vector_props` is
a wire projection, not a write change.

⛔ The expected property set is spelled HERE rather than imported from
`_ROW_VECTOR_PROPS`: importing the implementation's own list would grade only that
the projection was called, not what it removes — so shrinking the constant would
leave the suite green while the vectors came back.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


#: A 384-float vector — the width #15429 measured on the hosted graph.
VECTOR = [round(0.001 * i, 6) for i in range(384)]

#: One row in the shape `properties(n)` returns, vectors and all.
ROW = {
    "id": "p-15429",
    "content": "Fenwicklow deploys staging to production every Tuesday.",
    "pointKind": "claim",
    "status": "live",
    "createdAt": "2026-12-06T09:00:00Z",
    "embedding": VECTOR,
    "embeddingText": "Fenwicklow deploys staging to production every Tuesday.",
    "embedding_width": "f32",
    "embedding_verbatim": True,
}


def _vector_leaks(row: dict) -> list[str]:
    """Every property on `row` that is a stored vector or its bookkeeping."""
    return sorted(k for k in row if k.startswith("embedding"))


def _assert_wire_row(row: dict, door: str) -> None:
    leaks = _vector_leaks(row)
    assert not leaks, (
        f"{door} served the stored vector to the caller: {leaks} on {sorted(row)}. "
        "384 floats ride every search reply (#15429) — a token cost on every call "
        "and a disclosure of a derived representation of the stored text.")
    # The non-vacuous half: the row really is the point, not an empty stub.
    assert row.get("id") == "p-15429" and row.get("content"), (
        f"{door} served no usable row at all, so the assertion above graded "
        f"nothing: {row!r}")


class _Graph:
    """The three reads the door makes: the page's count, its rows, and the tag accessor."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def query(self, cypher: str, params: dict | None = None):
        class _Result:
            def __init__(self, result_set):
                self.result_set = result_set

        if "count(n)" in cypher:
            return _Result([[len(self._rows)]])
        return _Result([[dict(r)] for r in self._rows])


class _Proj:
    def __init__(self, rows: list[dict]) -> None:
        self.g = _Graph(rows)


@pytest.fixture(autouse=True)
def _stdio_transport():
    """`_safe` fails CLOSED when no transport mode is set (#236), which would make
    the alias case measure the gate instead of the door. `test_mcp_server.py` sets
    the same mode for the same reason."""
    from tortoise.mcp_auth import _transport_mode

    token = _transport_mode.set("stdio")
    try:
        yield
    finally:
        _transport_mode.reset(token)


@pytest.fixture
def door(monkeypatch):
    """The REAL shipped SDK/alias, over a graph that returns a vector-bearing row.

    The accessors are NOT doubled: `list_knowledge`, `search_knowledge` and the tag
    accessor all run their shipped code, so the binding under test is the code's —
    a double for the door would implement the arm and decide the answer itself.
    """
    from tortoise import mcp_server
    from tortoise import sdk as sdk_module

    sdk = object.__new__(sdk_module.TortoiseSDK)
    sdk._get_proj = lambda: _Proj([ROW])  # type: ignore[method-assign]
    monkeypatch.setattr(sdk_module, "_ledger_record", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_server, "_ledger_record_page", lambda *a, **kw: None)
    return sdk


def test_the_raw_row_this_fixture_serves_would_leak(door):
    """The premise, asserted rather than assumed: the row DOES carry the vector.

    Without this the two cases below pass on a fixture that never had a vector to
    leak — the vacuous shape that let this defect ship.
    """
    raw = door._query_points_by_tag("staging")
    assert raw and _vector_leaks(raw[0]), (
        f"the fixture no longer carries a stored vector, so the wire-shape cases "
        f"below grade nothing: {raw!r}")


def test_the_exact_read_serves_no_vector(door):
    """`list_knowledge(kind="claim")` and `search_knowledge(mode="full_text")` are
    the same read, so neither may serve a vector."""
    listed = door.list_knowledge(kind="claim", limit=5)
    assert listed["results"], "the claim read served nothing, so it grades nothing"
    _assert_wire_row(listed["results"][0], "list_knowledge(kind='claim')")

    exact = door.search_knowledge(mode="full_text", limit=5)
    assert exact["results"], "the exact read served nothing, so it grades nothing"
    _assert_wire_row(exact["results"][0], "search_knowledge(mode='full_text')")


def test_the_tag_reads_serve_no_vector(door):
    """The tag PAGE and the deprecated tag alias read the same accessor, so a leak
    fixed on one of them is not fixed."""
    page = door.search_knowledge(mode="tag", tag="staging")
    assert page["results"], "the tag page served nothing, so it grades nothing"
    _assert_wire_row(page["results"][0], "search_knowledge(mode='tag')")

    from tortoise.mcp_server import tortoise_query_points_by_tag

    alias = tortoise_query_points_by_tag("staging")
    assert alias, "the tag alias served nothing, so it grades nothing"
    _assert_wire_row(alias[0], "tortoise_query_points_by_tag")
