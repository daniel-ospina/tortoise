# Archived mcp-tool `tortoise_graph_overview` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_graph_overview'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_graph_overview",
        id="surface.graph_overview",
        description="What is in this memory graph and how it is shaped — ONE orientation "
                    "call (#4282 row 6). section: taxonomy|structure|structure_check|"
                    "pointkinds|tags|sources|namespaces|graphs|topics|health|status|"
                    "stale (the consolidated list_*/status/health zoo); validate_domain "
                    "(requires domain); audit (optional point_kinds); dream_health. "
                    "Omit section → a compact combined summary in the same envelope "
                    "this family has always returned. topics requires entity_id; "
                    "stale takes days (default 30) and limit (default 50).",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches per section)
    ),

# ── verbatim from tortoise/mcp_server.py ──

async def _await_under_mcp_wait_bound(name: str, arguments, *, version,
                                     graph_ref: str | None = None):
    """Await the real tool dispatch under the transport wait bound (#3834).

    On breach the caller gets a legible refusal that REUSES the shipped
    vocabulary: the message and the advertised delay come from the SINGLE module
    both surfaces read (``mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE`` /
    ``mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S``), and ``retry_after`` rides the
    result.

    ⚠️ Why the refusal is a ``CallToolResult(isError=True)`` and NOT a JSON-RPC
    ``error`` object: the MCP SDK's ``tools/call`` handler wraps every handler
    exception except ``UrlElicitationRequiredError`` into exactly that shape
    (``mcp/server/lowlevel/server.py::_make_error_result``), so a raised
    ``McpError`` loses its code and ``data`` on this surface. The result channel
    is the only one the SDK exposes once the SSE stream has started; carrying
    the same message plus ``error.data.retry_after`` inside the result keeps the
    retry signal shipped WITH the bound instead of dropping it.

    On the TIMEOUT path the dispatch is ABANDONED, never cancelled: cancelling
    an ``asyncio`` await runs every ``finally`` the handler owns, and would also
    release this seam's #2850 gauge hold (``_hold_mcp_dispatch_after_request``)
    while the dispatched work is still in flight — the exact
    busy-misread-as-idle the hold exists to prevent. (The SDK-closing
    ``finally`` that makes an early cancel destructive is a fact about the
    hosted handlers in ``hosted_api`` — #2988 / #3718 — not about this module.)
    On the CANCELLATION path the opposite holds — the cancellation is propagated
    INTO the dispatch, as the direct await this wrapper replaced did, so the
    tool's own cancellation cleanup runs.

    ``graph_ref`` is the `graph` argument the CALLER named, already popped off
    ``arguments`` (#9340). It is resolved INSIDE the dispatch task — see
    ``_scoped_dispatch`` (#9762): resolving it before the task is created makes
    an already-refused request raise a graph error under a spent deadline, and
    applies the scope to the caller's context.
    """
    t0 = _time.perf_counter()
    # #3834 F1: spend the TRANSPORT's REMAINING deadline, not a fresh one. The
    # caller-visible wait is pre-SSE cost + bound; a fresh bound here makes it a
    # SUM, and a slow org resolution can push the total past the client budget
    # with no legible refusal. ``_time.monotonic()`` matches the middleware's
    # clock (``time.monotonic``), NOT this function's ``perf_counter`` t0.
    arrival = _wait_bound_arrival()
    if arrival is None:
        remaining = float(_mcp_auth._TRANSPORT_WAIT_BOUND_S)  # stdio / no HTTP request
    else:
        remaining = max(
            0.0, _mcp_auth._TRANSPORT_WAIT_BOUND_S - (_time.monotonic() - arrival))
    # #4055: the mono-clock reference the cold-setup exemption attributes a
    # one-time embedder load to — the transport arrival when there is one, else
    # this seam's entry. Same clock as ``_wait_bound_arrival`` and
    # ``EmbeddingModel``'s own stamp.
    setup_ref = arrival if arrival is not None else _time.monotonic()
    # #3834 F-2: the transport already refused AND answered this request (a
    # pre-SSE stall, where pre-SSE cost >= bound and this seam's remaining
    # deadline was 0). Read here to decide whether to schedule ANYTHING: the
    # writer is ``hosted_api.WaitBoundMiddleware``, whose own ``task.done()`` /
    # ``response_started`` guards have already run, so a flag set at this point
    # means the caller holds a refusal and the dispatch's result is unreachable.
    # ⚠️ The flag CAN still flip LATER on a transport that does not start its
    # response before dispatching (fastmcp's ``json_response`` mode), which is
    # why the emit site re-reads it — neither read subsumes the other.
    transport_refused = _wait_bound_refused()
    if transport_refused:
        # #9762: do not even schedule the dispatch. Its result is unreachable
        # (the middleware dropped the SSE response and answered the caller), so
        # starting it would issue the control-plane read the `graph` resolution
        # performs — and, for a WRITE tool, mutate state on behalf of a caller
        # that was told the request had been refused. The refusal returned here
        # is the one the caller's transport already sent; nothing is emitted,
        # because the middleware's event is the truthful record.
        _log.debug(
            "MCP tools/call %s already refused at the transport; this seam's "
            "refusal is redundant and no dispatch is started",
            _mcp_auth._sanitize_for_log(name))
        return _wait_bound_refusal_result(name, arguments, dispatched=False)
    safe_name = _mcp_auth._sanitize_for_log(name)
    org_id_for_outcome = _current_org_id.get() or ""
    # Target is the ROUTE path, matching WaitBoundMiddleware's computation so
    # the same /mcp request joins its breach/outcome rows consistently; the
    # tool name rides its own prop.
    idem_fp = _mcp_auth.wait_bound_idempotency_fingerprint(
        org_id_for_outcome, "/mcp", _wait_bound_idempotency_key(arguments))
    if arrival is not None:
        wait_state = _wait_bound_state()
        if isinstance(wait_state, dict):
            # Publish the identity BEFORE waiting so an outer middleware refusal
            # that fires while this seam is still waiting can emit a breach row
            # matching this dispatch's outcome row (org/tool/fingerprint).
            wait_state[_mcp_auth.WAIT_BOUND_IDENTITY_STATE_KEY] = {
                "org_id": org_id_for_outcome,
                "tool_name": safe_name,
                "idempotency_fingerprint": idem_fp,
            }
    # #4055 (P2): bind an opaque owner token for this dispatch, then create the
    # dispatch task INSIDE the binding so it copies the token. A one-time
    # embedder load this dispatch triggers stamps that token as the load's
    # owner; the shared wait admits the cold-setup exemption only for a load
    # THIS dispatch owns, never a concurrent request's.
    from tortoise.embeddings import request_load_owner
    owner = object()
    # #16154: capture the per-exchange parent and create an independent child
    # signal BEFORE task creation, only for a recognized hosted MCP search /
    # issue read. The child (or None for any other tool / stdio) is bound for
    # the task's copied context and reset immediately after task creation; the
    # pending ticket keeps the signal object itself.
    _parent_refusal = _current_transport_signal()
    _child_refusal = (
        _parent_refusal.child()
        if _parent_refusal is not None and name in _QUERY_REFUSAL_TOOLS
        else None)
    with request_load_owner(owner):
        # #9762: a graph-bearing dispatch is created from `_scoped_dispatch`,
        # so the resolution rides the task that owns the scope. A call that
        # named no graph dispatches directly — the fast path pays nothing.
        _discovery_no_plan = (
            name == "tortoise_list_graphs"
            or (name == "tortoise_graph_overview"
                and isinstance(arguments, dict)
                and arguments.get("section") == "graphs")
        )
        _needs_scope_plan = (
            graph_ref is not None
            or (not _discovery_no_plan
                and bool(getattr(_mcp_auth.current_effective_policy(),
                                 "is_restricted", False)))
        )
        dispatch = (_dispatch_with_ui_enrichment(
            name, arguments, version=version) if not _needs_scope_plan else
            _scoped_dispatch(name, arguments, graph_ref, version=version))
        # #10749: bind the DEADLINE THIS seam is about to enforce, so a handler that
        # owns its own bounded phases (tortoise_health) can clamp them under it
        # instead of re-deriving a deadline from the arrival stamp — which does not
        # exist on stdio or the self-hosted apps even though the bound still applies.
        # An absolute deadline rather than the `remaining` duration on purpose: the
        # seam's `wait_for` clock starts HERE, so the handler must deduct whatever this
        # dispatch spends before it clamps (measured: a 4.0 s graph-resolution spend made
        # the duration shape grant an allowance whose worst case was 13.5 s inside 10.0 s).
        # Set BEFORE the task is created so the task's copied context carries it; the
        # reset below touches only this frame's binding, never the task's copy.
        #
        # ⚠️ THE THREAD HOP IS PART OF THE CONTRACT (cycle-6 review, P3). The tool bodies are
        # SYNC callables, and fastmcp runs a sync callable via `anyio.to_thread.run_sync` with
        # the default `abandon_on_cancel=False` — which is what propagates this ContextVar onto
        # the worker thread (fastmcp/utilities/async_utils.py: "properly propagates
        # contextvars"). A dispatch change to a bare `loop.run_in_executor` would NOT copy the
        # context (cpython#78195 — the reason `hosted_api.py:460` and `tortoise/quota.py:2376`
        # already say so), the body would read `None`, and #10749's unclamped tail would return
        # SILENTLY. `test_the_REAL_hop_hands_the_tool_body_a_clamped_allowance` is the guard for
        # exactly that class, and it is the ONLY one: it awaits the real chain and asserts the body
        # ran on a different thread. ⛔ DO NOT restate a case count here (cycle-4 review, P3 — and a
        # fresh review of the final head, P2, because that first correction left the counts in): this
        # comment has carried a count before and it went stale on every review round that added a
        # pin, which is BY DESIGN — the counts move, the RATIO does not. The ratio is the fact:
        # mutating this seam to a bare `run_in_executor` leaves that ONE case red, while losing the
        # deadline reds MANY. Keep that one case if this seam changes; the same dependency is
        # relied on at ``tortoise_session_capture``'s cancellation note.
        bound_token = _WAIT_BOUND_DEADLINE.set(_time.monotonic() + remaining)
        try:
            with _bind_read_refusal(_child_refusal):
                task = asyncio.ensure_future(dispatch)
        finally:
            _WAIT_BOUND_DEADLINE.reset(bound_token)
    try:
        # ``wait_for`` + ``shield`` rather than ``asyncio.wait`` — the same
        # primitive choice as ``hosted_api.WaitBoundMiddleware.__call__``. The
        # seam's cost is NOT the waiter: measured, the two are cost-neutral (same
        # trivial coroutine — ``wait_for(shield)`` 198 µs p50 vs ``asyncio.wait``
        # 199 µs p50, identical 53.8 µs floor; an inline ``asyncio.timeout`` is
        # 7.7 µs). It is the per-call ``ensure_future`` task indirection —
        # ABANDON-don't-cancel requires owning the task — measured as a dispatch
        # delta of p50 ≈ +0.48 ms, p95 ≈ +1.7 ms vs the unwrapped
        # ``_original_call_tool``. The ``shield`` is what preserves
        # ABANDON-don't-cancel: ``wait_for`` alone cancels the awaited future on
        # timeout, and cancelling here would run the SDK-closing ``finally``
        # under work still using it (#2988 / #3718). #4055: delegated to
        # ``mcp_auth`` so this seam and the REST middleware share ONE wait —
        # including the one-time embedder-setup exemption.
        return await _mcp_auth.await_under_wait_bound(
            task, remaining, reference=setup_ref, owner=owner)
    except asyncio.CancelledError:
        # Outer cancellation (client disconnect, server shutdown, transport
        # teardown). Propagate it INTO the dispatch and await it, so the tool's
        # own cancellation path runs — abandoning here would silently keep a
        # cancelled dispatch alive. Suppress only the child's CANCELLATION; a
        # genuine error from its cleanup must surface.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise
    except TimeoutError:
        if task.done():
            # The dispatch finished as the deadline expired: surface its own
            # result/exception. A handler's ``TimeoutError`` is NOT a wait
            # breach (``asyncio.TimeoutError`` IS builtin ``TimeoutError``).
            return task.result()
        # ``shield`` kept the inner dispatch RUNNING; the breach path below
        # abandons it on purpose.
        pass

    with contextlib.suppress(Exception):
        task._tortoise_wait_bound_safe_failures = _dispatch_safe_failures.get()
    _mcp_auth.attach_wait_bound_outcome_meta(
        task, surface=monitoring.WAIT_BOUND_SURFACE_MCP,
        org_id=org_id_for_outcome, tool_name=safe_name, route_path="/mcp",
        method="POST", idempotency_fingerprint=idem_fp)
    _hold_mcp_dispatch_after_request(task)
    # #3834 F-1: report the interval the bound actually governs — the
    # CALLER-VISIBLE wait, the SAME interval the REST arm's breach event reports
    # (``hosted_api`` uses ``time.monotonic() - transport arrival``). ``t0`` here
    # is THIS seam's entry, which is AFTER pre-SSE (org resolution, rate limit,
    # routing); because the seam spends only the transport's REMAINING deadline,
    # a ``t0``-based interval under-reports by the whole pre-SSE cost. On stdio
    # there is no transport arrival, so the seam-local ``t0`` stands in.
    if arrival is None:
        latency_ms = int((_time.perf_counter() - t0) * 1000)
    else:
        latency_ms = int((_time.monotonic() - arrival) * 1000)
    # #3834 F-3: the tool name is the client-supplied JSON-RPC ``params.name``.
    # On the SCOPED path ``_enforce_mcp_tool_scope`` has already resolved it
    # against the registry (and denies an unregistered name), but on the
    # UNscoped (org-wide / selfhost) path it reaches this seam without any
    # registry-membership guarantee — and the ``mcp_tool_call`` sink is always on,
    # so it is untrusted in the same class of sink the REST arm already sanitizes
    # its route path for. Escape it for the log line (the analytics sink
    # sanitizes its own copy).
    # #10893: WHICH read stage the budget went to — read from the timeline the
    # REST middleware bound around this request (this dispatch task inherits it),
    # so the MCP refusal and the REST refusal of the SAME request cannot describe
    # the same stall two different ways. Two views, on purpose: `stages_view`
    # (telemetry + log, ALWAYS when a timeline is bound) and `wire_stages`
    # (the refusal body, only once the read actually started — see
    # `read_stages.ReadStages.wire_snapshot`). ``None`` when nothing is bound
    # (stdio MCP, an in-process SDK call): both calls below then add nothing,
    # keeping those refusals byte-identical to the pre-#10893 shape.
    from tortoise.read_stages import stage_view as _read_stage_view
    from tortoise.read_stages import stage_wire_view as _read_stage_wire_view
    stages_view = _read_stage_view()
    if stages_view is not None and not stages_view.get("error_class"):
        stages_view["error_class"] = "TimeoutError"
    wire_stages = _read_stage_wire_view()
    # #3834 F-2 / #9762: RE-READ the flag here, not only at entry. The entry
    # short-circuit only sees a refusal that already happened; a transport that
    # does not start its response before dispatching (fastmcp's
    # ``json_response`` mode) can still reach the middleware's refusal branch
    # WHILE this seam waits, and then the middleware's event is again the
    # truthful one — emitting here would be the duplicate F-2 exists to prevent.
    if _wait_bound_refused():
        # The transport's warning already covers this request; a second
        # "refusing legibly" warning would describe a refusal the middleware
        # delivered, not this seam.
        _log.debug(
            "MCP tools/call %s refused at the transport while this seam "
            "waited; this seam's refusal is redundant", safe_name)
    else:
        # #16154: snapshots above are already captured; publish the FINAL inner
        # timeout for this child before handing off the refusal. A later refusal
        # can then omit only still-pending inputs of THIS dispatch.
        if _child_refusal is not None:
            _child_refusal.publish()
        # The SAME breach writer the REST arm uses — one emit site, one prop
        # vocabulary — scheduled OFF the loop (see
        # ``_emit_mcp_wait_bound_breach_off_loop``): the fast path must not pay
        # a ``hosted_api`` import, and neither must the breach path, where that
        # import froze the loop and delivered the refusal seconds late.
        _emit_mcp_wait_bound_breach_off_loop(
            _current_org_id.get() or "", latency_ms, name,
            stages=stages_view, idempotency_fingerprint=idem_fp)
        from tortoise.read_stages import log_suffix as _stage_log_suffix
        _log.warning(
            "transport wait bound (%.0fs) exceeded: MCP tools/call %s — "
            "refusing legibly%s idempotency_fingerprint=%s",
            _mcp_auth._TRANSPORT_WAIT_BOUND_S, safe_name,
            _stage_log_suffix(stages_view), idem_fp)
    return _wait_bound_refusal_result(name, arguments, stages=wire_stages)

# ── verbatim from tortoise/mcp_server.py ──

def _enforce_mcp_tool_scope(name: str) -> None:
    """C5 #2114 (D-C5-3, MCP half): pre-filter scope gate at the tool-call
    boundary — the single dispatch point every tenant tool call crosses.

    - legacy full-access keys (scopes None OR legacy_full_access) and OAuth/
      session resolutions (scopes None) pass the scope allowlist — but the
      credential's effective (credential ∩ project-narrowing) policy still
      gates writes/reads when project routing disabled them (#17317).
    - a SCOPED key is enforced: the tool's registry entry carries `risk`, from
      which the `writes` permission is DERIVED (#4122) — `write` / `destructive` /
      `admin` need graphs:write, `read` AND `maintenance` need only graphs:read
      (write implies read — graphs:write satisfies reads). `maintenance` is the
      read-through tier: a tool that refreshes stored state but is permissioned as
      a read. `WRITE_TOOL_NAMES` is the derived view of that flag (#4170).
    - an UNRESOLVABLE name is DENIED (`AuthorizationError`), never served as a
      read. The old else-branch treated any name missing from the parallel
      write list as a read, so a writer absent from that list was reachable by
      a graphs:read-only key (#4170).
    - deleg=0 children without a data scope never reach here (the
      middleware rejects them at resolution); deleg=0 children WITH a data
      scope are routed to their own graph by _get_org_sdk and enforced
      here like any scoped key.
    - an asymmetric read-only credential's effective policy has
      `read_mode="none"` when the read grant is exhausted — refused here before
      any dispatch, and a maintenance-tier tool is never allowed to mutate a
      graph the policy cannot read.

    Raises AuthorizationError (mapped to an authz error result + classified
    auth_error by _classify_mcp_call_error) — same failure family as the
    middleware's KEY_NOT_USER_MINTED / SUSPENDED signals."""

    scopes = _current_scopes.get()
    legacy = bool(_current_legacy_full_access.get())
    policy = _mcp_auth.current_effective_policy()
    entry = get_tool_by_name().get(name)
    _args = _CURRENT_TOOL_ARGS.get()
    _is_graphs_discovery = (
        name == "tortoise_list_graphs"
        or (name == "tortoise_graph_overview"
            and isinstance(_args, dict)
            and _args.get("section") == "graphs")
    )
    if scopes is None or legacy:
        if entry is not None:
            if entry.writes and policy.write_mode == "none":
                raise AuthorizationError(
                    f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
            if not entry.writes and policy.read_mode == "none":
                if (_is_graphs_discovery
                        and policy.write_mode != "none"):
                    return
                raise AuthorizationError(
                    f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_READ_LEAD}{name}.")
        return
    have = set(scopes)
    if entry is None:
        # #4170: an unresolvable name is DENIED, never served as a read. The
        # default used to be "read", so a write missing from the parallel list
        # was reachable from a graphs:read-only key.
        raise AuthorizationError(
            f"{_mcp_auth._REFUSAL_AUTHZ_UNKNOWN_TOOL_LEAD}{name} — denied "
            "(not present in the registry).")
    if entry.writes:
        if "graphs:write" not in have:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_WRITE_SCOPE_LEAD}{name}.")
        if policy.write_mode == "none":
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
        if (_mcp_auth._current_cred_bound_graph_id.get() is None
                and _mcp_auth._current_read_scope_asymmetric.get()):
            # Mirror of the REST `_require_scope` malformed-row refusal (#17317):
            # an unbound write + asymmetric read scope must never write.
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
    else:
        if "graphs:read" not in have and "graphs:write" not in have:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_READ_SCOPE_LEAD}{name}.")
        if policy.read_mode == "none":
            if (_is_graphs_discovery
                    and policy.write_mode != "none"):
                return
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_READ_LEAD}{name}.")

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_graph_overview(section: str | None = None,
                            entity_id: str | None = None,
                            days: int = 30,
                            limit: int = 50,
                            domain: str | None = None,
                            point_kinds: list[str] | None = None,
                            read: str | None = None,
                            source: str | None = None,
                            set: str | None = None,
                            decision: str | None = None) -> Any:
    """What is in this memory graph and how it is shaped (#4282 row 6).

    The approved container name for the orientation family. `section` selects the
    view; every value dispatches to the tool body it replaces, so the absorbed
    doors and this one cannot disagree:

      taxonomy | structure | structure_check | pointkinds | tags | sources |
      namespaces | graphs | topics | health | status | stale        (`overview`)
      validate_domain   requires `domain`   — was `tortoise_validate_domain`
      audit             takes  `point_kinds` — was `tortoise_audit`
      dream_health                           — was `tortoise_dream_health`

    `structure_check` is the one section whose own door this batch ALSO retired
    (`tortoise_check_structure`, #11609 lane P11): that read is the member with a
    WRAP envelope (`-> list[dict]`), and this container returns `Any`, so the
    door's retirement is only safe because `_row_section_envelope` builds the SAME
    `{"result": [...]}` envelope here BY HAND — which is what carries the #8482
    failure repair now that no annotation does. The section and the door return
    the same rows, and that equality is measured on the wire by
    `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`.

    Omit `section` → the compact combined summary `tortoise_overview` returned.
    That default is deliberately UNCHANGED by this consolidation: the four
    argument-taking or newly-absorbed sections stay out of it
    (`_OVERVIEW_SUMMARY_SKIP`), so a caller who passes no section sees exactly the
    envelope it saw before.
    """
    return tortoise_overview(section=section, entity_id=entity_id, days=days,
                             limit=limit, domain=domain,
                             point_kinds=point_kinds, read=read, source=source,
                             set=set, decision=decision)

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
