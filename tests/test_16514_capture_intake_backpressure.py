"""#16514 — capture-intake backpressure: bounded rearm, org-wide cooldown, host yield.

The live incident: on boot/sweep `rearm_failed` re-armed 581 parked rows in one
pass, and a `402 quota_exceeded` drain probed them one by one (638 failures in
3.5 min) while `monitoring.capacity_snapshot()` reported 90%+ CPU steal and
`capture.intake.deferred` stayed 0.

Three properties are pinned here:
1. `rearm_failed(..., limit=CAPTURE_INTAKE_REARM_BATCH)` re-arms at most `limit`
   eligible rows in deterministic `(failed_at, item_id)` order, and `limit=None`
   keeps the pre-fix unbounded behaviour.
2. An org-wide refusal (402/quota_exceeded, or 409 recording-off) parks that one
   item, sets a tenant cooldown, and EXITS the drain (1 probe, not N); the
   remaining rows stay queued with 0 attempts charged. A per-item 400/422 or the
   transient same-session 409 does NOT set the cooldown. A later successful
   capture clears the cooldown.
3. When `capacity_snapshot().reasons` names host starvation (`cpu-steal`,
   `cgroup-throttled`, `load-above-cpus`), the drain yields before claiming:
   0 rows dropped, 0 attempts charged, `deferred` incremented; the sweep skips
   its kicks; the env toggle can disable the yield.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from tortoise import capture_intake as ci
from tortoise import hosted_api as ha


class _Slot:
    def release(self) -> None:
        return None

    def hand_off(self) -> None:
        return None


def _org() -> dict:
    return {"org_id": "org_1", "team_id": "team_1"}


def _body(i: int) -> ha.SessionRequest:
    return ha.SessionRequest(
        session_id=f"s{i}",
        harness="pi",
        conversation=[{"role": "user", "content": f"turn {i}"}],
    )


def _item(item_id: str, failed_at: float, *, rearms: int = 0):
    return ci.CaptureIntakeItem(
        item_id=item_id, org_id="org_1", graph=None, session_id="s",
        staged_path="/tmp/x.body", content_sha256="abc",
        enqueued_at=failed_at, attempts=0, state=ci.IntakeState.FAILED.value,
        last_error="quota_exceeded (402)", failed_at=failed_at,
        rearms=rearms)


def _saturated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the capacity gate to answer a refusal, so the door queues the turn."""
    monkeypatch.setattr(ha, "_CAPTURE_SESSIONS", {})

    def _refuse(_key=None):
        raise ha.HTTPException(
            status_code=429,
            detail={"code": ha._CAPTURE_CAPACITY_CODE,
                    "message": "capture capacity saturated",
                    "retry_after": 30},
            headers={"Retry-After": "30"})

    monkeypatch.setattr(ha, "_reserve_capture_slot", _refuse)


async def _gates_pass_impl(body, request, org, slot=None, state=None,
                           deferred_resume=False, gate_only=False,
                           ingest_charged=False):
    if gate_only:
        raise ha._CaptureEntryGatesSatisfied()
    return {}


@pytest.fixture()
def intake(monkeypatch: pytest.MonkeyPatch, tmp_path):
    store = ci.MemoryIntakeStore()
    counters = ci.IntakeCounters()
    staging = tmp_path / "staging"
    clock = {"t": 1_800_000_000.0}

    def _queue_for(_proj_or_org=None):
        return ci.CaptureIntake(store=store, counters=counters,
                                now=lambda: clock["t"],
                                stage_root=lambda: str(staging))

    monkeypatch.setattr(ha, "_capture_intake_for_proj", _queue_for)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_capture_intake_accept_sync",
                        lambda org, payload: _queue_for().accept(
                            org_id=org["org_id"], graph=None,
                            session_id=payload["session_id"], payload=payload))
    monkeypatch.setattr(ha, "_capture_intake_claim_sync",
                        lambda org: _queue_for().next_item())
    monkeypatch.setattr(ha, "_capture_intake_has_rows_sync",
                        lambda org: _queue_for().has_rows())
    monkeypatch.setattr(ha, "_capture_intake_reclaim_sync",
                        lambda org: _queue_for().reclaim())
    monkeypatch.setattr(ha, "_capture_intake_rearm_sync",
                        lambda org: _queue_for().rearm())
    monkeypatch.setattr(ha, "_capture_intake_finish_sync",
                        lambda org, item: _queue_for().finish(item))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TASKS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_LAST_DRAIN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_capture_session_impl", _gates_pass_impl)
    # Quiet capacity snapshot by default; tests that exercise overload override it.
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": []})
    return store, counters, clock


# ── 1. bounded rearm ──────────────────────────────────────────────────────

def test_rearm_failed_is_bounded_and_ordered_in_the_memory_store():
    store = ci.MemoryIntakeStore()
    now = 1_800_100_000.0
    old = now - ci.CAPTURE_INTAKE_REARM_AFTER_S - 100
    # Deliberately inserted out of order, with ci_1 before ci_0 on a
    # failed_at tie so a missing item_id tie-break picks the wrong row.
    rows = [
        _item("ci_1", old + 10),
        _item("ci_0", old + 10),
        _item("ci_2", old),
        _item("ci_3", old + 5),
    ]
    for row in rows:
        store.put(row)
    assert ci.CAPTURE_INTAKE_REARM_BATCH == 16
    assert store.rearm_failed(now, limit=3) == 3
    queued = sorted(r.item_id for r in store.rows(state="queued"))
    assert queued == ["ci_0", "ci_2", "ci_3"], (
        "the batch must take the oldest failed_at first and tie-break on "
        f"item_id (got {queued})")
    assert sorted(r.item_id for r in store.rows(state="failed")) == ["ci_1"]

    # limit=None preserves the old unbounded behaviour even past the batch.
    store = ci.MemoryIntakeStore()
    for i in range(20):
        store.put(_item(f"ci_{i:02d}", old + i))
    assert store.rearm_failed(now) == 20, (
        "limit=None must re-arm every eligible row, not cap at the batch")
    assert len(store.rows(state="queued")) == 20
    assert store.rows(state="failed") == []


def test_rearm_failed_graph_cypher_orders_and_limits_only_when_asked():
    calls: list[tuple[str, dict]] = []

    def _query(cypher: str, params: dict | None = None):
        calls.append((cypher, dict(params or {})))
        return [[0]]

    store = ci.GraphIntakeStore(_query)
    now = 1_800_100_000.0
    store.rearm_failed(now, limit=4)
    cypher, params = calls[-1]
    assert "ORDER BY i.failed_at ASC, i.item_id ASC" in cypher
    assert "LIMIT $limit" in cypher
    assert params["limit"] == 4

    store.rearm_failed(now)
    cypher, params = calls[-1]
    assert "ORDER BY i.failed_at ASC, i.item_id ASC" in cypher
    assert "LIMIT" not in cypher, (
        "limit=None must keep the pre-#16514 unbounded re-arm shape")
    assert "limit" not in params


def test_capture_intake_rearm_passes_limit_through():
    store = ci.MemoryIntakeStore()
    now = 1_800_100_000.0
    cutoff = now - ci.CAPTURE_INTAKE_REARM_AFTER_S - 100
    # All five rows are eligible, so an unbounded rearm returns 5 — the
    # limit=2 assertion is only discriminating because of that.
    for i in range(5):
        store.put(_item(f"ci_{i}", cutoff + i))
    counters = ci.IntakeCounters()
    q = ci.CaptureIntake(store=store, counters=counters, now=lambda: now,
                         stage_root=lambda: None)
    assert q.rearm(limit=2) == 2
    assert counters.rearmed == 2
    assert len(store.rows(state="queued")) == 2
    assert len(store.rows(state="failed")) == 3


def test_rearm_sync_passes_the_batch_limit_to_the_queue(monkeypatch):
    """Pin the production wiring `_capture_intake_rearm_sync` -> rearm(limit)."""
    seen: list[int | None] = []

    class _Proj:
        pass

    class _Sdk:
        def _get_proj(self):
            return _Proj()

        def close(self) -> None:
            return None

    class _Q:
        def rearm(self, limit=None):
            seen.append(limit)
            return 0

    monkeypatch.setattr(ha, "_capture_intake_open_sdk",
                        lambda org: _Sdk())
    monkeypatch.setattr(ha, "_capture_intake_for_proj",
                        lambda proj: _Q())
    assert ha._capture_intake_rearm_sync(_org()) == 0
    assert seen == [ci.CAPTURE_INTAKE_REARM_BATCH], (
        "the drain's rearm must pass the bounded batch limit")


# ── 2. org-wide cooldown ──────────────────────────────────────────────────

def test_402_org_cooldown_short_circuits_drain_and_success_clears_it(
    monkeypatch: pytest.MonkeyPatch, intake,
):
    store, counters, _clock = intake
    _saturated(monkeypatch)
    n = 6
    for i in range(n):
        asyncio.run(ha.capture_session(_body(i), None, _org()))
    assert len(store.rows(state="queued")) == n

    probes: list[str] = []

    async def _quota(body, request, org, slot=None, state=None,
                     deferred_resume=False, gate_only=False,
                     ingested=False, ingest_charged=False):
        probes.append(body.session_id)
        raise ha.HTTPException(status_code=402,
                               detail={"code": "quota_exceeded"})

    monkeypatch.setattr(ha, "_capture_session_impl", _quota)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    key = "org_1:None"
    asyncio.run(ha._capture_intake_drain(_org(), None, key))

    assert len(probes) == 1, (
        "a 402 org-wide refusal must stop the drain after ONE probe, not burn "
        f"through all {n} rows (probed {len(probes)})")
    assert len(store.rows(state="failed")) == 1
    queued = store.rows(state="queued")
    assert len(queued) == n - 1, "no row may be dropped or probed past the cooldown"
    assert all(row.attempts == 0 for row in queued), (
        "the untouched queued rows must not have any attempt charged")
    assert key in ha._CAPTURE_INTAKE_ORG_COOLDOWN
    assert ha._CAPTURE_INTAKE_ORG_COOLDOWN[key] > time.monotonic()

    # A second drain inside the cooldown does not even claim.
    claim_calls: list[int] = []
    _real_claim = ha._capture_intake_claim_sync

    def _spy_claim(org):
        claim_calls.append(1)
        return _real_claim(org)

    monkeypatch.setattr(ha, "_capture_intake_claim_sync", _spy_claim)
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert claim_calls == [], (
        "a cooled-down tenant must be skipped before claiming/opening the store")

    # A successful capture on the request path clears the tenant's cooldown
    # while it is still active (the request path does not check the cooldown).
    direct_key = ha._capture_intake_tenant_key(
        _org(), ha._data_graph_name(_org()))
    ha._CAPTURE_INTAKE_ORG_COOLDOWN[direct_key] = time.monotonic() + 60.0
    processed: list[str] = []

    async def _fine(body, request, org, slot=None, state=None,
                    deferred_resume=False, gate_only=False,
                    ingest_charged=False):
        processed.append(body.session_id)
        return {}

    monkeypatch.setattr(ha, "_capture_session_impl", _fine)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    asyncio.run(ha.capture_session(_body(99), None, _org()))
    assert processed == ["s99"]
    assert direct_key not in ha._CAPTURE_INTAKE_ORG_COOLDOWN, (
        "a successful capture must clear the active tenant cooldown")

    # The expired drain cooldown is popped and the parked backlog resumes.
    ha._CAPTURE_INTAKE_ORG_COOLDOWN[key] = time.monotonic() - 1.0
    processed.clear()
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert len(processed) == n - 1, "after the cooldown the backlog resumes"
    remaining = store.rows()
    assert len(remaining) == 1 and remaining[0].state == "failed", (
        "the one parked row stays visible until its own backoff re-arms it; "
        "no other row may remain")
    assert key not in ha._CAPTURE_INTAKE_ORG_COOLDOWN
    assert counters.completed == n - 1


def test_an_expired_cooldown_is_popped_by_the_predicate():
    key = "org_1:None"
    ha._CAPTURE_INTAKE_ORG_COOLDOWN[key] = time.monotonic() - 1.0
    try:
        assert ha._capture_intake_in_cooldown(key) is False
        assert key not in ha._CAPTURE_INTAKE_ORG_COOLDOWN
    finally:
        ha._CAPTURE_INTAKE_ORG_COOLDOWN.pop(key, None)


def test_cooldown_is_not_cleared_by_an_unrelated_rearm(
    monkeypatch: pytest.MonkeyPatch, intake,
):
    """Review cycle 1 finding: only a successful capture clears the cooldown.

    An older parked row whose backoff is due must not re-arm its way through a
    fresh org-wide cooldown; the drain still yields without claiming.
    """
    store, _counters, _clock = intake
    now = 1_800_000_000.0
    store.put(_item("ci_old", now - ci.CAPTURE_INTAKE_REARM_AFTER_S - 10))
    _saturated(monkeypatch)
    asyncio.run(ha.capture_session(_body(1), None, _org()))
    key = "org_1:None"
    ha._CAPTURE_INTAKE_ORG_COOLDOWN[key] = time.monotonic() + 60.0
    claims: list[int] = []
    monkeypatch.setattr(
        ha, "_capture_intake_claim_sync",
        lambda org: (claims.append(1), None)[1])
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert claims == [], (
        "a due re-arm cleared the fresh cooldown and let the drain claim "
        "another row")
    assert key in ha._CAPTURE_INTAKE_ORG_COOLDOWN
    assert len(store.rows(state="queued")) >= 2


@pytest.mark.parametrize("status,detail", [
    (409, {"code": ha._CAPTURE_RECORDING_DISABLED_CODE,
           "message": "Session recording is disabled for this team."}),
    (409, "Session recording is disabled for this team."),
    (402, {"code": "quota_exceeded"}),
    (402, "payment required"),
])
def test_org_wide_refusals_are_classified(status, detail):
    exc = ha.HTTPException(status_code=status, detail=detail)
    assert ha._capture_intake_org_wide_refusal(exc) is True


@pytest.mark.parametrize("status,detail", [
    (400, "Session turn cap exceeded"),
    (422, {"code": "empty_conversation"}),
    (409, {"code": ha._CAPTURE_SESSION_IN_FLIGHT_CODE,
           "message": "a capture for this session_id is already in flight"}),
])
def test_per_item_and_transient_refusals_do_not_set_org_cooldown(status, detail):
    exc = ha.HTTPException(status_code=status, detail=detail)
    assert ha._capture_intake_org_wide_refusal(exc) is False


def test_recording_off_drain_sets_cooldown_and_parks_one_item(
    monkeypatch: pytest.MonkeyPatch, intake,
):
    store, _counters, _clock = intake
    _saturated(monkeypatch)
    for i in range(3):
        asyncio.run(ha.capture_session(_body(i), None, _org()))
    probes: list[str] = []

    async def _recording_off(body, request, org, slot=None, state=None,
                             deferred_resume=False, gate_only=False,
                             ingest_charged=False):
        probes.append(body.session_id)
        raise ha.HTTPException(
            status_code=409,
            detail={"code": ha._CAPTURE_RECORDING_DISABLED_CODE,
                    "message": "Session recording is disabled for this team."})

    monkeypatch.setattr(ha, "_capture_session_impl", _recording_off)
    monkeypatch.setattr(ha, "_reserve_capture_slot", lambda _k=None: _Slot())
    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))
    assert len(probes) == 1
    assert len(store.rows(state="failed")) == 1
    assert len(store.rows(state="queued")) == 2
    assert "org_1:None" in ha._CAPTURE_INTAKE_ORG_COOLDOWN


# ── 3. host-capacity deferral ─────────────────────────────────────────────

def test_capacity_overload_defers_drain_without_dropping_or_charging(
    monkeypatch: pytest.MonkeyPatch, intake,
):
    store, counters, _clock = intake
    _saturated(monkeypatch)
    for i in range(4):
        asyncio.run(ha.capture_session(_body(i), None, _org()))
    before = len(store.rows(state="queued"))

    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal", "load-above-cpus"]})
    assert ha._capture_intake_host_overloaded() is True
    claims: list[int] = []
    monkeypatch.setattr(
        ha, "_capture_intake_claim_sync",
        lambda org: (claims.append(1), None)[1])

    asyncio.run(ha._capture_intake_drain(_org(), None, "org_1:None"))

    assert claims == [], "an overloaded box must not claim a row"
    assert counters.deferred == 1
    rows = store.rows(state="queued")
    assert len(rows) == before, "no queued row may be dropped"
    assert all(row.attempts == 0 for row in rows), "no attempt may be charged"


def test_host_overload_ignores_unrelated_reasons_and_env_toggle(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-pressure"]})
    assert ha._capture_intake_host_overloaded() is False
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cgroup-throttled"]})
    assert ha._capture_intake_host_overloaded() is True
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_HOST_BACKPRESSURE", "0")
    assert ha._capture_intake_host_overloaded() is False


@pytest.mark.parametrize("reasons,overloaded", [
    (["cpu-steal"], True),
    (["cgroup-throttled"], True),
    (["load-above-cpus"], True),
    (["cpu-pressure"], False),
    ([], False),
])
def test_capacity_reason_predicate(monkeypatch, reasons, overloaded):
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": reasons})
    assert ha._capture_intake_host_overloaded() is overloaded


def test_sweep_skips_kicks_when_host_overloaded_and_when_cooled_down(
    monkeypatch: pytest.MonkeyPatch, intake,
):
    _store, _counters, _clock = intake
    kicked: list[str] = []
    monkeypatch.setattr(ha, "_capture_intake_kick",
                        lambda org, graph: kicked.append(f"{org['org_id']}:{graph}"))

    async def _no_enrol():
        return 0

    monkeypatch.setattr(ha, "_capture_intake_enrol", _no_enrol)
    key = ha._capture_intake_note_tenant(_org(), None)
    assert key == "org_1:None"

    def _run_one_pass() -> None:
        calls = {"n": 0}

        async def _sleep_once(_interval):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            raise asyncio.CancelledError()

        monkeypatch.setattr(ha.asyncio, "sleep", _sleep_once)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(ha._capture_intake_sweep(60.0))

    # Overloaded: one full pass completes, no kick, and the deferral is counted.
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal"]})
    _run_one_pass()
    assert kicked == []
    assert ha._CAPTURE_INTAKE_COUNTERS.deferred > 0

    # Quiet but cooled down: no kick.
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": []})
    ha._CAPTURE_INTAKE_ORG_COOLDOWN[key] = time.monotonic() + 60.0
    ha._CAPTURE_INTAKE_LAST_DRAIN.pop(key, None)
    _run_one_pass()
    assert kicked == []

    # Quiet and not cooled down: kick fires.
    ha._CAPTURE_INTAKE_ORG_COOLDOWN.clear()
    ha._CAPTURE_INTAKE_LAST_DRAIN.pop(key, None)
    _run_one_pass()
    assert kicked == ["org_1:None"]
