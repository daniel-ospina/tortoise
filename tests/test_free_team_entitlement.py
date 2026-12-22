"""#1877 — the per-person "one free team" entitlement.

Covers both control-plane lanes:
- Supabase lane: the count_active_free_memberships helper + the POST
  /v1/organizations gate matrix + the onboarding re-entry guard (FakeControlPlane,
  zero network — mirrors tests/test_writer_inventory.py).
- Registry lane: the tier='free' proxy helper + the gate ordering (429 →
  replay → 402) against the embedded registry (mirrors test_invites_http.py).

UX-research note: this is backend-only — no user-facing surface in this
file (the dashboard gate-on-click UX is covered by the e2e suite).
"""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests._verdict import verdict_async_client, verdict_client
from tests.fake_control_plane import FakeControlPlane
from tests.test_supabase_control import FREE_TEAM, _membership_row
from tortoise.hosted_api import app, get_current_user
from tortoise.quota import with_limit_contact

_USER1 = "9f2c1a40-0000-4a00-8000-000000000001"
# #2789: the blocked payload is STRUCTURED now (the old bare "Create another
# team requires a paid plan" string is gone). The dashboard renders the
# three-option dialog from `code` — never from the message text.
#
# #5425: the message now carries the customer contact route, so this pin is the
# SENTENCE PREFIX plus the shared suffix rather than the bare sentence. It was a
# shape restatement, not a client contract — the line above is exactly why: no
# client reads it. Keeping the prefix asserted still catches the payload losing
# its wording, and the suffix assertion catches the route disappearing.
_CAP_CODE = "one_free_org_limit"
# Built through the SEAM, not by hand: the seam terminates the sentence (this
# base has no final stop), so a hand-concatenation here would pin a string the
# server never sends.
_CAP_MSG = with_limit_contact("You can only have one free organization")


def _assert_capped(detail, *, org_id: str | None = None) -> None:
    """Assert the #2789 one-free-org 402 payload shape."""
    assert isinstance(detail, dict), detail
    assert detail["code"] == _CAP_CODE
    assert detail["message"] == _CAP_MSG
    assert "org_id" in detail
    if org_id is not None:
        assert detail["org_id"] == org_id


def _count_free(user_id: str) -> int:
    """#1954: the entitlement helper is async (the TOCTOU read window) —
    sync test callers wrap it in asyncio.run."""
    import asyncio as _a

    from tortoise.hosted_api import _count_active_free_memberships
    return _a.run(_count_active_free_memberships(user_id))


# ── Supabase lane ───────────────────────────────────────────────────────────


@pytest.fixture
def fake() -> FakeControlPlane:
    cp = FakeControlPlane()
    cp.seed("organizations", [dict(FREE_TEAM)])
    return cp


@pytest.fixture
def supabase_env(monkeypatch, fake) -> FakeControlPlane:
    import tortoise.supabase_control as sc
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    return fake


def _close_keepalive_anchors(module) -> None:
    """Deterministically close every keepalive anchor (SHUTDOWN SAVE).

    #2090: replaces the clear-without-close leak (each eviction shut the
    redislite daemon down mid-test → 403). # mirrors
    tests/test_hosted_api.py:144-153 — keep in sync.
    """
    for ns in list(module._FALLBACK_KEEPALIVE):
        anchor = module._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            try:  # noqa: SIM105  (mirrors tests/test_hosted_api.py:149)
                anchor.close()
            except Exception:
                pass


@pytest.fixture
def client(monkeypatch, supabase_env):
    """TestClient in Supabase mode with a temp embedded DB (the gate's
    graph mint touches the SDK anchor)."""
    import tortoise.hosted_api as ha_mod
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "inv.db")
        _orig = ha_mod.TortoiseSDK.__init__
        _fallback = ha_mod._FALLBACK_KEEPALIVE

        def _patched(self, db_path_arg=None, *, namespace=None, **kwargs):
            _orig(self, db_path, namespace=namespace)

        ha_mod.TortoiseSDK.__init__ = _patched
        ha_mod._FALLBACK_KEEPALIVE.clear()
        # #1950: pin TORTOISE_DB_PATH to the SAME temp DB the patched init
        # forces, so _make_sdk's keepalive anchor path matches and the anchor
        # is REUSED instead of evicted + closed on every registry access (each
        # eviction shut the redislite daemon down mid-test, losing the seed
        # between this fixture's write and the gate read → 403).
        os.environ["TORTOISE_DB_PATH"] = db_path
        try:
            with verdict_client(app) as tc:
                yield tc, supabase_env
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            ha_mod.TortoiseSDK.__init__ = _orig
            _close_keepalive_anchors(ha_mod)  # replaces clear() — close-before-clear
            app.dependency_overrides.clear()


@pytest.fixture
def user_client(client):
    tc, fake = client
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": _USER1, "email": "owner@example.com"}
    return tc, fake


def _seed_team(fake, org_id: str, tier: str = "free",
               subscription_status=None) -> None:
    fake.seed("organizations", [dict(FREE_TEAM, id=org_id, name=org_id, tier=tier,
                             subscription_status=subscription_status)])


def _seed_membership(fake, org_id: str, status: str = "active",
                     user_id: str = _USER1) -> None:
    fake.seed("org_memberships",
              [_membership_row(user_id=user_id, org_id=org_id,
                               status=status)])


class TestCountActiveFreeMemberships:
    def test_free_team_counted(self, fake):
        from tortoise.supabase_control import count_active_free_memberships
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        assert count_active_free_memberships(fake, _USER1) == 1

    def test_paid_team_not_counted(self, fake):
        from tortoise.supabase_control import count_active_free_memberships
        _seed_team(fake, "team-paid", tier="pro", subscription_status="active")
        _seed_membership(fake, "team-paid")
        assert count_active_free_memberships(fake, _USER1) == 0

    def test_past_due_trialing_not_counted(self, fake):
        """The active set is {active, past_due, trialing} — a paying-but-
        past-due team is NOT a free slot (review P2: a truncated set would
        silently 402 paying users)."""
        from tortoise.supabase_control import count_active_free_memberships
        for status in ("past_due", "trialing"):
            _seed_team(fake, f"team-{status}", tier="pro",
                       subscription_status=status)
            _seed_membership(fake, f"team-{status}")
        assert count_active_free_memberships(fake, _USER1) == 0

    def test_removed_membership_excluded(self, fake):
        from tortoise.supabase_control import count_active_free_memberships
        _seed_team(fake, "team-removed")
        _seed_membership(fake, "team-removed", status="removed")
        assert count_active_free_memberships(fake, _USER1) == 0

    def test_dangling_membership_skipped(self, fake):
        """A membership whose team row is missing (the #302 soft-delete
        sweep) must be skipped — not counted, never a 500."""
        from tortoise.supabase_control import count_active_free_memberships
        _seed_membership(fake, "team-purged")
        assert count_active_free_memberships(fake, _USER1) == 0

    def test_non_uuid_user_id_returns_0(self, fake):
        """#1719 shape-gate: a non-UUID would 22P02 → PostgREST 500 if it
        reached a user_id eq filter — return 0 without querying."""
        from tortoise.supabase_control import count_active_free_memberships
        _seed_team(fake, "team-free-b")
        _seed_membership(fake, "team-free-b")
        assert count_active_free_memberships(fake, "reg-abc123") == 0


class TestOwnedFreeOrgIds:
    """#2789: the OWNERSHIP-scoped twin. `count_active_free_memberships`
    (the #1877 helper) is deliberately unchanged — invite-join gates read it."""

    def test_owner_of_free_org_counted(self, fake):
        from tortoise.supabase_control import (
            count_owned_free_orgs,
            owned_free_org_ids,
        )
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        assert owned_free_org_ids(fake, _USER1) == ["team-free-a"]
        assert count_owned_free_orgs(fake, _USER1) == 1

    def test_collaborator_not_counted(self, fake):
        """THE #2789 fix: membership without ownership owns nothing."""
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-free-a")
        fake.seed("org_memberships", [
            _membership_row(user_id=_USER1, org_id="team-free-a",
                            role="member")])
        assert owned_free_org_ids(fake, _USER1) == []

    def test_admin_not_counted(self, fake):
        """Only `owner` counts — an org admin is not the owner of the
        allowance-consuming org."""
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-free-a")
        fake.seed("org_memberships", [
            _membership_row(user_id=_USER1, org_id="team-free-a",
                            role="admin")])
        assert owned_free_org_ids(fake, _USER1) == []

    def test_owner_of_paid_org_not_counted(self, fake):
        from tortoise.supabase_control import owned_free_org_ids
        for status in ("active", "past_due", "trialing"):
            _seed_team(fake, f"team-{status}", tier="pro",
                       subscription_status=status)
            _seed_membership(fake, f"team-{status}")
        assert owned_free_org_ids(fake, _USER1) == []

    def test_pending_payment_excluded(self, fake):
        """Rules table: an org in pending_payment is excluded from the count
        (it is not real yet — no graph, no keys)."""
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-pending", subscription_status="pending_payment")
        _seed_membership(fake, "team-pending")
        assert owned_free_org_ids(fake, _USER1) == []

    def test_removed_membership_excluded(self, fake):
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-removed")
        _seed_membership(fake, "team-removed", status="removed")
        assert owned_free_org_ids(fake, _USER1) == []

    def test_dangling_membership_skipped(self, fake):
        """A membership whose team row is missing (the #302 soft-delete
        sweep) must be skipped — not counted, never a 500."""
        from tortoise.supabase_control import owned_free_org_ids
        _seed_membership(fake, "team-purged")
        assert owned_free_org_ids(fake, _USER1) == []

    def test_non_uuid_user_id_returns_empty(self, fake):
        """#1719 shape gate: a non-UUID user_id must not 22P02 → 500."""
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        assert owned_free_org_ids(fake, "reg-abc123") == []

    def test_other_users_membership_not_counted(self, fake):
        from tortoise.supabase_control import owned_free_org_ids
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a",
                         user_id="9f2c1a40-0000-4a00-8000-000000000099")
        assert owned_free_org_ids(fake, _USER1) == []

    def test_legacy_membership_helper_unchanged_for_collaborators(self, fake):
        """#2789 out-of-scope guard: the invite-join gates read the
        membership-scoped helper, so it must still count a collaborator."""
        from tortoise.supabase_control import (
            count_active_free_memberships,
            owned_free_org_ids,
        )
        _seed_team(fake, "team-free-a")
        fake.seed("org_memberships", [
            _membership_row(user_id=_USER1, org_id="team-free-a",
                            role="member")])
        assert count_active_free_memberships(fake, _USER1) == 1
        assert owned_free_org_ids(fake, _USER1) == []


class TestCreateTeamEntitlement:
    def test_zero_teams_200(self, user_client):
        tc, _fake = user_client
        r = tc.post("/v1/organizations", json={"name": "first"})
        assert r.status_code == 200, r.text

    def test_free_text_display_name_accepted_and_controls_rejected(self, user_client):
        """#16812: POST /v1/organizations uses the shared free-text org
        display-name rule (apostrophes/punctuation/Unicode accepted; controls,
        over-length rejected)."""
        from tortoise.hosted_api import app, get_current_user

        tc, _fake = user_client
        # vary the authenticated user id per name so each create gets a fresh
        # one-free-org allowance without touching the fake's internals
        names = ("Ben O'Hara", "Ben O\u2019Hara", "\u00d3 h\u00c1ra & Co.",
                 "Acme, Inc.")
        try:
            for i, name in enumerate(names):
                app.dependency_overrides[get_current_user] = lambda i=i: {
                    "user_id": f"9f2c1a40-0000-4a00-8000-0000000010{i:02d}",
                    "email": f"owner{i}@example.com",
                }
                r = tc.post("/v1/organizations", json={"name": name})
                assert r.status_code == 200, (name, r.text)
                assert r.json()["name"] == name
        finally:
            app.dependency_overrides[get_current_user] = lambda: {
                "user_id": _USER1, "email": "owner@example.com"}
        for bad in ("Bad\x00Name", "line\nbreak", "A" * 65):
            r = tc.post("/v1/organizations", json={"name": bad})
            assert r.status_code == 422, (bad, r.text)

    def test_all_paid_200(self, user_client):
        tc, fake = user_client
        _seed_team(fake, "team-paid", tier="pro", subscription_status="active")
        _seed_membership(fake, "team-paid")
        r = tc.post("/v1/organizations", json={"name": "second"})
        assert r.status_code == 200, r.text  # the new team is the 1 free slot

    def test_one_free_402(self, user_client):
        tc, fake = user_client
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        r = tc.post("/v1/organizations", json={"name": "second"})
        assert r.status_code == 402
        # #2789: structured, and it names the owned free org the dialog's
        # "Upgrade current organization" action must target.
        _assert_capped(r.json()["detail"], org_id="team-free-a")

    def test_collaborator_only_can_create(self, user_client):
        """#2789 — THE regression that motivated the issue: a user who merely
        accepted an invite into someone else's FREE org owns nothing, so their
        own free org must be allowed. The pre-#2789 membership-scoped heuristic
        blocked exactly this user."""
        tc, fake = user_client
        _seed_team(fake, "team-someone-elses")
        fake.seed("org_memberships", [
            _membership_row(user_id=_USER1, org_id="team-someone-elses",
                            role="member")])
        # the legacy membership-scoped helper still counts it (invite-gate
        # semantics are deliberately unchanged — #2789 out-of-scope list)
        from tortoise.supabase_control import count_active_free_memberships
        assert count_active_free_memberships(fake, _USER1) == 1
        r = tc.post("/v1/organizations", json={"name": "my-own-org"})
        assert r.status_code == 200, r.text

    def test_pending_payment_owner_can_still_create_free(self, user_client):
        """#2789 rules table: an org in pending_payment is not real yet — it is
        excluded from the count, so it does not consume the allowance."""
        tc, fake = user_client
        _seed_team(fake, "team-pending", subscription_status="pending_payment")
        _seed_membership(fake, "team-pending")
        r = tc.post("/v1/organizations", json={"name": "fresh"})
        assert r.status_code == 200, r.text

    def test_list_teams_carries_subscription_status(self, user_client):
        """#2789: the client pre-check mirrors the server rule from the teams
        list — role + subscription_status must ride every row."""
        tc, fake = user_client
        _seed_team(fake, "team-paid", tier="pro", subscription_status="active")
        _seed_membership(fake, "team-paid")
        r = tc.get("/v1/organizations")
        assert r.status_code == 200, r.text
        rows = [t for t in r.json() if t["org_id"] == "team-paid"]
        assert rows and rows[0]["role"] == "owner"
        assert rows[0]["subscription_status"] == "active"

    def test_free_plus_paid_402(self, user_client):
        """free+paid → 402: the new team would start Free → 2 free orgs."""
        tc, fake = user_client
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        _seed_team(fake, "team-paid", tier="pro", subscription_status="active")
        _seed_membership(fake, "team-paid")
        r = tc.post("/v1/organizations", json={"name": "third"})
        assert r.status_code == 402
        _assert_capped(r.json()["detail"], org_id="team-free-a")

    def test_same_name_as_other_tenant_free_capped_402(self, user_client):
        """#16821: another tenant's same-named org is not a collision; the
        free-capped caller is refused by the entitlement gate (402), not 409."""
        tc, fake = user_client
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        fake.seed("organizations", [dict(FREE_TEAM, id="t-dup", name="acme")])
        r = tc.post("/v1/organizations", json={"name": "acme"})
        assert r.status_code == 402
        _assert_capped(r.json()["detail"], org_id="team-free-a")

    def test_rate_limit_429_first(self, user_client):
        tc, fake = user_client
        since = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        for i in range(3):
            _seed_team(fake, f"team-{i}")
            fake.seed("org_memberships", [
                _membership_row(user_id=_USER1, org_id=f"team-{i}",
                                role="owner", created_at=since)])
        r = tc.post("/v1/organizations", json={"name": "fourth"})
        assert r.status_code == 429

    def test_onboarding_patch_cannot_reset_team_created(self, team_client_factory):
        """#1877 security P1: the re-entry guard is SERVER-authoritative —
        a PATCH resetting team_created:false must not re-open the
        unlimited-free-sub-team bypass."""
        from tortoise.hosted_api import get_current_org_session, get_current_org_session_ungated
        tc, _fake = team_client_factory
        dep = dict(FREE_TEAM, org_id="team-free-001", tier="free",
                   session_user_id=_USER1)
        app.dependency_overrides[get_current_org_session] = lambda: dict(dep)
        app.dependency_overrides[get_current_org_session_ungated] = lambda: dict(dep)
        r1 = tc.post("/v1/onboarding/team", json={"name": "subteam"})
        assert r1.status_code == 200, r1.text
        # attempt the client reset via the PATCH surface
        rp = tc.patch("/v1/onboarding/state", json={"org_created": False})
        assert rp.status_code == 200, rp.text
        r2 = tc.post("/v1/onboarding/team", json={"name": "subteam2"})
        assert r2.status_code == 409, "the guard must survive a PATCH reset attempt"

    def test_onboarding_second_call_409(self, team_client_factory):
        """P0 re-entry guard (review P0 fix): the wizard creates the
        sub-team ONCE. A second call through the PRODUCTION-SHAPED
        dependency (no fabricated onboarding_state — the dep dict never
        carries it) reads the PERSISTED team_created state and 409s — no
        unlimited free sub-team minting via this endpoint."""
        from tortoise.hosted_api import get_current_org_session
        tc, _fake = team_client_factory
        app.dependency_overrides[get_current_org_session] = lambda: dict(
            FREE_TEAM, org_id="team-free-001", tier="free",
            session_user_id=_USER1)
        r1 = tc.post("/v1/onboarding/team", json={"name": "subteam"})
        assert r1.status_code == 200, r1.text
        r2 = tc.post("/v1/onboarding/team", json={"name": "subteam2"})
        assert r2.status_code == 409
        assert "already created" in r2.json()["detail"]

    def test_onboarding_free_capped_first_call_402(self, team_client_factory):
        """#2323: the person-level #1877 entitlement now binds the onboarding
        lane — a free user who already holds an org (>=1 active free
        membership) cannot mint a second org through POST /v1/onboarding/team.
        Reaches the count-402 parity of POST /v1/organizations (lane-uniform)."""
        from tortoise.hosted_api import get_current_org_session
        tc, fake = team_client_factory
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        app.dependency_overrides[get_current_org_session] = lambda: dict(
            FREE_TEAM, org_id="team-parent-001", tier="free",
            session_user_id=_USER1)
        r = tc.post("/v1/onboarding/team", json={"name": "subteam"})
        assert r.status_code == 402, r.text
        # #2789: the onboarding-lane twin returns the SAME structured code.
        _assert_capped(r.json()["detail"], org_id="team-free-a")
        # no mint: the lane never ran — the free-membership count is unchanged
        assert _count_free(_USER1) == 1

    def test_onboarding_paid_through_200(self, team_client_factory):
        """#2323: a subscriber's memberships are NOT free slots — the paid
        org-B door survives (the former 'sanctioned second team for Q5'
        path, now entitlement-gated like POST /v1/organizations)."""
        from tortoise.hosted_api import get_current_org_session
        tc, fake = team_client_factory
        _seed_team(fake, "team-paid", tier="pro", subscription_status="active")
        _seed_membership(fake, "team-paid")
        app.dependency_overrides[get_current_org_session] = lambda: dict(
            FREE_TEAM, org_id="team-parent-001", tier="free",
            session_user_id=_USER1)
        r = tc.post("/v1/onboarding/team", json={"name": "subteam"})
        assert r.status_code == 200, r.text

    def test_onboarding_marker_409_before_count_402(self, team_client_factory):
        """#2323: order pinned marker-409 (anti-re-entry) → count-402 — a
        free user whose one-shot marker is armed gets 409, never 402."""
        from tortoise.hosted_api import (
            _update_onboarding_state,
            get_current_org_session,
        )
        tc, fake = team_client_factory
        _seed_team(fake, "team-free-a")
        _seed_membership(fake, "team-free-a")
        dep = dict(FREE_TEAM, org_id="team-parent-001", tier="free",
                   session_user_id=_USER1)
        # arm the marker directly (as the lane does post-mint) — the parent
        # row must exist for the onboarding_state write to land.
        _seed_team(fake, "team-parent-001")
        _update_onboarding_state("team-parent-001", org_created=True)
        app.dependency_overrides[get_current_org_session] = lambda: dict(dep)
        r = tc.post("/v1/onboarding/team", json={"name": "subteam"})
        assert r.status_code == 409
        assert "already created" in r.json()["detail"]


class TestCrossLaneFreeOrgInvariant:
    """#2810 — the cross-lane invariant the issue asks for.

    "One free organization per person" is enforced through ONE chokepoint
    (`hosted_api._assert_free_org_allowance`), consulted by every lane that can
    result in a new owned free org: `POST /v1/organizations` (both
    control-plane lanes), `POST /v1/onboarding/team`, and the two anon-claim
    lanes. The two remaining org-owning lanes were declared
    invariant-preserving in #2789 and are pinned here rather than merely
    believed: `POST /v1/register` (idempotent on email — this file) and
    `supabase/functions/tenant-provision` (deterministic per-user org id —
    pinned at runtime in `tests/test_tenant_provision_server_only.mjs`).
    """

    def test_register_twice_with_the_same_email_mints_one_org(self, client,
                                                              monkeypatch):
        """`POST /v1/register` is a second org-MINTING lane; its idempotency
        (email-keyed, `409 already_registered`) is what keeps one person from
        accumulating orgs there. Two calls ⇒ ONE org row."""
        monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
        tc, fake = client
        body = {"email": "repeat@example.com", "password": "password123"}
        r1 = tc.post("/v1/register", json=body)
        assert r1.status_code == 200, r1.text
        r2 = tc.post("/v1/register", json=body)
        assert r2.status_code == 409, r2.text
        assert r2.json()["detail"]["message"] == "already_registered"
        rows = [o for o in fake.tables.get("organizations", [])
                if o.get("email") == "repeat@example.com"]
        assert len(rows) == 1, rows


# ── Registry lane (selfhost) ────────────────────────────────────────────────


@pytest.fixture
def reg_client(monkeypatch):
    """Client in REGISTRY mode with a temp embedded registry db."""
    import tortoise.hosted_api as ha_mod
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "reg.db")
        _orig = ha_mod.TortoiseSDK.__init__
        _fallback = ha_mod._FALLBACK_KEEPALIVE

        def _patched(self, db_path_arg=None, *, namespace=None, **kwargs):
            _orig(self, db_path, namespace=namespace)

        ha_mod.TortoiseSDK.__init__ = _patched
        ha_mod._FALLBACK_KEEPALIVE.clear()
        # #1950: pin TORTOISE_DB_PATH (see client fixture) — the anchor is
        # reused, not evicted, on every registry access.
        os.environ["TORTOISE_DB_PATH"] = db_path
        try:
            with verdict_client(app) as tc:
                # #2090: the dropped _make_sdk SDK below is benign — the same
                # call's anchor eagerly holds a connection (count >= 2 at GC →
                # disconnect-only, never NOSAVE).
                reg = ha_mod._make_sdk(namespace="registry")._get_registry()
                yield tc, reg
        finally:
            os.environ.pop("TORTOISE_DB_PATH", None)
            ha_mod.TortoiseSDK.__init__ = _orig
            _close_keepalive_anchors(ha_mod)  # replaces clear() — close-before-clear
            app.dependency_overrides.clear()


def _reg_seed(reg, org_id: str, tier: str = "free"):
    reg.query(
        "CREATE (t:Team {id:$id, name:$id, tier:$tier})",
        params={"id": org_id, "tier": tier},
    )


def _reg_member(reg, org_id: str, user_id: str = _USER1,
                role: str = "owner"):
    reg.query(
        "CREATE (m:Membership {user_id:$uid, org_id:$tid, role:$role, "
        "status:'active', created_at:'2026-08-01T00:00:00+00:00'})",
        params={"uid": user_id, "tid": org_id, "role": role},
    )


def _owned_ids(user_id: str) -> list[str]:
    """#2789: the async ownership helper, wrapped for sync test callers."""
    import asyncio as _a

    from tortoise.hosted_api import _owned_free_org_ids
    return _a.run(_owned_free_org_ids(user_id))


class TestRegistryOwnedFreeOrgs:
    """#2789 registry (selfhost) lane: the ownership twin over Membership/
    Team nodes. `tier='free'` is the no-subscription proxy; a
    `subscription_status='pending_payment'` Team node is excluded."""

    def test_owner_of_free_team_counted(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r")
        assert _owned_ids(_USER1) == ["team-free-r"]

    def test_collaborator_not_counted(self, reg_client):
        """The motivating regression, registry lane."""
        _tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r", role="member")
        assert _owned_ids(_USER1) == []

    def test_member_role_does_not_block_create(self, reg_client):
        tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r", role="member")
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            r = tc.post("/v1/organizations", json={"name": "my-own-org"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text

    def test_owner_of_paid_team_not_counted(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-pro-r", tier="pro")
        _reg_member(reg, "team-pro-r")
        assert _owned_ids(_USER1) == []

    def test_pending_payment_excluded(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        reg.query("MATCH (t:Team {id:'team-free-r'}) "
                  "SET t.subscription_status='pending_payment'")
        _reg_member(reg, "team-free-r")
        assert _owned_ids(_USER1) == []

    def test_tierless_legacy_team_fail_closed(self, reg_client):
        """A tier-less legacy Team node counts as free (parity with the
        #1877 twin's `tier IS NULL` fail-closed branch)."""
        _tc, reg = reg_client
        reg.query("CREATE (t:Team {id:'team-legacy', name:'team-legacy'})")
        _reg_member(reg, "team-legacy")
        assert _owned_ids(_USER1) == ["team-legacy"]

    def test_blank_org_id_placeholder_skipped(self, reg_client):
        """A trigger placeholder membership (org_id='') is never an org."""
        _tc, reg = reg_client
        _reg_member(reg, "")
        assert _owned_ids(_USER1) == []

    def test_other_users_membership_not_counted(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r",
                    user_id="9f2c1a40-0000-4a00-8000-000000000099")
        assert _owned_ids(_USER1) == []


class TestRegistryEntitlement:
    def test_helper_tier_free_counted(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r")
        assert _count_free(_USER1) == 1

    def test_helper_tier_pro_not_counted(self, reg_client):
        _tc, reg = reg_client
        _reg_seed(reg, "team-pro-r", tier="pro")
        _reg_member(reg, "team-pro-r")
        assert _count_free(_USER1) == 0

    def test_create_free_capped_402_no_team_minted(self, reg_client):
        """The gate fires BEFORE team_create — assert no Team node exists."""
        tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r")
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            r = tc.post("/v1/organizations", json={"name": "blocked"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 402
        _assert_capped(r.json()["detail"], org_id="team-free-r")
        rows = reg.query("MATCH (t:Team {name:'blocked'}) RETURN count(t)").result_set
        assert rows[0][0] == 0, "no team must be minted when gated"

    def test_create_free_capped_same_name_as_other_tenant_402(self, reg_client):
        """Registry ordering: 429 → replay → 402; another tenant's same-named
        org is not a collision, so the entitlement gate answers 402."""
        tc, reg = reg_client
        _reg_seed(reg, "team-free-r")
        _reg_member(reg, "team-free-r")
        _reg_seed(reg, "t-dup", tier="free")
        reg.query("MATCH (t:Team {id:'t-dup'}) SET t.name='acme'")
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            r = tc.post("/v1/organizations", json={"name": "acme"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 402
        _assert_capped(r.json()["detail"], org_id="team-free-r")

    def test_create_team_keyless_registry(self, reg_client):
        """#1921 registry-lane parity: POST /v1/organizations provisions KEYLESS
        (mint_key=False, the create_onboarding_team #1716 shape) — no tt_
        mint, no api_key hash on the Team node, no APIKey node. The old
        default mint persisted a hash whose plaintext was never returned
        — a dead key counted against max_api_keys."""
        tc, reg = reg_client
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            r = tc.post("/v1/organizations", json={"name": "keyless"})
        finally:
            app.dependency_overrides.clear()
        assert r.status_code == 200, r.text
        body = r.json()
        assert "key" not in body  # the response never carries a key
        tid = body["org_id"]
        rows = reg.query(
            "MATCH (t:Team {id:$tid}) RETURN t.id, t.api_key",
            params={"tid": tid},
        ).result_set
        assert len(rows) == 1
        assert rows[0][1] is None  # no dead key hash on the Team node
        n_keys = reg.query(
            "MATCH (k:APIKey {org_id:$tid}) RETURN count(k)",
            params={"tid": tid},
        ).result_set[0][0]
        assert n_keys == 0  # no APIKey node minted for the team

    def test_create_membership_primed_by_team_create(self, reg_client):
        """#1877 second-model P1: the owner Membership is created INSIDE
        team_create (no post-hoc swallow) — so after a 0-team create, the
        count is primed and a SECOND create 402s. A swallowed membership
        failure would leave the team uncounted → unlimited free teams."""
        tc, reg = reg_client
        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            r1 = tc.post("/v1/organizations", json={"name": "first"})
            assert r1.status_code == 200, r1.text
            # the owner membership landed (primed the gate)
            rows = reg.query(
                "MATCH (m:Membership {user_id:$uid, status:'active'}) "
                "RETURN count(m)", params={"uid": _USER1},
            ).result_set
            assert rows[0][0] == 1, "team_create must create the owner membership"
            r2 = tc.post("/v1/organizations", json={"name": "second"})
            assert r2.status_code == 402
        finally:
            app.dependency_overrides.clear()


@pytest.fixture
def team_client_factory(client):
    tc, fake = client
    return tc, fake


# ── #1954: concurrent TOCTOU tests ─────────────────────────────────────────


@pytest.fixture(autouse=True)
def _clear_locks():
    """#1954 review P2: the memoized asyncio locks bind to the event loop
    on first CONTENDED acquisition — tests run the app under fresh
    asyncio.run loops, so clear them between tests to avoid cross-loop
    RuntimeError."""
    import tortoise.hosted_api as _ha
    _ha._ORG_CREATE_LOCKS.clear()
    yield
    _ha._ORG_CREATE_LOCKS.clear()


class TestConcurrentTeamCreationTOCTOU:
    """#1954 — the "one free team" check+provision is read-then-write:
    concurrent POST /v1/organizations (or /v1/onboarding/team) requests can all
    read count==0 (and the 429 owner-membership count sees 0 too) then all
    provision → multiple free teams. The fix is an in-process per-user
    asyncio lock (_org_create_lock) around the check+provision in every
    create_team lane + the onboarding re-entry guard.

    NOTE (review P1, honest framing): the single-process hosted lane's
    check+provision is ATOMIC today (sync control-plane calls — the
    count helper is async with an explicit yield, so the window becomes
    real the moment any await enters the lane). These tests are therefore
    OUTCOME-INVARIANT regression guards under concurrent dispatch
    (exactly one minted / the rest gated) rather than race reproducers;
    the multi-worker gap (per-process locks) is filed as a separate
    DB-constraint follow-up."""

    def test_concurrent_create_team_one_minted(self, user_client):
        _tc, fake = user_client
        import asyncio


        async def _burst():
            async with verdict_async_client(app,
                                           base_url="http://test") as ac:
                r1, r2 = await asyncio.gather(
                    ac.post("/v1/organizations", json={"name": "alpha"}),
                    ac.post("/v1/organizations", json={"name": "beta"}),
                )
                return r1, r2

        r1, r2 = asyncio.run(_burst())
        statuses = sorted((r1.status_code, r2.status_code))
        assert statuses == [200, 402], (r1.text, r2.text)
        denied = r1 if r1.status_code == 402 else r2
        _assert_capped(denied.json()["detail"])
        # exactly one team minted + exactly one owner membership (the gate
        # is primed — a third sequential create would 402 too)
        teams = fake.query("organizations")
        minted = [t for t in teams if t.get("name") in ("alpha", "beta")]
        assert len(minted) == 1, f"expected exactly one minted team: {minted}"
        mems = fake.query("org_memberships",
                          filters=[("user_id", "eq", _USER1)])
        assert len(mems) == 1, "exactly one owner membership must exist"

    def test_concurrent_create_team_one_minted_registry(self, reg_client):
        """Registry (selfhost) lane — same invariant. NOTE: the registry
        lane may run MULTI-PROCESS; the in-process lock is the single-
        process guard, DB-level enforcement is the multi-process backstop
        (documented in _org_create_lock)."""
        _tc, reg = reg_client
        import asyncio


        app.dependency_overrides[get_current_user] = lambda: {
            "user_id": _USER1, "email": "owner@example.com"}
        try:
            async def _burst():
                async with verdict_async_client(app,
                                               base_url="http://test") as ac:
                    r1, r2 = await asyncio.gather(
                        ac.post("/v1/organizations", json={"name": "gamma"}),
                        ac.post("/v1/organizations", json={"name": "delta"}),
                    )
                    return r1, r2

            r1, r2 = asyncio.run(_burst())
        finally:
            app.dependency_overrides.clear()
        statuses = sorted((r1.status_code, r2.status_code))
        assert statuses == [200, 402], (r1.text, r2.text)
        denied = r1 if r1.status_code == 402 else r2
        _assert_capped(denied.json()["detail"])
        rows = reg.query(
            "MATCH (t:Team) WHERE t.name IN ['gamma','delta'] RETURN count(t)"
        ).result_set
        assert rows[0][0] == 1, "exactly one Team node must be minted"
        rows = reg.query(
            "MATCH (m:Membership {user_id:$uid, status:'active'}) "
            "RETURN count(m)", params={"uid": _USER1},
        ).result_set
        assert rows[0][0] == 1, "exactly one owner membership must exist"

    def test_concurrent_onboarding_sub_team_one_minted(self, team_client_factory):
        """The onboarding re-entry guard is read-then-write too: a
        concurrent double-call must mint exactly ONE sub-team (second gets
        the 409 "Sub-team already created" — different names so only the
        re-entry guard can answer 409)."""
        from tortoise.hosted_api import get_current_org_session
        _tc, fake = team_client_factory
        app.dependency_overrides[get_current_org_session] = lambda: dict(
            FREE_TEAM, org_id="team-free-001", tier="free",
            session_user_id=_USER1)
        import asyncio


        try:
            async def _burst():
                async with verdict_async_client(app,
                                               base_url="http://test") as ac:
                    r1, r2 = await asyncio.gather(
                        ac.post("/v1/onboarding/team",
                                json={"name": "subalpha"}),
                        ac.post("/v1/onboarding/team",
                                json={"name": "subbeta"}),
                    )
                    return r1, r2

            r1, r2 = asyncio.run(_burst())
        finally:
            app.dependency_overrides.clear()
        statuses = sorted((r1.status_code, r2.status_code))
        assert statuses == [200, 409], (r1.text, r2.text)
        denied = r1 if r1.status_code == 409 else r2
        assert "already created" in denied.json()["detail"]
        # exactly one sub-team minted (main team-free-001 + one sub-team row)
        teams = fake.query("organizations")
        minted = [t for t in teams
                  if t.get("name") in ("subalpha", "subbeta")]
        assert len(minted) == 1, f"expected exactly one sub-team: {minted}"

    def test_lock_is_per_user(self):
        """#1954 throughput decision: the lock is keyed by user_id — the
        same user's concurrent check+provision calls serialize; different
        users do NOT share a lock (a single global lock would serialize
        every tenant's team creation)."""
        from tortoise.hosted_api import _org_create_lock
        same_a = _org_create_lock("user-a")
        same_b = _org_create_lock("user-a")
        other = _org_create_lock("user-b")
        assert same_a is same_b, "same user must share the lock"
        assert same_a is not other, "different users must not share a lock"

    def test_lock_serializes_same_user_critical_sections(self):
        """#1954 mechanism: the per-user lock actually serializes two
        overlapping critical sections for the same user (the second waits
        for the first to release). This is the red-without-lock
        discriminator: a no-op/removed lock lets the second section enter
        while the first is still inside, and the strict ordering fails."""
        import asyncio

        from tortoise.hosted_api import _org_create_lock

        async def _run():
            lock = _org_create_lock(_USER1)
            order = []

            async def holder():
                async with lock:
                    order.append("a-enter")
                    await asyncio.sleep(0.02)
                    order.append("a-exit")

            async def waiter():
                async with lock:
                    order.append("b-enter")

            await asyncio.gather(holder(), waiter())
            return order

        order = asyncio.run(_run())
        assert order == ["a-enter", "a-exit", "b-enter"], \
            f"critical sections did not serialize: {order}"


class TestAtomicProvisionBackstop:
    """#1981 — the DB-level backstop for the multi-worker lane.

    `_org_create_lock` is PER PROCESS: every control-plane statement is its own
    PostgREST transaction, so no application lock can span the read and the
    write, and a second uvicorn worker / machine has its own lock dict. The
    check therefore moved INSIDE `provision_team` (migration
    20261108000001): a cross-process advisory lock, then the SAME predicate
    re-evaluated in the write's own transaction. Its refusal is the same rule
    the Python gate enforces, so this file pins that the refusal reaches the
    client as the SAME structured 402 — a 500 here would be a regression in the
    one case the backstop exists to handle (the race the Python gate lost).

    What is NOT asserted here: the SQL decision matrix's BEHAVIOUR (which orgs
    count, which tiers/statuses gate, what is written on a refusal). That is
    `supabase/tests/0010_provisioning_rpcs.sql` §8, run by the PGlite harness —
    a Python fake would only restate the predicate a third time. The predicate's
    DECLARATION is a different question and IS pinned here, by
    `test_the_sql_predicate_is_the_python_predicate`: the SQL literal set against
    `_BILLING_ACTIVE_STATUSES`/`_PENDING_PAYMENT_STATUS`, the ownership clauses,
    and the negative space (no clause beyond the declared predicate).
    """

    _BLOCKING = "team-free-racer"

    def _rpc_refusal(self) -> RuntimeError:
        """The error `supabase_control.rpc` raises for the SQL refusal.

        Shape taken from the TRANSPORT, not invented: `rpc` wraps a >=300
        response as ``"Supabase control-plane RPC failed (<fn>): HTTP <code>:
        <body message>"``, and the body message of a RAISE EXCEPTION is its
        text.
        """
        from tortoise.hosted_api import _ONE_FREE_ORG_RPC_MARKER
        return RuntimeError(
            "Supabase control-plane RPC failed (provision_team): "
            f"HTTP 402: {_ONE_FREE_ORG_RPC_MARKER}{self._BLOCKING}")

    def test_rpc_refusal_surfaces_the_structured_402(self, user_client,
                                                     monkeypatch):
        import tortoise.supabase_control as sc
        tc, fake = user_client
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                self._rpc_refusal()))
        r = tc.post("/v1/organizations", json={"name": "racer-two"})
        assert r.status_code == 402, r.text
        # THE #2789 CONTRACT: the dialog is driven by `code`, and `org_id` names
        # the org the "Upgrade current organization" action targets.
        _assert_capped(r.json()["detail"], org_id=self._BLOCKING)
        # the refusal is atomic end-to-end: no org row was minted
        minted = [o for o in fake.query("organizations")
                  if o.get("name") == "racer-two"]
        assert minted == [], minted

    def test_rpc_refusal_drops_the_eagerly_materialized_graph(self, user_client,
                                                              monkeypatch):
        """The eager default-graph init runs BEFORE the RPC, so a DB refusal
        would otherwise strand a namespace for an org that never existed."""
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                self._rpc_refusal()))
        dropped: list[tuple] = []
        monkeypatch.setattr(ha, "_drop_org_graph",
                            lambda org_id, graph_name=None: dropped.append(
                                (org_id, graph_name)))
        r = tc.post("/v1/organizations", json={"name": "racer-three"})
        assert r.status_code == 402, r.text
        assert len(dropped) == 1, dropped
        assert dropped[0][1] == f"org_{dropped[0][0]}", dropped

    def test_an_ambiguous_rpc_failure_does_not_drop_the_graph(
            self, user_client, monkeypatch):
        """#1981 round-2 review P1 — NOT every failure may reclaim the graph.

        `provision_org` raises the SAME `RuntimeError` for a server error
        RESPONSE and for a TRANSPORT failure (`supabase_control.rpc`), and the
        control-plane client's read timeout is 5.0 s — short enough that an RPC
        which COMMITTED can still surface here as a lost response. An
        unconditional drop would then `GRAPH.DELETE` the namespace of a LIVE
        org (rows committed, `TeamMeta`/`OnboardingState` destroyed): strictly
        worse than the orphan it reclaims, and the inverse of the ordering the
        lane documents ("an orphaned graph namespace is harmless, an orphaned
        orgs row is not").

        So the drop is gated on ATTRIBUTION: a 402 (this PR's marker, raised
        before any write) or a 4xx (PostgREST's unique-violation / bad-request
        response) are server REJECTIONS that prove nothing landed. Anything else
        — a 5xx, a transport failure — is ambiguous and keeps the pre-#1981
        behaviour: the namespace survives. Nothing sweeps it in production
        (`_journal_append_product` no-ops outside a test session and
        `_sweep_team_strays` lives in `tests/_embedded.py`); what bounds the
        accumulation is the per-user org-create rate limit, and an empty leaked
        namespace is the deliberately cheaper failure mode (round-3 review, P2 —
        the first draft of this docstring named the write-ahead journal as the
        sweeper, which was fiction).
        """
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(
            sc, "provision_org",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(
                "Supabase control-plane RPC failed (provision_org): "
                "ReadTimeout('')")))
        dropped: list[tuple] = []
        monkeypatch.setattr(ha, "_drop_org_graph",
                            lambda org_id, graph_name=None: dropped.append(
                                (org_id, graph_name)))
        r = tc.post("/v1/organizations", json={"name": "racer-ambiguous"})
        assert r.status_code == 500, r.text
        assert dropped == [], (
            "an AMBIGUOUS RPC failure dropped the eagerly-materialized graph "
            "— the RPC may have committed, so this destroys a LIVE org's "
            "namespace (round-2 review P1)")

    def test_a_4xx_provision_rejection_drops_the_graph(self, user_client,
                                                      monkeypatch):
        """A 4xx server rejection proves nothing landed, so the namespace is
        genuinely unowned and must be reclaimed (#1981 round-2 review, P2).
        #16821: display names are non-unique, so the answer is the generic 500,
        not a misleading 'Organization name already exists' 409."""
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(
            sc, "provision_org",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(
                "Supabase control-plane RPC failed (provision_org): "
                "HTTP 409: duplicate key value violates unique constraint")))
        dropped: list[tuple] = []
        monkeypatch.setattr(ha, "_drop_org_graph",
                            lambda org_id, graph_name=None: dropped.append(
                                (org_id, graph_name)))
        r = tc.post("/v1/organizations", json={"name": "racer-dup"})
        assert r.status_code == 500, r.text
        assert "already exists" not in r.text.lower()
        assert len(dropped) == 1, dropped

    def test_a_failing_drop_submission_cannot_swallow_the_402(
            self, user_client, monkeypatch):
        """#1981 round-3 review P2 — the drop must not be able to fail the
        refusal.

        `_drop_org_graph` swallows its OWN errors, but the `to_thread`
        SUBMISSION is outside that (a refused executor submit, "cannot schedule
        new futures after shutdown", a cancelled task). The await used to be
        naked, so that raise replaced the structured 402 with the generic 500 —
        losing exactly the `code`-bearing refusal the dashboard dialog reads
        (#2789).
        """
        import asyncio as _asyncio

        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                self._rpc_refusal()))
        real_to_thread = _asyncio.to_thread

        def _to_thread(fn, *a, **kw):
            if fn is ha._drop_org_graph:
                raise RuntimeError(
                    "cannot schedule new futures after shutdown")
            return real_to_thread(fn, *a, **kw)

        monkeypatch.setattr(_asyncio, "to_thread", _to_thread)
        r = tc.post("/v1/organizations", json={"name": "racer-submit"})
        assert r.status_code == 402, (
            f"a failing drop SUBMISSION turned the structured refusal into "
            f"{r.status_code}: {r.text}")
        _assert_capped(r.json()["detail"], org_id=self._BLOCKING)

    def test_the_refusal_drops_the_graph_off_the_event_loop(
            self, user_client, monkeypatch):
        """#1981 review P1: the compensating drop is SYNCHRONOUS socket I/O
        (`_make_sdk` cold projection + `GRAPH.DELETE`), and the refusal is a
        BURST path — it only fires when workers raced the create, so every
        worker enters it at once. Called inline it holds the whole event loop
        for the round trip (#2988 froze every route this way for 15 minutes;
        #3773 is the removal of this class from request paths).

        The discriminator is BEHAVIOURAL, not a source grep for
        `to_thread`/`_graph_offload` (a grep passes even if the call moves
        back onto the loop): the probe records whether a loop was RUNNING in
        the frame that ran the drop, and every call is recorded so a later
        off-loop call cannot erase an earlier on-loop one.
        """
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                self._rpc_refusal()))
        seen: list[tuple[bool, str]] = []

        def _observe(org_id, graph_name=None):
            try:
                asyncio.get_running_loop()
                on_loop = True
            except RuntimeError:
                on_loop = False
            seen.append((on_loop, threading.current_thread().name))

        monkeypatch.setattr(ha, "_drop_org_graph", _observe)
        r = tc.post("/v1/organizations", json={"name": "racer-four"})
        assert r.status_code == 402, r.text
        assert seen, "the compensating graph drop never ran"
        assert [on_loop for on_loop, _name in seen] == [False], (
            "the graph drop ran ON the event loop "
            f"(thread={seen[0][1]!r}) — a cold projection open plus "
            "GRAPH.DELETE holds the loop for the whole round trip, on the "
            "one path every racing worker enters")

    def test_onboarding_lane_maps_the_refusal_to_the_same_402(
            self, team_client_factory, monkeypatch):
        """#1981: the onboarding sub-org lane is the same create-org rule, so a
        cross-worker refusal there must not degrade to its generic 400
        ("Team create failed: …") — the wizard renders the dialog from `code`.
        """
        import tortoise.supabase_control as sc
        from tortoise.hosted_api import get_current_org_session
        tc, _fake = team_client_factory
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                self._rpc_refusal()))
        app.dependency_overrides[get_current_org_session] = lambda: dict(
            FREE_TEAM, org_id="team-parent-001", tier="free",
            session_user_id=_USER1)
        r = tc.post("/v1/onboarding/team", json={"name": "racer-sub"})
        assert r.status_code == 402, r.text
        _assert_capped(r.json()["detail"], org_id=self._BLOCKING)

    def test_unrelated_rpc_failure_is_not_laundered_into_a_402(
            self, user_client, monkeypatch):
        """Non-vacuity: only the marker becomes a 402. A transport/500 failure
        must stay a 500 — a shape-only match on "HTTP 4xx" would tell a user at
        no ceiling that they are capped."""
        import tortoise.supabase_control as sc
        tc, _fake = user_client
        monkeypatch.setattr(sc, "provision_org",
                            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(
                                "Supabase control-plane RPC failed "
                                "(provision_team): HTTP 500")))
        r = tc.post("/v1/organizations", json={"name": "doomed"})
        assert r.status_code == 500, r.text

    def test_marker_absent_yields_no_blocker(self):
        from tortoise.hosted_api import _one_free_org_blocker_from_rpc
        assert _one_free_org_blocker_from_rpc(RuntimeError("HTTP 500")) is None
        # marker with no id: not a 402 naming nothing
        assert _one_free_org_blocker_from_rpc(
            RuntimeError("HTTP 402: one_free_org_limit:")) is None
        # trailing prose after the id is tolerated (PostgREST detail suffixes)
        assert _one_free_org_blocker_from_rpc(
            RuntimeError("HTTP 402: one_free_org_limit:org-x\ncontext")) == "org-x"

    def test_the_marker_is_the_one_the_migration_raises(self):
        """The RAISE text IS the SQL<->Python contract, so pin the two
        declarations against each other (#1981). The SQL suite
        (`supabase/tests/0010_provisioning_rpcs.sql` §8) pins the BEHAVIOUR; this
        pins that the migration carrying it still carries exactly this marker —
        a rename on either side would otherwise silently degrade the refusal to
        a 500.

        Both assertions match the STATEMENT, not a bare token: this migration
        explains itself in comments that name `one_free_org_limit:` (the
        `IF v_blocking_org_id IS NOT NULL` block, whose comment repeats the
        marker) and `pg_advisory_xact_lock` (the `LOCK RESOURCE` comment block),
        so a substring test is satisfied
        by the prose and stays GREEN when the code it claims to protect is
        deleted or renamed (agent-infra#3442 — an assertion whose value cannot
        vary under any mutation is dead weight, not a pin). Measured: with the
        bare `in sql` form, renaming the marker and deleting the `PERFORM` both
        left this test passing.
        """
        from pathlib import Path

        from tortoise.hosted_api import _ONE_FREE_ORG_RPC_MARKER
        migration = (Path(__file__).resolve().parent.parent
                     / "supabase/migrations"
                     / "20261108000001_one_free_org_atomic_provision.sql")
        sql = migration.read_text()
        assert re.search(
            r"RAISE\s+EXCEPTION\s+'" + re.escape(_ONE_FREE_ORG_RPC_MARKER) + r"%'",
            sql), (
            f"{migration.name} no longer RAISES {_ONE_FREE_ORG_RPC_MARKER!r}; "
            "hosted_api would map its refusal to a 500")
        # the atomicity mechanism, not just the message
        assert re.search(r"PERFORM\s+pg_advisory_xact_lock\s*\(", sql), (
            f"{migration.name} no longer PERFORMs the cross-process advisory "
            "lock; the entitlement would be a read-then-write again")

    def _gate_block(self) -> str:
        """The migration's #1981 gate region — code only, from its own banner
        comment to the first write it guards.

        Sliced rather than grepped over the whole file on purpose: the header
        DISCUSSES the predicate (it names the statuses, and the parity rule),
        so a match anywhere in the file could be satisfied by that prose and
        stay green under a change to the SQL — the vacuity class
        `agent-infra#3442` measures. The banner and the `organizations` insert
        are unique to their two sites.
        """
        from pathlib import Path

        sql = (Path(__file__).resolve().parent.parent
               / "supabase/migrations"
               / "20261108000001_one_free_org_atomic_provision.sql").read_text()
        head = "-- \u2500\u2500 #1981: the one-free-org entitlement, ATOMIC"
        assert sql.count(head) == 1, (
            "the migration's #1981 banner moved or was duplicated; this pin "
            "cannot find the gate it grades")
        block = sql.split(head, 1)[1]
        tail = "-- \u2500\u2500 organizations row"
        assert tail in block, (
            "the write that follows the gate is gone; the gate block cannot be "
            "delimited, so this pin would grade the rest of the file")
        return block.split(tail, 1)[0]

    def test_the_sql_predicate_is_the_python_predicate(self):
        """#1981 — the SQL gate and `owned_free_org_ids` must not drift.

        The backstop REPLACES the Python gate in the multi-worker lane, so the
        duplicated predicate is load-bearing in both directions:

        * a status ADDED to `_BILLING_ACTIVE_STATUSES` (Python stricter) leaves
          SQL counting that org as free → the DB stops refusing what the gate
          refuses, and in the racing lane it is the only guard;
        * a status REMOVED (Python looser) makes the backstop STRICTER than the
          gate it backs — the failure the migration header calls "worse than
          the race it closes".

        Neither drift reddens the behaviour matrix in
        `supabase/tests/0010_provisioning_rpcs.sql` §8: that suite pins today's
        statuses, not the Python constants. The expected set is therefore built
        FROM THE CONSTANTS, which is what makes a change on either side red
        here. The clauses are matched as SQL STATEMENTS (never as bare tokens),
        so this cannot be satisfied by the migration's own prose.
        """
        from tortoise.supabase_control import (
            _BILLING_ACTIVE_STATUSES,
            _PENDING_PAYMENT_STATUS,
        )

        block = self._gate_block()
        # the exclusion set, read from the gate's own SQL, compared to Python's
        excluded = set(re.findall(
            r"o\.subscription_status\s*<>\s*'([^']*)'", block))
        assert excluded == (set(_BILLING_ACTIVE_STATUSES)
                            | {_PENDING_PAYMENT_STATUS}), (
            "the SQL gate excludes " + repr(sorted(excluded)) + " but the "
            "Python twin excludes " + repr(sorted(set(_BILLING_ACTIVE_STATUSES)
                                                   | {_PENDING_PAYMENT_STATUS}))
            + " — move both declarations together")
        # NULL counts as free on BOTH sides (a property-less org is not paying)
        assert re.search(r"o\.subscription_status\s+IS\s+NULL", block), (
            "the SQL gate lost its IS NULL arm; a NULL subscription_status "
            "would stop counting as free (Python's `not in _BILLING_ACTIVE_"
            "STATUSES` still does), silently making the backstop stricter")
        # ...and the three ownership clauses the Python twin applies
        for pattern, why in (
            (r"m\.status\s*=\s*'active'", "active"),
            (r"m\.role\s*=\s*'owner'", "owner"),
            (r"m\.org_id\s*<>\s*''", "org_id<>''"),
            (r"ORDER\s+BY\s+m\.created_at", "oldest-first"),
        ):
            assert re.search(pattern, block), (
                f"the SQL gate stopped applying the {why} clause its Python "
                "twin (`owned_free_org_ids`) applies")
        # The identity-path guard (round-2 review, P2). It is BEHAVIOURALLY
        # redundant — the predicate is `m.user_id = p_user_id`, and with a NULL
        # right-hand side no membership row can ever match, so §8d stays green
        # with this clause DELETED. But §8d READS as a pin on "the identity path
        # is not gated", so the guard is pinned here rather than left to a case
        # that cannot falsify it.
        assert re.search(r"IF\s+p_user_id\s+IS\s+NOT\s+NULL", block), (
            "the gate lost its `IF p_user_id IS NOT NULL` arm. It is not what "
            "makes §8d pass (a NULL `m.user_id = p_user_id` never matches), "
            "but it is the declared reason the identity path skips the lock "
            "and the predicate — restore it or restate §8d")

        # ...and the exemption that keeps a self-replay allowed (deliberately
        # ABSENT from the Python twin, so it is pinned here as the known delta)
        assert re.search(r"m\.org_id\s*<>\s*p_org_id", block), (
            "the SQL gate lost `m.org_id <> p_org_id`: a retry of an org's own "
            "provision would be refused")

        # ── THE NEGATIVE SPACE — nothing but the declared predicate ─────────
        # Presence-only pins cannot see an ADDED condition, and the header's own
        # "NO `tier` / NO `deleted_at`" sentence is precisely about absence.
        # Measured mutant: inserting `AND o.tier = 'free'` before the status arm
        # left every assertion above GREEN and left §8's outcome matrix
        # unmoved (every blocking fixture there is a default-`p_tier='free'`
        # org) — while the backstop stopped blocking an org the Python gate
        # blocks, i.e. fail-open in the only lane this PR protects. The mirror
        # (`AND o.tier <> 'free'`) is the R1 failure, equally invisible.

        # (1) the gate may reference ONLY the columns its Python twin reads.
        columns = set(re.findall(r"\b[mo]\.([a-z_]+)\b", block))
        assert columns == {"user_id", "org_id", "status", "role",
                           "created_at", "id", "subscription_status"}, (
            "the SQL gate references " + repr(sorted(columns)) + "; the "
            "declared predicate reads only m.{user_id,org_id,status,role,"
            "created_at} and o.{id,subscription_status}. An ADDED column "
            "(o.tier, o.deleted_at) silently changes what counts as free "
            "without reddening anything else")
        # (2) the statement itself is a GOLDEN pin: an added clause over an
        # already-referenced column (e.g. `AND m.status <> 'deleted'`) is
        # invisible to (1), and is exactly the class the header promises cannot
        # happen. Whitespace is normalised, so only the predicate's CONTENT
        # reddens this.
        select = re.search(
            r"SELECT m\.org_id INTO v_blocking_org_id(.*?)LIMIT 1;",
            block, re.S)
        assert select, (
            "the gate's SELECT ... LIMIT 1 statement is gone; the golden pin "
            "below cannot grade a predicate it cannot find")
        assert re.sub(r"\s+", " ", select.group(1)).strip() == (
            "FROM public.org_memberships m "
            "JOIN public.organizations o ON o.id = m.org_id "
            "WHERE m.user_id = p_user_id "
            "AND m.status = 'active' "
            "AND m.role = 'owner' "
            "AND m.org_id <> '' "
            "AND m.org_id <> p_org_id "
            "AND (o.subscription_status IS NULL "
            "OR (o.subscription_status <> 'active' "
            "AND o.subscription_status <> 'past_due' "
            "AND o.subscription_status <> 'trialing' "
            "AND o.subscription_status <> 'pending_payment')) "
            "ORDER BY m.created_at"), (
            "the SQL gate's WHERE clause is no longer the declared predicate "
            "(`owned_free_org_ids`). If you changed it on purpose, this golden "
            "text AND the Python twin move in the same commit — a clause added "
            "on one side only is the fail-open direction this pin exists for")

    def test_the_lock_key_is_the_person_and_is_transaction_scoped(self):
        """#1981 — the lock must serialize the USER, and only for its xact.

        The gate block's `PERFORM` is the whole atomicity mechanism, and it has
        two mutants that leave every behavioural case green, because
        `supabase/tests/0010_provisioning_rpcs.sql` §8 holds ONE connection and
        so never races anything (#1981 review, P2):

        * keyed on `p_org_id` instead of `p_user_id` — two racing creates for
          ONE user carry different org ids by construction, so they take
          different locks and the original TOCTOU is back intact;
        * session-scoped `pg_advisory_lock` — held until explicit release, so
          on a pooled connection it leaks across requests.

        Ordering (lock BEFORE the gate's `SELECT`) is pinned by §8's own
        `strpos` assertion, which sees the whole `prosrc`; here the block is
        already sliced, so only the key and the scope are graded.
        """
        block = self._gate_block()
        # the key is derived from the PERSON
        assert re.search(r"hashtextextended\([^)]*p_user_id", block), (
            "the advisory lock key is no longer derived from `p_user_id`; "
            "the lock would stop serializing one user's concurrent provisions")
        # ...and NOT from the org — the per-org mutant is the whole bug back
        assert not re.search(r"hashtextextended\([^)]*p_org_id", block), (
            "the advisory lock is keyed on `p_org_id`; two racing creates for "
            "one user carry different org ids, so they never serialize and "
            "the multi-worker TOCTOU is reopened")
        # transaction-scoped, never session-scoped
        assert not re.search(r"pg_advisory_lock\s*\(", block), (
            "the gate takes the SESSION-scoped `pg_advisory_lock`; it is held "
            "until explicit release, so on a pooled connection it leaks "
            "across requests. Use `pg_advisory_xact_lock`")

    def test_the_user_path_provisions_at_the_free_tier(self):
        """#1981 — the SQL gate only engages for a FREE org.

        The migration's condition is `COALESCE(p_tier,'free') = 'free'`: a
        caller passing any non-`'free'` spelling (`'Free'`, an unrecognised
        tier) skips the gate entirely and mints an unallowanced org. No caller
        does that today, but nothing pinned it — one edited argument in the
        user-path lane would disable the entitlement with every test green
        (#1981 review, P2). This pins the argument at the ONE user-path call
        site that creates a person's org.
        Sliced per FUNCTION on purpose. A bare
        `'"p_tier": "free",' in source` would be satisfied by the OTHER lane's
        literal, so the assertion would stay green while this one's argument was
        changed — the vacuity class agent-infra#3442 measures.

        BOTH user-path lanes are covered (round-2 review, P2):
        `_create_onboarding_org_lane` passes `p_user_id=owner_user_id` and is
        just as much a person's org as the /v1/organizations lane, so pinning
        only the second left the same unguarded argument on the wizard path.
        """
        from pathlib import Path

        source = (Path(__file__).resolve().parent.parent
                  / "tortoise" / "hosted_api.py").read_text()
        for name in ("_create_org_supabase_lane",
                     "_create_onboarding_org_lane"):
            head = f"async def {name}("
            assert source.count(head) == 1, (
                f"the user-path org-create lane `{name}` was renamed or "
                "duplicated; this pin cannot find the call site it grades")
            lane = source.split(head, 1)[1].split("\nasync def ", 1)[0]
            assert '"p_tier": "free",' in lane, (
                f"`{name}` no longer passes `p_tier: 'free'`; "
                "`COALESCE(p_tier,'free') = 'free'` would not engage and the "
                "one-free-org backstop would never fire on this lane")


class TestNamespaceReclaimAttribution:
    """#1981 (round-3 review): a reclaim may only fire on PROOF nothing landed.

    The eager default-graph init runs BEFORE the RPC, so a failed provision
    leaves a namespace behind. Reclaiming it is only safe when the failure
    PROVES the write did not commit: `provision_org` raises the SAME
    `RuntimeError` for a PostgREST error RESPONSE and for a TRANSPORT failure,
    and the control-plane read timeout is 5.0 s — short enough that a
    provision which COMMITTED can surface as a lost response. Deleting then
    destroys a LIVE org's `TeamMeta`/`OnboardingState`.

    Both lanes (`_create_org_supabase_lane`, `register_user`) now share ONE
    predicate, so this class grades the predicate itself rather than two
    drifting copies of the judgement.
    """

    def test_only_a_server_REJECTION_proves_nothing_landed(self):
        """A 5xx is NOT proof — it is the ambiguous case (round-4 review).

        A 5xx reaching the caller may be PostgREST's own (its raise rolls the
        transaction back, so reclaiming would be safe) **or a gateway's** 502/504
        for an upstream timeout, which can be generated AFTER the transaction
        COMMITTED. The two are indistinguishable from the message, so the
        predicate must answer only for the class where the answer is certain.
        """
        from tortoise.hosted_api import _rpc_failure_proves_nothing_landed

        # The server REJECTED it inside the transaction → nothing landed.
        for msg in (
            "Supabase control-plane RPC failed (provision_team): HTTP 402: "
            "one_free_org_limit:org-a",
            "Supabase control-plane RPC failed (provision_team): HTTP 409: "
            "duplicate key value violates unique constraint",
            "Supabase control-plane RPC failed (provision_team): HTTP 400: "
            "bad request",
        ):
            assert _rpc_failure_proves_nothing_landed(RuntimeError(msg)), msg

        # AMBIGUOUS: a 5xx (PostgREST's own vs a gateway answering after a
        # COMMIT) or a TRANSPORT failure — the RPC may have committed.
        for msg in (
            "Supabase control-plane RPC failed (provision_team): HTTP 500: "
            "boom",
            "Supabase control-plane RPC failed (provision_team): HTTP 502: "
            "An invalid response was received from the upstream server",
            "Supabase control-plane RPC failed (provision_team): HTTP 504",
            "Supabase control-plane RPC failed (provision_team): "
            "ReadTimeout('')",
            "Supabase control-plane RPC failed (provision_team): "
            "ConnectError('connection reset')",
            "Supabase control-plane RPC failed (provision_team): ",
            "",
        ):
            assert not _rpc_failure_proves_nothing_landed(RuntimeError(msg)), msg

    def test_a_provision_refusal_still_reclaims_in_the_register_lane(
            self, client, monkeypatch):
        """NON-VACUITY for the pin below: the register lane must STILL reclaim
        when the PROVISION itself is refused.

        Without this leg, "never drop on the register lane" would pass the
        attribution pin while silently re-opening the namespace leak the drop
        exists to prevent (a 402 marker from `provision_team` is raised before
        any write and rolls the transaction back, so nothing landed).
        """
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
        tc, _fake = client
        monkeypatch.setattr(
            sc, "provision_org",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(
                "Supabase control-plane RPC failed (provision_team): "
                "HTTP 402: one_free_org_limit:org-blocker")))
        dropped: list[tuple] = []
        monkeypatch.setattr(ha, "_drop_org_graph",
                            lambda org_id, graph_name=None: dropped.append(
                                (org_id, graph_name)))
        r = tc.post("/v1/register", json={"email": "refused@example.com",
                                          "password": "password123"})
        assert r.status_code == 500, r.text
        assert len(dropped) == 1, (
            "a PROVABLY-refused provision left its eagerly-materialized "
            "namespace behind — the reclaim is the reason the drop exists")
        assert dropped[0][1] == f"org_{dropped[0][0]}", dropped

    def test_a_post_provision_failure_does_not_reclaim_the_committed_org(
            self, client, monkeypatch):
        """#1981 (round-4 review, P1): the reclaim must answer for the
        PROVISION, not for whatever raised last.

        `register_user` ran `provision_org` AND `set_dashboard_key_login` inside
        ONE `try`, so the gated reclaim was evaluated against the SECOND call's
        exception. A PostgREST answer on `set_dashboard_key_login` (e.g. HTTP
        500) therefore read as "nothing landed" — while the provision had
        already COMMITTED — and `GRAPH.DELETE`d the namespace of a LIVE
        account, destroying its `TeamMeta`/`OnboardingState`.

        The predicate answers "did THIS call prove nothing landed", so it may
        only ever grade the call whose effects it compensates. The saga framing
        confirms the scope: a compensation restores consistency for a step whose
        effects are reversible, and there is no deprovision RPC — the orgs row
        survives, so deleting the graph leaves a live-but-graphless account
        rather than a compensated one (the lane's own ordering: "an orphaned
        graph namespace is harmless, an orphaned orgs row is not").
        """
        import tortoise.hosted_api as ha
        import tortoise.supabase_control as sc
        monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
        tc, _fake = client
        provisioned: list[dict] = []
        monkeypatch.setattr(sc, "provision_org",
                            lambda cp, **kw: provisioned.append(kw))
        monkeypatch.setattr(
            sc, "set_dashboard_key_login",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(
                "Supabase control-plane RPC failed (set_dashboard_key_login): "
                "HTTP 500: rpc set_dashboard_key_login failed")))
        dropped: list[tuple] = []
        monkeypatch.setattr(ha, "_drop_org_graph",
                            lambda org_id, graph_name=None: dropped.append(
                                (org_id, graph_name)))
        r = tc.post("/v1/register", json={"email": "postcommit@example.com",
                                          "password": "password123"})
        assert provisioned, (
            "the provision step never ran — this pin would be vacuous")
        assert r.status_code == 500, r.text
        assert dropped == [], (
            "a failure AFTER a committed provision reclaimed the org's "
            "namespace — that `GRAPH.DELETE`s a LIVE account's "
            "TeamMeta/OnboardingState (round-4 review, P1)")

    def test_a_free_or_absent_tier_cannot_reach_the_paid_provision(self):
        """The paid-new-org lane must never carry a free tier into
        `provision_team`: the gate would engage and refuse a provision the
        customer already paid for, which the webhook re-raises as a 500 that
        Stripe redelivers forever (round-3 review, P2)."""
        import pytest as _pytest

        from tortoise.hosted_api import _provision_new_org_from_checkout

        for meta in (
            {"user_id": "u", "org_name": "n"},                     # absent
            {"user_id": "u", "org_name": "n", "tier": "free"},
            {"user_id": "u", "org_name": "n", "tier": "anon"},
            {"user_id": "u", "org_name": "n", "tier": ""},
        ):
            with _pytest.raises(RuntimeError) as excinfo:
                _provision_new_org_from_checkout(None, "org-x", meta)
            assert "PAID tier" in str(excinfo.value), (meta, excinfo.value)


def test_the_client_seam_turns_a_wait_bound_refusal_into_an_inconclusive_skip(
        monkeypatch):
    """#8818: the deterministic refusal pin for this module's client seams.

    No load and no wall-clock wait: the bound is forced to 0 s, so the refusal
    comes from the REAL ``WaitBoundMiddleware``. Five constructions are
    converted — the ``client`` and ``reg_client`` fixtures (``verdict_client``)
    and the three concurrent-burst ``_burst`` helpers, which build their own
    ``httpx.ASGITransport(app=app)`` client (``verdict_async_client``, so the
    per-response check runs on the ASGI transport they were already using) — so
    the seam covers every read bound from them: 18
    ``POST /v1/organizations`` and 1 ``GET /v1/organizations``, 9
    ``POST /v1/onboarding/team``, 2 ``POST /v1/register`` and 1
    ``PATCH /v1/onboarding/state``, none of them exempt from the bound. The
    plain-client control is the non-vacuity leg: it is the exact
    ``assert 504 == 200`` shape this conversion removes, and it goes RED if the
    route is ever exempted (the middleware stops refusing, so the control's 504
    assertion fails).
    """
    from tortoise import mcp_auth
    from tortoise.hosted_api import _TRANSPORT_WAIT_BOUND_EXEMPT

    route = ("POST", "/v1/organizations")
    assert route not in _TRANSPORT_WAIT_BOUND_EXEMPT
    monkeypatch.setattr(mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.0)
    with TestClient(app) as raw:
        assert raw.post(route[1], json={}).status_code == 504
    with verdict_client(app) as tc, pytest.raises(pytest.skip.Exception) as excinfo:
        tc.post(route[1], json={})
    message = str(excinfo.value)
    assert "INCONCLUSIVE [#5049]" in message
    assert "POST /v1/organizations answered" in message
