"""#13722 Part B — long-tail event-loop offload behavioural pins.

Each pin patches the SYNC seam (the function that does the blocking HTTP /
graph / PostgREST work) with a probe that records whether a running asyncio
loop existed on the calling thread (``on_loop``) and the thread identity, then
drives the real route through the ASGI app.

Why ``get_running_loop()`` rather than ``threading.current_thread().name !=
"MainThread"``: Starlette's TestClient executes the ASGI loop on an
AnyIO portal worker thread, so the thread name is NEVER ``MainThread`` even
when an offload helper is reverted to an inline synchronous call. Capturing
``on_loop`` at the seam makes the assertion discriminating: reverting a helper
back to an inline call turns ``on_loop`` True and reds the test. The thread
identity is compared against the portal's event-loop thread — also captured
from the live portal, never assumed.
"""
from __future__ import annotations

import asyncio
import os
import threading
from datetime import UTC, datetime, timedelta

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
# Low-entropy valid 32-byte Fernet key, built rather than written as a
# random-looking literal (gitleaks flags the shared literal in a NEW file).
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", "A" * 43 + "=")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import httpx
import pytest

import tortoise.hosted_api as ha
import tortoise.oauth as oauth_mod
import tortoise.session_auth as sa
import tortoise.supabase_control as sc
from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_client
from tortoise.hosted_api import app, get_current_org

TEST_ORG_ID = "team-001"
TEST_TEAM = {
    "org_id": TEST_ORG_ID,
    "key_id": "test-key-001",
    "tier": "free",
    "graph_id": None,
    "scopes": [],
    "legacy_full_access": True,
    "delegation_depth": None,
    "created_by_key_id": None,
    "max_users": 10,
    "max_graphs": 10,
    "max_points": 100000,
    "max_api_keys": 100,
    "max_sessions": None,
}
_U1 = "9f2c1a40-0000-4a00-8000-000000000001"


@pytest.fixture
def client(tmp_path):
    db_path = str(tmp_path / "part-b-offload.db")
    with patched_tortoise_sdk(db_path):
        app.dependency_overrides[get_current_org] = lambda: dict(TEST_TEAM)
        try:
            with verdict_client(app) as tc:
                yield tc
        finally:
            app.dependency_overrides.clear()


def _loop_thread(client) -> int:
    """The identity of the ASGI portal's event-loop thread."""
    return client.portal.call(threading.get_ident)


def _probe(monkeypatch, module, name, *, impl=None):
    """Wrap ``module.name`` and record ``on_loop`` / thread at each call."""
    records: list[dict] = []
    original = getattr(module, name)

    def wrapper(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        records.append({
            "on_loop": on_loop,
            "thread": threading.get_ident(),
            "thread_name": threading.current_thread().name,
        })
        if impl is not None:
            return impl(*args, **kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return records


def _assert_off_loop(records, loop_thread: int, *, label: str) -> None:
    assert records, f"{label}: the sync seam was never invoked"
    for rec in records:
        assert rec["on_loop"] is False, (
            f"{label}: sync seam ran ON the event loop "
            f"(thread={rec['thread_name']})")
        assert rec["thread"] != loop_thread, (
            f"{label}: sync seam ran on the portal's event-loop thread")


def test_github_credentials_off_loop(client, monkeypatch):
    records = _probe(
        monkeypatch, ha, "_github_credentials",
        impl=lambda org_id: (None, None))
    r = client.get("/v1/onboarding/github/status")
    assert r.status_code == 200, r.text
    _assert_off_loop(records, _loop_thread(client), label="github_status")


def test_github_disconnect_clears_and_writes_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    creds = _probe(
        monkeypatch, ha, "_github_credentials",
        impl=lambda org_id: (None, None))
    clear = _probe(
        monkeypatch, ha, "_clear_github_credentials",
        impl=lambda org_id: None)
    update = _probe(
        monkeypatch, ha, "_update_onboarding_state",
        impl=lambda *a, **k: {})
    r = client.post("/v1/onboarding/github/disconnect")
    assert r.status_code == 200, r.text
    _assert_off_loop(creds, loop, label="github_disconnect.credentials")
    _assert_off_loop(clear, loop, label="github_disconnect.clear")
    _assert_off_loop(update, loop, label="github_disconnect.update")
    assert r.json()["connected"] is False


def test_onboarding_patch_checkpoint_and_session_recording_off_loop(
        client, monkeypatch):
    loop = _loop_thread(client)
    update = _probe(monkeypatch, ha, "_update_onboarding_state")
    email = _probe(monkeypatch, ha, "_org_email")

    r = client.patch("/v1/onboarding/state",
                     json={"session_recording": True})
    assert r.status_code == 200, r.text
    _assert_off_loop(update, loop, label="patch_onboarding_state.update")
    _assert_off_loop(email, loop, label="patch_onboarding_state.email")

    r = client.post("/v1/onboarding/session-recording",
                    json={"enabled": True})
    assert r.status_code == 200, r.text
    _assert_off_loop(update, loop, label="set_session_recording.update")

    get_state = _probe(monkeypatch, ha, "_get_onboarding_state")
    r = client.post("/v1/onboarding/state/checkpoint",
                    json={"member_progress": {_U1: []}})
    assert r.status_code == 200, r.text
    _assert_off_loop(get_state, loop, label="onboarding_checkpoint.state")


def test_onboarding_checkpoint_isolated_from_saturated_capture_write_pool(
        client, monkeypatch):
    """#16768: a saturated capture-write pool cannot block an interactive
    onboarding checkpoint, and the checkpoint still runs off the event loop on
    its own bounded executor.

    Occupies every `_CAPTURE_WRITE_EXECUTOR` worker with a gate-held task (the
    background `POST /v1/sessions` record-write burst), then issues a real
    `POST /v1/onboarding/state/checkpoint` and requires it to answer 200 while
    those workers are still blocked, with the write seam observed on the
    dedicated onboarding-write pool. If the checkpoint write were still on the
    capture-write pool, the request could not return until the gate released.
    """
    import tortoise.hosted_api as ha_mod

    loop = _loop_thread(client)
    write = _probe(monkeypatch, ha._os, "write_member_progress")
    gate = threading.Event()
    entered = [threading.Event()
               for _ in range(ha_mod._CAPTURE_WRITE_EXECUTOR._max_workers)]

    def _block(ev):
        ev.set()
        gate.wait(30.0)

    futures = [ha_mod._CAPTURE_WRITE_EXECUTOR.submit(_block, ev)
               for ev in entered]
    try:
        for ev in entered:
            assert ev.wait(5.0), "could not occupy every capture-write worker"
        result: dict = {}

        def _post():
            try:
                result["resp"] = client.post(
                    "/v1/onboarding/state/checkpoint",
                    json={"member_progress": {_U1: []}})
            except BaseException as exc:
                result["exc"] = exc

        poster = threading.Thread(target=_post, daemon=True)
        poster.start()
        poster.join(timeout=10.0)
        assert not poster.is_alive(), (
            "POST /v1/onboarding/state/checkpoint blocked while the "
            "capture-write pool was saturated — interactive onboarding writes "
            "are still queued behind background captures (#16768)")
        assert "exc" not in result, result
        assert result["resp"].status_code == 200, result["resp"].text[:300]
        _assert_off_loop(write, loop, label="onboarding_checkpoint.isolated")
        assert write and all(
            str(rec["thread_name"]).startswith("tortoise-onboarding-write")
            for rec in write), write
    finally:
        gate.set()
        for fut in futures:
            fut.result(timeout=5.0)


def test_onboarding_seed_and_starter_seed_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    seed = _probe(
        monkeypatch, ha, "_run_onboarding_seed",
        impl=lambda *a, **k: {"status": "needs_confirmation", "gaps": []})
    r = client.post("/v1/onboarding/seed", json={})
    assert r.status_code == 200, r.text
    _assert_off_loop(seed, loop, label="onboarding_seed")

    starter = _probe(
        monkeypatch, ha, "_run_starter_seed",
        impl=lambda *a, **k: {"status": "seeded", "org_id": TEST_ORG_ID})
    monkeypatch.setattr(ha, "_check_internal", lambda request: None)
    r = client.post("/internal/starter-seed", json={"org_id": TEST_ORG_ID})
    assert r.status_code == 200, r.text
    _assert_off_loop(starter, loop, label="starter_seed")


def test_invitee_member_progress_arming_off_loop(client, monkeypatch):
    loop = _loop_thread(client)

    async def _fake_verify(request):
        return {"user_id": _U1, "email": "u@example.com"}

    monkeypatch.setattr(sa, "verify_session_jwt", _fake_verify)

    async def _fake_accept(sdk, invitation_id, user):
        return {"org_id": TEST_ORG_ID, "role": "member"}

    monkeypatch.setattr(ha, "_registry_accept_by_id", _fake_accept)
    arm = _probe(
        monkeypatch, ha, "_arm_invitee_member_progress",
        impl=lambda org_id, user_id: None)
    r = client.post("/v1/invites/pending/inv-1/accept")
    assert r.status_code == 200, r.text
    _assert_off_loop(arm, loop, label="arm_invitee_member_progress")


def test_supabase_admin_create_user_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    from tests.fake_control_plane import FakeControlPlane
    monkeypatch.setenv("SUPABASE_URL", "https://offload.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-offload")
    monkeypatch.setenv("TORTOISE_SIGNUP_EMAIL_CONFIRM", "true")
    # #17903: the email signup records its acquisition row through the
    # control-plane seam; keep it in-memory.
    monkeypatch.setattr(sc, "get_control_plane", lambda: FakeControlPlane())
    ha._register_buckets.clear()

    async def _noop_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(ha, "_async_audit", _noop_audit)
    create = _probe(
        monkeypatch, ha, "_supabase_admin_create_user",
        impl=lambda email, password: (201, {"id": "user-offload"}))
    r = client.post("/v1/signup/email",
                    json={"email": "offload@example.com",
                          "password": "password123"})
    assert r.status_code == 200, r.text
    _assert_off_loop(create, loop, label="email_signup")


def test_identity_admin_and_unlink_httpx_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://authtest.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-auth-test")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon-test")
    monkeypatch.setenv("TORTOISE_LINK_INTENT_SECRET", "test-secret")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())
    monkeypatch.setattr(sc, "reserve_unlink", lambda cp, **kw: None)
    monkeypatch.setattr(
        sc, "consume_unlink_permit", lambda cp, **kw: True)
    monkeypatch.setattr(
        sc, "user_identity_inventory", lambda cp, uid: {"login_methods": 2})

    async def _fake_verify(request):
        return {"user_id": _U1, "email": "u@example.com",
                "app_metadata": {"providers": ["github"]}}

    monkeypatch.setattr(sa, "verify_session_jwt", _fake_verify)
    fresh = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()

    def _admin(uid):
        return {
            "id": uid, "email": "u@example.com",
            "email_confirmed_at": "2026-08-01T00:00:00+00:00",
            "last_sign_in_at": fresh, "identities": [],
        }

    admin = _probe(monkeypatch, ha, "_identity_admin_user", impl=_admin)

    delete_records: list[dict] = []

    def _fake_delete(url, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        delete_records.append({
            "on_loop": on_loop, "thread": threading.get_ident(),
            "thread_name": threading.current_thread().name,
        })
        return httpx.Response(
            200, content=b"{}",
            request=httpx.Request("DELETE", url))

    monkeypatch.setattr("httpx.delete", _fake_delete)

    async def _noop_audit(*args, **kwargs):
        return None

    monkeypatch.setattr(ha, "_async_audit", _noop_audit)
    r = client.post("/v1/user/identity/unlink",
                    json={"identity_id": "00000000-0000-0000-0000-00000000000a"})
    assert r.status_code == 200, r.text
    _assert_off_loop(admin, loop, label="identity_admin_user")
    _assert_off_loop(delete_records, loop, label="unlink_httpx_delete")


def test_oauth_revoke_and_consent_preview_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    monkeypatch.setattr(ha, "_oauth_control_plane", lambda: (object(), True))
    revoke = _probe(
        monkeypatch, oauth_mod, "revoke_token",
        impl=lambda cp, body: None)
    r = client.post("/oauth/revoke", data={"token": "x"})
    assert r.status_code == 200, r.text
    _assert_off_loop(revoke, loop, label="oauth_revoke")

    async def _fake_verify(request):
        return {"user_id": _U1}

    monkeypatch.setattr(ha, "verify_session_jwt", _fake_verify)
    preview = _probe(
        monkeypatch, oauth_mod, "consent_preview",
        impl=lambda cp, uid, base, resource: {"orgs": []})
    r = client.get("/oauth/consent/preview", params={"resource": ""})
    assert r.status_code == 200, r.text
    _assert_off_loop(preview, loop, label="oauth_consent_preview")


def test_org_info_and_stripe_customer_lookup_off_loop(client, monkeypatch):
    loop = _loop_thread(client)
    anon = _probe(
        monkeypatch, ha, "_org_is_anon", impl=lambda org_id: False)
    r = client.get("/v1/team")
    assert r.status_code == 200, r.text
    _assert_off_loop(anon, loop, label="org_info._org_is_anon")

    import tortoise.billing as billing

    class _FakeStripeClient:
        def verify_webhook_signature(self, raw, sig):
            return {
                "type": "customer.subscription.updated",
                "id": "evt_part_b",
                "data": {"object": {"customer": "cus_part_b"}},
            }

    monkeypatch.setattr(billing, "StripeClient", _FakeStripeClient)
    lookup = _probe(
        monkeypatch, ha, "_org_id_for_stripe_customer",
        impl=lambda customer_id: None)
    r = client.post("/webhooks/stripe", content=b"{}",
                    headers={"stripe-signature": "sig"})
    assert r.status_code == 200, r.text
    _assert_off_loop(lookup, loop, label="webhooks_stripe.customer_lookup")
