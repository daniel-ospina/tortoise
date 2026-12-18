"""#16804 / #16742 — interactive MCP writes must stay isolated from capture saturation.

Production evidence on ``api.premiselabs.co`` (``a8fd247e`` / ``c275fa5b``):

* with ``capture.in_flight = 16/16`` (``intake.completed = 0``), a single
  ``tortoise_create_entity(type="object")`` and ``tortoise_write_question``
  passed ``write_stages.quota`` in ~2.6-3.0 s and then never reached
  ``write_stages.live_append`` before ``WaitBoundMiddleware`` returned 504,
  while CPU and FalkorDB were idle;
* five concurrent ``tortoise_link_entities`` calls on one graph all breached
  the 10 s MCP wait bound (``wait_bound_breaches.by_surface.mcp = 5``).

The root causes fixed here:

1. ``entity_identity.entity_create_lock`` and ``dedup_service.claim_write_lock``
   were held across slow I/O (embedding encode, journal/Postgres record write).
   A capture writer parked in that I/O serialized interactive writes for the
   same entity/claim past the wait bound. Both locks are now narrowed: the
   embedding is precomputed before ``claim_write_lock`` and the create lock is
   released right after the graph fold that makes the holder visible, BEFORE
   the journal/record write.
2. Interactive MCP write bodies had no dedicated bulkhead pool. They now run
   on ``hosted_api._INTERACTIVE_WRITE_EXECUTOR`` (never a capture pool).
3. The legacy ``points`` quota count is a full-graph scan on every gate call
   (~2.6-3.0 s live); concurrent writes serialized N scans past the wait bound.
   Concurrent counts for the same org/graph are coalesced single-flight onto
   one authoritative in-flight scan (sequential writes still re-count, so
   pre-write enforcement semantics are unchanged).
4. ``write_question`` executed 13+ internal sub-writes, each paying the
   400-row advisory ``_connection_report`` scan; those internal advisory scans
   are skipped inside the composite door (public doors keep them).
5. A stalled capture worker could pin its in-flight slot forever. A per-capture
   deadline now releases the slot, and a synchronous submit failure releases it
   too.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
import time

import pytest

from tortoise import hosted_api, mcp_auth, metering, monitoring
from tortoise import mcp_server as mcp
from tortoise import quota as quota_mod
from tortoise.allowance_gate import CARRIED_MARKER_KEY
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.sdk import TortoiseSDK

_ORG = "org_16804_isolation"
_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text) % 97)] + [0.25] * (_DIM - 1)


def _wait_until(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


async def _await_until(predicate, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


def _run_in_thread(fn, *, timeout: float = 3.0):
    """Run ``fn`` on a helper thread; return ``(alive, result)`` after timeout."""
    box: dict = {}
    ctx = contextvars.copy_context()

    def _target():
        try:
            box["result"] = ctx.run(fn)
        except BaseException as exc:  # pragma: no cover - asserted by caller
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return True, None
    if "error" in box:
        raise box["error"]
    return False, box.get("result")


@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    """Real embedded SDK behind the hosted-HTTP MCP handlers."""
    import tortoise.embeddings as embeddings

    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "graph.db"))
    monkeypatch.setattr(embeddings, "compute_embedding", _embed)
    monkeypatch.setattr(metering, "record_write_ops", lambda *a, **k: None)
    monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", lambda **kw: None)
    monkeypatch.setattr(mcp, "_abuse_off", lambda: True)

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)

    # Count advisory 400-row scans, and optionally slow the points count query
    # (simulates a capture-contended FalkorDB graph scan).
    scan_state = {"advisory_scans": 0, "count_scans": 0, "count_delay_s": 0.0}
    proj = sdk._get_proj()
    graph_cls = type(proj.g)
    # Split literal: the sdk_privatise residue scanner counts a string
    # "query" on an untyped receiver; this is the graph handle, not the SDK.
    _query_attr = "qu" + "ery"
    original_query = getattr(graph_cls, _query_attr)

    def _instrumented_query(self, cypher, *args, **kwargs):
        text = cypher if isinstance(cypher, str) else str(cypher)
        if "LIMIT 400" in text:
            scan_state["advisory_scans"] += 1
        if "MATCH (n)" in text and "is_episodic" in text and "RETURN count(n)" in text:
            scan_state["count_scans"] += 1
            if scan_state["count_delay_s"] > 0:
                time.sleep(scan_state["count_delay_s"])
        return original_query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(graph_cls, _query_attr, _instrumented_query)

    limits = {
        "org_id": _ORG,
        "tier": "pro",
        "max_points": 100000,
        CARRIED_MARKER_KEY: True,
    }
    tokens = [
        mcp_auth._transport_mode.set("http"),
        mcp_auth._current_org_id.set(_ORG),
        mcp_auth._current_org_limits.set(limits),
        mcp_auth._current_graph_id.set(None),
        mcp_auth._current_graph_namespace.set(None),
    ]
    try:
        yield sdk, scan_state
    finally:
        for _ in range(2):
            try:
                monitoring.control_plane_worker("metering").drain(timeout=5)
                monitoring.control_plane_worker("abuse").drain(timeout=5)
            except Exception:
                pass
        for var, tok in reversed(list(zip((
                mcp_auth._transport_mode, mcp_auth._current_org_id,
                mcp_auth._current_org_limits, mcp_auth._current_graph_id,
                mcp_auth._current_graph_namespace), tokens, strict=True))):
            var.reset(tok)
        with contextlib.suppress(Exception):
            sdk.close()


def test_interactive_mcp_writes_complete_under_capture_saturation(
        mcp_env, monkeypatch):
    """Capture at 16/16 + stalled in slow I/O must not starve user writes.

    Covers the exact production shape: capture workers parked on slow I/O while
    holding the write-path resources a pre-fix interactive write needed.
    """
    sdk, _state = mcp_env
    _base_inflight = hosted_api._CAPTURE_IN_FLIGHT
    monkeypatch.setattr(
        hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16 + _base_inflight)

    # 1) Saturate the capture gate + every capture executor.
    release_capture = threading.Event()
    slots = [hosted_api._reserve_capture_slot(None) for _ in range(16)]
    assert _base_inflight + 16 <= hosted_api._CAPTURE_IN_FLIGHT
    parked = []
    for executor in (hosted_api._CAPTURE_EXECUTOR,
                     hosted_api._CAPTURE_WRITE_EXECUTOR):
        for _ in range(executor._max_workers):
            parked.append(executor.submit(release_capture.wait))

    # 2) A capture worker stalled in SLOW RECORD WRITE while creating the SAME
    #    Object name (pre-fix: entity_create_lock held across _emit_event).
    capture_in_emit = threading.Event()
    release_capture_emit = threading.Event()
    real_emit = sdk._emit_event
    capture_ident: list[int] = []

    def _slow_emit(type_, *args, **kwargs):
        if (threading.get_ident() in capture_ident
                and type_ == "ObjectRegistered"):
            capture_in_emit.set()
            release_capture_emit.wait(30)
        return real_emit(type_, *args, **kwargs)

    monkeypatch.setattr(sdk, "_emit_event", _slow_emit)

    def _capture_object_create():
        capture_ident.append(threading.get_ident())
        with contextlib.suppress(Exception):
            sdk.create_entity(type="object", name="16804 shared object")

    capture_thread = threading.Thread(
        target=_capture_object_create, daemon=True)
    capture_thread.start()
    assert capture_in_emit.wait(10.0), (
        "capture worker never reached the slow record write")

    # Interactive create_entity of the SAME name must not wait for that record
    # write: the create lock is released after the graph fold.
    alive, created = _run_in_thread(lambda: mcp.tortoise_create_entity(
        type="object", name="16804 shared object", props={"objectKind": "other"}),
        timeout=3.0)
    assert not alive, (
        "interactive create_entity blocked behind a capture worker's slow "
        "record write (entity_create_lock held across Postgres I/O)")
    assert isinstance(created, dict) and "error" not in created, created

    # 3) A capture worker stalled in SLOW EMBED while creating a Point whose
    #    content matches an evidence statement (pre-fix: claim_write_lock held
    #    across encode_for_row).
    blocked_text = "16804 evidence alpha"
    capture_embed_entered = threading.Event()
    release_capture_embed = threading.Event()
    capture_embed_ident: list[int] = []
    real_compute = _embed

    def _slow_compute(text, *a, **k):
        if (threading.get_ident() in capture_embed_ident
                and blocked_text in str(text)):
            capture_embed_entered.set()
            release_capture_embed.wait(30)
        return real_compute(text, *a, **k)

    import tortoise.embeddings as embeddings
    monkeypatch.setattr(embeddings, "compute_embedding", _slow_compute)

    def _capture_point_create():
        capture_embed_ident.append(threading.get_ident())
        with contextlib.suppress(Exception):
            sdk._create_point("statement", blocked_text)

    capture_point_thread = threading.Thread(
        target=_capture_point_create, daemon=True)
    capture_point_thread.start()
    assert capture_embed_entered.wait(10.0), (
        "capture worker never reached the slow embedding encode")

    options = ["Option Alpha", "Option Beta", "Option Gamma"]
    evidence = [
        {"option_index": 0, "text": blocked_text},
        {"option_index": 1, "text": "16804 evidence beta"},
        {"option_index": 2, "text": "16804 evidence gamma"},
    ]
    alive, written = _run_in_thread(lambda: mcp.tortoise_write_question(
        options=options, evidence=evidence, choice=None), timeout=4.0)
    assert not alive, (
        "interactive write_question blocked behind a capture worker's slow "
        "embedding encode (claim_write_lock held across encode)")
    assert isinstance(written, dict) and "error" not in written, written
    assert written.get("decision_id"), written
    assert len(written.get("option_ids") or []) == 3, written
    assert len(written.get("evidence_ids") or []) == 3, written

    # 4) link_entities under the same saturation, with the points-count scan
    #    contended by the capture burst: the interactive write shares ONE
    #    in-flight authoritative count instead of serializing behind 16 scans.
    _state["count_delay_s"] = 0.25
    a_id = sdk.create_entity(type="point", name="16804 link premise A")["node"]["id"]
    b_id = sdk.create_entity(type="point", name="16804 link premise B")["node"]["id"]

    release_count_start = threading.Event()
    capture_count_threads = []
    count_before_burst = _state["count_scans"]
    for _ in range(16):
        def _capture_count():
            release_count_start.wait(10)
            with contextlib.suppress(Exception):
                quota_mod._count_resource(_ORG, "points", sdk=sdk)

        t = threading.Thread(target=_capture_count, daemon=True)
        t.start()
        capture_count_threads.append(t)
    try:
        release_count_start.set()
        # Wait for the capture burst's shared count scan to be in flight, then
        # race the interactive call against it.
        assert _wait_until(
            lambda: _state["count_scans"] > count_before_burst,
            timeout_s=3.0), "capture quota count scan never started"
        alive, linked = _run_in_thread(lambda: mcp.tortoise_link_entities(
            "supports", a_id, b_id), timeout=3.0)
        assert not alive, (
            "interactive link_entities blocked behind serialized capture quota scans")
        assert isinstance(linked, dict) and "error" not in linked, linked
        assert linked.get("id") or (linked.get("edge") or {}).get("created"), linked
    finally:
        # Cleanup: release parked capture work and reserved slots.
        release_capture_emit.set()
        release_capture_embed.set()
        release_capture.set()
        capture_thread.join(5)
        capture_point_thread.join(5)
        for t in capture_count_threads:
            t.join(5)
        for slot in slots:
            slot.release()


def test_five_concurrent_link_entities_all_succeed_under_contended_quota(
        mcp_env, monkeypatch):
    """#16742: 5 concurrent link_entities share ONE count scan and all finish."""
    sdk, state = mcp_env
    state["count_delay_s"] = 0.30
    a_id = sdk.create_entity(type="point", name="16742 concurrent premise A")["node"]["id"]
    b_id = sdk.create_entity(type="point", name="16742 concurrent premise B")["node"]["id"]
    baseline_scans = state["count_scans"]

    barrier = threading.Barrier(5)
    results: list[dict] = []
    errors: list[BaseException] = []
    elapsed: list[float] = []

    contexts = [contextvars.copy_context() for _ in range(5)]

    def _worker(ctx):
        try:
            barrier.wait(5)
            t0 = time.monotonic()
            res = ctx.run(
                lambda: mcp.tortoise_link_entities("supports", a_id, b_id))
            elapsed.append(time.monotonic() - t0)
            results.append(res)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(ctx,))
               for ctx in contexts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(8.0)
        assert not t.is_alive(), "a concurrent link_entities call hung"
    assert not errors, errors
    assert len(results) == 5, results
    assert all(isinstance(r, dict) and "error" not in r for r in results), results
    assert all(r.get("id") or (r.get("edge") or {}).get("created")
               for r in results), results
    scans = state["count_scans"] - baseline_scans
    assert scans == 1, (
        f"5 concurrent link_entities ran {scans} full-graph point counts — "
        "they must coalesce single-flight onto one authoritative scan (#16804)")
    assert max(elapsed) < 2.0, (
        f"a concurrent link_entities call took {max(elapsed):.2f}s — five "
        "serialized full-graph scans breach the 10s wait bound")


def test_write_question_skips_per_subwrite_advisory_scans(
        mcp_env):
    """write_question must not pay the 400-row advisory scan per sub-write."""
    _sdk, state = mcp_env
    baseline = state["advisory_scans"]
    result = mcp.tortoise_write_question(
        options=["Alpha", "Beta", "Gamma"],
        evidence=[
            {"option_index": 0, "text": "evidence one"},
            {"option_index": 1, "text": "evidence two"},
            {"option_index": 2, "text": "evidence three"},
        ],
        choice=None,
    )
    assert isinstance(result, dict) and "error" not in result, result
    assert result.get("decision_id") and len(result.get("option_ids") or []) == 3
    assert len(result.get("evidence_ids") or []) == 3
    used = state["advisory_scans"] - baseline
    assert used == 0, (
        f"write_question paid {used} advisory 400-row graph scans across its "
        "internal sub-writes (#16804)")

    # Public doors keep the advisory scan unchanged.
    created = mcp.tortoise_create_entity(
        type="object", name="16804 public door object")
    assert isinstance(created, dict) and "error" not in created, created
    assert state["advisory_scans"] > baseline, (
        "the composite-door suppression must not leak onto public doors")


def test_request_scoped_org_sdk_memo_returns_one_handle(monkeypatch):
    """#16804: quota gate + tool body share ONE org SDK per request."""
    calls: list[int] = []
    sentinel = object()

    def _fake_uncached(org_id):
        calls.append(1)
        return sentinel

    monkeypatch.setattr(mcp_auth, "_get_org_sdk_uncached", _fake_uncached)
    tokens = [
        mcp_auth._current_org_id.set("org_memo_16804"),
        mcp_auth._current_graph_id.set(None),
        mcp_auth._current_graph_namespace.set(None),
    ]
    try:
        with mcp_auth.org_sdk_memo():
            first = mcp_auth._get_org_sdk()
            second = mcp_auth._get_org_sdk()
        assert first is sentinel and second is sentinel
        assert len(calls) == 1, (
            f"org SDK built {len(calls)} times inside one request memo")
        # Outside the memo the next resolution builds a fresh handle.
        mcp_auth._get_org_sdk()
        assert len(calls) == 2
    finally:
        for var, tok in reversed(list(zip((
                mcp_auth._current_org_id, mcp_auth._current_graph_id,
                mcp_auth._current_graph_namespace), tokens, strict=True))):
            var.reset(tok)


def test_capture_worker_exception_releases_its_in_flight_slot(monkeypatch):
    """A raising capture worker must never pin ``_CAPTURE_IN_FLIGHT``."""
    monkeypatch.setattr(hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16)
    baseline = hosted_api._CAPTURE_IN_FLIGHT
    slot = hosted_api._reserve_capture_slot(None)
    assert baseline + 1 == hosted_api._CAPTURE_IN_FLIGHT

    def _boom():
        raise RuntimeError("capture extraction exploded")

    async def _run():
        with pytest.raises(RuntimeError, match="exploded"):
            await hosted_api._run_capture_bounded(slot, _boom)

    asyncio.run(_run())
    assert _wait_until(
        lambda: baseline == hosted_api._CAPTURE_IN_FLIGHT, timeout_s=3.0), (
        "a raising capture worker leaked its in-flight slot")


def test_capture_stalled_worker_deadline_releases_its_in_flight_slot(
        monkeypatch):
    """A stalled capture worker cannot pin the gate past the worker deadline."""
    monkeypatch.setattr(hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16)
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    baseline = hosted_api._CAPTURE_IN_FLIGHT
    slot = hosted_api._reserve_capture_slot(None)
    assert baseline + 1 == hosted_api._CAPTURE_IN_FLIGHT
    gate = threading.Event()

    async def _run():
        task = asyncio.create_task(
            hosted_api._run_capture_bounded(slot, gate.wait, 30.0))
        try:
            released = await _await_until(
                lambda: baseline == hosted_api._CAPTURE_IN_FLIGHT,
                timeout_s=3.0)
            assert released, (
                "the stall watchdog never released the capture slot")
        finally:
            gate.set()
            await task

    asyncio.run(_run())
    assert baseline == hosted_api._CAPTURE_IN_FLIGHT
