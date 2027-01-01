"""Exercise reconciliation through the real hosted routes and graph."""

import json

import pytest

from tests.test_17488_hold_vetoed_reversible_unmerge import rest_env as rest_env
from tortoise import hosted_api
from tortoise.entity_hold import persist_entity_holds

URL = "/v1/reconciliation"


def submit(client, item, verdict, **extra):
    response = client.post(
        URL + "/feedback",
        json={
            "id": item["id"],
            "kind": item["kind"],
            "verdict": verdict,
            **extra,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def pending(client, kind):
    response = client.get(URL + "/inbox", params={"kind": kind, "show_all": "true"})
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.mark.parametrize("verdict", ["snooze", "dismiss", "merge", "keep_separate"])
def test_held_resolution_and_undo(rest_env, monkeypatch, verdict):
    client, seed, _ = rest_env
    audits = []

    async def audit(*args, **kwargs):
        audits.extend(kwargs["detail"]["reconciliation"])

    monkeypatch.setattr(hosted_api, "_async_audit", audit)
    sdk = seed()
    try:
        target = sdk.create_entity("object", "Invoice Core", objectKind="core:plan")["node"]["id"]
        hold = persist_entity_holds(
            sdk,
            [
                {
                    "name": "Invoice Cores",
                    "kind": "core:plan",
                    "quote": "private verbatim text",
                    "candidates": [{"id": target, "name": "Invoice Core", "kind": "core:plan"}],
                }
            ],
            session_id="demo",
        )["items"][0]["id"]
        if verdict == "snooze":
            sdk._get_proj().g.query(
                "MATCH (c:ConsolidationClarify {id:$cid}) REMOVE c.status", params={"cid": hold}
            )
        (item,) = pending(client, "held")
        assert item["id"] == hold
        res = submit(client, item, verdict, pair_ids=["forged"], confidence=0.9)
        assert set(res) <= {"undo_id", "projection_status"}
        assert not pending(client, "held")
        assert audits[0]["pair_ids"] == [hold, target]
        assert audits[0]["features"]["confidence"] == 0.5
        assert "private" not in json.dumps(audits)
        assert "Invoice" not in json.dumps(audits)
        if verdict == "merge":
            with monkeypatch.context() as patch:
                patch.setattr(type(sdk), "delete_knowledge", lambda self, eid: False)
                failed = client.post(
                    URL + "/feedback",
                    json={"id": hold, "kind": "held", "verdict": "undo", "undo_id": res["undo_id"]},
                )
                assert failed.status_code == 422, failed.text
        submit(client, item, "undo", undo_id=res["undo_id"])
        assert [row["verdict"] for row in audits] == [verdict, "undo"]
        assert audits[-1]["undo_of"] == audits[0]["feedback_id"]
        replay = client.post(
            URL + "/feedback",
            json={
                "kind": "held",
                "id": hold,
                "verdict": "undo",
                "undo_id": res["undo_id"],
            },
        )
        assert replay.status_code == 404
        rows = (
            sdk._get_proj()
            .g.ro_query("MATCH (f:ReconciliationFeedback) RETURN f.verdict, f.snapshot")
            .result_set
        )
        assert len(rows) == 2
        assert all(json.loads(data)["pair_ids"] == [hold, target] for _, data in rows)
        assert pending(client, "held")
        if verdict == "merge":
            assert sdk._get_proj().g.ro_query(
                "MATCH (n:Object {name:'Invoice Cores'}) RETURN count(n)"
            ).result_set == [[0]]
            assert (
                not sdk._get_proj()
                .g.ro_query(
                    "MATCH (n:Object {id:$id}) RETURN n.never_merge_with", params={"id": target}
                )
                .result_set[0][0]
            )
    finally:
        sdk.close()


@pytest.mark.parametrize("action", ["keep_contested", "accept", "reject", "approve"])
def test_pending_contest_after_undo(rest_env, action, monkeypatch):
    from tortoise.projection_eviction import _graph_query

    client, seed, _ = rest_env
    sdk = seed()
    try:
        old, new = [
            sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
            for name in ("Original plan", "Successor plan")
        ]
        _graph_query(
            sdk._get_proj().g,
            "MATCH (a:Object {id:$a}), (b:Object {id:$b}) "
            "SET a.supersessionCandidateId=$b, a.supersessionBand='likely_superseded', "
            "a.supersessionConfidence=0.7, a.supersessionVerifications=2, "
            "b.supersessionTargetId=$a",
            params={"a": old, "b": new},
        )
        (item,) = pending(client, "contested")
        if action == "approve":
            response = client.post(
                f"/v1/sense-making/supersessions/{item['transition_id']}/approve",
                json={"old_id": old, "new_id": new},
            )
            assert response.status_code == 200, response.text
            assert sdk._get_proj().g.ro_query(
                "MATCH (f:ReconciliationFeedback) RETURN f.verdict"
            ).result_set == [["accept"]]
            restored = client.post(f"/v1/sense-making/supersessions/{old}/restore", json={})
            assert restored.status_code == 200, restored.text
            rows = (
                sdk._get_proj()
                .g.ro_query(
                    "MATCH (a:ReconciliationFeedback {verdict:'accept'}), (b:ReconciliationFeedback) "
                    "WHERE b.undoOf=a.feedbackId AND a.undone=b.feedbackId RETURN b.verdict,b.snapshot"
                )
                .result_set
            )
            assert len(rows) == 1 and rows[0][0] == "undo"
            assert json.loads(rows[0][1])["pair_ids"] == [old, new]
            return
        res = submit(client, item, action)
        assert not pending(client, "contested")
        with monkeypatch.context() as patch:
            patch.setattr("tortoise.memory_consolidation._is_id_admitted", lambda *a, **kw: False)
            denied = client.post(
                URL + "/feedback",
                json={
                    "id": item["id"],
                    "kind": "contested",
                    "verdict": "undo",
                    "undo_id": res["undo_id"],
                },
            )
            assert denied.status_code == 404
        submit(client, item, "undo", undo_id=res["undo_id"])
        assert pending(client, "contested")[0]["pair_ids"] == [old, new]
    finally:
        sdk.close()


@pytest.mark.parametrize("kind", ["contradiction", "link"])
def test_accept_relation_and_undo(rest_env, kind):
    from tests.test_17490_reconciliation import _add_point
    from tortoise.memory_consolidation import _upsert_clarify_item
    from tortoise.projection_eviction import _graph_query

    client, seed, _ = rest_env
    sdk = seed()
    try:
        a, b = [
            _add_point(sdk, text, "https://example.org/" + str(i))
            for i, text in enumerate(["The window is open", "The window is closed"])
        ]
        _graph_query(
            sdk._get_proj().g,
            "MATCH (a:Point {id:$a}), (b:Point {id:$b}) "
            "SET a.embedding=[1.0,0.0], b.embedding=[0.9,-0.5]",
            {"a": a, "b": b},
        )
        if kind == "contradiction":
            _upsert_clarify_item(
                sdk._get_proj(),
                item_id="conflict",
                kind="cross_source_conflict",
                summary="Two sources disagree",
                confidence=0.5,
                impact=1,
                voi_score=1,
                entity_ids=[a, b],
                source_ids=[],
                payload={"claim_a_id": a, "claim_b_id": b},
                pattern_key="pair",
                now_iso="2026-12-27T00:00:00Z",
            )
        (item,) = pending(client, kind)
        res = submit(client, item, "accept")
        assert not pending(client, kind)
        submit(client, item, "undo", undo_id=res["undo_id"])
        assert pending(client, kind)
    finally:
        sdk.close()


@pytest.mark.parametrize("mode", ["new", "existing", "replaced"])
def test_claim_link_undo_only_removes_own_edge(rest_env, mode):
    from tests.test_17490_reconciliation import _add_point
    from tortoise.memory_consolidation import _upsert_clarify_item

    client, seed, _ = rest_env
    sdk = seed()
    try:
        a = _add_point(sdk, "Delivery pending", "https://example.org/delivery")
        b = sdk.create_entity("object", "Delivery", objectKind="core:plan")["node"]["id"]
        if mode == "existing":
            sdk.link_entities("aboutObject", a, b)
        _upsert_clarify_item(
            sdk._get_proj(),
            item_id="claim",
            kind="link_claim",
            summary="Attach claim",
            confidence=0.5,
            impact=1,
            voi_score=1,
            entity_ids=[a, b],
            source_ids=[],
            payload={"claim_id": a, "target_id": b, "relation": "aboutObject"},
            pattern_key="pair",
            now_iso="2026-12-27T00:00:00Z",
        )
        body = {"id": "claim", "kind": "link", "verdict": "accept"}
        response = client.post(URL + "/feedback", json=body)
        if mode == "existing":
            assert response.status_code == 422
        else:
            assert response.status_code == 200, response.text
            if mode == "replaced":
                assert sdk._delete_structural_edge(a, b, "aboutObject")
                sdk.link_entities("aboutObject", a, b)
            undo = client.post(
                URL + "/feedback",
                json={**body, "verdict": "undo", "undo_id": response.json()["undo_id"]},
            )
            assert undo.status_code == (200 if mode == "new" else 422), undo.text
        assert bool(
            sdk._get_proj()
            .g.ro_query(
                "MATCH (a:Point {id:$a})-[:aboutObject]->(b:Object {id:$b}) RETURN a.id",
                params={"a": a, "b": b},
            )
            .result_set
        ) == (mode != "new")
    finally:
        sdk.close()


@pytest.mark.parametrize("stale", ["candidate", "survivor", "reversed", None])
def test_proposed_merge_requires_a_new_receipt(rest_env, stale):
    from tortoise.memory_consolidation import _upsert_clarify_item

    client, seed, _ = rest_env
    sdk = seed()
    try:
        candidate, survivor, other = [
            sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
            for name in ("Plan alpha", "Plan beta", "Plan gamma")
        ]
        _upsert_clarify_item(
            sdk._get_proj(),
            item_id="merge",
            kind="merge_entities",
            summary="Duplicate",
            confidence=0.5,
            impact=1,
            voi_score=1,
            entity_ids=[candidate, survivor],
            source_ids=[],
            payload={"candidate_id": candidate, "survivor_id": survivor},
            pattern_key="merge",
            now_iso="2026-12-27T00:00:00Z",
        )
        if stale == "candidate":
            sdk._approve_merge(candidate, target_id=other)
        elif stale == "survivor":
            sdk._approve_merge(survivor, target_id=other)
        response = client.post(
            URL + "/feedback",
            json={
                "id": "merge",
                "kind": "held",
                "verdict": "merge",
                "target_id": candidate if stale == "reversed" else survivor,
            },
        )
        rows = (
            sdk._get_proj()
            .g.ro_query("MATCH (f:ReconciliationFeedback) RETURN f.snapshot")
            .result_set
        )
        if stale:
            assert response.status_code == (409 if stale == "reversed" else 422), response.text
            assert not rows
            assert pending(client, "held")
        else:
            assert response.status_code == 200, response.text
            assert response.json()["undo_id"]
            assert json.loads(rows[0][0])["pair_ids"] == [candidate, survivor]
            item = {"id": "merge", "kind": "held"}
            submit(client, item, "undo", undo_id=response.json()["undo_id"])
            assert pending(client, "held")[0]["pair_ids"] == [candidate, survivor]
            states = (
                sdk._get_proj()
                .g.ro_query(
                    "MATCH (n:Object) WHERE n.id IN $ids RETURN n.resolved_from, n.dedup_reviewed, "
                    "n.dedup_target_id, n.dedup_rejected_targets, n.never_merge_with",
                    params={"ids": [candidate, survivor]},
                )
                .result_set
            )
            assert states == [[None] * 5] * 2
            assert submit(client, item, "merge", target_id=survivor)["undo_id"]
    finally:
        sdk.close()


def test_proposed_merge_race_into_same_survivor_leaves_proposal_open(rest_env, monkeypatch):
    from tortoise import memory_consolidation as mc
    from tortoise.memory_consolidation import _upsert_clarify_item

    client, seed, _ = rest_env
    sdk = seed()
    try:
        candidate, survivor = [
            sdk.create_entity("object", name, objectKind="core:plan")["node"]["id"]
            for name in ("Plan race A", "Plan race B")
        ]
        _upsert_clarify_item(
            sdk._get_proj(),
            item_id="merge-race",
            kind="merge_entities",
            summary="Duplicate",
            confidence=0.5,
            impact=1,
            voi_score=1,
            entity_ids=[candidate, survivor],
            source_ids=[],
            payload={"candidate_id": candidate, "survivor_id": survivor},
            pattern_key="merge",
            now_iso="2026-12-27T00:00:00Z",
        )
        original = mc._apply_clarify_action
        raced = []

        def concurrent_merge(store, item, *, receipt, require_fresh_merge=False):
            if not raced and item["id"] == "merge-race":
                raced.append(True)
                store._approve_merge(candidate, action="merge", target_id=survivor)
            return original(
                store, item, receipt=receipt, require_fresh_merge=require_fresh_merge,
            )

        monkeypatch.setattr(mc, "_apply_clarify_action", concurrent_merge)
        response = client.post(
            URL + "/feedback",
            json={
                "id": "merge-race",
                "kind": "held",
                "verdict": "merge",
                "target_id": survivor,
            },
        )
        assert raced == [True]
        assert response.status_code == 422, response.text
        rows = (
            sdk._get_proj()
            .g.ro_query("MATCH (f:ReconciliationFeedback) RETURN f.snapshot")
            .result_set
        )
        assert not rows
        status = (
            sdk._get_proj()
            .g.ro_query("MATCH (c:ConsolidationClarify {id:'merge-race'}) RETURN c.status")
            .result_set
        )
        assert status == [["open"]]
    finally:
        sdk.close()
