"""Wave 1A (#17316) schema, drift, registry-parity, and policy-wiring tests."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tests.fake_control_plane import FakeControlPlane
from tortoise.auth import hash_api_key, lookup_hash
from tortoise.exceptions import ControlPlaneError
from tortoise.hosted_api import (
    _assert_graph_owned,
    _require_legacy_login_credential,
    _resolve_replace_target,
)
from tortoise.key_permissions import normalize_read_scope_fields
from tortoise.sdk import TortoiseSDK
from tortoise.supabase_control import (
    KeyCapRefusal,
    KeyMintValidationError,
    api_key_by_id,
    mint_provisioned_key_v2,
    org_api_keys,
    resolve_api_key,
)

TOKEN = "tt_unit_test_session_key_00000000001"
FREE_TEAM = {
    "id": "team-free-001", "name": "Free Team", "tier": "free",
    "max_users": 1, "max_graphs": 1, "graph_size_cap": 10000,
    "ops_allowance": 1000,
}


def _key_row(**overrides) -> dict:
    row = {
        "id": "key-001", "org_id": "team-free-001",
        "lookup_hash": lookup_hash(TOKEN),
        "key_prefix": TOKEN[:10], "created_via": "provisioned",
        "created_by": "user-1", "expires_at": None, "revoked_at": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    row.update(overrides)
    return row


def _fake(rows: list[dict] | None = None) -> FakeControlPlane:
    fake = FakeControlPlane({"api_keys": [], "organizations": [dict(FREE_TEAM)]})
    if rows:
        fake.seed("api_keys", rows)
    return fake


# ── Migration file contract ────────────────────────────────────────────────

def test_migration_adds_schema_and_versioned_rpc_without_touching_v1():
    from pathlib import Path
    mig = Path("supabase/migrations/20261225000000_asymmetric_key_read_scope.sql")
    sql = mig.read_text()
    assert "ADD COLUMN IF NOT EXISTS read_scope_mode text NOT NULL DEFAULT 'legacy'" in sql
    assert "ADD COLUMN IF NOT EXISTS read_graph_ids jsonb NOT NULL DEFAULT '[]'::jsonb" in sql
    assert "chk_api_keys_read_scope_mode" in sql
    assert "chk_api_keys_read_graph_ids_array" in sql
    assert "chk_api_keys_read_scope_mode_ids_consistent" in sql
    assert "CREATE OR REPLACE FUNCTION public.provision_api_key_v2(" in sql
    assert "public.provision_api_key(" not in sql
    assert "FOR NO KEY UPDATE" in sql
    assert "public.api_key_slot_count" in sql
    assert "COALESCE(p_cap_slot_credit, 0)" in sql
    assert "SET search_path = ''" in sql
    assert "FROM public, anon, authenticated" in sql
    assert "TO service_role" in sql
    assert sql.index("provision_api_key_v2(text, text, text, text, text,") > 0
    # Only the harness/build files changed by this lane; the new suite is
    # explicitly registered (not merely present on disk).
    validate = Path("supabase/tests/pglite/validate.mjs").read_text()
    assert "20261225000000_asymmetric_key_read_scope.sql" in validate


# ── resolve_api_key: drift-only fallback + malformed fail-closed ───────────

def test_resolve_api_key_carries_read_scope_fields():
    fake = _fake([_key_row(read_scope_mode="selected",
                           read_graph_ids=["g_a", "g_b"])])
    team = resolve_api_key(fake, TOKEN)
    assert team is not None
    assert team["read_scope_mode"] == "selected"
    assert team["read_graph_ids"] == ["g_a", "g_b"]


def test_resolve_api_key_new_columns_drift_falls_back_to_c1_tier():
    fake = FakeControlPlane(
        {"organizations": [dict(FREE_TEAM)]},
        missing_columns={"api_keys": {"read_scope_mode", "read_graph_ids"}},
    )
    fake.seed("api_keys", [_key_row()])
    team = resolve_api_key(fake, TOKEN)
    assert team is not None
    assert team["read_scope_mode"] == "legacy"
    assert team["read_graph_ids"] == []
    # C1 fields were readable on the fallback rung → login refusal marker stays off.
    assert team["tenancy_unreadable"] is False


def test_resolve_api_key_outage_does_not_fall_back():
    fake = _fake([_key_row()])
    fake.fail_query(
        match=lambda table, method, select, filters: (
            table == "api_keys" and select and "read_scope_mode" in select),
        exc=RuntimeError("upstream timeout"),
    )
    with pytest.raises(RuntimeError, match="upstream timeout"):
        resolve_api_key(fake, TOKEN)


@pytest.mark.parametrize("overrides", [
    {"read_scope_mode": "bogus"},
    {"read_scope_mode": "selected", "read_graph_ids": "g_a"},
    {"read_scope_mode": "selected", "read_graph_ids": ["default"]},
    {"read_scope_mode": "legacy", "read_graph_ids": ["g_a"]},
])
def test_resolve_api_key_malformed_read_scope_fails_closed(overrides):
    fake = _fake([_key_row(**overrides)])
    with pytest.raises(RuntimeError, match="malformed"):
        resolve_api_key(fake, TOKEN)
    assert fake.query_count == 1  # no drift retry for malformed values


# ── org_api_keys / api_key_by_id ────────────────────────────────────────────

def test_org_api_keys_and_by_id_carry_read_scope_with_drift_fallback():
    fake = _fake([_key_row(read_scope_mode="selected",
                           read_graph_ids=["g_a"])])
    rows = org_api_keys(fake, "team-free-001")
    assert rows[0]["read_scope_mode"] == "selected"
    assert rows[0]["read_graph_ids"] == ["g_a"]
    row = api_key_by_id(fake, "key-001")
    assert row["read_scope_mode"] == "selected"
    assert row["read_graph_ids"] == ["g_a"]

    drifted = FakeControlPlane(
        {"api_keys": [], "organizations": [dict(FREE_TEAM)]},
        missing_columns={"api_keys": {"read_scope_mode", "read_graph_ids"}},
    )
    drifted.seed("api_keys", [_key_row()])
    rows = org_api_keys(drifted, "team-free-001")
    assert rows[0]["read_scope_mode"] == "legacy"
    assert rows[0]["read_graph_ids"] == []
    row = api_key_by_id(drifted, "key-001")
    assert row["read_scope_mode"] == "legacy"
    assert row["read_graph_ids"] == []


def test_org_api_keys_outage_does_not_fall_back():
    fake = _fake([_key_row()])
    fake.fail_query(
        match=lambda table, method, select, filters: (
            table == "api_keys" and select and "read_scope_mode" in select),
        exc=RuntimeError("HTTP 503 upstream timeout"),
    )
    with pytest.raises(RuntimeError, match="503"):
        org_api_keys(fake, "team-free-001")


# ── mint_provisioned_key_v2 ────────────────────────────────────────────────

def test_mint_provisioned_key_v2_calls_rpc_and_stores_fields():
    fake = _fake()
    fake.seed("graphs", [{
        "id": "g_primary", "org_id": "team-free-001", "name": "p",
        "kind": "custom", "namespace": "ns", "status": "active",
    }, {
        "id": "g_extra", "org_id": "team-free-001", "name": "e",
        "kind": "custom", "namespace": "ns2", "status": "active",
    }])
    mint_provisioned_key_v2(fake, {
        "id": "k-v2", "org_id": "team-free-001",
        "lookup_hash": "lu", "key_prefix": "tk_",
        "created_via": "provisioned", "created_by": "u",
        "created_at": "2026-12-25T00:00:00Z", "expires_at": None,
        "name": "asym", "graph_id": "g_primary",
        "scopes": ["graphs:read", "graphs:write"],
        "created_by_key_id": None, "delegation_depth": None,
        "read_scope_mode": "selected",
        "read_graph_ids": ["g_extra", "g_extra"],
    }, max_keys=5)
    row = next(r for r in fake.tables["api_keys"] if r["id"] == "k-v2")
    assert row["read_scope_mode"] == "selected"
    assert row["read_graph_ids"] == ["g_extra"]
    fn, payload = fake.rpc_calls[-1]
    assert fn == "provision_api_key_v2"
    assert payload["p_read_scope_mode"] == "selected"
    assert payload["p_read_graph_ids"] == ["g_extra"]


def test_mint_provisioned_key_v2_maps_cap_and_validation_errors():
    fake = _fake()
    fake.seed("api_keys", [_key_row(id="k1"), _key_row(id="k2", lookup_hash="lu2")])
    with pytest.raises(KeyCapRefusal):
        mint_provisioned_key_v2(fake, {
            "id": "k3", "org_id": "team-free-001", "lookup_hash": "lu3",
            "key_prefix": "tk_", "created_via": "provisioned",
            "created_by": "u", "created_at": "2026-12-25T00:00:00Z",
            "read_scope_mode": "legacy", "read_graph_ids": [],
        }, max_keys=2, cap_slot_credit=0)

    before = len(fake.rpc_calls)
    with pytest.raises(KeyMintValidationError):
        mint_provisioned_key_v2(fake, {
            "id": "k4", "org_id": "team-free-001", "lookup_hash": "lu4",
            "key_prefix": "tk_", "created_via": "provisioned",
            "created_by": "u", "created_at": "2026-12-25T00:00:00Z",
            "read_scope_mode": "bogus", "read_graph_ids": [],
        }, max_keys=None)
    assert len(fake.rpc_calls) == before  # local validation never calls the RPC

    with pytest.raises(KeyMintValidationError):
        mint_provisioned_key_v2(fake, {
            "id": "k5", "org_id": "team-free-001", "lookup_hash": "lu5",
            "key_prefix": "tk_", "created_via": "provisioned",
            "created_by": "u", "created_at": "2026-12-25T00:00:00Z",
            "read_scope_mode": "selected", "read_graph_ids": ["g_foreign"],
        }, max_keys=None)


# ── active-graph binding checks ─────────────────────────────────────────────

def test_graph_binding_rejects_soft_deleted_graph():
    fake = _fake([_key_row(graph_id="g_del", scopes=["graphs:read"],
                           delegation_depth=0)])
    fake.seed("graphs", [{
        "id": "g_del", "org_id": "team-free-001", "name": "gone",
        "kind": "custom", "namespace": "ns", "status": "deleted",
    }])
    team = resolve_api_key(fake, TOKEN)
    assert team is not None
    assert team["graph_namespace"] is None


def test_assert_graph_owned_rejects_deleted_in_supabase_and_registry(monkeypatch, tmp_path):
    import tortoise.hosted_api as ha
    import tortoise.supabase_control as sc

    fake = _fake()
    fake.seed("graphs", [{
        "id": "g_del", "org_id": "org-1", "name": "gone",
        "kind": "custom", "namespace": "ns", "status": "deleted",
    }])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    with pytest.raises(HTTPException) as ei:
        _assert_graph_owned({"org_id": "org-1"}, "g_del", "ns")
    assert ei.value.status_code == 404

    sdk = TortoiseSDK(db_path=str(tmp_path / "del.db"))
    sdk._get_registry().query(
        "CREATE (g:Graph {id:'g_del2', org_id:'org-2', name:'gone', "
        "kind:'custom', namespace:'ns2', status:'deleted'})")
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: sdk)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    with pytest.raises(HTTPException) as ei2:
        _assert_graph_owned({"org_id": "org-2"}, "g_del2", "ns2")
    assert ei2.value.status_code == 404


# ── session login refusal ───────────────────────────────────────────────────

@pytest.mark.parametrize("extra", [
    {"read_scope_mode": "selected"},
    {"read_scope_mode": "all"},
    {"read_scope_mode": "legacy", "read_graph_ids": ["g_x"]},
])
def test_legacy_login_refused_for_asymmetric_credentials(extra):
    org = {
        "legacy_full_access": True, "delegation_depth": None,
        "graph_id": None, "scopes": [], "tenancy_unreadable": False,
        **extra,
    }
    with pytest.raises(HTTPException) as ei:
        _require_legacy_login_credential(org)
    assert ei.value.status_code == 403
    assert ei.value.detail["error_code"] == "KEY_NOT_USER_MINTED"


def test_legacy_login_allows_legacy_credential_with_empty_read_scope():
    _require_legacy_login_credential({
        "legacy_full_access": True, "delegation_depth": None,
        "graph_id": None, "scopes": [], "tenancy_unreadable": False,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    })


# ── SDK registry parity: create + verify + REST auth projections ───────────

def test_registry_apikey_create_and_verify_carry_read_scope(tmp_path):
    sdk = TortoiseSDK(db_path=str(tmp_path / "reg.db"))
    org = sdk._org_create("asym-team")
    created = sdk._apikey_create(
        org["id"], "user-1", graph_id="g_primary",
        scopes=["graphs:read", "graphs:write"],
        delegation_depth=None,
        read_scope_mode="selected", read_graph_ids=["g_extra"])
    resolved = sdk._apikey_verify(created["api_key"])
    assert resolved is not None
    assert resolved["read_scope_mode"] == "selected"
    assert resolved["read_graph_ids"] == ["g_extra"]

    legacy = sdk._apikey_create(org["id"], "user-1")
    legacy_resolved = sdk._apikey_verify(legacy["api_key"])
    assert legacy_resolved is not None
    assert legacy_resolved["read_scope_mode"] == "legacy"
    assert legacy_resolved["read_graph_ids"] == []

    with pytest.raises(ControlPlaneError):
        sdk._apikey_create(org["id"], "user-1",
                           read_scope_mode="bogus")
    with pytest.raises(ControlPlaneError):
        sdk._apikey_create(org["id"], "user-1",
                           read_scope_mode="selected",
                           read_graph_ids=["default"])
    with pytest.raises(ControlPlaneError):
        sdk._apikey_create(org["id"], "user-1", graph_id="default")


def test_registry_deleted_graph_never_resolves_namespace(monkeypatch, tmp_path):
    import tortoise.hosted_api as ha

    sdk = TortoiseSDK(db_path=str(tmp_path / "regdel.db"))
    org = sdk._org_create("regdel-team")
    sdk._get_registry().query(
        "CREATE (g:Graph {id:'g_regdel', org_id:$tid, name:'gone', "
        "kind:'custom', namespace:'ns_del', status:'deleted'})",
        params={"tid": org["id"]})
    created = sdk._apikey_create(
        org["id"], "user-1", graph_id="g_regdel", scopes=["graphs:read"],
        delegation_depth=None, read_scope_mode="selected",
        read_graph_ids=[])
    resolved = sdk._apikey_verify(created["api_key"])
    assert resolved is not None
    assert resolved["graph_namespace"] is None

    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: sdk)
    monkeypatch.setattr(ha, "last_used_due", lambda _kid: False)
    rest = asyncio.run(ha._get_current_org_registry(
        _registry_request(created["api_key"]), created["api_key"]))
    assert rest["graph_namespace"] is None


def test_registry_apikey_verify_fails_closed_on_malformed_node(tmp_path):
    sdk = TortoiseSDK(db_path=str(tmp_path / "bad.db"))
    org = sdk._org_create("bad-team")
    created = sdk._apikey_create(org["id"], "user-1")
    sdk._get_registry().query(
        "MATCH (k:APIKey {id:$id}) SET k.read_scope_mode = 'bogus'",
        params={"id": created["id"]})
    assert sdk._apikey_verify(created["api_key"]) is None


def _registry_request(token: str, path: str = "/v1/team"):
    req = MagicMock()
    req.url.path = path
    req.headers = {"Authorization": f"Bearer {token}"}
    req.state = MagicMock()
    return req


def test_rest_registry_auth_projections_all_carry_read_scope(monkeypatch, tmp_path):
    import tortoise.hosted_api as ha

    sdk = TortoiseSDK(db_path=str(tmp_path / "rest.db"))
    org = sdk._org_create("rest-team")
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: sdk)
    monkeypatch.setattr(ha, "last_used_due", lambda _kid: False)

    # Path 1 — prefix query. Path 2 — no-prefix fallback query. Path 3 — full scan.
    p1 = sdk._apikey_create(
        org["id"], "user-1", scopes=["graphs:read"],
        delegation_depth=None,
        read_scope_mode="selected", read_graph_ids=["g_extra"])
    tok1 = p1["api_key"]

    tok2 = "tt_fallback_path_key_00000002"
    sdk._get_registry().query(
        "CREATE (k:APIKey {id:'k-fallback', org_id:$tid, key_hash:$kh, "
        "key_prefix:'legacy00', created_by:'user-1', "
        "read_scope_mode:'selected', read_graph_ids:['g_fb']})",
        params={"tid": org["id"], "kh": hash_api_key(tok2)})

    tok3 = "tt_fullscan_path_key_00000003"
    sdk._get_registry().query(
        "CREATE (k:APIKey {id:'k-decoy', org_id:$tid, key_hash:$kh, "
        "key_prefix:$kp, created_by:'user-1'})",
        params={"tid": org["id"], "kh": hash_api_key(tok3 + "-decoy"),
                "kp": tok3[:10]})
    sdk._get_registry().query(
        "CREATE (k:APIKey {id:'k-target', org_id:$tid, key_hash:$kh, "
        "key_prefix:'otherpre0', created_by:'user-1', "
        "read_scope_mode:'all', read_graph_ids:[]})",
        params={"tid": org["id"], "kh": hash_api_key(tok3)})

    for token, mode, ids in (
        (tok1, "selected", ["g_extra"]),
        (tok2, "selected", ["g_fb"]),
        (tok3, "all", []),
    ):
        resolved = asyncio.run(ha._get_current_org_registry(
            _registry_request(token), token))
        assert resolved["read_scope_mode"] == mode
        assert resolved["read_graph_ids"] == ids
        verified = sdk._apikey_verify(token)
        assert verified is not None
        assert verified["read_scope_mode"] == mode
        assert verified["read_graph_ids"] == ids


def test_rotatable_key_row_carries_read_scope(monkeypatch, tmp_path):
    import tortoise.hosted_api as ha
    import tortoise.supabase_control as sc

    sdk = TortoiseSDK(db_path=str(tmp_path / "rot.db"))
    org = sdk._org_create("rot-team")
    created = sdk._apikey_create(
        org["id"], "user-1", scopes=["graphs:read"],
        delegation_depth=None, read_scope_mode="selected",
        read_graph_ids=["g_rot"])
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: sdk)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    row = ha._rotatable_key_row(org["id"], created["id"])
    assert row is not None
    assert row["read_scope_mode"] == "selected"
    assert row["read_graph_ids"] == ["g_rot"]


def test_normalize_read_scope_rejects_default_and_accepts_valid():
    assert normalize_read_scope_fields(
        "selected", ["g_a", "g_a"]) == ("selected", ["g_a"])
    with pytest.raises(ValueError):
        normalize_read_scope_fields("selected", ["default"])


def test_session_replace_refuses_asymmetric_row_after_ownership(monkeypatch):
    import tortoise.supabase_control as sc

    user_id = "9f2c1a40-0000-4a00-8000-000000000001"
    fake = FakeControlPlane({"api_keys": [], "organizations": [dict(FREE_TEAM)]})
    fake.seed("api_keys", [_key_row(
        id="k-own", created_via="bootstrap", created_by=user_id,
        read_scope_mode="selected", read_graph_ids=["g_extra"])])
    fake.seed("api_keys", [_key_row(
        id="k-foreign", org_id="team-other", created_via="bootstrap",
        created_by=user_id, read_scope_mode="selected",
        read_graph_ids=["g_extra"])])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)

    with pytest.raises(HTTPException) as foreign:
        asyncio.run(_resolve_replace_target("team-free-001", "k-foreign", user_id))
    assert foreign.value.status_code == 403
    assert foreign.value.detail == "Not your API key"

    with pytest.raises(HTTPException) as own:
        asyncio.run(_resolve_replace_target("team-free-001", "k-own", user_id))
    assert own.value.status_code == 409
    assert "Wave 2" in own.value.detail
