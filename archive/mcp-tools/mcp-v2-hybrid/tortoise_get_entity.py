# Archived mcp-tool `tortoise_get_entity` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/tool_registry.py @ 385aa763e7e730313026041fc4dfc3ead9943d4e
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_get_entity'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_entity",
        id="surface.get_entity",
        description="Get any entity by ID, eventId, or url. `type` selects the node kind "
                    "(point | entity | operator | event | session | events | governance), "
                    "dispatching exactly as the retired per-type getters did; omit it to "
                    "look the entity up by id. The canonical fetch-by-id tool. "
                    "type='governance' returns every entity joined to the Subject by an "
                    "`ownedBy` edge, each row carrying `direction` relative to that "
                    "Subject (#14852): \"in\" means the edge runs (entity)->(subject) — "
                    "the DECLARED orientation, so the Subject owns the row; \"out\" "
                    "means it runs the other way, i.e. the row owns the Subject and the "
                    "edge is stored against the declaration. Both are returned because "
                    "an empty list is a positive claim; filter on direction==\"in\" for "
                    "owned entities only.",
        risk="read",
        http_policy=True,
        sdk_method="get_entity",
        app_resource_uri="ui://tortoise/goal-cascade-card.html",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_entity(id: str | None = None, type: str | None = None,
                        limit: int = 20) -> Any:
    """Get any entity by ID, eventId, or url.

    This is the BROAD fetch tool (owner decision, `docs/product/canonical-mcp-tools.md`,
    approval_pr 4120): `type` selects the node kind exactly as `tortoise_get` did, so the
    retirement pointers that name `tortoise_get_entity(id, type=...)` resolve. With no
    `type`, it keeps its narrow meaning — the entity addressed by an id|eventId|url —
    and the SDK method `TortoiseSDK.get_entity` is untouched (the decision separates the
    tool's broad meaning from the SDK's narrow one).
    """
    if type is not None or id is None:
        return tortoise_get(id, type=type, limit=limit)
    return _safe(_get_org_sdk().get_entity, id)

# ── verbatim from tortoise/mcp_server.py ──

def _build_ui_enrichment_sync(
    name: str,
    arguments: dict[str, Any] | None,
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Build offloaded ``_meta['ui']`` payload and concise ``workspace_url``."""
    from tortoise import sense_making

    graph_id = _current_graph_id.get()
    org_id = _current_org_id.get()
    hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
    visibility = _resolve_ui_visibility(org_id, graph_id)

    if name == "tortoise_rank_options":
        dec_id = payload.get("decision_id") or (arguments or {}).get("decision")
        if not isinstance(dec_id, str) or not dec_id:
            return None, None
        ws_url = sense_making.build_workspace_url(
            "decisions", dec_id, graph_id=graph_id, hosted=hosted
        )
        arg_graph = sense_making.decision_argument_graph(
            _get_org_sdk(), dec_id, visibility=visibility
        )
        return {
            **arg_graph,
            "kind": "decision_ranking",
            "workspaceUrl": ws_url,
        }, ws_url

    if name == "tortoise_get_entity":
        ent = (
            payload.get("node")
            if isinstance(payload.get("node"), dict)
            else payload.get("point")
            if isinstance(payload.get("point"), dict)
            else payload.get("event")
            if isinstance(payload.get("event"), dict)
            else payload.get("entity")
            if isinstance(payload.get("entity"), dict)
            else payload
        )
        eid = ent.get("id") or ent.get("eventId") or (arguments or {}).get("id")
        if not isinstance(eid, str) or not eid:
            return None, None
        s = _get_org_sdk()
        proj = s._get_proj()
        resolved = sense_making._ro_resolve_entity(proj.g, eid)
        if resolved is None:
            return None, None
        labels, raw_props = resolved
        reg = sense_making._safe_registry()
        projected = sense_making._project_node(raw_props, labels, registry=reg)
        if visibility is not None and not sense_making._admit_node(visibility, projected["id"]):
            return None, None
        # #15903 (Wave 4A): emit at most 1 concise plain-English Clarify volunteer
        # nudge + ?drawer=clarify URL when a caller-visible high-VOI item exists.
        clarify_nudge: dict[str, Any] | None = None
        try:
            from tortoise.memory_consolidation import top_clarify_nudge_for_entity

            clarify_nudge = top_clarify_nudge_for_entity(
                s,
                projected["id"],
                visibility=visibility,
                graph_id=graph_id,
                hosted=hosted,
            )
        except Exception:
            clarify_nudge = None

        route_kind = _classify_workspace_route_kind(
            projected["kind"],
            layer=projected["layer"],
            raw_props=raw_props,
            registry=reg,
        )
        # #16682 (Wave 3C.1): attach ?drawer=drift when a caller-visible
        # canonical entity has active (un-snoozed, un-dismissed) drift.
        drift_state: dict[str, Any] | None = None
        try:
            from tortoise.canonical_drift import read_visible_drift_state

            drift_state = read_visible_drift_state(
                proj, raw_props, labels=labels, visibility=visibility
            )
        except Exception:
            drift_state = None
        drift_drawer = (
            "drift"
            if drift_state is not None and drift_state.get("status") == "drift"
            else None
        )
        if route_kind in ("goals", "work"):
            ws_url = (
                sense_making.build_workspace_url(
                    route_kind, eid, graph_id=graph_id, drawer=drift_drawer, hosted=hosted
                )
                if drift_drawer
                else (
                    clarify_nudge["workspace_url"]
                    if clarify_nudge and clarify_nudge.get("workspace_url")
                    else sense_making.build_workspace_url(
                        route_kind, eid, graph_id=graph_id, hosted=hosted
                    )
                )
            )
            cascade = sense_making.goal_cascade_projection(
                s, eid, depth=2, visibility=visibility
            )
            out: dict[str, Any] = {
                **cascade,
                "kind": "goal_cascade",
                "workspaceUrl": ws_url,
            }
            if drift_state is not None and drift_state.get("status") == "drift":
                out["canonicalDrift"] = _drift_ui_summary(drift_state)
            if clarify_nudge is not None:
                out["clarify_nudge"] = clarify_nudge
            return out, ws_url
        ws_url = (
            sense_making.build_workspace_url(
                route_kind, eid, graph_id=graph_id, drawer=drift_drawer, hosted=hosted
            )
            if drift_drawer
            else (
                clarify_nudge["workspace_url"]
                if clarify_nudge and clarify_nudge.get("workspace_url")
                else sense_making.build_workspace_url(
                    route_kind, eid, graph_id=graph_id, hosted=hosted
                )
            )
        )
        out = {
            "kind": "entity_summary",
            "entity": projected,
            "workspaceUrl": ws_url,
        }
        if drift_state is not None and drift_state.get("status") == "drift":
            out["canonicalDrift"] = _drift_ui_summary(drift_state)
        if clarify_nudge is not None:
            out["clarify_nudge"] = clarify_nudge
        return out, ws_url

    if name == "tortoise_write_question":
        dec_id = payload.get("decision_id")
        if not isinstance(dec_id, str) or not dec_id:
            return None, None
        ws_url = sense_making.build_workspace_url(
            "decisions", dec_id, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_create_entity":
        node = payload.get("node") if isinstance(payload.get("node"), dict) else payload
        eid = node.get("id") or node.get("eventId")
        if not isinstance(eid, str) or not eid:
            return None, None
        reg = sense_making._safe_registry()
        raw_kind = node.get("objectKind") or node.get("pointKind") or node.get("eventKind")
        layer = "Event" if node.get("eventKind") else None
        r_kind = _classify_workspace_route_kind(
            str(raw_kind) if raw_kind else None,
            layer=layer,
            raw_props=node,
            registry=reg,
        )
        ws_url = sense_making.build_workspace_url(
            r_kind, eid, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_record_decision":
        dec_id = payload.get("decision_id")
        evt_id = payload.get("event_id")
        target_id = dec_id if isinstance(dec_id, str) and dec_id else (
            evt_id if isinstance(evt_id, str) and evt_id else None
        )
        if not target_id:
            return None, None
        if visibility is not None and not sense_making._admit_node(visibility, target_id):
            return None, None
        rec_route: Literal["decisions", "entity"] = "decisions" if (isinstance(dec_id, str) and dec_id) else "entity"
        if rec_route == "entity":
            try:
                resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, target_id)
                if resolved is not None and sense_making.names_a_decision((resolved[1] or {}).get("eventKind")):
                    rec_route = "decisions"
            except Exception:
                pass
        ws_url = sense_making.build_workspace_url(
            rec_route, target_id, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_search_knowledge":
        rows_raw: Any = None
        for key in ("result", "results", "items", "points"):
            val = payload.get(key)
            if isinstance(val, list):
                rows_raw = val
                break
        reg = sense_making._safe_registry()
        if isinstance(rows_raw, list):
            for row in rows_raw:
                if not isinstance(row, dict):
                    continue
                cand_id = (
                    row.get("id")
                    or row.get("eventId")
                    or row.get("point_id")
                    or row.get("entity_id")
                )
                if not isinstance(cand_id, str) or not cand_id:
                    continue
                if visibility is not None and not sense_making._admit_node(visibility, cand_id):
                    continue
                raw_kind = (
                    row.get("objectKind")
                    or row.get("pointKind")
                    or row.get("eventKind")
                    or row.get("kind")
                )
                row_layer = "Event" if row.get("eventKind") else None
                if not raw_kind:
                    try:
                        resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, cand_id)
                        if resolved is not None:
                            r_lbls, r_props = resolved
                            proj_row = sense_making._project_node(r_props, r_lbls, registry=reg)
                            raw_kind = proj_row["kind"]
                            row_layer = proj_row["layer"]
                            row = r_props
                    except Exception:
                        pass
                s_route = _classify_workspace_route_kind(
                    str(raw_kind) if raw_kind else None,
                    layer=row_layer,
                    raw_props=row,
                    registry=reg,
                )
                # #16672 (Wave 2C.2): surface ?drawer=supersession only when a
                # caller-visible contested supersession exists on the hit.
                sup_drawer: str | None = None
                sup_meta: dict[str, Any] | None = None
                drift_meta: dict[str, Any] | None = None
                try:
                    from tortoise.probabilistic_supersession import (
                        BAND_LIKELY_SUPERSEDED,
                        BAND_UNVERIFIED_CHALLENGE,
                        read_visible_supersession_state,
                    )
                    _proj = _get_org_sdk()._get_proj()
                    _resolved_sup = sense_making._ro_resolve_entity(_proj.g, cand_id)
                    if _resolved_sup is not None:
                        _sup_state = read_visible_supersession_state(
                            _proj, _resolved_sup[1] or {}, visibility=visibility
                        )
                        if _sup_state and _sup_state.get("band") in (
                            BAND_UNVERIFIED_CHALLENGE,
                            BAND_LIKELY_SUPERSEDED,
                        ):
                            sup_drawer = "supersession"
                            sup_meta = _sup_state
                except Exception:
                    pass
                # #16682 (Wave 3C.1): surface ?drawer=drift for a caller-visible
                # canonical entity with active (un-snoozed) drift.
                if sup_drawer is None:
                    try:
                        from tortoise.canonical_drift import read_visible_drift_state

                        _proj_d = _get_org_sdk()._get_proj()
                        _resolved_d = sense_making._ro_resolve_entity(_proj_d.g, cand_id)
                        if _resolved_d is not None:
                            _d_labels, _d_props = _resolved_d
                            _d_state = read_visible_drift_state(
                                _proj_d,
                                dict(_d_props or {}),
                                labels=list(_d_labels or []),
                                visibility=visibility,
                            )
                            if _d_state is not None and _d_state.get("status") == "drift":
                                sup_drawer = "drift"
                                drift_meta = _drift_ui_summary(_d_state)
                    except Exception:
                        pass
                ws_url = sense_making.build_workspace_url(
                    s_route,
                    cand_id,
                    graph_id=graph_id,
                    drawer=sup_drawer,
                    hosted=hosted,
                )
                if sup_meta is not None:
                    return {
                        "kind": "contested_supersession",
                        "supersession": sup_meta,
                        "workspaceUrl": ws_url,
                    }, ws_url
                if drift_meta is not None:
                    return {
                        "kind": "canonical_drift",
                        "drift": drift_meta,
                        "workspaceUrl": ws_url,
                    }, ws_url
                # #15903 (Wave 4A): max 1 caller-visible Clarify volunteer nudge
                try:
                    from tortoise.memory_consolidation import top_clarify_nudge_for_entity

                    clarify_nudge = top_clarify_nudge_for_entity(
                        _get_org_sdk(),
                        cand_id,
                        visibility=visibility,
                        graph_id=graph_id,
                        hosted=hosted,
                    )
                    if clarify_nudge is not None:
                        nudge_url = clarify_nudge.get("workspace_url") or ws_url
                        return {
                            "kind": "clarify_nudge",
                            "clarify_nudge": clarify_nudge,
                            "workspaceUrl": nudge_url,
                        }, nudge_url
                except Exception:
                    pass
                return None, ws_url
        arg_kind = (arguments or {}).get("kind")
        if isinstance(arg_kind, str) and arg_kind.strip():
            lens_route = _classify_workspace_route_kind(arg_kind.strip(), registry=reg)
            if lens_route in ("goals", "work", "decisions"):
                ws_url = sense_making.build_workspace_url(
                    lens_route, None, graph_id=graph_id, hosted=hosted
                )
                return None, ws_url
        return None, None

    if name == "tortoise_graph_overview":
        if payload.get("ok") is False:
            return None, None
        raw_sec = (arguments or {}).get("section")
        sec = raw_sec.strip().lower() if isinstance(raw_sec, str) else ""
        if sec == "choices":
            dec_ref = (
                payload.get("decision_id")
                or payload.get("decision")
                or (arguments or {}).get("decision")
            )
            if isinstance(dec_ref, str) and dec_ref.strip():
                dec_clean = dec_ref.strip()
                if visibility is not None and not sense_making._admit_node(visibility, dec_clean):
                    return None, None
                ws_url = sense_making.build_workspace_url(
                    "decisions", dec_clean, graph_id=graph_id, hosted=hosted
                )
                return None, ws_url
            ws_url = sense_making.build_workspace_url(
                "decisions", None, graph_id=graph_id, hosted=hosted
            )
            return None, ws_url
        if sec == "structure":
            ws_url = sense_making.build_workspace_url(
                "data-model", None, graph_id=graph_id, hosted=hosted
            )
            return None, ws_url
        return None, None

    if name == "tortoise_supersede_knowledge":
        target_id = (
            payload.get("id")
            or payload.get("old_id")
            or (arguments or {}).get("old_id")
        )
        cand_id = (
            payload.get("new_id")
            or payload.get("corrected_by")
            or (arguments or {}).get("new_id")
        )
        if not isinstance(target_id, str) or not target_id:
            return None, None
        from tortoise.ep_visibility import current_ep_visibility_scope, is_id_visible

        vis_set = current_ep_visibility_scope()
        if visibility is not None and not sense_making._admit_node(visibility, target_id):
            return None, None
        if vis_set is not None and not is_id_visible(target_id, vis_set):
            return None, None
        if isinstance(cand_id, str) and cand_id:
            if visibility is not None and not sense_making._admit_node(visibility, cand_id):
                return None, None
            if vis_set is not None and not is_id_visible(cand_id, vis_set):
                return None, None
        s_route: Literal["goals", "work", "decisions", "entity"] = "entity"
        try:
            reg = sense_making._safe_registry()
            resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, target_id)
            if resolved is not None:
                r_lbls, r_props = resolved
                proj_row = sense_making._project_node(r_props, r_lbls, registry=reg)
                s_route = _classify_workspace_route_kind(
                    proj_row["kind"],
                    layer=proj_row["layer"],
                    raw_props=r_props,
                    registry=reg,
                )
        except Exception:
            pass
        ws_url = sense_making.build_workspace_url(
            s_route,
            target_id,
            graph_id=graph_id,
            drawer="supersession",
            hosted=hosted,
        )
        ui_meta: dict[str, Any] | None = None
        if payload.get("band"):
            ui_meta = {
                "kind": "supersession_transition",
                "band": payload.get("band"),
                "band_label": payload.get("band_label"),
                "transition_id": payload.get("transition_id"),
                "old_id": target_id,
                "new_id": cand_id,
                "workspaceUrl": ws_url,
            }
        return ui_meta, ws_url

    return None, None

# ── verbatim from tortoise/mcp_server.py ──

async def _dispatch_with_ui_enrichment_inner(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    version=None,
):
    from tortoise.mcp_auth import org_sdk_memo

    _dir_tok = (
        _LINK_ENTITIES_RAW_DIRECTION.set(
            arguments.get("direction") if isinstance(arguments, dict) else None
        )
        if name == "tortoise_link_entities"
        else None
    )
    try:
        with org_sdk_memo():
            res = await _original_call_tool(
                name, arguments, version=version, run_middleware=True)
    finally:
        if _dir_tok is not None:
            _LINK_ENTITIES_RAW_DIRECTION.reset(_dir_tok)
    if name not in _UI_ENRICHED_TOOLS:
        return res
    if not isinstance(res, ToolResult) or type(res).__name__ == "InputRequiredToolResult":
        return res
    if getattr(res, "is_error", False):
        return res

    import json as _json

    raw_sc = getattr(res, "structured_content", None)
    payload: Any = raw_sc
    if payload is None and getattr(res, "content", None):
        first = res.content[0]
        if getattr(first, "type", None) == "text" and isinstance(getattr(first, "text", None), str):
            try:
                payload = _json.loads(first.text)
            except Exception:
                return res
    if not isinstance(payload, dict) or not payload:
        return res
    if _returned_safe_failure(payload) is not None:
        return res
    if name == "tortoise_get_entity" and "result" in payload and isinstance(payload["result"], list):
        return res

    _enrich_timeout = 2.0
    _enrich_deadline = _WAIT_BOUND_DEADLINE.get()
    if _enrich_deadline is not None:
        _enrich_rem = _enrich_deadline - _time.monotonic()
        if _enrich_rem <= 0.5:
            return res
        _enrich_timeout = min(2.0, max(0.2, _enrich_rem - 0.3))

    try:
        from tortoise import monitoring as _mon

        ui_meta, ws_url = await _mon.run_control_plane_call(
            _mon.confine_context(
                lambda: _build_ui_enrichment_sync(name, arguments, payload)
            ),
            op=f"mcp.ui_enrich.{name}",
            pool="read",
            timeout=_enrich_timeout,
        )
    except Exception:
        _log.debug("MCP UI enrichment failed for %s", name, exc_info=True)
        return res

    if ui_meta is None and ws_url is None:
        return res

    updates: dict[str, Any] = {}
    if ui_meta is not None:
        merged_meta = dict(getattr(res, "meta", None) or {})
        merged_meta["ui"] = ui_meta
        updates["meta"] = merged_meta

    if ws_url is not None:
        if isinstance(raw_sc, dict):
            updates["structured_content"] = {
                **raw_sc,
                "workspace_url": ws_url,
            }
        content_list = list(getattr(res, "content", None) or ())
        if content_list and getattr(content_list[0], "type", None) == "text":
            txt = getattr(content_list[0], "text", None)
            if isinstance(txt, str):
                try:
                    parsed_txt = _json.loads(txt)
                    if isinstance(parsed_txt, dict):
                        content_list[0] = content_list[0].model_copy(
                            update={
                                "text": _json.dumps(
                                    {
                                        **parsed_txt,
                                        "workspace_url": ws_url,
                                    }
                                )
                            }
                        )
                        updates["content"] = content_list
                except Exception:
                    pass

    if not updates:
        return res
    return res.model_copy(update=updates)
