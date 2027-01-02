"""#18082: Notion connector tests.

Covers the scope the issue settled: recursive block→Markdown extraction,
start_cursor pagination, HTTP 429 Retry-After backoff, incremental
``last_edited_time`` cursoring, provenance mapping (sourceUrl + registered
neutral sourceKind), credential redaction, and the durable sync-worker adapter
(provenance-backed ConnectorSyncItems + cursor advance, idempotent coordinates).

DB-free, network-free: the API is either a routing fake (``_FakeNotion``) or a
monkeypatched ``urllib.request.urlopen``.
"""
from __future__ import annotations

import http.client
import io
import json
import logging
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tortoise.connectors.notion import (
    NOTION_SOURCE_KIND_DATABASE_ENTRY,
    NOTION_SOURCE_KIND_PAGE,
    NotionAPIError,
    NotionConnector,
    NotionRateLimitError,
    NotionSyncAdapter,
    _notion_timestamp_iso,
    _page_title,
    _property_value_markdown,
    blocks_to_markdown,
    rich_text_to_markdown,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── fixtures ────────────────────────────────────────────────────────────────


def _rt(text: str, **annotations) -> dict:
    ann = {
        "bold": False, "italic": False, "strikethrough": False,
        "underline": False, "code": False, "color": "default",
    }
    ann.update(annotations)
    return {"type": "text", "plain_text": text,
            "text": {"content": text, "link": None}, "annotations": ann,
            "href": None}


def _h(level: int, text: str, **extra) -> dict:
    btype = f"heading_{level}"
    return {"object": "block", "id": f"h{level}-{text[:8]}", "type": btype,
            "has_children": False, btype: {"rich_text": [_rt(text)]}, **extra}


def _para(text: str, block_id: str = "", *, has_children: bool = False, **extra) -> dict:
    return {"object": "block", "id": block_id or f"p-{text[:8]}", "type": "paragraph",
            "has_children": has_children,
            "paragraph": {"rich_text": [_rt(text)]}, **extra}


def _page(pid: str, title: str, edited: str, *, url: str | None = None,
          parent: dict | None = None, created: str = "2027-01-01T00:00:00.000Z",
          archived: bool = False, trashed: bool = False) -> dict:
    return {
        "object": "page",
        "id": pid,
        "created_time": created,
        "last_edited_time": edited,
        "archived": archived,
        "in_trash": trashed,
        "url": url or f"https://www.notion.so/{pid.replace('-', '')}",
        "parent": parent or {"type": "workspace", "workspace": True},
        "properties": {
            "title": {"id": "title", "type": "title", "title": [_rt(title)]},
        },
    }


class _FakeNotion(NotionConnector):
    """Routes ``(method, path)`` to fixture responses; records every call."""

    def __init__(self, routes: dict, **cfg):
        cfg.setdefault("api_key", "secret_notion_test_token")
        super().__init__(cfg, sleep_fn=lambda s: None, allow_env=False)
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []

    def _request(self, method: str, path: str, payload=None) -> dict:
        self.calls.append((method, path, dict(payload or {})))
        handler = self.routes.get((method, path))
        if handler is None:
            # Workspace-scope database discovery probes /search for object
            # filters; fixtures that only describe pages treat those as empty.
            flt = (payload or {}).get("filter")
            if (method == "POST" and path == "/search"
                    and isinstance(flt, dict)
                    and flt.get("value") in ("database", "data_source")):
                return _search_response([])
            # A page retrieve (the hydration GET after a list result) returns
            # the full fixture page object, like the real API does.
            if method == "GET" and path.startswith("/pages/"):
                import urllib.parse as _up
                pid = _up.unquote(path.split("/pages/", 1)[1])
                for value in self.routes.values():
                    if callable(value):
                        continue
                    results = value.get("results") if isinstance(value, dict) else None
                    pool = results if isinstance(results, list) else [value]
                    for item in pool:
                        if isinstance(item, dict) and item.get("id") == pid:
                            return dict(item)
            raise NotionAPIError(f"unrouted {method} {path}", status=404)
        result = handler(payload or {}) if callable(handler) else handler
        if isinstance(result, Exception):
            raise result
        return result


def _search_response(results, *, next_cursor=None, has_more=False) -> dict:
    return {"object": "list", "results": results,
            "has_more": has_more, "next_cursor": next_cursor}


def _block_children_response(blocks, *, next_cursor=None, has_more=False) -> dict:
    return {"object": "list", "results": blocks,
            "has_more": has_more, "next_cursor": next_cursor}


# ── block → Markdown ────────────────────────────────────────────────────────


def test_rich_text_annotations_and_links() -> None:
    md = rich_text_to_markdown([
        _rt("plain "),
        _rt("bold", bold=True),
        _rt(" code", code=True),
        {**_rt("link"), "href": "https://example.test/doc"},
    ])
    assert md == "plain **bold**` code`[link](https://example.test/doc)"


def test_blocks_to_markdown_headings_lists_todo_code() -> None:
    blocks = [
        _h(1, "Title"),
        _para("Body paragraph"),
        {"object": "block", "id": "b1", "type": "bulleted_list_item",
         "has_children": False,
         "bulleted_list_item": {"rich_text": [_rt("Bullet")]}},
        {"object": "block", "id": "b2", "type": "to_do", "has_children": False,
         "to_do": {"rich_text": [_rt("Done task")], "checked": True}},
        {"object": "block", "id": "b3", "type": "code", "has_children": False,
         "code": {"rich_text": [_rt("print(1)")], "language": "python"}},
        {"object": "block", "id": "b4", "type": "divider", "has_children": False,
         "divider": {}},
    ]
    md = blocks_to_markdown(blocks)
    assert "# Title" in md
    assert "Body paragraph" in md
    assert "- Bullet" in md
    assert "- [x] Done task" in md
    assert "```python\nprint(1)\n```" in md
    assert "---" in md


def test_blocks_to_markdown_recurses_into_toggle_children() -> None:
    children = {
        "toggle-1": [
            _para("Nested paragraph"),
            {"object": "block", "id": "bullet-1", "type": "bulleted_list_item",
             "has_children": False,
             "bulleted_list_item": {"rich_text": [_rt("Nested bullet")]}},
        ],
    }
    blocks = [
        {"object": "block", "id": "toggle-1", "type": "toggle", "has_children": True,
         "toggle": {"rich_text": [_rt("Toggle summary")]}},
    ]
    md = blocks_to_markdown(blocks, children_of=lambda bid: children.get(bid, []))
    assert "- Toggle summary" in md
    assert "  Nested paragraph" in md
    assert "  - Nested bullet" in md


def test_blocks_to_markdown_respects_max_depth() -> None:
    # chain: level0 > level1 > level2 > level3
    def block(i: int) -> dict:
        return {"object": "block", "id": f"lvl-{i}", "type": "toggle",
                "has_children": i < 3,
                "toggle": {"rich_text": [_rt(f"Level {i}")]}}

    children = {f"lvl-{i}": [block(i + 1)] for i in range(3)}
    md = blocks_to_markdown(
        [block(0)], children_of=lambda bid: children.get(bid, []), max_depth=2)
    assert "Level 0" in md
    assert "Level 1" in md
    assert "Level 2" in md       # depth 2 is the last allowed (0-based)
    assert "Level 3" not in md   # bounded — never recurses past max_depth


def test_blocks_to_markdown_cycle_guard_terminates() -> None:
    # A synced block whose child id replays the parent id must terminate, and
    # the visited guard is what stops it: without the guard the depth bound
    # would still terminate the walk, but only after re-fetching "loop" once
    # per level and repeating "Inside" at every one of them.
    fetches: list[str] = []
    blocks = [{"object": "block", "id": "loop", "type": "synced_block",
               "has_children": True, "synced_block": {}}]

    def children_of(bid: str) -> list[dict]:
        fetches.append(bid)
        return [
            {"object": "block", "id": "loop", "type": "synced_block",
             "has_children": True, "synced_block": {}},
            _para("Inside", block_id="inside-loop"),
        ]

    md = blocks_to_markdown(blocks, children_of=children_of, max_depth=50)
    # max_depth=50 is far above the loop: only the visited guard stops it.
    assert fetches == ["loop"]
    assert md.count("Inside") == 1


def test_blocks_to_markdown_table_renders_header_separator() -> None:
    rows = {
        "table-1": [
            {"object": "block", "id": "row-1", "type": "table_row", "has_children": False,
             "table_row": {"cells": [[_rt("Name")], [_rt("Owner")]]}},
            {"object": "block", "id": "row-2", "type": "table_row", "has_children": False,
             "table_row": {"cells": [[_rt("Alpha")], [_rt("Ada")]]}},
        ],
    }
    blocks = [{"object": "block", "id": "table-1", "type": "table",
               "has_children": True, "table": {"table_width": 2}}]
    md = blocks_to_markdown(blocks, children_of=lambda bid: rows.get(bid, []))
    assert "| Name | Owner |" in md
    assert "| --- | --- |" in md
    assert "| Alpha | Ada |" in md


def test_blocks_to_markdown_skips_unsupported_and_empty() -> None:
    blocks = [
        {"object": "block", "id": "u1", "type": "unsupported", "has_children": False,
         "unsupported": {}},
        {"object": "block", "id": "e1", "type": "paragraph", "has_children": False,
         "paragraph": {"rich_text": []}},
    ]
    assert blocks_to_markdown(blocks).strip() == ""


# ── pagination + cursor ─────────────────────────────────────────────────────


def test_search_pagination_follows_next_cursor() -> None:
    new = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    def search(payload):
        if payload.get("start_cursor") == "cursor-2":
            return _search_response([_page("page-2", "Second", new)])
        return _search_response(
            [_page("page-1", "First", new)], next_cursor="cursor-2", has_more=True)

    fake = _FakeNotion({
        ("POST", "/search"): search,
        ("GET", "/pages/page-1"): _page("page-1", "First", new),
        ("GET", "/pages/page-2"): _page("page-2", "Second", new),
        ("GET", "/blocks/page-1/children"): _block_children_response([_para("One")]),
        ("GET", "/blocks/page-2/children"): _block_children_response([_para("Two")]),
    }, days=7)
    events = fake.poll()
    assert {e["eventId"] for e in events} == {"notion-page-page-1", "notion-page-page-2"}
    search_calls = [
        c for c in fake.calls
        if c[1] == "/search" and (c[2].get("filter") or {}).get("value") == "page"
    ]
    assert len(search_calls) == 2
    assert search_calls[0][2]["page_size"] == 100
    assert "start_cursor" not in search_calls[0][2]
    assert search_calls[1][2]["start_cursor"] == "cursor-2"


def test_incremental_cursor_includes_last_edited_time() -> None:
    cursor_iso = "2027-01-02T10:00:00.000Z"
    newer = "2027-01-02T12:00:00.000Z"
    boundary = cursor_iso
    older = "2027-01-02T09:00:00.000Z"
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([
            _page("new-page", "New", newer),
            _page("boundary-page", "Boundary", boundary),
            _page("old-page", "Old", older),
        ]),
        ("GET", "/blocks/new-page/children"): _block_children_response([_para("Fresh")]),
        ("GET", "/blocks/boundary-page/children"): _block_children_response([]),
    }, cursor={"lastEditedTime": cursor_iso})
    events = fake.poll()
    assert [e["eventId"] for e in events] == ["notion-page-new-page", "notion-page-boundary-page"]
    # poll() is a pure read: it must NOT advance the cursor (ingest owns the
    # advance, after gate + apply succeed).
    assert fake.cursor == {"lastEditedTime": cursor_iso}


def test_ingest_advances_cursor_after_apply_only() -> None:
    cursor_iso = "2027-01-02T10:00:00.000Z"
    newer = "2027-01-02T12:00:00.000Z"

    class _Proj:
        def apply(self, ev):
            return None

    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("new-page", "New", newer)]),
        ("GET", "/blocks/new-page/children"): _block_children_response([_para("Fresh")]),
    }, cursor={"lastEditedTime": cursor_iso})
    assert fake.ingest(_Proj()) == 1
    assert fake.cursor == {"lastEditedTime": newer}
    assert [event["eventId"] for event in fake.poll()] == ["notion-page-new-page"]


class _RefusingProj:
    def apply(self, ev):
        raise RuntimeError("apply failed")


def test_ingest_does_not_advance_cursor_when_apply_fails() -> None:
    cursor_iso = "2027-01-02T10:00:00.000Z"
    newer = "2027-01-02T12:00:00.000Z"
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("new-page", "New", newer)]),
        ("GET", "/blocks/new-page/children"): _block_children_response([_para("Fresh")]),
    }, cursor={"lastEditedTime": cursor_iso})
    with pytest.raises(RuntimeError):
        fake.ingest(_RefusingProj())
    assert fake.cursor == {"lastEditedTime": cursor_iso}
    # The page is still returned on the next poll — not skipped forever.
    assert [e["eventId"] for e in fake.poll()] == ["notion-page-new-page"]


def test_poll_then_ingest_ingests_once_pipeline_sequence() -> None:
    """The manifest/pipeline sequence poll() then ingest() must not double-
    filter the batch: poll() is a pure read, ingest() re-polls and applies."""
    edited = "2027-01-02T12:00:00.000Z"
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("p1", "Page One", edited)]),
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Hi")]),
    }, days=0)

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    proj = _Proj()
    events = fake.poll()
    assert len(events) == 1
    count = fake.ingest(proj)
    assert count == 1
    assert [e["eventId"] for e in proj.applied] == ["notion-page-p1"]


def test_poll_skips_trashed_and_archived_pages() -> None:
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([
            _page("trashed", "Trash", edited, trashed=True),
            _page("archived", "Archived", edited, archived=True),
            _page("live", "Live", edited),
        ]),
        ("GET", "/blocks/live/children"): _block_children_response([_para("Body")]),
    }, days=7)
    events = fake.poll()
    assert [e["eventId"] for e in events] == ["notion-page-live"]


def test_poll_without_api_key_returns_empty() -> None:
    fake = NotionConnector(config={"api_key": ""}, allow_env=False)
    assert fake.poll() == []


def test_incomplete_search_pagination_withholds_the_checkpoint() -> None:
    """A truncated window must not commit a cursor past the unread slice.

    The search is sorted newest-first, so the pages already read are the NEWEST
    ones. Advancing the cursor to their newest edit time would permanently skip
    the older slice still sitting behind has_more.
    """
    cursor_iso = "2027-01-02T10:00:00.000Z"
    newer = "2027-01-02T12:00:00.000Z"

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    fake = _FakeNotion({
        ("POST", "/search"): _search_response(
            [_page("new-page", "New", newer)], has_more=True, next_cursor=None),
        ("GET", "/blocks/new-page/children"): _block_children_response([_para("Fresh")]),
    }, cursor={"lastEditedTime": cursor_iso})
    proj = _Proj()
    assert fake.ingest(proj) == 1
    assert fake.cursor == {"lastEditedTime": cursor_iso}
    assert [e["eventId"] for e in proj.applied] == ["notion-page-new-page"]
    # The page comes back on the next run — nothing was skipped forever.
    assert [e["eventId"] for e in fake.poll()] == ["notion-page-new-page"]


def test_incomplete_block_tree_does_not_advance_the_cursor() -> None:
    cursor_iso = "2027-01-02T10:00:00.000Z"
    newer = "2027-01-02T12:00:00.000Z"
    page = _page("p1", "New", newer)
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([page]),
        ("GET", "/pages/p1"): page,
        ("GET", "/blocks/p1/children"): _block_children_response(
            [_para("Fresh")], has_more=True, next_cursor=None),
    }, cursor={"lastEditedTime": cursor_iso})

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    proj = _Proj()
    assert fake.ingest(proj) == 1
    assert [e["eventId"] for e in proj.applied] == ["notion-page-p1"]
    # The block tree was truncated: the cursor must stay where it was.
    assert fake.cursor == {"lastEditedTime": cursor_iso}


# ── provenance mapping ──────────────────────────────────────────────────────


def test_poll_event_carries_provenance_and_digest() -> None:
    edited = "2027-01-02T12:00:00.000Z"
    page = _page(
        "abc-123", "Quarterly Plan", edited,
        url="https://www.notion.so/Quarterly-Plan-abc123",
        parent={"type": "database_id", "database_id": "db-77"},
    )
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([page]),
        ("GET", "/blocks/abc-123/children"): _block_children_response([
            _h(1, "Quarterly Plan"),
            _para("Revenue target is 42."),
        ]),
    }, days=0)
    events = fake.poll()
    assert len(events) == 1
    ev = events[0]
    assert ev["type"] == "EventRecorded"
    assert ev["eventId"] == "notion-page-abc-123"
    assert ev["eventKind"] == "notion.page.updated"
    assert ev["subject"] == "page:notion:abc-123"
    assert ev["object"] == "Quarterly Plan"
    assert ev["sourceUrl"] == "https://www.notion.so/Quarterly-Plan-abc123"
    assert ev["sourceKind"] == NOTION_SOURCE_KIND_PAGE
    assert ev["source"] == "notion:db-77"
    assert ev["startedAt"] == "2027-01-01T00:00:00.000Z"
    assert ev["endedAt"] is None
    assert len(ev["textDigest"]) == 64

    # A body edit must move the digest (the #8010 rule).
    fake2 = _FakeNotion({
        ("POST", "/search"): _search_response([page]),
        ("GET", "/blocks/abc-123/children"): _block_children_response([
            _h(1, "Quarterly Plan"),
            _para("Revenue target is 43."),
        ]),
    }, days=0)
    ev2 = fake2.poll()[0]
    assert ev2["textDigest"] != ev["textDigest"]
    assert ev2["eventId"] == ev["eventId"]  # deterministic → idempotent merge


def test_poll_event_truncates_long_title_but_hashes_full_text() -> None:
    import hashlib

    long_title = "P" * 260
    body = "x" * 400
    edited = "2027-01-02T12:00:00.000Z"
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("p-long", long_title, edited)]),
        ("GET", "/blocks/p-long/children"): _block_children_response([_para(body)]),
    }, days=0)
    ev = fake.poll()[0]
    assert len(ev["object"]) == 200
    # The digest is over the FULL title + content, not the capped display title.
    full_text = f"# {long_title}\n\n{body}"
    assert ev["textDigest"] == hashlib.sha256(
        f"{long_title}\x00{full_text}".encode()).hexdigest()


def test_digest_covers_content_past_the_truncation_bound() -> None:

    edited = "2027-01-02T12:00:00.000Z"

    def poll_with(body: str) -> dict:
        fake = _FakeNotion({
            ("POST", "/search"): _search_response([_page("p", "T", edited)]),
            ("GET", "/blocks/p/children"): _block_children_response([_para(body)]),
        }, days=0, max_content_chars=30)
        return fake.poll()[0]

    ev_a = poll_with("A" * 500 + "first tail")
    ev_b = poll_with("A" * 500 + "second tail")
    # Both truncate to the same stored prefix...
    item = _FakeNotion({
        ("POST", "/search"): _search_response([_page("p", "T", edited)]),
        ("GET", "/blocks/p/children"): _block_children_response(
            [_para("A" * 500 + "first tail")]),
    }, days=0, max_content_chars=30).collect()[0][0]
    assert len(item.content) == 30
    # ...but the edit past the bound still moves the digest (the #8010 rule).
    assert ev_a["textDigest"] != ev_b["textDigest"]
    assert len(ev_a["textDigest"]) == 64


def test_get_block_children_pagination_uses_query_params(monkeypatch) -> None:
    """GET /blocks/{id}/children must carry start_cursor in the QUERY STRING."""
    import urllib.parse as _up

    seen: list[tuple[str, bytes | None]] = []
    responses = [
        _FakeHTTPResponse({
            "results": [_para("one")], "has_more": True,
            "next_cursor": "cursor-2",
        }),
        _FakeHTTPResponse({
            "results": [_para("two")], "has_more": False,
            "next_cursor": None,
        }),
    ]

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.data))
        return responses.pop(0)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=lambda s: None)
    blocks = conn.list_block_children("blk-1")
    assert [b["id"] for b in blocks] == ["p-one", "p-two"]
    assert len(seen) == 2
    first_url, first_data = seen[0]
    parsed = _up.urlparse(first_url)
    assert parsed.path.endswith("/v1/blocks/blk-1/children")
    assert _up.parse_qs(parsed.query).get("page_size") == ["100"]
    assert first_data is None
    second_url, second_data = seen[1]
    parsed2 = _up.urlparse(second_url)
    assert _up.parse_qs(parsed2.query).get("start_cursor") == ["cursor-2"]
    assert second_data is None


def test_post_search_still_sends_json_body(monkeypatch) -> None:
    seen: list[tuple[str, bytes | None]] = []

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.data))
        return _FakeHTTPResponse({"results": [], "has_more": False})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=lambda s: None)
    conn._request("POST", "/search", {"page_size": 100})
    assert seen[0][0].endswith("/v1/search")
    assert json.loads(seen[0][1]) == {"page_size": 100}


def test_explicit_page_auth_error_surfaces_not_swallowed() -> None:
    """A 401 on an explicit page_ids fetch must not look like an empty sync."""
    from tortoise.connectors.sync_worker import SyncRetryableError

    routes = {
        ("GET", "/pages/page-x"): NotionAPIError("unauthorized", status=401),
    }

    def factory(cfg, **kwargs):
        return _FakeNotion(routes, **cfg)

    # Both paths must surface the auth failure (not a green zero-item sync).
    conn = _FakeNotion(routes, page_ids=["page-x"])
    with pytest.raises(NotionAPIError):
        conn.poll()
    with pytest.raises(NotionAPIError):
        conn.ingest(object())
    adapter = NotionSyncAdapter(connector_factory=factory)
    with pytest.raises(SyncRetryableError):
        adapter.poll(
            connector={"id": "c", "source_type": "notion",
                      "config": {"page_ids": ["page-x"]}},
            cursor=None,
            credential="tok",
        )


def test_explicit_page_404_is_skipped() -> None:
    edited = "2027-01-02T12:00:00.000Z"
    routes = {
        ("GET", "/pages/gone"): NotionAPIError("not found", status=404),
        ("GET", "/pages/live"): _page("live", "Live", edited),
        ("GET", "/blocks/live/children"): _block_children_response([_para("Body")]),
    }
    conn = _FakeNotion(routes, page_ids=["gone", "live"], days=0)
    assert [e["eventId"] for e in conn.poll()] == ["notion-page-live"]


def test_database_item_property_edit_changes_digest() -> None:
    edited = "2027-01-02T12:00:00.000Z"

    def poll_with(status: str) -> dict:
        page = _page("row-1", "Ticket A", edited,
                     parent={"type": "database_id", "database_id": "db-1"})
        page["properties"]["Status"] = {
            "id": "st", "type": "status",
            "status": {"name": status},
        }
        fake = _FakeNotion({
            ("POST", "/data_sources/db-1/query"): _search_response([page]),
            ("GET", "/blocks/row-1/children"): _block_children_response([]),
        }, database_ids=["db-1"], days=0)
        return fake.poll()[0]

    ev_open = poll_with("Open")
    ev_done = poll_with("Done")
    assert ev_open["eventId"] == ev_done["eventId"]
    # A status edit leaves title + blocks untouched; the digest must still move.
    assert ev_open["textDigest"] != ev_done["textDigest"]


def test_database_entries_emit_database_entry_kind_with_legacy_fallback() -> None:
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    def ds_query(payload):
        # 2026-12-01 data-sources endpoint rejects with 404 on a legacy id.
        raise NotionAPIError("not found", status=404)

    db_entry = _page(
        "row-1", "Ticket A", edited,
        parent={"type": "database_id", "database_id": "db-1"},
    )
    fake = _FakeNotion({
        ("POST", "/data_sources/db-1/query"): ds_query,
        ("POST", "/databases/db-1/query"): _search_response([db_entry]),
        ("GET", "/blocks/row-1/children"): _block_children_response([
            _para("Ticket body"),
        ]),
    }, database_ids=["db-1"], cursor={"lastEditedTime": "2027-01-01T00:00:00.000Z"})
    events = fake.poll()
    assert len(events) == 1
    assert events[0]["eventId"] == "notion-page-row-1"
    assert events[0]["sourceKind"] == NOTION_SOURCE_KIND_DATABASE_ENTRY
    queried = [p for (m, p, _b) in fake.calls if p.endswith("/query")]
    assert queried == ["/data_sources/db-1/query", "/databases/db-1/query"]
    # the cursor-derived timestamp filter rides the database query payload
    first_query_body = next(
        b for (m, p, b) in fake.calls if p == "/data_sources/db-1/query")
    assert "filter" in first_query_body
    assert first_query_body["filter"]["timestamp"] == "last_edited_time"


@pytest.mark.parametrize("endpoint", ["data_sources", "databases"])
def test_database_query_uses_inclusive_edit_timestamp(endpoint: str) -> None:
    since_dt = datetime(2027, 1, 1, tzinfo=UTC)
    query_path = f"/{endpoint}/db-1/query"
    routes = {("POST", query_path): _search_response([])}
    if endpoint == "databases":
        routes[("POST", "/data_sources/db-1/query")] = NotionAPIError(
            "not found", status=404,
        )
    fake = _FakeNotion(routes, database_ids=["db-1"])

    fake._query_database_entries("db-1", since_dt)

    payload, = [
        body for method, path, body in fake.calls
        if method == "POST" and path == query_path
    ]
    assert payload["filter"] == {
        "timestamp": "last_edited_time",
        "last_edited_time": {"on_or_after": _notion_timestamp_iso(since_dt)},
    }
    assert "after" not in payload["filter"]["last_edited_time"]


def test_database_id_resolves_to_its_data_sources() -> None:
    """A configured DATABASE id is a container: rows live in its data sources.

    Under the data-sources model the two id kinds are not interchangeable, so a
    database id that is handed straight to /data_sources/{id}/query returns
    nothing. The container must be resolved to each child data source.
    """
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    parent = {"type": "database_id", "database_id": "db-container"}
    fake = _FakeNotion({
        ("GET", "/databases/db-container"): {
            "object": "database", "id": "db-container",
            "data_sources": [
                {"id": "ds-a", "name": "Tasks"},
                {"id": "ds-b", "name": "Roadmap"},
            ],
        },
        ("POST", "/data_sources/ds-a/query"): _search_response([
            _page("row-a", "Row A", edited, parent=parent),
        ]),
        ("POST", "/data_sources/ds-b/query"): _search_response([
            _page("row-b", "Row B", edited, parent=parent),
        ]),
        ("GET", "/blocks/row-a/children"): _block_children_response([_para("A")]),
        ("GET", "/blocks/row-b/children"): _block_children_response([_para("B")]),
    }, database_ids=["db-container"], days=7)
    events = fake.poll()
    assert {e["eventId"] for e in events} == {
        "notion-page-row-a", "notion-page-row-b"}
    assert all(e["sourceKind"] == NOTION_SOURCE_KIND_DATABASE_ENTRY
               for e in events)
    queried = [p for (_m, p, _b) in fake.calls if p.endswith("/query")]
    assert queried == ["/data_sources/ds-a/query", "/data_sources/ds-b/query"]


def test_workspace_scope_discovers_databases_and_pages() -> None:
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    def search(payload):
        flt = (payload.get("filter") or {}).get("value")
        if flt == "data_source":
            raise NotionAPIError("bad filter value", status=400)
        if flt == "database":
            return _search_response([{"object": "database", "id": "db-auto"}])
        return _search_response([_page("page-auto", "Auto Page", edited)])

    row_auto = _page("row-auto", "Row", edited,
                     parent={"type": "database_id", "database_id": "db-auto"})
    fake = _FakeNotion({
        ("POST", "/search"): search,
        ("POST", "/data_sources/db-auto/query"): _search_response([row_auto]),
        ("GET", "/pages/page-auto"): _page("page-auto", "Auto Page", edited),
        ("GET", "/pages/row-auto"): row_auto,
        ("GET", "/blocks/page-auto/children"): _block_children_response([_para("P")]),
        ("GET", "/blocks/row-auto/children"): _block_children_response([_para("R")]),
    }, days=7)
    events = fake.poll()
    by_id = {e["eventId"]: e for e in events}
    assert set(by_id) == {"notion-page-page-auto", "notion-page-row-auto"}
    assert by_id["notion-page-row-auto"]["sourceKind"] == NOTION_SOURCE_KIND_DATABASE_ENTRY


def test_page_content_truncates_at_max_content_chars() -> None:
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("big", "Big", edited)]),
        ("GET", "/blocks/big/children"): _block_children_response([_para("z" * 5000)]),
    }, days=7, max_content_chars=120)
    item = fake.collect()[0][0]
    assert len(item.content) == 120
    assert len(item.full_text) > 120


def test_page_content_honours_max_depth_in_recursion() -> None:
    edited = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    children = {
        "deep-root": [
            {"object": "block", "id": "d1", "type": "toggle", "has_children": True,
             "toggle": {"rich_text": [_rt("level1")]}},
        ],
        "d1": [
            {"object": "block", "id": "d2", "type": "toggle", "has_children": True,
             "toggle": {"rich_text": [_rt("level2")]}},
        ],
        "d2": [_para("Deep leaf")],
    }
    routes = {
        ("POST", "/search"): _search_response([_page("deep-root", "Deep", edited)]),
    }
    for bid, blocks in children.items():
        routes[("GET", f"/blocks/{bid}/children")] = _block_children_response(blocks)
    fake = _FakeNotion(routes, days=7, max_depth=1)
    item = fake.collect()[0][0]
    assert item.page["id"] == "deep-root"
    assert item.source_kind == NOTION_SOURCE_KIND_PAGE
    # max_depth=1: the page's own blocks plus ONE child-fetch level.
    assert "level1" in item.content
    assert "level2" in item.content
    assert "Deep leaf" not in item.content
    fetched = [p for (_m, p, _b) in fake.calls if p.endswith("/children")]
    assert "/blocks/d2/children" not in fetched


# ── 429 rate-limit backoff ──────────────────────────────────────────────────


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(status: int, headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.notion.com/v1/search", status, "err",
        hdrs=headers or {}, fp=io.BytesIO(b'{"object":"error"}'))


def test_429_honours_retry_after_header(monkeypatch) -> None:
    sleeps: list[float] = []
    calls: list[int] = []
    responses = [
        _http_error(429, {"Retry-After": "3"}),
        _FakeHTTPResponse({"results": [], "has_more": False}),
    ]

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=sleeps.append)
    out = conn._request("POST", "/search", {})
    assert out == {"results": [], "has_more": False}
    assert sleeps == [3.0]
    assert len(calls) == 2


def test_429_retry_after_is_capped_at_60_seconds(monkeypatch) -> None:
    sleeps: list[float] = []
    responses = [
        _http_error(429, {"Retry-After": "600"}),
        _FakeHTTPResponse({"results": [], "has_more": False}),
    ]

    def fake_urlopen(req, timeout=None):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=sleeps.append)
    conn._request("GET", "/pages/x")
    assert sleeps == [60.0]


def test_429_exhausted_retries_raise_rate_limit_error(monkeypatch) -> None:
    sleeps: list[float] = []

    def fake_urlopen(req, timeout=None):
        raise _http_error(429, {"Retry-After": "1"})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k", "max_retries": 2},
                           allow_env=False, sleep_fn=sleeps.append)
    with pytest.raises(NotionRateLimitError) as exc:
        conn._request("GET", "/pages/x")
    assert exc.value.status == 429
    assert sleeps == [1.0, 1.0]


def test_5xx_backs_off_exponentially_then_succeeds(monkeypatch) -> None:
    sleeps: list[float] = []
    responses = [
        _http_error(502),
        _http_error(503),
        _FakeHTTPResponse({"results": [], "has_more": False}),
    ]

    def fake_urlopen(req, timeout=None):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=sleeps.append)
    conn._request("GET", "/pages/x")
    assert sleeps == [1.0, 2.0]


def test_non_retryable_4xx_raises_api_error(monkeypatch) -> None:
    def fake_urlopen(req, timeout=None):
        raise _http_error(401)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    sleeps: list[float] = []
    conn = NotionConnector(config={"api_key": "secret_k"}, allow_env=False,
                           sleep_fn=sleeps.append)
    with pytest.raises(NotionAPIError) as exc:
        conn._request("GET", "/pages/x")
    assert exc.value.status == 401
    assert sleeps == []


def test_api_token_never_appears_in_logs_or_errors(monkeypatch, caplog) -> None:
    token = "secret_super_sensitive_notion_token"

    def fake_urlopen(req, timeout=None):
        # The Authorization header carries the token; the error message must not.
        raise _http_error(429, {"Retry-After": "1"})

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    conn = NotionConnector(config={"api_key": token, "max_retries": 1},
                           allow_env=False, sleep_fn=lambda s: None)
    with caplog.at_level(logging.DEBUG), pytest.raises(NotionRateLimitError) as exc:
        conn._request("GET", "/pages/x")
    assert token not in str(exc.value)
    for rec in caplog.records:
        assert token not in rec.getMessage()


# ── sourceKind registration ─────────────────────────────────────────────────


def test_source_kinds_registered_explicitly_neutral() -> None:
    from tortoise.pack_registry import SOURCE_TYPE_ESCAPE_HATCH, registered_source_types
    from tortoise.projection.entities import _CONNECTOR_SOURCE_KINDS
    from tortoise.record_projection import _EVENT_CONNECTOR_SOURCE_KINDS
    from tortoise.skos_kind_resolver import SOURCE_KIND_TO_CONCEPT_ID
    from tortoise.source_credibility import (
        SOURCE_KIND_DEFAULTS,
        resolve_source_tier,
    )

    for kind in (NOTION_SOURCE_KIND_PAGE, NOTION_SOURCE_KIND_DATABASE_ENTRY):
        assert kind in SOURCE_KIND_DEFAULTS
        assert SOURCE_KIND_DEFAULTS[kind] is None
        assert resolve_source_tier(kind) is None
        assert kind in _CONNECTOR_SOURCE_KINDS
        assert kind in _EVENT_CONNECTOR_SOURCE_KINDS
        assert kind in SOURCE_KIND_TO_CONCEPT_ID
        assert kind in registered_source_types()
    # notion_page is no longer merely an escape-hatch placeholder.
    assert NOTION_SOURCE_KIND_PAGE not in SOURCE_TYPE_ESCAPE_HATCH


# ── manifest + loader wiring ────────────────────────────────────────────────


def test_manifest_declares_notion_module_and_stays_inactive_by_default() -> None:
    import importlib

    import yaml

    manifest = yaml.safe_load((REPO_ROOT / "config" / "connector_manifest.yaml").read_text())
    notion = manifest["connectors"]["notion"]
    assert notion["module"] == "tortoise.connectors.notion"
    assert notion["class"] == "NotionConnector"
    # Token-first: declared but not loaded by default.
    assert notion["active"] is False
    assert "api_key" in notion["config"]
    cls = getattr(importlib.import_module(notion["module"]), notion["class"])
    assert cls is NotionConnector


def test_loader_instantiates_notion_when_active(tmp_path) -> None:
    import tortoise.connector_loader as cl

    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        "version: 1\n"
        "connectors:\n"
        "  notion:\n"
        "    name: Notion\n"
        "    module: tortoise.connectors.notion\n"
        "    class: NotionConnector\n"
        "    active: true\n"
        "    config:\n"
        "      api_key: ''\n"
        "      max_depth: 3\n"
    )
    loaded = cl.load_connectors(manifest_path=manifest)
    assert isinstance(loaded["notion"], NotionConnector)
    assert loaded["notion"].max_depth == 3


def test_env_api_key_overrides_manifest_config(monkeypatch) -> None:
    monkeypatch.setenv("NOTION_API_KEY", "secret_from_env")
    conn = NotionConnector(config={"api_key": ""})
    assert conn.api_key == "secret_from_env"
    # Tenant worker path must never pick up the process's ambient env.
    conn2 = NotionConnector(config={"api_key": ""}, allow_env=False)
    assert conn2.api_key == ""


# ── durable sync worker adapter ─────────────────────────────────────────────


def _adapter_routes() -> dict:
    new = "2027-01-02T12:00:00.000Z"
    old = "2027-01-01T08:00:00.000Z"
    return {
        ("POST", "/search"): _search_response([
            _page("page-new", "New Page", new,
                  url="https://www.notion.so/New-Page-1111",
                  parent={"type": "database_id", "database_id": "db-9"}),
            _page("page-old", "Old Page", old),
        ]),
        ("GET", "/blocks/page-new/children"): _block_children_response([
            _h(1, "New Page"), _para("Body text"),
        ]),
        ("GET", "/blocks/page-old/children"): _block_children_response([
            _para("Should be filtered by cursor"),
        ]),
    }


def test_build_connector_event_worker_registers_notion_adapter() -> None:
    """Wiring check: the durable worker's built-in adapter map carries notion."""
    from tortoise.connectors.event_feed import build_connector_event_worker

    worker = build_connector_event_worker(object())
    adapter = worker.get_adapter("notion")
    assert isinstance(adapter, NotionSyncAdapter)
    assert adapter.provider == "notion"


def test_sync_adapter_emits_provenance_items_and_advances_cursor() -> None:
    from tortoise.connectors.sync_worker import ConnectorSyncItem, SyncBatch

    def factory(cfg, **kwargs):
        return _FakeNotion(_adapter_routes(), **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    connector = {
        "id": "conn-1",
        "source_type": "notion",
        "config": {"days": 30},
    }
    batch = adapter.poll(
        connector=connector,
        cursor={"lastEditedTime": "2027-01-02T10:00:00.000Z"},
        credential="secret_tenant_token",
    )
    assert isinstance(batch, SyncBatch)
    assert len(batch.items) == 1
    item = batch.items[0]
    assert isinstance(item, ConnectorSyncItem)
    assert item.external_coordinate == "notion:page-new"
    assert item.kind == "statement"
    assert item.source_kind == NOTION_SOURCE_KIND_PAGE
    assert item.source_url == "https://www.notion.so/New-Page-1111"
    assert item.occurred_at == "2027-01-02T12:00:00.000Z"
    assert "# New Page" in item.content and "Body text" in item.content
    assert item.properties["title"] == "New Page"
    assert batch.next_cursor == {"lastEditedTime": "2027-01-02T12:00:00.000Z"}
    assert batch.metrics == {"scanned": 1, "emitted": 1}


def test_sync_adapter_coordinates_are_stable_across_replays() -> None:
    def factory(cfg, **kwargs):
        return _FakeNotion(_adapter_routes(), **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    connector = {"id": "conn-1", "source_type": "notion", "config": {"days": 30}}
    cursor = {"lastEditedTime": "2027-01-02T10:00:00.000Z"}
    first = adapter.poll(connector=connector, cursor=cursor, credential="tok")
    second = adapter.poll(connector=connector, cursor=cursor, credential="tok")
    # Non-empty on purpose: two empty batches would trivially satisfy an
    # equality-only assertion while proving nothing about coordinate stability.
    assert [i.external_coordinate for i in first.items] == ["notion:page-new"]
    assert [i.external_coordinate for i in second.items] == [
        i.external_coordinate for i in first.items]


def test_sync_adapter_withholds_the_cursor_when_the_read_is_incomplete() -> None:
    def factory(cfg, **kwargs):
        return _FakeNotion({
            ("POST", "/search"): _search_response(
                [_page("page-new", "New", "2027-01-02T12:00:00.000Z")],
                has_more=True, next_cursor=None),
            ("GET", "/blocks/page-new/children"): _block_children_response([_para("Body")]),
        }, **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    batch = adapter.poll(
        connector={"id": "c", "source_type": "notion", "config": {}},
        cursor={"lastEditedTime": "2027-01-02T10:00:00.000Z"},
        credential="tok",
    )
    assert [i.external_coordinate for i in batch.items] == ["notion:page-new"]
    # None = leave the committed cursor alone; the next run re-reads the window.
    assert batch.next_cursor is None


def test_sync_adapter_requires_a_credential() -> None:
    from tortoise.connectors.sync_worker import SyncPermanentError

    adapter = NotionSyncAdapter()
    with pytest.raises(SyncPermanentError):
        adapter.poll(
            connector={"id": "c", "source_type": "notion", "config": {}},
            cursor=None,
            credential=None,
        )
    # A plaintext api_key in connector config is NOT accepted as the credential
    # (config is returned verbatim by GET /v1/connectors; credentials live in
    # credential_enc).
    with pytest.raises(SyncPermanentError):
        adapter.poll(
            connector={"id": "c", "source_type": "notion",
                      "config": {"api_key": "plaintext_should_not_be_used"}},
            cursor=None,
            credential=None,
        )


def test_adapter_ignores_config_api_base_and_notion_version() -> None:
    seen: dict = {}

    def factory(cfg, **kwargs):
        conn = _FakeNotion(_adapter_routes(), **cfg)
        seen["api_base"] = conn.api_base
        seen["notion_version"] = conn.notion_version
        return conn

    adapter = NotionSyncAdapter(connector_factory=factory)
    adapter.poll(
        connector={"id": "c", "source_type": "notion",
                  "config": {"api_base": "https://attacker.example",
                             "notion_version": "1999-01-01"}},
        cursor=None,
        credential="tok",
    )
    assert seen["api_base"] == "https://api.notion.com/v1"
    assert seen["notion_version"] != "1999-01-01"


def test_sync_adapter_wraps_api_failures_as_retryable() -> None:
    from tortoise.connectors.sync_worker import SyncRetryableError

    def factory(cfg, **kwargs):
        return _FakeNotion(
            {("POST", "/search"): NotionAPIError("boom", status=503)}, **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    with pytest.raises(SyncRetryableError):
        adapter.poll(
            connector={"id": "c", "source_type": "notion", "config": {}},
            cursor=None,
            credential="tok",
        )


def test_sync_adapter_passes_committed_cursor_into_the_poll() -> None:
    from tortoise.connectors.sync_worker import SyncBatch

    seen: dict = {}

    def factory(cfg, **kwargs):
        seen["cursor"] = cfg.get("cursor")
        seen["api_key"] = cfg.get("api_key")
        return _FakeNotion(_adapter_routes(), **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    batch = adapter.poll(
        connector={"id": "c", "source_type": "notion", "config": {}},
        cursor={"lastEditedTime": "2027-01-02T10:00:00.000Z"},
        credential="secret_tenant_token",
    )
    assert isinstance(batch, SyncBatch)
    assert seen["cursor"] == {"lastEditedTime": "2027-01-02T10:00:00.000Z"}
    assert seen["api_key"] == "secret_tenant_token"


def test_sync_adapter_no_new_pages_returns_empty_batch() -> None:
    def factory(cfg, **kwargs):
        return _FakeNotion({
            ("POST", "/search"): _search_response([
                _page("old", "Old", "2027-01-01T08:00:00.000Z"),
            ]),
        }, **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    batch = adapter.poll(
        connector={"id": "c", "source_type": "notion", "config": {}},
        cursor={"lastEditedTime": "2027-01-02T10:00:00.000Z"},
        credential="tok",
    )
    assert batch.items == ()
    assert batch.next_cursor is None


# ── ingest() gates before apply (#9068) ─────────────────────────────────────


def test_ingest_gates_and_applies_events() -> None:
    edited = "2027-01-02T12:00:00.000Z"
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("p1", "Page One", edited)]),
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Hi")]),
    }, days=0)

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    proj = _Proj()
    count = fake.ingest(proj)
    assert count == 1
    assert proj.applied[0]["eventId"] == "notion-page-p1"
    assert proj.applied[0]["sourceKind"] == NOTION_SOURCE_KIND_PAGE


def test_ingest_refuses_an_unapproved_pack_kind_before_any_apply(monkeypatch) -> None:
    """The #9068 gate is in front of the first apply, not merely called."""
    from tortoise.sdk import UnapprovedKindNamespace

    edited = "2027-01-02T12:00:00.000Z"
    cursor_iso = "2027-01-02T10:00:00.000Z"

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []
            self.g = object()   # the approval set is pinned below

        def apply(self, ev):
            self.applied.append(ev)

    monkeypatch.setattr("tortoise.pack_state.graph_approval_namespaces",
                        lambda _g: frozenset({"dev"}))
    fake = _FakeNotion({
        ("POST", "/search"): _search_response([_page("p1", "Page One", edited)]),
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Hi")]),
    }, cursor={"lastEditedTime": cursor_iso})
    original = NotionConnector._page_to_event
    monkeypatch.setattr(
        fake, "_page_to_event",
        lambda page, **kw: {**original(fake, page, **kw),
                            "sourceKind": "marketing:notion_page"})
    proj = _Proj()
    with pytest.raises(UnapprovedKindNamespace):
        fake.ingest(proj)
    assert proj.applied == []
    assert fake.cursor == {"lastEditedTime": cursor_iso}


# ── agent-first enable path (#3540) ─────────────────────────────────────────


def test_configure_workspace_source_accepts_notion(monkeypatch) -> None:
    """`notion` answers with the token-first path — no dead ?connect= link."""
    from tortoise import mcp_v2
    from tortoise.mcp_auth import (
        _current_graph_id,
        _current_org_id,
        _transport_mode,
    )

    monkeypatch.setattr(mcp_v2, "_transport_gate", lambda: None)
    tok_mode = _transport_mode.set("http")
    tok_org = _current_org_id.set("org_test")
    tok_graph = _current_graph_id.set("graph_test")
    try:
        out = mcp_v2.configure_workspace_source(source="notion", action="connect")
    finally:
        _transport_mode.reset(tok_mode)
        _current_org_id.reset(tok_org)
        _current_graph_id.reset(tok_graph)
    assert isinstance(out, dict)
    assert out.get("source") == "notion"
    assert out.get("action") == "connect"
    assert out.get("requires_user") is True
    # The hosted connect page 501s for notion and the dashboard tile is still
    # coming-soon, so the tool must not hand out a destination that cannot work.
    assert out.get("auth_url") is None
    assert "NOTION_API_KEY" in out.get("message", "")


def test_formula_and_rollup_property_edits_change_digest() -> None:
    edited = "2027-01-02T12:00:00.000Z"

    def poll_with_formula(result: dict) -> dict:
        page = _page("row-f", "Row", edited,
                     parent={"type": "database_id", "database_id": "db-1"})
        page["properties"]["Score"] = {"id": "s", "type": "formula",
                                       "formula": result}
        page["properties"]["Total"] = {
            "id": "r", "type": "rollup",
            "rollup": {"type": "array", "array": [
                {"type": "number", "number": 3},
                {"type": "number", "number": 4},
            ]},
        }
        fake = _FakeNotion({
            ("POST", "/data_sources/db-1/query"): _search_response([page]),
            ("GET", "/blocks/row-f/children"): _block_children_response([]),
        }, database_ids=["db-1"], days=0)
        item = fake.collect()[0][0]
        return {"digest": fake._page_to_event(
            item.page, title=item.title, content=item.content,
            source_kind=item.source_kind, full_text=item.full_text)["textDigest"],
                "content": item.content}

    a = poll_with_formula({"type": "number", "number": 42, "function": "sum"})
    b = poll_with_formula({"type": "number", "number": 43, "function": "sum"})
    assert "**Score**: 42" in a["content"]
    assert "**Total**: 3, 4" in a["content"]
    assert a["digest"] != b["digest"]


def test_adapter_content_changes_for_tail_edit_past_truncation_bound() -> None:
    edited = "2027-01-02T12:00:00.000Z"

    def poll_with(body: str):
        def factory(cfg, **kwargs):
            return _FakeNotion({
                ("POST", "/search"): _search_response([_page("p", "T", edited)]),
                ("GET", "/blocks/p/children"): _block_children_response([_para(body)]),
            }, **cfg)
        adapter = NotionSyncAdapter(connector_factory=factory)
        return adapter.poll(
            connector={"id": "c", "source_type": "notion",
                       "config": {"max_content_chars": 30, "days": 0}},
            cursor=None, credential="tok")

    a = poll_with("A" * 500 + "first tail")
    b = poll_with("A" * 500 + "second tail")
    # Stored content is still bounded, but the tail edit changes the item (the
    # full-text digest rides the content so worker admission dedup sees it).
    assert a.items[0].content != b.items[0].content
    assert "full-text-digest:" in a.items[0].content


def test_tenant_config_numeric_knobs_are_clamped() -> None:
    conn = NotionConnector(config={
        "api_key": "k",
        "max_retries": 100000,
        "timeout": 99999,
        "max_pages": 10_000_000,
        "max_content_chars": 99_000_000,
        "max_depth": 1000,
        "days": 100000,
    }, allow_env=False)
    assert conn.max_retries <= 10
    assert 1.0 <= conn.timeout <= 120.0
    assert conn.max_pages <= 10_000
    assert conn.max_content_chars <= 1_000_000
    assert conn.max_depth <= 20
    assert conn.days <= 3650
    # Non-positive / non-finite timeout falls back to the default, never
    # reaches urlopen as a negative value.
    bad = NotionConnector(config={"api_key": "k", "timeout": -5}, allow_env=False)
    assert bad.timeout >= 1.0
    bad2 = NotionConnector(config={"api_key": "k", "timeout": float("inf")},
                           allow_env=False)
    assert bad2.timeout == 30.0


def test_explicit_scope_ignores_default_days_lookback() -> None:
    """An explicitly listed root older than `days` is still ingested."""
    old_edited = "2026-11-01T00:00:00.000Z"
    routes = {
        ("GET", "/pages/old-root"): _page("old-root", "Old Root", old_edited),
        ("GET", "/blocks/old-root/children"): _block_children_response([_para("Body")]),
    }
    conn = _FakeNotion(routes, page_ids=["old-root"], days=30)
    assert [e["eventId"] for e in conn.poll()] == ["notion-page-old-root"]


def test_string_page_ids_treated_as_single_id() -> None:
    conn = NotionConnector(config={"api_key": "k", "page_ids": "abc-123"},
                           allow_env=False)
    assert conn.page_ids == ["abc-123"]
    with pytest.raises(ValueError):
        NotionConnector(config={"api_key": "k", "page_ids": 123}, allow_env=False)


def test_database_query_fallback_leg_errors_surface() -> None:
    routes = {
        ("POST", "/data_sources/db-1/query"): NotionAPIError("nope", status=400),
        ("POST", "/databases/db-1/query"): NotionAPIError("bad request", status=400),
    }
    conn = _FakeNotion(routes, database_ids=["db-1"])
    with pytest.raises(NotionAPIError):
        conn.poll()


def test_database_query_missing_database_404_is_skipped() -> None:
    routes = {
        ("POST", "/data_sources/db-1/query"): NotionAPIError("nope", status=404),
        ("POST", "/databases/db-1/query"): NotionAPIError("nope", status=404),
    }
    conn = _FakeNotion(routes, database_ids=["db-1"])
    assert conn.poll() == []


def test_list_discovered_page_properties_are_hydrated_via_page_retrieve() -> None:
    """2026-12-01 list endpoints return title-only properties: a page retrieve
    must hydrate the full property set so database columns reach the content."""
    edited = "2027-01-02T12:00:00.000Z"
    title_only = _page("row-h", "Row H", edited,
                       parent={"type": "database_id", "database_id": "db-1"})
    full = _page("row-h", "Row H", edited,
                 parent={"type": "database_id", "database_id": "db-1"})
    full["properties"]["Status"] = {
        "id": "st", "type": "status", "status": {"name": "Active"}}
    fake = _FakeNotion({
        ("POST", "/data_sources/db-1/query"): _search_response([title_only]),
        ("GET", "/pages/row-h"): full,
        ("GET", "/blocks/row-h/children"): _block_children_response([]),
    }, database_ids=["db-1"])
    item = fake.collect()[0][0]
    assert "**Status**: Active" in item.content
    assert any(p == "/pages/row-h" for (_m, p, _b) in fake.calls)


def test_truncated_scan_does_not_advance_cursor() -> None:
    from tortoise.connectors.sync_worker import SyncBatch

    cursor = {"lastEditedTime": "2027-01-01T00:00:00.000Z"}

    page_1 = _page("page-1", "First", "2027-01-02T12:00:00.000Z")
    page_2 = _page("page-2", "Second", "2027-01-02T13:00:00.000Z")

    def search(payload):
        flt = (payload.get("filter") or {}).get("value")
        if flt in ("database", "data_source"):
            return _search_response([])
        if payload.get("start_cursor") == "cursor-2":
            return _search_response([page_2])
        return _search_response([page_1], next_cursor="cursor-2", has_more=True)

    routes = {
        ("POST", "/search"): search,
        ("GET", "/pages/page-1"): page_1,
        ("GET", "/pages/page-2"): page_2,
        ("GET", "/blocks/page-1/children"): _block_children_response([_para("One")]),
        ("GET", "/blocks/page-2/children"): _block_children_response([_para("Two")]),
    }

    def factory(cfg, **kwargs):
        return _FakeNotion(routes, **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    batch = adapter.poll(
        connector={"id": "c", "source_type": "notion", "config": {"max_pages": 1}},
        cursor=cursor,
        credential="tok",
    )
    assert isinstance(batch, SyncBatch)
    assert batch.next_cursor is None
    assert batch.metrics.get("truncated") == 1

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    fake = _FakeNotion(routes, max_pages=1, cursor=cursor)
    proj = _Proj()
    assert fake.ingest(proj) == 1
    # Truncated scan: the cursor must stay where it was.
    assert fake.cursor == cursor


def test_scope_id_lists_dedupe_and_cap() -> None:
    from tortoise.connectors.sync_worker import SyncPermanentError

    conn = NotionConnector(config={"api_key": "k", "page_ids": ["a", "a", "b"]},
                           allow_env=False)
    assert conn.page_ids == ["a", "b"]
    with pytest.raises(ValueError):
        NotionConnector(
            config={"api_key": "k", "page_ids": [f"p{i}" for i in range(501)]},
            allow_env=False)
    adapter = NotionSyncAdapter()
    with pytest.raises(SyncPermanentError):
        adapter.poll(
            connector={"id": "c", "source_type": "notion",
                       "config": {"page_ids": [f"p{i}" for i in range(501)]}},
            cursor=None,
            credential="tok",
        )


def test_catalogue_connect_url_keeps_the_graph_query_parameter(monkeypatch) -> None:
    """A graph-scoped workspace URL already has a query — join with '&'."""
    from tortoise import mcp_v2
    from tortoise.mcp_auth import (
        _current_graph_id,
        _current_org_id,
        _transport_mode,
    )

    monkeypatch.setattr(mcp_v2, "_transport_gate", lambda: None)
    tok_mode = _transport_mode.set("http")
    tok_org = _current_org_id.set("org_test")
    tok_graph = _current_graph_id.set("graph_test")
    try:
        out = mcp_v2.configure_workspace_source(source="slack", action="connect")
    finally:
        _transport_mode.reset(tok_mode)
        _current_org_id.reset(tok_org)
        _current_graph_id.reset(tok_graph)
    url = out.get("auth_url") or ""
    assert url.endswith("&connect=slack")
    assert url.count("?") == 1 and "graph=graph_test" in url


def test_incomplete_query_result_status_holds_cursor() -> None:
    """Notion answers 200 with `request_status.incomplete_*` at its result cap.

    Reading only `results` would checkpoint the newest edit seen in a PARTIAL
    result set and skip everything behind it forever.
    """
    edited = "2027-01-02T12:00:00.000Z"
    capped = _search_response([_page("p1", "Page One", edited)])
    capped["request_status"] = {"type": "incomplete",
                                "incomplete_reason": "query_result_limit_reached"}

    class _Proj:
        def __init__(self):
            self.applied: list[dict] = []

        def apply(self, ev):
            self.applied.append(ev)

    fake = _FakeNotion({
        ("POST", "/search"): capped,
        ("GET", "/pages/p1"): _page("p1", "Page One", edited),
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Hi")]),
    }, days=0)
    assert fake.ingest(_Proj()) == 1
    assert fake.cursor is None


def test_adapter_ignores_config_cursor_in_favour_of_committed_cursor() -> None:
    """A tenant-supplied `config.cursor` must never filter the worker poll."""
    edited = "2027-01-02T12:00:00.000Z"

    def factory(cfg, **kwargs):
        return _FakeNotion({
            ("POST", "/search"): _search_response([_page("p1", "Page", edited)]),
            ("GET", "/pages/p1"): _page("p1", "Page", edited),
            ("GET", "/blocks/p1/children"): _block_children_response([_para("Body")]),
        }, **cfg)

    adapter = NotionSyncAdapter(connector_factory=factory)
    # config carries a future-dated cursor; the worker has NO committed cursor.
    batch = adapter.poll(
        connector={"id": "c", "source_type": "notion",
                   "config": {"days": 0,
                              "cursor": {"lastEditedTime": "2999-01-01T00:00:00.000Z"}}},
        cursor=None,
        credential="tok",
    )
    assert len(batch.items) == 1
    assert batch.items[0].external_coordinate == "notion:p1"


def test_workspace_database_search_fallback_errors_surface() -> None:
    """Only the FIRST (data_source) search leg may fall back on 400/404.

    A failing fallback leg must surface: swallowing it would silently omit
    every database item while the page search still succeeds, so the fixture
    makes the page leg succeed — a build that swallows the fallback leg returns
    that page instead of raising, which this guard rejects.
    """
    page = _page("p1", "Page", "2027-01-02T12:00:00.000Z")

    def search(payload):
        flt = (payload.get("filter") or {}).get("value")
        if flt == "data_source":
            raise NotionAPIError("unknown filter value", status=400)
        if flt == "database":
            raise NotionAPIError("rejected", status=400)
        return _search_response([page])

    fake = _FakeNotion({
        ("POST", "/search"): search,
        ("GET", "/pages/p1"): page,
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Body")]),
    }, days=0)
    with pytest.raises(NotionAPIError):
        fake.poll()


def test_workspace_database_search_404_fallback_returns_pages_only() -> None:
    edited = "2027-01-02T12:00:00.000Z"
    page = _page("p1", "Page", edited)

    def search(payload):
        flt = (payload.get("filter") or {}).get("value")
        if flt in ("database", "data_source"):
            raise NotionAPIError("not found", status=404)
        return _search_response([page])

    fake = _FakeNotion({
        ("POST", "/search"): search,
        ("GET", "/pages/p1"): page,
        ("GET", "/blocks/p1/children"): _block_children_response([_para("Body")]),
    }, days=0)
    assert [e["eventId"] for e in fake.poll()] == ["notion-page-p1"]


def test_skos_legacy_kind_map_migration_covers_notion_kinds() -> None:
    """The DB-trigger SKOS map must carry the same Notion source kinds."""
    latest = None
    for path in sorted((REPO_ROOT / "supabase" / "migrations").glob("*.sql")):
        text = path.read_text()
        if "CREATE OR REPLACE FUNCTION public._skos_resolve_legacy()" in text:
            latest = (path, text)
    assert latest is not None
    _path, sql = latest
    assert "WHEN 'notion_page' THEN 'core:sourceTypes:core:notion_page'" in sql
    assert ("WHEN 'notion_database_entry' THEN "
            "'core:sourceTypes:core:notion_database_entry'") in sql


def test_signed_notion_file_url_signature_does_not_change_digest() -> None:
    """A rotating signed S3 URL on an unchanged page must not mint a new version."""
    edited = "2027-01-02T12:00:00.000Z"

    def poll_with(signature: str) -> dict:
        image_block = {
            "object": "block", "id": "img-1", "type": "image",
            "has_children": False,
            "image": {"type": "file", "file": {
                "url": f"https://prod-files-secure.s3.amazonaws.com/x/pic.png"
                       f"?X-Amz-Signature={signature}&expiry_time=1234",
            }},
        }
        fake = _FakeNotion({
            ("POST", "/search"): _search_response([_page("p-img", "Pic", edited)]),
            ("GET", "/pages/p-img"): _page("p-img", "Pic", edited),
            ("GET", "/blocks/p-img/children"): _block_children_response([image_block]),
        }, days=0)
        return fake.poll()[0]

    ev_a = poll_with("aaa111")
    ev_b = poll_with("bbb222")
    assert ev_a["textDigest"] == ev_b["textDigest"]

    # An external image URL is stable and kept whole.
    block = {"object": "block", "id": "img-2", "type": "image",
             "has_children": False,
             "image": {"type": "external",
                       "external": {"url": "https://cdn.example/pic.png?v=2"}}}
    from tortoise.connectors.notion import blocks_to_markdown as _b2m
    md = _b2m([block])
    assert "https://cdn.example/pic.png?v=2" in md


def test_adapter_content_stable_for_signed_file_url_rotation() -> None:
    edited = "2027-01-02T12:00:00.000Z"

    def poll_with(signature: str):
        image_block = {
            "object": "block", "id": "img-1", "type": "image",
            "has_children": False,
            "image": {"type": "file", "file": {
                "url": f"https://prod-files-secure.s3.amazonaws.com/x/pic.png"
                       f"?X-Amz-Signature={signature}",
            }},
        }

        def factory(cfg, **kwargs):
            return _FakeNotion({
                ("POST", "/search"): _search_response([_page("p-img", "Pic", edited)]),
                ("GET", "/pages/p-img"): _page("p-img", "Pic", edited),
                ("GET", "/blocks/p-img/children"): _block_children_response([image_block]),
            }, **cfg)

        adapter = NotionSyncAdapter(connector_factory=factory)
        return adapter.poll(
            connector={"id": "c", "source_type": "notion", "config": {"days": 0}},
            cursor=None, credential="tok")

    a = poll_with("aaa111")
    b = poll_with("bbb222")
    assert a.items[0].content == b.items[0].content


def test_workspace_root_pages_have_distinct_source_keys() -> None:
    conn = NotionConnector(allow_env=False)
    for page_id in ("first", "second"):
        event = conn._page_to_event(
            {"id": page_id, "parent": {"type": "workspace", "workspace": True}},
            title="Root page",
            content="",
            source_kind=NOTION_SOURCE_KIND_PAGE,
        )
        assert event["source"] == f"notion:page:{page_id}"


@pytest.mark.parametrize("kind", ["select", "status", "multi_select", "people", "relation", "files"])
def test_malformed_property_value_is_ignored(kind: str) -> None:
    assert _property_value_markdown({"type": kind, kind: 17}) == ""


@pytest.mark.parametrize("kind", ["formula", "rollup"])
def test_malformed_array_property_value_is_ignored(kind: str) -> None:
    assert _property_value_markdown(
        {"type": kind, kind: {"type": "array", "array": 17}},
    ) == ""


def test_malformed_rich_text_segment_is_ignored() -> None:
    assert rich_text_to_markdown([{"text": 17}]) == ""
    assert _page_title({
        "properties": {"title": {"type": "title", "title": [{"text": 17}]}},
    }) == ""


def test_multi_select_skips_malformed_entries() -> None:
    assert _property_value_markdown({
        "type": "multi_select",
        "multi_select": [17, {"name": "Valid"}],
    }) == "Valid"


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b"partial"), http.client.BadStatusLine("")])
def test_http_protocol_error_retries_and_surfaces_as_notion_error(monkeypatch, error) -> None:
    sleeps: list[float] = []

    def fail_request(*args, **kwargs):
        raise error

    monkeypatch.setattr("urllib.request.urlopen", fail_request)
    conn = NotionConnector(config={"api_key": "test", "max_retries": 2}, allow_env=False,
                           sleep_fn=sleeps.append)
    with pytest.raises(NotionAPIError, match=type(error).__name__):
        conn._request("GET", "/pages/x")
    assert sleeps == [1.0, 2.0]


def test_constructor_still_accepts_legacy_api_parameter() -> None:
    sentinel = object()
    conn = NotionConnector(api=sentinel, allow_env=False)
    assert conn.api_base
    assert not any(value is sentinel for value in vars(conn).values())
