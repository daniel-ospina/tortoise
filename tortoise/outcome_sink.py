"""Vendor-agnostic ``KnowledgeProvider`` + ``OutcomeSink`` contract (`dmeer.outcome_sink.v1`).

The bidirectional seam between DMeer (or any strategy client) and Tortoise:

* ``KnowledgeProvider`` serves the distilled strategy portfolio
  (``tortoise.talking_points.v1``) and its invalidation cursor.
* ``OutcomeSink`` accepts ONLY distilled talking-point receipts, edit-drift
  telemetry, and aggregate metric snapshots, validating the exact
  ``dmeer.outcome_sink.v1`` payload shape at runtime.

D4 boundary — fail closed, zero writes: raw daily post bodies, raw reply text,
and bulk scraped competitor feeds are refused. Every field is closed
(``additionalProperties: false`` at every level); unknown keys are rejected with
a typed refusal before any ledger/graph write can occur.

Idempotency: ingestion is keyed by ``(graph_id, receipt_id, metrics_snapshot.window)``
so re-sending the same snapshot never duplicates a reading.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable
from urllib.parse import urlsplit

from .numeric_domain import _INT64_MAX
from .talking_points import (
    InvalidISO8601Error,
    KnowledgeProvider,
    TortoiseKnowledgeProvider,
    parse_strict_iso8601,
    resolve_graph_scope,
)

__all__ = [
    "FORBIDDEN_RAW_CORPUS_KEYS",
    "OUTCOME_EVENT_ID_HEX_LEN",
    "OUTCOME_EVENT_ID_PATTERN",
    "OUTCOME_EVENT_ID_PREFIX",
    "OUTCOME_SINK_SCHEMA_VERSION",
    "D4RawCorpusRefusal",
    "KnowledgeProvider",
    "OutcomeSink",
    "OutcomeSinkConflictError",
    "OutcomeSinkCorruptionError",
    "OutcomeSinkError",
    "OutcomeSinkProtocol",
    "OutcomeSinkRefusal",
    "OutcomeSinkScopeError",
    "OutcomeSinkUnavailableError",
    "OutcomeSinkValidationError",
    "TortoiseKnowledgeProvider",
    "TortoiseOutcomeSink",
    "ValidatedPgReceipt",
    "build_outcome_event_spec",
    "derive_outcome_identity",
    "parse_outcome_sink_json",
    "validate_outcome_sink_payload",
]

OUTCOME_SINK_SCHEMA_VERSION = "dmeer.outcome_sink.v1"
OUTCOME_EVENT_ID_PREFIX = "outcome_receipt_"
OUTCOME_EVENT_ID_HEX_LEN = 24
OUTCOME_EVENT_ID_PATTERN = (
    rf"^{OUTCOME_EVENT_ID_PREFIX}[0-9a-f]{{{OUTCOME_EVENT_ID_HEX_LEN}}}$"
)

OUTCOME_SINK_FIELDS: tuple[str, ...] = (
    "schema_version",
    "receipt_id",
    "post_id",
    "workspace_id",
    "account",
    "platform",
    "artifact_kind",
    "format",
    "draft_tps",
    "final_tps",
    "added_tps",
    "removed_tps",
    "retained_tps",
    "edit_classification",
    "edit_distance",
    "tier",
    "published_at",
    "metrics_snapshot",
)

METRIC_FIELDS: tuple[str, ...] = (
    "window",
    "impressions",
    "likes",
    "replies",
    "reposts",
    "saves",
    "profile_visits",
    "follow_backs",
)

PLATFORMS = frozenset({"twitter", "linkedin"})
ARTIFACT_KINDS = frozenset({"original", "reply"})
FORMATS = frozenset({"text", "image", "thread", "breakdown", "reply"})
EDIT_CLASSIFICATIONS = frozenset({
    "verbatim", "polish", "reframed", "pivoted", "unclassified",
})
TIERS = frozenset({"crm_warm", "own_follower", "icp_stranger"})
METRIC_WINDOWS = frozenset({"24h", "72h", "7d"})

#: Raw-corpus field names refused at any level by the D4 boundary.
FORBIDDEN_RAW_CORPUS_KEYS = frozenset({
    "body",
    "post_body",
    "postbody",
    "post_text",
    "posttext",
    "post_content",
    "postcontent",
    "reply_text",
    "replytext",
    "reply_body",
    "replybody",
    "raw_text",
    "rawtext",
    "raw_body",
    "rawbody",
    "raw_post",
    "rawpost",
    "raw_posts",
    "rawposts",
    "raw_reply",
    "rawreply",
    "raw_replies",
    "rawreplies",
    "scraped_feed",
    "scrapedfeed",
    "scraped_posts",
    "scrapedposts",
    "competitor_posts",
    "competitorposts",
    "competitor_feed",
    "competitorfeed",
    "competitor_content",
    "competitorcontent",
    "daily_posts",
    "dailyposts",
    "daily_replies",
    "dailyreplies",
    "text",
    "content",
    "body_text",
    "bodytext",
    "posts",
    "replies",
    "feed",
    "corpus",
    "documents",
    "html",
    "article",
    "email",
    "email_address",
    "phone",
    "phone_number",
    "contact",
})

_MISSING = object()
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_SAFE_ACCOUNT_RE = re.compile(r"^@?[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")
_EMAIL_LOCAL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-",
)
_EMAIL_DOMAIN_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-",
)
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_TWITTER_POST_HOSTS = frozenset({
    "x.com", "www.x.com", "twitter.com", "www.twitter.com",
})
_LINKEDIN_POST_HOSTS = frozenset({
    "linkedin.com", "www.linkedin.com",
})
_CANONICAL_POST_HOSTS = _TWITTER_POST_HOSTS | _LINKEDIN_POST_HOSTS
_TWITTER_POST_PATH_RE = re.compile(
    r"^/(?:i/web|[A-Za-z0-9_]{1,15})/status/[0-9]{1,25}/?$",
)
_LINKEDIN_POST_PATH_RE = re.compile(
    r"^(?:/feed/update/urn:li:(?:activity|share|ugcPost):[0-9]{1,25}"
    r"|/posts/[A-Za-z0-9-]{1,100}_(?:activity|share|ugcPost)-[0-9]{1,25}-[A-Za-z0-9_-]{1,12})/?$",
)
_MAX_JSON_NESTING_DEPTH = 32
_PRIVATE_URL_PARAM_TOKENS = (
    "token=", "auth=", "secret=", "key=", "sig=", "signature=",
    "email=", "phone=", "utm_", "session=",
)
_DISCLOSURE_KEYS = frozenset({
    "cache_fold_denied", "residency", "used_mb", "limit_mb", "cache_fold",
})
_CACHE_FOLD_KEYS = frozenset({
    "outcome", "dimension", "used", "limit", "allowance", "estimated", "detail",
})
_WRAPPER_LINK_ATTRS = ("_inner", "_sdk", "sdk", "_wrapped")
_PG_RECEIPT_COLUMNS = (
    "org_id", "graph_id", "receipt_id", "metrics_window", "event_id",
    "schema_version", "payload_json", "cache_fold_disclosure",
    "commit_attempt_id", "created_at",
)


class OutcomeSinkError(ValueError):
    """Base typed refusal for ``dmeer.outcome_sink.v1``."""

    code: ClassVar[str] = "outcome_sink_refused"

    def __init__(self, message: str, *, field: str | None = None) -> None:
        self.field = field
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "field": self.field, "error": str(self)}


class OutcomeSinkRefusal(OutcomeSinkError):
    """Any strict payload refusal (typed, zero-write)."""

    code: ClassVar[str] = "outcome_sink_refused"


class OutcomeSinkValidationError(OutcomeSinkRefusal):
    """Schema/range/enum violation in a payload or unknown field."""

    code: ClassVar[str] = "outcome_sink_invalid"


class D4RawCorpusRefusal(OutcomeSinkRefusal):
    """D4 boundary refusal: a payload attempted to ingest raw corpus content."""

    code: ClassVar[str] = "d4_raw_corpus_refused"


class OutcomeSinkScopeError(OutcomeSinkRefusal):
    """A graph_id was missing or crossed the sink's declared graph scope."""

    code: ClassVar[str] = "outcome_sink_scope_refused"


class OutcomeSinkConflictError(OutcomeSinkRefusal):
    """A re-sent idempotency key carries a different payload than the stored one."""

    code: ClassVar[str] = "outcome_sink_conflict"


class OutcomeSinkCorruptionError(OutcomeSinkError):
    """A stored receipt row or graph/SQLite mirror is corrupt or inconsistent."""

    code: ClassVar[str] = "outcome_sink_corrupt"


class OutcomeSinkUnavailableError(OutcomeSinkError):
    """Storage, record binding, or durable verification is unavailable."""

    code: ClassVar[str] = "outcome_sink_unavailable"


@dataclass(frozen=True)
class ValidatedPgReceipt:
    """Strictly validated 10-column row from ``public.outcome_sink_receipts``."""

    org_id: str
    graph_id: str
    receipt_id: str
    metrics_window: str
    event_id: str
    schema_version: str
    payload: dict[str, Any]
    cache_fold_disclosure: dict[str, Any] | None
    commit_attempt_id: uuid.UUID
    created_at: datetime


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise OutcomeSinkValidationError(
                "duplicate JSON key is refused",
            )
        out[key] = value
    return out


def _reject_nonfinite_json(token: str) -> Any:
    raise OutcomeSinkValidationError(
        f"non-finite JSON numeric constant is refused ({token!r})",
    )


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise OutcomeSinkValidationError("non-finite JSON numeric value is refused")
    return value


def _check_json_nesting_depth(text: str, max_depth: int = _MAX_JSON_NESTING_DEPTH) -> None:
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise OutcomeSinkValidationError(
                    "request body JSON nesting exceeds maximum depth",
                )
        elif ch in "}]" and depth > 0:
            depth -= 1


def parse_outcome_sink_json(raw_bytes: bytes) -> dict[str, Any]:
    """Strictly decode one JSON object without duplicate keys, deep nesting, or non-finite numbers."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise OutcomeSinkValidationError("request body must be valid UTF-8 JSON") from None
    _check_json_nesting_depth(text)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite_json,
            parse_float=_parse_finite_json_float,
        )
    except OutcomeSinkError:
        raise
    except (TypeError, ValueError, RecursionError):
        raise OutcomeSinkValidationError("request body must be valid JSON") from None
    if not isinstance(parsed, dict):
        raise OutcomeSinkValidationError("dmeer.outcome_sink.v1 payload must be a JSON object")
    return parsed


def _contains_email_like(value: str) -> bool:
    """Linear O(n) check for an email-like substring without regex backtracking."""
    start = 0
    n = len(value)
    while True:
        at = value.find("@", start)
        if at < 0:
            return False
        start = at + 1
        if at == 0 or value[at - 1] not in _EMAIL_LOCAL_CHARS:
            continue
        end = at + 1
        while end < n and value[end] in _EMAIL_DOMAIN_CHARS:
            end += 1
        domain = value[at + 1 : end].rstrip(".")
        dot = domain.rfind(".")
        if dot <= 0:
            continue
        tld = domain[dot + 1 :]
        if len(tld) >= 2 and tld.isascii() and tld.isalpha():
            return True


def _check_d4_string_value(
    value: str,
    field: str,
    *,
    allow_canonical_post_url: bool = False,
    platform: str | None = None,
) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise OutcomeSinkValidationError(
            f"{field} must not contain control characters", field=field,
        )
    if _contains_email_like(value):
        raise D4RawCorpusRefusal(
            f"D4 boundary refused email-like value in {field}", field=field,
        )
    lower = value.lower()
    if any(tok in lower for tok in _PRIVATE_URL_PARAM_TOKENS):
        raise D4RawCorpusRefusal(
            f"D4 boundary refused private URL parameter in {field}", field=field,
        )
    if _URL_SCHEME_RE.match(value):
        if not allow_canonical_post_url:
            raise D4RawCorpusRefusal(
                f"D4 boundary refused URL value in {field}", field=field,
            )
        if len(value) > 512:
            raise OutcomeSinkValidationError(
                f"{field} exceeds maximum URL length", field=field,
            )
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise OutcomeSinkValidationError(
                f"{field} is not a valid URL", field=field,
            ) from None
        netloc = parsed.netloc.lower()
        if (
            parsed.scheme != "https"
            or "@" in netloc
            or netloc not in _CANONICAL_POST_HOSTS
            or parsed.query
            or parsed.fragment
            or "%" in value
            or "\\" in value
            or any(ch.isspace() for ch in value)
        ):
            raise D4RawCorpusRefusal(
                f"D4 boundary refused non-canonical or unsupported URL in {field}",
                field=field,
            )
        if netloc in _TWITTER_POST_HOSTS:
            valid_post = bool(_TWITTER_POST_PATH_RE.match(parsed.path)) and (
                platform is None or platform == "twitter"
            )
        else:
            valid_post = bool(_LINKEDIN_POST_PATH_RE.match(parsed.path)) and (
                platform is None or platform == "linkedin"
            )
        if not valid_post:
            raise D4RawCorpusRefusal(
                f"D4 boundary refused non-canonical or unsupported URL in {field}",
                field=field,
            )
        return
    if any(ch.isspace() for ch in value):
        raise D4RawCorpusRefusal(
            f"D4 boundary refused whitespace/free-text value in {field}", field=field,
        )


def _validate_identifier(
    payload: Mapping[str, Any],
    field: str,
    *,
    allow_canonical_post_url: bool = False,
    platform: str | None = None,
) -> str:
    value = _nonempty_string(payload, field)
    _check_d4_string_value(
        value,
        field,
        allow_canonical_post_url=allow_canonical_post_url,
        platform=platform,
    )
    if allow_canonical_post_url and _URL_SCHEME_RE.match(value):
        return value
    if not _SAFE_ID_RE.match(value):
        raise OutcomeSinkValidationError(
            f"{field} must match bounded identifier syntax", field=field,
        )
    return value


def _validate_account(payload: Mapping[str, Any]) -> str:
    value = _nonempty_string(payload, "account")
    _check_d4_string_value(value, "account", allow_canonical_post_url=False)
    if not _SAFE_ACCOUNT_RE.match(value):
        raise OutcomeSinkValidationError(
            "account must be a bounded public handle", field="account",
        )
    return value


def _refuse_for_key(key: object, *, container: str) -> None:
    key_text = str(key)
    if key_text.lower() in FORBIDDEN_RAW_CORPUS_KEYS:
        raise D4RawCorpusRefusal(
            f"D4 raw-corpus boundary refused field {container}.{key_text!r}: "
            "only distilled talking-point IDs, edit-drift telemetry, and "
            "aggregate metric snapshots may enter Tortoise",
            field=f"{container}.{key_text}",
        )
    raise OutcomeSinkValidationError(
        f"unknown field {container}.{key_text!r} — dmeer.outcome_sink.v1 is a "
        "closed schema (additionalProperties: false)",
        field=f"{container}.{key_text}",
    )


def _nonempty_string(payload: Mapping[str, Any], field: str) -> str:
    value = payload[field]
    if not isinstance(value, str) or not value.strip():
        raise OutcomeSinkValidationError(
            f"{field} must be a non-empty string", field=field,
        )
    return value


def _strict_choice(payload: Mapping[str, Any], field: str, choices: frozenset[str]) -> str:
    value = payload[field]
    if not isinstance(value, str) or value not in choices:
        raise OutcomeSinkValidationError(
            f"{field} must be one of {', '.join(sorted(choices))}, got {value!r}",
            field=field,
        )
    return value


def _tp_list(payload: Mapping[str, Any], field: str) -> list[str]:
    value = payload[field]
    if not isinstance(value, list):
        raise OutcomeSinkValidationError(
            f"{field} must be an array of talking-point IDs", field=field,
        )
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise OutcomeSinkValidationError(
                f"{field}[{idx}] must be a non-empty string", field=f"{field}[{idx}]",
            )
        if item in seen:
            raise OutcomeSinkValidationError(
                f"{field} contains duplicate talking-point id {item!r}",
                field=f"{field}[{idx}]",
            )
        _check_d4_string_value(item, f"{field}[{idx}]", allow_canonical_post_url=False)
        if not _SAFE_ID_RE.match(item):
            raise OutcomeSinkValidationError(
                f"{field}[{idx}] must match bounded identifier syntax",
                field=f"{field}[{idx}]",
            )
        seen.add(item)
        out.append(item)
    return out


def _validate_metrics_snapshot(raw: object) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise OutcomeSinkValidationError(
            "metrics_snapshot must be an object", field="metrics_snapshot",
        )
    for key in raw:
        if key not in METRIC_FIELDS:
            _refuse_for_key(key, container="metrics_snapshot")
    missing = [field for field in METRIC_FIELDS if field not in raw]
    if missing:
        raise OutcomeSinkValidationError(
            f"metrics_snapshot missing required field(s): {', '.join(missing)}",
            field="metrics_snapshot",
        )
    window = raw["window"]
    if not isinstance(window, str) or window not in METRIC_WINDOWS:
        raise OutcomeSinkValidationError(
            f"metrics_snapshot.window must be one of {', '.join(sorted(METRIC_WINDOWS))}, "
            f"got {window!r}",
            field="metrics_snapshot.window",
        )
    metrics: dict[str, Any] = {"window": window}
    for field in METRIC_FIELDS[1:]:
        value = raw[field]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
            or value > _INT64_MAX
        ):
            raise OutcomeSinkValidationError(
                f"metrics_snapshot.{field} must be a non-negative INT64 integer",
                field=f"metrics_snapshot.{field}",
            )
        metrics[field] = value
    return metrics


def validate_outcome_sink_payload(payload: object) -> dict[str, Any]:
    """Validate a strict ``dmeer.outcome_sink.v1`` payload and return a normalized copy.

    Raises a typed :class:`OutcomeSinkRefusal` subclass on any violation; no
    side effects and no writes occur in this function.
    """
    if not isinstance(payload, Mapping):
        raise OutcomeSinkValidationError(
            "dmeer.outcome_sink.v1 payload must be a JSON object",
        )
    for key in payload:
        if key not in OUTCOME_SINK_FIELDS:
            _refuse_for_key(key, container="payload")
    missing = [field for field in OUTCOME_SINK_FIELDS if field not in payload]
    if missing:
        raise OutcomeSinkValidationError(
            f"payload missing required field(s): {', '.join(missing)}",
            field=missing[0],
        )
    schema_version = payload["schema_version"]
    if schema_version != OUTCOME_SINK_SCHEMA_VERSION:
        raise OutcomeSinkValidationError(
            f"schema_version must be {OUTCOME_SINK_SCHEMA_VERSION!r}, "
            f"got {schema_version!r}",
            field="schema_version",
        )
    platform = _strict_choice(payload, "platform", PLATFORMS)
    out: dict[str, Any] = {
        "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
        "receipt_id": _validate_identifier(payload, "receipt_id"),
        "post_id": _validate_identifier(
            payload, "post_id", allow_canonical_post_url=True, platform=platform,
        ),
        "workspace_id": _validate_identifier(payload, "workspace_id"),
        "account": _validate_account(payload),
        "platform": platform,
        "artifact_kind": _strict_choice(payload, "artifact_kind", ARTIFACT_KINDS),
        "format": _strict_choice(payload, "format", FORMATS),
    }
    for field in ("draft_tps", "final_tps", "added_tps", "removed_tps", "retained_tps"):
        out[field] = _tp_list(payload, field)
    draft_set = set(out["draft_tps"])
    final_set = set(out["final_tps"])
    expected_diff = {
        "added_tps": final_set - draft_set,
        "removed_tps": draft_set - final_set,
        "retained_tps": draft_set & final_set,
    }
    for field, expected in expected_diff.items():
        if set(out[field]) != expected:
            raise OutcomeSinkValidationError(
                f"{field} must equal {sorted(expected)} (derived from draft_tps/final_tps), "
                f"got {out[field]!r}",
                field=field,
            )
    out["edit_classification"] = _strict_choice(
        payload, "edit_classification", EDIT_CLASSIFICATIONS,
    )
    distance = payload["edit_distance"]
    if isinstance(distance, bool) or not isinstance(distance, (int, float)):
        raise OutcomeSinkValidationError(
            "edit_distance must be a finite number in [0, 1]",
            field="edit_distance",
        )
    if isinstance(distance, int):
        if not (0 <= distance <= 1):
            raise OutcomeSinkValidationError(
                "edit_distance must be a finite number in [0, 1]",
                field="edit_distance",
            )
        normalized_distance = float(distance)
    else:
        if not math.isfinite(distance) or not (0.0 <= distance <= 1.0):
            raise OutcomeSinkValidationError(
                "edit_distance must be a finite number in [0, 1]",
                field="edit_distance",
            )
        normalized_distance = distance
    out["edit_distance"] = normalized_distance
    tier = payload["tier"]
    if tier is not None and (not isinstance(tier, str) or tier not in TIERS):
        raise OutcomeSinkValidationError(
            f"tier must be one of {', '.join(sorted(TIERS))} or null, got {tier!r}",
            field="tier",
        )
    out["tier"] = tier
    published_at = payload["published_at"]
    try:
        parse_strict_iso8601(published_at, field="published_at")
    except InvalidISO8601Error as exc:
        raise OutcomeSinkValidationError(str(exc), field="published_at") from None
    out["published_at"] = published_at
    out["metrics_snapshot"] = _validate_metrics_snapshot(payload["metrics_snapshot"])
    return out


_INGEST_LOCKS_GUARD = threading.Lock()
_INGEST_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}


def _ingest_lock(key: tuple[str, str, str]) -> threading.Lock:
    with _INGEST_LOCKS_GUARD:
        lock = _INGEST_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INGEST_LOCKS[key] = lock
        return lock


def _scope_id_from_sdk(sdk: object) -> str | None:
    if sdk is None:
        return None
    return resolve_graph_scope(sdk)


def outcome_sink_key(
    graph_id: str, receipt_id: str, window: str,
) -> tuple[str, str, str]:
    """The idempotency key: ``(graph_id, receipt_id, metrics_snapshot.window)``."""
    return (graph_id, receipt_id, window)


def derive_outcome_identity(
    canonical_graph_id: str, receipt_id: str, window: str,
) -> tuple[str, str]:
    """Return ``(canonical_key, expected_event_id)`` from canonical graph scope."""
    canonical_key = f"{canonical_graph_id}:{receipt_id}:{window}"
    digest = hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()[
        :OUTCOME_EVENT_ID_HEX_LEN
    ]
    return canonical_key, f"{OUTCOME_EVENT_ID_PREFIX}{digest}"


def build_outcome_event_spec(
    canonical_key: str, payload: Mapping[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """Build ``(event_id, event_name, event_props)`` shared by local and hosted paths.

    Strictly excludes ``name``, ``eventKind``, and ``_server_id`` (and never
    writes server receipt metadata like ``cache_fold_disclosure`` or
    ``commit_attempt_id``) from ``event_props``.
    """
    digest = hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()[
        :OUTCOME_EVENT_ID_HEX_LEN
    ]
    event_id = f"{OUTCOME_EVENT_ID_PREFIX}{digest}"
    metrics = payload["metrics_snapshot"]
    event_name = f"Outcome receipt {payload['receipt_id']} ({metrics['window']})"
    event_props: dict[str, Any] = {
        "outcomeSinkSchemaVersion": payload["schema_version"],
        "outcomeSinkKey": canonical_key,
        "receiptId": payload["receipt_id"],
        "postId": payload["post_id"],
        "workspaceId": payload["workspace_id"],
        "account": payload["account"],
        "platform": payload["platform"],
        "artifactKind": payload["artifact_kind"],
        "format": payload["format"],
        "draftTps": json.dumps(payload["draft_tps"]),
        "finalTps": json.dumps(payload["final_tps"]),
        "addedTps": json.dumps(payload["added_tps"]),
        "removedTps": json.dumps(payload["removed_tps"]),
        "retainedTps": json.dumps(payload["retained_tps"]),
        "editClassification": payload["edit_classification"],
        "editDistance": payload["edit_distance"],
        "publishedAt": payload["published_at"],
        "metricsWindow": metrics["window"],
    }
    if payload["tier"] is not None:
        event_props["tier"] = payload["tier"]
    for field in METRIC_FIELDS[1:]:
        event_props[field] = metrics[field]
    return event_id, event_name, event_props


def _is_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and (math.isfinite(value) if isinstance(value, float) else True)
    )


def _validate_stored_outcome_disclosure(raw: object) -> dict[str, Any] | None:
    """Strictly validate a persisted #17485 ``cache_fold_disclosure`` object."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_nonfinite_json)
        except Exception as exc:
            raise OutcomeSinkCorruptionError("stored cache_fold_disclosure is not valid JSON") from exc
    if not isinstance(raw, dict) or set(raw.keys()) != _DISCLOSURE_KEYS:
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure has invalid keys")
    if raw["cache_fold_denied"] is not True or raw["residency"] != "record-only":
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure has invalid marker fields")
    used_mb = raw["used_mb"]
    limit_mb = raw["limit_mb"]
    if not _is_finite_number(used_mb) or not _is_finite_number(limit_mb):
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure has invalid numeric bounds")
    cf = raw["cache_fold"]
    if not isinstance(cf, dict) or set(cf.keys()) != _CACHE_FOLD_KEYS:
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure.cache_fold has invalid keys")
    if cf["outcome"] != "not_applied":
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure.cache_fold.outcome must be 'not_applied'")
    if not isinstance(cf["dimension"], str) or not cf["dimension"].strip():
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure.cache_fold.dimension is invalid")
    if not isinstance(cf["detail"], str) or not cf["detail"].strip():
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure.cache_fold.detail is invalid")
    if not isinstance(cf["estimated"], bool):
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure.cache_fold.estimated must be boolean")
    for key in ("used", "limit", "allowance"):
        if not _is_finite_number(cf[key]):
            raise OutcomeSinkCorruptionError(f"stored cache_fold_disclosure.cache_fold.{key} is invalid")
    if used_mb != cf["used"] or limit_mb != cf["limit"]:
        raise OutcomeSinkCorruptionError("stored cache_fold_disclosure numeric fields disagree with cache_fold")
    # Also reject int-vs-float mismatch? No, numeric equality is exact for integers and floats; ensure non-bool already checked.
    return copy.deepcopy(raw)


def _validate_pg_receipt_row(
    row: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    expected_receipt_id: str,
    expected_window: str,
) -> ValidatedPgReceipt:
    """Strictly validate ALL 10 columns of ``public.outcome_sink_receipts`` before branching."""
    if isinstance(row, Mapping):
        if not all(col in row for col in _PG_RECEIPT_COLUMNS):
            raise OutcomeSinkCorruptionError("stored receipt row is missing required columns")
        vals = {col: row[col] for col in _PG_RECEIPT_COLUMNS}
    elif isinstance(row, (tuple, list)) and len(row) == len(_PG_RECEIPT_COLUMNS):
        vals = dict(zip(_PG_RECEIPT_COLUMNS, row, strict=True))
    else:
        raise OutcomeSinkCorruptionError("stored receipt row has unexpected shape")

    if vals["org_id"] != pg_org_id or vals["graph_id"] != pg_graph_id:
        raise OutcomeSinkCorruptionError("stored receipt tenant coordinates disagree with scope")
    if vals["schema_version"] != OUTCOME_SINK_SCHEMA_VERSION:
        raise OutcomeSinkCorruptionError("stored receipt schema_version is invalid")
    if vals["receipt_id"] != expected_receipt_id or vals["metrics_window"] != expected_window:
        raise OutcomeSinkCorruptionError("stored receipt key disagrees with lookup")

    raw_payload = vals["payload_json"]
    if isinstance(raw_payload, str):
        try:
            raw_payload = json.loads(
                raw_payload,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_nonfinite_json,
            )
        except Exception as exc:
            raise OutcomeSinkCorruptionError("stored receipt payload_json is not valid JSON") from exc
    if not isinstance(raw_payload, Mapping):
        raise OutcomeSinkCorruptionError("stored receipt payload_json must be a JSON object")
    try:
        validated_payload = validate_outcome_sink_payload(raw_payload)
    except OutcomeSinkError as exc:
        raise OutcomeSinkCorruptionError("stored receipt payload_json failed schema validation") from exc
    if (
        validated_payload["receipt_id"] != vals["receipt_id"]
        or validated_payload["metrics_snapshot"]["window"] != vals["metrics_window"]
    ):
        raise OutcomeSinkCorruptionError("stored receipt payload_json disagrees with key columns")

    _expected_key, expected_event_id = derive_outcome_identity(
        canonical_graph_id, vals["receipt_id"], vals["metrics_window"],
    )
    if vals["event_id"] != expected_event_id:
        raise OutcomeSinkCorruptionError("stored receipt event_id disagrees with canonical hash")

    validated_disclosure = _validate_stored_outcome_disclosure(vals["cache_fold_disclosure"])

    raw_attempt = vals["commit_attempt_id"]
    try:
        if isinstance(raw_attempt, uuid.UUID):
            attempt_uuid = raw_attempt
        elif isinstance(raw_attempt, str):
            attempt_uuid = uuid.UUID(raw_attempt)
            if str(attempt_uuid) != raw_attempt.lower():
                raise ValueError("non-canonical UUID string")
        else:
            raise TypeError("invalid UUID type")
        if attempt_uuid.version != 4:
            raise ValueError("commit_attempt_id must be UUIDv4")
    except Exception as exc:
        raise OutcomeSinkCorruptionError("stored receipt commit_attempt_id is invalid") from exc

    raw_created_at = vals["created_at"]
    if isinstance(raw_created_at, datetime):
        if raw_created_at.tzinfo is None or raw_created_at.utcoffset() is None:
            raise OutcomeSinkCorruptionError("stored receipt created_at must be timezone-aware")
        created_at = raw_created_at
    elif isinstance(raw_created_at, str):
        try:
            created_at = parse_strict_iso8601(raw_created_at, field="created_at")
        except InvalidISO8601Error as exc:
            raise OutcomeSinkCorruptionError("stored receipt created_at is not strict ISO-8601") from exc
    else:
        raise OutcomeSinkCorruptionError("stored receipt created_at has invalid type")

    return ValidatedPgReceipt(
        org_id=vals["org_id"],
        graph_id=vals["graph_id"],
        receipt_id=vals["receipt_id"],
        metrics_window=vals["metrics_window"],
        event_id=vals["event_id"],
        schema_version=vals["schema_version"],
        payload=validated_payload,
        cache_fold_disclosure=validated_disclosure,
        commit_attempt_id=attempt_uuid,
        created_at=created_at,
    )


def _check_pg_scope_attr(obj: object) -> tuple[str, str] | None:
    attr = getattr(obj, "_pg_record_scope", _MISSING)
    if attr is _MISSING:
        return None
    if not callable(attr):
        raise OutcomeSinkUnavailableError(
            "SDK _pg_record_scope attribute is not callable",
        )
    try:
        scope = attr()
    except Exception as exc:
        raise OutcomeSinkUnavailableError(
            "SDK _pg_record_scope() raised while checking record binding",
        ) from exc
    if scope is None:
        return None
    if (
        isinstance(scope, tuple)
        and len(scope) == 2
        and all(isinstance(part, str) and bool(part.strip()) for part in scope)
    ):
        return scope
    raise OutcomeSinkUnavailableError(
        "SDK _pg_record_scope() returned a malformed scope",
    )


def _resolve_local_terminal(sdk: object | None, effective_graph: str) -> object | None:
    """Verify local-only record-unbound status and resolve the unique TortoiseSDK terminal.

    Returns ``None`` when ``sdk`` is ``None`` (SQLite/memory-only sink).
    """
    if sdk is None:
        return None
    from . import record_writer as _rw
    from .sdk import TortoiseSDK

    def _assert_unbound_sdk(target: TortoiseSDK) -> None:
        scope = _check_pg_scope_attr(target)
        tenant = getattr(target, "_record_tenant", _MISSING)
        if tenant is _MISSING:
            raise OutcomeSinkUnavailableError("TortoiseSDK is missing _record_tenant")
        if scope is not None or tenant is not None or _rw.record_tenant_effective(None) is not None:
            raise OutcomeSinkUnavailableError(
                "record-bound OutcomeSink cannot execute through the local sink path",
            )

    if isinstance(sdk, TortoiseSDK):
        _assert_unbound_sdk(sdk)
        return sdk

    # Non-TortoiseSDK object: read-only / non-write objects still must not expose
    # malformed _pg_record_scope, and write-capable wrappers must pass full chain verification.
    write_capable = callable(getattr(sdk, "create_entity", None)) or hasattr(sdk, "_get_proj") or hasattr(sdk, "g")
    if not write_capable:
        _check_pg_scope_attr(sdk)
        return None

    visited: set[int] = set()
    stack: list[object] = [sdk]
    terminals: dict[int, TortoiseSDK] = {}
    while stack:
        current = stack.pop()
        cid = id(current)
        if cid in visited:
            continue
        visited.add(cid)
        if isinstance(current, TortoiseSDK):
            terminals[cid] = current
            continue
        # Every non-TortoiseSDK link must explicitly disclose BOTH callable
        # _pg_record_scope() -> None AND _record_tenant = None.
        raw_scope = getattr(current, "_pg_record_scope", _MISSING)
        if raw_scope is _MISSING or not callable(raw_scope):
            raise OutcomeSinkUnavailableError(
                "non-Tortoise write wrapper must expose callable _pg_record_scope()",
            )
        scope = _check_pg_scope_attr(current)
        if scope is not None:
            raise OutcomeSinkUnavailableError(
                "record-bound wrapper cannot execute through the local sink path",
            )
        raw_tenant = getattr(current, "_record_tenant", _MISSING)
        if raw_tenant is _MISSING:
            raise OutcomeSinkUnavailableError(
                "non-Tortoise write wrapper must expose _record_tenant",
            )
        if raw_tenant is not None:
            raise OutcomeSinkUnavailableError(
                "record-bound wrapper cannot execute through the local sink path",
            )
        for attr_name in _WRAPPER_LINK_ATTRS:
            nxt = getattr(current, attr_name, None)
            if nxt is not None and id(nxt) not in visited:
                stack.append(nxt)

    if len(terminals) != 1:
        raise OutcomeSinkUnavailableError(
            "non-Tortoise write wrapper must resolve to exactly one verified TortoiseSDK terminal",
        )
    terminal = next(iter(terminals.values()))
    _assert_unbound_sdk(terminal)
    terminal_scope = _scope_id_from_sdk(terminal)
    if terminal_scope is None or terminal_scope != effective_graph:
        raise OutcomeSinkScopeError(
            "wrapper terminal graph scope does not match sink graph scope",
        )
    return terminal


class OutcomeSink:
    """Strict, idempotent ``dmeer.outcome_sink.v1`` ingestion sink.

    Parameters
    ----------
    graph_id:
        Target graph scope. Required unless the supplied ``sdk`` names one.
    sdk:
        Optional TortoiseSDK-like handle; accepted receipts are written as
        distilled ``occurrence`` Events (never raw corpus) with a deterministic
        id keyed by ``(graph_id, receipt_id, window)``.
    store_path:
        Optional SQLite ledger path for durable idempotency across instances.
        Defaults to an in-memory ledger (still idempotent within the instance).
    writer:
        Optional callable receiving the validated/normalized payload; called
        only on a first (non-duplicate) ingestion before the ledger commits.
    """

    schema_version: ClassVar[str] = OUTCOME_SINK_SCHEMA_VERSION

    def __init__(
        self,
        graph_id: str | None = None,
        *,
        sdk: object | None = None,
        store_path: str | Path | None = None,
        writer: Any = None,
    ) -> None:
        if graph_id is not None and (
            not isinstance(graph_id, str) or not graph_id.strip()
        ):
            raise OutcomeSinkScopeError("graph_id must be a non-empty string")
        self.graph_id = graph_id.strip() if isinstance(graph_id, str) else None
        self._sdk = sdk
        self._store_path = Path(store_path) if store_path is not None else None
        self._writer = writer
        self._memory: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._lock = threading.RLock()

    @property
    def count(self) -> int:
        """Number of distinct accepted receipts currently recorded."""
        if self._store_path is not None and self._store_path.exists():
            with sqlite3.connect(self._store_path) as conn:
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM outcome_sink_receipts"
                    ).fetchone()
                except sqlite3.OperationalError:
                    return 0
            return int(row[0]) if row else 0
        return len(self._memory)

    def stored_keys(self) -> list[tuple[str, str, str]]:
        if self._store_path is not None and self._store_path.exists():
            with sqlite3.connect(self._store_path) as conn:
                try:
                    rows = conn.execute(
                        "SELECT graph_id, receipt_id, window FROM outcome_sink_receipts "
                        "ORDER BY graph_id, receipt_id, window"
                    ).fetchall()
                except sqlite3.OperationalError:
                    return []
            return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
        return sorted(self._memory)

    def _resolve_graph(self, graph_id: str | None) -> str:
        if graph_id is not None and (
            not isinstance(graph_id, str) or not graph_id.strip()
        ):
            raise OutcomeSinkScopeError("graph_id must be a non-empty string")
        sdk_scope = _scope_id_from_sdk(self._sdk)
        if self._sdk is not None and sdk_scope is None:
            raise OutcomeSinkScopeError(
                "cannot resolve the SDK graph scope; refusing to guess the sink's graph"
            )
        if graph_id is not None and self.graph_id is not None and (
            graph_id.strip() != self.graph_id
        ):
            raise OutcomeSinkScopeError(
                f"graph_id {graph_id!r} does not match sink scope {self.graph_id!r}"
            )
        effective = (graph_id.strip() if graph_id is not None else self.graph_id)
        if effective is None:
            effective = sdk_scope
        if effective is None:
            raise OutcomeSinkScopeError(
                "graph_id is required for idempotent outcome-sink ingestion"
            )
        if sdk_scope is not None and effective != sdk_scope:
            raise OutcomeSinkScopeError(
                f"graph_id {effective!r} does not match SDK graph scope {sdk_scope!r}"
            )
        return effective

    def _ensure_ledger(self) -> sqlite3.Connection:
        assert self._store_path is not None
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._store_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outcome_sink_receipts ("
            "graph_id TEXT NOT NULL, "
            "receipt_id TEXT NOT NULL, "
            "window TEXT NOT NULL, "
            "schema_version TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "ingested_at TEXT NOT NULL, "
            "PRIMARY KEY (graph_id, receipt_id, window))"
        )
        conn.commit()
        return conn

    def _graph_handle_for(self, sdk: object) -> Any:
        if hasattr(sdk, "_get_proj"):
            proj = sdk._get_proj()
            graph = getattr(proj, "g", proj)
        elif hasattr(sdk, "g"):
            graph = sdk.g
        else:
            graph = None
        if graph is None:
            raise OutcomeSinkError(
                "cannot read the SDK graph to verify whether the receipt "
                "already exists; refusing to treat an unverifiable lookup as absent"
            )
        return graph

    def _existing_graph_receipt_on_graph(
        self,
        graph: Any,
        key_text: str,
        expected_event_id: str,
        expected_receipt_id: str,
        expected_window: str,
    ) -> tuple[str | None, dict[str, Any] | None, bool]:
        """Return ``(event_id, comparable_payload, found)`` from *graph* using key-or-ID ``LIMIT 2``."""
        query = (
            "MATCH (e:Event) WHERE e.outcomeSinkKey = $k "
            "OR e.id = $eid OR e.eventId = $eid "
            "RETURN e.id, e.eventId, properties(e) LIMIT 2"
        )
        params = {"k": key_text, "eid": expected_event_id}
        ro_query = getattr(graph, "ro_query", None)
        if callable(ro_query):
            rows = ro_query(query, params=params).result_set
        else:
            rows = graph.query(query, params=params).result_set
        if not rows:
            return None, None, False
        if len(rows) > 1:
            raise OutcomeSinkCorruptionError(
                "multiple conflicting Event nodes matched the outcome receipt identity",
                field="receipt_id",
            )
        row = rows[0]
        if not row or len(row) < 3 or not isinstance(row[2], Mapping):
            raise OutcomeSinkCorruptionError(
                "stored Event node returned malformed receipt properties",
                field="receipt_id",
            )
        event_id, payload = _validate_graph_receipt_row(
            row[0],
            row[1],
            row[2],
            expected_key=key_text,
            expected_event_id=expected_event_id,
            expected_receipt_id=expected_receipt_id,
            expected_window=expected_window,
        )
        return event_id, payload, True

    def _existing_graph_receipt(
        self,
        key_text: str,
        expected_event_id: str | None = None,
        expected_receipt_id: str | None = None,
        expected_window: str | None = None,
    ) -> tuple[str | None, dict[str, Any] | None, bool]:
        """Return ``(event_id, comparable_payload, found)`` from the graph.

        A failed lookup is not absence: a graph-handle or query error
        propagates before any ``writer`` call or write, so an unverifiable
        receipt can never overwrite an accepted outcome. Only a successful
        query returning zero rows means the receipt is absent.
        """
        sdk = self._sdk
        if sdk is None:
            return None, None, False
        if expected_event_id is None:
            parts = key_text.split(":")
            if len(parts) == 3:
                _k, expected_event_id = derive_outcome_identity(parts[0], parts[1], parts[2])
                expected_receipt_id = expected_receipt_id or parts[1]
                expected_window = expected_window or parts[2]
            else:
                digest = hashlib.sha256(key_text.encode("utf-8")).hexdigest()[:OUTCOME_EVENT_ID_HEX_LEN]
                expected_event_id = f"{OUTCOME_EVENT_ID_PREFIX}{digest}"
        graph = self._graph_handle_for(sdk)
        return self._existing_graph_receipt_on_graph(
            graph,
            key_text,
            expected_event_id,
            expected_receipt_id or "",
            expected_window or "",
        )

    def _read_sqlite_receipt(
        self,
        key: tuple[str, str, str],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        """Read and strictly validate a SQLite ledger row.

        Empty ledger is allowed ONLY when the file is absent, the
        ``outcome_sink_receipts`` table does not exist in ``sqlite_master``, or
        the query succeeds with zero rows. Malformed existing schema raises
        ``OutcomeSinkCorruptionError``; locked/IO errors raise
        ``OutcomeSinkUnavailableError``.
        """
        if conn is None:
            if self._store_path is None or not self._store_path.exists():
                return None
            try:
                owned_conn = sqlite3.connect(self._store_path)
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
                raise OutcomeSinkUnavailableError(
                    "SQLite outcome ledger could not be opened",
                ) from exc
            try:
                return self._read_sqlite_receipt(key, conn=owned_conn)
            finally:
                owned_conn.close()

        try:
            table_row = conn.execute(
                "SELECT type FROM sqlite_master "
                "WHERE name='outcome_sink_receipts' COLLATE NOCASE "
                "AND type IN ('table', 'view', 'index')"
            ).fetchone()
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
            raise OutcomeSinkUnavailableError(
                "SQLite outcome ledger could not be inspected",
            ) from exc
        if table_row is None:
            return None
        if table_row[0] != "table":
            raise OutcomeSinkCorruptionError(
                "SQLite outcome ledger name is occupied by a non-table object",
            )
        try:
            # SQLite resolves even the insert-only column before returning an empty result.
            row = conn.execute(
                "SELECT schema_version, payload_json, ingested_at FROM outcome_sink_receipts "
                "WHERE graph_id=? AND receipt_id=? AND window=?",
                key,
            ).fetchone()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "no such column" in msg or "malformed" in msg:
                raise OutcomeSinkCorruptionError(
                    "SQLite outcome ledger has malformed schema",
                ) from exc
            raise OutcomeSinkUnavailableError(
                "SQLite outcome ledger read failed",
            ) from exc
        except sqlite3.DatabaseError as exc:
            raise OutcomeSinkUnavailableError(
                "SQLite outcome ledger read failed",
            ) from exc
        if row is None:
            return None
        if len(row) != 3 or row[0] != OUTCOME_SINK_SCHEMA_VERSION:
            raise OutcomeSinkCorruptionError(
                "SQLite outcome receipt has invalid schema_version",
            )
        try:
            decoded = json.loads(
                row[1],
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_nonfinite_json,
            )
        except Exception as exc:
            raise OutcomeSinkCorruptionError(
                "SQLite outcome receipt payload_json is invalid JSON",
            ) from exc
        try:
            validated = validate_outcome_sink_payload(decoded)
        except OutcomeSinkError as exc:
            raise OutcomeSinkCorruptionError(
                "SQLite outcome receipt payload_json failed schema validation",
            ) from exc
        if (
            validated["receipt_id"] != key[1]
            or validated["metrics_snapshot"]["window"] != key[2]
        ):
            raise OutcomeSinkCorruptionError(
                "SQLite outcome receipt payload disagrees with key columns",
            )
        return validated

    def _write_graph_event(
        self,
        key: tuple[str, str, str],
        key_text: str,
        payload: dict[str, Any],
        *,
        terminal: object | None = None,
    ) -> str | None:
        target = terminal if terminal is not None else self._sdk
        if target is None or not hasattr(target, "create_entity"):
            return None
        event_id, event_name, event_props = build_outcome_event_spec(key_text, payload)
        result = target.create_entity(
            "event",
            event_name,
            eventKind="occurrence",
            _server_id=event_id,
            **event_props,
        )
        node = result.get("node") if isinstance(result, dict) else None
        if isinstance(node, dict):
            return str(node.get("eventId") or node.get("id") or event_id)
        return event_id

    def _duplicate_result(
        self,
        effective_graph: str,
        normalized: dict[str, Any],
        key_text: str,
        event_id: str | None,
    ) -> dict[str, Any]:
        metrics = normalized["metrics_snapshot"]
        return {
            "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
            "status": "duplicate",
            "accepted": False,
            "duplicate": True,
            "idempotent": True,
            "graph_id": effective_graph,
            "receipt_id": normalized["receipt_id"],
            "window": metrics["window"],
            "key": key_text,
            "event_id": event_id,
        }

    def _check_existing(
        self,
        key: tuple[str, str, str],
        key_text: str,
        normalized: dict[str, Any],
        *,
        expected_event_id: str | None = None,
        terminal: object | None = None,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        """Return ``(found, event_id, stored_payload)``; raise on payload conflict or corruption."""
        if expected_event_id is None:
            _k, expected_event_id = derive_outcome_identity(key[0], key[1], key[2])
        graph_found = False
        event_id: str | None = None
        graph_payload: dict[str, Any] | None = None

        if self._sdk is not None:
            wrapper_graph = self._graph_handle_for(self._sdk)
            w_eid, w_payload, w_found = self._existing_graph_receipt_on_graph(
                wrapper_graph, key_text, expected_event_id, key[1], key[2],
            )
            if terminal is not None:
                terminal_graph = self._graph_handle_for(terminal)
                if wrapper_graph is not terminal_graph:
                    t_eid, t_payload, t_found = self._existing_graph_receipt_on_graph(
                        terminal_graph, key_text, expected_event_id, key[1], key[2],
                    )
                    if w_found and not t_found:
                        raise OutcomeSinkCorruptionError(
                            "wrapper reported an outcome receipt absent from the verified terminal graph",
                            field="receipt_id",
                        )
                    if w_found and t_found:
                        if w_eid != t_eid or not _payloads_equal(w_payload, t_payload):
                            raise OutcomeSinkCorruptionError(
                                "wrapper and verified terminal graphs disagree on the stored outcome receipt",
                                field="receipt_id",
                            )
                        graph_found, event_id, graph_payload = True, t_eid, t_payload
                    elif not w_found and t_found:
                        graph_found, event_id, graph_payload = True, t_eid, t_payload
                    else:
                        graph_found, event_id, graph_payload = False, None, None
                else:
                    graph_found, event_id, graph_payload = w_found, w_eid, w_payload
            else:
                graph_found, event_id, graph_payload = w_found, w_eid, w_payload

        if graph_found:
            # Always validate any configured SQLite ledger BEFORE returning duplicate
            # OR raising OutcomeSinkConflictError (preserving empty-ledger support).
            if self._store_path is not None:
                sqlite_payload = self._read_sqlite_receipt(key)
                if sqlite_payload is not None and not _payloads_equal(
                    sqlite_payload, graph_payload,
                ):
                    raise OutcomeSinkCorruptionError(
                        "SQLite outcome ledger disagrees with the stored graph receipt",
                        field="receipt_id",
                    )
            if graph_payload is None or not _payloads_equal(
                graph_payload, normalized,
            ):
                raise OutcomeSinkConflictError(
                    f"receipt {key_text!r} was already ingested with a different "
                    "payload — refusing to overwrite the recorded outcome",
                    field="receipt_id",
                )
            return True, event_id, graph_payload

        stored: dict[str, Any] | None = None
        if key in self._memory:
            stored = self._memory[key]["payload"]
            event_id = self._memory[key].get("event_id")
        elif self._store_path is not None:
            stored = self._read_sqlite_receipt(key)
        if stored is not None:
            if not _payloads_equal(stored, normalized):
                raise OutcomeSinkConflictError(
                    f"receipt {key_text!r} was already ingested with a different "
                    "payload — refusing to overwrite the recorded outcome",
                    field="receipt_id",
                )
            return True, event_id, stored
        return False, event_id, None

    def ingest(
        self, payload: object, *, graph_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and idempotently ingest one ``dmeer.outcome_sink.v1`` payload.

        Validation (including the D4 raw-corpus refusal) runs BEFORE any scope
        resolution, ledger write, writer callback, or graph write, so a refused
        payload has zero writes.
        """
        normalized = validate_outcome_sink_payload(payload)
        effective_graph = self._resolve_graph(graph_id)
        terminal = _resolve_local_terminal(self._sdk, effective_graph)
        metrics = normalized["metrics_snapshot"]
        key = outcome_sink_key(
            effective_graph, normalized["receipt_id"], metrics["window"],
        )
        key_text, expected_event_id = derive_outcome_identity(
            effective_graph, normalized["receipt_id"], metrics["window"],
        )

        with _ingest_lock(key), self._lock:
            found, existing_event, _stored = self._check_existing(
                key, key_text, normalized,
                expected_event_id=expected_event_id,
                terminal=terminal,
            )
            if found:
                return self._duplicate_result(
                    effective_graph, normalized, key_text, existing_event,
                )

            ingested_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            if self._store_path is not None:
                conn = self._ensure_ledger()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    stored = self._read_sqlite_receipt(key, conn=conn)
                    if stored is not None:
                        if not _payloads_equal(stored, normalized):
                            raise OutcomeSinkConflictError(
                                f"receipt {key_text!r} was already ingested with a "
                                "different payload — refusing to overwrite the "
                                "recorded outcome",
                                field="receipt_id",
                            )
                        conn.rollback()
                        return self._duplicate_result(
                            effective_graph, normalized, key_text, existing_event,
                        )
                    if self._writer is not None:
                        self._writer(copy.deepcopy(normalized))
                    event_id = self._write_graph_event(
                        key, key_text, normalized, terminal=terminal,
                    )
                    conn.execute(
                        "INSERT INTO outcome_sink_receipts "
                        "(graph_id, receipt_id, window, schema_version, payload_json, "
                        "ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            key[0], key[1], key[2], OUTCOME_SINK_SCHEMA_VERSION,
                            json.dumps(normalized, sort_keys=True), ingested_at,
                        ),
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
            else:
                if self._writer is not None:
                    self._writer(copy.deepcopy(normalized))
                event_id = self._write_graph_event(
                    key, key_text, normalized, terminal=terminal,
                )
                self._memory[key] = {
                    "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
                    "payload": normalized,
                    "ingested_at": ingested_at,
                    "event_id": event_id,
                }
            return {
                "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
                "status": "accepted",
                "accepted": True,
                "duplicate": False,
                "idempotent": True,
                "graph_id": effective_graph,
                "receipt_id": normalized["receipt_id"],
                "window": metrics["window"],
                "key": key_text,
                "event_id": event_id,
            }


def _payloads_equal(left: object, right: object) -> bool:
    """Structural payload equality with tolerant float comparison.

    Graph property storage rounds doubles to ~15 significant digits, so a
    strict ``!=`` rejects an exact replay of a payload whose ``edit_distance``
    does not round-trip byte-for-byte.
    """
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _payloads_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _payloads_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if (
        isinstance(left, bool)
        or isinstance(right, bool)
        or not isinstance(left, (int, float))
        or not isinstance(right, (int, float))
    ):
        return left == right
    if isinstance(left, int) and isinstance(right, int):
        return left == right
    return math.isclose(float(left), float(right), rel_tol=1e-12, abs_tol=1e-12)


def _json_list(value: object) -> list[str] | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
        return None
    return parsed


def _payload_from_graph_props(props: Mapping[str, Any]) -> dict[str, Any] | None:
    """Reconstruct and strictly validate a normalized payload from a stored receipt Event's props."""
    try:
        raw_distance = props["editDistance"]
        if isinstance(raw_distance, bool) or not isinstance(raw_distance, (int, float)):
            return None
        if isinstance(raw_distance, int):
            if not (0 <= raw_distance <= 1):
                return None
            distance: float = float(raw_distance)
        else:
            if not math.isfinite(raw_distance) or not (0.0 <= raw_distance <= 1.0):
                return None
            distance = raw_distance
        metrics = {
            "window": props["metricsWindow"],
            **{field: props[field] for field in METRIC_FIELDS[1:]},
        }
        raw_payload = {
            "schema_version": props["outcomeSinkSchemaVersion"],
            "receipt_id": props["receiptId"],
            "post_id": props["postId"],
            "workspace_id": props["workspaceId"],
            "account": props["account"],
            "platform": props["platform"],
            "artifact_kind": props["artifactKind"],
            "format": props["format"],
            "draft_tps": _json_list(props["draftTps"]),
            "final_tps": _json_list(props["finalTps"]),
            "added_tps": _json_list(props["addedTps"]),
            "removed_tps": _json_list(props["removedTps"]),
            "retained_tps": _json_list(props["retainedTps"]),
            "edit_classification": props["editClassification"],
            "edit_distance": distance,
            "tier": props.get("tier"),
            "published_at": props["publishedAt"],
            "metrics_snapshot": metrics,
        }
    except (KeyError, TypeError, ValueError):
        return None
    if any(raw_payload[f] is None for f in (
        "draft_tps", "final_tps", "added_tps", "removed_tps", "retained_tps",
    )):
        return None
    try:
        return validate_outcome_sink_payload(raw_payload)
    except OutcomeSinkError:
        return None


def _validate_graph_receipt_row(
    row_id: object,
    row_event_id: object,
    props: Mapping[str, Any],
    *,
    expected_key: str,
    expected_event_id: str,
    expected_receipt_id: str,
    expected_window: str,
) -> tuple[str, dict[str, Any]]:
    """Validate a single matched graph ``:Event`` receipt row strictly."""
    if props.get("outcomeSinkKey") != expected_key:
        raise OutcomeSinkCorruptionError(
            "stored Event outcomeSinkKey disagrees with receipt identity",
            field="receipt_id",
        )
    if props.get("outcomeSinkSchemaVersion") != OUTCOME_SINK_SCHEMA_VERSION:
        raise OutcomeSinkCorruptionError(
            "stored Event outcomeSinkSchemaVersion is invalid",
            field="schema_version",
        )
    if props.get("receiptId") != expected_receipt_id or props.get("metricsWindow") != expected_window:
        raise OutcomeSinkCorruptionError(
            "stored Event receipt keys disagree with lookup",
            field="receipt_id",
        )
    ids = [
        str(v)
        for v in (row_id, row_event_id, props.get("id"), props.get("eventId"))
        if v is not None
    ]
    if not ids or any(val != expected_event_id for val in ids):
        raise OutcomeSinkCorruptionError(
            "stored Event id disagrees with deterministic outcome receipt id",
            field="receipt_id",
        )
    payload = _payload_from_graph_props(props)
    if payload is None:
        raise OutcomeSinkCorruptionError(
            "stored Event receipt properties failed strict schema validation",
            field="receipt_id",
        )
    if (
        payload["receipt_id"] != expected_receipt_id
        or payload["metrics_snapshot"]["window"] != expected_window
    ):
        raise OutcomeSinkCorruptionError(
            "stored Event payload disagrees with lookup key",
            field="receipt_id",
        )
    return expected_event_id, payload


TortoiseOutcomeSink = OutcomeSink


@runtime_checkable
class OutcomeSinkProtocol(Protocol):
    schema_version: ClassVar[str]

    def ingest(self, payload: object, *, graph_id: str | None = None) -> dict[str, Any]: ...


def ingest_outcome_sink_payload(
    sink: OutcomeSink, payload: object, *, graph_id: str | None = None,
) -> dict[str, Any]:
    """Convenience wrapper: validate + idempotently ingest via *sink*."""
    return sink.ingest(payload, graph_id=graph_id)
