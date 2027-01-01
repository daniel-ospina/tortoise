"""Attention Stream — daily high-VOI optional confirmation queue (#17545, AD-5).

Keeps the top-level Attention Stream separate from the Data Model reconciliation
hygiene queues: it surfaces at most ``DEFAULT_ATTENTION_CAP`` (5) VOI-ranked
optional human-confirmation cards per day from the existing Clarify queue
(#15903) plus any registered Support Drift provider (#14404). Raw dedup, link
suggestion and canonical-drift hygiene queues are never flooded here.

``confirm_or_snooze_attention`` closes the feedback loop through the existing
Clarify writers (``batch_accept_clarify_items`` / ``resolve_entity_hold_merge``
/ ``snooze_clarify_item``), or through a registered provider's own handlers.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .memory_consolidation import (
    _is_clarify_item_visible,
    _is_id_admitted,
    _load_visible_clarify_item,
    batch_accept_clarify_items,
    list_clarify_queue,
    snooze_clarify_item,
)
from .sense_making import build_workspace_url

DEFAULT_ATTENTION_CAP = 5

_PROVIDER_ID_KEYS = (
    "entity_id", "entityId", "candidate_id", "candidateId", "existing_id",
    "target_id", "targetId", "source_id", "sourceId", "claim_id", "peer_id",
    "dependent_id", "owner_id",
)
_PROVIDER_STATIC_ROUTE_TOKENS = frozenset({
    "map", "clarify", "workspace", "supersession", "drift", "sources",
})
_PROVIDER_OUTPUT_KEYS = frozenset({
    "id", "source", "kind", "title", "summary", "confidence", "impact",
    "voi_score", "entity_ids", "owner", "routed_to",
    "workspace_url", "actions", "status", "snoozed_until",
    "requires_target", "reason", "created_at", "updated_at", "due_at",
    *_PROVIDER_ID_KEYS,
})


def _provider_route_tokens() -> frozenset[str]:
    from .sense_making import _WORKSPACE_ROUTE_ALIASES

    return _PROVIDER_STATIC_ROUTE_TOKENS | frozenset(
        _WORKSPACE_ROUTE_ALIASES
    ) | frozenset(_WORKSPACE_ROUTE_ALIASES.values())


def _provider_key_is_id(key: str) -> bool:
    return (
        key in _PROVIDER_ID_KEYS
        or key in ("entity", "survivor_id")
        or key.endswith("_id")
        or key.endswith("_ids")
        or (len(key) > 2 and key.endswith("Id"))
        or (len(key) > 3 and key.endswith("Ids"))
    )


def _provider_url_visible(url: str, *, visibility: Any = None) -> bool:
    from urllib.parse import parse_qs, unquote, urlsplit

    route_tokens = _provider_route_tokens()
    try:
        parts = urlsplit(url)
    except ValueError:
        return False

    def _collect_path(path_str: str) -> None:
        for seg in path_str.split("/"):
            if seg:
                candidate_ids.append(unquote(seg))

    def _collect_query(query_str: str) -> None:
        if not query_str:
            return
        for key, values in parse_qs(query_str).items():
            if key == "graph":
                continue
            if key == "id" or key == "entity" or _provider_key_is_id(key):
                candidate_ids.extend(values)

    candidate_ids: list[str] = []
    _collect_path(parts.path)
    _collect_query(parts.query)
    fragment = parts.fragment
    if fragment:
        frag_path, frag_query = (
            fragment.split("?", 1) if "?" in fragment else (fragment, "")
        )
        if frag_path:
            if frag_path.startswith("/") or "/" in frag_path:
                _collect_path(frag_path)
            elif "=" in frag_path:
                _collect_query(frag_path)
            # else: plain anchor (#section-2) carries no graph id
        _collect_query(frag_query)
    for token in candidate_ids:
        if token in route_tokens:
            continue
        if not _is_id_admitted(token, visibility=visibility):
            return False
    return True


def _provider_key_is_url(key: str) -> bool:
    return (
        key in ("workspace_url", "url", "href")
        or key in ("urls", "workspace_urls")
        or key.endswith("_url") or key.endswith("Url")
        or key.endswith("_urls") or key.endswith("Urls")
    )


def _provider_nested_ids_visible(
    value: Any, *, visibility: Any = None, url_context: bool = False,
    top_level: bool = False,
) -> bool:
    if isinstance(value, str):
        if value and url_context:
            return _provider_url_visible(value, visibility=visibility)
        return True
    if isinstance(value, Mapping):
        for key, val in value.items():
            key_str = str(key)
            if (
                _provider_key_is_id(key_str)
                or (not top_level and key_str in ("id", "ids"))
                or (not top_level and key_str == "owner")
            ):
                vals = val if isinstance(val, (list, tuple)) else [val]
                for item in vals:
                    if not isinstance(item, str):
                        return False
                    if not item:
                        continue
                    if key_str == "owner" and ("@" in item or " " in item):
                        continue
                    if not _is_id_admitted(item, visibility=visibility):
                        return False
            is_url_key = _provider_key_is_url(key_str)
            if is_url_key:
                vals = val if isinstance(val, (list, tuple)) else [val]
                for item in vals:
                    if isinstance(item, str) and item and not _provider_url_visible(
                        item, visibility=visibility
                    ):
                        return False
            if not _provider_nested_ids_visible(
                val, visibility=visibility,
                url_context=(url_context or is_url_key),
                top_level=False,
            ):
                return False
    elif isinstance(value, (list, tuple)):
        for item in value:
            if not _provider_nested_ids_visible(
                item, visibility=visibility,
                url_context=url_context, top_level=top_level,
            ):
                return False
    return True


_PROVIDER_SCALAR_STRING_KEYS = (
    "source", "kind", "title", "summary", "owner", "routed_to",
    "workspace_url", "status", "snoozed_until", "reason", "created_at",
    "updated_at", "due_at",
)
_PROVIDER_SCALAR_NUMBER_KEYS = ("confidence", "impact", "voi_score")


def _provider_item_visible(item: Mapping[str, Any], *, visibility: Any = None) -> bool:
    """Provider rows pass the same scope rules and cannot smuggle extra ids."""
    if not _is_clarify_item_visible(item, visibility=visibility):
        return False
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id.strip():
        return False
    for key in _PROVIDER_SCALAR_STRING_KEYS:
        val = item.get(key)
        if val is not None and not isinstance(val, str):
            return False
    for key in _PROVIDER_SCALAR_NUMBER_KEYS:
        val = item.get(key)
        if val is not None and not isinstance(val, (int, float)):
            return False
    for key in _PROVIDER_ID_KEYS:
        val = item.get(key)
        if val is not None and not isinstance(val, str):
            return False
    for list_key in ("entity_ids", "source_ids"):
        val = item.get(list_key)
        if val is not None and (
            not isinstance(val, (list, tuple))
            or any(not isinstance(x, str) for x in val)
        ):
            return False
    owner = item.get("owner")
    if (
        isinstance(owner, str) and owner and "@" not in owner and " " not in owner
        and not _is_id_admitted(owner, visibility=visibility)
    ):
        return False
    return _provider_nested_ids_visible(
        item, visibility=visibility, top_level=True
    )


def _project_provider_item(
    row: Mapping[str, Any], name: str, actions: Sequence[str],
) -> dict[str, Any]:
    item = {k: v for k, v in row.items() if k in _PROVIDER_OUTPUT_KEYS}
    item.setdefault("source", name)
    item.setdefault("kind", name)
    item.setdefault("title", item.get("summary") or item.get("id"))
    item["actions"] = list(actions)
    item.setdefault("owner", None)
    item["routed_to"] = item.get("owner")
    item["owner_route"] = {
        "owner": item.get("owner"), "basis": "provider", "queue": name,
    }
    item.setdefault("confidence", 0.0)
    item.setdefault("impact", 0.0)
    item.setdefault("voi_score", 0.0)
    item.setdefault("entity_ids", [])
    return item

#: ``name -> {"lister": fn, "confirm": fn|None, "snooze": fn|None}``
_ATTENTION_SOURCES: dict[str, dict[str, Any]] = {}


def register_attention_source(
    name: str,
    *,
    lister: Callable[..., Any],
    confirm: Callable[..., Any] | None = None,
    snooze: Callable[..., Any] | None = None,
) -> None:
    """Register an attention provider (the #14404 Support Drift attach point)."""
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("attention source name must be non-empty")
    if not callable(lister):
        raise TypeError("attention source lister must be callable")
    _ATTENTION_SOURCES[key] = {
        "lister": lister,
        "confirm": confirm,
        "snooze": snooze,
    }


def unregister_attention_source(name: str) -> None:
    _ATTENTION_SOURCES.pop(str(name or "").strip().lower(), None)


def reset_attention_sources() -> None:
    _ATTENTION_SOURCES.clear()


def _owner_value_admitted(value: str, *, visibility: Any = None) -> bool:
    if "@" in value or any(ch.isspace() for ch in value):
        return True
    return _is_id_admitted(value, visibility=visibility)


def _owner_from_entity(
    sdk: Any, entity_ids: Sequence[str], *, visibility: Any = None,
) -> tuple[str | None, str | None]:
    for eid in entity_ids:
        if not isinstance(eid, str) or not eid:
            continue
        try:
            rows = sdk._get_proj().g.ro_query(
                "MATCH (n) WHERE coalesce(n.id, n.eventId, n.url) = $eid "
                "RETURN n.owner, n.ownerId, n.assignee, n.assignedTo, "
                "n.accountOwner LIMIT 1",
                params={"eid": eid},
            ).result_set
        except Exception:
            continue
        if rows and rows[0]:
            for value in rows[0]:
                if (
                    isinstance(value, str) and value.strip()
                    and _owner_value_admitted(
                        value.strip(), visibility=visibility
                    )
                ):
                    return value.strip(), "entity"
    return None, None


def _route_owner(
    sdk: Any, item: Mapping[str, Any], *, visibility: Any = None,
) -> dict[str, Any]:
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    for key in ("owner", "owner_id", "ownerId", "assignee", "assigned_to",
                "routed_to", "reviewer"):
        value = payload.get(key)
        if (
            isinstance(value, str) and value.strip()
            and _owner_value_admitted(value.strip(), visibility=visibility)
        ):
            return {"owner": value.strip(), "basis": "payload",
                    "queue": "entity_reconciliation"}
    owner, basis = _owner_from_entity(
        sdk, list(item.get("entity_ids") or ()), visibility=visibility
    )
    if owner:
        return {"owner": owner, "basis": basis, "queue": "entity_reconciliation"}
    return {"owner": None, "basis": "unassigned",
            "queue": "entity_reconciliation"}


def _clarify_attention_item(
    sdk: Any, item: Mapping[str, Any], *, graph_id: str | None, hosted: bool,
    visibility: Any = None,
) -> dict[str, Any]:
    route = _route_owner(sdk, item, visibility=visibility)
    entity_ids = list(item.get("entity_ids") or ())
    primary = entity_ids[0] if entity_ids else None
    url = None
    if primary:
        try:
            url = build_workspace_url(
                "entity", primary, graph_id=graph_id, drawer="clarify",
                hosted=hosted,
            )
        except Exception:
            url = None
    if url is None:
        try:
            url = build_workspace_url(
                "data-model", None, graph_id=graph_id, drawer="clarify",
                hosted=hosted,
            )
        except Exception:
            url = None
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    candidates = payload.get("candidates") if isinstance(payload, Mapping) else None
    requires_choice = (
        item.get("kind") == "entity_hold"
        and isinstance(candidates, list) and len(candidates) > 1
    )
    return {
        "id": item.get("id"),
        "source": "clarify",
        "kind": item.get("kind"),
        "title": item.get("summary") or item.get("kind"),
        "summary": item.get("summary"),
        "confidence": item.get("confidence"),
        "impact": item.get("impact"),
        "voi_score": item.get("voi_score"),
        "entity_ids": entity_ids,
        "workspace_url": url,
        "owner": route["owner"],
        "routed_to": route["owner"],
        "owner_route": route,
        "actions": ["confirm", "snooze"],
        "requires_target": requires_choice,
        "status": item.get("status") or "open",
        "snoozed_until": item.get("snoozed_until"),
    }


def _provider_items(
    sdk: Any, *, graph_id: str | None, hosted: bool, visibility: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    out: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for name, spec in list(_ATTENTION_SOURCES.items()):
        try:
            raw = spec["lister"](
                sdk, visibility=visibility, graph_id=graph_id, hosted=hosted
            )
        except Exception as exc:
            errors.append({"source": name, "error": type(exc).__name__})
            continue
        available_actions = [
            action
            for action, handler_key in (
                ("confirm", "confirm"), ("snooze", "snooze"),
            )
            if callable(spec.get(handler_key))
        ]
        rows = raw.get("items") if isinstance(raw, Mapping) else raw
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            try:
                raw_url = row.get("workspace_url")
                if isinstance(raw_url, str) and raw_url:
                    from urllib.parse import urlsplit

                    urlsplit(raw_url)
                if not _provider_item_visible(row, visibility=visibility):
                    continue
                out.append(
                    _project_provider_item(row, name, available_actions)
                )
            except Exception as exc:
                errors.append({"source": name, "error": type(exc).__name__})
                continue
    return out, errors


def list_attention_items(
    sdk: Any,
    *,
    limit: int = DEFAULT_ATTENTION_CAP,
    include_snoozed: bool = False,
    graph_id: str | None = None,
    hosted: bool = False,
    visibility: Any = None,
    now: Any = None,
) -> dict[str, Any]:
    """Return the day's capped, VOI-ranked optional human-confirmation items.

    Only the Clarify VOI queue (#15903) and registered provider items (the
    #14404 Support Drift attach point) are eligible; raw hygiene queues are not
    read. Visibility is applied before ranking and capping.
    """
    cap = max(1, min(int(limit), DEFAULT_ATTENTION_CAP))
    queue = list_clarify_queue(
        sdk,
        visibility=visibility,
        limit=None,
        include_snoozed=include_snoozed,
        graph_id=graph_id,
        hosted=hosted,
        now=now,
    )
    items: list[dict[str, Any]] = []
    for item in queue.get("items") or ():
        if not _is_clarify_item_visible(item, visibility=visibility):
            continue
        items.append(_clarify_attention_item(
            sdk, item, graph_id=graph_id, hosted=hosted,
            visibility=visibility,
        ))
    provider_rows, provider_errors = _provider_items(
        sdk, graph_id=graph_id, hosted=hosted, visibility=visibility
    )
    items.extend(provider_rows)
    items.sort(
        key=lambda it: (
            -float(it.get("voi_score") or 0.0),
            -float(it.get("impact") or 0.0),
            -float(it.get("confidence") or 0.0),
            str(it.get("id") or ""),
        )
    )
    total_open = len(items)
    surfaced = items[:cap]
    url = None
    try:
        url = build_workspace_url(
            "data-model", None, graph_id=graph_id, drawer="clarify",
            hosted=hosted,
        )
    except Exception:
        url = None
    return {
        "items": surfaced,
        "count": len(surfaced),
        "total_open": total_open,
        "cap": cap,
        "daily_cap": DEFAULT_ATTENTION_CAP,
        "workspace_url": url,
        "provider_errors": provider_errors,
        "degraded": bool(provider_errors),
        "read_only": True,
    }


def _find_provider_item(
    sdk: Any, item_id: str, *, graph_id: str | None, hosted: bool,
    visibility: Any,
) -> tuple[str, dict[str, Any]] | None:
    for name, spec in list(_ATTENTION_SOURCES.items()):
        try:
            raw = spec["lister"](
                sdk, visibility=visibility, graph_id=graph_id, hosted=hosted
            )
        except Exception:
            continue
        rows = raw.get("items") if isinstance(raw, Mapping) else raw
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            if str(row.get("id") or "") != str(item_id):
                continue
            candidate = dict(row)
            try:
                if not _provider_item_visible(candidate, visibility=visibility):
                    continue
            except Exception:
                continue
            return name, candidate
    return None


def confirm_or_snooze_attention(
    sdk: Any,
    item_id: str,
    *,
    action: str = "confirm",
    days: int = 14,
    target_id: str | None = None,
    actor_id: str | None = None,
    graph_id: str | None = None,
    hosted: bool = False,
    visibility: Any = None,
    now: Any = None,
) -> dict[str, Any]:
    """Confirm (accept) or snooze one Attention item, closing the loop cleanly."""
    verb = (action or "confirm").strip().lower()
    if verb not in ("confirm", "snooze"):
        raise ValueError("action must be 'confirm' or 'snooze'")
    if verb == "snooze" and int(days) <= 0:
        raise ValueError("days must be > 0")

    proj = sdk._get_proj()
    clarify_item: dict[str, Any] | None = None
    try:
        clarify_item = _load_visible_clarify_item(
            proj, item_id, visibility=visibility
        )
    except Exception:
        clarify_item = None

    if clarify_item is not None:
        if verb == "snooze":
            item = snooze_clarify_item(
                sdk, item_id, days=int(days), mute=False,
                visibility=visibility, now=now,
            )
            return {
                "item_id": item_id,
                "source": "clarify",
                "action": "snooze",
                "status": "snoozed",
                "snoozed_until": item.get("snoozed_until"),
                "item": item,
            }
        if clarify_item.get("kind") == "entity_hold":
            from .entity_hold import resolve_entity_hold_merge

            res = resolve_entity_hold_merge(
                sdk, item_id, target_id=target_id, visibility=visibility,
                actor_id=actor_id,
            )
            return {
                "item_id": item_id,
                "source": "clarify",
                "action": "confirm",
                "status": "accepted",
                "kind": "entity_hold",
                "result": res,
            }
        res = batch_accept_clarify_items(
            sdk,
            item_ids=[item_id],
            visibility=visibility,
            actor_id=actor_id,
            now=now,
        )
        accepted = item_id in (res.get("accepted_ids") or [])
        return {
            "item_id": item_id,
            "source": "clarify",
            "action": "confirm",
            "status": "accepted" if accepted else "skipped",
            "kind": clarify_item.get("kind"),
            "result": res,
        }

    provider = _find_provider_item(
        sdk, item_id, graph_id=graph_id, hosted=hosted, visibility=visibility
    )
    if provider is not None:
        name, item = provider
        spec = _ATTENTION_SOURCES.get(name) or {}
        handler = spec.get("confirm" if verb == "confirm" else "snooze")
        if not callable(handler):
            raise ValueError(
                f"attention item {item_id!r} from source {name!r} does not "
                f"support action {verb!r}"
            )
        res = handler(
            sdk, item_id, days=int(days), target_id=target_id,
            visibility=visibility, graph_id=graph_id, hosted=hosted,
        )
        return {
            "item_id": item_id,
            "source": name,
            "action": verb,
            "status": "accepted" if verb == "confirm" else "snoozed",
            "result": res,
        }
    raise ValueError(f"Attention item not found: {item_id!r}")


__all__ = [
    "DEFAULT_ATTENTION_CAP",
    "confirm_or_snooze_attention",
    "list_attention_items",
    "register_attention_source",
    "reset_attention_sources",
    "unregister_attention_source",
]
