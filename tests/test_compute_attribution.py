"""#4490: hosted-API compute (machine time) attribution per org.

Covers the writer/attribution/readability contract, the bounded-cardinality
threat surface (the label axes are code-literal / auth-resolved, never
request-derived), the pure-ASGI middleware's coverage and fail-soft discipline,
and the production wiring (no dead hook — the middleware is on the real app and
a real request records).

The probes that matter are evidence, not assertions-of-existence: the fail-soft
probe injects a RAISING writer and asserts the response still flows; the
cardinality probe pushes past the cap and asserts the child set stays bounded.
"""
from __future__ import annotations

import ast
import asyncio
import pathlib
import re
import time

import pytest
from fastapi import Depends, Request
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route

from tortoise import monitoring
from tortoise.hosted_api import ComputeAttributionMiddleware, _compute_route_class
from tortoise.hosted_api import app as real_app


@pytest.fixture(autouse=True)
def _clean_compute():
    """Isolate every test: the module-global metric family is process-wide."""
    monitoring._reset_compute()
    yield
    monitoring._reset_compute()


# ── ASGI harness ────────────────────────────────────────────────────────


def _scope(path="/", *, org=None, route=None, method="GET", root_path=""):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": root_path,
        "query_string": b"",
        "headers": [],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "state": {} if org is None else {"org_id": org},
        **({"route": route} if route is not None else {}),
    }


async def _drive(middleware, scope, *, inner=None, drop_response=False):
    """Run ``middleware`` with a trivial inner app; return the sent messages."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if drop_response:
            return  # the wait bound DROPS a late response: bytes never leave
        sent.append(message)

    if inner is None:
        async def inner_app(_scope, _receive, _send):
            await _send({"type": "http.response.start", "status": 200, "headers": []})
            await _send({"type": "http.response.body", "body": b"ok"})

        inner = inner_app
    await middleware(inner)(scope, receive, send)
    return sent


def _compute_label_values():
    """The set of (org, path) children currently recorded.

    Deliberately takes no path: an earlier signature accepted one and ignored it.
    Dropping it is what makes the four single-child unpacking sites honest — they
    assert the path they expect right after the call, so nothing is lost.
    """
    values = set()
    for family in monitoring.COMPUTE_REQUESTS.collect():
        for sample in family.samples:
            if not sample.name.endswith("_total") or sample.name.endswith("_created_total"):
                continue
            values.add((sample.labels.get("org"), sample.labels.get("path")))
    return values


# ── writer / attribution ────────────────────────────────────────────────


class TestWriterAndAttribution:
    def test_records_count_wall_and_cpu_per_org_path(self):
        monitoring.record_compute("org-a", "/v1/points/{pid}", 0.25, 0.05)
        monitoring.record_compute("org-a", "/v1/points/{pid}", 0.75, 0.10)
        snap = monitoring.compute_by_org()
        assert snap["org-a"]["requests"] == 2.0
        assert snap["org-a"]["wall_seconds"] == pytest.approx(1.0)
        assert snap["org-a"]["cpu_seconds"] == pytest.approx(0.15)

    def test_two_orgs_stay_distinct(self):
        monitoring.record_compute("org-a", "/v1/x", 0.1)
        monitoring.record_compute("org-b", "/v1/x", 0.2)
        snap = monitoring.compute_by_org()
        assert snap["org-a"]["wall_seconds"] == pytest.approx(0.1)
        assert snap["org-b"]["wall_seconds"] == pytest.approx(0.2)

    def test_no_org_is_an_honest_unattributed_child(self):
        monitoring.record_compute(None, "/v1/x", 0.1)
        monitoring.record_compute("", "/v1/x", 0.2)
        assert monitoring.compute_by_org()[""]["requests"] == 2.0

    def test_negative_durations_are_clamped_never_subtract(self):
        monitoring.record_compute("org-a", "/v1/x", -5.0, -3.0)
        snap = monitoring.compute_by_org()["org-a"]
        assert snap["wall_seconds"] == 0.0
        assert snap["cpu_seconds"] == 0.0

    def test_cpu_defaults_to_zero(self):
        monitoring.record_compute("org-a", "/v1/x", 0.5)
        assert monitoring.compute_by_org()["org-a"]["cpu_seconds"] == 0.0

    def test_snapshot_reconciles_to_the_requests_recorded(self):
        for i in range(7):
            monitoring.record_compute(f"org-{i % 3}", "/v1/x", 0.01)
        snap = monitoring.compute_by_org()
        assert sum(v["requests"] for v in snap.values()) == 7.0


# ── bounded cardinality (the declared adversarial surface) ──────────────


class TestBoundedCardinality:
    def test_org_axis_folds_past_cap_into_one_child(self):
        cap = monitoring.COMPUTE_MAX_ORGS
        for i in range(cap + 3):
            monitoring.record_compute(f"org-{i}", "/v1/x", 0.001)
        snap = monitoring.compute_by_org()
        assert monitoring.COMPUTE_OVERFLOW in snap
        # exactly `cap` real org children + the one shared overflow child
        assert len(snap) == cap + 1

    def test_a_label_equal_to_the_overflow_sentinel_does_not_fold_the_axis(self):
        """A label that EQUALS the sentinel must not read as "the cap was reached".

        The lock-free short-circuit keeps an already-folded label off the lock, and
        it must test the CAP CONDITION (``len(seen) >= cap``), never ``overflow in
        seen``. An org literally named ``__other__`` is one service-role insert
        away (the organizations table carries no format CHECK), and if its
        admission were read as "the cap was reached", every LATER org would be
        silently folded into the overflow child — worse than the name collision it
        replaces, which merged only that one org's series.
        """
        monitoring.record_compute(monitoring.COMPUTE_OVERFLOW, "/v1/x", 0.1)
        monitoring.record_compute("acme", "/v1/x", 0.2)
        snap = monitoring.compute_by_org()
        assert "acme" in snap, (
            "an org admitted as a regular label must not fold every later org just "
            f"because its name equals the overflow sentinel; got {sorted(snap)}")

    def test_path_axis_folds_past_cap_into_one_child(self):
        cap = monitoring.COMPUTE_MAX_PATHS
        for i in range(cap + 3):
            monitoring.record_compute("org-a", f"/v1/route-{i}", 0.001)
        paths = {p for (_o, p) in _compute_label_values()}
        assert monitoring.COMPUTE_OVERFLOW in paths
        assert len(paths) == cap + 1

    def test_admitted_org_is_never_displaced_by_later_traffic(self):
        monitoring.record_compute("org-a", "/v1/x", 0.1)
        for i in range(monitoring.COMPUTE_MAX_ORGS + 5):
            monitoring.record_compute(f"filler-{i}", "/v1/x", 0.001)
        assert monitoring.compute_by_org()["org-a"]["requests"] == 1.0

    def test_reset_clears_registries_and_children(self):
        for i in range(monitoring.COMPUTE_MAX_ORGS + 2):
            monitoring.record_compute(f"org-{i}", "/v1/x", 0.001)
        monitoring._reset_compute()
        assert monitoring.compute_by_org() == {}
        # registries cleared too — a following record must create a fresh child,
        # not inherit "already admitted" membership from a dead metric.
        monitoring.record_compute("org-new", "/v1/x", 0.001)
        assert monitoring.compute_by_org()["org-new"]["requests"] == 1.0

    def test_histogram_records_the_observed_wall_seconds(self):
        """The distribution is a MEASUREMENT, not just a registered object:
        deleting the ``observe`` call must red this."""
        monitoring.record_compute("org-a", "/v1/h", 0.2)
        monitoring.record_compute("org-a", "/v1/h", 0.8)
        sums = {s.name: s.value for fam in monitoring.COMPUTE_REQUEST_SECONDS.collect()
                for s in fam.samples if s.name.endswith(("_sum", "_count"))}
        assert sums["tortoise_compute_request_seconds_count"] == 2.0
        assert sums["tortoise_compute_request_seconds_sum"] == pytest.approx(1.0)

    def test_overflow_sentinels_are_not_org_id_shaped(self):
        """A generator change that made org ids collide with either sentinel would
        make routine folding indistinguishable from a real org/path. Pins the
        sentinels against the org-id SHAPE only — deliberately NOT coupled to the
        unrelated id generator (a widened id format must not red this)."""
        org_shape = re.compile(r"[0-9a-f]{26}")
        for sentinel in (monitoring.COMPUTE_OVERFLOW, monitoring.COMPUTE_UNROUTED):
            assert not org_shape.fullmatch(sentinel)

    def test_histogram_carries_no_org_label(self):
        """The cardinality decision: the distribution is route-class only, so the
        org axis and the bucket axis can never multiply."""
        monitoring.record_compute("org-a", "/v1/x", 0.5, 0.1)
        samples = [s for fam in monitoring.COMPUTE_REQUEST_SECONDS.collect()
                   for s in fam.samples]
        assert samples
        assert all("org" not in s.labels for s in samples)

    def test_generate_latest_exposes_the_family_without_an_org_on_the_histogram(self):
        from prometheus_client import generate_latest
        monitoring.record_compute("org-a", "/v1/x", 0.5, 0.1)
        text = generate_latest().decode()
        assert "tortoise_compute_wall_seconds_total" in text
        assert "tortoise_compute_cpu_seconds_total" in text
        assert "tortoise_compute_requests_total" in text
        hist_lines = [ln for ln in text.splitlines()
                      if ln.startswith("tortoise_compute_request_seconds")]
        assert hist_lines, "the histogram should be exported"
        assert all('org="' not in ln for ln in hist_lines), hist_lines

    def test_label_repair_makes_control_chars_and_surrogates_emittable(self):
        """Not a tautology: the RAW exposition is inspected. Deleting the
        translation would leave a NUL or CSI inside the ``org="`` value, which the
        scoped regex (``[^}]`` crosses a newline) still sees.

        The newline half is pinned on the STORED KEY, not the exposition, because
        that is where it does work: ``prometheus_client`` 0.26.0 (measured) already
        escapes a newline in the wire text, so the regex recovers the two
        characters ``\\`` and ``n`` and a "no newline in the value" assertion on
        the exposition can never fire — the 0x0A entry would be unguarded while the
        suite stayed green.
        """
        raw = "org\n\x00\x9b\ud800x"
        monitoring.record_compute(raw, "/v1/x\n", 0.1)
        from prometheus_client import generate_latest
        text = generate_latest().decode()
        org_values = set(re.findall(r'tortoise_compute_\w+\{[^}]*org="([^"]*)"', text))
        assert org_values, text[:300]
        for value in org_values:
            # NUL and CSI genuinely survive the exposition unescaped, so these
            # are what makes the translation load-bearing.
            assert "\x00" not in value
            assert "\u009b" not in value
            assert "\ud800" not in value
        keys = set(monitoring.compute_by_org())
        assert keys, "the repaired label is a real child"
        for key in keys:
            assert "\n" not in key, "a line break reached the stored series key"
            assert "\x00" not in key


# ── the middleware ──────────────────────────────────────────────────────


class TestMiddleware:
    def test_attributes_a_matched_route_template_not_the_raw_path(self):
        route = Route("/v1/points/{pid}", endpoint=lambda: None)
        scope = _scope("/v1/points/abc", org="org-a", route=route)
        asyncio.run(_drive(ComputeAttributionMiddleware, scope))
        (_o, path), = _compute_label_values()
        assert path == "/v1/points/{pid}"
        assert monitoring.compute_by_org()["org-a"]["requests"] == 1.0

    def test_unmatched_path_falls_to_the_single_unrouted_constant(self):
        scope = _scope("/nope/whatever/123", org="org-a")
        asyncio.run(_drive(ComputeAttributionMiddleware, scope))
        (_o, path), = _compute_label_values()
        assert path == monitoring.COMPUTE_UNROUTED

    def test_declared_mount_prefix_is_boundary_aware(self):
        assert _compute_route_class(_scope("/mcp"), "/mcp") == "/mcp"
        # boundary-aware: a sub-path matches, a bare-prefix sibling does not
        assert _compute_route_class(_scope("/mcp/tools"), "/mcp/tools") == "/mcp"
        # /mcpfoo must NOT be attributed to the real /mcp class
        assert _compute_route_class(_scope("/mcpfoo"), "/mcpfoo") == monitoring.COMPUTE_UNROUTED

    def test_declared_plain_route_stays_off_the_fallback(self):
        assert _compute_route_class(_scope("/openapi.json"), "/openapi.json") == "/openapi.json"

    def test_dotted_subpath_under_a_declared_mount_stays_the_mount(self):
        """No dot-gate: a legitimate dotted sub-route must not fold to
        ``__unrouted__`` (the boundary check alone already excludes ``/mcpfoo``)."""
        assert _compute_route_class(
            _scope("/mcp/tools.json"), "/mcp/tools.json") == "/mcp"

    def test_route_without_a_pattern_falls_back_to_the_constant(self):
        class _Bare:
            path = "/v1/bare"
            path_regex = None

        assert _compute_route_class(
            _scope("/v1/bare", route=_Bare()), "/v1/bare") == "/v1/bare"
        assert _compute_route_class(
            _scope("/nope", route=_Bare()), "/nope") == monitoring.COMPUTE_UNROUTED

    def test_empty_path_folds_to_unrouted(self):
        monitoring.record_compute("org-a", "", 0.1)
        (_o, path), = _compute_label_values()
        assert path == monitoring.COMPUTE_UNROUTED

    def test_a_mount_is_never_the_serving_template(self):
        mount = Mount("/weird", app=lambda *a, **k: None)
        got = _compute_route_class(_scope("/weird/x", route=mount), "/weird/x")
        assert got == monitoring.COMPUTE_UNROUTED

    def test_a_match_inside_a_mount_does_not_borrow_the_mounts_template(self):
        """The declared-prefix rule is the ONLY route from a mount to a label.

        An inner route's pattern is relative to its mount, so a catch-all inner
        route describes the prefixed arrival path too. A request that descended
        into an undeclared ``Mount`` (``root_path`` mutated after entry) must not
        be labelled with the inner template — the guard mirrors the egress
        dimension's (``_routed_inside_a_mount``).
        """
        inner = Route("/{rest:path}", endpoint=lambda: None)
        scope = _scope("/weird/x", route=inner, root_path="/weird")
        assert _compute_route_class(scope, "/weird/x") == monitoring.COMPUTE_UNROUTED

    def test_a_route_whose_pattern_does_not_describe_the_path_is_not_stamped(self):
        route = Route("/export", endpoint=lambda: None)  # e.g. a mount's inner route
        got = _compute_route_class(_scope("/other/export", route=route), "/other/export")
        assert got == monitoring.COMPUTE_UNROUTED

    def test_root_path_is_stripped_so_templates_still_match(self):
        """READ BEFORE the app runs: under a server --root-path, matching
        ``scope["path"]`` would collapse the whole path dimension."""
        route = Route("/v1/points/{pid}", endpoint=lambda: None)
        scope = _scope("/root/v1/points/abc", org="org-a", route=route, root_path="/root")
        asyncio.run(_drive(ComputeAttributionMiddleware, scope))
        (_o, path), = _compute_label_values()
        assert path == "/v1/points/{pid}"

    def test_org_resolved_midrequest_is_still_attributed(self):
        """The org is read AFTER the app returns, so a late auth resolution counts."""
        async def inner(_scope, _receive, _send):
            _scope["state"]["org_id"] = "late-org"
            await _send({"type": "http.response.start", "status": 200, "headers": []})
            await _send({"type": "http.response.body", "body": b""})

        asyncio.run(_drive(ComputeAttributionMiddleware, _scope("/v1/x"), inner=inner))
        assert monitoring.compute_by_org()["late-org"]["requests"] == 1.0

    def test_non_http_scope_is_passed_through_and_not_recorded(self):
        async def inner(_scope, _receive, _send):
            return
        scope = {"type": "lifespan"}
        asyncio.run(_drive(ComputeAttributionMiddleware, scope, inner=inner))
        assert monitoring.compute_by_org() == {}

    # ── fail-soft probes ────────────────────────────────────────────────

    def test_a_raising_writer_does_not_fail_the_request(self, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("metering explodes")
        monkeypatch.setattr(monitoring, "record_compute", boom)
        sent = asyncio.run(_drive(ComputeAttributionMiddleware, _scope("/v1/x", org="org-a")))
        # the response still flowed: measurement is never a new failure mode
        assert any(m["type"] == "http.response.body" for m in sent)

    def test_a_raising_label_derivation_does_not_fail_the_request(self, monkeypatch):
        import tortoise.hosted_api as ha
        def boom(*_a, **_k):
            raise RuntimeError("label derivation explodes")
        monkeypatch.setattr(ha, "_compute_route_class", boom)
        sent = asyncio.run(_drive(ComputeAttributionMiddleware, _scope("/v1/x", org="org-a")))
        assert any(m["type"] == "http.response.body" for m in sent)

    def test_compute_is_recorded_even_when_the_response_is_dropped(self):
        """The placement rationale: the wait bound DROPS a late response, but the
        CPU was burned — compute (unlike egress) must still be recorded."""
        monitoring._reset_compute()
        sent = asyncio.run(_drive(ComputeAttributionMiddleware, _scope("/v1/x", org="org-a"),
                                  drop_response=True))
        assert sent == [], "the harness must actually drop every message"
        snap = monitoring.compute_by_org()["org-a"]
        assert snap["requests"] == 1.0
        assert snap["wall_seconds"] > 0.0, "the burned wall time must be recorded"

    def test_a_middleware_request_records_measurable_cpu_seconds(self):
        """The CPU axis must be measured THROUGH the middleware, not only injected.

        Every other cpu assertion in this file drives ``monitoring.record_compute``
        directly, and the one middleware-level measurement test asserts only
        ``wall_seconds`` — so a middleware that passed ``cpu_s=0.0`` (or dropped the
        ``thread_time`` read) would keep the whole suite green. The probe burns CPU
        on THIS thread, which is the one ``time.thread_time()`` measures.
        """
        spins = 0

        async def inner(_scope, _receive, _send):
            nonlocal spins
            deadline = time.perf_counter() + 0.05
            while time.perf_counter() < deadline:
                spins += 1
            await _send({"type": "http.response.start", "status": 200, "headers": []})
            await _send({"type": "http.response.body", "body": b""})

        asyncio.run(_drive(ComputeAttributionMiddleware,
                           _scope("/v1/x", org="org-a"), inner=inner))
        assert spins > 0, "the probe must actually burn CPU on the loop thread"
        assert monitoring.compute_by_org()["org-a"]["cpu_seconds"] > 0.0, (
            "the middleware recorded no measurable CPU for a CPU-burning request")

    def test_a_client_header_or_query_cannot_set_the_org(self):
        """Attribution is auth-only: a header/query must never become the org key."""
        scope = _scope("/v1/x")
        scope["headers"] = [(b"x-org-id", b"evil"), (b"x-org", b"evil")]
        scope["query_string"] = b"org_id=evil&org=evil"
        asyncio.run(_drive(ComputeAttributionMiddleware, scope))
        snap = monitoring.compute_by_org()
        assert "evil" not in snap
        assert snap[""]["requests"] == 1.0

    def test_recording_compute_does_not_touch_the_write_ops_meter(self, monkeypatch):
        """Indicator 4: this adds a dimension, it does not reach the billed unit."""
        import tortoise.metering as metering

        def boom(*_a, **_k):
            raise AssertionError("a compute record must not touch record_write_ops")

        monkeypatch.setattr(metering, "record_write_ops", boom)
        monitoring.record_compute("org-a", "/v1/x", 0.1, 0.01)  # must not raise


# ── production wiring (no dead hook) ────────────────────────────────────


class TestProductionWiring:
    def test_declared_mount_prefixes_match_the_apps_real_mounts(self):
        """The declared list is a code literal — pin it against the real mounts.

        A mount that is not declared falls back to ``__unrouted__``, so the
        declaration must not drift from ``app.mount(...)``.
        """
        import tortoise.hosted_api as ha
        mounted = {route.path for route in ha.app.routes if isinstance(route, Mount)}
        assert set(ha._COMPUTE_DECLARED_PREFIXES) == mounted, (
            "the compute declared-prefix list drifted from the app's mounts: "
            f"declared={ha._COMPUTE_DECLARED_PREFIXES!r} mounted={sorted(mounted)!r}")

    def test_declared_paths_match_the_apps_plain_routes(self):
        """Pin the declared plain-Route paths against the real app.

        FastAPI stamps ``APIRoute`` but not plain ``Route``, so a plain route that
        is NOT declared folds to ``__unrouted__``. A new plain route must be
        declared.
        """
        import tortoise.hosted_api as ha
        plain = {route.path for route in ha.app.routes if type(route) is Route}
        assert set(ha._COMPUTE_DECLARED_PATHS) == plain, (
            "the compute declared-path list drifted from the app's plain routes: "
            f"declared={ha._COMPUTE_DECLARED_PATHS!r} plain={sorted(plain)!r}")

    def test_middleware_is_installed_inside_the_bound_and_the_gauge(self):
        import tortoise.hosted_api as ha
        classes = [m.cls for m in ha.app.user_middleware]
        assert ha.ComputeAttributionMiddleware in classes, (
            "ComputeAttributionMiddleware is not installed — compute is never recorded")
        # Starlette inserts at index 0, so classes[0] is OUTERMOST.
        assert classes[0] is ha.WaitBoundMiddleware
        assert classes.index(ha.ComputeAttributionMiddleware) > classes.index(ha.InFlightMiddleware)

    def test_a_real_app_request_records_compute(self):
        """The hook is ALIVE on the real app, not merely present as an object."""
        monitoring._reset_compute()
        client = TestClient(real_app)
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        snap = monitoring.compute_by_org()
        assert snap, "a real request through the real app recorded nothing"
        assert sum(v["requests"] for v in snap.values()) >= 1.0

    def test_a_real_app_request_attributes_to_the_resolved_org(self):
        """END-TO-END: a resolved org must reach the LABEL, not just the total.

        The test above proves a hook is alive, but `/openapi.json` is SKIP_AUTH,
        so no org ever resolves and every request would still satisfy it by
        collapsing into the "" child. That is precisely the misattribution this
        issue exists to prevent, so the link the real lanes depend on —
        auth resolution -> `request.state.org_id` -> `scope["state"]` -> label —
        is walked through the REAL app and the REAL middleware stack.

        The probe route is added to the real app (and removed afterwards) so the
        request runs under the whole real stack. It depends on
        `get_current_org_session_ungated` — the same DI-usable resolver `/v1/team`
        uses — driven through the app's own override seam, and the override
        writes `request.state.org_id` because that write is exactly what the two
        real lanes do.

        (Not `Depends(get_current_org)`: that name is called DIRECTLY everywhere in
        this module rather than resolved by DI, so a probe declaring it would be
        testing a wiring production does not use. The probe takes the resolver
        production routes actually declare.)

        What this pins is the state -> label hop. What it does not pin is the
        bodies of the two publishing lanes, which cannot run without key auth —
        ``test_the_org_publishing_lanes_still_publish`` covers that half.
        """
        import tortoise.hosted_api as ha

        monitoring._reset_compute()

        async def _probe(org: dict = Depends(ha.get_current_org_session_ungated)):  # noqa: B008
            return {"org": org.get("org_id")}

        async def _override(request: Request):
            request.state.org_id = "org-e2e"
            return {"org_id": "org-e2e", "key_id": None, "tier": "free",
                    "delegation_depth": None, "scopes": []}

        path = "/__compute_attribution_probe__"
        real_app.add_api_route(path, _probe, methods=["GET"])
        real_app.dependency_overrides[ha.get_current_org] = _override
        try:
            client = TestClient(real_app)
            resp = client.get(path)
        finally:
            real_app.dependency_overrides.pop(ha.get_current_org, None)
            real_app.router.routes = [
                r for r in real_app.router.routes
                if getattr(r, "path", None) != path]

        # The probe proves the dependency really ran and was handed the org.
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"org": "org-e2e"}
        snap = monitoring.compute_by_org()
        assert "org-e2e" in snap, (
            "a resolved org did not reach the label — attribution collapsed to "
            f"the unattributed child; got {sorted(snap)}")
        assert snap["org-e2e"]["requests"] >= 1.0

    def test_the_org_publishing_lanes_still_publish(self):
        """The other half of attribution: the lanes that RESOLVE an org must
        publish it to `request.state`.

        `test_a_real_app_request_attributes_to_the_resolved_org` pins the
        state -> label hop with an override. This pins the lane -> state hop,
        which no test can drive without real key auth: deleting the
        `request.state.org_id = …` line from either lane would silently collapse
        every authenticated request into the "" child with the suite green.
        """
        import inspect

        import tortoise.hosted_api as ha

        for lane in (ha._get_current_org_registry, ha._get_current_org_supabase):
            src = inspect.getsource(lane)
            assert "request.state.org_id" in src, (
                f"{lane.__name__} no longer publishes the resolved org to "
                "request.state — every request it authenticates would be "
                "attributed to the '' child")


# ── module structure (the #5375 duplicate-def class) ─────────────────────


_IMPORT_TIME_COMPOUND = (ast.If, ast.Try, ast.With, ast.For, ast.While)


def _module_level_route_describes_defs(source: str) -> list[int]:
    """Line numbers of module-level ``_route_describes`` defs that bind at import.

    Descends into import-time compound statements (``if``/``try``/``with``/
    ``for``/``while``), because a def inside one of those still executes at import
    and rebinds the module global — the hazard is binding ORDER, not indentation.
    """
    found: list[int] = []

    def walk(statements) -> None:
        for node in statements:
            if isinstance(node, ast.FunctionDef):
                if node.name == "_route_describes":
                    found.append(node.lineno)
            elif isinstance(node, ast.ClassDef):
                continue  # a method is not a module-global binding
            elif isinstance(node, _IMPORT_TIME_COMPOUND):
                walk(node.body)
                walk(getattr(node, "orelse", []))
                walk(getattr(node, "finalbody", []))
                for handler in getattr(node, "handlers", []):
                    walk(handler.body)

    walk(ast.parse(source).body)
    return found


class TestModuleStructure:
    def test_only_one_module_level_route_describes(self):
        """Falsifier: a second module-level ``def _route_describes`` (#5420).

        The predicate is shared by the egress and compute dimensions. A duplicate
        later in the module body wins at import, so an edit to the earlier one is
        dead while the later silently changes BOTH routes' labels — dormant only
        while the bodies happen to agree.
        """
        import tortoise.hosted_api as ha
        path = pathlib.Path(ha.__file__).resolve()
        defs = _module_level_route_describes_defs(path.read_text(encoding="utf-8"))
        assert len(defs) == 1, (
            f"{path.name} has {len(defs)} module-level `_route_describes` defs at "
            f"lines {defs}; the later def shadows the earlier at import, making the "
            "earlier dead code and letting a one-sided edit silently change both "
            "the egress and compute dimensions")
        bound = ha._route_describes.__code__.co_firstlineno
        assert defs[0] == bound, (
            f"the first module-level `_route_describes` (line {defs[0]}) is not the "
            f"one bound at import (line {bound}); the earlier definition is dead code")

    def test_record_compute_is_the_only_writer_of_the_metric_families(self):
        """The #501/#3677 house shape: callers never touch the metric directly.

        A second writer would fork the unit, the attribution key and the
        cardinality cap — the exact drift #4490's shape note forbids.

        The DECLARATION module is not a caller: ``tortoise/cost_dimensions.py``
        (#5045) names the families to declare their labels and cardinality
        policy, which is quoting a metric rather than writing one.
        """
        root = pathlib.Path(monitoring.__file__).resolve().parent
        families = ("COMPUTE_REQUESTS", "COMPUTE_WALL_SECONDS",
                    "COMPUTE_CPU_SECONDS", "COMPUTE_REQUEST_SECONDS")
        offenders = []
        for source in sorted(root.rglob("*.py")):
            if source.name in ("monitoring.py", "cost_dimensions.py"):
                continue
            text = source.read_text(encoding="utf-8")
            if any(name in text for name in families):
                offenders.append(source.name)
        assert not offenders, (
            "compute metrics must be written only through monitoring.record_compute; "
            f"direct references found in {offenders}")
