"""#4387 item 2 — the suite's egress guard (tests/conftest.py).

Pins BOTH directions of the guard installed at configure time by
``tests/conftest.py::_install_hermetic_egress_guard`` (called from
``pytest_configure``):

  * a real (non-loopback) egress attempt is blocked at the transport, and the
    analytics POST / JWKS GET are answered by the stub and recorded;
  * loopback and the in-process TestClient transport are NOT blocked.

The guard is process-wide test-suite infrastructure, so these tests exercise it
exactly as the SUPABASE_URL-setting files do — through the real product call
sites (``hosted_api._track_analytics_event``, ``session_auth._fetch_jwks``).
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
import requests

import tortoise.hosted_api as ha

# #4387 review: the guard must already be in place when this module is IMPORTED
# (collection), not merely before its first test runs. A session-scoped fixture
# installs too late for collection-time egress — including the `--collect-only`
# pass that emits the skip-guard manifest — so this is asserted at import time.
# A regression to fixture-time installation fails the suite during collection
# instead of passing quietly.
assert httpx.HTTPTransport.handle_request.__qualname__ == "_hermetic_handle_request", (
    "the #4387 egress guard is not installed at import/collection time"
)
assert httpx.AsyncHTTPTransport.handle_async_request.__qualname__ == (
    "_hermetic_handle_async_request"
), "the #4387 async egress guard is not installed at import/collection time"

# fastmcp 4's whole HTTP stack is the `httpx2` fork, whose transports are a
# SEPARATE class hierarchy — so the `httpx` patch above cannot reach MCP client
# egress. Both stacks are asserted here for the same collection-time reason.
try:
    import httpx2
except ImportError:  # pragma: no cover — a box without fastmcp 4
    httpx2 = None
if httpx2 is not None:
    assert httpx2.HTTPTransport.handle_request.__qualname__ == (
        "_hermetic_handle_httpx2_request"
    ), "the #4387 guard does not cover the httpx2 fork the MCP client uses"
    assert httpx2.AsyncHTTPTransport.handle_async_request.__qualname__ == (
        "_hermetic_handle_httpx2_async_request"
    ), "the #4387 async guard does not cover the httpx2 fork"

# The other two HTTP stacks the product uses: requests (urllib3) and
# urllib.request — guarded at their narrowest replaceable seams.
assert requests.adapters.HTTPAdapter.send.__qualname__ == (
    "_hermetic_requests_send"
), "the #4387 guard does not cover requests (urllib3) egress"
assert urllib.request.OpenerDirector.open.__qualname__ == (
    "_hermetic_opener_open"
), "the #4387 guard does not cover urllib.request egress"

_BLOCKED_HOST = "https://hermetic-guard.invalid"


def test_analytics_post_is_served_by_the_stub_and_recorded(
        hermetic_egress, monkeypatch, tmp_path):
    """The sink's real request-building runs; only the wire is stubbed."""
    monkeypatch.setenv("SUPABASE_URL", _BLOCKED_HOST)
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-role-key")
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    fallback = tmp_path / "analytics_fallback.jsonl"
    monkeypatch.setattr(ha, "_ANALYTICS_FALLBACK_PATH", str(fallback))

    outcome = ha._track_analytics_event("org-1", "hermetic_probe",
                                        {"harness": "pi"})

    assert outcome == "supabase", outcome
    assert not fallback.exists(), "the stubbed POST must not fall back to JSONL"
    # Scoped to the host THIS test configured, not a raw list length (#4387
    # review): the recorder is a process global, and a straggling off-loop
    # analytics emit from a preceding test (#4608) would otherwise be counted
    # here as a second post to this test's endpoint.
    posts = [c for c in hermetic_egress.analytics_posts
             if c.host == "hermetic-guard.invalid"]
    assert len(posts) == 1, hermetic_egress.calls
    call = posts[0]
    assert call.method == "POST"
    assert call.host == "hermetic-guard.invalid"
    assert call.path == "/rest/v1/analytics_events"
    # The request the PRODUCT built is observable in full: URL, credential,
    # and the JSON body (the assertion the transport-level stub must not
    # weaken — test_analytics_write_path_resolution.py/:fallback_alert.py pin
    # the same shape with their own client stubs).
    assert call.request.headers["apikey"] == "svc-role-key"
    body = json.loads(call.request.content)
    assert body["org_id"] == "org-1"
    assert body["event_name"] == "hermetic_probe"
    assert body["properties"] == {"harness": "pi"}


def test_jwks_fetch_is_answered_off_the_network(hermetic_egress, monkeypatch):
    """The pre-warm's fetch must be answered here, never by DNS/NXDOMAIN."""
    import tortoise.session_auth as sa

    monkeypatch.setattr(
        sa, "_JWKS_URL", f"{_BLOCKED_HOST}/auth/v1/.well-known/jwks.json")
    # The real _fetch_jwks must reach the guard's canned 503 (an HTTP error),
    # not a ConnectError from a real DNS/connect attempt.
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(sa._fetch_jwks())

    gets = [c for c in hermetic_egress.jwks_gets
            if c.host == "hermetic-guard.invalid"]
    assert len(gets) == 1, hermetic_egress.calls
    assert gets[0].method == "GET"
    assert gets[0].path == "/auth/v1/.well-known/jwks.json"
    assert gets[0].host == "hermetic-guard.invalid"


def test_the_forked_httpx2_transport_is_blocked_too(hermetic_egress):
    """A non-loopback request through the FORKED stack must be blocked, not delegated.

    `tortoise/mcp_client` is `httpx2` end to end under fastmcp 4, and `httpx2`'s
    transports are a different class hierarchy from `httpx`'s — so a guard that
    patched only `httpx` left every MCP client call exiting the process while
    reading as coverage (#15311 review). The failure this pins is silent: nothing
    errors, the request simply leaves. Fail-closed here means the fork's own
    `ConnectError`, and the attempt must appear in the SAME recorder the httpx
    arm writes to, so a test can still see it.
    """
    if httpx2 is None:  # pragma: no cover — a box without fastmcp 4
        pytest.skip("this box installs no httpx2 fork")
    host = "api.resend.com"
    with pytest.raises(httpx2.ConnectError) as ei:
        httpx2.Client(timeout=2, trust_env=False).get(f"https://{host}/emails")
    assert "#4387" in str(ei.value), str(ei.value)
    blocked = [c.host for c in hermetic_egress.blocked if c.host == host]
    assert blocked == [host], hermetic_egress.calls


def test_non_test_egress_is_blocked(hermetic_egress):
    """A non-loopback, non-stubbed host fails loudly and never leaves."""
    with pytest.raises(httpx.ConnectError) as ei:
        httpx.Client(timeout=2, trust_env=False).get(
            "https://api.resend.com/emails")
    assert "#4387" in str(ei.value)
    assert "api.resend.com" in str(ei.value)
    # Scoped to the host this test used, and by MEMBERSHIP not a whole-list
    # equality (#4387 review): the recorder is a process global, so a
    # straggling call from a preceding test (#4608) can append to any kind —
    # including this one. Nothing here can attribute a call to its originator.
    blocked = [c.host for c in hermetic_egress.blocked
               if c.host == "api.resend.com"]
    assert len(blocked) == 1, hermetic_egress.calls


def test_loopback_egress_is_not_blocked():
    """The guard must not blanket-block loopback (local test servers)."""
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.get(f"http://127.0.0.1:{server.server_port}/probe")
        assert resp.status_code == 200
        assert resp.text == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_lookalike_loopback_hostname_is_blocked_not_delegated(hermetic_egress):
    """#4387 review: a STRING prefix is not the 127.0.0.0/8 range.

    `host.startswith("127.")` classified `127.evil.example` as loopback and
    DELEGATED it to the real transport — real DNS, real egress — which is the
    exact silent-egress class this guard exists to stop. The host sits under
    the RFC 6761 reserved `.example` TLD, so it can never resolve: if the
    guard fails open again this test fails on the assertion below, not on a
    live request escaping the suite.
    """
    host = "127.evil.example"
    with pytest.raises(httpx.ConnectError) as ei:
        httpx.Client(timeout=2, trust_env=False).get(f"https://{host}/probe")
    assert "#4387" in str(ei.value), str(ei.value)
    assert [c.host for c in hermetic_egress.blocked if c.host == host] == [host]
    assert host not in [c.host for c in hermetic_egress.loopback]


def test_localhost_suffix_lookalike_is_blocked_not_delegated(hermetic_egress):
    """#4387 review: a STRING suffix is not a loopback classification either.

    `host.endswith(".localhost")` delegated every `*.localhost` name to the real
    transport, so whether the request left the process depended on the OS
    resolver — the accident-of-DNS this guard exists to remove. RFC 6761 does
    reserve the whole `.localhost` namespace for loopback, but that is a
    requirement on resolvers, not something the guard can rely on. Blocked
    fail-closed; `evil.localhost` resolves to 127.0.0.1/::1 on a conforming
    resolver, so if the guard fails open again this test fails on the assertion
    below (nothing listening on :443) rather than on live egress.
    """
    host = "evil.localhost"
    with pytest.raises(httpx.ConnectError) as ei:
        httpx.Client(timeout=2, trust_env=False).get(f"https://{host}/probe")
    assert "#4387" in str(ei.value), str(ei.value)
    assert [c.host for c in hermetic_egress.blocked if c.host == host] == [host]
    assert host not in [c.host for c in hermetic_egress.loopback]


def test_testclient_transport_is_not_blocked():
    """starlette's TestClient uses its own transport — never the guard."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    app = FastAPI()

    @app.get("/ping")
    def ping():
        return {"ok": True}

    with TestClient(app) as client:
        resp = client.get("/ping")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_guard_install_is_reference_counted_across_nested_sessions(
        hermetic_egress):
    """A nested in-process pytest session must not disarm the OUTER one.

    `pytest_configure`/`pytest_unconfigure` are balanced by DEPTH, not by a
    boolean. With a boolean, an inner session's unconfigure (pytester, or a test
    that calls `pytest.main()`) restored the pristine transports and left every
    remaining test in the OUTER session unguarded — silently, because the guard
    is what supplies the blocking.

    The owning module is resolved from the recorder's own class instead of
    `import conftest`: there are four `conftest.py` files under tests/ and only
    one of them is this one.
    """
    conftest = sys.modules[type(hermetic_egress).__module__]
    depth = conftest._HERMETIC_GUARD_DEPTH
    assert depth >= 1, "the guard is not installed in this session"

    conftest._install_hermetic_egress_guard()   # an inner session's configure
    conftest.pytest_unconfigure(None)           # ... and its unconfigure

    assert depth == conftest._HERMETIC_GUARD_DEPTH, (
        "a nested session's unconfigure disarmed the outer session's guard")
    assert httpx.HTTPTransport.handle_request.__qualname__ == (
        "_hermetic_handle_request")
    assert httpx.AsyncHTTPTransport.handle_async_request.__qualname__ == (
        "_hermetic_handle_async_request")
    assert requests.adapters.HTTPAdapter.send.__qualname__ == (
        "_hermetic_requests_send")
    assert urllib.request.OpenerDirector.open.__qualname__ == (
        "_hermetic_opener_open")


def test_requests_non_loopback_is_blocked_and_recorded(hermetic_egress):
    """requests egress is hermetic by design, not by accident of DNS."""
    host = "requests-guard.invalid"
    with pytest.raises(requests.exceptions.ConnectionError) as ei:
        requests.get(f"https://{host}/probe", timeout=2)
    assert "#4387" in str(ei.value), str(ei.value)
    blocked = [c.host for c in hermetic_egress.blocked if c.host == host]
    assert blocked == [host], hermetic_egress.calls


def test_urllib_request_non_loopback_is_blocked_and_recorded(hermetic_egress):
    """urllib.request egress is hermetic by design, not by accident of DNS.

    `ftp:` is network egress too (its handler opens a socket), so only local
    schemes like `file:`/`data:` are outside the guard.
    """
    for host, url in (
            ("urllib-guard.invalid", "https://urllib-guard.invalid/probe"),
            ("ftp-guard.invalid", "ftp://ftp-guard.invalid/probe")):
        with pytest.raises(urllib.error.URLError) as ei:
            urllib.request.urlopen(url, timeout=2)
        assert "#4387" in str(ei.value), str(ei.value)
        blocked = [c.host for c in hermetic_egress.blocked if c.host == host]
        assert blocked == [host], hermetic_egress.calls


def test_requests_and_urllib_loopback_are_not_blocked():
    """The new seams delegate loopback exactly like the httpx seam does."""
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/probe"
        assert requests.get(url, timeout=5).text == "ok"
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()


def test_the_suite_declares_an_offline_embedder_posture(monkeypatch,
                                                       hermetic_egress):
    """#4387: the offline pair is on by default, so a blocked HF load fails
    fast instead of retrying through the guard into a 504 wait-budget breach;
    an explicit caller choice (HF_HUB_OFFLINE=0) stays authoritative."""
    conftest = sys.modules[type(hermetic_egress).__module__]
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    conftest._declare_offline_embedder_default()
    assert os.environ.get("HF_HUB_OFFLINE") == "1"
    assert os.environ.get("TRANSFORMERS_OFFLINE") == "1"
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    conftest._declare_offline_embedder_default()
    assert os.environ.get("HF_HUB_OFFLINE") == "0"
    # The module-level call must apply the default on import, not just the
    # helper when invoked by hand: assert it with both vars unset in a clean
    # subprocess that imports the conftest.
    env = {k: v for k, v in os.environ.items()
           if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")}
    conftest_path = Path(__file__).resolve().with_name("conftest.py")
    out = subprocess.run(
        [sys.executable, "-c",
         "import importlib.util, os; "
         f"spec = importlib.util.spec_from_file_location('_c', {str(conftest_path)!r}); "
         "mod = importlib.util.module_from_spec(spec); "
         "spec.loader.exec_module(mod); "
         "print(os.environ.get('HF_HUB_OFFLINE'), "
         "os.environ.get('TRANSFORMERS_OFFLINE'))"],
        cwd=str(conftest_path.parent.parent), env=env,
        capture_output=True, text=True, timeout=120, check=True)
    assert out.stdout.split() == ["1", "1"], out.stdout + out.stderr


def test_live_item_bypass_restores_offline_env_and_constants(hermetic_egress,
                                                             monkeypatch):
    """A live/integration item gets the network and online embedder, and both
    the env pair and a constants module first imported DURING the item are
    restored afterward (the module latches the bypass while it is in effect)."""
    conftest = sys.modules[type(hermetic_egress).__module__]
    marker = object()

    class _Node:
        def get_closest_marker(self, name):
            return marker if name == "live" else None

    class _Request:
        node = _Node()

    if "huggingface_hub.constants" in sys.modules:
        monkeypatch.delitem(sys.modules, "huggingface_hub.constants")
    before = (os.environ.get("HF_HUB_OFFLINE"),
              os.environ.get("TRANSFORMERS_OFFLINE"))
    imported = types.SimpleNamespace(HF_HUB_OFFLINE=False)
    gen = conftest._hermetic_egress_live_bypass.__wrapped__(_Request())
    next(gen)
    try:
        assert conftest._HERMETIC_EGRESS.allow_live is True
        assert os.environ["HF_HUB_OFFLINE"] == "0"
        assert os.environ["TRANSFORMERS_OFFLINE"] == "0"
        monkeypatch.setitem(sys.modules, "huggingface_hub.constants", imported)
    finally:
        gen.close()
    assert conftest._HERMETIC_EGRESS.allow_live is False
    assert (os.environ.get("HF_HUB_OFFLINE"),
            os.environ.get("TRANSFORMERS_OFFLINE")) == before
    truthy = frozenset({"1", "ON", "YES", "TRUE"})
    expected = ((before[0] or "") or (before[1] or "")).upper() in truthy
    assert imported.HF_HUB_OFFLINE is expected
    # An operator's truthy spelling (HF_HUB_OFFLINE=true) must survive the
    # bypass restore; a literal `== "1"` parse would flip the latch to False.
    monkeypatch.setenv("HF_HUB_OFFLINE", "true")
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    if "huggingface_hub.constants" in sys.modules:
        monkeypatch.delitem(sys.modules, "huggingface_hub.constants")
    imported_truthy = types.SimpleNamespace(HF_HUB_OFFLINE=False)
    gen2 = conftest._hermetic_egress_live_bypass.__wrapped__(_Request())
    next(gen2)
    try:
        monkeypatch.setitem(
            sys.modules, "huggingface_hub.constants", imported_truthy)
    finally:
        gen2.close()
    assert imported_truthy.HF_HUB_OFFLINE is True
    assert os.environ["HF_HUB_OFFLINE"] == "true"


def test_url_credentials_are_redacted_and_userinfo_is_invalid_url(hermetic_egress):
    host = "creds-guard.invalid"
    with pytest.raises(requests.exceptions.ConnectionError) as ei:
        requests.get(f"https://user:hunter2@{host}/probe", timeout=2)
    assert "#4387" in str(ei.value), str(ei.value)
    assert "hunter2" not in str(ei.value), str(ei.value)
    assert [c.host for c in hermetic_egress.blocked
            if c.host == host] == [host]
    for url in (
            "https://user:hunter2@api.premiselabs.co/v1/team",
            "https://user:hunter2@api.premiselabs.co:443/v1/team"):
        with pytest.raises(http.client.InvalidURL) as ei:
            urllib.request.urlopen(url, timeout=2)
        assert "hunter2" not in str(ei.value), str(ei.value)
    assert "api.premiselabs.co" not in [
        c.host for c in hermetic_egress.blocked]


def test_production_e2e_suites_are_marked_live_by_design():
    """The requests/urllib guard must stay out of the way of the env-gated
    production e2e suites (test_blog and hosted remote mode)."""
    root = Path(__file__).resolve().parent.parent
    base = {k: v for k, v in os.environ.items()
            if k not in ("ALLOW_PROD", "E2E_BASE_URL")}
    cases = (
        ("tests/e2e/test_blog.py", {
            "RUN_BLOG_E2E": "1", "ALLOW_PROD": "1",
            "BASE_URL": "https://premiselabs.co",
            "TORTISE_HOST": "https://tortoise.premiselabs.co",
            "APP_HOST": "https://app.premiselabs.co"}),
        ("tests/e2e/hosted", {
            "RUN_HOSTED_E2E": "1", "ALLOW_PROD": "1",
            "E2E_BASE_URL": "https://staging.example.co"}),
    )
    for target, extra in cases:
        env = {**base, **extra, "TORTOISE_TEST_CARVE_OUT": "1"}
        targets = [target]
        if target == "tests/e2e/hosted":
            # Mixed collection: the hosted hook must not mark sibling tests.
            sibling = ("tests/test_hermetic_egress_guard.py::"
                       "test_testclient_transport_is_not_blocked")
            targets.append(sibling)
        out = subprocess.run(
            [sys.executable, "-m", "pytest", *targets, "--collect-only",
             "-q", "-m", "integration", "-p", "no:cacheprovider"],
            cwd=root, env=env, capture_output=True, text=True)
        assert out.returncode == 0, out.stdout + out.stderr
        assert "no tests collected" not in out.stdout.lower(), (
            f"{target} carries no integration marker: {out.stdout}")
        if len(targets) > 1:
            assert "test_testclient_transport_is_not_blocked" not in out.stdout, (
                "the hosted remote-mode hook marked a non-hosted test: "
                + out.stdout)
    # Local mode leaves hosted items UNMARKED (they run hermetic).
    local_env = {k: v for k, v in base.items() if k != "E2E_BASE_URL"}
    local_env.update({"RUN_HOSTED_E2E": "1", "TORTOISE_TEST_CARVE_OUT": "1"})
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/e2e/hosted", "--collect-only",
         "-q", "-m", "integration", "-p", "no:cacheprovider"],
        cwd=root, env=local_env, capture_output=True, text=True)
    assert "no tests collected" in out.stdout.lower(), (
        "local-mode hosted items must stay unmarked integration: " + out.stdout)
