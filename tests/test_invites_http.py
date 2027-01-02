"""HTTP-layer tests for invites + RBAC — E3/E4/E8 (#748).

Issue #748 (P1): test_invites.py covers SDK primitives only; the actual
endpoints (/v1/invites, /v1/invites/accept, /v1/organizations/{id}/members
GET/DELETE/PATCH) were untested. Revenue gates (402/409) and the member-role
invite path (#743) could ship broken with green CI.

Covers, on the registry (selfhost) path:
- 402 free/solo-tier gate (invites require the Builder or Team tier, #1875)
- 402 pro capacity gate (active members + pending invitations < 2, #1875)
- 409 duplicate pending invitation
- 422 validation (email, role)
- 403 non-owner/admin invite + member RBAC denial on all member endpoints
- token returned once (hash-only at rest) + single-use accept
- 403 email-mismatch on accept
- 409 already-a-member, 409 owner removal / owner demotion
- 404 unknown member
- member accept creates active membership with the INVITED ROLE (E4 role
  preservation — the #743 bug class)
- expired invite token → 400

Fixture mirrors tests/test_hosted_api.py (dependency override + temp
FalkorDBLite DB).
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_async_client, verdict_client
from tortoise.auth import verify_api_key
from tortoise.hosted_api import app, get_current_user
from tortoise.sdk import TortoiseSDK

# #1719 (Task 3): org_memberships.user_id is a uuid column — real JWT
# subjects are UUIDs; non-UUID user_id literals are prod-impossible.
# api_keys.created_by stays TEXT and remains non-UUID.
_U1 = "9f2c1a40-0000-4a00-8000-000000000001"
_U2 = "9f2c1a40-0000-4a00-8000-000000000002"
_U3 = "9f2c1a40-0000-4a00-8000-000000000003"
_U_BOB = "9f2c1a40-0000-4a00-8000-00000000000e"
_U_ALICE = "9f2c1a40-0000-4a00-8000-00000000000f"
_U_CAROL = "9f2c1a40-0000-4a00-8000-000000000010"
_U_GHOST = "9f2c1a40-0000-4a00-8000-0000000000ab"


def _verdict_async_client(app, **kwargs):
    """#8582: the async client seam for this module.

    The concurrency tests build their own `httpx.AsyncClient` around an ASGI
    transport rather than going through the `client` fixture, so they need the
    same conversion at their own construction site — a transport wait-bound
    refusal reaching a read bound from it is a NON-ANSWER, not a FAIL.
    """
    return verdict_async_client(app, **kwargs)


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def client():
    """TestClient with get_current_user (session JWT) overridden + temp DB.

    The authenticated user is the OWNER (user-1 / owner@example.com) unless a
    test overrides the dependency.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _U1,
            "email": "owner@example.com",
        }
        # #2127: shared helper (tests._http_fixtures.patched_tortoise_sdk) —
        # patch __init__ → temp DB + #1950 TORTOISE_DB_PATH pin + close-then-
        # clear at enter; pop-pin → restore __init__ → deterministic anchor
        # close → clear overrides at exit (replaces the local
        # _patch/_restore_tortoise_sdk_init copies). The _REG_SDKS hold +
        # close stay here (direct SDK constructions, not keepalive anchors).
        with patched_tortoise_sdk(db_path):
            try:
                # #8582: the client-construction seam — a transport wait-bound
                # refusal reaching any read bound from this fixture skips as
                # INCONCLUSIVE instead of failing as `assert 504 == 200`.
                with verdict_client(app) as tc:
                    yield tc
            finally:
                while _REG_SDKS:
                    try:  # noqa: SIM105
                        _REG_SDKS.pop().close()
                    except Exception:
                        pass


@pytest.fixture
def reg():
    """Registry graph handle (same temp DB via the patched __init__).

    Holds the SDK in _REG_SDKS so close-on-GC (#1475) does not shut the
    shared temp server down before the test uses the handle (#1556).
    """
    sdk = TortoiseSDK(namespace="registry")
    _REG_SDKS.append(sdk)
    return sdk._get_registry()


@pytest.fixture
def quiesced_invite_ghost_sweep(monkeypatch):
    """#1890: neutralise the live invite-ghost sweep for tests that seed
    ``invite-*`` placeholders with a raw ``reg.query``.

    Since #1890 the terminal-state invite-ghost sweep has a live caller (the
    boot runner and the hourly retention loop), so a test that writes ghosts
    and then asserts on them races a background task that is entitled to
    delete them — the same quiescing ``tests/test_export_delete.py`` does for
    its directly seeded rows (#3472). Declared BEFORE ``client`` in a test's
    signature so the patch lands before the lifespan arms the boot task.

    ⛔ The RACE IS NOT LIMITED TO RAW ``reg.query`` SEEDS (measured on
    #10737's CI, `test (b)` of run 41722551813): a test that reaches a
    terminal state through the PRODUCT — mint an invite, then advance its
    ``expires_at`` into the past — leaves the same sweep-eligible
    ``invite-*`` placeholder behind, so it races the same live task and reds
    ``assert 0 == 1`` when the sweep wins. Any arm that expires (or otherwise
    terminals) an invite and then asserts on the member list must declare
    this fixture, whichever door it used to get there.
    """
    from tortoise import hosted_api as _ha

    monkeypatch.setattr(_ha, "_sweep_invite_ghosts", lambda *_a, **_k: None)


# #1556: hold registry SDKs alive — the `reg` fixture returns
# _get_registry() but the SDK goes out of scope; with #1475 close-on-GC
# the server is shut down before the test uses the handle (redis.socket
# ConnectionError flake). Keep the SDK referenced for the test duration.
_REG_SDKS: list = []


def _as_user(user_id: str, email: str):
    app.dependency_overrides[get_current_user] = lambda u=user_id, e=email: {
        "user_id": u,
        "email": e,
    }


def _seed_team(reg, org_id: str, tier: str = "team"):
    reg.query(
        "CREATE (t:Team {id:$id, name:$id, tier:$tier})",
        params={"id": org_id, "tier": tier},
    )


def _seed_membership(reg, org_id: str, user_id: str, role: str,
                     status: str = "active"):
    reg.query(
        "CREATE (m:Membership {user_id:$uid, org_id:$tid, role:$role, "
        "status:$status, created_at:'2026-08-01T00:00:00+00:00'})",
        params={"uid": user_id, "tid": org_id, "role": role, "status": status},
    )


def _active_roles(reg, org_id: str) -> dict:
    rows = reg.query(
        "MATCH (m:Membership {org_id:$tid}) WHERE m.status = 'active' "
        "RETURN m.user_id, m.role",
        params={"tid": org_id},
    ).result_set
    return {uid: role for uid, role in rows}


def _seed_team_with_owner(reg, org_id: str, tier: str = "team",
                          owner: str = _U1):
    _seed_team(reg, org_id, tier=tier)
    _seed_membership(reg, org_id, owner, "owner")


# ═══════════════════════════════════════════════════════════════════════════════
# E3 — POST /v1/invites
# ═══════════════════════════════════════════════════════════════════════════════


class TestInviteCreate:
    def test_free_tier_402(self, client, reg):
        """Revenue gate: invites require the Builder or Team tier (#1875)."""
        _seed_team_with_owner(reg, "team-free", tier="free")
        r = client.post("/v1/invites",
                        json={"org_id": "team-free", "email": "bob@example.com"})
        assert r.status_code == 402
        detail = r.json()["detail"]
        assert "Builder or Team tier" in detail["message"]
        # #5208: the entitlement refusal is machine-distinguishable
        assert detail["code"] == "tier_required"
        assert detail["feature"] == "invites"
        assert detail["current_tier"] == "free"

    def test_solo_tier_402(self, client, reg):
        """#1875: Solo (1 user) is also upgrade-gated."""
        _seed_team_with_owner(reg, "team-solo", tier="solo")
        r = client.post("/v1/invites",
                        json={"org_id": "team-solo", "email": "bob@example.com"})
        assert r.status_code == 402
        detail = r.json()["detail"]
        assert "Builder or Team tier" in detail["message"]
        assert detail["code"] == "tier_required"
        assert detail["feature"] == "invites"

    def test_pro_tier_one_invite_allowed_then_capacity(self, client, reg):
        """#1875: Pro (max 2 users) — the owner + 1 invite fit; a second
        pending invite hits the capacity gate (active + pending >= 2)."""
        _seed_team_with_owner(reg, "team-pro", tier="pro")
        r1 = client.post("/v1/invites",
                         json={"org_id": "team-pro", "email": "bob@example.com"})
        assert r1.status_code == 200, r1.text
        r2 = client.post("/v1/invites",
                         json={"org_id": "team-pro", "email": "carol@example.com"})
        assert r2.status_code == 402
        detail = r2.json()["detail"]
        assert "member limit" in detail["message"].lower()
        # #5208: a member cap is the `users` QUOTA, not the tier gate beside it
        assert detail["code"] == "quota_exceeded"
        assert detail["resource"] == "users"
        assert (detail["used"], detail["limit"]) == (2, 2)

    def test_pro_capacity_consumed_invite_frees_seat(self, client, reg):
        """#1875 regression: capacity counts PENDING invitations — an
        accepted/revoked invite no longer occupies the seat."""
        _seed_team_with_owner(reg, "team-pro2", tier="pro")
        r1 = client.post("/v1/invites",
                         json={"org_id": "team-pro2", "email": "bob@example.com"})
        assert r1.status_code == 200, r1.text
        iid = r1.json()["invite_id"]
        # owner rescinds → the seat frees → a new invite fits
        r = client.delete(f"/v1/invites/{iid}?org_id=team-pro2")
        assert r.status_code == 200, r.text
        r2 = client.post("/v1/invites",
                         json={"org_id": "team-pro2", "email": "carol@example.com"})
        assert r2.status_code == 200, r2.text

    def test_pro_capacity_excludes_expired_pending(self, client, reg):
        """#1875: an EXPIRED pending invite does not occupy the seat."""
        _seed_team_with_owner(reg, "team-pro3", tier="pro")
        r1 = client.post("/v1/invites",
                         json={"org_id": "team-pro3", "email": "bob@example.com"})
        assert r1.status_code == 200, r1.text
        iid = r1.json()["invite_id"]
        reg.query(
            "MATCH (i:Invitation {id:$id}) SET i.expires_at = '2020-01-01T00:00:00+00:00'",
            params={"id": iid},
        )
        r2 = client.post("/v1/invites",
                         json={"org_id": "team-pro3", "email": "carol@example.com"})
        assert r2.status_code == 200, r2.text

    def test_pro_capacity_concurrent_invites_only_allowed_minted(self, client, reg):
        """#1965: the per-team lock closes the count-then-mint TOCTOU —
        three CONCURRENT invites on a Pro team (owner + 2 seats) mint at
        most the allowed count (1): exactly one 200, the rest hit the 402
        capacity gate, and pending + active never exceeds max_users=2.
        The registry lane's critical section is currently synchronous
        (atomic per coroutine), so this guards the OUTCOME invariant and
        the lock guarantees correctness if an await is ever introduced
        into the check+mint path."""
        _seed_team_with_owner(reg, "team-pro-race", tier="pro")

        async def _burst():
            async with _verdict_async_client(app, base_url="http://test") as ac:
                return await asyncio.gather(*(
                    ac.post("/v1/invites", json={"org_id": "team-pro-race",
                                                  "email": email})
                    for email in ("bob@example.com", "carol@example.com",
                                  "dave@example.com")
                ))

        results = asyncio.run(_burst())
        codes = sorted(r.status_code for r in results)
        assert codes == [200, 402, 402], [r.text for r in results]
        body = next(r for r in results if r.status_code == 402).json()
        assert "member limit" in body["detail"]["message"].lower()
        assert body["detail"]["code"] == "quota_exceeded"
        # exactly one Invitation node was minted — pending + active == 2
        # (owner + 1 invite), never 3.
        rows = reg.query(
            "MATCH (i:Invitation {org_id:'team-pro-race'}) "
            "WHERE i.accepted_at IS NULL AND (i.status IS NULL OR i.status = 'pending') "
            "RETURN count(i)",
        ).result_set[0][0]
        assert rows == 1, f"expected 1 minted invite, got {rows}"
        active = reg.query(
            "MATCH (m:Membership {org_id:'team-pro-race', status:'active'}) RETURN count(m)",
        ).result_set[0][0]
        assert active + rows <= 2

    def test_team_tier_unlimited(self, client, reg):
        """#1875: Team tier invites unlimited (max_users None → skip)."""
        _seed_team_with_owner(reg, "team-t")
        for i in range(3):
            r = client.post("/v1/invites",
                            json={"org_id": "team-t",
                                  "email": f"member{i}@example.com"})
            assert r.status_code == 200, r.text

    def test_team_tier_returns_token_once(self, client, reg):
        """Token is returned in the create response and stored hash-only."""
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com",
                              "role": "admin"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "invited"
        assert body["role"] == "admin"
        assert body["token"]
        assert body["expires_at"]
        # Registry: Invitation node holds the hash (verify, never plaintext)
        rows = reg.query(
            "MATCH (i:Invitation {org_id:'team-t'}) RETURN i.email, i.role, "
            "i.token_hash, i.status",
        ).result_set
        assert len(rows) == 1
        email, role, token_hash, status = rows[0]
        assert email == "bob@example.com"
        assert role == "admin"
        assert status == "pending"
        assert verify_api_key(body["token"], token_hash)
        assert token_hash != body["token"]

    def test_default_role_is_member(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        assert r.json()["role"] == "member"

    def test_duplicate_pending_invitation_409(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        first = client.post("/v1/invites",
                            json={"org_id": "team-t", "email": "bob@example.com"})
        assert first.status_code == 200
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 409
        assert "already exists" in r.json()["detail"]

    def test_member_cannot_invite_403(self, client, reg):
        """RBAC: only owner/admin may invite (E8-style denial)."""
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        _as_user(_U2, "member@example.com")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 403
        assert "owner or admin" in r.json()["detail"]

    def test_admin_can_invite(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "admin")
        _as_user(_U2, "admin@example.com")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text

    def test_invalid_email_422(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "not-an-email"})
        assert r.status_code == 422

    def test_invalid_role_422(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com",
                              "role": "superuser"})
        assert r.status_code == 422

    def test_unknown_team_404(self, client, reg):
        """404 fires only after RBAC passes — requires an orphaned membership
        (active membership whose Team node is gone)."""
        _seed_membership(reg, "team-ghost", _U1, "owner")  # no Team node
        r = client.post("/v1/invites",
                        json={"org_id": "team-ghost", "email": "bob@example.com"})
        assert r.status_code == 404
        # #3543: the 404 detail now carries the renamed vocabulary (the route
        # is /v1/organizations/...). The earlier #2391 sweep had classified
        # these detail strings as programmatic keeps; #3543 renames them so no
        # user-visible surface mixes `team` and `org`. This assertion is the
        # co-move, not an incidental edit.
        assert "Unknown organization" in r.json()["detail"]

    def test_email_is_lowercased(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "Bob@Example.COM"})
        assert r.status_code == 200, r.text
        rows = reg.query(
            "MATCH (i:Invitation {org_id:'team-t'}) RETURN i.email",
        ).result_set
        assert rows[0][0] == "bob@example.com"


# ═══════════════════════════════════════════════════════════════════════════════
# E4 — POST /v1/invites/accept
# ═══════════════════════════════════════════════════════════════════════════════


class TestInviteAccept:
    def _invite(self, client, reg, org_id="team-t", email="bob@example.com",
                role="member"):
        _seed_team_with_owner(reg, org_id)
        r = client.post("/v1/invites",
                        json={"org_id": org_id, "email": email, "role": role})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    def test_accept_creates_active_membership_with_invited_role(self, client, reg):
        """E4 role preservation — the #743 bug class: an 'admin' invite must
        land as an admin membership, not a degraded member."""
        token = self._invite(client, reg, role="admin")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200, r.text
        assert r.json() == {"org_id": "team-t", "role": "admin"}
        assert _active_roles(reg, "team-t")[_U_BOB] == "admin"

    def test_member_role_preserved(self, client, reg):
        token = self._invite(client, reg, role="member")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200
        assert _active_roles(reg, "team-t")[_U_BOB] == "member"

    def test_token_is_single_use(self, client, reg):
        token = self._invite(client, reg)
        _as_user(_U_BOB, "bob@example.com")
        first = client.post("/v1/invites/accept", json={"token": token})
        assert first.status_code == 200
        second = client.post("/v1/invites/accept", json={"token": token})
        assert second.status_code == 400
        assert "Invalid or expired" in second.json()["detail"]

    def test_invalid_token_400(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": "not-a-token"})
        assert r.status_code == 400

    def test_missing_token_422(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites/accept", json={})
        assert r.status_code == 422

    def test_email_mismatch_403(self, client, reg):
        """The invitee must be the invited account — invite for bob, accept
        as alice → 403."""
        token = self._invite(client, reg, email="bob@example.com")
        _as_user(_U_ALICE, "alice@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 403
        assert "does not match" in r.json()["detail"]

    def test_already_member_409(self, client, reg):
        token = self._invite(client, reg)
        _seed_membership(reg, "team-t", _U_BOB, "member")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 409
        assert "Already a member" in r.json()["detail"]

    def test_expired_token_400(self, client, reg):
        """An invitation past expires_at is rejected even with a valid token."""
        from tortoise.auth import hash_api_key

        _seed_team_with_owner(reg, "team-t")
        token = "expired-token-123"
        reg.query(
            "CREATE (i:Invitation {id:'inv-exp', org_id:'team-t', "
            "email:'bob@example.com', role:'member', token_hash:$th, "
            "created_by:'user-1', created_at:$ca, "
            "expires_at:'2020-01-01T00:00:00+00:00', accepted_at:null, "
            "status:'pending'})",
            params={"th": hash_api_key(token),
                    "ca": datetime.now(timezone.utc).isoformat()},  # noqa: UP017
        )
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 400
        assert "expired" in r.json()["detail"]

    def test_concurrent_accepts_losing_accept_non_consuming(self, client, reg):
        """#1965: a losing CONCURRENT accept is NON-consuming. Two pending
        invites on a Pro team at full capacity (owner + 1 free seat) are
        accepted concurrently by two invitees — the per-team lock
        serializes the capacity pre-check + accepted_at write + membership
        create, so the loser re-reads the active count AFTER the winner's
        membership_create committed, hits the max_users gate BEFORE writing
        accepted_at, and its invite stays pending (retryable). Pre-#1965
        the accepted_at write ran before any capacity gate → the loser was
        consumed-with-402 (non-retryable). The lock is defense-in-depth
        (the critical section is currently synchronous, so this guards the
        ordering/semantics: pre-check before the accepted_at write — the
        test fails if the accepted_at write ever moves ahead of the
        capacity gate)."""
        import contextvars

        from tortoise.auth import hash_api_key

        reg.query(
            "CREATE (t:Team {id:'team-race-accept', name:'team-race-accept', "
            "tier:'pro', max_users:2})",
        )
        reg.query(
            "CREATE (m:Membership {user_id:$uid, org_id:'team-race-accept', "
            "role:'owner', status:'active', created_at:'2026-08-01T00:00:00+00:00'})",
            params={"uid": _U1},
        )
        _exp = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()  # noqa: UP017
        _ca = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        for iid, email, token in (
            ("inv-race-a", "bob@example.com", "bob-token-race"),
            ("inv-race-b", "carol@example.com", "carol-token-race"),
        ):
            reg.query(
                "CREATE (i:Invitation {id:$id, org_id:'team-race-accept', "
                "email:$email, role:'member', token_hash:$th, "
                "created_by:'user-1', created_at:$ca, expires_at:$exp, "
                "accepted_at:null, status:'pending'})",
                params={"id": iid, "email": email, "th": hash_api_key(token),
                        "ca": _ca, "exp": _exp},
            )

        # Per-request user identity: the get_current_user override is
        # resolved inside each request's task context, so a contextvar set
        # per gather-task lets the two concurrent accepts act as two users.
        _actor = contextvars.ContextVar("invite_actor", default=None)

        def _override():
            return _actor.get() or {"user_id": _U1, "email": "owner@example.com"}

        app.dependency_overrides[get_current_user] = _override

        async def _accept_as(uid, email, token):
            _actor.set({"user_id": uid, "email": email})
            async with _verdict_async_client(app, base_url="http://test") as ac:
                return await ac.post("/v1/invites/accept",
                                     json={"token": token})

        async def _run_race():
            return await asyncio.gather(
                _accept_as(_U_BOB, "bob@example.com", "bob-token-race"),
                _accept_as(_U_CAROL, "carol@example.com", "carol-token-race"),
            )

        results = asyncio.run(_run_race())
        bob_status, carol_status = results[0].status_code, results[1].status_code
        assert sorted([bob_status, carol_status]) == [200, 402], \
            [r.text for r in results]
        loser_id = "inv-race-a" if bob_status == 402 else "inv-race-b"
        winner_id = "inv-race-b" if bob_status == 402 else "inv-race-a"
        loser_uid = _U_BOB if bob_status == 402 else _U_CAROL
        loser_email = ("bob@example.com" if bob_status == 402
                       else "carol@example.com")
        loser_token = ("bob-token-race" if bob_status == 402
                       else "carol-token-race")

        # exactly 2 active members (owner + winner) — never 3
        active = reg.query(
            "MATCH (m:Membership {org_id:'team-race-accept', status:'active'}) RETURN count(m)",
        ).result_set[0][0]
        assert active == 2
        # the losing accept did NOT consume its invite (accepted_at NULL)
        loser_row = reg.query(
            "MATCH (i:Invitation {id:$id}) RETURN i.accepted_at, i.accepted_by",
            params={"id": loser_id},
        ).result_set[0]
        assert loser_row[0] is None, f"loser invite consumed: {loser_row}"
        winner_row = reg.query(
            "MATCH (i:Invitation {id:$id}) RETURN i.accepted_at",
            params={"id": winner_id},
        ).result_set[0]
        assert winner_row[0] is not None  # the winner's invite IS consumed
        assert loser_uid not in _active_roles(reg, "team-race-accept")

        # non-consuming ⇒ retryable: free a seat (drop the winner's
        # membership) and the loser's invite accepts cleanly.
        winner_uid = _U_CAROL if loser_uid == _U_BOB else _U_BOB
        reg.query(
            "MATCH (m:Membership {org_id:'team-race-accept', user_id:$uid, "
            "status:'active'}) DELETE m",
            params={"uid": winner_uid},
        )
        retry = asyncio.run(_accept_as(loser_uid, loser_email, loser_token))
        assert retry.status_code == 200, retry.text
        assert loser_uid in _active_roles(reg, "team-race-accept")


# ═══════════════════════════════════════════════════════════════════════════════
# E4 hardening — POST /v1/invites/accept rate limits (#1134)
# ═══════════════════════════════════════════════════════════════════════════════


class TestInviteAcceptRateLimit:
    """OWASP per-token / per-IP / global caps on invites/accept (#1134).

    The fixture sets RATE_LIMIT_DISABLED=1 (module level); these tests opt
    back in per-test via monkeypatch.delenv and shrink the env-tunable
    thresholds so a handful of requests exhaust each dimension. Tokens are
    INVALID on purpose — the OWASP scenario is repeated FAILED binding
    checks, and the limiter must trip without invalidating anything.
    """

    @pytest.fixture(autouse=True)
    def _limiter_on(self, monkeypatch):
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)  # limiter ON
        import tortoise.hosted_api as ha_mod

        # Fresh bucket stores per test — TestClient always reports the same
        # host ("testclient"), so the per-IP bucket would bleed across tests.
        ha_mod._INVITE_ACCEPT_TOKEN_BUCKETS.clear()
        ha_mod._INVITE_ACCEPT_IP_BUCKETS.clear()
        ha_mod._INVITE_ACCEPT_GLOBAL_BUCKETS.clear()
        yield
        ha_mod._INVITE_ACCEPT_TOKEN_BUCKETS.clear()
        ha_mod._INVITE_ACCEPT_IP_BUCKETS.clear()
        ha_mod._INVITE_ACCEPT_GLOBAL_BUCKETS.clear()

    def _post(self, client, token="not-a-token"):
        return client.post("/v1/invites/accept", json={"token": token})

    def test_per_token_cap(self, client, monkeypatch):
        """5 attempts / 15 min per token (env-shrunk to 2): the same token
        exhausts its OWN bucket while the per-IP budget stays intact."""
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_LIMIT", "2")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_WINDOW_S", "3600")
        _as_user(_U_BOB, "bob@example.com")
        for _ in range(2):
            r = self._post(client, token="same-token")
            assert r.status_code == 400, r.text  # failed binding, allowed
        r3 = self._post(client, token="same-token")
        assert r3.status_code == 429, r3.text
        body = r3.json()["detail"]
        assert body["error_code"] == "over_invite_accept_rate_limit"
        assert r3.headers.get("retry-after")  # RFC 7231 contract

    def test_per_ip_cap(self, client, monkeypatch):
        """20 / hour per IP (env-shrunk to 2): DIFFERENT tokens share the
        IP budget — a rotating-token farm cannot bypass the IP cap."""
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_LIMIT", "2")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_WINDOW_S", "3600")
        _as_user(_U_BOB, "bob@example.com")
        for i in range(2):
            assert self._post(client, token=f"ip-token-{i}").status_code == 400
        r3 = self._post(client, token="ip-token-2")
        assert r3.status_code == 429, r3.text
        assert r3.json()["detail"]["error_code"] == \
            "over_invite_accept_rate_limit"

    def test_global_cap(self, client, monkeypatch):
        """200 / hour global (env-shrunk to 2): distinct tokens AND the
        per-token/IP budgets must NOT pre-empt the global dimension."""
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_LIMIT", "2")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_WINDOW_S", "3600")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_LIMIT", "100")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_LIMIT", "100")
        _as_user(_U_BOB, "bob@example.com")
        for i in range(2):
            assert self._post(client, token=f"global-token-{i}").status_code == 400
        r3 = self._post(client, token="global-token-2")
        assert r3.status_code == 429, r3.text
        assert r3.json()["detail"]["error_code"] == \
            "over_invite_accept_rate_limit"

    def test_dimensions_independent(self, client, monkeypatch):
        """Per-token exhaustion must NOT trip the per-IP or global budget:
        a token-typed 429 is dimension-specific (OWASP: throttle the
        binding candidate, not the network)."""
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_LIMIT", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_WINDOW_S", "3600")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_LIMIT", "100")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_LIMIT", "100")
        _as_user(_U_BOB, "bob@example.com")
        assert self._post(client, token="token-a").status_code == 400
        r = self._post(client, token="token-a")
        assert r.status_code == 429, r.text
        # a DIFFERENT token from the same client is still allowed
        assert self._post(client, token="token-b").status_code == 400

    def test_rate_limit_disabled_opt_out(self, client, monkeypatch):
        """RATE_LIMIT_DISABLED=1 (test seam) bypasses every dimension even
        with thresholds shrunk to 1."""
        monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_LIMIT", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_LIMIT", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_LIMIT", "1")
        _as_user(_U_BOB, "bob@example.com")
        for _ in range(3):
            assert self._post(client, token="same-token").status_code == 400


# ═══════════════════════════════════════════════════════════════════════════════
# E8 — GET/DELETE/PATCH /v1/organizations/{org_id}/members
# ═══════════════════════════════════════════════════════════════════════════════


    def test_successful_accept_does_not_consume_budget(self, client, reg,
                                                       monkeypatch):
        """#1228-review: buckets bound FAILED binding checks — a successful
        accept must NOT consume the per-token / per-IP / global budget.
        With token=1/IP=1, two successful accepts on fresh tokens both pass;
        a subsequent FAILED attempt trips the per-token cap."""
        import tortoise.hosted_api as ha_mod
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_LIMIT", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_TOKEN_WINDOW_S", "3600")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_LIMIT", "1")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_IP_WINDOW_S", "3600")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_LIMIT", "5")
        monkeypatch.setenv("TORTOISE_INVITE_ACCEPT_GLOBAL_WINDOW_S", "3600")
        # fresh stores so this test's successes don't share buckets
        monkeypatch.setattr(ha_mod, "_INVITE_ACCEPT_TOKEN_BUCKETS",
                            ha_mod.defaultdict(list))
        monkeypatch.setattr(ha_mod, "_INVITE_ACCEPT_IP_BUCKETS",
                            ha_mod.defaultdict(list))
        monkeypatch.setattr(ha_mod, "_INVITE_ACCEPT_GLOBAL_BUCKETS",
                            ha_mod.defaultdict(list))
        _seed_team_with_owner(reg, "team-t")
        _as_user(_U1, "owner@example.com")  # owner creates invites
        r1 = client.post("/v1/invites",
                         json={"org_id": "team-t", "email": "bob@example.com",
                               "role": "member"})
        assert r1.status_code == 200, r1.text
        _as_user(_U_BOB, "bob@example.com")
        assert client.post("/v1/invites/accept",
                           json={"token": r1.json()["token"]}).status_code == 200
        # token=1/IP=1: a SECOND successful accept on a fresh invite +
        # different team still passes (successes didn't fill the buckets)
        _seed_team_with_owner(reg, "team-u")
        _as_user(_U1, "owner@example.com")
        r2 = client.post("/v1/invites",
                         json={"org_id": "team-u", "email": "bob@example.com",
                               "role": "member"})
        assert r2.status_code == 200, r2.text
        _as_user(_U_BOB, "bob@example.com")
        assert client.post("/v1/invites/accept",
                           json={"token": r2.json()["token"]}).status_code == 200
        # repeated FAILED attempts still trip the per-token cap
        assert self._post(client, token="garbage-token").status_code == 400
        r = self._post(client, token="garbage-token")
        assert r.status_code == 429, r.text

class TestMembersRbac:
    def test_list_members_requires_owner_admin_403(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        _as_user(_U2, "member@example.com")
        r = client.get("/v1/organizations/team-t/members")
        assert r.status_code == 403
        assert "owner or admin" in r.json()["detail"]

    def test_list_members_shows_active_and_invited(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        inv = client.post("/v1/invites",
                          json={"org_id": "team-t", "email": "bob@example.com"})
        assert inv.status_code == 200
        r = client.get("/v1/organizations/team-t/members")
        assert r.status_code == 200, r.text
        by_user = {m["user_id"]: m for m in r.json()}
        assert by_user[_U1]["role"] == "owner"
        assert by_user[_U1]["status"] == "active"
        assert by_user[_U2]["role"] == "member"
        assert by_user[_U2]["status"] == "active"
        # Invited placeholder row surfaces with the invited email
        invited = [m for m in r.json() if m["status"] == "invited"]
        assert len(invited) == 1
        assert invited[0]["email"] == "bob@example.com"

    def _ghost_rows(self, client, org_id="team-t"):
        r = client.get(f"/v1/organizations/{org_id}/members")
        assert r.status_code == 200, r.text
        return [m for m in r.json() if m["user_id"].startswith("invite-")]

    def test_accept_removes_fake_invite_row(self, client, reg):
        """#1880: after accept, the fake invite-{iid} membership row is gone
        — no ghost 'invited' member with the invitee's email."""
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        assert len(self._ghost_rows(client)) == 1  # pending placeholder pre-accept
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200, r.text
        _as_user(_U1, "owner@example.com")  # members list is owner/admin-only
        assert self._ghost_rows(client) == [], "ghost invite row survives accept"

    def test_accept_max_users_402_non_consuming_invite_stays_pending(self, client, reg):
        """#1965: the accept-side capacity pre-check (mirroring
        membership_create's max_users gate) runs BEFORE the accepted_at
        write — an accept past the seat cap is a NON-consuming 402: the
        invite stays pending (accepted_at NULL), the fake invite-{iid}
        placeholder row is legitimate and survives, and the same invite is
        retryable once a seat frees. Pre-#1965 the accepted_at write ran
        first → consumed-with-402 (non-retryable) and the ghost row had to
        be force-deleted (#1880)."""
        # team with room for 2: mint the invite while capacity exists
        reg.query(
            "CREATE (t:Team {id:'team-full', name:'team-full', tier:'team', "
            "max_users:2})",
        )
        reg.query(
            "CREATE (m:Membership {user_id:$uid, org_id:'team-full', "
            "role:'owner', status:'active', created_at:'2026-08-01T00:00:00+00:00'})",
            params={"uid": _U1},
        )
        r = client.post("/v1/invites",
                        json={"org_id": "team-full", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        assert len(self._ghost_rows(client, "team-full")) == 1
        # A downgrade between invitation and acceptance can hit the Free seat cap.
        reg.query("MATCH (t:Team {id:'team-full'}) SET t.tier='free', t.max_users=1")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 402
        detail = r.json()["detail"]
        assert (detail["resource"], detail["used"], detail["limit"]) == ("users", 1, 1)
        # The accept-side cap is the TARGET org's tier: the accepting user's
        # own Billing page cannot lift it, so no Free billing nudge (#18102).
        assert "billing_url" not in detail
        assert "app.premiselabs.co/#/billing" not in detail["message"]
        reg.query("MATCH (t:Team {id:'team-full'}) SET t.tier='team', t.max_users=2")
        # fill the team before accepting → accept hits the max_users gate
        _seed_membership(reg, "team-full", _U2, "member")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 402  # max_users gate at accept
        assert "billing_url" not in r.json()["detail"]
        # non-consuming: the invite is NOT burned (accepted_at NULL) and no
        # membership was minted — the pending placeholder row is legitimate.
        rows = reg.query(
            "MATCH (i:Invitation {org_id:'team-full', email:'bob@example.com'}) "
            "RETURN i.accepted_at, i.status",
        ).result_set
        assert rows and rows[0][0] is None, f"invite consumed on 402: {rows}"
        assert rows[0][1] == "pending"
        assert _U_BOB not in _active_roles(reg, "team-full")
        _as_user(_U1, "owner@example.com")  # members list is owner/admin-only
        assert len(self._ghost_rows(client, "team-full")) == 1, \
            "pending placeholder row must survive a NON-consuming 402"
        # retryable: free a seat (remove the extra member) → the SAME invite
        # accepts cleanly and the ghost row is cleaned (#1880).
        reg.query(
            "MATCH (m:Membership {org_id:'team-full', user_id:$uid, "
            "status:'active'}) DELETE m",
            params={"uid": _U2},
        )
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 200, r.text
        assert _U_BOB in _active_roles(reg, "team-full")
        _as_user(_U1, "owner@example.com")
        assert self._ghost_rows(client, "team-full") == [], \
            "ghost invite row survives a successful re-accept"

    def test_accept_capacity_backstop_relays_the_remedy(self, client, reg,
                                                        monkeypatch):
        """#15356 review round 10 P2: the accept-side `_membership_create`
        backstop relays a CURATED `ControlPlaneError` (the max-users remedy +
        the #5425 contact path) at 402, and does NOT genericise it.

        The #1965 pre-check above is authoritative for the normal path; this is
        its backstop — the tier-change / downgrade window — so the remedy must
        survive there too, and the fake-invite placeholder row must still be
        deleted (#1880). Deleting the `except ControlPlaneError` arm, or moving
        the generic arm above it, reds HERE.
        """
        from tortoise.exceptions import ControlPlaneError
        from tortoise.quota import with_limit_contact
        from tortoise.sdk import TortoiseSDK

        _seed_team_with_owner(reg, "team-backstop", tier="pro")
        r = client.post("/v1/invites",
                        json={"org_id": "team-backstop", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]

        def _capacity_backstop(_self, *_a, **_k):
            raise ControlPlaneError(with_limit_contact(
                "Team at max users (2). Upgrade to add more."))

        monkeypatch.setattr(TortoiseSDK, "_membership_create", _capacity_backstop)
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 402, r.text
        detail = r.json()["detail"]
        assert "max users" in detail.lower(), detail
        assert "err_" not in detail, detail
        _as_user(_U1, "owner@example.com")
        assert self._ghost_rows(client, "team-backstop") == [], \
            "the backstop arm must delete the fake invite row (#1880)"

    def test_accept_foreign_fault_is_referenced_not_echoed(self, client, reg,
                                                           monkeypatch):
        """#15356: the GENERIC accept arm genericises the seam's text too.

        The `except ControlPlaneError` arm above relays a CURATED capacity
        remedy. Everything else — a registry/graph write fault, a transient
        seam error — lands in the generic arm, and that fault's own message can
        carry the physical namespace and the datastore path. It must answer a
        generic message plus an `err_<12 hex>` reference, never the text.

        Mutation this REDs: restore `detail=f"Could not join team: {e}"` (the
        leaked markers come back and the reference disappears).
        """
        import re

        from tortoise.sdk import TortoiseSDK

        _seed_team_with_owner(reg, "team-foreign", tier="pro")
        r = client.post("/v1/invites",
                        json={"org_id": "team-foreign", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]

        leaked = ("membership write failed: GRAPH.QUERY org_team-foreign_7f3a "
                  "(/var/lib/tortoise/registry/db): connection refused")

        def _foreign(_self, *_a, **_k):
            raise RuntimeError(leaked)

        monkeypatch.setattr(TortoiseSDK, "_membership_create", _foreign)
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": token})
        assert r.status_code == 402, r.text
        detail = r.json()["detail"]
        for marker in ("org_team-foreign_7f3a", "/var/lib/tortoise",
                       "connection refused"):
            assert marker not in detail, detail
        assert re.search(r"err_[0-9a-f]{12}", detail), detail
        # The placeholder row is still cleaned on this arm (#1880).
        _as_user(_U1, "owner@example.com")
        assert self._ghost_rows(client, "team-foreign") == [], \
            "the generic arm must still delete the fake invite row (#1880)"

    def test_by_id_accept_max_users_402_non_consuming(self, client, reg):
        """#1965: the by-id accept branch has the SAME non-consuming
        capacity semantics as the token branch — an accept past the seat
        cap 402s before the accepted_at write; the invite stays pending
        (retryable) and the pending placeholder row survives."""
        reg.query(
            "CREATE (t:Team {id:'team-byid-full', name:'team-byid-full', "
            "tier:'pro', max_users:2})",
        )
        reg.query(
            "CREATE (m:Membership {user_id:$uid, org_id:'team-byid-full', "
            "role:'owner', status:'active', created_at:'2026-08-01T00:00:00+00:00'})",
            params={"uid": _U1},
        )
        r = client.post("/v1/invites",
                        json={"org_id": "team-byid-full", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        iid = r.json()["invite_id"]
        # fill the team → by-id accept hits the max_users gate
        _seed_membership(reg, "team-byid-full", _U2, "member")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{iid}/accept")
        assert r.status_code == 402
        assert r.json()["detail"]["code"] == "quota_exceeded"
        assert (r.json()["detail"]["used"],
                r.json()["detail"]["limit"]) == (2, 2)
        rows = reg.query(
            "MATCH (i:Invitation {id:$id}) RETURN i.accepted_at",
            params={"id": iid},
        ).result_set
        assert rows and rows[0][0] is None, "by-id loser invite consumed on 402"
        assert _U_BOB not in _active_roles(reg, "team-byid-full")
        # retryable after a seat frees
        reg.query(
            "MATCH (m:Membership {org_id:'team-byid-full', user_id:$uid, "
            "status:'active'}) DELETE m",
            params={"uid": _U2},
        )
        r = client.post(f"/v1/invites/pending/{iid}/accept")
        assert r.status_code == 200, r.text
        assert _U_BOB in _active_roles(reg, "team-byid-full")


    def test_rescind_removes_fake_invite_row(self, client, reg):
        """#1880: owner revoking an invite deletes the fake row."""
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        iid = r.json()["invite_id"]
        assert len(self._ghost_rows(client)) == 1
        r = client.delete(f"/v1/invites/{iid}?org_id=team-t")
        assert r.status_code == 200, r.text
        assert self._ghost_rows(client) == [], "ghost invite row survives rescind"

    def test_remove_member_owner_409(self, client, reg):
        """Owner protection: the owner cannot be removed."""
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        r = client.delete(f"/v1/organizations/team-t/members/{_U1}")
        assert r.status_code == 409
        assert "Owner cannot be removed" in r.json()["detail"]

    def test_remove_member_404(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.delete(f"/v1/organizations/team-t/members/{_U_GHOST}")
        assert r.status_code == 404

    def test_remove_member_sets_status_removed(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        r = client.delete(f"/v1/organizations/team-t/members/{_U2}")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "removed"
        assert _U2 not in _active_roles(reg, "team-t")

    def test_remove_member_requires_owner_admin_403(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        _seed_membership(reg, "team-t", _U3, "member")
        _as_user(_U3, "member3@example.com")
        r = client.delete(f"/v1/organizations/team-t/members/{_U2}")
        assert r.status_code == 403

    def test_change_role_owner_409(self, client, reg):
        """Owner protection: the owner role cannot be changed."""
        _seed_team_with_owner(reg, "team-t")
        r = client.patch(f"/v1/organizations/team-t/members/{_U1}",
                         json={"role": "member"})
        assert r.status_code == 409
        assert "Owner role cannot be changed" in r.json()["detail"]

    def test_change_role_invalid_role_422(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        r = client.patch(f"/v1/organizations/team-t/members/{_U2}",
                         json={"role": "superuser"})
        assert r.status_code == 422

    def test_change_role_member_to_admin(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "member")
        r = client.patch(f"/v1/organizations/team-t/members/{_U2}",
                         json={"role": "admin"})
        assert r.status_code == 200, r.text
        assert _active_roles(reg, "team-t")[_U2] == "admin"

    def test_change_role_admin_to_member(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "admin")
        r = client.patch(f"/v1/organizations/team-t/members/{_U2}",
                         json={"role": "member"})
        assert r.status_code == 200, r.text
        assert _active_roles(reg, "team-t")[_U2] == "member"

    def test_change_role_requires_owner_admin_403(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        _seed_membership(reg, "team-t", _U2, "admin")
        _seed_membership(reg, "team-t", _U3, "member")
        _as_user(_U3, "member3@example.com")
        r = client.patch(f"/v1/organizations/team-t/members/{_U2}",
                         json={"role": "member"})
        assert r.status_code == 403

    def test_change_role_unknown_member_404(self, client, reg):
        _seed_team_with_owner(reg, "team-t")
        r = client.patch(f"/v1/organizations/team-t/members/{_U_GHOST}",
                         json={"role": "member"})
        assert r.status_code == 404


# ── #1875: invitee-side pending / accept / decline ──────────────────────────


class TestPendingInvites:
    def _invite(self, client, reg, org_id="team-t", email="bob@example.com"):
        _seed_team_with_owner(reg, org_id)
        r = client.post("/v1/invites",
                        json={"org_id": org_id, "email": email})
        assert r.status_code == 200, r.text
        return r.json()

    def test_pending_list_own_invites_only(self, client, reg):
        """#1875: GET /v1/invites/pending returns the session user's pending
        invites with team name + inviter; others' invites excluded."""
        self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r = client.get("/v1/invites/pending")
        assert r.status_code == 200, r.text
        invites = r.json()["invites"]
        assert len(invites) == 1
        assert invites[0]["org_id"] == "team-t"
        assert invites[0]["org_name"] == "team-t"
        assert invites[0]["invitation_id"]

    def test_pending_list_excludes_expired(self, client, reg):
        self._invite(client, reg, org_id="team-t", email="bob@example.com")
        reg.query(
            "MATCH (i:Invitation {email:'bob@example.com'}) "
            "SET i.expires_at = '2020-01-01T00:00:00+00:00'")
        _as_user(_U_BOB, "bob@example.com")
        r = client.get("/v1/invites/pending")
        assert r.json()["invites"] == []

    def test_by_id_accept_tokenless(self, client, reg):
        """#1875: POST /v1/invites/pending/{id}/accept (token-less,
        email-match) lands the membership + cleans the ghost row."""
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r.status_code == 200, r.text
        assert r.json() == {"org_id": "team-t", "role": "member"}
        assert _active_roles(reg, "team-t")[_U_BOB] == "member"
        # ghost row gone (#1880) — members list is owner/admin-only
        _as_user(_U1, "owner@example.com")
        ghost = [m for m in client.get("/v1/organizations/team-t/members").json()
                 if m["user_id"].startswith("invite-")]
        assert ghost == []

    def test_by_id_accept_consumed_error(self, client, reg):
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r1 = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r1.status_code == 200, r1.text
        r2 = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r2.status_code in (400, 409)  # consumed / already a member

    def test_by_id_accept_foreign_fault_is_referenced_not_echoed(
            self, client, reg, monkeypatch):
        """#15356: the by-id accept route has its OWN generic arm (a third copy
        of the membership-create block) and therefore its own pin.

        No other test reaches this arm: the token-route generic arm is a
        different function, so a revert here stays green everywhere else —
        that is exactly the unpinned-invariant class the review named.

        Mutation this REDs: restore `detail=f"Could not join team: {e}"` on
        `_registry_accept_by_id`.
        """
        import re

        from tortoise.sdk import TortoiseSDK

        inv = self._invite(client, reg, org_id="team-byid-foreign",
                           email="bob@example.com")
        leaked = ("membership write failed: GRAPH.QUERY org_team-byid_9c2e "
                  "(/var/lib/tortoise/registry/db): connection refused")

        def _foreign(_self, *_a, **_k):
            raise RuntimeError(leaked)

        monkeypatch.setattr(TortoiseSDK, "_membership_create", _foreign)
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r.status_code == 402, r.text
        detail = r.json()["detail"]
        for marker in ("org_team-byid_9c2e", "/var/lib/tortoise",
                       "connection refused"):
            assert marker not in detail, detail
        assert re.search(r"err_[0-9a-f]{12}", detail), detail

    def test_by_id_accept_email_mismatch_404(self, client, reg):
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U2, "other@example.com")  # different email → not found
        r = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r.status_code == 404

    def test_decline_removes_and_ghost_cleaned(self, client, reg):
        """#1875: DELETE /v1/invites/pending/{id} (email-match) revokes the
        invite AND deletes the fake invite-{iid} membership row (#1880)."""
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r = client.delete(f"/v1/invites/pending/{inv['invite_id']}")
        assert r.status_code == 200, r.text
        assert r.json()["revoked"] is True
        # ghost cleaned (#1880) — members list is owner/admin-only
        _as_user(_U1, "owner@example.com")
        ghost = [m for m in client.get("/v1/organizations/team-t/members").json()
                 if m["user_id"].startswith("invite-")]
        assert ghost == [], "decline must clean the ghost membership row"

    def test_decline_then_accept_409(self, client, reg):
        """#1875 P1 cycle-2: a declined invite must NOT be re-acceptable
        (the by-id accept reads status/accepted_at now)."""
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r = client.delete(f"/v1/invites/pending/{inv['invite_id']}")
        assert r.status_code == 200, r.text
        r2 = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r2.status_code == 409
        assert "revoked" in r2.json()["detail"]

    def test_token_accept_free_cap(self, client, reg):
        """#1875 P1 cycle-2: the TOKEN accept entry point enforces the
        join-side free-cap too (a free-capped invitee cannot join a free /
        downgraded-window team via the email link)."""
        _seed_team_with_owner(reg, "team-own-free", tier="free", owner=_U_BOB)
        _seed_team_with_owner(reg, "team-t")
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        reg.query("MATCH (t:Team {id:'team-t'}) SET t.tier='free'")
        _as_user(_U_BOB, "bob@example.com")
        r2 = client.post("/v1/invites/accept", json={"token": token})
        assert r2.status_code == 402
        detail = r2.json()["detail"]
        assert "free team" in detail["message"]
        assert detail["code"] == "tier_required"
        assert detail["feature"] == "team_join"

    def test_decline_idempotent(self, client, reg):
        inv = self._invite(client, reg, org_id="team-t", email="bob@example.com")
        _as_user(_U_BOB, "bob@example.com")
        r1 = client.delete(f"/v1/invites/pending/{inv['invite_id']}")
        assert r1.status_code == 200
        r2 = client.delete(f"/v1/invites/pending/{inv['invite_id']}")
        assert r2.status_code == 200
        assert r2.json().get("already") is True


class TestAcceptFreeCap:
    def test_free_capped_invitee_blocked_on_free_team(self, client, reg):
        """#1875/#1877: an invitee who already holds a free team cannot
        accept into another FREE team (non-consuming 402)."""
        # the invitee's own free team (owner membership)
        _seed_team_with_owner(reg, "team-own-free", tier="free", owner=_U_BOB)
        _seed_team_with_owner(reg, "team-t")  # mint on a paid-tier team...
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        iid = r.json()["invite_id"]
        # ...then the team downgrades to free before the invitee accepts
        # (the reviewer's downgrade window — the join-side free-cap fires).
        reg.query("MATCH (t:Team {id:'team-t'}) SET t.tier='free'")
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{iid}/accept")
        assert r.status_code == 402
        detail = r.json()["detail"]
        assert "free team" in detail["message"]
        assert detail["code"] == "tier_required"
        assert detail["feature"] == "team_join"

    def test_free_capped_invitee_paid_team_ok(self, client, reg):
        """#1875/#1877: joining a SUBSCRIBED team is always allowed."""
        _seed_team_with_owner(reg, "team-own-free", tier="free", owner=_U_BOB)
        _seed_team_with_owner(reg, "team-pro", tier="pro")
        r = client.post("/v1/invites",
                        json={"org_id": "team-pro", "email": "bob@example.com"})
        assert r.status_code == 200, r.text
        iid = r.json()["invite_id"]
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{iid}/accept")
        assert r.status_code == 200, r.text


# ═══════════════════════════════════════════════════════════════════════════════
# #1908 — expired-invite ghost-membership cleanup (expiry path + backfill)
# ═══════════════════════════════════════════════════════════════════════════════


class TestExpiredInviteGhostCleanup:
    """#1908: an expired invite must not leave a permanent invite-{iid}
    ghost in list_members. Covers the accept expiry path (token + by-id),
    the cleanup_expired_invitations sweep, and the one-time backfill sweep
    for pre-#1880 ghosts (idempotent, dry-run safe)."""

    def _ghost_rows(self, client, org_id="team-t"):
        r = client.get(f"/v1/organizations/{org_id}/members")
        assert r.status_code == 200, r.text
        return [m for m in r.json() if m["user_id"].startswith("invite-")]

    def _mint(self, client, reg, org_id="team-t", email="bob@example.com"):
        _seed_team_with_owner(reg, org_id)
        r = client.post("/v1/invites",
                        json={"org_id": org_id, "email": email})
        assert r.status_code == 200, r.text
        return r.json()

    def _expire(self, reg, iid):
        reg.query(
            "MATCH (i:Invitation {id:$id}) SET i.expires_at = $exp",
            params={"id": iid, "exp": "2020-01-01T00:00:00+00:00"},
        )

    def test_token_accept_expired_cleans_ghost(self, client, reg):
        """#1908: the token-branch expiry 400 must delete the fake row —
        previously the 400 fired BEFORE _delete_fake_invite_membership, so
        the ghost survived forever."""
        inv = self._mint(client, reg)
        assert len(self._ghost_rows(client)) == 1  # pending placeholder
        self._expire(reg, inv["invite_id"])
        _as_user(_U_BOB, "bob@example.com")
        r = client.post("/v1/invites/accept", json={"token": inv["token"]})
        assert r.status_code == 400
        assert "expired" in r.json()["detail"]
        _as_user(_U1, "owner@example.com")  # members list is owner/admin-only
        assert self._ghost_rows(client) == [], \
            "expired token accept must clean the ghost row"

    def test_by_id_accept_expired_cleans_ghost(self, client, reg):
        """#1908: _registry_accept_by_id's expiry 400 must also delete the
        fake row (same pre-delete 400 ordering bug as the token branch)."""
        inv = self._mint(client, reg)
        assert len(self._ghost_rows(client)) == 1
        self._expire(reg, inv["invite_id"])
        _as_user(_U_BOB, "bob@example.com")
        r = client.post(f"/v1/invites/pending/{inv['invite_id']}/accept")
        assert r.status_code == 400
        assert "expired" in r.json()["detail"]
        _as_user(_U1, "owner@example.com")
        assert self._ghost_rows(client) == [], \
            "expired by-id accept must clean the ghost row"


    def _seed_pre_1880_ghost(self, reg, iid, email, **inv_props):
        """Pre-#1880 fake row + backing Invitation node (no live cleanup
        path — the ghost is permanent without the backfill sweep).
        inv_props are extra Invitation properties (e.g. accepted_at/status)."""
        props = ", ".join(f"{k}:'{v}'" for k, v in inv_props.items())
        reg.query(
            f"CREATE (i:Invitation {{id:'{iid}', org_id:'team-t', "
            f"email:'{email}', role:'member', "
            f"expires_at:'2099-01-01T00:00:00+00:00'"
            + (f", {props}" if props else "") + "})",
        )
        _seed_membership(reg, "team-t", f"invite-{iid}", "member",
                         status="invited")

    def test_backfill_sweep_clears_pre_existing_ghosts(
            self, quiesced_invite_ghost_sweep, client, reg):
        """#1908 (backfill): the one-time sweep deletes pre-#1880 invite-*
        Membership rows whose Invitation is consumed (accepted_at set),
        expired, or revoked — and orphaned rows with no Invitation node —
        while keeping the legit pending placeholder. Idempotent: a second
        run finds nothing to delete."""
        minted = self._mint(client, reg)  # seeds team-t + legit pending → survives
        # consumed (accepted_at set, unexpired — only the consumed signal catches it)
        self._seed_pre_1880_ghost(
            reg, "inv-consumed", "a@example.com", accepted_at="2020-01-01T00:00:00+00:00")
        # expired (expires_at past, still pending)
        reg.query(
            "CREATE (i:Invitation {id:'inv-expired', org_id:'team-t', "
            "email:'b@example.com', role:'member', accepted_at:null, "
            "status:'pending', expires_at:'2020-01-01T00:00:00+00:00'})",
        )
        _seed_membership(reg, "team-t", "invite-inv-expired", "member",
                         status="invited")
        # revoked
        self._seed_pre_1880_ghost(reg, "inv-revoked", "c@example.com",
                                  status="revoked")
        # orphaned fake row (no Invitation node)
        _seed_membership(reg, "team-t", "invite-inv-orphan", "member",
                         status="invited")
        assert len(self._ghost_rows(client)) == 5  # 4 ghosts + 1 placeholder
        sdk = TortoiseSDK(namespace="registry")
        result = sdk._sweep_invite_ghost_memberships()
        assert result["found"] == 5
        assert result["ghosts"] == 4
        assert result["deleted"] == 4
        _as_user(_U1, "owner@example.com")
        rows = self._ghost_rows(client)
        assert len(rows) == 1, "pending placeholder must survive the sweep"
        assert rows[0]["user_id"] == f"invite-{minted['invite_id']}"
        # idempotent
        result2 = sdk._sweep_invite_ghost_memberships()
        assert result2["found"] == 1
        assert result2["ghosts"] == 0
        assert result2["deleted"] == 0

    def test_backfill_sweep_dry_run_no_writes(self, quiesced_invite_ghost_sweep,
                                              client, reg):
        """#1908: --dry-run equivalent reports ghosts without deleting."""
        _seed_team_with_owner(reg, "team-t")
        self._seed_pre_1880_ghost(
            reg, "inv-consumed", "a@example.com", accepted_at="2020-01-01T00:00:00+00:00")
        sdk = TortoiseSDK(namespace="registry")
        result = sdk._sweep_invite_ghost_memberships(dry_run=True)
        assert result["ghosts"] == 1
        assert result["deleted"] == 0
        _as_user(_U1, "owner@example.com")
        assert len(self._ghost_rows(client)) == 1, "dry-run must not write"
        # a real sweep then clears it
        sdk._sweep_invite_ghost_memberships()
        assert self._ghost_rows(client) == []


# ═══════════════════════════════════════════════════════════════════════════════
# #1890 — expiry is a DERIVED terminal state (re-mint after expiry + live sweep)
# ═══════════════════════════════════════════════════════════════════════════════


class TestExpiredInviteReMint:
    """#1890: #1908 cleaned the ghost on every path that RUNS (an accept
    attempt, ``cleanup_expired_invitations``, the one-off backfill script).
    It left the mint dup-check answering "is there a live invite for this
    email?" from the stored ``status`` — a field that only the caller-less
    sweep ever writes to ``'expired'``. So an invite whose ``expires_at``
    has passed still 409'd a re-invite forever, and its placeholder ghost
    stayed in ``list_members`` until a human ran the script. Expiry is
    DERIVED from ``expires_at``; the read paths must derive it."""

    def _ghost_rows(self, client, org_id="team-t"):
        r = client.get(f"/v1/organizations/{org_id}/members")
        assert r.status_code == 200, r.text
        return [m for m in r.json() if m["user_id"].startswith("invite-")]

    def _mint(self, client, reg, org_id="team-t", email="bob@example.com"):
        _seed_team_with_owner(reg, org_id)
        r = client.post("/v1/invites",
                        json={"org_id": org_id, "email": email})
        assert r.status_code == 200, r.text
        return r.json()

    def _expire(self, reg, iid):
        """Advance expires_at into the past, leaving ``status`` untouched —
        exactly what production does (nothing flips the status live)."""
        reg.query(
            "MATCH (i:Invitation {id:$id}) SET i.expires_at = $exp",
            params={"id": iid, "exp": "2020-01-01T00:00:00+00:00"},
        )

    def _legacy_ghost(self, reg, iid, email, **inv_props):
        """Pre-#1880 shape: a fake placeholder row + a backing Invitation
        node with no live cleanup path."""
        props = ", ".join(f"{k}:'{v}'" for k, v in inv_props.items())
        reg.query(
            f"CREATE (i:Invitation {{id:'{iid}', org_id:'team-t', "
            f"email:'{email}', role:'member', "
            f"expires_at:'2099-01-01T00:00:00+00:00'"
            + (f", {props}" if props else "") + "})",
        )
        _seed_membership(reg, "team-t", f"invite-{iid}", "member",
                         status="invited")

    def test_remint_after_expiry_succeeds(self, client, reg):
        """Indicator 2: an EXPIRED invite is dead — re-inviting the same
        email must mint, not 409 forever."""
        inv = self._mint(client, reg)
        self._expire(reg, inv["invite_id"])
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 200, (
            "an expired invite must not block a re-invite — the dup-check "
            f"must derive expiry from expires_at, not the status stamp (got "
            f"{r.status_code}: {r.text})")
        assert r.json()["invite_id"] != inv["invite_id"]

    def test_remint_after_expiry_sweeps_the_expired_placeholder(
            self, quiesced_invite_ghost_sweep, client, reg):
        """Indicator 1 (live): the re-mint itself is the terminal-state
        sweep for that email — the expired invite's placeholder must not
        survive beside the new one.

        ⛔ ``quiesced_invite_ghost_sweep`` is LOAD-BEARING, not decoration:
        ``self._expire`` moves ``expires_at`` into the past, which makes the
        placeholder sweep-eligible, so the boot/hourly retention task may
        delete it before the pre-remint assert runs — the arm then reds
        ``assert 0 == 1`` on a tree with no defect (#10737 `test (b)`, run
        41722551813). The arm is about the RE-MINT sweeping, not about the
        background task, so the background task is pinned off.
        """
        inv = self._mint(client, reg)
        self._expire(reg, inv["invite_id"])
        assert len(self._ghost_rows(client)) == 1
        remint = client.post("/v1/invites",
                             json={"org_id": "team-t",
                                   "email": "bob@example.com"})
        assert remint.status_code == 200, remint.text
        rows = self._ghost_rows(client)
        assert [m["user_id"] for m in rows] == \
            [f"invite-{remint.json()['invite_id']}"], (
                "the expired invite's placeholder must be swept by the "
                f"re-mint, got {rows}")

    def test_remint_sweeps_legacy_terminal_placeholders(
            self, quiesced_invite_ghost_sweep, client, reg):
        """Indicator 1 (legacy ghosts): placeholders left by invites that
        reached a terminal state BEFORE #1880 shipped are swept when the
        email is re-invited — accepted, revoked and expired alike."""
        _seed_team_with_owner(reg, "team-t")
        # the email's OWN expired invite (the one being re-minted)
        reg.query(
            "CREATE (i:Invitation {id:'inv-exp', org_id:'team-t', "
            "email:'bob@example.com', role:'member', accepted_at:null, "
            "status:'pending', expires_at:'2020-01-01T00:00:00+00:00'})",
        )
        _seed_membership(reg, "team-t", "invite-inv-exp", "member",
                         status="invited")
        # plus pre-#1880 ghosts for the same email: consumed and revoked
        self._legacy_ghost(reg, "inv-consumed", "bob@example.com",
                           accepted_at="2020-01-01T00:00:00+00:00")
        self._legacy_ghost(reg, "inv-revoked", "bob@example.com",
                           status="revoked")
        assert len(self._ghost_rows(client)) == 3
        remint = client.post("/v1/invites",
                             json={"org_id": "team-t",
                                   "email": "bob@example.com"})
        assert remint.status_code == 200, remint.text
        rows = self._ghost_rows(client)
        assert [m["user_id"] for m in rows] == \
            [f"invite-{remint.json()['invite_id']}"], (
                "every terminal placeholder for the re-invited email must be "
                f"swept, got {rows}")

    def test_a_live_pending_invite_still_409s(self, client, reg):
        """The sweep must not over-reach: a still-pending, unexpired invite
        keeps its placeholder AND keeps the 409."""
        inv = self._mint(client, reg)
        r = client.post("/v1/invites",
                        json={"org_id": "team-t", "email": "bob@example.com"})
        assert r.status_code == 409
        rows = self._ghost_rows(client)
        assert [m["user_id"] for m in rows] == [f"invite-{inv['invite_id']}"]


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8582: the deterministic refusal pin for this module's client seams.

    No load and no wait: the bound is forced to 0 s, so the refusal comes from
    the REAL ``WaitBoundMiddleware``. ``POST /v1/invites`` is not exempt, and
    the seam converts the refusal before the caller's own status assertion sees
    it. The plain-client control is the non-vacuity leg — it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if
    the route is ever exempted (the middleware stops refusing, so the
    control's 504 assertion fails).
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/invites")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post("/v1/invites", json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post("/v1/invites", json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/invites answered" in message
