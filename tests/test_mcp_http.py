"""Tests for MCP HTTP transport auth, team-scoped SDK resolution, and middleware (#236).

Covers the full HTTP-transport surface: ContextVar binding, auth middleware
(pre-tool-leak 401, registry-down 503, revocation), rate limiting, origin
validation, excluded tools, graph_name injection blocking, ToolAnnotations,
input size caps, security headers, malformed JSON-RPC, and lifespan composition.

Uses embedded FalkorDBLite (no Docker needed) — mirrors test_hosted_api.py's
fixture pattern. TORTOISE_SECRET_PEPPER MUST be set before tortoise.auth import.
"""
from __future__ import annotations

import os
import re

# #67: TORTOISE_SECRET_PEPPER is mandatory for auth module import.
os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

import asyncio
import json
import tempfile  # noqa: F401
import threading
import time

import pytest

from tortoise.sdk import TortoiseSDK


def _scans_as(src: str, patterns) -> bool:
    """Does `src` call one of `patterns`, in the PUBLIC or the PRIVATISED spelling?

    ⛔ The patterns are `.<name>` substrings, and #12901's FINAL batch renamed the method
    BODIES to `_name` — so `._create_edge(` no longer contains the substring `.create_edge`
    and this scan went blind to every writer it exists to meter, while still reporting a
    clean sweep (measured before the fix: 0 of 3 representative tools matched, and the
    completeness arm reds at `assert matched >= 3`). Matching with an optional private
    underscore keeps the guarantee pointed at the CALL, which is the thing that creates
    nodes, whether or not the surface spelling moved.
    """
    return any(re.search(rf"\._?{re.escape(p[1:])}", src) for p in patterns)


def _mcp_post(tc, payload, headers=None):
    """POST an MCP JSON-RPC request; return parsed JSON (handles SSE framing)."""
    r = tc.post("/mcp", json=payload, headers=headers or {})
    return r, _parse_sse_json(r)


def _parse_sse_json(r):
    """Parse a response body that may be SSE-framed (event: message\ndata: {...})."""
    text = r.text
    if text.startswith("event:") or "\ndata: " in text:
        for line in text.splitlines():
            if line.startswith("data: "):
                import json
                return json.loads(line[len("data: "):])
        return None
    return r.json()


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def seeded_registry_sdk(tmp_path):
    """TortoiseSDK(namespace='registry') on embedded DB with one APIKey node.

    Uses apikey_create() (creates APIKey node with key_hash — what
    apikey_verify searches). team_create() alone stores the hash on the Team
    node's api_key property, which apikey_verify never matches.
    """
    db_path = str(tmp_path / "reg.db")
    sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    team = sdk._org_create("test-team")
    key_info = sdk._apikey_create(team["id"], "test-fixture")
    return sdk, key_info["api_key"]  # (registry SDK, plaintext tt_ key)


def _mounted_test_client(app):
    """Wrap the MCP app in a Starlette Mount at /mcp (mirrors hosted_api).

    The MCP sub-app routes live at / (http_app(path="/")). Starlette's Mount
    leaves the prefix on ``scope["path"]`` and records it in ``root_path``
    (measured: a POST to /mcp arrives as path '/mcp/' with root_path '/mcp');
    the router strips it while matching, so the sub-app route is / -- same as
    production mounting. ``mcp_server._routed_path`` does the same strip for the
    #3656 admission guard, which is why the guard works when mounted here.
    Composes the MCP app's lifespan into the parent (Starlette Mount does NOT
    auto-run sub-app lifespans — same fix as hosted_api._lifespan).
    Returns a TestClient; enter with `with` to trigger lifespan.
    """
    from contextlib import asynccontextmanager  # noqa: I001
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    return TestClient(parent)


@pytest.fixture
def mcp_client(tmp_path, seeded_registry_sdk):
    """TestClient over the mounted MCP app with valid MCP headers + auth."""
    from tortoise.mcp_server import create_http_app

    reg_sdk, key = seeded_registry_sdk
    app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                          _registry_sdk=reg_sdk)
    tc = _mounted_test_client(app)
    tc.headers.update({
        "Authorization": f"Bearer {key}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    })
    with tc:
        yield tc, key


# ── ContextVar + SDK resolution ─────────────────────────────────────────────

class TestContextVarsAndSdk:
    def test_transport_mode_defaults_none(self):
        from tortoise.mcp_auth import _transport_mode
        token = _transport_mode.set(None)
        try:
            assert _transport_mode.get() is None
        finally:
            _transport_mode.reset(token)

    def test_team_sdk_returns_base_when_no_team(self, monkeypatch):
        import tortoise.mcp_auth as ma
        # Isolate: no URI → embedded mode; reset module global for identity check
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        ma.sdk = None
        token = ma._current_org_id.set(None)
        try:
            assert ma._get_org_sdk() is ma._get_base_sdk()
        finally:
            ma._current_org_id.reset(token)
            ma.sdk = None

    def test_team_sdk_returns_team_scoped_when_set(self):
        from tortoise.mcp_auth import _current_org_id, _get_org_sdk
        token = _current_org_id.set("team-abc")
        try:
            assert isinstance(_get_org_sdk(), TortoiseSDK)
        finally:
            _current_org_id.reset(token)

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_http_allowed_populated_default_deny(self):
        from tortoise.mcp_auth import HTTP_ALLOWED
        from tortoise.tool_registry import TOOL_REGISTRY
        assert "tortoise_ingest_corpus" not in HTTP_ALLOWED
        # ⛔ A LIVE, NON-SERVABLE TOOL, not a remembered one (#11609 lane P12). This
        # spot-check used to name `tortoise_org_create`, which the registry no longer
        # carries — a "not in the allow-list" assertion over a nonexistent name is
        # vacuously true and proves nothing. Read the excluded set off the declaration
        # instead, so the claim is that the allow-list excludes what the registry
        # declares unservable.
        excluded = {e.name for e in TOOL_REGISTRY if not e.http_policy}
        assert "tortoise_index_sources_from_directory" in excluded
        assert not (excluded & HTTP_ALLOWED), sorted(excluded & HTTP_ALLOWED)
        # ⛔ A LIVE WRITE DOOR, not a remembered one: this spot-check is here to prove
        # the allow-list is POPULATED with writes, so it must name a door the registry
        # still advertises. It named `tortoise_create_point` until #11609 lane P1
        # retired that door forward into `create_entity`'s `type="point"` arm — at
        # which point `HTTP_ALLOWED` (derived from the live surface) correctly stopped
        # carrying it and this assertion became a stale-name red, not a finding.
        assert "tortoise_create_entity" in HTTP_ALLOWED
        # …and a live READ, for the same reason. ⛔ `tortoise_query` was this name until
        # #11609 lane P12 ARCHIVED it; `tortoise_search_knowledge` is the container its
        # retired pointers now name, and it is `maintenance` (its reads record a ledger
        # entry), so it proves the allow-list carries the read/refresh tiers too.
        assert "tortoise_search_knowledge" in HTTP_ALLOWED


# ── Auth: pre-tool-leak ─────────────────────────────────────────────────────

class TestAuthPreLeak:
    def test_unauthenticated_tools_list_401_no_leak(self, mcp_client):
        tc, _ = mcp_client
        tc.headers.pop("Authorization", None)
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 401
        body = _parse_sse_json(r)
        assert body is not None and "error" in body
        assert "tortoise_" not in r.text  # no tool leak

    def test_bearer_empty_token_401(self, mcp_client):
        tc, _ = mcp_client
        tc.headers["Authorization"] = "Bearer "
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 401
        body = _parse_sse_json(r)
        assert body is not None and "Bearer tt_" in body["error"]["message"]

    def test_successful_auth_writes_last_used_at(self, mcp_client,
                                                 seeded_registry_sdk):
        """#1854 (review P2): a successful MCP resolution bumps the APIKey
        node's last_used_at (best-effort #685 write-through) — a recovery
        key used ONLY via MCP must not read as never-used to the NULL-first
        recovery rotation (that would rotate a LIVE MCP credential).
        Telemetry-write failures never gate auth (try/except swallow)."""
        tc, _ = mcp_client
        sdk, _ = seeded_registry_sdk
        reg = sdk._get_registry()
        # `reg` is a FalkorDB `Graph`, not the SDK: its public door is `query`
        # (`_query` is the vendor's private delegate — #13899 review P2).
        rows = reg.query(
            "MATCH (k:APIKey) RETURN k.last_used_at",
        ).result_set
        assert rows and rows[0][0] is None  # fresh key: never used
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200, r.text
        rows = reg.query(
            "MATCH (k:APIKey) RETURN k.last_used_at",
        ).result_set
        assert rows and rows[0][0] is not None  # write-through bumped it

    def test_bearer_wrong_prefix_401(self, mcp_client):
        tc, _ = mcp_client
        tc.headers["Authorization"] = "Bearer not-tt-prefix"
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 401

    def test_auth_registry_down_returns_503_not_500(self, mcp_client):
        """Registry graph unreachable → 503 JSON-RPC, never 500/stack-trace."""
        import tortoise.mcp_auth as ma
        tc, key = mcp_client  # keep valid token so auth reaches the registry path  # noqa: RUF059

        class _DownSDK:
            def apikey_verify(self, token):
                raise ConnectionError("Connection refused")

        orig_init = ma.OrgResolutionMiddleware._get_registry_sdk
        ma.OrgResolutionMiddleware._get_registry_sdk = lambda self: _DownSDK()
        try:
            r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 503
            body = _parse_sse_json(r)
            assert body is not None and "error" in body
        finally:
            ma.OrgResolutionMiddleware._get_registry_sdk = orig_init

    def test_revoked_key_fails_after_cache_expiry(self, tmp_path):
        """#16444: revoking a key immediately evicts warm OrgResolutionMiddleware
        cache entries (0s stale window) and also rejects on a fresh app (401)."""
        from starlette.testclient import TestClient  # noqa: F401, I001
        from tortoise.mcp_server import create_http_app

        db_path = str(tmp_path / "rev.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg_sdk._org_create("rev-team")
        key_info = reg_sdk._apikey_create(team["id"], "t")
        key = key_info["api_key"]
        headers = {"Authorization": f"Bearer {key}",
                   "Accept": "application/json, text/event-stream",
                   "Content-Type": "application/json"}

        app = create_http_app(allowed_origins=[], _registry_sdk=reg_sdk)
        tc = _mounted_test_client(app)
        with tc:
            # Auth passes (cache populated)
            r = tc.post("/mcp", headers=headers,
                        json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 200
            # Revoke the key in the registry -> immediately evicts warm cache (#16444)
            key_id = key_info["id"]
            reg_sdk._apikey_revoke(key_id)
            r = tc.post("/mcp", headers=headers,
                        json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 401
        # FRESH app (empty cache) → registry check runs → revoked → 401
        app2 = create_http_app(allowed_origins=[], _registry_sdk=reg_sdk)
        tc2 = _mounted_test_client(app2)
        with tc2:
            r = tc2.post("/mcp", headers=headers,
                         json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert r.status_code == 401


# ── #3144 / #3812: the auth-plane 503's Retry-After contract, EXECUTED ──────

class TestAuthRetryAfterContract:
    """#3144 / #3812 — the idle → first-request path, executed end to end.

    #3144's reported symptom is the **MCP startup connect**: a client connects
    eagerly at session start (Pi's ``mcp-client``: a 15s connect budget and NO
    retry), a single ``503`` during org resolution is logged, and the whole
    session runs with **zero** Tortoise tools. The app-side lever is therefore
    the response CONTRACT on the auth-plane 503: a retryable failure a client
    can act on, not a bodyless rejection it cannot distinguish from an outage.

    #3812's acceptance is that the contract is asserted by EXECUTING the path:
    a header assertion pinned to source text cannot fail and is not evidence.
    These tests drive the real mounted MCP ASGI app through the real sequence
    (warm resolution → idle past the 60s cache TTL → cold re-resolve → retry),
    so removing the ``Retry-After`` header makes them red.
    """

    @pytest.fixture
    def idle_mcp_client(self, tmp_path, monkeypatch):
        """Mounted MCP app plus a handle on its OrgResolutionMiddleware.

        The middleware instance owns the per-token 60s resolution cache, so
        holding a reference to it is how the test reaches the
        idle → first-request path deterministically (no real 60s sleep).
        """
        import tortoise.mcp_auth as ma
        from tortoise.mcp_server import create_http_app

        db_path = str(tmp_path / "retry.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg_sdk._org_create("retry-team")
        key = reg_sdk._apikey_create(team["id"], "retry")["api_key"]

        made: list = []
        orig_init = ma.OrgResolutionMiddleware.__init__

        def _capture(self, *a, **kw):
            orig_init(self, *a, **kw)
            made.append(self)

        monkeypatch.setattr(ma.OrgResolutionMiddleware, "__init__", _capture)
        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg_sdk)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            yield tc, key, made, reg_sdk

    @staticmethod
    def _warm_and_age_idle_cache(idle_mcp_client):
        """Warm the token→org cache, then age it past the 60s TTL.

        Returns the live middleware, whose cache entry is now stale — the
        state the process is in for the first request after an idle period,
        which forces a fresh control-plane resolution: the cold path #3144
        reports. (The middleware is instantiated lazily on the warm request,
        as it is in production.)
        """
        tc, key, made, _reg_sdk = idle_mcp_client
        # 1) A warm request resolves and caches the token → org mapping.
        warm, _ = _mcp_post(tc, {"jsonrpc": "2.0", "method": "tools/list",
                                 "id": 1})
        assert warm.status_code == 200, warm.text
        assert made, "OrgResolutionMiddleware was never instantiated"
        middleware = made[0]
        assert key in middleware._cache, "the warm request did not cache"
        # 2) Idle: age the cached resolution past the middleware's 60s TTL.
        ts, org, limits = middleware._cache[key]
        middleware._cache[key] = (ts - 61.0, org, limits)
        return middleware

    @staticmethod
    def _first_503_after_idle(tc, monkeypatch, rid: int, configured):
        """Drive the idle→first-request path once; return ``(raw, seconds)``.

        ``configured is None`` DELETES ``TORTOISE_MCP_AUTH_RETRY_AFTER`` —
        the production default — so the unset path is proven on the WIRE and
        not only against the resolver unit test. Without this a change that
        emits the header only when the knob is explicitly set stays green
        while the common deployment advertises no back-off at all (#3144).

        Re-armed for each call: the failed resolution does NOT write the
        cache, so the seeded stale entry is still stale and every request
        here takes the cold re-resolve path.
        """
        import tortoise.mcp_auth as ma
        if configured is None:
            monkeypatch.delenv("TORTOISE_MCP_AUTH_RETRY_AFTER", raising=False)
        else:
            monkeypatch.setenv("TORTOISE_MCP_AUTH_RETRY_AFTER", configured)
        resp, body = _mcp_post(
            tc, {"jsonrpc": "2.0", "method": "tools/list", "id": rid})
        assert resp.status_code == 503, resp.text
        # A real HTTP response with a JSON-RPC body — the zero-byte shape
        # in #3144's field report is proxy-generated, never app-side
        # (#3709).
        assert resp.content, "zero-byte 503 body"
        assert body is not None and body["error"]["code"] == ma.ERR_REGISTRY, body
        raw = resp.headers.get("Retry-After")
        assert raw is not None, (
            "the auth-plane 503 carries no Retry-After — an MCP client "
            "has no instruction to back off and gives up on the startup "
            "connect")
        # int() raises on an HTTP-date or garbage → not parseable.
        seconds = int(raw)
        return raw, seconds

    def test_idle_first_request_503_is_retryable_and_the_retry_resolves(
            self, idle_mcp_client, monkeypatch):
        tc, _key, _made, reg_sdk = idle_mcp_client
        self._warm_and_age_idle_cache(idle_mcp_client)

        # 3) The control plane / registry is cold or unreachable on the
        #    re-resolve (twice: it recovers for the retry leg).
        calls = {"n": 0}
        real_verify = reg_sdk._apikey_verify

        def _cold_then_healthy(token):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise ConnectionError("control plane cold / connection refused")
            return real_verify(token)

        # #12901 wave 2: public `apikey_verify` closed; its body is the private seam.
        monkeypatch.setattr(reg_sdk, "_apikey_verify", _cold_then_healthy)

        # 4) The contract: a parseable Retry-After in a sane range, pinned to
        #    the CONFIGURED value. Removing the header makes this RED (#3812's
        #    acceptance). The value is read back off the wire and slept below
        #    — the test honours what the SERVER advertised, not a number it
        #    chose itself. (The clamp itself is proven separately, on the
        #    wire, in test_default_and_out_of_range_knobs_reach_the_wire.)
        _, first = self._first_503_after_idle(tc, monkeypatch, 2, "3")
        assert 1 <= first <= 3600, f"Retry-After out of sane range: {first}"
        # PIN the advertised value. A range check alone would let a hardcoded
        # in-range literal pass — and a value at the 3600s ceiling would hang
        # the `time.sleep` below for an hour.
        assert first == 3, (
            f"the 503 advertised {first}s, not the configured "
            "TORTOISE_MCP_AUTH_RETRY_AFTER=3 — the knob is not wired to the wire")
        assert calls["n"] == 1, (
            "the stale cache entry was served — this is not the idle path")

        # A SECOND configured value: together with the first this pins the
        # knob→wire wiring against ANY hardcoded literal (no single literal can
        # satisfy both 3 and 2), which a one-value pin cannot.
        _, advertised = self._first_503_after_idle(tc, monkeypatch, 3, "2")
        assert advertised == 2, (
            f"the 503 advertised {advertised}s, not the configured "
            "TORTOISE_MCP_AUTH_RETRY_AFTER=2 — the value is not read at CALL time")
        assert calls["n"] == 2, "the second request did not re-resolve"

        # 5) The retry leg, after EXACTLY the advertised delay: the dependency
        #    has recovered, and the request must RESOLVE — not be served a
        #    mocked back-off acknowledgement, and not be answered from a
        #    refreshed stale cache without re-consulting the dependency.
        time.sleep(advertised)
        retry, retry_body = _mcp_post(
            tc, {"jsonrpc": "2.0", "method": "tools/list", "id": 4})
        assert retry.status_code == 200, retry.text
        assert retry_body is not None and "result" in retry_body, retry_body
        assert retry_body["result"]["tools"], "tools/list resolved empty"
        assert calls["n"] == 3, (
            "the retry did not re-consult the recovered dependency — it was "
            "served from cache, so this proves no resolution")

    def test_default_and_out_of_range_knobs_reach_the_wire(
            self, idle_mcp_client, monkeypatch):
        """The UNSET default and the CLAMP must be proven ON THE WIRE.

        Two regressions the configured-value test above cannot see:

        * **unset** — the production default. If the header is emitted only
          when the knob is explicitly set, the common deployment advertises
          NO ``Retry-After``: exactly the defect #3144 removes.
        * **out of range** — the resolver clamps, but nothing above ties the
          value actually emitted to it. A raw ``os.environ.get(..., "5")``
          keeps every configured-value assertion green while the server
          advertises ``Retry-After: 0`` (a busy-retry hammer against a down
          dependency) or an absurd ``99999``.

        No sleep on the advertised delay here — this asserts the bytes the
        server hands a client, it does not wait them out.
        """
        import tortoise.mcp_auth as ma

        tc, _key, _made, reg_sdk = idle_mcp_client
        self._warm_and_age_idle_cache(idle_mcp_client)

        calls = {"n": 0}

        def _always_cold(token):
            calls["n"] += 1
            raise ConnectionError("control plane cold / connection refused")

        monkeypatch.setattr(reg_sdk, "_apikey_verify", _always_cold)

        # (a) UNSET → the production default, on the wire.
        raw, seconds = self._first_503_after_idle(tc, monkeypatch, 2, None)
        assert raw == "5", (
            f"with TORTOISE_MCP_AUTH_RETRY_AFTER unset the 503 advertised "
            f"{raw!r}, not the default 5 — the header is emitted only when the "
            "knob is explicitly set, so a default deployment advertises no "
            "back-off at all (#3144)")
        assert seconds == 5

        # (b) Below the floor: never advertise 0 (a busy-retry hammer).
        raw, _ = self._first_503_after_idle(tc, monkeypatch, 3, "0")
        assert raw == "1", (
            f"TORTOISE_MCP_AUTH_RETRY_AFTER=0 reached the wire as {raw!r} — "
            "the clamp is not applied to the value the server emits")
        assert raw == str(ma._resolve_auth_retry_after_s()), (
            "the emitted header is not the clamped resolver's output")

        # (c) Above the ceiling: never advertise an absurd window.
        raw, _ = self._first_503_after_idle(tc, monkeypatch, 4, "99999")
        assert raw == "3600", (
            f"TORTOISE_MCP_AUTH_RETRY_AFTER=99999 reached the wire as {raw!r} "
            "— the clamp is not applied to the value the server emits")
        assert raw == str(ma._resolve_auth_retry_after_s()), (
            "the emitted header is not the clamped resolver's output")
        assert calls["n"] == 3, "a request did not take the cold re-resolve path"

    @pytest.mark.parametrize("raw,expected", [
        (None, 5),        # unset → default
        ("1", 1),        # floor is allowed (a 1s back-off is honest)
        ("45", 45),
        ("0", 1),         # never advertise 0 (a busy-retry hammer)
        ("-9", 1),
        ("99999", 3600),  # never advertise an absurd window
        ("nonsense", 5),  # unparseable → default
    ])
    def test_auth_retry_after_resolver_clamps_to_a_sane_range(
            self, monkeypatch, raw, expected):
        import tortoise.mcp_auth as ma
        if raw is None:
            monkeypatch.delenv("TORTOISE_MCP_AUTH_RETRY_AFTER", raising=False)
        else:
            monkeypatch.setenv("TORTOISE_MCP_AUTH_RETRY_AFTER", raw)
        assert ma._resolve_auth_retry_after_s() == expected


# ── #2202: tortoise_health truth on the hosted surface ────────────────

class TestTortoiseHealthTruth:
    """#2202 — the hosted MCP tool tortoise_health must report the same truth
    as the server /health: ok when the served graph is healthy, degraded only
    on a real probe failure. Pre-#2202 the tool probed monitoring's
    module-global SDK handle, which the HTTP hosted surface never registers —
    every onboarding call reported degraded / no_sdk_registered while /health
    (fresh SDK probe of the same DB) said ok. The tool must instead probe the
    request-scoped TEAM SDK (the graph it actually serves) like every other
    tool."""

    @staticmethod
    def _tool_result(body):
        """Dict-shaped tool results come back inline or as content[].text JSON
        depending on the FastMCP call path — handle both."""
        result = body.get("result", {}) if body else {}
        if isinstance(result, dict) and "content" in result:
            # The PAYLOAD is `content[0]`; every other block is appended LAST by
            # the dispatch seam (the #3883 retirement warning, #10084's graph
            # disclosure). Joining all blocks turned a WRITE into `{"text": …}`
            # instead of failing loudly once a disclosure block appeared.
            blocks = [c for c in result["content"] if isinstance(c, dict)]
            text = blocks[0].get("text", "") if blocks else ""
            if text:
                import json
                try:
                    return json.loads(text)
                except ValueError:
                    return {"text": text}
        return result

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_tortoise_health_ok_over_tenant_http(self, tmp_path, monkeypatch):
        """A healthy team's tortoise_health reads ok — never the onboarding
        no_sdk_registered lie. Pins its own embedded store (the shared default
        ~/.tortoise store is a cross-suite singleton; per-test isolation keeps
        this green on both lanes)."""
        from tortoise.mcp_server import create_http_app

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db = str(tmp_path / "health.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db)
        reg = TortoiseSDK(db_path=db, namespace="registry")
        team = reg._org_create("health-truth-team")
        key = reg._apikey_create(team["id"], "h")["api_key"]

        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/call",
                                     "params": {"name": "tortoise_health",
                                                "arguments": {}}})
            assert r.status_code == 200, r.text
            result = self._tool_result(body)
            assert result.get("status") == "ok", body
            assert result.get("db", {}).get("ok") is True
            assert result.get("falkordb") == "connected"
            assert "no_sdk_registered" not in str(result)
            assert isinstance(result.get("graph_size"), int)

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_tortoise_health_probes_team_graph_not_registry(self, tmp_path,
                                                             monkeypatch):
        """The tool's db/graph_size come from the SERVED team graph — probing
        the registry namespace would auto-create/report a different graph
        (#669 discipline: health probes never open the registry namespace).
        Seed one point as the team, then assert graph_size reflects it."""
        from tortoise.mcp_server import create_http_app

        # Deterministic embedded env (mirrors the quota fixtures): the team
        # graph lives on this DB, so graph_size is asserted against the same
        # store the request-scoped SDK serves.
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db = str(tmp_path / "health.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db)
        reg = TortoiseSDK(db_path=db, namespace="registry")
        team = reg._org_create("health-truth-team")
        # ⚠️ No cap is written here, deliberately. Review round 15 found the write
        # was aimed at `_get_proj().g` (a silent no-op — Team lives in the
        # REGISTRY graph), and re-aiming it does not make it honest: nothing in
        # this test consumes `max_points`, and the free tier's `max_graph_nodes` is
        # 10,000, so `= 1000` could only TIGHTEN. A setup write no assertion
        # consumes is dropped, not re-aimed (#4282 review 18, F4).
        key = reg._apikey_create(team["id"], "h")["api_key"]

        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            # Seed through the served surface (create_point resolves the same
            # team SDK the health probe uses).
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/call",
                                     "params": {"name": "tortoise_create_point",
                                                "arguments": {"kind": "statement",
                                                              "content": "health-truth seed"}}})
            assert r.status_code == 200, r.text
            assert "error" not in str(body), body
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 2,
                                     "method": "tools/call",
                                     "params": {"name": "tortoise_health",
                                                "arguments": {}}})
            assert r.status_code == 200, r.text
            result = self._tool_result(body)
            assert result.get("status") == "ok", body
            assert result.get("graph_size") >= 1, body


# ── GET /mcp metadata ───────────────────────────────────────────────────────

class TestGetMetadata:
    def test_get_metadata_no_auth(self, mcp_client):
        tc, _ = mcp_client
        tc.headers.pop("Authorization", None)
        # Non-SSE Accept (curl/browser/self-test probe). SDK-style Accepts
        # containing text/event-stream get 405 instead — see the next test.
        tc.headers["Accept"] = "application/json"
        r = tc.get("/mcp")
        assert r.status_code == 200
        body = r.json()
        assert body["protocol"] == "mcp"
        assert body["transport"] == "streamable-http"

    def test_get_sse_accept_returns_405_not_json(self, mcp_client):
        """Epic #529 (T8): Streamable HTTP clients open a GET listener with
        Accept: text/event-stream. The JSON self-test body there fails their
        JSON-RPC parse and aborts the connection (observed with the MCP TS
        SDK / pi mcp-client). Spec answer for servers without an SSE stream
        is 405 — SDKs continue without server-initiated notifications."""
        tc, _ = mcp_client  # authed, as a real client's GET listener is
        r = tc.get("/mcp", headers={"Accept": "text/event-stream"})
        assert r.status_code == 405
        # Plain (non-SSE) GET still serves the metadata self-test.
        r2 = tc.get("/mcp", headers={"Accept": "application/json"})
        assert r2.status_code == 200
        assert r2.json()["protocol"] == "mcp"


# ── Team isolation ──────────────────────────────────────────────────────────

class TestTeamIsolation:
    def test_two_tenants_isolated(self, tmp_path):
        """Team A's points invisible to Team B (different keys)."""
        from tortoise.mcp_server import create_http_app

        db_path = str(tmp_path / "iso.db")
        sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team_a = sdk._org_create("tenant-a")
        ka = sdk._apikey_create(team_a["id"], "t")["api_key"]
        team_b = sdk._org_create("tenant-b")
        kb = sdk._apikey_create(team_b["id"], "t")["api_key"]

        app = create_http_app(allowed_origins=[], _registry_sdk=sdk)
        tc = _mounted_test_client(app)
        tc.headers["Accept"] = "application/json, text/event-stream"
        tc.headers["Content-Type"] = "application/json"
        with tc:
            # A creates a point
            r = tc.post("/mcp", headers={"Authorization": f"Bearer {ka}"},
                        json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                              "params": {"name": "tortoise_create_point",
                                         "arguments": {"kind": "statement",
                                                       "content": "A secret"}}})
            assert r.status_code == 200, r.text
            # B queries — must not see A's point
            r = tc.post("/mcp", headers={"Authorization": f"Bearer {kb}"},
                        json={"jsonrpc": "2.0", "method": "tools/call", "id": 2,
                              "params": {"name": "tortoise_search_knowledge",
                                         "arguments": {"query": "A secret"}}})
            assert r.status_code == 200
            body = _parse_sse_json(r)
            result = body.get("result", {}) if body else {}
            # result is a page ({results: [...]}), a wrapped list ({"result": [...]}) or
            # a bare list; every shape must be EMPTY across tenants.
            if isinstance(result, list):
                items = result
            elif isinstance(result.get("result"), list):
                items = result["result"]
            else:
                items = result.get("results", [])
            assert len(items) == 0

    def test_contextvar_propagates_to_tool(self, mcp_client):
        tc, key = mcp_client  # noqa: RUF059
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                  "params": {"name": "tortoise_check_structure",
                                             "arguments": {}}})
        assert r.status_code == 200


# ── #395: tortoise_compute_confidence HTTP contract ─────────────────────

class TestComputeConfidenceHTTP:
    """AC7 — the no-arg HTTP disable-contract (#395 delta C).

    The request-scoped SDK (mcp_auth.py _get_org_sdk) has empty in-memory
    dirty state over HTTP, so the SDK no-arg path would silently return {}
    where today it runs whole-graph EP (the #7288 timeout surface). The
    transport-aware branch lives in the handler: no-arg over HTTP →
    diagnostic "no_dirty_state_http"; factors/anchors still work.
    """

    @staticmethod
    def _unwrap(body: dict) -> dict:
        """MCP tool results carry {content, structuredContent} — return the
        structured payload."""
        result = body.get("result", {})
        sc = result.get("structuredContent")
        if sc is not None:
            return sc
        # Fallback: parse the embedded JSON text.
        for item in result.get("content", []):
            text = item.get("text")
            if text:
                import json as _json
                try:
                    return _json.loads(text)
                except Exception:
                    continue
        return result

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_noarg_over_http_returns_no_dirty_state(self, mcp_client):
        """No-arg (no factors/anchors) over HTTP → no_dirty_state_http."""
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call",
                                  "id": 1,
                                  "params": {"name": "tortoise_compute_confidence",
                                              "arguments": {}}})
        assert r.status_code == 200, r.text
        body = _parse_sse_json(r)
        assert body is not None
        result = self._unwrap(body)
        assert result.get("diagnostic") == "no_dirty_state_http", result
        assert result.get("confidences") == {}
        assert result.get("iterations") == 0
        assert result.get("converged") is True

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_factors_over_http_still_work(self, mcp_client, monkeypatch):
        """Explicit factors over HTTP pass through to the real EP path (no
        no_dirty_state_http) — the disable-contract is no-arg only."""
        import tempfile as _tf  # noqa: I001
        import tortoise.mcp_server as ms
        tc, _ = mcp_client
        # The fixture's request-scoped team SDK would open the same embedded
        # store the registry SDK holds (single-writer #6761) — route the
        # handler to a fresh-path SDK so the pass-through is testable.
        def _fresh_sdk():
            sdk = TortoiseSDK(os.path.join(
                _tf.mkdtemp(prefix="tt_395_http_"), "http.db"))
            return sdk
        monkeypatch.setattr(ms, "_get_org_sdk", _fresh_sdk)
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call",
                                  "id": 1,
                                  "params": {"name": "tortoise_compute_confidence",
                                              "arguments": {"factors": ["missing-op"]}}})
        assert r.status_code == 200, r.text
        body = _parse_sse_json(r)
        assert body is not None
        result = self._unwrap(body)
        # Factors path runs (returns the vacuous-run shape on an empty graph),
        # NOT the HTTP no-arg disable contract.
        assert "no_dirty_state_http" not in str(result), result
        assert "confidences" in result

    def test_anchors_none_over_http_clamped(self, monkeypatch):
        """anchors + max_hops=None over HTTP is clamped to a deterministic
        bounded default (whole-component BFS is unbounded on a multi-tenant
        surface). The JSON-RPC schema rejects null before the handler, so the
        clamp is exercised at the handler level directly (defensive protection
        for non-schema callers)."""
        import tortoise.mcp_server as ms
        from tortoise.mcp_auth import _transport_mode
        seen: dict = {}

        def _spy_sdk():
            sdk = object.__new__(TortoiseSDK)  # stub — handler only forwards
            orig_cc = lambda *a, **k: seen.update(max_hops=k.get("max_hops")) or {}  # noqa: E731
            sdk._compute_confidence = orig_cc
            return sdk
        monkeypatch.setattr(ms, "_get_org_sdk", _spy_sdk)
        monkeypatch.setattr(ms, "_parse", lambda x: x)
        token = _transport_mode.set("http")
        try:
            result = ms.tortoise_compute_confidence(anchors=["a1"], max_hops=None)
        finally:
            _transport_mode.reset(token)
        assert seen.get("max_hops") == 1, f"max_hops clamped, got {seen}"
        assert result == {}  # stubbed SDK returns {} — clamp verified pre-delegation


# ── Rate limit ──────────────────────────────────────────────────────────────

class TestRateLimit:
    def test_101st_post_429(self, tmp_path, monkeypatch):
        """101st POST in the window → 429.

        Self-contained: clears RATE_LIMIT_DISABLED (test_hosted_api.py sets it
        at module scope) and builds a fresh app so the limiter is enabled
        regardless of session order.
        """
        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        from tortoise.mcp_server import create_http_app
        # Fresh registry + app with rate limiting enabled
        db_path = str(tmp_path / "rl.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg_sdk._org_create("rl-team")
        key = reg_sdk._apikey_create(team["id"], "t")["api_key"]
        app = create_http_app(allowed_origins=[], _registry_sdk=reg_sdk)
        tc = _mounted_test_client(app)
        tc.headers.update({"Authorization": f"Bearer {key}",
                           "Accept": "application/json, text/event-stream",
                           "Content-Type": "application/json"})
        with tc:
            statuses = []
            for _ in range(101):
                r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
                statuses.append(r.status_code)
            assert statuses[-1] == 429
            assert sum(1 for s in statuses if s == 429) >= 1

    def test_clientless_request_still_returns_with_an_explicit_key(
            self, monkeypatch):
        """#5397 review: the widening for the Request-FREE arm must not widen
        the HTTP callers that already pass a Request.

        The pre-#2050 guard (``not request.client``) is restored FIRST, so a
        client-less Request charges NOTHING whether or not an explicit ``key``
        is supplied. Pinned on the reviewer's worst case: the per-IP dimension
        of ``invite-accept`` collapsing into one shared
        ``("invite-accept", "ip", None)`` bucket across unrelated tokens.
        The Request-free arm keeps enforcing on the SAME store, so the guard
        cannot be dropped without failing this test's second half.

        ⛔ This test used to live in `TestPackInstallRateBudget` and was swept
        away with it in #11609 batch 1 — but its SUBJECT was never the tool: the
        `pack_manifest` key was only a bucket label. It pins two primitives of
        `hosted_api._check_ip_bucket_rate_limit`, so it belongs beside the other
        rate-limit tests; the bucket labels are arbitrary and the MCP arm's
        per-team key is what #2050 added.
        """
        from collections import defaultdict

        from fastapi import HTTPException
        from starlette.requests import Request

        import tortoise.hosted_api as ha_mod

        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        store = defaultdict(list)
        lock = asyncio.Lock()
        req = Request({"type": "http", "method": "POST",
                       "path": "/invites/accept", "headers": [],
                       "query_string": b"", "client": None})

        async def _scenario():
            kw = {"buckets": store, "lock": lock, "limit": 1,
                  "window_s": 3600, "detail": "rate limited",
                  "retry_after_s": None}
            # A client-less Request: both attempts ADMITTED, nothing charged.
            for _ in range(2):
                await ha_mod._check_ip_bucket_rate_limit(
                    req, key=("invite-accept", "ip", None), **kw)
            assert store == {}, (
                "a client-less Request charged an explicit key — an existing "
                f"caller now enforces where it used to return: {dict(store)}")
            # The Request-free arm charges the SAME store and refuses at limit.
            await ha_mod._check_ip_bucket_rate_limit(
                None, key=("team-x", "agent-op"), **kw)
            with pytest.raises(HTTPException) as exc:
                await ha_mod._check_ip_bucket_rate_limit(
                    None, key=("team-x", "agent-op"), **kw)
            assert exc.value.status_code == 429

        asyncio.run(_scenario())


# ── #2050: pack_install consumes the pack_manifest budget ──────────────────

class TestPackInstallRateBudgetMoved:
    """The `pack_manifest` MCP rate budget is GONE with its only MCP door.

    #11609 batch 1 ARCHIVED `tortoise_pack_install` (no destination in the approved
    surface), so the in-process install path these three tests drove no longer
    exists: there is no handler, no registry row, and no `tools/call` to charge a
    budget. Restoring a door to keep the tests alive would resurrect the removal.

    The `pack_manifest` budget itself is LIVE and still pinned where it still has a
    door: `tests/test_pack_manifest_store.py::TestUploadRateLimit` covers the REST
    twin `POST /v1/packs/manifests` (refusal at the limit, independence from the
    export budget, no charge on a 401). The MCP arm's distinguishing property —
    PER-TEAM rather than per-IP, because the seam has no `Request` — now has no
    live caller; `tortoise/mcp_server.py::_check_mcp_op_budget` keeps the seam with
    `_MCP_BUDGETED_OPS` empty and says so, rather than shipping a second
    implementation the next budgeted op would have to choose between.

    This class asserts the MCP door stays removed, so a future lane cannot quietly
    re-add the tool and leave the budget half-uncovered.
    """

    def test_the_mcp_door_is_not_served(self):
        import tortoise.mcp_server as ms
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        served = {t.name for t in TOOL_REGISTRY} | {t.name for t in RETIRED_TOOL_REGISTRY}
        assert "tortoise_pack_install" not in served
        assert not hasattr(ms, "tortoise_pack_install")


class TestTheBudgetSeamStillCharges:
    """#2050's seam must keep WORKING now that its only member is archived.

    #11609 batch 1 emptied `_MCP_BUDGETED_OPS`, which makes
    `_check_mcp_op_budget` return on its first line for every call: the suite is
    green and NOTHING proves the seam charges, converts a 429 into a tool
    refusal, or skips the lane with no tenant to bill. The three end-to-end tests
    it replaced were the only proof, and they needed the archived tool. These
    probes drive the seam directly, so the next budgeted op inherits a charging
    path that is known to FIRE — not an inert enforcer that appears to protect a
    budget whose refusal can never be reached.
    """

    @staticmethod
    def _ground(monkeypatch, name, *, refuse=False):
        """Insert a map entry + a stand-in budget for the duration of a call."""
        import tortoise.hosted_api as ha_mod
        import tortoise.mcp_server as ms

        charged = []

        async def fake_check(op, org):
            charged.append((op, org))
            if refuse:
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=429,
                    detail="Rate limit exceeded for pack_manifest",
                    headers={"Retry-After": "600"},
                )

        monkeypatch.setitem(ms._MCP_BUDGETED_OPS, name, "pack_manifest")
        monkeypatch.setattr(ha_mod, "_check_sensitive_op_budget", fake_check)
        return ms, charged

    def test_an_entry_in_the_map_charges_the_shared_team_bucket(self, monkeypatch):
        ms, charged = self._ground(monkeypatch, "tortoise_probe_budgeted")
        asyncio.run(ms._check_mcp_op_budget("tortoise_probe_budgeted", "team-1"))
        assert charged == [("pack_manifest", "team-1")], (
            "a tool named in `_MCP_BUDGETED_OPS` did not charge its mapped op — "
            f"the seam is inert: {charged}"
        )

    def test_the_budget_refusal_reaches_the_caller_as_a_ToolError(self, monkeypatch):
        """A 429 must become an MCP refusal carrying Retry-After, not a 500."""
        from fastmcp.exceptions import ToolError

        ms, charged = self._ground(monkeypatch, "tortoise_probe_budgeted", refuse=True)
        with pytest.raises(ToolError) as excinfo:
            asyncio.run(ms._check_mcp_op_budget("tortoise_probe_budgeted", "team-1"))
        assert charged, "the seam never called the budget"
        message = str(excinfo.value)
        assert "Rate limit exceeded for pack_manifest" in message, message
        assert "Retry-After: 600s" in message, message

    def test_an_unmapped_name_charges_nothing(self, monkeypatch):
        """The map is the switch: today's empty map must mean NO charge."""
        import tortoise.hosted_api as ha_mod
        import tortoise.mcp_server as ms

        detonated = []

        async def explode(op, org):
            detonated.append((op, org))

        monkeypatch.setattr(ha_mod, "_check_sensitive_op_budget", explode)
        assert "tortoise_probe_unmapped" not in ms._MCP_BUDGETED_OPS
        asyncio.run(ms._check_mcp_op_budget("tortoise_probe_unmapped", "team-1"))
        assert detonated == [], "an unmapped tool charged the sensitive-op budget"

    def test_the_selfhost_lane_is_skipped_there_is_no_tenant_to_bill(self, monkeypatch):
        """No org, and the self-host placeholder org, are both exempt by design."""
        from tortoise.mcp_auth import SELFHOST_ORG_ID

        ms, charged = self._ground(monkeypatch, "tortoise_probe_budgeted")
        asyncio.run(ms._check_mcp_op_budget("tortoise_probe_budgeted", SELFHOST_ORG_ID))
        asyncio.run(ms._check_mcp_op_budget("tortoise_probe_budgeted", ""))
        assert charged == [], f"a lane with no tenant to bill was charged: {charged}"


class TestExcludedTools:
    def test_excluded_absent_from_tools_list(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200
        names = [t["name"] for t in _parse_sse_json(r)["result"]["tools"]]
        assert "tortoise_org_create" not in names
        assert "tortoise_backfill_v25" not in names
        assert "tortoise_ingest_corpus" not in names

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_excluded_call_errors(self, mcp_client):
        tc, _ = mcp_client
        # ⛔ The subject is the DECLARED-excluded set, read off the registry rather than
        # remembered: `tortoise_org_create` was this row's name and #11609 lane P12
        # ARCHIVED it, so calling it now answers "Unknown tool" — a different refusal
        # (not-registered) than the one this case is about (registered but HTTP-excluded).
        from tortoise.tool_registry import TOOL_REGISTRY

        excluded = next(e.name for e in TOOL_REGISTRY if not e.http_policy)
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                  "params": {"name": excluded, "arguments": {}}})
        assert r.status_code == 200  # JSON-RPC error inside result, not HTTP error
        body = _parse_sse_json(r)
        assert body is not None
        # FastMCP wraps the tool's dict return in result.content[0].text (JSON string)
        text = body.get("result", {}).get("content", [{}])[0].get("text", "") if body.get("result") else ""
        assert "-32004" in text or "not available over HTTP" in text, (excluded, text)


# ── Epic #888: onboarding tool retirement ────────────────────────

class TestOnboardingToolGating:
    """Surface pins around the onboarding tool group.

    Epic #888 item 2 retired the `run_onboarding` tools from a team's
    `tools/list` once that team's onboarding completed (`_ONBOARDING_TOOL_NAMES`
    + a 60s state gate). #4282 Phase 3.2 then removed those five tools from the
    MCP surface entirely — so the hide-list is empty and the listing assertion
    is now a REGRESSION PIN on the removal (an unregistered name can never be
    listed, in any state).

    The `_org_onboarding_complete` unit tests below (TTL cache, off-loop read,
    single-flight, fail-open) are unaffected by the removal and keep pinning
    that read's contract.
    """

    #: The five `run_onboarding` tool names that LEFT the MCP surface in
    #: #4282 Phase 3.2 (owner ruling 2026-09-22: `run_onboarding` dropped for
    #: `check_connection`; each capability survives as its own REST route in
    #: `tortoise/hosted_api.py` — see `tortoise/tool_registry.py`). They are
    #: asserted ABSENT in every state: an unregistered name can never be
    #: listed, so this is a regression pin on the removal itself.
    REMOVED_ONBOARDING_TOOLS = frozenset({
        "tortoise_onboarding_demo_create", "tortoise_onboarding_state",
        "tortoise_onboarding_github_connect", "tortoise_onboarding_github_status",
        "tortoise_onboarding_seed",
    })

    @staticmethod
    def _list_names(tc, key):
        r = tc.post("/mcp", headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }, json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200, r.text
        return {t["name"] for t in _parse_sse_json(r)["result"]["tools"]}

    def _build_client(self, tmp_path, monkeypatch, org_name):
        """Registry on TORTOISE_DB_PATH (so hosted_api onboarding-state reads
        hit the same graph the middleware authenticates against) + MCP app."""
        import os as _os  # noqa: F401, I001
        from tortoise.mcp_server import create_http_app
        db_path = str(tmp_path / f"{org_name}.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        reg = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg._org_create(org_name)
        key = reg._apikey_create(team["id"], "t")["api_key"]
        app = create_http_app(allowed_origins=[], _registry_sdk=reg)
        return _mounted_test_client(app), key, team["id"]

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_removed_onboarding_tools_are_never_listed(self, tmp_path,
                                                      monkeypatch):
        """#4282 Phase 3.2: the five `run_onboarding` tools left the MCP
        surface entirely, so NO team state can list them — not a fresh team,
        not one that completed onboarding. Their REST twins keep the
        capability (asserted in `test_onboarding_selfhost_w12`), so this is a
        surface pin, not a capability loss.

        The #3540 pin survives the removal and is the reason it is here:
        `tortoise_manage_sources` is the STEADY-STATE source-management
        surface, so it must stay listed AFTER onboarding completes — it is
        exactly why it was never in `_ONBOARDING_TOOL_NAMES`. A future lane
        adding it to that set would hide the only source-management tool from
        every onboarded team.
        """
        from tortoise.hosted_api import _update_onboarding_state  # noqa: I001
        from tortoise import mcp_server
        tc, key, org_id = self._build_client(tmp_path, monkeypatch, "onb-team")
        with tc:
            assert not (self.REMOVED_ONBOARDING_TOOLS
                        & self._list_names(tc, key)), (
                "removed onboarding tools are still advertised")
            _update_onboarding_state(org_id, onboarding_complete=True)
            mcp_server._onboarding_state_cache.clear()
            names = self._list_names(tc, key)
            assert not (self.REMOVED_ONBOARDING_TOOLS & names), (
                f"removed onboarding tools listed after completion: "
                f"{self.REMOVED_ONBOARDING_TOOLS & names}")
            # Steady-state surface unaffected. The point-shaped spot-check names the
            # ADVERTISED door: `tortoise_create_point` retired into `create_entity`'s
            # `type="point"` arm in #11609 lane P1 and is served only as a shim, so it
            # is (correctly) no longer listed — what this pin guards is that a
            # steady-state write doorway stays listed, not that door specifically.
            assert "tortoise_search_knowledge" in names
            assert "tortoise_create_entity" in names
            assert "tortoise_manage_sources" in names

    def test_gate_cache_no_refetch_within_ttl(self, monkeypatch):
        """P1-3: a second gate read within the 60s TTL must NOT re-hit the
        control plane — the per-team cache is the whole point of the review
        fix (previously 100% untested)."""
        from tortoise import mcp_server  # noqa: I001
        from tortoise import mcp_auth
        # Counted PER ORG: ``_org_onboarding_complete`` now awaits an offloaded
        # read on a PROCESS-lifetime pool, so a read submitted by an earlier
        # test can land inside this test's window. Org names are per-test
        # unique, and the TTL assertion is about THIS org's reads.
        #
        # Stub the SYNC projection (not ``_get_onboarding_state``): its graph leg
        # intermittently reports 'unavailable' when the shared embedded DB is
        # contended, which makes the real return an env-dependent fail-open
        # ``False`` — a PRE-EXISTING flake (``origin/main``'s own version of this
        # test asserts ``is True`` off the same stub and the same unchanged
        # ``_get_onboarding_projection``; measured 1 failure in 5 runs here). The
        # claim under test is the CACHE, so the offload seam stays in play while
        # the environment dependency is removed.
        calls = []
        def _state(org_id):
            calls.append(org_id)
            return {"onboarding_complete": True}
        monkeypatch.setattr("tortoise.hosted_api._get_onboarding_projection", _state)
        mcp_server._onboarding_state_cache.clear()
        tok = mcp_auth._current_org_id.set("cache-team")
        try:
            assert asyncio.run(mcp_server._org_onboarding_complete()) is True
            assert asyncio.run(mcp_server._org_onboarding_complete()) is True  # cached
            assert calls.count("cache-team") == 1, (
                f"re-fetched within TTL: {calls.count('cache-team')} reads")
        finally:
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()

    def test_gate_cache_ttl_expiry_refetches(self, monkeypatch):
        """P1-3: once the TTL elapses the next read re-queries the control
        plane (staleness window is bounded, not sticky-forever)."""
        from tortoise import mcp_server  # noqa: I001
        from tortoise import mcp_auth
        calls = []  # per-org; see test_gate_cache_no_refetch_within_ttl
        def _state(org_id):
            calls.append(org_id)
            return {"onboarding_complete": True}
        # Sync projection stubbed, not ``_get_onboarding_state`` — same
        # pre-existing embedded-DB flake as above; this test asserts the TTL,
        # not the projection.
        monkeypatch.setattr("tortoise.hosted_api._get_onboarding_projection", _state)
        monkeypatch.setattr(mcp_server, "_ONBOARDING_STATE_TTL", 0.0)
        mcp_server._onboarding_state_cache.clear()
        tok = mcp_auth._current_org_id.set("ttl-team")
        try:
            assert asyncio.run(mcp_server._org_onboarding_complete()) is True
            assert asyncio.run(mcp_server._org_onboarding_complete()) is True
            assert calls.count("ttl-team") == 2, (
                f"TTL=0 must refetch: {calls.count('ttl-team')} reads")
        finally:
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()

    def test_gate_failed_read_not_cached(self, monkeypatch):
        """P1-3: a failed control-plane read must NOT be cached as False —
        the next read retries (fail-open contract), so a transient outage
        never gets pinned into the cache (previously untested)."""
        from tortoise import mcp_server  # noqa: I001
        from tortoise import mcp_auth
        calls = []  # per-org; see test_gate_cache_no_refetch_within_ttl
        def _state(org_id):
            calls.append(org_id)
            if calls.count("retry-team") == 1:
                raise RuntimeError("transient")
            return {"onboarding_complete": False}
        monkeypatch.setattr("tortoise.hosted_api._get_onboarding_state", _state)
        mcp_server._onboarding_state_cache.clear()
        tok = mcp_auth._current_org_id.set("retry-team")
        try:
            # fail-open
            assert asyncio.run(mcp_server._org_onboarding_complete()) is False
            # retried read
            assert asyncio.run(mcp_server._org_onboarding_complete()) is False
            assert calls.count("retry-team") == 2, "failed read must not be cached"
            # and the successful False WAS cached now
            assert asyncio.run(mcp_server._org_onboarding_complete()) is False
            assert calls.count("retry-team") == 2, (
                "successful read should now be cached")
        finally:
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()

    def test_gate_read_runs_off_the_event_loop(self, monkeypatch):
        """#2924: the gate's MISS read must not run ON the event loop.

        The regression this pins: ``_org_onboarding_complete`` called the
        SYNCHRONOUS ``_get_onboarding_projection`` inline from ``async def
        list_tools`` — a PostgREST round trip over ``httpx.Client`` AND a fresh
        FalkorDB client construction (``ssl.create_default_context`` → TLS →
        ``Is_Sentinel``) on the single loop. ``py-spy`` caught the loop parked
        in exactly that chain while ``GET /health`` stalled 1.08 s on
        production, and the app's own heartbeat recorded ``loop_lag_max_ms`` =
        2033 ms; loopback ``/health`` answered in ~4 ms across 178 probes while
        10 of them stalled 0.9–2.2 s.

        Two signals, because they fail for different reasons: the observed
        thread name is the DIRECT falsifier (a blocking read on ``MainThread``),
        and the tick count is the INVARIANT a user feels (``/health`` keeps
        answering while the read is in flight). The tick assertion is kept WEAK
        on purpose — see its comment.
        """
        from tortoise import mcp_auth, mcp_server

        stall_s = 1.0
        seen = {}

        def _blocking_projection(org_id):
            # A plain blocking sleep: ON the loop this freezes everything for
            # stall_s, which is what the ticker below detects. Handed to a
            # worker it costs the loop nothing.
            seen["thread"] = threading.current_thread().name
            time.sleep(stall_s)
            return {"onboarding_complete": True}

        monkeypatch.setattr("tortoise.hosted_api._get_onboarding_projection",
                            _blocking_projection)
        mcp_server._onboarding_state_cache.clear()
        tok = mcp_auth._current_org_id.set("loop-team")

        async def _scenario():
            ticks = 0
            stop = False

            async def _ticker():
                nonlocal ticks
                while not stop:
                    ticks += 1
                    await asyncio.sleep(0.02)

            task = asyncio.ensure_future(_ticker())
            await asyncio.sleep(0)
            # Reset AFTER the ticker has spun once: scheduled-then-yielded means
            # `ticks` is already 1 before the gate is entered, so counting from
            # zero here is what makes the assertion below measure the READ (a
            # faithful simulated revert measured TICKS=1 at this point, and
            # `assert ticks >= 1` on the un-reset counter therefore passed).
            ticks = 0
            try:
                verdict = await mcp_server._org_onboarding_complete()
            finally:
                stop = True
                await task
            return verdict, ticks

        try:
            verdict, ticks = asyncio.run(_scenario())
        finally:
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()

        assert verdict is True
        assert seen["thread"] != "MainThread", (
            "the onboarding gate read ran on the event loop — a blocking "
            "PostgREST + graph read on the tools/list hot path (#2924): "
            f"thread={seen['thread']!r}"
        )
        expected = int(stall_s / 0.02)
        # Counted DURING the read (reset above): a free loop yields ~expected; a
        # gate back ON the loop — and therefore every tick here — yields 0, which
        # is the regression. Floor of 1, not a fraction of `expected`: on this box
        # at loadavg ~140 the read itself still managed 2 ticks, while
        # in-process GIL starvation stretched 20 ms wake-ups ~25-fold and a
        # `expected // 10` floor false-redded a correctly-offloaded gate.
        assert ticks >= 1, (
            f"the loop never ticked during a {stall_s}s gate read (a free loop "
            f"yields ~{expected}) — the gate is back ON the event loop; route "
            "it through _graph_offload (#2924)"
        )

    def test_gate_fails_open_when_the_offload_itself_fails(self, monkeypatch):
        """#2924: an OFFLOAD failure must fail OPEN, not 503 ``tools/list``.

        The new failure surface this change introduces is the seam itself:
        ``_graph_offload`` maps a saturated pool or a missed wait bound to
        ``_graph_unavailable()`` (an ``HTTPException(503)``). The gate is
        surface cosmetics — its documented contract is fail-open, and the
        onboarding tools must stay listable during a graph-capacity blip. The
        pre-existing e2e guard raises a ``RuntimeError`` from the helper, which
        exercises the *propagation* path, not this mapping; without this case a
        future narrowing of the gate's ``except`` would turn a saturated graph
        pool into a 503 for the whole ``tools/list`` request.
        """
        from fastapi import HTTPException

        import tortoise.hosted_api as ha
        from tortoise import mcp_auth, mcp_server

        async def _refused(org_id):
            raise HTTPException(status_code=503, detail="graph_unavailable")

        monkeypatch.setattr(ha, "_get_onboarding_projection_off_loop", _refused)
        mcp_server._onboarding_state_cache.clear()
        tok = mcp_auth._current_org_id.set("offload-fail-team")
        try:
            assert asyncio.run(mcp_server._org_onboarding_complete()) is False
        finally:
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()
        assert "offload-fail-team" not in mcp_server._onboarding_state_cache, (
            "a failed offload must not be cached as False"
        )

    def test_gate_offload_uses_the_request_bound_not_the_lane_bound(self, monkeypatch):
        """#2924: the gate buys a SHORT bound, not the graph lane's cold-start one.

        ``_graph_offload``'s default bound is ``probe_setup_timeout()`` + a
        margin (~30 s) because a cold projection is a legitimate ~28-round-trip
        phase for a WRITE lane. The gate vetoes nothing when it fails — it only
        keeps the onboarding tools visible — so parking a graph worker (and the
        ``tools/list`` response) for that long to avoid a harmless false-open is
        the wrong trade. Pin the override so it cannot silently revert.
        """
        import tortoise.hosted_api as ha
        from tortoise import monitoring

        # The bound must be resolved at CALL time. Patch it to a value that is
        # distinguishable from its default: an import-time capture would report
        # the default, so asserting the default cannot tell the two apart —
        # which is how the round-2 import-time defect survived this test.
        SENTINEL_BOUND = 3.75
        monkeypatch.setattr(monitoring, "CONTROL_PLANE_OFFLOAD_TIMEOUT_S", SENTINEL_BOUND)
        assert monitoring.graph_offload_timeout_s() > SENTINEL_BOUND

        seen = {}

        async def _fake_graph_offload(fn, *, op, timeout=None):
            seen["timeout"] = timeout
            seen["op"] = op
            return {"onboarding_complete": True}

        original = ha._graph_offload
        ha._graph_offload = _fake_graph_offload
        try:
            result = asyncio.run(ha._get_onboarding_projection_off_loop("bound-team"))
        finally:
            ha._graph_offload = original

        assert result == {"onboarding_complete": True}
        assert seen["op"] == "onboarding_projection"
        assert seen["timeout"] == SENTINEL_BOUND, (
            "the gate did not resolve CONTROL_PLANE_OFFLOAD_TIMEOUT_S at call time"
        )
        assert seen["timeout"] < monitoring.graph_offload_timeout_s(), (
            "the gate fell back to the graph lane's cold-projection bound"
        )

    def test_concurrent_gate_misses_share_one_resolution(self, monkeypatch):
        """#2924 review: concurrent misses for ONE org must not STAMPEDE.

        Making the gate ``async`` introduced a window that the old synchronous
        call did not have: the gate now awaits BETWEEN the cache lookup and the
        cache fill, so N concurrent ``tools/list`` requests (one per MCP client
        session) all miss and each submit its own graph-pool read. The pool is
        small and also carries graph WRITES, and the stampede lands exactly when
        the read is slow — a fail-open cosmetics gate must not be able to
        occupy it. The in-flight map must make 8 concurrent misses one read.
        """
        import tortoise.hosted_api as ha
        from tortoise import mcp_auth, mcp_server

        calls = []
        release = threading.Event()

        def _slow_projection(org_id):
            calls.append(org_id)
            release.wait(10)
            return {"onboarding_complete": True}

        monkeypatch.setattr(ha, "_get_onboarding_projection", _slow_projection)
        mcp_server._onboarding_state_cache.clear()
        mcp_server._onboarding_gate_inflight.clear()
        tok = mcp_auth._current_org_id.set("stampede-team")

        async def _scenario():
            tasks = [
                asyncio.ensure_future(mcp_server._org_onboarding_complete())
                for _ in range(8)
            ]
            # Let whoever gets there first SUBMIT; the other 7 must join it
            # rather than submit their own.
            await asyncio.sleep(0.3)
            release.set()
            return await asyncio.gather(*tasks)

        try:
            results = asyncio.run(_scenario())
        finally:
            release.set()
            mcp_auth._current_org_id.reset(tok)
            mcp_server._onboarding_state_cache.clear()
            mcp_server._onboarding_gate_inflight.clear()

        assert results == [True] * 8
        assert calls == ["stampede-team"], (
            f"8 concurrent gate misses performed {len(calls)} reads ({calls}) "
            "— concurrent callers must share ONE resolution (#2924)"
        )

    def test_inflight_cleanup_does_not_evict_a_live_replacement(self):
        """#2924 review: evicting a settled task must check IDENTITY.

        The failed-read path leaves no cache entry, so the next caller can
        install a replacement while the settled task's done-callbacks are still
        queued. A bare ``pop(org_id, None)`` then removes the LIVE replacement,
        and the caller after that starts a duplicate read — two resolutions in
        flight for one org, on the blip the single-flight exists to absorb. This
        is a direct unit falsifier: it fails against a bare pop and passes
        against the identity check.
        """
        from tortoise import mcp_server

        settled, replacement = object(), object()
        mcp_server._onboarding_gate_inflight.clear()
        mcp_server._onboarding_gate_inflight["evict-team"] = replacement
        try:
            mcp_server._drop_gate_inflight("evict-team", settled)
            assert mcp_server._onboarding_gate_inflight.get("evict-team") is replacement, (
                "a settled task's cleanup evicted the LIVE task registered under "
                "the same org — the next caller starts a duplicate read (#2924)"
            )
        finally:
            mcp_server._onboarding_gate_inflight.clear()


# ── #2300: graph-bound keys vs team-level onboarding/GitHub state ────────
# Post-#2083 parity: a minted per-graph key (deleg=0, graphs:read/write)
# must be DENIED team-level default-graph/control-plane state over MCP HTTP
# — the REST twins reject graph-bound keys (C5 #2114 GRAPH_SCOPED_TEAM_
# SURFACE) — while team-wide / legacy keys keep the flows unchanged.
#
# HISTORICAL — read the class docstring below before trusting this paragraph:
# the family was originally pinned on `tortoise_onboarding_state` (the
# MCP-vs-REST asymmetry found in the post-ship review),
# `tortoise_onboarding_github_status` (read) and
# `tortoise_onboarding_github_connect` (OAuth initiation). All three left the
# MCP surface in #4282 Phase 3.2, so the class now pins the SURVIVING
# team-surface tools that still call `_reject_graph_bound_mcp_org_surface`:
# `tortoise_manage_sources` and `tortoise_onboarding_github_index`.

class TestGraphBoundKeyTeamSurfaceReject:
    """#2300: MCP HTTP authz for the team-surface tools.

    Deleg=0 per-graph keys resolve graph scope on the registry lane
    (sdk._apikey_verify graph_id/namespace — #2300 C5 registry-lane parity)
    and hit the tool-body graph-bound rejects; team-wide (deleg NULL) and
    legacy keys pass. The authz signal mirrors REST's GRAPH_SCOPED_TEAM_SURFACE
    family: an AuthorizationError isError result whose text names the surface.

    Retargeted at #4282 Phase 3.2: the original subjects
    (`tortoise_onboarding_state`, `..._github_status`, `..._github_connect`)
    left the MCP surface, so the family is now pinned on the SURVIVING
    team-surface tools that still call `_reject_graph_bound_mcp_org_surface` —
    `tortoise_manage_sources` (the steady-state source surface, #3540) and
    `tortoise_onboarding_github_index`. The reject itself is unchanged code, so
    the proof moves with it rather than lapsing with the removed names.
    """

    @staticmethod
    def _mint_key(reg, tid, *, scopes, graph_id=None, deleg=None):
        """Raw APIKey node — the hosted mint matrix's registry DB shape
        (mirror of tests/test_tenancy_spine.py._mint_key)."""
        import uuid as _uuid

        from tortoise.auth import hash_api_key
        token = "tk_" + _uuid.uuid4().hex
        reg._get_registry().query(
            "CREATE (k:APIKey {id:$id, org_id:$tid, key_hash:$kh, "
            "key_prefix:$kp, created_by:'#2300', graph_id:$gid, "
            "scopes:$scopes, delegation_depth:$dd})",
            params={"id": f"k-{_uuid.uuid4().hex[:8]}", "tid": tid,
                    "kh": hash_api_key(token), "kp": token[:10],
                    "gid": graph_id, "scopes": scopes, "dd": deleg},
        )
        return token

    def _env(self, tmp_path, monkeypatch, name):
        """Registry on TORTOISE_DB_PATH + team + default graph + one custom
        graph (the per-graph keys bind here) + mounted MCP app. Returns
        (reg, org_id, graph_id, tc)."""
        from tortoise.mcp_server import create_http_app
        db_path = str(tmp_path / f"{name}.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        reg = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg._org_create(name)
        reg._graph_create(team["id"], "default", kind="default")
        g = reg._graph_create(team["id"], "bound-g", kind="custom")
        app = create_http_app(allowed_origins=[], _registry_sdk=reg)
        return reg, team["id"], g["graph_id"], _mounted_test_client(app)

    @staticmethod
    def _call(tc, token, tool, args=None):
        """tools/call over MCP HTTP; returns (result_dict, text)."""
        r = tc.post("/mcp", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }, json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                "params": {"name": tool, "arguments": args or {}}})
        assert r.status_code == 200, r.text
        body = _parse_sse_json(r)
        result = body.get("result") or {}
        text = "".join(c.get("text", "") for c in result.get("content", [])
                        if isinstance(c, dict))
        return result, text

    def _assert_denied(self, tc, token, tool, surface, args=None):
        result, text = self._call(tc, token, tool, args)
        assert result.get("isError") is True, (
            f"{tool} not denied for a graph-bound key: {text}")
        assert f"Graph-scoped keys cannot access {surface}." in text, (
            f"{tool} denial text: {text}")

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_graph_bound_key_cannot_manage_sources(self, tmp_path, monkeypatch):
        """#2300 / #3540: tortoise_manage_sources reads + writes ORG-level
        source state (and returns the whole onboarding projection), so its REST
        twin 403s a graph-bound key (C5) and now so does the MCP twin. A
        deleg=0 per-graph key must be denied BY THE TEAM-SURFACE REJECT, not
        merely by a scope gate."""
        _reg, tid, gid, tc = self._env(tmp_path, monkeypatch, "state-gb")
        bound_rw = self._mint_key(_reg, tid,
                                  scopes=["graphs:read", "graphs:write"],
                                  graph_id=gid, deleg=0)
        with tc:
            self._assert_denied(tc, bound_rw, "tortoise_manage_sources",
                                "manage sources", {"action": "list"})

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_graph_bound_key_cannot_start_a_github_index(self, tmp_path,
                                                         monkeypatch):
        """#2300: tortoise_onboarding_github_index indexes into the team's
        DEFAULT graph — a deleg=0 per-graph key must be denied (REST twin
        index_github parity)."""
        _reg, tid, gid, tc = self._env(tmp_path, monkeypatch, "gstatus-gb")
        bound_rw = self._mint_key(_reg, tid,
                                  scopes=["graphs:read", "graphs:write"],
                                  graph_id=gid, deleg=0)
        with tc:
            self._assert_denied(tc, bound_rw,
                                "tortoise_onboarding_github_index",
                                "github index", {"org": "acme"})

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_graph_bound_write_key_cannot_enable_a_source(
            self, tmp_path, monkeypatch):
        """#2300: tortoise_manage_sources enable/disable writes TEAM-wide org
        state — even a graphs:read+write per-graph key must be denied (the
        write scope gate alone is not enough; the team-surface reject fires)."""
        _reg, tid, gid, tc = self._env(tmp_path, monkeypatch, "gconn-gb")
        bound_rw = self._mint_key(_reg, tid,
                                  scopes=["graphs:read", "graphs:write"],
                                  graph_id=gid, deleg=0)
        enable = {"action": "enable", "source": "github_issues"}
        with tc:
            self._assert_denied(tc, bound_rw, "tortoise_manage_sources",
                                "manage sources", enable)
            # A graphs:read-ONLY bound key hits the dispatch write gate
            # (write implies read) before the body reject — still an authz
            # denial, same failure family.
            bound_ro = self._mint_key(_reg, tid, scopes=["graphs:read"],
                                      graph_id=gid, deleg=0)
            result, text = self._call(tc, bound_ro, "tortoise_manage_sources",
                                      enable)
            assert result.get("isError") is True, text
            assert "graphs:write scope" in text, text

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_team_wide_scoped_key_unchanged(self, tmp_path, monkeypatch):
        """Positive control: a team-wide scoped key (deleg NULL) still reads
        the source surface over MCP HTTP — the reject is narrow (graph-bound
        keys only)."""
        _reg, tid, _gid, tc = self._env(tmp_path, monkeypatch, "state-wide")
        wide = self._mint_key(_reg, tid,
                              scopes=["graphs:read", "graphs:write"])
        with tc:
            result, text = self._call(tc, wide, "tortoise_manage_sources",
                                      {"action": "list"})
            assert result.get("isError") is not True, text
            assert '"sources"' in text, text

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_legacy_key_unchanged(self, tmp_path, monkeypatch):
        """Positive control: a legacy full-access key (deleg NULL, no
        scopes) keeps the source-surface read."""
        _reg, tid, _gid, tc = self._env(tmp_path, monkeypatch, "state-legacy")
        legacy = _reg._apikey_create(tid, "#2300-legacy")["api_key"]
        with tc:
            result, text = self._call(tc, legacy, "tortoise_manage_sources",
                                      {"action": "list"})
            assert result.get("isError") is not True, text
            assert '"sources"' in text, text


# ── #2210: advertised == served ─────────────────────────────────
# First-run trial observation: the FastMCPAdapter logged "7 registry entries
# have no handler — skipped" (the seven onboarding tools + tortoise_session_capture
# were defined AFTER the mid-module register_all call) while the HTTP tool list
# still advertised them. register_all now runs at module bottom, after every
# tool def — every registry-advertised tool must be registered and servable.

class TestAdvertisedToolsAllServed:
    def test_registry_tools_all_registered(self):
        """#2210: no registry entry is silently skipped at registration —
        the module-bottom register_all resolves a handler for every registry
        entry (its 'no handler — skipped' warning must never fire). Uses the
        RAW provider listing (bypasses the HTTP _HTTPToolFilter transform,
        which intentionally hides HTTP-excluded/curation-group-scoped tools)."""
        import asyncio

        from tortoise import mcp_server
        from tortoise.tool_registry import TOOL_REGISTRY

        raw = asyncio.run(mcp_server.mcp._list_tools())
        registered = {t.name for t in raw}
        unregistered = {e.name for e in TOOL_REGISTRY} - registered
        assert not unregistered, (
            f"registry entries never registered: {sorted(unregistered)}")

    def test_every_advertised_tool_is_served_over_http(self, mcp_client):
        """#2210 wire contract: a registry tool the HTTP filter ADVERTISES must
        be REGISTERED and therefore listed over the default HTTP surface (it was
        previously possible for a tool to be defined after the mid-module
        register_all and never be served at all: absent from tools/list,
        404-ish on call).

        Retargeted off `tortoise_session_capture` by #4282 Phase 2 (#11609 lane
        C): that container retired the name, and a retired name leaves
        `TOOL_REGISTRY` entirely — it is served through the #3883 shim, not
        advertised — so naming it as the witness would have measured nothing.
        Rather than swap in another hardcoded witness for the next container to
        retire, the population is now DERIVED: every live registry tool the HTTP
        filter allows must appear in the HTTP listing. That is the property
        #2210 was protecting, stated without a name to go stale.
        """
        from tortoise.tool_registry import TOOL_REGISTRY, get_http_allowed

        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200, r.text
        listed = {t["name"] for t in _parse_sse_json(r)["result"]["tools"]}
        advertised = {e.name for e in TOOL_REGISTRY} & get_http_allowed()
        assert advertised, (
            "the HTTP filter allows no live registry tool — the measured state "
            "is unreachable, so this test would measure nothing")
        missing = sorted(advertised - listed)
        assert not missing, (
            f"advertised registry tools missing from the HTTP listing: {missing}")


# ── Graph name injection ────────────────────────────────────────────────────

class TestGraphName:
    def test_http_graph_name_injection_blocked(self, mcp_client):
        """In HTTP mode, user-supplied graph_name is ignored — team graph wins."""
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                  "params": {"name": "tortoise_entity_profile",
                                             "arguments": {"entity_id": "does-not-exist",
                                                           "graph_name": "team_other_tenant"}}})
        # Must NOT error with graph-not-found for another tenant's graph — should
        # return empty/error from the team graph, never a successful cross-tenant read.
        assert r.status_code == 200
        assert "team_other_tenant" not in r.text


# ── Annotations ─────────────────────────────────────────────────────────────

class TestAnnotations:
    def test_tools_list_has_annotations(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200
        for tool in _parse_sse_json(r)["result"]["tools"]:
            assert "annotations" in tool or "readOnlyHint" in str(tool)


# ── Failure-mode matrix (Task 5 expansion) ──────────────────────

class TestMalformedJSONRPC:
    """Malformed JSON-RPC must return 4xx JSON-RPC errors, never 500."""

    def test_empty_body(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", content=b"",
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json, text/event-stream"})
        assert r.status_code < 500

    def test_missing_method(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1})
        assert r.status_code < 500

    def test_non_json_body(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", content=b"not json",
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json, text/event-stream"})
        assert r.status_code < 500


class TestSecurityHeaders:
    """MCP responses carry HSTS + nosniff + DENY (parent middleware doesn't propagate)."""

    def test_mcp_responses_have_security_headers(self, mcp_client):
        tc, _ = mcp_client
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200
        assert r.headers.get("strict-transport-security")
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"


class TestRateLimitWindowReset:
    """Bucket drains after the 60s window — not a permanent ban."""

    def test_rate_limit_window_resets_after_60s(self, mcp_client, monkeypatch):
        import time as _t  # noqa: I001
        import tortoise.mcp_auth as ma

        real_time = _t.time
        fake_now = [real_time()]

        def fake_time():
            return fake_now[0]

        monkeypatch.setattr(ma.time, "time", fake_time)
        tc, _ = mcp_client
        # First auth populates cache at fake_now
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200
        # Advance 61s — rate-limit bucket drains
        fake_now[0] += 61
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200  # not 429


class TestMcpBoundedMiddlewareStore:
    """#5518 — `MCPRateLimitMiddleware._buckets` gets the #3124 capacity policy.

    This lane's key space is FULLY attacker-chosen (``key_id = auth[7:]``
    accepts ANY ``Bearer <string>`` — no ``tt_``/``tk_`` prefix gate), so the
    old "bound it with the 60 s sweep" arrangement was the defect: a
    rotating-key flood pruned nothing (every bucket charged inside the window)
    and the wholesale sweep was O(n) over a store that grew for the whole
    window. These pin the replacement — stated cap + reclaim-inactive + one
    shared overflow + O(1) hot path + no bucket left by a 429.
    """

    class _Req:
        """Minimal request: the limiter reads only url.path / method /
        headers / client (unlike the REST lane it never touches state)."""

        def __init__(self, auth="", host="10.0.0.1"):
            import types

            class _Url:
                path = "/mcp"

            class _Headers:
                def get(self, key, default=None):
                    return auth if key == "Authorization" else default

            self.url = _Url()
            self.method = "POST"
            self.headers = _Headers()
            self.client = types.SimpleNamespace(host=host)

    class _CountingStore(dict):
        """Measures store-wide iteration WORK, not just calls (the #3124
        `_BucketCountingStore` seam): ``scans`` counts wholesale entry points,
        ``yielded`` counts KEYS produced, so the O(1) one-head inspection is
        distinguishable from a full-store scan."""

        def __init__(self):
            super().__init__()
            self.scans = 0
            self.yielded = 0

        def __iter__(self):
            for key in super().__iter__():
                self.yielded += 1
                yield key

        def __reversed__(self):
            for key in super().__reversed__():
                self.yielded += 1
                yield key

        def items(self):
            self.scans += 1
            return super().items()

        def keys(self):
            self.scans += 1
            return super().keys()

        def values(self):
            self.scans += 1
            return super().values()

    @staticmethod
    def _middleware(monkeypatch, max_buckets, max_per_minute=1):
        import tortoise.mcp_auth as ma

        async def _noop(scope, receive, send):
            pass

        monkeypatch.delenv("RATE_LIMIT_DISABLED", raising=False)
        mw = ma.MCPRateLimitMiddleware(_noop, max_per_minute=max_per_minute,
                                       max_buckets=max_buckets)

        async def _next(_req):
            return "ok"

        return mw, _next

    def test_store_is_bounded_under_a_rotating_key_flood(self, monkeypatch):
        """#5518 repro: a rotating ``Bearer`` key set in ONE window.

        Old shape: the store reached the number of keys sent (nothing was
        stale, so the sweep deleted nothing). New shape: owned keys stay <=
        cap, one shared overflow absorbs the next key, further new keys get the
        documented store-overflow 429.
        """
        import tortoise.rate_buckets as rb

        mw, _next = self._middleware(monkeypatch, max_buckets=8)

        async def _run():
            codes = []
            for i in range(50):
                resp = await mw.dispatch(self._Req(auth=f"Bearer flood-{i}"),
                                         _next)
                codes.append(getattr(resp, "status_code", 200))
            return codes

        codes = asyncio.run(_run())
        assert rb._bucket_owned_count(mw._buckets) <= 8, len(mw._buckets)
        assert len(mw._buckets) <= 9, len(mw._buckets)  # cap + the one overflow
        assert 429 in codes, "an all-live cap must produce the overflow 429"

    def test_tracked_key_hot_path_never_scans_the_store(self, monkeypatch):
        """#5518: the old 60 s wholesale `.items()` prune is gone — a tracked
        key must do no store-wide iteration on ANY dispatch."""
        mw, _next = self._middleware(monkeypatch, max_buckets=100,
                                     max_per_minute=10)
        assert not hasattr(mw, "_last_cleanup"), (
            "the 60 s sweep's deadline attribute is back — a periodic O(n) "
            "prune has been reintroduced")
        store = self._CountingStore()
        for i in range(5):
            store[f"ip:9.9.9.{i}"] = [time.time() - 10_000]
        mw._buckets = store

        async def _run():
            req = self._Req(auth="Bearer hot")
            await mw.dispatch(req, _next)  # create the tracked bucket
            store.scans = store.yielded = 0
            await mw.dispatch(req, _next)  # tracked key → pruned in place
            return store.scans, store.yielded

        scans, yielded = asyncio.run(_run())
        assert scans == 0, f"middleware scanned the whole store: scans={scans}"
        assert yielded <= 1, (
            f"middleware iterated {yielded} keys on the tracked hot path "
            f"(store holds {len(store)} keys) — only the O(1) tail peek may "
            "yield one key")

    def test_a_429_creates_no_bucket(self, monkeypatch):
        """#5518 AC3: ``_bucket_route`` never inserts, so the refused key is
        absent from the store. Pre-#5518 the READ ``self._buckets[key_id]`` on
        a ``defaultdict`` inserted the bucket on the LOOKUP path (#1719's
        insertion-discipline defect) — that is not a per-429 leak: a fresh
        key's empty bucket is under any ``max_per_minute >= 1``, so a fresh key
        is charged, never refused (only ``max_per_minute == 0`` could refuse a
        lookup-created key). This pins the post-fix discipline: a refusal is
        reached without ever writing the refused key."""
        import tortoise.rate_buckets as rb

        # cap=1, limit=1: A owns the single slot, B is charged to the shared
        # overflow, C is refused — and must leave nothing behind.
        mw, _next = self._middleware(monkeypatch, max_buckets=1)

        async def _run():
            out = []
            for key in ("A", "B", "C"):
                resp = await mw.dispatch(self._Req(auth=f"Bearer {key}"), _next)
                out.append(getattr(resp, "status_code", 200))
            return out

        codes = asyncio.run(_run())
        assert codes == [200, 200, 429], codes
        assert "C" not in mw._buckets, (
            "a 429 created a bucket for the refused key")
        assert rb._bucket_owned_count(mw._buckets) == 1, mw._buckets
        assert mw._buckets[rb._BUCKET_OVERFLOW_KEY], (
            "B's charge did not go to the shared overflow")

    def test_cap_does_not_drift_from_the_rest_lane(self):
        """Both HTTP lanes share ONE capacity policy and ONE stated cap — a
        cap changed on one side only would silently bound them differently."""
        import tortoise.hosted_api as ha
        import tortoise.mcp_auth as ma

        assert (ma.MCPRateLimitMiddleware.MAX_BUCKETS
                == ha.RateLimitMiddleware.MAX_BUCKETS), (
            "the MCP lane's bucket cap drifted from the REST lane's")


class TestContextVarNoLeak:
    """Authenticated request must not leak team ContextVar to a later request."""

    def test_contextvar_not_leaked_to_next_request(self, mcp_client):
        import tortoise.mcp_auth as ma
        tc, key = mcp_client  # noqa: RUF059
        # Authenticated call sets team context
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200
        # Unauthenticated call must 401 — and must NOT carry prior team context
        tc.headers.pop("Authorization", None)
        r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 401
        # After the request completes, ContextVar should be back to None
        # (fresh asyncio task per request — contextvars copy-on-write).
        assert ma._current_org_id.get() is None


class TestInputCaps:
    """Oversized POST bodies rejected with 413 (content-length check)."""

    def test_oversized_body_rejected_413(self, mcp_client):
        tc, _ = mcp_client
        big = "x" * (1_000_001)
        r = tc.post("/mcp", content=big.encode(),
                    headers={"Content-Type": "application/json",
                             "Accept": "application/json, text/event-stream"})
        assert r.status_code == 413


# ── #329: quota enforcement + introspective completeness ────────────────────

class TestQuotaEnforcement:
    @pytest.fixture
    def quota_env(self, tmp_path, monkeypatch):
        """Shared embedded DB for quota tests (URI unset → embedded mode)."""
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "quota.db"))
        db = str(tmp_path / "quota.db")
        reg = TortoiseSDK(db_path=db, namespace="registry")
        team = reg._org_create("quota-team")
        key_info = reg._apikey_create(team["id"], "quota-fixture")
        yield reg, key_info["api_key"], team["id"], db
        reg.close()

    @pytest.fixture
    def quota_client(self, quota_env):
        from tortoise.mcp_server import create_http_app
        reg, key, tid, db = quota_env  # noqa: RUF059
        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            yield tc, reg, key, tid


    def _set_max_points(self, reg_sdk, org_id, value):
        """#4282 deleted `org_update`; set the cap on the node directly.

        ⚠️ `_get_registry()`, NOT `_get_proj().g` — `Team` lives in the registry
        graph; a projection write is a silent no-op (review round 15 measured it).
        """
        reg_sdk._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.max_points = $v",
            params={"id": org_id, "v": value})

    def test_free_limit_reaches_agent_in_v2_tool_content(self, quota_client):
        tc, reg, _, org_id = quota_client
        reg._get_registry().query(
            "MATCH (t:Team {id:$id}) SET t.tier='free', t.max_points=0",
            params={"id": org_id})
        response, body = _mcp_post(tc, {
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "tortoise_admin_tool", "arguments": {
                "name": "create_entity",
                "arguments": {"type": "point", "name": "over the Free limit"},
            }},
        })
        assert response.status_code == 200
        result = json.loads("".join(c.get("text", "") for c in body["result"]["content"]))
        assert result["error_code"] == "quota_exceeded"
        assert result["billing_url"] == "https://app.premiselabs.co/#/billing"
        assert result["billing_url"] in result["error"]
        assert "support@premiselabs.co" in result["error"]

    def test_create_point_below_cap_succeeds(self, quota_client):
        """Below cap: the write succeeds (no quota error)."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_create_point",
                       "arguments": {"kind": "statement", "content": "fine below cap"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        assert "limit reached" not in text, f"unexpected quota error: {text}"
        assert "error" not in text, f"unexpected error: {text}"


    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_dream_removed_from_http(self, quota_client):
        """tortoise_dream must not be discoverable or callable over HTTP."""
        tc, *_ = quota_client
        r, body = _mcp_post(tc, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        })
        tools = body.get("result", {}).get("tools", [])
        names = {t.get("name") for t in tools}
        assert "tortoise_dream" not in names
        r, body = _mcp_post(tc, {  # noqa: RUF059
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "tortoise_dream", "arguments": {}},
        })
        # excluded → _http_excluded_error nested in the tool result (code -32004)
        text = "".join(c.get("text", "") for c in body.get("result", {}).get("content", []))
        assert "-32004" in text or "not available over HTTP" in text, f"expected excluded error: {body}"


    def test_file_human_approval_below_cap_succeeds(self, quota_client):
        """#684: tortoise_file_human_approval works below the cap."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_file_human_approval",
                       "arguments": {"approver_id": "subj-1",
                                     "artifact_id": "doc-1",
                                     "point_ids": ["p-1"],
                                     "decision_content": "approved"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        assert "limit reached" not in text, f"unexpected quota error: {text}"

    def test_assess_source_below_cap_succeeds(self, quota_client):
        """#684: tortoise_assess_source below cap succeeds (no quota error)."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_assess_source",
                       "arguments": {"url": "https://example.com",
                                     "assessor": "test-agent",
                                     "score": 0.5,
                                     "rationale": "below cap test"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        assert "limit reached" not in text, f"unexpected quota error: {text}"

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_list_graphs_scoped_to_team(self, quota_client):
        """HTTP graph listing returns only the calling team's own graph.

        ⛔ THE LIVE DOOR IS `tortoise_graph_overview(section="graphs")`, not the
        spelling this test used to call. `tortoise_list_graphs` was retired
        forward when #11609 lane P7 absorbed it (#3883 shim answers only on
        `get_tool`), and a retired name is absent from `tools/list`, so an HTTP
        `tools/call` for it is an "unknown tool" refusal — this leg reds with
        `no graphs returned at all` rather than measuring tenant scoping. The
        BEHAVIOUR under test did not move: `graph_overview`'s `graphs` section
        dispatches to the same handler body (`_overview_section`), and
        `_row_section_envelope` ships the rows as the same compact JSON list in
        `content` that this leg parses.
        """
        tc, *_ = quota_client
        r, body = _mcp_post(tc, {  # noqa: RUF059
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_graph_overview",
                       "arguments": {"section": "graphs"}},
        })
        result = body.get("result", {})
        text = "".join(c.get("text", "") for c in result.get("content", []))
        import json as _j
        try:
            graphs = _j.loads(text)
        except Exception:
            graphs = []
        # A non-empty answer first: `all(...)` and `not in` are both vacuously
        # true on [], so a JSON-RPC error or a parse failure used to satisfy
        # this test (review round 16). The team owns its default `org_…` graph.
        assert graphs, f"no graphs returned at all: {text!r}"
        assert all(g.startswith("org_") for g in graphs), f"foreign graphs leaked: {graphs}"
        assert "registry" not in graphs

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_create_point_blocked_at_cap(self, quota_client):
        """A team at its points cap gets ERR_QUOTA on create_point (HTTP)."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        self._set_max_points(reg_sdk, tid, 0)  # at/over cap
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_create_point",
                       "arguments": {"kind": "statement", "content": "quota test"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        content = result.get("content", [])
        text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        assert "limit reached" in text, f"expected quota error, got: {body}"

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_quota_holds_with_rate_limit_disabled(self, quota_client, monkeypatch):
        """The quota gate HOLDS when the rate limiter is disabled."""
        monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        self._set_max_points(reg_sdk, tid, 0)
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_create_point",
                       "arguments": {"kind": "statement", "content": "x"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        text = "".join(c.get("text", "") for c in body.get("result", {}).get("content", []))
        assert "limit reached" in text

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_cross_team_isolation(self, quota_client):
        """Team A at cap → blocked; team B below cap → succeeds (same DB)."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        team_b = reg_sdk._org_create("quota-team-b")
        key_b = reg_sdk._apikey_create(team_b["id"], "quota-fixture-b")["api_key"]
        self._set_max_points(reg_sdk, tid, 0)  # team A at cap

        payload_a = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_create_point",
                       "arguments": {"kind": "statement", "content": "a"}},
        }
        r, body_a = _mcp_post(tc, payload_a)
        text_a = "".join(c.get("text", "") for c in body_a.get("result", {}).get("content", []))
        assert "limit reached" in text_a, f"team A should be blocked: {text_a}"

        from tortoise.mcp_server import create_http_app
        app_b = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                                _registry_sdk=reg_sdk)
        tc2 = _mounted_test_client(app_b)
        tc2.headers.update({
            "Authorization": f"Bearer {key_b}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc2:
            payload_b = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "tortoise_create_point",
                           "arguments": {"kind": "statement", "content": "b ok"}},
            }
            r, body_b = _mcp_post(tc2, payload_b)  # noqa: RUF059
            text_b = "".join(c.get("text", "") for c in body_b.get("result", {}).get("content", []))
            assert "limit reached" not in text_b, f"team B should not be blocked: {text_b}"
            assert "error" not in text_b, f"team B unexpected error: {text_b}"

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_assess_source_blocked_at_cap(self, quota_client):
        """#684: tortoise_assess_source is quota-gated — blocked at cap."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        self._set_max_points(reg_sdk, tid, 0)  # at/over cap
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_assess_source",
                       "arguments": {"url": "https://example.com",
                                     "assessor": "test-agent",
                                     "score": 0.5,
                                     "rationale": "quota test"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        content = result.get("content", [])
        text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        assert "limit reached" in text, f"expected quota error, got: {body}"

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_file_human_approval_blocked_at_cap(self, quota_client):
        """#684: tortoise_file_human_approval is quota-gated — blocked at cap."""
        tc, reg_sdk, key, tid = quota_client  # noqa: RUF059
        self._set_max_points(reg_sdk, tid, 0)  # at/over cap
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_file_human_approval",
                       "arguments": {"approver_id": "subj-1",
                                     "artifact_id": "doc-1",
                                     "point_ids": ["p-1"],
                                     "decision_content": "approved"}},
        }
        r, body = _mcp_post(tc, payload)  # noqa: RUF059
        result = body.get("result", {})
        content = result.get("content", [])
        text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        assert "limit reached" in text, f"expected quota error, got: {body}"


class TestIntrospectiveQuotaCompleteness:
    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_every_node_creating_tool_is_quota_gated(self):
        """#329 structural completeness: every HTTP_ALLOWED tool whose body
        creates/MERGEs nodes or edges (or calls bulk writers) must be in
        _QUOTA_GATED — the anti-drift guarantee."""
        import inspect  # noqa: I001
        import tortoise.mcp_auth as ma
        import tortoise.mcp_server as ms

        gated = ms._QUOTA_GATED
        scan_patterns = (
            ".create_point", ".create_operator", ".create_event",
            ".create_subject", ".create_object", ".create_document",
            ".create_source", ".checkpoint", ".file_decision",
            ".diary_write", ".update_point", ".update_entity",
            ".mitigate_operator", ".create_edge", ".supersede_point",
            ".invalidate_point", ".file_human_approval", ".assess_source",
            ".ingest_corpus", ".index_sessions",
            ".backfill_v25",
            # epic #888 W2 consolidated write surface (node/edge-creating)
            ".create_entity", ".operator_action",
            ".update",  # consolidated update (also re-catches update_point/entity)
            ".supersede",  # consolidated supersede (also re-catches supersede_point)
            # #4282 Phase 2 (#11609 lane C): the CONTAINER names. Without these the
            # scan reads a merged write path as read-only and the completeness
            # guarantee reports a clean sweep over an un-metered writer — the
            # containers pass `_quota_gated` inside a registry-declared handler the
            # old patterns never named.
            ".register_source", ".manage_source_trust",
            "._index_sources_from_directory", ".ingest_knowledge",
            ".mine_knowledge_from_session",
            "._mine_knowledge_from_directory",
        )
        bulk_only = (".ingest_corpus", ".index_sessions", ".backfill_v25")  # noqa: F841

        for tool_name in ma.HTTP_ALLOWED:
            fn = getattr(ms, tool_name, None)
            if fn is None:
                continue
            try:
                src = inspect.getsource(fn)
            except (OSError, TypeError):
                continue
            creates = _scans_as(src, scan_patterns)
            # ingest_corpus/index_sessions/backfill_v25 are HTTP-EXCLUDED and
            # therefore never in HTTP_ALLOWED — the loop cannot reach them;
            # test_bulk_writers_stay_http_excluded is the dedicated guard.
            if creates and tool_name not in gated:
                raise AssertionError(
                    f"{tool_name} creates/MERGEs nodes but is NOT in _QUOTA_GATED"
                )

        # Non-vacuous sentinel: the scan patterns must actually match.
        matched = 0
        for tool_name in ("tortoise_create_point", "tortoise_supersede",
                          "tortoise_create_edge"):
            fn = getattr(ms, tool_name, None)
            if fn is not None:
                try:
                    if _scans_as(inspect.getsource(fn), scan_patterns):
                        matched += 1
                except (OSError, TypeError):
                    pass
        assert matched >= 3, f"scan is vacuous: only {matched} tools matched"

    def test_bulk_writers_stay_http_excluded(self, mcp_client):
        """ingest_corpus / index_sessions / index_files / backfill_v25 must
        remain excluded from HTTP (or be quota-gated if ever added)."""
        tc, _ = mcp_client
        r, body = _mcp_post(tc, {  # noqa: RUF059
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        })
        names = {t.get("name") for t in body.get("result", {}).get("tools", [])}
        for excluded in ("tortoise_ingest_corpus", "tortoise_index_sessions",
                         "tortoise_index_files", "tortoise_backfill_v25",
                         # ⛔ `tortoise_org_create` was this list's fifth name until #11609
                         # lane P12 ARCHIVED it — it is not "excluded", it does not exist,
                         # and asserting absence over a nonexistent name is vacuous. Its
                         # replacement here is a LIVE excluded door so the arm keeps
                         # measuring the exclusion rather than the registry's contents.
                         "tortoise_index_sources_from_directory"):
            assert excluded not in names, f"{excluded} must stay HTTP-excluded"


class TestSC5IndexFilesSurface:
    """Epic #900 T7 (#1043) — SC5 structural gate for the new tool surface.

    Plan §8.4 S8 row + §6.3: tortoise_index_files joins _QUOTA_GATED
    (the #329 rule stated on ``_QUOTA_GATED``: node/edge-creating MCP write tools MUST
    be quota-gated),
    http_policy=False enforced (#329 posture), DEPRECATED markers on the two
    legacy tools (MCP tool-description surface), tool count net +1.
    """

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_index_files_registered_and_http_excluded(self):
        """The index surface exists, http_policy=False, absent from HTTP_ALLOWED.

        Retargeted by #4282 Phase 2 (#11609 lane C): `tortoise_index_files` was
        retired into `tortoise_index_sources_from_directory`, which carries the
        SAME #329 posture (a server-filesystem walk with a caller-supplied path),
        so the structural gate moves with the capability instead of pinning a
        name that is now served only through the #3883 shim.
        """
        from tortoise.mcp_auth import HTTP_ALLOWED
        from tortoise.tool_registry import TOOL_REGISTRY

        entry = next((t for t in TOOL_REGISTRY
                      if t.name == "tortoise_index_sources_from_directory"), None)
        assert entry is not None, (
            "tortoise_index_sources_from_directory missing from TOOL_REGISTRY")
        assert entry.http_policy is False, "must be http_policy=False (#329 filesystem walk)"
        assert entry.sdk_method == "index_sources_from_directory"
        assert entry.annotations.read_only_hint is False
        assert entry.annotations.destructive_hint is True
        assert "tortoise_index_sources_from_directory" not in HTTP_ALLOWED
        # description carries the corpus_name guidance line (cycle-21)
        assert "corpus_name" in entry.description
        assert "unique corpus_name" in entry.description
        # wrong-tool guidance: a caller holding one of the absorbed per-kind doors
        # is told where the capability went (#3883's contract). ⛔ The CARRIER moved
        # with the capability in #11609 lane C: this container is LIVE, and a live
        # description naming retired tools is exactly the defect
        # `test_9664::test_a_live_tool_description_never_recommends_a_retired_tool`
        # pins against (a tool-grant client cannot call those names). So the
        # redirect is carried by each retired entry's own `retired_use_instead`,
        # which the registry derives from `RETIRED_USE_INSTEAD` — the machine-
        # readable place a shim caller is actually sent. Asserting the names are in
        # THIS prose would pin the superseded carrier AND re-grow the #9664 set.
        assert "file_type='agent_session'" in entry.description
        assert "file_type='doc'" in entry.description
        from tortoise.tool_registry import RETIRED_USE_INSTEAD
        for absorbed, arm in (
            ("tortoise_index_sessions", 'file_type="agent_session"'),
            ("tortoise_ingest_corpus", 'file_type="doc"'),
            ("tortoise_index_files", "file_type=..."),
        ):
            assert absorbed in RETIRED_USE_INSTEAD, (
                f"{absorbed} must be RETIRED into the container")
            assert RETIRED_USE_INSTEAD[absorbed].startswith(
                "tortoise_index_sources_from_directory("), (
                f"{absorbed} must point at the container, not a dead end: "
                f"{RETIRED_USE_INSTEAD[absorbed]!r}")
            assert arm in RETIRED_USE_INSTEAD[absorbed], (
                f"{absorbed} must name the {arm} arm that reproduces it: "
                f"{RETIRED_USE_INSTEAD[absorbed]!r}")

    def test_index_files_quota_gated(self):
        """The index surface MUST join _QUOTA_GATED (S8 pin, I25).

        The retired `tortoise_index_files` keeps its entry — its shim reuses the
        original handler, so that path is still metered — and its live
        replacement is added by #11609 lane C, since the container creates the
        same nodes and edges.
        """
        import tortoise.mcp_server as ms
        for name in ("tortoise_index_files",
                     "tortoise_index_sources_from_directory"):
            assert name in ms._QUOTA_GATED, (
                f"{name} creates nodes AND edges — must be quota-gated")

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_legacy_tools_deprecation_markers(self):
        """Both legacy tools are RETIRED (#3883): they keep the DEPRECATED
        description naming the replacement, and stay http-excluded.

        ⛔ Retargeted by #11609 lane C. The replacement this method used to pin
        (`tortoise_index_files`) was itself RETIRED into
        `tortoise_index_sources_from_directory`, so the old pin asserted a POINTER
        AT A DEAD END — the very defect that finding B2 removed from the pointers
        this PR re-cut. The marker must name a LIVE tool, and the pointer must be
        the one the registry actually serves (derived from `RETIRED_USE_INSTEAD`,
        never a typed copy that can drift with the suite green).
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, RETIRED_USE_INSTEAD, TOOL_REGISTRY
        by_name = {t.name: t for t in RETIRED_TOOL_REGISTRY}
        live = {t.name for t in TOOL_REGISTRY}
        for legacy in ("tortoise_index_sessions", "tortoise_ingest_corpus"):
            d = by_name[legacy].description
            assert d.startswith("DEPRECATED"), f"{legacy} missing DEPRECATED marker: {d}"
            assert "tortoise_index_sources_from_directory" in d, (
                f"{legacy} marker must name the LIVE replacement: {d}")
            assert by_name[legacy].http_policy is False, f"{legacy} must stay http-excluded"
            # The pointer the shim serves IS the live map's value, and its target
            # is a tool a client can actually call (B2: two hops resolve nowhere).
            pointer = by_name[legacy].retired_use_instead
            assert pointer == RETIRED_USE_INSTEAD[legacy], (
                f"{legacy} pointer drifted from RETIRED_USE_INSTEAD: {pointer!r}")
            target = pointer.split("(", 1)[0]
            assert target in live, (
                f"{legacy} points at {target}, which is not a LIVE tool")

    def test_index_files_absent_from_http_tools_list(self, mcp_client):
        """E2E-17(e) structural half: the filesystem walk is not discoverable
        over tenant HTTP (http_policy=False, #329 posture).

        ⛔ Retargeted onto the LIVE container by the #12948 review (P3-5). The
        previous arm asserted only that the RETIRED name `tortoise_index_files`
        was absent — a name-shaped no-op: `_RetiredToolTransform.list_tools`
        strips retired names UNCONDITIONALLY, so no `http_policy` value, however
        wrong, could make that assertion fail. What CAN fail is the live
        container's own policy, so that is what this measures — plus the
        non-vacuity guard that the listing under test is not empty (an empty
        payload would satisfy a bare `not in` on its own).
        """
        tc, _ = mcp_client
        r, body = _mcp_post(tc, {  # noqa: RUF059
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        })
        names = {t.get("name") for t in body.get("result", {}).get("tools", [])}
        assert names, f"the connector listing is empty — nothing was measured: {body}"
        assert "tortoise_index_sources_from_directory" not in names, (
            "the filesystem walk must not be advertised over tenant HTTP: "
            f"{sorted(n for n in names if 'index' in n)}")
        assert "tortoise_index_files" not in names  # retired; stripped by the transform

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_index_files_http_call_refused(self, mcp_client):
        """E2E-17(e): tools/call over HTTP → _http_excluded_error (-32004)."""
        tc, _ = mcp_client
        r, body = _mcp_post(tc, {  # noqa: RUF059
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "tortoise_index_files",
                       "arguments": {"directory": "/tmp"}},
        })
        text = "".join(c.get("text", "") for c in body.get("result", {}).get("content", []))
        assert "-32004" in text or "not available over HTTP" in text, \
            f"expected excluded error, got: {body}"


# ── #2302: tortoise_graph_set_recording HTTP contract ───────────────────

class TestGraphSetRecordingHTTP:
    """#2302 — the per-graph recording override MCP surface is REGISTERED
    (tools/list) and CALLABLE over the mounted tenant HTTP stack, with the
    same semantics as PATCH /v1/graphs/{graph_id} (true/false/null override,
    'default' graph resolution). The override write is control-plane state —
    the registry Graph node prop — verified directly after the call."""

    @staticmethod
    def _unwrap(body: dict) -> dict:
        result = body.get("result", {})
        sc = result.get("structuredContent")
        if sc is not None:
            return sc
        for item in result.get("content", []):
            text = item.get("text")
            if text:
                import json as _json
                try:
                    return _json.loads(text)
                except Exception:
                    continue
        return result

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_registered_and_callable_set_clear_default_graph(self, tmp_path,
                                                             monkeypatch):
        from tortoise.mcp_server import create_http_app

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db = str(tmp_path / "rec.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db)
        reg = TortoiseSDK(db_path=db, namespace="registry")
        team = reg._org_create("rec-http-team")
        reg._graph_create(team["id"], "default", kind="default")
        key = reg._apikey_create(team["id"], "r")["api_key"]

        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            # Advertised to agents (registered + HTTP_ALLOWED + sessions group).
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/list", "params": {}})
            assert r.status_code == 200, r.text
            names = {t.get("name")
                     for t in body.get("result", {}).get("tools", [])}
            assert "tortoise_graph_set_recording" in names, (
                "the recording-on surface must be discoverable over HTTP")
            # Set true on the DEFAULT graph (no graph_id = team-wide default).
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 2,
                                     "method": "tools/call",
                                     "params": {
                                         "name": "tortoise_graph_set_recording",
                                         "arguments": {"recording": True}}})
            assert r.status_code == 200, r.text
            result = self._unwrap(body)
            assert result.get("graph_id") == "default", body
            assert result.get("recording") is True, body
            # Clear back to inherit (null) — node prop gone.
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 3,
                                     "method": "tools/call",
                                     "params": {
                                         "name": "tortoise_graph_set_recording",
                                         "arguments": {"recording": None}}})
            assert r.status_code == 200, r.text
            result = self._unwrap(body)
            assert result.get("recording") is None, body
            rows = reg._get_registry().query(
                "MATCH (g:Graph {org_id:$tid, kind:'default'}) "
                "RETURN g.recording",
                params={"tid": team["id"]},
            ).result_set
            assert rows and rows[0][0] is None, rows


# ── #3656: the tools/call admission boundary, named ────────────────────────

class TestToolCallAdmissionBoundary:
    """#3656 observed ``tools/call`` answered with ``-32602 "Invalid request
    parameters"`` (empty ``data``) for every tool and every token, for ~1 minute.

    WHAT THIS PINS, and why it is a boundary test rather than a race test: on the
    hosted surface the SDK session starts ``Initialized`` (``stateless_http`` is
    on), so the "before initialization was complete" raise in the v2 request path
    (`mcp/server/runner.py`) cannot fire -- ``Connection.from_envelope`` sets
    ``initialized`` there. The reported signature has THREE arms on that path, and
    only the first TWO can produce it on mcp 2.3: (a) a
    ``pydantic.ValidationError`` -- raised by the params validation OR from
    INSIDE a handler -- which ``handler_exception_to_error_data`` maps to the
    opaque ``-32602`` / ``data: ""``; (b) an ``MCPError`` a handler raises CARRYING
    that signature, which ``handler_exception_to_error_data`` -- the v2 site --
    passes through with its OWN ``ErrorData``, so it produces the form with no
    params validator involved. v1 passed it through too, at a different site
    (``mcp/server/lowlevel/server.py``'s ``except McpError as err: response =
    err.error``): the SITE moved, not the pass-through. And (c) any OTHER
    exception escaping the SESSION'S HANDOFF -- ``_handle_incoming``'s write of the
    responder, ``anyio.BrokenResourceError`` once the incoming stream was already
    closed, NOT a handler -- which on v1 the ``except Exception`` in
    ``mcp/shared/session.py`` (no SDK-class test there) answered with this SAME ``-32602`` / ``data: ""`` (an
    internal failure reported as INVALID_PARAMS) and on 2.3 is NOT: the mapping
    returns ``None`` for it, and the two request-agnostic sites then answer
    differently from each other -- ``code=0`` from the legacy dispatcher,
    ``-32603`` ``INTERNAL_ERROR`` from ``mcp/server/runner.py``. A plain exception
    escaping a HANDLER is NOT this arm on either major: v1 answered it ``code=0``
    too (``lowlevel/server.py``'s ``except Exception``).
    Arms (b) and (c) are REPORTED rather than fixed (there is no member to name
    in either, and the fix is the SDK's). Arm (a)'s params leg is what these
    tests bound, end to end. ⛔ Arm (c)'s REACHABILITY is UNMEASURED on mcp 2.3;
    its wire form is READ FROM THE MAPPING'S SOURCE there, not executed, so
    ``tortoise#15318`` must MEASURE the arm rather than look for this signature. Its v1 instrument was a ``ServerSession`` stream API
    v2 removed, so ``test_second_arm_of_the_signature_is_a_broken_incoming_stream``
    -- a name that predates this census; it measures arm (c) -- skips until
    it is re-derived (tortoise#15318). The claim stands in ``mcp_server``; only
    the detector is dark.

    So the invariant is exact: ``/mcp`` answers ``-32602`` for a ``tools/call``
    **iff the transport would dispatch it AND** the SDK's own message decode
    (``jsonrpc_message_adapter``), request-envelope check (``JSONRPCRequest``)
    and params validation (``mcp_types.methods.parse_client_request``, the
    two-stage surface+monolith composition ``mcp/server/runner.py`` runs before
    any handler) reject it -- and when it does, the reason names the rejected
    member.

    ⛔ WHAT THE EQUIVALENCE PIN CAN AND CANNOT SEE (measured, and stated because
    the earlier wording overclaimed). ``_sdk_session_verdict`` calls the SAME SDK
    functions the guard calls, so an SDK-side change moves BOTH sides identically
    and the test stays green -- by construction. What it really pins is the
    guard's USE of the SDK: the right FUNCTION, and every gate present. Those are
    the ways this guard can break on its own, and each one makes it disagree with
    the oracle. The HTTP-level decision matrix separately asserts the middleware
    fires where those same expressions reject.

    Two shapes it CANNOT separate, measured so no future reader assumes otherwise:

    * gate 3's MONOLITH HALF. ``_v2025_11_25.CallToolRequestParams`` and
      ``_types.CallToolRequestParams`` return the same verdict for every shape in
      the case list and for every member mutation tried (``meta``/``_meta``,
      ``inputResponses``, ``requestState``, ``task``, ``arguments``, ``name``,
      unknown extras, a ``progressToken`` that is an int/float/dict/``True``), so
      reverting gate 3 to the monolith request model alone
      (``mcp_types.client_request_adapter`` -- what the pre-mcp-2 guard used) keeps
      this pin green. That regression is caught by the decision matrix, not here.
    * the VERSION argument. This test hard-codes ``DEFAULT_NEGOTIATED_VERSION`` and
      calls ``_tools_call_rejection(raw)`` with none, and all four
      ``HANDSHAKE_PROTOCOL_VERSIONS`` map ``tools/call`` to one surface class
      (``mcp_types._v2025_11_25.CallToolRequest``), so any wrong-but-handshake
      version also passes. (The version's journey ACROSS the middleware boundary
      is pinned separately, by spying on ``parse_client_request`` during real HTTP
      posts in ``test_the_named_error_follows_the_version_header``.)

    A SURFACE-only gate 3 IS separable and in the case list (``inputResponses``, a
    numeric ``requestState``) -- reverting to stage 1 alone reds.
    See ``mcp_server._tools_call_rejection``.

    Dispatched calls use ``tortoise_list_namespaces`` deliberately: these tests
    bound ADMISSION, and a tool that computes embeddings would drag the
    (unrelated, environment-dependent) embedder into a boundary test.
    """

    # The request verbatim from #3656.
    ISSUE_REQUEST = {  # noqa: RUF012
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_create_point",
                   "arguments": {"kind": "statement",
                                 "content": "vgate-ab-probe"}},
    }
    CHEAP_TOOL = "tortoise_list_namespaces"

    @classmethod
    def _client(cls, tmp_path, monkeypatch, name="admission"):
        """Registry on TORTOISE_DB_PATH (same graph the middleware verifies
        against) + the MCP app, mirroring TestOnboardingToolGating."""
        from tortoise.mcp_server import create_http_app
        db_path = str(tmp_path / f"{name}.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
        reg = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg._org_create(name)
        key = reg._apikey_create(team["id"], "t")["api_key"]
        app = create_http_app(allowed_origins=[], _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        return tc

    def test_issue_reproducer_malformed_call_names_the_rejected_member(
            self, tmp_path, monkeypatch):
        """The deterministic reproducer of #3656's exact wire signature.

        Pre-fix the body is ``{"code": -32602, "message": "Invalid request
        parameters", "data": ""}`` -- unactionable, and indistinguishable from
        an internal fault. Post-fix the same code carries the rejected member.
        """
        tc = self._client(tmp_path, monkeypatch)
        with tc:
            # #3656's request with `name` dropped -- well-formed JSON, invalid
            # `tools/call`. No tool is dispatched either way.
            payload = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"arguments": {"kind": "statement",
                                         "content": "vgate-ab-probe"}},
            }
            r, body = _mcp_post(tc, payload)
            assert r.status_code == 200, r.text
            err = body["error"]
            assert err["code"] == -32602, body
            # The client matches the reply to its request by id; a null here
            # would leave a real SDK client waiting forever.
            assert body["id"] == 1, body
            # The member the SDK rejected is named, on the wire.
            assert "params.name" in err["message"], body
            assert err["data"]["method"] == "tools/call", body
            assert ["params", "name"] in [e["loc"] for e in err["data"]["errors"]], body

    @pytest.mark.parametrize("request_id", [1, "abc-def", 9007199254740993])
    def test_the_error_frame_echoes_the_request_id(self, tmp_path, monkeypatch,
                                                   request_id):
        """The id is copied from the request, not defaulted: an error a client
        cannot match to its request is the failure this whole surface avoids.
        """
        tc = self._client(tmp_path, monkeypatch,
                          name=f"id-{str(request_id)[:6]}")
        with tc:
            r, body = _mcp_post(tc, {
                "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"arguments": {}}})
            assert r.status_code == 200, r.text
            assert body["error"]["code"] == -32602, body
            assert body["id"] == request_id, body

    # ── the oracle: the SDK's own decode + params validation, raw body ──────

    @staticmethod
    def _sdk_session_verdict(raw, *, timeout=0.5):
        """What the SDK ITSELF does with ``raw`` — its own admission path.

        Returns the ``error`` object the SDK would emit (``-32602``, the opaque
        message, ``data=""``), or None when it admits the body.

        ⛔ WHY THIS IS NOT A HAND-BUILT SESSION ANY MORE (MCP SDK v2). This
        oracle used to drive a real ``ServerSession`` off two memory streams
        (``ServerSession(read_recv, write_send, InitializationOptions(…),
        stateless=True)``). v2 redesigned that class — it takes a
        ``DispatchContext`` + ``Connection``, the stream pair is gone, and
        raw-body admission moved into the method surface table. The equivalent
        call is the SDK's OWN, the pair the server's request path makes before
        any handler runs (`mcp/server/runner.py`: the per-version surface
        validation and then the monolith params re-validation) — which is
        exactly ``_methods.parse_client_request(method, version, params)`` —
        with the SDK's own exception→wire mapping
        (``mcp/shared/jsonrpc_dispatcher.handler_exception_to_error_data``).

        ⛔ WHAT THIS CANNOT DETECT, said plainly: because it calls the same SDK
        functions the guard calls, an SDK-side change moves both sides the same
        way. It pins the guard's use of the SDK, not the SDK's own behaviour.
        """
        from mcp.shared.jsonrpc_dispatcher import handler_exception_to_error_data
        from mcp.types import DEFAULT_NEGOTIATED_VERSION
        from mcp_types import methods as _methods
        from mcp_types.jsonrpc import JSONRPCRequest, jsonrpc_message_adapter
        from pydantic import ValidationError

        try:
            message = jsonrpc_message_adapter.validate_python(raw)
            # Only a REQUEST is dispatched; a notification/response body is
            # answered 202, so the SDK has no error to emit for it.
            if not isinstance(message, JSONRPCRequest):
                return None
            _methods.parse_client_request(
                message.method, DEFAULT_NEGOTIATED_VERSION, message.params)
        except KeyError:
            return None  # method absent from the surface table: not a shape error
        except ValidationError as exc:
            error = handler_exception_to_error_data(exc)
            return None if error is None else error.model_dump(
                by_alias=True, mode="json", exclude_none=True)
        return None

    def test_guard_verdict_equals_a_real_sdk_session(self, caplog):
        """The guard must decide exactly what the SDK's OWN session decides.

        Both directions matter: rejecting a request the SDK serves (over-strict,
        breaks a working caller) and accepting one it rejects (silently widens
        what ``/mcp`` admits while the opaque error remains).
        """
        import logging

        from tortoise.mcp_server import _tools_call_rejection

        caplog.set_level(logging.ERROR)  # 2.3.0 logs nothing on this path; kept as insurance
        cheap = self.CHEAP_TOOL
        shapes = [
            self.ISSUE_REQUEST,  # #3656's request: admitted (no tool dispatch)
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": {"bogus": 1}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": None, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": 7, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": ["x"]}},
            # ⛔ These two are the ONLY class that separates the SDK's stage-2
            # params model from its stage-1 surface model: the surface ignores
            # both (extras are dropped, `requestState` is undeclared there) and
            # the monolith params model refuses both, so a guard built on the
            # surface alone leaves #3656's opaque signature in place for them.
            # Measured against mcp 2.3.0: surface ADMIT / composition REJECT.
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "inputResponses": {"a": 1}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "requestState": 5}},
        ]
        for raw in shapes:
            live = self._sdk_session_verdict(raw)
            sdk_rejected = (live is not None
                            and live.get("code") == -32602)
            guard_rejected = _tools_call_rejection(raw) is not None
            assert guard_rejected == sdk_rejected, (
                f"guard and the SDK's own session disagree on {raw}: "
                f"guard={guard_rejected} sdk={sdk_rejected} ({live})")

    def test_second_arm_of_the_signature_is_a_broken_incoming_stream(self, caplog):
        """Measures arm (c) -- the arm 2.3 no longer maps to this signature.

        On v1, the same ``except Exception`` in ``BaseSession._receive_loop`` answered
        a WELL-FORMED request with the identical ``-32602`` / ``data: ""`` when
        anything escaped ``_handle_incoming``. In that instrument the session's
        incoming consumer was gone (the stream closed) while the session and its
        write stream were alive, so the request was admitted and the failure was
        written back to the client as "Invalid request parameters".

        This is why the fix is a MESSAGE fix and not a fix for the reported
        transient: there is no member to name in this arm, and no request-side
        guard can reach it (the envelope IS valid -- the envelope is not what
        failed). Whether the hosted surface can enter this state is not
        established here; what is established is that the signature HAD a second
        request-agnostic producer on v1 (arm (c)), which mcp 2.3 no longer maps to
        it — arm (b) is the surviving request-agnostic one — so the module comment
        says so instead of claiming the parameter case is the only one.

        The wire form was the SDK's, not ours, and an upstream release that
        reported this arm correctly was never allowed to redden this repo — which
        is why the v1 form pinned ``xfail`` rather than ``fail``.

        ⛔ IT IS NOW UNMEASURED, AND IT FAILS LOUDLY RATHER THAN PASSING QUIETLY.
        v2 redesigned the class this was driven through: `ServerSession` takes
        `(request_outbound: DispatchContext, connection: Connection)` and has no
        `incoming_messages` stream to close, so the arm cannot be provoked the way
        the v1 implementation exposed it. The claim stands in `mcp_server`; only
        its instrument is gone (tortoise#15318 tracks re-deriving it against the v2
        dispatcher). A guard that silently reports green when its precondition
        changes is the same "inert enforcer" shape this whole PR is about, so the
        non-skip branch FAILS: the day the seam reappears, this reds and says to
        re-derive the arm instead of quietly measuring nothing.
        """
        import logging

        from mcp.server.session import ServerSession

        from tortoise.mcp_server import _tools_call_rejection

        # ⛔ NOT a "30-error dump": on 2.3.0 this path logs NOTHING — both mapping
        # call sites skip their ``logger.exception`` (see the module comment's
        # consequence #1) — so the level is set only as insurance against a future
        # SDK logger flooding the output, without a process-wide logging switch
        # (caplog restores the level).
        caplog.set_level(logging.CRITICAL)
        raw = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
               "params": {"name": self.CHEAP_TOOL, "arguments": {}}}
        # The request-side guard sees nothing wrong: the envelope is valid.
        assert _tools_call_rejection(raw) is None, raw

        if hasattr(ServerSession, "incoming_messages"):
            pytest.fail(
                "`ServerSession.incoming_messages` is back — re-derive this arm "
                "(tortoise#15318) before deleting this fail. As written the test "
                "measures NOTHING below, and passing here would report the second "
                "producer of #3656's -32602 as verified.")
        pytest.skip(
            "unmeasured on MCP SDK v2: the stream-based ServerSession this arm was "
            "driven through is gone (no `incoming_messages`) — re-derive against the "
            "v2 dispatcher, tortoise#15318")

    def test_issue_request_envelope_is_accepted(self):
        """#3656's request is well-formed, so no request-side guard can be the
        source of the reported ``-32602``.

        Asserted against BOTH the guard and the SDK's own admission function,
        which is what makes it evidence rather than a restatement. No HTTP call:
        the verbatim payload names a point-creating tool, and dispatching it
        would drag the embedder into a boundary test.
        """
        from tortoise.mcp_server import _tools_call_rejection
        assert _tools_call_rejection(self.ISSUE_REQUEST) is None
        assert self._sdk_session_verdict(self.ISSUE_REQUEST) is None

    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_a_hidden_tool_is_not_an_admission_error(
            self, tmp_path, monkeypatch):
        """#3656's third hypothesis, MEASURED: a tool that is absent from
        ``tools/list`` still dispatches -- the shrink is a LISTING change, not
        an admission rejection.

        Retargeted at #4282 Phase 3.2. The original hidden state was the
        onboarding hide-list, which no longer has members (the five
        `run_onboarding` tools left the surface). The hypothesis is unchanged
        and is now measured on the OTHER filter: a registry tool outside
        ``HTTP_ALLOWED`` is never listed over HTTP, yet its ``tools/call``
        reaches the handler.

        Retargeted a THIRD time by #4282 row 6. The witness used here was
        ``tortoise_dream_health``, and that container RETIRED it — a retired
        name leaves ``TOOL_REGISTRY`` entirely (it is served through the #3883
        shim, not registered), so the old witness stopped being a registry
        member and this test failed at its own precondition. The witness now is
        ``tortoise_mine_conversations``, which carries the SAME transport guard
        (`_transport_mode.get() == "http"` -> `_http_excluded_error()`, the
        #1090 filesystem-walk exclusion) and is LIVE, so the measured property
        is unchanged: a listing filter, not an admission rejection. The
        witness's membership is now DERIVED and asserted rather than assumed,
        so the next retirement fails with the live population named.
        """
        from tortoise.mcp_auth import ERR_EXCLUDED
        from tortoise.mcp_server import create_http_app
        from tortoise.tool_registry import RETIRED_USE_INSTEAD, TOOL_REGISTRY, get_http_allowed

        # The hidden state is DERIVED at this head: every live registry tool the
        # HTTP filter leaves out. The witness must be one of them (a retired or
        # re-listed name makes the measurement vacuous, so it is refused here).
        live_hidden = {e.name for e in TOOL_REGISTRY} - get_http_allowed()
        # Retargeted a FOURTH time by #11609 lane C: `tortoise_mine_conversations`
        # was retired into `tortoise_mine_knowledge_from_directory`, which
        # carries the same transport guard. The derivation above is what named
        # the replacement, which is why it is asserted rather than assumed.
        hidden = "tortoise_mine_knowledge_from_directory"
        assert live_hidden, (
            "no live tool is outside HTTP_ALLOWED — the hidden state is "
            "unreachable, so this test would measure nothing")
        assert hidden in live_hidden, (
            f"the witness must be a LIVE HTTP-excluded tool; the derived "
            f"population is {sorted(live_hidden)} — did {hidden} retire?")
        assert hidden not in RETIRED_USE_INSTEAD, (
            f"{hidden} is retired; a retired name is not a registry member")
        db_path = str(tmp_path / "hidden.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
        reg = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg._org_create("hidden-team")
        key = reg._apikey_create(team["id"], "t")["api_key"]
        app = create_http_app(allowed_origins=[], _registry_sdk=reg)
        tc = _mounted_test_client(app)
        tc.headers.update({
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        })
        with tc:
            # The hidden state is ASSERTED, not assumed: the name is registered
            # yet absent from the listing.
            assert hidden in {e.name for e in TOOL_REGISTRY}
            assert hidden not in self._list_names(tc, key), (
                "the fixture did not enter the hidden state")
            r, body = _mcp_post(tc, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                # `directory` is REQUIRED on this container (the witness it
                # replaced took only optional arguments), and argument validation
                # runs before the handler — so an empty dict would measure the
                # schema, not the transport filter. The path is never touched: the
                # handler's FIRST statement is the HTTP exclusion.
                "params": {"name": hidden, "arguments": {"directory": "/nonexistent"}}})
            assert r.status_code == 200, r.text
            # Dispatched normally: a tool RESULT (here its own transport
            # refusal), never an admission rejection.
            assert "result" in body, body
            assert body.get("error", {}).get("code") != -32602, body
            # ...and the result is the HANDLER's own payload, not a substitute
            # for a name the transport could not route: `_http_excluded_error`
            # carries ERR_EXCLUDED, which no "tool not found" answer produces.
            blob = json.dumps(body["result"])
            assert str(ERR_EXCLUDED) in blob, (
                f"the handler was not reached — expected its transport refusal "
                f"({ERR_EXCLUDED}), got {blob[:400]}")

    @staticmethod
    def _list_names(tc, key):
        """The gated ``tools/list`` names, as the onboarding tests read them."""
        r = tc.post("/mcp", headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }, json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert r.status_code == 200, r.text
        return {t["name"] for t in _parse_sse_json(r)["result"]["tools"]}

    def test_the_named_error_is_uncacheable_and_unbuffered(self, tmp_path,
                                                           monkeypatch):
        """The intercepted error must carry the transport's own cache/buffer
        headers (``Cache-Control: no-cache, no-transform``,
        ``X-Accel-Buffering: no``), as a real client and its proxies rely on
        them; the rest of the frame is asserted by the reproducer test.
        """
        tc = self._client(tmp_path, monkeypatch, name="headers")
        with tc:
            r, body = _mcp_post(tc, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"arguments": {}}})
            assert r.status_code == 200, r.text
            assert body["error"]["code"] == -32602, body
            # A real MCP client dispatches on the media type; a JSON body here
            # would take its "unexpected content type" path.
            assert r.headers["content-type"].startswith("text/event-stream"), \
                dict(r.headers)
            assert r.headers.get("cache-control") == "no-cache, no-transform", \
                dict(r.headers)
            assert r.headers.get("x-accel-buffering") == "no", dict(r.headers)

    @pytest.mark.parametrize("params,member", [
        (None, ["params"]),
        ({"arguments": {}}, ["params", "name"]),
        ({"name": 7, "arguments": {}}, ["params", "name"]),
        ({"name": CHEAP_TOOL, "arguments": ["x"]}, ["params", "arguments"]),
    ])
    def test_each_rejected_member_is_named(self, tmp_path, monkeypatch,
                                           params, member):
        tc = self._client(tmp_path, monkeypatch,
                          name=f"adm-{member[-1]}-{len(str(params))}")
        with tc:
            payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            if params is not None:
                payload["params"] = params
            r, body = _mcp_post(tc, payload)
            assert r.status_code == 200, r.text
            err = body["error"]
            assert err["code"] == -32602, body
            assert ".".join(member) in err["message"], body
            assert member in [e["loc"] for e in err["data"]["errors"]], body

    def test_wellformed_tools_call_is_never_answered_with_invalid_params(
            self, tmp_path, monkeypatch):
        """Every well-formed variant: the surface answers with a RESULT (never a
        JSON-RPC error). Whether the tool then succeeds or reports isError is
        irrelevant here -- the admission boundary is what this pins."""
        tc = self._client(tmp_path, monkeypatch)
        wellformed = [
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": self.CHEAP_TOOL, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": self.CHEAP_TOOL, "arguments": None}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": self.CHEAP_TOOL}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": self.CHEAP_TOOL, "arguments": {},
                        "_meta": {"progressToken": "t"}}},
            # Unregistered name: a tool outcome, not an admission rejection.
            # (The "hidden from tools/list, still callable" shape this matrix used
            # to carry here was `tortoise_onboarding_state`, which #4282 Phase 3.2
            # TOOK OFF the surface — it is now unregistered, i.e. this very case.
            # The hidden-but-callable property is pinned on a live mechanism by
            # `test_a_hidden_tool_is_not_an_admission_error`, above.)
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "tortoise_nonexistent_xyz", "arguments": {}}},
            # Tool-argument failures are FastMCP's, surfaced as isError results.
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": self.CHEAP_TOOL, "arguments": {"bogus": 1}}},
        ]
        with tc:
            for payload in wellformed:
                r, body = _mcp_post(tc, payload)
                assert r.status_code == 200, (payload, r.text)
                assert "error" not in body, (
                    f"well-formed {payload.get('params')!r} was rejected: {body}")
                assert "result" in body, body

    def test_genuinely_invalid_tools_call_still_returns_invalid_params(
            self, tmp_path, monkeypatch):
        """Bar: the fix must not blanket-accept. An invalid envelope keeps the
        SDK's own code (-32602) -- only the reason is added."""
        tc = self._client(tmp_path, monkeypatch)
        with tc:
            for payload in (
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": 7, "arguments": {}}},
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": self.CHEAP_TOOL, "arguments": ["x"]}},
            ):
                r, body = _mcp_post(tc, payload)
                assert r.status_code == 200, r.text
                assert body["error"]["code"] == -32602, body

    def test_http_admission_decision_tracks_the_sdk_expressions(
            self, tmp_path, monkeypatch):
        """The anti-widening matrix, at the HTTP boundary.

        For every shape below, the surface's accept/reject decision must match
        the SDK's own admission functions, evaluated here (the `TypeAdapter`
        decoding that the SDK's `mcp_types.jsonrpc` module exports, and the SDK's
        method-surface validator that `mcp/server/runner.py` calls before any
        handler). This is an INTEGRATION check against those functions -- it
        pins that the middleware fires where they reject, and cannot detect the
        guard drifting from the SDK (both sides run the same models). That drift
        is what the SDK-oracle above is for; this matrix exists to cover the
        many shapes at the wire level, including the naive
        "widen the validator" fix for #3656.
        """
        from mcp.types import DEFAULT_NEGOTIATED_VERSION, jsonrpc_message_adapter
        from mcp_types import methods as _methods
        from pydantic import ValidationError

        def sdk_rejects(raw) -> bool:
            try:
                # ⛔ MCP SDK v2: `JSONRPCMessage` / `ClientRequest` are UnionType
                # aliases, so the v1 `….model_validate()` / `message.root` form
                # raised AttributeError here -- which this `except` read as
                # "the SDK rejects everything", making the matrix vacuous.
                message = jsonrpc_message_adapter.validate_python(raw)
            except Exception:
                return True  # the transport owns a body it cannot decode
            try:
                # The SDK's real admission path (`mcp/server/runner.py`):
                # per-version surface, then the monolith params model. Judging
                # the dumped envelope with `client_request_adapter` instead was
                # neither stage and admitted/rejected the wrong shapes.
                _methods.parse_client_request(
                    message.method, DEFAULT_NEGOTIATED_VERSION, message.params)
            except KeyError:
                # Method absent from that surface: the SDK answers -32601, which
                # is not a shape error (and not what this matrix posts).
                return False
            except ValidationError:
                return True
            return False

        cheap = self.CHEAP_TOOL
        shapes = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": None, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": 7, "arguments": {}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": ["x"]}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": "x"}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": None}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "arguments": {"bogus": 1}}},
            # ⛔ Stage-2-only rejects: the surface ADMITS both, the monolith
            # params model refuses them, so they are the shapes that separate a
            # surface-only guard from the SDK's real composition.
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "inputResponses": {"a": 1}}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": cheap, "requestState": 5}},
        ]
        tc = self._client(tmp_path, monkeypatch)
        with tc:
            for raw in shapes:
                expected = sdk_rejects(raw)
                r, body = _mcp_post(tc, dict(raw))
                assert r.status_code == 200, (raw, r.text)
                if "error" in body:
                    assert body["error"]["code"] == -32602, (raw, body)
                    assert expected, (
                        "the surface rejected a request the SDK accepts "
                        f"(over-strict): {raw} -> {body}")
                    # ⛔ THE NAMED EVIDENCE, not just the code. The SDK's own
                    # opaque rejection is ALSO a `-32602` with `data: ""`, so
                    # asserting the code alone left this matrix green with the
                    # middleware entirely inert (measured: a guard forced to
                    # `return None` passed every case here). #3656's fix is that
                    # the reason NAMES the member -- that is what is asserted.
                    # The opaque SDK form is exactly "Invalid request
                    # parameters" with `data: ""`; the guard's form names the
                    # member and carries the structured errors.
                    assert body["error"]["message"] != (
                        "Invalid request parameters"), body
                    assert body["error"]["message"].startswith(
                        "Invalid params:"), body
                    assert body["error"]["data"], body
                else:
                    assert not expected, (
                        "the surface accepted a request the SDK rejects "
                        f"(widened): {raw} -> {body}")

    def test_the_guard_uses_the_sdk_composition_and_the_header_version(self):
        """Pins WHICH SDK function the guard uses, and the argument contract.

        ⛔ Without this, a guard reverted to the SDK's stage-1 surface check alone
        agrees with the oracle on every shape whose two stages agree, so the
        function identity is otherwise unmeasured.

        SCOPE, stated because the first version of this docstring overclaimed:
        this calls the guard DIRECTLY, so it says nothing about what the
        middleware passes. The version's journey across that boundary is pinned
        by ``test_the_named_error_follows_the_version_header``.
        """
        from mcp_types import methods as _methods

        from tortoise.mcp_server import _tools_call_rejection

        seen = []
        real = _methods.parse_client_request

        def spy(method, version, params):
            seen.append((method, version))
            return real(method, version, params)

        _methods.parse_client_request = spy
        try:
            raw = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": self.CHEAP_TOOL,
                              "inputResponses": {"a": 1}}}
            assert _tools_call_rejection(raw, version="2025-11-25") is not None
            assert seen == [("tools/call", "2025-11-25")], seen
            # …and the default when the header is absent, which is the value the
            # transport itself substitutes.
            seen.clear()
            _tools_call_rejection(raw)
            assert seen == [("tools/call", "2025-03-26")], seen
        finally:
            _methods.parse_client_request = real

    def test_the_named_error_follows_the_version_header(
            self, tmp_path, monkeypatch):
        """The version the middleware threads decides the verdict, measured.

        Two pinned behaviours the matrix above cannot see on its own:
        (1) a body that only the SDK's SECOND params stage refuses is named when
        the caller declares a legacy version, and (2) a MODERN version is left to
        the SDK -- v2 routes it to `handle_modern_request`, a different ladder
        with its own JSON framing, so the legacy-framed guard must pass it
        through rather than answer for it.
        """
        from mcp_types import methods as _methods

        # ⛔ SPY ACROSS THE MIDDLEWARE BOUNDARY, not beside it. Calling the guard
        # directly and asserting the version the TEST passed measures nothing:
        # all four handshake versions share one surface class (measured: 0
        # differing rows across them in `CLIENT_REQUESTS`), so an HTTP assertion
        # cannot distinguish the header value. Dropping `version=` at
        # `mcp_server`'s call site is invisible unless the spy sits on the path
        # the middleware drives -- measured: it reds here, and it did not before.
        seen: list[tuple[str, str]] = []
        real = _methods.parse_client_request

        def spy(method, version, params):
            seen.append((method, version))
            return real(method, version, params)

        monkeypatch.setattr(_methods, "parse_client_request", spy)
        tc = self._client(tmp_path, monkeypatch)
        composition_only = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": self.CHEAP_TOOL, "inputResponses": {"a": 1}}}
        with tc:
            r, body = _mcp_post(tc, dict(composition_only),
                                headers={"mcp-protocol-version": "2025-11-25"})
            assert r.status_code == 200, r.text
            assert "error" in body, body
            assert "params.inputResponses" in body["error"]["message"], body
            assert ("tools/call", "2025-11-25") in seen, seen
            # …and the transport's default when the caller sends no header, which
            # is what the SDK substitutes for an ABSENT value.
            seen.clear()
            r_abs, _ = _mcp_post(tc, dict(composition_only))
            assert r_abs.status_code == 200, r_abs.text
            assert ("tools/call", "2025-03-26") in seen, seen
            # The modern ladder owns this header version: v2 routes it to
            # `handle_modern_request`, which answers a JSON body with its OWN
            # framing (`400`, envelope-key message) -- so the legacy-framed
            # guard must pass it through rather than answer for it. Measured:
            # 400 + the `_meta` envelope reason, NOT this guard's SSE-shaped
            # "Invalid params: …".
            r2, body2 = _mcp_post(tc, dict(composition_only),
                                  headers={"mcp-protocol-version": "2026-07-28"})
            assert r2.status_code == 400, r2.text
            assert "params.inputResponses" not in (
                body2.get("error", {}).get("message") or ""), body2
            assert "_meta" in (body2.get("error", {}).get("message") or ""), body2

    @pytest.mark.parametrize("raw", [
        # A non-REQUEST root: the transport answers 202, not "invalid params".
        {"jsonrpc": "2.0", "id": 1, "result": {}},
        {"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": "m"}},
        # A tools/call NOTIFICATION (no id): the SDK only logs these.
        {"jsonrpc": "2.0", "method": "tools/call", "params": {}},
        # `method` AND `error` in one body: the union resolves this to a
        # JSONRPCError, so the transport answers 202. This is the shape the
        # root-type gate exists for -- remove it and the guard answers -32602
        # for a request the SDK dispatches as a response.
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "error": {"code": 1, "message": "m"}},
        # A batch array and a non-object body are the transport's business.
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/call"}],
        "not-an-object",
        # A malformed ``jsonrpc`` field: gate-1 JSONRPCMessage rejection, and the
        # transport's own 400 -32602 -- not the MCP-Protocol-Version header,
        # which has its own row below.
        {"jsonrpc": "1.0", "id": 1, "method": "tools/call", "params": {}},
    ])
    def test_bodies_the_transport_does_not_dispatch_are_never_named(self, raw):
        """The over-strict direction: a body the transport does NOT dispatch as a
        request must pass through, never acquire a named ``-32602`` from here.

        The transport answers a non-request root with 202, so answering it with
        an "invalid params" error would replace the SDK's answer for a working
        caller.
        """
        from tortoise.mcp_server import _tools_call_rejection
        assert _tools_call_rejection(raw) is None, raw

    def test_a_response_shaped_body_still_gets_the_transports_202(
            self, tmp_path, monkeypatch):
        """The root-type gate (gate 2), at the HTTP boundary: a body with
        ``method`` AND ``error`` resolves to a JSONRPCError, which the transport
        answers ``202`` -- the middleware must not turn that into a ``-32602``.

        The guard-level test above pins the predicate; this pins that the
        middleware honours it, which is the shape gate 2 was added for.
        """
        tc = self._client(tmp_path, monkeypatch, name="resp-shape")
        with tc:
            r = tc.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "error": {"code": 1, "message": "m"}})
            assert r.status_code == 202, (r.status_code, r.text)
            assert "params.name" not in r.text, r.text

    @pytest.mark.parametrize("headers,expected_status", [
        # `application/jsonx` must stay the transport's 415 -- an exact part
        # match, not a substring (`_check_content_type`).
        ({"Content-Type": "application/jsonx"}, 415),
        # ... while a value that does not START with application/json is the
        # security middleware's 400 (`_validate_content_type`) -- a stricter,
        # earlier gate that an exact-part check alone would sail past.
        ({"Content-Type": "text/plain, application/json"}, 400),
        # SSE mode requires BOTH media types in Accept
        # (`_validate_accept_header` -> module-level `check_accept_headers`).
        ({"Accept": "application/json"}, 406),
        # An unsupported protocol version is a 400 -- but NOT from a legacy
        # version gate (v2 deleted `_validate_protocol_version`): the manager
        # routes any value outside `HANDSHAKE_PROTOCOL_VERSIONS` to
        # `handle_modern_request` (`mcp/server/streamable_http_manager.py`), whose
        # own ladder answers it.
        ({"MCP-Protocol-Version": "1999-01-01"}, 400),
        # ... and so is a PRESENT but EMPTY one, by the SAME route -- `""` is a
        # non-handshake version, so the manager sends it to `handle_modern_request`
        # too (it substitutes the default only when the header is ABSENT, `is None`)
        # and the modern ladder's `_meta` envelope gate answers the 400
        # (`mcp/shared/inbound.py`), not the legacy transport.
        ({"MCP-Protocol-Version": ""}, 400),
        # A declared body over the app's cap: the OUTER
        # `mcp_auth.RequestBodySizeMiddleware` (1 MB) owns this 413, and the
        # guard must neither buffer it nor answer for it. The SDK's own 4 MiB
        # limit is behind that and unreachable here.
        ({"Content-Length": str(8 * 1024 * 1024)}, 413),
    ])
    def test_gates_the_transport_owns_are_not_pre_empted(self, tmp_path,
                                                         monkeypatch, headers,
                                                         expected_status):
        """A request the transport would refuse for its own reasons must reach it
        and keep the transport's status -- the guard speaks only about a request
        the SDK actually parsed and dispatched.

        Each case here was a real divergence: the guard answered ``200`` with a
        named ``-32602`` where the transport answers 400/406/413/415. The status
        is the assertion; the body is asserted only to be free of the guard's
        named message, because WHICH layer produces 400/413 differs by case and
        that layering is not this test's subject.
        """
        tc = self._client(tmp_path, monkeypatch,
                          name=f"gate-{expected_status}")
        payload = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"arguments": {}}})
        with tc:
            r = tc.post("/mcp", content=payload, headers=headers)
            assert r.status_code == expected_status, r.text
            assert "params.name" not in r.text, r.text

    @pytest.mark.parametrize("accept", [
        "application/json, text/event-stream",
        # RFC 7231 wildcards and case/parameter normalisation: the SDK's own
        # `check_accept_headers` honours these (`.split(";")[0].strip().lower()
        # per part`, `*/*`, `application/*`, `text/*`), so a POST carrying them IS
        # dispatched and the guard MUST speak. `*/*` is what several real clients
        # send; under the pre-fix transcription the guard returned False for every
        # one of these, the middleware was skipped, and the SDK answered #3656's
        # opaque `-32602` / `data: ""` — the feature off, silently, for those
        # callers. Measured before the fix: these three shapes named nothing.
        "*/*",
        "application/*, text/*",
        "APPLICATION/JSON, TEXT/EVENT-STREAM",
        "application/json;q=0.9, text/event-stream;q=0.8",
    ])
    def test_a_wildcard_accept_is_still_dispatched_and_named(
            self, tmp_path, monkeypatch, accept):
        """The guard's Accept gate must equal the SDK's, wildcards included.

        Two assertions, and the second is the one the regression needed: the
        guard's own verdict for these headers must agree with the SDK's
        `check_accept_headers`, and the wire must carry the NAMED reason rather
        than the opaque signature.
        """
        from types import SimpleNamespace

        from mcp.server.streamable_http import check_accept_headers

        from tortoise.mcp_server import _transport_would_dispatch_jsonrpc_post

        headers = {"content-type": "application/json",
                   "content-length": "42", "accept": accept}
        assert _transport_would_dispatch_jsonrpc_post("/mcp", "/mcp", headers) is True
        # ... and the SDK itself agrees the header is acceptable, so the assert
        # above is not merely this module agreeing with itself.
        assert all(check_accept_headers(SimpleNamespace(headers=headers))), accept

        tc = self._client(tmp_path, monkeypatch, name=f"accept-{abs(hash(accept)) % 9999}")
        with tc:
            r, body = _mcp_post(
                tc,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"arguments": {}}},
                headers={"Accept": accept})
            assert r.status_code == 200, r.text
            assert body["error"]["code"] == -32602, body
            assert "params.name" in body["error"]["message"], body

    def test_a_path_the_transport_does_not_route_stays_a_404(self, tmp_path,
                                                             monkeypatch):
        """The guard wraps the ROUTER, so without a route check it answers
        ``200 -32602`` for a POST no endpoint ever saw -- replacing the 404."""
        tc = self._client(tmp_path, monkeypatch, name="route")
        with tc:
            r = tc.post("/mcp/bogus", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"arguments": {}}})
            assert r.status_code == 404, r.text
            assert "params.name" not in r.text, r.text

    @pytest.mark.parametrize("headers,expected_status", [
        ({"Origin": "https://evil.example"}, 403),
        ({"Host": "evil.example"}, 421),
    ])
    def test_origin_and_host_refusals_still_precede_the_guard(
            self, tmp_path, monkeypatch, headers, expected_status):
        """DNS-rebinding protection runs OUTSIDE this middleware, so a refused
        Origin/Host must still be refused -- the guard must not answer 200 for a
        request the outer guard rejected.

        Measured for the same reason as the header gates: the SDK transport's
        own host/origin branch is DISABLED here (`create_http_app` builds the
        transport without security settings, so DNS-rebinding protection
        defaults off inside it), which makes the outer
        `HostOriginGuardMiddleware` the ONLY host/origin check -- so this
        middleware must sit behind it and must not answer for a request it
        refused. Posted to ``/mcp/`` (the mount root, trailing slash): from
        ``/mcp`` Starlette redirects, and httpx drops ``Authorization`` on a
        redirect to a different Host -- which would make this measure the test
        client, not the guard.
        """
        from tortoise.mcp_server import create_http_app
        db_path = str(tmp_path / "origin.db")
        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
        monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
        reg = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg._org_create("originteam")
        key = reg._apikey_create(team["id"], "t")["api_key"]
        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              allowed_hosts=["mcp.premiselabs.co"],
                              _registry_sdk=reg)
        tc = _mounted_test_client(app)
        with tc:
            r = tc.post("/mcp/", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"arguments": {}}},
                headers={"Authorization": f"Bearer {key}",
                         "Accept": "application/json, text/event-stream",
                         "Content-Type": "application/json", **headers})
            assert r.status_code == expected_status, r.text
            assert "params.name" not in r.text, r.text

    def test_a_chunked_body_is_left_to_the_sdk_byte_counting_limiter(
            self, tmp_path, monkeypatch):
        """A chunked POST declares no length, so the guard passes it through
        rather than buffering an unbounded body ahead of the SDK's streaming
        4 MiB check (the 413 must stay the limiter's, and the buffer bounded)."""
        tc = self._client(tmp_path, monkeypatch, name="chunked")
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"arguments": {}}}).encode()

        def stream():
            # 5 MiB, in chunks, with no Content-Length.
            yield body
            for _ in range(5):
                yield b"x" * (1024 * 1024)

        with tc:
            r = tc.post("/mcp", content=stream(), headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"})
            assert r.status_code == 413, r.text
            assert "params.name" not in r.text, r.text

    def test_other_methods_are_not_intercepted(self, tmp_path, monkeypatch):
        """The guard is scoped to `tools/call` requests: `initialize`,
        `tools/list` and notifications keep their existing responses."""
        tc = self._client(tmp_path, monkeypatch)
        with tc:
            r, body = _mcp_post(tc, {"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/list"})
            assert r.status_code == 200 and "result" in body, body
            assert "tools" in body["result"], body
            r, body = _mcp_post(tc, {
                "jsonrpc": "2.0", "id": 2, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18",
                           "capabilities": {},
                           "clientInfo": {"name": "p", "version": "1"}}})
            assert r.status_code == 200 and "result" in body, body
            r = tc.post("/mcp", json={"jsonrpc": "2.0",
                                      "method": "notifications/initialized"})
            assert r.status_code in (200, 202), r.text

    def test_interleaved_calls_and_listings_keep_the_admission_boundary(
            self, tmp_path, monkeypatch):
        """#3656's transient was reported under concurrency. What this
        demonstrates is narrow and stated as such: a 4-thread interleaving of
        valid `tools/call` traffic with the gated `tools/list` yields a result
        for every call and no error envelope. It is not evidence about the
        unreproduced transient, and a single-`TestClient` smoke test cannot
        establish a concurrency property.
        """
        import threading

        tc = self._client(tmp_path, monkeypatch)
        failures: list = []
        lock = threading.Lock()

        def worker(wid):
            try:
                for i in range(3):
                    payload = {"jsonrpc": "2.0", "id": 100 + wid * 10 + i,
                               "method": "tools/call",
                               "params": {"name": self.CHEAP_TOOL,
                                          "arguments": {}}}
                    r = tc.post("/mcp", json=payload)
                    body = _parse_sse_json(r)
                    # Every call must come back a RESULT: a status other than
                    # 200, a body that is not an object, or one without a
                    # `result` are all failures, not just an `error` envelope.
                    if r.status_code != 200 or not (
                            isinstance(body, dict) and "result" in body):
                        with lock:
                            failures.append((wid, i, r.status_code, body))
                    if i == 0:
                        tc.post("/mcp", json={"jsonrpc": "2.0",
                                              "id": 200 + wid,
                                              "method": "tools/list"})
            except Exception as exc:
                with lock:
                    failures.append((wid, "EXC", f"{type(exc).__name__}: {exc}"))

        with tc:
            threads = [threading.Thread(target=worker, args=(w,))
                       for w in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        assert not failures, f"concurrent traffic produced errors: {failures}"


# ── #3540 — the tool HOLDER's refusals (epic #1714 cycle-6 mandate 2) ─────
# The tool enable/connect path must refuse an INVALID credential with NO state
# write (and no spool/turn side effect). This proves the credential-validity
# rows (revoked key, expired key) against the SAME tool the dashboard's
# recording toggle drives (tortoise_onboarding_session_recording). The
# non-owner-member row is #3552's contract (the dashboard route's owner/admin
# role matrix) and is asserted there, not duplicated here.

class TestAgentEnableToolHolderRefusals:
    """#3540: a revoked or expired holder is refused before the tool runs, so
    no onboarding state is written. The positive control on the SAME fixture
    (a valid key writes the key) keeps the "no write" assertion non-vacuous."""

    @pytest.fixture
    def holder(self, tmp_path, monkeypatch):
        """Seeded registry + one valid / one revoked / one expired key, plus a
        factory that mounts a FRESH MCP app per key (empty auth cache — so a
        revoked/expired key is re-resolved, never served from the 60s TTL)."""
        from tortoise.mcp_server import create_http_app

        monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
        db = str(tmp_path / "holder.db")
        monkeypatch.setenv("TORTOISE_DB_PATH", db)
        reg = TortoiseSDK(db_path=db, namespace="registry")
        team = reg._org_create("holder-team")
        good = reg._apikey_create(team["id"], "holder")
        revoked = reg._apikey_create(team["id"], "holder")
        expired = reg._apikey_create(team["id"], "holder",
                                    expires_at="2020-01-01T00:00:00+00:00")
        reg._apikey_revoke(revoked["id"])

        def _client(key):
            app = create_http_app(allowed_origins=[], _registry_sdk=reg)
            tc = _mounted_test_client(app)
            tc.headers.update({
                "Authorization": f"Bearer {key}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            })
            return tc

        return reg, team["id"], {
            "good": good["api_key"],
            "revoked": revoked["api_key"],
            "expired": expired["api_key"],
        }, _client

    @staticmethod
    def _team_state(reg, org_id):
        """The raw onboarding_state jsonb on the org's Team node."""
        import json
        rows = reg._get_registry().query(
            "MATCH (t:Team {id:$id}) RETURN t.onboarding_state",
            params={"id": org_id},
        ).result_set
        raw = rows[0][0] if rows else "{}"
        return json.loads(raw) if isinstance(raw, str) else (raw or {})

    @staticmethod
    def _call(tc, enabled):
        return _mcp_post(tc, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "tortoise_onboarding_session_recording",
                       "arguments": {"enabled": enabled}},
        })

    @pytest.mark.parametrize("holder_kind", ["revoked", "expired"])
    @pytest.mark.skip(reason="MCP v2 clean break (#17543): pre-v2 flat-surface assertion; see test_mcp_v2_surface.py")
    def test_invalid_holder_refuses_with_no_state_write(self, holder, holder_kind):
        reg, org_id, keys, client_for = holder
        # Positive control: the SAME call with a valid key reaches the tool
        # and writes the state key — so "no write" below is not vacuous.
        with client_for(keys["good"]) as tc:
            r, body = self._call(tc, enabled=False)
            assert r.status_code == 200, r.text
            assert "error" not in (body or {}), body
            assert body["result"]["isError"] is False, body
        before = dict(self._team_state(reg, org_id))
        assert before.get("session_recording") is False, before

        # The invalid holder is refused BEFORE the tool runs.
        with client_for(keys[holder_kind]) as tc:
            r, body = self._call(tc, enabled=True)
            assert r.status_code == 401, (holder_kind, r.status_code, r.text)
            assert "error" in (body or {}), body

        after = dict(self._team_state(reg, org_id))
        changed = {k for k in after if before.get(k) != after.get(k)}
        assert not changed, (
            f"a {holder_kind} key still wrote onboarding state: {sorted(changed)}")


# ── #16026 — the hosted multi-tenant error boundary ──────────────────────────
#
# Hosted responses (HTTP transport + a real tenant org) must not carry an
# upstream provider's or the server's own failure text; stdio, and every request
# stamped `SELFHOST_ORG_ID`, keep the full passthrough the SDK contract
# promises (#2335 WI-2). ONE test per surface below, at the tool boundary a
# customer's agent actually calls.


def _assert_hosted_ref(value) -> None:
    """The #15356 customer contract is the `err_` PREFIX, not the id's width.

    #16026 review: pinning `err_[0-9a-f]{12}` across ~20 assertions makes widening
    the id a twenty-site edit for a behaviour that did not change — the shape-pin
    the repo's test rule exists to stop.
    """
    assert isinstance(value, str) and value.startswith("err_"), value
    assert len(value) > len("err_") + 3, value


@pytest.fixture
def hosted_mcp():
    """mcp_server with the ContextVars a HOSTED MULTI-TENANT request carries."""
    from tortoise import mcp_auth as ma
    from tortoise import mcp_server as ms

    tokens = (ma._transport_mode.set("http"),
              ma._current_org_id.set("team-16026-hosted"))
    try:
        yield ms
    finally:
        ma._transport_mode.reset(tokens[0])
        ma._current_org_id.reset(tokens[1])


@pytest.fixture
def selfhost_mcp():
    """mcp_server in the SELF-HOST posture (HTTP transport, SELFHOST_ORG_ID)."""
    from tortoise import mcp_auth as ma
    from tortoise import mcp_server as ms

    tokens = (ma._transport_mode.set("http"),
              ma._current_org_id.set(ma.SELFHOST_ORG_ID))
    try:
        yield ms
    finally:
        ma._transport_mode.reset(tokens[0])
        ma._current_org_id.reset(tokens[1])


def _raises(exc):
    def _fn(*_a, **_k):
        raise exc
    return _fn


class TestHostedSafeBoundary16026:
    """#16026 threat class 3: hosted `_safe()` catch-alls, and what must stay."""

    #: An upstream/provider failure, in the words that used to reach a tenant.
    RAW_UPSTREAM = ("upstream https://api.deepseek.com/chat failed: "
                    "402 Payment Required — Key limit exceeded")

    def test_a_foreign_exception_fails_closed_on_hosted(self, hosted_mcp):
        out = hosted_mcp._safe(_raises(RuntimeError(self.RAW_UPSTREAM)))
        _assert_hosted_ref(out["error_ref"])
        blob = json.dumps(out)
        for leak in ("deepseek", "Payment Required", "Key limit exceeded",
                     "https://"):
            assert leak not in blob, (leak, out)

    def test_a_foreign_exception_passes_through_on_self_host(self, selfhost_mcp):
        """The self-host contract is UNCHANGED: the provider's own words survive.

        `_scrub_error` still runs (the pre-existing #43 boundary scrub — it masks
        one shape in the message below), so this asserts the FACTS a self-hoster
        needs, not byte equality: the provider, its status and its billing text.
        """
        passthrough = selfhost_mcp._safe(_raises(RuntimeError(self.RAW_UPSTREAM)))
        blob = json.dumps(passthrough)
        for kept in ("deepseek", "402 Payment Required", "Key limit exceeded"):
            assert kept in blob, (kept, passthrough)
        assert "error_ref" not in passthrough

    def test_user_input_validation_errors_stay_readable_on_hosted(self, hosted_mcp):
        """The 327 SDK `ValueError` validation sites are the agent's only route to
        fixing its call — the boundary must not swallow them."""
        out = hosted_mcp._safe(_raises(
            ValueError("kind must be one of: statement, decision")))
        assert "kind must be one of" in out["error"], out
        assert "error_ref" not in out, out

    def test_a_validation_error_quoting_the_callers_own_url_stays_readable(
            self, hosted_mcp):
        """#16026 review cycle 1: the caller's OWN url or path is not evidence that
        the message is ours. `_safe` must not turn "Source … does not exist" into a
        server fault the agent is told to retry."""
        out = hosted_mcp._safe(_raises(
            ValueError("Source https://acme.example/doc does not exist")))
        assert "does not exist" in out["error"], out
        assert "error_ref" not in out, out

        out = hosted_mcp._safe(_raises(
            ValueError("no such file: /tmp/report.csv")))
        assert "no such file" in out["error"], out
        assert "error_ref" not in out, out

    def test_a_config_value_error_fails_closed_on_hosted(self, hosted_mcp):
        """A `ValueError` that names a server switch is a deployment fault wearing
        the validation class — that one fails closed with a ref."""
        out = hosted_mcp._safe(_raises(
            ValueError("DEEPSEEK_API_KEY is not configured — set it and restart")))
        _assert_hosted_ref(out["error_ref"])
        assert "DEEPSEEK_API_KEY" not in json.dumps(out), out

    def test_quota_check_fault_fails_closed_on_hosted(self, hosted_mcp):
        from tortoise.quota import QuotaCheckError

        out = hosted_mcp._safe(_raises(
            QuotaCheckError("registry row for team X is missing in table teams")))
        assert out["code"] == hosted_mcp.ERR_QUOTA_SERVER, out
        _assert_hosted_ref(out["error_ref"])
        assert "registry row" not in json.dumps(out), out


class TestHostedIngestBoundary16026:
    """#16026 threat class 5: the BYOK notice must not reach a hosted tenant."""

    @staticmethod
    def _receipt() -> dict:
        """A keyless ingest receipt — its warning taken from the SDK's OWN
        constant (#16026 review: a hand-copy lets a reworded SDK sentence leave
        this suite green while the leak returns)."""
        from tortoise.sdk import _INGEST_NO_EXTRACTOR_WARNING

        return {
            "source_url": "https://example.test/doc",
            "title": "doc",
            "status": "stored_no_extractor",
            "points": 0,
            "operators": 0,
            "sections": 0,
            "point_ids": [],
            "failed_sections": [],
            "capture_redactions": 0,
            "warnings": [_INGEST_NO_EXTRACTOR_WARNING],
        }

    @pytest.mark.parametrize("arm", [
        {"text": "a document body"},
        {"url": "https://example.test/doc"},
        {"content_base64": "aGk=", "filename": "x.md"},
    ])
    def test_all_three_arms_sanitize_the_byok_notice_on_hosted(
            self, arm, hosted_mcp, monkeypatch):
        sdk = type("_S", (), {
            "ingest_knowledge": staticmethod(
                lambda **_kw: self._receipt())})()

        monkeypatch.setattr(hosted_mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(hosted_mcp, "_enforce_quota", lambda *a, **k: None)

        out = hosted_mcp.tortoise_ingest_knowledge(**arm)
        assert not isinstance(out, hosted_mcp._SafeError), out
        blob = json.dumps(out)
        assert "set an extractor provider key" not in blob, out
        assert any("err_" in w for w in out["warnings"]), out
        assert out["status"] == "stored_no_extractor", out

    def test_the_self_host_receipt_keeps_the_byok_notice(
            self, selfhost_mcp, monkeypatch):
        sdk = type("_S", (), {
            "ingest_knowledge": staticmethod(
                lambda **_kw: self._receipt())})()

        monkeypatch.setattr(selfhost_mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(selfhost_mcp, "_enforce_quota", lambda *a, **k: None)

        out = selfhost_mcp.tortoise_ingest_knowledge(text="a document body")
        assert "set an extractor provider key" in json.dumps(out), out


class TestHostedCaptureBoundary16026:
    """#16026 threat class 4: an UPSTREAM 402 is never the customer's quota."""

    @pytest.fixture
    def capture_rig(self, hosted_mcp, monkeypatch):
        from tortoise import hosted_api as ha

        recorded: list[tuple] = []

        class _Slot:
            def hold_until(self, fut=None):
                return None

            def release(self):
                return None

        def _impl(body, request, org, slot=None, state=None):
            async def _raise():
                raise self._error
            return _raise()

        monkeypatch.setattr(hosted_mcp, "_carry_capture_allowance_keys",
                            lambda *a, **k: None)
        monkeypatch.setattr(ha, "_reserve_capture_slot", lambda key: _Slot())
        monkeypatch.setattr(ha, "_capture_session_impl", _impl)
        monkeypatch.setattr(ha, "_record_capture_last_error",
                            lambda *a, **k: recorded.append(a))
        monkeypatch.setattr(ha, "_observed_capture_harness",
                            lambda org, claimed, stored: "claude")

        async def _no_stored(*_a, **_k):
            return None

        monkeypatch.setattr(ha, "_stored_session_harness", _no_stored)
        return hosted_mcp, recorded

    def _drive(self, rig, error):
        ms, recorded = rig
        rig_cls = TestHostedCaptureBoundary16026
        rig_cls._error = error
        out = ms.tortoise_session_capture(
            conversation=[{"role": "user", "content": "I think auth is the top issue."}],
            harness="claude")
        return out, recorded

    def test_an_upstream_402_is_a_server_fault_not_a_customer_quota_refusal(self, capture_rig):
        class _UpstreamHTTPError(Exception):
            status_code = 402
            detail = "Payment Required: Key limit exceeded"

        out, recorded = self._drive(
            capture_rig, _UpstreamHTTPError("402 from provider"))
        # NOT a quota refusal: a foreign 402 is the provider's billing state.
        assert out.get("code") != capture_rig[0].ERR_QUOTA, out
        assert out["status"] == 500, out
        _assert_hosted_ref(out["error_ref"])
        assert "Payment Required" not in json.dumps(out), out
        # ...and the per-harness sub-line gets the ref, never the provider's words.
        assert recorded and "Payment Required" not in json.dumps(recorded), recorded
        _assert_hosted_ref(recorded[0][-1].split("(")[-1].split(")")[0])
        assert "internal capture error" in recorded[0][-1], recorded

    def test_a_real_quota_refusal_still_reports_err_quota(self, capture_rig):
        from fastapi import HTTPException

        from tortoise.quota import QuotaExceededError, quota_refusal_payload

        out, _recorded = self._drive(capture_rig, HTTPException(
            status_code=402,
            detail=quota_refusal_payload(QuotaExceededError(
                "Team points limit reached: upgrade your plan.",
                resource="points", used=100, limit=100))))
        assert out.get("code") == capture_rig[0].ERR_QUOTA, out
        assert "points limit reached" in json.dumps(out), out


class TestHostedRecordingBoundary16026:
    """#16026: `tortoise_graph_set_recording` — same split, same boundary."""

    @pytest.fixture
    def recording_rig(self, hosted_mcp, monkeypatch):
        from tortoise import hosted_api as ha
        from tortoise import mcp_auth as ma

        # scopes=None is the "legacy full access / no scope restriction" shape
        # the management gate accepts; a real HTTP request always has one.
        tokens = (ma._current_scopes.set(None),
                  ma._current_legacy_full_access.set(False))
        rig = {"raise": None}

        async def _apply(*_a, **_k):
            raise rig["raise"]

        monkeypatch.setattr(ha, "_apply_graph_recording_override", _apply)
        try:
            yield hosted_mcp, rig
        finally:
            ma._current_scopes.reset(tokens[0])
            ma._current_legacy_full_access.reset(tokens[1])

    def test_a_control_plane_fault_fails_closed_with_a_ref(self, recording_rig):
        ms, rig = recording_rig
        rig["raise"] = RuntimeError(
            "ACL provisioning failed: host=graph:6379 https://internal.example/v1")
        out = ms.tortoise_graph_set_recording(recording=True)
        assert out["status"] == 500, out
        _assert_hosted_ref(out["error_ref"])
        assert "internal.example" not in json.dumps(out), out
        assert "6379" not in json.dumps(out), out

    def test_our_own_refusal_keeps_its_status_and_detail(self, recording_rig):
        from fastapi import HTTPException

        ms, rig = recording_rig
        rig["raise"] = HTTPException(status_code=404, detail="Graph not found")
        out = ms.tortoise_graph_set_recording(recording=True)
        assert out["status"] == 404, out
        assert "Graph not found" in out["error"], out


# ── #10720: the /mcp per-request abuse hook leaves the SHARED default executor ─
# `/mcp` is mounted in the SAME hosted process and the SAME event loop as REST,
# and it carried the exact per-request hop #10618 removed from the REST side:
# `await asyncio.to_thread(_abuse.check_new_country, ...)` inside
# `OrgResolutionMiddleware.dispatch`, awaited BEFORE `call_next`. The loop's
# default executor is `min(32, cpu+4)` — **6** on prod's 2 vCPU — its queue is
# UNBOUNDED, and ~180 other `to_thread` sites compete for it, so a saturated
# pool parked every authenticated `/mcp` request before its handler ran at all.
# That is what #10720's field record looks like from outside: `tools/list` — a
# static catalog that reads no Points and runs no FTS/vector leg — breaching at
# 13.4 s (`504 -32009`) in the same band as `query` and `search`.

#: The bound an authenticated `/mcp` call must answer inside while every shared
#: default-executor slot is occupied. Generous next to a healthy sub-second
#: answer; the point is that it is FINITE on a shape where the pre-#10720 code
#: never returns at all.
_MCP_ANSWER_BOUND_S = 10.0
#: How long the test waits for the stall to be PROVEN established before
#: failing with that premise rather than with an assertion (a stall that never
#: fills the pool proves nothing).
_STALL_ESTABLISHED_S = 30.0


class TestTheMcpAbuseHookLeavesTheSharedPool:
    """#10720 acceptance: `/mcp` answers while the shared pool is stalled."""

    @pytest.fixture
    def geo_hooked_mcp_app(self, tmp_path, monkeypatch):
        """The real mounted tenant-mode MCP app, with the R4 geo hook BLOCKING.

        A real API key so `OrgResolutionMiddleware` resolves for real and runs
        the geo hook for real — the hop is not stubbed out of existence.
        `check_new_country` is swapped for a blocking stub because the
        in-process seen-cache otherwise makes the hook microseconds of work:
        the question here is which EXECUTOR the hop rides, not how slow a store
        is on the day.
        """
        from tortoise import abuse as ab
        from tortoise.mcp_server import create_http_app

        db_path = str(tmp_path / "hook.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg_sdk._org_create("hook-team")
        key = reg_sdk._apikey_create(team["id"], "hook")["api_key"]

        release = threading.Event()
        entered = threading.Event()

        def _blocking_check_new_country(org_id, country, store, now=None):
            entered.set()
            release.wait(_STALL_ESTABLISHED_S * 4)
            return False

        class _StubEngine:
            store = object()

        monkeypatch.setattr(ab, "get_engine", lambda: _StubEngine())
        monkeypatch.setattr(ab, "check_new_country",
                            _blocking_check_new_country)
        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg_sdk)
        try:
            yield app, key, entered, release
        finally:
            # The seam is DELIVERY-preserving (``cancel_on_timeout=False``), so
            # the bound abandons only the AWAIT: the stub is still parked on an
            # ``abuse``-pool worker. Release it, or it holds one of the pool's
            # four process-lifetime workers for every later test.
            release.set()

    @staticmethod
    def _mcp_headers(key: str) -> dict:
        return {
            "Authorization": f"Bearer {key}",
            "CF-IPCountry": "US",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }

    def test_an_authenticated_mcp_call_answers_while_the_shared_pool_is_stalled(
            self, geo_hooked_mcp_app):
        """⛔ RED on the pre-#10720 shape, and the RED is a TIMEOUT, not a wrong
        number: with every shared-executor slot held, the geo hop is queued on
        that pool before `call_next`, so the request never reaches its handler.

        The verb is `tools/list` on purpose — it is the one call in #10720's
        record that reads NO data and still breached, so it cannot be explained
        by a slow data plane.
        """
        import contextlib as _contextlib

        import httpx
        from starlette.applications import Starlette
        from starlette.routing import Mount

        app, key, hook_entered, _release = geo_hooked_mcp_app
        # ⛔ MATCH ASYNCIO'S OWN WIDTH, not ``os.cpu_count() + 4``. 3.13+ derives
        # the default from ``os.process_cpu_count()`` (cpuset-aware) and 3.12
        # from ``os.cpu_count()``; on a CPUSET-RESTRICTED host the real pool is
        # SMALLER than a ``cpu_count()`` estimate, so the ``occupied`` barrier
        # below would never reach this width and the test would RED on a
        # CORRECT implementation. ``pyproject`` allows >=3.12, so both arms
        # matter. (The ``getattr`` default is ``None`` so the ``or`` yields the
        # FUNCTION and the call below is unconditional — defaulting the
        # ``getattr`` to ``os.cpu_count`` returns an un-called function and
        # raises TypeError.)
        width = min(32, ((getattr(os, "process_cpu_count", None)
                          or os.cpu_count)() or 1) + 4)
        answer: dict = {}

        async def _run() -> None:
            parent = Starlette(routes=[Mount("/mcp", app=app)])
            loop = asyncio.get_running_loop()
            release = threading.Event()
            occupied = threading.Event()
            lock = threading.Lock()
            state = {"running": 0}

            def _block() -> None:
                with lock:
                    state["running"] += 1
                    if state["running"] >= width:
                        occupied.set()
                release.wait(_STALL_ESTABLISHED_S * 4)

            blockers = [loop.run_in_executor(None, _block)
                        for _ in range(width)]
            try:
                deadline = time.monotonic() + _STALL_ESTABLISHED_S
                while not occupied.is_set():
                    if time.monotonic() >= deadline:
                        raise AssertionError(
                            f"the shared default executor never reached {width} "
                            "running blockers — the pool was never full, so this "
                            "run proves nothing about the request path (#10720)")
                    await asyncio.sleep(0.01)
                async with app.lifespan(app):
                    transport = httpx.ASGITransport(app=parent)
                    async with httpx.AsyncClient(
                            transport=transport, base_url="http://test",
                            follow_redirects=True) as ac:
                        started = time.monotonic()
                        try:
                            response = await asyncio.wait_for(
                                ac.post("/mcp/",
                                        json={"jsonrpc": "2.0",
                                              "method": "tools/list", "id": 1},
                                        headers=self._mcp_headers(key)),
                                timeout=_MCP_ANSWER_BOUND_S)
                        except TimeoutError:
                            answer["failure"] = (
                                f"POST /mcp (tools/list) did not answer within "
                                f"{_MCP_ANSWER_BOUND_S}s while all {width} "
                                "shared-executor slots were occupied — the "
                                "per-request R4 geo hook is still awaited on "
                                "the SHARED pool before its handler (#10720)")
                            return
                        answer["status"] = response.status_code
                        answer["body"] = response.text[:300]
                        answer["elapsed"] = time.monotonic() - started
            finally:
                release.set()
                for blocker in blockers:
                    with _contextlib.suppress(Exception):
                        await asyncio.wait_for(blocker, timeout=5)

        asyncio.run(_run())
        assert "failure" not in answer, answer.get("failure")
        assert answer["status"] == 200, (
            f"POST /mcp answered {answer['status']}: {answer['body']}")
        assert hook_entered.wait(5.0), (
            "the R4 geo hook never ran, so this test measured the absence of a "
            "hop rather than where the hop goes (#10720)")

    def test_the_mcp_hook_rides_the_bounded_abuse_lane(self, tmp_path,
                                                       monkeypatch):
        """The call SITE is pinned by its SURFACE LABEL, not only by timing:
        `dispatch` must submit through `monitoring.run_abuse_hook_off_loop`
        under the `/mcp` op name.

        A behavioural timing test alone cannot name the lane, and the refusal
        floor needs to say WHICH surface lost a record — so the op is asserted
        here, and it is the ONLY thing asserted. Restoring `asyncio.to_thread`
        records nothing here and reds.

        ⛔ The other knobs — the 1 s bound, `pool="abuse"`,
        `cancel_on_timeout=False` — are deliberately NOT re-pinned here:
        ``tests/test_abuse_integration.py`` pins all three on the shared seam,
        and a second copy in this file is free to drift from it. What is
        surface-specific is the OP LABEL, which no other test can see.
        """
        import tortoise.monitoring as mon
        from tortoise import abuse as ab
        from tortoise.mcp_server import create_http_app

        db_path = str(tmp_path / "rig.db")
        reg_sdk = TortoiseSDK(db_path=db_path, namespace="registry")
        team = reg_sdk._org_create("rig-team")
        key = reg_sdk._apikey_create(team["id"], "rig")["api_key"]

        class _StubEngine:
            store = object()

        monkeypatch.setattr(ab, "get_engine", lambda: _StubEngine())
        monkeypatch.setattr(ab, "check_new_country",
                            lambda *a, **kw: False)
        real = mon.run_control_plane_call
        seen: list[dict] = []

        async def _record(fn, **kwargs):
            seen.append(kwargs)
            return await real(fn, **kwargs)

        monkeypatch.setattr(mon, "run_control_plane_call", _record)
        app = create_http_app(allowed_origins=["https://app.premiselabs.co"],
                              _registry_sdk=reg_sdk)
        with _mounted_test_client(app) as tc:
            response, _body = _mcp_post(
                tc, {"jsonrpc": "2.0", "method": "tools/list", "id": 1},
                headers=self._mcp_headers(key))
            assert response.status_code == 200, response.text

        hook_calls = [c for c in seen
                      if c.get("op") == "abuse.mcp_post_auth"]
        assert hook_calls, (
            "the /mcp R4 geo hook did not go through the bounded control-plane "
            f"seam at all (ops seen: {[c.get('op') for c in seen]}) — a hop "
            "back on `asyncio.to_thread` rides the loop's SHARED default "
            "executor before the handler (#10720)")
        # The op LABEL above is the surface-specific assertion. The pool, the
        # bound and delivery preservation are pinned on the shared seam in
        # ``tests/test_abuse_integration.py`` — not duplicated here.

    def test_the_auth_resolution_rides_the_bounded_auth_lane(self, monkeypatch):
        """#10720/#16149: BOTH Supabase-hosted resolutions are off the loop and
        off the shared default executor, in the same pre-`call_next` block as
        the geo hook.

        * `resolve_oauth_access_token` used to ride `asyncio.to_thread` — the
          loop's SHARED pool, the mechanism this issue removes — and OAuth is a
          first-class hosted path (`/mcp` is mounted with
          `emit_oauth_challenge=True` under tenant auth, so a connector's `oat_`
          token lands here).
        * `resolve_api_key` used to be called INLINE, i.e. ON the event loop
          (#16149): no worker and no bound at all, so one degraded control plane
          stalled EVERY concurrent request in the process. REST already
          offloaded the identical call through this same seam
          (`hosted_api._cp_offload(op="resolve_api_key")`), so the two surfaces
          now match instead of diverging one line apart.

        Driven through `dispatch` directly: the tenant-mode Supabase branch is
        not reachable from the mounted app in this suite (`is_supabase_enabled()`
        is False there, so the app-level tests take the local registry path),
        and a test that never enters the branch cannot pin it.

        The LANE is asserted (`pool="auth"`) because that is the one thing the
        shared seam's own pins cannot express: the same seam serves the
        best-effort hooks on `abuse`, and an auth resolution that landed on THAT
        pool would let a saturated geo hook consume the capacity authentication
        needs — the split #10618 exists to keep.
        """
        from starlette.requests import Request

        import tortoise.monitoring as mon
        import tortoise.supabase_control as sc
        from tortoise import mcp_auth as ma

        org = {"org_id": "org-auth-lane", "key_id": None, "scopes": [],
               "delegation_depth": None}
        seen: list[tuple[str, str | None]] = []
        real = mon.run_control_plane_call

        async def _record(fn, **kwargs):
            seen.append((kwargs.get("op"), kwargs.get("pool")))
            return await real(fn, **kwargs)

        monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
        monkeypatch.setattr(sc, "get_control_plane", lambda: object())
        monkeypatch.setattr(sc, "resolve_api_key", lambda cp, tok: dict(org))
        monkeypatch.setattr(mon, "run_control_plane_call", _record)

        import tortoise.oauth as oauth_mod
        monkeypatch.setattr(oauth_mod, "resolve_oauth_access_token",
                            lambda cp, tok: dict(org))

        async def _call_next(_request):
            return "REACHED-HANDLER"

        def _request(token: str) -> Request:
            return Request({
                "type": "http", "method": "POST", "path": "/mcp/",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
                "query_string": b"",
            })

        async def _run() -> list:
            return [
                await ma.OrgResolutionMiddleware(lambda s, r, snd: None)
                    .dispatch(_request("tt_auth_lane_key"), _call_next),
                await ma.OrgResolutionMiddleware(lambda s, r, snd: None)
                    .dispatch(_request("oat_auth_lane_token"), _call_next),
            ]

        outcomes = asyncio.run(_run())
        assert outcomes == ["REACHED-HANDLER", "REACHED-HANDLER"], outcomes
        assert seen == [("resolve_api_key", "auth"),
                        ("oauth.resolve_access_token", "auth")], (
            "both hosted /mcp auth resolutions must ride the bounded control-"
            f"plane seam on the AUTH lane; ops/pools seen: {seen}. A resolution "
            "that runs inline blocks the loop; one on `asyncio.to_thread` rides "
            "the SHARED executor before any handler; and one on the `abuse` "
            "lane lets a saturated telemetry hook starve authentication "
            "(#10720/#16149)")
