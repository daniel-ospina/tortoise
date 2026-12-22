"""#7677/#16821 — idempotent create replay is keyed to the caller's own org,
never to a global name collision.

``WaitBoundMiddleware`` abandons but never cancels the handler
(``_track_wait_bound_request``), so an abandoned ``POST /v1/organizations``
can still commit the org row + owner membership. The client's retry with the
same name must return THAT org to the same owner.

Since #16821 display names are non-unique across tenants, so a same-named org
owned by someone else is not a collision and not a 409: the caller proceeds to
the one-free-org allowance and creates their own org (200 under the cap, 402
structured ``one_free_org_limit`` when they already own a free org).

Coverage: same-owner replay returns 200 without minting a second org; another
tenant's same name, a non-owner or removed membership, a soft-deleted org, and
a ``pending_payment`` org are NOT a replay (they proceed to the allowance gate,
never a 409 saying the name is taken).
"""
from __future__ import annotations

import asyncio
import os
import tempfile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.fake_control_plane import FakeControlPlane
from tests.test_supabase_control import FREE_TEAM, _membership_row
from tortoise.hosted_api import app, get_current_user

_USER1 = "9f2c1a40-0000-4a00-8000-000000000001"
_USER2 = "9f2c1a40-0000-4a00-8000-000000000002"


# ── Supabase lane — direct, no graph work (cases stop at the gate) ──────────


@pytest.fixture
def fake(monkeypatch) -> FakeControlPlane:
    import tortoise.supabase_control as sc
    fake = FakeControlPlane(
        {"organizations": [], "org_memberships": [], "api_keys": []})
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    return fake


def _seed_owned_org(fake, org_id: str, name: str, owner: str = _USER1, *,
                    role: str = "owner", status: str = "active",
                    subscription_status=None, deleted_at=None,
                    created_at: str | None = None) -> None:
    row = dict(FREE_TEAM, id=org_id, name=name, graph_name=f"org_{org_id}")
    if subscription_status is not None:
        row["subscription_status"] = subscription_status
    if deleted_at is not None:
        row["deleted_at"] = deleted_at
    fake.seed("organizations", [row])
    mem = _membership_row(user_id=owner, org_id=org_id, role=role,
                          status=status)
    if created_at is not None:
        mem["created_at"] = created_at
    fake.seed("org_memberships", [mem])


def _create_supabase(fake, name: str, user_id: str = _USER1):
    """Drive the Supabase create-org lane the way the route does."""
    from tortoise.hosted_api import _create_org_supabase_lane
    return asyncio.run(
        _create_org_supabase_lane(fake, name, {"user_id": user_id}))


class TestSupabaseLaneIdempotentRetry:
    def test_retry_by_the_owner_returns_the_existing_org(self, fake):
        _seed_owned_org(fake, "t-dup", "Acme")
        out = _create_supabase(fake, "Acme")
        assert out["org_id"] == "t-dup"
        assert out["graph_name"] == "org_t-dup"
        assert out["tier"] == "free"
        assert out["name"] == "Acme"
        assert len(fake.query("organizations")) == 1

    def test_two_owned_orgs_same_name_choose_the_earliest_deterministically(
            self, fake):
        _seed_owned_org(fake, "t-late", "Acme", created_at="2026-02-01T00:00:00Z")
        _seed_owned_org(fake, "t-early", "Acme", created_at="2026-01-01T00:00:00Z")
        out = _create_supabase(fake, "Acme")
        assert out["org_id"] == "t-early"

    def test_another_tenants_same_name_is_not_a_replay(self, fake):
        """A name held by ANOTHER user is not taken — #16821 allows duplicates."""
        _seed_owned_org(fake, "t-other", "Acme", owner=_USER2)
        out = _create_supabase(fake, "Acme", user_id=_USER1)
        assert out["org_id"] not in ("t-other",)
        assert out["name"] == "Acme"
        assert len(fake.query("organizations")) == 2

    def test_another_tenants_same_name_with_caller_at_free_cap_is_402(self, fake):
        """No replay, then the allowance gate answers the structured 402."""
        _seed_owned_org(fake, "t-other", "Acme", owner=_USER2)
        _seed_owned_org(fake, "t-mine", "Other")
        with pytest.raises(HTTPException) as exc:
            _create_supabase(fake, "Acme", user_id=_USER1)
        assert exc.value.status_code == 402
        assert exc.value.detail["code"] == "one_free_org_limit"
        assert exc.value.detail["org_id"] == "t-mine"

    @pytest.mark.parametrize(
        ("role", "status"),
        [("member", "active"), ("owner", "removed")],
    )
    def test_non_owner_or_removed_membership_is_not_a_replay(
            self, fake, role, status):
        """Being a member (or having been removed) conveys no ownership."""
        _seed_owned_org(fake, "t-other", "Acme", owner=_USER2)
        fake.seed("org_memberships", [
            _membership_row(user_id=_USER1, org_id="t-other", role=role,
                            status=status)])
        out = _create_supabase(fake, "Acme", user_id=_USER1)
        assert out["org_id"] != "t-other"
        assert out["name"] == "Acme"
        assert len(fake.query("organizations")) == 2

    def test_soft_deleted_same_name_is_not_a_replay(self, fake):
        """A soft-deleted org is not the org the create lane produced; it still
        sits in the caller's owned-free count, so the allowance gate answers."""
        _seed_owned_org(fake, "t-gone", "Acme", owner=_USER1,
                        deleted_at="2026-01-01T00:00:00+00:00")
        with pytest.raises(HTTPException) as exc:
            _create_supabase(fake, "Acme")
        assert exc.value.status_code == 402
        assert exc.value.detail["code"] == "one_free_org_limit"
        assert len(fake.query("organizations")) == 1

    def test_pending_payment_same_name_is_not_a_replay_and_creates_fresh(self, fake):
        """A pending_payment org is not real and does not consume the allowance."""
        _seed_owned_org(fake, "t-pending", "Acme", owner=_USER1,
                        subscription_status="pending_payment")
        out = _create_supabase(fake, "Acme")
        assert out["org_id"] != "t-pending"
        assert out["name"] == "Acme"
        assert len(fake.query("organizations")) == 2

    def test_valid_name_with_no_existing_org_still_creates(self, fake):
        out = _create_supabase(fake, "Acme")
        assert out["name"] == "Acme"
        assert len(fake.query("organizations")) == 1

    def test_rate_limited_retry_still_429_before_the_replay(self, fake):
        from datetime import UTC, datetime, timedelta
        _seed_owned_org(fake, "t-dup", "Acme")
        since = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        for i in range(3):
            fake.seed("org_memberships", [
                _membership_row(user_id=_USER1, org_id=f"team-{i}",
                                role="owner", created_at=since)])
        with pytest.raises(HTTPException) as exc:
            _create_supabase(fake, "Acme")
        assert exc.value.status_code == 429


# ── Supabase lane — through the real route (the sequence that 504s) ─────────


@pytest.fixture
def supabase_fake(monkeypatch) -> FakeControlPlane:
    import tortoise.supabase_control as sc
    fake = FakeControlPlane(
        {"organizations": [], "org_memberships": [], "api_keys": []})
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    return fake


def _close_keepalive_anchors(module) -> None:
    for ns in list(module._FALLBACK_KEEPALIVE):
        anchor = module._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            try:  # noqa: SIM105
                anchor.close()
            except Exception:
                pass


@pytest.fixture
def supabase_client(monkeypatch, supabase_fake):
    import tortoise.hosted_api as ha_mod
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "retry7677.db")
        _orig = ha_mod.TortoiseSDK.__init__
        ha_mod._FALLBACK_KEEPALIVE.clear()

        def _patched(self, db_path_arg=None, *, namespace=None, **kwargs):
            _orig(self, db_path, namespace=namespace)

        ha_mod.TortoiseSDK.__init__ = _patched
        os.environ["TORTOISE_DB_PATH"] = db_path
        try:
            with TestClient(app) as tc:
                app.dependency_overrides[get_current_user] = lambda: {
                    "user_id": _USER1, "email": "owner@example.com"}
                yield tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            ha_mod.TortoiseSDK.__init__ = _orig
            _close_keepalive_anchors(ha_mod)
            app.dependency_overrides.clear()


class TestSupabaseRouteRetry:
    def test_first_create_commits_and_the_retry_reaches_the_same_org(
            self, supabase_client, supabase_fake):
        r1 = supabase_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        org_id = r1.json()["org_id"]

        r2 = supabase_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] == org_id
        assert len(supabase_fake.query("organizations")) == 1

    def test_another_user_can_create_their_own_org_with_the_same_name(
            self, supabase_client, supabase_fake):
        r1 = supabase_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text

        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER2, "email": "other@example.com"}
        r2 = supabase_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] != r1.json()["org_id"]
        assert len(supabase_fake.query("organizations")) == 2


# ── Registry (selfhost) lane — the identical shape ─────────────────────────


@pytest.fixture
def registry_client(monkeypatch):
    """TestClient in REGISTRY mode on a temp embedded DB (mirrors
    tests/test_free_team_entitlement.py)."""
    import tortoise.hosted_api as ha_mod
    for var in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY",
                "SUPABASE_SERVICE_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "registry-7677.db")
        _orig = ha_mod.TortoiseSDK.__init__
        ha_mod._FALLBACK_KEEPALIVE.clear()

        def _patched(self, db_path_arg=None, *, namespace=None, **kwargs):
            _orig(self, db_path, namespace=namespace)

        ha_mod.TortoiseSDK.__init__ = _patched
        os.environ["TORTOISE_DB_PATH"] = db_path
        try:
            with TestClient(app) as tc:
                app.dependency_overrides[get_current_user] = lambda: {
                    "user_id": _USER1, "email": "owner@example.com"}
                yield tc
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            ha_mod.TortoiseSDK.__init__ = _orig
            _close_keepalive_anchors(ha_mod)
            app.dependency_overrides.clear()


def _registry():
    from tortoise.hosted_api import _make_sdk
    return _make_sdk(namespace="registry")._get_registry()


def _as_user(tc, user_id: str, email: str) -> None:
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": user_id, "email": email}


class TestRegistryLaneIdempotentRetry:
    def test_retry_by_the_owner_returns_the_existing_org(self, registry_client):
        r1 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        org_id = r1.json()["org_id"]

        r2 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] == org_id
        rows = _registry().query(
            "MATCH (t:Team {name:$n}) RETURN count(t)",
            params={"n": "Acme"}).result_set
        assert rows[0][0] == 1

    def test_different_owner_can_create_same_named_org(self, registry_client):
        r1 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        _as_user(registry_client, _USER2, "other@example.com")
        r2 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] != r1.json()["org_id"]
        rows = _registry().query(
            "MATCH (t:Team {name:$n}) RETURN count(t)",
            params={"n": "Acme"}).result_set
        assert rows[0][0] == 2

    def test_active_non_owner_member_is_not_a_replay(self, registry_client):
        r1 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        org_id = r1.json()["org_id"]
        _registry().query(
            "MATCH (t:Team {id:$i}) "
            "CREATE (m:Membership {id:'m-x', user_id:$u, org_id:$i, "
            "role:'member', status:'active'})",
            params={"i": org_id, "u": _USER2})
        _as_user(registry_client, _USER2, "other@example.com")
        r2 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] != org_id

    def test_non_active_owner_membership_is_not_a_replay(self, registry_client):
        r1 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        org_id = r1.json()["org_id"]
        _registry().query(
            "MATCH (m:Membership {org_id:$i, user_id:$u, role:'owner'}) "
            "SET m.status = 'removed'",
            params={"i": org_id, "u": _USER1})
        r2 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["org_id"] != org_id

    def test_soft_deleted_org_is_not_a_replay(self, registry_client):
        """The replay requires a LIVE org; the deleted org still sits in the
        caller's owned-free count, so the entitlement gate answers."""
        r1 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r1.status_code == 200, r1.text
        org_id = r1.json()["org_id"]
        _registry().query(
            "MATCH (t:Team {id:$i}) SET t.deleted_at = $now",
            params={"i": org_id, "now": "2026-01-01T00:00:00+00:00"})
        r2 = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r2.status_code == 402, r2.text
        assert r2.json()["detail"]["code"] == "one_free_org_limit"
        assert r2.json()["detail"]["org_id"] == org_id

    def test_two_teams_with_the_same_name_resolves_the_callers_own(self, registry_client):
        """Two tenants may share a display name; the replay is the caller's own
        owned org, never the other tenant's same-named Team."""
        reg = _registry()
        reg.query(
            "CREATE (t:Team {id:'dup-a', name:'Acme', "
            "graph_name:'org_dup_a', tier:'free'})")
        reg.query(
            "CREATE (t:Team {id:'dup-b', name:'Acme', "
            "graph_name:'org_dup_b', tier:'free'})")
        reg.query(
            "MATCH (t:Team {id:'dup-a'}) "
            "CREATE (m:Membership {id:'m-a', user_id:$u, org_id:'dup-a', "
            "role:'owner', status:'active'})",
            params={"u": _USER1})
        r = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r.status_code == 200, r.text
        assert r.json()["org_id"] == "dup-a"

    def test_pending_payment_org_is_not_a_replay_and_creates_fresh(
            self, registry_client):
        reg = _registry()
        reg.query(
            "CREATE (t:Team {id:'pp-1', name:'Acme', "
            "graph_name:'org_pp_1', tier:'free', "
            "subscription_status:'pending_payment'})")
        reg.query(
            "MATCH (t:Team {id:'pp-1'}) "
            "CREATE (m:Membership {id:'m-pp', user_id:$u, org_id:'pp-1', "
            "role:'owner', status:'active'})",
            params={"u": _USER1})
        r = registry_client.post("/v1/organizations", json={"name": "Acme"})
        assert r.status_code == 200, r.text
        assert r.json()["org_id"] != "pp-1"
        rows = _registry().query(
            "MATCH (t:Team {name:'Acme'}) RETURN count(t)").result_set
        assert rows[0][0] == 2


class TestReplayRidesTheOrgPool:
    """#7677 P1: the replay's control-plane read must ride `org`, not `auth`.

    ``tests/test_org_create_pool_7678.py::test_create_org_supabase_lane_routes_every_call_to_the_org_pool``
    pins the same invariant; this test also exercises the replay leg and fails
    if any call on it is offloaded to the shared ``auth`` pool.
    """

    def test_every_call_on_the_replay_leg_rides_the_org_pool(self, fake, monkeypatch):
        import tortoise.hosted_api as ha

        _seed_owned_org(fake, "org-existing", "Acme")

        seen: list[tuple[str, str]] = []
        real_offload = ha._cp_offload

        async def _record(fn, *, op, pool="auth", **kwargs):
            seen.append((op, pool))
            return await real_offload(fn, op=op, pool=pool, **kwargs)

        monkeypatch.setattr(ha, "_cp_offload", _record)

        out = _create_supabase(fake, "Acme")

        assert out["org_id"] == "org-existing", out
        assert "owned_org_replay_by_name" in [op for op, _pool in seen], seen
        assert all(pool == "org" for _op, pool in seen), seen
