"""CLI OAuth commands + project trust for Wave 3 (#17318).

Stdlib-only (shares ``credential_store`` and ``project_routing`` with the thin
``tortoise-client`` wheel; no engine/heavy imports), so it can be staged into
that wheel without pulling fastapi/falkordb.

Commands:
  * ``tortoise login`` — RFC 8252 loopback redirect + PKCE S256 + DCR, storing
    the minted ``oat_``/``ort_`` tokens (with verified org metadata) via
    credential_store.
  * ``tortoise logout`` — revokes BOTH the access and refresh tokens through
    ``/oauth/revoke`` (RFC 7009) and clears the local stored record.
  * ``tortoise whoami`` — displays the verified org/endpoint/credential source
    and the active ``.tortoise.json`` routing + local trust state, never a
    credential value.
  * ``tortoise trust`` — records an explicit local checkout -> org binding in
    the trust store after printing the exact resolved org and path.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib import error as _urlerror
from urllib import parse as _urlparse
from urllib import request as _urlrequest

from tortoise import credential_store, project_routing

_DEFAULT_BASE_URL = "https://api.premiselabs.co"
_DEFAULT_CALLBACK_PATH = "/callback"
_DEFAULT_SCOPE = "mcp offline_access"

#: Inject/patched in tests rather than calling webbrowser globally at import.
_open_browser = webbrowser.open


class OAuthCliError(RuntimeError):
    """A user-facing OAuth CLI error (never includes token values)."""


def _warn(line: str) -> None:
    if sys.stderr is None:
        return
    with contextlib.suppress(OSError, ValueError):
        # Diagnostics contain redacted error detail only, never token values.
        # codeql[py/clear-text-logging-sensitive-data]
        print(line, file=sys.stderr)


def normalize_base_url(url: str) -> str:
    """Normalize an API base URL (strip trailing slash and any /mcp suffix)."""
    if not isinstance(url, str) or not url.strip():
        raise OAuthCliError("URL must be a non-empty string")
    value = url.strip().rstrip("/")
    try:
        parsed = _urlparse.urlsplit(value)
    except ValueError:
        raise OAuthCliError(
            f"URL must be an absolute http(s) URL: {_printable(value)}") from None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise OAuthCliError(
            f"URL must be an absolute http(s) URL: {_printable(value)}")
    path = parsed.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    elif "/mcp/" in path:
        path = path.split("/mcp/", 1)[0]
    return _urlparse.urlunsplit((parsed.scheme, parsed.netloc, path, "", "")).rstrip("/")


def _request(
    method: str,
    url: str,
    *,
    form: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, bytes]:
    data: bytes | None = None
    req_headers = dict(headers or {})
    if form is not None:
        data = _urlparse.urlencode(form).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req_headers.setdefault("Accept", "application/json")

    class _NoRedirect(_urlrequest.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    try:
        parsed_url = _urlparse.urlsplit(url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise OAuthCliError(
                f"URL must be an absolute http(s) URL: {_printable(url)}")
        request = _urlrequest.Request(url, data=data, method=method, headers=req_headers)
        opener = _urlrequest.build_opener(_NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except _urlerror.HTTPError as exc:
        raw = b""
        with contextlib.suppress(Exception):
            raw = exc.read() if exc.fp else b""
        return exc.code, raw
    except (_urlerror.URLError, OSError, TimeoutError, ValueError,
            http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise OAuthCliError(
            f"Cannot reach {url}: {_printable(reason)}") from None


def _printable(value: object) -> str:
    return str(value).replace("\r", " ").replace("\n", " ")[:300]


def _redact(text: str, *secrets_: str | None) -> str:
    for secret in secrets_:
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def _decode_json(raw: bytes, context: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OAuthCliError(f"{context} returned a non-JSON response") from None


def _error_detail(raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    description = payload.get("error_description")
    detail = payload.get("detail")
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("error_code") or detail
    parts = []
    if isinstance(error, str) and error:
        parts.append(error)
    if isinstance(description, str) and description:
        parts.append(description)
    elif detail:
        parts.append(_printable(detail))
    return ": ".join(parts)


def discover_metadata(base: str) -> dict[str, Any]:
    """Fetch RFC 8414 metadata; fall back to the standard endpoints on failure."""
    defaults = {
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/register",
        "revocation_endpoint": base + "/oauth/revoke",
    }
    try:
        status, raw = _request(
            "GET", base + "/.well-known/oauth-authorization-server", timeout=10.0)
    except OAuthCliError:
        return defaults
    if not (200 <= status < 300):
        return defaults
    try:
        data = _decode_json(raw, "Authorization server metadata")
    except OAuthCliError:
        return defaults
    if not isinstance(data, dict):
        return defaults
    out = dict(defaults)
    for key in defaults:
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            out[key] = value
    return out


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = _urlparse.urlsplit(self.path)
        if parsed.path != _DEFAULT_CALLBACK_PATH:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        params = _urlparse.parse_qs(parsed.query, keep_blank_values=True)
        result = {key: values[0] for key, values in params.items() if values}
        self.server.callback_result = result  # type: ignore[attr-defined]
        body = (
            b"<html><body><h3>Tortoise login received.</h3>"
            b"<p>You can close this window and return to the terminal.</p>"
            b"</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def _wait_for_callback(server: HTTPServer, timeout_s: float) -> dict[str, str] | None:
    deadline = time.monotonic() + max(0.1, timeout_s)
    while time.monotonic() < deadline:
        remaining = max(0.05, min(1.0, deadline - time.monotonic()))
        server.timeout = remaining
        server.handle_request()
        result = getattr(server, "callback_result", None)
        if result is not None:
            return result
    return None


def _register_client(
    registration_endpoint: str, redirect_uri: str, scope: str,
) -> dict[str, Any]:
    status, raw = _request(
        "POST", registration_endpoint,
        json_body={
            "client_name": "Tortoise CLI",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": scope,
        },
    )
    if not (200 <= status < 300):
        detail = _error_detail(raw)
        raise OAuthCliError(
            f"Dynamic client registration failed (HTTP {status})"
            + (f": {detail}" if detail else ""))
    data = _decode_json(raw, "Client registration")
    if not isinstance(data, dict) or not isinstance(data.get("client_id"), str):
        raise OAuthCliError("Client registration response carried no client_id")
    return data


def _exchange_code(
    token_endpoint: str, *, client_id: str, code: str, verifier: str,
    redirect_uri: str, resource: str,
) -> dict[str, Any]:
    status, raw = _request(
        "POST", token_endpoint,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": resource,
        },
    )
    if not (200 <= status < 300):
        detail = _error_detail(raw)
        raise OAuthCliError(
            f"Token exchange failed (HTTP {status})"
            + (f": {detail}" if detail else ""))
    data = _decode_json(raw, "Token exchange")
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise OAuthCliError("Token exchange response carried no access_token")
    return data


def _whoami_request(base: str, access_token: str) -> dict[str, Any]:
    status, raw = _request(
        "GET", base + "/oauth/whoami",
        headers={"Authorization": f"Bearer {access_token}"})
    if not (200 <= status < 300):
        detail = _error_detail(raw)
        raise OAuthCliError(
            f"OAuth whoami failed (HTTP {status})"
            + (f": {detail}" if detail else ""))
    data = _decode_json(raw, "OAuth whoami")
    if not isinstance(data, dict) or not isinstance(data.get("org_id"), str):
        raise OAuthCliError("OAuth whoami response carried no verified org_id")
    return data


def _revoke_one(base: str, token: str, token_type_hint: str) -> tuple[bool, str]:
    if not token:
        return True, ""
    try:
        status, raw = _request(
            "POST", base + "/oauth/revoke",
            form={"token": token, "token_type_hint": token_type_hint})
    except OAuthCliError as exc:
        return False, str(exc)
    if 200 <= status < 300:
        return True, ""
    detail = _error_detail(raw)
    return False, f"HTTP {status}" + (f": {detail}" if detail else "")


def _emit_payload(payload: dict[str, Any], json_mode: bool, lines: list[str]) -> None:
    if json_mode:
        # Payloads contain verified org/routing metadata only; tokens are never included.
        # codeql[py/clear-text-logging-sensitive-data]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            # Human output is built from verified metadata and never token values.
            # codeql[py/clear-text-logging-sensitive-data]
            print(line)


def _cmd_login(args) -> int:
    json_mode = bool(getattr(args, "json", False))
    raw_url = getattr(args, "url", None) or os.environ.get("TORTOISE_API_URL") or _DEFAULT_BASE_URL
    try:
        base = normalize_base_url(raw_url)
    except OAuthCliError as exc:
        _warn(f"Login failed: {exc}")
        return 2
    org_selector = (getattr(args, "org", None) or "").strip() or None
    timeout_s = float(getattr(args, "timeout", 300) or 300)
    scope = _DEFAULT_SCOPE
    metadata = discover_metadata(base)
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(32)

    try:
        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    except OSError as exc:
        _warn(f"Login failed: could not bind loopback callback listener: {type(exc).__name__}")
        return 1
    server.callback_result = None  # type: ignore[attr-defined]
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}{_DEFAULT_CALLBACK_PATH}"
    callback = None
    try:
        registration = _register_client(
            metadata["registration_endpoint"], redirect_uri, scope)
        client_id = registration["client_id"]
        resource = base + "/mcp"
        if org_selector:
            resource += "/organizations/" + _urlparse.quote(org_selector, safe="")
        auth_params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": scope,
            "resource": resource,
        }
        authorize_url = metadata["authorization_endpoint"] + "?" + _urlparse.urlencode(auth_params)
        if not getattr(args, "no_browser", False):
            def _open() -> None:
                with contextlib.suppress(Exception):
                    _open_browser(authorize_url)
            threading.Thread(target=_open, daemon=True).start()
        _warn("Open this URL in your browser to authorize Tortoise CLI:")
        _warn(f"  {authorize_url}")
        callback = _wait_for_callback(server, timeout_s)
    except OAuthCliError as exc:
        _warn(f"Login failed: {exc}")
        return 1
    finally:
        with contextlib.suppress(Exception):
            server.server_close()
    if callback is None:
        _warn(f"Login failed: no authorization callback received within {timeout_s:g}s.")
        return 1
    if callback.get("error"):
        detail = callback.get("error_description") or ""
        _warn(f"Login failed: authorization was refused ({_printable(callback['error'])}"
              + (f": {_printable(detail)}" if detail else "") + ").")
        return 1
    if not hmac.compare_digest(callback.get("state", ""), state):
        _warn("Login failed: authorization callback state did not match this login attempt.")
        return 1
    code = callback.get("code")
    if not code:
        _warn("Login failed: authorization callback carried no code.")
        return 1
    try:
        token_data = _exchange_code(
            metadata["token_endpoint"], client_id=client_id, code=code,
            verifier=verifier, redirect_uri=redirect_uri, resource=resource)
    except OAuthCliError as exc:
        _warn(f"Login failed: {exc}")
        return 1

    access_token = token_data["access_token"]
    refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")
    try:
        ttl = float(expires_in) if expires_in is not None else 3600.0
    except (TypeError, ValueError):
        ttl = 3600.0
    expires_at = time.time() + ttl
    org_id = token_data.get("org_id")
    org_name = token_data.get("org_name")
    if not isinstance(org_id, str) or not org_id:
        # Older server: verify through /oauth/whoami before storing anything.
        try:
            info = _whoami_request(base, access_token)
        except OAuthCliError as exc:
            _warn(f"Login failed: token response carried no org_id and "
                  f"verification failed: {exc}")
            return 1
        org_id = info["org_id"]
        org_name = info.get("org_name")
    try:
        credential_store.save_oauth_token(
            base, org_id, access_token,
            refresh_token if isinstance(refresh_token, str) else None,
            org_name=org_name if isinstance(org_name, str) else None,
            client_id=client_id,
            expires_at=expires_at,
            scope=token_data.get("scope") if isinstance(token_data.get("scope"), str) else scope,
        )
    except (credential_store.CredentialStoreError, ValueError) as exc:
        _warn(f"Login failed: could not store credential: {exc}")
        return 1
    payload = {
        "status": "logged_in",
        "org_id": org_id,
        "org_name": org_name,
        "api_url": base,
        "endpoint": base + "/mcp/",
        "credential_source": f"oauth:{org_id}",
        "expires_at": expires_at,
    }
    lines = [
        f"Logged in to {org_name or org_id} ({org_id}).",
        f"Endpoint: {base}/mcp/",
        f"Credential stored in the local OAuth store for org {org_id}.",
    ]
    _emit_payload(payload, json_mode, lines)
    return 0


def _logout_targets(args) -> list[tuple[str, str]]:
    org = (getattr(args, "org", None) or "").strip() or None
    url = getattr(args, "url", None)
    base = normalize_base_url(url) if url else None
    try:
        entries = credential_store.list_oauth_orgs(base) if base else credential_store.list_oauth_orgs()
    except Exception:
        entries = []
    if org:
        matching = [(item["api_url"], item["org_id"]) for item in entries
                    if item.get("org_id") == org]
        if matching:
            return matching
        return [(base or _DEFAULT_BASE_URL, org)]
    if entries:
        return [(item["api_url"], item["org_id"]) for item in entries]
    # Keychain records live in the index; if a legacy/older token is not indexed,
    # fall back to the current checkout's routing/trust org so bare logout can
    # still find and revoke it.
    org_hint = None
    with contextlib.suppress(Exception):
        routing = project_routing.load_project_routing()
        org_hint = routing.org if routing is not None else None
    if not org_hint:
        with contextlib.suppress(Exception):
            root = project_routing.canonical_project_root()
            org_hint = credential_store.trusted_org_for(root) if root else None
    if org_hint:
        fallback_base = base or _DEFAULT_BASE_URL
        return [(fallback_base, org_hint)]
    return []


def _cmd_logout(args) -> int:
    json_mode = bool(getattr(args, "json", False))
    try:
        targets = _logout_targets(args)
    except OAuthCliError as exc:
        _warn(f"Logout failed: {exc}")
        return 2
    backend = None
    with contextlib.suppress(Exception):
        backend = credential_store.detect_keychain_backend()
    store_unreadable = False
    with contextlib.suppress(Exception):
        store_unreadable = credential_store.oauth_plaintext_store_unreadable()
    if not targets:
        if backend is not None:
            # Keychain CLIs are not enumerable; never report a false "logged out"
            # when a live credential may still exist in the keychain.
            _warn("Logout could not enumerate keychain credentials. Run "
                  "`tortoise logout --org <org_id>` (add `--url` for a non-default "
                  "API URL).")
            return 1
        if store_unreadable:
            _warn("Logout failed: the OAuth store is unreadable or unsafe; stored "
                  "tokens could not be revoked. Fix or remove "
                  f"{credential_store.oauth_store_path()} after verifying its "
                  "contents.")
            return 1
        payload = {"status": "not_logged_in", "revoked": []}
        _emit_payload(payload, json_mode, ["No stored OAuth credentials to log out."])
        return 0
    revoked: list[dict[str, Any]] = []
    failures: list[str] = []
    for base, org_id in targets:
        try:
            record = credential_store.load_oauth_token(base, org_id)
        except Exception:
            record = None
        if not record:
            if store_unreadable:
                failures.append(
                    f"{org_id} at {base}: stored credential could not be read; "
                    "not logged out.")
                continue
            if backend is not None:
                probe = "error"
                with contextlib.suppress(Exception):
                    probe = credential_store.keychain_entry_status(
                        base, org_id, backend=backend)
                if probe == "absent":
                    # Confirmed absent without deleting any live entry; now safe
                    # to prune a stale index entry.
                    with contextlib.suppress(Exception):
                        credential_store.delete_oauth_token(
                            base, org_id, backend=backend)
                    still_indexed = False
                    with contextlib.suppress(Exception):
                        still_indexed = any(
                            item["api_url"] == base and item["org_id"] == org_id
                            for item in credential_store.list_oauth_orgs())
                    if still_indexed:
                        failures.append(
                            f"{org_id} at {base}: stale OAuth index entry could "
                            "not be cleared.")
                    continue
                failures.append(
                    f"{org_id} at {base}: stored credential could not be read; "
                    "not logged out.")
                continue
            continue
        access = record.get("access_token") or ""
        refresh = record.get("refresh_token") or ""
        ok_access, err_access = _revoke_one(base, access, "access_token")
        ok_refresh, err_refresh = _revoke_one(base, refresh, "refresh_token")
        if not (ok_access and ok_refresh):
            detail = "; ".join(part for part in (
                f"access: {err_access}" if err_access else "",
                f"refresh: {err_refresh}" if err_refresh else "",
            ) if part)
            failures.append(_redact(f"{org_id} at {base}: {detail}", access, refresh))
            continue
        try:
            deleted = credential_store.delete_oauth_token(base, org_id)
        except Exception:
            deleted = False
        if not deleted:
            failures.append(
                f"{org_id} at {base}: tokens revoked but the local credential "
                "could not be cleared.")
            continue
        revoked.append({"org_id": org_id, "api_url": base, "access": True, "refresh": bool(refresh)})
    if failures:
        _warn("Logout failed to revoke stored credentials: " + " | ".join(failures))
        return 1
    payload = {"status": "logged_out", "revoked": revoked}
    lines = [
        f"Logged out of {item['org_id']} ({item['api_url']}) — "
        f"revoked {'both access and refresh tokens' if item['refresh'] else 'access token'}."
        for item in revoked
    ] or ["No stored OAuth credentials found for the selected scope."]
    _emit_payload(payload, json_mode, lines)
    return 0


def _project_state(cwd: Path) -> dict[str, Any]:
    routing = project_routing.load_project_routing(cwd)
    root = project_routing.canonical_project_root(cwd)
    headers = project_routing.project_routing_headers(routing) if routing else {}
    trusted_org = None
    if root is not None:
        with contextlib.suppress(Exception):
            trusted_org = credential_store.trusted_org_for(root)
    trusted = None
    if routing is not None and routing.org and root is not None:
        with contextlib.suppress(Exception):
            trusted = credential_store.is_project_org_trusted(root, routing.org)
    return {
        "path": str(routing.path) if routing else None,
        "org": routing.org if routing else None,
        "write_graph": routing.write_graph if routing else None,
        "write_graph_present": bool(routing.write_graph_present) if routing else False,
        "read_only": bool(routing.read_only) if routing else False,
        "read_graphs": list(routing.read_graphs) if routing else [],
        "read_graphs_present": bool(routing.read_graphs_present) if routing else False,
        "headers": headers,
        "root": str(root) if root is not None else None,
        "trusted_org": trusted_org,
        "trusted": trusted,
    }


def _stored_org_name(org_id: str) -> str | None:
    """Look up the display name for EXACTLY ``org_id`` in trusted stores."""
    if not isinstance(org_id, str) or not org_id.strip():
        return None
    try:
        from tortoise import mcp_client
        paths = mcp_client.trusted_store_paths()
    except Exception:
        return None
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        stored_org = data.get("org_id")
        if isinstance(stored_org, str) and stored_org.strip() == org_id.strip():
            name = data.get("org_name")
            if isinstance(name, str) and name.strip():
                return name
    return None


def _error_code_from_raw(raw: bytes) -> str | None:
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("error_code"), str):
        return detail["error_code"]
    if isinstance(payload.get("error_code"), str):
        return payload["error_code"]
    return None


def _verify_credential(
    base: str, connection: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Verify the resolved credential against the endpoint; never returns a secret."""
    key = connection.key
    if not key:
        return None, "no credential resolved"
    if connection.credential_kind == "oauth" or key.startswith("oat_"):
        try:
            info = _whoami_request(base, key)
        except OAuthCliError as exc:
            return None, str(exc)
        info = dict(info)
        info["verified"] = True
        return info, None
    if key.startswith(("tt_", "tk_")):
        try:
            status, raw = _request(
                "GET", base + "/v1/team",
                headers={"Authorization": f"Bearer {key}"})
        except OAuthCliError as exc:
            return None, str(exc)
        if not (200 <= status < 300):
            # 403 GRAPH_SCOPED_TEAM_SURFACE is a deliberate scope refusal AFTER
            # successful authentication for graph-bound/asymmetric/project-narrowed
            # keys; it is not an invalid credential. It carries no org metadata,
            # so report verified only when the connection itself resolved a
            # trustworthy org (trusted routing/trust binding or store metadata).
            if status == 403 and _error_code_from_raw(raw) == "GRAPH_SCOPED_TEAM_SURFACE":
                org_id = connection.org_id
                if not isinstance(org_id, str) or not org_id.strip():
                    return None, (
                        "credential authenticated but graph-scoped; no organization "
                        "could be verified from .tortoise.json trust or the local "
                        "credential store. Set org in .tortoise.json and run "
                        "`tortoise trust`, or store org_id with the credential.")
                org_name = connection.org_name or _stored_org_name(org_id) or org_id
                return {
                    "org_id": org_id,
                    "org_name": org_name,
                    "scopes": None,
                    "expires_at": None,
                    "token_kind": "api_key",
                    "verified": True,
                    "scope_limited": True,
                }, None
            detail = _error_detail(raw)
            return None, f"team verification failed (HTTP {status})" + (f": {detail}" if detail else "")
        data = _decode_json(raw, "Team verification")
        if not isinstance(data, dict) or not data.get("org_id"):
            return None, "team verification response carried no org_id"
        org_id = str(data["org_id"])
        org_name = data.get("org_name")
        if not isinstance(org_name, str) or not org_name.strip():
            org_name = _stored_org_name(org_id) or org_id
        return {
            "org_id": org_id,
            "org_name": org_name,
            "scopes": data.get("scopes") if isinstance(data.get("scopes"), list) else None,
            "expires_at": None,
            "token_kind": "api_key",
            "verified": True,
        }, None
    return None, "credential format cannot be verified by this endpoint"


def _whoami_path_error(message: str, json_mode: bool) -> int:
    if json_mode:
        print(json.dumps({"endpoint": None, "credential": None, "org": None,
                          "routing": None, "error": message}, indent=2))
    else:
        print(f"whoami failed: {message}", file=sys.stderr)
    return 1


def _cmd_whoami(args) -> int:
    json_mode = bool(getattr(args, "json", False))
    old_cwd: Path | None = None
    old_cwd_text: str | None = None
    target_dir = getattr(args, "dir", None)
    try:
        cwd = (Path(target_dir).expanduser().resolve() if target_dir
               else Path.cwd())
        if not cwd.is_dir():
            raise OSError("directory does not exist")
    except (OSError, RuntimeError) as exc:
        return _whoami_path_error(
            f"cannot resolve the working directory: {type(exc).__name__}", json_mode)
    if target_dir:
        try:
            old_cwd = Path.cwd()
            old_cwd_text = str(old_cwd)
        except (OSError, RuntimeError):
            old_cwd = None
        try:
            os.chdir(cwd)
        except (OSError, RuntimeError) as exc:
            return _whoami_path_error(
                f"cannot enter {cwd}: {type(exc).__name__}", json_mode)
    try:
        from tortoise import mcp_client

        project = _project_state(cwd)
        connection = mcp_client.resolve_connection()
        base = connection.api_url or mcp_client._store_base(connection.url)
        credential = {
            "source": connection.source,
            "kind": connection.credential_kind,
            "org_id": connection.org_id,
            "api_url": base,
        }
        org_info: dict[str, Any] | None = None
        error: str | None = None
        if connection.denial:
            error = connection.denial
        else:
            try:
                org_info, error = _verify_credential(base, connection)
            except OAuthCliError as exc:
                error = str(exc)
        if error:
            error = _redact(error, connection.key)
        payload = {
            "endpoint": connection.url,
            "credential": credential,
            "org": org_info,
            "routing": project,
            "error": error,
        }
        if json_mode:
            _emit_payload(payload, True, [])
        else:
            print(f"Endpoint: {connection.url}")
            print(f"Credential source: {connection.source or 'none'}")
            if connection.credential_kind:
                print(f"Credential kind: {connection.credential_kind}")
            if org_info:
                print(f"Organization: {org_info.get('org_name')} ({org_info.get('org_id')}) [verified]")
                if org_info.get("scopes"):
                    print(f"Scopes: {' '.join(str(s) for s in org_info['scopes'])}")
                if org_info.get("expires_at"):
                    print(f"Expires at: {org_info['expires_at']}")
                if org_info.get("token_kind"):
                    print(f"Token kind: {org_info['token_kind']}")
            elif error:
                print(f"Organization: unverified ({error})")
            routing = project
            if routing.get("path"):
                print(f"Routing: {routing['path']} "
                      f"(org={routing.get('org')}, write_graph="
                      f"{routing.get('write_graph')!r}, read_only={routing.get('read_only')}, "
                      f"read_graphs={routing.get('read_graphs')})")
            else:
                print("Routing: no .tortoise.json found")
            print(f"Trust: root={routing.get('root')} trusted_org="
                  f"{routing.get('trusted_org')} match={routing.get('trusted')}")
            if error:
                print(f"Error: {error}", file=sys.stderr)
        return 0 if org_info and org_info.get("verified") else 1
    finally:
        if old_cwd_text is not None:
            with contextlib.suppress(OSError, RuntimeError):
                os.chdir(old_cwd_text)


def _cmd_trust(args) -> int:
    json_mode = bool(getattr(args, "json", False))
    try:
        target_dir = Path(getattr(args, "dir", None) or ".").expanduser()
        target_dir = target_dir.resolve(strict=False)
    except (OSError, RuntimeError, ValueError, TypeError):
        _warn("Trust failed: cannot resolve the target directory.")
        return 1
    org_id = (getattr(args, "org", None) or "").strip() or None
    routing = None
    try:
        routing = project_routing.load_project_routing(target_dir)
    except Exception:
        routing = None
    if not org_id and routing is not None:
        org_id = routing.org
    if not org_id:
        _warn("Trust failed: no organization resolved. Add \"org\" to .tortoise.json "
              "in this checkout or pass --org <org_id>.")
        return 2
    root = project_routing.canonical_project_root(target_dir)
    if root is None:
        _warn("Trust failed: cannot resolve the canonical checkout root.")
        return 1
    if not getattr(args, "yes", False):
        if sys.stdin is None or not sys.stdin.isatty():
            _warn("Trust refused: non-interactive input requires --yes to record "
                  "explicit checkout trust. Nothing was written.")
            return 2
        print(f"Trust checkout: {root}")
        print(f"Organization: {org_id}")
        try:
            answer = input("Trust this checkout for the organization above? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            _warn("Not trusted (aborted).")
            return 1
    try:
        credential_store.trust_project(root, org_id)
    except (credential_store.CredentialStoreError, ValueError) as exc:
        _warn(f"Trust failed: {exc}")
        return 1
    payload = {"status": "trusted", "root": str(root), "org_id": org_id}
    lines = [
        f"Trusted checkout: {root}",
        f"Organization: {org_id}",
    ]
    _emit_payload(payload, json_mode, lines)
    return 0
