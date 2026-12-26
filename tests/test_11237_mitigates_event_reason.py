"""#11237 — a MITIGATES whose ``src`` names an Event keeps its claim text.

The write path resolves a MITIGATES record's reason from its ``src`` ref through
``commit_ops._payload_point_content_by_id`` (capture) / ``hosted_api.
_point_content_by_id`` (hosted commit). Both looked only at ``payload.points``,
so a decision Event named as the mitigation's warrant fell back to its opaque
``ev_<sha>`` id: the graph stored ``[MITIGATION] ev_...`` and the claim the
mitigation was about was lost.
"""
from __future__ import annotations

from types import SimpleNamespace

from tortoise.commit_ops import (
    _payload_point_content_by_id,
    apply_payload_operators,
)
from tortoise.sdk import TortoiseSDK


def test_a_mitigates_warranted_by_an_event_keeps_the_event_text(tmp_path):
    sdk = TortoiseSDK(db_path=str(tmp_path / "t.db"))
    try:
        proj = sdk._get_proj()
        p1 = sdk._create_point("statement", "Risk: the lease can expire early")["id"]
        p2 = sdk._create_point("statement", "Consequence: a duplicate claim")["id"]
        event_text = "Decision: ship the grace period on the lease expiry check"
        ev_id = "ev_11237_mitigates_src"

        payload = {
            "points": [
                {"id": p1, "content": "Risk: the lease can expire early"},
                {"id": p2, "content": "Consequence: a duplicate claim"},
            ],
            "events": [{"id": ev_id, "content": event_text}],
        }
        ops = [
            {"op_type": "IMPL", "src": p1, "dst": p2},
            {
                "op_type": "MITIGATES",
                "src": ev_id,
                "target": {"src": p1, "dst": p2, "op_type": "IMPL"},
                "strength": 0.3,
            },
        ]
        apply_payload_operators(
            proj, sdk, ops,
            point_content_by_id=lambda pid: _payload_point_content_by_id(
                payload, pid),
        )
        rows = proj.g.query(
            "MATCH (o:Point {is_operator:true})-[:mitigated_by]->(m:Point) "
            "RETURN m.content").result_set
        contents = [r[0] for r in rows]
        assert len(contents) == 1, contents
        assert event_text in contents[0], contents
        assert ev_id not in contents[0], (
            "the mitigation reason must be the event's claim, never its id")
    finally:
        sdk.close()


def test_the_hosted_content_lookup_resolves_events_too():
    from tortoise.hosted_api import _point_content_by_id

    payload = SimpleNamespace(
        points=[SimpleNamespace(id="pt_1", content="a point")],
        events=[SimpleNamespace(id="ev_1", content="an event claim")],
    )
    assert _point_content_by_id(payload, "ev_1") == "an event claim"
    assert _point_content_by_id(payload, "pt_1") == "a point"
    assert _point_content_by_id(payload, "missing") == ""
