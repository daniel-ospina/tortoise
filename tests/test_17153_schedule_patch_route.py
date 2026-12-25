"""#17153 PR 2 tests for temporal schedule patching on PATCH /v1/sense-making/entities/{id}."""

from __future__ import annotations

import contextlib
import os
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated


def _write_cypher(sdk: TortoiseSDK, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


def _setup_client(tmp_path, monkeypatch, *, role: str = "owner"):
    db_file = str(tmp_path / "schedule_patch.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    role_box = {"role": role}
    org = {
        "org_id": "test_team_17153_patch",
        "key_id": "k-17153-patch",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "test_team_17153_patch",
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000002",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return {**org, "membership_role": role_box["role"]}

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file, role_box


def _teardown_client():
    app.dependency_overrides.pop(get_current_org_session_ungated, None)
    for ns in list(ha._FALLBACK_KEEPALIVE):
        anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


def test_patch_entity_temporal_schedule_lifecycle_and_validation(tmp_path, monkeypatch):
    client, db_file, role_box = _setup_client(tmp_path, monkeypatch)
    seed = TortoiseSDK(db_path=db_file, namespace="test_team_17153_patch")
    try:
        item_id = seed.create_entity("object", "Rollout checklist", objectKind="core:WorkItem")["node"]["id"]
        evt_id = seed.create_entity("event", "Release cutover", eventKind="milestone")["node"]["id"]
        # Seed legacy validFrom/validTo directly on the Event to confirm clearing removes fallback properties too.
        _write_cypher(
            seed,
            "MATCH (e:Event {eventId: $eid}) SET e.validFrom = '2027-02-01', e.validTo = '2027-02-10'",
            params={"eid": evt_id},
        )
    finally:
        seed.close()

    try:
        # Initially unscheduled on timeline
        r0 = client.get("/v1/sense-making/work?view=timeline")
        assert r0.status_code == 200, r0.text
        b0 = r0.json()
        assert [i["id"] for i in b0["items"]] == []
        assert [i["id"] for i in b0["unscheduled"]["items"]] == [item_id]

        # 1. Invalid ISO string returns 422
        r_bad = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "not-a-date"},
        )
        assert r_bad.status_code == 422

        # 2. Inverted range in single PATCH returns 422 without mutating node
        r_inv = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-03-10", "validTo": "2027-03-01"},
        )
        assert r_inv.status_code == 422
        check_inv = client.get("/v1/sense-making/work?view=timeline").json()
        assert [i["id"] for i in check_inv["unscheduled"]["items"]] == [item_id]

        # 3. Assign validFrom/validTo on Object -> moves from unscheduled to scheduled items
        r_set = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-01-15", "validTo": "2027-02-28"},
        )
        assert r_set.status_code == 200, r_set.text
        b1 = client.get("/v1/sense-making/work?view=timeline").json()
        assert [i["id"] for i in b1["items"]] == [item_id]
        assert b1["items"][0]["schedule"]["valid_from"] == "2027-01-15"
        assert b1["items"][0]["schedule"]["valid_to"] == "2027-02-28"
        assert b1["items"][0]["schedule"]["source"] == "explicit"
        assert b1["unscheduled"]["items"] == []

        # 4. Inverted update against stored validTo returns 422 and preserves stored dates
        r_inv_stored = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-03-05"},
        )
        assert r_inv_stored.status_code == 422
        b_after_inv = client.get("/v1/sense-making/work?view=timeline").json()
        assert b_after_inv["items"][0]["schedule"]["valid_from"] == "2027-01-15"
        assert b_after_inv["items"][0]["schedule"]["valid_to"] == "2027-02-28"

        # 5. Clear dates with empty strings -> moves Object back to unscheduled
        r_clr = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "", "validTo": ""},
        )
        assert r_clr.status_code == 200, r_clr.text
        b2 = client.get("/v1/sense-making/work?view=timeline").json()
        assert b2["items"] == []
        assert [i["id"] for i in b2["unscheduled"]["items"]] == [item_id]

        # 6. Event update maps validFrom/validTo -> startedAt/endedAt
        r_evt = client.patch(
            f"/v1/sense-making/entities/{evt_id}",
            json={"validFrom": "2027-02-05", "validTo": "2027-02-12"},
        )
        assert r_evt.status_code == 200, r_evt.text
        verify = TortoiseSDK(db_path=db_file, namespace="test_team_17153_patch")
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (e:Event {eventId: $eid}) RETURN e.startedAt, e.endedAt, e.validFrom, e.validTo",
                params={"eid": evt_id},
            ).result_set
            assert rows[0][0] == "2027-02-05"
            assert rows[0][1] == "2027-02-12"
        finally:
            verify.close()

        # 7. Clearing Event dates with None clears startedAt/endedAt AND legacy validFrom/validTo
        r_evt_clr = client.patch(
            f"/v1/sense-making/entities/{evt_id}",
            json={"validFrom": None, "validTo": None},
        )
        assert r_evt_clr.status_code == 200, r_evt_clr.text
        verify = TortoiseSDK(db_path=db_file, namespace="test_team_17153_patch")
        try:
            rows = verify._get_proj().g.ro_query(
                "MATCH (e:Event {eventId: $eid}) RETURN e.startedAt, e.endedAt, e.validFrom, e.validTo",
                params={"eid": evt_id},
            ).result_set
            assert rows[0][0] is None
            assert rows[0][1] is None
            assert rows[0][2] is None
            assert rows[0][3] is None
        finally:
            verify.close()

        # 8. Read-only viewer gets 403
        role_box["role"] = "viewer"
        r_ro = client.patch(
            f"/v1/sense-making/entities/{item_id}",
            json={"validFrom": "2027-01-10"},
        )
        assert r_ro.status_code == 403
    finally:
        _teardown_client()
