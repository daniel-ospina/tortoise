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
import pathlib
import threading
import time
from unittest import mock

import pytest

from tests.test_hosted_api import TEST_ORG_ID  # fixture side effects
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
        "org_id": TEST_ORG_ID, "key_id": "test-key-001", "tier": "free",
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
    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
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
    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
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
                        lambda *a, **k: dream_calls.append(list(a[1])))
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
    assert dream_calls[0], "pending-edge completion enqueued a dream with no dirty roots"
    assert r2.json()["id"] in dream_calls[0]
    assert len(write_op_calls) == 1

    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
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
        # An unkeyed request must not touch the ledger at all.
        r0 = tc.post("/v1/points", json={
            "content": "selfhost unkeyed", "dedup": False})
        assert r0.status_code == 200, r0.text
        assert not (tmp_path / "idem" / "write-idempotency.jsonl").exists()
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


def test_torn_ledger_tail_is_repaired_before_new_claim(tmp_path):
    import json

    ledger = open_store(tmp_path / "idem")
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    # Simulate a crash mid-write: a torn trailing line with no newline.
    ledger.path.write_text('{"fingerprint": "deadbeef", "state": "clai',
                           encoding="utf-8")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="torn-key")
    state, owner = ledger.acquire(fp)
    assert state == "acquired"
    lines = [line for line in ledger.path.read_text().splitlines()
             if line.strip()]
    records = [json.loads(line) for line in lines]
    assert any(r.get("fingerprint") == fp and r.get("state") == "claimed"
               for r in records), records
    ledger.confirm(fp, {"id": "ok"}, owner=owner)


def test_release_appends_tombstone_and_compacts_at_threshold(tmp_path,
                                                           monkeypatch):
    from tortoise import write_idempotency as wi

    monkeypatch.setattr(wi, "WRITE_IDEMPOTENCY_COMPACT_TOMBSTONES", 2)
    ledger = open_store(tmp_path / "idem")
    fps = []
    for i in range(2):
        fp = fingerprint_for_write(
            org_id="org-1", graph_id="graph-1", operation="op",
            idempotency_key=f"released-{i}")
        fps.append(fp)
        state, owner = ledger.acquire(fp)
        assert state == "acquired"
        assert ledger.release(fp, owner) is True
        if i == 0:
            text = ledger.path.read_text(encoding="utf-8")
            assert fp in text and '"released"' in text
    text = ledger.path.read_text(encoding="utf-8")
    assert all(fp not in text for fp in fps), (
        "threshold compaction did not remove released tombstones")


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


def test_stale_primary_claim_refuses_instead_of_minting_duplicate(tmp_path):
    from tortoise import write_idempotency as wi
    from tortoise.write_idempotency import IdempotencyAmbiguous

    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="stale-key")
    state, _old_owner = ledger.acquire(fp)
    assert state == "acquired"
    # Simulate the process dying after a possibly-committed primary write.
    rec = ledger.get(fp)
    rec["claimed_at"] = time.time() - wi.WRITE_IDEMPOTENCY_STALE_CLAIM_S - 1
    ledger._records[fp] = rec
    with pytest.raises(IdempotencyAmbiguous):
        ledger.acquire(fp)


def test_stale_completion_claim_is_reclaimed_safely(tmp_path):
    from tortoise import write_idempotency as wi

    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="stale-complete-key")
    state, owner = ledger.acquire(fp)
    assert state == "acquired"
    ledger.mark_pending(fp, {"id": "p-1"}, {"about_object": "o-1"},
                        owner=owner)
    state, payload = ledger.acquire(fp)
    assert state == "acquired_pending"
    _owner2, _res, _pend = payload
    # A stale COMPLETION claim (primary result already stored) is auto-resumed.
    rec = ledger.get(fp)
    rec["claimed_at"] = time.time() - wi.WRITE_IDEMPOTENCY_STALE_CLAIM_S - 1
    ledger._records[fp] = rec
    state, payload = ledger.acquire(fp)
    assert state == "acquired_pending"
    owner3, result, pending = payload
    assert result == {"id": "p-1"} and pending == {"about_object": "o-1"}
    ledger.confirm(fp, {"id": "p-1"}, owner=owner3)
    ok, stored = ledger.lookup_resolved(fp)
    assert ok is True and stored == {"id": "p-1"}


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


def test_unkeyed_rest_request_does_not_touch_ledger(hosted_client, tmp_path):
    client, _db_path = hosted_client
    r = client.post("/v1/points", json={
        "content": "unkeyed ledger check", "dedup": False})
    assert r.status_code == 200, r.text
    assert not (tmp_path / "idem" / "write-idempotency.jsonl").exists()


def test_oversized_idempotency_key_is_refused_by_rest(hosted_client):
    client, _db_path = hosted_client
    r = client.post("/v1/points", json={
        "content": "too long", "idempotency_key": "k" * 256})
    assert r.status_code == 422, r.text


def test_oversized_idempotency_key_is_refused_by_mcp(mcp_sdk):
    res = mcp.tortoise_create_point(
        "statement", "too long", idempotency_key="k" * 256)
    assert "error" in res, res


def test_mcp_scalar_link_entities_keyed_replay(mcp_sdk, monkeypatch):
    sdk = mcp_sdk
    a = mcp.tortoise_create_point("statement", "scalar premise A")
    b = mcp.tortoise_create_point("statement", "scalar premise B")
    original = sdk.link_entities
    calls: list[int] = []

    def _spy(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "link_entities", _spy)
    r1 = mcp.tortoise_link_entities(
        "related", a["id"], b["id"], idempotency_key="k-scalar")
    r2 = mcp.tortoise_link_entities(
        "related", a["id"], b["id"], idempotency_key="k-scalar")
    assert "error" not in r1, r1
    assert "error" not in r2, r2
    assert r1 == r2
    assert len(calls) == 1


def test_mcp_link_entities_key_is_scoped_to_its_arm(mcp_sdk, monkeypatch):
    """An operator-arm key reused on the scalar arm must not replay the
    operator's result (the arms are different operations)."""
    sdk = mcp_sdk
    a = mcp.tortoise_create_point("statement", "arm premise A")
    b = mcp.tortoise_create_point("statement", "arm premise B")
    op = mcp.tortoise_link_entities(
        "IMPL", a["id"], b["id"], operator=True, idempotency_key="k-arm")
    assert "error" not in op, op
    original = sdk.link_entities
    calls: list[int] = []

    def _spy(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "link_entities", _spy)
    edge = mcp.tortoise_link_entities(
        "related", a["id"], b["id"], idempotency_key="k-arm")
    assert "error" not in edge, edge
    assert len(calls) == 1, (
        "an operator-arm idempotency key replayed the operator result on the "
        "scalar arm instead of executing the scalar write")


def test_mcp_inflight_conflict_uses_retryable_code(mcp_sdk, tmp_path,
                                                  monkeypatch):
    from tortoise import write_idempotency as wi
    from tortoise.write_idempotency import graph_identity_for_sdk

    sdk = mcp_sdk
    ledger = open_store(tmp_path / "idem")
    fp = fingerprint_for_write(
        org_id="base", graph_id=graph_identity_for_sdk(sdk),
        operation="mcp.tortoise_create_point",
        idempotency_key="busy-key")
    state, owner = ledger.acquire(fp)
    assert state == "acquired"
    monkeypatch.setattr(wi, "WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S", 0.05)
    try:
        res = mcp.tortoise_create_point(
            "statement", "busy point", idempotency_key="busy-key")
        assert res.get("code") == mcp.ERR_IDEMPOTENCY_IN_FLIGHT, res
        assert res.get("retryable") is True
    finally:
        ledger.release(fp, owner)


def test_pending_edge_completion_bypasses_quota_gate(hosted_client,
                                                     monkeypatch):
    from fastapi import HTTPException

    from tortoise.projection import FalkorProjection

    client, _db_path = hosted_client
    import tortoise.hosted_api as ha
    quota_calls: list[int] = []
    original_check = ha._check_org_limit_off_loop

    async def _quota(org, resource, **kwargs):
        quota_calls.append(1)
        if len(quota_calls) > 1:
            raise HTTPException(status_code=402, detail="at quota")
        return await original_check(org, resource, **kwargs)

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _quota)
    edge_calls: list[int] = []

    def _flaky_edge(self, *args, **kwargs):
        edge_calls.append(1)
        if len(edge_calls) == 1:
            raise RuntimeError("synthetic edge failure")
        return True

    monkeypatch.setattr(FalkorProjection, "create_about_edge", _flaky_edge)
    r1 = client.post("/v1/points", json={
        "content": "quota pending point", "dedup": False,
        "about_object": "obj-missing", "idempotency_key": "quota-key"})
    assert r1.status_code == 500, r1.text
    r2 = client.post("/v1/points", json={
        "content": "quota pending point", "dedup": False,
        "about_object": "obj-missing", "idempotency_key": "quota-key"})
    assert r2.status_code == 200, r2.text
    assert len(quota_calls) == 1, (
        "a pending-edge completion retry re-ran the quota gate")
    assert len(edge_calls) == 2


def test_cross_process_restart_replay_reads_disk_ledger(tmp_path):
    import json
    import os
    import subprocess
    import sys

    base = tmp_path / "idem"
    marker = tmp_path / "second-process-wrote"
    ledger = open_store(base)
    first = execute_idempotent(
        org_id="org-1", graph_id="graph-1", operation="op",
        idempotency_key="restart-key",
        write_fn=lambda: {"id": "first-result"}, store=ledger)
    assert first == {"id": "first-result"}

    code = f"""import json
from tortoise.write_idempotency import execute_idempotent, open_store
marker = {str(marker)!r}
ledger = open_store()

def write():
    open(marker, 'w').write('1')
    return {{'id': 'second-result'}}

r = execute_idempotent(org_id='org-1', graph_id='graph-1',
                       operation='op', idempotency_key='restart-key',
                       write_fn=write, store=ledger)
print(json.dumps(r))
"""
    env = dict(os.environ)
    env.pop("TORTOISE_API_KEY", None)
    env.pop("TORTOISE_MCP_API_KEY", None)
    env["TORTOISE_WRITE_IDEMPOTENCY_DIR"] = str(base)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(pathlib.Path(__file__).resolve().parent.parent),
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"id": "first-result"}
    assert not marker.exists(), "a restart process re-ran a resolved keyed write"


def test_hosted_rest_504_wait_bound_refusal_then_keyed_replay(
        hosted_env, monkeypatch):
    """The named acceptance scenario: a 504 wait-bound refusal on a keyed
    write, then replay with the same key, yields the original id and one Point."""
    from fastapi.testclient import TestClient

    ha, _db_path, _team = hosted_env
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.25)
    original = ha.TortoiseSDK._create_point
    calls: list[int] = []

    def _slow(self, *args, **kwargs):
        calls.append(1)
        time.sleep(0.7)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "_create_point", _slow)
    payload = {"content": "504 keyed point", "dedup": False,
               "idempotency_key": "key-504"}
    # Plain TestClient (not verdict_client): the 504 IS the property under test.
    with TestClient(ha.app) as client:
        r1 = client.post("/v1/points", json=payload)
        assert r1.status_code == 504, r1.text
        time.sleep(0.9)  # let the abandoned worker finish + confirm
        # The abandoned dispatch committed while the caller held the 504.
        assert len(calls) == 1
        monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 10.0)
        r2 = client.post("/v1/points", json=payload)
        assert r2.status_code == 200, r2.text
        r3 = client.post("/v1/points", json=payload)
        assert r3.status_code == 200, r3.text
        assert r2.json()["id"] == r3.json()["id"]
        assert len(calls) == 1, "replay after 504 re-ran the write"
    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
    try:
        assert _point_count(sdk) == 1, "504 replay minted a duplicate Point"
    finally:
        sdk.close()


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat create_point surface")
def test_mcp_504_wait_bound_refusal_then_keyed_replay(
        mcp_sdk, monkeypatch):
    """MCP seam: a -32009 wait-bound refusal on a keyed create_point, then
    replay with the same key, yields the original id and one Point."""
    sdk = mcp_sdk
    monkeypatch.setattr(mcp._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    original = sdk._create_point

    def _slow(*args, **kwargs):
        time.sleep(0.35)
        return original(*args, **kwargs)

    monkeypatch.setattr(sdk, "_create_point", _slow)

    async def _dispatch(name, arguments, *, version, run_middleware):
        return await asyncio.to_thread(
            mcp.tortoise_create_point, **arguments)

    monkeypatch.setattr(mcp, "_original_call_tool", _dispatch)
    outcome_fps: list[str] = []

    def _capture_outcome(*args, **kwargs):
        outcome_fps.append(kwargs.get("idempotency_fingerprint", ""))

    monkeypatch.setattr(
        mcp, "_emit_mcp_wait_bound_outcome_off_loop", _capture_outcome)
    monkeypatch.setattr(
        mcp, "_emit_mcp_wait_bound_breach_off_loop", _capture_outcome)
    args = {"kind": "statement", "content": "mcp 504 keyed",
            "dedup": False, "idempotency_key": "mcp-key-504"}

    async def _run():
        refusal = await mcp._await_under_mcp_wait_bound(
            "tortoise_create_point", dict(args), version=None)
        assert refusal.is_error is True
        data = refusal.structured_content["error"]["data"]
        assert data["committed"] == "unknown"
        assert data["retry_safe"] is True
        await asyncio.sleep(0.5)
        return mcp.tortoise_create_point(**args)

    try:
        r1 = asyncio.run(_run())
        r2 = mcp.tortoise_create_point(**args)
        assert "error" not in r1, r1
        assert "error" not in r2, r2
        assert r1["id"] == r2["id"]
        assert _point_count(sdk) == 1, "MCP 504 replay minted a duplicate Point"
        assert any(outcome_fps), (
            "MCP wait-bound telemetry fingerprint is empty for a tool-argument key")
        assert "mcp-key-504" not in repr(outcome_fps), (
            "raw idempotency_key leaked into telemetry")
    finally:
        mcp._pending_mcp_wait_bound.clear()


def test_quota_refused_keyed_write_releases_claim_and_is_retryable(
        hosted_client, monkeypatch):
    from fastapi import HTTPException

    client, _db_path = hosted_client
    import tortoise.hosted_api as ha
    calls: list[int] = []
    original = ha._check_org_limit_off_loop

    async def _quota(org, resource, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise HTTPException(status_code=402, detail="at quota")
        return await original(org, resource, **kwargs)

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _quota)
    payload = {"content": "quota keyed point", "dedup": False,
               "idempotency_key": "quota-refusal-key"}
    r1 = client.post("/v1/points", json=payload)
    assert r1.status_code == 402, r1.text
    r2 = client.post("/v1/points", json=payload)
    assert r2.status_code == 200, r2.text
    assert len(calls) == 2, "the quota-refused claim was not released for retry"
    sdk = ha._make_sdk(namespace=TEST_ORG_ID)
    try:
        assert _point_count(sdk) == 1
    finally:
        sdk.close()


@pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 retired shim absent")
def test_retired_create_point_shim_schema_exposes_idempotency_key():
    from tortoise import mcp_server as ms
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY

    assert any(e.name == "tortoise_create_point"
               for e in RETIRED_TOOL_REGISTRY)
    shim = ms._RETIRED_SHIMS["tortoise_create_point"]
    props = shim.parameters["properties"]
    assert "idempotency_key" in props, (
        "the served retired-shim schema for tortoise_create_point lost the key")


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
    # An invalid/oversized key is refused by the handler before any write, so
    # it must not be advertised retry-safe as a keyed write.
    assert mcp._write_retry_safety(
        "tortoise_create_point",
        {"kind": "statement", "content": "x", "dedup": False,
         "idempotency_key": "k" * 256},
    ) is False
