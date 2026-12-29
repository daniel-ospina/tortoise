"""#15576 — background batched eviction cadence + derived-cache copy.

Covers the three behaviours of the cadence:
1. Hysteresis + non-blocking background scheduling (below high water silent,
   above high water drains asynchronously toward low water, cooldown and
   in-flight dedupe suppress duplicate work, invalid env ratios fall back).
2. `run_sweep_eviction_if_needed` drains when over high water, skips below it,
   and stays fail-soft on exceptions/unarmed mode.
3. `derived_layer=True` refusal copy drops the retired upgrade/hard-stop
   language while keeping exact numeric payloads; non-derived dimensions keep
   their existing copy.
"""
from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tortoise import backup_sweep, quota
from tortoise import projection_eviction as pe
from tortoise.allowance_gate import (
    DIMENSIONS,
    MeterReading,
    clear_cache_fold_denial,
    enforce_allowances,
    reset_signal_state_for_tests,
)
from tortoise.quota import QuotaExceededError

ORG = "team-15576"
GRAPH = "org_team_15576"


@pytest.fixture(autouse=True)
def _clean_state():
    reset_signal_state_for_tests()
    pe.reset_production_state_for_tests()
    clear_cache_fold_denial()
    try:
        yield
    finally:
        clear_cache_fold_denial()
        pe.reset_production_state_for_tests()
        reset_signal_state_for_tests()


def _limits(**overrides) -> dict:
    return {"org_id": ORG, "tier": "pro", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


def _meter(used: float):
    def _read(_org: str) -> MeterReading:
        return MeterReading(
            used=used,
            measured_at=datetime.now(UTC).isoformat(),
            estimated=True,
            note="SAMPLING ESTIMATE that excludes the HNSW vector index",
        )
    return _read


# ── 1. hysteresis + non-blocking background scheduler ───────────────────────


def test_high_water_hysteresis_schedules_one_async_drain_with_cooldown(
        monkeypatch):
    """Above high water → one async drain; below → none; bursts batch."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)

    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    calls: list[dict] = []

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None):
        calls.append({
            "org_id": org_id,
            "allowance_mb": allowance_mb,
            "stop_mb": stop_mb,
            "thread": threading.current_thread().name,
            "daemon": threading.current_thread().daemon,
        })
        started.set()
        release.wait(5)
        done.set()
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    sched = quota._graph_storage_bg_scheduler(object(), ORG)
    assert callable(sched), "armed + live meter must supply a scheduler"

    limits = _limits(max_graph_storage_mb=100)

    # warn_at (100) <= used (110) < high water (115): no background drain.
    assert enforce_allowances(
        limits, resource="points", meters={"graph_storage": _meter(110.0)},
        schedule_bg_eviction=sched) is None
    assert calls == []

    # Phase A — pure in-flight dedupe. Cooldown is disabled (0 s) so ONLY
    # `_BG_IN_FLIGHT` can suppress a second write; deleting the in-flight
    # guard in `schedule_background_eviction` fails this phase.
    monkeypatch.setenv(pe.BG_EVICTION_COOLDOWN_ENV, "0")

    # used (120) >= high water (115): schedule async, return immediately even
    # though the background pass is blocked inside the worker.
    try:
        assert enforce_allowances(
            limits, resource="points", meters={"graph_storage": _meter(120.0)},
            schedule_bg_eviction=sched) is None
        assert started.wait(2), "background eviction task was never started"
        assert done.wait(0.05) is False, (
            "the write path waited for the background pass to finish")

        # In-flight dedupe: a second write while the first pass is live must not
        # submit another task (cooldown=0, so in-flight is the only guard).
        assert ORG in pe._BG_IN_FLIGHT
        assert enforce_allowances(
            limits, resource="points", meters={"graph_storage": _meter(120.0)},
            schedule_bg_eviction=sched) is None
        assert len(calls) == 1, f"duplicate in-flight scheduling: {calls}"
    finally:
        release.set()

    assert done.wait(2), "background eviction task did not finish"
    # The worker clears `_BG_IN_FLIGHT` in its `finally:`; wait for it so the
    # cooldown phase cannot race that cleanup.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with pe._BG_COOLDOWN_LOCK:
            if ORG not in pe._BG_IN_FLIGHT:
                break
        time.sleep(0.01)
    with pe._BG_COOLDOWN_LOCK:
        assert ORG not in pe._BG_IN_FLIGHT, (
            "worker did not clear the in-flight marker")

    assert len(calls) == 1
    assert calls[0]["org_id"] == ORG
    assert calls[0]["allowance_mb"] == pytest.approx(85.0)
    assert calls[0]["stop_mb"] == pytest.approx(150.0)
    assert calls[0]["thread"].startswith("proj-evict-bg")
    assert calls[0]["daemon"] is True, (
        "background eviction must run on a daemon thread so it never stalls "
        "process exit")

    # Phase B — pure cooldown suppression. Restore the default 300 s cooldown
    # and reset scheduler state so a fresh pass is accepted, runs to completion,
    # and stamps the per-org schedule time — then a repeat write is suppressed
    # with `_BG_IN_FLIGHT` provably empty.
    monkeypatch.delenv(pe.BG_EVICTION_COOLDOWN_ENV, raising=False)
    pe.reset_background_state_for_tests()
    started.clear()
    done.clear()
    release.set()
    assert enforce_allowances(
        limits, resource="points", meters={"graph_storage": _meter(120.0)},
        schedule_bg_eviction=sched) is None
    assert done.wait(2), "second background eviction task did not finish"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with pe._BG_COOLDOWN_LOCK:
            if ORG not in pe._BG_IN_FLIGHT:
                break
        time.sleep(0.01)
    with pe._BG_COOLDOWN_LOCK:
        assert ORG not in pe._BG_IN_FLIGHT, (
            "in-flight marker was not cleared before the cooldown check")
    assert len(calls) == 2, "second pass was not scheduled"

    # Inside the per-org 300 s cooldown: suppressed by cooldown alone.
    assert enforce_allowances(
        limits, resource="points", meters={"graph_storage": _meter(120.0)},
        schedule_bg_eviction=sched) is None
    time.sleep(0.05)
    assert len(calls) == 2, "cooldown did not suppress a repeat schedule"


def test_invalid_env_ratios_fall_back_to_defaults(monkeypatch):
    """Non-finite / non-positive ratio overrides fall back, never disarm."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)
    monkeypatch.setenv(pe.EVICTION_HIGH_WATER_RATIO_ENV, "nan")
    monkeypatch.setenv(pe.EVICTION_LOW_WATER_RATIO_ENV, "-1")

    seen: list[tuple[float, float]] = []
    done = threading.Event()

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None):
        seen.append((allowance_mb, stop_mb))
        done.set()
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    # If `nan` were not rejected, `110 < nan` is False so it would wrongly
    # schedule; with the default 1.15 fallback the high water is 115 and 110
    # stays below it.
    assert pe.schedule_background_eviction(
        object(), org_id=ORG, allowance_mb=100.0, stop_mb=150.0,
        used_mb=110.0) is False
    assert seen == []
    # Default high water 1.15 * 100 = 115, so used=120 still triggers.
    assert pe.schedule_background_eviction(
        object(), org_id=ORG, allowance_mb=100.0, stop_mb=150.0,
        used_mb=120.0) is True
    assert done.wait(2)
    # Default low water 0.85 * 100 = 85 (min with 150*0.9 = 135).
    assert seen[0][0] == pytest.approx(85.0)
    assert seen[0][1] == pytest.approx(150.0)


def test_background_eviction_propagates_ambient_tenant_context(monkeypatch):
    """The worker thread keeps the MCP lane's ambient record-tenant scope."""
    from tortoise import record_writer

    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)

    done = threading.Event()
    observed: list[dict] = []

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None, _stats_out=None):
        observed.append({
            "graph_id": graph_id,
            "tenant": record_writer.record_tenant_effective(None),
            "thread": threading.current_thread().name,
        })
        done.set()
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    with record_writer.use_record_tenant(ORG, "g_ctx_15576"):
        assert pe.schedule_background_eviction(
            object(), org_id=ORG, allowance_mb=100.0, stop_mb=150.0,
            used_mb=120.0) is True
    assert done.wait(2)
    assert observed[0]["tenant"] == (ORG, "g_ctx_15576")
    assert observed[0]["graph_id"] == "g_ctx_15576"
    assert observed[0]["thread"].startswith("proj-evict-bg")


def test_background_eviction_bounds_threads_to_worker_slots(monkeypatch):
    """A burst spawns at most `_BG_MAX_WORKERS` threads; a refused org is not
    put in cooldown once a slot frees up."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)

    release = threading.Event()
    started: list[str] = []
    started_lock = threading.Lock()
    two_started = threading.Event()

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None, _stats_out=None):
        with started_lock:
            started.append(org_id)
            if len(started) >= 2:
                two_started.set()
        release.wait(5)
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    def _schedule(org: str) -> bool:
        return pe.schedule_background_eviction(
            object(), org_id=org, allowance_mb=100.0, stop_mb=150.0,
            used_mb=120.0)

    try:
        assert _schedule("org-a") is True
        assert _schedule("org-b") is True
        assert two_started.wait(2)
        # Both slots are occupied: the third org is refused immediately and
        # no third thread is spawned.
        assert _schedule("org-c") is False
        time.sleep(0.05)
        with started_lock:
            assert sorted(started) == ["org-a", "org-b"]
        release.set()
        # The refused attempt must not have stamped org-c's cooldown.
        accepted = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if _schedule("org-c"):
                accepted = True
                break
            time.sleep(0.01)
        assert accepted, "refused org-c was stuck behind a phantom cooldown"
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while pe._BG_IN_FLIGHT and time.monotonic() < deadline:
            time.sleep(0.01)


def test_background_eviction_owns_its_sdk_after_request_sdk_closes(
        monkeypatch, tmp_path):
    """The worker uses a fresh SDK, never the request SDK a handler closes."""
    from tortoise.sdk import TortoiseSDK

    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.delenv("TORTOISE_LIVE_GRAPH_METER", raising=False)

    request_sdk = TortoiseSDK(
        db_path=str(tmp_path / "bg_evict.db"), namespace=ORG,
        _skip_embed_warmup=True)
    request_sdk._record_tenant = (ORG, "gid_bg15576")

    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()
    observed: list[dict] = []

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None, _stats_out=None):
        observed.append({
            "sdk": sdk,
            "closed": getattr(sdk, "_t_closed", False),
            "db_path": getattr(sdk, "_db_path", None),
            "tenant": getattr(sdk, "_record_tenant", None),
            "graph_id": graph_id,
        })
        entered.set()
        release.wait(5)
        done.set()
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    try:
        assert pe.schedule_background_eviction(
            request_sdk, org_id=ORG, allowance_mb=100.0, stop_mb=150.0,
            used_mb=120.0) is True
        assert entered.wait(2), "background pass never started"
        # The hosted handler closes its request-scoped SDK before the worker
        # is released; the worker must already own an independent handle.
        request_sdk.close()
        assert request_sdk._proj is None
        release.set()
        assert done.wait(2)
        assert observed[0]["sdk"] is not request_sdk
        assert observed[0]["closed"] is False
        assert observed[0]["db_path"] == str(tmp_path / "bg_evict.db")
        assert observed[0]["tenant"] == (ORG, "gid_bg15576")
        assert observed[0]["graph_id"] == "gid_bg15576"
        # Worker-owned SDK is closed by the task's finally.
        deadline = time.monotonic() + 2.0
        while not getattr(observed[0]["sdk"], "_t_closed", False):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        assert getattr(observed[0]["sdk"], "_t_closed", False) is True
        assert request_sdk._proj is None
    finally:
        release.set()
        request_sdk.close()
        deadline = time.monotonic() + 2.0
        while pe._BG_IN_FLIGHT and time.monotonic() < deadline:
            time.sleep(0.01)


# ── 2. hourly sweep eviction helper ─────────────────────────────────────────


class _Db:
    def select_graph(self, name):
        return SimpleNamespace(name=name)


def test_sweep_eviction_drains_over_high_water_and_is_fail_soft(monkeypatch):
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setattr(
        quota, "resolve_org_limits",
        lambda org: {"org_id": org, "tier": "pro",
                     "max_graph_storage_mb": 100})
    monkeypatch.setattr(
        backup_sweep, "_sweep_graph_list",
        lambda registry, org: [{
            "graph_id": "gid-15576", "kind": "default",
            "namespace": GRAPH, "graph_name": GRAPH,
        }])

    calls: list[dict] = []

    def _fake_pass(sdk, *, org_id, allowance_mb, stop_mb, graph_id=None,
                   dimension=None, _stats_out=None):
        calls.append({"org_id": org_id, "allowance_mb": allowance_mb,
                      "stop_mb": stop_mb, "graph_id": graph_id})
        return True

    monkeypatch.setattr(pe, "_run_org_bounded_pass", _fake_pass)

    # Below high water (115): skip the pass.
    below = pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=110.0,
        per_graph_mb={GRAPH: 110.0})
    assert below["triggered"] is False
    assert below["org_id"] == ORG
    assert below["used_mb"] == 110.0
    assert below["high_water_mb"] == pytest.approx(115.0)
    assert calls == []

    # Over high water: run one bounded pass targeting low water (85).
    over = pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0})
    assert over["triggered"] is True and over["swept"] is True
    assert over["used_mb"] == 130.0
    assert over["high_water_mb"] == pytest.approx(115.0)
    assert over["low_water_mb"] == pytest.approx(85.0)
    assert len(calls) == 1
    assert calls[0]["org_id"] == ORG
    assert calls[0]["allowance_mb"] == pytest.approx(85.0)
    assert calls[0]["stop_mb"] == pytest.approx(150.0)
    assert calls[0]["graph_id"] == "gid-15576"

    # Unarmed: None, and no pass.
    monkeypatch.delenv(pe.EVICTION_ARMED_ENV, raising=False)
    assert pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0}) is None

    # Invalid inputs / exceptions are fail-soft (None, never raise).
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    assert pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=float("nan"),
        per_graph_mb={GRAPH: 130.0}) is None
    assert pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: float("inf")}) is None

    def _boom(*_a, **_k):
        raise RuntimeError("limits exploded")

    monkeypatch.setattr(quota, "resolve_org_limits", _boom)
    assert pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0}) is None


def test_sweep_eviction_requires_live_meter(monkeypatch):
    """With TORTOISE_LIVE_GRAPH_METER=0 the sweep must not delete nodes."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "0")
    monkeypatch.setattr(
        quota, "resolve_org_limits",
        lambda org: {"org_id": org, "tier": "pro",
                     "max_graph_storage_mb": 100})
    called: list[int] = []
    monkeypatch.setattr(
        pe, "_run_org_bounded_pass", lambda *a, **k: called.append(1) or True)
    assert pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0}) is None
    assert called == []


def test_sweep_resolves_real_default_graph_id_through_production_path(monkeypatch):
    """The synthesized default row carries graph_id='default' + alias_ids.

    Run the REAL `_run_org_bounded_pass` -> `_record_graphs` ->
    `measure_org_live_storage` path (no pass monkeypatch): the sweep must
    resolve the real row id from `alias_ids` and bind the tenant to it, never
    pass the literal "default" that `_record_graphs` refuses.
    """
    from tortoise import graph_storage, supabase_control, usage_signal
    from tortoise.graph_storage import GraphStorageReading

    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setattr(
        quota, "resolve_org_limits",
        lambda org: {"org_id": org, "tier": "pro",
                     "max_graph_storage_mb": 100})
    monkeypatch.setattr(
        supabase_control, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(
        backup_sweep, "_sweep_graph_list",
        lambda registry, org: [{
            "graph_id": "default", "kind": "default",
            "namespace": GRAPH, "graph_name": GRAPH,
            "alias_ids": ["g_real15576"],
        }])

    def _fake_measure(proj, **kwargs):
        return GraphStorageReading(
            graph_name=GRAPH, total_mb=130.0, indices_mb=0.0, samples=1,
            repeats=1, readings_mb=(130.0,), min_mb=130.0, max_mb=130.0,
            spread_mb=0.0, measured_at=datetime.now(UTC).isoformat(),
            ok=True, error=None)

    monkeypatch.setattr(
        graph_storage, "measure_projection_storage", _fake_measure)
    monkeypatch.setattr(usage_signal, "refresh", lambda **kwargs: None)

    seen: list[tuple] = []
    original = pe._record_graphs

    def _spy(sdk, org_id, graph_name, graph_id, measured, deadline):
        seen.append((graph_id, getattr(sdk, "_record_tenant", None)))
        return original(sdk, org_id, graph_name, graph_id, measured, deadline)

    monkeypatch.setattr(pe, "_record_graphs", _spy)

    out = pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0})

    assert out["triggered"] is True
    assert out["swept"] is False
    assert out["refresh_needed"] is True
    assert seen, "production path did not validate the record population"
    assert all(gid == "g_real15576" for gid, _tenant in seen)
    assert all(tenant == (ORG, "g_real15576") for _gid, tenant in seen)


def test_sweep_skips_when_default_graph_id_cannot_be_resolved(monkeypatch):
    """A default row with only the literal alias is skipped, never passed."""
    from tortoise import supabase_control

    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setattr(
        quota, "resolve_org_limits",
        lambda org: {"org_id": org, "tier": "pro",
                     "max_graph_storage_mb": 100})
    monkeypatch.setattr(
        supabase_control, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(
        backup_sweep, "_sweep_graph_list",
        lambda registry, org: [{
            "graph_id": "default", "kind": "default",
            "namespace": GRAPH, "graph_name": GRAPH,
        }])
    called = []
    monkeypatch.setattr(
        pe, "_run_org_bounded_pass", lambda *a, **k: called.append(1) or True)

    out = pe.run_sweep_eviction_if_needed(
        _Db(), object(), org_id=ORG, total_mb=130.0,
        per_graph_mb={GRAPH: 130.0})
    assert out["triggered"] is True
    assert out["swept"] is False
    assert called == []


# ── 3. derived-cache copy vs non-derived copy ───────────────────────────────


def test_derived_layer_copy_is_working_set_and_non_derived_is_unchanged():
    band = next(d for d in DIMENSIONS
                if d.dimension == "graph_storage").cap_band
    hard_stop = 102 * band.refuse_at
    with pytest.raises(QuotaExceededError) as caught:
        enforce_allowances(
            _limits(max_graph_storage_mb=102),
            resource="points",
            meters={"graph_storage": _meter(329.0)},
        )
    message = str(caught.value)
    lowered = message.lower()
    for retired in ("upgrade your plan", "hard stop", "allowance reached"):
        assert retired not in lowered, (
            f"derived-cache refusal still carries retired copy {retired!r}: "
            f"{message!r}")
    assert "working-set window exceeded" in message
    assert f"eviction threshold {hard_stop:g}" in message
    assert "durable in the Postgres record" in message
    assert caught.value.resource == "graph_storage"
    assert caught.value.used == 329.0
    assert caught.value.limit == pytest.approx(hard_stop)
    assert caught.value.estimated is True

    # A non-derived dimension keeps the existing billing copy untouched.
    with pytest.raises(QuotaExceededError) as non_derived:
        enforce_allowances(
            _limits(max_extraction_tokens=100),
            resource="sessions",
            meters={"capture_extraction": lambda _org: MeterReading(
                used=1000.0, measured_at=None, estimated=False)},
        )
    other = str(non_derived.value)
    assert "Team capture_extraction allowance reached" in other
    assert "Upgrade your plan" in other
    assert non_derived.value.resource == "capture_extraction"
    assert non_derived.value.used == 1000.0
    assert non_derived.value.limit == 100.0


def test_derived_layer_copy_does_not_promise_eviction_when_unarmed(monkeypatch):
    """Unarmed eviction must not tell the tenant cold nodes are evicted."""
    monkeypatch.delenv(pe.EVICTION_ARMED_ENV, raising=False)
    monkeypatch.delenv("TORTOISE_USAGE_SIGNAL", raising=False)
    band = next(d for d in DIMENSIONS
                if d.dimension == "graph_storage").cap_band
    hard_stop = 102 * band.refuse_at
    with pytest.raises(QuotaExceededError) as caught:
        enforce_allowances(
            _limits(max_graph_storage_mb=102),
            resource="points",
            meters={"graph_storage": _meter(329.0)},
        )
    message = str(caught.value)
    lowered = message.lower()
    assert "cold nodes are automatically evicted" not in lowered
    assert "projection cache updates pause over this threshold" in lowered
    assert f"eviction threshold {hard_stop:g}" in message
    assert "durable in the Postgres record" in message
    for retired in ("upgrade your plan", "hard stop", "allowance reached"):
        assert retired not in lowered


def test_derived_layer_copy_does_not_promise_eviction_when_meter_is_off(
        monkeypatch):
    """Armed eviction with the live meter off must not promise auto-eviction."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "1")
    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "0")
    band = next(d for d in DIMENSIONS
                if d.dimension == "graph_storage").cap_band
    hard_stop = 102 * band.refuse_at
    with pytest.raises(QuotaExceededError) as caught:
        enforce_allowances(
            _limits(max_graph_storage_mb=102),
            resource="points",
            meters={"graph_storage": _meter(329.0)},
        )
    message = str(caught.value)
    lowered = message.lower()
    assert "cold nodes are automatically evicted" not in lowered
    assert "projection cache updates pause over this threshold" in lowered
    assert f"eviction threshold {hard_stop:g}" in message


def test_derived_layer_copy_does_not_promise_eviction_when_usage_signal_is_off(
        monkeypatch):
    """Armed eviction with the live meter on still must not promise
    auto-eviction when the sanctioned usage signal is disabled."""
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "1")
    monkeypatch.setenv("TORTOISE_USAGE_SIGNAL", "0")
    band = next(d for d in DIMENSIONS
                if d.dimension == "graph_storage").cap_band
    hard_stop = 102 * band.refuse_at
    with pytest.raises(QuotaExceededError) as caught:
        enforce_allowances(
            _limits(max_graph_storage_mb=102),
            resource="points",
            meters={"graph_storage": _meter(329.0)},
        )
    message = str(caught.value)
    lowered = message.lower()
    assert "cold nodes are automatically evicted" not in lowered
    assert "projection cache updates pause over this threshold" in lowered
    assert f"eviction threshold {hard_stop:g}" in message


# ── 4. #16061: over-stop background fallback & detached pass budget ─────────


def test_over_stop_schedules_background_drain_when_sync_make_room_cannot_clear():
    """#16061: an org still >= refuse_at after sync make_room schedules a
    detached background drain on both cache-fold deferral and refusal arms,
    while a recovered org (< warn_at) schedules nothing."""
    scheduled: list[tuple[str, float, float, float]] = []

    def _sched(dim, org, allowance, refuse_at, used):
        scheduled.append((dim.dimension, allowance, refuse_at, used))
        return True

    limits = _limits(max_graph_storage_mb=100)

    # A. truth_carried=True (cache-fold deferral): sync make_room cannot finish
    # inside its 4s write-door budget → returns CacheFoldDenial AND schedules bg.
    denial = enforce_allowances(
        limits, resource="points", truth_carried=True,
        meters={"graph_storage": _meter(167.0)},
        make_room=lambda *_args: False,
        schedule_bg_eviction=_sched,
    )
    assert denial is not None
    assert denial.dimension == "graph_storage"
    assert scheduled == [("graph_storage", 100.0, 150.0, 167.0)]

    # B. truth_carried=False (refusal): still schedules bg before raising.
    scheduled.clear()
    with pytest.raises(QuotaExceededError):
        enforce_allowances(
            limits, resource="points", truth_carried=False,
            meters={"graph_storage": _meter(167.0)},
            make_room=lambda *_args: False,
            schedule_bg_eviction=_sched,
        )
    assert scheduled == [("graph_storage", 100.0, 150.0, 167.0)]

    # C. Sync make_room succeeds and brings usage under warn_at (80 < 100):
    # no background eviction is scheduled.
    scheduled.clear()
    samples = iter([167.0, 80.0])

    def _shrinking_meter(_org: str) -> MeterReading:
        return _meter(next(samples))(_org)

    assert enforce_allowances(
        limits, resource="points", truth_carried=True,
        meters={"graph_storage": _shrinking_meter},
        make_room=lambda *_args: True,
        schedule_bg_eviction=_sched,
    ) is None
    assert scheduled == []


def test_detached_bounded_pass_uses_bg_budget_and_ignores_sync_cooldown(
        monkeypatch):
    """#16061: `_run_org_bounded_pass` forwards the detached background budget
    and pass limit and is not suppressed by a synchronous write-door cooldown."""
    raw_graph = SimpleNamespace(name=GRAPH)
    proj = SimpleNamespace(graph_name=GRAPH, g=raw_graph, db=object())
    sdk = SimpleNamespace(_get_proj=lambda: proj)

    seen_calls: list[dict] = []

    def _fake_run(**kwargs):
        seen_calls.append({
            "time_budget_s": kwargs["time_budget_s"],
            "max_passes": kwargs["max_passes"],
        })
        kwargs["request_refresh"]()

    monkeypatch.setattr(pe, "_run_production_pass", _fake_run)
    monkeypatch.setenv(pe.EVICTION_COOLDOWN_ENV, "30")

    # Simulate a synchronous write-door pass having just stamped cooldown.
    pe._note_attempt((ORG, GRAPH), time.monotonic(), 30.0)

    # Synchronous hook MUST still respect the 30s cooldown.
    sync_hook = pe.build_production_make_room(sdk, org_id=ORG)
    assert sync_hook(SimpleNamespace(dimension="graph_storage"),
                     ORG, 100.0, 150.0) is False
    assert seen_calls == []

    # Detached background/sweep seam MUST run despite sync cooldown, with the
    # detached default budget and pass cap.
    assert pe._run_org_bounded_pass(
        sdk, org_id=ORG, allowance_mb=85.0, stop_mb=150.0) is True
    assert seen_calls == [{
        "time_budget_s": pe.DEFAULT_BG_TIME_BUDGET_S,
        "max_passes": pe.DEFAULT_BG_PASSES,
    }]

    # Env override for detached budget is respected.
    monkeypatch.setenv(pe.BG_EVICTION_TIME_BUDGET_ENV, "45.5")
    assert pe._run_org_bounded_pass(
        sdk, org_id=ORG, allowance_mb=85.0, stop_mb=150.0) is True
    assert seen_calls[-1]["time_budget_s"] == pytest.approx(45.5)



def test_over_stop_retries_after_five_seconds(monkeypatch):
    monkeypatch.setenv(pe.EVICTION_ARMED_ENV, "1")
    monkeypatch.setenv("TORTOISE_LIVE_GRAPH_METER", "1")
    now = [1000.0]
    monkeypatch.setattr(pe.time, "monotonic", lambda: now[0])

    def finish_without_drain(*args, **kwargs):
        with pe._BG_COOLDOWN_LOCK:
            pe._BG_IN_FLIGHT.discard(ORG)
        return True

    monkeypatch.setattr(pe, "_submit_background_eviction", finish_without_drain)
    sdk = SimpleNamespace()
    options = dict(org_id=ORG, allowance_mb=100, stop_mb=150)
    assert pe.schedule_background_eviction(sdk, **options, used_mb=120)
    now[0] += 4
    assert not pe.schedule_background_eviction(sdk, **options, used_mb=150)
    now[0] += 1
    assert not pe.schedule_background_eviction(sdk, **options, used_mb=120)
    assert pe.schedule_background_eviction(sdk, **options, used_mb=150)


@pytest.mark.parametrize(
    "last_round",
    [
        {"after_mb": 85.0},
        {"reason": "reclamation plateau"},
        {"reason": "no evictable candidates"},
        {"reason": "all candidates held"},
        {"delete_unverified": True},
        {"failed": True},
        {"removed": 0},
        {"after_mb": float("nan")},
        {},  # The episode cap bounds continued progress above low water.
    ],
)
def test_background_episode_retries_only_verified_progress(monkeypatch, last_round):
    raw_graph = SimpleNamespace(name=GRAPH)
    proj = SimpleNamespace(graph_name=GRAPH, g=raw_graph, db=object())
    sdk = SimpleNamespace(_get_proj=lambda: proj)
    calls = []
    yields = []

    def run(**kwargs):
        calls.append(kwargs)
        outcome = pe._BG_ROUND_OUTCOME.round
        outcome.update(after_mb=160.0, removed=10)
        if len(calls) == 2:
            outcome.update(last_round)

    def between_rounds(seconds):
        assert not pe._lock_for((ORG, "")).locked()
        assert pe.is_bg_eviction_in_flight(ORG)
        yields.append(seconds)

    monkeypatch.setattr(pe, "_run_production_pass", run)
    monkeypatch.setattr(pe.time, "sleep", between_rounds)
    assert pe._BG_SLOTS.acquire(blocking=False)
    with pe._BG_COOLDOWN_LOCK:
        pe._BG_IN_FLIGHT.add(ORG)

    pe._background_eviction_task(sdk, ORG, 100.0, 150.0)

    rounds = 2 if last_round else 10
    assert len(calls) == rounds
    assert yields == [0.5] * (rounds - 1)
    assert not pe.is_bg_eviction_in_flight(ORG)
    assert calls[0]["batch_size"] == 1000
    assert calls[0]["scan_limit"] == 25_000


def test_in_flight_drain_skips_sync_only_for_truth_carried_writes():
    sync_calls = []
    scheduled = []

    def check(truth_carried):
        return enforce_allowances(
            _limits(max_graph_storage_mb=100), resource="points",
            truth_carried=truth_carried, meters={"graph_storage": _meter(162)},
            make_room=lambda *_: sync_calls.append(True) or False,
            schedule_bg_eviction=lambda *_: scheduled.append(True) or False,
        )

    with pe._BG_COOLDOWN_LOCK:
        pe._BG_IN_FLIGHT.add(ORG)
    assert pe.is_bg_eviction_in_flight(ORG)
    assert check(True).dimension == "graph_storage"
    assert sync_calls == []
    assert scheduled == [True]
    with pytest.raises(QuotaExceededError):
        check(False)
    assert sync_calls == [True]
