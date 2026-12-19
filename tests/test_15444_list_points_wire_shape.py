"""#15444: hosted `GET /v1/points` serves the WIRE shape, never `properties(n)`.

#15429 removed the stored vector family from the search door's Point rows. The
REST list route builds its rows from the same ``RETURN properties(n)`` and
appended them verbatim, changing only ``pointKind`` → ``kind`` — so a page of
Points shipped N × 384 floats (plus the vector's bookkeeping) to a caller who
asked for text: a token cost on the highest-row-count read and a disclosure of a
derived representation of the stored text.

Pinned here: the list route projects every row through the same rule the search
door uses, so no ``embedding*`` key reaches a response row, while the row remains
the usable Point it was (and the ``kind`` rename survives).

The graph is a DOUBLE on purpose: the defect is what LEAVES the door, and the
row the double returns carries the vector, so a projection that stopped being
applied reds this test — it cannot pass vacuously.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


#: A 384-float vector — the width #15444 names on the hosted graph.
VECTOR = [round(0.001 * i, 6) for i in range(384)]

#: One `properties(n)` row, vectors and all. Only real NODE properties are here:
#: the rest of the vector family is journal-only metadata that the projection
#: forbids on a node.
ROW = {
    "id": "p-15444",
    "content": "Fenwicklow ships the list route without its stored vector.",
    "pointKind": "claim",
    "status": "live",
    "createdAt": "2026-12-06T09:00:00Z",
    "embedding": VECTOR,
    "embeddingText": "Fenwicklow ships the list route without its stored vector.",
    "embedding_verbatim": True,
}


class _Graph:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.seen_rows: list[list] | None = None

    def query(self, cypher: str, params: dict | None = None):
        class _Result:
            def __init__(self, result_set):
                self.result_set = result_set

        return _Result([[dict(r), ["Point"]] for r in self._rows])


class _Proj:
    def __init__(self, rows: list[dict]) -> None:
        self.g = _Graph(rows)


class _Sdk:
    def __init__(self, proj: _Proj) -> None:
        self._proj = proj

    def _get_proj(self) -> _Proj:
        return self._proj


def _serve_list(monkeypatch, rows: list[dict]) -> dict:
    """Drive the REAL shipped `list_points` handler over a graph of `rows`."""
    from tortoise import hosted_api

    proj = _Proj(rows)

    async def _patched_sdk(_org, **_kw):
        return _Sdk(proj)

    async def _inline(fn, **_kw):
        return fn()

    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", _patched_sdk)
    monkeypatch.setattr(hosted_api, "_read_offload", _inline)
    return asyncio.run(hosted_api.list_points(
        kind=None, tag=None, limit=50, org={"legacy_full_access": True}))


def _vector_leaks(row: dict) -> list[str]:
    return sorted(k for k in row if k.startswith("embedding"))


def test_the_list_route_serves_no_vector(monkeypatch):
    """Every served row is the wire shape: no vector family, still a usable Point."""
    # The premise, asserted rather than assumed: the graph row DOES carry the
    # vector, so a projection that stopped being called would leak it and red.
    assert _vector_leaks(ROW), "the fixture no longer carries a stored vector"

    body = _serve_list(monkeypatch, [ROW])
    assert body["points"], "the list route served nothing, so it grades nothing"
    served = body["points"][0]

    leaks = _vector_leaks(served)
    assert not leaks, (
        f"GET /v1/points served the stored vector to the caller: {leaks} on "
        f"{sorted(served)}. 384 floats ride every list row (#15444) — a token "
        "cost and a disclosure of a derived representation of the stored text.")

    # The non-vacuous half: the row is still the Point, with the REST rename.
    assert served.get("id") == "p-15444" and served.get("content"), (
        f"the list route served no usable row at all: {served!r}")
    assert served.get("kind") == "claim" and "pointKind" not in served, (
        f"the list route lost its pointKind → kind rename: {served!r}")
