"""Perm-W3 (#17583) — User ∩ Agent enforcement, OAuth consent matrix parity,
multi-org agent isolation, and Connected Agents self-service."""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import tempfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tests._http_fixtures import (
    patched_tortoise_sdk,
    quiesce_testclient_background_work,
)
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tortoise import agent_permissions as ap
from tortoise import hosted_api as ha
from tortoise import mcp_auth as ma
from tortoise import oauth

ORG_A = "org-17583-a"
ORG_B = "org-17583-b"
OWNER_A = "9f2c1a40-0000-4a00-8000-000000175831"
ADMIN_A = "9f2c1a40-0000-4a00-8000-000000175832"
MEMBER_A = "9f2c1a40-0000-4a00-8000-000000175833"
OWNER_B = "9f2c1a40-0000-4a00-8000-000000175834"

GA_DEFAULT = "g_17583adefault001"
GA_CUSTOM = "g_17583acustom0002"
GB_DEFAULT = "g_17583bdefault001"
CLIENT_ID = "client-17583"
REDIRECT = "http://127.0.0.1:8765/callback"
TEST_BASE = "http://testserver"


def _future(hours: int = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _seed_cp() -> FakeControlPlane:
    cp = FakeControlPlane({
        "organizations": [
            {"id": ORG_A, "name": "Org A", "tier": "team",
             "graph_name": f"org_{ORG_A}", "max_users": 10,
             "max_graphs": 5, "max_points": 10000, "graph_size_cap": 10000,
             "suspended_at": None, "flagged_at": None,
             "dashboard_key_login": True},
            {"id": ORG_B, "name": "Org B", "tier": "team",
             "graph_name": f"org_{ORG_B}", "max_users": 10,
             "max_graphs": 5, "max_points": 10000, "graph_size_cap": 10000,
             "suspended_at": None, "flagged_at": None,
             "dashboard_key_login": True},
        ],
        "graphs": [
            {"id": GA_DEFAULT, "org_id": ORG_A, "name": "default",
             "kind": "default", "status": "active",
             "namespace": f"org_{ORG_A}"},
            {"id": GA_CUSTOM, "org_id": ORG_A, "name": "work",
             "kind": "custom", "status": "active",
             "namespace": f"org_{ORG_A}_{GA_CUSTOM}"},
            {"id": GB_DEFAULT, "org_id": ORG_B, "name": "default",
             "kind": "default", "status": "active",
             "namespace": f"org_{ORG_B}"},
        ],
        "org_memberships": [
            {"id": "m-owner-a", "org_id": ORG_A, "user_id": OWNER_A,
             "role": "owner", "status": "active"},
            {"id": "m-admin-a", "org_id": ORG_A, "user_id": ADMIN_A,
             "role": "admin", "status": "active"},
            {"id": "m-member-a", "org_id": ORG_A, "user_id": MEMBER_A,
             "role": "member", "status": "active"},
            {"id": "m-owner-b", "org_id": ORG_B, "user_id": OWNER_B,
             "role": "owner", "status": "active"},
        ],
        "api_keys": [],
        "oauth_clients": [{
            "id": CLIENT_ID, "client_name": "Test Agent Client",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "mcp",
        }],
        "oauth_access_tokens": [],
        "oauth_refresh_tokens": [],
        "agent_grants": [],
        "org_permission_settings": [],
        "org_permission_grants": [],
    })
    return cp


def _seed_oauth_token(cp: FakeControlPlane, *, user_id: str, token: str,
                      scope: str = "mcp", org_id: str = ORG_A,
                      client_id: str = CLIENT_ID,
                      last_used_at: str | None = None) -> None:
    cp.tables["oauth_access_tokens"].append({
        "id": f"at-{secrets.token_hex(4)}",
        "token_hash": oauth._sha256(token),
        "client_id": client_id,
        "user_id": user_id,
        "org_id": org_id,
        "scope": scope,
        "expires_at": _future(1),
        "revoked_at": None,
        "created_at": datetime.now(UTC).isoformat(),
        "last_used_at": last_used_at,
    })
    cp.tables["oauth_refresh_tokens"].append({
        "id": f"rt-{secrets.token_hex(4)}",
        "token_hash": oauth._sha256(token + "_refresh"),
        "client_id": client_id,
        "user_id": user_id,
        "org_id": org_id,
        "scope": scope,
        "expires_at": _future(24),
        "revoked_at": None,
        "created_at": datetime.now(UTC).isoformat(),
    })


def _seed_grant(cp: FakeControlPlane, *, kind: str, org_id: str,
                user_id: str, capabilities: list[str],
                graph_scope: dict | None = None, status: str = "active",
                client_id: str | None = None, key_id: str | None = None,
                agent_id: str | None = None, label: str = "seeded") -> str:
    credential_id = client_id if kind == "oauth" else (key_id or "")
    aid = agent_id or ap.agent_id_for(
        kind=kind, org_id=org_id, user_id=user_id, credential_id=credential_id)
    ap.upsert_agent_grant(
        cp, agent_id=aid, org_id=org_id, user_id=user_id,
        credential_kind=kind, client_id=client_id, key_id=key_id,
        capabilities=capabilities,
        graph_scope=graph_scope or {"mode": "all"},
        label=label, status=status)
    return aid


def _seed_key(cp: FakeControlPlane, *, key_id: str, plaintext: str,
              owner_user_id: str | None, org_id: str = ORG_A,
              scopes: list[str] | None = None, name: str = "agent key",
              delegation_depth: int | None = None,
              created_via: str = "dashboard",
              last_used_at: str | None = None,
              graph_id: str | None = None) -> None:
    from tortoise.auth import lookup_hash
    cp.tables["api_keys"] = [r for r in cp.tables["api_keys"]
                            if r.get("id") != key_id]
    cp.tables["api_keys"].append({
        "id": key_id,
        "org_id": org_id,
        "lookup_hash": lookup_hash(plaintext),
        "key_prefix": plaintext[:10],
        "name": name,
        "created_via": created_via,
        "created_by": owner_user_id or "api",
        "owner_user_id": owner_user_id,
        "enabled": True,
        "revoked_at": None,
        "expires_at": None,
        "graph_id": graph_id,
        "scopes": scopes or [],
        "delegation_depth": delegation_depth,
        "created_by_key_id": None,
        "read_scope_mode": "legacy",
        "read_graph_ids": [],
        "last_used_at": last_used_at,
        "created_at": datetime.now(UTC).isoformat(),
    })


def _build_mcp_app():
    from tortoise.mcp_server import create_http_app
    mcp_app = create_http_app(allowed_origins=[])

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    return TestClient(parent)


def _mcp_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


@pytest.fixture
def env(monkeypatch):
    import tortoise.abuse as abuse_mod
    import tortoise.supabase_control as sc

    quiesce_testclient_background_work(monkeypatch)
    monkeypatch.setenv("TORTOISE_PEPPER", "test-pepper-17583")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("ABUSE_DISABLED", "1")
    monkeypatch.setenv("TORTOISE_TEST_CARVE_OUT", "1")
    monkeypatch.setenv("CONSENT_TOKEN_SECRET",
                       "oauth-mcp-test-secret-0123456789abcdef")
    monkeypatch.setattr(abuse_mod, "abuse_disabled", lambda: True)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    cp = _seed_cp()
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    monkeypatch.setattr(ha, "_oauth_control_plane", lambda: (cp, True))

    session = {"user_id": ADMIN_A, "email": "admin@example.com"}

    async def _verify_session(request):
        return dict(session)

    monkeypatch.setattr(ha, "verify_session_jwt", _verify_session)

    async def _fake_user():
        return dict(session)

    ha.app.dependency_overrides[ha.get_current_user] = _fake_user

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "agents.db")
        with patched_tortoise_sdk(db_path), verdict_client(ha.app) as api_tc:
            mcp_tc = _build_mcp_app()
            try:
                with mcp_tc:
                    yield api_tc, mcp_tc, cp, session
            finally:
                ha.app.dependency_overrides.pop(ha.get_current_user, None)
                ma.set_auth_revocation_epoch_reader(None)


# ── Pure policy ────────────────────────────────────────────────────────────

def test_scope_vocabulary_and_defaults():
    assert ap.actions_from_oauth_scope("mcp") == {"read", "write", "delete"}
    assert ap.actions_from_oauth_scope("mcp:read") == {"read"}
    assert ap.actions_from_oauth_scope("mcp:write") == {"read", "write"}
    assert ap.actions_from_oauth_scope("mcp:read mcp:write") == {"read", "write"}
    assert ap.actions_from_oauth_scope(
        "mcp:read mcp:write mcp:delete") == {"read", "write", "delete"}
    assert ap.actions_from_oauth_scope("mcp:share_external") == {
        "share_external"}
    assert ap.actions_from_oauth_scope("unknown:scope") == frozenset()
    assert ap.actions_from_oauth_scope("") == frozenset()
    assert ap.oauth_scope_for_actions(["read", "write", "delete"]) == (
        "mcp:read mcp:write mcp:delete")
    assert "offline_access" in ap.oauth_scope_for_actions(
        ["read"], keep_offline=True)


def test_list_org_graphs_reads_only_real_graphs_columns():
    cp = _seed_cp()
    allowed = {"id", "org_id", "name", "kind", "namespace", "status",
               "recording", "created_at", "auto_inject", "restricted"}
    real_query = cp.query

    def strict_query(table, *args, **kwargs):
        if table == "graphs" and kwargs.get("select"):
            bad = set(kwargs["select"]) - allowed
            assert not bad, f"selected non-existent graphs columns: {bad}"
        return real_query(table, *args, **kwargs)

    cp.query = strict_query
    rows = ap.list_org_graphs(cp, ORG_A)
    assert {g["graph_id"] for g in rows} == {GA_DEFAULT, GA_CUSTOM}


def test_consent_matrix_defaults_delete_on_share_off():
    normal = ap.default_consent_actions()
    assert normal == {"read": True, "write": True, "delete": True,
                      "share_internal": False, "share_external": False}
    restricted = ap.default_consent_actions(restricted=True)
    assert not any(restricted.values())


def test_role_capabilities_and_user_agent_intersection():
    admin = ap.user_actions_for_role("admin")
    assert {"read", "write", "delete", "share_internal",
            "share_external"} <= admin
    member = ap.user_actions_for_role("member")
    assert "share_external" not in member and "write" in member
    assert ap.user_actions_for_role("viewer") == {"read"}
    assert ap.user_actions_for_role("bogus") == frozenset()
    # Agent ceiling caps an admin user.
    assert ap.intersect_actions(admin, {"read"}) == {"read"}
    # Downgrade to viewer strips write/delete from a write-capable agent.
    assert ap.intersect_actions({"read"}, {"read", "write", "delete"}) == {
        "read"}
    # Unknown actions fail closed.
    with pytest.raises(ValueError):
        ap.normalize_actions(["read", "root"])


def test_graph_scope_matrix_and_multi_graph_write_policy():
    scope = ap.normalize_graph_scope({
        "mode": "selected",
        "graphs": {GA_CUSTOM: ["read", "write"], GA_DEFAULT: ["read"]},
    })
    assert scope["graphs"][GA_CUSTOM] == ["read", "write"]
    eff = ap.effective_graph_scope(scope, None, effective_actions={
        "read", "write", "delete"})
    assert eff["mode"] == "selected"
    assert ap.graph_scope_allows(eff, {"read", "write"}, "write", GA_CUSTOM)
    assert not ap.graph_scope_allows(eff, {"read", "write"}, "write",
                                     GA_DEFAULT)
    assert not ap.graph_scope_allows(eff, {"read"}, "write", GA_CUSTOM)
    with pytest.raises(ValueError):
        ap.normalize_graph_scope({"mode": "selected", "graphs": {"default": ["read"]}})
    with pytest.raises(ValueError):
        ap.normalize_graph_scope({"mode": "weird"})

    from tortoise.key_permissions import (
        can_read_graph,
        can_write_graph,
        normalize_credential_policy,
    )
    org = {
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": None,
        **ap.graph_scope_policy_fields(scope),
    }
    policy = normalize_credential_policy(org)
    assert policy.write_mode == "selected"
    assert policy.write_graph_ids == frozenset({GA_CUSTOM})
    assert can_write_graph(policy, GA_CUSTOM)
    assert not can_write_graph(policy, GA_DEFAULT)
    assert can_read_graph(policy, GA_DEFAULT)


# ── OAuth agent ceiling / downgrade ────────────────────────────────────────

def test_oauth_agent_ceiling_caps_admin_and_downgrade_is_live(env):
    _, _, cp, _ = env
    token = "oat_agent_" + "a" * 40
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token, scope="mcp")
    grant_id = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_CUSTOM: ["read", "write", "delete"]}},
        client_id=CLIENT_ID)

    org = oauth.resolve_oauth_access_token(cp, token)
    assert org is not None
    assert org["agent_scoped"] is True
    assert org["agent_id"] == grant_id
    assert org["acting_for_user_id"] == ADMIN_A
    assert set(org["agent_capabilities"]) == {"read", "write", "delete"}
    assert org["legacy_full_access"] is False
    # Graph matrix excludes the default graph.
    ha._require_action(org, "read", "t", graph_id=GA_CUSTOM)
    with pytest.raises(HTTPException) as exc:
        ha._require_action(org, "read", "t", graph_id=GA_DEFAULT)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403  # default target not writable

    # Agent ceiling caps an admin user: narrow the grant to read-only.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                capabilities=["read"], graph_scope={"mode": "all"},
                client_id=CLIENT_ID, agent_id=grant_id)
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["agent_capabilities"] == ["read"]
    ha._require_scope(org, "graphs:read", "t")
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403
    # Share columns are OFF by default for agents — even an admin user's token
    # cannot share unless the agent ceiling explicitly granted it.
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:share_internal", "t")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:share_external", "t")
    assert exc.value.status_code == 403

    # Restore write, then downgrade the human to viewer: next request shrinks.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"}, client_id=CLIENT_ID,
                agent_id=grant_id)
    org = oauth.resolve_oauth_access_token(cp, token)
    ha._require_scope(org, "graphs:write", "t")
    mem = next(m for m in cp.tables["org_memberships"]
               if m["user_id"] == ADMIN_A and m["org_id"] == ORG_A)
    mem["role"] = "viewer"
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["agent_capabilities"] == ["read"]
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:delete_content", "t")
    assert exc.value.status_code == 403

    # Removing the human from the org fails closed (token rejected).
    mem["status"] = "removed"
    assert oauth.resolve_oauth_access_token(cp, token) is None


# ── User-owned API key ceiling / downgrade ─────────────────────────────────

def test_user_owned_api_key_intersection_and_live_downgrade(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    token = "tt_16583agentkey" + "b" * 30
    _seed_key(cp, key_id="key-agent", plaintext=token,
              owner_user_id=ADMIN_A, scopes=["graphs:read"])
    org = resolve_api_key(cp, token)
    assert org is not None and org["agent_scoped"] is True
    assert org["acting_for_user_id"] == ADMIN_A
    assert org["agent_capabilities"] == ["read"]
    ha._require_scope(org, "graphs:read", "t")
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403

    # A write-scoped key is capped by a user downgraded to viewer.
    _seed_key(cp, key_id="key-agent", plaintext=token,
              owner_user_id=ADMIN_A, scopes=["graphs:write"])
    org = resolve_api_key(cp, token)
    assert {"read", "write", "delete"} <= set(org["agent_capabilities"])
    ha._require_scope(org, "graphs:write", "t")
    mem = next(m for m in cp.tables["org_memberships"]
               if m["user_id"] == ADMIN_A and m["org_id"] == ORG_A)
    mem["role"] = "viewer"
    org = resolve_api_key(cp, token)
    assert org["agent_capabilities"] == ["read"]
    assert org["legacy_full_access"] is False
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403
    mem["status"] = "removed"
    assert resolve_api_key(cp, token) is None

    # A non-UUID owner_user_id on a non-bootstrap key fails closed (no
    # membership can be proved); it never falls through with legacy access.
    bad = "tt_16583badholder" + "d" * 30
    _seed_key(cp, key_id="key-bad-owner", plaintext=bad,
              owner_user_id="not-a-uuid", scopes=["graphs:read"],
              created_via="dashboard")
    assert resolve_api_key(cp, bad) is None


def test_user_losing_graph_access_narrows_connected_agent(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    token = "tt_16583graphkey" + "c" * 30
    _seed_key(cp, key_id="key-graph", plaintext=token,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-graph", capabilities=["read", "write"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "write"], GA_DEFAULT: ["read"]}})
    cp.tables["org_permission_settings"].append({
        "org_id": ORG_A, "enabled": True, "mode": "enforce",
    })
    grant = {"grant_id": "g-1", "org_id": ORG_A, "principal_id": ADMIN_A,
             "principal_type": "user", "scope_id": GA_CUSTOM,
             "grant_kind": "steward", "status": "active",
             "expires_at": None}
    cp.tables["org_permission_grants"].append(grant)

    org = resolve_api_key(cp, token)
    assert org is not None
    assert org["agent_graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read", "write"]}}
    ha._require_action(org, "read", "t", graph_id=GA_CUSTOM)
    with pytest.raises(HTTPException) as exc:
        ha._require_action(org, "read", "t", graph_id=GA_DEFAULT)
    assert exc.value.status_code == 403

    # Losing access to the only granted graph empties the matrix immediately.
    grant["status"] = "revoked"
    org = resolve_api_key(cp, token)
    assert org["agent_graph_scope"] == {"mode": "selected", "graphs": {}}
    with pytest.raises(HTTPException) as exc:
        ha._require_action(org, "read", "t", graph_id=GA_CUSTOM)
    assert exc.value.status_code == 403


# ── OAuth 2.1 consent matrix ───────────────────────────────────────────────

def test_default_scope_grant_matches_only_the_default_graph(env):
    _, _, cp, _ = env
    cp.tables["org_permission_settings"].append(
        {"org_id": ORG_A, "enabled": True, "mode": "enforce"})
    cp.tables["org_permission_grants"].append({
        "grant_id": "g-default", "org_id": ORG_A, "principal_id": ADMIN_A,
        "principal_type": "user", "scope_id": "default",
        "grant_kind": "steward", "status": "active", "expires_at": None})
    caps = ap.user_capabilities(cp, ADMIN_A, ORG_A)
    assert caps["graph_ids"] == frozenset({GA_DEFAULT})


def test_graph_bound_key_reads_are_clamped_by_agent_scope(env):
    _, _, cp, _ = env
    from tortoise.key_permissions import can_read_graph, normalize_credential_policy
    from tortoise.supabase_control import resolve_api_key
    token = "tt_16583boundread" + "9" * 26
    _seed_key(cp, key_id="key-bound-read", plaintext=token,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"],
              graph_id=GA_CUSTOM)
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-bound-read", capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    cp.tables["org_permission_settings"].append(
        {"org_id": ORG_A, "enabled": True, "mode": "enforce"})
    org = resolve_api_key(cp, token)
    assert org["agent_graph_scope"] == {"mode": "selected", "graphs": {}}
    policy = normalize_credential_policy(org)
    assert not can_read_graph(policy, GA_CUSTOM)
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:read", "t")
    assert exc.value.status_code == 403
    cp.tables["org_permission_grants"].append({
        "grant_id": "g-custom", "org_id": ORG_A, "principal_id": ADMIN_A,
        "principal_type": "user", "scope_id": GA_CUSTOM,
        "grant_kind": "steward", "status": "active", "expires_at": None})
    org = resolve_api_key(cp, token)
    policy = normalize_credential_policy(org)
    assert can_read_graph(policy, GA_CUSTOM)
    ha._require_scope(org, "graphs:read", "t")


def test_consent_preview_and_grant_validation(env):
    _, _, cp, _ = env
    preview = oauth.consent_preview(cp, ADMIN_A, TEST_BASE, None)
    assert preview["org_id"] == ORG_A
    assert preview["permission_defaults"]["delete"] is True
    assert preview["permission_defaults"]["share_internal"] is False
    assert preview["permission_defaults"]["share_external"] is False
    graphs = {g["graph_id"]: g for g in preview["graphs"]}
    assert set(graphs) == {GA_DEFAULT, GA_CUSTOM}
    assert graphs[GA_CUSTOM]["default_actions"] == {
        "read": True, "write": True, "delete": True,
        "share_internal": False, "share_external": False}
    # Defaults and allow-list clamp to the scope the flow actually requested.
    preview_ro = oauth.consent_preview(
        cp, ADMIN_A, TEST_BASE, None, scope="mcp:read")
    ro_graph = next(g for g in preview_ro["graphs"]
                    if g["graph_id"] == GA_CUSTOM)
    assert ro_graph["default_actions"]["read"] is True
    assert ro_graph["default_actions"]["write"] is False
    assert ro_graph["default_actions"]["delete"] is False
    assert ro_graph["allowed_actions"] == ["read"]

    # Restricted graphs default to all columns unchecked.
    for row in cp.tables["graphs"]:
        if row["id"] == GA_CUSTOM:
            row["restricted"] = True
    preview = oauth.consent_preview(cp, ADMIN_A, TEST_BASE, None)
    restricted = next(g for g in preview["graphs"]
                      if g["graph_id"] == GA_CUSTOM)
    assert not any(restricted["default_actions"].values())
    # A restricted graph cannot be granted server-side either (selected or all).
    _, restricted_challenge = _pkce()
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=restricted_challenge,
            state="st", scope="mcp:read", resource=None,
            graph_scope={"mode": "selected", "graphs": {
                GA_CUSTOM: ["read"]}})
    assert exc.value.status == 403
    for row in cp.tables["graphs"]:
        if row["id"] == GA_CUSTOM:
            row["restricted"] = False

    # Requested scope caps the consent defaults and selectable columns.
    read_preview = oauth.consent_preview(
        cp, ADMIN_A, TEST_BASE, None, scope="mcp:read")
    assert read_preview["graphs"], read_preview
    for g in read_preview["graphs"]:
        assert g["default_actions"]["read"] is True
        assert g["default_actions"]["write"] is False
        assert g["default_actions"]["delete"] is False
        assert "write" not in g["allowed_actions"]
        assert "delete" not in g["allowed_actions"]

    # Granular scope + per-graph matrix persists the grant and canonical scope.
    _, challenge = _pkce()
    code, _ = oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp:read mcp:write mcp:delete", resource=None,
        graph_scope={"mode": "selected", "graphs": {
            GA_CUSTOM: ["read", "write", "delete"], GA_DEFAULT: ["read"]}})
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant is not None
    assert sorted(grant["capabilities"]) == ["delete", "read", "write"]
    assert grant["graph_scope"]["graphs"][GA_DEFAULT] == ["read"]
    code_row = next(r for r in cp.tables["oauth_codes"]
                    if r.get("code_hash") == oauth._sha256(code))
    assert code_row["scope"] == "mcp:read mcp:write mcp:delete"

    # Delete column checked without mcp:delete in scope is refused fail-closed.
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=challenge, state="st",
            scope="mcp:read mcp:write", resource=None,
            graph_scope={"mode": "selected", "graphs": {
                GA_CUSTOM: ["read", "write", "delete"]}})
    assert exc.value.error == "invalid_scope"

    # Share beyond the human's role is refused (member lacks share_external).
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=MEMBER_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=challenge, state="st",
            scope="mcp:read mcp:share_external", resource=None,
            graph_scope={"mode": "selected", "graphs": {
                GA_DEFAULT: ["read", "share_external"]}})
    assert exc.value.status == 403

    # Legacy scope keeps byte-identical code scope and creates no grant row.
    cp.tables["agent_grants"].clear()
    legacy_code, _ = oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp", resource=None)
    legacy_row = next(r for r in cp.tables["oauth_codes"]
                      if r.get("code_hash") == oauth._sha256(legacy_code))
    assert legacy_row["scope"] == "mcp"
    assert not cp.tables["agent_grants"]

    # Granted scope can never exceed the scope requested at authorization.
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=challenge, state="st",
            scope="mcp:read mcp:write", resource=None,
            requested_scope="mcp:read")
    assert exc.value.error == "invalid_scope"


def test_end_to_end_consent_exchange_and_mcp_action_gates(env):
    api_tc, mcp_tc, cp, _ = env
    verifier, challenge = _pkce()
    binding = oauth.mint_scope_binding(
        scope="mcp:read mcp:write", client_id=CLIENT_ID,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st-e2e")
    res = api_tc.post("/oauth/consent", json={
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-e2e",
        "scope": "mcp:read mcp:write",
        "requested_scope": "mcp:read mcp:write",
        "scope_binding": binding,
        "graph_scope": {"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write"]}},
    }, headers={"Authorization": "Bearer fake-session"})
    assert res.status_code == 200, res.text
    code = res.json()["code"]
    tok = api_tc.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT, "client_id": CLIENT_ID,
        "code_verifier": verifier,
    })
    assert tok.status_code == 200, tok.text
    access = tok.json()["access_token"]
    org = oauth.resolve_oauth_access_token(cp, access)
    assert org is not None
    assert org["agent_capabilities"] == ["read", "write"]
    ha._require_scope(org, "graphs:write", "t")
    ha._require_scope(org, "graphs:read", "t")
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:delete_content", "t")
    assert exc.value.status_code == 403

    mcp_tc.headers.update(_mcp_headers(access))
    # Write tool is allowed (read+write consented).
    rr = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_point", "arguments": {
            "kind": "statement",
            "content": "agent write allowed " + secrets.token_hex(4)}},
    })
    body = rr.text
    assert rr.status_code == 200
    assert "lacks the" not in body and '"isError": true' not in body, body
    # A destructive-risk ORDINARY write (create_entity) is a write, not a
    # delete: read+write with Delete OFF must still allow it.
    rr_w = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "tortoise_create_entity", "arguments": {
            "type": "object",
            "name": "agent-write-entity-" + secrets.token_hex(4)}},
    })
    assert "capability" not in rr_w.text.lower() and "lacks the" not in rr_w.text.lower(), rr_w.text
    # Destructive tool is refused (Delete column was NOT granted).
    rr2 = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_does_not_exist"}},
    })
    assert rr2.status_code == 200 or rr2.status_code in (400, 403)
    assert "delete" in rr2.text.lower() and (
        "capability" in rr2.text.lower()
        or "lacks" in rr2.text.lower()), rr2.text


def test_mcp_delete_gates_per_target_graph(env):
    _, mcp_tc, cp, _ = env
    token = "oat_delgraph_" + "e" * 38
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token, scope="mcp")
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write"],  # Delete OFF on the default graph
            GA_CUSTOM: ["read", "write", "delete"]}},
        client_id=CLIENT_ID)
    mcp_tc.headers.update(_mcp_headers(token))
    denied = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_x", "graph": GA_DEFAULT}}})
    assert denied.status_code in (200, 400, 403)
    assert "targeted graph" in denied.text.lower(), denied.text
    allowed = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_x", "graph": GA_CUSTOM}}})
    assert "targeted graph" not in allowed.text.lower(), allowed.text


# ── Multi-org isolation ────────────────────────────────────────────────────

def test_multi_org_isolation_token_and_graph_refusal(env):
    """One client, two orgs: grants and tokens stay strictly org-scoped."""
    api_tc, _, cp, _ = env
    grant_a = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=OWNER_A, client_id=CLIENT_ID,
        capabilities=["read"], graph_scope={"mode": "all"})
    grant_b = _seed_grant(
        cp, kind="oauth", org_id=ORG_B, user_id=OWNER_B, client_id=CLIENT_ID,
        capabilities=["read", "write"], graph_scope={"mode": "all"})
    assert grant_a != grant_b
    token_a = "oat_orgA_" + "d" * 40
    token_b = "oat_orgB_" + "c" * 40
    _seed_oauth_token(cp, user_id=OWNER_A, token=token_a,
                      scope="mcp:read", org_id=ORG_A)
    _seed_oauth_token(cp, user_id=OWNER_B, token=token_b,
                      scope="mcp:read mcp:write", org_id=ORG_B)
    org_a = oauth.resolve_oauth_access_token(cp, token_a)
    org_b = oauth.resolve_oauth_access_token(cp, token_b)
    assert org_a["org_id"] == ORG_A and org_b["org_id"] == ORG_B
    # Each token resolves ITS OWN org's grant — no cross-org reuse.
    assert org_a["agent_id"] == grant_a
    assert org_b["agent_id"] == grant_b
    assert org_a["agent_capabilities"] == ["read"]
    assert org_b["agent_capabilities"] == ["read", "write"]
    # Pausing the org-A grant leaves the org-B connection untouched.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=OWNER_A,
                client_id=CLIENT_ID, capabilities=["read"],
                graph_scope={"mode": "all"}, status="paused")
    assert oauth.resolve_oauth_access_token(cp, token_a)[
        "agent_capabilities"] == []
    assert oauth.resolve_oauth_access_token(cp, token_b)[
        "agent_capabilities"] == ["read", "write"]
    # A token naming an org its user is not a member of fails closed.
    outsider = "oat_orgX_" + "b" * 40
    _seed_oauth_token(cp, user_id=OWNER_A, token=outsider,
                      scope="mcp", org_id=ORG_B)
    assert oauth.resolve_oauth_access_token(cp, outsider) is None
    # The org-A credential can never resolve an org-B graph row.
    rows_a = [{"graph_id": "default", "stable_id": GA_DEFAULT,
               "kind": "default", "namespace": f"org_{ORG_A}"}]
    with pytest.raises(ma.GraphTargetError) as exc:
        ma.resolve_graph_target(ORG_A, GB_DEFAULT, rows=rows_a)
    # The refusal repeats only the caller's own argument; it never confirms
    # another workspace's graph and names no org-B row.
    assert "reachable from this workspace" in str(exc.value)
    assert "Org B" not in str(exc.value) and ORG_B not in str(exc.value)
    # Cross-org REST graph path is refused fail-closed (404, no data leak).
    key = "tt_16583orgkey" + "e" * 32
    _seed_key(cp, key_id="key-org-a", plaintext=key, owner_user_id=ADMIN_A,
              scopes=["graphs:read"])
    r = api_tc.get(
        f"/v1/graphs/{GB_DEFAULT}/packs?org_id={ORG_A}",
        headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 404, r.text
    assert GB_DEFAULT not in r.text
    r2 = api_tc.get(
        f"/v1/graphs/{GA_DEFAULT}/packs?org_id={ORG_B}",
        headers={"Authorization": f"Bearer {key}"})
    assert r2.status_code == 404, r2.text


# ── Connected Agents self-service + REST delete gate ───────────────────────

def test_connected_agents_crud_revocation_and_live_patch(env):
    api_tc, mcp_tc, cp, _ = env
    oauth_token = "oat_me_" + "f" * 44
    _seed_oauth_token(cp, user_id=ADMIN_A, token=oauth_token, scope="mcp",
                      last_used_at="2026-12-27T10:00:00+00:00")
    oauth_agent_id = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write", "delete"]}},
        client_id=CLIENT_ID)
    key_plain = "tt_16583meAgentKey" + "1" * 24
    _seed_key(cp, key_id="key-me", plaintext=key_plain,
              owner_user_id=ADMIN_A, name="Laptop agent",
              scopes=["graphs:read", "graphs:write"],
              last_used_at="2026-12-27T11:00:00+00:00")
    # Write granted, Delete explicitly off (the column is configurable).
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-me", capabilities=["read", "write"],
                graph_scope={"mode": "all"}, label="Laptop agent")

    res = api_tc.get("/v1/me/agents")
    assert res.status_code == 200, res.text
    agents = res.json()["agents"]
    assert {a["kind"] for a in agents} == {"oauth", "api_key"}
    oauth_entry = next(a for a in agents if a["kind"] == "oauth")
    key_entry = next(a for a in agents if a["kind"] == "api_key")
    assert oauth_entry["agent_id"] == oauth_agent_id
    assert oauth_entry["org_name"] == "Org A"
    assert oauth_entry["last_used_at"].startswith("2026-12-27T10:00")
    assert "delete" in oauth_entry["capabilities"]
    assert key_entry["last_used_at"].startswith("2026-12-27T11:00")
    assert key_entry["label"] == "Laptop agent"
    key_agent_id = key_entry["agent_id"]

    # REST delete action gate: a read/write key (no delete) gets 403.
    del_res = api_tc.delete(
        "/v1/sessions/whatever",
        headers={"Authorization": f"Bearer {key_plain}"})
    assert del_res.status_code == 403, del_res.text

    # PATCH narrows the OAuth agent to read-only, live on the next MCP call.
    mcp_tc.headers.update(_mcp_headers(oauth_token))
    before = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_point", "arguments": {
            "kind": "statement",
            "content": "before narrow " + secrets.token_hex(4)}},
    })
    assert before.status_code == 200 and "capability" not in before.text.lower(), before.text

    patched = api_tc.patch(f"/v1/me/agents/{oauth_agent_id}",
                           json={"capabilities": ["read"]})
    assert patched.status_code == 200, patched.text
    assert patched.json()["agent"]["capabilities"] == ["read"]
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant["capabilities"] == ["read"]
    token_row = next(r for r in cp.tables["oauth_access_tokens"]
                     if r.get("id") and r["client_id"] == CLIENT_ID)
    assert token_row["scope"] == "mcp:read"
    org = oauth.resolve_oauth_access_token(cp, oauth_token)
    assert org["agent_capabilities"] == ["read"]

    after = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_create_point", "arguments": {
            "kind": "statement",
            "content": "after narrow " + secrets.token_hex(4)}},
    })
    assert "capability" in after.text.lower() or "lacks" in after.text.lower(), after.text

    # PATCH on the API-key agent narrows it live too.
    patched_key = api_tc.patch(f"/v1/me/agents/{key_agent_id}",
                               json={"capabilities": ["read"]})
    assert patched_key.status_code == 200, patched_key.text
    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-me")
    assert krow["scopes"] == ["graphs:read"]
    r = api_tc.get("/v1/team", headers={"Authorization": f"Bearer {key_plain}"})
    assert r.status_code in (200, 403), r.text
    from tortoise.supabase_control import resolve_api_key
    assert resolve_api_key(cp, key_plain)["agent_capabilities"] == ["read"]

    # A member cannot manage another user's agent (ownership isolation).
    member_token = "tt_16583memberkey" + "2" * 20
    _seed_key(cp, key_id="key-member", plaintext=member_token,
              owner_user_id=MEMBER_A, scopes=["graphs:read"])
    member_agent = ap.find_connected_agent(cp, MEMBER_A,
                                           ap.agent_id_for(
                                               kind="api_key", org_id=ORG_A,
                                               user_id=MEMBER_A,
                                               credential_id="key-member"))
    assert member_agent is not None
    # Switch the session identity to the member for the next requests.
    session = ha.app.dependency_overrides[ha.get_current_user]

    async def _as_member():
        return {"user_id": MEMBER_A, "email": "member@example.com"}

    async def _verify_member(request):
        return {"user_id": MEMBER_A, "email": "member@example.com"}

    ha.app.dependency_overrides[ha.get_current_user] = _as_member
    import tortoise.hosted_api as _ha
    old_verify = _ha.verify_session_jwt
    _ha.verify_session_jwt = _verify_member
    try:
        # Member's own agent: escalation to share_external → 403.
        esc = api_tc.patch(
            f"/v1/me/agents/{member_agent['agent_id']}",
            json={"capabilities": ["read", "share_external"]})
        assert esc.status_code == 403, esc.text
        # Unknown graph → 400.
        badg = api_tc.patch(
            f"/v1/me/agents/{member_agent['agent_id']}",
            json={"graph_scope": {"mode": "selected",
                                  "graphs": {"g_nope": ["read"]}}})
        assert badg.status_code == 400, badg.text
        # Explicit null graph_scope must not silently expand to all graphs.
        nullg = api_tc.patch(
            f"/v1/me/agents/{member_agent['agent_id']}",
            json={"graph_scope": None})
        assert nullg.status_code == 400, nullg.text
        # Member cannot patch the admin's agent → 404 (no existence oracle).
        other = api_tc.patch(f"/v1/me/agents/{oauth_agent_id}",
                             json={"capabilities": ["read"]})
        assert other.status_code == 404
        # Pause takes effect live (read denied while paused), resume restores.
        pause = api_tc.patch(
            f"/v1/me/agents/{member_agent['agent_id']}",
            json={"status": "paused"})
        assert pause.status_code == 200, pause.text
        from tortoise.supabase_control import resolve_api_key as _res
        paused_org = _res(cp, member_token)
        assert paused_org["agent_capabilities"] == []
        with pytest.raises(HTTPException):
            ha._require_scope(paused_org, "graphs:read", "t")
        resume = api_tc.patch(
            f"/v1/me/agents/{member_agent['agent_id']}",
            json={"status": "active"})
        assert resume.status_code == 200, resume.text
        resumed_org = _res(cp, member_token)
        assert "read" in resumed_org["agent_capabilities"]
        # DELETE the member's agent → key revoked, resolve fails closed.
        gone = api_tc.delete(f"/v1/me/agents/{member_agent['agent_id']}")
        assert gone.status_code == 200, gone.text
        assert _res(cp, member_token) is None
        # Idempotent delete reports already.
        again = api_tc.delete(f"/v1/me/agents/{member_agent['agent_id']}")
        assert again.status_code == 200 and again.json()["already"] is True
        # Unknown agent → 404.
        assert api_tc.delete("/v1/me/agents/agt_nope").status_code == 404
    finally:
        ha.app.dependency_overrides[ha.get_current_user] = session
        _ha.verify_session_jwt = old_verify

    # DELETE the OAuth agent from the admin session → tokens revoked.
    gone = api_tc.delete(f"/v1/me/agents/{oauth_agent_id}")
    assert gone.status_code == 200, gone.text
    assert oauth.resolve_oauth_access_token(cp, oauth_token) is None
    assert all(r.get("revoked_at") for r in cp.tables["oauth_access_tokens"])
    remaining = api_tc.get("/v1/me/agents").json()["agents"]
    assert all(a["agent_id"] != oauth_agent_id for a in remaining)
    # DELETE the personal key → revoked.
    gone_key = api_tc.delete(f"/v1/me/agents/{key_agent_id}")
    assert gone_key.status_code == 200, gone_key.text
    from tortoise.supabase_control import resolve_api_key as _res2
    assert _res2(cp, key_plain) is None
def test_patch_graph_bound_agent_key_cannot_widen(env):
    api_tc, _, cp, _ = env
    from tortoise.key_permissions import can_write_graph, normalize_credential_policy
    from tortoise.supabase_control import resolve_api_key
    key_plain = "tt_16583boundKey" + "7" * 28
    _seed_key(cp, key_id="key-bound", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"],
              graph_id=GA_CUSTOM)
    agent_id = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-bound", capabilities=["read", "write"],
        graph_scope={"mode": "all"})
    # Effective policy pins writes to the key's bound graph even if a stored
    # grant carried mode=all.
    org = resolve_api_key(cp, key_plain)
    assert org is not None
    policy = normalize_credential_policy(org)
    assert can_write_graph(policy, GA_CUSTOM)
    assert not can_write_graph(policy, GA_DEFAULT)
    # PATCH refuses widening the graph scope past the binding.
    widened = api_tc.patch(f"/v1/me/agents/{agent_id}",
                           json={"graph_scope": {"mode": "all"}})
    assert widened.status_code == 400, widened.text
    other = api_tc.patch(
        f"/v1/me/agents/{agent_id}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_DEFAULT: ["read"]}}})
    assert other.status_code == 403, other.text
    narrowed = api_tc.patch(
        f"/v1/me/agents/{agent_id}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read"]}}})
    assert narrowed.status_code == 200, narrowed.text


def test_patch_after_role_downgrade_clamps_and_allows_status_change(env):
    api_tc, _, cp, _ = env
    key_plain = "tt_16583downgraded" + "3" * 24
    _seed_key(cp, key_id="key-down", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-down", capabilities=["read", "write", "delete",
                                         "share_external"],
        graph_scope={"mode": "all"}, label="downgraded agent")
    mem = next(m for m in cp.tables["org_memberships"]
               if m["user_id"] == ADMIN_A and m["org_id"] == ORG_A)
    mem["role"] = "viewer"
    # A status-only PATCH after the downgrade must succeed and clamp caps.
    res = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert res.status_code == 200, res.text
    agent = res.json()["agent"]
    assert agent["status"] == "paused"
    assert agent["capabilities"] == ["read"]
    assert cp.tables["agent_grants"][-1]["capabilities"] == ["read"]


def test_mcp_delete_gate_checks_the_resolved_target_graph(env):
    _, mcp_tc, cp, _ = env
    token = "oat_delmatrix_" + "7" * 32
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token,
                      scope="mcp:read mcp:write mcp:delete")
    # Delete ON default, OFF custom.
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write", "delete"],
            GA_CUSTOM: ["read", "write"]}})
    mcp_tc.headers.update(_mcp_headers(token))
    denied = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope", "graph": GA_CUSTOM}},
    })
    assert "delete" in denied.text.lower() and (
        "targeted graph" in denied.text.lower()
        or "required capability" in denied.text.lower()), denied.text

    # Delete ON custom only (default excluded): the same call passes the gate.
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_CUSTOM: ["read", "write", "delete"]}})
    allowed = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope", "graph": GA_CUSTOM}},
    })
    assert "required capability" not in allowed.text.lower()
    assert "targeted graph" not in allowed.text.lower()


def test_asymmetric_read_limited_key_not_widened_by_ceiling(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = "tt_16583asymKey" + "8" * 30
    _seed_key(cp, key_id="key-asym", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:write"])
    row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-asym")
    row["read_scope_mode"] = "selected"
    row["read_graph_ids"] = [GA_DEFAULT]
    org = resolve_api_key(cp, key)
    assert org is not None
    scope = org["agent_graph_scope"]
    assert scope["mode"] == "selected"
    assert "read" in scope["graphs"][GA_DEFAULT]
    assert "read" not in scope["graphs"].get(GA_CUSTOM, [])
    assert "write" in scope["graphs"].get(GA_CUSTOM, [])
    from tortoise.key_permissions import (
        can_read_graph,
        can_write_graph,
        normalize_credential_policy,
    )
    policy = normalize_credential_policy(org)
    assert can_read_graph(policy, GA_DEFAULT)
    assert not can_read_graph(policy, GA_CUSTOM)
    assert can_write_graph(policy, GA_CUSTOM)
    ha._require_action(org, "read", "t", graph_id=GA_DEFAULT)
    with pytest.raises(HTTPException) as exc:
        ha._require_action(org, "read", "t", graph_id=GA_CUSTOM)
    assert exc.value.status_code == 403
    ha._require_action(org, "write", "t", graph_id=GA_CUSTOM)


def test_consent_scope_binding_required_and_verified(env):
    api_tc, _, cp, _ = env
    _, challenge = _pkce()
    base = {
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "S256", "state": "st-bind",
        "scope": "mcp:read",
        "graph_scope": {"mode": "selected",
                        "graphs": {GA_DEFAULT: ["read"]}},
    }
    # Granular/matrix consent without a signed binding is refused.
    no_bind = api_tc.post("/oauth/consent", json=base,
                          headers={"Authorization": "Bearer fake"})
    assert no_bind.status_code == 400, no_bind.text
    # A binding for a different flow/scope is refused.
    wrong_bind = oauth.mint_scope_binding(
        scope="mcp:read", client_id=CLIENT_ID, redirect_uri=REDIRECT,
        code_challenge=challenge, state="other-state")
    bad = api_tc.post("/oauth/consent",
                      json={**base, "requested_scope": "mcp:read",
                            "scope_binding": wrong_bind},
                      headers={"Authorization": "Bearer fake"})
    assert bad.status_code == 400, bad.text
    # Valid binding but an elevated body scope is refused.
    bind = oauth.mint_scope_binding(
        scope="mcp:read", client_id=CLIENT_ID, redirect_uri=REDIRECT,
        code_challenge=challenge, state="st-bind")
    elevated = api_tc.post(
        "/oauth/consent",
        json={**base, "scope": "mcp:read mcp:write",
              "graph_scope": {"mode": "selected", "graphs": {
                  GA_DEFAULT: ["read", "write"]}},
              "requested_scope": "mcp:read", "scope_binding": bind},
        headers={"Authorization": "Bearer fake"})
    assert elevated.status_code == 400, elevated.text
    assert "invalid_scope" in elevated.text
    # Valid binding + matching requested scope succeeds.
    ok = api_tc.post(
        "/oauth/consent",
        json={**base, "requested_scope": "mcp:read",
              "scope_binding": bind},
        headers={"Authorization": "Bearer fake"})
    assert ok.status_code == 200, ok.text
    assert not any(r.get("revoked_at") for r in cp.tables["oauth_codes"])


def test_patch_mode_all_snapshots_non_restricted_graphs(env):
    api_tc, _, cp, _ = env
    token = "oat_modeall_" + "9" * 36
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token, scope="mcp")
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write"],
        graph_scope={"mode": "selected",
                     "graphs": {GA_DEFAULT: ["read", "write"]}})
    for row in cp.tables["graphs"]:
        if row["id"] == GA_CUSTOM:
            row["restricted"] = True
    res = api_tc.patch(f"/v1/me/agents/{aid}",
                       json={"graph_scope": {"mode": "all"}})
    assert res.status_code == 200, res.text
    scope = res.json()["agent"]["graph_scope"]
    assert scope["mode"] == "selected"
    assert GA_DEFAULT in scope["graphs"]
    assert GA_CUSTOM not in scope["graphs"]
    assert "write" in scope["graphs"][GA_DEFAULT]
    org = oauth.resolve_oauth_access_token(cp, token)
    assert GA_CUSTOM not in org["agent_graph_scope"]["graphs"]
    for row in cp.tables["graphs"]:
        if row["id"] == GA_CUSTOM:
            row["restricted"] = False


def test_consent_mode_all_validates_user_actions(env):
    _, _, cp, _ = env
    _, challenge = _pkce()
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=MEMBER_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=challenge, state="st",
            scope="mcp:read mcp:share_external", resource=None,
            graph_scope={"mode": "all"})
    assert exc.value.status == 403
    code, _ = oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp:read mcp:share_external", resource=None,
        graph_scope={"mode": "all"})
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    # Every accessible graph was selected at the full granted action set, so
    # the grant stays mode "all" (an explicit matrix would block org-level
    # surfaces) and carries the validated share_external capability.
    assert grant["graph_scope"] == {"mode": "all"}
    assert "share_external" in grant["capabilities"]
    assert code


def test_member_removal_revokes_personal_api_keys(env):
    api_tc, _, cp, _ = env
    key = "tt_16583removed" + "5" * 30
    _seed_key(cp, key_id="key-removed", plaintext=key,
              owner_user_id=MEMBER_A, scopes=["graphs:read"])
    from tortoise.supabase_control import resolve_api_key
    assert resolve_api_key(cp, key) is not None

    async def _as_owner():
        return {"user_id": OWNER_A, "email": "owner@example.com"}

    import tortoise.hosted_api as _ha
    old_override = _ha.app.dependency_overrides[_ha.get_current_user]
    _ha.app.dependency_overrides[_ha.get_current_user] = _as_owner
    try:
        res = api_tc.delete(f"/v1/organizations/{ORG_A}/members/{MEMBER_A}")
        assert res.status_code == 200, res.text
    finally:
        _ha.app.dependency_overrides[_ha.get_current_user] = old_override
    row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-removed")
    assert row["revoked_at"] is not None
    assert resolve_api_key(cp, key) is None



def test_patch_noop_preserves_asymmetric_read_scope_matrix(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = "tt_16583asymNoop" + "6" * 28
    _seed_key(cp, key_id="key-asym-noop", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:read"])
    row = next(r for r in cp.tables["api_keys"]
               if r["id"] == "key-asym-noop")
    row["read_scope_mode"] = "selected"
    row["read_graph_ids"] = []
    org = resolve_api_key(cp, key)
    assert org["agent_graph_scope"] == {"mode": "selected", "graphs": {}}
    with pytest.raises(HTTPException):
        ha._require_scope(org, "graphs:read", "t")
    agent_id = ap.find_connected_agent(
        cp, ADMIN_A, ap.agent_id_for(
            kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
            credential_id="key-asym-noop"))["agent_id"]
    assert api_tc.patch(f"/v1/me/agents/{agent_id}",
                        json={"status": "paused"}).status_code == 200
    assert api_tc.patch(f"/v1/me/agents/{agent_id}",
                        json={"status": "active"}).status_code == 200
    org = resolve_api_key(cp, key)
    assert org["agent_graph_scope"] == {"mode": "selected", "graphs": {}}
    with pytest.raises(HTTPException):
        ha._require_scope(org, "graphs:read", "t")

    # graphs:write + selected read keeps write on every graph, read only G1.
    _seed_key(cp, key_id="key-asym-w", plaintext="tt_16583asymW" + "4" * 30,
              owner_user_id=ADMIN_A, scopes=["graphs:write"])
    wrow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-asym-w")
    wrow["read_scope_mode"] = "selected"
    wrow["read_graph_ids"] = [GA_DEFAULT]
    wid = ap.find_connected_agent(
        cp, ADMIN_A, ap.agent_id_for(
            kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
            credential_id="key-asym-w"))["agent_id"]
    assert api_tc.patch(f"/v1/me/agents/{wid}",
                        json={"status": "paused"}).status_code == 200
    assert api_tc.patch(f"/v1/me/agents/{wid}",
                        json={"status": "active"}).status_code == 200
    w_org = resolve_api_key(cp, "tt_16583asymW" + "4" * 30)
    scope = w_org["agent_graph_scope"]
    assert "write" in scope["graphs"][GA_CUSTOM]
    assert "read" in scope["graphs"][GA_DEFAULT]
    assert "read" not in scope["graphs"].get(GA_CUSTOM, [])


# ── Review cycle 2 regressions ─────────────────────────────────────────────

def test_consent_default_all_graphs_is_org_wide(env):
    """The consent page always posts an explicit matrix; its "all graphs"
    default must be stored as mode=all so org-level surfaces stay reachable,
    while a genuinely narrowed matrix still refuses them."""
    _, _, cp, _ = env
    _, challenge = _pkce()
    oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp:read mcp:write mcp:delete", resource=None,
        graph_scope={"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write", "delete"],
            GA_CUSTOM: ["read", "write", "delete"]}})
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant is not None and grant["graph_scope"] == {"mode": "all"}
    token = "oat_orgwide_" + "c" * 40
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token,
                      scope="mcp:read mcp:write mcp:delete")
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["read_scope_mode"] == "legacy"
    assert org["agent_graph_scope"] == {"mode": "all"}
    # Org-level surfaces (packs/onboarding/overview) stay reachable.
    ha._reject_graph_bound_org_surface(org, "packs")

    # A narrowed matrix (one graph only) still refuses org-level surfaces.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "write", "delete"]}})
    narrowed = oauth.resolve_oauth_access_token(cp, token)
    assert narrowed["read_scope_mode"] == "selected"
    with pytest.raises(HTTPException):
        ha._reject_graph_bound_org_surface(narrowed, "packs")


def test_consent_rejects_ungrantable_actions_on_all_graphs(env):
    """`mode: all` must still validate the granted scope against the human's
    current role — a member cannot store share_external for later promotion."""
    _, _, cp, _ = env
    _, challenge = _pkce()
    with pytest.raises(oauth.OAuthError) as exc:
        oauth.issue_auth_code(
            cp, client_id=CLIENT_ID, user_id=MEMBER_A, base=TEST_BASE,
            redirect_uri=REDIRECT, code_challenge=challenge, state="st",
            scope="mcp:read mcp:share_external", resource=None,
            graph_scope={"mode": "all"})
    assert exc.value.status == 403
    assert ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=MEMBER_A, credential_kind="oauth",
        client_id=CLIENT_ID) is None


def test_patch_all_graph_scope_narrows_restricted_graphs(env):
    api_tc, _, cp, _ = env
    for row in cp.tables["graphs"]:
        if row["id"] == GA_CUSTOM:
            row["restricted"] = True
    _seed_oauth_token(cp, user_id=ADMIN_A, token="oat_restr_" + "a" * 40,
                      scope="mcp:read mcp:write")
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write"], graph_scope={"mode": "all"})
    res = api_tc.patch(f"/v1/me/agents/{aid}",
                       json={"graph_scope": {"mode": "all"}})
    assert res.status_code == 200, res.text
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant["graph_scope"]["mode"] == "selected"
    assert set(grant["graph_scope"]["graphs"]) == {GA_DEFAULT}
    assert GA_CUSTOM not in grant["graph_scope"]["graphs"]


def test_exhausted_selected_grant_does_not_display_or_patch_as_all(env):
    """A key narrowed to selected with zero granted graphs must not widen to
    mode=all on a status-only PATCH."""
    api_tc, _, cp, _ = env
    key_plain = "tt_16583exhausted" + "4" * 22
    _seed_key(cp, key_id="key-exh", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read"])
    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-exh")
    krow["read_scope_mode"] = "selected"
    krow["read_graph_ids"] = []
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A, key_id="key-exh",
        capabilities=["read"], graph_scope={"mode": "selected", "graphs": {}})
    res = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert res.status_code == 200, res.text
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-exh")
    assert grant["graph_scope"] == {"mode": "selected", "graphs": {}}


def test_delete_without_write_capability_still_deletes(env):
    """The consent matrix's Delete column is independent of Write: a
    read+delete agent resolves the target graph and passes the delete gates,
    while an agent without the delete capability is refused."""
    _, mcp_tc, cp, _ = env
    token = "oat_delonly_" + "9" * 38
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token,
                      scope="mcp:read mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "delete"],
                graph_scope={"mode": "all"})
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["agent_capabilities"] == ["delete", "read"]
    # REST delete gate (capability + target policy) passes without write.
    ha._require_scope(org, "graphs:delete_content", "delete_session")
    mcp_tc.headers.update(_mcp_headers(token))
    rr = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope"}}})
    text = rr.text.lower()
    for refusal in ("no writable graph", "cannot write", "writes are disabled",
                    "lacks the", "write scope", "required capability"):
        assert refusal not in text, rr.text
    # Positive control: the same call without the delete capability is refused.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read"],
                graph_scope={"mode": "all"})
    denied = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope"}}})
    assert "delete" in denied.text.lower() and (
        "capability" in denied.text.lower()
        or "lacks" in denied.text.lower()), denied.text


def test_dual_identity_audit_stamping_on_agent_calls(env, monkeypatch):
    """Every authorized or denied agent call records BOTH the agent id and
    the human it acts for."""
    import time as _time
    _, mcp_tc, cp, _ = env
    captured: list[dict] = []

    def _capture(*args, **kwargs):
        _POSITIONAL = ("org_id", "actor_user_id", "operation")
        for i, a in enumerate(args):
            if i < len(_POSITIONAL):
                kwargs[_POSITIONAL[i]] = a
        captured.append(kwargs)

    monkeypatch.setattr(ha._audit_logger, "append", _capture)
    token = "oat_audit_" + "5" * 40
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token, scope="mcp:read")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read"],
                graph_scope={"mode": "all"})
    org = oauth.resolve_oauth_access_token(cp, token)
    ha._require_scope(org, "graphs:read", "list_graphs")
    with pytest.raises(HTTPException):
        ha._require_scope(org, "graphs:write", "create_point")
    mcp_tc.headers.update(_mcp_headers(token))
    mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_list_graphs", "arguments": {}}})

    def _agent_rows() -> list[dict]:
        return [c for c in captured
                if str(c.get("operation", "")).startswith("agent_call")]

    deadline = _time.time() + 5
    while _time.time() < deadline and len(
            {r["detail"]["outcome"] for r in _agent_rows()}) < 2:
        _time.sleep(0.02)
    rows = _agent_rows()
    rest = [r for r in rows if r["detail"]["surface"] != "mcp"]
    assert {r["detail"]["outcome"] for r in rest} >= {"authorized", "denied"}
    for row in rest:
        assert row["detail"]["agent_id"] == org["agent_id"]
        assert row["detail"]["acting_for_user_id"] == ADMIN_A
        assert row["actor_user_id"] == ADMIN_A
        assert row["org_id"] == ORG_A
    deadline = _time.time() + 5
    while _time.time() < deadline and not any(
            r["detail"]["surface"] == "mcp" for r in rows):
        _time.sleep(0.02)
        rows = _agent_rows()
    mcp_rows = [r for r in rows if r["detail"]["surface"] == "mcp"]
    assert mcp_rows, rows
    assert mcp_rows[0]["detail"]["agent_id"] == org["agent_id"]
    assert mcp_rows[0]["detail"]["acting_for_user_id"] == ADMIN_A
    assert mcp_rows[0]["detail"]["tool"] == "tortoise_list_graphs"


def test_key_scope_shrink_still_narrows_after_grant_exists(env):
    """Narrowing a personal key (PATCH /v1/team/keys/{id}) must keep taking
    effect after an agent grant row has been materialised for it."""
    _, _, cp, _ = env
    key_plain = "tt_16583shrink" + "2" * 28
    _seed_key(cp, key_id="key-shrink", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-shrink",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})
    from tortoise.supabase_control import resolve_api_key, set_api_key_scopes
    before = resolve_api_key(cp, key_plain)
    assert "write" in before["agent_capabilities"]
    set_api_key_scopes(cp, key_id="key-shrink", scopes=["graphs:read"])
    after = resolve_api_key(cp, key_plain)
    assert after is not None
    assert "read" in after["agent_capabilities"]
    assert "write" not in after["agent_capabilities"]
    assert "delete" not in after["agent_capabilities"]
