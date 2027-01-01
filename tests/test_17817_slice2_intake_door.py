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
    monkeypatch.setattr(ha, "_data_sdk", _boom)

    with pytest.raises(ci.IntakeStoreUnavailable):
        ha._capture_intake_accept_sync(_org(), _payload("s-no-tenant"))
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
    monkeypatch.setenv("TORTOISE_RECORD_DSN", RECORD_DSN)
    monkeypatch.setattr(ha, "_capture_intake_kick", lambda *_a, **_k: None)
    release = threading.Event()

    def _slow(org, payload):
        release.wait(5.0)
        raise ci.IntakeStoreUnavailable("late")

    monkeypatch.setattr(ha, "_capture_intake_accept_sync", _slow)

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
    assert elapsed < 2.0, (
        f"the accept waited {elapsed:.1f}s past a 0.1s budget — a 504 breach")
    assert counters.accept_failures == 1
    assert counters.last_accept_failure_code == "accept_budget_exceeded"
    assert counters.last_accept_failure_at is not None


def test_fast_accept_inside_the_budget_still_answers_202(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The bound is a ceiling, not a refusal: an in-budget accept still 202s."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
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

    wrapped_ok = ha._capture_refusal_clock(_ok)
    wrapped_refused = ha._capture_refusal_clock(_refused)
    request = types.SimpleNamespace(state=types.SimpleNamespace(
        _wait_bound_t0=time.monotonic() - 0.1))

    assert asyncio.run(wrapped_ok(None, request, None, None,
                                  gate_only=True)) == {"status": "ok"}
    with pytest.raises(ha.HTTPException):
        asyncio.run(wrapped_refused(None, request, None, None))

    snap = mon.capture_stage_latency_snapshot()
    assert snap["impl_total"]["n"] == 2
    assert snap["impl_total"]["errors"] == 1
    assert snap["impl_entry"]["n"] == 2
    assert snap["impl_entry"]["p50_ms"] >= 90.0
    assert snap["impl_total"]["last_op"] == "capture"

    # The gate-only preflight gets its own op label.
    assert asyncio.run(wrapped_ok(None, request, None, None,
                                  gate_only=True)) == {"status": "ok"}
    assert mon.capture_stage_latency_snapshot()["impl_total"]["last_op"] == (
        "gate_only")


def test_health_shape_publishes_capture_stages(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """`/health` carries the additive `capture_stages` block (empty is `{}`)."""
    monkeypatch.setattr(mon, "_CAPTURE_STAGES", {})
    monkeypatch.setattr(mon, "_CAPTURE_STAGE_LOCK", threading.Lock())
    snap = mon.capture_stage_latency_snapshot()
    assert snap == {}

    mon.record_capture_stage("gates", 0.25, op="capture")
    snap = mon.capture_stage_latency_snapshot()
    assert snap["gates"]["n"] == 1
    assert snap["gates"]["p50_ms"] == pytest.approx(250.0, abs=1.0)
