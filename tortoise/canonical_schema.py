"""Immutable external field-ID schema reconciliation + Drift Health Cards (#17489).

Implements the D4 Option F Wave 1/2A contract for canonical systems of record:

  - **Immutable external field IDs** are the identity of a synced property.
    Display-label renames do not break the binding (the field keeps syncing
    under its stable ID) and emit a low-severity ``field_renamed`` health card.
  - **Breaking schema drift** — an upstream field ID removed, a new field ID
    introduced, or a value type changed — emits a Drift Health Card while the
    remaining fields continue syncing normally (partial-sync survival; a
    dropped field keeps its last known value rather than deleting user state).
  - **Per-property authority bindings** (§3.2): each canonical property names
    its source system + immutable field ID. Two providers claiming unqualified
    authority over the same property is reported as ``unresolved`` — never
    decided by arrival order.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "CanonicalField",
    "apply_canonical_sync",
    "build_canonical_props",
    "build_property_authority",
    "decode_json_prop",
    "merge_property_authority",
    "normalize_field",
    "read_entity_props",
    "reconcile_canonical_sync",
    "unresolved_authority_properties",
]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def decode_json_prop(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return default
        try:
            return json.loads(text)
        except ValueError:
            return default
    return default


def _encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _system_key(value: Any) -> str:
    """Case-insensitive provider identity (display casing is preserved)."""
    return str(value or "").strip().casefold()


@dataclass(frozen=True)
class CanonicalField:
    """One externally synced field, keyed by its immutable external field ID."""

    field_id: str
    label: str
    value: Any = None
    value_type: str | None = None
    canonical_property: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id,
            "label": self.label,
            "value": self.value,
            "value_type": self.value_type,
            "canonical_property": self.canonical_property,
        }


def normalize_field(field: Any) -> CanonicalField:
    """Accept a ``CanonicalField`` or mapping with immutable field-id spellings."""
    if isinstance(field, CanonicalField):
        if not field.field_id.strip():
            raise ValueError("canonical field requires a non-empty immutable field_id")
        return field
    if isinstance(field, Mapping):
        field_id = (
            field.get("field_id")
            or field.get("fieldId")
            or field.get("id")
            or field.get("key")
        )
        label = field.get("label") or field.get("label_name") or field.get("name") or field_id
        if not isinstance(field_id, str) or not field_id.strip():
            # A label alone is NOT an immutable identity — synthesize a
            # deterministic legacy marker rather than silently treating the
            # mutable label as an ID.
            if isinstance(label, str) and label.strip():
                field_id = f"legacy:{label.strip().lower()}"
            else:
                raise ValueError("canonical field requires a field_id or label")
        return CanonicalField(
            field_id=str(field_id).strip(),
            label=str(label or field_id).strip(),
            value=field.get("value"),
            value_type=field.get("value_type") or field.get("valueType") or field.get("type"),
            canonical_property=(
                field.get("canonical_property")
                or field.get("canonicalProperty")
                or field.get("property")
            ),
        )
    raise TypeError(f"unsupported canonical field shape: {type(field).__name__}")


def build_property_authority(
    system: str,
    fields: Sequence[Any],
) -> dict[str, dict[str, Any]]:
    """Build the per-property authority map for one system's synced fields."""
    system_name = str(system or "").strip()
    out: dict[str, dict[str, Any]] = {}
    for raw in fields:
        fld = normalize_field(raw)
        prop = str(fld.canonical_property or fld.label or fld.field_id).strip()
        if not prop:
            continue
        out[prop] = {
            "authority": system_name,
            "system": system_name,
            "fieldId": fld.field_id,
            "label": fld.label,
            "type": fld.value_type,
        }
    return out


def merge_property_authority(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Merge two authority maps, recording conflicts as unresolved (§3.2).

    Arrival order never decides authority: a second system binding the same
    property retains the prior owner and marks the entry ``conflict: true`` /
    ``unresolved: true`` with every candidate listed.
    """
    merged: dict[str, dict[str, Any]] = {}
    for source in (existing or {}, incoming or {}):
        if isinstance(source, str):
            source = decode_json_prop(source, {}) or {}
        if not isinstance(source, Mapping):
            continue
        for prop, raw_entry in source.items():
            entry = dict(raw_entry) if isinstance(raw_entry, Mapping) else {}
            owner = str(entry.get("authority") or entry.get("system") or "").strip()
            if prop not in merged:
                merged[prop] = entry
                continue
            prior = merged[prop]
            prior_owner = str(prior.get("authority") or prior.get("system") or "").strip()
            same_field = (
                _system_key(prior_owner) == _system_key(owner)
                and str(prior.get("fieldId") or "") == str(entry.get("fieldId") or "")
            )
            if same_field:
                # Same system + same immutable field: update label/type metadata.
                prior.update(entry)
                continue
            # Distinct providers (or distinct immutable fields) both claim the
            # property: keep the prior owner entry but mark unresolved with
            # every candidate, never silently overwritten by arrival order.
            # Snapshot the prior entry (without candidates) so the candidate
            # list never holds a reference to the dict that contains it.
            prior_snapshot = {
                k: v for k, v in prior.items() if k != "candidates"
            }
            candidates = [
                dict(c) if isinstance(c, Mapping) else c
                for c in (prior.get("candidates") or [prior_snapshot])
            ]
            entry_snapshot = dict(entry)
            already = any(
                isinstance(c, Mapping)
                and _system_key(c.get("authority") or c.get("system")) == _system_key(owner)
                and str(c.get("fieldId") or "") == str(entry_snapshot.get("fieldId") or "")
                for c in candidates
            )
            if not already:
                candidates.append(entry_snapshot)
            prior["conflict"] = True
            prior["unresolved"] = True
            prior["candidates"] = candidates
            merged[prop] = prior
    return merged


def unresolved_authority_properties(authority: Mapping[str, Any] | None) -> list[str]:
    parsed = decode_json_prop(authority, {}) if not isinstance(authority, Mapping) else authority
    if not isinstance(parsed, Mapping):
        return []
    return sorted(
        str(prop)
        for prop, entry in parsed.items()
        if isinstance(entry, Mapping) and (entry.get("unresolved") or entry.get("conflict"))
    )


def reconcile_canonical_sync(
    previous_props: Mapping[str, Any] | None,
    fields: Sequence[Any],
    *,
    system: str,
    external_id: str,
    synced_at: str | None = None,
    entity_id: str | None = None,
    official_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reconcile an incoming sync against the stored immutable-field schema.

    Pure function (no graph writes). Returns the updates to persist plus the
    new Drift Health Cards and per-field disposition:

      - missing field IDs are marked ``dropped`` and their previous official
        values are preserved (partial-sync survival);
      - same field ID with a changed label is a benign ``field_renamed``;
      - new field IDs are ``added``; changed value types are ``type_changed``
        and the violating value is discarded while other fields still sync.
    """
    prev = dict(previous_props or {})
    sys_name = str(system or "").strip()
    sys_key = _system_key(sys_name)
    detected_at = synced_at or _now_iso()
    previous_schema_raw = decode_json_prop(prev.get("canonicalFieldSchema"), {}) or {}
    previous_schema = (
        dict(previous_schema_raw) if isinstance(previous_schema_raw, Mapping) else {}
    )
    raw_official = prev.get("officialState")
    previous_official = (
        decode_json_prop(raw_official, None)
        if raw_official is not None
        else None
    )
    if (
        previous_official is None
        and isinstance(raw_official, str)
        and raw_official.strip()
        and raw_official.strip().lower() not in ("null", "none")
    ):
        # Plain scalar Official State (``officialState="Negotiation"``) is a
        # supported shape; preserve it rather than dropping it.
        previous_official = raw_official.strip()

    incoming: dict[str, CanonicalField] = {}
    for raw in fields:
        fld = normalize_field(raw)
        incoming[fld.field_id] = fld

    schema: dict[str, dict[str, Any]] = {
        str(k): dict(v) for k, v in previous_schema.items() if isinstance(v, Mapping)
    }

    if not isinstance(previous_official, Mapping):
        prior_raw = previous_official
        if isinstance(prior_raw, str):
            # Lift a scalar string into the property the prior schema binds to
            # (usually "stage"/"status") so partial sync keeps it beside new
            # fields instead of discarding the prior Official State.
            props_order: list[str] = []
            for meta in schema.values():
                prop_name = meta.get("canonicalProperty")
                if isinstance(prop_name, str) and prop_name and prop_name not in props_order:
                    props_order.append(prop_name)
            if len(props_order) == 1:
                key = props_order[0]
            elif "status" in props_order:
                key = "status"
            elif "state" in props_order:
                key = "state"
            elif "stage" in props_order:
                key = "stage"
            elif props_order:
                key = props_order[0]
            else:
                key = "status"
            previous_official = {key: prior_raw}
        elif isinstance(prior_raw, list):
            props_order = []
            for meta in schema.values():
                prop_name = meta.get("canonicalProperty")
                if isinstance(prop_name, str) and prop_name and prop_name not in props_order:
                    props_order.append(prop_name)
            key = props_order[0] if props_order else "value"
            previous_official = {key: prior_raw}
        else:
            # Never seed from the incoming official_state: a type-changed
            # field's violating value must be discarded even when there was no
            # prior state.
            previous_official = {}

    prior_authority_raw = decode_json_prop(prev.get("propertyAuthority"), {}) or {}
    prior_authority: Mapping[str, Any] = (
        prior_authority_raw if isinstance(prior_authority_raw, Mapping) else {}
    )

    def _meta_system(meta: Mapping[str, Any]) -> str:
        owner = str(meta.get("system") or "").strip()
        if owner:
            return owner
        prop = str(meta.get("canonicalProperty") or "").strip()
        auth = prior_authority.get(prop) if prop else None
        if isinstance(auth, Mapping):
            return str(auth.get("authority") or auth.get("system") or "").strip()
        return ""

    def _schema_key(field_id: str) -> str:
        meta = schema.get(field_id)
        if meta is not None:
            owner_key = _system_key(_meta_system(meta))
            if not owner_key or owner_key == sys_key:
                return field_id
            # Plain key belongs to another provider: reuse an existing
            # namespaced entry for this provider/field if present.
            for key, entry in schema.items():
                if (
                    key != field_id
                    and str(entry.get("fieldId") or key) == field_id
                    and _system_key(_meta_system(entry)) == sys_key
                ):
                    return key
            return f"{sys_key}:{field_id}"
        # No plain entry: reuse a namespaced entry for this provider/field
        # (e.g. created under a different surface casing).
        for key, entry in schema.items():
            if (
                str(entry.get("fieldId") or key) == field_id
                and _system_key(_meta_system(entry)) == sys_key
            ):
                return key
        return field_id

    def _foreign_authority(prop: str) -> bool:
        entry = prior_authority.get(prop)
        if not isinstance(entry, Mapping):
            return False
        owner = str(entry.get("authority") or entry.get("system") or "").strip()
        return bool(owner) and _system_key(owner) != sys_key

    merged_official: dict[str, Any] = dict(previous_official)
    synced_properties: dict[str, Any] = {}
    resolved_props: dict[str, str] = {}
    discarded_props: set[str] = set()
    dropped_props: set[str] = set()
    events: list[dict[str, Any]] = []

    # Dropped fields: present in THIS system's schema but absent from this
    # partial sync. Another provider's fields are never dropped by our sync.
    for key, meta in list(schema.items()):
        meta_system = _system_key(_meta_system(meta))
        if meta_system and meta_system != sys_key:
            continue
        field_id = str(meta.get("fieldId") or key)
        if field_id not in incoming:
            dropped_prop = str(meta.get("canonicalProperty") or "").strip()
            if dropped_prop:
                dropped_props.add(dropped_prop)
            if meta.get("status") != "dropped":
                meta["status"] = "dropped"
                meta["droppedAt"] = detected_at
                events.append({
                    "kind": "field_dropped",
                    "severity": "warning",
                    "field_id": field_id,
                    "label": meta.get("label"),
                    "previous_label": meta.get("label"),
                    "detail": (
                        "Upstream field disappeared from the sync; last known value "
                        "preserved (partial-sync survival)."
                    ),
                })
        elif field_id in incoming:
            meta["status"] = "active"

    # Resolve each incoming field's canonical property first so two fields in
    # the SAME sync claiming one property are detected BEFORE any value write
    # (never arrival-order decided in officialState).
    conflicting_props: set[str] = set()
    _claims: dict[str, list[str]] = {}
    for field_id, fld in incoming.items():
        schema_key = _schema_key(field_id)
        prior_meta = schema.get(schema_key)
        prop = str(
            (prior_meta or {}).get("canonicalProperty")
            or fld.canonical_property
            or fld.label
            or field_id
        )
        resolved_props[field_id] = prop
        _claims.setdefault(prop, []).append(field_id)
    conflicting_props = {p for p, ids in _claims.items() if len(ids) > 1}

    incoming_authority: dict[str, dict[str, Any]] = {}
    for field_id, fld in incoming.items():
        prop = resolved_props[field_id]
        entry = {
            "authority": str(system or "").strip(),
            "system": str(system or "").strip(),
            "fieldId": field_id,
            "label": fld.label,
            "type": fld.value_type,
        }
        if prop in incoming_authority:
            # Two immutable fields in the SAME sync claim the same canonical
            # property: record the conflict instead of letting the last win.
            incoming_authority = merge_property_authority(
                incoming_authority, {prop: entry}
            )
        else:
            incoming_authority[prop] = entry
    merged_authority = merge_property_authority(
        prev.get("propertyAuthority"), incoming_authority
    )

    def _unresolved_prop(prop: str) -> bool:
        entry = merged_authority.get(prop)
        if not isinstance(entry, Mapping):
            return False
        return bool(entry.get("unresolved") or entry.get("conflict"))

    def _is_bound_authority(prop: str, field_id: str) -> bool:
        """True when this sync is the preserved owner's own immutable field."""
        entry = prior_authority.get(prop)
        if not isinstance(entry, Mapping):
            return False
        owner = str(entry.get("authority") or entry.get("system") or "").strip()
        bound_field = str(entry.get("fieldId") or "").strip()
        return (
            bool(owner)
            and _system_key(owner) == sys_key
            and bound_field == field_id
        )

    def _bound_by_current(prop: str) -> bool:
        entry = prior_authority.get(prop)
        if not isinstance(entry, Mapping):
            return False
        owner = str(entry.get("authority") or entry.get("system") or "").strip()
        return bool(owner) and _system_key(owner) == sys_key

    explicit_official: Mapping[str, Any] | None = None
    if isinstance(official_state, Mapping):
        explicit_official = official_state
    elif isinstance(official_state, str) and official_state.strip():
        # A scalar Official State binds to the sync's canonical property (or
        # the standard status keys) instead of crashing the sync writer.
        props_order: list[str] = []
        for prop_name in resolved_props.values():
            if prop_name and prop_name not in props_order:
                props_order.append(prop_name)
        if len(props_order) == 1:
            key = props_order[0]
        elif "status" in props_order:
            key = "status"
        elif "state" in props_order:
            key = "state"
        elif "stage" in props_order:
            key = "stage"
        elif props_order:
            key = props_order[0]
        else:
            key = "status"
        explicit_official = {key: official_state.strip()}

    for field_id, fld in incoming.items():
        schema_key = _schema_key(field_id)
        prior_meta = schema.get(schema_key)
        prop = resolved_props[field_id]
        if prior_meta is None:
            schema[schema_key] = {
                "system": sys_name,
                "fieldId": field_id,
                "label": fld.label,
                "type": fld.value_type,
                "canonicalProperty": prop,
                "status": "active",
                "firstSeen": detected_at,
                "lastSeen": detected_at,
            }
            events.append({
                "kind": "field_added",
                "severity": "info",
                "field_id": field_id,
                "label": fld.label,
                "detail": "New upstream field bound by immutable field ID.",
            })
        else:
            if not prior_meta.get("system"):
                # Adopt a legacy (system-less) entry into this system's scope.
                prior_meta["system"] = sys_name
            prior_meta.setdefault("fieldId", field_id)
            meta_changed = False
            prior_label = prior_meta.get("label")
            if prior_label and prior_label != fld.label:
                events.append({
                    "kind": "field_renamed",
                    "severity": "info",
                    "field_id": field_id,
                    "label": fld.label,
                    "previous_label": prior_label,
                    "detail": (
                        "Display label changed; the immutable field ID binding "
                        "kept syncing without interruption."
                    ),
                })
                prior_meta["label"] = fld.label
                meta_changed = True
            prior_type = prior_meta.get("type")
            if fld.value_type and not prior_type:
                # Backfill a type that a prior sync did not declare, so the
                # NEXT sync can detect a real type change against it.
                prior_meta["type"] = fld.value_type
                meta_changed = True
            elif (
                fld.value_type
                and prior_type
                and str(prior_type) != str(fld.value_type)
            ):
                events.append({
                    "kind": "field_type_changed",
                    "severity": "warning",
                    "field_id": field_id,
                    "label": fld.label,
                    "previous_type": prior_type,
                    "current_type": fld.value_type,
                    "detail": (
                        "Upstream value type changed; the violating value was "
                        "discarded while remaining fields synced."
                    ),
                })
                prior_meta["type"] = fld.value_type
                meta_changed = True
            if prior_meta.get("status") != "active" or prior_meta.get("canonicalProperty") != prop:
                meta_changed = True
            prior_meta["canonicalProperty"] = prop
            prior_meta["status"] = "active"
            # Keep the schema byte-identical on an unchanged re-sync so a
            # no-op poll does not present as a schema change or grow the journal.
            if meta_changed:
                prior_meta["lastSeen"] = detected_at

        # A type change discards only this value; everything else syncs.
        if any(
            ev["kind"] == "field_type_changed" and ev["field_id"] == field_id
            for ev in events
        ):
            discarded_props.add(prop)
            continue
        if _foreign_authority(prop):
            # Another provider owns this property; keep its value and let the
            # authority merge report the conflict as unresolved (§3.2).
            discarded_props.add(prop)
            continue
        if prop in conflicting_props:
            # Two immutable fields in this sync claim one property; neither
            # value may win by arrival order (prior stored value is preserved).
            discarded_props.add(prop)
            continue
        if _unresolved_prop(prop) and not _is_bound_authority(prop, field_id):
            # An unresolved conflict keeps the prior owner/field able to sync;
            # a competing claimant never overwrites the stored value.
            discarded_props.add(prop)
            continue
        merged_official[prop] = fld.value
        synced_properties[prop] = fld.value

    if explicit_official is not None:
        # Explicitly supplied official state (from the connector) merges on top,
        # while preserving prior values for dropped or foreign-owned fields,
        # unresolved conflicts, and discarding a type-changed value.
        for key, value in explicit_official.items():
            if (
                key in discarded_props
                or key in dropped_props
                or key in conflicting_props
                or _foreign_authority(key)
                or (_unresolved_prop(key) and not _bound_by_current(key))
            ):
                continue
            merged_official[key] = value

    existing_cards = decode_json_prop(prev.get("driftHealthCards"), []) or []
    if not isinstance(existing_cards, list):
        existing_cards = []
    new_cards: list[dict[str, Any]] = []
    for ev in events:
        if ev["kind"] == "field_added":
            # Adding a column is reversible and low-risk (dlt evolve policy) —
            # record it in the schema but only alert on breaking/ambiguous
            # changes (dropped / renamed / type changed).
            continue
        card = {
            "id": f"{system}:{external_id}:{ev['kind']}:{ev['field_id']}:{detected_at}",
            "kind": ev["kind"],
            "severity": ev["severity"],
            "system": system,
            "external_id": external_id,
            "entity_id": entity_id,
            "field_id": ev["field_id"],
            "label": ev.get("label"),
            "previous_label": ev.get("previous_label"),
            "previous_type": ev.get("previous_type"),
            "current_type": ev.get("current_type"),
            "message": ev.get("detail"),
            "detected_at": detected_at,
        }
        new_cards.append(card)
    all_cards = [*existing_cards, *new_cards][-50:]

    prior_system = str(
        prev.get("canonicalSystem") or prev.get("canonical_system") or ""
    ).strip()
    prior_external = str(
        prev.get("externalId") or prev.get("external_id") or ""
    ).strip()
    same_sys_prior = bool(prior_system) and _system_key(prior_system) == sys_key
    binding_conflict = bool(prior_system) and not same_sys_prior
    effective_system = (
        prior_system if (binding_conflict or same_sys_prior) else sys_name
    )
    effective_external = (
        prior_external if binding_conflict and prior_external else external_id
    )
    prior_last_synced = str(
        prev.get("lastSyncedAt") or prev.get("last_synced_at") or ""
    ).strip()
    # A foreign provider's sync must not advance the bound system's freshness
    # clock (it would suppress fresh prose signals and lapse snoozes).
    effective_last_synced = (
        prior_last_synced if binding_conflict else detected_at
    )

    return {
        "official_state": merged_official,
        "official_state_json": _encode(merged_official),
        "property_authority": merged_authority,
        "property_authority_json": _encode(merged_authority),
        "unresolved_authority": unresolved_authority_properties(merged_authority),
        "field_schema": schema,
        "field_schema_json": _encode(schema),
        "health_cards": all_cards,
        "new_health_cards": new_cards,
        "events": events,
        "synced_properties": synced_properties,
        "last_synced_at": effective_last_synced,
        "system": effective_system,
        "external_id": effective_external,
        "binding_conflict": binding_conflict,
    }


def build_canonical_props(
    previous_props: Mapping[str, Any] | None,
    fields: Sequence[Any],
    *,
    system: str,
    external_id: str,
    synced_at: str | None = None,
    entity_id: str | None = None,
    official_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the graph-ready canonical binding props for one sync."""
    reconciled = reconcile_canonical_sync(
        previous_props,
        fields,
        system=system,
        external_id=external_id,
        synced_at=synced_at,
        entity_id=entity_id,
        official_state=official_state,
    )
    return {
        "canonicalSystem": reconciled["system"],
        "externalId": reconciled["external_id"],
        "lastSyncedAt": reconciled["last_synced_at"],
        "officialState": reconciled["official_state_json"],
        "propertyAuthority": reconciled["property_authority_json"],
        "canonicalFieldSchema": reconciled["field_schema_json"],
        "driftHealthCards": _encode(reconciled["health_cards"]),
    }


_CANONICAL_ENTITY_LABELS = ("Object", "Subject", "Event", "Point", "Source")


def read_entity_props(
    proj: Any,
    entity_id: str,
    *,
    label: str | None = None,
) -> dict[str, Any]:
    """Read an entity's stored properties via label-anchored indexed lookups.

    Never runs an unlabelled full-graph scan: each probe is ``MATCH
    (n:<Label> {key:$eid})`` against the canonical entity labels (and their
    secondary identity keys ``eventId`` / ``url``), so live sync stays O(1)
    per issue. Pass ``label`` when the caller knows the node label.
    """
    labels = (label,) if label is not None else _CANONICAL_ENTITY_LABELS
    for lbl in labels:
        if lbl not in _CANONICAL_ENTITY_LABELS:
            raise ValueError(f"unsupported canonical entity label: {lbl!r}")
        rows = proj.g.ro_query(
            f"MATCH (n:{lbl} {{id:$eid}}) RETURN properties(n) LIMIT 1",
            params={"eid": entity_id},
        ).result_set
        if rows:
            return dict(rows[0][0] or {})
        secondary_key = {"Event": "eventId", "Source": "url"}.get(lbl)
        if secondary_key:
            rows = proj.g.ro_query(
                f"MATCH (n:{lbl} {{{secondary_key}:$eid}}) "
                "RETURN properties(n) LIMIT 1",
                params={"eid": entity_id},
            ).result_set
            if rows:
                return dict(rows[0][0] or {})
    return {}


def apply_canonical_sync(
    sdk: Any,
    entity_id: str,
    fields: Sequence[Any],
    *,
    system: str,
    external_id: str,
    synced_at: str | None = None,
    official_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist one canonical sync's binding props onto an existing entity.

    Provider-agnostic write helper for the analytic/CRM connector base (the
    GitHub indexer reconciles the same way via ``build_canonical_props`` with
    stored props read through :func:`read_entity_props`). Reads the current
    entity props first so schema reconciliation and health-card accumulation
    are relative to stored state, then writes through the journaled
    entity-update door so a rebuild (``derived = replay(journal)``)
    reproduces the canonical binding. Refuses a missing entity rather than
    reporting a sync that wrote nothing.
    """
    previous = sdk.get_entity(entity_id, cache_only=True)
    if not previous:
        raise LookupError(f"canonical sync target entity {entity_id!r} not found")
    reconciled = reconcile_canonical_sync(
        dict(previous),
        fields,
        system=system,
        external_id=external_id,
        synced_at=synced_at,
        entity_id=entity_id,
        official_state=official_state,
    )
    updates = {
        "canonicalSystem": reconciled["system"],
        "externalId": reconciled["external_id"],
        "lastSyncedAt": reconciled["last_synced_at"],
        "officialState": reconciled["official_state_json"],
        "propertyAuthority": reconciled["property_authority_json"],
        "canonicalFieldSchema": reconciled["field_schema_json"],
        "driftHealthCards": _encode(reconciled["health_cards"]),
    }
    # A no-op re-sync must not advance lastSyncedAt (which would hide prose
    # signals observed since the last real change) nor grow the journal.
    semantic_keys = (
        "canonicalSystem", "externalId", "officialState",
        "propertyAuthority", "canonicalFieldSchema", "driftHealthCards",
    )
    unchanged = bool(previous) and all(
        str(previous.get(k)) == str(updates[k]) for k in semantic_keys
    )
    if unchanged and previous.get("lastSyncedAt"):
        previous_sync = str(previous.get("lastSyncedAt"))
        updates["lastSyncedAt"] = previous_sync
        reconciled["last_synced_at"] = previous_sync
    if unchanged and all(
        str(previous.get(k)) == str(updates[k]) for k in updates
    ):
        return reconciled
    result = sdk.update_knowledge(entity_id, **updates)
    if not result:
        raise LookupError(f"canonical sync update did not land for {entity_id!r}")
    return reconciled
