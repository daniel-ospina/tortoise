"""#14858 — an org registered through the API must have an OWNER, and be closable.

``/v1/register`` provisions an org with no auth user: the Supabase lane binds a
deterministic per-email identity (``reg-<sha256(email.lower())[:12]>``) through
``provision_org(p_identity=…)``, and the registry lane — the one a self-hosted
deployment and the hosted-e2e CI job run — wrote **no membership at all**.

That is not cosmetic. ``DELETE /v1/organizations/{id}`` (and the owner-only
export / admin doors sharing ``_require_owner``) authenticate a SESSION, and
``_require_owner`` matches a ``Membership`` with ``role == 'owner'``. With no
membership, no principal alive could ever close an API-registered org: the
delete door answered 403 to the owner of a free-tier account, on the lane where
the owner EXISTS and wants out. It is also why the hosted e2e suite's teardown
(#14858) had no door to use — it registered orgs it could never delete.

Pinned here end to end on the REGISTRY lane: register → the owner membership
exists on the product's own anchor → the owner's session deletes the org → the
org is gone (export 410).
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient  # noqa: F401 — the fixture's type

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.hosted_api as ha_mod
from tests._http_fixtures import (
    patched_tortoise_sdk,
    quiesce_testclient_background_work,
)
from tests._org_teardown import register_identity
from tests._verdict import verdict_client
from tortoise.hosted_api import app, get_current_user


@pytest.fixture
def reg_client(monkeypatch, tmp_path):
    """Registry-mode TestClient on a temp DB (the CI/self-host control plane)."""
    quiesce_testclient_background_work(monkeypatch)
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    with patched_tortoise_sdk(str(tmp_path / "reg.db")), verdict_client(app) as tc:
        yield tc


def _register(client, email: str) -> dict:
    r = client.post("/v1/register",
                    json={"email": email, "password": "E2ePass-303-x"})
    assert r.status_code == 200, r.text
    return r.json()


def test_register_seeds_the_owner_membership_on_the_product_anchor(reg_client):
    email = f"e2e-14858-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    body = _register(reg_client, email)
    org_id = body["org_id"]

    sdk = ha_mod._registry_anchor()
    rows = sdk._get_registry().ro_query(
        "MATCH (m:Membership {org_id:$tid}) RETURN m.user_id, m.role, m.status",
        params={"tid": org_id},
    ).result_set
    assert [tuple(row) for row in rows] == [
        (register_identity(email), "owner", "active")], (
        f"a register-created org must carry ONE owner membership on the "
        f"product's per-email anchor; got {rows!r} for {org_id} (#14858)")


def test_the_owner_session_can_close_the_registered_org(reg_client):
    """The delete door must OPEN for the owner — that is what makes it a teardown."""
    email = f"e2e-14858-close-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    body = _register(reg_client, email)
    org_id = body["org_id"]

    owner = {"user_id": register_identity(email)}
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        r = reg_client.request("DELETE", f"/v1/organizations/{org_id}")
        assert r.status_code == 202, (
            f"owner delete of a register-created org must be accepted, got "
            f"{r.status_code}: {r.text}")
        assert r.json().get("status") == "delete_scheduled", r.text

        r = reg_client.get(f"/v1/organizations/{org_id}/export")
        assert r.status_code == 410, (
            f"the deleted org's export must answer 410, got {r.status_code}: "
            f"{r.text}")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_a_non_owner_still_cannot_close_it(reg_client):
    """The parity fix must not widen the door: a foreign session still 403s."""
    email = f"e2e-14858-foreign-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    body = _register(reg_client, email)
    org_id = body["org_id"]

    app.dependency_overrides[get_current_user] = lambda: {"user_id": "someone-else"}
    try:
        r = reg_client.request("DELETE", f"/v1/organizations/{org_id}")
        assert r.status_code == 403, f"foreign delete must 403, got {r.status_code}: {r.text}"
    finally:
        app.dependency_overrides.pop(get_current_user, None)
