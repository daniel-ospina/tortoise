"""#16700 — interactive MCP writes must stay off the control-plane critical path.

Measured on live-v4 (29k nodes, capture 0/16): a single
``tortoise_create_entity`` ran 10-18 sequential Supabase control-plane round
trips on the response thread (link_entities 6), including 4-9 repeated
``organizations`` row reads, plus synchronous abuse/metering bookkeeping and a
duplicated pre-write dedup probe in the point arm. Under any control-plane
stall those serial calls breached the 10s transport wait bound while the write
landed server-side after the timeout.

These are coarse behavioural regressions:
1. one request reads the organizations row once (memo serves quota, metering,
   abuse and onboarding helpers), and a row-mutating write invalidates it;
2. auth carries the resolved storage allowance so the quota gate does not pay a
   second organizations read;
3. the hosted HTTP MCP lane returns the write response without waiting for
   post-write metering/abuse bookkeeping, while both still eventually run;
4. the write chokepoint keeps record-first ordering (journal append → record →
   cache fold) and publishes per-stage timings for ``/health.write_stages``;
5. the point arm resolves dedup through the writer's single answer instead of
   probing twice.
"""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise import (
    abuse,
    allowance_gate,
    live_write,
    mcp_auth,
    mcp_server,
    metering,
    monitoring,
    quota,
)
from tortoise import supabase_control as sc

ORG = "org_16700_latency"


def _org_row(**overrides):
    return {
        **{col: None for col in sc._QUOTA_SELECT},
        "id": ORG,
        "name": "Latency Test Org",
        "tier": "pro",
        "max_users": 10,
        "max_graphs": 10,
        "graph_size_cap": 100000,
        "max_points": 100000,
        "max_api_keys": 10,
        "ops_allowance": 100000,
        "email": "latency@example.test",
        "deleted_at": None,
        "graph_name": f"org_{ORG}",
        "subscription_id": "sub_16700",
        "current_period_start": "2026-12-01T00:00:00+00:00",
        "current_period_end": "2027-01-01T00:00:00+00:00",
        "subscription_status": "active",
        "customer_email": "latency@example.test",
        "grace_until": None,
        "auto_inject": True,
        "onboarding_state": {"onboarding_complete": True},
        "backup_enabled": False,
        "dashboard_key_login": True,
        **overrides,
    }


def _fake_plane(monkeypatch, **org_overrides):
    from tests.fake_control_plane import FakeControlPlane

    fake = FakeControlPlane()
    fake.seed("organizations", [_org_row(**org_overrides)])
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    return fake


def test_one_request_reads_the_org_row_once_and_invalidates_on_write(monkeypatch):
    fake = _fake_plane(monkeypatch)
    with sc.org_row_read_memo():
        limits = quota.resolve_org_limits(ORG)
        anchor = sc.org_metering_anchor(fake, ORG)
        auto_inject = sc.get_org_auto_inject(fake, ORG)
        onboarding = sc.org_onboarding_state(fake, ORG)
        ops = abuse.SupabaseAbuseStore(fake)._org_field(ORG, "ops_allowance")
        graph_name = sc.org_row_field(fake, ORG, "graph_name")

        assert limits["max_graph_storage_mb"] == 102
        assert anchor["subscription_id"] == "sub_16700"
        assert anchor["current_period_start"] == "2026-12-01T00:00:00+00:00"
        assert auto_inject is True
        assert onboarding["onboarding_complete"] is True
        assert ops == 100000
        assert graph_name == f"org_{ORG}"
        assert fake.query_count == 1, (
            "six organization-row reads within one request must share ONE "
            "primary-key read (#16700)")

        # A real row write invalidates the memo so the same request never serves
        # a stale onboarding snapshot after a PATCH.
        before = fake.query_count
        sc.update_onboarding_state(fake, ORG, {"onboarding_complete": False})
        again = sc.org_onboarding_state(fake, ORG)
        assert again["onboarding_complete"] is False
        assert fake.query_count == before + 2, (
            "one PATCH for the row write plus one re-read after invalidation")


def test_resolve_api_key_carries_allowance_without_a_second_lookup(monkeypatch):
    from tests.fake_control_plane import FakeControlPlane
    from tortoise.auth import lookup_hash

    fake = FakeControlPlane()
    fake.seed("organizations", [_org_row()])
    fake.seed("graphs", [{
        "id": "gid_default", "org_id": ORG, "namespace": f"org_{ORG}",
        "status": "active", "kind": "default", "auto_inject": True,
    }])
    token = "stub"
    fake.seed("api_keys", [{
        "id": "key_16700", "org_id": ORG, "key_prefix": "tt_16700",
        "lookup_hash": lookup_hash(token), "created_via": "dashboard",
        "created_by": None, "expires_at": None, "revoked_at": None,
        "enabled": True, "graph_id": None, "scopes": [],
        "delegation_depth": None, "created_by_key_id": None,
    }])
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    resolved = sc.resolve_api_key(fake, token)
    assert resolved is not None
    assert resolved["max_graph_storage_mb"] == 102
    assert resolved[allowance_gate.CARRIED_MARKER_KEY] is True

    class _Boom:
        def __call__(self, *_a, **_k):
            raise AssertionError(
                "the resolver was called even though auth already carried "
                "the allowance (#16700)")

    assert allowance_gate.carry_resolved_allowances(
        resolved, resolver=_Boom()) is resolved


def test_http_mcp_write_returns_before_post_write_bookkeeping(monkeypatch):
    recorded = []
    org = "org_16700_http"
    tokens = [
        mcp_auth._transport_mode.set("http"),
        mcp_auth._current_org_id.set(org),
        mcp_auth._current_org_limits.set({"org_id": org, "tier": "pro"}),
    ]
    monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_abuse_off", lambda: False)

    def slow_meter(*a, **k):
        time.sleep(0.35)
        recorded.append(("metering", a, k))

    class _SlowEngine:
        def record_point_create(self, org_id, n=1):
            time.sleep(0.35)
            recorded.append(("abuse", org_id, n))

    monkeypatch.setattr(metering, "record_write_ops", slow_meter)
    monkeypatch.setattr(abuse, "get_engine", lambda: _SlowEngine())

    write = mcp_server._quota_gated(
        lambda *a, **k: {"node": {"id": "p1"}}, resource="points",
        abuse_weight=1)
    try:
        t0 = time.perf_counter()
        assert write() == {"node": {"id": "p1"}}
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.25, (
            f"the HTTP write waited {elapsed:.2f}s for post-write bookkeeping "
            "(two 0.35s stages) — it must return while they run on bounded "
            "lanes (#16700)")
        monitoring.control_plane_worker("metering").drain(timeout=5)
        monitoring.control_plane_worker("abuse").drain(timeout=5)
        assert len(recorded) == 2
        assert {r[0] for r in recorded} == {"metering", "abuse"}
        stages = monitoring.write_stage_latency_snapshot()
        for stage in ("quota", "write", "metering", "abuse"):
            assert stage in stages, stages
    finally:
        monitoring.control_plane_worker("metering").drain(timeout=5)
        monitoring.control_plane_worker("abuse").drain(timeout=5)
        for var, tok in reversed(list(zip((
                mcp_auth._transport_mode, mcp_auth._current_org_id,
                mcp_auth._current_org_limits), tokens, strict=True))):
            var.reset(tok)


def test_live_write_keeps_record_first_order_and_records_stages():
    order = []

    class _Log:
        def append(self, event):
            order.append("append")
            return 7

    class _Outcome:
        applied = True
        refusal = None
        events = 1
        first_seq = 7
        last_seq = 7

    def _project(record, seq, *, journal_skipped=False):
        order.append("record")
        return _Outcome()

    class _Projection:
        def apply(self, event, **kw):
            order.append("cache")

    result = live_write.write(
        {"type": "PointAdded", "id": "p1"},
        log=_Log(), project=_project, projection=_Projection(),
        tenant=("org_16700", "g_16700"),
    )
    assert order == ["append", "record", "cache"]
    assert result.applied is True and result.folded is True
    stages = monitoring.write_stage_latency_snapshot()
    for stage in ("live_append", "record_write", "cache_fold"):
        assert stage in stages, stages


def test_create_entity_point_resolves_dedup_once_not_twice(monkeypatch):
    """The container no longer runs the pre-write dedup probe before the writer.

    The old container probed `_resolve_dedup_hit` and then `_create_point`
    probed it again — two full hash + hash-less fallback scans per write.
    """
    from tortoise.sdk import TortoiseSDK

    ns = "test_16700_" + os.urandom(4).hex()
    sdk = TortoiseSDK(namespace=ns)
    try:
        calls: list[tuple] = []
        real_resolve = sdk._resolve_dedup_hit

        def spy_resolve(*a, **kw):
            calls.append(a)
            return real_resolve(*a, **kw)

        monkeypatch.setattr(sdk, "_resolve_dedup_hit", spy_resolve)
        first = sdk.create_entity(
            "point", "16700 dedup probe claim", pointKind="statement")
        assert first["identity"]["outcome"] == "minted"
        assert len(calls) == 1, (
            f"dedup was resolved {len(calls)} times for one put — "
            "the pre-probe must not run beside the writer's own resolution")
    finally:
        sdk.close()


def test_get_org_auto_inject_fails_closed_on_non_drift_error_under_memo(monkeypatch):
    """Under org_row_read_memo, a non-drift error on auto_inject must fail
    closed rather than turning AUTO_INJECT_UNREADABLE into True or caching
    synthetic additive defaults in the memo (#16702 review)."""
    fake = _fake_plane(monkeypatch, auto_inject=False)
    real_query = fake.query

    def flaky_query(table, *a, select=None, **kw):
        if table == "organizations" and select and "auto_inject" in select:
            raise RuntimeError("503 control plane temporarily unavailable")
        return real_query(table, *a, select=select, **kw)

    monkeypatch.setattr(fake, "query", flaky_query)

    with sc.org_row_read_memo():
        with pytest.raises(RuntimeError, match="503"):
            sc.get_org_auto_inject(fake, ORG)
        # Repeat call must also fail closed — AUTO_INJECT_UNREADABLE must not
        # have been written into the memo.
        with pytest.raises(RuntimeError, match="503"):
            sc.get_org_auto_inject(fake, ORG)
        # Meanwhile, actual DB-returned columns from the fallback rung are
        # still served from the memo without an extra query.
        before = fake.query_count
        assert sc.org_row_field(fake, ORG, "graph_name") == f"org_{ORG}"
        assert fake.query_count == before
