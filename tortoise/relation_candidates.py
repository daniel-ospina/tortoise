"""Ontology-constrained entity-first relation oracle and Jev/LLM suggester (#15703).

Zero hosted/auth imports: reads exclusively via ``proj.g.ro_query(...)`` and
consults ``pack_registry``, ``relation_guards``, ``relation_write``,
``decision_lifecycle``, and ``weights`` as the single source of truth.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import llm_choice, s2_decision_seam
from .decision_lifecycle import names_a_decision
from .live import (
    _terminal_excluded,
    direction_flows,
    is_neutral_direction,
    operator_semantics_matches,
)
from .pack_registry import CORE_ALIASED_KINDS, bare_edge_refusal
from .relation_guards import (
    PLAN_AMBIGUOUS,
    declared_write_plan,
    orient_declared_pair,
    relation_pair_verdict,
)
from .relation_write import (
    RELATION_DIRECT,
    RELATION_STRUCTURAL,
    _direction_for,
    _label_direction,
)
from .sense_making import (
    ReadVisibilityPolicy,
    SenseMakingNotFoundError,
    _admit_node,
    _entity_id_of,
    _mitigations_for_operators,
    _project_node,
    _ro_resolve_entity,
    _safe_registry,
)
from .weights import MITIGATION_MODULATOR_LADDER, mitigation_multiplier

logger = logging.getLogger(__name__)

_BARE_LAYER_LABELS = frozenset(
    {
        "Object",
        "Subject",
        "Event",
        "Point",
        "Source",
        "core:Object",
        "core:Subject",
        "core:Event",
        "core:Point",
        "core:Source",
    }
)

_STRUCTURAL_PREDICATES = frozenset(
    {
        "hasPart",
        "dependsOn",
        "ownedBy",
        "consideredIn",
        "selectedIn",
        "related",
        "serves",
        "managedBy",
    }
)

# Canonical user-facing wording (ONTOLOGY §8; never `opposes` or `challenges`).
_PLAIN_LABELS: dict[str, str] = {
    "measuredBy": "Measured by",
    "hasTarget": "Target bar",
    "ownedBy": "Accountable owner",
    "managedBy": "Managed by",
    "addresses": "Works toward",
    "hasPart": "Includes",
    "decomposesInto": "Breaks into",
    "partOf": "Part of",
    "dependsOn": "Depends on",
    "serves": "Provides to",
    "realises": "Implements",
    "causes": "Drives",
    "produces": "Produces",
    "consideredIn": "Consider as option",
    "selectedIn": "Chosen option",
    "supports": "Supports",
    "mutuallySupportive": "Mutually supportive",
    "refutes": "Refutes",
    "mutuallyExclusive": "Contradicts",
    "groundedIn": "Grounded in",
    "implements": "Implements",
    "fixes": "Fixes",
    "deploysTo": "Deploys to",
    "blocks": "Blocks",
    "assignedTo": "Assigned to",
    "partOfSprint": "Part of sprint",
    "constrainedBy": "Constrained by",
    "boundedBy": "Bounded by",
    "marks": "Marks valuation",
    "contains": "Contains",
    "distributesVia": "Distributes via",
    "targets": "Targets",
    "optimizedFor": "Optimized for",
    "manifests": "Manifests",
    "related": "Related",
}

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_PRIORITY_ORDER: tuple[str, ...] = (
    "measuredBy",
    "hasTarget",
    "ownedBy",
    "addresses",
    "consideredIn",
    "supports",
    "refutes",
    "mutuallySupportive",
    "mutuallyExclusive",
    "hasPart",
    "decomposesInto",
    "dependsOn",
    "serves",
    "realises",
    "related",
)


def _display_label(predicate: str, semantics: str | None = None) -> str:
    if predicate in _PLAIN_LABELS:
        return _PLAIN_LABELS[predicate]
    if semantics and semantics in _PLAIN_LABELS:
        return _PLAIN_LABELS[semantics]
    spaced = _CAMEL_RE.sub(r"\1 \2", predicate or "").strip().lower()
    return spaced.capitalize() if spaced else "Related"


def _normalize_kind(kind: str | None) -> str | None:
    if not isinstance(kind, str):
        return None
    k = kind.strip()
    if not k:
        return None
    if ":" not in k and k in CORE_ALIASED_KINDS:
        return f"core:{k}"
    return k


def _upward_ancestors(kind: str | None, layer: str, registry: Any) -> list[str]:
    """Return ordered kind + UPWARD ancestors only (no descendants, no bare layers).

    ``expand_kind`` is the registry's MEMBERSHIP closure: ancestors AND
    descendants AND equivalents. The downward half is removed with
    ``read_filter_kinds``, the registry's own DOWN-ONLY closure (the kind, its
    transitive descendants, its equivalents and spellings). ``get_subclasses``
    is NOT a substitute for it: it returns only DIRECT children, so a
    depth-≥2 descendant (e.g. ``venture:condition``, whose broader chain runs
    through ``product-strategy:requirement`` to ``core:Object``) survived the
    exclusion and entered the candidate kinds as a fake "ancestor" — a kind is
    not a kind it is merely a broader-relative of, so the oracle offered
    relations declared only for that descendant (``gatedBy`` on
    ``venture:tranche -> core:Object``).
    """
    norm = _normalize_kind(kind)
    candidates: list[str] = []
    for raw in (norm, kind):
        if raw and raw not in candidates:
            candidates.append(raw)
    if norm and registry is not None:
        try:
            downward = set(registry.read_filter_kinds(norm) or ())
            expanded = registry.expand_kind(norm) or ()
            for k in expanded:
                if k in downward or k in _BARE_LAYER_LABELS:
                    continue
                if k not in candidates:
                    candidates.append(k)
        except Exception:
            pass
    if not candidates and layer:
        candidates.append(layer)
    return candidates


def _preview_sentence(
    predicate: str,
    from_title: str,
    to_title: str,
    *,
    swapped: bool = False,
) -> str:
    a, b = (to_title, from_title) if swapped else (from_title, to_title)
    templates: dict[str, str] = {
        "measuredBy": f"{a} is tracked by {b}",
        "hasTarget": f"{a} has target bar {b}",
        "ownedBy": f"{a} is owned by {b}",
        "addresses": f"{a} works toward {b}",
        "hasPart": f"{a} includes {b}",
        "decomposesInto": f"{a} breaks down into {b}",
        "partOf": f"{a} is part of {b}",
        "dependsOn": f"{a} depends on {b}",
        "serves": f"{a} provides capability to {b}",
        "realises": f"{a} implements {b}",
        "causes": f"{a} drives {b}",
        "consideredIn": f"{a} is weighed as an option in {b}",
        "supports": f"{a} supports confidence in {b}",
        "mutuallySupportive": f"{a} and {b} reinforce each other",
        "refutes": f"{a} refutes confidence in {b}",
        "mutuallyExclusive": f"{a} and {b} contradict each other",
        "related": f"{a} and {b} are related",
    }
    return templates.get(predicate, f"{a} {_display_label(predicate).lower()} {b}")


def _existing_pair_state(
    g: Any,
    from_id: str | None,
    to_id: str | None,
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> tuple[str | None, bool, bool]:
    """Return ``(existing_mechanism, serves_b_to_a, serves_a_to_b)`` via ``ro_query`` only."""
    if not from_id or not to_id:
        return None, False, False

    existing_mech: str | None = None
    op_rows = g.ro_query(
        "MATCH (a)-[:INPUT]->(op:Point {is_operator:true})<-[:INPUT]-(b) "
        "WHERE ((coalesce(a.id, a.eventId, a.url) = $aid AND coalesce(b.id, b.eventId, b.url) = $bid) "
        "    OR (coalesce(a.id, a.eventId, a.url) = $bid AND coalesce(b.id, b.eventId, b.url) = $aid)) "
        f"AND {_terminal_excluded('op.status')} "
        "RETURN DISTINCT op.id, coalesce(op.op_type, 'IMPL'), coalesce(op.direction, '->')",
        params={"aid": from_id, "bid": to_id},
    ).result_set
    if visibility is not None:
        op_rows = [r for r in op_rows if r and _admit_node(visibility, r[0])]
    op_rows = [r for r in op_rows if r and not is_neutral_direction(r[2])]
    if op_rows:
        op_ids = [r[0] for r in op_rows if r and r[0]]
        input_rows = g.ro_query(
            "MATCH (x)-[ri:INPUT]->(op:Point) WHERE op.id IN $oids "
            "RETURN op.id, coalesce(x.id, x.eventId, x.url), ri.idx",
            params={"oids": op_ids},
        ).result_set
        inputs_by_op: dict[str, dict[str, int | None]] = {}
        for oid, xid, idx in input_rows:
            if not oid or not xid:
                continue
            inputs_by_op.setdefault(oid, {})[xid] = idx
        for oid, otype, odir in op_rows:
            if str(otype) not in ("IMPL", "NAND", "coherence"):
                continue
            slots = inputs_by_op.get(oid) or {}
            if from_id not in slots or to_id not in slots:
                continue
            if any(v is None for v in slots.values()):
                existing_mech = str(otype)
                break
            ordered = [k for k, _ in sorted(slots.items(), key=lambda kv: (kv[1], kv[0]))]
            if len(ordered) == 2:
                existing_mech = str(otype)
                break
            fwd, bwd = direction_flows(odir)
            mutual = bool(fwd and bwd)
            if otype == "IMPL" or not mutual:
                source_id = ordered[0]
                if (from_id == source_id) != (to_id == source_id):
                    existing_mech = str(otype)
                    break
            else:
                existing_mech = str(otype)
                break
    if existing_mech is None:
        dir_rows = g.ro_query(
            "MATCH (a)-[r:IMPL|NAND|coherence]-(b) "
            "WHERE (coalesce(a.id, a.eventId, a.url) = $aid AND coalesce(b.id, b.eventId, b.url) = $bid) "
            "AND coalesce(a.is_operator, false) = false "
            "AND coalesce(b.is_operator, false) = false "
            "RETURN type(r) AS mech, r.direction",
            params={"aid": from_id, "bid": to_id},
        ).result_set
        for row in dir_rows:
            if row and row[0] and not is_neutral_direction(row[1]):
                existing_mech = str(row[0])
                break

    def _row_is_serves(row: Any) -> bool:
        if not row or not _admit_node(visibility, row[0]):
            return False
        if is_neutral_direction(row[3]):
            return False
        return operator_semantics_matches(
            row[1],
            wanted="serves",
            stored_label=row[2],
            fallback_labels=("serves",),
        )

    serves_b_to_a = any(
        row and not is_neutral_direction(row[0])
        for row in g.ro_query(
            "MATCH (src)-[r]->(dst) "
            "WHERE (type(r) = 'serves' OR r.label = 'serves') "
            "AND coalesce(dst.id, dst.eventId, dst.url) = $aid "
            "AND coalesce(src.id, src.eventId, src.url) = $bid "
            "RETURN r.direction",
            params={"aid": from_id, "bid": to_id},
        ).result_set
    )
    if not serves_b_to_a:
        _sb_ops = g.ro_query(
            "MATCH (src)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[r]->(dst) "
            "WHERE type(r) IN ['IMPL', 'coherence'] "
            "AND r.idx > 0 "
            f"AND {_terminal_excluded('op.status')} "
            "AND coalesce(dst.id, dst.eventId, dst.url) = $aid "
            "AND coalesce(src.id, src.eventId, src.url) = $bid "
            "RETURN DISTINCT op.id, op.semantics, op.label, op.direction",
            params={"aid": from_id, "bid": to_id},
        ).result_set
        serves_b_to_a = any(_row_is_serves(r) for r in _sb_ops)
    serves_a_to_b = any(
        row and not is_neutral_direction(row[0])
        for row in g.ro_query(
            "MATCH (src)-[r]->(dst) "
            "WHERE (type(r) = 'serves' OR r.label = 'serves') "
            "AND coalesce(src.id, src.eventId, src.url) = $aid "
            "AND coalesce(dst.id, dst.eventId, dst.url) = $bid "
            "RETURN r.direction",
            params={"aid": from_id, "bid": to_id},
        ).result_set
    )
    if not serves_a_to_b:
        _sa_ops = g.ro_query(
            "MATCH (src)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})-[r]->(dst) "
            "WHERE type(r) IN ['IMPL', 'coherence'] "
            "AND r.idx > 0 "
            f"AND {_terminal_excluded('op.status')} "
            "AND coalesce(src.id, src.eventId, src.url) = $aid "
            "AND coalesce(dst.id, dst.eventId, dst.url) = $bid "
            "RETURN DISTINCT op.id, op.semantics, op.label, op.direction",
            params={"aid": from_id, "bid": to_id},
        ).result_set
        serves_a_to_b = any(_row_is_serves(r) for r in _sa_ops)
    return existing_mech, serves_b_to_a, serves_a_to_b


def _edge_mitigation_candidates(
    g: Any,
    from_id: str,
    to_id: str | None,
    target_operator_id: str,
    *,
    registry: Any,
    visibility: ReadVisibilityPolicy | None,
) -> dict[str, Any]:
    if not _admit_node(visibility, target_operator_id):
        raise SenseMakingNotFoundError(f"Operator or endpoint not accessible: {target_operator_id!r}")
    resolved_from: str | None = None
    resolved_to: str | None = None
    for idx, endpoint in enumerate((from_id, to_id)):
        if not endpoint:
            continue
        resolved_ep = _ro_resolve_entity(g, endpoint)
        canonical_ep = (_entity_id_of(resolved_ep[1]) or endpoint) if resolved_ep else endpoint
        if not resolved_ep or not _admit_node(visibility, canonical_ep):
            raise SenseMakingNotFoundError(f"Endpoint not accessible: {endpoint!r}")
        if idx == 0:
            resolved_from = canonical_ep
        else:
            resolved_to = canonical_ep

    op_rows = g.ro_query(
        "MATCH (op:Point {id: $opid}) "
        "WHERE coalesce(op.is_operator, false) = true "
        "OPTIONAL MATCH (src)-[:INPUT {idx:0}]->(op)-[r]->(dst) "
        "WHERE r.idx >= 1 "
        "RETURN op.id, op.op_type, op.direction, coalesce(op.label, ''), coalesce(src.id, src.eventId, src.url) AS sid, labels(src), properties(src), "
        "       coalesce(dst.id, dst.eventId, dst.url) AS did, labels(dst), properties(dst)",
        params={"opid": target_operator_id},
    ).result_set
    if not op_rows:
        raise SenseMakingNotFoundError(f"Operator not found: {target_operator_id!r}")

    for row in op_rows:
        if row and len(row) > 4 and row[4] and not _admit_node(visibility, row[4]):
            raise SenseMakingNotFoundError(f"Endpoint not accessible: {row[4]!r}")
        if row and len(row) > 7 and row[7] and not _admit_node(visibility, row[7]):
            raise SenseMakingNotFoundError(f"Endpoint not accessible: {row[7]!r}")
    connected_rows = [r for r in op_rows if r and r[4] and r[7]]
    if resolved_from and resolved_to:
        matching = [r for r in connected_rows if r[4] == resolved_from and r[7] == resolved_to]
        if not matching:
            raise ValueError(
                f"Operator {target_operator_id!r} does not link source {resolved_from!r} to target {resolved_to!r}."
            )
    elif resolved_from:
        matching = [r for r in connected_rows if r[4] == resolved_from]
        if not matching:
            raise ValueError(
                f"Operator {target_operator_id!r} does not link source {resolved_from!r}."
            )
    elif resolved_to:
        matching = [r for r in connected_rows if r[7] == resolved_to]
        if not matching:
            raise ValueError(
                f"Operator {target_operator_id!r} does not link target {resolved_to!r}."
            )
    else:
        matching = op_rows
    _opid, op_type, op_dir, op_label, sid, slbls, sprops, did, dlbls, dprops = matching[0]
    if not any(direction_flows(op_dir)):
        raise ValueError(
            f"Operator {target_operator_id!r} has neutral direction '-' and does not propagate confidence; it cannot be mitigated."
        )
    op_label_text = str(op_label or "")
    op_decl_dir = _label_direction(op_label_text)
    if op_decl_dir is not None and not any(direction_flows(op_decl_dir)):
        raise ValueError(
            f"Operator {target_operator_id!r} carries neutral predicate {op_label_text!r} and cannot be mitigated."
        )

    x_title = (
        _project_node(dict(sprops or {}), list(slbls or []), registry=registry)["title"]
        if sid
        else str(from_id)
    )
    y_title = (
        _project_node(dict(dprops or {}), list(dlbls or []), registry=registry)["title"]
        if did
        else str(to_id or "target")
    )

    # Match sense_making_routes.py `count(ro) == 1` across self-support and duplicate targets.
    mits = (
        _mitigations_for_operators(g, [target_operator_id], visibility=visibility).get(
            target_operator_id, []
        )
        if len(op_rows) <= 1
        else []
    )
    active_mit = mits[0] if mits else None
    prompt = (
        "Update relevance modifier"
        if active_mit is not None
        else f"Add relevance modifier for {x_title} on {y_title}"
    )

    candidates: list[dict[str, Any]] = []
    for mag in ("slight", "moderate", "strong", "decisive"):
        charges = MITIGATION_MODULATOR_LADDER.get(mag, {})
        for charge in ("decrease", "increase"):
            if charge not in charges:
                continue
            mult = mitigation_multiplier(charge, mag)
            verb_word = "Raises relevance" if charge == "increase" else "Lowers relevance"
            candidates.append({
                "id": f"{charge}:{mag}",
                "predicate": "mitigated_by",
                "charge": charge,
                "magnitude": mag,
                "multiplier": mult,
                "display_label": f"{verb_word} · {mag} ({mult}×)",
                "preview": f"{verb_word} of {x_title} on {y_title} ({mult}×)",
                "write_path": "mitigation",
                "mechanism": op_type or "IMPL",
                "epistemic": True,
                "flippable": False,
                "swapped_ends": False,
            })

    return {
        "mode": "edge_mitigation",
        "pair_kind": "edge_mitigation",
        "operator_id": target_operator_id,
        "x": {"id": sid or from_id, "title": x_title},
        "y": {"id": did or to_id, "title": y_title},
        "prompt": prompt,
        "active_mitigation": active_mit,
        "primary": candidates[:4],
        "more": candidates[4:],
        "candidates": candidates,
        "legal_ids": [c["id"] for c in candidates],
        "auto_selected": False,
        "suggested_id": None,
        "existing_mechanism": op_type,
    }


def _candidate_entry(
    pred: str,
    *,
    cand_id: str | None = None,
    semantics: str | None = None,
    mechanism: str | None = None,
    write_path: str | None = None,
    direction: str | None = None,
    epistemic: bool = False,
    from_title: str = "",
    to_title: str = "",
    swapped_ends: bool = False,
    flippable: bool = False,
    from_id: str | None = None,
    to_id: str | None = None,
    auto_selected: bool = False,
) -> dict[str, Any]:
    effective_from = to_id if swapped_ends else from_id
    effective_to = from_id if swapped_ends else to_id
    return {
        "id": cand_id or pred,
        "predicate": pred,
        "semantics": semantics or pred,
        "mechanism": mechanism,
        "write_path": write_path,
        "direction": direction,
        "epistemic": epistemic,
        "display_label": _display_label(pred, semantics=semantics),
        "preview": _preview_sentence(pred, from_title, to_title, swapped=swapped_ends),
        "swapped_ends": swapped_ends,
        "flippable": flippable,
        "effective_from_id": effective_from,
        "effective_to_id": effective_to,
        "auto_selected": auto_selected,
    }


def legal_relation_candidates(
    sdk: Any,
    from_id: str,
    to_id: str | None = None,
    *,
    target_operator_id: str | None = None,
    draft_target: Mapping[str, Any] | None = None,
    context_view: str | None = None,
    visibility: ReadVisibilityPolicy | None = None,
) -> dict[str, Any]:
    """Return ontology-legal relation choices between two entities or for an edge."""
    proj = sdk._get_proj()
    g = proj.g
    registry = _safe_registry()

    if target_operator_id is not None:
        return _edge_mitigation_candidates(
            g,
            from_id,
            to_id,
            target_operator_id,
            registry=registry,
            visibility=visibility,
        )

    from_res = _ro_resolve_entity(g, from_id)
    if from_res is None:
        raise SenseMakingNotFoundError(f"Entity not found: {from_id!r}")
    from_labels, from_props = from_res
    canonical_from = _entity_id_of(from_props) or from_id
    if not _admit_node(visibility, canonical_from):
        raise SenseMakingNotFoundError(f"Entity not found: {from_id!r}")
    from_proj = _project_node(from_props, from_labels, registry=registry)

    canonical_to: str | None = None
    if to_id is not None:
        to_res = _ro_resolve_entity(g, to_id)
        if to_res is None:
            raise SenseMakingNotFoundError(f"Entity not found: {to_id!r}")
        to_labels, to_props = to_res
        canonical_to = _entity_id_of(to_props) or to_id
        if not _admit_node(visibility, canonical_to):
            raise SenseMakingNotFoundError(f"Entity not found: {to_id!r}")
        to_proj = _project_node(to_props, to_labels, registry=registry)
    elif draft_target is not None:
        raw_layer = str(draft_target.get("layer") or "Object").strip()
        layer = {
            "object": "Object",
            "subject": "Subject",
            "event": "Event",
            "point": "Point",
            "source": "Source",
            "document": "Source",
            "diary": "Point",
        }.get(raw_layer.lower(), raw_layer)
        kind = draft_target.get("kind")
        title = str(draft_target.get("title") or kind or "New item")
        to_proj = {
            "id": None,
            "layer": layer,
            "kind": kind,
            "title": title,
        }
    else:
        raise ValueError("Either to_id, target_operator_id, or draft_target is required")

    from_layer = from_proj["layer"]
    to_layer = to_proj["layer"]
    from_anc = _upward_ancestors(from_proj.get("kind"), from_layer, registry)
    to_anc = _upward_ancestors(to_proj.get("kind"), to_layer, registry)
    from_title = from_proj["title"]
    to_title = to_proj["title"]

    existing_mech, serves_b_to_a, serves_a_to_b = _existing_pair_state(
        g, canonical_from, canonical_to, visibility=visibility
    )

    by_id: dict[str, dict[str, Any]] = {}

    # 1. Enumerate pack-declared predicates via relation_guards (ancestor inheritance)
    declared_rows = list(registry.list_relations()) if registry is not None else []
    seen_preds: set[str] = set()
    pred_meta: dict[str, dict[str, Any]] = {}
    for row in declared_rows:
        p = row.get("predicate")
        if not p:
            continue
        if p not in pred_meta:
            pred_meta[p] = row
        seen_preds.add(p)

    for pred in sorted(seen_preds):
        if bare_edge_refusal(pred) is not None:
            continue
        meta = pred_meta.get(pred, {})
        if meta.get("write_verdict") == "declaration-only":
            continue
        plan = declared_write_plan(pred)
        if plan is None:
            continue
        if plan.get("state") == PLAN_AMBIGUOUS:
            # An ambiguous declaration (multiple mechanisms or meanings) cannot
            # be offered as ONE writable choice — picking the first declaration
            # row would be a declaration-order guess. Skip it rather than offer
            # a path no single declaration licenses.
            continue

        matched_forward = False
        matched_reverse = False
        for fk in from_anc:
            for tk in to_anc:
                if relation_pair_verdict(
                    pred, fk, tk, from_label=from_layer, to_label=to_layer
                ).outcome == "accept":
                    matched_forward = True
                    break
                if orient_declared_pair(
                    pred, fk, tk, from_label=from_layer, to_label=to_layer
                ).outcome == "reversed_orientation":
                    matched_reverse = True
            if matched_forward:
                break

        if not (matched_forward or matched_reverse):
            continue

        swapped = matched_reverse and not matched_forward
        sem = (plan.get("meanings") or [meta.get("semantics") or pred])[0]
        _plan_mechs = plan.get("mechanisms") or []
        mech = _plan_mechs[0] if _plan_mechs else meta.get("mechanism")
        paths = plan.get("paths") or meta.get("write_paths") or []
        if pred in ("serves", "dependsOn") and mech == "coherence":
            wpath = "operator"
            dir_val = (
                _direction_for(
                    None, pred, semantics=sem,
                    declared_direction=meta.get("effective_direction"),
                )
                or ("<-" if pred == "dependsOn" else "->")
            )
        elif pred in _STRUCTURAL_PREDICATES or "structural" in paths:
            wpath = RELATION_STRUCTURAL
            dir_val = None
        else:
            wpath = "operator" if "operator" in paths else RELATION_DIRECT
            dir_val = _direction_for(None, pred, semantics=sem, declared_direction=meta.get("effective_direction"))
        epistemic = wpath == "operator" and mech in ("IMPL", "NAND", "coherence") and pred not in (
            "measuredBy",
            "hasTarget",
            "addresses",
        )
        by_id[pred] = _candidate_entry(
            pred,
            semantics=sem,
            mechanism=mech,
            write_path=wpath,
            direction=dir_val,
            epistemic=epistemic,
            from_title=from_title,
            to_title=to_title,
            swapped_ends=swapped,
            flippable=(dir_val in ("->", "<-") and pred in ("addresses", "dependsOn", "serves", "realises")),
            from_id=canonical_from,
            to_id=canonical_to,
        )

    # 2. Check specialized auto-select domain shortcuts
    has_goal_from = "core:goal" in from_anc or "goal" in from_anc
    has_goal_to = "core:goal" in to_anc or "goal" in to_anc
    has_ind_from = "core:indicator" in from_anc or "indicator" in from_anc
    has_ind_to = "core:indicator" in to_anc or "indicator" in to_anc
    has_tgt_to = "core:target" in to_anc or "target" in to_anc

    auto_id: str | None = None
    if (has_goal_from and has_ind_to) or (has_ind_from and has_goal_to):
        auto_id = "measuredBy"
        if "measuredBy" not in by_id:
            by_id["measuredBy"] = _candidate_entry(
                "measuredBy",
                semantics="addresses",
                mechanism="IMPL",
                write_path="operator",
                direction="->",
                from_title=from_title,
                to_title=to_title,
                swapped_ends=bool(has_ind_from and has_goal_to),
                from_id=canonical_from,
                to_id=canonical_to,
                auto_selected=True,
            )
        else:
            by_id["measuredBy"]["auto_selected"] = True
    elif (has_goal_from or has_ind_from) and has_tgt_to:
        auto_id = "hasTarget"
        if "hasTarget" in by_id:
            by_id["hasTarget"]["auto_selected"] = True
    elif has_goal_from and to_layer == "Subject":
        auto_id = "ownedBy"
        if "ownedBy" in by_id:
            by_id["ownedBy"]["auto_selected"] = True

    # 3. Epistemic Point <-> Point / Claim <-> Entity & Decision options
    is_claim_pair = from_layer == "Point" and to_layer == "Point"
    if is_claim_pair:
        for pred, mech, d_val, flip in (
            ("supports", "IMPL", "->", True),
            ("mutuallySupportive", "IMPL", "<->", False),
            ("refutes", "NAND", "->", True),
            ("mutuallyExclusive", "NAND", "<->", False),
        ):
            by_id[pred] = _candidate_entry(
                pred,
                semantics=pred,
                mechanism=mech,
                write_path="operator",
                direction=d_val,
                epistemic=True,
                from_title=from_title,
                to_title=to_title,
                flippable=flip,
                from_id=canonical_from,
                to_id=canonical_to,
            )
    elif from_layer == "Point" or to_layer == "Point":
        pt_is_from = from_layer == "Point"
        other_is_dec = (
            (to_layer == "Event" and names_a_decision(to_proj.get("kind")))
            if pt_is_from
            else (from_layer == "Event" and names_a_decision(from_proj.get("kind")))
        )
        if not other_is_dec:
            for pred, mech in (("supports", "IMPL"), ("refutes", "NAND")):
                by_id[pred] = _candidate_entry(
                    pred,
                    semantics=pred,
                    mechanism=mech,
                    write_path="operator",
                    direction="->",
                    epistemic=True,
                    from_title=from_title,
                    to_title=to_title,
                    swapped_ends=not pt_is_from,
                    flippable=False,
                    from_id=canonical_from,
                    to_id=canonical_to,
                )

    from_is_dec = from_layer == "Event" and names_a_decision(from_proj.get("kind"))
    to_is_dec = to_layer == "Event" and names_a_decision(to_proj.get("kind"))
    if (to_is_dec and not from_is_dec) or (from_is_dec and not to_is_dec):
        by_id["consideredIn"] = _candidate_entry(
            "consideredIn",
            semantics="consideredIn",
            mechanism="consideredIn",
            write_path=RELATION_STRUCTURAL,
            direction=None,
            epistemic=False,
            from_title=from_title,
            to_title=to_title,
            swapped_ends=from_is_dec,
            from_id=canonical_from,
            to_id=canonical_to,
        )

    # 4. Core cascade & architecture defaults for planning/work Objects when applicable
    if (
        from_layer == "Object"
        and to_layer == "Object"
        and auto_id not in ("measuredBy", "hasTarget")
        and context_view != "claims_only"
    ):
        if has_goal_to or has_goal_from:
            by_id.setdefault(
                "addresses",
                _candidate_entry(
                    "addresses",
                    semantics="addresses",
                    mechanism="IMPL",
                    write_path="operator",
                    direction="->",
                    from_title=from_title,
                    to_title=to_title,
                    swapped_ends=bool(has_goal_from and not has_goal_to),
                    flippable=bool(has_goal_from and has_goal_to),
                    from_id=canonical_from,
                    to_id=canonical_to,
                ),
            )
        by_id.setdefault(
            "hasPart",
            _candidate_entry(
                "hasPart",
                semantics="hasPart",
                mechanism="hasPart",
                write_path=RELATION_STRUCTURAL,
                direction=None,
                from_title=from_title,
                to_title=to_title,
                flippable=True,
                from_id=canonical_from,
                to_id=canonical_to,
            ),
        )
        by_id.setdefault(
            "dependsOn",
            _candidate_entry(
                "dependsOn",
                semantics="dependsOn",
                mechanism="coherence",
                write_path="operator",
                direction="<-",
                epistemic=True,
                from_title=from_title,
                to_title=to_title,
                flippable=True,
                from_id=canonical_from,
                to_id=canonical_to,
            ),
        )

    # 5. Neutral non-epistemic `related` fallback (always offered as clean escape hatch)
    by_id.setdefault(
        "related",
        _candidate_entry(
            "related",
            semantics="related",
            mechanism=None,
            write_path=RELATION_STRUCTURAL,
            direction=None,
            epistemic=False,
            from_title=from_title,
            to_title=to_title,
            from_id=canonical_from,
            to_id=canonical_to,
        ),
    )

    # 6. Enforce graph-state suppressions:
    #    - inverse `Y serves X` suppresses `X dependsOn Y` (in either orientation)
    #    - closed 3-mechanism (`IMPL` / `NAND` / `coherence`) suppresses only
    #      conflicting mechanisms (`_mechanisms_conflict`: IMPL+coherence may coexist)
    from .sdk import _mechanisms_conflict

    filtered: list[dict[str, Any]] = []
    for cand in by_id.values():
        if cand["predicate"] == "dependsOn" and (
            (not cand["swapped_ends"] and serves_b_to_a) or (cand["swapped_ends"] and serves_a_to_b)
        ):
            continue
        cand_mech = cand.get("mechanism")
        if (
            existing_mech is not None
            and cand.get("epistemic")
            and isinstance(cand_mech, str)
            and _mechanisms_conflict(existing_mech, cand_mech)
        ):
            continue
        filtered.append(cand)

    rank_map = {p: idx for idx, p in enumerate(_PRIORITY_ORDER)}
    filtered.sort(
        key=lambda c: (
            0 if c.get("auto_selected") else 1,
            rank_map.get(c["predicate"], 50),
            c["display_label"],
        )
    )

    auto_selected = bool(auto_id and any(c["id"] == auto_id for c in filtered))
    suggested_id = auto_id if auto_selected else None
    primary = filtered[:4]
    more = filtered[4:]

    return {
        "mode": "node_pair",
        "pair_kind": "claim_pair" if is_claim_pair else "entity_pair",
        "from": {"id": canonical_from, "layer": from_layer, "kind": from_proj.get("kind"), "title": from_title},
        "to": {"id": canonical_to, "layer": to_layer, "kind": to_proj.get("kind"), "title": to_title},
        "primary": primary,
        "more": more,
        "candidates": filtered,
        "legal_ids": [c["id"] for c in filtered],
        "auto_selected": auto_selected,
        "suggested_id": suggested_id,
        "existing_mechanism": existing_mech,
    }


def _map_nli_to_legal(nli_choice: str | None, legal_ids: Sequence[str]) -> str | None:
    mapping = {
        "entailment": ("supports", "mutuallySupportive"),
        "contradiction": ("refutes", "mutuallyExclusive"),
        "neutral": ("related",),
    }
    for cand in mapping.get(nli_choice or "", ()):
        if cand in legal_ids:
            return cand
    return None


def _fixed_degraded_reason(raw: Any, default: str = "seam_degraded") -> str:
    """Map raw seam/fallback degradation strings onto fixed, non-sensitive tokens."""
    text = str(raw or "").strip()
    if text.startswith(s2_decision_seam.RULE_SCHEMA_REJECT):
        return s2_decision_seam.RULE_SCHEMA_REJECT
    if text.startswith(s2_decision_seam.RULE_UNAVAILABLE):
        return s2_decision_seam.RULE_UNAVAILABLE
    if text.startswith(s2_decision_seam.RULE_ATTRIBUTION):
        return s2_decision_seam.RULE_ATTRIBUTION
    if text in ("out_of_set", "seam_error", "escalate_error", "unmapped_or_unavailable", "timeout", "suggestion_unavailable"):
        return text
    return default


def suggest_relation(
    candidates: Mapping[str, Any],
    from_summary: Mapping[str, Any],
    to_summary: Mapping[str, Any],
    *,
    timeout_s: float = 1.5,
    transport: Callable[[dict], Any] | None = None,
    escalate: Callable[..., str | None] | None = None,
) -> dict[str, Any]:
    """Non-blocking Jev/LLM relation suggestion strictly constrained to ``legal_ids``."""
    legal_ids = list(candidates.get("legal_ids") or ())
    if candidates.get("auto_selected"):
        return {
            "suggested_id": candidates.get("suggested_id"),
            "skipped": True,
            "skip_reason": "auto_selected",
            "degraded_reason": None,
        }
    if len(legal_ids) <= 1:
        return {
            "suggested_id": legal_ids[0] if legal_ids else None,
            "skipped": True,
            "skip_reason": "single_candidate",
            "degraded_reason": None,
        }

    from_title = str(from_summary.get("content") or from_summary.get("title") or "")
    to_title = str(to_summary.get("content") or to_summary.get("title") or "")
    pair_kind = candidates.get("pair_kind")
    degraded_reason: str | None = None

    if pair_kind == "claim_pair":
        try:
            decider = s2_decision_seam.dispatch_decider(transport=transport, timeout=timeout_s)
            pair_text = f"Statement A: {from_title}\nStatement B: {to_title}"
            assignments, seam_stats = decider([("nli0", pair_text, llm_choice.NLI_OFFERED)])
            mapped = _map_nli_to_legal(assignments.get("nli0"), legal_ids)
            if mapped is not None:
                return {
                    "suggested_id": mapped,
                    "skipped": False,
                    "degraded_reason": None,
                    "stats": seam_stats,
                }
            degraded = seam_stats.get("degraded") or {}
            first_degraded = next(iter(degraded.values()), None)
            degraded_reason = (
                _fixed_degraded_reason(first_degraded, default="seam_degraded")
                if first_degraded is not None
                else "unmapped_or_unavailable"
            )
        except Exception:
            logger.debug("suggest_relation seam call failed", exc_info=True)
            degraded_reason = "seam_error"
        fallback_prefix = "nli:pair"
    else:
        criteria = {
            c["id"]: f"{c['display_label']}: {c.get('preview') or c['display_label']}"
            for c in (candidates.get("candidates") or ())
            if c.get("id") in legal_ids
        }
        chosen, stats = s2_decision_seam.relation_choose(
            from_title, to_title, criteria, timeout_s=timeout_s, transport=transport
        )
        if chosen in legal_ids:
            return {
                "suggested_id": chosen,
                "skipped": False,
                "degraded_reason": None,
                "stats": stats,
            }
        degraded_reason = _fixed_degraded_reason(stats.get("degraded_reason"), default="out_of_set")
        fallback_prefix = "declared:pair"

    # Secondary fallback via escalate (explicit injection or llm_choice.as_escalate)
    escalate_fn = escalate
    if escalate_fn is None and hasattr(llm_choice, "is_available") and llm_choice.is_available():
        escalate_fn = llm_choice.as_escalate(confirm_on_write=False)

    if escalate_fn is not None:
        try:
            picked = escalate_fn(
                item_id=fallback_prefix,
                text=f"From: {from_title} -> To: {to_title}",
                offered=legal_ids,
            )
            if isinstance(picked, str) and picked in legal_ids:
                return {
                    "suggested_id": picked,
                    "skipped": False,
                    "degraded_reason": None,
                }
        except Exception:
            logger.debug("suggest_relation escalate call failed", exc_info=True)
            degraded_reason = "escalate_error"

    return {
        "suggested_id": None,
        "skipped": False,
        "degraded_reason": degraded_reason,
    }


__all__ = ["legal_relation_candidates", "suggest_relation"]
