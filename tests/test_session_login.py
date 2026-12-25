"""POST /v1/session/login — #1511 API-key → session exchange endpoint tests.

Mirrors test_claim_endpoints.py: Supabase-mode env + FakeControlPlane +
monkeypatched httpx for the GoTrue admin calls. The exchange resolves the
key (resolve_api_key parity), enforces the dashboard-login gate (forced),
branches on the key's created_by shape, and mints the CREATOR's session
(no member-key escalation) via GoTrue generate_link + /verify.
"""
from __future__ import annotations

import os
import sys
import time
import uuid

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha_mod
import tortoise.supabase_control as sc
from tests.fake_control_plane import FakeControlPlane
from tortoise.auth import lookup_hash
from tortoise.hosted_api import app

_SUPABASE_URL = "https://sessionlogin.supabase.co"
_OWNER = "e7e0794e-267d-427c-a3a2-7d01cfd5611e"
_MEMBER = "fa3d811a-e4c8-4cf4-a001-aa2959472d85"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", _SUPABASE_URL)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-session-login")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    ha_mod._SESSION_BUCKETS.clear()
    fake = FakeControlPlane()
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    yield fake
    ha_mod._SESSION_BUCKETS.clear()


@pytest.fixture
def fake(_env):
    return _env


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _seed_team(fake, *, org_id="t1", created_by=_OWNER,
               user_ids=None, status="active", email="owner@example.com",
               team_extra=None):
    """Seed a claimed team + an api_keys row created by `created_by`."""
    org_row = {"id": org_id, "name": "Team", "tier": "free",
                "max_users": 5, "max_graphs": 5, "graph_size_cap": 10000,
                "ops_allowance": 1000, "email": email,
                "dashboard_key_login": True}
    if team_extra:
        org_row.update(team_extra)
    fake.seed("organizations", [org_row])
    mems = [{"org_id": org_id, "user_id": uid, "role": "owner" if uid == _OWNER else "member",
             "status": status}
            for uid in (user_ids or [_OWNER, _MEMBER])]
    fake.seed("org_memberships", mems)
    return org_id


def _mint_key(fake, org_id="t1", created_by=_OWNER, **extra):
    plain = f"{extra.pop('prefix', 'tt_')}{uuid.uuid4().hex}"
    fake.seed("api_keys", [{
        "id": f"k-{uuid.uuid4().hex[:8]}",
        "org_id": org_id,
        "lookup_hash": lookup_hash(plain),
        "key_prefix": plain[:10],
        "created_via": "provisioned",
        "created_by": created_by,
        "enabled": True,
        "revoked_at": None,
        "expires_at": None,
        **extra,
    }])
    return plain


def _patch_gotrue(monkeypatch, *, user_email="owner@example.com",
                  session_user_id=_OWNER):
    """Patch httpx GET (admin user) + POST (generate_link + verify)."""
    def _get(url, **kwargs):
        assert url.endswith(f"/auth/v1/admin/users/{_OWNER}") or \
            url.endswith(f"/auth/v1/admin/users/{_MEMBER}"), f"url: {url}"
        return httpx.Response(200, json={"id": session_user_id, "email": user_email},
                              request=httpx.Request("GET", url))

    def _post(url, **kwargs):
        if url.endswith("/auth/v1/admin/generate_link"):
            return httpx.Response(200, json={"hashed_token": "ht-1"},
                                  request=httpx.Request("POST", url))
        if url.endswith("/auth/v1/verify"):
            return httpx.Response(200, json={
                "access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                "expires_at": 9999999999, "token_type": "bearer",
                "user": {"id": session_user_id, "email": user_email}},
                request=httpx.Request("POST", url))
        raise AssertionError(f"unexpected POST {url}")

    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(httpx, "post", _post)


def _exchange(client, key: str):
    return client.post("/v1/session/login", json={"api_key": key})


class TestSessionLogin:
    def test_member_minted_key_mints_member_session_no_escalation(
            self, client, fake, monkeypatch):
        """A member-minted key (created_by = member UUID) → 200 with
        session.user.id == the key's creator — no escalation."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_MEMBER)
        _patch_gotrue(monkeypatch, session_user_id=_MEMBER)
        r = _exchange(client, key)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["access_token"] == "at"
        assert body["user"]["id"] == _MEMBER

    def test_dashboard_minted_key_succeeds(self, client, fake, monkeypatch):
        """A dashboard-minted key (created_by = session user UUID after the
        create_api_key fix) → 200, session for the creator."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)
        _patch_gotrue(monkeypatch)
        r = _exchange(client, key)
        assert r.status_code == 200, r.text
        assert r.json()["user"]["id"] == _OWNER

    def test_verify_response_without_expires_at_gets_injected(self, client, fake, monkeypatch):
        """#1511: real GoTrue /verify returns no expires_at (only expires_in) —
        the server must inject it (epoch seconds) so the client's storeSession
        strict-validity check accepts the cookie session. Mock-parity pin."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)

        def _get(url, **kwargs):
            return httpx.Response(200, json={"id": _OWNER, "email": "owner@example.com"},
                                  request=httpx.Request("GET", url))

        def _post(url, **kwargs):
            if url.endswith("/auth/v1/admin/generate_link"):
                return httpx.Response(200, json={"hashed_token": "ht-1"},
                                      request=httpx.Request("POST", url))
            if url.endswith("/auth/v1/verify"):
                # NO expires_at — the real GoTrue AccessTokenResponse shape.
                return httpx.Response(200, json={
                    "access_token": "at", "refresh_token": "rt",
                    "expires_in": 3600, "token_type": "bearer",
                    "user": {"id": _OWNER, "email": "owner@example.com"}},
                    request=httpx.Request("POST", url))
            raise AssertionError(f"unexpected POST {url}")

        monkeypatch.setattr(httpx, "get", _get)
        monkeypatch.setattr(httpx, "post", _post)
        r = _exchange(client, key)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["expires_in"] == 3600
        assert body.get("expires_at")
        now = int(time.time())
        assert abs(body["expires_at"] - (now + 3600)) < 30

    def test_invalid_key_401(self, client, fake):
        r = _exchange(client, "tt_does-not-exist")
        assert r.status_code == 401

    def test_suspended_team_403(self, client, fake):
        _seed_team(fake, team_extra={"suspended_at": "2026-01-01"})
        key = _mint_key(fake)
        r = _exchange(client, key)
        assert r.status_code == 403

    def test_dashboard_key_login_disabled_403(self, client, fake, monkeypatch):
        _seed_team(fake)
        key = _mint_key(fake)
        # Force the flag off on the resolved team (resolve_api_key reads
        # dashboard_key_login from the teams row — seed it off).
        monkeypatch.setattr(sc, "get_control_plane", lambda: FakeControlPlane(
            tables={"organizations": [{"id": "t1", "name": "T", "tier": "free", "max_users": 5,
                               "max_graphs": 5, "graph_size_cap": 10000, "ops_allowance": 1000,
                               "email": "x@y.com", "dashboard_key_login": False}],
                    "org_memberships": [{"org_id": "t1", "user_id": _OWNER,
                                          "role": "owner", "status": "active"}],
                    "api_keys": [{"id": "k1", "org_id": "t1", "lookup_hash": lookup_hash(key),
                                  "created_by": _OWNER, "enabled": True,
                                  "revoked_at": None, "expires_at": None}]}))
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "dashboard_login_disabled"

    def test_api_created_by_key_403_key_not_user_minted(self, client, fake):
        _seed_team(fake)
        key = _mint_key(fake, created_by="api")
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_null_created_by_key_403_key_not_user_minted(self, client, fake):
        _seed_team(fake)
        key = _mint_key(fake, created_by=None)
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_identity_key_on_anon_team_403_anon_team_no_owner(self, client, fake):
        fake.seed("organizations", [{"id": "t-anon", "name": "T", "tier": "free",
                             "max_users": 5, "max_graphs": 5, "graph_size_cap": 10000,
                             "ops_allowance": 1000, "email": None}])
        fake.seed("org_memberships", [{"org_id": "t-anon", "identity": "anon-abc",
                                        "role": "owner", "status": "active"}])
        key = _mint_key(fake, org_id="t-anon", created_by="anon-abc")
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "ANON_TEAM_NO_OWNER"

    def test_identity_key_on_claimed_team_403_key_not_user_minted(self, client, fake):
        _seed_team(fake)
        key = _mint_key(fake, created_by="reg-xyz")
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_uuid_creator_non_member_on_anon_team_403_key_not_user_minted(
            self, client, fake):
        """Pinned order (VGATE P3): the claim funnel is for IDENTITY-shaped
        creators ONLY — a UUID creator who is no longer an active member (a
        team that lost its claimed owner) is KEY_NOT_USER_MINTED, never
        ANON_TEAM_NO_OWNER."""
        fake.seed("organizations", [{"id": "t-anon2", "name": "T", "tier": "free",
                             "max_users": 5, "max_graphs": 5, "graph_size_cap": 10000,
                             "ops_allowance": 1000, "email": None}])
        fake.seed("org_memberships", [{"org_id": "t-anon2", "identity": "anon-xyz",
                                        "role": "owner", "status": "active"}])
        key = _mint_key(fake, org_id="t-anon2", created_by=_MEMBER)  # UUID, not a member
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_removed_creator_403_key_not_user_minted(self, client, fake):
        _seed_team(fake, user_ids=[_OWNER])  # member NOT on the team
        key = _mint_key(fake, created_by=_MEMBER)
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_scoped_owner_class_key_403_key_not_user_minted(self, client, fake):
        """#17314: a scoped tk_ key (deleg NULL, scopes non-empty) must not be
        exchanged for its owner's session even when dashboard_key_login=true."""
        _seed_team(fake)
        key = _mint_key(fake, prefix="tk_", delegation_depth=None,
                        graph_id=None, scopes=["graphs:read"])
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_graph_bound_owner_class_key_403_key_not_user_minted(self, client, fake):
        """#17314: a graph-bound key bound by real g_<hex> id must not be
        exchanged for its owner's session."""
        _seed_team(fake)
        key = _mint_key(fake, prefix="tk_", delegation_depth=None,
                        graph_id="g_default0000001",
                        scopes=["graphs:read"])
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_graph_bound_unscoped_key_403_key_not_user_minted(self, client, fake):
        """#17314: graph_id alone (even with empty scopes) disqualifies key
        login — only an unscoped, unbound legacy credential is eligible."""
        _seed_team(fake)
        key = _mint_key(fake, prefix="tk_", delegation_depth=None,
                        graph_id="g_default0000001", scopes=[])
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_c1_tenancy_read_degrade_403_key_not_user_minted(
            self, client, fake, monkeypatch):
        """#17314: a pre-C1 additive-read degrade leaves tenancy defaults
        looking legacy; login must fail closed instead of exchanging it."""
        drift = FakeControlPlane(
            {"organizations": [], "api_keys": [],
             "org_memberships": [], "invitations": []},
            missing_columns={"api_keys": {
                "graph_id", "scopes", "delegation_depth",
                "created_by_key_id"}},
        )
        _seed_team(drift)
        key = _mint_key(drift)
        monkeypatch.setattr(sc, "get_control_plane", lambda: drift)
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_non_dict_json_body_401_not_500(self, client, fake, monkeypatch):
        """Security review r2 (P3): a non-dict JSON body ([1,2,3], "abc")
        must not raise AttributeError → 500 before the rate-limit check."""
        r = client.post("/v1/session/login", json=[1, 2, 3])
        assert r.status_code == 401, r.text  # invalid key path (no crash)
        r2 = client.post("/v1/session/login", content='"abc"',
                         headers={"Content-Type": "application/json"})
        assert r2.status_code == 401, r2.text
        r3 = client.post("/v1/session/login", json={"api_key": 12345})
        assert r3.status_code == 401, r3.text  # non-string key value (P2-1)

    def test_gotrue_transport_error_502(self, client, fake, monkeypatch):
        """Code-review P1: an httpx transport exception from the GoTrue admin
        calls must map to 502 "Auth service unavailable", never a raw 500
        (the client would otherwise show the misleading "Invalid API key")."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)

        def _boom(*a, **kw):
            raise httpx.ConnectError("boom")

        monkeypatch.setattr(httpx, "get", _boom)
        monkeypatch.setattr(httpx, "post", _boom)
        r = _exchange(client, key)
        assert r.status_code == 502, r.text
        assert "unavailable" in r.json()["detail"]

    def test_mint_session_identity_backstop_403(self, client, fake, monkeypatch):
        """Security review: a GoTrue /verify session for a DIFFERENT user.id
        than the mint target must be rejected (KEY_NOT_USER_MINTED) — never
        stored in the parent-domain cookie."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)

        def _get(url, **kwargs):
            return httpx.Response(200, json={"id": _OWNER, "email": "owner@example.com"},
                                  request=httpx.Request("GET", url))

        def _post(url, **kwargs):
            if url.endswith("/auth/v1/admin/generate_link"):
                return httpx.Response(200, json={"hashed_token": "ht-1"},
                                      request=httpx.Request("POST", url))
            if url.endswith("/auth/v1/verify"):
                # WRONG user — a GoTrue anomaly must not mint the wrong session.
                return httpx.Response(200, json={
                    "access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                    "expires_at": 9999999999, "token_type": "bearer",
                    "user": {"id": "some-other-user", "email": "other@example.com"}},
                    request=httpx.Request("POST", url))
            raise AssertionError(f"unexpected POST {url}")

        monkeypatch.setattr(httpx, "get", _get)
        monkeypatch.setattr(httpx, "post", _post)
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_creator_account_missing_403(self, client, fake, monkeypatch):
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)
        monkeypatch.setattr(httpx, "get",
                            lambda url, **kw: httpx.Response(
                                404, json={"msg": "Not found"},
                                request=httpx.Request("GET", url)))
        r = _exchange(client, key)
        assert r.status_code == 403
        assert r.json()["detail"]["error_code"] == "ACCOUNT_MISSING"

    def test_rate_limited_429(self, client, fake, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)  # limiter ON
        _seed_team(fake)
        key = _mint_key(fake)
        _patch_gotrue(monkeypatch)
        # 5/hr/IP → 6th attempt 429.
        for _ in range(5):
            r = _exchange(client, key)
            assert r.status_code == 200, r.text
        r = _exchange(client, key)
        assert r.status_code == 429

    def test_toctou_no_session_returned(self, client, fake, monkeypatch):
        """Owner deleted between GET and mint (TOCTOU): the post-verify
        membership backstop rejects — no session returned."""
        _seed_team(fake)
        key = _mint_key(fake, created_by=_OWNER)
        _patch_gotrue(monkeypatch)
        # Post-verify backstop: remove the membership from the fake so the
        # sanity check fails. Simulated by patching membership_for_user_org
        # to return None for the mint-target after the mint.
        real = sc.membership_for_user_org
        calls = {"n": 0}

        def _flaky(cp, user_id, org_id):
            calls["n"] += 1
            if calls["n"] > 1:  # pre-mint check passes; post-verify check fails
                return None
            return real(cp, user_id, org_id)

        monkeypatch.setattr(sc, "membership_for_user_org", _flaky)
        r = _exchange(client, key)
        assert r.status_code == 403


class TestCreateApiKeySessionAttribution:
    def test_session_authed_mint_records_user_uuid(self, client, fake, monkeypatch):
        """#1511: a SESSION-authed POST /v1/team/keys records the session
        user's UUID as created_by (so dashboard-minted keys can drive the
        exchange); the override/key-auth path keeps "api" (covered by
        test_writer_inventory.py:192)."""
        _seed_team(fake, user_ids=[_OWNER])

        async def _fake_verify(request):
            return {"user_id": _OWNER, "email": "owner@example.com",
                    "app_metadata": {"providers": ["github"]}}

        from tortoise import session_auth
        monkeypatch.setattr(session_auth, "verify_session_jwt", _fake_verify)
        r = client.post("/v1/team/keys", headers={"Authorization": "Bearer eyJ.session"})
        assert r.status_code == 200, r.text
        rows = [row for row in fake.tables["api_keys"]
                if row.get("created_via") == "provisioned"]
        assert rows, "no api_keys row written"
        assert rows[0]["created_by"] == _OWNER, \
            f"session mint must record the user UUID, got {rows[0]['created_by']!r}"


class TestMintPathOutage503:
    """#1719 Task 4: a control-plane failure on the mint-path reads must
    degrade to 503 control_plane_unavailable — never the global-handler 500
    body the client rendered as 'Invalid API key.'."""

    def test_mint_path_membership_outage_503(self, client, fake, monkeypatch):
        """membership_for_user_org raises (outage/schema-cache) on the
        mint path → 503 with the error_code, not a raw 500."""
        _seed_team(fake, created_by=_OWNER)
        key = _mint_key(fake, created_by=_OWNER)

        def _boom(cp, user_id, org_id):
            raise RuntimeError("Supabase control-plane query failed "
                               "(org_memberships): HTTP 400")

        monkeypatch.setattr(sc, "membership_for_user_org", _boom)
        r = _exchange(client, key)
        assert r.status_code == 503, r.text
        body = r.json()
        assert body.get("detail", {}).get("error_code") == "control_plane_unavailable"
        assert "temporarily unavailable" in body["detail"]["message"].lower()

    def test_mint_path_is_anon_team_outage_503(self, client, fake, monkeypatch):
        """is_anon_org raises on the anon branch → 503, never a 500."""
        _seed_team(fake, created_by="anon-abc-identity")  # identity creator
        key = _mint_key(fake, created_by="anon-abc-identity")

        def _boom(cp, org_id):
            raise RuntimeError("Supabase control-plane query failed "
                               "(org_memberships): HTTP 500")

        monkeypatch.setattr(sc, "is_anon_org", _boom)
        r = _exchange(client, key)
        assert r.status_code == 503, r.text
        assert r.json().get("detail", {}).get("error_code") == "control_plane_unavailable"


class TestResolveLegOutage503:
    """#1737: the resolve-leg (api_keys read) shares the control-plane
    outage class — a RuntimeError escaping the resolve must degrade to 503
    control_plane_unavailable, never the raw 500 "Auth error" (the mint-path
    map landed in #1719; this closes the resolve-leg gap on the SAME
    endpoint, which previously 500'd depending on which query failed first).
    """

    def test_resolve_leg_outage_503(self, client, fake, monkeypatch):
        """The REAL failure class: resolve_api_key (inside the shared
        _get_current_team_supabase) raises RuntimeError on a control-plane
        outage; the function converts it to HTTPException(500, 'Auth error')
        internally, and the call-site map must turn that into 503
        control_plane_unavailable — not the raw 500 'Auth error'."""
        _seed_team(fake, created_by=_OWNER)
        key = _mint_key(fake, created_by=_OWNER)

        # Patch the inner resolve seam (what _get_current_team_supabase
        # calls) so the REAL conversion path (RuntimeError → 500
        # "Auth error") is exercised, then the call-site 500→503 map fires.
        def _boom_resolve(cp, token):
            raise RuntimeError("Supabase control-plane query failed "
                               "(api_keys): HTTP 400")

        monkeypatch.setattr(sc, "resolve_api_key", _boom_resolve)
        r = _exchange(client, key)
        assert r.status_code == 503, r.text
        body = r.json()
        assert body.get("detail", {}).get("error_code") == "control_plane_unavailable"
        body = r.json()
        assert body.get("detail", {}).get("error_code") == "control_plane_unavailable"
        assert "temporarily unavailable" in body["detail"]["message"].lower()


class TestRateLimitChargePoints:
    """#1719 Task 5: server faults must not consume the 5/hr login bucket —
    charge only on terminal 200/401/403 (server decisions), never on 5xx."""

    def _limiter_on(self, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)

    def test_503_does_not_consume_bucket(self, client, fake, monkeypatch):
        """A mint-path 503 must NOT burn a bucket slot — a valid login
        still succeeds after it."""
        self._limiter_on(monkeypatch)
        _seed_team(fake, created_by=_OWNER)
        key = _mint_key(fake, created_by=_OWNER)
        orig = sc.membership_for_user_org

        def _boom(cp, user_id, org_id):
            raise RuntimeError("Supabase control-plane query failed "
                               "(org_memberships): HTTP 400")

        monkeypatch.setattr(sc, "membership_for_user_org", _boom)
        r = _exchange(client, key)
        assert r.status_code == 503, r.text  # bucket NOT charged

        # Narrow undo: restore ONLY the _boom patch (not the _env fixture's
        # control-plane/GoTrue patches).
        monkeypatch.setattr(sc, "membership_for_user_org", orig)
        _patch_gotrue(monkeypatch)
        r = _exchange(client, key)
        assert r.status_code == 200, r.text

    def test_invalid_key_401_consumes_bucket(self, client, fake, monkeypatch):
        """Junk-key 401s charge — brute-force protection preserved:
        5× 401 → 6th attempt (even valid) 429."""
        self._limiter_on(monkeypatch)
        _seed_team(fake, created_by=_OWNER)
        key = _mint_key(fake, created_by=_OWNER)
        for _ in range(5):
            r = _exchange(client, "tt_does-not-exist")
            assert r.status_code == 401, r.text
        r = _exchange(client, key)
        assert r.status_code == 429

    def test_ipv6_64_rotation_shares_one_login_bucket(self, client, fake,
                                                     monkeypatch):
        """#5490: rotating the source address INSIDE one delegated /64 must
        not mint a fresh 5/hr budget. This also pins CHECK/CHARGE symmetry —
        a charge keyed on the raw address while the check keyed on the /64
        would charge a bucket the check never read and silently fail OPEN."""
        self._limiter_on(monkeypatch)
        monkeypatch.setenv("TORTOISE_TRUST_FLY_CLIENT_IP", "1")
        _seed_team(fake, created_by=_OWNER)
        key = _mint_key(fake, created_by=_OWNER)

        def _post(fly_ip, api_key="tt_does-not-exist"):
            return client.post("/v1/session/login",
                               headers={"Fly-Client-IP": fly_ip},
                               json={"api_key": api_key})

        # 5 invalid-key 401s from 5 DIFFERENT addresses inside ONE /64 …
        for i in range(5):
            r = _post(f"2001:db8:aaaa:1::{i + 1}")
            assert r.status_code == 401, r.text
        # … exhaust ONE bucket: the 6th (a VALID key) is 429, not 200.
        r = _post("2001:db8:aaaa:1::99", key)
        assert r.status_code == 429, r.text
        assert set(ha_mod._SESSION_BUCKETS) == {"2001:db8:aaaa:1::/64"}, \
            set(ha_mod._SESSION_BUCKETS)

        # A different /64 keeps its own budget — the aggregation did not
        # collapse unrelated clients (the deliberate shared-/64 tradeoff).
        _patch_gotrue(monkeypatch)
        r = _post("2001:db8:aaaa:2::1", key)
        assert r.status_code == 200, r.text

    def test_legacy_key_403_does_not_bypass_bucket(self, client, fake, monkeypatch):
        """403s (server decisions — ANON_TEAM_NO_OWNER / KEY_NOT_USER_MINTED)
        charge: 5× 403 → 6th attempt 429. A leaked legacy key can't be
        enumerated beyond 5/hr."""
        self._limiter_on(monkeypatch)
        _seed_team(fake, created_by="anon-abc-identity")
        key = _mint_key(fake, created_by="anon-abc-identity")
        for _ in range(5):
            r = _exchange(client, key)
            assert r.status_code == 403, r.text  # claim funnel, no 500
        r = _exchange(client, key)
        assert r.status_code == 429

    def test_concurrent_charges_cannot_exceed_burst_bound(self, client, fake, monkeypatch):
        """#1738: the deferred check and the terminal charge are SEPARATE
        lock acquisitions — N concurrent 401s can each pass the check, then
        all charge, bursting the bucket to limit+concurrency. _charge_ip_bucket
        re-checks len(bucket) >= limit under the lock and DROPS over-limit
        charges, preserving the 5/hr boundary."""
        self._limiter_on(monkeypatch)
        from tortoise import hosted_api as ha
        ip = "203.0.113.9"
        # Seed the window AT the limit — as if 5 earlier 401s had charged.
        ha._SESSION_BUCKETS[ip] = [time.time()] * ha._SESSION_LOGIN_LIMIT
        # A burst of concurrent terminal-outcome charges must not inflate
        # the bucket past the limit (each sees the full window under the lock).
        import asyncio
        async def _burst():
            await asyncio.gather(*[
                ha._charge_ip_bucket(
                    ha._SESSION_BUCKETS, ha._SESSION_LOGIN_LOCK, ip,
                    limit=ha._SESSION_LOGIN_LIMIT,
                    window_s=ha._SESSION_LOGIN_WINDOW_S)
                for _ in range(8)
            ])
        loop = asyncio.get_event_loop_policy().new_event_loop()
        try:
            loop.run_until_complete(_burst())
        finally:
            loop.close()
        assert len(ha._SESSION_BUCKETS[ip]) == ha._SESSION_LOGIN_LIMIT

    def test_charge_below_limit_still_appends(self, client, fake, monkeypatch):
        """#1738: the burst bound only drops OVER-limit charges — a charge
        into a window with room still appends (the deferred-charge contract)."""
        self._limiter_on(monkeypatch)
        from tortoise import hosted_api as ha
        ip = "203.0.113.10"
        ha._SESSION_BUCKETS[ip] = []
        import asyncio
        loop = asyncio.get_event_loop_policy().new_event_loop()
        try:
            loop.run_until_complete(
                ha._charge_ip_bucket(
                    ha._SESSION_BUCKETS, ha._SESSION_LOGIN_LOCK, ip,
                    limit=ha._SESSION_LOGIN_LIMIT,
                    window_s=ha._SESSION_LOGIN_WINDOW_S))
        finally:
            loop.close()
        assert len(ha._SESSION_BUCKETS[ip]) == 1


class TestChargeBucketResilience:
    """#1719 code-review P2: _charge_ip_bucket must never raise — a charge
    is telemetry, and a KeyError on a pruned bucket would replace a
    terminal 401/403/200 with a 500."""

    def test_charge_after_prune_does_not_raise(self, client, fake, monkeypatch):
        self._limiter_on(monkeypatch)
        from tortoise import hosted_api as ha
        # Simulate the deferred-check-then-charge race: the bucket existed at
        # check time, then a concurrent reclaim deleted it before the charge.
        # The charge must recreate it — `_bucket_route` returns a fresh list
        # (no setdefault, no indexing) — not KeyError.
        ip = "203.0.113.7"
        ha._SESSION_BUCKETS[ip] = []  # a tracked (present-but-empty) bucket
        del ha._SESSION_BUCKETS[ip]   # concurrent reclaim removed it
        # The charge must not raise (it recreates the bucket).
        import asyncio
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            ha._charge_ip_bucket(ha._SESSION_BUCKETS, ha._SESSION_LOGIN_LOCK,
                                 ip, limit=ha._SESSION_LOGIN_LIMIT,
                                 window_s=ha._SESSION_LOGIN_WINDOW_S))
        assert ha._SESSION_BUCKETS[ip], "bucket must be recreated and charged"

    def _limiter_on(self, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)


class TestAsymmetricKeyLoginRefusal:
    """#17316: asymmetric read-scope credentials are never session-exchangeable."""

    def test_selected_read_scope_key_403(self, client, fake):
        _seed_team(fake)
        key = _mint_key(fake, prefix="tk_", delegation_depth=None,
                        graph_id="g_primary", scopes=["graphs:read"],
                        read_scope_mode="selected", read_graph_ids=[])
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"

    def test_all_read_scope_key_403(self, client, fake):
        _seed_team(fake)
        key = _mint_key(fake, prefix="tk_", delegation_depth=None,
                        read_scope_mode="all", read_graph_ids=[])
        r = _exchange(client, key)
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["error_code"] == "KEY_NOT_USER_MINTED"
