"""Uncertainty-aware strategy-portfolio read & invalidation cursor (`tortoise.talking_points.v1`).

Wire contract shared with DMeer (`W4`): each ``marketing:talkingPoint`` is a
``core:statement`` Point carrying EP confidence/variance, an invalidation
lifecycle (``active`` | ``invalidated`` | ``retracted``), an optional
invalidation reason, an ``updated_at`` ISO-8601 cursor stamp and tags.

D4 boundary: this module only reads distilled talking-point nodes from the
SDK's graph handle. Raw daily post bodies, raw reply text, and bulk competitor
feeds never enter Tortoise (they stay in DMeer Tier-1 SQLite).
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from typing import Any, ClassVar, Protocol, runtime_checkable

__all__ = [
    "GRAPH_ID_PROPERTIES",
    "INVALIDATION_STATUSES",
    "MARKETING_TALKING_POINT_KIND",
    "TALKING_POINTS_SCHEMA_VERSION",
    "TALKING_POINT_STATUSES",
    "InvalidCursorError",
    "InvalidISO8601Error",
    "InvalidTalkingPointCursorError",
    "KnowledgeProvider",
    "KnowledgeProviderProtocol",
    "TalkingPoint",
    "TalkingPointContractError",
    "TalkingPointScopeError",
    "TortoiseKnowledgeProvider",
    "parse_strict_iso8601",
    "poll_talking_points",
    "poll_talking_points_from_record_rows",
    "read_portfolio",
    "read_talking_points",
    "resolve_graph_scope",
    "validate_talking_point_record",
]

TALKING_POINTS_SCHEMA_VERSION = "tortoise.talking_points.v1"
MARKETING_TALKING_POINT_KIND = "marketing:talkingPoint"
TALKING_POINT_STATUSES: tuple[str, ...] = ("active", "invalidated", "retracted")
INVALIDATION_STATUSES = frozenset(TALKING_POINT_STATUSES)
GRAPH_ID_PROPERTIES: tuple[str, ...] = ("graphId", "graph_id", "workspaceId", "workspace_id")

# Strict RFC 3339 / ISO-8601 date-time with mandatory timezone designator.
_STRICT_ISO_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"T(?P<hour>\d{2}):(?P<minute>\d{2}):(?P<second>\d{2})"
    r"(?:\.(?P<fraction>\d+))?"
    r"(?P<tz>Z|[+-]\d{2}:\d{2})$"
)
_TZ_RE = re.compile(r"^(?P<sign>[+-])(?P<hour>\d{2}):(?P<minute>\d{2})$")


logger = logging.getLogger(__name__)


class InvalidISO8601Error(ValueError):
    """A timestamp is not a strict ISO-8601 date-time with timezone."""


class InvalidCursorError(InvalidISO8601Error):
    """The ``since`` poll cursor is not a strict ISO-8601 timestamp."""


InvalidTalkingPointCursorError = InvalidCursorError


class TalkingPointContractError(ValueError):
    """A talking-point record violates the ``tortoise.talking_points.v1`` contract."""


class TalkingPointScopeError(TalkingPointContractError):
    """A read crossed the SDK's graph/tenant scope."""


class StrictISO8601Error(InvalidISO8601Error):
    """Alias kept for callers that prefer the strict-timestamp name."""


def parse_strict_iso8601(value: object, *, field: str = "timestamp") -> datetime:
    """Parse a strict ISO-8601 timestamp with timezone into an aware UTC datetime.

    Rejects date-only values, space separators, naive timestamps, invalid
    calendar dates/times and out-of-range offsets. Raises
    :class:`InvalidISO8601Error` (a ``ValueError`` subclass) naming *field*.
    """
    if not isinstance(value, str) or not value:
        raise InvalidISO8601Error(
            f"{field} must be a strict ISO-8601 timestamp with timezone, got {value!r}"
        )
    match = _STRICT_ISO_RE.fullmatch(value)
    if match is None:
        raise InvalidISO8601Error(
            f"{field} is not a strict ISO-8601 timestamp with timezone: {value!r}"
        )
    tz = match.group("tz")
    if tz != "Z":
        tz_match = _TZ_RE.fullmatch(tz)
        assert tz_match is not None  # guaranteed by _STRICT_ISO_RE
        if int(tz_match.group("hour")) > 23 or int(tz_match.group("minute")) > 59:
            raise InvalidISO8601Error(f"{field} has an invalid timezone offset: {value!r}")
    fraction = match.group("fraction") or ""
    # Python's datetime carries microsecond precision; truncate any extra digits.
    micro = int((fraction + "000000")[:6]) if fraction else 0
    tz_text = "+00:00" if tz == "Z" else tz
    try:
        dt = datetime(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
            micro,
            tzinfo=UTC if tz == "Z" else None,
        )
        if tz != "Z":
            from datetime import timedelta

            offset = timedelta(
                hours=int(tz_text[1:3]), minutes=int(tz_text[4:6])
            )
            if tz_text[0] == "-":
                offset = -offset
            dt = dt.replace(tzinfo=timezone(offset))
        dt = dt.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise InvalidISO8601Error(
            f"{field} is not a valid ISO-8601 timestamp: {value!r} ({exc})"
        ) from None
    return dt


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


@dataclass(frozen=True)
class TalkingPoint:
    """One item of the ``tortoise.talking_points.v1`` portfolio feed."""

    talking_point_id: str
    statement: str
    ep_confidence: float | None
    ep_variance: float | None
    status: str
    invalidation_reason: str | None
    updated_at: str
    tags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "talking_point_id": self.talking_point_id,
            "statement": self.statement,
            "ep_confidence": self.ep_confidence,
            "ep_variance": self.ep_variance,
            "status": self.status,
            "invalidation_reason": self.invalidation_reason,
            "updated_at": self.updated_at,
            "tags": list(self.tags),
        }


_REQUIRED_RECORD_FIELDS = (
    "talking_point_id",
    "statement",
    "ep_confidence",
    "ep_variance",
    "status",
    "invalidation_reason",
    "updated_at",
    "tags",
)


def validate_talking_point_record(record: Mapping[str, Any]) -> TalkingPoint:
    """Validate an exact ``tortoise.talking_points.v1`` item (strict fields)."""
    if not isinstance(record, Mapping):
        raise TalkingPointContractError("talking point item must be a mapping")
    missing = [field for field in _REQUIRED_RECORD_FIELDS if field not in record]
    if missing:
        raise TalkingPointContractError(
            f"talking point item missing required field(s): {', '.join(missing)}"
        )
    unknown = sorted(set(record) - set(_REQUIRED_RECORD_FIELDS))
    if unknown:
        raise TalkingPointContractError(
            f"talking point item has unexpected field(s): {', '.join(map(str, unknown))}"
        )
    tp_id = record["talking_point_id"]
    statement = record["statement"]
    if not isinstance(tp_id, str) or not tp_id.strip():
        raise TalkingPointContractError("talking_point_id must be a non-empty string")
    if not isinstance(statement, str) or not statement.strip():
        raise TalkingPointContractError("statement must be a non-empty string")
    confidence = record["ep_confidence"]
    if confidence is not None and (
        not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0)
    ):
        raise TalkingPointContractError(
            f"ep_confidence must be a finite number in [0, 1] or null, got {confidence!r}"
        )
    variance = record["ep_variance"]
    if variance is not None and (
        not _is_number(variance) or float(variance) < 0.0
    ):
        raise TalkingPointContractError(
            f"ep_variance must be a finite number >= 0 or null, got {variance!r}"
        )
    status = record["status"]
    if status not in INVALIDATION_STATUSES:
        raise TalkingPointContractError(
            f"status must be one of {', '.join(TALKING_POINT_STATUSES)}, got {status!r}"
        )
    reason = record["invalidation_reason"]
    if reason is not None and not isinstance(reason, str):
        raise TalkingPointContractError(
            f"invalidation_reason must be a string or null, got {reason!r}"
        )
    updated_at = record["updated_at"]
    try:
        parse_strict_iso8601(updated_at, field="updated_at")
    except InvalidISO8601Error as exc:
        raise TalkingPointContractError(str(exc)) from None
    tags = record["tags"]
    if not isinstance(tags, (list, tuple)) or not all(
        isinstance(tag, str) and tag.strip() for tag in tags
    ):
        raise TalkingPointContractError("tags must be a list of non-empty strings")
    return TalkingPoint(
        talking_point_id=tp_id.strip(),
        statement=statement,
        ep_confidence=None if confidence is None else float(confidence),
        ep_variance=None if variance is None else float(variance),
        status=status,
        invalidation_reason=reason,
        updated_at=updated_at,
        tags=tuple(tags),
    )


def _first_present(props: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in props and props[key] is not None:
            return props[key]
    return None


def _beta_variance(alpha: Any, beta: Any) -> float | None:
    if not (_is_number(alpha) and _is_number(beta)):
        return None
    a, b = float(alpha), float(beta)
    if a <= 0.0 or b <= 0.0:
        return None
    total = a + b
    return (a * b) / (total * total * (total + 1.0))


def _coerce_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple, set, frozenset)):
        return [str(tag) for tag in raw if isinstance(tag, str) and tag.strip()]
    return []


def _map_graph_status(props: Mapping[str, Any]) -> tuple[str, str | None]:
    raw_status = _first_present(props, "status", "pointStatus")
    explicit = _first_present(
        props, "talkingPointStatus", "talking_point_status", "portfolioStatus",
        "invalidationState", "invalidation_state",
    )
    reason = _first_present(props, "invalidationReason", "invalidation_reason")
    raw_retracted = raw_status == "retracted" or props.get("retracted") is True
    raw_invalidated = (
        raw_status in (
            "invalidated", "deprecated", "superseded", "archived", "outdated",
        )
        or props.get("outdated") is True
    )
    if explicit == "retracted" or raw_retracted:
        status = "retracted"
    elif explicit == "invalidated" or raw_invalidated:
        status = "invalidated"
    else:
        status = "active"
    return status, (reason if isinstance(reason, str) else None)


def talking_point_from_node(props: Mapping[str, Any]) -> TalkingPoint:
    """Map a stored ``marketing:talkingPoint`` node's properties to the wire item."""
    tp_id = _first_present(
        props, "talking_point_id", "talkingPointId", "portfolioId", "id",
    )
    statement = _first_present(props, "statement", "content", "name", "title")
    if not isinstance(tp_id, str) or not tp_id.strip():
        raise TalkingPointContractError("stored talking point has no talking_point_id")
    if not isinstance(statement, str):
        raise TalkingPointContractError(
            f"stored talking point {tp_id!r} has no statement/content"
        )

    # Canonical EP state on the graph (confidence / posterior_alpha / posterior_beta)
    # is authoritative; the non-canonical ep_* props are a legacy fallback only.
    alpha = _first_present(
        props, "posterior_alpha", "posteriorAlpha", "ep_alpha", "epAlpha",
    )
    beta = _first_present(
        props, "posterior_beta", "posteriorBeta", "ep_beta", "epBeta",
    )
    has_beta = (
        _is_number(alpha) and _is_number(beta)
        and (float(alpha) + float(beta)) > 0
    )
    confidence: Any = _first_present(props, "confidence")
    if not _is_number(confidence):
        confidence = (
            float(alpha) / (float(alpha) + float(beta))
            if has_beta
            else _first_present(props, "ep_confidence", "epConfidence")
        )
    if confidence is not None and (
        not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0)
    ):
        raise TalkingPointContractError(
            f"stored talking point {tp_id!r} has invalid ep_confidence {confidence!r}"
        )

    variance: Any = _beta_variance(alpha, beta) if has_beta else None
    if variance is None:
        legacy_variance = _first_present(
            props, "ep_variance", "epVariance", "variance",
        )
        if _is_number(legacy_variance) and float(legacy_variance) >= 0.0:
            variance = float(legacy_variance)
    if variance is not None and (
        not _is_number(variance) or float(variance) < 0.0
    ):
        raise TalkingPointContractError(
            f"stored talking point {tp_id!r} has invalid ep_variance {variance!r}"
        )

    status, reason = _map_graph_status(props)
    # updatedAt is the SDK's authoritative mutation clock; updated_at is only a
    # legacy/seeded fallback so a post-seed lifecycle change advances the cursor.
    updated_at = _first_present(
        props, "updatedAt", "updated_at", "createdAt", "created_at",
    )
    try:
        parse_strict_iso8601(updated_at, field="updated_at")
    except InvalidISO8601Error as exc:
        raise TalkingPointContractError(str(exc)) from None

    return TalkingPoint(
        talking_point_id=tp_id.strip(),
        statement=statement,
        ep_confidence=None if confidence is None else float(confidence),
        ep_variance=None if variance is None else float(variance),
        status=status,
        invalidation_reason=reason,
        updated_at=str(updated_at),
        tags=tuple(_coerce_tags(_first_present(props, "tags", "talkingPointTags", "talking_point_tags"))),
    )


def _handle_scope_id(handle: object) -> str | None:
    for attr in ("graph_name", "name"):
        value = getattr(handle, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _graph_scope_id(sdk: object) -> str | None:
    # Canonical graph identity comes from the projection's graph_name (the DB
    # graph the SDK actually opens: namespace="acme" opens "org_acme") or from
    # the bound graph handle's own name. A wrapper's ``.graph_id`` attribute is
    # never trusted on its own — it can disagree with the graph actually queried.
    proj = None
    if hasattr(sdk, "_get_proj"):
        try:
            proj = sdk._get_proj()
        except Exception:
            return None
    proj_name = None
    if proj is not None:
        value = getattr(proj, "graph_name", None)
        if isinstance(value, str) and value.strip():
            proj_name = value.strip()
    handle = None
    if proj is not None:
        handle = getattr(proj, "g", proj)
    elif hasattr(sdk, "g"):
        try:
            handle = sdk.g
        except Exception:
            return None
    handle_name = _handle_scope_id(handle) if handle is not None else None
    if proj_name is not None and handle_name is not None and proj_name != handle_name:
        return None
    return proj_name or handle_name


def resolve_graph_scope(sdk: object) -> str | None:
    """Return the SDK's resolved graph/tenant scope, or ``None`` when unknown."""
    return _graph_scope_id(sdk)


def _checked_graph_scope(sdk: object, graph_id: str | None = None) -> str:
    """Resolve and verify *sdk*'s canonical graph identity, failing closed.

    Raises :class:`TalkingPointScopeError` when the graph actually queried has
    no verifiable identity, when a wrapper-declared ``graph_id`` disagrees with
    it, or when the caller-supplied ``graph_id`` does.
    """
    scope_id = _graph_scope_id(sdk)
    if scope_id is None:
        raise TalkingPointScopeError(
            "cannot resolve the SDK graph scope; refusing an unscoped talking-point read"
        )
    declared = getattr(sdk, "graph_id", None)
    if declared is not None:
        if not isinstance(declared, str) or not declared.strip():
            raise TalkingPointScopeError("graph_id must be a non-empty string")
        if declared.strip() != scope_id:
            raise TalkingPointScopeError(
                f"declared graph_id {declared!r} does not match the graph "
                f"actually queried ({scope_id!r})"
            )
    if graph_id is not None:
        if not isinstance(graph_id, str) or not graph_id.strip():
            raise TalkingPointScopeError("graph_id must be a non-empty string")
        if scope_id != graph_id.strip():
            raise TalkingPointScopeError(
                f"graph_id {graph_id!r} does not match SDK graph scope {scope_id!r}"
            )
    return scope_id


def _graph_handle(sdk: object) -> Any:
    if hasattr(sdk, "_get_proj"):
        get_proj = sdk._get_proj
        proj = get_proj()
        return getattr(proj, "g", proj)
    if hasattr(sdk, "g"):
        return sdk.g
    raise TypeError(
        "talking_points reader requires a TortoiseSDK-like object "
        "with a resolved graph scope (via _get_proj() or a graph handle)"
    )


def _normalize_allowed_scope_ids(
    scope_id: str,
    allowed_scope_ids: Collection[str] | None,
) -> frozenset[str]:
    if allowed_scope_ids is None:
        return frozenset({scope_id})
    if isinstance(allowed_scope_ids, (str, bytes, bytearray)) or not isinstance(
        allowed_scope_ids, Collection
    ):
        raise TalkingPointScopeError(
            "allowed_scope_ids must be a collection of non-empty strings"
        )
    normalized = {scope_id}
    for item in allowed_scope_ids:
        if not isinstance(item, str) or not item.strip():
            raise TalkingPointScopeError(
                "allowed_scope_ids entries must be non-empty strings"
            )
        normalized.add(item.strip())
    return frozenset(normalized)


def _node_is_foreign(
    props: Mapping[str, Any],
    scope_id: str | Collection[str] | None,
) -> bool:
    if scope_id is None:
        return False
    allowed = (
        frozenset({scope_id}) if isinstance(scope_id, str) else frozenset(scope_id)
    )
    for key in GRAPH_ID_PROPERTIES:
        value = props.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in allowed:
            return True
    return False


def _run_read_query(graph: Any, cypher: str, params: dict[str, Any]) -> list:
    ro_query = getattr(graph, "ro_query", None)
    if callable(ro_query):
        return ro_query(cypher, params=params).result_set
    return graph.query(cypher, params=params).result_set


def _match_kind(props: Mapping[str, Any]) -> bool:
    for key in ("pointKind", "point_kind", "kind"):
        if props.get(key) == MARKETING_TALKING_POINT_KIND:
            return True
    return False


def _normalize_filter_values(value: object, *, field: str) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        values = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise TalkingPointContractError(
                    f"{field} filter entries must be non-empty strings, got {item!r}"
                )
            values.append(item)
        return values or None
    raise TalkingPointContractError(
        f"{field} filter must be a string or sequence of strings, got {value!r}"
    )


def _validate_talking_point_filters(
    since: str | None = None,
    status: str | Sequence[str] | None = None,
    tags: str | Sequence[str] | None = None,
) -> tuple[datetime | None, list[str] | None, list[str] | None]:
    since_dt: datetime | None = None
    if since is not None:
        try:
            since_dt = parse_strict_iso8601(since, field="since")
        except InvalidISO8601Error as exc:
            raise InvalidCursorError(str(exc)) from None

    status_filter = _normalize_filter_values(status, field="status")
    if status_filter is not None:
        invalid = [s for s in status_filter if s not in INVALIDATION_STATUSES]
        if invalid:
            raise TalkingPointContractError(
                f"status filter must be one of {', '.join(TALKING_POINT_STATUSES)}, "
                f"got {invalid[0]!r}"
            )
    tag_filter = _normalize_filter_values(tags, field="tags")
    return since_dt, status_filter, tag_filter


def _shape_talking_points_rows(
    raw_rows: Sequence[Any],
    *,
    since_dt: datetime | None,
    status_filter: list[str] | None,
    tag_filter: list[str] | None,
    allowed_scope_ids: frozenset[str],
    visible_ids: frozenset[str] | None,
    served: bool,
    graph: Any = None,
) -> list[dict[str, Any]]:
    from .ep_visibility import (
        claims_with_hidden_incident_edges,
        is_id_visible,
    )

    items: list[tuple[datetime, str, dict[str, Any], str | None]] = []
    for props in raw_rows:
        if not isinstance(props, Mapping) or not _match_kind(props):
            continue
        node_id = _first_present(props, "id", "eventId", "url")
        node_id = node_id if isinstance(node_id, str) and node_id.strip() else None
        if visible_ids is not None and not is_id_visible(node_id, visible_ids):
            continue
        if _node_is_foreign(props, allowed_scope_ids):
            continue
        try:
            item = talking_point_from_node(props).to_dict()
            item_dt = parse_strict_iso8601(item["updated_at"], field="updated_at")
        except (TalkingPointContractError, InvalidISO8601Error) as exc:
            # One corrupt stored row is a storage fault, not a bad caller
            # request: skip it rather than fail the whole portfolio read.
            logger.warning(
                "skipping malformed talking-point node %r: %s", node_id, exc,
            )
            continue
        if since_dt is not None and item_dt < since_dt:
            continue
        if status_filter is not None and item["status"] not in status_filter:
            continue
        if tag_filter:
            item_tags = set(item["tags"])
            if not all(tag in item_tags for tag in tag_filter):
                continue
        items.append((item_dt, item["talking_point_id"], item, node_id))

    if visible_ids is not None and items:
        node_ids = sorted({node_id for *_, node_id in items if node_id})
        if served:
            # The record row does not carry the live EP edge topology the
            # cache's hidden-incident check reads; do not mix record rows with
            # a stale cache graph answer. Redact variance for every item
            # (fail closed) when the caller is visibility-scoped.
            hidden = set(node_ids)
        else:
            try:
                hidden = claims_with_hidden_incident_edges(
                    graph, node_ids, visible_ids,
                )
            except Exception:
                hidden = set(node_ids)
        for _dt, _tp_id, item, node_id in items:
            # Keep the mapping per row: duplicate talkingPointId values must
            # not let a later visible node mask an earlier node's hidden edge.
            if node_id is None or node_id in hidden:
                # Variance would let a hidden incident edge be inverted (#16596).
                item["ep_variance"] = None

    items.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in items]


def read_talking_points(
    sdk: object,
    *,
    since: str | None = None,
    status: str | Sequence[str] | None = None,
    tags: str | Sequence[str] | None = None,
    graph_id: str | None = None,
    allowed_scope_ids: Collection[str] | None = None,
    use_record_serve: bool = True,
) -> list[dict[str, Any]]:
    """Read the ``marketing:talkingPoint`` portfolio, ordered by ``(updated_at, id)``.

    ``since`` is an inclusive lower bound (items updated at or after the
    cursor) and must be a strict ISO-8601 timestamp with timezone; an invalid
    cursor raises :class:`InvalidCursorError`, never an empty/full fallback.
    ``status`` / ``tags`` filter the portfolio; ``graph_id`` (when supplied)
    must match the SDK's graph scope and foreign-graph nodes are excluded.
    """
    since_dt, status_filter, tag_filter = _validate_talking_point_filters(
        since, status, tags,
    )

    scope_id = _checked_graph_scope(sdk, graph_id)
    effective_scope_ids = _normalize_allowed_scope_ids(scope_id, allowed_scope_ids)

    from .ep_visibility import resolve_visible_ids

    visible_ids = resolve_visible_ids()
    if visible_ids is not None and len(visible_ids) == 0:
        return []

    from . import record_serve as _record_serve

    served = False
    raw_rows: list[Any] = []
    fallback_reason: str | None = None
    if use_record_serve:
        record_reader = getattr(sdk, "_record_serve_skos_read", None)
        if callable(record_reader):
            served, record_rows, fallback_reason = record_reader(
                "read_talking_points",
                lambda conn, cur, org_id, graph_id: _record_serve.read_points_listing(
                    conn,
                    org_id=org_id,
                    graph_id=graph_id,
                    expanded_kinds=[MARKETING_TALKING_POINT_KIND],
                    include_retracted=True,
                    include_operators=False,
                    include_legacy_kind=True,
                    offset=0,
                    limit=None,
                    cur=cur,
                    visible_ids=visible_ids,
                )[0],
            )
            if served:
                raw_rows = list(record_rows or ())
    graph = None
    if not served:
        graph = _graph_handle(sdk)
        query = (
            "MATCH (n:Point) "
            "WHERE (n.pointKind = $kind OR n.point_kind = $kind OR n.kind = $kind) "
            "AND (n.is_operator IS NULL OR n.is_operator = false) "
            "RETURN properties(n)"
        )
        rows = _run_read_query(graph, query, {"kind": MARKETING_TALKING_POINT_KIND})
        for row in rows:
            props = row[0] if isinstance(row, (list, tuple)) and row else row
            raw_rows.append(props)

    items = _shape_talking_points_rows(
        raw_rows,
        since_dt=since_dt,
        status_filter=status_filter,
        tag_filter=tag_filter,
        allowed_scope_ids=effective_scope_ids,
        visible_ids=visible_ids,
        served=served,
        graph=graph,
    )
    if fallback_reason is not None:
        _record_serve.note_fallback(fallback_reason)
    return items


read_portfolio = read_talking_points


def poll_talking_points_from_record_rows(
    raw_rows: Sequence[Any],
    *,
    since: str | None = None,
    status: str | Sequence[str] | None = None,
    tags: str | Sequence[str] | None = None,
    allowed_scope_ids: Collection[str],
    visible_ids: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Build the ``tortoise.talking_points.v1`` envelope from record-serve rows."""
    since_dt, status_filter, tag_filter = _validate_talking_point_filters(
        since, status, tags,
    )
    if (
        allowed_scope_ids is None
        or isinstance(allowed_scope_ids, (str, bytes, bytearray))
        or not isinstance(allowed_scope_ids, Collection)
    ):
        raise TalkingPointScopeError(
            "allowed_scope_ids must be a non-empty collection of non-empty strings"
        )
    normalized_items = []
    for item in allowed_scope_ids:
        if not isinstance(item, str) or not item.strip():
            raise TalkingPointScopeError(
                "allowed_scope_ids must be a non-empty collection of non-empty strings"
            )
        normalized_items.append(item.strip())
    if not normalized_items:
        raise TalkingPointScopeError(
            "allowed_scope_ids must be a non-empty collection of non-empty strings"
        )
    normalized_scopes = frozenset(normalized_items)

    if visible_ids is not None and len(visible_ids) == 0:
        items: list[dict[str, Any]] = []
    else:
        items = _shape_talking_points_rows(
            raw_rows,
            since_dt=since_dt,
            status_filter=status_filter,
            tag_filter=tag_filter,
            allowed_scope_ids=normalized_scopes,
            visible_ids=visible_ids,
            served=True,
            graph=None,
        )
    cursor = items[-1]["updated_at"] if items else since
    return {
        "schema_version": TALKING_POINTS_SCHEMA_VERSION,
        "items": items,
        "count": len(items),
        "since": since,
        "cursor": cursor,
    }


def poll_talking_points(
    sdk: object,
    *,
    since: str | None = None,
    status: str | Sequence[str] | None = None,
    tags: str | Sequence[str] | None = None,
    graph_id: str | None = None,
    allowed_scope_ids: Collection[str] | None = None,
    use_record_serve: bool = True,
) -> dict[str, Any]:
    """Return the ``tortoise.talking_points.v1`` portfolio/cursor envelope."""
    items = read_talking_points(
        sdk,
        since=since,
        status=status,
        tags=tags,
        graph_id=graph_id,
        allowed_scope_ids=allowed_scope_ids,
        use_record_serve=use_record_serve,
    )
    cursor = items[-1]["updated_at"] if items else since
    return {
        "schema_version": TALKING_POINTS_SCHEMA_VERSION,
        "items": items,
        "count": len(items),
        "since": since,
        "cursor": cursor,
    }


@runtime_checkable
class KnowledgeProviderProtocol(Protocol):
    """Structural protocol for a ``tortoise.talking_points.v1`` provider."""

    schema_version: ClassVar[str]

    def poll_talking_points(
        self,
        *,
        since: str | None = None,
        status: str | Sequence[str] | None = None,
        tags: str | Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    def read_talking_points(
        self,
        *,
        since: str | None = None,
        status: str | Sequence[str] | None = None,
        tags: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]: ...


class KnowledgeProvider:
    """Concrete ``tortoise.talking_points.v1`` provider over a TortoiseSDK handle."""

    schema_version: ClassVar[str] = TALKING_POINTS_SCHEMA_VERSION

    def __init__(self, sdk: object, *, graph_id: str | None = None) -> None:
        self._sdk = sdk
        self.graph_id = graph_id

    def read_talking_points(
        self,
        *,
        since: str | None = None,
        status: str | Sequence[str] | None = None,
        tags: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        return read_talking_points(
            self._sdk, since=since, status=status, tags=tags, graph_id=self.graph_id,
        )

    def poll_talking_points(
        self,
        *,
        since: str | None = None,
        status: str | Sequence[str] | None = None,
        tags: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return poll_talking_points(
            self._sdk, since=since, status=status, tags=tags, graph_id=self.graph_id,
        )

    def poll(self, **kwargs: Any) -> dict[str, Any]:
        return self.poll_talking_points(**kwargs)

    def portfolio(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.read_talking_points(**kwargs)


TortoiseKnowledgeProvider = KnowledgeProvider
