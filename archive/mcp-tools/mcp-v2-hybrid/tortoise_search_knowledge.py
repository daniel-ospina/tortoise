# Archived mcp-tool `tortoise_search_knowledge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_search_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_search_knowledge",
        id="surface.search_knowledge",
        description="Find things by text — ONE search door (#4282 row 3). mode selects: "
                    "hybrid (default) = meaning-ranked RRF fusion, EP-annotated "
                    "(omit query + set kind to enumerate); full_text = exact "
                    "pointKind/property match, NO ranking, "
                    "paged over a total order, returns {results,total,hasMore} "
                    "(`query` refused); "
                    "tag = Points reachable through one Tag, sliced from a full scan — a "
                    "walked page is APPROXIMATE; sessions = indexed agent sessions "
                    "(agent/topics/after/before); entry_points = query → entities; "
                    "issue_insight = 'more in the graph' for a would-be issue "
                    "(title/body/repo); call before filing. One id → "
                    "tortoise_get_entity.\n\n"
                    # ⛔ #15521: the how-to left this description. The state-question routing
                    # note (#14033) is ~832 of the ~1,019 tokens this row used to spend, and a
                    # description is read on EVERY call while the guidance is read once — so
                    # the guidance moved to `state_intent.ROUTING_DOC` (linked from the shipped
                    # `how-to-use-tortoise` skill) and the served text keeps only what changes
                    # what a caller DOES: which wordings route, and that an empty reply is not
                    # evidence (#10183 — a legible intent, so no refusal, just the fact).
                    + ROUTING_POINTER,
        # ⛔ maintenance, NOT read: its `full_text` arm delegates to `list_knowledge`,
        # whose `source_reliability` arm reaches the caching `get_source_reliability` —
        # and #4122 refuses a read-only hint over a declared read-through write (the
        # declaration is `READ_THROUGH_WRITE_METHODS` in
        # `tests/tool_surface_capabilities.py`). A `graphs:read` key can still call it:
        # maintenance is the tier for exactly that shape — it does not auto-approve.
        risk="maintenance",
        http_policy=True,
        # The handler is custom (it dispatches per `mode`), but the BINDING is real:
        # the tool answers through `TortoiseSDK.search_knowledge`. Declared as the
        # method rather than blanked so the write ledger can see that the guard-relevant
        # `search_knowledge` this handler reaches has a declaring tool (#4035's blanking
        # would remove exactly that evidence).
        sdk_method="search_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_search_knowledge(query: str | None = None, mode: str = "hybrid",
                              kind: str | None = None,
                              tag: str | None = None,
                              entity_type: str = "point",
                              limit: int | None = None,
                              offset: int = 0,
                              include_retracted: bool = False,
                              scope: str | None = None,
                              min_confidence: float = 0.0,
                              order_by: str = "relevance",
                              threshold: float = 0.0,
                              relationship_filter: str | None = None,
                              traversal_path: str | None = None,
                              agent: str | None = None,
                              topics: list[str] | None = None,
                              after: str | None = None,
                              before: str | None = None,
                              title: str | None = None,
                              body: str | None = None,
                              repo: str | None = None) -> Any:
    """Find things by text — full-text and hybrid (#4282 row 3).

    One search door; `mode` selects the question (hybrid | full_text | tag |
    sessions | entry_points | issue_insight). `scope` names the POPULATION
    (current | history | all). Every arm answers with the rows its own read
    returned, and an unknown mode or scope refuses naming the valid set.
    """
    # ── `scope=` — the caller-named population (owner decision 2026-12-07) ──
    #
    # ⛔ `scope: str | None = None` in the SIGNATURE, with `default: "current"`
    # advertised by `_with_search_scope_help` (tool_registry). `None` is what makes
    # "the caller never named a word" OBSERVABLE, which is the precondition for the
    # one-line notice below — with a `"current"` literal in the signature, an
    # explicit `scope='current'` would be indistinguishable from an omission and the
    # notice would fire on a caller who had already said exactly what they meant.
    # The SERVED schema is still the approved `scope="current"` (see the helper),
    # so a caller reading the tool sees the default the decision specified.
    scope_omitted = scope is None or (isinstance(scope, str) and not scope.strip())
    # ⛔ VALIDATED HERE *AND* IN THE SDK, deliberately: this door refuses before the
    # read so the sentence a caller sees is the `scope` one rather than an arm-guard
    # sentence about a different argument, and the SDK keeps its own guard for
    # non-MCP callers. Both render the SAME functions, so they cannot disagree.
    if not scope_omitted and (not isinstance(scope, str) or scope.strip().lower() not in SCOPES):
        return _SafeError({"error": unknown_scope_refusal(scope)})
    _scope_word = SCOPE_CURRENT if scope_omitted else scope.strip().lower()
    # ⛔ `history` IS AN ENUMERATION AND CANNOT CARRY A `query` (#15563 review, P1).
    # Refused at the DOOR, through the shared sentence, so the caller is told about
    # the word they passed — reaching the SDK instead produces a sentence about
    # `ended_scope`, a parameter this door does not expose.
    # ⛔ `query is not None`, NOT truthiness: `""` was SENT, and it is counted as
    # sent by the very list the arm refuses by (`_retrieval_knobs` reads
    # `query is not None`), so a truthy gate let `query=""` slip past this sentence
    # and reach `ended_scope`'s — the "parameter this door does not expose" sentence
    # this guard exists to prevent (#15563 review, P2).
    # ⛔ AND ONLY WHERE `scope` IS APPLIED (#15563 review, P2 — measured): on the arms
    # that refuse `scope`, this sentence's own remedy is refused as well, so firing it
    # there costs a second round trip where the arm's sentence names the mode. Read
    # from the SDK's table, never a literal, so the two cannot drift.
    #
    # ⛔ AND ONLY FOR A FAMILY THE ENDED READ SERVES (#15583 review, P2 — measured).
    # `history` maps to `enumerate_ended`, which REFUSES a family with no lifecycle
    # (`event`/`operator`/`source` — `tortoise/ended.py`), and the router gates on the
    # same table. Firing this sentence for `entity_type='event'` therefore prescribes
    # "keep `scope='history'`, omit `query`" — a call that arm REFUSES — which is the
    # two-hop repair this sentence exists to remove. The table is READ, not re-typed.
    #
    # ⛔ THE LOOKUP IS TYPED BEFORE IT NORMALISES (#15563 review, P2 — measured).
    # `(mode or "hybrid").strip().lower()` is the SDK's own expression and there it runs
    # INSIDE `_safe`, which converts a truthy non-str `mode` into an error payload; the
    # same expression here ran OUTSIDE `_safe`, so `mode=5` raised `AttributeError` out of
    # the tool body — a new un-funnelled crash path for a value the served schema cannot
    # describe (it types `mode` as a string, so only an in-process caller reaches it).
    # ⛔ IT MIRRORS `(mode or "hybrid")`, FALSY SPELLINGS INCLUDED (#15583 review, P2 —
    # measured): a plain `isinstance(mode, str)` guard dropped `mode=0`/`False`/`[]` from
    # the arm lookup, where the SDK reads every falsy value as `hybrid` and routes — so a
    # history-shaped question with `mode=0` lost its notice, condition 1's silence for a
    # spelling the SDK accepts. A TRUTHY non-str names no arm, so no `scope` guard fires
    # and the caller gets the funnelled `_safe` payload — as `main` did.
    _mode_or_default = mode or "hybrid"
    _arm_mode = (_mode_or_default.strip().lower()
                 if isinstance(_mode_or_default, str) else None)
    if _arm_mode is None:
        _scope_applies = False
    else:
        _scope_applies = "scope" in TortoiseSDK.SEARCH_ARM_ARGUMENTS.get(
            _arm_mode, frozenset())
    # The families `enumerate_ended`, the state router and `scope='history'` all serve —
    # one table (`tortoise/ended.FAMILIES`), read here so a sentence cannot prescribe a
    # value the read refuses on this `entity_type` (#15583 review, P2 — measured).
    from tortoise.ended import FAMILIES as _ENDED_FAMILIES
    # ⛔ TYPED BEFORE IT HASHES (#15583 review, P2 — measured): `entity_type in <dict>`
    # raises `TypeError: unhashable type: 'list'` for a list/dict, OUTSIDE `_safe` — the
    # same escape round 2 closed for `mode`. A non-str `entity_type` is served by no arm,
    # so no `scope` guard fires and the SDK's own `entity_type` sentence answers from
    # inside `_safe`, which is where `main` put it.
    _history_served = isinstance(entity_type, str) and entity_type in _ENDED_FAMILIES
    if (_scope_applies and _history_served and _scope_word == SCOPE_HISTORY
            and query is not None):
        return _SafeError({"error": history_with_query_refusal(
            include_retracted=bool(include_retracted))})
    # ⛔ ARM-GATED LIKE ITS SIBLING ABOVE (#15563 review, P2 — measured). Without
    # `_scope_applies`, `mode='sessions'` + `include_retracted=True` + a CONFLICTING
    # scope (`history`) was answered with "Pass `scope='all'` for both" — a call that arm
    # REFUSES — while the arm's own "cannot be applied on mode" sentence (the one-hop
    # repair) never got to speak.
    #
    # ⛔ AND `current` IS NOT A CONFLICT (#15563 review, P1 — measured). `current` is the
    # schema's advertised `default`, so a client that MATERIALISES that default sent
    # `scope='current'` beside `include_retracted=True` — a call `main` SERVED (resolved to
    # `all`) and that the first cut refused, against the owner decision's condition 2 ("the
    # deprecated spelling keeps an existing call's read"). The advertised default is read
    # as "the caller named no DIFFERENT population", and the deprecation resolves it to
    # `all` as before. `history` still conflicts: no client can restate it by materialising
    # a default, and it means a population `include_retracted` cannot widen.
    # ⛔ `history` IS THE ONLY REACHABLE CONFLICT (#15583 review, P2): an OMITTED word
    # IS `SCOPE_CURRENT` and `all` agrees with the alias, so `not in (all, current)`
    # was two conjuncts saying what this one value says.
    if (_scope_applies and include_retracted and _scope_word == SCOPE_HISTORY):
        return _SafeError({"error": include_retracted_conflict_refusal(
            scope, history_served=_history_served)})
    # ⛔ `scope` FORWARDED AS `None` WHEN OMITTED, never as `"current"`: the SDK
    # distinguishes the two (an explicit `current` suppresses the ENDED route, an
    # omission keeps today's behaviour), and collapsing them here would make the
    # served help false for one of the two spellings (#15563 review, P2).
    _scope_fwd = None if scope_omitted else _scope_word
    # ⛔ #12582 CARRIED TO THIS DOOR FROM THE ARCHIVED `tortoise_query` (#11609 lane
    # P12). A `kind` that is SET but not a string (`True`, `1`, `5`, `["statement"]`)
    # can never MATCH: the accessor builds an equality against a string property, so
    # the read answers an empty page and presents "this kind has no rows" as a true
    # answer when the population was simply unfilterable — the #6146 wrong-empty
    # class, and the exact defect #12582 removed one door over. The door carrying
    # that guard is archived, so the guard moves to the read it was protecting rather
    # than dying with the spelling. A FALSY non-str (`False`, `0`, `0.0`) is the
    # shipped spelling of "absent" and stays served.
    if kind and not isinstance(kind, str):
        return _SafeError({"error": (
            f"kind must be a string naming a point kind — got "
            f"{type(kind).__name__} ({kind!r}). Omit kind= for no kind filter "
            f"(a falsy value such as False/0 already means that), or pass the kind "
            f"name; a non-string is refused rather than served as an empty page, "
            f"because it cannot match any kind (#12582).")})
    # ⛔ NO `**filters` HERE, AND THAT IS A MEASURED CONSTRAINT, not an oversight (#11609
    # lane P12). `TortoiseSDK.search_knowledge` declares `**filters` (its `full_text` arm
    # forwards them to `list_knowledge`), and this handler is therefore NARROWER than the
    # method it calls — but the MCP wrapper REFUSES a tool function with `**kwargs`
    # ("Functions with **kwargs are not supported as tools", measured by adding it), so the
    # gap cannot be closed from this side without a schema change on the served surface.
    # The consequence for the archive: `tortoise_paginated_query`'s `filters=` has no MCP
    # equivalent, so that alias keeps answering through the SDK method DIRECTLY (a
    # deprecated shim may), and its migration text says there is no MCP spelling for
    # `filters=` rather than pointing at one that would TypeError.
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # the list arms (`hybrid`, `sessions`, `entry_points`) ship `{"result": [...]}`
    # exactly as the doors they absorbed did; the dict arms (`tag`'s page,
    # `issue_insight`) and any `_SafeError` refusal pass through untouched.
    try:
        _search_result = _safe(
            _get_org_sdk().search_knowledge, query, mode, kind=kind, tag=tag,
            entity_type=entity_type, limit=limit, offset=offset,
            include_retracted=include_retracted, scope=_scope_fwd,
            min_confidence=min_confidence,
            order_by=order_by, threshold=threshold,
            relationship_filter=relationship_filter,
            traversal_path=traversal_path, agent=agent, topics=topics,
            after=after, before=before, title=title, body=body, repo=repo)
    except _QueryOmitted:
        # #16154: consume the private omission only inside the already-refused
        # dispatch; end this abandoned tool branch before any notice/envelope.
        return {}
    payload = _row_section_envelope(_search_result)
    # ── THE UNCERTAINTY LINE (owner decision 2026-12-07, condition 1) ──
    #
    # "Omitting it must never be wrong silently." When the caller never named a
    # `scope` and the question LOOKS like a history question, say so in one line and
    # name the word — the caller learns the explicit spelling from the reply that
    # used the implicit one.
    #
    # ⛔ IT CLAIMS ONLY WHAT IS CERTAIN. The SDK's router fires only for a PLAIN
    # question (a retrieval knob at a non-default value suppresses it), and this note
    # does not know that gate's outcome — so it says the question LOOKS like a
    # history question and names the word. It must NOT claim "it was answered from
    # the ended population": with `threshold=0.3` that sentence would be false, and a
    # wrong cause is worse than no note.
    #
    # ⛔ IT MUST REACH THE SHAPE THE ARM ACTUALLY RETURNS (#15563 review, P1). The
    # first cut gated on `isinstance(payload, dict)`, and `_row_section_envelope`
    # turns every LIST arm into a `ToolResult` — so `hybrid` (the only arm whose PAGE
    # is the routed population; `entry_points`/`issue_insight` also reach the router,
    # then drop or gate its rows) never carried the note, while the dict-shaped
    # `issue_insight` arm, which the gate let through, did. Measured by a reviewer end
    # to end: `hybrid: type=ToolResult note=None`. The note now goes into
    # `structured_content` for a `ToolResult`; a mapping on this path is a REFUSAL and
    # is returned untouched (`_with_scope_note`), so there is no second shape.
    #
    # ⛔ ADDITIVE AND ONLY ON A WORD THAT DOES NOT ROUTE: a caller who named `history` or
    # `all` has nothing to be told — they already chose a population. `_SafeError` payloads
    # carry the refusal instead, and a non-`scope` arm has no population to report.
    #
    # ⛔ AND AN EXPLICIT `current` GETS ITS OWN LINE (#15563 review, P1 — measured).
    # `current` is the schema's advertised `default`, and NAMING it suppresses the ENDED
    # route (the LIVE commitments population still routes)
    # — so the client that materialises the advertised default holds a DIFFERENT read from
    # the one an omission gets, and the first cut said nothing at all about it
    # (`explicit current -> scopeNote: None`). That is condition 1's silence one spelling
    # over. `SCOPE_OMITTED_LINE` cannot be reused: it begins "`scope` was not given", which
    # is FALSE here, and a wrong cause is worse than no note.
    #
    # ⛔ AND ONLY ON AN ARM THAT APPLIES `scope` (#15563 review, P1 — measured).
    # `scope` is in ONE arm's argument set (`TortoiseSDK.SEARCH_ARM_ARGUMENTS`), so the
    # note's own prescription (`scope='all'`) is REFUSED on the other five — the reply
    # that told a caller to act would hand them an error. (Not "nothing routes there":
    # `entry_points` and `issue_insight` do reach the router; they just do not apply a
    # population, which is why their replies cannot be prescribed one.)
    # The table is READ, not re-typed: a second literal would be a second home, and
    # the note would outlive the set it describes.
    # ⛔ AND NOT BESIDE `include_retracted` (#15583 review, P1 — measured). The
    # deprecated flag resolves the read to `all` (`sdk.py` floors `scope_word` to
    # `SCOPE_ALL`), so on that path BOTH notes would be false: the omitted one tells a
    # caller holding both populations to pass `scope='all'`, and the explicit one says
    # the live graph was named while the read carried the ended rows too. A wrong cause
    # is worse than no note — and here the caller's read was never live-only, so there
    # is no silence to close either.
    # ⛔ AND ONLY FOR A FAMILY `scope='history'` SERVES (#15583 review, P2 — measured):
    # both notes name that value as one of the two ways out, and `enumerate_ended`
    # refuses a family with no lifecycle, so for `entity_type='event'` the note would
    # prescribe a call the read rejects. There is no silence to close on that path
    # either — the population does not exist for the family, so the relevance read is
    # the only answer. (The router's `missed_route` report exists but this door has no
    # sink for it, so there is no remedy a note could offer that the read accepts.)
    # ⛔ NORMALISED THE WAY THE SDK NORMALISES IT (#15563 review, P2 — measured):
    # `search_knowledge` does `(mode or "hybrid").strip().lower()`, and the served
    # `mode` is an unconstrained string, so `mode='Hybrid'` / `' hybrid '` route and
    # serve the ended rows — and an un-normalised lookup here dropped the note, which
    # is condition 1's silence for a spelling the SDK accepts.
    if (_scope_applies and _history_served and query and not include_retracted
            and _scope_word == SCOPE_CURRENT):
        from tortoise.state_intent import ENDED, detect_state_question
        if detect_state_question(query).population == ENDED:
            payload = _with_scope_note(
                payload,
                SCOPE_OMITTED_LINE if scope_omitted else SCOPE_CURRENT_LINE)
    return payload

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
