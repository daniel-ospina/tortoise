"""#18102 — agent-visible Free-plan billing guidance at confirmed limits only.

The approved behavior: real Free-plan quota and tier refusals carry the
canonical billing URL in structured form and in actionable copy beside support,
with usage/limit when known. Non-billable states stay untouched: server/meter
faults, request-size caps, abuse throttles, anonymous and paid plans, and batch
acknowledgements. A Free starter-token processing pause stores raw sessions and
is NOT a failure receipt, but it does carry the billing destination.
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from tortoise import hosted_api as ha
from tortoise import mcp_server as ms
from tortoise import quota
from tortoise.allowance_gate import MeterReading, enforce_allowances
from tortoise.quota import (
    BILLING_URL,
    QUOTA_REFUSAL_CODE,
    TIER_REQUIRED_CODE,
    QuotaCheckError,
    QuotaExceededError,
    enforce_org_limit,
    limit_refusal,
    quota_refusal_payload,
    tier_required_payload,
)

FREE = "free"


def _free_quota_exc() -> QuotaExceededError:
    return limit_refusal(
        "Team points limit reached (10). Upgrade your plan to increase it.",
        resource="points", used=7, limit=10, tier=FREE,
    )


def test_free_quota_refusal_is_structured_actionable_and_keeps_support():
    payload = quota_refusal_payload(_free_quota_exc())
    assert payload["code"] == QUOTA_REFUSAL_CODE
    assert payload["resource"] == "points"
    assert (payload["used"], payload["limit"]) == (7, 10)
    assert payload["billing_url"] == BILLING_URL
    message = payload["message"]
    assert BILLING_URL in message
    assert "support@premiselabs.co" in message
    assert "7 of 10" in message


def test_enforce_org_limit_carries_free_tier_into_the_payload(monkeypatch):
    monkeypatch.setattr(quota, "_count_resource", lambda *a, **k: 2)
    with pytest.raises(QuotaExceededError) as caught:
        enforce_org_limit(
            {"org_id": "team-18102", "tier": FREE, "max_points": 2},
            "points",
        )
    payload = quota_refusal_payload(caught.value)
    assert payload["billing_url"] == BILLING_URL
    assert (payload["used"], payload["limit"]) == (2, 2)
    assert BILLING_URL in payload["message"]


def test_allowance_gate_carries_free_tier_into_the_payload():
    with pytest.raises(QuotaExceededError) as caught:
        enforce_allowances(
            {"org_id": "team-18102-allowance", "tier": FREE,
             "max_extraction_tokens": 10},
            resource="sessions",
            meters={"capture_extraction": lambda _org: MeterReading(used=11)},
        )
    payload = quota_refusal_payload(caught.value)
    assert payload["billing_url"] == BILLING_URL
    assert payload["resource"] == "capture_extraction"
    assert (payload["used"], payload["limit"]) == (11.0, 10.0)


def test_rest_quota_gate_preserves_the_structured_billing_guidance():
    with pytest.raises(HTTPException) as caught:
        ha._run_quota_gate(
            "team-18102-rest", "points",
            lambda: (_ for _ in ()).throw(_free_quota_exc()))
    assert caught.value.status_code == 402
    detail = caught.value.detail
    assert detail["code"] == QUOTA_REFUSAL_CODE
    assert detail["billing_url"] == BILLING_URL
    assert detail["used"] == 7 and detail["limit"] == 10


@pytest.mark.parametrize("tier", ["anon", "solo", "pro", "team", None])
def test_non_free_quota_refusals_get_no_billing_nudge(tier):
    exc = limit_refusal(
        "Team points limit reached (10). Upgrade your plan to increase it.",
        resource="points", used=7, limit=10, tier=tier,
    )
    payload = quota_refusal_payload(exc)
    assert "billing_url" not in payload
    assert BILLING_URL not in payload["message"]


def test_non_billable_cases_do_not_get_billing_guidance():
    # Request-size/budget ceiling: a Free plan upgrade cannot lift it, even if
    # a caller passes the tier marker through the shared factory.
    value_budget = quota_refusal_payload(limit_refusal(
        "Session payload budget ceiling exceeded", resource="value_budget",
        tier=FREE,
    ))
    assert "billing_url" not in value_budget
    assert BILLING_URL not in value_budget["message"]
    # Without a real plan gate marker (the request-size call shape), no nudge.
    budget = quota_refusal_payload(limit_refusal(
        "Session payload budget ceiling exceeded", resource="value_budget"))
    assert "billing_url" not in budget
    # Server/meter fault is a different exception class and never a 402 nudge.
    fault = quota_refusal_payload(QuotaExceededError(
        "cohort spend cap reached", code="cohort_cost_cap"))
    assert "billing_url" not in fault
    # Batch acknowledgement payloads are not built by limit_refusal and keep
    # their own no-billing shape.
    ack = ms._detail_envelope(402, {
        "error_code": "BATCH_ACKNOWLEDGEMENT_REQUIRED",
        "message": "Re-send with acknowledge_overage=true to confirm.",
        "estimate": {"acknowledgement_required": True},
    })
    assert "billing_url" not in ack


def test_quota_check_fault_has_no_billing_guidance():
    with pytest.raises(QuotaCheckError) as caught:
        enforce_org_limit(
            {"org_id": "team-18102-fault", "tier": FREE}, "points")
    assert "billing_url" not in str(caught.value)


def test_free_second_graph_refusal_points_at_solo_with_cta_solo():
    with pytest.raises(HTTPException) as caught:
        asyncio.run(ha._provision_preflight({"id": "team-18102", "tier": FREE}))
    exc = caught.value
    assert exc.status_code == 402
    assert exc.headers == {"X-Upgrade-CTA": "solo"}
    detail = exc.detail
    assert detail["code"] == TIER_REQUIRED_CODE
    assert detail["feature"] == "custom_graphs"
    assert detail["current_tier"] == FREE
    assert detail["billing_url"] == BILLING_URL
    message = detail["message"]
    assert "Free includes 1 graph" in message
    assert "Solo ($19/mo) includes 2 graphs" in message
    assert "Builder" not in message
    assert "support@premiselabs.co" in message


def test_anonymous_second_graph_has_no_billing_nudge_and_solo_passes():
    with pytest.raises(HTTPException) as caught:
        asyncio.run(ha._provision_preflight({"id": "team-anon", "tier": "anon"}))
    detail = caught.value.detail
    assert detail["code"] == TIER_REQUIRED_CODE
    assert "billing_url" not in detail
    assert BILLING_URL not in detail["message"]
    assert caught.value.headers == {"X-Upgrade-CTA": "solo"}

    asyncio.run(ha._provision_preflight({"id": "team-solo", "tier": "solo"}))


def test_features_solo_does_not_offer_do_not_misroute_to_solo():
    invites = tier_required_payload(
        "Invites require the Builder or Team tier — upgrade to invite members",
        feature="invites", current_tier=FREE,
    )
    assert invites["billing_url"] == BILLING_URL
    assert "Builder or Team" in invites["message"]
    assert "Solo" not in invites["message"]

    # pricing.json marks hourly_backups "planned" for pro/team — no plan on sale
    # lifts it, so a Free refusal must not send the customer to buy one.
    with pytest.raises(HTTPException) as backup:
        ha._require_backup_tier({"tier": FREE})
    bdetail = backup.value.detail
    assert "billing_url" not in bdetail
    assert BILLING_URL not in bdetail["message"]
    assert "Builder feature" in bdetail["message"]
    assert "Solo" not in bdetail["message"]


def test_team_join_nudge_is_suppressed_but_no_upgrade_by_the_caller_fixes_it():
    # The gate compares the TARGET organization's tier while the Billing page
    # upgrades the CALLER's workspace — the link would sell a plan that leaves
    # the gate shut (the dashboard hides this CTA for the same reason).
    join = tier_required_payload(
        "You already have a free team — this team requires a paid plan to join",
        feature="team_join", current_tier=FREE,
    )
    assert "billing_url" not in join
    assert BILLING_URL not in join["message"]
    assert join["feature"] == "team_join"


def test_second_graph_copy_falls_back_when_the_catalog_has_no_solo(
        tmp_path, monkeypatch):
    """Unknown tiers resolve to Free's name/price/limits, so the guard must
    check the catalog itself rather than wait for an exception."""
    import json as _json
    from pathlib import Path as _Path

    from tortoise import pricing as _pricing

    data = _json.loads(_Path(_pricing._PRICING_PATH).read_text(encoding="utf-8"))
    data["tiers"].pop("solo", None)
    mutated = tmp_path / "no-solo.json"
    mutated.write_text(_json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(_pricing, "_PRICING_PATH", str(mutated))
    _pricing.reload()
    try:
        message = ha._free_second_graph_message()
    finally:
        monkeypatch.undo()
        _pricing.reload()
    assert message == (
        "Free includes 1 graph. Upgrade to a paid plan to create another graph.")
    assert "$0/mo" not in message


def test_mcp_safe_free_quota_refusal_keeps_numeric_code_and_adds_billing():
    token = ms._transport_mode.set("http")
    try:
        out = ms._safe(lambda: (_ for _ in ()).throw(_free_quota_exc()))
        assert isinstance(out, ms._SafeError)
        assert out["code"] == ms.ERR_QUOTA
        assert out["error_code"] == QUOTA_REFUSAL_CODE
        assert out["billing_url"] == BILLING_URL
        assert out["used"] == 7 and out["limit"] == 10
        assert BILLING_URL in out["error"]
        assert "support@premiselabs.co" in out["error"]

        paid = limit_refusal(
            "Team points limit reached (10). Upgrade your plan to increase it.",
            resource="points", used=7, limit=10, tier="pro")
        paid_out = ms._safe(lambda: (_ for _ in ()).throw(paid))
        assert paid_out == {"error": str(paid), "code": ms.ERR_QUOTA}

        fault = ms._safe(lambda: (_ for _ in ()).throw(
            QuotaCheckError("team limits unreadable")))
        assert fault["code"] == ms.ERR_QUOTA_SERVER
        assert "billing_url" not in fault

        request_cap = ms._safe(lambda: (_ for _ in ()).throw(
            QuotaExceededError("items exceed the batch cap")))
        assert request_cap == {"error": "items exceed the batch cap",
                               "code": ms.ERR_QUOTA}
    finally:
        ms._transport_mode.reset(token)


def test_mcp_capture_detail_envelope_promotes_free_billing_url():
    detail = tier_required_payload(
        "Free includes 1 graph. Solo ($19/mo) includes 2 graphs. "
        "Upgrade to create another graph.",
        feature="custom_graphs", current_tier=FREE,
    )
    out = ms._detail_envelope(402, detail)
    assert out["error_code"] == TIER_REQUIRED_CODE
    assert out["billing_url"] == BILLING_URL
    assert out["feature"] == "custom_graphs"
    assert BILLING_URL in out["error"]


def test_free_starter_pause_keeps_raw_sessions_and_distinguishes_failure():
    free_warning = ha._processing_pause_warning(
        "starter", None, tier=FREE)
    assert "Raw sessions are still stored" in free_warning
    assert "Nothing is lost" in free_warning
    assert BILLING_URL in free_warning
    assert "paid plan" in free_warning

    for other in ("solo", "anon", None):
        warning = ha._processing_pause_warning("starter", None, tier=other)
        assert "Raw sessions are still stored" in warning
        assert BILLING_URL not in warning

    # Monthly paid pause keeps its renewal copy and gets no Free upgrade nudge.
    monthly = ha._processing_pause_warning(
        "monthly", "2030-02-01T00:00:00Z", tier="solo")
    assert "Processing resumes" in monthly
    assert BILLING_URL not in monthly

    # Structured billing URL only for the confirmed Free starter pause.
    assert ha._free_starter_billing_url(
        {"tier": FREE}, ("starter", None)) == BILLING_URL
    assert ha._free_starter_billing_url(
        {"tier": "solo"}, ("starter", None)) is None
    assert ha._free_starter_billing_url(
        {"tier": "anon"}, ("starter", None)) is None
    assert ha._free_starter_billing_url(
        {"tier": FREE}, ("monthly", "2030-02-01")) is None
    assert ha._free_starter_billing_url(
        {"tier": FREE}, ("meter-unavailable", None)) is None
