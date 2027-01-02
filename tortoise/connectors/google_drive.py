"""Google Drive connector (#18051) — document & corporate-memory ingestion.

Production connector for a tenant's Google Drive documents. Raw documents stay
in Drive; Tortoise extracts claims/entities through the ONE document ingest door
(``TortoiseSDK._ingest_document_text``) and keeps a clickable Drive provenance
URL on every materialized ``:Source``.

DESIGN DECISIONS (the issue's four open questions, settled here)
----------------------------------------------------------------
1. **OAuth scope — ``drive.readonly`` (read-only, no write scope).** The
   connector reads user-selected folders/files and the Changes feed; it never
   writes to Drive. ``drive.file`` is narrower but only sees files the app
   created or the user hand-picked through Google Picker, which cannot express
   "sync this folder" without a Picker UI. ``drive.readonly`` is a Google
   *restricted* scope: a hosted multi-tenant OAuth app must pass Google's
   verification/security assessment; BYO/self-hosted deployments can use their
   own OAuth client immediately. The credentials live in the existing encrypted
   ``connectors.credential_enc`` column (never config/graph/logs).
2. **Incremental sync — Drive Changes API.** The first sync captures
   ``changes.getStartPageToken`` BEFORE listing the configured scope, backfills
   the scope, then stores that token as the checkpoint. Later syncs read
   ``changes.list`` (``includeRemoved=true``): modified files are re-ingested,
   removed/trashed files retire their old claims, and the cursor only advances
   to ``nextPageToken`` / ``newStartPageToken`` after admission succeeded.
   Scheduled polling is the source of truth; a webhook push channel is an
   optional future nudge (this adapter has no webhook arm).
3. **Formats and bounds.** Google Docs export as ``text/markdown``, Sheets as
   ``text/csv``, Slides as ``text/plain``; native Markdown/plain text/HTML/PDF/
   DOCX bytes go through ``doc_parser``'s content-sniffing parser (named
   refusals such as ``scanned_pdf_no_text`` are skipped honestly, never filed as
   an empty document). Every sync is bounded by ``max_files_per_sync`` (1..100),
   ``max_file_bytes`` (≤ the 10 MB ingest binary cap) and ``max_text_bytes``
   (≤ the 100 KB synchronous ingest cap). Oversized/unsupported files are
   skipped and counted; an extraction failure leaves the cursor unadvanced so
   the job retries instead of silently dropping a prefix.
4. **Agent-first setup surface.** OAuth is initiated by the existing agent-first
   ``configure_workspace_source`` tool / ``POST /v1/connectors/google_drive/auth``
   and completed by ``GET /v1/connectors/google_drive/callback``. Credentials
   never pass through the model; the callback stores the encrypted credential on
   the org's ``google_drive`` connector row (rotating in place, preserving the
   tenant's scope config).

PROVENANCE & SUPERSESSION
-------------------------
Each document's ``:Source`` URL is the canonical clickable Drive URL
(``docs.google.com/document/d/<id>/edit`` / ``.../spreadsheets/d/<id>/edit`` /
``.../presentation/d/<id>/edit`` / ``drive.google.com/file/d/<id>/view``), its
``contentHash`` is the document revision, and ``sourceDate`` is the file's
modified date. On a content change the shared ``_ingest_document_text`` path
bumps the Source version and re-extracts; this connector then retires (retracts
with a window end) the previous version's live claims that are no longer in the
new extraction, so an update supersedes stale claims instead of leaving both
versions live. Unchanged re-syncs hit the contentHash idempotency check (zero
new points / zero model calls). A removed/trashed file retires its live claims;
a later restoration therefore needs a clean re-ingest (documented residual).
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from tortoise.connectors.sync_worker import (
    AdmissionReport,
    ConnectorSyncItem,
    SyncBatch,
    SyncPermanentError,
    SyncRetryableError,
)
from tortoise.document_ingest import DocumentIngestError, parse_document_payload
from tortoise.quota import MAX_INGEST_TEXT_BYTES

logger = logging.getLogger(__name__)

SOURCE_TYPE = "google_drive"
SOURCE_KIND = "google_drive_document"

#: Minimal read-only Drive scope (see module docstring decision 1).
DEFAULT_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"

GOOGLE_DOCS_MIME = "application/vnd.google-apps.document"
GOOGLE_SHEETS_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
GOOGLE_FOLDER_MIME = "application/vnd.google-apps.folder"

DEFAULT_MAX_FILES_PER_SYNC = 25
MAX_FILES_PER_SYNC_LIMIT = 100
DEFAULT_MAX_FILE_BYTES = 10_000_000
MAX_FILE_BYTES_LIMIT = 10_000_000
DEFAULT_MAX_TEXT_BYTES = MAX_INGEST_TEXT_BYTES
_MAX_PAGE_BYTES = 10_000_000
_MAX_FOLDER_DEPTH = 32
_MAX_FOLDERS_TRACKED = 2000

_EXPORT_MIME = {
    GOOGLE_DOCS_MIME: "text/markdown",
    GOOGLE_SHEETS_MIME: "text/csv",
    GOOGLE_SLIDES_MIME: "text/plain",
}
#: Native file MIME types the shared document parser can read.
SUPPORTED_NATIVE_MIMES = frozenset({
    "text/markdown",
    "text/plain",
    "text/html",
    "text/csv",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
})
_FILE_FIELDS = (
    "id,name,mimeType,modifiedTime,md5Checksum,size,version,trashed,"
    "parents,webViewLink"
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
_ALL_FOLDERS_SENTINEL = "__google_drive_all_files__"


class GoogleDriveError(Exception):
    """Base error for Google Drive connector failures."""


class GoogleDriveAuthError(GoogleDriveError):
    """Credential/refresh failure. ``reason`` is a bounded snake_case code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GoogleDriveAuthTransientError(GoogleDriveError):
    """Transient credential-endpoint failure (5xx/429/network/truncated reply).

    Distinct from ``GoogleDriveAuthError`` (config/permanent refusal): the sync
    worker retries this with backoff instead of dead-lettering the connector.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GoogleDriveTransportError(GoogleDriveError):
    """Network/transport failure talking to Google."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None


Transport = Callable[
    [str, str, dict[str, str], bytes | None, float, int | None], HttpResponse
]


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    max_bytes: int | None = None,
) -> HttpResponse:
    """Stdlib HTTP transport (zero third-party deps)."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1) if max_bytes is not None else resp.read()
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(int(resp.status), hdrs, raw)
    except urllib.error.HTTPError as exc:
        try:
            raw = (exc.read(max_bytes + 1) if max_bytes is not None
                   else exc.read())
        except Exception:
            raw = b""
        hdrs = ({k.lower(): v for k, v in exc.headers.items()}
                if exc.headers else {})
        return HttpResponse(int(exc.code), hdrs, raw)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise GoogleDriveTransportError(
            f"google_drive_transport_error: {type(exc).__name__}") from None


# ── canonical Drive URLs / metadata ─────────────────────────────────────────


def drive_file_url(file_id: str, mime_type: str | None = None) -> str:
    """Canonical clickable URL for a Drive file (stable across re-syncs)."""
    fid = urllib.parse.quote(str(file_id), safe="")
    if mime_type == GOOGLE_DOCS_MIME:
        return f"https://docs.google.com/document/d/{fid}/edit"
    if mime_type == GOOGLE_SHEETS_MIME:
        return f"https://docs.google.com/spreadsheets/d/{fid}/edit"
    if mime_type == GOOGLE_SLIDES_MIME:
        return f"https://docs.google.com/presentation/d/{fid}/edit"
    return f"https://drive.google.com/file/d/{fid}/view"


def drive_file_url_candidates(file_id: str) -> list[str]:
    """Every canonical URL a file id may have materialized under.

    A ``removed`` change can omit the file's MIME type, so cleanup matches the
    Source by any of its canonical spellings rather than guessing one.
    """
    return [
        drive_file_url(file_id, GOOGLE_DOCS_MIME),
        drive_file_url(file_id, GOOGLE_SHEETS_MIME),
        drive_file_url(file_id, GOOGLE_SLIDES_MIME),
        drive_file_url(file_id),
    ]


def coordinate_for_file(file_id: str) -> str:
    """Stable external coordinate for one Drive file."""
    return f"{SOURCE_TYPE}:file:{file_id}"


#: Opaque Drive pagination/id strings are stored base64-encoded in the cursor
#: with a letter prefix. Two consumers require this: the worker's cursor PII
#: gate treats a pure-digit string >=10 chars as a phone number (Drive
#: ``startPageToken`` values are decimal strings), and the erasure tombstone
#: cursor check matches raw coordinates — neither may see the raw token.
_CURSOR_TOKEN_PREFIX = "gdr_"
_CURSOR_TOKEN_FIELDS = (
    "start_token", "page_token", "active_folder_page_token",
    "active_folder_id",
)
_CURSOR_TOKEN_LIST_FIELDS = (
    "pending_file_ids", "pending_folders", "visited_folders",
)


def encode_drive_cursor(cursor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Encode opaque Drive tokens/ids before the cursor leaves the adapter."""
    if not cursor:
        return {}
    out = dict(cursor)

    def _enc(value: Any) -> Any:
        if value is None or value == "":
            return value
        raw = str(value).encode("utf-8")
        packed = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"{_CURSOR_TOKEN_PREFIX}{packed}"

    for key in _CURSOR_TOKEN_FIELDS:
        if out.get(key):
            out[key] = _enc(out[key])
    for key in _CURSOR_TOKEN_LIST_FIELDS:
        if isinstance(out.get(key), list):
            out[key] = [_enc(v) for v in out[key]]
    return out


def decode_drive_cursor(cursor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Decode the cursor restored from the connector row (fail-closed)."""
    if not cursor:
        return {}
    out = dict(cursor)

    def _dec(value: Any) -> Any:
        if value is None or value == "":
            return value
        if not isinstance(value, str) or not value.startswith(_CURSOR_TOKEN_PREFIX):
            raise SyncPermanentError("google_drive_invalid_cursor")
        packed = value[len(_CURSOR_TOKEN_PREFIX):]
        pad = "=" * (-len(packed) % 4)
        try:
            return base64.urlsafe_b64decode(packed + pad).decode("utf-8")
        except Exception:
            raise SyncPermanentError("google_drive_invalid_cursor") from None

    for key in _CURSOR_TOKEN_FIELDS:
        if out.get(key):
            out[key] = _dec(out[key])
    for key in _CURSOR_TOKEN_LIST_FIELDS:
        if isinstance(out.get(key), list):
            out[key] = [_dec(v) for v in out[key]]
    return out


def export_mime_for(mime_type: str | None) -> str | None:
    return _EXPORT_MIME.get(str(mime_type or ""))


# ── OAuth credentials / token refresh ───────────────────────────────────────


def credential_from_json(raw: str | None) -> dict[str, Any]:
    """Parse the stored connector credential JSON (fail-closed)."""
    if not raw or not str(raw).strip():
        raise GoogleDriveAuthError("google_drive_missing_credential")
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        raise GoogleDriveAuthError("google_drive_invalid_credential") from None
    if not isinstance(parsed, dict):
        raise GoogleDriveAuthError("google_drive_invalid_credential")
    return dict(parsed)


def credential_expires_at(credential: Mapping[str, Any]) -> float | None:
    raw = credential.get("expires_at")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value == value else None


def credential_expired(
    credential: Mapping[str, Any], *, now: float | None = None, skew_s: float = 60.0,
) -> bool:
    expires = credential_expires_at(credential)
    if expires is None:
        return False
    current = time.time() if now is None else now
    return expires <= current + skew_s


def refresh_google_access_token(
    credential: Mapping[str, Any],
    *,
    transport: Transport | None = None,
    clock: Callable[[], float] | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> dict[str, Any]:
    """Refresh an expired access token using the stored refresh token.

    Returns a NEW credential dict (never mutates the input). Raises
    ``GoogleDriveAuthError`` with a bounded reason on refusal; raw provider
    text is never embedded in the error.
    """
    refresh_token = str(credential.get("refresh_token") or "").strip()
    if not refresh_token:
        raise GoogleDriveAuthError("google_drive_missing_refresh_token")
    cid = (client_id or os.environ.get("GOOGLE_DRIVE_CLIENT_ID") or "").strip()
    csec = (client_secret or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET") or "").strip()
    if not cid or not csec:
        raise GoogleDriveAuthError("google_drive_oauth_not_configured")
    form = urllib.parse.urlencode({
        "client_id": cid,
        "client_secret": csec,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    try:
        resp = (transport or default_transport)(
            "POST", GOOGLE_TOKEN_URL,
            {"Content-Type": "application/x-www-form-urlencoded",
             "Accept": "application/json"},
            form, 15.0, 1_000_000,
        )
    except GoogleDriveTransportError as exc:
        raise GoogleDriveAuthTransientError(
            "google_drive_token_endpoint_unreachable") from exc
    data = resp.json()
    if resp.status in (429, 500, 502, 503, 504):
        raise GoogleDriveAuthTransientError(
            "google_drive_token_endpoint_unavailable")
    if resp.status == 200 and not isinstance(data, dict):
        raise GoogleDriveAuthTransientError("google_drive_token_response_invalid")
    if resp.status != 200 or not isinstance(data, dict):
        reason = ""
        if isinstance(data, dict):
            reason = str(data.get("error") or "")
        if reason == "invalid_grant":
            raise GoogleDriveAuthError("google_drive_refresh_token_invalid")
        raise GoogleDriveAuthError("google_drive_refresh_failed")
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        # A 200 whose body is unparseable/missing the token is a truncated or
        # bad-gateway reply, not proof the grant was revoked: retry it.
        raise GoogleDriveAuthTransientError("google_drive_token_response_invalid")
    try:
        expires_in = int(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    if expires_in <= 0:
        expires_in = 3600
    now = float(clock()) if callable(clock) else time.time()
    updated = dict(credential)
    updated["access_token"] = access_token.strip()
    updated["token_type"] = str(data.get("token_type") or "Bearer")
    updated["expires_at"] = now + expires_in
    if isinstance(data.get("refresh_token"), str) and data["refresh_token"].strip():
        updated["refresh_token"] = data["refresh_token"].strip()
    if isinstance(data.get("scope"), str) and data["scope"].strip():
        updated["scope"] = data["scope"].strip()
    return updated


def build_google_drive_authorize_url(
    *, state: str, client_id: str, redirect_uri: str,
    scope: str = DEFAULT_SCOPE,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


# ── scope/config validation ─────────────────────────────────────────────────


@dataclass(frozen=True)
class GoogleDriveScope:
    folder_ids: tuple[str, ...]
    file_ids: tuple[str, ...]
    exclude_file_ids: frozenset[str]
    all_files: bool
    include_shared_drives: bool
    max_files_per_sync: int
    max_file_bytes: int
    max_text_bytes: int


def _id_list(config: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = config.get(key)
    if raw is None or raw == "":
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"google_drive {key} must be a list of Drive ids")
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not _SAFE_ID_RE.match(entry.strip()):
            raise ValueError(
                f"google_drive {key} contains an invalid Drive id")
        clean = entry.strip()
        if clean not in out:
            out.append(clean)
    return tuple(out)


def _int_setting(
    config: Mapping[str, Any], key: str, default: int, *, low: int, high: int,
) -> int:
    raw = config.get(key)
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError(f"google_drive {key} must be an integer")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"google_drive {key} must be an integer") from None
    if value < low or value > high:
        raise ValueError(
            f"google_drive {key} must be between {low} and {high}")
    return value


def _bool_setting(config: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = config.get(key)
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise ValueError(f"google_drive {key} must be a boolean")
    return raw


def normalize_google_drive_scope(
    config: Mapping[str, Any] | None,
) -> GoogleDriveScope:
    cfg = dict(config or {})
    folder_ids = _id_list(cfg, "folder_ids")
    file_ids = _id_list(cfg, "file_ids")
    exclude_ids = frozenset(_id_list(cfg, "exclude_file_ids"))
    all_files = _bool_setting(cfg, "all_files", False)
    if not all_files and not folder_ids and not file_ids:
        raise ValueError(
            "google_drive scope requires folder_ids, file_ids or all_files=true")
    return GoogleDriveScope(
        folder_ids=folder_ids,
        file_ids=file_ids,
        exclude_file_ids=exclude_ids,
        all_files=all_files,
        include_shared_drives=_bool_setting(
            cfg, "include_shared_drives", False),
        max_files_per_sync=_int_setting(
            cfg, "max_files_per_sync", DEFAULT_MAX_FILES_PER_SYNC,
            low=1, high=MAX_FILES_PER_SYNC_LIMIT),
        max_file_bytes=_int_setting(
            cfg, "max_file_bytes", DEFAULT_MAX_FILE_BYTES,
            low=1_024, high=MAX_FILE_BYTES_LIMIT),
        max_text_bytes=_int_setting(
            cfg, "max_text_bytes", DEFAULT_MAX_TEXT_BYTES,
            low=1_000, high=MAX_INGEST_TEXT_BYTES),
    )


# ── API client over the injected transport ──────────────────────────────────


class _DriveApi:
    """Small authenticated Drive v3 client with one 401-refresh retry."""

    def __init__(
        self,
        credential: dict[str, Any],
        *,
        transport: Transport,
        clock: Callable[[], float],
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self.credential = credential
        self._transport = transport
        self._clock = clock
        self._client_id = client_id
        self._client_secret = client_secret
        self.refreshed_credential: str | None = None

    def _refresh(self) -> None:
        self.credential = refresh_google_access_token(
            self.credential, transport=self._transport, clock=self._clock,
            client_id=self._client_id, client_secret=self._client_secret)
        self.refreshed_credential = json.dumps(self.credential)

    def _headers(self) -> dict[str, str]:
        token = str(self.credential.get("access_token") or "").strip()
        if not token or credential_expired(self.credential, now=self._clock()):
            self._refresh()
            token = str(self.credential.get("access_token") or "").strip()
        return {"Authorization": f"Bearer {token}",
                "Accept": "application/json"}

    def get(
        self, path: str, params: Mapping[str, Any] | None = None, *,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        url = f"{GOOGLE_DRIVE_API_BASE}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != ""}
            url += "?" + urllib.parse.urlencode(clean)
        resp = self._transport(
            "GET", url, self._headers(), None, 30.0, max_bytes)
        if resp.status == 401:
            self._refresh()
            resp = self._transport(
                "GET", url, self._headers(), None, 30.0, max_bytes)
        if resp.status == 401:
            raise GoogleDriveAuthError("google_drive_auth_revoked")
        return resp

    def get_json(
        self, path: str, params: Mapping[str, Any] | None = None,
        *, context: str = "google_drive_api",
    ) -> dict[str, Any]:
        resp = self.get(path, params, max_bytes=_MAX_PAGE_BYTES)
        if resp.status == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
            raise SyncRetryableError(f"{context}_invalid_response")
        _raise_api_error(resp, context=context)
        raise AssertionError("unreachable")  # pragma: no cover


def _is_rate_limit_403(resp: HttpResponse) -> bool:
    if resp.status != 403:
        return False
    body_lower = resp.body[:4096].decode("utf-8", errors="ignore").lower()
    return ("ratelimitexceeded" in body_lower
            or "userratelimitexceeded" in body_lower
            or "dailylimitexceeded" in body_lower
            or "quotaexceeded" in body_lower
            or "limitexceeded" in body_lower)


def _raise_api_error(resp: HttpResponse, *, context: str) -> None:
    """Translate a non-200 Drive API response into a bounded sync error."""
    if resp.status == 401:
        raise GoogleDriveAuthError("google_drive_auth_revoked")
    if resp.status in (429, 500, 502, 503, 504):
        raise SyncRetryableError(f"{context}_unavailable")
    if _is_rate_limit_403(resp):
        raise SyncRetryableError(f"{context}_rate_limited")
    if 400 <= resp.status < 500:
        raise SyncPermanentError(f"{context}_refused_{resp.status}")
    raise SyncRetryableError(f"{context}_unavailable")


# ── connector adapter ───────────────────────────────────────────────────────


class GoogleDriveConnector:
    """Cursor-based Google Drive sync adapter (``ConnectorSyncAdapter``)."""

    provider = SOURCE_TYPE

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        api=None,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self.config = dict(config or {})
        self.api = api
        self._transport = transport or default_transport
        self._clock = clock or time.time
        self._client_id = client_id
        self._client_secret = client_secret

    # — public adapter entry —

    def poll(
        self,
        *,
        connector: Mapping[str, Any],
        cursor: Mapping[str, Any] | None,
        credential: str | None,
    ) -> SyncBatch:
        cfg = connector.get("config") if isinstance(connector, Mapping) else None
        config = cfg if isinstance(cfg, Mapping) else self.config
        try:
            scope = normalize_google_drive_scope(config)
        except ValueError as exc:
            message = str(exc)
            if "scope requires" in message:
                raise SyncPermanentError("google_drive_scope_not_configured") from None
            raise SyncPermanentError("google_drive_scope_invalid") from None
        try:
            cred = credential_from_json(credential)
        except GoogleDriveAuthError as exc:
            raise SyncPermanentError(exc.reason) from None
        decoded_cursor = decode_drive_cursor(cursor)
        try:
            drive = _DriveApi(
                cred, transport=self._transport, clock=self._clock,
                client_id=self._client_id or os.environ.get("GOOGLE_DRIVE_CLIENT_ID"),
                client_secret=(self._client_secret
                               or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET")),
            )
            return self._poll_with_api(scope, drive, decoded_cursor)
        except GoogleDriveAuthTransientError as exc:
            raise SyncRetryableError(exc.reason) from None
        except GoogleDriveAuthError as exc:
            raise SyncPermanentError(exc.reason) from None
        except GoogleDriveTransportError as exc:
            raise SyncRetryableError(str(exc)) from None

    def live_scope_file_ids(
        self,
        *,
        connector: Mapping[str, Any],
        credential: str | None,
        file_ids: Iterable[str],
    ) -> set[str]:
        """Return the subset of ``file_ids`` currently live in this scope.

        Used by admission when retiring a removed folder: a claim whose file
        moved elsewhere in scope (or whose old parent merely changed) must not
        be retired from a stale stamped folder chain.
        """
        cfg = connector.get("config") if isinstance(connector, Mapping) else None
        config = cfg if isinstance(cfg, Mapping) else self.config
        try:
            scope = normalize_google_drive_scope(config)
        except ValueError as exc:
            raise SyncPermanentError("google_drive_scope_invalid") from exc
        try:
            cred = credential_from_json(credential)
        except GoogleDriveAuthError as exc:
            raise SyncPermanentError(exc.reason) from None
        try:
            drive = _DriveApi(
                cred, transport=self._transport, clock=self._clock,
                client_id=(self._client_id
                           or os.environ.get("GOOGLE_DRIVE_CLIENT_ID")),
                client_secret=(self._client_secret
                               or os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET")),
            )
            cache: dict[str, dict[str, Any] | None] = {}
            live: set[str] = set()
            for fid in file_ids:
                if not isinstance(fid, str) or not _SAFE_ID_RE.match(fid):
                    continue
                if fid in scope.exclude_file_ids:
                    continue
                meta = self._fetch_file_meta(drive, scope, fid, cache)
                if not isinstance(meta, dict) or meta.get("trashed") is True:
                    continue
                if self._file_in_scope(scope, drive, meta, cache):
                    live.add(fid)
            return live
        except GoogleDriveAuthTransientError as exc:
            raise SyncRetryableError(exc.reason) from None
        except GoogleDriveAuthError as exc:
            raise SyncPermanentError(exc.reason) from None
        except GoogleDriveTransportError as exc:
            raise SyncRetryableError(str(exc)) from None

    # — internals —

    def _poll_with_api(
        self, scope: GoogleDriveScope, drive: _DriveApi, cursor: dict[str, Any],
    ) -> SyncBatch:
        metrics: dict[str, int] = {
            "files_seen": 0,
            "files_ingestible": 0,
            "skipped_unsupported": 0,
            "skipped_oversized": 0,
            "skipped_excluded": 0,
            "skipped_parse_refused": 0,
            "skipped_permission_denied": 0,
            "skipped_out_of_scope": 0,
            "skipped_missing": 0,
            "removed_seen": 0,
            "removed_folders_seen": 0,
        }
        items: list[ConnectorSyncItem] = []
        if not cursor.get("stage"):
            start = self._start_page_token(drive, scope)
            cursor = self._initial_listing_cursor(scope, start)
        if cursor["stage"] == "listing":
            next_cursor = self._poll_listing(scope, drive, cursor, items, metrics)
        elif cursor["stage"] == "changes":
            next_cursor = self._poll_changes(scope, drive, cursor, items, metrics)
        else:
            raise SyncPermanentError("google_drive_invalid_cursor")
        scope_sweep = bool(metrics.pop("scope_sweep", 0))
        return SyncBatch(
            items=tuple(items),
            next_cursor=encode_drive_cursor(next_cursor),
            metrics=metrics,
            refreshed_credential=drive.refreshed_credential,
            scope_sweep=scope_sweep,
        )

    def _initial_listing_cursor(
        self, scope: GoogleDriveScope, start_token: str,
    ) -> dict[str, Any]:
        return {
            "stage": "listing",
            "start_token": start_token,
            "pending_file_ids": list(scope.file_ids),
            "pending_folders": (
                [_ALL_FOLDERS_SENTINEL] if scope.all_files
                else list(scope.folder_ids)),
            "active_folder_id": None,
            "active_folder_page_token": None,
            "visited_folders": [],
            "sweep_on_complete": True,
        }

    def _shared_params(self, scope: GoogleDriveScope) -> dict[str, Any]:
        if scope.include_shared_drives:
            return {"supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true"}
        return {}

    def _start_page_token(
        self, drive: _DriveApi, scope: GoogleDriveScope,
    ) -> str:
        data = drive.get_json(
            "/changes/startPageToken",
            self._shared_params(scope), context="google_drive_changes_token")
        token = data.get("startPageToken")
        if not isinstance(token, str) or not token.strip():
            raise SyncRetryableError("google_drive_changes_token_missing")
        return token

    # ─ listing / backfill ─

    def _poll_listing(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        cursor: dict[str, Any],
        items: list[ConnectorSyncItem],
        metrics: dict[str, int],
    ) -> dict[str, Any]:
        budget = scope.max_files_per_sync
        pending_files = list(cursor.get("pending_file_ids") or [])
        pending_folders = list(cursor.get("pending_folders") or [])
        active_folder = cursor.get("active_folder_id")
        active_token = cursor.get("active_folder_page_token")
        visited = list(cursor.get("visited_folders") or [])
        file_cache: dict[str, dict[str, Any] | None] = {}

        while budget > 0 and pending_files:
            fid = pending_files.pop(0)
            budget -= 1
            metrics["files_seen"] += 1
            meta = self._fetch_file_meta(drive, scope, fid, file_cache)
            if (isinstance(meta, dict)
                    and str(meta.get("mimeType") or "") != GOOGLE_FOLDER_MIME
                    and meta.get("trashed") is not True
                    and not self._file_in_scope(
                        scope, drive, meta, file_cache)):
                metrics["skipped_out_of_scope"] += 1
                items.append(self._deletion_item(
                    fid, str(meta.get("mimeType") or ""),
                    str(meta.get("modifiedTime") or ""),
                    out_of_scope=True))
                continue
            if self._handle_file_meta(
                scope, drive, meta, items, metrics, file_cache,
            ):
                metrics["files_ingestible"] += 1

        while budget > 0:
            if active_folder is None:
                if not pending_folders:
                    break
                active_folder = pending_folders.pop(0)
                active_token = None
                if active_folder not in visited:
                    visited.append(active_folder)
            page_size = max(1, min(budget, 100))
            if active_folder == _ALL_FOLDERS_SENTINEL:
                q = "trashed = false"
            else:
                q = f"'{active_folder}' in parents and trashed = false"
            params: dict[str, Any] = {
                "q": q,
                "pageSize": page_size,
                "fields": f"nextPageToken,files({_FILE_FIELDS})",
                "pageToken": active_token,
                **self._shared_params(scope),
            }
            data = drive.get_json(
                "/files", params, context="google_drive_files_list")
            entries = data.get("files") or []
            if not isinstance(entries, list):
                raise SyncRetryableError("google_drive_files_list_invalid_response")
            for meta in entries:
                if not isinstance(meta, dict):
                    continue
                budget -= 1
                metrics["files_seen"] += 1
                mime = str(meta.get("mimeType") or "")
                if mime == GOOGLE_FOLDER_MIME:
                    child_id = str(meta.get("id") or "")
                    if (active_folder != _ALL_FOLDERS_SENTINEL
                            and child_id and _SAFE_ID_RE.match(child_id)
                            and child_id not in visited):
                        if len(visited) >= _MAX_FOLDERS_TRACKED:
                            metrics["folder_limit_exceeded"] = 1
                            raise SyncPermanentError(
                                "google_drive_folder_limit_exceeded")
                        visited.append(child_id)
                        pending_folders.append(child_id)
                    if budget <= 0:
                        break
                    continue
                if not self._file_in_scope(scope, drive, meta, file_cache):
                    metrics["skipped_out_of_scope"] += 1
                    items.append(self._deletion_item(
                        str(meta.get("id") or ""), mime,
                        str(meta.get("modifiedTime") or ""),
                        out_of_scope=True))
                    if budget <= 0:
                        break
                    continue
                if self._handle_file_meta(
                    scope, drive, meta, items, metrics, file_cache,
                ):
                    metrics["files_ingestible"] += 1
                if budget <= 0:
                    break
            next_page = data.get("nextPageToken")
            if isinstance(next_page, str) and next_page.strip():
                active_token = next_page
                break
            active_folder = None
            active_token = None
            if budget <= 0:
                break

        listing_done = not (
            pending_files or pending_folders or active_folder is not None
        )
        if listing_done:
            metrics["listing_completed"] = 1
            if cursor.get("sweep_on_complete"):
                metrics["scope_sweep"] = 1
            return {"stage": "changes", "page_token": cursor["start_token"]}
        return {
            "stage": "listing",
            "start_token": cursor["start_token"],
            "pending_file_ids": pending_files,
            "pending_folders": pending_folders,
            "active_folder_id": active_folder,
            "active_folder_page_token": active_token,
            "visited_folders": visited,
            "sweep_on_complete": bool(cursor.get("sweep_on_complete")),
        }

    # ─ incremental changes ─

    def _poll_changes(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        cursor: dict[str, Any],
        items: list[ConnectorSyncItem],
        metrics: dict[str, int],
    ) -> dict[str, Any]:
        page_token = cursor.get("page_token")
        if not isinstance(page_token, str) or not page_token.strip():
            raise SyncPermanentError("google_drive_invalid_cursor")
        params = {
            "pageToken": page_token,
            "pageSize": min(scope.max_files_per_sync, 100),
            "includeRemoved": "true",
            "fields": (
                "nextPageToken,newStartPageToken,"
                f"changes(changeType,fileId,removed,time,file({_FILE_FIELDS}))"
            ),
            **self._shared_params(scope),
        }
        resp = drive.get("/changes", params, max_bytes=_MAX_PAGE_BYTES)
        if resp.status == 410:
            # An expired/unknown page token: restart from a fresh listing
            # cursor instead of dead-lettering the connector for good.
            metrics["changes_token_expired"] = 1
            start = self._start_page_token(drive, scope)
            return self._initial_listing_cursor(scope, start)
        if resp.status != 200:
            _raise_api_error(resp, context="google_drive_changes_list")
        data = resp.json()
        if not isinstance(data, dict):
            raise SyncRetryableError("google_drive_changes_list_invalid_response")
        changes = data.get("changes") or []
        if not isinstance(changes, list):
            raise SyncRetryableError("google_drive_changes_list_invalid_response")
        file_cache: dict[str, dict[str, Any] | None] = {}
        rescan = False
        for change in changes:
            if not isinstance(change, dict):
                continue
            if str(change.get("changeType") or "file") != "file":
                continue
            file_meta = change.get("file")
            file_meta = file_meta if isinstance(file_meta, dict) else {}
            file_id = str(change.get("fileId") or file_meta.get("id") or "")
            if not file_id or not _SAFE_ID_RE.match(file_id):
                continue
            mime = str(file_meta.get("mimeType") or "")
            removed = bool(change.get("removed")) or (
                file_meta.get("trashed") is True)
            when = str(change.get("time") or file_meta.get("modifiedTime") or "")
            if file_id in scope.exclude_file_ids:
                metrics["skipped_excluded"] += 1
                items.append(self._deletion_item(
                    file_id, mime, when, out_of_scope=True))
                continue
            if mime == GOOGLE_FOLDER_MIME:
                if not scope.all_files and not scope.folder_ids:
                    # file_ids-only scope: a folder change cannot move a
                    # scoped file out of scope (scope is by explicit id).
                    continue
                if removed:
                    # A trashed/removed scoped folder retires every claim
                    # whose file's recorded folder chain includes it.
                    metrics["removed_folders_seen"] += 1
                    items.append(self._deletion_item(
                        file_id, mime, when, deleted_folder=True))
                elif scope.all_files:
                    # Drive-wide scope: metadata/move changes on folders do
                    # not change which files are in scope.
                    continue
                elif file_id in scope.folder_ids:
                    # A configured scope ROOT changed (rename or move). Rescan
                    # so descendants restamp their ancestor chain; otherwise
                    # an old parent later trashed could retire live documents
                    # that no longer live under it.
                    metrics["folder_rescan_scheduled"] = 1
                    rescan = True
                    continue
                else:
                    if not file_meta:
                        file_meta = self._fetch_file_meta(
                            drive, scope, file_id, file_cache) or {}
                    in_scope = bool(
                        file_meta and self._file_in_scope(
                            scope, drive, file_meta, file_cache))
                    if file_meta and not in_scope:
                        if self._is_above_scope_root(
                                drive, scope, file_id, file_cache):
                            # Metadata/move on an ancestor ABOVE a configured
                            # scope root: restamp descendant chains on a
                            # rescan (a stale ancestor id would miss a later
                            # removal of the new ancestor), but never retire
                            # from a rename.
                            metrics["folder_rescan_scheduled"] = 1
                            rescan = True
                            continue
                        # A subfolder moved out of the configured scope:
                        # retire every claim whose recorded chain includes it.
                        metrics["removed_folders_seen"] += 1
                        items.append(self._deletion_item(
                            file_id, mime, when, deleted_folder=True))
                    elif file_meta:
                        # A folder moved INTO scope: schedule a fresh listing
                        # after this changes page (children may carry no change).
                        metrics["folder_rescan_scheduled"] = 1
                        rescan = True
                continue
            if removed:
                metrics["removed_seen"] += 1
                items.append(self._deletion_item(file_id, mime, when))
                continue
            if not file_meta:
                file_meta = self._fetch_file_meta(
                    drive, scope, file_id, file_cache) or {}
            if not file_meta or file_meta.get("trashed") is True:
                metrics["skipped_missing"] += 1
                continue
            if not self._file_in_scope(scope, drive, file_meta, file_cache):
                # The file moved out of the configured scope (or the folder
                # it now lives in is not scoped): retire any claims previously
                # extracted from it. No-op when the file was never ingested.
                metrics["skipped_out_of_scope"] += 1
                items.append(self._deletion_item(
                    file_id, mime, when, out_of_scope=True))
                continue
            metrics["files_seen"] += 1
            if self._handle_file_meta(
                scope, drive, file_meta, items, metrics, file_cache,
            ):
                metrics["files_ingestible"] += 1
        next_page = data.get("nextPageToken")
        if isinstance(next_page, str) and next_page.strip():
            resume_token = next_page
        else:
            new_start = data.get("newStartPageToken")
            resume_token = (new_start if isinstance(new_start, str)
                            and new_start.strip() else page_token)
        if rescan:
            # Re-list the configured scope before continuing the changes feed;
            # ``start_token`` is the change point to resume from after listing.
            return self._initial_listing_cursor(scope, resume_token)
        return {"stage": "changes", "page_token": resume_token}

    # ─ file metadata / download ─

    def _fetch_file_meta(
        self,
        drive: _DriveApi,
        scope: GoogleDriveScope,
        file_id: str,
        cache: dict[str, dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        if file_id in cache:
            return cache[file_id]
        resp = drive.get(f"/files/{urllib.parse.quote(file_id, safe='')}", {
            "fields": _FILE_FIELDS,
            **self._shared_params(scope),
        }, max_bytes=_MAX_PAGE_BYTES)
        if resp.status == 200:
            data = resp.json()
            meta = data if isinstance(data, dict) else None
        elif _is_rate_limit_403(resp):
            raise SyncRetryableError("google_drive_file_metadata_rate_limited")
        elif resp.status in (403, 404):
            meta = None
        elif resp.status in (429, 500, 502, 503, 504):
            raise SyncRetryableError("google_drive_file_metadata_unavailable")
        else:
            meta = None
        cache[file_id] = meta
        return meta

    def _file_in_scope(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        file_meta: dict[str, Any],
        cache: dict[str, dict[str, Any] | None],
    ) -> bool:
        if file_meta.get("trashed") is True:
            return False
        if scope.all_files:
            file_parents = [str(p) for p in (file_meta.get("parents") or []) if p]
            if not file_parents:
                return True
            return any(
                not self._ancestor_chain_trashed(drive, scope, parent, cache)
                for parent in file_parents)
        file_id = str(file_meta.get("id") or "")
        if file_id in scope.file_ids:
            return True
        if not scope.folder_ids:
            return False
        targets = set(scope.folder_ids)
        parents = [str(p) for p in (file_meta.get("parents") or []) if p]
        visited = {file_id}
        depth = 0
        while parents and depth < _MAX_FOLDER_DEPTH:
            next_parents: list[str] = []
            for parent in parents:
                parent_meta = cache.get(parent)
                if parent_meta is None and parent not in cache:
                    parent_meta = self._fetch_file_meta(
                        drive, scope, parent, cache)
                if isinstance(parent_meta, dict) and parent_meta.get("trashed") is True:
                    continue
                if parent in targets:
                    if not isinstance(parent_meta, dict):
                        continue
                    if self._ancestor_chain_trashed(
                            drive, scope, parent, cache):
                        continue
                    return True
                if parent in visited:
                    continue
                visited.add(parent)
                if isinstance(parent_meta, dict):
                    next_parents.extend(
                        str(p) for p in (parent_meta.get("parents") or []) if p)
            parents = next_parents
            depth += 1
        return False

    def _ancestor_chain_trashed(
        self,
        drive: _DriveApi,
        scope: GoogleDriveScope,
        start_id: str,
        cache: dict[str, dict[str, Any] | None],
    ) -> bool:
        stack: list[tuple[str, int]] = [(start_id, 0)]
        seen: set[str] = set()
        while stack:
            node, depth = stack.pop()
            if node in seen or depth > _MAX_FOLDER_DEPTH:
                continue
            seen.add(node)
            meta = cache.get(node)
            if meta is None and node not in cache:
                meta = self._fetch_file_meta(drive, scope, node, cache)
            if not isinstance(meta, dict):
                continue
            if meta.get("trashed") is True:
                return True
            for parent in meta.get("parents") or []:
                parent = str(parent)
                if parent and parent not in seen:
                    stack.append((parent, depth + 1))
        return False

    def _is_above_scope_root(
        self,
        drive: _DriveApi,
        scope: GoogleDriveScope,
        folder_id: str,
        cache: dict[str, dict[str, Any] | None],
    ) -> bool:
        if not scope.folder_ids or scope.all_files:
            return False
        stack: list[tuple[str, int]] = [(r, 0) for r in scope.folder_ids]
        seen: set[str] = set()
        while stack:
            node, depth = stack.pop()
            if node in seen or depth > _MAX_FOLDER_DEPTH:
                continue
            seen.add(node)
            meta = cache.get(node)
            if meta is None and node not in cache:
                meta = self._fetch_file_meta(drive, scope, node, cache)
            if not isinstance(meta, dict):
                continue
            for parent in meta.get("parents") or []:
                parent = str(parent)
                if not parent:
                    continue
                if parent == folder_id:
                    return True
                stack.append((parent, depth + 1))
        return False

    def _folder_chain(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        file_meta: dict[str, Any],
        cache: dict[str, dict[str, Any] | None],
    ) -> list[str]:
        """All ancestor folder ids of a file (used for folder-removal cleanup)."""
        parents = [str(p) for p in (file_meta.get("parents") or []) if p]
        # A file explicitly scoped by file_ids is unaffected by folder changes.
        if str(file_meta.get("id") or "") in scope.file_ids:
            return []
        # Keep only branches that reach a configured scope root, but include
        # every ancestor ABOVE that root: a removal high in the tree must
        # retire descendants, while side branches that never reach the root
        # must stay out of the chain (an unrelated folder change is not a
        # move-out).
        stop_at = (set(scope.folder_ids)
                   if scope.folder_ids and not scope.all_files else set())
        if stop_at:
            chain: list[str] = []

            def add_above(node: str, seen: set[str]) -> None:
                stack = [(node, seen, 0)]
                visited_above: set[str] = set()
                while stack:
                    cur, cur_seen, cur_depth = stack.pop()
                    if cur in visited_above or cur_depth > _MAX_FOLDER_DEPTH:
                        continue
                    visited_above.add(cur)
                    cur_meta = cache.get(cur)
                    if cur_meta is None and cur not in cache:
                        cur_meta = self._fetch_file_meta(
                            drive, scope, cur, cache)
                    if not isinstance(cur_meta, dict):
                        continue
                    for gp in cur_meta.get("parents") or []:
                        gp = str(gp)
                        if not gp or gp in cur_seen:
                            continue
                        if gp not in chain:
                            chain.append(gp)
                        stack.append((gp, {*cur_seen, gp}, cur_depth + 1))

            stack = [(p, [p], {p}) for p in parents]
            while stack:
                node, path, seen = stack.pop()
                if node in stop_at:
                    for item in path:
                        if item not in chain:
                            chain.append(item)
                    add_above(node, seen)
                    continue
                if len(path) >= _MAX_FOLDER_DEPTH:
                    continue
                parent_meta = cache.get(node)
                if parent_meta is None and node not in cache:
                    parent_meta = self._fetch_file_meta(
                        drive, scope, node, cache)
                if isinstance(parent_meta, dict):
                    for gp in parent_meta.get("parents") or []:
                        gp = str(gp)
                        if gp and gp not in seen:
                            stack.append((gp, [*path, gp], {*seen, gp}))
            return chain
        chain = []
        visited: set[str] = set()
        depth = 0
        while parents and depth < _MAX_FOLDER_DEPTH:
            next_parents = []
            for parent in parents:
                if parent in visited:
                    continue
                visited.add(parent)
                chain.append(parent)
                parent_meta = cache.get(parent)
                if parent_meta is None and parent not in cache:
                    parent_meta = self._fetch_file_meta(
                        drive, scope, parent, cache)
                if isinstance(parent_meta, dict):
                    next_parents.extend(
                        str(p) for p in (parent_meta.get("parents") or []) if p)
            parents = next_parents
            depth += 1
        return chain

    def _handle_file_meta(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        meta: dict[str, Any] | None,
        items: list[ConnectorSyncItem],
        metrics: dict[str, int],
        cache: dict[str, dict[str, Any] | None],
    ) -> bool:
        if not meta:
            metrics["skipped_missing"] += 1
            return False
        file_id = str(meta.get("id") or "")
        if not file_id or not _SAFE_ID_RE.match(file_id):
            metrics["skipped_missing"] += 1
            return False
        mime = str(meta.get("mimeType") or "")
        if file_id in scope.exclude_file_ids:
            metrics["skipped_excluded"] += 1
            items.append(self._deletion_item(
                file_id, mime, str(meta.get("modifiedTime") or ""),
                out_of_scope=True))
            return False
        if mime == GOOGLE_FOLDER_MIME or meta.get("trashed") is True:
            metrics["skipped_missing"] += 1
            return False
        if mime not in _EXPORT_MIME and mime not in SUPPORTED_NATIVE_MIMES:
            metrics["skipped_unsupported"] += 1
            return False
        size_raw = meta.get("size")
        if size_raw is not None:
            try:
                if int(size_raw) > scope.max_file_bytes:
                    metrics["skipped_oversized"] += 1
                    return False
            except (TypeError, ValueError):
                pass
        try:
            text = self._extract_text(
                scope, drive, file_id, mime, str(meta.get("name") or ""))
        except _SkipFile as skip:
            metrics[skip.metric] += 1
            return False
        if text is None:
            metrics["skipped_unsupported"] += 1
            return False
        if len(text.encode("utf-8")) > scope.max_text_bytes:
            metrics["skipped_oversized"] += 1
            return False
        if not text.strip():
            metrics["skipped_parse_refused"] += 1
            return False
        modified = str(meta.get("modifiedTime") or "")
        folder_chain = self._folder_chain(scope, drive, meta, cache)
        items.append(ConnectorSyncItem(
            external_coordinate=coordinate_for_file(file_id),
            content=text,
            kind=SOURCE_KIND,
            source_url=drive_file_url(file_id, mime),
            source_kind=SOURCE_KIND,
            occurred_at=modified or None,
            properties={
                "file_id": file_id,
                "mime_type": mime,
                "modified_time": modified,
                "revision": str(meta.get("md5Checksum") or meta.get("version") or ""),
                "title": str(meta.get("name") or "Untitled document"),
                "folder_ids": "/".join(folder_chain),
                "deleted": False,
            },
        ))
        return True

    def _deletion_item(
        self, file_id: str, mime: str, when: str, *,
        deleted_folder: bool = False, out_of_scope: bool = False,
    ) -> ConnectorSyncItem:
        coordinate = (f"google_drive:folder:{file_id}" if deleted_folder
                      else coordinate_for_file(file_id))
        return ConnectorSyncItem(
            external_coordinate=coordinate,
            content="",
            kind=SOURCE_KIND,
            source_url="" if deleted_folder else drive_file_url(file_id, mime or None),
            source_kind=SOURCE_KIND,
            occurred_at=when or None,
            properties={
                "file_id": "" if deleted_folder else file_id,
                "folder_id": file_id if deleted_folder else "",
                "mime_type": mime,
                "deleted": True,
                "deleted_folder": deleted_folder,
                "out_of_scope": out_of_scope,
                "modified_time": when,
            },
        )

    def _extract_text(
        self,
        scope: GoogleDriveScope,
        drive: _DriveApi,
        file_id: str,
        mime: str,
        name: str,
    ) -> str | None:
        quoted = urllib.parse.quote(file_id, safe="")
        export_mime = export_mime_for(mime)
        if export_mime:
            resp = drive.get(
                f"/files/{quoted}/export",
                {"mimeType": export_mime},
                max_bytes=scope.max_file_bytes,
            )
            if resp.status == 400 and export_mime == "text/markdown":
                resp = drive.get(
                    f"/files/{quoted}/export",
                    {"mimeType": "text/plain"},
                    max_bytes=scope.max_file_bytes,
                )
            if resp.status == 404:
                raise _SkipFile("skipped_missing")
            if resp.status == 400:
                # Google uses 400 for exportSizeLimitExceeded / unsupported
                # conversions; this is a per-file skip, not a connector outage.
                raise _SkipFile("skipped_unsupported")
            if resp.status == 403 and not _is_rate_limit_403(resp):
                raise _SkipFile("skipped_permission_denied")
            if resp.status != 200:
                _raise_api_error(resp, context="google_drive_export")
            raw = resp.body
            if len(raw) > scope.max_file_bytes:
                raise _SkipFile("skipped_oversized")
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                raise _SkipFile("skipped_parse_refused") from None
        resp = drive.get(
            f"/files/{quoted}",
            {"alt": "media", **self._shared_params(scope)},
            max_bytes=scope.max_file_bytes,
        )
        if resp.status == 404:
            raise _SkipFile("skipped_missing")
        if resp.status == 400:
            raise _SkipFile("skipped_unsupported")
        if resp.status == 403 and not _is_rate_limit_403(resp):
            raise _SkipFile("skipped_permission_denied")
        if resp.status != 200:
            _raise_api_error(resp, context="google_drive_download")
        raw = resp.body
        if len(raw) > scope.max_file_bytes:
            raise _SkipFile("skipped_oversized")
        try:
            parsed = parse_document_payload(raw, filename=name or None, mime_type=mime)
        except DocumentIngestError:
            raise _SkipFile("skipped_parse_refused") from None
        return parsed.text


class _SkipFile(Exception):
    def __init__(self, metric: str) -> None:
        super().__init__(metric)
        self.metric = metric


# ── admission (document door + provenance + stale-claim supersession) ───────


def _live_point_ids_for_source(sdk: Any, url_candidates: list[str]) -> list[str]:
    from tortoise.live import is_terminal_status

    keys = _normalized_source_keys(url_candidates)
    if not keys:
        return []
    proj = sdk._get_proj()
    rows = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
        "WHERE (s.url IN $keys OR s.canonicalUrl IN $keys) "
        "RETURN DISTINCT p.id, p.status, coalesce(p.outdated, false), "
        "coalesce(p.isClosed, false), p.pipelineSlot",
        params={"keys": keys},
    ).result_set
    out: list[str] = []
    for row in rows:
        if not row or not row[0]:
            continue
        status = row[1] if len(row) > 1 else None
        outdated = bool(row[2]) if len(row) > 2 else False
        is_closed = bool(row[3]) if len(row) > 3 else False
        slot = row[4] if len(row) > 4 else None
        if is_terminal_status(
            status, outdated, is_closed=is_closed, stage_slot=slot,
        ):
            continue
        out.append(str(row[0]))
    return out


def _normalized_source_keys(url_candidates: list[str]) -> list[str]:
    from tortoise.source_identity import normalize_source_url

    keys = list(url_candidates)
    for url in list(url_candidates):
        canonical = normalize_source_url(url)
        if canonical and canonical not in keys:
            keys.append(canonical)
    return keys


def _source_id_for(sdk: Any, url_candidates: list[str]) -> str:
    keys = _normalized_source_keys(url_candidates)
    if not keys:
        return ""
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source) WHERE s.url IN $keys OR s.canonicalUrl IN $keys "
        "RETURN s.id LIMIT 1",
        params={"keys": keys},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    return ""


def _source_content_hash(sdk: Any, url_candidates: list[str]) -> str:
    keys = _normalized_source_keys(url_candidates)
    if not keys:
        return ""
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source) WHERE s.url IN $keys OR s.canonicalUrl IN $keys "
        "RETURN s.contentHash LIMIT 1",
        params={"keys": keys},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    return ""


def _delete_folder_retired_points(
    sdk: Any, url_candidates: list[str],
) -> int:
    keys = _normalized_source_keys(url_candidates)
    if not keys:
        return 0
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
        "WHERE (s.url IN $keys OR s.canonicalUrl IN $keys) "
        "AND p.providerProperty_driveFolderRetired = true "
        "RETURN DISTINCT p.id",
        params={"keys": keys},
    ).result_set
    ids = [str(r[0]) for r in rows if r and r[0]]
    owned = _ledger_safe_ids(sdk, ids, set(keys))
    deleted = 0
    for pid in owned:
        try:
            if sdk.delete_knowledge(pid):
                deleted += 1
        except (ValueError, KeyError):
            continue
    return deleted


def _retire_stale_marker_claims(
    sdk: Any, url_candidates: list[str], *, current_hash: str,
    when: str | None,
) -> int:
    """Retire live claims explicitly stamped with a PREVIOUS version marker.

    Used only on the ``skipped_already_processed`` recovery path (extraction
    already ran in a crashed attempt). Points with no marker are left alone:
    they may be pre-feature current claims, and the content-addressed reuse
    case means ``r.sourceVersion`` alone cannot prove staleness.
    """
    if not current_hash:
        return 0
    keys = _normalized_source_keys(url_candidates)
    from tortoise.live import is_terminal_status

    rows = sdk._get_proj().g.query(
        "MATCH (p:Point)-[r:extractedFrom]->(s:Source) "
        "WHERE (s.url IN $keys OR s.canonicalUrl IN $keys) "
        "RETURN p.id, p.providerProperty_driveSourceVersion, p.status, "
        "coalesce(p.outdated, false), coalesce(p.isClosed, false), "
        "p.pipelineSlot",
        params={"keys": keys},
    ).result_set
    candidates: list[str] = []
    for row in rows:
        if not row or not row[0]:
            continue
        marker = row[1] if len(row) > 1 else None
        if marker is None or str(marker) == "":
            continue
        if str(marker) == current_hash:
            continue
        status = row[2] if len(row) > 2 else None
        outdated = bool(row[3]) if len(row) > 3 else False
        is_closed = bool(row[4]) if len(row) > 4 else False
        slot = row[5] if len(row) > 5 else None
        if is_terminal_status(
            status, outdated, is_closed=is_closed, stage_slot=slot,
        ):
            continue
        candidates.append(str(row[0]))
    owned = set(_ledger_safe_ids(sdk, candidates, set(keys)))
    stale = [pid for pid in candidates if pid in owned]
    return _retire_points(sdk, stale, when=when)


_DRIVE_ID_IN_URL_RE = re.compile(
    r"/(?:file/d|document/d|spreadsheets/d|presentation/d)/([A-Za-z0-9_-]+)")


def _file_id_from_coordinate_or_url(
    coordinate: str, urls: list[str],
) -> str:
    if coordinate.startswith("google_drive:file:"):
        candidate = coordinate.split("google_drive:file:", 1)[1].strip()
        if _SAFE_ID_RE.match(candidate):
            return candidate
    for url in urls:
        if not isinstance(url, str) or not url:
            continue
        match = _DRIVE_ID_IN_URL_RE.search(urllib.parse.urlsplit(url).path)
        if match:
            return match.group(1)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        for key in ("id", "file_id"):
            values = query.get(key) or []
            if values and _SAFE_ID_RE.match(str(values[0])):
                return str(values[0])
    return ""


def _point_file_ids(sdk: Any, point_ids: list[str]) -> dict[str, str]:
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.id IN $ids "
        "OPTIONAL MATCH (p)-[:extractedFrom]->(s:Source) "
        "RETURN p.id, p.externalCoordinate, s.url, s.canonicalUrl",
        params={"ids": list(point_ids)},
    ).result_set
    found: dict[str, str] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        pid = str(row[0])
        if pid in found:
            continue
        coordinate = str(row[1] or "")
        urls = [str(v) for v in row[2:4] if isinstance(v, str) and v]
        fid = _file_id_from_coordinate_or_url(coordinate, urls)
        if fid:
            found[pid] = fid
    return found


def _owned_scope_nodes(
    sdk: Any, connector_id: str, coordinates: set[str],
) -> list[tuple[str, list[str]]]:
    if not connector_id or not coordinates:
        return []
    rows = sdk._get_proj().g.query(
        "MATCH (n) WHERE n.connectorId = $cid "
        "AND n.externalCoordinate IN $coords "
        "RETURN n.id, labels(n)",
        params={"cid": connector_id, "coords": sorted(coordinates)},
    ).result_set
    out: list[tuple[str, list[str]]] = []
    for row in rows:
        if row and row[0]:
            out.append((str(row[0]), list(row[1] or [])))
    return out


def _linked_entity_ids(
    sdk: Any, point_ids: list[str], entity_ids: list[str],
) -> set[str]:
    out: set[str] = set()
    if point_ids:
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point) WHERE p.id IN $ids "
            "OPTIONAL MATCH (p)-[:aboutObject|aboutSubject]->(e) "
            "WHERE e IS NOT NULL RETURN DISTINCT e.id",
            params={"ids": list(point_ids)},
        ).result_set
        out.update(str(r[0]) for r in rows if r and r[0])
    if entity_ids:
        rows = sdk._get_proj().g.query(
            "MATCH (ev:Event) WHERE ev.id IN $ids "
            "OPTIONAL MATCH (ev)-[:aboutObject|aboutSubject]->(e) "
            "WHERE e IS NOT NULL RETURN DISTINCT e.id",
            params={"ids": list(entity_ids)},
        ).result_set
        out.update(str(r[0]) for r in rows if r and r[0])
    return out


def _delete_stale_entities(
    sdk: Any, entity_ids: list[str], *, retiring_point_ids: set[str],
) -> int:
    from tortoise.live import is_terminal_status

    deleted = 0
    for eid in dict.fromkeys(entity_ids):
        if not eid:
            continue
        rows = sdk._get_proj().g.query(
            "MATCH (e) WHERE e.id = $eid "
            "OPTIONAL MATCH (p:Point)-[:aboutObject|aboutSubject]->(e) "
            "WHERE p IS NOT NULL AND NOT p.id IN $retiring "
            "RETURN p.id, p.status, coalesce(p.outdated, false), "
            "coalesce(p.isClosed, false), p.pipelineSlot",
            params={"eid": eid, "retiring": sorted(retiring_point_ids)},
        ).result_set
        still_used = False
        for row in rows:
            if not row or not row[0]:
                continue
            if not is_terminal_status(
                    row[1] if len(row) > 1 else None,
                    bool(row[2]) if len(row) > 2 else False,
                    is_closed=bool(row[3]) if len(row) > 3 else False,
                    stage_slot=row[4] if len(row) > 4 else None):
                still_used = True
                break
        if still_used:
            continue
        try:
            sdk.delete_knowledge(eid)
            deleted += 1
        except (ValueError, KeyError):
            continue
    return deleted


def _operator_owned_by_coordinate(
    sdk: Any, point_id: str, connector_id: str, coordinate: str,
) -> bool:
    rows = sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id}) RETURN o.connectorId, o.externalCoordinate",
        params={"id": point_id},
    ).result_set
    if not rows:
        return False
    own_conn, own_coord = rows[0][0], rows[0][1]
    if own_conn and str(own_conn) != connector_id:
        return False
    if own_coord and str(own_coord) != coordinate:
        return False
    owners = sdk._get_proj().g.query(
        "MATCH (o:Point {id:$id})-[r]-(p:Point) WHERE p.id <> $id "
        "RETURN DISTINCT p.connectorId, p.externalCoordinate",
        params={"id": point_id},
    ).result_set
    pairs = {
        (str(r[0] or ""), str(r[1] or ""))
        for r in owners if r
    }
    return bool(pairs) and pairs <= {(connector_id, coordinate)}


def _entity_owned_by_coordinate(
    sdk: Any, entity_id: str, connector_id: str, coordinate: str,
) -> bool:
    rows = sdk._get_proj().g.query(
        "MATCH (e) WHERE e.id = $id RETURN e.connectorId, e.externalCoordinate",
        params={"id": entity_id},
    ).result_set
    if not rows:
        return False
    own_conn, own_coord = rows[0][0], rows[0][1]
    if own_conn and str(own_conn) != connector_id:
        return False
    if own_coord and str(own_coord) != coordinate:
        return False
    rows = sdk._get_proj().g.query(
        "MATCH (e) WHERE e.id = $id "
        "OPTIONAL MATCH (p:Point)-[:aboutObject|aboutSubject]->(e) "
        "OPTIONAL MATCH (ev:Event)-[:aboutObject|aboutSubject]->(e) "
        "RETURN p.id, p.connectorId, p.externalCoordinate, "
        "ev.id, ev.connectorId, ev.externalCoordinate",
        params={"id": entity_id},
    ).result_set
    pairs: set[tuple[str, str]] = set()
    for row in rows:
        if not row:
            continue
        if row[0] is not None:
            pairs.add((str(row[1] or ""), str(row[2] or "")))
        if row[3] is not None:
            pairs.add((str(row[4] or ""), str(row[5] or "")))
    return bool(pairs) and pairs <= {(connector_id, coordinate)}


def _discover_live_extraction_nodes(
    sdk: Any, point_ids: list[str],
) -> tuple[list[str], set[str]]:
    """Find operator Points and linked entities of an already-extracted doc."""
    if not point_ids:
        return [], set()
    rows = sdk._get_proj().g.query(
        "MATCH (o:Point {is_operator:true})-[r]-(p:Point) "
        "WHERE p.id IN $ids AND o.id <> p.id "
        "RETURN DISTINCT o.id",
        params={"ids": list(point_ids)},
    ).result_set
    operators = [str(r[0]) for r in rows if r and r[0]]
    entities = _linked_entity_ids(sdk, point_ids, [])
    return operators, entities


def _coordinates_for_point_ids(sdk: Any, point_ids: list[str]) -> set[str]:
    file_by_point = _point_file_ids(sdk, point_ids)
    return {coordinate_for_file(fid) for fid in file_by_point.values() if fid}


def _still_in_scope_points(
    worker: Any,
    connector: Mapping[str, Any],
    sdk: Any,
    point_ids: list[str],
) -> set[str]:
    if not point_ids:
        return set()
    file_by_point = _point_file_ids(sdk, point_ids)
    if not file_by_point:
        return set()
    try:
        adapter = worker._adapter_for(
            str(connector.get("source_type") or SOURCE_TYPE))
        resolver = getattr(adapter, "live_scope_file_ids", None)
        if not callable(resolver):
            raise SyncRetryableError("google_drive_scope_resolver_unavailable")
        credential = worker._decrypt_credential(connector)
        live_files = resolver(
            connector=connector, credential=credential,
            file_ids=set(file_by_point.values()))
    except (SyncRetryableError, SyncPermanentError):
        raise
    except Exception as exc:
        raise SyncRetryableError(
            f"google_drive_scope_check_failed: {type(exc).__name__}") from exc
    return {
        pid for pid, fid in file_by_point.items()
        if fid in (live_files or set())
    }


def _sweep_out_of_scope_drive_claims(
    worker: Any, connector: Mapping[str, Any], sdk: Any,
) -> int:
    """Retire live Drive claims whose files left the connector's current scope.

    Runs on a full listing (fresh scope, 410 recovery, rescan). Resolves each
    live Drive point's file id and checks current Drive scope membership, so
    scope shrinks and removals missed while a changes token was expired retire
    their claims instead of leaving stale knowledge live.
    """
    from tortoise.live import is_terminal_status

    connector_id = str(connector.get("id") or "")
    if not connector_id:
        return 0
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source) "
        "WHERE p.connectorId = $cid OR s.connectorId = $cid "
        "RETURN DISTINCT p.id, p.externalCoordinate, p.status, "
        "coalesce(p.outdated, false), coalesce(p.isClosed, false), "
        "p.pipelineSlot, s.url, s.canonicalUrl, s.externalCoordinate",
        params={"cid": connector_id},
    ).result_set
    points_by_file: dict[str, set[str]] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        status = row[2] if len(row) > 2 else None
        outdated = bool(row[3]) if len(row) > 3 else False
        is_closed = bool(row[4]) if len(row) > 4 else False
        slot = row[5] if len(row) > 5 else None
        if is_terminal_status(
            status, outdated, is_closed=is_closed, stage_slot=slot,
        ):
            continue
        pid = str(row[0])
        coordinate = str(row[1] or "")
        urls = [str(v) for v in row[6:9] if isinstance(v, str) and v]
        fid = _file_id_from_coordinate_or_url(coordinate, urls)
        if fid:
            points_by_file.setdefault(fid, set()).add(pid)
    if not points_by_file:
        return 0
    adapter = worker._adapter_for(
        str(connector.get("source_type") or SOURCE_TYPE))
    resolver = getattr(adapter, "live_scope_file_ids", None)
    if not callable(resolver):
        raise SyncRetryableError("google_drive_scope_resolver_unavailable")
    credential = worker._decrypt_credential(connector)
    try:
        live_files = resolver(
            connector=connector, credential=credential,
            file_ids=set(points_by_file))
    except (SyncRetryableError, SyncPermanentError):
        raise
    except Exception as exc:
        raise SyncRetryableError(
            f"google_drive_scope_check_failed: {type(exc).__name__}") from exc
    retired = 0
    connector_id = str(connector.get("id") or "")
    for fid, point_ids in points_by_file.items():
        if fid in (live_files or set()):
            continue
        source_keys = set(_normalized_source_keys(
            drive_file_url_candidates(fid)))
        owned = _ledger_safe_ids(sdk, sorted(point_ids), source_keys)
        coord = coordinate_for_file(fid)
        scope_nodes = _owned_scope_nodes(sdk, connector_id, {coord})
        extra_points = _scope_owned_safe_ids(
            sdk,
            [nid for nid, labels in scope_nodes
             if "Point" in labels and "Source" not in labels],
            source_keys)
        extra_entities = [
            nid for nid, labels in scope_nodes
            if "Point" not in labels and "Source" not in labels]
        all_points = list(dict.fromkeys([*owned, *extra_points]))
        retired += _retire_points(
            sdk, all_points, when=None, mark_folder_retired=True)
        _delete_stale_entities(
            sdk, extra_entities, retiring_point_ids=set(all_points))
    return retired


def _live_point_ids_in_folder(sdk: Any, folder_id: str) -> list[str]:
    from tortoise.live import is_terminal_status

    rows = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.providerProperty_driveFolderIds IS NOT NULL "
        "OPTIONAL MATCH (p)-[:extractedFrom]->(s:Source) "
        "WITH p, count(DISTINCT s.id) AS source_count "
        "WHERE source_count <= 1 "
        "RETURN p.id, p.providerProperty_driveFolderIds, p.status, "
        "coalesce(p.outdated, false), coalesce(p.isClosed, false), "
        "p.pipelineSlot",
        params={},
    ).result_set
    out: list[str] = []
    for row in rows:
        if not row or not row[0]:
            continue
        status = row[2] if len(row) > 2 else None
        outdated = bool(row[3]) if len(row) > 3 else False
        is_closed = bool(row[4]) if len(row) > 4 else False
        slot = row[5] if len(row) > 5 else None
        if is_terminal_status(
            status, outdated, is_closed=is_closed, stage_slot=slot,
        ):
            continue
        chain = str(row[1] or "").split("/")
        if folder_id in chain:
            out.append(str(row[0]))
    return out


def _scope_props_for(
    connector: Mapping[str, Any], *, org_id: str, connector_id: str,
    logical_key: str, coordinate: str,
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "externalCoordinate": coordinate,
        "connectorId": connector_id,
        "orgId": org_id,
        "logicalSourceKey": logical_key,
        "admissionScope": str(connector.get("admission_scope") or "org:default"),
    }
    graph_id = connector.get("graph_id")
    if graph_id:
        props["graphId"] = str(graph_id)
    return props


def _props_match(existing: Mapping[str, Any], wanted: Mapping[str, Any]) -> bool:
    return all(
        existing.get(k) is not None and str(existing.get(k)) == str(v)
        for k, v in wanted.items()
    )


def _stamp_points_scope(
    sdk: Any, point_ids: list[str], scope_props: Mapping[str, Any],
    *, folder_ids: str = "",
) -> None:
    if not point_ids:
        return
    wanted: dict[str, Any] = dict(scope_props)
    if folder_ids:
        wanted["providerProperty_driveFolderIds"] = folder_ids
    rows = sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.id IN $ids RETURN p.id, properties(p)",
        params={"ids": list(point_ids)},
    ).result_set
    existing = {str(r[0]): dict(r[1]) for r in rows
                if r and r[0] and isinstance(r[1], Mapping)}
    for pid in point_ids:
        if _props_match(existing.get(pid, {}), wanted):
            continue
        try:
            sdk._stamp_point_scope_props(pid, wanted)
        except (ValueError, KeyError) as exc:
            raise SyncRetryableError(
                "admission_scope_stamp_failed") from exc


def _stamp_source_scope(
    sdk: Any, candidates: list[str], scope_props: Mapping[str, Any],
) -> None:
    keys = _normalized_source_keys(candidates)
    if not keys:
        return
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source) WHERE s.url IN $keys OR s.canonicalUrl IN $keys "
        "RETURN s.id, properties(s)",
        params={"keys": keys},
    ).result_set
    for row in rows:
        if not row or not row[0]:
            continue
        if isinstance(row[1], Mapping) and _props_match(row[1], scope_props):
            continue
        try:
            sdk._set_source_scope_props(str(row[0]), dict(scope_props))
        except (ValueError, KeyError) as exc:
            raise SyncRetryableError("admission_scope_stamp_failed") from exc


def _retire_points(
    sdk: Any, point_ids: list[str], *, when: str | None,
    mark_folder_retired: bool = False,
) -> int:
    retired = 0
    from datetime import UTC, datetime

    instant = when or datetime.now(UTC).isoformat()
    for pid in point_ids:
        if mark_folder_retired:
            with contextlib.suppress(ValueError, KeyError):
                sdk._stamp_point_scope_props(
                    pid, {"providerProperty_driveFolderRetired": True})
        try:
            sdk.update_knowledge(pid, valid_until=instant)
            retired += 1
            continue
        except (ValueError, KeyError):
            pass
        # An inverted window (e.g. the caller's modified instant predates a
        # stored validFrom) still retires the claim — undated rather than
        # silently leaving it live while the job reports done.
        try:
            sdk._retract_point(pid)
            retired += 1
            continue
        except (ValueError, KeyError):
            from tortoise.live import is_terminal_status

            rows = sdk._get_proj().g.query(
                "MATCH (p:Point {id:$id}) RETURN p.status, "
                "coalesce(p.outdated, false), coalesce(p.isClosed, false), "
                "p.pipelineSlot",
                params={"id": pid},
            ).result_set
            if rows and rows[0]:
                status = rows[0][0]
                outdated = bool(rows[0][1]) if len(rows[0]) > 1 else False
                is_closed = bool(rows[0][2]) if len(rows[0]) > 2 else False
                slot = rows[0][3] if len(rows[0]) > 3 else None
                if not is_terminal_status(
                    status, outdated, is_closed=is_closed, stage_slot=slot,
                ):
                    raise SyncRetryableError(
                        "claim_retirement_failed") from None
            logger.warning(
                "google_drive retire skipped for absent/terminal point")
    return retired


def _ledger_safe_ids(
    sdk: Any, point_ids: list[str], source_keys: set[str],
) -> list[str]:
    """Keep only points whose ONLY provenance is this Drive source.

    The erasure ledger may delete worker-created residue for a tombstoned
    coordinate; a content-dedup hit onto a point also linked to another source
    is NOT this connector's to delete, so it is excluded from the ledger.
    """
    if not point_ids:
        return []
    proj = sdk._get_proj()
    safe: list[str] = []
    for pid in point_ids:
        rows = proj.g.query(
            "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
            "RETURN s.url, s.canonicalUrl",
            params={"id": pid},
        ).result_set
        urls: set[str] = set()
        for row in rows:
            for value in row:
                if isinstance(value, str) and value:
                    urls.add(value)
        if urls and urls <= source_keys:
            safe.append(pid)
    return safe


def _scope_owned_safe_ids(
    sdk: Any, point_ids: list[str], source_keys: set[str],
) -> list[str]:
    """Like ledger-safe, but operator Points carry no extractedFrom edge."""
    if not point_ids:
        return []
    safe: list[str] = []
    for pid in point_ids:
        rows = sdk._get_proj().g.query(
            "MATCH (p:Point {id:$id}) "
            "OPTIONAL MATCH (p)-[:extractedFrom]->(s:Source) "
            "RETURN s.url, s.canonicalUrl",
            params={"id": pid},
        ).result_set
        urls: set[str] = set()
        for row in rows:
            for value in row:
                if isinstance(value, str) and value:
                    urls.add(value)
        if not urls or urls <= source_keys:
            safe.append(pid)
    return safe


def _record_admission_ledger(
    worker: Any, job: Any, *, org_id: str, connector_id: str,
    coordinate: str, point_ids: list[str],
) -> None:
    if not point_ids:
        return
    from tortoise import supabase_control as sc

    entries = [{"coordinate": coordinate, "point_id": pid} for pid in point_ids]
    try:
        sc.connector_sync_record_admitted_points(
            worker.cp, job_id=job.job_id, org_id=org_id,
            connector_id=connector_id, points=entries)
    except Exception as exc:
        raise SyncRetryableError(
            f"admission_ledger_failed: {type(exc).__name__}") from exc


def admit_google_drive_items(
    worker: Any,
    job: Any,
    connector: Mapping[str, Any],
    items: Any,
) -> AdmissionReport:
    """Admit Drive items through the extraction document door.

    Reuses the sync worker's coordinate gate / tombstones / admission ledger so
    a Drive document is subject to the same erasure contract as every other
    connector item. The point write itself goes through the shared
    ``TortoiseSDK._ingest_document_text`` door (LLM extraction, Source
    contentHash idempotency, journaled durability).
    """
    from tortoise.connectors.sync_worker import _canonical_logical_source_key

    items = tuple(items or ())
    if not items:
        return AdmissionReport()
    sdk = worker._sdk_for(connector)
    org_id = str(connector.get("org_id") or job.org_id)
    connector_id = str(connector.get("id") or job.connector_id)
    logical_key = _canonical_logical_source_key(connector)

    # Last change wins for one coordinate (a page may carry a modify then a
    # remove for the same file; dropping the later item would lose the change).
    by_coordinate: dict[str, ConnectorSyncItem] = {}
    order: list[str] = []
    for item in items:
        coordinate = str(getattr(item, "external_coordinate", "") or "").strip()
        if not coordinate:
            raise SyncPermanentError("item_missing_external_coordinate")
        if coordinate not in by_coordinate:
            order.append(coordinate)
        by_coordinate[coordinate] = item
    kept: list[ConnectorSyncItem] = []
    withheld = 0
    for coordinate in order:
        item = by_coordinate[coordinate]
        if not worker._coordinate_admitted(
            job=job, connector=connector,
            coordinate=coordinate, logical_key=logical_key,
        ):
            worker._cleanup_admitted_points(
                sdk, job=job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate)
            withheld += 1
            continue
        kept.append(item)
    if not kept:
        return AdmissionReport(withheld=withheld)

    submitted = created = deduped = 0
    scope_props = _scope_props_for(
        connector, org_id=org_id, connector_id=connector_id,
        logical_key=logical_key, coordinate="")
    for item in kept:
        coordinate = str(item.external_coordinate or "").strip()
        props = dict(getattr(item, "properties", {}) or {})
        file_id = str(props.get("file_id") or "")
        if props.get("deleted") is True:
            if not worker._coordinate_admitted(
                job=job, connector=connector,
                coordinate=coordinate, logical_key=logical_key,
            ):
                worker._cleanup_admitted_points(
                    sdk, job=job, org_id=org_id, connector_id=connector_id,
                    coordinate=coordinate)
                withheld += 1
                continue
            when = item.occurred_at or None
            stale_ids: list[str] = []
            folder_candidate_ids: list[str] = []
            folder_id = str(props.get("folder_id") or "").strip()
            if file_id:
                candidates = _normalized_source_keys(
                    drive_file_url_candidates(file_id))
                stale_ids.extend(_ledger_safe_ids(
                    sdk, _live_point_ids_for_source(sdk, candidates),
                    set(candidates)))
                # A removed change may omit the MIME type (so a removed folder
                # looks like a file id): match the stamped folder chain too.
                folder_candidate_ids.extend(
                    _live_point_ids_in_folder(sdk, file_id))
            elif item.source_url:
                candidates = _normalized_source_keys([str(item.source_url)])
                stale_ids.extend(_ledger_safe_ids(
                    sdk, _live_point_ids_for_source(sdk, candidates),
                    set(candidates)))
            if folder_id:
                folder_candidate_ids.extend(
                    _live_point_ids_in_folder(sdk, folder_id))
            folder_retired = False
            if folder_candidate_ids:
                # A folder removal can race a move: never retire a claim whose
                # file is still live in the configured scope right now.
                folder_candidates = list(dict.fromkeys(folder_candidate_ids))
                still_in_scope = _still_in_scope_points(
                    worker, connector, sdk, folder_candidates)
                kept = [pid for pid in folder_candidates
                        if pid not in still_in_scope]
                stale_ids.extend(kept)
                folder_retired = bool(kept)
            stale = list(dict.fromkeys(stale_ids))
            owned_coords: set[str] = set()
            if file_id:
                owned_coords.add(coordinate_for_file(file_id))
            owned_coords.update(_coordinates_for_point_ids(sdk, stale))
            owned_nodes = _owned_scope_nodes(sdk, connector_id, owned_coords)
            extra_points: list[str] = []
            extra_entities: list[str] = []
            for nid, labels in owned_nodes:
                if "Source" in labels:
                    continue
                if "Point" in labels:
                    extra_points.append(nid)
                else:
                    extra_entities.append(nid)
            if extra_points:
                extra_file_ids = set(_point_file_ids(sdk, extra_points).values())
                extra_keys = set()
                for fid in extra_file_ids:
                    extra_keys.update(_normalized_source_keys(
                        drive_file_url_candidates(fid)))
                extra_points = _scope_owned_safe_ids(
                    sdk, extra_points, extra_keys)
            stale = list(dict.fromkeys([*stale, *extra_points]))
            if (props.get("out_of_scope") is True or folder_retired) and stale:
                # A file that moved out of scope (or was excluded) can move
                # back with unchanged content; mark it for restoration.
                folder_retired = True
            _retire_points(
                sdk, stale, when=when,
                mark_folder_retired=folder_retired)
            _delete_stale_entities(
                sdk, extra_entities, retiring_point_ids=set(stale))
            submitted += 1
            continue

        content = item.content
        if not content or not str(content).strip():
            raise SyncPermanentError("item_missing_content")
        if not worker._coordinate_admitted(
            job=job, connector=connector,
            coordinate=coordinate, logical_key=logical_key,
        ):
            worker._cleanup_admitted_points(
                sdk, job=job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate)
            withheld += 1
            continue
        source_url = str(item.source_url or "")
        if not source_url:
            raise SyncPermanentError("item_missing_source_url")
        candidates = _normalized_source_keys([source_url])
        old_ids = _live_point_ids_for_source(sdk, candidates)
        prior_scope_nodes = _owned_scope_nodes(
            sdk, connector_id, {coordinate})
        if not old_ids:
            prior_source_id = _source_id_for(sdk, candidates)
            if prior_source_id:
                # The file is in scope now (e.g. moved back after a folder
                # retirement) but its previous claims are terminal. Remove
                # claims this connector retired for a folder removal and force
                # the content door to re-extract instead of returning
                # skipped_already_processed over dead claims.
                restored = _delete_folder_retired_points(sdk, candidates)
                if restored:
                    sdk._create_source(
                        source_url, SOURCE_KIND,
                        contentHash="__drive_reextract__")
        title = str(props.get("title") or "Untitled document")
        modified = str(props.get("modified_time") or "")
        date = modified[:10] if modified else None
        try:
            result = sdk._ingest_document_text(
                content,
                title=title,
                source_url=source_url,
                source_kind=item.source_kind or SOURCE_KIND,
                date=date,
            )
        except ValueError:
            raise SyncPermanentError("document_admission_refused") from None
        except Exception as exc:
            raise SyncRetryableError(
                f"document_admission_failed: {type(exc).__name__}") from exc
        if not isinstance(result, dict):
            raise SyncRetryableError("document_admission_invalid_result")
        status = str(result.get("status") or "")
        if status in ("failed", "partial"):
            raise SyncRetryableError(f"document_extraction_{status}")
        new_ids = [str(pid) for pid in (result.get("point_ids") or []) if pid]
        source_keys = set(candidates)
        # Stamp erasure/tenancy scope on the Source and every live claim of
        # this file so erase_customer_pii can validate and delete them (the
        # shared document door writes plain nodes; scope is the connector's).
        item_scope = {**scope_props, "externalCoordinate": coordinate}
        _stamp_source_scope(sdk, candidates, item_scope)
        live_ids = _live_point_ids_for_source(sdk, candidates)
        owned_live = _ledger_safe_ids(sdk, live_ids, source_keys)
        _stamp_points_scope(
            sdk, owned_live, item_scope,
            folder_ids=str(props.get("folder_ids") or ""))
        current_hash = _source_content_hash(sdk, candidates)
        if status == "extracted":
            old_set = set(old_ids)
            ledger_ids = _ledger_safe_ids(
                sdk, [pid for pid in new_ids if pid not in old_set],
                source_keys)
            owned_new = _ledger_safe_ids(sdk, new_ids, source_keys)
            if current_hash:
                _stamp_points_scope(
                    sdk, owned_new,
                    {"providerProperty_driveSourceVersion": current_hash})
            # Precise retirement: a previous live claim is stale only if the
            # new extraction did not keep its point id (reused content-addressed
            # ids stay current even though their edge anchor is ON-CREATE only).
            # Only this source's own points are retired/stamped — a content-dedup
            # point also linked to another source is not this connector's to
            # modify. Do this BEFORE the ledger write so a ledger failure retry
            # sees a clean graph.
            old_owned = set(_ledger_safe_ids(sdk, old_ids, source_keys))
            stale = [pid for pid in old_owned if pid not in set(new_ids)]
            new_operator_ids = [
                str(pid) for pid in (result.get("operator_ids") or [])
                if pid]
            new_entity_ids = [
                str(pid) for pid in (result.get("entity_ids") or [])
                if pid]
            new_point_set = set(new_ids) | set(new_operator_ids)
            linked_entities = _linked_entity_ids(
                sdk, [*new_ids, *new_operator_ids], new_entity_ids)
            keep_entity_ids = set(new_entity_ids) | linked_entities
            stale_scope_points = _scope_owned_safe_ids(
                sdk,
                [nid for nid, labels in prior_scope_nodes
                 if "Point" in labels and nid not in new_point_set],
                source_keys)
            stale_scope_entities = [
                nid for nid, labels in prior_scope_nodes
                if "Source" not in labels and "Point" not in labels
                and nid not in keep_entity_ids
            ]
            stale_all = list(dict.fromkeys([*stale, *stale_scope_points]))
            _retire_points(sdk, stale_all, when=modified or None)
            _delete_stale_entities(
                sdk, stale_scope_entities,
                retiring_point_ids=set(stale_all))
            folder_ids = str(props.get("folder_ids") or "")
            if new_operator_ids:
                _stamp_points_scope(
                    sdk, new_operator_ids, item_scope,
                    folder_ids=folder_ids)
            if new_entity_ids:
                for eid in new_entity_ids:
                    try:
                        sdk._stamp_entity_scope_props(eid, item_scope)
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
            if current_hash:
                for pid in new_operator_ids:
                    try:
                        sdk._stamp_point_scope_props(
                            pid,
                            {"providerProperty_driveSourceVersion": current_hash})
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
                for eid in new_entity_ids:
                    try:
                        sdk._stamp_entity_scope_props(
                            eid,
                            {"providerProperty_driveSourceVersion": current_hash})
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
            ledger_ids = list(dict.fromkeys(
                [*ledger_ids, *new_operator_ids, *new_entity_ids]))
            _record_admission_ledger(
                worker, job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate, point_ids=ledger_ids)
            submitted += 1
            created += len(new_ids)
        elif status == "skipped_already_processed":
            # Retried/duplicate delivery (same contentHash): retire explicit
            # stale-version markers left behind by a crashed prior attempt
            # FIRST (restamping them current first would hide them), then
            # record and stamp the remaining live current claims.
            if current_hash:
                _retire_stale_marker_claims(
                    sdk, candidates, current_hash=current_hash,
                    when=modified or None)
            live_after_retire = _live_point_ids_for_source(sdk, candidates)
            ledger_ids = _ledger_safe_ids(
                sdk, live_after_retire, source_keys)
            discovered_operators, linked_entities = (
                _discover_live_extraction_nodes(sdk, live_after_retire))
            operator_ids = [
                pid for pid in discovered_operators
                if _operator_owned_by_coordinate(
                    sdk, pid, connector_id, coordinate)
            ]
            owned_linked_entities = [
                eid for eid in linked_entities
                if _entity_owned_by_coordinate(
                    sdk, eid, connector_id, coordinate)
            ]
            keep_points = set(live_after_retire) | set(discovered_operators)
            stale_scope_points = _scope_owned_safe_ids(
                sdk,
                [nid for nid, labels in prior_scope_nodes
                 if "Point" in labels and nid not in keep_points],
                source_keys)
            stale_scope_entities = [
                nid for nid, labels in prior_scope_nodes
                if "Source" not in labels and "Point" not in labels
                and nid not in linked_entities
            ]
            if stale_scope_points:
                _retire_points(
                    sdk, stale_scope_points, when=modified or None)
            if stale_scope_entities:
                _delete_stale_entities(
                    sdk,
                    stale_scope_entities,
                    retiring_point_ids=set(stale_scope_points)
                    | set(live_after_retire))
            folder_ids = str(props.get("folder_ids") or "")
            if operator_ids:
                _stamp_points_scope(
                    sdk, operator_ids, item_scope,
                    folder_ids=folder_ids)
            if owned_linked_entities:
                for eid in owned_linked_entities:
                    try:
                        sdk._stamp_entity_scope_props(eid, item_scope)
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
            if current_hash:
                _stamp_points_scope(
                    sdk, ledger_ids,
                    {"providerProperty_driveSourceVersion": current_hash})
                for pid in operator_ids:
                    try:
                        sdk._stamp_point_scope_props(
                            pid,
                            {"providerProperty_driveSourceVersion": current_hash})
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
                for eid in owned_linked_entities:
                    try:
                        sdk._stamp_entity_scope_props(
                            eid,
                            {"providerProperty_driveSourceVersion": current_hash})
                    except (ValueError, KeyError) as exc:
                        raise SyncRetryableError(
                            "admission_scope_stamp_failed") from exc
            ledger_ids = list(dict.fromkeys([
                *ledger_ids, *operator_ids, *owned_linked_entities]))
            _record_admission_ledger(
                worker, job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate, point_ids=ledger_ids)
            submitted += 1
            deduped += 1
        else:
            # stored_no_extractor / stored_pending: Source advanced but no new
            # claims were extracted. Never retire the previous version's claims
            # (that would destroy knowledge during an extractorless window).
            _record_admission_ledger(
                worker, job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate, point_ids=[])
            submitted += 1
        # Post-write erasure compensation: a tombstone landing during the
        # extraction must delete the worker-created points it admits.
        if not worker._coordinate_admitted(
            job=job, connector=connector,
            coordinate=coordinate, logical_key=logical_key,
        ):
            worker._cleanup_admitted_points(
                sdk, job=job, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate)
            withheld += 1
            submitted = max(0, submitted - 1)
            created = max(0, created - len(new_ids))
    return AdmissionReport(
        submitted=submitted, created=created, deduped=deduped,
        withheld=withheld)
