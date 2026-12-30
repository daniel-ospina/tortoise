# Archived mcp-tool `tortoise_create_point` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_point",
        id="surface.create_point",
        description="Create a Point node (statement, decision, vision, hypothesis, etc.). "
                    "dedup=True (default) folds onto an existing Point when the content "
                    "matches, but that is not unconditional: dedup=False mints a second "
                    "Point, and a props payload can take the node out of the fold's own "
                    "predicate. The idempotency hint below is per OPERATION; whether a "
                    "given call converges depends on its arguments, and a refused call "
                    "reports the per-call verdict on its own error payload. "
                    "Optional idempotency_key (#13173): a replay with the same key "
                    "returns the original result without minting a duplicate; omitted "
                    "keeps existing behavior. "
                    "Declaring extractedFrom materializes that :Source and links it (#8171); "
                    "a fresh write with no source and no provenance is advised (advisories: "
                    "[{code: no_source, node_id, message}] — advisory only, never a block). "
                    "validTo accepts an ISO-8601 instant (representational variance such as "
                    "'2024-3-1' or '2024/03/01' is normalised silently), or a DECLARED no-date "
                    "value — 'unknown', TBD, TBA, TBC, N/A, NA, -, --, an em dash, or '?' — which "
                    "is stored as the canonical un-datable end (no end plus "
                    "validToPrecision='unknown', reading end_state='unknown') and echoed back as "
                    "valid_to_shaped; None or omitted means the end is OPEN. An impossible "
                    "calendar day, a month outside 01-12, an epoch passed as a string, or prose "
                    "with no recoverable date is REFUSED, naming the fault and the accepted "
                    "forms (#9202).",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="_create_point",
        # #11609: NO `rest_spec` — `POST /v1/points` moved onto
        # `tortoise_create_entity` (the container whose `type='point'` arm
        # absorbs this door). `tortoise_dream` → `tortoise_refresh_confidence`
        # is the same move, and leaving the spec on a RETIRED entry would drop
        # the route from the registry-derived set while the surface still
        # claimed it.
    ),

# ── verbatim from tortoise/mcp_server.py ──

def _arguments_disable_convergence(name: str, arguments) -> bool:
    """Whether THIS call's arguments switch its convergence off (fail-closed).

    ⛔ The arguments read here are the RAW PRE-VALIDATION dict, and FastMCP
    COERCES them before the handler sees them (`dedup` is declared
    ``{"type": "boolean"}`` in the served schema, so ``"false"``, ``"False"``,
    ``"0"`` and ``"no"`` all arrive at the handler as ``False`` — measured, and
    the same coercion ``tests/test_10084_graph_disclosure.py`` pins for
    ``dry_run``). So a truthiness test on the raw value is WRONG in the dangerous
    direction: ``"false"`` is truthy, would read as "still converges", and would
    ship "a retry is safe" for a call that mints a second Point.

    Therefore the read is fail-closed on TYPE, not on truthiness:
      * key absent   → the tool's own default applies (``True``: converging);
      * a real bool  → use it (FastMCP only ever hands the handler a bool);
      * anything else → we cannot know what the handler will receive, so assume
        the divergence case.
    """
    if not isinstance(arguments, dict):
        return False
    # ⛔ THE INGEST BUNDLE HAS NO SAFE ARM — #14919 archived `tortoise_ingest` (now
    # `POST /v1/graphs/{graph_id}/ingest`) but the next caller inherits it: three
    # review rounds each closed one spelling; the enumeration is the defect:
    #   * `entities` of type document/event are APPEND-ONLY (`sdk.py` "Document
    #     records are append-only — never deduped"; `docs/INGEST_CONTRACT.md` row
    #     1 `append_only_items`), and the SDK lowercases the type on BOTH legs
    #     (`sdk.py:23717` admission, `sdk.py:27100` dispatch), so a case variant
    #     reaches the writer too;
    #   * `bundle` may arrive as a JSON STRING — the handler calls
    #     `_parse(bundle)` after this seam runs and the served schema puts no
    #     `type` on it — so `json.dumps(...)` bypassed the whole check;
    #   * and a bundle's points SPLAT `props` FLAT (`sdk.py:26647`: `[{kind,
    #     content, ref?, status?, **props}]`), so a caller puts `is_operator`
    #     BESIDE `kind` rather than inside `props` — measured, that mints a
    #     second node while every key-allow-list reads it as props-free.
    # `batch_id` does not save any of this: it is a STAMP (`_stamp_batch_id`),
    # never a dedup key. Since the bundle's key space is open-ended, no finite
    # predicate can prove convergence — so ingest reports UNSAFE, and its
    # registry `idempotent` flag is False for the same reason.
    if name != "tortoise_create_point":
        return False
    if _call_carries_props(arguments) or _call_folds_siblings_into_props(arguments):
        # ⛔ `props` DEFEATS the dedup fold, so no allow-list of prop keys can
        # prove convergence. Measured: `create_point(content=X, props={"is_operator":
        # True})` twice mints TWO nodes with DIFFERENT ids, because the fold's own
        # predicate EXCLUDES operator nodes (`sdk.py`: `WHERE (n.is_operator IS
        # NULL OR n.is_operator = false) AND (n.op_type IS NULL OR n.is_operator =
        # false)`), and `is_operator` is neither server-managed nor stripped — it
        # lands on the node via the plain props passthrough. Since `props` is
        # caller-controlled and open-ended, the only sound rule is: convergence
        # is PROVEN only for a props-free call.
        # Over-blocking here costs a legitimate retry; under-blocking duplicates.
        return True
    if _CONVERGENCE_OFF_ARGUMENT not in arguments:
        return False
    value = arguments[_CONVERGENCE_OFF_ARGUMENT]
    if isinstance(value, bool):
        return not value
    # A spelling the schema will coerce and we cannot evaluate: fail closed.
    _log.warning(
        "wait-bound refusal: non-boolean %s=%r on %s — treating the call as "
        "non-converging", _CONVERGENCE_OFF_ARGUMENT, value, name)
    return True

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_point(kind: str, content: str,
                          authoredBy: str | None = None,
                          credibility: str | int | float | None = None,
                          props: Any = None,
                          dedup: bool = True,
                          goalState: str | None = None,
                          idempotency_key: str | None = None) -> dict:
    """Create a Point node (statement, decision, vision, hypothesis, etc.).

    On a successful write from an incomplete org, records the onboarding
    steps this write is evidence for (`harness-connected`,
    `first-points-filed`, plus `decide-completed` for a decision-shaped
    write) and hands completion to the canonical fork-aware gate — no
    separate ceremony needed, and no step the write did not observe (#3784).

    dedup=True (default) folds onto an existing Point when the content matches.
    ⛔ That is NOT a blanket idempotency claim: a call carrying props, authoredBy
    or credibility is not advertised as repeatable, because convergence is not
    provable across the props channel (a props payload can take the node out of
    the fold's own predicate).
    dedup=False: force-create even if content is identical.

    Decision parts (#2199) — pointKind option/criterion/evidence/decision
    created WITHOUT an explicit status land LIVE with an explicit starting
    belief, so the documented decide flow ranks on the first attempt (no
    promote/calibrate chores): omit ``credibility`` for the system starting
    belief 'medium' (provenance 'system-default', visible in
    tortoise_calibrate_summary), or pass your own via the plain-language
    ladder — gold / high / medium / low / unverified (also T0-T4 or numeric
    0-4) — stamped 'set-by-author'. Pass an explicit status=... via props to
    keep full manual control (capture/extraction paths use status='draft').
    Unknown ladder words are rejected (never a silent Beta(1,1) fallback).

    → See /skill:tortoise-graph-reasoning for pointKind guidance:
      evidence is a role (not a kind), use Source for provenance.

    idempotency_key (#13173 Step 2, owner-approved 2026-12-16) — optional
    client key scoped per (org, graph, operation). A replay with the same key
    returns the originally created Point without minting a duplicate, even if
    the first attempt was refused at the transport wait bound. Omitted/blank
    keeps the pre-existing behaviour unchanged (including dedup=False).
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    try:
        _idem_key = _normalize_idempotency_key(idempotency_key)
    except (TypeError, ValueError) as exc:
        return _SafeError({"error": str(exc), "code": ERR_INVALID})
    merged = dict(props or {})
    if authoredBy:
        merged["authoredBy"] = authoredBy
    if credibility is not None:
        merged["credibility"] = credibility
    # #329 tag batch cap + value validation — `_tag_gate` is the ONE spelling,
    # shared with `tortoise_create_entity`'s point-shaped arms (#11609 review N2a).
    _tag_error = _tag_gate(merged)
    if _tag_error:
        return _SafeError(_tag_error)
    merged["dedup"] = dedup
    # #13110: the LEGACY goal shape — a goal POINT (§4.1 carries `goalState`
    # too, and the objective map's goals are Points, #7856) — so the same field
    # is declared here rather than left to the `props` bag only. Placed last in
    # the signature so no existing positional argument rebinds.
    if goalState is not None:
        merged["goalState"] = goalState
    # ⛔ #13829 — THE ORIGINAL OPT-IN, and the proof it rests on. The
    # derived cache's cap (`graph_storage`) must not refuse the RECORD's write;
    # it moves to the cache FOLD instead. That is only sound here because BOTH
    # halves hold, measured in this tree:
    #   1. TRUTH FIRST — `TortoiseSDK._create_point` (the method this branch
    #      privatised; `create_point` before #13899) calls `_emit_event`
    #      (`journal append + record projection`) BEFORE its `CREATE (:Point)`
    #      block, so the record holds the write before the cache is touched, and
    #      `PointAdded` is one of the 11 journal-carried types `rebuild_all`
    #      replays. A `_record_committed is False` raise lands before any graph
    #      write at all.
    #   2. THE CACHE WRITE ASKS — that same block is guarded by
    #      `allowance_gate.cache_fold_denial()`: an over-cap reading makes it SKIP
    #      the fold and record the named decline, so the cache does not simply
    #      keep growing on a door that never consumes the verdict.
    # ⛔ THIS DOOR IS NOW A #3883 SHIM (its MCP name retired forward into
    # `tortoise_create_entity` by #11609), so the declaration below is no longer
    # the one the CANONICAL surface reads: `create_entity` declares it per arm
    # (`_container_truth_carried`) for its `point`/`diary` arms, which relay to
    # this same `_create_point` — the proof is not duplicated, it is SHARED.
    # Every other `_quota_gated` site keeps `truth_carried=False` — including
    # every path that has not been shown to reach the record — because there the
    # derived store may be the write's only durable copy and refusing is correct.
    # A door is opted in with its own proof, never by inheriting this one;
    # `tests/test_13829_cache_cap_at_fold.py` enumerates the opted-in call sites
    # so a future consolidation cannot orphan the declaration again.
    sdk = _get_org_sdk()
    _gated_create_point = _quota_gated(
        sdk._create_point, "points", abuse_weight=1, truth_carried=True)

    def _write() -> dict:
        result = _safe(_gated_create_point, kind, content, **merged)
        # #3926: gate on the typed failure result, never on key presence — a user
        # prop named "error" must not suppress the onboarding observation.
        if not isinstance(result, _SafeError):
            # #3784/#3916: only a decision-shaped write observes the decision
            # step. Read the PERSISTED pointKind when the write returned one (the
            # server must observe what was recorded, not what was asked for), then
            # match the set BOTH documented decide protocols file — `decision` or
            # `option` (see DECISION_SHAPED_POINT_KINDS). Any other kind observes
            # no decision: `criterion`/`evidence` are reasons for the choice, not
            # the choice, and a plain `statement` is the setup prompt (#3784).
            _recorded_kind = (result.get("pointKind") if isinstance(result, dict)
                              else kind)
            _maybe_onboarding_auto_complete(
                decision_observed=(str(_recorded_kind or kind).strip().lower()
                                   in DECISION_SHAPED_POINT_KINDS))
        return result

    if not _idem_key:
        return _write()
    return _run_idempotent_write(
        "mcp.tortoise_create_point", _idem_key, sdk, _write)
