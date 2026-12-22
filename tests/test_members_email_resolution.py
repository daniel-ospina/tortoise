"""#17081: org_members / list_members resolve real member emails."""

from __future__ import annotations

import pytest

import tortoise.supabase_control as sc
from tests._http_fixtures import quiesce_testclient_background_work
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tortoise.supabase_control import org_members

ORG_ID = "team-free-001"
_OWNER = "9f2c1a40-0000-4a00-8000-000000000011"
_MEMBER = "9f2c1a40-0000-4a00-8000-000000000012"


def _row(**overrides):
    row = {
        "id": "mem-1",
        "org_id": ORG_ID,
        "user_id": None,
        "identity": None,
        "role": "member",
        "status": "active",
        "invited_email": None,
    }
    row.update(overrides)
    return row


def test_active_owner_without_invited_email_resolves_email(monkeypatch):
    fake = FakeControlPlane()
    fake.seed("org_memberships", [_row(
        id="mem-owner", user_id=_OWNER, role="owner", status="active")])
    calls = []

    def _lookup(uid):
        calls.append(uid)
        return "owner@example.com"

    monkeypatch.setattr(sc, "user_email", _lookup)
    rows = org_members(fake, ORG_ID)
    assert rows == [{
        "user_id": _OWNER,
        "role": "owner",
        "status": "active",
        "email": "owner@example.com",
    }]
    assert calls == [_OWNER]


def test_invited_row_keeps_invited_email(monkeypatch):
    fake = FakeControlPlane()
    fake.seed("org_memberships", [_row(
        id="mem-invited", user_id=_MEMBER, role="member", status="invited",
        invited_email="invitee@example.com")])
    monkeypatch.setattr(
        sc, "user_email", lambda uid: pytest.fail("invited_email must win"))
    rows = org_members(fake, ORG_ID)
    assert rows[0]["email"] == "invitee@example.com"


def test_lookup_failure_self_fallback_no_500(monkeypatch):
    import tortoise.hosted_api as ha

    quiesce_testclient_background_work(monkeypatch)
    fake = FakeControlPlane()
    fake.seed("org_memberships", [
        _row(id="mem-owner", user_id=_OWNER, role="owner", status="active"),
        _row(id="mem-other", user_id=_MEMBER, role="member", status="active"),
    ])
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)

    def _fail(uid):
        raise RuntimeError("auth lookup down")

    monkeypatch.setattr(sc, "user_email", _fail)

    async def _allow(*_args, **_kwargs):
        return {"org_id": ORG_ID, "role": "owner"}

    async def _current_user():
        return {"user_id": _OWNER, "email": "self@example.com"}

    monkeypatch.setattr(ha, "_require_owner_admin", _allow)
    ha.app.dependency_overrides[ha.get_current_user] = _current_user
    try:
        with verdict_client(ha.app) as tc:
            resp = tc.get(f"/v1/organizations/{ORG_ID}/members")
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_user, None)

    assert resp.status_code == 200, resp.text
    by_id = {m["user_id"]: m for m in resp.json()}
    assert by_id[_OWNER]["email"] == "self@example.com"
    assert by_id[_MEMBER]["email"] == ""


def test_anon_identity_row_preserves_identity_without_lookup(monkeypatch):
    fake = FakeControlPlane()
    fake.seed("org_memberships", [_row(
        id="mem-anon", user_id=None, identity="anon-agent-123",
        role="member", status="active")])
    monkeypatch.setattr(
        sc, "user_email", lambda uid: pytest.fail("anon rows must not lookup"))
    rows = org_members(fake, ORG_ID)
    assert rows == [{
        "user_id": "anon-agent-123",
        "role": "member",
        "status": "active",
        "email": "",
    }]
