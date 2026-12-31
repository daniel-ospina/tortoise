"""Wave 3 (#17318): OAuth org discovery, CLI auth, and bridge routing/trust wiring.

Targeted behaviour tests for:
  * `/oauth/token` verified org metadata + `GET /oauth/whoami` (no secret echo);
  * `oat_` still refused on REST `/v1/*` (ADR-010);
  * `tortoise login` / `logout` / `whoami` / `trust` end-to-end against the real
    `tortoise/oauth.py` + loopback PKCE + DCR + dual revocation;
  * bridge `.tortoise.json` narrowing headers, eligible `graph` injection,
    session reset on endpoint/principal change, trust refusal, locked `ort_`
    refresh, and bounded credential_command 401 retry.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_client
from tests.fake_control_plane import FakeControlPlane
from tortoise import credential_store as cs
from tortoise import mcp_bridge, mcp_client, oauth, oauth_cli, project_routing
from tortoise.hosted_api import app

_U1 = "9f2c1a40-0000-4a00-8000-000000000001"
TEAM_A = {
    "id": "org-a",
    "name": "Org A",
    "tier": "free",
    "max_users": 2,
    "max_graphs": 2,
    "graph_size_cap": 10000,
    "ops_allowance": 1000,
}
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _member(user_id: str = _U1, org_id: str = "org-a") -> dict:
    return {"user_id": user_id, "org_id": org_id, "role": "owner", "status": "active"}


def _team_cp() -> FakeControlPlane:
    return FakeControlPlane({
        "organizations": [copy.deepcopy(TEAM_A)],
        "org_memberships": [_member()],
        "api_keys": [],
    })


def _enable_supabase(monkeypatch, cp: FakeControlPlane) -> None:
    import tortoise.supabase_control as sc
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _serve_http(dispatch):
    """Start a tiny local HTTP server; dispatch(method, path, headers, body) -> (status, headers, bytes)."""
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            calls.append({"method": self.command, "path": self.path,
                          "headers": headers, "body": body})
            status, extra, payload = dispatch(
                self.command, self.path, headers, body)
            self.send_response(status)
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        do_GET = _handle
        do_POST = _handle

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}", server, calls


def _stop(server) -> None:
    server.shutdown()
    server.server_close()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(project)
    for name in ("TORTOISE_API_KEY", "TORTOISE_MCP_API_KEY", "TORTOISE_MCP_URL",
                 "TORTOISE_API_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cs, "detect_keychain_backend", lambda: None)
    cs._WARNED_READABLE_STORES.clear()
    cs._WARNED_TRACKED_STORES.clear()
    cs._WARNED_STORE_ISSUES.clear()
    cs._WARNED_BACKEND_ERRORS.clear()
    cs._WARNED_PLAINTEXT_FALLBACK = False
    cs._CREDENTIAL_COMMAND_CACHE.clear()
    project_routing._WARNED_PROJECT_ROUTING.clear()
    yield SimpleNamespace(home=home, project=project, tmp=tmp_path)
    cs._CREDENTIAL_COMMAND_CACHE.clear()


def _write_global_key(env, key: str, base: str) -> Path:
    path = env.home / ".tortoise" / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"api_key": key, "api_url": base}), encoding="utf-8")
    return path


def _write_routing(env, payload: dict) -> Path:
    path = env.project / ".tortoise.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_credential_config(env, payload: dict) -> Path:
    path = env.home / ".tortoise" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_command_script(env, state_file: Path, marker: Path | None = None) -> Path:
    script = env.home / "vault-command"
    lines = [
        f"#!{sys.executable}\n",
        f"open({str(marker)!r}, 'a').write('ran\\n')\n" if marker else "",
        f"print(open({str(state_file)!r}).read().strip())\n",
    ]
    script.write_text("".join(lines), encoding="utf-8")
    script.chmod(0o755)
    return script


class _Ctx:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self.response

    def __exit__(self, *exc):
        return False


class _RecordingClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []

    def stream(self, method, url, content=None, timeout=None, headers=None):
        payload = json.loads(content) if content else None
        record = {
            "method": method,
            "url": url,
            "payload": payload,
            "headers": dict(headers or {}),
        }
        self.requests.append(record)
        next_item = self.responses.pop(0)
        response = next_item(record) if callable(next_item) else next_item
        return _Ctx(response)


def _json_response(status: int, payload: dict | None = None, headers: dict | None = None):
    raw = json.dumps(payload).encode() if payload is not None else b""
    return httpx.Response(
        status, content=raw,
        headers={"content-type": "application/json", **(headers or {})},
    )


_BUDGETS = {"handshake": 5.0, "call": 5.0}


def _forward(client, state, payload):
    return mcp_bridge.forward(client, state, payload, _BUDGETS)


# ── OAuth whoami + token org metadata + ADR-010 ─────────────────────────────


@pytest.fixture
def oauth_api(monkeypatch):
    cp = _team_cp()
    _enable_supabase(monkeypatch, cp)
    monkeypatch.setenv("CONSENT_TOKEN_SECRET", "oauth-wave3-test-secret-0123456789")

    async def _fake_session(request):
        return {"user_id": _U1, "email": "u@example.com"}

    monkeypatch.setattr("tortoise.hosted_api.verify_session_jwt", _fake_session)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "oauth.db")
        with patched_tortoise_sdk(db_path), verdict_client(app) as tc:
            yield tc, cp


def test_oauth_token_org_metadata_and_whoami_have_no_secret_echo(oauth_api):
    tc, _cp = oauth_api
    base = "http://testserver"
    redirect = "http://127.0.0.1:8765/callback"
    reg = tc.post("/register", json={
        "client_name": "wave3-cli",
        "redirect_uris": [redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": "mcp offline_access",
    })
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce()
    consent = tc.post("/oauth/consent", json={
        "client_id": client_id,
        "redirect_uri": redirect,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-wave3",
        "scope": "mcp",
        "resource": None,
    }, headers={"Authorization": "Bearer session"})
    assert consent.status_code == 200, consent.text
    tok = tc.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": consent.json()["code"],
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": base + "/mcp",
    })
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["org_id"] == "org-a"
    assert body["org_name"] == "Org A"
    access = body["access_token"]
    refresh = body["refresh_token"]

    who = tc.get("/oauth/whoami", headers={"Authorization": f"Bearer {access}"})
    assert who.status_code == 200, who.text
    info = who.json()
    assert set(info) == {"org_id", "org_name", "scopes", "expires_at", "token_kind"}
    assert info["org_id"] == "org-a" and info["org_name"] == "Org A"
    assert info["token_kind"] == "oauth_access"
    assert "mcp" in info["scopes"]
    assert access not in who.text and refresh not in who.text
    assert "token_hash" not in who.text and "client_secret" not in who.text

    # Post-mint org-name read failure must not consume the code or 500 after mint.
    consent2 = tc.post("/oauth/consent", json={
        "client_id": client_id,
        "redirect_uri": redirect,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-wave3-orgfail",
        "scope": "mcp",
        "resource": None,
    }, headers={"Authorization": "Bearer session"})
    assert consent2.status_code == 200, consent2.text
    original_org_usable = oauth._assert_org_usable
    before_rows = len(_cp.tables.get("oauth_access_tokens", []))

    def _boom_org_usable(cp, org_id):
        raise RuntimeError("control plane blip")

    oauth._assert_org_usable = _boom_org_usable
    try:
        failed = tc.post("/oauth/token", data={
            "grant_type": "authorization_code",
            "code": consent2.json()["code"],
            "redirect_uri": redirect,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": base + "/mcp",
        })
    finally:
        oauth._assert_org_usable = original_org_usable
    assert failed.status_code == 503, failed.text
    assert failed.json()["error"] == "temporarily_unavailable"
    assert len(_cp.tables.get("oauth_access_tokens", [])) == before_rows
    # Pre-mint failure left the code redeemable once the blip clears.
    retried = tc.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": consent2.json()["code"],
        "redirect_uri": redirect,
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": base + "/mcp",
    })
    assert retried.status_code == 200, retried.text

    # Refresh grant carries the same verified org metadata.
    refreshed = tc.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": client_id,
        "resource": base + "/mcp",
    })
    assert refreshed.status_code == 200, refreshed.text
    rbody = refreshed.json()
    assert rbody["org_id"] == "org-a" and rbody["org_name"] == "Org A"
    with_new = tc.get("/oauth/whoami", headers={
        "Authorization": f"Bearer {rbody['access_token']}"})
    assert with_new.status_code == 200, with_new.text

    # Invalid/foreign tokens and missing auth are 401.
    for header in (None, "Bearer bogus", "Bearer tt_not_an_oat"):
        headers = {"Authorization": header} if header else {}
        r = tc.get("/oauth/whoami", headers=headers)
        assert r.status_code == 401, (header, r.status_code, r.text)

    # ADR-010: oat_ remains MCP-only — REST /v1/* refuses it.
    rest = tc.get("/v1/team", headers={"Authorization": f"Bearer {access}"})
    assert rest.status_code == 401, rest.text


# ── CLI login / logout / whoami / trust end-to-end ──────────────────────────


def test_cli_login_whoami_logout_end_to_end(oauth_api, isolated, monkeypatch, capsys):
    cp = _team_cp()
    cp.tables["organizations"] = [copy.deepcopy(TEAM_A)]

    def dispatch(method, path, headers, body):
        base = f"http://{headers.get('host')}"
        parsed = urlsplit(path)
        route = parsed.path
        try:
            if method == "GET" and route == "/.well-known/oauth-authorization-server":
                return 200, {"Content-Type": "application/json"}, json.dumps({
                    "issuer": base,
                    "authorization_endpoint": base + "/oauth/authorize",
                    "token_endpoint": base + "/oauth/token",
                    "registration_endpoint": base + "/register",
                    "revocation_endpoint": base + "/oauth/revoke",
                }).encode()
            if method == "POST" and route == "/register":
                rec = oauth.register_client(cp, json.loads(body))
                return 201, {"Content-Type": "application/json"}, json.dumps(rec).encode()
            if method == "GET" and route == "/oauth/authorize":
                q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                oauth.validate_authorize_params(
                    cp, client_id=q.get("client_id", ""),
                    redirect_uri=q.get("redirect_uri") or None,
                    response_type=q.get("response_type") or None,
                    code_challenge=q.get("code_challenge") or None,
                    code_challenge_method=q.get("code_challenge_method") or "S256",
                    scope=q.get("scope") or None, state=q.get("state"),
                    require_state=True)
                code, _org = oauth.issue_auth_code(
                    cp, client_id=q["client_id"], user_id=_U1, base=base,
                    redirect_uri=q["redirect_uri"],
                    code_challenge=q["code_challenge"], state=q.get("state"),
                    scope=q.get("scope") or "mcp",
                    resource=q.get("resource") or None)
                loc = q["redirect_uri"] + "?" + urlencode(
                    {"code": code, "state": q.get("state", "")})
                return 302, {"Location": loc}, b""
            if method == "POST" and route == "/oauth/token":
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                if form.get("grant_type") == "authorization_code":
                    out = oauth.exchange_auth_code(cp, form, base)
                else:
                    out = oauth.refresh_grant(cp, form, base)
                return 200, {"Content-Type": "application/json"}, json.dumps(out).encode()
            if method == "GET" and route == "/oauth/whoami":
                auth = headers.get("authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                info = oauth.describe_oauth_access_token(cp, token)
                if info is None:
                    return 401, {"Content-Type": "application/json"}, json.dumps({
                        "error": "invalid_token"}).encode()
                return 200, {"Content-Type": "application/json"}, json.dumps(info).encode()
            if method == "POST" and route == "/oauth/revoke":
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                oauth.revoke_token(cp, form)
                return 200, {}, b""
        except oauth.OAuthError as exc:
            return exc.status, {"Content-Type": "application/json"}, json.dumps(exc.body()).encode()
        return 404, {"Content-Type": "application/json"}, json.dumps({"error": "not_found"}).encode()

    base, server, calls = _serve_http(dispatch)
    try:
        def _browser(url: str):
            import urllib.request
            with urllib.request.urlopen(url, timeout=10) as response:
                response.read()

        monkeypatch.setattr(oauth_cli, "_open_browser", _browser)
        from tortoise.__main__ import main

        rc = main(["login", "--url", base, "--org", "org-a", "--timeout", "10"])
        out = capsys.readouterr()
        assert rc == 0, out.err
        assert "Org A" in out.out and "org-a" in out.out
        record = cs.load_oauth_token(base, "org-a")
        assert record is not None
        assert record["access_token"].startswith("oat_")
        assert record["refresh_token"].startswith("ort_")
        assert record["access_token"] not in out.out
        assert record["refresh_token"] not in out.out
        assert record["access_token"] not in out.err
        assert record["refresh_token"] not in out.err
        # DCR + PKCE actually ran.
        assert any(c["path"] == "/register" for c in calls)
        authorize = next(c for c in calls if c["path"].startswith("/oauth/authorize"))
        query = parse_qs(urlsplit(authorize["path"]).query)
        assert query["code_challenge_method"] == ["S256"]
        assert query["redirect_uri"][0].startswith("http://127.0.0.1:")

        rc = main(["whoami", "--json"])
        who_out = capsys.readouterr()
        assert rc == 0, who_out.err
        who = json.loads(who_out.out)
        assert who["org"]["org_id"] == "org-a"
        assert who["org"]["org_name"] == "Org A"
        assert who["org"]["verified"] is True
        assert who["credential"]["kind"] == "oauth"
        assert who["endpoint"] == base + "/mcp/"
        assert record["access_token"] not in who_out.out
        assert record["refresh_token"] not in who_out.out

        rc = main(["logout", "--url", base, "--org", "org-a"])
        logout_out = capsys.readouterr()
        assert rc == 0, logout_out.err
        assert record["access_token"] not in logout_out.out
        assert record["refresh_token"] not in logout_out.out
        assert cs.load_oauth_token(base, "org-a") is None
        # Dual revocation hit /oauth/revoke with both hints, and both rows are stamped.
        revoke_calls = [c for c in calls if c["path"] == "/oauth/revoke"]
        hints = {parse_qs(c["body"].decode())["token_type_hint"][0] for c in revoke_calls}
        assert hints == {"access_token", "refresh_token"}
        access_rows = cp.tables.get("oauth_access_tokens", [])
        refresh_rows = cp.tables.get("oauth_refresh_tokens", [])
        assert access_rows and all(r.get("revoked_at") for r in access_rows)
        assert refresh_rows and all(r.get("revoked_at") for r in refresh_rows)
    finally:
        _stop(server)


def test_cli_trust_records_exact_root_and_org(isolated, capsys, monkeypatch):
    _write_routing(isolated, {"org": "org-a"})
    from tortoise.__main__ import main
    # Non-interactive without --yes must fail closed and write nothing.
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    rc = main(["trust", "--dir", str(isolated.project)])
    assert rc != 0
    root = project_routing.canonical_project_root(isolated.project)
    assert not cs.is_project_org_trusted(root, "org-a")
    capsys.readouterr()
    rc = main(["trust", "--dir", str(isolated.project), "--yes"])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert str(root) in out.out and "org-a" in out.out
    assert cs.is_project_org_trusted(root, "org-a")


# ── Bridge routing headers, graph injection, session reset ──────────────────


def _create_entity_params(**routing):
    return {
        "name": "tortoise_admin_tool",
        "arguments": {
            "name": "create_entity",
            "arguments": {"type": "object", "name": "sample"},
            **routing,
        },
    }


@pytest.mark.parametrize(("dispatcher", "operation"), [
    ("tortoise_admin_tool", "create_entity"),
    ("tortoise_write_tool", "commit_subgraph"),
])
def test_bridge_routes_deferred_names_as_resolved_and_keeps_nested_graph(dispatcher, operation):
    connection = mcp_client.Connection(
        url="http://upstream.example", key=None, source=None, sources=(),
        project_graph="g-main", project_read_graph="g-read",
    )
    params = {
        "name": dispatcher,
        "arguments": {"name": f" {operation} ", "arguments": {}},
    }
    payload = {"method": "tools/call", "params": params}
    routed = mcp_bridge._inject_graph_argument(payload, connection)
    assert routed["params"]["arguments"]["graph"] == "g-main"

    params["arguments"]["arguments"]["graph"] = "g-explicit"
    routed = mcp_bridge._inject_graph_argument(payload, connection)
    assert "graph" not in routed["params"]["arguments"]
    assert routed["params"]["arguments"]["arguments"]["graph"] == "g-explicit"


def test_bridge_narrowing_headers_and_graph_injection(isolated):
    _write_routing(isolated, {
        "org": "org-a", "write_graph": "g-main", "read_graphs": ["g-read"],
    })
    cs.trust_project(isolated.project, "org-a")
    _write_global_key(isolated, "tt_proj", "http://upstream.example")

    client = _RecordingClient([
        _json_response(200, {
            "jsonrpc": "2.0", "id": 1,
            "result": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "serverInfo": {"name": "stub", "version": "0"}},
        }, headers={"mcp-session-id": "sess-1"}),
        _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 3, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 4, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 5, "result": {}}),
    ])
    state: dict = {}

    _forward(client, state, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
    })
    _forward(client, state, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": _create_entity_params(),
    })
    _forward(client, state, {
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "tortoise_read_tool",
                   "arguments": {"name": "list_workspace_sources", "arguments": {}}},
    })
    _forward(client, state, {
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": _create_entity_params(graph="g-explicit"),
    })
    _forward(client, state, {
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "tortoise_search", "arguments": {"query": "x"}},
    })

    injected = client.requests[1]["payload"]["params"]["arguments"]
    assert injected["graph"] == "g-main"
    excluded = client.requests[2]["payload"]["params"]["arguments"]
    assert "graph" not in excluded
    explicit = client.requests[3]["payload"]["params"]["arguments"]
    assert explicit["graph"] == "g-explicit"
    read_args = client.requests[4]["payload"]["params"]["arguments"]
    assert read_args["graph"] == "g-read"

    headers = client.requests[0]["headers"]
    assert headers["X-Tortoise-Org"] == "org-a"
    assert headers["X-Tortoise-Write-Graph"] == "g-main"
    assert headers["X-Tortoise-Read-Graphs"] == "g-read"
    assert headers["Authorization"] == "Bearer tt_proj"


def test_read_only_routing_does_not_inject_into_write_tools(isolated):
    _write_routing(isolated, {"org": "org-a", "read_graphs": ["g-read"]})
    cs.trust_project(isolated.project, "org-a")
    _write_global_key(isolated, "tt_proj", "http://upstream.example")
    client = _RecordingClient([
        _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {}}),
    ])
    _forward(client, {}, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": _create_entity_params(),
    })
    _forward(client, {}, {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "tortoise_search", "arguments": {"query": "x"}},
    })
    assert "graph" not in client.requests[0]["payload"]["params"]["arguments"]
    assert client.requests[1]["payload"]["params"]["arguments"]["graph"] == "g-read"


def test_bridge_emits_sentinel_headers_for_null_and_empty_routing(isolated):
    _write_routing(isolated, {
        "org": "org-a", "write_graph": None, "read_graphs": [],
    })
    cs.trust_project(isolated.project, "org-a")
    _write_global_key(isolated, "tt_readonly", "http://upstream.example")
    client = _RecordingClient([
        _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {}}),
    ])
    _forward(client, {}, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": _create_entity_params(),
    })
    headers = client.requests[0]["headers"]
    assert headers["X-Tortoise-Write-Graph"] == "__none__"
    assert headers["X-Tortoise-Read-Graphs"] == "__none__"
    assert "graph" not in client.requests[0]["payload"]["params"]["arguments"]


def test_untrusted_routing_org_switch_fails_closed_until_trust(isolated):
    _write_routing(isolated, {"org": "org-a"})
    _write_global_key(isolated, "tt_proj", "http://upstream.example")

    connection = mcp_client.resolve_connection()
    assert connection.key is None
    assert connection.denial_code == "MCP-PROJECT-UNTRUSTED"
    assert "tortoise trust" in connection.denial

    client = _RecordingClient([])
    frames = _forward(client, {}, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
    })
    assert "tortoise trust" in frames[0]["error"]["message"]
    assert client.requests == []

    # Direct mcp_client surfaces classify the denial (not a generic outage).
    status = mcp_client.status()
    assert status["status"] == "unconfigured", status
    assert "tortoise trust" in status["error"]
    with pytest.raises(mcp_client.MCPProjectTrustError) as caught:
        mcp_client.list_tools()
    assert "tortoise trust" in str(caught.value)

    cs.trust_project(isolated.project, "org-a")
    ok_client = _RecordingClient([
        _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {}}),
    ])
    _forward(ok_client, {}, {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "tortoise_read_tool",
                   "arguments": {"name": "list_workspace_sources", "arguments": {}}},
    })
    assert ok_client.requests[0]["headers"]["X-Tortoise-Org"] == "org-a"
    assert ok_client.requests[0]["headers"]["Authorization"] == "Bearer tt_proj"


def test_untrusted_checkout_does_not_invoke_credential_command(isolated):
    _write_routing(isolated, {"org": "org-a"})
    state_file = isolated.tmp / "secret.txt"
    state_file.write_text("tt_from_command\n", encoding="utf-8")
    marker = isolated.tmp / "command-ran"
    script = _write_command_script(isolated, state_file, marker)
    _write_credential_config(isolated, {
        "orgs": {"org-a": {"credential_command": [str(script)]}},
    })

    connection = mcp_client.resolve_connection()
    assert connection.denial_code == "MCP-PROJECT-UNTRUSTED"
    assert "tortoise trust" in connection.denial
    assert not marker.exists(), "credential_command ran before project trust"

    cs.trust_project(isolated.project, "org-a")
    connection = mcp_client.resolve_connection()
    assert connection.denial is None
    assert connection.key == "tt_from_command"
    assert connection.credential_kind == "credential_command"
    assert marker.exists()


def test_bridge_resets_session_on_principal_and_endpoint_change(isolated):
    _write_routing(isolated, {"org": "org-a"})
    cs.trust_project(isolated.project, "org-a")
    cred = _write_global_key(isolated, "tt_one", "http://upstream.example")
    client = _RecordingClient([
        _json_response(200, {
            "jsonrpc": "2.0", "id": 1,
            "result": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "serverInfo": {"name": "stub", "version": "0"}},
        }, headers={"mcp-session-id": "sess-1"}),
        _json_response(200, {"jsonrpc": "2.0", "id": 2, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 3, "result": {}}),
        _json_response(200, {"jsonrpc": "2.0", "id": 4, "result": {}}),
    ])
    state: dict = {}
    _forward(client, state, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert state["session_id"] == "sess-1"
    _forward(client, state, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert client.requests[1]["headers"].get("Mcp-Session-Id") == "sess-1"
    assert client.requests[1]["headers"].get("MCP-Protocol-Version") == "2025-06-18"

    # Same endpoint, different principal credential -> session handle must reset.
    cred.write_text(json.dumps({"api_key": "tt_two", "api_url": "http://upstream.example"}))
    _forward(client, state, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert "Mcp-Session-Id" not in client.requests[2]["headers"]
    assert "MCP-Protocol-Version" not in client.requests[2]["headers"]
    assert client.requests[2]["headers"]["Authorization"] == "Bearer tt_two"

    # Different endpoint -> the new request targets it and carries no old session.
    cred.write_text(json.dumps({"api_key": "tt_two", "api_url": "http://other.example"}))
    _forward(client, state, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    assert client.requests[3]["url"].startswith("http://other.example/mcp")
    assert "Mcp-Session-Id" not in client.requests[3]["headers"]
    assert "MCP-Protocol-Version" not in client.requests[3]["headers"]


def test_bridge_invalidates_credential_command_cache_and_retries_once_on_401(isolated):
    _write_routing(isolated, {"org": "org-a"})
    cs.trust_project(isolated.project, "org-a")
    state_file = isolated.tmp / "secret.txt"
    state_file.write_text("tt_v1\n", encoding="utf-8")
    marker = isolated.tmp / "command-runs"
    script = _write_command_script(isolated, state_file, marker)
    _write_credential_config(isolated, {
        "orgs": {"org-a": {"credential_command": [str(script)]}},
    })

    def first_401(record):
        # Rotate the vault secret while answering the stale credential with 401.
        state_file.write_text("tt_v2\n", encoding="utf-8")
        return _json_response(401, {"error": {"message": "Unauthorized"}})

    client = _RecordingClient([
        first_401,
        _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}),
    ])
    frames = _forward(client, {}, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert frames[0]["result"] == {"ok": True}
    assert len(client.requests) == 2
    assert client.requests[0]["headers"]["Authorization"] == "Bearer tt_v1"
    assert client.requests[1]["headers"]["Authorization"] == "Bearer tt_v2"
    assert marker.read_text().count("ran") == 2

    # Bounded: a second 401 is refused, never an infinite loop.
    client2 = _RecordingClient([
        _json_response(401, {"error": {"message": "Unauthorized"}}),
        _json_response(401, {"error": {"message": "Unauthorized"}}),
    ])
    frames2 = _forward(client2, {}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert len(client2.requests) == 2
    assert "error" in frames2[0]


def test_oauth_stored_token_refreshes_under_lock_before_expiry(isolated):
    cs._WARNED_PLAINTEXT_FALLBACK = True  # avoid a one-time warning already emitted
    token_hits: list[dict] = []

    def dispatch(method, path, headers, body):
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        token_hits.append(form)
        return 200, {"Content-Type": "application/json"}, json.dumps({
            "access_token": "oat_new",
            "refresh_token": "ort_new",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "mcp",
            "org_id": "org-a",
            "org_name": "Org A",
        }).encode()

    base, server, _calls = _serve_http(dispatch)
    try:
        _write_routing(isolated, {"org": "org-a"})
        cs.trust_project(isolated.project, "org-a")
        cs.save_oauth_token(
            base, "org-a", "oat_old", "ort_old",
            org_name="Org A", client_id="ct_cli",
            expires_at=time.time() - 5.0, scope="mcp",
        )
        results: list[str | None] = []
        threads = [
            threading.Thread(target=lambda: results.append(
                mcp_client.resolve_connection().key))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        assert results == ["oat_new", "oat_new"]
        # Inter-process lock + reread-under-lock: only ONE refresh hit the server.
        assert len(token_hits) == 1
        assert token_hits[0]["grant_type"] == "refresh_token"
        assert token_hits[0]["refresh_token"] == "ort_old"
        assert token_hits[0]["client_id"] == "ct_cli"
        stored = cs.load_oauth_token(base, "org-a")
        assert stored["access_token"] == "oat_new"
        assert stored["refresh_token"] == "ort_new"

        client = _RecordingClient([
            _json_response(200, {"jsonrpc": "2.0", "id": 1, "result": {}}),
        ])
        _forward(client, {}, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
        })
        assert client.requests[0]["headers"]["Authorization"] == "Bearer oat_new"
        assert client.requests[0]["url"] == base + "/mcp/"
    finally:
        _stop(server)


def test_oauth_refresh_truncated_response_denies_without_raising(isolated, monkeypatch):
    _write_routing(isolated, {"org": "org-a"})
    cs.trust_project(isolated.project, "org-a")
    base = "https://api.premiselabs.co"
    cs.save_oauth_token(
        base, "org-a", "oat_old", "ort_old",
        org_name="Org A", client_id="ct_cli",
        expires_at=time.time() - 5.0, scope="mcp",
    )

    class _TruncatedOpener:
        def open(self, *args, **kwargs):
            raise http.client.IncompleteRead(b"19 bytes", 100)

    monkeypatch.setattr(
        mcp_client._urlrequest, "build_opener",
        lambda *args, **kwargs: _TruncatedOpener())
    connection = mcp_client.resolve_connection()  # must not raise
    assert connection.denial_code == "MCP-OAUTH-REFRESH"
    assert "OAuth refresh transport failure" in connection.denial
    status = mcp_client.status()
    assert status["status"] == "tortoise_unavailable", status
    assert "MCP-OAUTH-REFRESH" in status["error"]

    class _TruncatedCliOpener:
        def open(self, *args, **kwargs):
            raise http.client.IncompleteRead(b"x", 10)

    monkeypatch.setattr(
        oauth_cli._urlrequest, "build_opener",
        lambda *args, **kwargs: _TruncatedCliOpener())
    with pytest.raises(oauth_cli.OAuthCliError):
        oauth_cli._request("GET", base + "/oauth/whoami")

    # Malformed stored/bad URLs must raise the classified error, not ValueError.
    with pytest.raises(cs.TransientRefreshError):
        mcp_client._stored_refresher("not-a-url", "org-a", "ct") ("ort_old")
    with pytest.raises(oauth_cli.OAuthCliError):
        oauth_cli._request("GET", "not-a-url")
    with pytest.raises(oauth_cli.OAuthCliError):
        oauth_cli.normalize_base_url("not-a-url")
    from tortoise.__main__ import main
    assert main(["login", "--url", "not-a-url"]) == 2


def test_cli_and_refresh_refuse_cross_origin_redirects(isolated, monkeypatch):
    target_base, target_server, target_calls = _serve_http(
        lambda method, path, headers, body: (200, {"Content-Type": "application/json"}, b"{}"))
    redirect_base, redirect_server, _ = _serve_http(
        lambda method, path, headers, body: (
            302, {"Location": target_base + "/oauth/whoami"}, b""))
    try:
        status, _raw = oauth_cli._request(
            "GET", redirect_base + "/oauth/whoami",
            headers={"Authorization": "Bearer oat_secret"})
        assert status == 302
        assert target_calls == []
        monkeypatch.setattr(cs, "detect_keychain_backend", lambda: None)
        cs.save_oauth_token(
            redirect_base, "org-a", "oat_old", "ort_old",
            org_name="Org A", client_id="ct",
            expires_at=time.time() - 10,
        )
        _write_routing(isolated, {"org": "org-a"})
        cs.trust_project(isolated.project, "org-a")
        connection = mcp_client.resolve_connection()
        assert connection.denial_code == "MCP-OAUTH-REFRESH"
        assert target_calls == []
    finally:
        _stop(redirect_server)
        _stop(target_server)


def test_whoami_invalid_dir_and_missing_cwd_fail_cleanly(isolated, capsys):
    from tortoise.__main__ import main
    rc = main(["whoami", "--dir", str(isolated.tmp / "does-not-exist"), "--json"])
    out = capsys.readouterr()
    assert rc == 1
    assert json.loads(out.out)["error"]
    # Other malformed URLs / tilde paths must fail cleanly, not traceback.
    assert main(["login", "--url", "http://[::1"]) == 2
    assert main(["logout", "--url", "http://[::1"]) == 2
    assert main(["trust", "--dir", "~nosuchuser", "--org", "x", "--yes"]) == 1
    # Removed cwd must not traceback.
    gone = isolated.tmp / "gone"
    gone.mkdir()
    old = os.getcwd()
    try:
        os.chdir(gone)
        os.rmdir(gone)
        rc = main(["whoami", "--json"])
        out = capsys.readouterr()
        assert rc == 1
        assert json.loads(out.out)["error"]
    finally:
        os.chdir(old)


def test_logout_with_corrupt_plaintext_store_is_not_false_success(isolated, capsys):
    store = isolated.home / ".tortoise" / "oauth.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{not valid json", encoding="utf-8")
    store.chmod(0o600)
    from tortoise.__main__ import main
    rc = main(["logout"])
    out = capsys.readouterr()
    assert rc == 1
    assert "unreadable or unsafe" in out.err


def test_graph_exclusion_and_write_sets_are_shared_with_tool_registry():
    from tortoise import tool_registry
    assert project_routing.GRAPH_ARGUMENT_EXCLUDED == tool_registry.GRAPH_ARGUMENT_EXCLUDED
    assert tool_registry.get_write_tool_names() == project_routing.GRAPH_WRITE_TOOL_NAMES
    assert "create_entity" not in project_routing.GRAPH_ARGUMENT_EXCLUDED
    assert "list_workspace_sources" in project_routing.GRAPH_ARGUMENT_EXCLUDED


def test_whoami_accepts_graph_scoped_api_key_scope_refusal(isolated, capsys, monkeypatch):
    base, server, calls = _serve_http(
        lambda method, path, headers, body: (
            403,
            {"Content-Type": "application/json"},
            json.dumps({"detail": {
                "error_code": "GRAPH_SCOPED_TEAM_SURFACE",
                "message": "Graph-scoped keys cannot access team overview.",
            }}).encode(),
        ))
    try:
        _write_routing(isolated, {"org": "org-a"})
        cs.trust_project(isolated.project, "org-a")
        path = isolated.home / ".tortoise" / "credentials.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "api_key": "tt_graph_scoped",
            "api_url": base,
            "org_id": "org-a",
            "org_name": "Org A",
        }), encoding="utf-8")
        from tortoise.__main__ import main
        rc = main(["whoami", "--json"])
        out = capsys.readouterr()
        assert rc == 0, out.err
        payload = json.loads(out.out)
        assert payload["org"]["org_id"] == "org-a"
        assert payload["org"]["verified"] is True
        assert payload["org"].get("scope_limited") is True
        assert any(c["path"] == "/v1/team" for c in calls)

        # An env key with no trustworthy org metadata must NOT claim verified.
        monkeypatch.delenv("TORTOISE_MCP_URL", raising=False)
        (isolated.home / ".tortoise" / "credentials.json").unlink()
        (isolated.project / ".tortoise.json").unlink()
        monkeypatch.setenv("TORTOISE_API_KEY", "tk_env_graph_scoped")
        monkeypatch.setenv("TORTOISE_MCP_URL", base + "/mcp")
        capsys.readouterr()
        rc = main(["whoami", "--json"])
        out = capsys.readouterr()
        assert rc == 1
        payload = json.loads(out.out)
        assert payload["org"] is None
        assert "no organization could be verified" in payload["error"]
    finally:
        _stop(server)


def test_keychain_index_enables_discovery_and_bare_logout(isolated, monkeypatch, capsys):
    class FakeKeyring:
        def __init__(self):
            self.values = {}

        def get_password(self, service, account):
            return self.values.get((service, account))

        def set_password(self, service, account, secret):
            self.values[(service, account)] = secret

        def delete_password(self, service, account):
            if (service, account) not in self.values:
                raise KeyError(account)
            self.values.pop((service, account))

    fake = FakeKeyring()
    monkeypatch.setattr(cs, "detect_keychain_backend", lambda: "keyring")
    monkeypatch.setattr(cs, "_keyring_module", lambda: fake)

    base, server, calls = _serve_http(
        lambda method, path, headers, body: (200, {}, b""))
    try:
        cs.save_oauth_token(
            base, "org-a", "oat_kc", "ort_kc",
            org_name="Org A", client_id="ct", expires_at=time.time() + 3600,
        )
        assert not (isolated.home / ".tortoise" / "oauth.json").exists()
        listed = cs.list_oauth_orgs()
        assert [(x["api_url"], x["org_id"]) for x in listed] == [(base, "org-a")]
        from tortoise.__main__ import main
        rc = main(["logout"])
        out = capsys.readouterr()
        assert rc == 0, out.err
        assert cs.load_oauth_token(base, "org-a") is None
        revokes = [c for c in calls if c["path"] == "/oauth/revoke"]
        hints = {parse_qs(c["body"].decode())["token_type_hint"][0] for c in revokes}
        assert hints == {"access_token", "refresh_token"}
    finally:
        _stop(server)


def test_corrupt_oauth_index_is_preserved_not_wiped(isolated, monkeypatch):
    class FakeKeyring:
        def __init__(self):
            self.values = {}

        def get_password(self, service, account):
            return self.values.get((service, account))

        def set_password(self, service, account, secret):
            self.values[(service, account)] = secret

        def delete_password(self, service, account):
            self.values.pop((service, account), None)

    fake = FakeKeyring()
    monkeypatch.setattr(cs, "detect_keychain_backend", lambda: "keyring")
    monkeypatch.setattr(cs, "_keyring_module", lambda: fake)
    index = cs.oauth_index_path()
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text("{corrupt index", encoding="utf-8")
    index.chmod(0o600)
    cs.save_oauth_token(
        "https://api.premiselabs.co", "org-b", "oat-b", "ort-b", backend="keyring")
    assert index.read_text(encoding="utf-8") == "{corrupt index"
    assert fake.values, "token should still be saved to keychain"


def test_keychain_logout_read_failure_is_not_reported_as_success(
    isolated, monkeypatch, capsys,
):
    class FakeKeyring:
        def __init__(self):
            self.values = {}
            self.fail_read = False
            self.fail_delete = False

        def get_password(self, service, account):
            if self.fail_read:
                raise RuntimeError("keychain locked")
            return self.values.get((service, account))

        def set_password(self, service, account, secret):
            self.values[(service, account)] = secret

        def delete_password(self, service, account):
            if self.fail_delete:
                raise RuntimeError("keychain locked")
            self.values.pop((service, account), None)

    fake = FakeKeyring()
    monkeypatch.setattr(cs, "detect_keychain_backend", lambda: "keyring")
    monkeypatch.setattr(cs, "_keyring_module", lambda: fake)
    base = "https://api.premiselabs.co"
    cs.save_oauth_token(
        base, "org-a", "oat_kc", "ort_kc",
        org_name="Org A", client_id="ct", expires_at=time.time() + 3600,
    )
    fake.fail_read = True
    fake.fail_delete = True
    from tortoise.__main__ import main
    rc = main(["logout", "--org", "org-a", "--url", base])
    out = capsys.readouterr()
    assert rc == 1
    assert "could not be read" in out.err
    # The discovery index entry must survive a transient read failure.
    assert [item["org_id"] for item in cs.list_oauth_orgs()] == ["org-a"]

    # A transient READ failure must never delete a still-live keychain entry
    # without revoking it, even when delete would succeed.
    fake.fail_read = True
    fake.fail_delete = False
    rc = main(["logout", "--org", "org-a", "--url", base])
    out = capsys.readouterr()
    assert rc == 1
    assert any(k[1].endswith("|org-a") for k in fake.values), fake.values
    assert [item["org_id"] for item in cs.list_oauth_orgs()] == ["org-a"]

    # If the keychain entry was removed out-of-band, logout clears the stale
    # index entry instead of failing forever.
    fake.fail_read = False
    fake.values.clear()
    rc = main(["logout", "--org", "org-a", "--url", base])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert cs.list_oauth_orgs() == []


def test_client_build_wheel_ships_oauth_cli(tmp_path):
    """The thin wheel stages oauth_cli.py and imports it without engine deps."""
    if not __import__("shutil").which("bash"):
        pytest.skip("bash not available")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    # Route build_client.sh's `python3` to a pip-capable interpreter when the
    # active venv's python3 has no pip (same shim the slow wheel gate uses).
    if shutil.which("python3.12") and subprocess.run(
            [shutil.which("python3"), "-m", "pip", "--version"],
            capture_output=True).returncode != 0:
        shim = tmp_path / "pyshim"
        shim.mkdir()
        (shim / "python3").symlink_to(shutil.which("python3.12"))
        env["PATH"] = f"{shim}{os.pathsep}{env.get('PATH', '')}"
    out_dir = tmp_path / "wheel"
    res = subprocess.run(
        ["bash", str(_REPO_ROOT / "client" / "build_client.sh"), str(out_dir)],
        capture_output=True, text=True, timeout=600, env=env, cwd=str(_REPO_ROOT))
    wheels = sorted(out_dir.glob("*.whl"))
    if res.returncode != 0 or not wheels:
        pytest.skip(f"wheel build not feasible in this env: {res.stderr[-400:]}")
    import zipfile
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
    assert "tortoise/oauth_cli.py" in names
    # Extract into a neutral dir and import oauth_cli with the repo not on sys.path.
    extracted = tmp_path / "extracted"
    with zipfile.ZipFile(wheels[0]) as zf:
        zf.extractall(extracted)
    probe = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import tortoise.oauth_cli as c; "
         "print(c.normalize_base_url('https://api.premiselabs.co/mcp'))",
         str(extracted)],
        capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "https://api.premiselabs.co"
