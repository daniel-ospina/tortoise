# Archived mcp-tool `tortoise_session_capture` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  removed by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break with actionable replacement error, archived for recoverability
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
ARCHIVED_SYMBOL = 'tortoise_session_capture'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_session_capture",
        id="surface.session_capture",
        description="File an agent session into the graph (epic #909 capture path): "
                    "turns become episodic Points, the conversation is LLM-extracted into "
                    "epistemic Points, and the Session links to subject/project entities. "
                    "#1927: session_recording is default-ON (ToS-covered) with an "
                    "optional off-switch — returns 409 when the team disabled capture; "
                    "402 at quota; a missing LLM provider key is NOT a refusal — the "
                    "capture is STORED and only extraction is skipped "
                    '(extraction_mode "no-provider"); '
                    "422 for an invalid harness. session_id is the idempotency key (re-filing "
                    "the same id mints zero new nodes). Only call this when the team has "
                    "session recording enabled (the dashboard 'Data sources > Agent sessions' "
                    "toggle); if the call fails, tell the user it wasn't filed and do NOT "
                    "retry. Consent: this tool runs server-side and cannot read the caller's "
                    "TORTOISE_CAPTURE, so capture requires the client-config consent header "
                    "X-Tortoise-Capture: 1 (the bridge forwards TORTOISE_CAPTURE=1) — "
                    "absent/falsy returns 403 (#8547); tell the user you are filing the "
                    "session before you call, so they can decline. Requires hosted mode — "
                    "stdio/self-hosted returns an honest error (no local fallback that "
                    "bypasses the capture pipeline).",
        risk="write",
        http_policy=True,
        # Custom handler in mcp_server.py — the REST /v1/sessions route stays
        # hand-written in hosted_api.py (raw-Cypher op, Gate 3 pre-step
        # decision); no rest_spec here so the router adapter never double-
        # registers the hand-written route.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_session_capture(conversation: list[dict],
                             harness: str | None = None,
                             session_id: str | None = None,
                             machine_id: str | None = None,
                             model: str | None = None) -> dict:
    """File an agent session into the graph (T3 workflows prompt surface).

    Server-enforced gates: 403 (missing client-carried consent assertion,
    #8547 — the caller supplies ``conversation=``, so the client host's
    explicit consent must arrive in the request's ``X-Tortoise-Capture``
    header; the connection alone is not consent) -> boundary 422
    (invalid harness/shape — SessionRequest construction below) -> 429
    (capture capacity saturated) / 409 (duplicate
    in-flight capture of the same session_id — both raised by the admission
    reservation at ``_reserve_capture_slot`` below, #3060/#3129) -> 409
    (recording off) -> 400 (turn cap) -> 422 (empty/blank transcript) -> 402
    (quota). The pre-#3892 "503 (no provider)" entry in that list is removed:
    a MISSING provider key is no longer a gate — since #3892 (owner ruling)
    the capture is STORED and only the LLM extraction is skipped (receipt mode
    "no-provider"). A provider refusal can still surface as a 503 from INSIDE
    extraction — after the gates above, with the turns already stored — when
    the configured provider selection cannot be satisfied (#1468/#1530); it is
    not part of the pre-write gate order above. Returns the
    capture result (a memory_write_v1 envelope, #2104) on success, or an
    honest error dict on failure. Per-harness last-error bookkeeping (same on
    the REST path): the key is SET on a non-2xx EXCEPT the #3060 capacity 429
    and the #3129 in-flight 409 (both server conditions), and is not written
    for the payload-boundary 422 above, which returns before the capture
    pipeline just as REST's Pydantic 422 does; on 2xx the shared pipeline
    clears the key for a fully processed capture and SETS it when extraction
    was attempted but did not complete (#3520).
    """
    from tortoise.mcp_auth import (  # noqa: I001
        SELFHOST_ORG_ID,
        _current_org_id,
        _current_org_limits,
        _current_graph_id,
        _current_graph_namespace,
        _current_scopes,
        _current_legacy_full_access,
    )
    from tortoise.sdk import _current_actor_user_id  # #2600
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        # stdio / self-host HTTP: no hosted state plane, no receipts — the
        # honest error (matching the onboarding-tool precedent), never a
        # local fallback that bypasses the server-enforced capture gates.
        return _SafeError({"error": "session capture requires hosted mode — the "
                                     "tortoise_session_capture tool files to Tortoise "
                                     "Cloud (server-enforced recording + receipts); "
                                     "self-hosted stdio capture is not available."})
    # #8547: the caller supplies ``conversation=``, and this tool executes on
    # the server where the client host's TORTOISE_CAPTURE is unreadable. A
    # prompt-injected or confused agent must not be able to file arbitrary
    # content the user never agreed to send, so consent travels as the
    # client-config-set header bound by the MCP middleware; absent/falsy is
    # DECLINED (fail closed).
    from tortoise.capture_consent import mcp_capture_declined_reason
    _consent_declined = mcp_capture_declined_reason()
    if _consent_declined is not None:
        return _SafeError({"error": _consent_declined,
                           "code": "capture_consent_required",
                           "status": 403})
    from tortoise.session_attribution import (
        derive_machine_id,
        sanitize_attribution_field,
    )
    # #2681: derive-only fallback when caller does not supply.
    if machine_id is None:
        machine_id = derive_machine_id()
    if machine_id is not None:
        machine_id = sanitize_attribution_field(machine_id, max_length=256)
    if model is not None:
        model = sanitize_attribution_field(model, max_length=128)

    from tortoise.hosted_api import (
        _CAPTURE_MARKER_EXECUTOR,
        SessionRequest,
        _capture_abandoned_marker,
        _capture_lane,
        _capture_session_impl,
        _capture_session_key,
        _count_capacity_refusal,
        _is_capture_capacity_refusal,
        _is_capture_in_flight_refusal,
        _observed_capture_harness,
        _record_capture_last_error,
        _reserve_capture_slot,
        _stored_session_harness,
        _submit_off_loop,
    )
    from tortoise.hosted_api import (
        HTTPException as _HTTPException,
    )
    limits = _current_org_limits.get() or {}
    org = {"org_id": org_id, "tier": limits.get("tier", "free"),
            "key_id": None}
    # #17317: carry the effective policy (credential ∩ project headers) into
    # the synthetic org so the capture pipeline's scope/target checks enforce
    # the same grant the MCP gate saw.
    org["_effective_policy"] = _mcp_auth.current_effective_policy()
    _default_gid = _mcp_auth._current_default_graph_id.get()
    if _default_gid:
        org["default_graph_id"] = _default_gid
    # #2600: carry the resolved human actor (set by OrgResolutionMiddleware)
    # into the impl's org dict so the Session MERGE + _data_sdk ContextVar
    # set see it — never depend on the asyncio.run context bridge.
    org["actor_user_id"] = _current_actor_user_id.get()
    # C6 #2115 (D-C6-4): a graph-bound key's capture must land in ITS graph
    # — carry the resolution ContextVars into the impl's org dict so
    # _data_sdk routes there (and the per-graph recording gate reads the
    # key's override). Session/OAuth/org-wide resolutions have empty
    # context → no graph fields → default graph (unchanged).
    _gid = _current_graph_id.get()
    if _gid:
        org["graph_id"] = _gid
        org["graph_namespace"] = _current_graph_namespace.get()
        org["scopes"] = _current_scopes.get() or []
        org["legacy_full_access"] = bool(_current_legacy_full_access.get())
    if limits.get("max_points") is not None:
        org["max_points"] = int(limits["max_points"])
    # #4010: carry the resolved sessions limit through the SAME bridge, but
    # ONLY when it is actually present. `_check_org_limit(org, "sessions")`
    # treats an EXPLICIT None as unlimited and a MISSING key as fail-closed
    # (#310 GAP-B) — so a presence guard is required, not `.get()`: the bridge
    # must not synthesize a key the resolver never produced (that would be the
    # same silent leniency the `enforce_org_limit` fallback removal exists to
    # kill, and it would make MCP capture succeed where REST 500s).
    if "max_sessions" in limits:
        org["max_sessions"] = limits["max_sessions"]
    # #9567 D11/D12: the ruled-dimension keys ride the SAME bridge, and its
    # import is guarded — see `_carry_capture_allowance_keys` for why a capture
    # whose gate cannot be loaded is REFUSED rather than served, and why the
    # import fault is never interpolated into the agent-visible text.
    _allowance_refusal = _carry_capture_allowance_keys(org, limits, org_id)
    if _allowance_refusal is not None:
        return _SafeError(_allowance_refusal)
    try:
        body = SessionRequest(conversation=conversation, harness=harness,
                              session_id=session_id,
                              machine_id=machine_id, model=model)
    except Exception as e:
        # Pydantic 422-equivalent (invalid harness / conversation shape).
        return _SafeError({"error": f"invalid capture payload: {e}", "status": 422})
    try:
        import asyncio
        # #3060: the SAME admission reservation as the REST endpoint. This
        # surface shares `_CAPTURE_EXECUTOR`, so without reserving here the cap
        # would not bind MCP captures at all — they would queue unboundedly
        # behind a stalled pool, the exact failure mode the cap closes
        # (reviewer measurement: cap=2, 4 concurrent extractions). #3129:
        # the session_id goes with it, so a duplicate in-flight capture of the
        # same session is refused on this surface too (scoped to this tenant).
        slot = _reserve_capture_slot(_capture_session_key(org, session_id))
        # #3129: parity with the REST endpoint — a cancellation between the
        # attempt starting and its outcome being recorded would leave the
        # Session at `capture_ok=NULL`, which the replay rule reads as
        # "presumed captured" (see hosted_api._capture_abandoned_marker).
        _state: dict = {}
        try:
            return asyncio.run(_capture_session_impl(body, None, org,
                                                     slot=slot,
                                                     state=_state))
        except asyncio.CancelledError:
            # #3129: DEFENSIVE — parity with the REST endpoint, but not
            # reachable under the current dispatch: this tool is a SYNC
            # FastMCP callable, and fastmcp runs sync callables via
            # `anyio.to_thread.run_sync` with the default
            # `abandon_on_cancel=False`, so the inner `asyncio.run` loop is
            # never cancelled and no CancelledError reaches here (cycle-4
            # review). Kept because the cost is nil and a future async tool or
            # a cancellation-capable dispatcher would need it — see the
            # residual sentinel issue for real MCP abandonment coverage.
            _attempt = _state.get("attempt")
            if _attempt is not None:
                # #14280: the attempt's completion boundary sequences pending
                # status writes before cleanup and holds the session key.
                _attempt.mark_cancelled()
                _attempt.finish_inline()
            elif _state.get("attempted") and not _state.get("finalized"):
                # Off-loop, key held until it lands (see the REST endpoint and
                # hosted_api._CaptureSlot.hold_until).
                try:
                    slot.hold_until(_submit_off_loop(
                        _CAPTURE_MARKER_EXECUTOR, _capture_abandoned_marker,
                        _state.get("proj"), session_id,
                        _state.get("lane") or _capture_lane()))
                except Exception:  # pragma: no cover - pool shut down
                    _log.exception("abandoned-capture marker submit failed")
            raise
        finally:
            slot.release()
    except (_ep.EPWriteQuarantinedError, _ep.EPWriteDeniedError) as exc:
        return _mcp_write_refusal(exc)
    except _HTTPException as e:
        # ⛔ #16026 — THE SPLIT IS THE FIX. A `HTTPException` is a refusal WE
        # raised, so its status and detail are ours, and only its 402 is a quota
        # refusal. The `except Exception` arm below used to read `.status_code`
        # off ANY exception, so an upstream provider's own 402 (DeepSeek
        # "Payment Required", an OpenRouter-style balance refusal surfaced as
        # `httpx.HTTPError(status_code=402)`) was reported to the customer as
        # THEIR quota exhaustion (`ERR_QUOTA`) — a false billing statement with no
        # action behind it. Foreign exceptions are no longer classifiable.
        status = e.status_code
        detail = e.detail
        # ⛔ THE ANSWER IS WHAT COUNTS (#14707 review P2). `_reserve_capture_slot`
        # raises this 429 and this surface ANSWERS it as an error, so the refusal
        # is real here and is recorded here. The REST door does the same when it
        # ANSWERS a capacity refusal (its `capture_session` counts before
        # re-raising the 429); the converted arm (the #14342 intake's `202`)
        # does not, which is the whole point of moving the count out of the gate.
        if _is_capture_capacity_refusal(e):
            _count_capacity_refusal()
        # #3060: the capacity 429 is a SERVER condition, not an org capture
        # failure — never paint it on the dashboard (REST does the same).
        # #3129: likewise the in-flight 409.
        if (status >= 400 and status != 429
                and not _is_capture_in_flight_refusal(detail)):
            # #4898: attribute the failure to the SESSION's stored harness, NOT
            # the caller's raw ``harness`` argument — the SAME resolution the
            # REST capture applies to both per-harness keys
            # (``_observed_capture_harness``: stored or claimed,
            # first-writer-wins; #3681 / #3700). Without it, a failed
            # re-capture of an existing ``session_id`` whose stored harness
            # differs writes the error under the CALLER's declaration and the
            # dashboard paints the failure on another harness's row — the
            # relabel class #3681 closed for the receipt key, one key down.
            # ``_stored_session_harness`` fails open to None, which restores
            # the fresh-session rule (the claim only ever introduces a harness
            # the server has not stamped).
            #
            # ⛔ THE RAW `detail`, NEVER `str(detail)` (#12992 review P1). The
            # helper stringifies a TYPED detail to its message
            # (`hosted_api._record_capture_last_error`); pre-stringifying here
            # defeated that branch, so a PLAIN dict detail — the 403 scope /
            # graph-scoped-team refusals, the 503's `{error_code, message}`
            # `_capture_control_plane_unavailable` — was written to the
            # dashboard sub-line as a PYTHON REPR while the SAME refusal through
            # REST (which passes `e.detail` untouched) painted the sentence. One
            # detail, two renderings, and the org-visible one was the
            # unreadable one.
            #
            # ⚠️ THE 402 IS THE COUNTER-EXAMPLE HERE, not an instance (#12992
            # review P2): `quota_refusal_payload` returns a
            # `quota.RefusalPayload` — a `dict` SUBCLASS whose own `__str__`
            # returns `message` (#4614; `tortoise/quota.py:420-436` is the class
            # and its `__str__`) — so `str(detail)` already painted that one. The repr this
            # line fixes is the plain-dict arms above.
            with contextlib.suppress(Exception):
                _record_capture_last_error(
                    org_id,
                    _observed_capture_harness(
                        org, harness,
                        asyncio.run(_stored_session_harness(org, session_id))),
                    detail)
        # #3665: a 402 from the shared capture impl is ALWAYS a quota refusal
        # — the points-estimate gate, the cohort cost cap, or the
        # ``_check_org_limit(org, "sessions")`` limit — so carry the shared
        # ERR_QUOTA code rather than making the caller interpret a bare status.
        # One mapping site covers every 402 this impl can raise, so REST and
        # MCP cannot drift on the class of a refusal.
        #
        # ⛔ THE DETAIL IS RENDERED BY `_render_detail`, NEVER BY `str()` (#11231).
        # A dict's `str()` is a Python repr — `"{'code': 'capture_capacity_saturated',
        # 'message': '…', …}"` — which an agent's parser cannot read, and it buries
        # the sentence the refusal was worded as (#12992 review P2 measured the
        # repr). The renderer also covers the shapes that have no `message` at all
        # (a NEW dict detail), which `detail.get("message") or detail` did not: that
        # fell through to the same repr.
        #
        # ⛔ AND THE REFUSAL'S TYPED FACTS TRAVEL WITH IT (#11231). REST publishes
        # `detail.code` / `detail.retry_after` so a client branches on the class and
        # waits the advertised delay; this surface published neither, so the same
        # refusal told a REST caller what to do and left an MCP agent with the words
        # "retry shortly" and no number — a third part it could not act on (#10183).
        # `_detail_envelope` now publishes them beside `error`.
        #
        # ⛔ WHY THE CLASS IS `error_code` AND NOT `code` — the vocabulary, settled
        # in #12992's review and unchanged here. `code` on this surface is the NUMERIC
        # JSON-RPC vocabulary (`ERR_QUOTA = -32006` below), and the door's class is a
        # STRING (`capture_capacity_saturated`, `ingest_rate_limited`); putting the
        # string in `code` would silently change one of the two meanings. `error_code`
        # is the house's existing field for a string class (the 503's
        # `{error_code, message}`, `selfhost_api`), so the two vocabularies stay
        # separate and a caller branches on `error_code` + `retry_after`.
        out = _SafeError(_detail_envelope(status, detail))
        if status == 402:
            out["code"] = ERR_QUOTA
        return out
    except Exception as e:
        # #16026: an UNEXPECTED exception is not one of our refusals — it is a
        # server-side fault, and its text names our plumbing. Fail closed with a
        # ref; the raw text (and traceback) go to the log/Sentry beside it. The
        # dashboard sub-line gets the same ref, never the provider's words.
        from tortoise.hosted_errors import record_hosted_fault

        ref = record_hosted_fault(
            surface="mcp_session_capture", raw=e, org_id=org_id,
            session_id=session_id, exc_info=True)
        with contextlib.suppress(Exception):
            _record_capture_last_error(
                org_id,
                _observed_capture_harness(
                    org, harness,
                    asyncio.run(_stored_session_harness(org, session_id))),
                f"internal capture error ({ref}) — quote this reference if "
                f"you report this")
        return _SafeError({
            "error": ("The capture could not be completed on the server "
                      f"({ref}). Retry it — if this continues, quote the "
                      "reference when you report it."),
            "status": 500,
            "error_ref": ref,
        })
