# Archived mcp-tool `tortoise_file_decision` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_file_decision'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_file_decision",
        id="surface.file_decision",
        description="File a simple decision directly to the graph. "
                    "Creates decision + options + evidence + IMPL edges atomically.",
        risk="write",
        http_policy=True,
        sdk_method="write_question",  # #11609 lane B: retired into the container
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_file_decision(options: Any, evidence: Any,
                           choice: int | None = None,
                           option_entities: Any = None) -> dict:
    """File a simple decision directly to the graph.

    Writes the decision as an ``:Event {eventKind: decision}`` concluded at the
    chosen option (an ``endedAt``, a ``selectedIn`` edge and the lifecycle word),
    one ``consideredIn`` participation edge per option, one ``WorkItem`` entity
    per option description (or — when ``option_entities`` is passed — no new
    option node at all), and one ``statement`` Point per evidence string with an
    IMPL edge to the chosen option. No ``pointKind: option`` is minted (#15147
    S6). Under 5 graph writes per option.

    options: list of option descriptions (e.g. ["JSON", "YAML", "TOML"])
    evidence: list of evidence statements supporting the choice
    choice: 0-indexed option index (e.g. 0 = JSON), or None to file an OPEN
        decision (no selection, no endedAt)
    option_entities: ids of EXISTING entities to use as the options; when this is
        passed the option lists are read positionally and nothing is created

    Returns {decision_id, outcome, selected_option_id, status, option_ids:
    [...], evidence_ids: [...]}.
    """
    options = _parse(options)
    evidence = _parse(evidence)
    if option_entities is not None:
        option_entities = _parse(option_entities)
    # #329 batch caps
    from tortoise.quota import MAX_FILE_DECISION_EVIDENCE, MAX_FILE_DECISION_OPTIONS

    #: Containers whose `len` IS the walk — exactly these types, not subclasses.
    #: `__len__` on anything else is a CLAIM (a container of 51 ids may answer 1),
    #: and a cap that believes it is a cap the caller writes through.
    _COUNTED_BY_LEN = frozenset(
        {list, tuple, dict, set, frozenset, str, bytes, bytearray, range})

    def _menu(value: Any, truth_tested: bool = False) -> tuple[Any, int]:
        """The value the writer will iterate, and how many items that is.

        ⛔ THE CAP IS A SIZE TEST, NOT A TYPE TEST (#15520 review, rounds 2-6).
        `isinstance(value, list)` is a cap a caller steps around by wrapping the
        same ids in another container: `_parse` decodes JSON **strings** only, so
        a JSON OBJECT arrives as a `dict` and a direct caller can pass a tuple —
        and `sdk._file_decision` iterates whatever it gets (a dict iterates its
        KEYS), writing one `consideredIn` edge per element. Measured before this
        fix: 51 ids as a list → `ERR_QUOTA`, the same 51 as a tuple or as a dict's
        keys → 51 edges written.

        The count and the value are returned TOGETHER, and they are derived from
        ONE walk: a value whose type is in `_COUNTED_BY_LEN` is counted by its own
        `len` (the same number the writer walks — those are the builtins, where
        `len` IS the truth), and EVERYTHING ELSE is materialised through the
        ordinary iteration protocol and counted as the list the writer receives.
        Materialising is what makes the invariant hold rather than merely read
        well: a `__len__` of the caller's own invention cannot move the count, a
        generator cannot be counted and then written empty, and the legacy
        `__getitem__`-only sequence (no `__len__`, no `__iter__`, still iterable)
        still walks.

        A `str` is sized like any builtin, and NOT exempted: `_parse` has already
        decoded a real JSON list/object, so a string surviving to here is the
        un-decoded form the writer iterates one CHARACTER at a time
        (`labels = list(options)`, `for ev in evidence`) — 51 WorkItems out of one
        "option", which is the amplification this cap exists to stop.

        A value that cannot be walked at all — a scalar, or a container whose
        iteration raises — is REFUSED here as `-1`, and the caller answers
        `ERR_INVALID` (a tool-level param error, never a raise: this helper runs
        BEFORE `_safe`, so raising would take the exception out of the tool). The
        refusal is not an over-block: the write would fail on the same walk. It is
        also not the `#1934` case `_tag_gate` records — that note forbids refusing
        a NON-list value the SDK writes happily, and this is a value it cannot
        iterate at all.

        A non-list value that IS walkable is CAPPED, never refused outright, for
        that same #1934 reason — and `options` alone is exempt when it is FALSY, with
        a count of 0, because `sdk._file_decision` TRUTH-TESTS it (`if options:`, then
        labels from the graph) and skips it entirely. `evidence` and
        `option_entities` are iterated UNCONDITIONALLY (a `for` and a comprehension),
        so a falsy one is still walked and must still be sized — `truth_tested` says
        which argument this is, per call.

        The builtin test is IDENTITY, never `in`: a metaclass can define
        `__eq__`/`__hash__` so that `type(value) in frozenset({list, ...})` is True
        for its own class — the same `__len__` claim, one level up.
        """
        if value is None:
            return None, 0
        if any(type(value) is kind for kind in _COUNTED_BY_LEN):
            return value, len(value)
        if truth_tested:
            # ⛔ THE TRUTH TEST COMES FIRST, and it is the WRITER's own test: `options`
            # is reached through `if options:` and skipped entirely when falsy (labels
            # then come from the graph). Materialising it before this check would turn
            # a falsy container into a TRUTHY list — the caller's labels would silently
            # replace the graph's names — and would charge a cap on items nobody walks.
            try:
                if not value:
                    return value, 0
            except Exception:  # an uncooperative `__bool__` is not a refusal
                pass
        try:
            walkable = list(value)
        except Exception:
            # Not walkable. The WRITER cannot walk it either, so the write would fail
            # on the same iteration — that is what makes refusal safe for every
            # argument it iterates.
            return value, -1
        return walkable, len(walkable)

    options, n_options = _menu(options, truth_tested=True)
    evidence, n_evidence = _menu(evidence)
    if option_entities is not None:
        option_entities, n_option_entities = _menu(option_entities)
    else:
        n_option_entities = 0

    # ONE loop, so the three arguments cannot drift apart in shape: a value the
    # helper could not read is ERR_INVALID, a walkable one over its cap is
    # ERR_QUOTA, and the bodies are the ones these doors already answer with.
    for _name, _n, _cap in (
            ("options", n_options, MAX_FILE_DECISION_OPTIONS),
            ("evidence", n_evidence, MAX_FILE_DECISION_EVIDENCE),
            ("option_entities", n_option_entities, MAX_FILE_DECISION_OPTIONS)):
        if _n < 0:
            return _SafeError({"error": f"file_decision {_name} is not a readable "
                                        "list of items", "code": ERR_INVALID})
        if _n > _cap:
            return _SafeError({"error": f"file_decision {_name} exceed the cap "
                                        f"({_cap})",
                               "code": ERR_QUOTA})
    if options:
        try:
            _validate_option_labels(options)
        except ValueError as exc:
            return _SafeError({"error": str(exc), "code": ERR_INVALID})
    # ⛔ `option_entities` is on the SAME AXIS as `options`: it opens the MENU
    # instead of the labels (one `consideredIn` edge plus one existence probe per
    # id, `sdk._file_decision`), and it arrived as a kwarg the two caps above never
    # saw — 500 ids paid one quota unit and cleared a batch cap the description
    # path respects. It is in the weight too, because the cap bounds ONE call and
    # the weight is what the abuse engine sees.
    result = _safe(_quota_gated(_get_org_sdk().write_question, "points",
                          abuse_weight=lambda r, a, k: (
                              1
                              + max(len(a[0] or []),
                                    len((k or {}).get("option_entities") or []))
                              + len(a[1] or [])),
                          truth_carried=True),
                   options, evidence, choice, **(
                       {} if option_entities is None
                       else {"option_entities": option_entities}))
    # #3926: gate on the typed failure result, never on key presence.
    if not isinstance(result, _SafeError):
        # #3784: this call IS the observation — a decision was filed.
        _maybe_onboarding_auto_complete(decision_observed=True)
    return result
