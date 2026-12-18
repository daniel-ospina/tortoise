"""#10893 — ``last_used_at`` must never be on a request's critical path.

The defect these pin: the ``#685`` write-through is best-effort BY CONTRACT
(``supabase_control.update_last_used``: "a telemetry write must NEVER gate
authentication"), and it gated every authenticated request anyway —

* the REST Supabase lane ``await``-ed the offload, so the request resumed only
  after the worker's PATCH had RETURNED (one control-plane round trip per
  request; 145–722 ms measured on production 2026-12-04 *while that host was
  saturated* — re-measured on its replacement, 2.8–135.7 ms);
* the registry/MCP lanes called it SYNCHRONOUSLY on the event loop, stopping
  the loop for that round trip.

⛔ THESE ARE CAUSAL, NOT TIMING-MARGIN. A wall-clock assertion ("auth returns in
< 1 s") passes on a fast box with the await still present and fails on a slow
one without it. Instead the fake writer BLOCKS ON A GATE the test controls, so
the write is provably still IN FLIGHT at the instant the caller moves on — and
the assertion is on that property, not on a duration.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading

import pytest

from tortoise import auth as auth_mod


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    """A clean window, and the SHIPPED one.

    ⛔ THE ENV IS CLEARED, THE CONSTANT IS NOT OVERRIDDEN. Clearing removes the
    one thing that could make these tests environment-dependent (the
    ``TORTOISE_LAST_USED_COALESCE_S=0`` escape hatch this file itself
    exercises), while leaving ``LAST_USED_COALESCE_S`` at its shipped value so
    every assertion is against what production actually runs. Pinning the
    constant here would have made the tests pass against a default of 0.0 — a
    silent, fully green revert of the whole fix (#10893 review cycle 7).
    """
    monkeypatch.delenv("TORTOISE_LAST_USED_COALESCE_S", raising=False)
    auth_mod.reset_last_used_gate()
    yield
    auth_mod.reset_last_used_gate()


# ── the gate itself ────────────────────────────────────────────────────────

def _clock(monkeypatch, start=1000.0):
    """Drive ``auth``'s ONE clock. The throttle compares stamps, so a test that
    injects a different clock space (epoch seconds, say) would exercise a
    scenario production cannot reach — and would read as "recently used".

    ⛔ PATCHED THROUGH ``auth._now``, NOT ``auth.time.monotonic`` (#10893 review
    cycle 8, P3): ``auth.time`` is the stdlib module, so patching its attribute
    freezes ``time.monotonic()`` process-wide, event loop included.
    """
    state = {"t": start}
    monkeypatch.setattr(auth_mod, "_now", lambda: state["t"])
    return state


def test_first_touch_is_due_and_the_next_is_not(monkeypatch):
    """One bump per key per window — the whole point of the gate."""
    clock = _clock(monkeypatch)
    assert auth_mod.last_used_due("key-a") is True
    clock["t"] += 0.5
    assert auth_mod.last_used_due("key-a") is False


def test_the_seam_itself_delegates_to_the_monotonic_clock(monkeypatch):
    """``_now`` is a SEAM, not a clock of its own: its entire job is to return
    ``time.monotonic()`` through a name ``auth`` can patch.

    ⛔ PINNED BECAUSE IT WAS UNWITNESSED (#10893 review cycle 9, P2). Every gate
    test above patches ``auth._now`` ITSELF, so swapping the body for
    ``time.time()`` — a wall clock that can step backwards, which
    ``last_used_due``'s own contract forbids — redded NOTHING (measured). The
    delegation is the contract, so it gets its own witness.

    ``auth.time`` is replaced on the MODULE, not patched globally, so this test
    freezes no real clock (the hazard ``_now`` exists to remove).
    """
    class _FakeTime:
        @staticmethod
        def monotonic():
            return 4321.0

        @staticmethod
        def time():
            return 99.0

    monkeypatch.setattr(auth_mod, "time", _FakeTime())
    assert auth_mod._now() == 4321.0, (
        "_now must return time.monotonic(); a wall clock (or a constant) here "
        "would let a backwards step suppress a live credential")


def test_the_window_reopens(monkeypatch):
    """Write-through survives: a key in use keeps bumping, one window apart."""
    clock = _clock(monkeypatch)
    assert auth_mod.last_used_due("key-b") is True
    clock["t"] += auth_mod.last_used_coalesce_s() + 0.001
    assert auth_mod.last_used_due("key-b") is True


def test_keys_do_not_share_a_window(monkeypatch):
    """The throttle is PER CREDENTIAL — a busy key must not silence another."""
    _clock(monkeypatch)
    assert auth_mod.last_used_due("key-c") is True
    assert auth_mod.last_used_due("key-d") is True


def test_a_missing_key_is_never_due(monkeypatch):
    """Membership-only resolutions have no api_keys row to write."""
    _clock(monkeypatch)
    assert auth_mod.last_used_due(None) is False
    assert auth_mod.last_used_due("") is False


def test_zero_window_disables_coalescing(monkeypatch):
    """The self-host escape hatch: 0 = bump on every request (pre-#10893)."""
    _clock(monkeypatch)
    monkeypatch.setattr(auth_mod, "LAST_USED_COALESCE_S", 0.0)
    assert auth_mod.last_used_due("key-e") is True
    assert auth_mod.last_used_due("key-e") is True


@pytest.mark.parametrize("raw", ["", "  ", "60s", "abc", "-5", "inf", "-inf", "nan"])
def test_a_bad_env_value_never_takes_the_app_down_and_never_freezes_the_gate(
        monkeypatch, raw):
    """⛔ A TELEMETRY KNOB MUST NOT BE ABLE TO CRASH OR FREEZE AUTH.

    ``hosted_api`` imports this module at module level, so a bare
    ``float(os.environ[...])`` would make ``TORTOISE_LAST_USED_COALESCE_S=60s``
    an IMPORT-TIME failure of the whole service. And ``inf`` parses fine while
    permanently suppressing every bump — a live credential frozen forever. Both
    must fall back to the default.
    """
    monkeypatch.setenv("TORTOISE_LAST_USED_COALESCE_S", raw)
    _clock(monkeypatch)
    assert auth_mod.last_used_coalesce_s() == auth_mod.LAST_USED_COALESCE_S
    assert auth_mod.last_used_due("key-env") is True, (
        f"{raw!r} made the first touch NOT due — the window is unusable")
    assert auth_mod.last_used_due("key-env") is False, (
        f"{raw!r} disabled coalescing entirely — the fallback did not take")


def test_the_map_is_bounded_and_evicts_the_oldest(monkeypatch):
    """A long-lived process with churning keys must not grow this without limit.

    Eviction is the BENIGN direction: a forgotten key simply bumps again.
    """
    clock = _clock(monkeypatch)
    monkeypatch.setattr(auth_mod, "LAST_USED_MAX_KEYS", 3)
    for i in range(3):
        assert auth_mod.last_used_due(f"k{i}") is True
        clock["t"] += 1
    # ⛔ BREAK THE INSERTION-ORDER/STAMP-ORDER COINCIDENCE (review finding): with
    # k0/k1/k2 admitted in increasing clock order the two orders agree, so
    # "evict the first inserted" and "evict the stalest" pass identically and
    # the test proves nothing. Re-admitting k0 AFTER the window makes k0
    # position-first but stamp-NEWEST — the case where evicting by insertion
    # order would drop the most-recently-used credential instead of the stalest.
    clock["t"] += auth_mod.last_used_coalesce_s() + 1
    assert auth_mod.last_used_due("k0") is True
    assert auth_mod.last_used_due("k3") is True
    assert len(auth_mod._LAST_USED_SEEN) == 3, (
        "the throttle map grew past its bound — a churning-key process "
        "would leak one entry per credential ever seen")
    assert "k0" in auth_mod._LAST_USED_SEEN, (
        "the most-RECENTLY-used key was evicted — eviction is by insertion "
        "order, not by stamp, which would discard a live credential's window")
    assert "k1" not in auth_mod._LAST_USED_SEEN, (
        "the STALEST stamp must be the one evicted, not the first inserted")


def test_a_failed_write_releases_the_window(monkeypatch):
    """⛔ THE RETRY HALF (review finding): the mark is an ADMISSION, not a
    completion.

    Without ``release_last_used`` a failed submission still costs only ONE
    window of extra staleness (a suppressed admission never refreshes the
    stamp) — bounded, not frozen — but on a credential that keeps failing the
    delay compounds window by window toward looking never-used (#1854).
    """
    _clock(monkeypatch)
    assert auth_mod.last_used_due("key-release") is True
    assert auth_mod.last_used_due("key-release") is False
    auth_mod.release_last_used("key-release")
    assert auth_mod.last_used_due("key-release") is True, (
        "the released key was not retried — a failed bump now waits out a "
        "window in which nothing was written")


# ── the mechanism the call site depends on ────────────────────────────────

def test_detach_telemetry_keeps_the_task_alive_until_it_settles():
    """A bare ``ensure_future`` may be collected before it runs — a silent drop.

    Pinned because the drop is invisible: the write simply never happens and
    nothing reports it.
    """
    import tortoise.hosted_api as ha

    ran = threading.Event()

    async def _write():
        await asyncio.sleep(0)
        ran.set()

    async def _run():
        before = set(ha._DETACHED_TELEMETRY)
        task = asyncio.ensure_future(_write())
        ha._detach_telemetry(task)
        assert task in ha._DETACHED_TELEMETRY, (
            "the scheduled task is not referenced — the loop holds only a weak "
            "reference, so it may be collected before it runs (#10893)")
        await asyncio.sleep(0.05)
        assert ran.is_set(), "the detached write never ran"
        assert task not in ha._DETACHED_TELEMETRY, (
            "a settled task stayed in the reference set — the set would grow "
            "for the life of the process")
        assert before == ha._DETACHED_TELEMETRY

    asyncio.run(_run())


def test_the_scheduling_shape_does_not_wait_for_a_blocked_write(monkeypatch):
    """The HELPER PAIR's shape: schedule, never await.

    The assertion is on ORDERING, not duration: at the instant the caller moves
    on, the submitted write is provably still blocked in its gate.

    ⛔ SCOPE, CORRECTED (#10893 review cycle 8, P3). This test does NOT call the
    production call site — it drives ``_detach_telemetry(ensure_future(
    _cp_offload(...)))`` directly, so restoring ``await _cp_offload(...)`` at
    ``_get_current_org_supabase`` leaves it GREEN. An earlier docstring claimed
    the opposite ("awaiting it makes this assertion unsatisfiable"), which was
    false about the code under test. The pin on the REAL call site is
    ``test_the_real_auth_path_does_not_wait_for_a_blocked_write``; this one owns
    the helper pair, and that is all it claims.
    """
    import tortoise.hosted_api as ha

    gate = threading.Event()
    attempted = threading.Event()

    def _blocked_write():
        attempted.set()
        gate.wait(10)          # the round trip the request used to pay for
        return None

    async def _offload_in_a_thread(fn, *, op, best_effort=False, **_kw):
        # Production runs the blocking callable in a WORKER THREAD; a thread is
        # what makes "the caller did not wait for it" observable at all.
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    async def _until(event: threading.Event, timeout: float) -> bool:
        """Wait for a THREAD-side event without stopping the loop it needs."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if event.is_set():
                return True
            await asyncio.sleep(0.01)
        return event.is_set()

    async def _call_site():
        # This is the exact shape of the REST call site (hosted_api, the
        # #685 write-through): schedule, never await.
        ha._detach_telemetry(asyncio.ensure_future(
            ha._cp_offload(_blocked_write,
                           op="update_last_used", best_effort=True)))
        assert await _until(attempted, 5.0), "the write was never submitted"
        pending = [t for t in ha._DETACHED_TELEMETRY if not t.done()]
        assert pending, "the submitted write task is not held by the detach seam"
        task = pending[0]
        assert not task.done(), (
            "the caller only moved on after the last_used write COMPLETED — it "
            "is awaiting telemetry on the request path again (#10893)")
        return task

    async def _run():
        monkeypatch.setattr(ha, "_cp_offload", _offload_in_a_thread)
        task = await asyncio.wait_for(_call_site(), timeout=10.0)
        gate.set()                       # release the write: it must still land
        await asyncio.wait_for(task, timeout=10.0)
        assert task not in ha._DETACHED_TELEMETRY

    asyncio.run(_run())


def test_the_real_auth_path_does_not_wait_for_a_blocked_write(monkeypatch):
    """THE defect at its actual call site — ``_get_current_org_supabase``.

    Same causal shape as the test above, but through the production function
    rather than through the helper pair, so the MUTATION that regresses this
    (putting the ``await`` back on the offload at the #685 call site) reds HERE
    and nowhere else. Everything the function resolves is stubbed; only the
    last_used scheduling and the "did the caller wait" property are real.
    """
    import tortoise.hosted_api as ha
    import tortoise.supabase_control as sc

    gate = threading.Event()
    attempted = threading.Event()
    finished = threading.Event()

    def _blocked_write(_cp, _key_id):
        attempted.set()
        gate.wait(10)          # the control-plane round trip the request paid
        finished.set()

    monkeypatch.setattr(sc, "update_last_used", _blocked_write)
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())
    monkeypatch.setattr(sc, "resolve_api_key", lambda _cp, _token: {
        "org_id": "org-t", "key_id": "key-t", "tier": "free",
        "graph_namespace": "org_t_g1", "graph_id": None,
        "scopes": [], "legacy_full_access": True,
    })
    monkeypatch.setattr(ha, "first_api_call_pending", lambda _org: False)
    monkeypatch.setattr(ha, "_publish_default_namespace", lambda _org: None)

    async def _noop_abuse(*_a, **_k):
        return None

    monkeypatch.setattr(ha, "_abuse_post_auth", _noop_abuse)

    class _Req:
        class _State:
            pass
        state = _State()

        class url:  # a stand-in for starlette's URL object
            path = "/v1/points"
        method = "GET"

    async def _offload_in_a_thread(fn, *, op, best_effort=False, **_kw):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    monkeypatch.setattr(ha, "_cp_offload", _offload_in_a_thread)

    async def _until(event, timeout):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if event.is_set():
                return True
            await asyncio.sleep(0.01)
        return event.is_set()

    async def _run():
        org = await asyncio.wait_for(
            ha._get_current_org_supabase(_Req(), "tt_test"), timeout=10.0)
        assert org["org_id"] == "org-t", "the auth path did not resolve"
        assert await _until(attempted, 5.0), (
            "the last_used write was never submitted — the gate suppressed the "
            "first touch, which would break #1854's NULL-first rotation")
        assert not finished.is_set(), (
            "the auth path returned only AFTER the last_used write finished — "
            "the request is paying a control-plane round trip for telemetry "
            "(#10893). This is the mutation: put the await back and this reds.")
        gate.set()
        for task in list(ha._DETACHED_TELEMETRY):
            await asyncio.wait_for(task, timeout=10.0)
        assert finished.is_set(), (
            "the detached write never completed after being released — it was "
            "scheduled but dropped")

    asyncio.run(_run())


def test_a_refused_or_failed_detached_write_releases_the_window(monkeypatch):
    """The settle callback owns the OUTCOME, not just the reference.

    ``best_effort=True`` swallows the SEAM's failures; a helper exception still
    propagates (``_cp_offload``'s own contract), and a detached task has no
    caller to raise into. Both cases must (a) be reported rather than lost as
    "Task exception was never retrieved" at GC, and (b) RELEASE the coalescing
    window so the next request retries.
    """
    import tortoise.hosted_api as ha

    logged = []

    class _Boom(RuntimeError):
        pass

    async def _boom():
        raise _Boom("helper exploded")

    async def _refused():
        return ha.OFFLOAD_REFUSED

    async def _bound_miss():
        # ⛔ THE FOURTH OUTCOME: the await was abandoned while the callable is
        # STILL RUNNING. The write may still land, so releasing here would let
        # the next request fire a SECOND concurrent PATCH for the same key.
        return None

    async def _never_settles():
        await asyncio.sleep(3600)   # cancelled before it can return

    async def _landed():
        return True      # the PATCH landed: the window must STAY closed

    async def _helper_said_failed():
        # ⛔ THE MOST COMMON FAILURE, AND THE ONE THE SEAM CANNOT SEE:
        # ``update_last_used`` SWALLOWS its own transport failure and returns
        # False. Classifying that as "landed" would mean a degraded control
        # plane quietly stops the retry (review finding 4).
        return False

    async def _run():
        # ⛔ ``_telemetry_logger``, not ``_logger``: the detached writer logs on
        # the "tortoise.api" channel and must NOT rebind the module's own
        # "tortoise.hosted_api" logger (that would move every call site in the
        # file to a different namespace — the count is deliberately not quoted,
        # because it rots within a day).
        monkeypatch.setattr(
            ha._telemetry_logger, "warning",
            lambda fmt, *a, **k: logged.append(fmt % a if a else fmt))

        for coro, key in ((_boom(), "key-boom"), (_refused(), "key-refused"),
                          (_helper_said_failed(), "key-swallowed"),
                          (_bound_miss(), "key-boundmiss"),
                          (_landed(), "key-landed"),
                          (_never_settles(), "key-cancelled")):
            assert auth_mod.last_used_due(key) is True
            assert auth_mod.last_used_due(key) is False, "precondition"
            task = asyncio.ensure_future(coro)
            ha._detach_telemetry(task, op="update_last_used", key_id=key)
            if key == "key-cancelled":
                # ⛔ CANCELLATION CANCELS THE AWAIT, NEVER A STARTED WORKER, so
                # the submission may still land. The window must therefore STAY
                # closed; a release would let the next request submit a second
                # concurrent PATCH for the same key (#10893 review cycles 4-5).
                await asyncio.sleep(0)
                task.cancel()
            # The boom case re-raises into the await; the callback retrieved it
            # already, so retrieving twice is a no-op.
            with contextlib.suppress(BaseException):
                await task
            await asyncio.sleep(0.01)  # let the done-callback run
            if key in ("key-boundmiss", "key-landed", "key-cancelled"):
                assert auth_mod.last_used_due(key) is False, (
                    f"{key}: the window was RELEASED when nothing was left in "
                    "flight — the next request re-admits and submits another "
                    "PATCH, which is #10893 itself")
            else:
                assert auth_mod.last_used_due(key) is True, (
                    f"{key}: the failed write did NOT release the window — the "
                    "retry now waits out a full window instead of the next request")

    asyncio.run(_run())
    assert sum(("did not land" in m) or ("may still land" in m)
               or ("may or may not have landed" in m) for m in logged) == 5, (
        f"a dropped detached write was not reported: {logged}")


def test_the_call_site_writes_ONCE_per_window_not_once_per_request(monkeypatch):
    """⛔ THE WHOLE POINT, PINNED END TO END.

    Mutation-verified (review cycle 4): removing the gate at the call site
    (`if last_used_due(...)` → `if org.get("key_id")`) or releasing the window on
    a LANDED write both restore #10893 — one control-plane PATCH per
    authenticated request — and neither was caught by a test before this one.
    Two auths in a row must therefore produce exactly ONE write.
    """
    import tortoise.hosted_api as ha
    import tortoise.supabase_control as sc

    writes = []

    def _counting_write(_cp, key_id):
        writes.append(key_id)
        return True                     # it landed

    monkeypatch.setattr(sc, "update_last_used", _counting_write)
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())
    monkeypatch.setattr(sc, "resolve_api_key", lambda _cp, _t: {
        "org_id": "org-t", "key_id": "key-twice", "tier": "free",
        "graph_namespace": "org_t_g1", "graph_id": None,
        "scopes": [], "legacy_full_access": True,
    })
    monkeypatch.setattr(ha, "first_api_call_pending", lambda _org: False)
    monkeypatch.setattr(ha, "_publish_default_namespace", lambda _org: None)

    async def _noop_abuse(*_a, **_k):
        return None

    monkeypatch.setattr(ha, "_abuse_post_auth", _noop_abuse)

    class _Req:
        class _State:
            pass
        state = _State()

        class url:  # a stand-in for starlette's URL object
            path = "/v1/points"
        method = "GET"

    async def _offload_in_a_thread(fn, *, op, best_effort=False, **_kw):
        return await asyncio.get_running_loop().run_in_executor(None, fn)

    monkeypatch.setattr(ha, "_cp_offload", _offload_in_a_thread)

    async def _run():
        for _ in range(2):
            await asyncio.wait_for(
                ha._get_current_org_supabase(_Req(), "tt_test"), timeout=10.0)
            for task in list(ha._DETACHED_TELEMETRY):
                await asyncio.wait_for(task, timeout=10.0)

    asyncio.run(_run())
    assert writes == ["key-twice"], (
        f"two authenticated requests produced {len(writes)} last_used write(s), "
        "expected exactly 1 — the coalescing window is not gating the call site "
        "(or a landed write is releasing it), which is #10893 itself")


def test_mcp_auth_last_used_runs_off_the_loop_and_releases_the_window(
        monkeypatch):
    """#13722/#16147: `/mcp` pre-call_next last_used bumps off MainThread.

    An authenticated `/mcp` request used to perform its `update_last_used`
    PostgREST PATCH (and the registry SET) synchronously on the event loop.
    The bump now rides the bounded offload seam; a False return and a bound
    miss both release the #10893 coalescing window so the next request retries
    immediately, and telemetry never fails authentication.
    """
    from starlette.requests import Request

    import tortoise.monitoring as mon
    import tortoise.supabase_control as sc
    from tortoise import abuse as ab
    from tortoise.mcp_auth import OrgResolutionMiddleware

    org = {
        "org_id": "org-mcp-last-used", "key_id": "key-mcp-13722",
        "tier": "free", "graph_namespace": None, "graph_id": None,
        "scopes": [], "legacy_full_access": True,
        "delegation_depth": None, "suspended_at": None,
    }
    threads: list[str] = []
    calls = {"n": 0}
    gate = threading.Event()

    def _fake_update(_cp, _key_id):
        calls["n"] += 1
        threads.append(threading.current_thread().name)
        if calls["n"] == 1:
            return False      # helper swallowed a transport failure
        gate.wait(5.0)        # second arm: outlives the (shortened) bound
        return True

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())
    monkeypatch.setattr(sc, "resolve_api_key", lambda cp, tok: dict(org))
    monkeypatch.setattr(sc, "update_last_used", _fake_update)
    monkeypatch.setattr(ab, "abuse_disabled", lambda: True)

    real_rcc = mon.run_control_plane_call

    async def _short_update_bound(fn, **kwargs):
        if kwargs.get("op") == "update_last_used":
            kwargs["timeout"] = 0.05
        return await real_rcc(fn, **kwargs)

    monkeypatch.setattr(mon, "run_control_plane_call", _short_update_bound)

    def _request(token):
        return Request({
            "type": "http", "http_version": "1.1", "method": "POST",
            "scheme": "https", "path": "/mcp", "raw_path": b"/mcp",
            "query_string": b"", "root_path": "",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "client": ("127.0.0.1", 54321),
            "server": ("testserver", 443), "state": {},
        })

    async def _call_next(_request):
        return "REACHED-HANDLER"

    async def _drive():
        mw = OrgResolutionMiddleware(lambda s, r, snd: None)
        return await mw.dispatch(_request("tt_mcp_key"), _call_next)

    key = "key-mcp-13722"
    assert asyncio.run(_drive()) == "REACHED-HANDLER"
    assert threads and all(name != "MainThread" for name in threads), threads
    assert auth_mod.last_used_due(key) is True, (
        "a False-returning MCP last_used write left the window armed — the "
        "next request cannot retry immediately (#10893)")
    auth_mod.release_last_used(key)  # reopen the window for the second arm

    # Second arm: the offload misses its wait bound while the worker is still
    # blocked. Authentication must still succeed and the window must release.
    try:
        assert asyncio.run(_drive()) == "REACHED-HANDLER"
    finally:
        gate.set()
    assert calls["n"] == 2
    assert auth_mod.last_used_due(key) is True, (
        "a bound-missed MCP last_used write left the window armed (#10893)")
