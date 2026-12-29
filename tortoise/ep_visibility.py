"""Policy-agnostic caller visibility and write notifications for EP surfaces (#16596).

Tortoise's locked shared-EP model computes a single ``confidence_mean`` per
claim revision while read surfaces filter caller-visible edges and suppress
side-channel statistics whenever a claim has hidden incident evidence:

- Zero authorization or policy logic lives here: callers pass an opaque
  ``visible_ids`` set, enter :func:`ep_visibility_scope`, or register a
  process-level :data:`VisibilityResolver` via
  :func:`set_ep_visibility_resolver`.
- Default single-tenant OSS graphs have no external visibility policy
  (``get_ep_visibility_resolver() is None``), so there are no hidden nodes and
  unfiltered callers stay 100% unchanged. Multi-tenant or visibility-scoped
  hosts bind a resolver once at startup so every HTTP and MCP read executes
  inside :func:`bind_request_ep_visibility` / :func:`ep_visibility_scope`
  automatically (failing closed to ``frozenset()`` if a registered resolver
  raises).
- Closed-form variance inversion guard: because
  ``alpha + beta = mean*(1-mean)/variance - 1``, raw ``alpha``, ``beta``,
  ``variance``, and ``effective_n`` are omitted whenever a claim has >= 1
  hidden live incident edge (direct 1-hop, 2-hop operator-mediated, or
  ``mitigated_by`` relevance modifier).
- Internal tilt accumulators (``ep_support_pressure``, ``ep_attack_pressure``)
  are ALWAYS stripped unconditionally on non-admin read and export payloads,
  regardless of whether a caller-visibility scope is active.

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Mapping
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .live import (
    EPISTEMIC_LABELS,
    _live_only,
    _terminal_excluded,
    direction_flows,
    epistemic_disjunction,
    epistemic_identity,
)


def _exclude_status_clause(alias: str) -> str:
    return _terminal_excluded(f"{alias}.status")

logger = logging.getLogger(__name__)

# Internal v3.47 Tilted-Beta EP pressure accumulators persisted on graph nodes.
# Subtracting visible edge tilts from these would recover hidden opposing/support
# tilt magnitude even below the 0.5 conflict threshold — never expose on
# non-admin read or export responses (#16596).
INTERNAL_EP_PRESSURE_PROPS: frozenset[str] = frozenset({
    "ep_support_pressure",
    "ep_attack_pressure",
})

# Raw EP accumulator operands that leak the hidden P16 conflict oracle
# (``ep_conflict``) or the posterior/prior (alpha, beta) pair — whose
# closed-form inversion recovers hidden sample size / opposing tilt. Stripped
# from non-admin raw-property read/export payloads whenever a caller
# visibility scope is active (#16596 F1). ``confidence`` (the shared mean) is
# deliberately retained per the locked shared-EP model.
INTERNAL_EP_VISIBILITY_PROPS: frozenset[str] = frozenset({
    "ep_conflict",
    "posterior_alpha",
    "posterior_beta",
    "ep_alpha",
    "ep_beta",
})

# Probabilistic supersession state properties persisted on graph nodes (#16672).
# Stripped from raw-property read/export payloads whenever a caller visibility
# scope is active so hidden challengers, hidden targets, and restricted sources
# cannot leak via raw properties (#16596 / perm-d7). Filtered supersession
# state is served via ``probabilistic_supersession.read_visible_supersession_state``.
INTERNAL_SUPERSESSION_VISIBILITY_PROPS: frozenset[str] = frozenset({
    "supersessionBand",
    "supersessionCandidateId",
    "supersessionChallengeId",
    "supersessionLLR",
    "supersessionConfidence",
    "supersessionRatio",
    "supersessionSources",
    "supersessionVerifications",
    "supersessionUpdatedAt",
    "supersessionLockedIn",
    "supersessionLockedInBy",
    "supersessionPriorStatus",
    "supersessionRestoredAt",
    "supersessionRestoredBy",
    "supersessionTargetId",
    "supersessionStampedEndedAt",
})

# Canonical-drift reconciliation state persisted on graph nodes (#16682).
# Stripped from raw-property read/export payloads whenever a caller visibility
# scope is active so dismissal/writeback audit metadata cannot leak; the filtered
# drift record is served via ``canonical_drift.read_visible_drift_state``.
INTERNAL_DRIFT_VISIBILITY_PROPS: frozenset[str] = frozenset({
    "driftSnoozedAt",
    "driftSnoozedBy",
    "driftSnoozedUntilSync",
    "driftSnoozedReason",
    "driftDismissedAt",
    "driftDismissedBy",
    "driftDismissedAtSync",
    "driftDismissReason",
    "driftRestoredAt",
    "driftRestoredBy",
    "driftRestoreReason",
    "driftWritebackAt",
    "driftWritebackBy",
    "driftWritebackMode",
    "driftWritebackIntent",
    "driftLastSyncSource",
    "driftLastSyncAt",
})

_CURRENT_VISIBLE_IDS: ContextVar[frozenset[str] | None] = ContextVar(
    "tortoise_ep_visible_ids",
    default=None,
)

# Tracks the intersection of active explicit ``ep_visibility_scope`` (and
# nested ``bind_request_ep_visibility``) ceilings independently of the
# pre-auth fail-closed ``frozenset()`` bound at request frame entry. This
# prevents an explicit inner restriction entered before authentication from
# being conflated with the pre-auth binding when both narrow to ``frozenset()``.
_EXPLICIT_SCOPE_CEILING: ContextVar[frozenset[str] | None] = ContextVar(
    "tortoise_ep_explicit_scope_ceiling",
    default=None,
)

_REQUEST_METADATA_KEYS: frozenset[str] = frozenset({
    "surface",
    "path",
    "method",
    "headers",
    "state",
    "key_id",
})

DEFAULT_ACTION_GATES: tuple[str, ...] = (
    "can_read",
    "can_write",
    "can_delete",
    "can_share_internal",
    "can_share_external",
)

#: Raw verbatim text fields stripped from caller-facing payloads whenever the
#: active visibility frame denies raw-source access for an item's Space.
RAW_SOURCE_FIELDS: frozenset[str] = frozenset({
    "raw_content",
    "rawContent",
    "transcript",
    "raw_quote",
    "rawQuote",
    "excerpt",
    "verbatim_text",
    "verbatimText",
    "quote",
    "turns",
})


class _InvalidVisibilityValue(ValueError):
    """The registered resolver returned a malformed visibility frame."""


@dataclass(frozen=True)
class VisibilityExtras:
    """Structured caller-policy fields bound independently of ``visible_ids``.

    ``None`` on a set field means "not restricted"; an explicit empty set is an
    active deny-all for that dimension. ``action_gates=None`` preserves the
    pre-#17582 contract where only node IDs were filtered.
    """

    allowed_space_ids: frozenset[str] | None = None
    all_spaces: bool = False
    allow_raw_sources: bool = False
    raw_source_allowed_spaces: frozenset[str] | None = None
    action_gates: Mapping[str, bool] | None = None

    def raw_allowed(self, space_id: str | None = None) -> bool:
        if self.allow_raw_sources:
            return True
        spaces = self.raw_source_allowed_spaces
        if not spaces:
            return False
        return isinstance(space_id, str) and bool(space_id.strip()) and space_id in spaces

    def action_allowed(self, action: str) -> bool:
        if self.action_gates is None:
            return True
        return bool(self.action_gates.get(action, False))


@dataclass(frozen=True)
class VisibilityFrame:
    """Opaque caller visibility policy resolved once per request.

    Public core holds zero authorization policy: the host's registered
    :data:`VisibilityResolver` returns this frame (or an iterable of visible IDs,
    which is normalized to the legacy ID-only frame). A resolver returning a
    mapping may supply ``visible_ids``, ``allowed_space_ids``, ``all_spaces``,
    ``raw_source_allowed_spaces`` / ``raw_read_space_ids``, ``allow_raw_sources``
    and ``action_gates`` / ``action_capabilities``.
    """

    visible_ids: frozenset[str] | None = None
    allowed_space_ids: frozenset[str] | None = None
    all_spaces: bool = True
    allow_raw_sources: bool = False
    raw_source_allowed_spaces: frozenset[str] | None = None
    action_gates: Mapping[str, bool] | None = None

    def raw_allowed(self, space_id: str | None = None) -> bool:
        if self.allow_raw_sources:
            return True
        spaces = self.raw_source_allowed_spaces
        if not spaces:
            return False
        return isinstance(space_id, str) and bool(space_id.strip()) and space_id in spaces

    def action_allowed(self, action: str) -> bool:
        if self.action_gates is None:
            return True
        return bool(self.action_gates.get(action, False))


class ActionDeniedError(PermissionError):
    """An active visibility frame denied a requested action (fail closed)."""

    def __init__(self, action: str, detail: str | None = None):
        raw = action[4:] if action.startswith("can_") else action
        self.action = action if action.startswith("can_") else f"can_{action}"
        self.code = f"{raw}_denied"
        self.detail = detail or f"Action denied by policy: {action}"
        super().__init__(self.detail)

    def as_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "code": self.code,
            "action": self.action,
            "detail": self.detail,
        }


_CURRENT_VISIBILITY_EXTRAS: ContextVar[VisibilityExtras | None] = ContextVar(
    "tortoise_ep_visibility_extras",
    default=None,
)
_CURRENT_GRAPH_NAMESPACE: ContextVar[str | None] = ContextVar(
    "tortoise_ep_graph_namespace",
    default=None,
)
_CURRENT_TARGET_SCOPE: ContextVar[str | None] = ContextVar(
    "tortoise_ep_target_scope",
    default=None,
)


def _extract_target_scope(context: Mapping[str, Any] | None) -> str | None:
    if not context:
        return None
    headers = context.get("headers")
    if isinstance(headers, Mapping):
        for key, val in headers.items():
            if str(key).lower() == "x-tortoise-scope" and isinstance(val, str) and val:
                return val
    scope = context.get("target_scope_id")
    return scope if isinstance(scope, str) and scope else None


@dataclass(frozen=True)
class _RequestVisibilityFrame:
    """Immutable per-request visibility frame stored in a ContextVar (#16596).

    - ``outer_visible_ids``: ambient scope captured before the request entered.
    - ``pre_auth_visible_ids``: scope bound at frame entry (e.g. pre-auth
      fail-closed empty set); detects explicit inner ``ep_visibility_scope``
      narrowing before authentication.
    - ``request_context``: request-level metadata (``surface``, ``path``,
      ``method``, ``headers``, ``state``) inherited by downstream re-binds that
      do not carry the ``Request`` object (e.g. ``_data_sdk*``).
    - ``authenticated_bound``: once ``True`` (at entry for pre-authenticated
      frames or after the first authenticated rebind), every subsequent
      resolve/rebind in this frame intersects with ``_CURRENT_VISIBLE_IDS``
      and can never widen.
    """

    outer_visible_ids: frozenset[str] | None
    pre_auth_visible_ids: frozenset[str] | None
    request_context: Mapping[str, Any]
    authenticated_bound: bool = False
    authenticated_visible_ids: frozenset[str] | None = None
    outer_visibility_extras: VisibilityExtras | None = None
    pre_auth_visibility_extras: VisibilityExtras | None = None
    authenticated_visibility_extras: VisibilityExtras | None = None


_REQUEST_VISIBILITY_FRAME: ContextVar[_RequestVisibilityFrame | None] = ContextVar(
    "tortoise_ep_request_visibility_frame",
    default=None,
)

EPWriteHook = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]
_WRITE_HOOK: EPWriteHook | None = None
_WRITE_CONTEXT: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "tortoise_ep_write_context", default=None,
)
# The public question receipt intentionally combines new and linked evidence.
# Let the SDK report new evidence before that distinction is lost.
_QUESTION_EVIDENCE_WRITER: ContextVar[Callable[[str], None] | None] = ContextVar(
    "tortoise_question_evidence_writer", default=None,
)
_WRITE_FIELDS = ("org_id", "user_id", "key_id", "graph_id", "graph_namespace", "scopes", "surface")


class EPWriteQuarantinedError(RuntimeError):
    """A host retained a proposed write for review before persistence."""

    def __init__(self, quarantine_id: str | None, reason: str, target_scope_id: str | None):
        super().__init__(reason)
        self.quarantine_id = quarantine_id
        self.reason = reason
        self.target_scope_id = target_scope_id

    def as_dict(self) -> dict[str, Any]:
        return {"status": "quarantined", "quarantine_id": self.quarantine_id, "reason": self.reason}


class EPWriteDeniedError(PermissionError):
    """A host refused the proposed write before persistence."""


def set_ep_write_hook(hook: EPWriteHook | None) -> None:
    """Register a synchronous host callback at startup, or clear it with None."""
    if hook is not None and not callable(hook):
        raise TypeError("ep write hook must be callable or None")
    global _WRITE_HOOK
    _WRITE_HOOK = hook


def get_ep_write_hook() -> EPWriteHook | None:
    return _WRITE_HOOK


def _write_context(context: Mapping[str, Any]) -> dict[str, Any]:
    # Keep the requested scope distinct from a host-selected default. Never
    # forward credentials or the request's mutable headers.
    result = {key: context.get(key) for key in _WRITE_FIELDS}
    headers = context.get("headers") or {}
    scope = headers.get("x-tortoise-scope", headers.get("X-Tortoise-Scope"))
    result["headers"] = {"x-tortoise-scope": scope} if scope is not None else {}
    result["target_scope_id"] = scope or context.get("target_scope_id")
    return result


@contextmanager
def _ep_write_scope(context: Mapping[str, Any] | None):
    if _WRITE_HOOK is None:
        yield
        return
    token = _WRITE_CONTEXT.set(_write_context(context) if context else None)
    try:
        yield
    finally:
        _WRITE_CONTEXT.reset(token)


def _current_write_context() -> dict[str, Any]:
    """Serializable caller metadata for a deferred write, without credentials."""
    return dict(_WRITE_CONTEXT.get() or {})


@contextmanager
def bind_ep_point_writer(
    content: str,
    target_scope_id: str | None,
    *,
    active: bool = True,
):
    """Bind a once-only persistence-boundary callback for a point write."""
    if not active:
        yield lambda _item_id: None
        return
    reported: set[str] = set()

    def _report(item_id: str) -> None:
        if not item_id or item_id in reported:
            return
        reported.add(item_id)
        notify_ep_write(
            "item_written",
            item_id=item_id,
            content=content,
            target_scope_id=target_scope_id,
        )

    token = _QUESTION_EVIDENCE_WRITER.set(_report)
    try:
        yield _report
    finally:
        _QUESTION_EVIDENCE_WRITER.reset(token)


def check_ep_write(content: str) -> str | None:
    """Return any host-selected scope for the matching item_written event."""
    result = notify_ep_write("pre_write", content=content)
    return (result.get("target_scope_id") or result.get("scope_id")) if result else None


def notify_ep_write(
    event: str, *, item_id: str | None = None, content: str | None = None,
    target_scope_id: str | None = None, extra: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Check a proposed write or report a persisted item to the registered host.

    Only pre_write can refuse a write. Post-write failures are logged and
    cannot roll back a committed item. Hosts needing retries own their delivery.
    """
    hook = _WRITE_HOOK
    if hook is None:
        return None
    context = _WRITE_CONTEXT.get() or {}
    target = target_scope_id if target_scope_id is not None else context.get("target_scope_id")
    try:
        result = hook({**context, "headers": dict(context.get("headers") or {}),
                       "event": event, "item_id": item_id, "content": content,
                       "target_scope_id": target, "extra": extra})
    except Exception as exc:
        if event != "item_written":
            raise
        # The write has committed. Raising here would release idempotency
        # claims and invite a duplicate on retry. Keep hook payloads out of logs.
        logger.error("EP item_written notification failed (%s)", type(exc).__name__)
        return None
    if event == "pre_write" and result is not None:
        action = result.get("action", "allow")
        if action == "quarantine":
            raise EPWriteQuarantinedError(
                result.get("quarantine_id"), result.get("reason") or "Write quarantined",
                result.get("target_scope_id") or result.get("scope_id") or target,
            )
        if action != "allow":
            raise EPWriteDeniedError(result.get("reason") or "Write denied")
    return result


VisibilityResolver = Callable[[Mapping[str, Any]], AbstractSet[str] | None]

_VISIBILITY_RESOLVER_LOCK = threading.Lock()
_VISIBILITY_RESOLVER: VisibilityResolver | None = None

# Distinguishes an explicitly pre-resolved ``None`` (unfiltered caller) from
# "not provided — invoke the resolver synchronously" (#17013).
_UNSET = object()


def set_ep_visibility_resolver(
    resolver: VisibilityResolver | None,
) -> VisibilityResolver | None:
    """Register (or clear) the process-level caller-visibility resolver.

    Returns the previously registered resolver so hosts and tests can cleanly
    swap or restore it in a ``finally:`` block.

    Passing ``None`` restores the default single-tenant unfiltered mode (no
    hidden nodes). Multi-tenant or visibility-scoped hosts register a resolver
    once at startup; every HTTP request and MCP tool dispatch resolves caller
    visibility through it automatically.
    """
    if resolver is not None and not callable(resolver):
        raise TypeError("ep visibility resolver must be callable or None")
    global _VISIBILITY_RESOLVER
    with _VISIBILITY_RESOLVER_LOCK:
        previous = _VISIBILITY_RESOLVER
        _VISIBILITY_RESOLVER = resolver
        return previous


def get_ep_visibility_resolver() -> VisibilityResolver | None:
    """Return the currently registered caller-visibility resolver, or ``None``."""
    return _VISIBILITY_RESOLVER


def current_ep_visibility_scope() -> frozenset[str] | None:
    """Return the currently bound ambient visibility scope, or ``None``."""
    return _CURRENT_VISIBLE_IDS.get()


def current_visibility_frame() -> VisibilityFrame | None:
    """Return the active structured visibility frame, or ``None`` when unfiltered."""
    vis = _CURRENT_VISIBLE_IDS.get()
    extras = _CURRENT_VISIBILITY_EXTRAS.get()
    if vis is None and extras is None:
        return None
    if extras is None:
        return VisibilityFrame(
            visible_ids=vis, all_spaces=True, allow_raw_sources=True)
    return VisibilityFrame(
        visible_ids=vis,
        allowed_space_ids=extras.allowed_space_ids,
        all_spaces=extras.all_spaces,
        allow_raw_sources=extras.allow_raw_sources,
        raw_source_allowed_spaces=extras.raw_source_allowed_spaces,
        action_gates=extras.action_gates,
    )


def current_allowed_space_ids() -> frozenset[str] | None:
    """SQL pre-filter Spaces for the active frame, or ``None`` when unrestricted."""
    extras = _CURRENT_VISIBILITY_EXTRAS.get()
    if extras is None or extras.all_spaces:
        return None
    return extras.allowed_space_ids if extras.allowed_space_ids is not None else frozenset()


def current_graph_namespace() -> str | None:
    """Graph namespace bound to the active request, for SQL Space scoping."""
    return _CURRENT_GRAPH_NAMESPACE.get()


def _bind_record_space_scope(read):
    """Carry the SQL Space filter across search workers, including nested reads."""
    from functools import wraps

    extras = _CURRENT_VISIBILITY_EXTRAS.get()
    namespace = current_graph_namespace()
    # Access to every item does not imply raw access to every Space.
    if extras is None or (extras.all_spaces and not extras.raw_source_allowed_spaces):
        return read

    @wraps(read)
    def scoped(*args, **kwargs):
        effective = _narrow_extras(_CURRENT_VISIBILITY_EXTRAS.get(), extras)
        token = _CURRENT_VISIBILITY_EXTRAS.set(effective)
        ns_token = _CURRENT_GRAPH_NAMESPACE.set(namespace)
        try:
            return read(*args, **kwargs)
        finally:
            _CURRENT_GRAPH_NAMESPACE.reset(ns_token)
            _CURRENT_VISIBILITY_EXTRAS.reset(token)

    return scoped


def action_allowed(action: str) -> bool:
    """Return True unless an active action policy denies *action*."""
    key = action if action.startswith("can_") else f"can_{action}"
    frame = current_visibility_frame()
    if frame is None:
        return True
    return frame.action_allowed(key)


def require_action(action: str) -> None:
    """Raise :class:`ActionDeniedError` when the active frame denies *action*."""
    if not action_allowed(action):
        raise ActionDeniedError(action)


def is_raw_source_allowed(space_id: str | None = None) -> bool:
    """Whether verbatim raw sources are readable for *space_id* (fail closed)."""
    frame = current_visibility_frame()
    if frame is None:
        return True
    if space_id is None:
        space_id = _CURRENT_TARGET_SCOPE.get()
    return frame.raw_allowed(space_id)


def raw_source_fields_to_strip(space_id: str | None = None) -> frozenset[str]:
    """Raw verbatim field names stripped for the active frame (empty = allow)."""
    return frozenset() if is_raw_source_allowed(space_id) else RAW_SOURCE_FIELDS


def strip_raw_source_fields(
    payload: Any,
    *,
    space_id: str | None = None,
) -> Any:
    """Recursively remove raw verbatim text while keeping distilled payloads."""
    if isinstance(payload, Mapping) and space_id is None:
        for key in ("scope_id", "space_id", "scopeId", "spaceId"):
            cand = payload.get(key)
            if isinstance(cand, str) and cand:
                space_id = cand
                break
    if payload is None or is_raw_source_allowed(space_id):
        return payload
    if isinstance(payload, Mapping):
        out: dict[Any, Any] = {}
        changed = False
        for key, value in payload.items():
            if isinstance(key, str) and key in RAW_SOURCE_FIELDS and not (
                    key == "turns" and isinstance(value, int)
                    and not isinstance(value, bool)):
                changed = True
                continue
            child = strip_raw_source_fields(value, space_id=space_id)
            if child is not value:
                changed = True
            out[key] = child
        return out if changed else payload
    if isinstance(payload, list):
        items = [strip_raw_source_fields(v, space_id=space_id) for v in payload]
        return items if any(a is not b for a, b in zip(items, payload, strict=True)) else payload
    if isinstance(payload, tuple):
        items = tuple(strip_raw_source_fields(v, space_id=space_id) for v in payload)
        return items if any(a is not b for a, b in zip(items, payload, strict=True)) else payload
    return payload


def _normalize_id_set(value: object, field: str) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes, bytearray, Mapping)):
        raise _InvalidVisibilityValue(f"{field} must be a collection of strings")
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError as exc:
        raise _InvalidVisibilityValue(
            f"{field} must be a collection of strings") from exc
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise _InvalidVisibilityValue(f"{field} entries must be strings")
        out.append(item)
    return frozenset(out)


def _normalize_action_gates(value: object) -> Mapping[str, bool] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _InvalidVisibilityValue("action_gates must be a mapping")
    for key, val in value.items():
        if not isinstance(key, str) or not isinstance(val, bool):
            raise _InvalidVisibilityValue(
                "action_gates entries must be string -> boolean")
    return {action: bool(value.get(action, False)) for action in DEFAULT_ACTION_GATES}


def _fail_closed_visibility() -> VisibilityFrame:
    """The frame bound when a resolver raises or returns invalid data."""
    return VisibilityFrame(
        visible_ids=frozenset(),
        allowed_space_ids=frozenset(),
        all_spaces=False,
        allow_raw_sources=False,
        raw_source_allowed_spaces=frozenset(),
        action_gates={action: False for action in DEFAULT_ACTION_GATES},
    )


def _visibility_frame_from_resolved(resolved: object) -> VisibilityFrame | None:
    if resolved is None:
        return None
    if isinstance(resolved, VisibilityFrame):
        if not isinstance(resolved.all_spaces, bool):
            raise _InvalidVisibilityValue("all_spaces must be a boolean")
        if not isinstance(resolved.allow_raw_sources, bool):
            raise _InvalidVisibilityValue("allow_raw_sources must be a boolean")
        all_spaces = resolved.all_spaces
        visible_ids = _normalize_id_set(resolved.visible_ids, "visible_ids")
        if visible_ids is None and not all_spaces:
            # A space-scoped frame without an ID set cannot prove any graph
            # node visible — fail closed rather than behave as unfiltered.
            visible_ids = frozenset()
        allowed = _normalize_id_set(
            resolved.allowed_space_ids, "allowed_space_ids")
        if all_spaces:
            allowed = None
        elif allowed is None:
            allowed = frozenset()
        return VisibilityFrame(
            visible_ids=visible_ids,
            allowed_space_ids=allowed,
            all_spaces=all_spaces,
            allow_raw_sources=resolved.allow_raw_sources,
            raw_source_allowed_spaces=_normalize_id_set(
                resolved.raw_source_allowed_spaces,
                "raw_source_allowed_spaces"),
            action_gates=_normalize_action_gates(resolved.action_gates),
        )
    if isinstance(resolved, Mapping):
        all_spaces = resolved.get("all_spaces", False)
        if not isinstance(all_spaces, bool):
            raise _InvalidVisibilityValue("all_spaces must be a boolean")
        allow_raw = resolved.get("allow_raw_sources", False)
        if not isinstance(allow_raw, bool):
            raise _InvalidVisibilityValue("allow_raw_sources must be a boolean")
        raw_spaces_raw = resolved.get(
            "raw_source_allowed_spaces",
            resolved.get("raw_read_space_ids"),
        )
        action_raw = resolved.get(
            "action_gates", resolved.get("action_capabilities"))
        if "visible_ids" in resolved:
            visible_ids = _normalize_id_set(
                resolved.get("visible_ids"), "visible_ids")
        elif all_spaces:
            visible_ids = None
        else:
            visible_ids = frozenset()
        if visible_ids is None and not all_spaces:
            visible_ids = frozenset()
        allowed = None if all_spaces else _normalize_id_set(
            resolved.get("allowed_space_ids"), "allowed_space_ids")
        if not all_spaces and allowed is None:
            allowed = frozenset()
        return VisibilityFrame(
            visible_ids=visible_ids,
            allowed_space_ids=allowed,
            all_spaces=all_spaces,
            allow_raw_sources=allow_raw,
            raw_source_allowed_spaces=_normalize_id_set(
                raw_spaces_raw, "raw_source_allowed_spaces"),
            action_gates=_normalize_action_gates(action_raw),
        )
    # Legacy resolver contract: an iterable of visible node IDs.
    return VisibilityFrame(
        visible_ids=_normalize_id_set(resolved, "visible_ids"),
        all_spaces=True,
        allow_raw_sources=True,
    )


def resolve_request_visibility(
    context: Mapping[str, Any],
) -> VisibilityFrame | None:
    """Invoke the registered resolver and normalize its result to a frame.

    ``None`` (no resolver or explicit ``None``) means unfiltered single-tenant
    mode. Any exception or malformed value fails closed to an empty-visibility,
    deny-raw, deny-all-actions frame — never open to ``None``.
    """
    resolver = _VISIBILITY_RESOLVER
    if resolver is None:
        return None
    try:
        resolved = resolver(context)
    except Exception:
        logger.warning(
            "ep_visibility resolver raised; failing closed to empty visible set",
            exc_info=True,
        )
        return _fail_closed_visibility()
    try:
        return _visibility_frame_from_resolved(resolved)
    except _InvalidVisibilityValue as exc:
        logger.warning(
            "ep_visibility resolver returned invalid data (%s); failing closed",
            exc,
        )
        return _fail_closed_visibility()


def resolve_request_visible_ids(
    context: Mapping[str, Any],
) -> frozenset[str] | None:
    """Visible node IDs for *context* (backward-compatible arm of the resolver)."""
    frame = resolve_request_visibility(context)
    return None if frame is None else frame.visible_ids


async def _resolve_request_visibility_offload(
    context: Mapping[str, Any],
    offload,
) -> VisibilityFrame | None:
    """Resolve *context*'s visibility frame through *offload*, failing closed."""
    if _VISIBILITY_RESOLVER is None:
        return None
    from tortoise.monitoring import confine_context

    frame = _REQUEST_VISIBILITY_FRAME.get()

    def _compute() -> tuple[VisibilityFrame | None]:
        effective_context = _merge_request_context(frame, context)
        return (resolve_request_visibility(effective_context),)

    try:
        outcome = await offload(confine_context(_compute))
    except Exception:
        logger.warning(
            "ep_visibility resolver offload failed; failing closed to empty visible set",
            exc_info=True,
        )
        return _fail_closed_visibility()
    if isinstance(outcome, tuple) and len(outcome) == 1:
        resolved = outcome[0]
        if resolved is None or isinstance(resolved, VisibilityFrame):
            return resolved
    logger.warning(
        "ep_visibility offload returned no result (%s); failing closed to empty visible set",
        type(outcome).__name__,
    )
    return _fail_closed_visibility()


async def _resolve_request_visible_ids_offload(
    context: Mapping[str, Any],
    offload,
) -> frozenset[str] | None:
    """Resolve *context*'s visible IDs through *offload* (legacy arm)."""
    frame = await _resolve_request_visibility_offload(context, offload)
    return None if frame is None else frame.visible_ids


def _narrow_visibility(
    ceiling: frozenset[str] | None,
    resolved: frozenset[str] | None,
) -> frozenset[str] | None:
    """Combine *ceiling* and *resolved* without ever widening *ceiling*."""
    if ceiling is not None and resolved is not None:
        return ceiling & resolved
    if ceiling is not None:
        return ceiling
    return resolved


def _extras_from_frame(frame: VisibilityFrame | None) -> VisibilityExtras | None:
    """Structured restrictions carried by *frame* (None = legacy/unrestricted)."""
    if frame is None:
        return None
    if (frame.allowed_space_ids is None and frame.all_spaces
            and frame.allow_raw_sources
            and frame.raw_source_allowed_spaces is None
            and frame.action_gates is None):
        return None
    allowed = frame.allowed_space_ids
    if not frame.all_spaces and allowed is None:
        allowed = frozenset()
    return VisibilityExtras(
        allowed_space_ids=allowed,
        all_spaces=frame.all_spaces,
        allow_raw_sources=frame.allow_raw_sources,
        raw_source_allowed_spaces=frame.raw_source_allowed_spaces,
        action_gates=frame.action_gates,
    )


def _narrow_space_sets(
    outer: frozenset[str] | None,
    new: frozenset[str] | None,
) -> frozenset[str] | None:
    if outer is None:
        return new
    if new is None:
        return outer
    return outer & new


def _narrow_extras(
    outer: VisibilityExtras | None,
    new: VisibilityExtras | None,
) -> VisibilityExtras | None:
    """Intersect two structured policies; ``None`` means unrestricted."""
    if outer is None:
        return new
    if new is None:
        return outer
    all_spaces = outer.all_spaces and new.all_spaces
    outer_allowed = (None if outer.all_spaces else
                     (outer.allowed_space_ids if outer.allowed_space_ids is not None
                      else frozenset()))
    new_allowed = (None if new.all_spaces else
                   (new.allowed_space_ids if new.allowed_space_ids is not None
                    else frozenset()))
    allowed = None if all_spaces else _narrow_space_sets(
        outer_allowed, new_allowed)
    raw_all = outer.allow_raw_sources and new.allow_raw_sources
    # `None` with allow_raw_sources=False means DENY-ALL, never unrestricted.
    outer_raw = (None if outer.allow_raw_sources else (
        outer.raw_source_allowed_spaces
        if outer.raw_source_allowed_spaces is not None else frozenset()))
    new_raw = (None if new.allow_raw_sources else (
        new.raw_source_allowed_spaces
        if new.raw_source_allowed_spaces is not None else frozenset()))
    raw_spaces = (None if raw_all
                  else _narrow_space_sets(outer_raw, new_raw) or frozenset())
    if outer.action_gates is None:
        gates = new.action_gates
    elif new.action_gates is None:
        gates = outer.action_gates
    else:
        gates = {
            action: bool(outer.action_gates.get(action, False))
            and bool(new.action_gates.get(action, False))
            for action in DEFAULT_ACTION_GATES
        }
    return VisibilityExtras(
        allowed_space_ids=allowed,
        all_spaces=all_spaces,
        allow_raw_sources=raw_all,
        raw_source_allowed_spaces=raw_spaces,
        action_gates=gates,
    )


def _coerce_visibility_pre_resolved(value: object) -> VisibilityFrame | None:
    """Accept a frame, an explicit ``None``, or a legacy ID collection."""
    if value is None:
        return None
    try:
        return _visibility_frame_from_resolved(value)
    except _InvalidVisibilityValue:
        return _fail_closed_visibility()


def _extract_request_metadata(
    context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not context:
        return {}
    meta: dict[str, Any] = {}
    for key in _REQUEST_METADATA_KEYS:
        if key not in context:
            continue
        val = context[key]
        if val is None:
            continue
        if key == "headers" and isinstance(val, Mapping):
            if val:
                meta[key] = dict(val)
            continue
        meta[key] = val
    return meta


def _merge_request_context(
    frame: _RequestVisibilityFrame | None,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    if frame is None or not frame.request_context:
        return dict(context)
    merged = dict(frame.request_context)
    for key, val in context.items():
        if key in _REQUEST_METADATA_KEYS:
            if val is None and key in merged:
                continue
            if (
                key == "headers"
                and isinstance(val, Mapping)
                and not val
                and merged.get("headers")
            ):
                continue
        merged[key] = val
    return merged


@contextmanager
def bind_request_ep_visibility(
    context: Mapping[str, Any],
    *,
    pre_resolved: object = _UNSET,
):
    """Bind request caller visibility from the registered resolver for a read boundary.

    Never widens an already-active ambient :func:`ep_visibility_scope`:
    - ambient active + resolver returns a set → binds ``ambient & resolved``
    - ambient active + resolver returns ``None`` → keeps ``ambient``
    - no ambient scope → binds ``resolve_request_visibility(context)``

    Pass ``pre_resolved`` (including an explicit ``None``) to bind a value
    already computed off the event loop without invoking the resolver here.
    """
    ambient = current_ep_visibility_scope()
    if pre_resolved is _UNSET:
        frame = _REQUEST_VISIBILITY_FRAME.get()
        effective_context = _merge_request_context(frame, context)
        resolved_frame = resolve_request_visibility(effective_context)
    else:
        resolved_frame = _coerce_visibility_pre_resolved(pre_resolved)
    resolved = None if resolved_frame is None else resolved_frame.visible_ids
    bound = _narrow_visibility(ambient, resolved)
    _ns = context.get("graph_namespace")
    ns_token = (
        _CURRENT_GRAPH_NAMESPACE.set(_ns)
        if isinstance(_ns, str) and _ns else None
    )
    _target = _extract_target_scope(
        _merge_request_context(_REQUEST_VISIBILITY_FRAME.get(), context))
    scope_token = _CURRENT_TARGET_SCOPE.set(_target)
    try:
        with ep_visibility_scope(resolved_frame), _ep_write_scope(
            _merge_request_context(_REQUEST_VISIBILITY_FRAME.get(), context) if _WRITE_HOOK else None
        ):
            yield bound
    finally:
        _CURRENT_TARGET_SCOPE.reset(scope_token)
        if ns_token is not None:
            _CURRENT_GRAPH_NAMESPACE.reset(ns_token)


@contextmanager
def _request_ep_visibility_frame(
    initial_context: Mapping[str, Any] | None = None,
    *,
    pre_resolved: object = _UNSET,
):
    """Wrap an HTTP/MCP request so outer visibility is preserved and reset on exit.

    When *initial_context* is provided, resolves and binds it immediately and
    stores its request-level metadata (``surface``, ``path``, ``method``,
    ``headers``, ``state``) on the frame so downstream authenticated re-binds
    that do not carry the ``Request`` object inherit them automatically.
    Otherwise preserves the current outer scope while installing the reset
    boundary for downstream post-auth binding.
    """
    outer = current_ep_visibility_scope()
    outer_extras = _CURRENT_VISIBILITY_EXTRAS.get()
    outer_ns = _CURRENT_GRAPH_NAMESPACE.get()
    outer_frame = _REQUEST_VISIBILITY_FRAME.get()
    base_meta = _extract_request_metadata(initial_context)
    initial_authed = bool(initial_context and initial_context.get("authenticated"))
    if initial_context is not None:
        if pre_resolved is _UNSET:
            effective_context = _merge_request_context(outer_frame, initial_context)
            resolved_frame = resolve_request_visibility(effective_context)
        else:
            resolved_frame = _coerce_visibility_pre_resolved(pre_resolved)
        resolved = None if resolved_frame is None else resolved_frame.visible_ids
        bound = _narrow_visibility(outer, resolved)
        bound_extras = _narrow_extras(
            outer_extras, _extras_from_frame(resolved_frame))
        write_ctx = (
            _merge_request_context(outer_frame, initial_context)
            if _WRITE_HOOK
            else None
        )
        vis_token = _CURRENT_VISIBLE_IDS.set(bound)
        extras_token = _CURRENT_VISIBILITY_EXTRAS.set(bound_extras)
        _initial_ns = initial_context.get("graph_namespace")
        ns_token = _CURRENT_GRAPH_NAMESPACE.set(
            _initial_ns if isinstance(_initial_ns, str) and _initial_ns
            else outer_ns)
        _outer_target = _CURRENT_TARGET_SCOPE.get()
        scope_token = _CURRENT_TARGET_SCOPE.set(
            _extract_target_scope(initial_context) or _outer_target)
        try:
            with _ep_write_scope(write_ctx):
                frame_token = _REQUEST_VISIBILITY_FRAME.set(
                    _RequestVisibilityFrame(
                        outer_visible_ids=outer,
                        pre_auth_visible_ids=bound,
                        request_context=base_meta,
                        authenticated_bound=initial_authed,
                        authenticated_visible_ids=bound if initial_authed else None,
                        outer_visibility_extras=outer_extras,
                        pre_auth_visibility_extras=bound_extras,
                        authenticated_visibility_extras=(
                            bound_extras if initial_authed else None),
                    )
                )
                try:
                    yield bound
                finally:
                    _REQUEST_VISIBILITY_FRAME.reset(frame_token)
        finally:
            _CURRENT_TARGET_SCOPE.reset(scope_token)
            _CURRENT_GRAPH_NAMESPACE.reset(ns_token)
            _CURRENT_VISIBILITY_EXTRAS.reset(extras_token)
            _CURRENT_VISIBLE_IDS.reset(vis_token)
    else:
        vis_token = _CURRENT_VISIBLE_IDS.set(outer)
        extras_token = _CURRENT_VISIBILITY_EXTRAS.set(outer_extras)
        ns_token = _CURRENT_GRAPH_NAMESPACE.set(outer_ns)
        scope_token = _CURRENT_TARGET_SCOPE.set(_CURRENT_TARGET_SCOPE.get())
        try:
            with _ep_write_scope(None):
                frame_token = _REQUEST_VISIBILITY_FRAME.set(
                    _RequestVisibilityFrame(
                        outer_visible_ids=outer,
                        pre_auth_visible_ids=outer,
                        request_context=base_meta,
                        authenticated_bound=False,
                        outer_visibility_extras=outer_extras,
                        pre_auth_visibility_extras=outer_extras,
                    )
                )
                try:
                    yield outer
                finally:
                    _REQUEST_VISIBILITY_FRAME.reset(frame_token)
        finally:
            _CURRENT_TARGET_SCOPE.reset(scope_token)
            _CURRENT_GRAPH_NAMESPACE.reset(ns_token)
            _CURRENT_VISIBILITY_EXTRAS.reset(extras_token)
            _CURRENT_VISIBLE_IDS.reset(vis_token)


def _resolve_authenticated_ep_visibility(
    context: Mapping[str, Any],
    *,
    pre_resolved: object = _UNSET,
) -> frozenset[str] | None:
    """Compute post-auth caller visibility without mutating ``_CURRENT_VISIBLE_IDS``.

    Fast-path returns the current ambient scope when no resolver is registered.
    Inside an active :func:`_request_ep_visibility_frame`:
    - Inherits request-level metadata (``surface``, ``path``, ``method``,
      ``headers``, ``state``) captured on the frame whenever omitted from
      *context*.
    - On the first authenticated transition from a pre-auth frame, narrows
      against both the pre-request outer scope and any active explicit inner
      :func:`ep_visibility_scope` ceiling so a fail-closed resolver that saw
      ``org_id=None`` pre-auth can grant the authenticated caller's set (or
      ``None`` for an unfiltered caller) without ever widening an explicit
      outer or inner :func:`ep_visibility_scope`.
    - Once an authenticated scope is bound in the frame (or outside any
      request frame), always intersects with ``current_ep_visibility_scope()``
      so re-binds are strictly monotonic and can never widen an already-bound
      authenticated or route-sensitive scope.
    """
    current = current_ep_visibility_scope()
    if pre_resolved is _UNSET and _VISIBILITY_RESOLVER is None:
        return current
    frame = _REQUEST_VISIBILITY_FRAME.get()
    if pre_resolved is _UNSET:
        effective_context = _merge_request_context(frame, context)
        resolved_frame = resolve_request_visibility(effective_context)
    else:
        resolved_frame = _coerce_visibility_pre_resolved(pre_resolved)
    resolved = None if resolved_frame is None else resolved_frame.visible_ids
    if frame is not None and not frame.authenticated_bound:
        explicit_ceiling = _EXPLICIT_SCOPE_CEILING.get()
        ceiling = _narrow_visibility(frame.outer_visible_ids, explicit_ceiling)
        expected_pre_auth = _narrow_visibility(
            frame.pre_auth_visible_ids, explicit_ceiling
        )
        if current == expected_pre_auth:
            return _narrow_visibility(ceiling, resolved)
        return _narrow_visibility(
            _narrow_visibility(ceiling, current),
            resolved,
        )
    return _narrow_visibility(current, resolved)


def _rebind_authenticated_ep_visibility(
    context: Mapping[str, Any],
    *,
    pre_resolved: object = _UNSET,
) -> frozenset[str] | None:
    """Bind post-auth caller visibility on the active request context.

    Fast-path no-op when neither hook is registered. Inside an active
    :func:`_request_ep_visibility_frame`, preserves/updates request-level
    metadata on the frame, marks the frame authenticated so subsequent re-binds
    can only narrow (never widen), and resets both ContextVars on request exit.
    """
    frame = _REQUEST_VISIBILITY_FRAME.get()
    if _WRITE_HOOK is not None:
        effective = _merge_request_context(frame, context)
        prior = _WRITE_CONTEXT.get()
        # Shared SDK helpers can rebind using just a tenant, including during
        # MCP dispatch and queued capture. Preserve the authenticated actor.
        if (prior and not context.get("path") and not context.get("headers")
                and prior.get("org_id") == context.get("org_id")):
            write_context = {**prior, "graph_id": context.get("graph_id"),
                             "graph_namespace": context.get("graph_namespace")}
        else:
            write_context = _write_context(effective)
        _WRITE_CONTEXT.set(write_context)
    if pre_resolved is _UNSET and _VISIBILITY_RESOLVER is None and _WRITE_HOOK is None:
        return current_ep_visibility_scope()
    current = current_ep_visibility_scope()
    current_extras = _CURRENT_VISIBILITY_EXTRAS.get()
    no_resolver_only_write_hook = (
        pre_resolved is _UNSET and _VISIBILITY_RESOLVER is None
    )
    if no_resolver_only_write_hook:
        resolved_val = None
        resolved_extras = None
        bound = current
        next_extras = current_extras
    else:
        if pre_resolved is _UNSET:
            effective_context = _merge_request_context(frame, context)
            resolved_frame = resolve_request_visibility(effective_context)
        else:
            resolved_frame = _coerce_visibility_pre_resolved(pre_resolved)
        resolved_val = None if resolved_frame is None else resolved_frame.visible_ids
        resolved_extras = _extras_from_frame(resolved_frame)
        bound = _resolve_authenticated_ep_visibility(
            context, pre_resolved=resolved_frame
        )
        if frame is not None and not frame.authenticated_bound:
            if current_extras == frame.pre_auth_visibility_extras:
                base_extras = frame.outer_visibility_extras
            else:
                base_extras = _narrow_extras(
                    frame.outer_visibility_extras, current_extras)
            next_extras = _narrow_extras(base_extras, resolved_extras)
        else:
            next_extras = _narrow_extras(current_extras, resolved_extras)
    _CURRENT_VISIBLE_IDS.set(bound)
    _CURRENT_VISIBILITY_EXTRAS.set(next_extras)
    _ns = context.get("graph_namespace")
    if isinstance(_ns, str) and _ns:
        _CURRENT_GRAPH_NAMESPACE.set(_ns)
    _target = _extract_target_scope(context)
    if _target is not None:
        _CURRENT_TARGET_SCOPE.set(_target)
    if frame is not None:
        updated_meta = {
            **frame.request_context,
            **_extract_request_metadata(context),
        }
        expected_pre_auth = _narrow_visibility(
            frame.pre_auth_visible_ids, _EXPLICIT_SCOPE_CEILING.get()
        )
        if no_resolver_only_write_hook:
            base = (
                frame.authenticated_visible_ids
                if frame.authenticated_bound
                else frame.pre_auth_visible_ids
            )
            next_auth_visible = (
                base
                if frame.authenticated_bound or current == expected_pre_auth
                else _narrow_visibility(base, current)
            )
        else:
            if frame.authenticated_bound:
                prior_auth = frame.authenticated_visible_ids
            elif current != expected_pre_auth:
                prior_auth = _narrow_visibility(frame.outer_visible_ids, current)
            else:
                prior_auth = frame.outer_visible_ids
            next_auth_visible = _narrow_visibility(prior_auth, resolved_val)
        _REQUEST_VISIBILITY_FRAME.set(
            _RequestVisibilityFrame(
                outer_visible_ids=frame.outer_visible_ids,
                pre_auth_visible_ids=frame.pre_auth_visible_ids,
                request_context=updated_meta,
                authenticated_bound=True,
                authenticated_visible_ids=next_auth_visible,
                outer_visibility_extras=frame.outer_visibility_extras,
                pre_auth_visibility_extras=frame.pre_auth_visibility_extras,
                authenticated_visibility_extras=next_extras,
            )
        )
    return bound


@contextmanager
def _switch_graph_ep_visibility(
    context: Mapping[str, Any],
    *,
    pre_resolved: object = _UNSET,
):
    """Rebind caller visibility for an authorized per-call MCP graph switch (#16596).

    Unlike :func:`bind_request_ep_visibility` and
    :func:`_rebind_authenticated_ep_visibility` — which stay strictly monotonic
    against the active authenticated scope on the same graph — an authorized
    graph switch targets a different graph whose visible node IDs are disjoint
    from the pre-switch graph bound by ``OrgResolutionMiddleware``.

    This context manager:
    1. Merges the active request frame's metadata (``surface``, ``path``,
       ``method``, ``headers``, ``state``, ``key_id``) with *context* so the
       new authorized graph identity overrides the old graph while preserving
       request metadata.
    2. Resolves ``resolved = resolve_request_visibility(effective_context)``
       (failing closed to an empty frame on resolver error).
    3. Narrows against the pre-request outer ceiling
       (``frame.outer_visible_ids`` when a request frame is active, or
       ``current_ep_visibility_scope()`` otherwise) — never widening past any
       pre-request outer :func:`ep_visibility_scope`, while not intersecting
       with the pre-switch graph's disjoint ID set.
    4. Directly binds ``_CURRENT_VISIBLE_IDS`` (not via
       :func:`ep_visibility_scope`, which would re-intersect with the old
       graph) and pushes a fresh authenticated child
       :class:`_RequestVisibilityFrame` so any downstream same-graph rebinds
       inside the switched call remain strictly monotonic, then restores both
       ContextVars in ``finally:``.
    """
    if pre_resolved is _UNSET and _VISIBILITY_RESOLVER is None:
        with _ep_write_scope(_merge_request_context(_REQUEST_VISIBILITY_FRAME.get(), context)):
            yield current_ep_visibility_scope()
        return
    frame = _REQUEST_VISIBILITY_FRAME.get()
    if pre_resolved is _UNSET:
        effective_context = _merge_request_context(frame, context)
        resolved_frame = resolve_request_visibility(effective_context)
    else:
        resolved_frame = _coerce_visibility_pre_resolved(pre_resolved)
    resolved = None if resolved_frame is None else resolved_frame.visible_ids
    resolved_extras = _extras_from_frame(resolved_frame)
    if frame is not None:
        ceiling = _narrow_visibility(
            frame.outer_visible_ids, _EXPLICIT_SCOPE_CEILING.get()
        )
        updated_meta = {
            **frame.request_context,
            **_extract_request_metadata(context),
        }
        extras_ceiling = frame.outer_visibility_extras
    else:
        ceiling = current_ep_visibility_scope()
        updated_meta = _extract_request_metadata(context)
        extras_ceiling = _CURRENT_VISIBILITY_EXTRAS.get()
    effective = _narrow_visibility(ceiling, resolved)
    effective_extras = _narrow_extras(extras_ceiling, resolved_extras)
    vis_token = _CURRENT_VISIBLE_IDS.set(effective)
    extras_token = _CURRENT_VISIBILITY_EXTRAS.set(effective_extras)
    _switch_ns = context.get("graph_namespace")
    ns_token = _CURRENT_GRAPH_NAMESPACE.set(
        _switch_ns if isinstance(_switch_ns, str) and _switch_ns
        else _CURRENT_GRAPH_NAMESPACE.get())
    scope_token = _CURRENT_TARGET_SCOPE.set(
        _extract_target_scope(context) or _CURRENT_TARGET_SCOPE.get())
    frame_token = _REQUEST_VISIBILITY_FRAME.set(
        _RequestVisibilityFrame(
            outer_visible_ids=ceiling,
            pre_auth_visible_ids=effective,
            request_context=updated_meta,
            authenticated_bound=True,
            authenticated_visible_ids=effective,
            outer_visibility_extras=extras_ceiling,
            pre_auth_visibility_extras=effective_extras,
            authenticated_visibility_extras=effective_extras,
        )
    )
    try:
        with _ep_write_scope(_merge_request_context(frame, context)):
            yield effective
    finally:
        _REQUEST_VISIBILITY_FRAME.reset(frame_token)
        _CURRENT_TARGET_SCOPE.reset(scope_token)
        _CURRENT_GRAPH_NAMESPACE.reset(ns_token)
        _CURRENT_VISIBILITY_EXTRAS.reset(extras_token)
        _CURRENT_VISIBLE_IDS.reset(vis_token)


def internal_ep_props_to_strip(
    visible_ids: Collection[str] | None = None,
) -> frozenset[str]:
    """Properties to strip from non-admin raw read/export payloads.

    Pressure accumulators are never exposed. The conflict/posterior operands are
    also stripped whenever a caller-visibility scope is active.
    """
    if resolve_visible_ids(visible_ids) is not None:
        return (
            INTERNAL_EP_PRESSURE_PROPS
            | INTERNAL_EP_VISIBILITY_PROPS
            | INTERNAL_SUPERSESSION_VISIBILITY_PROPS
            | INTERNAL_DRIFT_VISIBILITY_PROPS
        )
    return INTERNAL_EP_PRESSURE_PROPS


def strip_internal_ep_props(
    row: dict,
    *,
    visible_ids: Collection[str] | None = None,
    entity_fields: bool = True,
) -> dict:
    """Strip internal EP properties, denied raw text, and private entity fields.

    Entity identity fields (aliases, externalIds, merge receipts) are also
    filtered through their source-visibility provenance (#17495): under an
    active caller scope, entries contributed by hidden sources are withheld and
    entries with absent provenance fail closed. Internal accessors that feed a
    caller-facing boundary pass ``entity_fields=False`` so provenance survives
    to the one outer filter (filtering twice would see already-stripped
    provenance and fail every alias closed).
    """
    if not isinstance(row, dict):
        return row
    drop = internal_ep_props_to_strip(visible_ids)
    out = row if not any(k in row for k in drop) else {
        k: v for k, v in row.items() if k not in drop
    }
    out = strip_raw_source_fields(out)
    if not entity_fields:
        return out
    from .entity_visibility import filter_scoped_entity_payload
    return filter_scoped_entity_payload(out, visible_ids=visible_ids)


def strip_internal_ep_pressure_props(
    row: dict,
    *,
    visible_ids: Collection[str] | None = None,
) -> dict:
    """Compatibility alias for :func:`strip_internal_ep_props`."""
    return strip_internal_ep_props(row, visible_ids=visible_ids)


@contextmanager
def ep_visibility_scope(
    visible_ids: Collection[str] | VisibilityFrame | None,
):
    """Bind caller-visible node IDs (and optional structured policy) for reads.

    Strictly monotonic: nested scopes intersect any active outer scope and can
    never widen or clear it (passing ``None`` inside an active outer scope
    preserves the outer scope). A :class:`VisibilityFrame` also binds its
    space pre-filter, raw-source altitude and action gates, narrowed against the
    outer frame.
    """
    outer = _CURRENT_VISIBLE_IDS.get()
    outer_explicit = _EXPLICIT_SCOPE_CEILING.get()
    outer_extras = _CURRENT_VISIBILITY_EXTRAS.get()
    if isinstance(visible_ids, VisibilityFrame):
        try:
            normalized = _visibility_frame_from_resolved(visible_ids)
        except _InvalidVisibilityValue:
            normalized = _fail_closed_visibility()
        bound = normalized.visible_ids if normalized is not None else None
        resolved_extras = _extras_from_frame(normalized)
        effective_extras = _narrow_extras(outer_extras, resolved_extras)
    else:
        bound = None if visible_ids is None else frozenset(visible_ids)
        effective_extras = outer_extras
    effective = _narrow_visibility(outer, bound)
    effective_explicit = _narrow_visibility(outer_explicit, bound)
    token = _CURRENT_VISIBLE_IDS.set(effective)
    explicit_token = _EXPLICIT_SCOPE_CEILING.set(effective_explicit)
    extras_token = _CURRENT_VISIBILITY_EXTRAS.set(effective_extras)
    try:
        yield
    finally:
        _CURRENT_VISIBILITY_EXTRAS.reset(extras_token)
        _EXPLICIT_SCOPE_CEILING.reset(explicit_token)
        _CURRENT_VISIBLE_IDS.reset(token)
        frame = _REQUEST_VISIBILITY_FRAME.get()
        if frame is not None and frame.authenticated_bound:
            _CURRENT_VISIBLE_IDS.set(
                _narrow_visibility(
                    frame.authenticated_visible_ids,
                    _EXPLICIT_SCOPE_CEILING.get(),
                )
            )


_INTERNAL_ENTITY_READ: ContextVar[bool] = ContextVar(
    "tortoise_ep_internal_entity_read",
    default=False,
)


_INTERNAL_ENTITY_WRITE: ContextVar[bool] = ContextVar(
    "tortoise_ep_internal_entity_write",
    default=False,
)


@contextmanager
def internal_entity_write_scope():
    """Allow internal graph maintenance to update hidden entities (#17495).

    Merge/reversal maintenance must preserve referential invariants on nodes
    outside the caller's visibility scope; public write doors still gate on
    ``resolve_visible_ids`` unless they are inside this internal scope.
    """
    token = _INTERNAL_ENTITY_WRITE.set(True)
    try:
        yield
    finally:
        _INTERNAL_ENTITY_WRITE.reset(token)


def is_internal_entity_write() -> bool:
    return _INTERNAL_ENTITY_WRITE.get()


@contextmanager
def internal_entity_read_scope():
    """Mark a cache-only entity read as internal graph maintenance (#16685).

    Internal readers (`derived_invalidation`, `goal_judgement`) must see the
    cache's true state while a caller-visibility scope is active: a hidden
    node is not a deleted one, and a sweep that maps hidden to absent retires
    live derived state. Caller-facing reads never enter this scope, so the
    visibility gate still applies on the public door.
    """
    token = _INTERNAL_ENTITY_READ.set(True)
    try:
        yield
    finally:
        _INTERNAL_ENTITY_READ.reset(token)


def is_internal_entity_read() -> bool:
    return _INTERNAL_ENTITY_READ.get()


def resolve_visible_ids(
    visible_ids: Collection[str] | None = None,
) -> frozenset[str] | None:
    """Resolve explicit *visible_ids* or inherit the ambient visibility scope.

    Returns ``None`` when no visibility filter is active (unfiltered caller).
    An empty collection returns an empty ``frozenset()`` (active filter hiding
    all nodes — never conflated with ``None``).
    """
    if visible_ids is not None:
        return (
            visible_ids
            if isinstance(visible_ids, frozenset)
            else frozenset(visible_ids)
        )
    return _CURRENT_VISIBLE_IDS.get()


def is_id_visible(
    node_id: str | None,
    visible_ids: frozenset[str] | None,
) -> bool:
    """Return True when *node_id* is visible under *visible_ids* (None = all)."""
    if visible_ids is None:
        return True
    return bool(node_id) and node_id in visible_ids


def _graph_ro_query(graph, cypher: str, params: dict) -> list:
    """Run a read-only Cypher query via ``ro_query``.

    A graph handle that cannot run the read is a failure the security predicate
    must treat as uncertain — callers fail closed rather than reading an error
    as "no hidden evidence" (#16596 F5).
    """
    fn = getattr(graph, "ro_query", None)
    if fn is None:
        raise RuntimeError(
            "ep_visibility: graph exposes no ro_query; caller-visibility "
            "evidence cannot be verified (fail-closed)"
        )
    res = fn(cypher, params=params)
    return list(getattr(res, "result_set", None) or [])


def _for_label(template: str, label: str) -> str:
    return template.replace("{label}", label)


_PIN_ARMS: frozenset[tuple[str, str]] = frozenset({
    ("Point", "id"),
    ("Point", "url"),
    ("Point", "eventId"),
    ("Object", "id"),
    ("Object", "url"),
    ("Object", "eventId"),
    ("Subject", "id"),
    ("Subject", "url"),
    ("Subject", "eventId"),
    ("Event", "id"),
    ("Event", "eventId"),
    ("Event", "url"),
    ("Source", "id"),
    ("Source", "url"),
})


_MAX_FALKOR_GID: int = (1 << 63) - 1


def _is_valid_gid(gid: object) -> bool:
    return isinstance(gid, int) and not isinstance(gid, bool) and 0 <= gid <= _MAX_FALKOR_GID


def _normalize_pin(
    cid: str,
    pin: object,
) -> tuple[tuple[str, str], int, str] | None:
    """Normalize a 2-tuple ``((label, prop), gid)`` or 3-tuple
    ``((label, prop), gid, lookup)`` pin into ``((label, prop), gid, lookup)``."""
    if not isinstance(pin, tuple) or len(pin) not in (2, 3):
        return None
    arm, gid = pin[0], pin[1]
    if (
        not isinstance(arm, tuple)
        or len(arm) != 2
        or not isinstance(arm[0], str)
        or not isinstance(arm[1], str)
        or arm not in _PIN_ARMS
        or not _is_valid_gid(gid)
    ):
        return None
    lookup = cid if len(pin) == 2 else pin[2]
    if not isinstance(lookup, str) or not lookup:
        return None
    return (arm, gid, lookup)


def _for_pin(template: str, label: str, prop: str) -> str:
    """Instantiate an incident-edge template for one pinned ``(label, prop)`` bucket."""
    header = "MATCH (n:{label}) WHERE n.id IN $ids WITH n "
    if not template.startswith(header):
        raise ValueError(f"Unexpected ep_visibility template header: {template[:80]!r}")
    body = template[len(header):]
    body = body.replace("WITH n, op, r ", "WITH nid, n, op, r ")
    body = body.replace("WITH n, op, ri ", "WITH nid, n, op, ri ")
    body = body.replace("RETURN n.id,", "RETURN nid,", 1)
    return (
        "UNWIND $pairs AS pair "
        f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
        "WHERE id(n) = pair.gid "
        "AND NOT n:GraphEvent "
        f"AND {epistemic_disjunction('n')} "
        "AND (pair.pid = pair.lookup OR CASE "
        "  WHEN coalesce(n.id, '') <> '' THEN n.id "
        "  WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
        "  ELSE n.url END = pair.pid) "
        "WITH pair.pid AS nid, n "
        f"{body}"
    )


# ── Bounded incident-edge inspection queries (all use #6976 `WITH n` barrier) ─

_DIRECT_IN_INCIDENT_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (peer)-[r:IMPL|NAND|coherence]->(n) "
    f"WHERE id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "  AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "  AND peer.op_type IS NULL "
    f"  AND {_exclude_status_clause('peer')} "
    f"RETURN n.id, {epistemic_identity('peer')}, r.direction"
)

_DIRECT_OUT_BACKPROP_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r:IMPL|NAND|coherence]->(peer) "
    f"WHERE id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "  AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "  AND peer.op_type IS NULL "
    f"  AND {_exclude_status_clause('peer')} "
    f"RETURN n.id, {epistemic_identity('peer')}, r.direction"
)

_OP_INCIDENT_PEERS_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (op:Point)-[r:IMPL|NAND|coherence]->(n) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    f"  AND {_exclude_status_clause('op')} "
    # #16596 P3: resolve peers through BOTH `:INPUT` mirrors AND EP's own
    # `(op)-[:IMPL|NAND|coherence]->(peer)` outgoing edges so legacy/raw-written
    # operators without `:INPUT` mirrors cannot hide an invisible peer; when
    # neither matches (sourceless operator), fall back to `op.id` (fail-closed).
    "OPTIONAL MATCH (src)-[:INPUT]->(op) "
    f"  WHERE id(src) <> id(n) AND {epistemic_disjunction('src')} "
    f"    AND {_exclude_status_clause('src')} "
    "OPTIONAL MATCH (op)-[:IMPL|NAND|coherence]->(peer) "
    f"  WHERE id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    f"    AND {_exclude_status_clause('peer')} "
    f"RETURN n.id, {epistemic_identity('src')}, {epistemic_identity('peer')}, "
    f"  {epistemic_identity('op')}, r.idx, op.direction"
)

_OP_MITIGATION_MODIFIERS_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (op:Point)-[r:IMPL|NAND|coherence]->(n) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    f"  AND {_exclude_status_clause('op')} "
    "WITH n, op, r "
    "MATCH (op)-[:mitigated_by]->(m:Point) "
    f"WHERE {_live_only('m.status')} "
    "RETURN n.id, m.id, r.idx, op.direction"
)

_TRADEOFF_INPUT_MITIGATION_MODIFIERS_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[ri:INPUT]->(op:Point) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    f"  AND {_exclude_status_clause('op')} "
    "WITH n, op, ri "
    "MATCH (op)-[:mitigated_by]->(m:Point) "
    f"WHERE {_live_only('m.status')} "
    "RETURN n.id, m.id, ri.idx, op.direction"
)


def _op_slot_receives_flow(
    r_idx: int | None,
    direction: str | None,
    *,
    default_slot: str = "any",
) -> bool:
    """Return True iff EP delivers a message into slot *r_idx* under *direction*.

    Normalizes *direction* through :func:`tortoise.live.direction_flows`:
    - ``"-"`` (``fwd=False, bwd=False``): False for every slot.
    - ``r_idx == 0`` (source slot): receives iff ``bwd`` is True.
    - ``r_idx > 0`` (target slot): receives iff ``fwd`` is True.
    - ``r_idx is None``: uses *default_slot* (``"source"`` requires ``bwd``,
      ``"target"`` requires ``fwd``, ``"any"`` requires ``fwd or bwd``).
    """
    fwd, bwd = direction_flows(direction)
    if not (fwd or bwd):
        return False
    if r_idx is not None:
        idx = int(r_idx)
        if idx == 0:
            return bwd
        if idx > 0:
            return fwd
    if default_slot == "source":
        return bwd
    if default_slot == "target":
        return fwd
    return True


def claims_with_hidden_incident_edges(
    graph,
    claim_ids: list[str],
    visible_ids: frozenset[str] | None,
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
    node_pins: dict[str, tuple] | None = None,
) -> set[str]:
    """Return the subset of *claim_ids* with >= 1 hidden live EP incident edge
    or hidden live ``mitigated_by`` relevance modifier.

    Zero queries when *visible_ids* is ``None`` or *claim_ids* is empty.
    """
    if visible_ids is None or not claim_ids or graph is None:
        return set()
    ids = list(dict.fromkeys(cid for cid in claim_ids if cid))
    if not ids:
        return set()

    # #16596 F2: a target claim that is itself outside *visible_ids* is
    # hidden by definition — never serve its distribution just because its
    # incident peers happen to be visible (or it has no incident edges).
    hidden: set[str] = {
        cid for cid in ids if not is_id_visible(cid, visible_ids)
    }

    pinned_buckets: dict[tuple[str, str], list[dict[str, object]]] = {}
    unpinned_ids: list[str] = []
    if node_pins:
        for cid in ids:
            if cid not in node_pins:
                unpinned_ids.append(cid)
                continue
            norm = _normalize_pin(cid, node_pins[cid])
            if norm is not None:
                arm, gid, lookup = norm
                pinned_buckets.setdefault(arm, []).append(
                    {"pid": cid, "lookup": lookup, "gid": gid}
                )
            else:
                # An explicitly supplied invalid pin fails closed instead of
                # falling back to an unpinned lookup a collider could answer.
                hidden.add(cid)
    else:
        unpinned_ids = ids

    for (label, prop), pairs in pinned_buckets.items():
        try:
            _prows = _graph_ro_query(
                graph,
                "UNWIND $pairs AS pair "
                f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
                "WHERE id(n) = pair.gid AND NOT n:GraphEvent "
                "AND (pair.pid = pair.lookup OR CASE "
                "  WHEN coalesce(n.id, '') <> '' THEN n.id "
                "  WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                "  ELSE n.url END = pair.pid) "
                "RETURN pair.pid, CASE WHEN coalesce(n.id, '') <> '' THEN n.id "
                "WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                "ELSE n.url END AS canon_id",
                {"pairs": pairs},
            )
        except Exception as e:
            logger.debug("ep_visibility pin probe failed (%s.%s): %s", label, prop, e)
            hidden.update(str(p["pid"]) for p in pairs)
            continue
        matched: set[str] = set()
        for row in _prows:
            if not row or not row[0]:
                continue
            pid_val = str(row[0])
            canon_val = str(row[1]) if len(row) > 1 and row[1] else pid_val
            if is_id_visible(canon_val, visible_ids):
                matched.add(pid_val)
        for p in pairs:
            if str(p["pid"]) not in matched:
                hidden.add(str(p["pid"]))

    def _run_checks(
        tag: str,
        inst_fn,
        q_params: dict,
        fail_ids: set[str],
    ) -> None:
        # 1. Direct 1-hop incoming (requires fwd flow) and back-propagating
        #    outgoing edges (requires bwd flow), normalized via direction_flows.
        for tmpl, require_bwd in (
            (_DIRECT_IN_INCIDENT_CYPHER, False),
            (_DIRECT_OUT_BACKPROP_CYPHER, True),
        ):
            try:
                rows = _graph_ro_query(graph, inst_fn(tmpl), q_params)
            except Exception as e:
                logger.debug("ep_visibility direct check failed (%s): %s", tag, e)
                # Fail closed: an unreadable propagation probe cannot prove
                # "no hidden edges" (#16596 F5).
                hidden.update(fail_ids)
                continue
            for row in rows:
                if len(row) < 2 or not row[0]:
                    continue
                direction = row[2] if len(row) >= 3 else None
                fwd, bwd = direction_flows(direction)
                if not (bwd if require_bwd else fwd):
                    continue
                if not is_id_visible(row[1], visible_ids):
                    hidden.add(row[0])

        # 2. 2-hop operator-mediated peers (both `:INPUT` and EP-read outgoing
        #    edges, plus sourceless operators failing closed on op_id).
        try:
            rows = _graph_ro_query(
                graph, inst_fn(_OP_INCIDENT_PEERS_CYPHER), q_params,
            )
        except Exception as e:
            logger.debug("ep_visibility op check failed (%s): %s", tag, e)
            hidden.update(fail_ids)
            rows = []
        for row in rows:
            if len(row) < 4 or not row[0]:
                continue
            pid, src_id, peer_id, op_id = row[0], row[1], row[2], row[3]
            r_idx = row[4] if len(row) >= 5 else None
            direction = row[5] if len(row) >= 6 else None
            if not _op_slot_receives_flow(r_idx, direction):
                continue
            resolved_any = False
            for candidate_id in (src_id, peer_id):
                if candidate_id is not None:
                    resolved_any = True
                    if not is_id_visible(candidate_id, visible_ids):
                        hidden.add(pid)
            if not resolved_any and not is_id_visible(op_id, visible_ids):
                hidden.add(pid)

        # 3. P14 live relevance modifiers (`mitigated_by`) on incident operators
        #    (including bidirectional tradeoff operators connected via `:INPUT`).
        for mit_tmpl, default_slot in (
            (_OP_MITIGATION_MODIFIERS_CYPHER, "any"),
            (_TRADEOFF_INPUT_MITIGATION_MODIFIERS_CYPHER, "source"),
        ):
            try:
                rows = _graph_ro_query(
                    graph, inst_fn(mit_tmpl), q_params,
                )
            except Exception as e:
                logger.debug("ep_visibility mitigation check failed (%s): %s", tag, e)
                hidden.update(fail_ids)
                rows = []
            for row in rows:
                if len(row) < 2 or not row[0]:
                    continue
                r_idx = row[2] if len(row) >= 3 else None
                direction = row[3] if len(row) >= 4 else None
                if not _op_slot_receives_flow(
                    r_idx, direction, default_slot=default_slot,
                ):
                    continue
                if not is_id_visible(row[1], visible_ids):
                    hidden.add(row[0])

    for (plabel, pprop), pairs in pinned_buckets.items():
        _run_checks(
            f"{plabel}.{pprop}",
            lambda t, lbl=plabel, pr=pprop: _for_pin(t, lbl, pr),
            {"pairs": pairs},
            {str(p["pid"]) for p in pairs},
        )

    if unpinned_ids:
        params = {"ids": unpinned_ids}
        fail_set = set(unpinned_ids)
        for label in labels:
            _run_checks(
                label,
                lambda t, lbl=label: _for_label(t, lbl),
                params,
                fail_set,
            )

    return hidden


_VISIBLE_NAND_DIRECT_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    # #16596 F3: DIRECTED into n — filtered by `direction_flows(r.direction)`
    # (fwd flow) in Python so forward-only/bidirectional attacks count while
    # backward-only (`<-`) and neutral (`-`) do not.
    "MATCH (c)-[r:NAND]->(n) "
    f"WHERE id(c) <> id(n) AND {epistemic_disjunction('c')} "
    "  AND (c.is_operator = false OR c.is_operator IS NULL) "
    "  AND c.op_type IS NULL "
    f"  AND {_exclude_status_clause('c')} "
    f"RETURN n.id, {epistemic_identity('c')}, r.direction"
)

_VISIBLE_NAND_DIRECT_BACKPROP_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    # Outgoing direct NANDs whose `direction_flows(r.direction)` has bwd=True
    # (`<-`, `<->`, `bidirectional`, or absent): EP attacks the edge's source `n`.
    "MATCH (n)-[r:NAND]->(c) "
    f"WHERE id(c) <> id(n) AND {epistemic_disjunction('c')} "
    "  AND (c.is_operator = false OR c.is_operator IS NULL) "
    "  AND c.op_type IS NULL "
    f"  AND {_exclude_status_clause('c')} "
    f"RETURN n.id, {epistemic_identity('c')}, r.direction"
)

_VISIBLE_NAND_OP_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (op:Point)-[r:NAND]->(n) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    f"  AND {_exclude_status_clause('op')} "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(op) "
    f"  WHERE id(src) <> id(n) AND {epistemic_disjunction('src')} "
    f"    AND {_exclude_status_clause('src')} "
    "OPTIONAL MATCH (op)-[rp:NAND]->(peer) "
    f"  WHERE id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    f"    AND {_exclude_status_clause('peer')} "
    "RETURN n.id, id(r), r.idx, op.direction, "
    f"  {epistemic_identity('src')}, ri.idx, "
    f"  {epistemic_identity('peer')}, rp.idx, "
    f"  {epistemic_identity('op')}"
)


def _nand_op_counterargument_peers(
    r_idx: int | None,
    direction: str | None,
    peers: list[tuple[str, int | None]],
    op_id: str | None,
) -> tuple[list[str | None], bool]:
    """Select effective counterargument peer IDs for an operator NAND edge.

    Normalizes *direction* via :func:`tortoise.live.direction_flows` so legacy
    and canonical tokens (``"unidirectional"``/``"->"``, ``"<-"``,
    ``"bidirectional"``/``"<->"``, ``"-"``, absent) match EP's exact flow
    semantics:

    - ``"-"`` (``fwd=False, bwd=False``): never incoming.
    - ``r_idx == 0`` (source slot): incoming iff ``bwd`` is True; peers are
      target slots (``pidx > 0`` or unindexed ``None``). For forward-only
      (``"unidirectional"``, ``"->"``), ``r_idx == 0`` is strictly outgoing.
    - ``r_idx > 0`` (target slot): incoming iff ``fwd`` is True; gated strictly
      on source slots (``pidx == 0`` or unindexed ``None``) so a visible sibling
      target sharing a multi-target NAND operator never masks a hidden
      counterargument at ``idx == 0`` (#16596 F3). For backward-only (``"<-"``),
      target slots are strictly outgoing.
    """
    fwd, bwd = direction_flows(direction)
    if not (fwd or bwd):
        return [], False
    slot = int(r_idx) if r_idx is not None else None
    if slot == 0:
        if not bwd:
            return [], False
        if not peers:
            return [op_id], True
        targets = [eid for eid, pidx in peers if pidx is None or pidx > 0]
        return targets, True
    if slot is not None and slot > 0:
        if not fwd:
            return [], False
        if not peers:
            return [op_id], True
        sources = [eid for eid, pidx in peers if pidx == 0 or pidx is None]
        return sources, True
    if not peers:
        return [op_id], True
    sources = [eid for eid, pidx in peers if pidx == 0]
    if sources:
        return sources, True
    return [eid for eid, _ in peers], True


def claims_with_visible_nands(
    graph,
    claim_ids: list[str],
    visible_ids: frozenset[str] | None,
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
) -> set[str]:
    """Return the subset of *claim_ids* with >= 1 caller-visible live NAND peer
    (direct 1-hop or 2-hop operator-mediated)."""
    if not claim_ids or graph is None:
        return set()
    ids = list(dict.fromkeys(cid for cid in claim_ids if cid))
    if not ids:
        return set()

    visible_nands: set[str] = set()
    params = {"ids": ids}

    for label in labels:
        for tmpl, require_bwd in (
            (_VISIBLE_NAND_DIRECT_CYPHER, False),
            (_VISIBLE_NAND_DIRECT_BACKPROP_CYPHER, True),
        ):
            try:
                rows = _graph_ro_query(
                    graph, _for_label(tmpl, label), params,
                )
            except Exception as e:
                logger.debug("ep_visibility direct nand check failed (%s): %s", label, e)
                rows = []
            for row in rows:
                if len(row) < 2 or not row[0]:
                    continue
                direction = row[2] if len(row) >= 3 else None
                fwd, bwd = direction_flows(direction)
                if not (bwd if require_bwd else fwd):
                    continue
                if is_id_visible(row[0], visible_ids) and is_id_visible(
                    row[1], visible_ids
                ):
                    visible_nands.add(row[0])

        try:
            rows = _graph_ro_query(
                graph, _for_label(_VISIBLE_NAND_OP_CYPHER, label), params,
            )
        except Exception as e:
            logger.debug("ep_visibility op nand check failed (%s): %s", label, e)
            rows = []
        # Group by (pid, edge_id) so we resolve the exact counterargument slot
        # per operator edge rather than checking `any()` across sibling targets.
        by_op_edge: dict[
            tuple[str, object],
            tuple[int | None, str | None, str | None, list[tuple[str, int | None]]],
        ] = {}
        for row in rows:
            if len(row) < 9 or not row[0]:
                continue
            pid = row[0]
            if not is_id_visible(pid, visible_ids):
                continue
            edge_id = row[1]
            r_idx = int(row[2]) if row[2] is not None else None
            direction = row[3]
            src_id = row[4]
            ri_idx = int(row[5]) if row[5] is not None else None
            peer_id = row[6]
            rp_idx = int(row[7]) if row[7] is not None else None
            op_id = row[8]
            key = (pid, edge_id)
            if key not in by_op_edge:
                by_op_edge[key] = (r_idx, direction, op_id, [])
            peers = by_op_edge[key][3]
            if src_id is not None:
                peers.append((src_id, ri_idx))
            if peer_id is not None:
                peers.append((peer_id, rp_idx))
        for (pid, _edge_id), (r_idx, direction, op_id, peers) in by_op_edge.items():
            eff_peers, is_incoming = _nand_op_counterargument_peers(
                r_idx, direction, peers, op_id,
            )
            if is_incoming and any(
                is_id_visible(eid, visible_ids) for eid in eff_peers
            ):
                visible_nands.add(pid)

    return visible_nands


_POINT_IMPL_EDGES_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (c)-[r:IMPL]->(n) "
    "WHERE id(c) <> id(n) "
    f"  AND {epistemic_disjunction('c')} "
    "  AND NOT (coalesce(r.idx, -1) = 0 "
    "           AND (c.is_operator = true OR c.op_type IS NOT NULL)) "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(c) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    "    AND coalesce(ri.idx, 0) = 0 "
    f"    AND id(src) <> id(n) AND {epistemic_disjunction('src')} "
    "OPTIONAL MATCH (c)-[rp:IMPL]->(peer) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    "    AND coalesce(rp.idx, 0) = 0 "
    f"    AND id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "RETURN n.id, id(r), "
    "  (c.is_operator = true OR c.op_type IS NOT NULL), "
    f"  {epistemic_identity('src')}, {epistemic_identity('peer')}, "
    f"  {epistemic_identity('c')}, "
    "  CASE WHEN (c.is_operator = true OR c.op_type IS NOT NULL) "
    "       THEN c.direction ELSE r.direction END"
)

_POINT_NAND_EDGES_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (c)-[r:NAND]->(n) "
    "WHERE id(c) <> id(n) "
    f"  AND {epistemic_disjunction('c')} "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(c) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    f"    AND id(src) <> id(n) AND {epistemic_disjunction('src')} "
    "OPTIONAL MATCH (c)-[rp:NAND]->(peer) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    f"    AND id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "RETURN n.id, id(r), "
    "  (c.is_operator = true OR c.op_type IS NOT NULL), "
    "  r.idx, "
    "  CASE WHEN (c.is_operator = true OR c.op_type IS NOT NULL) "
    "       THEN c.direction ELSE r.direction END, "
    f"  {epistemic_identity('src')}, ri.idx, "
    f"  {epistemic_identity('peer')}, rp.idx, "
    f"  {epistemic_identity('c')}"
)

_POINT_NAND_OUT_DIRECT_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r:NAND]->(c) "
    "WHERE id(c) <> id(n) "
    f"  AND {epistemic_disjunction('c')} "
    "  AND (c.is_operator = false OR c.is_operator IS NULL) "
    "  AND c.op_type IS NULL "
    f"RETURN n.id, id(r), r.direction, {epistemic_identity('c')}"
)


def visible_point_evidence_counts(
    graph,
    point_ids: list[str],
    visible_ids: frozenset[str],
    *,
    labels: tuple[str, ...] = ("Point",),
) -> tuple[dict[str, int], dict[str, int], set[str]]:
    """Compute caller-visible ``(impl_counts, nand_counts, hidden_claim_ids)``
    for a batch of epistemic node IDs (default ``("Point",)``).

    Recognizes BOTH direct 1-hop ``(src)-[:IMPL|NAND]->(n)`` edges (including
    backward-flowing ``direction="<-"``/bidirectional outgoing direct NANDs)
    AND 2-hop operator-mediated
    ``(src)-[:INPUT]->(op {is_operator:true})-[:IMPL|NAND]->(n)`` sources. Any
    edge whose effective source is excluded from *visible_ids* is dropped from
    counts and marks *n* in *hidden_claim_ids* (alongside any hidden
    back-propagating direct edges, coherence peers, or live ``mitigated_by``
    relevance modifiers).
    """
    impl_counts: dict[str, int] = {pid: 0 for pid in point_ids}
    nand_counts: dict[str, int] = {pid: 0 for pid in point_ids}
    hidden: set[str] = {
        pid for pid in point_ids if not is_id_visible(pid, visible_ids)
    }
    if not point_ids or graph is None:
        return impl_counts, nand_counts, hidden

    ids = list(dict.fromkeys(pid for pid in point_ids if pid))
    params = {"ids": ids}

    def _fold_impl() -> None:
        # Group by (n.id, edge_id) so a multi-peer operator edge (or a
        # multi-labelled node swept across >1 label) counts at most once when
        # >=1 source is visible, while marking hidden if ANY is hidden.
        by_edge: dict[tuple[str, object], set[str | None]] = {}
        for label in labels:
            try:
                rows = _graph_ro_query(
                    graph, _for_label(_POINT_IMPL_EDGES_CYPHER, label), params,
                )
            except Exception as e:
                logger.debug("ep_visibility impl evidence count failed (%s): %s", label, e)
                # Fail closed: an unreadable evidence count cannot prove the claim
                # has no hidden incident edges, so its variance must be suppressed
                # (#16596 F5).
                for _cid in ids:
                    hidden.add(_cid)
                return
            for row in rows:
                if len(row) < 6 or not row[0]:
                    continue
                pid, edge_id, is_op, src_id, peer_id, c_id = (
                    row[0], row[1], bool(row[2]), row[3], row[4], row[5],
                )
                direction = row[6] if len(row) >= 7 else None
                fwd, _bwd = direction_flows(direction)
                if not fwd:
                    continue
                eff_set = by_edge.setdefault((pid, edge_id), set())
                if is_op:
                    resolved = [x for x in (src_id, peer_id) if x is not None]
                    if resolved:
                        for eid in resolved:
                            eff_set.add(eid)
                    else:
                        eff_set.add(c_id)
                else:
                    eff_set.add(c_id)
        for (pid, _edge_id), eff_ids in by_edge.items():
            any_visible = False
            for eff_id in eff_ids:
                if is_id_visible(eff_id, visible_ids):
                    any_visible = True
                else:
                    hidden.add(pid)
            if any_visible and pid in impl_counts:
                impl_counts[pid] += 1

    def _fold_nand() -> None:
        # Incoming edges store `(is_op, r_idx, direction, c_id, peers_set)`
        # under `("in", edge_id)`; outgoing direct back-propagating NANDs store
        # `c_id` under `("out", edge_id)` when `direction_flows` has `bwd=True`.
        by_edge: dict[
            tuple[str, object],
            tuple[bool, int | None, str | None, str | None, set[tuple[str, int | None]]],
        ] = {}
        out_direct: dict[tuple[str, object], str | None] = {}
        for label in labels:
            try:
                rows = _graph_ro_query(
                    graph, _for_label(_POINT_NAND_EDGES_CYPHER, label), params,
                )
                out_rows = _graph_ro_query(
                    graph, _for_label(_POINT_NAND_OUT_DIRECT_CYPHER, label), params,
                )
            except Exception as e:
                logger.debug("ep_visibility nand evidence count failed (%s): %s", label, e)
                for _cid in ids:
                    hidden.add(_cid)
                return
            for row in rows:
                if len(row) < 10 or not row[0]:
                    continue
                pid = row[0]
                edge_id = row[1]
                is_op = bool(row[2])
                r_idx = int(row[3]) if row[3] is not None else None
                direction = row[4]
                src_id = row[5]
                ri_idx = int(row[6]) if row[6] is not None else None
                peer_id = row[7]
                rp_idx = int(row[8]) if row[8] is not None else None
                c_id = row[9]
                key = (pid, ("in", edge_id))
                if key not in by_edge:
                    by_edge[key] = (is_op, r_idx, direction, c_id, set())
                if is_op:
                    peers = by_edge[key][4]
                    if src_id is not None:
                        peers.add((src_id, ri_idx))
                    if peer_id is not None:
                        peers.add((peer_id, rp_idx))
            for row in out_rows:
                if len(row) < 4 or not row[0]:
                    continue
                pid, edge_id, direction, c_id = row[0], row[1], row[2], row[3]
                _fwd, bwd = direction_flows(direction)
                if not bwd:
                    continue
                out_direct[(pid, ("out", edge_id))] = c_id

        for (pid, _edge_id), (is_op, r_idx, direction, c_id, peers_set) in by_edge.items():
            if is_op:
                peers = list(peers_set)
                eff_ids, is_incoming = _nand_op_counterargument_peers(
                    r_idx, direction, peers, c_id,
                )
                if not is_incoming:
                    continue
                # Any hidden peer on an incoming operator marks `pid` hidden so
                # raw variance/alpha/beta stay suppressed.
                for peer_eid, _ in peers:
                    if not is_id_visible(peer_eid, visible_ids):
                        hidden.add(pid)
            else:
                fwd, _bwd = direction_flows(direction)
                if not fwd:
                    continue
                eff_ids = [c_id]
            any_visible = False
            for eff_id in eff_ids:
                if is_id_visible(eff_id, visible_ids):
                    any_visible = True
                else:
                    hidden.add(pid)
            if any_visible and pid in nand_counts:
                nand_counts[pid] += 1

        for (pid, _edge_id), c_id in out_direct.items():
            if is_id_visible(c_id, visible_ids):
                if pid in nand_counts:
                    nand_counts[pid] += 1
            else:
                hidden.add(pid)

    _fold_impl()
    _fold_nand()
    hidden |= claims_with_hidden_incident_edges(
        graph, ids, visible_ids, labels=labels,
    )
    return impl_counts, nand_counts, hidden


# ── Ranker visibility-filtered degree & outgoing-load helpers (#16596 P2) ────

_DIRECT_INCIDENT_EP_EDGES_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r:IMPL|NAND]-(peer) "
    "WHERE (peer.is_operator = false OR peer.is_operator IS NULL) "
    "  AND peer.op_type IS NULL "
    f"RETURN n.id, id(r), {epistemic_identity('peer')}"
)

_OP_INCIDENT_EP_EDGES_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r:IMPL|NAND]-(op:Point) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(op) "
    f"  WHERE id(src) <> id(n) AND {epistemic_disjunction('src')} "
    "OPTIONAL MATCH (op)-[rp:IMPL|NAND]->(peer) "
    f"  WHERE id(peer) <> id(n) AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "RETURN n.id, id(r), (op.is_operator = true), r.idx, "
    f"  {epistemic_identity('src')}, ri.idx, "
    f"  {epistemic_identity('peer')}, rp.idx, "
    f"  {epistemic_identity('op')}"
)

_STATE_ABOUT_EDGES_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[a:aboutSubject|aboutObject|aboutAction|aboutEvent|aboutPoint|aboutDocument]->(t) "
    f"RETURN n.id, id(a), {epistemic_identity('t')}, t.url"
)

_OUTGOING_LOAD_OP_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (op:Point)-[r1:IMPL|NAND]->(n) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    "  AND coalesce(r1.idx, 1) = 0 "
    "OPTIONAL MATCH (tgt)-[ri:INPUT]->(op) "
    "  WHERE id(tgt) <> id(n) AND coalesce(ri.idx, 1) > 0 "
    f"    AND {epistemic_disjunction('tgt')} "
    "OPTIONAL MATCH (op)-[rp:IMPL|NAND]->(peer) "
    "  WHERE id(peer) <> id(n) AND coalesce(rp.idx, 1) > 0 "
    f"    AND {epistemic_disjunction('peer')} "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "RETURN n.id, id(r1), type(r1), "
    f"  {epistemic_identity('tgt')}, {epistemic_identity('peer')}, {epistemic_identity('op')}"
)

_OUTGOING_LOAD_DIRECT_CYPHER = (
    "MATCH (n:{label}) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r2:IMPL|NAND]->(m) "
    "WHERE (m.is_operator IS NULL OR m.is_operator = false) "
    "  AND m.op_type IS NULL "
    f"  AND {epistemic_disjunction('m')} "
    f"RETURN n.id, id(r2), type(r2), {epistemic_identity('m')}"
)


def _is_op_edge_visible(
    r_idx: int | None,
    peers: list[tuple[str, int | None]],
    op_id: str | None,
    visible_ids: frozenset[str],
) -> bool:
    """Return True iff an operator edge is backed by caller-visible peer(s).

    - When ``r_idx > 0`` (target slot), prefer ``idx == 0`` (source slot) peers
      so a hidden source is never masked by a visible sibling target.
    - When ``r_idx == 0`` (source slot), prefer ``idx > 0`` (target slot) peers.
    - When no peers exist (sourceless operator), fall back to ``op_id``
      (fail-closed).
    """
    if not peers:
        return is_id_visible(op_id, visible_ids)
    if r_idx is not None and r_idx > 0:
        sources = [pid for pid, pidx in peers if pidx == 0 or pidx is None]
        return any(is_id_visible(pid, visible_ids) for pid in sources)
    elif r_idx == 0:
        targets = [pid for pid, pidx in peers if pidx is None or pidx > 0]
        return any(is_id_visible(pid, visible_ids) for pid in targets)
    return any(is_id_visible(pid, visible_ids) for pid, _ in peers)


def _collect_visible_op_edges(
    graph,
    ids: list[str],
    visible_ids: frozenset[str],
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
    explicit_operator_only: bool = False,
) -> dict[str, int] | None:
    """Count caller-visible incident ``(n)-[r:IMPL|NAND]-(op)`` edges per id.

    Returns ``None`` on query failure so callers fail closed to 0.
    """
    counts: dict[str, int] = {cid: 0 for cid in ids}
    params = {"ids": ids}
    # (pid, edge_id) -> (r_idx, op_id, [(peer_id, peer_idx), ...])
    by_edge: dict[tuple[str, object], tuple[int | None, str | None, list[tuple[str, int | None]]]] = {}
    for label in labels:
        try:
            rows = _graph_ro_query(
                graph, _for_label(_OP_INCIDENT_EP_EDGES_CYPHER, label), params,
            )
        except Exception as e:
            logger.debug("ep_visibility op degree check failed (%s): %s", label, e)
            return None
        for row in rows:
            if len(row) < 9 or not row[0]:
                continue
            pid = row[0]
            if not is_id_visible(pid, visible_ids):
                continue
            edge_id = row[1]
            is_explicit_op = bool(row[2])
            if explicit_operator_only and not is_explicit_op:
                continue
            r_idx = int(row[3]) if row[3] is not None else None
            src_id = row[4]
            ri_idx = int(row[5]) if row[5] is not None else None
            peer_id = row[6]
            rp_idx = int(row[7]) if row[7] is not None else None
            op_id = row[8]
            entry = by_edge.get((pid, edge_id))
            if entry is None:
                entry = (r_idx, op_id, [])
                by_edge[(pid, edge_id)] = entry
            if src_id is not None:
                entry[2].append((src_id, ri_idx))
            if peer_id is not None:
                entry[2].append((peer_id, rp_idx))
    for (pid, _edge_id), (r_idx, op_id, peers) in by_edge.items():
        if _is_op_edge_visible(r_idx, peers, op_id, visible_ids) and pid in counts:
            counts[pid] += 1
    return counts


def visible_operator_ep_degrees(
    graph,
    claim_ids: list[str],
    visible_ids: frozenset[str],
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
) -> dict[str, int]:
    """Caller-visible operator-edge degree for :class:`GraphRanker` (#16596 P2).

    Mirrors ``GraphRanker._fetch_point_signals``'s
    ``(n)-[r:IMPL|NAND]-(:Point {is_operator: true})`` degree strictly over
    edges whose peer / effective source is in *visible_ids*. Fails closed to 0.
    """
    out: dict[str, int] = {cid: 0 for cid in claim_ids}
    if not claim_ids or graph is None:
        return out
    ids = list(dict.fromkeys(cid for cid in claim_ids if cid))
    if not ids:
        return out
    op_counts = _collect_visible_op_edges(
        graph, ids, visible_ids, labels=labels, explicit_operator_only=True,
    )
    if op_counts is None:
        return out
    for cid in out:
        out[cid] = op_counts.get(cid, 0)
    return out


def visible_state_ep_degrees(
    graph,
    claim_ids: list[str],
    visible_ids: frozenset[str],
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
) -> dict[str, int]:
    """Caller-visible degree centrality for :class:`StateRanker` (#16596 P2).

    Mirrors ``StateRanker._fetch_point_signals`` (incident ``IMPL|NAND`` edges
    + outgoing ``about*`` edges), counting ONLY direct/operator ``IMPL|NAND``
    edges whose peer / effective source is in *visible_ids* and outgoing
    ``about*`` edges whose target entity (Point, Object, Subject, Event,
    Source, etc.) is in *visible_ids*. Fails closed to 0 on query error.
    """
    out: dict[str, int] = {cid: 0 for cid in claim_ids}
    if not claim_ids or graph is None:
        return out
    ids = list(dict.fromkeys(cid for cid in claim_ids if cid))
    if not ids:
        return out

    op_counts = _collect_visible_op_edges(
        graph, ids, visible_ids, labels=labels, explicit_operator_only=False,
    )
    if op_counts is None:
        return out

    params = {"ids": ids}
    direct_seen: set[tuple[str, object]] = set()
    about_seen: set[tuple[str, object]] = set()
    for label in labels:
        try:
            direct_rows = _graph_ro_query(
                graph, _for_label(_DIRECT_INCIDENT_EP_EDGES_CYPHER, label), params,
            )
            about_rows = _graph_ro_query(
                graph, _for_label(_STATE_ABOUT_EDGES_CYPHER, label), params,
            )
        except Exception as e:
            logger.debug("ep_visibility state degree check failed (%s): %s", label, e)
            return out
        for row in direct_rows:
            if len(row) < 3 or not row[0]:
                continue
            pid, edge_id, peer_id = row[0], row[1], row[2]
            if is_id_visible(pid, visible_ids) and is_id_visible(peer_id, visible_ids):
                direct_seen.add((pid, edge_id))
        for row in about_rows:
            if len(row) < 3 or not row[0]:
                continue
            pid, edge_id, target_id = row[0], row[1], row[2]
            target_url = row[3] if len(row) > 3 else None
            if not is_id_visible(pid, visible_ids):
                continue
            if not (
                is_id_visible(target_id, visible_ids)
                or (target_url is not None and is_id_visible(target_url, visible_ids))
            ):
                continue
            about_seen.add((pid, edge_id))

    for cid in out:
        out[cid] = op_counts.get(cid, 0)
    for pid, _edge_id in direct_seen:
        if pid in out:
            out[pid] += 1
    for pid, _edge_id in about_seen:
        if pid in out:
            out[pid] += 1
    return out


def visible_outgoing_load_counts(
    graph,
    claim_ids: list[str],
    visible_ids: frozenset[str],
    *,
    labels: tuple[str, ...] = EPISTEMIC_LABELS,
) -> tuple[dict[str, int], dict[str, int]]:
    """Caller-visible ``(outgoing_impl, outgoing_nand)`` for :class:`GapsRanker`
    (#16596 P2).

    Mirrors ``GapsRanker._fetch_load_signals`` strictly over outgoing direct and
    operator-mediated (``idx=0``) ``IMPL|NAND`` edges whose target is visible in
    *visible_ids*. Fails closed to 0 on query error.
    """
    out_impl: dict[str, int] = {cid: 0 for cid in claim_ids}
    out_nand: dict[str, int] = {cid: 0 for cid in claim_ids}
    if not claim_ids or graph is None:
        return out_impl, out_nand
    ids = list(dict.fromkeys(cid for cid in claim_ids if cid))
    if not ids:
        return out_impl, out_nand

    params = {"ids": ids}
    # (pid, edge_id) -> (edge_type, [target_ids], op_id)
    op_edges: dict[tuple[str, object], tuple[str, list[str], str | None]] = {}
    direct_edges: set[tuple[str, object, str]] = set()

    for label in labels:
        try:
            op_rows = _graph_ro_query(
                graph, _for_label(_OUTGOING_LOAD_OP_CYPHER, label), params,
            )
            dir_rows = _graph_ro_query(
                graph, _for_label(_OUTGOING_LOAD_DIRECT_CYPHER, label), params,
            )
        except Exception as e:
            logger.debug("ep_visibility outgoing load check failed (%s): %s", label, e)
            return out_impl, out_nand
        for row in op_rows:
            if len(row) < 6 or not row[0]:
                continue
            pid, edge_id, edge_type, tgt_id, peer_id, op_id = (
                row[0], row[1], row[2], row[3], row[4], row[5],
            )
            if not is_id_visible(pid, visible_ids):
                continue
            entry = op_edges.get((pid, edge_id))
            if entry is None:
                entry = (edge_type, [], op_id)
                op_edges[(pid, edge_id)] = entry
            if tgt_id is not None:
                entry[1].append(tgt_id)
            if peer_id is not None:
                entry[1].append(peer_id)
        for row in dir_rows:
            if len(row) < 4 or not row[0]:
                continue
            pid, edge_id, edge_type, target_id = row[0], row[1], row[2], row[3]
            if is_id_visible(pid, visible_ids) and is_id_visible(target_id, visible_ids):
                direct_edges.add((pid, edge_id, edge_type))

    for (pid, _edge_id), (edge_type, target_ids, op_id) in op_edges.items():
        if target_ids:
            visible = any(is_id_visible(tid, visible_ids) for tid in target_ids)
        else:
            visible = is_id_visible(op_id, visible_ids)
        if not visible:
            continue
        if edge_type == "IMPL" and pid in out_impl:
            out_impl[pid] += 1
        elif edge_type == "NAND" and pid in out_nand:
            out_nand[pid] += 1

    for pid, _edge_id, edge_type in direct_edges:
        if edge_type == "IMPL" and pid in out_impl:
            out_impl[pid] += 1
        elif edge_type == "NAND" and pid in out_nand:
            out_nand[pid] += 1

    return out_impl, out_nand


# ── Bounded relationship & state-recall visibility helpers (#16596 review) ───

_OP_PARTICIPATING_INPUTS_CYPHER = (
    "MATCH (op:Point) WHERE op.id IN $op_ids "
    "  AND (op.is_operator = true OR op.op_type IS NOT NULL) "
    "WITH op "
    "MATCH (src)-[:INPUT]->(op) "
    "WHERE (src.is_operator = false OR src.is_operator IS NULL) "
    "  AND src.op_type IS NULL "
    f"RETURN op.id, {epistemic_identity('src')}"
)

_OP_PARTICIPATING_MEMBERS_CYPHER = (
    "MATCH (op:Point) WHERE op.id IN $op_ids "
    "  AND (op.is_operator = true OR op.op_type IS NOT NULL) "
    "WITH op "
    "MATCH (op)-[r2:IMPL|NAND|hasPart]-(ep) "
    "WHERE (ep.is_operator = false OR ep.is_operator IS NULL) "
    "  AND ep.op_type IS NULL "
    "  AND NOT (op)-[:mitigated_by]->(ep) "
    f"RETURN op.id, type(r2), {epistemic_identity('ep')}"
)


def operator_visible_endpoints(
    graph,
    op_ids: list[str],
    visible_ids: frozenset[str],
) -> tuple[set[str], dict[tuple[str, str], int]]:
    """Inspect participating endpoints of operator nodes under *visible_ids*.

    Returns ``(ops_with_hidden, vis_op_family)`` where:
    - ``ops_with_hidden`` contains every operator ID that has at least one
      participating non-operator endpoint (via ``:INPUT`` or ``:IMPL|NAND|hasPart``)
      excluded from *visible_ids*, or no resolved endpoints and an invisible
      ``op.id`` (fail-closed).
    - ``vis_op_family`` maps ``(op_id, rel_type)`` to the caller-visible
      endpoint count strictly for operators NOT in ``ops_with_hidden``.

    Raises on query error so callers (such as ``get_relationships_bounded``)
    can fail closed and record their decoration error.
    """
    if not op_ids:
        return set(), {}
    ids = list(dict.fromkeys(oid for oid in op_ids if oid))
    if not ids:
        return set(), {}
    if graph is None:
        return set(ids), {}

    params = {"op_ids": ids}
    input_rows = _graph_ro_query(graph, _OP_PARTICIPATING_INPUTS_CYPHER, params)
    member_rows = _graph_ro_query(graph, _OP_PARTICIPATING_MEMBERS_CYPHER, params)

    ops_with_hidden: set[str] = set()
    ops_with_resolved: set[str] = set()
    raw_family: dict[tuple[str, str], int] = {}

    for row in input_rows:
        if len(row) < 2 or not row[0]:
            continue
        oid, src_id = row[0], row[1]
        if src_id is not None:
            ops_with_resolved.add(oid)
            if not is_id_visible(src_id, visible_ids):
                ops_with_hidden.add(oid)

    for row in member_rows:
        if len(row) < 3 or not row[0]:
            continue
        oid, rel_type, ep_id = row[0], row[1], row[2]
        if ep_id is not None:
            ops_with_resolved.add(oid)
            if is_id_visible(ep_id, visible_ids):
                raw_family[(oid, rel_type)] = raw_family.get((oid, rel_type), 0) + 1
            else:
                ops_with_hidden.add(oid)

    for oid in ids:
        if oid not in ops_with_resolved and not is_id_visible(oid, visible_ids):
            ops_with_hidden.add(oid)

    vis_op_family = {
        key: count
        for key, count in raw_family.items()
        if key[0] not in ops_with_hidden
    }
    return ops_with_hidden, vis_op_family


def is_operator_payload(props: Any, labels: Any = None) -> bool:
    """Return True when *props* or *labels* identify an operator node (#16596)."""
    if labels and "Operator" in labels:
        return True
    if not isinstance(props, dict):
        return False
    return bool(props.get("op_type")) or props.get("is_operator") in (True, "true")


def filter_visible_operator_rows(
    graph: Any,
    rows: list[dict],
    visible_ids: frozenset[str] | None,
) -> list[dict]:
    """Drop operator rows whose participating endpoints are hidden or unverifiable (#16596)."""
    if visible_ids is None or not rows:
        return rows
    if not any(isinstance(r, dict) and is_operator_payload(r) for r in rows):
        return rows
    op_ids = list(dict.fromkeys(
        str(r["id"])
        for r in rows
        if isinstance(r, dict) and is_operator_payload(r) and r.get("id")
    ))
    if not op_ids:
        ops_with_hidden: set[str] = set()
    elif graph is None:
        ops_with_hidden = set(op_ids)
    else:
        try:
            ops_with_hidden, _ = operator_visible_endpoints(graph, op_ids, visible_ids)
        except Exception:
            ops_with_hidden = set(op_ids)
    return [
        r for r in rows
        if not (
            isinstance(r, dict)
            and is_operator_payload(r)
            and (not r.get("id") or str(r["id"]) in ops_with_hidden)
        )
    ]


_STATE_COUNTER_EVIDENCE_CYPHER = (
    "MATCH (n:Point) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (c:Point)-[r:NAND]->(n) "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(c) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    "    AND id(src) <> id(n) "
    "    AND (src.is_operator = false OR src.is_operator IS NULL) "
    "    AND src.op_type IS NULL "
    "OPTIONAL MATCH (c)-[rp:NAND]->(peer) "
    "  WHERE (c.is_operator = true OR c.op_type IS NOT NULL) "
    "    AND id(peer) <> id(n) "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "RETURN n.id, id(r), c.id, coalesce(c.label, c.content, ''), "
    "  coalesce(c.is_operator, false), coalesce(c.op_type, ''), "
    "  r.idx, "
    "  CASE WHEN (c.is_operator = true OR c.op_type IS NOT NULL) "
    "       THEN c.direction ELSE r.direction END, "
    f"  {epistemic_identity('src')}, ri.idx, "
    f"  {epistemic_identity('peer')}, rp.idx"
)

_STATE_COUNTER_EVIDENCE_OUT_DIRECT_CYPHER = (
    "MATCH (n:Point) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (n)-[r:NAND]->(c:Point) "
    "WHERE id(c) <> id(n) "
    "  AND (c.is_operator = false OR c.is_operator IS NULL) "
    "  AND c.op_type IS NULL "
    "RETURN n.id, id(r), c.id, coalesce(c.label, c.content, ''), r.direction"
)

_STATE_ARGUMENTS_CYPHER = (
    "MATCH (n:Point) WHERE n.id IN $ids "
    "WITH n "
    "MATCH (op:Point)-[r:IMPL|NAND|hasPart]-(n) "
    "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
    "OPTIONAL MATCH (src)-[ri:INPUT]->(op) "
    "  WHERE id(src) <> id(n) "
    "    AND (src.is_operator = false OR src.is_operator IS NULL) "
    "    AND src.op_type IS NULL "
    "OPTIONAL MATCH (op)-[rp:IMPL|NAND|hasPart]-(peer) "
    "  WHERE id(peer) <> id(n) "
    "    AND (peer.is_operator = false OR peer.is_operator IS NULL) "
    "    AND peer.op_type IS NULL "
    "    AND NOT (op)-[:mitigated_by]->(peer) "
    "RETURN n.id, id(r), op.id, op.label, op.op_type, "
    "  coalesce(op.annotator_precision, op.precision, $n), type(r), "
    f"  {epistemic_identity('src')}, {epistemic_identity('peer')}"
)


def visible_state_counter_evidence(
    graph,
    point_ids: list[str],
    visible_ids: frozenset[str],
) -> dict[str, list[dict]]:
    """Caller-visible counter-evidence (NANDing points/operators) for state recall.

    Direct statement-point NANDers are dropped unless their ID is in
    *visible_ids*. NAND operators are kept only when their effective incoming
    counterargument peers are all in *visible_ids* (or, for sourceless
    operators, ``op.id`` itself is in *visible_ids*). Fails closed to ``{}``.
    """
    if not point_ids or not visible_ids or graph is None:
        return {}
    query_ids = [pid for pid in point_ids if is_id_visible(pid, visible_ids)]
    if not query_ids:
        return {}
    try:
        rows = _graph_ro_query(
            graph, _STATE_COUNTER_EVIDENCE_CYPHER, {"ids": query_ids},
        )
        out_rows = _graph_ro_query(
            graph, _STATE_COUNTER_EVIDENCE_OUT_DIRECT_CYPHER, {"ids": query_ids},
        )
    except Exception as e:
        logger.debug("ep_visibility state counter_evidence failed: %s", e)
        return {}

    by_edge: dict[
        tuple[str, object],
        tuple[str, str, bool, str, int | None, str | None, list[tuple[str, int | None]]],
    ] = {}
    for row in rows:
        if len(row) < 12 or not row[0]:
            continue
        (
            target_id, edge_id, cid, text, is_op, op_type,
            r_idx, direction, src_id, ri_idx, peer_id, rp_idx,
        ) = (
            row[0], row[1], row[2], row[3] or "", bool(row[4]), row[5] or "",
            int(row[6]) if row[6] is not None else None, row[7],
            row[8], int(row[9]) if row[9] is not None else None,
            row[10], int(row[11]) if row[11] is not None else None,
        )
        if not is_id_visible(target_id, visible_ids):
            continue
        key = (target_id, edge_id)
        if key not in by_edge:
            by_edge[key] = (cid, text, is_op, op_type, r_idx, direction, [])
        peers = by_edge[key][6]
        if src_id is not None:
            peers.append((src_id, ri_idx))
        if peer_id is not None:
            peers.append((peer_id, rp_idx))

    out: dict[str, list[dict]] = {}
    for (target_id, _edge_id), (cid, text, is_op, op_type, r_idx, direction, peers) in by_edge.items():
        if is_op or op_type:
            eff_peers, is_incoming = _nand_op_counterargument_peers(
                r_idx, direction, peers, cid,
            )
            if not is_incoming or not eff_peers:
                continue
            if not all(is_id_visible(eid, visible_ids) for eid in eff_peers):
                continue
            if is_op and not text:
                text = f"[NAND operator{(' ' + op_type) if op_type else ''}]"
        else:
            fwd, _bwd = direction_flows(direction)
            if not fwd or not is_id_visible(cid, visible_ids):
                continue
        out.setdefault(target_id, []).append(
            {"id": cid, "content": text or "", "is_operator": bool(is_op)}
        )
    for row in out_rows:
        if len(row) < 5 or not row[0]:
            continue
        target_id, _edge_id, cid, text, direction = (
            row[0], row[1], row[2], row[3] or "", row[4],
        )
        _fwd, bwd = direction_flows(direction)
        if not bwd:
            continue
        if not is_id_visible(target_id, visible_ids) or not is_id_visible(cid, visible_ids):
            continue
        out.setdefault(target_id, []).append(
            {"id": cid, "content": text or "", "is_operator": False}
        )
    return out


def visible_state_arguments(
    graph,
    point_ids: list[str],
    visible_ids: frozenset[str],
    *,
    neutral_precision: float,
    read_stored_number,
) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """Caller-visible operators (arguments + NANDs) for state recall.

    Drops any operator that has a participating non-operator peer outside
    *visible_ids* (or a sourceless operator whose own ``op.id`` is outside
    *visible_ids*). Fails closed to ``({}, {})``.
    """
    if not point_ids or not visible_ids or graph is None:
        return {}, {}
    query_ids = [pid for pid in point_ids if is_id_visible(pid, visible_ids)]
    if not query_ids:
        return {}, {}
    try:
        rows = _graph_ro_query(
            graph,
            _STATE_ARGUMENTS_CYPHER,
            {"ids": query_ids, "n": neutral_precision},
        )
    except Exception as e:
        logger.debug("ep_visibility state arguments failed: %s", e)
        return {}, {}

    by_edge: dict[
        tuple[str, object],
        tuple[str, str, str, object, str, list[str]],
    ] = {}
    for row in rows:
        if len(row) < 9 or not row[0]:
            continue
        nid, edge_id, op_id, label, op_type, precision, rel, src_id, peer_id = (
            row[0], row[1], row[2], row[3] or "", row[4] or "",
            row[5], row[6], row[7], row[8],
        )
        if not is_id_visible(nid, visible_ids):
            continue
        key = (nid, edge_id)
        if key not in by_edge:
            by_edge[key] = (op_id, label, op_type, precision, rel, [])
        peers = by_edge[key][5]
        if src_id is not None:
            peers.append(src_id)
        if peer_id is not None:
            peers.append(peer_id)

    args: dict[str, list[dict]] = {}
    nands: dict[str, list[dict]] = {}
    for (nid, _edge_id), (op_id, label, op_type, precision, rel, peers) in by_edge.items():
        if peers:
            if not all(is_id_visible(eid, visible_ids) for eid in peers):
                continue
        elif not is_id_visible(op_id, visible_ids):
            continue
        op = {
            "id": op_id,
            "label": label,
            "op_type": op_type,
            "precision": round(read_stored_number(precision, neutral_precision), 4),
            "mechanism": rel,
        }
        if rel == "NAND":
            nands.setdefault(nid, []).append(op)
        else:
            args.setdefault(nid, []).append(op)

    for nid in args:
        args[nid].sort(key=lambda o: o["precision"], reverse=True)
        args[nid] = args[nid][:3]
    for nid in nands:
        nands[nid].sort(key=lambda o: o["precision"], reverse=True)
        nands[nid] = nands[nid][:5]
    return args, nands
