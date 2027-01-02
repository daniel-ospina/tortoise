"""#17703 — HTTP requests through to the PostHog SDK boundary."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tests._http_fixtures import patched_tortoise_sdk, quiesce_testclient_background_work
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tortoise import analytics, hosted_api, supabase_control
from tortoise.session_auth import get_current_user

USER = "9f2c1a40-0000-4a00-8000-000000017703"
OAUTH = "/v1/onboarding/oauth-signup"


@pytest.fixture
def events(monkeypatch):
    calls = []
    monkeypatch.setattr(analytics, "_first_api_call_seen", set())
    monkeypatch.setattr(analytics.posthog, "disabled", False)
    monkeypatch.setattr(analytics.posthog, "capture", lambda **kw: calls.append(kw))
    return calls


@pytest.fixture
def cp(monkeypatch):
    plane = FakeControlPlane()
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    for key in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SERVICE_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: plane)
    return plane


@pytest.fixture
def client(monkeypatch, tmp_path, cp):
    monkeypatch.setattr(hosted_api, "_ANALYTICS_FALLBACK_PATH", str(tmp_path / "events.jsonl"))
    quiesce_testclient_background_work(monkeypatch)
    with patched_tortoise_sdk(str(tmp_path / "funnel.db")), verdict_client(hosted_api.app) as tc:
        yield tc


@pytest.mark.parametrize("lane", ["supabase", "registry"])
@pytest.mark.parametrize("route", ["organizations", "register", "agent/signup"])
def test_provision_once_on_fresh_org(client, events, route, lane, monkeypatch):
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", lane)
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {"user_id": USER}
    path = f"/v1/{route}"
    body = {
        "organizations": {"name": "Acme"},
        "register": {"email": "private@example.com", "password": "not-a-real-password"},
        "agent/signup": {},
    }[route]
    first = client.post(path, json=body)
    assert first.status_code == 200, first.text
    org = first.json()
    oid = org["org_id"]
    if route == "agent/signup":
        body = {"signup_token": org["signup_token"]}
    replay = client.post(path, json=body)
    assert replay.status_code == (409 if route == "register" else 200), replay.text
    assert events == [{
        "event": "tenant_provisioned",
        "distinct_id": USER if route == "organizations" else oid,
        "properties": {
            "org_id": oid, "graph_name": org["graph_name"], "tier": "free",
            "org_name": {"organizations": "Acme", "register": "", "agent/signup": f"agent-{oid[:6]}"}[route],
        },
    }]


@pytest.mark.parametrize("route", ["register", "agent/signup"])
def test_provision_survives_post_commit_login_failure(client, cp, events, route):
    # The dashboard login flag is a separate write. Its failure cannot undo
    # the Supabase provision, and a registration retry will see a conflict.
    cp.fail_query(table="organizations", method="PATCH")
    body = {"email": "private@example.com", "password": "not-a-real-password"} if route == "register" else {}
    assert client.post(f"/v1/{route}", json=body).status_code == 500
    org, = cp.query("organizations")
    assert events == [{
        "event": "tenant_provisioned", "distinct_id": org["id"],
        "properties": {
            "org_id": org["id"], "graph_name": org["graph_name"], "tier": "free",
            "org_name": "" if route == "register" else org["name"],
        },
    }]


def test_session_activation_on_first_successful_post(client, events):
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {"user_id": USER}
    oid = client.post("/v1/organizations", json={"name": "Acme"}).json()["org_id"]
    path = "/v1/onboarding/attribution/shown"
    url = f"{path}?org_id={oid}"
    body = {"org_id": oid, "question_version": "invalid"}
    events.clear()
    assert client.post(url, json=body).status_code == 422
    assert events == []
    body["question_version"] = "d8_v1"
    for _ in range(2):
        assert client.post(url, json=body).status_code == 200
    assert [e for e in events if e["event"] == "first_api_call"] == [{
        "event": "first_api_call", "distinct_id": USER,
        "properties": {"org_id": oid, "endpoint": path, "method": "POST"},
    }]


def test_oauth_only_first_verified_session_can_claim(client, cp, events):
    sid = str(uuid4())
    cp.seed("oauth_signup_receipts", [{"user_id": USER, "session_id": sid, "provider": "github"}])
    assert client.post(OAUTH).status_code == 401
    claims = {"user_id": USER, "session_id": None}
    hosted_api.app.dependency_overrides[get_current_user] = lambda: dict(claims)
    for uid, session in [(USER, None), (USER, str(uuid4())), (str(uuid4()), sid)]:
        claims.update(user_id=uid, session_id=session)
        assert client.post(OAUTH, json={"user_id": USER, "session_id": sid}).status_code == 204
        assert events == []

    claims.update(user_id=USER, session_id=sid)
    cp.fail_query(table="oauth_signup_receipts", method="DELETE")
    assert client.post(OAUTH).status_code == 503
    assert events == []
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert [r.status_code for r in pool.map(client.post, [OAUTH] * 4)] == [204] * 4
    assert cp.query("oauth_signup_receipts") == []
    assert client.post(OAUTH).status_code == 204
    assert events == [{"event": "user_signed_up", "distinct_id": USER, "properties": {"provider": "github"}}]


XCONV = "/v1/onboarding/x-conversion"


def test_oauth_signup_failure_logging_is_structured_and_non_pii(
        client, cp, events, caplog):
    sid = str(uuid4())
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": sid, "email": "private@example.com"}
    with caplog.at_level("DEBUG", logger=hosted_api._logger.name):
        assert client.post(OAUTH).status_code == 204  # no receipt
    assert [r.levelname for r in caplog.records if "reason=no_receipt" in r.getMessage()] == ["DEBUG"]
    assert "private@example.com" not in caplog.text
    assert sid not in caplog.text

    cp.seed("oauth_signup_receipts", [{
        "user_id": USER, "session_id": sid, "provider": "github"}])
    cp.fail_query(table="oauth_signup_receipts", method="DELETE")
    caplog.clear()
    with caplog.at_level("WARNING"):
        r = client.post(OAUTH)
    assert r.status_code == 503, r.text
    assert r.headers.get("retry-after") == "1"
    assert "reason=claim_unavailable" in caplog.text
    assert sid not in caplog.text
    assert events == []
    assert client.post(OAUTH).status_code == 204
    assert events == [{
        "event": "user_signed_up", "distinct_id": USER,
        "properties": {"provider": "github"},
    }]


def test_oauth_signup_missing_session_id_logs_skip(
        client, cp, events, caplog):
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": None}
    with caplog.at_level("WARNING"):
        assert client.post(OAUTH).status_code == 204
    assert "reason=missing_session_id" in caplog.text
    assert events == []


def test_oauth_signup_persists_utm_and_consumes_x_conversion_once(client, cp, events):
    sid, email = str(uuid4()), "oauth17903@example.com"
    cp.seed("oauth_signup_receipts", [{"user_id": USER, "session_id": sid, "provider": "github"}])
    claims = {"user_id": USER, "session_id": sid, "email": email}
    hosted_api.app.dependency_overrides[get_current_user] = lambda: dict(claims)
    utm = {
        "utm_source": "x", "utm_medium": "paid", "utm_campaign": "launch",
        "utm_content": "ad1", "utm_term": "memory",
        "email": "no@leak", "utm_extra": "drop",
    }
    r = client.post(OAUTH, json={"utm": utm})
    assert r.status_code == 204, r.text
    rows = cp.query("signup_acquisition")
    assert len(rows) == 1
    row = rows[0]
    assert row["user_id"] == USER and row["provider"] == "github"
    assert row["utm_source"] == "x" and row["utm_medium"] == "paid"
    assert row["utm_campaign"] == "launch" and row["utm_content"] == "ad1"
    assert row["utm_term"] == "memory"
    assert "email" not in row and "utm_extra" not in row
    assert row["x_conversion_pending"] is True
    assert events == [{
        "event": "user_signed_up", "distinct_id": USER,
        "properties": {
            "provider": "github", "utm_source": "x", "utm_medium": "paid",
            "utm_campaign": "launch", "utm_content": "ad1", "utm_term": "memory",
        },
    }]

    first = client.post(XCONV)
    assert first.status_code == 200, first.text
    assert first.json() == {"fired": True, "conversion_id": USER, "email": email}
    second = client.post(XCONV)
    assert second.status_code == 200, second.text
    assert second.json() == {"fired": False}
    row = cp.query("signup_acquisition")[0]
    assert row["x_conversion_pending"] is False
    assert row["x_conversion_claimed_at"] is not None


def test_oauth_signup_patches_trigger_row_and_sanitizes_utm(client, cp, events):
    sid = str(uuid4())
    cp.seed("oauth_signup_receipts", [{"user_id": USER, "session_id": sid, "provider": "google"}])
    cp.seed("signup_acquisition", [{
        "user_id": USER, "provider": "google", "x_conversion_pending": True,
        "x_conversion_claimed_at": None, "utm_source": None,
    }])
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": sid, "email": "g@example.com"}
    long_value = "a" * 300
    r = client.post(OAUTH, json={"utm": {
        "utm_source": long_value, "utm_medium": "bad<script>",
        "utm_campaign": " ok_1 ", "unknown": "x",
    }})
    assert r.status_code == 204, r.text
    rows = cp.query("signup_acquisition")
    assert len(rows) == 1, "trigger row must be patched, not duplicated"
    row = rows[0]
    assert row["utm_source"] == "a" * 256
    assert row.get("utm_medium") is None
    assert row["utm_campaign"] == "ok_1"
    assert row["x_conversion_pending"] is True
    assert events[0]["properties"]["utm_source"] == "a" * 256
    assert "utm_medium" not in events[0]["properties"]


def test_returning_oauth_login_creates_no_marker_or_event(client, cp, events):
    sid = str(uuid4())
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": sid, "email": "returning@example.com"}
    assert client.post(OAUTH, json={"utm": {"utm_source": "x"}}).status_code == 204
    assert cp.query("signup_acquisition") == []
    r = client.post(XCONV)
    assert r.status_code == 200 and r.json() == {"fired": False}
    assert events == []


def test_x_conversion_failure_is_503_and_does_not_consume(client, cp, events):
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": str(uuid4()), "email": "a@example.com"}
    from datetime import UTC, datetime
    cp.seed("signup_acquisition", [{
        "user_id": USER, "provider": "github", "x_conversion_pending": True,
        "x_conversion_claimed_at": None,
        "created_at": datetime.now(UTC).isoformat(),
    }])
    cp.fail_query(table="signup_acquisition", method="PATCH")
    assert client.post(XCONV).status_code == 503
    assert cp.query("signup_acquisition")[0]["x_conversion_pending"] is True
    ok = client.post(XCONV)
    assert ok.status_code == 200 and ok.json()["fired"] is True


def test_stale_x_conversion_marker_never_fires_on_return(client, cp, events):
    from datetime import UTC, datetime, timedelta
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": str(uuid4()), "email": "a@example.com"}
    cp.seed("signup_acquisition", [{
        "user_id": USER, "provider": "github", "x_conversion_pending": True,
        "x_conversion_claimed_at": None,
        "created_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    }])
    r = client.post(XCONV)
    assert r.status_code == 200 and r.json() == {"fired": False}
    assert cp.query("signup_acquisition")[0]["x_conversion_pending"] is True


def test_oauth_acquisition_write_failure_keeps_claim_and_event(client, cp, events):
    sid = str(uuid4())
    cp.seed("oauth_signup_receipts", [{"user_id": USER, "session_id": sid, "provider": "github"}])
    cp.fail_query(table="signup_acquisition", method="PATCH")
    hosted_api.app.dependency_overrides[get_current_user] = lambda: {
        "user_id": USER, "session_id": sid, "email": "a@example.com"}
    r = client.post(OAUTH, json={"utm": {"utm_source": "x"}})
    assert r.status_code == 204, r.text
    assert cp.query("oauth_signup_receipts") == []
    assert events == [{
        "event": "user_signed_up", "distinct_id": USER,
        "properties": {"provider": "github", "utm_source": "x"},
    }]
