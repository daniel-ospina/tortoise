"""MCP decision closure must preserve selections across incomplete writes."""
from __future__ import annotations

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

    monkeypatch.setattr(TortoiseSDK, "link_entities", failed_link)
    assert "error" in conclude()
    assert state() == (None, [])

    sdk.link_entities("selectedIn", first, decision)
    prior = state()
    assert prior[0] and prior[1] == [[first, "consideredIn"], [first, "selectedIn"]]
    assert "error" in conclude()
    assert state() == prior
