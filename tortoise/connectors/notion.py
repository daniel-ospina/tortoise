"""#18082: Notion connector — pages, blocks, and database items → Tortoise.

Polls the Notion API (``/v1/search``, ``/v1/pages``, ``/v1/blocks``,
``/v1/data_sources``) for pages and database items, renders each page's block
tree to Markdown, and emits either:

* ``EventRecorded`` dicts (the manifest/loader path, like ``linear.py`` and
  ``slack.py``) with a real Notion permalink as ``sourceUrl`` so the projection
  choke point materializes a ``(Source)-[:references]->(Event)`` pair; or
* :class:`ConnectorSyncItem`s through :class:`NotionSyncAdapter` for the durable
  ``#2639`` schedule/claim/complete sync worker — provenance arrives as the
  bundle's ``sources[]`` row and each item carries the page id as its durable
  ``external_coordinate`` (repeat sync dedups on it).

Auth is the Notion Internal Integration token (``NOTION_API_KEY`` env var in the
manifest path, the connector's decrypted credential in the worker path) — the
token-first pattern the issue's scope settled on, matching ``LinearConnector``.
The hosted Notion Public OAuth2 flow is a follow-up: ``/v1/connectors/notion/auth``
answers 501 "not implemented yet" for every known source type without a flow.

Rate limits (Notion docs: 3 req/s average, 180 req/min on non-Business plans):
HTTP 429 carries ``Retry-After`` (at most 60 s). We honour it, capped at 60 s,
with bounded retries; 5xx/transport failures back off exponentially. The token
is never logged and never placed in an exception message.
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "NOTION_API_KEY_ENV",
    "NOTION_SOURCE_KIND_DATABASE_ENTRY",
    "NOTION_SOURCE_KIND_PAGE",
    "CollectedPage",
    "NotionAPIError",
    "NotionConnector",
    "NotionRateLimitError",
    "NotionSyncAdapter",
    "blocks_to_markdown",
    "rich_text_to_markdown",
]

NOTION_API_KEY_ENV = "NOTION_API_KEY"

_NOTION_API_BASE = "https://api.notion.com/v1"
# Pinned API version: 2026-12-01 is the data-sources model (databases carry
# data sources; rows are queried through /v1/data_sources/{id}/query with a
# /v1/databases/{id}/query fallback for older workspaces).
_NOTION_VERSION = "2026-12-01"
_MAX_PAGE_SIZE = 100
_DEFAULT_MAX_DEPTH = 5
_DEFAULT_MAX_RETRIES = 4
_DEFAULT_MAX_CONTENT_CHARS = 100_000
_DEFAULT_MAX_PAGES = 1_000
# Retry-After from Notion is "at most 60 seconds" (Request limits docs).
_MAX_RETRY_AFTER_SECONDS = 60.0
_TRANSPORT_BACKOFF_CAP_SECONDS = 30.0

NOTION_SOURCE_KIND_PAGE = "notion_page"
NOTION_SOURCE_KIND_DATABASE_ENTRY = "notion_database_entry"


class NotionAPIError(RuntimeError):
    """A Notion API call failed. ``status`` is the HTTP status (0 = transport)."""

    def __init__(self, message: str, *, status: int = 0):
        super().__init__(message)
        self.status = status


class NotionRateLimitError(NotionAPIError):
    """Notion kept returning HTTP 429 after the retry budget was spent."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017
    return parsed.astimezone(timezone.utc)  # noqa: UP017


def _notion_timestamp_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: UP017


def _retry_after_seconds(headers: Any) -> float | None:
    """Parse a Retry-After header as seconds; None when absent/unreadable."""
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


# ── Rich text + block → Markdown ────────────────────────────────────────────


def rich_text_to_markdown(rich_text: Any) -> str:
    """Render a Notion rich_text array to Markdown with inline annotations."""
    if not isinstance(rich_text, list):
        return ""
    parts: list[str] = []
    for segment in rich_text:
        if not isinstance(segment, dict):
            continue
        raw_text = segment.get("text")
        text_data = raw_text if isinstance(raw_text, Mapping) else {}
        text = segment.get("plain_text")
        if text is None:
            text = text_data.get("content") or ""
        text = str(text)
        if not text:
            continue
        annotations = segment.get("annotations")
        if isinstance(annotations, dict):
            if annotations.get("code"):
                text = f"`{text}`"
            if annotations.get("bold"):
                text = f"**{text}**"
            if annotations.get("italic"):
                text = f"*{text}*"
            if annotations.get("strikethrough"):
                text = f"~~{text}~~"
        href = segment.get("href")
        if not href:
            link = text_data.get("link")
            if isinstance(link, dict):
                href = link.get("url")
        if href:
            text = f"[{text}]({href})"
        parts.append(text)
    return "".join(parts)


def _plain_text(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    out: list[str] = []
    for segment in rich_text:
        if not isinstance(segment, dict):
            continue
        raw_text = segment.get("text")
        text_data = raw_text if isinstance(raw_text, Mapping) else {}
        text = segment.get("plain_text")
        if text is None:
            text = text_data.get("content") or ""
        out.append(str(text))
    return "".join(out)


def _block_url(block_data: Mapping[str, Any]) -> str:
    """A stable URL for a media block.

    Notion-hosted `file`/`pdf` URLs are time-limited signed S3 URLs whose
    signature and expiry rotate on every read. That URL feeds the rendered
    content and therefore ``textDigest`` and the worker's dedup hash — an
    unchanged page would look edited on every re-sync. Strip the query string
    for Notion-hosted files; keep external URLs as-is (they are stable).
    """
    external = block_data.get("external")
    if isinstance(external, dict) and isinstance(external.get("url"), str):
        return external["url"]
    for key in ("file", "pdf"):
        holder = block_data.get(key)
        if isinstance(holder, dict) and isinstance(holder.get("url"), str):
            parsed = urllib.parse.urlsplit(holder["url"])
            return urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, "", ""))
    url = block_data.get("url")
    return url if isinstance(url, str) else ""


_LIST_ITEM_TYPES = frozenset({
    "bulleted_list_item", "numbered_list_item", "to_do", "toggle",
})
_CONTAINER_TYPES = frozenset({"column_list", "column", "synced_block"})


def _indent_lines(text: str, prefix: str = "  ") -> str:
    return "\n".join(
        (prefix + line) if line.strip() else line for line in text.splitlines()
    )


def blocks_to_markdown(
    blocks: Sequence[Mapping[str, Any]],
    *,
    children_of: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
    max_depth: int = _DEFAULT_MAX_DEPTH,
    depth: int = 0,
    visited: set[str] | None = None,
) -> str:
    """Render a Notion block list to Markdown, recursing into child blocks.

    ``children_of(block_id)`` fetches a block's children (the connector's
    paginated ``/blocks/{id}/children`` client). Recursion is bounded by
    ``max_depth`` (toggles/synced blocks/child columns nest without a natural
    limit) and guarded against cycles with a ``visited`` set — a synced block
    that points at itself must terminate, not recurse forever.

    A block whose ``children`` list is embedded in the payload is rendered even
    when ``children_of`` is None (pure-fixture use); when the block has
    ``has_children`` and no fetcher is supplied, it renders its own text only.
    """
    if not blocks:
        return ""
    seen = visited if visited is not None else set()
    lines: list[str] = []

    def _children(block: Mapping[str, Any], block_data: Mapping[str, Any]):
        if depth >= max_depth:
            return []
        embedded = block_data.get("children")
        if isinstance(embedded, list):
            return embedded
        if not block.get("has_children") or children_of is None:
            return []
        block_id = block.get("id")
        if not isinstance(block_id, str) or not block_id:
            return []
        if block_id in seen:
            return []
        seen.add(block_id)
        try:
            return list(children_of(block_id) or [])
        except NotionAPIError:
            raise
        except Exception:
            return []

    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        btype = str(block.get("type") or "unsupported")
        raw_data = block.get(btype)
        block_data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else {}

        if btype == "table":
            rows = _children(block, block_data)
            rendered_rows = [
                blocks_to_markdown(
                    [row], children_of=children_of, max_depth=max_depth,
                    depth=depth + 1, visited=seen)
                for row in rows
                if isinstance(row, Mapping) and row.get("type") == "table_row"
            ]
            rendered_rows = [r for r in rendered_rows if r.strip()]
            if rendered_rows:
                header = rendered_rows[0]
                sep_cells = header.strip().strip("|").count("|") + 1
                sep = "| " + " | ".join(["---"] * sep_cells) + " |"
                lines.append("\n".join([header, sep, *rendered_rows[1:]]))
            continue

        text = rich_text_to_markdown(block_data.get("rich_text"))
        rendered = ""

        if btype == "paragraph":
            rendered = text
        elif btype in ("heading_1", "heading_2", "heading_3"):
            level = int(btype[-1])
            rendered = f"{'#' * level} {text}".strip()
        elif btype == "bulleted_list_item":
            rendered = f"- {text}".rstrip()
        elif btype == "numbered_list_item":
            rendered = f"1. {text}".rstrip()
        elif btype == "to_do":
            checked = "x" if block_data.get("checked") else " "
            rendered = f"- [{checked}] {text}".rstrip()
        elif btype == "toggle":
            rendered = f"- {text}".rstrip()
        elif btype == "quote":
            rendered = f"> {text}".strip()
        elif btype == "callout":
            emoji = ""
            icon = block_data.get("icon")
            if isinstance(icon, dict) and icon.get("type") == "emoji":
                emoji = str(icon.get("emoji") or "")
            body = f"{emoji} {text}".strip()
            rendered = f"> {body}".strip()
        elif btype == "code":
            language = str(block_data.get("language") or "")
            code_text = _plain_text(block_data.get("rich_text"))
            rendered = f"```{language}\n{code_text}\n```"
        elif btype == "divider":
            rendered = "---"
        elif btype == "equation":
            expression = str(block_data.get("expression") or _plain_text(block_data.get("rich_text")))
            rendered = f"$$\n{expression}\n$$" if expression else ""
        elif btype in ("bookmark", "embed", "link_preview"):
            url = _block_url(block_data)
            label = text or url
            rendered = f"[{label}]({url})" if url else label
        elif btype == "image":
            url = _block_url(block_data)
            caption = text or "image"
            rendered = f"![{caption}]({url})" if url else caption
        elif btype in ("video", "file", "pdf", "audio"):
            url = _block_url(block_data)
            label = text or btype
            rendered = f"[{label}]({url})" if url else label
        elif btype == "table_row":
            cells = block_data.get("cells") or []
            rendered_cells = [rich_text_to_markdown(cell) for cell in cells]
            rendered = "| " + " | ".join(rendered_cells) + " |"
        elif btype == "child_page" or btype == "child_database":
            title = str(block_data.get("title") or "").strip()
            rendered = f"### {title}" if title else ""
        elif btype in _CONTAINER_TYPES or btype == "unsupported":
            rendered = ""
        else:
            rendered = text

        child_blocks = _children(block, block_data)
        child_md = ""
        if child_blocks:
            child_md = blocks_to_markdown(
                child_blocks, children_of=children_of, max_depth=max_depth,
                depth=depth + 1, visited=seen)

        pieces: list[str] = []
        if rendered.strip():
            pieces.append(rendered)
        elif child_md:
            pieces.append("")
        if child_md.strip():
            if btype in _LIST_ITEM_TYPES:
                pieces.append(_indent_lines(child_md.strip()))
            else:
                pieces.append(child_md.strip())
        if not pieces:
            continue
        lines.append("\n".join(pieces))

    return "\n\n".join(piece for piece in lines if piece.strip())


def _page_title(page: Mapping[str, Any]) -> str:
    """Best-effort page title from a Notion page's properties."""
    properties = page.get("properties")
    if isinstance(properties, Mapping):
        for value in properties.values():
            if not isinstance(value, Mapping):
                continue
            if value.get("type") == "title":
                title = _plain_text(value.get("title"))
                if title.strip():
                    return title.strip()
        for value in properties.values():
            if not isinstance(value, Mapping):
                continue
            title = _plain_text(value.get("title"))
            if title.strip():
                return title.strip()
    title = page.get("title")
    if isinstance(title, list):
        rendered = _plain_text(title)
        if rendered.strip():
            return rendered.strip()
    return ""


def _page_parent_ref(page: Mapping[str, Any]) -> str:
    parent = page.get("parent")
    if not isinstance(parent, Mapping):
        return ""
    for key in ("database_id", "data_source_id", "page_id", "block_id"):
        value = parent.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


_PROPERTY_AUDIT_KEYS = frozenset({
    "created_time", "last_edited_time", "created_by", "last_edited_by",
})


def _property_value_markdown(prop: Mapping[str, Any]) -> str:
    """Render one Notion page property value to a short Markdown string."""
    ptype = str(prop.get("type") or "")
    value = prop.get(ptype)
    if value is None:
        return ""
    if ptype in ("multi_select", "people", "relation", "files") and not isinstance(value, list):
        return ""
    if ptype in ("rich_text", "title"):
        return rich_text_to_markdown(value)
    if ptype in ("select", "status"):
        return str(value.get("name") or "") if isinstance(value, Mapping) else ""
    if ptype == "multi_select":
        return ", ".join(
            str(opt.get("name") or "") for opt in value if isinstance(opt, Mapping))
    if ptype == "number":
        return str(value)
    if ptype == "checkbox":
        return "[x]" if value else "[ ]"
    if ptype == "date":
        if not isinstance(value, Mapping):
            return ""
        start = str(value.get("start") or "")
        end = str(value.get("end") or "")
        return f"{start} → {end}" if start and end else start
    if ptype == "people":
        names = []
        for person in value:
            if isinstance(person, Mapping):
                names.append(str(person.get("name") or person.get("id") or ""))
        return ", ".join(n for n in names if n)
    if ptype in ("url", "email", "phone_number"):
        return str(value)
    if ptype == "relation":
        ids = [str(rel.get("id") or "") for rel in value
               if isinstance(rel, Mapping)]
        return ", ".join(i for i in ids if i)
    if ptype == "files":
        names = [str(f.get("name") or "") for f in value
                 if isinstance(f, Mapping)]
        return ", ".join(n for n in names if n)
    if ptype in ("formula", "rollup"):
        # prop["formula"] / prop["rollup"] IS the typed result object
        # ({"type": "number", "number": 42} / {"type": "array", "array": [...]})
        # — the result keys sit directly on `value`, not one level deeper.
        if not isinstance(value, Mapping):
            return ""
        if value.get("type") == "array":
            parts = []
            items = value.get("array")
            if not isinstance(items, list):
                return ""
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                itype = str(item.get("type") or "")
                inner_val = item.get(itype)
                if itype in ("rich_text", "title"):
                    parts.append(rich_text_to_markdown(inner_val))
                elif inner_val is not None:
                    parts.append(str(inner_val))
            return ", ".join(part for part in parts if part)
        for key in ("string", "number", "boolean", "date"):
            if value.get(key) is not None:
                return str(value[key])
        return ""
    if ptype == "unique_id":
        prefix = str(value.get("prefix") or "") if isinstance(value, Mapping) else ""
        number = value.get("number") if isinstance(value, Mapping) else ""
        return f"{prefix}-{number}" if prefix else str(number or "")
    return ""


def _page_properties_markdown(page: Mapping[str, Any]) -> str:
    """Render a page's NON-title properties (database columns) to Markdown.

    A database item's meaningful content lives in `properties` (status, dates,
    people, numbers, relations), not in child blocks — a property edit must
    land in the rendered content so the event digest moves with it.
    """
    properties = page.get("properties")
    if not isinstance(properties, Mapping):
        return ""
    lines: list[str] = []
    for name, prop in properties.items():
        if not isinstance(prop, Mapping):
            continue
        ptype = str(prop.get("type") or "")
        if ptype == "title" or ptype in _PROPERTY_AUDIT_KEYS:
            continue
        rendered = _property_value_markdown(prop).strip()
        if rendered:
            lines.append(f"- **{name}**: {rendered}")
    if not lines:
        return ""
    return "## Properties\n\n" + "\n".join(lines)


MAX_SCOPE_IDS = 500


def _coerce_id_list(value: Any, field: str) -> list[str]:
    """Coerce a config id scope to a de-duplicated list of ids.

    A bare string (``page_ids: abc-123``) is a single id — iterating it would
    yield one id per character and produce per-character Notion 400s.
    """
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        raise ValueError(
            f"notion connector: {field} must be a list of ids or a single id string")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        raw = str(item).strip()
        if raw and raw not in seen:
            seen.add(raw)
            out.append(raw)
    return out


def _as_id_list(value: Any, field: str) -> list[str]:
    out = _coerce_id_list(value, field)
    if len(out) > MAX_SCOPE_IDS:
        raise ValueError(
            f"notion connector: {field} has {len(out)} ids; the cap is "
            f"{MAX_SCOPE_IDS} per connector")
    return out


@dataclass(frozen=True)
class CollectedPage:
    """One page/item ready to emit: stored content + untruncated full text."""

    page: dict
    source_kind: str
    title: str
    content: str
    full_text: str


class NotionConnector:
    """Poll Notion pages + database items → EventRecorded dicts / sync items.

    Env-first (matches Slack/GitHub/Linear #324): ``NOTION_API_KEY`` overrides
    the manifest's ``api_key`` when set. ``allow_env=False`` is for the tenant
    sync-worker path, where the credential comes from the connector row's
    encrypted credential and the worker process's ambient env must never be
    used for a tenant sync.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        api: Any = None,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        allow_env: bool = True,
        api_base: str | None = None,
        notion_version: str | None = None,
    ):
        cfg = config or {}
        env_api_key = os.environ.get(NOTION_API_KEY_ENV) if allow_env else None
        self.api_key = env_api_key if env_api_key is not None else str(cfg.get("api_key") or "")
        self.page_ids = _as_id_list(cfg.get("page_ids"), "page_ids")
        self.database_ids = _as_id_list(cfg.get("database_ids"), "database_ids")
        # Connector config is tenant-writable (PATCH /v1/connectors/{id}), so
        # every numeric knob is clamped: an unbounded max_retries/timeout/
        # max_pages would let a tenant pin the shared sync worker in retry
        # sleeps or fetch loops.
        try:
            self.limit = max(1, min(int(cfg.get("limit", _MAX_PAGE_SIZE)), _MAX_PAGE_SIZE))
        except (TypeError, ValueError):
            self.limit = _MAX_PAGE_SIZE
        try:
            self.days = max(0, min(int(cfg.get("days", 30)), 3650))
        except (TypeError, ValueError):
            self.days = 30
        try:
            self.max_depth = max(0, min(int(cfg.get("max_depth", _DEFAULT_MAX_DEPTH)), 20))
        except (TypeError, ValueError):
            self.max_depth = _DEFAULT_MAX_DEPTH
        try:
            self.max_content_chars = max(
                0, min(int(cfg.get("max_content_chars", _DEFAULT_MAX_CONTENT_CHARS)),
                       1_000_000))
        except (TypeError, ValueError):
            self.max_content_chars = _DEFAULT_MAX_CONTENT_CHARS
        try:
            self.max_pages = max(1, min(int(cfg.get("max_pages", _DEFAULT_MAX_PAGES)),
                                        10_000))
        except (TypeError, ValueError):
            self.max_pages = _DEFAULT_MAX_PAGES
        try:
            timeout_val = float(cfg.get("timeout", 30.0))
            if not math.isfinite(timeout_val):
                raise ValueError
            self.timeout = max(1.0, min(timeout_val, 120.0))
        except (TypeError, ValueError):
            self.timeout = 30.0
        try:
            self.max_retries = max(
                0, min(int(cfg.get("max_retries", _DEFAULT_MAX_RETRIES)), 10))
        except (TypeError, ValueError):
            self.max_retries = _DEFAULT_MAX_RETRIES
        # The API base and API version are constructor-only (never read from
        # connector config, which is tenant-writable): a config-driven base URL
        # would let a tenant point the credential-bearing request at their own
        # host (token exfiltration) or an internal address (SSRF).
        self.api_base = str(api_base or _NOTION_API_BASE).rstrip("/")
        self.notion_version = str(notion_version or _NOTION_VERSION)
        self.cursor = cfg.get("cursor") if isinstance(cfg.get("cursor"), (Mapping, str)) else None
        self._sleep = sleep_fn or time.sleep
        self._children_cache: dict[str, list[dict]] = {}
        # Set when any discovery leg could not be walked to completion (the
        # max_pages bound or a malformed has_more cursor). Callers must not
        # advance the committed cursor after a truncated scan — unfetched
        # results behind the cursor would be skipped forever.
        self._scan_truncated = False

    # ── HTTP ────────────────────────────────────────────────────────

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Notion-Version": self.notion_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> dict:
        """One Notion API request with bounded 429/5xx/transport retries.

        429 honours ``Retry-After`` (capped at 60 s per Notion's quota docs);
        5xx and transport errors back off exponentially. The token never enters
        a log line or an exception message.
        """
        if not self.api_key:
            return {}
        url = f"{self.api_base}{path}"
        data: bytes | None = None
        if method.upper() == "GET":
            # Notion GET endpoints (block children, page retrieve) take their
            # pagination arguments in the QUERY STRING — a JSON body on a GET is
            # ignored, so the cursor would never reach the server and the same
            # first page would re-fetch until max_pages.
            if payload:
                query = urllib.parse.urlencode({
                    key: value for key, value in payload.items()
                    if value is not None
                })
                if query:
                    url = f"{url}?{query}"
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    if not raw:
                        return {}
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, dict) else {}
            except urllib.error.HTTPError as exc:
                status = int(getattr(exc, "code", 0) or 0)
                retry_after = _retry_after_seconds(getattr(exc, "headers", None))
                with contextlib.suppress(Exception):
                    exc.read()
                with contextlib.suppress(Exception):
                    exc.close()
                if status == 429:
                    if attempt < self.max_retries:
                        wait = retry_after if retry_after is not None else min(
                            2.0 ** attempt, _MAX_RETRY_AFTER_SECONDS)
                        wait = max(0.0, min(wait, _MAX_RETRY_AFTER_SECONDS))
                        logger.warning(
                            "Notion API rate limited (429); retrying in %.2fs "
                            "(attempt %d/%d)", wait, attempt + 1, self.max_retries)
                        self._sleep(wait)
                        attempt += 1
                        continue
                    raise NotionRateLimitError(
                        "notion api rate limited after retries", status=429) from None
                if 500 <= status < 600 and attempt < self.max_retries:
                    wait = min(2.0 ** attempt, _TRANSPORT_BACKOFF_CAP_SECONDS)
                    logger.warning(
                        "Notion API %d; retrying in %.2fs (attempt %d/%d)",
                        status, wait, attempt + 1, self.max_retries)
                    self._sleep(wait)
                    attempt += 1
                    continue
                raise NotionAPIError(f"notion api http {status}", status=status) from None
            except (urllib.error.URLError, OSError, json.JSONDecodeError, http.client.HTTPException) as exc:
                if attempt < self.max_retries:
                    wait = min(2.0 ** attempt, _TRANSPORT_BACKOFF_CAP_SECONDS)
                    logger.warning(
                        "Notion API transport error (%s); retrying in %.2fs "
                        "(attempt %d/%d)", type(exc).__name__, wait,
                        attempt + 1, self.max_retries)
                    self._sleep(wait)
                    attempt += 1
                    continue
                raise NotionAPIError(
                    f"notion api transport error: {type(exc).__name__}") from None

    def _note_request_status(self, data: Mapping[str, Any]) -> None:
        """Honour Notion's `request_status` completeness marker.

        A query that hits Notion's result cap answers 200 with
        ``{"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}``
        — reading only ``results`` would checkpoint a PARTIAL set as complete.
        """
        status = data.get("request_status")
        if not isinstance(status, Mapping):
            return
        kind = status.get("type")
        reason = status.get("incomplete_reason")
        if (isinstance(kind, str) and kind and kind != "complete") or reason:
            logger.warning("Notion result set incomplete (%s)", reason or kind)
            self._scan_truncated = True

    def _iter_paginated(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        stop_when: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> Iterator[dict]:
        """Yield every result across Notion's start_cursor / next_cursor pages.

        ``stop_when`` is a COMPLETE scan (a descending search that reached the
        committed cursor). A page that reported ``has_more`` and was abandoned
        anyway — no usable ``next_cursor``, a repeated cursor, or the
        ``max_pages`` bound — marks the run incomplete instead, so no caller
        treats the truncated read as the whole window.
        """
        cursor: str | None = None
        seen_cursors: set[str] = set()
        page_count = 0
        while True:
            body: dict[str, Any] = dict(payload or {})
            body.setdefault("page_size", self.limit)
            if cursor:
                body["start_cursor"] = cursor
            data = self._request(method, path, body)
            self._note_request_status(data)
            results = data.get("results") or []
            if isinstance(results, list):
                for item in results:
                    if not isinstance(item, Mapping):
                        continue
                    if stop_when is not None and stop_when(item):
                        return
                    yield dict(item)
            if not data.get("has_more"):
                return
            next_cursor = data.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                # A has_more response without a usable cursor cannot be walked
                # to completion — treat like a truncation so the cursor is not
                # advanced past unfetched results.
                self._scan_truncated = True
                return
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            page_count += 1
            if page_count >= self.max_pages:
                logger.warning("Notion pagination hit max_pages=%d; truncating", self.max_pages)
                self._scan_truncated = True
                return

    # ── Cursor ──────────────────────────────────────────────────────

    def _cursor_value(self) -> str | None:
        raw = self.cursor
        if isinstance(raw, Mapping):
            for key in ("lastEditedTime", "last_edited_time"):
                value = raw.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    def _since_datetime(self) -> datetime | None:
        cursor_dt = _parse_iso(self._cursor_value())
        if cursor_dt is not None:
            return cursor_dt
        # With an explicit page_ids/database_ids scope the tenant already
        # narrowed the work to exactly those roots — a default `days` lookback
        # would silently exclude a listed root that merely wasn't edited in the
        # window (and with no cursor written, it would stay excluded forever).
        if self.page_ids or self.database_ids:
            return None
        if self.days > 0:
            return datetime.now(timezone.utc) - timedelta(days=self.days)  # noqa: UP017
        return None

    def _advance_cursor(self, newest_iso: str | None) -> None:
        if not newest_iso:
            return
        newest_dt = _parse_iso(newest_iso)
        if newest_dt is None:
            return
        current_dt = _parse_iso(self._cursor_value())
        if current_dt is not None and newest_dt <= current_dt:
            return
        self.cursor = {"lastEditedTime": newest_iso}

    @staticmethod
    def _is_newer(item: Mapping[str, Any], since_dt: datetime | None) -> bool:
        if since_dt is None:
            return True
        edited_dt = _parse_iso(item.get("last_edited_time"))
        if edited_dt is None:
            return True
        return edited_dt >= since_dt

    # ── Discovery ───────────────────────────────────────────────────

    def _data_source_ids(self, database_id: str) -> list[str]:
        """Resolve a configured database id to the data source ids it holds.

        Under the data-sources model (API 2025-09-03+, and this connector pins
        a later version) a database is a CONTAINER: rows are queried per data
        source through ``/v1/data_sources/{id}/query``, and a database id is
        NOT a data source id — the two are not interchangeable. ``GET
        /v1/databases/{id}`` returns the container's ``data_sources`` list.
        A caller-supplied id may instead already be a data source id (or a
        legacy database on an older API version), so a 400/404 there falls
        through to querying the id as a data source.
        """
        safe = urllib.parse.quote(database_id, safe="")
        try:
            database = self._request("GET", f"/databases/{safe}")
        except NotionAPIError as exc:
            if exc.status in (400, 404):
                return [database_id]
            raise
        sources = database.get("data_sources") if isinstance(database, Mapping) else None
        ids: list[str] = []
        if isinstance(sources, list):
            for source in sources:
                sid = source.get("id") if isinstance(source, Mapping) else None
                if isinstance(sid, str) and sid and sid not in ids:
                    ids.append(sid)
        return ids or [database_id]

    def _query_database_entries(
        self,
        database_id: str,
        since_dt: datetime | None,
        *,
        queried: set[str] | None = None,
    ) -> list[dict]:
        payload: dict[str, Any] = {}
        if since_dt is not None:
            payload["filter"] = {
                "timestamp": "last_edited_time",
                "last_edited_time": {"on_or_after": _notion_timestamp_iso(since_dt)},
            }
        entries: list[dict] = []
        satisfied = False
        for data_source_id in self._data_source_ids(database_id):
            # Workspace discovery returns BOTH data source ids and their parent
            # database ids; resolving the container would re-query a data
            # source that was already read under its own id.
            if queried is not None:
                if data_source_id in queried:
                    satisfied = True
                    continue
                queried.add(data_source_id)
            safe = urllib.parse.quote(data_source_id, safe="")
            try:
                entries.extend(
                    self._iter_paginated("POST", f"/data_sources/{safe}/query", payload))
                satisfied = True
            except NotionAPIError as exc:
                # A legacy id 404s on the data-sources endpoint and an older
                # workspace rejects /data_sources with 400 — both fall through
                # to the legacy query leg below. Anything else must surface
                # instead of reporting a green zero-item sync.
                if exc.status in (400, 404):
                    continue
                raise
        if satisfied:
            return entries
        # Legacy fallback: pre-data-sources API versions serve rows at
        # /v1/databases/{id}/query for a database id. A failed fallback leg has
        # no compatibility meaning: 404 = gone database (skip), anything else
        # must surface instead of a green zero-item sync.
        safe_id = urllib.parse.quote(database_id, safe="")
        try:
            entries.extend(
                self._iter_paginated("POST", f"/databases/{safe_id}/query", payload))
        except NotionAPIError as exc:
            if exc.status == 404:
                logger.warning("Notion database not found: %s", database_id)
                return []
            raise
        return entries

    def _workspace_database_ids(self) -> list[str]:
        ids: list[str] = []
        # Only the FIRST (data_source) leg's 400/404 is a compatibility
        # fallback — an older API version rejects the newer filter value. A
        # failing fallback leg must surface; swallowing it would silently omit
        # every database item from a workspace-scope sync.
        for idx, value in enumerate(("data_source", "database")):
            body = {"filter": {"property": "object", "value": value}}
            try:
                for obj in self._iter_paginated("POST", "/search", body):
                    oid = obj.get("id")
                    if isinstance(oid, str) and oid and oid not in ids:
                        ids.append(oid)
                return ids
            except NotionAPIError as exc:
                if idx == 0 and exc.status in (400, 404):
                    continue
                if exc.status == 404:
                    logger.warning("Notion database search unavailable (404)")
                    return ids
                raise
        return ids

    def _page_candidates(self, since_dt: datetime | None) -> list[tuple[dict, str]]:
        """Pages + database items edited at or after ``since_dt``, deduped by page id."""
        candidates: list[tuple[dict, str]] = []
        seen: set[str] = set()

        def _hydrate(page: Mapping[str, Any]) -> dict | None:
            """Fetch the full page object for a list result.

            Under API version 2026-12-01, Search and Query-a-data-source return
            ONLY the title property unless filter_properties is passed; a page
            retrieve returns all properties. Database columns must be hydrated
            or property edits never reach the rendered content/digest.
            """
            page_id = str(page.get("id") or "")
            if not page_id:
                return None
            safe = urllib.parse.quote(page_id, safe="")
            try:
                full = self._request("GET", f"/pages/{safe}")
            except NotionAPIError as exc:
                if exc.status == 404:
                    logger.warning("Notion page not found: %s", page_id)
                    return None
                raise
            if not isinstance(full, dict) or not full.get("id"):
                return None
            merged = dict(page)
            merged.update(full)
            return merged

        def _add(page: Mapping[str, Any], source_kind: str, *, hydrate: bool = True) -> None:
            page_id = page.get("id")
            if not isinstance(page_id, str) or not page_id or page_id in seen:
                return
            if page.get("archived") or page.get("in_trash"):
                return
            if not self._is_newer(page, since_dt):
                return
            if hydrate:
                full = _hydrate(page)
                if full is None:
                    return
                page = full
            seen.add(page_id)
            candidates.append((dict(page), source_kind))

        # Scoping: an explicit page_ids/database_ids list RESTRICTS the scope to
        # exactly what was listed; with neither configured we search the whole
        # workspace (pages + databases the integration can access).
        explicit_scope = bool(self.page_ids or self.database_ids)
        database_ids = list(self.database_ids)
        if not explicit_scope:
            database_ids = self._workspace_database_ids()
        queried_sources: set[str] = set()
        for db_id in database_ids:
            for entry in self._query_database_entries(
                    db_id, since_dt, queried=queried_sources):
                _add(entry, NOTION_SOURCE_KIND_DATABASE_ENTRY)

        if self.page_ids:
            for page_id in self.page_ids:
                safe = urllib.parse.quote(page_id, safe="")
                try:
                    page = self._request("GET", f"/pages/{safe}")
                except NotionAPIError as exc:
                    # Only a gone page (404) is skippable. An auth refusal, an
                    # exhausted 429 or a 5xx must surface: swallowing them here
                    # would let a broken credential produce a green zero-item
                    # sync instead of a retryable failure.
                    if exc.status == 404:
                        logger.warning("Notion page not found: %s", page_id)
                        continue
                    raise
                if isinstance(page, dict) and page.get("id"):
                    _add(page, NOTION_SOURCE_KIND_PAGE, hydrate=False)
        elif not explicit_scope:
            body = {
                "filter": {"property": "object", "value": "page"},
                "sort": {"direction": "descending", "timestamp": "last_edited_time"},
            }
            for page in self._iter_paginated(
                "POST", "/search", body,
                stop_when=lambda item: not self._is_newer(item, since_dt),
            ):
                _add(page, NOTION_SOURCE_KIND_PAGE)

        return candidates

    # ── Content extraction ──────────────────────────────────────────

    def list_block_children(self, block_id: str) -> list[dict]:
        cached = self._children_cache.get(block_id)
        if cached is not None:
            return cached
        safe = urllib.parse.quote(str(block_id), safe="")
        blocks = list(self._iter_paginated("GET", f"/blocks/{safe}/children"))
        self._children_cache[block_id] = blocks
        return blocks

    def _page_content(self, page: Mapping[str, Any]) -> tuple[str, str, str]:
        """Return ``(title, content, full_text)`` for one page.

        ``content`` is capped at ``max_content_chars``; ``full_text`` is the
        UNTRUNCATED render, which the event digest hashes — an edit past the
        truncation bound must still move the ``:Source`` version (#8010).
        Non-title page properties are rendered too: for a database item the
        columns ARE its content, and a property edit that leaves title + blocks
        untouched must change the digest.
        """
        page_id = str(page.get("id") or "")
        title = _page_title(page) or "Untitled"
        properties_md = _page_properties_markdown(page)
        body_md = ""
        if page_id:
            blocks = self.list_block_children(page_id)
            body_md = blocks_to_markdown(
                blocks, children_of=self.list_block_children, max_depth=self.max_depth)
        sections = [f"# {title}"]
        if properties_md:
            sections.append(properties_md)
        if body_md:
            sections.append(body_md)
        full_text = "\n\n".join(sections).strip()
        content = full_text
        if self.max_content_chars and len(content) > self.max_content_chars:
            content = content[: self.max_content_chars]
        return title, content, full_text

    def collect(self) -> tuple[list[CollectedPage], str | None]:
        """Collect every page/item at or after the cursor, plus the newest edit."""
        if not self.api_key:
            return [], None
        self._children_cache = {}
        self._scan_truncated = False
        since_dt = self._since_datetime()
        candidates = self._page_candidates(since_dt)
        collected: list[CollectedPage] = []
        newest_iso: str | None = None
        for page, source_kind in candidates:
            edited = page.get("last_edited_time")
            if isinstance(edited, str) and edited:
                edited_dt = _parse_iso(edited)
                newest_dt = _parse_iso(newest_iso)
                if edited_dt is not None and (newest_dt is None or edited_dt > newest_dt):
                    newest_iso = edited
            title, content, full_text = self._page_content(page)
            collected.append(CollectedPage(
                page=page, source_kind=source_kind, title=title,
                content=content, full_text=full_text))
        return collected, newest_iso

    # ── Event mapping ───────────────────────────────────────────────

    def _page_to_event(
        self,
        page: Mapping[str, Any],
        *,
        title: str,
        content: str,
        source_kind: str,
        full_text: str | None = None,
    ) -> dict | None:
        page_id = str(page.get("id") or "")
        if not page_id:
            return None
        if not title:
            title = "Untitled"
        created = page.get("created_time") or ""
        url = page.get("url")
        if not isinstance(url, str) or not url:
            url = f"https://www.notion.so/{page_id.replace('-', '')}"
        parent_ref = _page_parent_ref(page)
        source = f"notion:{parent_ref}" if parent_ref else f"notion:page:{page_id}"
        # #8010: the stored `object` is capped at 200 chars for display, but the
        # version digest must hash the FULL text — a body edit past char 200 (or
        # past the stored-content truncation bound) has to move the :Source
        # version or every derived Event reads `current`.
        digest_text = f"{title}\x00{full_text if full_text is not None else content}"
        return {
            "type": "EventRecorded",
            "eventId": f"notion-page-{page_id}",
            "eventKind": "notion.page.updated",
            "subject": f"page:notion:{page_id}",
            "object": title[:200],
            "textDigest": hashlib.sha256(digest_text.encode("utf-8")).hexdigest(),
            "startedAt": created,
            "endedAt": None,
            "source": source,
            "sourceUrl": url,
            "sourceKind": source_kind,
            "participants": [],
        }

    # ── Polling / ingest ────────────────────────────────────────────

    def poll(self) -> list[dict]:
        """Fetch new/changed pages + database items → EventRecorded dicts.

        Pure read: the cursor is NOT advanced here. Callers that ingest should
        use :meth:`ingest`, which advances the cursor only after every event was
        gated and applied — and a caller that polls and then calls ``ingest()``
        (``pipeline_cli.cmd_run``) must not have the first poll hide the batch
        from the second.
        """
        if not self.api_key:
            return []
        # API errors propagate: a 401/403 (bad token), an exhausted 429 or a 5xx
        # must fail the pipeline loudly instead of reading as "0 events".
        # NotFound pages/databases are skipped per-resource in discovery.
        collected, _newest_iso = self.collect()
        events: list[dict] = []
        for item in collected:
            event = self._page_to_event(
                item.page, title=item.title, content=item.content,
                source_kind=item.source_kind, full_text=item.full_text)
            if event is not None:
                events.append(event)
        return events

    def ingest(self, proj) -> int:
        """Poll once, gate + apply, then advance the cursor. Returns count.

        #9068: the batch is gated BEFORE the first ``apply`` — the connector
        folds straight into the projection with no SDK door in front of it.
        The cursor advances only after the whole batch applied, so a refused
        gate or a mid-batch apply failure does not skip those edits forever.
        """
        from tortoise.connectors import _gate_kinds

        if not self.api_key:
            return 0
        collected, newest_iso = self.collect()
        events: list[dict] = []
        for item in collected:
            event = self._page_to_event(
                item.page, title=item.title, content=item.content,
                source_kind=item.source_kind, full_text=item.full_text)
            if event is not None:
                events.append(event)
        _gate_kinds(proj, events)
        count = 0
        for ev in events:
            proj.apply(ev)
            count += 1
        if self._scan_truncated:
            logger.warning("Notion scan truncated; leaving the cursor unchanged")
        else:
            self._advance_cursor(newest_iso)
        return count


# ── Durable sync worker adapter (#2639) ────────────────────────────────────


class NotionSyncAdapter:
    """``ConnectorSyncAdapter`` for the durable Postgres sync worker.

    The credential is the connector row's decrypted Notion token (never the
    worker process's ambient env — ``allow_env=False``); the committed cursor
    is ``{"lastEditedTime": <iso>}``. Each item's durable external coordinate
    is ``notion:<page_id>`` so a repeat sync over the same page dedups instead
    of minting a second Point.
    """

    provider = "notion"

    def __init__(
        self,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        connector_factory: Callable[..., NotionConnector] | None = None,
    ):
        self._sleep = sleep_fn
        self._factory = connector_factory or NotionConnector

    def poll(self, *, connector: Mapping[str, Any], cursor: Mapping[str, Any] | None,
             credential: str | None) -> Any:
        from tortoise.connectors.sync_worker import (
            ConnectorSyncItem,
            SyncBatch,
            SyncPermanentError,
            SyncRetryableError,
        )

        cfg = dict(connector.get("config") or {}) if isinstance(connector.get("config"), Mapping) else {}
        # The tenant worker path uses ONLY the connector row's decrypted
        # credential: never the process's ambient env, and never a plaintext
        # api_key from `config` (config is returned verbatim by GET /v1/connectors).
        api_key = credential or ""
        if not api_key:
            raise SyncPermanentError("notion_missing_credential")
        cfg["api_key"] = api_key
        # The incremental cursor comes ONLY from the worker's committed
        # sync_cursor — never from tenant-writable `config` (a stale/future
        # config cursor would filter out every page forever).
        cfg.pop("cursor", None)
        if cursor:
            cfg["cursor"] = dict(cursor)
        try:
            notion = self._factory(cfg, sleep_fn=self._sleep, allow_env=False)
        except ValueError:
            # Invalid/oversized scope config is a permanent refusal, not a retry.
            raise SyncPermanentError("notion_invalid_config") from None
        try:
            collected, newest_iso = notion.collect()
        except NotionAPIError as exc:
            # The worker classifies adapter exceptions as retryable, but keep
            # the distinction explicit so an auth/rate-limit failure surfaces as
            # retryable-transport rather than silently vanishing.
            raise SyncRetryableError("notion_api_failed") from exc

        items: list[Any] = []
        for item in collected:
            page = item.page
            page_id = str(page.get("id") or "")
            if not page_id or not item.content.strip():
                continue
            url = page.get("url")
            # The stored content is capped at max_content_chars, but the worker's
            # admission dedups on the content hash. When the render was truncated,
            # stamp the FULL-text digest into the item so an edit past the bound
            # still changes the admitted identity instead of being lost behind an
            # advanced cursor.
            content = item.content
            if len(item.content) < len(item.full_text):
                tail_digest = hashlib.sha256(
                    item.full_text.encode("utf-8")).hexdigest()
                content = f"{item.content}\n\n[full-text-digest: {tail_digest}]"
            items.append(ConnectorSyncItem(
                external_coordinate=f"notion:{page_id}",
                content=content,
                kind="statement",
                source_url=url if isinstance(url, str) else "",
                source_kind=item.source_kind,
                occurred_at=(page.get("last_edited_time")
                             if isinstance(page.get("last_edited_time"), str) else None),
                properties={
                    "title": item.title[:200],
                    "lastEditedTime": str(page.get("last_edited_time") or ""),
                    "objectType": ("database_entry"
                                   if item.source_kind == NOTION_SOURCE_KIND_DATABASE_ENTRY
                                   else "page"),
                },
            ))
        truncated = bool(getattr(notion, "_scan_truncated", False))
        # A truncated scan must NOT advance the committed cursor: unfetched
        # results would sit behind the new cursor and be skipped forever.
        next_cursor = (
            {"lastEditedTime": newest_iso}
            if newest_iso and not truncated else None
        )
        metrics: dict[str, Any] = {"scanned": len(collected), "emitted": len(items)}
        if truncated:
            metrics["truncated"] = 1
        return SyncBatch(
            items=tuple(items),
            next_cursor=next_cursor,
            metrics=metrics,
        )
