"""#15703 — Core, hosted-auth-free sense-making read projections.

Composes existing canonical Tortoise read seams (``entity_reads``, ``why``,
``goal_judgement``, ``decision_lifecycle``, ``decide_wiring``, ``pack_registry``,
``pack_hierarchy``, ``weights``, ``navigation``, ``search_engine``, ``live``,
``projection.entities``, ``validity``, and ``sdk._rank_options``) into filtered,
DAG-safe, plain-language views for:

- Cross-layer entity search (Query-first Connect)
- Recursive Goal/Initiative Cascade with embedded indicators, targets & feeds
- Decision Argument Graphs with what-if scenario ranking & relevance modulators
- Entity Provenance, Revision Windows & Confidence History
- Canonical UI deep links (hosted-aware, silent on unconfigured self-host)

All new Cypher executes through ``proj.g.ro_query(...)`` exclusively, honours
``#15705`` SKOS/Tag isolation, preserves ``#15702`` dual ``id``/``eventId``
lookups, evaluates ``ep_state_resolve`` on RAW properties before
``publishable_payload`` (``#14593``), and accepts an optional core-neutral
:class:`ReadVisibilityPolicy` (``#15824`` forward seam) with zero imports from
``hosted_api``, ``supabase_control``, ``session_auth``, ``oauth``, or
``mcp_auth``.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote

from .concept_cache import ALTITUDE_ORDER, VALID_ALTITUDES, ConceptCache
from .decide_wiring import participation_roles
from .decision_lifecycle import (
    _KIND_PREFILTER as _DECISION_KIND_PREFILTER,
)
from .decision_lifecycle import (
    decision_participation_counts,
    is_decision_concluded,
    is_decision_finished,
    names_a_decision,
)
from .domain_loader import _get_registry
from .exceptions import CalibrationError, UnaddressableClaimError
from .goal_judgement import (
    BOUNDARY_UNREADABLE,
    canonical_comparator,
    definition_boundary,
    latest_readings,
)
from .goal_judgement import (
    ENTITY_ANCHOR_ARMS as _GOAL_JUDGEMENT_ANCHOR_ARMS,
)
from .live import (
    EPISTEMIC_LABELS,
    _live_only,
    _terminal_excluded,
    canonical_direction,
    direction_flows,
    is_neutral_direction,
    is_terminal_status,
    operator_semantics_matches,
    status_as_reported,
)
from .navigation import _HOP_KEYS, _SAFE_LABEL_RE, is_operator_node
from .pack_hierarchy import declared_hierarchy
from .pack_registry import (
    SEMANTICS_DIRECTIONS,
    SEMANTICS_TRANSITION,
    SEMANTICS_VALUES,
    bare_edge_refusal,
    effective_direction,
)
from .projection.entities import publishable_payload
from .read_stages import (
    STAGE_SENSE_ENRICH,
    STAGE_SENSE_QUERY,
)
from .read_stages import mark as _mark_read_stage
from .search_engine import (
    EP_STATE_ABSENT,
    EP_STATE_BASELINE,
    belief_value,
    ep_state,
    ep_state_resolve,
)
from .skos_kind_resolver import (
    CORE_DOCUMENT_GENRES_SCHEME,
    CORE_EVENT_TYPES_SCHEME,
    CORE_OBJECT_TYPES_SCHEME,
    CORE_POINT_TYPES_SCHEME,
    CORE_SOURCE_TYPES_SCHEME,
    CORE_SUBJECT_TYPES_SCHEME,
    SCHEME_IDS,
    resolve_kind_concept_id,
)
from .validity import window_read_fields
from .weights import (
    MITIGATION_CHARGE_DEFAULT,
    MITIGATION_MAGNITUDE_DEFAULT,
    legacy_strength_grade,
    mitigation_modulator_for_row,
    mitigation_multiplier,
)
from .why import assemble_why_blocks

logger = logging.getLogger(__name__)
_CANONICAL_DEFINITION_BOUNDARY = definition_boundary

_DEFAULT_HOSTED_DASHBOARD_URL = "https://app.premiselabs.co"

# #15705 SKOS isolation: exclude ontology/taxonomy scaffolding from instance
# cascades and argument graphs (`TAGGED` is excluded alongside entity_reads' 5).
_SKOS_EXCLUDED_RELS: tuple[str, ...] = (
    "HAS_KIND",
    "HAS_GENRE",
    "BROADER",
    "RELATED",
    "EXACT_MATCH",
    "TAGGED",
)
_SKOS_REL_CYPHER = ", ".join(f"'{r}'" for r in _SKOS_EXCLUDED_RELS)

# Direct/operatorized epistemic argument predicates accepted by
# ``decision_argument_graph``. Structural relations (``addresses``,
# ``measuredBy``, ``hasTarget``, ``hasPart``, ``dependsOn`` ...) are stored as
# direct ``IMPL`` edges too; they are ontology links, not support/refute
# evidence, so they must never be priced into an option's argument signal.
_ARGUMENT_PREDICATES: frozenset[str] = frozenset(
    {
        "IMPL",
        "NAND",
        "coherence",
        "supports",
        "refutes",
        "mutuallySupportive",
        "mutuallyExclusive",
    }
)

# Declared structural/business links that may connect a Decision's options or
# the Decision itself to Goals / Requirements / Rules / CustomerProblems. They
# are VISIBLE links, never argument evidence: edge_class="structural" and a
# zero argument weight (unless the edge itself carries an argument mechanism).
_STRUCTURAL_BUSINESS_PREDICATES: frozenset[str] = frozenset(
    {
        "addresses",
        "dependsOn",
        "produces",
        "causes",
        "realises",
        "serves",
    }
)

# Business entity kinds that serve directly as Decision criteria (D4 Option A,
# #16673) — matched on the bare kind after the pack prefix.
_CRITERION_KIND_NAMES: frozenset[str] = frozenset(
    {
        "rule",
        "standard",
        "budget",
        "requirement",
        "customerproblem",
        "constraint",
        "criterion",
        "assumption",
        "policy",
    }
)

_SEARCH_LAYER_ORDER: tuple[str, ...] = ("Object", "Subject", "Event", "Point")
_NON_OPERATOR_CLAUSE = (
    "coalesce(n.is_operator, false) = false AND n.op_type IS NULL"
)

_KIND_PROP_KEYS: tuple[str, ...] = (
    "objectKind",
    "subjectKind",
    "pointKind",
    "eventKind",
    "documentKind",
    "sourceKind",
    "actionKind",
)

#: Scalar properties the read projections consume. An explicit Cypher map keeps
#: wide blobs (``embedding`` / vector arrays, full text) out of the wire payload.
_ENTITY_READ_PROPS: tuple[str, ...] = (
    "id", "eventId", "url",
    "name", "title", "content", "description", "summary",
    "objectKind", "subjectKind", "pointKind", "eventKind",
    "documentKind", "sourceKind", "actionKind", "kindConceptId",
    "is_operator", "op_type", "label", "direction",
    "status", "outdated", "isClosed", "pipelineSlot", "goalState",
    "createdAt", "updatedAt", "startedAt", "endedAt", "observedAt",
    "confidence", "posterior_alpha", "posterior_beta", "ep_alpha", "ep_beta", "baseline_set",
    "pipelineStageId", "stage", "pipelineStage",
    "supersessionBand", "supersessionCandidateId", "supersessionSources",
    "supersessionLockedIn", "supersessionVerifications", "supersessionConfidence",
    "supersessionLLR", "supersessionRatio", "supersessionChallengeId",
    "supersessionUpdatedAt", "supersessionTargetId",
    "validFrom", "validTo", "validFromPrecision", "validToPrecision",
    "supersededBy", "supersededAt",
    "comparator", "threshold", "dwell",
    "amountMinor", "currency", "basisPoints", "verbatim",
    "quantity", "quantityMinor", "quantityExponent", "unit", "minorUnitExponent",
    "definitionChangedAt", "sourceType", "feedSlug",
    "mitigation_charge", "mitigation_magnitude", "mitigation_strength",
    "canonicalSystem", "canonical_system", "externalId", "external_id",
    "externalIds", "external_ids", "lastSyncedAt", "last_synced_at",
    "officialState", "official_state",
    "altitude", "contradicts", "credibilityTier", "credibility_tier",
    "driftSnoozedAt", "driftSnoozedBy", "driftSnoozedUntilSync", "driftSnoozedReason",
    "driftDismissedAt", "driftDismissedBy", "driftDismissedAtSync", "driftDismissReason",
    "driftRestoredAt", "driftRestoredBy", "driftRestoreReason",
    "driftLastSyncAt", "driftLastSyncSource",
    "driftWritebackAt", "driftWritebackBy", "driftWritebackIntent", "driftWritebackMode",
    "merge_receipt", "merge_history",
)

_SAFE_SCALAR_PROP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXCLUDED_SCALAR_PROPS: frozenset[str] = frozenset({"embedding", "text"})


def _extract_behavior_value_field_names(behavior: Any) -> list[str]:
    if not isinstance(behavior, Mapping):
        return []
    val_spec = behavior.get("values")
    out: list[str] = []
    if isinstance(val_spec, Mapping):
        for k in val_spec:
            if isinstance(k, str) and k:
                out.append(k)
    elif isinstance(val_spec, (list, tuple)):
        for item in val_spec:
            nm = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(nm, str) and nm:
                out.append(nm)
    return out


def _skos_value_fields(
    *,
    caches: Sequence[Any] = (),
    registry: Any = None,
) -> tuple[str, ...]:
    """Collect safe scalar property names declared in SKOS ``behavior.values``."""
    reg = registry if registry is not None else _safe_registry()
    reg_cache = getattr(reg, "concept_cache", None) if reg is not None else None
    to_scan: list[Any] = list(caches or ())
    if reg_cache is not None and all(c is not reg_cache for c in to_scan):
        to_scan.append(reg_cache)
    key = tuple(id(c) for c in to_scan)
    with _SKOS_VALUE_FIELDS_LOCK:
        hit = _SKOS_VALUE_FIELDS_CACHE.get(key)
    if hit is not None and len(hit[1]) == len(to_scan) and all(
        a is b for a, b in zip(hit[1], to_scan, strict=True)
    ):
        return hit[0]
    base = set(_ENTITY_READ_PROPS)
    found: set[str] = set()
    for cache in to_scan:
        concepts = getattr(cache, "_concepts", None)
        if not isinstance(concepts, Mapping):
            continue
        for rec in concepts.values():
            for fname in _extract_behavior_value_field_names(getattr(rec, "behavior", None)):
                if (
                    fname not in base
                    and fname not in _EXCLUDED_SCALAR_PROPS
                    and _SAFE_SCALAR_PROP_RE.match(fname)
                ):
                    found.add(fname)
    result = tuple(sorted(found))
    with _SKOS_VALUE_FIELDS_LOCK:
        if len(_SKOS_VALUE_FIELDS_CACHE) >= _CACHE_MAX:
            _SKOS_VALUE_FIELDS_CACHE.clear()
        _SKOS_VALUE_FIELDS_CACHE[key] = (result, tuple(to_scan), reg)
    return result

#: Only the scalar Source fields structural grounding / source-picker reads.
_SOURCE_READ_PROPS: tuple[str, ...] = (
    "id", "url", "canonicalUrl", "canonical_url",
    "sourceKind", "source_kind", "kind", "sourceType", "documentKind",
    "trust", "trustTier", "credibilityTier", "credibility_tier",
    "domain", "author", "title", "name",
    "sourceDate", "source_date", "ingestedAt", "ingested_at",
    "createdAt", "created_at", "updatedAt", "observedAt",
)

#: Scalar Spine candidate fields read by classification, supersession and grounding.
_SPINE_CANDIDATE_PROPS: tuple[str, ...] = (
    "id", "eventId", "url",
    "name", "title", "content", "description",
    "objectKind", "subjectKind", "pointKind", "eventKind",
    "documentKind", "sourceKind", "actionKind", "kindConceptId",
    "is_operator", "op_type", "label", "direction",
    "status", "outdated", "isClosed", "pipelineSlot", "goalState",
    "createdAt", "updatedAt",
    "supersessionBand", "supersessionCandidateId", "supersessionSources",
    "supersessionLockedIn", "supersessionVerifications", "supersessionConfidence",
    "supersessionLLR", "supersessionRatio", "supersessionChallengeId",
    "supersessionUpdatedAt", "supersessionTargetId",
)


def _scalar_cypher_map(var: str, fields: Sequence[str]) -> str:
    """Build an explicit Cypher map literal selecting only scalar fields."""
    return "{" + ", ".join(f"{field}: {var}.{field}" for field in fields) + "}"


def _entity_scalar_map(
    var: str,
    *,
    extra_fields: Sequence[str] = (),
) -> str:
    fields: list[str] = list(_ENTITY_READ_PROPS)
    seen = set(fields)
    for fname in (*_skos_value_fields(), *extra_fields):
        if (
            isinstance(fname, str)
            and fname not in seen
            and fname not in _EXCLUDED_SCALAR_PROPS
            and _SAFE_SCALAR_PROP_RE.match(fname)
        ):
            seen.add(fname)
            fields.append(fname)
    return _scalar_cypher_map(var, fields)


def _source_scalar_map(var: str) -> str:
    return _scalar_cypher_map(var, _SOURCE_READ_PROPS)


def _spine_candidate_scalar_map(var: str) -> str:
    return _scalar_cypher_map(var, _SPINE_CANDIDATE_PROPS)


#: D10 retired the `:Document` node label (a document is a `:Source`), so no
#: layer list here names it.
_ALL_ENTITY_LAYER_LABELS: tuple[str, ...] = (
    "Object",
    "Point",
    "Subject",
    "Event",
    "Source",
)
#: Layers whose identity properties carry a declared range index.
_INDEXED_ENTITY_LAYER_LABELS: tuple[str, ...] = _ALL_ENTITY_LAYER_LABELS
_PROJECTION_LAYER_LABELS: tuple[str, ...] = _ALL_ENTITY_LAYER_LABELS


def _layer_id_param(label: str) -> str:
    return f"{label.lower()}_ids"


def _projection_layer_groups(
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Group candidate IDs by their primary label for indexed label lookups."""
    groups: dict[str, set[str]] = {}
    for cand in candidates:
        cid = cand.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        layer = str(cand.get("layer") or "Object")
        if layer not in _PROJECTION_LAYER_LABELS:
            layer = "Object"
        groups.setdefault(layer, set()).add(cid)
    return {label: sorted(ids) for label, ids in groups.items() if ids}


def _projection_anchor_groups(
    candidates: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str], list[str]]:
    """Group candidate ids by the (layer, identity prop) that actually holds them.

    Probing the same id list through every (layer, prop) arm multiplied UNWIND
    work by ~4x on populated Spine reads; the candidate's own props say which
    identity prop matched it, while an id with no recorded prop falls back to
    all declared arms so an unusual node stays reachable.
    """
    groups: dict[tuple[str, str], set[str]] = {}
    for cand in candidates:
        cid = cand.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        layer = str(cand.get("layer") or "Object")
        if layer not in _PROJECTION_LAYER_LABELS:
            layer = "Object"
        arms = _layer_prop_arms(layer)
        props = cand.get("raw_props")
        props = props if isinstance(props, Mapping) else {}
        matched = next((p for p in arms if props.get(p) == cid), None)
        if matched is None:
            for p in arms:
                groups.setdefault((layer, p), set()).add(cid)
        else:
            groups.setdefault((layer, matched), set()).add(cid)
    return {
        key: sorted(ids)
        for key, ids in groups.items()
        if ids
    }


def _layer_prop_arms(label: str) -> tuple[str, ...]:
    """Identity properties for a layer: every layer keys by id or url, and an
    Event also keys by eventId (all three carry a declared range index)."""
    if label == "Event":
        return ("id", "eventId", "url")
    return ("id", "url")


def _group_ids_by_layer(
    entries: Sequence[tuple[str, Sequence[Any]]],
) -> dict[str, list[str]]:
    """Group entity ids by primary label so UNWIND arms only query real layers."""
    groups: dict[str, list[str]] = {}
    for eid, labels in entries:
        if not isinstance(eid, str) or not eid:
            continue
        layer = _primary_layer(labels)
        if layer not in _INDEXED_ENTITY_LAYER_LABELS:
            layer = "Object"
        groups.setdefault(layer, []).append(eid)
    return groups


def _entity_resolution_arms(
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
) -> tuple[tuple[str, str], ...]:
    """Canonical entity lookup order shared by ``_ro_resolve_entity``,
    ``_resolve_indexed_anchor`` and ``goal_judgement._indicator_anchor``.

    Historical ID/eventId/Source-url precedence comes first, followed by the
    remaining indexed ``(label, prop)`` arms (such as non-Source ``url``).
    """
    allowed = set(labels)
    return tuple(arm for arm in _GOAL_JUDGEMENT_ANCHOR_ARMS if arm[0] in allowed)


def _anchor_secondary_expr(var: str, prop: str) -> str:
    if prop == "id":
        return "0"
    if prop == "eventId":
        return f"CASE WHEN coalesce({var}.id, '') = '' THEN 0 ELSE 1 END"
    return (
        f"CASE WHEN coalesce({var}.id, '') = '' "
        f"AND coalesce({var}.eventId, '') = '' THEN 0 ELSE 1 END"
    )


def _resolve_indexed_anchor_node(
    g: Any,
    value: str,
    *,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
    anchor: tuple[str, str] | None = None,
) -> tuple[str, str, int] | None:
    """Resolve an eligible entity's ``(label, prop, graph_node_id)``."""
    if not isinstance(value, str) or not value:
        return None
    all_arms = _entity_resolution_arms(labels)
    if anchor is not None:
        if not _is_valid_anchor(anchor) or anchor not in all_arms:
            return None
        ordered_arms: tuple[tuple[str, str], ...] = (anchor,)
    else:
        ordered_arms = all_arms
    if not ordered_arms:
        return None
    arm_rank = {arm: idx for idx, arm in enumerate(ordered_arms)}
    arms = [
        f"MATCH (n:{label} {{{prop}: $aid}}) "
        f"WHERE {_NON_OPERATOR_CLAUSE} "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        f"RETURN '{label}' AS label, '{prop}' AS prop, id(n) AS gid, "
        f"{_anchor_secondary_expr('n', prop)} AS sec"
        for label, prop in ordered_arms
    ]
    rows = g.ro_query(" UNION ".join(arms), params={"aid": value}).result_set
    best: tuple[tuple[int, int, int], tuple[str, str, int]] | None = None
    for row in rows or ():
        if not row or len(row) < 4:
            continue
        cand = (str(row[0]), str(row[1]))
        gid = int(row[2])
        sec = int(row[3])
        key = (arm_rank.get(cand, len(ordered_arms)), sec, gid)
        if best is None or key < best[0]:
            best = (key, (cand[0], cand[1], gid))
    return best[1] if best is not None else None


_EVENTID_INDEXED_LABELS: frozenset[str] = frozenset({
    "Point", "Object", "Subject", "Event",
})
_PINNED_ENTITY_ARMS: frozenset[tuple[str, str]] = frozenset(
    _GOAL_JUDGEMENT_ANCHOR_ARMS
) | frozenset((lbl, "eventId") for lbl in _EVENTID_INDEXED_LABELS)


_MAX_FALKOR_GID: int = (1 << 63) - 1


def _is_valid_gid(gid: object) -> bool:
    return isinstance(gid, int) and not isinstance(gid, bool) and 0 <= gid <= _MAX_FALKOR_GID


def _is_valid_anchor(anchor: object) -> bool:
    return (
        isinstance(anchor, tuple)
        and len(anchor) == 2
        and isinstance(anchor[0], str)
        and isinstance(anchor[1], str)
        and anchor in _PINNED_ENTITY_ARMS
    )


def _normalize_entity_pin(
    val: str,
    pin: object,
    allowed_arms: set[tuple[str, str]] | frozenset[tuple[str, str]],
) -> tuple[tuple[str, str], int, str] | None:
    """Normalize a 2-tuple ``((label, prop), gid)`` or 3-tuple
    ``((label, prop), gid, lookup)`` entity pin."""
    if not isinstance(pin, tuple) or len(pin) not in (2, 3):
        return None
    arm, gid = pin[0], pin[1]
    allowed_labels = {lbl for lbl, _ in allowed_arms}
    if (
        not isinstance(arm, tuple)
        or len(arm) != 2
        or not isinstance(arm[0], str)
        or not isinstance(arm[1], str)
        or not _is_valid_gid(gid)
        or not (
            arm in allowed_arms
            or (
                arm[1] == "eventId"
                and arm[0] in _EVENTID_INDEXED_LABELS
                and arm[0] in allowed_labels
            )
        )
    ):
        return None
    lookup = val if len(pin) == 2 else pin[2]
    if not isinstance(lookup, str) or not lookup:
        return None
    return (arm, gid, lookup)


def _pin_for_node(
    labels: Sequence[str],
    props: Mapping[str, Any],
    gid: int | None,
) -> tuple[tuple[str, str], int, str] | None:
    """Build a canonical ``((label, prop), gid, lookup)`` pin from a resolved node.

    Walks ``_entity_resolution_arms`` starting with the node's primary layer and
    then any remaining indexed labels present on the node so both dual-key nodes
    (e.g. ``Point {url:'u', eventId:'k'}``) and multi-label nodes
    (e.g. ``Object:Event {eventId:'k'}``) retain a valid indexed arm and lookup
    value instead of discarding their ``gid``.
    """
    if not _is_valid_gid(gid):
        return None
    primary = _primary_layer(labels)
    candidate_layers: list[str] = []
    if primary in _INDEXED_ENTITY_LAYER_LABELS:
        candidate_layers.append(primary)
    for lbl in labels:
        if lbl in _INDEXED_ENTITY_LAYER_LABELS and lbl not in candidate_layers:
            candidate_layers.append(lbl)
    if not candidate_layers:
        return None
    for cand_layer in candidate_layers:
        for arm_label, arm_prop in _entity_resolution_arms((cand_layer,)):
            val = props.get(arm_prop)
            if isinstance(val, str) and val:
                return ((arm_label, arm_prop), gid, val)
    ev = props.get("eventId")
    if isinstance(ev, str) and ev:
        for cand_layer in candidate_layers:
            if cand_layer in _EVENTID_INDEXED_LABELS:
                return ((cand_layer, "eventId"), gid, ev)
    return None


def _unpack_pin(
    pin: tuple | None,
) -> tuple[tuple[str, str] | None, int | None, str | None]:
    if pin is None:
        return None, None, None
    if len(pin) == 3:
        return pin[0], pin[1] if _is_valid_gid(pin[1]) else None, pin[2]
    if len(pin) == 2:
        return pin[0], pin[1] if _is_valid_gid(pin[1]) else None, None
    return None, None, None


def _resolve_entity_pins(
    g: Any,
    values: Sequence[str],
    *,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Resolve entity ids to their ONE canonical eligible node, bucketed by arm.

    Same arm → secondary → id(n) ordering as ``_resolve_indexed_anchor_node``,
    batched so every traversal door can pin its indexed ``(label, prop)`` match
    with ``id(n) = gid`` — the index arm stays, and a shared url/alias cannot
    bind whichever node happens to carry it. Entries supplied in
    ``pinned_nodes`` are validated in one batched indexed read before reuse;
    any invalid, stale, hybrid, or mismatched explicit pin fails closed instead
    of falling back to unpinned resolution; only ids with no supplied pin keep
    the normal resolution path.
    """
    vals = [v for v in dict.fromkeys(values) if isinstance(v, str) and v]
    if not vals:
        return {}
    ordered_arms = _entity_resolution_arms(labels)
    if not ordered_arms:
        return {}
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    candidate_pins: dict[tuple[str, str], list[dict[str, Any]]] = {}
    to_resolve: list[str] = []
    for val in vals:
        if pinned_nodes is None or val not in pinned_nodes:
            to_resolve.append(val)
            continue
        norm = _normalize_entity_pin(val, pinned_nodes[val], _PINNED_ENTITY_ARMS)
        if norm is not None:
            arm, gid, lookup = norm
            candidate_pins.setdefault(arm, []).append(
                {"pid": val, "lookup": lookup, "gid": gid}
            )
        # Explicitly supplied invalid/mismatched pins (including None) fail closed.
    if candidate_pins:
        vparams: dict[str, Any] = {}
        varms: list[str] = []
        for idx, ((label, prop), pairs) in enumerate(candidate_pins.items()):
            pname = f"vpins_{idx}"
            vparams[pname] = pairs
            varms.append(
                f"UNWIND ${pname} AS pair "
                f"MATCH (n:{label} {{{prop}: pair.lookup}}) "
                f"WHERE id(n) = pair.gid "
                f"AND {_NON_OPERATOR_CLAUSE} "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                "AND (pair.pid = pair.lookup OR CASE "
                "  WHEN coalesce(n.id, '') <> '' THEN n.id "
                "  WHEN coalesce(n.eventId, '') <> '' THEN n.eventId "
                "  ELSE n.url END = pair.pid) "
                f"RETURN pair.pid AS pid, '{label}' AS label, '{prop}' AS prop, "
                "id(n) AS gid, pair.lookup AS lookup"
            )
        verified_rows = g.ro_query(" UNION ".join(varms), params=vparams).result_set
        verified_vals: set[str] = set()
        for row in verified_rows or ():
            if not row or len(row) < 5:
                continue
            r_pid, r_lbl, r_prop, r_gid, r_lookup = (
                str(row[0]), str(row[1]), str(row[2]), int(row[3]), str(row[4])
            )
            if r_pid in verified_vals:
                continue
            verified_vals.add(r_pid)
            buckets.setdefault((r_lbl, r_prop), []).append(
                {"pid": r_pid, "lookup": r_lookup, "gid": r_gid}
            )
        # Shape-valid supplied pins that fail verification fail closed: never
        # fall back to raw-key resolution a colliding node could answer.
    if not to_resolve:
        return buckets
    arm_rank = {arm: idx for idx, arm in enumerate(ordered_arms)}
    arms = [
        f"UNWIND $vals AS val MATCH (n:{label} {{{prop}: val}}) "
        f"WHERE {_NON_OPERATOR_CLAUSE} "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        f"RETURN val, '{label}' AS label, '{prop}' AS prop, id(n) AS gid, "
        f"{_anchor_secondary_expr('n', prop)} AS sec"
        for label, prop in ordered_arms
    ]
    rows = g.ro_query(" UNION ".join(arms), params={"vals": to_resolve}).result_set
    best: dict[str, tuple[tuple[int, int, int], tuple[str, str, int]]] = {}
    for row in rows or ():
        if not row or len(row) < 5:
            continue
        val = str(row[0])
        cand = (str(row[1]), str(row[2]))
        gid = int(row[3])
        sec = int(row[4])
        key = (arm_rank.get(cand, len(ordered_arms)), sec, gid)
        prev = best.get(val)
        if prev is None or key < prev[0]:
            best[val] = (key, (cand[0], cand[1], gid))
    for val, (_key, (label, prop, gid)) in best.items():
        buckets.setdefault((label, prop), []).append(
            {"pid": val, "lookup": val, "gid": gid}
        )
    return buckets


def _pinned_unwind_arms(
    var: str,
    pins: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    loop_var: str,
    bodies: Sequence[str],
    *,
    params: dict[str, Any],
    prefix: str,
) -> list[str]:
    """Build ``UNWIND`` arms that keep the indexed ``(label, prop)`` match and
    pin it to the resolved node with ``id(var) = gid``."""
    arms: list[str] = []
    for idx, ((label, prop), pairs) in enumerate(pins.items()):
        pname = f"{prefix}_{idx}"
        params[pname] = [
            {
                "pid": p["pid"],
                "lookup": p.get("lookup") or p["pid"],
                "gid": p["gid"],
            }
            for p in pairs
        ]
        head = (
            f"UNWIND ${pname} AS pair "
            f"MATCH ({var}:{label} {{{prop}: pair.lookup}}) "
            f"WHERE id({var}) = pair.gid "
            f"WITH pair.pid AS {loop_var}, {var} "
        )
        arms.extend(head + body for body in bodies)
    return arms


def _resolve_indexed_anchor(
    g: Any,
    value: str,
    *,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
) -> tuple[str, str] | None:
    """Resolve which indexed ``(label, prop)`` anchors an entity id."""
    node = _resolve_indexed_anchor_node(g, value, labels=labels)
    return (node[0], node[1]) if node is not None else None


def _anchored_bodies(
    var: str,
    param: str,
    bodies: Sequence[str],
    resolved: tuple[str, str],
    *,
    gid_param: str | None = None,
    lookup_param: str | None = None,
) -> str:
    label, prop = resolved
    non_op = f"coalesce({var}.is_operator, false) = false AND {var}.op_type IS NULL"
    gid_clause = f"AND id({var}) = ${gid_param} " if gid_param else ""
    match_param = lookup_param or param
    return " UNION ".join(
        f"MATCH ({var}:{label} {{{prop}: ${match_param}}}) "
        f"WHERE {non_op} {gid_clause}"
        f"AND NOT {var}:Concept AND NOT {var}:ConceptScheme AND NOT {var}:Tag AND NOT {var}:GraphEvent "
        f"WITH {var} {body}"
        for body in bodies
    )


def _query_indexed_anchor(
    g: Any,
    var: str,
    param: str,
    value: str,
    bodies: Sequence[str],
    *,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
    resolved: tuple[str, str] | None = None,
    node_gid: int | None = None,
    lookup_value: str | None = None,
) -> list[Any]:
    if resolved is not None:
        if not _is_valid_anchor(resolved):
            return []
        if not _is_valid_gid(node_gid):
            if node_gid is not None:
                return []
            if resolved not in _entity_resolution_arms(labels):
                return []
            node = _resolve_indexed_anchor_node(
                g, lookup_value or value, labels=labels, anchor=resolved
            )
            if node is None:
                return []
            node_gid = node[2]
    elif node_gid is not None:
        return []
    else:
        node = _resolve_indexed_anchor_node(g, value, labels=labels)
        if node is None:
            return []
        resolved = (node[0], node[1])
        node_gid = node[2]
        lookup_value = value
    qparams: dict[str, Any] = {param: value, "_anchor_gid": int(node_gid)}
    lookup_param: str | None = None
    if isinstance(lookup_value, str) and lookup_value and lookup_value != value:
        lookup_param = "_anchor_val"
        qparams[lookup_param] = lookup_value
    return g.ro_query(
        _anchored_bodies(
            var, param, bodies, resolved, gid_param="_anchor_gid", lookup_param=lookup_param
        ),
        params=qparams,
    ).result_set


def _indexed_unwind_query(
    var: str,
    param: str,
    bodies: Sequence[str],
    *,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
    loop_var: str = "nid",
) -> str:
    """Build a UNION of per-label/per-property indexed UNWIND lookup arms."""
    arms: list[str] = []
    for body in bodies:
        for label in labels:
            for prop in _layer_prop_arms(label):
                arms.append(
                    f"UNWIND ${param} AS {loop_var} "
                    f"MATCH ({var}:{label} {{{prop}: {loop_var}}}) "
                    f"WITH {loop_var}, {var} {body}"
                )
    return " UNION ".join(arms)

# Approved canonical plain-language edge labels (ONTOLOGY §8; never `opposes` or `challenges`).
_EDGE_DISPLAY_LABELS: dict[tuple[str, str | None], str] = {
    ("supports", "->"): "Supports",
    ("supports", "<->"): "Mutually supportive",
    ("mutuallySupportive", "<->"): "Mutually supportive",
    ("mutuallySupportive", "->"): "Mutually supportive",
    ("refutes", "->"): "Refutes",
    ("refutes", "<-"): "Refutes",
    ("refutes", "<->"): "Contradicts",
    ("mutuallyExclusive", "<->"): "Contradicts",
    ("mutuallyExclusive", "->"): "Contradicts",
    ("addresses", "->"): "Works toward",
    ("measuredBy", "->"): "Measured by",
    ("hasTarget", "->"): "Target bar",
    ("hasPart", "<->"): "Includes",
    ("hasPart", "->"): "Includes",
    ("contains", "->"): "Includes",
    ("decomposesInto", "->"): "Decomposes into",
    ("partOf", "->"): "Part of",
    ("partOfSprint", "->"): "In sprint",
    ("dependsOn", "->"): "Depends on",
    ("dependsOn", "<-"): "Depends on",
    ("gatedBy", "->"): "Gated by",
    ("gatedBy", "<-"): "Gated by",
    ("access", "->"): "Accesses",
    ("ownedBy", "->"): "Accountable owner",
    ("ownedBy", "<-"): "Holds stake in",
    ("holds", "<-"): "Holds stake in",
    ("holds", "->"): "Holds stake in",
    ("managedBy", "->"): "Managed by",
    ("assignedTo", "->"): "Assigned to",
    ("serves", "->"): "Provides to",
    ("realises", "->"): "Implements",
    ("produces", "->"): "Produces",
    ("produces", "<-"): "Produced by",
    ("producedBy", "->"): "Produced by",
    ("producedBy", "<-"): "Produced by",
    ("causes", "->"): "Causes",
    ("transacts", "-"): "Transacts with",
    ("transacts", "->"): "Transacts with",
    ("funds", "-"): "Funds",
    ("funds", "->"): "Funds",
    ("fixes", "->"): "Fixes",
    ("manifests", "->"): "Manifests",
    ("blocks", "->"): "Blocks",
    ("protects", "->"): "Protects",
    ("related", "-"): "Related",
    ("consideredIn", "->"): "Considered option",
    ("selectedIn", "->"): "Chosen option",
}

_ACCESS_QUALIFIER_LABELS: dict[str, str] = {
    "read": "Reads",
    "write": "Writes",
    "read-write": "Reads & writes",
}

_LAYER_TO_SCHEME: dict[str, str] = {
    "Object": CORE_OBJECT_TYPES_SCHEME,
    "Subject": CORE_SUBJECT_TYPES_SCHEME,
    "Point": CORE_POINT_TYPES_SCHEME,
    "Event": CORE_EVENT_TYPES_SCHEME,
    "Source": CORE_SOURCE_TYPES_SCHEME,
    "Document": CORE_DOCUMENT_GENRES_SCHEME,
}

_ACTOR_BARE_KINDS = frozenset({
    "subject", "naturalperson", "legalperson", "organization",
    "team", "role", "agent", "customer", "competitor", "person", "org",
})
_PROBLEM_BARE_KINDS = frozenset({
    "problem", "bug", "incident", "risk", "technicaldebt",
    "defect", "outage", "customerproblem",
})
_EXECUTION_BARE_KINDS = frozenset({
    "project", "workitem", "epic", "issue", "card",
    "sprint", "actionitem", "campaign", "program",
})
_GOVERNANCE_CANONICAL_SLUGS = frozenset({
    "core:goal", "core:indicator", "core:target", "core:agreement",
    "core:rule", "core:standard", "core:budget", "core:spec",
    "core:outcome", "core:strategy", "core:plan",
})

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_DEFAULT_STRUCTURAL_OUT_PREDS = frozenset({"hasPart", "dependsOn", "decomposesInto"})
_DEFAULT_STRUCTURAL_IN_PREDS = frozenset({"addresses", "partOf"})
#: Wave 3D — declared delivery-chain semantics (Goal → Feature → Capability →
#: User Journey → Workflow → Requirement → Component) walked in both directions
#: so a cascade never stops dead at one hop.
_DELIVERY_CHAIN_SEMANTICS = frozenset({"realises", "serves", "produces"})
_DEFAULT_DELIVERY_CHAIN_PREDS = frozenset({"realises", "serves", "produces"})


class SenseMakingNotFoundError(LookupError):
    """Raised when an entity or decision does not exist or fails visibility."""


@runtime_checkable
class ReadVisibilityPolicy(Protocol):
    """Core-neutral read-visibility seam (#15824 forward contract)."""

    allowed_ids: frozenset[str] | None

    def allows_node(self, entity_id: str) -> bool:
        """Return True iff the caller may observe ``entity_id``."""


@runtime_checkable
class PromotionAuthorityPolicy(Protocol):
    """Auth-free OSS protocol hook for scoped promotion / supersession Lock-In (#16672).

    Self-hosted mode defaults ``can_promote`` to mirror ``can_write``; the private
    hosted layer injects scoped ``security_bindings`` without storing any ACL
    edges inside the knowledge graph (#2082).
    """

    def can_promote(self, entity_id: str) -> bool:
        """Return True iff the caller may approve/lock-in or restore ``entity_id``."""


@runtime_checkable
class WriteAuthorityPolicy(Protocol):
    """Auth-free OSS protocol hook for external writeback authority (#16672).

    Defaults to ``can_writeback: False`` until Wave 3C.1 wires external connector
    writeback; hosted layers inject scoped ``security_bindings``.
    """

    def can_writeback(self, entity_id: str) -> bool:
        """Return True iff the caller may perform external writeback for ``entity_id``."""


def resolve_item_capabilities(
    entity_id: str,
    *,
    can_write: bool,
    promotion_policy: PromotionAuthorityPolicy | None = None,
    write_authority_policy: WriteAuthorityPolicy | None = None,
) -> dict[str, bool]:
    """Resolve per-item ``{can_write, can_promote, can_writeback}`` capabilities.

    - ``can_promote`` delegates to ``promotion_policy`` when supplied, else
      mirrors ``can_write`` (self-hosted default).
    - ``can_writeback`` delegates to ``write_authority_policy`` when supplied,
      else defaults to ``False`` until Wave 3C.1.
    """
    can_write_flag = bool(can_write)
    if promotion_policy is not None:
        try:
            can_promote_flag = bool(promotion_policy.can_promote(entity_id))
        except Exception:
            can_promote_flag = False
    else:
        can_promote_flag = can_write_flag
    if write_authority_policy is not None:
        try:
            can_writeback_flag = bool(write_authority_policy.can_writeback(entity_id))
        except Exception:
            can_writeback_flag = False
    else:
        can_writeback_flag = False
    return {
        "can_write": can_write_flag,
        "can_promote": can_promote_flag,
        "can_writeback": can_writeback_flag,
    }


def _admit_node(visibility: ReadVisibilityPolicy | None, entity_id: object) -> bool:
    if not isinstance(entity_id, str) or not entity_id:
        return False
    if visibility is None:
        return True
    try:
        allowed_ids = getattr(visibility, "allowed_ids", None)
        if allowed_ids is not None and entity_id not in allowed_ids:
            return False
        allows = getattr(visibility, "allows_node", None)
        if callable(allows):
            return bool(allows(entity_id))
        # Fail closed: a policy object with no usable admission predicate
        # cannot prove visibility.
        return allowed_ids is not None and entity_id in allowed_ids
    except Exception:
        return False


def _visibility_admitter_reader(
    visibility: ReadVisibilityPolicy | None,
):
    if visibility is None:
        return None
    return lambda eid: _admit_node(visibility, eid)


def _admit_edge(
    visibility: ReadVisibilityPolicy | None,
    src_id: object,
    dst_id: object,
    operator_id: object = None,
    *,
    require_operator_id: bool = False,
) -> bool:
    if not (_admit_node(visibility, src_id) and _admit_node(visibility, dst_id)):
        return False
    if require_operator_id:
        if visibility is None:
            return True
        if not (isinstance(operator_id, str) and operator_id):
            return False
        return _admit_node(visibility, operator_id)
    return operator_id is None or _admit_node(visibility, operator_id)


def _safe_registry():
    try:
        return _get_registry()
    except Exception:  # pragma: no cover - defensive on unconfigured env
        return None


_SKOS_VALUE_FIELDS_CACHE: dict[tuple[Any, ...], tuple[tuple[str, ...], tuple[Any, ...], Any]] = {}
_SKOS_VALUE_FIELDS_LOCK = threading.Lock()
_RELATION_CATALOG_CACHE: dict[tuple[Any, ...], tuple[dict[str, Any], Any, tuple[Any, ...]]] = {}
_RELATION_CATALOG_LOCK = threading.Lock()
_WORK_KINDS_CACHE: dict[int, tuple[set[str], Any]] = {}
_WORK_KINDS_LOCK = threading.Lock()
_SPINE_RAW_KINDS_CACHE: dict[tuple[Any, ...], tuple[set[str], Any, tuple[Any, ...]]] = {}
_SPINE_RAW_KINDS_LOCK = threading.Lock()
_CACHE_MAX = 128


def _graph_is_empty(g: Any) -> bool:
    """True when the graph holds no data entity (metadata/journal scaffolding ignored)."""
    try:
        return not bool(g.ro_query(
            "MATCH (n) WHERE NOT n:Meta AND NOT n:Tag AND NOT n:GraphEvent "
            "AND NOT n:PackInstall AND NOT n:PackSelection RETURN 1 LIMIT 1"
        ).result_set)
    except Exception:
        return False


def _entity_id_of(props: Mapping[str, Any]) -> str | None:
    for key in ("id", "eventId", "url"):
        val = props.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _identity_prop_of(props: Mapping[str, Any]) -> str | None:
    """Return which canonical identity property supplies ``_entity_id_of(props)``."""
    for key in ("id", "eventId", "url"):
        val = props.get(key)
        if isinstance(val, str) and val:
            return key
    return None


def _anchor_for_node(
    labels: Sequence[str],
    props: Mapping[str, Any],
) -> tuple[str, str] | None:
    layer = _primary_layer(labels)
    prop = _identity_prop_of(props)
    if (
        layer in _INDEXED_ENTITY_LAYER_LABELS
        and prop is not None
        and (layer, prop) in _GOAL_JUDGEMENT_ANCHOR_ARMS
    ):
        return (layer, prop)
    return None


def _raw_kind_of(props: Mapping[str, Any], labels: Sequence[str]) -> str | None:
    for key in _KIND_PROP_KEYS:
        val = props.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if "Source" in labels:
        return "Source"
    if "Subject" in labels:
        return "Subject"
    if "Event" in labels:
        return "Event"
    if "Object" in labels:
        return "Object"
    if "Point" in labels:
        return "statement"
    return None


def _primary_layer(labels: Sequence[str]) -> str:
    for candidate in ("Object", "Subject", "Event", "Point", "Source"):
        if candidate in labels:
            return candidate
    return labels[0] if labels else "Object"


def _camel_to_title(raw: str) -> str:
    bare = raw.split(":", 1)[-1].replace("_", " ").replace("-", " ").strip()
    spaced = _CAMEL_RE.sub(r"\1 \2", bare)
    return " ".join(word.capitalize() for word in spaced.split()) or "Item"


def _kind_display_label(
    kind: str | None,
    labels: Sequence[str],
    registry: Any = None,
) -> str:
    if not kind:
        return _primary_layer(labels)
    reg = registry if registry is not None else _safe_registry()
    cache = getattr(reg, "concept_cache", None) if reg is not None else None
    if cache is not None:
        for probe in (kind, f"core:{kind}") if ":" not in kind else (kind,):
            try:
                hits = cache.resolve_by_label(probe)
            except Exception:
                hits = ()
            for rec in hits:
                if rec.slug == probe or rec.slug == f"core:{kind}":
                    return rec.pref_label
        # Also consult pack concept metadata when bare kind resolves cleanly
        bare = kind.split(":", 1)[-1]
        if bare != kind:
            try:
                hits = cache.resolve_by_label(f"core:{bare}")
            except Exception:
                hits = ()
            for rec in hits:
                if rec.slug == f"core:{bare}":
                    return rec.pref_label
    return _camel_to_title(kind)


def _format_ep_state(raw_props: Mapping[str, Any]) -> dict[str, Any]:
    raw_state = ep_state(
        confidence=raw_props.get("confidence"),
        posterior_alpha=raw_props.get("posterior_alpha"),
        ep_alpha=raw_props.get("ep_alpha"),
        posterior_beta=raw_props.get("posterior_beta"),
        ep_beta=raw_props.get("ep_beta"),
        baseline_set=raw_props.get("baseline_set") is True,
    )
    terminal = is_terminal_status(
        raw_props.get("status"),
        bool(raw_props.get("outdated")),
        is_closed=raw_props.get("isClosed"),
        stage_slot=raw_props.get("pipelineSlot"),
    )
    resolved = ep_state_resolve(raw_state, measured=not terminal)
    if resolved == EP_STATE_ABSENT:
        bval = None
        belief_label = "Unmeasured"
    else:
        bval = belief_value(
            confidence=raw_props.get("confidence"),
            posterior_alpha=raw_props.get("posterior_alpha"),
            posterior_beta=raw_props.get("posterior_beta"),
            ep_alpha=raw_props.get("ep_alpha"),
            ep_beta=raw_props.get("ep_beta"),
            round_to=4,
        )
        if bval is None:
            resolved = EP_STATE_ABSENT
            belief_label = "Unmeasured"
        elif resolved == EP_STATE_BASELINE:
            belief_label = "Starting estimate"
        else:
            belief_label = f"{round(float(bval) * 100)}% confidence"
    return {
        "ep_state": resolved,
        "belief": bval,
        "belief_label": belief_label,
        "is_terminal": terminal,
    }


def _project_node(
    raw_props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    registry: Any = None,
) -> dict[str, Any]:
    # #14593: compute ep_state, kind, and terminal status from RAW props BEFORE
    # publishable_payload strips internal fields on :Source / hybrid nodes.
    ep_info = _format_ep_state(raw_props)
    raw_kind = _raw_kind_of(raw_props, labels)
    layer = _primary_layer(labels)
    raw_status = raw_props.get("status")
    reported_status = status_as_reported(raw_status)
    goal_state = raw_props.get("goalState")
    pub = publishable_payload(dict(raw_props), list(labels))

    if "Source" in labels:
        title = (
            pub.get("title")
            or raw_props.get("title")
            or pub.get("name")
            or pub.get("url")
            or pub.get("id")
            or pub.get("eventId")
            or ""
        )
    elif "Point" in labels:
        title = pub.get("content") or pub.get("name") or pub.get("id") or ""
    else:
        title = (
            pub.get("name")
            or pub.get("url")
            or pub.get("id")
            or pub.get("eventId")
            or ""
        )

    is_draft = reported_status == "draft"
    if ep_info["is_terminal"]:
        lifecycle_badge = "Retired"
    elif is_draft:
        lifecycle_badge = "Draft"
    else:
        lifecycle_badge = "Active"

    eid = _entity_id_of(raw_props) or _entity_id_of(pub) or ""
    desc = pub.get("description")
    if not desc and "Event" in labels:
        raw_content = pub.get("content")
        if isinstance(raw_content, str) and raw_content.strip() and raw_content.strip() != str(title).strip():
            desc = raw_content.strip()
    return {
        "id": eid,
        "layer": layer,
        "labels": [lbl for lbl in labels if lbl in EPISTEMIC_LABELS or lbl == "Source"],
        "kind": raw_kind,
        "kind_label": _kind_display_label(raw_kind, labels, registry=registry),
        "title": str(title),
        "description": desc,
        "url": pub.get("url") if "Source" in labels else None,
        "status": reported_status or "live",
        "is_draft": is_draft,
        "is_terminal": ep_info["is_terminal"],
        "lifecycle_badge": lifecycle_badge,
        "goal_state": goal_state,
        "ep_state": ep_info["ep_state"],
        "belief": ep_info["belief"],
        "belief_label": ep_info["belief_label"],
        "created_at": pub.get("createdAt") or pub.get("startedAt"),
        "updated_at": pub.get("updatedAt"),
        "ended_at": pub.get("endedAt"),
    }


def _decision_node_role(node: Mapping[str, Any], goal_kinds: set[str]) -> str:
    """Classify a Decision-argument-graph node into its plain-language role."""
    kind = str(node.get("kind") or "").strip()
    lk = kind.lower()
    bare = lk.split(":", 1)[-1]
    gk = {str(k).lower() for k in goal_kinds}
    if lk in gk or bare == "goal":
        return "goal"
    if lk in _CRITERION_KIND_NAMES or bare in _CRITERION_KIND_NAMES:
        return "criterion"
    # #16673 review P2: unknown/generic entities are NOT criteria by default —
    # only an explicit criterion-role kind (or a Goal) is classified as one.
    return "claim"


def _ro_resolve_entity_with_gid(
    g: Any,
    entity_id: str,
    *,
    caches: Sequence[Any] = (),
    registry: Any = None,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
) -> tuple[list[str], dict[str, Any], int] | None:
    """Resolve one non-SKOS entity node along with its internal graph ID."""
    extra_fields = _skos_value_fields(caches=caches, registry=registry)
    scalar_map = _entity_scalar_map("n", extra_fields=extra_fields)
    queries = _entity_resolution_arms(labels)
    for label, prop in queries:
        if not _SAFE_LABEL_RE.match(label):  # pragma: no cover
            continue
        if prop not in _HOP_KEYS:
            continue
        rows = g.ro_query(
            f"MATCH (n:{label} {{{prop}: $eid}}) "
            f"WHERE {_NON_OPERATOR_CLAUSE} "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"RETURN id(n) AS gid, labels(n) AS labels, {scalar_map} AS props "
            f"ORDER BY {_anchor_secondary_expr('n', prop)} ASC, id(n) ASC LIMIT 1",
            params={"eid": entity_id},
        ).result_set
        if rows:
            gid = int(rows[0][0])
            lbls = list(rows[0][1] or [])
            props = dict(rows[0][2] or {})
            props.pop("embedding", None)
            props.pop("text", None)
            if is_operator_node(props):
                continue
            return lbls, props, gid
    return None


def _ro_resolve_entity_matches(
    g: Any,
    entity_id: str,
    *,
    caches: Sequence[Any] = (),
    registry: Any = None,
    labels: Sequence[str] = _INDEXED_ENTITY_LAYER_LABELS,
) -> list[tuple[list[str], dict[str, Any], int, str]]:
    """Resolve all distinct non-SKOS, non-operator entity nodes matching ``entity_id``."""
    extra_fields = _skos_value_fields(caches=caches, registry=registry)
    scalar_map = _entity_scalar_map("n", extra_fields=extra_fields)
    queries = _entity_resolution_arms(labels)
    out: list[tuple[list[str], dict[str, Any], int, str]] = []
    seen_gids: set[int] = set()
    for label, prop in queries:
        if not _SAFE_LABEL_RE.match(label):  # pragma: no cover
            continue
        if prop not in _HOP_KEYS:
            continue
        rows = g.ro_query(
            f"MATCH (n:{label} {{{prop}: $eid}}) "
            f"WHERE {_NON_OPERATOR_CLAUSE} "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"RETURN id(n) AS gid, labels(n) AS labels, {scalar_map} AS props "
            f"ORDER BY {_anchor_secondary_expr('n', prop)} ASC, id(n) ASC",
            params={"eid": entity_id},
        ).result_set
        for row in rows or ():
            gid = int(row[0])
            if gid in seen_gids:
                continue
            lbls = list(row[1] or [])
            props = dict(row[2] or {})
            props.pop("embedding", None)
            props.pop("text", None)
            if is_operator_node(props):
                continue
            seen_gids.add(gid)
            out.append((lbls, props, gid, label))
    return out


def _ro_resolve_entity(
    g: Any,
    entity_id: str,
    *,
    caches: Sequence[Any] = (),
    registry: Any = None,
) -> tuple[list[str], dict[str, Any]] | None:
    """Resolve one non-SKOS entity node by id, eventId, or url using ``ro_query``.

    Single-node ``LIMIT 1`` lookup projects scalar node properties (including
    canonical drift bindings and both built-in and graph-local SKOS
    ``behavior.values`` fields when ``caches``/``registry`` are provided) while
    excluding raw vector ``embedding`` arrays and full ``text`` blobs on the
    database side.
    """
    res = _ro_resolve_entity_with_gid(g, entity_id, caches=caches, registry=registry)
    return (res[0], res[1]) if res is not None else None


def _ro_resolve_batch(
    g: Any,
    entity_ids: Sequence[str],
    *,
    caches: Sequence[Any] = (),
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, dict[str, Any]]:
    requested = [eid for eid in dict.fromkeys(entity_ids) if isinstance(eid, str) and eid]
    if not requested:
        return {}
    out: dict[str, dict[str, Any]] = {}
    pending = set(requested)
    extra_fields = _skos_value_fields(caches=caches, registry=registry)
    scalar_map = _entity_scalar_map("n", extra_fields=extra_fields)
    all_arms = _entity_resolution_arms(_INDEXED_ENTITY_LAYER_LABELS)
    arm_rank = {arm: idx for idx, arm in enumerate(all_arms)}
    split_at = next(
        (i for i, arm in enumerate(all_arms) if arm[1] == "url" and arm[0] != "Source"),
        len(all_arms),
    )
    tiers = (all_arms[:split_at], all_arms[split_at:])
    for tier_arms in tiers:
        if not pending or not tier_arms:
            continue
        batch = sorted(pending)
        arms = [
            f"UNWIND $ids AS rid MATCH (n:{label} {{{prop}: rid}}) WITH rid, n "
            f"WHERE {_NON_OPERATOR_CLAUSE} "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"RETURN rid, {arm_rank[(label, prop)]} AS arm_idx, "
            f"{_anchor_secondary_expr('n', prop)} AS sec, "
            f"id(n) AS gid, labels(n), {scalar_map} AS props"
            for (label, prop) in tier_arms
        ]
        rows = g.ro_query(
            " UNION ".join(arms),
            params={"ids": batch},
        ).result_set
        ranked_rows = sorted(
            (r for r in (rows or ()) if r and len(r) >= 6),
            key=lambda r: (int(r[1]), int(r[2]), int(r[3])),
        )
        for req, arm_idx, _sec, _gid, lbls, raw_props in ranked_rows:
            if req not in pending:
                continue
            props_dict = dict(raw_props or {})
            if is_operator_node(props_dict):
                continue
            canonical = _entity_id_of(props_dict)
            if not canonical or not _admit_node(visibility, canonical):
                continue
            label = all_arms[int(arm_idx)][0]
            node = _project_node(props_dict, list(lbls or [label]), registry=registry)
            out[req] = node
            out.setdefault(canonical, node)
            pending.discard(req)
    return out


def _edge_display_label(
    predicate: str,
    mechanism: str | None = None,
    direction: str | None = None,
    registry: Any = None,
    *,
    semantics: str | None = None,
    qualifier: str | None = None,
) -> str:
    verb = (predicate or mechanism or "").strip()
    if semantics == "access" or verb == "access":
        if isinstance(qualifier, str) and qualifier.strip().lower() in _ACCESS_QUALIFIER_LABELS:
            return _ACCESS_QUALIFIER_LABELS[qualifier.strip().lower()]
        return "Accesses"
    if verb in ("contradicts", "CONTRADICTS") or (mechanism == "NAND" and direction == "<->"):
        return "Contradicts"
    if mechanism == "NAND" and verb not in ("mitigated_by",):
        return "Refutes"
    if verb == "IMPL":
        return "Mutually supportive" if direction == "<->" else "Supports"
    if verb == "NAND":
        return "Contradicts" if direction == "<->" else "Refutes"
    if verb == "supports" and direction == "<->":
        return "Mutually supportive"
    if verb in ("ownedBy", "holds") and direction == "<-":
        return "Holds stake in"
    key = (verb, direction)
    if key in _EDGE_DISPLAY_LABELS:
        return _EDGE_DISPLAY_LABELS[key]
    for (p, _), label in _EDGE_DISPLAY_LABELS.items():
        if p == verb:
            return label
    reg = registry if registry is not None else _safe_registry()
    sem = semantics
    if not sem and reg is not None and verb:
        try:
            for row in reg.list_relations():
                if row.get("predicate") == verb:
                    raw_sem = row.get("semantics")
                    sem = SEMANTICS_TRANSITION.get(raw_sem, raw_sem) if isinstance(raw_sem, str) else None
                    break
        except Exception:
            sem = None
    if sem == "hasPart":
        return "Includes"
    if sem == "addresses":
        return "Works toward"
    if sem == "dependsOn":
        return "Depends on"
    if sem == "causes":
        return "Causes"
    if sem == "serves":
        return "Provides to"
    if sem == "realises":
        return "Implements"
    if sem == "produces":
        return "Produces"
    if sem == "transacts":
        return "Transacts with"
    if sem == "ownedBy":
        return "Holds stake in" if direction == "<-" else "Accountable owner"
    if sem == "managedBy":
        return "Managed by"
    return _camel_to_title(verb).capitalize() if verb else "Related"


def _mitigation_row_entry(
    mit_id: str,
    raw_props: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """One mitigation Point's payload, or None when it is not live.

    The ONE shaper shared by the hot-graph read and the durable-record fault-in
    (#18042), so the two stores cannot shape a mitigation differently.
    """
    props = dict(raw_props or {})
    terminal = is_terminal_status(
        props.get("status"),
        bool(props.get("outdated")),
        is_closed=props.get("isClosed"),
        stage_slot=props.get("pipelineSlot"),
    )
    status = status_as_reported(props.get("status"))
    if terminal or status == "draft":
        return None
    charge = props.get("mitigation_charge")
    magnitude = props.get("mitigation_magnitude")
    strength = props.get("mitigation_strength")
    if charge is None and magnitude is None:
        eff_charge = MITIGATION_CHARGE_DEFAULT
        eff_magnitude = legacy_strength_grade(strength)
    else:
        eff_charge = charge or MITIGATION_CHARGE_DEFAULT
        eff_magnitude = magnitude or MITIGATION_MAGNITUDE_DEFAULT
    try:
        declared_mult = mitigation_multiplier(eff_charge, eff_magnitude)
    except ValueError:
        declared_mult = 2.0 if eff_charge == "increase" else 0.625
    raw_conf = belief_value(
        confidence=props.get("confidence"),
        posterior_alpha=props.get("posterior_alpha"),
        posterior_beta=props.get("posterior_beta"),
        ep_alpha=props.get("ep_alpha"),
        ep_beta=props.get("ep_beta"),
    )
    eff_factor = mitigation_modulator_for_row(
        strength,
        charge,
        magnitude,
        confidence=raw_conf if raw_conf is not None else 0.5,
    )
    content = str(props.get("content") or props.get("name") or "").removeprefix("[MITIGATION] ").strip()
    ep_info = _format_ep_state(props)
    return {
        "id": mit_id,
        "content": content,
        "charge": eff_charge,
        "magnitude": eff_magnitude,
        "multiplier": declared_mult,
        "effective_factor": round(eff_factor, 4),
        "action_label": "Raises relevance" if eff_charge == "increase" else "Lowers relevance",
        "ep_state": ep_info["ep_state"],
        "belief": ep_info["belief"],
        "belief_label": ep_info["belief_label"],
    }


def _mitigations_for_operators(
    g: Any,
    operator_ids: Sequence[str],
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if not operator_ids:
        return {}
    rows = g.ro_query(
        "UNWIND $ops AS op_id MATCH (op:Point {id: op_id}) WITH op_id, op "
        "MATCH (op)-[:mitigated_by]->(m:Point) "
        f"RETURN op.id, m.id, {_entity_scalar_map('m')} AS props",
        params={"ops": list(dict.fromkeys(operator_ids))},
    ).result_set
    by_op: dict[str, list[dict[str, Any]]] = {}
    for op_id, mit_id, raw_props in rows:
        if not op_id or not mit_id or not _admit_node(visibility, mit_id):
            continue
        entry = _mitigation_row_entry(mit_id, raw_props)
        if entry is None:
            continue
        by_op.setdefault(op_id, []).append(entry)
    return by_op


def _edge_signal_label(
    *,
    mechanism: str | None,
    src_belief: float | None,
    mitigations: Sequence[Mapping[str, Any]],
    predicate: str | None = None,
    semantics: str | None = None,
    qualifier: str | None = None,
    direction: str | None = None,
) -> tuple[str, float]:
    """Weighted epistemic signal label (NEVER raw +2/-1 counts)."""
    if mechanism == "related":
        return "Related", 0.0
    if predicate and predicate not in _ARGUMENT_PREDICATES and mechanism != "coherence":
        return (
            _edge_display_label(
                predicate,
                mechanism=mechanism,
                semantics=semantics,
                qualifier=qualifier,
                direction=direction,
            ),
            0.0,
        )
    if not isinstance(src_belief, (int, float)):
        # EP-state honesty: an unmeasured/absent source has no belief to
        # weigh. Never fabricate the neutral 0.5 as a support/refute weight.
        if mechanism == "coherence":
            return "Necessary condition", 0.0
        return "Unmeasured", 0.0
    base = float(src_belief)
    mod_factor = 1.0
    if mitigations:
        import math

        strongest = max(mitigations, key=lambda m: abs(math.log(max(float(m.get("effective_factor") or 1.0), 1e-6))))
        mod_factor = float(strongest.get("effective_factor") or 1.0)
    weighted = round(base * mod_factor, 4)
    if mechanism == "coherence":
        prefix = "Necessary condition"
    elif mechanism == "NAND":
        prefix = "Strong refutation" if weighted >= 0.7 else "Refutes" if weighted >= 0.45 else "Weak counterargument"
    else:
        prefix = "Strong support" if weighted >= 0.7 else "Supports" if weighted >= 0.45 else "Weak support"
    if mitigations:
        direction_note = "boosted link" if mod_factor > 1.0 else "mitigated link"
        return f"{prefix} · {direction_note}", weighted
    return prefix, weighted


def _filter_why_block(
    block: Mapping[str, Any] | None,
    target_id: str,
    visibility: ReadVisibilityPolicy | None,
) -> dict[str, Any] | None:
    """Redact denied entities/edges from a ``why`` block when ``visibility`` is set."""
    if block is None:
        return None
    out = dict(block)
    if visibility is None:
        return out

    pruned = False
    sup_list = list(out.get("support_chain") or ())
    filtered_sup = []
    for item in sup_list:
        pid = item.get("point_id")
        op_id = item.get("operator_id")
        if pid and _admit_edge(visibility, pid, target_id, operator_id=op_id):
            kept = dict(item)
            # The mitigation text rides the operator entry with no mitigation
            # node id to admit, so a policy-active block drops the text rather
            # than leaking a denied mitigation's reason.
            if kept.get("mitigation") is not None:
                kept["mitigation"] = None
            filtered_sup.append(kept)
        else:
            pruned = True
    out["support_chain"] = filtered_sup

    visible_nand_ids: set[str] | None = None
    if isinstance(out.get("conflicts"), Mapping):
        cdict = dict(out["conflicts"])
        raw_nands = list(cdict.get("nands") or ())
        filtered_nands = [
            n
            for n in raw_nands
            if n.get("point_id") and _admit_node(visibility, n.get("point_id"))
        ]
        if len(filtered_nands) != len(raw_nands):
            pruned = True
        visible_nand_ids = {
            str(n["point_id"]) for n in filtered_nands if n.get("point_id")
        }
        contested = bool(cdict.get("contested"))
        if pruned and (not filtered_nands or (sup_list and not out["support_chain"])):
            contested = False
        cdict["nands"] = filtered_nands
        cdict["contested"] = contested
        if not filtered_nands and not contested:
            out.pop("conflicts", None)
        else:
            out["conflicts"] = cdict

    if "nands" in out:
        nands = list(out.get("nands") or ())
        filtered_nands = [
            n
            for n in nands
            if n.get("point_id") and _admit_node(visibility, n.get("point_id"))
        ]
        if len(filtered_nands) != len(nands):
            pruned = True
        out["nands"] = filtered_nands
        visible_nand_ids = (visible_nand_ids or set()) | {
            str(n["point_id"]) for n in filtered_nands if n.get("point_id")
        }

    visible_tradeoff_ids: set[str] | None = None
    if "tradeoffs" in out:
        trs = list(out.get("tradeoffs") or ())
        filtered_trs = []
        for t in trs:
            if _admit_edge(visibility, target_id, t.get("point_id"), operator_id=t.get("operator_id")):
                kept = dict(t)
                if kept.get("mitigation") is not None:
                    kept["mitigation"] = None
                filtered_trs.append(kept)
        if len(filtered_trs) != len(trs):
            pruned = True
        out["tradeoffs"] = filtered_trs
        visible_tradeoff_ids = {
            str(t["point_id"]) for t in filtered_trs if t.get("point_id")
        }

    if isinstance(out.get("supersession"), Mapping):
        sup = dict(out["supersession"])
        sb = sup.get("superseded_by")
        if isinstance(sb, Mapping) and not _admit_node(visibility, sb.get("point_id")):
            sup["superseded_by"] = None
            sup["successor_label"] = None
            pruned = True
        sup["supersedes"] = [
            s for s in (sup.get("supersedes") or ()) if _admit_node(visibility, s.get("point_id"))
        ]
        out["supersession"] = sup

    if "assessment" in out:
        ass = list(out.get("assessment") or ())
        filtered_ass = []
        for a in ass:
            jid = a.get("judgement_id")
            iid = a.get("indicator_id")
            rid = (a.get("reading") or {}).get("point_id") if isinstance(a.get("reading"), Mapping) else None
            tid = (a.get("target") or {}).get("point_id") if isinstance(a.get("target"), Mapping) else None
            if (
                _admit_node(visibility, jid)
                and (not iid or _admit_node(visibility, iid))
                and (not rid or _admit_node(visibility, rid))
                and (not tid or _admit_node(visibility, tid))
            ):
                filtered_ass.append(a)
            else:
                pruned = True
        out["assessment"] = filtered_ass

    if isinstance(out.get("dig_deeper"), list):
        filtered_dig = []
        for hint in out["dig_deeper"]:
            if not isinstance(hint, Mapping):
                continue
            d_target = hint.get("target")
            if d_target and not _admit_node(visibility, d_target):
                continue
            d_kind = hint.get("kind")
            if d_kind == "nand" and (
                visible_nand_ids is not None and d_target not in visible_nand_ids
            ):
                continue
            if d_kind in ("alt", "tradeoff") and (
                visible_tradeoff_ids is not None and d_target not in visible_tradeoff_ids
            ):
                continue
            if d_kind in ("sup", "supports") and pruned and sup_list and not out["support_chain"]:
                continue
            filtered_dig.append(hint)
        out["dig_deeper"] = filtered_dig
    return out


_WORKSPACE_ROUTE_ALIASES: dict[str, str] = {
    "goal": "goals",
    "goals": "goals",
    "work": "work",
    "spine": "spine",
    "business-spine": "spine",
    "decision": "decisions",
    "decisions": "decisions",
    "model": "data-model",
    "data-model": "data-model",
    "entity": "entity",
}
_WORKSPACE_VALID_DRAWERS: frozenset[str] = frozenset({"clarify", "drift", "supersession"})
_WORKSPACE_OPTIONAL_ID_ROUTES: frozenset[str] = frozenset({"goals", "work", "spine", "decisions", "data-model"})


def build_workspace_url(
    route_kind: Literal[
        "goals",
        "work",
        "spine",
        "decisions",
        "data-model",
        "entity",
        "goal",
        "decision",
        "model",
        "business-spine",
    ],
    entity_id: str | None = None,
    *,
    graph_id: str | None = None,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    drawer: Literal["clarify", "drift", "supersession"] | str | None = None,
    hosted: bool = False,
) -> str | None:
    """Return Phase-1 canonical Web Map URL or ``None`` on unconfigured self-host/stdio."""
    canonical_kind = _WORKSPACE_ROUTE_ALIASES.get(str(route_kind or "").strip())
    if not canonical_kind:
        raise ValueError(f"Unsupported route_kind: {route_kind!r}")
    clean_id = entity_id.strip() if isinstance(entity_id, str) and entity_id.strip() else None
    if canonical_kind not in _WORKSPACE_OPTIONAL_ID_ROUTES and not clean_id:
        raise ValueError("entity_id must be a non-empty string")
    clean_drawer: str | None = None
    if drawer is not None and str(drawer).strip():
        cand_drawer = str(drawer).strip().lower()
        if cand_drawer not in _WORKSPACE_VALID_DRAWERS:
            raise ValueError(f"Unsupported drawer: {drawer!r}")
        clean_drawer = cand_drawer

    base = (os.environ.get("TORTOISE_DASHBOARD_URL") or "").strip().rstrip("/")
    if not base:
        if not hosted:
            return None
        base = _DEFAULT_HOSTED_DASHBOARD_URL
    if clean_id is None:
        url = f"{base}/#/map/{canonical_kind}"
    else:
        encoded_id = quote(clean_id, safe="")
        url = f"{base}/#/map/{canonical_kind}/{encoded_id}"

    query_parts: list[str] = []
    if isinstance(graph_id, str) and graph_id.strip() and graph_id.strip() != "default":
        query_parts.append(f"graph={quote(graph_id.strip(), safe='')}")
    for key, raw_val in (
        ("product", product),
        ("segment", segment),
        ("owner", owner),
        ("lifecycle", lifecycle),
        ("drawer", clean_drawer),
    ):
        if isinstance(raw_val, str) and raw_val.strip():
            query_parts.append(f"{key}={quote(raw_val.strip(), safe='')}")
    if query_parts:
        url += "?" + "&".join(query_parts)
    return url


def search_entities(
    sdk: Any,
    query: str,
    *,
    types: Sequence[str] | None = None,
    kinds: Sequence[str] | None = None,
    include_drafts: bool = True,
    limit: int = 20,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Query-first cross-layer entity search across Object/Subject/Event/Point."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    needle = (query or "").strip()
    cap = max(1, min(int(limit or 20), 100))
    if _graph_is_empty(g):
        return {"items": [], "query": needle, "count": 0}

    allowed_layers = (
        tuple(t for t in types if t in _SEARCH_LAYER_ORDER)
        if types
        else _SEARCH_LAYER_ORDER
    )
    allowed_kinds: set[str] | None = None
    if kinds:
        allowed_kinds = set()
        for k in kinds:
            if registry is not None:
                allowed_kinds |= set(registry.read_filter_kinds(k))
            else:
                allowed_kinds.add(k)

    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    fetch_cap = cap * 4

    caches = _concept_caches_for_proj(proj, registry)
    search_props_map = _entity_scalar_map(
        "n", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    kind_meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    goal_kinds = (
        set(registry.read_filter_kinds("goal"))
        if registry is not None
        else {"goal", "core:goal"}
    )

    for layer in allowed_layers:
        if needle:
            if layer == "Point":
                text_match = (
                    "(toLower(coalesce(n.name, '')) CONTAINS toLower($q) "
                    "OR toLower(coalesce(n.description, '')) CONTAINS toLower($q) "
                    "OR (NOT n:Source AND NOT n:Document "
                    "AND toLower(coalesce(n.content, '')) CONTAINS toLower($q)))"
                )
            else:
                text_match = (
                    "(toLower(coalesce(n.name, '')) CONTAINS toLower($q) "
                    "OR toLower(coalesce(n.description, '')) CONTAINS toLower($q) "
                    "OR toLower(coalesce(n.url, '')) CONTAINS toLower($q))"
                )
        else:
            text_match = "true"
        title_expr = "toLower(coalesce(n.name, n.description, n.content, n.url, ''))"
        order_clause = (
            f"ORDER BY CASE WHEN {title_expr} = toLower($q) THEN 0 "
            f"WHEN {title_expr} STARTS WITH toLower($q) THEN 1 ELSE 2 END, "
            f"{title_expr}, coalesce(n.id, n.eventId, n.url) "
            if needle else "ORDER BY coalesce(n.id, n.eventId, n.url) "
        )
        cypher = (
            f"MATCH (n:{layer}) "
            f"WHERE {_NON_OPERATOR_CLAUSE} "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"AND {text_match} "
            f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {search_props_map} AS props "
            f"{order_clause}"
            "SKIP $skip LIMIT $lim"
        )
        offset = 0
        layer_collected = 0
        while layer_collected < cap:
            rows = g.ro_query(
                cypher, params={"q": needle, "lim": fetch_cap, "skip": offset}
            ).result_set
            if not rows:
                break
            for eid, lbls, raw_props in rows:
                if not eid or eid in seen_ids or not _admit_node(visibility, eid):
                    continue
                props_dict = dict(raw_props or {})
                labels_list = list(lbls or [layer])
                node = _project_node(props_dict, labels_list, registry=registry)
                if node["is_terminal"]:
                    continue
                if not include_drafts and node["is_draft"]:
                    continue
                if allowed_kinds is not None:
                    raw_k = node.get("kind") or ""
                    if raw_k not in allowed_kinds and f"core:{raw_k}" not in allowed_kinds:
                        continue
                meta = _resolve_kind_metadata(
                    node.get("kind"),
                    node["layer"],
                    caches=caches,
                    registry=registry,
                    meta_cache=kind_meta_cache,
                )
                node["canonical_kind"] = meta["canonical_slug"]
                node["family"] = meta["family"]
                node["search_group"] = _search_group_for_node(
                    node, props_dict, meta, goal_kinds
                )
                seen_ids.add(eid)
                collected.append(node)
                layer_collected += 1
                if layer_collected >= cap:
                    break
            offset += len(rows)
            if len(rows) < fetch_cap:
                break

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
        title_lower = (item.get("title") or "").lower()
        q_lower = needle.lower()
        exact = 0 if q_lower and title_lower == q_lower else (1 if q_lower and title_lower.startswith(q_lower) else 2)
        layer_rank = _SEARCH_LAYER_ORDER.index(item["layer"]) if item["layer"] in _SEARCH_LAYER_ORDER else 9
        return (exact, layer_rank, title_lower)

    collected.sort(key=_sort_key)
    items = collected[:cap]
    dec_ids = [
        str(it["id"])
        for it in items
        if it.get("search_group") == "decision" and it.get("id")
    ]
    if dec_ids:
        counts = decision_participation_counts(
            g, dec_ids, admit=lambda eid: _admit_node(visibility, eid)
        )
        choice_set_dids, linked_goal_counts = _decision_structured_signals(
            g, proj, dec_ids, registry=registry, visibility=visibility
        )
        for it in items:
            if it.get("search_group") != "decision":
                continue
            did = str(it.get("id") or "")
            opt_cnt = counts.get(did, {}).get("option_count", 0)
            goal_cnt = linked_goal_counts.get(did, 0)
            is_structured = bool(opt_cnt > 0 or did in choice_set_dids or goal_cnt > 0)
            it["option_count"] = opt_cnt
            it["linked_goal_count"] = goal_cnt
            it["structured"] = is_structured
            it["decision_class"] = "structured" if is_structured else "logged_note"
    return {"items": items, "query": needle, "count": len(items)}


_RETRACTED_STATUSES: frozenset[str] = frozenset({
    "retracted",
    "superseded",
    "deprecated",
    "deleted",
})
_COMPLETED_WORK_STATUSES: frozenset[str] = frozenset({
    "done",
    "closed",
    "completed",
    "archived",
    "resolved",
    "shipped",
    "merged",
})
_FALLBACK_WORK_KINDS: frozenset[str] = frozenset({
    "WorkItem",
    "core:WorkItem",
    "Project",
    "core:Project",
    "epic",
    "dev:epic",
    "issue",
    "dev:issue",
    "pm:issue",
    "card",
    "pm:card",
    "theme",
    "dev:theme",
    "campaign",
    "marketing:campaign",
    "program",
    "initiative",
    "actionItem",
    "core:actionItem",
    "sprint",
    "pm:sprint",
})
_FALLBACK_FEATURE_KINDS: frozenset[str] = frozenset({
    "feature",
    "core:feature",
    "product-strategy:feature",
    "capability",
    "product-strategy:capability",
})
_FALLBACK_PRODUCT_KINDS: frozenset[str] = frozenset({
    "product",
    "core:product",
    "product-strategy:product",
    "component",
    "product-strategy:component",
    "dev:software",
})
_FALLBACK_SEGMENT_KINDS: frozenset[str] = frozenset({
    "customerSegment",
    "product-strategy:customerSegment",
    "segment",
    "market",
    "product-strategy:market",
    "marketing:audience",
    "audience",
})
_STEWARDSHIP_PREDS: frozenset[str] = frozenset({
    "ownedBy",
    "managedBy",
    "assignedTo",
    "holds",
    "authoredBy",
})


def _is_work_retracted(raw_props: Mapping[str, Any]) -> bool:
    raw_status = str(raw_props.get("status") or "").strip().lower()
    if raw_status in _RETRACTED_STATUSES:
        return True
    return bool(raw_props.get("outdated"))


def _is_work_done(raw_props: Mapping[str, Any]) -> bool:
    if _is_work_retracted(raw_props):
        return False
    if bool(raw_props.get("isClosed")):
        return True
    slot = str(raw_props.get("pipelineSlot") or "").strip().lower()
    if slot == "terminal":
        return True
    raw_status = str(raw_props.get("status") or "").strip().lower()
    return raw_status in _COMPLETED_WORK_STATUSES


def _resolve_lifecycle_flags(
    lifecycle: str | None,
    *,
    include_drafts: bool = False,
    include_completed: bool = False,
) -> tuple[bool, bool, str]:
    """Normalize lifecycle filter string + explicit flags into ``(drafts, completed, label)``."""
    eff_drafts = bool(include_drafts)
    eff_completed = bool(include_completed)
    tokens = [
        t.strip().lower()
        for t in str(lifecycle or "").split(",")
        if t.strip()
    ]
    for tok in tokens:
        if tok == "all":
            eff_drafts = True
            eff_completed = True
        elif tok in ("drafts", "include_drafts", "draft"):
            eff_drafts = True
        elif tok in ("completed", "archived", "include_completed", "closed", "done"):
            eff_completed = True
        elif tok == "active":
            pass
    if eff_drafts and eff_completed:
        norm = "all"
    elif eff_drafts:
        norm = "include_drafts"
    elif eff_completed:
        norm = "include_completed"
    else:
        norm = "active"
    return eff_drafts, eff_completed, norm


def _expand_filter_kinds(registry: Any, seeds: Sequence[str], fallback: frozenset[str]) -> set[str]:
    out = set(fallback)
    if registry is None:
        return out
    for seed in seeds:
        try:
            out |= set(registry.read_filter_kinds(seed))
        except Exception:
            continue
    return out


def _focus_match_ids_for_value(
    g: Any,
    value: str,
    *,
    subject_only: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> set[str]:
    """Return all visible entity IDs connected to a Focus Bar target (entity or SKOS concept/tag)."""
    needle = value.strip()
    if not needle:
        return set()
    needle_lower = needle.lower()
    target_pins: dict[tuple[str, str], list[dict[str, Any]]] = {}
    matched_ids: set[str] = set()
    seen_tgids: set[int] = set()
    target_labels = ("Subject",) if subject_only else ("Object", "Point", "Subject", "Event")

    target_arms: list[str] = []
    for label in target_labels:
        where = (
            "coalesce(t.is_operator, false) = false AND t.op_type IS NULL "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent"
        )
        for _lbl, prop in _entity_resolution_arms((label,)):
            target_arms.append(
                f"MATCH (t:{label} {{{prop}: $val}}) WHERE {where} "
                "RETURN {id: t.id, eventId: t.eventId, url: t.url} AS tkeys, "
                "labels(t) AS tlbls, id(t) AS tgid"
            )
        # Keep one label-scoped case-insensitive name fallback arm per layer.
        target_arms.append(
            f"MATCH (t:{label}) WHERE toLower(t.name) = $val_low "
            f"AND {where} "
            "RETURN {id: t.id, eventId: t.eventId, url: t.url} AS tkeys, "
            "labels(t) AS tlbls, id(t) AS tgid"
        )
    target_rows = g.ro_query(
        " UNION ".join(target_arms),
        params={"val": needle, "val_low": needle_lower},
    ).result_set

    for row in target_rows or ():
        if not row or len(row) < 3:
            continue
        tkeys_dict = dict(row[0] or {})
        tid = _entity_id_of(tkeys_dict)
        if not tid or not _admit_node(visibility, tid):
            continue
        matched_ids.add(tid)
        tgid = int(row[2]) if row[2] is not None else None
        if tgid is None or tgid in seen_tgids:
            continue
        pin = _pin_for_node(list(row[1] or ()), tkeys_dict, tgid)
        if pin is None:
            continue
        seen_tgids.add(tgid)
        arm, pin_gid, lookup = pin
        target_pins.setdefault(arm, []).append(
            {"pid": tid, "lookup": lookup, "gid": pin_gid}
        )

    if target_pins:
        # Direct edges (owner focus requires incoming stewardship; product/segment accepts either)
        dir_params: dict[str, Any] = {}
        if subject_only:
            dir_bodies = [
                (
                    "MATCH (e)-[r]->(t) "
                    f"WHERE type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                    "AND coalesce(e.is_operator, false) = false "
                    "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
                    "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys, "
                    "       tid AS tid, coalesce(r.label, type(r)) AS pred, r.direction AS dir"
                )
            ]
        else:
            dir_bodies = [
                (
                    "MATCH (t)-[r]-(e) "
                    f"WHERE type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                    "AND coalesce(e.is_operator, false) = false "
                    "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
                    "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys, "
                    "       tid AS tid, coalesce(r.label, type(r)) AS pred, r.direction AS dir"
                )
            ]
        dir_rows = g.ro_query(
            " UNION ".join(
                _pinned_unwind_arms(
                    "t", target_pins, "tid", dir_bodies, params=dir_params, prefix="fdir"
                )
            ),
            params=dir_params,
        ).result_set
        for ekeys, tid, pred, direction in dir_rows or ():
            if is_neutral_direction(direction):
                continue
            if subject_only and str(pred) not in _STEWARDSHIP_PREDS:
                continue
            eid = _entity_id_of(dict(ekeys or {}))
            if eid and tid and _admit_edge(visibility, eid, tid):
                matched_ids.add(eid)

        # Operator-mediated live edges (owner focus requires incoming stewardship)
        op_params: dict[str, Any] = {}
        op_in_body = (
            "MATCH (t)<-[r]-(op:Point {is_operator:true})<-[:INPUT {idx:0}]-(e) "
            f"WHERE {_live_stewardship_op_pred('op')} "
            "AND r.idx >= 1 AND coalesce(e.is_operator, false) = false "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
            "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys, "
            "       tid AS tid, {id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "       coalesce(op.direction, r.direction) AS dir, "
            "       op.label AS op_label, op.semantics AS op_sem"
        )
        op_bodies = [op_in_body]
        if not subject_only:
            op_bodies.append(
                "MATCH (t)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(e) "
                f"WHERE {_live_stewardship_op_pred('op')} "
                "AND r.idx >= 1 AND coalesce(e.is_operator, false) = false "
                "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
                "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
                "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys, "
                "       tid AS tid, {id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
                "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
                "       coalesce(op.direction, r.direction) AS dir, "
                "       op.label AS op_label, op.semantics AS op_sem"
            )
        op_rows = g.ro_query(
            " UNION ".join(
                _pinned_unwind_arms(
                    "t", target_pins, "tid", op_bodies, params=op_params, prefix="fop"
                )
            ),
            params=op_params,
        ).result_set
        for ekeys, tid, op_keys, pred, direction, op_label, op_sem in op_rows or ():
            if is_neutral_direction(direction):
                continue
            if subject_only and _stewardship_operator_pred(op_label, op_sem, str(pred)) is None:
                continue
            eid = _entity_id_of(dict(ekeys or {}))
            op_id = _entity_id_of(dict(op_keys or {}))
            if eid and tid and _admit_edge(
                visibility, eid, tid, operator_id=op_id, require_operator_id=True
            ):
                matched_ids.add(eid)

    if not subject_only:
        # SKOS Topic Concept / Tag matches via TAGGED or HAS_GENRE
        tag_arms = [
            f"MATCH (c:Concept {{{prop}: $val}}) WITH c "
            "MATCH (c)<-[:TAGGED|HAS_GENRE]-(e) "
            "WHERE coalesce(e.is_operator, false) = false "
            "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
            "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys"
            for prop in ("id", "slug")
        ]
        for label in ("Tag", "Concept"):
            tag_arms.append(
                f"MATCH (c:{label}) "
                "WHERE (c.id = $val OR c.slug = $val "
                "     OR toLower(coalesce(c.prefLabel, c.name, '')) = $val_low) "
                "WITH c "
                "MATCH (c)<-[:TAGGED|HAS_GENRE]-(e) "
                "WHERE coalesce(e.is_operator, false) = false "
                "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
                "RETURN DISTINCT {id: e.id, eventId: e.eventId, url: e.url} AS ekeys"
            )
        tag_rows = g.ro_query(
            " UNION ".join(tag_arms),
            params={"val": needle, "val_low": needle_lower},
        ).result_set
        for row in tag_rows or ():
            eid = _entity_id_of(dict(row[0] or {})) if row else None
            if eid and _admit_node(visibility, eid):
                matched_ids.add(eid)

    return matched_ids


def _focus_filter_allowed_ids(
    g: Any,
    *,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> set[str] | None:
    """Return intersection of visible IDs matching active Focus Bar slices, or ``None`` if unfiltered."""
    dims: list[set[str]] = []
    if isinstance(product, str) and product.strip():
        dims.append(_focus_match_ids_for_value(g, product, subject_only=False, visibility=visibility))
    if isinstance(segment, str) and segment.strip():
        dims.append(_focus_match_ids_for_value(g, segment, subject_only=False, visibility=visibility))
    if isinstance(owner, str) and owner.strip():
        dims.append(_focus_match_ids_for_value(g, owner, subject_only=True, visibility=visibility))
    if not dims:
        return None
    acc = set(dims[0])
    for s in dims[1:]:
        acc &= s
    return acc


_FOCUS_PRODUCT_KIND_TIERS: dict[str, int] = {
    "product-strategy:product": 0,
    "product": 0,
    "core:product": 0,
    "dev:software": 1,
    "software": 1,
    "product-strategy:component": 2,
    "component": 2,
}


def _spine_label_is_code_or_noise(name: object) -> bool:
    """True when a label is a code-symbol / bare-noise shape (#17142).

    The admission guard (#16987) stops NEW code symbols from being minted into
    Business Spine kinds; legacy rows minted before it still carry them, so read
    projections run the same single shape classifier over the LABEL — not through
    the kind gate, because these filters also read kinds the admission guard
    never classifies (`dev:software`, `core:product`, `marketing:audience`).
    """
    from .spine_kind_hygiene import is_code_or_noise_label

    return is_code_or_noise_label(name)


def _focus_product_kind_tier(item: Mapping[str, Any]) -> int:
    """Tier product options so real Products outrank Components/Topics in the cap."""
    if item.get("source") == "topic" or item.get("kind") == "topic":
        return 3
    kind = str(item.get("kind") or "").strip().lower()
    return _FOCUS_PRODUCT_KIND_TIERS.get(kind, 2)


_FOCUS_LIFECYCLE_OPTIONS: tuple[dict[str, str], ...] = (
    {"value": "active", "label": "Active only"},
    {"value": "include_drafts", "label": "Include drafts"},
    {"value": "include_completed", "label": "Include completed"},
    {"value": "all", "label": "All items"},
)


def _empty_focus_options() -> dict[str, Any]:
    return {
        "products": [],
        "segments": [],
        "owners": [],
        "lifecycles": [dict(item) for item in _FOCUS_LIFECYCLE_OPTIONS],
    }


def focus_bar_options(
    sdk: Any,
    *,
    include_drafts: bool = False,
    limit: int = 100,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return available Focus Bar slices (Products/Areas, Customer Segments, Owners/Teams)."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    cap = max(1, min(int(limit or 100), 200))

    product_kinds = sorted(
        _expand_filter_kinds(
            registry,
            ("product-strategy:product", "product-strategy:component", "dev:software"),
            _FALLBACK_PRODUCT_KINDS,
        )
    )
    segment_kinds = sorted(
        _expand_filter_kinds(
            registry,
            ("product-strategy:customerSegment", "product-strategy:market", "marketing:audience"),
            _FALLBACK_SEGMENT_KINDS,
        )
    )
    node_map = _entity_scalar_map("n")
    node_pred = (
        "coalesce(n.is_operator, false) = false "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
    )
    arms = [
        f"MATCH (n:Object) WHERE n.objectKind IN $product_kinds AND {node_pred}"
        "RETURN 'product' AS bucket, coalesce(n.id, n.eventId, n.url) AS eid, null AS cid, null AS clabel, "
        f"labels(n) AS labels, {node_map} AS props",
        f"MATCH (n:Object) WHERE n.objectKind IN $segment_kinds AND {node_pred}"
        "RETURN 'segment' AS bucket, coalesce(n.id, n.eventId, n.url) AS eid, null AS cid, null AS clabel, "
        f"labels(n) AS labels, {node_map} AS props",
        "MATCH (s:Subject) WHERE coalesce(s.is_operator, false) = false "
        "AND NOT s:Concept AND NOT s:ConceptScheme AND NOT s:Tag AND NOT s:GraphEvent "
        "RETURN 'owner' AS bucket, coalesce(s.id, s.eventId, s.url) AS eid, null AS cid, null AS clabel, "
        f"labels(s) AS labels, {_entity_scalar_map('s')} AS props",
    ]
    tag_body = (
        "WHERE coalesce(c.prefLabel, c.name) IS NOT NULL "
        "WITH c "
        "MATCH (c)<-[:TAGGED]-(e) "
        "WHERE coalesce(e.is_operator, false) = false "
        "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
        "RETURN 'tag' AS bucket, "
        "       CASE WHEN coalesce(e.id, '') <> '' THEN e.id "
        "            WHEN coalesce(e.eventId, '') <> '' THEN e.eventId "
        "            ELSE e.url END AS eid, "
        "       coalesce(c.slug, c.id, c.prefLabel, c.name) AS cid, "
        "       coalesce(c.prefLabel, c.name) AS clabel, null AS labels, null AS props"
    )
    for label in ("Concept", "Tag"):
        arms.append(f"MATCH (c:{label}) {tag_body}")

    rows = g.ro_query(
        " UNION ALL ".join(arms),
        params={"product_kinds": product_kinds, "segment_kinds": segment_kinds},
    ).result_set

    products: list[dict[str, Any]] = []
    seen_prod: set[str] = set()
    segments: list[dict[str, Any]] = []
    seen_seg: set[str] = set()
    owners: list[dict[str, Any]] = []
    seen_own: set[str] = set()
    seen_tag_labels: set[str] = set()
    product_entity_labels: set[str] = set()
    bucket_rank = {"product": 0, "tag": 1, "segment": 2, "owner": 3}
    ordered_rows = sorted(rows or (), key=lambda row: bucket_rank.get(row[0], 9))
    for bucket, eid, cid, clabel, lbls, raw_props in ordered_rows:
        if bucket == "product":
            props = dict(raw_props or {})
            eid_eff = _entity_id_of(props) or (str(eid) if isinstance(eid, str) and eid else None)
            if not eid_eff or eid_eff in seen_prod or not _admit_node(visibility, eid_eff):
                continue
            node = _project_node(props, list(lbls or ["Object"]), registry=registry)
            if node["is_terminal"] or (not include_drafts and node["is_draft"]):
                continue
            if _spine_label_is_code_or_noise(node["title"]):
                continue
            seen_prod.add(eid_eff)
            product_entity_labels.add(str(node["title"]).strip().lower())
            products.append({
                "id": eid_eff,
                "label": node["title"],
                "kind": node["kind"],
                "kind_label": node["kind_label"],
                "source": "entity",
            })
        elif bucket == "tag":
            if not cid or not clabel or not _admit_node(visibility, eid):
                continue
            clean_label = str(clabel).strip()
            if (
                not clean_label
                or _spine_label_is_code_or_noise(clean_label)
                or clean_label.lower() in seen_tag_labels
                or clean_label.lower() in product_entity_labels
                or str(cid) in seen_prod
            ):
                continue
            seen_prod.add(str(cid))
            seen_tag_labels.add(clean_label.lower())
            products.append({
                "id": str(cid),
                "label": clean_label,
                "kind": "topic",
                "kind_label": "Topic",
                "source": "topic",
            })
        elif bucket == "segment":
            props = dict(raw_props or {})
            eid_eff = _entity_id_of(props) or (str(eid) if isinstance(eid, str) and eid else None)
            if not eid_eff or eid_eff in seen_seg or not _admit_node(visibility, eid_eff):
                continue
            node = _project_node(props, list(lbls or ["Object"]), registry=registry)
            if node["is_terminal"] or (not include_drafts and node["is_draft"]):
                continue
            if _spine_label_is_code_or_noise(node["title"]):
                continue
            seen_seg.add(eid_eff)
            segments.append({
                "id": eid_eff,
                "label": node["title"],
                "kind": node["kind"],
                "kind_label": node["kind_label"],
                "source": "entity",
            })
        elif bucket == "owner":
            props = dict(raw_props or {})
            eid_eff = _entity_id_of(props) or (str(eid) if isinstance(eid, str) and eid else None)
            if not eid_eff or eid_eff in seen_own or not _admit_node(visibility, eid_eff):
                continue
            raw_skind = str(props.get("subjectKind") or "").strip().lower()
            if raw_skind.endswith("competitor"):
                continue
            node = _project_node(props, list(lbls or ["Subject"]), registry=registry)
            if node["is_terminal"] or (not include_drafts and node["is_draft"]):
                continue
            if _spine_label_is_code_or_noise(node["title"]):
                continue
            seen_own.add(eid_eff)
            owners.append({
                "id": eid_eff,
                "label": node["title"],
                "kind": node["kind"],
                "kind_label": node["kind_label"],
            })
    products.sort(
        key=lambda x: (_focus_product_kind_tier(x), x["label"].lower(), x["id"])
    )
    segments.sort(key=lambda x: x["label"].lower())
    owners.sort(key=lambda x: x["label"].lower())
    return {
        "products": products[:cap],
        "segments": segments[:cap],
        "owners": owners[:cap],
        "lifecycles": [dict(item) for item in _FOCUS_LIFECYCLE_OPTIONS],
    }


def _direct_edge_stored_label(raw_label: Any, mechanism: str | None) -> str | None:
    """Preserve stored direct-edge `r.label` separately from `predicate`.

    Returns the stored label verbatim when present, `""` for unlabelled
    epistemic direct edges (distinguishing absent labels from literal
    `'IMPL'`/`'NAND'`/`'coherence'` labels), and `None` otherwise.
    """
    if raw_label is not None:
        return str(raw_label)
    if mechanism in ("IMPL", "NAND", "coherence"):
        return ""
    return None


def list_sense_making_goals(
    sdk: Any,
    *,
    include_drafts: bool = False,
    include_completed: bool = False,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    limit: int = 50,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """List live (and optionally draft/completed) Goal entities via ``read_filter_kinds('goal')``."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    goal_kinds = (
        sorted(set(registry.read_filter_kinds("goal")))
        if registry is not None
        else ["goal", "core:goal"]
    )
    cap = max(1, min(int(limit or 50), 200))
    eff_drafts, eff_completed, _norm_lifecycle = _resolve_lifecycle_flags(
        lifecycle, include_drafts=include_drafts, include_completed=include_completed
    )
    focus_allowed = _focus_filter_allowed_ids(
        g, product=product, segment=segment, owner=owner, visibility=visibility
    )

    goal_map = _entity_scalar_map("n")
    rows = g.ro_query(
        "MATCH (n:Object) WHERE n.objectKind IN $kinds "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        f"RETURN n.id AS eid, labels(n) AS labels, {goal_map} AS props "
        "UNION ALL "
        "MATCH (n:Point) WHERE n.pointKind IN $kinds AND coalesce(n.is_operator, false) = false "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        f"RETURN n.id AS eid, labels(n) AS labels, {goal_map} AS props",
        params={"kinds": goal_kinds},
    ).result_set

    goals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for eid, lbls, raw_props in rows:
        if not eid or eid in seen or not _admit_node(visibility, eid):
            continue
        if focus_allowed is not None and eid not in focus_allowed:
            continue
        props_dict = dict(raw_props or {})
        if _is_work_retracted(props_dict):
            continue
        node = _project_node(props_dict, list(lbls or []), registry=registry)
        is_done = _is_work_done(props_dict)
        if node["is_terminal"] and not (eff_completed and is_done):
            continue
        if not eff_drafts and node["is_draft"]:
            continue
        seen.add(eid)
        goals.append(node)

    goals.sort(key=lambda g_item: (g_item.get("title") or "").lower())
    capped_goals = goals[:cap]
    if capped_goals:
        _gids_all = [item["id"] for item in capped_goals]
        _goal_layer_groups = _group_ids_by_layer(
            [(item["id"], [item.get("layer") or "Object"]) for item in capped_goals]
        )
        _caches = _concept_caches_for_proj(proj, registry)
        _meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
        _catalog = _build_relation_catalog(registry, caches=_caches, meta_cache=_meta_cache)
        _owners_map = _collect_owners_for_entities(
            g,
            _gids_all,
            caches=_caches,
            registry=registry,
            meta_cache=_meta_cache,
            catalog=_catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_goal_layer_groups,
        )
        _goal_kinds_set = {str(k).strip().lower() for k in goal_kinds if k}
        _work_counts = _collect_goal_work_counts(
            g,
            _gids_all,
            goal_kinds_lower=_goal_kinds_set,
            caches=_caches,
            registry=registry,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_goal_layer_groups,
        )
        for _gitem in capped_goals:
            _gid = _gitem["id"]
            _wc = _work_counts.get(_gid) or {"open_work_count": 0, "closed_work_count": 0}
            _gitem["owners"] = _owners_map.get(_gid, [])
            _gitem["open_work_count"] = _wc["open_work_count"]
            _gitem["closed_work_count"] = _wc["closed_work_count"]
    goal_edges: list[dict[str, Any]] = []
    if len(capped_goals) >= 2:
        gids = [item["id"] for item in capped_goals]
        belief_by_gid = {item["id"]: item.get("belief") for item in capped_goals}
        raw_edges: list[dict[str, Any]] = []
        op_edge_body = (
            "MATCH (a)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(b) "
            "WHERE (b.id IN $gids OR b.eventId IN $gids) "
            "AND type(r) IN ['IMPL', 'NAND', 'hasPart', 'coherence'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND a <> b "
            "RETURN coalesce(a.id, a.eventId) AS aid, coalesce(b.id, b.eventId) AS bid, "
            "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
            "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "       coalesce(op.direction, r.direction, '->') AS dir"
        )
        op_rows = g.ro_query(
            _indexed_unwind_query(
                "a", "gids", [op_edge_body],
                labels=("Object", "Point"), loop_var="gid",
            ),
            params={"gids": gids},
        ).result_set
        for aid, bid, op_id, mech, pred, direction in op_rows:
            if not aid or not bid or aid == bid or not _admit_edge(visibility, aid, bid, operator_id=op_id):
                continue
            if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn") or pred in _SKOS_EXCLUDED_RELS or direction == "-":
                continue
            raw_edges.append({
                "from_id": aid,
                "to_id": bid,
                "operator_id": op_id,
                "edge_kind": "operator",
                "mechanism": mech,
                "predicate": pred,
                "direction": direction,
            })

        dir_edge_body = (
            "MATCH (a)-[r]->(b) "
            "WHERE (b.id IN $gids OR b.eventId IN $gids) "
            f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND a <> b "
            "RETURN coalesce(a.id, a.eventId) AS aid, coalesce(b.id, b.eventId) AS bid, "
            "       type(r) AS mech, coalesce(r.label, type(r)) AS pred, "
            "       r.label AS raw_label, coalesce(r.direction, '->') AS dir"
        )
        dir_rows = g.ro_query(
            _indexed_unwind_query(
                "a", "gids", [dir_edge_body],
                labels=("Object", "Point"), loop_var="gid",
            ),
            params={"gids": gids},
        ).result_set
        for aid, bid, mech, pred, raw_label, direction in dir_rows:
            if not aid or not bid or aid == bid or not _admit_edge(visibility, aid, bid):
                continue
            if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn") or pred in _SKOS_EXCLUDED_RELS or direction == "-":
                continue
            raw_edges.append({
                "from_id": aid,
                "to_id": bid,
                "operator_id": None,
                "edge_kind": "direct",
                "mechanism": mech,
                "predicate": pred,
                "label": _direct_edge_stored_label(raw_label, mech),
                "direction": direction,
            })

        op_ids = [r["operator_id"] for r in raw_edges if r["operator_id"]]
        mit_by_op = _mitigations_for_operators(g, op_ids, visibility=visibility)
        seen_goal_edges: set[tuple[str, str, str, str | None]] = set()
        for rec in raw_edges:
            ekey = (rec["from_id"], rec["to_id"], rec["predicate"], rec["operator_id"])
            if ekey in seen_goal_edges:
                continue
            seen_goal_edges.add(ekey)
            mits = mit_by_op.get(rec["operator_id"], []) if rec["operator_id"] else []
            fwd, bwd = direction_flows(rec["direction"])
            src_belief = belief_by_gid.get(rec["to_id"] if (bwd and not fwd) else rec["from_id"])
            sig_label, w_score = _edge_signal_label(
                mechanism=rec["mechanism"],
                src_belief=src_belief,
                mitigations=mits,
                predicate=rec["predicate"],
            )
            goal_edge = {
                "id": rec["operator_id"] or f"{rec['from_id']}::{rec['predicate']}::{rec['to_id']}",
                "from_id": rec["from_id"],
                "to_id": rec["to_id"],
                "predicate": rec["predicate"],
                "display_label": _edge_display_label(
                    rec["predicate"],
                    mechanism=rec["mechanism"],
                    direction=rec["direction"],
                    registry=registry,
                ),
                "mechanism": rec["mechanism"],
                "epistemic": rec["mechanism"] in ("IMPL", "NAND", "coherence"),
                "direction": rec["direction"],
                "edge_kind": rec["edge_kind"],
                "operator_id": rec["operator_id"],
                "mitigations": mits,
                "signal_label": sig_label,
                "signal_weight": w_score,
            }
            if rec.get("label") is not None:
                goal_edge["label"] = rec["label"]
            goal_edges.append(goal_edge)

    # `truncated` tells the client that `edges` only span the capped slice, so an
    # edge-less goal cannot be reported as unplaced (the UI's Standalone tray).
    return {
        "goals": capped_goals,
        "edges": goal_edges,
        "count": len(capped_goals),
        "truncated": len(goals) > cap,
    }


def _quantity_from_props(props: Mapping[str, Any]) -> float | None:
    """Read a canonical quantity from scalar or quantityMinor/quantityExponent."""
    scalar = props.get("quantity")
    if scalar is not None:
        return scalar
    minor = props.get("quantityMinor")
    exponent = props.get("quantityExponent")
    if minor is None or exponent is None:
        return None
    if isinstance(minor, bool) or isinstance(exponent, bool) or not isinstance(exponent, int):
        return None
    if not (0 <= exponent <= 9):
        return None
    try:
        return float(minor) / (10 ** exponent)
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None


def _extract_target_payload(raw_props: Mapping[str, Any], labels: Sequence[str], *, registry: Any = None) -> dict[str, Any]:
    base = _project_node(raw_props, labels, registry=registry)
    comp = raw_props.get("comparator")
    norm_comp = canonical_comparator(comp) if isinstance(comp, str) else comp
    threshold = raw_props.get("threshold")
    dwell = raw_props.get("dwell")
    return {
        **base,
        "comparator": norm_comp,
        "threshold": threshold,
        "dwell": dwell if dwell is not None else 1,
        "amount_minor": raw_props.get("amountMinor"),
        "currency": raw_props.get("currency"),
        "basis_points": raw_props.get("basisPoints"),
        "quantity": _quantity_from_props(raw_props),
        "verbatim": raw_props.get("verbatim"),
    }


def _supplement_reading_fallbacks(
    g: Any,
    indicator_id: str,
    reading_ids: Sequence[str],
    *,
    indicator_label: str | None = None,
    indicator_anchor: tuple[str, str] | None = None,
    indicator_gid: int | None = None,
) -> dict[str, dict[str, Any]]:
    if not reading_ids:
        return {}
    if indicator_gid is not None and not _is_valid_gid(indicator_gid):
        return {}
    if indicator_anchor is not None:
        if not _is_valid_anchor(indicator_anchor):
            return {}
        lbl, prop = indicator_anchor
        label_clause = f":{lbl}"
        id_clause = f"o.{prop} = $iid"
    else:
        label_clause = (
            f":{indicator_label}"
            if indicator_label and indicator_label in _INDEXED_ENTITY_LAYER_LABELS
            else ""
        )
        id_clause = "(o.id = $iid OR o.eventId = $iid OR o.url = $iid)"
    gid_clause = "AND id(o) = $ind_gid " if indicator_gid is not None else ""
    reading_body = (
        f"MATCH (e)-[:aboutObject]->(o{label_clause}) "
        f"WHERE {id_clause} {gid_clause}"
        "AND coalesce(o.is_operator, false) = false AND o.op_type IS NULL "
        "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
        "RETURN coalesce(e.id, e.eventId), e.amountMinor, e.currency, e.basisPoints, "
        "e.quantityMinor, e.quantityExponent, e.verbatim, e.name"
    )
    params: dict[str, Any] = {"iid": indicator_id, "rids": list(reading_ids)}
    if indicator_gid is not None:
        params["ind_gid"] = indicator_gid
    rows = g.ro_query(
        _indexed_unwind_query(
            "e", "rids", [reading_body],
            labels=("Event",), loop_var="rid",
        ),
        params=params,
    ).result_set
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not r or not r[0]:
            continue
        quantity = None
        if (r[4] is not None and isinstance(r[5], int)
                and not isinstance(r[5], bool) and 0 <= r[5] <= 9):
            try:
                quantity = float(r[4]) / (10 ** r[5])
            except (TypeError, ValueError, OverflowError, ZeroDivisionError):
                quantity = None
        out[r[0]] = {
            "amount_minor": r[1],
            "currency": r[2],
            "basis_points": r[3],
            "quantity": quantity,
            "verbatim": r[6],
            "name": r[7],
        }
    return out


def _collect_indicator_surface(
    sdk: Any,
    g: Any,
    goal_id: str,
    *,
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
    include_drafts: bool = True,
    goal_anchor: tuple[str, str] | None = None,
    goal_gid: int | None = None,
    goal_lookup: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    indicator_kinds = (
        set(registry.read_filter_kinds("indicator"))
        if registry is not None
        else {"indicator", "core:indicator", "dev:doraMetric"}
    )

    if goal_anchor is not None and not _is_valid_anchor(goal_anchor):
        return [], []
    if _is_valid_gid(goal_gid) and goal_anchor is not None:
        goal_lookup_val = goal_lookup if isinstance(goal_lookup, str) and goal_lookup else goal_id
    elif goal_gid is not None:
        return [], []
    else:
        goal_node = _resolve_indexed_anchor_node(g, goal_lookup or goal_id, anchor=goal_anchor)
        goal_anchor = (goal_node[0], goal_node[1]) if goal_node is not None else None
        goal_gid = goal_node[2] if goal_node is not None else None
        goal_lookup_val = (goal_lookup or goal_id) if goal_node is not None else None
    ind_map = _entity_scalar_map("ind")
    ind_bodies = [
        (
            "MATCH (g)-[r:measuredBy]->(ind) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag AND NOT ind:GraphEvent "
            "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), "
            f"{ind_map} AS props, null AS op_id, id(ind) AS ind_gid"
        ),
        (
            "MATCH (g)-[r:IMPL]->(ind) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) "
            "AND r.label = 'measuredBy' AND coalesce(r.direction, '->') <> '-' "
            "AND coalesce(ind.is_operator, false) = false "
            "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag AND NOT ind:GraphEvent "
            "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), "
            f"{ind_map} AS props, null AS op_id, id(ind) AS ind_gid"
        ),
        (
            "MATCH (g)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(ind) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) "
            "AND coalesce(op.label, r.label, '') = 'measuredBy' "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND g <> ind "
            "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag AND NOT ind:GraphEvent "
            "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), "
            f"{ind_map} AS props, op.id AS op_id, id(ind) AS ind_gid"
        ),
    ]
    goal_params: dict[str, Any] = {"gid": goal_id, "_goal_gid": goal_gid}
    goal_lookup_param: str | None = None
    if goal_lookup_val and goal_lookup_val != goal_id:
        goal_lookup_param = "_goal_val"
        goal_params[goal_lookup_param] = goal_lookup_val
    ind_rows = (
        g.ro_query(
            _anchored_bodies(
                "g", "gid", ind_bodies, goal_anchor,
                gid_param="_goal_gid", lookup_param=goal_lookup_param,
            ),
            params=goal_params,
        ).result_set
        if goal_anchor is not None and goal_gid is not None
        else []
    )

    indicators: list[dict[str, Any]] = []
    seen_ind: set[str] = set()

    for iid, lbls, raw_props, op_id, ind_gid in ind_rows:
        if not iid or iid in seen_ind or not _admit_edge(visibility, goal_id, iid, operator_id=op_id):
            continue
        ind_gid_int = int(ind_gid) if ind_gid is not None else None
        props = dict(raw_props or {})
        if is_operator_node(props):
            continue
        labels_list = list(lbls or [])
        ind_layer = _primary_layer(labels_list)
        ind_anchor_labels = (
            (ind_layer,)
            if ind_layer in _INDEXED_ENTITY_LAYER_LABELS
            else _INDEXED_ENTITY_LAYER_LABELS
        )
        ind_label_hint = ind_layer if ind_layer in _INDEXED_ENTITY_LAYER_LABELS else None
        ind_pin = _pin_for_node(labels_list, props, ind_gid_int)
        ind_anchor, _, ind_lookup = _unpack_pin(ind_pin)
        ind_read_key = ind_lookup or iid
        node = _project_node(props, labels_list, registry=registry)
        if node["is_terminal"] or (not include_drafts and node["is_draft"]):
            continue
        seen_ind.add(iid)

        # Targets attached via hasTarget to this indicator only (goal-level
        # targets are collected by the standalone query below).
        tgt_map = _entity_scalar_map("t")
        tgt_bodies = [
            (
                "MATCH (src)-[r:hasTarget]->(t) "
                "WHERE (src.id = $iid OR src.eventId = $iid OR src.url = $iid) "
                "AND coalesce(src.is_operator, false) = false AND src.op_type IS NULL "
                "AND coalesce(r.direction, '->') <> '-' "
                "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
                "RETURN coalesce(t.id, t.eventId, t.url) AS tid, labels(t), "
                f"{tgt_map} AS props, null AS op_id"
            ),
            (
                "MATCH (src)-[r:IMPL]->(t) "
                "WHERE (src.id = $iid OR src.eventId = $iid OR src.url = $iid) "
                "AND coalesce(src.is_operator, false) = false AND src.op_type IS NULL "
                "AND r.label = 'hasTarget' AND coalesce(r.direction, '->') <> '-' "
                "AND coalesce(t.is_operator, false) = false "
                "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
                "RETURN coalesce(t.id, t.eventId, t.url) AS tid, labels(t), "
                f"{tgt_map} AS props, null AS op_id"
            ),
            (
                "MATCH (src)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
                "WHERE (src.id = $iid OR src.eventId = $iid OR src.url = $iid) "
                "AND coalesce(src.is_operator, false) = false AND src.op_type IS NULL "
                "AND coalesce(op.label, r.label, '') = 'hasTarget' "
                "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
                "AND coalesce(op.direction, r.direction, '->') <> '-' "
                "AND r.idx >= 1 AND src <> t "
                "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
                "RETURN coalesce(t.id, t.eventId, t.url) AS tid, labels(t), "
                f"{tgt_map} AS props, op.id AS op_id"
            ),
        ]
        tgt_rows = _query_indexed_anchor(
            g,
            "src",
            "iid",
            iid,
            tgt_bodies,
            labels=ind_anchor_labels,
            resolved=ind_anchor,
            node_gid=ind_gid_int,
            lookup_value=ind_lookup,
        )
        targets: list[dict[str, Any]] = []
        seen_tgt: set[str] = set()
        for tid, tlbls, tprops, op_id in tgt_rows:
            if not tid or tid in seen_tgt or not _admit_edge(visibility, iid, tid, operator_id=op_id):
                continue
            t_dict = dict(tprops or {})
            if is_operator_node(t_dict):
                continue
            t_proj = _extract_target_payload(t_dict, list(tlbls or []), registry=registry)
            if t_proj["is_terminal"] or (not include_drafts and t_proj["is_draft"]):
                continue
            seen_tgt.add(tid)
            targets.append(t_proj)

        # Readings via canonical goal_judgement.latest_readings + boundary check.
        # The indicator node was already fetched with its scalar map, so the
        # boundary is read from that node rather than a second graph round-trip.
        boundary = props.get("definitionChangedAt")
        boundary_unreadable = False
        readings_list: list[dict[str, Any]] = []
        readings_unavailable = False
        if not boundary_unreadable:
            try:
                raw_readings = latest_readings(
                    sdk, ind_read_key, limit=12, since=boundary,
                    admit_node=_visibility_admitter_reader(visibility),
                    indicator_label=ind_label_hint,
                    indicator_anchor=ind_anchor,
                    indicator_gid=ind_gid_int,
                )
            except Exception as exc:
                logger.warning("Failed latest_readings for indicator %s: %s", iid, exc)
                raw_readings = []
                readings_unavailable = True
            fallbacks = _supplement_reading_fallbacks(
                g,
                ind_read_key,
                [r.reading_id for r in raw_readings if r.reading_id and _admit_node(visibility, r.reading_id)],
                indicator_label=ind_label_hint,
                indicator_anchor=ind_anchor,
                indicator_gid=ind_gid_int,
            )
            for r in raw_readings:
                if not r.reading_id or not _admit_node(visibility, r.reading_id):
                    continue
                fb = fallbacks.get(r.reading_id or "", {})
                readings_list.append({
                    "reading_id": r.reading_id,
                    "value": r.value,
                    "raw_value": r.raw_value,
                    "unit": r.unit,
                    "started_at": r.started_at,
                    "amount_minor": fb.get("amount_minor"),
                    "currency": fb.get("currency"),
                    "basis_points": fb.get("basis_points"),
                    "quantity": fb.get("quantity"),
                    "verbatim": fb.get("verbatim"),
                })

        # Feed source metadata (props + wired :Source)
        src_map = _source_scalar_map("s")
        src_bodies = [
            (
                "MATCH (i)-[:extractedFrom|references]->(s:Source) "
                "WHERE (i.id = $iid OR i.eventId = $iid OR i.url = $iid) "
                "AND coalesce(i.is_operator, false) = false AND i.op_type IS NULL "
                f"RETURN DISTINCT coalesce(s.id, s.url) AS sid, {src_map} AS sprops"
            ),
            (
                "MATCH (s:Source)-[:references]->(i) "
                "WHERE (i.id = $iid OR i.eventId = $iid OR i.url = $iid) "
                "AND coalesce(i.is_operator, false) = false AND i.op_type IS NULL "
                f"RETURN DISTINCT coalesce(s.id, s.url) AS sid, {src_map} AS sprops"
            ),
        ]
        src_rows = _query_indexed_anchor(
            g,
            "i",
            "iid",
            iid,
            src_bodies,
            labels=ind_anchor_labels,
            resolved=ind_anchor,
            node_gid=ind_gid_int,
            lookup_value=ind_lookup,
        )
        feed_sources = [
            {
                "id": s_id,
                "name": (
                    (s_props or {}).get("title")
                    or (s_props or {}).get("name")
                    or (s_props or {}).get("url")
                ),
                "url": (s_props or {}).get("url"),
                "source_type": (
                    (s_props or {}).get("sourceType")
                    or (s_props or {}).get("sourceKind")
                    or (s_props or {}).get("documentKind")
                ),
            }
            for s_id, s_props in src_rows
            if s_id and _admit_node(visibility, s_id)
        ][:5]

        indicators.append({
            **node,
            "is_indicator_kind": (
                not node["kind"]
                or node["kind"] in indicator_kinds
                or f"core:{node['kind']}" in indicator_kinds
            ),
            "operator_id": op_id,
            "definition_changed_at": props.get("definitionChangedAt"),
            "boundary_unreadable": boundary_unreadable,
            "readings_unavailable": readings_unavailable,
            "targets": targets,
            "readings": readings_list,
            "feed": {
                "source_type": props.get("sourceType") or props.get("sourceKind"),
                "feed_slug": props.get("feedSlug"),
                "sources": feed_sources,
            },
        })

    # Standalone targets attached directly to the goal when no indicator is linked
    orphan_targets: list[dict[str, Any]] = []
    orphan_map = _entity_scalar_map("t")
    standalone_bodies = [
        (
            "MATCH (g)-[r:hasTarget]->(t) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) AND coalesce(r.direction, '->') <> '-' "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
            f"RETURN coalesce(t.id, t.eventId, t.url), labels(t), {orphan_map} AS props, null AS op_id"
        ),
        (
            "MATCH (g)-[r:IMPL]->(t) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) "
            "AND r.label = 'hasTarget' AND coalesce(r.direction, '->') <> '-' "
            "AND coalesce(t.is_operator, false) = false "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
            f"RETURN coalesce(t.id, t.eventId, t.url), labels(t), {orphan_map} AS props, null AS op_id"
        ),
        (
            "MATCH (g)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
            "WHERE (g.id = $gid OR g.eventId = $gid OR g.url = $gid) "
            "AND coalesce(op.label, r.label, '') = 'hasTarget' "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND g <> t "
            "AND coalesce(t.is_operator, false) = false "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag AND NOT t:GraphEvent "
            f"RETURN coalesce(t.id, t.eventId, t.url), labels(t), {orphan_map} AS props, op.id AS op_id"
        ),
    ]
    standalone_rows = (
        g.ro_query(
            _anchored_bodies(
                "g", "gid", standalone_bodies, goal_anchor,
                gid_param="_goal_gid", lookup_param=goal_lookup_param,
            ),
            params=goal_params,
        ).result_set
        if goal_anchor is not None and goal_gid is not None
        else []
    )
    seen_attached = {t["id"] for ind in indicators for t in ind["targets"]}
    for tid, tlbls, tprops, op_id in standalone_rows:
        if not tid or tid in seen_attached or not _admit_edge(visibility, goal_id, tid, operator_id=op_id):
            continue
        if is_operator_node(dict(tprops or {})):
            continue
        t_proj = _extract_target_payload(dict(tprops or {}), list(tlbls or []), registry=registry)
        if not t_proj["is_terminal"] and (include_drafts or not t_proj["is_draft"]):
            orphan_targets.append(t_proj)

    return indicators, orphan_targets


def _measurement_status_for_goal(
    why_block: Mapping[str, Any] | None,
    indicators: Sequence[Mapping[str, Any]],
    orphan_targets: Sequence[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    assessments = list((why_block or {}).get("assessment") or ())
    if assessments:
        latest_state = str(assessments[0].get("state") or "unknown").lower()
        if latest_state in ("met", "unmet", "unknown"):
            return latest_state, assessments
    has_targets = bool(orphan_targets) or any(bool(ind.get("targets")) for ind in indicators)
    if has_targets:
        return "unknown", assessments
    return "no_target", assessments


def _allowed_cascade_predicates(registry: Any) -> tuple[set[str], set[str]]:
    """Return ``(structural_out_preds, structural_in_preds)`` for hierarchy walks.

    Wave 3D: includes the declared delivery-chain relations ``realises``,
    ``serves`` and ``produces`` (from the declared relation catalog) in BOTH
    directions, so ``goal_cascade_projection`` / ``work_cascade_projection``
    walk Goals → Features → Capabilities → User Journeys → Workflows →
    Requirements → Components instead of stopping at one hop.
    """
    structural_out = set(_DEFAULT_STRUCTURAL_OUT_PREDS) | set(_DEFAULT_DELIVERY_CHAIN_PREDS)
    structural_in = set(_DEFAULT_STRUCTURAL_IN_PREDS) | set(_DEFAULT_DELIVERY_CHAIN_PREDS)
    try:
        hier = declared_hierarchy(registry)
    except Exception:
        hier = ()
    for item in hier or ():
        if not item.predicate or bare_edge_refusal(item.predicate) is not None:
            continue
        if item.predicate in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
            continue
        if item.predicate == "partOfSprint":
            continue
        if item.predicate in ("addresses", "partOf"):
            structural_in.add(item.predicate)
        else:
            structural_out.add(item.predicate)
    # Declared relation-catalog predicates carrying the delivery-chain semantics
    # (a pack may declare them under another predicate spelling).
    if registry is not None:
        try:
            rel_rows = list(registry.list_relations() or ())
        except Exception:
            rel_rows = []
        for row in rel_rows:
            if not isinstance(row, Mapping):
                continue
            pred = row.get("predicate")
            if not isinstance(pred, str) or not pred.strip():
                continue
            raw_sem = row.get("semantics")
            sem = (
                SEMANTICS_TRANSITION.get(raw_sem, raw_sem)
                if isinstance(raw_sem, str) and raw_sem
                else None
            )
            if sem in _DELIVERY_CHAIN_SEMANTICS:
                structural_out.add(pred)
                structural_in.add(pred)
    return structural_out, structural_in


def _cascade_children_step(
    g: Any,
    parent_id: str,
    *,
    structural_out: set[str],
    structural_in: set[str],
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
    parent_anchor: tuple[str, str] | None = None,
    parent_gid: int | None = None,
    parent_lookup: str | None = None,
) -> list[dict[str, Any]]:
    """Return one level of committed child nodes & edges under ``parent_id``."""
    raw_edges: list[dict[str, Any]] = []

    # 1. Operator-mediated incoming links: (child)-[:INPUT]->(op)-[:IMPL|NAND|hasPart|coherence]->(parent)
    if parent_anchor is not None and not _is_valid_anchor(parent_anchor):
        return []
    if _is_valid_gid(parent_gid) and parent_anchor is not None:
        parent_lookup_val = parent_lookup if isinstance(parent_lookup, str) and parent_lookup else parent_id
    elif parent_gid is not None:
        return []
    else:
        p_node = _resolve_indexed_anchor_node(g, parent_lookup or parent_id, anchor=parent_anchor)
        if p_node is None:
            return []
        parent_anchor = (p_node[0], p_node[1])
        parent_gid = p_node[2]
        parent_lookup_val = parent_lookup or parent_id
    parent_params: dict[str, Any] = {"pid": parent_id, "_parent_gid": parent_gid}
    parent_lookup_param: str | None = None
    if parent_lookup_val and parent_lookup_val != parent_id:
        parent_lookup_param = "_parent_val"
        parent_params[parent_lookup_param] = parent_lookup_val
    child_map = _entity_scalar_map("c")
    op_in_body = (
        "MATCH (p)<-[r]-(op:Point {is_operator:true})<-[:INPUT {idx:0}]-(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid OR p.url = $pid) "
        "AND type(r) IN ['IMPL', 'NAND', 'hasPart', 'coherence'] "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND c <> p "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), "
        f"{child_map} AS props, "
        "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       coalesce(op.direction, r.direction, '->') AS dir, id(c) AS c_gid"
    )
    op_rows = g.ro_query(
        _anchored_bodies("p", "pid", [op_in_body], parent_anchor, gid_param="_parent_gid", lookup_param=parent_lookup_param),
        params=parent_params,
    ).result_set
    for cid, clbls, cprops, op_id, mech, pred, direction, c_gid in op_rows:
        if not cid or cid == parent_id or not _admit_edge(
            visibility, cid, parent_id, operator_id=op_id, require_operator_id=visibility is not None,
        ):
            continue
        if is_operator_node(dict(cprops or {})):
            continue
        if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
            continue
        if pred not in structural_in and pred != "coherence":
            continue
        if direction == "-":
            continue
        raw_edges.append({
            "child_id": cid,
            "child_gid": int(c_gid) if c_gid is not None else None,
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": cid,
            "to_id": parent_id,
            "edge_kind": "operator",
            "operator_id": op_id,
            "mechanism": mech,
            "predicate": pred,
            "direction": direction,
        })

    # 1b. Operator-mediated structural OUTGOING links:
    #     (parent)-[:INPUT {idx:0}]->(op)-[r]->(child) for hasPart/decomposesInto/...
    op_out_body = (
        "MATCH (p)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid OR p.url = $pid) "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND p <> c "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), "
        f"{child_map} AS props, "
        "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
        "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       coalesce(op.direction, r.direction, '->') AS dir, id(c) AS c_gid"
    )
    op_out_rows = g.ro_query(
        _anchored_bodies("p", "pid", [op_out_body], parent_anchor, gid_param="_parent_gid", lookup_param=parent_lookup_param),
        params=parent_params,
    ).result_set
    for cid, clbls, cprops, op_id, mech, pred, direction, c_gid in op_out_rows:
        if not cid or cid == parent_id or not _admit_edge(
            visibility, parent_id, cid, operator_id=op_id, require_operator_id=visibility is not None,
        ):
            continue
        if is_operator_node(dict(cprops or {})):
            continue
        if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
            continue
        if pred not in structural_out:
            continue
        if direction == "-":
            continue
        raw_edges.append({
            "child_id": cid,
            "child_gid": int(c_gid) if c_gid is not None else None,
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": parent_id,
            "to_id": cid,
            "edge_kind": "operator",
            "operator_id": op_id,
            "mechanism": mech,
            "predicate": pred,
            "direction": direction,
        })

    # 2. Direct / structural incoming links: (child)-[r]->(parent) for addresses / partOf
    dir_in_body = (
        "MATCH (p)<-[r]-(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid OR p.url = $pid) "
        f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(c.is_operator, false) = false "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), "
        f"{child_map} AS props, "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, "
        "       r.label AS raw_label, r.direction AS dir, id(c) AS c_gid"
    )
    dir_in_rows = g.ro_query(
        _anchored_bodies("p", "pid", [dir_in_body], parent_anchor, gid_param="_parent_gid", lookup_param=parent_lookup_param),
        params=parent_params,
    ).result_set
    for cid, clbls, cprops, rtype, pred, raw_label, direction, c_gid in dir_in_rows:
        if not cid or cid == parent_id or not _admit_node(visibility, cid):
            continue
        if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
            continue
        if direction == "-":
            continue
        if pred not in structural_in:
            continue
        mech = rtype if rtype in ("IMPL", "NAND") else pred
        raw_edges.append({
            "child_id": cid,
            "child_gid": int(c_gid) if c_gid is not None else None,
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": cid,
            "to_id": parent_id,
            "edge_kind": "direct",
            "operator_id": None,
            "mechanism": mech,
            "predicate": pred,
            "label": _direct_edge_stored_label(raw_label, mech),
            "direction": direction or "->",
        })

    # 3. Structural outgoing links: (parent)-[r]->(child) for hasPart / decomposesInto / dependsOn
    dir_out_body = (
        "MATCH (p)-[r]->(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid OR p.url = $pid) "
        f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(c.is_operator, false) = false "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), "
        f"{child_map} AS props, "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, "
        "       r.label AS raw_label, r.direction AS dir, id(c) AS c_gid"
    )
    dir_out_rows = g.ro_query(
        _anchored_bodies("p", "pid", [dir_out_body], parent_anchor, gid_param="_parent_gid", lookup_param=parent_lookup_param),
        params=parent_params,
    ).result_set
    for cid, clbls, cprops, rtype, pred, raw_label, direction, c_gid in dir_out_rows:
        if not cid or cid == parent_id or not _admit_node(visibility, cid):
            continue
        if rtype == "INPUT":
            continue
        if pred not in structural_out:
            continue
        if direction == "-":
            continue
        raw_edges.append({
            "child_id": cid,
            "child_gid": int(c_gid) if c_gid is not None else None,
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": parent_id,
            "to_id": cid,
            "edge_kind": "direct",
            "operator_id": None,
            "mechanism": pred,
            "predicate": pred,
            "label": _direct_edge_stored_label(raw_label, pred),
            "direction": direction or "->",
        })

    op_ids = [e["operator_id"] for e in raw_edges if e["operator_id"]]
    mit_by_op = _mitigations_for_operators(g, op_ids, visibility=visibility)
    for edge in raw_edges:
        mits = mit_by_op.get(edge["operator_id"], []) if edge["operator_id"] else []
        edge["mitigations"] = mits
        edge["display_label"] = _edge_display_label(
            edge["predicate"],
            mechanism=edge["mechanism"],
            direction=edge["direction"],
            registry=registry,
        )
    return raw_edges


def _fetch_parent_contexts(
    sdk: Any,
    g: Any,
    root_id: str,
    *,
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
    exclude_ids: set[str] | None = None,
    include_drafts: bool = True,
    root_anchor: tuple[str, str] | None = None,
    root_gid: int | None = None,
    root_lookup: str | None = None,
) -> list[dict[str, Any]]:
    """Walk upward from ``root_id`` so zoom-in pins parent goals + indicators/targets."""
    parents: list[dict[str, Any]] = []
    seen = {root_id} | set(exclude_ids or ())
    frontier: list[tuple[str, tuple[str, str] | None, int | None, str | None]] = [
        (root_id, root_anchor, root_gid, root_lookup)
    ]
    structural_out, structural_in = _allowed_cascade_predicates(registry)
    for _depth in range(3):
        next_frontier: list[tuple[str, tuple[str, str] | None, int | None, str | None]] = []
        for nid, n_anchor, n_gid, n_lookup in frontier:
            candidates: list[tuple[Any, Any, Any, Any]] = []
            if n_anchor is not None and not _is_valid_anchor(n_anchor):
                continue
            if _is_valid_gid(n_gid) and n_anchor is not None:
                n_gid = int(n_gid)
                n_lookup_val = n_lookup if isinstance(n_lookup, str) and n_lookup else nid
            elif n_gid is not None:
                continue
            else:
                n_node = _resolve_indexed_anchor_node(g, n_lookup or nid, anchor=n_anchor)
                if n_node is None:
                    continue
                n_anchor = (n_node[0], n_node[1])
                n_gid = n_node[2]
                n_lookup_val = n_lookup or nid
            n_params: dict[str, Any] = {"nid": nid, "_nid_gid": n_gid}
            n_lookup_param: str | None = None
            if n_lookup_val and n_lookup_val != nid:
                n_lookup_param = "_nid_val"
                n_params[n_lookup_param] = n_lookup_val
            # 1. Mirror ``_cascade_children_step`` step 1 (operator-mediated link
            #    where nid is the input-0 child and the operator points at a parent).
            parent_map = _entity_scalar_map("p")
            op_rows = g.ro_query(
                _anchored_bodies(
                    "c", "nid",
                    [
                        (
                            "MATCH (c)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(p) "
                            "WHERE (c.id = $nid OR c.eventId = $nid OR c.url = $nid) "
                            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
                            "AND coalesce(op.direction, r.direction, '->') <> '-' "
                            "AND r.idx >= 1 AND c <> p "
                            "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag AND NOT p:GraphEvent "
                            "RETURN coalesce(p.id, p.eventId, p.url), labels(p), "
                            f"{parent_map} AS props, "
                            "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, op.id AS op_id, id(p) AS p_gid"
                        )
                    ],
                    n_anchor,
                    gid_param="_nid_gid",
                    lookup_param=n_lookup_param,
                ),
                params=n_params,
            ).result_set
            for pid, plbls, pprops, pred, op_id, p_gid in op_rows:
                if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
                    continue
                if pred not in structural_in and pred != "coherence":
                    continue
                if not _admit_edge(
                    visibility, nid, pid, operator_id=op_id, require_operator_id=visibility is not None,
                ):
                    continue
                candidates.append((pid, plbls, pprops, p_gid))
            # 1b. Mirror step 1b upward: parent -[:INPUT {idx:0}]-> op -> nid (structural_out).
            op_out_rows = g.ro_query(
                _anchored_bodies(
                    "c", "nid",
                    [
                        (
                            "MATCH (c)<-[r]-(op:Point {is_operator:true})<-[:INPUT {idx:0}]-(p) "
                            "WHERE (c.id = $nid OR c.eventId = $nid OR c.url = $nid) "
                            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
                            "AND coalesce(op.direction, r.direction, '->') <> '-' "
                            "AND r.idx >= 1 AND p <> c "
                            "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag AND NOT p:GraphEvent "
                            "RETURN coalesce(p.id, p.eventId, p.url), labels(p), "
                            f"{parent_map} AS props, "
                            "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, op.id AS op_id, id(p) AS p_gid"
                        )
                    ],
                    n_anchor,
                    gid_param="_nid_gid",
                    lookup_param=n_lookup_param,
                ),
                params=n_params,
            ).result_set
            for pid, plbls, pprops, pred, op_id, p_gid in op_out_rows:
                if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
                    continue
                if pred not in structural_out:
                    continue
                if not _admit_edge(
                    visibility, pid, nid, operator_id=op_id, require_operator_id=visibility is not None,
                ):
                    continue
                candidates.append((pid, plbls, pprops, p_gid))
            # 2. Mirror step 2: direct/IMPL incoming child->parent (structural_in).
            in_rows = g.ro_query(
                _anchored_bodies(
                    "c", "nid",
                    [
                        (
                            "MATCH (c)-[r]->(p) "
                            "WHERE (c.id = $nid OR c.eventId = $nid OR c.url = $nid) "
                            "AND coalesce(c.is_operator, false) = false "
                            f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                            "AND coalesce(r.direction, '->') <> '-' "
                            "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag AND NOT p:GraphEvent "
                            "RETURN coalesce(p.id, p.eventId, p.url), labels(p), "
                            f"{parent_map} AS props, "
                            "       coalesce(r.label, type(r)) AS pred, id(p) AS p_gid"
                        )
                    ],
                    n_anchor,
                    gid_param="_nid_gid",
                    lookup_param=n_lookup_param,
                ),
                params=n_params,
            ).result_set
            for pid, plbls, pprops, pred, p_gid in in_rows:
                if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
                    continue
                if pred not in structural_in:
                    continue
                candidates.append((pid, plbls, pprops, p_gid))
            # 3. Mirror step 3 walked upward: parent --structural_out--> child.
            out_rows = g.ro_query(
                _anchored_bodies(
                    "c", "nid",
                    [
                        (
                            "MATCH (c)<-[r]-(p) "
                            "WHERE (c.id = $nid OR c.eventId = $nid OR c.url = $nid) "
                            "AND coalesce(p.is_operator, false) = false "
                            "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag AND NOT p:GraphEvent "
                            "AND coalesce(r.direction, '->') <> '-' "
                            "RETURN coalesce(p.id, p.eventId, p.url), labels(p), "
                            f"{parent_map} AS props, "
                            "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, id(p) AS p_gid"
                        )
                    ],
                    n_anchor,
                    gid_param="_nid_gid",
                    lookup_param=n_lookup_param,
                ),
                params=n_params,
            ).result_set
            for pid, plbls, pprops, rtype, pred, p_gid in out_rows:
                if rtype == "INPUT":
                    continue
                if pred not in structural_out:
                    continue
                candidates.append((pid, plbls, pprops, p_gid))
            for pid, plbls, pprops, p_gid in candidates:
                if not pid or pid in seen or not _admit_node(visibility, pid):
                    continue
                props = dict(pprops or {})
                if is_operator_node(props):
                    continue
                labels_p = list(plbls or [])
                proj_node = _project_node(props, labels_p, registry=registry)
                if proj_node["is_terminal"] or (not include_drafts and proj_node["is_draft"]):
                    continue
                seen.add(pid)
                p_gid_int = p_gid if _is_valid_gid(p_gid) else None
                p_pin = _pin_for_node(labels_p, props, p_gid_int)
                p_anchor, _, p_lookup = _unpack_pin(p_pin)
                next_frontier.append((pid, p_anchor, p_gid_int, p_lookup))
                inds, orphans = _collect_indicator_surface(
                    sdk,
                    g,
                    pid,
                    registry=registry,
                    visibility=visibility,
                    include_drafts=include_drafts,
                    goal_anchor=p_anchor,
                    goal_gid=p_gid_int,
                    goal_lookup=p_lookup,
                )
                if p_pin is None and p_gid_int is not None:
                    why_map = {}
                else:
                    parent_why_pins = {pid: p_pin} if p_pin is not None else None
                    why_map = assemble_why_blocks(
                        sdk._get_proj(), [pid], node_pins=parent_why_pins
                    )
                filtered_why = _filter_why_block(why_map.get(pid), pid, visibility)
                m_status, _ = _measurement_status_for_goal(filtered_why, inds, orphans)
                parents.append({
                    **proj_node,
                    "measurement_status": m_status,
                    "indicators": inds,
                    "targets": orphans,
                })
        frontier = next_frontier
        if not frontier:
            break
    return parents


def _collect_related_decisions(
    g: Any,
    node_ids: Sequence[str],
    *,
    visibility: ReadVisibilityPolicy | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> list[dict[str, Any]]:
    if not node_ids:
        return []
    ids = list(dict.fromkeys(node_ids))
    pins = _resolve_entity_pins(g, ids, pinned_nodes=pinned_nodes)
    if not pins:
        return []
    _ev_guard = (
        f"({_DECISION_KIND_PREFILTER}) "
        "AND coalesce(e.is_operator, false) = false AND e.op_type IS NULL "
        "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
    )
    decision_bodies = [
        (
            "MATCH (n)-[r:consideredIn|selectedIn]->(e:Event) "
            f"WHERE {_ev_guard}"
            "RETURN e.id AS e_id, e.eventId AS e_evid, e.url AS e_url, id(e) AS egid, "
            "       collect(DISTINCT nid) AS via_ids"
        ),
        (
            "MATCH (n)-[r]-(o) "
            "WHERE type(r) IN ['addresses', 'dependsOn', 'produces', 'causes', "
            "'realises', 'serves'] "
            "AND coalesce(o.is_operator, false) = false AND o.op_type IS NULL "
            "AND coalesce(o.id, o.eventId, o.url, '') <> '' "
            "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
            "WITH nid, o "
            "MATCH (o)-[:consideredIn|selectedIn]->(e:Event) "
            f"WHERE {_ev_guard}"
            "RETURN e.id AS e_id, e.eventId AS e_evid, e.url AS e_url, id(e) AS egid, "
            "       collect(DISTINCT nid) AS via_ids"
        ),
        (
            "MATCH (n)-[r]-(e:Event) "
            "WHERE type(r) IN ['addresses', 'dependsOn', 'produces', 'causes', "
            "'realises', 'serves'] "
            f"AND {_ev_guard}"
            "RETURN e.id AS e_id, e.eventId AS e_evid, e.url AS e_url, id(e) AS egid, "
            "       collect(DISTINCT nid) AS via_ids"
        ),
        (
            "MATCH (n)-[:INPUT]->(op:Point {is_operator:true})-[:IMPL|NAND]->(o) "
            "WHERE coalesce(op.status, 'live') = 'live' "
            "AND coalesce(op.outdated, false) = false "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "AND coalesce(o.is_operator, false) = false AND o.op_type IS NULL "
            "AND coalesce(o.id, o.eventId, o.url, '') <> '' "
            "AND coalesce(o.id, o.eventId, o.url, '') <> nid "
            "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
            "WITH nid, o "
            "MATCH (o)-[:consideredIn|selectedIn]->(e:Event) "
            f"WHERE {_ev_guard}"
            "RETURN e.id AS e_id, e.eventId AS e_evid, e.url AS e_url, id(e) AS egid, "
            "       collect(DISTINCT nid) AS via_ids"
        ),
    ]
    query_params: dict[str, Any] = {}
    arms = _pinned_unwind_arms(
        "n", pins, "nid", decision_bodies,
        params=query_params, prefix="dpins",
    )
    rows = g.ro_query(
        " UNION ".join(arms),
        params=query_params,
    ).result_set
    # Resolve ONE canonical Event node per decision id (id → eventId → url, then gid)
    # so metadata, via_ids, and participation counts all describe that exact node.
    ev_best: dict[str, tuple[tuple[int, int, int], tuple[str, str], int, str]] = {}
    via_by_egid: dict[tuple[str, int], list[str]] = {}
    first_seen_order: list[str] = []
    for e_id, e_evid, e_url, egid, via_ids in rows:
        if egid is None:
            continue
        did = next(
            (v for v in (e_id, e_evid, e_url) if isinstance(v, str) and v),
            None,
        )
        if not did or not _admit_node(visibility, did):
            continue
        egid_int = int(egid)
        if isinstance(e_id, str) and e_id:
            arm, lookup, rank = ("Event", "id"), e_id, 0
            sec = 0
        elif isinstance(e_evid, str) and e_evid:
            arm, lookup, rank = ("Event", "eventId"), e_evid, 1
            sec = 0
        else:
            arm, lookup, rank = ("Event", "url"), str(e_url), 2
            sec = 0
        admitted_via = [v for v in (via_ids or []) if _admit_node(visibility, v)]
        vkey = (did, egid_int)
        existing_via = via_by_egid.setdefault(vkey, [])
        for v in admitted_via:
            if v not in existing_via:
                existing_via.append(v)
        cand_key = (rank, sec, egid_int)
        prev = ev_best.get(did)
        if prev is None:
            first_seen_order.append(did)
            ev_best[did] = (cand_key, arm, egid_int, lookup)
        elif cand_key < prev[0]:
            ev_best[did] = (cand_key, arm, egid_int, lookup)
    if not first_seen_order:
        return []
    event_pins_by_arm: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pin_by_did: dict[str, tuple[tuple[str, str], int, str]] = {}
    for did in first_seen_order:
        _ck, arm, egid_int, lookup = ev_best[did]
        event_pins_by_arm.setdefault(arm, []).append(
            {"pid": did, "lookup": lookup, "gid": egid_int}
        )
        pin_by_did[did] = (arm, egid_int, lookup)
    ev_map = _entity_scalar_map("e")
    event_body = (
        "WHERE coalesce(e.is_operator, false) = false AND e.op_type IS NULL "
        "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
        "RETURN did AS did, "
        f"{ev_map} AS props"
    )
    ev_params: dict[str, Any] = {}
    event_rows = g.ro_query(
        " UNION ".join(
            _pinned_unwind_arms(
                "e", event_pins_by_arm, "did", [event_body],
                params=ev_params, prefix="dev",
            )
        ),
        params=ev_params,
    ).result_set
    props_by_did: dict[str, dict[str, Any]] = {}
    for did, props_raw in event_rows or ():
        if did and did not in props_by_did:
            props_by_did[str(did)] = dict(props_raw or {})
    meta: dict[str, dict[str, Any]] = {}
    filtered_ids: list[str] = []
    filtered_pins: dict[str, tuple[tuple[str, str], int, str]] = {}
    for did in first_seen_order:
        props = props_by_did.get(did)
        if props is None or not names_a_decision(props.get("eventKind")):
            continue
        _ck, _arm, egid_int, _lookup = ev_best[did]
        filtered_ids.append(did)
        filtered_pins[did] = pin_by_did[did]
        meta[did] = {
            "props": props,
            "via_entity_ids": via_by_egid.get((did, egid_int), []),
        }
    ordered_ids = filtered_ids
    counts = (
        decision_participation_counts(
            g,
            ordered_ids,
            admit=lambda eid: _admit_node(visibility, eid),
            decision_pins=filtered_pins,
        )
        if ordered_ids
        else {}
    )
    decisions: list[dict[str, Any]] = []
    for did in ordered_ids:
        props = meta[did]["props"]
        sel_cnt = counts.get(did, {}).get("selected_count", 0)
        decisions.append({
            "decision_id": did,
            "title": props.get("name") or did,
            "is_finished": is_decision_finished(props.get("endedAt")),
            "is_concluded": is_decision_concluded(props.get("endedAt"), sel_cnt),
            "selected_count": sel_cnt,
            "via_entity_ids": meta[did]["via_entity_ids"],
            "started_at": props.get("startedAt"),
            "ended_at": props.get("endedAt"),
        })
    return decisions


def goal_cascade_projection(
    sdk: Any,
    root_id: str,
    *,
    depth: int = 2,
    include_related: bool = True,
    include_drafts: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Project a filtered spatial Goal/Initiative Cascade rooted at ``root_id``."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    depth_clamped = max(1, min(int(depth or 2), 3))

    resolved = _ro_resolve_entity_with_gid(g, root_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Entity not found: {root_id!r}")
    root_labels, root_raw, root_gid = resolved
    canonical_root_id = _entity_id_of(root_raw) or root_id
    root_pin = _pin_for_node(root_labels, root_raw, root_gid)
    root_anchor, _, root_lookup = _unpack_pin(root_pin)
    if not _admit_node(visibility, canonical_root_id):
        raise SenseMakingNotFoundError(f"Entity not found: {root_id!r}")

    root_node = _project_node(root_raw, root_labels, registry=registry)
    if root_pin is None and _is_valid_gid(root_gid):
        why_blocks = {}
    else:
        root_why_pins = {canonical_root_id: root_pin} if root_pin is not None else None
        why_blocks = assemble_why_blocks(
            proj, [canonical_root_id], node_pins=root_why_pins
        )
    root_why = _filter_why_block(why_blocks.get(canonical_root_id), canonical_root_id, visibility)
    indicators, orphan_targets = _collect_indicator_surface(
        sdk,
        g,
        canonical_root_id,
        registry=registry,
        visibility=visibility,
        include_drafts=include_drafts,
        goal_anchor=root_anchor,
        goal_gid=root_gid,
        goal_lookup=root_lookup,
    )
    measurement_status, assessments = _measurement_status_for_goal(
        root_why, indicators, orphan_targets
    )

    structural_out, structural_in = _allowed_cascade_predicates(registry)
    nodes_by_id: dict[str, dict[str, Any]] = {}
    node_anchors: dict[str, tuple[tuple[str, str], int, str]] = (
        {canonical_root_id: root_pin} if root_pin is not None else {}
    )
    node_gids: dict[str, int] = (
        {canonical_root_id: root_gid} if _is_valid_gid(root_gid) else {}
    )
    edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str, str | None]] = set()
    visited_tree: set[str] = {canonical_root_id}
    frontier: list[tuple[str, int]] = [(canonical_root_id, 0)]

    while frontier:
        cur_id, cur_depth = frontier.pop(0)
        if cur_depth >= depth_clamped:
            continue
        p_anc, p_gid, p_lookup = _unpack_pin(node_anchors.get(cur_id))
        if p_gid is None:
            p_gid = node_gids.get(cur_id)
        steps = _cascade_children_step(
            g,
            cur_id,
            structural_out=structural_out,
            structural_in=structural_in,
            registry=registry,
            visibility=visibility,
            parent_anchor=p_anc,
            parent_gid=p_gid,
            parent_lookup=p_lookup,
        )
        parent_belief = (
            root_node["belief"]
            if cur_id == canonical_root_id
            else (nodes_by_id.get(cur_id) or {}).get("belief")
        )
        for step in steps:
            cid = step["child_id"]
            if cid == canonical_root_id:
                # Cycle edge back to root is ignored on child expansion
                continue
            if is_operator_node(step["child_props"]):
                continue
            cnode = _project_node(step["child_props"], step["child_labels"], registry=registry)
            if cnode["is_terminal"]:
                continue
            if not include_drafts and cnode["is_draft"]:
                continue
            if step["from_id"] == cur_id:
                from_belief, to_belief = parent_belief, cnode["belief"]
            else:
                from_belief, to_belief = cnode["belief"], parent_belief
            fwd, bwd = direction_flows(step.get("direction"))
            step_source_belief = to_belief if (bwd and not fwd) else from_belief
            sig_label, w_score = _edge_signal_label(
                mechanism=step["mechanism"],
                src_belief=step_source_belief,
                mitigations=step["mitigations"],
                predicate=step["predicate"],
            )
            ekey = (step["from_id"], step["to_id"], step["predicate"], step["operator_id"])
            if ekey not in seen_edge_keys:
                seen_edge_keys.add(ekey)
                cascade_edge = {
                    "id": step["operator_id"] or f"{step['from_id']}::{step['predicate']}::{step['to_id']}",
                    "from_id": step["from_id"],
                    "to_id": step["to_id"],
                    "predicate": step["predicate"],
                    "display_label": step["display_label"],
                    "mechanism": step["mechanism"],
                    "direction": step["direction"],
                    "edge_kind": step["edge_kind"],
                    "operator_id": step["operator_id"],
                    "mitigations": step["mitigations"],
                    "signal_label": sig_label,
                    "signal_weight": w_score,
                }
                if step.get("label") is not None:
                    cascade_edge["label"] = step["label"]
                edges.append(cascade_edge)
            if cid not in nodes_by_id:
                cnode["tier"] = cur_depth + 1
                cnode["child_count"] = 0
                cnode["has_more_children"] = False
                nodes_by_id[cid] = cnode
                c_gid_val = step.get("child_gid")
                if _is_valid_gid(c_gid_val):
                    node_gids[cid] = c_gid_val
                c_pin = _pin_for_node(
                    step["child_labels"], step["child_props"], c_gid_val
                )
                if c_pin is not None:
                    node_anchors[cid] = c_pin
            if cid not in visited_tree:
                visited_tree.add(cid)
                if cur_depth + 1 < depth_clamped:
                    frontier.append((cid, cur_depth + 1))

    # Populate child_count & has_more_children for frontier nodes at max depth
    for nid, nitem in nodes_by_id.items():
        if nitem["tier"] == depth_clamped:
            n_anc, n_gid, n_lookup = _unpack_pin(node_anchors.get(nid))
            if n_gid is None:
                n_gid = node_gids.get(nid)
            sub_steps = _cascade_children_step(
                g,
                nid,
                structural_out=structural_out,
                structural_in=structural_in,
                registry=registry,
                visibility=visibility,
                parent_anchor=n_anc,
                parent_gid=n_gid,
                parent_lookup=n_lookup,
            )
            valid_subs = []
            for s in sub_steps:
                if s["child_id"] in visited_tree:
                    continue
                if is_operator_node(s["child_props"]):
                    continue
                sp = _project_node(s["child_props"], s["child_labels"], registry=registry)
                if sp["is_terminal"] or (not include_drafts and sp["is_draft"]):
                    continue
                valid_subs.append(sp["id"])
            nitem["child_count"] = len(valid_subs)
            nitem["has_more_children"] = bool(valid_subs)

    related_neighbors: list[dict[str, Any]] = []
    if include_related:
        rel_body = (
            "MATCH (r_root)-[r:related]-(m) "
            "WHERE (r_root.id = $rid OR r_root.eventId = $rid OR r_root.url = $rid) "
            "AND coalesce(m.is_operator, false) = false "
            "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent "
            "RETURN DISTINCT coalesce(m.id, m.eventId, m.url) AS mid, labels(m), "
            f"{_entity_scalar_map('m')} AS props"
        )
        rel_rows = _query_indexed_anchor(
            g, "r_root", "rid", canonical_root_id, [rel_body],
            resolved=root_anchor, node_gid=root_gid, lookup_value=root_lookup,
        )
        seen_rel: set[str] = set()
        for mid, mlbls, mprops in rel_rows:
            if not mid or mid in seen_rel or mid == canonical_root_id or not _admit_node(visibility, mid):
                continue
            mnode = _project_node(dict(mprops or {}), list(mlbls or []), registry=registry)
            if mnode["is_terminal"] or (not include_drafts and mnode["is_draft"]):
                continue
            seen_rel.add(mid)
            related_neighbors.append({**mnode, "epistemic": False, "edge_label": "Related"})

    topic_body = (
        "MATCH (r_root)-[:TAGGED|HAS_GENRE]->(c) "
        "WHERE (r_root.id = $rid OR r_root.eventId = $rid OR r_root.url = $rid) "
        "AND coalesce(c.prefLabel, c.name) IS NOT NULL "
        "RETURN DISTINCT coalesce(c.prefLabel, c.name) AS topic"
    )
    topic_rows = _query_indexed_anchor(
        g, "r_root", "rid", canonical_root_id, [topic_body],
        resolved=root_anchor, node_gid=root_gid, lookup_value=root_lookup,
    )
    topics = [str(r[0]) for r in topic_rows if r and r[0]]

    tier_1_children = {nid for nid, item in nodes_by_id.items() if item.get("tier") == 1}
    parent_contexts = _fetch_parent_contexts(
        sdk,
        g,
        canonical_root_id,
        registry=registry,
        visibility=visibility,
        exclude_ids=tier_1_children,
        include_drafts=include_drafts,
        root_anchor=root_anchor,
        root_gid=root_gid,
        root_lookup=root_lookup,
    )
    related_decisions = _collect_related_decisions(
        g, [nid for nid in [canonical_root_id, *nodes_by_id.keys()] if nid in node_anchors],
        visibility=visibility,
        pinned_nodes=node_anchors,
    )

    nodes_list = sorted(nodes_by_id.values(), key=lambda x: (x["tier"], (x.get("title") or "").lower()))
    return {
        "root": {
            **root_node,
            "measurement_status": measurement_status,
            "assessments": assessments,
            "why": root_why,
        },
        "measurement_status": measurement_status,
        "indicators": indicators,
        "targets": orphan_targets,
        "nodes": nodes_list,
        "edges": edges,
        "related_neighbors": related_neighbors,
        "parent_contexts": parent_contexts,
        "related_decisions": related_decisions,
        "topics": topics,
        "depth": depth_clamped,
    }


_DECISION_LINK_PREDICATES: tuple[str, ...] = tuple(
    sorted(_ARGUMENT_PREDICATES | _STRUCTURAL_BUSINESS_PREDICATES | {"hasPart"})
)


def decision_linked_goal_ids(
    g: Any,
    decision_ids: Sequence[str],
    *,
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
    vis_set: frozenset[str] | None = None,
) -> dict[str, set[str]]:
    """Distinct Goal ids linked to each Decision Event.

    ONE definition shared by the Argument Graph's affected goals, the Sources &
    History ``Linked goals`` grounding count, and the Decisions list/search
    ``linked_goal_count`` — so the three can never disagree. Covers direct links,
    2-hop links carried by considered/selected options, and operator-carried links
    on the decision or on an option.
    """
    dids = [str(d) for d in dict.fromkeys(decision_ids or ()) if d]
    if not dids:
        return {}
    goal_kinds = (
        sorted(set(registry.read_filter_kinds("goal")))
        if registry is not None
        else ["goal", "core:goal"]
    )
    goal_match = (
        "((goal:Object AND goal.objectKind IN $gkinds) "
        "     OR (goal:Point AND goal.pointKind IN $gkinds AND coalesce(goal.is_operator, false) = false)) "
        "AND NOT goal:Concept AND NOT goal:ConceptScheme AND NOT goal:Tag "
        f"AND {_terminal_excluded('goal.status')}"
    )
    # Options keep their goal links when completed/closed: `_rank_options` reports
    # ended options, so only a retracted/outdated option drops its links.
    retracted_opt = (
        "NOT coalesce(opt.status, 'live') IN ['retracted', 'superseded', 'deprecated', 'deleted']"
    )
    op_live = (
        "coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
    )
    bodies = [
        (
            "MATCH (d)-[r]-(goal) "
            f"WHERE type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "null AS oid, null AS op_id, false AS opt_hop"
        ),
        (
            "MATCH (d)<-[:consideredIn|selectedIn]-(opt)-[r]-(goal) "
            "WHERE type(r) IN $preds "
            "AND coalesce(opt.is_operator, false) = false "
            "AND coalesce(opt.outdated, false) = false "
            f"AND {retracted_opt} "
            "AND coalesce(r.direction, '->') <> '-' "
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "coalesce(opt.id, opt.eventId, opt.url) AS oid, null AS op_id, true AS opt_hop"
        ),
        (
            "MATCH (d)<-[:consideredIn|selectedIn]-(opt)-[:INPUT {idx:0}]->"
            "(op:Point {is_operator:true})-[r]->(goal) "
            "WHERE type(r) IN $preds AND r.idx >= 1 "
            "AND coalesce(opt.is_operator, false) = false "
            "AND coalesce(opt.outdated, false) = false "
            f"AND {retracted_opt} "
            f"AND {op_live}"
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "coalesce(opt.id, opt.eventId, opt.url) AS oid, op.id AS op_id, true AS opt_hop"
        ),
        (
            "MATCH (d)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(goal) "
            "WHERE type(r) IN $preds AND r.idx >= 1 "
            f"AND {op_live}"
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "null AS oid, op.id AS op_id, false AS opt_hop"
        ),
        (
            "MATCH (d)<-[r]-(op:Point {is_operator:true})<-[:INPUT {idx:0}]-(goal) "
            "WHERE type(r) IN $preds AND r.idx >= 1 "
            f"AND {op_live}"
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "null AS oid, op.id AS op_id, false AS opt_hop"
        ),
        (
            "MATCH (d)<-[:consideredIn|selectedIn]-(opt)<-[r]-(op:Point {is_operator:true})"
            "<-[:INPUT {idx:0}]-(goal) "
            "WHERE type(r) IN $preds AND r.idx >= 1 "
            "AND coalesce(opt.is_operator, false) = false "
            "AND coalesce(opt.outdated, false) = false "
            f"AND {retracted_opt} "
            f"AND {op_live}"
            f"AND {goal_match} "
            "RETURN DISTINCT coalesce(d.id, d.eventId) AS did, goal.id AS gid, "
            "coalesce(opt.id, opt.eventId, opt.url) AS oid, op.id AS op_id, true AS opt_hop"
        ),
    ]
    rows = g.ro_query(
        " UNION ".join(
            _indexed_unwind_query("d", "dids", [body], labels=("Event",), loop_var="did")
            for body in bodies
        ),
        params={"dids": dids, "gkinds": goal_kinds, "preds": list(_DECISION_LINK_PREDICATES)},
    ).result_set

    def _visible(eid: object) -> bool:
        if not _admit_node(visibility, eid):
            return False
        return vis_set is None or str(eid) in vis_set

    linked: dict[str, set[str]] = {}
    for did, gid, oid, op_id, opt_hop in rows or ():
        if not _visible(did) or not _visible(gid):
            continue
        # An option-hop row must have an addressable, visible option; an option
        # with no identity (coalesce(id, eventId, url) is null) fails closed.
        if (opt_hop or oid is not None) and not _visible(oid):
            continue
        if op_id is not None and not _visible(op_id):
            continue
        linked.setdefault(str(did), set()).add(str(gid))
    return linked


def _decision_structured_signals(
    g: Any,
    proj: Any,
    decision_ids: Sequence[str],
    *,
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> tuple[set[str], dict[str, int]]:
    """Identify decisions backed by a structured choice set or linked to a visible Goal."""
    if not decision_ids:
        return set(), {}
    did_set = set(decision_ids)
    choice_set_dids: set[str] = set()
    try:
        from . import choice_sets as _choice_sets

        journal = _choice_sets.read_journal(proj)
        folded = _choice_sets.fold_journal(journal)
        for st in folded.values():
            src = getattr(st, "source", None)
            if isinstance(src, str) and src in did_set and not getattr(st, "deleted", False):
                choice_set_dids.add(src)
    except Exception:
        choice_set_dids = set()

    goal_links = decision_linked_goal_ids(
        g, list(did_set), registry=registry, visibility=visibility
    )
    return choice_set_dids, {did: len(gids) for did, gids in goal_links.items()}


def list_sense_making_decisions(
    sdk: Any,
    *,
    include_closed: bool = True,
    include_logged_notes: bool = False,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    limit: int = 50,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """List Decision Events, separating structured decisions from 0-option logged notes."""
    _mark_read_stage(STAGE_SENSE_QUERY)
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    cap = max(1, min(int(limit or 50), 200))
    eff_include_closed = include_closed
    if isinstance(lifecycle, str) and lifecycle.strip():
        lc = lifecycle.strip().lower()
        if lc == "active":
            eff_include_closed = False
        elif lc in ("completed", "archived", "include_completed", "all"):
            eff_include_closed = True
    focus_allowed = _focus_filter_allowed_ids(
        g, product=product, segment=segment, owner=owner, visibility=visibility
    )

    decision_props_map = _scalar_cypher_map(
        "e",
        (
            # Only the fields this list actually reads: names/status for the
            # row, eventKind/outdated/status for filtering, timestamps for
            # ordering and lifecycle. `id`/`eventId` ride `did`; `title` and
            # `content` are not part of the list item.
            "name", "status", "outdated", "eventKind",
            "startedAt", "endedAt",
        ),
    )
    rows = g.ro_query(
        "MATCH (e:Event) "
        f"WHERE ({_DECISION_KIND_PREFILTER}) "
        f"RETURN coalesce(e.id, e.eventId) AS did, {decision_props_map} AS props "
        "ORDER BY coalesce(e.startedAt, e.createdAt, '') DESC",
    ).result_set
    candidates: list[tuple[str, dict[str, Any], bool]] = []
    seen: set[str] = set()
    for did, raw_props in rows:
        if not did or did in seen or not _admit_node(visibility, did):
            continue
        if focus_allowed is not None and did not in focus_allowed:
            continue
        props = dict(raw_props or {})
        if not names_a_decision(props.get("eventKind")):
            continue
        if _is_work_retracted(props):
            continue
        finished = is_decision_finished(props.get("endedAt"))
        if not eff_include_closed and finished:
            continue
        seen.add(did)
        candidates.append((did, props, finished))

    _mark_read_stage(STAGE_SENSE_ENRICH)
    counts: dict[str, dict[str, int]] = {}
    choice_set_dids: set[str] = set()
    linked_goal_counts: dict[str, int] = {}
    if candidates:
        cand_ids = [did for did, _, _ in candidates]
        counts = decision_participation_counts(
            g,
            cand_ids,
            admit=lambda eid: _admit_node(visibility, eid),
        )
        choice_set_dids, linked_goal_counts = _decision_structured_signals(
            g, proj, cand_ids, registry=registry, visibility=visibility
        )

    structured_rows: list[dict[str, Any]] = []
    logged_note_rows: list[dict[str, Any]] = []
    for did, props, finished in candidates:
        row_counts = counts.get(did, {})
        sel_cnt = row_counts.get("selected_count", 0)
        opt_cnt = row_counts.get("option_count", 0)
        goal_cnt = linked_goal_counts.get(did, 0)
        is_structured = bool(opt_cnt > 0 or did in choice_set_dids or goal_cnt > 0)
        item = {
            "decision_id": did,
            "title": props.get("name") or did,
            "status": status_as_reported(props.get("status")) or "live",
            "is_finished": finished,
            "is_concluded": is_decision_concluded(props.get("endedAt"), sel_cnt),
            "selected_count": sel_cnt,
            "option_count": opt_cnt,
            "linked_goal_count": goal_cnt,
            "structured": is_structured,
            "decision_class": "structured" if is_structured else "logged_note",
            "started_at": props.get("startedAt"),
            "ended_at": props.get("endedAt"),
        }
        if is_structured:
            structured_rows.append(item)
        else:
            logged_note_rows.append(item)

    # Prioritize decisions with compared options first inside structured bucket
    structured_rows.sort(key=lambda item: 0 if item["option_count"] > 0 else 1)
    combined = structured_rows + logged_note_rows if include_logged_notes else structured_rows
    capped = combined[:cap]
    return {
        "decisions": capped,
        "count": len(capped),
        "structured_count": len(structured_rows),
        "logged_notes_count": len(logged_note_rows),
        "include_logged_notes": bool(include_logged_notes),
    }


def _visible_selected_count(
    g: Any,
    decision_id: str,
    visibility: ReadVisibilityPolicy | None,
    *,
    decision_pin: tuple | None = None,
) -> int:
    return decision_participation_counts(
        g,
        [decision_id],
        admit=lambda eid: _admit_node(visibility, eid),
        decision_pins={decision_id: decision_pin} if decision_pin is not None else None,
    ).get(decision_id, {}).get("selected_count", 0)


def _edge_signal_targets(edge: Mapping[str, Any]) -> tuple[str, ...]:
    """The endpoint(s) the edge's signal flows INTO, per its declared direction.

    ``direction_flows`` is the ONE read-side direction normalizer (``->`` forward,
    ``<-`` backward, ``<->`` both, ``-`` neither), so a ``<-`` support/refute edge
    credits its FLOW target rather than the stored ``to_id`` — the stored from/to
    of a ``<-`` edge is the reverse of where the confidence travels.
    """
    fwd, bwd = direction_flows(edge.get("direction"))
    targets: list[str] = []
    if fwd and edge.get("to_id"):
        targets.append(str(edge["to_id"]))
    if bwd and edge.get("from_id"):
        targets.append(str(edge["from_id"]))
    return tuple(targets)


def _weighted_option_signal(opt_id: str, edges: Sequence[Mapping[str, Any]]) -> str:
    sup_w = sum(
        float(e.get("signal_weight") or 0.0)
        for e in edges
        if opt_id in _edge_signal_targets(e) and e["mechanism"] == "IMPL"
    )
    ref_w = sum(
        float(e.get("signal_weight") or 0.0)
        for e in edges
        if opt_id in _edge_signal_targets(e) and e["mechanism"] == "NAND"
    )
    has_mit = any(e.get("mitigations") for e in edges if opt_id in _edge_signal_targets(e))
    if sup_w == 0 and ref_w == 0:
        return "No direct evidence yet"
    if sup_w > 0 and ref_w > 0:
        if abs(sup_w - ref_w) < 0.35:
            return "Contested evidence"
        base = "Mixed · mostly supporting" if sup_w > ref_w else "Mixed · mostly refuting"
    elif sup_w > 0:
        base = "Strong support" if sup_w >= 0.7 else "Supported"
    else:
        base = "Refuted"
    return f"{base} · mitigated link" if has_mit else base


# ── #18042: durable-record fault-in for the decision argument graph ──────────
#
# The argument graph is projected from the hot FalkorDB cache, which is a
# DERIVED, PARTIAL store by design (STORAGE-ARCHITECTURE.md §2.0). Under the
# eviction sweep (#13989) a decision whose subgraph fell outside the known-hot
# set answered as a HOLLOW decision — `nodes=[]`, `edges=[]`, half the options —
# while the authoritative record still held every row. The residency marker's
# own rule (§17.2/§17.3) is that under a PARTIAL declaration a zero-hit answer
# is a RESIDENCY MISS, never a finding of absence: so the record is asked,
# read-only, and the missing rows are faulted in. `_rank_options` and
# `participation_roles` already read the same truth store (#16404, #17511);
# this is the argument projection's own arm.
#
# ⛔ Read-only: no cache projection, no record write. The record answers the
# ontology row and the topology; EP state (`confidence`/posteriors/`ep_alpha`) is
# derived cache state the record refuses by name (§17.5), so a record-sourced
# node honestly reports `ep_state: absent` and an edge whose source bears no
# readable belief weighs "Unmeasured" rather than fabricating one (#11702).

#: Relation types the argument-graph hop loop walks, in record spelling (a
#: `coherence` operator is stored on the `IMPL` relation — `op_type` carries
#: the mechanism). Mirrors the hot Cypher's own `type(r) IN [...]` list.
_RECORD_GRAPH_REL_TYPES: tuple[str, ...] = (
    "IMPL", "NAND", "addresses", "dependsOn", "produces", "causes",
    "realises", "serves",
)
_RECORD_OPERATOR_REL_TYPES: tuple[str, ...] = ("IMPL", "NAND", "hasPart")
#: Mechanism relations an operator's typed edges carry in the argument-graph
#: hop loop (the hot Cypher's own `type(r) IN [...]` mechanism spellings).
_RECORD_OPERATOR_EDGE_REL_TYPES: tuple[str, ...] = ("IMPL", "NAND")
_RECORD_STRUCTURAL_REL_TYPE_SET: frozenset[str] = frozenset(
    {"addresses", "dependsOn", "produces", "causes", "realises", "serves"}
)
#: Labels a record row can carry for the endpoints this projection reads.
_RECORD_EPISTEMIC_LABEL_SET: frozenset[str] = frozenset(
    (*EPISTEMIC_LABELS, "Source")
)
_RECORD_LABEL_TUPLE: tuple[str, ...] = (*EPISTEMIC_LABELS, "Source")
#: Label priority for resolving an id whose label is unknown (options, goals) —
#: the same layer order the hot resolver's index arms walk.
_RECORD_RESOLVE_LABELS: tuple[str, ...] = ("Object", "Point", "Subject", "Event")
_RECORD_RELATION_COLUMNS: tuple[str, ...] = (
    "rel_type", "src_label", "src_key", "tgt_label", "tgt_key",
    "idx", "direction", "label", "weight", "confidence",
)
_RECORD_RELATION_SELECT = (
    "SELECT rel_type, src_label, src_key, tgt_label, tgt_key, "
    "       idx, direction, label, weight, confidence "
    "FROM public.relation "
)


def _record_field(row: Any, index: int, name: str) -> Any:
    """One cursor field, tolerating both tuple and mapping cursors."""
    if isinstance(row, Mapping):
        return row.get(name)
    if not row or len(row) <= index:
        return None
    return row[index]


def _record_relation_row(row: Any) -> dict[str, Any] | None:
    """Normalise one `public.relation` row into the record-edge shape."""
    rel = _record_field(row, 0, "rel_type")
    src_label = _record_field(row, 1, "src_label")
    src_key = _record_field(row, 2, "src_key")
    tgt_label = _record_field(row, 3, "tgt_label")
    tgt_key = _record_field(row, 4, "tgt_key")
    if not all(isinstance(part, str) and part
               for part in (rel, src_label, src_key, tgt_label, tgt_key)):
        return None
    raw_idx = _record_field(row, 5, "idx")
    try:
        idx = int(raw_idx or 0)
    except (TypeError, ValueError):
        idx = 0
    return {
        "rel": rel,
        "src_label": src_label,
        "src": src_key,
        "tgt_label": tgt_label,
        "tgt": tgt_key,
        "idx": idx,
        "direction": _record_field(row, 6, "direction"),
        "label": _record_field(row, 7, "label"),
        "weight": _record_field(row, 8, "weight"),
        "confidence": _record_field(row, 9, "confidence"),
    }


def _record_endpoint_id(
    props: Mapping[str, Any] | None,
    key: str,
) -> str:
    """The canonical endpoint id the hot rows' `coalesce(id, eventId, url)` names."""
    if isinstance(props, Mapping):
        canonical = _entity_id_of(props)
        if canonical:
            return canonical
    return key


def _record_view_props(props: Mapping[str, Any]) -> dict[str, Any]:
    """Record node props carrying the graph reader's baseline-state fields.

    The record refuses derived EP state by name (§17.5) and keeps the ONE
    authoritative input — the author-set baseline (`baseline_source` /
    `baseline_alpha` / `baseline_beta`, #7955). A baseline-only node in the hot
    cache reads `ep_state: baseline` with the prior mean (`ep_alpha` /
    `ep_beta` / `baseline_set`), so the same state is re-derived here; a
    posterior (`measured`) state is NEVER fabricated, and a point with no
    author baseline stays `absent` (#11702).
    """
    out = dict(props or {})
    if belief_value(
        confidence=out.get("confidence"),
        posterior_alpha=out.get("posterior_alpha"),
        posterior_beta=out.get("posterior_beta"),
        ep_alpha=out.get("ep_alpha"),
        ep_beta=out.get("ep_beta"),
    ) is not None:
        return out
    if out.get("baseline_source") != "set-by-author":
        return out
    from .weights import point_prior_from_record_props

    alpha, beta, immutable = point_prior_from_record_props(out)
    if not immutable:
        return out
    out.setdefault("ep_alpha", alpha)
    out.setdefault("ep_beta", beta)
    out.setdefault("baseline_set", True)
    return out


class _DecisionRecordSource:
    """Read-only durable-record view of a decision subgraph (#18042).

    Two arms, the same pair the truth-store readers already serve (#16404,
    #17511): Postgres (`sdk._truth_store_source()` → ``"pg"``) and the local
    JSONL journal snapshot (``"jsonl"``). Node props and the journal fold are
    cached on the instance, which lives for ONE read call — never across calls.
    A record that cannot answer must not be reported as a complete graph: the
    caller only reaches the record when the hot cache could not prove its
    answer complete, so record reads propagate their failure (→ 5xx / degraded)
    instead of returning a silently hollow 200.
    """

    def __init__(self, sdk: Any, kind: str, scope: Any) -> None:
        self.sdk = sdk
        self.kind = kind
        self.scope = scope
        self._node_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        self._snapshot: dict[str, Any] | None = None
        self._jsonl_relations: list[dict[str, Any]] | None = None

    # ── nodes ──

    def _jsonl_snapshot(self) -> dict[str, Any]:
        if self._snapshot is None:
            getter = getattr(self.sdk, "_journal_truth_snapshot", None)
            snap = getter() if callable(getter) else None
            self._snapshot = snap if isinstance(snap, dict) else {}
        return self._snapshot

    def read_nodes(
        self,
        wanted: Sequence[tuple[str, str]],
        *,
        strict: bool = True,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Hydrate `(label, key)` coords from the record — batched per label.

        ``strict`` (default) lets a record read failure propagate so the caller
        cannot serve a silently incomplete decision graph.
        """
        missing: list[tuple[str, str]] = []
        for label, key in wanted:
            if (not isinstance(label, str) or label not in _RECORD_EPISTEMIC_LABEL_SET
                    or not isinstance(key, str) or not key):
                continue
            if (label, key) not in self._node_cache:
                missing.append((label, key))
        if missing:
            missing = list(dict.fromkeys(missing))
            if self.kind == "jsonl":
                snap = self._jsonl_snapshot()
                typed = snap.get("typed_nodes") or {}
                aliases = snap.get("aliases") or {}
                for label, key in missing:
                    props = typed.get((label, key)) if isinstance(typed, Mapping) else None
                    if props is None and isinstance(aliases, Mapping):
                        canonical = aliases.get(key)
                        if isinstance(canonical, str) and isinstance(typed, Mapping):
                            props = typed.get((label, canonical))
                    self._node_cache[(label, key)] = (
                        dict(props) if isinstance(props, Mapping) and props else None
                    )
            else:
                from . import record_serve

                org_id, graph_id = self.scope
                by_label: dict[str, list[str]] = {}
                for label, key in missing:
                    by_label.setdefault(label, []).append(key)
                try:
                    with self.sdk._scoped_pg_record(org_id) as (conn, cur):
                        for label, keys in by_label.items():
                            batch = record_serve.read_nodes_batch(
                                conn, org_id=org_id, graph_id=graph_id,
                                label=label, keys=keys, cur=cur,
                            )
                            for key in keys:
                                props = (batch or {}).get(key)
                                self._node_cache[(label, key)] = (
                                    dict(props)
                                    if isinstance(props, dict) and props else None
                                )
                except Exception:
                    if strict:
                        raise
                    logger.debug("decision graph record node read failed", exc_info=True)
                    for coord in missing:
                        self._node_cache.setdefault(coord, None)
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for label, key in wanted:
            if not isinstance(label, str) or not isinstance(key, str):
                continue
            props = self._node_cache.get((label, key))
            if isinstance(props, dict) and props:
                out[(label, key)] = props
        return out

    def resolve_any(
        self,
        ids: Sequence[str],
    ) -> dict[str, tuple[str, dict[str, Any]]]:
        """Resolve ids of UNKNOWN label from the record → `{id: (label, props)}`."""
        wanted = [i for i in dict.fromkeys(ids or ()) if isinstance(i, str) and i]
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        remaining = list(wanted)
        for label in _RECORD_RESOLVE_LABELS:
            if not remaining:
                break
            batch = self.read_nodes([(label, key) for key in remaining])
            for key in list(remaining):
                props = batch.get((label, key))
                if props and key not in out:
                    out[key] = (label, props)
                    remaining.remove(key)
        if remaining and self.kind == "pg":
            lookup = getattr(self.sdk, "_lookup_nodes_by_label_in_record", None)
            if callable(lookup):
                hits = lookup(remaining, labels=_RECORD_LABEL_TUPLE)
                for (label, key), props in (hits or {}).items():
                    if (key in remaining and key not in out
                            and isinstance(props, dict) and props):
                        out[key] = (str(label), props)
        return out

    def decision_node(
        self,
        decision_id: str,
    ) -> tuple[str, list[str], dict[str, Any]] | None:
        """The decision Event from the record as `(did, labels, props)`."""
        if not isinstance(decision_id, str) or not decision_id:
            return None
        if self.kind == "jsonl":
            snap = self._jsonl_snapshot()
            typed = snap.get("typed_nodes") or {}
            aliases = snap.get("aliases") or {}
            candidates = [decision_id]
            canonical = aliases.get(decision_id) if isinstance(aliases, Mapping) else None
            if isinstance(canonical, str) and canonical not in candidates:
                candidates.append(canonical)
            for key in candidates:
                props = typed.get(("Event", key)) if isinstance(typed, Mapping) else None
                if not isinstance(props, Mapping) or not props:
                    continue
                canonical_id = str(props.get("id") or props.get("eventId") or key)
                return canonical_id, ["Event"], dict(props)
            return None
        org_id, graph_id = self.scope
        # A record read failure must propagate (→ 5xx), never become a 404
        # "Decision not found": the caller only reaches here because the hot
        # cache already missed, and a record that could not answer is not
        # evidence of absence (§17.2/#18042).
        with self.sdk._scoped_pg_record(org_id) as (_conn, cur):
            cur.execute(
                "SELECT node_key, id, event_id FROM public.event "
                "WHERE org_id = %s AND graph_id = %s "
                "AND (node_key = %s OR id = %s OR event_id = %s) LIMIT 1",
                (org_id, graph_id, decision_id, decision_id, decision_id),
            )
            row = cur.fetchone()
        key = _record_field(row, 0, "node_key")
        if not isinstance(key, str) or not key:
            return None
        props = self.read_nodes([("Event", key)], strict=True).get(("Event", key))
        if not props:
            return None
        out = dict(props)
        canonical = _record_field(row, 1, "id") or key
        out.setdefault("id", canonical)
        out.setdefault("eventId", _record_field(row, 2, "event_id") or canonical)
        return str(canonical), ["Event"], out

    # ── relations ──

    def _snapshot_relations(self) -> list[dict[str, Any]]:
        if self._jsonl_relations is not None:
            return self._jsonl_relations
        snap = self._jsonl_snapshot()
        labels = snap.get("labels") or {}
        aliases = snap.get("aliases") or {}
        rows: list[dict[str, Any]] = []
        for edge in snap.get("edges") or ():
            if not isinstance(edge, Mapping):
                continue
            rel = edge.get("rel")
            src_raw, tgt_raw = edge.get("src"), edge.get("tgt")
            if (not isinstance(rel, str) or not rel
                    or not isinstance(src_raw, str) or not isinstance(tgt_raw, str)):
                continue
            src = (aliases.get(src_raw, src_raw)
                   if isinstance(aliases, Mapping) else src_raw)
            tgt = (aliases.get(tgt_raw, tgt_raw)
                   if isinstance(aliases, Mapping) else tgt_raw)
            src_label = edge.get("src_label") or (
                labels.get(src) if isinstance(labels, Mapping) else None)
            tgt_label = edge.get("tgt_label") or (
                labels.get(tgt) if isinstance(labels, Mapping) else None)
            try:
                idx = int(edge.get("idx") or 0)
            except (TypeError, ValueError):
                idx = 0
            rows.append({
                "rel": rel,
                "src_label": src_label,
                "src": src,
                "tgt_label": tgt_label,
                "tgt": tgt,
                "idx": idx,
                "direction": edge.get("direction"),
                "label": edge.get("label"),
                "weight": edge.get("weight"),
                "confidence": edge.get("confidence"),
            })
        self._jsonl_relations = rows
        return rows

    def relations(
        self,
        seed_keys: Sequence[str],
        rel_types: Sequence[str] | None,
    ) -> list[dict[str, Any]]:
        """Relation rows touching *seed_keys* (either endpoint), read-only."""
        seeds = sorted({k for k in seed_keys if isinstance(k, str) and k})
        if not seeds:
            return []
        types = tuple(dict.fromkeys(rel_types)) if rel_types else None
        if self.kind == "jsonl":
            seed_set = set(seeds)
            type_set = set(types) if types else None
            return [
                r for r in self._snapshot_relations()
                if (r["src_label"] in _RECORD_EPISTEMIC_LABEL_SET
                    and r["tgt_label"] in _RECORD_EPISTEMIC_LABEL_SET
                    and (type_set is None or r["rel"] in type_set)
                    and (r["src"] in seed_set or r["tgt"] in seed_set))
            ]
        org_id, graph_id = self.scope
        sql = _RECORD_RELATION_SELECT + (
            "WHERE org_id = %s AND graph_id = %s "
            "AND (src_key = ANY(%s) OR tgt_key = ANY(%s)) "
            "AND src_label = ANY(%s) AND tgt_label = ANY(%s)"
        )
        params: list[Any] = [org_id, graph_id, seeds, seeds,
                             list(_RECORD_LABEL_TUPLE), list(_RECORD_LABEL_TUPLE)]
        if types:
            sql += " AND rel_type = ANY(%s)"
            params.append(list(types))
        with self.sdk._scoped_pg_record(org_id) as (_conn, cur):
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
        return [r for r in (_record_relation_row(raw) for raw in rows or ()) if r]

    def relations_from_point(
        self,
        point_keys: Sequence[str],
        rel_types: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Typed edges whose source is one of the given operator Points."""
        points = sorted({k for k in point_keys if isinstance(k, str) and k})
        types = tuple(dict.fromkeys(rel_types))
        if not points or not types:
            return []
        if self.kind == "jsonl":
            point_set, type_set = set(points), set(types)
            return [
                r for r in self._snapshot_relations()
                if (r["src_label"] == "Point" and r["src"] in point_set
                    and r["rel"] in type_set
                    and r["tgt_label"] in _RECORD_EPISTEMIC_LABEL_SET)
            ]
        org_id, graph_id = self.scope
        with self.sdk._scoped_pg_record(org_id) as (_conn, cur):
            cur.execute(
                _RECORD_RELATION_SELECT +
                "WHERE org_id = %s AND graph_id = %s "
                "AND src_label = 'Point' AND src_key = ANY(%s) "
                "AND rel_type = ANY(%s) AND tgt_label = ANY(%s)",
                (org_id, graph_id, points, list(types),
                 list(_RECORD_LABEL_TUPLE)),
            )
            rows = cur.fetchall()
        return [r for r in (_record_relation_row(raw) for raw in rows or ()) if r]

    # ── read-model arms ──

    def resolve_nodes(
        self,
        ids: Sequence[str],
        *,
        registry: Any = None,
        visibility: ReadVisibilityPolicy | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Node views for ids of unknown label, in `_ro_resolve_batch` shape."""
        resolved = self.resolve_any(ids)
        out: dict[str, dict[str, Any]] = {}
        for req in dict.fromkeys(ids or ()):
            hit = resolved.get(req)
            if hit is None:
                continue
            label, props = hit
            if is_operator_node(props):
                continue
            node = _project_node(
                _record_view_props(props), [label], registry=registry)
            canonical = _entity_id_of(props)
            if not canonical or not _admit_node(visibility, canonical):
                continue
            out[req] = node
            out.setdefault(canonical, node)
        return out

    def mitigations_for_operators(
        self,
        operator_ids: Sequence[str],
        *,
        visibility: ReadVisibilityPolicy | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        ops = sorted({k for k in operator_ids if isinstance(k, str) and k})
        if not ops:
            return {}
        if self.kind == "jsonl":
            op_set = set(ops)
            rows = [
                r for r in self._snapshot_relations()
                if r["rel"] == "mitigated_by" and r["src"] in op_set
            ]
        else:
            org_id, graph_id = self.scope
            with self.sdk._scoped_pg_record(org_id) as (_conn, cur):
                cur.execute(
                    _RECORD_RELATION_SELECT +
                    "WHERE org_id = %s AND graph_id = %s "
                    "AND rel_type = 'mitigated_by' AND src_key = ANY(%s)",
                    (org_id, graph_id, ops),
                )
                raw_rows = cur.fetchall()
            rows = [r for r in (_record_relation_row(raw) for raw in raw_rows or ()) if r]
        props_by = self.read_nodes([(r["tgt_label"], r["tgt"]) for r in rows])
        from .weights import point_confidence_from_record_props

        by_op: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            op_id, mit_id = row["src"], row["tgt"]
            if not isinstance(mit_id, str) or not mit_id:
                continue
            if not _admit_node(visibility, mit_id):
                continue
            props = props_by.get((row["tgt_label"], mit_id))
            if not isinstance(props, Mapping) or not props:
                continue
            hydrated = dict(props)
            if hydrated.get("confidence") is None:
                # Mirrors the scenario overlay (#16404): the record carries the
                # author baseline, the derived confidence mirror lives only in
                # the cache, so re-derive the prior mean the graph reader would
                # have reported rather than defaulting to a neutral 0.5.
                hydrated["confidence"] = point_confidence_from_record_props(hydrated)
            entry = _mitigation_row_entry(mit_id, hydrated)
            if entry is None:
                continue
            by_op.setdefault(op_id, []).append(entry)
        return by_op

    def source_rows(
        self,
        claim_ids: Sequence[str],
    ) -> list[tuple[str, dict[str, Any], str]]:
        """`(sid, sprops, fid)` Source rows backing *claim_ids* (#18042)."""
        claims = sorted({k for k in claim_ids if isinstance(k, str) and k})
        if not claims:
            return []
        claim_set = set(claims)
        rel_types = ("references", "extractedFrom")
        if self.kind == "jsonl":
            rows = [
                r for r in self._snapshot_relations()
                if r["rel"] in rel_types and (
                    (r["src_label"] == "Source" and r["tgt"] in claim_set)
                    or (r["tgt_label"] == "Source" and r["src"] in claim_set)
                )
            ]
        else:
            org_id, graph_id = self.scope
            with self.sdk._scoped_pg_record(org_id) as (_conn, cur):
                cur.execute(
                    _RECORD_RELATION_SELECT +
                    "WHERE org_id = %s AND graph_id = %s "
                    "AND rel_type IN ('references', 'extractedFrom') "
                    "AND ((src_label = 'Source' AND tgt_key = ANY(%s)) "
                    "  OR (tgt_label = 'Source' AND src_key = ANY(%s)))",
                    (org_id, graph_id, claims, claims),
                )
                raw_rows = cur.fetchall()
            rows = [r for r in (_record_relation_row(raw) for raw in raw_rows or ()) if r]
        wanted: list[tuple[str, str]] = []
        for row in rows:
            if row["src_label"] == "Source":
                wanted.append((row["src_label"], row["src"]))
            if row["tgt_label"] == "Source":
                wanted.append((row["tgt_label"], row["tgt"]))
        props_by = self.read_nodes(wanted)
        out: list[tuple[str, dict[str, Any], str]] = []
        for row in rows:
            if row["src_label"] == "Source":
                coord, fid = (row["src_label"], row["src"]), row["tgt"]
            elif row["tgt_label"] == "Source":
                coord, fid = (row["tgt_label"], row["tgt"]), row["src"]
            else:
                continue
            sprops = props_by.get(coord)
            if not isinstance(sprops, Mapping) or not sprops:
                continue
            sid = _entity_id_of(sprops) or coord[1]
            out.append((sid, dict(sprops), fid))
        return out

    def goal_link_ids(
        self,
        decision_id: str,
        option_ids: Sequence[str],
        *,
        goal_kinds: Sequence[str],
        visibility: ReadVisibilityPolicy | None = None,
    ) -> set[str]:
        """Goal ids linked to *decision_id* / its options in the record (#18042).

        Mirrors the predicate set of `decision_linked_goal_ids` (direct links on
        the decision, 2-hop links via its options, operator-carried links and
        the reversed operator-input link) closely enough to restore the
        `affected_goals` block when the hot graph lost those rows.
        """
        if not isinstance(decision_id, str) or not decision_id:
            return set()
        options = {o for o in option_ids or () if isinstance(o, str) and o}
        seeds = sorted({decision_id, *options})
        rows = self.relations(seeds, None)
        if not rows:
            return set()
        wanted: list[tuple[str, str]] = []
        for row in rows:
            wanted.append((row["src_label"], row["src"]))
            wanted.append((row["tgt_label"], row["tgt"]))
        props_by = self.read_nodes(wanted)
        operator_ids: set[str] = set()
        for row in rows:
            for lbl, key in ((row["src_label"], row["src"]),
                             (row["tgt_label"], row["tgt"])):
                if lbl != "Point" or key in operator_ids:
                    continue
                props = props_by.get((lbl, key))
                if isinstance(props, Mapping) and is_operator_node(props):
                    operator_ids.add(key)
        operator_ids.discard(decision_id)
        # A visibility-denied operator must not carry a link into the answer —
        # `decision_linked_goal_ids` drops such rows too (`_visible(op_id)`).
        operator_ids = {
            op for op in operator_ids if _admit_node(visibility, op)
        }
        op_edges: list[dict[str, Any]] = []
        if operator_ids:
            op_edges = self.relations_from_point(
                sorted(operator_ids), _RECORD_OPERATOR_REL_TYPES)
            extra: list[tuple[str, str]] = []
            for row in op_edges:
                extra.append((row["src_label"], row["src"]))
                extra.append((row["tgt_label"], row["tgt"]))
            if extra:
                props_by = {**props_by, **self.read_nodes(extra)}
        link_preds = _DECISION_LINK_PREDICATES
        candidates: set[str] = set()

        def _is_operator_coord(label: Any, key: Any) -> bool:
            return label == "Point" and isinstance(key, str) and key in operator_ids

        def _option_links_ok(opt_id: Any) -> bool:
            """Option-hop filter of `decision_linked_goal_ids` (#16673)."""
            if opt_id not in options:
                return False
            opt_props: Mapping[str, Any] | None = None
            for cand_label in _RECORD_LABEL_TUPLE:
                candidate_props = props_by.get((cand_label, opt_id))
                if isinstance(candidate_props, Mapping) and candidate_props:
                    opt_props = candidate_props
                    break
            if opt_props is None:
                return True
            if opt_props.get("outdated"):
                return False
            return str(opt_props.get("status") or "live") not in (
                "retracted", "superseded", "deprecated", "deleted",
            )

        for row in rows:
            rel = row["rel"]
            if rel == "INPUT" or rel in _SKOS_EXCLUDED_RELS:
                continue
            s_id = _record_endpoint_id(
                props_by.get((row["src_label"], row["src"])), row["src"])
            t_id = _record_endpoint_id(
                props_by.get((row["tgt_label"], row["tgt"])), row["tgt"])
            if s_id == t_id:
                continue
            if _is_operator_coord(row["src_label"], row["src"]) or \
                    _is_operator_coord(row["tgt_label"], row["tgt"]):
                continue
            if decision_id in (s_id, t_id):
                candidates.add(t_id if s_id == decision_id else s_id)
            elif rel in link_preds:
                # Hot body 2 (`decision_linked_goal_ids`) drops neutralized
                # edges (`coalesce(r.direction, '->') <> '-'`).
                if str(row.get("direction") or "->") == "-":
                    continue
                if _option_links_ok(s_id):
                    candidates.add(t_id)
                if _option_links_ok(t_id):
                    candidates.add(s_id)
        for op_id in sorted(operator_ids):
            op_props = props_by.get(("Point", op_id))
            if not isinstance(op_props, Mapping):
                continue
            if (str(op_props.get("status") or "live") != "live"
                    or op_props.get("outdated")
                    or str(op_props.get("direction") or "->") == "-"):
                continue
            idx0: list[tuple[str, str]] = []
            later: list[tuple[str, str]] = []
            for edge in op_edges:
                if edge["src_label"] != "Point" or edge["src"] != op_id:
                    continue
                if edge["rel"] not in link_preds:
                    continue
                # Hot `op_live`: coalesce(op.direction, r.direction, '->') <> '-'.
                if str(op_props.get("direction") or edge.get("direction") or "->") == "-":
                    continue
                coord = (
                    _record_endpoint_id(
                        props_by.get((edge["tgt_label"], edge["tgt"])),
                        edge["tgt"]),
                    edge["tgt_label"],
                )
                if edge["idx"] >= 1:
                    later.append(coord)
                else:
                    idx0.append(coord)
            if not idx0 or not later:
                continue
            for head_id, _head_label in idx0:
                head_anchor = head_id == decision_id or _option_links_ok(head_id)
                for tail_id, _tail_label in later:
                    if head_id == tail_id:
                        continue
                    if head_anchor:
                        candidates.add(tail_id)
                    if tail_id == decision_id and head_id != decision_id:
                        candidates.add(head_id)
                    elif _option_links_ok(tail_id):
                        # Body 6: goal at idx0, option at idx>=1.
                        candidates.add(head_id)
        candidates.discard(decision_id)
        kind_set = {str(k).lower() for k in goal_kinds}
        out: set[str] = set()
        for gid in sorted(candidates):
            if not _admit_node(visibility, gid):
                continue
            label = None
            props: Mapping[str, Any] | None = None
            for cand_label in _RECORD_LABEL_TUPLE:
                candidate_props = props_by.get((cand_label, gid))
                if isinstance(candidate_props, Mapping) and candidate_props:
                    label, props = cand_label, candidate_props
                    break
            if label is None or props is None:
                continue
            if is_operator_node(props):
                continue
            kind = str(props.get("objectKind") or props.get("pointKind") or "").lower()
            if not kind or kind not in kind_set:
                continue
            if label not in ("Object", "Point"):
                continue
            if is_terminal_status(
                props.get("status"), bool(props.get("outdated")),
                is_closed=props.get("isClosed"),
                stage_slot=props.get("pipelineSlot"),
            ):
                continue
            out.add(gid)
        return out


def _decision_record_source(sdk: Any) -> _DecisionRecordSource | None:
    """The durable-record view for a decision-graph read, or None when unarmed."""
    getter = getattr(sdk, "_truth_store_source", None)
    if not callable(getter):
        return None
    try:
        source = getter()
    except Exception:
        return None
    if not isinstance(source, tuple) or len(source) != 2:
        return None
    kind, scope = source
    if kind not in ("pg", "jsonl"):
        return None
    return _DecisionRecordSource(sdk, kind, scope)


def _record_declaration_partial(sdk: Any) -> bool:
    """Is the graph's residency declaration partial? Missing telemetry is quiet."""
    try:
        from .sense_making_health import declaration_is_partial

        # A cached COMPLETE read can go stale when eviction flips the marker to
        # PARTIAL; the fallback decision must use the CURRENT declaration or a
        # decision whose options stayed resident serves a hollow graph (#18042).
        return declaration_is_partial(sdk, fresh=True)
    except Exception:
        return False


def _record_argument_hop_rows(
    record: _DecisionRecordSource,
    frontier: Sequence[str],
) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Record-sourced `(op_rows, direct_rows, struct_rows)` for *frontier*.

    Each row carries the SAME tuple shape the hot Cypher returns, endpoint
    labels and props included, so the caller's single classification pass
    applies identically to both stores — no second edge shaper to drift.
    """
    seeds = [s for s in dict.fromkeys(frontier) if isinstance(s, str) and s]
    if not seeds:
        return [], [], []
    seed_set = set(seeds)
    incident = record.relations(seeds, _RECORD_GRAPH_REL_TYPES)
    if not incident:
        return [], [], []
    wanted: list[tuple[str, str]] = []
    for row in incident:
        wanted.append((row["src_label"], row["src"]))
        wanted.append((row["tgt_label"], row["tgt"]))
    props_by = record.read_nodes(wanted)

    candidate_ops: set[str] = set()
    for row in incident:
        for lbl, key in ((row["src_label"], row["src"]),
                         (row["tgt_label"], row["tgt"])):
            if lbl != "Point" or not isinstance(key, str):
                continue
            props = props_by.get((lbl, key))
            if isinstance(props, Mapping) and is_operator_node(props):
                candidate_ops.add(key)
    op_edges: list[dict[str, Any]] = []
    if candidate_ops:
        op_edges = record.relations_from_point(
            sorted(candidate_ops), _RECORD_OPERATOR_EDGE_REL_TYPES)
        extra: list[tuple[str, str]] = []
        for row in op_edges:
            extra.append((row["src_label"], row["src"]))
            extra.append((row["tgt_label"], row["tgt"]))
        if extra:
            props_by = {**props_by, **record.read_nodes(extra)}

    operator_ids: set[str] = set()
    op_rows: list[tuple] = []
    for op_id in sorted(candidate_ops):
        op_props = props_by.get(("Point", op_id))
        if not isinstance(op_props, Mapping) or not is_operator_node(op_props):
            continue
        if (str(op_props.get("status") or "live") != "live"
                or op_props.get("outdated")
                or str(op_props.get("direction") or "->") == "-"):
            continue
        operator_ids.add(op_id)
        indexed: list[tuple[str, str]] = []
        others: list[dict[str, Any]] = []
        for edge in op_edges:
            if edge["src_label"] != "Point" or edge["src"] != op_id:
                continue
            if edge["rel"] not in _RECORD_OPERATOR_EDGE_REL_TYPES:
                continue
            if edge["idx"] >= 1:
                others.append(edge)
            else:
                indexed.append((edge["tgt_label"], edge["tgt"]))
        if not indexed or not others:
            continue
        op_mech = op_props.get("op_type")
        op_label = op_props.get("label")
        op_direction = op_props.get("direction")
        for src_label, src_key in dict.fromkeys(indexed):
            src_props = props_by.get((src_label, src_key))
            if not isinstance(src_props, Mapping) or not src_props:
                continue
            src_id = _record_endpoint_id(src_props, src_key)
            for edge in others:
                dst_label, dst_key = edge["tgt_label"], edge["tgt"]
                dst_props = props_by.get((dst_label, dst_key))
                if not isinstance(dst_props, Mapping) or not dst_props:
                    continue
                dst_id = _record_endpoint_id(dst_props, dst_key)
                if src_id == dst_id:
                    continue
                # Match the hot Cypher frontier query: at least one endpoint of
                # each emitted operator pair must lie on the current frontier so
                # multi-target operators cannot fan out past the 2-hop bound.
                if not ({src_id, src_key, dst_id, dst_key} & seed_set):
                    continue
                op_rows.append((
                    src_id, [src_label], _record_view_props(src_props),
                    dst_id, [dst_label], _record_view_props(dst_props),
                    op_id,
                    str(op_mech or edge["rel"]),
                    str(op_label or edge.get("label") or op_mech or edge["rel"]),
                    str(op_direction or edge.get("direction") or "->"),
                ))

    dir_rows: list[tuple] = []
    struct_rows: list[tuple] = []
    for row in incident:
        rel = row["rel"]
        if row["src_label"] == "Point" and row["src"] in operator_ids:
            continue
        is_struct = rel in _RECORD_STRUCTURAL_REL_TYPE_SET
        if rel not in _RECORD_OPERATOR_REL_TYPES and not is_struct:
            continue
        src_props = props_by.get((row["src_label"], row["src"]))
        tgt_props = props_by.get((row["tgt_label"], row["tgt"]))
        if (not isinstance(src_props, Mapping) or not src_props
                or not isinstance(tgt_props, Mapping) or not tgt_props):
            continue
        if is_operator_node(src_props) or is_operator_node(tgt_props):
            continue
        src_id = _record_endpoint_id(src_props, row["src"])
        tgt_id = _record_endpoint_id(tgt_props, row["tgt"])
        if src_id == tgt_id:
            continue
        direction = str(row.get("direction") or "->")
        if direction == "-":
            continue
        if is_struct:
            struct_rows.append((
                src_id, [row["src_label"]], _record_view_props(src_props),
                tgt_id, [row["tgt_label"]], _record_view_props(tgt_props),
                rel, str(row.get("label") or rel), direction,
            ))
        else:
            raw_label = row.get("label")
            dir_rows.append((
                src_id, [row["src_label"]], _record_view_props(src_props),
                tgt_id, [row["tgt_label"]], _record_view_props(tgt_props),
                rel, str(raw_label or rel), raw_label, direction,
            ))
    return op_rows, dir_rows, struct_rows


def _shape_arg_edge_record(
    *,
    sid: str,
    slbls: Any,
    sprops: Any,
    tid: str,
    tlbls: Any,
    tprops: Any,
    operator_id: str | None,
    edge_kind: str,
    mechanism: str,
    predicate: str,
    direction: str,
    visibility: ReadVisibilityPolicy | None,
    label: Any = None,
    edge_class: str | None = None,
) -> dict[str, Any] | None:
    """The single filter+shape every argument-graph edge row passes through.

    Shared by the hot Cypher blocks and the durable-record fault-in (#18042), so
    the two stores cannot classify or shape an edge differently.
    """
    if not _admit_edge(visibility, sid, tid, operator_id=operator_id):
        return None
    if is_operator_node(dict(sprops or {})) or is_operator_node(dict(tprops or {})):
        return None
    if predicate in _SKOS_EXCLUDED_RELS or direction == "-":
        return None
    # Structural readers already filter by relation type; the label is display data.
    if (edge_class != "structural"
            and predicate not in _ARGUMENT_PREDICATES
            and predicate not in _STRUCTURAL_BUSINESS_PREDICATES):
        return None
    klass = edge_class or (
        "structural" if predicate in _STRUCTURAL_BUSINESS_PREDICATES else "argument"
    )
    rec = {
        "from_id": sid, "from_labels": list(slbls or []), "from_props": dict(sprops or {}),
        "to_id": tid, "to_labels": list(tlbls or []), "to_props": dict(tprops or {}),
        "operator_id": operator_id, "edge_kind": edge_kind,
        "edge_class": klass,
        "mechanism": mechanism, "predicate": predicate, "direction": direction,
    }
    if label is not None:
        rec["label"] = label
    return rec


def _merge_source_rows(
    rows: Sequence[Any],
    src_by_id: dict[str, dict[str, Any]],
    *,
    visibility: ReadVisibilityPolicy | None,
) -> bool:
    """Fold `(sid, sprops, fid)` source rows into *src_by_id* in place.

    Returns True when the rows added a Source or a `for_entity_ids` link —
    the caller's `record_used` marker depends on the LINK too, not just on
    the source count.
    """
    changed = False
    for sid, sprops, fid in rows or ():
        if not sid or not _admit_node(visibility, sid):
            continue
        entry = src_by_id.get(sid)
        if entry is None:
            sp = dict(sprops or {})
            entry = {
                "id": sid,
                "title": sp.get("title") or sp.get("name") or sp.get("url") or sid,
                "url": sp.get("url"),
                "credibility_tier": sp.get("credibilityTier"),
                "for_entity_ids": [],
            }
            src_by_id[sid] = entry
            changed = True
        if fid and _admit_node(visibility, fid) and fid not in entry["for_entity_ids"]:
            entry["for_entity_ids"].append(fid)
            changed = True
    return changed


def decision_argument_graph(
    sdk: Any,
    decision_id: str,
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Project a Decision's ranked options and depth-2 epistemic argument graph.

    Shares one truth-store snapshot scope across the call (#16461) so the
    durable-record fault-in does not pay a pooled connection and a JSONL fold
    per reader.
    """
    scope_factory = getattr(sdk, "_truth_snapshot_scope", None)
    if callable(scope_factory):
        with scope_factory():
            return _decision_argument_graph_impl(
                sdk, decision_id, visibility=visibility
            )
    return _decision_argument_graph_impl(sdk, decision_id, visibility=visibility)


def _decision_argument_graph_impl(
    sdk: Any,
    decision_id: str,
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    goal_kinds = (
        set(registry.read_filter_kinds("goal"))
        if registry is not None
        else {"goal", "core:goal"}
    )
    # #18042: the durable record is asked only when the hot read needs it
    # (a missing decision/option, or a PARTIAL residency declaration, where an
    # empty hot answer is a residency miss and never an absence finding).
    record = _decision_record_source(sdk)
    record_used = False

    d_rows = g.ro_query(
        "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
        f"RETURN coalesce(d.id, d.eventId) AS did, labels(d), {_entity_scalar_map('d')} AS props LIMIT 1",
        params={"did": decision_id},
    ).result_set
    decision_from_record = False
    if not d_rows and record is not None:
        # A record read failure propagates (5xx) rather than becoming a false
        # "Decision not found" 404 for a decision that may well exist.
        rec_decision = record.decision_node(decision_id)
        if rec_decision is not None:
            d_rows = [rec_decision]
            decision_from_record = True
            record_used = True
    if not d_rows:
        raise SenseMakingNotFoundError(f"Decision not found: {decision_id!r}")
    resolved_did, d_labels, d_raw = d_rows[0]
    d_props = dict(d_raw or {})
    if not names_a_decision(d_props.get("eventKind")) or not _admit_node(visibility, resolved_did):
        raise SenseMakingNotFoundError(f"Decision not found: {decision_id!r}")
    dec_node = _project_node(d_props, list(d_labels or ["Event"]), registry=registry)

    ranking: dict[str, Any] | None = None
    ranking_unavailable = False
    ranking_error: str | None = None
    try:
        if visibility is None:
            ranking = sdk._rank_options(resolved_did)
        else:
            ranking = sdk._rank_options(resolved_did, visibility=visibility)
    except (ValueError, UnaddressableClaimError, CalibrationError) as exc:
        ranking_unavailable = True
        ranking_error = str(exc)

    roles_res = participation_roles(sdk, resolved_did)
    ranked_rows = (
        list(ranking.get("options") or ())
        if ranking is not None
        else [
            {
                "option_id": oid,
                "rank": None,
                "confidence": None,
                "role": role,
                "basis": {"kind": "scenario", "node": "not-computed"},
            }
            for oid, role in roles_res["roles"].items()
        ]
    )

    visible_opt_ids = [r["option_id"] for r in ranked_rows if _admit_node(visibility, r.get("option_id"))]
    opt_meta = _ro_resolve_batch(g, visible_opt_ids, registry=registry, visibility=visibility)
    missing_opt_ids: list[str] = []
    if record is not None:
        missing_opt_ids = [oid for oid in visible_opt_ids if oid not in opt_meta]
        if missing_opt_ids:
            rec_opt_meta = record.resolve_nodes(
                missing_opt_ids, registry=registry, visibility=visibility)
            if rec_opt_meta:
                # The hot cache stays the first source; the record fills gaps.
                opt_meta = {**rec_opt_meta, **opt_meta}
                record_used = True
    # Refresh the residency declaration unconditionally (never short-circuited
    # by decision_from_record, missing_opt_ids, or record availability): when
    # projection_status primed a short-TTL COMPLETE entry just before eviction,
    # the route's post-read projection_status call must still observe PARTIAL
    # even when the record cannot restore every option (#18042).
    cache_is_partial = _record_declaration_partial(sdk)
    # A declared PARTIAL cache cannot prove its own answer complete (§17.3), so
    # the record fills the whole argument neighbourhood rather than only the
    # gaps a hit count happened to reveal.
    needs_record_graph = record is not None and (
        decision_from_record or bool(missing_opt_ids) or cache_is_partial
    )

    # Depth-2 epistemic neighbourhood touching options & decision node (operators & direct IMPL/NAND/coherence)
    arg_nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str, str | None]] = set()
    hop_frontier = list(dict.fromkeys([*visible_opt_ids, resolved_did]))
    visited_hop = set(hop_frontier)
    raw_edge_records: list[dict[str, Any]] = []
    record_endpoint_ids: set[str] = set()

    for _depth in range(2):
        if not hop_frontier:
            break
        next_frontier: list[str] = []
        # Operator-mediated incoming & outgoing edges on target nodes
        src_map = _entity_scalar_map("src")
        dst_map = _entity_scalar_map("dst")
        op_edge_filters = (
            "WHERE type(r) IN ['IMPL', 'NAND', 'coherence', 'addresses', 'dependsOn', "
            "'produces', 'causes', 'realises', 'serves'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND src <> dst "
            "AND coalesce(src.is_operator, false) = false "
            "AND coalesce(dst.is_operator, false) = false "
            "AND NOT src:Concept AND NOT src:ConceptScheme AND NOT src:Tag "
            "AND NOT dst:Concept AND NOT dst:ConceptScheme AND NOT dst:Tag "
            "RETURN coalesce(src.id, src.eventId, src.url) AS sid, labels(src), "
            f"{src_map} AS sprops, "
            "       coalesce(dst.id, dst.eventId, dst.url) AS did, labels(dst), "
            f"{dst_map} AS tprops, "
            "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
            "coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "       coalesce(op.direction, r.direction, '->') AS dir"
        )
        op_rows = g.ro_query(
            _indexed_unwind_query(
                "src", "ids",
                [
                    "MATCH (src)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(dst) "
                    + op_edge_filters
                ],
                loop_var="fid",
            )
            + " UNION "
            + _indexed_unwind_query(
                "dst", "ids",
                [
                    "MATCH (dst)<-[r]-(op:Point {is_operator:true})<-[:INPUT {idx:0}]-(src) "
                    + op_edge_filters
                ],
                loop_var="fid",
            ),
            params={"ids": hop_frontier},
        ).result_set
        for sid, slbls, sprops, tid, tlbls, tprops, op_id, mech, pred, direction in op_rows:
            rec = _shape_arg_edge_record(
                sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                tprops=tprops, operator_id=op_id, edge_kind="operator",
                mechanism=mech, predicate=pred, direction=direction,
                visibility=visibility,
            )
            if rec is None:
                continue
            raw_edge_records.append(rec)
            for nid in (sid, tid):
                if nid not in visited_hop:
                    visited_hop.add(nid)
                    next_frontier.append(nid)

        # Legacy direct IMPL/NAND edges without operators
        dir_edge_filters = (
            "WHERE coalesce(src.is_operator, false) = false "
            "AND coalesce(dst.is_operator, false) = false "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND NOT src:Concept AND NOT src:ConceptScheme AND NOT src:Tag "
            "AND NOT dst:Concept AND NOT dst:ConceptScheme AND NOT dst:Tag "
            "RETURN coalesce(src.id, src.eventId, src.url) AS sid, labels(src), "
            f"{src_map} AS sprops, "
            "       coalesce(dst.id, dst.eventId, dst.url) AS did, labels(dst), "
            f"{dst_map} AS tprops, "
            "       type(r) AS mech, coalesce(r.label, type(r)) AS pred, "
            "       r.label AS raw_label, coalesce(r.direction, '->') AS dir"
        )
        dir_rows = g.ro_query(
            _indexed_unwind_query(
                "src", "ids",
                ["MATCH (src)-[r:IMPL|NAND]->(dst) " + dir_edge_filters],
                loop_var="fid",
            )
            + " UNION "
            + _indexed_unwind_query(
                "dst", "ids",
                ["MATCH (dst)<-[r:IMPL|NAND]-(src) " + dir_edge_filters],
                loop_var="fid",
            ),
            params={"ids": hop_frontier},
        ).result_set
        for sid, slbls, sprops, tid, tlbls, tprops, mech, pred, raw_label, direction in dir_rows:
            rec = _shape_arg_edge_record(
                sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                tprops=tprops, operator_id=None, edge_kind="direct",
                mechanism=mech, predicate=pred, direction=direction,
                label=_direct_edge_stored_label(raw_label, mech),
                visibility=visibility,
            )
            if rec is None:
                continue
            raw_edge_records.append(rec)
            for nid in (sid, tid):
                if nid not in visited_hop:
                    visited_hop.add(nid)
                    next_frontier.append(nid)

        # Declared structural / business links touching the frontier (#16673):
        # Goal addresses / Requirement serves / etc. are VISIBLE criterion links,
        # never support/refute evidence. Added with edge_class="structural".
        a_map = _entity_scalar_map("a")
        b_map = _entity_scalar_map("b")
        struct_filters = (
            "WHERE type(r) IN ['addresses', 'dependsOn', 'produces', 'causes', "
            "'realises', 'serves'] "
            "AND coalesce(a.is_operator, false) = false "
            "AND coalesce(b.is_operator, false) = false "
            "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag "
            "AND NOT b:Concept AND NOT b:ConceptScheme AND NOT b:Tag "
            "AND coalesce(a.id, a.eventId) <> coalesce(b.id, b.eventId) "
            "RETURN coalesce(a.id, a.eventId, a.url), labels(a), "
            f"{a_map}, "
            "       coalesce(b.id, b.eventId, b.url), labels(b), "
            f"{b_map}, "
            "       type(r), coalesce(r.label, type(r)), coalesce(r.direction, '->')"
        )
        struct_rows = g.ro_query(
            _indexed_unwind_query(
                "a", "ids",
                ["MATCH (a)-[r]->(b) " + struct_filters],
                loop_var="fid",
            )
            + " UNION "
            + _indexed_unwind_query(
                "b", "ids",
                ["MATCH (b)<-[r]-(a) " + struct_filters],
                loop_var="fid",
            ),
            params={"ids": hop_frontier},
        ).result_set
        for sid, slbls, sprops, tid, tlbls, tprops, rtype, pred, direction in struct_rows:
            rec = _shape_arg_edge_record(
                sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                tprops=tprops, operator_id=None, edge_kind="direct",
                mechanism=rtype, predicate=pred, direction=direction,
                edge_class="structural", visibility=visibility,
            )
            if rec is None:
                continue
            raw_edge_records.append(rec)
            for nid in (sid, tid):
                if nid not in visited_hop:
                    visited_hop.add(nid)
                    next_frontier.append(nid)

        # #18042: the same rows faulted in from the durable record. Deduped
        # against what the hot read already carried, so the cache always wins
        # and a record row never re-prices a resident edge.
        if needs_record_graph:
            rec_op_rows, rec_dir_rows, rec_struct_rows = _record_argument_hop_rows(
                record, hop_frontier)
            existing = {
                (r["from_id"], r["to_id"], r["predicate"], r["operator_id"])
                for r in raw_edge_records
            }
            rec_shaped: list[dict[str, Any]] = []
            for sid, slbls, sprops, tid, tlbls, tprops, op_id, mech, pred, direction in rec_op_rows:
                rec = _shape_arg_edge_record(
                    sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                    tprops=tprops, operator_id=op_id, edge_kind="operator",
                    mechanism=mech, predicate=pred, direction=direction,
                    visibility=visibility,
                )
                if rec is not None:
                    rec_shaped.append(rec)
            for sid, slbls, sprops, tid, tlbls, tprops, mech, pred, raw_label, direction in rec_dir_rows:
                rec = _shape_arg_edge_record(
                    sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                    tprops=tprops, operator_id=None, edge_kind="direct",
                    mechanism=mech, predicate=pred, direction=direction,
                    label=_direct_edge_stored_label(raw_label, mech),
                    visibility=visibility,
                )
                if rec is not None:
                    rec_shaped.append(rec)
            for sid, slbls, sprops, tid, tlbls, tprops, rtype, pred, direction in rec_struct_rows:
                rec = _shape_arg_edge_record(
                    sid=sid, slbls=slbls, sprops=sprops, tid=tid, tlbls=tlbls,
                    tprops=tprops, operator_id=None, edge_kind="direct",
                    mechanism=rtype, predicate=pred, direction=direction,
                    edge_class="structural", visibility=visibility,
                )
                if rec is not None:
                    rec_shaped.append(rec)
            for rec in rec_shaped:
                key = (rec["from_id"], rec["to_id"], rec["predicate"], rec["operator_id"])
                if key in existing:
                    continue
                existing.add(key)
                rec["_from_record"] = True
                raw_edge_records.append(rec)
                record_endpoint_ids.add(rec["from_id"])
                record_endpoint_ids.add(rec["to_id"])
                record_used = True
                for nid in (rec["from_id"], rec["to_id"]):
                    if nid not in visited_hop:
                        visited_hop.add(nid)
                        next_frontier.append(nid)

        hop_frontier = next_frontier

    op_ids = [r["operator_id"] for r in raw_edge_records if r["operator_id"]]
    mit_by_op = _mitigations_for_operators(g, op_ids, visibility=visibility)
    if needs_record_graph and op_ids:
        # Under a PARTIAL cache an operator's resident mitigation list cannot
        # prove completeness either: ask the record for every operator and
        # union by mitigation id with the resident entries taking precedence.
        rec_mits = record.mitigations_for_operators(
            list(dict.fromkeys(op_ids)), visibility=visibility)
        if rec_mits:
            merged_mits = {oid: list(v) for oid, v in mit_by_op.items()}
            for oid, entries in rec_mits.items():
                current = merged_mits.setdefault(oid, [])
                resident_ids = {m.get("id") for m in current}
                extra = [m for m in entries if m.get("id") not in resident_ids]
                if extra:
                    current.extend(extra)
                    record_used = True
            mit_by_op = merged_mits

    # Preserve live resident node state (including derived EP confidence) for
    # endpoints of record-recovered edges that are still hot in FalkorDB — e.g.
    # when only the operator node was evicted (#18042 review P2).
    hot_nodes_by_id: dict[str, dict[str, Any]] = {}
    for rec in raw_edge_records:
        if rec.get("_from_record"):
            continue
        sid, tid = rec["from_id"], rec["to_id"]
        if sid not in hot_nodes_by_id:
            hot_nodes_by_id[sid] = _project_node(
                rec["from_props"], rec["from_labels"], registry=registry
            )
        if tid not in hot_nodes_by_id:
            hot_nodes_by_id[tid] = _project_node(
                rec["to_props"], rec["to_labels"], registry=registry
            )
    resident_endpoints: dict[str, dict[str, Any]] = {}
    if record_endpoint_ids:
        unresolved_rec_endpoints = sorted(record_endpoint_ids - set(hot_nodes_by_id))
        if unresolved_rec_endpoints:
            resident_endpoints = _ro_resolve_batch(
                g, unresolved_rec_endpoints, registry=registry, visibility=visibility,
            )

    excluded_arg_ids = set(visible_opt_ids) | {resolved_did}
    for rec in raw_edge_records:
        sid, tid = rec["from_id"], rec["to_id"]
        if rec.get("_from_record"):
            snode = (
                hot_nodes_by_id.get(sid)
                or resident_endpoints.get(sid)
                or _project_node(rec["from_props"], rec["from_labels"], registry=registry)
            )
            tnode = (
                hot_nodes_by_id.get(tid)
                or resident_endpoints.get(tid)
                or _project_node(rec["to_props"], rec["to_labels"], registry=registry)
            )
        else:
            snode = hot_nodes_by_id[sid]
            tnode = hot_nodes_by_id[tid]
        if snode["is_terminal"] or tnode["is_terminal"]:
            continue
        if sid not in excluded_arg_ids and sid not in arg_nodes_by_id:
            arg_nodes_by_id[sid] = snode
        if tid not in excluded_arg_ids and tid not in arg_nodes_by_id:
            arg_nodes_by_id[tid] = tnode
        ekey = (sid, tid, rec["predicate"], rec["operator_id"])
        if ekey in seen_edges:
            continue
        seen_edges.add(ekey)
        mits = mit_by_op.get(rec["operator_id"], []) if rec["operator_id"] else []
        edge_class = rec.get("edge_class") or "argument"
        # Structural links carry no argument evidence unless the edge itself
        # carries an argument mechanism (IMPL/NAND/coherence). The belief that
        # carries the signal is the FLOW source: a `<-` edge's confidence
        # travels from `to` to `from`, so its source belief is the target node's;
        # `->` (and the mutual default) keeps the `from` node's.
        fwd, bwd = direction_flows(rec["direction"])
        flow_src_belief = tnode["belief"] if (bwd and not fwd) else snode["belief"]
        if edge_class == "structural":
            # Structural/business links are ontology links, never support/refute
            # evidence — zero argument weight unless the edge is actually an
            # argument edge (classified above).
            sig_label, w_score = None, 0.0
        else:
            sig_label, w_score = _edge_signal_label(
                mechanism=rec["mechanism"],
                src_belief=flow_src_belief,
                mitigations=mits,
                predicate=rec["predicate"],
            )
        argument_weight = w_score if edge_class == "argument" else 0.0
        dec_edge = {
            "id": rec["operator_id"] or f"{sid}::{rec['predicate']}::{tid}",
            "from_id": sid,
            "to_id": tid,
            "predicate": rec["predicate"],
            "display_label": _edge_display_label(
                rec["predicate"], mechanism=rec["mechanism"], direction=rec["direction"], registry=registry
            ),
            "mechanism": rec["mechanism"],
            "direction": rec["direction"],
            "edge_kind": rec["edge_kind"],
            "edge_class": edge_class,
            "argument_weight": argument_weight,
            "operator_id": rec["operator_id"],
            "mitigations": mits,
            "signal_label": sig_label,
            "signal_weight": argument_weight,
        }
        if rec.get("label") is not None:
            dec_edge["label"] = rec["label"]
        edges.append(dec_edge)

    # Sources backing options, decision & claims (both outgoing extractedFrom/references and incoming Source->references)
    all_claim_ids = list(dict.fromkeys([resolved_did, *visible_opt_ids, *arg_nodes_by_id.keys()]))
    sources: list[dict[str, Any]] = []
    if all_claim_ids:
        source_map = _source_scalar_map("s")
        source_bodies = [
            (
                "MATCH (n)-[:references|extractedFrom]->(s:Source) "
                "RETURN coalesce(s.id, s.url) AS sid, "
                f"{source_map} AS sprops, "
                "       coalesce(n.id, n.eventId, n.url) AS fid"
            ),
            (
                "MATCH (s:Source)-[:references]->(n) "
                "RETURN coalesce(s.id, s.url) AS sid, "
                f"{source_map} AS sprops, "
                "       coalesce(n.id, n.eventId, n.url) AS fid"
            ),
        ]
        s_rows = g.ro_query(
            _indexed_unwind_query(
                "n", "ids", source_bodies, loop_var="fid",
            ),
            params={"ids": all_claim_ids},
        ).result_set
        src_by_id: dict[str, dict[str, Any]] = {}
        _merge_source_rows(s_rows, src_by_id, visibility=visibility)
        if needs_record_graph:
            rec_source_rows = record.source_rows(all_claim_ids)
            if rec_source_rows and _merge_source_rows(
                    rec_source_rows, src_by_id, visibility=visibility):
                record_used = True
        sources = list(src_by_id.values())

    # Affected goals use the same shared definition as grounding and search.
    affected_goals: list[dict[str, Any]] = []
    seen_goals: set[str] = set()
    linked_goal_ids = sorted(
        decision_linked_goal_ids(
            g, [resolved_did], registry=registry, visibility=visibility
        ).get(str(resolved_did), set())
    )
    if needs_record_graph:
        rec_goal_ids = record.goal_link_ids(
            resolved_did,
            visible_opt_ids,
            goal_kinds=sorted(goal_kinds),
            visibility=visibility,
        )
        if rec_goal_ids:
            merged_goal_ids = sorted(set(linked_goal_ids) | rec_goal_ids)
            if merged_goal_ids != linked_goal_ids:
                record_used = True
                linked_goal_ids = merged_goal_ids
    resolved_goals = _ro_resolve_batch(
        g, linked_goal_ids, registry=registry, visibility=visibility
    )
    if needs_record_graph and linked_goal_ids:
        missing_goal_ids = [gid for gid in linked_goal_ids if gid not in resolved_goals]
        if missing_goal_ids:
            rec_goals = record.resolve_nodes(
                missing_goal_ids, registry=registry, visibility=visibility)
            if rec_goals:
                resolved_goals = {**rec_goals, **resolved_goals}
                record_used = True
    for gid in linked_goal_ids:
        gnode = resolved_goals.get(gid)
        if not gnode or gnode.get("is_terminal") or gid in seen_goals:
            continue
        seen_goals.add(gid)
        affected_goals.append(gnode)
    for gnode in affected_goals:
        gid = gnode.get("id")
        if gid and gid not in excluded_arg_ids and gid not in arg_nodes_by_id:
            arg_nodes_by_id[gid] = gnode

    # Per-node source citations, keyed by the already-fetched sources map.
    sources_by_entity: dict[str, list[dict[str, Any]]] = {}
    for _src in sources:
        _src_view = {k: v for k, v in _src.items() if k != "for_entity_ids"}
        for _fid in _src.get("for_entity_ids") or []:
            sources_by_entity.setdefault(_fid, []).append(_src_view)

    def _node_mechanism(nid: str) -> str | None:
        mechs = {
            e.get("mechanism")
            for e in edges
            if e.get("edge_class") == "argument"
            and nid in (e.get("from_id"), e.get("to_id"))
        }
        for candidate in ("NAND", "coherence", "IMPL"):
            if candidate in mechs:
                return candidate
        return None

    def _enrich_node(node: Mapping[str, Any], role: str) -> dict[str, Any]:
        enriched = dict(node)
        nid = str(enriched.get("id") or "")
        enriched["role"] = role
        enriched["kind_label"] = enriched.get("kind_label") or "Item"
        enriched["mechanism"] = _node_mechanism(nid) if role in ("claim", "criterion", "goal", "option") else None
        enriched["sources"] = list(sources_by_entity.get(nid, []))
        return enriched

    options: list[dict[str, Any]] = []
    for row in ranked_rows:
        oid = row["option_id"]
        if oid not in opt_meta:
            continue
        meta = opt_meta[oid]
        conf = row.get("confidence")
        basis_node = (row.get("basis") or {}).get("node") if isinstance(row.get("basis"), Mapping) else None
        if (
            ranking_unavailable
            or conf is None
            or basis_node in ("scenario-committed", "not-computed")
        ):
            ep_st = meta["ep_state"]
            conf_val = meta["belief"]
            b_label = meta["belief_label"]
        else:
            ep_st = "measured"
            conf_val = round(float(conf), 4)
            b_label = f"{round(float(conf_val) * 100)}% scenario confidence"
        opt_node = _enrich_node({
            **meta,
            "option_id": oid,
            "rank": row.get("rank"),
            "participation_role": row.get("role"),
            "confidence": conf_val,
            "ep_state": ep_st,
            "belief_label": b_label,
            "basis": row.get("basis"),
            "signal_label": _weighted_option_signal(oid, edges),
        }, "option")
        # #16673 review P2: ``options[].role`` has always been the PARTICIPATION
        # role (considered/selected/rejected) — keep it for backward
        # compatibility; the display role ("option") lives in ``node_role``.
        opt_node["role"] = row.get("role")
        opt_node["node_role"] = "option"
        options.append(opt_node)

    nodes_out = [
        _enrich_node(node, _decision_node_role(node, goal_kinds))
        for node in arg_nodes_by_id.values()
    ]
    affected_goals_out = [_enrich_node(goal, "goal") for goal in affected_goals]

    visible_selected = [oid for oid in roles_res["selected"] if _admit_node(visibility, oid)]
    graph_out = {
        "decision": _enrich_node({
            **dec_node,
            "decision_id": resolved_did,
            "is_finished": is_decision_finished(d_props.get("endedAt")),
            "is_concluded": is_decision_concluded(d_props.get("endedAt"), len(visible_selected)),
            "selected": visible_selected,
        }, "decision"),
        "options": options,
        "nodes": nodes_out,
        "edges": edges,
        "sources": sources,
        "affected_goals": affected_goals_out,
        "ranking_unavailable": ranking_unavailable,
        "ranking_error": ranking_error,
    }
    if record_used:
        # #18042 + #13103: the answer was completed from the durable record —
        # the recorded residency verdict plus the #13103 wire pair, rather than
        # flipping `projection_status` (which stays an honest reading of the
        # CACHE, #16988), and one counted fault-in for the #13103 metric.
        from .record_serve import FALLBACK_NOT_RESIDENT, note_fallback
        from .residency import RESIDENCY_FAULTED_IN, RESIDENCY_FIELD

        graph_out[RESIDENCY_FIELD] = RESIDENCY_FAULTED_IN
        graph_out["servedFrom"] = "record"
        graph_out["fallbackReason"] = FALLBACK_NOT_RESIDENT
        note_fallback(FALLBACK_NOT_RESIDENT)
    return graph_out


def entity_history_and_sources(
    sdk: Any,
    entity_id: str,
    *,
    limit: int = 25,
    visibility: ReadVisibilityPolicy | None = None,
    layer: str | None = None,
) -> dict[str, Any]:
    """Return Sources, ``CORRECTS`` revision chain, readings & confidence history."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    cap = max(1, min(int(limit or 25), 100))

    target_labels = (
        (layer,)
        if isinstance(layer, str) and layer in _INDEXED_ENTITY_LAYER_LABELS
        else _INDEXED_ENTITY_LAYER_LABELS
    )
    resolved = _ro_resolve_entity_with_gid(
        g, entity_id, registry=registry, labels=target_labels
    )
    if resolved is None:
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
    labels_list, raw_props, entity_gid = resolved
    eid = _entity_id_of(raw_props) or entity_id
    entity_pin = _pin_for_node(labels_list, raw_props, entity_gid)
    resolved_anchor, _, entity_lookup = _unpack_pin(entity_pin)
    entity_anchor = _anchor_for_node(labels_list, raw_props)
    if not _admit_node(visibility, eid):
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")

    entity = _project_node(raw_props, labels_list, registry=registry)

    # 1. Provenance sources
    entity_src_map = _source_scalar_map("s")
    src_rows = _query_indexed_anchor(
        g, "n", "eid", eid,
        [
            (
                "MATCH (n)-[:references|extractedFrom]->(s:Source) "
                "WHERE (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
                f"RETURN DISTINCT coalesce(s.id, s.url) AS sid, {entity_src_map} AS sprops"
            ),
            (
                "MATCH (s:Source)-[:references]->(n) "
                "WHERE (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
                f"RETURN DISTINCT coalesce(s.id, s.url) AS sid, {entity_src_map} AS sprops"
            ),
        ],
        resolved=resolved_anchor,
        node_gid=entity_gid,
        lookup_value=entity_lookup,
    )
    sources: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    for sid, sp in src_rows:
        if not sid or sid in seen_sources or not _admit_node(visibility, sid):
            continue
        seen_sources.add(sid)
        sources.append({
            "id": sid,
            "title": (
                (sp or {}).get("title")
                or (sp or {}).get("name")
                or (sp or {}).get("url")
                or sid
            ),
            "url": (sp or {}).get("url"),
            "credibility_tier": (sp or {}).get("credibilityTier"),
            "source_type": (
                (sp or {}).get("sourceType")
                or (sp or {}).get("sourceKind")
                or (sp or {}).get("documentKind")
            ),
        })
        if len(sources) >= cap:
            break

    # 2. Revision history along CORRECTS using ro_query + validity.window_read_fields
    revisions: list[dict[str, Any]] = []
    if "Point" in labels_list:
        cur: str | None = eid
        cur_gid: int | None = entity_gid
        cur_prop = _identity_prop_of(raw_props) or "id"
        cur_anchor = resolved_anchor or ("Point", cur_prop)
        cur_lookup = entity_lookup or cur
        seen_gids: set[int] = set()
        for _ in range(min(cap, 32)):
            if cur_gid is None or cur_gid in seen_gids or not cur or not _admit_node(visibility, cur):
                break
            seen_gids.add(cur_gid)
            _alabel, _aprop = cur_anchor
            p_rows = g.ro_query(
                f"MATCH (p:{_alabel} {{{_aprop}: $id}}) WHERE id(p) = $gid AND p:Point "
                "AND coalesce(p.is_operator, false) = false AND p.op_type IS NULL "
                "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag AND NOT p:GraphEvent "
                "RETURN labels(p), properties(p) LIMIT 1",
                params={"id": cur_lookup, "gid": cur_gid},
            ).result_set
            if not p_rows:
                break
            plbls, pprops_raw = p_rows[0]
            pprops = dict(pprops_raw or {})
            cur_id = _entity_id_of(pprops) or cur
            proj_rev = _project_node(pprops, list(plbls or ["Point"]), registry=registry)
            vf = pprops.get("validFrom")
            vt = pprops.get("validTo")
            win = window_read_fields(
                vf,
                vt,
                pprops.get("validFromPrecision"),
                pprops.get("validToPrecision"),
            )
            revisions.append({
                "id": cur_id,
                "title": proj_rev["title"],
                "status": proj_rev["status"],
                "terminal": proj_rev["is_terminal"],
                "valid_from": vf,
                "valid_to": vt,
                "created_at": proj_rev["created_at"],
                "updated_at": proj_rev["updated_at"],
                **win,
            })
            older_rows = g.ro_query(
                f"MATCH (p:{_alabel} {{{_aprop}: $id}}) WHERE id(p) = $gid "
                "WITH p MATCH (p)-[:CORRECTS]->(old:Point) "
                "WHERE coalesce(old.is_operator, false) = false AND old.op_type IS NULL "
                "AND NOT old:Concept AND NOT old:ConceptScheme AND NOT old:Tag AND NOT old:GraphEvent "
                "RETURN old.id, old.eventId, old.url, id(old), labels(old) "
                "ORDER BY old.createdAt DESC, id(old) ASC LIMIT 1",
                params={"id": cur_lookup, "gid": cur_gid},
            ).result_set
            next_cur = (
                next(
                    (str(v) for v in older_rows[0][:3] if isinstance(v, str) and v),
                    None,
                )
                if older_rows
                else None
            )
            if next_cur and older_rows[0][3] is not None:
                old_props_min = {
                    "id": older_rows[0][0],
                    "eventId": older_rows[0][1],
                    "url": older_rows[0][2],
                }
                old_pin = _pin_for_node(
                    list(older_rows[0][4] or ["Point"]), old_props_min, int(older_rows[0][3])
                )
                if old_pin is None:
                    break
                cur = next_cur
                cur_gid = int(older_rows[0][3])
                cur_anchor, _, cur_lookup = old_pin
            else:
                break
    elif "Object" in labels_list or "Subject" in labels_list:
        # #16672 (Wave 2C.2): surface Object/Subject supersededBy revision lineage
        fam = "Object" if "Object" in labels_list else "Subject"
        cur_ent: str | None = eid
        cur_gid = entity_gid
        cur_prop = _identity_prop_of(raw_props) or "id"
        cur_anchor = resolved_anchor or (fam, cur_prop)
        cur_lookup = entity_lookup or cur_ent
        seen_gids = set()
        for _ in range(min(cap, 32)):
            if cur_gid is None or cur_gid in seen_gids or not cur_ent or not _admit_node(visibility, cur_ent):
                break
            seen_gids.add(cur_gid)
            _alabel, _aprop = cur_anchor
            erows = g.ro_query(
                f"MATCH (n:{_alabel} {{{_aprop}: $id}}) WHERE id(n) = $gid AND n:{fam} "
                "AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                "RETURN labels(n), properties(n) LIMIT 1",
                params={"id": cur_lookup, "gid": cur_gid},
            ).result_set
            if not erows:
                break
            elbls, eprops_raw = erows[0]
            eprops = dict(eprops_raw or {})
            cur_id = _entity_id_of(eprops) or cur_ent
            proj_ent = _project_node(eprops, list(elbls or [fam]), registry=registry)
            revisions.append({
                "id": cur_id,
                "title": proj_ent["title"],
                "status": proj_ent["status"],
                "terminal": proj_ent["is_terminal"],
                "superseded_by": eprops.get("supersededBy"),
                "superseded_at": eprops.get("supersededAt"),
                "created_at": proj_ent["created_at"],
                "updated_at": proj_ent["updated_at"],
            })
            # Follow predecessor whose supersededBy names this node
            my_name = eprops.get("name")
            if not my_name:
                break
            prev_rows = g.ro_query(
                f"MATCH (prev:{fam}) WHERE prev.supersededBy = $name AND id(prev) <> $gid "
                "AND coalesce(prev.is_operator, false) = false AND prev.op_type IS NULL "
                "AND NOT prev:Concept AND NOT prev:ConceptScheme AND NOT prev:Tag AND NOT prev:GraphEvent "
                "RETURN prev.id, prev.eventId, prev.url, id(prev), labels(prev) "
                "ORDER BY prev.supersededAt DESC, id(prev) ASC LIMIT 1",
                params={"name": my_name, "gid": cur_gid},
            ).result_set
            next_ent = (
                next(
                    (str(v) for v in prev_rows[0][:3] if isinstance(v, str) and v),
                    None,
                )
                if prev_rows
                else None
            )
            if next_ent and prev_rows[0][3] is not None:
                prev_props_min = {
                    "id": prev_rows[0][0],
                    "eventId": prev_rows[0][1],
                    "url": prev_rows[0][2],
                }
                prev_pin = _pin_for_node(
                    list(prev_rows[0][4] or [fam]), prev_props_min, int(prev_rows[0][3])
                )
                if prev_pin is None:
                    break
                cur_ent = next_ent
                cur_gid = int(prev_rows[0][3])
                cur_anchor, _, cur_lookup = prev_pin
            else:
                break

    # 3. Indicator readings when entity is an indicator (or has linked indicators)
    readings: list[dict[str, Any]] = []
    readings_unavailable = False
    boundary_unreadable = False
    ind_kinds = (
        set(registry.read_filter_kinds("indicator"))
        if registry is not None
        else {"indicator", "core:indicator", "dev:doraMetric"}
    )
    if entity["kind"] in ind_kinds or f"core:{entity['kind']}" in ind_kinds:
        ind_layer_hint = (
            entity["layer"]
            if entity.get("layer") in _INDEXED_ENTITY_LAYER_LABELS
            else None
        )
        if definition_boundary is _CANONICAL_DEFINITION_BOUNDARY:
            boundary = definition_boundary(
                sdk,
                eid,
                indicator_label=ind_layer_hint,
                indicator_anchor=entity_anchor,
                indicator_gid=entity_gid,
            )
        else:
            boundary = definition_boundary(sdk, eid)
        if boundary is BOUNDARY_UNREADABLE:
            boundary_unreadable = True
            readings_unavailable = True
        else:
            try:
                raw_r = latest_readings(
                    sdk, eid, limit=cap, since=boundary,
                    admit_node=_visibility_admitter_reader(visibility),
                    indicator_label=ind_layer_hint,
                    indicator_anchor=entity_anchor,
                    indicator_gid=entity_gid,
                )
                readings = [
                    {
                        "reading_id": r.reading_id,
                        "value": r.value,
                        "raw_value": r.raw_value,
                        "unit": r.unit,
                        "started_at": r.started_at,
                    }
                    for r in raw_r
                    if r.reading_id and _admit_node(visibility, r.reading_id)
                ]
            except Exception as exc:
                logger.warning("Failed readings history lookup: %s", type(exc).__name__)
                readings_unavailable = True

    # 4. Confidence history — read durable record when available, else honest notice
    confidence_history: list[dict[str, Any]] = []
    confidence_history_unavailable = False
    confidence_history_note: str | None = None
    try:
        from . import event_record

        if event_record.reads_from_record():
            tenant = event_record.resolve_tenant_for_proj(proj)
            if tenant is not None:
                org_id, gid = tenant
                event_record.require_record_coverage(proj, tenant=tenant)
                conn = event_record.open_record_for_read()
                try:
                    scan_bound = max(cap * 20, cap)
                    rows, total = event_record.record_recent_events(
                        conn, org_id=org_id, graph_id=gid, limit=scan_bound
                    )
                    for row in rows:
                        if row.get("type") != "ConfidenceChanged":
                            continue
                        payload = row.get("payload")
                        if isinstance(payload, Mapping) and payload.get("id") == eid:
                            confidence_history.append(row)
                            if len(confidence_history) >= cap:
                                break
                    if len(confidence_history) < cap and total > len(rows):
                        confidence_history_unavailable = True
                        confidence_history_note = (
                            "Showing only the newest confidence changes within the bounded "
                            "record scan; older history may exist."
                        )
                finally:
                    conn.close()
            else:
                confidence_history_unavailable = True
        else:
            get_log = getattr(sdk, "_get_event_log", None)
            log = get_log() if callable(get_log) else None
            if log is None:
                confidence_history_unavailable = True
            else:
                import json
                from collections import deque

                recent: deque[dict[str, Any]] = deque(maxlen=cap)
                try:
                    for raw in log.mention_lines(str(eid).encode("utf-8")):
                        try:
                            rec = json.loads(raw.decode("utf-8", errors="replace"))
                        except Exception:
                            continue
                        if not isinstance(rec, Mapping):
                            continue
                        if rec.get("type") != "ConfidenceChanged" or rec.get("id") != eid:
                            continue
                        payload = {k: v for k, v in rec.items() if k != "type"}
                        recent.append({
                            "type": "ConfidenceChanged",
                            "event_id": rec.get("event_id"),
                            "ts": rec.get("ts"),
                            "payload": payload,
                        })
                    confidence_history.extend(reversed(recent))
                except FileNotFoundError:
                    confidence_history_unavailable = True
    except Exception:
        confidence_history_unavailable = True

    if confidence_history_unavailable and not confidence_history:
        confidence_history_note = (
            "Detailed belief transition log is only retained when the durable record store is armed; "
            "showing current belief state and revision windows."
        )

    from .probabilistic_supersession import read_visible_supersession_state

    supersession_state = read_visible_supersession_state(
        proj, raw_props, visibility=visibility
    )
    if supersession_state and supersession_state.get("new_id"):
        cand_resolved = _ro_resolve_entity(g, str(supersession_state["new_id"]))
        if cand_resolved is not None:
            _cand_lbls, cand_props = cand_resolved
            supersession_state = {
                **supersession_state,
                "new_title": str(
                    cand_props.get("name")
                    or cand_props.get("title")
                    or cand_props.get("content")
                    or supersession_state["new_id"]
                ),
            }

    grounding_payload = _format_grounding_payload(
        proj, eid, visibility=visibility, supersession=supersession_state
    )
    entity = {**entity, "grounding": grounding_payload}

    # #17488: merge provenance receipts for the reversible-Unmerge surface.
    from .entity_resolver import _decode_merge_history, _decode_merge_receipt
    from .memory_consolidation import _is_id_admitted

    def _merge_receipt_visible(rec: Mapping[str, Any] | None) -> bool:
        """Fail closed unless both endpoints (and edge peers) are caller-visible."""
        if not isinstance(rec, Mapping):
            return False
        if not (_is_id_admitted(str(rec.get("survivor_id") or ""),
                                visibility=visibility)
                and _is_id_admitted(str(rec.get("merged_id") or ""),
                                    visibility=visibility)):
            return False
        for edge in rec.get("repointed_edges") or ():
            if not isinstance(edge, Mapping):
                continue
            peer_id = str(edge.get("peer_id") or "")
            if not peer_id:
                return False
            if _is_id_admitted(peer_id, visibility=visibility):
                continue
            prop = str(edge.get("peer_id_prop") or "")
            label = str(edge.get("peer_label") or "")
            if prop == "id" or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", prop
            ) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", label):
                return False
            rows = proj.g.ro_query(
                f"MATCH (n:{label} {{{prop}: $v}}) "
                "RETURN coalesce(n.id, n.eventId, n.url) LIMIT 1",
                params={"v": peer_id},
            ).result_set
            if not (rows and rows[0] and
                    _is_id_admitted(str(rows[0][0] or ""), visibility=visibility)):
                return False
        for dep_id in rec.get("repointed_dependents") or ():
            if not _is_id_admitted(str(dep_id or ""), visibility=visibility):
                return False
        for gid in rec.get("prior_survivor_never_merge") or ():
            if not _is_id_admitted(str(gid or ""), visibility=visibility):
                return False
        for gid in rec.get("propagated_guard_ids") or ():
            if not _is_id_admitted(str(gid or ""), visibility=visibility):
                return False
        for entry in rec.get("guard_partner_prior") or ():
            if not isinstance(entry, Mapping):
                return False
            gid = str(entry.get("id") or "")
            if not gid or not _is_id_admitted(gid, visibility=visibility):
                return False
            for prev in entry.get("prior_never_merge_with") or ():
                if not _is_id_admitted(str(prev or ""), visibility=visibility):
                    return False
        return True

    merge_receipts: list[dict[str, Any]] = []
    decoded_current = _decode_merge_receipt(raw_props.get("merge_receipt"))
    current_receipt = (
        {**decoded_current, "role": "merged"}
        if decoded_current is not None and _merge_receipt_visible(decoded_current)
        else None
    )
    if current_receipt is not None:
        merge_receipts.append(current_receipt)
    for _rec in _decode_merge_history(raw_props.get("merge_history")):
        if decoded_current and _rec.get("merge_id") == decoded_current.get("merge_id"):
            continue
        if not _merge_receipt_visible(_rec):
            continue
        merge_receipts.append({**_rec, "role": "survivor"})
    can_unmerge = any(
        isinstance(r, Mapping)
        and not r.get("reversed")
        and r.get("merge_id")
        and r.get("merged_id")
        and r.get("survivor_id")
        for r in merge_receipts
    )
    merge_info = {
        "receipts": merge_receipts,
        "current_receipt": current_receipt,
        "can_unmerge": bool(can_unmerge),
    }
    entity["merge"] = merge_info

    return {
        "entity": entity,
        "grounding": grounding_payload,
        "sources": sources,
        "revisions": revisions,
        "readings": readings,
        "readings_unavailable": readings_unavailable,
        "boundary_unreadable": boundary_unreadable,
        "confidence_history": confidence_history,
        "confidence_history_unavailable": confidence_history_unavailable,
        "confidence_history_note": confidence_history_note,
        "supersession": supersession_state,
        "merge": merge_info,
    }


# ── Pack-Agnostic Business Model & Entity Neighborhood Projections ───────────

_NOISE_EVENT_KINDS = frozenset({
    "measurement", "extraction", "pointAdded", "turn",
    "occurrence", "documentCreated", "AgentSession", "sessionCaptured",
})
_NON_MODEL_EDGE_TYPES = frozenset({
    "references", "extractedFrom", "aboutReading", "mitigated_by", "CORRECTS",
})
_ROLE_PRIORITY: dict[str, int] = {
    "containment": 0,
    "flow": 1,
    "gate": 2,
    "feedback": 3,
    "epistemic": 4,
    "related": 5,
    "stewardship": 6,
}


def _concept_caches_for_proj(proj: Any, registry: Any = None) -> tuple[Any, ...]:
    """Return ordered ConceptCaches: graph snapshot (custom/live) then pack registry."""
    found: list[Any] = []
    if proj is not None:
        try:
            snap = ConceptCache.snapshot_for_projection(proj)
            if snap is not None and getattr(snap, "_concepts", None):
                found.append(snap)
        except Exception:
            pass
    reg = registry if registry is not None else _safe_registry()
    reg_cache = getattr(reg, "concept_cache", None) if reg is not None else None
    if reg_cache is not None and all(c is not reg_cache for c in found):
        found.append(reg_cache)
    return tuple(found)


def _concept_caches_for_known_empty_graph(registry: Any = None) -> tuple[Any, ...]:
    reg = registry if registry is not None else _safe_registry()
    reg_cache = getattr(reg, "concept_cache", None) if reg is not None else None
    return (reg_cache,) if reg_cache is not None else ()


def _lookup_concept_record(
    raw_kind: str | None,
    layer: str,
    caches: tuple[Any, ...],
) -> tuple[Any, Any] | tuple[None, None]:
    if not raw_kind:
        return None, None
    cleaned = str(raw_kind).strip()
    if not cleaned:
        return None, None
    scheme_slug = _LAYER_TO_SCHEME.get(layer)
    scheme_id = SCHEME_IDS.get(scheme_slug) if scheme_slug else None
    for cache in caches:
        cid = resolve_kind_concept_id(
            cleaned,
            entity_label=layer,
            concept_cache=cache,
            fallback_to_other=False,
        )
        rec = cache.get_concept(cid) if cid else None
        if rec is None:
            probes = (cleaned, f"core:{cleaned}") if ":" not in cleaned else (cleaned,)
            for probe in probes:
                hits = cache.resolve_by_label(
                    probe, scheme_id=scheme_id, include_deprecated=True
                )
                if not hits:
                    hits = cache.resolve_by_label(probe, include_deprecated=True)
                if hits:
                    rec = hits[0]
                    break
        if rec is not None:
            rec = cache.follow_superseded(rec.id) or rec
            return cache, rec
    return None, None


def _classify_kind_family(
    *,
    canonical_slug: str,
    layer: str,
    scheme_slug: str,
    ancestors: Sequence[str],
    behavior: Mapping[str, Any],
) -> str:
    anc_and_self = {canonical_slug, *ancestors}
    bare_lower = (
        canonical_slug.split(":", 1)[-1].replace("_", "").replace("-", "").lower()
    )
    if (
        layer == "Subject"
        or scheme_slug == CORE_SUBJECT_TYPES_SCHEME
        or "core:Subject" in anc_and_self
        or bare_lower in _ACTOR_BARE_KINDS
    ):
        return "actor"
    if (
        "core:Problem" in anc_and_self
        or behavior.get("storeAs") == "problem"
        or bare_lower in _PROBLEM_BARE_KINDS
    ):
        return "problem"
    if (
        "core:Project" in anc_and_self
        or "core:WorkItem" in anc_and_self
        or bare_lower in _EXECUTION_BARE_KINDS
    ):
        return "execution"
    if bool(anc_and_self & _GOVERNANCE_CANONICAL_SLUGS) or bool(behavior.get("values")):
        return "governance"
    return "offering"


def _resolve_kind_metadata(
    raw_kind: str | None,
    layer: str,
    *,
    caches: tuple[Any, ...],
    registry: Any = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cache_key = (str(raw_kind or ""), str(layer or "Object"))
    if meta_cache is not None and cache_key in meta_cache:
        return meta_cache[cache_key]

    cache, rec = _lookup_concept_record(raw_kind, layer, caches)
    if rec is not None and cache is not None:
        canonical_slug = rec.slug
        pref_label = rec.pref_label
        scheme_obj = cache.get_scheme(rec.scheme_id)
        scheme_slug = rec.scheme_slug or (scheme_obj.slug if scheme_obj else "")
        eq_ids = cache._exact_match_closure([rec.id])
        exact_matches = tuple(
            sorted(
                peer.slug
                for pid in eq_ids
                if pid != rec.id and (peer := cache.get_concept(pid)) is not None
            )
        )
        anc_slugs: list[str] = []
        visited = set(eq_ids)
        queue = list(eq_ids)
        while queue:
            cur_id = queue.pop(0)
            for pid in cache.broader_parents(cur_id):
                if pid not in visited:
                    visited.add(pid)
                    p_rec = cache.get_concept(pid)
                    if p_rec is not None:
                        anc_slugs.append(p_rec.slug)
                        queue.append(pid)
        try:
            eff_behavior = cache.effective_behavior(rec.id)
        except Exception:
            eff_behavior = dict(rec.behavior or {})
        pack_ns = (
            rec.pack_id
            or (canonical_slug.split(":", 1)[0] if ":" in canonical_slug else None)
        )
    else:
        cleaned = str(raw_kind or "").strip()
        canonical_slug = cleaned or layer
        if registry is not None and cleaned:
            pref_label = _kind_display_label(cleaned, [layer], registry=registry)
        else:
            pref_label = _camel_to_title(canonical_slug) if cleaned else layer
        scheme_slug = _LAYER_TO_SCHEME.get(layer, "")
        anc_slugs = []
        exact_matches = ()
        eff_behavior = {}
        pack_ns = canonical_slug.split(":", 1)[0] if ":" in canonical_slug else None

    family = _classify_kind_family(
        canonical_slug=canonical_slug,
        layer=layer,
        scheme_slug=scheme_slug,
        ancestors=anc_slugs,
        behavior=eff_behavior,
    )
    raw_alt = eff_behavior.get("altitude")
    altitude = str(raw_alt) if isinstance(raw_alt, str) and raw_alt in VALID_ALTITUDES else None
    info: dict[str, Any] = {
        "canonical_slug": canonical_slug,
        "pref_label": pref_label,
        "scheme_slug": scheme_slug,
        "ancestors": tuple(anc_slugs),
        "exact_matches": exact_matches,
        "family": family,
        "altitude": altitude,
        "behavior": eff_behavior,
        "pack": pack_ns,
        "layer": layer,
    }
    if meta_cache is not None:
        meta_cache[cache_key] = info
    return info


def resolve_kind_altitude(
    raw_kind: str | None,
    layer: str = "Object",
    *,
    proj: Any = None,
    registry: Any = None,
    caches: tuple[Any, ...] | None = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> str | None:
    """Resolve effective SKOS ``Concept.behavior.altitude`` for a kind (#10061 / #16667).

    Returns ``'spine'`` | ``'execution'`` | ``'ops'`` | ``None`` by walking the
    live graph snapshot (for custom runtime kinds) then the pack registry's
    compiled SKOS ``ConceptCache`` along ``BROADER`` inheritance.
    """
    resolved_caches = (
        caches if caches is not None else _concept_caches_for_proj(proj, registry=registry)
    )
    meta = _resolve_kind_metadata(
        raw_kind,
        layer,
        caches=resolved_caches,
        registry=registry,
        meta_cache=meta_cache,
    )
    return meta.get("altitude")


def _entity_altitude(
    entity: Mapping[str, Any],
    *,
    caches: tuple[Any, ...],
    registry: Any = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> str | None:
    preset = entity.get("altitude")
    if isinstance(preset, str) and preset in VALID_ALTITUDES:
        return preset
    layer = str(entity.get("layer") or "Object")
    raw_kind = (
        entity.get("canonical_kind")
        or entity.get("kind")
        or entity.get("objectKind")
        or entity.get("subjectKind")
        or entity.get("eventKind")
        or entity.get("documentKind")
    )
    meta = _resolve_kind_metadata(
        str(raw_kind) if raw_kind is not None else None,
        layer,
        caches=caches,
        registry=registry,
        meta_cache=meta_cache,
    )
    return meta.get("altitude")


def filter_entities_by_altitude(
    entities: Sequence[Mapping[str, Any]],
    altitudes: Sequence[str] | str | None,
    *,
    proj: Any = None,
    registry: Any = None,
    include_unclassified: bool = False,
) -> list[dict[str, Any]]:
    """Filter projected entities by SKOS ``Concept.behavior.altitude`` (#10061 / #16667).

    - ``altitudes=None`` returns all entities annotated with resolved ``altitude``.
    - Accepts a single tier string (e.g. ``'spine'``) or an iterable of tiers
      (e.g. ``('spine', 'execution')``); raises ``ValueError`` on unknown tier names.
    """
    if altitudes is None:
        allowed: set[str] | None = None
    elif isinstance(altitudes, str):
        if altitudes not in VALID_ALTITUDES:
            raise ValueError(
                f"invalid altitude {altitudes!r}; expected one of {', '.join(ALTITUDE_ORDER)}"
            )
        allowed = {altitudes}
    else:
        allowed = set()
        for a in altitudes:
            if not isinstance(a, str) or a not in VALID_ALTITUDES:
                raise ValueError(
                    f"invalid altitude {a!r}; expected one of {', '.join(ALTITUDE_ORDER)}"
                )
            allowed.add(a)

    caches = _concept_caches_for_proj(proj, registry=registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for entity in entities:
        alt = _entity_altitude(
            entity, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if allowed is not None:
            if alt is None:
                if not include_unclassified:
                    continue
            elif alt not in allowed:
                continue
        row = dict(entity)
        row["altitude"] = alt
        out.append(row)
    return out


def stratify_by_altitude(
    entities: Sequence[Mapping[str, Any]],
    *,
    proj: Any = None,
    registry: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """Partition projected entities into ``spine`` / ``execution`` / ``ops`` / ``unclassified``."""
    buckets: dict[str, list[dict[str, Any]]] = {tier: [] for tier in ALTITUDE_ORDER}
    buckets["unclassified"] = []
    for row in filter_entities_by_altitude(
        entities, None, proj=proj, registry=registry, include_unclassified=True
    ):
        alt = row.get("altitude")
        buckets[alt if alt in VALID_ALTITUDES else "unclassified"].append(row)
    return buckets


def _search_group_for_node(
    node: Mapping[str, Any],
    raw_props: Mapping[str, Any],
    meta: Mapping[str, Any],
    goal_kinds: set[str],
) -> str:
    raw_k = node.get("kind") or ""
    c_slug = meta.get("canonical_slug") or ""
    if raw_k in goal_kinds or f"core:{raw_k}" in goal_kinds or c_slug == "core:goal":
        return "goal"
    if node.get("layer") == "Event" and names_a_decision(raw_props.get("eventKind")):
        return "decision"
    if meta.get("family") == "actor" or node.get("layer") == "Subject":
        return "subject"
    if node.get("layer") == "Object":
        return "object"
    if node.get("layer") == "Point":
        return "claim"
    return "event"


def _extract_pipeline_stage(
    raw_props: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> dict[str, Any] | None:
    pipeline = meta.get("behavior", {}).get("pipeline")
    explicit_stage = (
        raw_props.get("pipelineStageId")
        or raw_props.get("stage")
        or raw_props.get("pipelineStage")
        or raw_props.get("pipelineSlot")
    )
    if isinstance(pipeline, Mapping):
        stages = [st for st in (pipeline.get("stages") or ()) if isinstance(st, Mapping)]
        # Resolve the stored stage first (id beats slot when stages share a slot); a
        # free-form `status` (e.g. 'live') is not a stage, so it never shadows
        # `defaultStage`.
        candidates = (
            explicit_stage,
            raw_props.get("status"),
            pipeline.get("defaultStage"),
        )
        for cand in candidates:
            needle = str(cand or "").strip().lower()
            if not needle:
                continue
            for key in ("id", "slot"):
                for st in stages:
                    sid = str(st.get("id") or "").strip()
                    slot = str(st.get("slot") or "").strip()
                    if (sid if key == "id" else slot).lower() == needle:
                        return {
                            "id": sid,
                            "label": str(st.get("label") or _camel_to_title(sid)),
                            "slot": slot or None,
                            "outcome": st.get("outcome"),
                        }
    slot_prop = raw_props.get("pipelineSlot")
    stage_prop = (
        raw_props.get("pipelineStageId")
        or raw_props.get("stage")
        or raw_props.get("pipelineStage")
    )
    if stage_prop or slot_prop:
        sid = str(stage_prop or slot_prop)
        return {
            "id": sid,
            "label": _camel_to_title(sid),
            "slot": str(slot_prop) if slot_prop else None,
            "outcome": None,
        }
    return None


def _extract_structured_values(
    raw_props: Mapping[str, Any],
    meta: Mapping[str, Any],
) -> dict[str, Any]:
    val_spec = meta.get("behavior", {}).get("values")
    field_names: list[str] = []
    if isinstance(val_spec, Mapping):
        field_names = [str(k) for k in val_spec if isinstance(k, str) and k]
    elif isinstance(val_spec, (list, tuple)):
        # Pack manifests declare `values:` as a list of field declarations
        # (`[{name, valueKind, required, cardinality}]`, #2818).
        for item in val_spec:
            nm = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(nm, str) and nm:
                field_names.append(nm)
    out: dict[str, Any] = {}
    for field_key in field_names:
        raw_val = raw_props.get(field_key)
        if raw_val is None or isinstance(raw_val, (dict, list)):
            continue
        label = _camel_to_title(field_key)
        out[label] = raw_val
        if len(out) >= 4:
            break
    return out


def _model_project_node(
    raw_props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    node = _project_node(raw_props, labels, registry=registry)
    meta = _resolve_kind_metadata(
        node.get("kind"),
        node["layer"],
        caches=caches,
        registry=registry,
        meta_cache=meta_cache,
    )
    out = dict(node)
    out["canonical_kind"] = meta["canonical_slug"]
    if node.get("kind"):
        out["kind_label"] = meta["pref_label"]
    out["scheme"] = meta["scheme_slug"]
    out["family"] = meta["family"]
    out["altitude"] = meta.get("altitude")
    stage = _extract_pipeline_stage(raw_props, meta)
    if stage is not None:
        out["pipeline_stage"] = stage
    values = _extract_structured_values(raw_props, meta)
    if values:
        out["values"] = values
    return out


def _build_relation_catalog(
    registry: Any,
    *,
    caches: tuple[Any, ...],
    meta_cache: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    cache_key = (id(registry), tuple(id(c) for c in caches))
    with _RELATION_CATALOG_LOCK:
        hit = _RELATION_CATALOG_CACHE.get(cache_key)
    if hit is not None and hit[1] is registry and len(hit[2]) == len(caches) and all(
        a is b for a, b in zip(hit[2], caches, strict=True)
    ):
        return hit[0]
    rows_by_pred: dict[str, list[dict[str, Any]]] = {}
    containment_edges: list[tuple[str, str, str]] = []
    seen_containment: set[tuple[str, str]] = set()
    hierarchy_preds: set[str] = {"hasPart", "contains", "decomposesInto", "partOf", "partOfSprint"}
    chains: list[dict[str, Any]] = []

    if registry is None:
        catalog = {
            "rows_by_pred": rows_by_pred,
            "containment_edges": containment_edges,
            "hierarchy_preds": hierarchy_preds,
            "chains": chains,
        }
        with _RELATION_CATALOG_LOCK:
            if len(_RELATION_CATALOG_CACHE) >= _CACHE_MAX:
                _RELATION_CATALOG_CACHE.clear()
            _RELATION_CATALOG_CACHE[cache_key] = (catalog, registry, caches)
        return catalog

    def _canon_endpoint(ep: object) -> str | None:
        if not isinstance(ep, str) or not ep.strip():
            return None
        cleaned = ep.strip()
        if cleaned in ("Subject", "Object", "Point", "Event", "Source"):
            return cleaned
        layer = "Subject" if "subject" in cleaned.lower() else "Object"
        return _resolve_kind_metadata(
            cleaned, layer, caches=caches, registry=registry, meta_cache=meta_cache
        )["canonical_slug"]

    for h in declared_hierarchy(registry) or ():
        if not h.predicate:
            continue
        hierarchy_preds.add(h.predicate)
        p_canon = _canon_endpoint(h.from_kind)
        c_canon = _canon_endpoint(h.to_kind)
        if p_canon and c_canon and p_canon != c_canon and (p_canon, c_canon) not in seen_containment:
            seen_containment.add((p_canon, c_canon))
            containment_edges.append((p_canon, c_canon, h.predicate))

    try:
        rel_rows = list(registry.list_relations())
    except Exception:
        rel_rows = []
    for row in rel_rows:
        if not isinstance(row, Mapping) or row.get("declarationOnly"):
            continue
        pred = row.get("predicate")
        if not isinstance(pred, str) or not pred.strip():
            continue
        raw_sem = row.get("semantics")
        canon_sem = (
            SEMANTICS_TRANSITION.get(raw_sem, raw_sem)
            if isinstance(raw_sem, str) and raw_sem
            else None
        )
        from_c = _canon_endpoint(row.get("fromKind") or row.get("from"))
        to_c = _canon_endpoint(row.get("toKind") or row.get("to"))
        eff_dir = row.get("effective_direction") or effective_direction(dict(row))
        entry = {
            "predicate": pred,
            "pack": row.get("pack"),
            "canonical_semantics": canon_sem,
            "cardinality": row.get("cardinality"),
            "effective_direction": eff_dir,
            "declared_direction": row.get("direction"),
            "from_canonical": from_c,
            "to_canonical": to_c,
        }
        rows_by_pred.setdefault(pred, []).append(entry)
        if canon_sem == "hasPart":
            hierarchy_preds.add(pred)
            if row.get("cardinality") == "many_to_one" or pred == "partOf":
                p_canon, c_canon = to_c, from_c
            else:
                p_canon, c_canon = from_c, to_c
            if p_canon and c_canon and p_canon != c_canon and (p_canon, c_canon) not in seen_containment:
                seen_containment.add((p_canon, c_canon))
                containment_edges.append((p_canon, c_canon, pred))

    packs = getattr(registry, "packs", None) or {}
    for ns, pack in sorted(packs.items()):
        for ch in getattr(pack, "chains", ()) or ():
            if not isinstance(ch, Mapping):
                continue
            raw_steps = list(ch.get("steps") or ())
            resolved_steps: list[str] = []
            for st in raw_steps:
                if not isinstance(st, str) or not st.strip():
                    continue
                probe = st.strip() if ":" in st else f"{ns}:{st.strip()}"
                meta = _resolve_kind_metadata(
                    probe, "Object", caches=caches, registry=registry, meta_cache=meta_cache
                )
                resolved_steps.append(meta["canonical_slug"])
            if len(resolved_steps) >= 2:
                chains.append({
                    "pack": ns,
                    "id": str(ch.get("id") or ""),
                    "name": str(ch.get("name") or ch.get("id") or ""),
                    "description": ch.get("description"),
                    "steps": resolved_steps,
                })

    catalog = {
        "rows_by_pred": rows_by_pred,
        "containment_edges": containment_edges,
        "hierarchy_preds": hierarchy_preds,
        "chains": chains,
    }
    with _RELATION_CATALOG_LOCK:
        if len(_RELATION_CATALOG_CACHE) >= _CACHE_MAX:
            _RELATION_CATALOG_CACHE.clear()
        _RELATION_CATALOG_CACHE[cache_key] = (catalog, registry, caches)
    return catalog


def _match_catalog_row(
    catalog: Mapping[str, Any],
    predicate: str,
    from_canonical: str,
    to_canonical: str,
    to_layer: str,
) -> Mapping[str, Any] | None:
    rows = catalog.get("rows_by_pred", {}).get(predicate)
    if not rows:
        return None
    for row in rows:
        fc, tc = row.get("from_canonical"), row.get("to_canonical")
        if fc == from_canonical and tc in (to_canonical, to_layer):
            return row
    for row in rows:
        if row.get("from_canonical") == from_canonical or row.get("to_canonical") in (to_canonical, to_layer):
            return row
    return rows[0]


def _classify_model_edge(
    *,
    predicate: str,
    mechanism: str | None,
    direction: str | None,
    qualifier: str | None,
    from_meta: Mapping[str, Any],
    to_meta: Mapping[str, Any],
    to_layer: str,
    catalog: Mapping[str, Any],
    registry: Any = None,
) -> dict[str, Any]:
    pred = (predicate or mechanism or "related").strip()
    row = _match_catalog_row(
        catalog,
        pred,
        from_meta.get("canonical_slug") or "",
        to_meta.get("canonical_slug") or "",
        to_layer,
    )
    if pred in SEMANTICS_VALUES and pred not in ("addresses", "supports"):
        semantics = pred
    elif row and row.get("canonical_semantics"):
        semantics = str(row["canonical_semantics"])
    elif pred in SEMANTICS_VALUES:
        semantics = pred
    elif pred in SEMANTICS_TRANSITION:
        semantics = SEMANTICS_TRANSITION[pred]
    elif mechanism == "NAND":
        semantics = "refutes"
    elif mechanism == "IMPL":
        semantics = "supports"
    elif mechanism == "coherence":
        semantics = "dependsOn"
    else:
        semantics = "related"

    raw_dir = direction.strip() if isinstance(direction, str) and direction.strip() else None
    if raw_dir in ("->", "<-", "-"):
        eff_dir = raw_dir
    elif raw_dir == "<->" and semantics == "hasPart":
        eff_dir = "<->"
    else:
        eff_dir = (
            (row.get("effective_direction") if row else None)
            or SEMANTICS_DIRECTIONS.get(semantics)
            or raw_dir
            or "->"
        )

    containment_dir: str | None = None
    is_containment = semantics == "hasPart" or pred in catalog.get("hierarchy_preds", ())
    if is_containment:
        if (
            pred == "partOf"
            or (row and row.get("cardinality") == "many_to_one")
            or (eff_dir == "<-" and pred not in ("hasPart", "contains", "decomposesInto"))
        ):
            containment_dir = "child_to_parent"
        else:
            containment_dir = "parent_to_child"

    from_fam = from_meta.get("family")
    to_fam = to_meta.get("family")
    if is_containment:
        visual_role = "containment"
    elif (
        (semantics in ("ownedBy", "managedBy") or pred in _STEWARDSHIP_PREDS)
        and (to_layer == "Subject" or to_fam == "actor")
    ):
        # Wave 3D: a stewardship edge points at the owning/accountable Subject
        # whichever effective direction the relation declares (`ownedBy` with
        # `eff_dir == '<-'`, e.g. `venture:investment holds Subject`, means the
        # Subject holds the stake) — owner chips must not be dropped.
        visual_role = "stewardship"
    elif (
        semantics == "causes"
        or pred in ("fixes", "manifests")
        or from_fam == "problem"
        or to_fam == "problem"
    ):
        visual_role = "feedback"
    elif semantics in ("dependsOn", "access"):
        visual_role = "gate"
    elif semantics in ("realises", "serves", "produces", "transacts", "addresses") or (
        semantics in ("ownedBy", "managedBy") and eff_dir == "<-"
    ):
        visual_role = "flow"
    elif semantics in ("supports", "refutes", "mutuallySupportive", "mutuallyExclusive") or mechanism in (
        "IMPL", "NAND", "coherence"
    ):
        visual_role = "epistemic"
    else:
        visual_role = "related"

    display_label = _edge_display_label(
        pred,
        mechanism=mechanism,
        direction=eff_dir,
        registry=registry,
        semantics=semantics,
        qualifier=qualifier,
    )
    return {
        "semantics": semantics,
        "direction": eff_dir,
        "visual_role": visual_role,
        "containment_dir": containment_dir,
        "display_label": display_label,
        "qualifier": qualifier,
        "is_back_edge": visual_role == "feedback",
    }


def _row_is_active(
    status: object,
    outdated: object,
    is_closed: object,
    slot: object,
    *,
    include_drafts: bool,
) -> bool:
    if is_terminal_status(status, bool(outdated), is_closed=is_closed, stage_slot=slot):
        return False
    return not (not include_drafts and status_as_reported(status) == "draft")


def _is_agent_subject(
    props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    caches: tuple[Any, ...] = (),
    registry: Any = None,
    meta_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> bool:
    raw_kind = str(props.get("subjectKind") or "").strip().lower()
    if raw_kind in ("agent", "core:agent") or raw_kind.endswith(":agent"):
        return True
    if "Subject" in labels and props.get("subjectKind"):
        meta = _resolve_kind_metadata(
            props.get("subjectKind"),
            "Subject",
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
        )
        slug = str(meta.get("canonical_slug") or "").strip().lower()
        return slug == "core:agent" or slug.endswith(":agent")
    return False


def _resolve_entity_pins_for_groups(
    g: Any,
    ids: Sequence[str],
    *,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    groups: dict[str, list[str]] = {}
    if layer_groups is not None:
        for label, vals in layer_groups.items():
            if label not in _INDEXED_ENTITY_LAYER_LABELS:
                continue
            clean = [str(v) for v in vals if isinstance(v, str) and v]
            if clean:
                groups[label] = clean
    pins: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if groups:
        seen_pids: set[str] = set()
        for label in _INDEXED_ENTITY_LAYER_LABELS:
            vals = groups.get(label)
            if not vals:
                continue
            for arm, pairs in _resolve_entity_pins(
                g, vals, labels=(label,), pinned_nodes=pinned_nodes
            ).items():
                kept = [p for p in pairs if p["pid"] not in seen_pids]
                for p in kept:
                    seen_pids.add(str(p["pid"]))
                if kept:
                    pins.setdefault(arm, []).extend(kept)
        return pins
    return _resolve_entity_pins(g, ids, pinned_nodes=pinned_nodes)


def _collect_owners_for_entities(
    g: Any,
    entity_ids: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    catalog: Mapping[str, Any],
    include_drafts: bool,
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if not entity_ids:
        return {}
    ids = list(dict.fromkeys(entity_ids))
    raw_rows: list[tuple[str, str, list[Any], dict[str, Any], str, str | None, str | None, bool]] = []
    subject_map = _entity_scalar_map(
        "s", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )

    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups=layer_groups, pinned_nodes=pinned_nodes
    )
    if not pins:
        return {}

    dir_params: dict[str, Any] = {}
    op_params: dict[str, Any] = {}
    dir_arms = _pinned_unwind_arms(
        "n", pins, "eid", [
            "MATCH (n)-[r]->(s:Subject) "
            "WHERE type(r) <> 'INPUT' "
            "AND coalesce(s.is_operator, false) = false "
            "AND NOT s:Concept AND NOT s:ConceptScheme AND NOT s:Tag AND NOT s:GraphEvent "
            "RETURN eid AS eid, coalesce(s.id, s.eventId, s.url) AS sid, "
            f"labels(s) AS slbls, {subject_map} AS sprops, "
            "coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys"
        ],
        params=dir_params, prefix="odir",
    )
    op_arms = _pinned_unwind_arms(
        "n", pins, "eid", [
            "MATCH (n)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(s:Subject) "
            f"WHERE {_live_stewardship_op_pred('op')} "
            "AND r.idx >= 1 AND coalesce(s.is_operator, false) = false "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "AND NOT s:Concept AND NOT s:ConceptScheme AND NOT s:Tag AND NOT s:GraphEvent "
            "RETURN eid AS eid, coalesce(s.id, s.eventId, s.url) AS sid, "
            f"labels(s) AS slbls, {subject_map} AS sprops, "
            "coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction) AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem"
        ],
        params=op_params, prefix="oop",
    )
    dir_rows = g.ro_query(
        " UNION ".join(dir_arms), params=dir_params,
    ).result_set
    for eid, sid, slbls, sprops, pred, direction, _op_keys in dir_rows or ():
        if eid and not is_neutral_direction(direction):
            sprops_dict = dict(sprops or {})
            sid_eff = _entity_id_of(sprops_dict) or (str(sid) if isinstance(sid, str) and sid else "")
            if sid_eff:
                raw_rows.append((eid, sid_eff, list(slbls or ["Subject"]), sprops_dict, pred, direction, None, False))

    op_rows = g.ro_query(
        " UNION ".join(op_arms), params=op_params,
    ).result_set
    for eid, sid, slbls, sprops, pred, direction, op_keys, op_label, op_sem in op_rows or ():
        if not eid or is_neutral_direction(direction):
            continue
        sem_pred = _stewardship_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        sprops_dict = dict(sprops or {})
        sid_eff = _entity_id_of(sprops_dict) or (str(sid) if isinstance(sid, str) and sid else "")
        if sid_eff:
            op_id = _entity_id_of(dict(op_keys or {}))
            raw_rows.append((eid, sid_eff, list(slbls or ["Subject"]), sprops_dict, sem_pred, direction, op_id, True))

    out: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for eid, sid, slbls, sprops, pred, direction, op_id, is_op in raw_rows:
        sid_eff = _entity_id_of(sprops) or str(sid)
        if not sid_eff or not _admit_edge(
            visibility, eid, sid_eff, operator_id=op_id, require_operator_id=is_op
        ):
            continue
        if (eid, sid_eff, pred) in seen:
            continue
        s_node = _model_project_node(
            sprops, slbls, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if s_node["is_terminal"] or (not include_drafts and s_node["is_draft"]):
            continue
        s_meta = _resolve_kind_metadata(
            s_node.get("kind"), "Subject", caches=caches, registry=registry, meta_cache=meta_cache
        )
        edge_info = _classify_model_edge(
            predicate=pred,
            mechanism=None,
            direction=direction,
            qualifier=None,
            from_meta={"canonical_slug": "", "family": "offering"},
            to_meta=s_meta,
            to_layer="Subject",
            catalog=catalog,
            registry=registry,
        )
        if edge_info["visual_role"] != "stewardship":
            continue
        seen.add((eid, sid_eff, pred))
        out.setdefault(eid, []).append({
            "id": sid_eff,
            "title": s_node["title"],
            "kind_label": s_node["kind_label"],
            "canonical_kind": s_node.get("canonical_kind"),
            "is_agent": _is_agent_subject(
                sprops, slbls, caches=caches, registry=registry, meta_cache=meta_cache
            ),
            "predicate": pred,
            "operator_id": op_id,
            "display_label": edge_info["display_label"],
        })
    return out


def _collect_model_edges_between(
    g: Any,
    node_ids: Sequence[str],
    nodes_by_id: Mapping[str, Mapping[str, Any]],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    catalog: Mapping[str, Any],
    visibility: ReadVisibilityPolicy | None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> list[dict[str, Any]]:
    ids = list(dict.fromkeys(node_ids))
    if len(ids) < 2:
        return []
    pins = _resolve_entity_pins(g, ids, pinned_nodes=pinned_nodes)
    gid_to_id = {
        int(p["gid"]): str(p["pid"])
        for pairs in pins.values()
        for p in pairs
    }
    gids = list(gid_to_id.keys())
    if len(gids) < 2:
        return []
    raw_edges: list[dict[str, Any]] = []

    dir_body = (
        "MATCH (a)-[r]->(b) "
        "WHERE id(b) IN $gids "
        f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND a <> b "
        "RETURN fid AS aid, id(b) AS bgid, "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, "
        "       r.label AS raw_label, null AS qual, r.direction AS dir"
    )
    edge_params: dict[str, Any] = {"gids": gids}
    dir_rows = g.ro_query(
        " UNION ".join(
            _pinned_unwind_arms(
                "a", pins, "fid", [dir_body],
                params=edge_params, prefix="epins",
            )
        ),
        params=edge_params,
    ).result_set
    for aid, bgid, rtype, pred, raw_label, qual, direction in dir_rows:
        bid = gid_to_id.get(int(bgid)) if bgid is not None else None
        if not aid or not bid or aid == bid or rtype in _NON_MODEL_EDGE_TYPES or pred in _NON_MODEL_EDGE_TYPES:
            continue
        if not _admit_edge(visibility, aid, bid):
            continue
        mech = rtype if rtype in ("IMPL", "NAND", "coherence") else None
        raw_edges.append({
            "from_id": aid,
            "to_id": bid,
            "operator_id": None,
            "edge_kind": "direct",
            "mechanism": mech,
            "predicate": pred,
            "label": _direct_edge_stored_label(raw_label, mech),
            "qualifier": qual,
            "direction": direction,
        })

    op_body = (
        "MATCH (a)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(b) "
        "WHERE id(b) IN $gids "
        "AND type(r) IN ['IMPL', 'NAND', 'coherence', 'hasPart'] "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND r.idx >= 1 AND a <> b "
        "RETURN fid AS aid, id(b) AS bgid, "
        "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
        "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       null AS qual, coalesce(op.direction, r.direction) AS dir"
    )
    op_rows = g.ro_query(
        " UNION ".join(
            _pinned_unwind_arms(
                "a", pins, "fid", [op_body],
                params=edge_params, prefix="epins",
            )
        ),
        params=edge_params,
    ).result_set
    for aid, bgid, op_id, mech, pred, qual, direction in op_rows:
        bid = gid_to_id.get(int(bgid)) if bgid is not None else None
        if not aid or not bid or aid == bid or pred in _SKOS_EXCLUDED_RELS or pred in _NON_MODEL_EDGE_TYPES:
            continue
        if not _admit_edge(visibility, aid, bid, operator_id=op_id):
            continue
        raw_edges.append({
            "from_id": aid,
            "to_id": bid,
            "operator_id": op_id,
            "edge_kind": "operator",
            "mechanism": mech,
            "predicate": pred,
            "qualifier": qual,
            "direction": direction,
        })

    op_ids = [r["operator_id"] for r in raw_edges if r["operator_id"]]
    mit_by_op = _mitigations_for_operators(g, op_ids, visibility=visibility)
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for rec in raw_edges:
        ekey = (rec["from_id"], rec["to_id"], rec["predicate"], rec["operator_id"])
        if ekey in seen:
            continue
        seen.add(ekey)
        s_node = nodes_by_id.get(rec["from_id"])
        t_node = nodes_by_id.get(rec["to_id"])
        if s_node is None or t_node is None:
            continue
        from_meta = _resolve_kind_metadata(
            s_node.get("kind"), s_node.get("layer") or "Object",
            caches=caches, registry=registry, meta_cache=meta_cache,
        )
        to_meta = _resolve_kind_metadata(
            t_node.get("kind"), t_node.get("layer") or "Object",
            caches=caches, registry=registry, meta_cache=meta_cache,
        )
        cls = _classify_model_edge(
            predicate=rec["predicate"],
            mechanism=rec["mechanism"],
            direction=rec["direction"],
            qualifier=rec["qualifier"],
            from_meta=from_meta,
            to_meta=to_meta,
            to_layer=t_node.get("layer") or "Object",
            catalog=catalog,
            registry=registry,
        )
        mits = mit_by_op.get(rec["operator_id"], []) if rec["operator_id"] else []
        fwd, bwd = direction_flows(cls["direction"])
        src_belief = t_node.get("belief") if (bwd and not fwd) else s_node.get("belief")
        sig_label, w_score = _edge_signal_label(
            mechanism=rec["mechanism"],
            src_belief=src_belief,
            mitigations=mits,
            predicate=rec["predicate"],
            semantics=cls["semantics"],
            qualifier=cls["qualifier"],
            direction=cls["direction"],
        )
        model_edge = {
            "id": rec["operator_id"] or f"{rec['from_id']}::{rec['predicate']}::{rec['to_id']}",
            "from_id": rec["from_id"],
            "to_id": rec["to_id"],
            "predicate": rec["predicate"],
            "semantics": cls["semantics"],
            "visual_role": cls["visual_role"],
            "containment_dir": cls["containment_dir"],
            "qualifier": cls["qualifier"],
            "display_label": cls["display_label"],
            "mechanism": rec["mechanism"],
            "epistemic": rec["mechanism"] in ("IMPL", "NAND", "coherence") and cls["visual_role"] == "epistemic",
            "direction": cls["direction"],
            "edge_kind": rec["edge_kind"],
            "operator_id": rec["operator_id"],
            "mitigations": mits,
            "signal_label": sig_label,
            "signal_weight": w_score,
            "is_back_edge": cls["is_back_edge"],
        }
        if rec.get("label") is not None:
            model_edge["label"] = rec["label"]
        edges.append(model_edge)
    return edges


def business_model_blueprint(
    sdk: Any,
    *,
    include_empty: bool = False,
    include_drafts: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return a pack-agnostic Level-0 SKOS Kind Blueprint across Objects & Subjects."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    graph_empty = _graph_is_empty(g)
    caches = (
        _concept_caches_for_known_empty_graph(registry)
        if graph_empty
        else _concept_caches_for_proj(proj, registry)
    )
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)

    kind_buckets: dict[str, dict[str, Any]] = {}
    total_objects = 0
    total_subjects = 0

    def _add_kind_count(layer: str, raw_kind: str, status: object, cnt: int) -> None:
        nonlocal total_objects, total_subjects
        meta = _resolve_kind_metadata(
            raw_kind, layer, caches=caches, registry=registry, meta_cache=meta_cache
        )
        slug = meta["canonical_slug"]
        bucket = kind_buckets.get(slug)
        if bucket is None:
            bucket = {
                "canonical_kind": slug,
                "kind_label": meta["pref_label"],
                "scheme": meta["scheme_slug"],
                "layer": meta["layer"],
                "family": meta["family"],
                "pack": meta["pack"],
                "is_goal_kind": slug == "core:goal" or "core:goal" in meta["ancestors"],
                "count": 0,
                "draft_count": 0,
                "is_empty": False,
                "containment_parent": None,
                "exact_matches": list(meta["exact_matches"]),
                "aliases": [],
            }
            kind_buckets[slug] = bucket
        bucket["count"] += cnt
        if status_as_reported(status) == "draft":
            bucket["draft_count"] += cnt
        if raw_kind and raw_kind not in bucket["aliases"] and raw_kind != slug:
            bucket["aliases"].append(raw_kind)
        if meta["family"] == "actor" or layer == "Subject":
            total_subjects += cnt
        else:
            total_objects += cnt

    if not graph_empty and visibility is None:
        count_rows = g.ro_query(
            "MATCH (n:Object) WHERE coalesce(n.is_operator, false) = false "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN 'Object' AS layer, coalesce(n.objectKind, 'Object') AS rk, "
            "       coalesce(n.status, 'live') AS st, coalesce(n.outdated, false) AS outd, "
            "       n.isClosed AS cls, n.pipelineSlot AS slot, count(n) AS cnt "
            "UNION ALL "
            "MATCH (n:Subject) WHERE coalesce(n.is_operator, false) = false "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN 'Subject' AS layer, coalesce(n.subjectKind, 'Subject') AS rk, "
            "       coalesce(n.status, 'live') AS st, coalesce(n.outdated, false) AS outd, "
            "       n.isClosed AS cls, n.pipelineSlot AS slot, count(n) AS cnt"
        ).result_set
        for layer, rk, st, outd, cls, slot, cnt in count_rows or ():
            if _row_is_active(st, outd, cls, slot, include_drafts=include_drafts):
                _add_kind_count(str(layer), str(rk or layer), st, int(cnt or 0))
    elif not graph_empty:
        obj_nodes = g.ro_query(
            "MATCH (n:Object) WHERE coalesce(n.is_operator, false) = false "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN coalesce(n.id, n.eventId, n.url) AS eid, coalesce(n.objectKind, 'Object') AS rk, coalesce(n.status, 'live') AS st, "
            "       coalesce(n.outdated, false) AS outd, n.isClosed AS cls, n.pipelineSlot AS slot"
        ).result_set
        for eid, rk, st, outd, cls, slot in obj_nodes:
            if eid and _admit_node(visibility, eid) and _row_is_active(
                st, outd, cls, slot, include_drafts=include_drafts
            ):
                _add_kind_count("Object", str(rk or "Object"), st, 1)

        subj_nodes = g.ro_query(
            "MATCH (n:Subject) WHERE coalesce(n.is_operator, false) = false "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN coalesce(n.id, n.eventId, n.url) AS eid, coalesce(n.subjectKind, 'Subject') AS rk, coalesce(n.status, 'live') AS st, "
            "       coalesce(n.outdated, false) AS outd, n.isClosed AS cls, n.pipelineSlot AS slot"
        ).result_set
        for eid, rk, st, outd, cls, slot in subj_nodes:
            if eid and _admit_node(visibility, eid) and _row_is_active(
                st, outd, cls, slot, include_drafts=include_drafts
            ):
                _add_kind_count("Subject", str(rk or "Subject"), st, 1)

    edge_buckets: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}

    def _accumulate_kind_edge(
        *,
        albls: Sequence[Any],
        aok: Any,
        ask: Any,
        ast: Any,
        aout: Any,
        acls: Any,
        aslot: Any,
        blbls: Sequence[Any],
        bok: Any,
        bsk: Any,
        bst: Any,
        bout: Any,
        bcls: Any,
        bslot: Any,
        mech: str,
        pred: str,
        qual: Any,
        direction: Any,
        cnt: int,
    ) -> None:
        if not pred or pred in _SKOS_EXCLUDED_RELS or pred in _NON_MODEL_EDGE_TYPES:
            return
        if not _row_is_active(ast, aout, acls, aslot, include_drafts=include_drafts):
            return
        if not _row_is_active(bst, bout, bcls, bslot, include_drafts=include_drafts):
            return
        a_layer = "Subject" if "Subject" in (albls or ()) else "Object"
        b_layer = "Subject" if "Subject" in (blbls or ()) else "Object"
        a_rk = str((ask if a_layer == "Subject" else aok) or a_layer)
        b_rk = str((bsk if b_layer == "Subject" else bok) or b_layer)
        a_meta = _resolve_kind_metadata(
            a_rk, a_layer, caches=caches, registry=registry, meta_cache=meta_cache
        )
        b_meta = _resolve_kind_metadata(
            b_rk, b_layer, caches=caches, registry=registry, meta_cache=meta_cache
        )
        a_slug = a_meta["canonical_slug"]
        b_slug = b_meta["canonical_slug"]
        if a_slug not in kind_buckets or b_slug not in kind_buckets:
            return
        cls_info = _classify_model_edge(
            predicate=pred,
            mechanism=mech,
            direction=direction,
            qualifier=qual,
            from_meta=a_meta,
            to_meta=b_meta,
            to_layer=b_layer,
            catalog=catalog,
            registry=registry,
        )
        key = (
            a_slug,
            b_slug,
            pred,
            cls_info["semantics"],
            cls_info["direction"],
            str(qual or ""),
        )
        cur = edge_buckets.get(key)
        if cur is None:
            edge_buckets[key] = {
                "id": f"bp::{a_slug}::{pred}::{b_slug}::{cls_info['direction']}",
                "from_kind": a_slug,
                "to_kind": b_slug,
                "from_label": a_meta["pref_label"],
                "to_label": b_meta["pref_label"],
                "predicate": pred,
                "semantics": cls_info["semantics"],
                "visual_role": cls_info["visual_role"],
                "containment_dir": cls_info["containment_dir"],
                "direction": cls_info["direction"],
                "qualifier": cls_info["qualifier"],
                "display_label": cls_info["display_label"],
                "edge_count": 0,
                "is_back_edge": cls_info["is_back_edge"],
                "is_self_loop": a_slug == b_slug,
            }
        edge_buckets[key]["edge_count"] += cnt

    if (total_objects or total_subjects) and visibility is None:
        dir_bp_rows = g.ro_query(
            "MATCH (a)-[r]->(b) "
            "WHERE (a:Object OR a:Subject) AND (b:Object OR b:Subject) "
            "AND coalesce(a.is_operator, false) = false AND coalesce(b.is_operator, false) = false "
            f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] AND a <> b "
            "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag AND NOT a:GraphEvent "
            "AND NOT b:Concept AND NOT b:ConceptScheme AND NOT b:Tag AND NOT b:GraphEvent "
            "RETURN labels(a), a.objectKind, a.subjectKind, coalesce(a.status, 'live'), "
            "       coalesce(a.outdated, false), a.isClosed, a.pipelineSlot, "
            "       labels(b), b.objectKind, b.subjectKind, coalesce(b.status, 'live'), "
            "       coalesce(b.outdated, false), b.isClosed, b.pipelineSlot, "
            "       type(r), coalesce(r.label, type(r)), null, r.direction, count(r)"
        ).result_set
        for row in dir_bp_rows:
            _accumulate_kind_edge(
                albls=row[0], aok=row[1], ask=row[2], ast=row[3], aout=row[4], acls=row[5], aslot=row[6],
                blbls=row[7], bok=row[8], bsk=row[9], bst=row[10], bout=row[11], bcls=row[12], bslot=row[13],
                mech=str(row[14] or "IMPL"), pred=str(row[15] or row[14] or "related"),
                qual=row[16], direction=row[17], cnt=int(row[18] or 0),
            )

        op_bp_rows = g.ro_query(
            "MATCH (a)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(b) "
            "WHERE (a:Object OR a:Subject) AND (b:Object OR b:Subject) "
            "AND coalesce(a.is_operator, false) = false AND coalesce(b.is_operator, false) = false "
            "AND type(r) IN ['IMPL', 'NAND', 'coherence', 'hasPart'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND r.idx >= 1 AND a <> b "
            "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag AND NOT a:GraphEvent "
            "AND NOT b:Concept AND NOT b:ConceptScheme AND NOT b:Tag AND NOT b:GraphEvent "
            "RETURN labels(a), a.objectKind, a.subjectKind, coalesce(a.status, 'live'), "
            "       coalesce(a.outdated, false), a.isClosed, a.pipelineSlot, "
            "       labels(b), b.objectKind, b.subjectKind, coalesce(b.status, 'live'), "
            "       coalesce(b.outdated, false), b.isClosed, b.pipelineSlot, "
            "       coalesce(op.op_type, type(r)), coalesce(op.label, r.label, op.op_type, type(r)), "
            "       null, coalesce(op.direction, r.direction), count(op)"
        ).result_set
        for row in op_bp_rows:
            _accumulate_kind_edge(
                albls=row[0], aok=row[1], ask=row[2], ast=row[3], aout=row[4], acls=row[5], aslot=row[6],
                blbls=row[7], bok=row[8], bsk=row[9], bst=row[10], bout=row[11], bcls=row[12], bslot=row[13],
                mech=str(row[14] or "IMPL"), pred=str(row[15] or row[14] or "related"),
                qual=row[16], direction=row[17], cnt=int(row[18] or 0),
            )
    elif total_objects or total_subjects:
        dir_vis_rows = g.ro_query(
            "MATCH (a)-[r]->(b) "
            "WHERE (a:Object OR a:Subject) AND (b:Object OR b:Subject) "
            "AND coalesce(a.is_operator, false) = false AND coalesce(b.is_operator, false) = false "
            f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] AND a <> b "
            "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag AND NOT a:GraphEvent "
            "AND NOT b:Concept AND NOT b:ConceptScheme AND NOT b:Tag AND NOT b:GraphEvent "
            "RETURN coalesce(a.id, a.eventId, a.url), labels(a), a.objectKind, a.subjectKind, coalesce(a.status, 'live'), "
            "       coalesce(a.outdated, false), a.isClosed, a.pipelineSlot, "
            "       coalesce(b.id, b.eventId, b.url), labels(b), b.objectKind, b.subjectKind, coalesce(b.status, 'live'), "
            "       coalesce(b.outdated, false), b.isClosed, b.pipelineSlot, "
            "       type(r), coalesce(r.label, type(r)), null, r.direction"
        ).result_set
        for row in dir_vis_rows:
            if not _admit_edge(visibility, row[0], row[8]):
                continue
            _accumulate_kind_edge(
                albls=row[1], aok=row[2], ask=row[3], ast=row[4], aout=row[5], acls=row[6], aslot=row[7],
                blbls=row[9], bok=row[10], bsk=row[11], bst=row[12], bout=row[13], bcls=row[14], bslot=row[15],
                mech=str(row[16] or "IMPL"), pred=str(row[17] or row[16] or "related"),
                qual=row[18], direction=row[19], cnt=1,
            )

        op_vis_rows = g.ro_query(
            "MATCH (a)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(b) "
            "WHERE (a:Object OR a:Subject) AND (b:Object OR b:Subject) "
            "AND coalesce(a.is_operator, false) = false AND coalesce(b.is_operator, false) = false "
            "AND type(r) IN ['IMPL', 'NAND', 'coherence', 'hasPart'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND r.idx >= 1 AND a <> b "
            "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag AND NOT a:GraphEvent "
            "AND NOT b:Concept AND NOT b:ConceptScheme AND NOT b:Tag AND NOT b:GraphEvent "
            "RETURN coalesce(a.id, a.eventId, a.url), labels(a), a.objectKind, a.subjectKind, coalesce(a.status, 'live'), "
            "       coalesce(a.outdated, false), a.isClosed, a.pipelineSlot, "
            "       coalesce(b.id, b.eventId, b.url), labels(b), b.objectKind, b.subjectKind, coalesce(b.status, 'live'), "
            "       coalesce(b.outdated, false), b.isClosed, b.pipelineSlot, "
            "       op.id, coalesce(op.op_type, type(r)), coalesce(op.label, r.label, op.op_type, type(r)), "
            "       null, coalesce(op.direction, r.direction)"
        ).result_set
        for row in op_vis_rows:
            if not _admit_edge(visibility, row[0], row[8], operator_id=row[16]):
                continue
            _accumulate_kind_edge(
                albls=row[1], aok=row[2], ask=row[3], ast=row[4], aout=row[5], acls=row[6], aslot=row[7],
                blbls=row[9], bok=row[10], bsk=row[11], bst=row[12], bout=row[13], bcls=row[14], bslot=row[15],
                mech=str(row[17] or "IMPL"), pred=str(row[18] or row[17] or "related"),
                qual=row[19], direction=row[20], cnt=1,
            )

    active_slugs = set(kind_buckets.keys())
    unused_pack_kinds: list[dict[str, Any]] = []
    seen_empty_slugs: set[str] = set()
    for cache in caches:
        for scheme_slug, layer_name in (
            (CORE_OBJECT_TYPES_SCHEME, "Object"),
            (CORE_SUBJECT_TYPES_SCHEME, "Subject"),
        ):
            sid = SCHEME_IDS.get(scheme_slug)
            if not sid:
                continue
            for rec in cache.concepts_in_scheme(sid):
                if rec.origin != "pack" or rec.slug in active_slugs or rec.slug in seen_empty_slugs:
                    continue
                seen_empty_slugs.add(rec.slug)
                meta = _resolve_kind_metadata(
                    rec.slug, layer_name, caches=caches, registry=registry, meta_cache=meta_cache
                )
                unused_pack_kinds.append({
                    "canonical_kind": meta["canonical_slug"],
                    "kind_label": meta["pref_label"],
                    "scheme": meta["scheme_slug"],
                    "layer": meta["layer"],
                    "family": meta["family"],
                    "pack": meta["pack"],
                    "is_goal_kind": (
                        meta["canonical_slug"] == "core:goal"
                        or "core:goal" in meta["ancestors"]
                    ),
                    "count": 0,
                    "draft_count": 0,
                    "is_empty": True,
                    "containment_parent": None,
                    "exact_matches": list(meta["exact_matches"]),
                    "aliases": [],
                })

    empty_kind_count = len(unused_pack_kinds)
    if include_empty:
        for item in unused_pack_kinds:
            kind_buckets[item["canonical_kind"]] = item

    # Assign containment_parent from observed containment edges first, then declared hierarchy ∪ hasPart
    best_obs_parent: dict[str, tuple[int, str]] = {}
    for edge in edge_buckets.values():
        if edge["visual_role"] != "containment" or edge["is_self_loop"]:
            continue
        if edge["containment_dir"] == "child_to_parent":
            child_k, parent_k = edge["from_kind"], edge["to_kind"]
        else:
            parent_k, child_k = edge["from_kind"], edge["to_kind"]
        prev = best_obs_parent.get(child_k)
        if prev is None or edge["edge_count"] > prev[0]:
            best_obs_parent[child_k] = (edge["edge_count"], parent_k)
    for child_k, (_, parent_k) in best_obs_parent.items():
        if child_k in kind_buckets and parent_k in kind_buckets:
            kind_buckets[child_k]["containment_parent"] = parent_k
    for parent_k, child_k, _pred in catalog.get("containment_edges", ()):
        if (
            child_k in kind_buckets
            and parent_k in kind_buckets
            and kind_buckets[child_k]["containment_parent"] is None
        ):
            kind_buckets[child_k]["containment_parent"] = parent_k

    kinds_list = sorted(
        kind_buckets.values(),
        key=lambda k: (1 if k["is_empty"] else 0, -k["count"], k["kind_label"].lower()),
    )
    edges_list = sorted(
        edge_buckets.values(),
        key=lambda e: (-e["edge_count"], e["from_kind"], e["predicate"], e["to_kind"]),
    )
    total_entities = total_objects + total_subjects
    active_chains = [
        ch
        for ch in catalog.get("chains", ())
        if include_empty or sum(1 for st in ch["steps"] if st in active_slugs) >= 2
    ]
    return {
        "total_entities": total_entities,
        "total_objects": total_objects,
        "total_subjects": total_subjects,
        "active_kind_count": len(active_slugs),
        "empty_kind_count": empty_kind_count,
        "include_empty": bool(include_empty),
        "recommended_view": "instances" if 0 < total_entities <= 25 else "blueprint",
        "kinds": kinds_list,
        "edges": edges_list,
        "chains": active_chains,
        "focus_options": (
            _empty_focus_options()
            if graph_empty
            else focus_bar_options(
                sdk, include_drafts=include_drafts, visibility=visibility
            )
        ),
    }


def model_kind_instances(
    sdk: Any,
    kind_slug: str,
    *,
    limit: int = 40,
    offset: int = 0,
    include_drafts: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return bounded instances, inter-instance edges, and owner chips for one kind or ``'all'``."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)

    cap = max(1, min(int(limit or 40), 100))
    start = max(0, int(offset or 0))
    cleaned_kind = (kind_slug or "").strip() or "all"

    alive_filter = _terminal_excluded("n.status")
    if not include_drafts:
        alive_filter = f"({alive_filter} AND (n.status IS NULL OR n.status <> 'draft'))"
    node_match = "(n:Object OR n:Subject)"
    kind_clause = ""
    kind_params: dict[str, Any] = {}
    if cleaned_kind.lower() == "all":
        kind_info = {
            "canonical_kind": "all",
            "kind_label": "All Entities",
            "family": "offering",
            "scheme": "",
        }
    else:
        cache_hit, rec = _lookup_concept_record(cleaned_kind, "Object", caches)
        if rec is None:
            cache_hit, rec = _lookup_concept_record(cleaned_kind, "Subject", caches)
        probe_layer = (
            "Subject"
            if (rec is not None and rec.scheme_slug == CORE_SUBJECT_TYPES_SCHEME)
            else "Object"
        )
        kind_meta = _resolve_kind_metadata(
            cleaned_kind, probe_layer, caches=caches, registry=registry, meta_cache=meta_cache
        )
        kind_info = {
            "canonical_kind": kind_meta["canonical_slug"],
            "kind_label": kind_meta["pref_label"],
            "family": kind_meta["family"],
            "scheme": kind_meta["scheme_slug"],
        }
        if kind_meta["canonical_slug"] in ("core:Object", "Object"):
            node_match = "n:Object"
        elif kind_meta["canonical_slug"] in ("core:Subject", "Subject"):
            node_match = "n:Subject"
        else:
            match_slugs: set[str] = {cleaned_kind, kind_meta["canonical_slug"], *kind_meta["exact_matches"]}
            if cache_hit is not None and rec is not None:
                for cid in cache_hit.read_filter_concepts(rec.id, include_deprecated=True):
                    c_rec = cache_hit.get_concept(cid)
                    if c_rec is not None:
                        match_slugs.add(c_rec.slug)
                        if ":" in c_rec.slug:
                            match_slugs.add(c_rec.slug.split(":", 1)[1])
            if registry is not None:
                for k in (cleaned_kind, kind_meta["canonical_slug"]):
                    match_slugs.update(registry.read_filter_kinds(k))
            for s in list(match_slugs):
                if ":" in s:
                    match_slugs.add(s.split(":", 1)[1])
            match_list = sorted(match_slugs)
            kind_clause = (
                " AND ((n:Object AND coalesce(n.objectKind, 'Object') IN $kinds) "
                "OR (n:Subject AND coalesce(n.subjectKind, 'Subject') IN $kinds))"
            )
            kind_params = {"kinds": match_list}

    if node_match in ("n:Object", "n:Subject"):
        match_stmt = f"MATCH ({node_match})"
        label_pred = ""
    else:
        match_stmt = "MATCH (n)"
        label_pred = f"{node_match} AND "
    eid_expr = "coalesce(n.id, n.eventId, n.url)"
    # Match _project_node's title selection: :Source hybrids prefer `title`,
    # other Object/Subject nodes prefer name/url/id/eventId, with truthy fallback.
    def _first_nonempty(cols: Sequence[str]) -> str:
        branches = " ".join(
            f"WHEN n.{col} IS NOT NULL AND n.{col} <> '' THEN n.{col}"
            for col in cols
        )
        return f"(CASE {branches} ELSE '' END)"

    title_expr = (
        f"(CASE WHEN 'Source' IN labels(n) THEN {_first_nonempty(('title', 'name', 'url', 'id', 'eventId'))} "
        f"WHEN 'Point' IN labels(n) THEN {_first_nonempty(('content', 'name', 'id'))} "
        f"ELSE {_first_nonempty(('name', 'url', 'id', 'eventId'))} END)"
    )
    where_clause = (
        f"WHERE {label_pred}{_NON_OPERATOR_CLAUSE} "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        f"AND {eid_expr} IS NOT NULL AND {eid_expr} <> '' "
        f"AND {alive_filter}{kind_clause} "
    )
    count_rows = g.ro_query(
        f"{match_stmt} {where_clause}RETURN count(DISTINCT {eid_expr})",
        params=dict(kind_params),
    ).result_set
    reported_total = int(count_rows[0][0] or 0) if count_rows else 0
    rows_query = (
        f"{match_stmt} {where_clause}"
        f"WITH {eid_expr} AS eid, n "
        "WITH eid, collect(n)[0] AS n "
        "RETURN eid, labels(n), properties(n), id(n) "
        f"ORDER BY toLower({title_expr}), eid"
    )
    if visibility is None:
        row_params = {**kind_params, "skip": start, "limit": cap}
        combined_rows = g.ro_query(
            f"{rows_query} SKIP $skip LIMIT $limit", params=row_params
        ).result_set
    else:
        combined_rows = g.ro_query(rows_query, params=dict(kind_params)).result_set

    all_nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    node_pins: dict[str, tuple[tuple[str, str], int, str]] = {}
    for eid, lbls, raw_props, ngid in combined_rows:
        if not eid or eid in seen_ids or not _admit_node(visibility, eid):
            continue
        props = dict(raw_props or {})
        if is_operator_node(props):
            continue
        lbl_list = list(lbls or [])
        node = _model_project_node(
            props, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if node["is_terminal"] or (not include_drafts and node["is_draft"]):
            continue
        seen_ids.add(eid)
        if ngid is not None:
            kpin = _pin_for_node(lbl_list, props, int(ngid))
            if kpin is not None:
                node_pins[eid] = kpin
        all_nodes.append(node)

    if visibility is None:
        total_count = reported_total
        page_nodes = all_nodes if len(all_nodes) <= cap else all_nodes[:cap]
    else:
        all_nodes.sort(key=lambda item: ((item.get("title") or "").lower(), item["id"]))
        total_count = len(all_nodes)
        page_nodes = all_nodes[start : start + cap]
    page_by_id = {n["id"]: n for n in page_nodes}
    page_ids = list(page_by_id.keys())

    pinned_page_ids = [eid for eid in page_ids if eid in node_pins]
    owners_map = _collect_owners_for_entities(
        g, pinned_page_ids, caches=caches, registry=registry, meta_cache=meta_cache,
        catalog=catalog, include_drafts=include_drafts, visibility=visibility,
        layer_groups=_group_ids_by_layer([
            (n["id"], [n.get("layer") or "Object"])
            for n in page_nodes
            if n["id"] in node_pins
        ]),
        pinned_nodes=node_pins,
    )
    for item in page_nodes:
        item["owners"] = owners_map.get(item["id"], [])[:3]

    edges = _collect_model_edges_between(
        g, pinned_page_ids, page_by_id, caches=caches, registry=registry, meta_cache=meta_cache,
        catalog=catalog, visibility=visibility,
        pinned_nodes=node_pins,
    )
    return {
        "kind": kind_info,
        "total_count": total_count,
        "limit": cap,
        "offset": start,
        "has_more": start + len(page_nodes) < total_count,
        "instances": page_nodes,
        "edges": edges,
    }


def entity_neighborhood_projection(
    sdk: Any,
    entity_id: str,
    *,
    edge_roles: Sequence[str] | None = None,
    neighbor_kinds: Sequence[str] | None = None,
    limit: int = 36,
    include_drafts: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return bounded 1-hop neighborhood around any Object, Subject, Event, or Point."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)
    cap = max(1, min(int(limit or 36), 100))

    resolved = _ro_resolve_entity_with_gid(g, entity_id, caches=caches, registry=registry)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
    root_labels, root_raw, focal_gid = resolved
    canonical_id = _entity_id_of(root_raw) or entity_id
    if not _admit_node(visibility, canonical_id):
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")

    focal_node = _model_project_node(
        root_raw, root_labels, caches=caches, registry=registry, meta_cache=meta_cache
    )
    focal_meta = _resolve_kind_metadata(
        focal_node.get("kind"), focal_node["layer"], caches=caches, registry=registry, meta_cache=meta_cache
    )

    raw_hops: list[dict[str, Any]] = []

    focal_pin = _pin_for_node(root_labels, root_raw, focal_gid)
    node_pins: dict[str, tuple] = (
        {canonical_id: focal_pin} if focal_pin is not None else {}
    )

    dir_out = g.ro_query(
        "MATCH (n)-[r]->(m) "
        "WHERE id(n) = $focal_gid AND (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(m.is_operator, false) = false AND m.op_type IS NULL "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent AND NOT m:Source AND n <> m "
        "RETURN coalesce(m.id, m.eventId, m.url) AS mid, labels(m), properties(m), "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, null AS qual, r.direction AS dir, id(m) AS mgid LIMIT 400",
        params={"eid": canonical_id, "focal_gid": focal_gid},
    ).result_set
    for mid, mlbls, mprops, rtype, pred, qual, direction, mgid in dir_out:
        if mid:
            raw_hops.append({
                "other_id": mid, "other_gid": int(mgid) if mgid is not None else None,
                "other_labels": list(mlbls or []), "other_props": dict(mprops or {}),
                "from_id": canonical_id, "to_id": mid, "operator_id": None, "edge_kind": "direct",
                "mechanism": rtype if rtype in ("IMPL", "NAND", "coherence") else None,
                "predicate": pred, "qualifier": qual, "direction": direction,
            })

    dir_in = g.ro_query(
        "MATCH (m)-[r]->(n) "
        "WHERE id(n) = $focal_gid AND (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(m.is_operator, false) = false AND m.op_type IS NULL "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent AND NOT m:Source AND m <> n "
        "RETURN coalesce(m.id, m.eventId, m.url) AS mid, labels(m), properties(m), "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, null AS qual, r.direction AS dir, id(m) AS mgid LIMIT 400",
        params={"eid": canonical_id, "focal_gid": focal_gid},
    ).result_set
    for mid, mlbls, mprops, rtype, pred, qual, direction, mgid in dir_in:
        if mid:
            raw_hops.append({
                "other_id": mid, "other_gid": int(mgid) if mgid is not None else None,
                "other_labels": list(mlbls or []), "other_props": dict(mprops or {}),
                "from_id": mid, "to_id": canonical_id, "operator_id": None, "edge_kind": "direct",
                "mechanism": rtype if rtype in ("IMPL", "NAND", "coherence") else None,
                "predicate": pred, "qualifier": qual, "direction": direction,
            })

    op_out = g.ro_query(
        "MATCH (n)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(m) "
        "WHERE id(n) = $focal_gid AND (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        "AND type(r) IN ['IMPL', 'NAND', 'coherence', 'hasPart'] "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND r.idx >= 1 AND coalesce(m.is_operator, false) = false AND m.op_type IS NULL "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent AND NOT m:Source AND n <> m "
        "RETURN coalesce(m.id, m.eventId, m.url) AS mid, labels(m), properties(m), op.id AS op_id, "
        "       coalesce(op.op_type, type(r)) AS mech, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       null AS qual, coalesce(op.direction, r.direction) AS dir, id(m) AS mgid LIMIT 400",
        params={"eid": canonical_id, "focal_gid": focal_gid},
    ).result_set
    for mid, mlbls, mprops, op_id, mech, pred, qual, direction, mgid in op_out:
        if mid:
            raw_hops.append({
                "other_id": mid, "other_gid": int(mgid) if mgid is not None else None,
                "other_labels": list(mlbls or []), "other_props": dict(mprops or {}),
                "from_id": canonical_id, "to_id": mid, "operator_id": op_id, "edge_kind": "operator",
                "mechanism": mech, "predicate": pred, "qualifier": qual, "direction": direction,
            })

    op_in = g.ro_query(
        "MATCH (m)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(n) "
        "WHERE id(n) = $focal_gid AND (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        "AND type(r) IN ['IMPL', 'NAND', 'coherence', 'hasPart'] "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND r.idx >= 1 AND coalesce(m.is_operator, false) = false AND m.op_type IS NULL "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent AND NOT m:Source AND m <> n "
        "RETURN coalesce(m.id, m.eventId, m.url) AS mid, labels(m), properties(m), op.id AS op_id, "
        "       coalesce(op.op_type, type(r)) AS mech, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       null AS qual, coalesce(op.direction, r.direction) AS dir, id(m) AS mgid LIMIT 400",
        params={"eid": canonical_id, "focal_gid": focal_gid},
    ).result_set
    for mid, mlbls, mprops, op_id, mech, pred, qual, direction, mgid in op_in:
        if mid:
            raw_hops.append({
                "other_id": mid, "other_gid": int(mgid) if mgid is not None else None,
                "other_labels": list(mlbls or []), "other_props": dict(mprops or {}),
                "from_id": mid, "to_id": canonical_id, "operator_id": op_id, "edge_kind": "operator",
                "mechanism": mech, "predicate": pred, "qualifier": qual, "direction": direction,
            })

    role_filter = {r.strip() for r in edge_roles if r and r.strip()} if edge_roles else None
    kind_filter = {k.strip() for k in neighbor_kinds if k and k.strip()} if neighbor_kinds else None

    neighbors_all: dict[str, dict[str, Any]] = {}
    focal_owners: list[dict[str, Any]] = []
    seen_owner_ids: set[str] = set()
    linked_goals: dict[str, dict[str, Any]] = {}
    linked_decisions: dict[str, dict[str, Any]] = {}
    candidate_priority: dict[str, tuple[int, str]] = {}
    candidate_roles: dict[str, set[str]] = {}
    stewardship_only_ids: set[str] = set()
    non_stewardship_ids: set[str] = set()

    # 2-pass canonical selection per neighbor id so colliding nodes sharing a
    # display key never blend roles, edges, or linked_goals/linked_decisions.
    arm_order = _entity_resolution_arms(_INDEXED_ENTITY_LAYER_LABELS)
    arm_rank = {arm: idx for idx, arm in enumerate(arm_order)}
    eligible_hops: list[dict[str, Any]] = []
    winning_neighbor: dict[str, tuple[tuple[int, int, int], int, dict[str, Any], list[Any], dict[str, Any], dict[str, Any]]] = {}
    for hop in raw_hops:
        pred = hop["predicate"]
        if pred in _NON_MODEL_EDGE_TYPES or pred in _SKOS_EXCLUDED_RELS:
            continue
        if not _admit_edge(visibility, hop["from_id"], hop["to_id"], operator_id=hop["operator_id"]):
            continue
        m_props = hop["other_props"]
        if is_operator_node(m_props):
            continue
        m_labels = hop["other_labels"]
        if "Event" in m_labels and m_props.get("eventKind") in _NOISE_EVENT_KINDS and pred.startswith("about"):
            continue
        other_gid = hop.get("other_gid")
        if other_gid is None:
            continue
        m_node = _model_project_node(
            m_props, m_labels, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if m_node["is_terminal"] or (not include_drafts and m_node["is_draft"]):
            continue
        oid = m_node["id"]
        if not oid or oid == canonical_id:
            continue
        m_meta = _resolve_kind_metadata(
            m_node.get("kind"), m_node["layer"], caches=caches, registry=registry, meta_cache=meta_cache
        )
        other_gid_int = int(other_gid)
        m_pin = _pin_for_node(m_labels, m_props, other_gid_int)
        if m_pin is not None:
            m_arm = m_pin[0]
            m_prop = m_arm[1]
            sec = 0 if m_prop == "id" else (
                0 if m_prop == "eventId" and not m_props.get("id") else
                0 if m_prop == "url" and not m_props.get("id") and not m_props.get("eventId") else 1
            )
            rank_key = (arm_rank.get(m_arm, len(arm_order)), sec, other_gid_int)
        else:
            rank_key = (len(arm_order), 1, other_gid_int)
        prev_win = winning_neighbor.get(oid)
        if prev_win is None or rank_key < prev_win[0]:
            winning_neighbor[oid] = (rank_key, other_gid_int, m_node, m_labels, m_props, m_meta)
        eligible_hops.append({
            "hop": hop,
            "oid": oid,
            "other_gid": other_gid_int,
            "pred": pred,
        })

    for oid, (_rk, _wgid, m_node, m_labels, m_props, _m_meta) in winning_neighbor.items():
        neighbors_all[oid] = m_node
        w_pin = _pin_for_node(m_labels, m_props, _wgid)
        if w_pin is not None:
            node_pins[oid] = w_pin

    for item in eligible_hops:
        oid = item["oid"]
        win = winning_neighbor[oid]
        if item["other_gid"] != win[1]:
            continue
        hop = item["hop"]
        pred = item["pred"]
        _rk, _wgid, m_node, m_labels, m_props, m_meta = win
        from_meta = focal_meta if hop["from_id"] == canonical_id else m_meta
        to_meta = m_meta if hop["to_id"] == m_node["id"] else focal_meta
        to_layer = m_node["layer"] if hop["to_id"] == m_node["id"] else focal_node["layer"]
        cls_info = _classify_model_edge(
            predicate=pred,
            mechanism=hop["mechanism"],
            direction=hop["direction"],
            qualifier=hop["qualifier"],
            from_meta=from_meta,
            to_meta=to_meta,
            to_layer=to_layer,
            catalog=catalog,
            registry=registry,
        )
        role = cls_info["visual_role"]

        if m_node["canonical_kind"] == "core:goal" or "core:goal" in m_meta["ancestors"]:
            linked_goals[oid] = {
                "id": oid,
                "title": m_node["title"],
                "kind_label": m_node["kind_label"],
                "belief_label": m_node["belief_label"],
                "status": m_node["status"],
            }
        if "Event" in m_labels and names_a_decision(m_props.get("eventKind")) and oid not in linked_decisions:
            sel_cnt = _visible_selected_count(
                g, oid, visibility, decision_pin=node_pins.get(oid)
            )
            linked_decisions[oid] = {
                "decision_id": oid,
                "title": m_node["title"],
                "is_finished": is_decision_finished(m_props.get("endedAt")),
                "is_concluded": is_decision_concluded(m_props.get("endedAt"), sel_cnt),
                "selected_count": sel_cnt,
            }

        if role == "stewardship" and focal_meta["family"] != "actor" and hop["to_id"] == oid:
            stewardship_only_ids.add(oid)
            if oid not in seen_owner_ids:
                seen_owner_ids.add(oid)
                focal_owners.append({
                    "id": oid,
                    "title": m_node["title"],
                    "kind_label": m_node["kind_label"],
                    "predicate": pred,
                    "display_label": cls_info["display_label"],
                })
        else:
            non_stewardship_ids.add(oid)

        candidate_roles.setdefault(oid, set()).add(role)
        prio = _ROLE_PRIORITY.get(role, 5)
        prev = candidate_priority.get(oid)
        if prev is None or prio < prev[0]:
            candidate_priority[oid] = (prio, role)

    focal_node["owners"] = focal_owners[:5]
    # Keep Subjects in owner chips only unless they also hold non-stewardship links or are explicitly filtered
    eligible_ids = [
        nid
        for nid in neighbors_all
        if nid in non_stewardship_ids or (kind_filter is not None and neighbors_all[nid]["canonical_kind"] in kind_filter)
    ]
    if role_filter is not None:
        eligible_ids = [nid for nid in eligible_ids if candidate_roles.get(nid, set()) & role_filter]
    if kind_filter is not None:
        eligible_ids = [nid for nid in eligible_ids if neighbors_all[nid]["canonical_kind"] in kind_filter]

    # Round-robin selection by kind bucket so one populous kind (e.g. 80 issues) never starves others
    by_kind_bucket: dict[str, list[str]] = {}
    for nid in eligible_ids:
        kslug = neighbors_all[nid]["canonical_kind"]
        by_kind_bucket.setdefault(kslug, []).append(nid)
    for ids_list in by_kind_bucket.values():
        ids_list.sort(
            key=lambda nid: (
                candidate_priority.get(nid, (5, "related"))[0],
                (neighbors_all[nid].get("title") or "").lower(),
                nid,
            )
        )
    ordered_kinds = sorted(
        by_kind_bucket.keys(),
        key=lambda kslug: (
            min(candidate_priority.get(nid, (5, "related"))[0] for nid in by_kind_bucket[kslug]),
            len(by_kind_bucket[kslug]),
            kslug,
        ),
    )

    selected_ids: list[str] = []
    idx_by_kind = {k: 0 for k in ordered_kinds}
    while len(selected_ids) < cap:
        progressed = False
        for kslug in ordered_kinds:
            pos = idx_by_kind[kslug]
            ids_list = by_kind_bucket[kslug]
            if pos < len(ids_list):
                selected_ids.append(ids_list[pos])
                idx_by_kind[kslug] = pos + 1
                progressed = True
                if len(selected_ids) >= cap:
                    break
        if not progressed:
            break

    selected_set = set(selected_ids)
    visible_nodes = [neighbors_all[nid] for nid in selected_ids]
    pinned_selected_ids = [nid for nid in selected_ids if nid in node_pins]
    owners_map = _collect_owners_for_entities(
        g, pinned_selected_ids, caches=caches, registry=registry, meta_cache=meta_cache,
        catalog=catalog, include_drafts=include_drafts, visibility=visibility,
        layer_groups=_group_ids_by_layer([
            (nid, [neighbors_all[nid].get("layer") or "Object"])
            for nid in pinned_selected_ids
        ]),
        pinned_nodes=node_pins,
    )
    for n in visible_nodes:
        n["owners"] = owners_map.get(n["id"], [])[:3]

    expand_buckets: list[dict[str, Any]] = []
    for kslug in ordered_kinds:
        ids_list = by_kind_bucket[kslug]
        shown = sum(1 for nid in ids_list if nid in selected_set)
        sample = neighbors_all[ids_list[0]]
        primary_role = candidate_priority.get(ids_list[0], (5, "related"))[1]
        expand_buckets.append({
            "canonical_kind": kslug,
            "kind_label": sample["kind_label"],
            "family": sample["family"],
            "visual_role": primary_role,
            "total": len(ids_list),
            "shown": shown,
            "remaining": len(ids_list) - shown,
        })

    all_visible_map: dict[str, Mapping[str, Any]] = {
        canonical_id: focal_node,
        **{n["id"]: n for n in visible_nodes},
    }
    pinned_edge_ids = [nid for nid in all_visible_map if nid in node_pins]
    edges = _collect_model_edges_between(
        g, pinned_edge_ids, all_visible_map,
        caches=caches, registry=registry, meta_cache=meta_cache,
        catalog=catalog, visibility=visibility,
        pinned_nodes=node_pins,
    )
    edges.sort(key=lambda e: (_ROLE_PRIORITY.get(e["visual_role"], 5), e["display_label"], e["id"]))

    return {
        "entity": focal_node,
        "owners": focal_owners[:5],
        "nodes": visible_nodes,
        "edges": edges,
        "expand_buckets": expand_buckets,
        "total_neighbor_count": len(eligible_ids),
        "truncated": len(visible_nodes) < len(eligible_ids),
        "linked_goals": sorted(linked_goals.values(), key=lambda x: x["title"].lower()),
        "linked_decisions": sorted(linked_decisions.values(), key=lambda x: x["title"].lower()),
    }


def _work_kinds_for_registry(registry: Any) -> set[str]:
    """Collect Work/Execution object kinds dynamically from registry + declared_hierarchy."""
    key = id(registry)
    with _WORK_KINDS_LOCK:
        hit = _WORK_KINDS_CACHE.get(key)
    if hit is not None and hit[1] is registry:
        return set(hit[0])
    kinds = _expand_filter_kinds(
        registry,
        (
            "core:WorkItem",
            "core:Project",
            "dev:epic",
            "dev:issue",
            "pm:issue",
            "pm:card",
            "dev:theme",
            "marketing:campaign",
            "pm:sprint",
        ),
        _FALLBACK_WORK_KINDS,
    )
    if registry is not None:
        try:
            hier = declared_hierarchy(registry)
        except Exception:
            hier = ()
        for item in hier or ():
            for k in (item.from_kind, item.to_kind):
                if not isinstance(k, str) or not k:
                    continue
                bare = k.split(":", 1)[-1].lower()
                if bare in _EXECUTION_BARE_KINDS or bare in ("theme", "initiative", "milestone"):
                    kinds.add(k)
                    kinds.add(bare)
                    with contextlib.suppress(Exception):
                        kinds |= set(registry.read_filter_kinds(k))
    with _WORK_KINDS_LOCK:
        if len(_WORK_KINDS_CACHE) >= _CACHE_MAX:
            _WORK_KINDS_CACHE.clear()
        _WORK_KINDS_CACHE[key] = (frozenset(kinds), registry)
    return kinds


def _work_hierarchy_predicates(
    registry: Any,
    *,
    group_by: str = "goal",
) -> tuple[set[str], set[str]]:
    """Return ``(structural_out, structural_in)`` consuming ``declared_hierarchy(registry)``."""
    structural_out, structural_in = _allowed_cascade_predicates(registry)
    structural_out.add("contains")
    structural_out.add("partOfSprint")
    structural_in.add("partOfSprint")
    if group_by == "feature":
        structural_in.add("realises")
    return structural_out, structural_in


def _batch_work_children(
    g: Any,
    parent_ids: Sequence[str],
    *,
    structural_out: set[str],
    structural_in: set[str],
    registry: Any = None,
    caches: tuple[Any, ...] = (),
    visibility: ReadVisibilityPolicy | None = None,
    parent_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Batch-fetch 1-level structural children for ``parent_ids`` via ``ro_query``."""
    ids = [pid for pid in dict.fromkeys(parent_ids) if isinstance(pid, str) and pid]
    if not ids:
        return {}
    by_parent: dict[str, list[dict[str, Any]]] = {pid: [] for pid in ids}
    seen_pairs: set[tuple[str, str]] = set()
    work_kinds = _work_kinds_for_registry(registry)

    def _record(
        pid: str,
        cid: str,
        clbls: Sequence[Any],
        cprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        cgid: int | None = None,
    ) -> None:
        if not pid or not cid or pid == cid:
            return
        if (pid, cid) in seen_pairs:
            return
        props_dict = dict(cprops or {})
        if is_operator_node(props_dict) or _is_work_retracted(props_dict):
            return
        # Only work/execution kinds belong in the cascade; structural links also
        # reach decisions, specs, options and other non-work entities.
        child_kind = props_dict.get("objectKind") or props_dict.get("pointKind")
        if not isinstance(child_kind, str) or child_kind not in work_kinds:
            return
        seen_pairs.add((pid, cid))
        by_parent.setdefault(pid, []).append({
            "child_id": cid,
            "child_gid": int(cgid) if cgid is not None else None,
            "child_labels": list(clbls or []),
            "child_props": props_dict,
            "predicate": pred,
            "direction": direction or "->",
            "display_label": _edge_display_label(pred, direction=direction, registry=registry),
        })

    child_props_map = _entity_scalar_map(
        "c", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    groups: dict[str, list[str]] = {}
    if parent_groups is not None:
        for label, vals in parent_groups.items():
            if label not in _INDEXED_ENTITY_LAYER_LABELS:
                continue
            clean = [str(v) for v in vals if isinstance(v, str) and v]
            if clean:
                groups[label] = clean
    # Pin every requested parent to the one canonical eligible node it resolves
    # to, so a shared url cannot blend a second node's children into its edges.
    pins: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if groups:
        # Scope resolution to each id's own label group, but keep at most ONE
        # pin per pid so a cross-label collision cannot blend two parents.
        seen_pids: set[str] = set()
        for label in _INDEXED_ENTITY_LAYER_LABELS:
            vals = groups.get(label)
            if not vals:
                continue
            for arm, pairs in _resolve_entity_pins(
                g, vals, labels=(label,), pinned_nodes=pinned_nodes
            ).items():
                kept = [p for p in pairs if p["pid"] not in seen_pids]
                for p in kept:
                    seen_pids.add(str(p["pid"]))
                if kept:
                    pins.setdefault(arm, []).extend(kept)
    else:
        pins = _resolve_entity_pins(g, ids, pinned_nodes=pinned_nodes)
    if not pins:
        return by_parent
    work_params: dict[str, Any] = {}
    cycle_kinds = _planning_cycle_kinds_for_registry(registry)

    def _valid_part_of_sprint(
        pkind: Any,
        plbls: Sequence[Any],
        cprops_d: Mapping[str, Any],
        clbls_s: Sequence[Any],
    ) -> bool:
        return _is_planning_cycle_node(
            {"objectKind": pkind}, plbls, cycle_kinds
        ) and not _is_planning_cycle_node(cprops_d, clbls_s, cycle_kinds)

    def _arms(body: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms(
                "p", pins, "pid", [body], params=work_params, prefix="wpins",
            )
        )

    # 1. Direct incoming: (child)-[r]->(parent) for addresses / partOf / partOfSprint / realises
    in_rows = g.ro_query(
        _arms(
            "MATCH (c)-[r]->(p) "
            f"WHERE type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
            "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
            "RETURN pid AS pid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{child_props_map} AS cprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, id(c) AS cgid, "
            "p.objectKind AS pkind, labels(p) AS plbls",
        ),
        params=work_params,
    ).result_set
    for pid, cid, clbls, cprops, pred, direction, cgid, pkind, plbls in in_rows or ():
        cprops_dict = dict(cprops or {})
        cid_eff = _entity_id_of(cprops_dict) or (str(cid) if isinstance(cid, str) and cid else "")
        if not pid or not cid_eff or is_neutral_direction(direction):
            continue
        if pred not in structural_in:
            continue
        if pred == "partOfSprint" and not _valid_part_of_sprint(pkind, plbls, cprops_dict, clbls):
            continue
        if not _admit_edge(visibility, cid_eff, pid):
            continue
        _record(str(pid), cid_eff, clbls, cprops_dict, str(pred), direction, int(cgid) if cgid is not None else None)

    # 2. Direct outgoing: (parent)-[r]->(child) for hasPart / decomposesInto / contains / dependsOn / partOfSprint
    out_rows = g.ro_query(
        _arms(
            "MATCH (p)-[r]->(c) "
            f"WHERE type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
            "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
            "RETURN pid AS pid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{child_props_map} AS cprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, id(c) AS cgid, "
            "p.objectKind AS pkind, labels(p) AS plbls",
        ),
        params=work_params,
    ).result_set
    for pid, cid, clbls, cprops, pred, direction, cgid, pkind, plbls in out_rows or ():
        cprops_dict = dict(cprops or {})
        cid_eff = _entity_id_of(cprops_dict) or (str(cid) if isinstance(cid, str) and cid else "")
        if not pid or not cid_eff or is_neutral_direction(direction):
            continue
        if pred not in structural_out:
            continue
        if pred == "partOfSprint" and not _valid_part_of_sprint(pkind, plbls, cprops_dict, clbls):
            continue
        if not _admit_edge(visibility, pid, cid_eff):
            continue
        _record(str(pid), cid_eff, clbls, cprops_dict, str(pred), direction, int(cgid) if cgid is not None else None)

    # 3. Operator-mediated incoming: (child)-[:INPUT {idx:0}]->(op)-[r]->(parent)
    op_in_rows = g.ro_query(
        _arms(
            "MATCH (c)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(p) "
            f"WHERE {_live_stewardship_op_pred('op')} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
            "AND r.idx >= 1 AND c <> p "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
            "RETURN pid AS pid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{child_props_map} AS cprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction, '->') AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, id(c) AS cgid, "
            "op.op_type AS op_type, op.label AS op_label, op.semantics AS op_sem, "
            "p.objectKind AS pkind, labels(p) AS plbls",
        ),
        params=work_params,
    ).result_set
    for pid, cid, clbls, cprops, pred, direction, op_keys, cgid, op_type, op_label, op_sem, pkind, plbls in op_in_rows or ():
        cprops_dict = dict(cprops or {})
        cid_eff = _entity_id_of(cprops_dict) or (str(cid) if isinstance(cid, str) and cid else "")
        if not pid or not cid_eff or is_neutral_direction(direction):
            continue
        sem_pred = _work_child_operator_pred(
            op_type,
            op_label,
            op_sem,
            str(pred),
            is_incoming=True,
            allowed_preds=structural_in,
        )
        if sem_pred is None:
            continue
        if (sem_pred == "partOfSprint" or op_label == "partOfSprint") and not _valid_part_of_sprint(
            pkind, plbls, cprops_dict, clbls
        ):
            continue
        op_id = _entity_id_of(dict(op_keys or {}))
        if not _admit_edge(visibility, cid_eff, pid, operator_id=op_id, require_operator_id=True):
            continue
        _record(str(pid), cid_eff, clbls, cprops_dict, sem_pred, direction, int(cgid) if cgid is not None else None)

    # 4. Operator-mediated outgoing: (parent)-[:INPUT {idx:0}]->(op)-[r]->(child)
    op_out_rows = g.ro_query(
        _arms(
            "MATCH (p)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c) "
            f"WHERE {_live_stewardship_op_pred('op')} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
            "AND r.idx >= 1 AND p <> c "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
            "RETURN pid AS pid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{child_props_map} AS cprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction, '->') AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, id(c) AS cgid, "
            "op.op_type AS op_type, op.label AS op_label, op.semantics AS op_sem, "
            "p.objectKind AS pkind, labels(p) AS plbls",
        ),
        params=work_params,
    ).result_set
    for pid, cid, clbls, cprops, pred, direction, op_keys, cgid, op_type, op_label, op_sem, pkind, plbls in op_out_rows or ():
        cprops_dict = dict(cprops or {})
        cid_eff = _entity_id_of(cprops_dict) or (str(cid) if isinstance(cid, str) and cid else "")
        if not pid or not cid_eff or is_neutral_direction(direction):
            continue
        sem_pred = _work_child_operator_pred(
            op_type,
            op_label,
            op_sem,
            str(pred),
            is_incoming=False,
            allowed_preds=structural_out,
        )
        if sem_pred is None:
            continue
        if (sem_pred == "partOfSprint" or op_label == "partOfSprint") and not _valid_part_of_sprint(
            pkind, plbls, cprops_dict, clbls
        ):
            continue
        op_id = _entity_id_of(dict(op_keys or {}))
        if not _admit_edge(visibility, pid, cid_eff, operator_id=op_id, require_operator_id=True):
            continue
        _record(str(pid), cid_eff, clbls, cprops_dict, sem_pred, direction, int(cgid) if cgid is not None else None)

    return by_parent


def _summarize_work_progress(raw_children: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Compute Work progress counts (done/active/draft/total) independent of Goal.goalState."""
    done = 0
    draft = 0
    active = 0
    for rec in raw_children:
        props = rec.get("child_props") or {}
        if _is_work_retracted(props):
            continue
        if _is_work_done(props):
            done += 1
        elif status_as_reported(props.get("status")) == "draft":
            draft += 1
        else:
            active += 1
    return {
        "done": done,
        "active": active,
        "draft": draft,
        "total": done + active + draft,
    }


def _child_passes_lifecycle(
    props: Mapping[str, Any],
    *,
    include_drafts: bool,
    include_completed: bool,
) -> bool:
    if _is_work_retracted(props):
        return False
    if _is_work_done(props):
        return include_completed
    if status_as_reported(props.get("status")) == "draft":
        return include_drafts
    return True


_ASCII_WS = " \t\r\n"
_DATE_ONLY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ISO_TEMPORAL_RE = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"(?:[Tt ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?"
    r"(Z|z|([+-])([0-9]{2}):?([0-9]{2}))?)?$"
)
_FALLBACK_PLANNING_CYCLE_KINDS: frozenset[str] = frozenset({
    "product-strategy:planningCycle",
    "planningCycle",
    "pm:sprint",
    "sprint",
})
_CYCLE_LINK_EXCLUDED_PREDS: frozenset[str] = frozenset({"blocks", "dependsOn"})
_DEPENDENCY_PREDS: frozenset[str] = frozenset({"blocks", "dependsOn"})
_DELEGATION_PREDS: frozenset[str] = frozenset({
    "reportsTo",
    "managedBy",
    "ownedBy",
    "memberOf",
    "holdsRole",
    "actsFor",
})
_AGENT_SUBJECT_KINDS: tuple[str, ...] = ("agent", "core:agent")


def _planning_cycle_kinds_for_registry(registry: Any) -> set[str]:
    return _expand_filter_kinds(
        registry,
        ("product-strategy:planningCycle", "pm:sprint"),
        _FALLBACK_PLANNING_CYCLE_KINDS,
    )


def _is_planning_cycle_node(
    props: Mapping[str, Any],
    labels: Sequence[Any] | None,
    cycle_kinds: set[str],
) -> bool:
    return props.get("objectKind") in cycle_kinds or any(
        str(lbl) in cycle_kinds for lbl in (labels or ())
    )


_MAX_UTC_DT = datetime.max.replace(tzinfo=UTC)


def _clean_temporal_str(val: object) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip(_ASCII_WS)
    return s or None


def _parse_temporal_bound(val: object, *, is_end: bool) -> datetime | None:
    s = _clean_temporal_str(val)
    if s is None:
        return None
    m = _ISO_TEMPORAL_RE.match(s)
    if m is None:
        return None
    try:
        year = int(m.group(1))
        month = int(m.group(2))
        day = int(m.group(3))
        if not (1 <= year <= 9999):
            return None
        if m.group(4) is None:
            if is_end:
                return datetime(year, month, day, 23, 59, 59, 999999, tzinfo=UTC)
            return datetime(year, month, day, 0, 0, 0, 0, tzinfo=UTC)
        hour = int(m.group(4))
        minute = int(m.group(5))
        second = int(m.group(6)) if m.group(6) is not None else 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            return None
        frac = m.group(7)
        microsecond = int(frac[:6].ljust(6, "0")) if frac is not None else 0
        tz_token = m.group(8)
        if tz_token is None or tz_token in ("Z", "z"):
            return datetime(year, month, day, hour, minute, second, microsecond, tzinfo=UTC)
        sign = 1 if m.group(9) == "+" else -1
        tz_h = int(m.group(10))
        tz_m = int(m.group(11))
        if not (0 <= tz_h <= 23 and 0 <= tz_m <= 59):
            return None
        offset = timedelta(hours=tz_h, minutes=tz_m) * sign
        dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=timezone(offset))
        utc_dt = dt.astimezone(UTC)
        if not (1 <= utc_dt.year <= 9999):
            return None
        return utc_dt
    except (ValueError, TypeError, OverflowError):
        return None


def _valid_temporal_bound(
    val: object, *, is_end: bool
) -> tuple[str | None, datetime | None]:
    s = _clean_temporal_str(val)
    if s is None:
        return None, None
    dt = _parse_temporal_bound(s, is_end=is_end)
    if dt is None:
        return None, None
    return s, dt


def _temporal_sort_key(val: object, *, is_end: bool) -> tuple[int, datetime]:
    dt = _parse_temporal_bound(val, is_end=is_end)
    if dt is None:
        return (1, _MAX_UTC_DT)
    return (0, dt)


def _effective_temporal_bounds_raw(
    props: Mapping[str, Any],
    labels: Sequence[str],
) -> tuple[str | None, datetime | None, str | None, datetime | None]:
    if "Event" in labels:
        start_str, start_dt = _valid_temporal_bound(props.get("startedAt"), is_end=False)
        if start_str is None:
            start_str, start_dt = _valid_temporal_bound(props.get("validFrom"), is_end=False)
        end_str, end_dt = _valid_temporal_bound(props.get("endedAt"), is_end=True)
        if end_str is None:
            end_str, end_dt = _valid_temporal_bound(props.get("validTo"), is_end=True)
    else:
        start_str, start_dt = _valid_temporal_bound(props.get("validFrom"), is_end=False)
        end_str, end_dt = _valid_temporal_bound(props.get("validTo"), is_end=True)
    return start_str, start_dt, end_str, end_dt


def _node_own_temporal_bounds(
    props: Mapping[str, Any],
    labels: Sequence[str],
) -> tuple[str | None, str | None]:
    start, start_dt, end, end_dt = _effective_temporal_bounds_raw(props, labels)
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        return None, None
    return start, end


def _build_work_schedule(
    props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    planning_cycle: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    own_from_raw, own_to_raw = _node_own_temporal_bounds(props, labels)
    own_from, own_start_dt = _valid_temporal_bound(own_from_raw, is_end=False)
    own_to, own_end_dt = _valid_temporal_bound(own_to_raw, is_end=True)
    if own_start_dt is not None and own_end_dt is not None and own_start_dt > own_end_dt:
        own_from = own_to = None
        own_start_dt = own_end_dt = None
    cycle_summary: dict[str, Any] | None = None
    cycle_from: str | None = None
    cycle_to: str | None = None
    cyc_start_dt: datetime | None = None
    cyc_end_dt: datetime | None = None
    if planning_cycle is not None:
        cycle_from, cyc_start_dt = _valid_temporal_bound(
            planning_cycle.get("valid_from"), is_end=False
        )
        cycle_to, cyc_end_dt = _valid_temporal_bound(
            planning_cycle.get("valid_to"), is_end=True
        )
        if cyc_start_dt is not None and cyc_end_dt is not None and cyc_start_dt > cyc_end_dt:
            cycle_from = cycle_to = None
            cyc_start_dt = cyc_end_dt = None
        cycle_summary = {
            "id": planning_cycle.get("id"),
            "title": planning_cycle.get("title"),
            "kind": planning_cycle.get("kind"),
            "kind_label": planning_cycle.get("kind_label"),
            "valid_from": cycle_from,
            "valid_to": cycle_to,
        }
    eff_from = own_from
    if eff_from is None and cycle_from is not None and (
        own_end_dt is None or cyc_start_dt is None or cyc_start_dt <= own_end_dt
    ):
        eff_from = cycle_from
    eff_to = own_to
    if eff_to is None and cycle_to is not None and (
        own_start_dt is None or cyc_end_dt is None or own_start_dt <= cyc_end_dt
    ):
        eff_to = cycle_to
    eff_start_dt = _parse_temporal_bound(eff_from, is_end=False)
    eff_end_dt = _parse_temporal_bound(eff_to, is_end=True)
    if eff_start_dt is not None and eff_end_dt is not None and eff_start_dt > eff_end_dt:
        eff_from = eff_to = None
    if eff_from is None and eff_to is None:
        source = "unscheduled"
    elif own_from or own_to:
        source = "explicit"
    else:
        source = "cycle_inherited"

    drift_advisory: dict[str, Any] | None = None
    if cycle_summary is not None:
        reasons: list[str] = []
        if own_start_dt is not None and cyc_start_dt is not None and own_start_dt < cyc_start_dt:
            reasons.append(
                f"starts before planning cycle '{cycle_summary['title']}' ({cycle_from})"
            )
        elif own_start_dt is not None and cyc_end_dt is not None and own_start_dt > cyc_end_dt:
            reasons.append(
                f"starts after planning cycle '{cycle_summary['title']}' ends ({cycle_to})"
            )
        if own_end_dt is not None and cyc_end_dt is not None and own_end_dt > cyc_end_dt:
            reasons.append(
                f"ends after planning cycle '{cycle_summary['title']}' ({cycle_to})"
            )
        elif own_end_dt is not None and cyc_start_dt is not None and own_end_dt < cyc_start_dt:
            reasons.append(
                f"ends before planning cycle '{cycle_summary['title']}' starts ({cycle_from})"
            )
        if reasons:
            drift_advisory = {
                "code": "outside_planning_cycle",
                "advisory": True,
                "message": "Override window " + " and ".join(reasons) + ".",
                "cycle_id": cycle_summary["id"],
                "cycle_title": cycle_summary["title"],
                "cycle_valid_from": cycle_from,
                "cycle_valid_to": cycle_to,
            }
    return {
        "valid_from": eff_from,
        "valid_to": eff_to,
        "own_valid_from": own_from,
        "own_valid_to": own_to,
        "source": source,
        "is_scheduled": bool(eff_from or eff_to),
        "planning_cycle": cycle_summary,
        "drift_advisory": drift_advisory,
    }


def _live_op_lifecycle_pred(alias: str = "op") -> str:
    """Canonical live non-draft, non-terminal, non-outdated, non-closed operator filter."""
    return (
        f"{_live_only(f'{alias}.status')} "
        f"AND coalesce({alias}.outdated, false) = false "
        f"AND coalesce({alias}.isClosed, false) = false "
        f"AND toLower(coalesce({alias}.pipelineSlot, '')) <> 'terminal'"
    )


def _live_coherence_op_pred(alias: str = "op") -> str:
    """Canonical live-coherence operator filter shared by coherence-only arms."""
    return f"{alias}.op_type = 'coherence' AND {_live_op_lifecycle_pred(alias)}"


def _live_stewardship_op_pred(alias: str = "op") -> str:
    """Live non-contradiction operator filter for ownership, delegation, and focus arms (`coherence` or `IMPL`)."""
    return f"{alias}.op_type IN ['coherence', 'IMPL'] AND {_live_op_lifecycle_pred(alias)}"


def _cycle_operator_pred(
    op_label: object, op_sem: object, *, entity_is_source: bool
) -> str | None:
    """Containment predicate for an operator-mediated cycle link (#16870), else None.

    Semantics wins when stored; the label is only the legacy fallback.
    """
    if entity_is_source:
        # entity --partOf/partOfSprint--> cycle (never inverted hasPart)
        if not (isinstance(op_label, str) and op_label in ("partOf", "partOfSprint")):
            return None
        if not operator_semantics_matches(
            op_sem,
            wanted="hasPart",
            stored_label=op_label,
            fallback_labels=("partOf", "partOfSprint"),
        ):
            return None
        return op_label
    # cycle --hasPart/decomposesInto/partOfSprint--> entity (never inverted partOf)
    if isinstance(op_label, str) and op_label == "partOf":
        return None
    if not operator_semantics_matches(
        op_sem,
        wanted="hasPart",
        stored_label=op_label,
        fallback_labels=("hasPart", "decomposesInto", "partOfSprint"),
    ):
        return None
    return "hasPart"


def _dep_operator_pred(op_label: object, op_sem: object, raw_pred: str) -> str | None:
    """Dependency predicate resolved through the operator's semantics (#17125), else None."""
    if not operator_semantics_matches(
        op_sem,
        wanted="dependsOn",
        stored_label=op_label,
        fallback_labels=("blocks", "dependsOn"),
    ):
        return None
    return raw_pred if raw_pred in _DEPENDENCY_PREDS else "dependsOn"


def _stewardship_operator_pred(
    op_label: object, op_sem: object, raw_pred: str
) -> str | None:
    """Resolve an ownership/stewardship operator via stored semantics first."""
    if op_sem is None or op_sem == "":
        lbl = op_label if isinstance(op_label, str) and op_label else raw_pred
        return raw_pred if lbl in _STEWARDSHIP_PREDS else None
    for wanted in ("ownedBy", "managedBy", "authoredBy"):
        if operator_semantics_matches(op_sem, wanted=wanted):
            return raw_pred if raw_pred in _STEWARDSHIP_PREDS else wanted
    return None


def _delegation_operator_pred(
    op_label: object, op_sem: object, raw_pred: str
) -> str | None:
    """Resolve a delegated-agent operator via stored semantics first."""
    if op_sem is None or op_sem == "":
        lbl = op_label if isinstance(op_label, str) and op_label else raw_pred
        return raw_pred if lbl in _DELEGATION_PREDS else None
    for wanted in ("managedBy", "ownedBy"):
        if operator_semantics_matches(op_sem, wanted=wanted):
            return raw_pred if raw_pred in _DELEGATION_PREDS else "managedBy"
    return None


def _work_child_operator_pred(
    op_type: object,
    op_label: object,
    op_sem: object,
    raw_pred: str,
    *,
    is_incoming: bool,
    allowed_preds: set[str],
) -> str | None:
    """Validate structural child operator mechanism + stored semantics."""
    if not isinstance(op_type, str) or op_type not in ("coherence", "IMPL"):
        return None
    if is_incoming:
        if op_type == "IMPL":
            if "addresses" in allowed_preds and operator_semantics_matches(
                op_sem,
                wanted="addresses",
                stored_label=op_label,
                fallback_labels=allowed_preds & {"addresses"},
            ):
                return raw_pred if raw_pred in allowed_preds else "addresses"
            prod_fb = allowed_preds & {"produces", "producedBy"}
            if prod_fb and operator_semantics_matches(
                op_sem, wanted="produces", stored_label=op_label, fallback_labels=prod_fb
            ):
                return raw_pred if raw_pred in allowed_preds else "produces"
        if op_type == "coherence":
            part_fb = allowed_preds & {"partOf", "partOfSprint"}
            if (
                part_fb
                and isinstance(op_label, str)
                and op_label in part_fb
                and operator_semantics_matches(
                    op_sem,
                    wanted="hasPart",
                    stored_label=op_label,
                    fallback_labels=part_fb,
                )
            ):
                return op_label
            if "serves" in allowed_preds and operator_semantics_matches(
                op_sem, wanted="serves", stored_label=op_label, fallback_labels=("serves",)
            ):
                return raw_pred if raw_pred in allowed_preds else "serves"
        if "realises" in allowed_preds and operator_semantics_matches(
            op_sem, wanted="realises", stored_label=op_label, fallback_labels=("realises",)
        ):
            return raw_pred if raw_pred in allowed_preds else "realises"
        return None

    # Outgoing: parent -> op -> child
    if op_type == "coherence":
        hp_fb = allowed_preds & {"hasPart", "decomposesInto", "contains", "partOfSprint"}
        if (
            hp_fb
            and not (isinstance(op_label, str) and op_label == "partOf")
            and operator_semantics_matches(
                op_sem, wanted="hasPart", stored_label=op_label, fallback_labels=hp_fb
            )
        ):
            return raw_pred if raw_pred in allowed_preds else "hasPart"
        if (
            "dependsOn" in allowed_preds
            and not (isinstance(op_label, str) and op_label == "blocks")
            and operator_semantics_matches(
                op_sem,
                wanted="dependsOn",
                stored_label=op_label,
                fallback_labels=("dependsOn",),
            )
        ):
            return raw_pred if raw_pred in allowed_preds else "dependsOn"
        if "serves" in allowed_preds and operator_semantics_matches(
            op_sem, wanted="serves", stored_label=op_label, fallback_labels=("serves",)
        ):
            return raw_pred if raw_pred in allowed_preds else "serves"
    if op_type == "IMPL":
        prod_fb = allowed_preds & {"produces", "producedBy"}
        if prod_fb and operator_semantics_matches(
            op_sem, wanted="produces", stored_label=op_label, fallback_labels=prod_fb
        ):
            return raw_pred if raw_pred in allowed_preds else "produces"
    if "realises" in allowed_preds and operator_semantics_matches(
        op_sem, wanted="realises", stored_label=op_label, fallback_labels=("realises",)
    ):
        return raw_pred if raw_pred in allowed_preds else "realises"
    return None


def _collect_planning_cycles_for_entities(
    g: Any,
    entity_ids: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, dict[str, Any]]:
    ids = [eid for eid in dict.fromkeys(entity_ids) if isinstance(eid, str) and eid]
    if not ids:
        return {}
    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups=layer_groups, pinned_nodes=pinned_nodes
    )
    if not pins:
        return {}
    cycle_kinds = sorted(_planning_cycle_kinds_for_registry(registry))
    cycle_map = _entity_scalar_map(
        "c", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    params: dict[str, Any] = {"cycle_kinds": cycle_kinds}

    def _arms(body: str, prefix: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms("e", pins, "eid", [body], params=params, prefix=prefix)
        )

    candidates: dict[str, list[dict[str, Any]]] = {}
    seen_pairs: set[tuple[str, str]] = set()

    def _record(
        eid: str,
        cid: str,
        clbls: Sequence[Any],
        cprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        op_id: str | None,
        *,
        entity_is_source: bool,
        is_operator: bool,
    ) -> None:
        if not eid or is_neutral_direction(direction) or pred in _CYCLE_LINK_EXCLUDED_PREDS:
            return
        # Containment orientation only: cycle --hasPart/partOfSprint--> entity,
        # or entity --partOf/partOfSprint--> cycle. A `related` edge or an
        # inverted `hasPart` never makes a cycle the parent (#16870).
        if entity_is_source:
            if pred not in ("partOf", "partOfSprint"):
                return
        elif pred not in ("hasPart", "partOfSprint"):
            return
        props_dict = dict(cprops or {})
        if is_operator_node(props_dict) or _is_work_retracted(props_dict):
            return
        cid_eff = _entity_id_of(props_dict) or cid
        if not cid_eff or eid == cid_eff:
            return
        if not _admit_node(visibility, cid_eff):
            return
        src_id, dst_id = (eid, cid_eff) if entity_is_source else (cid_eff, eid)
        if not _admit_edge(
            visibility, src_id, dst_id, operator_id=op_id, require_operator_id=is_operator
        ):
            return
        if (eid, cid_eff) in seen_pairs:
            return
        seen_pairs.add((eid, cid_eff))
        lbl_list = list(clbls or ["Object"])
        c_node = _model_project_node(
            props_dict, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        c_from, c_to = _node_own_temporal_bounds(props_dict, lbl_list)
        candidates.setdefault(eid, []).append({
            "id": cid_eff,
            "title": c_node["title"],
            "kind": c_node.get("canonical_kind") or c_node.get("kind"),
            "kind_label": c_node.get("kind_label") or "Planning Cycle",
            "valid_from": c_from,
            "valid_to": c_to,
        })

    c_where = (
        "c.objectKind IN $cycle_kinds "
        "AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
    )
    dir_out = g.ro_query(
        _arms(
            "MATCH (e)-[r]->(c:Object) "
            f"WHERE {c_where} AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "RETURN eid AS eid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{cycle_map} AS cprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys",
            "cyco",
        ),
        params=params,
    ).result_set
    for eid, cid, clbls, cprops, pred, direction, _op_keys in dir_out or ():
        _record(
            str(eid),
            str(cid) if cid is not None else "",
            clbls,
            cprops,
            str(pred),
            direction,
            None,
            entity_is_source=True,
            is_operator=False,
        )

    dir_in = g.ro_query(
        _arms(
            "MATCH (c:Object)-[r]->(e) "
            f"WHERE {c_where} AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "RETURN eid AS eid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{cycle_map} AS cprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys",
            "cyci",
        ),
        params=params,
    ).result_set
    for eid, cid, clbls, cprops, pred, direction, _op_keys in dir_in or ():
        _record(
            str(eid),
            str(cid) if cid is not None else "",
            clbls,
            cprops,
            str(pred),
            direction,
            None,
            entity_is_source=False,
            is_operator=False,
        )

    op_out = g.ro_query(
        _arms(
            "MATCH (e)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c:Object) "
            f"WHERE {c_where} AND r.idx >= 1 AND e <> c "
            f"AND {_live_coherence_op_pred()} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN eid AS eid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{cycle_map} AS cprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction, '->') AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem",
            "cycoo",
        ),
        params=params,
    ).result_set
    for eid, cid, clbls, cprops, _pred, direction, op_keys, op_label, op_sem in op_out or ():
        op_id = _entity_id_of(dict(op_keys or {}))
        sem_pred = _cycle_operator_pred(op_label, op_sem, entity_is_source=True)
        if sem_pred is None:
            continue
        _record(
            str(eid),
            str(cid) if cid is not None else "",
            clbls,
            cprops,
            sem_pred,
            direction,
            op_id,
            entity_is_source=True,
            is_operator=True,
        )

    op_in = g.ro_query(
        _arms(
            "MATCH (c:Object)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(e) "
            f"WHERE {c_where} AND r.idx >= 1 AND e <> c "
            f"AND {_live_coherence_op_pred()} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN eid AS eid, coalesce(c.id, c.eventId, c.url) AS cid, labels(c) AS clbls, "
            f"{cycle_map} AS cprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction, '->') AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem",
            "cycoi",
        ),
        params=params,
    ).result_set
    for eid, cid, clbls, cprops, _pred, direction, op_keys, op_label, op_sem in op_in or ():
        op_id = _entity_id_of(dict(op_keys or {}))
        sem_pred = _cycle_operator_pred(op_label, op_sem, entity_is_source=False)
        if sem_pred is None:
            continue
        _record(
            str(eid),
            str(cid) if cid is not None else "",
            clbls,
            cprops,
            sem_pred,
            direction,
            op_id,
            entity_is_source=False,
            is_operator=True,
        )

    chosen: dict[str, dict[str, Any]] = {}
    for eid, items in candidates.items():
        items.sort(
            key=lambda c: (
                _temporal_sort_key(c["valid_from"], is_end=False),
                _temporal_sort_key(c["valid_to"], is_end=True),
                str(c["id"]),
            )
        )
        chosen[eid] = items[0]
    return chosen


def _collect_work_dependencies(
    g: Any,
    entity_ids: Sequence[str],
    *,
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
    within_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    ids = [eid for eid in dict.fromkeys(entity_ids) if isinstance(eid, str) and eid]
    if not ids:
        return []
    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups=layer_groups, pinned_nodes=pinned_nodes
    )
    if not pins:
        return []
    params: dict[str, Any] = {"dep_preds": sorted(_DEPENDENCY_PREDS)}
    peer_props = "{id: o.id, eventId: o.eventId, url: o.url, status: o.status, outdated: o.outdated, is_operator: o.is_operator, op_type: o.op_type}"

    def _arms(body: str, prefix: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms("e", pins, "eid", [body], params=params, prefix=prefix)
        )

    out_edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def _record(
        eid: str,
        oid: str,
        oprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        op_id: str | None,
        *,
        entity_is_source: bool,
        is_operator: bool,
    ) -> None:
        if pred not in _DEPENDENCY_PREDS:
            return
        op_props = dict(oprops or {})
        if is_operator_node(op_props) or _is_work_retracted(op_props):
            return
        oid_eff = _entity_id_of(op_props) or oid
        if not eid or not oid_eff or eid == oid_eff:
            return
        a_id, b_id = (eid, oid_eff) if entity_is_source else (oid_eff, eid)
        if not _admit_edge(
            visibility, a_id, b_id, operator_id=op_id, require_operator_id=is_operator
        ):
            return
        if is_neutral_direction(direction):
            return
        dir_token = direction.strip() if isinstance(direction, str) else direction
        canon = canonical_direction(dir_token) if dir_token is not None else None
        if canon is None:
            canon = "<-"  # blocks/dependsOn both declare semantics=dependsOn, direction=<-
        fwd, bwd = direction_flows(canon)
        if not (fwd or bwd):
            return
        display_label = "Blocks" if pred == "blocks" else "Depends on"
        pairs: list[tuple[str, str]] = []
        if fwd:
            pairs.append((a_id, b_id))
        if bwd:
            pairs.append((b_id, a_id))
        for blocker_id, blocked_id in pairs:
            if within_ids is not None and (
                blocker_id not in within_ids or blocked_id not in within_ids
            ):
                continue
            key = (blocker_id, blocked_id, pred)
            if key in seen:
                continue
            seen.add(key)
            out_edges.append({
                "from_id": a_id,
                "to_id": b_id,
                "blocker_id": blocker_id,
                "blocked_id": blocked_id,
                "predicate": pred,
                "display_label": display_label,
                "operator_id": op_id,
            })

    o_filter = (
        "coalesce(o.is_operator, false) = false AND o.op_type IS NULL "
        "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
        "AND o <> e "
    )
    dir_out = g.ro_query(
        _arms(
            "MATCH (e)-[r]->(o) "
            f"WHERE {o_filter} AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(r.label, type(r)) IN $dep_preds "
            "RETURN eid AS eid, coalesce(o.id, o.eventId, o.url) AS oid, "
            f"{peer_props} AS oprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys",
            "depo",
        ),
        params=params,
    ).result_set
    for eid, oid, oprops, pred, direction, _op_keys in dir_out or ():
        _record(
            str(eid),
            str(oid) if oid is not None else "",
            oprops,
            str(pred),
            direction,
            None,
            entity_is_source=True,
            is_operator=False,
        )

    dir_in = g.ro_query(
        _arms(
            "MATCH (o)-[r]->(e) "
            f"WHERE {o_filter} AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(r.label, type(r)) IN $dep_preds "
            "RETURN eid AS eid, coalesce(o.id, o.eventId, o.url) AS oid, "
            f"{peer_props} AS oprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys",
            "depi",
        ),
        params=params,
    ).result_set
    for eid, oid, oprops, pred, direction, _op_keys in dir_in or ():
        _record(
            str(eid),
            str(oid) if oid is not None else "",
            oprops,
            str(pred),
            direction,
            None,
            entity_is_source=False,
            is_operator=False,
        )

    op_out = g.ro_query(
        _arms(
            "MATCH (e)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(o) "
            f"WHERE {o_filter} AND r.idx >= 1 "
            f"AND {_live_coherence_op_pred()} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN eid AS eid, coalesce(o.id, o.eventId, o.url) AS oid, "
            f"{peer_props} AS oprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction) AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem",
            "depoo",
        ),
        params=params,
    ).result_set
    for eid, oid, oprops, pred, direction, op_keys, op_label, op_sem in op_out or ():
        op_id = _entity_id_of(dict(op_keys or {}))
        sem_pred = _dep_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        _record(
            str(eid),
            str(oid) if oid is not None else "",
            oprops,
            sem_pred,
            direction,
            op_id,
            entity_is_source=True,
            is_operator=True,
        )

    op_in = g.ro_query(
        _arms(
            "MATCH (o)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(e) "
            f"WHERE {o_filter} AND r.idx >= 1 "
            f"AND {_live_coherence_op_pred()} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN eid AS eid, coalesce(o.id, o.eventId, o.url) AS oid, "
            f"{peer_props} AS oprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction) AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem",
            "depoi",
        ),
        params=params,
    ).result_set
    for eid, oid, oprops, pred, direction, op_keys, op_label, op_sem in op_in or ():
        op_id = _entity_id_of(dict(op_keys or {}))
        sem_pred = _dep_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        _record(
            str(eid),
            str(oid) if oid is not None else "",
            oprops,
            sem_pred,
            direction,
            op_id,
            entity_is_source=False,
            is_operator=True,
        )

    out_edges.sort(key=lambda e: (e["blocker_id"], e["blocked_id"], e["predicate"]))
    return out_edges


def _collect_delegated_agents_for_owners(
    g: Any,
    owner_ids: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    include_drafts: bool,
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    ids = [oid for oid in dict.fromkeys(owner_ids) if isinstance(oid, str) and oid]
    if not ids:
        return {}
    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups=layer_groups, pinned_nodes=pinned_nodes
    )
    if not pins:
        return {}
    agent_map = _entity_scalar_map(
        "a", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    params: dict[str, Any] = {
        "agent_kinds": list(_AGENT_SUBJECT_KINDS),
        "del_preds": sorted(_DELEGATION_PREDS),
    }

    def _arms(body: str, prefix: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms("s", pins, "sid", [body], params=params, prefix=prefix)
        )

    out: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    a_where = (
        "a.subjectKind IN $agent_kinds "
        "AND coalesce(a.is_operator, false) = false AND a.op_type IS NULL "
        "AND NOT a:Concept AND NOT a:ConceptScheme AND NOT a:Tag AND NOT a:GraphEvent "
        "AND a <> s "
    )

    def _record(
        sid: str,
        aid: str,
        albls: Sequence[Any],
        aprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        op_id: str | None,
        *,
        is_operator: bool,
    ) -> None:
        if not sid or is_neutral_direction(direction) or pred not in _DELEGATION_PREDS:
            return
        props_dict = dict(aprops or {})
        if is_operator_node(props_dict) or _is_work_retracted(props_dict):
            return
        aid_eff = _entity_id_of(props_dict) or aid
        if not aid_eff or sid == aid_eff:
            return
        if not _admit_edge(
            visibility, aid_eff, sid, operator_id=op_id, require_operator_id=is_operator
        ):
            return
        if (sid, aid_eff) in seen:
            return
        a_node = _model_project_node(
            props_dict, list(albls or ["Subject"]), caches=caches, registry=registry, meta_cache=meta_cache
        )
        if a_node["is_terminal"] or (not include_drafts and a_node["is_draft"]):
            return
        seen.add((sid, aid_eff))
        out.setdefault(sid, []).append({
            "id": aid_eff,
            "title": a_node["title"],
            "kind_label": a_node.get("kind_label") or "Agent",
            "predicate": pred,
        })

    dir_rows = g.ro_query(
        _arms(
            "MATCH (a:Subject)-[r]->(s) "
            f"WHERE {a_where} AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(r.label, type(r)) IN $del_preds "
            "RETURN sid AS sid, coalesce(a.id, a.eventId, a.url) AS aid, labels(a) AS albls, "
            f"{agent_map} AS aprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, null AS op_keys",
            "dgd",
        ),
        params=params,
    ).result_set
    for sid, aid, albls, aprops, pred, direction, _op_keys in dir_rows or ():
        _record(
            str(sid),
            str(aid) if aid is not None else "",
            albls,
            aprops,
            str(pred),
            direction,
            None,
            is_operator=False,
        )

    op_rows = g.ro_query(
        _arms(
            "MATCH (a:Subject)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(s) "
            f"WHERE {a_where} AND r.idx >= 1 "
            f"AND {_live_stewardship_op_pred()} "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN sid AS sid, coalesce(a.id, a.eventId, a.url) AS aid, labels(a) AS albls, "
            f"{agent_map} AS aprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction, '->') AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, "
            "op.label AS op_label, op.semantics AS op_sem",
            "dgo",
        ),
        params=params,
    ).result_set
    for sid, aid, albls, aprops, pred, direction, op_keys, op_label, op_sem in op_rows or ():
        sem_pred = _delegation_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        op_id = _entity_id_of(dict(op_keys or {}))
        _record(
            str(sid),
            str(aid) if aid is not None else "",
            albls,
            aprops,
            sem_pred,
            direction,
            op_id,
            is_operator=True,
        )

    for items in out.values():
        items.sort(key=lambda a: (str(a["title"]).lower(), str(a["id"])))
    return out


def _batch_owner_work_children(
    g: Any,
    owner_ids: Sequence[str],
    *,
    registry: Any,
    caches: tuple[Any, ...],
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    catalog: Mapping[str, Any],
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    ids = [oid for oid in dict.fromkeys(owner_ids) if isinstance(oid, str) and oid]
    if not ids:
        return {}
    by_owner: dict[str, list[dict[str, Any]]] = {oid: [] for oid in ids}
    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups=layer_groups, pinned_nodes=pinned_nodes
    )
    if not pins:
        return by_owner
    work_kinds = _work_kinds_for_registry(registry)
    work_map = _entity_scalar_map(
        "w", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    params: dict[str, Any] = {"work_kinds": sorted(work_kinds)}
    seen_pairs: set[tuple[str, str]] = set()

    def _arms(body: str, prefix: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms("s", pins, "sid", [body], params=params, prefix=prefix)
        )

    def _record(
        sid: str,
        wid: str,
        wlbls: Sequence[Any],
        wprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        op_id: str | None,
        wgid: int | None,
        *,
        is_operator: bool,
    ) -> None:
        if not sid or is_neutral_direction(direction):
            return
        props_dict = dict(wprops or {})
        if is_operator_node(props_dict) or _is_work_retracted(props_dict):
            return
        child_kind = props_dict.get("objectKind") or props_dict.get("pointKind")
        if not isinstance(child_kind, str) or child_kind not in work_kinds:
            return
        wid_eff = _entity_id_of(props_dict) or wid
        if not wid_eff:
            return
        if not _admit_edge(
            visibility, wid_eff, sid, operator_id=op_id, require_operator_id=is_operator
        ):
            return
        if (sid, wid_eff) in seen_pairs:
            return
        edge_info = _classify_model_edge(
            predicate=pred,
            mechanism=None,
            direction=direction,
            qualifier=None,
            from_meta={"canonical_slug": "", "family": "work"},
            to_meta={"canonical_slug": "", "family": "actor"},
            to_layer="Subject",
            catalog=catalog,
            registry=registry,
        )
        if edge_info["visual_role"] != "stewardship":
            return
        seen_pairs.add((sid, wid_eff))
        by_owner.setdefault(sid, []).append({
            "child_id": wid_eff,
            "child_gid": int(wgid) if wgid is not None else None,
            "child_labels": list(wlbls or ["Object"]),
            "child_props": props_dict,
            "predicate": pred,
            "direction": direction or "->",
            "display_label": edge_info["display_label"],
        })

    w_where = (
        "w.objectKind IN $work_kinds "
        "AND coalesce(w.is_operator, false) = false AND w.op_type IS NULL "
        "AND NOT w:Concept AND NOT w:ConceptScheme AND NOT w:Tag AND NOT w:GraphEvent "
        "AND w <> s "
    )
    dir_rows = g.ro_query(
        _arms(
            "MATCH (w:Object)-[r]->(s) "
            f"WHERE {w_where} AND type(r) <> 'INPUT' "
            "RETURN sid AS sid, coalesce(w.id, w.eventId, w.url) AS wid, labels(w) AS wlbls, "
            f"{work_map} AS wprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, "
            "null AS op_keys, id(w) AS wgid",
            "owd",
        ),
        params=params,
    ).result_set
    for sid, wid, wlbls, wprops, pred, direction, _op_keys, wgid in dir_rows or ():
        _record(
            str(sid),
            str(wid) if wid is not None else "",
            wlbls,
            wprops,
            str(pred),
            direction,
            None,
            int(wgid) if wgid is not None else None,
            is_operator=False,
        )

    op_rows = g.ro_query(
        _arms(
            "MATCH (w:Object)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(s) "
            f"WHERE {w_where} AND r.idx >= 1 "
            f"AND {_live_stewardship_op_pred()} "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN sid AS sid, coalesce(w.id, w.eventId, w.url) AS wid, labels(w) AS wlbls, "
            f"{work_map} AS wprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction) AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, id(w) AS wgid, "
            "op.label AS op_label, op.semantics AS op_sem",
            "owo",
        ),
        params=params,
    ).result_set
    for sid, wid, wlbls, wprops, pred, direction, op_keys, wgid, op_label, op_sem in op_rows or ():
        if is_neutral_direction(direction):
            continue
        sem_pred = _stewardship_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        op_id = _entity_id_of(dict(op_keys or {}))
        _record(
            str(sid),
            str(wid) if wid is not None else "",
            wlbls,
            wprops,
            sem_pred,
            direction,
            op_id,
            int(wgid) if wgid is not None else None,
            is_operator=True,
        )

    return by_owner


def _collect_owner_roots_from_work(
    g: Any,
    work_candidates: Sequence[tuple[str, list[Any], dict[str, Any]]],
    work_pins: Mapping[str, tuple],
    work_gids: Mapping[str, int],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    catalog: Mapping[str, Any],
    visibility: ReadVisibilityPolicy | None,
    include_drafts: bool,
) -> tuple[
    list[tuple[str, list[Any], dict[str, Any]]],
    dict[str, tuple],
    dict[str, list[dict[str, Any]]],
]:
    """Discover owner Subject roots anchored on pinned work items (zero Subject label scan)."""
    pinned_work = [(wid, wlbls, wprops) for wid, wlbls, wprops in work_candidates if wid in work_pins]
    if not pinned_work:
        return [], {}, {}
    work_meta = {wid: (wlbls, wprops, work_gids.get(wid)) for wid, wlbls, wprops in pinned_work}
    pins = _resolve_entity_pins_for_groups(
        g,
        [wid for wid, _wl, _wp in pinned_work],
        layer_groups=_group_ids_by_layer([(wid, wlbls) for wid, wlbls, _wp in pinned_work]),
        pinned_nodes=work_pins,
    )
    if not pins:
        return [], {}, {}
    subject_map = _entity_scalar_map(
        "s", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    params: dict[str, Any] = {}

    def _arms(body: str, prefix: str) -> str:
        return " UNION ".join(
            _pinned_unwind_arms("w", pins, "wid", [body], params=params, prefix=prefix)
        )

    admitted_roots: list[tuple[str, list[Any], dict[str, Any]]] = []
    root_pins: dict[str, tuple] = {}
    raw_owner_children: dict[str, list[dict[str, Any]]] = {}
    seen_roots: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    s_where = (
        "coalesce(s.is_operator, false) = false AND s.op_type IS NULL "
        "AND NOT s:Concept AND NOT s:ConceptScheme AND NOT s:Tag AND NOT s:GraphEvent "
        "AND w <> s "
    )

    def _record(
        wid: str,
        sid: str,
        slbls: Sequence[Any],
        sprops: Mapping[str, Any],
        pred: str,
        direction: str | None,
        op_id: str | None,
        sgid: int | None,
        *,
        is_operator: bool,
    ) -> None:
        wmeta = work_meta.get(wid)
        if wmeta is None or is_neutral_direction(direction):
            return
        sprops_dict = dict(sprops or {})
        if is_operator_node(sprops_dict) or _is_work_retracted(sprops_dict):
            return
        sid_eff = _entity_id_of(sprops_dict) or sid
        if not sid_eff:
            return
        if not _admit_edge(
            visibility, wid, sid_eff, operator_id=op_id, require_operator_id=is_operator
        ):
            return
        if (sid_eff, wid) in seen_pairs:
            return
        edge_info = _classify_model_edge(
            predicate=pred,
            mechanism=None,
            direction=direction,
            qualifier=None,
            from_meta={"canonical_slug": "", "family": "work"},
            to_meta={"canonical_slug": "", "family": "actor"},
            to_layer="Subject",
            catalog=catalog,
            registry=registry,
        )
        if edge_info["visual_role"] != "stewardship":
            return
        seen_pairs.add((sid_eff, wid))
        slbl_list = list(slbls or ["Subject"])
        s_node = _model_project_node(
            sprops_dict, slbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        owner_visible = not s_node["is_terminal"] and (
            include_drafts or not s_node["is_draft"]
        )
        if owner_visible and sid_eff not in seen_roots:
            seen_roots.add(sid_eff)
            admitted_roots.append((sid_eff, slbl_list, sprops_dict))
            if sgid is not None:
                spin = _pin_for_node(slbl_list, sprops_dict, int(sgid))
                if spin is not None:
                    root_pins[sid_eff] = spin
        wlbls, wprops, wgid = wmeta
        raw_owner_children.setdefault(sid_eff, []).append({
            "child_id": wid,
            "child_gid": int(wgid) if wgid is not None else None,
            "child_labels": list(wlbls or ["Object"]),
            "child_props": wprops,
            "predicate": pred,
            "direction": direction or "->",
            "display_label": edge_info["display_label"],
        })

    dir_rows = g.ro_query(
        _arms(
            "MATCH (w)-[r]->(s:Subject) "
            f"WHERE {s_where} AND type(r) <> 'INPUT' "
            "RETURN wid AS wid, coalesce(s.id, s.eventId, s.url) AS sid, labels(s) AS slbls, "
            f"{subject_map} AS sprops, coalesce(r.label, type(r)) AS pred, r.direction AS dir, "
            "null AS op_keys, id(s) AS sgid",
            "owrd",
        ),
        params=params,
    ).result_set
    for wid, sid, slbls, sprops, pred, direction, _op_keys, sgid in dir_rows or ():
        _record(
            str(wid),
            str(sid) if sid is not None else "",
            slbls,
            sprops,
            str(pred),
            direction,
            None,
            int(sgid) if sgid is not None else None,
            is_operator=False,
        )

    op_rows = g.ro_query(
        _arms(
            "MATCH (w)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(s:Subject) "
            f"WHERE {s_where} AND r.idx >= 1 "
            f"AND {_live_stewardship_op_pred()} "
            "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
            "RETURN wid AS wid, coalesce(s.id, s.eventId, s.url) AS sid, labels(s) AS slbls, "
            f"{subject_map} AS sprops, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "coalesce(op.direction, r.direction) AS dir, "
            "{id: op.id, eventId: op.eventId, url: op.url} AS op_keys, id(s) AS sgid, "
            "op.label AS op_label, op.semantics AS op_sem",
            "owro",
        ),
        params=params,
    ).result_set
    for wid, sid, slbls, sprops, pred, direction, op_keys, sgid, op_label, op_sem in op_rows or ():
        if is_neutral_direction(direction):
            continue
        sem_pred = _stewardship_operator_pred(op_label, op_sem, str(pred))
        if sem_pred is None:
            continue
        op_id = _entity_id_of(dict(op_keys or {}))
        _record(
            str(wid),
            str(sid) if sid is not None else "",
            slbls,
            sprops,
            sem_pred,
            direction,
            op_id,
            int(sgid) if sgid is not None else None,
            is_operator=True,
        )

    return admitted_roots, root_pins, raw_owner_children


def _cycle_safe_nested_ids(
    node_ids: Iterable[str],
    child_edges: Mapping[str, Iterable[str]],
    order_key: Callable[[str], Any],
) -> set[str]:
    """Compute nested nodes while keeping one deterministic representative per root SCC cycle."""
    nodes = sorted(set(node_ids))
    node_set = set(nodes)
    adj: dict[str, list[str]] = {}
    for u in nodes:
        nbrs = sorted({v for v in child_edges.get(u, ()) if v in node_set and v != u})
        if nbrs:
            adj[u] = nbrs

    index_counter = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    sccs: list[list[str]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = lowlinks[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)
        while call_stack:
            v, next_i = call_stack[-1]
            nbrs = adj.get(v, ())
            if next_i < len(nbrs):
                call_stack[-1] = (v, next_i + 1)
                w = nbrs[next_i]
                if w not in indices:
                    indices[w] = lowlinks[w] = index_counter
                    index_counter += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack and indices[w] < lowlinks[v]:
                    lowlinks[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlinks[v] < lowlinks[parent]:
                        lowlinks[parent] = lowlinks[v]
                if lowlinks[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)

    comp_id: dict[str, int] = {}
    for idx, comp in enumerate(sccs):
        for u in comp:
            comp_id[u] = idx
    has_external_in: set[int] = set()
    for u, nbrs in adj.items():
        cu = comp_id[u]
        for w in nbrs:
            cw = comp_id[w]
            if cu != cw:
                has_external_in.add(cw)

    nested: set[str] = set()
    for idx, comp in enumerate(sccs):
        if idx in has_external_in:
            nested.update(comp)
        elif len(comp) > 1:
            rep = min(comp, key=order_key)
            for u in comp:
                if u != rep:
                    nested.add(u)
    return nested


def _dedupe_same_owner_nested(
    raw_children: Sequence[dict[str, Any]],
    work_children_map: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    focus_allowed: set[str] | None = None,
    include_drafts: bool,
    include_completed: bool,
) -> list[dict[str, Any]]:
    """Hide a work item directly under an owner only when another *visible* work item
    owned by the same owner already contains it structurally (cycle-safe via SCC)."""
    owned_ids = {rec["child_id"] for rec in raw_children}
    names = {
        rec["child_id"]: str(rec["child_props"].get("name") or rec["child_id"])
        for rec in raw_children
    }
    child_edges: dict[str, list[str]] = {}
    for rec in raw_children:
        pid = rec["child_id"]
        if not _child_passes_lifecycle(
            rec["child_props"], include_drafts=include_drafts, include_completed=include_completed
        ):
            continue
        targets = [
            gc["child_id"]
            for gc in _visible_work_children(
                pid,
                work_children_map.get(pid, ()),
                focus_allowed=focus_allowed,
                include_drafts=include_drafts,
                include_completed=include_completed,
            )
            if gc["child_id"] in owned_ids and gc["child_id"] != pid
        ]
        if targets:
            child_edges[pid] = targets
    nested_ids = _cycle_safe_nested_ids(
        owned_ids,
        child_edges,
        order_key=lambda nid: (names.get(nid, nid).lower(), nid),
    )
    return [rec for rec in raw_children if rec["child_id"] not in nested_ids]


def _visible_work_children(
    parent_id: str,
    children: Sequence[dict[str, Any]],
    *,
    focus_allowed: set[str] | None,
    include_drafts: bool,
    include_completed: bool,
) -> list[dict[str, Any]]:
    """Filter direct structural children by lifecycle and active focus identically
    for displayed ``child_count`` and lazy ``parent_id`` expansion."""
    parent_hit = focus_allowed is None or parent_id in focus_allowed
    return [
        rec
        for rec in children
        if _child_passes_lifecycle(
            rec["child_props"],
            include_drafts=include_drafts,
            include_completed=include_completed,
        )
        and (parent_hit or rec["child_id"] in focus_allowed)
    ]


_WORK_PARENT_LAYER_MAP: dict[str, str] = {
    "object": "Object",
    "point": "Point",
    "subject": "Subject",
    "event": "Event",
    "source": "Source",
}


def _select_owner_children(
    owned_raw: Sequence[dict[str, Any]],
    work_children_map: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    owner_id: str,
    focus_allowed: set[str] | None,
    include_drafts: bool,
    include_completed: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(progress_children, visible_children)`` applying focus before same-owner dedup."""
    owner_hit = focus_allowed is None or owner_id in focus_allowed
    if owner_hit:
        scoped_raw = list(owned_raw)
    else:
        scoped_raw = [rec for rec in owned_raw if rec["child_id"] in focus_allowed]
    vis_scoped = [
        rec
        for rec in scoped_raw
        if _child_passes_lifecycle(
            rec["child_props"], include_drafts=include_drafts, include_completed=include_completed
        )
    ]
    progress_children = _dedupe_same_owner_nested(
        scoped_raw,
        work_children_map,
        focus_allowed=focus_allowed,
        include_drafts=include_drafts,
        include_completed=include_completed,
    )
    vis_children = _dedupe_same_owner_nested(
        vis_scoped,
        work_children_map,
        focus_allowed=focus_allowed,
        include_drafts=include_drafts,
        include_completed=include_completed,
    )
    return progress_children, vis_children


def _collect_planning_cycles_summary(
    candidates: Sequence[tuple[str, list[Any], dict[str, Any]]],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    include_drafts: bool,
    include_completed: bool,
    visibility: ReadVisibilityPolicy | None,
    referenced_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for eid, lbls, raw_props in candidates:
        props_dict = dict(raw_props or {})
        cid = _entity_id_of(props_dict) or (str(eid) if isinstance(eid, str) and eid else "")
        if not cid or cid in seen or not _admit_node(visibility, cid) or _is_work_retracted(props_dict):
            continue
        lbl_list = list(lbls or ["Object"])
        c_from, c_to = _node_own_temporal_bounds(props_dict, lbl_list)
        if not (c_from or c_to):
            continue
        is_referenced = referenced_ids is not None and cid in referenced_ids
        if not is_referenced and not _child_passes_lifecycle(
            props_dict, include_drafts=include_drafts, include_completed=include_completed
        ):
            continue
        seen.add(cid)
        c_node = _model_project_node(
            props_dict, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        out.append({
            "id": cid,
            "title": c_node["title"],
            "kind": c_node.get("canonical_kind") or c_node.get("kind"),
            "kind_label": c_node.get("kind_label") or "Planning Cycle",
            "valid_from": c_from,
            "valid_to": c_to,
            "status": c_node.get("status"),
            "is_done": _is_work_done(props_dict),
        })
    out.sort(
        key=lambda c: (
            _temporal_sort_key(c["valid_from"], is_end=False),
            _temporal_sort_key(c["valid_to"], is_end=True),
            c["title"].lower(),
            c["id"],
        )
    )
    return out


def _goal_measurement_statuses(
    sdk: Any,
    g: Any,
    entries: Sequence[tuple[str, Sequence[Any], Mapping[str, Any]]],
    *,
    registry: Any,
    visibility: ReadVisibilityPolicy | None,
    include_drafts: bool,
    pinned_nodes: Mapping[str, tuple] | None,
) -> dict[str, str]:
    """Compute authoritative ``measurement_status`` for Goal entries on a page."""
    if not entries:
        return {}
    goal_kinds = (
        set(registry.read_filter_kinds("goal"))
        if registry is not None
        else {"goal", "core:goal"}
    )
    goal_kinds.update({"goal", "core:goal"})
    goal_entries: list[tuple[str, tuple | None]] = []
    seen_ids: set[str] = set()
    for nid, lbls, props in entries:
        if not nid or nid in seen_ids:
            continue
        lbl_set = {str(lbl) for lbl in (lbls or ())}
        is_goal = (
            ("Object" in lbl_set and props.get("objectKind") in goal_kinds)
            or ("Point" in lbl_set and props.get("pointKind") in goal_kinds)
        )
        if not is_goal:
            raw_k = str(props.get("objectKind") or props.get("pointKind") or "").lower()
            is_goal = raw_k in ("goal", "core:goal") or raw_k.endswith(":goal")
        if not is_goal:
            continue
        seen_ids.add(nid)
        pin = pinned_nodes.get(nid) if pinned_nodes else None
        goal_entries.append((nid, pin))
    if not goal_entries:
        return {}

    goal_pins = {nid: pin for nid, pin in goal_entries if pin is not None}
    why_map: dict[str, Any] = {}
    why_failed = False
    assessment_query_failed = False
    failed_assessment_ids: set[str] = set()
    if goal_pins:
        proj = sdk._get_proj()

        class _GraphQueryMonitor:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def ro_query(self, cypher: str, *args: Any, **kwargs: Any) -> Any:
                try:
                    return self._inner.ro_query(cypher, *args, **kwargs)
                except Exception:
                    if isinstance(cypher, str) and "judgementState" in cypher:
                        nonlocal assessment_query_failed
                        params = kwargs.get("params")
                        if params is None and len(args) >= 1:
                            params = args[0]
                        matched = False
                        if isinstance(params, Mapping):
                            pairs = params.get("pairs")
                            if isinstance(pairs, Sequence) and not isinstance(pairs, (str, bytes)):
                                for pair in pairs:
                                    if isinstance(pair, Mapping) and pair.get("pid") is not None:
                                        failed_assessment_ids.add(str(pair["pid"]))
                                        matched = True
                            ids = params.get("ids")
                            if isinstance(ids, Sequence) and not isinstance(ids, (str, bytes)):
                                for raw_id in ids:
                                    if raw_id is not None:
                                        failed_assessment_ids.add(str(raw_id))
                                        matched = True
                        if not matched:
                            assessment_query_failed = True
                    raise

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        class _WhyProjMonitor:
            def __init__(self, inner: Any) -> None:
                self._inner = inner
                self.g = _GraphQueryMonitor(inner.g)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        try:
            why_map = assemble_why_blocks(
                _WhyProjMonitor(proj), list(goal_pins.keys()), node_pins=goal_pins
            )
        except Exception:
            logger.warning("Failed assemble_why_blocks for work projection goals", exc_info=True)
            why_map = {}
            why_failed = True

    out: dict[str, str] = {}
    for gid, pin in goal_entries:
        raw_why = why_map.get(gid)
        if gid in goal_pins and (
            why_failed
            or assessment_query_failed
            or gid in failed_assessment_ids
            or not isinstance(raw_why, Mapping)
        ):
            continue
        filtered_why = _filter_why_block(raw_why, gid, visibility)
        assessments = list((filtered_why or {}).get("assessment") or ())
        if assessments:
            latest_state = str(assessments[0].get("state") or "unknown").lower()
            if latest_state in ("met", "unmet", "unknown"):
                out[gid] = latest_state
                continue
        g_anchor, g_gid, g_lookup = _unpack_pin(pin)
        if pin is None and not _is_valid_gid(g_gid):
            continue
        try:
            inds, orphans = _collect_indicator_surface(
                sdk,
                g,
                gid,
                registry=registry,
                visibility=visibility,
                include_drafts=include_drafts,
                goal_anchor=g_anchor,
                goal_gid=g_gid,
                goal_lookup=g_lookup,
            )
        except Exception:
            logger.warning("Failed indicator surface read for goal %s", gid, exc_info=True)
            continue
        m_status, _ = _measurement_status_for_goal(filtered_why, inds, orphans)
        out[gid] = m_status
    return out


def _work_node_payload(
    props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    owners: list[dict[str, Any]] | None = None,
    work_progress: dict[str, int] | None = None,
    child_count: int = 0,
    edge_predicate: str | None = None,
    edge_label: str | None = None,
    schedule: dict[str, Any] | None = None,
    delegated_agents: list[dict[str, Any]] | None = None,
    is_agent: bool | None = None,
    parent_groups: list[dict[str, Any]] | None = None,
    measurement_status: str | None = None,
) -> dict[str, Any]:
    node = _model_project_node(
        props, labels, caches=caches, registry=registry, meta_cache=meta_cache
    )
    is_done = _is_work_done(props)
    if is_done:
        node["lifecycle_badge"] = "Done"
    node["is_done"] = is_done
    node["owners"] = list(owners or ())[:3]
    node["work_progress"] = work_progress or {"done": 0, "active": 0, "draft": 0, "total": 0}
    node["child_count"] = child_count
    node["has_children"] = child_count > 0
    if measurement_status is not None:
        node["measurement_status"] = measurement_status
    if edge_predicate is not None:
        node["edge_predicate"] = edge_predicate
    if edge_label is not None:
        node["edge_label"] = edge_label
    if schedule is not None:
        node["schedule"] = schedule
    if delegated_agents is not None:
        node["delegated_agents"] = list(delegated_agents)[:5]
    if is_agent is not None:
        node["is_agent"] = bool(is_agent)
    if parent_groups is not None:
        deduped_groups: list[dict[str, Any]] = []
        seen_group_ids: set[str] = set()
        for grp in parent_groups:
            gid_val = grp.get("id")
            if isinstance(gid_val, str) and gid_val:
                if gid_val in seen_group_ids:
                    continue
                seen_group_ids.add(gid_val)
            deduped_groups.append(grp)
        node["parent_groups"] = deduped_groups[:3]
    return node


def _work_unlinked_label(clean_group: str) -> str:
    if clean_group == "feature":
        return "Not linked to any Feature"
    if clean_group == "owner":
        return "Unassigned / No owner"
    return "Not linked to any Goal"


def work_cascade_projection(
    sdk: Any,
    *,
    group_by: Literal["goal", "feature", "owner"] = "goal",
    view: Literal["cascade", "timeline"] = "cascade",
    parent_id: str | None = None,
    parent_layer: str | None = None,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    include_drafts: bool = False,
    include_completed: bool = False,
    limit: int = 50,
    offset: int = 0,
    unlinked_limit: int = 25,
    unlinked_offset: int = 0,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Lazy-expandable Work Cascade & Timeline read projection (#16666, #17153).

    Consumes ``declared_hierarchy(registry)`` dynamically, supports
    ``group_by=goal|feature|owner``, ``view=cascade|timeline``, lazy ``parent_id``
    child expansion, planning-cycle inheritance with non-blocking drift advisories,
    ``blocks``/``dependsOn`` dependencies, pagination for unlinked/unscheduled trays,
    and Focus Bar slicing while keeping Work progress strictly separate from
    ``Goal.goalState`` (``#7860`` D5).
    """
    clean_group = (group_by or "goal").strip().lower()
    if clean_group not in ("goal", "feature", "owner"):
        raise ValueError(
            f"Unsupported group_by: {group_by!r} (expected 'goal', 'feature', or 'owner')"
        )
    clean_view = (view or "cascade").strip().lower()
    if clean_view not in ("cascade", "timeline"):
        raise ValueError(
            f"Unsupported view: {view!r} (expected 'cascade' or 'timeline')"
        )
    clean_parent_layer: str | None = None
    if parent_layer is not None:
        raw_pl = str(parent_layer).strip()
        if raw_pl:
            clean_parent_layer = _WORK_PARENT_LAYER_MAP.get(raw_pl.lower())
            if clean_parent_layer is None:
                raise ValueError(
                    f"Unsupported parent_layer: {parent_layer!r} "
                    "(expected one of Object, Point, Subject, Event, Source)"
                )

    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()

    cap = max(1, min(int(limit or 50), 200))
    off = max(0, int(offset or 0))
    u_cap = max(1, min(int(unlinked_limit or 25), 100))
    u_off = max(0, int(unlinked_offset or 0))
    eff_drafts, eff_completed, norm_lifecycle = _resolve_lifecycle_flags(
        lifecycle, include_drafts=include_drafts, include_completed=include_completed
    )
    structural_out, structural_in = _work_hierarchy_predicates(registry, group_by=clean_group)
    filters_meta = {
        "product": product.strip() if isinstance(product, str) and product.strip() else None,
        "segment": segment.strip() if isinstance(segment, str) and segment.strip() else None,
        "owner": owner.strip() if isinstance(owner, str) and owner.strip() else None,
        "lifecycle": norm_lifecycle,
        "include_drafts": eff_drafts,
        "include_completed": eff_completed,
    }
    if not (isinstance(parent_id, str) and parent_id.strip()) and _graph_is_empty(g):
        if clean_view == "timeline":
            return {
                "mode": "timeline",
                "view": "timeline",
                "group_by": clean_group,
                "filters": filters_meta,
                "items": [],
                "total_scheduled": 0,
                "limit": cap,
                "offset": off,
                "has_more": False,
                "unscheduled": {
                    "label": "Unscheduled / No target date",
                    "collapsed_by_default": True,
                    "items": [],
                    "total_count": 0,
                    "limit": u_cap,
                    "offset": u_off,
                    "has_more": False,
                },
                "planning_cycles": [],
                "dependencies": [],
                "hierarchy_predicates": sorted(structural_out | structural_in),
                "focus_options": _empty_focus_options(),
            }
        return {
            "mode": "roots",
            "view": clean_view,
            "group_by": clean_group,
            "filters": filters_meta,
            "groups": [],
            "total_groups": 0,
            "limit": cap,
            "offset": off,
            "has_more": False,
            "unlinked": {
                "label": _work_unlinked_label(clean_group),
                "collapsed_by_default": True,
                "items": [],
                "total_count": 0,
                "limit": u_cap,
                "offset": u_off,
                "has_more": False,
            },
            "dependencies": [],
            "hierarchy_predicates": sorted(structural_out | structural_in),
            "focus_options": _empty_focus_options(),
        }

    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)
    focus_allowed = _focus_filter_allowed_ids(
        g, product=product, segment=segment, owner=owner, visibility=visibility
    )

    extra_value_fields = _skos_value_fields(caches=caches, registry=registry)
    # Mode 1: Lazy 1-level child expansion for a specific parent_id
    if isinstance(parent_id, str) and parent_id.strip():
        req_pid = parent_id.strip()
        prefetched_owned_raw: list[dict[str, Any]] | None = None
        if clean_parent_layer is not None:
            resolved = _ro_resolve_entity_with_gid(
                g, req_pid, caches=caches, registry=registry, labels=(clean_parent_layer,)
            )
            if resolved is None:
                raise SenseMakingNotFoundError(f"Work parent not found: {req_pid!r}")
        elif clean_group == "owner":
            subj_resolved = _ro_resolve_entity_with_gid(
                g, req_pid, caches=caches, registry=registry, labels=("Subject",)
            )
            subj_valid = False
            if subj_resolved is not None:
                s_labels, s_props, s_gid = subj_resolved
                s_canonical = _entity_id_of(s_props) or req_pid
                subj_valid = _admit_node(visibility, s_canonical) and not _is_work_retracted(s_props)
                if subj_valid:
                    s_pin = _pin_for_node(s_labels, s_props, s_gid)
                    if s_pin is not None:
                        prefetched_owned_raw = _batch_owner_work_children(
                            g,
                            [s_canonical],
                            registry=registry,
                            caches=caches,
                            meta_cache=meta_cache,
                            catalog=catalog,
                            visibility=visibility,
                            layer_groups=_group_ids_by_layer([(s_canonical, s_labels)]),
                            pinned_nodes={s_canonical: s_pin},
                        ).get(s_canonical, [])
            if subj_valid and prefetched_owned_raw:
                resolved = subj_resolved
            else:
                non_subj = _ro_resolve_entity_with_gid(
                    g,
                    req_pid,
                    caches=caches,
                    registry=registry,
                    labels=("Object", "Point", "Event", "Source"),
                )
                non_subj_valid = False
                if non_subj is not None:
                    ns_canonical = _entity_id_of(non_subj[1]) or req_pid
                    non_subj_valid = _admit_node(visibility, ns_canonical) and not _is_work_retracted(
                        non_subj[1]
                    )
                if non_subj_valid:
                    resolved = non_subj
                    prefetched_owned_raw = None
                elif subj_valid:
                    resolved = subj_resolved
                else:
                    raise SenseMakingNotFoundError(f"Work parent not found: {req_pid!r}")
        else:
            resolved = _ro_resolve_entity_with_gid(g, req_pid, caches=caches, registry=registry)
            if resolved is None:
                raise SenseMakingNotFoundError(f"Work parent not found: {req_pid!r}")
        p_labels, p_props, parent_gid = resolved
        canonical_pid = _entity_id_of(p_props) or req_pid
        if not _admit_node(visibility, canonical_pid) or _is_work_retracted(p_props):
            raise SenseMakingNotFoundError(f"Work parent not found: {req_pid!r}")

        parent_pin = _pin_for_node(p_labels, p_props, parent_gid)
        is_owner_parent = clean_group == "owner" and "Subject" in p_labels
        if is_owner_parent:
            p_owner_node = _model_project_node(
                p_props, p_labels, caches=caches, registry=registry, meta_cache=meta_cache
            )
            if p_owner_node["is_terminal"] or (not eff_drafts and p_owner_node["is_draft"]):
                raise SenseMakingNotFoundError(f"Work parent not found: {req_pid!r}")
        _cyc_kinds = (
            _planning_cycle_kinds_for_registry(registry)
            if clean_view == "timeline"
            else set()
        )
        progress_children: list[dict[str, Any]]
        filtered_children: list[dict[str, Any]]
        if parent_pin is None and _is_valid_gid(parent_gid):
            progress_children = []
            filtered_children = []
        elif is_owner_parent:
            if prefetched_owned_raw is not None:
                owned_raw = prefetched_owned_raw
            else:
                owned_raw = _batch_owner_work_children(
                    g,
                    [canonical_pid],
                    registry=registry,
                    caches=caches,
                    meta_cache=meta_cache,
                    catalog=catalog,
                    visibility=visibility,
                    layer_groups=_group_ids_by_layer([(canonical_pid, p_labels)]),
                    pinned_nodes={canonical_pid: parent_pin} if parent_pin is not None else None,
                ).get(canonical_pid, [])
            if clean_view == "timeline":
                owned_raw = [
                    rec
                    for rec in owned_raw
                    if not _is_planning_cycle_node(
                        rec["child_props"], rec["child_labels"], _cyc_kinds
                    )
                ]
            owned_pins: dict[str, tuple] = {}
            for rec in owned_raw:
                opin = _pin_for_node(
                    rec["child_labels"], rec["child_props"], rec.get("child_gid")
                )
                if opin is not None:
                    owned_pins[rec["child_id"]] = opin
            owned_grand = _batch_work_children(
                g,
                [rec["child_id"] for rec in owned_raw if rec["child_id"] in owned_pins],
                structural_out=structural_out,
                structural_in=structural_in,
                registry=registry,
                caches=caches,
                visibility=visibility,
                parent_groups=_group_ids_by_layer([
                    (rec["child_id"], rec["child_labels"])
                    for rec in owned_raw
                    if rec["child_id"] in owned_pins
                ]),
                pinned_nodes=owned_pins or None,
            )
            if clean_view == "timeline":
                owned_grand = {
                    k: [
                        c
                        for c in v
                        if not _is_planning_cycle_node(
                            c["child_props"], c["child_labels"], _cyc_kinds
                        )
                    ]
                    for k, v in owned_grand.items()
                }
            progress_children, filtered_children = _select_owner_children(
                owned_raw,
                owned_grand,
                owner_id=canonical_pid,
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )
        else:
            raw_children = _batch_work_children(
                g,
                [canonical_pid],
                structural_out=structural_out,
                structural_in=structural_in,
                registry=registry,
                caches=caches,
                visibility=visibility,
                parent_groups=_group_ids_by_layer([(canonical_pid, p_labels)]),
                pinned_nodes={canonical_pid: parent_pin} if parent_pin is not None else None,
            ).get(canonical_pid, [])
            progress_children = raw_children
            filtered_children = _visible_work_children(
                canonical_pid,
                raw_children,
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )

        if clean_view == "timeline":
            progress_children = [
                rec
                for rec in progress_children
                if not _is_planning_cycle_node(
                    rec["child_props"], rec["child_labels"], _cyc_kinds
                )
            ]
            filtered_children = [
                rec
                for rec in filtered_children
                if not _is_planning_cycle_node(
                    rec["child_props"], rec["child_labels"], _cyc_kinds
                )
            ]
        filtered_children.sort(
            key=lambda r: (
                1 if _is_work_done(r["child_props"]) else 0,
                str(r["child_props"].get("name") or r["child_id"]).lower(),
            )
        )
        page_raw = filtered_children[off : off + cap]
        page_cids = [r["child_id"] for r in page_raw]
        page_child_pins: dict[str, tuple] = {}
        for rec in page_raw:
            cpin = _pin_for_node(
                rec["child_labels"], rec["child_props"], rec.get("child_gid")
            )
            if cpin is not None:
                page_child_pins[rec["child_id"]] = cpin
        pinned_page_cids = [cid for cid in page_cids if cid in page_child_pins]
        grand_map = _batch_work_children(
            g,
            pinned_page_cids,
            structural_out=structural_out,
            structural_in=structural_in,
            registry=registry,
            caches=caches,
            visibility=visibility,
            parent_groups=_group_ids_by_layer([
                (rec["child_id"], rec["child_labels"])
                for rec in page_raw
                if rec["child_id"] in page_child_pins
            ]),
            pinned_nodes=page_child_pins or None,
        )
        if is_owner_parent or canonical_pid in page_child_pins:
            child_layer_groups = _group_ids_by_layer([
                (rec["child_id"], rec["child_labels"])
                for rec in page_raw
                if rec["child_id"] in page_child_pins
            ])
            child_owners_map = _collect_owners_for_entities(
                g,
                pinned_page_cids,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                catalog=catalog,
                include_drafts=eff_drafts,
                visibility=visibility,
                layer_groups=child_layer_groups,
                pinned_nodes=page_child_pins or None,
            )
            child_cycles_map = _collect_planning_cycles_for_entities(
                g,
                pinned_page_cids,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                visibility=visibility,
                layer_groups=child_layer_groups,
                pinned_nodes=page_child_pins or None,
            )
            if parent_pin is not None:
                parent_layer_groups = _group_ids_by_layer([(canonical_pid, p_labels)])
                parent_pin_map = {canonical_pid: parent_pin}
                parent_owners = _collect_owners_for_entities(
                    g,
                    [canonical_pid],
                    caches=caches,
                    registry=registry,
                    meta_cache=meta_cache,
                    catalog=catalog,
                    include_drafts=eff_drafts,
                    visibility=visibility,
                    layer_groups=parent_layer_groups,
                    pinned_nodes=parent_pin_map,
                ).get(canonical_pid, [])
                parent_cycle = (
                    None
                    if is_owner_parent
                    else _collect_planning_cycles_for_entities(
                        g,
                        [canonical_pid],
                        caches=caches,
                        registry=registry,
                        meta_cache=meta_cache,
                        visibility=visibility,
                        layer_groups=parent_layer_groups,
                        pinned_nodes=parent_pin_map,
                    ).get(canonical_pid)
                )
            else:
                parent_owners = []
                parent_cycle = None
        else:
            owner_pins: dict[str, tuple] = dict(page_child_pins)
            if parent_pin is not None:
                owner_pins[canonical_pid] = parent_pin
            pinned_owner_ids = [
                eid for eid in [canonical_pid, *page_cids] if eid in owner_pins
            ]
            all_layer_items = [
                item
                for item in [
                    (canonical_pid, p_labels),
                    *[(rec["child_id"], rec["child_labels"]) for rec in page_raw],
                ]
                if item[0] in owner_pins
            ]
            all_layer_groups = _group_ids_by_layer(all_layer_items)
            owners_map = _collect_owners_for_entities(
                g,
                pinned_owner_ids,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                catalog=catalog,
                include_drafts=eff_drafts,
                visibility=visibility,
                layer_groups=all_layer_groups,
                pinned_nodes=owner_pins or None,
            )
            cycles_map = _collect_planning_cycles_for_entities(
                g,
                pinned_owner_ids,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                visibility=visibility,
                layer_groups=all_layer_groups,
                pinned_nodes=owner_pins or None,
            )
            child_owners_map = owners_map
            parent_owners = owners_map.get(canonical_pid, [])
            child_cycles_map = cycles_map
            parent_cycle = cycles_map.get(canonical_pid)
        dependencies = _collect_work_dependencies(
            g,
            pinned_page_cids,
            visibility=visibility,
            layer_groups=_group_ids_by_layer([
                (rec["child_id"], rec["child_labels"])
                for rec in page_raw
                if rec["child_id"] in page_child_pins
            ]),
            pinned_nodes=page_child_pins or None,
            within_ids=set(page_cids),
        )
        parent_delegated_agents: list[dict[str, Any]] | None = None
        parent_is_agent: bool | None = None
        if is_owner_parent:
            parent_is_agent = _is_agent_subject(
                p_props, p_labels, caches=caches, registry=registry, meta_cache=meta_cache
            )
            parent_delegated_agents = _collect_delegated_agents_for_owners(
                g,
                [canonical_pid] if parent_pin is not None else [],
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                include_drafts=eff_drafts,
                visibility=visibility,
                layer_groups=_group_ids_by_layer([(canonical_pid, p_labels)]) if parent_pin is not None else None,
                pinned_nodes={canonical_pid: parent_pin} if parent_pin is not None else None,
            ).get(canonical_pid, [])
        mode1_goal_pins: dict[str, tuple] = dict(page_child_pins)
        if parent_pin is not None:
            mode1_goal_pins[canonical_pid] = parent_pin
        mode1_goal_statuses = _goal_measurement_statuses(
            sdk,
            g,
            [
                (canonical_pid, p_labels, p_props),
                *[(r["child_id"], r["child_labels"], r["child_props"]) for r in page_raw],
            ],
            registry=registry,
            visibility=visibility,
            include_drafts=eff_drafts,
            pinned_nodes=mode1_goal_pins or None,
        )
        items: list[dict[str, Any]] = []
        for rec in page_raw:
            cid = rec["child_id"]
            gchildren = grand_map.get(cid, [])
            if clean_view == "timeline":
                gchildren = [
                    c
                    for c in gchildren
                    if not _is_planning_cycle_node(
                        c["child_props"], c["child_labels"], _cyc_kinds
                    )
                ]
            vis_gchildren = _visible_work_children(
                cid,
                gchildren,
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )
            items.append(
                _work_node_payload(
                    rec["child_props"],
                    rec["child_labels"],
                    caches=caches,
                    registry=registry,
                    meta_cache=meta_cache,
                    owners=child_owners_map.get(cid, []),
                    work_progress=_summarize_work_progress(gchildren),
                    child_count=len(vis_gchildren),
                    edge_predicate=rec["predicate"],
                    edge_label=rec["display_label"],
                    schedule=_build_work_schedule(
                        rec["child_props"],
                        rec["child_labels"],
                        planning_cycle=child_cycles_map.get(cid),
                    ),
                    measurement_status=mode1_goal_statuses.get(cid),
                )
            )

        parent_payload = _work_node_payload(
            p_props,
            p_labels,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            owners=parent_owners,
            work_progress=_summarize_work_progress(progress_children),
            child_count=len(filtered_children),
            schedule=(
                None
                if is_owner_parent
                else _build_work_schedule(
                    p_props,
                    p_labels,
                    planning_cycle=parent_cycle,
                )
            ),
            delegated_agents=parent_delegated_agents,
            is_agent=parent_is_agent,
            measurement_status=mode1_goal_statuses.get(canonical_pid),
        )
        return {
            "mode": "children",
            "view": clean_view,
            "group_by": clean_group,
            "parent_id": canonical_pid,
            "parent_layer": _primary_layer(p_labels),
            "parent": parent_payload,
            "filters": filters_meta,
            "items": items,
            "total_count": len(filtered_children),
            "limit": cap,
            "offset": off,
            "has_more": (off + len(items)) < len(filtered_children),
            "dependencies": dependencies,
            "hierarchy_predicates": sorted(structural_out | structural_in),
        }

    root_node_map = _entity_scalar_map("n", extra_fields=extra_value_fields)

    def _load_work_candidates(
        exclude_ids: set[str] | None = None,
        *,
        extra_kinds: set[str] | None = None,
    ) -> tuple[
        list[tuple[str, list[Any], dict[str, Any]]],
        dict[str, tuple],
        dict[str, int],
        set[str],
        dict[str, list[dict[str, Any]]],
    ]:
        work_kinds = sorted(_work_kinds_for_registry(registry) | (extra_kinds or set()))
        work_rows = g.ro_query(
            "MATCH (n:Object) WHERE n.objectKind IN $kinds "
            "AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {root_node_map} AS props, id(n) AS ngid",
            params={"kinds": work_kinds},
        ).result_set
        work_candidates: list[tuple[str, list[Any], dict[str, Any]]] = []
        work_pins: dict[str, tuple] = {}
        work_gids: dict[str, int] = {}
        seen_work: set[str] = set()
        all_work_ids: set[str] = set()
        excluded = exclude_ids or set()
        for eid, wlbls, wprops, ngid in work_rows or ():
            props_dict = dict(wprops or {})
            wid_str = _entity_id_of(props_dict) or (str(eid) if isinstance(eid, str) and eid else None)
            if (
                not wid_str
                or wid_str in seen_work
                or wid_str in excluded
                or not _admit_node(visibility, wid_str)
            ):
                continue
            if _is_work_retracted(props_dict):
                continue
            wlbl_list = list(wlbls or ["Object"])
            seen_work.add(wid_str)
            all_work_ids.add(wid_str)
            work_candidates.append((wid_str, wlbl_list, props_dict))
            if ngid is not None:
                work_gids[wid_str] = int(ngid)
                wpin = _pin_for_node(wlbl_list, props_dict, int(ngid))
                if wpin is not None:
                    work_pins[wid_str] = wpin

        pinned_work_ids = sorted(wid for wid in all_work_ids if wid in work_pins)
        work_children_map = _batch_work_children(
            g,
            pinned_work_ids,
            structural_out=structural_out,
            structural_in=structural_in,
            registry=registry,
            caches=caches,
            visibility=visibility,
            parent_groups=_group_ids_by_layer([
                (wid, wlbls) for wid, wlbls, _wprops in work_candidates if wid in work_pins
            ]),
            pinned_nodes=work_pins or None,
        )
        return (
            work_candidates,
            work_pins,
            work_gids,
            all_work_ids,
            work_children_map,
        )

    def _load_roots_for_group(
        target_group: str,
    ) -> tuple[list[tuple[str, list[Any], dict[str, Any]]], dict[str, tuple], set[str]]:
        if target_group == "goal":
            root_kinds = (
                sorted(set(registry.read_filter_kinds("goal")))
                if registry is not None
                else ["goal", "core:goal"]
            )
            root_rows = g.ro_query(
                "MATCH (n:Object) WHERE n.objectKind IN $kinds "
                "AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {root_node_map} AS props, id(n) AS ngid "
                "UNION ALL "
                "MATCH (n:Point) WHERE n.pointKind IN $kinds "
                "AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {root_node_map} AS props, id(n) AS ngid",
                params={"kinds": root_kinds},
            ).result_set
        elif target_group == "feature":
            root_kinds = sorted(
                _expand_filter_kinds(
                    registry,
                    ("product-strategy:feature", "product-strategy:capability"),
                    _FALLBACK_FEATURE_KINDS,
                )
            )
            root_rows = g.ro_query(
                "MATCH (n:Object) WHERE n.objectKind IN $kinds "
                "AND coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {root_node_map} AS props, id(n) AS ngid",
                params={"kinds": root_kinds},
            ).result_set
        else:
            root_rows = g.ro_query(
                "MATCH (n:Subject) "
                "WHERE coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
                "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
                f"RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, {root_node_map} AS props, id(n) AS ngid"
            ).result_set

        admitted_roots: list[tuple[str, list[Any], dict[str, Any]]] = []
        root_pins: dict[str, tuple] = {}
        seen_roots: set[str] = set()
        for eid, lbls, raw_props, ngid in root_rows or ():
            rprops_dict = dict(raw_props or {})
            rid_str = _entity_id_of(rprops_dict) or (str(eid) if isinstance(eid, str) and eid else None)
            if not rid_str or not _admit_node(visibility, rid_str):
                continue
            if target_group == "owner" and _is_work_retracted(rprops_dict):
                continue
            if rid_str in seen_roots:
                continue
            lbl_list = list(lbls or [])
            seen_roots.add(rid_str)
            admitted_roots.append((rid_str, lbl_list, rprops_dict))
            if ngid is not None:
                rpin = _pin_for_node(lbl_list, rprops_dict, int(ngid))
                if rpin is not None:
                    root_pins[rid_str] = rpin
        return admitted_roots, root_pins, seen_roots

    # Mode 3: Timeline view (dated bars + planning cycles + dependency arrows + unscheduled tray)
    if clean_view == "timeline":
        planning_cycle_kinds = _planning_cycle_kinds_for_registry(registry)
        (
            work_candidates,
            work_pins,
            _work_gids,
            _all_work_ids,
            work_children_map,
        ) = _load_work_candidates(extra_kinds=planning_cycle_kinds)
        vis_candidates: list[tuple[str, list[Any], dict[str, Any]]] = []
        cycle_candidates: list[tuple[str, list[Any], dict[str, Any]]] = []
        for wid, wlbls, wprops in work_candidates:
            if _is_planning_cycle_node(wprops, wlbls, planning_cycle_kinds):
                cycle_candidates.append((wid, wlbls, wprops))
                continue
            if not _child_passes_lifecycle(
                wprops, include_drafts=eff_drafts, include_completed=eff_completed
            ):
                continue
            if focus_allowed is not None:
                sub_children = work_children_map.get(wid, [])
                if wid not in focus_allowed and not any(
                    c["child_id"] in focus_allowed for c in sub_children
                ):
                    continue
            vis_candidates.append((wid, wlbls, wprops))

        vis_pinned_ids = [w[0] for w in vis_candidates if w[0] in work_pins]
        vis_layer_groups = _group_ids_by_layer([
            (w[0], w[1]) for w in vis_candidates if w[0] in work_pins
        ])
        owners_map = _collect_owners_for_entities(
            g,
            vis_pinned_ids,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=vis_layer_groups,
            pinned_nodes=work_pins or None,
        )
        cycles_map = _collect_planning_cycles_for_entities(
            g,
            vis_pinned_ids,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            visibility=visibility,
            layer_groups=vis_layer_groups,
            pinned_nodes=work_pins or None,
        )

        # Build grouping labels for each timeline item matching group_by
        parent_groups_map: dict[str, list[dict[str, Any]]] = {}
        if clean_group in ("goal", "feature"):
            t_roots, t_root_pins, _t_seen_roots = _load_roots_for_group(clean_group)
            t_pinned_rids = [r[0] for r in t_roots if r[0] in t_root_pins]
            t_root_children = _batch_work_children(
                g,
                t_pinned_rids,
                structural_out=structural_out,
                structural_in=structural_in,
                registry=registry,
                caches=caches,
                visibility=visibility,
                parent_groups=_group_ids_by_layer([
                    (rid, rlbls) for rid, rlbls, _rp in t_roots if rid in t_root_pins
                ]),
                pinned_nodes=t_root_pins or None,
            )
            t_goal_statuses: dict[str, str] = {}
            if clean_group == "goal":
                t_live_roots = [
                    (rid, rlbls, rprops)
                    for rid, rlbls, rprops in t_roots
                    if not _is_work_retracted(rprops)
                ]
                t_goal_statuses = _goal_measurement_statuses(
                    sdk,
                    g,
                    t_live_roots,
                    registry=registry,
                    visibility=visibility,
                    include_drafts=eff_drafts,
                    pinned_nodes=t_root_pins or None,
                )
            for rid, rlbls, rprops in t_roots:
                if _is_work_retracted(rprops):
                    continue
                r_node = _model_project_node(
                    rprops, rlbls, caches=caches, registry=registry, meta_cache=meta_cache
                )
                entry: dict[str, Any] = {
                    "id": rid,
                    "title": r_node["title"],
                    "kind_label": r_node.get("kind_label") or clean_group.title(),
                }
                if clean_group == "goal" and rid in t_goal_statuses:
                    entry["measurement_status"] = t_goal_statuses[rid]
                stack = [rec["child_id"] for rec in t_root_children.get(rid, ())]
                visited: set[str] = set()
                while stack:
                    nid = stack.pop()
                    if nid in visited:
                        continue
                    visited.add(nid)
                    bucket = parent_groups_map.setdefault(nid, [])
                    if not any(existing.get("id") == rid for existing in bucket):
                        bucket.append(entry)
                    for gc in work_children_map.get(nid, ()):
                        stack.append(gc["child_id"])
        else:
            for wid, _wl, _wp in vis_candidates:
                if owners_map.get(wid):
                    dedup_owners: list[dict[str, Any]] = []
                    seen_owner_ids: set[str] = set()
                    for o in owners_map[wid]:
                        oid = o["id"]
                        if oid in seen_owner_ids:
                            continue
                        seen_owner_ids.add(oid)
                        dedup_owners.append({
                            "id": oid,
                            "title": o["title"],
                            "kind_label": o.get("kind_label") or "Owner",
                            "is_agent": bool(o.get("is_agent")),
                        })
                    parent_groups_map[wid] = dedup_owners

        scheduled_all: list[tuple[str, list[Any], dict[str, Any], dict[str, Any]]] = []
        unscheduled_all: list[tuple[str, list[Any], dict[str, Any], dict[str, Any]]] = []
        referenced_cycle_ids: set[str] = set()
        for wid, wlbls, wprops in vis_candidates:
            cyc = cycles_map.get(wid)
            sched = _build_work_schedule(wprops, wlbls, planning_cycle=cyc)
            if sched["planning_cycle"] and sched["planning_cycle"].get("id"):
                referenced_cycle_ids.add(str(sched["planning_cycle"]["id"]))
            if sched["is_scheduled"]:
                scheduled_all.append((wid, wlbls, wprops, sched))
            else:
                unscheduled_all.append((wid, wlbls, wprops, sched))

        scheduled_all.sort(
            key=lambda item: (
                _temporal_sort_key(
                    item[3]["valid_from"] or item[3]["valid_to"],
                    is_end=item[3]["valid_from"] is None,
                ),
                _temporal_sort_key(item[3]["valid_to"], is_end=True),
                str(item[2].get("name") or item[0]).lower(),
                item[0],
            )
        )
        unscheduled_all.sort(
            key=lambda item: (
                1 if _is_work_done(item[2]) else 0,
                str(item[2].get("name") or item[0]).lower(),
                item[0],
            )
        )
        sched_page = scheduled_all[off : off + cap]
        unsched_page = unscheduled_all[u_off : u_off + u_cap]
        page_entries = [*sched_page, *unsched_page]
        all_timeline_ids = {e[0] for e in scheduled_all} | {e[0] for e in unscheduled_all}
        tl_goal_statuses = _goal_measurement_statuses(
            sdk,
            g,
            [(e[0], e[1], e[2]) for e in page_entries],
            registry=registry,
            visibility=visibility,
            include_drafts=eff_drafts,
            pinned_nodes=work_pins or None,
        )

        def _build_timeline_item(
            entry: tuple[str, list[Any], dict[str, Any], dict[str, Any]],
        ) -> dict[str, Any]:
            wid, wlbls, wprops, sched = entry
            sub_all = [
                c
                for c in work_children_map.get(wid, ())
                if not _is_planning_cycle_node(
                    c["child_props"], c["child_labels"], planning_cycle_kinds
                )
            ]
            sub_vis = _visible_work_children(
                wid,
                sub_all,
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )
            return _work_node_payload(
                wprops,
                wlbls,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                owners=owners_map.get(wid, []),
                work_progress=_summarize_work_progress(sub_all),
                child_count=len(sub_vis),
                schedule=sched,
                parent_groups=parent_groups_map.get(wid, []),
                measurement_status=tl_goal_statuses.get(wid),
            )

        scheduled_items = [_build_timeline_item(e) for e in sched_page]
        unscheduled_items = [_build_timeline_item(e) for e in unsched_page]
        dependencies = _collect_work_dependencies(
            g,
            [e[0] for e in page_entries if e[0] in work_pins],
            visibility=visibility,
            layer_groups=_group_ids_by_layer([
                (e[0], e[1]) for e in page_entries if e[0] in work_pins
            ]),
            pinned_nodes=work_pins or None,
            within_ids=all_timeline_ids,
        )
        planning_cycles = _collect_planning_cycles_summary(
            cycle_candidates,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            include_drafts=eff_drafts,
            include_completed=eff_completed,
            visibility=visibility,
            referenced_ids=referenced_cycle_ids,
        )
        return {
            "mode": "timeline",
            "view": "timeline",
            "group_by": clean_group,
            "filters": filters_meta,
            "items": scheduled_items,
            "total_scheduled": len(scheduled_all),
            "limit": cap,
            "offset": off,
            "has_more": (off + len(scheduled_items)) < len(scheduled_all),
            "unscheduled": {
                "label": "Unscheduled / No target date",
                "collapsed_by_default": True,
                "items": unscheduled_items,
                "total_count": len(unscheduled_all),
                "limit": u_cap,
                "offset": u_off,
                "has_more": (u_off + len(unscheduled_items)) < len(unscheduled_all),
            },
            "planning_cycles": planning_cycles,
            "dependencies": dependencies,
            "hierarchy_predicates": sorted(structural_out | structural_in),
            "focus_options": focus_bar_options(
                sdk, include_drafts=eff_drafts, visibility=visibility
            ),
        }

    # Mode 2: Top-level grouped Work Cascade (roots + collapsed-by-default unlinked tray)
    filtered_roots: list[tuple[str, list[Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]] = []
    linked_to_root_ids: set[str] = set()
    if clean_group == "owner":
        (
            work_candidates,
            work_pins,
            work_gids,
            _all_work_ids,
            work_children_map,
        ) = _load_work_candidates(exclude_ids=None)
        admitted_roots, root_pins, raw_owner_children = _collect_owner_roots_from_work(
            g,
            work_candidates,
            work_pins,
            work_gids,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=visibility,
            include_drafts=eff_drafts,
        )
        # Owned work must never fall into "Unassigned / No owner" even if its owner is filtered out.
        linked_to_root_ids.update(
            rec["child_id"]
            for children in raw_owner_children.values()
            for rec in children
        )
        for rid, rlbls, rprops in admitted_roots:
            progress_children, vis_children = _select_owner_children(
                raw_owner_children.get(rid, []),
                work_children_map,
                owner_id=rid,
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )
            if not vis_children:
                continue
            filtered_roots.append((rid, rlbls, rprops, progress_children, vis_children))
    else:
        admitted_roots, root_pins, seen_roots = _load_roots_for_group(clean_group)
        (
            work_candidates,
            work_pins,
            _work_gids,
            _all_work_ids,
            work_children_map,
        ) = _load_work_candidates(exclude_ids=seen_roots)
        pinned_root_ids = [r[0] for r in admitted_roots if r[0] in root_pins]
        root_children_map = _batch_work_children(
            g,
            pinned_root_ids,
            structural_out=structural_out,
            structural_in=structural_in,
            registry=registry,
            caches=caches,
            visibility=visibility,
            parent_groups=_group_ids_by_layer([
                (rid, rlbls) for rid, rlbls, _rprops in admitted_roots if rid in root_pins
            ]),
            pinned_nodes=root_pins or None,
        )
        for rid, rlbls, rprops in admitted_roots:
            all_children = root_children_map.get(rid, [])
            vis_children = [
                c
                for c in all_children
                if _child_passes_lifecycle(
                    c["child_props"], include_drafts=eff_drafts, include_completed=eff_completed
                )
            ]
            if focus_allowed is not None:
                root_hit = rid in focus_allowed
                child_hits = [c for c in vis_children if c["child_id"] in focus_allowed]
                if not root_hit and not child_hits:
                    continue
                if not root_hit:
                    vis_children = child_hits
            # A root filtered by lifecycle is still kept when it has visible work
            # children, so active work is never orphaned or mislabeled as unlinked.
            if not _child_passes_lifecycle(
                rprops, include_drafts=eff_drafts, include_completed=eff_completed
            ) and not vis_children:
                continue
            for rec in all_children:
                linked_to_root_ids.add(rec["child_id"])
            filtered_roots.append((rid, rlbls, rprops, all_children, vis_children))

    filtered_roots.sort(
        key=lambda item: (
            0 if item[4] else 1,
            str(item[2].get("name") or item[0]).lower(),
        )
    )
    roots_page_raw = filtered_roots[off : off + cap]

    visible_root_child_ids = {
        rec["child_id"]
        for _rid, _rl, _rp, _ac, vc in filtered_roots
        for rec in vc
    }
    visible_work_ids = {
        wid
        for wid, _wl, wprops in work_candidates
        if _child_passes_lifecycle(
            wprops, include_drafts=eff_drafts, include_completed=eff_completed
        )
    }
    reachable_from_roots: set[str] = set(visible_root_child_ids)
    bfs_queue: list[str] = list(visible_root_child_ids)
    bfs_head = 0
    while bfs_head < len(bfs_queue):
        u = bfs_queue[bfs_head]
        bfs_head += 1
        for rec in work_children_map.get(u, ()):
            v = rec["child_id"]
            if (
                v in visible_work_ids
                and v not in reachable_from_roots
                and (focus_allowed is None or u in focus_allowed or v in focus_allowed)
            ):
                reachable_from_roots.add(v)
                bfs_queue.append(v)

    pre_unlinked: list[tuple[str, list[Any], dict[str, Any]]] = []
    for wid, wlbls, wprops in work_candidates:
        if wid in linked_to_root_ids or wid in reachable_from_roots:
            continue
        if not _child_passes_lifecycle(
            wprops, include_drafts=eff_drafts, include_completed=eff_completed
        ):
            continue
        if focus_allowed is not None:
            sub_children = work_children_map.get(wid, [])
            if wid not in focus_allowed and not any(c["child_id"] in focus_allowed for c in sub_children):
                continue
        pre_unlinked.append((wid, wlbls, wprops))

    work_name_by_id = {
        wid: str(wprops.get("name") or wid) for wid, _wl, wprops in work_candidates
    }
    unlinked_pool = {wid for wid, _wl, _wp in pre_unlinked}
    unlinked_child_edges: dict[str, list[str]] = {}
    for pid in unlinked_pool:
        targets = [
            rec["child_id"]
            for rec in _visible_work_children(
                pid,
                work_children_map.get(pid, ()),
                focus_allowed=focus_allowed,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
            )
            if rec["child_id"] in unlinked_pool and rec["child_id"] != pid
        ]
        if targets:
            unlinked_child_edges[pid] = targets
    nested_work_ids = _cycle_safe_nested_ids(
        unlinked_pool,
        unlinked_child_edges,
        order_key=lambda nid: (
            work_name_by_id.get(nid, nid).lower(),
            nid,
        ),
    )
    unlinked_candidates = [
        item for item in pre_unlinked if item[0] not in nested_work_ids
    ]

    unlinked_candidates.sort(
        key=lambda item: (
            1 if _is_work_done(item[2]) else 0,
            str(item[2].get("name") or item[0]).lower(),
        )
    )
    unlinked_page_raw = unlinked_candidates[u_off : u_off + u_cap]

    if clean_group == "owner":
        pinned_root_items = [(r[0], r[1]) for r in roots_page_raw if r[0] in root_pins]
        pinned_unlinked_items = [(u[0], u[1]) for u in unlinked_page_raw if u[0] in work_pins]
        root_owners_map = _collect_owners_for_entities(
            g,
            [item[0] for item in pinned_root_items],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_group_ids_by_layer(pinned_root_items),
            pinned_nodes=root_pins or None,
        )
        unlinked_owners_map = _collect_owners_for_entities(
            g,
            [item[0] for item in pinned_unlinked_items],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_group_ids_by_layer(pinned_unlinked_items),
            pinned_nodes=work_pins or None,
        )
        cycles_map = _collect_planning_cycles_for_entities(
            g,
            [item[0] for item in pinned_unlinked_items],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            visibility=visibility,
            layer_groups=_group_ids_by_layer(pinned_unlinked_items),
            pinned_nodes=work_pins or None,
        )
        dependencies = _collect_work_dependencies(
            g,
            [item[0] for item in pinned_unlinked_items],
            visibility=visibility,
            layer_groups=_group_ids_by_layer(pinned_unlinked_items),
            pinned_nodes=work_pins or None,
            within_ids={item[0] for item in pinned_unlinked_items},
        )
        delegated_agents_map = _collect_delegated_agents_for_owners(
            g,
            [item[0] for item in pinned_root_items],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_group_ids_by_layer(pinned_root_items),
            pinned_nodes=root_pins or None,
        )
    else:
        all_owner_pins = {**root_pins, **work_pins}
        pinned_page_items = [
            item
            for item in [
                *[(r[0], r[1]) for r in roots_page_raw],
                *[(u[0], u[1]) for u in unlinked_page_raw],
            ]
            if item[0] in all_owner_pins
        ]
        pinned_owner_ids = [item[0] for item in pinned_page_items]
        pinned_page_groups = _group_ids_by_layer(pinned_page_items)
        owners_map = _collect_owners_for_entities(
            g,
            pinned_owner_ids,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=pinned_page_groups,
            pinned_nodes=all_owner_pins or None,
        )
        root_owners_map = owners_map
        unlinked_owners_map = owners_map
        cycles_map = _collect_planning_cycles_for_entities(
            g,
            pinned_owner_ids,
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            visibility=visibility,
            layer_groups=pinned_page_groups,
            pinned_nodes=all_owner_pins or None,
        )
        dependencies = _collect_work_dependencies(
            g,
            pinned_owner_ids,
            visibility=visibility,
            layer_groups=pinned_page_groups,
            pinned_nodes=all_owner_pins or None,
            within_ids=set(pinned_owner_ids),
        )
        delegated_agents_map = {}

    mode2_goal_pins = {**work_pins, **root_pins}
    mode2_goal_statuses = _goal_measurement_statuses(
        sdk,
        g,
        [
            *[(r[0], r[1], r[2]) for r in roots_page_raw],
            *[(u[0], u[1], u[2]) for u in unlinked_page_raw],
        ],
        registry=registry,
        visibility=visibility,
        include_drafts=eff_drafts,
        pinned_nodes=mode2_goal_pins or None,
    )

    groups: list[dict[str, Any]] = []
    for rid, rlbls, rprops, all_children, vis_children in roots_page_raw:
        groups.append(
            _work_node_payload(
                rprops,
                rlbls,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                owners=root_owners_map.get(rid, []),
                work_progress=_summarize_work_progress(all_children),
                child_count=len(vis_children),
                schedule=(
                    None
                    if clean_group == "owner"
                    else _build_work_schedule(
                        rprops, rlbls, planning_cycle=cycles_map.get(rid)
                    )
                ),
                delegated_agents=(
                    delegated_agents_map.get(rid, []) if clean_group == "owner" else None
                ),
                is_agent=(
                    _is_agent_subject(
                        rprops, rlbls, caches=caches, registry=registry, meta_cache=meta_cache
                    )
                    if clean_group == "owner"
                    else None
                ),
                measurement_status=mode2_goal_statuses.get(rid),
            )
        )

    unlinked_items: list[dict[str, Any]] = []
    for wid, wlbls, wprops in unlinked_page_raw:
        sub_all = work_children_map.get(wid, [])
        sub_vis = _visible_work_children(
            wid,
            sub_all,
            focus_allowed=focus_allowed,
            include_drafts=eff_drafts,
            include_completed=eff_completed,
        )
        unlinked_items.append(
            _work_node_payload(
                wprops,
                wlbls,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                owners=unlinked_owners_map.get(wid, []),
                work_progress=_summarize_work_progress(sub_all),
                child_count=len(sub_vis),
                schedule=_build_work_schedule(
                    wprops, wlbls, planning_cycle=cycles_map.get(wid)
                ),
                measurement_status=mode2_goal_statuses.get(wid),
            )
        )

    return {
        "mode": "roots",
        "view": clean_view,
        "group_by": clean_group,
        "filters": filters_meta,
        "groups": groups,
        "total_groups": len(filtered_roots),
        "limit": cap,
        "offset": off,
        "has_more": (off + len(groups)) < len(filtered_roots),
        "unlinked": {
            "label": _work_unlinked_label(clean_group),
            "collapsed_by_default": True,
            "items": unlinked_items,
            "total_count": len(unlinked_candidates),
            "limit": u_cap,
            "offset": u_off,
            "has_more": (u_off + len(unlinked_items)) < len(unlinked_candidates),
        },
        "dependencies": dependencies,
        "hierarchy_predicates": sorted(structural_out | structural_in),
        "focus_options": focus_bar_options(
            sdk, include_drafts=eff_drafts, visibility=visibility
        ),
    }


# ── Wave 3A: Business Spine 4-Column Swimlane Matrix & Grounding Summary ─────

_SPINE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("markets_segments", "Markets & Segments"),
    ("pain_points_jobs", "Pain Points & Jobs"),
    ("products_features", "Products & Features"),
    ("journeys_workflows", "Journeys & Workflows"),
)
_SPINE_STRIPS: tuple[tuple[str, str], ...] = (
    ("marketing_positioning", "Marketing & Positioning"),
    ("system_architecture", "System Architecture"),
    ("governance_constraints", "Governance & Constraints"),
)

# ── Wave 3D: SKOS-metadata-first Spine taxonomy sets ────────────────────────
# Slug sets are matched against the entity kind's resolved `canonical_slug`,
# `ancestors`, and `exact_matches` (lowercased). Token sets are only used as a
# fallback for custom/runtime kinds the SKOS catalog does not declare.

#: Commitment-lens owned (`core:goal`, `core:strategy`, `core:plan`,
#: `core:outcome`, `core:indicator`, `core:target` + subtypes). These belong to
#: the dedicated Goals lens — never to a Spine column.
_SPINE_GOAL_LENS_SLUGS: frozenset[str] = frozenset({
    "core:goal",
    "core:strategy",
    "core:plan",
    "core:outcome",
    "core:indicator",
    "core:target",
    "core:strategydoc",
    "core:visiondoc",
    "core:plandoc",
    "portfolio:allocationtarget",
    "dev:dorametric",
})
#: Decisions lens owned (`core:decision` + decision document genre).
_SPINE_DECISION_LENS_SLUGS: frozenset[str] = frozenset({
    "core:decision",
    "core:decisiondoc",
})
#: Governance & Constraints strip: rules, standards, agreements, budgets,
#: conditions and mandates — never dumped into `products_features`.
_SPINE_GOVERNANCE_SLUGS: frozenset[str] = frozenset({
    "core:rule",
    "core:standard",
    "core:agreement",
    "core:budget",
    "core:spec",
    "venture:condition",
    "portfolio:mandate",
})
_SPINE_MARKET_SLUGS: frozenset[str] = frozenset({
    "product-strategy:market",
    "product-strategy:customersegment",
    "product-strategy:customer",
    "product-strategy:competitor",
    "marketing:audience",
    "core:user",
    "core:organization",
    "core:legalperson",
})
#: Internal operational actors — never customer-facing market actors (#17142),
#: excluded before the actor-family / Subject layer fallbacks.
_SPINE_INTERNAL_ACTOR_SLUGS: frozenset[str] = frozenset({
    "core:role",
    "core:agent",
    "core:team",
    "core:naturalperson",
})
_SPINE_PAIN_SLUGS: frozenset[str] = frozenset({
    "product-strategy:customerproblem",
    "product-strategy:jobtobedone",
    "product-strategy:requirement",
})
_SPINE_JOURNEY_SLUGS: frozenset[str] = frozenset({
    "product-strategy:userjourney",
    "product-strategy:usecase",
    "core:workflow",
})
_SPINE_PRODUCT_SLUGS: frozenset[str] = frozenset({
    "product-strategy:product",
    "product-strategy:feature",
    "product-strategy:capability",
    "product-strategy:valueproposition",
    "product-strategy:featurespec",
    "product-strategy:productspec",
    "finance:revenuestream",
    "dev:theme",
})
_SPINE_ARCH_SLUGS: frozenset[str] = frozenset({
    "product-strategy:component",
    "product-strategy:interface",
    "dev:software",
    "dev:infrastructure",
    "dev:database",
    "dev:api",
    "dev:architecturedoc",
    "dev:apispec",
})
#: Spine document genres (`:Source` carrying `documentKind`) — mapped before
#: ancestor rules so e.g. `architectureDoc` (ancestor `core:spec`) lands in
#: system architecture, not governance.
_SPINE_DOCUMENT_GENRE_BUCKETS: dict[str, tuple[str | None, str | None]] = {
    "marketing:brandguide": (None, "marketing_positioning"),
    "dev:architecturedoc": (None, "system_architecture"),
    "dev:apispec": (None, "system_architecture"),
    "product-strategy:featurespec": ("products_features", None),
    "product-strategy:productspec": ("products_features", None),
    "product-strategy:marketresearch": ("markets_segments", None),
    "product-strategy:competitiveanalysis": ("markets_segments", None),
    "core:spec": (None, "governance_constraints"),
    "core:research": (None, None),
}

_SPINE_MARKETS_TOKENS: frozenset[str] = frozenset({
    "customersegment",
    "segment",
    "market",
    "audience",
    "persona",
    "customerprofile",
    "customer",
    "competitor",
    "organization",
    "legalperson",
    "naturalperson",
    "user",
    "subject",
    "account",
    "buyer",
    "icp",
})
_SPINE_PAIN_TOKENS: frozenset[str] = frozenset({
    "customerproblem",
    "painpoint",
    "jobtobedone",
    "job",
    "jtbd",
    "need",
    "problem",
    "opportunity",
    "requirement",
    "friction",
    "challenge",
})
_SPINE_PRODUCTS_TOKENS: frozenset[str] = frozenset({
    "product",
    "feature",
    "capability",
    "offer",
    "offering",
    "pricing",
    "valueproposition",
    "revenuestream",
    "theme",
    "asset",
    "companystake",
})

#: Primary business-spine kinds surface ahead of internal operational/agent
#: kinds when contested/stage/grounding tie (Spine column priority).
_SPINE_PRIMARY_KINDS: frozenset[str] = frozenset({
    "product-strategy:product",
    "product-strategy:market",
    "product-strategy:customersegment",
    "gtm:icp",
    "product-strategy:customer",
    "product-strategy:competitor",
    "product-strategy:valueproposition",
    "product-strategy:capability",
    "product-strategy:feature",
    "finance:revenuestream",
    "product-strategy:customerproblem",
    "product-strategy:jobtobedone",
    "product-strategy:usecase",
    "product-strategy:userjourney",
})
_SPINE_INTERNAL_OPERATIONAL_KINDS: frozenset[str] = frozenset({
    "core:role",
    "core:agent",
    "core:team",
    "core:naturalperson",
    "core:tool",
    "core:workflow",
})


def _spine_kind_priority(*kinds: object) -> int:
    keys = {
        str(k).strip().lower()
        for k in kinds
        if isinstance(k, str) and k.strip()
    }
    if keys & _SPINE_PRIMARY_KINDS:
        return 0
    if keys & _SPINE_INTERNAL_OPERATIONAL_KINDS:
        return 2
    return 1
_SPINE_JOURNEYS_TOKENS: frozenset[str] = frozenset({
    "userjourney",
    "journey",
    "workflow",
    "process",
    "funnel",
    "onboarding",
    "usecase",
    "scenario",
    "flow",
    "skill",
    "tool",
    "playbook",
})
_SPINE_MARKETING_TOKENS: frozenset[str] = frozenset({
    "channel",
    "campaign",
    "messaging",
    "positioning",
    "brand",
    "brandguide",
    "keyword",
    "content",
    "narrative",
})
_SPINE_GOVERNANCE_TOKENS: frozenset[str] = frozenset({
    "rule",
    "standard",
    "agreement",
    "budget",
    "condition",
    "mandate",
    "policy",
    "governance",
    "constraint",
})
_SPINE_ARCH_TOKENS: frozenset[str] = frozenset({
    "infrastructure",
    "component",
    "interface",
    "service",
    "system",
    "api",
    "software",
    "datastore",
    "database",
    "integration",
    "architecture",
    "platform",
    "module",
    "pipeline",
})


def _norm_spine_token(raw: str | None) -> str:
    if not raw:
        return ""
    tail = str(raw).strip().rsplit(":", 1)[-1].lower()
    return re.sub(r"[^a-z0-9]+", "", tail)


def _classify_spine_bucket(
    raw_kind: str | None,
    kind_label: str | None,
    layer: str,
    meta: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Map an ``altitude == 'spine'`` entity into ``(column_id, strip_id)``.

    Wave 3D: classifies from resolved SKOS metadata (``canonical_slug``,
    ``ancestors``, ``exact_matches``, ``family``) FIRST, falling back to token
    heuristics only for custom/runtime kinds the catalog does not declare.
    ``products_features`` is NOT a catch-all sink: an entity that matches no
    column or strip returns ``(None, None)`` (e.g. Goals/Decisions lens items).
    """
    meta = meta or {}
    canonical = str(meta.get("canonical_slug") or raw_kind or "").strip().lower()
    ancestors = {
        str(a).strip().lower()
        for a in (meta.get("ancestors") or ())
        if isinstance(a, str) and a.strip()
    }
    exact = {
        str(e).strip().lower()
        for e in (meta.get("exact_matches") or ())
        if isinstance(e, str) and e.strip()
    }
    slugs = {s for s in (canonical, *ancestors, *exact) if s}
    raw_lower = str(raw_kind or "").strip().lower()
    label_lower = str(kind_label or "").strip().lower()
    tokens = [
        tok for tok in (
            _norm_spine_token(canonical),
            _norm_spine_token(raw_kind),
            _norm_spine_token(kind_label),
        ) if tok
    ]
    combined = f"{canonical} {raw_lower} {label_lower}"

    # 1. Commitment-lens owned kinds (Goals / Decisions lenses) — never a Spine column.
    if slugs & _SPINE_GOAL_LENS_SLUGS or slugs & _SPINE_DECISION_LENS_SLUGS:
        return None, None

    # 1b. Internal operational actors (roles/agents/teams/people) are harness,
    #     not customer-facing market actors — never a Business Map column (#17142).
    if (
        slugs & _SPINE_INTERNAL_ACTOR_SLUGS
        or canonical in _SPINE_INTERNAL_ACTOR_SLUGS
        or raw_lower in _SPINE_INTERNAL_ACTOR_SLUGS
    ):
        return None, None

    # 2. Spine document genres (explicit map — before ancestor rules so
    #    `architectureDoc` (ancestor `core:spec`) is architecture, not governance).
    if canonical in _SPINE_DOCUMENT_GENRE_BUCKETS:
        return _SPINE_DOCUMENT_GENRE_BUCKETS[canonical]

    # 3. Governance & Constraints strip — before pain/products so
    #    `venture:condition` (ancestor `product-strategy:requirement`) lands here.
    if canonical in _SPINE_GOVERNANCE_SLUGS or slugs & _SPINE_GOVERNANCE_SLUGS:
        return None, "governance_constraints"

    # 4. Marketing & Positioning strip; `marketing:audience` belongs to Markets.
    if "marketing:audience" in slugs:
        return "markets_segments", None
    if canonical.startswith("marketing:") or any(
        s.startswith("marketing:") for s in ancestors
    ):
        return None, "marketing_positioning"

    # 5. Core Spine columns from resolved SKOS slugs/ancestors/exact matches.
    if slugs & _SPINE_MARKET_SLUGS:
        return "markets_segments", None
    if slugs & _SPINE_ARCH_SLUGS:
        return None, "system_architecture"
    if slugs & _SPINE_PAIN_SLUGS:
        return "pain_points_jobs", None
    if slugs & _SPINE_JOURNEY_SLUGS:
        return "journeys_workflows", None
    if slugs & _SPINE_PRODUCT_SLUGS:
        return "products_features", None

    # 5b. Resolved SKOS kind-family fallback (metadata-first, before the raw
    #     token heuristics). Commitment-lens kinds stay unplaced, and
    #     `products_features` is NEVER a family sink.
    family = str(meta.get("family") or "").strip().lower()
    if family == "actor":
        return "markets_segments", None
    if family == "problem":
        return "pain_points_jobs", None
    if family == "governance":
        commitment = _SPINE_GOAL_LENS_SLUGS | _SPINE_DECISION_LENS_SLUGS
        if not (
            slugs & commitment
            or canonical in commitment
            or raw_lower in commitment
            or label_lower in commitment
        ):
            return None, "governance_constraints"

    # 6. Token heuristics — fallback ONLY for custom/runtime kinds not named
    #    above (a catalog kind the slug sets miss still gets a chance here).
    for tok in tokens:
        if tok in _SPINE_MARKETING_TOKENS:
            return None, "marketing_positioning"
        if tok in _SPINE_ARCH_TOKENS:
            return None, "system_architecture"
        if tok in _SPINE_GOVERNANCE_TOKENS:
            return None, "governance_constraints"
        if tok in _SPINE_MARKETS_TOKENS:
            return "markets_segments", None
        if tok in _SPINE_PAIN_TOKENS:
            return "pain_points_jobs", None
        if tok in _SPINE_JOURNEYS_TOKENS:
            return "journeys_workflows", None
        if tok in _SPINE_PRODUCTS_TOKENS:
            return "products_features", None

    if any(k in combined for k in ("marketing", "channel", "brand", "positioning", "messaging", "keyword")):
        return None, "marketing_positioning"
    if any(k in combined for k in ("infra", "service", "system", "api", "data store", "datastore", "integrat", "architect", "component", "interface", "software")):
        return None, "system_architecture"
    if any(k in combined for k in ("rule", "standard", "agreement", "budget", "mandate", "governance", "constraint", "policy")):
        return None, "governance_constraints"
    if any(k in combined for k in ("segment", "market", "persona", "customer", "competitor", "audience")):
        return "markets_segments", None
    if any(k in combined for k in ("pain", "job", "need", "problem", "opportunit", "require")):
        return "pain_points_jobs", None
    if any(k in combined for k in ("journey", "workflow", "process", "funnel", "onboard", "use case", "flow")):
        return "journeys_workflows", None
    if layer == "Subject":
        return "markets_segments", None
    return None, None


def _format_grounding_dict(
    raw_grounding: Mapping[str, Any],
    *,
    locked_in: bool,
) -> dict[str, Any]:
    """Format a computed structural grounding dict into the plain-English UI payload."""
    raw_stage = str(raw_grounding.get("stage") or "emerging").strip().lower()
    stage = "established" if raw_stage == "established" else "emerging"
    stage_label = "Established" if stage == "established" else "Emerging"

    distinct_sources = int(raw_grounding.get("distinct_sources") or 0)
    decision_links = int(raw_grounding.get("decision_links") or 0)
    goal_links = int(raw_grounding.get("goal_links") or 0)
    distinct_neighbor_kinds = int(raw_grounding.get("distinct_neighbor_kinds") or 0)
    score = float(raw_grounding.get("score") or 0.0)
    recency_factor = float(raw_grounding.get("recency_factor") or 1.0)

    if recency_factor >= 0.85:
        freshness_label = "Active recently"
    elif recency_factor >= 0.65:
        freshness_label = "Steady"
    else:
        freshness_label = "Needs refresh"

    parts: list[str] = []
    if distinct_sources > 0:
        parts.append(
            f"{distinct_sources} independent {'source' if distinct_sources == 1 else 'sources'}"
        )
    if decision_links > 0:
        parts.append(f"{decision_links} {'decision' if decision_links == 1 else 'decisions'}")
    if goal_links > 0:
        parts.append(f"{goal_links} {'goal' if goal_links == 1 else 'goals'}")

    if parts:
        if len(parts) == 1:
            joined = parts[0]
        elif len(parts) == 2:
            joined = f"{parts[0]} and {parts[1]}"
        else:
            joined = f"{', '.join(parts[:-1])}, and {parts[-1]}"
        how_summary = f"Backed by {joined}"
    else:
        how_summary = "Newly added — not yet corroborated across sources or decisions"

    return {
        "stage": stage,
        "stage_label": stage_label,
        "score": round(score, 4),
        "distinct_sources": distinct_sources,
        "decision_links": decision_links,
        "goal_links": goal_links,
        "distinct_neighbor_kinds": distinct_neighbor_kinds,
        "recency_factor": round(recency_factor, 4),
        "freshness_label": freshness_label,
        "locked_in": bool(locked_in),
        "how_established_summary": how_summary,
    }


def _format_grounding_payload(
    proj: Any,
    node_id: str,
    *,
    visibility: ReadVisibilityPolicy | None = None,
    supersession: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute plain-English 'How well-established' grounding payload (zero raw T0-T4/LLR/Staging).

    ``locked_in`` is gated on caller-visible supersession state (#16596 / perm-d7):
    a hidden challenge must not leak its existence through grounding.
    """
    from .probabilistic_supersession import fetch_node_grounding

    raw_grounding, _locked_in = fetch_node_grounding(proj, node_id, visibility=visibility)
    visible_locked_in = (
        bool(supersession.get("locked_in")) if isinstance(supersession, Mapping) else False
    )
    return _format_grounding_dict(raw_grounding, locked_in=visible_locked_in)


def _batch_compute_spine_grounding(
    g: Any,
    candidates: list[dict[str, Any]],
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, tuple[dict[str, Any], bool]]:
    """Compute structural grounding for all candidate Spine IDs in O(1) fixed Cypher queries."""
    from .ranking import compute_structural_grounding

    if not candidates:
        return {}

    cand_ids = [c["id"] for c in candidates]
    sources_by_id: dict[str, list[dict[str, Any]]] = {cid: [] for cid in cand_ids}
    seen_sids_by_id: dict[str, set[str]] = {cid: set() for cid in cand_ids}

    anchor_groups = _projection_anchor_groups(candidates)
    group_params = {
        f"{label.lower()}_{prop.lower()}_ids": ids
        for (label, prop), ids in anchor_groups.items()
    }
    src_map = _source_scalar_map("s")
    direct_arms: list[str] = []
    claim_arms: list[str] = []
    nbr_arms: list[str] = []
    for (label, prop), _ids in anchor_groups.items():
        if label not in _INDEXED_ENTITY_LAYER_LABELS:
            continue
        param = f"{label.lower()}_{prop.lower()}_ids"
        direct_arms.append(
            f"UNWIND ${param} AS nid MATCH (n:{label} {{{prop}: nid}}) WITH nid, n "
            "MATCH (n)-[:references|extractedFrom]->(s:Source) "
            f"RETURN DISTINCT nid AS nid, coalesce(s.id, s.url) AS sid, {src_map} AS sp"
        )
        direct_arms.append(
            f"UNWIND ${param} AS nid MATCH (n:{label} {{{prop}: nid}}) WITH nid, n "
            "MATCH (s:Source)-[:references]->(n) "
            f"RETURN DISTINCT nid AS nid, coalesce(s.id, s.url) AS sid, {src_map} AS sp"
        )
        claim_arms.append(
            f"UNWIND ${param} AS nid MATCH (n:{label} {{{prop}: nid}}) WITH nid, n "
            "MATCH (p:Point)-[:aboutObject|aboutSubject|aboutPoint|aboutEvent]->(n) "
            "MATCH (p)-[:references|extractedFrom]->(s:Source) "
            f"RETURN DISTINCT nid AS nid, p.id AS pid, coalesce(s.id, s.url) AS sid, {src_map} AS sp"
        )
        nbr_arms.append(
            f"UNWIND ${param} AS nid MATCH (n:{label} {{{prop}: nid}}) WITH nid, n "
            "MATCH (n)-[r]-(m) "
            "WHERE coalesce(m.id, m.eventId, m.url) IS NOT NULL "
            "AND m <> n "
            "AND NOT m:Source AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag "
            "RETURN DISTINCT nid AS nid, coalesce(m.id, m.eventId, m.url) AS mid, "
            "labels(m) AS lbls, m.objectKind AS okind, m.subjectKind AS skind, "
            "m.pointKind AS pkind, m.eventKind AS ekind"
        )

    # 1. Direct :Source provenance (both directions, matching fetch_node_sources)
    direct_src_rows = (
        g.ro_query(" UNION ".join(direct_arms), params=group_params).result_set
        if direct_arms else []
    )
    for nid, sid, sp in direct_src_rows:
        snid = str(nid or "")
        ssid = str(sid or "")
        if snid not in sources_by_id or not ssid or ssid in seen_sids_by_id[snid]:
            continue
        if not _admit_node(visibility, ssid):
            continue
        seen_sids_by_id[snid].add(ssid)
        props = dict(sp or {})
        props.setdefault("id", ssid)
        sources_by_id[snid].append(props)

    # 2. Inbound claim :Source provenance
    claim_src_rows = (
        g.ro_query(" UNION ".join(claim_arms), params=group_params).result_set
        if claim_arms else []
    )
    for nid, pid, sid, sp in claim_src_rows:
        snid = str(nid or "")
        spid = str(pid or "")
        ssid = str(sid or "")
        if snid not in sources_by_id or not ssid or ssid in seen_sids_by_id[snid]:
            continue
        if not _admit_node(visibility, spid) or not _admit_node(visibility, ssid):
            continue
        seen_sids_by_id[snid].add(ssid)
        props = dict(sp or {})
        props.setdefault("id", ssid)
        sources_by_id[snid].append(props)

    # 3. Cross-spine neighbor diversity (decisions, goals, distinct neighbor kinds)
    decision_links: dict[str, int] = {cid: 0 for cid in cand_ids}
    goal_ids: dict[str, set[str]] = {cid: set() for cid in cand_ids}
    neighbor_kinds: dict[str, set[str]] = {cid: set() for cid in cand_ids}
    seen_nbrs: dict[str, set[str]] = {cid: set() for cid in cand_ids}

    nbr_rows = (
        g.ro_query(" UNION ".join(nbr_arms), params=group_params).result_set
        if nbr_arms else []
    )
    for nid, mid, lbls, okind, skind, pkind, ekind in nbr_rows:
        snid = str(nid or "")
        smid = str(mid or "")
        if snid not in seen_nbrs or not smid or smid in seen_nbrs[snid]:
            continue
        if not _admit_node(visibility, smid):
            continue
        seen_nbrs[snid].add(smid)
        lbl_set = set(lbls or ())
        kind_raw = str(okind or skind or pkind or ekind or "").strip().lower()
        if "Event" in lbl_set and (
            kind_raw in ("decision", "core:decision", "decision_event")
            or "decision" in kind_raw
        ):
            decision_links[snid] += 1
        if kind_raw in ("goal", "core:goal") or kind_raw.endswith(":goal"):
            goal_ids[snid].add(smid)
        if kind_raw:
            neighbor_kinds[snid].add(kind_raw)
        elif lbl_set:
            neighbor_kinds[snid].add(sorted(lbl_set)[0])

    # Decision/Event candidates use the same linked-goal definition as the
    # Sources & History grounding (see decision_linked_goal_ids).
    event_ids = [str(c.get("id")) for c in candidates if str(c.get("layer") or "").lower() == "event"]
    if event_ids:
        linked_goals = decision_linked_goal_ids(
            g, event_ids, visibility=visibility, registry=_safe_registry()
        )
        for eid in event_ids:
            goal_ids[eid] = set(linked_goals.get(eid, set()))

    out: dict[str, tuple[dict[str, Any], bool]] = {}
    for cand in candidates:
        cid = cand["id"]
        raw_props = cand["raw_props"]
        created = raw_props.get("createdAt")
        updated = raw_props.get("updatedAt")
        last_active = str(updated or created) if (updated or created) else None
        locked_in = bool(raw_props.get("supersessionLockedIn"))
        raw_grounding = compute_structural_grounding(
            sources=sources_by_id[cid],
            decision_links=decision_links[cid],
            goal_links=len(goal_ids[cid]),
            distinct_neighbor_kinds=len(neighbor_kinds[cid]),
            last_active_at=last_active,
        )
        out[cid] = (raw_grounding, locked_in)
    return out


def _spine_raw_kinds(caches: Sequence[Any], registry: Any) -> set[str]:
    """Lowercased raw kind spellings whose resolved SKOS altitude is spine.

    Enumerates every spelling the metadata resolver can resolve (cache
    slug/pref/alt/id fields, the deterministic TABLE_KIND_MAPS aliases, and
    LEGACY_KIND_ALIASES) and runs EACH through :func:`_resolve_kind_metadata`,
    so legacy aliases, superseded-to-spine concepts and pack spellings agree
    with the Python resolver instead of guessing from live records alone.
    """
    cache_key = (id(registry), tuple(id(c) for c in caches))
    with _SPINE_RAW_KINDS_LOCK:
        hit = _SPINE_RAW_KINDS_CACHE.get(cache_key)
    if hit is not None and hit[1] is registry and len(hit[2]) == len(caches) and all(
        a is b for a, b in zip(hit[2], caches, strict=True)
    ):
        return set(hit[0])

    seeds: set[str] = set()
    for cache in caches:
        concepts = getattr(cache, "_concepts", None)
        if not isinstance(concepts, Mapping):
            continue
        for rec in concepts.values():
            for attr in ("slug", "pref_label", "id"):
                val = getattr(rec, attr, None)
                if isinstance(val, str) and val.strip():
                    seeds.add(val.strip())
                    if ":" in val:
                        seeds.add(val.split(":", 1)[1])
            for alt_label in getattr(rec, "alt_labels", None) or ():
                if isinstance(alt_label, str) and alt_label.strip():
                    seeds.add(alt_label.strip())
    with contextlib.suppress(Exception):
        from .skos_kind_resolver import TABLE_KIND_MAPS

        for mapping in TABLE_KIND_MAPS.values():
            for spelling in mapping:
                if isinstance(spelling, str) and spelling.strip():
                    seeds.add(spelling.strip())
    with contextlib.suppress(Exception):
        from .pack_registry import LEGACY_KIND_ALIASES

        for current, aliases in LEGACY_KIND_ALIASES.items():
            if isinstance(current, str) and current.strip():
                seeds.add(current.strip())
            for alias in aliases or ():
                if isinstance(alias, str) and alias.strip():
                    seeds.add(alias.strip())

    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    spine: set[str] = set()
    for seed in seeds:
        lowered = seed.lower()
        for layer in ("Object", "Subject", "Source"):
            with contextlib.suppress(Exception):
                meta = _resolve_kind_metadata(
                    seed,
                    layer,
                    caches=caches,
                    registry=registry,
                    meta_cache=meta_cache,
                )
                if meta.get("altitude") == "spine":
                    spine.add(lowered)
                    break
    with _SPINE_RAW_KINDS_LOCK:
        if len(_SPINE_RAW_KINDS_CACHE) >= _CACHE_MAX:
            _SPINE_RAW_KINDS_CACHE.clear()
        _SPINE_RAW_KINDS_CACHE[cache_key] = (frozenset(spine), registry, caches)
    return spine


def business_spine_projection(
    sdk: Any,
    *,
    goal_id: str | None = None,
    q: str | None = None,
    stage: str | None = None,
    contested_only: bool = False,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    include_drafts: bool = False,
    limit: int = 200,
    offset: int = 0,
    can_write: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
    promotion_policy: PromotionAuthorityPolicy | None = None,
    write_authority_policy: WriteAuthorityPolicy | None = None,
) -> dict[str, Any]:
    """Wave 3A Business Spine 4-column swimlane matrix + 3 collapsible strips.

    Strictly filters to ``altitude == 'spine'`` (0 Daily Ops items), computes
    derived Structural Groundedness, caller-visible probabilistic supersession
    state (enforcing ``#16596`` / ``perm-d7`` non-interference), per-item
    ``capabilities``, and cross-column Spine ``neighbors`` for hover/click-to-trace.
    """
    from .probabilistic_supersession import read_visible_supersession_state

    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()

    cap = max(1, min(int(limit or 200), 500))
    off = max(0, int(offset or 0))
    eff_drafts, eff_completed, lifecycle_norm = _resolve_lifecycle_flags(
        lifecycle, include_drafts=include_drafts, include_completed=False
    )
    clean_goal_id = str(goal_id or "").strip()
    needle = (q or "").strip().lower()
    stage_filter = (stage or "").strip().lower()
    if stage_filter not in ("emerging", "established"):
        stage_filter = ""

    if _graph_is_empty(g):
        filters_payload = {
            "goal_id": clean_goal_id or None,
            "q": (q or "").strip() or None,
            "stage": stage_filter or None,
            "contested_only": bool(contested_only),
            "product": product or None,
            "segment": segment or None,
            "owner": owner or None,
            "lifecycle": lifecycle_norm,
        }
        return {
            "columns": [
                {"id": col_id, "label": col_label, "items": [], "total": 0}
                for col_id, col_label in _SPINE_COLUMNS
            ],
            "strips": [
                {"id": st_id, "label": st_label, "items": [], "total": 0}
                for st_id, st_label in _SPINE_STRIPS
            ],
            "items": [],
            "total_count": 0,
            "contested_count": 0,
            "established_count": 0,
            "emerging_count": 0,
            "limit": cap,
            "offset": off,
            "truncated": False,
            "filters": filters_payload,
            "focus_options": _empty_focus_options(),
        }

    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}

    allowed_ids = _focus_filter_allowed_ids(
        g,
        product=product,
        segment=segment,
        owner=owner,
        visibility=visibility,
    )

    goal_scope_ids: set[str] | None = None
    if clean_goal_id:
        if not _admit_node(visibility, clean_goal_id):
            goal_scope_ids = set()
        else:
            goal_scope_ids = {clean_goal_id}
            goal_node = _resolve_indexed_anchor_node(g, clean_goal_id)
            goal_anchor = (goal_node[0], goal_node[1]) if goal_node is not None else None
            goal_gid = goal_node[2] if goal_node is not None else None
            g_rows_1 = (
                g.ro_query(
                    _anchored_bodies(
                        "g", "gid",
                        [
                            (
                                "MATCH (g)-[r]-(m) "
                                "WHERE coalesce(m.id, m.eventId, m.url) IS NOT NULL "
                                f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                                f"AND {_NON_OPERATOR_CLAUSE.replace('n.', 'm.')} "
                                "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag "
                                "AND NOT m:Source AND NOT m:GraphEvent "
                                "RETURN DISTINCT coalesce(m.id, m.eventId, m.url)"
                            )
                        ],
                        goal_anchor,
                        gid_param="_goal_gid",
                    ),
                    params={"gid": clean_goal_id, "_goal_gid": goal_gid},
                ).result_set
                if goal_anchor is not None and goal_gid is not None
                else []
            )
            for (m_id,) in g_rows_1:
                if m_id and _admit_node(visibility, str(m_id)):
                    goal_scope_ids.add(str(m_id))

            g_rows_2 = (
                g.ro_query(
                    _anchored_bodies(
                        "g", "gid",
                        [
                            (
                                "MATCH (g)-[r1]-(mid)-[r2]-(m) "
                                "WHERE coalesce(mid.id, mid.eventId, mid.url) IS NOT NULL "
                                "AND coalesce(m.id, m.eventId, m.url) IS NOT NULL "
                                "AND coalesce(m.id, m.eventId, m.url) <> $gid "
                                f"AND NOT type(r1) IN [{_SKOS_REL_CYPHER}] "
                                f"AND NOT type(r2) IN [{_SKOS_REL_CYPHER}] "
                                f"AND {_NON_OPERATOR_CLAUSE.replace('n.', 'mid.')} "
                                f"AND {_NON_OPERATOR_CLAUSE.replace('n.', 'm.')} "
                                "AND NOT mid:Concept AND NOT mid:ConceptScheme AND NOT mid:Tag "
                                "AND NOT mid:Source AND NOT mid:GraphEvent "
                                "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag "
                                "AND NOT m:Source AND NOT m:GraphEvent "
                                "RETURN DISTINCT coalesce(mid.id, mid.eventId, mid.url), "
                                "coalesce(m.id, m.eventId, m.url)"
                            )
                        ],
                        goal_anchor,
                        gid_param="_goal_gid",
                    ),
                    params={"gid": clean_goal_id, "_goal_gid": goal_gid},
                ).result_set
                if goal_anchor is not None and goal_gid is not None
                else []
            )
            for mid_id, m_id in g_rows_2:
                if (
                    mid_id
                    and m_id
                    and _admit_node(visibility, str(mid_id))
                    and _admit_node(visibility, str(m_id))
                ):
                    goal_scope_ids.add(str(m_id))

    # Query candidate live/draft entities across Object & Subject (documents
    # ride the :Source(documentKind) arm below — D10 retired :Document).
    spine_map = _spine_candidate_scalar_map("n")
    spine_kinds = sorted(_spine_raw_kinds(caches, registry))
    kind_filter = (
        "AND (toLower(n.objectKind) IN $spine_kinds "
        "OR toLower(n.subjectKind) IN $spine_kinds "
        "OR toLower(n.documentKind) IN $spine_kinds) "
        if spine_kinds else "AND false "
    )
    kind_params: dict[str, Any] = (
        {"spine_kinds": spine_kinds} if spine_kinds else {}
    )
    spine_arms: list[str] = []
    for label in ("Object", "Subject"):
        spine_arms.append(
            f"MATCH (n:{label}) "
            f"WHERE {_NON_OPERATOR_CLAUSE} "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            f"{kind_filter}"
            f"RETURN labels(n) AS lbls, {spine_map} AS props"
        )
    spine_arms.append(
        "MATCH (n:Source) WHERE n.documentKind IS NOT NULL "
        f"AND {_NON_OPERATOR_CLAUSE} "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
        f"{kind_filter}"
        f"RETURN labels(n) AS lbls, {spine_map} AS props"
    )
    rows = g.ro_query(
        " UNION ALL ".join(spine_arms), params=kind_params
    ).result_set

    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    kind_priority_by_id: dict[str, int] = {}

    for lbls, raw_props in rows:
        if not isinstance(raw_props, Mapping):
            continue
        eid = _entity_id_of(raw_props)
        if not eid or eid in seen_ids:
            continue
        if not _admit_node(visibility, eid):
            continue
        if allowed_ids is not None and eid not in allowed_ids:
            continue
        if goal_scope_ids is not None and eid not in goal_scope_ids:
            continue

        # Lifecycle filtering: keep active; optionally include drafts / completed;
        # always exclude retracted. Note: superseded nodes are excluded from active
        # matrix cards unless lifecycle includes completed/all.
        if _is_work_retracted(raw_props):
            continue
        status_norm = str(raw_props.get("status") or "").strip().lower()
        if status_norm == "draft" and not eff_drafts:
            continue
        if is_terminal_status(
            status_norm,
            bool(raw_props.get("outdated")),
            is_closed=raw_props.get("isClosed"),
            stage_slot=raw_props.get("pipelineSlot"),
        ) and not eff_completed:
            continue
        if _is_work_done(raw_props) and not eff_completed:
            continue

        layer = _primary_layer(lbls)
        raw_kind = _raw_kind_of(raw_props, lbls)
        meta = _resolve_kind_metadata(
            raw_kind, layer, caches=caches, registry=registry, meta_cache=meta_cache
        )
        altitude = meta.get("altitude")
        if altitude != "spine":
            continue

        seen_ids.add(eid)
        kind_label = str(
            meta.get("pref_label") or _kind_display_label(raw_kind, lbls, registry=registry)
        )
        column_id, strip_id = _classify_spine_bucket(
            raw_kind, kind_label, layer, meta=meta
        )
        if column_id is None and strip_id is None:
            continue
        kind_priority_by_id[eid] = _spine_kind_priority(
            raw_kind, meta.get("canonical_slug")
        )
        name = str(
            raw_props.get("name")
            or raw_props.get("title")
            or raw_props.get("content")
            or eid
        ).strip()
        if _spine_label_is_code_or_noise(name):
            continue
        description = str(raw_props.get("description") or raw_props.get("content") or "").strip()

        if needle:
            haystack = f"{name} {description} {kind_label}".lower()
            if needle not in haystack:
                continue

        candidates.append({
            "id": eid,
            "raw_props": raw_props,
            "layer": layer,
            "raw_kind": raw_kind,
            "kind_label": kind_label,
            "meta": meta,
            "name": name,
            "description": description,
            "status_norm": status_norm,
            "column_id": column_id,
            "strip_id": strip_id,
        })

    # Batch grounding signal collection in O(1) fixed Cypher queries (zero N+1 per-node queries).
    groundings_by_id = _batch_compute_spine_grounding(g, candidates, visibility=visibility)

    raw_cards: list[dict[str, Any]] = []
    for cand in candidates:
        eid = cand["id"]
        raw_props = cand["raw_props"]
        raw_grounding, locked_in = groundings_by_id[eid]
        supersession = read_visible_supersession_state(
            proj,
            raw_props,
            visibility=visibility,
            precomputed_grounding=(raw_grounding, locked_in),
        )
        grounding = _format_grounding_dict(
            raw_grounding,
            locked_in=bool(supersession.get("locked_in"))
            if isinstance(supersession, Mapping)
            else False,
        )
        if stage_filter and grounding["stage"] != stage_filter:
            continue

        if contested_only and (not supersession or supersession.get("band") == "settled"):
            continue

        column_id, strip_id = cand["column_id"], cand["strip_id"]
        item_caps = resolve_item_capabilities(
            eid,
            can_write=can_write,
            promotion_policy=promotion_policy,
            write_authority_policy=write_authority_policy,
        )

        raw_cards.append({
            "id": eid,
            "name": cand["name"],
            "title": cand["name"],
            "description": cand["description"],
            "layer": cand["layer"],
            "kind_label": cand["kind_label"],
            "altitude": "spine",
            "status": cand["status_norm"] or "live",
            "is_draft": cand["status_norm"] == "draft",
            "column": column_id,
            "strip": strip_id,
            "grounding": grounding,
            "supersession": supersession,
            "capabilities": item_caps,
            "neighbors": [],
        })

    # Deterministic sort: contested first, then primary business-spine kinds ahead of
    # other/operational kinds (#17142), then grounding score desc, then name.
    def _sort_key(card: Mapping[str, Any]) -> tuple[Any, ...]:
        sup = card.get("supersession")
        is_contested = 0 if (isinstance(sup, Mapping) and sup.get("band") != "settled") else 1
        gr = card.get("grounding") or {}
        score_neg = -float(gr.get("score") or 0.0)
        kind_priority = kind_priority_by_id.get(str(card.get("id") or ""), 1)
        return (
            is_contested,
            kind_priority,
            score_neg,
            str(card.get("name") or "").lower(),
            str(card.get("id") or ""),
        )

    raw_cards.sort(key=_sort_key)

    total_count = len(raw_cards)
    contested_count = sum(
        1
        for c in raw_cards
        if isinstance(c.get("supersession"), Mapping) and c["supersession"].get("band") != "settled"
    )
    established_count = sum(1 for c in raw_cards if (c.get("grounding") or {}).get("stage") == "established")
    emerging_count = total_count - established_count

    # Balanced per-bucket ordering: round-robin across every non-empty column first,
    # then every non-empty strip, preserving each bucket's internal sort order. A large
    # bucket (e.g. hundreds of workflows or standards) can no longer starve the others
    # out of the 200-card page, and offset pagination stays deterministic.
    bucket_order: list[tuple[str, str]] = [
        *(("column", col_id) for col_id, _ in _SPINE_COLUMNS),
        *(("strip", st_id) for st_id, _ in _SPINE_STRIPS),
    ]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {
        key: [] for key in bucket_order
    }
    for card in raw_cards:
        if card.get("column"):
            key = ("column", str(card["column"]))
        elif card.get("strip"):
            key = ("strip", str(card["strip"]))
        else:
            continue
        grouped.setdefault(key, []).append(card)
    non_empty = [key for key in bucket_order if grouped.get(key)]
    if len(non_empty) > 1:
        balanced: list[dict[str, Any]] = []
        positions = {key: 0 for key in non_empty}
        while True:
            progressed = False
            for key in non_empty:
                idx = positions[key]
                bucket = grouped[key]
                if idx < len(bucket):
                    balanced.append(bucket[idx])
                    positions[key] = idx + 1
                    progressed = True
            if not progressed:
                break
        raw_cards = balanced

    page_cards = raw_cards[off : off + cap]
    truncated = (off + len(page_cards)) < total_count

    # Batch supersession candidate title lookup using label-indexed UNWIND arms.
    sup_cand_ids = sorted({
        str(c["supersession"]["new_id"])
        for c in page_cards
        if isinstance(c.get("supersession"), Mapping) and c["supersession"].get("new_id")
    })
    if sup_cand_ids:
        title_arms: list[str] = []
        title_params = {
            _layer_id_param(label): sup_cand_ids
            for label in ("Object", "Subject", "Point", "Event", "Source")
        }
        for label in ("Object", "Subject", "Point", "Event", "Source"):
            param = _layer_id_param(label)
            for prop in _layer_prop_arms(label):
                title_arms.append(
                    f"UNWIND ${param} AS cid MATCH (c:{label} {{{prop}: cid}}) "
                    "RETURN cid AS cid, c.name AS cname, c.title AS ctitle, c.content AS ccontent"
                )
        cand_title_rows = g.ro_query(
            " UNION ".join(title_arms), params=title_params,
        ).result_set
        cand_titles: dict[str, str] = {}
        for cid, cname, ctitle, ccontent in cand_title_rows or ():
            scid = str(cid or "")
            if scid:
                cand_titles[scid] = str(cname or ctitle or ccontent or scid)
        for card in page_cards:
            sup = card.get("supersession")
            if isinstance(sup, Mapping) and sup.get("new_id"):
                new_id = str(sup["new_id"])
                if new_id in cand_titles:
                    card["supersession"] = {**sup, "new_title": cand_titles[new_id]}

    # Populate cross-column Spine neighbors in a single batched ro_query (zero hairball at rest;
    # frontend uses `neighbors` for hover/click-to-trace).
    page_ids = [c["id"] for c in page_cards]
    if len(page_ids) >= 2:
        nbr_map: dict[str, set[str]] = {cid: set() for cid in page_ids}
        page_id_set = set(page_ids)
        nbr_arms: list[str] = []
        page_groups = _projection_layer_groups(page_cards)
        nbr_params = {_layer_id_param(label): ids for label, ids in page_groups.items()}
        for label in page_groups:
            param = _layer_id_param(label)
            for prop in _layer_prop_arms(label):
                nbr_arms.append(
                    f"UNWIND ${param} AS aid MATCH (a:{label} {{{prop}: aid}}) WITH aid, a "
                    "MATCH (a)-[r]-(b) "
                    "WHERE coalesce(b.id, b.eventId, b.url) IS NOT NULL "
                    f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                    "RETURN DISTINCT aid AS aid, coalesce(b.id, b.eventId, b.url) AS bid"
                )
        edge_rows = (
            g.ro_query(" UNION ".join(nbr_arms), params=nbr_params).result_set
            if nbr_arms else []
        )
        for aid, bid in edge_rows or ():
            sa, sb = str(aid or ""), str(bid or "")
            if sa in nbr_map and sb in page_id_set and sa != sb:
                nbr_map[sa].add(sb)
                nbr_map[sb].add(sa)
        for card in page_cards:
            card["neighbors"] = sorted(nbr_map.get(card["id"], ()))

    columns_payload = []
    for col_id, col_label in _SPINE_COLUMNS:
        col_items = [c for c in page_cards if c["column"] == col_id]
        columns_payload.append({
            "id": col_id,
            "label": col_label,
            "items": col_items,
            "total": sum(1 for c in raw_cards if c["column"] == col_id),
        })

    strips_payload = []
    for st_id, st_label in _SPINE_STRIPS:
        st_items = [c for c in page_cards if c["strip"] == st_id]
        strips_payload.append({
            "id": st_id,
            "label": st_label,
            "items": st_items,
            "total": sum(1 for c in raw_cards if c["strip"] == st_id),
        })

    return {
        "columns": columns_payload,
        "strips": strips_payload,
        "items": page_cards,
        "total_count": total_count,
        "contested_count": contested_count,
        "established_count": established_count,
        "emerging_count": emerging_count,
        "limit": cap,
        "offset": off,
        "truncated": truncated,
        "filters": {
            "goal_id": clean_goal_id or None,
            "q": (q or "").strip() or None,
            "stage": stage_filter or None,
            "contested_only": bool(contested_only),
            "product": product or None,
            "segment": segment or None,
            "owner": owner or None,
            "lifecycle": lifecycle_norm,
        },
        "focus_options": focus_bar_options(
            sdk, include_drafts=eff_drafts, visibility=visibility
        ),
    }


_INTERNAL_ACTOR_KIND_SLUGS: frozenset[str] = frozenset({
    "naturalperson",
    "core:naturalperson",
    "team",
    "core:team",
    "role",
    "core:role",
    "organization",
    "core:organization",
    "legalperson",
    "core:legalperson",
})


def _closed_work_sort_key(props: Mapping[str, Any], title: str, eid: str) -> tuple[str, str, str]:
    """Newest-closed sort key for goal work items (descending timestamp string)."""
    for field in ("endedAt", "completedAt", "validTo", "updatedAt", "createdAt"):
        val = props.get(field)
        if isinstance(val, str) and val.strip():
            return (val.strip(), title.lower(), eid)
    return ("", title.lower(), eid)


def _is_goal_kind_node(
    props: Mapping[str, Any],
    goal_kinds_lower: set[str],
) -> bool:
    for key in ("objectKind", "pointKind"):
        raw = props.get(key)
        if isinstance(raw, str) and raw.strip().lower() in goal_kinds_lower:
            return True
    return False


def _collect_goal_work_items_raw(
    g: Any,
    goal_ids: Sequence[str],
    *,
    goal_kinds_lower: set[str],
    caches: tuple[Any, ...],
    registry: Any,
    include_drafts: bool,
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Return ``{goal_id: (open_recs, closed_recs)}`` for directly linked non-goal work."""
    ids = [gid for gid in dict.fromkeys(goal_ids) if isinstance(gid, str) and gid]
    out: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {
        gid: ([], []) for gid in ids
    }
    if not ids:
        return out
    structural_out, structural_in = _work_hierarchy_predicates(registry, group_by="goal")
    batched = _batch_work_children(
        g,
        ids,
        structural_out=structural_out,
        structural_in=structural_in,
        registry=registry,
        caches=caches,
        visibility=visibility,
        parent_groups=layer_groups,
        pinned_nodes=pinned_nodes,
    )
    for gid in ids:
        open_recs: list[dict[str, Any]] = []
        closed_recs: list[dict[str, Any]] = []
        seen_cids: set[str] = set()
        for rec in batched.get(gid, ()):
            cid = str(rec.get("child_id") or "")
            if not cid or cid in seen_cids or not _admit_node(visibility, cid):
                continue
            props = rec.get("child_props") or {}
            if _is_work_retracted(props) or _is_goal_kind_node(props, goal_kinds_lower):
                continue
            if not include_drafts and status_as_reported(props.get("status")) == "draft":
                continue
            seen_cids.add(cid)
            if _is_work_done(props):
                closed_recs.append(rec)
            else:
                open_recs.append(rec)
        out[gid] = (open_recs, closed_recs)
    return out


def _collect_goal_work_counts(
    g: Any,
    goal_ids: Sequence[str],
    *,
    goal_kinds_lower: set[str],
    caches: tuple[Any, ...],
    registry: Any,
    include_drafts: bool,
    visibility: ReadVisibilityPolicy | None,
    layer_groups: Mapping[str, Sequence[str]] | None = None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, dict[str, int]]:
    """Batch count directly linked open/closed non-goal work items per goal."""
    by_goal = _collect_goal_work_items_raw(
        g,
        goal_ids,
        goal_kinds_lower=goal_kinds_lower,
        caches=caches,
        registry=registry,
        include_drafts=include_drafts,
        visibility=visibility,
        layer_groups=layer_groups,
        pinned_nodes=pinned_nodes,
    )
    return {
        gid: {
            "open_work_count": len(open_recs),
            "closed_work_count": len(closed_recs),
        }
        for gid, (open_recs, closed_recs) in by_goal.items()
    }


def _project_work_item_rec(
    rec: Mapping[str, Any],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    owners_map: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    props = dict(rec.get("child_props") or {})
    labels = list(rec.get("child_labels") or ["Object"])
    node = _model_project_node(props, labels, caches=caches, registry=registry, meta_cache=meta_cache)
    nid = str(rec.get("child_id") or node.get("id") or "")
    done = _is_work_done(props)
    return {
        **node,
        "id": nid,
        "is_done": done,
        "predicate": rec.get("predicate"),
        "display_label": rec.get("display_label"),
        "owners": list((owners_map or {}).get(nid, ())),
        "updated_at": props.get("updatedAt") or props.get("createdAt"),
        "ended_at": props.get("endedAt") or props.get("completedAt") or props.get("validTo"),
    }


def goal_work_items_projection(
    sdk: Any,
    goal_id: str,
    *,
    open_limit: int = 5,
    open_offset: int = 0,
    closed_limit: int = 5,
    closed_offset: int = 0,
    include_drafts: bool = False,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Paginated open & recently closed work items linked to a single Goal (#17152)."""
    clean_gid = (goal_id or "").strip()
    if not clean_gid:
        raise SenseMakingNotFoundError("Goal id is required")
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)

    resolved = _ro_resolve_entity_with_gid(g, clean_gid, caches=caches, registry=registry)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Goal not found: {clean_gid!r}")
    g_labels, g_props, g_gid = resolved
    canonical_gid = _entity_id_of(g_props) or clean_gid
    if not _admit_node(visibility, canonical_gid) or _is_work_retracted(g_props):
        raise SenseMakingNotFoundError(f"Goal not found: {clean_gid!r}")

    goal_kinds = (
        sorted(set(registry.read_filter_kinds("goal")))
        if registry is not None
        else ["goal", "core:goal"]
    )
    goal_kinds_lower = {str(k).strip().lower() for k in goal_kinds if k}
    if (
        not any(lbl in ("Object", "Point") for lbl in g_labels)
        or is_operator_node(g_props)
        or not _is_goal_kind_node(g_props, goal_kinds_lower)
        or (not include_drafts and status_as_reported(g_props.get("status")) == "draft")
    ):
        raise SenseMakingNotFoundError(f"Goal not found: {clean_gid!r}")
    g_pin = _pin_for_node(g_labels, g_props, g_gid)
    raw_by_goal = _collect_goal_work_items_raw(
        g,
        [canonical_gid],
        goal_kinds_lower=goal_kinds_lower,
        caches=caches,
        registry=registry,
        include_drafts=bool(include_drafts),
        visibility=visibility,
        layer_groups=_group_ids_by_layer([(canonical_gid, g_labels)]),
        pinned_nodes={canonical_gid: g_pin} if g_pin is not None else None,
    )
    open_recs, closed_recs = raw_by_goal.get(canonical_gid, ([], []))

    def _rec_title(rec: Mapping[str, Any]) -> str:
        pr = rec.get("child_props") or {}
        return str(pr.get("name") or pr.get("title") or pr.get("content") or rec.get("child_id") or "")

    open_recs.sort(key=lambda r: (_rec_title(r).lower(), str(r.get("child_id") or "")))
    closed_recs.sort(
        key=lambda r: _closed_work_sort_key(
            r.get("child_props") or {}, _rec_title(r), str(r.get("child_id") or "")
        ),
        reverse=True,
    )

    o_cap = max(1, min(int(open_limit or 5), 100))
    o_off = max(0, int(open_offset or 0))
    c_cap = max(1, min(int(closed_limit or 5), 100))
    c_off = max(0, int(closed_offset or 0))
    open_slice = open_recs[o_off : o_off + o_cap]
    closed_slice = closed_recs[c_off : c_off + c_cap]

    owner_query_ids = [canonical_gid]
    owner_groups_pairs: list[tuple[str, Sequence[Any]]] = [(canonical_gid, g_labels)]
    owner_pins: dict[str, tuple] = {}
    if g_pin is not None:
        owner_pins[canonical_gid] = g_pin
    for rec in (*open_slice, *closed_slice):
        cid = str(rec.get("child_id") or "")
        if cid:
            owner_query_ids.append(cid)
            owner_groups_pairs.append((cid, rec.get("child_labels") or ["Object"]))
            cpin = _pin_for_node(rec.get("child_labels") or [], rec.get("child_props") or {}, rec.get("child_gid"))
            if cpin is not None:
                owner_pins[cid] = cpin

    owners_map = _collect_owners_for_entities(
        g,
        owner_query_ids,
        caches=caches,
        registry=registry,
        meta_cache=meta_cache,
        catalog=catalog,
        include_drafts=bool(include_drafts),
        visibility=visibility,
        layer_groups=_group_ids_by_layer(owner_groups_pairs),
        pinned_nodes=owner_pins or None,
    )
    goal_node = _project_node(g_props, g_labels, registry=registry)
    goal_owners = owners_map.get(canonical_gid, [])
    open_items = [
        _project_work_item_rec(r, caches=caches, registry=registry, meta_cache=meta_cache, owners_map=owners_map)
        for r in open_slice
    ]
    closed_items = [
        _project_work_item_rec(r, caches=caches, registry=registry, meta_cache=meta_cache, owners_map=owners_map)
        for r in closed_slice
    ]
    return {
        "goal_id": canonical_gid,
        "goal": {
            **goal_node,
            "id": canonical_gid,
            "owners": goal_owners,
            "open_work_count": len(open_recs),
            "closed_work_count": len(closed_recs),
        },
        "owners": goal_owners,
        "open": {
            "items": open_items,
            "total": len(open_recs),
            "limit": o_cap,
            "offset": o_off,
            "has_more": o_off + len(open_items) < len(open_recs),
        },
        "closed": {
            "items": closed_items,
            "total": len(closed_recs),
            "limit": c_cap,
            "offset": c_off,
            "has_more": c_off + len(closed_items) < len(closed_recs),
        },
    }


def _collect_subject_org_links(
    g: Any,
    subject_ids: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
    include_drafts: bool,
    visibility: ReadVisibilityPolicy | None,
    pinned_nodes: Mapping[str, tuple] | None = None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Collect teams (hasPart/memberOf), roles (holdsRole), manager/reports (reportsTo) for subjects."""
    ids = [sid for sid in dict.fromkeys(subject_ids) if isinstance(sid, str) and sid]
    out: dict[str, dict[str, list[dict[str, Any]]]] = {
        sid: {"teams": [], "roles": [], "reports_to": [], "reports": []} for sid in ids
    }
    if not ids:
        return out
    subj_map = _entity_scalar_map(
        "o", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    seen: set[tuple[str, str, str]] = set()

    def _add(sid: str, bucket: str, oid: str, olbls: Sequence[Any], oprops: Mapping[str, Any], pred: str) -> None:
        if not sid or not oid or sid == oid or (sid, bucket, oid) in seen:
            return
        if not _admit_edge(visibility, sid, oid):
            return
        pdict = dict(oprops or {})
        if is_operator_node(pdict) or _is_work_retracted(pdict):
            return
        node = _model_project_node(pdict, list(olbls or ["Subject"]), caches=caches, registry=registry, meta_cache=meta_cache)
        if node["is_terminal"] or (not include_drafts and node["is_draft"]):
            return
        seen.add((sid, bucket, oid))
        out.setdefault(sid, {"teams": [], "roles": [], "reports_to": [], "reports": []})[bucket].append({
            "id": oid,
            "title": node["title"],
            "kind_label": node["kind_label"],
            "canonical_kind": node.get("canonical_kind"),
            "predicate": pred,
        })

    pins = _resolve_entity_pins_for_groups(
        g, ids, layer_groups={"Subject": ids}, pinned_nodes=pinned_nodes
    )
    if not pins:
        return out

    out_params: dict[str, Any] = {}
    out_arms = _pinned_unwind_arms(
        "s",
        pins,
        "sid",
        [
            "MATCH (s)-[r]->(o:Subject) "
            "WHERE type(r) IN ['memberOf', 'holdsRole', 'reportsTo'] "
            "AND coalesce(o.is_operator, false) = false AND o <> s "
            "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
            f"RETURN sid AS sid, coalesce(o.id, o.eventId, o.url), labels(o), {subj_map}, type(r)"
        ],
        params=out_params,
        prefix="sorg_o",
    )
    rows_out = g.ro_query(" UNION ".join(out_arms), params=out_params).result_set
    for sid, oid, olbls, oprops, pred in rows_out or ():
        bucket = "teams" if pred == "memberOf" else ("roles" if pred == "holdsRole" else "reports_to")
        _add(str(sid), bucket, str(oid) if oid else "", olbls, oprops, str(pred))

    in_params: dict[str, Any] = {}
    in_arms = _pinned_unwind_arms(
        "s",
        pins,
        "sid",
        [
            "MATCH (o:Subject)-[r]->(s) "
            "WHERE type(r) IN ['hasPart', 'hasMember', 'reportsTo'] "
            "AND coalesce(o.is_operator, false) = false AND o <> s "
            "AND NOT o:Concept AND NOT o:ConceptScheme AND NOT o:Tag AND NOT o:GraphEvent "
            f"RETURN sid AS sid, coalesce(o.id, o.eventId, o.url), labels(o), {subj_map}, type(r)"
        ],
        params=in_params,
        prefix="sorg_i",
    )
    rows_in = g.ro_query(" UNION ".join(in_arms), params=in_params).result_set
    for sid, oid, olbls, oprops, pred in rows_in or ():
        bucket = "reports" if pred == "reportsTo" else "teams"
        _add(str(sid), bucket, str(oid) if oid else "", olbls, oprops, str(pred))

    return out


def _is_internal_actor_subject(
    props: Mapping[str, Any],
    labels: Sequence[str],
    *,
    caches: tuple[Any, ...],
    registry: Any,
    meta_cache: dict[tuple[str, str], dict[str, Any]],
) -> bool:
    raw_kind = str(props.get("subjectKind") or "").strip().lower()
    if raw_kind in _INTERNAL_ACTOR_KIND_SLUGS:
        return True
    if "Subject" in labels and props.get("subjectKind"):
        meta = _resolve_kind_metadata(
            props.get("subjectKind"),
            "Subject",
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
        )
        slug = str(meta.get("canonical_slug") or "").strip().lower()
        return slug in _INTERNAL_ACTOR_KIND_SLUGS
    return False


def people_goals_projection(
    sdk: Any,
    *,
    person_id: str | None = None,
    product: str | None = None,
    segment: str | None = None,
    owner: str | None = None,
    lifecycle: str | None = None,
    include_drafts: bool = False,
    include_completed: bool = False,
    limit: int = 100,
    work_limit: int = 5,
    work_offset: int = 0,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """People → Goals Graph & Person Focus Mind Map read projection (#17152)."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    caches = _concept_caches_for_proj(proj, registry)
    meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
    catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)
    eff_drafts, eff_completed, norm_lifecycle = _resolve_lifecycle_flags(
        lifecycle, include_drafts=include_drafts, include_completed=include_completed
    )
    filters_meta = {
        "product": product.strip() if isinstance(product, str) and product.strip() else None,
        "segment": segment.strip() if isinstance(segment, str) and segment.strip() else None,
        "owner": owner.strip() if isinstance(owner, str) and owner.strip() else None,
        "lifecycle": norm_lifecycle,
        "include_drafts": eff_drafts,
        "include_completed": eff_completed,
    }
    cap = max(1, min(int(limit or 100), 200))
    w_cap = max(1, min(int(work_limit or 5), 100))
    w_off = max(0, int(work_offset or 0))

    goal_kinds = (
        sorted(set(registry.read_filter_kinds("goal")))
        if registry is not None
        else ["goal", "core:goal"]
    )
    goal_kinds_lower = {str(k).strip().lower() for k in goal_kinds if k}

    def _collect_child_goals_for(parent_goals: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Direct 1-hop child goal lookup for Focus mode (independent of global goal cap)."""
        parent_ids = [str(pg["id"]) for pg in parent_goals if pg.get("id")]
        out_children: dict[str, list[dict[str, Any]]] = {pid: [] for pid in parent_ids}
        if not parent_ids:
            return out_children
        p_groups = _group_ids_by_layer(
            [(str(pg["id"]), [str(pg.get("layer") or "Object")]) for pg in parent_goals if pg.get("id")]
        )
        p_pins = _resolve_entity_pins_for_groups(g, parent_ids, layer_groups=p_groups)
        if not p_pins:
            return out_children
        child_map_expr = _entity_scalar_map(
            "c", extra_fields=_skos_value_fields(caches=caches, registry=registry)
        )
        raw_hits: list[tuple[str, str, list[Any], dict[str, Any], int | None]] = []
        seen_pairs: set[tuple[str, str]] = set()
        out_preds = ("hasPart", "decomposesInto", "contains")
        in_preds = ("addresses", "partOf", "contributesTo", "supports", "IMPL")

        def _push_hit(
            pid: str,
            cid: str,
            clbls: Sequence[Any],
            cprops: Mapping[str, Any],
            pred: str,
            direction: str | None,
            op_id: str | None,
            cgid: Any = None,
            *,
            is_op: bool,
            incoming: bool,
        ) -> None:
            if not pid or not cid or pid == cid or is_neutral_direction(direction):
                return
            cdict = dict(cprops or {})
            if is_operator_node(cdict) or _is_work_retracted(cdict) or not _is_goal_kind_node(cdict, goal_kinds_lower):
                return
            eff_incoming = (not incoming) if str(direction or "").strip() == "<-" else incoming
            allowed = in_preds if eff_incoming else out_preds
            if pred not in allowed:
                return
            if not _admit_edge(visibility, cid if incoming else pid, pid if incoming else cid, operator_id=op_id, require_operator_id=is_op):
                return
            cnode = _model_project_node(cdict, list(clbls or ["Object"]), caches=caches, registry=registry, meta_cache=meta_cache)
            if cnode["is_terminal"] and not (eff_completed and _is_work_done(cdict)):
                return
            if not eff_drafts and cnode["is_draft"]:
                return
            if (pid, cid) in seen_pairs:
                return
            seen_pairs.add((pid, cid))
            raw_hits.append((pid, cid, list(clbls or ["Object"]), cdict, int(cgid) if cgid is not None else None))

        qp: dict[str, Any] = {}
        for row in g.ro_query(
            " UNION ".join(_pinned_unwind_arms(
                "p", p_pins, "pid", [
                    "MATCH (p)-[r]->(c) WHERE type(r) <> 'INPUT' "
                    "AND (c:Object OR c:Point) AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
                    "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
                    f"RETURN pid, coalesce(c.id, c.eventId, c.url), labels(c), {child_map_expr}, coalesce(r.label, type(r)), r.direction, id(c)"
                ],
                params=qp, prefix="fsg_o",
            )),
            params=qp,
        ).result_set or ():
            _push_hit(str(row[0]), str(row[1] or ""), row[2], row[3], str(row[4] or ""), row[5], None, row[6], is_op=False, incoming=False)

        qp2: dict[str, Any] = {}
        for row in g.ro_query(
            " UNION ".join(_pinned_unwind_arms(
                "p", p_pins, "pid", [
                    "MATCH (c)-[r]->(p) WHERE type(r) <> 'INPUT' "
                    "AND (c:Object OR c:Point) AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
                    "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
                    f"RETURN pid, coalesce(c.id, c.eventId, c.url), labels(c), {child_map_expr}, coalesce(r.label, type(r)), r.direction, id(c)"
                ],
                params=qp2, prefix="fsg_i",
            )),
            params=qp2,
        ).result_set or ():
            _push_hit(str(row[0]), str(row[1] or ""), row[2], row[3], str(row[4] or ""), row[5], None, row[6], is_op=False, incoming=True)

        # Operator-mediated hierarchy arms (with operator visibility enforcement).
        qp3: dict[str, Any] = {}
        for row in g.ro_query(
            " UNION ".join(_pinned_unwind_arms(
                "p", p_pins, "pid", [
                    "MATCH (p)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c) WHERE r.idx >= 1 "
                    "AND (c:Object OR c:Point) AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
                    "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
                    "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
                    f"RETURN pid, coalesce(c.id, c.eventId, c.url), labels(c), {child_map_expr}, "
                    "coalesce(op.label, r.label, op.semantics, op.op_type, type(r)), "
                    "coalesce(op.direction, r.direction), "
                    "{id: op.id, eventId: op.eventId, url: op.url}, id(c)"
                ],
                params=qp3, prefix="fsg_oo",
            )),
            params=qp3,
        ).result_set or ():
            _op_id = _entity_id_of(dict(row[6] or {}))
            _push_hit(str(row[0]), str(row[1] or ""), row[2], row[3], str(row[4] or ""), row[5], _op_id, row[7], is_op=True, incoming=False)

        qp4: dict[str, Any] = {}
        for row in g.ro_query(
            " UNION ".join(_pinned_unwind_arms(
                "p", p_pins, "pid", [
                    "MATCH (c)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(p) WHERE r.idx >= 1 "
                    "AND (c:Object OR c:Point) AND coalesce(c.is_operator, false) = false AND c.op_type IS NULL "
                    "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag AND NOT c:GraphEvent "
                    "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
                    f"RETURN pid, coalesce(c.id, c.eventId, c.url), labels(c), {child_map_expr}, "
                    "coalesce(op.label, r.label, op.semantics, op.op_type, type(r)), "
                    "coalesce(op.direction, r.direction), "
                    "{id: op.id, eventId: op.eventId, url: op.url}, id(c)"
                ],
                params=qp4, prefix="fsg_oi",
            )),
            params=qp4,
        ).result_set or ():
            _op_id = _entity_id_of(dict(row[6] or {}))
            _push_hit(str(row[0]), str(row[1] or ""), row[2], row[3], str(row[4] or ""), row[5], _op_id, row[7], is_op=True, incoming=True)

        if not raw_hits:
            return out_children
        c_ids = list(dict.fromkeys(cid for _, cid, _, _, _ in raw_hits))
        c_groups = _group_ids_by_layer([(cid, clbls) for _, cid, clbls, _, _ in raw_hits])
        c_pins: dict[str, tuple] = {}
        for _, cid, clbls, cdict, cgid in raw_hits:
            if cid not in c_pins and cgid is not None:
                cp = _pin_for_node(clbls, cdict, cgid)
                if cp is not None:
                    c_pins[cid] = cp
        c_owners = _collect_owners_for_entities(
            g, c_ids, caches=caches, registry=registry, meta_cache=meta_cache,
            catalog=catalog, include_drafts=eff_drafts, visibility=visibility,
            layer_groups=c_groups, pinned_nodes=c_pins or None,
        )
        c_counts = _collect_goal_work_counts(
            g, c_ids, goal_kinds_lower=goal_kinds_lower, caches=caches,
            registry=registry, include_drafts=eff_drafts, visibility=visibility,
            layer_groups=c_groups, pinned_nodes=c_pins or None,
        )
        for pid, cid, clbls, cdict, _cgid in raw_hits:
            cnode = _project_node(cdict, clbls, registry=registry)
            wc = c_counts.get(cid) or {"open_work_count": 0, "closed_work_count": 0}
            out_children.setdefault(pid, []).append({
                "id": cid,
                "title": cnode["title"],
                "kind_label": cnode.get("kind_label"),
                "goal_state": cnode.get("goal_state"),
                "status": cnode.get("status"),
                "owners": c_owners.get(cid, []),
                "open_work_count": wc["open_work_count"],
                "closed_work_count": wc["closed_work_count"],
            })
        return out_children

    def _collect_uncapped_owned_goals(
        target_person_ids: Sequence[str],
        subject_pins: Mapping[str, tuple] | None,
        *,
        seeded_goals: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[dict[str, set[str]], dict[str, tuple[str, list[Any], dict[str, Any], int | None]]]:
        """Discover all eligible goals owned by target_person_ids (uncapped)."""
        target_id_set = set(target_person_ids)
        owned_by_person: dict[str, set[str]] = {pid: set() for pid in target_person_ids}
        goal_meta: dict[str, tuple[str, list[Any], dict[str, Any], int | None]] = {}
        for gi in seeded_goals:
            gid = str(gi.get("id") or "")
            if not gid:
                continue
            glayer = str(gi.get("layer") or "Object")
            for ow in gi.get("owners") or ():
                oid = str(ow.get("id") or "")
                if oid in target_id_set:
                    owned_by_person.setdefault(oid, set()).add(gid)
                    goal_meta.setdefault(gid, (glayer, [glayer], {}, None))
        if not target_person_ids:
            return owned_by_person, goal_meta
        own_pins = _resolve_entity_pins_for_groups(
            g,
            list(target_person_ids),
            layer_groups={"Subject": list(target_person_ids)},
            pinned_nodes=subject_pins,
        )
        if not own_pins:
            return owned_by_person, goal_meta
        own_params: dict[str, Any] = {"own_preds": sorted(_STEWARDSHIP_PREDS)}
        goal_map_expr = _entity_scalar_map(
            "gm", extra_fields=_skos_value_fields(caches=caches, registry=registry)
        )
        g_where = (
            "(gm:Object OR gm:Point) AND coalesce(gm.is_operator, false) = false AND gm.op_type IS NULL "
            "AND NOT gm:Concept AND NOT gm:ConceptScheme AND NOT gm:Tag AND NOT gm:GraphEvent "
        )

        def _own_arms(body: str, prefix: str) -> str:
            return " UNION ".join(
                _pinned_unwind_arms("s", own_pins, "sid", [body], params=own_params, prefix=prefix)
            )

        def _rec_owned_goal(
            sid: str,
            gid: str,
            glbls: Sequence[Any],
            gprops: Mapping[str, Any],
            g_gid: Any,
            op_id: str | None,
            *,
            is_op: bool,
            direction: str | None,
        ) -> None:
            if not sid or sid not in target_id_set or not gid or is_neutral_direction(direction):
                return
            gdict = dict(gprops or {})
            if is_operator_node(gdict) or _is_work_retracted(gdict) or not _is_goal_kind_node(gdict, goal_kinds_lower):
                return
            if not eff_drafts and status_as_reported(gdict.get("status")) == "draft":
                return
            if not eff_completed and _is_work_done(gdict):
                return
            gid_eff = _entity_id_of(gdict) or gid
            if not _admit_edge(visibility, gid_eff, sid, operator_id=op_id, require_operator_id=is_op):
                return
            gl_list = list(glbls or ["Object"])
            g_int = int(g_gid) if g_gid is not None else None
            owned_by_person.setdefault(sid, set()).add(gid_eff)
            existing = goal_meta.get(gid_eff)
            if existing is None or (existing[3] is None and g_int is not None):
                goal_meta[gid_eff] = (_primary_layer(gl_list) or "Object", gl_list, gdict, g_int)

        own_dir_rows = g.ro_query(
            _own_arms(
                f"MATCH (gm)-[r]->(s) WHERE {g_where} AND type(r) <> 'INPUT' "
                "AND coalesce(r.label, type(r)) IN $own_preds "
                f"RETURN sid, coalesce(gm.id, gm.eventId, gm.url), labels(gm), {goal_map_expr}, id(gm), r.direction",
                "ogd",
            ),
            params=own_params,
        ).result_set
        for _sid, _gid, _glbls, _gprops, _ggid, _dir in own_dir_rows or ():
            _rec_owned_goal(str(_sid), str(_gid or ""), _glbls, _gprops, _ggid, None, is_op=False, direction=_dir)

        own_op_rows = g.ro_query(
            _own_arms(
                "MATCH (gm)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(s) "
                f"WHERE {g_where} AND r.idx >= 1 AND {_live_stewardship_op_pred()} "
                "AND NOT op:GraphEvent AND NOT op:Concept AND NOT op:ConceptScheme AND NOT op:Tag "
                f"RETURN sid, coalesce(gm.id, gm.eventId, gm.url), labels(gm), {goal_map_expr}, id(gm), "
                "coalesce(op.label, r.label, op.op_type, type(r)), coalesce(op.direction, r.direction), "
                "{id: op.id, eventId: op.eventId, url: op.url}, op.label, op.semantics",
                "ogo",
            ),
            params=own_params,
        ).result_set
        for _sid, _gid, _glbls, _gprops, _ggid, _pred, _dir, _opk, _opl, _ops in own_op_rows or ():
            if _stewardship_operator_pred(_opl, _ops, str(_pred or "")) is None:
                continue
            _rec_owned_goal(
                str(_sid),
                str(_gid or ""),
                _glbls,
                _gprops,
                _ggid,
                _entity_id_of(dict(_opk or {})),
                is_op=True,
                direction=_dir,
            )
        return owned_by_person, goal_meta

    # ── Focus mode (single Person / Team / Role Mind Map) ──────────────────
    # Handle Focus mode BEFORE fetching the global overview list so >200
    # unrelated alphabetically earlier goals can never push a person's goals out.
    clean_pid = (person_id or "").strip() if isinstance(person_id, str) else ""
    if clean_pid:
        resolved = _ro_resolve_entity_with_gid(
            g, clean_pid, caches=caches, registry=registry, labels=("Subject",)
        )
        if resolved is None:
            raise SenseMakingNotFoundError(f"Person/team/role not found: {clean_pid!r}")
        p_labels, p_props, p_gid = resolved
        canonical_pid = _entity_id_of(p_props) or clean_pid
        if not _admit_node(visibility, canonical_pid) or _is_work_retracted(p_props):
            raise SenseMakingNotFoundError(f"Person/team/role not found: {clean_pid!r}")
        p_node = _model_project_node(
            p_props, p_labels, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if p_node["is_terminal"] or (not eff_drafts and p_node["is_draft"]):
            raise SenseMakingNotFoundError(f"Person/team/role not found: {clean_pid!r}")
        p_is_agent = _is_agent_subject(
            p_props, p_labels, caches=caches, registry=registry, meta_cache=meta_cache
        )
        p_pin = _pin_for_node(p_labels, p_props, p_gid)
        org_links = _collect_subject_org_links(
            g,
            [canonical_pid],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            include_drafts=eff_drafts,
            visibility=visibility,
            pinned_nodes={canonical_pid: p_pin} if p_pin is not None else None,
        ).get(canonical_pid, {"teams": [], "roles": [], "reports_to": [], "reports": []})

        # Select goals owned by this person BEFORE the global goal cap.
        owner_filter_conflict = bool(
            filters_meta["owner"]
            and filters_meta["owner"].lower()
            not in {canonical_pid.lower(), str(p_node.get("title") or "").lower()}
        )
        focus_goals_truncated = False
        if owner_filter_conflict:
            owned_goals_raw = []
        else:
            focus_goal_res = list_sense_making_goals(
                sdk,
                include_drafts=eff_drafts,
                include_completed=eff_completed,
                product=product,
                segment=segment,
                owner=canonical_pid,
                lifecycle=lifecycle,
                limit=200,
                visibility=visibility,
            )
            focus_goals_truncated = bool(focus_goal_res.get("truncated"))
            owned_goals_raw = [
                gi for gi in (focus_goal_res.get("goals") or ())
                if any(str(ow.get("id")) == canonical_pid for ow in (gi.get("owners") or ()))
            ]
        owned_gids = [str(gi["id"]) for gi in owned_goals_raw]
        owned_goal_groups = _group_ids_by_layer(
            [(str(gi["id"]), [str(gi.get("layer") or "Object")]) for gi in owned_goals_raw if gi.get("id")]
        )
        child_goals_map = _collect_child_goals_for(owned_goals_raw)
        work_under_owned_goals = _collect_goal_work_items_raw(
            g,
            owned_gids,
            goal_kinds_lower=goal_kinds_lower,
            caches=caches,
            registry=registry,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=owned_goal_groups,
        )
        goal_linked_work_ids: set[str] = set()
        open_preview_by_goal: dict[str, list[dict[str, Any]]] = {}
        goal_work_totals: dict[str, tuple[int, int]] = {}
        for gi in owned_goals_raw:
            gid = str(gi["id"])
            open_recs, closed_recs = work_under_owned_goals.get(gid, ([], []))
            for rec in (*open_recs, *closed_recs):
                goal_linked_work_ids.add(str(rec.get("child_id") or ""))
            open_sorted = sorted(
                open_recs,
                key=lambda r: (
                    str((r.get("child_props") or {}).get("name") or (r.get("child_props") or {}).get("title") or "").lower(),
                    str(r.get("child_id") or ""),
                ),
            )
            open_preview_by_goal[gid] = open_sorted[:w_cap]
            goal_work_totals[gid] = (len(open_recs), len(closed_recs))

        # Mirror Overview's uncapped owned-goal work exclusion only when the
        # Focus list is truncated (>200 goals) or narrowed by non-owner filters.
        needs_uncapped_exclusions = bool(
            not owner_filter_conflict
            and (focus_goals_truncated or product or segment or lifecycle)
        )
        if needs_uncapped_exclusions:
            uncapped_by_person, uncapped_meta = _collect_uncapped_owned_goals(
                [canonical_pid],
                {canonical_pid: p_pin} if p_pin is not None else None,
                seeded_goals=owned_goals_raw,
            )
            displayed_gid_set = set(owned_gids)
            extra_gids = [
                gid for gid in uncapped_by_person.get(canonical_pid, ())
                if gid not in displayed_gid_set
            ]
            if extra_gids:
                extra_groups = _group_ids_by_layer(
                    [(gid, uncapped_meta[gid][1]) for gid in extra_gids if gid in uncapped_meta]
                )
                extra_pins: dict[str, tuple] = {}
                for gid in extra_gids:
                    meta = uncapped_meta.get(gid)
                    if meta and meta[3] is not None:
                        gp = _pin_for_node(meta[1], meta[2], meta[3])
                        if gp is not None:
                            extra_pins[gid] = gp
                extra_work = _collect_goal_work_items_raw(
                    g,
                    extra_gids,
                    goal_kinds_lower=goal_kinds_lower,
                    caches=caches,
                    registry=registry,
                    include_drafts=eff_drafts,
                    visibility=visibility,
                    layer_groups=extra_groups,
                    pinned_nodes=extra_pins or None,
                )
                for gid in extra_gids:
                    e_open, e_closed = extra_work.get(gid, ([], []))
                    for rec in (*e_open, *e_closed):
                        goal_linked_work_ids.add(str(rec.get("child_id") or ""))

        owned_work_raw = _batch_owner_work_children(
            g,
            [canonical_pid],
            registry=registry,
            caches=caches,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=visibility,
            layer_groups=_group_ids_by_layer([(canonical_pid, p_labels)]),
            pinned_nodes={canonical_pid: p_pin} if p_pin is not None else None,
        ).get(canonical_pid, [])
        direct_recs = [
            r for r in owned_work_raw
            if str(r.get("child_id") or "") not in goal_linked_work_ids
            and not _is_goal_kind_node(r.get("child_props") or {}, goal_kinds_lower)
            and (eff_completed or not _is_work_done(r.get("child_props") or {}))
            and (eff_drafts or status_as_reported((r.get("child_props") or {}).get("status")) != "draft")
        ]
        direct_slice = direct_recs[w_off : w_off + w_cap]

        delegated_raw = _collect_delegated_agents_for_owners(
            g,
            [canonical_pid],
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_group_ids_by_layer([(canonical_pid, p_labels)]),
            pinned_nodes={canonical_pid: p_pin} if p_pin is not None else None,
        ).get(canonical_pid, [])
        agent_ids = [str(a["id"]) for a in delegated_raw if a.get("id")]
        agent_work_map = _batch_owner_work_children(
            g,
            agent_ids,
            registry=registry,
            caches=caches,
            meta_cache=meta_cache,
            catalog=catalog,
            visibility=visibility,
            layer_groups={"Subject": agent_ids},
        ) if agent_ids else {}
        agent_open_by_id: dict[str, list[dict[str, Any]]] = {}
        for ag in delegated_raw:
            aid = str(ag["id"])
            agent_open_by_id[aid] = [
                r for r in agent_work_map.get(aid, ())
                if not _is_work_done(r.get("child_props") or {})
                and (eff_drafts or status_as_reported((r.get("child_props") or {}).get("status")) != "draft")
            ]

        # Batch-resolve visible owners for ALL preview work items in Focus mode.
        preview_owner_pairs: list[tuple[str, Sequence[Any]]] = []
        preview_pins: dict[str, tuple] = {}
        for preview_list in (
            *open_preview_by_goal.values(),
            direct_slice,
            *(recs[:w_cap] for recs in agent_open_by_id.values()),
        ):
            for rec in preview_list:
                wid = str(rec.get("child_id") or "")
                if not wid:
                    continue
                wlbls = rec.get("child_labels") or ["Object"]
                preview_owner_pairs.append((wid, wlbls))
                wpin = _pin_for_node(wlbls, rec.get("child_props") or {}, rec.get("child_gid"))
                if wpin is not None:
                    preview_pins[wid] = wpin
        work_owners_map = _collect_owners_for_entities(
            g,
            list(dict.fromkeys(wid for wid, _ in preview_owner_pairs)),
            caches=caches,
            registry=registry,
            meta_cache=meta_cache,
            catalog=catalog,
            include_drafts=eff_drafts,
            visibility=visibility,
            layer_groups=_group_ids_by_layer(preview_owner_pairs),
            pinned_nodes=preview_pins or None,
        ) if preview_owner_pairs else {}

        owned_goals_payload: list[dict[str, Any]] = []
        for gi in owned_goals_raw:
            gid = str(gi["id"])
            o_cnt, c_cnt = goal_work_totals.get(gid, (0, 0))
            owned_goals_payload.append({
                **gi,
                "sub_goals": child_goals_map.get(gid, []),
                "open_work_items": [
                    _project_work_item_rec(
                        r,
                        caches=caches,
                        registry=registry,
                        meta_cache=meta_cache,
                        owners_map=work_owners_map,
                    )
                    for r in open_preview_by_goal.get(gid, ())
                ],
                "open_work_count": o_cnt,
                "closed_work_count": c_cnt,
            })

        direct_items = [
            _project_work_item_rec(
                r,
                caches=caches,
                registry=registry,
                meta_cache=meta_cache,
                owners_map=work_owners_map,
            )
            for r in direct_slice
        ]

        delegated_payload: list[dict[str, Any]] = []
        for ag in delegated_raw:
            aid = str(ag["id"])
            aw_recs = agent_open_by_id.get(aid, [])
            delegated_payload.append({
                **ag,
                "active_work_items": [
                    _project_work_item_rec(
                        r,
                        caches=caches,
                        registry=registry,
                        meta_cache=meta_cache,
                        owners_map=work_owners_map,
                    )
                    for r in aw_recs[:w_cap]
                ],
                "active_work_count": len(aw_recs),
            })

        return {
            "mode": "focus",
            "person": {
                **p_node,
                "id": canonical_pid,
                "is_agent": p_is_agent,
                "goal_count": len(owned_goals_payload),
                "direct_work_count": len(direct_recs),
                "delegated_agent_count": len(delegated_payload),
                **org_links,
            },
            "owned_goals": owned_goals_payload,
            "direct_work_items": {
                "items": direct_items,
                "total": len(direct_recs),
                "limit": w_cap,
                "offset": w_off,
                "has_more": w_off + len(direct_items) < len(direct_recs),
            },
            "delegated_agents": delegated_payload,
            "related_people": org_links,
            "filters": filters_meta,
        }

    # ── Overview mode (People → Goals Graph) ────────────────────────────────
    goal_res = list_sense_making_goals(
        sdk,
        include_drafts=eff_drafts,
        include_completed=eff_completed,
        product=product,
        segment=segment,
        owner=owner,
        lifecycle=lifecycle,
        limit=200,
        visibility=visibility,
    )
    all_goals = list(goal_res.get("goals") or [])
    goal_edges = list(goal_res.get("edges") or [])

    subj_map = _entity_scalar_map(
        "s", extra_fields=_skos_value_fields(caches=caches, registry=registry)
    )
    subj_rows = g.ro_query(
        "MATCH (s:Subject) "
        "WHERE coalesce(s.is_operator, false) = false "
        "AND NOT s:Concept AND NOT s:ConceptScheme AND NOT s:Tag AND NOT s:GraphEvent "
        f"RETURN coalesce(s.id, s.eventId, s.url) AS sid, labels(s) AS slbls, {subj_map} AS sprops, id(s) AS sgid",
    ).result_set

    goal_owner_ids: set[str] = set()
    for gi in all_goals:
        for ow in gi.get("owners") or ():
            if ow.get("id"):
                goal_owner_ids.add(str(ow["id"]))

    people_raw: list[dict[str, Any]] = []
    agents_by_id: dict[str, dict[str, Any]] = {}
    all_subject_pins: dict[str, tuple] = {}
    seen_sids: set[str] = set()
    for sid, slbls, sprops, sgid in subj_rows or ():
        pdict = dict(sprops or {})
        sid_eff = _entity_id_of(pdict) or (str(sid) if isinstance(sid, str) and sid else "")
        if not sid_eff or sid_eff in seen_sids:
            continue
        if not _admit_node(visibility, sid_eff) or is_operator_node(pdict) or _is_work_retracted(pdict):
            continue
        lbl_list = list(slbls or ["Subject"])
        node = _model_project_node(
            pdict, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if node["is_terminal"] or (not eff_drafts and node["is_draft"]):
            continue
        pin = _pin_for_node(lbl_list, pdict, sgid)
        if pin is not None:
            all_subject_pins[sid_eff] = pin
        is_ag = _is_agent_subject(
            pdict, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        seen_sids.add(sid_eff)
        if is_ag:
            agents_by_id[sid_eff] = {
                **node,
                "id": sid_eff,
                "is_agent": True,
            }
            continue
        is_internal = _is_internal_actor_subject(
            pdict, lbl_list, caches=caches, registry=registry, meta_cache=meta_cache
        )
        if not is_internal and sid_eff not in goal_owner_ids:
            continue
        people_raw.append({
            **node,
            "id": sid_eff,
            "is_agent": False,
        })

    # If owner filter is active, keep people owning filtered goals or matching owner filter.
    clean_owner_filter = filters_meta["owner"].lower() if filters_meta["owner"] else None
    has_focus_slice = bool(filters_meta["product"] or filters_meta["segment"] or clean_owner_filter)
    if has_focus_slice:
        people_raw = [
            p for p in people_raw
            if p["id"] in goal_owner_ids
            or (clean_owner_filter and (
                p["id"].lower() == clean_owner_filter
                or str(p.get("title") or "").lower() == clean_owner_filter
            ))
        ]

    people_raw.sort(key=lambda p: (str(p.get("title") or "").lower(), str(p["id"])))
    all_people_ids = [str(p["id"]) for p in people_raw]
    # Determine agent attachment across ALL qualifying owners BEFORE pagination
    # so limit=<n> never misclassifies a managed AI agent as unattached.
    delegated_all_map = _collect_delegated_agents_for_owners(
        g,
        all_people_ids,
        caches=caches,
        registry=registry,
        meta_cache=meta_cache,
        include_drafts=eff_drafts,
        visibility=visibility,
        layer_groups={"Subject": all_people_ids},
        pinned_nodes=all_subject_pins or None,
    ) if all_people_ids else {}
    attached_agent_ids: set[str] = set()
    for ag_list in delegated_all_map.values():
        for ag in ag_list:
            if ag.get("id"):
                attached_agent_ids.add(str(ag["id"]))

    unattached_agents = sorted(
        [ag for aid, ag in agents_by_id.items() if aid not in attached_agent_ids],
        key=lambda a: (str(a.get("title") or "").lower(), str(a["id"])),
    )

    people_slice = people_raw[:cap]
    people_ids = [str(p["id"]) for p in people_slice]
    people_id_set = set(people_ids)
    slice_subject_pins = {pid: all_subject_pins[pid] for pid in people_ids if pid in all_subject_pins}

    org_links_map = _collect_subject_org_links(
        g,
        people_ids,
        caches=caches,
        registry=registry,
        meta_cache=meta_cache,
        include_drafts=eff_drafts,
        visibility=visibility,
        pinned_nodes=slice_subject_pins or None,
    )
    owner_work_map = _batch_owner_work_children(
        g,
        people_ids,
        registry=registry,
        caches=caches,
        meta_cache=meta_cache,
        catalog=catalog,
        visibility=visibility,
        layer_groups={"Subject": people_ids},
        pinned_nodes=slice_subject_pins or None,
    ) if people_ids else {}

    # Mirror Focus mode's goal-linked work exclusion using uncapped ownership
    # relationships for displayed people (independent of the 200-goal cap).
    owned_goals_by_person, owned_goal_meta = _collect_uncapped_owned_goals(
        people_ids,
        slice_subject_pins or None,
        seeded_goals=all_goals,
    )

    all_owned_gids = list(owned_goal_meta.keys())
    all_owned_goal_groups = _group_ids_by_layer(
        [(gid, meta[1]) for gid, meta in owned_goal_meta.items()]
    )
    all_owned_goal_pins: dict[str, tuple] = {}
    for gid, (_layer, glbls, gdict, g_int) in owned_goal_meta.items():
        if g_int is not None:
            gp = _pin_for_node(glbls, gdict, g_int)
            if gp is not None:
                all_owned_goal_pins[gid] = gp
    all_goal_work = _collect_goal_work_items_raw(
        g,
        all_owned_gids,
        goal_kinds_lower=goal_kinds_lower,
        caches=caches,
        registry=registry,
        include_drafts=eff_drafts,
        visibility=visibility,
        layer_groups=all_owned_goal_groups,
        pinned_nodes=all_owned_goal_pins or None,
    ) if all_owned_gids else {}
    owned_goal_work_ids_by_person: dict[str, set[str]] = {}
    for oid, gids in owned_goals_by_person.items():
        for gid in gids:
            open_recs, closed_recs = all_goal_work.get(gid, ([], []))
            linked_ids = {str(rec.get("child_id") or "") for rec in (*open_recs, *closed_recs)}
            if linked_ids:
                owned_goal_work_ids_by_person.setdefault(oid, set()).update(linked_ids)

    ownership_edges: list[dict[str, Any]] = []
    unowned_goal_ids: list[str] = []
    goal_count_by_person: dict[str, int] = {pid: 0 for pid in people_ids}
    for gi in all_goals:
        gid = str(gi["id"])
        non_agent_owners = [ow for ow in (gi.get("owners") or ()) if not ow.get("is_agent")]
        if not non_agent_owners:
            unowned_goal_ids.append(gid)
        for ow in gi.get("owners") or ():
            oid = str(ow.get("id") or "")
            if not oid or oid not in people_id_set:
                continue
            goal_count_by_person[oid] = goal_count_by_person.get(oid, 0) + 1
            ownership_edges.append({
                "id": ow.get("operator_id") or f"{oid}::{ow.get('predicate') or 'ownedBy'}::{gid}",
                "from_id": oid,
                "to_id": gid,
                "predicate": ow.get("predicate") or "ownedBy",
                "display_label": ow.get("display_label") or "Owned by",
                "operator_id": ow.get("operator_id"),
                "edge_kind": "operator" if ow.get("operator_id") else "direct",
            })

    people_payload: list[dict[str, Any]] = []
    for p in people_slice:
        pid = str(p["id"])
        ol = org_links_map.get(pid, {"teams": [], "roles": [], "reports_to": [], "reports": []})
        excluded_wids = owned_goal_work_ids_by_person.get(pid, set())
        ow_open = [
            r for r in owner_work_map.get(pid, ())
            if str(r.get("child_id") or "") not in excluded_wids
            and not _is_goal_kind_node(r.get("child_props") or {}, goal_kinds_lower)
            and (eff_completed or not _is_work_done(r.get("child_props") or {}))
            and (eff_drafts or status_as_reported((r.get("child_props") or {}).get("status")) != "draft")
        ]
        people_payload.append({
            **p,
            "goal_count": goal_count_by_person.get(pid, 0),
            "direct_work_count": len(ow_open),
            "delegated_agents": delegated_all_map.get(pid, []),
            "teams": ol["teams"],
            "roles": ol["roles"],
            "reports_to": ol["reports_to"],
            "reports": ol["reports"],
        })

    return {
        "mode": "overview",
        "people": people_payload,
        "unattached_agents": unattached_agents,
        "goals": all_goals,
        "ownership_edges": ownership_edges,
        "goal_edges": goal_edges,
        "unowned_goal_ids": unowned_goal_ids,
        "summary": {
            "people_count": len(people_payload),
            "goal_count": len(all_goals),
            "unowned_goal_count": len(unowned_goal_ids),
            "delegated_agent_count": len(attached_agent_ids),
            "unattached_agent_count": len(unattached_agents),
        },
        "filters": filters_meta,
    }


__all__ = [
    "ReadVisibilityPolicy",
    "SenseMakingNotFoundError",
    "build_workspace_url",
    "business_model_blueprint",
    "business_spine_projection",
    "decision_argument_graph",
    "entity_history_and_sources",
    "entity_neighborhood_projection",
    "focus_bar_options",
    "goal_cascade_projection",
    "goal_work_items_projection",
    "list_sense_making_decisions",
    "list_sense_making_goals",
    "model_kind_instances",
    "people_goals_projection",
    "search_entities",
    "work_cascade_projection",
]
