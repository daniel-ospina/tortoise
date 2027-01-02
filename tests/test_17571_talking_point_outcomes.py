"""#17571 Stage 2 — Hosted ``POST /v1/talking-points/outcomes`` (Option B-tx) suite.

Covers all 12 threat-matrix rows:
- DB-free: contract/schema/D4/INT64/overflow-safe ``edit_distance``, auth/scope/401/403/404,
  inherited ``413``/``429``/``499``/``504`` middlewares, disclosure validation,
  bookkeeping sync/async/post-cancel guarantees, 4-phase ``_sdk_lock`` lifetime controller,
  ``_payloads_equal`` bool safety, local graph/SQLite dual-store validation, and
  all 12 local wrapper/terminal fixtures ``(i)``-``(xii)``.
- Live Postgres (8 required legs enforced by ``record-postgres-leg-gate.py``):
  concurrency/lock-wait/single-slot pool, ``require_read_committed`` across all
  5 borrow sites, conflict immutability & append-only refusal, atomic rollback &
  3 independent pre-commit healthy-tx proofs, two-connection stray-Event collision
  & projection control, CQRS projection independence & authoritative post-commit
  deferred FalkorDB fold reconciliation, locked quota ``402`` recheck barrier &
  ``cache_fold_denial_scope`` handoff, and graph restore + cross-tenant ``FORCE RLS``.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.test_17571_outcome_receipts_migration import (
    _connect_pinned,
    _driver,
    _isolated_record_db,
    _seed_org_and_graph,
)
from tortoise import allowance_gate as ag
from tortoise import hosted_api as ha
from tortoise import live_write as lw
from tortoise import outcome_sink as osink
from tortoise import outcome_sink_pg as opg
from tortoise import record_projection as rp
from tortoise import record_writer as rw
from tortoise._record_errors import OutcomeSinkRecordUnavailableError
from tortoise.body_limits import CappedBodyMiddleware
from tortoise.sdk import TortoiseSDK
from tortoise.talking_points import resolve_graph_scope

ROUTE_PATH = "/v1/talking-points/outcomes"
_INT64_MAX = (1 << 63) - 1


def _payload(
    receipt_id: str = "rcpt-001",
    *,
    window: str = "24h",
    artifact_kind: str = "original",
    fmt: str = "text",
    tier: str | None = "own_follower",
    likes: int = 42,
    edit_distance: int | float = 1 / 3,
    post_id: str = "post-001",
    account: str = "@daniel",
) -> dict[str, Any]:
    return {
        "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "post_id": post_id,
        "workspace_id": "ws-default",
        "account": account,
        "platform": "twitter",
        "artifact_kind": artifact_kind,
        "format": fmt,
        "draft_tps": ["tp-01", "tp-02"],
        "final_tps": ["tp-01", "tp-03"],
        "added_tps": ["tp-03"],
        "removed_tps": ["tp-02"],
        "retained_tps": ["tp-01"],
        "edit_classification": "polish",
        "edit_distance": edit_distance,
        "tier": tier,
        "published_at": "2026-12-30T12:00:00Z",
        "metrics_snapshot": {
            "window": window,
            "impressions": 1200,
            "likes": likes,
            "replies": 5,
            "reposts": 3,
            "saves": 4,
            "profile_visits": 17,
            "follow_backs": 2,
        },
    }


def _make_local_sdk(tmp_path: Path, name: str, *, namespace: str | None = None) -> TortoiseSDK:
    base = tmp_path / f"sdk-{name}-{uuid.uuid4().hex[:6]}"
    base.mkdir(parents=True, exist_ok=True)
    return TortoiseSDK(
        str(base / "graph.db"),
        namespace=namespace,
        event_log_path=str(base / "events.jsonl"),
    )


def _sample_denial(dimension: str = "graph_storage_mb") -> ag.CacheFoldDenial:
    return ag.CacheFoldDenial(
        dimension=dimension,
        used=244,
        limit=153,
        allowance=102,
        estimated=True,
        detail="graph storage over cap: 244 MB used against 153 MB hard stop",
    )


def _advisory_lock_key_sql(org_id: str, graph_id: str, event_id: str) -> tuple[str, tuple[str, str, str]]:
    return (
        "SELECT pg_try_advisory_xact_lock("
        "hashtextextended('outcome-sink:' || %s || ':' || %s || ':' || %s, 0))",
        (org_id, graph_id, event_id),
    )


def _org(
    org_id: str = "org-1",
    graph_id: str = "g-1",
    *,
    scopes: list[str] | None = None,
    legacy_full_access: bool = False,
    delegation_depth: int | None = None,
    write_mode: str | None = None,
    graph_ids: list[str] | None = None,
    read_scope_mode: str = "legacy",
    read_graph_ids: list[str] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "org_id": org_id,
        "graph_id": graph_id,
        "tier": "pro",
        "scopes": scopes if scopes is not None else ["graphs:write"],
        "legacy_full_access": legacy_full_access,
        "read_scope_mode": read_scope_mode,
        "read_graph_ids": read_graph_ids or [],
    }
    if delegation_depth is not None:
        out["delegation_depth"] = delegation_depth
    if write_mode is not None:
        out["write_mode"] = write_mode
    if graph_ids is not None:
        out["graph_ids"] = graph_ids
    return out


# ── Row 1: Schema, identity, disjoint event props ───────────────────────────


def test_build_outcome_event_spec_excludes_reserved_and_server_keys():
    payload = _payload(tier=None, artifact_kind="reply", fmt="reply")
    canon_key, expected_eid = osink.derive_outcome_identity("org_acme", "rcpt-001", "24h")
    eid, name, props = osink.build_outcome_event_spec(canon_key, payload)
    assert eid == expected_eid
    assert eid.startswith(osink.OUTCOME_EVENT_ID_PREFIX)
    assert len(eid) == len(osink.OUTCOME_EVENT_ID_PREFIX) + osink.OUTCOME_EVENT_ID_HEX_LEN
    assert "rcpt-001" in name and "24h" in name
    assert {"name", "eventKind", "_server_id"}.isdisjoint(props)
    assert "outcomeSinkCacheFoldDisclosure" not in props
    assert "outcomeSinkCommitAttemptId" not in props
    assert "tier" not in props
    assert props["outcomeSinkKey"] == canon_key


@pytest.mark.parametrize("window", ["24h", "72h", "7d"])
@pytest.mark.parametrize("artifact_kind,fmt", [("original", "text"), ("reply", "reply")])
def test_validate_payload_accepts_originals_replies_nullable_tier_and_canonical_urls(
    window: str, artifact_kind: str, fmt: str,
):
    raw = _payload(
        window=window,
        artifact_kind=artifact_kind,
        fmt=fmt,
        tier=None,
        post_id="https://x.com/daniel/status/1876543210987654321",
        account="@daniel_ops",
    )
    normalized = osink.validate_outcome_sink_payload(raw)
    assert normalized["metrics_snapshot"]["window"] == window
    assert normalized["tier"] is None
    assert normalized["post_id"] == raw["post_id"]


# ── Row 2: Auth & Scope via real get_current_org_gated ──────────────────────


def test_route_auth_401_and_403_and_permitted_scopes_before_lookup(monkeypatch):
    lookups: list[int] = []
    monkeypatch.setattr(
        opg,
        "preliminary_lookup_pg",
        lambda *a, **kw: lookups.append(1) or opg.OutcomeTxResult(
            status="duplicate",
            http_status=200,
            body={
                "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
                "status": "duplicate",
                "accepted": False,
                "duplicate": True,
                "idempotent": True,
                "graph_id": "g-canon",
                "receipt_id": "rcpt-001",
                "window": "24h",
                "key": "g-canon:rcpt-001:24h",
                "event_id": osink.derive_outcome_identity("g-canon", "rcpt-001", "24h")[1],
            },
        ),
    )
    # 1. Missing bearer -> real get_current_org_gated returns 401
    ha.app.dependency_overrides.clear()
    client = TestClient(ha.app)
    r_no_auth = client.post(ROUTE_PATH, json=_payload())
    assert r_no_auth.status_code == 401
    assert lookups == []

    # 2. Bad scheme / JWT-shaped non-API-key token -> 401
    r_bad_scheme = client.post(
        ROUTE_PATH, json=_payload(), headers={"Authorization": "Basic abc"},
    )
    assert r_bad_scheme.status_code == 401
    r_jwt = client.post(
        ROUTE_PATH,
        json=_payload(),
        headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"},
    )
    assert r_jwt.status_code == 401
    assert lookups == []

    # 3. Revoked / invalid API key via real resolver returning 401 -> 401
    from tortoise import supabase_control as _sc

    monkeypatch.setattr(_sc, "is_supabase_enabled", lambda: False)

    async def _raise_revoked(_req, _tok):
        raise HTTPException(status_code=401, detail="Invalid or revoked API key")

    monkeypatch.setattr(ha, "_get_current_org_registry", _raise_revoked)
    r_revoked = client.post(
        ROUTE_PATH, json=_payload(), headers={"Authorization": "Bearer tt_revoked_key"},
    )
    assert r_revoked.status_code == 401
    assert lookups == []

    # 4. Read-only key -> 403 INSUFFICIENT_SCOPE before lookup
    prev = dict(ha.app.dependency_overrides)
    try:
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org(
            scopes=["graphs:read"],
        )
        r_read_only = client.post(ROUTE_PATH, json=_payload())
        assert r_read_only.status_code == 403
        assert r_read_only.json()["detail"]["error_code"] == "INSUFFICIENT_SCOPE"
        assert lookups == []

        # 5. Delegated key lacking graphs:write -> 403 before lookup
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org(
            scopes=["graphs:read"], delegation_depth=0,
        )
        r_del_ro = client.post(ROUTE_PATH, json=_payload())
        assert r_del_ro.status_code == 403
        assert lookups == []

        # 6. Active graphs:write key (and delegated graphs:write key) -> 200 duplicate
        class _FakeSdk:
            _record_tenant = ("org-1", "g-1")
            graph_id = "g-canon"

            def _pg_record_scope(self):
                return ("org-1", "g-1")

            def _get_proj(self):
                return SimpleNamespace(graph_name="g-canon", g=SimpleNamespace(name="g-canon"))

            def close(self):
                return None

        monkeypatch.setattr(ha, "_data_sdk_offloaded", lambda *a, **kw: _awaitable(_FakeSdk()))
        monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))

        for org_case in (
            _org(scopes=["graphs:write"]),
            _org(scopes=["graphs:write"], delegation_depth=0),
            _org(scopes=[], legacy_full_access=True),
        ):
            ha.app.dependency_overrides[ha.get_current_org_gated] = lambda _c=org_case: _c
            r_ok = client.post(ROUTE_PATH, json=_payload())
            assert r_ok.status_code == 200
            assert r_ok.json()["duplicate"] is True
        assert len(lookups) == 3

        # 7. Downgraded active key attempting replay -> 403 before lookup
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org(
            scopes=["graphs:read"], write_mode="none",
        )
        r_down = client.post(ROUTE_PATH, json=_payload())
        assert r_down.status_code == 403
        assert len(lookups) == 3
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)



async def _awaitable(val: Any) -> Any:
    return val


# ── Row 3: Graph scope assertions, 404 GRAPH_NOT_FOUND, carried vs ambient ──


def test_route_scope_400_403_404_and_carried_tenant_mismatch(monkeypatch):
    client = TestClient(ha.app)
    prev = dict(ha.app.dependency_overrides)
    try:
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()

        # Blank & repeated graph_id query params -> 400
        assert client.post(f"{ROUTE_PATH}?graph_id=", json=_payload()).status_code == 400
        assert client.post(
            f"{ROUTE_PATH}?graph_id=a&graph_id=b", json=_payload(),
        ).status_code == 400

        # Inherited 404 GRAPH_NOT_FOUND from _data_sdk_offloaded
        async def _raise_404(*a, **kw):
            raise HTTPException(
                status_code=404,
                detail={"error_code": "GRAPH_NOT_FOUND", "message": "not found"},
            )

        monkeypatch.setattr(ha, "_data_sdk_offloaded", _raise_404)
        r_404 = client.post(ROUTE_PATH, json=_payload())
        assert r_404.status_code == 404
        assert r_404.json()["detail"]["error_code"] == "GRAPH_NOT_FOUND"

        # Missing carried _record_tenant fails closed 503 even with ambient tenant populated
        class _UnboundSdk:
            _record_tenant = None
            graph_id = "g-canon"

            def _pg_record_scope(self):
                return ("org-1", "g-1")

            def _get_proj(self):
                return SimpleNamespace(graph_name="g-canon", g=SimpleNamespace(name="g-canon"))

            def close(self):
                return None

        monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))
        monkeypatch.setattr(ha, "_data_sdk_offloaded", lambda *a, **kw: _awaitable(_UnboundSdk()))
        with rw.use_record_tenant("org-1", "g-1"):
            r_no_carried = client.post(ROUTE_PATH, json=_payload())
        assert r_no_carried.status_code == 503
        assert r_no_carried.json()["detail"]["code"] == "outcome_sink_unavailable"

        # Mismatched carried _record_tenant fails closed 403
        class _WrongTenantSdk(_UnboundSdk):
            _record_tenant = ("org-2", "g-2")

            def _pg_record_scope(self):
                return ("org-2", "g-2")

        monkeypatch.setattr(
            ha, "_data_sdk_offloaded", lambda *a, **kw: _awaitable(_WrongTenantSdk()),
        )
        r_mismatch = client.post(ROUTE_PATH, json=_payload())
        assert r_mismatch.status_code == 403
        assert r_mismatch.json()["detail"]["code"] == "outcome_sink_scope_refused"
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)



# ── Row 4 & 5: Strict JSON, 413 body cap, INT64, overflow edit_distance, D4 ──


def test_route_413_malformed_json_duplicate_keys_int64_overflow_and_d4(monkeypatch):
    sdk_opened: list[int] = []
    monkeypatch.setattr(
        ha,
        "_data_sdk_offloaded",
        lambda *a, **kw: sdk_opened.append(1) or _awaitable(None),
    )
    client = TestClient(ha.app)
    prev = dict(ha.app.dependency_overrides)
    try:
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()

        # > 256 KiB -> inherited CappedBodyMiddleware 413
        big_body = b'{"x":"' + (b"a" * (270 * 1024)) + b'"}'
        r_413 = client.post(
            ROUTE_PATH, content=big_body, headers={"Content-Type": "application/json"},
        )
        assert r_413.status_code == 413

        # Malformed JSON & duplicate keys -> 400 outcome_sink_invalid
        for raw in (
            b"{not-json",
            b'{"a":1,"a":2}',
            b'{"edit_distance": NaN}',
            b'[]',
        ):
            r = client.post(
                ROUTE_PATH, content=raw, headers={"Content-Type": "application/json"},
            )
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "outcome_sink_invalid"

        # Extra server keys rejected 422
        for extra in ("outcomeSinkCacheFoldDisclosure", "outcomeSinkCommitAttemptId", "graph_id"):
            p = _payload()
            p[extra] = "x"
            r = client.post(ROUTE_PATH, json=p)
            assert r.status_code == 422
            assert r.json()["detail"]["code"] == "outcome_sink_invalid"
            assert extra not in json.dumps(r.json())

        # INT64 boundary: 2**63 rejected 422 (never echoed), 2**63 - 1 passes validation
        p_ok = _payload()
        p_ok["metrics_snapshot"]["impressions"] = _INT64_MAX
        assert osink.validate_outcome_sink_payload(p_ok)["metrics_snapshot"]["impressions"] == _INT64_MAX

        p_over = _payload()
        p_over["metrics_snapshot"]["impressions"] = _INT64_MAX + 1
        r_over = client.post(ROUTE_PATH, json=p_over)
        assert r_over.status_code == 422
        assert str(_INT64_MAX + 1) not in r_over.text

        # Overflowing integer edit_distance (10**400) -> 422 without OverflowError
        raw_huge = json.dumps(_payload()).replace('"edit_distance": 0.3333333333333333', f'"edit_distance": {10**400}')
        r_huge = client.post(
            ROUTE_PATH, content=raw_huge.encode("utf-8"), headers={"Content-Type": "application/json"},
        )
        assert r_huge.status_code == 422
        assert r_huge.json()["detail"]["code"] == "outcome_sink_invalid"

        # D4 raw corpus / email / private URL params -> 400 without echo
        d4_cases = [
            lambda d: d.__setitem__("raw_text", "secret reply body"),
            lambda d: d.__setitem__("email", "alice@example.com"),
            lambda d: d.__setitem__("account", "alice@example.com"),
            lambda d: d.__setitem__("receipt_id", "has whitespace prose"),
            lambda d: d.__setitem__("post_id", "https://x.com/daniel/status/123?token=secret"),
        ]
        for mut in d4_cases:
            p = _payload()
            mut(p)
            r = client.post(ROUTE_PATH, json=p)
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "d4_raw_corpus_refused"
            assert "alice@example.com" not in r.text
            assert "secret" not in r.text

        assert sdk_opened == []
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)


def test_canonical_post_urls_malformed_urlsplit_and_strict_json_guards(monkeypatch):
    # Valid platform-specific canonical public post URLs
    valid_urls = [
        ("twitter", "https://x.com/daniel/status/1876543210987654321"),
        ("twitter", "https://x.com/i/web/status/1876543210987654321"),
        ("twitter", "https://twitter.com/daniel_ops/status/1876543210987654321/"),
        ("linkedin", "https://www.linkedin.com/feed/update/urn:li:activity:7123456789012345678"),
        ("linkedin", "https://www.linkedin.com/posts/daniel_activity-7123456789012345678-Ab12"),
    ]
    for platform, url in valid_urls:
        p = _payload(post_id=url)
        p["platform"] = platform
        assert osink.validate_outcome_sink_payload(p)["post_id"] == url

    # Rejected URLs (arbitrary paths, percent-encoded text, invalid/explicit ports, cross-platform)
    refused_d4 = [
        ("twitter", "https://x.com/this%20is%20free%20text"),
        ("twitter", "https://x.com:bad/path"),
        ("twitter", "https://x.com:bad/daniel/status/123"),
        ("twitter", "https://x.com:443/daniel/status/123"),
        ("twitter", "https://x.com/arbitrary/path"),
        ("linkedin", "https://www.linkedin.com/posts/daniel_free-text-words-activity-123-ab12"),
        ("twitter", "https://www.linkedin.com/feed/update/urn:li:activity:7123456789012345678"),
        ("linkedin", "https://x.com/daniel/status/1876543210987654321"),
        ("twitter", "https://user:pass@x.com/daniel/status/1876543210987654321"),
        ("twitter", "https://@x.com/daniel/status/1876543210987654321"),
    ]
    for platform, url in refused_d4:
        p = _payload(post_id=url)
        p["platform"] = platform
        with pytest.raises(osink.D4RawCorpusRefusal):
            osink.validate_outcome_sink_payload(p)

    # Malformed URL raising ValueError inside urlsplit -> OutcomeSinkValidationError (HTTP 422, never 500)
    bad_split = _payload(post_id="https://[")
    with pytest.raises(osink.OutcomeSinkValidationError):
        osink.validate_outcome_sink_payload(bad_split)

    # Strict JSON overflow floats and excessive nesting depth
    for token in ("1e400", "-1e400"):
        raw = json.dumps(_payload()).replace('"edit_distance": 0.3333333333333333', f'"edit_distance": {token}')
        with pytest.raises(osink.OutcomeSinkValidationError):
            osink.parse_outcome_sink_json(raw.encode("utf-8"))
    for raw_nested in (
        "[" * 2000 + "]" * 2000,
        '{"a":' * 2000 + "1" + "}" * 2000,
    ):
        with pytest.raises(osink.OutcomeSinkValidationError):
            osink.parse_outcome_sink_json(raw_nested.encode("utf-8"))

    # HTTP route checks: 400 for refused URLs, 422 for https://[, 400 for 1e400 / deep nesting
    sdk_opened: list[int] = []
    monkeypatch.setattr(ha, "_data_sdk_offloaded", lambda *_a, **_kw: sdk_opened.append(1))
    prev = dict(ha.app.dependency_overrides)
    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()
    try:
        client = TestClient(ha.app)
        for platform, url in refused_d4:
            p = _payload(post_id=url)
            p["platform"] = platform
            r = client.post(ROUTE_PATH, json=p)
            assert r.status_code == 400
            assert r.json()["detail"]["code"] == "d4_raw_corpus_refused"
        r_bad_url = client.post(ROUTE_PATH, json=bad_split)
        assert r_bad_url.status_code == 422
        assert r_bad_url.json()["detail"]["code"] == "outcome_sink_invalid"
        for bad_raw in (
            b'{"edit_distance": 1e400}',
            b'{"edit_distance": -1e400}',
            ("[" * 2000 + "]" * 2000).encode("utf-8"),
            ('{"a":' * 2000 + "1" + "}" * 2000).encode("utf-8"),
        ):
            r_bad_json = client.post(
                ROUTE_PATH, content=bad_raw, headers={"Content-Type": "application/json"},
            )
            assert r_bad_json.status_code == 400
            assert r_bad_json.json()["detail"]["code"] == "outcome_sink_invalid"
        assert sdk_opened == []
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)

    # Linear email-like check avoids polynomial regex backtracking on repeated '%'.
    assert osink._contains_email_like("%" * 10_000) is False
    assert osink._contains_email_like("@daniel") is False
    assert osink._contains_email_like("alice@example.com.") is True
    with pytest.raises(osink.D4RawCorpusRefusal):
        osink.validate_outcome_sink_payload(_payload(account="alice@example.com"))



# ── Row 9 (DB-free): 429, 499, disclosure parity & bookkeeping failures ─────


def test_build_and_validate_stored_outcome_disclosure():
    denial = _sample_denial()
    built = ag.build_cache_fold_disclosure(denial)
    assert built["residency"] == "record-only"
    assert built["cache_fold_denied"] is True
    assert built["used_mb"] == 244
    assert built["limit_mb"] == 153
    assert osink._validate_stored_outcome_disclosure(built) == built
    assert osink._validate_stored_outcome_disclosure(None) is None
    assert ag.build_cache_fold_disclosure(None) == {}

    # Malformed dict-shaped disclosures fail closed with OutcomeSinkCorruptionError
    bad_cases = [
        {},
        {**built, "cache_fold": {}},
        {**built, "used_mb": 999},
        {**built, "cache_fold_denied": False},
        {**built, "residency": "resident"},
        {**built, "used_mb": True},
    ]
    for bad in bad_cases:
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            osink._validate_stored_outcome_disclosure(bad)


def test_rate_limit_middleware_429_throttles_replay_with_zero_side_effects(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    lookups: list[int] = []
    mini = FastAPI()
    mini.add_middleware(ha.RateLimitMiddleware, max_per_minute=1)

    @mini.post(ROUTE_PATH)
    async def _probe():
        lookups.append(1)
        return JSONResponse(status_code=201 if len(lookups) == 1 else 200, content={"n": len(lookups)})

    # Ensure middleware is enabled (not RATE_LIMIT_DISABLED=1)
    mw = mini.user_middleware[0]
    assert mw.cls is ha.RateLimitMiddleware
    monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
    client = TestClient(mini)
    headers = {"Authorization": "Bearer tt_" + "a" * 32}
    r1 = client.post(ROUTE_PATH, json=_payload(), headers=headers)
    assert r1.status_code == 201
    r2 = client.post(ROUTE_PATH, json=_payload(), headers=headers)
    assert r2.status_code == 429
    assert r2.headers.get("Retry-After") == "60"
    assert len(lookups) == 1


def test_capped_body_middleware_499_on_outcomes_route_disconnect():
    handler_entries: list[int] = []

    async def _probe(request):
        await request.body()
        handler_entries.append(1)
        raise AssertionError("handler must not execute after disconnect")

    from starlette.applications import Starlette
    from starlette.routing import Route

    sub = Starlette(routes=[Route(ROUTE_PATH, _probe, methods=["POST"])])
    sub.add_middleware(CappedBodyMiddleware, default_max_bytes=256 * 1024, default_detail="too large")

    messages = iter([
        {"type": "http.request", "body": b'{"schema_version":', "more_body": True},
        {"type": "http.disconnect"},
    ])
    sent: list[dict[str, Any]] = []

    async def _run():
        async def receive():
            return next(messages, {"type": "http.disconnect"})

        async def send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": ROUTE_PATH,
            "raw_path": ROUTE_PATH.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        await sub(scope, receive, send)

    asyncio.run(_run())
    assert sent[0]["status"] == 499
    assert handler_entries == []


def test_bookkeeping_sync_and_async_failures_are_independent_and_single_fire(
    monkeypatch, caplog,
):
    class _FakeSdk:
        _record_tenant = ("org-1", "g-1")
        graph_id = "g-canon"

        def __init__(self):
            self.closed = 0

        def _pg_record_scope(self):
            return ("org-1", "g-1")

        def _get_proj(self):
            return SimpleNamespace(graph_name="g-canon", g=SimpleNamespace(name="g-canon"))

        def close(self):
            self.closed += 1

    def _run_case(mode: str):
        sdk = _FakeSdk()
        alerts: list[tuple[str, str | None, str]] = []
        audits: list[dict[str, Any]] = []
        meters: list[int] = []

        async def _fake_open(*a, **kw):
            ww = kw.get("wrap_worker")
            return ww(lambda: sdk)() if ww is not None else sdk

        monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_open)
        monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))
        monkeypatch.setattr(opg, "preliminary_lookup_pg", lambda *a, **kw: None)
        monkeypatch.setattr(ha, "_check_org_limit_off_loop", lambda *a, **kw: _awaitable(None))
        monkeypatch.setattr(
            opg,
            "execute_option_b_tx",
            lambda *a, **kw: opg.OutcomeTxResult(
                status="accepted",
                http_status=201,
                body={
                    "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
                    "status": "accepted",
                    "accepted": True,
                    "duplicate": False,
                    "idempotent": True,
                    "graph_id": "g-canon",
                    "receipt_id": "rcpt-001",
                    "window": "24h",
                    "key": "g-canon:rcpt-001:24h",
                    "event_id": osink.derive_outcome_identity("g-canon", "rcpt-001", "24h")[1],
                },
                winning_commit=True,
                event_id=osink.derive_outcome_identity("g-canon", "rcpt-001", "24h")[1],
                canonical_graph_id="g-canon",
                window="24h",
            ),
        )
        monkeypatch.setattr(
            ha,
            "_alert_unmetered",
            lambda lane, org_id, err: alerts.append((lane, org_id, type(err).__name__)),
        )

        orig_submit = ha._submit_off_loop

        def _fake_submit(executor, fn, /, *args, **kwargs):
            if fn is ha._record_write_op:
                if mode == "meter_sync_fail":
                    raise RuntimeError("meter pool down")
                if mode == "meter_async_fail":
                    fut: concurrent.futures.Future = concurrent.futures.Future()
                    fut.set_exception(RuntimeError("meter worker boom"))
                    return fut
                meters.append(kwargs.get("nodes_written", 0))
            if getattr(fn, "__self__", None) is ha._audit_logger and getattr(fn, "__name__", None) == "append":
                if mode == "audit_sync_fail":
                    raise RuntimeError("audit pool down")
                if mode == "audit_async_fail":
                    fut = concurrent.futures.Future()
                    fut.set_exception(RuntimeError("audit worker boom"))
                    return fut
                audits.append(dict(kwargs))
            return orig_submit(executor, lambda: None)

        monkeypatch.setattr(ha, "_submit_off_loop", _fake_submit)
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()
        client = TestClient(ha.app)
        resp = client.post(ROUTE_PATH, json=_payload())
        return resp, alerts, audits, meters, sdk

    prev = dict(ha.app.dependency_overrides)
    try:
        for mode in ("meter_sync_fail", "meter_async_fail"):
            resp, alerts, audits, _meters, sdk = _run_case(mode)
            assert resp.status_code == 201
            assert len(alerts) == 1 and alerts[0][0] == "outcome_write_op"
            assert len(audits) == 1
            assert audits[0]["actor_user_id"] is None
            assert audits[0]["ip_address"] is None
            assert audits[0]["user_agent"] is None
            assert "recorded_by" not in audits[0]
            assert sdk.closed == 1

        for mode in ("audit_sync_fail", "audit_async_fail"):
            caplog.clear()
            with caplog.at_level("WARNING"):
                resp, alerts, _audits, meters, sdk = _run_case(mode)
            assert resp.status_code == 201
            assert alerts == []
            assert meters == [1]
            assert sdk.closed == 1
            assert any("outcome sink audit write failed" in rec.message for rec in caplog.records)
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)



# ── Row 10: 4-phase _sdk_lock + real WaitBoundMiddleware 504 surviving task ──


def test_wait_bound_middleware_504_survives_and_books_once(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    closed_count = 0
    meters: list[int] = []
    audits: list[dict[str, Any]] = []

    class _SlowSdk:
        _record_tenant = ("org-1", "g-1")
        graph_id = "g-canon"

        def _pg_record_scope(self):
            return ("org-1", "g-1")

        def _get_proj(self):
            return SimpleNamespace(graph_name="g-canon", g=SimpleNamespace(name="g-canon"))

        def close(self):
            nonlocal closed_count
            closed_count += 1

    sdk = _SlowSdk()
    eid = osink.derive_outcome_identity("g-canon", "rcpt-504", "24h")[1]

    def _blocked_tx(*a, **kw):
        entered.set()
        release.wait(timeout=5.0)
        return opg.OutcomeTxResult(
            status="accepted",
            http_status=201,
            body={
                "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
                "status": "accepted",
                "accepted": True,
                "duplicate": False,
                "idempotent": True,
                "graph_id": "g-canon",
                "receipt_id": "rcpt-504",
                "window": "24h",
                "key": "g-canon:rcpt-504:24h",
                "event_id": eid,
            },
            winning_commit=True,
            event_id=eid,
            canonical_graph_id="g-canon",
            window="24h",
        )

    async def _fake_slow_open(*a, **kw):
        ww = kw.get("wrap_worker")
        return ww(lambda: sdk)() if ww is not None else sdk

    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.08)
    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_slow_open)
    monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))
    monkeypatch.setattr(opg, "preliminary_lookup_pg", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", lambda *a, **kw: _awaitable(None))
    monkeypatch.setattr(opg, "execute_option_b_tx", _blocked_tx)

    def _fake_submit(_executor, fn, /, *args, **kwargs):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if fn is ha._record_write_op:
            meters.append(kwargs.get("nodes_written", 0))
        elif getattr(fn, "__self__", None) is ha._audit_logger and getattr(fn, "__name__", None) == "append":
            audits.append(dict(kwargs))
        fut.set_result(None)
        return fut

    monkeypatch.setattr(ha, "_submit_off_loop", _fake_submit)
    prev = dict(ha.app.dependency_overrides)
    try:
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()
        raw_body = json.dumps(_payload("rcpt-504")).encode("utf-8")

        async def _drive_504():
            sent: list[dict[str, Any]] = []
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": ROUTE_PATH,
                "raw_path": ROUTE_PATH.encode(),
                "query_string": b"",
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw_body)).encode()),
                ],
                "client": ("127.0.0.1", 5555),
                "server": ("testserver", 80),
            }
            await ha.app(scope, receive, send)
            assert sent[0]["status"] == 504
            assert entered.wait(timeout=2.0)
            release.set()
            # Drain surviving background handler tasks registered on WaitBoundMiddleware.
            pending = list(getattr(ha, "_pending_wait_bound_requests", ()))
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            else:
                await asyncio.sleep(0.15)

        asyncio.run(_drive_504())
        assert meters == [1]
        assert len(audits) == 1
        assert closed_count == 1
    finally:
        release.set()
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)


# ── Row 12(e–f): Bool-safe equality, local dual-store & 12 wrapper fixtures ─


@pytest.mark.parametrize(
    "left,right,expected",
    [
        (True, 1, False),
        (1, True, False),
        (False, 0, False),
        (0, False, False),
        (True, 1.0, False),
        (0.0, False, False),
        ({"metrics_snapshot": {"likes": True}}, {"metrics_snapshot": {"likes": 1}}, False),
        ({"metrics_snapshot": {"likes": 1}}, {"metrics_snapshot": {"likes": True}}, False),
        (True, True, True),
        (1, 1, True),
        (0.5, 0.5 + 1e-13, True),
    ],
)
def test_payloads_equal_is_bool_safe(left: Any, right: Any, expected: bool):
    assert osink._payloads_equal(left, right) is expected


def test_local_graph_and_sqlite_corruption_and_dual_store_agreement(tmp_path):
    sdk = _make_local_sdk(tmp_path, "dual-store")
    try:
        scope = resolve_graph_scope(sdk)
        assert scope
        ledger = tmp_path / "dual.sqlite"
        payload = _payload()
        sink = osink.OutcomeSink(graph_id=scope, sdk=sdk, store_path=ledger)
        first = sink.ingest(payload)
        assert first["accepted"] is True

        # Empty / absent SQLite ledger still returns duplicate on identical / conflict on changed
        changed = _payload(likes=99)
        empty_sink = osink.OutcomeSink(graph_id=scope, sdk=sdk, store_path=tmp_path / "absent.sqlite")
        assert empty_sink.ingest(payload)["duplicate"] is True
        with pytest.raises(osink.OutcomeSinkConflictError):
            empty_sink.ingest(changed)

        # Corrupt SQLite payload fails BEFORE duplicate AND BEFORE conflict
        with sqlite3.connect(ledger) as conn:
            conn.execute("UPDATE outcome_sink_receipts SET payload_json = '{bad-json'")
            conn.commit()
        for sub in (payload, changed):
            with pytest.raises(osink.OutcomeSinkCorruptionError):
                sink.ingest(sub)

        # Wrong schema_version fails BEFORE duplicate AND BEFORE conflict
        with sqlite3.connect(ledger) as conn:
            conn.execute(
                "UPDATE outcome_sink_receipts SET schema_version = 'wrong.v0', payload_json = ?",
                (json.dumps(payload),),
            )
            conn.commit()
        for sub in (payload, changed):
            with pytest.raises(osink.OutcomeSinkCorruptionError):
                sink.ingest(sub)

        # Conflicting valid SQLite row vs graph hit fails BEFORE duplicate AND BEFORE conflict
        conflicting = _payload(likes=777)
        with sqlite3.connect(ledger) as conn:
            conn.execute(
                "UPDATE outcome_sink_receipts SET schema_version = ?, payload_json = ?",
                (osink.OUTCOME_SINK_SCHEMA_VERSION, json.dumps(conflicting)),
            )
            conn.commit()
        for sub in (payload, changed):
            with pytest.raises(osink.OutcomeSinkCorruptionError):
                sink.ingest(sub)

        # Existing table missing schema_version column -> OutcomeSinkCorruptionError
        bad_schema_db = tmp_path / "bad-schema.sqlite"
        with sqlite3.connect(bad_schema_db) as conn:
            conn.execute(
                "CREATE TABLE outcome_sink_receipts "
                "(graph_id TEXT, receipt_id TEXT, window TEXT, payload_json TEXT)",
            )
            conn.commit()
        bad_schema_sink = osink.OutcomeSink(graph_id=scope, sdk=sdk, store_path=bad_schema_db)
        for sub in (payload, changed):
            with pytest.raises(osink.OutcomeSinkCorruptionError):
                bad_schema_sink.ingest(sub)

        # Malformed graph outcomeSinkKey matched by eventId -> OutcomeSinkCorruptionError
        sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) SET e.outcomeSinkKey = 'tampered-key'",
            params={"eid": first["event_id"]},
        )
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            osink.OutcomeSink(graph_id=scope, sdk=sdk).ingest(payload)
    finally:
        sdk.close()


_LEDGER_COLUMNS = ("graph_id", "receipt_id", "window", "schema_version", "payload_json", "ingested_at")


@pytest.mark.parametrize("missing", _LEDGER_COLUMNS)
def test_empty_sqlite_ledger_missing_column_rejects_before_writes(tmp_path, missing):
    ledger = tmp_path / "incomplete.sqlite"
    columns = ", ".join(f"{name} TEXT" for name in _LEDGER_COLUMNS if name != missing)
    with sqlite3.connect(ledger) as conn:
        conn.execute(f"CREATE TABLE outcome_sink_receipts ({columns})")

    sdk = _make_local_sdk(tmp_path, "incomplete-ledger")
    try:
        calls = []
        sink = osink.OutcomeSink(
            graph_id=resolve_graph_scope(sdk), sdk=sdk, store_path=ledger, writer=calls.append,
        )
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            sink.ingest(_payload())
        assert calls == []
        assert sdk._get_proj().g.query("MATCH (e:Event) RETURN count(e)").result_set == [[0]]
    finally:
        sdk.close()


def test_sqlite_mixed_case_ledger_replay_returns_duplicate_without_writing(
    tmp_path, monkeypatch,
):
    sdk = _make_local_sdk(tmp_path, "mixed-case-sqlite", namespace="mixed-case-ns")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        payload = _payload("rcpt-mixed-case")
        normalized = osink.validate_outcome_sink_payload(payload)
        ledger_path = tmp_path / "mixed-case.sqlite"
        with sqlite3.connect(ledger_path) as conn:
            conn.execute(
                "CREATE TABLE OUTCOME_SINK_RECEIPTS ("
                "graph_id TEXT NOT NULL, "
                "receipt_id TEXT NOT NULL, "
                "window TEXT NOT NULL, "
                "schema_version TEXT NOT NULL, "
                "payload_json TEXT NOT NULL, "
                "ingested_at TEXT NOT NULL, "
                "PRIMARY KEY (graph_id, receipt_id, window))",
            )
            conn.execute(
                "INSERT INTO OUTCOME_SINK_RECEIPTS "
                "(graph_id, receipt_id, window, schema_version, payload_json, ingested_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    canon_gid,
                    normalized["receipt_id"],
                    normalized["metrics_snapshot"]["window"],
                    osink.OUTCOME_SINK_SCHEMA_VERSION,
                    json.dumps(normalized, sort_keys=True),
                    "2026-12-31T00:00:00+00:00",
                ),
            )
            conn.commit()

        writer_calls: list[int] = []

        def _forbid_write(*_a, **_kw):
            writer_calls.append(1)
            raise AssertionError("writer must not be invoked on replay")

        monkeypatch.setattr(sdk, "create_entity", _forbid_write)
        sink = osink.OutcomeSink(sdk=sdk, store_path=ledger_path, graph_id=canon_gid)
        res = sink.ingest(payload)
        assert res["status"] == "duplicate"
        assert res["duplicate"] is True
        assert res["accepted"] is False
        assert writer_calls == []

        with pytest.raises(osink.OutcomeSinkConflictError):
            sink.ingest(_payload("rcpt-mixed-case", likes=999))
        assert writer_calls == []

        # Same-name SQLite VIEW must fail closed before invoking writer or touching the graph.
        view_ledger = tmp_path / "view-ledger.sqlite"
        with sqlite3.connect(view_ledger) as conn:
            conn.execute(
                "CREATE TABLE backing_receipts ("
                "graph_id TEXT NOT NULL, "
                "receipt_id TEXT NOT NULL, "
                "window TEXT NOT NULL, "
                "schema_version TEXT NOT NULL, "
                "payload_json TEXT NOT NULL, "
                "ingested_at TEXT NOT NULL)",
            )
            conn.execute(
                "INSERT INTO backing_receipts VALUES (?, ?, ?, ?, ?, ?)",
                (
                    canon_gid,
                    normalized["receipt_id"],
                    normalized["metrics_snapshot"]["window"],
                    osink.OUTCOME_SINK_SCHEMA_VERSION,
                    json.dumps(normalized, sort_keys=True),
                    "2026-12-31T00:00:00+00:00",
                ),
            )
            conn.execute(
                "CREATE VIEW OUTCOME_SINK_RECEIPTS AS SELECT * FROM backing_receipts",
            )
            conn.commit()
        view_sink = osink.OutcomeSink(sdk=sdk, store_path=view_ledger, graph_id=canon_gid)
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            view_sink.ingest(payload)
        assert writer_calls == []
        _, expected_eid = osink.derive_outcome_identity(canon_gid, "rcpt-mixed-case", "24h")
        assert sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e", params={"eid": expected_eid},
        ).result_set == []
    finally:
        sdk.close()


@pytest.mark.parametrize("link_attr", ["_inner", "_sdk", "sdk", "_wrapped"])
def test_local_wrapper_sole_link_forwarding_and_bound_inner_rejected(
    tmp_path, link_attr: str,
):
    unbound = _make_local_sdk(tmp_path, f"wrap-{link_attr}")
    bound = _make_local_sdk(tmp_path, f"wrap-bound-{link_attr}")
    bound._record_tenant = ("org-1", "g-1")
    try:
        scope = resolve_graph_scope(unbound)
        assert scope

        class _GoodWrapper:
            _record_tenant = None

            def __init__(self, inner):
                setattr(self, link_attr, inner)

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return unbound._get_proj()

            def create_entity(self, *a, **kw):
                raise AssertionError("wrapper create_entity must never be called directly")

        ws = osink.OutcomeSink(graph_id=scope, sdk=_GoodWrapper(unbound))
        r1 = ws.ingest(_payload(f"wrap-ok-{link_attr}"))
        assert r1["accepted"] is True
        r2 = ws.ingest(_payload(f"wrap-ok-{link_attr}"))
        assert r2["duplicate"] is True

        # Visible-unbound wrapper exposing a carried-bound inner SDK fails closed
        writer_calls: list[int] = []
        bad = osink.OutcomeSink(
            graph_id=scope,
            sdk=_GoodWrapper(bound),
            writer=lambda _p: writer_calls.append(1),
        )
        with pytest.raises(osink.OutcomeSinkUnavailableError):
            bad.ingest(_payload(f"wrap-bad-{link_attr}"))
        assert writer_calls == []
    finally:
        unbound.close()
        bound.close()


def test_local_wrapper_negative_fixtures_i_through_xii(tmp_path, monkeypatch):
    sdk_a = _make_local_sdk(tmp_path, "wrap-a", namespace="graph_a")
    sdk_b = _make_local_sdk(tmp_path, "wrap-b", namespace="graph_b")
    try:
        scope_a = resolve_graph_scope(sdk_a)
        scope_b = resolve_graph_scope(sdk_b)
        assert scope_a and scope_b and scope_a != scope_b
        callbacks: list[int] = []

        # (i) callable _pg_record_scope() -> None, missing _record_tenant
        class _MissingTenant:
            def __init__(self, inner):
                self._inner = inner

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return self._inner._get_proj()

            def create_entity(self, *a, **kw):
                return self._inner.create_entity(*a, **kw)

        with pytest.raises(osink.OutcomeSinkUnavailableError):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=_MissingTenant(sdk_a), writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-i"))

        # (ii) pure cycle with no genuine TortoiseSDK terminal
        class _Cycle:
            _record_tenant = None

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return sdk_a._get_proj()

            def create_entity(self, *a, **kw):
                return None

        c1, c2 = _Cycle(), _Cycle()
        c1._inner = c2
        c2._inner = c1
        with pytest.raises(osink.OutcomeSinkUnavailableError):
            osink.OutcomeSink(graph_id=scope_a, sdk=c1, writer=lambda _p: callbacks.append(1)).ingest(_payload("neg-ii"))

        # (iii) closure-backed opaque wrapper & (iv) unknown _client attribute
        class _UnknownAttr:
            _record_tenant = None

            def __init__(self, client):
                self._client = client

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return sdk_a._get_proj()

            def create_entity(self, *a, **kw):
                return self._client.create_entity(*a, **kw)

        with pytest.raises(osink.OutcomeSinkUnavailableError):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=_UnknownAttr(sdk_a), writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-iv"))

        # (v) graph-A wrapper with graph-B terminal -> OutcomeSinkScopeError
        class _ScopeMismatch:
            _record_tenant = None

            def __init__(self, inner):
                self._inner = inner

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return sdk_a._get_proj()

            def create_entity(self, *a, **kw):
                return self._inner.create_entity(*a, **kw)

        with pytest.raises(osink.OutcomeSinkScopeError):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=_ScopeMismatch(sdk_b), writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-v"))

        # (vii) ambiguous multi-terminal wrapper -> OutcomeSinkUnavailableError
        class _DualTerminal:
            _record_tenant = None

            def __init__(self, a, b):
                self._inner = a
                self._sdk = b

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return sdk_a._get_proj()

            def create_entity(self, *a, **kw):
                return None

        with pytest.raises(osink.OutcomeSinkUnavailableError):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=_DualTerminal(sdk_a, sdk_b), writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-vii"))

        # (viii) & (viii-b) differing read handles: empty wrapper over populated terminal
        seed_payload = _payload("neg-viii")
        assert osink.OutcomeSink(graph_id=scope_a, sdk=sdk_a).ingest(seed_payload)["accepted"] is True

        class _EmptyRes:
            def __init__(self):
                self.result_set: list[Any] = []

        class _EmptyGraph:
            def ro_query(self, *_a, **_kw):
                return _EmptyRes()

        class _EmptyWrapper:
            _record_tenant = None

            def __init__(self, inner, graph):
                self._inner = inner
                self._graph = graph

            def _pg_record_scope(self):
                return None

            def _get_proj(self):
                return SimpleNamespace(graph_name=scope_a, g=self._graph)

            def create_entity(self, *a, **kw):
                raise AssertionError("must not write")

        ew = _EmptyWrapper(sdk_a, _EmptyGraph())
        assert osink.OutcomeSink(graph_id=scope_a, sdk=ew).ingest(seed_payload)["duplicate"] is True
        with pytest.raises(osink.OutcomeSinkConflictError):
            osink.OutcomeSink(graph_id=scope_a, sdk=ew).ingest(_payload("neg-viii", likes=123))

        # (viii-b) corrupt SQLite fails BEFORE duplicate AND BEFORE conflict
        corrupt_db = tmp_path / "neg-viiib.sqlite"
        with sqlite3.connect(corrupt_db) as conn:
            conn.execute(
                "CREATE TABLE outcome_sink_receipts "
                "(graph_id TEXT, receipt_id TEXT, window TEXT, schema_version TEXT, payload_json TEXT, ingested_at TEXT)",
            )
            conn.execute(
                "INSERT INTO outcome_sink_receipts VALUES (?, ?, ?, ?, ?, ?)",
                (scope_a, "neg-viii", "24h", osink.OUTCOME_SINK_SCHEMA_VERSION, "{bad", "2026-12-30T00:00:00Z"),
            )
            conn.commit()
        for sub in (seed_payload, _payload("neg-viii", likes=123)):
            with pytest.raises(osink.OutcomeSinkCorruptionError):
                osink.OutcomeSink(
                    graph_id=scope_a, sdk=ew, store_path=corrupt_db, writer=lambda _p: callbacks.append(1),
                ).ingest(sub)

        # (ix) wrapper-hit / terminal-absent -> OutcomeSinkCorruptionError
        class _FakeHitGraph:
            def __init__(self, props, eid):
                self._props = props
                self._eid = eid

            def ro_query(self, *_a, **_kw):
                return SimpleNamespace(result_set=[[self._eid, self._eid, self._props]])

        ck, ceid = osink.derive_outcome_identity(scope_a, "neg-ix", "24h")
        _, _, hit_props = osink.build_outcome_event_spec(ck, _payload("neg-ix"))
        hit_props.update({"id": ceid, "eventId": ceid})
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            osink.OutcomeSink(
                graph_id=scope_a,
                sdk=_EmptyWrapper(sdk_a, _FakeHitGraph(hit_props, ceid)),
                writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-ix"))

        # (x) wrapper-hit / terminal-conflicting -> OutcomeSinkCorruptionError
        ck8, ceid8 = osink.derive_outcome_identity(scope_a, "neg-viii", "24h")
        _, _, diff_props = osink.build_outcome_event_spec(ck8, _payload("neg-viii", likes=999))
        diff_props.update({"id": ceid8, "eventId": ceid8})
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            osink.OutcomeSink(
                graph_id=scope_a,
                sdk=_EmptyWrapper(sdk_a, _FakeHitGraph(diff_props, ceid8)),
                writer=lambda _p: callbacks.append(1),
            ).ingest(seed_payload)

        # (xi) ambient-only tenant binding & (xii) env-only tenant binding -> OutcomeSinkUnavailableError
        with rw.use_record_tenant("org-amb", "g-amb"), pytest.raises(
            osink.OutcomeSinkUnavailableError
        ):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=sdk_a, writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-xi"))

        monkeypatch.setenv("TORTOISE_RECORD_ORG_ID", "org-env")
        monkeypatch.setenv("TORTOISE_RECORD_GRAPH_ID", "g-env")
        monkeypatch.setenv("TORTOISE_RECORD_SINGLE_TENANT", "1")
        with pytest.raises(osink.OutcomeSinkUnavailableError):
            osink.OutcomeSink(
                graph_id=scope_a, sdk=sdk_a, writer=lambda _p: callbacks.append(1),
            ).ingest(_payload("neg-xii"))

        assert callbacks == []
    finally:
        sdk_a.close()
        sdk_b.close()


def test_direct_emit_event_propagates_outcome_sink_record_unavailable_error(
    tmp_path, monkeypatch, caplog,
):
    sdk = _make_local_sdk(tmp_path, "emit-unavail")
    try:
        monkeypatch.setattr(lw, "_record_owns_position", lambda **_kw: False)
        before_failures = sdk._journal_write_failures
        with (
            caplog.at_level("ERROR"),
            lw._require_record_owned_ordinal(),
            pytest.raises(OutcomeSinkRecordUnavailableError),
        ):
            sdk._emit_event("EventRecorded", id="outcome_receipt_" + "0" * 24)
        assert sdk._journal_write_failures == before_failures
        assert not any("LIVE-ONLY" in rec.message for rec in caplog.records)
    finally:
        sdk.close()


# ── DB-free: 10-column PG receipt validation, hook isolation, 4-phase _sdk_lock ─


def test_validate_pg_receipt_row_all_ten_columns():
    p = _payload("rcpt-val-10")
    _, eid = osink.derive_outcome_identity("g-canon", "rcpt-val-10", "24h")
    attempt = str(uuid.uuid4())
    valid_row = {
        "org_id": "org-1",
        "graph_id": "g-1",
        "receipt_id": "rcpt-val-10",
        "metrics_window": "24h",
        "event_id": eid,
        "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
        "payload_json": p,
        "cache_fold_disclosure": ag.build_cache_fold_disclosure(_sample_denial()),
        "commit_attempt_id": attempt,
        "created_at": datetime.now(UTC),
    }
    validated = osink._validate_pg_receipt_row(
        valid_row,
        pg_org_id="org-1",
        pg_graph_id="g-1",
        canonical_graph_id="g-canon",
        expected_receipt_id="rcpt-val-10",
        expected_window="24h",
    )
    assert validated.event_id == eid
    assert str(validated.commit_attempt_id) == attempt

    bad_mutations = [
        lambda r: r.__setitem__("org_id", "org-other"),
        lambda r: r.__setitem__("graph_id", "g-other"),
        lambda r: r.__setitem__("schema_version", "bad.v0"),
        lambda r: r.__setitem__("receipt_id", "rcpt-other"),
        lambda r: r.__setitem__("metrics_window", "72h"),
        lambda r: r.__setitem__("event_id", "outcome_receipt_" + "f" * 24),
        lambda r: r.__setitem__("payload_json", {**p, "edit_distance": 10**400}),
        lambda r: r.__setitem__("payload_json", {**p, "metrics_snapshot": {**p["metrics_snapshot"], "likes": True}}),
        lambda r: r.__setitem__("cache_fold_disclosure", {"cache_fold_denied": True}),
        lambda r: r.__setitem__("commit_attempt_id", str(uuid.uuid1())),
        lambda r: r.__setitem__("created_at", datetime(2026, 12, 30, 12, 0, 0)),
        lambda r: r.pop("created_at"),
    ]
    for mut in bad_mutations:
        bad = dict(valid_row)
        mut(bad)
        with pytest.raises(osink.OutcomeSinkCorruptionError):
            osink._validate_pg_receipt_row(
                bad,
                pg_org_id="org-1",
                pg_graph_id="g-1",
                canonical_graph_id="g-canon",
                expected_receipt_id="rcpt-val-10",
                expected_window="24h",
            )


@pytest.mark.parametrize("reconciled", [False, True])
def test_finalize_post_commit_hooks_per_callback_isolation(caplog, reconciled: bool):
    ran: list[str] = []

    def _boom():
        ran.append("first")
        raise RuntimeError("hook 1 failed")

    def _second():
        ran.append("second")

    res = opg.OutcomeTxResult(
        status="accepted",
        http_status=201,
        body={},
        winning_commit=True,
        reconciled=reconciled,
        event_id="outcome_receipt_" + "a" * 24,
        validated_disclosure=ag.build_cache_fold_disclosure(_sample_denial()),
        post_commit_hooks=[_boom, _second],
    )
    with caplog.at_level("WARNING"):
        opg.finalize_outcome_winning_commit(None, res, pg_org_id="org-1", pg_graph_id="g-1")
        # Calling finalize a second time is strictly a no-op (once-only).
        opg.finalize_outcome_winning_commit(None, res, pg_org_id="org-1", pg_graph_id="g-1")
    assert ran == ["first", "second"]
    assert any("outcome sink post-commit hook failed" in rec.message for rec in caplog.records)


def test_four_phase_sdk_lock_cancellation_and_detach_matrix(monkeypatch):
    class _TrackedSdk:
        _record_tenant = ("org-1", "g-1")
        graph_id = "g-canon"

        def __init__(self):
            self.closed = 0

        def _pg_record_scope(self):
            return ("org-1", "g-1")

        def _get_proj(self):
            return SimpleNamespace(graph_name="g-canon", g=SimpleNamespace(name="g-canon"))

        def close(self):
            self.closed += 1

    eid = osink.derive_outcome_identity("g-canon", "rcpt-4p", "24h")[1]
    prev = dict(ha.app.dependency_overrides)
    try:
        ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: _org()
        monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))

        # Case 1a: cancelled while acquisition queued -> 0 opens, 0 closes
        opened_1a: list[int] = []
        started_1a = asyncio.Event()

        async def _queued_open(*_a, **kw):
            started_1a.set()
            await asyncio.sleep(5.0)
            opened_1a.append(1)
            return kw["wrap_worker"](lambda: _TrackedSdk())()

        monkeypatch.setattr(ha, "_data_sdk_offloaded", _queued_open)

        async def _run_1a():
            req = SimpleNamespace(
                query_params=SimpleNamespace(getlist=lambda _k: []),
                body=lambda: _awaitable(json.dumps(_payload("rcpt-4p")).encode("utf-8")),
            )
            task = asyncio.create_task(ha.post_talking_point_outcome(req, org=_org()))
            await started_1a.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_run_1a())
        assert opened_1a == []

        # Case 2b/3c: active lookup / quota lease defers sdk.close() until lease exits
        sdk_2b = _TrackedSdk()
        close_seen_inside: list[int] = []
        in_lookup = threading.Event()
        release_lookup = threading.Event()

        async def _open_2b(*_a, **kw):
            return kw["wrap_worker"](lambda: sdk_2b)()

        async def _read_2b(fn, **_kw):
            fut = asyncio.get_running_loop().run_in_executor(None, fn)
            return await asyncio.shield(fut)

        def _slow_prelim(*_a, **_kw):
            in_lookup.set()
            release_lookup.wait(timeout=3.0)
            close_seen_inside.append(sdk_2b.closed)
            return None

        monkeypatch.setattr(ha, "_data_sdk_offloaded", _open_2b)
        monkeypatch.setattr(ha, "_read_offload", _read_2b)
        monkeypatch.setattr(opg, "preliminary_lookup_pg", _slow_prelim)

        async def _run_2b():
            req = SimpleNamespace(
                query_params=SimpleNamespace(getlist=lambda _k: []),
                body=lambda: _awaitable(json.dumps(_payload("rcpt-4p")).encode("utf-8")),
            )
            task = asyncio.create_task(ha.post_talking_point_outcome(req, org=_org()))
            while not in_lookup.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Still inside active lease -> NOT closed yet.
            assert sdk_2b.closed == 0
            release_lookup.set()
            for _ in range(100):
                if sdk_2b.closed == 1:
                    break
                await asyncio.sleep(0.01)

        asyncio.run(_run_2b())
        assert close_seen_inside == [0]
        assert sdk_2b.closed == 1

        # Case 4 & 5: mid-execution write cancel still submits bookkeeping once and closes SDK once
        sdk_5 = _TrackedSdk()
        in_write = threading.Event()
        release_write = threading.Event()
        meters_5: list[int] = []
        audits_5: list[int] = []

        async def _open_5(*_a, **kw):
            return kw["wrap_worker"](lambda: sdk_5)()

        async def _write_5(fn, **_kw):
            return await asyncio.get_running_loop().run_in_executor(None, fn)

        def _blocked_write(*_a, **_kw):
            in_write.set()
            release_write.wait(timeout=3.0)
            return opg.OutcomeTxResult(
                status="accepted",
                http_status=201,
                body={"event_id": eid},
                winning_commit=True,
                event_id=eid,
                canonical_graph_id="g-canon",
                window="24h",
            )

        def _sub_5(_ex, fn, /, *a, **kw):
            fut: concurrent.futures.Future = concurrent.futures.Future()
            if fn is ha._record_write_op:
                meters_5.append(kw.get("nodes_written", 0))
                fut.set_exception(RuntimeError("post-detach meter fail"))
            elif getattr(fn, "__self__", None) is ha._audit_logger and getattr(fn, "__name__", None) == "append":
                audits_5.append(1)
                fut.set_exception(RuntimeError("post-detach audit fail"))
            else:
                fut.set_result(None)
            return fut

        alerts_5: list[str] = []
        monkeypatch.setattr(ha, "_data_sdk_offloaded", _open_5)
        monkeypatch.setattr(ha, "_read_offload", _read_2b)
        monkeypatch.setattr(ha, "_write_offload", _write_5)
        monkeypatch.setattr(opg, "preliminary_lookup_pg", lambda *_a, **_kw: None)
        monkeypatch.setattr(ha, "_check_org_limit_off_loop", lambda *_a, **_kw: _awaitable(None))
        monkeypatch.setattr(opg, "execute_option_b_tx", _blocked_write)
        monkeypatch.setattr(ha, "_submit_off_loop", _sub_5)
        monkeypatch.setattr(ha, "_alert_unmetered", lambda lane, *_a: alerts_5.append(lane))

        async def _run_5():
            req = SimpleNamespace(
                query_params=SimpleNamespace(getlist=lambda _k: []),
                body=lambda: _awaitable(json.dumps(_payload("rcpt-4p")).encode("utf-8")),
            )
            task = asyncio.create_task(ha.post_talking_point_outcome(req, org=_org()))
            while not in_write.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert sdk_5.closed == 0
            release_write.set()
            for _ in range(100):
                if sdk_5.closed == 1:
                    break
                await asyncio.sleep(0.01)

        asyncio.run(_run_5())
        assert meters_5 == [1]
        assert audits_5 == [1]
        assert alerts_5 == ["outcome_write_op"]
        assert sdk_5.closed == 1
    finally:
        release_lookup.set() if "release_lookup" in locals() else None
        release_write.set() if "release_write" in locals() else None
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)


def test_cancellation_at_completion_still_submits_metering_and_audit_once(monkeypatch):
    class _FakeSdk:
        def __init__(self):
            self._record_tenant = ("org-1", "g-1")
            self.closed = 0

        def _pg_record_scope(self):
            return ("org-1", "g-1")

        def close(self):
            self.closed += 1

    fake_sdk = _FakeSdk()
    meters: list[int] = []
    audits: list[int] = []
    orig_shield = asyncio.shield

    async def _open(_org_arg, *, attach_projection=True, wrap_worker=None):
        return wrap_worker(lambda: fake_sdk)() if wrap_worker else fake_sdk

    async def _read(fn, *, op=""):
        return fn()

    async def _write(fn, *, op=""):
        return fn()

    def _win_tx(*_a, **_kw):
        return opg.OutcomeTxResult(
            status="accepted",
            http_status=201,
            body={"status": "accepted"},
            winning_commit=True,
            event_id="outcome_receipt_0000000000000000000000cc",
            canonical_graph_id="g-canon",
            window="24h",
        )

    def _sub(_ex, fn, /, *_a, **kw):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if fn is ha._record_write_op:
            meters.append(kw.get("nodes_written", 0))
            fut.set_result(None)
        elif getattr(fn, "__self__", None) is ha._audit_logger and getattr(fn, "__name__", None) == "append":
            audits.append(1)
            fut.set_result(None)
        else:
            fut.set_result(None)
        return fut

    from tortoise import talking_points as _tp

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _open)
    monkeypatch.setattr(ha, "_read_offload", _read)
    monkeypatch.setattr(ha, "_write_offload", _write)
    monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _o: ("org-1", "g-1"))
    monkeypatch.setattr(_tp, "_checked_graph_scope", lambda *_a, **_kw: "g-canon")
    monkeypatch.setattr(opg, "preliminary_lookup_pg", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", lambda *_a, **_kw: _awaitable(None))
    monkeypatch.setattr(opg, "execute_option_b_tx", _win_tx)
    monkeypatch.setattr(opg, "finalize_outcome_winning_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "_submit_off_loop", _sub)

    async def _run():
        req = SimpleNamespace(
            query_params=SimpleNamespace(getlist=lambda _k: []),
            body=lambda: _awaitable(json.dumps(_payload("rcpt-cancel-done")).encode("utf-8")),
        )
        task = asyncio.create_task(ha.post_talking_point_outcome(req, org=_org()))

        def _cancel_after_worker(awaitable):
            inner = orig_shield(awaitable)

            async def _wrap():
                res = await inner
                # Worker finished while caller_detached was still False; cancel right as HTTP resumes.
                task.cancel()
                await asyncio.sleep(0)
                return res

            return _wrap()

        monkeypatch.setattr(asyncio, "shield", _cancel_after_worker)
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert meters == [1]
    assert audits == [1]
    assert fake_sdk.closed == 1


# ── Live Postgres certification legs (required by record-postgres-leg-gate.py) ─


@pytest.fixture
def pg_outcome_env(tmp_path, monkeypatch):
    """Isolated PG DB with `tortoise_record_app` DSN, active cursor, and armed SDK factory."""
    from tests.test_9078_record_written_by_production_path import _app_role_dsn

    base_dsn, psycopg2 = _driver()
    with _isolated_record_db(base_dsn, psycopg2) as (test_dsn, owner_conn, pg2):
        app_dsn = _app_role_dsn(test_dsn)
        org_id = f"org-17571-{uuid.uuid4().hex[:8]}"
        graph_id = f"g-17571-{uuid.uuid4().hex[:8]}"
        canon_gid = f"canon_{uuid.uuid4().hex[:8]}"
        with owner_conn.cursor() as cur:
            _seed_org_and_graph(cur, org_id, graph_id)
            cur.execute(
                "INSERT INTO public.record_cursor (org_id, graph_id, mode, seq) "
                "VALUES (%s, %s, 'active', 0) ON CONFLICT (org_id, graph_id) "
                "DO UPDATE SET mode = 'active'",
                (org_id, graph_id),
            )
        monkeypatch.setenv("TORTOISE_RECORD_DSN", app_dsn)
        monkeypatch.setenv("TORTOISE_RECORD_ALLOCATE", "1")
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", "prefer")
        monkeypatch.setenv("TORTOISE_RECORD_MAX_CONNECTIONS", "4")
        monkeypatch.setenv("TORTOISE_RECORD_CONNECTION_WAIT_S", "2.0")
        rw._release_pooled_connections()

        def _make_sdk(name: str = "pg") -> TortoiseSDK:
            s = _make_local_sdk(tmp_path, name, namespace=canon_gid)
            s._bind_record_tenant(org_id, graph_id)
            return s

        yield SimpleNamespace(
            test_dsn=test_dsn,
            app_dsn=app_dsn,
            owner_conn=owner_conn,
            psycopg2=pg2,
            org_id=org_id,
            graph_id=graph_id,
            canon_gid=canon_gid,
            make_sdk=_make_sdk,
        )
        with contextlib.suppress(Exception):
            rw._release_pooled_connections()


def _seed_pg_receipt_row(
    owner_conn,
    org_id: str,
    graph_id: str,
    canon_gid: str,
    payload: dict[str, Any],
    *,
    commit_attempt_id: str | None = None,
    disclosure: dict[str, Any] | None = None,
) -> str:
    _, eid = osink.derive_outcome_identity(
        canon_gid, payload["receipt_id"], payload["metrics_snapshot"]["window"],
    )
    with owner_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO public.outcome_sink_receipts "
            "(org_id, graph_id, receipt_id, metrics_window, event_id, schema_version, "
            " payload_json, cache_fold_disclosure, commit_attempt_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::uuid)",
            (
                org_id,
                graph_id,
                payload["receipt_id"],
                payload["metrics_snapshot"]["window"],
                eid,
                osink.OUTCOME_SINK_SCHEMA_VERSION,
                json.dumps(payload),
                json.dumps(disclosure) if disclosure is not None else None,
                commit_attempt_id or str(uuid.uuid4()),
            ),
        )
    return eid


def test_pg_outcome_concurrency_lock_wait_and_single_slot_pool(pg_outcome_env, monkeypatch):
    env = pg_outcome_env
    from tortoise import record_serve as _rs
    from tortoise.live import reading_event_lock_for

    monkeypatch.setenv("TORTOISE_RECORD_MAX_CONNECTIONS", "1")
    monkeypatch.setenv("TORTOISE_RECORD_CONNECTION_WAIT_S", "0.5")
    rw._release_pooled_connections()

    # Strong-ref _PooledConnection close()/discard() instrumentation.
    issued_conns: list[tuple[Any, dict[str, int]]] = []
    orig_open_record = _rs.open_record

    class _TrackedConnProxy:
        def __init__(self, inner: Any, counts: dict[str, int]):
            object.__setattr__(self, "_inner", inner)
            object.__setattr__(self, "_counts", counts)

        def close(self):
            object.__getattribute__(self, "_counts")["close"] += 1
            return object.__getattribute__(self, "_inner").close()

        def discard(self):
            object.__getattribute__(self, "_counts")["discard"] += 1
            inner = object.__getattribute__(self, "_inner")
            if callable(getattr(inner, "discard", None)):
                return inner.discard()
            return inner.close()

        def __getattr__(self, name: str):
            return getattr(object.__getattribute__(self, "_inner"), name)

        def __setattr__(self, name: str, value: Any):
            if name.startswith("_"):
                object.__setattr__(self, name, value)
                return
            setattr(object.__getattribute__(self, "_inner"), name, value)

    def _tracked_open_record(*a, **kw):
        conn = orig_open_record(*a, **kw)
        counts = {"close": 0, "discard": 0}
        proxy = _TrackedConnProxy(conn, counts)
        issued_conns.append((proxy, counts))
        return proxy

    monkeypatch.setattr(_rs, "open_record", _tracked_open_record)

    baseline_active = rw._active_record_connection_count()
    sdk = env.make_sdk("single-slot")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-slot-1")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")

        # Non-denied write under MAX_CONNECTIONS=1 (proves savepoint reuse in BOTH
        # _scoped_pg_record and record_owns_position with zero nested borrows!)
        res = opg.execute_option_b_tx(
            sdk,
            pg_org_id=env.org_id,
            pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid,
            canonical_key=ck,
            expected_event_id=eid,
            normalized_payload=p,
            denial=None,
        )
        assert res.winning_commit is True and res.http_status == 201
        opg.finalize_outcome_winning_commit(sdk, res, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        assert rw._active_record_connection_count() == baseline_active
        assert issued_conns and all(c["close"] >= 1 or c["discard"] >= 1 for _h, c in issued_conns)

        # Independent lock check: advisory lock is immediately free after commit.
        with _connect_pinned(env.psycopg2, env.app_dsn) as chk, chk.cursor() as cur:
            sql, params = _advisory_lock_key_sql(env.org_id, env.graph_id, eid)
            cur.execute(sql, params)
            assert cur.fetchone() == (True,)

        # Two-thread reading_event_lock_for lock-order barrier under MAX_CONNECTIONS=1.
        p_ord = _payload("rcpt-lock-order")
        ck_o, eid_o = osink.derive_outcome_identity(canon_gid, p_ord["receipt_id"], "24h")
        holder_ready = threading.Event()
        holder_release = threading.Event()
        ord_res: list[opg.OutcomeTxResult] = []
        ord_err: list[BaseException] = []

        def _hold_event_lock():
            with reading_event_lock_for(eid_o):
                holder_ready.set()
                holder_release.wait(timeout=3.0)

        def _run_ord_post():
            try:
                ord_res.append(
                    opg.execute_option_b_tx(
                        sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                        canonical_graph_id=canon_gid, canonical_key=ck_o,
                        expected_event_id=eid_o, normalized_payload=p_ord, denial=None,
                    )
                )
            except BaseException as exc:
                ord_err.append(exc)

        t_lock = threading.Thread(target=_hold_event_lock)
        t_post = threading.Thread(target=_run_ord_post)
        t_lock.start()
        assert holder_ready.wait(timeout=2.0)
        t_post.start()
        time.sleep(0.15)
        assert t_post.is_alive()
        holder_release.set()
        t_lock.join(timeout=5.0)
        t_post.join(timeout=5.0)
        assert ord_err == [] and ord_res[0].http_status == 201

        # Advisory lock-wait barrier: hold exact 'outcome-sink:' lock in T_hold,
        # commit competing receipt while route waits, verify waiting route returns 200 duplicate.
        p_wait = _payload("rcpt-wait-1")
        ck_w, eid_w = osink.derive_outcome_identity(canon_gid, p_wait["receipt_id"], "24h")
        monkeypatch.setenv("TORTOISE_RECORD_MAX_CONNECTIONS", "4")
        rw._release_pooled_connections()
        t_hold = _connect_pinned(env.psycopg2, env.app_dsn)
        t_hold.autocommit = False
        wait_result: list[opg.OutcomeTxResult] = []
        wait_err: list[BaseException] = []
        try:
            with t_hold.cursor() as cur:
                rp.scope_connection(t_hold, env.org_id)
                opg._acquire_outcome_advisory_lock(cur, env.org_id, env.graph_id, eid_w)

            def _run_waiter():
                w_sdk = env.make_sdk("waiter")
                try:
                    wait_result.append(
                        opg.execute_option_b_tx(
                            w_sdk,
                            pg_org_id=env.org_id,
                            pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid,
                            canonical_key=ck_w,
                            expected_event_id=eid_w,
                            normalized_payload=p_wait,
                            denial=None,
                        ),
                    )
                except BaseException as exc:
                    wait_err.append(exc)
                finally:
                    w_sdk.close()

            th = threading.Thread(target=_run_waiter)
            th.start()
            time.sleep(0.2)
            assert th.is_alive()
            _seed_pg_receipt_row(env.owner_conn, env.org_id, env.graph_id, canon_gid, p_wait)
            t_hold.commit()
            th.join(timeout=5.0)
            assert not th.is_alive()
            assert wait_err == []
            assert wait_result[0].http_status == 200 and wait_result[0].winning_commit is False
        finally:
            with contextlib.suppress(Exception):
                t_hold.close()

        # Direct INSERT ... ON CONFLICT DO NOTHING RETURNING zero-row recovery barrier.
        p_ins = _payload("rcpt-ins-conflict")
        ck_i, eid_i = osink.derive_outcome_identity(canon_gid, p_ins["receipt_id"], "24h")
        orig_fetch = opg._fetch_and_validate_receipt
        injected_race = [False]

        def _fetch_then_seed(*a, **kw):
            found = orig_fetch(*a, **kw)
            if not injected_race[0] and kw.get("receipt_id") == p_ins["receipt_id"]:
                injected_race[0] = True
                _seed_pg_receipt_row(env.owner_conn, env.org_id, env.graph_id, canon_gid, p_ins)
            return found

        monkeypatch.setattr(opg, "_fetch_and_validate_receipt", _fetch_then_seed)
        r_ins = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_i, expected_event_id=eid_i,
            normalized_payload=p_ins, denial=None,
        )
        assert r_ins.http_status == 200 and r_ins.winning_commit is False
        monkeypatch.setattr(opg, "_fetch_and_validate_receipt", orig_fetch)

        # Rollback failure triggers discard_connection so pool never parks aborted backend.
        discarded: list[int] = []
        orig_discard_fn = rw.discard_connection

        class _FailingRollbackProxy:
            def __init__(self, inner: Any):
                object.__setattr__(self, "_inner", inner)

            def rollback(self):
                raise RuntimeError("rollback boom")

            def close(self):
                inner = object.__getattribute__(self, "_inner")
                if callable(getattr(inner, "discard", None)):
                    return inner.discard()
                return inner.close()

            def __getattr__(self, name: str):
                return getattr(object.__getattribute__(self, "_inner"), name)

            def __setattr__(self, name: str, value: Any):
                if name.startswith("_"):
                    object.__setattr__(self, name, value)
                    return
                setattr(object.__getattribute__(self, "_inner"), name, value)

        def _spy_discard(c):
            discarded.append(1)
            return orig_discard_fn(object.__getattribute__(c, "_inner") if isinstance(c, _FailingRollbackProxy) else c)

        monkeypatch.setattr(rw, "discard_connection", _spy_discard)
        monkeypatch.setattr(_rs, "open_record", orig_open_record)
        _chk_conn = _rs.open_record()
        _chk_conn.close()
        orig_rb_open = _rs.open_record

        def _failing_rb_open(*a, **kw):
            return _FailingRollbackProxy(orig_rb_open(*a, **kw))

        monkeypatch.setattr(_rs, "open_record", _failing_rb_open)
        with pytest.raises(opg.OutcomeSinkTxError), opg._route_pg_tx(sdk, env.org_id):
            raise opg.OutcomeSinkTxError(503, "outcome_sink_unavailable", "boom")
        assert len(discarded) == 1
        monkeypatch.setattr(_rs, "open_record", orig_open_record)
        monkeypatch.setattr(rw, "discard_connection", orig_discard_fn)

        # Borrowed-tx mismatched-tenant non-reuse (all 4 orthogonal cases) + real-SQL savepoint recovery.
        tx_conn = _connect_pinned(env.psycopg2, env.app_dsn)
        tx_conn.autocommit = False
        try:
            rp.scope_connection(tx_conn, env.org_id)
            with tx_conn.cursor() as s_cur:
                s_cur.execute("CREATE TEMP TABLE _sp_sentinel (v int) ON COMMIT DROP")
                s_cur.execute("INSERT INTO _sp_sentinel VALUES (42)")
            other_org = f"org-mm-{uuid.uuid4().hex[:6]}"
            other_graph = f"g-mm-{uuid.uuid4().hex[:6]}"
            with env.owner_conn.cursor() as cur:
                _seed_org_and_graph(cur, other_org, other_graph)
            with rw._use_analytic_tx_conn(tx_conn, env.org_id, env.graph_id):
                # (a) record_owns_position org-only mismatch -> must NOT reuse tx_conn
                rw.record_owns_position(durable=True, tenant=(other_org, env.graph_id))
                # (b) _scoped_pg_record argument-org-only mismatch -> must NOT reuse tx_conn
                with sdk._scoped_pg_record(other_org) as (c_b, _cur_b):
                    assert c_b is not tx_conn
                # (c) graph-only mismatch -> must NOT reuse tx_conn
                rw.record_owns_position(durable=True, tenant=(env.org_id, other_graph))
                sdk_other_g = env.make_sdk("other-g")
                sdk_other_g._bind_record_tenant(env.org_id, other_graph)
                try:
                    with sdk_other_g._scoped_pg_record(env.org_id) as (c_c, _cur_c):
                        assert c_c is not tx_conn
                finally:
                    sdk_other_g.close()
                # (d) _scoped_pg_record binding-org-only mismatch -> must NOT reuse tx_conn
                sdk_other_o = env.make_sdk("other-o")
                sdk_other_o._bind_record_tenant(other_org, env.graph_id)
                try:
                    with sdk_other_o._scoped_pg_record(env.org_id) as (c_d, _cur_d):
                        assert c_d is not tx_conn
                finally:
                    sdk_other_o.close()

                # Matched real-SQL-error savepoint recovery on _scoped_pg_record
                with pytest.raises(env.psycopg2.Error), sdk._scoped_pg_record(env.org_id) as (reused_conn, cur):
                    assert reused_conn is tx_conn
                    cur.execute("SELECT 1 / 0")
                assert opg._is_intrans(tx_conn)
                with tx_conn.cursor() as s_cur:
                    s_cur.execute("SELECT v FROM _sp_sentinel")
                    assert s_cur.fetchone() == (42,)

                # Matched real-SQL-error savepoint recovery on record_owns_position
                from tortoise import record_allocator as _ra

                orig_read_cursor = _ra.read_cursor

                def _sql_err_cursor(conn, **_kw):
                    with conn.cursor() as ec:
                        ec.execute("SELECT 1 / 0")
                    return None

                monkeypatch.setattr(_ra, "read_cursor", _sql_err_cursor)
                assert rw.record_owns_position(
                    durable=True, tenant=(env.org_id, env.graph_id),
                ) is False
                monkeypatch.setattr(_ra, "read_cursor", orig_read_cursor)
                assert opg._is_intrans(tx_conn)
                with tx_conn.cursor() as s_cur:
                    s_cur.execute("SELECT v FROM _sp_sentinel")
                    assert s_cur.fetchone() == (42,)
        finally:
            with contextlib.suppress(Exception):
                tx_conn.rollback()
                tx_conn.close()
    finally:
        sdk.close()
        assert rw._active_record_connection_count() == baseline_active


def _rp_scope_prologue_sqls() -> frozenset[str]:
    """Exact SQL constants executed by `record_projection.scope_connection` (#14524)."""
    return frozenset(
        s for s in (
            *getattr(rp, "TENANT_GUC_PROLOGUE_SQLS", ()),
            *getattr(rp, "TENANT_GUC_PROLOGUE_WARM_SQLS", ()),
            getattr(rp, "TENANT_GUC_SQL", None),
            getattr(rp, "TENANT_GUC_WARM_SQL", None),
            getattr(rp, "TENANT_GUC_SCOPE_SQL", None),
            getattr(rp, "TENANT_GUC_SCOPE_WARM_SQL", None),
            getattr(rp, "_TENANT_SET_SQL", None),
            getattr(rp, "TENANT_SCOPE_SQL", None),
            getattr(rp, "TENANT_SCOPE_VERIFY_SQL", None),
        )
        if isinstance(s, str)
    )


def test_pg_outcome_require_read_committed_all_five_sites(pg_outcome_env, monkeypatch):
    env = pg_outcome_env
    from tortoise import record_allocator as ra
    from tortoise import record_serve as _rs

    sdk = env.make_sdk("iso")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-iso")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        orig_open = _rs.open_record

        class _SqlSpyCursor:
            def __init__(self, inner, log):
                self._inner = inner
                self._log = log

            def execute(self, sql, *a, **kw):
                self._log.append(str(sql))
                return self._inner.execute(sql, *a, **kw)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        class _RRConnProxy:
            def __init__(self, inner, log):
                self._inner = inner
                self._log = log

            def cursor(self, *a, **kw):
                return _SqlSpyCursor(self._inner.cursor(*a, **kw), self._log)

            def close(self):
                return self._inner.close()

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        def _run_site(site_idx: int):
            sql_log: list[str] = []

            def _rr_open(*a, **kw):
                c = orig_open(*a, **kw)
                try:
                    c.rollback()
                    with c.cursor() as ic:
                        ic.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                except BaseException:
                    c.close()
                    raise
                return _RRConnProxy(c, sql_log)

            monkeypatch.setattr(_rs, "open_record", _rr_open)
            try:
                if site_idx == 1:
                    with pytest.raises(opg.OutcomeSinkTxError) as ei:
                        opg.preliminary_lookup_pg(
                            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
                        )
                    assert ei.value.status_code == 503
                    assert isinstance(ei.value.__cause__, ra.IsolationRefused)
                elif site_idx == 2:
                    with pytest.raises(opg.OutcomeSinkTxError) as ei:
                        opg.locked_quota_recheck_pg(
                            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid, normalized_payload=p,
                        )
                    assert ei.value.status_code == 503
                    assert isinstance(ei.value.__cause__, ra.IsolationRefused)
                elif site_idx == 3:
                    with pytest.raises(opg.OutcomeSinkTxError) as ei:
                        opg.execute_option_b_tx(
                            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid, normalized_payload=p, denial=None,
                        )
                    assert ei.value.status_code == 503
                    assert isinstance(ei.value.__cause__, ra.IsolationRefused)
                elif site_idx == 4:
                    with pytest.raises(opg.OutcomeSinkTxError) as ei:
                        opg.reconcile_ambiguous_commit_pg(
                            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                            normalized_payload=p, this_attempt_id=uuid.uuid4(), expected_disclosure=None, post_commit_hooks=[],
                        )
                    assert ei.value.status_code == 503
                    assert isinstance(ei.value.__cause__, ra.IsolationRefused)
                else:
                    with pytest.raises(ra.IsolationRefused):
                        opg._read_authoritative_event_row(sdk, env.org_id, env.graph_id, eid)
                # Verify IsolationRefused tripped on transaction_isolation BEFORE any lock, receipt, or event SQL!
                # Exclude only exact `scope_connection` prologue constants (#14524 inlines
                # `THE_RECORD_TABLES` — including `'outcome_sink_receipts'` — in `TENANT_GUC_SQL`).
                prologues = _rp_scope_prologue_sqls()
                non_prologue = [s for s in sql_log if s not in prologues]
                joined_all = "\n".join(sql_log)
                joined_non_prologue = "\n".join(non_prologue)
                assert any("transaction_isolation" in s.lower() for s in non_prologue)
                assert "pg_advisory_xact_lock" not in joined_all
                assert "outcome_sink_receipts" not in joined_non_prologue
                assert "public.outcome_sink_receipts" not in joined_all
                assert "FROM public.event" not in joined_all
            finally:
                monkeypatch.setattr(_rs, "open_record", orig_open)

        for idx in (1, 2, 3, 4, 5):
            _run_site(idx)
    finally:
        sdk.close()


def test_pg_outcome_conflict_immutability_and_append_only(pg_outcome_env):
    env = pg_outcome_env
    sdk = env.make_sdk("conflict")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-conf-1")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        res = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
            normalized_payload=p, denial=None,
        )
        assert res.http_status == 201
        opg.finalize_outcome_winning_commit(sdk, res, pg_org_id=env.org_id, pg_graph_id=env.graph_id)

        # Replay identical -> 200 duplicate
        dup = opg.preliminary_lookup_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
        )
        assert dup is not None and dup.http_status == 200 and dup.body["duplicate"] is True

        # Changed payload -> 409 outcome_sink_conflict
        with pytest.raises(opg.OutcomeSinkTxError) as exc_info:
            opg.execute_option_b_tx(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                normalized_payload=_payload("rcpt-conf-1", likes=999), denial=None,
            )
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "outcome_sink_conflict"

        # Runtime app role UPDATE/DELETE refused with 42501
        with _connect_pinned(env.psycopg2, env.app_dsn) as app_conn:
            app_conn.autocommit = False
            with app_conn.cursor() as cur:
                rp.scope_connection(app_conn, env.org_id)
                with pytest.raises(Exception) as upd_exc:
                    cur.execute(
                        "UPDATE public.outcome_sink_receipts SET receipt_id = 'x' "
                        "WHERE org_id = %s AND graph_id = %s AND receipt_id = 'rcpt-conf-1'",
                        (env.org_id, env.graph_id),
                    )
                assert getattr(upd_exc.value, "pgcode", None) == "42501"
                app_conn.rollback()
    finally:
        sdk.close()


def test_pg_outcome_atomic_rollback_and_pre_commit_guards(pg_outcome_env, monkeypatch, caplog):
    env = pg_outcome_env
    sdk = env.make_sdk("guards")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-guard-1")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        orig_is_intrans = opg._is_intrans

        # Proof 2: non-INTRANS status guard trips before SQL proof (even with [(1,)] double) -> 503
        monkeypatch.setattr(opg, "_is_intrans", lambda _c: False)
        with pytest.raises(opg.OutcomeSinkTxError) as exc_info:
            opg.execute_option_b_tx(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                normalized_payload=p, denial=None,
            )
        assert exc_info.value.status_code == 503
        monkeypatch.setattr(opg, "_is_intrans", orig_is_intrans)

        # Proof 3: healthy INTRANS tx where 3-table SQL proof fails (omitted/wrong payload) -> 503
        orig_proof = opg._PRE_COMMIT_PROOF_SQL
        monkeypatch.setattr(opg, "_PRE_COMMIT_PROOF_SQL", "SELECT 1 WHERE FALSE")
        for d in (None, _sample_denial()):
            with caplog.at_level("WARNING"), pytest.raises(opg.OutcomeSinkTxError) as exc_p3:
                opg.execute_option_b_tx(
                    sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                    canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                    normalized_payload=p, denial=d,
                )
            assert exc_p3.value.status_code == 503
        monkeypatch.setattr(opg, "_PRE_COMMIT_PROOF_SQL", orig_proof)
        # Denied rollback leaves absent cache-skipped marker absent & zero skipped warning!
        assert not sdk._has_skipped_cache_writes()
        assert not any("The record holds" in rec.message for rec in caplog.records)
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.outcome_sink_receipts "
                "WHERE org_id = %s AND graph_id = %s AND receipt_id = %s",
                (env.org_id, env.graph_id, p["receipt_id"]),
            )
            assert cur.fetchone() == (0,)

        # Absent durable Event log (missing durable attr defaults False) -> 503
        orig_log = sdk._get_event_log
        monkeypatch.setattr(sdk, "_get_event_log", lambda: SimpleNamespace())
        with pytest.raises(opg.OutcomeSinkTxError) as exc_no_log:
            opg.execute_option_b_tx(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                normalized_payload=p, denial=None,
            )
        assert exc_no_log.value.status_code == 503
        monkeypatch.setattr(sdk, "_get_event_log", orig_log)

        # Missing table (42P01) -> 503 outcome_sink_unavailable
        with env.owner_conn.cursor() as cur:
            cur.execute("ALTER TABLE public.outcome_sink_receipts RENAME TO outcome_sink_receipts_tmp")
        try:
            with pytest.raises(opg.OutcomeSinkTxError) as exc_42p01:
                opg.preliminary_lookup_pg(
                    sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                    canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
                )
            assert exc_42p01.value.status_code == 503
        finally:
            with env.owner_conn.cursor() as cur:
                cur.execute("ALTER TABLE public.outcome_sink_receipts_tmp RENAME TO outcome_sink_receipts")

        # Reconciliation branches (matching UUID -> 201, mismatched equal -> 200, mismatched diff -> 409, absent -> 503)
        p_rec = _payload("rcpt-reconcile-1")
        ck_r, eid_r = osink.derive_outcome_identity(canon_gid, p_rec["receipt_id"], "24h")
        with pytest.raises(opg.OutcomeSinkTxError) as exc_abs:
            opg.reconcile_ambiguous_commit_pg(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck_r, expected_event_id=eid_r,
                normalized_payload=p_rec, this_attempt_id=uuid.uuid4(),
                expected_disclosure=None, post_commit_hooks=[],
            )
        assert exc_abs.value.status_code == 503

        match_id = uuid.uuid4()
        _seed_pg_receipt_row(
            env.owner_conn, env.org_id, env.graph_id, canon_gid, p_rec,
            commit_attempt_id=str(match_id),
        )
        rec_201 = opg.reconcile_ambiguous_commit_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_r, expected_event_id=eid_r,
            normalized_payload=p_rec, this_attempt_id=match_id,
            expected_disclosure=None, post_commit_hooks=[],
        )
        assert rec_201.http_status == 201 and rec_201.winning_commit is True and rec_201.reconciled is True

        rec_200 = opg.reconcile_ambiguous_commit_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_r, expected_event_id=eid_r,
            normalized_payload=p_rec, this_attempt_id=uuid.uuid4(),
            expected_disclosure=None, post_commit_hooks=[],
        )
        assert rec_200.http_status == 200 and rec_200.winning_commit is False

        with pytest.raises(opg.OutcomeSinkTxError) as exc_409:
            opg.reconcile_ambiguous_commit_pg(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck_r, expected_event_id=eid_r,
                normalized_payload=_payload("rcpt-reconcile-1", likes=888),
                this_attempt_id=uuid.uuid4(), expected_disclosure=None, post_commit_hooks=[],
            )
        assert exc_409.value.status_code == 409

        with pytest.raises(opg.OutcomeSinkTxError) as exc_500:
            opg.reconcile_ambiguous_commit_pg(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck_r, expected_event_id=eid_r,
                normalized_payload=_payload("rcpt-reconcile-1", likes=888),
                this_attempt_id=match_id, expected_disclosure=None, post_commit_hooks=[],
            )
        assert exc_500.value.status_code == 500
    finally:
        sdk.close()


def test_pg_outcome_stray_event_collision_and_projection_control(pg_outcome_env):
    env = pg_outcome_env
    # Direct projection-level positive control + insert-only collision refusal with SQL statement spy.
    eid_pos = osink.derive_outcome_identity(env.canon_gid, "proj-pos", "24h")[1]
    eid_col = osink.derive_outcome_identity(env.canon_gid, "proj-col", "24h")[1]
    src_url = "https://example.org/outcome-src"
    executed_sql: list[tuple[str, Any]] = []

    class _SpyCursor:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=None):
            executed_sql.append((str(sql), params))
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    class _SpyConn:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self, *args, **kwargs):
            return _SpyCursor(self._inner.cursor(*args, **kwargs))

        def __getattr__(self, name):
            return getattr(self._inner, name)

    conn = _connect_pinned(env.psycopg2, env.app_dsn)
    conn.autocommit = False
    spy = _SpyConn(conn)
    try:
        rp.replay(
            [{"type": "SourceCreated", "url": src_url, "kind": "web", "title": "Ref"}],
            conn, org_id=env.org_id, graph_id=env.graph_id, position=True, allocate=True,
        )
        conn.commit()
        # Positive control: insert-only with absent Event emits Event + references relations.
        executed_sql.clear()
        rp.replay(
            [{
                "type": "EventRecorded",
                "id": eid_pos,
                "eventId": eid_pos,
                "name": "Positive Outcome",
                "eventKind": "occurrence",
                "sourceUrl": src_url,
            }],
            spy,
            org_id=env.org_id,
            graph_id=env.graph_id,
            position=True,
            allocate=True,
            insert_only_event_key=(env.org_id, env.graph_id, eid_pos),
        )
        conn.commit()
        prologues = _rp_scope_prologue_sqls()
        assert any(
            "public.relation" in sql.lower() and "references" in repr(params).lower()
            for sql, params in executed_sql
            if sql not in prologues
        )
        # Ordinary writer DO UPDATE control still succeeds on existing Event.
        rp.replay(
            [{
                "type": "EventRecorded",
                "id": eid_col,
                "eventId": eid_col,
                "name": "Existing Event",
                "eventKind": "occurrence",
            }],
            conn, org_id=env.org_id, graph_id=env.graph_id, position=True, allocate=True,
        )
        conn.commit()
        rp.replay(
            [{
                "type": "EventRecorded",
                "id": eid_col,
                "eventId": eid_col,
                "name": "Updated Via DO UPDATE",
                "eventKind": "occurrence",
            }],
            conn, org_id=env.org_id, graph_id=env.graph_id, position=True, allocate=True,
        )
        conn.commit()
        # Collision via insert_only_event_key raises OutcomeSinkCollisionError before relations!
        executed_sql.clear()
        with pytest.raises(rp.OutcomeSinkCollisionError):
            rp.replay(
                [{
                    "type": "EventRecorded",
                    "id": eid_col,
                    "eventId": eid_col,
                    "name": "Competing Outcome",
                    "eventKind": "occurrence",
                    "sourceUrl": src_url,
                }],
                spy,
                org_id=env.org_id,
                graph_id=env.graph_id,
                position=True,
                allocate=True,
                insert_only_event_key=(env.org_id, env.graph_id, eid_col),
            )
        non_prologue_sql = [
            (sql, params) for sql, params in executed_sql
            if sql not in prologues
        ]
        assert any(
            "public.event" in sql.lower() for sql, _ in non_prologue_sql
        ), f"expected EventRecorded SQL before collision, got {non_prologue_sql!r}"
        assert not any(
            "relation" in sql.lower()
            or "references" in repr(params).lower()
            or "has_kind" in repr(params).lower()
            for sql, params in non_prologue_sql
        )
        conn.rollback()
    finally:
        conn.close()

    # End-to-end hosted Option B-tx collision -> sanitized 500 + zero retained receipt row!
    sdk = env.make_sdk("stray-tx")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-stray-e2e")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        seed_conn = _connect_pinned(env.psycopg2, env.app_dsn)
        try:
            seed_conn.autocommit = False
            rp.replay(
                [{
                    "type": "EventRecorded",
                    "id": eid,
                    "eventId": eid,
                    "name": "Stray Competing Event",
                    "eventKind": "occurrence",
                }],
                seed_conn, org_id=env.org_id, graph_id=env.graph_id, position=True, allocate=True,
            )
            seed_conn.commit()
        finally:
            seed_conn.close()

        with pytest.raises(opg.OutcomeSinkTxError) as exc_col:
            opg.execute_option_b_tx(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
                normalized_payload=p, denial=None,
            )
        assert exc_col.value.status_code == 500
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM public.outcome_sink_receipts "
                "WHERE org_id = %s AND graph_id = %s AND receipt_id = %s",
                (env.org_id, env.graph_id, p["receipt_id"]),
            )
            assert cur.fetchone() == (0,)
    finally:
        sdk.close()


def test_pg_outcome_cqrs_projection_independence_and_reconciled_fold(
    pg_outcome_env, monkeypatch, caplog,
):
    from tortoise.sdk import _live_write_scope

    env = pg_outcome_env
    sdk = env.make_sdk("cqrs")
    try:
        caplog.set_level(logging.WARNING)
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-cqrs-1")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        res = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
            normalized_payload=p, denial=None,
        )
        assert res.http_status == 201

        # Seed a stale disconnected skos:Event:<id> :Meta pin before ordinary fold;
        # step 3 must clear it cleanly when "_skos_kind_auto" is not False.
        with _live_write_scope("create_entity"):
            sdk._get_proj().g.query(
                "CREATE (:Meta {key: $k, kind: 'stale-explicit'})",
                params={"k": f"skos:Event:{eid}"},
            )
        opg.finalize_outcome_winning_commit(sdk, res, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        pins_after = sdk._get_proj().g.query(
            "MATCH (p:Meta {key: $k}) RETURN p",
            params={"k": f"skos:Event:{eid}"},
        ).result_set
        assert pins_after == []

        # Competing DELETE before deferred fold -> zero :Event resurrection!
        p_del = _payload("rcpt-cqrs-del")
        ck_d, eid_d = osink.derive_outcome_identity(canon_gid, p_del["receipt_id"], "24h")
        res_d = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_d, expected_event_id=eid_d,
            normalized_payload=p_del, denial=None,
        )
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (env.org_id, env.graph_id, eid_d),
            )
        opg.finalize_outcome_winning_commit(sdk, res_d, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        del_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e", params={"eid": eid_d},
        ).result_set
        assert del_rows == []

        # Competing UPDATE before deferred fold -> newer authoritative public.event props win!
        p_upd = _payload("rcpt-cqrs-upd")
        ck_u, eid_u = osink.derive_outcome_identity(canon_gid, p_upd["receipt_id"], "24h")
        res_u = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_u, expected_event_id=eid_u,
            normalized_payload=p_upd, denial=None,
        )
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "UPDATE public.event SET name = 'Authoritative Updated' "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (env.org_id, env.graph_id, eid_u),
            )
        opg.finalize_outcome_winning_commit(sdk, res_u, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        upd_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e.name", params={"eid": eid_u},
        ).result_set
        assert upd_rows and upd_rows[0][0] == "Authoritative Updated"

        # Mid-fold racing DELETE between pg_pre and pg_post removes :Event + :Meta when props match.
        orig_read_row = opg._read_authoritative_event_row
        p_race_del = _payload("rcpt-cqrs-race-del")
        ck_rd, eid_rd = osink.derive_outcome_identity(canon_gid, p_race_del["receipt_id"], "24h")
        res_rd = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_rd, expected_event_id=eid_rd,
            normalized_payload=p_race_del, denial=None,
        )
        read_calls = {"n": 0}

        def _read_then_delete(s, org_id, graph_id, event_id):
            row = orig_read_row(s, org_id, graph_id, event_id)
            if event_id == eid_rd:
                read_calls["n"] += 1
                if read_calls["n"] == 2:
                    with env.owner_conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (env.org_id, env.graph_id, eid_rd),
                        )
                    return None
            return row

        monkeypatch.setattr(opg, "_read_authoritative_event_row", _read_then_delete)
        opg.finalize_outcome_winning_commit(sdk, res_rd, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        assert read_calls["n"] == 2
        assert sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e", params={"eid": eid_rd},
        ).result_set == []

        # Mid-fold concurrent FalkorDB overwrite prevents guarded corrective DELETE from clobbering it.
        p_race_guard = _payload("rcpt-cqrs-race-guard")
        ck_rg, eid_rg = osink.derive_outcome_identity(canon_gid, p_race_guard["receipt_id"], "24h")
        res_rg = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_rg, expected_event_id=eid_rg,
            normalized_payload=p_race_guard, denial=None,
        )
        guard_calls = {"n": 0}

        def _read_then_mutate_cache(s, org_id, graph_id, event_id):
            row = orig_read_row(s, org_id, graph_id, event_id)
            if event_id == eid_rg:
                guard_calls["n"] += 1
                if guard_calls["n"] == 2:
                    sdk._get_proj().g.query(
                        "MATCH (e:Event {id: $eid}) SET e.name = 'Newer Concurrent Write'",
                        params={"eid": eid_rg},
                    )
                    return None
            return row

        monkeypatch.setattr(opg, "_read_authoritative_event_row", _read_then_mutate_cache)
        opg.finalize_outcome_winning_commit(sdk, res_rg, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        monkeypatch.setattr(opg, "_read_authoritative_event_row", orig_read_row)
        guarded_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e.name", params={"eid": eid_rg},
        ).result_set
        assert guarded_rows and guarded_rows[0][0] == "Newer Concurrent Write"

        # Mid-fold racing UPDATE between pg_pre and pg_post applies authoritative name when props match.
        p_race_upd = _payload("rcpt-cqrs-race-upd")
        ck_ru, eid_ru = osink.derive_outcome_identity(canon_gid, p_race_upd["receipt_id"], "24h")
        res_ru = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_ru, expected_event_id=eid_ru,
            normalized_payload=p_race_upd, denial=None,
        )
        ru_calls = {"n": 0}

        def _read_then_update(s, org_id, graph_id, event_id):
            if event_id == eid_ru:
                ru_calls["n"] += 1
                if ru_calls["n"] == 2:
                    with env.owner_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE public.event SET name = 'Mid-Fold Authoritative' "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (env.org_id, env.graph_id, eid_ru),
                        )
            return orig_read_row(s, org_id, graph_id, event_id)

        monkeypatch.setattr(opg, "_read_authoritative_event_row", _read_then_update)
        opg.finalize_outcome_winning_commit(sdk, res_ru, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        ru_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e.name", params={"eid": eid_ru},
        ).result_set
        assert ru_calls["n"] == 2 and ru_rows and ru_rows[0][0] == "Mid-Fold Authoritative"

        # Mid-fold concurrent FalkorDB overwrite refuses the guarded corrective UPDATE.
        p_race_upd_g = _payload("rcpt-cqrs-race-upd-guard")
        ck_rug, eid_rug = osink.derive_outcome_identity(canon_gid, p_race_upd_g["receipt_id"], "24h")
        res_rug = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_rug, expected_event_id=eid_rug,
            normalized_payload=p_race_upd_g, denial=None,
        )
        rug_calls = {"n": 0}

        def _read_then_update_and_mutate_cache(s, org_id, graph_id, event_id):
            if event_id == eid_rug:
                rug_calls["n"] += 1
                if rug_calls["n"] == 2:
                    with env.owner_conn.cursor() as cur:
                        cur.execute(
                            "UPDATE public.event SET name = 'Stale Mid-Fold Update' "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                            (env.org_id, env.graph_id, eid_rug),
                        )
                    with _live_write_scope("create_entity"):
                        sdk._get_proj().g.query(
                            "MATCH (e:Event {id: $eid}) SET e.name = 'Newer Update Cache Write'",
                            params={"eid": eid_rug},
                        )
            return orig_read_row(s, org_id, graph_id, event_id)

        monkeypatch.setattr(opg, "_read_authoritative_event_row", _read_then_update_and_mutate_cache)
        opg.finalize_outcome_winning_commit(sdk, res_rug, pg_org_id=env.org_id, pg_graph_id=env.graph_id)
        monkeypatch.setattr(opg, "_read_authoritative_event_row", orig_read_row)
        rug_rows = sdk._get_proj().g.query(
            "MATCH (e:Event {id: $eid}) RETURN e.name", params={"eid": eid_rug},
        ).result_set
        assert rug_calls["n"] == 2 and rug_rows and rug_rows[0][0] == "Newer Update Cache Write"

        # Zero #7369 parameter-degradation warnings anywhere in the deferred fold path.
        assert not any("#7369" in rec.getMessage() for rec in caplog.records)

        # Delete public.event + wipe FalkorDB :Event; 200/409 replay remains intact!
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (env.org_id, env.graph_id, eid),
            )
        sdk._get_proj().g.query("MATCH (e:Event {id: $eid}) DETACH DELETE e", params={"eid": eid})
        dup = opg.preliminary_lookup_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
        )
        assert dup is not None and dup.http_status == 200
        with pytest.raises(opg.OutcomeSinkTxError) as exc_conf:
            opg.preliminary_lookup_pg(
                sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                canonical_graph_id=canon_gid, canonical_key=ck,
                normalized_payload=_payload("rcpt-cqrs-1", likes=555),
            )
        assert exc_conf.value.status_code == 409
    finally:
        sdk.close()


def test_pg_outcome_locked_quota_recheck_and_denial_handoff(pg_outcome_env):
    env = pg_outcome_env
    sdk = env.make_sdk("denial")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        denial = _sample_denial()
        p_denied = _payload("rcpt-denied-1")
        ck_d, eid_d = osink.derive_outcome_identity(canon_gid, p_denied["receipt_id"], "24h")
        res = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_d, expected_event_id=eid_d,
            normalized_payload=p_denied, denial=denial,
        )
        assert res.http_status == 201
        assert res.deferred_applies == []
        assert res.validated_disclosure == ag.build_cache_fold_disclosure(denial)
        opg.finalize_outcome_winning_commit(sdk, res, pg_org_id=env.org_id, pg_graph_id=env.graph_id)

        # Fresh lookup rehydrates disclosure identically.
        dup = opg.preliminary_lookup_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_d, normalized_payload=p_denied,
        )
        assert dup is not None and dup.http_status == 200
        assert dup.body["cache_fold_denied"] is True
        assert dup.body["residency"] == "record-only"

        # Immediately following normal write (denial=None) folds cleanly into FalkorDB.
        p_norm = _payload("rcpt-norm-after-denied")
        ck_n, eid_n = osink.derive_outcome_identity(canon_gid, p_norm["receipt_id"], "24h")
        res_n = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_n, expected_event_id=eid_n,
            normalized_payload=p_norm, denial=None,
        )
        assert res_n.http_status == 201 and res_n.validated_disclosure is None
        assert len(res_n.deferred_applies) >= 1
        opg.finalize_outcome_winning_commit(sdk, res_n, pg_org_id=env.org_id, pg_graph_id=env.graph_id)

        # Locked quota recheck barrier: Variant 1 commits winner -> 200; Variant 2 rolls back -> None (402 path).
        p_q1 = _payload("rcpt-q-var1")
        ck_q1, eid_q1 = osink.derive_outcome_identity(canon_gid, p_q1["receipt_id"], "24h")
        t_hold = _connect_pinned(env.psycopg2, env.app_dsn)
        t_hold.autocommit = False
        q1_out: list[Any] = []
        try:
            with t_hold.cursor() as cur:
                rp.scope_connection(t_hold, env.org_id)
                opg._acquire_outcome_advisory_lock(cur, env.org_id, env.graph_id, eid_q1)

            def _run_q1():
                s = env.make_sdk("q1")
                try:
                    q1_out.append(
                        opg.locked_quota_recheck_pg(
                            s, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
                            canonical_graph_id=canon_gid, canonical_key=ck_q1,
                            expected_event_id=eid_q1, normalized_payload=p_q1,
                        )
                    )
                finally:
                    s.close()

            th = threading.Thread(target=_run_q1)
            th.start()
            time.sleep(0.15)
            assert th.is_alive()
            _seed_pg_receipt_row(env.owner_conn, env.org_id, env.graph_id, canon_gid, p_q1)
            t_hold.commit()
            th.join(timeout=5.0)
            assert q1_out[0] is not None and q1_out[0].http_status == 200
        finally:
            with contextlib.suppress(Exception):
                t_hold.close()

        # Variant 2: absent under lock returns None (caller re-raises original HTTPException(402)).
        p_q2 = _payload("rcpt-q-var2")
        ck_q2, eid_q2 = osink.derive_outcome_identity(canon_gid, p_q2["receipt_id"], "24h")
        assert opg.locked_quota_recheck_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck_q2,
            expected_event_id=eid_q2, normalized_payload=p_q2,
        ) is None
    finally:
        sdk.close()


def test_pg_outcome_graph_restore_and_cross_tenant_isolation(pg_outcome_env):
    env = pg_outcome_env
    other_org = f"org-other-{uuid.uuid4().hex[:8]}"
    other_graph = f"g-other-{uuid.uuid4().hex[:8]}"
    with env.owner_conn.cursor() as cur:
        _seed_org_and_graph(cur, other_org, other_graph)
        cur.execute(
            "INSERT INTO public.record_cursor (org_id, graph_id, mode, seq) "
            "VALUES (%s, %s, 'active', 0) ON CONFLICT (org_id, graph_id) "
            "DO UPDATE SET mode = 'active'",
            (other_org, other_graph),
        )
    sdk = env.make_sdk("restore")
    try:
        canon_gid = resolve_graph_scope(sdk)
        assert canon_gid
        p = _payload("rcpt-rest-1")
        ck, eid = osink.derive_outcome_identity(canon_gid, p["receipt_id"], "24h")
        res = opg.execute_option_b_tx(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, expected_event_id=eid,
            normalized_payload=p, denial=None,
        )
        assert res.http_status == 201

        # Cross-tenant lookup sees zero rows.
        foreign = opg.preliminary_lookup_pg(
            sdk, pg_org_id=other_org, pg_graph_id=other_graph,
            canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
        )
        assert foreign is None

        # Graph soft-delete -> restore preserves 200/409 behavior.
        with env.owner_conn.cursor() as cur:
            cur.execute(
                "UPDATE public.graphs SET status = 'deleted', deleted_at = %s "
                "WHERE org_id = %s AND id = %s",
                (datetime.now(UTC), env.org_id, env.graph_id),
            )
            cur.execute(
                "UPDATE public.graphs SET status = 'active', deleted_at = NULL "
                "WHERE org_id = %s AND id = %s",
                (env.org_id, env.graph_id),
            )
        dup = opg.preliminary_lookup_pg(
            sdk, pg_org_id=env.org_id, pg_graph_id=env.graph_id,
            canonical_graph_id=canon_gid, canonical_key=ck, normalized_payload=p,
        )
        assert dup is not None and dup.http_status == 200
    finally:
        sdk.close()


def _exempt_from_uri_redirect(monkeypatch) -> None:
    """Add this module's stem to TORTOISE_TEST_NO_REDIRECT (#18046).

    Epic #1647's docker-lane redirect rewrites an explicit ``graph_name``
    onto a session+path-hashed ``test_graph_<hex>`` name whenever
    ``TORTOISE_DB_URI`` is in the ambient env — which every CI shard and
    ``tools/test_lane.py`` export. The hosted public-``graph_id`` contract
    below is ABOUT the literal canonical namespace ``org_<org_id>_g_<hex>``
    binding a credential, so that rewrite makes the assertion a fiction.
    ``TORTOISE_TEST_NO_REDIRECT`` is the documented seam
    (``tests/test_org_graph_open_tripwire.py``); it is read at construction
    time, so this must run before any SDK is built.
    """
    stems = {s.strip() for s in
             os.environ.get("TORTOISE_TEST_NO_REDIRECT", "").split(",")
             if s.strip()}
    stems.add(Path(__file__).stem)
    monkeypatch.setenv("TORTOISE_TEST_NO_REDIRECT", ",".join(sorted(stems)))


def test_hosted_outcome_sink_public_graph_id_allow_and_fail_closed_deny(
    tmp_path, monkeypatch,
):
    import tortoise.supabase_control as supabase_control

    _exempt_from_uri_redirect(monkeypatch)

    org_id = "o1"
    pub_gid = "g_0123456789abcdef"
    canon_ns = f"org_{org_id}_{pub_gid}"
    stale_ns = f"org_{org_id}_g_stale"

    base = tmp_path / "hosted-osink"
    base.mkdir(parents=True, exist_ok=True)
    sdk = TortoiseSDK(
        str(base / "graph.db"),
        graph_name=canon_ns,
        event_log_path=str(base / "events.jsonl"),
    )
    stale_sdk = TortoiseSDK(
        str(base / "stale.db"),
        graph_name=stale_ns,
        event_log_path=str(base / "stale-events.jsonl"),
    )
    real_close = sdk.close
    real_stale_close = stale_sdk.close
    monkeypatch.setattr(sdk, "close", lambda: None)
    monkeypatch.setattr(stale_sdk, "close", lambda: None)
    monkeypatch.setattr(sdk, "_pg_record_scope", lambda: (org_id, pub_gid))
    monkeypatch.setattr(stale_sdk, "_pg_record_scope", lambda: (org_id, pub_gid))
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)

    tx_calls: list[dict[str, Any]] = []
    lookup_result: dict[str, Any] = {"value": None}

    async def _inline(fn, **_kw):
        return fn()

    async def _awaitable_none(*_a, **_kw):
        return None

    def _fake_lookup(*_a, **_kw):
        return lookup_result["value"]

    def _fake_tx(_sdk, **kwargs):
        tx_calls.append(dict(kwargs))
        ck = kwargs["canonical_key"]
        eid = kwargs["expected_event_id"]
        p = kwargs["normalized_payload"]
        return opg.OutcomeTxResult(
            status="accepted",
            http_status=201,
            body={
                "schema_version": osink.OUTCOME_SINK_SCHEMA_VERSION,
                "status": "accepted",
                "accepted": True,
                "duplicate": False,
                "idempotent": True,
                "graph_id": kwargs["canonical_graph_id"],
                "receipt_id": p["receipt_id"],
                "window": p["metrics_snapshot"]["window"],
                "key": ck,
                "event_id": eid,
            },
        )

    def _fake_sub(_ex, _fn, /, *_a, **_kw):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        fut.set_result(None)
        return fut

    bound_org = {
        "org_id": org_id,
        "graph_id": pub_gid,
        "graph_namespace": canon_ns,
        "tier": "pro",
        "scopes": ["graphs:write"],
        "legacy_full_access": True,
    }
    org_wide_org = {
        "org_id": org_id,
        "default_graph_id": pub_gid,
        "graph_namespace": canon_ns,
        "tier": "pro",
        "scopes": ["graphs:write"],
        "legacy_full_access": True,
    }
    current_org: dict[str, Any] = {"value": bound_org}
    current_sdk: dict[str, Any] = {"value": sdk}

    async def _fake_open(_org, **_kw):
        return current_sdk["value"]

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_open)
    monkeypatch.setattr(ha, "_read_offload", _inline)
    monkeypatch.setattr(ha, "_write_offload", _inline)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _awaitable_none)
    monkeypatch.setattr(opg, "preliminary_lookup_pg", _fake_lookup)
    monkeypatch.setattr(opg, "execute_option_b_tx", _fake_tx)
    monkeypatch.setattr(opg, "finalize_outcome_winning_commit", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "_submit_off_loop", _fake_sub)

    prev = dict(ha.app.dependency_overrides)
    ha.app.dependency_overrides[ha.get_current_org_gated] = lambda: current_org["value"]
    try:
        client = TestClient(ha.app)
        expected_ck, _ = osink.derive_outcome_identity(canon_ns, "rcpt-pub-1", "24h")

        # Graph-bound allow: 201 with canonical_graph_id preserved on wire and tx.
        sdk._record_tenant = (org_id, pub_gid)
        r_201 = client.post(
            ROUTE_PATH, params={"graph_id": pub_gid}, json=_payload("rcpt-pub-1"),
        )
        assert r_201.status_code == 201
        assert r_201.json()["graph_id"] == canon_ns
        assert tx_calls[-1]["canonical_graph_id"] == canon_ns
        assert tx_calls[-1]["canonical_key"] == expected_ck

        # Replay: 200 preserving canonical_graph_id.
        lookup_result["value"] = opg.OutcomeTxResult(
            status="duplicate",
            http_status=200,
            body={**r_201.json(), "status": "duplicate", "accepted": False, "duplicate": True},
        )
        r_200 = client.post(
            ROUTE_PATH, params={"graph_id": pub_gid}, json=_payload("rcpt-pub-1"),
        )
        assert r_200.status_code == 200
        assert r_200.json()["graph_id"] == canon_ns
        lookup_result["value"] = None

        # Org-wide promoted default credential allow: 201 preserving canonical_graph_id.
        current_org["value"] = org_wide_org
        r_ow = client.post(
            ROUTE_PATH, params={"graph_id": pub_gid}, json=_payload("rcpt-pub-ow"),
        )
        assert r_ow.status_code == 201
        assert r_ow.json()["graph_id"] == canon_ns
        assert tx_calls[-1]["canonical_graph_id"] == canon_ns

        # Isolated deny matrix (assert exact outcome_sink_scope_refused envelope & zero org_ leak).
        current_org["value"] = bound_org
        sdk._record_tenant = (org_id, pub_gid)
        for label, setup_fn, qgid in (
            ("foreign", lambda: None, "g_foreign_9999"),
            (
                "stale_ns",
                lambda: (
                    setattr(stale_sdk, "_record_tenant", (org_id, pub_gid)),
                    current_sdk.__setitem__("value", stale_sdk),
                ),
                pub_gid,
            ),
            (
                "unbound_tenant",
                lambda: (
                    current_sdk.__setitem__("value", sdk),
                    setattr(sdk, "_record_tenant", None),
                ),
                pub_gid,
            ),
            (
                "mismatched_tenant",
                lambda: (
                    current_sdk.__setitem__("value", sdk),
                    setattr(sdk, "_record_tenant", ("o2", "g_other")),
                ),
                pub_gid,
            ),
        ):
            setup_fn()
            r_deny = client.post(
                ROUTE_PATH, params={"graph_id": qgid}, json=_payload(f"rcpt-deny-{label}"),
            )
            assert r_deny.status_code == 403, f"expected 403 for {label}, got {r_deny.status_code}"
            detail = r_deny.json()["detail"]
            assert detail["code"] == "outcome_sink_scope_refused"
            assert detail["field"] == "graph_id"
            assert detail["error"] == "Graph scope does not match the authorized graph."
            assert "org_o1" not in r_deny.text
    finally:
        ha.app.dependency_overrides.clear()
        ha.app.dependency_overrides.update(prev)
        real_close()
        real_stale_close()
