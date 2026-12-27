# Archived mcp-tool `tortoise_link_entities` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_link_entities'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_link_entities",
        id="surface.link_entities",
        description="Connect two nodes — the relation decides HOW: `wasDerivedFrom` -> derivation; "
                    "`IMPL`/`NAND` without operator=true -> bare direct edge; "
                    "`supports`/`refutes`/`mutuallySupportive`/`mutuallyExclusive` or operator=true -> "
                    "carrying operator Point; a LIST of targets -> one operator fan-out with `semantics`; "
                    "`references` + entity_label -> provenance (sourceVersion anchored); else plain typed edge. "
                    "Keywords an arm cannot record are refused, never dropped. Optional idempotency_key "
                    "(#13173) replays the original result; omitted keeps existing behavior.",
        risk="write",
        http_policy=True,
        sdk_method="link_entities",
    ),

# ── verbatim from tortoise/mcp_server.py ──

async def _wrapped_call_tool(name: str, arguments: dict[str, Any] | None = None, *,
                             version=None, run_middleware: bool = True):
    """Telemetry-instrumented single dispatch point (installed as mcp.call_tool).

    Emits one mcp_tool_call analytics event per client tool call — the ``status``
    vocabulary is documented at ``_emit_mcp_tool_call_telemetry`` — with
    latency measured around the tool execution only (transport auth runs
    before this point and is excluded).

    ⛔ NO ``task_meta`` PARAMETER, and its absence is not an oversight: ``mcp`` 2.x
    removed task-augmented ``tools/call`` from ``FastMCP.call_tool`` (fastmcp 4.x
    routes background work through Docket instead), so forwarding the argument became
    a ``TypeError`` on THIS seam — every dispatch that resolved a graph raised before
    reaching the tool (#15311). Our tools never used task metadata (the #888 evidence
    window runs normal synchronous clients), so the fix is to mirror the API we
    wrap rather than keep a parameter nothing can supply.
    """
    if not run_middleware:
        from tortoise.read_stages import note as _note_stage
        _note_stage("dispatch")
        return await _original_call_tool(name, arguments, version=version,
                                         run_middleware=False)
    org_id = _current_org_id.get() or ""
    # #17224: capture only the opaque correlation shape (tool + one target id)
    # before dispatch mutates arguments; the DB correlator runs off this path.
    _feedback_signal = None
    _feedback_tenant = None
    try:
        from tortoise import memory_feedback as _memory_feedback
        _feedback_signal = _memory_feedback.sanitize_tool_call_signal(
            name, arguments)
        if _feedback_signal is not None:
            from tortoise.record_writer import (
                current_record_tenant,
                record_tenant,
            )
            _feedback_tenant = current_record_tenant() or record_tenant()
    except Exception:
        _feedback_signal = None
        _feedback_tenant = None
    # #16894: the hosted MCP request's retrieval tally was armed by
    # RetrievalMeteringMiddleware around /mcp; bind the resolved org at the
    # single tool-dispatch point so EVERY hosted MCP read (including tools that
    # bypass the write-only _quota_gated gate) attributes its work at flush.
    # The selfhost HTTP transport stamps the placeholder org and sets
    # ``_selfhost_transport``; that TRANSPORT flag is the authoritative
    # exemption (the org VALUE is never the sole key — a hosted org whose raw
    # id is "selfhost" is legal and is bound by OrgResolutionMiddleware). The
    # placeholder-value arm is retained only for callers/tests that set
    # ``_current_org_id`` without the flag; unset (stdio) orgs stay unbound too.
    from tortoise.transport import _selfhost_transport
    if (org_id and org_id != SELFHOST_ORG_ID
            and not _selfhost_transport.get()):
        from tortoise import retrieval_metering as _retrieval_metering
        _retrieval_metering.bind_org(org_id)
    # #2050: budget BEFORE the scope gate — the REST twin charges before its
    # scope check too, so the two surfaces agree on what consumes budget.
    await _check_mcp_op_budget(name, org_id)
    _arg_tok = _CURRENT_TOOL_ARGS.set(arguments if isinstance(arguments, dict) else None)
    try:
        _enforce_mcp_tool_scope(name)
    finally:
        _CURRENT_TOOL_ARGS.reset(_arg_tok)
    maybe_record_mcp_read(
        name, org_id, _current_org_limits.get(),
        # REVIEW-FIX P2 (#4057): `arguments` is the raw PRE-validation dict, and
        # this metering runs BEFORE the dispatch. So a tool that does not
        # declare `dry_run` — whose schema will REJECT that key — would be
        # recorded as a READ the caller never performed. Gate on the declared
        # preview set, not on key presence in untrusted input.
        #
        # ⛔ AND READ THE SPELLING THE WAY THE HANDLER WILL (`_coerces_to_true`),
        # not with `bool()`: `bool("false")` is True while pydantic coerces
        # `"false"` to False, so the raw-dict truthiness counted a call that
        # WRITES as a preview read — the same raw-dict trap `_is_preview` and
        # `_arguments_say_preview` each document. Pre-existing for the live
        # `dry_run` tools and reachable for the three retired-but-answering ones
        # this batch added to the set; one predicate closes both (measured:
        # `dry_run="false"`/`"no"`/`"0"` took the WRITE branch and were metered
        # as reads under `bool`).
        dry_run=(
            name in _dry_run_tool_names()
            and _coerces_to_true((arguments or {}).get("dry_run"))
        ),
    )
    status, error_kind, result_count = "ok", None, None
    # #8135: open the per-dispatch failure holder BEFORE the dispatch task is
    # created, so the task's copied context carries this exact list object into
    # the tool body (see `_dispatch_safe_failures`).
    _safe_failure_token = _dispatch_safe_failures.set([])
    t0 = _time.perf_counter()
    # Wave 3B.3: schema-advertised optional/null choice (open decision) and the
    # plain-structural decision predicates' 1-element target list both need the
    # wire arguments shaped for the byte-identical registered handler (the
    # frozen surface manifest pins its code fingerprint).
    if isinstance(arguments, dict):
        if name == "tortoise_write_question":
            if "choice" in arguments and arguments.get("choice") is None:
                arguments = {
                    k: v for k, v in arguments.items() if k != "choice"
                }
        elif name == "tortoise_link_entities":
            _rel = arguments.get("relation")
            if isinstance(_rel, str) and _rel.strip().lower() in (
                    "selectedin", "consideredin"):
                for _key in ("to_id", "target_ids"):
                    _val = arguments.get(_key)
                    if isinstance(_val, list) and len(_val) == 1:
                        arguments = {**arguments, _key: _val[0]}
    try:
        # #9340: scope this dispatch to the graph the CALL named (no-op when it
        # named none). Inside the try so a refusal is classified and counted
        # like every other tool-level failure rather than bypassing the
        # telemetry seam.
        #
        # #9762: the argument is POPPED and VALIDATED here (`_take_graph_argument`
        # refuses a `graph` on a tool that does not target graphs — the handler
        # must also never receive a keyword its signature does not declare) and
        # RESOLVED inside the dispatch task (`_await_under_mcp_wait_bound` →
        # `_scoped_dispatch`). Resolving it here ran before the seam spent the
        # transport's remaining deadline, so on a request the transport had
        # already refused the lookup's `asyncio.timeout(0)` expired and turned
        # the transport's own refusal into a graph `ToolError` (a false
        # `exec_error` row in the `mcp_tool_call` series), and it left the scope
        # set in the CALLER's context after the dispatch.
        # #10084: bound defensively. Every fall-through branch from the refusal
        # arm below classifies non-`ok` (the `raise`, or a wait-bound refusal
        # whose meta marker sets `refused`/`timeout`), so the disclosure guard at
        # the return can never read an unbound name — this is belt-and-braces
        # against a future reordering, not a live path.
        graph_ref: str | None = None
        try:
            graph_ref = _take_graph_argument(name, arguments)
            if graph_ref is not None:
                # #17224: an explicit graph= switches the record tenant inside
                # the dispatch task; the scope captured here is the credential's
                # default graph, so skip the signal rather than attribute it to
                # the wrong graph.
                _feedback_tenant = None
        except ToolError:
            if not _wait_bound_refused():
                raise
            # #9762: the transport already answered this request, so the caller
            # can never receive this tool-level argument refusal — recording it
            # would be the same false `exec_error`/`ToolError` row, just from the
            # validation half instead of the resolution half. Assign the refusal
            # and FALL THROUGH, so the classification below still labels the row
            # (`refused`/`transport_wait_bound`) and the refusal is repaired by
            # the same envelope path as every other one.
            result = _wait_bound_refusal_result(name, arguments, dispatched=False)
        else:
            result = await _await_under_mcp_wait_bound(
                name, arguments, version=version, graph_ref=graph_ref)
        # #3675: the items this call RETURNED. Counted here, before the status
        # classification below, so the row carries the result of the dispatch
        # whether that dispatch succeeded or failed: a transport-wait-bound
        # refusal returns its own `{"error": ...}` result, which is not a
        # collection and therefore counts as None — a refusal never reads as
        # "returned 0 items".
        result_count = _mcp_result_count(result)
        if getattr(result, "meta", None) and result.meta.get(_WAIT_BOUND_META_KEY):
            # #3834: the transport wait bound refused this dispatch. Its own
            # status (not exec_error) so "how often are we breaching 10 s" is
            # answerable from the SAME mcp_tool_call series the bound was
            # justified by.
            if _wait_bound_refused():
                # #3834 F-2: the TRANSPORT already refused and answered this
                # request before this seam could wait on it (pre-SSE cost >=
                # bound, so the remaining deadline was 0). Recording ``timeout``
                # would be a second, FALSE row in the very series the bound is
                # measured from. ``refused`` is its own status: the dispatch was
                # abandoned by an OUTER refusal, not by this seam's deadline.
                status, error_kind = "refused", "transport_wait_bound"
            else:
                status, error_kind = "timeout", "wait_bound"
        # The stdio auth gate (#236) returns an error dict instead of raising
        # (TORTOISE_API_KEY set → every call is rejected). Classify it so
        # unauthenticated stdio calls don't masquerade as ok.
        payload = getattr(result, "structured_content", result)
        # #8482: read the `_safe` text THROUGH the wrap envelope — the stdio
        # auth gate is one of the failures FastMCP wraps, so a top-level probe
        # alone recorded it as `ok` for every array-envelope tool.
        failure = _safe_failure_message(payload)
        if failure is not None and failure.startswith("Authentication required"):
            status = "auth_error"
            # The prefix is shared by producers that are NOT the #236 gate:
            # `_safe`'s unset-transport refusal (`_transport_mode is None`) opens
            # with it too, and so did `tortoise_packs_list`'s HTTP no-tenant
            # refusal before #11609 batch 1 archived that tool. Stamping
            # `stdio_auth_gate` on those would make the metric's documented
            # meaning false and fold hosted tenant refusals into it, so the
            # KIND follows the transport that actually refused. The STATUS is
            # `auth_error` either way — each of them IS an auth refusal.
            error_kind = ("stdio_auth_gate"
                          if _transport_mode.get() == "stdio" else None)
        # #8135: a failure `_safe` SWALLOWED. It is not an exception at this seam
        # (`_safe` ANSWERED with a dict), so the ladder above never saw it, and
        # every such call used to be recorded `ok` with no kind — including a
        # quota wall, a bundle-validation rejection and an unrecognised recall
        # mode. `_returned_safe_failure` matches the payload this dispatch
        # actually RETURNED — by exact value, or by the identifying `error` text
        # when the tool body SPREAD the failure into a wider payload
        # (`tortoise_recall`'s `{"mode": mode, **results}`) — so a tool that
        # recovered from a secondary `_safe` failure stays `ok`.
        #
        # `exec_error` and NOT a new status member: the dispatch ANSWERED with a
        # failure payload instead of raising — either `_safe` caught the SDK's
        # exception (#8135) or the tool body refused before the SDK was ever
        # called (#9084) — so this is the same class the ladder's own
        # `exec_error` names. The kind is `safe_error` — the member #8482
        # already established for a `_safe`-answered failure (the envelope
        # repair below is the same producer class, so folding in a second name
        # would split one failure class across two kinds). The payload's own
        # `code` (`ERR_QUOTA` / `ERR_BUNDLE_INVALID` / …) is deliberately NOT
        # folded in: those are a MIXED int/string namespace (`-32006` vs
        # `"ERR_BUNDLE_INVALID"`) and `error_kind` is documented as the
        # offending field / exception class, so folding them in would put a bare
        # integer in a column of names — and the code is already on the payload
        # the caller receives.
        #
        # Only when nothing else has classified it: the wait-bound statuses and
        # the auth refusal above are more specific and set their own status, so
        # a `_safe` payload that reached them keeps THAT classification.
        if status == "ok" and _returned_safe_failure(payload) is not None:
            status, error_kind = "exec_error", "safe_error"
        # #8482: ...and repair the payload the tool's OWN schema forbids. Last,
        # so the classification above still sees the shape the dispatch
        # produced rather than the repaired one. The schema read is behind a
        # cheap pre-filter — see `_maybe_wrap_envelope_violation`.
        if _maybe_wrap_envelope_violation(result):
            envelope = await _wrap_envelope_schema(name)
            if envelope is not None and _violates_wrap_envelope(envelope, payload):
                result = _schema_error_result(result, name, envelope)
                if status == "ok":
                    # The seam has just PROVEN this dispatch failed and told the
                    # client so (`is_error`); leaving the row `ok` would put the
                    # scorecard and the wire in disagreement. Only when nothing
                    # else has classified it: the wait-bound and auth statuses
                    # are set above, and since #8135 the payload-carried
                    # `_safe` failure is already `exec_error`/`safe_error` — the
                    # SAME pair this line produces, so the two producers of one
                    # failure class agree on what it is called.
                    status, error_kind = "exec_error", "safe_error"
        # #11153: ...and the VERDICT must agree with the payload even when the payload
        # is schema-VALID. #8482 repaired only the tools whose declared schema forbids
        # the `_safe` error dict, which left every DICT-annotated tool shipping a
        # refusal as `isError: false` — a false PASS for the caller, and the reason a
        # refused write reads as a recorded one. The payload is kept byte-identical
        # here (see `_payload_refusal_result`); only `is_error` changes.
        #
        # Keyed on the seam's own proof (`_returned_safe_failure`, the discriminator
        # #8135 established) rather than on `status`/`error_kind`, so an auth refusal
        # (`auth_error`) is covered too and a payload the tool merely CONTAINS an
        # `error` key in stays a success. Applied AFTER #8482's repair, whose result is
        # already an error and must not be rebuilt.
        if not getattr(result, "is_error", False) and _returned_safe_failure(payload) is not None:
            result = _payload_refusal_result(result)
        # #10084 (owner ruling: default-graph-with-disclosure): a WRITE that
        # named no `graph` has just landed somewhere, and until now nothing in
        # the result said where. Applied LAST — after every classification and
        # after the envelope repair — so it can neither mask a refusal nor claim
        # a landing on a dispatch that failed, and only on an `ok` row.
        if status == "ok":
            result = _disclose_graph_resolution(
                result, name, graph_ref, arguments)
        # #9494: ...and the SERVER'S OWN freshness rides every successful reply.
        # Applied LAST so it can neither mask nor be masked by any classification
        # above, and only on a non-error result (see `_disclose_server_code`).
        result = _disclose_server_code(result)
        return result
    except asyncio.CancelledError:
        # A cancelled dispatch is neither an "ok" nor an exec error — classifying
        # it as timeout or success would hide the cancellation rate in the same
        # mcp_tool_call series the bound is measured from. (Pre-existing: the
        # generic `except Exception` never saw CancelledError, so a cancelled
        # call emitted status="ok".)
        status, error_kind = "cancelled", "caller_cancelled"
        raise
    except Exception as exc:
        status, error_kind = _classify_mcp_call_error(exc)
        raise
    finally:
        # NOTE (#3834 F-1): this is deliberately the SEAM-LOCAL interval (tool
        # dispatch, transport cost excluded), NOT the caller-visible interval
        # the breach event above reports. ``mcp_tool_call`` is an established
        # dispatch series (#888/#889; the p99 22.5 s population the bound was
        # justified by), and its contract — documented at ``_wrapped_call_tool``
        # — excludes transport auth. Redefining it would silently break
        # comparability with that population. The bound's own telemetry is the
        # breach event, which measures the caller-visible wait on both arms.
        latency_ms = int((_time.perf_counter() - t0) * 1000)
        # #8135: close the failure holder before emitting. `reset` restores the
        # caller's context (None outside a dispatch), so the list cannot outlive
        # this call.
        _dispatch_safe_failures.reset(_safe_failure_token)
        try:
            _emit_mcp_tool_call_telemetry(org_id, name, status, latency_ms,
                                          error_kind, result_count)
        except Exception:
            # A telemetry bug must never mask or break the tool call itself.
            _log.debug("mcp_tool_call telemetry emit failed", exc_info=True)
        if _feedback_signal is not None and _feedback_tenant is not None \
                and status == "ok":
            try:
                from tortoise import memory_feedback as _memory_feedback
                _memory_feedback.record_tool_call_signal_best_effort(
                    _feedback_tenant, name, signal=_feedback_signal)
            except Exception:
                _log.debug("memory feedback tool signal emit failed",
                           exc_info=True)
