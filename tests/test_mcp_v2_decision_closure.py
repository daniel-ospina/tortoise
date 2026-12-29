"""MCP decision closure must preserve selections across incomplete writes."""
from __future__ import annotations

from datetime import UTC, datetime

from tests.test_13036_capstone_v2 import seeded as _seeded

seeded = _seeded


def test_conclude_decision_preserves_prior_state_on_partial_failure(seeded, monkeypatch):
    from tortoise.sdk import TortoiseSDK

    door, ids, sdk = seeded
    decision = sdk.create_entity(
        "event", "Closure retry", eventKind="decision", status="live",
    )["node"]["id"]
    first, second = ids["object"], ids["topic_object"]

    def conclude():
        _, reply = door.call("tortoise_write_tool", {
            "name": "conclude_decision",
            "arguments": {"decision_id": decision, "option_ids": [first, second]},
        })
        return reply

    def state():
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[r:selectedIn|consideredIn]->(d:Event {id:$did}) "
            "RETURN s.id, type(r)", params={"did": decision}).result_set
        return sdk.get_entity(decision).get("endedAt"), sorted(rows)

    get = TortoiseSDK.get_entity
    link = TortoiseSDK.link_entities

    def unresolved(self, id_val, **kwargs):
        if id_val == second:
            return {"residency": "not-hot"}
        return get(self, id_val, **kwargs)

    def failed_link(self, relation, from_id, to_id, **kwargs):
        if from_id == second:
            return {"created": False}
        return link(self, relation, from_id, to_id, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(TortoiseSDK, "get_entity", unresolved)
        assert "error" in conclude()
        assert state() == (None, [])

    create_edge = TortoiseSDK._create_edge
    for failing, refused in ((first, False), (second, False), (second, True)):
        def fail_menu(self, relation, from_id, to_id, *, target=failing, refuse=refused):
            if relation == "consideredIn" and from_id == target:
                if refuse:
                    return {"created": False}
                raise ValueError("menu write failed after selection")
            return create_edge(self, relation, from_id, to_id)

        with monkeypatch.context() as patch:
            patch.setattr(TortoiseSDK, "_create_edge", fail_menu)
            assert "error" in conclude()
            assert state() == (None, [])
            assert not sdk._get_proj().g.ro_query(
                "MATCH (r:Event {decisionId:$did}) RETURN r.optionId",
                params={"did": decision}).result_set

    monkeypatch.setattr(TortoiseSDK, "link_entities", failed_link)
    assert "error" in conclude()
    assert state() == (None, [])

    sdk.link_entities("selectedIn", first, decision)
    prior = state()
    assert prior[0] and prior[1] == [[first, "consideredIn"], [first, "selectedIn"]]
    assert "error" in conclude()
    assert state() == prior


def test_decision_readings_follow_verified_close_only(seeded, monkeypatch):

    from tortoise.sdk import TortoiseSDK

    door, ids, sdk = seeded
    start = datetime.now(UTC).isoformat()
    decision = sdk.create_entity(
        "event", "Closure readings", eventKind="decision", status="live", startedAt=start,
    )["node"]["id"]
    options = [ids["object"], ids["topic_object"]]

    def readings():
        return sdk._get_proj().g.ro_query(
            "MATCH (r:Event {decisionId:$did}) RETURN r.optionId, r.startedAt",
            params={"did": decision}).result_set

    def conclude(**kw):
        return door.call("tortoise_write_tool", {
            "name": "conclude_decision",
            "arguments": {"decision_id": decision, "option_ids": options, **kw},
        })[1]

    get = TortoiseSDK.get_entity

    def fail_readback(self, id_val, **kw):
        row = get(self, id_val, **kw)
        if id_val == decision and row.get("endedAt"):
            raise ValueError("close readback failed")
        return row

    with monkeypatch.context() as patch:
        patch.setattr(TortoiseSDK, "get_entity", fail_readback)
        assert "error" in conclude()
    assert not sdk.get_entity(decision).get("endedAt")
    assert not readings()
    end = datetime.now(UTC).isoformat()
    reply = conclude(ended_at=end)
    assert reply["ended_at"] == end
    assert sorted(readings()) == sorted([[opt, end] for opt in options])
    assert conclude(ended_at=end)["ended_at"] == end
    assert sorted(readings()) == sorted([[opt, end] for opt in options])
    # Equivalent ISO spellings are retries. A different instant cannot
    # replace the timestamp of an already recorded set of readings.
    assert "error" not in conclude(ended_at=end.replace("+00:00", "Z"))
    conflict = conclude(ended_at=start)
    assert conflict["code"] == "invalid_arguments" and conflict["ended_at"] == end
    assert sdk.get_entity(decision)["endedAt"] == end
    assert sorted(readings()) == sorted([[opt, end] for opt in options])
