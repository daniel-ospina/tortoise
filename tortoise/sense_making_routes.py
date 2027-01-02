"""Hosted Sense-Making FastAPI router (#15703).

Lives outside ``tortoise/hosted_api.py``'s cite-census range and encapsulates
dual-auth (Session JWT + API key), role/scope/graph locking, off-loop
FalkorDB execution, and future ``#15824`` visibility injection so future
self-host serving (#15905) can reuse the router cleanly.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import (
    decide_wiring,
    decision_lifecycle,
    decision_readings,
    derived_invalidation,
    goal_judgement,
    live,
)
from .commit_schema import validate_validity_window
from .demand import demand_tile_inventory
from .exceptions import CalibrationError, UnaddressableClaimError
from .pack_registry import bare_edge_refusal
from .read_stages import (
    STAGE_RESPONSE,
    STAGE_SENSE_ACCESS,
    STAGE_SENSE_QUERY,
    STAGE_SENSE_SDK_ATTACH,
)
from .read_stages import mark as _mark_read_stage
from .read_stages import note_exception as _note_read_exception
from .reconciliation_feedback import VerdictContext, claim_undo
from .relation_candidates import legal_relation_candidates, suggest_relation
from .relation_guards import canonical_predicate, declared_write_plan
from .relation_write import (
    _canonical_label_for_direction,
    _declared_direction_for,
    _direction_for,
    _label_direction,
)
from .sense_making import (
    _INDEXED_ENTITY_LAYER_LABELS,
    PromotionAuthorityPolicy,
    ReadVisibilityPolicy,
    SenseMakingNotFoundError,
    WriteAuthorityPolicy,
    _admit_node,
    _effective_temporal_bounds_raw,
    _entity_id_of,
    _ro_resolve_entity,
    _ro_resolve_entity_matches,
    _safe_registry,
    _valid_temporal_bound,
    build_workspace_url,
    business_model_blueprint,
    business_spine_projection,
    decision_argument_graph,
    entity_history_and_sources,
    entity_neighborhood_projection,
    focus_bar_options,
    goal_cascade_projection,
    goal_work_items_projection,
    list_sense_making_decisions,
    list_sense_making_goals,
    model_kind_instances,
    people_goals_projection,
    resolve_item_capabilities,
    search_entities,
    work_cascade_projection,
)
from .sense_making_health import projection_status as _projection_status
from .sense_making_health import unavailable_status as _projection_unavailable
from .validity import (
    FROM_PRECISION_PROP,
    TO_PRECISION_PROP,
    validate_validity_precision,
)
from .weights import ANNOTATION_TERM_NEUTRAL, MITIGATION_MODULATOR_LADDER, mitigation_multiplier

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/v1", tags=["sense-making"])

_DATA_WRITE_ROLES = frozenset({"owner", "admin", "member"})
_PATCH_ALLOWED_FIELDS = frozenset(
    {
        "name",
        "description",
        "content",
        "goalState",
        "comparator",
        "threshold",
        "dwell",
        "sourceType",
        "feedSlug",
        "validFrom",
        "validTo",
    }
)
_MANIFEST_PATH = Path(__file__).resolve().parent.parent / "config" / "connector_manifest.yaml"


def _ha():
    import tortoise.hosted_api as ha

    return ha


def _membership_role_for(memberships: list[dict] | None, org_id: str) -> str | None:
    """Extract active org role from user memberships without extra DB queries."""
    for m in memberships or ():
        if isinstance(m, Mapping) and m.get("org_id") == org_id:
            role = m.get("role")
            return str(role) if isinstance(role, str) and role else None
    return None


def _resolve_read_visibility(_org: Mapping[str, Any]) -> ReadVisibilityPolicy | None:
    """Single #15824 plug-in point returning ``None`` when read restrictions are absent."""
    return None


def _resolve_promotion_authority(_org: Mapping[str, Any]) -> PromotionAuthorityPolicy | None:
    """Single #16672 plug-in point returning ``None`` in self-hosted mode.

    Private hosted deployments inject scoped ``security_bindings`` here so
    ``can_promote(entity_id)`` is enforced per logical scope without any ACL
    edges inside the knowledge graph (#2082).
    """
    return None


def _resolve_write_authority(_org: Mapping[str, Any]) -> WriteAuthorityPolicy | None:
    """Single #16672/#16682 plug-in point returning ``None`` in OSS mode.

    OSS deployments stay auth-free: ``resolve_item_capabilities`` then defaults
    ``can_writeback`` to ``False`` (fail closed). Private hosted deployments
    inject scoped ``security_bindings`` here.
    """
    return None


async def _session_org_dep(request: Request) -> dict:
    """Late-bound wrapper around hosted_api.get_current_org_session_ungated so app dependency_overrides work cleanly."""
    ha = _ha()
    dep = app_override_or_default(request, ha.get_current_org_session_ungated)
    res = dep(request) if callable(dep) and getattr(dep, "__code__", None) and dep.__code__.co_argcount >= 1 else dep()
    if asyncio.iscoroutine(res):
        return await res
    return res


def app_override_or_default(request: Request, target: Callable[..., Any]) -> Callable[..., Any]:
    app = getattr(request, "app", None)
    overrides = getattr(app, "dependency_overrides", None) if app is not None else None
    if isinstance(overrides, dict) and target in overrides:
        return overrides[target]
    return target


async def _authorize_workspace_access(
    org: dict,
    action: Literal["read", "write", "delete"],
    surface: str,
    *,
    graph_id: str | None = None,
    stage: str | None = None,
) -> tuple[dict, dict[str, bool], ReadVisibilityPolicy | None]:
    """Unified hosted auth, scope, role, graph lock, and visibility resolver."""
    ha = _ha()
    required_scope = (
        "graphs:delete_content" if action == "delete"
        else "graphs:write" if action == "write" else "graphs:read")
    try:
        ha._require_scope(org, required_scope, surface,
                          skip_policy_target=True)
        if stage is not None:
            # After _require_scope's dispatch note so pre_handler_parts stays
            # intact, and before the rest of the access work so a slow graph
            # lookup/visibility check is attributed to sense_access (#17072).
            _mark_read_stage(stage)

        role = org.get("membership_role")
        role_allows_write = role is None or role in _DATA_WRITE_ROLES
        scopes = list(org.get("scopes") or ())
        scope_allows_write = (
            bool(org.get("legacy_full_access"))
            or (org.get("key_id") is None and bool(org.get("org_id")))
            or "graphs:write" in scopes
        )
        if action == "delete":
            scope_allows_action = (
                bool(org.get("legacy_full_access"))
                or (org.get("key_id") is None and bool(org.get("org_id")))
                or bool(org.get("agent_scoped")
                        and "delete" in set(org.get("agent_capabilities") or ()))
                or "graphs:delete_content" in scopes
                or "graphs:write" in scopes
            )
        else:
            scope_allows_action = scope_allows_write
        can_write = bool(
            role_allows_write and (scope_allows_action if action != "read"
                                   else scope_allows_write))

        if action in ("write", "delete") and not role_allows_write:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "INSUFFICIENT_ROLE",
                    "message": "Read-only organization role cannot perform workspace writes.",
                    "role": role,
                },
            )
        if action in ("write", "delete") and not scope_allows_action:
            raise HTTPException(
                status_code=403,
                detail={"error_code": "INSUFFICIENT_SCOPE",
                        "message": f"'{surface}' requires {required_scope}"},
            )

        req_gid = graph_id.strip() if isinstance(graph_id, str) and graph_id.strip() else None
        bound_gid = org.get("graph_id")
        # #17317: the target graph a graph-addressed sense-making route resolves
        # must be permitted by the credential's effective policy (and the
        # policy is carried onto scoped_org so _data_sdk cannot re-normalize and
        # widen an unbound selected grant).
        from tortoise.key_permissions import (
            can_delete_graph,
            can_read_graph,
            can_write_graph,
        )
        policy = ha._effective_policy_for_org(org)
        if action == "delete":
            mode_val = (policy.delete_mode
                        if getattr(policy, "delete_mode", None) is not None
                        else policy.write_mode)
        else:
            mode_attr = "write_mode" if action == "write" else "read_mode"
            mode_val = getattr(policy, mode_attr, "none")
        target_real_id = None
        if bound_gid:
            if req_gid is not None and req_gid != bound_gid:
                # Writes stay bound to the primary graph. A read may switch to
                # another graph only when the effective asymmetric read grant
                # explicitly includes it ("Writes to A, Also reads B").
                _locked = HTTPException(
                    status_code=403,
                    detail={
                        "error_code": "GRAPH_SCOPE_LOCKED",
                        "message": f"Credential is bound to graph {bound_gid!r} and cannot access {req_gid!r}.",
                    },
                )
                if action != "read":
                    raise _locked
                _rmode = getattr(policy, "read_mode", "none")
                _granted_ids = getattr(policy, "read_graph_ids", frozenset())
                if not (_rmode == "all"
                        or req_gid == "default"
                        or (isinstance(req_gid, str) and req_gid in _granted_ids)):
                    raise _locked
                if req_gid == "default":
                    try:
                        _ns, real_id = await ha._resolve_graph_data_target(
                            org["org_id"], "default")
                    except Exception:
                        _ns, real_id = None, None
                else:
                    _ns = await ha._resolve_graph_data_namespace(
                        org["org_id"], req_gid)
                    _ns2 = None
                    try:
                        _ns2, real_id = await ha._resolve_graph_data_target(
                            org["org_id"], req_gid)
                    except Exception:
                        real_id = None
                    if not _ns:
                        _ns = _ns2
                if not _ns:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Graph {req_gid!r} not found")
                target_real_id = real_id
                if target_real_id is None and req_gid == "default":
                    # Degraded default row (no stable_id) resolves no real id;
                    # fall back to the stamped default id, or the bound id only
                    # when the namespace is the bound one.
                    target_real_id = org.get("default_graph_id")
                    if (target_real_id is None and _ns
                            and _ns == org.get("graph_namespace")):
                        target_real_id = bound_gid
                target_real_id = target_real_id or req_gid
                if not (getattr(policy, "read_mode", "none") == "all"
                        or can_read_graph(policy, target_real_id)):
                    raise _locked
                scoped_org = {**org, "graph_id": target_real_id,
                              "graph_namespace": _ns}
            else:
                scoped_org = dict(org)
                target_real_id = bound_gid
        else:
            if req_gid in (None, "default"):
                scoped_org = dict(org)
                if mode_val != "all":
                    known = org.get("graph_id") or org.get("default_graph_id")
                    if isinstance(known, str) and known and known != "default":
                        target_real_id = known
                    else:
                        # Resolve off-loop; never call the sync registry seam
                        # from this async route helper (#17013).
                        try:
                            _ns, target_real_id = await ha._resolve_graph_data_target(
                                org["org_id"], "default")
                        except Exception:
                            target_real_id = None
            else:
                resolved_ns = await ha._resolve_graph_data_namespace(
                    org["org_id"], req_gid)
                if not resolved_ns:
                    raise HTTPException(status_code=404, detail=f"Graph {req_gid!r} not found")
                if mode_val != "all":
                    try:
                        _ns2, real_id = await ha._resolve_graph_data_target(
                            org["org_id"], req_gid)
                    except Exception:
                        real_id = None
                    if real_id:
                        target_real_id = real_id
                    elif req_gid != "default":
                        target_real_id = req_gid
                scoped_org = {**org, "graph_id": target_real_id or req_gid,
                              "graph_namespace": resolved_ns}
        if action == "delete":
            _checker = can_delete_graph
        elif action == "write":
            _checker = can_write_graph
        else:
            _checker = can_read_graph
        if target_real_id is not None:
            if not _checker(policy, target_real_id):
                raise HTTPException(
                    status_code=403,
                    detail={"error_code": "GRAPH_SCOPE_DENIED",
                            "message": ("This credential's graph policy does "
                                        "not grant access to the targeted "
                                        "graph.")},
                )
        elif mode_val != "all":
            raise HTTPException(
                status_code=403,
                detail={"error_code": "GRAPH_SCOPE_DENIED",
                        "message": ("This credential's graph policy has no "
                                    "resolvable target for this graph.")},
            )
        scoped_org["_effective_policy"] = policy
        ha._bind_agent_spaces(
            scoped_org,
            scoped_org.get("graph_id") or target_real_id
            or ha._policy_data_target_id(scoped_org),
            action,
        )

        visibility = _resolve_read_visibility(scoped_org)
        return (
            scoped_org,
            {
                "can_write": can_write,
                "can_promote": can_write,
                "can_writeback": False,
            },
            visibility,
        )
    except BaseException as exc:
        _note_read_exception(exc)
        raise


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, SenseMakingNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, CalibrationError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (UnaddressableClaimError, ValueError)):
        return HTTPException(status_code=422, detail=str(exc))
    logger.exception("Unhandled error in sense_making_routes")
    return HTTPException(status_code=500, detail="Sense-making operation failed")


def _visibility_admitter(visibility: ReadVisibilityPolicy | None) -> Callable[[object], bool] | None:
    if visibility is None:
        return None
    return lambda eid: _admit_node(visibility, eid)


def _link_with_visibility(sdk: Any, visibility: ReadVisibilityPolicy | None, *args: Any, **kwargs: Any) -> Any:
    if visibility is None:
        return sdk.link_entities(*args, **kwargs)
    with decision_readings.visibility_scope(visibility):
        return sdk.link_entities(*args, **kwargs)


def _unique_object_name(g: Any, base_name: str) -> str:
    from .entity_identity import _live_holders_same_entity

    name = base_name
    suffix = 2
    while _live_holders_same_entity(g, "Object", name)[0]:
        name = f"{base_name} ({suffix})"
        suffix += 1
    return name


def _resolve_admitted_entity(
    g: Any,
    visibility: ReadVisibilityPolicy | None,
    entity_id: str,
    *,
    label: str = "Entity",
) -> tuple[str, tuple[list[str], dict[str, Any]]]:
    """Resolve canonical id and fail closed through the visibility seam.

    Write routes must admit the CANONICAL id (never a path alias) through
    ``_admit_node`` so ``allowed_ids`` restrictions apply exactly as on reads.
    """
    resolved = _ro_resolve_entity(g, entity_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"{label} not found: {entity_id!r}")
    canonical = _entity_id_of(resolved[1]) or entity_id
    if not _admit_node(visibility, canonical):
        raise SenseMakingNotFoundError(f"{label} not found: {entity_id!r}")
    return canonical, resolved


def _resolve_admitted_entity_with_gid(
    g: Any,
    visibility: ReadVisibilityPolicy | None,
    entity_id: str,
    *,
    label: str = "Entity",
) -> tuple[str, list[str], dict[str, Any], int | None]:
    """Resolve one unique canonical id + internal gid BEFORE admission/mutation.

    Checks canonical ``id`` across all epistemic/source layers first and falls
    back to aliases (``eventId`` / ``url``) only when zero canonical ``id``
    matches exist. Refuses ambiguous (>1 distinct node) matches with HTTP 409
    so a caller passing a shared alias can never unlink an arbitrary node.
    """
    cand_lbls = ("Object", "Point", "Subject", "Event", "Source")
    alias_props = (
        ("Event", "eventId"),
        ("Subject", "url"),
        ("Source", "url"),
    )
    meta_filter = (
        "coalesce(n.is_operator, false) = false AND n.op_type IS NULL "
        "AND NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Tag AND NOT n:GraphEvent"
    )

    # Tier 1: canonical `id` across all candidate labels.
    id_hits: dict[int, tuple[list[str], dict[str, Any]]] = {}
    for lbl in cand_lbls:
        rows = g.ro_query(
            f"MATCH (n:{lbl} {{id:$val}}) WHERE {meta_filter} "
            "RETURN ID(n), labels(n), n.id, n.eventId, n.url LIMIT 2",
            params={"val": entity_id},
        ).result_set
        for row in rows or ():
            if not row or row[0] is None:
                continue
            gid_val = int(row[0])
            id_hits.setdefault(
                gid_val,
                (list(row[1] or [lbl]), {"id": row[2], "eventId": row[3], "url": row[4]}),
            )
    if len(id_hits) > 1:
        raise HTTPException(
            status_code=409,
            detail=f"Ambiguous {label.lower()} identifier: {entity_id!r}",
        )
    if len(id_hits) == 1:
        gid, (lbls, props) = next(iter(id_hits.items()))
    else:
        # Tier 2: aliases only when zero canonical `id` matches exist.
        alias_hits: dict[int, tuple[list[str], dict[str, Any]]] = {}
        for lbl, prop in alias_props:
            rows = g.ro_query(
                f"MATCH (n:{lbl} {{{prop}:$val}}) WHERE {meta_filter} "
                "RETURN ID(n), labels(n), n.id, n.eventId, n.url LIMIT 2",
                params={"val": entity_id},
            ).result_set
            for row in rows or ():
                if not row or row[0] is None:
                    continue
                gid_val = int(row[0])
                alias_hits.setdefault(
                    gid_val,
                    (list(row[1] or [lbl]), {"id": row[2], "eventId": row[3], "url": row[4]}),
                )
        if len(alias_hits) > 1:
            raise HTTPException(
                status_code=409,
                detail=f"Ambiguous {label.lower()} alias: {entity_id!r}",
            )
        if len(alias_hits) != 1:
            raise SenseMakingNotFoundError(f"{label} not found: {entity_id!r}")
        gid, (lbls, props) = next(iter(alias_hits.items()))

    canonical = _entity_id_of(props) or entity_id
    if not _admit_node(visibility, canonical):
        raise SenseMakingNotFoundError(f"{label} not found: {entity_id!r}")
    return canonical, lbls, props, gid


def _prepare_draft_entity(spec: Mapping[str, Any], role_name: str) -> tuple[str, str, dict[str, Any]]:
    """Validate a draft-entity spec into ``(layer, title, create_kwargs)``."""
    dlayer = str(spec.get("layer") or "Object").lower()
    dkind = str(spec.get("kind") or "")
    dtitle = str(spec.get("title") or spec.get("name") or spec.get("url") or "")
    if not dtitle:
        raise ValueError(f"{role_name} title is required")
    kw: dict[str, Any] = {"status": "draft"}
    if dlayer == "point":
        kw["pointKind"] = dkind or "statement"
    elif dlayer == "subject":
        kw["subjectKind"] = dkind or "team"
    elif dlayer == "event":
        kw["eventKind"] = dkind or "decision"
    elif dlayer in ("document", "source"):
        # A document IS a :Source (ONTOLOGY D10); create_entity's arm is `document`.
        kw["documentKind"] = dkind or "document"
        if spec.get("url"):
            kw["url"] = str(spec["url"])
        dlayer = "document"
    elif dlayer == "diary":
        authored_by = spec.get("authoredBy") or spec.get("authored_by")
        if not authored_by:
            raise ValueError(f"{role_name} diary requires authoredBy")
        kw["authoredBy"] = str(authored_by)
    elif dlayer == "object":
        kw["objectKind"] = dkind or "core:WorkItem"
    else:
        raise ValueError(f"{role_name} unsupported layer: {dlayer!r}")
    return dlayer, dtitle, kw


def _create_draft_entity(
    sdk: Any,
    prepared: tuple[str, str, dict[str, Any]],
    *,
    visibility: ReadVisibilityPolicy | None = None,
) -> tuple[str, bool]:
    dlayer, dtitle, kw = prepared
    if dlayer == "document":
        url = str(kw.get("url") or dtitle)
        resolved_url = sdk._resolve_source_url(url)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s:Source) WHERE s.url = $u RETURN s.id, s.url LIMIT 1",
            params={"u": resolved_url},
        ).result_set
        if rows:
            row = rows[0] if rows[0] else ()
            existing_id = str(
                (row[0] if len(row) > 0 and row[0] else None)
                or (row[1] if len(row) > 1 and row[1] else None)
                or ""
            )
            if not existing_id or not _admit_node(visibility, existing_id):
                raise HTTPException(
                    status_code=409,
                    detail=f"Draft entity {dtitle!r} could not be created; choose another name.",
                )
            return existing_id, False
        extra = {k: v for k, v in kw.items() if k not in ("url", "status")}
        result = sdk.register_source(
            url,
            "document",
            title=dtitle,
            status="draft",
            **extra,
        )
        node = result.get("node") if isinstance(result, Mapping) else None
        node_id = str(
            (result.get("id") if isinstance(result, Mapping) else "")
            or (node or {}).get("id")
            or ""
        )
        if not node_id:
            raise ValueError("Draft Source creation returned no id")
        return node_id, True
    if dlayer in ("object", "subject"):
        label = "Object" if dlayer == "object" else "Subject"
        # READ-ONLY existence probe with the SAME matching `resolve_or_mint` uses
        # (raw name, folded name AND `canonical_name`): `_entity_identity_decision_for`
        # mints and adopts (a `SET` outside the create lock), so a preflight that
        # wrote could stamp an id and then refuse with 409 after `create_entity`
        # merged its props onto the same node; a raw-name-only probe misses the
        # folded/alias holder and lets that same partial write happen.
        from .entity_identity import _live_holders_same_entity

        holders, _name_props = _live_holders_same_entity(sdk._get_proj().g, label, dtitle)
        if holders:
            existing = next((str(h) for h in holders if h), None)
            detail = (
                f"Draft entity {dtitle!r} already exists as {existing!r}."
                if existing and _admit_node(visibility, existing)
                else f"Draft entity {dtitle!r} could not be created; choose another name."
            )
            raise HTTPException(status_code=409, detail=detail)
    if dlayer in ("point", "diary"):
        kw = {**kw, "dedup": False}
    result = sdk.create_entity(dlayer, dtitle, **kw)
    node = result.get("node") or {}
    node_id = str(node.get("id") or "")
    if not node_id:
        raise ValueError("Draft entity creation returned no id")
    identity = result.get("identity") or {}
    outcome = identity.get("outcome")
    return node_id, (True if outcome is None else outcome == "minted")


def _judgement_nodes_written(result: Any) -> int:
    if not isinstance(result, Mapping) or not result.get("written"):
        return 0
    return 2 if result.get("operator_id") else 1


def _active_mitigation_id(sdk: Any, operator_id: str) -> str | None:
    try:
        rows = sdk._probe_existing_mitigation(sdk._get_proj(), operator_id)
    except Exception:
        return None
    if not rows:
        return None
    first = rows[0]
    mid = first[0] if isinstance(first, (list, tuple)) and first else None
    return mid if isinstance(mid, str) and mid else None


def _existing_mitigation_terms(
    sdk: Any, operator_id: str, *, visibility: ReadVisibilityPolicy | None = None
) -> dict[str, Any]:
    mid = _active_mitigation_id(sdk, operator_id)
    if not mid:
        return {}
    if not _admit_node(visibility, mid):
        raise SenseMakingNotFoundError("Mitigation not accessible")
    point: Any = None
    try:
        point = sdk._get_point(mid)
    except Exception:
        point = None
    if not point or not isinstance(point, Mapping) or not point.get("id"):
        try:
            rec = sdk._lookup_nodes_in_record([mid], labels=("Point",)).get(mid)
        except Exception:
            rec = None
        if rec is not None:
            point = rec[1]
    if not isinstance(point, Mapping):
        return {}
    if point.get("mitigation_charge") and point.get("mitigation_magnitude"):
        return {
            "charge": point["mitigation_charge"],
            "magnitude": point["mitigation_magnitude"],
        }
    if point.get("mitigation_strength") is not None:
        return {"strength": point["mitigation_strength"]}
    return {}


def _filter_nudges_result(result: Any, visibility: ReadVisibilityPolicy | None) -> Any:
    if visibility is None or not isinstance(result, Mapping):
        return result
    out = dict(result)
    nudges = out.get("nudges")
    if isinstance(nudges, list):
        filtered = []
        for nudge in nudges:
            if not isinstance(nudge, Mapping):
                filtered.append(nudge)
                continue
            cand = nudge.get("candidate")
            denied = False
            if isinstance(cand, str) and cand and not _admit_node(visibility, cand):
                denied = True
            cand_map = cand if isinstance(cand, Mapping) else nudge
            if not denied:
                for key in ("id", "point_id", "operator_id"):
                    val = cand_map.get(key) or nudge.get(key)
                    if isinstance(val, str) and val and not _admit_node(visibility, val):
                        denied = True
                        break
            if not denied:
                filtered.append(nudge)
        out["nudges"] = filtered
    cr = out.get("close_readings")
    if isinstance(cr, Mapping):
        cr_out = dict(cr)
        for key in ("written", "skipped", "unlinked", "provenance_unlinked"):
            vals = cr_out.get(key)
            if isinstance(vals, list):
                kept_vals = []
                for v in vals:
                    if isinstance(v, str):
                        if not _admit_node(visibility, v):
                            continue
                    elif isinstance(v, Mapping):
                        oid = v.get("option_id")
                        if isinstance(oid, str) and oid and not _admit_node(visibility, oid):
                            continue
                    kept_vals.append(v)
                cr_out[key] = kept_vals
        out["close_readings"] = cr_out
    return out


def _close_written_count(cr: Any) -> int:
    if not isinstance(cr, Mapping):
        return 0
    written = cr.get("written")
    if isinstance(written, (list, tuple, dict, set)):
        return len(written)
    try:
        return int(written or 0)
    except (TypeError, ValueError):
        return 0


def _strip_denied_ids(value: Any, visibility: ReadVisibilityPolicy | None) -> Any:
    if visibility is None:
        return value
    id_keys = {
        "id",
        "point_id",
        "operator_id",
        "reading_id",
        "readingId",
        "goalId",
        "indicatorId",
        "targetId",
        "judgementId",
        "superseded_id",
        "mitigation_id",
        "goal_id",
        "indicator_id",
        "target_id",
    }
    list_id_keys = {
        "extraOperators",
        "operator_nodes_promoted",
        "skipped",
        "unlinked",
        "provenance_unlinked",
    }
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(v, str) and k in id_keys and v and not _admit_node(visibility, v):
                continue
            if k in list_id_keys and isinstance(v, list):
                out[k] = [
                    item
                    for item in v
                    if not isinstance(item, str) or not item or _admit_node(visibility, item)
                ]
                continue
            if k in ("supersede_skipped", "temporal_nand_refused") and isinstance(v, list):
                kept = []
                for item in v:
                    if isinstance(item, Mapping):
                        denied = any(
                            isinstance(item.get(ik), str)
                            and item.get(ik)
                            and not _admit_node(visibility, item.get(ik))
                            for ik in ("target", "candidate")
                        )
                        if denied:
                            continue
                    kept.append(_strip_denied_ids(item, visibility))
                out[k] = kept
                continue
            out[k] = _strip_denied_ids(v, visibility)
        return out
    if isinstance(value, list):
        return [_strip_denied_ids(v, visibility) for v in value]
    return value


def _visible_judgement_exists(sdk: Any, indicator_id: str, target: Any, visibility: ReadVisibilityPolicy | None) -> bool:
    boundary = goal_judgement.definition_boundary(sdk, indicator_id)
    if boundary is goal_judgement.BOUNDARY_UNREADABLE:
        return False
    raw = goal_judgement.latest_readings(
        sdk, indicator_id, limit=max(100, target.dwell), since=boundary,
        admit_node=_visibility_admitter(visibility),
    )
    return any(r.reading_id and _admit_node(visibility, r.reading_id) for r in raw)


def _prepare_visible_judgement(
    sdk: Any,
    *,
    goal_id: str,
    indicator_id: str,
    target: Any,
    visibility: ReadVisibilityPolicy | None,
) -> Any:
    """Compute the judgement without writing; the caller owns the write."""
    if visibility is None:
        return goal_judgement.judge(
            sdk, indicator_id=indicator_id, target=target, goal_id=goal_id
        )
    boundary = goal_judgement.definition_boundary(sdk, indicator_id)
    previous = goal_judgement.latest_judgement(
        sdk, goal_id=goal_id, indicator_id=indicator_id, target_id=target.target_id
    )
    prev_id = (previous or {}).get("id")
    if prev_id and not _admit_node(visibility, prev_id):
        previous = None
    prev_state = (previous or {}).get("judgementState") or "unknown"
    if prev_state not in goal_judgement.JUDGEMENT_STATES:
        prev_state = "unknown"
    if boundary is goal_judgement.BOUNDARY_UNREADABLE:
        return goal_judgement.Judgement(
            state="unknown",
            reason="boundary-unreadable",
            target=target,
            previous_state=prev_state,
        )
    raw = goal_judgement.latest_readings(
        sdk, indicator_id, limit=max(100, target.dwell), since=boundary,
        admit_node=_visibility_admitter(visibility),
    )
    visible = [r for r in raw if r.reading_id and _admit_node(visibility, r.reading_id)]
    if not visible:
        return None
    return goal_judgement._evaluate_readings_against_previous(
        visible, target, previous=previous
    )


def _record_visible_judgement(
    sdk: Any,
    *,
    goal_id: str,
    indicator_id: str,
    target: Any,
    judgement: Any,
    visibility: ReadVisibilityPolicy | None,
) -> dict[str, Any] | None:
    if judgement is None:
        return None
    result = goal_judgement.record_judgement(
        sdk,
        goal_id=goal_id,
        judgement=judgement,
        target=target,
        indicator_id=indicator_id,
        admit_node=_visibility_admitter(visibility),
    )
    result["judged"] = {
        "state": judgement.state,
        "reason": judgement.reason,
        "comparison": judgement.comparison,
        "dwellSatisfied": judgement.dwell_satisfied,
        "value": judgement.reading.value if judgement.reading else None,
        "readingId": judgement.reading.reading_id if judgement.reading else None,
    }
    return result


def _judge_and_record_visible(
    sdk: Any,
    *,
    goal_id: str,
    indicator_id: str,
    target: Any,
    visibility: ReadVisibilityPolicy | None,
) -> dict[str, Any] | None:
    judgement = _prepare_visible_judgement(
        sdk, goal_id=goal_id, indicator_id=indicator_id,
        target=target, visibility=visibility,
    )
    if judgement is None:
        return None
    return _record_visible_judgement(
        sdk, goal_id=goal_id, indicator_id=indicator_id,
        target=target, judgement=judgement, visibility=visibility,
    )


def _assert_decision_event_target(g: Any, visibility: ReadVisibilityPolicy | None, decision_id: str) -> None:
    """Refuse a selection/menu edge that points anywhere but a live decision.

    `POST /decisions/{id}/select` enforces this on its own door; the generic
    `/relations/link` door writes the same `selectedIn`/`consideredIn` edge, so
    it carries the same guard or the lifecycle refusal is bypassable there.
    """
    _, dec_res = _resolve_admitted_entity(g, visibility, decision_id, label="Decision")
    lbls, props = dec_res
    if "Event" not in lbls or not decision_lifecycle.names_a_decision(props.get("eventKind")):
        raise ValueError(f"Entity {decision_id!r} is not a decision event")
    if props.get("eventKind") != "decision":
        raise ValueError(
            f"Decision {decision_id!r} has eventKind {props.get('eventKind')!r}; "
            "selection requires the literal kind 'decision'"
        )
    if live.is_terminal_status(
        props.get("status"),
        bool(props.get("outdated")),
        is_closed=props.get("isClosed"),
        stage_slot=props.get("pipelineSlot"),
    ):
        raise ValueError(
            f"Decision {decision_id!r} is ended (status={props.get('status')!r}) — "
            "it was called off or replaced"
        )


def _create_object_or_conflict(
    sdk: Any,
    name: str,
    *,
    conflict_label: str,
    visibility: ReadVisibilityPolicy | None = None,
    **kw: Any,
) -> str:
    # READ-ONLY existence probe with the SAME matching `resolve_or_mint` uses
    # (raw name, folded name AND `canonical_name`): `_entity_identity_decision_for`
    # mints and adopts (a `SET` outside the create lock), so a preflight that
    # writes can refuse 409 AFTER `create_entity` merged its props.
    from .entity_identity import _live_holders_same_entity

    holders, _name_props = _live_holders_same_entity(sdk._get_proj().g, "Object", name)
    if holders:
        existing = next((str(h) for h in holders if h), None)
        if existing and _admit_node(visibility, existing):
            detail = (
                f"{conflict_label} {name!r} already exists as {existing!r}; "
                "pass its id instead of creating a new one."
            )
        else:
            detail = f"{conflict_label} {name!r} could not be created; choose another name."
        raise HTTPException(status_code=409, detail=detail)
    result = sdk.create_entity("object", name, **kw)
    node_id = str((result.get("node") or {}).get("id") or "")
    if not node_id:
        raise ValueError("Object creation returned no id")
    identity = result.get("identity") or {}
    outcome = identity.get("outcome")
    if outcome is not None and outcome != "minted":
        detail = (
            f"{conflict_label} {name!r} resolved to an existing entity {node_id!r}."
            if _admit_node(visibility, node_id)
            else f"{conflict_label} {name!r} could not be created; choose another name."
        )
        raise HTTPException(status_code=409, detail=detail)
    return node_id


async def _data_sdk_for_route(scoped_org: dict, *, op: str):
    ha = _ha()
    try:
        return await ha._data_sdk_offloaded(scoped_org, attach_projection=True)
    except HTTPException:
        raise
    except ha._ProjectionOpenError as exc:
        logger.exception("projection open failed for %s", op)
        _note_read_exception(exc)
        raise ha._graph_unavailable(exc) from exc


def _visibility_scope_for_switch(scoped_org: dict):
    """Authorize a per-request graph switch for Spaces visibility (#16596).

    The pre-auth request frame is bound to the credential's default graph; a
    sense-making ``?graph_id=`` custom target is a switch that must resolve the
    new graph's visible set against the outer ceiling, not monotonic-Intersect
    it with the old graph's disjoint IDs. When the target matches the bound
    graph (or no frame is active) this is a no-op.
    """
    from contextlib import nullcontext

    from tortoise import ep_visibility as _epv
    from tortoise.hosted_api import _http_ep_visibility_context
    try:
        frame = _epv._REQUEST_VISIBILITY_FRAME.get()
    except Exception:
        frame = None
    if frame is None:
        return nullcontext()
    req_ctx = frame.request_context or {}
    if (scoped_org.get("graph_id") == req_ctx.get("graph_id")
            and scoped_org.get("graph_namespace") == req_ctx.get("graph_namespace")):
        return nullcontext()
    return _epv._switch_graph_ep_visibility(
        _http_ep_visibility_context(scoped_org))


async def _visibility_scope_for_switch_async(scoped_org: dict):
    """Resolve the switched graph's visible-id set OFF the event loop.

    The visibility resolver is an injected callback that may do blocking
    control-plane/DB work; resolving it synchronously on the loop (the sync
    `_visibility_scope_for_switch`) is what the MCP seam fixed in #17013.
    """
    from contextlib import nullcontext

    from tortoise import ep_visibility as _epv
    from tortoise.hosted_api import _http_ep_visibility_context
    try:
        frame = _epv._REQUEST_VISIBILITY_FRAME.get()
    except Exception:
        frame = None
    if frame is None:
        return nullcontext()
    req_ctx = frame.request_context or {}
    if (scoped_org.get("graph_id") == req_ctx.get("graph_id")
            and scoped_org.get("graph_namespace") == req_ctx.get("graph_namespace")):
        return nullcontext()
    context = _http_ep_visibility_context(scoped_org)
    if _epv.get_ep_visibility_resolver() is None:
        return _epv._switch_graph_ep_visibility(context)
    from tortoise.hosted_api import _offload_ep_visibility
    resolved = await _epv._resolve_request_visible_ids_offload(
        context, _offload_ep_visibility)
    return _epv._switch_graph_ep_visibility(context, pre_resolved=resolved)


async def _run_read_body[T](scoped_org: dict, fn: Callable[[Any], T], *, op: str) -> T:
    ha = _ha()
    # #17072: attribute the SDK attach vs the read work; the stages are shared
    # by reference through the request's read_stages timeline.
    _mark_read_stage(STAGE_SENSE_SDK_ATTACH)
    try:
        sdk = await _data_sdk_for_route(scoped_org, op=op)
    except BaseException as exc:
        _note_read_exception(exc)
        raise
    close_lock = threading.Lock()
    state = {"claimed": False, "closed": False}

    def _close_once():
        with close_lock:
            if state["closed"]:
                return
            state["closed"] = True
        sdk.close()

    def _close_unless_claimed():
        # The claim/closed decision is one atomic check under the lock: a worker
        # that already claimed keeps its handle and closes it in its own
        # finally, while a queued worker that has not claimed cannot run after
        # the route closes.
        with close_lock:
            if state["closed"] or state["claimed"]:
                return
            state["closed"] = True
        sdk.close()

    def _call_and_close():
        with close_lock:
            # A cancellation/timeout that never claimed the worker closes the
            # handle route-side; a raced worker must not run against it.
            if state["closed"]:
                return None
            state["claimed"] = True
        _mark_read_stage(STAGE_SENSE_QUERY)
        try:
            result = fn(sdk)
            status = _projection_status(sdk=sdk, org=scoped_org)
            if isinstance(result, dict):
                result["projection_status"] = status
            return result
        finally:
            _close_once()

    async def _close_before_claim():
        try:
            await asyncio.shield(asyncio.to_thread(_close_unless_claimed))
        except asyncio.CancelledError:
            # Best-effort close, then let the cancellation propagate so a
            # disconnected caller's task still ends cancelled.
            _close_unless_claimed()
            raise
        except Exception:
            _close_unless_claimed()

    _mark_read_stage(STAGE_SENSE_QUERY)
    try:
        result = await ha._read_offload(_call_and_close, op=op)
    except asyncio.CancelledError as exc:
        # Caller disconnect: close the SDK if the queued worker never claimed
        # it; a running worker closes in its own finally.
        _note_read_exception(exc)
        await _close_before_claim()
        raise
    except Exception as exc:
        _note_read_exception(exc)
        await _close_before_claim()
        raise _http_error(exc) from exc
    # Remaining route assembly/serialization is the shared terminal stage.
    _mark_read_stage(STAGE_RESPONSE)
    return result


async def _run_read[T](scoped_org: dict, fn: Callable[[Any], T], *, op: str) -> T:
    cm = await _visibility_scope_for_switch_async(scoped_org)
    with cm:
        return await _run_read_body(scoped_org, fn, op=op)


async def _run_write[T](
    request: Request,
    scoped_org: dict,
    fn: Callable[[Any], tuple[T, int, str | None, str | None, dict[str, Any] | None]],
    *,
    op: str,
    check_limit: bool = False,
    approved_kinds: list[str] | None = None,
) -> T:
    cm = await _visibility_scope_for_switch_async(scoped_org)
    with cm:
        ha = _ha()
        sdk = await _data_sdk_for_route(scoped_org, op=op)
        try:
            if check_limit:
                await ha._check_org_limit_off_loop(scoped_org, "points", op=f"{op}.limit", sdk=sdk)
            for kind in approved_kinds or ():
                if kind:
                    await ha._require_approved_kind(sdk, kind, door=op)
        except Exception as exc:
            await asyncio.to_thread(sdk.close)
            raise _http_error(exc) from exc

        started = False

        def _exec_and_close():
            nonlocal started
            started = True
            try:
                with claim_undo(sdk, scoped_org, getattr(request.state, "verdict_context", None)):
                    res, nodes_written, rtype, rid, detail = fn(sdk)
                    context = getattr(request.state, "verdict_context", None)
                    if context or op.startswith(("sense_making.drift_", "sense_making.supersession_",
                                                 "sense_making.clarify_", "sense_making.entity_hold_",
                                                 "sense_making.entity_unmerge")):
                        from .reconciliation_feedback import track

                        labels = track(sdk, scoped_org, op, res, rid, context)
                        if not context and op == "sense_making.clarify_batch_accept":
                            from .reconciliation_feedback import record
                            accepted = set(res["accepted_ids"])
                            for applied in res["results"]:
                                if applied["id"] not in accepted:
                                    continue
                                row = request.state.batch_labels[applied["id"]]
                                verdict = "merge" if row["kind"] == "held" else "accept"
                                if verdict == "merge":
                                    merged = applied["result"]
                                    row["pair_ids"] = [merged["candidate_id"], merged["target_id"]]
                                labels.append(record(sdk, scoped_org, row, verdict))
                        if labels:
                            detail = {**(detail or {}), "reconciliation": labels}
                status = _projection_status(sdk=sdk, org=scoped_org)
                if isinstance(res, dict):
                    res["projection_status"] = status
                ha._record_write_op(scoped_org, nodes_written=nodes_written)
                dirty = list(getattr(sdk, "_dirty_roots", ()) or ())
                return res, rtype, rid, detail, dirty
            finally:
                sdk.close()

        try:
            result, res_type, res_id, detail, dirty_roots = await ha._graph_offload(_exec_and_close, op=op)
        except Exception as exc:
            if not started:
                await asyncio.to_thread(sdk.close)
            raise _http_error(exc) from exc

        if dirty_roots:
            dream_ns = scoped_org.get("graph_namespace") if scoped_org.get("graph_id") else None
            ha._enqueue_dream(
                scoped_org["org_id"],
                dirty_roots,
                graph_namespace=dream_ns,
                record_tenant=ha._dream_record_tenant(scoped_org, dream_ns),
                default_graph_name=ha._default_graph_name(scoped_org),
            )
        await ha._async_audit(
            request,
            scoped_org["org_id"],
            op,
            resource_type=res_type,
            resource_id=res_id,
            actor_user_id=scoped_org.get("actor_user_id"),
            detail=detail,
        )
        # Only confirmed writes, never a preview, a suggestion or an empty batch.
        if op in {"sense_making.entity_patch", "sense_making.entity_promote",
                  "sense_making.entity_retract", "sense_making.supersession_approve"} or (
                op == "sense_making.clarify_batch_accept" and result.get("accepted_ids")):
            await ha._observe_workspace_use(scoped_org["org_id"], "business_map")
        elif op == "sense_making.decision_select":
            await ha._observe_workspace_use(scoped_org["org_id"], "decision")
        return result


# ── Request schemas ──────────────────────────────────────────────────────────


class RelationCandidatesRequest(BaseModel):
    from_id: str
    to_id: str | None = None
    target_operator_id: str | None = None
    draft_target: dict[str, Any] | None = None
    context_view: str | None = None
    graph_id: str | None = None


class RelationLinkRequest(BaseModel):
    from_id: str | None = None
    to_id: str | None = None
    predicate: str
    direction: str | None = None
    operator: bool | None = None
    label: str | None = None
    draft_source: dict[str, Any] | None = None
    draft_target: dict[str, Any] | None = None
    confidence: float | None = None
    weight: float | None = None
    graph_id: str | None = None


class RelationUnlinkRequest(BaseModel):
    from_id: str
    to_id: str
    predicate: str
    operator_id: str | None = None
    graph_id: str | None = None


class CreateGoalRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    kind: str = Field(default="core:goal")
    graph_id: str | None = None


class GoalTargetCreateRequest(BaseModel):
    indicator_id: str | None = None
    indicator_name: str | None = None
    indicator_kind: str = "core:indicator"
    target_name: str | None = None
    comparator: str = "<="
    threshold: float = 0.0
    dwell: int = Field(default=1, ge=1)
    source_type: str | None = None
    feed_slug: str | None = None
    graph_id: str | None = None


class EntityPatchRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    content: str | None = None
    goalState: str | None = None
    comparator: str | None = None
    threshold: float | None = None
    dwell: int | None = Field(default=None, ge=1)
    sourceType: str | None = None
    feedSlug: str | None = None
    validFrom: str | None = None
    validTo: str | None = None
    layer: Literal["Object", "Point", "Subject", "Event", "Source"] | None = None
    goal_id: str | None = None
    indicator_id: str | None = None
    graph_id: str | None = None


class PromoteEntityRequest(BaseModel):
    layer: Literal["Object", "Point", "Subject", "Event", "Source"] | None = None
    graph_id: str | None = None


class RetractEntityRequest(BaseModel):
    reason: str | None = None
    layer: Literal["Object", "Point", "Subject", "Event", "Source"] | None = None
    graph_id: str | None = None


class OperatorAdjustRequest(BaseModel):
    reason: str | None = None
    charge: str | None = None
    magnitude: str | None = None
    credibility: str | None = None
    bias: float | None = None
    precision: float | None = None
    consistency: float | None = None
    directness: float | None = None
    graph_id: str | None = None


class MitigateRelationRequest(BaseModel):
    source_id: str
    target_id: str
    mechanism: Literal["IMPL", "NAND", "coherence"] = "IMPL"
    operator_id: str | None = None
    label: str | None = None
    reason: str
    charge: str | None = None
    magnitude: str | None = None
    credibility: str | None = None
    strength: float | None = None
    graph_id: str | None = None


class DecisionSelectRequest(BaseModel):
    option_id: str
    graph_id: str | None = None


class PromoteOptionRequest(BaseModel):
    option_id: str
    goal_id: str | None = None
    title: str | None = None
    kind: str = "core:Project"
    graph_id: str | None = None


# ── Read endpoints ───────────────────────────────────────────────────────────


@router.get("/sense-making/search")
async def get_sense_making_search(
    q: str = Query(default=""),
    types: str | None = Query(default=None),
    kinds: str | None = Query(default=None),
    include_drafts: bool = Query(default=True),
    limit: int = Query(default=20, ge=1, le=100),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.search", graph_id=graph_id
    )
    type_list = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    kind_list = [k.strip() for k in (kinds or "").split(",") if k.strip()] or None
    return await _run_read(
        scoped_org,
        lambda sdk: search_entities(
            sdk,
            q,
            types=type_list,
            kinds=kind_list,
            include_drafts=include_drafts,
            limit=limit,
            visibility=visibility,
        ),
        op="sense_making.search",
    )


@router.get("/sense-making/goals")
async def get_sense_making_goals(
    include_drafts: bool = Query(default=False),
    include_completed: bool = Query(default=False),
    product: str | None = Query(default=None),
    segment: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    lifecycle: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.goals", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: list_sense_making_goals(
            sdk,
            include_drafts=include_drafts,
            include_completed=include_completed,
            product=product,
            segment=segment,
            owner=owner,
            lifecycle=lifecycle,
            limit=limit,
            visibility=visibility,
        ),
        op="sense_making.goals",
    )
    res["capabilities"] = capabilities
    return res


@router.get("/sense-making/goals/{entity_id}")
async def get_sense_making_goal_cascade(
    entity_id: str,
    depth: int = Query(default=2, ge=1, le=3),
    include_related: bool = Query(default=True),
    include_drafts: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.goal_cascade", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: goal_cascade_projection(
            sdk,
            entity_id,
            depth=depth,
            include_related=include_related,
            include_drafts=include_drafts,
            visibility=visibility,
        ),
        op="sense_making.goal_cascade",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "goals", entity_id, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/goals/{goal_id}/work")
async def get_sense_making_goal_work(
    goal_id: str,
    open_limit: int = Query(default=5, ge=1, le=100),
    open_offset: int = Query(default=0, ge=0),
    closed_limit: int = Query(default=5, ge=1, le=100),
    closed_offset: int = Query(default=0, ge=0),
    include_drafts: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.goal_work", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: goal_work_items_projection(
            sdk,
            goal_id,
            open_limit=open_limit,
            open_offset=open_offset,
            closed_limit=closed_limit,
            closed_offset=closed_offset,
            include_drafts=include_drafts,
            visibility=visibility,
        ),
        op="sense_making.goal_work",
    )
    res["capabilities"] = capabilities
    return res


@router.get("/sense-making/people")
async def get_sense_making_people(
    person_id: str | None = Query(default=None),
    product: str | None = Query(default=None),
    segment: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    lifecycle: str | None = Query(default=None),
    include_drafts: bool = Query(default=False),
    include_completed: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    work_limit: int = Query(default=5, ge=1, le=100),
    work_offset: int = Query(default=0, ge=0),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.people", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: people_goals_projection(
            sdk,
            person_id=person_id,
            product=product,
            segment=segment,
            owner=owner,
            lifecycle=lifecycle,
            include_drafts=include_drafts,
            include_completed=include_completed,
            limit=limit,
            work_limit=work_limit,
            work_offset=work_offset,
            visibility=visibility,
        ),
        op="sense_making.people",
    )
    res["capabilities"] = capabilities
    return res


@router.post("/sense-making/goals")
async def post_sense_making_goal(
    req: CreateGoalRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "sense_making.goal_create", graph_id=req.graph_id or graph_id
    )
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(status_code=422, detail="Goal title is required")
    kind = (req.kind or "core:goal").strip() or "core:goal"

    def _do(sdk):
        gid = _create_object_or_conflict(
            sdk,
            title,
            conflict_label="Goal",
            visibility=visibility,
            objectKind=kind,
            status="live",
            goalState="active",
        )
        return (
            {
                "goal_id": gid,
                "id": gid,
                "title": title,
                "kind": kind,
                "status": "live",
                "goal_state": "active",
                "workspace_url": build_workspace_url(
                    "goals", gid, graph_id=scoped_org.get("graph_id"), hosted=True
                ),
            },
            1,
            "goal",
            gid,
            {"kind": kind},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.goal_create",
        check_limit=True,
        approved_kinds=[kind],
    )


@router.get("/sense-making/work")
async def get_sense_making_work(
    group_by: Literal["goal", "feature", "owner"] = Query(default="goal"),
    view: Literal["cascade", "timeline"] = Query(default="cascade"),
    parent_id: str | None = Query(default=None),
    parent_layer: Literal["Object", "Point", "Subject", "Event", "Source"] | None = Query(default=None),
    product: str | None = Query(default=None),
    segment: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    lifecycle: str | None = Query(default=None),
    include_drafts: bool = Query(default=False),
    include_completed: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    unlinked_limit: int = Query(default=25, ge=1, le=100),
    unlinked_offset: int = Query(default=0, ge=0),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.work", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: work_cascade_projection(
            sdk,
            group_by=group_by,
            view=view,
            parent_id=parent_id,
            parent_layer=parent_layer,
            product=product,
            segment=segment,
            owner=owner,
            lifecycle=lifecycle,
            include_drafts=include_drafts,
            include_completed=include_completed,
            limit=limit,
            offset=offset,
            unlinked_limit=unlinked_limit,
            unlinked_offset=unlinked_offset,
            visibility=visibility,
        ),
        op="sense_making.work",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "work",
        parent_id,
        graph_id=scoped_org.get("graph_id"),
        product=product,
        segment=segment,
        owner=owner,
        lifecycle=lifecycle,
        hosted=True,
    )
    return res


@router.get("/sense-making/spine")
async def get_sense_making_spine(
    goal_id: str | None = Query(default=None),
    q: str | None = Query(default=None),
    stage: Literal["emerging", "established", "all"] | None = Query(default=None),
    contested_only: bool = Query(default=False),
    product: str | None = Query(default=None),
    segment: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    lifecycle: str | None = Query(default=None),
    include_drafts: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Wave 3A Business Spine 4-column swimlane matrix & collapsible strips."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.spine", graph_id=graph_id
    )
    promotion_policy = _resolve_promotion_authority(scoped_org)
    write_authority_policy = _resolve_write_authority(scoped_org)
    res = await _run_read(
        scoped_org,
        lambda sdk: business_spine_projection(
            sdk,
            goal_id=goal_id,
            q=q,
            stage=None if stage == "all" else stage,
            contested_only=contested_only,
            product=product,
            segment=segment,
            owner=owner,
            lifecycle=lifecycle,
            include_drafts=include_drafts,
            limit=limit,
            offset=offset,
            can_write=capabilities["can_write"],
            visibility=visibility,
            promotion_policy=promotion_policy,
            write_authority_policy=write_authority_policy,
        ),
        op="sense_making.spine",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "spine",
        None,
        graph_id=scoped_org.get("graph_id"),
        product=product,
        segment=segment,
        owner=owner,
        lifecycle=lifecycle,
        hosted=True,
    )
    return res


@router.get("/sense-making/focus-options")
async def get_sense_making_focus_options(
    include_drafts: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=200),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.focus_options", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: focus_bar_options(
            sdk, include_drafts=include_drafts, limit=limit, visibility=visibility
        ),
        op="sense_making.focus_options",
    )
    res["capabilities"] = capabilities
    return res


@router.get("/sense-making/decisions")
async def get_sense_making_decisions(
    include_closed: bool = Query(default=True),
    include_logged_notes: bool = Query(default=False),
    product: str | None = Query(default=None),
    segment: str | None = Query(default=None),
    owner: str | None = Query(default=None),
    lifecycle: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.decisions", graph_id=graph_id,
        stage=STAGE_SENSE_ACCESS,
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: list_sense_making_decisions(
            sdk,
            include_closed=include_closed,
            include_logged_notes=include_logged_notes,
            product=product,
            segment=segment,
            owner=owner,
            lifecycle=lifecycle,
            limit=limit,
            visibility=visibility,
        ),
        op="sense_making.decisions",
    )
    res["capabilities"] = capabilities
    return res


@router.get("/sense-making/decisions/{decision_id}")
async def get_sense_making_decision_graph(
    decision_id: str,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.decision_graph", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: decision_argument_graph(sdk, decision_id, visibility=visibility),
        op="sense_making.decision_graph",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "decisions", decision_id, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/entities/{entity_id:path}/history")
async def get_entity_history(
    entity_id: str,
    limit: int = Query(default=25, ge=1, le=100),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.history", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: entity_history_and_sources(sdk, entity_id, limit=limit, visibility=visibility),
        op="sense_making.history",
    )
    resolved_eid = str((res.get("entity") or {}).get("id") or entity_id)
    item_caps = resolve_item_capabilities(
        resolved_eid,
        can_write=capabilities["can_write"],
        promotion_policy=_resolve_promotion_authority(scoped_org),
        write_authority_policy=_resolve_write_authority(scoped_org),
    )
    res["capabilities"] = item_caps
    if isinstance(res.get("entity"), dict):
        res["entity"]["capabilities"] = item_caps
    ws_drawer = "supersession" if res.get("supersession") else None
    res["workspace_url"] = build_workspace_url(
        "entity",
        entity_id,
        graph_id=scoped_org.get("graph_id"),
        drawer=ws_drawer,
        hosted=True,
    )
    return res


@router.get("/sense-making/model/blueprint")
async def get_sense_making_model_blueprint(
    include_empty: bool = Query(default=False),
    include_drafts: bool = Query(default=True),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.model_blueprint", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: business_model_blueprint(
            sdk,
            include_empty=include_empty,
            include_drafts=include_drafts,
            visibility=visibility,
        ),
        op="sense_making.model_blueprint",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "data-model", None, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/model/kinds/{kind_slug}")
async def get_sense_making_model_kind_instances(
    kind_slug: str,
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    include_drafts: bool = Query(default=True),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.model_kind", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: model_kind_instances(
            sdk,
            kind_slug,
            limit=limit,
            offset=offset,
            include_drafts=include_drafts,
            visibility=visibility,
        ),
        op="sense_making.model_kind",
    )
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "data-model",
        None if kind_slug.lower() == "all" else kind_slug,
        graph_id=scoped_org.get("graph_id"),
        hosted=True,
    )
    return res


@router.get("/sense-making/entities/{entity_id:path}/neighborhood")
async def get_entity_neighborhood(
    entity_id: str,
    edge_roles: str | None = Query(default=None),
    neighbor_kinds: str | None = Query(default=None),
    limit: int = Query(default=36, ge=1, le=100),
    include_drafts: bool = Query(default=True),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.entity_neighborhood", graph_id=graph_id
    )
    role_list = [r.strip() for r in (edge_roles or "").split(",") if r.strip()] or None
    kind_list = [k.strip() for k in (neighbor_kinds or "").split(",") if k.strip()] or None
    res = await _run_read(
        scoped_org,
        lambda sdk: entity_neighborhood_projection(
            sdk,
            entity_id,
            edge_roles=role_list,
            neighbor_kinds=kind_list,
            limit=limit,
            include_drafts=include_drafts,
            visibility=visibility,
        ),
        op="sense_making.entity_neighborhood",
    )
    resolved_eid = str((res.get("entity") or {}).get("id") or entity_id)
    item_caps = resolve_item_capabilities(
        resolved_eid,
        can_write=capabilities["can_write"],
        promotion_policy=_resolve_promotion_authority(scoped_org),
        write_authority_policy=_resolve_write_authority(scoped_org),
    )
    res["capabilities"] = item_caps
    if isinstance(res.get("entity"), dict):
        res["entity"]["capabilities"] = item_caps
    res["workspace_url"] = build_workspace_url(
        "entity", entity_id, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/indicators/feeds")
async def get_indicator_feeds(
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, _visibility = await _authorize_workspace_access(
        org, "read", "sense_making.feeds", graph_id=graph_id
    )
    ha = _ha()
    from tortoise.supabase_control import connector_by_org, get_control_plane, is_supabase_enabled

    connected: list[dict[str, Any]] = []
    if is_supabase_enabled():
        connected = await ha._cp_offload(
            lambda: connector_by_org(get_control_plane(), scoped_org["org_id"]),
            op="sense_making.feeds.connectors",
        ) or []

    def _build_catalog() -> list[dict[str, Any]]:
        manifest_connectors: dict[str, Any] = {}
        try:
            import yaml

            parsed = yaml.safe_load(_MANIFEST_PATH.read_text()) or {}
            manifest_connectors = dict(parsed.get("connectors") or {})
        except Exception:
            manifest_connectors = {}

        out: list[dict[str, Any]] = []
        for key in sorted(demand_tile_inventory()):
            meta = manifest_connectors.get(key) if isinstance(manifest_connectors.get(key), dict) else {}
            out.append({
                "key": key,
                "name": str(meta.get("name") or key.replace("_", " ").title()),
                "active": bool(meta.get("active", False)),
            })
        return out

    catalog = await ha._cp_offload(_build_catalog, op="sense_making.feeds.catalog") or []
    status = await _feeds_projection_status(scoped_org, ha)

    return {
        "connected": connected,
        "catalog": catalog,
        "projection_status": status,
    }


async def _feeds_projection_status(scoped_org: dict, ha: Any) -> dict[str, Any]:
    """Derive the feeds response's projection status off the event loop.

    The feeds route reads no data plane of its own, so it opens a projection
    handle just for the status — its partial-cache signal is unmeasurable
    without one, and reporting a hard-coded healthy block would not be honest.
    """
    try:
        sdk = await _data_sdk_for_route(scoped_org, op="sense_making.feeds")
    except HTTPException:
        return _projection_unavailable()
    try:
        return await ha._graph_offload(
            lambda: _projection_status(sdk=sdk, org=scoped_org),
            op="sense_making.feeds.projection_status",
        )
    except Exception:
        return _projection_status(sdk=None, org=scoped_org)
    finally:
        await asyncio.to_thread(sdk.close)


_ALLOWED_SUGGEST_DEGRADED_REASONS: dict[str, str] = {
    "seam.schema_reject": "seam.schema_reject",
    "seam.unavailable": "seam.unavailable",
    "seam.attribution_unverified": "seam.attribution_unverified",
    "out_of_set": "out_of_set",
    "seam_error": "seam_error",
    "escalate_error": "escalate_error",
    "unmapped_or_unavailable": "unmapped_or_unavailable",
    "seam_degraded": "seam_degraded",
    "timeout": "timeout",
    "suggestion_unavailable": "suggestion_unavailable",
}


@router.post("/relations/candidates")
async def post_relation_candidates(
    req: RelationCandidatesRequest,
    suggest: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "read", "relations.candidates", graph_id=req.graph_id or graph_id
    )
    cands = await _run_read(
        scoped_org,
        lambda sdk: legal_relation_candidates(
            sdk,
            req.from_id,
            req.to_id,
            target_operator_id=req.target_operator_id,
            draft_target=req.draft_target,
            context_view=req.context_view,
            visibility=visibility,
        ),
        op="relations.candidates",
    )
    # SDK is strictly closed before running Jev/LLM off the loop with 1.5s budget
    if suggest and not cands.get("auto_selected") and len(cands.get("legal_ids") or ()) > 1:
        from_sum = cands.get("from") or cands.get("x") or {}
        to_sum = cands.get("to") or cands.get("y") or {}
        try:
            sug = await asyncio.wait_for(
                asyncio.to_thread(suggest_relation, cands, from_sum, to_sum, timeout_s=1.5),
                timeout=1.5,
            )
            cands["suggested_id"] = sug.get("suggested_id")
            raw_reason = sug.get("degraded_reason")
            cands["degraded_reason"] = (
                _ALLOWED_SUGGEST_DEGRADED_REASONS.get(str(raw_reason), "suggestion_unavailable")
                if raw_reason is not None
                else None
            )
        except TimeoutError:
            cands["suggested_id"] = None
            cands["degraded_reason"] = "timeout"
        except Exception:
            logger.debug("relations.candidates suggestion failed", exc_info=True)
            cands["suggested_id"] = None
            cands["degraded_reason"] = "suggestion_unavailable"
    return cands


# ── Write endpoints ──────────────────────────────────────────────────────────


@router.post("/relations/link")
async def post_relations_link(
    req: RelationLinkRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "relations.link", graph_id=req.graph_id or graph_id
    )
    raw_pred = (req.predicate or "").strip()
    if not raw_pred:
        raise HTTPException(status_code=422, detail="predicate is required")
    pred = canonical_predicate(raw_pred) or raw_pred
    if pred.strip().lower() in ("impl", "nand"):
        pred = pred.strip().upper()
    elif pred not in ("IMPL", "NAND", "coherence", "serves", "dependsOn", "supports", "refutes", "mutuallySupportive", "mutuallyExclusive"):
        pred = {
            "SUPPORTS": "supports",
            "REFUTES": "refutes",
            "MUTUALLYSUPPORTIVE": "mutuallySupportive",
            "MUTUALLYEXCLUSIVE": "mutuallyExclusive",
            "COHERENCE": "coherence",
            "SERVES": "serves",
            "DEPENDSON": "dependsOn",
        }.get(raw_pred.upper(), pred)
    refusal = bare_edge_refusal(pred)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)
    if req.label is not None:
        label_refusal = bare_edge_refusal(req.label)
        if label_refusal is not None:
            raise HTTPException(status_code=422, detail=label_refusal)
    if req.from_id and isinstance(req.draft_source, Mapping):
        raise HTTPException(status_code=422, detail="Specify either from_id or draft_source, not both.")
    if req.to_id and isinstance(req.draft_target, Mapping):
        raise HTTPException(status_code=422, detail="Specify either to_id or draft_target, not both.")

    if not req.from_id and not isinstance(req.draft_source, Mapping):
        raise HTTPException(status_code=422, detail="Source entity id or draft_source is required")
    if not req.to_id and not isinstance(req.draft_target, Mapping):
        raise HTTPException(status_code=422, detail="Target entity id or draft_target is required")
    need_draft_src = not req.from_id and isinstance(req.draft_source, Mapping)
    need_draft_dst = not req.to_id and isinstance(req.draft_target, Mapping)
    approved_kinds: list[str] = []
    if need_draft_src and req.draft_source.get("kind"):
        approved_kinds.append(str(req.draft_source["kind"]))
    if need_draft_dst and req.draft_target.get("kind"):
        approved_kinds.append(str(req.draft_target["kind"]))

    from .projection.edges import STRUCTURAL_WRITE_PREDICATES

    if req.direction == "-":
        raise HTTPException(
            status_code=422,
            detail="direction '-' is not supported on newly created links; "
                   "use /relations/mitigate to neutralize an existing edge.",
        )
    plan = declared_write_plan(pred)
    plan_paths = tuple(plan.get("paths") or ()) if plan else ()
    plan_mechs = tuple(plan.get("mechanisms") or ()) if plan else ()
    plan_meanings = tuple(plan.get("meanings") or ()) if plan else ()
    plan_meaning = plan_meanings[0] if plan_meanings else None
    _base_structural = pred in STRUCTURAL_WRITE_PREDICATES or "structural" in plan_paths
    is_pack_coherence_op = (
        not _base_structural
        and bool(plan_mechs and plan_mechs[0] == "coherence")
    )
    is_structural = _base_structural and pred not in ("serves", "dependsOn")
    is_always_operator = (
        pred in (
            "coherence",
            "serves",
            "dependsOn",
            "mutuallySupportive",
            "mutuallyExclusive",
            "supports",
            "refutes",
        )
        or is_pack_coherence_op
    )
    label_canon = (
        (canonical_predicate(req.label) or req.label)
        if req.label is not None
        else None
    )
    _label_is_serves = (
        isinstance(label_canon, str) and label_canon.strip().lower() == "serves"
    )
    is_serves_link = pred == "serves" or _label_is_serves
    _req_direction = req.direction
    if is_serves_link and _req_direction is not None:
        from .sdk import ACCEPTED_DIRECTION_VALUES, canonical_direction

        _serves_dir = (
            canonical_direction(_req_direction)
            if _req_direction in ACCEPTED_DIRECTION_VALUES
            else None
        )
        if _serves_dir != "->":
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Relation 'serves' pins direction to '->' (provider -> consumer), "
                    f"got {req.direction!r}."
                ),
            )
        _req_direction = "->"
    declared_direction = _declared_direction_for(pred)
    if _req_direction is not None and declared_direction and _req_direction != declared_direction:
        raise HTTPException(
            status_code=422,
            detail=f"Relation {pred!r} declares direction {declared_direction!r}; "
                   f"{req.direction!r} is not supported.",
        )
    # The DECLARED direction, independent of what the caller asked for: the
    # structural arm below refuses an explicit direction that disagrees with it,
    # so that check cannot be satisfied by echoing the caller's own value back.
    resolved_direction = _direction_for(
        req.label or pred,
        pred,
        semantics=plan_meaning,
        declared=plan_meaning,
        declared_direction=declared_direction,
    )
    if _req_direction is not None:
        declared_resolved_direction = resolved_direction
        resolved_direction = _req_direction
    else:
        declared_resolved_direction = resolved_direction

    if req.label and not (is_structural and not req.operator):
        if pred in ("coherence", "serves", "dependsOn"):
            expected_mech = "coherence"
        elif pred in ("supports", "mutuallySupportive"):
            expected_mech = "IMPL"
        elif pred in ("refutes", "mutuallyExclusive"):
            expected_mech = "NAND"
        elif plan_mechs:
            expected_mech = plan_mechs[0]
        else:
            expected_mech = {"IMPL": "IMPL", "NAND": "NAND"}.get(pred)
        label_plan = declared_write_plan(label_canon)
        label_mechs = tuple(label_plan.get("mechanisms") or ()) if label_plan else ()
        label_mech = label_mechs[0] if label_mechs else {
            "supports": "IMPL",
            "mutuallysupportive": "IMPL",
            "refutes": "NAND",
            "mutuallyexclusive": "NAND",
            "impl": "IMPL",
            "nand": "NAND",
            "coherence": "coherence",
            "serves": "coherence",
            "dependson": "coherence",
        }.get(str(label_canon).strip().lower())
        if expected_mech and label_mech and label_mech != expected_mech:
            raise HTTPException(
                status_code=422,
                detail=f"label {req.label!r} conflicts with mechanism {expected_mech} of {pred!r}.",
            )

    # Never accept parameters the selected writer cannot record. These predicates
    # are always operator-mediated, so an explicit operator=False is refused
    # rather than silently overruled by the writer.
    if req.operator is False and is_always_operator:
        raise HTTPException(
            status_code=422,
            detail=f"Relation {pred!r} is operator-mediated; operator=False is not supported.",
        )
    if req.operator is True and is_structural and pred not in ("addresses", "measuredBy", "hasTarget", "hasPart"):
        raise HTTPException(
            status_code=422,
            detail=(
                f"Relation {pred!r} is structural/neutral and must stay operator-less; "
                "operator=True is not supported."
            ),
        )
    if pred in ("coherence", "serves", "dependsOn") or is_pack_coherence_op:
        if req.confidence is not None or req.weight is not None:
            raise HTTPException(status_code=422, detail="Coherence relations do not accept confidence or weight.")
        if pred == "serves" and req.label is not None:
            _norm_label = str(label_canon).strip()
            if _norm_label and _norm_label.lower() != "serves":
                raise HTTPException(
                    status_code=422,
                    detail=f"Relation 'serves' requires label 'serves' (or omitted), got {req.label!r}.",
                )
        if pred == "dependsOn" and req.label is not None:
            _norm_label = str(label_canon).strip()
            if _norm_label and _norm_label.lower() != "dependson":
                raise HTTPException(
                    status_code=422,
                    detail=f"Relation 'dependsOn' requires label 'dependsOn' (or omitted), got {req.label!r}.",
                )
    elif is_structural and not req.operator:
        if req.label is not None or req.confidence is not None or req.weight is not None:
            raise HTTPException(
                status_code=422,
                detail="Structural relations do not accept label, confidence, or weight.",
            )
        if req.direction is not None and req.direction != declared_resolved_direction:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Structural relation {pred!r} has direction {declared_resolved_direction!r}; "
                    f"{req.direction!r} is not supported."
                ),
            )
    elif pred in ("mutuallySupportive", "mutuallyExclusive"):
        if req.confidence is not None or req.weight is not None:
            raise HTTPException(
                status_code=422,
                detail="Epistemic support/refute relations do not accept confidence or weight.",
            )
        if req.direction not in (None, "<->"):
            raise HTTPException(status_code=422, detail=f"{pred!r} is bidirectional; direction must be '<->'.")
    elif pred in ("supports", "refutes"):
        if req.confidence is not None or req.weight is not None:
            raise HTTPException(
                status_code=422,
                detail="Epistemic support/refute relations do not accept confidence or weight.",
            )
        if resolved_direction not in ("->", "<-"):
            raise HTTPException(
                status_code=422,
                detail=f"{pred!r} requires a directed one-way direction ('->' or '<-'), got {resolved_direction!r}.",
            )
    elif req.operator and (req.confidence is not None or req.weight is not None):
        raise HTTPException(
            status_code=422,
            detail="Operator-mediated relations do not accept confidence or weight.",
        )

    def _do(sdk):
        g = sdk._get_proj().g
        from_id = req.from_id
        to_id = req.to_id
        if not need_draft_src:
            if not from_id:
                raise ValueError("Both source and target entity ids are required")
            from_id, _ = _resolve_admitted_entity(g, visibility, from_id, label="Endpoint entity")
        if not need_draft_dst:
            if not to_id:
                raise ValueError("Both source and target entity ids are required")
            to_id, _ = _resolve_admitted_entity(g, visibility, to_id, label="Endpoint entity")

        # Validate both draft specs BEFORE creating either node, so a refused
        # second draft cannot leave the first one committed.
        prepared_src = _prepare_draft_entity(req.draft_source, "draft_source") if need_draft_src else None
        prepared_dst = _prepare_draft_entity(req.draft_target, "draft_target") if need_draft_dst else None

        created_ids: list[str] = []
        created_nodes = 0
        try:
            if prepared_src is not None:
                from_id, created_src = _create_draft_entity(sdk, prepared_src, visibility=visibility)
                if not created_src:
                    raise HTTPException(
                        status_code=409,
                        detail="draft_source matches an existing entity; pass its id as from_id instead.",
                    )
                created_ids.append(from_id)
                created_nodes += 1
            if prepared_dst is not None:
                to_id, created_dst = _create_draft_entity(sdk, prepared_dst, visibility=visibility)
                if not created_dst:
                    raise HTTPException(
                        status_code=409,
                        detail="draft_target matches an existing entity; pass its id as to_id instead.",
                    )
                created_ids.append(to_id)
                created_nodes += 1

            if not from_id or not to_id:
                raise ValueError("Both source and target entity ids are required")

            if pred in ("selectedIn", "consideredIn"):
                _assert_decision_event_target(g, visibility, to_id)

            if pred == "coherence":
                res = sdk._create_operator(
                    "coherence", from_id, [to_id], label=req.label, direction=resolved_direction
                )
                op_id = res.get("id")
            elif pred == "serves":
                res = _link_with_visibility(
                    sdk, visibility, "serves", from_id, to_id,
                    label="serves", direction=_req_direction,
                )
                op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None
            elif pred == "dependsOn":
                res = _link_with_visibility(
                    sdk, visibility, "dependsOn", from_id, to_id,
                    label="dependsOn", direction=_req_direction,
                )
                op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None
            elif is_structural and not req.operator:
                structural_kwargs: dict[str, Any] = {"direction": None}
                if pred == "references":
                    src_resolved = _ro_resolve_entity(g, from_id)
                    src_labels = set(src_resolved[0]) if src_resolved else set()
                    ref_resolved = _ro_resolve_entity(g, to_id)
                    ref_labels = set(ref_resolved[0]) if ref_resolved else set()
                    ref_label = next(
                        (lbl for lbl in ("Event", "Object", "Subject", "Source") if lbl in ref_labels),
                        None,
                    )
                    target_has_id = bool(
                        isinstance(ref_resolved[1], Mapping) and ref_resolved[1].get("id")
                    ) if ref_resolved else False
                    if "Source" in src_labels and ref_label is not None and target_has_id:
                        structural_kwargs["entity_label"] = ref_label
                res = _link_with_visibility(
                    sdk, visibility, pred, from_id, to_id, **structural_kwargs
                )
                if pred == "references":
                    landed = g.ro_query(
                        "MATCH (a)-[r:references]->(b) "
                        "WHERE coalesce(a.id, a.eventId, a.url) = $fid "
                        "AND coalesce(b.id, b.eventId, b.url) = $tid "
                        "RETURN 1 LIMIT 1",
                        params={"fid": from_id, "tid": to_id},
                    ).result_set
                    if not landed:
                        raise ValueError(
                            f"references link from {from_id!r} to {to_id!r} did not land"
                        )
                op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None
            elif pred in ("mutuallySupportive", "mutuallyExclusive"):
                res = _link_with_visibility(sdk, visibility, 
                    pred, from_id, to_id, operator=True, label=req.label or pred, direction="<->"
                )
                op_id = res.get("id")
            elif pred in ("supports", "refutes"):
                res = _link_with_visibility(sdk, visibility, 
                    pred,
                    from_id,
                    to_id,
                    operator=True,
                    label=req.label or pred,
                    direction=resolved_direction,
                )
                op_id = res.get("id")
            elif req.operator:
                op_mech = plan_mechs[0] if plan_mechs else "IMPL"
                if pred in ("NAND", "refutes"):
                    op_mech = "NAND"
                elif pred in ("IMPL", "supports", "addresses", "measuredBy", "hasTarget"):
                    op_mech = "IMPL"
                if is_pack_coherence_op:
                    pack_op_kwargs: dict[str, Any] = {
                        "operator": True,
                        "direction": resolved_direction,
                    }
                    if req.label is not None:
                        pack_op_kwargs["label"] = req.label
                    res = _link_with_visibility(
                        sdk, visibility, pred, from_id, to_id, **pack_op_kwargs
                    )
                elif pred == "hasPart":
                    res = _link_with_visibility(
                        sdk, visibility, "hasPart", from_id, to_id,
                        operator=True,
                        label=req.label if (req.label is not None and str(req.label).strip()) else "hasPart",
                        direction=_req_direction,
                    )
                elif op_mech == "coherence":
                    res = sdk._create_operator(
                        "coherence", from_id, [to_id], label=req.label, direction=resolved_direction
                    )
                else:
                    res = _link_with_visibility(sdk, visibility, 
                        op_mech,
                        from_id,
                        to_id,
                        operator=True,
                        label=None if pred in ("IMPL", "NAND") and not req.label else (req.label or pred),
                        direction=resolved_direction,
                    )
                op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None
            else:
                extra: dict[str, Any] = {}
                if req.confidence is not None:
                    extra["confidence"] = req.confidence
                if req.weight is not None:
                    extra["weight"] = req.weight
                if req.label is not None:
                    extra["label"] = req.label
                res = _link_with_visibility(sdk, visibility, 
                    pred,
                    from_id,
                    to_id,
                    direction=resolved_direction,
                    **extra,
                )
                op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None
        except Exception:
            # A refused relation write must not leave orphan draft node(s) behind.
            for cid in created_ids:
                try:
                    sdk.delete_knowledge(cid)
                except Exception:
                    logger.warning("failed to roll back orphan draft entity %s", cid)
            raise

        payload = {
            "from_id": from_id,
            "to_id": to_id,
            "predicate": pred,
            "operator_id": op_id,
            "result": _filter_nudges_result(res, visibility),
        }
        close_written = _close_written_count(res.get("close_readings") if isinstance(res, Mapping) else None)
        nodes_written = created_nodes + (1 if op_id else 0) + close_written
        return payload, nodes_written, "relation", op_id or f"{from_id}->{to_id}", {"predicate": pred}

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.relation_link",
        check_limit=True,
        approved_kinds=approved_kinds,
    )


def _labelled_edge_direction(g: Any, label: str, a_id: str, b_id: str) -> str | None:
    """Current direction of a labelled direct/IMPL edge between two endpoints."""
    rows = g.ro_query(
        "MATCH (a)-[r]->(b) "
        "WHERE (type(r) = $label OR (type(r) = 'IMPL' AND r.label = $label)) "
        "AND coalesce(a.id, a.eventId, a.url) = $a "
        "AND coalesce(b.id, b.eventId, b.url) = $b "
        "RETURN coalesce(r.direction, '->') LIMIT 1",
        params={"label": label, "a": a_id, "b": b_id},
    ).result_set
    if rows and rows[0] and rows[0][0]:
        return str(rows[0][0])
    return None


def _delete_labelled_edge(sdk: Any, label: str, a_id: str, b_id: str) -> None:
    """Remove a direct/IMPL edge created by this request during rollback."""
    from .projection import _cache_write_authorized

    g = sdk._get_proj().g
    with _cache_write_authorized("sense-making.rollback"):
        g.query(
            "MATCH (a)-[r]->(b) "
            "WHERE (type(r) = $label OR (type(r) = 'IMPL' AND r.label = $label)) "
            "AND coalesce(a.id, a.eventId, a.url) = $a "
            "AND coalesce(b.id, b.eventId, b.url) = $b "
            "DELETE r",
            params={"label": label, "a": a_id, "b": b_id},
        )


def _rollback_target_judgements(
    sdk: Any, goal_id: str, indicator_id: str | None, target_id: str | None
) -> None:
    """Delete any live judgement written for a target being rolled back."""
    if not target_id:
        return
    try:
        live = goal_judgement.live_judgements(
            sdk, goal_id=goal_id, indicator_id=indicator_id, target_id=target_id
        )
    except Exception as exc:
        logger.warning("failed to inspect judgements for rollback of %s: %s", target_id, exc)
        return
    for item in live:
        jid = item.get("id")
        if not jid:
            continue
        try:
            rows = sdk._get_proj().g.ro_query(
                "MATCH (p:Point {id:$pid})-[:INPUT]->(op:Point)-[:IMPL]->(g) "
                "WHERE g.id = $gid RETURN op.id",
                params={"pid": jid, "gid": goal_id},
            ).result_set
        except Exception:
            rows = []
        for row in rows:
            oid = row[0] if row else None
            if oid:
                try:
                    sdk.delete_knowledge(str(oid))
                except Exception as exc:
                    logger.warning("failed to roll back judgement operator %s: %s", oid, exc)
        try:
            sdk.delete_knowledge(str(jid))
        except Exception as exc:
            logger.warning("failed to roll back judgement point %s: %s", jid, exc)


@router.post("/relations/unlink")
async def post_relations_unlink(
    req: RelationUnlinkRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "delete", "relations.unlink", graph_id=req.graph_id or graph_id
    )
    raw_pred = (req.predicate or "").strip()
    if not raw_pred:
        raise HTTPException(status_code=422, detail="predicate is required")
    pred = canonical_predicate(raw_pred) or raw_pred
    if pred.strip().lower() == "uses":
        pred = "access"
    from .projection.edges import STRUCTURAL_WRITE_PREDICATES

    if not req.operator_id and pred not in STRUCTURAL_WRITE_PREDICATES:
        raise HTTPException(
            status_code=422,
            detail=f"Predicate {pred!r} is not a structural edge; pass operator_id to unlink an operator-mediated link.",
        )

    def _canon_unlink_pred(val: Any) -> str:
        raw = str(val or "").strip()
        if not raw:
            return ""
        c = canonical_predicate(raw) or raw
        if c.strip().lower() == "uses":
            return "access"
        if c.strip().lower() in ("impl", "nand"):
            return c.strip().upper()
        return c

    req_pred_norm = _canon_unlink_pred(pred).lower()

    def _do(sdk):
        g = sdk._get_proj().g
        canon_from, from_lbl_list, _from_props, from_gid = _resolve_admitted_entity_with_gid(
            g, visibility, req.from_id, label="Endpoint entity"
        )
        canon_to, to_lbl_list, _to_props, to_gid = _resolve_admitted_entity_with_gid(
            g, visibility, req.to_id, label="Endpoint entity"
        )
        from_lbls = set(from_lbl_list)
        to_lbls = set(to_lbl_list)
        allowed_layer_order = ("Object", "Point", "Subject", "Event", "Source")
        src_lbl = next((lbl for lbl in allowed_layer_order if lbl in from_lbls), None)
        tgt_lbl = next((lbl for lbl in allowed_layer_order if lbl in to_lbls), None)

        context = getattr(request.state, "verdict_context", None)
        reopen_item = context and context.inverse and context.inverse.get("clarify")
        if reopen_item:
            from .reconciliation_feedback import check_accepted_link
            check_accepted_link(sdk, context, visibility)

        def reopen(removed):
            if reopen_item:
                from .reconciliation_actions import reopen_accepted
                if not removed:
                    raise HTTPException(409, "The accepted link no longer exists")
                reopen_accepted(sdk, context.item["id"], visibility=visibility)

        def _ep_matches(aid_s: str, agid: Any, canon: str, gid: int | None) -> bool:
            if aid_s != canon:
                return False
            if gid is None or agid is None:
                return True
            return int(agid) == int(gid)

        if req.operator_id:
            op_id = req.operator_id.strip()
            if not _admit_node(visibility, op_id):
                raise SenseMakingNotFoundError(f"Operator not found: {op_id!r}")
            rows = g.ro_query(
                "MATCH (op:Point {id:$id}) WHERE coalesce(op.is_operator, false) = true RETURN op.id LIMIT 1",
                params={"id": op_id},
            ).result_set
            if not rows:
                raise SenseMakingNotFoundError(f"Operator not found: {op_id!r}")
            _assert_operator_endpoints_visible(g, visibility, op_id)
            pair_rows = g.ro_query(
                "MATCH (a)-[:INPUT {idx:0}]->(op:Point {id:$oid})-[r]->(b) "
                "WHERE r.idx >= 1 "
                "RETURN coalesce(a.id, a.eventId, a.url) AS aid, "
                "coalesce(b.id, b.eventId, b.url) AS bid, "
                "ID(a) AS agid, "
                "ID(b) AS bgid, "
                "op.op_type AS op_type, "
                "op.label AS op_label, "
                "op.semantics AS op_sem, "
                "coalesce(op.direction, r.direction, '->') AS op_dir, "
                "r.label AS r_label, "
                "type(r) AS r_type",
                params={"oid": op_id},
            ).result_set
            matched_op = False
            for aid, bid, agid, bgid, op_type, op_label, op_sem, op_dir, r_label, r_type in pair_rows or ():
                aid_s = str(aid or "")
                bid_s = str(bid or "")
                eff_dir = str(op_dir or "->").strip() or "->"
                if eff_dir == "<-":
                    dir_ok = _ep_matches(aid_s, agid, canon_to, to_gid) and _ep_matches(bid_s, bgid, canon_from, from_gid)
                elif eff_dir == "<->":
                    dir_ok = (
                        _ep_matches(aid_s, agid, canon_from, from_gid) and _ep_matches(bid_s, bgid, canon_to, to_gid)
                    ) or (
                        _ep_matches(aid_s, agid, canon_to, to_gid) and _ep_matches(bid_s, bgid, canon_from, from_gid)
                    )
                else:
                    dir_ok = _ep_matches(aid_s, agid, canon_from, from_gid) and _ep_matches(bid_s, bgid, canon_to, to_gid)
                if not dir_ok:
                    continue
                explicit_lbl = op_label if (isinstance(op_label, str) and op_label.strip()) else (
                    r_label if (isinstance(r_label, str) and r_label.strip()) else None
                )
                explicit_sem = op_sem if (isinstance(op_sem, str) and op_sem.strip()) else None
                if explicit_lbl is not None:
                    pred_ok = _canon_unlink_pred(explicit_lbl).lower() == req_pred_norm
                elif explicit_sem is not None:
                    pred_ok = _canon_unlink_pred(explicit_sem).lower() == req_pred_norm
                else:
                    mech_candidates = [
                        _canon_unlink_pred(v).lower()
                        for v in (op_type, r_type)
                        if isinstance(v, str) and v.strip()
                    ]
                    pred_ok = req_pred_norm in mech_candidates
                if pred_ok:
                    matched_op = True
                    break
            if not matched_op:
                raise SenseMakingNotFoundError(
                    f"Operator {op_id!r} ({pred}) does not link {canon_from!r} -> {canon_to!r}"
                )
            deleted = 1 if bool(sdk._delete(op_id)) else 0
            reopen(deleted)
            return (
                {
                    "unlinked": deleted > 0,
                    "removed_count": deleted,
                    "from_id": canon_from,
                    "to_id": canon_to,
                    "predicate": pred,
                    "operator_id": op_id,
                },
                0,
                "operator",
                op_id,
                {"from_id": canon_from, "to_id": canon_to, "predicate": pred},
            )
        removed = sdk._delete_structural_edge(
            canon_from,
            canon_to,
            pred,
            src_label=src_lbl,
            tgt_label=tgt_lbl,
            src_gid=from_gid,
            tgt_gid=to_gid,
        )
        reopen(removed)
        return (
            {
                "unlinked": removed > 0,
                "removed_count": removed,
                "from_id": canon_from,
                "to_id": canon_to,
                "predicate": pred,
                "operator_id": None,
            },
            0,
            "relation",
            f"{canon_from}->{canon_to}:{pred}",
            {"from_id": canon_from, "to_id": canon_to, "predicate": pred},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.relations_unlink")


@router.post("/sense-making/goals/{goal_id}/targets")
async def post_goal_target(
    goal_id: str,
    req: GoalTargetCreateRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "sense_making.goal_target", graph_id=req.graph_id or graph_id
    )
    try:
        comp = goal_judgement.canonical_comparator(req.comparator)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    approved = ["core:target"]
    if not req.indicator_id and req.indicator_kind:
        approved.append(req.indicator_kind)

    def _do(sdk):
        g = sdk._get_proj().g
        goal_cid, goal_res = _resolve_admitted_entity(g, visibility, goal_id, label="Goal")
        # Default names are goal-scoped: an unqualified "Target <= 5.0" collided
        # with the first goal's target and refused a normal second-goal request
        # with advice ("pass its id") the request schema cannot satisfy.
        goal_label = str(goal_res[1].get("name") or goal_cid).strip()
        goal_state_snapshot = goal_res[1].get("goalState")

        created_nodes = 0
        created_ids: list[str] = []
        ind_id: str | None = None
        tgt_id: str | None = None
        ind_snapshot: dict[str, Any] = {}
        measured_touched = False
        has_target_touched = False
        measured_prior_direction: str | None = None
        has_target_prior_direction: str | None = None
        judgement: Any = None
        try:
            # Create/validate the target first: a duplicate-name refusal must not
            # leave a measuredBy edge or indicator behind.
            tgt_name = (req.target_name or "").strip() or _unique_object_name(
                g, f"Target {comp} {req.threshold} · {goal_label}"
            )
            tgt_id = _create_object_or_conflict(
                sdk,
                tgt_name,
                conflict_label="Target",
                visibility=visibility,
                objectKind="core:target",
                comparator=comp,
                threshold=req.threshold,
                dwell=req.dwell,
            )
            created_ids.append(tgt_id)
            created_nodes += 1

            if req.indicator_id:
                ind_id, ind_res = _resolve_admitted_entity(g, visibility, req.indicator_id, label="Indicator")
                ind_props: dict[str, Any] = {}
                if req.source_type is not None:
                    ind_props["sourceType"] = req.source_type
                if req.feed_slug is not None:
                    ind_props["feedSlug"] = req.feed_slug
                if ind_props:
                    ind_snapshot = {k: ind_res[1].get(k) for k in ind_props}
                    sdk.update_knowledge(ind_id, **ind_props)
            else:
                ind_name = (req.indicator_name or "").strip() or _unique_object_name(
                    g, f"Indicator · {goal_label}"
                )
                ind_kw: dict[str, Any] = {"objectKind": req.indicator_kind}
                if req.source_type is not None:
                    ind_kw["sourceType"] = req.source_type
                if req.feed_slug is not None:
                    ind_kw["feedSlug"] = req.feed_slug
                ind_id = _create_object_or_conflict(
                    sdk, ind_name, conflict_label="Indicator", visibility=visibility, **ind_kw
                )
                created_ids.append(ind_id)
                created_nodes += 1

            measured_prior_direction = _labelled_edge_direction(g, "measuredBy", goal_cid, ind_id)
            has_target_prior_direction = _labelled_edge_direction(g, "hasTarget", ind_id, tgt_id)
            _link_with_visibility(sdk, visibility, "measuredBy", goal_cid, ind_id, direction="->")
            measured_touched = True
            _link_with_visibility(sdk, visibility, "hasTarget", ind_id, tgt_id, direction="->")
            has_target_touched = True

            derived_invalidation.invalidate_stale(
                sdk, goal_id=goal_cid, indicator_id=ind_id, target_id=tgt_id,
                admit_node=_visibility_admitter(visibility),
            )
            target_obj = goal_judgement.Target(
                target_id=tgt_id,
                comparator=comp,
                threshold=req.threshold,
                dwell=req.dwell,
            )
            if visibility is None:
                has_readings = bool(goal_judgement.latest_readings(sdk, ind_id, limit=1))
            else:
                has_readings = _visible_judgement_exists(sdk, ind_id, target_obj, visibility)
            judgement = None
            if has_readings:
                judgement = _judge_and_record_visible(
                    sdk,
                    goal_id=goal_cid,
                    indicator_id=ind_id,
                    target=target_obj,
                    visibility=visibility,
                )
            goal_view = goal_cascade_projection(sdk, goal_cid, visibility=visibility)
        except Exception:
            _rollback_target_judgements(sdk, goal_cid, ind_id, tgt_id)
            if has_target_touched and ind_id and tgt_id:
                try:
                    if has_target_prior_direction is None:
                        _delete_labelled_edge(sdk, "hasTarget", ind_id, tgt_id)
                    else:
                        _link_with_visibility(
                            sdk, visibility, "hasTarget", ind_id, tgt_id,
                            direction=has_target_prior_direction,
                        )
                except Exception:
                    logger.warning("failed to restore hasTarget edge %s->%s", ind_id, tgt_id)
            if measured_touched and ind_id:
                try:
                    if measured_prior_direction is None:
                        _delete_labelled_edge(sdk, "measuredBy", goal_cid, ind_id)
                    else:
                        _link_with_visibility(
                            sdk, visibility, "measuredBy", goal_cid, ind_id,
                            direction=measured_prior_direction,
                        )
                except Exception:
                    logger.warning("failed to restore measuredBy edge %s->%s", goal_cid, ind_id)
            for cid in reversed(created_ids):
                try:
                    sdk.delete_knowledge(cid)
                except Exception:
                    logger.warning("failed to roll back created target/indicator %s", cid)
            if ind_id and ind_snapshot:
                try:
                    sdk.update_knowledge(ind_id, **ind_snapshot)
                except Exception:
                    logger.warning("failed to restore indicator props for %s", ind_id)
            try:
                sdk.update_knowledge(goal_cid, goalState=goal_state_snapshot)
            except Exception:
                logger.warning("failed to restore goalState for %s", goal_cid)
            raise
        nodes_written = created_nodes + _judgement_nodes_written(judgement)
        return (
            {
                "goal_id": goal_cid,
                "indicator_id": ind_id,
                "target_id": tgt_id,
                "judgement": _strip_denied_ids(judgement, visibility),
                "goal": goal_view,
            },
            nodes_written,
            "target",
            tgt_id,
            {"goal_id": goal_cid, "indicator_id": ind_id},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.goal_target",
        check_limit=True,
        approved_kinds=approved,
    )


def _sdk_write_match_gids(g: Any, target_layer: str, canonical_id: str) -> set[int]:
    """Return every graph node ID matching the unfiltered SDK write probe."""
    from .sdk import _entity_identity_probes

    if target_layer not in _INDEXED_ENTITY_LAYER_LABELS:
        return set()
    id_keys = tuple(
        key
        for probe_label, key in _entity_identity_probes()
        if probe_label == f":{target_layer}"
    ) or ("id",)
    for match_prop in id_keys:
        if match_prop not in ("id", "eventId", "url"):
            continue
        rows = g.ro_query(
            f"MATCH (n:{target_layer} {{{match_prop}: $eid}}) RETURN id(n)",
            params={"eid": canonical_id},
        ).result_set
        if rows:
            return {int(r[0]) for r in rows}
    return set()


def _resolve_unique_writable_entity(
    g: Any,
    visibility: ReadVisibilityPolicy | None,
    entity_id: str,
    *,
    layer: str | None = None,
    label: str = "Entity",
    sdk: Any = None,
    durable_labels_out: list[str] | None = None,
) -> tuple[str, list[str], dict[str, Any], int, str]:
    """Resolve one admitted entity and confirm the SDK write set matches only it."""
    lookup_labels = (layer,) if layer else _INDEXED_ENTITY_LAYER_LABELS
    matches = _ro_resolve_entity_matches(g, entity_id, labels=lookup_labels)
    admitted_matches = [
        m for m in matches if _admit_node(visibility, _entity_id_of(m[1]) or entity_id)
    ]
    if not admitted_matches:
        raise SenseMakingNotFoundError(f"{label} not found: {entity_id!r}")
    if len(admitted_matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="Ambiguous entity ID matches multiple entities across layers; specify 'layer' to disambiguate.",
        )
    labels_list, orig_props, matched_gid, matched_arm_label = admitted_matches[0]
    canonical_id = _entity_id_of(orig_props) or entity_id
    canon_labels = tuple(
        lbl for lbl in labels_list if lbl in _INDEXED_ENTITY_LAYER_LABELS
    )
    durable_pairs = (
        sdk._hybrid_durable_pairs(
            canon_labels,
            orig_props.get("id"),
            orig_props.get("eventId"),
            orig_props.get("url"),
        )
        if sdk is not None and len(canon_labels) > 1
        else None
    )
    if durable_pairs is not None and not durable_pairs:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Entity {entity_id!r} carries multiple canonical labels "
                f"({', '.join(canon_labels)}) with no matching durable record "
                "and cannot be updated safely without breaking replay."
            ),
        )
    durable_labels = tuple(lbl for lbl, _ in durable_pairs) if durable_pairs is not None else ()
    durable_id_by_label = dict(durable_pairs) if durable_pairs is not None else {}
    if durable_labels_out is not None:
        durable_labels_out[:] = list(durable_labels)

    if layer is None:
        if durable_labels:
            chosen = "Point" if "Point" in durable_labels else durable_labels[0]
            target_layer = chosen
            write_id = durable_id_by_label[chosen]
        elif "Point" in labels_list and _sdk_write_match_gids(g, "Point", canonical_id):
            target_layer = "Point"
            write_id = canonical_id
        else:
            target_layer = matched_arm_label
            write_id = canonical_id
    elif durable_labels and layer not in durable_labels:
        if len(durable_labels) == 1:
            target_layer, write_id = durable_pairs[0]
        else:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Requested layer {layer!r} cannot replay against this "
                    f"entity's durable record ({', '.join(durable_labels)})."
                ),
            )
    else:
        target_layer = layer
        write_id = durable_id_by_label.get(layer, canonical_id)

    sdk_gids = _sdk_write_match_gids(g, target_layer, write_id)
    if not sdk_gids:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Entity {entity_id!r} cannot be updated in place because this "
                f"{target_layer} lacks a canonical writable identifier."
            ),
        )
    if sdk_gids != {matched_gid}:
        raise HTTPException(
            status_code=409,
            detail="Ambiguous entity ID matches additional graph nodes in the target layer.",
        )
    return write_id, labels_list, orig_props, matched_gid, target_layer


@router.patch("/sense-making/entities/{entity_id:path}")
async def patch_sense_making_entity(
    entity_id: str,
    req: EntityPatchRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "sense_making.entity_patch", graph_id=req.graph_id or graph_id
    )
    raw = req.model_dump(exclude_unset=True)
    updates = {
        k: v
        for k, v in raw.items()
        if k in _PATCH_ALLOWED_FIELDS and k not in ("validFrom", "validTo") and v is not None
    }
    temporal_updates: dict[str, str | None] = {}
    for field in ("validFrom", "validTo"):
        if field not in raw:
            continue
        val = raw[field]
        if val is None or (isinstance(val, str) and val.strip(" \t\r\n") == ""):
            temporal_updates[field] = None
        else:
            clean_val, parsed_dt = _valid_temporal_bound(val, is_end=(field == "validTo"))
            if clean_val is None or parsed_dt is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid ISO-8601 date/timestamp for {field}.",
                )
            temporal_updates[field] = clean_val
    if "comparator" in updates:
        try:
            updates["comparator"] = goal_judgement.canonical_comparator(str(updates["comparator"]))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not updates and not temporal_updates:
        raise HTTPException(status_code=422, detail="No allowlisted fields supplied to update.")

    def _do(sdk):
        g = sdk._get_proj().g
        _durable_labels_list: list[str] = []
        canonical_id, labels_list, orig_props, _matched_gid, target_layer = (
            _resolve_unique_writable_entity(
                g,
                visibility,
                entity_id,
                layer=req.layer,
                label="Entity",
                sdk=sdk,
                durable_labels_out=_durable_labels_list,
            )
        )
        _canon_labels = tuple(
            lbl for lbl in labels_list if lbl in _INDEXED_ENTITY_LAYER_LABELS
        )
        _durable_labels = tuple(_durable_labels_list)
        _point_replayable_fields = frozenset({
            "content",
            "validFrom",
            "validTo",
            "validFromPrecision",
            "validToPrecision",
            "status",
            "tags",
        })
        target_is_point = target_layer == "Point"
        use_event_temporal = "Event" in labels_list and target_layer != "Point"
        if target_is_point and "name" in updates and "content" not in updates:
            updates_for_sdk = {**updates}
            updates_for_sdk["content"] = updates_for_sdk.pop("name")
        else:
            updates_for_sdk = dict(updates)

        _rec_rows: dict[str, dict[str, Any]] = {}
        for _lbl in _canon_labels:
            _expected_jid = (
                sdk._hybrid_expected_journal_id(
                    _lbl,
                    orig_props.get("id"),
                    orig_props.get("eventId"),
                    orig_props.get("url"),
                )
                or canonical_id
            )
            _lrow = sdk._truth_store_value_rows(
                _expected_jid,
                labels=(_lbl,),
                graph_rows_empty=False,
            ).get(f":{_lbl}")
            if isinstance(_lrow, dict):
                _rec_rows[f":{_lbl}"] = _lrow
        _auth_keys = (
            set(updates_for_sdk.keys())
            | set(temporal_updates.keys())
            | {
                "validFrom",
                "validTo",
                "startedAt",
                "endedAt",
                FROM_PRECISION_PROP,
                TO_PRECISION_PROP,
            }
        )
        _rec_target = _rec_rows.get(f":{target_layer}")
        if isinstance(_rec_target, dict):
            auth_props = dict(orig_props)
            for _ak in _auth_keys:
                auth_props.pop(_ak, None)
            auth_props.update(_rec_target)
        else:
            auth_props = orig_props
        _rec_pt = _rec_rows.get(":Point") if "Point" in labels_list else None
        pt_auth_props = _rec_pt if isinstance(_rec_pt, dict) else auth_props

        if temporal_updates:
            if "Event" in labels_list and target_layer != "Event" and _durable_labels:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Cannot edit schedule dates on a {target_layer}-backed entity "
                        "carrying a graph-only Event label because live Event dates and "
                        f"rebuilt {target_layer} dates would diverge."
                    ),
                )
            if target_is_point and "Event" in labels_list:
                if "validFrom" in temporal_updates and (
                    _valid_temporal_bound(orig_props.get("startedAt"), is_end=False)[0] is not None
                    or _valid_temporal_bound(auth_props.get("startedAt"), is_end=False)[0] is not None
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "Cannot edit validFrom on a Point-backed Event carrying "
                            "startedAt because Point revisions cannot replay Event temporal fields."
                        ),
                    )
                if "validTo" in temporal_updates and (
                    _valid_temporal_bound(orig_props.get("endedAt"), is_end=True)[0] is not None
                    or _valid_temporal_bound(auth_props.get("endedAt"), is_end=True)[0] is not None
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            "Cannot edit validTo on a Point-backed Event carrying "
                            "endedAt because Point revisions cannot replay Event temporal fields."
                        ),
                    )

            if use_event_temporal:
                if "validFrom" in temporal_updates:
                    updates_for_sdk["startedAt"] = temporal_updates["validFrom"]
                    if (
                        temporal_updates["validFrom"] is None
                        and (
                            orig_props.get("validFrom") is not None
                            or auth_props.get("validFrom") is not None
                        )
                    ):
                        updates_for_sdk["validFrom"] = None
                if "validTo" in temporal_updates:
                    updates_for_sdk["endedAt"] = temporal_updates["validTo"]
                    if (
                        temporal_updates["validTo"] is None
                        and (
                            orig_props.get("validTo") is not None
                            or auth_props.get("validTo") is not None
                        )
                    ):
                        updates_for_sdk["validTo"] = None
            else:
                updates_for_sdk |= temporal_updates

            _durable_target_row = _rec_target
            if _durable_target_row is None and sdk._hybrid_has_durable_store():
                _durable_target_row = sdk._lookup_nodes_by_label_in_record(
                    [canonical_id], labels=(target_layer,)
                ).get((target_layer, canonical_id))
            rebuilt_candidate = (
                {**_durable_target_row, **updates_for_sdk}
                if isinstance(_durable_target_row, dict)
                else {**auth_props, **updates_for_sdk}
            )
            _, reb_start_dt, _, reb_end_dt = _effective_temporal_bounds_raw(
                rebuilt_candidate, (target_layer,)
            )
            if reb_start_dt is not None and reb_end_dt is not None and reb_start_dt > reb_end_dt:
                raise ValueError("validFrom must be on or before validTo")

            live_candidate = (
                rebuilt_candidate
                if len(_canon_labels) == 1 and isinstance(_rec_target, dict)
                else {**orig_props, **updates_for_sdk}
            )
            _, live_start_dt, _, live_end_dt = _effective_temporal_bounds_raw(
                live_candidate, labels_list
            )
            if live_start_dt is not None and live_end_dt is not None and live_start_dt > live_end_dt:
                raise ValueError("validFrom must be on or before validTo")

            if "Point" in labels_list and (
                "validFrom" in updates_for_sdk or "validTo" in updates_for_sdk
            ):
                _pt_check_props = (
                    _durable_target_row
                    if target_is_point
                    and _rec_pt is None
                    and isinstance(_durable_target_row, dict)
                    else pt_auth_props
                )
                eff_vf = (
                    updates_for_sdk["validFrom"]
                    if "validFrom" in updates_for_sdk
                    else _pt_check_props.get("validFrom")
                )
                eff_vt = (
                    updates_for_sdk["validTo"]
                    if "validTo" in updates_for_sdk
                    else _pt_check_props.get("validTo")
                )
                validate_validity_window(eff_vf, eff_vt)
                validate_validity_precision(
                    eff_vf,
                    eff_vt,
                    _pt_check_props.get(FROM_PRECISION_PROP),
                    _pt_check_props.get(TO_PRECISION_PROP),
                )

        if (
            target_layer == "Point"
            and len(_canon_labels) > 1
            and _durable_labels
            and not (set(updates_for_sdk.keys()) <= _point_replayable_fields)
        ):
            _unsupported = sorted(set(updates_for_sdk.keys()) - _point_replayable_fields)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Field(s) {', '.join(_unsupported)} cannot replay against this "
                    "entity's durable Point record."
                ),
            )

        # Resolve explicit parent ids BEFORE mutating, so a 404 cannot happen
        # after the target edit has already landed.
        target_touched = any(k in updates_for_sdk for k in ("comparator", "threshold", "dwell"))
        explicit_goal: str | None = None
        explicit_ind: str | None = None
        if target_touched:
            if req.goal_id:
                explicit_goal, _ = _resolve_admitted_entity(g, visibility, req.goal_id, label="Goal")
            if req.indicator_id:
                explicit_ind, _ = _resolve_admitted_entity(g, visibility, req.indicator_id, label="Indicator")
        _snapshot_source = pt_auth_props if target_layer == "Point" else auth_props
        update_snapshot = {k: _snapshot_source.get(k) for k in updates_for_sdk}
        derived_started = False
        patch_landed = False
        try:
            patch_res = sdk._update_entity(
                canonical_id, _target_label=target_layer, **updates_for_sdk
            )
            if updates_for_sdk and not patch_res:
                raise HTTPException(
                    status_code=422,
                    detail=f"Entity update did not match a writable {target_layer} node.",
                )
            patch_landed = bool(updates_for_sdk and patch_res)
            # Snapshot the updated entity BEFORE any derived write. A history read
            # failure must roll back the patch without leaving a re-judged target;
            # once derived writes start, the target must not be rolled back under
            # a judgement computed from its new value.
            hist = entity_history_and_sources(
                sdk, canonical_id, limit=5, visibility=visibility, layer=target_layer
            )

            # Target edits trigger stale invalidation and re-judgement when goal/indicator pair is known
            judgement = None
            nodes_written = 0
            if target_touched:
                pairs: list[tuple[str | None, str | None]] = []
                if explicit_goal and explicit_ind:
                    pairs.append((explicit_goal, explicit_ind))
                else:
                    rows = g.ro_query(
                        "MATCH (g)-[rm]->(ind)-[rt]->(t {id:$tid}) "
                        "WHERE (type(rm) = 'measuredBy' OR (type(rm) = 'IMPL' AND rm.label = 'measuredBy')) "
                        "AND (type(rt) = 'hasTarget' OR (type(rt) = 'IMPL' AND rt.label = 'hasTarget')) "
                        "AND coalesce(g.is_operator, false) = false "
                        "AND coalesce(ind.is_operator, false) = false "
                        "AND coalesce(g.status, 'live') <> 'archived' "
                        "RETURN DISTINCT coalesce(g.id, g.eventId), coalesce(ind.id, ind.eventId) "
                        "UNION ALL "
                        "MATCH (g)-[rm]->(ind)-[:INPUT {idx:0}]->(op2:Point {is_operator:true})-[rt]->(t {id:$tid}) "
                        "WHERE (type(rm) = 'measuredBy' OR (type(rm) = 'IMPL' AND rm.label = 'measuredBy')) "
                        "AND coalesce(op2.label, rt.label, '') = 'hasTarget' "
                        "AND coalesce(op2.status, 'live') = 'live' AND coalesce(op2.outdated, false) = false "
                        "AND coalesce(op2.direction, rt.direction, '->') <> '-' "
                        "AND rt.idx >= 1 "
                        "AND coalesce(g.is_operator, false) = false AND coalesce(ind.is_operator, false) = false "
                        "AND coalesce(g.status, 'live') <> 'archived' "
                        "RETURN DISTINCT coalesce(g.id, g.eventId), coalesce(ind.id, ind.eventId) "
                        "UNION ALL "
                        "MATCH (g)-[:INPUT {idx:0}]->(op1:Point {is_operator:true})-[rm]->(ind)-[rt]->(t {id:$tid}) "
                        "WHERE coalesce(op1.label, rm.label, '') = 'measuredBy' "
                        "AND coalesce(op1.status, 'live') = 'live' AND coalesce(op1.outdated, false) = false "
                        "AND coalesce(op1.direction, rm.direction, '->') <> '-' "
                        "AND rm.idx >= 1 "
                        "AND (type(rt) = 'hasTarget' OR (type(rt) = 'IMPL' AND rt.label = 'hasTarget')) "
                        "AND coalesce(g.is_operator, false) = false AND coalesce(ind.is_operator, false) = false "
                        "AND coalesce(g.status, 'live') <> 'archived' "
                        "RETURN DISTINCT coalesce(g.id, g.eventId), coalesce(ind.id, ind.eventId) "
                        "UNION ALL "
                        "MATCH (g)-[:INPUT {idx:0}]->(op1:Point {is_operator:true})-[rm]->(ind)"
                        "-[:INPUT {idx:0}]->(op2:Point {is_operator:true})-[rt]->(t {id:$tid}) "
                        "WHERE coalesce(op1.label, rm.label, '') = 'measuredBy' "
                        "AND coalesce(op1.status, 'live') = 'live' AND coalesce(op1.outdated, false) = false "
                        "AND coalesce(op1.direction, rm.direction, '->') <> '-' AND rm.idx >= 1 "
                        "AND coalesce(op2.label, rt.label, '') = 'hasTarget' "
                        "AND coalesce(op2.status, 'live') = 'live' AND coalesce(op2.outdated, false) = false "
                        "AND coalesce(op2.direction, rt.direction, '->') <> '-' AND rt.idx >= 1 "
                        "AND coalesce(g.is_operator, false) = false AND coalesce(ind.is_operator, false) = false "
                        "AND coalesce(g.status, 'live') <> 'archived' "
                        "RETURN DISTINCT coalesce(g.id, g.eventId), coalesce(ind.id, ind.eventId)",
                        params={"tid": canonical_id},
                    ).result_set
                    for row_goal, row_ind in rows:
                        gid = explicit_goal or (row_goal if row_goal and _admit_node(visibility, row_goal) else None)
                        iid = explicit_ind or (row_ind if row_ind and _admit_node(visibility, row_ind) else None)
                        if (gid or iid) and (gid, iid) not in pairs:
                            pairs.append((gid, iid))
                    if not pairs and (explicit_goal or explicit_ind):
                        pairs.append((explicit_goal, explicit_ind))
                comp_val = str(updates_for_sdk.get("comparator") or orig_props.get("comparator") or "<=")
                thr_val = float(
                    updates_for_sdk.get("threshold")
                    if "threshold" in updates_for_sdk
                    else orig_props.get("threshold", 0.0)
                )
                dwell_val = int(
                    updates_for_sdk.get("dwell")
                    if "dwell" in updates_for_sdk
                    else orig_props.get("dwell", 1)
                )
                prepared_judgements: dict[tuple[str, str], tuple[Any, Any]] = {}
                for pair_goal, pair_ind in pairs:
                    if pair_goal and pair_ind:
                        target_obj = goal_judgement.Target(
                            target_id=canonical_id,
                            comparator=goal_judgement.canonical_comparator(comp_val),
                            threshold=thr_val,
                            dwell=dwell_val,
                        )
                        prepared = _prepare_visible_judgement(
                            sdk,
                            goal_id=pair_goal,
                            indicator_id=pair_ind,
                            target=target_obj,
                            visibility=visibility,
                        )
                        if prepared is not None:
                            prepared_judgements[(pair_goal, pair_ind)] = (target_obj, prepared)

                # All read/validation work is done: derived writes begin here.
                derived_started = True
                if not pairs:
                    derived_invalidation.invalidate_stale(
                        sdk, goal_id=explicit_goal, indicator_id=explicit_ind, target_id=canonical_id,
                        admit_node=_visibility_admitter(visibility),
                    )
                for pair_goal, pair_ind in pairs:
                    derived_invalidation.invalidate_stale(
                        sdk, goal_id=pair_goal, indicator_id=pair_ind, target_id=canonical_id,
                        admit_node=_visibility_admitter(visibility),
                    )
                    prepared_pair = prepared_judgements.get((pair_goal, pair_ind))
                    if prepared_pair is None:
                        continue
                    target_obj, prepared = prepared_pair
                    result = _record_visible_judgement(
                        sdk,
                        goal_id=pair_goal,
                        indicator_id=pair_ind,
                        target=target_obj,
                        judgement=prepared,
                        visibility=visibility,
                    )
                    if result is not None:
                        nodes_written += _judgement_nodes_written(result)
                        if judgement is None:
                            judgement = result

            return (
                {
                    "entity": hist["entity"],
                    "judgement": _strip_denied_ids(judgement, visibility),
                    "workspace_url": build_workspace_url(
                        "entity", canonical_id, graph_id=scoped_org.get("graph_id"), hosted=True
                    ),
                },
                nodes_written,
                "entity",
                canonical_id,
                {"fields": sorted(updates_for_sdk.keys())},
            )
        except Exception:
            if patch_landed and not derived_started:
                try:
                    sdk._update_entity(canonical_id, _target_label=target_layer, **update_snapshot)
                except Exception:
                    logger.warning("failed to restore patched fields for %s", canonical_id)
            elif not patch_landed:
                logger.debug("skipping rollback for %s because patch did not land", canonical_id)
            else:
                logger.warning(
                    "leaving patched fields on %s after derived-state write failure so "
                    "the target does not revert underneath a new judgement",
                    canonical_id,
                )
            raise

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_patch", check_limit=True)


@router.post("/sense-making/entities/{entity_id:path}/promote")
async def post_promote_entity(
    entity_id: str,
    request: Request,
    req: PromoteEntityRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "sense_making.entity_promote", graph_id=(req.graph_id if req else None) or graph_id
    )

    def _do(sdk):
        g = sdk._get_proj().g
        canonical_id, labels_list, _props, matched_gid, target_layer = (
            _resolve_unique_writable_entity(
                g,
                visibility,
                entity_id,
                layer=req.layer if req else None,
                label="Entity",
                sdk=sdk,
            )
        )
        nodes_written = 0
        if "Point" in labels_list:
            point_gids = _sdk_write_match_gids(g, "Point", canonical_id)
            if not point_gids:
                raise HTTPException(
                    status_code=422,
                    detail=f"Entity {entity_id!r} lacks a canonical writable Point identifier.",
                )
            if point_gids != {matched_gid}:
                raise HTTPException(
                    status_code=409,
                    detail="Ambiguous entity ID matches additional Point nodes.",
                )
            res = sdk._promote_point(canonical_id)
            if res.get("blocked"):
                status_code = 409 if res.get("reason") == "batch_quarantined" else 422
                raise HTTPException(status_code=status_code, detail={"error_code": "PROMOTE_BLOCKED", **res})
            status_val = res.get("status", "live")
            nodes_written = len(res.get("operator_nodes_promoted") or []) if isinstance(res, Mapping) else 0
        else:
            res = sdk._update_entity(
                canonical_id, _target_label=target_layer, status="live"
            )
            if not res:
                raise HTTPException(
                    status_code=422,
                    detail=f"Entity promote did not match a writable {target_layer} node.",
                )
            status_val = "live"
        return (
            {"entity_id": canonical_id, "status": status_val, "result": _strip_denied_ids(res, visibility)},
            nodes_written,
            "entity",
            canonical_id,
            None,
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_promote", check_limit=True)


@router.post("/sense-making/entities/{entity_id:path}/retract")
async def post_retract_entity(
    entity_id: str,
    request: Request,
    req: RetractEntityRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "delete", "sense_making.entity_retract", graph_id=(req.graph_id if req else None) or graph_id
    )

    def _do(sdk):
        g = sdk._get_proj().g
        canonical_id, labels_list, props, matched_gid, target_layer = (
            _resolve_unique_writable_entity(
                g,
                visibility,
                entity_id,
                layer=req.layer if req else None,
                label="Entity",
                sdk=sdk,
            )
        )
        raw_kind = str(props.get("objectKind") or props.get("subjectKind") or props.get("pointKind") or "")
        reg = _safe_registry()
        goal_kinds = set(reg.read_filter_kinds("goal")) if reg is not None else {"goal", "core:goal"}
        has_live_goal_state = props.get("goalState") not in (None, "", "abandoned", "superseded")
        is_goal_obj = (
            ("Object" in labels_list or "Subject" in labels_list)
            and (
                raw_kind in goal_kinds
                or f"core:{raw_kind}" in goal_kinds
                or has_live_goal_state
            )
        )

        if is_goal_obj:
            # #13035 atomic goal coherence: archive & mark abandoned in one call
            res = sdk._update_entity(
                canonical_id,
                _target_label=target_layer,
                status="archived",
                goalState="abandoned",
                _delete_action=True,
            )
            if not res:
                raise HTTPException(
                    status_code=422,
                    detail=f"Entity retract did not match a writable {target_layer} node.",
                )
            derived_invalidation.invalidate_stale(
                sdk, goal_id=canonical_id, admit_node=_visibility_admitter(visibility)
            )
            return (
                {"entity_id": canonical_id, "status": "archived", "goal_state": "abandoned"},
                0,
                "goal",
                canonical_id,
                {"reason": req.reason if req else None},
            )
        if "Point" in labels_list:
            point_gids = _sdk_write_match_gids(g, "Point", canonical_id)
            if not point_gids:
                raise HTTPException(
                    status_code=422,
                    detail=f"Entity {entity_id!r} lacks a canonical writable Point identifier.",
                )
            if point_gids != {matched_gid}:
                raise HTTPException(
                    status_code=409,
                    detail="Ambiguous entity ID matches additional Point nodes.",
                )
            now_iso = datetime.now(UTC).isoformat()
            sdk.update_knowledge(canonical_id, valid_until=now_iso)
            return (
                {"entity_id": canonical_id, "status": "retracted", "valid_until": now_iso},
                0,
                "point",
                canonical_id,
                {"reason": req.reason if req else None},
            )

        res = sdk._update_entity(
            canonical_id, _target_label=target_layer, status="archived",
            _delete_action=True,
        )
        if not res:
            raise HTTPException(
                status_code=422,
                detail=f"Entity retract did not match a writable {target_layer} node.",
            )
        # `live_judgements` ANDs every dimension it is given, so one id in all
        # three fields matches no judgement; scope the sweep per dimension
        # instead so an archived indicator/target retires the derived state it
        # was part of.
        for dimension in ("goal_id", "indicator_id", "target_id"):
            derived_invalidation.invalidate_stale(
                sdk, admit_node=_visibility_admitter(visibility), **{dimension: canonical_id}
            )
        return (
            {"entity_id": canonical_id, "status": "archived", "goal_state": None},
            0,
            "entity",
            canonical_id,
            {"reason": req.reason if req else None},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_retract")


def _assert_operator_endpoints_visible(
    g: Any, visibility: ReadVisibilityPolicy | None, operator_id: str
) -> None:
    """Fail closed when an operator touches a denied endpoint or mitigation."""
    if visibility is None:
        return
    rows = g.ro_query(
        "MATCH (n)-[r]-(op:Point {id:$id}) "
        "WHERE type(r) IN ['INPUT','IMPL','NAND','coherence','composedOf',"
        "'decomposesInto','contains','wraps','mitigated_by'] "
        "RETURN DISTINCT coalesce(n.id, n.eventId, n.url) AS nid",
        params={"id": operator_id},
    ).result_set
    for row in rows:
        nid = row[0] if row else None
        if nid and not _admit_node(visibility, str(nid)):
            raise SenseMakingNotFoundError("Operator endpoint not accessible")


@router.api_route("/operators/{operator_id}", methods=["DELETE"])
async def delete_operator_endpoint(
    operator_id: str,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "delete", "operators.delete", graph_id=graph_id
    )

    def _do(sdk):
        if not _admit_node(visibility, operator_id):
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        rows = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {id:$id}) WHERE coalesce(op.is_operator, false) = true RETURN op.id LIMIT 1",
            params={"id": operator_id},
        ).result_set
        if not rows:
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        _assert_operator_endpoints_visible(sdk._get_proj().g, visibility, operator_id)
        deleted = bool(sdk._delete(operator_id))
        return {"operator_id": operator_id, "deleted": deleted}, 0, "operator", operator_id, None

    return await _run_write(request, scoped_org, _do, op="sense_making.operator_delete")


@router.post("/operators/{operator_id}/adjust")
async def post_operator_adjust(
    operator_id: str,
    req: OperatorAdjustRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "operators.adjust", graph_id=req.graph_id or graph_id
    )
    has_mit = any(x is not None for x in (req.reason, req.charge, req.magnitude, req.credibility))
    has_ann = any(x is not None for x in (req.bias, req.precision, req.consistency, req.directness))
    if has_mit and has_ann:
        raise HTTPException(status_code=422, detail="Supply either mitigation fields or annotator dimensions, not both.")
    if not has_mit and not has_ann:
        raise HTTPException(status_code=422, detail="Supply mitigation reason or annotator dimensions.")
    if has_mit:
        if req.charge == "increase" and req.magnitude == "decisive":
            raise HTTPException(
                status_code=422,
                detail="Combining increase charge with decisive magnitude is not permitted on MITIGATION_MODULATOR_LADDER.",
            )
        if req.magnitude and req.magnitude not in MITIGATION_MODULATOR_LADDER:
            raise HTTPException(status_code=422, detail=f"Invalid magnitude: {req.magnitude!r}")
        if not (req.reason or "").strip():
            raise HTTPException(status_code=422, detail="Mitigation reason must be non-empty.")

    def _do(sdk):
        if not _admit_node(visibility, operator_id):
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        _assert_operator_endpoints_visible(sdk._get_proj().g, visibility, operator_id)
        nodes_written = 0
        if has_mit:
            had_mitigation = bool(sdk._probe_existing_mitigation(sdk._get_proj(), operator_id))
            mid = _active_mitigation_id(sdk, operator_id)
            if mid and not _admit_node(visibility, mid):
                raise SenseMakingNotFoundError("Mitigation not accessible")
            existing_terms: dict[str, Any] = {}
            if req.charge is None or req.magnitude is None:
                existing_terms = _existing_mitigation_terms(sdk, operator_id, visibility=visibility)
            eff_charge = req.charge if req.charge is not None else existing_terms.get("charge")
            eff_magnitude = req.magnitude if req.magnitude is not None else existing_terms.get("magnitude")
            mit_kw: dict[str, Any] = {"credibility": req.credibility}
            if eff_charge is not None or eff_magnitude is not None:
                mit_kw["charge"] = eff_charge
                mit_kw["magnitude"] = eff_magnitude
            elif existing_terms.get("strength") is not None:
                mit_kw["strength"] = existing_terms["strength"]
            res = sdk._mitigate_operator(
                operator_id,
                str(req.reason).strip(),
                **mit_kw,
            )
            nodes_written = 0 if had_mitigation else 1
        else:
            point = sdk._get_point(operator_id)
            if not point or not point.get("id"):
                rec_op = sdk._lookup_nodes_in_record([operator_id], labels=("Point",)).get(operator_id)
                if rec_op is not None:
                    point = rec_op[1]
            if not point:
                raise SenseMakingNotFoundError(f"Operator {operator_id!r} not found")
            if not point.get("id"):
                raise ValueError(
                    f"Operator {operator_id!r} could not be read back; refusing partial annotation."
                )
            req_vals = {
                "bias": (req.bias, point.get("annotator_bias")),
                "precision": (req.precision, point.get("annotator_precision")),
                "consistency": (req.consistency, point.get("annotator_consistency")),
                "directness": (req.directness, point.get("annotator_directness")),
            }
            resolved_terms = {
                term: (new_v if new_v is not None else (ANNOTATION_TERM_NEUTRAL if cur_v is None else cur_v))
                for term, (new_v, cur_v) in req_vals.items()
            }
            res = sdk._annotate_operator(
                operator_id,
                bias=resolved_terms["bias"],
                precision=resolved_terms["precision"],
                consistency=resolved_terms["consistency"],
                directness=resolved_terms["directness"],
            )
        return {"operator_id": operator_id, "result": res}, nodes_written, "operator", operator_id, None

    return await _run_write(request, scoped_org, _do, op="sense_making.operator_adjust", check_limit=True)


@router.post("/relations/mitigate")
async def post_relations_mitigate(
    req: MitigateRelationRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "relations.mitigate", graph_id=req.graph_id or graph_id
    )
    reason_clean = (req.reason or "").strip()
    if not reason_clean:
        raise HTTPException(status_code=422, detail="Mitigation reason must be non-empty.")
    if req.label is not None:
        label_refusal = bare_edge_refusal(req.label)
        if label_refusal is not None:
            raise HTTPException(status_code=422, detail=label_refusal)
    if req.charge == "increase" and req.magnitude == "decisive":
        raise HTTPException(
            status_code=422,
            detail="Combining increase charge with decisive magnitude is not permitted on MITIGATION_MODULATOR_LADDER.",
        )
    if req.charge is not None and req.charge not in ("decrease", "increase"):
        raise HTTPException(status_code=422, detail=f"Invalid charge: {req.charge!r}")
    if req.magnitude is not None and req.magnitude not in MITIGATION_MODULATOR_LADDER:
        raise HTTPException(status_code=422, detail=f"Invalid magnitude: {req.magnitude!r}")
    if req.strength is not None and (req.charge is not None or req.magnitude is not None):
        raise HTTPException(
            status_code=422,
            detail="Supply either strength or charge/magnitude, not both.",
        )
    if req.magnitude is not None:
        charge_val = req.charge or "decrease"
        try:
            mitigation_multiplier(charge_val, req.magnitude)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if req.strength is not None and not (0.0 <= req.strength <= 1.0):
        raise HTTPException(status_code=422, detail="strength must be in [0, 1]")
    if req.credibility is not None:
        from tortoise.source_credibility import credibility_prior

        if credibility_prior(req.credibility) is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Unknown credibility {req.credibility!r}. Ladder words: "
                    "gold / high / medium / low / unverified (or T0-T4 / numeric forms)."
                ),
            )

    def _do(sdk):
        g = sdk._get_proj().g
        source_id, _ = _resolve_admitted_entity(g, visibility, req.source_id, label="Source entity")
        target_id, _ = _resolve_admitted_entity(g, visibility, req.target_id, label="Target entity")

        def _canonical_mitigate_label(raw: Any) -> str | None:
            if raw is None:
                return None
            text = _canonical_label_for_direction(raw)
            if text == "":
                return ""
            if sdk._is_serves_operator(text, None):
                return "serves"
            return text

        from .pack_registry import SEMANTICS_DIRECTIONS, SEMANTICS_MECHANISMS

        def _is_neutral_declared_label(raw: Any) -> bool:
            decl_dir = _label_direction(raw)
            return decl_dir is not None and not any(live.direction_flows(decl_dir))

        # 1. Inspect existing direct edge only when the caller is NOT binding to
        #    an explicit `operator_id`, so explicit IDs never neutralize an
        #    unrelated direct edge. `coherence` has no bare edge type.
        if req.operator_id is None and req.mechanism in ("IMPL", "NAND"):
            active_direct_rows = g.ro_query(
                f"MATCH (s)-[r:{req.mechanism}]->(t) "
                "WHERE coalesce(s.id, s.eventId) = $sid AND coalesce(t.id, t.eventId) = $tid "
                "AND coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
                "AND coalesce(r.direction, '->') <> '-' "
                "RETURN r.direction, r.label LIMIT 1",
                params={"sid": source_id, "tid": target_id},
            ).result_set
        else:
            active_direct_rows = []
        # The direct edge's own predicate label IS what the read projections key
        # on (`coalesce(op.label, r.label, op.op_type, type(r))`): promoting it
        # without that label turns an `addresses` link into a bare `IMPL`, which
        # the goal cascade then skips — the initiative disappears. Keep the
        # caller's label when given, else the superseded edge's own.
        existing_label = active_direct_rows[0][1] if active_direct_rows else None
        existing_label_canon = (
            _canonical_mitigate_label(existing_label) if existing_label is not None else None
        )
        op_label = (
            _canonical_mitigate_label(req.label)
            if req.label is not None
            else existing_label_canon
        )
        should_neutralize_direct = bool(active_direct_rows) and (
            req.label is None or (existing_label_canon or "") == op_label
        )

        # 2. Resolve or mint the carrying operator preserving direction via create_kwargs.
        #    When the caller names `operator_id`, bind directly to that operator after
        #    verifying visibility, endpoints, mechanism, and (when supplied) label so
        #    multi-label bridges can never silently mutate the wrong scope. A multi-target
        #    operator also claims other pairs, so it is not a pair-scoped bridge — fall
        #    through to the pair-scoped resolve/create path instead of mutating it.
        explicit_bind = False
        shared_scope_note: str | None = None
        stored_dir_fallback: str | None = None
        if req.operator_id is not None:
            req_op_id = req.operator_id.strip()
            if not req_op_id:
                raise ValueError("operator_id must be non-empty")
            if not _admit_node(visibility, req_op_id):
                raise SenseMakingNotFoundError(f"Operator not found: {req_op_id!r}")
            op_rows = g.ro_query(
                "MATCH (op:Point {id:$oid}) WHERE coalesce(op.is_operator, false) = true "
                "RETURN op.op_type, coalesce(op.label, ''), op.direction LIMIT 1",
                params={"oid": req_op_id},
            ).result_set
            if not op_rows:
                raise SenseMakingNotFoundError(f"Operator not found: {req_op_id!r}")
            _assert_operator_endpoints_visible(g, visibility, req_op_id)
            stored_op_type, stored_label, stored_dir = op_rows[0]
            pair_rows = g.ro_query(
                "MATCH (s)-[ri:INPUT]->(op:Point {id:$oid})-[ro]->(t) "
                "WHERE coalesce(s.id, s.eventId) = $sid AND coalesce(t.id, t.eventId) = $tid "
                "AND ri.idx = 0 AND ro.idx > 0 RETURN count(op)",
                params={"oid": req_op_id, "sid": source_id, "tid": target_id},
            ).result_set
            if not pair_rows or int(pair_rows[0][0]) == 0:
                raise ValueError(
                    f"Operator {req_op_id!r} does not link source {source_id!r} to target {target_id!r}."
                )
            if stored_op_type != req.mechanism:
                raise ValueError(
                    f"Operator {req_op_id!r} has mechanism {stored_op_type!r}, expected {req.mechanism!r}."
                )
            if req.label is not None and (stored_label or "") != op_label:
                raise ValueError(
                    f"Operator {req_op_id!r} has label {stored_label!r}, expected {op_label!r}."
                )
            if not any(live.direction_flows(stored_dir)):
                raise ValueError(
                    f"Operator {req_op_id!r} has neutral direction '-' and does not propagate confidence; it cannot be mitigated."
                )
            if _is_neutral_declared_label(stored_label) or _is_neutral_declared_label(op_label):
                raise ValueError(
                    f"Operator {req_op_id!r} carries neutral predicate {stored_label or op_label!r} and cannot be mitigated."
                )
            target_count_rows = g.ro_query(
                "MATCH (op:Point {id:$oid})-[ro]->() WHERE ro.idx > 0 RETURN count(ro)",
                params={"oid": req_op_id},
            ).result_set
            target_count = int(target_count_rows[0][0]) if target_count_rows else 0
            if target_count == 1:
                op_id, reused, err = req_op_id, True, None
                explicit_bind = True
            else:
                shared_scope_note = (
                    f"Operator {req_op_id!r} connects {target_count} targets and "
                    "also claims other pairs; a single-pair bridge is used instead."
                )
                # Always bind op_label (including "" for unlabelled operators) so
                # fallthrough never hijacks a labelled single-pair sibling.
                if op_label is None:
                    op_label = _canonical_mitigate_label(stored_label)
                stored_dir_fallback = live.canonical_direction(stored_dir)
        if not explicit_bind:
            if req.operator_id is None and req.label is None:
                all_matches = decide_wiring.find_operators(
                    sdk._get_proj(), req.mechanism, source_id, target_id, None, any_label=True
                )
                if visibility is not None and any(
                    not _admit_node(visibility, row.get("id")) for row in all_matches
                ):
                    raise SenseMakingNotFoundError("Operator not accessible")
                single_matches = decide_wiring.single_pair(all_matches)
                distinct_labels = {r["label"] for r in single_matches}
                if active_direct_rows:
                    distinct_labels.add(existing_label_canon or "")
                if len(distinct_labels) > 1:
                    raise ValueError(
                        "Multiple relationships with distinct labels exist on this pair; "
                        "pass operator_id or label to disambiguate."
                    )

            if _is_neutral_declared_label(op_label):
                raise ValueError(
                    f"Relationship {op_label!r} has neutral direction '-' and does not propagate confidence; it cannot be mitigated."
                )

            # Never pass `sdk._canonical_direction("coherence", None)` in `create_kwargs`
            # unconditionally: only supply canonical direction/semantics when `op_label`
            # declares them so existing `->` / `<-` coherence operators stay intact with
            # no spurious direction warning.
            if req.mechanism == "coherence":
                if op_label:
                    coh_sem = op_label if SEMANTICS_MECHANISMS.get(op_label) == "coherence" else None
                    coh_dir = _declared_direction_for(op_label) or (
                        SEMANTICS_DIRECTIONS.get(coh_sem) if coh_sem else None
                    )
                    create_kwargs: dict[str, Any] = {}
                    if coh_sem and (
                        stored_dir_fallback is None
                        or stored_dir_fallback == SEMANTICS_DIRECTIONS.get(coh_sem)
                    ):
                        # Let sdk._create_operator derive direction from semantics so
                        # direction_basis records "semantics" (not "explicit").
                        create_kwargs["semantics"] = coh_sem
                    elif stored_dir_fallback:
                        create_kwargs["direction"] = stored_dir_fallback
                    elif coh_dir:
                        create_kwargs["direction"] = coh_dir
                else:
                    create_kwargs = (
                        {"direction": stored_dir_fallback} if stored_dir_fallback else {}
                    )
            else:
                raw_orig_dir = (
                    active_direct_rows[0][0] if should_neutralize_direct else stored_dir_fallback
                )
                orig_dir = sdk._canonical_direction(
                    req.mechanism,
                    live.canonical_direction(raw_orig_dir),
                )
                create_kwargs = {"direction": orig_dir}

            requested_dir = create_kwargs.get("direction")
            if requested_dir is not None and not any(live.direction_flows(requested_dir)):
                raise ValueError(
                    f"Relationship {op_label!r} has neutral direction '-' and does not propagate confidence; it cannot be mitigated."
                )

            # With no explicit label, reuse the unique single-pair operator on the
            # triple regardless of the label it was filed under (never mint a twin).
            op_id, reused, err = decide_wiring.resolve_or_create_operator(
                sdk,
                sdk._get_proj(),
                req.mechanism,
                source_id,
                target_id,
                op_label,
                {},
                any_label=op_label is None,
                create_kwargs=create_kwargs,
                admit_node=_visibility_admitter(visibility),
            )
            if shared_scope_note:
                err = f"{err} {shared_scope_note}" if err else shared_scope_note
        if not op_id:
            raise ValueError(err or "Could not resolve or create carrying operator")
        if reused and not _admit_node(visibility, op_id):
            raise SenseMakingNotFoundError("Operator not accessible")
        if not explicit_bind:
            resolved_rows = g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.direction, coalesce(op.label, '') LIMIT 1",
                params={"oid": op_id},
            ).result_set
            resolved_dir = resolved_rows[0][0] if resolved_rows else None
            resolved_label = resolved_rows[0][1] if resolved_rows else ""
            if not any(live.direction_flows(resolved_dir)) or _is_neutral_declared_label(resolved_label):
                if not reused:
                    try:
                        sdk.delete_knowledge(op_id)
                    except Exception:
                        logger.warning("failed to roll back newly minted neutral operator %s", op_id)
                raise ValueError(
                    f"Operator {op_id!r} has neutral direction '-' or neutral predicate {resolved_label!r} and cannot be mitigated."
                )
        mit_kw: dict[str, Any] = {}
        if req.charge is not None:
            mit_kw["charge"] = req.charge
        if req.magnitude is not None:
            mit_kw["magnitude"] = req.magnitude
        if req.credibility is not None:
            mit_kw["credibility"] = req.credibility
        if req.strength is not None:
            mit_kw["strength"] = req.strength
        mid = _active_mitigation_id(sdk, op_id)
        if mid and not _admit_node(visibility, mid):
            raise SenseMakingNotFoundError("Mitigation not accessible")
        if req.charge is None and req.magnitude is None and req.strength is None:
            mit_kw |= _existing_mitigation_terms(sdk, op_id, visibility=visibility)
        elif req.strength is None and (req.charge is None or req.magnitude is None):
            existing_terms = _existing_mitigation_terms(sdk, op_id, visibility=visibility)
            if req.charge is None and existing_terms.get("charge"):
                mit_kw["charge"] = existing_terms["charge"]
            if req.magnitude is None and existing_terms.get("magnitude"):
                mit_kw["magnitude"] = existing_terms["magnitude"]
        had_mitigation = bool(sdk._probe_existing_mitigation(sdk._get_proj(), op_id))
        new_node_ids: list[str] = []
        if not reused:
            new_node_ids.append(op_id)
        try:
            mit = sdk._mitigate_operator(
                op_id,
                reason_clean,
                **mit_kw,
            )
            mit_id = mit.get("id") if isinstance(mit, Mapping) else None
            if not had_mitigation and mit_id:
                new_node_ids.append(str(mit_id))
            # 3. Only after operator + mitigation succeed neutralize the superseded
            #    direct edge — a refused mitigation or explicit operator_id /
            #    mismatched label must not destroy an unrelated direct edge.
            if should_neutralize_direct:
                _link_with_visibility(sdk, visibility, req.mechanism, source_id, target_id, operator=False, direction="-")
        except Exception:
            for nid in reversed(new_node_ids):
                try:
                    sdk.delete_knowledge(nid)
                except Exception:
                    logger.warning("failed to roll back newly minted node %s", nid)
            raise
        created_flag = not bool(reused)
        nodes_written = (0 if reused else 1) + (0 if had_mitigation else 1)
        return (
            {
                "operator_id": op_id,
                "operator_created": created_flag,
                "mitigation": mit,
                "note": err,
            },
            nodes_written,
            "operator",
            op_id,
            {"source_id": source_id, "target_id": target_id},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.relations_mitigate", check_limit=True)


@router.post("/decisions/{decision_id}/select")
async def post_decision_select(
    decision_id: str,
    req: DecisionSelectRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "decisions.select", graph_id=req.graph_id or graph_id
    )

    def _do(sdk):
        g = sdk._get_proj().g
        resolved_did, _ = _resolve_admitted_entity(g, visibility, decision_id, label="Decision")
        _assert_decision_event_target(g, visibility, resolved_did)
        resolved_option_id, _ = _resolve_admitted_entity(g, visibility, req.option_id, label="Option")

        res = _link_with_visibility(sdk, visibility, decide_wiring.SELECTION_PREDICATE, resolved_option_id, resolved_did)
        close_written = _close_written_count(res.get("close_readings") if isinstance(res, Mapping) else None)
        return (
            {
                "decision_id": resolved_did,
                "option_id": resolved_option_id,
                "predicate": decide_wiring.SELECTION_PREDICATE,
                "result": _filter_nudges_result(res, visibility),
            },
            close_written,
            "decision",
            resolved_did,
            {"option_id": resolved_option_id},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.decision_select", check_limit=True)


@router.post("/decisions/{decision_id}/promote-option")
async def post_promote_decision_option(
    decision_id: str,
    req: PromoteOptionRequest,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "decisions.promote_option", graph_id=req.graph_id or graph_id
    )

    def _do(sdk):
        g = sdk._get_proj().g
        resolved_did, _ = _resolve_admitted_entity(g, visibility, decision_id, label="Decision")
        _assert_decision_event_target(g, visibility, resolved_did)
        option_id, _ = _resolve_admitted_entity(g, visibility, req.option_id, label="Option")
        goal_id = None
        if req.goal_id:
            goal_id, _ = _resolve_admitted_entity(g, visibility, req.goal_id, label="Goal")

        try:
            promoted = decide_wiring.promote_decision_option(
                sdk,
                resolved_did,
                option_id,
                goal_id=goal_id,
                title=req.title,
                kind=req.kind,
                visibility=visibility,
            )
        except decide_wiring.DecisionPromotionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        initiative_id = promoted["initiative_id"]
        link_res = promoted.get("selection_result")
        close_written = _close_written_count(link_res.get("close_readings") if isinstance(link_res, Mapping) else None)
        target_route_kind: Literal["goals", "work"] = "goals" if goal_id else "work"
        target_route_id = goal_id or initiative_id
        return (
            {
                "initiative_id": initiative_id,
                "decision_id": resolved_did,
                "goal_id": goal_id,
                "workspace_url": build_workspace_url(
                    target_route_kind, target_route_id, graph_id=scoped_org.get("graph_id"), hosted=True
                ),
            },
            int(promoted.get("created_nodes") or 0) + close_written,
            "initiative",
            initiative_id,
            {"decision_id": resolved_did, "goal_id": goal_id},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.promote_option",
        check_limit=True,
        approved_kinds=[req.kind],
    )


class SupersessionActionRequest(BaseModel):
    old_id: str | None = Field(default=None, max_length=256)
    new_id: str | None = Field(default=None, max_length=256)
    reason: str | None = Field(default=None, max_length=1000)
    graph_id: str | None = None


def _require_promote_capability(
    scoped_org: Mapping[str, Any],
    base_capabilities: Mapping[str, bool],
    entity_id: str,
) -> dict[str, bool]:
    item_caps = resolve_item_capabilities(
        entity_id,
        can_write=bool(base_capabilities.get("can_write")),
        promotion_policy=_resolve_promotion_authority(scoped_org),
        write_authority_policy=_resolve_write_authority(scoped_org),
    )
    if not item_caps["can_promote"]:
        raise HTTPException(
            status_code=403,
            detail={
                "error_code": "INSUFFICIENT_PROMOTION_AUTHORITY",
                "message": "Caller lacks promotion authority to lock in, reject, or restore supersessions for this entity.",
                "entity_id": entity_id,
            },
        )
    return item_caps


def _resolve_admitted_supersession_target(
    proj: Any,
    visibility: ReadVisibilityPolicy | None,
    raw_identifier: str,
    *,
    explicit_old_id: str | None = None,
    explicit_new_id: str | None = None,
):
    """Resolve and admit a supersession predecessor without leaking hidden canonical IDs."""
    from .probabilistic_supersession import resolve_transition_target

    try:
        target = resolve_transition_target(
            proj,
            raw_identifier,
            explicit_old_id=explicit_old_id,
            explicit_new_id=explicit_new_id,
        )
    except ValueError:
        raise SenseMakingNotFoundError(f"Entity not found: {raw_identifier!r}") from None
    if not _admit_node(visibility, target.old_id):
        raise SenseMakingNotFoundError(f"Entity not found: {raw_identifier!r}")
    try:
        canonical_old, _ = _resolve_admitted_entity(
            proj.g, visibility, target.old_id, label="Entity"
        )
    except SenseMakingNotFoundError:
        raise SenseMakingNotFoundError(f"Entity not found: {raw_identifier!r}") from None
    if canonical_old != target.old_id:
        raise SenseMakingNotFoundError(f"Entity not found: {raw_identifier!r}")
    return target


@router.post("/sense-making/supersessions/{transition_id}/approve")
async def post_approve_supersession(
    transition_id: str,
    request: Request,
    req: SupersessionActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Authorized Approve & Lock In for a contested supersession (#16672)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.supersession_approve",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .probabilistic_supersession import (
            _canonical_node_id,
            approve_and_lock_in_supersession,
        )

        proj = sdk._get_proj()
        target = _resolve_admitted_supersession_target(
            proj,
            visibility,
            transition_id,
            explicit_old_id=(req.old_id if req else None),
            explicit_new_id=(req.new_id if req else None),
        )
        canonical_old = target.old_id
        old_props = dict(target.old_props or {})
        current_cand_raw = str(old_props.get("supersessionCandidateId") or "").strip()
        current_cand = _canonical_node_id(proj, current_cand_raw) if current_cand_raw else None
        if (target.new_id and not _admit_node(visibility, target.new_id)) or (
            current_cand and not _admit_node(visibility, current_cand)
        ):
            raise SenseMakingNotFoundError(f"Entity not found: {transition_id!r}")
        target_new = target.new_id
        if target_new:
            target_new = _canonical_node_id(proj, target_new)
            if not _admit_node(visibility, target_new):
                raise SenseMakingNotFoundError(f"Entity not found: {transition_id!r}")
        item_caps = _require_promote_capability(scoped_org, capabilities, canonical_old)
        from .reconciliation_actions import capture_contest, contest_receipt

        context = getattr(request.state, "verdict_context", None)
        if context:
            before = capture_contest(sdk, canonical_old, context.item["new_id"], visibility=visibility)
        try:
            res = approve_and_lock_in_supersession(
                sdk,
                canonical_old,
                new_id=target_new,
                actor_id=scoped_org.get("actor_user_id"),
                reason=req.reason if req else None,
                visibility=visibility,
                resolved=target,
            )
        except ValueError as exc:
            msg_low = str(exc).lower()
            if "already terminal" in msg_low:
                raise HTTPException(
                    status_code=409,
                    detail="Only an active item can be superseded; restore it first",
                ) from exc
            if "does not match the current candidate" in msg_low:
                raise HTTPException(
                    status_code=409,
                    detail="The requested successor is not the current supersession candidate",
                ) from exc
            raise
        if context:
            context.receipt = contest_receipt(sdk, before, res)
        ws_url = build_workspace_url(
            "entity",
            canonical_old,
            graph_id=scoped_org.get("graph_id"),
            drawer="supersession",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            0,
            "supersession",
            canonical_old,
            {"new_id": target_new},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.supersession_approve", check_limit=True
    )


@router.post("/sense-making/supersessions/{transition_id}/reject")
async def post_reject_supersession(
    transition_id: str,
    request: Request,
    req: SupersessionActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Authorized Keep Previous / Reject for a contested supersession (#16672)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.supersession_reject",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .probabilistic_supersession import (
            _canonical_node_id,
            reject_supersession_challenge,
        )

        proj = sdk._get_proj()
        target = _resolve_admitted_supersession_target(
            proj,
            visibility,
            transition_id,
            explicit_old_id=(req.old_id if req else None),
            explicit_new_id=(req.new_id if req else None),
        )
        canonical_old = target.old_id
        old_props = dict(target.old_props or {})
        current_cand_raw = str(old_props.get("supersessionCandidateId") or "").strip()
        current_cand = _canonical_node_id(proj, current_cand_raw) if current_cand_raw else None
        if (target.new_id and not _admit_node(visibility, target.new_id)) or (
            current_cand and not _admit_node(visibility, current_cand)
        ):
            raise SenseMakingNotFoundError(f"Entity not found: {transition_id!r}")
        item_caps = _require_promote_capability(scoped_org, capabilities, canonical_old)
        from .reconciliation_actions import capture_contest, contest_receipt

        context = getattr(request.state, "verdict_context", None)
        if context:
            before = capture_contest(sdk, canonical_old, context.item["new_id"], visibility=visibility)
        try:
            res = reject_supersession_challenge(
                sdk,
                canonical_old,
                actor_id=scoped_org.get("actor_user_id"),
                reason=req.reason if req else None,
                resolved=target,
            )
        except ValueError as exc:
            if "no pending supersession challenge" in str(exc).lower():
                raise HTTPException(
                    status_code=409,
                    detail="Only a pending supersession challenge can be rejected",
                ) from exc
            raise
        if context:
            context.receipt = contest_receipt(sdk, before, res)
        ws_url = build_workspace_url(
            "entity",
            canonical_old,
            graph_id=scoped_org.get("graph_id"),
            drawer="supersession",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            0,
            "supersession",
            canonical_old,
            {"new_id": target.new_id},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.supersession_reject", check_limit=True
    )


@router.post("/sense-making/supersessions/{entity_id}/restore")
async def post_restore_supersession(
    entity_id: str,
    request: Request,
    req: SupersessionActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Authorized Restore as active for a superseded/locked-in node (#16672)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.supersession_restore",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .probabilistic_supersession import (
            _canonical_node_id,
            restore_superseded_node,
        )

        proj = sdk._get_proj()
        target = _resolve_admitted_supersession_target(
            proj,
            visibility,
            entity_id,
            explicit_old_id=(req.old_id if req else None),
            explicit_new_id=(req.new_id if req else None),
        )
        canonical_old = target.old_id
        old_props = dict(target.old_props or {})
        current_cand_raw = str(old_props.get("supersessionCandidateId") or "").strip()
        current_cand = _canonical_node_id(proj, current_cand_raw) if current_cand_raw else None
        if (target.new_id and not _admit_node(visibility, target.new_id)) or (
            current_cand and not _admit_node(visibility, current_cand)
        ):
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        item_caps = _require_promote_capability(scoped_org, capabilities, canonical_old)
        try:
            res = restore_superseded_node(
                sdk,
                canonical_old,
                actor_id=scoped_org.get("actor_user_id"),
                reason=req.reason if req else None,
                resolved=target,
            )
        except ValueError as exc:
            msg_low = str(exc).lower()
            if "no supersession state" in msg_low:
                raise HTTPException(
                    status_code=409,
                    detail="Only a superseded item can be restored as active",
                ) from exc
            if "does not match the current candidate" in msg_low:
                raise HTTPException(
                    status_code=409,
                    detail="Only the active superseded transition can be restored as active",
                ) from exc
            raise
        successor = res.get("previous_successor_id")
        pair = [canonical_old, successor] if successor else [canonical_old]
        stamp = old_props.get("supersessionUpdatedAt")
        snapshot = {
            "id": canonical_old, "kind": "contested", "pair_ids": pair,
            "confidence": old_props.get("supersessionConfidence"),
            "_restored_keys": [json.dumps(["accept", *pair, stamp])] if successor and stamp else [],
        }
        request.state.verdict_context = VerdictContext(snapshot, "restore")
        ws_url = build_workspace_url(
            "entity",
            canonical_old,
            graph_id=scoped_org.get("graph_id"),
            drawer="supersession",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            0,
            "supersession",
            canonical_old,
            None,
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.supersession_restore", check_limit=True
    )


# ── Wave 4A (#15903): Low-Fatigue VOI-Ranked Clarify Queue ───────────────────

class ClarifyBatchAcceptRequest(BaseModel):
    item_ids: list[str] | None = Field(default=None, max_length=50)
    min_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    graph_id: str | None = None


class ClarifySnoozeRequest(BaseModel):
    days: int = Field(default=14, ge=1, le=365)
    mute: bool = False
    graph_id: str | None = None


class ClarifyDismissRequest(BaseModel):
    graph_id: str | None = None


@router.get("/sense-making/clarify")
async def get_clarify_queue(
    limit: int = Query(default=5, ge=0, le=50),
    include_snoozed: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Return caller-visible VOI-ranked Clarify queue (#15903)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.clarify_list", graph_id=graph_id
    )

    def _do(sdk):
        from .memory_consolidation import list_clarify_queue

        res = list_clarify_queue(
            sdk,
            visibility=visibility,
            limit=limit,
            include_snoozed=include_snoozed,
            graph_id=scoped_org.get("graph_id"),
            hosted=True,
        )
        promo_policy = _resolve_promotion_authority(scoped_org)
        write_policy = _resolve_write_authority(scoped_org)
        for item in res["items"]:
            eids = item.get("entity_ids") or ()
            if item.get("kind") in ("merge_entities", "entity_hold"):
                gate_ids: list[str] = []
                for eid in eids:
                    if isinstance(eid, str) and eid and eid not in gate_ids:
                        gate_ids.append(eid)
                payload = item.get("payload")
                if isinstance(payload, dict):
                    for key in ("survivor_id", "candidate_id", "target_id"):
                        val = payload.get(key)
                        if isinstance(val, str) and val and val not in gate_ids:
                            gate_ids.append(val)
                    for cand in payload.get("candidates") or ():
                        if isinstance(cand, dict):
                            val = cand.get("id")
                            if isinstance(val, str) and val and val not in gate_ids:
                                gate_ids.append(val)
            else:
                gate_ids = [eids[0]] if eids else [item["id"]]
            per_id_caps = [
                resolve_item_capabilities(
                    gid,
                    can_write=bool(capabilities.get("can_write")),
                    promotion_policy=promo_policy,
                    write_authority_policy=write_policy,
                )
                for gid in gate_ids
            ]
            keys = set().union(*(c.keys() for c in per_id_caps)) if per_id_caps else set()
            item["capabilities"] = {
                k: all(bool(c.get(k)) for c in per_id_caps) for k in keys
            }
        return res

    res = await _run_read(scoped_org, _do, op="sense_making.clarify_list")
    res["capabilities"] = capabilities
    res["workspace_url"] = build_workspace_url(
        "data-model",
        None,
        graph_id=scoped_org.get("graph_id"),
        drawer="clarify",
        hosted=True,
    )
    return res


@router.post("/sense-making/clarify/batch-accept")
async def post_clarify_batch_accept(
    request: Request,
    req: ClarifyBatchAcceptRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Accept caller-visible high-confidence (>=0.85) or explicit Clarify items (#15903)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.clarify_batch_accept",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .memory_consolidation import (
            BATCH_ACCEPT_CONFIDENCE_FLOOR,
            _is_id_admitted,
            batch_accept_clarify_items,
            list_clarify_queue,
        )

        explicit_ids = list(req.item_ids) if (req and req.item_ids is not None) else None
        min_conf = (
            float(req.min_confidence)
            if req is not None
            else BATCH_ACCEPT_CONFIDENCE_FLOOR
        )

        # Gate merge/promotion items on promotion authority across the EXACT
        # candidate set (no truncation mismatch) and EVERY mutated entity ID.
        visible_queue = list_clarify_queue(
            sdk,
            visibility=visibility,
            limit=None,
            include_snoozed=False,
            graph_id=scoped_org.get("graph_id"),
            hosted=True,
        )["items"]
        target_items = [
            it
            for it in visible_queue
            if (
                it["id"] in explicit_ids
                if explicit_ids is not None
                else float(it["confidence"]) >= min_conf
            )
        ]

        def _authorize_candidate(it: Mapping[str, Any]) -> None:
            if context and _clarify_label(it)["pair_ids"] != context.item["pair_ids"]:
                raise HTTPException(409, "The proposal has changed. Refresh the inbox.")
            if it.get("kind") in ("merge_entities", "entity_hold"):
                gate_ids: list[str] = []
                for eid in it.get("entity_ids") or ():
                    if isinstance(eid, str) and eid and eid not in gate_ids:
                        gate_ids.append(eid)
                payload = it.get("payload")
                if isinstance(payload, dict):
                    for key in ("survivor_id", "candidate_id", "target_id"):
                        val = payload.get(key)
                        if isinstance(val, str) and val and val not in gate_ids:
                            gate_ids.append(val)
                    for cand in payload.get("candidates") or ():
                        if isinstance(cand, dict):
                            val = cand.get("id")
                            if isinstance(val, str) and val and val not in gate_ids:
                                gate_ids.append(val)
                for eid in gate_ids:
                    _require_promote_capability(scoped_org, capabilities, eid)
                if it.get("kind") == "merge_entities":
                    from .entity_resolver import _never_merge_ids

                    payload = it.get("payload") or {}
                    cand_id = str(payload.get("candidate_id") or "")
                    surv_id = str(payload.get("survivor_id") or "")
                    g = sdk._get_proj().g

                    def _guard_ids(node_id: str) -> list[str]:
                        for label in ("Object", "Subject"):
                            rows = g.ro_query(
                                f"MATCH (n:{label} {{id:$id}}) "
                                "RETURN n.never_merge_with",
                                params={"id": node_id},
                            ).result_set
                            if rows:
                                return _never_merge_ids(rows[0][0])
                        return []

                    for gid in _guard_ids(cand_id):
                        if not _is_id_admitted(gid, visibility=visibility):
                            raise SenseMakingNotFoundError(
                                "Entity not found")
                        _require_promote_capability(
                            scoped_org, capabilities, gid)
                        for prev in _guard_ids(gid):
                            if not _is_id_admitted(prev, visibility=visibility):
                                raise SenseMakingNotFoundError(
                                    "Entity not found")
                    for gid in _guard_ids(surv_id):
                        if not _is_id_admitted(gid, visibility=visibility):
                            raise SenseMakingNotFoundError(
                                "Entity not found")
                    for label in ("Object", "Subject"):
                        dep_rows = g.ro_query(
                            f"MATCH (d:{label}) "
                            "WHERE d.resolved_from = $cand RETURN d.id",
                            params={"cand": cand_id},
                        ).result_set
                        for row in dep_rows:
                            dep_id = str(row[0] or "") if row else ""
                            if not dep_id:
                                continue
                            if not _is_id_admitted(dep_id, visibility=visibility):
                                raise SenseMakingNotFoundError(
                                    "Entity not found")
                            _require_promote_capability(
                                scoped_org, capabilities, dep_id)

                    def _resolved_from(node_id: str) -> str:
                        for label in ("Object", "Subject"):
                            rows = g.ro_query(
                                f"MATCH (n:{label} {{id:$id}}) "
                                "RETURN n.resolved_from",
                                params={"id": node_id},
                            ).result_set
                            if rows:
                                return str(rows[0][0] or "")
                        return ""

                    for start_id in (cand_id, surv_id):
                        if not start_id:
                            continue
                        cur = start_id
                        seen: set[str] = set()
                        while cur and cur not in seen:
                            seen.add(cur)
                            if not _is_id_admitted(cur, visibility=visibility):
                                raise SenseMakingNotFoundError(
                                    "Entity not found")
                            nxt = _resolved_from(cur)
                            if not nxt:
                                _require_promote_capability(
                                    scoped_org, capabilities, cur)
                                break
                            cur = nxt

                    from .entity_resolver import (
                        _collect_candidate_incident_edges,
                    )

                    cand_label = next((
                        label for label in ("Object", "Subject")
                        if g.ro_query(
                            f"MATCH (n:{label} {{id:$id}}) RETURN 1",
                            params={"id": cand_id},
                        ).result_set
                    ), "")
                    if cand_label:
                        for edge in _collect_candidate_incident_edges(
                            g, cand_label, cand_id, surv_id
                        ):
                            peer_id = str(edge.get("peer_id") or "")
                            if not peer_id:
                                continue
                            peer_prop = str(edge.get("peer_id_prop") or "")
                            peer_label = str(edge.get("peer_label") or "")
                            if (peer_prop and peer_prop != "id"
                                    and peer_prop.isidentifier()
                                    and peer_label.isidentifier()):
                                prows = g.ro_query(
                                    f"MATCH (n:{peer_label} "
                                    f"{{{peer_prop}: $v}}) "
                                    "RETURN coalesce(n.id, n.eventId, n.url) "
                                    "LIMIT 1",
                                    params={"v": peer_id},
                                ).result_set
                                if prows and prows[0] and prows[0][0]:
                                    peer_id = str(prows[0][0])
                            if not _is_id_admitted(peer_id, visibility=visibility):
                                raise SenseMakingNotFoundError(
                                    "Entity not found")
                            _require_promote_capability(
                                scoped_org, capabilities, peer_id)

        context = getattr(request.state, "verdict_context", None)
        if context:
            from .reconciliation_feedback import _clarify_label, check_link_absent
            if len(target_items) != 1 or _clarify_label(target_items[0])["pair_ids"] != context.item["pair_ids"]:
                raise HTTPException(409, "The proposal has changed. Refresh the inbox.")
            check_link_absent(sdk, context.item)
            if context.verdict == "merge":
                from .entity_hold import _entity_row
                from .reconciliation_actions import proposal_guards

                before = proposal_guards(sdk, context.item["pair_ids"])
                if context.item.get("clarify_kind") == "merge_entities":
                    cand_id = context.item["pair_ids"][0]
                    cand = _entity_row(sdk, cand_id) or {}
                    if cand.get("resolved_from") or before[cand_id].get("dedup_reviewed") == "merge":
                        raise ValueError("This proposal no longer identifies a pending entity merge")
                context.receipt = {"before": before}
        target_ids = [it["id"] for it in target_items]
        if not getattr(request.state, "verdict_context", None):
            from .reconciliation_feedback import _clarify_label
            request.state.batch_labels = {it["id"]: _clarify_label(it) for it in target_items}
        if target_ids:
            res = batch_accept_clarify_items(
                sdk,
                item_ids=target_ids,
                min_confidence=min_conf,
                visibility=visibility,
                actor_id=scoped_org.get("actor_user_id"),
                authorize=_authorize_candidate,
                require_fresh_merge=bool(context and context.verdict == "merge"),
            )
        else:
            res = {"accepted_ids": [], "skipped_ids": [], "count": 0, "results": []}
        ws_url = build_workspace_url(
            "data-model",
            None,
            graph_id=scoped_org.get("graph_id"),
            drawer="clarify",
            hosted=True,
        )
        return (
            {**res, "capabilities": capabilities, "workspace_url": ws_url},
            0,
            "clarify",
            ",".join(res["accepted_ids"][:5]) or "batch",
            {"accepted_count": res["count"]},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.clarify_batch_accept", check_limit=True
    )


@router.post("/sense-making/clarify/{item_id}/snooze")
async def post_clarify_snooze(
    item_id: str,
    request: Request,
    req: ClarifySnoozeRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Snooze a Clarify item (default 14 days) or mute it (#15903)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.clarify_snooze",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .memory_consolidation import DEFAULT_SNOOZE_DAYS, snooze_clarify_item

        days = int(req.days) if req is not None else DEFAULT_SNOOZE_DAYS
        mute = bool(req.mute) if req is not None else False
        res = snooze_clarify_item(
            sdk,
            item_id,
            days=days,
            mute=mute,
            visibility=visibility,
        )
        ws_url = build_workspace_url(
            "data-model",
            None,
            graph_id=scoped_org.get("graph_id"),
            drawer="clarify",
            hosted=True,
        )
        return (
            {**res, "capabilities": capabilities, "workspace_url": ws_url},
            0,
            "clarify",
            item_id,
            {"days": days, "mute": mute},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.clarify_snooze", check_limit=True
    )


@router.post("/sense-making/clarify/{item_id}/dismiss")
async def post_clarify_dismiss(
    item_id: str,
    request: Request,
    req: ClarifyDismissRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Dismiss a Clarify item cleanly (#15903)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.clarify_dismiss",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .memory_consolidation import dismiss_clarify_item

        res = dismiss_clarify_item(sdk, item_id, visibility=visibility)
        ws_url = build_workspace_url(
            "data-model",
            None,
            graph_id=scoped_org.get("graph_id"),
            drawer="clarify",
            hosted=True,
        )
        return (
            {**res, "capabilities": capabilities, "workspace_url": ws_url},
            0,
            "clarify",
            item_id,
            None,
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.clarify_dismiss", check_limit=True
    )


# ── #17488: Durable entity-hold resolution + reversible unmerge ─────────────


class EntityUnmergeRequest(BaseModel):
    merge_id: str | None = None
    graph_id: str | None = None


class EntityHoldMergeRequest(BaseModel):
    target_id: str | None = None
    graph_id: str | None = None


class EntityHoldActionRequest(BaseModel):
    graph_id: str | None = None


def _entity_hold_candidate_ids(item: Mapping[str, Any]) -> list[str]:
    payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
    ids: list[str] = []
    for cand in payload.get("candidates") or ():
        if isinstance(cand, Mapping):
            cid = cand.get("id")
            if isinstance(cid, str) and cid and cid not in ids:
                ids.append(cid)
    fallback = payload.get("candidate_id")
    if isinstance(fallback, str) and fallback and fallback not in ids:
        ids.append(fallback)
    return ids


@router.get("/sense-making/entity-holds")
async def get_entity_holds(
    limit: int = Query(default=50, ge=0, le=100),
    include_snoozed: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """List caller-visible durable held-entity disambiguations (#17488)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.entity_holds_list", graph_id=graph_id
    )

    def _do(sdk):
        from .memory_consolidation import list_clarify_queue

        res = list_clarify_queue(
            sdk,
            visibility=visibility,
            limit=None,
            include_snoozed=include_snoozed,
            graph_id=scoped_org.get("graph_id"),
            hosted=True,
        )
        holds = [it for it in res["items"] if it.get("kind") == "entity_hold"]
        surface = holds[:limit] if limit else []
        promo_policy = _resolve_promotion_authority(scoped_org)
        write_policy = _resolve_write_authority(scoped_org)
        for item in surface:
            gate_ids = [
                eid for eid in (item.get("entity_ids") or ())
                if isinstance(eid, str) and eid
            ]
            for cid in _entity_hold_candidate_ids(item):
                if cid not in gate_ids:
                    gate_ids.append(cid)
            per_id_caps = [
                resolve_item_capabilities(
                    gid,
                    can_write=bool(capabilities.get("can_write")),
                    promotion_policy=promo_policy,
                    write_authority_policy=write_policy,
                )
                for gid in gate_ids
            ]
            keys = set().union(*(c.keys() for c in per_id_caps)) if per_id_caps else set()
            item["capabilities"] = {
                k: all(bool(c.get(k)) for c in per_id_caps) for k in keys
            } if per_id_caps else {
                "can_write": bool(capabilities.get("can_write")),
                "can_promote": bool(capabilities.get("can_write")),
                "can_writeback": False,
            }
        return {
            "items": surface,
            "count": len(surface),
            "total_open": len(holds),
        }

    res = await _run_read(scoped_org, _do, op="sense_making.entity_holds_list")
    res["capabilities"] = capabilities
    return res


@router.post("/sense-making/entity-holds/{item_id}/merge")
async def post_entity_hold_merge(
    item_id: str,
    request: Request,
    req: EntityHoldMergeRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Resolve a held entity mention as the SAME entity as its candidate (#17488)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.entity_hold_merge",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .entity_hold import HOLD_ITEM_KIND, resolve_entity_hold_merge
        from .memory_consolidation import _load_visible_clarify_item

        proj = sdk._get_proj()
        item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
        if item.get("kind") != HOLD_ITEM_KIND:
            raise ValueError(
                f"Clarify item {item_id!r} is kind {item.get('kind')!r}, not "
                f"{HOLD_ITEM_KIND!r}")
        cand_ids = _entity_hold_candidate_ids(item)
        if not cand_ids:
            raise ValueError(
                "entity hold has no candidate entity to merge into; use Keep Separate")
        target_id = req.target_id if req is not None else None
        if len(cand_ids) > 1 and not target_id:
            raise ValueError(
                "entity hold has multiple candidate entities — choose target_id")
        chosen = str(target_id or cand_ids[0]).strip()
        if chosen not in cand_ids:
            raise ValueError(
                f"target_id {chosen!r} is not a candidate of this entity hold")
        # Authorize the LIVE resolved target BEFORE any mutation (the resolver
        # hops a retired candidate to its survivor and then adds the alias +
        # marks the hold accepted in one pass).
        if not getattr(request.state, "verdict_context", None):
            from .reconciliation_feedback import _clarify_label
            request.state.verdict_context = VerdictContext(_clarify_label(item), "merge")
        res = resolve_entity_hold_merge(
            sdk,
            item_id,
            target_id=target_id,
            visibility=visibility,
            actor_id=scoped_org.get("actor_user_id"),
            authorize=lambda eid: _require_promote_capability(
                scoped_org, capabilities, eid),
        )
        return (
            {**res, "capabilities": capabilities},
            1,
            "entity_hold",
            item_id,
            {"action": "merge", "target_id": res.get("target_id")},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.entity_hold_merge", check_limit=True
    )


@router.post("/sense-making/entity-holds/{item_id}/keep-separate")
async def post_entity_hold_keep_separate(
    item_id: str,
    request: Request,
    req: EntityHoldActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Resolve a held mention as a DISTINCT entity + never-merge guard (#17488)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.entity_hold_keep_separate",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .entity_hold import HOLD_ITEM_KIND, resolve_entity_hold_keep_separate
        from .memory_consolidation import _load_visible_clarify_item

        proj = sdk._get_proj()
        item = _load_visible_clarify_item(proj, item_id, visibility=visibility)
        if item.get("kind") != HOLD_ITEM_KIND:
            raise ValueError(
                f"Clarify item {item_id!r} is kind {item.get('kind')!r}, not "
                f"{HOLD_ITEM_KIND!r}")
        # Keep Separate materializes the hold's mention kind as a new entity
        # kind, so it must pass the graph's pack-namespace gate (#5475).
        payload = item.get("payload")
        mention_kind = (
            str(payload.get("mention_kind") or "").strip()
            if isinstance(payload, Mapping) else ""
        )
        if mention_kind:
            from .pack_state import (
                graph_installed_namespaces,
                kind_namespace_is_approved,
            )

            approved = graph_installed_namespaces(sdk)
            if not kind_namespace_is_approved(mention_kind, approved):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error_code": "KIND_NAMESPACE_NOT_INSTALLED",
                        "message": (
                            f"{mention_kind!r} names a pack namespace this "
                            "graph has not installed; write a kind from an "
                            "installed pack, or install that pack first"
                        ),
                        "kind": mention_kind,
                        "installed_namespaces": sorted(approved or ()),
                    },
                )
        from .reconciliation_actions import capture_separation, separation_receipt

        context = getattr(request.state, "verdict_context", None)
        if not getattr(request.state, "verdict_context", None):
            from .reconciliation_feedback import _clarify_label
            request.state.verdict_context = VerdictContext(_clarify_label(item), "keep_separate")
        if context:
            before = capture_separation(sdk, item_id, visibility=visibility)
        res = resolve_entity_hold_keep_separate(
            sdk,
            item_id,
            visibility=visibility,
            actor_id=scoped_org.get("actor_user_id"),
            authorize=lambda eid: _require_promote_capability(
                scoped_org, capabilities, eid),
        )
        if context:
            context.receipt = separation_receipt(sdk, before, res)
        return (
            {**res, "capabilities": capabilities},
            2 + len(res.get("guarded_pairs") or []),
            "entity",
            str(res.get("entity_id") or item_id),
            {"action": "keep_separate", "guarded_pairs": res.get("guarded_pairs")},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.entity_hold_keep_separate",
        check_limit=True,
    )


@router.post("/sense-making/entity-holds/{item_id}/snooze")
async def post_entity_hold_snooze(
    item_id: str,
    request: Request,
    req: ClarifySnoozeRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Snooze or mute a held entity disambiguation item (#17488)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.entity_hold_snooze",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .memory_consolidation import (
            DEFAULT_SNOOZE_DAYS,
            _load_visible_clarify_item,
            snooze_clarify_item,
        )

        item = _load_visible_clarify_item(sdk._get_proj(), item_id, visibility=visibility)
        if str(item.get("kind") or "") != "entity_hold":
            raise ValueError(
                f"Clarify item {item_id!r} is not an entity_hold")
        days = int(req.days) if req is not None else DEFAULT_SNOOZE_DAYS
        mute = bool(req.mute) if req is not None else False
        res = snooze_clarify_item(
            sdk, item_id, days=days, mute=mute, visibility=visibility
        )
        return (
            {**res, "capabilities": capabilities},
            1,
            "entity_hold",
            item_id,
            {"days": days, "mute": mute},
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.entity_hold_snooze", check_limit=True
    )


@router.post("/sense-making/entities/{entity_id:path}/unmerge")
async def post_unmerge_entity(
    entity_id: str,
    request: Request,
    req: EntityUnmergeRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Reverse a provenance-tagged entity merge + write never-merge guard (#17488)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.entity_unmerge",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do_unmerge(sdk):
        from .entity_resolver import get_merge_receipt, merge_receipt_is_anchored
        from .memory_consolidation import _is_id_admitted

        g = sdk._get_proj().g
        canonical, _ = _resolve_admitted_entity(
            g, visibility, entity_id, label="Entity"
        )
        if not _is_id_admitted(canonical, visibility=visibility):
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        _require_promote_capability(scoped_org, capabilities, canonical)
        merge_id = req.merge_id if req is not None else None
        # Unmerge rewrites the SURVIVOR's aliases/externalIds/merge_history and
        # writes the guard on it too — admit and authorize the survivor BEFORE
        # mutating anything.
        # Admission/mutation targets must be read unfiltered: a scoped read
        # would strip the hidden guard/edge/dependent ids these loops must
        # refuse before any mutation (#17495).
        pre_receipt = (
            get_merge_receipt(g, merge_id=merge_id, _unfiltered=True)
            if merge_id is not None
            else get_merge_receipt(g, merged_id=canonical, _unfiltered=True)
        )
        reverse_target = canonical
        if pre_receipt is not None:
            if not merge_receipt_is_anchored(g, pre_receipt):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Merge receipt is not anchored on the merged entity "
                        "or survivor merge history"
                    ),
                )
            survivor_pre = str(pre_receipt.get("survivor_id") or "")
            merged_pre = str(pre_receipt.get("merged_id") or "")
            if merged_pre:
                if canonical not in (merged_pre, survivor_pre):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Merge receipt does not belong to this entity"
                        ),
                    )
                # The receipt names the node reverse_entity_merge mutates;
                # admit and authorize it even when the route was addressed via
                # the survivor so a forged/mismatched receipt cannot touch an
                # unadmitted entity (#17488).
                if not _is_id_admitted(merged_pre, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
                if merged_pre != canonical:
                    _require_promote_capability(
                        scoped_org, capabilities, merged_pre
                    )
                    reverse_target = merged_pre
            if survivor_pre and not _is_id_admitted(
                survivor_pre, visibility=visibility):
                raise SenseMakingNotFoundError(
                    f"Entity not found: {entity_id!r}")
            if survivor_pre:
                _require_promote_capability(
                    scoped_org, capabilities, survivor_pre
                )
            # Reverse also re-points dependents (a node write) and restores
            # edges to repointed peers — admit/authorize every one BEFORE any
            # mutation, and never echo a hidden id.
            for dep_id in pre_receipt.get("repointed_dependents") or ():
                dep_s = str(dep_id or "")
                if not dep_s:
                    continue
                if not _is_id_admitted(dep_s, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
                _require_promote_capability(
                    scoped_org, capabilities, dep_s
                )
            for gid in pre_receipt.get("prior_survivor_never_merge") or ():
                gid_s = str(gid or "")
                if gid_s and not _is_id_admitted(gid_s, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
            for gid in pre_receipt.get("propagated_guard_ids") or ():
                gid_s = str(gid or "")
                if gid_s and not _is_id_admitted(gid_s, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
            for entry in pre_receipt.get("guard_partner_prior") or ():
                if not isinstance(entry, Mapping):
                    continue
                gid = str(entry.get("id") or "")
                if not gid:
                    continue
                if not _is_id_admitted(gid, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
                _require_promote_capability(
                    scoped_org, capabilities, gid
                )
                for prev in entry.get("prior_never_merge_with") or ():
                    prev_s = str(prev or "")
                    if prev_s and not _is_id_admitted(prev_s, visibility=visibility):
                        raise SenseMakingNotFoundError(
                            f"Entity not found: {entity_id!r}")
            for edge in pre_receipt.get("repointed_edges") or ():
                if not isinstance(edge, Mapping):
                    continue
                peer_id = str(edge.get("peer_id") or "")
                if not peer_id:
                    continue
                # An Event/Source peer may be keyed only by eventId/url —
                # resolve its canonical identity before admit/authorize.
                peer_prop = str(edge.get("peer_id_prop") or "")
                peer_label = str(edge.get("peer_label") or "")
                if (peer_prop and peer_prop != "id"
                        and peer_prop.isidentifier()
                        and peer_label.isidentifier()):
                    _prows = g.ro_query(
                        f"MATCH (n:{peer_label} {{{peer_prop}: $v}}) "
                        "RETURN coalesce(n.id, n.eventId, n.url) LIMIT 1",
                        params={"v": peer_id},
                    ).result_set
                    if _prows and _prows[0] and _prows[0][0]:
                        peer_id = str(_prows[0][0])
                if not _is_id_admitted(peer_id, visibility=visibility):
                    raise SenseMakingNotFoundError(
                        f"Entity not found: {entity_id!r}")
                _require_promote_capability(
                    scoped_org, capabilities, peer_id
                )
        context = getattr(request.state, "verdict_context", None)
        if context and context.verdict == "unmerge":
            from .reconciliation_actions import capture_unmerge, unmerge_receipt
            before = capture_unmerge(sdk, pre_receipt)
        try:
            if context and context.undo_id:
                if not context.inverse.get("resolved_at"):
                    raise ValueError("This merge has no proposal snapshot")
                from .reconciliation_actions import reverse_proposal_merge

                reverse_proposal_merge(sdk, context, pre_receipt, visibility)
                return {}, 2, "clarify", context.item["id"], {"action": "undo_merge"}
            else:
                rev = sdk._reverse_entity_merge(
                    merged_id=reverse_target, merge_id=merge_id
                )
        except ValueError as exc:
            msg = str(exc)
            if "already reversed" in msg or "no longer merged" in msg:
                raise HTTPException(status_code=409, detail=msg) from exc
            if "No recorded merge provenance" in msg or "no longer exists" in msg:
                raise HTTPException(status_code=404, detail=msg) from exc
            raise HTTPException(status_code=422, detail=msg) from exc
        if context and context.verdict == "unmerge":
            context.receipt = unmerge_receipt(sdk, before, rev)
        guard = {**rev["never_merge_guard"], "actor_id": scoped_org.get("actor_user_id")}
        stored_guards = guard.get("never_merge_with")
        if isinstance(stored_guards, Mapping):
            guard = {
                **guard,
                "pair": [
                    str(x) for x in (guard.get("pair") or [])
                    if _is_id_admitted(str(x), visibility=visibility)
                ],
                "never_merge_with": {
                    k: [x for x in (ids or [])
                        if _is_id_admitted(str(x), visibility=visibility)]
                    for k, ids in stored_guards.items()
                    if _is_id_admitted(str(k), visibility=visibility)
                },
            }
        receipt = get_merge_receipt(g, merge_id=rev.get("merge_id"))
        return (
            {
                **rev,
                "merge_receipt": receipt,
                "never_merge_guard": guard,
                "capabilities": capabilities,
                "workspace_url": build_workspace_url(
                    "entity",
                    str(rev.get("merged_id") or canonical),
                    graph_id=scoped_org.get("graph_id"),
                    hosted=True,
                ),
            },
            2,
            "entity",
            canonical,
            {"merge_id": rev.get("merge_id"), "action": "unmerge"},
        )

    return await _run_write(
        request, scoped_org, _do_unmerge, op="sense_making.entity_unmerge", check_limit=True
    )


# ── Canonical Systems of Record & Drift Engine (#16682 / Wave 3C.1) ──────────


class DriftActionRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)
    graph_id: str | None = None


class DriftSnoozeRequest(DriftActionRequest):
    snoozed: bool = True


def _drift_item_capabilities(
    scoped_org: Mapping[str, Any],
    base_capabilities: Mapping[str, bool],
    entity_id: str,
) -> dict[str, bool]:
    return resolve_item_capabilities(
        entity_id,
        can_write=bool(base_capabilities.get("can_write")),
        promotion_policy=_resolve_promotion_authority(scoped_org),
        write_authority_policy=_resolve_write_authority(scoped_org),
    )


@router.get("/sense-making/drift")
async def get_sense_making_drift(
    limit: int = Query(default=50, ge=1, le=200),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Caller-visible ranked Drift Queue ("Out of sync with {System}")."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.drift", graph_id=graph_id
    )
    write_policy = _resolve_write_authority(scoped_org)
    promotion_policy = _resolve_promotion_authority(scoped_org)

    def _do(sdk):
        from .canonical_drift import list_drift_queue

        return list_drift_queue(
            sdk,
            visibility=visibility,
            limit=limit,
            base_can_write=bool(capabilities.get("can_write")),
            write_authority_policy=write_policy,
            promotion_policy=promotion_policy,
            graph_id=scoped_org.get("graph_id"),
            hosted=True,
        )

    res = await _run_read(scoped_org, _do, op="sense_making.drift")
    res["capabilities"] = capabilities
    return res


@router.post("/sense-making/drift/{entity_id}/writeback")
async def post_drift_writeback(
    entity_id: str,
    request: Request,
    req: DriftActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Authorized writeback to the canonical external system (#16682).

    Fails closed ``403 INSUFFICIENT_WRITEBACK_AUTHORITY`` unless the OSS
    ``WriteAuthorityPolicy`` hook grants ``can_writeback`` for this entity.
    """
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.drift_writeback",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .canonical_drift import perform_drift_writeback

        proj = sdk._get_proj()
        canonical_id, _ = _resolve_admitted_entity(
            proj.g, visibility, entity_id, label="Drift item"
        )
        item_caps = _drift_item_capabilities(scoped_org, capabilities, canonical_id)
        if not item_caps["can_writeback"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "INSUFFICIENT_WRITEBACK_AUTHORITY",
                    "message": "Caller lacks writeback authority to push changes to this canonical system.",
                    "entity_id": canonical_id,
                },
            )
        snapshot = {}
        res = perform_drift_writeback(
            sdk,
            canonical_id,
            feedback_snapshot=snapshot,
            actor_id=scoped_org.get("actor_user_id"),
            reason=req.reason if req else None,
            visibility=visibility,
        )
        request.state.verdict_context = VerdictContext(snapshot, "sync")
        ws_url = build_workspace_url(
            "entity",
            canonical_id,
            graph_id=scoped_org.get("graph_id"),
            drawer="drift",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            1,
            "entity",
            canonical_id,
            {
                "action": "drift_writeback",
                "system_name": res.get("system_name"),
                "confirmed": bool((res.get("writeback") or {}).get("confirmed")),
            },
        )

    return await _run_write(
        request, scoped_org, _do, op="sense_making.drift_writeback"
    )


@router.post("/sense-making/drift/{entity_id}/snooze")
async def post_drift_snooze(
    entity_id: str,
    request: Request,
    req: DriftSnoozeRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Snooze drift until ``lastSyncedAt`` advances (next sync) or un-snooze."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.drift_snooze",
        graph_id=(req.graph_id if req else None) or graph_id,
    )
    snoozed = bool(req.snoozed) if req is not None else True

    def _do(sdk):
        from .canonical_drift import set_drift_snooze

        proj = sdk._get_proj()
        canonical_id, (_, previous) = _resolve_admitted_entity(
            proj.g, visibility, entity_id, label="Drift item"
        )
        item_caps = _drift_item_capabilities(scoped_org, capabilities, canonical_id)
        snapshot = {}
        res = set_drift_snooze(
            sdk,
            canonical_id,
            feedback_snapshot=snapshot,
            snoozed=snoozed,
            actor_id=scoped_org.get("actor_user_id"),
            reason=req.reason if req else None,
            visibility=visibility,
        )
        if not getattr(request.state, "verdict_context", None):
            snapshot["_restored_keys"] = [
                json.dumps([action, canonical_id, previous[prop]])
                for action, prop in [("snooze", "driftSnoozedAt")] if previous.get(prop)
            ]
            request.state.verdict_context = VerdictContext(snapshot, res["action"])
        ws_url = build_workspace_url(
            "entity",
            canonical_id,
            graph_id=scoped_org.get("graph_id"),
            drawer="drift",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            1,
            "entity",
            canonical_id,
            {"action": res.get("action"), "snoozed": bool(res.get("snoozed"))},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.drift_snooze")


@router.post("/sense-making/drift/{entity_id}/dismiss")
async def post_drift_dismiss(
    entity_id: str,
    request: Request,
    req: DriftActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Dismiss the drift alert with audit metadata (undoable for 8 seconds)."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.drift_dismiss",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .canonical_drift import dismiss_drift

        proj = sdk._get_proj()
        canonical_id, _ = _resolve_admitted_entity(
            proj.g, visibility, entity_id, label="Drift item"
        )
        item_caps = _drift_item_capabilities(scoped_org, capabilities, canonical_id)
        snapshot = {}
        res = dismiss_drift(
            sdk,
            canonical_id,
            feedback_snapshot=snapshot,
            actor_id=scoped_org.get("actor_user_id"),
            reason=req.reason if req else None,
            visibility=visibility,
        )
        if not getattr(request.state, "verdict_context", None):
            request.state.verdict_context = VerdictContext(snapshot, res["action"])
        ws_url = build_workspace_url(
            "entity",
            canonical_id,
            graph_id=scoped_org.get("graph_id"),
            drawer="drift",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            1,
            "entity",
            canonical_id,
            {"action": "drift_dismiss", "reason": req.reason if req else None},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.drift_dismiss")


@router.post("/sense-making/drift/{entity_id}/restore")
async def post_drift_restore(
    entity_id: str,
    request: Request,
    req: DriftActionRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Undo a drift dismissal/snooze — restores the alert to the active queue."""
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org,
        "write",
        "sense_making.drift_restore",
        graph_id=(req.graph_id if req else None) or graph_id,
    )

    def _do(sdk):
        from .canonical_drift import restore_drift

        proj = sdk._get_proj()
        canonical_id, (_, previous) = _resolve_admitted_entity(
            proj.g, visibility, entity_id, label="Drift item"
        )
        item_caps = _drift_item_capabilities(scoped_org, capabilities, canonical_id)
        context = getattr(request.state, "verdict_context", None)
        if context and context.undo_id:
            from .canonical_drift import _require_binding, _resolve_visibility_scope

            vis, ids = _resolve_visibility_scope(visibility, None)
            _, _, props, binding = _require_binding(proj, canonical_id, visibility=vis, vis_set=ids)
            stamp = "driftSnoozedAt" if context.drift_action == "snooze" else "driftDismissedAt"
            if (not context.drift_at or props.get(stamp) != context.drift_at
                    or binding["last_synced_at"] != context.last_synced_at
                    or (stamp == "driftSnoozedAt" and props.get("driftDismissedAt"))
                    or (stamp == "driftDismissedAt" and props.get("driftSnoozedAt"))):
                raise HTTPException(409, "Drift has changed since this decision")
        snapshot = {}
        res = restore_drift(
            sdk,
            canonical_id,
            feedback_snapshot=snapshot,
            actor_id=scoped_org.get("actor_user_id"),
            reason=req.reason if req else None,
            visibility=visibility,
        )
        if not getattr(request.state, "verdict_context", None):
            snapshot["_restored_keys"] = [
                json.dumps([action, canonical_id, previous[prop]])
                for action, prop in [("snooze", "driftSnoozedAt"), ("dismiss", "driftDismissedAt")] if previous.get(prop)
            ]
            request.state.verdict_context = VerdictContext(snapshot, res["action"])
        ws_url = build_workspace_url(
            "entity",
            canonical_id,
            graph_id=scoped_org.get("graph_id"),
            drawer="drift",
            hosted=True,
        )
        return (
            {**res, "capabilities": item_caps, "workspace_url": ws_url},
            1,
            "entity",
            canonical_id,
            {"action": "drift_restore"},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.drift_restore")


__all__ = [
    "_membership_role_for",
    "_resolve_promotion_authority",
    "_resolve_read_visibility",
    "_resolve_write_authority",
    "router",
]


InboxKind = Literal["held", "unmerge", "contradiction", "drift", "contested", "link", "clarify"]


class ReconciliationVerdict(BaseModel):
    id: str = Field(min_length=1, max_length=1024)
    kind: InboxKind
    verdict: Literal["merge", "keep_separate", "accept", "reject", "keep_contested",
                     "dismiss", "snooze", "unmerge", "undo"]
    target_id: str | None = None
    undo_id: str | None = None
    graph_id: str | None = None


def _inbox(sdk, access, kind, limit, item_id=None):
    from .reconciliation_feedback import actor
    from .reconciliation_inbox import list_inbox

    scoped, caps, visibility = access
    return list_inbox(
        sdk, visibility=visibility, capabilities=caps, actor_id=actor(scoped),
        promotion_policy=_resolve_promotion_authority(scoped),
        write_authority_policy=_resolve_write_authority(scoped),
        graph_id=scoped.get("graph_id"), limit=limit, kind=kind, item_id=item_id,
    )


@router.get("/reconciliation/inbox")
async def get_reconciliation_inbox(
    kind: InboxKind | None = None,
    limit: int = Query(default=5, ge=1, le=200),
    show_all: bool = Query(default=False),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    op = "sense_making.reconciliation_inbox"
    access = await _authorize_workspace_access(org, "read", op, graph_id=graph_id)
    result = await _run_read(
        access[0], lambda sdk: _inbox(sdk, access, kind, None if show_all else limit), op=op
    )
    return {**result, "capabilities": access[1]}


class ReconciliationAcknowledgement(BaseModel):
    """Keep private writer payloads out of the unified verdict response."""

    undo_id: str | None = None
    projection_status: dict[str, Any] | None = None


@router.post("/reconciliation/feedback", response_model=ReconciliationAcknowledgement,
             response_model_exclude_none=True)
async def post_reconciliation_feedback(
    req: ReconciliationVerdict,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    """Resolve a visible proposal through its original policy-enforcing writer."""
    from .reconciliation_feedback import read_receipt

    op = "sense_making.reconciliation_feedback"
    gid = req.graph_id or graph_id
    access = await _authorize_workspace_access(org, "write", op, graph_id=gid)
    scoped, caps, visibility = access
    common = dict(request=request, graph_id=gid, org=org)
    action = req.verdict

    def queue_only(sdk):
        return {"action": action}, 0, "reconciliation", req.id, {"action": action}

    if action == "undo":
        if not req.undo_id:
            raise HTTPException(422, "Missing undo receipt")

        def visible_receipt(sdk):
            from .memory_consolidation import _is_id_admitted

            receipt, item, original = read_receipt(sdk, scoped, req)
            promote = original in ("accept", "reject", "keep_contested")
            if promote or receipt.get("queue_only"):
                for eid in item["pair_ids"]:
                    if not _is_id_admitted(eid, visibility=visibility):
                        raise SenseMakingNotFoundError("Item no longer available")
                    if promote:
                        _require_promote_capability(scoped, caps, eid)
            return receipt, item, original

        receipt, item, original = await _run_read(scoped, visible_receipt, op=op)
        request.state.verdict_context = VerdictContext(item, action, undo_id=req.undo_id, inverse=receipt)
        if receipt.get("queue_only"):
            return await _run_write(request, scoped, queue_only, op=op)
        if original == "merge":
            if "created_digest" in receipt:
                await _authorize_workspace_access(org, "delete", op, graph_id=gid)
            return await post_unmerge_entity(
                receipt["entity_id"], req=EntityUnmergeRequest(merge_id=receipt["merge_id"]), **common
            )
        if req.kind == "drift":
            context = request.state.verdict_context
            context.drift_at = receipt["at"]
            context.drift_action = original
            context.last_synced_at = receipt["last_synced_at"]
            return await post_drift_restore(item["pair_ids"][0], **common)
        if original == "accept" and req.kind in ("link", "contradiction"):
            a, b = item["pair_ids"]
            return await post_relations_unlink(
                RelationUnlinkRequest(from_id=a, to_id=b, predicate=receipt["predicate"],
                                      operator_id=receipt["operator_id"]), **common
            )
        if receipt.get("dismissed"):
            original = "dismiss"
        if original == "keep_separate":
            await _authorize_workspace_access(org, "delete", op, graph_id=gid)

        def undo(sdk):
            from .reconciliation_actions import restore_contest, undo_local

            def authorize(eid):
                return _require_promote_capability(scoped, caps, eid)

            if original == "unmerge":
                from .reconciliation_actions import redo_merge
                res = redo_merge(sdk, receipt, visibility=visibility, authorize=authorize)
            elif req.kind == "contested" and original in ("accept", "reject"):
                res = restore_contest(sdk, receipt, visibility=visibility, authorize=authorize,
                                      actor_id=scoped.get("actor_user_id"))
            else:
                res = undo_local(sdk, item_id=req.id, verdict=original, receipt=receipt,
                                 visibility=visibility, authorize=authorize)
            return res, 1, "reconciliation", req.id, {"action": "undo"}

        return await _run_write(request, scoped, undo, op=op)

    def find(sdk):
        for card in _inbox(sdk, access, req.kind, 1, req.id)["items"]:
            if card["id"] == req.id:
                return card
        raise SenseMakingNotFoundError("This item is no longer in the inbox")

    item = await _run_read(scoped, find, op=op)
    if action not in ("snooze", "dismiss") and not item["capabilities"].get("can_promote"):
        raise HTTPException(403, "You do not have permission to resolve this item")
    request.state.verdict_context = VerdictContext(item, action)
    if action in ("snooze", "dismiss"):
        if req.kind == "drift":
            route = post_drift_snooze if action == "snooze" else post_drift_dismiss
            return await route(item["entity_id"], **common)
        if item.get("item_id"):
            route = post_clarify_snooze if action == "snooze" else post_clarify_dismiss
            return await route(req.id, **common)
    elif req.kind == "unmerge" and action == "unmerge":
        return await post_unmerge_entity(
            item["entity_id"], req=EntityUnmergeRequest(merge_id=item["merge_id"]), **common
        )
    elif req.kind == "held" and action in ("merge", "keep_separate"):
        if (action == "merge" and item["clarify_kind"] == "merge_entities"
                and req.target_id != item["pair_ids"][1]):
            raise HTTPException(409, "The proposed survivor changed. Refresh the inbox.")
        if item["clarify_kind"] == "entity_hold":
            if action == "merge":
                return await post_entity_hold_merge(
                    req.id, req=EntityHoldMergeRequest(target_id=req.target_id), **common
                )
            return await post_entity_hold_keep_separate(req.id, **common)
        if action == "keep_separate":
            return await post_clarify_dismiss(req.id, **common)
    elif req.kind == "contested" and action in ("accept", "reject"):
        route = post_approve_supersession if action == "accept" else post_reject_supersession
        return await route(
            item["transition_id"], req=SupersessionActionRequest(old_id=item["entity_id"],
                                                                new_id=item["new_id"]), **common
        )
    elif req.kind == "link" and action == "accept" and not item.get("item_id"):
        return await post_relations_link(
            RelationLinkRequest(from_id=item["from_id"], to_id=item["to_id"],
                                predicate=item["relation"], operator=True), **common
        )
    if (action == "merge" and req.kind == "held") or (
        action == "accept" and req.kind in ("link", "contradiction", "clarify")
    ):
        return await post_clarify_batch_accept(
            req=ClarifyBatchAcceptRequest(item_ids=[req.id]), **common
        )
    if action in ("snooze", "dismiss") or (action == "keep_contested" and req.kind == "contested"):
        request.state.verdict_context = VerdictContext(item, action, {"queue_only": True}, hide=True)
        return await _run_write(request, scoped, queue_only, op=op)
    raise HTTPException(422, "That action is not available for this item")
