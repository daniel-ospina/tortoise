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

import logging
import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote

from .decide_wiring import participation_roles
from .decision_lifecycle import (
    _KIND_PREFILTER as _DECISION_KIND_PREFILTER,
)
from .decision_lifecycle import (
    is_decision_concluded,
    is_decision_finished,
    names_a_decision,
    selected_count,
)
from .domain_loader import _get_registry
from .exceptions import CalibrationError, UnaddressableClaimError
from .goal_judgement import (
    BOUNDARY_UNREADABLE,
    canonical_comparator,
    definition_boundary,
    latest_readings,
)
from .live import (
    EPISTEMIC_LABELS,
    direction_flows,
    is_terminal_status,
    status_as_reported,
)
from .navigation import _HOP_KEYS, _SAFE_LABEL_RE, is_operator_node
from .pack_hierarchy import declared_hierarchy
from .pack_registry import (
    bare_edge_refusal,
)
from .projection.entities import publishable_payload
from .search_engine import (
    EP_STATE_ABSENT,
    EP_STATE_BASELINE,
    belief_value,
    ep_state,
    ep_state_resolve,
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
    ("dependsOn", "->"): "Depends on",
    ("ownedBy", "->"): "Accountable owner",
    ("managedBy", "->"): "Managed by",
    ("related", "-"): "Related",
    ("consideredIn", "->"): "Considered option",
    ("selectedIn", "->"): "Chosen option",
}

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_DEFAULT_STRUCTURAL_OUT_PREDS = frozenset({"hasPart", "dependsOn", "decomposesInto"})
_DEFAULT_STRUCTURAL_IN_PREDS = frozenset({"addresses", "partOf"})


class SenseMakingNotFoundError(LookupError):
    """Raised when an entity or decision does not exist or fails visibility."""


@runtime_checkable
class ReadVisibilityPolicy(Protocol):
    """Core-neutral read-visibility seam (#15824 forward contract)."""

    allowed_ids: frozenset[str] | None

    def allows_node(self, entity_id: str) -> bool:
        """Return True iff the caller may observe ``entity_id``."""


def _admit_node(visibility: ReadVisibilityPolicy | None, entity_id: object) -> bool:
    if not isinstance(entity_id, str) or not entity_id:
        return False
    if visibility is None:
        return True
    allowed_ids = getattr(visibility, "allowed_ids", None)
    if allowed_ids is not None and entity_id not in allowed_ids:
        return False
    return bool(visibility.allows_node(entity_id))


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
) -> bool:
    if not (_admit_node(visibility, src_id) and _admit_node(visibility, dst_id)):
        return False
    return operator_id is None or _admit_node(visibility, operator_id)


def _safe_registry():
    try:
        return _get_registry()
    except Exception:  # pragma: no cover - defensive on unconfigured env
        return None


def _entity_id_of(props: Mapping[str, Any]) -> str | None:
    for key in ("id", "eventId", "url"):
        val = props.get(key)
        if isinstance(val, str) and val:
            return val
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


def _ro_resolve_entity(g: Any, entity_id: str) -> tuple[list[str], dict[str, Any]] | None:
    """Resolve one non-SKOS entity node by id, eventId, or url using ``ro_query``."""
    queries = (
        ("Point", "id"),
        ("Object", "id"),
        ("Subject", "id"),
        ("Event", "id"),
        ("Event", "eventId"),
        ("Source", "id"),
        ("Source", "url"),
    )
    for label, prop in queries:
        if not _SAFE_LABEL_RE.match(label):  # pragma: no cover
            continue
        if prop not in _HOP_KEYS:
            continue
        rows = g.ro_query(
            f"MATCH (n:{label}) WHERE n.{prop} = $eid "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN labels(n) AS labels, properties(n) AS props LIMIT 1",
            params={"eid": entity_id},
        ).result_set
        if rows:
            lbls = list(rows[0][0] or [])
            props = dict(rows[0][1] or {})
            if is_operator_node(props):
                continue
            return lbls, props
    return None


def _ro_resolve_batch(
    g: Any,
    entity_ids: Sequence[str],
    *,
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, dict[str, Any]]:
    requested = [eid for eid in dict.fromkeys(entity_ids) if isinstance(eid, str) and eid]
    if not requested:
        return {}
    out: dict[str, dict[str, Any]] = {}
    pending = set(requested)
    for label in ("Object", "Point", "Subject", "Event", "Source"):
        if not pending:
            break
        batch = sorted(pending)
        if label == "Event":
            where = "n.id IN $ids OR n.eventId IN $ids"
        elif label == "Source":
            where = "n.id IN $ids OR n.url IN $ids"
        else:
            where = "n.id IN $ids"
        rows = g.ro_query(
            f"MATCH (n:{label}) WHERE ({where}) "
            "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent "
            "RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n), properties(n)",
            params={"ids": batch},
        ).result_set
        for _eid, lbls, raw_props in rows:
            props_dict = dict(raw_props or {})
            if is_operator_node(props_dict):
                continue
            canonical = _entity_id_of(props_dict)
            if not canonical or not _admit_node(visibility, canonical):
                continue
            matched = [
                req
                for req in batch
                if props_dict.get("id") == req
                or props_dict.get("eventId") == req
                or props_dict.get("url") == req
            ]
            if not matched:
                continue
            node = _project_node(props_dict, list(lbls or [label]), registry=registry)
            for key in {canonical, *matched}:
                out.setdefault(key, node)
            pending.difference_update(matched)
            pending.discard(canonical)
    return out


def _edge_display_label(
    predicate: str,
    mechanism: str | None = None,
    direction: str | None = None,
    registry: Any = None,
) -> str:
    verb = (predicate or mechanism or "").strip()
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
    key = (verb, direction)
    if key in _EDGE_DISPLAY_LABELS:
        return _EDGE_DISPLAY_LABELS[key]
    for (p, _), label in _EDGE_DISPLAY_LABELS.items():
        if p == verb:
            return label
    reg = registry if registry is not None else _safe_registry()
    if reg is not None and verb:
        try:
            for row in reg.list_relations():
                if row.get("predicate") == verb:
                    sem = row.get("semantics")
                    if sem == "hasPart":
                        return "Includes"
                    if sem == "addresses":
                        return "Works toward"
                    if sem == "dependsOn":
                        return "Depends on"
                    if sem == "causes":
                        return "Drives"
                    if sem == "serves":
                        return "Provides to"
                    if sem == "realises":
                        return "Implements"
                    if sem == "produces":
                        return "Produces"
        except Exception:
            pass
    return _camel_to_title(verb).capitalize() if verb else "Related"


def _mitigations_for_operators(
    g: Any,
    operator_ids: Sequence[str],
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    if not operator_ids:
        return {}
    rows = g.ro_query(
        "MATCH (op:Point)-[:mitigated_by]->(m:Point) "
        "WHERE op.id IN $ops "
        "RETURN op.id, m.id, properties(m)",
        params={"ops": list(dict.fromkeys(operator_ids))},
    ).result_set
    by_op: dict[str, list[dict[str, Any]]] = {}
    for op_id, mit_id, raw_props in rows:
        if not op_id or not mit_id or not _admit_node(visibility, mit_id):
            continue
        props = dict(raw_props or {})
        terminal = is_terminal_status(
            props.get("status"),
            bool(props.get("outdated")),
            is_closed=props.get("isClosed"),
            stage_slot=props.get("pipelineSlot"),
        )
        status = status_as_reported(props.get("status"))
        if terminal or status == "draft":
            continue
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
        by_op.setdefault(op_id, []).append({
            "id": mit_id,
            "content": content,
            "charge": eff_charge,
            "magnitude": eff_magnitude,
            "multiplier": declared_mult,
            "effective_factor": round(eff_factor, 4),
            "action_label": "Boosts relevance" if eff_charge == "increase" else "Mitigates relevance",
            "ep_state": ep_info["ep_state"],
            "belief": ep_info["belief"],
            "belief_label": ep_info["belief_label"],
        })
    return by_op


def _edge_signal_label(
    *,
    mechanism: str,
    src_belief: float | None,
    mitigations: Sequence[Mapping[str, Any]],
    predicate: str | None = None,
) -> tuple[str, float]:
    """Weighted epistemic signal label (NEVER raw +2/-1 counts)."""
    if mechanism == "related":
        return "Related", 0.0
    if predicate and predicate not in _ARGUMENT_PREDICATES and mechanism != "coherence":
        return _edge_display_label(predicate, mechanism=mechanism), 0.0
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


def build_workspace_url(
    route_kind: Literal["goal", "decision", "entity"],
    entity_id: str,
    *,
    graph_id: str | None = None,
    hosted: bool = False,
) -> str | None:
    """Return canonical Web Map URL or ``None`` on unconfigured self-host/stdio."""
    if route_kind not in ("goal", "decision", "entity"):
        raise ValueError(f"Unsupported route_kind: {route_kind!r}")
    if not isinstance(entity_id, str) or not entity_id:
        raise ValueError("entity_id must be a non-empty string")
    base = (os.environ.get("TORTOISE_DASHBOARD_URL") or "").strip().rstrip("/")
    if not base:
        if not hosted:
            return None
        base = _DEFAULT_HOSTED_DASHBOARD_URL
    encoded_id = quote(entity_id, safe="")
    url = f"{base}/#/map/{route_kind}/{encoded_id}"
    if isinstance(graph_id, str) and graph_id and graph_id != "default":
        url += f"?graph={quote(graph_id, safe='')}"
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
            "RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, properties(n) AS props "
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
    return {"items": items, "query": needle, "count": len(items)}


def list_sense_making_goals(
    sdk: Any,
    *,
    include_drafts: bool = False,
    limit: int = 50,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """List live (and optionally draft) Goal entities via ``read_filter_kinds('goal')``."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    goal_kinds = (
        sorted(set(registry.read_filter_kinds("goal")))
        if registry is not None
        else ["goal", "core:goal"]
    )
    cap = max(1, min(int(limit or 50), 200))

    rows = g.ro_query(
        "MATCH (n:Object) WHERE n.objectKind IN $kinds "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        "RETURN n.id AS eid, labels(n) AS labels, properties(n) AS props "
        "UNION ALL "
        "MATCH (n:Point) WHERE n.pointKind IN $kinds AND coalesce(n.is_operator, false) = false "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag "
        "RETURN n.id AS eid, labels(n) AS labels, properties(n) AS props",
        params={"kinds": goal_kinds},
    ).result_set

    goals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for eid, lbls, raw_props in rows:
        if not eid or eid in seen or not _admit_node(visibility, eid):
            continue
        node = _project_node(dict(raw_props or {}), list(lbls or []), registry=registry)
        if node["is_terminal"]:
            continue
        if not include_drafts and node["is_draft"]:
            continue
        seen.add(eid)
        goals.append(node)

    goals.sort(key=lambda g_item: (g_item.get("title") or "").lower())
    capped_goals = goals[:cap]
    goal_edges: list[dict[str, Any]] = []
    if len(capped_goals) >= 2:
        gids = [item["id"] for item in capped_goals]
        belief_by_gid = {item["id"]: item.get("belief") for item in capped_goals}
        raw_edges: list[dict[str, Any]] = []
        op_rows = g.ro_query(
            "MATCH (a)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(b) "
            "WHERE coalesce(a.id, a.eventId) IN $gids "
            "AND coalesce(b.id, b.eventId) IN $gids "
            "AND type(r) IN ['IMPL', 'NAND', 'hasPart', 'coherence'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND a <> b "
            "RETURN coalesce(a.id, a.eventId) AS aid, coalesce(b.id, b.eventId) AS bid, "
            "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
            "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "       coalesce(op.direction, r.direction, '->') AS dir",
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

        dir_rows = g.ro_query(
            "MATCH (a)-[r]->(b) "
            "WHERE coalesce(a.id, a.eventId) IN $gids "
            "AND coalesce(b.id, b.eventId) IN $gids "
            f"AND type(r) <> 'INPUT' AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND a <> b "
            "RETURN coalesce(a.id, a.eventId) AS aid, coalesce(b.id, b.eventId) AS bid, "
            "       type(r) AS mech, coalesce(r.label, type(r)) AS pred, "
            "       coalesce(r.direction, '->') AS dir",
            params={"gids": gids},
        ).result_set
        for aid, bid, mech, pred, direction in dir_rows:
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
            goal_edges.append({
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
            })

    return {"goals": capped_goals, "edges": goal_edges, "count": len(capped_goals)}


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


def _supplement_reading_fallbacks(g: Any, indicator_id: str, reading_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    if not reading_ids:
        return {}
    rows = g.ro_query(
        "MATCH (e:Event)-[:aboutObject]->(o) WHERE (o.id = $iid OR o.eventId = $iid) "
        "AND coalesce(e.id, e.eventId) IN $rids "
        "RETURN coalesce(e.id, e.eventId), e.amountMinor, e.currency, e.basisPoints, "
        "e.quantityMinor, e.quantityExponent, e.verbatim, e.name",
        params={"iid": indicator_id, "rids": list(reading_ids)},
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
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    indicator_kinds = (
        set(registry.read_filter_kinds("indicator"))
        if registry is not None
        else {"indicator", "core:indicator", "dev:doraMetric"}
    )

    ind_rows = g.ro_query(
        "MATCH (g)-[r:measuredBy]->(ind) "
        "WHERE (g.id = $gid OR g.eventId = $gid) "
        "AND coalesce(r.direction, '->') <> '-' "
        "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag "
        "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), properties(ind), null AS op_id "
        "UNION ALL "
        "MATCH (g)-[r:IMPL]->(ind) "
        "WHERE (g.id = $gid OR g.eventId = $gid) "
        "AND r.label = 'measuredBy' AND coalesce(r.direction, '->') <> '-' "
        "AND coalesce(ind.is_operator, false) = false "
        "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag "
        "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), properties(ind), null AS op_id "
        "UNION ALL "
        "MATCH (g)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(ind) "
        "WHERE (g.id = $gid OR g.eventId = $gid) "
        "AND coalesce(op.label, r.label, '') = 'measuredBy' "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND g <> ind "
        "AND NOT ind:Concept AND NOT ind:ConceptScheme AND NOT ind:Tag "
        "RETURN coalesce(ind.id, ind.eventId, ind.url) AS iid, labels(ind), properties(ind), op.id AS op_id",
        params={"gid": goal_id},
    ).result_set

    indicators: list[dict[str, Any]] = []
    seen_ind: set[str] = set()

    for iid, lbls, raw_props, op_id in ind_rows:
        if not iid or iid in seen_ind or not _admit_edge(visibility, goal_id, iid, operator_id=op_id):
            continue
        props = dict(raw_props or {})
        if is_operator_node(props):
            continue
        labels_list = list(lbls or [])
        node = _project_node(props, labels_list, registry=registry)
        if node["is_terminal"] or (not include_drafts and node["is_draft"]):
            continue
        seen_ind.add(iid)

        # Targets attached via hasTarget to this indicator only (goal-level
        # targets are collected by the standalone query below).
        tgt_rows = g.ro_query(
            "MATCH (src)-[r:hasTarget]->(t) "
            "WHERE (src.id = $iid OR src.eventId = $iid) "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
            "RETURN coalesce(t.id, t.eventId) AS tid, labels(t), properties(t), null AS op_id "
            "UNION ALL "
            "MATCH (src)-[r:IMPL]->(t) "
            "WHERE (src.id = $iid OR src.eventId = $iid) "
            "AND r.label = 'hasTarget' AND coalesce(r.direction, '->') <> '-' "
            "AND coalesce(t.is_operator, false) = false "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
            "RETURN coalesce(t.id, t.eventId) AS tid, labels(t), properties(t), null AS op_id "
            "UNION ALL "
            "MATCH (src)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
            "WHERE (src.id = $iid OR src.eventId = $iid) "
            "AND coalesce(op.label, r.label, '') = 'hasTarget' "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND src <> t "
            "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
            "RETURN coalesce(t.id, t.eventId) AS tid, labels(t), properties(t), op.id AS op_id",
            params={"iid": iid},
        ).result_set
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

        # Readings via canonical goal_judgement.latest_readings + boundary check
        boundary = definition_boundary(sdk, iid)
        boundary_unreadable = boundary is BOUNDARY_UNREADABLE
        readings_list: list[dict[str, Any]] = []
        readings_unavailable = False
        if not boundary_unreadable:
            try:
                raw_readings = latest_readings(
                    sdk, iid, limit=12, since=boundary,
                    admit_node=_visibility_admitter_reader(visibility),
                )
            except Exception as exc:
                logger.warning("Failed latest_readings for indicator %s: %s", iid, exc)
                raw_readings = []
                readings_unavailable = True
            fallbacks = _supplement_reading_fallbacks(
                g, iid, [r.reading_id for r in raw_readings if r.reading_id and _admit_node(visibility, r.reading_id)]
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
        src_rows = g.ro_query(
            "MATCH (i)-[:extractedFrom|references]->(s:Source) "
            "WHERE (i.id = $iid OR i.eventId = $iid OR i.url = $iid) "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sprops "
            "UNION "
            "MATCH (s:Source)-[:references]->(i) "
            "WHERE (i.id = $iid OR i.eventId = $iid OR i.url = $iid) "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sprops",
            params={"iid": iid},
        ).result_set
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
    standalone_rows = g.ro_query(
        "MATCH (g)-[r:hasTarget]->(t) "
        "WHERE (g.id = $gid OR g.eventId = $gid) AND coalesce(r.direction, '->') <> '-' "
        "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
        "RETURN coalesce(t.id, t.eventId), labels(t), properties(t), null AS op_id "
        "UNION ALL "
        "MATCH (g)-[r:IMPL]->(t) "
        "WHERE (g.id = $gid OR g.eventId = $gid) "
        "AND r.label = 'hasTarget' AND coalesce(r.direction, '->') <> '-' "
        "AND coalesce(t.is_operator, false) = false "
        "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
        "RETURN coalesce(t.id, t.eventId), labels(t), properties(t), null AS op_id "
        "UNION ALL "
        "MATCH (g)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(t) "
        "WHERE (g.id = $gid OR g.eventId = $gid) "
        "AND coalesce(op.label, r.label, '') = 'hasTarget' "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND g <> t "
        "AND coalesce(t.is_operator, false) = false "
        "AND NOT t:Concept AND NOT t:ConceptScheme AND NOT t:Tag "
        "RETURN coalesce(t.id, t.eventId), labels(t), properties(t), op.id AS op_id",
        params={"gid": goal_id},
    ).result_set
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
    """Return ``(structural_out_preds, structural_in_preds)`` for hierarchy walks."""
    structural_out = set(_DEFAULT_STRUCTURAL_OUT_PREDS)
    structural_in = set(_DEFAULT_STRUCTURAL_IN_PREDS)
    try:
        hier = declared_hierarchy(registry)
    except Exception:
        hier = ()
    for item in hier or ():
        if not item.predicate or bare_edge_refusal(item.predicate) is not None:
            continue
        if item.predicate in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
            continue
        if item.predicate in ("addresses", "partOf"):
            structural_in.add(item.predicate)
        else:
            structural_out.add(item.predicate)
    return structural_out, structural_in


def _cascade_children_step(
    g: Any,
    parent_id: str,
    *,
    structural_out: set[str],
    structural_in: set[str],
    registry: Any = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> list[dict[str, Any]]:
    """Return one level of committed child nodes & edges under ``parent_id``."""
    raw_edges: list[dict[str, Any]] = []

    # 1. Operator-mediated incoming links: (child)-[:INPUT]->(op)-[:IMPL|NAND|hasPart|coherence]->(parent)
    op_rows = g.ro_query(
        "MATCH (c)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(p) "
        "WHERE (p.id = $pid OR p.eventId = $pid) "
        "AND type(r) IN ['IMPL', 'NAND', 'hasPart', 'coherence'] "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND c <> p "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), properties(c), "
        "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       coalesce(op.direction, r.direction, '->') AS dir",
        params={"pid": parent_id},
    ).result_set
    for cid, clbls, cprops, op_id, mech, pred, direction in op_rows:
        if not cid or cid == parent_id or not _admit_edge(visibility, cid, parent_id, operator_id=op_id):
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
    op_out_rows = g.ro_query(
        "MATCH (p)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid) "
        "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
        "AND coalesce(op.direction, r.direction, '->') <> '-' "
        "AND r.idx >= 1 AND p <> c "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), properties(c), "
        "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, "
        "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
        "       coalesce(op.direction, r.direction, '->') AS dir",
        params={"pid": parent_id},
    ).result_set
    for cid, clbls, cprops, op_id, mech, pred, direction in op_out_rows:
        if not cid or cid == parent_id or not _admit_edge(visibility, parent_id, cid, operator_id=op_id):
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
    dir_in_rows = g.ro_query(
        "MATCH (c)-[r]->(p) "
        "WHERE (p.id = $pid OR p.eventId = $pid) "
        f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(c.is_operator, false) = false "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), properties(c), "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, r.direction AS dir",
        params={"pid": parent_id},
    ).result_set
    for cid, clbls, cprops, rtype, pred, direction in dir_in_rows:
        if not cid or cid == parent_id or not _admit_node(visibility, cid):
            continue
        if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
            continue
        if direction == "-":
            continue
        if pred not in structural_in:
            continue
        raw_edges.append({
            "child_id": cid,
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": cid,
            "to_id": parent_id,
            "edge_kind": "direct",
            "operator_id": None,
            "mechanism": rtype if rtype in ("IMPL", "NAND") else pred,
            "predicate": pred,
            "direction": direction or "->",
        })

    # 3. Structural outgoing links: (parent)-[r]->(child) for hasPart / decomposesInto / dependsOn
    dir_out_rows = g.ro_query(
        "MATCH (p)-[r]->(c) "
        "WHERE (p.id = $pid OR p.eventId = $pid) "
        f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
        "AND coalesce(c.is_operator, false) = false "
        "AND NOT c:Concept AND NOT c:ConceptScheme AND NOT c:Tag "
        "RETURN coalesce(c.id, c.eventId, c.url) AS cid, labels(c), properties(c), "
        "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred, r.direction AS dir",
        params={"pid": parent_id},
    ).result_set
    for cid, clbls, cprops, rtype, pred, direction in dir_out_rows:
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
            "child_labels": list(clbls or []),
            "child_props": dict(cprops or {}),
            "from_id": parent_id,
            "to_id": cid,
            "edge_kind": "direct",
            "operator_id": None,
            "mechanism": pred,
            "predicate": pred,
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
) -> list[dict[str, Any]]:
    """Walk upward from ``root_id`` so zoom-in pins parent goals + indicators/targets."""
    parents: list[dict[str, Any]] = []
    seen = {root_id} | set(exclude_ids or ())
    frontier = [root_id]
    structural_out, structural_in = _allowed_cascade_predicates(registry)
    for _depth in range(3):
        next_frontier: list[str] = []
        for nid in frontier:
            candidates: list[tuple[Any, Any, Any]] = []
            # 1. Mirror ``_cascade_children_step`` step 1 (operator-mediated link
            #    where nid is the input-0 child and the operator points at a parent).
            op_rows = g.ro_query(
                "MATCH (c)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(p) "
                "WHERE (c.id = $nid OR c.eventId = $nid) "
                "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
                "AND coalesce(op.direction, r.direction, '->') <> '-' "
                "AND r.idx >= 1 AND c <> p "
                "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag "
                "RETURN coalesce(p.id, p.eventId), labels(p), properties(p), "
                "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, op.id AS op_id",
                params={"nid": nid},
            ).result_set
            for pid, plbls, pprops, pred, op_id in op_rows:
                if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
                    continue
                if pred not in structural_in and pred != "coherence":
                    continue
                if not _admit_edge(visibility, nid, pid, operator_id=op_id):
                    continue
                candidates.append((pid, plbls, pprops))
            # 1b. Mirror step 1b upward: parent -[:INPUT {idx:0}]-> op -> nid (structural_out).
            op_out_rows = g.ro_query(
                "MATCH (p)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(c) "
                "WHERE (c.id = $nid OR c.eventId = $nid) "
                "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
                "AND coalesce(op.direction, r.direction, '->') <> '-' "
                "AND r.idx >= 1 AND p <> c "
                "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag "
                "RETURN coalesce(p.id, p.eventId), labels(p), properties(p), "
                "       coalesce(op.label, r.label, op.op_type, type(r)) AS pred, op.id AS op_id",
                params={"nid": nid},
            ).result_set
            for pid, plbls, pprops, pred, op_id in op_out_rows:
                if pred in ("measuredBy", "hasTarget") or pred in _SKOS_EXCLUDED_RELS:
                    continue
                if pred not in structural_out:
                    continue
                if not _admit_edge(visibility, pid, nid, operator_id=op_id):
                    continue
                candidates.append((pid, plbls, pprops))
            # 2. Mirror step 2: direct/IMPL incoming child->parent (structural_in).
            in_rows = g.ro_query(
                "MATCH (c)-[r]->(p) "
                "WHERE (c.id = $nid OR c.eventId = $nid) "
                "AND coalesce(c.is_operator, false) = false "
                f"AND NOT type(r) IN [{_SKOS_REL_CYPHER}] "
                "AND coalesce(r.direction, '->') <> '-' "
                "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag "
                "RETURN coalesce(p.id, p.eventId), labels(p), properties(p), "
                "       coalesce(r.label, type(r)) AS pred",
                params={"nid": nid},
            ).result_set
            for pid, plbls, pprops, pred in in_rows:
                if pred in ("measuredBy", "hasTarget", "consideredIn", "selectedIn"):
                    continue
                if pred not in structural_in:
                    continue
                candidates.append((pid, plbls, pprops))
            # 3. Mirror step 3 walked upward: parent --structural_out--> child.
            out_rows = g.ro_query(
                "MATCH (p)-[r]->(c) "
                "WHERE (c.id = $nid OR c.eventId = $nid) "
                "AND coalesce(p.is_operator, false) = false "
                "AND NOT p:Concept AND NOT p:ConceptScheme AND NOT p:Tag "
                "AND coalesce(r.direction, '->') <> '-' "
                "RETURN coalesce(p.id, p.eventId), labels(p), properties(p), "
                "       type(r) AS rtype, coalesce(r.label, type(r)) AS pred",
                params={"nid": nid},
            ).result_set
            for pid, plbls, pprops, rtype, pred in out_rows:
                if rtype == "INPUT":
                    continue
                if pred not in structural_out:
                    continue
                candidates.append((pid, plbls, pprops))
            for pid, plbls, pprops in candidates:
                if not pid or pid in seen or not _admit_node(visibility, pid):
                    continue
                props = dict(pprops or {})
                if is_operator_node(props):
                    continue
                proj_node = _project_node(props, list(plbls or []), registry=registry)
                if proj_node["is_terminal"] or (not include_drafts and proj_node["is_draft"]):
                    continue
                seen.add(pid)
                next_frontier.append(pid)
                inds, orphans = _collect_indicator_surface(
                    sdk,
                    g,
                    pid,
                    registry=registry,
                    visibility=visibility,
                    include_drafts=include_drafts,
                )
                why_map = assemble_why_blocks(sdk._get_proj(), [pid])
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
) -> list[dict[str, Any]]:
    if not node_ids:
        return []
    rows = g.ro_query(
        "MATCH (n)-[r:consideredIn|selectedIn]->(e:Event) "
        f"WHERE coalesce(n.id, n.eventId, n.url) IN $ids AND ({_DECISION_KIND_PREFILTER}) "
        "RETURN DISTINCT coalesce(e.id, e.eventId) AS did, properties(e), "
        "       collect(DISTINCT coalesce(n.id, n.eventId, n.url)) AS via_ids",
        params={"ids": list(dict.fromkeys(node_ids))},
    ).result_set
    decisions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for did, props_raw, via_ids in rows:
        if not did or did in seen or not _admit_node(visibility, did):
            continue
        props = dict(props_raw or {})
        if not names_a_decision(props.get("eventKind")):
            continue
        seen.add(did)
        sel_cnt = _visible_selected_count(g, did, visibility)
        decisions.append({
            "decision_id": did,
            "title": props.get("name") or did,
            "is_finished": is_decision_finished(props.get("endedAt")),
            "is_concluded": is_decision_concluded(props.get("endedAt"), sel_cnt),
            "selected_count": sel_cnt,
            "via_entity_ids": [v for v in (via_ids or []) if _admit_node(visibility, v)],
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

    resolved = _ro_resolve_entity(g, root_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Entity not found: {root_id!r}")
    root_labels, root_raw = resolved
    canonical_root_id = _entity_id_of(root_raw) or root_id
    if not _admit_node(visibility, canonical_root_id):
        raise SenseMakingNotFoundError(f"Entity not found: {root_id!r}")

    root_node = _project_node(root_raw, root_labels, registry=registry)
    why_blocks = assemble_why_blocks(proj, [canonical_root_id])
    root_why = _filter_why_block(why_blocks.get(canonical_root_id), canonical_root_id, visibility)
    indicators, orphan_targets = _collect_indicator_surface(
        sdk,
        g,
        canonical_root_id,
        registry=registry,
        visibility=visibility,
        include_drafts=include_drafts,
    )
    measurement_status, assessments = _measurement_status_for_goal(
        root_why, indicators, orphan_targets
    )

    structural_out, structural_in = _allowed_cascade_predicates(registry)
    nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edge_keys: set[tuple[str, str, str, str | None]] = set()
    visited_tree: set[str] = {canonical_root_id}
    frontier: list[tuple[str, int]] = [(canonical_root_id, 0)]

    while frontier:
        cur_id, cur_depth = frontier.pop(0)
        if cur_depth >= depth_clamped:
            continue
        steps = _cascade_children_step(
            g,
            cur_id,
            structural_out=structural_out,
            structural_in=structural_in,
            registry=registry,
            visibility=visibility,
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
                edges.append({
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
                })
            if cid not in nodes_by_id:
                cnode["tier"] = cur_depth + 1
                cnode["child_count"] = 0
                cnode["has_more_children"] = False
                nodes_by_id[cid] = cnode
            if cid not in visited_tree:
                visited_tree.add(cid)
                if cur_depth + 1 < depth_clamped:
                    frontier.append((cid, cur_depth + 1))

    # Populate child_count & has_more_children for frontier nodes at max depth
    for nid, nitem in nodes_by_id.items():
        if nitem["tier"] == depth_clamped:
            sub_steps = _cascade_children_step(
                g,
                nid,
                structural_out=structural_out,
                structural_in=structural_in,
                registry=registry,
                visibility=visibility,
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
        rel_rows = g.ro_query(
            "MATCH (r_root)-[r:related]-(m) "
            "WHERE (r_root.id = $rid OR r_root.eventId = $rid) "
            "AND coalesce(m.is_operator, false) = false "
            "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent "
            "RETURN DISTINCT coalesce(m.id, m.eventId, m.url) AS mid, labels(m), properties(m)",
            params={"rid": canonical_root_id},
        ).result_set
        seen_rel: set[str] = set()
        for mid, mlbls, mprops in rel_rows:
            if not mid or mid in seen_rel or mid == canonical_root_id or not _admit_node(visibility, mid):
                continue
            mnode = _project_node(dict(mprops or {}), list(mlbls or []), registry=registry)
            if mnode["is_terminal"] or (not include_drafts and mnode["is_draft"]):
                continue
            seen_rel.add(mid)
            related_neighbors.append({**mnode, "epistemic": False, "edge_label": "Related"})

    topic_rows = g.ro_query(
        "MATCH (r_root)-[:TAGGED|HAS_GENRE]->(c) "
        "WHERE (r_root.id = $rid OR r_root.eventId = $rid) "
        "AND coalesce(c.prefLabel, c.name) IS NOT NULL "
        "RETURN DISTINCT coalesce(c.prefLabel, c.name) AS topic",
        params={"rid": canonical_root_id},
    ).result_set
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
    )
    related_decisions = _collect_related_decisions(
        g, [canonical_root_id, *nodes_by_id.keys()], visibility=visibility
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


def list_sense_making_decisions(
    sdk: Any,
    *,
    include_closed: bool = True,
    limit: int = 50,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """List Decision Events (delegating lifecycle classification to ``decision_lifecycle``)."""
    proj = sdk._get_proj()
    g = proj.g
    cap = max(1, min(int(limit or 50), 200))
    rows = g.ro_query(
        "MATCH (e:Event) "
        f"WHERE ({_DECISION_KIND_PREFILTER}) "
        "RETURN coalesce(e.id, e.eventId) AS did, properties(e) "
        "ORDER BY coalesce(e.startedAt, e.createdAt, '') DESC",
    ).result_set
    candidates: list[tuple[str, dict[str, Any], bool]] = []
    seen: set[str] = set()
    for did, raw_props in rows:
        if not did or did in seen or not _admit_node(visibility, did):
            continue
        props = dict(raw_props or {})
        if not names_a_decision(props.get("eventKind")):
            continue
        finished = is_decision_finished(props.get("endedAt"))
        if not include_closed and finished:
            continue
        seen.add(did)
        candidates.append((did, props, finished))

    opt_sets: dict[str, set[str]] = {}
    sel_sets: dict[str, set[str]] = {}
    if candidates:
        cand_dids = [did for did, _, _ in candidates]
        part_rows = g.ro_query(
            "MATCH (opt)-[r:consideredIn|selectedIn]->(e:Event) "
            "WHERE coalesce(e.id, e.eventId) IN $dids "
            "RETURN coalesce(e.id, e.eventId) AS did, type(r) AS rtype, "
            "       coalesce(opt.id, opt.eventId, opt.url) AS oid",
            params={"dids": cand_dids},
        ).result_set
        for dec_id, rtype, oid in part_rows:
            if not dec_id or not oid or not _admit_node(visibility, oid):
                continue
            opt_sets.setdefault(dec_id, set()).add(oid)
            if rtype == "selectedIn":
                sel_sets.setdefault(dec_id, set()).add(oid)

    out: list[dict[str, Any]] = []
    for did, props, finished in candidates:
        sel_cnt = len(sel_sets.get(did, ()))
        opt_cnt = len(opt_sets.get(did, ()))
        out.append({
            "decision_id": did,
            "title": props.get("name") or did,
            "status": status_as_reported(props.get("status")) or "live",
            "is_finished": finished,
            "is_concluded": is_decision_concluded(props.get("endedAt"), sel_cnt),
            "selected_count": sel_cnt,
            "option_count": opt_cnt,
            "started_at": props.get("startedAt"),
            "ended_at": props.get("endedAt"),
        })
    # Prioritize decisions with compared options first (stable sort keeps recency within each bucket)
    out.sort(key=lambda item: 0 if item["option_count"] > 0 else 1)
    capped = out[:cap]
    return {"decisions": capped, "count": len(capped)}


def _visible_selected_count(g: Any, decision_id: str, visibility: ReadVisibilityPolicy | None) -> int:
    if visibility is None:
        return selected_count(g, decision_id)
    rows = g.ro_query(
        "MATCH (s)-[:selectedIn]->(e:Event) "
        "WHERE e.id = $id OR e.eventId = $id "
        "RETURN DISTINCT coalesce(s.id, s.eventId, s.url) AS sid",
        params={"id": decision_id},
    ).result_set
    return sum(1 for r in rows if r and r[0] and _admit_node(visibility, r[0]))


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


def decision_argument_graph(
    sdk: Any,
    decision_id: str,
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Project a Decision's ranked options and depth-2 epistemic argument graph."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()

    d_rows = g.ro_query(
        "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
        "RETURN coalesce(d.id, d.eventId) AS did, labels(d), properties(d) LIMIT 1",
        params={"did": decision_id},
    ).result_set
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

    # Depth-2 epistemic neighbourhood touching options & decision node (operators & direct IMPL/NAND/coherence)
    arg_nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str, str | None]] = set()
    hop_frontier = list(dict.fromkeys([*visible_opt_ids, resolved_did]))
    visited_hop = set(hop_frontier)
    raw_edge_records: list[dict[str, Any]] = []

    for _depth in range(2):
        if not hop_frontier:
            break
        next_frontier: list[str] = []
        # Operator-mediated incoming & outgoing edges on target nodes
        op_rows = g.ro_query(
            "MATCH (src)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r]->(dst) "
            "WHERE (coalesce(src.id, src.eventId) IN $ids OR coalesce(dst.id, dst.eventId) IN $ids) "
            "AND type(r) IN ['IMPL', 'NAND', 'coherence'] "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND src <> dst "
            "AND coalesce(src.is_operator, false) = false "
            "AND coalesce(dst.is_operator, false) = false "
            "AND NOT src:Concept AND NOT src:ConceptScheme AND NOT src:Tag "
            "AND NOT dst:Concept AND NOT dst:ConceptScheme AND NOT dst:Tag "
            "RETURN coalesce(src.id, src.eventId, src.url) AS sid, labels(src), properties(src), "
            "       coalesce(dst.id, dst.eventId, dst.url) AS did, labels(dst), properties(dst), "
            "       op.id AS op_id, coalesce(op.op_type, type(r)) AS mech, coalesce(op.label, r.label, op.op_type, type(r)) AS pred, "
            "       coalesce(op.direction, r.direction, '->') AS dir",
            params={"ids": hop_frontier},
        ).result_set
        for sid, slbls, sprops, tid, tlbls, tprops, op_id, mech, pred, direction in op_rows:
            if not _admit_edge(visibility, sid, tid, operator_id=op_id):
                continue
            if is_operator_node(dict(sprops or {})) or is_operator_node(dict(tprops or {})):
                continue
            if pred in _SKOS_EXCLUDED_RELS or direction == "-":
                continue
            if pred not in _ARGUMENT_PREDICATES:
                continue
            raw_edge_records.append({
                "from_id": sid, "from_labels": list(slbls or []), "from_props": dict(sprops or {}),
                "to_id": tid, "to_labels": list(tlbls or []), "to_props": dict(tprops or {}),
                "operator_id": op_id, "edge_kind": "operator",
                "mechanism": mech, "predicate": pred, "direction": direction,
            })
            for nid in (sid, tid):
                if nid not in visited_hop:
                    visited_hop.add(nid)
                    next_frontier.append(nid)

        # Legacy direct IMPL/NAND edges without operators
        dir_rows = g.ro_query(
            "MATCH (src)-[r:IMPL|NAND]->(dst) "
            "WHERE (coalesce(src.id, src.eventId) IN $ids OR coalesce(dst.id, dst.eventId) IN $ids) "
            "AND coalesce(src.is_operator, false) = false "
            "AND coalesce(dst.is_operator, false) = false "
            "AND coalesce(r.direction, '->') <> '-' "
            "AND NOT src:Concept AND NOT src:ConceptScheme AND NOT src:Tag "
            "AND NOT dst:Concept AND NOT dst:ConceptScheme AND NOT dst:Tag "
            "RETURN coalesce(src.id, src.eventId, src.url) AS sid, labels(src), properties(src), "
            "       coalesce(dst.id, dst.eventId, dst.url) AS did, labels(dst), properties(dst), "
            "       type(r) AS mech, coalesce(r.label, type(r)) AS pred, coalesce(r.direction, '->') AS dir",
            params={"ids": hop_frontier},
        ).result_set
        for sid, slbls, sprops, tid, tlbls, tprops, mech, pred, direction in dir_rows:
            if not _admit_edge(visibility, sid, tid) or direction == "-":
                continue
            if is_operator_node(dict(sprops or {})) or is_operator_node(dict(tprops or {})):
                continue
            if pred not in _ARGUMENT_PREDICATES:
                continue
            raw_edge_records.append({
                "from_id": sid, "from_labels": list(slbls or []), "from_props": dict(sprops or {}),
                "to_id": tid, "to_labels": list(tlbls or []), "to_props": dict(tprops or {}),
                "operator_id": None, "edge_kind": "direct",
                "mechanism": mech, "predicate": pred, "direction": direction,
            })
            for nid in (sid, tid):
                if nid not in visited_hop:
                    visited_hop.add(nid)
                    next_frontier.append(nid)

        hop_frontier = next_frontier

    op_ids = [r["operator_id"] for r in raw_edge_records if r["operator_id"]]
    mit_by_op = _mitigations_for_operators(g, op_ids, visibility=visibility)

    excluded_arg_ids = set(visible_opt_ids) | {resolved_did}
    for rec in raw_edge_records:
        sid, tid = rec["from_id"], rec["to_id"]
        snode = _project_node(rec["from_props"], rec["from_labels"], registry=registry)
        tnode = _project_node(rec["to_props"], rec["to_labels"], registry=registry)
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
        # The belief that carries the signal is the FLOW source: a `<-` edge's
        # confidence travels from `to` to `from`, so its source belief is the
        # target node's; `->` (and the mutual default) keeps the `from` node's.
        fwd, bwd = direction_flows(rec["direction"])
        flow_src_belief = tnode["belief"] if (bwd and not fwd) else snode["belief"]
        sig_label, w_score = _edge_signal_label(
            mechanism=rec["mechanism"],
            src_belief=flow_src_belief,
            mitigations=mits,
            predicate=rec["predicate"],
        )
        edges.append({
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
            "operator_id": rec["operator_id"],
            "mitigations": mits,
            "signal_label": sig_label,
            "signal_weight": w_score,
        })

    # Sources backing options, decision & claims (both outgoing extractedFrom/references and incoming Source->references)
    all_claim_ids = list(dict.fromkeys([resolved_did, *visible_opt_ids, *arg_nodes_by_id.keys()]))
    sources: list[dict[str, Any]] = []
    if all_claim_ids:
        s_rows = g.ro_query(
            "MATCH (n)-[:references|extractedFrom]->(s:Source) "
            "WHERE coalesce(n.id, n.eventId, n.url) IN $ids "
            "RETURN coalesce(s.id, s.url) AS sid, properties(s) AS sprops, "
            "       coalesce(n.id, n.eventId, n.url) AS fid "
            "UNION ALL "
            "MATCH (s:Source)-[:references]->(n) "
            "WHERE coalesce(n.id, n.eventId, n.url) IN $ids "
            "RETURN coalesce(s.id, s.url) AS sid, properties(s) AS sprops, "
            "       coalesce(n.id, n.eventId, n.url) AS fid",
            params={"ids": all_claim_ids},
        ).result_set
        src_by_id: dict[str, dict[str, Any]] = {}
        for sid, sprops, fid in s_rows:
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
            if fid and _admit_node(visibility, fid) and fid not in entry["for_entity_ids"]:
                entry["for_entity_ids"].append(fid)
        sources = list(src_by_id.values())

    # Affected goals connected via addresses / hasPart from options
    affected_goals: list[dict[str, Any]] = []
    goal_kinds = (
        set(registry.read_filter_kinds("goal"))
        if registry is not None
        else {"goal", "core:goal"}
    )
    if visible_opt_ids:
        g_rows = g.ro_query(
            "MATCH (o)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[r:IMPL]->(g:Object) "
            "WHERE (o.id IN $ids OR o.eventId IN $ids) "
            "AND coalesce(op.status, 'live') = 'live' AND coalesce(op.outdated, false) = false "
            "AND coalesce(op.direction, r.direction, '->') <> '-' "
            "AND r.idx >= 1 AND o <> g AND g.objectKind IN $gkinds "
            "RETURN DISTINCT g.id, labels(g), properties(g), op.id AS op_id "
            "UNION ALL "
            "MATCH (o)-[r:addresses|hasPart]->(g:Object) "
            "WHERE (o.id IN $ids OR o.eventId IN $ids) AND coalesce(r.direction, '->') <> '-' AND g.objectKind IN $gkinds "
            "RETURN DISTINCT g.id, labels(g), properties(g), null AS op_id "
            "UNION ALL "
            "MATCH (o)-[r:IMPL]->(g:Object) "
            "WHERE (o.id IN $ids OR o.eventId IN $ids) AND r.label = 'addresses' "
            "AND coalesce(r.direction, '->') <> '-' AND g.objectKind IN $gkinds "
            "RETURN DISTINCT g.id, labels(g), properties(g), null AS op_id",
            params={"ids": visible_opt_ids, "gkinds": sorted(goal_kinds)},
        ).result_set
        seen_goals: set[str] = set()
        for gid, glbls, gprops, op_id in g_rows:
            if not gid or gid in seen_goals or not _admit_node(visibility, gid):
                continue
            if op_id and not _admit_node(visibility, op_id):
                continue
            gnode = _project_node(dict(gprops or {}), list(glbls or []), registry=registry)
            if not gnode["is_terminal"]:
                seen_goals.add(gid)
                affected_goals.append(gnode)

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
            or meta["ep_state"] != "measured"
            or basis_node == "scenario-committed"
        ):
            ep_st = meta["ep_state"]
            conf_val = meta["belief"]
            b_label = meta["belief_label"]
        else:
            ep_st = "measured"
            conf_val = round(float(conf), 4)
            b_label = f"{round(float(conf_val) * 100)}% scenario confidence"
        options.append({
            **meta,
            "option_id": oid,
            "rank": row.get("rank"),
            "role": row.get("role"),
            "confidence": conf_val,
            "ep_state": ep_st,
            "belief_label": b_label,
            "basis": row.get("basis"),
            "signal_label": _weighted_option_signal(oid, edges),
        })

    visible_selected = [oid for oid in roles_res["selected"] if _admit_node(visibility, oid)]
    return {
        "decision": {
            **dec_node,
            "decision_id": resolved_did,
            "is_finished": is_decision_finished(d_props.get("endedAt")),
            "is_concluded": is_decision_concluded(d_props.get("endedAt"), len(visible_selected)),
            "selected": visible_selected,
        },
        "options": options,
        "nodes": list(arg_nodes_by_id.values()),
        "edges": edges,
        "sources": sources,
        "affected_goals": affected_goals,
        "ranking_unavailable": ranking_unavailable,
        "ranking_error": ranking_error,
    }


def entity_history_and_sources(
    sdk: Any,
    entity_id: str,
    *,
    limit: int = 25,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return Sources, ``CORRECTS`` revision chain, readings & confidence history."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()
    cap = max(1, min(int(limit or 25), 100))

    resolved = _ro_resolve_entity(g, entity_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
    labels_list, raw_props = resolved
    eid = _entity_id_of(raw_props) or entity_id
    if not _admit_node(visibility, eid):
        raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")

    entity = _project_node(raw_props, labels_list, registry=registry)

    # 1. Provenance sources
    src_rows = g.ro_query(
        "MATCH (n)-[:references|extractedFrom]->(s:Source) "
        "WHERE (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sprops "
        "UNION "
        "MATCH (s:Source)-[:references]->(n) "
        "WHERE (n.id = $eid OR n.eventId = $eid OR n.url = $eid) "
        "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sprops",
        params={"eid": eid},
    ).result_set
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
        seen_chain: set[str] = set()
        for _ in range(min(cap, 32)):
            if not cur or cur in seen_chain or not _admit_node(visibility, cur):
                break
            seen_chain.add(cur)
            p_rows = g.ro_query(
                "MATCH (p:Point {id:$id}) RETURN labels(p), properties(p) LIMIT 1",
                params={"id": cur},
            ).result_set
            if not p_rows:
                break
            plbls, pprops_raw = p_rows[0]
            pprops = dict(pprops_raw or {})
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
                "id": cur,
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
                "MATCH (p:Point {id:$id})-[:CORRECTS]->(old:Point) "
                "RETURN old.id ORDER BY old.createdAt DESC LIMIT 1",
                params={"id": cur},
            ).result_set
            cur = older_rows[0][0] if older_rows else None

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
        boundary = definition_boundary(sdk, eid)
        if boundary is BOUNDARY_UNREADABLE:
            boundary_unreadable = True
            readings_unavailable = True
        else:
            try:
                raw_r = latest_readings(
                    sdk, eid, limit=cap, since=boundary,
                    admit_node=_visibility_admitter_reader(visibility),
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
                logger.warning("Failed readings history for %s: %s", eid, exc)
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

    return {
        "entity": entity,
        "sources": sources,
        "revisions": revisions,
        "readings": readings,
        "readings_unavailable": readings_unavailable,
        "boundary_unreadable": boundary_unreadable,
        "confidence_history": confidence_history,
        "confidence_history_unavailable": confidence_history_unavailable,
        "confidence_history_note": confidence_history_note,
    }


__all__ = [
    "ReadVisibilityPolicy",
    "SenseMakingNotFoundError",
    "build_workspace_url",
    "decision_argument_graph",
    "entity_history_and_sources",
    "goal_cascade_projection",
    "list_sense_making_decisions",
    "list_sense_making_goals",
    "search_entities",
]
