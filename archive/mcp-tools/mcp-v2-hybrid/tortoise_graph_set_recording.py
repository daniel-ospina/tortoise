# Archived mcp-tool `tortoise_graph_set_recording` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_graph_set_recording'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_graph_set_recording",
        id="surface.graph_set_recording",
        description="Set or clear a graph's session-recording override (#2302) — the MCP "
                    "twin of PATCH /v1/graphs/{graph_id} (recording), sharing the same "
                    "hosted_api core so the surfaces never drift. recording: true/false "
                    "sets the per-graph override, null removes it (inherit the team "
                    "default — never flips a team ON). Requires hosted mode + a "
                    "team:manage-scoped key (or legacy full-access) — the capture 409 "
                    "('Session recording is disabled for this graph') routes agents here; "
                    "call this tool to turn recording back on, then retry the capture.",
        risk="admin",
        http_policy=True,
        # Custom handler in mcp_server.py (ContextVar auth gate); the REST twin
        # is the hand-written PATCH /v1/graphs/{graph_id} in hosted_api.py — no
        # rest_spec so the router adapter never double-registers it.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_graph_set_recording(recording: bool | None,
                                 graph_id: str | None = None) -> dict:
    """Set or clear a graph's session-recording override (#2302) — the MCP
    twin of PATCH /v1/graphs/{graph_id} (recording), sharing the SAME
    hosted_api core (``_apply_graph_recording_override``) so the two
    surfaces can never drift on permission, semantics, or storage.

    recording: true|false sets the per-graph override; null removes it
    (inherit the org default — a null never flips an org ON, #1927
    default-ON preserved). Requires hosted mode + the same management
    permission as the REST PATCH: a team:manage-scoped key (or the legacy
    full-access class) — graph data scopes alone are NOT enough. A
    graph-bound owner-minted manager key may set ANY graph in the org
    (explicit graph_id), incl. the DEFAULT graph ('default').

    graph_id: the graph to change; when omitted, the calling key's OWN
    bound graph is the target (the override the capture 409 gate reads),
    else the org DEFAULT graph ('default').

    The capture 409 ("Session recording is disabled for this graph")
    routes agents here — call this tool to turn recording back on, then
    retry the capture. Returns {graph_id, recording}; errors return
    {error, status} (403 missing scope, 404 unknown graph, 422 bad body).
    """
    from tortoise.mcp_auth import (
        SELFHOST_ORG_ID,
        _current_graph_id,
        _current_legacy_full_access,
        _current_org_id,
        _current_scopes,
    )
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        # stdio / self-host HTTP: the per-graph override is control-plane
        # state with no local registry row to write — honest error, never a
        # silent local no-op (capture-tool parity).
        return _SafeError({"error": "graph recording is a hosted control-plane "
                                      "setting — requires hosted mode"})
    gid = graph_id or (_current_graph_id.get() or "default")
    # Permission gate mirrors the REST PATCH key branch: team:manage (or
    # the legacy full-access class). Graph data scopes alone 403.
    scopes = _current_scopes.get()
    legacy = bool(_current_legacy_full_access.get())
    if not (legacy or scopes is None or "team:manage" in (scopes or [])):
        return _SafeError({"error": "Missing team:manage scope — per-graph recording "
                                      "is a team-management setting (mirror of "
                                      "PATCH /v1/graphs/{graph_id})", "status": 403})
    # #17317 audit: an asymmetric / project-narrowed / graph-bound credential
    # must not flip recording on a graph outside its write grant via this
    # own-selector tool. The legacy graph-bound manager keeps its documented
    # default-graph recovery exception (C6 #2302) but not sibling custom graphs.
    _policy = _mcp_auth.current_effective_policy()
    _cred_policy = _mcp_auth.current_credential_policy()
    _bound_id = _mcp_auth._current_cred_bound_graph_id.get()
    _is_asym = _mcp_auth._current_read_scope_asymmetric.get()
    if _is_asym or _policy != _cred_policy or _bound_id:
        from tortoise.key_permissions import can_write_graph
        _target_real = gid
        if gid == "default" or not (isinstance(gid, str) and gid.startswith("g_")):
            try:
                _rows = _mcp_auth.reachable_graph_rows(org_id)
            except Exception:
                _rows = []
            if gid == "default":
                _drow = next((r for r in _rows
                              if (r.get("kind") or "") == "default"), None)
                _target_real = (_mcp_auth._row_real_id(_drow) if _drow else None) \
                    or _mcp_auth._current_default_graph_id.get()
            else:
                _row = next((r for r in _rows
                             if r.get("graph_id") == gid
                             or r.get("stable_id") == gid), None)
                _target_real = _mcp_auth._row_real_id(_row) if _row else gid
        _allowed = can_write_graph(_policy, _target_real)
        if (not _allowed and gid == "default" and not _is_asym
                and _policy == _cred_policy
                and not _mcp_auth._current_project_narrowed.get()
                and _bound_id and "team:manage" in set(scopes or [])
                and "graphs:write" in set(scopes or [])):
            _allowed = True
        if not _allowed:
            return _SafeError({
                "error": ("This credential cannot change recording for that "
                          "graph — it is outside the key's write grant."),
                "status": 403})
    from tortoise.hosted_api import (
        GraphRecordingPatch,
        _apply_graph_recording_override,
    )
    from tortoise.hosted_api import (
        HTTPException as _HTTPException,
    )
    key_ctx = {
        "org_id": org_id,
        "key_id": "mcp",
        "scopes": list(scopes) if scopes is not None else None,
        "legacy_full_access": legacy,
        "session_user_id": None,
    }
    try:
        # Strict bool/null (no truthy-string coercion) — REST body parity.
        body = GraphRecordingPatch(recording=recording)
    except Exception as e:
        return _SafeError({"error": f"recording must be true, false or null ({e})",
                           "status": 422})
    try:
        import asyncio
        return asyncio.run(
            _apply_graph_recording_override(gid, body, org_id, key_ctx))
    except _HTTPException as e:
        # #16026: split from the catch-all below for the same reason as the
        # capture tool — a refusal WE raised keeps its status/detail; a foreign
        # exception carries neither and must not be classified by
        # `.status_code` off an arbitrary object.
        #
        # ⛔ RENDERED, NOT `str()` (#11231): a dict detail stringified to a Python
        # repr on an agent surface, and the typed facts (the class, the wait) were
        # dropped. One renderer for every `detail` this module surfaces.
        return _SafeError(_detail_envelope(e.status_code, e.detail))
    except Exception as e:
        # #16026: fail closed. The raw text is a control-plane/graph message.
        from tortoise.hosted_errors import record_hosted_fault

        ref = record_hosted_fault(
            surface="mcp_graph_set_recording", raw=e, org_id=org_id,
            exc_info=True)
        return _SafeError({
            "error": ("The recording setting could not be changed on the "
                      f"server ({ref}). Retry it — if this continues, quote "
                      "the reference when you report it."),
            "status": 500,
            "error_ref": ref,
        })
