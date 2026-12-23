"""#17013: ep_visibility resolver runs off MainThread in HTTP and MCP HTTP."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

import tortoise.hosted_api as hosted_api
import tortoise.mcp_auth as mcp_auth
from tortoise import monitoring
from tortoise.ep_visibility import (
    _rebind_authenticated_ep_visibility,
    _request_ep_visibility_frame,
    _switch_graph_ep_visibility,
    bind_request_ep_visibility,
    current_ep_visibility_scope,
    ep_visibility_scope,
    get_ep_visibility_resolver,
    get_ep_write_hook,
    is_id_visible,
    set_ep_visibility_resolver,
    set_ep_write_hook,
)


def _http_scope(path: str, headers: dict[str, str] | None = None) -> dict:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "state": {},
    }


def _http_request(path: str, headers: dict[str, str] | None = None) -> Request:
    return Request(_http_scope(path, headers))


async def _asgi_call(app, scope: dict) -> None:
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    await app(scope, receive, send)


async def _wait_event(event: threading.Event, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not event.is_set():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for resolver to start")
        await asyncio.sleep(0.005)


async def _assert_heartbeat_while_blocked(
    request_task: asyncio.Task,
    started: threading.Event,
    release: threading.Event,
    threads: list[threading.Thread],
) -> None:
    await _wait_event(started)
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        while not request_task.done():
            ticks += 1
            await asyncio.sleep(0.01)

    beat = asyncio.create_task(heartbeat())
    try:
        before = ticks
        await asyncio.sleep(0.08)
        assert ticks > before + 1, "event loop did not tick while resolver was blocked"
        assert not request_task.done(), "resolver did not block on a worker"
        assert threads and all(t is not threading.main_thread() for t in threads), (
            f"resolver ran on MainThread: {[t.name for t in threads]}"
        )
    finally:
        release.set()
        await request_task
        await beat


@pytest.mark.asyncio
async def test_http_pre_auth_resolver_off_loop_keeps_heartbeat():
    prev = get_ep_visibility_resolver()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []
    observed: dict = {}

    def resolver(_ctx):
        threads.append(threading.current_thread())
        started.set()
        release.wait(timeout=5)
        return frozenset({"pre_auth_vis"})

    async def inner(_scope, _receive, send):
        observed["scope"] = current_ep_visibility_scope()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    set_ep_visibility_resolver(resolver)
    app = hosted_api.EPVisibilityMiddleware(inner)
    try:
        async def call_app():
            await _asgi_call(app, _http_scope("/v1/points"))
            return current_ep_visibility_scope()

        task = asyncio.create_task(call_app())
        await _assert_heartbeat_while_blocked(task, started, release, threads)
        assert observed["scope"] == frozenset({"pre_auth_vis"})
        assert await task is None
    finally:
        release.set()
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_http_authenticated_bind_async_off_loop_keeps_heartbeat():
    prev = get_ep_visibility_resolver()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []

    def resolver(ctx):
        threads.append(threading.current_thread())
        started.set()
        release.wait(timeout=5)
        return frozenset({f"vis_{ctx.get('org_id')}"})

    org = {
        "org_id": "org_auth_17013",
        "actor_user_id": "user_auth_17013",
        "key_id": "key_auth_17013",
        "graph_id": None,
        "graph_namespace": "org_auth_17013",
        "scopes": ["graphs:read"],
        "legacy_full_access": False,
    }

    async def bind_and_read():
        with _request_ep_visibility_frame(None):
            await hosted_api._bind_http_ep_visibility_async(
                org, _http_request("/v1/points", {"x-caller": "auth"})
            )
            bound = current_ep_visibility_scope()
        return bound, current_ep_visibility_scope()

    set_ep_visibility_resolver(resolver)
    try:
        task = asyncio.create_task(bind_and_read())
        await _assert_heartbeat_while_blocked(task, started, release, threads)
        bound, after = await task
        assert bound == frozenset({"vis_org_auth_17013"})
        assert after is None
    finally:
        release.set()
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_mcp_http_org_resolution_offloads_resolver(monkeypatch):
    from tortoise import abuse, supabase_control

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(abuse, "abuse_disabled", lambda: True)

    prev = get_ep_visibility_resolver()
    started = threading.Event()
    release = threading.Event()
    threads: list[threading.Thread] = []
    observed: dict = {}
    token = "tt_17013_mcp_offload"
    org = {
        "org_id": "org_mcp_17013",
        "actor_user_id": "user_mcp_17013",
        "key_id": "key_mcp_17013",
        "graph_id": None,
        "graph_namespace": "org_mcp_17013",
        "scopes": ["graphs:read"],
        "legacy_full_access": False,
    }

    def resolver(_ctx):
        threads.append(threading.current_thread())
        started.set()
        release.wait(timeout=5)
        return frozenset({"mcp_vis"})

    async def call_next(_request):
        observed["scope"] = current_ep_visibility_scope()
        return JSONResponse({"ok": True})

    async def dummy_app(scope, receive, send):
        return None

    mw = mcp_auth.OrgResolutionMiddleware(dummy_app)
    with mw._cache_lock:
        epoch = mcp_auth._current_auth_cache_epoch()
        mw._cache[token] = (time.time(), dict(org), dict(org))
        mw._cache_epochs[token] = (epoch, None)

    set_ep_visibility_resolver(resolver)
    try:
        request = Request(
            _http_scope("/mcp", {"Authorization": f"Bearer {token}"})
        )
        request.scope["method"] = "POST"

        async def dispatch():
            response = await mw.dispatch(request, call_next)
            after = current_ep_visibility_scope()
            return response, after

        task = asyncio.create_task(dispatch())
        await _assert_heartbeat_while_blocked(task, started, release, threads)
        response, after = await task
        assert response.status_code == 200
        assert observed["scope"] == frozenset({"mcp_vis"})
        assert after is None
    finally:
        release.set()
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_concurrent_disjoint_callers_have_no_contextvar_bleed():
    prev = get_ep_visibility_resolver()
    barrier = threading.Barrier(2, timeout=3)
    observed: dict[str, dict] = {}

    def resolver(ctx):
        caller = ctx.get("org_id") or (ctx.get("headers") or {}).get("x-caller")
        barrier.wait()
        if ctx.get("authenticated"):
            return frozenset({f"{caller}_auth"})
        return frozenset({f"{caller}_pre"})

    async def inner(scope, receive, send):
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope["headers"]
        }
        caller = headers["x-caller"]
        row = observed.setdefault(caller, {})
        row["pre"] = current_ep_visibility_scope()
        org = {
            "org_id": caller,
            "actor_user_id": f"user_{caller}",
            "key_id": f"key_{caller}",
            "graph_id": None,
            "graph_namespace": caller,
            "scopes": ["graphs:read"],
            "legacy_full_access": False,
        }
        await hosted_api._bind_http_ep_visibility_async(org, Request(scope))
        row["auth"] = current_ep_visibility_scope()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = hosted_api.EPVisibilityMiddleware(inner)
    set_ep_visibility_resolver(resolver)
    try:
        async def call(caller: str):
            await _asgi_call(
                app, _http_scope(f"/v1/{caller}", {"x-caller": caller})
            )
            return current_ep_visibility_scope()

        after = await asyncio.gather(call("alpha"), call("beta"))
        assert after == [None, None]
        assert observed["alpha"]["pre"] == frozenset({"alpha_pre"})
        assert observed["alpha"]["auth"] == frozenset({"alpha_auth"})
        assert observed["beta"]["pre"] == frozenset({"beta_pre"})
        assert observed["beta"]["auth"] == frozenset({"beta_auth"})
        assert observed["alpha"]["auth"].isdisjoint(observed["beta"]["auth"])
        assert observed["alpha"]["pre"].isdisjoint(observed["beta"]["pre"])
    finally:
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_resolver_exception_and_offload_failure_fail_closed(monkeypatch):
    from tortoise import monitoring as mon

    prev = get_ep_visibility_resolver()
    try:
        def raising(_ctx):
            raise RuntimeError("resolver boom")

        set_ep_visibility_resolver(raising)
        observed: dict = {}

        async def inner(_scope, _receive, send):
            observed["scope"] = current_ep_visibility_scope()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        app = hosted_api.EPVisibilityMiddleware(inner)
        await _asgi_call(app, _http_scope("/v1/points"))
        assert observed["scope"] == frozenset()
        with _request_ep_visibility_frame(None):
            await hosted_api._bind_http_ep_visibility_async({"org_id": "org_raising"})
            assert current_ep_visibility_scope() == frozenset()
        assert current_ep_visibility_scope() is None

        # Timeout on the bounded auth worker must fail closed, never open to None.
        started = threading.Event()
        release = threading.Event()

        def slow(_ctx):
            started.set()
            release.wait(timeout=5)
            return frozenset({"late_visible"})

        set_ep_visibility_resolver(slow)
        monkeypatch.setattr(mon, "CONTROL_PLANE_OFFLOAD_TIMEOUT_S", 0.05)
        try:
            with _request_ep_visibility_frame(None):
                await hosted_api._bind_http_ep_visibility_async({"org_id": "org_slow"})
                assert current_ep_visibility_scope() == frozenset()
            assert started.is_set()
        finally:
            release.set()
            mon.control_plane_worker("auth").drain(timeout=2)

        # Saturation / refused offload must also fail closed.
        set_ep_visibility_resolver(lambda _ctx: frozenset({"would_be_visible"}))

        async def saturated(fn, *, op, **kwargs):
            raise mon.ControlPlaneOffloadError("auth backlog full", refused=True)

        monkeypatch.setattr(hosted_api, "_cp_offload", saturated)
        with _request_ep_visibility_frame(None):
            await hosted_api._bind_http_ep_visibility_async({"org_id": "org_sat"})
            assert current_ep_visibility_scope() == frozenset()

        async def mcp_saturated(fn, *, op, timeout=None, pool="auth",
                                cancel_on_timeout=True):
            raise mon.ControlPlaneOffloadError("auth backlog full", refused=True)

        monkeypatch.setattr(mon, "run_control_plane_call", mcp_saturated)
        from tortoise.ep_visibility import _resolve_request_visible_ids_offload

        async def offload_mcp(fn):
            return await mcp_auth._offload_ep_visibility(fn)

        assert await _resolve_request_visible_ids_offload(
            {"org_id": "org_mcp_sat"}, offload_mcp
        ) == frozenset()
    finally:
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_cancelled_during_inflight_offload_restores_outer_scope():
    prev = get_ep_visibility_resolver()
    started = threading.Event()
    release = threading.Event()
    observed: dict = {}
    outer = frozenset({"outer_visible"})

    def resolver(_ctx):
        started.set()
        release.wait(timeout=5)
        return frozenset({"late"})

    async def runner():
        with ep_visibility_scope(outer):
            try:
                await hosted_api._bind_http_ep_visibility_async(
                    {"org_id": "org_cancel_17013"}
                )
            except asyncio.CancelledError:
                observed["scope"] = current_ep_visibility_scope()
                raise

    set_ep_visibility_resolver(resolver)
    task = asyncio.create_task(runner())
    try:
        await _wait_event(started)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert observed["scope"] == outer
    finally:
        release.set()
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_pre_resolved_bindings_preserve_16596_invariants():
    prev = get_ep_visibility_resolver()
    calls: list[dict] = []

    def resolver(ctx):
        calls.append(dict(ctx))
        return frozenset({"WRONG_SHOULD_NOT_RUN"})

    set_ep_visibility_resolver(resolver)
    try:
        # None (unfiltered) vs frozenset() (fail-closed) are distinct and
        # neither pre-resolved form re-invokes the resolver.
        with _request_ep_visibility_frame(
            {"surface": "http", "authenticated": False}, pre_resolved=None
        ) as bound_none:
            assert bound_none is None
            assert current_ep_visibility_scope() is None
        with _request_ep_visibility_frame(
            {"surface": "http", "authenticated": False},
            pre_resolved=frozenset(),
        ) as bound_empty:
            assert bound_empty == frozenset()
            assert current_ep_visibility_scope() == frozenset()
        assert calls == []

        # Distinct first auth grants the pre-resolved set; later rebinds only
        # narrow (including a pre-resolved None, which cannot widen/clear it).
        pre_ctx = {
            "surface": "http",
            "authenticated": False,
            "path": "/v1/points/restricted",
            "method": "GET",
            "headers": {"x-route-tag": "narrow"},
            "state": {"restricted_tier": True},
        }
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()):
            b1 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_a"},
                pre_resolved=frozenset({"a", "b"}),
            )
            assert b1 == frozenset({"a", "b"})
            b2 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_a"},
                pre_resolved=frozenset({"b", "c"}),
            )
            assert b2 == frozenset({"b"})
            b3 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_a"},
                pre_resolved=None,
            )
            assert b3 == frozenset({"b"})
            b4 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_a"},
                pre_resolved=frozenset(),
            )
            assert b4 == frozenset()
        assert current_ep_visibility_scope() is None

        # Authorized graph switch replaces the disjoint pre-switch set but
        # still clips against the pre-request outer ceiling, then restores.
        outer_ceiling = frozenset({"graph_a_vis", "engine_b"})
        with ep_visibility_scope(outer_ceiling):
            with _request_ep_visibility_frame(
                {**pre_ctx, "surface": "mcp_http", "authenticated": True},
                pre_resolved=frozenset({"graph_a_vis"}),
            ):
                assert current_ep_visibility_scope() == frozenset({"graph_a_vis"})
                with _switch_graph_ep_visibility(
                    {"graph_id": "graph_b", "graph_namespace": "ns_b"},
                    pre_resolved=frozenset({"graph_b_vis", "engine_b", "extra"}),
                ) as switched:
                    assert switched == frozenset({"engine_b"})
                    assert current_ep_visibility_scope() == switched
                assert current_ep_visibility_scope() == frozenset({"graph_a_vis"})
            assert current_ep_visibility_scope() == outer_ceiling
        assert current_ep_visibility_scope() is None
        assert calls == []

        # First authenticated transition returning None (unfiltered caller)
        # MUST clear the fail-closed pre-auth frozenset() when outer ceiling is
        # None, while still respecting an explicit outer ceiling and remaining
        # monotonic on subsequent rebinds.
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()):
            assert current_ep_visibility_scope() == frozenset()
            u1 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_unfiltered"},
                pre_resolved=None,
            )
            assert u1 is None
            assert current_ep_visibility_scope() is None
            u2 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_unfiltered"},
                pre_resolved=frozenset({"only_a"}),
            )
            assert u2 == frozenset({"only_a"})
            u3 = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_unfiltered"},
                pre_resolved=None,
            )
            assert u3 == frozenset({"only_a"})
        with (
            ep_visibility_scope(frozenset({"outer_only"})),
            _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()),
        ):
            assert current_ep_visibility_scope() == frozenset()
            u_outer = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_unfiltered"},
                pre_resolved=None,
            )
            assert u_outer == frozenset({"outer_only"})
            assert current_ep_visibility_scope() == frozenset({"outer_only"})

        # Registered resolver path (non-pre_resolved): fail-closed pre-auth
        # frozenset() transitions to None for an unfiltered authenticated caller,
        # while a raising resolver still fails closed to frozenset().
        def _resolver(ctx):
            if not ctx.get("authenticated"):
                return frozenset()
            if ctx.get("org_id") == "org_boom":
                raise RuntimeError("boom")
            return None

        set_ep_visibility_resolver(_resolver)
        with _request_ep_visibility_frame(pre_ctx):
            assert current_ep_visibility_scope() == frozenset()
            assert _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_ok"}
            ) is None
            assert current_ep_visibility_scope() is None
        with _request_ep_visibility_frame(pre_ctx):
            assert current_ep_visibility_scope() == frozenset()
            assert _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_boom"}
            ) == frozenset()
            assert current_ep_visibility_scope() == frozenset()

        # Explicit inner ep_visibility_scope entered before authentication MUST
        # survive even when pre-auth fail-closed frozenset() collapses current
        # to frozenset() and post-auth resolves to None or a wider set.
        with _request_ep_visibility_frame(pre_ctx):
            assert current_ep_visibility_scope() == frozenset()
            with ep_visibility_scope({"only_a"}):
                assert current_ep_visibility_scope() == frozenset()
                bound_nonempty = _rebind_authenticated_ep_visibility(
                    {"surface": "http", "authenticated": True, "org_id": "org_ok"}
                )
                assert bound_nonempty == frozenset({"only_a"})
                assert current_ep_visibility_scope() == frozenset({"only_a"})
                assert is_id_visible("only_a", current_ep_visibility_scope()) is True
                assert is_id_visible("outside", current_ep_visibility_scope()) is False
        with _request_ep_visibility_frame(pre_ctx), ep_visibility_scope({"only_a"}):
            bound_wider = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                pre_resolved=frozenset({"only_a", "outside"}),
            )
            assert bound_wider == frozenset({"only_a"})
        with _request_ep_visibility_frame(pre_ctx), ep_visibility_scope(frozenset()):
            bound_empty = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_ok"}
            )
            assert bound_empty == frozenset()
            assert is_id_visible("only_a", current_ep_visibility_scope()) is False
        with (
            _request_ep_visibility_frame(pre_ctx),
            ep_visibility_scope({"a", "b"}),
            ep_visibility_scope({"b", "c"}),
        ):
            bound_nested = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_ok"}
            )
            assert bound_nested == frozenset({"b"})

        # Nested unrestricted bind_request_ep_visibility and ep_visibility_scope(None)
        # must NOT promote ambient restrictions into an explicit ceiling, and exiting
        # them after authentication must retain the authenticated grant (constrained
        # by any remaining explicit ceiling) rather than restoring pre-auth empty.
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()):
            with bind_request_ep_visibility(
                {"surface": "http"}, pre_resolved=None
            ):
                bound_after_unrestricted = _rebind_authenticated_ep_visibility(
                    {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                    pre_resolved=frozenset({"a"}),
                )
                assert bound_after_unrestricted == frozenset({"a"})
            assert current_ep_visibility_scope() == frozenset({"a"})
            assert (
                _rebind_authenticated_ep_visibility(
                    {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                    pre_resolved=frozenset({"a"}),
                )
                == frozenset({"a"})
            )
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()):
            with ep_visibility_scope(None):
                assert (
                    _rebind_authenticated_ep_visibility(
                        {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                        pre_resolved=frozenset({"a"}),
                    )
                    == frozenset({"a"})
                )
            assert current_ep_visibility_scope() == frozenset({"a"})
        with (
            _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()),
            ep_visibility_scope({"a", "b"}),
        ):
            with ep_visibility_scope({"a"}):
                assert (
                    _rebind_authenticated_ep_visibility(
                        {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                        pre_resolved=frozenset({"a", "b", "c"}),
                    )
                    == frozenset({"a"})
                )
            # Exiting inner {"a"} restores auth {"a", "b", "c"} clipped by outer {"a", "b"}
            assert current_ep_visibility_scope() == frozenset({"a", "b"})
        with _request_ep_visibility_frame(
            {**pre_ctx, "surface": "mcp_http", "authenticated": True},
            pre_resolved=frozenset({"a"}),
        ), bind_request_ep_visibility(
            {"surface": "mcp_http"}, pre_resolved=None
        ), _switch_graph_ep_visibility(
            {"graph_id": "graph_b", "graph_namespace": "ns_b"},
            pre_resolved=frozenset({"b"}),
        ) as switched_b:
            assert switched_b == frozenset({"b"})

        # Exiting ep_visibility_scope(None) after authentication narrowed the
        # active frame must NEVER restore unrestricted pre-auth visibility.
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=None):
            with ep_visibility_scope(None):
                bound_closed = _rebind_authenticated_ep_visibility(
                    {"surface": "http", "authenticated": True, "org_id": "org_closed"},
                    pre_resolved=frozenset(),
                )
                assert bound_closed == frozenset()
            assert current_ep_visibility_scope() == frozenset()
            assert is_id_visible("secret", current_ep_visibility_scope()) is False

        # Temporary nested scopes entered under pre-auth None must NOT
        # permanently shrink the authenticated grant after both scopes exit.
        with _request_ep_visibility_frame(pre_ctx, pre_resolved=None):
            with ep_visibility_scope({"a", "b"}):
                with ep_visibility_scope({"a"}):
                    assert (
                        _rebind_authenticated_ep_visibility(
                            {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                            pre_resolved=frozenset({"a", "b"}),
                        )
                        == frozenset({"a"})
                    )
                assert current_ep_visibility_scope() == frozenset({"a", "b"})
            assert current_ep_visibility_scope() == frozenset({"a", "b"})
            assert (
                _rebind_authenticated_ep_visibility(
                    {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                    pre_resolved=frozenset({"a", "b"}),
                )
                == frozenset({"a", "b"})
            )

        # Pre-auth {a}, explicit inner scope {b}, auth grant {b}:
        # resolver and rebind must agree ({b}), and a subsequent no-op
        # ep_visibility_scope(None) must keep visibility unchanged ({b}).
        with (
            _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset({"a"})),
            ep_visibility_scope({"b"}),
        ):
            assert current_ep_visibility_scope() == frozenset()
            bound_disjoint = _rebind_authenticated_ep_visibility(
                {"surface": "http", "authenticated": True, "org_id": "org_ok"},
                pre_resolved=frozenset({"b"}),
            )
            assert bound_disjoint == frozenset({"b"})
            assert current_ep_visibility_scope() == frozenset({"b"})
            with ep_visibility_scope(None):
                assert current_ep_visibility_scope() == frozenset({"b"})
            assert current_ep_visibility_scope() == frozenset({"b"})

        # Write-hook-only mode (no visibility resolver) with a pre-resolved
        # empty request frame must NOT lose the restriction on scope exit.
        prev_hook = get_ep_write_hook()
        set_ep_visibility_resolver(None)
        set_ep_write_hook(lambda _ctx: {"action": "allow"})
        try:
            with _request_ep_visibility_frame(pre_ctx, pre_resolved=frozenset()):
                with ep_visibility_scope(None):
                    assert (
                        _rebind_authenticated_ep_visibility(
                            {"surface": "http", "authenticated": True, "org_id": "org_ok"}
                        )
                        == frozenset()
                    )
                assert current_ep_visibility_scope() == frozenset()
                assert is_id_visible("secret", current_ep_visibility_scope()) is False
        finally:
            set_ep_write_hook(prev_hook)
            set_ep_visibility_resolver(_resolver)
        assert current_ep_visibility_scope() is None
    finally:
        set_ep_visibility_resolver(prev)


@pytest.mark.asyncio
async def test_ep_visibility_middleware_preserves_inner_scopes_on_unfiltered_auth():
    """End-to-end EPVisibilityMiddleware check for pre-auth frozenset() -> auth None."""
    prev = get_ep_visibility_resolver()

    def _resolver(ctx):
        if not ctx.get("authenticated"):
            return frozenset()
        return None

    set_ep_visibility_resolver(_resolver)
    observed: dict[str, tuple[frozenset[str] | None, bool, bool]] = {}

    async def inner_app(scope, _receive, send):
        path = scope["path"]
        auth_ctx = {"surface": "http", "authenticated": True, "org_id": "org_ok"}
        if path == "/unfiltered":
            _rebind_authenticated_ep_visibility(auth_ctx)
            cur = current_ep_visibility_scope()
            observed[path] = (
                cur,
                is_id_visible("only_a", cur),
                is_id_visible("outside", cur),
            )
        elif path == "/inner-nonempty":
            with ep_visibility_scope({"only_a"}):
                _rebind_authenticated_ep_visibility(auth_ctx)
                cur = current_ep_visibility_scope()
                observed[path] = (
                    cur,
                    is_id_visible("only_a", cur),
                    is_id_visible("outside", cur),
                )
        elif path == "/inner-empty":
            with ep_visibility_scope(frozenset()):
                _rebind_authenticated_ep_visibility(auth_ctx)
                cur = current_ep_visibility_scope()
                observed[path] = (
                    cur,
                    is_id_visible("only_a", cur),
                    is_id_visible("outside", cur),
                )
        resp = JSONResponse({"ok": True})
        await resp(scope, _receive, send)

    try:
        mw = hosted_api.EPVisibilityMiddleware(inner_app)
        await _asgi_call(mw, _http_scope("/unfiltered"))
        await _asgi_call(mw, _http_scope("/inner-nonempty"))
        await _asgi_call(mw, _http_scope("/inner-empty"))

        assert observed["/unfiltered"] == (None, True, True)
        assert observed["/inner-nonempty"] == (frozenset({"only_a"}), True, False)
        assert observed["/inner-empty"] == (frozenset(), False, False)
        assert current_ep_visibility_scope() is None
    finally:
        set_ep_visibility_resolver(prev)


@pytest.mark.asyncio
async def test_no_resolver_fast_path_never_offloads(monkeypatch):
    prev = get_ep_visibility_resolver()
    set_ep_visibility_resolver(None)
    offloaded: list[object] = []

    async def spy_offload(fn, *, op, **kwargs):
        offloaded.append(op)
        return await fn()

    monkeypatch.setattr(hosted_api, "_cp_offload", spy_offload)

    async def inner(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = hosted_api.EPVisibilityMiddleware(inner)
    try:
        await _asgi_call(app, _http_scope("/v1/points"))
        with _request_ep_visibility_frame(None):
            await hosted_api._bind_http_ep_visibility_async({"org_id": "org_none"})
            assert current_ep_visibility_scope() is None
        assert offloaded == []
    finally:
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)


@pytest.mark.asyncio
async def test_volunteer_context_offloads_resolver_and_fails_open_on_graph_refusal(
    monkeypatch,
):
    """volunteer_context offloads the resolver and stays fail-open (never 503)."""
    prev = get_ep_visibility_resolver()
    threads: list[threading.Thread] = []
    observed: dict = {}

    def resolver(_ctx):
        threads.append(threading.current_thread())
        return frozenset({"vol_vis"})

    class _FakeSDK:
        def _volunteer_context(self, *a, **k):
            observed["scope"] = current_ep_visibility_scope()
            return {"degraded_reason": None, "pointers": []}

        def close(self) -> None:
            return None

    monkeypatch.setattr(hosted_api, "_require_scope", lambda *a, **k: None)
    monkeypatch.setattr(hosted_api, "_volunteer_slo_enforced", lambda: False)
    monkeypatch.setattr(hosted_api, "_data_sdk", lambda org: _FakeSDK())
    body = hosted_api.VolunteerContextRequest(
        window=[hosted_api.VolunteerTurnRequest(role="user", content="hello")],
        intent="manual",
    )

    set_ep_visibility_resolver(resolver)
    try:
        result = await hosted_api.volunteer_context(body, {"org_id": "org_vol_17013"})
        assert result["degraded_reason"] is None
        assert threads and all(t is not threading.main_thread() for t in threads)
        assert observed["scope"] == frozenset({"vol_vis"})

        async def _graph_refused(*a, **k):
            raise hosted_api._graph_unavailable()

        monkeypatch.setattr(hosted_api, "_graph_offload", _graph_refused)
        result = await hosted_api.volunteer_context(body, {"org_id": "org_vol_17013"})
        assert result["degraded_reason"] == "timeout"
        assert result["pointers"] == []

        async def _graph_forbidden(*a, **k):
            raise hosted_api.HTTPException(
                status_code=403, detail={"error_code": "GRAPH_NOT_FOUND"}
            )

        monkeypatch.setattr(hosted_api, "_graph_offload", _graph_forbidden)
        with pytest.raises(hosted_api.HTTPException) as excinfo:
            await hosted_api.volunteer_context(body, {"org_id": "org_vol_17013"})
        assert excinfo.value.status_code == 403
    finally:
        set_ep_visibility_resolver(prev)
        monitoring.control_plane_worker("auth").drain(timeout=2)
