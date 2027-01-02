"""Field-level source-visibility scoping for cross-source entity reconciliation (#17495).

Entity nodes store ``aliases``, ``externalIds`` and merge receipts as flat
properties.  When a private source contributes an alias, an external handle or
a merge receipt to a shared canonical entity, the flat property map would leak
that contribution to a restricted caller who can see the shared entity but not
the private source.

Provenance metadata (``aliasSources`` / ``externalIdSources`` and the
``sourceScope`` on merge receipts) records the source identities that
contributed each entry.  Policy stays in the caller-visibility seam
(``ep_visibility.resolve_visible_ids`` -> visible node IDs); this module only
propagates that provenance and filters read payloads against it, failing closed
when an active scope meets an entry whose provenance is absent or unreadable.
"""
from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

ALIAS_SOURCE_PROP = "aliasSources"
EXTERNAL_ID_SOURCE_PROP = "externalIdSources"
CANONICAL_SOURCE_PROP = "canonicalSources"
ENTITY_PROVENANCE_PROPS: frozenset[str] = frozenset({
    ALIAS_SOURCE_PROP,
    EXTERNAL_ID_SOURCE_PROP,
    CANONICAL_SOURCE_PROP,
    "alias_sources",
    "external_id_sources",
    "canonical_sources",
})
CANONICAL_BINDING_PROPS: tuple[str, ...] = (
    "canonicalSystem", "canonical_system", "externalId", "external_id",
    "lastSyncedAt", "last_synced_at", "officialState", "official_state",
    "propertyAuthority", "canonicalFieldSchema", "driftHealthCards",
)

_MERGE_HISTORY_PROPS: tuple[str, ...] = (
    "merge_history", "mergeHistory", "_mergeHistory",
)
_MERGE_RECEIPT_PROPS: tuple[str, ...] = (
    "merge_receipt", "mergeReceipt", "_mergeReceipt",
)
#: Write-side guard: provenance properties are server-managed on caller doors;
#: only internal merge/reversal writers inside this ContextVar scope may set them.
_PROVENANCE_WRITE_SCOPE: ContextVar[bool] = ContextVar(
    "tortoise_entity_provenance_write_scope", default=False,
)
ENTITY_PROVENANCE_WRITE_PROPS: frozenset[str] = frozenset({
    "aliasSources", "alias_sources",
    "externalIdSources", "external_id_sources",
    "canonicalSources", "canonical_sources",
    "merge_history", "mergeHistory", "_mergeHistory",
    "merge_receipt", "mergeReceipt", "_mergeReceipt",
    "_merge_history", "_merge_receipt",
})


@contextmanager
def internal_entity_provenance_write_scope():
    token = _PROVENANCE_WRITE_SCOPE.set(True)
    try:
        yield
    finally:
        _PROVENANCE_WRITE_SCOPE.reset(token)


def is_internal_entity_provenance_write() -> bool:
    return _PROVENANCE_WRITE_SCOPE.get()


_SCOPE_ID_PROP_KEYS: tuple[str, ...] = (
    "sourceId",
    "sourceIds",
    "source_ids",
    "scopeId",
    "scopeIds",
    "scope_ids",
)

#: Relation types that anchor an entity's identity provenance (not every
#: belief about it — a private claim *about* a public entity does not make the
#: entity's own public aliases private).
_PROVENANCE_REL_TYPES: tuple[str, ...] = (
    "extractedFrom",
    "wasDerivedFrom",
    "sourcedFrom",
)


def _as_str_list(value: object) -> list[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out
    return []


def _load_json(raw: object) -> object:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            return None
    return raw


def _json_scalar(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def alias_key(alias: object) -> str:
    """The entity-alias comparison key (same fold as the merge/alias policy)."""
    try:
        from .alias_policy import entity_alias_key

        return entity_alias_key(alias)
    except Exception:
        return " ".join(str(alias or "").split()).strip().lower()


def _alias_key(alias: object) -> str:
    return alias_key(alias)


def _external_id_key(provider: object, external_id: object) -> tuple[str, str]:
    return (str(provider or "").strip().lower(), str(external_id or "").strip())


def _alias_sources(entry: Mapping) -> object:
    # Legacy provenance only applies when the canonical field is absent.
    return entry["sources"] if "sources" in entry else entry.get("scope_ids")


def parse_alias_sources(raw: object) -> list[dict[str, Any]]:
    """Decode ``aliasSources`` (JSON list of ``{alias, sources}`` records)."""
    parsed = _load_json(raw)
    records: list[dict[str, Any]] = []
    if isinstance(parsed, Mapping):
        # Legacy/tolerant map spelling: {alias: [sources]}
        for alias, sources in parsed.items():
            records.append({"alias": str(alias), "sources": _as_str_list(sources)})
    elif isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, Mapping):
                continue
            alias = item.get("alias") if isinstance(item.get("alias"), str) else None
            if not alias:
                continue
            records.append({
                "alias": alias,
                "sources": _as_str_list(_alias_sources(item)),
            })
    return records


def cold_search_props_readable(label: str, props: object, *, require_sources: bool = True) -> bool:
    """Can a scoped search verify this record without losing malformed fields?

    The payload filter intentionally tolerates legacy formats and discards
    unreadable entries. Search must distinguish that loss from a private alias
    with readable sources, before either can reach scoring (#17671).
    """
    field = "content" if label == "Point" else "name"
    # An explicit empty Point body can match a quote, search key or alias.
    if not isinstance(props, dict) or not isinstance(props.get(field), str):
        return False
    for key in ("name", "canonical_name", "content", "title", "_aliasText"):
        if props.get(key) is not None and not isinstance(props[key], str):
            return False
    aliases = props.get("aliases")
    if isinstance(aliases, str):
        aliases = [aliases] if aliases else []
    if aliases is None:
        aliases = []
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
        return False
    if props.get("_aliasText") and not aliases:
        return False
    raw = props.get(ALIAS_SOURCE_PROP)
    if raw is None:
        # Manual Point aliases need no source proof when every ID is readable.
        return not aliases or not require_sources
    parsed = _load_json(raw)
    # Accept the same legacy map and scope_ids spellings as parse_alias_sources.
    if isinstance(parsed, Mapping):
        parsed = [{"alias": a, "sources": s} for a, s in parsed.items()]
    if not isinstance(parsed, list):
        return False
    keys = set()
    for item in parsed:
        if not isinstance(item, Mapping):
            return False
        alias = item.get("alias")
        if not isinstance(alias, str) or not alias.strip():
            return False
        sources = _alias_sources(item)
        if isinstance(sources, str):
            sources = [sources]
        # A failed provenance lookup can persist an empty source list.
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return False
        keys.add(alias_key(alias))
    # A merge can keep older aliases without adding provenance for them.
    # The payload filter withholds those spellings individually (#17495).
    return len(keys) == len(parsed) and (not aliases or any(alias_key(a) in keys for a in aliases))


def parse_external_id_sources(raw: object) -> list[dict[str, Any]]:
    """Decode ``externalIdSources`` (JSON list of ``{provider, id, sources}``)."""
    parsed = _load_json(raw)
    records: list[dict[str, Any]] = []
    if isinstance(parsed, Mapping):
        for key, sources in parsed.items():
            if isinstance(key, str) and "|" in key:
                provider, external_id = key.split("|", 1)
            else:
                continue
            records.append({
                "provider": provider,
                "id": external_id,
                "sources": _as_str_list(sources),
            })
    elif isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, Mapping):
                continue
            provider = item.get("provider")
            external_id = item.get("id")
            if not isinstance(provider, str) or not isinstance(external_id, str):
                continue
            records.append({
                "provider": provider,
                "id": external_id,
                "sources": _as_str_list(item.get("sources") or item.get("scope_ids")),
            })
    return records


def alias_source_map(raw: object) -> dict[str, list[str]]:
    from .journal_fold import _writable_id_value

    out: dict[str, list[str]] = {}
    for rec in parse_alias_sources(raw):
        if not _writable_id_value(rec["alias"]):
            continue
        key = _alias_key(rec["alias"])
        if key:
            # Dropping just one unreadable ID could make a mixed source public.
            ids = rec["sources"]
            out[key] = ids if all(map(_writable_id_value, ids)) else []
    return out


def external_id_source_map(raw: object) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for rec in parse_external_id_sources(raw):
        key = _external_id_key(rec["provider"], rec["id"])
        out[key] = list(rec.get("sources") or [])
    return out


def _canonical_source_key(system: object, external_id: object) -> tuple[str, str]:
    return (str(system or "").strip().casefold(), str(external_id or "").strip())


def parse_canonical_sources(raw: object) -> list[dict[str, Any]]:
    """Decode ``canonicalSources`` (JSON list of ``{system, id, sources}``)."""
    parsed = _load_json(raw)
    records: list[dict[str, Any]] = []
    if isinstance(parsed, Mapping):
        for key, sources in parsed.items():
            if isinstance(key, str) and "|" in key:
                system, external_id = key.split("|", 1)
                records.append({
                    "system": system,
                    "id": external_id,
                    "sources": _as_str_list(sources),
                })
        return records
    if not isinstance(parsed, list):
        return records
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        system = item.get("system") or item.get("provider")
        external_id = item.get("id")
        if not isinstance(system, str) or not isinstance(external_id, str):
            continue
        records.append({
            "system": system,
            "id": external_id,
            "sources": _as_str_list(item.get("sources") or item.get("scope_ids")),
        })
    return records


def canonical_source_map(raw: object) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for rec in parse_canonical_sources(raw):
        key = _canonical_source_key(rec["system"], rec["id"])
        out[key] = list(rec.get("sources") or [])
    return out


def encode_canonical_sources(records: Sequence[Mapping[str, Any]]) -> str:
    return _json_scalar([
        {
            "system": rec.get("system"),
            "id": rec.get("id"),
            "sources": list(rec.get("sources") or []),
        }
        for rec in records
    ])


def merge_alias_source_map(
    raw: object,
    updates: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """Merge ``{alias: sources}`` updates into the stored record list."""
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rec in parse_alias_sources(raw):
        key = _alias_key(rec["alias"])
        if not key:
            continue
        sources = [s for s in rec.get("sources") or [] if s]
        if key not in by_key:
            order.append(key)
        by_key[key] = {"alias": rec["alias"], "sources": sources}
    for alias, sources in updates.items():
        key = _alias_key(alias)
        if not key:
            continue
        clean = [str(s) for s in sources if str(s)]
        if key not in by_key:
            order.append(key)
            by_key[key] = {"alias": str(alias), "sources": clean}
        elif clean:
            existing = by_key[key].setdefault("sources", [])
            for src in clean:
                if src not in existing:
                    existing.append(src)
    return [by_key[k] for k in order if k in by_key]


def merge_external_id_source_map(
    raw: object,
    updates: Mapping[tuple[str, str], Sequence[str]],
) -> list[dict[str, Any]]:
    """Merge ``{(provider, id): sources}`` updates into the stored record list."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for rec in parse_external_id_sources(raw):
        key = _external_id_key(rec["provider"], rec["id"])
        if key[0] == "" or key[1] == "":
            continue
        sources = [s for s in rec.get("sources") or [] if s]
        if key not in by_key:
            order.append(key)
        by_key[key] = {
            "provider": rec["provider"],
            "id": rec["id"],
            "sources": sources,
        }
    for (provider, external_id), sources in updates.items():
        key = _external_id_key(provider, external_id)
        if not key[0] or not key[1]:
            continue
        clean = [str(s) for s in sources if str(s)]
        if key not in by_key:
            order.append(key)
            by_key[key] = {
                "provider": str(provider),
                "id": str(external_id),
                "sources": clean,
            }
        elif clean:
            existing = by_key[key].setdefault("sources", [])
            for src in clean:
                if src not in existing:
                    existing.append(src)
    return [by_key[k] for k in order if k in by_key]


def encode_alias_sources(records: Sequence[Mapping[str, Any]]) -> str:
    return _json_scalar([
        {"alias": rec.get("alias"), "sources": list(rec.get("sources") or [])}
        for rec in records
    ])


def subject_alias_candidates(incoming: Mapping) -> tuple[list[str], str | None]:
    """Return admitted spellings and the stored lookup spelling to retire, if any."""
    from .alias_policy import MAX_ENTITY_ALIASES, normalize_entity_aliases

    # Reserve one slot for the surviving name, known only under the PostgreSQL row lock.
    candidates = normalize_entity_aliases(
        incoming["aliases"], filter_generic=False, limit=MAX_ENTITY_ALIASES + 1,
    )
    # Bundle registration consumes the alias used as the incoming name. Explicitly
    # restating it as an alias preserves its original spelling and source instead.
    key = alias_key(incoming.get("name"))
    return candidates, None if any(alias_key(a) == key for a in candidates) else key


def subject_alias_props(existing: Mapping, incoming: Mapping) -> dict:
    """Fold a registration's aliases and their source records as one unit."""
    from .alias_policy import derive_alias_text, union_entity_aliases

    if not incoming.get("aliases"):
        return {}
    stored = existing.get("aliases")
    if isinstance(stored, str):
        stored = [stored]
    elif not isinstance(stored, (list, tuple, set)):
        stored = []
    candidates, retired = subject_alias_candidates(incoming)
    aliases = union_entity_aliases(
        [a for a in stored if isinstance(a, str) and alias_key(a) != retired],
        candidates, canonical_name=existing.get("name") or incoming.get("name"),
        filter_generic=False,
    )
    known = {alias_key(a) for a in stored if isinstance(a, str)}
    if not aliases and (retired is None or retired not in known):
        return {}
    # A repeated spelling cannot replace private provenance or supply a
    # missing source for a legacy alias under a more permissive scope.
    old = alias_source_map(existing.get(ALIAS_SOURCE_PROP))
    new = alias_source_map(incoming.get(ALIAS_SOURCE_PROP))
    records = []
    for alias in aliases:
        key = alias_key(alias)
        sources = old if key in known else new
        if key in sources:
            records.append({"alias": alias, "sources": sources[key]})
    return {
        "aliases": aliases,
        "_aliasText": derive_alias_text(aliases) or "",
        ALIAS_SOURCE_PROP: encode_alias_sources(records),
    }


def encode_external_id_sources(records: Sequence[Mapping[str, Any]]) -> str:
    return _json_scalar([
        {
            "provider": rec.get("provider"),
            "id": rec.get("id"),
            "sources": list(rec.get("sources") or []),
        }
        for rec in records
    ])


def sources_visible(sources: object, visible_ids: frozenset[str] | Collection[str]) -> bool:
    """Every provenance identity must be caller-visible; absent provenance fails closed."""
    items = _as_str_list(sources)
    if not items:
        return False
    visible = visible_ids if isinstance(visible_ids, frozenset) else frozenset(visible_ids)
    return all(src in visible for src in items)


def receipt_scope_ids(receipt: Mapping[str, Any]) -> list[str]:
    for key in ("sourceScope", "source_scope", "scope_ids", "scopeIds", "sources"):
        if key in receipt:
            raw = receipt.get(key)
            parsed = _load_json(raw) if isinstance(raw, str) else raw
            return _as_str_list(parsed)
    return []


_RECEIPT_SCOPE_KEYS: tuple[str, ...] = (
    "sourceScope", "source_scope", "scope_ids", "scopeIds", "sources",
)


def receipt_visible(
    receipt: Mapping[str, Any],
    visible_ids: Collection[str],
) -> bool:
    """A merge receipt is visible only when endpoints and every scope are visible.

    Endpoint ids are checked unconditionally (a public candidate merged into a
    hidden survivor must not leak the survivor id). ``sourceScope`` is required
    under an active scope: absent/empty/unreadable provenance fails closed.
    """
    merged = receipt.get("merged_id")
    survivor = receipt.get("survivor_id")
    if not (
        isinstance(merged, str) and merged
        and isinstance(survivor, str) and survivor
    ):
        return False
    if not sources_visible([merged, survivor], visible_ids):
        return False
    if not any(key in receipt for key in _RECEIPT_SCOPE_KEYS):
        # Legacy receipts predate sourceScope: fail closed under an active scope.
        return False
    scope = receipt_scope_ids(receipt)
    if not scope:
        return False
    return sources_visible(scope, visible_ids)


def filter_merge_guard_fields(
    out: dict[str, Any],
    visible: frozenset[str],
) -> None:
    """Withhold hidden entity ids from never-merge guard fields (#17495)."""
    for key in ("prior_survivor_never_merge", "propagated_guard_ids"):
        if isinstance(out.get(key), list):
            out[key] = [
                gid for gid in out[key]
                if isinstance(gid, str) and gid in visible
            ]
    if isinstance(out.get("guard_partner_prior"), list):
        kept: list[dict[str, Any]] = []
        for entry in out["guard_partner_prior"]:
            if not isinstance(entry, Mapping):
                continue
            gid = entry.get("id")
            if not (isinstance(gid, str) and gid in visible):
                continue
            clean_entry = dict(entry)
            if isinstance(clean_entry.get("prior_never_merge_with"), list):
                clean_entry["prior_never_merge_with"] = [
                    g for g in clean_entry["prior_never_merge_with"]
                    if isinstance(g, str) and g in visible
                ]
            kept.append(clean_entry)
        out["guard_partner_prior"] = kept


def filter_scoped_merge_guard(
    guard: object,
    visible_ids: Collection[str],
) -> dict[str, Any] | None:
    """Filter a never-merge guard result for a scoped caller (#17495)."""
    if not isinstance(guard, Mapping):
        return None
    visible = (
        visible_ids if isinstance(visible_ids, frozenset)
        else frozenset(visible_ids)
    )
    out = dict(guard)
    if isinstance(out.get("pair"), list):
        out["pair"] = [
            gid for gid in out["pair"]
            if isinstance(gid, str) and gid in visible
        ]
    stored = out.get("never_merge_with")
    if isinstance(stored, Mapping):
        out["never_merge_with"] = {
            k: [g for g in (ids or []) if isinstance(g, str) and g in visible]
            for k, ids in stored.items()
            if isinstance(k, str) and k in visible
        }
    return out


def filter_scoped_merge_receipt(
    receipt: object,
    visible_ids: Collection[str],
    *,
    alias_sources: object = None,
    external_id_sources: object = None,
) -> dict[str, Any] | None:
    """Filter a merge receipt for a scoped caller (#17495).

    Requires both endpoints + sourceScope visible, then withholds aliases,
    external ids, dependents, guard fields and repointed-edge peers that are
    not visible (fail closed when their provenance is absent).
    """
    if not isinstance(receipt, Mapping):
        return None
    visible = visible_ids if isinstance(visible_ids, frozenset) else frozenset(visible_ids)
    if not receipt_visible(receipt, visible):
        return None
    out = dict(receipt)
    amap = alias_source_map(alias_sources) if alias_sources is not None else {}
    emap = (
        external_id_source_map(external_id_sources)
        if external_id_sources is not None else {}
    )
    if isinstance(out.get("added_aliases"), list):
        kept_aliases = []
        for alias in out["added_aliases"]:
            if not isinstance(alias, str):
                continue
            sv = amap.get(alias_key(alias))
            if sv and sources_visible(sv, visible):
                kept_aliases.append(alias)
        out["added_aliases"] = kept_aliases
    if isinstance(out.get("added_external_ids"), list):
        kept_ext = []
        for rec in out["added_external_ids"]:
            if not isinstance(rec, Mapping):
                continue
            provider, external_id = rec.get("provider"), rec.get("id")
            if not isinstance(provider, str) or not isinstance(external_id, str):
                continue
            sv = emap.get(_external_id_key(provider, external_id))
            if sv and sources_visible(sv, visible):
                kept_ext.append(dict(rec))
        out["added_external_ids"] = kept_ext
    out.pop("added_accepted_mentions", None)
    if isinstance(out.get("repointed_dependents"), list):
        out["repointed_dependents"] = [
            d for d in out["repointed_dependents"]
            if isinstance(d, str) and d in visible
        ]
    if isinstance(out.get("repointed_edges"), list):
        kept_edges = []
        for edge in out["repointed_edges"]:
            if not isinstance(edge, Mapping):
                continue
            peer = edge.get("peer_id")
            if not (isinstance(peer, str) and peer in visible):
                continue
            clean_edge = {k: v for k, v in edge.items() if k != "edge_props"}
            kept_edges.append(clean_edge)
        out["repointed_edges"] = kept_edges
    filter_merge_guard_fields(out, visible)
    for key in _RECEIPT_SCOPE_KEYS:
        out.pop(key, None)
    return out


def write_scope_ids_for_entity(
    graph: Any,
    *,
    label: str | None,
    node_id: str | None,
    source_url: str | None = None,
    source_urls: Sequence[str] | None = None,
) -> list[str]:
    """Resolve the source identities that anchor an entity's own write (#17495)."""
    ids: set[str] = set()
    urls: list[str] = []
    if source_url:
        urls.append(source_url)
    if source_urls:
        for u in source_urls:
            if isinstance(u, str) and u:
                urls.append(u)
    for source_url in urls:
        resolved = False
        try:
            rows = graph.ro_query(
                "MATCH (s:Source) WHERE s.url = $u OR s.id = $u "
                "RETURN coalesce(s.id, s.eventId, s.url), s.url",
                params={"u": source_url},
            ).result_set
        except Exception:
            return []
        for row in rows or ():
            for val in row:
                if isinstance(val, str) and val:
                    ids.add(val)
                    resolved = True
        if not resolved:
            # The source node does not exist yet: fail closed (no provenance
            # claimed for an unverified source identity).
            return []
    if label and node_id:
        neighbours = collect_entity_scope_ids(graph, label=label, node_id=node_id)
        if not neighbours:
            # collect_entity_scope_ids returns [] on a provenance-read error
            # (and on success always includes node_id): fail closed rather than
            # backfilling the visible entity id (#17495).
            return []
        ids.update(neighbours)
    if node_id:
        ids.add(str(node_id))
    return sorted(ids)


def stamp_entity_provenance_props(
    graph: Any,
    *,
    label: str | None,
    node_id: str | None,
    props: Mapping[str, Any],
    existing_props: Mapping[str, Any] | None = None,
    source_url: str | None = None,
    source_urls: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Stamp alias/external-id/canonical provenance on an entity write.

    Preserves stored provenance for already-known entries; new entries take the
    entity's current source scope (or the entity id when it has no source
    link yet). Server-side internal merge writers bypass this by entering
    ``internal_entity_provenance_write_scope`` and providing explicit maps.
    """
    out = dict(props)
    existing = dict(existing_props or {})
    _alias_ext_pending = (
        ("aliases" in out or "externalIds" in out)
        and ALIAS_SOURCE_PROP not in out and EXTERNAL_ID_SOURCE_PROP not in out
    )
    _sys = (
        out.get("canonicalSystem") or out.get("canonical_system")
        or existing.get("canonicalSystem") or existing.get("canonical_system")
    )
    _ext = (
        out.get("externalId") or out.get("external_id")
        or existing.get("externalId") or existing.get("external_id")
    )
    _canonical_pending = bool(
        any(k in out for k in CANONICAL_BINDING_PROPS)
        and isinstance(_sys, str) and _sys.strip()
        and isinstance(_ext, str) and _ext.strip()
        and CANONICAL_SOURCE_PROP not in out
    )
    if not _alias_ext_pending and not _canonical_pending:
        return out
    existing_alias_map = alias_source_map(existing.get(ALIAS_SOURCE_PROP))
    existing_ext_map = external_id_source_map(existing.get(EXTERNAL_ID_SOURCE_PROP))
    # Preserve absence of provenance: an entry that already exists without a
    # recorded source must stay withheld under an active scope rather than be
    # backfilled with the entity's current (possibly public) neighbours (#17495).
    _raw_existing_aliases = existing.get("aliases")
    if isinstance(_raw_existing_aliases, str):
        _raw_existing_aliases = [_raw_existing_aliases]
    existing_alias_keys = {
        alias_key(a) for a in (_raw_existing_aliases or [])
        if isinstance(a, str) and a
    } if isinstance(_raw_existing_aliases, (list, tuple, set, frozenset)) else set()
    _raw_existing_ext = (
        _load_json(existing.get("externalIds"))
        if isinstance(existing.get("externalIds"), str)
        else existing.get("externalIds")
    )
    existing_ext_keys = {
        _external_id_key(r.get("provider"), r.get("id"))
        for r in (_raw_existing_ext or [])
        if isinstance(r, Mapping)
        and isinstance(r.get("provider"), str) and isinstance(r.get("id"), str)
    } if isinstance(_raw_existing_ext, (list, tuple)) else set()
    scope_ids = write_scope_ids_for_entity(
        graph, label=label, node_id=node_id, source_url=source_url,
        source_urls=source_urls,
    )
    if _alias_ext_pending and "aliases" in out:
        raw_aliases = out.get("aliases")
        if isinstance(raw_aliases, str):
            aliases = [raw_aliases] if raw_aliases else []
        elif isinstance(raw_aliases, (list, tuple, set, frozenset)):
            aliases = [a for a in raw_aliases if isinstance(a, str) and a]
        else:
            aliases = []
        updates: dict[str, list[str]] = {}
        for alias in aliases:
            _ak = alias_key(alias)
            if _ak not in existing_alias_map and _ak not in existing_alias_keys:
                updates.setdefault(alias, scope_ids)
        merged = merge_alias_source_map(existing.get(ALIAS_SOURCE_PROP), updates)
        keep = {alias_key(a) for a in aliases}
        merged = [r for r in merged if alias_key(r.get("alias")) in keep]
        if merged:
            out[ALIAS_SOURCE_PROP] = encode_alias_sources(merged)
        else:
            out.pop(ALIAS_SOURCE_PROP, None)
    if _alias_ext_pending and "externalIds" in out:
        raw_ext = out.get("externalIds")
        parsed_ext = _load_json(raw_ext) if isinstance(raw_ext, str) else raw_ext
        records = (
            [dict(r) for r in parsed_ext if isinstance(r, Mapping)]
            if isinstance(parsed_ext, list) else []
        )
        updates_ext: dict[tuple[str, str], list[str]] = {}
        for rec in records:
            provider, external_id = rec.get("provider"), rec.get("id")
            if not isinstance(provider, str) or not isinstance(external_id, str):
                continue
            key = _external_id_key(provider, external_id)
            if key not in existing_ext_map and key not in existing_ext_keys:
                updates_ext.setdefault((provider, external_id), scope_ids)
        merged_ext = merge_external_id_source_map(
            existing.get(EXTERNAL_ID_SOURCE_PROP), updates_ext)
        keep_ext = {
            _external_id_key(r.get("provider"), r.get("id")) for r in records
        }
        merged_ext = [
            r for r in merged_ext
            if _external_id_key(r.get("provider"), r.get("id")) in keep_ext
        ]
        if merged_ext:
            out[EXTERNAL_ID_SOURCE_PROP] = encode_external_id_sources(merged_ext)
        else:
            out.pop(EXTERNAL_ID_SOURCE_PROP, None)
    if _canonical_pending:
        system = str(_sys).strip()
        external_id = str(_ext).strip()
        key = _canonical_source_key(system, external_id)
        existing_canon = canonical_source_map(existing.get(CANONICAL_SOURCE_PROP))
        prior_sys = existing.get("canonicalSystem") or existing.get("canonical_system")
        prior_ext = existing.get("externalId") or existing.get("external_id")
        prior_same = (
            isinstance(prior_sys, str) and prior_sys.strip()
            and isinstance(prior_ext, str) and prior_ext.strip()
            and _canonical_source_key(prior_sys, prior_ext) == key
        )
        if key in existing_canon:
            sources = existing_canon[key]
        elif prior_same:
            # Preserve absence of provenance: never backfill a legacy binding
            # even when canonicalSources exists for another/stale key.
            sources = []
        else:
            sources = scope_ids
        if sources:
            out[CANONICAL_SOURCE_PROP] = encode_canonical_sources([
                {"system": system, "id": external_id, "sources": sources},
            ])
        else:
            out.pop(CANONICAL_SOURCE_PROP, None)
    return out


def _filter_aliases(out: dict[str, Any], visible: frozenset[str]) -> None:
    if "aliases" not in out:
        # A payload carrying only the derived mirror has no per-alias
        # provenance to consult: fail closed and withhold the mirror (#17495).
        out.pop("_aliasText", None)
        return
    raw_aliases = out.get("aliases")
    if isinstance(raw_aliases, str):
        aliases = [raw_aliases] if raw_aliases else []
    elif isinstance(raw_aliases, (list, tuple, set, frozenset)):
        aliases = [a for a in raw_aliases if isinstance(a, str) and a]
    else:
        aliases = []
    source_map = alias_source_map(out.get(ALIAS_SOURCE_PROP))
    kept: list[str] = []
    for alias in aliases:
        prov = source_map.get(_alias_key(alias))
        if prov and sources_visible(prov, visible):
            kept.append(alias)
    out["aliases"] = kept
    if "_aliasText" in out:
        if kept:
            out["_aliasText"] = " ".join(kept)
        else:
            out.pop("_aliasText", None)


def _filter_external_ids(out: dict[str, Any], visible: frozenset[str]) -> None:
    if "externalIds" not in out:
        return
    raw = out.get("externalIds")
    parsed = _load_json(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, list):
        out.pop("externalIds", None)
        return
    source_map = external_id_source_map(out.get(EXTERNAL_ID_SOURCE_PROP))
    kept: list[Any] = []
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        provider = item.get("provider")
        external_id = item.get("id")
        if not isinstance(provider, str) or not isinstance(external_id, str):
            continue
        prov = source_map.get(_external_id_key(provider, external_id))
        if prov and sources_visible(prov, visible):
            kept.append(dict(item))
    if kept:
        out["externalIds"] = kept
    else:
        out.pop("externalIds", None)


def _filter_merge_records(out: dict[str, Any], visible: frozenset[str]) -> None:
    alias_srcs = out.get(ALIAS_SOURCE_PROP)
    ext_srcs = out.get(EXTERNAL_ID_SOURCE_PROP)
    for key in _MERGE_HISTORY_PROPS:
        if key not in out:
            continue
        parsed = _load_json(out.get(key))
        if not isinstance(parsed, list):
            out.pop(key, None)
            continue
        kept = []
        for rec in parsed:
            filtered = filter_scoped_merge_receipt(
                rec, visible, alias_sources=alias_srcs,
                external_id_sources=ext_srcs,
            )
            if filtered is not None:
                kept.append(filtered)
        if kept:
            out[key] = _json_scalar(kept)
        else:
            out.pop(key, None)
    for key in _MERGE_RECEIPT_PROPS:
        if key not in out:
            continue
        parsed = _load_json(out.get(key))
        filtered = filter_scoped_merge_receipt(
            parsed, visible, alias_sources=alias_srcs,
            external_id_sources=ext_srcs,
        )
        if filtered is not None:
            out[key] = _json_scalar(filtered)
        else:
            out.pop(key, None)


def _filter_identity_refs(out: dict[str, Any], visible: frozenset[str]) -> None:
    def _visible_id(value: object) -> bool:
        return isinstance(value, str) and value in visible

    for key in (
        "resolved_from", "resolvedFrom", "mergedInto", "merged_into",
        "supersededBy", "superseded_by",
    ):
        if key in out and out.get(key) is not None and not _visible_id(out.get(key)):
            out.pop(key, None)
    for _dk in ("dedup_target_id", "dedupTargetId"):
        if (_dk in out and out.get(_dk) is not None
                and not _visible_id(out.get(_dk))):
            out.pop(_dk, None)
    for _tk in ("temporal_target_id", "temporalTargetId"):
        if (_tk in out and out.get(_tk) is not None
                and not _visible_id(out.get(_tk))):
            out.pop(_tk, None)
    for _lk in (
        "temporal_target_ids", "temporalTargetIds",
        "dedup_target_ids", "dedupTargetIds",
    ):
        if _lk not in out:
            continue
        _raw = out.get(_lk)
        if isinstance(_raw, (list, tuple, set, frozenset)):
            _kept = [t for t in _raw if _visible_id(t)]
            if _kept:
                out[_lk] = _kept
            else:
                out.pop(_lk, None)
        else:
            out.pop(_lk, None)
    # Review state and candidate metadata name a hidden merge/reject/temporal
    # pair even when its target ref is withheld: fail closed under an active
    # scope (#17495).
    for _mk in (
        "dedup_reviewed", "temporal_reviewed", "reviewed",
        "dedup_candidate", "dedup_method", "dedup_similarity",
        "temporal_candidate", "temporal_replacement",
        "acceptedMentionKinds", "accepted_mention_kinds",
    ):
        out.pop(_mk, None)
    if "dedup_rejected_targets" in out:
        raw = out.get("dedup_rejected_targets")
        if isinstance(raw, (list, tuple, set, frozenset)):
            kept = [t for t in raw if _visible_id(t)]
            if kept:
                out["dedup_rejected_targets"] = kept
            else:
                out.pop("dedup_rejected_targets", None)
        else:
            out.pop("dedup_rejected_targets", None)
    for _nmk in ("never_merge_with", "neverMergeWith"):
        if _nmk not in out:
            continue
        raw = out.get(_nmk)
        if isinstance(raw, str):
            parsed = _load_json(raw)
            raw = parsed if isinstance(parsed, list) else []
        if isinstance(raw, (list, tuple, set, frozenset)):
            kept = [
                (t if isinstance(t, str) else str(t))
                for t in raw
                if t is not None and _visible_id(t if isinstance(t, str) else str(t))
            ]
            if kept:
                out[_nmk] = kept
            else:
                out.pop(_nmk, None)
        else:
            out.pop(_nmk, None)


_CANONICAL_SPECIFIC_PROPS: tuple[str, ...] = (
    "canonicalSystem", "canonical_system",
    "lastSyncedAt", "last_synced_at",
    "officialState", "official_state",
    "propertyAuthority", "canonicalFieldSchema", "driftHealthCards",
)


_CANONICAL_PAIRED_SPELLINGS: tuple[tuple[str, str, bool], ...] = (
    ("canonicalSystem", "canonical_system", True),
    ("externalId", "external_id", False),
    ("lastSyncedAt", "last_synced_at", False),
    ("officialState", "official_state", False),
)


def _canonical_paired_conflict(out: Mapping[str, Any]) -> bool:
    for camel, snake, casefold in _CANONICAL_PAIRED_SPELLINGS:
        vals = []
        for key in (camel, snake):
            if key in out and out.get(key) is not None:
                raw = str(out.get(key)).strip()
                vals.append(raw.lower() if casefold else raw)
        if len(vals) > 1 and len(set(vals)) > 1:
            return True
    return False


def _filter_canonical_binding(out: dict[str, Any], visible: frozenset[str]) -> None:
    if _canonical_paired_conflict(out):
        for key in CANONICAL_BINDING_PROPS:
            out.pop(key, None)
        out.pop(CANONICAL_SOURCE_PROP, None)
        return
    if not any(k in out for k in _CANONICAL_SPECIFIC_PROPS):
        # Scalar externalId is a canonical binding coordinate: require visible
        # provenance for it (fail closed when absent/empty/unparseable).
        ext_keys = [k for k in ("externalId", "external_id") if k in out]
        if ext_keys:
            ext_val = out.get("externalId") or out.get("external_id")
            cmap = canonical_source_map(out.get(CANONICAL_SOURCE_PROP))
            matching = [
                srcs for (_sys, eid), srcs in cmap.items()
                if eid == str(ext_val)
            ]
            if not any(sources_visible(sv, visible) for sv in matching):
                for k in ext_keys:
                    out.pop(k, None)
        out.pop(CANONICAL_SOURCE_PROP, None)
        return
    if not any(k in out for k in CANONICAL_BINDING_PROPS):
        out.pop(CANONICAL_SOURCE_PROP, None)
        return
    system = out.get("canonicalSystem") or out.get("canonical_system")
    external_id = out.get("externalId") or out.get("external_id")
    sources: list[str] = []
    if (isinstance(system, str) and system.strip()
            and isinstance(external_id, str) and external_id.strip()):
        sources = canonical_source_map(out.get(CANONICAL_SOURCE_PROP)).get(
            _canonical_source_key(system, external_id), [],
        )
    if not (sources and sources_visible(sources, visible)):
        for key in CANONICAL_BINDING_PROPS:
            out.pop(key, None)
        out.pop(CANONICAL_SOURCE_PROP, None)
        return
    cards_raw = out.get("driftHealthCards")
    if cards_raw is not None:
        parsed_cards = _load_json(cards_raw)
        kept_cards: list[dict[str, Any]] = []
        if isinstance(parsed_cards, list):
            for card in parsed_cards:
                if not isinstance(card, Mapping):
                    continue
                eid = card.get("entity_id")
                if not (isinstance(eid, str) and eid and eid in visible):
                    continue
                cext = card.get("external_id")
                if not (isinstance(cext, str) and cext
                        and cext == str(external_id)):
                    continue
                csys = card.get("system")
                if not (isinstance(csys, str) and csys.strip()
                        and csys.strip().lower() == str(system).strip().lower()):
                    continue
                kept_cards.append(dict(card))
        if kept_cards:
            out["driftHealthCards"] = _json_scalar(kept_cards)
        else:
            out.pop("driftHealthCards", None)


_ENTITY_SHAPE_KEYS = (
    "aliasSources", "externalIdSources", "alias_sources",
    "external_id_sources", "aliases", "externalIds",
    "acceptedMentionKinds", "accepted_mention_kinds",
    "merge_history", "mergeHistory", "_mergeHistory",
    "merge_receipt", "mergeReceipt", "_mergeReceipt",
    "canonical_name", "objectKind", "subjectKind",
    "resolved_from", "resolvedFrom", "superseded_by", "supersededBy",
    "dedup_reviewed", "dedup_target_id", "dedup_rejected_targets",
    "temporal_target_id", "temporal_target_ids", "temporal_reviewed",
    "never_merge_with", *CANONICAL_BINDING_PROPS, CANONICAL_SOURCE_PROP,
)
_NON_ENTITY_SHAPE_KEYS = (
    "pointKind", "eventKind", "sourceKind", "documentKind", "op_type",
    "is_operator", "session_id", "sessionId", "content",
)


def looks_like_entity_payload(row: Mapping[str, Any]) -> bool:
    # Entity identity keys win over non-entity shape keys: a hybrid row that
    # carries both (e.g. legacy `content`/`sourceKind` beside `aliases`) must
    # still be treated as an entity and filtered fail-closed (#17495).
    if any(k in row for k in _ENTITY_SHAPE_KEYS):
        return True
    if any(k in row for k in _NON_ENTITY_SHAPE_KEYS):
        return False
    return "name" in row and "id" in row


def filter_scoped_entity_payload(
    row: dict[str, Any],
    *,
    visible_ids: Collection[str] | None = None,
    entity: bool | None = None,
) -> dict[str, Any]:
    """Strip provenance metadata and, when scoped, withhold private source entries.

    With no active visibility scope the payload is unchanged apart from the
    internal provenance bookkeeping properties (which never belong on a read
    surface).  Under an active scope, every alias / external id / merge receipt
    whose provenance is absent or names a non-visible source is withheld
    (fail closed).  ``entity`` overrides the payload-shape check where the
    caller already knows the row is an entity.
    """
    if not isinstance(row, dict):
        return row
    out = dict(row)
    # No shape-key gate: a hybrid payload (e.g. entity provenance fields beside
    # `content`/`sourceKind`) must not fail open (#17495). The filter is a
    # no-op when none of the identity fields are present.
    if not any(
        key in out
        for key in (
            "aliases", "externalIds", "_aliasText",
            "acceptedMentionKinds", "accepted_mention_kinds",
            *_MERGE_HISTORY_PROPS, *_MERGE_RECEIPT_PROPS,
            "resolved_from", "resolvedFrom", "mergedInto", "merged_into",
            "supersededBy", "superseded_by",
            "dedup_target_id", "dedupTargetId",
            "dedup_target_ids", "dedupTargetIds",
            "never_merge_with", "neverMergeWith",
            "dedup_rejected_targets", "dedup_reviewed",
            "dedup_candidate", "dedup_method", "dedup_similarity",
            "temporal_target_id", "temporalTargetId",
            "temporal_target_ids", "temporalTargetIds",
            "temporal_reviewed", "temporal_candidate",
            "temporal_replacement", "reviewed", "never_merge_with",
            *CANONICAL_BINDING_PROPS,
            *ENTITY_PROVENANCE_PROPS,
        )
    ):
        return out
    try:
        from .ep_visibility import resolve_visible_ids
        visible = resolve_visible_ids(
            frozenset(visible_ids) if visible_ids is not None else None
        )
    except Exception:
        visible = frozenset()
    if visible is not None:
        if not isinstance(visible, frozenset):
            visible = frozenset(visible)
        _filter_aliases(out, visible)
        _filter_external_ids(out, visible)
        _filter_merge_records(out, visible)
        _filter_identity_refs(out, visible)
        _filter_canonical_binding(out, visible)
    for key in ENTITY_PROVENANCE_PROPS:
        out.pop(key, None)
    return out


def _resolve_scope_node_gid(
    graph: Any, *, label: str, node_id: str,
) -> int | None:
    """Resolve the exact node by primary id, then label secondary key."""
    secondary = {"Event": ("eventId",), "Source": ("url",)}.get(label, ())
    for key in ("id", *secondary):
        try:
            rows = graph.ro_query(
                f"MATCH (n:{label} {{{key}: $nid}}) RETURN id(n) LIMIT 1",
                params={"nid": node_id},
            ).result_set
        except Exception:
            return None
        if rows and rows[0] and rows[0][0] is not None:
            try:
                return int(rows[0][0])
            except (TypeError, ValueError):
                return None
    return None


def collect_entity_scope_ids(
    graph: Any,
    *,
    label: str | None,
    node_id: str | None,
    extra_props: Mapping[str, Any] | None = None,
) -> list[str]:
    """Collect the source identities that anchor an entity's identity provenance.

    Returns an empty list when the provenance cannot be read — fail closed: a
    caller-visibility scope will then withhold every contributed entry rather
    than expose one whose origin is unknown.
    """
    ids: set[str] = set()
    props = extra_props or {}
    for key in _SCOPE_ID_PROP_KEYS:
        if key in props:
            for src in _as_str_list(props.get(key)):
                ids.add(src)
    if not node_id:
        return sorted(ids)
    if not label:
        return sorted(ids)
    rel_list = ", ".join(f"'{r}'" for r in _PROVENANCE_REL_TYPES)
    gid = _resolve_scope_node_gid(graph, label=label, node_id=node_id)
    if gid is not None:
        self_q = "MATCH (n) WHERE id(n) = $gid RETURN n.id, n.url, n.eventId"
        rel_q = (
            f"MATCH (n)-[r]-(m) WHERE id(n) = $gid "
            f"AND (m:Source OR m:Document OR m:Session OR type(r) IN [{rel_list}]) "
            "RETURN DISTINCT coalesce(m.id, m.eventId, m.url)"
        )
        extract_q = (
            "MATCH (n)<-[r]-(m) WHERE id(n) = $gid "
            "AND m.extractedFrom IS NOT NULL RETURN DISTINCT m.extractedFrom"
        )
        chain_q = (
            "MATCH (n)-[r]-(m)-[:extractedFrom]-(s:Source) "
            "WHERE id(n) = $gid RETURN DISTINCT coalesce(s.id, s.eventId, s.url)"
        )
        params: dict[str, Any] = {"gid": gid}
    else:
        nmatch = (
            f"MATCH (n:{label}) "
            "WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid)"
        )
        self_q = nmatch + " RETURN n.id, n.url, n.eventId"
        rel_q = (
            f"MATCH (n:{label})-[r]-(m) "
            "WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
            f"AND (m:Source OR m:Document OR m:Session OR type(r) IN [{rel_list}]) "
            "RETURN DISTINCT coalesce(m.id, m.eventId, m.url)"
        )
        extract_q = (
            f"MATCH (n:{label})<-[r]-(m) "
            "WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
            "AND m.extractedFrom IS NOT NULL RETURN DISTINCT m.extractedFrom"
        )
        chain_q = (
            f"MATCH (n:{label})-[r]-(m)-[:extractedFrom]-(s:Source) "
            "WHERE (n.id = $nid OR n.eventId = $nid OR n.url = $nid) "
            "RETURN DISTINCT coalesce(s.id, s.eventId, s.url)"
        )
        params = {"nid": node_id}
    try:
        for row in graph.ro_query(self_q, params=params).result_set or ():
            for val in row or ():
                if isinstance(val, str) and val:
                    ids.add(val)
        for row in graph.ro_query(rel_q, params=params).result_set or ():
            if row and isinstance(row[0], str) and row[0]:
                ids.add(row[0])
    except Exception:
        return []
    # Extraction links the contributing source to the entity through a Point
    # (`(Point)-[:aboutObject]->(entity)` and `(Point)-[:extractedFrom]->(Source)`),
    # not a direct entity-Source edge. Follow that chain so a private capture's
    # alias/externalId enrichment is attributed to the real source (#17495).
    try:
        for row in graph.ro_query(extract_q, params=params).result_set or ():
            if row and isinstance(row[0], str) and row[0]:
                ids.add(row[0])
        for row in graph.ro_query(chain_q, params=params).result_set or ():
            if row and isinstance(row[0], str) and row[0]:
                ids.add(row[0])
    except Exception:
        return []
    # The entity itself is part of its own provenance: a hidden candidate can
    # never contribute visible identity entries to a shared survivor.
    ids.add(str(node_id))
    return sorted(ids)


def filter_hold_record(
    record: Mapping[str, Any],
    *,
    visible_ids: Collection[str] | None = None,
) -> bool:
    """Whether a held/disambiguation record is visible under an active scope."""
    if visible_ids is None:
        return True
    visible = visible_ids if isinstance(visible_ids, frozenset) else frozenset(visible_ids)
    scope = record.get("scope_ids")
    if scope is None:
        scope = record.get("scopeIds")
    if scope is None:
        scope = record.get("sources")
    return sources_visible(scope, visible)
