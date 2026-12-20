"""#16978 — session read/delete surfaces enforce per-principal ep_visibility.

Covers ``GET /v1/sessions``, ``GET /v1/sessions/{id}``,
``DELETE /v1/sessions/{id}`` and ``TortoiseSDK._read_captured_session``:
empty visibility hides everything; a hidden session answers the same
non-oracle 404 as a missing one without reading turns/intake or deleting;
a visible session hides non-visible extracted points and adjusts the count.
"""
from __future__ import annotations

import contextlib
import os
from operator import methodcaller
from types import SimpleNamespace

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tortoise import hosted_api as ha
from tortoise.ep_visibility import (
    ep_visibility_scope,
    get_ep_visibility_resolver,
    set_ep_visibility_resolver,
)
from tortoise.sdk import TortoiseSDK

ORG_ID = "team-16978"
S_VIS = "session_16978vis01"
S_HIDDEN = "session_16978hid01"
S_DEL = "session_16978del01"
S_QUEUED = "session_16978queued"
P_VIS = "p-16978-vis"
P_HIDDEN = "p-16978-hid"
P_OTHER = "p-16978-other"
VIS = frozenset({S_VIS, P_VIS})


def _cypher(proj, cypher: str, params: dict | None = None) -> list:
    from tortoise.projection import _replay_write_scope

    with _replay_write_scope():
        return methodcaller("query", cypher, params=params or {})(
            proj.g).result_set


def _session_count(proj, sid: str) -> int:
    rows = _cypher(proj, "MATCH (s:Session {id:$sid}) RETURN count(s)", {"sid": sid})
    return rows[0][0] if rows else 0


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "s16978.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    ha._FALLBACK_KEEPALIVE.clear()
    prev_resolver = get_ep_visibility_resolver()
    prev_overrides = dict(ha.app.dependency_overrides)
    org = {
        "org_id": ORG_ID,
        "key_id": None,
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": ORG_ID,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return dict(org)

    ha.app.dependency_overrides[ha.get_current_org_session_ungated] = _override_org
    client = TestClient(ha.app)
    sdk = TortoiseSDK(db_path=db_file, namespace=ORG_ID)
    proj = sdk._get_proj()

    def _seed(sid: str, point_ids: list[str], ts: str) -> None:
        _cypher(
            proj,
            "MERGE (s:Session {id:$sid}) SET s.created_at=$ts, s.turn_count=0",
            {"sid": sid, "ts": ts},
        )
        for idx, pid in enumerate(point_ids):
            _cypher(
                proj,
                "MATCH (s:Session {id:$sid}) "
                "MERGE (p:Point {id:$pid}) "
                "SET p.content=$content, p.pointKind='statement', p.createdAt=$ts "
                "MERGE (s)-[:CONTAINS]->(p)",
                {
                    "sid": sid,
                    "pid": pid,
                    "content": f"body of {pid}",
                    "ts": 100 + idx,
                },
            )

    try:
        _seed(S_VIS, [P_VIS, P_HIDDEN], "2026-12-20T01:00:00Z")
        _seed(S_HIDDEN, [P_OTHER], "2026-12-20T02:00:00Z")
        _seed(S_DEL, [], "2026-12-20T03:00:00Z")
        yield SimpleNamespace(client=client, sdk=sdk, proj=proj)
    finally:
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()
        ha.app.dependency_overrides.clear()
        for key, value in prev_overrides.items():
            ha.app.dependency_overrides[key] = value
        set_ep_visibility_resolver(prev_resolver)


def _install_read_side_effect_spies(monkeypatch, calls: list[str]) -> None:
    """Make both no-read surfaces reachable if a hidden GET escapes its gate."""
    monkeypatch.setattr(
        ha, "_capture_intake_status",
        lambda *a, **k: calls.append("intake") or None,
    )
    monkeypatch.setattr(
        ha, "_record_tenant_for_read",
        lambda *a, **k: ("org-16978", "graph-16978"),
    )
    monkeypatch.setattr(
        ha, "_open_record",
        lambda: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        ha._record_read, "session_turns",
        lambda *a, **k: calls.append("session_turns") or None,
    )


def test_empty_visibility_hides_all_session_surfaces(env, monkeypatch):
    calls: list[str] = []
    _install_read_side_effect_spies(monkeypatch, calls)
    set_ep_visibility_resolver(lambda _ctx: frozenset())

    listing = env.client.get("/v1/sessions")
    assert listing.status_code == 200
    assert listing.json() == {"sessions": []}

    detail = env.client.get(f"/v1/sessions/{S_VIS}")
    assert detail.status_code == 404
    assert detail.json() == {"detail": "Session not found"}
    assert calls == [], "hidden GET must not read record turns"

    queued = env.client.get(f"/v1/sessions/{S_QUEUED}")
    assert queued.status_code == 404
    assert queued.json() == {"detail": "Session not found"}
    assert calls == [], "hidden GET must not read intake status"

    deleted = env.client.request("DELETE", f"/v1/sessions/{S_VIS}")
    assert deleted.status_code == 404
    assert deleted.json() == {"detail": "Session not found"}
    assert _session_count(env.proj, S_VIS) == 1

    with ep_visibility_scope(frozenset()):
        assert env.sdk._read_captured_session(env.proj, S_VIS) is None


def test_hidden_session_is_a_non_oracle_404_without_side_effects(env, monkeypatch):
    calls: list[str] = []
    _install_read_side_effect_spies(monkeypatch, calls)
    set_ep_visibility_resolver(lambda _ctx: VIS)

    hidden = env.client.get(f"/v1/sessions/{S_HIDDEN}")
    assert hidden.status_code == 404
    assert calls == [], "hidden GET must not read record turns"
    queued = env.client.get(f"/v1/sessions/{S_QUEUED}")
    assert queued.status_code == 404
    assert calls == [], "hidden GET must not read intake status"
    missing = env.client.get("/v1/sessions/session_16978missing")
    assert missing.status_code == 404
    assert hidden.json() == missing.json() == queued.json() == {
        "detail": "Session not found"}

    hidden_del = env.client.request("DELETE", f"/v1/sessions/{S_HIDDEN}")
    assert hidden_del.status_code == 404
    assert _session_count(env.proj, S_HIDDEN) == 1
    missing_del = env.client.request("DELETE", "/v1/sessions/session_16978missing")
    assert missing_del.status_code == 404
    assert hidden_del.json() == missing_del.json() == {"detail": "Session not found"}
    assert calls == []

    with ep_visibility_scope(VIS):
        assert env.sdk._read_captured_session(env.proj, S_HIDDEN) is None


def test_visible_session_exposes_only_visible_extracted_points(env):
    set_ep_visibility_resolver(lambda _ctx: VIS)

    listing = env.client.get("/v1/sessions")
    assert listing.status_code == 200
    rows = {r["id"]: r for r in listing.json()["sessions"]}
    assert S_VIS in rows
    assert S_HIDDEN not in rows
    assert rows[S_VIS]["extracted"] == 1

    detail = env.client.get(f"/v1/sessions/{S_VIS}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["extracted"] == 1
    assert [p["id"] for p in body["extracted_points"]] == [P_VIS]
    assert P_HIDDEN not in str(body)

    with ep_visibility_scope(VIS):
        sdk_read = env.sdk._get_session(S_VIS)
        direct = env.sdk._read_captured_session(env.proj, S_VIS)
    for payload in (sdk_read, direct):
        assert payload is not None
        assert payload["extracted"] == 1
        assert [p["id"] for p in payload["extracted_points"]] == [P_VIS]


def test_unrestricted_visibility_preserves_existing_behavior(env):
    set_ep_visibility_resolver(None)

    listing = env.client.get("/v1/sessions")
    assert listing.status_code == 200
    rows = {r["id"]: r for r in listing.json()["sessions"]}
    assert {S_VIS, S_HIDDEN, S_DEL} <= set(rows)
    assert rows[S_VIS]["extracted"] == 2

    detail = env.client.get(f"/v1/sessions/{S_VIS}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["extracted"] == 2
    assert {p["id"] for p in body["extracted_points"]} == {P_VIS, P_HIDDEN}
    assert env.client.get(f"/v1/sessions/{S_HIDDEN}").status_code == 200

    sdk_read = env.sdk._get_session(S_VIS)
    assert sdk_read is not None
    assert sdk_read["extracted"] == 2
    assert {p["id"] for p in sdk_read["extracted_points"]} == {P_VIS, P_HIDDEN}

    deleted = env.client.request("DELETE", f"/v1/sessions/{S_DEL}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert _session_count(env.proj, S_DEL) == 0
