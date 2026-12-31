"""#17903 — Stripe checkout attribution metadata + server-side paid conversion."""
from __future__ import annotations

import json
import os
import uuid

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import pytest

from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tortoise import analytics, billing, hosted_api, supabase_control
from tortoise.billing import StripeClient
from tortoise.hosted_api import app, get_current_org_session, get_current_user

UID = "9f2c1a40-0000-4a00-8000-000000017903"
ORG = "org_17903"
CATALOG = {
    "free": {"monthly": {"id": "price_000freeM", "amount_usd": 0},
             "annual": {"id": "price_000freeA", "amount_usd": 0}},
    "solo": {"monthly": {"id": "price_100soloM", "amount_usd": 900},
             "annual": {"id": "price_100soloA", "amount_usd": 8640}},
    "pro": {"monthly": {"id": "price_200proMM", "amount_usd": 2500},
            "annual": {"id": "price_200proAA", "amount_usd": 24000}},
    "team": {"monthly": {"id": "price_300teamM", "amount_usd": 14900},
             "annual": {"id": "price_300teamA", "amount_usd": 143040}},
}
FIXTURE_SUB = {
    "id": "sub_17903",
    "status": "active",
    "cancel_at_period_end": False,
    "current_period_end": 9999999999,
    "items": {"data": [{"price": {"id": "price_200proMM"}}]},
}


@pytest.fixture
def events(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(analytics.posthog, "disabled", False)
    monkeypatch.setattr(analytics.posthog, "capture", lambda **kw: calls.append(kw))
    return calls


@pytest.fixture
def supabase_plane(monkeypatch, tmp_path):
    plane = FakeControlPlane({
        "organizations": [{
            "id": ORG, "name": "Acme", "tier": "free",
            "email": "owner@example.com", "stripe_customer_id": None,
            "subscription_status": None, "customer_email": None,
        }],
        "signup_acquisition": [{
            "user_id": UID, "provider": "email", "utm_source": "x",
            "utm_campaign": "launch", "x_conversion_pending": False,
            "x_conversion_claimed_at": None,
        }],
    })
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-test")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("STRIPE_PRICE_IDS", json.dumps(CATALOG))
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: plane)
    monkeypatch.setattr(hosted_api, "_ANALYTICS_FALLBACK_PATH", str(tmp_path / "a.jsonl"))
    org = {
        "org_id": ORG, "tier": "free", "email": "owner@example.com",
        "session_user_id": UID, "actor_user_id": UID,
    }
    app.dependency_overrides[get_current_org_session] = lambda: dict(org)
    try:
        with verdict_client(app) as tc:
            yield tc, plane
    finally:
        app.dependency_overrides.pop(get_current_org_session, None)


@pytest.fixture
def registry(monkeypatch, tmp_path):
    """Registry-lane client + SDK for the Stripe webhook conversion tests."""
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    for var in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("STRIPE_PRICE_IDS", json.dumps(CATALOG))
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr(hosted_api, "_ANALYTICS_FALLBACK_PATH", str(tmp_path / "a.jsonl"))
    db_path = str(tmp_path / "registry.db")
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
    sdk = TortoiseSDK(db_path, namespace="registry")
    org = sdk._org_create("Acme")
    try:
        with verdict_client(app) as tc:
            yield tc, sdk, org["id"]
    finally:
        sdk.close()


def _webhook(client, monkeypatch, event):
    monkeypatch.setattr(
        billing.StripeClient, "verify_webhook_signature",
        lambda self, raw, sig: event)
    return client.post(
        "/webhooks/stripe", content=b"{}",
        headers={"stripe-signature": "t=1,v1=x"})


def test_checkout_api_forwards_user_and_stored_utm_metadata(
        supabase_plane, monkeypatch):
    tc, _plane = supabase_plane
    seen: dict = {}

    def fake_checkout(self, org_id, price_id, customer, success_url, cancel_url,
                      metadata=None):
        seen.update(org_id=org_id, price_id=price_id, customer=customer,
                    metadata=metadata)
        return "https://checkout.stripe.com/x"

    monkeypatch.setattr(StripeClient, "create_customer", lambda self, email: "cus_1")
    monkeypatch.setattr(StripeClient, "list_subscriptions", lambda self, cid: [])
    monkeypatch.setattr(StripeClient, "create_checkout_session", fake_checkout)
    r = tc.post("/v1/billing/checkout", json={"price_id": "price_200proMM"})
    assert r.status_code == 200, r.text
    assert seen["metadata"] == {
        "user_id": UID, "utm_source": "x", "utm_campaign": "launch",
    }


def test_new_org_checkout_forwards_stored_utm_metadata(
        supabase_plane, monkeypatch):
    tc, _plane = supabase_plane
    seen: dict = {}

    def fake_session(self, **kwargs):
        seen.update(kwargs)
        return "cs_1", "https://checkout.stripe.com/new"

    monkeypatch.setattr(StripeClient, "create_checkout_session_for_new_org", fake_session)
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": UID, "email": "owner@example.com"}
    try:
        r = tc.post("/v1/billing/checkout/new-org", json={
            "name": "Second Org", "price_id": "price_200proMM"})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert r.status_code == 200, r.text
    assert seen["utm"] == {"utm_source": "x", "utm_campaign": "launch"}


def test_stripe_checkout_params_carry_attribution_on_session_and_subscription(
        monkeypatch):
    from tests.test_billing import _FakeHttpxClient, _last_http_requests

    monkeypatch.setattr("httpx.Client", _FakeHttpxClient)
    client = StripeClient(secret_key="sk_test_123")
    client.create_checkout_session(
        "team_1", "price_200proMM", "cus_1", "https://app/s", "https://app/c",
        metadata={"user_id": UID, "utm_source": "x", "email": "drop@example.com"})
    params = _last_http_requests()[0][2]
    assert params["metadata[org_id]"] == "team_1"
    assert params["metadata[price_id]"] == "price_200proMM"
    assert params["metadata[user_id]"] == UID
    assert params["metadata[utm_source]"] == "x"
    assert "metadata[email]" not in params
    assert params["subscription_data[metadata][user_id]"] == UID
    assert params["subscription_data[metadata][utm_source]"] == "x"


def test_new_org_stripe_params_carry_utm_on_session_and_subscription(monkeypatch):
    from tests.test_billing import _FakeHttpxClient, _last_http_requests

    monkeypatch.setattr("httpx.Client", _FakeHttpxClient)
    client = StripeClient(secret_key="sk_test_123")
    client.create_checkout_session_for_new_org(
        new_org_id="n" * 26, price_id="price_200proMM", email="e@example.com",
        user_id=UID, org_name="Org", tier="pro",
        success_url="https://app/s", cancel_url="https://app/c",
        utm={"utm_source": "x", "utm_campaign": "launch", "email": "drop@example.com"})
    params = _last_http_requests()[0][2]
    assert params["metadata[price_id]"] == "price_200proMM"
    assert params["metadata[utm_source]"] == "x"
    assert params["metadata[utm_campaign]"] == "launch"
    assert "metadata[email]" not in params
    assert params["subscription_data[metadata][user_id]"] == UID
    assert params["subscription_data[metadata][utm_source]"] == "x"


def test_checkout_completed_emits_one_deduped_subscription_started(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.stripe_customer_id='cus_1'",
        params={"id": org_id})
    monkeypatch.setattr(StripeClient, "get_subscription", lambda self, sid: dict(FIXTURE_SUB))
    event = {
        "type": "checkout.session.completed", "id": "evt_17903_checkout",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_1",
            "customer_details": {"email": "owner@example.com"},
            "subscription": "sub_1", "currency": "usd",
            "metadata": {
                "org_id": org_id, "user_id": UID,
                "utm_source": "x", "utm_campaign": "launch",
                "price_id": "price_200proMM",
            },
        }},
    }
    for _ in range(2):
        r = _webhook(tc, monkeypatch, event)
        assert r.status_code == 200, r.text
    started = [e for e in events if e["event"] == "subscription_started"]
    assert len(started) == 1, events
    expected_uuid = str(uuid.uuid5(
        uuid.NAMESPACE_URL, "tortoise:sub_1:subscription_started:pro"))
    assert started[0] == {
        "event": "subscription_started",
        "distinct_id": UID,
        "properties": {
            "org_id": org_id, "tier": "pro", "interval": "monthly",
            "currency": "usd", "utm_source": "x", "utm_campaign": "launch",
        },
        "uuid": expected_uuid,
    }


def test_subscription_upgrade_emits_plan_upgraded_and_same_tier_does_not(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='solo', "
        "t.stripe_customer_id='cus_u', t.subscription_id='sub_up'",
        params={"id": org_id})
    upgrade = {
        "type": "customer.subscription.updated", "id": "evt_17903_upgrade",
        "data": {"object": {
            "id": "sub_up", "customer": "cus_u", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID, "utm_source": "x"},
            "items": {"data": [{"price": {"id": "price_200proMM"}}]},
        }},
    }
    assert _webhook(tc, monkeypatch, upgrade).status_code == 200
    upgraded = [e for e in events if e["event"] == "plan_upgraded"]
    assert len(upgraded) == 1, events
    assert upgraded[0]["distinct_id"] == UID
    assert upgraded[0]["properties"] == {
        "org_id": org_id, "tier": "pro", "interval": "monthly",
        "currency": "usd", "utm_source": "x",
    }
    assert upgraded[0]["uuid"] == str(uuid.uuid5(
        uuid.NAMESPACE_URL, "tortoise:evt_17903_upgrade:plan_upgraded:pro"))

    same_tier = {
        "type": "customer.subscription.updated", "id": "evt_17903_same",
        "data": {"object": {
            "id": "sub_up", "customer": "cus_u", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID},
            "items": {"data": [{"price": {"id": "price_200proMM"}}]},
        }},
    }
    assert _webhook(tc, monkeypatch, same_tier).status_code == 200
    assert len([e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")]) == 1


def test_two_upgrades_of_one_subscription_get_distinct_uuids(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='solo', "
        "t.stripe_customer_id='cus_m', t.subscription_id='sub_m'",
        params={"id": org_id})
    pro = {
        "type": "customer.subscription.updated", "id": "evt_17903_up_pro",
        "data": {"object": {
            "id": "sub_m", "customer": "cus_m", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID},
            "items": {"data": [{"price": {"id": "price_200proMM"}}]},
        }},
    }
    team = {
        "type": "customer.subscription.updated", "id": "evt_17903_up_team",
        "data": {"object": {
            "id": "sub_m", "customer": "cus_m", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID},
            "items": {"data": [{"price": {"id": "price_300teamM"}}]},
        }},
    }
    assert _webhook(tc, monkeypatch, pro).status_code == 200
    assert _webhook(tc, monkeypatch, team).status_code == 200
    upgraded = [e for e in events if e["event"] == "plan_upgraded"]
    assert [e["properties"]["tier"] for e in upgraded] == ["pro", "team"]
    assert upgraded[0]["uuid"] != upgraded[1]["uuid"]


def test_out_of_order_subscription_update_then_checkout_emits_once(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.stripe_customer_id='cus_o'",
        params={"id": org_id})
    monkeypatch.setattr(StripeClient, "get_subscription", lambda self, sid: dict(FIXTURE_SUB))
    updated = {
        "type": "customer.subscription.updated", "id": "evt_17903_first",
        "data": {"object": {
            "id": "sub_o", "customer": "cus_o", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID, "utm_source": "x"},
            "items": {"data": [{"price": {"id": "price_200proMM"}}]},
        }},
    }
    checkout = {
        "type": "checkout.session.completed", "id": "evt_17903_second",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_o",
            "customer_details": {"email": "owner@example.com"},
            "subscription": "sub_o", "currency": "usd",
            "metadata": {"org_id": org_id, "user_id": UID,
                         "utm_source": "x", "price_id": "price_200proMM"},
        }},
    }
    assert _webhook(tc, monkeypatch, updated).status_code == 200
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
    started = [e for e in events if e["event"] == "subscription_started"]
    assert started, events
    # Both Stripe events for the one activation share the same deterministic
    # PostHog uuid, so PostHog collapses them to one event.
    expected_uuid = str(uuid.uuid5(
        uuid.NAMESPACE_URL, "tortoise:sub_o:subscription_started:pro"))
    assert {e["uuid"] for e in started} == {expected_uuid}


def test_checkout_retry_after_applied_webhook_still_emits(registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='pro', t.stripe_customer_id='cus_cr'",
        params={"id": org_id})
    monkeypatch.setattr(StripeClient, "get_subscription", lambda self, sid: dict(FIXTURE_SUB))
    event = {
        "type": "checkout.session.completed", "id": "evt_17903_checkout_retry",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_cr",
            "customer_details": {"email": "owner@example.com"},
            "subscription": "sub_cr", "currency": "usd",
            "metadata": {"org_id": org_id, "user_id": UID,
                         "price_id": "price_200proMM"},
        }},
    }
    assert _webhook(tc, monkeypatch, event).status_code == 200
    started = [e for e in events if e["event"] == "subscription_started"]
    assert len(started) == 1, events
    assert started[0]["uuid"] == str(uuid.uuid5(
        uuid.NAMESPACE_URL, "tortoise:sub_cr:subscription_started:pro"))


def test_subscription_activation_retry_emits_with_previous_incomplete_status(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='pro', t.stripe_customer_id='cus_ar', "
        "t.subscription_id='sub_ar'", params={"id": org_id})
    event = {
        "type": "customer.subscription.updated", "id": "evt_17903_act_retry",
        "data": {
            "object": {
                "id": "sub_ar", "customer": "cus_ar", "status": "active",
                "currency": "usd", "current_period_end": 9999999999,
                "metadata": {"user_id": UID},
                "items": {"data": [{"price": {"id": "price_200proMM"}}]},
            },
            "previous_attributes": {"status": "incomplete"},
        },
    }
    assert _webhook(tc, monkeypatch, event).status_code == 200
    started = [e for e in events if e["event"] == "subscription_started"]
    assert len(started) == 1, events


def test_retry_after_applied_upgrade_recovers_previous_tier_from_event(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='pro', t.stripe_customer_id='cus_ret', "
        "t.subscription_id='sub_ret'", params={"id": org_id})
    event = {
        "type": "customer.subscription.updated", "id": "evt_17903_retry",
        "data": {
            "object": {
                "id": "sub_ret", "customer": "cus_ret", "status": "active",
                "currency": "usd", "current_period_end": 9999999999,
                "metadata": {"user_id": UID, "utm_source": "x"},
                "items": {"data": [{"price": {"id": "price_200proMM"}}]},
            },
            "previous_attributes": {
                "items": {"data": [{"price": {"id": "price_100soloM"}}]},
            },
        },
    }
    assert _webhook(tc, monkeypatch, event).status_code == 200
    upgraded = [e for e in events if e["event"] == "plan_upgraded"]
    assert len(upgraded) == 1, events
    assert upgraded[0]["properties"]["tier"] == "pro"


def test_unpaid_or_incomplete_subscription_emits_no_conversion(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='free', t.stripe_customer_id='cus_f', "
        "t.subscription_id='sub_f'", params={"id": org_id})
    for etype, ev_id, status in (
        ("customer.subscription.updated", "evt_17903_incomplete", "incomplete"),
        ("customer.subscription.updated", "evt_17903_expired", "incomplete_expired"),
        ("customer.subscription.updated", "evt_17903_unpaid", "unpaid"),
    ):
        event = {
            "type": etype, "id": ev_id,
            "data": {
                "object": {
                    "id": "sub_f", "customer": "cus_f", "status": status,
                    "currency": "usd", "current_period_end": 9999999999,
                    "metadata": {"user_id": UID},
                    "items": {"data": [{"price": {"id": "price_200proMM"}}]},
                },
                "previous_attributes": {"status": "incomplete"},
            },
        }
        assert _webhook(tc, monkeypatch, event).status_code == 200
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")], events


def test_checkout_uses_metadata_tier_when_subscription_fetch_fails(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='free', t.stripe_customer_id='cus_mt'",
        params={"id": org_id})

    def _boom(self, sid):
        raise RuntimeError("stripe temporarily unavailable")

    monkeypatch.setattr(StripeClient, "get_subscription", _boom)
    checkout = {
        "type": "checkout.session.completed", "id": "evt_17903_meta_tier",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_mt",
            "customer_details": {"email": "owner@example.com"},
            "subscription": "sub_mt", "currency": "usd",
            "payment_status": "paid",
            "metadata": {"org_id": org_id, "user_id": UID,
                         "price_id": "price_200proMM"},
        }},
    }
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
    started = [e for e in events if e["event"] == "subscription_started"]
    assert len(started) == 1, events
    assert started[0]["properties"]["tier"] == "pro"


def test_delayed_checkout_emits_one_conversion_after_payment(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='free', t.stripe_customer_id='cus_u2'",
        params={"id": org_id})
    monkeypatch.setattr(StripeClient, "get_subscription", lambda self, sid: dict(FIXTURE_SUB))
    checkout = {
        "type": "checkout.session.completed", "id": "evt_17903_unpaid_session",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_u2",
            "customer_details": {"email": "owner@example.com"},
            "mode": "subscription", "subscription": "sub_u2", "currency": "usd",
            "payment_status": "unpaid",
            "metadata": {"org_id": org_id, "user_id": UID,
                         "price_id": "price_200proMM"},
        }},
    }
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")], events

    checkout["type"] = "checkout.session.async_payment_succeeded"
    checkout["id"] = "evt_17903_settled_session"
    checkout["data"]["object"]["payment_status"] = "paid"
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
    conversions = [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")]
    assert [(e["event"], e["uuid"]) for e in conversions] == [
        ("subscription_started", str(uuid.uuid5(
            uuid.NAMESPACE_URL, "tortoise:sub_u2:subscription_started:pro"))),
    ]



def test_paid_downgrade_emits_no_plan_upgraded(registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='team', t.stripe_customer_id='cus_d', "
        "t.subscription_id='sub_d'", params={"id": org_id})
    downgrade = {
        "type": "customer.subscription.updated", "id": "evt_17903_downgrade",
        "data": {"object": {
            "id": "sub_d", "customer": "cus_d", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID},
            "items": {"data": [{"price": {"id": "price_100soloM"}}]},
        }},
    }
    assert _webhook(tc, monkeypatch, downgrade).status_code == 200
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")]


def test_interval_uses_event_price_and_normalizes_vocabulary(monkeypatch):
    from tortoise.hosted_api import _paid_interval_currency

    monkeypatch.setenv("STRIPE_PRICE_IDS", json.dumps(CATALOG))
    data = {
        "currency": "usd",
        "items": {"data": [{"price": {
            "id": "price_200proAA",
            "recurring": {"interval": "year"},
        }}]},
    }
    # Subscription metadata is stale (checkout was monthly); the event's own
    # current price wins and resolves annual.
    assert _paid_interval_currency(
        "customer.subscription.updated", data,
        {"price_id": "price_200proMM"}) == ("annual", "usd")
    # Without a catalog entry, the Stripe payload's month/year vocabulary is
    # normalized to the catalog's monthly/annual.
    monkeypatch.setenv("STRIPE_PRICE_IDS", "{}")
    week_data = {
        "currency": "usd",
        "items": {"data": [{"price": {
            "id": "price_x", "recurring": {"interval": "month"},
        }}]},
    }
    assert _paid_interval_currency(
        "customer.subscription.updated", week_data, {}) == ("monthly", "usd")


async def _boom_prev_tier(sdk, org_id):
    raise RuntimeError("control plane unavailable")


def test_superseded_subscription_event_emits_no_conversion(
        registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='solo', t.stripe_customer_id='cus_s', "
        "t.subscription_id='sub_new'", params={"id": org_id})
    stale = {
        "type": "customer.subscription.updated", "id": "evt_17903_stale",
        "data": {
            "object": {
                "id": "sub_old", "customer": "cus_s", "status": "active",
                "currency": "usd", "current_period_end": 9999999999,
                "metadata": {"user_id": UID},
                "items": {"data": [{"price": {"id": "price_200proMM"}}]},
            },
            "previous_attributes": {
                "items": {"data": [{"price": {"id": "price_100soloM"}}]},
            },
        },
    }
    assert _webhook(tc, monkeypatch, stale).status_code == 200
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")], events


def test_previous_tier_read_failure_returns_500_without_claiming(
        registry, events, monkeypatch):
    import tortoise.hosted_api as ha

    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='solo', t.stripe_customer_id='cus_r', "
        "t.subscription_id='sub_r'", params={"id": org_id})
    monkeypatch.setattr(
        ha, "_stored_billing_state_for_webhook", _boom_prev_tier)
    event = {
        "type": "customer.subscription.updated", "id": "evt_17903_prevfail",
        "data": {"object": {
            "id": "sub_r", "customer": "cus_r", "status": "active",
            "currency": "usd", "current_period_end": 9999999999,
            "metadata": {"user_id": UID},
            "items": {"data": [{"price": {"id": "price_200proMM"}}]},
        }},
    }
    assert _webhook(tc, monkeypatch, event).status_code == 500
    seen = sdk._get_registry().query(
        "MATCH (w:WebhookEvent {event_id:$id}) RETURN w.event_id",
        params={"id": "evt_17903_prevfail"}).result_set
    assert seen == [], "a failed pre-read must leave the webhook marker unclaimed"
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")]


def test_cancel_and_telemetry_outage_do_not_emit_or_fail(registry, events, monkeypatch):
    tc, sdk, org_id = registry
    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='pro', t.stripe_customer_id='cus_c', "
        "t.subscription_id='sub_c'", params={"id": org_id})
    deleted = {
        "type": "customer.subscription.deleted", "id": "evt_17903_del",
        "data": {"object": {"id": "sub_c", "customer": "cus_c"}},
    }
    assert _webhook(tc, monkeypatch, deleted).status_code == 200
    assert not [e for e in events if e["event"] in (
        "plan_upgraded", "subscription_started")]

    sdk._get_registry().query(
        "MATCH (t:Team {id:$id}) SET t.tier='free', t.subscription_id='sub_c'",
        params={"id": org_id})
    monkeypatch.setattr(StripeClient, "get_subscription", lambda self, sid: dict(FIXTURE_SUB))
    monkeypatch.setattr(
        analytics.posthog, "capture",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("posthog down")))
    checkout = {
        "type": "checkout.session.completed", "id": "evt_17903_down",
        "data": {"object": {
            "client_reference_id": org_id, "customer": "cus_c",
            "customer_details": {"email": "owner@example.com"},
            "subscription": "sub_1", "currency": "usd",
            "metadata": {"org_id": org_id, "user_id": UID,
                         "price_id": "price_200proMM"},
        }},
    }
    assert _webhook(tc, monkeypatch, checkout).status_code == 200
