"""Capacity wallet #14245. All Stripe and control-plane I/O is fake."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from uuid import uuid4

import pytest

from tools.grant_credit import main
from tortoise import billing, metering, quota
from tortoise import credit_ledger as credit
from tortoise import supabase_control as sb


@pytest.fixture
def wallet(monkeypatch):
    ledger = credit.MemoryLedger()
    ledger.control = Mock()
    monkeypatch.setattr(credit.Ledger, "hosted", lambda: ledger)
    return ledger


def test_precision_and_five_states():
    assert [credit.token_cost(n) for n in (0, 1, 2, 1_000_000)] == [0, 1, 3, 1_500_000]
    for balance, cap, spent, included, state, stop in [
        (0, None, 0, True, "A_included", 0),
        (6, None, 4, False, "B_balance", 6),
        (0, 10, 1, False, "C_overdraft", 4),
        (30, 10, 10, False, "D_cap", 10),
        (0, 0, 0, False, "D_cap", 0),
        (-4, 10, 7, False, "E_exhausted", 0),
        (-1, None, 0, False, "E_exhausted", 0),
    ]:
        v = credit.evaluate(balance=balance, spent=spent, cap=cap, allowance=10, included=included)
        assert (v.state, v.hard_stop_microusd) == (state, stop)


def test_funded_wallet_cannot_exceed_remaining_cap():
    v = credit.evaluate(balance=30, spent=9, cap=10, allowance=10)
    assert v.available_microusd == 1


def test_invalid_debit_and_unconfirmed_grant():
    cp = Mock()
    ledger = credit.Ledger(cp)
    org = str(uuid4())
    with pytest.raises(ValueError, match="invalid debit"):
        ledger.post(org, "overage_debit", 1, "debit", "test",
                    dimension=credit.INGEST, period="window")
    cp.rpc_value.assert_not_called()
    cp.rpc_value.return_value = False
    with pytest.raises(RuntimeError, match="unconfirmed credit posting"):
        ledger.post(org, "comped_internal", 1, "grant", "test")


def test_atomic_fungible_balance(wallet):
    org = str(uuid4())
    wallet.post(org, "comped_internal", 12, "grant", "test")
    with pytest.raises(ValueError):
        wallet.post(org, "comped_internal", 13, "grant", "test")

    def debit(n):
        return wallet.post(
            org,
            "overage_debit",
            -3,
            str(n),
            "test",
            period="window",
            dimension=credit.DIMENSIONS[n % 3],
        )

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(debit, range(16)))
    assert sum(results) == 4
    assert debit(results.index(True))
    assert wallet.summary(org, "next") == dict(balance=0, spent=0, cap=None)


def test_operator_and_gate(monkeypatch, wallet):
    org = str(uuid4())
    args = [
        "--org-id",
        org,
        "--amount-usd",
        "1.50",
        "--idempotency-key",
        "test",
        "--reason",
        "test",
    ]
    main(args)
    assert not wallet.entries
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(
        quota,
        "resolve_org_limits",
        lambda _: dict(tier="solo", _extraction_token_allowance=2500000),
    )
    monkeypatch.setattr(
        metering,
        "get_capture_usage",
        lambda *_, **__: dict(measured=True, period_start="window",
                              capture_tokens_total=2500000),
    )
    monkeypatch.delenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raising=False)
    assert not credit.check_paid_capture(org)
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    assert credit.check_paid_capture(org)
    main([*args, "--apply"])
    main([*args, "--apply"])
    assert not credit.check_paid_capture(org)
    assert wallet.post(
        org,
        "overage_debit",
        -credit.token_cost(1_000_000),
        "use",
        "test",
        period="window",
        dimension=credit.INGEST,
    )
    assert credit.check_paid_capture(org)
    monkeypatch.setattr(quota, "resolve_org_limits", lambda _: dict(tier="free"))
    assert not credit.check_paid_capture(org)


def test_paid_cap_flag_uses_env_truthy_vocabulary(monkeypatch):
    monkeypatch.delenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raising=False)
    assert credit.paid_cap_armed() is False
    for raw in ("", "0", "false", "off", "no", "garbage"):
        monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raw)
        assert credit.paid_cap_armed() is False, raw
    for raw in ("1", "true", "yes", "on", " TRUE ", "On"):
        monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raw)
        assert credit.paid_cap_armed() is True, raw


def test_subscription_gross_credit_and_isolation(monkeypatch, wallet):
    org = str(uuid4())
    price = str(uuid4())
    monkeypatch.setenv("STRIPE_OVERAGE_MONTHLY_PRICE_ID", price)
    monkeypatch.setattr(sb, "org_id_for_stripe_customer", lambda *_: org)
    meta = dict(funding="stripe_overage_sub", org_id=org)
    line = dict(subtotal=1200, pricing={"price_details": {"price": price}})
    data = dict(
        id="invoice",
        customer="customer",
        status="paid",
        currency="usd",
        amount_paid=0,
        billing_reason="subscription_cycle",
        lines={"data": [line]},
        parent={"subscription_details": {"metadata": meta}},
    )
    for _ in range(2):
        assert billing._apply_credit_event(dict(type="invoice.paid", data={"object": data}))
    assert wallet.summary(org, "next")["balance"] == 12_000_000
    assert billing._apply_credit_event(dict(type="invoice.payment_failed", data={"object": data}))
    sub = dict(status="active", metadata=meta)
    assert billing._select_current_subscription([sub]) is None
    assert billing._apply_credit_event(
        dict(type="customer.subscription.deleted", data={"object": sub})
    )
    for proration in ({"proration": True},
                      {"parent": {"subscription_item_details": {"proration": True}}}):
        data["lines"]["data"] = [{**line, **proration}]
        with pytest.raises(billing.BillingError, match="proration"):
            billing._apply_credit_event(dict(type="invoice.paid", data={"object": data}))
    data["lines"]["data"] = []
    with pytest.raises(billing.BillingError):
        billing._apply_credit_event(dict(type="invoice.paid", data={"object": data}))


def test_topup_paid_once(monkeypatch, wallet):
    org = str(uuid4())
    price = str(uuid4())
    monkeypatch.setenv("STRIPE_CREDIT_TOPUP_PRICE_ID", price)
    monkeypatch.setattr(sb, "org_id_for_stripe_customer", lambda *_: org)
    data = dict(
        metadata=dict(funding="stripe_topup", funding_price=price, org_id=org),
        customer="customer",
        currency="usd",
        id="session",
        amount_subtotal=500,
        mode="payment",
        payment_status="unpaid",
        client_reference_id=org,
    )
    event = dict(type="checkout.session.completed", data={"object": data})
    assert billing._apply_credit_event(event)
    assert not wallet.entries
    data["payment_status"] = "paid"
    assert billing._apply_credit_event(event)
    event["type"] = "checkout.session.async_payment_succeeded"
    assert billing._apply_credit_event(event)
    assert wallet.summary(org, "next")["balance"] == 5_000_000
    data["client_reference_id"] = str(uuid4())
    with pytest.raises(billing.BillingError):
        billing._apply_credit_event(event)


def test_checkout_defaults_to_once(monkeypatch, wallet):
    org = str(uuid4())
    client = Mock()
    monkeypatch.setattr(billing, "StripeClient", lambda: client)
    monkeypatch.setattr(sb, "owner_user_id", lambda *_: "owner")
    monkeypatch.setattr(credit, "paid_allowance", lambda _: 1)
    monkeypatch.setattr(
        billing, "org_billing_identity", lambda *_: dict(stripe_customer_id="customer")
    )
    kwargs = dict(success_url="success", cancel_url="cancel", request_id="request")
    monkeypatch.delenv("STRIPE_CREDIT_TOPUP_PRICE_ID", raising=False)
    with pytest.raises(billing.BillingConfigError):
        billing._create_credit_checkout(org, "owner", **kwargs)
    monkeypatch.setenv("STRIPE_CREDIT_TOPUP_PRICE_ID", str(uuid4()))
    monkeypatch.setenv("STRIPE_OVERAGE_MONTHLY_PRICE_ID", str(uuid4()))
    with pytest.raises(billing.BillingError):
        billing._create_credit_checkout(org, "member", **kwargs)
    client._request.return_value = dict(url="checkout", data=[])
    for settings, expected in [({}, "payment"), ({"monthly": True}, "subscription")]:
        assert billing._create_credit_checkout(org, "owner", **settings, **kwargs) == "checkout"
        assert client._request.call_args.kwargs["params"]["mode"] == expected
    client._request.return_value = dict(data=[dict(metadata=dict(funding="stripe_overage_sub"))])
    with pytest.raises(billing.BillingError):
        billing._create_credit_checkout(org, "owner", monthly=True, **kwargs)


def test_subscription_pagination_and_recover_open_checkout(monkeypatch, wallet):
    client = billing.StripeClient(secret_key="unused")
    meta = dict(funding="stripe_overage_sub")
    fetch = Mock(
        side_effect=[
            dict(data=[dict(id="funding", metadata=meta)], has_more=True),
            dict(data=[dict(id="plan")], has_more=False),
        ]
    )
    monkeypatch.setattr(client, "_request", fetch)
    assert client.list_subscriptions("customer") == [{"id": "plan"}]
    assert fetch.call_args.kwargs["params"]["starting_after"] == "funding"

    org = str(uuid4())
    price = str(uuid4())
    monkeypatch.setenv("STRIPE_OVERAGE_MONTHLY_PRICE_ID", price)
    monkeypatch.setattr(billing, "StripeClient", lambda: client)
    monkeypatch.setattr(sb, "owner_user_id", lambda *_: "owner")
    monkeypatch.setattr(credit, "paid_allowance", lambda _: 1)
    monkeypatch.setattr(
        billing, "org_billing_identity", lambda *_: dict(stripe_customer_id="customer")
    )
    meta.update(request="retry", funding_price=price, org_id=org, quantity="1")
    fetch.side_effect = [
        dict(data=[dict(id="base")], has_more=True),
        dict(data=[]),
        dict(data=[dict(id="other")], has_more=True),
        dict(data=[dict(metadata=meta, url="open")]),
    ]
    assert (
        billing._create_credit_checkout(
            org,
            "owner",
            monthly=True,
            request_id="retry",
            success_url="success",
            cancel_url="cancel",
        )
        == "open"
    )


@pytest.mark.parametrize("mode", ["credit-paused", "m2-retry-deferred"])
def test_pause_is_deferred(mode):
    from tortoise.__main__ import _credit_pause_remedy, _deferral_reason
    from tortoise.sdk import _capture_filing_block

    assert _deferral_reason({"extraction_mode": mode}) == mode
    assert (
        _capture_filing_block(None, "session", [], {"mode": mode})["verdict"]
        == "not_applicable"
    )
    assert "cap" in _credit_pause_remedy({"credit_pause_reason": "cap"})
    assert "Add capacity" not in _credit_pause_remedy({"credit_pause_reason": "unavailable"})


def test_pause_reason_distinguishes_cap_from_meter_fault(monkeypatch, wallet):
    org = str(uuid4())
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(
        quota,
        "resolve_org_limits",
        lambda _: dict(tier="solo", _extraction_token_allowance=2500000),
    )
    monkeypatch.setattr(
        metering,
        "get_capture_usage",
        lambda *_, **__: dict(measured=True, period_start="window",
                              capture_tokens_total=2500000),
    )
    wallet.post(org, "comped_internal", 5_000_000, "grant", "test")
    assert credit.check_paid_capture(org) is None
    wallet.caps[(org, credit.INGEST)] = 0
    assert credit.check_paid_capture(org) == "cap"
    wallet.caps.clear()
    monkeypatch.setattr(
        metering,
        "get_capture_usage",
        lambda *_, **__: dict(measured=False, unmeasured_reason="unavailable"),
    )
    assert credit.check_paid_capture(org) == "unavailable"


def test_missing_migration_keeps_cap_and_meter_together(monkeypatch):
    cp = Mock()
    monkeypatch.setattr(credit, "_ledger_missing", False)
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", lambda: cp)
    monkeypatch.setattr(metering, "_supabase_mode", lambda: True)
    monkeypatch.delenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", raising=False)
    credit.check_ledger_rollout()
    cp.rpc_value.assert_not_called()
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    cp.rpc_value.side_effect = RuntimeError("Supabase control-plane RPC failed (credit_summary): HTTP 404")
    credit.check_ledger_rollout()
    limits = {"org_id": str(uuid4())}
    quota._arm_extraction(limits, "solo")
    assert limits["max_extraction_tokens"] == 2_500_000
    legacy = Mock()
    monkeypatch.setattr(sb, "metering_increment_capture_cost", legacy)
    pending = []
    metering._record_capture_usage_locked(
        limits["org_id"], metering._calendar_month_period(), "", calls=1,
        cost_usd=0, tokens_in=1, tokens_out=2, pending=pending,
    )
    assert not pending
    legacy.assert_called_once()
    cp.rpc.assert_not_called()
    cp.rpc_value.side_effect = None
    credit.check_ledger_rollout()
    assert quota.extraction_overage_available(limits["org_id"])
    cp.rpc_value.side_effect = RuntimeError("timeout")
    with pytest.raises(RuntimeError, match="timeout"):
        credit.check_ledger_rollout()
    assert credit.paid_cap_armed()


def test_paid_meter_uses_single_rpc(monkeypatch):
    org = str(uuid4())
    cp = Mock()
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(metering, "_supabase_mode", lambda: True)
    monkeypatch.setattr(sb, "get_control_plane", lambda: cp)
    monkeypatch.setattr(credit, "paid_allowance", lambda _: 2500000)
    period = metering._calendar_month_period()
    metering._record_capture_usage_locked(
        org, period, "", calls=1, cost_usd=0, tokens_in=1, tokens_out=2, pending=[]
    )
    cp.rpc.assert_called_once()
    name, args = cp.rpc.call_args.args
    assert name == "credit_meter_capture"
    assert args["p_input"] + args["p_output"] == 3
    assert args["p_period"] == period.start_iso
    assert args["p_included"] == 2500000


def test_paid_document_can_cross_allowance(monkeypatch, wallet):
    from tortoise import document_budget

    org = str(uuid4())
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    usage = dict(measured=False, unmeasured_reason="absent", period_start="window")
    monkeypatch.setattr(metering, "get_capture_usage",
                        lambda *_, **__: usage)
    limits = dict(tier="solo", _extraction_token_allowance=2500000)
    wallet.post(org, "comped_internal", 1500, "grant", "test")
    assert document_budget.remaining_document_tokens(org, limits) == 2501000
    usage.update(measured=True, capture_tokens_total=2499999)
    assert document_budget.remaining_document_tokens(org, limits) == 1001
    # One microdollar buys the first odd token but cannot finish a pair.
    wallet.post(org, "adjustment", -1499, "correction", "test")
    usage.update(capture_tokens_total=2500000)
    assert document_budget.remaining_document_tokens(org, limits) == 1
    usage.update(capture_tokens_total=2500001)
    assert document_budget.remaining_document_tokens(org, limits) == 0
    usage.update(capture_tokens_total=-1)
    assert document_budget.remaining_document_tokens(org, limits) == 0


def test_armed_ledger_owns_paid_overage_from_resolved_limits(monkeypatch, wallet):
    from tortoise import document_budget
    from tortoise import supabase_control as cp

    org = str(uuid4())
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(cp, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(cp, "get_control_plane", lambda: object())
    monkeypatch.setattr(cp, "is_anon_org", lambda *_: False)
    monkeypatch.setattr(cp, "_orgs_row_fail_soft", lambda *a, **kw: {"tier": "solo"})
    usage = dict(measured=True, period_start="window", capture_tokens_total=2_500_000)
    monkeypatch.setattr(metering, "get_capture_usage",
                        lambda *_, **__: usage)

    limits = quota.resolve_org_limits(org)
    assert "max_extraction_tokens" not in limits
    assert limits["_extraction_token_allowance"] == 2_500_000
    # The legacy allowance gate must not pause at the included allowance; the
    # credit ledger's own gate owns spending beyond it.
    assert quota.check_extraction_allowance(limits, allow_pause=True) is None

    wallet.post(org, "comped_internal", 1500, "grant", "test")
    assert document_budget.remaining_document_tokens(org, limits) == 1000
    assert credit.check_paid_capture(org) is None


def test_website_seed_keeps_the_armed_ledger_allowance(monkeypatch, wallet):
    from tortoise import document_budget
    from tortoise import supabase_control as cp
    from tortoise import website_seed_routes as seed

    org = str(uuid4())
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(cp, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(cp, "get_control_plane", lambda: object())
    monkeypatch.setattr(cp, "_orgs_row_fail_soft", lambda *a, **kw: {"tier": "solo"})
    monkeypatch.setattr(
        metering,
        "get_capture_usage",
        lambda *_, **__: dict(measured=True, period_start="window",
                              capture_tokens_total=2_400_000),
    )
    limits = quota.resolve_org_limits(org)
    effective = seed._effective_seed_limits(org, limits)
    assert "max_extraction_tokens" not in effective
    wallet.post(org, "comped_internal", 1_500_000, "grant", "test")
    assert document_budget.remaining_document_tokens(org, effective) == 1_100_000


def test_armed_paid_gates_fail_closed_on_dropped_increment(monkeypatch, wallet):
    from tortoise import document_budget

    org = str(uuid4())
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(sb, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(credit, "paid_allowance", lambda _: 2_500_000)
    checks = []

    def usage(_org_id, *, lifetime=False, check_drops=False):
        checks.append(check_drops)
        return dict(measured=False, unmeasured_reason="unmetered_increment",
                    period="2026-12",
                    period_start="2026-12-01T00:00:00+00:00")

    monkeypatch.setattr(metering, "get_capture_usage", usage)
    assert credit.check_paid_capture(org) == "unavailable"
    limits = dict(tier="solo", _extraction_token_allowance=2_500_000)
    assert document_budget.remaining_document_tokens(org, limits) == 0
    assert checks and all(checks)


def test_annual_invoice_months_share_anchor(monkeypatch):
    from datetime import UTC, datetime

    start = datetime(2027, 1, 31, 14, tzinfo=UTC)
    annual = metering.MeteringPeriod(start, start.replace(year=2028))
    feb = datetime(2027, 2, 28, 14, tzinfo=UTC)
    march = datetime(2027, 3, 31, 14, tzinfo=UTC)
    assert metering._allowance_month(annual, feb) == metering.MeteringPeriod(feb, march)
    assert metering._allowance_month(annual, march).start == march
    assert metering._allowance_month(annual, annual.end).end == annual.end
    leap = metering.MeteringPeriod(feb, feb.replace(year=2028, day=29))
    assert metering._allowance_month(leap, feb.replace(year=2028)) == metering.MeteringPeriod(
        feb.replace(year=2028, month=1), leap.end
    )

    cp = Mock()
    cp.rpc_value.return_value = dict(measured=True, capture_tokens_in=3, capture_tokens_out=2)
    monkeypatch.setenv("TORTOISE_ARM_PAID_EXTRACTION_CAP", "1")
    monkeypatch.setattr(metering, "_supabase_mode", lambda: True)
    monkeypatch.setattr(metering, "_current_period", lambda _: annual)
    monkeypatch.setattr(sb, "get_control_plane", lambda: cp)
    monkeypatch.setattr(credit, "paid_allowance", lambda _: 2500000)
    org = str(uuid4())
    usage = metering.get_capture_usage(org)
    assert usage["capture_tokens_total"] == 5
    metering._record_capture_usage_locked(
        org, annual, "", calls=1, cost_usd=0, tokens_in=2, tokens_out=2, pending=[]
    )
    assert cp.rpc.call_args.args[1]["p_month"] == usage["period_start"]
    assert cp.rpc.call_args.args[1]["p_period"] == annual.start_iso
    assert cp.rpc.call_args.args[1]["p_end"] == annual.end_iso
