"""#14895 — self-hosted (registry lane) signed-in /v1/register + /v1/claim.

Option 1: match hosted ownership/claiming semantics on the registry control
plane while preserving #302 strict owner-only RBAC for export/deletion.

Covers the coarse journey at the HTTP surface with REAL JWKS-verified session
JWTs (not a dependency override or a forged ``reg-...`` token):

1. anonymous register → stranger 403 → claim by the real user → one active
   owner membership → second claim 409 → owner exports and deletes;
2. signed-in register → owner is the session user immediately, no ``reg-``
   placeholder, one membership, claim 409, immediate delete;
3. security negatives: bad Bearer on register 401 (no anonymous fallback),
   invalid/revoked/deleg=0 claim keys, ``email_verified=False`` refused, and
   the #2810 second-free-org 402 gate.
"""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import tortoise.hosted_api as ha_mod
import tortoise.session_auth as sa
from tests import _session_jwt_utils as jwt_utils
from tests._http_fixtures import (
    patched_tortoise_sdk,
    quiesce_testclient_background_work,
)
from tests._verdict import verdict_client
from tortoise.hosted_api import app

_ISSUER_BASE = "https://registry14895.test.supabase.co"
_ISSUER = f"{_ISSUER_BASE}/auth/v1"
_KID = "14895-kid"


class _Env:
    def __init__(self, client, private_key):
        self.client = client
        self.private_key = private_key

    def token(self, user_id: str, *, email: str = "u@example.com",
              email_verified: bool | None = None,
              auth_time: bool = True) -> str:
        now = int(time.time())
        payload = {
            "iss": _ISSUER,
            "aud": "authenticated",
            "sub": user_id,
            "email": email,
            "app_metadata": {"providers": ["email"]},
            "iat": now,
            "exp": now + 3600,
        }
        if auth_time:
            payload["auth_time"] = now
        if email_verified is not None:
            payload["email_verified"] = email_verified
        return jwt_utils.mint_es256_token(
            self.private_key, _KID, payload, iss=_ISSUER)


@pytest.fixture
def reg_env(monkeypatch, tmp_path):
    quiesce_testclient_background_work(monkeypatch)
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    ha_mod._CLAIM_BUCKETS.clear()
    ha_mod._CLAIM_OVERFLOW.clear()
    ha_mod._ORG_CREATE_LOCKS.clear()
    ha_mod._ORG_CLAIM_LOCKS.clear()

    private_key, public_key = jwt_utils.make_ec_keypair()
    jwks_doc = json.dumps(jwt_utils.build_ec_jwks(public_key, _KID)).encode()

    async def _fetch_jwks() -> bytes:
        return jwks_doc

    monkeypatch.setattr(sa, "_jwks", sa._JWKSCache())
    monkeypatch.setattr(sa, "_fetch_jwks", _fetch_jwks)
    monkeypatch.setattr(sa, "_SUPABASE_URL", _ISSUER_BASE)
    monkeypatch.setattr(sa, "_JWKS_URL",
                        f"{_ISSUER_BASE}/auth/v1/.well-known/jwks.json")

    with patched_tortoise_sdk(str(tmp_path / "reg.db")), \
            verdict_client(app) as client:
        yield _Env(client, private_key)


def _register(client, email: str, *, token: str | None = None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(
        "/v1/register",
        json={"email": email, "password": "E2ePass-303-x"},
        headers=headers,
    )


def _memberships(org_id: str) -> list[tuple]:
    return [(r.get("user_id"), r.get("role"), "active")
            for r in ha_mod._org_members_sync(org_id)]


def _team_by_email(email: str) -> list:
    sdk = ha_mod._registry_anchor()
    return sdk._get_registry().ro_query(
        "MATCH (t:Team {email:$email}) RETURN t.id",
        params={"email": email},
    ).result_set


def _claim(client, token: str, api_key: str):
    return client.post(
        "/v1/claim",
        headers={"Authorization": f"Bearer {token}"},
        json={"api_key": api_key},
    )


def _claim_status(client, token: str, api_key: str):
    return client.get(
        "/v1/claim/status",
        headers={"Authorization": f"Bearer {token}",
                 "X-Claim-Key": api_key},
    )


def test_anonymous_register_claim_then_owner_export_and_delete(reg_env):
    email = f"anon-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(reg_env.client, email)
    assert r.status_code == 200, r.text
    body = r.json()
    org_id, api_key = body["org_id"], body["api_key"]

    rows = _memberships(org_id)
    assert len(rows) == 1, rows
    assert rows[0][1:] == ("owner", "active")
    assert isinstance(rows[0][0], str) and rows[0][0].startswith("reg-"), rows

    actor_id = str(uuid.uuid4())
    actor_token = reg_env.token(actor_id, email=email)
    stranger_token = reg_env.token(str(uuid.uuid4()), email="stranger@example.com")

    # A stranger cannot close the org (strict owner RBAC, #302).
    r = reg_env.client.request(
        "DELETE", f"/v1/organizations/{org_id}",
        headers={"Authorization": f"Bearer {stranger_token}"},
    )
    assert r.status_code == 403, (r.status_code, r.text)

    # Before claim: status reports claimable; claim succeeds by the real user.
    r = _claim_status(reg_env.client, actor_token, api_key)
    assert r.status_code == 200, r.text
    assert r.json().get("claimable") is True, r.text

    r = _claim(reg_env.client, actor_token, api_key)
    assert r.status_code == 200, r.text
    assert r.json()["org_id"] == org_id, r.text
    assert r.json()["status"] == "claimed", r.text

    rows = _memberships(org_id)
    assert [row for row in rows if row[2] == "active"] == [
        (actor_id, "owner", "active")], rows

    # First-claim-wins: a second user gets 409.
    other_token = reg_env.token(str(uuid.uuid4()), email="other@example.com")
    r = _claim(reg_env.client, other_token, api_key)
    assert r.status_code == 409, (r.status_code, r.text)

    r = _claim_status(reg_env.client, actor_token, api_key)
    assert r.status_code == 200, r.text
    assert r.json().get("claimed") is True, r.text

    # The claiming registrant can export and delete over HTTP.
    r = reg_env.client.get(
        f"/v1/organizations/{org_id}/export",
        headers={"Authorization": f"Bearer {actor_token}"},
    )
    assert r.status_code == 200, (r.status_code, r.text[:300])

    r = reg_env.client.request(
        "DELETE", f"/v1/organizations/{org_id}",
        headers={"Authorization": f"Bearer {actor_token}"},
    )
    assert r.status_code == 202, (r.status_code, r.text)
    assert r.json()["status"] == "delete_scheduled", r.text

    r = reg_env.client.get(
        f"/v1/organizations/{org_id}/export",
        headers={"Authorization": f"Bearer {actor_token}"},
    )
    assert r.status_code == 410, (r.status_code, r.text)


def test_owner_export_fails_closed_without_verified_reauth_timestamp(reg_env):
    """A standard Supabase access token carries no ``auth_time`` claim.

    On a lane with no GoTrue admin credentials the #17584 export step-up gate
    cannot verify freshness, so it must fail closed with 403 REAUTH_REQUIRED.
    """
    email = f"reauth-missing-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    user_id = str(uuid.uuid4())
    token = reg_env.token(user_id, email=email)
    r = _register(reg_env.client, email, token=token)
    assert r.status_code == 200, r.text
    org_id = r.json()["org_id"]

    no_reauth = reg_env.token(user_id, email=email, auth_time=False)
    r = reg_env.client.get(
        f"/v1/organizations/{org_id}/export",
        headers={"Authorization": f"Bearer {no_reauth}"},
    )
    assert r.status_code == 403, (r.status_code, r.text)
    body = r.json()
    assert body["code"] == "REAUTH_REQUIRED"
    assert body["max_age_seconds"] == 900


def test_signed_in_register_is_owner_immediately_and_deletable(reg_env):
    email = f"signed-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    user_id = str(uuid.uuid4())
    token = reg_env.token(user_id, email=email)

    r = _register(reg_env.client, email, token=token)
    assert r.status_code == 200, r.text
    body = r.json()
    org_id, api_key = body["org_id"], body["api_key"]

    rows = _memberships(org_id)
    assert rows == [(user_id, "owner", "active")], rows
    assert not any(
        isinstance(uid, str) and uid.startswith(("reg-", "anon-"))
        for uid, _role, _status in rows
    )

    r = _claim(reg_env.client, token, api_key)
    assert r.status_code == 409, (r.status_code, r.text)

    r = reg_env.client.request(
        "DELETE", f"/v1/organizations/{org_id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 202, (r.status_code, r.text)
    assert r.json()["status"] == "delete_scheduled", r.text


def test_security_negative_controls(reg_env):
    client = reg_env.client

    # 1. malformed + wrong-signature Bearer tokens on /v1/register -> 401,
    #    never a silent anonymous reg- registration.
    malformed_email = f"bad-token-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, malformed_email, token="not-a-jwt")
    assert r.status_code == 401, (r.status_code, r.text)
    assert _team_by_email(malformed_email) == []

    wrong_priv, _wrong_pub = jwt_utils.make_ec_keypair()
    now = int(time.time())
    wrong_token = jwt_utils.mint_es256_token(wrong_priv, _KID, {
        "iss": _ISSUER, "aud": "authenticated", "sub": str(uuid.uuid4()),
        "email": malformed_email, "app_metadata": {"providers": ["email"]},
        "iat": now, "exp": now + 3600,
    }, iss=_ISSUER)
    wrong_email = f"bad-sig-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, wrong_email, token=wrong_token)
    assert r.status_code == 401, (r.status_code, r.text)
    assert _team_by_email(wrong_email) == []

    # 2. invalid key -> 401; revoked key -> 401.
    invalid_org_email = f"invalid-key-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, invalid_org_email)
    assert r.status_code == 200, r.text
    user_token = reg_env.token(str(uuid.uuid4()), email=invalid_org_email)
    r = _claim(client, user_token, "tt_definitely_not_a_real_key_000000")
    assert r.status_code == 401, (r.status_code, r.text)

    revoked_email = f"revoked-key-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, revoked_email)
    assert r.status_code == 200, r.text
    revoked_org, revoked_key = r.json()["org_id"], r.json()["api_key"]
    sdk = ha_mod._registry_anchor()
    resolved = sdk._apikey_verify(revoked_key)
    assert resolved and resolved["org_id"] == revoked_org, resolved
    sdk._apikey_revoke(resolved["key_id"])
    r = _claim(client, user_token, revoked_key)
    assert r.status_code == 401, (r.status_code, r.text)

    # 3. minted deleg=0 key rejected on claim.
    deleg_email = f"deleg-key-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, deleg_email)
    assert r.status_code == 200, r.text
    deleg_org = r.json()["org_id"]
    minted = ha_mod._mint_key(
        deleg_org, scopes=["graphs:read", "graphs:write"],
        delegation_depth=0)
    deleg_key = minted["key_plaintext"]
    r = _claim(client, reg_env.token(str(uuid.uuid4()), email=deleg_email),
               deleg_key)
    assert r.status_code == 403, (r.status_code, r.text)

    # 4. email_verified=False claimed session rejected fail-closed.
    unverified_email = f"unverified-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, unverified_email)
    assert r.status_code == 200, r.text
    unverified_org, unverified_key = r.json()["org_id"], r.json()["api_key"]
    unverified_token = reg_env.token(
        str(uuid.uuid4()), email=unverified_email, email_verified=False)
    r = _claim(client, unverified_token, unverified_key)
    assert r.status_code == 403, (r.status_code, r.text)
    rows = _memberships(unverified_org)
    assert len(rows) == 1 and str(rows[0][0]).startswith("reg-"), rows

    # 5. #2810: a user who already owns a free org cannot claim a second one.
    owner_id = str(uuid.uuid4())
    owner_email = f"capped-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    owner_token = reg_env.token(owner_id, email=owner_email)
    r = _register(client, owner_email, token=owner_token)
    assert r.status_code == 200, r.text

    second_email = f"second-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, second_email)
    assert r.status_code == 200, r.text
    second_org, second_key = r.json()["org_id"], r.json()["api_key"]
    r = _claim(client, owner_token, second_key)
    assert r.status_code == 402, (r.status_code, r.text)
    rows = _memberships(second_org)
    assert len(rows) == 1 and str(rows[0][0]).startswith("reg-"), rows


def test_email_verified_non_true_and_auth_header_variants_fail_closed(reg_env):
    """#14895 r2 P1/P2: present non-True email_verified and non-Bearer auth fail closed."""
    client = reg_env.client

    for hdr in ("", "   ", "Basic dXNlcjpwYXNz", "Bearer", "bearer tok"):
        bad_email = f"hdr-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
        r = client.post(
            "/v1/register",
            json={"email": bad_email, "password": "password-12345"},
            headers={"Authorization": hdr},
        )
        assert r.status_code == 401, (hdr, r.status_code, r.text)
        assert _team_by_email(bad_email) == []

    target_email = f"ev-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, target_email)
    assert r.status_code == 200, r.text
    target_org, target_key = r.json()["org_id"], r.json()["api_key"]
    now = int(time.time())
    for bad_ev in ("false", 0, "", None):
        raw_tok = jwt_utils.mint_es256_token(reg_env.private_key, _KID, {
            "iss": _ISSUER, "aud": "authenticated", "sub": str(uuid.uuid4()),
            "email": target_email, "email_verified": bad_ev,
            "app_metadata": {"providers": ["email"]},
            "iat": now, "exp": now + 3600,
        }, iss=_ISSUER)
        r = _claim(client, raw_tok, target_key)
        assert r.status_code == 403, (bad_ev, r.status_code, r.text)
    rows = _memberships(target_org)
    assert len(rows) == 1 and str(rows[0][0]).startswith("reg-"), rows


def test_placeholder_collision_and_signed_in_register_cap_and_concurrent_claim(reg_env):
    """#14895 r2 P1/P2: prefix collision, reserved sub, signed-in 409->402, concurrent claim."""
    from concurrent.futures import ThreadPoolExecutor

    client = reg_env.client

    for real_sub in ("reg-alice", "anon-bot"):
        em = f"pfx-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
        tok = reg_env.token(real_sub, email=em)
        r = _register(client, em, token=tok)
        assert r.status_code == 200, (real_sub, r.status_code, r.text)
        org_key = r.json()["api_key"]
        attacker_tok = reg_env.token(str(uuid.uuid4()), email="atk@e2e.premise-labs.dev")
        st = _claim_status(client, attacker_tok, org_key)
        assert st.status_code == 200 and st.json() == {"claimable": False}, st.text
        cl = _claim(client, attacker_tok, org_key)
        assert cl.status_code == 409, (real_sub, cl.status_code, cl.text)

    unclaimed_em = f"resv-target-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, unclaimed_em)
    assert r.status_code == 200, r.text
    unclaimed_key = r.json()["api_key"]
    for reserved_sub in ("reg-0123456789ab", "anon-0123456789ab"):
        rtok = reg_env.token(reserved_sub, email=f"{reserved_sub}@e2e.premise-labs.dev")
        rr = _register(client, f"r-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev", token=rtok)
        assert rr.status_code == 403, (reserved_sub, rr.status_code, rr.text)
        cr = _claim(client, rtok, unclaimed_key)
        assert cr.status_code == 403, (reserved_sub, cr.status_code, cr.text)

    cap_uid = str(uuid.uuid4())
    cap_em = f"regcap-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    cap_tok = reg_env.token(cap_uid, email=cap_em)
    assert _register(client, cap_em, token=cap_tok).status_code == 200
    assert _register(client, cap_em, token=cap_tok).status_code == 409
    fresh_em = f"regcap2-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r402 = _register(client, fresh_em, token=cap_tok)
    assert r402.status_code == 402, (r402.status_code, r402.text)

    race_em = f"race-14895-{uuid.uuid4().hex[:8]}@e2e.premise-labs.dev"
    r = _register(client, race_em)
    assert r.status_code == 200, r.text
    race_org, race_key = r.json()["org_id"], r.json()["api_key"]
    tok_a = reg_env.token(str(uuid.uuid4()), email="race-a@e2e.premise-labs.dev")
    tok_b = reg_env.token(str(uuid.uuid4()), email="race-b@e2e.premise-labs.dev")
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(_claim, client, tok_a, race_key)
        f_b = pool.submit(_claim, client, tok_b, race_key)
        codes = sorted([f_a.result().status_code, f_b.result().status_code])
    assert codes == [200, 409], codes
    assert len(_memberships(race_org)) == 1
