"""A refused participation edge must never yield a successful decision menu."""
from __future__ import annotations

import pytest

from tortoise.exceptions import WriteNotLandedError


@pytest.fixture
def sdk(sdk_factory):
    client = sdk_factory()
    try:
        yield client
    finally:
        client.close()


def _refuse_menu_edge(sdk, monkeypatch, option):
    refused = []
    create = sdk._create_edge

    def write(relation, from_id, to_id):
        if relation == "consideredIn" and from_id == option:
            refused.append(to_id)
            return {"created": False}
        return create(relation, from_id, to_id)

    monkeypatch.setattr(sdk, "_create_edge", write)
    return refused


def _assert_menu_error(exc, option_id, decision_id):
    assert exc.edge == ("consideredIn", option_id, decision_id)
    assert exc.point_id == decision_id
    assert exc.record == "EdgeAdded"
    assert exc.record_committed is False
    message = str(exc)
    assert "consideredIn" in message and option_id in message and decision_id in message
    assert "may already have committed" in message
    assert "do NOT blindly re-issue the whole operation" in message
    assert "Inspect existing graph/record state" in message
    assert "repair only the missing link(s) before retrying" in message
    assert "journal" not in message.lower()
    assert "re-issue-safe" not in message
    assert "the write was not applied, so re-issue it" not in message


@pytest.mark.parametrize("choice", [None, 0])
def test_second_menu_edge_refused_before_selection(sdk, monkeypatch, choice):
    ids = [
        sdk.create_entity("object", name, objectKind="WorkItem")["node"]["id"]
        for name in ("Rail", "Road")
    ]
    refused = _refuse_menu_edge(sdk, monkeypatch, ids[1])
    with pytest.raises(WriteNotLandedError) as exc_info:
        sdk._write_question([], [], option_entities=ids, choice=choice)
    (decision,) = refused
    _assert_menu_error(exc_info.value, ids[1], decision)
    assert not sdk._get_proj().g.ro_query(
        "MATCH (:Object {id:$id})-[:selectedIn]->(:Event) RETURN 1",
        params={"id": ids[0]},
    ).result_set


def test_selection_cannot_silently_skip_menu_repair(sdk, monkeypatch):
    decision = sdk._write_question(["Rail"], [])["decision_id"]
    option = sdk.create_entity("object", "Road", objectKind="WorkItem")["node"]["id"]
    _refuse_menu_edge(sdk, monkeypatch, option)
    with pytest.raises(WriteNotLandedError) as exc_info:
        sdk.link_entities("selectedIn", option, decision)
    _assert_menu_error(exc_info.value, option, decision)


def test_resident_menu_includes_every_ranked_candidate(sdk):
    result = sdk._write_question(["Rail", "Road", "Water"], [], choice=0)
    decision = result["decision_id"]
    rows = sdk._get_proj().g.ro_query(
        "MATCH (o)-[:consideredIn]->(:Event {id:$id}) RETURN o.id",
        params={"id": decision},
    ).result_set
    assert sorted(row[0] for row in rows) == sorted(result["option_ids"])
    ranked = sdk.rank_options(decision)
    assert {row["option_id"] for row in ranked["options"]} == set(result["option_ids"])
