"""#13526 — health top-level honesty and record-first quota truth.

Two defects are pinned here, both on the health/quota report a lane reads before
its mandated graph write:

1. ``tortoise_health`` returned a bare ``status: "ok"`` while ``quota.state``
   was ``"closed"`` (points cap, missing/unreadable limit, gate fault, or an
   unarmed record-first ``graph_storage`` hard stop). A genuinely closed write
   path must degrade the top-level status away from ``"ok"``.
2. With ``TORTOISE_RECORD_DSN`` armed (#13829 / #16385), ``truth_carried=True``
   writes commit to the Postgres record and the FalkorDB derived cache fold is
   declined via ``CacheFoldDenial`` instead of raising ``QuotaExceededError``.
   The report must not falsely claim ``quota.state == "closed"`` / "raises for
   this write"; it reports the write as available (``open``) alongside the
   ``graph_storage`` figures, per-graph breakdown, and the degraded cache fold.

All three behaviors are driven through the real report/gate seams: only the
meter reading and the health metrics stub are injected, never a fabricated
refusal or a monkeypatched ``org_quota_state`` result.
"""
from __future__ import annotations

import contextvars
from datetime import UTC, datetime

import pytest

from tortoise import pricing
from tortoise.allowance_gate import (
    DIMENSIONS,
    MeterReading,
    reset_signal_state_for_tests,
)

ORG = "team-13526-health"
PRO_CAP_MB = float(pricing.storage_limits("pro")["max_graph_storage_mb"])
_STORAGE_BAND = next(d for d in DIMENSIONS if d.dimension == "graph_storage")
PRO_HARD_STOP_MB = PRO_CAP_MB * _STORAGE_BAND.cap_band.refuse_at
PER_GRAPH = {"org_team_g_aaa": 250.0, "org_team_g_bbb": 79.0}


def _ctx(value):
    var = contextvars.ContextVar("test_13526_health", default=None)
    var.set(value)
    return var


def _fresh_meter(used: float, per_graph_mb=None):
    reading = MeterReading(
        used=used,
        measured_at=datetime.now(UTC).isoformat(),
        estimated=True,
        per_graph_mb=per_graph_mb,
    )
    return lambda: (lambda _org: reading)


@pytest.fixture(autouse=True)
def _clean():
    reset_signal_state_for_tests()
    yield
    reset_signal_state_for_tests()


def _wire_health(monkeypatch, limits: dict) -> None:
    import tortoise.mcp_server as mcp
    from tortoise import mcp_auth

    monkeypatch.setattr(mcp, "_get_org_sdk", lambda: object())
    monkeypatch.setattr(mcp, "_transport_mode", _ctx("http"))
    monkeypatch.setattr(mcp.monitoring, "metrics", lambda sdk=None, setup_timeout=None: {
        "status": "ok", "db": {"ok": True}, "graph_size": 10})
    monkeypatch.setattr(mcp, "_carry_allowances", lambda carried, resource: carried)
    monkeypatch.setattr(mcp_auth, "_current_org_id", _ctx(ORG))
    monkeypatch.setattr(mcp_auth, "_current_org_limits", _ctx(limits))


def _limits(**overrides) -> dict:
    return {"org_id": ORG, "tier": "pro", "max_points": None,
            "max_graph_storage_mb": PRO_CAP_MB, **overrides}


def test_a_genuinely_closed_quota_changes_top_level_status_away_from_ok(
        monkeypatch):
    """An unarmed record-first graph_storage hard stop is genuinely closed."""
    import tortoise.allowance_gate as ag

    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.setattr(ag, "make_cached_graph_storage_meter",
                        _fresh_meter(329.0, per_graph_mb=PER_GRAPH))
    _wire_health(monkeypatch, _limits())

    from tortoise.mcp_server import tortoise_health

    report = tortoise_health()
    assert report["quota"]["state"] == "closed"
    assert report["quota"]["dimension"] == "graph_storage"
    assert report["status"] != "ok", (
        "health returned a bare ok while the graph_storage gate refuses every "
        "mandated write (#13526)")
    assert report["status"] == "degraded"


def test_a_points_cap_also_degrades_health(monkeypatch):
    """The same honesty for the points cap (a non-derived refusal)."""
    _wire_health(monkeypatch, _limits(max_points=5))
    import tortoise.quota as quota_mod

    monkeypatch.setattr(quota_mod, "_count_resource",
                        lambda *a, **k: 5)

    from tortoise.mcp_server import tortoise_health

    report = tortoise_health()
    assert report["quota"]["state"] == "closed"
    assert report["quota"]["points_used"] == 5
    assert report["status"] == "degraded"


def test_record_armed_graph_storage_overflow_reports_record_first_availability(
        monkeypatch):
    """#13829 / #16385: record-first admits the write; only the cache fold degrades."""
    import tortoise.allowance_gate as ag

    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u:p@db/record")
    monkeypatch.setattr(ag, "make_cached_graph_storage_meter",
                        _fresh_meter(329.0, per_graph_mb=PER_GRAPH))
    _wire_health(monkeypatch, _limits())

    from tortoise.mcp_server import tortoise_health

    report = tortoise_health()
    quota = report["quota"]
    assert quota["state"] == "open", (
        "record-first writes commit to Postgres before the derived cache, so "
        "the graph_storage hard stop must not publish the write path closed")
    assert quota["error"] is None
    assert quota["dimension"] == "graph_storage"
    assert quota["dimension_used"] == pytest.approx(329.0)
    assert quota["dimension_limit"] == pytest.approx(PRO_HARD_STOP_MB)
    assert quota["dimension_unit"] == "MB"
    assert quota["dimension_estimated"] is True
    assert quota["dimension_breakdown"] == {"graph_storage": PER_GRAPH}
    assert quota["cache_fold"]["state"] == "degraded"
    assert quota["cache_fold"]["outcome"] == "not_applied"
    assert quota["cache_fold"]["dimension"] == "graph_storage"
    assert quota["cache_fold_degraded"] is True
    assert report["status"] == "ok", (
        "the write path is available under record-first; a degraded cache "
        "projection does not make the health verdict degraded")


def test_record_armed_does_not_hide_a_points_cap(monkeypatch):
    """Only the derived-cache dimension moves to the fold; truth-store caps still close."""
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://u:p@db/record")
    _wire_health(monkeypatch, _limits(max_points=5))
    import tortoise.quota as quota_mod

    monkeypatch.setattr(quota_mod, "_count_resource",
                        lambda *a, **k: 5)

    from tortoise.mcp_server import tortoise_health

    report = tortoise_health()
    assert report["quota"]["state"] == "closed"
    assert report["status"] == "degraded"


def test_a_normal_open_quota_keeps_health_ok(monkeypatch):
    """Sanity: under the cap with record unset, nothing is degraded."""
    import tortoise.allowance_gate as ag

    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.setattr(ag, "make_cached_graph_storage_meter",
                        _fresh_meter(10.0))
    _wire_health(monkeypatch, _limits())

    from tortoise.mcp_server import tortoise_health

    report = tortoise_health()
    assert report["quota"]["state"] == "open"
    assert report["quota"]["dimension"] is None
    assert report["quota"]["points_used"] is None
    assert report["status"] == "ok"
