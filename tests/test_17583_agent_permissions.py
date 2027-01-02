"""Perm-W3 (#17583) — User ∩ Agent enforcement, OAuth consent matrix parity,
multi-org agent isolation, and Connected Agents self-service."""
from __future__ import annotations

import base64
import hashlib
import json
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


def _api_key_fixture(marker: str) -> str:
    return "_".join(("tt", marker * 40))


def _access_token_fixture(marker: str) -> str:
    return "_".join(("oat", marker * 40))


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
    subject_id = client_id if kind == "oauth" else (key_id or "")
    aid = agent_id or ap.agent_id_for(
        kind=kind, org_id=org_id, user_id=user_id, subject_id=subject_id)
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


_LEGACY_V2_TOOLS = {
    "tortoise_create_entity": "create_entity",
    "tortoise_delete_point": "delete_entity",
    "tortoise_delete_knowledge": "delete_entity",
    "tortoise_delete_entity": "delete_entity",
    "tortoise_retract_point": "retract_entity",
    "tortoise_update_knowledge": "update_entity",
}


def _translate_legacy_mcp_body(body):
    if not isinstance(body, dict) or not isinstance(body.get("params"), dict):
        return body
    params = body["params"]
    name = params.get("name")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if name in _LEGACY_V2_TOOLS:
        params["name"] = "tortoise_admin_tool"
        inner = args
        if name == "tortoise_update_knowledge":
            inner = {"id": args.get("id")}
            props = {k: v for k, v in args.items()
                     if k not in ("id", "graph")}
            if props:
                inner["props"] = props
            if "graph" in args:
                inner["graph"] = args["graph"]
        params["arguments"] = {
            "name": _LEGACY_V2_TOOLS[name], "arguments": inner}
    elif name == "tortoise_list_graphs":
        params["name"] = "tortoise_read_tool"
        params["arguments"] = {
            "name": "graph_overview", "arguments": {"section": "graphs"}}
    return body


class _MCPClientCompat:
    def __init__(self, inner):
        self._inner = inner
        self.headers = inner.headers

    def post(self, url, **kwargs):
        if "json" in kwargs:
            kwargs["json"] = _translate_legacy_mcp_body(kwargs["json"])
        return self._inner.post(url, **kwargs)

    def __enter__(self):
        self._inner.__enter__()
        self.headers = self._inner.headers
        return self

    def __exit__(self, *exc):
        return self._inner.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _build_mcp_app():
    from tortoise.mcp_server import create_http_app
    mcp_app = create_http_app(allowed_origins=[])

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with mcp_app.lifespan(mcp_app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=mcp_app)])
    return _MCPClientCompat(TestClient(parent))


def _mcp_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _parse_mcp_result(resp) -> dict:
    assert resp.status_code == 200, resp.text
    text = resp.text.strip()
    if text.startswith("{"):
        msg = json.loads(text)
    else:
        data_lines = [
            line[len("data:"):].strip()
            for line in text.splitlines()
            if line.startswith("data:") and line[len("data:"):].strip()
        ]
        assert data_lines, f"no JSON-RPC payload in MCP response: {resp.text!r}"
        msg = json.loads(data_lines[-1])
    assert "error" not in msg, msg
    result = msg.get("result")
    assert isinstance(result, dict), msg
    return result


def _assert_mcp_tool_succeeded(resp) -> dict:
    result = _parse_mcp_result(resp)
    assert result.get("isError") is False, result
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        assert "error" not in sc, result
    return result


@pytest.fixture
def env(monkeypatch):
    import tortoise.abuse as abuse_mod
    import tortoise.embeddings as emb_mod
    import tortoise.supabase_control as sc

    quiesce_testclient_background_work(monkeypatch)
    # Prevent TestClient(ha.app)'s background _health_probe_loop from spawning
    # embedded redislite daemons inside short-lived per-test tempdirs.
    monkeypatch.setattr(
        ha, "_probe_db",
        lambda: {"ok": True, "latency_ms": 1.0, "error": None})
    monkeypatch.setenv("TORTOISE_PEPPER", "test-pepper-17583")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setenv("ABUSE_DISABLED", "1")
    monkeypatch.setenv("TORTOISE_TEST_CARVE_OUT", "1")
    monkeypatch.setenv("CONSENT_TOKEN_SECRET",
                       "oauth-mcp-test-secret-0123456789abcdef")
    monkeypatch.setattr(abuse_mod, "abuse_disabled", lambda: True)
    # Avoid cold SentenceTransformer model loading tripping the 10s HTTP MCP
    # wait bound during authorization tests.
    monkeypatch.setattr(emb_mod, "compute_embedding",
                        lambda text, max_tokens=512: [0.125] * 8)
    monkeypatch.setattr(emb_mod, "compute_embeddings",
                        lambda texts, max_tokens=512: [[0.125] * 8 for _ in texts])
    monkeypatch.setattr(emb_mod.EmbeddingModel, "get",
                        classmethod(lambda cls, load_timeout=None: None))
    monkeypatch.setattr(emb_mod.EmbeddingModel, "start_warm_up",
                        classmethod(lambda cls, load_timeout=None: None))
    monkeypatch.setattr(emb_mod.EmbeddingModel, "await_write_ready_reason",
                        classmethod(lambda cls, budget: None))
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


def test_empty_api_key_scopes_are_full_access_only_for_legacy_keys():
    assert ap.actions_from_api_scopes([], legacy_full_access=True) == {
        "read", "write", "delete"}
    assert ap.actions_from_api_scopes([], legacy_full_access=False) == frozenset()
    assert ap.actions_from_api_scopes(["graphs:write"]) == {
        "read", "write", "delete"}


def test_list_org_graphs_reads_only_real_graphs_columns():
    cp = _seed_cp()
    allowed = {"id", "org_id", "name", "kind", "namespace", "status",
               "recording", "created_at", "auto_inject", "restricted"}
    real_query = cp.query
    real_qwt = cp.query_with_total
    checked = 0

    def _check_select(table, kwargs):
        nonlocal checked
        if table == "graphs" and kwargs.get("select"):
            checked += 1
            bad = set(kwargs["select"]) - allowed
            assert not bad, f"selected non-existent graphs columns: {bad}"

    def strict_query(table, *args, **kwargs):
        _check_select(table, kwargs)
        return real_query(table, *args, **kwargs)

    def strict_qwt(table, *args, **kwargs):
        _check_select(table, kwargs)
        return real_qwt(table, *args, **kwargs)

    cp.query = strict_query
    cp.query_with_total = strict_qwt
    rows = ap.list_org_graphs(cp, ORG_A)
    assert checked >= 1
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
    token = _access_token_fixture("a")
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
    token = _api_key_fixture("b")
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
    bad = _api_key_fixture("c")
    _seed_key(cp, key_id="key-bad-owner", plaintext=bad,
              owner_user_id="not-a-uuid", scopes=["graphs:read"],
              created_via="dashboard")
    assert resolve_api_key(cp, bad) is None


def test_user_losing_graph_access_narrows_connected_agent(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    token = _api_key_fixture("d")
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
             "principal_type": "user", "scope_id": "engineering",
             "grant_kind": "steward", "status": "active",
             "expires_at": None}
    cp.tables["org_permission_grants"].append(grant)
    cp.seed("org_space_grants", [{**grant, "graph_id": GA_CUSTOM,
                                  "can_read": True, "can_write": True}])

    org = resolve_api_key(cp, token)
    assert org is not None
    assert org["agent_graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read", "write"]},
        "spaces": {GA_CUSTOM: {"engineering": {
            "actions": ["read", "write"], "allow_raw_sources": False}}}}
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
    assert ap.user_capabilities(cp, ADMIN_A, ORG_A)["graph_ids"] == frozenset()
    cp.seed("org_space_grants", [{**cp.tables["org_permission_grants"][0],
                                  "graph_id": "default", "can_read": True}])
    caps = ap.user_capabilities(cp, ADMIN_A, ORG_A)
    assert caps["graph_ids"] == frozenset({GA_DEFAULT})


def test_graph_bound_key_reads_are_clamped_by_agent_scope(env):
    _, _, cp, _ = env
    from tortoise.key_permissions import can_read_graph, normalize_credential_policy
    from tortoise.supabase_control import resolve_api_key
    token = _api_key_fixture("e")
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
        "principal_type": "user", "scope_id": "engineering",
        "grant_kind": "steward", "status": "active", "expires_at": None})
    cp.seed("org_space_grants", [{**cp.tables["org_permission_grants"][0],
                                  "graph_id": GA_CUSTOM, "can_read": True}])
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


def test_legacy_reconsent_reconciles_stale_grant_and_token_scope(env):
    _, _, cp, _ = env
    # A prior granular consent left a paused grant with share_external and a
    # narrowed graph matrix. Re-consenting with legacy scope=mcp must replace
    # the stale ceiling rather than keeping the old grant authoritative.
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write", "delete", "share_external"],
        graph_scope={"mode": "selected", "graphs": {
            GA_CUSTOM: ["read", "write", "delete"]}}, status="paused")
    _, challenge = _pkce()
    oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp", resource=None, requested_scope="mcp")
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant["status"] == "active"
    assert sorted(grant["capabilities"]) == ["delete", "read", "write"]
    assert grant["graph_scope"] == {"mode": "all"}

    # The token row's own scope remains an independent ceiling over the grant.
    scope_token = _access_token_fixture("scope")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=scope_token,
                      scope="mcp:read")
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write", "delete"], graph_scope={"mode": "all"})
    org = oauth.resolve_oauth_access_token(cp, scope_token)
    assert org["agent_capabilities"] == ["read"]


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
    # Active write tool is allowed (read+write consented; Delete OFF must still
    # allow ordinary writes such as create_entity).
    rr = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_entity", "arguments": {
            "type": "object",
            "name": "agent-write-allowed-" + secrets.token_hex(4)}},
    })
    res = _assert_mcp_tool_succeeded(rr)
    assert isinstance((res.get("structuredContent") or {}).get("node"), dict), res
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
    token = _access_token_fixture("f")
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
    denied_res = _parse_mcp_result(denied)
    assert denied_res.get("isError") is True, denied_res
    assert "cannot delete" in denied.text.lower(), denied.text
    assert "deletable graphs" in denied.text.lower(), denied.text
    assert GA_CUSTOM in denied.text, denied.text
    allowed = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_x", "graph": GA_CUSTOM}}})
    assert "cannot delete" not in allowed.text.lower(), allowed.text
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
    token_a = _access_token_fixture("g")
    token_b = _access_token_fixture("h")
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
    outsider = _access_token_fixture("i")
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
    key = _api_key_fixture("j")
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
    oauth_token = _access_token_fixture("k")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=oauth_token, scope="mcp",
                      last_used_at="2026-12-27T10:00:00+00:00")
    oauth_agent_id = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        capabilities=["read", "write", "delete"],
        graph_scope={"mode": "selected", "graphs": {
            GA_DEFAULT: ["read", "write", "delete"]}},
        client_id=CLIENT_ID)
    key_plain = _api_key_fixture("l")
    _seed_key(cp, key_id="key-me", plaintext=key_plain,
              owner_user_id=ADMIN_A, name="Laptop agent",
              scopes=["graphs:read", "graphs:write"],
              last_used_at="2026-12-27T11:00:00+00:00")
    # Write granted, Delete explicitly off (the column is configurable).
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-me", capabilities=["read", "write"],
                graph_scope={"mode": "all"}, label="Laptop agent")

    cp.tables["oauth_clients"][0]["client_name"] = "Claude"
    cp.tables["agent_grants"][0]["label"] = "Claude"
    res = api_tc.get("/v1/me/agents")
    assert res.status_code == 200, res.text
    agents = res.json()["agents"]
    assert {a["kind"] for a in agents} == {"oauth", "api_key"}
    oauth_entry = next(a for a in agents if a["kind"] == "oauth")
    key_entry = next(a for a in agents if a["kind"] == "api_key")
    assert oauth_entry["agent_id"] == oauth_agent_id
    assert oauth_entry["label"] == CLIENT_ID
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
        "params": {"name": "tortoise_create_entity", "arguments": {
            "type": "object",
            "name": "before-narrow-" + secrets.token_hex(4)}},
    })
    before_res = _assert_mcp_tool_succeeded(before)
    assert isinstance((before_res.get("structuredContent") or {}).get("node"), dict), before_res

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
        "params": {"name": "tortoise_create_entity", "arguments": {
            "type": "object",
            "name": "after-narrow-" + secrets.token_hex(4)}},
    })
    after_res = _parse_mcp_result(after)
    assert after_res.get("isError") is True, after_res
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
    member_token = _api_key_fixture("m")
    _seed_key(cp, key_id="key-member", plaintext=member_token,
              owner_user_id=MEMBER_A, scopes=["graphs:read"])
    member_agent = ap.find_connected_agent(cp, MEMBER_A,
                                           ap.agent_id_for(
                                               kind="api_key", org_id=ORG_A,
                                               user_id=MEMBER_A,
                                               subject_id="key-member"))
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
def test_oauth_status_or_graph_patch_does_not_widen_token_scope(env):
    api_tc, _, cp, _ = env
    token = _access_token_fixture("st")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token, scope="mcp:read")
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A, client_id=CLIENT_ID,
        capabilities=["read", "write", "delete"], graph_scope={"mode": "all"})
    # Graph-only PATCH clamps capabilities to existing token-row scope.
    res = api_tc.patch(f"/v1/me/agents/{aid}",
                       json={"graph_scope": {"mode": "all"}})
    assert res.status_code == 200, res.text
    assert res.json()["agent"]["capabilities"] == ["read"]
    # Status-only PATCH likewise preserves the scope ceiling.
    res2 = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "active"})
    assert res2.status_code == 200, res2.text
    assert res2.json()["agent"]["capabilities"] == ["read"]
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant["capabilities"] == ["read"]
    for table in ("oauth_access_tokens", "oauth_refresh_tokens"):
        assert {r["scope"] for r in cp.tables[table]} == {"mcp:read"}
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["agent_capabilities"] == ["read"]


def test_patch_graph_bound_agent_key_cannot_widen(env):
    api_tc, _, cp, _ = env
    from tortoise.key_permissions import can_write_graph, normalize_credential_policy
    from tortoise.supabase_control import resolve_api_key
    key_plain = _api_key_fixture("n")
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
    key_plain = _api_key_fixture("o")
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


def test_mcp_delete_gate_checks_the_resolved_target_graph(env, monkeypatch):
    _, mcp_tc, cp, _ = env
    audit = []
    monkeypatch.setattr(ha, "_emit_agent_call_audit_fields", lambda **kw: audit.append(kw))
    token = _access_token_fixture("p")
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
    denied_res = _parse_mcp_result(denied)
    assert denied_res.get("isError") is True, denied_res
    assert "cannot delete" in denied.text.lower(), denied.text
    assert GA_DEFAULT in denied.text, denied.text

    assert [row["outcome"] for row in audit] == ["denied"]
    assert audit[0]["acting_for_user_id"] == ADMIN_A
    assert audit[0]["agent_id"] == cp.tables["agent_grants"][0]["agent_id"]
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
    assert [row["outcome"] for row in audit] == ["denied", "authorized"]

    # The transport can stop waiting after the graph checks have passed.
    # Return its real timeout envelope from inside the authorized dispatch.
    from tortoise import mcp_server

    async def timed_out(name, arguments, *, version=None):
        return mcp_server._wait_bound_refusal_result(name, arguments, dispatched=True)

    monkeypatch.setattr(mcp_server, "_dispatch_with_ui_enrichment_inner", timed_out)
    timeout = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope", "graph": GA_CUSTOM}},
    })
    assert str(mcp_server.ERR_TIMEOUT) in timeout.text, timeout.text
    assert [row["outcome"] for row in audit] == ["denied", "authorized", "authorized"]


def test_asymmetric_read_limited_key_not_widened_by_ceiling(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = _api_key_fixture("q")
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
    token = _access_token_fixture("r")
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


def test_user_owned_agent_child_mint_delete_ceiling_and_owner_binding(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    parent_key = _api_key_fixture("cm")
    _seed_key(cp, key_id="key-child-mint", plaintext=parent_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write", "keys:manage"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-child-mint", capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    # Parent Delete column is OFF: a child whose write grant mirrors delete
    # cannot be minted (child_within_issuer must compare effective delete).
    denied = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert denied.status_code == 403, denied.text

    # A read-only child is allowed, stays bound to the human owner, and fails
    # closed when that human is removed.
    ok = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read"]})
    assert ok.status_code == 200, ok.text
    child_key = ok.json()["key"]
    child_row = next(r for r in cp.tables["api_keys"]
                     if r.get("id") == ok.json()["id"])
    assert child_row.get("owner_user_id") == ADMIN_A
    child_org = resolve_api_key(cp, child_key)
    assert child_org["agent_scoped"] is True
    assert child_org["acting_for_user_id"] == ADMIN_A

    # With Delete ON, a write-capable child may be minted but is still
    # owner-bound: a live role downgrade to viewer narrows it to read.
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-child-mint", capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})
    ok_write = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert ok_write.status_code == 200, ok_write.text
    write_child = ok_write.json()["key"]
    write_row = next(r for r in cp.tables["api_keys"]
                     if r.get("id") == ok_write.json()["id"])
    assert write_row.get("owner_user_id") == ADMIN_A
    mem = next(m for m in cp.tables["org_memberships"]
               if m["user_id"] == ADMIN_A and m["org_id"] == ORG_A)
    mem["role"] = "viewer"
    downgraded = resolve_api_key(cp, write_child)
    assert downgraded["agent_capabilities"] == ["read"]
    mem["status"] = "removed"
    assert resolve_api_key(cp, write_child) is None


def test_agent_scoped_provisioning_mint_respects_delete_ceiling(env):
    issuer = ap.stamp_agent_principal(
        {"org_id": ORG_A, "key_id": "key-create", "legacy_full_access": False,
         "scopes": ["graphs:read", "graphs:write", "graphs:create"],
         "graph_id": None, "delegation_depth": 0,
         "read_scope_mode": "legacy", "read_graph_ids": []},
        agent_id="agt_create", acting_for_user_id=ADMIN_A,
        capabilities=["read", "write"], graph_scope={"mode": "all"},
        legacy_full_access=False, preserve_scopes=["graphs:create"])
    assert issuer["agent_scoped"] is True
    with pytest.raises(HTTPException) as excinfo:
        ha._mint_graph_key(
            ORG_A, GA_DEFAULT, ["graphs:write"], None,
            session_user_id=ADMIN_A, issuer_org=issuer)
    assert excinfo.value.status_code == 403


def test_rotate_carries_agent_grant_narrowing_and_paused_status(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    parent_key = _api_key_fixture("cr")
    _seed_key(cp, key_id="key-rot-parent", plaintext=parent_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write", "keys:manage"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-rot-parent",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})
    minted = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert minted.status_code == 200, minted.text
    child_id = minted.json()["id"]
    child_plain = minted.json()["key"]

    # Narrow the child via /v1/me/agents (write/delete stripped, graph pinned).
    aid = ap.agent_id_for(kind="api_key", org_id=ORG_A,
                          user_id=ADMIN_A, subject_id=child_id)
    patch = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={"capabilities": ["read"],
              "graph_scope": {"mode": "selected",
                              "graphs": {GA_DEFAULT: ["read"]}}})
    assert patch.status_code == 200, patch.text
    assert resolve_api_key(cp, child_plain)["agent_capabilities"] == ["read"]

    rot = api_tc.post(
        f"/v1/team/keys/{child_id}/rotate", json={},
        headers={"Authorization": f"Bearer {parent_key}"})
    assert rot.status_code == 200, rot.text
    new_id = rot.json()["id"]
    new_plain = rot.json()["key"]
    new_aid = ap.agent_id_for(kind="api_key", org_id=ORG_A,
                              user_id=ADMIN_A, subject_id=new_id)
    new_grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id=new_id)
    assert new_grant is not None and new_grant["agent_id"] == new_aid
    assert new_grant["capabilities"] == ["read"]
    assert new_grant["graph_scope"] == {
        "mode": "selected", "graphs": {GA_DEFAULT: ["read"]}}
    rotated = resolve_api_key(cp, new_plain)
    assert rotated["agent_capabilities"] == ["read"]
    assert rotated["agent_graph_scope"]["graphs"] == {GA_DEFAULT: ["read"]}
    # Old key's grant is marked revoked and the old key itself fails closed.
    old_grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id=child_id)
    assert old_grant["status"] == "revoked"
    assert resolve_api_key(cp, child_plain) is None

    # Parent Delete OFF cannot rotate a write-all target (its mirrored
    # delete grant would widen the child past the issuer).
    _seed_key(cp, key_id="key-rot-target",
              plaintext=_api_key_fixture("ct"), owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-rot-parent", capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    denied = api_tc.post(
        "/v1/team/keys/key-rot-target/rotate", json={},
        headers={"Authorization": f"Bearer {parent_key}"})
    assert denied.status_code == 403, denied.text
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-rot-parent",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})

    # A paused grant stays paused across rotation.
    paused = api_tc.patch(f"/v1/me/agents/{new_aid}",
                          json={"status": "paused"})
    assert paused.status_code == 200, paused.text
    rot2 = api_tc.post(
        f"/v1/team/keys/{new_id}/rotate", json={},
        headers={"Authorization": f"Bearer {parent_key}"})
    assert rot2.status_code == 200, rot2.text
    rot2_plain = rot2.json()["key"]
    assert resolve_api_key(cp, rot2_plain)["agent_capabilities"] == []


def test_member_removal_revokes_personal_api_keys(env):
    api_tc, _, cp, _ = env
    key = _api_key_fixture("s")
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
    key = _api_key_fixture("t")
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
            subject_id="key-asym-noop"))["agent_id"]
    assert api_tc.patch(f"/v1/me/agents/{agent_id}",
                        json={"status": "paused"}).status_code == 200
    assert api_tc.patch(f"/v1/me/agents/{agent_id}",
                        json={"status": "active"}).status_code == 200
    org = resolve_api_key(cp, key)
    assert org["agent_graph_scope"] == {"mode": "selected", "graphs": {}}
    with pytest.raises(HTTPException):
        ha._require_scope(org, "graphs:read", "t")

    # graphs:write + selected read keeps write on every graph, read only G1.
    _seed_key(cp, key_id="key-asym-w", plaintext=_api_key_fixture("u"),
              owner_user_id=ADMIN_A, scopes=["graphs:write"])
    wrow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-asym-w")
    wrow["read_scope_mode"] = "selected"
    wrow["read_graph_ids"] = [GA_DEFAULT]
    wid = ap.find_connected_agent(
        cp, ADMIN_A, ap.agent_id_for(
            kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
            subject_id="key-asym-w"))["agent_id"]
    assert api_tc.patch(f"/v1/me/agents/{wid}",
                        json={"status": "paused"}).status_code == 200
    assert api_tc.patch(f"/v1/me/agents/{wid}",
                        json={"status": "active"}).status_code == 200
    w_org = resolve_api_key(cp, _api_key_fixture("u"))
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
    token = _access_token_fixture("v")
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
    _seed_oauth_token(cp, user_id=ADMIN_A, token=_access_token_fixture("w"),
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
    key_plain = _api_key_fixture("x")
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
    """The consent matrix's Delete column is independent of Write, so a
    read+delete agent must pass the delete gates on both surfaces."""
    _, mcp_tc, cp, _ = env
    token = _access_token_fixture("y")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token,
                      scope="mcp:read mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "delete"],
                graph_scope={"mode": "all"})
    org = oauth.resolve_oauth_access_token(cp, token)
    assert org["agent_capabilities"] == ["delete", "read"]
    ha._require_scope(org, "graphs:delete_content", "delete_session")
    mcp_tc.headers.update(_mcp_headers(token))
    rr = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_delete_point",
                   "arguments": {"id": "pt_nope"}}})
    assert "lacks the" not in rr.text.lower(), rr.text
    assert "write scope" not in rr.text.lower(), rr.text
    assert "writes are disabled" not in rr.text.lower(), rr.text
    assert "no writable graph" not in rr.text.lower(), rr.text
    assert "cannot write" not in rr.text.lower(), rr.text


def test_mcp_retract_requires_delete_while_invalidation_requires_write(env):
    """Retraction is a delete arm even through the update_knowledge container;
    invalidation remains a write arm."""
    from tortoise import mcp_server

    _, mcp_tc, cp, _ = env
    assert mcp_server._mcp_tool_action(
        "retract_entity", {"id": "p"}) == "delete"
    assert mcp_server._mcp_tool_action(
        "update_entity",
        {"id": "p", "props": {"invalid_at": "2027-01-01T00:00:00Z"}}) == "delete"
    assert mcp_server._mcp_tool_action(
        "update_entity",
        {"id": "p", "props": {
            "invalid_at": "2027-01-01T00:00:00Z",
            "corrected_by_id": "p2"}}) == "write"

    token = _access_token_fixture("r")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=token,
                      scope="mcp:read mcp:write")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    mcp_tc.headers.update(_mcp_headers(token))
    for tool, arguments in (
        ("tortoise_retract_point", {"id": "pt_missing"}),
        ("tortoise_update_knowledge",
         {"id": "pt_missing", "invalid_at": "2027-01-01T00:00:00Z"}),
    ):
        res = mcp_tc.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}})
        assert "required capability" in res.text.lower(), res.text
        assert "delete" in res.text.lower(), res.text
    # Invalidation needs write, which this token has; the capability gate lets
    # the call through to the missing-point contract.
    inv = mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_update_knowledge", "arguments": {
            "id": "pt_missing", "invalid_at": "2027-01-01T00:00:00Z",
            "corrected_by_id": "pt_other"}}})
    assert "required capability" not in inv.text.lower(), inv.text

    # A delete-capable (read+delete, no write) credential may retract through
    # both doors without being blocked by the write-scope gate.
    delete_token = _access_token_fixture("q")
    _seed_oauth_token(cp, user_id=OWNER_A, token=delete_token,
                      scope="mcp:read mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=OWNER_A,
                client_id=CLIENT_ID, capabilities=["read", "delete"],
                graph_scope={"mode": "all"})
    mcp_tc.headers.update(_mcp_headers(delete_token))
    for tool, arguments in (
        ("tortoise_retract_point", {"id": "pt_missing"}),
        ("tortoise_update_knowledge",
         {"id": "pt_missing", "invalid_at": "2027-01-01T00:00:00Z"}),
    ):
        res = mcp_tc.post("/mcp", json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}})
        assert "required capability" not in res.text.lower(), res.text
        assert "write scope" not in res.text.lower(), res.text
        assert "no writable graph" not in res.text.lower(), res.text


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
    token = _access_token_fixture("z")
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
    assert mcp_rows[0]["detail"]["tool"] == "tortoise_read_tool"


def test_api_key_row_scopes_stay_an_independent_agent_ceiling(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = _api_key_fixture("0")
    _seed_key(cp, key_id="key-shrink", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-shrink", capabilities=["read", "write", "delete"],
        graph_scope={"mode": "all"})
    org = resolve_api_key(cp, key)
    assert {"read", "write", "delete"} <= set(org["agent_capabilities"])
    # Admin shrinks the key row via the supported key-scope route.
    row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-shrink")
    row["scopes"] = ["graphs:read"]
    org = resolve_api_key(cp, key)
    assert org["agent_capabilities"] == ["read"]
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "t")
    assert exc.value.status_code == 403
    # The member cannot re-expand past the shrunken key through /v1/me/agents.
    widen = api_tc.patch(f"/v1/me/agents/{aid}",
                         json={"capabilities": ["read", "write"]})
    assert widen.status_code == 403, widen.text
    # A status-only PATCH after the shrink clamps to the key ceiling instead
    # of rejecting with a 403 on the stale stored capabilities.
    pause = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert pause.status_code == 200, pause.text
    assert pause.json()["agent"]["capabilities"] == ["read"]
    assert pause.json()["agent"]["status"] == "paused"

    # A minted key with empty scopes is a no-op, not full agent access.
    empty_key = _api_key_fixture("z")
    _seed_key(cp, key_id="key-minted-empty", plaintext=empty_key,
              owner_user_id=ADMIN_A, scopes=[], delegation_depth=0)
    empty_org = resolve_api_key(cp, empty_key)
    assert empty_org["legacy_full_access"] is False
    assert empty_org["agent_capabilities"] == []
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(empty_org, "graphs:read", "empty key")
    assert exc.value.status_code == 403


def test_zero_capability_legacy_agent_cannot_use_legacy_authority(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = _api_key_fixture("1")
    _seed_key(cp, key_id="key-zero", plaintext=key,
              owner_user_id=ADMIN_A, scopes=[],
              delegation_depth=None)
    aid = ap.agent_id_for(kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                          subject_id="key-zero")
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-zero", capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"}, agent_id=aid)
    assert resolve_api_key(cp, key)["legacy_full_access"] is True
    res = api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": []})
    assert res.status_code == 200, res.text
    org = resolve_api_key(cp, key)
    assert org["agent_capabilities"] == []
    assert org["legacy_full_access"] is False
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "team:manage", "kg test")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:read", "read test")
    assert exc.value.status_code == 403


def test_bound_agent_delete_ceiling_stays_pinned_to_the_bound_graph(env):
    """A graph-bound agent with a mode=all grant matrix must not widen
    delete to sibling graphs through the delete policy."""
    from tortoise.key_permissions import (
        can_delete_graph,
        normalize_credential_policy,
    )
    org = {
        "agent_scoped": True,
        "agent_capabilities": ["read", "delete"],
        "agent_graph_scope": {"mode": "all"},
        "graph_id": GA_CUSTOM,
        "scopes": ["graphs:read", "graphs:delete_content"],
        "write_scope_mode": "all",
        "read_scope_mode": "legacy",
    }
    policy = normalize_credential_policy(org)
    assert policy.delete_mode == "single"
    assert policy.delete_graph_id == GA_CUSTOM
    assert can_delete_graph(policy, GA_CUSTOM)
    assert not can_delete_graph(policy, GA_DEFAULT)


def test_empty_graph_selection_never_normalizes_to_all(env):
    _, _, cp, _ = env
    assert not ap.scope_equivalent_to_all(
        {"mode": "selected", "graphs": {}}, ["read"],
        allowed_graph_ids=None, org_graphs=[])
    _, challenge = _pkce()
    code, _ = oauth.issue_auth_code(
        cp, client_id=CLIENT_ID, user_id=ADMIN_A, base=TEST_BASE,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st",
        scope="mcp:read", resource=None,
        graph_scope={"mode": "selected", "graphs": {}})
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert grant["graph_scope"] == {"mode": "selected", "graphs": {}}
    assert code


def test_graph_bound_user_owned_key_keeps_secondary_read_grant(env):
    """A user-owned bound key keeps read_scope_mode/read_graph_ids extra reads."""
    from tortoise.key_permissions import (
        can_read_graph,
        can_write_graph,
        normalize_credential_policy,
    )
    from tortoise.supabase_control import resolve_api_key
    _, _, cp, _ = env
    key = _api_key_fixture("r")
    _seed_key(cp, key_id="key-bound-extra", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"],
              graph_id=GA_CUSTOM)
    row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-bound-extra")
    row["read_scope_mode"] = "selected"
    row["read_graph_ids"] = [GA_CUSTOM, GA_DEFAULT]
    org = resolve_api_key(cp, key)
    assert org is not None
    policy = normalize_credential_policy(org)
    assert can_read_graph(policy, GA_CUSTOM)
    assert can_read_graph(policy, GA_DEFAULT)
    assert can_write_graph(policy, GA_CUSTOM)
    assert not can_write_graph(policy, GA_DEFAULT)


def test_role_downgrade_strips_control_plane_scopes_from_user_keys(env):
    from tortoise.supabase_control import resolve_api_key
    _, _, cp, _ = env
    key = _api_key_fixture("c")
    _seed_key(cp, key_id="key-control", plaintext=key, owner_user_id=ADMIN_A,
              scopes=["graphs:read", "keys:manage", "team:manage",
                      "graphs:create", "graphs:delete"])
    org = resolve_api_key(cp, key)
    assert {"keys:manage", "team:manage", "graphs:create", "graphs:delete"} <= set(org["scopes"])
    mem = next(m for m in cp.tables["org_memberships"]
               if m["user_id"] == ADMIN_A and m["org_id"] == ORG_A)
    mem["role"] = "member"
    org = resolve_api_key(cp, key)
    assert "keys:manage" not in org["scopes"]
    assert "team:manage" not in org["scopes"]
    assert "graphs:create" not in org["scopes"]
    assert "graphs:delete" not in org["scopes"]
    assert org["legacy_full_access"] is False


def test_delete_only_agent_target_uses_delete_grant(env):
    import asyncio as _asyncio

    from tortoise.supabase_control import resolve_api_key
    _, _, cp, _ = env
    key = _api_key_fixture("d")
    _seed_key(cp, key_id="key-delete-only", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:delete_content"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-delete-only", capabilities=["delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_DEFAULT: ["delete"]}})
    org = resolve_api_key(cp, key)
    real_id, _ns = _asyncio.run(ha._resolve_ingest_target(
        ORG_A, GA_DEFAULT, org, require_write=False, require_delete=True))
    assert real_id == GA_DEFAULT


def test_sense_making_delete_requires_delete_capability_and_graph_column(env):
    import asyncio as _asyncio

    from tortoise import sense_making_routes as smr
    from tortoise.supabase_control import resolve_api_key
    _, _, cp, _ = env
    key = _api_key_fixture("sm")
    _seed_key(cp, key_id="key-sm-write", plaintext=key,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-sm-write", capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    org = resolve_api_key(cp, key)
    with pytest.raises(HTTPException) as exc:
        _asyncio.run(smr._authorize_workspace_access(
            org, "delete", "sense_making.delete"))
    assert exc.value.status_code == 403

    key2 = _api_key_fixture("sm2")
    _seed_key(cp, key_id="key-sm-deloff", plaintext=key2,
              owner_user_id=ADMIN_A,
              scopes=ap.api_scopes_for_actions(["read", "write", "delete"]))
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-sm-deloff",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "write"]}})
    org2 = resolve_api_key(cp, key2)
    with pytest.raises(HTTPException) as exc2:
        _asyncio.run(smr._authorize_workspace_access(
            org2, "delete", "sense_making.delete", graph_id=GA_CUSTOM))
    assert exc2.value.status_code == 403

    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-sm-deloff",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "write", "delete"]}})
    org3 = resolve_api_key(cp, key2)
    scoped, _, _ = _asyncio.run(smr._authorize_workspace_access(
        org3, "delete", "sense_making.delete", graph_id=GA_CUSTOM))
    assert scoped["graph_id"] == GA_CUSTOM


def test_sense_making_retract_uses_delete_authorization_and_sdk_archive_gate(env, monkeypatch):
    import asyncio as _asyncio

    from tortoise import sense_making_routes as smr
    from tortoise.ep_visibility import (
        ActionDeniedError,
        VisibilityFrame,
        ep_visibility_scope,
    )
    from tortoise.sdk import TortoiseSDK
    from tortoise.supabase_control import resolve_api_key

    _, _, cp, _ = env
    real_auth = smr._authorize_workspace_access
    # Route must authorize entity retraction as Delete, not Write.
    seen = []

    async def _fake_auth(org, action, surface, **kwargs):
        seen.append((action, surface))
        return org, {}, None

    async def _fake_run_write(request, scoped_org, do, **kwargs):
        return {"ok": True}

    monkeypatch.setattr(smr, "_authorize_workspace_access", _fake_auth)
    monkeypatch.setattr(smr, "_run_write", _fake_run_write)
    assert _asyncio.run(smr.post_retract_entity("entity-1", object(), org={})) == {
        "ok": True}
    assert seen == [("delete", "sense_making.entity_retract")]

    # A read+write credential cannot authorize delete; a read+delete-only one
    # can, and the SDK archive path requires can_delete without can_write.
    rw_key = _api_key_fixture("sm-rw")
    _seed_key(cp, key_id="key-sm-rw", plaintext=rw_key,
              owner_user_id=ADMIN_A,
              scopes=ap.api_scopes_for_actions(["read", "write"]))
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-sm-rw", capabilities=["read", "write"],
                graph_scope={"mode": "all"})
    with pytest.raises(HTTPException):
        _asyncio.run(real_auth(
            resolve_api_key(cp, rw_key), "delete", "sense_making.entity_retract"))

    del_key = _api_key_fixture("sm-del")
    _seed_key(cp, key_id="key-sm-del", plaintext=del_key,
              owner_user_id=ADMIN_A,
              scopes=ap.api_scopes_for_actions(["read", "delete"]))
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-sm-del", capabilities=["read", "delete"],
                graph_scope={"mode": "all"})
    del_org = resolve_api_key(cp, del_key)
    scoped, _, _ = _asyncio.run(real_auth(
        del_org, "delete", "sense_making.entity_retract"))
    assert scoped["agent_id"] == del_org["agent_id"]

    # Minimal SDK check for the delete-authorized archive branch.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        sdk = TortoiseSDK(
            db_path=td + "/sm-delete-17583.db",
            event_log_path=td + "/events-sm-delete-17583.jsonl",
        )
        target = sdk.create_entity("object", "Delete target")["node"]["id"]
        gates = {"can_read": True, "can_write": False, "can_delete": True,
                 "can_share_internal": True, "can_share_external": True}
        frame = VisibilityFrame(
            visible_ids=frozenset({target}), all_spaces=True,
            allow_raw_sources=True, action_gates=gates)
        with ep_visibility_scope(frame):
            res = sdk._update_entity(
                target, status="archived", _delete_action=True)
            assert res and res.get("status") in ("archived", "deprecated")
        deny = VisibilityFrame(
            visible_ids=frozenset({target}), all_spaces=True,
            allow_raw_sources=True,
            action_gates={**gates, "can_delete": False})
        with ep_visibility_scope(deny):
            with pytest.raises(ActionDeniedError) as caught:
                sdk._update_entity(target, status="archived", _delete_action=True)
            assert caught.value.code == "delete_denied"
        with pytest.raises(ValueError, match="_delete_action"):
            sdk.update_knowledge(target, status="archived", _delete_action=True)
        sdk.close()


def test_agent_visibility_action_gates_reflect_capabilities():
    scope = {
        "mode": "selected",
        "graphs": {"g1": ["read", "write"]},
        "spaces": {"g1": {"s1": {
            "actions": ["read", "write"], "allow_raw_sources": False}}},
    }
    frame = ap.agent_visibility(
        scope, "g1", "read", {}, capabilities=["read", "write"])
    assert frame is not None
    assert frame.action_gates["can_write"] is True
    assert frame.action_gates["can_delete"] is False
    assert frame.action_gates["can_share_internal"] is False
    assert frame.action_gates["can_share_external"] is False
    full = ap.agent_visibility(
        scope, "g1", "read", {},
        capabilities=["read", "write", "delete", "share_internal",
                      "share_external"])
    assert full is not None
    assert full.action_gates["can_delete"] is True
    assert full.action_gates["can_share_internal"] is True
    assert full.action_gates["can_share_external"] is True


def test_sdk_write_doors_enforce_space_visibility_and_action_gates(tmp_path, monkeypatch):
    from tortoise.ep_visibility import (
        ActionDeniedError,
        VisibilityFrame,
        ep_visibility_scope,
    )
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(
        db_path=str(tmp_path / "writes-17583.db"),
        event_log_path=str(tmp_path / "events-writes-17583.jsonl"),
    )
    visible = sdk._create_point("statement", "Visible claim", dedup=False)["id"]
    hidden = sdk._create_point("statement", "Hidden claim", dedup=False)["id"]
    hidden_entity = sdk.create_entity("object", "Hidden Entity")["node"]["id"]

    allow = VisibilityFrame(
        visible_ids=frozenset({visible}), all_spaces=True,
        allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": True, "can_delete": True,
                      "can_share_internal": True, "can_share_external": True},
    )
    with ep_visibility_scope(allow):
        assert sdk._update_point(hidden, content="tampered") == {}
        assert sdk._invalidate_point(hidden, visible)["invalidated"] is False
        with pytest.raises(ValueError):
            sdk._supersede_point(hidden, visible)
        with pytest.raises(ValueError):
            sdk._retract_point(hidden)
        assert sdk._update_entity(hidden_entity, description="tampered") == {}
        assert sdk._update_point(visible, confidence=0.7)["id"] == visible
        assert sdk._retract_point(visible)["status"] == "retracted"

    hidden_after = sdk.get_entity(hidden)
    assert hidden_after["content"] == "Hidden claim"
    assert not hidden_after.get("outdated")
    assert not sdk.get_entity(hidden_entity).get("description")

    write_denied = VisibilityFrame(
        visible_ids=frozenset({visible, hidden, hidden_entity}), all_spaces=True,
        allow_raw_sources=True,
        action_gates={"can_read": True, "can_write": False, "can_delete": True,
                      "can_share_internal": True, "can_share_external": True},
    )
    probe = sdk._create_point("statement", "Write gate probe", dedup=False)["id"]
    with ep_visibility_scope(write_denied):
        for call in (
            lambda: sdk._update_point(probe, confidence=0.4),
            lambda: sdk._invalidate_point(probe, hidden),
            lambda: sdk._supersede_point(probe, hidden),
            lambda: sdk._update_entity(hidden_entity, description="nope"),
        ):
            with pytest.raises(ActionDeniedError) as caught:
                call()
            assert caught.value.code == "write_denied"

    # Cold/record-only candidate: even if the projection cannot resolve the
    # entity, the truth-store candidates are checked before any record write.
    proj = sdk._get_proj()
    monkeypatch.setattr(proj, "_resolve_entity", lambda *a, **kw: [])
    monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
    with ep_visibility_scope(allow):
        assert sdk._update_entity(hidden_entity, description="cold-tampered") == {}
    rows = proj.g.query(
        "MATCH (n:Object {id:$id}) RETURN n.description",
        params={"id": hidden_entity}).result_set
    assert not rows or not rows[0][0]


def test_malformed_asymmetric_delete_guard_matches_write_guard(env):
    _, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key
    key = _api_key_fixture("2")
    _seed_key(cp, key_id="key-malformed", plaintext=key,
              owner_user_id=None, scopes=["graphs:write"])
    row = next(r for r in cp.tables["api_keys"]
               if r["id"] == "key-malformed")
    row["read_scope_mode"] = "selected"
    row["read_graph_ids"] = []
    org = resolve_api_key(cp, key)
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:write", "write test")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        ha._require_scope(org, "graphs:delete_content", "delete test")
    assert exc.value.status_code == 403


@pytest.mark.parametrize("via_group", [False, True])
def test_space_consent_exchange_and_live_enforcement(env, via_group):
    api, _, cp, _ = env
    cp.seed("org_permission_settings", [{"org_id": ORG_A, "mode": "enforce", "enabled": True}])
    cp.seed("org_permission_spaces", [{"org_id": ORG_A, "scope_id": "engineering",
                                       "name": "Engineering", "preset": "team_scoped"}])
    if via_group:
        cp.seed("org_group_members", [{"org_id": ORG_A, "group_id": "dev", "user_id": ADMIN_A}])
    grant = {"grant_id": "pg-space-1", "org_id": ORG_A,
             "principal_type": "group" if via_group else "user",
             "principal_id": "dev" if via_group else ADMIN_A,
             "scope_id": "engineering", "status": "active"}
    # The original grants table only admits user and API key principals.
    if not via_group:
        cp.seed("org_permission_grants", [grant])
    cp.seed("org_item_scopes", [
        {"org_id": ORG_A, "graph_namespace": f"org_{ORG_A}_{GA_CUSTOM}",
         "scope_id": sid, "item_id": iid}
        for sid, iid in [("engineering", "visible"), ("payroll", "hidden")]])
    mapping = {**grant, "grant_id": "sg-space-1", "graph_id": GA_CUSTOM,
               "can_read": True, "can_write": True, "can_delete": False,
               "allow_raw_sources": True}
    cp.seed("org_space_grants", [mapping, {**mapping, "grant_id": "sg-space-2",
                                         "principal_id": "someone-else",
                                         "graph_id": GA_DEFAULT}])
    verifier, challenge = _pkce()
    params = {"client_id": CLIENT_ID, "redirect_uri": REDIRECT,
              "code_challenge": challenge, "state": "space"}
    headers = {"Authorization": "Bearer fake-session"}
    response = api.get("/oauth/consent/preview", params={**params, "scope": "mcp"}, headers=headers)
    assert response.status_code == 200, response.text
    graph, = response.json()["graphs"]
    assert graph["graph_id"] == GA_CUSTOM
    space, = graph["spaces"]
    assert space["scope_id"] == "engineering"
    assert space["allowed_actions"] == ["read", "write"]
    assert space["allow_raw_sources"]
    choice = {"actions": ["read", "write"], "allow_raw_sources": True}
    matrix = {"mode": "selected", "graphs": {GA_CUSTOM: choice["actions"]},
              "spaces": {GA_CUSTOM: {"engineering": choice}}}
    body = {**params, "response_type": "code", "code_challenge_method": "S256",
            "requested_scope": "mcp", "scope": "mcp:read mcp:write",
            "scope_binding": oauth.mint_scope_binding(scope="mcp", **params),
            "graph_scope": matrix}
    mapping["allow_raw_sources"] = False
    assert api.post("/oauth/consent", json=body, headers=headers).status_code == 403
    mapping["allow_raw_sources"] = True
    approved = api.post("/oauth/consent", json=body, headers=headers)
    assert approved.status_code == 200, approved.text
    assert cp.tables["agent_grants"][0]["graph_scope"] == matrix
    exchange = api.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": approved.json()["code"],
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "code_verifier": verifier})
    assert exchange.status_code == 200, exchange.text
    token = exchange.json()["access_token"]

    def resolve():
        return oauth.resolve_oauth_access_token(cp, token)

    org = resolve()
    ha._require_action(org, "write", "test", graph_id=GA_CUSTOM)
    frame = ap.agent_visibility(org["agent_graph_scope"], GA_CUSTOM, "read", org["agent_space_items"])
    assert frame.visible_ids == {"visible"}
    assert frame.allowed_space_ids == {"engineering"} and frame.raw_allowed("engineering")
    assert not frame.raw_allowed("payroll")
    mapping.update(can_write=False, allow_raw_sources=False)
    org = resolve()
    assert not ap.agent_visibility(org["agent_graph_scope"], GA_CUSTOM, "read").raw_allowed("engineering")
    with pytest.raises(HTTPException):
        ha._require_action(org, "write", "test", graph_id=GA_CUSTOM)
    if via_group:
        cp.tables["org_group_members"].clear()
    else:
        mapping["status"] = "revoked"
    with pytest.raises(HTTPException):
        ha._require_action(resolve(), "read", "test", graph_id=GA_CUSTOM)


def test_missing_v2_tables_never_turn_a_space_id_into_graph_access(env, monkeypatch):
    _, _, cp, _ = env
    cp.seed("org_permission_settings", [{"org_id": ORG_A, "enabled": True, "mode": "enforce"}])
    cp.seed("org_permission_grants", [{
        "grant_id": "pg-legacy-1", "org_id": ORG_A, "principal_type": "user",
        "principal_id": ADMIN_A, "scope_id": GA_CUSTOM, "status": "active"}])
    query = cp.query
    qwt = cp.query_with_total

    def legacy_query(table, **kwargs):
        if table in {"org_group_members", "org_space_grants"}:
            raise RuntimeError("PGRST205 missing table")
        return query(table, **kwargs)

    def legacy_qwt(table, **kwargs):
        if table in {"org_group_members", "org_space_grants"}:
            raise RuntimeError("PGRST205 missing table")
        return qwt(table, **kwargs)

    monkeypatch.setattr(cp, "query", legacy_query)
    monkeypatch.setattr(cp, "query_with_total", legacy_qwt)
    assert oauth.consent_preview(cp, ADMIN_A, TEST_BASE, None)["graphs"] == []
    cp.tables["org_permission_settings"].clear()
    assert len(oauth.consent_preview(cp, ADMIN_A, TEST_BASE, None)["graphs"]) == 2


@pytest.mark.parametrize(("caps", "target", "expected"), [
    (["read", "delete"], GA_DEFAULT, 200),
    (["read"], GA_DEFAULT, 403),
    (["read", "write"], GA_DEFAULT, 403),
    (["read", "delete"], GA_CUSTOM, 403),
])
def test_session_delete_http_final_authorization(env, monkeypatch, tmp_path, caps, target, expected):
    from unittest.mock import AsyncMock, MagicMock

    api, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    token = _api_key_fixture("s")
    _seed_key(cp, key_id="session-key", plaintext=token, owner_user_id=ADMIN_A,
              scopes=ap.api_scopes_for_actions(caps))
    aid = _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                      key_id="session-key", capabilities=caps,
                      graph_scope={"mode": "selected", "graphs": {target: caps}})
    audit = []
    monkeypatch.setattr(ha, "_emit_agent_call_audit_fields", lambda **kw: audit.append(kw))
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    sdk = MagicMock()
    # Session deletion acquires a real checkpoint lease before removing the session.
    sdk._db_path = tmp_path / "graph.db"
    sdk._mutation_clock_scope.return_value = f"graph:file:{sdk._db_path}:{target}"
    project = sdk._get_proj.return_value
    project.g.query.side_effect = lambda query, **kw: MagicMock(
        result_set=[["s", "test"]] if "RETURN s.id, s.harness" in query else [])
    monkeypatch.setattr(ha, "_data_sdk_offloaded", AsyncMock(return_value=sdk))
    monkeypatch.setattr(ha, "_record_tenant_for_read", lambda org: None)
    monkeypatch.setattr(ha, "_remove_session_evidence", lambda *args: None)
    monkeypatch.setattr(ha, "_reconcile_capture_receipts", lambda *args: 0)
    response = api.delete("/v1/sessions/s", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == expected, response.text
    assert [r["outcome"] for r in audit] == ["authorized" if expected == 200 else "denied"]
    assert (audit[0]["agent_id"], audit[0]["acting_for_user_id"]) == (aid, ADMIN_A)
    if expected == 200:
        sdk._emit_event.assert_called_once_with("SessionDeleted", id="s")
        with pytest.raises(HTTPException):
            ha._require_scope(resolve_api_key(cp, token), "graphs:write", "create_point")
    else:
        project.g.query.assert_not_called()


def test_patch_graph_bound_key_retains_secondary_read_grant_and_blocks_escalation(env):
    api_tc, _, cp, _ = env
    token = _api_key_fixture("b")
    _seed_key(cp, key_id="key-bound-sec", plaintext=token,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"],
              graph_id=GA_CUSTOM)
    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-bound-sec")
    krow["read_scope_mode"] = "selected"
    krow["read_graph_ids"] = [GA_DEFAULT]

    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    agent = next(a for a in listed.json()["agents"] if a.get("key_id") == "key-bound-sec")
    assert agent["graph_scope"] == {
        "mode": "selected",
        "graphs": {GA_CUSTOM: ["read", "write", "delete"], GA_DEFAULT: ["read"]},
    }

    # Saving the listed graph_scope unchanged must succeed.
    same = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"graph_scope": agent["graph_scope"]})
    assert same.status_code == 200, same.text
    assert same.json()["agent"]["graph_scope"] == agent["graph_scope"]

    # Editing the bound graph while retaining the secondary read grant succeeds.
    narrowed = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read"],
                                         GA_DEFAULT: ["read"]}}})
    assert narrowed.status_code == 200, narrowed.text
    assert narrowed.json()["agent"]["graph_scope"] == {
        "mode": "selected",
        "graphs": {GA_CUSTOM: ["read"], GA_DEFAULT: ["read"]},
    }

    # Escalating the secondary read graph to write or delete is still refused (403).
    escalate = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read", "write", "delete"],
                                         GA_DEFAULT: ["read", "write"]}}})
    assert escalate.status_code == 403, escalate.text
    escalate_del = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read", "write", "delete"],
                                         GA_DEFAULT: ["read", "delete"]}}})
    assert escalate_del.status_code == 403, escalate_del.text


def test_pause_resume_oauth_agent_ignores_expired_narrow_tokens(env):
    api_tc, _, cp, _ = env
    expired_at = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    cp.tables["oauth_access_tokens"].append({
        "id": "at-expired-ro",
        "token_hash": oauth._sha256(_access_token_fixture("x")),
        "client_id": CLIENT_ID,
        "user_id": ADMIN_A,
        "org_id": ORG_A,
        "scope": "mcp:read",
        "expires_at": expired_at,
        "revoked_at": None,
        "created_at": expired_at,
        "last_used_at": None,
    })
    cp.tables["oauth_refresh_tokens"].append({
        "id": "rt-expired-ro",
        "token_hash": oauth._sha256(_access_token_fixture("x") + "_refresh"),
        "client_id": CLIENT_ID,
        "user_id": ADMIN_A,
        "org_id": ORG_A,
        "scope": "mcp:read offline_access",
        "expires_at": expired_at,
        "revoked_at": None,
        "created_at": expired_at,
    })

    live_token = _access_token_fixture("w")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=live_token,
                      scope="mcp:read mcp:write offline_access", org_id=ORG_A)
    aid = _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                      client_id=CLIENT_ID, capabilities=["read", "write"],
                      graph_scope={"mode": "all"})

    paused = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert paused.status_code == 200, paused.text
    assert paused.json()["agent"]["capabilities"] == ["read", "write"]

    resumed = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "active"})
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["agent"]["capabilities"] == ["read", "write"]

    live_at = next(r for r in cp.tables["oauth_access_tokens"]
                   if r["id"] != "at-expired-ro")
    live_rt = next(r for r in cp.tables["oauth_refresh_tokens"]
                   if r["id"] != "rt-expired-ro")
    assert set(live_at["scope"].split()) == {"mcp:read", "mcp:write", "offline_access"}
    assert set(live_rt["scope"].split()) == {"mcp:read", "mcp:write", "offline_access"}
    assert oauth.resolve_oauth_access_token(cp, live_token)[
        "agent_capabilities"] == ["read", "write"]


def test_selected_read_key_keeps_delete_when_write_removed(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    token = _api_key_fixture("d")
    _seed_key(cp, key_id="key-sel-del", plaintext=token,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write", "graphs:delete_content"])
    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-sel-del")
    krow["read_scope_mode"] = "selected"
    krow["read_graph_ids"] = [GA_DEFAULT]

    listed = api_tc.get("/v1/me/agents")
    agent = next(a for a in listed.json()["agents"] if a.get("key_id") == "key-sel-del")

    patched = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"capabilities": ["read", "delete"]})
    assert patched.status_code == 200, patched.text
    updated = patched.json()["agent"]
    assert updated["capabilities"] == ["read", "delete"]

    resolved = resolve_api_key(cp, token)
    assert set(resolved["agent_capabilities"]) == {"read", "delete"}
    assert "delete" in resolved["agent_graph_scope"]["graphs"][GA_DEFAULT]
    assert "delete" in resolved["agent_graph_scope"]["graphs"][GA_CUSTOM]
    assert "read" not in resolved["agent_graph_scope"]["graphs"][GA_CUSTOM]

    resave = api_tc.patch(
        f"/v1/me/agents/{agent['agent_id']}",
        json={"graph_scope": updated["graph_scope"]})
    assert resave.status_code == 200, resave.text


def test_pause_resume_legacy_admin_key_preserves_key_management_access(env):
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    token = _api_key_fixture("l")
    _seed_key(cp, key_id="key-legacy-adm", plaintext=token,
              owner_user_id=ADMIN_A, scopes=[], delegation_depth=None)
    aid = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-legacy-adm")

    before = resolve_api_key(cp, token)
    ha._require_keys_manage(before, "test before pause")

    paused = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert paused.status_code == 200, paused.text
    while_paused = resolve_api_key(cp, token)
    with pytest.raises(HTTPException) as exc:
        ha._require_keys_manage(while_paused, "test while paused")
    assert exc.value.status_code == 403

    resumed = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "active"})
    assert resumed.status_code == 200, resumed.text
    after = resolve_api_key(cp, token)
    ha._require_keys_manage(after, "test after resume")
    assert after["legacy_full_access"] is True


def test_large_workspace_over_50_graphs_supports_oauth_and_personal_keys(env):
    api_tc, mcp_tc, cp, _ = env
    from tortoise.key_permissions import (
        MAX_READ_GRAPH_IDS,
        normalize_credential_policy,
    )
    from tortoise.supabase_control import resolve_api_key

    existing = {g["id"] for g in cp.tables["graphs"] if g["org_id"] == ORG_A}
    extra_ids = []
    idx = 0
    while len(existing) + len(extra_ids) < MAX_READ_GRAPH_IDS + 2:
        gid = f"g_17583limit{idx:04d}"
        idx += 1
        extra_ids.append(gid)
        cp.tables["graphs"].append({
            "id": gid,
            "org_id": ORG_A,
            "name": f"Limit Graph {idx}",
            "kind": "custom",
            "namespace": f"org_{ORG_A}_{gid}",
            "deleted_at": None,
            "restricted": False,
        })
    all_gids = sorted(existing | set(extra_ids))
    assert len(all_gids) == MAX_READ_GRAPH_IDS + 2

    live_token = _access_token_fixture("z")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=live_token,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                      client_id=CLIENT_ID, capabilities=["read", "write"],
                      graph_scope={"mode": "all"})

    # 51 selected graphs (> 50 api_keys column bound) saves, normalizes, and
    # authenticates cleanly over MCP without failing policy normalization.
    ok51 = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {g: ["read", "write"]
                                         for g in all_gids[:MAX_READ_GRAPH_IDS + 1]}}})
    assert ok51.status_code == 200, ok51.text
    resolved51 = oauth.resolve_oauth_access_token(cp, live_token)
    assert resolved51 is not None
    policy51 = normalize_credential_policy(resolved51)
    assert len(policy51.read_graph_ids) == MAX_READ_GRAPH_IDS + 1
    assert len(policy51.write_graph_ids) == MAX_READ_GRAPH_IDS + 1
    mcp_res = mcp_tc.post("/mcp", headers=_mcp_headers(live_token), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert mcp_res.status_code == 200, mcp_res.text

    # Selecting all 52 graphs collapses to mode="all".
    ok_all = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {g: ["read", "write"] for g in all_gids}}})
    assert ok_all.status_code == 200, ok_all.text
    assert ok_all.json()["agent"]["graph_scope"] == {"mode": "all"}

    # Existing unbound personal key with selected Read + org-wide Write resolves
    # and normalizes cleanly across all 52 graphs.
    key_rw = _api_key_fixture("q")
    _seed_key(cp, key_id="key-52-rw", plaintext=key_rw, owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    krow_rw = next(r for r in cp.tables["api_keys"] if r["id"] == "key-52-rw")
    krow_rw["read_scope_mode"] = "selected"
    krow_rw["read_graph_ids"] = [GA_DEFAULT]
    resolved_rw = resolve_api_key(cp, key_rw)
    assert resolved_rw is not None
    policy_rw = normalize_credential_policy(resolved_rw)
    assert policy_rw.read_graph_ids == frozenset({GA_DEFAULT})
    assert len(policy_rw.write_graph_ids) == MAX_READ_GRAPH_IDS + 2

    # Unbound personal key with selected Read + org-wide Delete can be paused
    # and have its capabilities patched in a 52-graph workspace.
    key_rd = _api_key_fixture("r")
    _seed_key(cp, key_id="key-52-rd", plaintext=key_rd, owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:delete_content"])
    krow_rd = next(r for r in cp.tables["api_keys"] if r["id"] == "key-52-rd")
    krow_rd["read_scope_mode"] = "selected"
    krow_rd["read_graph_ids"] = [GA_DEFAULT]
    aid_rd = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-52-rd")
    paused_rd = api_tc.patch(f"/v1/me/agents/{aid_rd}", json={"status": "paused"})
    assert paused_rd.status_code == 200, paused_rd.text
    caps_rd = api_tc.patch(
        f"/v1/me/agents/{aid_rd}", json={"capabilities": ["read", "delete"]})
    assert caps_rd.status_code == 200, caps_rd.text

    # Non-agent API keys still enforce the 50-graph read/write policy bound.
    with pytest.raises(ValueError, match="more than 50 graphs"):
        normalize_credential_policy({
            "key_id": "k-plain",
            "scopes": ["graphs:read"],
            "read_scope_mode": "selected",
            "read_graph_ids": all_gids[:MAX_READ_GRAPH_IDS + 1],
        })
    with pytest.raises(ValueError, match="more than 50 graphs"):
        normalize_credential_policy({
            "key_id": "k-plain",
            "scopes": ["graphs:write"],
            "write_scope_mode": "selected",
            "write_graph_ids": all_gids[:MAX_READ_GRAPH_IDS + 1],
        })


def test_pause_resume_oauth_agent_preserves_distinct_live_session_scopes(env):
    api_tc, _, cp, _ = env
    ro_token = _access_token_fixture("1")
    rw_token = _access_token_fixture("2")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=ro_token,
                      scope="mcp:read offline_access", org_id=ORG_A)
    _seed_oauth_token(cp, user_id=ADMIN_A, token=rw_token,
                      scope="mcp:read mcp:write offline_access", org_id=ORG_A)
    aid = _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                      client_id=CLIENT_ID, capabilities=["read", "write"],
                      graph_scope={"mode": "all"})

    paused = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert paused.status_code == 200, paused.text
    assert paused.json()["agent"]["capabilities"] == ["read", "write"]
    assert oauth.resolve_oauth_access_token(cp, ro_token)["agent_capabilities"] == []
    assert oauth.resolve_oauth_access_token(cp, rw_token)["agent_capabilities"] == []

    resumed = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "active"})
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["agent"]["capabilities"] == ["read", "write"]

    ro_at = next(r for r in cp.tables["oauth_access_tokens"]
                 if r["token_hash"] == oauth._sha256(ro_token))
    rw_at = next(r for r in cp.tables["oauth_access_tokens"]
                 if r["token_hash"] == oauth._sha256(rw_token))
    ro_rt = next(r for r in cp.tables["oauth_refresh_tokens"]
                 if r["token_hash"] == oauth._sha256(ro_token + "_refresh"))
    rw_rt = next(r for r in cp.tables["oauth_refresh_tokens"]
                 if r["token_hash"] == oauth._sha256(rw_token + "_refresh"))
    assert set(ro_at["scope"].split()) == {"mcp:read", "offline_access"}
    assert set(ro_rt["scope"].split()) == {"mcp:read", "offline_access"}
    assert set(rw_at["scope"].split()) == {"mcp:read", "mcp:write", "offline_access"}
    assert set(rw_rt["scope"].split()) == {"mcp:read", "mcp:write", "offline_access"}
    assert oauth.resolve_oauth_access_token(cp, ro_token)["agent_capabilities"] == ["read"]
    assert oauth.resolve_oauth_access_token(cp, rw_token)["agent_capabilities"] == ["read", "write"]


def test_omitted_graph_delete_preview_discloses_resolved_custom_graph(env):
    """When a restricted credential omits `graph` and auto-targets a custom
    graph, graph_resolution disclosure must report that custom graph — never
    `default` / `workspace-default`."""
    from tortoise import mcp_server as ms

    _, mcp_tc, cp, _ = env
    # Seed an entity inside GA_CUSTOM so dry-run preview resolves real data
    # from the custom graph (not the default graph).
    seed_tok = _access_token_fixture("s")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=seed_tok,
                      scope="mcp:read mcp:write mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "write", "delete"]}})
    mcp_tc.headers.update(_mcp_headers(seed_tok))
    created = _assert_mcp_tool_succeeded(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_entity", "arguments": {
            "type": "object",
            "name": "custom-only-entity-" + secrets.token_hex(4)}},
    }))
    ent_id = (created.get("structuredContent") or {}).get("node", {}).get("id")
    assert isinstance(ent_id, str) and ent_id, created
    # Ordinary write omitting `graph` discloses the sole writable custom graph.
    create_disc = ((created.get("_meta") or {}).get("tortoise") or {}).get(
        "graph_resolution")
    assert create_disc == {
        "graph": GA_CUSTOM,
        "requested": None,
        "omitted": True,
        "source": "credential-scope",
    }, created

    # Delete-only-on-custom credential calling tortoise_delete_knowledge with
    # dry_run=True and omitted `graph` executes against GA_CUSTOM and reports
    # GA_CUSTOM (not "default" / "workspace-default").
    del_tok = _access_token_fixture("d")
    _seed_oauth_token(cp, user_id=OWNER_A, token=del_tok,
                      scope="mcp:read mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=OWNER_A,
                client_id=CLIENT_ID, capabilities=["read", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "delete"]}})
    mcp_tc.headers.update(_mcp_headers(del_tok))
    preview = _assert_mcp_tool_succeeded(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    }))
    sc = preview.get("structuredContent") or {}
    assert sc.get("dry_run") is True, preview
    assert sc.get("id") == ent_id or sc.get("target_id") == ent_id or (
        ent_id in json.dumps(sc)), preview
    disc = ((preview.get("_meta") or {}).get("tortoise") or {}).get(
        "graph_resolution")
    assert disc == {
        "graph": GA_CUSTOM,
        "requested": None,
        "omitted": True,
        "source": "credential-scope",
        "preview": True,
    }, preview
    disclosure_text = preview["content"][-1]["text"]
    assert GA_CUSTOM in disclosure_text, disclosure_text
    assert "not the workspace default" in disclosure_text, disclosure_text
    assert "preview" in disclosure_text.lower(), disclosure_text

    # Complement: when a custom-bound credential's resolved plan switches to
    # the default row, disclosure reports workspace-default.
    tokens = [ma._current_org_id.set(ORG_A),
              ma._current_graph_id.set(GA_CUSTOM)]
    try:
        info = ms._graph_disclosure(
            None, resolved_plan={"kind": "default", "stable_id": GA_DEFAULT})
    finally:
        ma._current_graph_id.reset(tokens[1])
        ma._current_org_id.reset(tokens[0])
    assert info == {
        "graph": "default",
        "requested": None,
        "omitted": True,
        "source": "workspace-default",
    }, info


def test_write_only_graphs_do_not_interfere_with_delete_targeting(env):
    """Write-only graphs must neither block omitted-graph delete auto-targeting
    nor appear in `Deletable graphs:` refusal hints."""
    _, mcp_tc, cp, _ = env
    ga_drafts = "g_17583adrafts0003"
    ga_archive = "g_17583aarchiv0004"
    cp.tables["graphs"].extend([
        {"id": ga_drafts, "org_id": ORG_A, "name": "drafts",
         "kind": "custom", "status": "active",
         "namespace": f"org_{ORG_A}_{ga_drafts}"},
        {"id": ga_archive, "org_id": ORG_A, "name": "archive",
         "kind": "custom", "status": "active",
         "namespace": f"org_{ORG_A}_{ga_archive}"},
    ])

    # Seed an entity in `work` (GA_CUSTOM).
    seed_tok = _access_token_fixture("w")
    _seed_oauth_token(cp, user_id=OWNER_A, token=seed_tok,
                      scope="mcp:read mcp:write mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=OWNER_A,
                client_id=CLIENT_ID, capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})
    mcp_tc.headers.update(_mcp_headers(seed_tok))
    created = _assert_mcp_tool_succeeded(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_entity", "arguments": {
            "graph": GA_CUSTOM,
            "type": "object",
            "name": "work-target-" + secrets.token_hex(4)}},
    }))
    ent_id = (created.get("structuredContent") or {}).get("node", {}).get("id")
    assert isinstance(ent_id, str) and ent_id, created

    # Grant Read/Delete on `work` and Read/Write on `drafts`, neither on default.
    tok = _access_token_fixture("t")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write mcp:delete")
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "delete"],
                    ga_drafts: ["read", "write"]}})
    mcp_tc.headers.update(_mcp_headers(tok))

    # 1. Omitting `graph` auto-targets `work` cleanly (not ambiguous with `drafts`).
    auto_del = _assert_mcp_tool_succeeded(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    }))
    disc = ((auto_del.get("_meta") or {}).get("tortoise") or {}).get(
        "graph_resolution")
    assert disc == {
        "graph": GA_CUSTOM,
        "requested": None,
        "omitted": True,
        "source": "credential-scope",
        "preview": True,
    }, auto_del

    # 2. Explicitly targeting `drafts` refuses deletion and lists only `work`.
    denied_drafts = _parse_mcp_result(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True, "graph": "drafts"}},
    }))
    assert denied_drafts.get("isError") is True, denied_drafts
    drafts_msg = denied_drafts["content"][0]["text"]
    assert "cannot delete" in drafts_msg.lower(), drafts_msg
    assert "deletable graphs:" in drafts_msg.lower(), drafts_msg
    hint_part = drafts_msg.lower().split("deletable graphs:", 1)[1]
    assert GA_CUSTOM in hint_part, drafts_msg
    assert ga_drafts not in hint_part and "drafts" not in hint_part, drafts_msg

    # 3. With two deletable graphs + write-only `drafts`, ambiguity refusal
    # and explicit-default refusal list ONLY the deletable graphs, never `drafts`.
    _seed_grant(cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
                client_id=CLIENT_ID, capabilities=["read", "write", "delete"],
                graph_scope={"mode": "selected", "graphs": {
                    GA_CUSTOM: ["read", "delete"],
                    ga_archive: ["read", "delete"],
                    ga_drafts: ["read", "write"]}})
    ambig = _parse_mcp_result(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    }))
    assert ambig.get("isError") is True, ambig
    ambig_msg = ambig["content"][0]["text"]
    assert "not deletable" in ambig_msg.lower(), ambig_msg
    assert GA_CUSTOM in ambig_msg and ga_archive in ambig_msg, ambig_msg
    assert ga_drafts not in ambig_msg and "drafts" not in ambig_msg.lower(), ambig_msg

    explicit_def = _parse_mcp_result(mcp_tc.post("/mcp", json={
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True, "graph": "default"}},
    }))
    assert explicit_def.get("isError") is True, explicit_def
    def_msg = explicit_def["content"][0]["text"]
    assert "cannot delete" in def_msg.lower(), def_msg
    assert GA_CUSTOM in def_msg and ga_archive in def_msg, def_msg
    assert ga_drafts not in def_msg and "drafts" not in def_msg.lower(), def_msg


def test_first_time_oauth_consent_recovers_missing_default_graph(env, monkeypatch):
    """An active org missing its default graph row must recover it before
    rendering the consent matrix so first-time OAuth consent never dead-ends
    with `No access selected` and Authorize disabled."""
    import tortoise.supabase_control as sc

    api_tc, _, cp, session = env
    # Clear the per-org mint retry backoff cache in case a prior test ran.
    sc._DEFAULT_ROW_MINT_RETRY.pop(ORG_A, None)
    cp.tables["graphs"] = [g for g in cp.tables["graphs"] if g["org_id"] != ORG_A]
    session["user_id"] = OWNER_A

    prev = api_tc.get(
        "/oauth/consent/preview",
        params={"scope": "mcp"},
        headers={"Authorization": "Bearer fake-session"},
    )
    assert prev.status_code == 200, prev.text
    body = prev.json()
    assert len(body["graphs"]) == 1, body
    recovered = body["graphs"][0]
    assert recovered["kind"] == "default", recovered
    assert recovered["restricted"] is False, recovered
    assert recovered["default_actions"]["read"] is True, recovered
    assert any(
        g["org_id"] == ORG_A and g["kind"] == "default"
        and g["id"] == recovered["graph_id"]
        and g["namespace"] == f"org_{ORG_A}"
        for g in cp.tables["graphs"]
    ), cp.tables["graphs"]

    # Completing consent against the recovered graph mints a valid auth code.
    _, challenge = _pkce()
    binding = oauth.mint_scope_binding(
        scope="mcp:read mcp:write", client_id=CLIENT_ID,
        redirect_uri=REDIRECT, code_challenge=challenge, state="st-heal")
    consent = api_tc.post("/oauth/consent", json={
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-heal",
        "scope": "mcp:read mcp:write",
        "requested_scope": "mcp:read mcp:write",
        "scope_binding": binding,
        "graph_scope": {"mode": "selected", "graphs": {
            recovered["graph_id"]: ["read", "write"]}},
    }, headers={"Authorization": "Bearer fake-session"})
    assert consent.status_code == 200, consent.text

    # Once a default row exists, preview does not re-invoke recovery.
    called = []
    monkeypatch.setattr(
        sc, "default_graph_for_credential",
        lambda *a, **k: called.append((a, k)))
    prev2 = api_tc.get(
        "/oauth/consent/preview",
        params={"scope": "mcp"},
        headers={"Authorization": "Bearer fake-session"},
    )
    assert prev2.status_code == 200, prev2.text
    assert called == []


def test_connected_agents_paginates_past_postgrest_1000_row_cap(env):
    """Connected Agents list/find/PATCH/DELETE must paginate oauth token tables
    so >1,000 historical rows never hide a live client or cause false 404s."""
    import types

    from tortoise.supabase_control import SupabaseControlPlane

    api_tc, _, cp, _ = env
    past_iso = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    # Seed 1,000 historical expired access + refresh rows whose IDs sort BEFORE
    # the live client's rows (0000..0999 < zzz-live-*).
    for idx in range(1000):
        cp.tables["oauth_access_tokens"].append({
            "id": f"0000-hist-at-{idx:04d}",
            "token_hash": oauth._sha256(f"hist-at-{idx}"),
            "client_id": f"hist-client-{idx % 5}",
            "user_id": ADMIN_A,
            "org_id": ORG_A,
            "scope": "mcp:read",
            "expires_at": past_iso,
            "revoked_at": None,
            "created_at": past_iso,
        })
        cp.tables["oauth_refresh_tokens"].append({
            "id": f"0000-hist-rt-{idx:04d}",
            "token_hash": oauth._sha256(f"hist-rt-{idx}"),
            "client_id": f"hist-client-{idx % 5}",
            "user_id": ADMIN_A,
            "org_id": ORG_A,
            "scope": "mcp:read offline_access",
            "expires_at": past_iso,
            "revoked_at": None,
            "created_at": past_iso,
        })

    # Seed the live client's rows AFTER the 1,000 historical rows, plus 1,000
    # expired historical rows for the SAME live client so PATCH's per-client
    # live-token scan is also forced across multiple pages.
    live_token = _access_token_fixture("z")
    for idx in range(1000):
        cp.tables["oauth_access_tokens"].append({
            "id": f"0001-same-at-{idx:04d}",
            "token_hash": oauth._sha256(f"same-at-{idx}"),
            "client_id": CLIENT_ID,
            "user_id": ADMIN_A,
            "org_id": ORG_A,
            "scope": "mcp:read mcp:write",
            "expires_at": past_iso,
            "revoked_at": None,
            "created_at": past_iso,
        })
    cp.tables["oauth_access_tokens"].append({
        "id": "zzz-live-at-0001",
        "token_hash": oauth._sha256(live_token),
        "client_id": CLIENT_ID,
        "user_id": ADMIN_A,
        "org_id": ORG_A,
        "scope": "mcp:read mcp:write",
        "expires_at": future_iso,
        "revoked_at": None,
        "created_at": future_iso,
    })
    cp.tables["oauth_refresh_tokens"].append({
        "id": "zzz-live-rt-0001",
        "token_hash": oauth._sha256(live_token + "_refresh"),
        "client_id": CLIENT_ID,
        "user_id": ADMIN_A,
        "org_id": ORG_A,
        "scope": "mcp:read mcp:write offline_access",
        "expires_at": future_iso,
        "revoked_at": None,
        "created_at": future_iso,
    })

    # Enforce PostgREST's 1,000-row cap on query / query_with_total and bind
    # the real keyset walker (`SupabaseControlPlane.query_all`) onto `cp`.
    real_qwt = cp.query_with_total
    page_calls: dict[str, int] = {}

    def capped_qwt(table, *args, **kwargs):
        rows, total = real_qwt(table, *args, **kwargs)
        if table in ("oauth_access_tokens", "oauth_refresh_tokens"):
            page_calls[table] = page_calls.get(table, 0) + 1
            if len(rows) > 1000:
                rows = rows[:1000]
        return rows, total

    cp.query_with_total = capped_qwt
    cp.query_all = types.MethodType(SupabaseControlPlane.query_all, cp)

    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)
    listed = ap.list_connected_agents(cp, ADMIN_A)
    assert [a["agent_id"] for a in listed] == [aid], listed
    assert page_calls.get("oauth_access_tokens", 0) >= 3, page_calls
    assert page_calls.get("oauth_refresh_tokens", 0) >= 2, page_calls
    assert ap.find_connected_agent(cp, ADMIN_A, aid) is not None

    # PATCH clamps the live token sitting past the 1,000-row boundary (not 404).
    patched = api_tc.patch(
        f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    assert patched.status_code == 200, patched.text
    assert patched.json()["agent"]["capabilities"] == ["read"]
    live_at = next(r for r in cp.tables["oauth_access_tokens"]
                   if r["id"] == "zzz-live-at-0001")
    assert live_at["scope"] == "mcp:read", live_at

    # DELETE finds and revokes the live client past the 1,000-row boundary.
    deleted = api_tc.delete(f"/v1/me/agents/{aid}")
    assert deleted.status_code == 200, deleted.text
    assert live_at["revoked_at"] is not None


def test_space_grants_paginate_past_postgrest_1000_row_cap(env):
    """Group memberships and Space grants must paginate past PostgREST's
    1,000-row cap so historical revoked grants never hide an active Space."""
    import types

    from tortoise.supabase_control import SupabaseControlPlane

    api_tc, _, cp, _ = env
    cp.seed("org_permission_settings", [
        {"org_id": ORG_A, "mode": "enforce", "enabled": True},
    ])
    cp.seed("org_permission_spaces", [
        {"org_id": ORG_A, "scope_id": "engineering",
         "name": "Engineering", "preset": "team_scoped"},
    ])
    # Seed 1,000 filler group memberships + 1 active group, 1,000 revoked
    # grants + 1,000 active-but-expired grants followed by 1 active grant.
    past_iso = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    cp.seed("org_group_members", [
        {"org_id": ORG_A, "group_id": f"0000-grp-{i:04d}", "user_id": ADMIN_A}
        for i in range(1000)
    ] + [
        {"org_id": ORG_A, "group_id": "zzz-live-grp", "user_id": ADMIN_A},
    ])
    cp.seed("org_space_grants", [
        {"grant_id": f"0000-rev-{i:04d}", "org_id": ORG_A,
         "principal_type": "group", "principal_id": "zzz-live-grp",
         "graph_id": GA_CUSTOM, "scope_id": "engineering",
         "status": "revoked", "can_read": True, "can_write": True}
        for i in range(1000)
    ] + [
        {"grant_id": f"0001-exp-{i:04d}", "org_id": ORG_A,
         "principal_type": "group", "principal_id": "zzz-live-grp",
         "graph_id": GA_CUSTOM, "scope_id": "engineering",
         "status": "active", "expires_at": past_iso, "revoked_at": None,
         "can_read": True, "can_write": True}
        for i in range(1000)
    ] + [
        {"grant_id": "zzz-active-0001", "org_id": ORG_A,
         "principal_type": "group", "principal_id": "zzz-live-grp",
         "graph_id": GA_CUSTOM, "scope_id": "engineering",
         "status": "active", "revoked_at": None, "can_read": True,
         "can_write": True, "can_delete": False, "allow_raw_sources": False},
    ])

    real_qwt = cp.query_with_total
    page_calls: dict[str, int] = {}

    def capped_qwt(table, *args, **kwargs):
        rows, total = real_qwt(table, *args, **kwargs)
        page_calls[table] = page_calls.get(table, 0) + 1
        if table in ("org_group_members", "org_space_grants") and len(rows) > 1000:
            rows = rows[:1000]
        return rows, total

    cp.query_with_total = capped_qwt
    cp.query_all = types.MethodType(SupabaseControlPlane.query_all, cp)

    prev = api_tc.get(
        "/oauth/consent/preview",
        params={"scope": "mcp"},
        headers={"Authorization": "Bearer fake-session"},
    )
    assert prev.status_code == 200, prev.text
    graphs = prev.json()["graphs"]
    assert len(graphs) == 1 and graphs[0]["graph_id"] == GA_CUSTOM, graphs
    assert [s["scope_id"] for s in graphs[0]["spaces"]] == ["engineering"]
    assert page_calls.get("org_group_members", 0) >= 2, page_calls
    assert page_calls.get("org_space_grants", 0) >= 2, page_calls
    # 1,001 groups must be batched (not 2,011 per-principal queries).
    assert sum(page_calls.values()) <= 40, page_calls


def test_incomplete_pagination_fails_closed_with_503(env):
    """An incomplete paginated walk (complete=False) must raise and surface
    HTTP 503 — never silently return [] or false 404."""
    api_tc, _, cp, _ = env
    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)
    real_query_all = cp.query_all

    def incomplete_tokens(table, *args, **kwargs):
        rows, complete = real_query_all(table, *args, **kwargs)
        if table == "oauth_access_tokens":
            return rows, False
        return rows, complete

    cp.query_all = incomplete_tokens
    with pytest.raises(ap.IncompletePaginationError):
        ap.list_connected_agents(cp, ADMIN_A)
    assert api_tc.get("/v1/me/agents").status_code == 503
    assert api_tc.patch(
        f"/v1/me/agents/{aid}", json={"status": "paused"}).status_code == 503
    assert api_tc.delete(f"/v1/me/agents/{aid}").status_code == 503

    # Incomplete Space grant walk fails closed on consent preview (503, not []).
    cp.seed("org_permission_settings", [
        {"org_id": ORG_A, "mode": "enforce", "enabled": True},
    ])

    def incomplete_spaces(table, *args, **kwargs):
        rows, complete = real_query_all(table, *args, **kwargs)
        if table == "org_space_grants":
            return rows, False
        return rows, complete

    cp.query_all = incomplete_spaces
    prev = api_tc.get(
        "/oauth/consent/preview",
        params={"scope": "mcp"},
        headers={"Authorization": "Bearer fake-session"},
    )
    assert prev.status_code == 503, prev.text


def test_historical_clients_do_not_cause_n_plus_one_queries(env):
    """500 expired historical OAuth clients + 1 live client must not trigger
    per-client N+1 lookups on list, PATCH, or include_inactive listings."""
    api_tc, _, cp, _ = env
    past_iso = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    for idx in range(500):
        cid = f"hist-client-{idx:04d}"
        cp.tables["oauth_clients"].append({
            "id": cid, "client_name": f"Old {idx}",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "mcp",
        })
        cp.tables["oauth_access_tokens"].append({
            "id": f"hist-at-{idx:04d}",
            "token_hash": oauth._sha256(f"hist-n1-at-{idx}"),
            "client_id": cid, "user_id": ADMIN_A, "org_id": ORG_A,
            "scope": "mcp:read", "expires_at": past_iso,
            "revoked_at": None, "created_at": past_iso,
        })
        cp.tables["oauth_refresh_tokens"].append({
            "id": f"hist-rt-{idx:04d}",
            "token_hash": oauth._sha256(f"hist-n1-rt-{idx}"),
            "client_id": cid, "user_id": ADMIN_A, "org_id": ORG_A,
            "scope": "mcp:read offline_access", "expires_at": past_iso,
            "revoked_at": None, "created_at": past_iso,
        })
    live_tok = _access_token_fixture("l")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=live_tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)

    real_query = cp.query
    real_qwt = cp.query_with_total
    count = 0

    def counting_query(*args, **kwargs):
        nonlocal count
        count += 1
        return real_query(*args, **kwargs)

    def counting_qwt(*args, **kwargs):
        nonlocal count
        count += 1
        return real_qwt(*args, **kwargs)

    cp.query = counting_query
    cp.query_with_total = counting_qwt

    # 1. GET /v1/me/agents (active only): bounded O(1) queries, not ~1,006.
    count = 0
    res = api_tc.get("/v1/me/agents")
    assert res.status_code == 200, res.text
    assert [a["agent_id"] for a in res.json()["agents"]] == [aid]
    assert count <= 15, f"expected <=15 queries for active list, got {count}"

    # 2. PATCH /v1/me/agents/{aid}: finds target without resolving 500 others.
    count = 0
    patched = api_tc.patch(
        f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    assert patched.status_code == 200, patched.text
    assert count <= 30, f"expected <=30 queries for PATCH, got {count}"

    # 3. include_inactive=True across all 501 clients: still batched, not N+1.
    count = 0
    all_agents = ap.list_connected_agents(cp, ADMIN_A, include_inactive=True)
    assert len(all_agents) == 501
    assert count <= 20, f"expected <=20 queries for include_inactive, got {count}"


def test_incomplete_pagination_count_42703_is_not_swallowed_as_schema_drift():
    """A returned row count matching a Postgres SQLSTATE (e.g. 42703) must
    never cause _safe_query_all to treat IncompletePaginationError as drift."""
    class _StubCp:
        def query_all(self, table, **kwargs):
            return [{}] * 42703, False

    with pytest.raises(ap.IncompletePaginationError):
        ap._safe_query_all(_StubCp(), "oauth_access_tokens", cursor="id")
    assert not ap._schema_drift(
        ap.IncompletePaginationError("incomplete (42703 rows returned)"))


def test_bulk_label_resolution_filters_to_requested_ids_in_large_tables():
    """Resolving >20 org names or CIMD client labels must use DB-side
    in-filtered batches rather than scanning entire global tables."""
    from tortoise.supabase_control import _encode_in_list

    # Verify PostgREST in.(...) quoting for CIMD URLs (colons/reserved chars).
    encoded = _encode_in_list(["plain_id", "https://a.example/client.json"])
    assert encoded == 'in.(plain_id,"https://a.example/client.json")', encoded

    target_orgs = [f"org-target-{i:02d}" for i in range(25)]
    target_clients = [f"https://app-{i:02d}.example.com/client.json" for i in range(25)]
    cp = _seed_cp()
    for oid in target_orgs:
        cp.tables["organizations"].append({
            "id": oid, "name": f"Workspace {oid}", "tier": "team",
            "graph_name": f"org_{oid}",
        })
    for idx, cid in enumerate(target_clients):
        cp.tables["oauth_clients"].append({
            "id": cid, "client_name": f"app-{idx:02d}.example.com",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "mcp",
        })

    # Verify DB-side in_filter is passed (not an unfiltered full-table scan).
    calls: list[tuple[str, object]] = []
    real_qwt = cp.query_with_total

    def recording_qwt(table, *args, **kwargs):
        in_f = kwargs.get("in_filter")
        calls.append((table, in_f))
        assert in_f is not None, f"unfiltered full-table scan on {table}!"
        return real_qwt(table, *args, **kwargs)

    cp.query_with_total = recording_qwt

    org_names = ap._org_name_map(cp, target_orgs)
    assert all(org_names[o] == f"Workspace {o}" for o in target_orgs)
    labels = ap._oauth_client_labels(cp, target_clients)
    assert all(
        labels[cid] == f"app-{idx:02d}.example.com"
        for idx, cid in enumerate(target_clients)
    ), labels
    assert len(calls) <= 4, f"expected bounded batched lookups, got {len(calls)}"


def test_patch_does_not_fail_or_skip_audit_on_post_write_read_outage(env, monkeypatch):
    """Once PATCH commits agent_grants, a post-write read outage must neither
    surface HTTP 503 nor drop the agent_scope_update audit record."""
    api_tc, _, cp, _ = env
    tok = _access_token_fixture("u")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    # Inject incomplete pagination on oauth_access_tokens ONLY after the
    # grant write has been persisted.
    wrote = False
    real_query = cp.query
    real_query_all = cp.query_all

    def spy_query(table, *args, **kwargs):
        nonlocal wrote
        res = real_query(table, *args, **kwargs)
        if table == "agent_grants" and kwargs.get("method") in ("POST", "PATCH"):
            wrote = True
        return res

    def failing_after_write(table, *args, **kwargs):
        if wrote and table == "oauth_access_tokens":
            return [], False
        return real_query_all(table, *args, **kwargs)

    cp.query = spy_query
    cp.query_all = failing_after_write

    res = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert res.status_code == 200, res.text
    assert res.json()["agent"]["status"] == "paused"
    assert len(audited) == 1 and audited[0]["action"] == "agent_scope_update"


def test_oauth_refresh_rotation_preserves_last_used_at(env):
    """Rotating an OAuth access token revokes the prior access row; active
    Connected Agents listings must retain its last_used_at timestamp."""
    api_tc, _, cp, _ = env
    used_at = (datetime.now(UTC) - timedelta(minutes=15)).isoformat()
    now_iso = datetime.now(UTC).isoformat()
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    old_tok = _access_token_fixture("o")
    new_tok = _access_token_fixture("n")
    cp.tables["oauth_access_tokens"].extend([
        {
            "id": "at-rotated-old",
            "token_hash": oauth._sha256(old_tok),
            "client_id": CLIENT_ID, "user_id": ADMIN_A, "org_id": ORG_A,
            "scope": "mcp:read", "expires_at": future_iso,
            "revoked_at": now_iso, "created_at": used_at,
            "last_used_at": used_at,
        },
        {
            "id": "at-rotated-new",
            "token_hash": oauth._sha256(new_tok),
            "client_id": CLIENT_ID, "user_id": ADMIN_A, "org_id": ORG_A,
            "scope": "mcp:read", "expires_at": future_iso,
            "revoked_at": None, "created_at": now_iso,
            "last_used_at": None,
        },
    ])
    res = api_tc.get("/v1/me/agents")
    assert res.status_code == 200, res.text
    agents = res.json()["agents"]
    assert len(agents) == 1, agents
    assert agents[0]["last_used_at"] == used_at, agents[0]


def test_api_key_patch_reuses_pre_fetched_key_row_without_post_write_reread(
    env, monkeypatch,
):
    """API-key PATCH must reuse the pre-fetched key row and never re-query
    api_keys after persisting agent_grants (which could fail without auditing)."""
    api_tc, _, cp, _ = env
    key_plain = _api_key_fixture("kp")
    _seed_key(cp, key_id="key-patch-reuse", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-patch-reuse")

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    wrote_grant = False
    post_write_api_key_patches = 0
    rpc_audit_ids: list[str] = []
    real_query = cp.query
    real_rpc = cp.rpc

    def spy_rpc(fn, body=None, **kwargs):
        if fn == "patch_connected_agent_grant" and isinstance(body, dict):
            aud = body.get("p_audit_event")
            if isinstance(aud, dict) and aud.get("id"):
                rpc_audit_ids.append(aud["id"])
        return real_rpc(fn, body, **kwargs)

    def spy_query(table, *args, **kwargs):
        nonlocal wrote_grant, post_write_api_key_patches
        method = kwargs.get("method", "GET")
        if wrote_grant and table == "api_keys" and method == "GET":
            raise RuntimeError("injected post-write api_keys GET failure")
        if wrote_grant and table == "api_keys" and method == "PATCH":
            post_write_api_key_patches += 1
        res = real_query(table, *args, **kwargs)
        if table == "agent_grants" and method in ("POST", "PATCH"):
            wrote_grant = True
        return res

    cp.rpc = spy_rpc
    cp.query = spy_query

    res = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert res.status_code == 200, res.text
    assert res.json()["agent"]["status"] == "paused"
    assert post_write_api_key_patches == 0
    assert len(rpc_audit_ids) == 1
    assert len(audited) == 1 and audited[0]["action"] == "agent_scope_update"
    assert audited[0].get("event_id") == rpc_audit_ids[0]


def test_upsert_agent_grant_patch_failure_raises_without_200_or_audit(
    env, monkeypatch,
):
    """A failed HTTP 400 PATCH on an existing agent_grants row must fail closed
    rather than swallowing drift, returning HTTP 200, and emitting a false audit."""
    api_tc, _, cp, _ = env
    tok = _access_token_fixture("u")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    real_query = cp.query

    def fail_grant_patch(table, *args, **kwargs):
        if table == "agent_grants" and kwargs.get("method") == "PATCH":
            err = RuntimeError("Supabase control-plane query failed (agent_grants): HTTP 400")
            err.status_code = 400
            raise err
        return real_query(table, *args, **kwargs)

    cp.query = fail_grant_patch

    with pytest.raises(RuntimeError, match="HTTP 400"):
        api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert audited == []

    cp.query = real_query
    listing = api_tc.get("/v1/me/agents")
    assert listing.status_code == 200, listing.text
    agents = [a for a in listing.json()["agents"] if a["agent_id"] == aid]
    assert len(agents) == 1 and agents[0]["status"] == "active"


def test_upsert_agent_grant_helper_propagates_400_and_rejects_zero_row_patch():
    """Direct guard on `ap.upsert_agent_grant` (used by OAuth consent):
    an HTTP 400 PATCH error must propagate (never swallowed as drift) and a
    zero-row PATCH result must raise instead of silently claiming success."""
    cp = _seed_cp()
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    real_query = cp.query

    def fail_400(table, *args, **kwargs):
        if table == "agent_grants" and kwargs.get("method") == "PATCH":
            err = RuntimeError("Supabase control-plane query failed (agent_grants): HTTP 400")
            err.status_code = 400
            raise err
        return real_query(table, *args, **kwargs)

    cp.query = fail_400
    with pytest.raises(RuntimeError, match="HTTP 400"):
        ap.upsert_agent_grant(
            cp, agent_id=aid, org_id=ORG_A, user_id=ADMIN_A,
            credential_kind="oauth", client_id=CLIENT_ID,
            capabilities=["read"], graph_scope={"mode": "all"}, status="active")

    def empty_patch(table, *args, **kwargs):
        if table == "agent_grants" and kwargs.get("method") == "PATCH":
            return []
        return real_query(table, *args, **kwargs)

    cp.query = empty_patch
    with pytest.raises(RuntimeError, match="matched 0 rows"):
        ap.upsert_agent_grant(
            cp, agent_id=aid, org_id=ORG_A, user_id=ADMIN_A,
            credential_kind="oauth", client_id=CLIENT_ID,
            capabilities=["read"], graph_scope={"mode": "all"}, status="active")


def test_delete_only_delegated_api_key_works_over_mcp_and_rest(env):
    """A delegated (delegation_depth=0) API key narrowed to Delete-only must be
    admitted on both MCP and REST delete surfaces (not 403 KEY_NOT_USER_MINTED),
    while a delegated key with zero data scopes stays rejected."""
    api_tc, mcp_tc, cp, _ = env
    parent_key = _api_key_fixture("dp")
    _seed_key(cp, key_id="key-del-parent", plaintext=parent_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write", "keys:manage"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-del-parent",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})

    minted = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert minted.status_code == 200, minted.text
    child_id = minted.json()["id"]
    child_plain = minted.json()["key"]

    aid = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id=child_id)
    patch = api_tc.patch(
        f"/v1/me/agents/{aid}", json={"capabilities": ["delete"]})
    assert patch.status_code == 200, patch.text
    child_row = next(r for r in cp.tables["api_keys"] if r["id"] == child_id)
    assert child_row["delegation_depth"] == 0
    assert child_row["scopes"] == ["graphs:delete_content"]

    # Seed a real entity on GA_DEFAULT so MCP delete preview returns a genuine
    # non-error preview (verifying JSON-RPC result, not just HTTP 200).
    created = _assert_mcp_tool_succeeded(mcp_tc.post(
        "/mcp", headers=_mcp_headers(parent_key), json={
            "jsonrpc": "2.0", "id": 100, "method": "tools/call",
            "params": {"name": "tortoise_create_entity", "arguments": {
                "type": "object",
                "name": "delete-parity-target-" + secrets.token_hex(4)}},
        }))
    ent_id = (created.get("structuredContent") or {}).get("node", {}).get("id")
    assert isinstance(ent_id, str) and ent_id, created

    # MCP delete preview succeeds end-to-end (genuine preview, not isError).
    mcp_res = mcp_tc.post("/mcp", headers=_mcp_headers(child_plain), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    })
    preview = _assert_mcp_tool_succeeded(mcp_res)
    assert (preview.get("structuredContent") or {}).get("dry_run") is True, preview

    # Non-agent-scoped Delete-only API key (owner_user_id=None) also succeeds
    # end-to-end over both MCP and REST (not Key lacks graphs:write scope).
    non_agent_del = _api_key_fixture("nd")
    _seed_key(cp, key_id="key-non-agent-del", plaintext=non_agent_del,
              owner_user_id=None, scopes=["graphs:delete_content"])
    non_agent_mcp = mcp_tc.post("/mcp", headers=_mcp_headers(non_agent_del), json={
        "jsonrpc": "2.0", "id": 101, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    })
    na_preview = _assert_mcp_tool_succeeded(non_agent_mcp)
    assert (na_preview.get("structuredContent") or {}).get("dry_run") is True, na_preview
    na_rest = api_tc.delete(
        "/v1/sessions/sess-missing-check",
        headers={"Authorization": f"Bearer {non_agent_del}"})
    assert na_rest.status_code == 404, na_rest.text

    # REST session deletion is admitted (not 403 KEY_NOT_USER_MINTED — a
    # missing session returns 404 after passing auth & scope gates).
    rest_res = api_tc.delete(
        "/v1/sessions/sess-missing-check",
        headers={"Authorization": f"Bearer {child_plain}"})
    assert rest_res.status_code == 404, rest_res.text

    # Zero-scope delegated key stays rejected with 403 KEY_NOT_USER_MINTED on both.
    zero_key = _api_key_fixture("dz")
    _seed_key(cp, key_id="key-del-zero", plaintext=zero_key,
              owner_user_id=ADMIN_A, scopes=[], delegation_depth=0)
    mcp_zero = mcp_tc.post("/mcp", headers=_mcp_headers(zero_key), json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_delete_knowledge", "arguments": {
            "id": ent_id, "dry_run": True}},
    })
    assert mcp_zero.status_code == 403, mcp_zero.text
    assert "KEY_NOT_USER_MINTED" in mcp_zero.text
    rest_zero = api_tc.delete(
        "/v1/sessions/sess-missing-check",
        headers={"Authorization": f"Bearer {zero_key}"})
    assert rest_zero.status_code == 403, rest_zero.text
    assert "KEY_NOT_USER_MINTED" in rest_zero.text


def test_rotate_delegated_child_preserves_independent_delete_and_enforces_ceiling(
    env,
):
    """Rotating a delegated Read+Delete or Delete-only child preserves
    graphs:delete_content, while a parent without Delete cannot rotate it."""
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    parent_key = _api_key_fixture("rp")
    _seed_key(cp, key_id="key-rotdel-parent", plaintext=parent_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write", "keys:manage"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-rotdel-parent",
                capabilities=["read", "write", "delete"],
                graph_scope={"mode": "all"})

    # 1. Read+Delete delegated child retains Read+Delete after rotation.
    m1 = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert m1.status_code == 200, m1.text
    c1_id = m1.json()["id"]
    aid1 = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id=c1_id)
    p1 = api_tc.patch(
        f"/v1/me/agents/{aid1}", json={"capabilities": ["read", "delete"]})
    assert p1.status_code == 200, p1.text

    r1 = api_tc.post(
        f"/v1/team/keys/{c1_id}/rotate", json={},
        headers={"Authorization": f"Bearer {parent_key}"})
    assert r1.status_code == 200, r1.text
    resolved1 = resolve_api_key(cp, r1.json()["key"])
    assert resolved1 is not None
    assert sorted(resolved1["agent_capabilities"]) == ["delete", "read"]

    # 2. Delete-only delegated child retains Delete-only after rotation.
    m2 = api_tc.post(
        "/v1/team/keys", headers={"Authorization": f"Bearer {parent_key}"},
        json={"scopes": ["graphs:read", "graphs:write"]})
    assert m2.status_code == 200, m2.text
    c2_id = m2.json()["id"]
    aid2 = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id=c2_id)
    p2 = api_tc.patch(
        f"/v1/me/agents/{aid2}", json={"capabilities": ["delete"]})
    assert p2.status_code == 200, p2.text

    r2 = api_tc.post(
        f"/v1/team/keys/{c2_id}/rotate", json={},
        headers={"Authorization": f"Bearer {parent_key}"})
    assert r2.status_code == 200, r2.text
    resolved2 = resolve_api_key(cp, r2.json()["key"])
    assert resolved2 is not None
    assert resolved2["agent_capabilities"] == ["delete"]

    # 3. A Read-only parent (no write/delete) cannot rotate a Delete child.
    ro_parent = _api_key_fixture("ro")
    _seed_key(cp, key_id="key-rotdel-ro-parent", plaintext=ro_parent,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "keys:manage"])
    _seed_grant(cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
                key_id="key-rotdel-ro-parent",
                capabilities=["read"], graph_scope={"mode": "all"})
    denied = api_tc.post(
        f"/v1/team/keys/{r1.json()['id']}/rotate", json={},
        headers={"Authorization": f"Bearer {ro_parent}"})
    assert denied.status_code == 403, denied.text


def test_query_by_ids_enforces_encoded_url_byte_budget_with_real_httpx():
    """query_by_ids must bound actual percent-encoded query bytes (including
    select, filters, order, limit, and cursor reservation) below max_url_chars."""
    import httpx

    from tortoise.supabase_control import SupabaseControlPlane

    cimd_ids = [
        f"https://agent-{i:02d}.example.com/oauth/client-metadata.json?v=1&env=prod"
        for i in range(50)
    ]
    by_id = {cid: {"client_id": cid, "client_name": f"Agent {i:02d}"}
             for i, cid in enumerate(cimd_ids)}
    observed_query_bytes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed_query_bytes.append(len(request.url.query))
        in_raw = request.url.params.get("client_id", "")
        assert in_raw.startswith("in.(") and in_raw.endswith(")")
        matched = [row for cid, row in by_id.items() if cid in in_raw]
        matched.sort(key=lambda r: r["client_id"])
        total = len(matched)
        headers = {
            "Content-Range": f"0-{max(total - 1, 0)}/{total}" if total else "*/0",
        }
        return httpx.Response(200, json=matched, headers=headers)

    cp = SupabaseControlPlane(url="https://example.supabase.co",
                              service_key="service-role-test")
    cp._http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rows, complete = cp.query_by_ids(
            "oauth_clients", "client_id", cimd_ids,
            select=["client_id", "client_name"],
            filters=[("org_id", "eq", "org_test")],
            cursor="client_id",
            max_url_chars=2048,
        )
    finally:
        cp._http.close()

    assert complete is True
    assert len(rows) == 50
    assert len(observed_query_bytes) >= 2
    assert all(n <= 2048 for n in observed_query_bytes), observed_query_bytes

    # Also verify cursor != column reserves cursor bytes so page 2 stays bounded.
    item_query_bytes: list[int] = []
    saw_cursor_page = False
    space_ids = [f"space-{i:02d}-long-identifier-segment" for i in range(40)]

    def item_handler(request: httpx.Request) -> httpx.Response:
        nonlocal saw_cursor_page
        item_query_bytes.append(len(request.url.query))
        in_raw = request.url.params.get("scope_id", "")
        if space_ids[0] not in in_raw:
            return httpx.Response(200, json=[], headers={"Content-Range": "*/0"})
        gt_val = request.url.params.get("item_id")
        if gt_val == "gt.item_0001":
            saw_cursor_page = True
            return httpx.Response(
                200,
                json=[{"item_id": "item_0002", "scope_id": space_ids[0]}],
                headers={"Content-Range": "1-1/2"},
            )
        if gt_val:
            return httpx.Response(200, json=[], headers={"Content-Range": "*/2"})
        return httpx.Response(
            200,
            json=[{"item_id": "item_0001", "scope_id": space_ids[0]}],
            headers={"Content-Range": "0-0/2"},
        )

    cp2 = SupabaseControlPlane(url="https://example.supabase.co",
                               service_key="service-role-test")
    cp2._http = httpx.Client(transport=httpx.MockTransport(item_handler))
    try:
        item_rows, item_complete = cp2.query_by_ids(
            "org_item_scopes", "scope_id", space_ids,
            select=["item_id", "scope_id"],
            filters=[("org_id", "eq", "org_test"),
                     ("graph_namespace", "eq", "org_org_test")],
            cursor="item_id",
            max_url_chars=512,
        )
    finally:
        cp2._http.close()

    assert item_complete is True
    assert saw_cursor_page is True
    assert [r["item_id"] for r in item_rows] == ["item_0001", "item_0002"]
    assert all(n <= 512 for n in item_query_bytes), item_query_bytes


def test_bind_space_items_filters_at_db_and_fails_closed_on_truncation(env):
    """bind_space_items must push selected scope_id filters to Postgres via
    query_by_ids and propagate IncompletePaginationError (HTTP 503 on REST)
    instead of silently dropping all visible items."""
    api_tc, _, cp, _ = env
    cp.tables.setdefault("org_permission_settings", []).append({
        "org_id": ORG_A, "mode": "enforce", "enabled": True,
    })
    cp.tables.setdefault("org_permission_spaces", []).extend([
        {"org_id": ORG_A, "scope_id": "sp-allowed", "name": "Allowed", "preset": "standard"},
        {"org_id": ORG_A, "scope_id": "sp-other", "name": "Other", "preset": "standard"},
    ])
    cp.tables.setdefault("org_space_grants", []).append({
        "grant_id": "sg-1", "org_id": ORG_A, "graph_id": GA_DEFAULT,
        "principal_type": "user", "principal_id": ADMIN_A,
        "scope_id": "sp-allowed", "status": "active", "revoked_at": None,
        "can_read": True, "can_write": False, "can_delete": False,
        "can_share_internal": False, "can_share_external": False,
        "allow_raw_sources": False,
    })
    cp.tables.setdefault("org_item_scopes", []).extend([
        {"org_id": ORG_A, "graph_namespace": f"org_{ORG_A}",
         "item_id": "item-visible-1", "scope_id": "sp-allowed"},
        {"org_id": ORG_A, "graph_namespace": f"org_{ORG_A}",
         "item_id": "item-unselected-1", "scope_id": "sp-other"},
    ])

    key_plain = _api_key_fixture("sb")
    _seed_key(cp, key_id="key-space-bind", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read"])
    _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-space-bind", capabilities=["read"],
        graph_scope={
            "mode": "selected",
            "graphs": {GA_DEFAULT: ["read"]},
            "spaces": {GA_DEFAULT: {"sp-allowed": {
                "actions": ["read"], "allow_raw_sources": False}}},
        },
    )

    in_filters_seen: list[tuple[str, list[str]]] = []
    real_qwt = cp.query_with_total

    def spy_qwt(table, *args, **kwargs):
        if table == "org_item_scopes" and kwargs.get("in_filter") is not None:
            col, vals = kwargs["in_filter"]
            in_filters_seen.append((col, list(vals)))
        return real_qwt(table, *args, **kwargs)

    cp.query_with_total = spy_qwt
    from tortoise.supabase_control import resolve_api_key

    resolved = resolve_api_key(cp, key_plain)
    assert resolved is not None
    assert resolved["agent_space_items"][GA_DEFAULT] == {
        "item-visible-1": "sp-allowed"}
    assert in_filters_seen and all(
        f == ("scope_id", ["sp-allowed"]) for f in in_filters_seen
    ), in_filters_seen

    # When pagination does not finish (complete=False), bind_space_items must
    # raise IncompletePaginationError and REST auth must return HTTP 503.
    real_qbi = cp.query_by_ids

    def truncated_qbi(table, *args, **kwargs):
        if table == "org_item_scopes":
            return [{"item_id": "item-visible-1", "scope_id": "sp-allowed"}], False
        return real_qbi(table, *args, **kwargs)

    cp.query_by_ids = truncated_qbi
    with pytest.raises(ap.IncompletePaginationError):
        resolve_api_key(cp, key_plain)

    rest_503 = api_tc.get(
        "/v1/points", headers={"Authorization": f"Bearer {key_plain}"})
    assert rest_503.status_code == 503, rest_503.text


def test_api_key_patch_zero_row_update_fails_rolls_back_and_skips_audit(
    env, monkeypatch,
):
    """If api_keys PATCH matches 0 rows (e.g. concurrent revoke), PATCH must
    fail loudly, roll back agent_grants, and emit zero audit records."""
    api_tc, _, cp, _ = env
    key_plain = _api_key_fixture("zr")
    _seed_key(cp, key_id="key-zero-row", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-zero-row", capabilities=["read", "write", "delete"],
        graph_scope={"mode": "all"}, status="active")

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    real_query = cp.query

    def empty_key_patch(table, *args, **kwargs):
        if table == "api_keys" and kwargs.get("method") == "PATCH":
            return []
        return real_query(table, *args, **kwargs)

    cp.query = empty_key_patch
    with pytest.raises(RuntimeError, match="matched 0 active rows"):
        api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    assert audited == []

    cp.query = real_query
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-zero-row")
    assert sorted(grant["capabilities"]) == ["delete", "read", "write"]


def test_api_key_patch_rollback_preserves_concurrent_label_and_last_used_at(
    env, monkeypatch,
):
    """Atomic RPC rollback and forward update must both preserve concurrent
    label/last_used_at updates that committed before the RPC acquired locks."""
    api_tc, _, cp, _ = env
    key_plain = _api_key_fixture("oc")
    _seed_key(cp, key_id="key-occ-rb", plaintext=key_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-occ-rb", capabilities=["read", "write", "delete"],
        graph_scope={"mode": "all"}, status="active")

    concurrent_ts = "2026-12-28T12:34:56+00:00"
    real_rpc = cp.rpc
    injected = False

    def inject_prior_commit_then_fail(fn, body=None, *, representation=False):
        nonlocal injected
        if fn == "patch_connected_agent_grant" and not injected:
            injected = True
            # Concurrent label + last_used_at update commits right before the
            # atomic RPC transaction begins, then api_keys PATCH fails inside.
            for row in cp.tables["agent_grants"]:
                if row["agent_id"] == aid:
                    row["label"] = "Concurrent Rename"
                    row["last_used_at"] = concurrent_ts
            cp.fail_query(table="api_keys", method="PATCH",
                          exc=RuntimeError("injected api_keys PATCH failure"))
        return real_rpc(fn, body, representation=representation)

    cp.rpc = inject_prior_commit_then_fail
    with pytest.raises(RuntimeError, match="injected api_keys PATCH failure"):
        api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})

    cp.rpc = real_rpc
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-occ-rb")
    assert sorted(grant["capabilities"]) == ["delete", "read", "write"]
    assert grant["label"] == "Concurrent Rename"
    assert grant["last_used_at"] == concurrent_ts

    # Succeeding capability PATCH also preserves a CONCURRENT label rename
    # that lands after find_connected_agent read the stale label.
    renamed_before_commit = False

    def rename_concurrently_before_rpc(fn, body=None, *, representation=False):
        nonlocal renamed_before_commit
        if fn == "patch_connected_agent_grant" and not renamed_before_commit:
            renamed_before_commit = True
            assert (body or {}).get("p_label") == "Concurrent Rename"
            for row in cp.tables["agent_grants"]:
                if row["agent_id"] == aid:
                    row["label"] = "Concurrent Rename 2"
        return real_rpc(fn, body, representation=representation)

    cp.rpc = rename_concurrently_before_rpc
    try:
        ok = api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    finally:
        cp.rpc = real_rpc
    assert ok.status_code == 200, ok.text
    assert renamed_before_commit is True
    grant_after = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-occ-rb")
    assert grant_after["capabilities"] == ["read"]
    assert grant_after["label"] == "Concurrent Rename 2"
    assert grant_after["last_used_at"] == concurrent_ts


def test_oauth_patch_partial_token_failure_rolls_back_grant_and_access_token(
    env, monkeypatch,
):
    """If the oauth_access_tokens PATCH fails after the oauth_refresh_tokens
    writes were staged, OAuth PATCH must roll back both oauth_access_tokens and
    agent_grants and emit zero audit records."""
    api_tc, _, cp, _ = env
    access_tok = _access_token_fixture("p")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=access_tok,
                      scope="mcp:read mcp:write offline_access", org_id=ORG_A)
    refresh_tok = "ort_" + "r" * 44
    cp.tables["oauth_refresh_tokens"].append({
        "id": "rt-partial-1",
        "token_hash": oauth._sha256(refresh_tok),
        "client_id": CLIENT_ID, "user_id": ADMIN_A, "org_id": ORG_A,
        "scope": "mcp:read mcp:write offline_access",
        "expires_at": _future(24), "revoked_at": None,
        "created_at": datetime.now(UTC).isoformat(),
    })
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    real_query = cp.query
    staged_refresh_updates: dict[str, str] = {}

    # Lock/write order inside patch_connected_agent_grant updates
    # oauth_refresh_tokens BEFORE oauth_access_tokens (and before persisting
    # agent_grants); verifying >= 2 distinct refresh IDs received narrowed
    # staged scopes before the access-token fault proves staged writes ran and
    # were rolled back cleanly.
    def fail_access_patch(table, *args, **kwargs):
        if table == "oauth_access_tokens" and kwargs.get("method") == "PATCH":
            raise RuntimeError("injected access-token PATCH outage")
        res = real_query(table, *args, **kwargs)
        if table == "oauth_refresh_tokens" and kwargs.get("method") == "PATCH":
            row_id = next(
                (v for col, op, v in (kwargs.get("filters") or [])
                 if col == "id" and op == "eq"),
                None,
            )
            if row_id is not None:
                tx = getattr(cp._tx_local, "tx", None)
                staged_row = next(
                    (r for r in (tx or {}).get("tables", {}).get(
                        "oauth_refresh_tokens", [])
                     if r.get("id") == row_id),
                    None,
                )
                if staged_row is not None:
                    staged_refresh_updates[row_id] = staged_row["scope"]
        return res

    cp.query = fail_access_patch
    with pytest.raises(RuntimeError, match="injected access-token PATCH outage"):
        api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    assert len(staged_refresh_updates) >= 2
    assert all(sc == "mcp:read offline_access"
               for sc in staged_refresh_updates.values())
    assert audited == []

    cp.query = real_query
    grant = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert sorted(grant["capabilities"]) == ["read", "write"]
    access_row = next(
        r for r in cp.tables["oauth_access_tokens"]
        if r["client_id"] == CLIENT_ID and r["user_id"] == ADMIN_A)
    assert access_row["scope"] == "mcp:read mcp:write offline_access"
    refresh_rows = [
        r for r in cp.tables["oauth_refresh_tokens"]
        if r["client_id"] == CLIENT_ID and r["user_id"] == ADMIN_A
    ]
    assert len(refresh_rows) >= 2
    assert all(r["scope"] == "mcp:read mcp:write offline_access" for r in refresh_rows)


def test_query_by_ids_rejects_oversized_singleton_and_splits_long_cursor():
    """query_by_ids must refuse singleton IDs exceeding max_url_chars before
    making an HTTP request, and dynamically split continuation chunks when an
    actual cursor value would push page 2+ over max_url_chars."""
    import httpx

    from tortoise.supabase_control import SupabaseControlPlane

    # 1. Oversized singleton raises ValueError with zero network calls.
    singleton_calls = 0

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal singleton_calls
        singleton_calls += 1
        return httpx.Response(200, json=[])

    cp1 = SupabaseControlPlane(url="https://example.supabase.co",
                               service_key="service-role-test")
    cp1._http = httpx.Client(transport=httpx.MockTransport(fail_if_called))
    try:
        oversized = "https://agent.example.com/" + ("x" * 2100)
        with pytest.raises(ValueError, match="single item exceeds max_url_chars"):
            cp1.query_by_ids(
                "oauth_clients", "client_id", [oversized],
                select=["client_id"], cursor="client_id", max_url_chars=2048,
            )
    finally:
        cp1._http.close()
    assert singleton_calls == 0

    # 2. Long continuation cursor dynamically re-splits the chunk so EVERY
    # actual HTTP request stays strictly <= max_url_chars.
    space_ids = [f"space-{i:02d}-segment" for i in range(12)]
    long_cursor = "item-" + ("z" * 260)
    long_cursor_2 = "item-" + ("z" * 260) + "-b"
    all_items = [
        {"item_id": long_cursor, "scope_id": space_ids[0]},
        {"item_id": long_cursor_2, "scope_id": space_ids[-1]},
    ]
    observed_bytes: list[int] = []

    def cont_handler(request: httpx.Request) -> httpx.Response:
        observed_bytes.append(len(request.url.query))
        in_raw = request.url.params.get("scope_id", "")
        gt_raw = request.url.params.get("item_id", "")
        gt_val = gt_raw[3:] if gt_raw.startswith("gt.") else None
        matched = [
            r for r in all_items
            if r["scope_id"] in in_raw
            and (gt_val is None or r["item_id"] > gt_val)
        ]
        matched.sort(key=lambda r: r["item_id"])
        page = matched[:1]
        total = len(matched)
        headers = {
            "Content-Range": f"0-{max(len(page) - 1, 0)}/{total}"
            if page else f"*/{total}",
        }
        return httpx.Response(200, json=page, headers=headers)

    cp2 = SupabaseControlPlane(url="https://example.supabase.co",
                               service_key="service-role-test")
    cp2._http = httpx.Client(transport=httpx.MockTransport(cont_handler))
    try:
        rows, complete = cp2.query_by_ids(
            "org_item_scopes", "scope_id", space_ids,
            select=["item_id", "scope_id"],
            filters=[("org_id", "eq", "org_test")],
            cursor="item_id",
            page_size=1,
            max_url_chars=480,
        )
    finally:
        cp2._http.close()

    assert complete is True
    assert [r["item_id"] for r in rows] == [long_cursor, long_cursor_2]
    assert observed_bytes and all(n <= 480 for n in observed_bytes), observed_bytes


def test_space_reads_do_not_swallow_pgrst100_query_parse_errors(env):
    """PGRST100 (PostgREST query parsing error) must NOT be misclassified as
    schema drift and swallowed into an empty Space visibility map."""
    _, _, cp, _ = env
    from tortoise.supabase_control import _is_schema_drift_error

    pgrst100 = RuntimeError("Supabase control-plane query failed (org_item_scopes): HTTP 400")
    pgrst100.status_code = 400
    pgrst100.pg_code = "PGRST100"
    assert _is_schema_drift_error(pgrst100) is False
    assert ap._schema_drift(pgrst100) is False

    pgrst204 = RuntimeError("Supabase control-plane query failed (org_item_scopes): HTTP 400")
    pgrst204.status_code = 400
    pgrst204.pg_code = "PGRST204"
    assert _is_schema_drift_error(pgrst204) is True
    assert ap._schema_drift(pgrst204) is True

    pgrst205 = RuntimeError("Supabase control-plane query failed (org_item_scopes): HTTP 404")
    pgrst205.status_code = 404
    pgrst205.pg_code = "PGRST205"
    assert ap._schema_drift(pgrst205) is True

    def raise_pgrst100(table, *args, **kwargs):
        if table == "org_item_scopes":
            raise pgrst100
        return [], True

    cp.query_by_ids = raise_pgrst100
    org = {
        "org_id": ORG_A,
        "agent_graph_scope": {
            "mode": "selected",
            "graphs": {GA_DEFAULT: ["read"]},
            "spaces": {GA_DEFAULT: {"sp-1": {"actions": ["read"],
                                             "allow_raw_sources": False}}},
        },
    }
    caps = {"graph_namespaces": {GA_DEFAULT: f"org_{ORG_A}"}}
    with pytest.raises(RuntimeError, match="HTTP 400"):
        ap.bind_space_items(cp, org, caps)


def test_patch_rpc_preserves_concurrent_pause_and_grant_creation_on_failure(env):
    """A failed capability PATCH must neither undo a concurrent pause nor delete
    a concurrently created grant, and a succeeding capability-only PATCH must
    preserve a concurrent pause."""
    api_tc, _, cp, _ = env
    # 1. Existing grant: concurrent pause lands before a failing capability edit.
    key1 = _api_key_fixture("c1")
    _seed_key(cp, key_id="key-conc-1", plaintext=key1,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid1 = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-conc-1", capabilities=["read", "write", "delete"],
        graph_scope={"mode": "all"}, status="active")

    real_rpc = cp.rpc
    paused_injected = False

    def pause_then_fail_key_rpc(fn, body=None, *, representation=False):
        nonlocal paused_injected
        if fn == "patch_connected_agent_grant" and not paused_injected:
            paused_injected = True
            # Concurrent pause commits first.
            r_pause = api_tc.patch(
                f"/v1/me/agents/{aid1}", json={"status": "paused"})
            assert r_pause.status_code == 200, r_pause.text
            # Outer PATCH then fails during api_keys update.
            cp.fail_query(table="api_keys", method="PATCH",
                          exc=RuntimeError("outer api_keys PATCH failed"))
        return real_rpc(fn, body, representation=representation)

    cp.rpc = pause_then_fail_key_rpc
    with pytest.raises(RuntimeError, match="outer api_keys PATCH failed"):
        api_tc.patch(f"/v1/me/agents/{aid1}", json={"capabilities": ["read"]})
    cp.rpc = real_rpc
    g1 = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-conc-1")
    assert g1["status"] == "paused"
    assert sorted(g1["capabilities"]) == ["delete", "read", "write"]

    # Succeeding capability-only PATCH preserves a CONCURRENT pause that lands
    # AFTER find_connected_agent observed status="active" (so p_status="active",
    # p_update_status=False reaches the RPC).
    for row in cp.tables["agent_grants"]:
        if row["agent_id"] == aid1:
            row["status"] = "active"
    paused_concurrently = False

    def pause_concurrently_before_ok_rpc(fn, body=None, *, representation=False):
        nonlocal paused_concurrently
        if fn == "patch_connected_agent_grant" and not paused_concurrently:
            paused_concurrently = True
            assert (body or {}).get("p_status") == "active"
            assert (body or {}).get("p_update_status") is False
            for row in cp.tables["agent_grants"]:
                if row["agent_id"] == aid1:
                    row["status"] = "paused"
        return real_rpc(fn, body, representation=representation)

    cp.rpc = pause_concurrently_before_ok_rpc
    try:
        res_ok = api_tc.patch(
            f"/v1/me/agents/{aid1}", json={"capabilities": ["read"]})
    finally:
        cp.rpc = real_rpc
    assert res_ok.status_code == 200, res_ok.text
    assert paused_concurrently is True
    assert res_ok.json()["agent"]["status"] == "paused"
    assert res_ok.json()["agent"]["capabilities"] == ["read"]
    g1_after = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-conc-1")
    assert g1_after["status"] == "paused"

    # 2. No initial grant: concurrent pause creates the grant row; outer
    # failing PATCH must NOT delete that concurrently created grant.
    key2 = _api_key_fixture("c2")
    _seed_key(cp, key_id="key-conc-2", plaintext=key2,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid2 = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id="key-conc-2")

    created_injected = False

    def create_then_fail_rpc(fn, body=None, *, representation=False):
        nonlocal created_injected
        if fn == "patch_connected_agent_grant" and not created_injected:
            created_injected = True
            r_pause = api_tc.patch(
                f"/v1/me/agents/{aid2}", json={"status": "paused"})
            assert r_pause.status_code == 200, r_pause.text
            cp.fail_query(table="api_keys", method="PATCH",
                          exc=RuntimeError("outer fail after concurrent create"))
        return real_rpc(fn, body, representation=representation)

    cp.rpc = create_then_fail_rpc
    with pytest.raises(RuntimeError, match="outer fail after concurrent create"):
        api_tc.patch(f"/v1/me/agents/{aid2}", json={"capabilities": ["read"]})
    cp.rpc = real_rpc
    g2 = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-conc-2")
    assert g2 is not None and g2["status"] == "paused"


def test_patch_rpc_atomic_on_after_mutation_faults_and_oauth_400_errors(env):
    """Lost write responses (after_mutation=True) and PGRST204/HTTP 400 on
    OAuth token updates must never leave divergent grant vs credential rows."""
    api_tc, _, cp, _ = env
    # 1. API-key after_mutation=True inside transaction rolls back ALL tables.
    k_plain = _api_key_fixture("am")
    _seed_key(cp, key_id="key-after-mut", plaintext=k_plain,
              owner_user_id=ADMIN_A, scopes=["graphs:read", "graphs:write"])
    aid_k = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-after-mut", capabilities=["read", "write", "delete"],
        graph_scope={"mode": "all"}, status="active")
    cp.fail_query(table="api_keys", method="PATCH", after_mutation=True,
                  exc=RuntimeError("lost api_keys response"))
    with pytest.raises(RuntimeError, match="lost api_keys response"):
        api_tc.patch(f"/v1/me/agents/{aid_k}", json={"capabilities": ["read"]})
    key_row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-after-mut")
    grant_row = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-after-mut")
    assert key_row["scopes"] == ["graphs:read", "graphs:write"]
    assert sorted(grant_row["capabilities"]) == ["delete", "read", "write"]

    # 2. OAuth refresh-token after_mutation=True, second-row mid-loop failure,
    # AND PGRST204/HTTP 400 all abort atomically with zero divergence across
    # grant, access, and EVERY refresh row (deterministic IDs rt-atomic-0 < rt-atomic-1).
    access_tok = _access_token_fixture("q")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=access_tok,
                      scope="mcp:read mcp:write offline_access", org_id=ORG_A)
    cp.tables["oauth_refresh_tokens"][-1]["id"] = "rt-atomic-0"
    cp.tables["oauth_refresh_tokens"].append({
        "id": "rt-atomic-1",
        "token_hash": oauth._sha256("ort_" + "q" * 44),
        "client_id": CLIENT_ID, "user_id": ADMIN_A, "org_id": ORG_A,
        "scope": "mcp:read mcp:write offline_access",
        "expires_at": _future(24), "revoked_at": None,
        "created_at": datetime.now(UTC).isoformat(),
    })
    aid_o = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    pgrst204 = RuntimeError("HTTP 400 PGRST204")
    pgrst204.status_code = 400
    pgrst204.pg_code = "PGRST204"
    for exc, after_mut in (
        (RuntimeError("lost refresh response"), True),
        (pgrst204, False),
        (RuntimeError("bare HTTP 400"), False),
    ):
        cp.fail_query(table="oauth_refresh_tokens", method="PATCH",
                      after_mutation=after_mut, exc=exc)
        with pytest.raises(RuntimeError):
            api_tc.patch(f"/v1/me/agents/{aid_o}",
                         json={"capabilities": ["read"]})
        g_o = ap.get_agent_grant(
            cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
            client_id=CLIENT_ID)
        at_row = next(r for r in cp.tables["oauth_access_tokens"]
                      if r["client_id"] == CLIENT_ID)
        rt_rows = sorted(
            [r for r in cp.tables["oauth_refresh_tokens"]
             if r["client_id"] == CLIENT_ID],
            key=lambda r: r["id"],
        )
        assert sorted(g_o["capabilities"]) == ["read", "write"]
        assert at_row["scope"] == "mcp:read mcp:write offline_access"
        assert [r["id"] for r in rt_rows] == ["rt-atomic-0", "rt-atomic-1"]
        assert all(r["scope"] == "mcp:read mcp:write offline_access" for r in rt_rows)

    # Also fail deterministically on the SECOND refresh token (rt-atomic-1)
    # AFTER rt-atomic-0 was mutated in-tx, proving rt-atomic-0 rolls back too.
    real_q = cp.query
    first_refresh_updated = False

    def fail_second_refresh(table, *args, **kwargs):
        nonlocal first_refresh_updated
        if table == "oauth_refresh_tokens" and kwargs.get("method") == "PATCH":
            filters = kwargs.get("filters") or []
            if ("id", "eq", "rt-atomic-1") in filters:
                raise RuntimeError("injected failure on second refresh row")
            res = real_q(table, *args, **kwargs)
            if ("id", "eq", "rt-atomic-0") in filters:
                first_refresh_updated = True
            return res
        return real_q(table, *args, **kwargs)

    cp.query = fail_second_refresh
    try:
        with pytest.raises(RuntimeError, match="second refresh row"):
            api_tc.patch(f"/v1/me/agents/{aid_o}",
                         json={"capabilities": ["read"]})
    finally:
        cp.query = real_q
    assert first_refresh_updated is True
    rt_rows = sorted(
        [r for r in cp.tables["oauth_refresh_tokens"]
         if r["client_id"] == CLIENT_ID],
        key=lambda r: r["id"],
    )
    assert [r["id"] for r in rt_rows] == ["rt-atomic-0", "rt-atomic-1"]
    assert all(r["scope"] == "mcp:read mcp:write offline_access" for r in rt_rows)

    # 3. Seam-level RPC lost response AFTER commit: ALL tables committed together.
    cp.fail_rpc("patch_connected_agent_grant", after_commit=True,
                exc=RuntimeError("dropped RPC response after commit"))
    with pytest.raises(RuntimeError, match="dropped RPC response after commit"):
        api_tc.patch(f"/v1/me/agents/{aid_o}", json={"capabilities": ["read"]})
    g_o = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    at_row = next(r for r in cp.tables["oauth_access_tokens"]
                  if r["client_id"] == CLIENT_ID)
    rt_rows = [r for r in cp.tables["oauth_refresh_tokens"]
               if r["client_id"] == CLIENT_ID]
    assert g_o["capabilities"] == ["read"]
    assert at_row["scope"] == "mcp:read offline_access"
    assert len(rt_rows) == 2
    assert all(r["scope"] == "mcp:read offline_access" for r in rt_rows)


def test_long_2048_char_cimd_url_works_for_list_patch_and_delete(env):
    """A valid 2,048-character CIMD URL (whose GET query string would exceed
    2,048 bytes) must resolve client metadata and work cleanly across list,
    PATCH, and DELETE via the get_oauth_clients_by_ids POST RPC."""
    api_tc, _, cp, _ = env
    long_cid = "https://long-cimd.example.com/" + ("a" * 2018)
    assert len(long_cid) == 2048
    cp.tables["oauth_clients"].append({
        "id": long_cid,
        "client_name": "long-cimd.example.com",
        "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": "mcp:read mcp:write",
        "revoked_at": None,
    })
    tok = _access_token_fixture("l")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A,
                      client_id=long_cid)
    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=long_cid)

    r_list = api_tc.get("/v1/me/agents")
    assert r_list.status_code == 200, r_list.text
    listed = [a for a in r_list.json()["agents"] if a["agent_id"] == aid]
    assert len(listed) == 1
    assert listed[0]["client_id"] == long_cid
    # Proves get_oauth_clients_by_ids returned the CIMD row (otherwise label
    # degrades to the raw 2,048-char URL instead of the CIMD origin host).
    assert listed[0]["label"] == "long-cimd.example.com"

    r_patch = api_tc.patch(
        f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    assert r_patch.status_code == 200, r_patch.text
    assert r_patch.json()["agent"]["capabilities"] == ["read"]

    r_del = api_tc.delete(f"/v1/me/agents/{aid}")
    assert r_del.status_code == 200, r_del.text
    assert r_del.json()["revoked"] is True


def test_query_by_ids_continuation_split_preserves_original_exact_count():
    """When a chunk splits on a long continuation cursor after page 1 reported
    an exact total of 2 rows, empty continuation halves must NOT certify 1 of 2
    rows as complete (and both bisected continuation halves must be requested)."""
    import re
    from urllib.parse import parse_qs

    import httpx

    from tortoise.supabase_control import SupabaseControlPlane

    space_ids = [f"sp-{i:03d}-long-id" for i in range(100)]
    long_cursor = "item-" + ("k" * 500)
    seen_queries: list[str] = []
    continuation_id_sets: list[set[str]] = []

    def truncated_after_split(request: httpx.Request) -> httpx.Response:
        q = request.url.query.decode("ascii")
        assert len(q) <= 2048, f"query exceeded 2048 bytes: {len(q)}"
        seen_queries.append(q)
        if len(seen_queries) == 1:
            return httpx.Response(
                200,
                json=[{"item_id": long_cursor, "scope_id": space_ids[0]}],
                headers={"Content-Range": "0-0/2"},
            )
        params = parse_qs(q)
        assert params.get("item_id") == [f"gt.{long_cursor}"], params
        in_expr = params["scope_id"][0]
        m = re.fullmatch(r"in\.\((.*)\)", in_expr)
        assert m is not None, in_expr
        continuation_id_sets.append(set(m.group(1).split(",")))
        # Continuation halves erroneously return empty despite total=2 above.
        return httpx.Response(200, json=[], headers={"Content-Range": "*/0"})

    cp = SupabaseControlPlane(url="https://example.supabase.co",
                              service_key="service-role-test")
    cp._http = httpx.Client(transport=httpx.MockTransport(truncated_after_split))
    try:
        rows, complete = cp.query_by_ids(
            "org_item_scopes", "scope_id", space_ids,
            select=["item_id", "scope_id"],
            filters=[("org_id", "eq", "org_test")],
            cursor="item_id",
            page_size=1,
            max_url_chars=2048,
        )
    finally:
        cp._http.close()

    assert len(seen_queries) == 3, f"expected 1 initial + 2 bisected continuation requests, got {len(seen_queries)}"
    assert len(continuation_id_sets) == 2
    assert continuation_id_sets[0] and continuation_id_sets[1]
    assert continuation_id_sets[0].isdisjoint(continuation_id_sets[1])
    assert (continuation_id_sets[0] | continuation_id_sets[1]) == set(space_ids)
    assert len(rows) == 1
    assert complete is False


def test_concurrent_capability_patch_preserves_and_clamps_concurrent_graph_selection(
    env,
):
    """Finding 1: a capability-only PATCH racing a concurrent graph_scope edit
    must preserve and clamp the newly committed graph selection inside the
    locked transaction rather than overwriting it with a stale pre-read."""
    api_tc, _, cp, _ = env
    raw_key = _api_key_fixture("g")
    _seed_key(cp, key_id="key-race-graph", plaintext=raw_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-race-graph", capabilities=["read", "write"],
        graph_scope={"mode": "selected",
                     "graphs": {GA_DEFAULT: ["read", "write"]}},
        status="active")

    real_rpc = cp.rpc
    interleaved = False

    def race_graph_edit(fn, body=None, **kwargs):
        nonlocal interleaved
        if (fn == "patch_connected_agent_grant" and not interleaved
                and (body or {}).get("p_update_capabilities")
                and not (body or {}).get("p_update_graph_scope")):
            interleaved = True
            # Concurrent PATCH switches selection from GA_DEFAULT -> GA_CUSTOM.
            r_concurrent = api_tc.patch(
                f"/v1/me/agents/{aid}",
                json={"graph_scope": {"mode": "selected",
                                      "graphs": {GA_CUSTOM: ["read", "write"]}}},
            )
            assert r_concurrent.status_code == 200, r_concurrent.text
        return real_rpc(fn, body, **kwargs)

    cp.rpc = race_graph_edit
    try:
        r_cap = api_tc.patch(
            f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
    finally:
        cp.rpc = real_rpc

    assert interleaved is True
    assert r_cap.status_code == 200, r_cap.text
    assert r_cap.json()["agent"]["capabilities"] == ["read"]
    assert r_cap.json()["agent"]["graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read"]},
    }
    stored = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-race-graph")
    assert stored["graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read"]},
    }

    # Reverse race: explicit graph-only PATCH requesting write against a
    # concurrently shrunk read-only grant must fail with 400.
    raw_key2 = _api_key_fixture("h")
    _seed_key(cp, key_id="key-race-graph-rev", plaintext=raw_key2,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    aid2 = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-race-graph-rev", capabilities=["read", "write"],
        graph_scope={"mode": "selected",
                     "graphs": {GA_DEFAULT: ["read", "write"]}},
        status="active")

    interleaved_rev = False

    def race_cap_shrink(fn, body=None, **kwargs):
        nonlocal interleaved_rev
        if (fn == "patch_connected_agent_grant" and not interleaved_rev
                and (body or {}).get("p_update_graph_scope")
                and not (body or {}).get("p_update_capabilities")):
            interleaved_rev = True
            r_shrink = api_tc.patch(
                f"/v1/me/agents/{aid2}", json={"capabilities": ["read"]})
            assert r_shrink.status_code == 200, r_shrink.text
        return real_rpc(fn, body, **kwargs)

    cp.rpc = race_cap_shrink
    try:
        r_graph = api_tc.patch(
            f"/v1/me/agents/{aid2}",
            json={"graph_scope": {"mode": "selected",
                                  "graphs": {GA_CUSTOM: ["read", "write"]}}},
        )
    finally:
        cp.rpc = real_rpc

    assert interleaved_rev is True
    assert r_graph.status_code == 400, r_graph.text
    stored2 = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-race-graph-rev")
    assert stored2["capabilities"] == ["read"]
    assert stored2["graph_scope"] == {
        "mode": "selected", "graphs": {GA_DEFAULT: ["read"]},
    }


def test_concurrent_readwrite_patch_cannot_diverge_from_narrowed_credentials(
    env, monkeypatch,
):
    """Finding 2: even with a frozen clock, an explicit read/write PATCH racing
    a concurrent read-only shrink must never leave grants and credentials
    diverged for either API keys or OAuth agents."""
    api_tc, _, cp, _ = env
    monkeypatch.setattr(ap, "_utcnow", lambda: "2026-12-28T12:00:00+00:00")

    # 1. API key arm: concurrent shrink narrows api_keys.scopes to graphs:read;
    #    stale read/write PATCH must fail 403 inside the locked transaction.
    raw_key = _api_key_fixture("w")
    _seed_key(cp, key_id="key-race-cred", plaintext=raw_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    aid_k = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-race-cred", capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    real_rpc = cp.rpc
    shrunk_key = False

    def race_key_shrink(fn, body=None, **kwargs):
        nonlocal shrunk_key
        if (fn == "patch_connected_agent_grant" and not shrunk_key
                and (body or {}).get("p_agent_id") == aid_k
                and (body or {}).get("p_capabilities") == ["read", "write"]):
            shrunk_key = True
            r_ro = api_tc.patch(
                f"/v1/me/agents/{aid_k}", json={"capabilities": ["read"]})
            assert r_ro.status_code == 200, r_ro.text
        return real_rpc(fn, body, **kwargs)

    cp.rpc = race_key_shrink
    try:
        r_rw = api_tc.patch(
            f"/v1/me/agents/{aid_k}", json={"capabilities": ["read", "write"]})
    finally:
        cp.rpc = real_rpc

    assert shrunk_key is True
    assert r_rw.status_code == 403, r_rw.text
    key_row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-race-cred")
    grant_k = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-race-cred")
    assert key_row["scopes"] == ["graphs:read"]
    assert grant_k["capabilities"] == ["read"]

    # 2. OAuth arm: concurrent shrink narrows access+refresh tokens to mcp:read;
    #    explicit read/write PATCH reconciles BOTH grant and live tokens inside
    #    the locked transaction (never skipping token updates from a stale read).
    tok = _access_token_fixture("x")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    cp.tables["oauth_refresh_tokens"][-1]["scope"] = "mcp:read mcp:write offline_access"
    aid_o = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    shrunk_oauth = False

    def race_oauth_shrink(fn, body=None, **kwargs):
        nonlocal shrunk_oauth
        if (fn == "patch_connected_agent_grant" and not shrunk_oauth
                and (body or {}).get("p_agent_id") == aid_o
                and (body or {}).get("p_capabilities") == ["read", "write"]):
            shrunk_oauth = True
            r_ro = api_tc.patch(
                f"/v1/me/agents/{aid_o}", json={"capabilities": ["read"]})
            assert r_ro.status_code == 200, r_ro.text
            # Verify BOTH access and refresh rows actually narrowed on disk
            # before the outer Read+Write PATCH runs and widens them back.
            at_mid = next(r for r in cp.tables["oauth_access_tokens"]
                          if r["client_id"] == CLIENT_ID)
            rt_mid = next(r for r in cp.tables["oauth_refresh_tokens"]
                          if r["client_id"] == CLIENT_ID)
            assert at_mid["scope"] == "mcp:read"
            assert rt_mid["scope"] == "mcp:read offline_access"
        return real_rpc(fn, body, **kwargs)

    cp.rpc = race_oauth_shrink
    try:
        r_rw_o = api_tc.patch(
            f"/v1/me/agents/{aid_o}", json={"capabilities": ["read", "write"]})
    finally:
        cp.rpc = real_rpc

    assert shrunk_oauth is True
    assert r_rw_o.status_code == 200, r_rw_o.text
    grant_o = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    at_row = next(r for r in cp.tables["oauth_access_tokens"]
                  if r["client_id"] == CLIENT_ID)
    rt_row = next(r for r in cp.tables["oauth_refresh_tokens"]
                  if r["client_id"] == CLIENT_ID)
    assert grant_o["capabilities"] == ["read", "write"]
    assert at_row["scope"] == "mcp:read mcp:write"
    assert rt_row["scope"] == "mcp:read mcp:write offline_access"


def test_oauth_refresh_token_get_errors_fail_before_mutation(env):
    """Finding 3: PGRST204 or bare HTTP 400 on oauth_refresh_tokens GET must
    fail loudly before mutating grants or access tokens, emitting 0 audits."""
    api_tc, _, cp, _ = env
    tok = _access_token_fixture("r")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    pgrst204 = RuntimeError("Supabase control-plane query failed (oauth_refresh_tokens): HTTP 400")
    pgrst204.status_code = 400
    pgrst204.pg_code = "PGRST204"
    bare_400 = RuntimeError("Supabase control-plane query failed (oauth_refresh_tokens): HTTP 400")

    for exc in (pgrst204, bare_400):
        cp.fail_query(table="oauth_refresh_tokens", method="GET", exc=exc)
        with pytest.raises(RuntimeError):
            api_tc.patch(f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
        grant = ap.get_agent_grant(
            cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
            client_id=CLIENT_ID)
        at_row = next(r for r in cp.tables["oauth_access_tokens"]
                      if r["client_id"] == CLIENT_ID)
        rt_row = next(r for r in cp.tables["oauth_refresh_tokens"]
                      if r["client_id"] == CLIENT_ID)
        assert sorted(grant["capabilities"]) == ["read", "write"]
        assert at_row["scope"] == "mcp:read mcp:write"
        assert rt_row["scope"] == "mcp:read mcp:write"
        assert [e for e in cp.tables.get("audit_events", [])
                if e.get("resource_id") == aid] == []


def test_delete_lost_rpc_response_persists_transactional_audit_once_across_retry(
    env,
):
    """Finding 4: if DELETE commits inside the RPC and the response is lost
    (fail_rpc after_commit=True), the audit_events row is already durably
    committed in the same transaction; retrying DELETE returns already=True
    with exactly one agent_revoke audit row total."""
    api_tc, _, cp, _ = env
    tok = _access_token_fixture("z")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    # Pre-commit rollback leaves zero audit_events rows.
    cp.fail_query(table="oauth_access_tokens", method="PATCH",
                  exc=RuntimeError("pre-commit abort"))
    with pytest.raises(RuntimeError, match="pre-commit abort"):
        api_tc.delete(f"/v1/me/agents/{aid}")
    assert [e for e in cp.tables.get("audit_events", [])
            if e.get("resource_id") == aid] == []

    # Post-commit lost response commits revocation + transactional audit_events row.
    cp.fail_rpc("patch_connected_agent_grant", after_commit=True,
                exc=RuntimeError("lost DELETE response after commit"))
    with pytest.raises(RuntimeError, match="lost DELETE response after commit"):
        api_tc.delete(f"/v1/me/agents/{aid}")

    revoke_audits = [
        e for e in cp.tables.get("audit_events", [])
        if e.get("resource_id") == aid and e.get("operation") == "agent_revoke"
    ]
    assert len(revoke_audits) == 1, revoke_audits
    assert revoke_audits[0]["actor_user_id"] == ADMIN_A

    # Retry succeeds idempotently (already=True) and does not duplicate the audit.
    retry = api_tc.delete(f"/v1/me/agents/{aid}")
    assert retry.status_code == 200, retry.text
    assert retry.json()["revoked"] is True
    assert retry.json()["already"] is True
    revoke_audits_after = [
        e for e in cp.tables.get("audit_events", [])
        if e.get("resource_id") == aid and e.get("operation") == "agent_revoke"
    ]
    assert len(revoke_audits_after) == 1, revoke_audits_after


def test_fake_control_plane_rpc_isolates_uncommitted_writes_and_preserves_concurrent_inserts():
    """Finding 5: while an RPC transaction is in flight and subsequently rolls
    back, another thread must neither observe uncommitted mutations nor lose an
    independent concurrent insert."""
    import threading

    cp = _seed_cp()
    tok = _access_token_fixture("m")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={"mode": "all"}, status="active")

    entered = threading.Event()
    release = threading.Event()
    real_query = cp.query

    def pause_and_fail_on_grant_patch(table, *args, **kwargs):
        res = real_query(table, *args, **kwargs)
        if table == "agent_grants" and kwargs.get("method") == "PATCH":
            entered.set()
            assert release.wait(timeout=5.0), "timed out waiting for peer thread"
            raise RuntimeError("abort after staging grant patch")
        return res

    cp.query = pause_and_fail_on_grant_patch
    errors: list[BaseException] = []

    def worker_rpc():
        try:
            cp.rpc(
                "patch_connected_agent_grant",
                {
                    "p_agent_id": aid, "p_org_id": ORG_A, "p_user_id": ADMIN_A,
                    "p_credential_kind": "oauth", "p_client_id": CLIENT_ID,
                    "p_key_id": None, "p_label": "Test",
                    "p_capabilities": ["read"], "p_graph_scope": {"mode": "all"},
                    "p_status": "paused", "p_now": datetime.now(UTC).isoformat(),
                    "p_update_capabilities": True, "p_update_graph_scope": False,
                    "p_update_status": True, "p_clamp_explicit_scope": False,
                    "p_user_actions": ["read", "write", "delete"],
                    "p_allow_extra_key_scopes": True,
                    "p_revoke_credential": False, "p_audit_event": None,
                },
                representation=True,
            )
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=worker_rpc)
    t.start()
    try:
        assert entered.wait(timeout=5.0), "RPC never reached staged grant PATCH"
        # Restore direct query for the peer thread (independent connection).
        cp.query = real_query
        observed = cp.query(
            "agent_grants",
            select=["agent_id", "capabilities", "status"],
            filters=[("agent_id", "eq", aid)],
        )
        assert observed[0]["status"] == "active"
        assert observed[0]["capabilities"] == ["read", "write"]

        # Independent concurrent insert into oauth_access_tokens must succeed
        # and survive the first thread's rollback.
        cp.query(
            "oauth_access_tokens", method="POST",
            json_body={
                "id": "at-concurrent-independent",
                "token_hash": oauth._sha256(_access_token_fixture("n")),
                "client_id": "other-client",
                "user_id": OWNER_A, "org_id": ORG_A,
                "scope": "mcp:read", "expires_at": _future(1),
                "revoked_at": None, "created_at": datetime.now(UTC).isoformat(),
            },
        )
    finally:
        release.set()
        t.join(timeout=5.0)
        cp.query = real_query

    assert len(errors) == 1 and "abort after staging grant patch" in str(errors[0])
    # Thread 1 rolled back cleanly.
    stored = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="oauth",
        client_id=CLIENT_ID)
    assert stored["status"] == "active"
    assert stored["capabilities"] == ["read", "write"]
    # Thread 2's independent token survived rollback untouched.
    assert any(
        r.get("id") == "at-concurrent-independent"
        for r in cp.tables["oauth_access_tokens"]
    )


def test_full_explicit_graph_matrix_collapsed_to_all_still_rejects_stale_narrowed_caps(
    env,
):
    """Round-4 Finding 2: when Python collapses a full explicit graph matrix
    ({GA_DEFAULT: [read, write], GA_CUSTOM: [read, write]}) to mode='all', an
    intervening capability reduction to ['read'] must still cause the stale
    explicit matrix PATCH to fail 400 inside the locked transaction."""
    api_tc, _, cp, _ = env
    raw_key = _api_key_fixture("f")
    _seed_key(cp, key_id="key-collapse-race", plaintext=raw_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-collapse-race", capabilities=["read", "write"],
        graph_scope={"mode": "selected",
                     "graphs": {GA_DEFAULT: ["read", "write"]}},
        status="active")

    real_rpc = cp.rpc
    interleaved = False
    observed_rpc_body: dict = {}

    def race_narrow(fn, body=None, **kwargs):
        nonlocal interleaved
        if (fn == "patch_connected_agent_grant" and not interleaved
                and (body or {}).get("p_update_graph_scope")
                and not (body or {}).get("p_update_capabilities")):
            interleaved = True
            observed_rpc_body.update(body or {})
            r_shrink = api_tc.patch(
                f"/v1/me/agents/{aid}", json={"capabilities": ["read"]})
            assert r_shrink.status_code == 200, r_shrink.text
        return real_rpc(fn, body, **kwargs)

    cp.rpc = race_narrow
    try:
        r_matrix = api_tc.patch(
            f"/v1/me/agents/{aid}",
            json={"graph_scope": {
                "mode": "selected",
                "graphs": {
                    GA_DEFAULT: ["read", "write"],
                    GA_CUSTOM: ["read", "write"],
                },
            }},
        )
    finally:
        cp.rpc = real_rpc

    assert interleaved is True
    assert observed_rpc_body.get("p_graph_scope") == {"mode": "all"}
    assert observed_rpc_body.get("p_required_graph_actions") == ["read", "write"]
    assert r_matrix.status_code == 400, r_matrix.text
    stored = ap.get_agent_grant(
        cp, org_id=ORG_A, user_id=ADMIN_A, credential_kind="api_key",
        key_id="key-collapse-race")
    assert stored["capabilities"] == ["read"]
    assert stored["graph_scope"] == {
        "mode": "selected", "graphs": {GA_DEFAULT: ["read"]},
    }


def test_first_graph_edit_preserves_initial_graph_scope_in_audit_before_snapshot(
    env, monkeypatch,
):
    """Round-4 Finding 3: when no agent_grants row exists yet, the first graph
    narrowing edit must pass `p_initial_graph_scope` explicitly to the RPC,
    record that exact initial scope (both mode='all' and non-all selected key
    bindings) in audit_events `before.graph_scope`, and pass the same `event_id`
    to `_async_audit`."""
    api_tc, _, cp, _ = env
    rpc_bodies: list[dict] = []
    audited: list[dict] = []
    real_rpc = cp.rpc

    def spy_rpc(fn, body=None, **kwargs):
        if fn == "patch_connected_agent_grant" and isinstance(body, dict):
            rpc_bodies.append(dict(body))
        return real_rpc(fn, body, **kwargs)

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    cp.rpc = spy_rpc
    monkeypatch.setattr(ha, "_async_audit", capture_audit)

    # 1. API-key agent with no prior agent_grants row (initial mode='all')
    raw_key = _api_key_fixture("b")
    _seed_key(cp, key_id="key-first-edit", plaintext=raw_key,
              owner_user_id=ADMIN_A,
              scopes=["graphs:read", "graphs:write"])
    aid_k = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-first-edit")
    r_k = api_tc.patch(
        f"/v1/me/agents/{aid_k}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_DEFAULT: ["read", "write"]}}},
    )
    assert r_k.status_code == 200, r_k.text
    assert rpc_bodies[-1].get("p_initial_graph_scope") == {"mode": "all"}
    assert audited[-1].get("event_id") == rpc_bodies[-1]["p_audit_event"]["id"]
    aud_k = [
        e for e in cp.tables.get("audit_events", [])
        if e.get("resource_id") == aid_k and e.get("operation") == "agent_scope_update"
    ]
    assert len(aud_k) == 1, aud_k
    assert aud_k[0]["detail"]["before"]["graph_scope"] == {"mode": "all"}
    assert aud_k[0]["detail"]["after"]["graph_scope"] == {
        "mode": "selected", "graphs": {GA_DEFAULT: ["read", "write"]},
    }

    # 2. OAuth agent with no prior agent_grants row (initial mode='all')
    tok = _access_token_fixture("b")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read mcp:write", org_id=ORG_A)
    aid_o = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)
    r_o = api_tc.patch(
        f"/v1/me/agents/{aid_o}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read", "write"]}}},
    )
    assert r_o.status_code == 200, r_o.text
    assert rpc_bodies[-1].get("p_initial_graph_scope") == {"mode": "all"}
    assert audited[-1].get("event_id") == rpc_bodies[-1]["p_audit_event"]["id"]
    aud_o = [
        e for e in cp.tables.get("audit_events", [])
        if e.get("resource_id") == aid_o and e.get("operation") == "agent_scope_update"
    ]
    assert len(aud_o) == 1, aud_o
    assert aud_o[0]["detail"]["before"]["graph_scope"] == {"mode": "all"}
    assert aud_o[0]["detail"]["after"]["graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read", "write"]},
    }

    # 3. Single-graph bound API key (no prior agent_grants row, initial scope
    #    is NON-ALL selected): proves `p_initial_graph_scope` is genuinely used
    #    rather than falling back to {"mode": "all"}.
    raw_key_sel = _api_key_fixture("s")
    _seed_key(cp, key_id="key-first-edit-sel", plaintext=raw_key_sel,
              owner_user_id=ADMIN_A, graph_id=GA_CUSTOM,
              scopes=["graphs:read", "graphs:write"])
    aid_sel = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-first-edit-sel")
    expected_init = {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read", "write", "delete"]},
    }
    r_sel = api_tc.patch(
        f"/v1/me/agents/{aid_sel}",
        json={"graph_scope": {"mode": "selected",
                              "graphs": {GA_CUSTOM: ["read"]}}},
    )
    assert r_sel.status_code == 200, r_sel.text
    assert rpc_bodies[-1].get("p_initial_graph_scope") == expected_init
    assert audited[-1].get("event_id") == rpc_bodies[-1]["p_audit_event"]["id"]
    aud_sel = [
        e for e in cp.tables.get("audit_events", [])
        if e.get("resource_id") == aid_sel and e.get("operation") == "agent_scope_update"
    ]
    assert len(aud_sel) == 1, aud_sel
    assert aud_sel[0]["detail"]["before"]["graph_scope"] == expected_init
    assert aud_sel[0]["detail"]["after"]["graph_scope"] == {
        "mode": "selected", "graphs": {GA_CUSTOM: ["read"]},
    }


def test_concurrent_oauth_rotation_and_patch_serialize_without_losing_write():
    """Round-4 Finding 1 (in-memory FakeControlPlane parity): rotating an OAuth
    refresh token concurrently with a Read+Write permission edit must serialize
    on the shared per-OAuth-agent lock so the replacement refresh token never
    retains stale Read-only scope."""
    import threading

    cp = _seed_cp()
    tok = _access_token_fixture("s")
    _seed_oauth_token(cp, user_id=ADMIN_A, token=tok,
                      scope="mcp:read", org_id=ORG_A)
    rt_orig = cp.tables["oauth_refresh_tokens"][-1]
    rt_orig["scope"] = "mcp:read offline_access"
    at_orig = cp.tables["oauth_access_tokens"][-1]
    at_orig["refresh_token_id"] = rt_orig["id"]
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read"],
        graph_scope={"mode": "all"}, status="active")

    rot_entered = threading.Event()
    rot_release = threading.Event()
    real_query = cp.query

    def pause_rotation_mid_tx(table, *args, **kwargs):
        res = real_query(table, *args, **kwargs)
        if (table == "oauth_refresh_tokens" and kwargs.get("method") == "POST"
                and (kwargs.get("json_body") or {}).get("id") == "rt-rotated-2"):
            rot_entered.set()
            assert rot_release.wait(timeout=5.0), "timed out releasing rotation"
        return res

    cp.query = pause_rotation_mid_tx
    now_iso = datetime.now(UTC).isoformat()
    results: dict[str, object] = {}

    def run_rotate():
        results["rot"] = cp.rpc(
            "rotate_oauth_refresh",
            {
                "p_prev_refresh_id": rt_orig["id"],
                "p_refresh_id": "rt-rotated-2",
                "p_refresh_hash": oauth._sha256("ort_rot2_" + "s" * 32),
                "p_access_id": "at-rotated-2",
                "p_access_hash": oauth._sha256("oat_rot2_" + "s" * 32),
                "p_now": now_iso,
                "p_refresh_expires_at": _future(24),
                "p_access_expires_at": _future(1),
            },
            representation=True,
        )

    def run_patch():
        results["patch"] = cp.rpc(
            "patch_connected_agent_grant",
            {
                "p_agent_id": aid, "p_org_id": ORG_A, "p_user_id": ADMIN_A,
                "p_credential_kind": "oauth", "p_client_id": CLIENT_ID,
                "p_key_id": None, "p_label": "Agent",
                "p_capabilities": ["read", "write"],
                "p_graph_scope": {"mode": "all"},
                "p_status": "active", "p_now": now_iso,
                "p_update_capabilities": True, "p_update_graph_scope": False,
                "p_update_status": False, "p_clamp_explicit_scope": False,
                "p_user_actions": ["read", "write", "delete"],
                "p_allow_extra_key_scopes": True,
                "p_revoke_credential": False, "p_audit_event": None,
            },
            representation=True,
        )

    t_rot = threading.Thread(target=run_rotate)
    t_patch = threading.Thread(target=run_patch)
    t_rot.start()
    try:
        assert rot_entered.wait(timeout=5.0), "rotation never paused mid-tx"
        t_patch.start()
        # Give PATCH a brief window to attempt acquiring the shared lock.
        t_patch.join(timeout=0.1)
        assert t_patch.is_alive(), "PATCH must wait for in-flight rotation on shared lock"
    finally:
        rot_release.set()
        t_rot.join(timeout=5.0)
        t_patch.join(timeout=5.0)
        cp.query = real_query

    assert results["rot"]["status"] == "rotated"
    assert results["patch"]["capabilities"] == ["read", "write"]
    rt2 = next(r for r in cp.tables["oauth_refresh_tokens"] if r["id"] == "rt-rotated-2")
    at2 = next(r for r in cp.tables["oauth_access_tokens"] if r["id"] == "at-rotated-2")
    assert rt2["scope"] == "mcp:read mcp:write offline_access"
    assert at2["scope"] == "mcp:read mcp:write offline_access"


def test_delete_rejects_empty_or_unconfirmed_rpc_response_without_audit(
    env, monkeypatch,
):
    """Round-5 Finding 3: an empty (HTTP 204 -> None) or non-revoked RPC
    response on DELETE must raise loudly instead of reporting revoked=True or
    emitting a follow-up audit event."""
    api_tc, _, cp, _ = env
    raw_key = _api_key_fixture("e")
    _seed_key(cp, key_id="key-empty-del", plaintext=raw_key,
              owner_user_id=ADMIN_A, scopes=["graphs:read"])
    aid = _seed_grant(
        cp, kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        key_id="key-empty-del", capabilities=["read"],
        graph_scope={"mode": "all"}, status="active")

    audited: list[dict] = []

    async def capture_audit(request, org_id, action, **kwargs):
        audited.append({"org_id": org_id, "action": action, **kwargs})

    monkeypatch.setattr(ha, "_async_audit", capture_audit)
    for bad_reply in (None, {"status": "active"}):
        monkeypatch.setattr(
            cp, "rpc", lambda fn, body=None, _r=bad_reply, **kw: _r)
        with pytest.raises(RuntimeError, match="unexpected payload for revocation"):
            api_tc.delete(f"/v1/me/agents/{aid}")
    assert audited == []


def test_oauth_code_redemption_after_grant_revoke_burns_code_and_mints_no_tokens():
    """Round-5 Finding 1 (FakeControlPlane parity): if a grant is revoked after
    code issuance, redeeming that code burns it and mints zero token rows."""
    cp = _seed_cp()
    verifier, challenge = _pkce()
    code, _ = oauth.issue_auth_code(
        cp,
        client_id=CLIENT_ID,
        user_id=ADMIN_A,
        redirect_uri=REDIRECT,
        code_challenge=challenge,
        state="st-rev",
        scope="mcp:read offline_access",
        base=TEST_BASE,
        resource=None,
    )
    aid = ap.agent_id_for(
        kind="oauth", org_id=ORG_A, user_id=ADMIN_A, subject_id=CLIENT_ID)
    _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read"],
        graph_scope={"mode": "all"}, status="revoked", agent_id=aid)

    with pytest.raises(oauth.OAuthError) as exc_info:
        oauth.exchange_auth_code(
            cp,
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
            base=TEST_BASE,
        )
    assert exc_info.value.status == 400
    assert cp.tables["oauth_refresh_tokens"] == []
    assert cp.tables["oauth_access_tokens"] == []
    assert cp.tables["oauth_codes"][0]["redemption_state"] == "burned"

    # Deliberate re-authorization reactivates agent_grants at consent time and
    # permits exchange_auth_code to mint; if the active grant is subsequently
    # narrowed before code redemption, both the token response and stored rows
    # clamp cleanly to the locked grant ceiling.
    verifier2, challenge2 = _pkce()
    code2, _ = oauth.issue_auth_code(
        cp,
        client_id=CLIENT_ID,
        user_id=ADMIN_A,
        redirect_uri=REDIRECT,
        code_challenge=challenge2,
        state="st-reauth",
        scope="mcp:read mcp:write offline_access",
        base=TEST_BASE,
        resource=None,
    )
    # Narrow the active grant before redeeming code2.
    for row in cp.tables["agent_grants"]:
        if row["agent_id"] == aid:
            assert row["status"] == "active"
            row["capabilities"] = ["read"]
    minted = oauth.exchange_auth_code(
        cp,
        {
            "grant_type": "authorization_code",
            "code": code2,
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier2,
        },
        base=TEST_BASE,
    )
    assert minted["scope"] == "mcp:read offline_access"
    assert len(cp.tables["oauth_refresh_tokens"]) == 1
    assert len(cp.tables["oauth_access_tokens"]) == 1
    assert cp.tables["oauth_refresh_tokens"][0]["scope"] == "mcp:read offline_access"
    assert cp.tables["oauth_access_tokens"][0]["scope"] == "mcp:read offline_access"

    # Asymmetric partial overlap without offline_access: code requests
    # `mcp:read mcp:write` (no offline_access) while locked grant has
    # `["read", "delete"]` -> true intersection mints exact `mcp:read`
    # (neither whole-grant `mcp:read mcp:delete`, nor unclamped code, nor
    # unconditional `offline_access`).
    verifier2b, challenge2b = _pkce()
    code2b, _ = oauth.issue_auth_code(
        cp,
        client_id=CLIENT_ID,
        user_id=ADMIN_A,
        redirect_uri=REDIRECT,
        code_challenge=challenge2b,
        state="st-asym",
        scope="mcp:read mcp:write",
        base=TEST_BASE,
        resource=None,
    )
    for row in cp.tables["agent_grants"]:
        if row["agent_id"] == aid:
            row["capabilities"] = ["read", "delete"]
    minted_asym = oauth.exchange_auth_code(
        cp,
        {
            "grant_type": "authorization_code",
            "code": code2b,
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier2b,
        },
        base=TEST_BASE,
    )
    assert minted_asym["scope"] == "mcp:read"
    assert len(cp.tables["oauth_refresh_tokens"]) == 2
    assert len(cp.tables["oauth_access_tokens"]) == 2
    assert cp.tables["oauth_refresh_tokens"][-1]["scope"] == "mcp:read"
    assert cp.tables["oauth_access_tokens"][-1]["scope"] == "mcp:read"

    # Zero-overlap narrowing: code authorized Delete-only, locked grant narrowed
    # to Read-only -> RPC returns {"status": "burned"}, exchange refuses 400,
    # and zero additional token rows are minted.
    verifier3, challenge3 = _pkce()
    code3, _ = oauth.issue_auth_code(
        cp,
        client_id=CLIENT_ID,
        user_id=ADMIN_A,
        redirect_uri=REDIRECT,
        code_challenge=challenge3,
        state="st-disjoint",
        scope="mcp:delete offline_access",
        base=TEST_BASE,
        resource=None,
    )
    for row in cp.tables["agent_grants"]:
        if row["agent_id"] == aid:
            row["capabilities"] = ["read"]
    disjoint_rpc_results: list[object] = []
    real_rpc_value = cp.rpc_value

    def spy_rpc_value(fn, body=None, **kwargs):
        out = real_rpc_value(fn, body, **kwargs)
        if fn == "redeem_oauth_code":
            disjoint_rpc_results.append(out)
        return out

    cp.rpc_value = spy_rpc_value
    try:
        with pytest.raises(oauth.OAuthError) as exc3:
            oauth.exchange_auth_code(
                cp,
                {
                    "grant_type": "authorization_code",
                    "code": code3,
                    "client_id": CLIENT_ID,
                    "redirect_uri": REDIRECT,
                    "code_verifier": verifier3,
                },
                base=TEST_BASE,
            )
    finally:
        cp.rpc_value = real_rpc_value
    assert disjoint_rpc_results == [{"status": "burned"}]
    assert exc3.value.status == 400
    assert len(cp.tables["oauth_refresh_tokens"]) == 2
    assert len(cp.tables["oauth_access_tokens"]) == 2
    assert cp.tables["oauth_codes"][-1]["redemption_state"] == "burned"


def test_patch_agent_removing_final_space_succeeds_and_fails_closed(env):
    """#17585 Round 10 P1-2: clearing the last Space on a Space-enforced org
    must succeed via PATCH /v1/me/agents with explicit empty `spaces: {}`,
    fail closed at resolve/visibility time, and still reject omitted `spaces`
    or forbidden Space selections with 403."""
    api_tc, _, cp, _ = env
    from tortoise.supabase_control import resolve_api_key

    token = _api_key_fixture("z")
    _seed_key(
        cp,
        key_id="key-last-space",
        plaintext=token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read", "graphs:write"],
    )
    cp.tables["org_permission_settings"].append(
        {"org_id": ORG_A, "enabled": True, "mode": "enforce"},
    )
    grant_row = {
        "grant_id": "g-last-space",
        "org_id": ORG_A,
        "principal_id": ADMIN_A,
        "principal_type": "user",
        "scope_id": "alpha",
        "grant_kind": "steward",
        "status": "active",
        "expires_at": None,
    }
    cp.tables["org_permission_grants"].append(grant_row)
    cp.seed(
        "org_space_grants",
        [{**grant_row, "graph_id": GA_CUSTOM, "can_read": True, "can_write": False}],
    )
    aid = _seed_grant(
        cp,
        kind="api_key",
        org_id=ORG_A,
        user_id=ADMIN_A,
        key_id="key-last-space",
        capabilities=["read"],
        graph_scope={
            "mode": "selected",
            "graphs": {GA_CUSTOM: ["read"]},
            "spaces": {
                GA_CUSTOM: {"alpha": {"actions": ["read"], "allow_raw_sources": False}},
            },
        },
    )

    # Sanity: apply_space_ceiling preserves explicit empty spaces={} on enforced orgs
    # while still dropping forbidden space selections.
    live_spaces = ap.user_capabilities(cp, ADMIN_A, ORG_A)["spaces"]
    empty_req = {"mode": "selected", "graphs": {}, "spaces": {}}
    assert ap.apply_space_ceiling(empty_req, live_spaces, {}) == empty_req
    vis = ap.agent_visibility(empty_req, GA_CUSTOM, "read", capabilities=[])
    assert vis is not None
    assert vis.all_spaces is False
    assert vis.allowed_space_ids == frozenset()

    # Forbidden Space selection must still fail closed with 403.
    r_forbidden = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_CUSTOM: ["read"]},
                "spaces": {
                    GA_CUSTOM: {
                        "secret_space": {"actions": ["read"], "allow_raw_sources": False},
                    },
                },
            },
        },
    )
    assert r_forbidden.status_code == 403, r_forbidden.text

    # Omitting `spaces` on a Space-enforced org must still fail closed with 403.
    r_omitted = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": [],
            "graph_scope": {"mode": "selected", "graphs": {}},
        },
    )
    assert r_omitted.status_code == 403, r_omitted.text

    # Removing the final Space with explicit `spaces: {}` while retaining the
    # API key's `read` capability succeeds (200) and fails closed on data access
    # immediately (`graphs == {}` + `spaces == {}`), while preserving the key's
    # read scope so the user can restore an authorized Space later. (Narrowing
    # an API key's `capabilities` to `[]` permanently strips `api_keys.scopes`
    # with `delegation_depth=0` — see #17846.)
    r_clear = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {"mode": "selected", "graphs": {}, "spaces": {}},
        },
    )
    assert r_clear.status_code == 200, r_clear.text
    saved = r_clear.json()["agent"]
    assert saved["capabilities"] == ["read"]
    assert saved["graph_scope"]["mode"] == "selected"
    assert saved["graph_scope"]["graphs"] == {}

    org = resolve_api_key(cp, token)
    assert org is not None
    assert org["agent_capabilities"] == ["read"]
    assert org["agent_graph_scope"]["graphs"] == {}
    with pytest.raises(HTTPException) as exc:
        ha._require_action(org, "read", "t", graph_id=GA_CUSTOM)
    assert exc.value.status_code == 403

    # Round 20 P1-2: Both PATCH response and GET /v1/me/agents expose live
    # Space ceiling metadata (`space_enforcement_enabled`, `allowed_spaces`) so
    # users (including non-admin members) can restore authorized Spaces after
    # clearing the last Space without receiving unauthorized catalog Spaces.
    assert saved["space_enforcement_enabled"] is True
    assert GA_CUSTOM in (saved["allowed_spaces"] or {})
    assert list(saved["allowed_spaces"][GA_CUSTOM]) == ["alpha"]
    assert "secret_space" not in saved["allowed_spaces"][GA_CUSTOM]

    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    listed_agent = next(a for a in listed.json()["agents"] if a["agent_id"] == aid)
    assert listed_agent["space_enforcement_enabled"] is True
    assert list(listed_agent["allowed_spaces"][GA_CUSTOM]) == ["alpha"]

    r_restore = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_CUSTOM: ["read"]},
                "spaces": {
                    GA_CUSTOM: {
                        "alpha": {"actions": ["read"], "allow_raw_sources": False},
                    },
                },
            },
        },
    )
    assert r_restore.status_code == 200, r_restore.text
    restored = r_restore.json()["agent"]
    assert restored["capabilities"] == ["read"]
    assert restored["graph_scope"]["spaces"][GA_CUSTOM]["alpha"]["actions"] == ["read"]

    # OAuth agents can clear BOTH capabilities (`[]`) and the final Space (`{}`)
    # and still see live `allowed_spaces` to restore them later.
    _seed_oauth_token(
        cp, token="tok-last-space-oauth", user_id=ADMIN_A,
        client_id=CLIENT_ID, scope="mcp:read", org_id=ORG_A,
    )
    oauth_aid = _seed_grant(
        cp,
        kind="oauth",
        org_id=ORG_A,
        user_id=ADMIN_A,
        client_id=CLIENT_ID,
        capabilities=["read"],
        graph_scope={
            "mode": "selected",
            "graphs": {GA_CUSTOM: ["read"]},
            "spaces": {
                GA_CUSTOM: {"alpha": {"actions": ["read"], "allow_raw_sources": False}},
            },
        },
    )
    r_oauth_clear = api_tc.patch(
        f"/v1/me/agents/{oauth_aid}",
        json={
            "capabilities": [],
            "graph_scope": {"mode": "selected", "graphs": {}, "spaces": {}},
        },
    )
    assert r_oauth_clear.status_code == 200, r_oauth_clear.text
    oauth_saved = r_oauth_clear.json()["agent"]
    assert oauth_saved["capabilities"] == []
    assert list(oauth_saved["allowed_spaces"][GA_CUSTOM]) == ["alpha"]
    r_oauth_restore = api_tc.patch(
        f"/v1/me/agents/{oauth_aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_CUSTOM: ["read"]},
                "spaces": {
                    GA_CUSTOM: {
                        "alpha": {"actions": ["read"], "allow_raw_sources": False},
                    },
                },
            },
        },
    )
    assert r_oauth_restore.status_code == 200, r_oauth_restore.text
    assert r_oauth_restore.json()["agent"]["capabilities"] == ["read"]


def test_personal_api_key_ceiling_fields_match_server_enforcement(env):
    """Round 21 P2: GET and PATCH /v1/me/agents expose immutable personal API key
    scope and graph-binding ceilings (`allowed_actions`, `allowed_graph_ids`,
    `allowed_graph_actions`, `allow_all_graphs`) matching server PATCH 403 limits.
    """
    api_tc, _, cp, _ = env
    token = _api_key_fixture("r21key")
    _seed_key(
        cp,
        key_id="key-r21-work-ro",
        plaintext=token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read"],
        delegation_depth=0,
        graph_id=GA_CUSTOM,
        name="Work Read-Only Key",
    )
    aid = ap.agent_id_for(kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id="key-r21-work-ro")

    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    key_agent = next(a for a in listed.json()["agents"] if a["agent_id"] == aid)
    assert key_agent["allowed_actions"] == ["read"]
    assert key_agent["allowed_graph_ids"] == [GA_CUSTOM]
    assert key_agent["allowed_graph_actions"] == {GA_CUSTOM: ["read"]}
    assert key_agent["allow_all_graphs"] is False

    # Server rejects widening beyond key scope or graph binding, and preserves
    # the key ceiling on status-only PATCH while updating it on narrowing PATCH.
    r_widen_cap = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read", "write"],
            "graph_scope": {"mode": "selected", "graphs": {GA_CUSTOM: ["read", "write"]}},
        },
    )
    assert r_widen_cap.status_code == 403, r_widen_cap.text

    r_widen_graph = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {"mode": "selected", "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read"]}},
        },
    )
    assert r_widen_graph.status_code == 403, r_widen_graph.text

    r_pause = api_tc.patch(f"/v1/me/agents/{aid}", json={"status": "paused"})
    assert r_pause.status_code == 200, r_pause.text
    paused = r_pause.json()["agent"]
    assert paused["allowed_actions"] == ["read"]
    assert paused["allowed_graph_ids"] == [GA_CUSTOM]
    assert paused["allowed_graph_actions"] == {GA_CUSTOM: ["read"]}
    assert paused["allow_all_graphs"] is False
    assert paused["all_graphs_equivalent_ids"] is None

    r_narrow = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={"capabilities": [], "graph_scope": {"mode": "selected", "graphs": {}}},
    )
    assert r_narrow.status_code == 200, r_narrow.text
    saved = r_narrow.json()["agent"]
    after_get = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid
    )
    assert saved["allowed_actions"] == [] == after_get["allowed_actions"]
    assert saved["allowed_graph_ids"] == [] == after_get["allowed_graph_ids"]
    assert saved["allowed_graph_actions"] == {} == after_get["allowed_graph_actions"]
    assert saved["allow_all_graphs"] is False
    assert saved["all_graphs_equivalent_ids"] is None


def test_all_graphs_equivalent_ids_matches_server_collapse_contract(env):
    """Round 22 P1: GET and PATCH /v1/me/agents expose `all_graphs_equivalent_ids`
    mirroring `scope_equivalent_to_all` so the dashboard knows (including on
    secondary orgs) whenever a uniform full-org selection will collapse to
    `mode: "all"`, and returns None when restricted graphs, Space enforcement,
    or a graph-bound API key prevent collapse.
    """
    api_tc, _, cp, _ = env
    _seed_oauth_token(
        cp, token="tok-r22-collapse", user_id=ADMIN_A,
        client_id=CLIENT_ID, scope="mcp:read mcp:write", org_id=ORG_A,
    )
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={
            "mode": "selected",
            "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read", "write"]},
        },
    )

    # Normal org (no restricted graphs, Space enforcement OFF): exposes exact
    # sorted active graph IDs that collapse to mode="all".
    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    agent_view = next(a for a in listed.json()["agents"] if a["agent_id"] == aid)
    assert agent_view["all_graphs_equivalent_ids"] == sorted([GA_DEFAULT, GA_CUSTOM])

    # Uniform full-org PATCH collapses to mode="all" and preserves the field.
    r_patch = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read"]},
            },
        },
    )
    assert r_patch.status_code == 200, r_patch.text
    patched = r_patch.json()["agent"]
    assert patched["graph_scope"] == {"mode": "all"}
    assert patched["all_graphs_equivalent_ids"] == sorted([GA_DEFAULT, GA_CUSTOM])

    # Adding a restricted graph prevents mode="all" collapse -> None.
    cp.tables["graphs"].append({
        "id": "g_restricted_r22",
        "org_id": ORG_A,
        "name": "Restricted",
        "kind": "custom",
        "status": "active",
        "namespace": "ns_restricted_r22",
        "restricted": True,
    })
    listed_restricted = api_tc.get("/v1/me/agents")
    assert listed_restricted.status_code == 200, listed_restricted.text
    restricted_view = next(
        a for a in listed_restricted.json()["agents"] if a["agent_id"] == aid
    )
    assert restricted_view["all_graphs_equivalent_ids"] is None

    # Removing the restricted graph and enabling Space enforcement -> None.
    cp.tables["graphs"] = [
        g for g in cp.tables["graphs"] if g["id"] != "g_restricted_r22"
    ]
    cp.tables["org_permission_settings"].append({
        "org_id": ORG_A, "mode": "enforce", "enabled": True,
    })
    listed_enforced = api_tc.get("/v1/me/agents")
    assert listed_enforced.status_code == 200, listed_enforced.text
    enforced_view = next(
        a for a in listed_enforced.json()["agents"] if a["agent_id"] == aid
    )
    assert enforced_view["all_graphs_equivalent_ids"] is None


def test_stale_catalog_collapse_guard_and_available_graphs_contract(env):
    """Round 23 P1-1 & P2-1/P2-2: GET/PATCH expose active non-restricted
    `available_graphs`, and `allow_all_graphs_collapse=False` rejects an
    unconfirmed `selected -> all` collapse with HTTP 409 when a third graph
    disappears between load and save while leaving DB state unchanged.
    """
    api_tc, _, cp, _ = env
    third_gid = "g_17583athird00003"
    cp.tables["graphs"].append({
        "id": third_gid,
        "org_id": ORG_A,
        "name": "Third",
        "kind": "custom",
        "status": "active",
        "namespace": "ns_third_r23",
        "restricted": False,
    })
    cp.tables["graphs"].append({
        "id": "g_17583aarchived04",
        "org_id": ORG_A,
        "name": "Archived Graph",
        "kind": "custom",
        "status": "archived",
        "namespace": "ns_archived_r23",
        "restricted": False,
    })
    _seed_oauth_token(
        cp, token="tok-r23-guard", user_id=ADMIN_A,
        client_id=CLIENT_ID, scope="mcp:read mcp:write", org_id=ORG_A,
    )
    aid = _seed_grant(
        cp, kind="oauth", org_id=ORG_A, user_id=ADMIN_A,
        client_id=CLIENT_ID, capabilities=["read", "write"],
        graph_scope={
            "mode": "selected",
            "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read", "write"]},
        },
    )

    # Active graphs only in `available_graphs` (archived excluded).
    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    view = next(a for a in listed.json()["agents"] if a["agent_id"] == aid)
    avail_ids = sorted(g["graph_id"] for g in view["available_graphs"])
    assert avail_ids == sorted([GA_DEFAULT, GA_CUSTOM, third_gid])
    assert "g_17583aarchived04" not in avail_ids

    # Archive Third after the editor loaded; unconfirmed PATCH with
    # allow_all_graphs_collapse=False MUST return HTTP 409 and NOT persist mode="all".
    for g in cp.tables["graphs"]:
        if g["id"] == third_gid:
            g["status"] = "archived"

    r_bad_type = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={"allow_all_graphs_collapse": "nope", "capabilities": ["read"]},
    )
    assert r_bad_type.status_code == 400, r_bad_type.text

    r_conflict = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read"]},
            },
            "allow_all_graphs_collapse": False,
        },
    )
    assert r_conflict.status_code == 409, r_conflict.text
    assert "All graphs" in r_conflict.json()["detail"]

    # DB state MUST remain untouched at the original selected scope.
    after_conflict = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid
    )
    assert after_conflict["graph_scope"] == {
        "mode": "selected",
        "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read", "write"]},
    }
    assert sorted(g["graph_id"] for g in after_conflict["available_graphs"]) == sorted(
        [GA_DEFAULT, GA_CUSTOM]
    )

    # Explicitly confirmed PATCH (allow_all_graphs_collapse=True) collapses cleanly.
    r_ok = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {
                "mode": "selected",
                "graphs": {GA_DEFAULT: ["read"], GA_CUSTOM: ["read"]},
            },
            "allow_all_graphs_collapse": True,
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["agent"]["graph_scope"] == {"mode": "all"}


def test_deleted_secondary_read_graph_excluded_from_personal_key_ceiling(env):
    """Round 24 P2-1: when a personal API key is bound to GA_DEFAULT with
    GA_CUSTOM as an additional selected read graph and GA_CUSTOM is deleted,
    GET and PATCH /v1/me/agents must exclude GA_CUSTOM from available_graphs,
    allowed_graph_ids, and allowed_graph_actions so saving active-graph edits
    succeeds cleanly instead of returning HTTP 400.
    """
    api_tc, _, cp, _ = env
    token = _api_key_fixture("r24del")
    _seed_key(
        cp,
        key_id="key-r24-del-read",
        plaintext=token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read", "graphs:write"],
        graph_id=GA_DEFAULT,
        name="Bound + Deleted Secondary Key",
    )
    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-r24-del-read")
    krow["read_scope_mode"] = "selected"
    krow["read_graph_ids"] = [GA_CUSTOM]

    # Mark secondary read graph deleted.
    for g in cp.tables["graphs"]:
        if g["id"] == GA_CUSTOM:
            g["status"] = "deleted"

    aid = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id="key-r24-del-read",
    )
    listed = api_tc.get("/v1/me/agents")
    assert listed.status_code == 200, listed.text
    key_view = next(a for a in listed.json()["agents"] if a["agent_id"] == aid)
    assert [g["graph_id"] for g in key_view["available_graphs"]] == [GA_DEFAULT]
    assert key_view["allowed_graph_ids"] == [GA_DEFAULT]
    assert list((key_view["allowed_graph_actions"] or {}).keys()) == [GA_DEFAULT]
    assert GA_CUSTOM not in key_view["allowed_graph_ids"]

    # Clearing Write on GA_DEFAULT succeeds with HTTP 200 and preserves ceiling exclusion.
    r_patch = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read", "delete"],
            "graph_scope": {"mode": "selected", "graphs": {GA_DEFAULT: ["read", "delete"]}},
        },
    )
    assert r_patch.status_code == 200, r_patch.text
    saved = r_patch.json()["agent"]
    assert saved["allowed_graph_ids"] == [GA_DEFAULT]
    assert list((saved["allowed_graph_actions"] or {}).keys()) == [GA_DEFAULT]


def test_api_key_patch_returns_committed_narrowed_ceiling(env):
    """Round 28 P2-1: narrowing a personal Work-bound API key from Read/Write
    to Read must immediately return the committed narrowed ceiling (`allowed_actions`,
    `allowed_graph_actions`) on the PATCH response, matching the subsequent GET
    instead of advertising stale Write/Delete capabilities that fail with 403.
    """
    api_tc, _, cp, _ = env
    token = _api_key_fixture("r28narrow")
    _seed_key(
        cp,
        key_id="key-r28-work-rw",
        plaintext=token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read", "graphs:write"],
        delegation_depth=0,
        graph_id=GA_CUSTOM,
        name="Work RW Key",
    )
    aid = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A, subject_id="key-r28-work-rw",
    )

    initial = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid
    )
    assert initial["allowed_actions"] == ["read", "write", "delete"]
    assert initial["allowed_graph_actions"] == {GA_CUSTOM: ["read", "write", "delete"]}

    r_narrow = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read"],
            "graph_scope": {"mode": "selected", "graphs": {GA_CUSTOM: ["read"]}},
        },
    )
    assert r_narrow.status_code == 200, r_narrow.text
    patched = r_narrow.json()["agent"]
    after_get = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid
    )
    assert patched["allowed_actions"] == ["read"] == after_get["allowed_actions"]
    assert patched["allowed_graph_ids"] == [GA_CUSTOM] == after_get["allowed_graph_ids"]
    assert patched["allowed_graph_actions"] == {GA_CUSTOM: ["read"]} == after_get["allowed_graph_actions"]

    r_restore = api_tc.patch(
        f"/v1/me/agents/{aid}",
        json={
            "capabilities": ["read", "write"],
            "graph_scope": {"mode": "selected", "graphs": {GA_CUSTOM: ["read", "write"]}},
        },
    )
    assert r_restore.status_code == 403, r_restore.text


def test_narrowing_non_delegated_api_key_to_empty_never_flips_legacy_full_access(env):
    """#17846: narrowing a non-delegated personal API key (`delegation_depth=None`)
    to `capabilities=[]` stamps `delegation_depth=0`, keeps `legacy_full_access=False`,
    immediately returns an empty ceiling on PATCH + GET, and blocks follow-up widening."""
    from tortoise.supabase_control import resolve_api_key

    api_tc, _, cp, user_ref = env
    ro_token = _api_key_fixture("17846ro")
    _seed_key(
        cp,
        key_id="key-17846-ro-nondeleg",
        plaintext=ro_token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read"],
        delegation_depth=None,
        graph_id=GA_CUSTOM,
        name="Personal Read-Only Key",
    )
    aid_ro = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-17846-ro-nondeleg",
    )

    r_narrow = api_tc.patch(
        f"/v1/me/agents/{aid_ro}",
        json={"capabilities": [], "graph_scope": {"mode": "selected", "graphs": {}}},
    )
    assert r_narrow.status_code == 200, r_narrow.text
    patched = r_narrow.json()["agent"]
    after_get = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid_ro
    )
    assert patched["allowed_actions"] == [] == after_get["allowed_actions"]
    assert patched["allowed_graph_ids"] == [] == after_get["allowed_graph_ids"]
    assert patched["allowed_graph_actions"] == {} == after_get["allowed_graph_actions"]

    krow = next(r for r in cp.tables["api_keys"] if r["id"] == "key-17846-ro-nondeleg")
    assert krow["scopes"] == []
    assert krow["delegation_depth"] == 0

    resolved = resolve_api_key(cp, ro_token)
    assert resolved["legacy_full_access"] is False
    assert resolved["delegation_depth"] == 0
    assert resolved["scopes"] == []

    # Follow-up PATCH attempting to widen a formerly read-only key to R/W/D must 403.
    r_widen = api_tc.patch(
        f"/v1/me/agents/{aid_ro}",
        json={
            "capabilities": ["read", "write", "delete"],
            "graph_scope": {"mode": "selected", "graphs": {GA_CUSTOM: ["read", "write", "delete"]}},
        },
    )
    assert r_widen.status_code == 403, r_widen.text

    # Legacy full-access key: status-only pause preserves legacy (None, []), while
    # explicit narrowing to [] stamps delegation_depth=0 and blocks re-widening.
    leg_token = _api_key_fixture("17846leg")
    _seed_key(
        cp,
        key_id="key-17846-legacy",
        plaintext=leg_token,
        owner_user_id=ADMIN_A,
        scopes=[],
        delegation_depth=None,
        name="Legacy Full Key",
    )
    aid_leg = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-17846-legacy",
    )
    r_pause = api_tc.patch(f"/v1/me/agents/{aid_leg}", json={"status": "paused"})
    assert r_pause.status_code == 200, r_pause.text
    leg_row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-17846-legacy")
    assert leg_row["scopes"] == []
    assert leg_row["delegation_depth"] is None
    assert r_pause.json()["agent"]["allowed_actions"] == ["read", "write", "delete"]

    r_leg_zero = api_tc.patch(
        f"/v1/me/agents/{aid_leg}",
        json={"capabilities": [], "graph_scope": {"mode": "selected", "graphs": {}}},
    )
    assert r_leg_zero.status_code == 200, r_leg_zero.text
    leg_patched = r_leg_zero.json()["agent"]
    leg_get = next(
        a for a in api_tc.get("/v1/me/agents").json()["agents"] if a["agent_id"] == aid_leg
    )
    assert leg_patched["allowed_actions"] == [] == leg_get["allowed_actions"]
    assert leg_row["scopes"] == []
    assert leg_row["delegation_depth"] == 0
    assert resolve_api_key(cp, leg_token)["legacy_full_access"] is False

    r_leg_rewiden = api_tc.patch(
        f"/v1/me/agents/{aid_leg}",
        json={"capabilities": ["read"]},
    )
    assert r_leg_rewiden.status_code == 403, r_leg_rewiden.text

    # Non-delegated key with extra admin scope (`keys:manage`): admin retains
    # `keys:manage` with `delegation_depth=None` (non-empty scopes -> non-legacy).
    adm_token = _api_key_fixture("17846adm")
    _seed_key(
        cp,
        key_id="key-17846-admin-extra",
        plaintext=adm_token,
        owner_user_id=ADMIN_A,
        scopes=["graphs:read", "keys:manage"],
        delegation_depth=None,
        name="Admin Extra Key",
    )
    aid_adm = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=ADMIN_A,
        subject_id="key-17846-admin-extra",
    )
    r_adm_zero = api_tc.patch(
        f"/v1/me/agents/{aid_adm}",
        json={"capabilities": [], "graph_scope": {"mode": "selected", "graphs": {}}},
    )
    assert r_adm_zero.status_code == 200, r_adm_zero.text
    adm_row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-17846-admin-extra")
    assert adm_row["scopes"] == ["keys:manage"]
    assert adm_row["delegation_depth"] is None
    assert r_adm_zero.json()["agent"]["allowed_actions"] == []
    assert resolve_api_key(cp, adm_token)["legacy_full_access"] is False
    assert api_tc.patch(
        f"/v1/me/agents/{aid_adm}", json={"capabilities": ["read"]},
    ).status_code == 403

    # Non-admin member loses extra admin scope -> scopes become [] and
    # delegation_depth stamps 0 so it never flips into legacy_full_access.
    mem_token = _api_key_fixture("17846mem")
    _seed_key(
        cp,
        key_id="key-17846-member-extra",
        plaintext=mem_token,
        owner_user_id=MEMBER_A,
        scopes=["graphs:read", "keys:manage"],
        delegation_depth=None,
        name="Member Extra Key",
    )
    aid_mem = ap.agent_id_for(
        kind="api_key", org_id=ORG_A, user_id=MEMBER_A,
        subject_id="key-17846-member-extra",
    )
    prev_user = dict(user_ref)
    user_ref["user_id"] = MEMBER_A
    user_ref["email"] = "member@example.com"
    try:
        r_mem_zero = api_tc.patch(
            f"/v1/me/agents/{aid_mem}",
            json={"capabilities": [], "graph_scope": {"mode": "selected", "graphs": {}}},
        )
        assert r_mem_zero.status_code == 200, r_mem_zero.text
        mem_row = next(r for r in cp.tables["api_keys"] if r["id"] == "key-17846-member-extra")
        assert mem_row["scopes"] == []
        assert mem_row["delegation_depth"] == 0
        assert r_mem_zero.json()["agent"]["allowed_actions"] == []
        assert resolve_api_key(cp, mem_token)["legacy_full_access"] is False
        assert api_tc.patch(
            f"/v1/me/agents/{aid_mem}",
            json={"capabilities": ["read"]},
        ).status_code == 403
    finally:
        user_ref["user_id"] = prev_user["user_id"]
        user_ref["email"] = prev_user["email"]
