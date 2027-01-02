"""#18051 — Google Drive connector: OAuth, scoping, incremental sync, provenance.

Covers the production Drive connector end to end against the real embedded SDK
and the durable connector sync worker (no network, no LLM key):

1. OAuth authorize URL + callback exchange/rotation, credential refresh, and
   the guarantee that Drive connect never clobbers the org's GitHub token;
2. explicit folder/file scope (recursive folder walk, exclusions, bounds),
   pagination under ``max_files_per_sync``, and Drive export/native parsing;
3. incremental Changes API sync: a changed Google Doc re-extracts and supersedes
   the old claims (zero duplicates on an unchanged re-sync), and a removed file
   retires its claims;
4. agent-first setup returns a real Google authorize URL, and the manifest loads
   the connector as active.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import uuid

from cryptography.fernet import Fernet

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", Fernet.generate_key().decode())

import pytest

from tortoise.connectors.google_drive import (
    GOOGLE_DOCS_MIME,
    GOOGLE_FOLDER_MIME,
    GOOGLE_SHEETS_MIME,
    GoogleDriveAuthError,
    GoogleDriveAuthTransientError,
    GoogleDriveConnector,
    HttpResponse,
    build_google_drive_authorize_url,
    coordinate_for_file,
    credential_expired,
    decode_drive_cursor,
    drive_file_url,
    drive_file_url_candidates,
    encode_drive_cursor,
    export_mime_for,
    normalize_google_drive_scope,
    refresh_google_access_token,
)
from tortoise.connectors.sync_worker import (
    StaleSyncGenerationError,
    SyncJob,
    SyncPermanentError,
    SyncRetryableError,
)

T0_ISO = "2026-01-05T12:00:00+00:00"
ORG = "org-gdrive"
CONN = "11111111-0000-0000-0000-0000000000d1"
GRAPH = "graph-gdrive"


def _json_resp(payload: dict, status: int = 200) -> HttpResponse:
    return HttpResponse(status, {}, json.dumps(payload).encode("utf-8"))


def _doc(file_id: str, name: str, mime: str = GOOGLE_DOCS_MIME,
         *, modified: str = "2026-01-05T10:00:00Z", parents=None,
         size: int | None = None, trashed: bool = False) -> dict:
    meta = {
        "id": file_id, "name": name, "mimeType": mime,
        "modifiedTime": modified, "version": "1", "trashed": trashed,
        "parents": parents or [],
    }
    if size is not None:
        meta["size"] = str(size)
    return meta


class FakeDrive:
    """In-memory Drive v3 + Google OAuth token endpoint double."""

    def __init__(
        self,
        *,
        start_token: str = "start-1",
        folders: dict[str, list[dict]] | None = None,
        files: dict[str, dict] | None = None,
        media: dict[str, bytes] | None = None,
        exports: dict[tuple[str, str], bytes] | None = None,
        changes: dict[str, dict] | None = None,
        refresh_responses: list[HttpResponse] | None = None,
        valid_tokens: set[str] | None = None,
    ) -> None:
        self.start_token = start_token
        self.folders = folders or {}
        self.files = files or {}
        self.media = media or {}
        self.exports = exports or {}
        self.changes = changes or {}
        self.refresh_responses = list(refresh_responses or [])
        self.valid_tokens = valid_tokens
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []
        self.refresh_forms: list[dict] = []

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.calls.append((method, url, dict(headers), body))
        parsed = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parsed.query)
        if parsed.netloc == "oauth2.googleapis.com":
            form = dict(urllib.parse.parse_qsl((body or b"").decode("utf-8")))
            self.refresh_forms.append(form)
            if self.refresh_responses:
                resp = self.refresh_responses.pop(0)
            else:
                resp = _json_resp({"access_token": "refreshed-token",
                                   "expires_in": 3600, "token_type": "Bearer"})
            if resp.status == 200 and self.valid_tokens is not None:
                data = resp.json() or {}
                if data.get("access_token"):
                    self.valid_tokens.add(str(data["access_token"]))
            return resp
        if self.valid_tokens is not None:
            auth = headers.get("Authorization", "")
            if auth not in {f"Bearer {t}" for t in self.valid_tokens}:
                return _json_resp({"error": "invalid_token"}, status=401)
        path = parsed.path
        if path == "/drive/v3/changes/startPageToken":
            return _json_resp({"startPageToken": self.start_token})
        if path == "/drive/v3/changes":
            token = (q.get("pageToken") or [""])[0]
            entry = self.changes.get(token, {
                "changes": [], "newStartPageToken": token + "-next"})
            if isinstance(entry, tuple):
                status, payload = entry
                return _json_resp(payload, status=status)
            return _json_resp(entry)
        if path == "/drive/v3/files":
            return self._list_files(q)
        m = re.fullmatch(r"/drive/v3/files/([^/]+)(/export)?", path)
        if m:
            file_id, export = m.group(1), bool(m.group(2))
            if export:
                mime = (q.get("mimeType") or [""])[0]
                data = self.exports.get((file_id, mime))
                if data is None:
                    return _json_resp({"error": {"code": 400}}, status=400)
                return HttpResponse(200, {}, data)
            if (q.get("alt") or [""])[0] == "media":
                data = self.media.get(file_id)
                if data is None:
                    return _json_resp({"error": {"code": 404}}, status=404)
                return HttpResponse(200, {}, data)
            meta = self.files.get(file_id)
            if meta is None:
                for entries in self.folders.values():
                    for entry in entries:
                        if (isinstance(entry, dict)
                                and entry.get("id") == file_id):
                            meta = entry
                            break
                    if meta is not None:
                        break
            if meta is None and file_id in self.folders:
                meta = _doc(file_id, "Folder", GOOGLE_FOLDER_MIME, parents=[])
            if meta is None and self._is_referenced_parent(file_id):
                meta = _doc(file_id, "Folder", GOOGLE_FOLDER_MIME, parents=[])
            if meta is None:
                return _json_resp({"error": {"code": 404}}, status=404)
            return _json_resp(meta)
        return _json_resp({"error": {"code": 404}}, status=404)

    def _is_referenced_parent(self, file_id: str) -> bool:
        metas = list(self.files.values())
        for entry in self.changes.values():
            if isinstance(entry, dict):
                for change in entry.get("changes") or []:
                    meta = change.get("file") if isinstance(change, dict) else None
                    if isinstance(meta, dict):
                        metas.append(meta)
        return any(file_id in (meta.get("parents") or [])
                   for meta in metas if isinstance(meta, dict))

    def _list_files(self, q: dict) -> HttpResponse:
        query = (q.get("q") or [""])[0]
        m = re.search(r"'([^']+)' in parents", query)
        entries = self.folders.get(m.group(1), []) if m else self.folders.get("*", [])
        page_size = int((q.get("pageSize") or ["100"])[0])
        token = (q.get("pageToken") or [""])[0]
        offset = int(token) if token.isdigit() else 0
        page = entries[offset:offset + page_size]
        out: dict = {"files": page}
        if offset + page_size < len(entries):
            out["nextPageToken"] = str(offset + page_size)
        return _json_resp(out)


def _scope(**extra) -> dict:
    cfg = {"folder_ids": ["folder1"], "max_files_per_sync": 25}
    cfg.update(extra)
    return cfg


def _cred(**over) -> str:
    cred = {"access_token": "tok-1", "refresh_token": "refresh-1",
            "token_type": "Bearer", "expires_at": 9_999_999_999}
    cred.update(over)
    return json.dumps(cred)


# ── 1. pure helpers / scope validation ──────────────────────────────────────


def test_canonical_urls_export_mimes_and_scope_validation() -> None:
    assert drive_file_url("abc", GOOGLE_DOCS_MIME) == \
        "https://docs.google.com/document/d/abc/edit"
    assert drive_file_url("abc", GOOGLE_SHEETS_MIME) == \
        "https://docs.google.com/spreadsheets/d/abc/edit"
    assert drive_file_url("abc", "application/pdf") == \
        "https://drive.google.com/file/d/abc/view"
    assert drive_file_url_candidates("abc")[0].startswith(
        "https://docs.google.com/document/d/abc/")
    assert export_mime_for(GOOGLE_DOCS_MIME) == "text/markdown"
    assert export_mime_for(GOOGLE_SHEETS_MIME) == "text/csv"
    assert export_mime_for("application/pdf") is None
    assert coordinate_for_file("abc") == "google_drive:file:abc"

    scope = normalize_google_drive_scope(_scope(file_ids=["doc1"],
                                                max_files_per_sync=3))
    assert scope.folder_ids == ("folder1",)
    assert scope.file_ids == ("doc1",)
    assert scope.max_files_per_sync == 3
    with pytest.raises(ValueError):
        normalize_google_drive_scope({})
    with pytest.raises(ValueError):
        normalize_google_drive_scope({"folder_ids": ["x' or trashed = false"]})
    with pytest.raises(ValueError):
        normalize_google_drive_scope(_scope(max_files_per_sync=0))
    with pytest.raises(ValueError):
        normalize_google_drive_scope(_scope(max_files_per_sync=1000))
    with pytest.raises(ValueError):
        normalize_google_drive_scope(_scope(all_files="yes"))

    url = build_google_drive_authorize_url(
        state="st", client_id="cid",
        redirect_uri="https://example.test/callback")
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert params["scope"] == ["https://www.googleapis.com/auth/drive.readonly"]
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert params["state"] == ["st"]


def test_missing_scope_is_a_permanent_error() -> None:
    connector = GoogleDriveConnector(config={})
    connector._transport = FakeDrive()  # never called: scope fails first
    with pytest.raises(SyncPermanentError) as exc:
        connector.poll(connector={"config": {}}, cursor=None,
                       credential=_cred())
    assert exc.value.args[0] == "google_drive_scope_not_configured"


# ── 2. token refresh ─────────────────────────────────────────────────────────


def test_token_refresh_renews_expired_access_token(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "csec")
    assert credential_expired({"expires_at": 10}, now=100) is True
    assert credential_expired({"expires_at": 1000}, now=100) is False
    assert credential_expired({}, now=100) is False

    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nWe ship on Friday."},
        valid_tokens=set(),
    )
    # pre-seed the token the refresh response will mint
    drive.refresh_responses = [
        _json_resp({"access_token": "fresh-token", "expires_in": 3600,
                    "token_type": "Bearer"})]
    connector = GoogleDriveConnector(
        transport=drive, clock=lambda: 1000.0,
        client_id="cid", client_secret="csec")
    batch = connector.poll(
        connector={"config": _scope()}, cursor=None,
        credential=_cred(access_token="expired-token", expires_at=1),
    )
    assert drive.refresh_forms and drive.refresh_forms[0]["grant_type"] == "refresh_token"
    assert drive.refresh_forms[0]["refresh_token"] == "refresh-1"
    assert batch.refreshed_credential
    refreshed = json.loads(batch.refreshed_credential)
    assert refreshed["access_token"] == "fresh-token"
    assert refreshed["expires_at"] == 4600.0
    assert len(batch.items) == 1
    assert batch.items[0].source_url == \
        "https://docs.google.com/document/d/doc1/edit"
    assert "We ship on Friday." in batch.items[0].content

    # invalid_grant maps to a bounded auth error
    bad = FakeDrive(refresh_responses=[
        _json_resp({"error": "invalid_grant"}, status=400)])
    with pytest.raises(GoogleDriveAuthError) as exc:
        refresh_google_access_token(
            {"refresh_token": "r"}, transport=bad, clock=lambda: 1.0,
            client_id="cid", client_secret="csec")
    assert exc.value.reason == "google_drive_refresh_token_invalid"

    # a revoked refresh token becomes a permanent sync error (no retry loop)
    bad2 = FakeDrive(refresh_responses=[
        _json_resp({"error": "invalid_grant"}, status=400)])
    connector_bad = GoogleDriveConnector(
        transport=bad2, client_id="cid", client_secret="csec")
    with pytest.raises(SyncPermanentError) as exc2:
        connector_bad.poll(
            connector={"config": _scope()}, cursor=None,
            credential=_cred(expires_at=1),
        )
    assert exc2.value.args[0] == "google_drive_refresh_token_invalid"


def test_transient_refresh_failure_is_retryable(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "csec")
    drive = FakeDrive(refresh_responses=[
        _json_resp({"error": "backendError"}, status=503)])
    connector = GoogleDriveConnector(
        transport=drive, client_id="cid", client_secret="csec")
    with pytest.raises(SyncRetryableError) as exc:
        connector.poll(
            connector={"config": _scope()}, cursor=None,
            credential=_cred(expires_at=1),
        )
    assert exc.value.args[0] == "google_drive_token_endpoint_unavailable"

    truncated = FakeDrive(refresh_responses=[HttpResponse(200, {}, b"{bad")])
    with pytest.raises(GoogleDriveAuthTransientError) as exc2:
        refresh_google_access_token(
            {"refresh_token": "r"}, transport=truncated, clock=lambda: 1.0,
            client_id="cid", client_secret="csec")
    assert exc2.value.args[0] == "google_drive_token_response_invalid"


def test_numeric_page_tokens_survive_cursor_pii_gate() -> None:
    from tortoise.connectors.analytic_base import _refuse_pii_in_cursor

    numeric_start = "1234567890123456789"
    numeric_next = "2234567890123456789"
    drive = FakeDrive(
        start_token=numeric_start,
        folders={"folder1": []},
        changes={numeric_start: {
            "changes": [], "newStartPageToken": numeric_next}},
    )
    connector = GoogleDriveConnector(transport=drive)
    first = connector.poll(
        connector={"config": _scope()}, cursor=None, credential=_cred())
    _refuse_pii_in_cursor(first.next_cursor)  # must not raise
    stored = json.dumps(first.next_cursor)
    assert numeric_start not in stored
    second = connector.poll(
        connector={"config": _scope()}, cursor=first.next_cursor,
        credential=_cred())
    assert second.next_cursor["stage"] == "changes"
    assert numeric_next not in json.dumps(second.next_cursor)
    assert any("pageToken=" + numeric_start in c[1]
               for c in drive.calls if "/changes?" in c[1])


def test_401_refresh_retry_and_410_cursor_recovery(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "csec")
    drive = FakeDrive(
        folders={"folder1": []},
        valid_tokens={"some-other-token"},
        refresh_responses=[_json_resp({
            "access_token": "fresh-401", "expires_in": 3600,
            "token_type": "Bearer"})],
    )
    connector = GoogleDriveConnector(
        transport=drive, clock=lambda: 1000.0,
        client_id="cid", client_secret="csec")
    batch = connector.poll(
        connector={"config": _scope()}, cursor=None,
        credential=_cred(access_token="stale-token"),
    )
    assert batch.refreshed_credential
    assert json.loads(batch.refreshed_credential)["access_token"] == "fresh-401"
    assert batch.next_cursor["stage"] == "changes"

    expired = FakeDrive(
        start_token="new-start",
        folders={"folder1": []},
        changes={"tok-old": (410, {"error": {"code": 410}})},
    )
    connector2 = GoogleDriveConnector(transport=expired)
    batch2 = connector2.poll(
        connector={"config": _scope()},
        cursor=encode_drive_cursor(
            {"stage": "changes", "page_token": "tok-old"}),
        credential=_cred())
    assert batch2.metrics["changes_token_expired"] == 1
    assert decode_drive_cursor(batch2.next_cursor)["stage"] == "listing"
    assert decode_drive_cursor(batch2.next_cursor)["start_token"] == "new-start"

    with pytest.raises(SyncPermanentError):
        connector2.poll(connector={"config": _scope()},
                        cursor={"stage": "changes", "page_token": "raw"},
                        credential=_cred())


# ── 3. scoping / recursion / pagination / bounds ────────────────────────────


def test_folder_scope_recurses_paginates_and_skips_bounded_files() -> None:
    subfolder = {"id": "sub1", "name": "Sub", "mimeType": GOOGLE_FOLDER_MIME,
                 "parents": ["folder1"]}
    good_doc = _doc("doc1", "Good", parents=["folder1"])
    excluded = _doc("doc2", "Excluded", parents=["folder1"])
    unsupported = _doc("zip1", "Archive", "application/zip",
                       parents=["folder1"])
    oversized = _doc("pdf1", "Huge", "application/pdf", parents=["folder1"],
                     size=99_000_000)
    nested = _doc("md1", "Notes", "text/markdown", parents=["sub1"])
    out_of_scope = _doc("other1", "Other", parents=["elsewhere"])
    drive = FakeDrive(
        folders={
            "folder1": [subfolder, good_doc, excluded, unsupported, oversized],
            "sub1": [nested],
            "elsewhere": [out_of_scope],
        },
        files={},
        media={"md1": b"# Notes\n\nNested markdown content."},
        exports={("doc1", "text/markdown"): b"# Good\n\nDoc body."},
    )
    connector = GoogleDriveConnector(transport=drive)
    config = _scope(exclude_file_ids=["doc2"], max_files_per_sync=2)
    cursor = None
    items = []
    skips = {}
    for _ in range(6):
        batch = connector.poll(connector={"config": config}, cursor=cursor,
                               credential=_cred())
        items.extend(batch.items)
        for k, v in batch.metrics.items():
            skips[k] = skips.get(k, 0) + v
        cursor = dict(batch.next_cursor or {})
        if cursor.get("stage") == "changes":
            break
    assert [i.properties["file_id"] for i in items] == ["doc1", "doc2", "md1"]
    excluded_item = next(i for i in items if i.properties["file_id"] == "doc2")
    assert excluded_item.properties["deleted"] is True
    assert excluded_item.properties["out_of_scope"] is True
    assert skips["skipped_excluded"] == 1
    assert skips["skipped_unsupported"] == 1
    assert skips["skipped_oversized"] == 1
    assert skips["skipped_out_of_scope"] == 0  # out-of-scope folder never listed
    assert cursor["stage"] == "changes"
    assert decode_drive_cursor(cursor)["page_token"] == "start-1"
    assert any(k[1].find("/files") >= 0 for k in drive.calls)

    # explicit file_ids scope never lists folders
    drive2 = FakeDrive(files={"doc9": _doc("doc9", "Solo")},
                       exports={("doc9", "text/markdown"): b"# Solo\n\nHello."})
    connector2 = GoogleDriveConnector(transport=drive2)
    batch = connector2.poll(
        connector={"config": {"file_ids": ["doc9"]}}, cursor=None,
        credential=_cred())
    assert [i.properties["file_id"] for i in batch.items] == ["doc9"]
    assert decode_drive_cursor(batch.next_cursor) == {
        "stage": "changes", "page_token": "start-1"}


def test_folder_move_out_retires_children_and_move_in_rescans() -> None:
    sub = {"id": "sub1", "name": "Sub", "mimeType": GOOGLE_FOLDER_MIME,
           "parents": ["folder1"]}
    sub_out = {**sub, "parents": ["elsewhere"]}
    nested = _doc("md1", "Nested", "text/markdown", parents=["sub1"])
    drive = FakeDrive(
        folders={"folder1": [sub], "sub1": [nested]},
        files={
            "sub1": sub,
            "folder1": _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=[]),
            "elsewhere": _doc("elsewhere", "Out", GOOGLE_FOLDER_MIME,
                              parents=[]),
        },
        media={"md1": b"# Nested\n\nBody."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "sub1",
                    "file": sub_out, "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "sub1",
                    "file": sub, "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    connector = GoogleDriveConnector(transport=drive)
    first = connector.poll(connector={"config": _scope()}, cursor=None,
                           credential=_cred())
    assert decode_drive_cursor(first.next_cursor)["stage"] == "changes"
    moved_out = connector.poll(
        connector={"config": _scope()}, cursor=first.next_cursor,
        credential=_cred())
    assert len(moved_out.items) == 1
    assert moved_out.items[0].properties["deleted_folder"] is True
    assert moved_out.items[0].properties["folder_id"] == "sub1"
    moved_in = connector.poll(
        connector={"config": _scope()}, cursor=moved_out.next_cursor,
        credential=_cred())
    assert moved_in.metrics["folder_rescan_scheduled"] == 1
    decoded = decode_drive_cursor(moved_in.next_cursor)
    assert decoded["stage"] == "listing"
    assert decoded["start_token"] == "tok-3"


def test_ancestor_folder_change_and_file_id_scope_do_not_retire_claims(
    _sdk,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc], "clients": [folder1]},
        files={"folder1": folder1, "clients": clients, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "clients",
                    "file": {**clients, "name": "Clients renamed"},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": doc_url}).result_set
    assert chains and chains[0][0] == "folder1/clients"
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1

    # file_ids-only scope: a parent-folder change must not retire the file.
    drive2 = FakeDrive(
        files={"folder1": folder1, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "folder1",
                    "file": {**folder1, "name": "Root renamed"},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    connector = GoogleDriveConnector(transport=drive2)
    first = connector.poll(connector={"config": {"file_ids": ["doc1"]}},
                           cursor=None, credential=_cred())
    assert first.items
    second = connector.poll(connector={"config": {"file_ids": ["doc1"]}},
                            cursor=first.next_cursor, credential=_cred())
    assert second.items == ()


def test_removed_ancestor_folder_retires_scoped_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc], "clients": [folder1]},
        files={"folder1": folder1, "clients": clients, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "clients",
                    "file": {**clients, "trashed": True},
                    "removed": True, "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["clients"] = {**clients, "trashed": True}
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_moved_scope_root_restamps_chain_before_old_parent_removal(
    _sdk,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"folder1": folder1, "clients": clients, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "folder1",
                    "file": {**folder1, "parents": ["newparent"]},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "clients",
                    "file": {**clients, "trashed": True},
                    "removed": True, "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["folder1"] = {**folder1, "parents": ["newparent"]}
    for trigger in ("schedule", "schedule", "schedule"):
        assert worker.enqueue(ORG, conn_id, trigger=trigger, now=t0)["enqueued"]
        out = worker.run_one(t0)
        assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": doc_url}).result_set
    assert chains and chains[0][0] == "folder1/newparent"


def test_same_page_scope_root_move_and_old_parent_trash_keeps_claims_live(
    _sdk,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    newparent = _doc("newparent", "New", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"folder1": folder1, "clients": clients,
               "newparent": newparent, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [
                    {"changeType": "file", "fileId": "folder1",
                     "file": {**folder1, "parents": ["newparent"]},
                     "time": "2026-01-06T10:00:00Z"},
                    {"changeType": "file", "fileId": "clients",
                     "file": {**clients, "trashed": True},
                     "removed": True, "time": "2026-01-06T10:00:01Z"},
                ],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["folder1"] = {**folder1, "parents": ["newparent"]}
    drive.files["clients"] = {**clients, "trashed": True}
    for _ in range(2):
        assert worker.enqueue(
            ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
        out = worker.run_one(t0)
        assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": doc_url}).result_set
    assert chains and chains[0][0] == "folder1/newparent"


def test_later_move_after_subfolder_trash_restores_live_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=[])
    sub1 = _doc("sub1", "Sub", GOOGLE_FOLDER_MIME, parents=["folder1"])
    doc = _doc("doc1", "Plan", parents=["sub1"])
    drive = FakeDrive(
        folders={"folder1": [sub1], "sub1": [doc]},
        files={"folder1": folder1, "sub1": sub1, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "sub1",
                    "file": {**sub1, "trashed": True},
                    "removed": True, "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": {**doc, "parents": ["folder1"]},
                    "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["sub1"] = {**sub1, "trashed": True}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["doc1"] = {**doc, "parents": ["folder1"]}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1


def test_all_files_scope_trashed_folder_retires_descendant_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Folder", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"*": [doc]},
        files={"folder1": folder1, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "folder1",
                    "file": {**folder1, "trashed": True},
                    "removed": True, "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, {"all_files": True},
        {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["folder1"] = {**folder1, "trashed": True}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_file_moved_out_and_back_restores_live_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=[])
    other = _doc("other", "Other", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"folder1": folder1, "other": other, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": {**doc, "parents": ["other"]},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": {**doc, "parents": ["folder1"]},
                    "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["doc1"] = {**doc, "parents": ["other"]}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0
    drive.files["doc1"] = {**doc, "parents": ["folder1"]}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1


def test_scope_resolver_failure_does_not_retire_folder_claims(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime

    from tortoise.connectors.sync_worker import SyncPermanentError

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc], "clients": [folder1]},
        files={"folder1": folder1, "clients": clients, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "clients",
                    "file": {**clients, "trashed": True},
                    "removed": True, "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["clients"] = {**clients, "trashed": True}

    def fail_resolver(self, **kwargs):
        raise SyncPermanentError("google_drive_auth_revoked")

    monkeypatch.setattr(GoogleDriveConnector, "live_scope_file_ids",
                        fail_resolver)
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status != "done"
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1


def test_listing_all_files_skips_files_under_trashed_folder(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Folder", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"*": [doc]},
        files={"folder1": {**folder1, "trashed": True}, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={"start-1": {"changes": [], "newStartPageToken": "tok-2"}},
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, {"all_files": True},
        {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert not [c for c in drive.calls if "/export" in c[1]]
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_ancestor_above_scope_root_move_restamps_then_removal_retires(
    _sdk,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=["clients"])
    clients = _doc("clients", "Clients", GOOGLE_FOLDER_MIME, parents=[])
    newparent = _doc("newparent", "New", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"folder1": folder1, "clients": clients,
               "newparent": newparent, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "clients",
                    "file": {**clients, "parents": ["newparent"]},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "newparent",
                    "file": {**newparent, "trashed": True},
                    "removed": True, "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.files["clients"] = {**clients, "parents": ["newparent"]}
    for _ in range(2):
        assert worker.enqueue(
            ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
        assert worker.run_one(t0).status == "done"
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": doc_url}).result_set
    assert chains and "newparent" in chains[0][0]
    drive.files["newparent"] = {**newparent, "trashed": True}
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_source_scope_props_are_server_managed_and_journalled(_sdk) -> None:
    import pytest as _pytest

    source_url = "https://docs.google.com/document/d/doc1/edit"
    _sdk._create_source(source_url, "google_drive_document")
    rows = _sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.id",
        params={"u": source_url}).result_set
    source_id = rows[0][0]
    with _pytest.raises(ValueError, match="server-managed"):
        _sdk.update_knowledge(source_id, orgId="org:forged")
    _sdk._set_source_scope_props(source_id, {
        "externalCoordinate": "google_drive:file:doc1",
        "orgId": "org_test", "connectorId": "conn-1",
        "logicalSourceKey": "google_drive:conn-1",
        "admissionScope": "org:default",
    })
    props = _sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.orgId, s.externalCoordinate, "
        "s.connectorId", params={"u": source_url}).result_set[0]
    assert tuple(props) == ("org_test", "google_drive:file:doc1", "conn-1")
    with _pytest.raises(ValueError, match="server-managed"):
        _sdk.register_source(
            "https://example.com/evil", "document",
            _scope_props={"externalCoordinate": "forged", "orgId": "other"})
    point = _sdk._create_point("statement", "Ownership guard claim")
    point_id = point.get("id") or point.get("point", {}).get("id")
    assert point_id
    with _pytest.raises(ValueError, match="server-managed connector ownership"):
        _sdk.update_knowledge(
            point_id, externalCoordinate="google_drive:file:forged",
            orgId="other-org", connectorId="forged")
    with _pytest.raises(ValueError, match="server-managed connector ownership"):
        _sdk.update_knowledge(
            point_id, providerProperty_driveFolderIds="folder1",
            providerProperty_driveFolderRetired=True)
    with _pytest.raises(ValueError, match="server-managed connector ownership"):
        _sdk.create_entity(
            "object", "Forged Owner", externalCoordinate="google_drive:file:x",
            orgId="other-org", connectorId="forged")

    class _RenderingKey(str):
        def __str__(self):
            return "orgId"

    with _pytest.raises(ValueError, match="server-managed connector ownership"):
        _sdk.update_knowledge(
            point_id, **{_RenderingKey("benign"): "attacker-org"})


def test_source_scope_restamp_overwrites_previous_owner(_sdk) -> None:
    source_url = "https://docs.google.com/document/d/doc1/edit"
    _sdk._create_source(source_url, "google_drive_document")
    source_id = _sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.id",
        params={"u": source_url}).result_set[0][0]
    _sdk._set_source_scope_props(source_id, {
        "externalCoordinate": "google_drive:file:doc1",
        "orgId": "org_test", "connectorId": "old-conn",
        "logicalSourceKey": "google_drive:old-conn",
        "admissionScope": "org:default",
    })
    _sdk._set_source_scope_props(source_id, {
        "externalCoordinate": "google_drive:file:doc1",
        "orgId": "org_test", "connectorId": "new-conn",
        "logicalSourceKey": "google_drive:new-conn",
        "admissionScope": "org:default",
    })
    props = _sdk._get_proj().g.query(
        "MATCH (s:Source {url:$u}) RETURN s.connectorId, s.logicalSourceKey",
        params={"u": source_url}).result_set[0]
    assert tuple(props) == ("new-conn", "google_drive:new-conn")


def test_scope_shrink_full_listing_retires_dropped_folder_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "One", GOOGLE_FOLDER_MIME, parents=[])
    folder2 = _doc("folder2", "Two", GOOGLE_FOLDER_MIME, parents=[])
    doc_a = _doc("docA", "A", parents=["folder1"])
    doc_b = _doc("docB", "B", parents=["folder2"])
    drive = FakeDrive(
        folders={"folder1": [doc_a], "folder2": [doc_b]},
        files={"folder1": folder1, "folder2": folder2,
               "docA": doc_a, "docB": doc_b},
        exports={
            ("docA", "text/markdown"): b"# A\n\nClaim A.",
            ("docB", "text/markdown"): b"# B\n\nClaim B.",
        },
        changes={"start-1": {"changes": [], "newStartPageToken": "tok-2"}},
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, {"folder_ids": ["folder1", "folder2"]},
        {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()

    def live(url: str) -> int:
        return int(proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
            params={"u": url}).result_set[0][0])

    url_a = "https://docs.google.com/document/d/docA/edit"
    url_b = "https://docs.google.com/document/d/docB/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    assert live(url_a) == 1 and live(url_b) == 1
    row = next(c for c in cp.tables["connectors"] if c["id"] == conn_id)
    row["config"] = {"folder_ids": ["folder1"]}
    row["sync_cursor"] = None
    row["config_generation"] = 2
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert live(url_a) == 1
    assert live(url_b) == 0


def test_410_relisting_retires_files_removed_while_token_expired(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    folder1 = _doc("folder1", "Root", GOOGLE_FOLDER_MIME, parents=[])
    other = _doc("other", "Other", GOOGLE_FOLDER_MIME, parents=[])
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"folder1": folder1, "other": other, "doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nClaim body."},
        changes={"start-1": (410, {"error": {"code": 410}})},
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    # File moved out of scope while the changes token was expired.
    drive.folders["folder1"] = []
    drive.files["doc1"] = {**doc, "parents": ["other"]}
    drive.start_token = "fresh-1"
    for _ in range(2):
        assert worker.enqueue(
            ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
        out = worker.run_one(t0)
        assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_export_400_is_a_per_file_skip_not_a_dead_letter() -> None:
    doc = _doc("doc1", "Huge Doc", parents=["folder1"])
    base = FakeDrive(folders={"folder1": [doc]},
                     files={"doc1": doc})

    def export_too_large(method, url, headers, body, timeout, max_bytes):
        if "/export" in url:
            return _json_resp({"error": {
                "code": 400, "errors": [{"reason": "exportSizeLimitExceeded"}]}},
                status=400)
        return base(method, url, headers, body, timeout, max_bytes)

    connector = GoogleDriveConnector(transport=export_too_large)
    batch = connector.poll(connector={"config": _scope()}, cursor=None,
                           credential=_cred())
    assert batch.items == ()
    assert batch.metrics["skipped_unsupported"] == 1


def test_mixed_scope_explicit_file_unaffected_by_out_of_scope_folder_change(
    _sdk,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    other = _doc("other", "Other", GOOGLE_FOLDER_MIME, parents=[])
    doc9 = _doc("doc9", "Explicit", parents=["other"])
    drive = FakeDrive(
        folders={"folder1": [], "other": [doc9]},
        files={"other": other, "doc9": doc9},
        exports={("doc9", "text/markdown"): b"# Explicit\n\nExplicit body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "other",
                    "file": {**other, "name": "Other renamed"},
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, {"folder_ids": ["folder1"], "file_ids": ["doc9"]},
        {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc9/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 1
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": doc_url}).result_set
    assert chains and not chains[0][0]


def test_parsed_refusal_is_skipped_not_filed() -> None:
    scanned = _doc("scan1", "Scan", "application/pdf", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [scanned]},
        files={"scan1": scanned},
        media={"scan1": b"\x89PNG\r\n\x1a\nnot-a-real-pdf"},
    )
    connector = GoogleDriveConnector(transport=drive)
    batch = connector.poll(connector={"config": _scope()}, cursor=None,
                           credential=_cred())
    assert batch.items == ()
    assert batch.metrics["skipped_parse_refused"] == 1


# ── 4. Changes API: updated / removed / out-of-scope ────────────────────────


def test_changes_sync_filters_scope_and_advances_cursor() -> None:
    updated = _doc("doc1", "Plan", parents=["folder1"],
                   modified="2026-01-06T09:00:00Z")
    outside = _doc("doc9", "Other", parents=["other-folder"],
                   modified="2026-01-06T09:00:00Z")
    drive = FakeDrive(
        files={"doc9": outside, "other-folder": _doc(
            "other-folder", "Other", GOOGLE_FOLDER_MIME, parents=[])},
        exports={("doc1", "text/markdown"): b"# Plan\n\nUpdated body."},
        changes={
            "tok-1": {
                "changes": [
                    {"changeType": "file", "fileId": "doc1", "file": updated,
                     "time": "2026-01-06T09:00:00Z"},
                    {"changeType": "file", "fileId": "doc9", "file": outside,
                     "time": "2026-01-06T09:00:00Z"},
                    {"changeType": "file", "fileId": "rem1", "removed": True,
                     "time": "2026-01-06T09:30:00Z"},
                ],
                "nextPageToken": "tok-2",
            },
            "tok-2": {"changes": [], "newStartPageToken": "tok-new"},
        },
    )
    connector = GoogleDriveConnector(transport=drive)
    batch = connector.poll(
        connector={"config": _scope()},
        cursor=encode_drive_cursor(
            {"stage": "changes", "page_token": "tok-1"}),
        credential=_cred())
    assert [i.properties["file_id"] for i in batch.items] == [
        "doc1", "doc9", "rem1"]
    assert batch.items[0].properties["deleted"] is False
    assert batch.items[1].properties["deleted"] is True
    assert batch.items[1].properties["out_of_scope"] is True
    assert batch.items[2].properties["deleted"] is True
    assert batch.metrics["skipped_out_of_scope"] == 1
    assert batch.metrics["removed_seen"] == 1
    assert decode_drive_cursor(batch.next_cursor) == {
        "stage": "changes", "page_token": "tok-2"}

    batch2 = connector.poll(
        connector={"config": _scope()},
        cursor=dict(batch.next_cursor or {}),
        credential=_cred())
    assert batch2.items == ()
    assert decode_drive_cursor(batch2.next_cursor) == {
        "stage": "changes", "page_token": "tok-new"}


# ── 5. end-to-end: connect-shaped connector -> sync -> query/supersede ──────


@pytest.fixture(scope="module")
def _sdk(tmp_path_factory):
    from tortoise.sdk import TortoiseSDK

    store = TortoiseSDK(str(tmp_path_factory.mktemp("gdrive") / "gd.db"))
    yield store
    store.close()


@pytest.fixture(autouse=True)
def _clean_graph(_sdk, monkeypatch):
    from tests._embedded import _wipe_or

    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)
    _wipe_or(_sdk._get_proj())


def _worker_cp():
    from tests.fake_control_plane import FakeControlPlane

    return FakeControlPlane(tables={
        "organizations": [{"id": ORG, "name": "Org", "graph_name": "org_gd",
                           "graph_id": GRAPH}],
        "connectors": [],
        "connector_sync_jobs": [],
    })


def _add_connector(cp, config: dict, credential: dict) -> str:
    from tortoise.crypto import encrypt_token

    conn_id = str(uuid.uuid4())
    cp.tables["connectors"].append({
        "id": conn_id, "org_id": ORG, "source_type": "google_drive",
        "config": config, "sync_status": "idle", "sync_cursor": None,
        "credential_enc": encrypt_token(
            json.dumps(credential), org_id=ORG,
            table="connectors", column="credential_enc"),
        "config_generation": 1, "graph_id": GRAPH,
        "admission_scope": "org:default", "logical_source_key": "",
        "created_at": T0_ISO,
    })
    return conn_id


def _runner(_sdk, drive, worktree_clock):
    from tortoise.connectors.event_feed import build_connector_event_worker

    def build(cp):
        return build_connector_event_worker(
            cp, sdk_factory=lambda **_: _sdk,
            adapters={"google_drive": GoogleDriveConnector(transport=drive)},
            worker_id="w-gd", clock=lambda: worktree_clock,
        )

    return build


def test_end_to_end_change_sync_supersedes_and_removes_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Pricing Policy", parents=["folder1"],
               modified="2026-01-05T10:00:00Z")
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"doc1": doc},
        exports={("doc1", "text/markdown"): (
            b"# Pricing Policy\n\n"
            b"Enterprise pricing is annual seat billing with SSO.")},
        changes={
            "start-1": {"changes": [], "newStartPageToken": "tok-2"},
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Pricing Policy", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
            "tok-3": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "removed": True, "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-4",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1",
                       "refresh_token": "refresh-1",
                       "expires_at": 9_999_999_999})
    build = _runner(_sdk, drive, t0)
    worker = build(cp)
    proj = _sdk._get_proj()

    def run_job(trigger: str = "manual") -> dict:
        enq = worker.enqueue(ORG, conn_id, trigger=trigger, now=t0)
        assert enq.get("enqueued"), enq
        outcome = worker.run_one(t0)
        assert outcome is not None and outcome.status == "done", outcome
        return outcome

    def live_points(source_url: str) -> list[dict]:
        rows = proj.g.query(
            "MATCH (p:Point)-[r:extractedFrom]->(s:Source) "
            "WHERE s.url = $u AND coalesce(p.status,'live')='live' "
            "RETURN p.id, p.content, r.sourceVersion",
            params={"u": source_url},
        ).result_set
        return [{"id": r[0], "content": r[1], "version": r[2]} for r in rows]

    def source_props(url: str) -> dict:
        rows = proj.g.query(
            "MATCH (s:Source {url:$u}) RETURN s.contentHash, s.version, "
            "s.sourceKind, s.sourceDate", params={"u": url}).result_set
        assert rows, "expected :Source at canonical Drive URL"
        return {"content_hash": rows[0][0], "version": rows[0][1],
                "source_kind": rows[0][2], "source_date": rows[0][3]}

    doc_url = "https://docs.google.com/document/d/doc1/edit"
    # 1 — initial backup listing
    out1 = run_job()
    assert out1.items_admitted == 1 and out1.items_created >= 1
    first = live_points(doc_url)
    assert any("annual seat billing" in p["content"] for p in first)
    first_props = source_props(doc_url)
    assert first_props["source_kind"] == "google_drive_document"
    assert first_props["source_date"] == "2026-01-05"
    assert first_props["content_hash"]
    assert all(p["version"] == first_props["content_hash"] for p in first)
    cursor = next(c for c in cp.tables["connectors"]
                  if c["id"] == conn_id)["sync_cursor"]
    assert decode_drive_cursor(cursor) == {
        "stage": "changes", "page_token": "start-1"}

    # 2 — unchanged re-sync: zero duplicate points / zero new claims
    out2 = run_job("schedule")
    assert out2.items_created == 0
    assert live_points(doc_url) == first
    cursor = next(c for c in cp.tables["connectors"]
                  if c["id"] == conn_id)["sync_cursor"]
    assert decode_drive_cursor(cursor) == {
        "stage": "changes", "page_token": "tok-2"}

    # 3 — edited Google Doc: new claims live, stale claims retired
    drive.exports[("doc1", "text/markdown")] = (
        b"# Pricing Policy\n\n"
        b"Enterprise pricing is annual contract billing with SSO.")
    out3 = run_job("schedule")
    assert out3.items_admitted == 1 and out3.items_created >= 1
    second_props = source_props(doc_url)
    assert second_props["content_hash"] != first_props["content_hash"]
    second = live_points(doc_url)
    assert [p["content"] for p in second] == [
        "Enterprise pricing is annual contract billing with SSO."]
    old_ids = {p["id"] for p in first}
    assert old_ids.isdisjoint({p["id"] for p in second})
    statuses = dict(proj.g.query(
        "MATCH (p:Point) WHERE p.id IN $ids RETURN p.id, p.status",
        params={"ids": list(old_ids)}).result_set)
    assert all(statuses[pid] != "live" for pid in old_ids), statuses
    assert all(p["version"] == second_props["content_hash"] for p in second)

    # 4 — removed/trashed file retires its remaining claims
    out4 = run_job("schedule")
    assert out4.items_admitted == 1
    assert live_points(doc_url) == []
    terminal = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.id, p.status", params={"u": doc_url}).result_set
    assert terminal and all(row[1] != "live" for row in terminal)


def test_worker_persists_refreshed_credential_without_generation_bump(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime

    from tortoise.crypto import decrypt_token_for

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "csec")
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nBody."},
        valid_tokens=set(),
        refresh_responses=[_json_resp({
            "access_token": "fresh-token", "expires_in": 3600,
            "token_type": "Bearer"})],
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(),
        {"access_token": "expired", "refresh_token": "refresh-1",
         "expires_at": 1})
    worker = _runner(_sdk, drive, t0)(cp)
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    stored = next(c for c in cp.tables["connectors"] if c["id"] == conn_id)
    cred = json.loads(decrypt_token_for(
        stored["credential_enc"], org_id=ORG,
        table="connectors", column="credential_enc"))
    assert cred["access_token"] == "fresh-token"
    assert cred["refresh_token"] == "refresh-1"
    # token refresh must not fence the in-flight job's own generation
    assert stored["config_generation"] == 1


def test_in_scope_helper_and_unchanged_content_idempotency(_sdk) -> None:
    """A metadata-only change (same content) returns skipped_already_processed."""
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"],
               modified="2026-01-05T10:00:00Z")
    drive = FakeDrive(
        folders={"folder1": [doc]},
        files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nSame body."},
        changes={"start-1": {"changes": [], "newStartPageToken": "t2"}},
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    # Reset cursor to re-list the same unchanged doc (simulates a resync).
    conn = next(c for c in cp.tables["connectors"] if c["id"] == conn_id)
    conn["sync_cursor"] = None
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out.status == "done"
    assert out.items_created == 0
    assert out.items_deduped == 1
    proj = _sdk._get_proj()
    rows = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source "
        "{url:'https://docs.google.com/document/d/doc1/edit'}) "
        "RETURN count(p)").result_set
    assert int(rows[0][0]) == 1


def test_drive_points_and_source_are_erasure_scoped(_sdk) -> None:
    from datetime import UTC, datetime

    from tortoise.connectors.analytic_base import erase_customer_pii

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nErasable body."},
        changes={"start-1": {"changes": [], "newStartPageToken": "t2"}},
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    p_rows = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.id, properties(p)", params={"u": doc_url}).result_set
    assert p_rows
    point_id, p_props = p_rows[0][0], p_rows[0][1]
    for key, expected in (
        ("externalCoordinate", coordinate_for_file("doc1")),
        ("connectorId", conn_id), ("orgId", ORG),
        ("logicalSourceKey", "google_drive:" + conn_id),
        ("admissionScope", "org:default"),
    ):
        assert p_props.get(key) == expected, (key, p_props.get(key))
    s_rows = proj.g.query(
        "MATCH (s:Source {url:$u}) RETURN properties(s)",
        params={"u": doc_url}).result_set
    assert s_rows
    s_props = s_rows[0][0]
    assert s_props.get("externalCoordinate") == coordinate_for_file("doc1")
    assert s_props.get("connectorId") == conn_id
    assert s_props.get("orgId") == ORG

    report = erase_customer_pii(
        cp, sdk=_sdk, org_id=ORG, connector_id=conn_id,
        external_coordinate=coordinate_for_file("doc1"))
    assert report.tombstone_recorded is True
    assert report.graph_entities_deleted >= 2, report
    assert proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN count(p)",
        params={"id": point_id}).result_set[0][0] == 0
    assert proj.g.query(
        "MATCH (s:Source {url:$u}) RETURN count(s)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_folder_removal_and_out_of_scope_move_retire_claims(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    sub = {"id": "sub1", "name": "Sub", "mimeType": GOOGLE_FOLDER_MIME,
           "parents": ["folder1"]}
    nested = _doc("md1", "Nested", "text/markdown", parents=["sub1"])
    moved = _doc("doc2", "Moved", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [sub, moved], "sub1": [nested]},
        files={
            "sub1": sub, "folder1": _doc(
                "folder1", "Root", GOOGLE_FOLDER_MIME, parents=[]),
            "other": _doc("other", "Other", GOOGLE_FOLDER_MIME, parents=[]),
        },
        media={"md1": b"# Nested\n\nNested markdown claim."},
        exports={("doc2", "text/markdown"): b"# Moved\n\nMove claim."},
        changes={
            "start-1": {
                "changes": [
                    {"changeType": "file", "fileId": "sub1", "removed": True,
                     "time": "2026-01-06T10:00:00Z"},
                    {"changeType": "file", "fileId": "doc2",
                     "file": _doc("doc2", "Moved", parents=["other"],
                                  modified="2026-01-06T10:00:00Z"),
                     "time": "2026-01-06T10:00:00Z"},
                ],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    md_url = "https://drive.google.com/file/d/md1/view"
    doc2_url = "https://docs.google.com/document/d/doc2/edit"

    def live(url: str) -> list:
        return proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN p.id",
            params={"u": url}).result_set

    assert live(md_url) and live(doc2_url)
    # folder chain stamped on the nested file's point
    chains = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.providerProperty_driveFolderIds",
        params={"u": md_url}).result_set
    assert chains and chains[0][0] == "sub1/folder1"

    drive.files["sub1"] = {**sub, "trashed": True}
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert live(md_url) == []
    assert live(doc2_url) == []


def test_stale_claim_retirement_survives_ledger_failure_retry(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from tortoise import supabase_control as sc

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    clock = {"now": t0}
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nOld claim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"

    def live() -> list[dict]:
        rows = proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN p.id, p.content",
            params={"u": doc_url}).result_set
        return [{"id": r[0], "content": r[1]} for r in rows]

    assert worker.enqueue(ORG, conn_id, trigger="manual", now=clock["now"])[
        "enqueued"]
    assert worker.run_one(clock["now"]).status == "done"
    v1 = live()
    assert len(v1) == 1

    # Update content, then make the ledger write fail once so the retry lands
    # on the skipped_already_processed recovery path.
    drive.exports[("doc1", "text/markdown")] = b"# Plan\n\nNew claim body."
    original_ledger = sc.connector_sync_record_admitted_points
    calls = {"n": 0}

    def flaky_ledger(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient ledger outage")
        return original_ledger(*a, **k)

    monkeypatch.setattr(sc, "connector_sync_record_admitted_points",
                        flaky_ledger)
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=clock["now"])[
        "enqueued"]
    failed = worker.run_one(clock["now"])
    assert failed is not None and failed.status != "done", failed
    assert calls["n"] == 1
    # Stale v1 was retired before the ledger write; only the v2 claim remains
    # live. The retry lands on skipped_already_processed and keeps it.
    after_fail = live()
    assert len(after_fail) == 1
    assert after_fail[0]["id"] != v1[0]["id"]
    assert "New claim body." in after_fail[0]["content"]
    clock["now"] = t0 + timedelta(hours=2)
    retried = worker.run_one(clock["now"])
    assert retried is not None and retried.status == "done", retried
    assert retried.items_deduped == 1
    remaining = live()
    assert len(remaining) == 1
    assert remaining[0]["id"] == after_fail[0]["id"]


def test_crash_before_retirement_retry_retires_stale_claims(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    import tortoise.connectors.google_drive as gd
    from tortoise.connectors.sync_worker import SyncRetryableError

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    clock = {"now": t0}
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nOld claim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"

    def live() -> list[dict]:
        rows = proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN p.id, p.content",
            params={"u": doc_url}).result_set
        return [{"id": r[0], "content": r[1]} for r in rows]

    assert worker.enqueue(ORG, conn_id, trigger="manual", now=clock["now"])[
        "enqueued"]
    assert worker.run_one(clock["now"]).status == "done"
    assert len(live()) == 1
    drive.exports[("doc1", "text/markdown")] = b"# Plan\n\nNew claim body."
    original_retire = gd._retire_points
    failed = {"n": 0}

    def flaky_retire(sdk, point_ids, *, when, mark_folder_retired=False):
        if point_ids and failed["n"] == 0:
            failed["n"] = 1
            raise SyncRetryableError("transient retire failure")
        return original_retire(
            sdk, point_ids, when=when,
            mark_folder_retired=mark_folder_retired)

    monkeypatch.setattr(gd, "_retire_points", flaky_retire)
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=clock["now"])[
        "enqueued"]
    out = worker.run_one(clock["now"])
    assert out is not None and out.status != "done", out
    assert failed["n"] == 1
    clock["now"] = t0 + timedelta(hours=2)
    retried = worker.run_one(clock["now"])
    assert retried is not None and retried.status == "done", retried
    remaining = live()
    assert len(remaining) == 1
    assert "New claim body." in remaining[0]["content"]


def test_extracted_entities_and_operators_are_scoped_retired_and_erasable(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime

    from tortoise.connectors.analytic_base import erase_customer_pii

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nOld claim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    original = _sdk._ingest_document_text
    aux: dict[str, list[str]] = {"point": [], "entity": []}

    def wrapped(text, **kwargs):
        out = original(text, **kwargs)
        if out.get("status") == "extracted":
            n = len(aux["point"])
            ent = _sdk.create_entity("object", f"Acme Corp {n}")
            eid = (ent.get("id") or ent.get("node", {}).get("id")
                   or (ent.get("entity") or {}).get("id"))
            assert eid
            pt = _sdk._create_point(
                "statement", f"Aux operator claim {n}")
            pid = (pt.get("id") or pt.get("node", {}).get("id")
                   or (pt.get("point") or {}).get("id"))
            assert pid
            out = dict(out)
            out["entity_ids"] = [*(out.get("entity_ids") or []), eid]
            out["operator_ids"] = [*(out.get("operator_ids") or []), pid]
            aux["entity"].append(eid)
            aux["point"].append(pid)
        return out

    monkeypatch.setattr(_sdk, "_ingest_document_text", wrapped)
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    first = worker.run_one(t0)
    assert first is not None and first.status == "done", first
    assert len(aux["point"]) == 1 and len(aux["entity"]) == 1
    old_pid, old_eid = aux["point"][0], aux["entity"][0]
    props = proj.g.query(
        "MATCH (p:Point {id:$p}) RETURN p.externalCoordinate, p.connectorId, "
        "p.orgId", params={"p": old_pid}).result_set[0]
    assert tuple(props) == (
        "google_drive:file:doc1", conn_id, ORG)
    eprops = proj.g.query(
        "MATCH (e {id:$e}) RETURN e.externalCoordinate, e.connectorId, e.orgId",
        params={"e": old_eid}).result_set[0]
    assert tuple(eprops) == (
        "google_drive:file:doc1", conn_id, ORG)

    # Update content: old aux point retired, old minted entity retired/deleted.
    drive.exports[("doc1", "text/markdown")] = b"# Plan\n\nNew claim body."
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    old_status = proj.g.query(
        "MATCH (p:Point {id:$p}) RETURN p.status",
        params={"p": old_pid}).result_set
    assert old_status and old_status[0][0] != "live"
    assert proj.g.query(
        "MATCH (e {id:$e}) RETURN count(e)",
        params={"e": old_eid}).result_set[0][0] == 0
    new_pid, new_eid = aux["point"][-1], aux["entity"][-1]
    assert new_pid != old_pid and new_eid != old_eid
    assert proj.g.query(
        "MATCH (p:Point {id:$p}) RETURN p.status",
        params={"p": new_pid}).result_set[0][0] == "live"

    # Erasure sweep deletes the stamped entity/operator nodes too.
    report = erase_customer_pii(
        cp, sdk=_sdk, org_id=ORG, connector_id=conn_id,
        external_coordinate="google_drive:file:doc1")
    assert report.graph_entities_deleted >= 3
    assert proj.g.query(
        "MATCH (e {id:$e}) RETURN count(e)",
        params={"e": new_eid}).result_set[0][0] == 0
    assert proj.g.query(
        "MATCH (p:Point {id:$p}) RETURN count(p)",
        params={"p": new_pid}).result_set[0][0] == 0


def test_skip_recovery_does_not_claim_entity_shared_with_tenant_point(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nShared entity body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Renamed", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    original = _sdk._ingest_document_text
    state: dict[str, str] = {}

    def wrapped(text, **kwargs):
        out = original(text, **kwargs)
        if out.get("status") == "extracted" and not state:
            pid = str((out.get("point_ids") or [""])[0])
            ent = _sdk.create_entity("object", "Shared Tenant Acme")
            eid = (ent.get("node") or {}).get("id")
            assert pid and eid
            proj.g.query(
                "MATCH (p:Point {id:$p}), (e {id:$e}) "
                "MERGE (p)-[:aboutObject]->(e)",
                params={"p": pid, "e": eid})
            tenant = _sdk._create_point("statement", "Tenant-owned claim")
            tpid = tenant.get("id") or (tenant.get("node") or {}).get("id")
            assert tpid
            proj.g.query(
                "MATCH (p:Point {id:$p}), (e {id:$e}) "
                "MERGE (p)-[:aboutObject]->(e)",
                params={"p": tpid, "e": eid})
            state["entity"] = str(eid)
        return out

    monkeypatch.setattr(_sdk, "_ingest_document_text", wrapped)
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    eid = state["entity"]
    assert proj.g.query(
        "MATCH (e {id:$e}) RETURN e.connectorId, e.externalCoordinate",
        params={"e": eid}).result_set[0] == [None, None]
    assert worker.enqueue(
        ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (e {id:$e}) RETURN e.connectorId, e.externalCoordinate",
        params={"e": eid}).result_set[0] == [None, None]


def test_metadata_only_rename_preserves_reused_claim(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): (
            b"# Plan\n\nAlpha claim stays.\n\nBeta claim changes.")},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-2",
            },
            "tok-2": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan renamed",
                                 parents=["folder1"],
                                 modified="2026-01-07T10:00:00Z"),
                    "time": "2026-01-07T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"

    def live() -> list[dict]:
        rows = proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN p.id, p.content",
            params={"u": doc_url}).result_set
        return [{"id": r[0], "content": r[1]} for r in rows]

    def run() -> None:
        assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)[
            "enqueued"]
        out = worker.run_one(t0)
        assert out is not None and out.status == "done", out

    run()
    assert len(live()) == 2
    # v2 edits one claim and reuses the other content-addressed point
    drive.exports[("doc1", "text/markdown")] = (
        b"# Plan\n\nAlpha claim stays.\n\nBeta claim updated.")
    run()
    v2 = live()
    assert len(v2) == 2
    alpha_id = next(p["id"] for p in v2 if "Alpha claim stays." in p["content"])
    # metadata-only rename: same contentHash -> skipped; the reused Alpha claim
    # must stay live even though its sourceVersion anchor is the v1 hash.
    run()
    v3 = live()
    assert len(v3) == 2
    assert alpha_id in {p["id"] for p in v3}


def test_stored_no_extractor_update_keeps_previous_claims(
    _sdk, monkeypatch,
) -> None:
    from datetime import UTC, datetime

    import tortoise.model_adapters as ma
    import tortoise.sdk as sdk_mod

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nOld claim body."},
        changes={
            "start-1": {
                "changes": [{
                    "changeType": "file", "fileId": "doc1",
                    "file": _doc("doc1", "Plan", parents=["folder1"],
                                 modified="2026-01-06T10:00:00Z"),
                    "time": "2026-01-06T10:00:00Z",
                }],
                "newStartPageToken": "tok-3",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"

    def live_count() -> int:
        return int(proj.g.query(
            "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
            "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
            params={"u": doc_url}).result_set[0][0])

    assert live_count() >= 1
    before = live_count()
    drive.exports[("doc1", "text/markdown")] = b"# Plan\n\nEdited body."
    monkeypatch.setattr(sdk_mod, "_session_llm_mock_enabled", lambda: False)
    monkeypatch.setattr(ma, "resolve_extractor_provider", lambda: (None, None))
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert out.items_created == 0
    assert live_count() == before


def test_duplicate_coordinate_last_change_wins(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc = _doc("doc1", "Plan", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nOld body."},
        changes={
            "start-1": {
                "changes": [
                    {"changeType": "file", "fileId": "doc1",
                     "file": _doc("doc1", "Plan", parents=["folder1"],
                                  modified="2026-01-06T10:00:00Z"),
                     "time": "2026-01-06T10:00:00Z"},
                    {"changeType": "file", "fileId": "doc1",
                     "removed": True, "time": "2026-01-06T11:00:00Z"},
                ],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_url = "https://docs.google.com/document/d/doc1/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"
    drive.exports[("doc1", "text/markdown")] = b"# Plan\n\nNew body."
    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    assert proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "WHERE coalesce(p.status,'live')='live' RETURN count(p)",
        params={"u": doc_url}).result_set[0][0] == 0


def test_cursor_encodes_active_folder_id_and_403_rate_limit_retries() -> None:
    from tortoise.connectors.analytic_base import _refuse_pii_in_cursor

    numeric_folder = "1234567890123456789"
    encoded = encode_drive_cursor({
        "stage": "listing", "start_token": "1",
        "active_folder_id": numeric_folder,
        "active_folder_page_token": None,
        "pending_file_ids": [], "pending_folders": [],
        "visited_folders": [numeric_folder],
    })
    _refuse_pii_in_cursor(encoded)
    assert numeric_folder not in json.dumps(encoded)
    decoded = decode_drive_cursor(encoded)
    assert decoded["active_folder_id"] == numeric_folder
    assert decoded["visited_folders"] == [numeric_folder]

    doc = _doc("doc1", "Plan", parents=["folder1"])
    base = FakeDrive(
        folders={"folder1": [doc]}, files={"doc1": doc},
        exports={("doc1", "text/markdown"): b"# Plan\n\nBody."})

    def rate_limited(method, url, headers, body, timeout, max_bytes):
        if "/export" in url:
            return _json_resp({"error": {
                "code": 403, "errors": [{"reason": "userRateLimitExceeded"}]}},
                status=403)
        return base(method, url, headers, body, timeout, max_bytes)

    connector = GoogleDriveConnector(transport=rate_limited)
    with pytest.raises(SyncRetryableError) as exc:
        connector.poll(connector={"config": _scope()}, cursor=None,
                       credential=_cred())
    assert exc.value.args[0] == "google_drive_export_rate_limited"


def test_shared_cross_source_claim_not_retired_or_overwritten(_sdk) -> None:
    from datetime import UTC, datetime

    t0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    doc_a = _doc("docA", "A", parents=["folder1"])
    drive = FakeDrive(
        folders={"folder1": [doc_a]},
        files={"docA": doc_a},
        exports={("docA", "text/markdown"): b"# A\n\nShared claim body."},
        changes={
            "start-1": {
                "changes": [
                    {"changeType": "file", "fileId": "docA", "removed": True,
                     "time": "2026-01-06T11:00:00Z"},
                ],
                "newStartPageToken": "tok-2",
            },
        },
    )
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    worker = _runner(_sdk, drive, t0)(cp)
    proj = _sdk._get_proj()
    doc_a_url = "https://docs.google.com/document/d/docA/edit"
    doc_b_url = "https://docs.google.com/document/d/docB/edit"
    assert worker.enqueue(ORG, conn_id, trigger="manual", now=t0)["enqueued"]
    assert worker.run_one(t0).status == "done"

    # Make the extracted point genuinely SHARED with a second Drive source
    # (content-dedup fold shape): linked from docA and docB Sources.
    _sdk._create_source(doc_b_url, "google_drive_document")
    point_rows = proj.g.query(
        "MATCH (p:Point)-[:extractedFrom]->(s:Source {url:$u}) "
        "RETURN p.id, p.externalCoordinate LIMIT 1",
        params={"u": doc_a_url}).result_set
    assert point_rows
    shared_id, original_coord = point_rows[0][0], point_rows[0][1]
    _sdk._fold_source_evidence(shared_id, [doc_a_url], [doc_b_url])
    sources = proj.g.query(
        "MATCH (p:Point {id:$id})-[:extractedFrom]->(s:Source) "
        "RETURN s.url", params={"id": shared_id}).result_set
    assert {r[0] for r in sources} == {doc_a_url, doc_b_url}

    assert worker.enqueue(ORG, conn_id, trigger="schedule", now=t0)["enqueued"]
    out = worker.run_one(t0)
    assert out is not None and out.status == "done", out
    rows = proj.g.query(
        "MATCH (p:Point {id:$id}) RETURN p.status, p.externalCoordinate",
        params={"id": shared_id}).result_set
    assert rows and rows[0][0] == "live"
    assert rows[0][1] == original_coord


def test_refreshed_credential_persist_fences_stale_generation(_sdk) -> None:
    cp = _worker_cp()
    conn_id = _add_connector(
        cp, _scope(), {"access_token": "tok-1", "expires_at": 9_999_999_999})
    row = next(c for c in cp.tables["connectors"] if c["id"] == conn_id)
    row["config_generation"] = 2
    worker = _runner(_sdk, FakeDrive(), None)(cp)
    job = SyncJob(
        job_id="job-fence", org_id=ORG, connector_id=conn_id,
        trigger="manual", idempotency_key=None, config_generation=1,
        status="running", attempt=1, max_attempts=5, lock_token="tok",
    )
    with pytest.raises(StaleSyncGenerationError):
        worker._persist_refreshed_credential(
            job, row, json.dumps({"access_token": "fresh",
                                  "expires_at": 9_999_999_999}))


# ── 6. OAuth endpoints + rotation, agent-first, manifest ────────────────────


@pytest.fixture
def oauth_flow(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from tests._http_fixtures import patched_tortoise_sdk
    from tests.fake_control_plane import FakeControlPlane
    from tortoise import hosted_api as ha
    from tortoise import supabase_control as sc

    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "gd-client-id")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "gd-client-secret")
    monkeypatch.delenv("GOOGLE_DRIVE_CALLBACK_URL", raising=False)
    cp = FakeControlPlane(tables={
        "organizations": [{
            "id": ORG, "name": "Org", "graph_name": "org_gd",
            "graph_id": GRAPH, "github_token_enc": "gh-enc-keep-me",
            "github_org": "acme",
        }],
        "graphs": [{"id": GRAPH, "org_id": ORG, "kind": "default",
                    "status": "active", "name": "org_gd"}],
        "connectors": [],
    })
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    tokens = {"value": {
        "access_token": "gd-access-1", "refresh_token": "gd-refresh-1",
        "expires_in": 3600, "token_type": "Bearer",
        "scope": "https://www.googleapis.com/auth/drive.readonly",
    }}

    async def _fake_exchange(code, redirect_uri):
        assert code == "auth-code"
        assert redirect_uri.endswith("/v1/connectors/google_drive/callback")
        return dict(tokens["value"])

    monkeypatch.setattr(ha, "_exchange_google_drive_code", _fake_exchange)
    from tortoise.hosted_api import app, get_current_org_session_ungated

    app.dependency_overrides[get_current_org_session_ungated] = \
        lambda: {"org_id": ORG}
    with patched_tortoise_sdk(str(tmp_path / "gdrive-oauth.db")):
        try:
            with TestClient(app) as tc:
                yield tc, cp, tokens
        finally:
            app.dependency_overrides.clear()


def _decrypt(row: dict) -> dict:
    from tortoise.crypto import decrypt_token_for

    raw = decrypt_token_for(row["credential_enc"], org_id=ORG,
                            table="connectors", column="credential_enc")
    return json.loads(raw)


def test_oauth_start_callback_rotates_and_preserves_github_token(oauth_flow) -> None:
    tc, cp, tokens = oauth_flow
    started = tc.post("/v1/connectors/google_drive/auth")
    assert started.status_code == 200, started.text
    body = started.json()
    params = urllib.parse.parse_qs(
        urllib.parse.urlsplit(body["auth_url"]).query)
    assert params["client_id"] == ["gd-client-id"]
    assert params["scope"] == ["https://www.googleapis.com/auth/drive.readonly"]
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert params["state"] == [body["state"]]

    done = tc.get(
        f"/v1/connectors/google_drive/callback?code=auth-code&state={body['state']}",
        follow_redirects=False)
    assert done.status_code == 302, done.text
    assert "hosted_connector=google_drive" in done.headers["location"]
    assert "status=connected" in done.headers["location"]
    listed = tc.get("/v1/connectors").json()["connectors"]
    assert len(listed) == 1
    assert listed[0]["source_type"] == "google_drive"
    assert listed[0]["graph_id"] == GRAPH
    assert "credential_enc" not in listed[0]
    stored = cp.tables["connectors"]
    assert len(stored) == 1
    cred = _decrypt(stored[0])
    assert cred["access_token"] == "gd-access-1"
    assert cred["refresh_token"] == "gd-refresh-1"
    assert cred["expires_at"] > 0
    # the org's GitHub credential is untouched by a Drive connect
    org_row = cp.tables["organizations"][0]
    assert org_row["github_token_enc"] == "gh-enc-keep-me"
    assert org_row["github_org"] == "acme"

    # scope config is applied via PATCH and survives a repeat OAuth rotation
    conn_id = stored[0]["id"]
    patched = tc.patch(f"/v1/connectors/{conn_id}",
                       json={"config": {"folder_ids": ["folder1"]}})
    assert patched.status_code == 200, patched.text
    tokens["value"] = {
        "access_token": "gd-access-2",
        "expires_in": 3600, "token_type": "Bearer",
    }
    started2 = tc.post("/v1/connectors/google_drive/auth").json()
    done2 = tc.get(
        f"/v1/connectors/google_drive/callback?code=auth-code&state={started2['state']}",
        follow_redirects=False)
    assert done2.status_code == 302
    stored = cp.tables["connectors"]
    assert len(stored) == 1 and stored[0]["id"] == conn_id
    assert stored[0]["config"] == {"folder_ids": ["folder1"]}
    rotated = _decrypt(stored[0])
    assert rotated["access_token"] == "gd-access-2"
    # A re-auth response that omits refresh_token carries the old one forward.
    assert rotated["refresh_token"] == "gd-refresh-1"

    # denial + invalid state are bounded redirects/404s
    denied = tc.get("/v1/connectors/google_drive/callback?error=access_denied",
                    follow_redirects=False)
    assert denied.status_code == 302
    assert "status=error" in denied.headers["location"]
    assert "reason=oauth_denied" in denied.headers["location"]
    assert tc.get("/v1/connectors/google_drive/callback?code=x&state=nope",
                  follow_redirects=False).status_code == 404


def test_provider_state_cannot_complete_the_github_callback(oauth_flow) -> None:
    tc, _cp, _tokens = oauth_flow
    started = tc.post("/v1/connectors/google_drive/auth").json()
    crossed = tc.get(
        f"/v1/onboarding/github/callback?code=x&state={started['state']}",
        follow_redirects=False)
    assert crossed.status_code == 404, crossed.text


def test_oauth_start_is_503_when_unconfigured(oauth_flow, monkeypatch) -> None:
    tc, _cp, _tokens = oauth_flow
    monkeypatch.delenv("GOOGLE_DRIVE_CLIENT_ID", raising=False)
    started = tc.post("/v1/connectors/google_drive/auth")
    assert started.status_code == 503, started.text


def test_oauth_start_501_in_self_host(oauth_flow, monkeypatch) -> None:
    from tortoise import supabase_control as sc

    tc, _cp, _tokens = oauth_flow
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    started = tc.post("/v1/connectors/google_drive/auth")
    assert started.status_code == 501, started.text


def test_agent_first_setup_and_manifest_activation(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_DRIVE_CLIENT_SECRET", "csec")
    from pathlib import Path

    import yaml

    import tortoise.connector_loader as cl
    import tortoise.mcp_auth as ma
    import tortoise.mcp_v2 as v2

    monkeypatch.setattr(v2, "_transport_gate", lambda: None)
    repo_root = Path(__file__).resolve().parent.parent
    manifest = yaml.safe_load(
        (repo_root / "config" / "connector_manifest.yaml").read_text(
            encoding="utf-8"))
    entry = manifest["connectors"]["google_drive"]
    assert entry["active"] is True
    assert entry["module"] == "tortoise.connectors.google_drive"
    assert entry["class"] == "GoogleDriveConnector"
    temp_manifest = tmp_path / "manifest.yaml"
    temp_manifest.write_text(yaml.safe_dump({
        "version": 1, "connectors": {"google_drive": entry}}))
    loaded = cl.load_connectors(manifest_path=temp_manifest)
    assert isinstance(loaded.get("google_drive"), GoogleDriveConnector)

    token = ma._current_org_id.set("org-agent-gd")
    try:
        out = v2.configure_workspace_source(
            source="google_drive", action="connect")
    finally:
        ma._current_org_id.reset(token)
    assert out["requires_user"] is True
    assert out["auth_url"].startswith(
        "https://accounts.google.com/o/oauth2/v2/auth?")
    assert "drive.readonly" in out["auth_url"]
    assert out.get("state")
