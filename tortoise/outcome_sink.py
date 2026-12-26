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

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable

from .talking_points import (
    InvalidISO8601Error,
    KnowledgeProvider,
    TortoiseKnowledgeProvider,
    parse_strict_iso8601,
)

__all__ = [
    "FORBIDDEN_RAW_CORPUS_KEYS",
    "OUTCOME_SINK_SCHEMA_VERSION",
    "D4RawCorpusRefusal",
    "KnowledgeProvider",
    "OutcomeSink",
    "OutcomeSinkError",
    "OutcomeSinkProtocol",
    "OutcomeSinkRefusal",
    "OutcomeSinkScopeError",
    "OutcomeSinkValidationError",
    "TortoiseKnowledgeProvider",
    "TortoiseOutcomeSink",
    "validate_outcome_sink_payload",
]

OUTCOME_SINK_SCHEMA_VERSION = "dmeer.outcome_sink.v1"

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
})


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
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise OutcomeSinkValidationError(
                f"{field}[{idx}] must be a non-empty string", field=f"{field}[{idx}]",
            )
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
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise OutcomeSinkValidationError(
                f"metrics_snapshot.{field} must be a finite non-negative integer, "
                f"got {value!r}",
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
    out: dict[str, Any] = {
        "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
        "receipt_id": _nonempty_string(payload, "receipt_id"),
        "post_id": _nonempty_string(payload, "post_id"),
        "workspace_id": _nonempty_string(payload, "workspace_id"),
        "account": _nonempty_string(payload, "account"),
        "platform": _strict_choice(payload, "platform", PLATFORMS),
        "artifact_kind": _strict_choice(payload, "artifact_kind", ARTIFACT_KINDS),
        "format": _strict_choice(payload, "format", FORMATS),
    }
    for field in ("draft_tps", "final_tps", "added_tps", "removed_tps", "retained_tps"):
        out[field] = _tp_list(payload, field)
    out["edit_classification"] = _strict_choice(
        payload, "edit_classification", EDIT_CLASSIFICATIONS,
    )
    distance = payload["edit_distance"]
    if (
        isinstance(distance, bool)
        or not isinstance(distance, (int, float))
        or not (0.0 <= float(distance) <= 1.0)
        or float(distance) != float(distance)
    ):
        raise OutcomeSinkValidationError(
            f"edit_distance must be a finite number in [0, 1], got {distance!r}",
            field="edit_distance",
        )
    out["edit_distance"] = float(distance)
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


def _scope_id_from_sdk(sdk: object) -> str | None:
    if sdk is None:
        return None
    for attr in ("_graph_name", "_namespace", "graph_name", "graph_id", "namespace"):
        value = getattr(sdk, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def outcome_sink_key(
    graph_id: str, receipt_id: str, window: str,
) -> tuple[str, str, str]:
    """The idempotency key: ``(graph_id, receipt_id, metrics_snapshot.window)``."""
    return (graph_id, receipt_id, window)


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

    @property
    def count(self) -> int:
        """Number of distinct accepted receipts currently recorded."""
        if self._store_path is not None and self._store_path.exists():
            with sqlite3.connect(self._store_path) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM outcome_sink_receipts"
                ).fetchone()
            return int(row[0]) if row else 0
        return len(self._memory)

    def stored_keys(self) -> list[tuple[str, str, str]]:
        if self._store_path is not None and self._store_path.exists():
            with sqlite3.connect(self._store_path) as conn:
                rows = conn.execute(
                    "SELECT graph_id, receipt_id, window FROM outcome_sink_receipts "
                    "ORDER BY graph_id, receipt_id, window"
                ).fetchall()
            return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]
        return sorted(self._memory)

    def _resolve_graph(self, graph_id: str | None) -> str:
        if graph_id is not None and (
            not isinstance(graph_id, str) or not graph_id.strip()
        ):
            raise OutcomeSinkScopeError("graph_id must be a non-empty string")
        sdk_scope = _scope_id_from_sdk(self._sdk)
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

    def _seen_in_ledger(self, key: tuple[str, str, str]) -> bool:
        if key in self._memory:
            return True
        if self._store_path is not None and self._store_path.exists():
            with sqlite3.connect(self._store_path) as conn:
                try:
                    row = conn.execute(
                        "SELECT 1 FROM outcome_sink_receipts "
                        "WHERE graph_id=? AND receipt_id=? AND window=?",
                        key,
                    ).fetchone()
                except sqlite3.OperationalError:
                    return False
            return row is not None
        return False

    def _seen_in_graph(self, key_text: str) -> str | None:
        sdk = self._sdk
        if sdk is None:
            return None
        graph = None
        try:
            if hasattr(sdk, "_get_proj"):
                graph = getattr(sdk._get_proj(), "g", None)
            elif hasattr(sdk, "g"):
                graph = sdk.g
        except Exception:
            graph = None
        if graph is None:
            return None
        try:
            rows = graph.query(
                "MATCH (e:Event {outcomeSinkKey: $k}) RETURN e.eventId LIMIT 1",
                params={"k": key_text},
            ).result_set
        except Exception:
            return None
        if rows and rows[0]:
            return str(rows[0][0])
        return None

    def _write_graph_event(
        self, key: tuple[str, str, str], key_text: str, payload: dict[str, Any],
    ) -> str | None:
        sdk = self._sdk
        if sdk is None or not hasattr(sdk, "create_entity"):
            return None
        digest = hashlib.sha256(key_text.encode("utf-8")).hexdigest()[:24]
        event_id = f"outcome_receipt_{digest}"
        metrics = payload["metrics_snapshot"]
        props: dict[str, Any] = {
            "outcomeSinkSchemaVersion": payload["schema_version"],
            "outcomeSinkKey": key_text,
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
            props["tier"] = payload["tier"]
        for field in METRIC_FIELDS[1:]:
            props[field] = metrics[field]
        result = sdk.create_entity(
            "event",
            f"Outcome receipt {payload['receipt_id']} ({metrics['window']})",
            eventKind="occurrence",
            _server_id=event_id,
            **props,
        )
        node = result.get("node") if isinstance(result, dict) else None
        if isinstance(node, dict):
            return str(node.get("eventId") or node.get("id") or event_id)
        return event_id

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
        metrics = normalized["metrics_snapshot"]
        key = outcome_sink_key(
            effective_graph, normalized["receipt_id"], metrics["window"],
        )
        key_text = ":".join(key)

        existing_event = self._seen_in_graph(key_text)
        duplicate = (
            existing_event is not None
            or self._seen_in_ledger(key)
        )
        if duplicate:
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
                "event_id": existing_event,
            }

        if self._writer is not None:
            self._writer(dict(normalized))
        event_id = self._write_graph_event(key, key_text, normalized)
        ingested_at = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        if self._store_path is not None:
            conn = self._ensure_ledger()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO outcome_sink_receipts "
                    "(graph_id, receipt_id, window, schema_version, payload_json, ingested_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        key[0], key[1], key[2], OUTCOME_SINK_SCHEMA_VERSION,
                        json.dumps(normalized, sort_keys=True), ingested_at,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        else:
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
