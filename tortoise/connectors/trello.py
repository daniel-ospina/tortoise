"""#18052: Trello connector — boards/lists/cards mirrored into core:WorkItem.

WHAT THIS DOES
==============
Polls the Trello REST API (stdlib ``urllib`` only, no new dependency) for the
configured boards and mirrors every card as a ``core:WorkItem`` Object with its
provenance ``:Source`` (canonical card URL) and a lifecycle Event:

* Object id is deterministic per card: ``trello-card-{cardId}``. A re-poll or a
  replay updates that SAME node (title, list, labels, due date, description,
  comments, checklist state) instead of minting a duplicate, so edges an agent
  later wired from the WorkItem to a Goal/Decision survive every sync.
* Event id is deterministic per card: ``trello-card-{cardId}``; its
  ``eventKind`` records the latest transition (``created`` / ``updated`` /
  ``moved`` / ``archived`` / ``restored`` / ``deleted``). ``itemState`` is the
  canonical state projection the Source content version hashes, so a real
  change advances the version and an unchanged re-poll writes nothing.
* Deletion is detected by board-membership diffing against the committed
  cursor: Trello's API simply stops returning a deleted card, so the cursor is
  the only place a previously-seen card is still known.

AUTH (#18052 research, Trello REST authorization guide)
=======================================================
Trello REST calls authenticate with ``key=<api key>&token=<user token>``. The
hosted 2-click flow uses Trello's token authorize URL
(``https://trello.com/1/authorize``) with ``scope=read`` and
``expiration=never``: ``scope=read`` is sufficient because v1 is a read-only
mirror (Trello -> Tortoise). The token is validated with ``GET /members/me``
before storage and lives only in the connector's encrypted credential column,
never in ``config`` or logs.

SYNC TRIGGER
============
Scheduled cursor reconciliation through the #7881/#2639 event-feed worker is
the source of truth. Trello webhooks require the app secret plus an HMAC-SHA1
signature over ``callbackURL + body`` and a public callback URL; v1 omits them
deliberately — a missed notification cannot lose a change because every poll
re-reads the board and diffs against the cursor. Board cards are paged with
``limit`` (max 1000) + ``before``; comment actions are paged the same way.

BOUNDARIES
==========
* Read-only mirror: this connector never calls a Trello write endpoint.
* Credential values are never logged or placed in error strings.
* The cursor carries only opaque ids/digests/timestamps — never card, board or
  list titles — because the worker's cursor PII gate refuses email/phone-shaped
  text in any cursor value and one such card title would dead-letter the whole
  connector. Retained deleted-card tombstones are capped
  (``_MAX_CURSOR_DELETED``); the LIVE half is proportional to every card this
  connector has ever mirrored — including cards on boards that later vanish or
  are deselected, which are retained on purpose so re-selecting a board does
  not re-emit its cards as new. Evicting a tombstone only weakens deletion
  detection for the oldest deleted cards, never the live mirror.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NoReturn

from tortoise.connectors.event_feed import ConnectorEvent, ConnectorEventBatch

logger = logging.getLogger(__name__)

__all__ = [
    "TRELLO_API_BASE",
    "TRELLO_AUTHORIZE_URL",
    "TrelloAPIError",
    "TrelloConnector",
    "build_authorize_url",
    "card_record_state",
]

TRELLO_API_BASE = "https://api.trello.com/1"
TRELLO_AUTHORIZE_URL = "https://trello.com/1/authorize"

#: Trello caps nested board cards / actions at 1000 per page.
_MAX_PAGE_LIMIT = 1000
_DEFAULT_PAGE_LIMIT = 1000
_DEFAULT_MAX_PAGES = 10
#: Hard ceiling on the page walk. The connector row config is
#: tenant-writable (PATCH /v1/connectors/{id}), and the sync worker has
#: no poll deadline — an unbounded `max_pages` would let a tenant pin
#: the shared worker thread in page fetches.
_MAX_PAGES_HARD = 1000
#: Same bound the hosted connect endpoint enforces on `board_ids`.
_MAX_BOARDS = 100
#: Bound on retained deleted-card tombstones in the cursor. Live mirrored cards
#: must stay tracked (that is what makes a re-poll idempotent), so the cursor is
#: proportional to the mirrored boards; deleted tombstones are the part that
#: would otherwise grow forever, so they are capped.
_MAX_CURSOR_DELETED = 5000
# Deletion probing: one `GET /cards/{id}` per card absent from the watched
# boards. Capped per poll and throttled per card — a card that moved to an
# unpolled board stays absent for life, so an unthrottled probe would
# spend a request on it every poll against the token's request budget.
_MAX_CARD_PROBES = 50
_CARD_PROBE_INTERVAL_S = 3600
_DESCRIPTION_MAX = 4000
_COMMENT_TEXT_MAX = 500
_COMMENT_KEEP = 20
_CARD_FIELDS = (
    "id,idBoard,idList,name,desc,url,shortUrl,shortLink,closed,"
    "dateLastActivity,due,dueComplete,idLabels,idMembers,pos"
)


class TrelloAPIError(Exception):
    """A Trello REST failure, reduced to a bounded non-secret code.

    ``permanent`` distinguishes a deterministic refusal (bad token, unknown
    board) from a transient one (rate limit, transport) so the sync worker
    dead-letters the former and retries the latter.
    """

    def __init__(self, code: str, *, status: int | None = None,
                 permanent: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.permanent = permanent


def _clean_text(value: Any, limit: int | None = None) -> str:
    text = str(value if value is not None else "").replace("\x00", "").strip()
    if limit is not None and len(text) > limit:
        return text[:limit]
    return text


def _sha256(value: Any) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"),
                           default=str)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _seconds_since(stamp: str, now_iso: str) -> float:
    """Seconds between two ISO-8601 instants; +inf when either is unreadable."""
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        current = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    return (current - then).total_seconds()


def build_authorize_url(
    api_key: str,
    *,
    return_url: str | None = None,
    callback_method: str = "fragment",
    expiration: str = "never",
    scope: str = "read",
) -> str:
    """Build Trello's token authorize URL (the 2-click connect target).

    With ``return_url`` Trello redirects the browser to it with the token in
    the URL fragment (``callback_method=fragment``) or via ``postMessage``;
    without one, ``response_type=token`` renders the token on the page for a
    caller to copy into the connect endpoint.
    """
    key = _clean_text(api_key)
    if not key:
        raise ValueError("Trello API key is required")
    if expiration not in ("1hour", "1day", "30days", "never"):
        raise ValueError("invalid Trello token expiration")
    if callback_method not in ("fragment", "postMessage"):
        raise ValueError("invalid Trello callback_method")
    if not _clean_text(scope):
        raise ValueError("Trello scope is required")
    params: dict[str, str] = {
        "key": key,
        "scope": scope,
        "expiration": expiration,
    }
    clean_return = _clean_text(return_url)
    if clean_return:
        params["return_url"] = clean_return
        params["callback_method"] = callback_method
    else:
        params["response_type"] = "token"
    return f"{TRELLO_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


def _http_json(method: str, path: str, params: Mapping[str, Any]) -> Any:
    """Default Trello transport. Never raises with a token-bearing message."""
    query = urllib.parse.urlencode(
        {k: v for k, v in params.items() if v is not None})
    url = f"{TRELLO_API_BASE}{path}"
    data = None
    if method == "GET":
        if query:
            url = f"{url}?{query}"
    else:  # pragma: no cover - the read-only connector only issues GETs
        data = query.encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8") or "null"
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise TrelloAPIError("trello_auth_failed", status=exc.code,
                                 permanent=True) from None
        if exc.code == 429:
            raise TrelloAPIError("trello_rate_limited", status=exc.code) from None
        if exc.code == 404:
            raise TrelloAPIError("trello_not_found", status=exc.code,
                                 permanent=True) from None
        if 400 <= exc.code < 500:
            raise TrelloAPIError("trello_request_failed", status=exc.code,
                                 permanent=True) from None
        raise TrelloAPIError("trello_api_unavailable", status=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError,
            json.JSONDecodeError, ValueError):
        raise TrelloAPIError("trello_api_unavailable") from None


def _normalize_board_ids(value: Any) -> tuple[str, ...]:
    """Accept a list/tuple or comma/whitespace separated string of board ids."""
    if value is None:
        return ()
    if isinstance(value, str):
        parts = [p for chunk in value.split(",") for p in chunk.split()]
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [str(v) for v in value if v is not None]
    else:
        parts = [str(value)]
    out: list[str] = []
    for part in parts:
        clean = _clean_text(part)
        if clean and clean not in out:
            out.append(clean)
            if len(out) >= _MAX_BOARDS:
                break
    return tuple(out)


def _board_id_timestamp(identifier: str) -> str:
    """Trello ObjectIds start with a 4-byte unix timestamp (hex) — the closest
    creation instant a card carries without a second API call."""
    cid = _clean_text(identifier)
    if len(cid) >= 8:
        try:
            ts = int(cid[:8], 16)
            if 0 < ts < 4_102_444_800:  # 1970..2100
                return _iso(datetime.fromtimestamp(ts, UTC))
        except ValueError:
            pass
    return ""


def _card_short_link(card: Mapping[str, Any]) -> str:
    """The stable Trello short-link slug (``card1`` / ``AbC123``).

    ``shortLink`` is preferred; ``shortUrl`` and ``url`` are only fallbacks so
    one card always resolves to ONE canonical URL across calls.
    """
    link = _clean_text(card.get("shortLink"))
    if link:
        return link
    short_url = _clean_text(card.get("shortUrl"))
    if "/c/" in short_url:
        tail = short_url.split("/c/", 1)[1].strip("/").split("/")[0]
        if tail:
            return tail
    return _clean_text(card.get("id"))


def _card_url(card: Mapping[str, Any]) -> str:
    """Canonical card URL — also the event's erasure coordinate.

    ⚠️ The committed cursor must NOT contain this URL (or its ``//host/path``
    suffix token): an erased card that still exists upstream would otherwise
    make every later poll's next-cursor trip ``_cursor_hits_tombstone`` and
    dead-letter the whole connector. The cursor keeps only the short-link slug.
    """
    link = _card_short_link(card)
    return f"https://trello.com/c/{link}" if link else ""


def _checklists_of(card: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = card.get("checklists")
    if raw is None:
        raw = card.get("idChecklists")
    if not isinstance(raw, list):
        return []
    return [cl for cl in raw if isinstance(cl, Mapping)]


def _comments_of(comments: Sequence[Mapping[str, Any]] | None
                 ) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for item in comments or ():
        if not isinstance(item, Mapping):
            continue
        rows.append({
            "id": _clean_text(item.get("id")),
            "date": _clean_text(item.get("date")),
            "author": _clean_text(item.get("author")),
            "text": _clean_text(item.get("text")),
        })
    rows.sort(key=lambda r: (r["date"], r["id"]))
    return rows


def card_record_state(
    card: Mapping[str, Any],
    *,
    board: Mapping[str, Any],
    list_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    label_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    comments: Sequence[Mapping[str, Any]] | None = None,
    deleted: bool = False,
    deleted_prev: Mapping[str, Any] | None = None,
    now: str = "",
) -> dict[str, Any]:
    """Build the canonical mirror state for one Trello card.

    Pure and deterministic (given the same card/board/labels/comments) so the
    digest is stable across poll, replay and producers. ``deleted=True`` builds
    the tombstone state from the compact previous cursor entry (a deleted card
    is no longer returned by the API).
    """
    if deleted:
        prev = dict(deleted_prev or {})
        card_id = _clean_text(prev.get("id") or card.get("id"))
        short_link = _clean_text(prev.get("shortLink")) or card_id
        deleted_url = f"https://trello.com/c/{short_link}" if short_link else ""
        state_input = {
            "id": card_id,
            "deleted": True,
            "previousDigest": _clean_text(prev.get("digest")),
            "previousBoardId": _clean_text(prev.get("boardId")),
            "previousListId": _clean_text(prev.get("listId")),
        }
        digest = _sha256(state_input)
        return {
            "id": card_id,
            "shortLink": short_link,
            "boardId": _clean_text(prev.get("boardId")),
            "boardName": "",
            "listId": _clean_text(prev.get("listId")),
            "listName": "",
            "name": card_id,
            "description": "",
            "url": deleted_url,
            "createdAt": "",
            "closed": True,
            "deleted": True,
            "due": "",
            "dueComplete": False,
            "labels": [],
            "comments": [],
            "commentCount": 0,
            "checklists": [],
            "checklistTotal": 0,
            "checklistDone": 0,
            "updatedAt": _clean_text(now) or _iso(datetime.now(UTC)),
            "digest": digest,
            "itemState": state_input,
        }

    card_id = _clean_text(card.get("id"))
    board_id = _clean_text(board.get("id") or card.get("idBoard"))
    board_name = _clean_text(board.get("name"))
    list_id = _clean_text(card.get("idList"))
    list_entry = dict((list_by_id or {}).get(list_id) or {})
    list_name = _clean_text(list_entry.get("name"))

    labels: list[str] = []
    raw_label_ids = card.get("idLabels")
    if isinstance(raw_label_ids, list):
        for lid in raw_label_ids:
            label = (label_by_id or {}).get(_clean_text(lid)) or {}
            name = _clean_text(label.get("name")) or _clean_text(
                label.get("color"))
            if name:
                labels.append(name)
    if not labels and isinstance(card.get("labels"), list):
        for label in card["labels"]:
            if isinstance(label, Mapping):
                name = _clean_text(label.get("name")) or _clean_text(
                    label.get("color"))
                if name:
                    labels.append(name)
    labels = sorted(set(labels))

    checklist_summaries: list[str] = []
    checklist_details: list[dict[str, Any]] = []
    checklist_total = 0
    checklist_done = 0
    for checklist in _checklists_of(card):
        items = checklist.get("checkItems")
        items = [it for it in items if isinstance(it, Mapping)] \
            if isinstance(items, list) else []
        total = len(items)
        done = sum(1 for it in items
                   if _clean_text(it.get("state")) == "complete")
        checklist_total += total
        checklist_done += done
        name = _clean_text(checklist.get("name"))
        checklist_summaries.append(f"{name} ({done}/{total})")
        checklist_details.append({
            "id": _clean_text(checklist.get("id")),
            "name": name,
            "total": total,
            "done": done,
            "items": sorted(
                ({"name": _clean_text(it.get("name")),
                  "state": _clean_text(it.get("state"))} for it in items),
                key=lambda x: (x["name"], x["state"])),
        })
    checklist_summaries.sort()
    checklist_details.sort(key=lambda c: (c["name"], c["id"]))

    comment_rows = _comments_of(comments)
    # Mirror the newest _COMMENT_KEEP comments only (bounded object props) and
    # derive the count/digest from THAT kept window: a board whose comment
    # history exceeds the fetch page window would otherwise drop old comments
    # from the digest on every new comment (spurious version churn and lost
    # state), while the kept newest window stays stable.
    kept_comments = comment_rows[-_COMMENT_KEEP:]
    comment_lines = [
        _clean_text(
            f"{row['author']}: {row['text']}" if row["author"]
            else row["text"], _COMMENT_TEXT_MAX)
        for row in kept_comments
    ]

    description = _clean_text(card.get("desc"))
    due = _clean_text(card.get("due"))
    due_complete = bool(card.get("dueComplete"))
    closed = bool(card.get("closed"))
    name = _clean_text(card.get("name"))
    created_at = _board_id_timestamp(card_id) or _clean_text(
        card.get("dateLastActivity"))
    updated_at = _clean_text(card.get("dateLastActivity")) or _clean_text(now)
    url = _card_url(card)

    # The digest input is the canonical semantic projection: text is hashed
    # (not embedded) and the unordered collections are sorted, so a mere API
    # reorder never advances the Source version.
    item_state = {
        "id": card_id,
        "boardId": board_id,
        "boardName": board_name,
        "listId": list_id,
        "listName": list_name,
        "name": name,
        "descriptionDigest": _sha256(description),
        "closed": closed,
        "due": due,
        "dueComplete": due_complete,
        "labels": labels,
        "commentCount": len(kept_comments),
        "commentsDigest": _sha256(
            [{k: row[k] for k in ("id", "date", "author", "text")}
             for row in kept_comments]),
        "checklistTotal": checklist_total,
        "checklistDone": checklist_done,
        "checklistDigest": _sha256(checklist_details),
        "url": url,
    }
    return {
        "id": card_id,
        "shortLink": _card_short_link(card),
        "boardId": board_id,
        "boardName": board_name,
        "listId": list_id,
        "listName": list_name,
        "name": name,
        "description": description[:_DESCRIPTION_MAX],
        "url": url,
        "createdAt": created_at,
        "closed": closed,
        "deleted": False,
        "due": due,
        "dueComplete": due_complete,
        "labels": labels,
        "comments": comment_lines,
        "commentCount": len(kept_comments),
        "checklists": checklist_summaries,
        "checklistTotal": checklist_total,
        "checklistDone": checklist_done,
        "updatedAt": updated_at,
        "digest": _sha256(item_state),
        "itemState": item_state,
    }


def _transition_kind(previous: Mapping[str, Any] | None,
                     state: Mapping[str, Any]) -> str:
    if previous is None:
        return "trello.card.created"
    if previous.get("deleted"):
        return ("trello.card.archived" if state["closed"]
                else "trello.card.restored")
    was_closed = bool(previous.get("closed"))
    if state["closed"] and not was_closed:
        return "trello.card.archived"
    if was_closed and not state["closed"]:
        return "trello.card.restored"
    if (previous.get("listId") != state["listId"]
            or previous.get("boardId") != state["boardId"]):
        return "trello.card.moved"
    return "trello.card.updated"


class TrelloConnector:
    """Trello REST -> core:WorkItem mirror on the #7881 event feed."""

    provider = "trello"

    def __init__(self, config: dict[str, Any] | None = None, api=None, *,
                 transport: Callable[..., Any] | None = None,
                 clock: Callable[[], datetime] | None = None):
        cfg = dict(config or {})
        # Env-first (#324 pattern): distinguish "unset" from "set to empty" so
        # the manifest's stripped config ("api_key": "") never shadows a real
        # TRELLO_API_KEY / TRELLO_TOKEN environment value.
        env_key = os.environ.get("TRELLO_API_KEY")
        env_token = os.environ.get("TRELLO_TOKEN")
        self.api_key = (env_key if env_key is not None
                        else _clean_text(cfg.get("api_key")))
        self.token = (env_token if env_token is not None
                      else _clean_text(cfg.get("token")))
        self.board_ids = _normalize_board_ids(
            cfg.get("board_ids") or cfg.get("boards"))
        try:
            limit = int(cfg.get("limit") or _DEFAULT_PAGE_LIMIT)
        except (TypeError, ValueError):
            limit = _DEFAULT_PAGE_LIMIT
        self.limit = max(1, min(limit, _MAX_PAGE_LIMIT))
        try:
            self.max_pages = max(1, min(int(cfg.get("max_pages")
                                             or _DEFAULT_MAX_PAGES),
                                         _MAX_PAGES_HARD))
        except (TypeError, ValueError):
            self.max_pages = _DEFAULT_MAX_PAGES
        self.include_comments = bool(cfg.get("include_comments", True))
        self.api = api
        self._transport = transport or _http_json
        self._clock = clock or (lambda: datetime.now(UTC))

    # ── credentials / transport ────────────────────────────────────

    def _credentials_active(self, connector: Mapping[str, Any] | None,
                            credential: str | None) -> tuple[str, str]:
        """Resolve the TENANT credential for a sync job.

        The user token must come from the connector's decrypted credential —
        never from the process environment: a credential-less or malformed
        connector row falling back to an ambient ``TRELLO_TOKEN`` would mirror
        the env owner's Trello workspace into another tenant's graph. The API
        key is app-level/public, so the connector config or ``TRELLO_API_KEY``
        is an acceptable source for it.
        """
        config: Mapping[str, Any] = {}
        if isinstance(connector, Mapping):
            raw_config = connector.get("config")
            if isinstance(raw_config, Mapping):
                config = raw_config
        api_key = _clean_text(config.get("api_key")) or self.api_key.strip()
        token = ""
        if isinstance(credential, str) and credential.strip():
            raw = credential.strip()
            if raw.startswith("{"):
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if not isinstance(parsed, Mapping):
                    raise TrelloAPIError(
                        "trello_credentials_missing", permanent=True)
                # The app key is server-owned, so the live config / TRELLO_API_KEY
                # wins over the copy frozen into the credential at connect time;
                # otherwise rotating the key never reaches a connected tenant.
                api_key = (api_key
                           or _clean_text(parsed.get("api_key"))
                           or _clean_text(parsed.get("key")))
                token = (_clean_text(parsed.get("token"))
                         or _clean_text(parsed.get("access_token")))
            else:
                # A bare credential string is the user token; the api key
                # still comes from the connector config or environment.
                token = _clean_text(raw)
        if not api_key or not token:
            raise TrelloAPIError("trello_credentials_missing", permanent=True)
        return api_key, token

    def _credentials_or_raise(self, api_key: str | None = None,
                              token: str | None = None) -> tuple[str, str]:
        key = _clean_text(api_key) or self.api_key.strip()
        tok = _clean_text(token) or self.token.strip()
        if not key or not tok:
            raise TrelloAPIError("trello_credentials_missing", permanent=True)
        return key, tok

    def _poll_options(self, connector: Mapping[str, Any] | None
                      ) -> tuple[bool, int, int]:
        """Per-connector poll settings: (include_comments, limit, max_pages).

        The adapter instance is shared across tenants (registered once in the
        worker), so a connector row's own config is the tenant's choice; the
        instance/manifest values are only the defaults.
        """
        cfg: Mapping[str, Any] = {}
        if isinstance(connector, Mapping):
            raw = connector.get("config")
            if isinstance(raw, Mapping):
                cfg = raw
        include_comments = self.include_comments
        if "include_comments" in cfg:
            include_comments = bool(cfg.get("include_comments"))
        limit = self.limit
        if cfg.get("limit") is not None:
            try:
                limit = max(1, min(int(cfg.get("limit")), _MAX_PAGE_LIMIT))
            except (TypeError, ValueError):
                limit = self.limit
        max_pages = self.max_pages
        if cfg.get("max_pages") is not None:
            try:
                max_pages = max(1, min(int(cfg.get("max_pages")),
                                       _MAX_PAGES_HARD))
            except (TypeError, ValueError):
                max_pages = self.max_pages
        return include_comments, limit, max_pages

    def _get(self, path: str, params: Mapping[str, Any] | None, *,
             api_key: str, token: str) -> Any:
        merged = dict(params or {})
        merged["key"] = api_key
        merged["token"] = token
        return self._transport("GET", path, merged)

    # ── discovery / validation (used by the hosted enable path) ────

    def validate_token(self, *, api_key: str | None = None,
                       token: str | None = None) -> dict[str, Any]:
        """Verify credentials with GET /1/members/me; return the member."""
        key, tok = self._credentials_or_raise(api_key, token)
        data = self._get(
            "/members/me", {"fields": "id,username,fullName"},
            api_key=key, token=tok)
        if not isinstance(data, Mapping) or not data.get("id"):
            raise TrelloAPIError("trello_auth_failed", permanent=True)
        return {
            "id": _clean_text(data.get("id")),
            "username": _clean_text(data.get("username")),
            "fullName": _clean_text(data.get("fullName")),
        }

    def list_boards(self, *, api_key: str | None = None,
                    token: str | None = None,
                    include_closed: bool = False) -> list[dict[str, Any]]:
        """Boards visible to the token (the board picker for connect)."""
        key, tok = self._credentials_or_raise(api_key, token)
        data = self._get(
            "/members/me/boards",
            {
                "fields": "id,name,url,closed,dateLastActivity",
                "filter": "all" if include_closed else "open",
            },
            api_key=key, token=tok,
        )
        boards = data if isinstance(data, list) else []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for board in boards:
            if not isinstance(board, Mapping):
                continue
            bid = _clean_text(board.get("id"))
            if not bid or bid in seen:
                continue
            seen.add(bid)
            out.append({
                "id": bid,
                "name": _clean_text(board.get("name")),
                "url": _clean_text(board.get("url")),
                "closed": bool(board.get("closed")),
            })
        out.sort(key=lambda b: (b["name"].lower(), b["id"]))
        return out

    # ── board scanning ─────────────────────────────────────────────

    def _configured_boards(self, connector: Mapping[str, Any] | None) -> tuple[str, ...]:
        if isinstance(connector, Mapping):
            raw_config = connector.get("config")
            if isinstance(raw_config, Mapping):
                ids = _normalize_board_ids(
                    raw_config.get("board_ids") or raw_config.get("boards"))
                if ids:
                    return ids
        return self.board_ids

    def _fetch_board(self, board_id: str, *, api_key: str,
                     token: str) -> Mapping[str, Any] | None:
        try:
            data = self._get(
                f"/boards/{urllib.parse.quote(board_id, safe='')}",
                {"fields": "id,name,url,closed,dateLastActivity"},
                api_key=api_key, token=token)
        except TrelloAPIError as exc:
            if exc.code == "trello_not_found":
                return None
            raise
        if not isinstance(data, Mapping) or not _clean_text(data.get("id")):
            return None
        return data

    def _probe_card(self, card_id: str, *, api_key: str,
                    token: str) -> dict[str, Any] | None:
        """``GET /cards/{id}`` — the card itself, or None ONLY when it is gone.

        Disambiguates "removed from every watched board" from "moved to a
        board this connector does not poll": only the upstream 404 proves a
        deletion, so a live card is never labelled ``trello.card.deleted``.
        A 400/other request error or a malformed response is NOT proof the
        card is gone — return a non-None "still unknown/alive" value so the
        caller keeps the mirrored state and re-probes after the probe
        throttle window (<=1h).
        """
        try:
            data = self._get(
                f"/cards/{urllib.parse.quote(card_id, safe='')}",
                {"fields": "id,idBoard,idList,closed,dateLastActivity"},
                api_key=api_key, token=token)
        except TrelloAPIError as exc:
            if exc.code == "trello_not_found":
                return None
            if exc.code == "trello_auth_failed":
                # One unreadable CARD must not park the connector either: a
                # board the member lost access to returns 403 while the token
                # itself is fine. Confirm the credential; a genuinely revoked
                # token raises from validate_token and stays fatal.
                self.validate_token(api_key=api_key, token=token)
                logger.warning(
                    "Trello card %s probe denied but the token is valid — "
                    "keeping mirrored state until the next probe window (<=1h)",
                    card_id)
                return {"id": card_id, "probe": "unknown"}
            if exc.code == "trello_request_failed":
                logger.warning(
                    "Trello card %s probe failed (%s) — keeping mirrored "
                    "state until the next probe window (<=1h)",
                    card_id, exc.code)
                return {"id": card_id, "probe": "unknown"}
            raise
        if not isinstance(data, Mapping):
            logger.warning(
                "Trello card %s probe returned a malformed payload — "
                "keeping mirrored state until the next probe window (<=1h)",
                card_id)
            return {"id": card_id, "probe": "unknown"}
        return dict(data)

    def _skip_unreadable_board(self, exc: TrelloAPIError, board_id: str, *,
                               api_key: str, token: str) -> bool:
        """Decide whether one board's read failure should skip that board.

        One unreadable board — gone (404), rejected (400), or access revoked
        while the token still works (401/403 after validating the token) —
        must not dead-letter the tenant's whole connector. Returns True when
        the caller should skip the board; returns False for fatal errors so
        the caller re-raises them.
        """
        if exc.code in ("trello_not_found", "trello_request_failed"):
            logger.warning(
                "Trello board %s not readable (%s) — skipped this poll",
                board_id, exc.code)
            return True
        if exc.code == "trello_auth_failed":
            # Access to ONE board can be revoked while the token still works,
            # so confirm the credential before letting a single board fail the
            # sync. A bad token raises here and stays fatal.
            self.validate_token(api_key=api_key, token=token)
            logger.warning(
                "Trello board %s denied but the token is valid — skipped "
                "this poll", board_id)
            return True
        return False

    def _polled_boards(self, connector: Mapping[str, Any] | None, *,
                       api_key: str, token: str) -> list[dict[str, Any]]:
        configured = self._configured_boards(connector)
        if configured:
            boards: list[dict[str, Any]] = []
            for board_id in configured:
                try:
                    board = self._fetch_board(board_id, api_key=api_key,
                                              token=token)
                except TrelloAPIError as exc:
                    if self._skip_unreadable_board(
                            exc, board_id, api_key=api_key, token=token):
                        continue
                    raise
                if board is None:
                    logger.warning(
                        "Trello configured board %s not found or inaccessible "
                        "— skipped this poll", board_id)
                    continue
                boards.append(dict(board))
            return boards
        return self.list_boards(api_key=api_key, token=token,
                                include_closed=False)

    def _fetch_lists(self, board_id: str, *, api_key: str,
                     token: str) -> dict[str, dict[str, Any]]:
        data = self._get(
            f"/boards/{urllib.parse.quote(board_id, safe='')}/lists",
            {"fields": "id,name,closed,pos", "filter": "all"},
            api_key=api_key, token=token)
        out: dict[str, dict[str, Any]] = {}
        for row in data if isinstance(data, list) else []:
            if not isinstance(row, Mapping):
                continue
            lid = _clean_text(row.get("id"))
            if lid:
                out[lid] = {"id": lid, "name": _clean_text(row.get("name")),
                            "closed": bool(row.get("closed"))}
        return out

    def _fetch_labels(self, board_id: str, *, api_key: str,
                      token: str) -> dict[str, dict[str, Any]]:
        data = self._get(
            f"/boards/{urllib.parse.quote(board_id, safe='')}/labels",
            {"fields": "id,name,color", "limit": 1000},
            api_key=api_key, token=token)
        out: dict[str, dict[str, Any]] = {}
        for row in data if isinstance(data, list) else []:
            if not isinstance(row, Mapping):
                continue
            lid = _clean_text(row.get("id"))
            if lid:
                out[lid] = {"name": _clean_text(row.get("name")),
                            "color": _clean_text(row.get("color"))}
        return out

    def _fetch_cards_with_status(
            self, board_id: str, *, api_key: str, token: str,
            limit: int | None = None,
            max_pages: int | None = None) -> tuple[list[dict[str, Any]], bool]:
        """Fetch a board's cards, paging with ``limit`` + ``before``.

        Returns ``(cards, truncated)``. ``truncated=True`` means the walk
        stopped at ``max_pages`` (or a repeated page anchor) while the board
        still had more cards: the caller MUST NOT diff that partial list
        against the cursor for deletions — doing so would tombstone live cards.
        """
        page_limit = limit if limit is not None else self.limit
        page_limit = max(1, min(int(page_limit), _MAX_PAGE_LIMIT))
        pages = max_pages if max_pages is not None else self.max_pages
        cards: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_before: set[str] = set()
        before = ""
        truncated = False
        quote_id = urllib.parse.quote(board_id, safe="")
        for page_index in range(pages):
            params: dict[str, Any] = {
                "fields": _CARD_FIELDS,
                "filter": "all",
                # `before` is a CREATION-TIME filter, so the walk needs the one
                # ordering Trello documents that is coherent with it: `-id`
                # reverse-id (newest first). The default `none` follows board
                # order, where page 2 can silently skip cards past the limit —
                # and a short page then reads as a COMPLETE scan, tombstoning
                # live WorkItems.
                "sort": "-id",
                "limit": page_limit,
                "checklists": "all",
                "checkItems": "all",
                "checkItem_fields": "id,name,state,pos",
                "checklist_fields": "id,name,pos",
            }
            if before:
                params["before"] = before
            data = self._get(f"/boards/{quote_id}/cards", params,
                             api_key=api_key, token=token)
            if not isinstance(data, list):
                truncated = True
                break
            page = [row for row in data if isinstance(row, Mapping)]
            for card in page:
                cid = _clean_text(card.get("id"))
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    cards.append(dict(card))
            if len(data) < page_limit or not page:
                break
            next_before = _clean_text(page[-1].get("id"))
            if not next_before or next_before in seen_before:
                # A repeated anchor means we could not establish completeness.
                truncated = True
                break
            if page_index == pages - 1:
                truncated = True
                break
            seen_before.add(next_before)
            before = next_before
        return cards, truncated

    def _fetch_cards(self, board_id: str, *, api_key: str, token: str,
                     limit: int | None = None,
                     max_pages: int | None = None) -> list[dict[str, Any]]:
        cards, _truncated = self._fetch_cards_with_status(
            board_id, api_key=api_key, token=token, limit=limit,
            max_pages=max_pages)
        return cards

    def _fetch_board_comments(self, board_id: str, *, api_key: str,
                              token: str, include_comments: bool = True,
                              max_pages: int | None = None
                              ) -> tuple[dict[str, list[dict[str, str]]], bool]:
        """Fetch card comments for the board, grouped by card id.

        One paged board-actions read instead of one request per card keeps a
        large board inside Trello's 100 req / 10 s token budget. Returns
        ``(by_card, truncated)`` so the caller can surface a truncated scan.
        """
        if not include_comments:
            return {}, False
        pages = max_pages if max_pages is not None else self.max_pages
        by_card: dict[str, list[dict[str, str]]] = {}
        seen_before: set[str] = set()
        before = ""
        truncated = False
        quote_id = urllib.parse.quote(board_id, safe="")
        for page_index in range(pages):
            params: dict[str, Any] = {
                "filter": "commentCard",
                "limit": _MAX_PAGE_LIMIT,
                "fields": "id,date,data",
                "memberCreator": "true",
                "memberCreator_fields": "id,username,fullName",
            }
            if before:
                params["before"] = before
            data = self._get(f"/boards/{quote_id}/actions", params,
                             api_key=api_key, token=token)
            if not isinstance(data, list):
                truncated = True
                break
            if not data:
                break
            actions = [row for row in data if isinstance(row, Mapping)]
            for action in actions:
                payload = action.get("data")
                payload = payload if isinstance(payload, Mapping) else {}
                card = payload.get("card")
                card_id = (_clean_text(card.get("id"))
                           if isinstance(card, Mapping) else "")
                if not card_id:
                    continue
                creator = action.get("memberCreator")
                creator = creator if isinstance(creator, Mapping) else {}
                author = (_clean_text(creator.get("fullName"))
                          or _clean_text(creator.get("username")))
                by_card.setdefault(card_id, []).append({
                    "id": _clean_text(action.get("id")),
                    "date": _clean_text(action.get("date")),
                    "author": author,
                    "text": _clean_text(payload.get("text")),
                })
            if len(data) < _MAX_PAGE_LIMIT or not actions:
                break
            next_before = _clean_text(actions[-1].get("id"))
            if not next_before or next_before in seen_before:
                truncated = True
                break
            if page_index == pages - 1:
                truncated = True
                break
            seen_before.add(next_before)
            before = next_before
        for card_id in by_card:
            by_card[card_id] = _comments_of(by_card[card_id])
        return by_card, truncated

    def _scan_boards(self, *, api_key: str, token: str,
                     connector: Mapping[str, Any] | None,
                     include_comments: bool | None = None,
                     page_limit: int | None = None,
                     max_pages: int | None = None
                     ) -> list[dict[str, Any]]:
        """Fetch and normalize every card on every polled board."""
        if include_comments is None:
            include_comments = self.include_comments
        scanned: list[dict[str, Any]] = []
        for board in self._polled_boards(connector, api_key=api_key,
                                         token=token):
            board_id = _clean_text(board.get("id"))
            if not board_id:
                continue
            try:
                lists = self._fetch_lists(board_id, api_key=api_key,
                                          token=token)
                labels = self._fetch_labels(board_id, api_key=api_key,
                                            token=token)
                cards, cards_truncated = self._fetch_cards_with_status(
                    board_id, api_key=api_key, token=token,
                    limit=page_limit, max_pages=max_pages)
                comments, comments_truncated = self._fetch_board_comments(
                    board_id, api_key=api_key, token=token,
                    include_comments=include_comments, max_pages=max_pages)
            except TrelloAPIError as exc:
                if self._skip_unreadable_board(
                        exc, board_id, api_key=api_key, token=token):
                    continue
                raise
            entry = {
                "board": board,
                "list_by_id": lists,
                "label_by_id": labels,
                "cards": cards,
                "cards_truncated": cards_truncated,
                "comments_by_card": comments,
                "comments_truncated": comments_truncated,
            }
            scanned.append(entry)
        return scanned

    # ── record builders ────────────────────────────────────────────

    def _records_for_state(self, state: Mapping[str, Any], *, kind: str,
                           occurred_at: str, ended_at: str | None
                           ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build the ObjectRegistered + EventRecorded pair for one card state."""
        object_id = f"trello-card-{state['id']}"
        if state.get("deleted"):
            # A deleted card is known only from opaque cursor fields: omit the
            # display props (never write an empty title over the live Object's
            # title) and flip only the deletion markers.
            obj = {
                "type": "ObjectRegistered",
                "id": object_id,
                "name": _clean_text(state["id"], 200),
                "object_kind": "core:WorkItem",
                "url": state["url"],
                "trelloCardId": state["id"],
                "trelloClosed": True,
                "trelloDeleted": True,
                "trelloContentDigest": state["digest"],
                "trelloUpdatedAt": state["updatedAt"],
            }
            event = {
                "type": "EventRecorded",
                "eventId": object_id,
                "eventKind": kind,
                "subject": f"card:trello:{state['id']}",
                "object": object_id,
                "targetObjectId": object_id,
                "sourceObjectId": object_id,
                "itemState": state["itemState"],
                "endedAt": ended_at,
                "source": f"trello:board:{state['boardId']}",
                "sourceUrl": state["url"],
                "sourceKind": "trello_card",
                "participants": [],
                "observedAt": occurred_at,
            }
            if state.get("createdAt"):
                event["startedAt"] = state["createdAt"]
            return obj, event
        title = state["name"] or state["id"]
        obj: dict[str, Any] = {
            "type": "ObjectRegistered",
            "id": object_id,
            "name": _clean_text(title, 200),
            "object_kind": "core:WorkItem",
            "title": _clean_text(title, 500),
            "url": state["url"],
            "createdAt": state["createdAt"],
            # Mirror props (the projection extras lane persists these and
            # updates them in place on the same Object id).
            "externalId": f"trello:card:{state['id']}",
            "trelloCardId": state["id"],
            "trelloBoardId": state["boardId"],
            "trelloBoardName": state["boardName"],
            "trelloListId": state["listId"],
            "trelloListName": state["listName"],
            "trelloLabels": list(state["labels"]),
            "trelloDue": state["due"],
            "trelloDueComplete": bool(state["dueComplete"]),
            "trelloClosed": bool(state["closed"]),
            "trelloDeleted": bool(state.get("deleted")),
            "trelloDescription": state["description"],
            "trelloCommentCount": int(state["commentCount"]),
            "trelloComments": list(state["comments"]),
            "trelloChecklistTotal": int(state["checklistTotal"]),
            "trelloChecklistDone": int(state["checklistDone"]),
            "trelloChecklists": list(state["checklists"]),
            "trelloUpdatedAt": state["updatedAt"],
            "trelloContentDigest": state["digest"],
        }
        event: dict[str, Any] = {
            "type": "EventRecorded",
            "eventId": object_id,
            "eventKind": kind,
            "subject": f"card:trello:{state['id']}",
            "object": _clean_text(title, 500),
            "targetObjectId": object_id,
            "sourceObjectId": object_id,
            "itemState": state["itemState"],
            "startedAt": state["createdAt"],
            "endedAt": ended_at,
            "source": f"trello:board:{state['boardId']}",
            "sourceUrl": state["url"],
            "sourceKind": "trello_card",
            "participants": [],
            "observedAt": occurred_at,
        }
        return obj, event

    @staticmethod
    def _cursor_entry(state: Mapping[str, Any]) -> dict[str, Any]:
        # Opaque ids/digests/timestamps ONLY. Titles are free text and can
        # contain email/phone shapes the worker's cursor PII gate refuses;
        # storing them here would dead-letter the connector on one card title.
        return {
            "id": state["id"],
            "shortLink": state.get("shortLink") or state["id"],
            "digest": state["digest"],
            "boardId": state["boardId"],
            "listId": state["listId"],
            "createdAt": state.get("createdAt") or "",
            "closed": bool(state["closed"]),
            "deleted": bool(state.get("deleted")),
            "updatedAt": state["updatedAt"],
        }

    # ── event-feed adapter contract ────────────────────────────────

    def poll_events(self, *, connector: Mapping[str, Any],
                    cursor: Mapping[str, Any] | None,
                    credential: str | None) -> ConnectorEventBatch:
        """Cursor-based Trello poll → ConnectorEventBatch (deterministic ids)."""
        from tortoise.connectors.sync_worker import (
            SyncPermanentError,
            SyncRetryableError,
        )

        try:
            api_key, token = self._credentials_active(connector, credential)
        except TrelloAPIError as exc:
            raise SyncPermanentError(exc.code) from None

        cur = dict(cursor or {})
        prev_cards = _decode_cursor_cards(cur.get("cards"))
        now = _iso(self._clock())

        def _raise_sync_error(exc: TrelloAPIError) -> NoReturn:
            if exc.code == "trello_rate_limited":
                raise SyncRetryableError("trello_rate_limited") from None
            if exc.permanent or exc.code in (
                    "trello_auth_failed", "trello_request_failed",
                    "trello_not_found"):
                raise SyncPermanentError(exc.code) from None
            raise SyncRetryableError("trello_api_unavailable") from None

        include_comments, page_limit, max_pages = self._poll_options(connector)
        try:
            scanned = self._scan_boards(
                api_key=api_key, token=token, connector=connector,
                include_comments=include_comments, page_limit=page_limit,
                max_pages=max_pages)
        except TrelloAPIError as exc:
            _raise_sync_error(exc)

        events: list[ConnectorEvent] = []
        new_states: dict[str, dict[str, Any]] = {}
        boards_cursor: dict[str, list[str]] = {}
        polled_board_ids: set[str] = set()
        truncated_board_ids: set[str] = set()
        comments_truncated_any = False
        cards_fetched = 0

        for entry in scanned:
            board = entry["board"]
            board_id = _clean_text(board.get("id"))
            polled_board_ids.add(board_id)
            if entry.get("cards_truncated"):
                truncated_board_ids.add(board_id)
            if entry.get("comments_truncated"):
                comments_truncated_any = True
            card_ids: list[str] = []
            for card in entry["cards"]:
                card_id = _clean_text(card.get("id"))
                if not card_id or card_id in new_states:
                    continue
                cards_fetched += 1
                state = card_record_state(
                    card,
                    board=board,
                    list_by_id=entry["list_by_id"],
                    label_by_id=entry["label_by_id"],
                    comments=entry["comments_by_card"].get(card_id) or [],
                    now=now,
                )
                card_ids.append(card_id)
                previous = prev_cards.get(card_id)
                if (isinstance(previous, Mapping)
                        and _clean_text(previous.get("digest")) == state["digest"]
                        and not previous.get("deleted")):
                    # Unchanged: keep the cursor entry, emit nothing (a re-poll
                    # writes nothing — no journal growth, no version bump).
                    new_states[card_id] = dict(previous)
                    continue
                kind = _transition_kind(
                    previous if isinstance(previous, Mapping) else None, state)
                occurred_at = state["updatedAt"] or now
                ended_at = now if state["closed"] else None
                obj, ev = self._records_for_state(
                    state, kind=kind, occurred_at=occurred_at,
                    ended_at=ended_at)
                object_id = obj["id"]
                events.append(ConnectorEvent(
                    provider="trello",
                    event_id=object_id,
                    event_kind=kind,
                    subject=ev["subject"],
                    occurred_at=ended_at or occurred_at,
                    delivery_key=f"poll:{object_id}:{state['digest'][:16]}",
                    records=(obj, ev),
                    world_coordinate=state["url"],
                    signature=f"{kind}|{state['digest']}",
                ))
                new_states[card_id] = self._cursor_entry(state)
            boards_cursor[board_id] = card_ids

        # Deletions: a card the cursor knew on a board we polled that the API
        # no longer returns. Cards on unselected/unpolled boards are left
        # alone (removing a board from config is not a deletion).
        probes_used = 0
        # Oldest-probed (and never-probed) cards first: with the per-poll cap
        # a plain dict order would re-probe the same head of the list forever
        # and starve the rest of the deletions.
        deletion_order = sorted(
            prev_cards.items(),
            key=lambda item: (
                (_clean_text(item[1].get("probedAt"))
                 if isinstance(item[1], Mapping) else ""),
                item[0]))
        for card_id, previous in deletion_order:
            if card_id in new_states or not isinstance(previous, Mapping):
                continue
            previous_board = _clean_text(previous.get("boardId"))
            if previous_board not in polled_board_ids:
                new_states[card_id] = dict(previous)
                continue
            if previous_board in truncated_board_ids:
                # The card scan stopped at max_pages: absence from a PARTIAL
                # list is not evidence of deletion — keep the state as-is.
                new_states[card_id] = dict(previous)
                continue
            if previous.get("deleted"):
                new_states[card_id] = dict(previous)
                continue
            # Absence from the watched boards is not proof of deletion: the
            # card may have MOVED to a board this connector does not poll.
            # One probe tells the two apart, so a live card is never labelled
            # `deleted` in the graph. Probes are throttled per card and capped
            # per poll so many moved cards cannot exhaust the request budget.
            probed_at = _clean_text(previous.get("probedAt"))
            if (probed_at and _seconds_since(probed_at, now)
                    < _CARD_PROBE_INTERVAL_S):
                new_states[card_id] = dict(previous)
                continue
            if probes_used >= _MAX_CARD_PROBES:
                new_states[card_id] = dict(previous)
                continue
            probes_used += 1
            try:
                alive = self._probe_card(
                    card_id, api_key=api_key, token=token)
            except TrelloAPIError as exc:
                _raise_sync_error(exc)
            if alive is not None:
                # Still exists upstream (or the probe could not answer): keep
                # the mirrored state and re-decide after the throttle window,
                # so a LATER deletion is still detected.
                kept = dict(previous)
                kept["probedAt"] = now
                new_states[card_id] = kept
                continue
            state = card_record_state(
                {"id": card_id}, board={}, deleted=True,
                deleted_prev=previous, now=now)
            state["createdAt"] = (_clean_text(previous.get("createdAt"))
                                  or _board_id_timestamp(card_id))
            obj, ev = self._records_for_state(
                state, kind="trello.card.deleted", occurred_at=now,
                ended_at=now)
            events.append(ConnectorEvent(
                provider="trello",
                event_id=obj["id"],
                event_kind="trello.card.deleted",
                subject=ev["subject"],
                occurred_at=now,
                delivery_key=f"poll:{obj['id']}:deleted:{state['digest'][:16]}",
                records=(obj, ev),
                world_coordinate=state["url"],
                signature=f"trello.card.deleted|{state['digest']}",
            ))
            new_states[card_id] = self._cursor_entry(state)

        cursor_cards = _encode_cursor_cards(_bound_cursor_cards(new_states))
        next_cursor = {
            "schema": 1,
            "cards": cursor_cards,
            "boards": {
                _encode_cursor_id(board_id): [
                    _encode_cursor_id(card_id) for card_id in card_ids]
                for board_id, card_ids in boards_cursor.items()
            },
            "updated_at": now,
        }
        return ConnectorEventBatch(
            events=tuple(events),
            next_cursor=next_cursor,
            metrics={
                "boards": len(polled_board_ids),
                "cards_fetched": cards_fetched,
                "events": len(events),
                "cards_scan_truncated_boards": len(truncated_board_ids),
                "comments_scan_truncated": comments_truncated_any,
            },
        )

    # ── legacy connector-loader surface (poll/ingest) ──────────────

    def poll(self) -> list[dict[str, Any]]:
        """Poll cards → EventRecorded dicts (legacy loader surface).

        Uses the same deterministic event ids as ``poll_events`` so the two
        producers converge on one node per card. This single-tenant loader
        path (manifest ``active: false``) may read ``TRELLO_TOKEN`` from the
        process env; tenant syncs go through ``poll_events`` which requires
        the connector row's own decrypted credential.
        """
        try:
            api_key, token = self._credentials_or_raise()
            scanned = self._scan_boards(
                api_key=api_key, token=token, connector=None)
        except TrelloAPIError as exc:
            logger.warning("Trello poll skipped: %s", exc.code)
            return []
        now = _iso(self._clock())
        events: list[dict[str, Any]] = []
        for entry in scanned:
            board = entry["board"]
            for card in entry["cards"]:
                card_id = _clean_text(card.get("id"))
                if not card_id:
                    continue
                state = card_record_state(
                    card, board=board,
                    list_by_id=entry["list_by_id"],
                    label_by_id=entry["label_by_id"],
                    comments=entry["comments_by_card"].get(card_id) or [],
                    now=now)
                _, event = self._records_for_state(
                    state, kind="trello.card.created",
                    occurred_at=state["updatedAt"] or now,
                    ended_at=now if state["closed"] else None)
                events.append(event)
        return events

    def ingest(self, proj) -> int:
        """Poll + apply to a projection (legacy connector-loader surface).

        The batch is gated before the first ``apply`` (#9068), mirroring the
        other connectors' fold path.
        """
        try:
            api_key, token = self._credentials_or_raise()
            scanned = self._scan_boards(
                api_key=api_key, token=token, connector=None)
        except TrelloAPIError as exc:
            logger.warning("Trello ingest skipped: %s", exc.code)
            return 0
        now = _iso(self._clock())
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        records: list[dict[str, Any]] = []
        for entry in scanned:
            board = entry["board"]
            for card in entry["cards"]:
                card_id = _clean_text(card.get("id"))
                if not card_id:
                    continue
                state = card_record_state(
                    card, board=board,
                    list_by_id=entry["list_by_id"],
                    label_by_id=entry["label_by_id"],
                    comments=entry["comments_by_card"].get(card_id) or [],
                    now=now)
                obj, event = self._records_for_state(
                    state, kind="trello.card.created",
                    occurred_at=state["updatedAt"] or now,
                    ended_at=now if state["closed"] else None)
                pairs.append((obj, event))
                records.append(obj)
                records.append(event)
        from tortoise.connectors import _gate_kinds
        _gate_kinds(proj, records)
        for obj, event in pairs:
            proj.apply(obj)
            proj.apply(event)
        return len(pairs)


# Trello ObjectIds are 24 hex chars whose first 8 encode a Unix timestamp, so an
# all-decimal id is possible and matches the worker's cursor PHONE_SHAPE gate
# (>=10 digits) — which would permanently dead-letter the connector. Prefixing
# every stored id with a non-delimiter, non-digit marker keeps ids opaque and
# never phone-shaped while the "t_" marker is stripped before using an id.
_CURSOR_ID_PREFIX = "t_"


def _encode_cursor_id(value: Any) -> str:
    clean = _clean_text(value)
    return f"{_CURSOR_ID_PREFIX}{clean}" if clean else ""


def _decode_cursor_id(value: Any) -> str:
    clean = _clean_text(value)
    if clean.startswith(_CURSOR_ID_PREFIX):
        return clean[len(_CURSOR_ID_PREFIX):]
    return clean


def _decode_cursor_cards(raw: Any) -> dict[str, dict[str, Any]]:
    """Decode persisted cursor card entries back to raw Trello ids.

    Old cursors written before the prefix existed have no marker and pass
    through unchanged, so an in-flight connector is not stranded.
    """
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_key, raw_entry in raw.items():
        if not isinstance(raw_entry, Mapping):
            continue
        entry = dict(raw_entry)
        for field in ("id", "shortLink", "boardId", "listId"):
            if isinstance(entry.get(field), str):
                entry[field] = _decode_cursor_id(entry.get(field))
        card_id = _clean_text(entry.get("id")) or _decode_cursor_id(raw_key)
        if not card_id:
            continue
        entry["id"] = card_id
        out[card_id] = entry
    return out


def _encode_cursor_cards(
    states: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for raw_cid, raw_state in states.items():
        card_id = _decode_cursor_id(raw_cid)
        entry = dict(raw_state)
        entry["id"] = _encode_cursor_id(entry.get("id") or card_id)
        entry["shortLink"] = _encode_cursor_id(entry.get("shortLink"))
        entry["boardId"] = _encode_cursor_id(entry.get("boardId"))
        entry["listId"] = _encode_cursor_id(entry.get("listId"))
        out[_encode_cursor_id(card_id)] = entry
    return out


def _bound_cursor_cards(
    states: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Bound the committed card-state map's tombstone half.

    Every live card state is kept (idempotent re-poll and temporarily
    unpolled boards require their digests) — the live half is NOT bounded, it
    tracks every card ever mirrored, including boards that later vanish or are
    deselected; deleted-card tombstones are trimmed oldest-first by
    ``updatedAt`` at ``_MAX_CURSOR_DELETED``.
    """
    out = {cid: dict(state) for cid, state in states.items()
           if not state.get("deleted")}
    tombstones = sorted(
        ((cid, state) for cid, state in states.items()
         if state.get("deleted")),
        key=lambda item: _clean_text(item[1].get("updatedAt")),
        reverse=True,
    )
    for cid, state in tombstones[:_MAX_CURSOR_DELETED]:
        out[cid] = dict(state)
    return out
