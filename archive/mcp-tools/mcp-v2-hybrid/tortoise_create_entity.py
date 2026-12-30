# Archived mcp-tool `tortoise_create_entity` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_entity'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_entity",
        id="surface.create_entity",
        description="Create an entity — type: subject|object|event|document|point|diary. "
                    "Event entities wire about* edges from aboutSubject/aboutObject/"
                    "aboutPoint/aboutDocument props. Returns {node, nudges, "
                    "advisories?} — nudges suggest IMPL/NAND/mitigate connections "
                    "to related Points; advisories notes a write that declared no "
                    "source and no provenance (advisory only, never a block). "
                    "For type='document', declaring extractedFrom materializes "
                    "the :Source (#8171); on subject/object/event it is inert "
                    "and an extracted_from_inert advisory is returned. "
                    # ⛔ A LIVE DESCRIPTION MAY NOT NAME A RETIRED DOOR — a grant-based
                    # client builds its tool grant from `tools/list`, so a retired
                    # name here is a call it can never make
                    # (`tests/test_9664_capstone_connector_to_record.py` is the pin,
                    # and it caught exactly this when the arms landed). The
                    # ABSORPTION is recorded where a reader looks it up — the retired
                    # name's own `RETIRED_USE_INSTEAD` pointer, served by the shim —
                    # while this description states what the arm DOES.
                    "type='point' writes a belief: `name` is the claim's "
                    "content and props={\"pointKind\": ...} is the kind "
                    "(default 'statement'); dedup defaults to True, so a repeat "
                    "folds into the existing point by content. type='diary' writes "
                    "a journal entry pinned to kind 'diary': `name` is the entry "
                    "and props carries authoredBy (required), topic and wing.",
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="create_entity",
        # #11609: `POST /v1/points` is the REST twin of the POINT arm, and the
        # registry entry is where the surface records that pairing — so the spec
        # MOVES here when `tortoise_create_point` retires, exactly as
        # `POST /v1/dream` moved onto `tortoise_refresh_confidence` when
        # `tortoise_dream` retired. Leaving it behind would delete the route from
        # `FastAPIRouterAdapter`'s registry-derived set
        # (`tests/test_tool_registry.py::TestFastAPIRouterAdapter` asserts
        # `("POST", "/v1/points")` is registered) and would leave the surface
        # claiming a REST route no advertised tool answers. ⚠️ The route the
        # SERVERS actually serve is hand-written (`hosted_api.py`'s
        # `@app.post("/v1/points")`, `selfhost_api.py`'s router) and is untouched
        # by this — the spec is the surface RECORD, and it stays with the door
        # that covers the capability.
        rest_spec=RestSpec(method="POST", path="/v1/points",
                           request_model="CreatePointRequest",
                           response_model="PointResponse"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_entity(type: str, name: str, props: Any = None,
                           goalState: str | None = None) -> dict:
    """Create an entity — type: subject|object|event|document.

    ``goalState`` (#13110) is the goal's ACHIEVEMENT state — the closed
    vocabulary ``sdk.GOAL_STATE_VALUES``, a SEPARATE axis from the lifecycle
    ``status``. Declared here because this is the CANONICAL create door: the
    surface record has recommended merging ``tortoise_create_object`` into it
    (`config/surface-manifest.yml`, `docs/product/mcp-sdk-surface.md` §“absorbs
    4”), so declaring the field only on the alias would leave the recommended
    door without it — and would drop the declaration the day the alias is
    merged. ``props`` stays third for positional compatibility; the vocabulary
    and the ``None`` rules are the same as ``tortoise_create_object``'s.

    Event entities wire about* edges from aboutSubject/aboutObject/aboutPoint/
    aboutDocument props. Returns {node, nudges} — nudges suggest IMPL/NAND/
    mitigate connections to related Points (advisory, not enforced).

    Also returns ``advisories`` when the write lands with no source this door
    can honour — no materializable ``extractedFrom`` — ADVISORY only, it never
    blocks the write. A ``session_id`` or ``sourceKind`` does NOT count: only
    ``create_point`` derives a source from a session_id, and ``sourceKind`` is
    not stored on these nodes. MATERIALIZATION IS DOCUMENT-ONLY: for
    ``type='document'``, pass ``props={"extractedFrom": "session:<session_id>"}``
    explicitly and the ``:Source`` is materialized for you (#8171). For
    subject/object/event a declared ref is INERT — no ``:Source`` is created and
    the response carries an ``extracted_from_inert`` advisory instead.
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    if goalState is not None:
        props = {**(props or {}), "goalState": goalState}
    # ⛔ THE TAG GUARD THE RETIRED DOOR CARRIED (#13556 review N2a). #329's batch
    # cap and value rules lived ONLY in `tortoise_create_point`'s handler, so the
    # door's retirement would have left the advertised point-write path
    # accepting an unbounded tag list and non-string tags — a quota limit failing
    # OPEN, which is not a tidy-up. Gated on the POINT-SHAPED arms alone: the tag
    # list reaches `create_point` from nowhere else on this door.
    if str(type or "").strip().lower() in _POINT_SHAPED_ENTITY_TYPES:
        _tag_error = _tag_gate(props)
        if _tag_error:
            return _SafeError(_tag_error)
    result = _safe(_quota_gated(_get_org_sdk().create_entity, "points",
                                # R1 (#308) — the retired doors' abuse weight,
                                # decided by the arm the call lands on (N2b).
                                abuse_weight=_container_abuse_weight,
                                # #13829 / #16385 — per-call predicate covering
                                # all six canonical entity arms (point, diary,
                                # subject, object, event, document), each of
                                # which commits record-first and consumes
                                # `cache_fold_denial`; unknown arms stay False.
                                truth_carried=_container_truth_carried),
                   type, name, **(props or {}))
    # ⛔ THE ONBOARDING OBSERVATION MOVED WITH THE DOOR (#11609 lane P1).
    # `tortoise_create_point` carried TWO things: the node write and the
    # server-side completion signal (`_maybe_onboarding_auto_complete`). This
    # container had only the first, so retiring the door without this block
    # would have absorbed the node and DROPPED the signal — "file your first
    # memory" would stop flipping the dashboard to Connected for every harness
    # that follows the ADVERTISED call, which is now the only call a grant-based
    # client can make. It is #394's lesson exactly (`create_document`'s
    # `_link_source` half was lost in the move and had to be restored): a
    # retirement is legal when the container does EVERYTHING the door did.
    #
    # POINT-SHAPED ARMS ONLY, and `point` alone within them (#13556 review F2):
    # `tortoise_create_point` observed an onboarding step, while
    # `tortoise_diary_write` — the door `type="diary"` absorbs — never did, so
    # observing for the diary arm would be a product behaviour change smuggled
    # into a retirement (a diary entry flipping the dashboard to Connected).
    # `subject`/`object`/`document`/`diary` never observed and must not start;
    # `event` observes ONLY persisted decision events (#15763) — see below.
    #
    # #3926: gate on the typed failure result, never on key presence — a user
    # prop named "error" must not suppress the observation.
    if not isinstance(result, _SafeError):
        _entity_type = str(type or "").strip().lower()
        _node = result.get("node") if isinstance(result, dict) else None
        if _entity_type in _OBSERVING_ENTITY_TYPES:
            # Read the PERSISTED kind (the arm returns the node it wrote), never the
            # one that was asked for — the same rule `tortoise_create_point` applies
            # two hundred lines up, because the kind guard can re-route it (#9287).
            _recorded_kind = (_node.get("pointKind")
                              if isinstance(_node, dict) else None)
            _maybe_onboarding_auto_complete(
                decision_observed=(str(_recorded_kind or "").strip().lower()
                                   in DECISION_SHAPED_POINT_KINDS))
        elif _entity_type == "event":
            # #15763 (#15147): the live decision model records a decision as an
            # :Event with eventKind 'decision' (or namespaced 'core:decision')
            # rather than a Point. Observe ONLY persisted decision events so
            # ordinary events (meeting, deployment, etc.) still observe nothing.
            _recorded_event_kind = (_node.get("eventKind")
                                    if isinstance(_node, dict) else None)
            if _is_decision_event_kind(_recorded_event_kind):
                _maybe_onboarding_auto_complete(decision_observed=True)
    return result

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
