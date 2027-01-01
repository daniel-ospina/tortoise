"""#17817 Slice 2 — the over-capacity intake door under a saturated box.

THE PRODUCTION SHAPE THIS PINS (post-Slice-1 live `/health`, 2027-01-01):

* `capture.in_flight` pegged at `16/16` while `physical_workers_active = 4`:
  admission slots are held for the whole extraction tail, so every new
  `POST /v1/sessions` answers the CAPACITY refusal and is converted into the
  `202` intake door.
* `capture.intake = {accepted: 0, completed: 1, deferred: 12}` beside 237
  wait-bound-failed `/v1/sessions` requests: the 202 door exists for exactly
  this saturation, and it was not accepting anything.

Why the door failed there: its accept step opened a full graph SDK + projection
(`_data_sdk` -> `_get_proj`) on the GRAPH lane — the saturated resource — just
to read back the tenant pair the request had already resolved, and its wait was
bound to that lane's ~20-30 s cold-start allowance, far above the 10 s transport
budget. These rows pin the fixes:

1. Record-armed accept names the store from the request's own tenant: no SDK
   open, no projection, no graph-lane submission (the unarmed graph-only path
   is unchanged and still opens the projection).
2. The accept runs on its own small lane inside what is LEFT of the transport
   budget, so a slow store yields the typed retryable 503 inside the bound
   instead of a 504 breach.
3. The door's failure has a reader on `/health.capture.intake`
   (`accept_failures` / `last_accept_failure_code` / `last_accept_failure_at`,
   curated class only — never raw text), on both the healthy and degraded arms.
4. The ACK path has its own stage attribution (`/health.capture_stages`):
   gates / gate-only preflight / record-leg queue+run / embedding / impl
   totals — the `write_stages` gap that made the remaining >10 s unattributable.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types

import pytest

from tests.test_14712_record_capture_intake import (
    GRAPH_ID,
    ORG_ID,
    RECORD_DSN,
    _FakeDB,
)
from tests.test_hosted_api import client as client
from tortoise import capture_intake as ci
from tortoise import hosted_api as ha
from tortoise import monitoring as mon
from tortoise import record_serve


def _org() -> dict:
    return {"org_id": ORG_ID, "graph_id": GRAPH_ID,
            "legacy_full_access": True, "key_id": None}


def _payload(sid: str = "s-door") -> dict:
    return {"session_id": sid, "harness": "pi",
            "conversation": [{"role": "user", "content": "hello"}]}


def _arm_record(monkeypatch: pytest.MonkeyPatch, db: _FakeDB) -> None:
    import tortoise.supabase_control as supabase_control

    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.delenv("TORTOISE_RECORD_ORG_ID", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_GRAPH_ID", raising=False)
    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(
        record_serve, "open_record",
        lambda record_dsn=None, *a, **kw: db.connect())


def _boom(*_a, **_k):
    raise AssertionError("the record-armed accept touched the graph lane/SDK")


# ── 1. the accept itself ───────────────────────────────────────────────────

def test_record_armed_accept_opens_no_sdk_and_writes_the_request_tenant(
        monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The 202's accept names its store from the request tenant — no SDK open."""
    db = _FakeDB()
    _arm_record(monkeypatch, db)
    staging = tmp_path / "staging"
    monkeypatch.setattr(ha, "_capture_intake_stage_root",
                        lambda: str(staging))
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_data_sdk", _boom)
    monkeypatch.setattr(ha, "_graph_offload", _boom)
    monkeypatch.setattr(ha, "_capture_intake_for_proj", _boom)

    acceptance = ha._capture_intake_accept_sync(_org(), _payload())

    assert acceptance.item_id
    assert counters.accepted == 1
    rows = list(db.rows.values())
    assert len(rows) == 1
    assert rows[0]["org_id"] == ORG_ID
    assert rows[0]["graph_id"] == GRAPH_ID
    assert rows[0]["session_id"] == "s-door"
    assert "hello" not in repr(rows[0]), (
        "the row must index the staged body, never carry turn text")
    assert staging.exists() and list(staging.rglob("*")), (
        "the accepted body was not staged on disk")


def test_record_armed_accept_fails_closed_without_a_usable_tenant(
        monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """No tenant ⇒ the door refuses (503 path), never a graph write."""
    db = _FakeDB()
    _arm_record(monkeypatch, db)
    monkeypatch.setattr(ha, "_capture_intake_stage_root",
                        lambda: str(tmp_path / "staging"))
    monkeypatch.setattr(ha, "_resolve_record_tenant", lambda _org: None)
    sdk_calls: list[object] = []

    def _record_sdk(org):
        # A RECORDER, not just a raising stub: `_capture_intake_accept_sync`
        # wraps any non-`_IntakeStoreUnavailable` exception in the SAME type the
        # fail-closed refusal raises, so a raising stub alone left this test
        # green when the tenant check fell through to the SDK (review P2).
        sdk_calls.append(org)
        raise AssertionError("the record-armed accept fell through to the SDK")

    monkeypatch.setattr(ha, "_data_sdk", _record_sdk)

    with pytest.raises(ci.IntakeStoreUnavailable) as excinfo:
        ha._capture_intake_accept_sync(_org(), _payload("s-no-tenant"))
    assert sdk_calls == [], (
        "a tenant-less accept fell through to the SDK/graph lane")
    assert "no (org_id, graph_id) record tenant" in str(excinfo.value)
    assert db.rows == {}, (
        "a tenant-less accept wrote a row (or fell back to the graph)")


def test_unarmed_graph_path_still_opens_the_projection(
        monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Graph-only deployments keep the pre-change accept path byte for byte."""
    monkeypatch.delenv("TORTOISE_RECORD_DSN", raising=False)
    monkeypatch.setattr(ha, "_capture_intake_stage_root",
                        lambda: str(tmp_path / "staging"))
    store = ci.MemoryIntakeStore()
    opened = []

    class _Proj:
        pass

    class _SDK:
        def _get_proj(self):
            return _Proj()

        def close(self):
            pass

    monkeypatch.setattr(ha, "_data_sdk",
                        lambda org: opened.append(org) or _SDK())
    monkeypatch.setattr(ha, "_capture_intake_store_for_proj",
                        lambda _proj: store)

    acceptance = ha._capture_intake_accept_sync(_org(), _payload("s-graph"))
    assert acceptance.item_id
    assert opened, ("the unarmed graph store path no longer opens the SDK")
    assert len(store.rows()) == 1, (
        "the unarmed graph path did not stage + index the accepted turn")


# ── 2. the over-capacity door under a dead graph lane ──────────────────────

def _saturated(monkeypatch: pytest.MonkeyPatch) -> None:
    def _refuse(_key=None):
        raise ha.HTTPException(
            status_code=429,
            detail={"code": ha._CAPTURE_CAPACITY_CODE, "message": "saturated",
                    "retry_after": 30, "in_flight": 16, "limit": 16},
            headers={"Retry-After": "30"})

    monkeypatch.setattr(ha, "_reserve_capture_slot", _refuse)


def test_over_capacity_door_answers_202_without_the_graph_lane_when_record_armed(
        monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Saturated box + record armed: the 202 door must not need the graph lane.

    This is the production failure: the graph lane is the saturation itself, so
    a door that submits to it (and is bounded by its ~20-30 s allowance) answers
    503/504 instead of accepting the turn.
    """
    db = _FakeDB()
    _arm_record(monkeypatch, db)
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha, "_capture_intake_stage_root",
                        lambda: str(tmp_path / "staging"))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "1")
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    _saturated(monkeypatch)

    async def _gates_pass(*_a, **_k):
        raise ha._CaptureEntryGatesSatisfied()

    monkeypatch.setattr(ha, "_capture_session_impl", _gates_pass)
    monkeypatch.setattr(ha, "_graph_offload", _boom)
    monkeypatch.setattr(ha, "_data_sdk", _boom)
    monkeypatch.setattr(ha, "_capture_intake_for_proj", _boom)

    body = ha.SessionRequest(session_id="s-door-202", harness="pi",
                             conversation=[{"role": "user",
                                            "content": "hello"}])
    resp = asyncio.run(ha.capture_session(body, None, _org()))

    assert isinstance(resp, ha.JSONResponse)
    assert resp.status_code == 202, (
        "the over-capacity intake door refused while the graph lane was busy — "
        "the one door built for a saturated box")
    payload = json.loads(resp.body)
    assert payload["status"] == "accepted"
    assert counters.accepted == 1
    assert counters.accept_failures == 0
    assert len(db.rows) == 1


# ── 3. the accept's wait is bound by the remaining transport budget ────────

def test_accept_wait_is_bounded_by_the_remaining_transport_budget(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow store yields the typed 503 INSIDE the bound, never a 504 breach."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    release = threading.Event()

    def _slow(org, payload):
        release.wait(5.0)
        raise ci.IntakeStoreUnavailable("late")

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _slow)
    timeouts: list[float | None] = []
    real_wait = asyncio.wait

    async def _spy_wait(fs, *, timeout=None, **kw):
        timeouts.append(timeout)
        return await real_wait(fs, timeout=timeout, **kw)

    monkeypatch.setattr(ha.asyncio, "wait", _spy_wait)

    body = ha.SessionRequest(session_id="s-bound", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    # 0.6 s left of a 10 s bound: budget = 0.6 - reserve(0.5) = 0.1 s.
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic() - (ha._mcp_auth._TRANSPORT_WAIT_BOUND_S - 0.6)))
    started = time.monotonic()
    try:
        with pytest.raises(ha.HTTPException) as excinfo:
            asyncio.run(ha._capture_accept_into_intake(
                body, request, _org(), resolved_session_id="s-bound"))
    finally:
        release.set()
    elapsed = time.monotonic() - started
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "capture_intake_unavailable"
    assert timeouts and timeouts[0] == pytest.approx(0.1, abs=0.05), (
        f"the accept wait was not pinned to the remaining budget: {timeouts}")
    assert elapsed < 0.6, (
        f"the accept waited {elapsed:.1f}s past a 0.1s budget — a 504 breach")
    assert counters.accept_failures == 1
    assert counters.last_accept_failure_code == "accept_budget_exceeded"
    assert counters.last_accept_failure_at is not None


def test_exhausted_budget_refuses_without_reserving_or_submitting(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """With the reserve already spent: typed 503, ZERO submissions (review P2)."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_submit_off_loop",
                        lambda *_a, **_k: pytest.fail(
                            "submitted work with the transport budget spent"))
    body = ha.SessionRequest(session_id="s-spent", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    # 0.02 s left: below the 0.5 s reserve.
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic()
        - (ha._mcp_auth._TRANSPORT_WAIT_BOUND_S - 0.02)))
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha._capture_accept_into_intake(
            body, request, _org(), resolved_session_id="s-spent"))
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "capture_intake_unavailable"
    assert counters.last_accept_failure_code == "accept_budget_exceeded"
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}, (
        "a request with no budget still reserved an accept slot")


def test_fast_accept_inside_the_budget_still_answers_202(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound is a ceiling, not a refusal: an in-budget accept still 202s."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)

    def _fast(org, payload):
        return ci.IntakeAcceptance(
            item_id="item-fast", session_id="s-fast", enqueued_at=1.0,
            position=0, depth=1, over_depth=False)

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _fast)
    sentinel = object()
    monkeypatch.setattr(ha, "_capture_intake_ack",
                        lambda body, org, acceptance, sid: sentinel)

    body = ha.SessionRequest(session_id="s-fast", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic()))
    result = asyncio.run(ha._capture_accept_into_intake(
        body, request, _org(), resolved_session_id="s-fast"))
    assert result is sentinel
    assert counters.accept_failures == 0


# ── 4. the door's failure channel on /health ───────────────────────────────

def test_capture_health_publishes_the_accept_failure_channel_on_both_arms(
        monkeypatch: pytest.MonkeyPatch) -> None:
    counters = ci.IntakeCounters()
    counters.note_accept_failure("accept_budget_exceeded", 1_700_000_000.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)

    healthy = ha._capture_health()
    intake = healthy["intake"]
    assert intake["accept_failures"] == 1
    assert intake["last_accept_failure_code"] == "accept_budget_exceeded"
    assert intake["last_accept_failure_at"] is not None

    class _BrokenExecutor:
        pass

    monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", _BrokenExecutor())
    degraded = ha._capture_health()
    assert degraded["error"] is not None
    assert set(degraded) == set(healthy)
    assert set(degraded["intake"]) == set(healthy["intake"])
    assert degraded["intake"]["accept_failures"] is None
    assert degraded["intake"]["last_accept_failure_code"] is None


# ── 5. the ACK-path stage attribution ─────────────────────────────────────

def test_capture_stage_snapshot_reports_a_bounded_window(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    for seconds in (0.1, 0.2, 0.3):
        mon.record_capture_stage("gates", seconds, op="capture")
    snap = mon.capture_stage_latency_snapshot()
    row = snap["gates"]
    assert row["n"] == 3
    assert row["last_op"] == "capture"
    assert row["p50_ms"] == pytest.approx(200.0, abs=1.0)
    assert row["p95_ms"] == pytest.approx(300.0, abs=1.0)
    assert row["max_ms"] == pytest.approx(300.0, abs=1.0)

    # The window is bounded: the oldest samples roll off, `n` stays cumulative.
    cap = mon._CAPTURE_STAGE_SAMPLE_CAP
    mon.record_capture_stage("gates", 10.0, op="capture", outcome="refused")
    for _ in range(cap):
        mon.record_capture_stage("gates", 0.001, op="capture")
    row = mon.capture_stage_latency_snapshot()["gates"]
    assert row["n"] == cap + 4
    assert row["errors"] == 1
    assert row["max_ms"] < 100.0, (
        "max_ms is windowed — a lifetime maximum beside windowed p50/p95 is "
        "the #17733 misread this shape must not repeat")


def test_impl_clock_records_the_doors_own_stages_and_outcome(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())

    async def _ok(body, request, org, slot, *a, **k):
        return {"status": "ok"}

    async def _refused(body, request, org, slot, *a, **k):
        raise ha.HTTPException(status_code=409, detail="no")

    async def _preflight_pass(body, request, org, slot, *a, **k):
        raise ha._CaptureEntryGatesSatisfied()

    wrapped_ok = ha._capture_refusal_clock(_ok)
    wrapped_refused = ha._capture_refusal_clock(_refused)
    wrapped_preflight = ha._capture_refusal_clock(_preflight_pass)
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic() - 0.1))

    assert asyncio.run(wrapped_ok(None, request, None, None)) == {"status": "ok"}
    with pytest.raises(ha.HTTPException):
        asyncio.run(wrapped_refused(None, request, None, None))
    with pytest.raises(ha._CaptureEntryGatesSatisfied):
        asyncio.run(wrapped_preflight(None, request, None, None,
                                      gate_only=True))

    snap = mon.capture_stage_latency_snapshot()
    # One population per door arm: a capture and a passing preflight do not
    # share a percentile window (review P3).
    assert snap["capture_total"]["n"] == 2
    assert snap["capture_total"]["errors"] == 1
    assert snap["capture_total"]["last_op"] == "capture"
    assert snap["gate_only_total"]["n"] == 1
    assert snap["gate_only_total"]["errors"] == 0, (
        "the gate_only SUCCESS sentinel was counted as a door error")
    assert snap["gate_only_total"]["last_op"] == "gate_only"
    assert snap["impl_entry"]["n"] == 3
    assert snap["impl_entry"]["p50_ms"] >= 90.0


def test_health_endpoint_publishes_capture_stages(
        client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SERVED `/health` body carries the additive `capture_stages` block."""
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    mon.record_capture_stage("gates", 0.123, op="capture")
    r = client.get("/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "capture_stages" in body, (
        "the host capture stage attribution is missing from /health")
    row = body["capture_stages"]["gates"]
    assert row["n"] >= 1
    assert row["p50_ms"] > 0.0


def test_a_real_capture_records_the_ack_path_stages(client, monkeypatch) -> None:
    """A real POST /v1/sessions records gates, record-leg queue+run, embedding."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    r = client.post("/v1/sessions", json={
        "session_id": "s-slice2-stages",
        "harness": "pi",
        "conversation": [
            {"role": "user", "content": "stage attribution turn"},
            {"role": "assistant", "content": "recorded"},
        ],
    })
    assert r.status_code in (200, 202), r.text
    snap = mon.capture_stage_latency_snapshot()
    for stage in ("gates", "capture_total", "session_queue", "session_run",
                  "event_queue", "event_run", "source_queue", "source_run",
                  "embedding_run"):
        assert snap.get(stage, {}).get("n", 0) >= 1, (
            f"capture stage {stage!r} was not recorded: {sorted(snap)}")
    assert snap["capture_total"]["errors"] == 0


def test_sweep_does_not_count_a_draining_or_cooled_tenant_as_deferred(
        monkeypatch: pytest.MonkeyPatch) -> None:
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["load-above-cpus"]})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {
        "org_a:None": ({}, None),
        "org_b:None": ({}, None),
        "org_c:None": ({}, None),
    })
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", {"org_a:None"})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN",
                        {"org_b:None": time.monotonic() + 600})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    monkeypatch.setattr(ha, "_capture_intake_kick",
                        lambda *_a, **_k: pytest.fail("no tenant is due yet"))

    async def _no_enrol():
        return 0

    monkeypatch.setattr(ha, "_capture_intake_enrol", _no_enrol)
    calls = {"n": 0}

    async def _sleep_once(_interval):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        raise asyncio.CancelledError()

    monkeypatch.setattr(ha.asyncio, "sleep", _sleep_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ha._capture_intake_sweep(60.0))
    assert counters.deferred == 1, (
        "only the eligible tenant's deferred pass may be counted: a draining "
        f"tenant and a cooldown tenant are not host-pressure skips ({counters.deferred})")


def test_accept_backlog_bound_refuses_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {
        ORG_ID: [f"{ORG_ID}:{i}"
                 for i in range(ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING)]})

    body = ha.SessionRequest(session_id="s-full", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha._capture_accept_into_intake(
            body, None, _org(), resolved_session_id="s-full"))
    assert excinfo.value.status_code == 503
    assert counters.last_accept_failure_code == "accept_backlog_full"
    assert counters.accept_failures == 1


def test_accept_pending_slots_are_per_tenant_and_process_bounded(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-tenant + process-wide caps; no TTL escape hatch (review P1/P3)."""
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_SEQ", 0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_LOCK",
                        threading.Lock())
    tokens = [ha._reserve_capture_intake_accept("org_other")
              for _ in range(ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING)]
    with pytest.raises(ci.IntakeStoreUnavailable) as excinfo:
        ha._reserve_capture_intake_accept("org_other")
    assert getattr(excinfo.value, "code", None) == "accept_backlog_full"
    # A DIFFERENT tenant still has room until the global cap is reached.
    others = []
    remaining_global = (ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING_GLOBAL
                        - len(tokens))
    for i in range(remaining_global):
        others.append(ha._reserve_capture_intake_accept(f"org_spread_{i}"))
    with pytest.raises(ci.IntakeStoreUnavailable) as excinfo:
        ha._reserve_capture_intake_accept("org_fresh")
    assert getattr(excinfo.value, "code", None) == "accept_backlog_full", (
        "the process-wide physical accept cap was not enforced")
    for tok in tokens + others:
        ha._release_capture_intake_accept(tok)
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}


def test_abandoned_queued_accept_holds_its_slot_until_dequeue(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A timed-out request's QUEUED accept holds its slot until a worker
    dequeues it, then stages/writes NOTHING (review P1)."""
    import concurrent.futures as cf

    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_SEQ", 0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_LOCK",
                        threading.Lock())

    staged: list[str] = []

    def _accept(org, payload):
        # A side-effect recorder, NOT a raise: an exception inside the worker
        # is captured in the concurrent future and swallowed, so a raising stub
        # let this file stay green with the abandonment guard deleted (review
        # P2). The list is asserted on the TEST thread after the queue drains.
        staged.append(str(payload.get("session_id")))
        return ci.IntakeAcceptance(
            item_id="unexpected", session_id=str(payload.get("session_id")),
            enqueued_at=1.0, position=0, depth=1, over_depth=False)

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _accept)
    executor = cf.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_EXECUTOR", executor)
    release = threading.Event()
    parked = threading.Event()

    def _park():
        parked.set()
        release.wait(5.0)

    executor.submit(_park)
    try:
        assert parked.wait(2.0)
        # The single worker is parked, so the door's accept stays QUEUED.
        request = types.SimpleNamespace(state=types.SimpleNamespace(
            _wait_bound_t0=time.monotonic()
            - (ha._mcp_auth._TRANSPORT_WAIT_BOUND_S - 0.8)))
        body = ha.SessionRequest(session_id="s-queued", harness="pi",
                                 conversation=[{"role": "user",
                                                "content": "hi"}])
        with pytest.raises(ha.HTTPException) as excinfo:
            asyncio.run(ha._capture_accept_into_intake(
                body, request, _org(), resolved_session_id="s-queued"))
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail["code"] == "capture_intake_unavailable"
        assert sum(len(v)
                   for v in ha._CAPTURE_INTAKE_ACCEPT_PENDING.values()) == 1, (
            "the admission slot was released while the queued work item still "
            "retained its payload")
    finally:
        release.set()
        executor.shutdown(wait=True)
    assert staged == [], (
        "the abandoned queued accept ran when a worker dequeued it and staged "
        "a row for a request that got no 202")
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}, (
        "the dequeued abandoned accept leaked its admission slot")


def test_repeated_timeouts_with_both_workers_parked_keep_queue_bounded(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated bounded accept timeouts cannot grow the PHYSICAL executor
    queue past the admission bound; the next request refuses fast (review P1)."""
    import concurrent.futures as cf

    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_SEQ", 0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_LOCK",
                        threading.Lock())

    staged: list[str] = []

    def _accept(org, payload):
        staged.append(str(payload.get("session_id")))
        return ci.IntakeAcceptance(
            item_id="unexpected", session_id=str(payload.get("session_id")),
            enqueued_at=1.0, position=0, depth=1, over_depth=False)

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _accept)
    executor = cf.ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_EXECUTOR", executor)
    release = threading.Event()
    both_parked = threading.Barrier(3)

    def _park():
        both_parked.wait(5.0)
        release.wait(5.0)

    executor.submit(_park)
    executor.submit(_park)
    try:
        both_parked.wait(5.0)
        for i in range(ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING):
            request = types.SimpleNamespace(state=types.SimpleNamespace(
                _wait_bound_t0=time.monotonic()
                - (ha._mcp_auth._TRANSPORT_WAIT_BOUND_S - 0.75)))
            body = ha.SessionRequest(
                session_id=f"s-sat-{i}", harness="pi",
                conversation=[{"role": "user", "content": "hi"}])
            with pytest.raises(ha.HTTPException) as excinfo:
                asyncio.run(ha._capture_accept_into_intake(
                    body, request, _org(),
                    resolved_session_id=f"s-sat-{i}"))
            assert excinfo.value.status_code == 503
            assert counters.last_accept_failure_code == "accept_budget_exceeded"
        assert sum(len(v) for v in
                   ha._CAPTURE_INTAKE_ACCEPT_PENDING.values()) == (
            ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING)
        assert executor._work_queue.qsize() == (
            ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING), (
            "the physical accept queue exceeded the admission bound")
        # The next request refuses FAST with zero new submissions.
        body = ha.SessionRequest(session_id="s-sat-full", harness="pi",
                                 conversation=[{"role": "user",
                                                "content": "hi"}])
        with pytest.raises(ha.HTTPException) as excinfo:
            asyncio.run(ha._capture_accept_into_intake(
                body, None, _org(), resolved_session_id="s-sat-full"))
        assert excinfo.value.status_code == 503
        assert counters.last_accept_failure_code == "accept_backlog_full"
        assert executor._work_queue.qsize() == (
            ha._CAPTURE_INTAKE_ACCEPT_MAX_PENDING)
    finally:
        release.set()
        executor.shutdown(wait=True)
    assert staged == [], (
        "a timed-out queued accept ran later and staged a row")
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}


def test_gates_preflight_stage_is_recorded_by_a_real_over_capacity_door(
        client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The REAL gate_only preflight records `gates_preflight` (review P3)."""
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    _saturated(monkeypatch)

    def _fast(org, payload):
        return ci.IntakeAcceptance(
            item_id="item-preflight", session_id=str(payload.get("session_id")),
            enqueued_at=1.0, position=0, depth=1, over_depth=False)

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _fast)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    r = client.post("/v1/sessions", json={
        "session_id": "s-slice2-preflight",
        "harness": "pi",
        "conversation": [
            {"role": "user", "content": "preflight gate attribution"},
        ],
    })
    assert r.status_code == 202, r.text
    snap = mon.capture_stage_latency_snapshot()
    assert snap.get("gates_preflight", {}).get("n", 0) >= 1, (
        f"the gate_only preflight stage was not recorded: {sorted(snap)}")
    assert snap.get("gate_only_total", {}).get("n", 0) >= 1
    assert snap["gate_only_total"]["errors"] == 0, (
        "the passing gate_only sentinel was counted as an error")


def test_unbound_request_still_uses_the_full_transport_budget(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """No `_wait_bound_t0` binding is NOT an unbounded accept (review P2)."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.7)
    release = threading.Event()

    def _slow(org, payload):
        release.wait(5.0)
        raise ci.IntakeStoreUnavailable("late")

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _slow)
    timeouts: list[float | None] = []
    real_wait = asyncio.wait

    async def _spy_wait(fs, *, timeout=None, **kw):
        timeouts.append(timeout)
        return await real_wait(fs, timeout=timeout, **kw)

    monkeypatch.setattr(ha.asyncio, "wait", _spy_wait)
    body = ha.SessionRequest(session_id="s-unbound", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    started = time.monotonic()
    try:
        with pytest.raises(ha.HTTPException) as excinfo:
            asyncio.run(ha._capture_accept_into_intake(
                body, None, _org(), resolved_session_id="s-unbound"))
    finally:
        release.set()
    assert excinfo.value.status_code == 503
    assert timeouts and timeouts[0] == pytest.approx(0.2, abs=0.05), (
        f"the unbound wait was not the full transport budget: {timeouts}")
    assert time.monotonic() - started < 0.7
    assert counters.last_accept_failure_code == "accept_budget_exceeded"


def test_request_cancellation_propagates_and_counts_no_accept_failure(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the REQUEST is a cancellation, not a door failure — driven
    through the CALLER so its failure-counter boundary is covered (review P2).

    The only worker is PARKED, so the accept is still QUEUED when the caller is
    cancelled: the abandonment flag is the only thing that can keep it from
    staging a row once a worker dequeues it (review P2)."""
    import concurrent.futures as cf

    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_SEQ", 0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING_LOCK",
                        threading.Lock())
    accepted: list[str] = []

    def _accept(org, payload):
        # Records the INVOCATION: a raising stub was swallowed by the worker's
        # future, so the test could not see the abandoned accept run (review P2).
        accepted.append(str(payload.get("session_id")))
        return ci.IntakeAcceptance(
            item_id="late", session_id="s-req-cancel", enqueued_at=1.0,
            position=0, depth=1, over_depth=False)

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _accept)
    executor = cf.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_EXECUTOR", executor)
    release = threading.Event()
    parked = threading.Event()

    def _park():
        parked.set()
        release.wait(5.0)

    executor.submit(_park)
    body = ha.SessionRequest(session_id="s-req-cancel", harness="pi",
                             conversation=[{"role": "user",
                                            "content": "hi"}])

    async def _drive():
        task = asyncio.ensure_future(ha._capture_accept_into_intake(
            body, None, _org(), resolved_session_id="s-req-cancel"))
        deadline = time.monotonic() + 2.0
        while (not any(ha._CAPTURE_INTAKE_ACCEPT_PENDING.values())
               and time.monotonic() < deadline):
            await asyncio.sleep(0.005)
        assert any(ha._CAPTURE_INTAKE_ACCEPT_PENDING.values()), (
            "the door never reserved a slot for the queued accept")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sum(len(v)
                   for v in ha._CAPTURE_INTAKE_ACCEPT_PENDING.values()) == 1, (
            "the cancelled queued accept released its slot before a dequeue")

    try:
        assert parked.wait(2.0)
        asyncio.run(_drive())
    finally:
        release.set()
        executor.shutdown(wait=True)
    assert counters.accept_failures == 0, (
        "cancelling the request polluted the door's failure channel")
    assert accepted == [], (
        "the cancelled request's QUEUED accept ran when a worker dequeued it "
        "and staged a row for a request that was never acknowledged")
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}, (
        "the cancelled request's pending accept slot leaked")


def test_cancelled_accept_future_becomes_a_typed_503(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """An executor-shutdown cancellation is a typed 503, not a bare cancel."""
    import concurrent.futures as cf

    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ACCEPT_PENDING", {})

    def _submit_cancelled(_executor, _fn, *_a, **_k):
        fut = cf.Future()
        fut.cancel()
        return fut

    monkeypatch.setattr(ha, "_submit_off_loop", _submit_cancelled)
    body = ha.SessionRequest(session_id="s-cancel", harness="pi",
                             conversation=[{"role": "user", "content": "hi"}])
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic()))
    with pytest.raises(ha.HTTPException) as excinfo:
        asyncio.run(ha._capture_accept_into_intake(
            body, request, _org(), resolved_session_id="s-cancel"))
    assert excinfo.value.status_code == 503
    assert counters.last_accept_failure_code == "store_unavailable"
    assert ha._CAPTURE_INTAKE_ACCEPT_PENDING == {}, (
        "a cancelled accept leaked its pending slot")


def test_health_shape_publishes_capture_stages(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The snapshot helper answers `{}` when empty and a row once recorded."""
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    snap = mon.capture_stage_latency_snapshot()
    assert snap == {}

    mon.record_capture_stage("gates", 0.25, op="capture")
    snap = mon.capture_stage_latency_snapshot()
    assert snap["gates"]["n"] == 1
    assert snap["gates"]["p50_ms"] == pytest.approx(250.0, abs=1.0)
