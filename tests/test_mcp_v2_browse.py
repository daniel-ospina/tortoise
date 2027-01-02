"""HTTP regression coverage for browsing points and checking source passages."""
from __future__ import annotations

import pytest

from tests.test_13036_capstone_v2 import seeded as seeded


def test_browse_populations_include_ended_points(seeded):
    door, ids, _ = seeded
    ended = ids["claim2"]
    _, retracted = door.call("tortoise_admin_tool", {
        "name": "retract_entity", "arguments": {"id": ended},
    })
    assert retracted["status"] == "retracted"

    def browse(**kwargs):
        _, page = door.call("tortoise_search", kwargs)
        return [row["id"] for row in page["results"]]

    current = set(browse())
    assert ids["claim"] in current and ended not in current
    assert browse(scope="history") == [ended]
    all_ids = browse(scope="all")
    assert set(all_ids) == current | {ended}
    assert browse(scope="all", offset=1, limit=2) == all_ids[1:3]


def test_browse_filters_by_the_same_confidence_as_text_search(seeded, monkeypatch):
    from tortoise import mcp_server
    usage = []
    monkeypatch.setattr(mcp_server, "_mcp_usage", usage.append)
    door, ids, _ = seeded
    _, search = door.call("tortoise_search", {"query": "calibrated"})
    match = next(r for r in search["results"] if r["id"] == ids["calibrated"])
    assert match["confidence_percent"] > 0
    _, page = door.call("tortoise_search", {"min_confidence": 0.05, "sort": "confidence"})
    scores = {r["id"]: r["confidence_percent"] for r in page["results"]}
    assert scores[ids["calibrated"]] == match["confidence_percent"]
    assert usage == ["memory_recall"]  # the search returned memories, browsing did not
    assert page["total"] == len(scores)
    assert list(scores.values()) == sorted(scores.values(), reverse=True)


def test_sourceless_claim_is_not_its_own_source_passage(seeded):
    door, ids, _ = seeded
    _, claim = door.call("tortoise_get", {
        "id_or_url": ids["calibrated"], "include_source_context": True,
    })
    assert claim["content"]
    assert claim["source_context"]["available"] is False
    assert "passage" not in claim["source_context"]


@pytest.mark.parametrize("scope", ["current", "all", "history"])
def test_filtered_browse_paginates_matches_across_sdk_pages(monkeypatch, scope):
    from types import SimpleNamespace

    from tortoise import mcp_v2, search_engine


    def listing(kind, *, limit, offset, **kwargs):
        rows = [{"id": str(i), "confidence": {200: .92, 201: 1.0}.get(i, .01)}
                for i in range(offset, min(offset + limit, 202))]
        return {"results": rows, "total": 202, "hasMore": offset + limit < 202}

    def history(query, *, scope, limit, **kwargs):
        assert query is None and scope == "history"
        return listing("claim", limit=limit, offset=0)["results"]

    sdk = SimpleNamespace(_list_knowledge=listing, search_knowledge=history,
                          _get_proj=lambda: SimpleNamespace(g=None))
    monkeypatch.setattr(mcp_v2, "_sdk", lambda: sdk)
    monkeypatch.setattr(mcp_v2, "_call", lambda fn, *args, **kw: fn(*args, **kw))
    monkeypatch.setattr(mcp_v2, "_transport_gate", lambda: None)
    monkeypatch.setattr(search_engine, "annotate_ep_batch", lambda *a, **kw: {})
    for offset in (0, 1):
        result = mcp_v2.tortoise_search(scope=scope, min_confidence=.9, sort="confidence", offset=offset, limit=1)
        assert "results" in result, result
        assert [row["id"] for row in result["results"]] == [str(201 - offset)]
        assert result["total"] == 2
        assert result["hasMore"] is (offset == 0)


def test_invalid_browse_page_is_refused_before_reading(seeded):
    door, _, _ = seeded
    for args in ({"scope": "history", "limit": 0},
                 {"scope": "all", "sort": "confidence", "limit": -1},
                 {"min_confidence": .01, "offset": -1}):
        _, reply = door.call("tortoise_search", args)
        assert "error" in reply and "results" not in reply
        assert ("offset" if "offset" in args else "limit") in reply["error"]
