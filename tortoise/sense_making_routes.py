"""Hosted Sense-Making FastAPI router (#15703).

Lives outside ``tortoise/hosted_api.py``'s cite-census range and encapsulates
dual-auth (Session JWT + API key), role/scope/graph locking, off-loop
FalkorDB execution, and future ``#15824`` visibility injection so future
self-host serving (#15905) can reuse the router cleanly.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import decision_lifecycle, decide_wiring, derived_invalidation, goal_judgement
from .demand import demand_tile_inventory
from .exceptions import CalibrationError, UnaddressableClaimError
from .pack_registry import bare_edge_refusal
from .relation_candidates import _STRUCTURAL_PREDICATES, legal_relation_candidates, suggest_relation
from .sense_making import (
    ReadVisibilityPolicy,
    SenseMakingNotFoundError,
    _ro_resolve_entity,
    build_workspace_url,
    decision_argument_graph,
    entity_history_and_sources,
    goal_cascade_projection,
    list_sense_making_decisions,
    list_sense_making_goals,
    search_entities,
)
from .weights import MITIGATION_MODULATOR_LADDER

logger = logging.getLogger(__name__)

T = TypeVar("T")

router = APIRouter(prefix="/v1", tags=["sense-making"])

_DATA_WRITE_ROLES = frozenset({"owner", "admin", "member"})
_PATCH_ALLOWED_FIELDS = frozenset(
    {"name", "description", "content", "goalState", "comparator", "threshold", "dwell", "sourceType", "feedSlug"}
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
    action: Literal["read", "write"],
    surface: str,
    *,
    graph_id: str | None = None,
) -> tuple[dict, dict[str, bool], ReadVisibilityPolicy | None]:
    """Unified hosted auth, scope, role, graph lock, and visibility resolver."""
    ha = _ha()
    required_scope = "graphs:write" if action == "write" else "graphs:read"
    ha._require_scope(org, required_scope, surface)

    role = org.get("membership_role")
    role_allows_write = role is None or role in _DATA_WRITE_ROLES
    scopes = list(org.get("scopes") or ())
    scope_allows_write = bool(org.get("legacy_full_access")) or "graphs:write" in scopes
    can_write = bool(role_allows_write and scope_allows_write)

    if action == "write" and not role_allows_write:
        raise HTTPException(
            status_code=403,
            detail={
                "error_code": "INSUFFICIENT_ROLE",
                "message": "Read-only organization role cannot perform workspace writes.",
                "role": role,
            },
        )
    if action == "write" and not scope_allows_write:
        raise HTTPException(
            status_code=403,
            detail={"error_code": "INSUFFICIENT_SCOPE", "message": f"'{surface}' requires graphs:write"},
        )

    req_gid = graph_id.strip() if isinstance(graph_id, str) and graph_id.strip() else None
    bound_gid = org.get("graph_id")
    if bound_gid:
        if req_gid is not None and req_gid != bound_gid:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "GRAPH_SCOPE_LOCKED",
                    "message": f"Credential is bound to graph {bound_gid!r} and cannot access {req_gid!r}.",
                },
            )
        scoped_org = dict(org)
    else:
        if req_gid in (None, "default"):
            scoped_org = dict(org)
        else:
            resolved_ns = await ha._resolve_graph_data_namespace(org["org_id"], req_gid)
            if not resolved_ns:
                raise HTTPException(status_code=404, detail=f"Graph {req_gid!r} not found")
            scoped_org = {**org, "graph_id": req_gid, "graph_namespace": resolved_ns}

    visibility = _resolve_read_visibility(scoped_org)
    return scoped_org, {"can_write": can_write}, visibility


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


async def _run_read(scoped_org: dict, fn: Callable[[Any], T], *, op: str) -> T:
    ha = _ha()
    sdk = await ha._data_sdk_offloaded(scoped_org, attach_projection=True)
    try:
        return await ha._read_offload(lambda: fn(sdk), op=op)
    except Exception as exc:
        raise _http_error(exc) from exc
    finally:
        await asyncio.to_thread(sdk.close)


async def _run_write(
    request: Request,
    scoped_org: dict,
    fn: Callable[[Any], tuple[T, int, str | None, str | None, dict[str, Any] | None]],
    *,
    op: str,
    check_limit: bool = False,
    approved_kinds: list[str] | None = None,
) -> T:
    ha = _ha()
    sdk = await ha._data_sdk_offloaded(scoped_org, attach_projection=True)
    try:
        if check_limit:
            await ha._check_org_limit_off_loop(scoped_org, "points", op=f"{op}.limit", sdk=sdk)
        for kind in approved_kinds or ():
            if kind:
                await ha._require_approved_kind(sdk, kind, door=op)

        def _exec():
            res, nodes_written, rtype, rid, detail = fn(sdk)
            ha._record_write_op(scoped_org, nodes_written=nodes_written)
            dirty = list(getattr(sdk, "_dirty_roots", ()) or ())
            return res, rtype, rid, detail, dirty

        result, res_type, res_id, detail, dirty_roots = await ha._graph_offload(_exec, op=op)
    except Exception as exc:
        raise _http_error(exc) from exc
    finally:
        await asyncio.to_thread(sdk.close)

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
    goal_id: str | None = None
    indicator_id: str | None = None
    graph_id: str | None = None


class PromoteEntityRequest(BaseModel):
    graph_id: str | None = None


class RetractEntityRequest(BaseModel):
    reason: str | None = None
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
    mechanism: Literal["IMPL", "NAND"] = "IMPL"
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
            sdk, include_drafts=include_drafts, limit=limit, visibility=visibility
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
        "goal", entity_id, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/decisions")
async def get_sense_making_decisions(
    include_closed: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, capabilities, visibility = await _authorize_workspace_access(
        org, "read", "sense_making.decisions", graph_id=graph_id
    )
    res = await _run_read(
        scoped_org,
        lambda sdk: list_sense_making_decisions(
            sdk, include_closed=include_closed, limit=limit, visibility=visibility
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
        "decision", decision_id, graph_id=scoped_org.get("graph_id"), hosted=True
    )
    return res


@router.get("/sense-making/entities/{entity_id}/history")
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
    res["capabilities"] = capabilities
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

    manifest_connectors: dict[str, Any] = {}
    try:
        import yaml

        parsed = yaml.safe_load(_MANIFEST_PATH.read_text()) or {}
        manifest_connectors = dict(parsed.get("connectors") or {})
    except Exception:
        manifest_connectors = {}

    catalog: list[dict[str, Any]] = []
    for key in sorted(demand_tile_inventory()):
        meta = manifest_connectors.get(key) if isinstance(manifest_connectors.get(key), dict) else {}
        catalog.append({
            "key": key,
            "name": str(meta.get("name") or key.replace("_", " ").title()),
            "active": bool(meta.get("active", False)),
        })

    return {"connected": connected, "catalog": catalog}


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
            cands["degraded_reason"] = sug.get("degraded_reason")
        except asyncio.TimeoutError:
            cands["suggested_id"] = None
            cands["degraded_reason"] = "timeout"
        except Exception as exc:
            cands["suggested_id"] = None
            cands["degraded_reason"] = str(exc)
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
    pred = (req.predicate or "").strip()
    refusal = bare_edge_refusal(pred)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)

    approved_kinds: list[str] = []
    for draft in (req.draft_source, req.draft_target):
        if isinstance(draft, Mapping) and draft.get("kind"):
            approved_kinds.append(str(draft["kind"]))

    def _do(sdk):
        from_id = req.from_id
        to_id = req.to_id
        created_nodes = 0
        if not from_id and isinstance(req.draft_source, Mapping):
            dlayer = str(req.draft_source.get("layer") or "Object").lower()
            dkind = str(req.draft_source.get("kind") or "")
            dtitle = str(req.draft_source.get("title") or req.draft_source.get("name") or "")
            if not dtitle:
                raise ValueError("draft_source title is required")
            kw: dict[str, Any] = {"status": "draft"}
            if dlayer == "point":
                kw["pointKind"] = dkind or "statement"
            elif dlayer == "subject":
                kw["subjectKind"] = dkind or "team"
            elif dlayer == "event":
                kw["eventKind"] = dkind or "decision"
            else:
                kw["objectKind"] = dkind or "core:WorkItem"
            from_id = sdk.create_entity(dlayer, dtitle, **kw)["node"]["id"]
            created_nodes += 1
        if not to_id and isinstance(req.draft_target, Mapping):
            dlayer = str(req.draft_target.get("layer") or "Object").lower()
            dkind = str(req.draft_target.get("kind") or "")
            dtitle = str(req.draft_target.get("title") or req.draft_target.get("name") or "")
            if not dtitle:
                raise ValueError("draft_target title is required")
            kw = {"status": "draft"}
            if dlayer == "point":
                kw["pointKind"] = dkind or "statement"
            elif dlayer == "subject":
                kw["subjectKind"] = dkind or "team"
            elif dlayer == "event":
                kw["eventKind"] = dkind or "decision"
            else:
                kw["objectKind"] = dkind or "core:WorkItem"
            to_id = sdk.create_entity(dlayer, dtitle, **kw)["node"]["id"]
            created_nodes += 1

        if not from_id or not to_id:
            raise ValueError("Both source and target entity ids are required")
        if visibility is not None and (not visibility.allows_node(from_id) or not visibility.allows_node(to_id)):
            raise SenseMakingNotFoundError("Endpoint entity not found")

        if pred == "coherence":
            res = sdk._create_operator("coherence", from_id, [to_id], direction=req.direction or "->")
            op_id = res.get("id")
        elif pred in _STRUCTURAL_PREDICATES:
            res = sdk.link_entities(pred, from_id, to_id, direction=None)
            op_id = None
        elif pred == "mutuallySupportive":
            res = sdk.link_entities("supports", from_id, to_id, operator=True, direction="<->")
            op_id = res.get("id")
        elif pred == "mutuallyExclusive":
            res = sdk.link_entities("refutes", from_id, to_id, operator=True, direction="<->")
            op_id = res.get("id")
        elif pred in ("supports", "refutes"):
            res = sdk.link_entities(
                pred,
                from_id,
                to_id,
                operator=True,
                direction=req.direction or "->",
                confidence=req.confidence,
                weight=req.weight,
            )
            op_id = res.get("id")
        elif req.operator:
            res = sdk.link_entities(
                "IMPL",
                from_id,
                to_id,
                operator=True,
                label=req.label or pred,
                direction=req.direction or "->",
                confidence=req.confidence,
                weight=req.weight,
            )
            op_id = res.get("id")
        else:
            res = sdk.link_entities(
                pred,
                from_id,
                to_id,
                direction=req.direction or "->",
                confidence=req.confidence,
                weight=req.weight,
            )
            op_id = res.get("id") if isinstance(res, dict) and res.get("is_operator") else None

        payload = {
            "from_id": from_id,
            "to_id": to_id,
            "predicate": pred,
            "operator_id": op_id,
            "result": res,
        }
        return payload, created_nodes, "relation", op_id or f"{from_id}->{to_id}", {"predicate": pred}

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.relation_link",
        check_limit=bool(req.draft_source or req.draft_target),
        approved_kinds=approved_kinds,
    )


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
    comp = goal_judgement.canonical_comparator(req.comparator)
    approved = ["core:target"]
    if not req.indicator_id and req.indicator_kind:
        approved.append(req.indicator_kind)

    def _do(sdk):
        if visibility is not None and not visibility.allows_node(goal_id):
            raise SenseMakingNotFoundError(f"Goal not found: {goal_id!r}")
        if _ro_resolve_entity(sdk._get_proj().g, goal_id) is None:
            raise SenseMakingNotFoundError(f"Goal not found: {goal_id!r}")

        created_nodes = 0
        if req.indicator_id:
            ind_id = req.indicator_id
            if visibility is not None and not visibility.allows_node(ind_id):
                raise SenseMakingNotFoundError(f"Indicator not found: {ind_id!r}")
            ind_props: dict[str, Any] = {}
            if req.source_type is not None:
                ind_props["sourceType"] = req.source_type
            if req.feed_slug is not None:
                ind_props["feedSlug"] = req.feed_slug
            if ind_props:
                sdk.update_knowledge(ind_id, **ind_props)
        else:
            ind_name = (req.indicator_name or "").strip() or "Goal indicator"
            ind_kw: dict[str, Any] = {"objectKind": req.indicator_kind}
            if req.source_type is not None:
                ind_kw["sourceType"] = req.source_type
            if req.feed_slug is not None:
                ind_kw["feedSlug"] = req.feed_slug
            ind_id = sdk.create_entity("object", ind_name, **ind_kw)["node"]["id"]
            created_nodes += 1

        sdk.link_entities("measuredBy", goal_id, ind_id, direction="->")

        tgt_name = (req.target_name or "").strip() or f"Target {comp} {req.threshold}"
        tgt_id = sdk.create_entity(
            "object",
            tgt_name,
            objectKind="core:target",
            comparator=comp,
            threshold=req.threshold,
            dwell=req.dwell,
        )["node"]["id"]
        created_nodes += 1
        sdk.link_entities("hasTarget", ind_id, tgt_id, direction="->")

        derived_invalidation.invalidate_stale(sdk, goal_id=goal_id, indicator_id=ind_id, target_id=tgt_id)
        readings = goal_judgement.latest_readings(sdk, ind_id, limit=1)
        judgement = None
        if readings:
            judgement = goal_judgement.judge_and_record(
                sdk,
                goal_id=goal_id,
                indicator_id=ind_id,
                target=goal_judgement.Target(
                    target_id=tgt_id,
                    comparator=comp,
                    threshold=req.threshold,
                    dwell=req.dwell,
                ),
            )
        goal_view = goal_cascade_projection(sdk, goal_id, visibility=visibility)
        return (
            {
                "goal_id": goal_id,
                "indicator_id": ind_id,
                "target_id": tgt_id,
                "judgement": judgement,
                "goal": goal_view,
            },
            created_nodes,
            "target",
            tgt_id,
            {"goal_id": goal_id, "indicator_id": ind_id},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.goal_target",
        check_limit=True,
        approved_kinds=approved,
    )


@router.patch("/sense-making/entities/{entity_id}")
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
    updates = {k: v for k, v in raw.items() if k in _PATCH_ALLOWED_FIELDS and v is not None}
    if "comparator" in updates:
        updates["comparator"] = goal_judgement.canonical_comparator(str(updates["comparator"]))
    if not updates:
        raise HTTPException(status_code=422, detail="No allowlisted fields supplied to update.")

    def _do(sdk):
        g = sdk._get_proj().g
        if visibility is not None and not visibility.allows_node(entity_id):
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        resolved = _ro_resolve_entity(g, entity_id)
        if resolved is None:
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        labels_list, orig_props = resolved
        if "Point" in labels_list and "name" in updates and "content" not in updates:
            updates_for_sdk = {**updates}
            updates_for_sdk["content"] = updates_for_sdk.pop("name")
        else:
            updates_for_sdk = updates

        sdk.update_knowledge(entity_id, **updates_for_sdk)

        # Target edits trigger stale invalidation and re-judgement when goal/indicator pair is known
        target_touched = any(k in updates_for_sdk for k in ("comparator", "threshold", "dwell"))
        judgement = None
        if target_touched:
            goal_id = req.goal_id
            ind_id = req.indicator_id
            if not (goal_id and ind_id):
                rows = g.ro_query(
                    "MATCH (g)-[:measuredBy|IMPL*1..2]->(ind)-[:hasTarget|IMPL*1..2]->(t {id:$tid}) "
                    "RETURN g.id, ind.id LIMIT 1",
                    params={"tid": entity_id},
                ).result_set
                if rows:
                    goal_id = goal_id or rows[0][0]
                    ind_id = ind_id or rows[0][1]
            derived_invalidation.invalidate_stale(sdk, goal_id=goal_id, indicator_id=ind_id, target_id=entity_id)
            if goal_id and ind_id:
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
                readings = goal_judgement.latest_readings(sdk, ind_id, limit=1)
                if readings:
                    judgement = goal_judgement.judge_and_record(
                        sdk,
                        goal_id=goal_id,
                        indicator_id=ind_id,
                        target=goal_judgement.Target(
                            target_id=entity_id,
                            comparator=goal_judgement.canonical_comparator(comp_val),
                            threshold=thr_val,
                            dwell=dwell_val,
                        ),
                    )

        hist = entity_history_and_sources(sdk, entity_id, limit=5, visibility=visibility)
        return (
            {
                "entity": hist["entity"],
                "judgement": judgement,
                "workspace_url": build_workspace_url(
                    "entity", entity_id, graph_id=scoped_org.get("graph_id"), hosted=True
                ),
            },
            0,
            "entity",
            entity_id,
            {"fields": sorted(updates_for_sdk.keys())},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_patch")


@router.post("/sense-making/entities/{entity_id}/promote")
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
        if visibility is not None and not visibility.allows_node(entity_id):
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        resolved = _ro_resolve_entity(sdk._get_proj().g, entity_id)
        if resolved is None:
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        labels_list, _props = resolved
        if "Point" in labels_list:
            res = sdk._promote_point(entity_id)
            status_val = res.get("status", "live")
        else:
            res = sdk.update_knowledge(entity_id, status="live")
            status_val = "live"
        return (
            {"entity_id": entity_id, "status": status_val, "result": res},
            0,
            "entity",
            entity_id,
            None,
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_promote")


@router.post("/sense-making/entities/{entity_id}/retract")
async def post_retract_entity(
    entity_id: str,
    request: Request,
    req: RetractEntityRequest | None = None,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "sense_making.entity_retract", graph_id=(req.graph_id if req else None) or graph_id
    )

    def _do(sdk):
        if visibility is not None and not visibility.allows_node(entity_id):
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        resolved = _ro_resolve_entity(sdk._get_proj().g, entity_id)
        if resolved is None:
            raise SenseMakingNotFoundError(f"Entity not found: {entity_id!r}")
        labels_list, props = resolved
        raw_kind = str(props.get("objectKind") or props.get("subjectKind") or props.get("pointKind") or "")
        is_goal_obj = raw_kind in ("goal", "core:goal") and ("Object" in labels_list or "Subject" in labels_list)

        if is_goal_obj:
            # #13035 atomic goal coherence: archive & mark abandoned in one call
            sdk.update_knowledge(entity_id, status="archived", goalState="abandoned")
            return (
                {"entity_id": entity_id, "status": "archived", "goal_state": "abandoned"},
                0,
                "goal",
                entity_id,
                {"reason": req.reason if req else None},
            )
        if "Point" in labels_list:
            now_iso = datetime.now(UTC).isoformat()
            sdk.update_knowledge(entity_id, valid_until=now_iso)
            return (
                {"entity_id": entity_id, "status": "retracted", "valid_until": now_iso},
                0,
                "point",
                entity_id,
                {"reason": req.reason if req else None},
            )

        sdk.update_knowledge(entity_id, status="archived")
        return (
            {"entity_id": entity_id, "status": "archived", "goal_state": None},
            0,
            "entity",
            entity_id,
            {"reason": req.reason if req else None},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.entity_retract")


@router.api_route("/operators/{operator_id}", methods=["DELETE"])
async def delete_operator_endpoint(
    operator_id: str,
    request: Request,
    graph_id: str | None = Query(default=None),
    org: dict = Depends(_session_org_dep),  # noqa: B008
):
    scoped_org, _, visibility = await _authorize_workspace_access(
        org, "write", "operators.delete", graph_id=graph_id
    )

    def _do(sdk):
        if visibility is not None and not visibility.allows_node(operator_id):
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        rows = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {id:$id}) WHERE coalesce(op.is_operator, false) = true RETURN op.id LIMIT 1",
            params={"id": operator_id},
        ).result_set
        if not rows:
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        deleted = bool(sdk.delete_knowledge(operator_id))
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
        if visibility is not None and not visibility.allows_node(operator_id):
            raise SenseMakingNotFoundError(f"Operator not found: {operator_id!r}")
        if has_mit:
            res = sdk._mitigate_operator(
                operator_id,
                str(req.reason).strip(),
                charge=req.charge,
                magnitude=req.magnitude,
                credibility=req.credibility,
            )
        else:
            res = sdk.adjust_relationship(
                operator_id,
                bias=req.bias,
                precision=req.precision,
                consistency=req.consistency,
                directness=req.directness,
            )
        return {"operator_id": operator_id, "result": res}, 0, "operator", operator_id, None

    return await _run_write(request, scoped_org, _do, op="sense_making.operator_adjust")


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
    if req.charge == "increase" and req.magnitude == "decisive":
        raise HTTPException(
            status_code=422,
            detail="Combining increase charge with decisive magnitude is not permitted on MITIGATION_MODULATOR_LADDER.",
        )

    def _do(sdk):
        g = sdk._get_proj().g
        if visibility is not None and (
            not visibility.allows_node(req.source_id) or not visibility.allows_node(req.target_id)
        ):
            raise SenseMakingNotFoundError("Endpoint entity not found")
        if _ro_resolve_entity(g, req.source_id) is None or _ro_resolve_entity(g, req.target_id) is None:
            raise SenseMakingNotFoundError("Source or target entity not found")

        # 1. Neutralize superseded direct edge first so EP replay never double-counts
        sdk.link_entities(req.mechanism, req.source_id, req.target_id, operator=False, direction="-")

        # 2. Resolve or mint the carrying operator via canonical decide_wiring helper
        op_id, created, err = decide_wiring.resolve_or_create_operator(
            sdk, sdk._get_proj(), req.mechanism, req.source_id, req.target_id, req.label, {}
        )
        if not op_id:
            raise ValueError(err or "Could not resolve or create carrying operator")
        mit_kw: dict[str, Any] = {}
        if req.charge is not None:
            mit_kw["charge"] = req.charge
        if req.magnitude is not None:
            mit_kw["magnitude"] = req.magnitude
        if req.credibility is not None:
            mit_kw["credibility"] = req.credibility
        if req.strength is not None:
            mit_kw["strength"] = req.strength
        mit = sdk._mitigate_operator(
            op_id,
            req.reason.strip(),
            **mit_kw,
        )
        return (
            {
                "operator_id": op_id,
                "operator_created": created,
                "mitigation": mit,
            },
            1,
            "operator",
            op_id,
            {"source_id": req.source_id, "target_id": req.target_id},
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
        if visibility is not None and (
            not visibility.allows_node(decision_id) or not visibility.allows_node(req.option_id)
        ):
            raise SenseMakingNotFoundError("Decision or option not found")
        dec_res = _ro_resolve_entity(g, decision_id)
        if dec_res is None:
            raise SenseMakingNotFoundError(f"Decision not found: {decision_id!r}")
        lbls, props = dec_res
        if "Event" not in lbls or not decision_lifecycle.names_a_decision(props.get("eventKind")):
            raise ValueError(f"Entity {decision_id!r} is not a decision event")
        if _ro_resolve_entity(g, req.option_id) is None:
            raise SenseMakingNotFoundError(f"Option not found: {req.option_id!r}")

        res = sdk.link_entities(decide_wiring.SELECTION_PREDICATE, req.option_id, decision_id)
        return (
            {
                "decision_id": decision_id,
                "option_id": req.option_id,
                "predicate": decide_wiring.SELECTION_PREDICATE,
                "result": res,
            },
            0,
            "decision",
            decision_id,
            {"option_id": req.option_id},
        )

    return await _run_write(request, scoped_org, _do, op="sense_making.decision_select")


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
        if visibility is not None and (
            not visibility.allows_node(decision_id) or not visibility.allows_node(req.option_id)
        ):
            raise SenseMakingNotFoundError("Decision or option not found")
        dec_res = _ro_resolve_entity(g, decision_id)
        if dec_res is None:
            raise SenseMakingNotFoundError(f"Decision not found: {decision_id!r}")
        d_lbls, d_props = dec_res
        if "Event" not in d_lbls or not decision_lifecycle.names_a_decision(d_props.get("eventKind")):
            raise ValueError(f"Entity {decision_id!r} is not a decision event")

        opt_res = _ro_resolve_entity(g, req.option_id)
        if opt_res is None:
            raise SenseMakingNotFoundError(f"Option not found: {req.option_id!r}")
        opt_lbls, opt_props = opt_res

        if req.goal_id:
            if visibility is not None and not visibility.allows_node(req.goal_id):
                raise SenseMakingNotFoundError(f"Goal not found: {req.goal_id!r}")
            if _ro_resolve_entity(g, req.goal_id) is None:
                raise SenseMakingNotFoundError(f"Goal not found: {req.goal_id!r}")

        created_nodes = 0
        if "Object" in opt_lbls:
            initiative_id = req.option_id
            upd: dict[str, Any] = {"status": "live"}
            if req.title:
                upd["name"] = req.title.strip()
            sdk.update_knowledge(initiative_id, **upd)
            sdk.link_entities(decide_wiring.SELECTION_PREDICATE, initiative_id, decision_id)
        else:
            init_title = (req.title or opt_props.get("content") or opt_props.get("name") or "Initiative").strip()
            initiative_id = sdk.create_entity("object", init_title, objectKind=req.kind)["node"]["id"]
            created_nodes += 1
            sdk.link_entities(decide_wiring.SELECTION_PREDICATE, initiative_id, decision_id)
            sdk.link_entities("related", initiative_id, req.option_id)

        if req.goal_id:
            sdk.link_entities("addresses", initiative_id, req.goal_id, direction="->")

        target_route_kind: Literal["goal", "entity"] = "goal" if req.goal_id else "entity"
        target_route_id = req.goal_id or initiative_id
        return (
            {
                "initiative_id": initiative_id,
                "decision_id": decision_id,
                "goal_id": req.goal_id,
                "workspace_url": build_workspace_url(
                    target_route_kind, target_route_id, graph_id=scoped_org.get("graph_id"), hosted=True
                ),
            },
            created_nodes,
            "initiative",
            initiative_id,
            {"decision_id": decision_id, "goal_id": req.goal_id},
        )

    return await _run_write(
        request,
        scoped_org,
        _do,
        op="sense_making.promote_option",
        check_limit=True,
        approved_kinds=[req.kind],
    )


__all__ = ["_membership_role_for", "_resolve_read_visibility", "router"]
