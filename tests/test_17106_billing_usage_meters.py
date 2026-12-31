"""#17106 — /v1/team exposes the Billing usage card's plan-dimension meters.

Limits come from product/pricing.json (decimal SI); unreadable or unimplemented
meters stay None so the dashboard renders "—" instead of a fabricated 0.
"""

from __future__ import annotations

import asyncio
import types

import pytest
from fastapi.testclient import TestClient


class _FakeG:
    def query(self, *_a, **_kw):
        return types.SimpleNamespace(result_set=[[3]])


class _FakeProj:
    def __init__(self):
        self.g = _FakeG()


class _FakeSdk:
    def _get_proj(self):
        return _FakeProj()


def _client_for(monkeypatch, *, tier: str, capture_usage: dict, graph_reading):
    import tortoise.allowance_gate as ag
    import tortoise.hosted_api as ha
    import tortoise.metering as metering
    import tortoise.pricing as pricing
    import tortoise.quota as quota

    lim = pricing.tier_limits(tier)
    org = {
        "org_id": f"org-17106-{tier}",
        "tier": tier,
        "max_users": lim["max_users_per_team"],
        "max_graphs": lim["max_graphs_per_team"],
        "max_api_keys": lim["max_api_keys"],
        "max_points": None,
    }

    async def _sync_offload(fn, *, op: str, timeout: float | None = None):
        return fn()

    monkeypatch.setattr(ha, "_graph_offload", _sync_offload)
    monkeypatch.setattr(ha, "_org_sdk_for_credential", lambda _org: _FakeSdk())
    monkeypatch.setattr(quota, "count_org_usage", lambda *_a, **_kw: 3)
    monkeypatch.setattr(ha, "_org_is_anon_off_loop", lambda _oid: asyncio.sleep(0, result=False))
    monkeypatch.setattr(ha, "_default_checkout_price_id", lambda: None)
    monkeypatch.setattr(ha, "_checkout_price_ids", lambda: {})
    monkeypatch.setattr(
        metering,
        "get_current_usage",
        lambda _oid: {
            "write_ops_used": 12,
            "write_ops_limit": 10000,
            "period": "2026-12",
            "overage_eligible": False,
            "overage_cost_usd": None,
        },
    )
    monkeypatch.setattr(metering, "get_ask_usage", lambda _oid: {})
    monkeypatch.setattr(metering, "get_embedding_usage", lambda _oid: {})
    monkeypatch.setattr(metering, "get_retrieval_usage", lambda _oid: {})
    def read_capture(_oid, *, lifetime):
        assert lifetime == (tier in ("free", "anon"))
        return dict(capture_usage)

    monkeypatch.setattr(metering, "get_capture_usage", read_capture)
    monkeypatch.setattr(ag, "read_dimension", lambda _dim, _oid, meter=None: graph_reading)

    ha.app.dependency_overrides[ha.get_current_org_session_ungated] = lambda: dict(org)
    return TestClient(ha.app), ha


@pytest.mark.parametrize(
    ("tier", "ingest_limit", "starter_period", "postgres_limit", "graph_limit"),
    [
        ("free", 500_000, "starter", 250_000_000, 0),
        ("solo", 2_500_000, "2026-12", 1_000_000_000, 75),
        ("pro", 3_500_000, "2026-12", 1_250_000_000, 100),
        ("team", 20_000_000, "2026-12", 7_500_000_000, 600),
    ],
)
def test_v1_team_plan_dimension_limits_and_honest_nulls(
    monkeypatch, tier, ingest_limit, starter_period, postgres_limit, graph_limit
):
    from tortoise.allowance_gate import MeterReading

    capture = {
        "measured": False,
        "unmeasured_reason": "absent" if tier == "free" else "read_error",
        "capture_tokens_in": 0,
        "capture_tokens_out": 0,
        "capture_tokens_total": 0,
        "period": "2026-12",
    }
    graph = MeterReading(used=42.5) if tier != "free" else None
    client, ha = _client_for(monkeypatch, tier=tier, capture_usage=capture, graph_reading=graph)
    try:
        resp = client.get("/v1/team")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    finally:
        ha.app.dependency_overrides.clear()

    assert body["ingest_tokens_limit"] == ingest_limit
    assert body["ingest_tokens_period"] == starter_period
    assert body["max_postgres_storage_bytes"] == postgres_limit
    assert body["max_graph_storage_mb"] == graph_limit
    # Per-org Postgres byte meter is still unimplemented — never fabricated.
    assert body["postgres_storage_bytes_used"] is None
    if tier == "team":
        assert body["max_users"] is None
        assert body["max_graphs"] is None
        assert body["max_api_keys"] is None
    if tier == "free":
        assert body["ingest_tokens_used"] == 0
        assert body["graph_storage_mb_used"] is None
    else:
        # read_error is unreadable, not a genuine zero.
        assert body["ingest_tokens_used"] is None
        assert body["graph_storage_mb_used"] == pytest.approx(42.5)


def test_v1_team_measured_capture_tokens_and_legacy_fields_preserved(monkeypatch):
    capture = {
        "measured": True,
        "unmeasured_reason": None,
        "capture_tokens_in": 1_200_000,
        "capture_tokens_out": 0,
        "capture_tokens_total": 1_200_000,
        "period": "2026-12",
    }
    client, ha = _client_for(monkeypatch, tier="pro", capture_usage=capture, graph_reading=None)
    try:
        resp = client.get("/v1/team")
        assert resp.status_code == 200, resp.text
        body = resp.json()
    finally:
        ha.app.dependency_overrides.clear()

    assert body["ingest_tokens_used"] == 1_200_000
    assert body["graph_storage_mb_used"] is None
    # API backwards compatibility: legacy fields stay present.
    assert body["write_ops_used"] == 12
    assert body["write_ops_limit"] == 10000
    assert body["write_ops_period"] == "2026-12"
    assert body["nodes_used"] == 3
    assert body["max_nodes"] == 100000


def test_v1_team_empty_renewal_keeps_monthly_capture_period(monkeypatch):
    capture = {"measured": False, "unmeasured_reason": "absent", "period": "2027-01"}
    client, ha = _client_for(monkeypatch, tier="pro", capture_usage=capture, graph_reading=None)
    try:
        response = client.get("/v1/team")
        assert response.status_code == 200, response.text
        body = response.json()
    finally:
        ha.app.dependency_overrides.clear()

    assert body["ingest_tokens_used"] == 0
    assert body["ingest_tokens_period"] == "2027-01"
    assert body["write_ops_period"] == "2026-12"
