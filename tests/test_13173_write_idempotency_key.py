"""#13173 Step 2 — optional write-surface idempotency keys.

Owner-approved 2026-12-16 (`#13173#issuecomment-7775963781`), additive on:
``tortoise_create_point``, ``tortoise_link_entities`` and REST
``POST /v1/points`` (body field or ``X-Idempotency-Key`` header).

Contract pinned here:
* a replay carrying the same key returns the original id/result and mints no
  second Point / Operator (even with ``dedup=False`` or on the operator arm,
  which has no dedup of its own);
* concurrent overlapping keyed writes produce ONE node/operator, never two;
* unkeyed calls preserve 100% of the previous behaviour (distinct unkeyed
  operators are never folded together);
* the REST door honours both the body field and the header;
* ``_write_retry_safety`` marks a keyed write retry-safe only when an explicit
  key is supplied to a handler that accepts one.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from unittest import mock

import pytest

from tortoise import mcp_server as mcp
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.sdk import TortoiseSDK
from tortoise.write_idempotency import (
    IdempotencyInFlight,
    execute_idempotent,
    fingerprint_for_write,
    open_store,
)

_EMBED_PATCH = "tortoise.embeddings.compute_embedding"
_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text) % 97)] + [0.25] * (_DIM - 1)


def _point_count(sdk: TortoiseSDK) -> int:
    return int(sdk.graph_overview(section="structure")["total"])


def _operator_count(sdk: TortoiseSDK) -> int:
    return int(sdk.graph_overview(section="structure")["operators"])


@pytest.fixture
def mcp_sdk(tmp_path, monkeypatch):
    """Real embedded SDK behind the MCP handlers, isolated ledger + stdio mode."""
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    token = mcp._transport_mode.set("stdio")
    try:
        with mock.patch(_EMBED_PATCH, _embed):
            sdk = TortoiseSDK(str(tmp_path / "graph.db"))
            monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
            monkeypatch.setattr(
                mcp, "_maybe_onboarding_auto_complete", lambda **kw: None)
            try:
                yield sdk
            finally:
                sdk.close()
    finally:
        mcp._transport_mode.reset(token)


# ── (a) create_point replay ──────────────────────────────────────────────

def test_mcp_create_point_replay_with_same_key_returns_one_point(mcp_sdk):
    sdk = mcp_sdk
    r1 = mcp.tortoise_create_point(
        "statement", "idempotent point", dedup=False, idempotency_key="k-create")
    r2 = mcp.tortoise_create_point(
        "statement", "idempotent point", dedup=False, idempotency_key="k-create")
    assert "error" not in r1, r1
    assert "error" not in r2, r2
    assert r1["id"] == r2["id"], "a keyed replay returned a different Point id"
    assert _point_count(sdk) == 1, "a keyed replay minted a duplicate Point"


# ── (b) link_entities(operator=True) replay ──────────────────────────────

def test_mcp_link_entities_operator_replay_returns_one_operator(mcp_sdk):
    sdk = mcp_sdk
    a = mcp.tortoise_create_point("statement", "premise A")
    b = mcp.tortoise_create_point("statement", "premise B")
    assert "error" not in a and "error" not in b, (a, b)

    r1 = mcp.tortoise_link_entities(
        "IMPL", a["id"], b["id"], operator=True, idempotency_key="k-op")
    r2 = mcp.tortoise_link_entities(
        "IMPL", a["id"], b["id"], operator=True, idempotency_key="k-op")
    assert "error" not in r1, r1
    assert "error" not in r2, r2
    assert r1.get("id") == r2.get("id"), "a keyed replay returned a different operator id"
    assert _operator_count(sdk) == 1, "a keyed replay stacked a duplicate operator"


# ── (c) concurrent overlapping keyed writes ──────────────────────────────

def test_concurrent_keyed_create_point_produces_one_node(mcp_sdk, monkeypatch):
    sdk = mcp_sdk
    original = sdk._create_point
    calls: list[int] = []

    def _slow(*args, **kwargs):
        calls.append(1)
        time.sleep(0.20)
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "_create_point", _slow)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker():
        token = mcp._transport_mode.set("stdio")
        try:
            barrier.wait()
            results.append(mcp.tortoise_create_point(
                "statement", "concurrent point", dedup=False,
                idempotency_key="k-concurrent"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            mcp._transport_mode.reset(token)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert not errors, errors
    assert len(results) == 2, results
    assert all("error" not in r for r in results), results
    assert len({r["id"] for r in results}) == 1, results
    assert len(calls) == 1, "both overlapping keyed writes reached the SDK"
    assert _point_count(sdk) == 1


def test_concurrent_keyed_operator_writes_produce_one_operator(mcp_sdk, monkeypatch):
    sdk = mcp_sdk
    a = mcp.tortoise_create_point("statement", "concurrent premise A")
    b = mcp.tortoise_create_point("statement", "concurrent premise B")
    original = sdk._create_operator
    calls: list[int] = []

    def _slow(*args, **kwargs):
        calls.append(1)
        time.sleep(0.20)
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "_create_operator", _slow)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []

    def _worker():
        token = mcp._transport_mode.set("stdio")
        try:
            barrier.wait()
            results.append(mcp.tortoise_link_entities(
                "IMPL", a["id"], [b["id"]], operator=True,
                idempotency_key="k-op-concurrent"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            mcp._transport_mode.reset(token)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert not errors, errors
    assert len(results) == 2, results
    assert all("error" not in r for r in results), results
    assert len({r.get("id") for r in results}) == 1, results
    assert len(calls) == 1, "both overlapping keyed operator writes reached the SDK"
    assert _operator_count(sdk) == 1


# ── (d) unkeyed calls preserve existing semantics ────────────────────────

def test_unkeyed_calls_preserve_existing_semantics(mcp_sdk):
    sdk = mcp_sdk
    p1 = mcp.tortoise_create_point(
        "statement", "unkeyed point", dedup=False)
    p2 = mcp.tortoise_create_point(
        "statement", "unkeyed point", dedup=False)
    assert p1["id"] != p2["id"], "unkeyed dedup=False calls unexpectedly folded"
    assert _point_count(sdk) == 2

    a = mcp.tortoise_create_point("statement", "unkeyed premise A")
    b = mcp.tortoise_create_point("statement", "unkeyed premise B")
    o1 = mcp.tortoise_link_entities(
        "IMPL", a["id"], b["id"], operator=True)
    o2 = mcp.tortoise_link_entities(
        "IMPL", a["id"], b["id"], operator=True)
    assert o1.get("id") != o2.get("id"), (
        "distinct unkeyed operators were folded together")
    assert _operator_count(sdk) == 2


# ── (e) REST POST /v1/points honors body field + header ──────────────────

@pytest.fixture
def hosted_env(tmp_path, monkeypatch):
    """Hosted API app over an isolated embedded graph + ledger."""
    import tortoise.hosted_api as ha

    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "hosted.db"))
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    monkeypatch.setenv("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    db_path = str(tmp_path / "hosted.db")
    original_init = ha.TortoiseSDK.__init__

    def _patched_init(self, db_path_arg=None, *, namespace=None,
                      graph_name=None, **kwargs):
        original_init(self, db_path, namespace=namespace, graph_name=graph_name)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    ha._FALLBACK_KEEPALIVE.clear()
    team = {
        "org_id": "team-001", "key_id": "test-key-001", "tier": "free",
        "graph_id": None, "scopes": [], "legacy_full_access": True,
        "delegation_depth": None, "created_by_key_id": None,
        "max_users": 1, "max_graphs": 1, "max_points": 10000,
        "max_api_keys": 2,
    }
    ha.app.dependency_overrides[ha.get_current_org] = lambda: dict(team)
    try:
        yield ha, db_path, team
    finally:
        ha.app.dependency_overrides.clear()
        ha._FALLBACK_KEEPALIVE.clear()


@pytest.fixture
def hosted_client(hosted_env):
    """Hosted API TestClient over an isolated embedded graph + ledger."""
    ha, db_path, _team = hosted_env
    from tests._verdict import verdict_client
    with verdict_client(ha.app) as tc:
        yield tc, db_path


def test_rest_create_point_honors_idempotency_key_and_header(hosted_client):
    client, _db_path = hosted_client

    # Body-field spelling.
    r1 = client.post("/v1/points", json={
        "content": "rest keyed point", "dedup": False,
        "idempotency_key": "rest-key-body"})
    r2 = client.post("/v1/points", json={
        "content": "rest keyed point", "dedup": False,
        "idempotency_key": "rest-key-body"})
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json()["id"] == r2.json()["id"]

    # Header spelling.
    r3 = client.post(
        "/v1/points",
        json={"content": "rest header point", "dedup": False},
        headers={"X-Idempotency-Key": "rest-key-header"})
    r4 = client.post(
        "/v1/points",
        json={"content": "rest header point", "dedup": False},
        headers={"X-Idempotency-Key": "rest-key-header"})
    assert r3.status_code == 200, r3.text
    assert r4.status_code == 200, r4.text
    assert r3.json()["id"] == r4.json()["id"]
    assert r1.json()["id"] != r3.json()["id"]

    # A whitespace-only body key must not shadow a valid header key.
    r5 = client.post(
        "/v1/points",
        json={"content": "rest ws key", "dedup": False,
              "idempotency_key": "   "},
        headers={"X-Idempotency-Key": "rest-ws-header"})
    r6 = client.post(
        "/v1/points",
        json={"content": "rest ws key", "dedup": False,
              "idempotency_key": "   "},
        headers={"X-Idempotency-Key": "rest-ws-header"})
    assert r5.status_code == 200, r5.text
    assert r6.status_code == 200, r6.text
    assert r5.json()["id"] == r6.json()["id"]

    import tortoise.hosted_api as ha
    sdk = ha._make_sdk(namespace="team-001")
    try:
        assert _point_count(sdk) == 3, "REST keyed replays minted extra Points"
    finally:
        sdk.close()


def test_hosted_rest_cancelled_keyed_write_settles_claim_and_replays(hosted_env, monkeypatch):
    """A cancelled HTTP coroutine must not strand the claim while the worker
    thread still commits the write; replay returns the original id."""
    import httpx

    ha, _db_path, _team = hosted_env
    original = ha.TortoiseSDK._create_point
    calls: list[int] = []

    def _slow(self, *args, **kwargs):
        calls.append(1)
        time.sleep(0.35)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "_create_point", _slow)

    async def _run():
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            task = asyncio.create_task(ac.post(
                "/v1/points",
                json={"content": "cancelled keyed point", "dedup": False,
                      "idempotency_key": "cancel-key"}))
            await asyncio.sleep(0.05)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
                await task
            # Let the worker thread finish the committed write + confirm.
            await asyncio.sleep(0.8)
            r1 = await ac.post(
                "/v1/points",
                json={"content": "cancelled keyed point", "dedup": False,
                      "idempotency_key": "cancel-key"})
            r2 = await ac.post(
                "/v1/points",
                json={"content": "cancelled keyed point", "dedup": False,
                      "idempotency_key": "cancel-key"})
            return r1, r2

    r1, r2 = asyncio.run(_run())
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r1.json()["id"] == r2.json()["id"]
    assert len(calls) == 1, "replay after cancellation re-ran the write"
    sdk = ha._make_sdk(namespace="team-001")
    try:
        assert _point_count(sdk) == 1
    finally:
        sdk.close()


def test_hosted_rest_about_edge_failure_keeps_key_bound_to_point(
        hosted_client, monkeypatch):
    """The Point is committed before the optional about edge; an edge failure
    must not release the claim and let a retry mint a second Point."""
    from tortoise.projection import FalkorProjection

    client, _db_path = hosted_client
    import tortoise.hosted_api as ha
    dream_calls: list[int] = []
    write_op_calls: list[int] = []
    monkeypatch.setattr(ha, "_enqueue_dream",
                        lambda *a, **k: dream_calls.append(1))
    monkeypatch.setattr(ha, "_record_write_op",
                        lambda *a, **k: write_op_calls.append(1))

    calls: list[int] = []

    def _flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("synthetic about-edge failure")
        return True

    monkeypatch.setattr(FalkorProjection, "create_about_edge", _flaky)
    r1 = client.post("/v1/points", json={
        "content": "edge failure point", "dedup": False,
        "about_object": "obj-missing", "idempotency_key": "edge-key"})
    assert r1.status_code == 500, r1.text
    r2 = client.post("/v1/points", json={
        "content": "edge failure point", "dedup": False,
        "about_object": "obj-missing", "idempotency_key": "edge-key"})
    assert r2.status_code == 200, r2.text
    r3 = client.post("/v1/points", json={
        "content": "edge failure point", "dedup": False,
        "about_object": "obj-missing", "idempotency_key": "edge-key"})
    assert r3.status_code == 200, r3.text
    assert r2.json()["id"] == r3.json()["id"]
    assert len(calls) == 2, (
        "the retry must finish the pending edge once, then replay without re-writing")
    assert len(dream_calls) == 1, (
        "once-only post-write bookkeeping did not run exactly once")
    assert len(write_op_calls) == 1

    sdk = ha._make_sdk(namespace="team-001")
    try:
        assert _point_count(sdk) == 1, "about-edge failure allowed a duplicate Point"
    finally:
        sdk.close()


def test_selfhost_rest_create_point_honors_idempotency_key(monkeypatch, tmp_path):
    import importlib

    from starlette.testclient import TestClient

    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "rest.db"))
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    monkeypatch.setenv("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    from tortoise import selfhost
    from tortoise import selfhost_api as _selfhost_api
    _selfhost_api._SELFHOST_KEEPALIVE.clear()
    importlib.reload(selfhost)
    with TestClient(selfhost.app) as tc:
        r1 = tc.post("/v1/points", json={
            "content": "selfhost keyed", "dedup": False,
            "idempotency_key": "sh-key"})
        r2 = tc.post("/v1/points", json={
            "content": "selfhost keyed", "dedup": False,
            "idempotency_key": "sh-key"})
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert r1.json()["id"] == r2.json()["id"]
        r3 = tc.post(
            "/v1/points",
            json={"content": "selfhost header", "dedup": False},
            headers={"X-Idempotency-Key": "sh-header"})
        r4 = tc.post(
            "/v1/points",
            json={"content": "selfhost header", "dedup": False},
            headers={"X-Idempotency-Key": "sh-header"})
        assert r3.status_code == 200, r3.text
        assert r4.status_code == 200, r4.text
        assert r3.json()["id"] == r4.json()["id"]
        assert r1.json()["id"] != r3.json()["id"]


def test_ledger_stores_fingerprint_not_raw_key_and_scopes_are_isolated(tmp_path):
    ledger = open_store(tmp_path / "idem")
    calls: list[str] = []

    def _write(label):
        calls.append(label)
        return {"id": label}

    key = "super-secret-client-key"
    r1 = execute_idempotent(
        org_id="org-1", graph_id="graph-1", operation="op-a",
        idempotency_key=key, write_fn=lambda: _write("a"), store=ledger)
    r2 = execute_idempotent(
        org_id="org-1", graph_id="graph-1", operation="op-a",
        idempotency_key=key, write_fn=lambda: _write("a2"), store=ledger)
    assert r1 == r2 == {"id": "a"}
    assert calls == ["a"]

    # Different graph / org / operation are distinct scopes.
    r3 = execute_idempotent(
        org_id="org-1", graph_id="graph-2", operation="op-a",
        idempotency_key=key, write_fn=lambda: _write("b"), store=ledger)
    r4 = execute_idempotent(
        org_id="org-2", graph_id="graph-1", operation="op-a",
        idempotency_key=key, write_fn=lambda: _write("c"), store=ledger)
    r5 = execute_idempotent(
        org_id="org-1", graph_id="graph-1", operation="op-b",
        idempotency_key=key, write_fn=lambda: _write("d"), store=ledger)
    assert [r3["id"], r4["id"], r5["id"]] == ["b", "c", "d"]
    assert calls == ["a", "b", "c", "d"]

    text = ledger.path.read_text(encoding="utf-8")
    assert key not in text, "raw idempotency_key leaked into the ledger"
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op-a",
        idempotency_key=key)
    assert fp in text
    assert (ledger.path.stat().st_mode & 0o777) == 0o600


def test_inflight_wait_bound_refuses_without_minting(tmp_path):
    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="in-flight-key")
    state, owner = ledger.acquire(fp)
    assert state == "acquired"
    with pytest.raises(IdempotencyInFlight):
        ledger.acquire(fp, wait_s=0.05)
    assert ledger.release(fp, owner) is True
    state, owner = ledger.acquire(fp, wait_s=0.05)
    assert state == "acquired"
    ledger.release(fp, owner)


def test_partial_record_completion_is_claimed_by_exactly_one_retry(tmp_path):
    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="partial-key")
    state, owner = ledger.acquire(fp)
    assert state == "acquired"
    ledger.mark_pending(
        fp, {"id": "p-1"}, {"about_object": "o-1"}, owner=owner)

    state, payload = ledger.acquire(fp)
    assert state == "acquired_pending"
    owner2, result, pending = payload
    assert result == {"id": "p-1"}
    assert pending == {"about_object": "o-1"}

    waited: dict = {}

    def _waiter():
        waited["state"], waited["payload"] = ledger.acquire(fp, wait_s=2.0)

    t = threading.Thread(target=_waiter)
    t.start()
    time.sleep(0.05)
    ledger.confirm(fp, {"id": "p-1"}, owner=owner2)
    t.join(3)
    assert waited["state"] == "resolved"
    assert waited["payload"] == {"id": "p-1"}


def test_expired_resolved_records_are_compacted_from_disk(tmp_path, monkeypatch):
    from tortoise import write_idempotency as wi

    ledger = open_store(tmp_path / "idem")
    key = "expiring-key"
    execute_idempotent(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key=key, write_fn=lambda: {"id": "p-old"},
        store=ledger)
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key=key)
    assert fp in ledger.path.read_text(encoding="utf-8")
    monkeypatch.setattr(wi, "WRITE_IDEMPOTENCY_TTL_S", 0.01)
    time.sleep(0.03)
    ok, stored = ledger.lookup_resolved(fp)
    assert ok is False and stored is None
    assert fp not in ledger.path.read_text(encoding="utf-8"), (
        "expired record stayed in the on-disk ledger after runtime pruning")


def test_stale_claim_owner_cannot_confirm_or_release_new_holder(tmp_path,
                                                             monkeypatch):
    from tortoise import write_idempotency as wi

    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="stale-key")
    state, old_owner = ledger.acquire(fp)
    assert state == "acquired"
    # Simulate the claim ageing past the stale window, then a second holder
    # reclaiming it and resolving.
    rec = ledger.get(fp)
    rec["claimed_at"] = time.time() - wi.WRITE_IDEMPOTENCY_STALE_CLAIM_S - 1
    ledger._records[fp] = rec
    state, new_owner = ledger.acquire(fp)
    assert state == "acquired"
    ledger.confirm(fp, {"id": "new-id"}, owner=new_owner)
    # The stale holder's late release/confirm must be refused and must not
    # erase or overwrite the live result.
    assert ledger.release(fp, old_owner) is False
    with pytest.raises(ValueError):
        ledger.confirm(fp, {"id": "old-id"}, owner=old_owner)
    ok, stored = ledger.lookup_resolved(fp)
    assert ok is True and stored == {"id": "new-id"}


def test_two_local_sdks_with_different_dbs_do_not_share_a_key(mcp_sdk,
                                                             tmp_path,
                                                             monkeypatch):
    sdk_a = mcp_sdk
    with mock.patch(_EMBED_PATCH, _embed):
        sdk_b = TortoiseSDK(str(tmp_path / "other.db"))
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk_a)
        r_a = mcp.tortoise_create_point(
            "statement", "same key different db", dedup=False,
            idempotency_key="shared-key")
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk_b)
        r_b = mcp.tortoise_create_point(
            "statement", "same key different db", dedup=False,
            idempotency_key="shared-key")
        assert "error" not in r_a and "error" not in r_b, (r_a, r_b)
        assert _point_count(sdk_a) == 1
        assert _point_count(sdk_b) == 1
    finally:
        sdk_b.close()


# ── (f) wait-bound retry safety for keyed writes ─────────────────────────

def test_write_retry_safety_marks_keyed_writes_safe_only_with_explicit_key():
    assert mcp._write_retry_safety(
        "tortoise_create_point",
        {"kind": "statement", "content": "x", "dedup": False,
         "idempotency_key": "k"},
    ) is True
    assert mcp._write_retry_safety(
        "tortoise_link_entities",
        {"relation": "IMPL", "from_id": "a", "operator": True,
         "idempotency_key": "k"},
    ) is True
    # Unkeyed non-converging calls stay unsafe.
    assert mcp._write_retry_safety(
        "tortoise_create_point",
        {"kind": "statement", "content": "x", "dedup": False},
    ) is False
    assert mcp._write_retry_safety(
        "tortoise_link_entities",
        {"relation": "IMPL", "from_id": "a", "operator": True},
    ) is False
    # A blank key is unkeyed.
    assert mcp._write_retry_safety(
        "tortoise_link_entities",
        {"relation": "IMPL", "from_id": "a", "idempotency_key": "   "},
    ) is False
