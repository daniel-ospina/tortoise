"""#17152 PR 1 tests for durable structural edge unlink:
- POST /v1/relations/unlink removes structural edges live and emits DirectEdgeDeleted
- rebuild_all replays create -> delete -> re-create identically to live
- Operator-mediated unlink verifies endpoints and visibility before deleting
- record_projection generates DELETE FROM public.relation SQL for DirectEdgeDeleted
- ReadVisibilityPolicy denial on either endpoint fails closed (404)
"""
from __future__ import annotations

import contextlib
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.record_projection as rp
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import list_sense_making_goals


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)
        self.allowed_ids = None

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def _setup_client(tmp_path, monkeypatch, *, namespace: str = "test_17152_unlink", role: str = "owner"):
    db_file = str(tmp_path / f"{namespace}.db")
    events_dir = tmp_path / f"{namespace}_events"
    events_dir.mkdir(exist_ok=True)
    log_path = str(events_dir / "events.jsonl")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        if not kwargs.get("event_log_path"):
            kwargs["event_log_path"] = log_path
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    org = {
        "org_id": namespace,
        "key_id": f"k-{namespace}",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": namespace,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000001716",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": role,
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file, str(events_dir), log_path


def _teardown_client():
    app.dependency_overrides.pop(get_current_org_session_ungated, None)
    for ns in list(ha._FALLBACK_KEEPALIVE):
        anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


def test_unlink_structural_live_rebuild_and_relink(tmp_path, monkeypatch):
    client, db_file, events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_unlink_rt")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_rt", event_log_path=log_path)
    try:
        goal_a = sdk.create_entity("object", "Ship Core v1", objectKind="core:goal")["node"]["id"]
        owner_1 = sdk.create_entity("subject", "Maya Chen", subjectKind="naturalPerson")["node"]["id"]
        owner_2 = sdk.create_entity("subject", "Leo Kim", subjectKind="naturalPerson")["node"]["id"]
        sdk.link_entities("ownedBy", goal_a, owner_1)
        sdk.link_entities("ownedBy", goal_a, owner_2)
    finally:
        sdk.close()

    try:
        # Remove owner_1 via HTTP POST /v1/relations/unlink
        r_del = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["unlinked"] is True
        assert r_del.json()["removed_count"] == 1

        # Second unlink is idempotent (removed_count=0, unlinked=False)
        r_dup = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["unlinked"] is False
        assert r_dup.json()["removed_count"] == 0

        # Non-structural predicate without operator_id returns 422
        r_bad = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_2, "predicate": "IMPL"},
        )
        assert r_bad.status_code == 422

        # Re-link owner_1, then remove owner_2 so rebuild verifies create -> delete -> re-create order
        r_relink = client.post(
            "/v1/relations/link",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_relink.status_code == 200, r_relink.text

        r_del2 = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_2, "predicate": "ownedBy"},
        )
        assert r_del2.status_code == 200 and r_del2.json()["unlinked"] is True
        with open(log_path, encoding="utf-8") as fh:
            journal_text = fh.read()
        assert '"DirectEdgeDeleted"' in journal_text
    finally:
        _teardown_client()

    # Check live AND rebuild_all match exactly: only owner_1 owns goal_a
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_rt", event_log_path=log_path)
    try:
        live_owners = {
            o["id"]
            for g in list_sense_making_goals(sdk)["goals"]
            if g["id"] == goal_a
            for o in g["owners"]
        }
        assert live_owners == {owner_1}

        sdk._get_proj().rebuild_all(events_dir, confirm_destructive=True)
        rebuilt_owners = {
            o["id"]
            for g in list_sense_making_goals(sdk)["goals"]
            if g["id"] == goal_a
            for o in g["owners"]
        }
        assert rebuilt_owners == {owner_1}
    finally:
        sdk.close()


def test_unlink_operator_and_visibility_denied(tmp_path, monkeypatch):
    client, db_file, _events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_unlink_op")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_op", event_log_path=log_path)
    try:
        goal_a = sdk.create_entity("object", "Goal A", objectKind="core:goal")["node"]["id"]
        owner_a = sdk.create_entity("subject", "Owner A", subjectKind="naturalPerson")["node"]["id"]
        other = sdk.create_entity("subject", "Owner B", subjectKind="naturalPerson")["node"]["id"]
        op = sdk.link_entities("supports", goal_a, owner_a, operator=True, label="ownedBy")
        op_id = op["id"]
    finally:
        sdk.close()

    try:
        # Wrong endpoint pair for operator fails closed (404)
        r_wrong = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": other, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_wrong.status_code == 404

        # Valid operator unlink succeeds
        r_ok = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_a, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["unlinked"] is True

        # Visibility denial on endpoint blocks unlink (404)
        import tortoise.sense_making_routes as smr

        monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _DenySetPolicy({owner_a}))
        r_vis = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_a, "predicate": "ownedBy"},
        )
        assert r_vis.status_code == 404
    finally:
        _teardown_client()


def test_direct_edge_deleted_record_projection_sql():
    rec = {
        "type": "DirectEdgeDeleted",
        "ts": "2026-12-26T18:00:00Z",
        "id": "g1->s1:ownedBy",
        "src": "g1",
        "tgt": "s1",
        "source_label": "Object",
        "target_label": "Subject",
        "edge_type": "ownedBy",
    }
    stmts = rp.mutations_for(rec, org_id="org_test", graph_id="g_test")
    assert len(stmts) == 1
    assert "DELETE FROM public.relation" in stmts[0].sql
    assert "ownedBy" in stmts[0].params
    assert "Object" in stmts[0].params
    assert "Subject" in stmts[0].params
