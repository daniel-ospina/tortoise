"""Planning-cycle temporal inheritance and drift advisories (#16870).

A ``product-strategy:planningCycle`` is an optional institutional planning
container (a quarter, half-year, or fiscal year) that groups goals, plans,
budgets, and reviews over a bounded valid-time interval.  The cycle is the
single source of truth for that interval:

* an entity linked to a planning cycle inherits the cycle's ``validFrom`` and
  ``validTo`` when it omits its own bound(s);
* an entity that states its own bound(s) keeps them, and an in-bounds override
  is silent;
* an explicit bound that extends outside the parent cycle's window keeps its
  authored value and returns a non-blocking ``temporal_drift`` advisory.

This module is deliberately decoupled from #7818: it compares the bounds with
the same orderability measure the temporal read paths use, and does not change
closed- vs half-open interval boundary semantics (``sdk._covers``).
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .live import _live_only, is_neutral_direction, operator_semantics_matches

PLANNING_CYCLE_KIND = "product-strategy:planningCycle"
PLANNING_CYCLE_BARE_KIND = "planningCycle"
CONTAINMENT_PREDICATES: tuple[str, ...] = ("hasPart", "partOf")
_MEMBER_LABELS: tuple[str, ...] = ("Object", "Event", "Point", "Subject", "Source")

_START_KEYS = ("validFrom", "valid_from")
_END_KEYS = ("validTo", "valid_to")


def is_planning_cycle_kind(kind: object) -> bool:
    """Whether ``kind`` names the optional planning-cycle container.

    Both the namespaced and bare spellings are accepted: the pack declares the
    namespaced concept while some writers (and the relation census probe) store
    the bare local half of the kind.
    """
    if not isinstance(kind, str):
        return False
    cleaned = kind.strip().lower()
    return cleaned in {
        PLANNING_CYCLE_KIND.lower(),
        PLANNING_CYCLE_BARE_KIND.lower(),
    }


def _prop(props: Mapping[str, Any] | None, keys: tuple[str, str]) -> Any:
    """Read the first present bound spelling from ``props``.

    Absent keys and an explicit ``None`` mean "not stated" (inherit from the
    cycle).  Any present value, including an empty string, is treated as the
    caller's explicit override so inheritance never overwrites something the
    author wrote.
    """
    if not isinstance(props, Mapping):
        return None
    for key in keys:
        if key in props:
            value = props[key]
            if value is not None:
                return value
    return None


def _orderable_key(value: Any) -> tuple[int, Any] | None:
    """Return the temporal read path's comparable key, or ``None``.

    Uses the one orderability measure the temporal read paths use
    (``search_engine._created_sort_key``) so mixed date spellings and epochs
    compare consistently with everything else in the graph.  Booleans and
    unorderable values return ``None`` and are never treated as drift evidence.
    Zone-less ISO date-times (e.g. ``2026-01-01T00:00:00``) are anchored to UTC
    before ordering so they agree with date-only strings across all host
    timezones.
    """
    if value is None or isinstance(value, bool):
        return None
    normalized = value
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) > 10 and stripped[10] in ("T", "t", " "):
            try:
                parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is None:
                normalized = parsed.replace(tzinfo=UTC).isoformat()
    from .search_engine import _created_sort_key  # lazy — avoid import cycles

    key = _created_sort_key(normalized)
    if key[0] != 0:
        return None
    return key


def _display(value: Any) -> str:
    return str(value)


def temporal_drift_advisory(
    entity_props: Mapping[str, Any] | None,
    cycle_props: Mapping[str, Any] | None,
    *,
    entity_id: str | None = None,
    cycle_id: str | None = None,
    entity_name: str | None = None,
    cycle_name: str | None = None,
) -> dict[str, Any] | None:
    """Return one non-blocking advisory when an explicit bound escapes its cycle.

    ``None`` means no drift: either the entity states no out-of-bounds bound, or
    the parent cycle leaves that side open, or the bounds cannot be ordered.
    The advisory never changes the entity's authored dates.
    """
    entity_from = _prop(entity_props, _START_KEYS)
    entity_to = _prop(entity_props, _END_KEYS)
    cycle_from = _prop(cycle_props, _START_KEYS)
    cycle_to = _prop(cycle_props, _END_KEYS)

    mismatches: list[dict[str, Any]] = []
    # (bound, relation, item_value, cycle_value) for each bound that falls
    # outside the parent cycle's window.  Equality is inside, and an open cycle
    # side bounds nothing.
    drifts: list[tuple[str, str, Any, Any]] = []

    if entity_from is not None:
        entity_key = _orderable_key(entity_from)
        if entity_key is not None:
            if cycle_from is not None:
                cycle_key = _orderable_key(cycle_from)
                if cycle_key is not None and entity_key < cycle_key:
                    drifts.append(("start", "before_start", entity_from, cycle_from))
            if not drifts and cycle_to is not None:
                cycle_key = _orderable_key(cycle_to)
                if cycle_key is not None and entity_key > cycle_key:
                    drifts.append(("start", "after_end", entity_from, cycle_to))

    if entity_to is not None:
        entity_key = _orderable_key(entity_to)
        if entity_key is not None:
            if cycle_from is not None:
                cycle_key = _orderable_key(cycle_from)
                if cycle_key is not None and entity_key < cycle_key:
                    drifts.append(("end", "before_start", entity_to, cycle_from))
            if cycle_to is not None:
                cycle_key = _orderable_key(cycle_to)
                if cycle_key is not None and entity_key > cycle_key:
                    drifts.append(("end", "after_end", entity_to, cycle_to))

    if not drifts:
        return None

    item_label = (
        f'"{entity_name}"' if entity_name
        else f"Item {entity_id}" if entity_id
        else "This item"
    )
    cycle_label = (
        f'planning cycle "{cycle_name}"' if cycle_name
        else f"planning cycle {cycle_id}" if cycle_id
        else "its planning cycle"
    )

    issue_phrases = {
        "start:before_start": "starts before the planning cycle starts",
        "start:after_end": "starts after the planning cycle ends",
        "end:before_start": "ends before the planning cycle starts",
        "end:after_end": "ends after the planning cycle ends",
    }
    clauses: list[str] = []
    for bound, relation, item_value, cycle_value in drifts:
        mismatches.append({
            "bound": bound,
            "item_date": item_value,
            "cycle_date": cycle_value,
            "issue": issue_phrases[f"{bound}:{relation}"],
        })
        verb = "starts on" if bound == "start" else "ends on"
        cycle_verb = "starts on" if relation == "before_start" else "ends on"
        preposition = "before" if relation == "before_start" else "after"
        clauses.append(
            f"{item_label} {verb} {_display(item_value)}, {preposition} "
            f"{cycle_label} {cycle_verb} {_display(cycle_value)}"
        )

    message = (
        "; ".join(clauses)
        + ". Its own dates were kept as written; nothing was changed."
    )

    advisory: dict[str, Any] = {
        "code": "temporal_drift",
        "message": message,
        "advisory": True,
        "mismatches": mismatches,
    }
    if entity_id is not None:
        advisory["node_id"] = entity_id
        advisory["entity_id"] = entity_id
    if cycle_id is not None:
        advisory["cycle_id"] = cycle_id
    return advisory


def resolve_effective_window(
    entity_props: Mapping[str, Any] | None,
    cycle_props: Mapping[str, Any] | None = None,
    *,
    entity_id: str | None = None,
    cycle_id: str | None = None,
    entity_name: str | None = None,
    cycle_name: str | None = None,
) -> dict[str, Any]:
    """Resolve an entity's effective ``[validFrom, validTo]`` window.

    Each bound is resolved independently: an explicit entity bound wins, and a
    missing one inherits the parent cycle's bound.  The result reports which
    bounds were inherited and carries any non-blocking drift advisory for an
    explicit override that extends outside the parent cycle.
    """
    entity_from = _prop(entity_props, _START_KEYS)
    entity_to = _prop(entity_props, _END_KEYS)
    cycle_from = _prop(cycle_props, _START_KEYS)
    cycle_to = _prop(cycle_props, _END_KEYS)

    inherited_from = entity_from is None and cycle_from is not None
    inherited_to = entity_to is None and cycle_to is not None

    valid_from = entity_from if entity_from is not None else cycle_from
    valid_to = entity_to if entity_to is not None else cycle_to

    advisory = temporal_drift_advisory(
        entity_props,
        cycle_props,
        entity_id=entity_id,
        cycle_id=cycle_id,
        entity_name=entity_name,
        cycle_name=cycle_name,
    )
    return {
        "validFrom": valid_from,
        "validTo": valid_to,
        "inherited": {
            "validFrom": inherited_from,
            "validTo": inherited_to,
        },
        "advisories": [advisory] if advisory is not None else [],
    }


def _read_node_props(sdk: Any, node_id: str | None) -> dict[str, Any]:
    """Read a node's properties through the SDK's internal cache/record doors.

    Uses ``sdk._get_entity`` (FalkorDB cache) and falls back to
    ``sdk._lookup_nodes_in_record`` (Postgres / JSONL truth store) for
    cache-evicted or record-only writes.  Never calls caller-facing
    ``sdk.get_entity`` mid-write.
    """
    if not node_id:
        return {}
    getter = getattr(sdk, "_get_entity", None)
    if callable(getter):
        try:
            props = getter(node_id)
            if isinstance(props, Mapping) and props:
                return dict(props)
        except Exception:  # advisory/read helper stays fail-open
            pass
    record_lookup = getattr(sdk, "_lookup_nodes_in_record", None)
    if callable(record_lookup):
        try:
            hits = record_lookup([node_id])
            hit = hits.get(node_id) if isinstance(hits, Mapping) else None
            if (
                isinstance(hit, tuple)
                and len(hit) == 2
                and isinstance(hit[1], Mapping)
                and hit[1]
            ):
                return dict(hit[1])
        except Exception:  # advisory/read helper stays fail-open
            pass
    return {}


def _find_parent_cycle(sdk: Any, entity_id: str) -> tuple[str, dict[str, Any]] | None:
    """Find the parent planning cycle containing ``entity_id``.

    Uses index-anchored per-label queries with explicit ``WITH e`` barriers and
    enforces containment direction:
    * ``(cycle:Object)-[:hasPart]->(e)``
    * ``(e)-[:partOf]->(cycle:Object)``
    so nested planning cycles never invert parent and child.
    """
    try:
        proj = sdk._get_proj()
    except Exception:  # advisory/read helper stays fail-open
        return None

    labels_to_check: tuple[str, ...] = _MEMBER_LABELS
    kind_map = getattr(sdk, "_endpoint_kind_map", None)
    if callable(kind_map):
        try:
            resolved = kind_map([entity_id]) or {}
            entity_label = resolved.get(entity_id, (None, None))[0]
            if entity_label in _MEMBER_LABELS:
                labels_to_check = (entity_label,)
        except Exception:  # advisory/read helper stays fail-open
            pass

    params = {
        "eid": entity_id,
        "kind_lower": PLANNING_CYCLE_KIND.lower(),
        "bare_lower": PLANNING_CYCLE_BARE_KIND.lower(),
    }
    candidates: list[tuple[str, dict[str, Any]]] = []
    for label in labels_to_check:
        bare_queries = (
            f"MATCH (e:{label}) WHERE e.id = $eid "
            "AND coalesce(e.is_operator, false) = false "
            "WITH e "
            "MATCH (c:Object)-[:hasPart]->(e) "
            "WHERE c.id <> e.id AND coalesce(c.is_operator, false) = false "
            "AND toLower(trim(coalesce(c.objectKind, c.kind, ''))) IN [$kind_lower, $bare_lower] "
            "RETURN c.id, properties(c) ORDER BY c.id LIMIT 1",
            f"MATCH (e:{label}) WHERE e.id = $eid "
            "AND coalesce(e.is_operator, false) = false "
            "WITH e "
            "MATCH (e)-[:partOf]->(c:Object) "
            "WHERE c.id <> e.id AND coalesce(c.is_operator, false) = false "
            "AND toLower(trim(coalesce(c.objectKind, c.kind, ''))) IN [$kind_lower, $bare_lower] "
            "RETURN c.id, properties(c) ORDER BY c.id LIMIT 1",
        )
        op_queries = (
            (
                "hasPart",
                f"MATCH (e:{label}) WHERE e.id = $eid "
                "AND coalesce(e.is_operator, false) = false "
                "WITH e "
                "MATCH (c:Object)-[ri:INPUT]->(op:Point {is_operator: true})-[ro:IMPL]->(e) "
                "WHERE c.id <> e.id AND coalesce(c.is_operator, false) = false AND ri.idx = 0 AND ro.idx > 0 "
                "AND op.op_type = 'coherence' "
                f"AND {_live_only('op.status')} "
                "AND coalesce(op.outdated, false) = false "
                "AND coalesce(op.isClosed, false) = false "
                "AND toLower(trim(coalesce(c.objectKind, c.kind, ''))) IN [$kind_lower, $bare_lower] "
                "RETURN c.id, properties(c), op.direction, op.label, op.semantics ORDER BY c.id",
            ),
            (
                "partOf",
                f"MATCH (e:{label}) WHERE e.id = $eid "
                "AND coalesce(e.is_operator, false) = false "
                "WITH e "
                "MATCH (e)-[ri:INPUT]->(op:Point {is_operator: true})-[ro:IMPL]->(c:Object) "
                "WHERE c.id <> e.id AND coalesce(c.is_operator, false) = false AND ri.idx = 0 AND ro.idx > 0 "
                "AND op.op_type = 'coherence' "
                f"AND {_live_only('op.status')} "
                "AND coalesce(op.outdated, false) = false "
                "AND coalesce(op.isClosed, false) = false "
                "AND toLower(trim(coalesce(c.objectKind, c.kind, ''))) IN [$kind_lower, $bare_lower] "
                "RETURN c.id, properties(c), op.direction, op.label, op.semantics ORDER BY c.id",
            ),
        )
        for query in bare_queries:
            try:
                rows = proj.g.ro_query(query, params=params).result_set
            except Exception:  # advisory/read helper stays fail-open
                continue
            if not rows:
                continue
            cycle_id, props = rows[0]
            if isinstance(cycle_id, str) and cycle_id:
                candidates.append(
                    (cycle_id, dict(props) if isinstance(props, Mapping) else {})
                )
        for mode, query in op_queries:
            try:
                rows = proj.g.ro_query(query, params=params).result_set
            except Exception:  # advisory/read helper stays fail-open
                continue
            for row in rows or ():
                cycle_id, props, op_dir, op_label, op_sem = row
                if is_neutral_direction(op_dir):
                    continue
                if mode == "hasPart":
                    if not operator_semantics_matches(
                        op_sem,
                        wanted="hasPart",
                        stored_label=op_label,
                        fallback_labels=("hasPart", "decomposesInto"),
                    ):
                        continue
                elif not (
                    isinstance(op_label, str)
                    and op_label in ("partOf", "partOfSprint")
                    and operator_semantics_matches(
                        op_sem,
                        wanted="hasPart",
                        stored_label=op_label,
                        fallback_labels=("partOf", "partOfSprint"),
                    )
                ):
                    continue
                if isinstance(cycle_id, str) and cycle_id:
                    candidates.append(
                        (cycle_id, dict(props) if isinstance(props, Mapping) else {})
                    )
                    break
        if candidates:
            break
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])


def effective_window_for_entity(
    sdk: Any,
    entity_id: str,
    *,
    cycle_id: str | None = None,
) -> dict[str, Any]:
    """Read an entity and its parent planning cycle; return its effective window.

    The entity's explicit bounds win; missing bounds inherit from the linked
    planning cycle.  An out-of-bounds explicit override is kept and surfaced in
    ``advisories`` as a non-blocking ``temporal_drift`` advisory.
    """
    entity_props = _read_node_props(sdk, entity_id)
    if not entity_props:
        raise ValueError(f"No item was found with id {entity_id!r}.")

    resolved_cycle_id: str | None = cycle_id
    cycle_props: dict[str, Any] = {}
    if cycle_id:
        cycle_props = _read_node_props(sdk, cycle_id)
    else:
        found = _find_parent_cycle(sdk, entity_id)
        if found is not None:
            resolved_cycle_id, cycle_props = found

    result = resolve_effective_window(
        entity_props,
        cycle_props,
        entity_id=entity_id,
        cycle_id=resolved_cycle_id,
        entity_name=entity_props.get("name") or entity_props.get("content"),
        cycle_name=cycle_props.get("name") or cycle_props.get("content"),
    )
    return {
        "entityId": entity_id,
        "cycleId": resolved_cycle_id,
        **result,
    }


def planning_cycle_link_advisory(
    sdk: Any,
    from_id: str,
    to_id: str,
    *,
    relation: str = "hasPart",
) -> dict[str, Any]:
    """Return ``{"advisories": [...]}`` when a cycle link carries drifted dates.

    Runs after a containment edge between a parent planning cycle and a child
    entity lands.  Containment orientation is strictly respected:
    * ``hasPart``: ``from_id`` is the parent cycle, ``to_id`` is the child.
    * ``partOf``: ``to_id`` is the parent cycle, ``from_id`` is the child.

    It is fail-open and silent unless the parent endpoint is a planning cycle
    and the child's explicit dates extend outside the parent cycle's window.
    """
    if relation == "hasPart":
        cycle_id, entity_id = from_id, to_id
    elif relation == "partOf":
        cycle_id, entity_id = to_id, from_id
    else:
        return {}
    if not cycle_id or not entity_id or cycle_id == entity_id:
        return {}

    cycle_kind: object = None
    kind_map = getattr(sdk, "_endpoint_kind_map", None)
    if callable(kind_map):
        try:
            kinds = kind_map([cycle_id]) or {}
            cycle_kind = kinds.get(cycle_id, (None, None))[1]
        except Exception:  # advisory stays fail-open
            cycle_kind = None

    cycle_props: dict[str, Any] | None = None
    if not cycle_kind:
        cycle_props = _read_node_props(sdk, cycle_id)
        cycle_kind = cycle_props.get("objectKind") or cycle_props.get("kind")

    if not is_planning_cycle_kind(cycle_kind):
        return {}

    if cycle_props is None:
        cycle_props = _read_node_props(sdk, cycle_id)
    entity_props = _read_node_props(sdk, entity_id)
    advisory = temporal_drift_advisory(
        entity_props,
        cycle_props,
        entity_id=entity_id,
        cycle_id=cycle_id,
        entity_name=entity_props.get("name") or entity_props.get("content"),
        cycle_name=cycle_props.get("name") or cycle_props.get("content"),
    )
    return {"advisories": [advisory]} if advisory is not None else {}
