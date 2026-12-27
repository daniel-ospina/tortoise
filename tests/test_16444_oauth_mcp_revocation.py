"""Regression tests for #16444: offboarded OAuth access tokens and MCP auth cache eviction.

Verifies end-to-end behavior across all three revocation paths:
  1. Offboarded member's ``oat_`` token fails closed immediately in
     ``resolve_oauth_access_token`` (active membership required) AND member
     removal revokes org-scoped ``oat_``/``ort_`` tokens and evicts warm
     ``OrgResolutionMiddleware._cache`` entries immediately.
  2. Revoking (or disabling) a ``tt_``/``tk_`` API key immediately evicts warm
     ``OrgResolutionMiddleware._cache`` entries (including delegated children)
     on the very next request.
  3. Revoking an ``oat_`` token via ``POST /oauth/revoke`` — or bumping the
     cross-worker revocation epoch — immediately invalidates warm
     ``OrgResolutionMiddleware._cache`` entries on the very next request.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from tests._http_fixtures import quiesce_testclient_background_work
from tests.fake_control_plane import FakeControlPlane

ORG_ID = "org-16444"
OWNER_UID = "9f2c1a40-0000-4a00-8000-000000016444"
MEMBER_UID = "9f2c1a40-0000-4a00-8000-000000016445"
DEFAULT_GRAPH_ID = "g_16444default0001"
CUSTOM_GRAPH_ID = "g_16444custom00002"
CUSTOM_GRAPH_NS = f"org_{ORG_ID}_{CUSTOM_GRAPH_ID}"


def _future_iso(hours: int = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _build_mcp_app():
    from tortoise.mcp_auth import OrgResolutionMiddleware, _current_org_id

    async def _mcp_ok(request):
        return JSONResponse({"ok": True, "org_id": _current_org_id.get()})

    app = Starlette(routes=[Route("/mcp", _mcp_ok, methods=["POST"])])
    app.add_middleware(OrgResolutionMiddleware)
    return app


def _seed_base_cp() -> FakeControlPlane:
    cp = FakeControlPlane({
        "organizations": [{
            "id": ORG_ID,
            "name": "Org 16444",
            "tier": "team",
            "graph_name": f"org_{ORG_ID}",
            "max_users": 10,
            "max_graphs": 5,
            "max_points": 10000,
            "graph_size_cap": 10000,
            "suspended_at": None,
            "flagged_at": None,
            "dashboard_key_login": True,
        }],
        "graphs": [
            {
                "id": DEFAULT_GRAPH_ID,
                "org_id": ORG_ID,
                "name": "default",
                "kind": "default",
                "status": "active",
                "namespace": f"org_{ORG_ID}",
            },
            {
                "id": CUSTOM_GRAPH_ID,
                "org_id": ORG_ID,
                "name": "custom",
                "kind": "custom",
                "status": "active",
                "namespace": CUSTOM_GRAPH_NS,
            },
        ],
        "org_memberships": [
            {
                "id": "mem-owner",
                "org_id": ORG_ID,
                "user_id": OWNER_UID,
                "role": "owner",
                "status": "active",
            },
            {
                "id": "mem-member",
                "org_id": ORG_ID,
                "user_id": MEMBER_UID,
                "role": "member",
                "status": "active",
            },
        ],
        "api_keys": [],
        "oauth_clients": [{
            "id": "client-16444",
            "client_name": "Test MCP Client",
            "redirect_uris": ["http://localhost:8765/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "mcp",
        }],
        "oauth_access_tokens": [],
        "oauth_refresh_tokens": [],
    })
    return cp


@pytest.fixture
def env(monkeypatch):
    """Wire FakeControlPlane to hosted_api + mcp_auth with zero live network."""
    import tortoise.abuse as abuse_mod
    import tortoise.hosted_api as ha
    import tortoise.mcp_auth as ma
    import tortoise.supabase_control as sc

    quiesce_testclient_background_work(monkeypatch)
    monkeypatch.setenv("TORTOISE_PEPPER", "test-pepper-16444")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("ABUSE_DISABLED", "1")
    monkeypatch.setattr(abuse_mod, "abuse_disabled", lambda: True)

    cp = _seed_base_cp()
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    monkeypatch.setattr(ha, "_oauth_control_plane", lambda: (cp, True))

    current_user = {"user_id": OWNER_UID, "email": "owner@example.com"}

    async def _fake_user():
        return dict(current_user)

    async def _fake_org_session():
        return {
            "org_id": ORG_ID,
            "session_user_id": current_user["user_id"],
            "legacy_full_access": True,
            "scopes": [],
        }

    ha.app.dependency_overrides[ha.get_current_user] = _fake_user
    ha.app.dependency_overrides[ha.get_current_org_session] = _fake_org_session

    mcp_app = _build_mcp_app()
    try:
        with TestClient(ha.app) as api_tc, TestClient(mcp_app) as mcp_tc:
            yield api_tc, mcp_tc, cp
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_user, None)
        ha.app.dependency_overrides.pop(ha.get_current_org_session, None)
        ma.set_auth_revocation_epoch_reader(None)


def _seed_oauth_pair(cp: FakeControlPlane, *, user_id: str,
                     access_token: str, refresh_token: str) -> None:
    from tortoise.oauth import _sha256

    cp.tables["oauth_access_tokens"].append({
        "id": f"at-{user_id[-4:]}-{access_token[-6:]}",
        "token_hash": _sha256(access_token),
        "client_id": "client-16444",
        "user_id": user_id,
        "org_id": ORG_ID,
        "scope": "mcp",
        "expires_at": _future_iso(1),
        "revoked_at": None,
    })
    cp.tables["oauth_refresh_tokens"].append({
        "id": f"rt-{user_id[-4:]}-{refresh_token[-6:]}",
        "token_hash": _sha256(refresh_token),
        "client_id": "client-16444",
        "user_id": user_id,
        "org_id": ORG_ID,
        "scope": "mcp",
        "expires_at": _future_iso(24),
        "revoked_at": None,
    })


def _seed_api_key(cp: FakeControlPlane, *, key_id: str, plaintext: str,
                  scopes: list[str] | None = None,
                  delegation_depth: int | None = None,
                  created_by_key_id: str | None = None,
                  graph_id: str | None = None,
                  created_by: str = OWNER_UID,
                  created_at: str | None = None) -> None:
    from tortoise.auth import lookup_hash

    cp.tables["api_keys"].append({
        "id": key_id,
        "org_id": ORG_ID,
        "lookup_hash": lookup_hash(plaintext),
        "key_prefix": plaintext[:10],
        "created_via": "dashboard",
        "created_by": created_by,
        "enabled": True,
        "revoked_at": None,
        "expires_at": None,
        "created_at": created_at,
        "graph_id": graph_id,
        "scopes": scopes or [],
        "delegation_depth": delegation_depth,
        "created_by_key_id": created_by_key_id,
    })


def test_offboarded_member_oauth_token_fails_closed_and_evicts_warm_cache(
    env: tuple[TestClient, TestClient, FakeControlPlane],
):
    """Seat removal rejects active oat_ tokens immediately (0s stale window),
    revokes org-scoped oat_/ort_ rows, and leaves other members warm."""
    from tortoise.oauth import _sha256, resolve_oauth_access_token

    api_tc: TestClient = env[0]
    mcp_tc: TestClient = env[1]
    cp: FakeControlPlane = env[2]
    member_at = "oat_member_token_" + "a" * 32
    member_rt = "ort_member_refresh_" + "b" * 32
    owner_at = "oat_owner_token_" + "c" * 32
    owner_rt = "ort_owner_refresh_" + "d" * 32

    _seed_oauth_pair(cp, user_id=MEMBER_UID,
                     access_token=member_at, refresh_token=member_rt)
    _seed_oauth_pair(cp, user_id=OWNER_UID,
                     access_token=owner_at, refresh_token=owner_rt)

    # 1. Active membership check inside resolve_oauth_access_token itself
    #    (even if oauth_access_tokens.revoked_at was not stamped).
    assert resolve_oauth_access_token(cp, member_at) is not None
    member_row = next(m for m in cp.tables["org_memberships"]
                      if m["user_id"] == MEMBER_UID)
    member_row["status"] = "removed"
    assert resolve_oauth_access_token(cp, member_at) is None
    member_row["status"] = "suspended"
    assert resolve_oauth_access_token(cp, member_at) is None
    member_row["status"] = "active"
    assert resolve_oauth_access_token(cp, member_at) is not None

    # 2. Warm OrgResolutionMiddleware._cache for BOTH member and owner.
    member_hdr = {"Authorization": f"Bearer {member_at}"}
    owner_hdr = {"Authorization": f"Bearer {owner_at}"}
    assert mcp_tc.post("/mcp", headers=member_hdr).status_code == 200
    assert mcp_tc.post("/mcp", headers=owner_hdr).status_code == 200

    # 3. Remove member via HTTP endpoint -> revokes tokens + evicts warm cache.
    res = api_tc.request("DELETE", f"/v1/organizations/{ORG_ID}/members/{MEMBER_UID}")
    assert res.status_code == 200, res.text
    assert res.json() == {"status": "removed"}

    # Durable revocation landed on BOTH access and refresh rows for member only.
    m_at_row = next(r for r in cp.tables["oauth_access_tokens"]
                    if r["token_hash"] == _sha256(member_at))
    m_rt_row = next(r for r in cp.tables["oauth_refresh_tokens"]
                    if r["token_hash"] == _sha256(member_rt))
    o_at_row = next(r for r in cp.tables["oauth_access_tokens"]
                    if r["token_hash"] == _sha256(owner_at))
    assert m_at_row["revoked_at"] is not None
    assert m_rt_row["revoked_at"] is not None
    assert o_at_row["revoked_at"] is None

    # 4. Very next MCP request (0s elapsed, inside 60s TTL) rejects removed member
    #    with 401 while keeping the unaffected owner's session working.
    assert mcp_tc.post("/mcp", headers=member_hdr).status_code == 401
    assert mcp_tc.post("/mcp", headers=owner_hdr).status_code == 200


def test_api_key_revocation_and_disable_immediately_evict_warm_mcp_cache(
    env: tuple[TestClient, TestClient, FakeControlPlane],
):
    """Revoking or disabling a tt_/tk_ key evicts warm OrgResolutionMiddleware
    entries (including delegated children) on the very next request."""
    api_tc: TestClient = env[0]
    mcp_tc: TestClient = env[1]
    cp: FakeControlPlane = env[2]
    parent_key = "tt_" + "1" * 40
    child_key = "tk_" + "2" * 40
    sibling_key = "tt_" + "3" * 40

    _seed_api_key(cp, key_id="key-parent", plaintext=parent_key)
    _seed_api_key(
        cp,
        key_id="key-child",
        plaintext=child_key,
        scopes=["graphs:read"],
        delegation_depth=0,
        created_by_key_id="key-parent",
        graph_id=CUSTOM_GRAPH_ID,
    )
    _seed_api_key(cp, key_id="key-sibling", plaintext=sibling_key)

    parent_hdr = {"Authorization": f"Bearer {parent_key}"}
    child_hdr = {"Authorization": f"Bearer {child_key}"}
    sibling_hdr = {"Authorization": f"Bearer {sibling_key}"}

    # Warm the 60s MCP auth cache for all three keys.
    assert mcp_tc.post("/mcp", headers=parent_hdr).status_code == 200
    assert mcp_tc.post("/mcp", headers=child_hdr).status_code == 200
    assert mcp_tc.post("/mcp", headers=sibling_hdr).status_code == 200

    # Revoke parent key -> parent AND delegated child immediately 401; sibling survives.
    rev = api_tc.request("DELETE", "/v1/team/keys/key-parent")
    assert rev.status_code == 200, rev.text
    assert mcp_tc.post("/mcp", headers=parent_hdr).status_code == 401
    assert mcp_tc.post("/mcp", headers=child_hdr).status_code == 401
    assert mcp_tc.post("/mcp", headers=sibling_hdr).status_code == 200

    # Disabling sibling key via PATCH also evicts its warm cache entry immediately.
    dis = api_tc.patch("/v1/team/keys/key-sibling", json={"enabled": False})
    assert dis.status_code == 200, dis.text
    assert mcp_tc.post("/mcp", headers=sibling_hdr).status_code == 401


def test_oauth_revoke_and_cross_worker_epoch_immediately_evict_warm_cache(env):
    """POST /oauth/revoke and cross-worker revocation epoch bumps both evict
    warm OrgResolutionMiddleware entries immediately (0s stale window)."""
    import tortoise.mcp_auth as ma
    from tortoise.oauth import _sha256

    api_tc, mcp_tc, cp = env
    tok_local = "oat_local_revoke_" + "e" * 32
    tok_remote = "oat_remote_epoch_" + "f" * 32

    _seed_oauth_pair(cp, user_id=OWNER_UID,
                     access_token=tok_local,
                     refresh_token="ort_local_" + "e" * 32)
    _seed_oauth_pair(cp, user_id=OWNER_UID,
                     access_token=tok_remote,
                     refresh_token="ort_remote_" + "f" * 32)

    local_hdr = {"Authorization": f"Bearer {tok_local}"}
    remote_hdr = {"Authorization": f"Bearer {tok_remote}"}

    # 1. In-process POST /oauth/revoke evicts tok_local immediately; tok_remote stays valid.
    assert mcp_tc.post("/mcp", headers=local_hdr).status_code == 200
    assert mcp_tc.post("/mcp", headers=remote_hdr).status_code == 200

    rev = api_tc.post("/oauth/revoke", data={"token": tok_local})
    assert rev.status_code == 200, rev.text
    assert mcp_tc.post("/mcp", headers=local_hdr).status_code == 401
    assert mcp_tc.post("/mcp", headers=remote_hdr).status_code == 200

    # 2. Cross-worker revocation/policy epoch seam: another worker revokes
    #    tok_remote directly in the DB (no in-process invalidate_auth_cache) and
    #    bumps the org's shared epoch -> next request re-resolves and 401s.
    epochs = {ORG_ID: 1}
    ma.set_auth_revocation_epoch_reader(lambda oid: epochs.get(oid, 0))
    # Re-warm under epoch 1 (previous warm entry had ext_epoch=None so it refreshes once).
    assert mcp_tc.post("/mcp", headers=remote_hdr).status_code == 200

    for row in cp.tables["oauth_access_tokens"]:
        if row["token_hash"] == _sha256(tok_remote):
            row["revoked_at"] = datetime.now(UTC).isoformat()
    epochs[ORG_ID] = 2

    assert mcp_tc.post("/mcp", headers=remote_hdr).status_code == 401


def test_supabase_session_mint_and_recovery_revokes_evict_warm_cache(env):
    """#16444 P2: the two Supabase recovery/rotation writers that revoke a
    key inside an RPC (`session_key_mint`, `recover_team_key`) evict the
    victim's warm MCP auth entry immediately — next request 401, 0s elapsed."""
    import tortoise.supabase_control as sc

    api_tc, mcp_tc, cp = env

    # ── Leg 1: POST /v1/session/key (purpose=recovery at cap) ──
    # Cap the org at `free` (max_api_keys=2) so the recovery mint revokes the
    # oldest OTHER key inside session_key_mint.
    org_row = next(o for o in cp.tables["organizations"] if o["id"] == ORG_ID)
    org_row["tier"] = "free"
    victim_key = "tt_" + "a" * 40
    own_key = "tt_" + "b" * 40
    _seed_api_key(cp, key_id="key-sk-victim", plaintext=victim_key,
                  created_by=MEMBER_UID,
                  created_at="2026-01-01T00:00:00+00:00")
    _seed_api_key(cp, key_id="key-sk-own", plaintext=own_key,
                  created_by=OWNER_UID,
                  created_at="2026-01-02T00:00:00+00:00")
    victim_hdr = {"Authorization": f"Bearer {victim_key}"}
    own_hdr = {"Authorization": f"Bearer {own_key}"}
    assert mcp_tc.post("/mcp", headers=victim_hdr).status_code == 200
    assert mcp_tc.post("/mcp", headers=own_hdr).status_code == 200

    res = api_tc.post("/v1/session/key",
                      json={"purpose": "recovery", "org_id": ORG_ID})
    assert res.status_code == 200, res.text
    victim_row = next(k for k in cp.tables["api_keys"]
                      if k["id"] == "key-sk-victim")
    assert victim_row["revoked_at"] is not None
    assert mcp_tc.post("/mcp", headers=victim_hdr).status_code == 401
    assert mcp_tc.post("/mcp", headers=own_hdr).status_code == 200

    # ── Leg 2: recover_team_key RPC (keyless signup recovery at cap) ──
    # Fresh org key state: undo the tier cap mutation and seed ONE victim so
    # the cap-1 recovery should pick it.
    org_row["tier"] = "team"
    cp.tables["api_keys"] = []
    rvk_key = "tt_" + "c" * 40
    _seed_api_key(cp, key_id="key-rk-victim", plaintext=rvk_key,
                  created_by=MEMBER_UID,
                  created_at="2026-01-03T00:00:00+00:00")
    cp.tables.setdefault("agent_signup_tokens", []).append({
        "token_hash": "th-16444-recover",
        "org_id": ORG_ID,
        "revoked_at": None,
    })
    rvk_hdr = {"Authorization": f"Bearer {rvk_key}"}
    assert mcp_tc.post("/mcp", headers=rvk_hdr).status_code == 200

    sc.recover_org_key(cp, token_hash="th-16444-recover", org_id=ORG_ID,
                       lookup_hash="lu16444recover0001",
                       key_prefix="tt_recover", max_api_keys=1)
    rvk_row = next(k for k in cp.tables["api_keys"]
                   if k["id"] == "key-rk-victim")
    assert rvk_row["revoked_at"] is not None
    assert mcp_tc.post("/mcp", headers=rvk_hdr).status_code == 401


class _FakeResult:
    def __init__(self, rows):
        self.result_set = rows


class _FakeRegistry:
    """Minimal in-memory registry for the registry-mode revocation writers."""

    def __init__(self, keys: list[dict]):
        self.keys = keys

    def query(self, sql: str, params: dict | None = None) -> _FakeResult:
        p = params or {}
        if "RETURN m.org_id, m.role" in sql:
            return _FakeResult([[ORG_ID, "owner"]])
        if "RETURN m.role" in sql:
            return _FakeResult([["owner"]])
        if "RETURN t.tier, t.suspended_at" in sql:
            return _FakeResult([["free", None, None, None]])
        if "RETURN t.suspended_at" in sql:
            return _FakeResult([[None]])
        if "RETURN count(k)" in sql:
            live = [k for k in self.keys
                    if k["org_id"] == p.get("tid")
                    and k.get("revoked_at") is None]
            return _FakeResult([[len(live)]])
        if "ORDER BY k.created_at ASC LIMIT 1" in sql:
            others = [k for k in self.keys
                      if k["org_id"] == p.get("tid")
                      and k.get("revoked_at") is None
                      and k.get("created_by") is not None
                      and k.get("created_by") != p.get("uid")
                      and k.get("created_via") != "bootstrap"]
            others.sort(key=lambda k: k.get("created_at") or "")
            return _FakeResult([[others[0]["id"]]] if others else [])
        if "RETURN k.id, k.last_used_at, k.created_at" in sql:
            live = [k for k in self.keys
                    if k["org_id"] == p.get("tid")
                    and k.get("revoked_at") is None
                    and k.get("created_via") != "bootstrap"]
            return _FakeResult([(k["id"], k.get("last_used_at"),
                                 k.get("created_at")) for k in live])
        if "SET k.revoked_at = $now RETURN k.id" in sql:
            row = next((k for k in self.keys if k["id"] == p.get("id")
                        and k.get("revoked_at") is None), None)
            if row is None:
                return _FakeResult([])
            row["revoked_at"] = p.get("now")
            return _FakeResult([[row["id"]]])
        if "SET k.revoked_at = $now" in sql:
            row = next((k for k in self.keys if k["id"] == p.get("id")), None)
            if row is not None:
                row["revoked_at"] = p.get("now")
            return _FakeResult([])
        if "CREATE (k:APIKey" in sql:
            self.keys.append({
                "id": p.get("id"),
                "org_id": p.get("tid") or ORG_ID,
                "key_prefix": p.get("kp"),
                "created_by": p.get("cb"),
                "created_via": p.get("cv") or "recovery",
                "created_at": p.get("now"),
                "expires_at": p.get("exp"),
                "revoked_at": None,
            })
            return _FakeResult([])
        return _FakeResult([])


class _FakeRegistrySdk:
    def __init__(self, reg: _FakeRegistry, token_to_key: dict[str, str]):
        self._reg = reg
        self._token_to_key = token_to_key

    def _get_registry(self) -> _FakeRegistry:
        return self._reg

    def _apikey_verify(self, token: str) -> dict | None:
        kid = self._token_to_key.get(token)
        if kid is None:
            return None
        row = next(k for k in self._reg.keys if k["id"] == kid)
        if row.get("revoked_at") is not None:
            return None
        return {
            "org_id": ORG_ID,
            "key_id": kid,
            "user_id": OWNER_UID,
            "scopes": [],
            "delegation_depth": None,
            "legacy_full_access": True,
            "tier": "free",
            "suspended_at": None,
        }


def _registry_mcp_app(fake_sdk: _FakeRegistrySdk):
    from tortoise.mcp_auth import OrgResolutionMiddleware, _current_org_id

    async def _mcp_ok(request):
        return JSONResponse({"ok": True, "org_id": _current_org_id.get()})

    app = Starlette(routes=[Route("/mcp", _mcp_ok, methods=["POST"])])
    app.add_middleware(OrgResolutionMiddleware, registry_sdk=fake_sdk)
    return app


def test_registry_revocation_writers_evict_warm_mcp_cache(env, monkeypatch):
    """#16444 P2: the two registry-mode writers that revoke a key with raw
    Cypher (`POST /v1/session/key` recovery, `_signup_token_recover` at cap)
    evict the victim's warm MCP auth entry immediately."""
    import tortoise.hosted_api as ha
    import tortoise.supabase_control as sc
    from tortoise.sdk import TortoiseSDK

    api_tc, _supabase_mcp_tc, _cp = env
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)

    async def _noop_async(*args, **kwargs):
        return None

    from tortoise.team_permissions import Permission

    seen_permissions: list[Permission | None] = []

    async def _owner_admin(user_id, org_id, *, permission=None):
        seen_permissions.append(permission)
        return {"org_id": org_id, "role": "owner"}

    monkeypatch.setattr(ha, "_async_audit", _noop_async)
    monkeypatch.setattr(ha, "_abuse_evaluate_keys", _noop_async)
    monkeypatch.setattr(ha, "_require_owner_admin", _owner_admin)

    # ── Leg 1: registry POST /v1/session/key (recovery at cap) ──
    victim_key = "tt_" + "d" * 40
    own_key = "tt_" + "e" * 40
    reg = _FakeRegistry([
        {"id": "key-reg-victim", "org_id": ORG_ID,
         "created_by": MEMBER_UID, "created_via": "dashboard",
         "revoked_at": None, "created_at": "2026-01-01T00:00:00+00:00"},
        {"id": "key-reg-own", "org_id": ORG_ID,
         "created_by": OWNER_UID, "created_via": "dashboard",
         "revoked_at": None, "created_at": "2026-01-02T00:00:00+00:00"},
    ])
    fake_sdk = _FakeRegistrySdk(reg, {
        victim_key: "key-reg-victim",
        own_key: "key-reg-own",
    })
    monkeypatch.setattr(ha, "_make_sdk",
                        lambda *a, **k: fake_sdk)
    victim_hdr = {"Authorization": f"Bearer {victim_key}"}
    own_hdr = {"Authorization": f"Bearer {own_key}"}
    with TestClient(_registry_mcp_app(fake_sdk)) as mcp_tc:
        assert mcp_tc.post("/mcp", headers=victim_hdr).status_code == 200
        assert mcp_tc.post("/mcp", headers=own_hdr).status_code == 200

        res = api_tc.post("/v1/session/key",
                          json={"purpose": "recovery", "org_id": ORG_ID})
        assert res.status_code == 200, res.text
        assert seen_permissions == [Permission.KEYS_RECOVER_ANY]
        assert next(k for k in reg.keys if k["id"] == "key-reg-victim")[
            "revoked_at"] is not None
        assert mcp_tc.post("/mcp", headers=victim_hdr).status_code == 401
        assert mcp_tc.post("/mcp", headers=own_hdr).status_code == 200

        # ── Leg 2: registry _signup_token_recover cap eviction ──
        rec_victim_key = "tt_" + "f" * 40
        reg.keys.clear()
        reg.keys.append({
            "id": "key-rec-victim", "org_id": ORG_ID,
            "created_by": MEMBER_UID, "created_via": "dashboard",
            "revoked_at": None, "created_at": "2026-01-03T00:00:00+00:00",
        })
        fake_sdk._token_to_key[rec_victim_key] = "key-rec-victim"
        rec_hdr = {"Authorization": f"Bearer {rec_victim_key}"}
        assert mcp_tc.post("/mcp", headers=rec_hdr).status_code == 200

        rec_sdk = TortoiseSDK.__new__(TortoiseSDK)
        rec_sdk._get_registry = lambda: reg
        rec_sdk._signup_token_lookup = (
            lambda token: {"org_id": ORG_ID, "revoked_at": None})
        rec_sdk._org_get = lambda oid: {
            "id": ORG_ID, "org_id": ORG_ID, "name": "Org 16444",
            "tier": "free", "deleted_at": None, "max_api_keys": 1,
        }
        rec_sdk._default_max_api_keys = lambda: 1
        rec_sdk._audit = lambda *a, **k: None
        rec_sdk._signup_token_recover("st_" + "9" * 64)
        assert next(k for k in reg.keys
                    if k["id"] == "key-rec-victim")["revoked_at"] is not None
        assert mcp_tc.post("/mcp", headers=rec_hdr).status_code == 401
