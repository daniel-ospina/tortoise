"""#18011 — Dedicated CPU offload + remaining single-flight capture-gate seams.

Covers R1-R5 from docs/plans/2027-01-01-issue-18011-capture-gate-saturation.md:
- R1: Both synchronous transcript/windowing sites run on `_CAPTURE_CPU_EXECUTOR`
  without blocking `_CAPTURE_GATE_READ_EXECUTOR` I/O probes, preserve outputs
  and 422 blank-transcript rejection, and shut down in `_dispose_capture_executor`.
- R2: `_get_current_org_supabase` stays intentionally uncoalesced so an
  overlapping Request B arriving after durable suspension resolves fresh and
  returns 403 (#308 R5).
- R3: `_carry_allowances_off_loop` coalesces per org without cross-key
  credential bleed, preserves pre-set limits and `not gated` drift checks, and
  coalesces `create_batch` `op="batch_estimate"` while preserving acceptance
  with `included_tokens=None` when allowance resolution fails.
- R4: `_check_capture_limits_off_loop` bypasses `_single_flight` when
  `"max_points"` is absent or inputs are unhashable/NaN, distinguishes absent
  `max_points` from explicit `max_points=None` in both arrival orders, runs at
  most one `make_room` eviction per burst while preserving `schedule_bg_eviction`
  and `ContextVar` isolation, preserves frozen `CacheFoldDenial`, and coalesces
  cohort cost cap, paid-cap credit pause, and graph metadata cleanly.
- R5: Cancelling one waiter never cancels the shared leader flight, and errors
  or completion remove `_GATE_FLIGHTS` entries immediately.
"""
from __future__ import annotations

import asyncio
import math
import threading
import types

import pytest
from fastapi import HTTPException
from starlette.requests import Request


def _ha():
    from tortoise import hosted_api as ha
    return ha


def _make_request(path: str = "/v1/sessions", method: str = "POST") -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("api.example.com", 443),
    }
    return Request(scope)


def _sample_conversation() -> list[dict]:
    return [
        {"role": "user", "content": "We decided to keep background jobs off the loop."},
        {"role": "assistant", "content": "Agreed: dedicated threads keep health responsive."},
    ]


# ── R1: dedicated CPU executor for both windowing/transcript sites ──────────

def test_capture_cpu_work_runs_on_dedicated_lane_without_blocking_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()

    main_thread = threading.main_thread()
    conv = _sample_conversation()
    expected_windowed = ha._capture_turn_window(conv, clip_content=True, clip_role=True)
    expected_extraction = ha._capture_extraction_window(conv, clip_content=True, clip_role=True)
    expected_transcript, expected_est = ha._session_llm_transcript(
        ha._capture_gate_window(expected_windowed)
    )
    expected_est_windowed = ha._session_extraction_estimate(
        expected_windowed, clip_content=True, clip_role=True
    )

    # Check direct helper parity + dedicated thread name prefix.
    async def _run() -> None:
        observed_threads: list[str] = []
        entered_cpu = threading.Event()
        release_cpu = threading.Event()
        orig_prepare = ha._prepare_capture_windows

        def _blocking_prepare(*args, **kwargs):
            observed_threads.append(threading.current_thread().name)
            entered_cpu.set()
            assert release_cpu.wait(timeout=5.0)
            return orig_prepare(*args, **kwargs)

        monkeypatch.setattr(ha, "_prepare_capture_windows", _blocking_prepare)
        cpu_task = asyncio.create_task(
            ha._capture_cpu_off_loop(
                ha._prepare_capture_windows, conv, clip_content=True, clip_role=True
            )
        )
        assert await asyncio.to_thread(entered_cpu.wait, 5.0)

        # While the CPU worker is occupied, _CAPTURE_GATE_READ_EXECUTOR probes still run.
        probe_thread_name = await asyncio.wait_for(
            ha._capture_gate_read_off_loop(lambda: threading.current_thread().name),
            timeout=2.0,
        )
        assert probe_thread_name.startswith("tortoise-capture-gate-read")
        release_cpu.set()
        windowed, extraction, transcript, est = await cpu_task
        assert windowed == expected_windowed
        assert extraction == expected_extraction
        assert transcript == expected_transcript
        assert est == expected_est
        assert observed_threads[0].startswith("tortoise-capture-cpu")
        assert observed_threads[0] != main_thread.name

        from tortoise import credit_ledger

        class EstimateReached(Exception):
            pass

        async def recording_allowed(_org):
            return True, None, {}

        async def probe(_org, _session_id):
            sdk = types.SimpleNamespace(_get_event_log=lambda: None, _journal_write_failures=0)
            return sdk, object(), (0, None, None, None, None)

        async def limits(*_args, **_kwargs):
            return {}, None

        estimated = []
        original_estimate = ha._session_extraction_estimate

        def estimate(turns, **kwargs):
            result = original_estimate(turns, **kwargs)
            estimated.append((turns, result, threading.current_thread().name))
            raise EstimateReached

        monkeypatch.setattr(ha, "_session_recording_allowed_off_loop", recording_allowed)
        monkeypatch.setattr(ha, "_llm_provider_available", lambda: True)
        monkeypatch.setattr(ha, "_capture_extract_enabled", lambda *_: True)
        monkeypatch.setattr(credit_ledger, "paid_cap_armed", lambda: False)
        monkeypatch.setattr(ha, "_capture_session_probe_off_loop", probe)
        monkeypatch.setattr(ha, "_capture_limits_and_pause", limits)
        monkeypatch.setattr(ha, "_session_extraction_estimate", estimate)
        org = {"org_id": "org-cpu", "graph_namespace": "org-cpu"}
        delta = expected_extraction[-1:]
        assert delta != expected_windowed
        expected_delta_est = original_estimate(delta, clip_content=True, clip_role=True)
        continuation = types.SimpleNamespace(
            plan=lambda *_args, **_kwargs: delta, complete=False, continuation=True,
            read_only=True,
        )

        async def capture(conversation):
            body = ha.SessionRequest(conversation=conversation, session_id="sess-cpu")
            return await ha._capture_session_impl(body, None, org, slot=None)

        for work, expected_turns, expected_estimate in (
            (None, expected_windowed, expected_est_windowed),
            (continuation, delta, expected_delta_est),
        ):
            monkeypatch.setattr(ha._checkpoint, "current", lambda work=work: work)
            observed_threads.clear()
            with pytest.raises(EstimateReached):
                await capture(conv)
            assert len(observed_threads) == 1
            assert observed_threads[0].startswith("tortoise-capture-cpu")
            turns, result, thread = estimated.pop()
            assert turns == expected_turns
            assert result == expected_estimate
            assert thread.startswith("tortoise-capture-cpu")

        with pytest.raises(HTTPException) as blank:
            await capture([{"role": "user", "content": "   "}])
        assert blank.value.status_code == 422

    asyncio.run(_run())

    # _dispose_capture_executor shuts down _CAPTURE_CPU_EXECUTOR without poisoning other tests.
    shutdown_calls: list[dict] = []

    class _FakeExec:
        def shutdown(self, **kwargs):
            shutdown_calls.append(kwargs)

    class _NoopExec:
        def shutdown(self, **_kwargs):
            pass

    for _exec_name in (
        "_CAPTURE_EXECUTOR",
        "_CAPTURE_VOCAB_EXECUTOR",
        "_CAPTURE_WRITE_EXECUTOR",
        "_ONBOARDING_WRITE_EXECUTOR",
        "_WEBSITE_SEED_EXECUTOR",
        "_AUDIT_EXECUTOR",
        "_METERING_EXECUTOR",
        "_INTERACTIVE_WRITE_EXECUTOR",
        "_SESSION_COMMIT_EXECUTOR",
        "_DOCUMENT_INGEST_EXECUTOR",
        "_CAPTURE_REFUSAL_EXECUTOR",
        "_CAPTURE_GATE_EXECUTOR",
        "_CAPTURE_GATE_READ_EXECUTOR",
        "_CAPTURE_INTAKE_EXECUTOR",
    ):
        monkeypatch.setattr(ha, _exec_name, _NoopExec())
    monkeypatch.setattr(ha, "_CAPTURE_CPU_EXECUTOR", _FakeExec())
    ha._dispose_capture_executor()
    assert shutdown_calls == [{"wait": False, "cancel_futures": True}]


# ── R2: REST resolve_api_key stays fresh across overlapping suspension ──────

def test_resolve_api_key_preserves_rest_suspension_freshness_on_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()
    from tortoise import supabase_control

    suspended = {"flag": False}
    req_a_entered = threading.Event()
    release_req_a = threading.Event()
    req_b_done = threading.Event()
    calls: list[int] = []
    lock = threading.Lock()

    def _fake_resolve(_cp, _token):
        with lock:
            calls.append(1)
            n = len(calls)
        if n == 1:
            req_a_entered.set()
            assert release_req_a.wait(timeout=5.0)
            return {
                "org_id": "org-overlap",
                "tier": "pro",
                "key_id": "k1",
                "suspended_at": None,
            }
        val = {
            "org_id": "org-overlap",
            "tier": "pro",
            "key_id": "k1",
            "suspended_at": "2027-01-02T00:00:00Z" if suspended["flag"] else None,
        }
        req_b_done.set()
        return val

    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: object())
    monkeypatch.setattr(supabase_control, "resolve_api_key", _fake_resolve)
    monkeypatch.setattr(supabase_control, "update_last_used", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "first_api_call_pending", lambda _org_id: False)
    monkeypatch.setattr(ha, "last_used_due", lambda _kid: False)

    async def _noop_async(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_abuse_post_auth", _noop_async)
    monkeypatch.setattr(ha, "_bind_http_ep_visibility_async", _noop_async)

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        task_a = asyncio.create_task(
            ha._get_current_org_supabase(_make_request(), "tok-overlap")
        )
        assert await asyncio.to_thread(req_a_entered.wait, 5.0)
        # Durable suspension happens while A is still in flight.
        suspended["flag"] = True
        task_b = asyncio.create_task(
            ha._get_current_org_supabase(_make_request(), "tok-overlap")
        )
        # B MUST finish its own fresh lookup BEFORE A is released and return 403.
        assert await asyncio.to_thread(req_b_done.wait, 5.0)
        with pytest.raises(HTTPException) as excinfo:
            await task_b
        assert excinfo.value.status_code == 403
        release_req_a.set()
        res_a = await task_a
        assert res_a["org_id"] == "org-overlap"
        assert len(calls) == 2

    asyncio.run(_run())


# ── R3: _carry_allowances_off_loop coalesces without cross-key bleed ────────

def test_carry_allowances_off_loop_coalesces_org_without_cross_key_bleed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()
    from tortoise import allowance_gate, supabase_control
    from tortoise.quota import QuotaCheckError

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    calls: list[dict] = []
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    fail_mode = {"on": False}

    def _fake_carry(org: dict, resource: str):
        with lock:
            calls.append({"org": dict(org), "resource": resource})
            first = len(calls) == 1
        if resource == "not_a_gated_resource":
            return dict(org)
        if first:
            started.set()
            assert release.wait(timeout=5.0)
        if fail_mode["on"]:
            raise QuotaCheckError("ledger down")
        out = dict(org)
        out[allowance_gate.ALLOWANCE_KEYS["graph_storage"]] = 75
        out[allowance_gate.ALLOWANCE_KEYS["postgres_storage"]] = 1024
        out[allowance_gate.ALLOWANCE_KEYS["capture_extraction"]] = 500_000
        return out

    monkeypatch.setattr(ha, "_carry_allowances", _fake_carry)

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        org_a = {
            "org_id": "org-1",
            "graph_id": "g-alpha",
            "actor_user_id": "user-a",
            allowance_gate.ALLOWANCE_KEYS["graph_storage"]: 999,
        }
        org_b = {
            "org_id": "org-1",
            "graph_id": "g-beta",
            "actor_user_id": "user-b",
        }
        t_a = asyncio.create_task(ha._carry_allowances_off_loop(org_a, "sessions"))
        t_b = asyncio.create_task(ha._carry_allowances_off_loop(org_b, "sessions"))
        assert await asyncio.to_thread(started.wait, 5.0)
        release.set()
        res_a, res_b = await asyncio.gather(t_a, t_b)

        assert len(calls) == 1, f"expected 1 coalesced carry read, got {len(calls)}"
        assert calls[0]["org"] == {"org_id": "org-1"}
        assert res_a["graph_id"] == "g-alpha"
        assert res_a["actor_user_id"] == "user-a"
        assert res_a[allowance_gate.ALLOWANCE_KEYS["graph_storage"]] == 999
        assert res_a[allowance_gate.ALLOWANCE_KEYS["postgres_storage"]] == 1024
        assert res_a[allowance_gate.CARRIED_MARKER_KEY] is True
        assert res_b["graph_id"] == "g-beta"
        assert res_b["actor_user_id"] == "user-b"
        assert res_b[allowance_gate.ALLOWANCE_KEYS["graph_storage"]] == 75
        assert res_b[allowance_gate.ALLOWANCE_KEYS["capture_extraction"]] == 500_000
        assert res_b[allowance_gate.CARRIED_MARKER_KEY] is True

        # `not gated` still calls _carry_allowances directly without pooling:
        # the caller's full org (not the stripped org-only probe) reaches the
        # resolver and `_single_flight` is never entered.
        calls.clear()
        sf_calls = 0
        orig_sf = ha._single_flight

        async def _spy_sf(key, factory):
            nonlocal sf_calls
            sf_calls += 1
            return await orig_sf(key, factory)

        with monkeypatch.context() as mp:
            mp.setattr(ha, "_single_flight", _spy_sf)
            res_ng = await ha._carry_allowances_off_loop(
                {"org_id": "org-1", "tier": "pro"}, "not_a_gated_resource")
        assert sf_calls == 0, "not gated must not enter _single_flight"
        assert len(calls) == 1
        assert calls[0]["org"] == {"org_id": "org-1", "tier": "pro"}
        assert res_ng[allowance_gate.CARRIED_MARKER_KEY] is True

        # Error propagates and clears flight.
        calls.clear()
        started.clear()
        release.clear()
        fail_mode["on"] = True
        t1 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-1"}, "sessions", op="batch_estimate")
        )
        t2 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-1"}, "sessions", op="batch_estimate")
        )
        assert await asyncio.to_thread(started.wait, 5.0)
        release.set()
        for t in (t1, t2):
            with pytest.raises(HTTPException) as excinfo:
                await t
            assert excinfo.value.status_code == 500
        assert len(calls) == 1
        assert not ha._GATE_FLIGHTS.get(asyncio.get_running_loop())

        # Next call retries cleanly (no negative cache).
        fail_mode["on"] = False
        calls.clear()
        started.clear()
        release.set()
        res_ok = await ha._carry_allowances_off_loop(
            {"org_id": "org-1"}, "sessions", op="batch_estimate"
        )
        assert len(calls) == 1
        assert res_ok[allowance_gate.ALLOWANCE_KEYS["capture_extraction"]] == 500_000

    asyncio.run(_run())

    # Verify create_batch coalesces op="batch_estimate" and preserves included_tokens=None on error.
    async def _run_batch_fallback() -> None:
        ha._reset_gate_flights_for_tests()
        batch_calls: list[int] = []
        b_started = threading.Event()
        b_release = threading.Event()

        def _boom_carry(org: dict, resource: str):
            batch_calls.append(1)
            if len(batch_calls) == 1:
                b_started.set()
                assert b_release.wait(timeout=5.0)
            raise QuotaCheckError("allowance unreadable")

        monkeypatch.setattr(ha, "_carry_allowances", _boom_carry)
        monkeypatch.setattr(ha, "_require_scope", lambda *_a, **_kw: None)
        monkeypatch.setattr(ha, "_reject_graph_bound_org_surface", lambda *_a, **_kw: None)

        from tortoise import batch_ingest, metering
        captured_estimates: list[dict] = []
        monkeypatch.setattr(metering, "get_capture_usage", lambda *_a, **_kw: {"capture_tokens_total": 0, "measured": True})
        monkeypatch.setattr(ha, "_batch_store_for", lambda _org: object())
        def _noop_drain(*_a, **_kw):
            return None
        monkeypatch.setattr(ha, "_drain_batch", _noop_drain)
        monkeypatch.setattr(ha, "_batch_retry_enqueue", lambda *_a, **_kw: None)

        class _FakeCoord:
            def __init__(self, _store):
                pass

            def submit(self, org_id, refs, **kw):
                est_copy = dict(kw.get("estimate") or {})
                captured_estimates.append(est_copy)
                batch = types.SimpleNamespace(
                    batch_id=f"b-{len(captured_estimates)}",
                    org_id=org_id,
                    state=batch_ingest.BatchState.ACCEPTED,
                    status="accepted",
                    item_count=len(refs),
                    corpus_name=kw.get("corpus_name") or "",
                    created_at="2027-01-01T00:00:00Z",
                    estimate=est_copy,
                    as_dict=lambda: {
                        "batch_id": f"b-{len(captured_estimates)}",
                        "status": "accepted",
                        "estimate": est_copy,
                    },
                )
                return batch, []

        monkeypatch.setattr(batch_ingest, "BatchCoordinator", _FakeCoord)
        req = ha.BatchRequest(items=[ha.BatchItemRequest(ref="docs/a.md")])
        org_batch = {"org_id": "org-batch", "scopes": ["graphs:write"]}
        # Two concurrent create_batch calls coalesce op="batch_estimate" and
        # still accept with included_tokens=None when allowance resolution fails.
        t1 = asyncio.create_task(ha.create_batch(req, org=org_batch))
        t2 = asyncio.create_task(ha.create_batch(req, org=org_batch))
        assert await asyncio.to_thread(b_started.wait, 5.0)
        b_release.set()
        res1, res2 = await asyncio.gather(t1, t2)
        assert len(batch_calls) == 1
        assert len(captured_estimates) == 2
        assert all(est.get("included_tokens") is None for est in captured_estimates)
        assert res1["estimate"]["included_tokens"] is None
        assert res2["estimate"]["included_tokens"] is None

    asyncio.run(_run_batch_fallback())


# ── R4: capture limits (presence bypass, eviction, ContextVar), cohort, credit, metadata ──

def test_capture_limits_cohort_credit_and_metadata_single_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()
    from tortoise import allowance_gate, cohort_cost, credit_ledger, supabase_control
    from tortoise.allowance_gate import CARRIED_MARKER_KEY, CacheFoldDenial

    # 1. Capture limits: absent max_points vs explicit max_points=None in BOTH arrival orders.
    for first_missing in (True, False):
        async def _run_presence(missing_first: bool = first_missing) -> None:
            ha._reset_gate_flights_for_tests()
            limit_calls: list[dict] = []
            started = threading.Event()
            release = threading.Event()
            lock = threading.Lock()
            denial = CacheFoldDenial(
                dimension="graph_storage", used=120.0, limit=100.0,
                allowance=75.0, estimated=False, detail="over cap",
            )

            unlim_calls = 0

            def _fake_limits(carried: dict, *, sdk=None, truth_carried: bool = False):
                nonlocal unlim_calls
                with lock:
                    limit_calls.append(dict(carried))
                    if "max_points" not in carried:
                        raise HTTPException(
                            status_code=500,
                            detail="team limits missing max_points for resource 'points'",
                        )
                    unlim_calls += 1
                    is_first_unlim = unlim_calls == 1
                if is_first_unlim:
                    started.set()
                    assert release.wait(timeout=5.0)
                allowance_gate.restore_published_cache_fold_denial(denial)
                return denial

            sf_keys: list[tuple] = []
            orig_sf = ha._single_flight

            async def _spy_sf(key, factory):
                sf_keys.append(key)
                return await orig_sf(key, factory)

            with monkeypatch.context() as mp:
                mp.setattr(ha, "_check_capture_limits", _fake_limits)
                mp.setattr(ha, "_single_flight", _spy_sf)
                org_missing = {"org_id": "org-p", CARRIED_MARKER_KEY: True}
                org_unlimited = {
                    "org_id": "org-p", "max_points": None, CARRIED_MARKER_KEY: True,
                }
                if missing_first:
                    t_miss = asyncio.create_task(ha._check_capture_limits_off_loop(org_missing))
                    t_unlim_a = asyncio.create_task(ha._check_capture_limits_off_loop(org_unlimited))
                    t_unlim_b = asyncio.create_task(ha._check_capture_limits_off_loop(org_unlimited))
                else:
                    t_unlim_a = asyncio.create_task(ha._check_capture_limits_off_loop(org_unlimited))
                    t_unlim_b = asyncio.create_task(ha._check_capture_limits_off_loop(org_unlimited))
                    t_miss = asyncio.create_task(ha._check_capture_limits_off_loop(org_missing))
                await asyncio.to_thread(started.wait, 5.0)
                release.set()
                with pytest.raises(HTTPException) as exc_miss:
                    await t_miss
                assert exc_miss.value.status_code == 500
                d_a, d_b = await asyncio.gather(t_unlim_a, t_unlim_b)
                assert d_a == denial and d_b == denial
                for returned_denial in (d_a, d_b):
                    with pytest.raises(AttributeError):
                        returned_denial.dimension = "changed"
            # Exactly 1 missing-max_points execution (bypassed _single_flight) + 1 coalesced unlimited execution.
            assert len(sf_keys) == 2, f"missing max_points must bypass _single_flight, got {len(sf_keys)} keys: {sf_keys}"
            assert len(limit_calls) == 2
            assert allowance_gate.cache_fold_denial() is None

        asyncio.run(_run_presence())

    # 2. Unhashable / NaN inputs bypass _single_flight safely.
    async def _run_malformed() -> None:
        ha._reset_gate_flights_for_tests()
        calls = 0

        def _boom_malformed(carried: dict, *, sdk=None, truth_carried: bool = False):
            nonlocal calls
            calls += 1
            raise HTTPException(status_code=500, detail="bad limit")

        sf_calls: list[tuple] = []
        orig_sf = ha._single_flight

        async def _spy_sf(key, factory):
            sf_calls.append(key)
            return await orig_sf(key, factory)

        with monkeypatch.context() as mp:
            mp.setattr(ha, "_check_capture_limits", _boom_malformed)
            mp.setattr(ha, "_single_flight", _spy_sf)
            for bad in ({"nested": 1}, math.nan):
                with pytest.raises(HTTPException) as excinfo:
                    await ha._check_capture_limits_off_loop({
                        "org_id": "org-bad", "max_points": bad, CARRIED_MARKER_KEY: True,
                    })
                assert excinfo.value.status_code == 500
        assert calls == 2
        assert sf_calls == [], f"malformed limits must bypass _single_flight, got {sf_calls}"

    asyncio.run(_run_malformed())

    # 3. Cohort cost cap coalesces on _CAPTURE_GATE_EXECUTOR & propagates CohortCostCapExceeded.
    async def _run_cohort() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[str] = []
        started = threading.Event()
        release = threading.Event()

        def _fake_cohort(org):
            calls.append(threading.current_thread().name)
            if len(calls) == 1:
                started.set()
                assert release.wait(timeout=5.0)
            raise cohort_cost.CohortCostCapExceeded(
                "cohort cap reached",
                detail={"cohort_since": "2027-01-01T00:00:00Z", "spent_usd": 10.0, "cap_usd": 5.0},
            )

        monkeypatch.setattr(cohort_cost, "enforce_cohort_cost_cap", _fake_cohort)
        t1 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c"}))
        t2 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c"}))
        assert await asyncio.to_thread(started.wait, 5.0)
        release.set()
        for t in (t1, t2):
            with pytest.raises(cohort_cost.CohortCostCapExceeded):
                await t
        assert len(calls) == 1
        # The cohort cap is an unbounded await: it must sit on the gate lane, never
        # on the gate-read pool or the 1-worker capture-CPU lane that windowing needs
        # (#18011 R4). The trailing underscore pins the exact executor: the gate-read
        # pool's `tortoise-capture-gate-read_*` threads do not match.
        assert calls[0].startswith("tortoise-capture-gate_"), calls
        assert not ha._GATE_FLIGHTS.get(asyncio.get_running_loop())

    asyncio.run(_run_cohort())

    # 4. Paid-cap credit pause coalesces cleanly.
    async def _run_credit() -> None:
        ha._reset_gate_flights_for_tests()
        calls = 0
        started = threading.Event()
        release = threading.Event()

        def _fake_credit(_org_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                assert release.wait(timeout=5.0)
            return "cap"

        monkeypatch.setattr(credit_ledger, "check_paid_capture", _fake_credit)
        t1 = asyncio.create_task(ha._check_paid_capture_off_loop("org-cr"))
        t2 = asyncio.create_task(ha._check_paid_capture_off_loop("org-cr"))
        assert await asyncio.to_thread(started.wait, 5.0)
        release.set()
        assert await asyncio.gather(t1, t2) == ["cap", "cap"]
        assert calls == 1

    asyncio.run(_run_credit())

    # 5. Graph metadata coalesces and returns deep-copied list[dict].
    async def _run_metadata() -> None:
        ha._reset_gate_flights_for_tests()
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        calls = 0
        started = threading.Event()
        release = threading.Event()

        def _fake_meta(_org_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                assert release.wait(timeout=5.0)
            return [{"graph_id": "g1", "tags": ["a"]}]

        monkeypatch.setattr(ha, "_graph_list_for", _fake_meta)
        t1 = asyncio.create_task(ha._offload_graph_metadata("org-m", op="narrow"))
        t2 = asyncio.create_task(ha._offload_graph_metadata("org-m", op="narrow"))
        assert await asyncio.to_thread(started.wait, 5.0)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert calls == 1
        assert r1 == r2
        r1[0]["tags"].append("mutated")
        assert r2[0]["tags"] == ["a"]

    asyncio.run(_run_metadata())


# ── R5: shielded waiters + cleanup on error across new seams ────────────────

def test_new_single_flight_seams_shield_waiters_and_clear_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()
    from tortoise import credit_ledger

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def _fake_credit(_org_id):
            nonlocal calls
            calls += 1
            started.set()
            assert release.wait(timeout=5.0)
            return "ok"

        monkeypatch.setattr(credit_ledger, "check_paid_capture", _fake_credit)
        first = asyncio.create_task(ha._check_paid_capture_off_loop("org-sh"))
        assert await asyncio.to_thread(started.wait, 5.0)
        second = asyncio.create_task(ha._check_paid_capture_off_loop("org-sh"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == "ok"
        assert calls == 1
        await asyncio.sleep(0)
        assert not ha._GATE_FLIGHTS.get(asyncio.get_running_loop())

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("label", "org_a", "org_b", "kw_a", "kw_b"),
    [
        (
            "max_points_value",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 200},
            {},
            {},
        ),
        (
            "max_points_int_vs_bool",
            {"org_id": "org-k", "max_points": 1},
            {"org_id": "org-k", "max_points": True},
            {},
            {},
        ),
        (
            "max_points_int_vs_float",
            {"org_id": "org-k", "max_points": 1},
            {"org_id": "org-k", "max_points": 1.0},
            {},
            {},
        ),
        (
            "max_graph_storage_mb_value",
            {"org_id": "org-k", "max_points": 100, "max_graph_storage_mb": 75},
            {"org_id": "org-k", "max_points": 100, "max_graph_storage_mb": 100},
            {},
            {},
        ),
        (
            "max_graph_storage_mb_absent_vs_none",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100, "max_graph_storage_mb": None},
            {},
            {},
        ),
        (
            "max_graph_storage_mb_int_vs_float",
            {"org_id": "org-k", "max_points": 100, "max_graph_storage_mb": 75},
            {"org_id": "org-k", "max_points": 100, "max_graph_storage_mb": 75.0},
            {},
            {},
        ),
        (
            "max_postgres_storage_bytes_value",
            {"org_id": "org-k", "max_points": 100, "max_postgres_storage_bytes": 1024},
            {"org_id": "org-k", "max_points": 100, "max_postgres_storage_bytes": 2048},
            {},
            {},
        ),
        (
            "max_postgres_storage_bytes_absent_vs_none",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100, "max_postgres_storage_bytes": None},
            {},
            {},
        ),
        (
            "tier_value",
            {"org_id": "org-k", "max_points": 100, "tier": "pro"},
            {"org_id": "org-k", "max_points": 100, "tier": "team"},
            {},
            {},
        ),
        (
            "tier_absent_vs_none",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100, "tier": None},
            {},
            {},
        ),
        (
            "monthly_value",
            {"org_id": "org-k", "max_points": 100, "_extraction_is_monthly": True},
            {"org_id": "org-k", "max_points": 100, "_extraction_is_monthly": False},
            {},
            {},
        ),
        (
            "monthly_absent_vs_none",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100, "_extraction_is_monthly": None},
            {},
            {},
        ),
        (
            "truth_carried",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100},
            {"truth_carried": False},
            {"truth_carried": True},
        ),
        (
            "sdk_graph_identity",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100},
            {"sdk": types.SimpleNamespace(_namespace="ns-a")},
            {"sdk": types.SimpleNamespace(_namespace="ns-b")},
        ),
        (
            "op",
            {"org_id": "org-k", "max_points": 100},
            {"org_id": "org-k", "max_points": 100},
            {"op": "op-a"},
            {"op": "op-b"},
        ),
    ],
)
def test_capture_limits_flight_key_isolates_every_effective_dimension(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    org_a: dict,
    org_b: dict,
    kw_a: dict,
    kw_b: dict,
) -> None:
    ha = _ha()
    from tortoise.allowance_gate import CARRIED_MARKER_KEY

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        barrier = threading.Barrier(2, timeout=3.0)
        calls: list[tuple[dict, bool, object]] = []
        lock = threading.Lock()

        def _fake_limits(carried: dict, *, sdk=None, truth_carried: bool = False):
            # Both calls must enter independently and concurrently; if they
            # coalesce onto one flight, the barrier breaks with BrokenBarrierError.
            barrier.wait()
            with lock:
                calls.append((dict(carried), truth_carried, getattr(sdk, "_namespace", None)))
                return {
                    "carried": {k: (type(v).__name__, v) for k, v in carried.items()},
                    "truth_carried": truth_carried,
                    "ns": getattr(sdk, "_namespace", None),
                }

        monkeypatch.setattr(ha, "_check_capture_limits", _fake_limits)
        a = {**org_a, CARRIED_MARKER_KEY: True}
        b = {**org_b, CARRIED_MARKER_KEY: True}
        res_a, res_b = await asyncio.wait_for(
            asyncio.gather(
                ha._check_capture_limits_off_loop(a, **kw_a),
                ha._check_capture_limits_off_loop(b, **kw_b),
            ),
            timeout=5.0,
        )
        assert len(calls) == 2, f"{label}: expected 2 independent calls, got {len(calls)}"
        if label != "op":
            assert res_a != res_b, f"{label}: distinct inputs received identical answer"

    asyncio.run(_run())


def test_capture_limits_real_gate_path_makes_room_and_schedules_bg_eviction_once_per_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 wiring pin: the REAL `_check_capture_limits -> enforce_capture_limits`
    path passes the armed `make_room` / `schedule_bg_eviction` hooks through and a
    coalesced burst runs them at most once."""
    ha = _ha()
    from datetime import UTC, datetime

    from tortoise import quota
    from tortoise.allowance_gate import CARRIED_MARKER_KEY, MeterReading

    ha._reset_gate_flights_for_tests()
    make_room_calls: list[str] = []
    bg_evict_calls: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def _over_cap_reading(_org):
        return MeterReading(
            used=200.0, measured_at=datetime.now(UTC).isoformat(),
            estimated=True, note="over cap",
        )

    def _make_room(dim, org_id, allowance, refuse_at):
        make_room_calls.append(org_id)
        started.set()
        assert release.wait(timeout=5.0)
        return False

    def _schedule_bg(dim, org_id, allowance, refuse_at, used):
        bg_evict_calls.append(org_id)
        return True

    monkeypatch.setattr(
        quota, "_graph_storage_write_seams",
        lambda _sdk, _org_id: ({"graph_storage": _over_cap_reading}, _make_room))
    monkeypatch.setattr(
        quota, "_graph_storage_bg_scheduler",
        lambda _sdk, _org_id: _schedule_bg)

    async def _run() -> None:
        org = {"org_id": "org-real-evict", "max_points": None,
               "max_graph_storage_mb": 100, CARRIED_MARKER_KEY: True}
        t1 = asyncio.create_task(ha._check_capture_limits_off_loop(
            org, sdk=object(), truth_carried=True))
        assert await asyncio.to_thread(started.wait, 5.0)
        t2 = asyncio.create_task(ha._check_capture_limits_off_loop(
            org, sdk=object(), truth_carried=True))
        await asyncio.sleep(0.05)  # let the second caller join the same flight
        release.set()
        d1, d2 = await asyncio.gather(t1, t2)
        assert d1 is not None and d2 == d1
        assert d1.dimension == "graph_storage"
        for returned_denial in (d1, d2):
            with pytest.raises(AttributeError):
                returned_denial.dimension = "changed"

    asyncio.run(_run())
    assert make_room_calls == ["org-real-evict"]
    assert bg_evict_calls == ["org-real-evict"]


def test_new_single_flight_seams_key_isolation_and_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _ha()
    from tortoise import cohort_cost, credit_ledger, metering, supabase_control
    from tortoise.allowance_gate import ALLOWANCE_KEYS, CARRIED_MARKER_KEY

    # 1. Cohort cost cap isolates org, env caps and the selfhost flag; a
    #    falsy org_id bypasses coalescing and keeps the original org dict.
    async def _run_cohort_keys() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[str] = []
        gate = threading.Event()
        release = threading.Event()

        def _fake_cohort(org):
            calls.append(str((org or {}).get("org_id")))
            if not gate.is_set():
                gate.set()
                assert release.wait(timeout=5.0)
            return None

        monkeypatch.setattr(cohort_cost, "enforce_cohort_cost_cap", _fake_cohort)
        monkeypatch.setenv(cohort_cost.CAP_ENV, "5")
        monkeypatch.setenv(cohort_cost.SINCE_ENV, "2027-01-01")
        monkeypatch.setattr(metering, "_selfhost_transport_active", lambda: False)

        # Distinct orgs do not share a flight.
        t1 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c1"}))
        t2 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c2"}))
        assert await asyncio.to_thread(gate.wait, 5.0)
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(t1, t2)
        assert sorted(calls) == ["org-c1", "org-c2"]

        # Same org, different CAP_ENV does not share a flight.
        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c3"}))
        assert await asyncio.to_thread(gate.wait, 5.0)
        monkeypatch.setenv(cohort_cost.CAP_ENV, "9")
        t2 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c3"}))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(t1, t2)
        assert calls == ["org-c3", "org-c3"]

        # Same org + CAP_ENV, different SINCE_ENV does not share a flight.
        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c5"}))
        assert await asyncio.to_thread(gate.wait, 5.0)
        monkeypatch.setenv(cohort_cost.SINCE_ENV, "2027-02-01")
        t2 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c5"}))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(t1, t2)
        assert calls == ["org-c5", "org-c5"]

        # Same org + env, selfhost flag flip does not share a flight.
        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c4"}))
        assert await asyncio.to_thread(gate.wait, 5.0)
        monkeypatch.setattr(metering, "_selfhost_transport_active", lambda: True)
        t2 = asyncio.create_task(ha._capture_enforce_cohort_cost_cap({"org_id": "org-c4"}))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(t1, t2)
        assert calls == ["org-c4", "org-c4"]

        # Falsy org_id bypasses coalescing and hands the ORIGINAL org dict
        # through: two concurrent org-less calls must both execute (a shared
        # flight would break the barrier) and each sees its own dict object.
        monkeypatch.setattr(metering, "_selfhost_transport_active", lambda: False)
        barrier = threading.Barrier(2, timeout=3.0)
        seen_orgs: list[dict] = []
        lock = threading.Lock()

        def _capture_org(org):
            barrier.wait()
            with lock:
                seen_orgs.append(org)
            return None

        monkeypatch.setattr(cohort_cost, "enforce_cohort_cost_cap", _capture_org)
        org_ng_a = {"org_id": "", "tier": "pro", "marker": "a"}
        org_ng_b = {"org_id": "", "tier": "team", "marker": "b"}
        await asyncio.wait_for(
            asyncio.gather(
                ha._capture_enforce_cohort_cost_cap(org_ng_a),
                ha._capture_enforce_cohort_cost_cap(org_ng_b),
            ),
            timeout=5.0,
        )
        assert len(seen_orgs) == 2
        assert any(o is org_ng_a for o in seen_orgs), "org-less call must pass the original dict"
        assert any(o is org_ng_b for o in seen_orgs), "org-less call must pass the original dict"

    asyncio.run(_run_cohort_keys())

    # 2. Paid-cap credit check isolates org_id and clears the flight on error.
    async def _run_credit_keys() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[str] = []
        gate = threading.Event()
        release = threading.Event()

        def _fake_credit(org_id):
            calls.append(org_id)
            if len(calls) == 1:
                gate.set()
                assert release.wait(timeout=5.0)
            return "cap"

        monkeypatch.setattr(credit_ledger, "check_paid_capture", _fake_credit)
        t1 = asyncio.create_task(ha._check_paid_capture_off_loop("org-cr1"))
        t2 = asyncio.create_task(ha._check_paid_capture_off_loop("org-cr2"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        release.set()
        assert await asyncio.gather(t1, t2) == ["cap", "cap"]
        assert sorted(calls) == ["org-cr1", "org-cr2"]

        def _boom_credit(_org_id):
            raise RuntimeError("credit store down")

        monkeypatch.setattr(credit_ledger, "check_paid_capture", _boom_credit)
        with pytest.raises(RuntimeError):
            await ha._check_paid_capture_off_loop("org-cr3")
        assert not ha._GATE_FLIGHTS.get(asyncio.get_running_loop())

    asyncio.run(_run_credit_keys())

    # 3. Graph metadata isolates hosted mode and op; the registry branch runs.
    async def _run_metadata_keys() -> None:
        ha._reset_gate_flights_for_tests()
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
        calls: list[str] = []
        gate = threading.Event()
        release = threading.Event()

        def _fake_registry(org_id):
            calls.append(org_id)
            if len(calls) == 1:
                gate.set()
                assert release.wait(timeout=5.0)
            return [{"graph_id": f"reg-{org_id}"}]

        monkeypatch.setattr(ha, "_registry_graph_list", _fake_registry)
        t1 = asyncio.create_task(ha._offload_graph_metadata("org-r", op="narrow"))
        t2 = asyncio.create_task(ha._offload_graph_metadata("org-r", op="narrow"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert r1 == r2 == [{"graph_id": "reg-org-r"}]
        assert calls == ["org-r"]

        # Distinct op does not share the flight.
        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._offload_graph_metadata("org-r", op="narrow"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        t2 = asyncio.create_task(ha._offload_graph_metadata("org-r", op="other"))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(t1, t2)
        assert calls == ["org-r", "org-r"]

        calls.clear()
        gate.clear()
        release.clear()
        registry_read = asyncio.create_task(ha._offload_graph_metadata("org-r", op="narrow"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        hosted_calls: list[str] = []

        def hosted_list(org_id):
            hosted_calls.append(org_id)
            return [{"graph_id": f"hosted-{org_id}"}]

        monkeypatch.setattr(ha, "_graph_list_for", hosted_list)
        try:
            hosted_result = await asyncio.wait_for(
                ha._offload_graph_metadata("org-r", op="narrow"), timeout=2.0,
            )
        finally:
            release.set()
            registry_result = await registry_read

        assert registry_result == [{"graph_id": "reg-org-r"}]
        assert hosted_result == [{"graph_id": "hosted-org-r"}]
        assert calls == hosted_calls == ["org-r"]

        # Distinct orgs do not share a flight: a tenant always receives its own
        # metadata, even while another tenant's read is in flight.
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
        calls.clear()
        gate.clear()
        release.clear()

        def _fake_registry_tenant(org_id):
            calls.append(org_id)
            if org_id == "org-r1" and not gate.is_set():
                gate.set()
                assert release.wait(timeout=5.0)
            return [{"graph_id": f"reg-{org_id}"}]

        monkeypatch.setattr(ha, "_registry_graph_list", _fake_registry_tenant)
        t1 = asyncio.create_task(ha._offload_graph_metadata("org-r1", op="narrow"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        t2 = asyncio.create_task(ha._offload_graph_metadata("org-r2", op="narrow"))
        r2 = await asyncio.wait_for(t2, timeout=2.0)
        release.set()
        r1 = await t1
        assert r1 == [{"graph_id": "reg-org-r1"}]
        assert r2 == [{"graph_id": "reg-org-r2"}]
        assert sorted(calls) == ["org-r1", "org-r2"]

    asyncio.run(_run_metadata_keys())

    # 4. Allowance carry coalesces on the registry (hosted=False) branch too.
    async def _run_carry_registry() -> None:
        ha._reset_gate_flights_for_tests()
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
        calls: list[dict] = []
        gate = threading.Event()
        release = threading.Event()

        def _fake_carry(org, resource):
            calls.append({"org": dict(org), "resource": resource})
            if len(calls) == 1:
                gate.set()
                assert release.wait(timeout=5.0)
            return {"org_id": org["org_id"],
                    ALLOWANCE_KEYS["graph_storage"]: 75,
                    ALLOWANCE_KEYS["postgres_storage"]: 1024,
                    ALLOWANCE_KEYS["capture_extraction"]: 500_000}

        monkeypatch.setattr(ha, "_carry_allowances", _fake_carry)
        # Distinct caller-local fields: if the coalesced registry probe forwarded
        # the leader's full dictionary instead of the org-only probe, `calls[0]`
        # would carry them and the equality below would fail.
        org_a = {"org_id": "org-reg", "graph_id": "g-reg-a", "actor_user_id": "user-reg-a"}
        org_b = {"org_id": "org-reg", "graph_id": "g-reg-b", "actor_user_id": "user-reg-b"}
        t1 = asyncio.create_task(ha._carry_allowances_off_loop(org_a, "sessions"))
        t2 = asyncio.create_task(ha._carry_allowances_off_loop(org_b, "sessions"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        release.set()
        a, b = await asyncio.gather(t1, t2)
        assert len(calls) == 1 and calls[0]["org"] == {"org_id": "org-reg"}
        assert a["graph_id"] == "g-reg-a" and a["actor_user_id"] == "user-reg-a"
        assert b["graph_id"] == "g-reg-b" and b["actor_user_id"] == "user-reg-b"
        assert a[ALLOWANCE_KEYS["graph_storage"]] == 75
        assert b[ALLOWANCE_KEYS["capture_extraction"]] == 500_000
        assert a[CARRIED_MARKER_KEY] is True and b[CARRIED_MARKER_KEY] is True

    asyncio.run(_run_carry_registry())

    # 5. Allowance carry flight key isolates tenant, op, unavailable factory,
    #    and hosted/registry substrate under concurrent overlap.
    async def _run_carry_key_dimensions() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[dict] = []
        gate = threading.Event()
        release = threading.Event()
        lock = threading.Lock()

        def _fake_carry(org, resource):
            with lock:
                calls.append({"org": dict(org), "resource": resource})
                first = len(calls) == 1
            if first:
                gate.set()
                assert release.wait(timeout=5.0)
            oid = org["org_id"]
            allowance = {"org-t1": 11, "org-t2": 22}.get(oid, 75)
            return {"org_id": oid,
                    ALLOWANCE_KEYS["graph_storage"]: allowance,
                    ALLOWANCE_KEYS["postgres_storage"]: 1024,
                    ALLOWANCE_KEYS["capture_extraction"]: 500_000}

        monkeypatch.setattr(ha, "_carry_allowances", _fake_carry)

        # Distinct tenants never share allowances.
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        t1 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-t1"}, "sessions"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        t2 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-t2"}, "sessions"))
        b = await asyncio.wait_for(t2, timeout=2.0)
        release.set()
        a = await t1
        assert a[ALLOWANCE_KEYS["graph_storage"]] == 11
        assert b[ALLOWANCE_KEYS["graph_storage"]] == 22
        assert len(calls) == 2

        # Distinct op values do not share a flight.
        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._carry_allowances_off_loop(
            {"org_id": "org-op"}, "sessions", op="op-a"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        t2 = asyncio.create_task(ha._carry_allowances_off_loop(
            {"org_id": "org-op"}, "sessions", op="op-b"))
        b = await asyncio.wait_for(t2, timeout=2.0)
        release.set()
        await asyncio.gather(t1, t2)
        assert len(calls) == 2

        # Distinct unavailable factories do not share a flight, so each door
        # keeps its own refusal copy on a control-plane fault (#10967).
        def _unavail_a(**_kwargs):
            return HTTPException(status_code=503, detail="A")

        def _unavail_b(**_kwargs):
            return HTTPException(status_code=503, detail="B")

        calls.clear()
        gate.clear()
        release.clear()
        t1 = asyncio.create_task(ha._carry_allowances_off_loop(
            {"org_id": "org-un"}, "sessions", unavailable=_unavail_a))
        assert await asyncio.to_thread(gate.wait, 5.0)
        t2 = asyncio.create_task(ha._carry_allowances_off_loop(
            {"org_id": "org-un"}, "sessions", unavailable=_unavail_b))
        b = await asyncio.wait_for(t2, timeout=2.0)
        release.set()
        await asyncio.gather(t1, t2)
        assert len(calls) == 2

        # Flipping hosted → registry mid-flight starts a separate probe.
        calls.clear()
        gate.clear()
        release.clear()
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
        t1 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-h"}, "sessions"))
        assert await asyncio.to_thread(gate.wait, 5.0)
        monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
        t2 = asyncio.create_task(
            ha._carry_allowances_off_loop({"org_id": "org-h"}, "sessions"))
        b = await asyncio.wait_for(t2, timeout=2.0)
        release.set()
        await asyncio.gather(t1, t2)
        assert len(calls) == 2

    asyncio.run(_run_carry_key_dimensions())


def test_capture_paid_cap_offload_fault_falls_back_to_pause_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from tests._http_fixtures import patched_tortoise_sdk
    from tortoise import credit_ledger

    ha = _ha()

    async def recording_allowed(_org):
        return True, None, {}

    async def ledger_unavailable(_org_id):
        raise RuntimeError("credit ledger offload fault")

    monkeypatch.setattr(ha, "_session_recording_allowed_off_loop", recording_allowed)
    monkeypatch.setattr(ha, "_llm_provider_available", lambda: True)
    monkeypatch.setattr(ha, "_capture_extract_enabled", lambda *_: True)
    monkeypatch.setattr(credit_ledger, "paid_cap_armed", lambda: True)
    monkeypatch.setattr(ha, "_check_paid_capture_off_loop", ledger_unavailable)

    async def limits(_org, *, extracting, op, unavailable=None):
        assert extracting is False
        return {}, None

    monkeypatch.setattr(ha, "_capture_limits_and_pause", limits)
    body = ha.SessionRequest(conversation=_sample_conversation(), session_id="sess-credit-fault")
    org = {"org_id": "org-credit-fault", "tier": "pro", "scopes": []}
    with patched_tortoise_sdk(str(tmp_path / "credit.db")):
        receipt = asyncio.run(ha._capture_session_impl(body, None, org, slot=None))

    assert receipt["extraction_mode"] == "credit-paused"
    assert receipt["extracted"] == 0
    assert receipt["credit_pause_reason"] == credit_ledger.PAUSE_UNAVAILABLE
