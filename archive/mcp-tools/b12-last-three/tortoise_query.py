# Archived mcp-tool `tortoise_query` — REMOVED from the product surface (#11609).
#
# batch:   b12-last-three
# reason:  the paged destination of two already-retired pointers, both re-pointed at search_knowledge(mode=full_text|tag) which run the same _paginated_query/_query_points_by_tag accessors; canonical row 2 absorbs query into list_knowledge
# source:  tortoise/tool_registry.py @ 30674016dfb79314b2289bfdd7ffb596820e94e0
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_query'
ARCHIVED_BATCH = 'b12-last-three'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '30674016dfb79314b2289bfdd7ffb596820e94e0'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_query",
        id="surface.query",
        description="Query points by pointKind and/or property filters — structural exact-match "
                    "retrieval for known shapes (Epic #888: paginated_query + query_points_by_tag "
                    "merged in). BOTH the structural read and the `tag=` arm return at most `limit` "
                    "rows — default 100, or 20 when you page (`offset=`/`page=`) without an explicit "
                    "`limit`. The RESPONSE is what is bounded (and a truncated answer is not "
                    "distinguishable from a complete one): on the structural read, walk "
                    "offset=/limit= — or 1-based page= — until hasMore is false when you need "
                    "every row; a bare `limit=` bounds the answer but gives you no "
                    "hasMore/total. On the `tag=` arm that walk is NOT lossless yet — its "
                    "accessor has no total order (#5346/#11062) — so treat a walked tag as "
                    "approximate, not as the complete set. The `tag=` read itself "
                    "still scans the whole tagged population before slicing, so a very large tag "
                    "can still be slow. "
                    "include_retracted=True surfaces tombstones. For "
                    "semantic relevance use tortoise_search_knowledge; for a single "
                    "known ID use tortoise_get_point.",
        risk="read",
        http_policy=True,
        # #10602: `query` → `paginated_query`. The un-paginated path used to call
        # `sdk.query`, which has no LIMIT in its Cypher (`MATCH (n:Point) WHERE …
        # RETURN properties(n)`), so `tortoise_query(kind="statement", limit=3)`
        # returned the whole 15,708-row label and blew the 10 s transport wait
        # bound with `-32009`. The bound now reaches the accessor that APPLIES a
        # limit; `sdk.query` is no longer on this tool's path. No tool was
        # added, removed or renamed — this is the declared binding corrected to
        # match the handler the AST guard reads.
        sdk_method="_paginated_query",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_query(kind: str | None = None,
                   filters: Any = None,
                   text: str | None = None,
                   order_by: str | None = None,
                   min_confidence: float | None = None,
                   entity_type: str = "point",
                   tag: str | None = None,
                   include_retracted: bool = False,
                   offset: int | None = None,
                   limit: int | None = None,
                   page: int | None = None) -> list[dict] | dict:
    """Query points by pointKind and/or property filters — structural exact-match
    retrieval for known shapes (Epic #888 consolidation of paginated_query +
    query_points_by_tag into this one tool).

    - Structural path (text=None): property-filter query, **bounded to `limit`**
      (default 100 — see the #10602 note below). `min_confidence` and `order_by`
      are REFUSED on this arm rather than dropped (#12500) — except a FALSY value
      (`0.0`, `0`, `False`, `""`), which is the shipped spelling of "absent" and
      stays served so a client that serialises its own defaults is not refused
      for asking for nothing; both structural arms
      read through sdk.paginated_query, which declares neither, so an accepted
      value was discarded: a floor the caller set was replaced by no floor, so
      rows they excluded came back, and an ordering they asked for was replaced
      by the accessor's own. They
      are applied on the text= arm, but each on a different condition:
      `min_confidence` only for `entity_type="point"` (the fts leg gates the
      floor on the literal `entity_type == "point"`, sdk.py:43377), and
      `order_by="confidence"`/`"graph"` for every type except `document` and
      `source` (both map to the `Source` label: it is outside the ranker's
      belief sweep, so the graph boost is 0 on every row, and neither hit dict
      carries the timestamp the recency term reads — rounded out, a confidence
      ordering collapses to ONE key for every row, while a graph ordering keeps
      keys that differ only by an identical offset, i.e. monotone in the
      relevance score, so the order it returns is the one the caller already
      had. `order_by="relevance"` is applied to every type).
      A floor on any other `entity_type`, and a confidence or graph ordering on
      those two, are REFUSED rather than dropped; structural filtering by
      confidence is Phase 2 in the hybrid-search plan, not a shipped feature.
    - tag=<name>: filter Points by TAGGED edge (previously
      tortoise_query_points_by_tag). Tag mode takes precedence over text and
      REFUSES kind/min_confidence/order_by and `filters=` (see the tag= bullet
      below — all of them used to be ignored silently, #12455/#12500; a FALSY
      `kind`/`min_confidence`/`order_by` is the spelling of "absent" and stays
      served, as on the structural arms); a non-Point
      `entity_type` is REFUSED there (and on the structural arms) rather than
      dropped — those arms read the Point label only, and the refusal names the
      per-type enumerator to use instead (#12372).
    - Pagination: pass offset=/limit= (or 1-based page=). When offset=/page= is
      set, returns {results, total, hasMore} (previously
      tortoise_paginated_query); a plain list is returned otherwise. `limit`
      alone does NOT switch the return shape — it BOUNDS the plain list. Not
      combinable with text= (fts has no offset/skip) — error dict returned.
    - text=<query>: routes through tortoise_fts_query() for hybrid search
      (unchanged behavior; limit defaults to 100). `filters=` is REFUSED on
      this arm rather than dropped (#12455): the fts leg takes named knobs
      (exclude_status, claim_class, relationship_filter, …) and has no
      property-filter parameter, so an accepted dict used to be silently
      discarded and the UNFILTERED population served as if it applied. Use the
      structural path for property filters. `include_retracted` is the one
      exception: it is promoted to the parameter (never a property filter) and
      IS applied here, forwarded as the fts leg's include_terminal.
    - tag=<name> mode: a Point reader keyed on the tag only. It has no
      property-filter parameter either, so `filters=` is REFUSED here too rather
      than dropped (#12455). `kind`, `min_confidence` and `order_by` are REFUSED
      on this arm as well (#12500): `query_points_by_tag(tag)` takes the tag and
      nothing else, and tag mode reads EVERY kind of tagged Point, so a named
      kind narrows nothing while looking like it did.
    - include_retracted=True surfaces tombstones on every path (structural,
      paginated, text, and tag modes); default False excludes them. The TAG
      arm excluded only `status != "retracted"` until #13034 — a narrower
      vocabulary that served superseded/archived/outdated/deprecated rows as
      current on the one arm whose contract says otherwise (the gap #12502
      filed). It now asks the same shared predicate as the structural and fts
      arms (`live.is_terminal_status`), so every mode excludes the whole
      terminal vocabulary plus the position axis (a closed Object, or one in a
      `terminal` pipeline stage).

    Validation: page must be >= 1, offset >= 0, limit >= 1 — violations return
    a structured error dict. A `kind` that is SET but not a string (`True`, `1`,
    `5`, `["statement"]`) is REFUSED (#12582): a point kind is a string property
    and the accessor builds an equality against it, so a non-string can never
    MATCH — serving `kind=True` as an empty page would present "this kind has no
    rows" as a true answer when the population was simply unfilterable (the #6146
    wrong-empty class). (The tag arm refuses the same values by its OWN rule —
    tag mode reads every kind (#12500) — which is why one message for both arms
    needed the refusal here, above the arms.) A FALSY non-str (`False`, `0`,
    `0.0`) is "absent" and stays served, as above.

    Use tortoise_query for known shapes; use tortoise_search for semantic
    relevance; use tortoise_get_point for a single known ID.
    """
    filters = _parse(filters)
    if page is not None and page < 1:
        return _SafeError({"error": "page must be >= 1 (1-based), got " + str(page)})
    if offset is not None and offset < 0:
        return _SafeError({"error": "offset must be >= 0, got " + str(offset)})
    if limit is not None and limit < 1:
        return _SafeError({"error": "limit must be >= 1, got " + str(limit)})
    # #12582: a `kind` that is SET but not a string cannot name a point kind, and
    # the two ways it failed differ. A HASHABLE non-str (`True`/`1`/`5`) gets
    # `[kind]` back from both maps (`expand_kind` / `read_filter_kinds` fall back
    # to `[kind]`, `pack_registry.py`), so the accessor builds an EQUALITY
    # `n.pointKind = $kind` (`sdk.py`: the `len(expanded) == 1` branch — the
    # `IN [...]` form is for a string that expands) and no row can carry it: it
    # matched NOTHING and was served as `[]`, a true-looking "this kind has no
    # rows" for a filter that could never be applied (the #6146 wrong-empty
    # class). An UNHASHABLE one (a list) never gets that far — it raises inside
    # the kind-expansion map BEFORE any read (`_operator_scope_clauses` ->
    # `_expand_kind` -> `self._kind_expansions.get(kind, [kind])`) and leaked
    # `unhashable type: 'list'` out as an error dict. Neither is the refusal such
    # a value deserves. The tag arm
    # already refuses the same values (#12500), so leaving the structural and fts
    # arms to answer them as an empty page (or a leaked internal error) made one
    # argument value answer two ways depending on the arm the caller happened to
    # use — the defect #12372 removed for `entity_type`. Refused here, above every
    # arm; a FALSY non-str stays "absent" and is served (see the docstring's
    # `Validation:` paragraph).
    if kind and not isinstance(kind, str):
        return _SafeError({"error": (
            f"kind must be a string naming a point kind — got "
            f"{type(kind).__name__} ({kind!r}). Omit kind= for no kind filter "
            f"(a falsy value such as False/0 already means that), or pass the "
            f"kind name; a non-string is refused rather than served as an empty "
            f"page, because it cannot match any kind (#12582).")})
    # Resolve include_retracted (#888): explicit param wins; else the filters-dict
    # value (don't silently drop a caller's True intent — review P2-2); else False.
    # Guard non-dict filters: a malformed-JSON string from _parse passes the substring
    # `in` check but has no .pop -> unguarded AttributeError (review P1-1).
    if isinstance(filters, dict) and "include_retracted" in filters:
        if not include_retracted:
            include_retracted = bool(filters.pop("include_retracted"))
        else:
            filters.pop("include_retracted")
    paginated = offset is not None or page is not None
    eff_limit = limit if limit is not None else (20 if paginated else 100)
    # ── #12372: `entity_type` was DROPPED on every arm except `text=` ────────
    # The signature has always taken `entity_type`, but only the `text=` arm
    # forwarded it (into `sdk.tortoise_fts_query`, which honours it). The tag
    # arm USED to document that it ignores the argument (that sentence was itself
    # replaced by #12372 — the served tag bullet now says a non-Point
    # `entity_type` is REFUSED there, and `ToolDefinition.description` does not
    # mention the argument at all; round-23 P2 1, measured). The paginated arm and
    # the plain structural arm call `sdk.paginated_query(kind, skip, limit, …)`,
    # which has no `entity_type` parameter at all — it is a Point reader by
    # construction (`MATCH (n:Point) …`). Measured against live-v4 on
    # 2026-11-13: `entity_type="operator", offset=0, limit=5` answered
    # `{total: 15842, …points…}` — byte-identical to `entity_type="point"` —
    # for a layer that is 3,727 rows (`structure.operators`), with `total` and
    # `hasMore` shaped as if they described the REQUESTED population. That is a
    # false PASS on a read instrument (#6146): the wrong answer is
    # indistinguishable from the right one.
    #
    # So the arms that cannot serve a non-Point type now REFUSE, above the
    # branch so they refuse BEFORE any read (a guard placed after the read
    # would still pay it, and could still serve it on an error path).
    # `entity_type="point"` — the default — is what these arms actually serve
    # and stays served; the `text=` arm keeps its forward unchanged, because
    # the fts leg DOES honour the argument (refusing it here would be a false
    # block on a combination that works).
    if entity_type in (None, ""):
        # ONE spelling, one meaning (#12372 review P2). A JSON payload with a
        # missing key hands us `None`, and `""` is the same caller intent. The
        # structural arms used to serve both as Points while the `text=` arm
        # passed the RAW value to the SDK, whose `tortoise_fts_query` refuses it
        # (`ValueError`, sdk.py:41216-41217) — one argument value answering two
        # different ways depending on which arm a caller happened to use.
        # Resolved HERE, above every arm, so all of them see one value.
        entity_type = "point"
    # The vocabulary refusal is the OWNER's (tortoise/security.py), and it is
    # asked ONCE, above every arm — a per-arm copy is how one invalid value ends
    # up with two different messages (`text=` used to surface the SDK's own
    # re-typed copy from sdk.py:41217 while the structural arms surfaced this
    # one), and a second copy of the message is what drifts. `point` is a
    # member, so the served path cannot be blocked here.
    from tortoise.security import validate_entity_type

    try:
        validate_entity_type(entity_type)
    except ValueError as exc:
        return _SafeError({"error": str(exc)})
    # A blank `text` is classified by the legs as "no query" (`query.strip()` in
    # `tortoise/search_engine.py`), so the structural leg fires with NO condition
    # and answers `[]` with `reason="empty_results"` — an empty result
    # indistinguishable from a complete one. Refuse that shape for a non-point
    # type, with three bounds that keep it exactly as wide as the problem:
    #   * `not kind` (not `kind is None`): the leg's own predicate is truthiness,
    #     so `kind=""` leaves it conditionless too;
    #   * EXCEPT `operator`, whose leg appends its own condition
    #     (`n.is_operator = true`) and therefore really does answer;
    #   * and never for a non-str `text`: refusing that is the SDK's job, and
    #     `.strip()` here would raise out of the tool body instead of returning
    #     the structured error the docstring promises.
    _blank_text = (
        isinstance(text, str) and not text.strip() and not kind
        and entity_type != "operator"
    )
    if entity_type != "point" and (tag is not None or not text or _blank_text):
        return _SafeError({"error": (
            f"entity_type={entity_type!r} is not served on this path: "
            f"tortoise_query's structural and tag arms read the Point label "
            f"only, and this argument used to be dropped silently (#12372), "
            f"answering the Points population as if it were the requested "
            f"one. {_ENTITY_TYPE_REMEDY.get(entity_type, _ENTITY_TYPE_REMEDY_FALLBACK)} "
            f"For a structural Point read, omit entity_type or pass 'point' "
            f"(its default).")})
    # ── #12500: `min_confidence`/`order_by` (and `kind` on the tag arm) ──────
    # The signature takes `min_confidence` and `order_by`, and this docstring
    # presented them as general arguments — but ONLY the `text=` arm consumes
    # them (forwarded into `sdk.tortoise_fts_query`). NOTE the artifact: this
    # docstring is DEVELOPER-facing. The description a model actually receives
    # over MCP is `ToolDefinition.description` (`tortoise/tool_registry.py`,
    # passed by `FastMCPAdapter` and rendered into
    # `docs/product/mcp-sdk-surface.md`), and it does NOT mention these
    # arguments at all — so the arm-scoping here is discoverable by reading the
    # source or by hitting the refusal, never from the wire description (round-9
    # finding 4, measured with `mcp.list_tools()`; recorded on #12500). Both
    # structural arms call `sdk.paginated_query(kind, skip, limit,
    # include_retracted, **filters)`, which declares NEITHER parameter
    # (sdk.py:26642-26645), and the tag arm calls
    # `query_points_by_tag(tag, _record_reads=False)` (sdk.py:26964), which declares
    # no floor and no ordering either. ⛔ The served bullet ABOVE still says
    # "takes the tag and nothing else" ON PURPOSE: it is a `co_consts` member, so
    # fixing it moves `served_from` — an owner-gated surface change (#4282).
    # Measured: `kind="statement",
    # min_confidence=0.9` reaches the accessor as
    # `paginated_query(kind='statement', skip=0, limit=100,
    # include_retracted=False)` — the floor is simply gone and rows below 0.9
    # come back, the #6146 wrong-answer-indistinguishable-from-right class this
    # tool has now had removed three times (#12372 `entity_type`, #12455
    # `filters=`, here).
    #
    # This one is NOT forwardable: `docs/plan/2026-08-03-hybrid-search-plan.md`
    # records the non-text path as **Phase 2** ("structural filtering by
    # confidence is a separate feature from hybrid search"), so the arguments
    # were always text-path-only in the design while the served description did
    # not say so. Teaching `paginated_query` to apply a floor at the
    # pre-truncation seam would also be an SDK surface change, which this repo's
    # rule reserves to the owner; filtering AFTER the slice would be a new bug
    # (a page smaller than `limit`, a `total` that describes another population).
    # So the arms that cannot apply them REFUSE — the shape #12455 shipped for
    # `filters=`, placed here for the same two reasons: above the arms, so the
    # refusal costs no read and cannot serve rows on an error path, and taking the
    # same `tag=`-first precedence those arms use (`_arm` below), so a caller
    # passing both keeps a message about the arm that ACTUALLY answers — there is
    # no separate "precedence split" above this point (round-17 P2 2: the comment
    # claimed one that did not exist; the tag branch is `if tag is not None:`,
    # far below — named, not counted, because a line count inside the block it
    # measures drifts with every edit above it (round-23 P2 4: it was 245 at r17
    # and 282 at r22, with nothing red when it passed "200-odd").
    # TRUTHINESS, not `is not None` (round-1 P1, measured): this arm's own
    # semantics define the falsy values as ABSENT — the `text=` call below
    # normalises with `min_confidence or 0.0` and `order_by or "relevance"`, and
    # the sibling `#12455` guard two blocks down keys on `if filters and …` for
    # the same reason. A client that serialises its own defaults was getting a
    # refusal where the answer had always been CORRECT — `min_confidence=0.0` and
    # `order_by=""` on every structural AND tag read, and `kind=""` on the tag arm
    # (measured: the `is not None` mutant serves `kind=""` alone and refuses
    # `tag="t", kind=""`). A floor of 0.0 excludes nothing; an empty order names
    # none.
    #: (argument, why THIS arm cannot apply it) — one entry per refusal, and the
    #: reason is built for the arm that ANSWERED. A single shared explanation said
    #: "the structural arms read through sdk.paginated_query" on the tag= arm, and
    #: named the floor/ordering harm for a `kind`-only refusal (round-4 P2s 4 and
    #: 8, both measured on the shipped sentence).
    _arm = "tag=" if tag is not None else ("text=" if text else "structural")
    _unapplied: list[tuple[str, str]] = []

    if _arm == "structural":
        # Both structural arms share `paginated_query`.
        if min_confidence:
            _unapplied.append((
                "min_confidence",
                "sdk.paginated_query, the accessor both structural arms read "
                "through, takes no confidence floor"))
        if order_by:
            _unapplied.append((
                "order_by",
                "the same accessor takes no ordering"
                if min_confidence else
                "sdk.paginated_query, the accessor both structural arms read "
                "through, takes no ordering"))

    elif _arm == "tag=":
        # Tag mode reads a tag and nothing else.
        if min_confidence:
            _unapplied.append((
                "min_confidence",
                "tag mode reads a tag and nothing else, so it cannot apply a "
                "confidence floor"))
        if order_by:
            _unapplied.append((
                "order_by",
                "tag mode cannot apply an ordering either"
                if min_confidence else
                "tag mode reads a tag and nothing else, so it cannot apply an "
                "ordering"))
        if kind:
            # Tag mode reads EVERY kind of tagged Point, so a named kind narrows
            # nothing while looking like it did.
            _unapplied.append((
                "kind",
                "tag mode reads every kind of tagged Point, so a named `kind` "
                "narrows nothing"))

    else:
        # ── the `text=` arm: it DOES apply both, for the rows that carry a
        # belief, so these two are narrower than the arm itself.
        if (min_confidence and entity_type != "point"
                and isinstance(min_confidence, (int, float))
                and 0.0 <= min_confidence <= 1.0):
            # The fts leg compares the floor against EP belief under a literal
            # `entity_type == "point"` gate (sdk.py:43377; `ep` is None for
            # every other type at sdk.py:43362), so any other
            # entity_type passed the floor straight through. Round-3 P1,
            # measured at the tool boundary: `text="…", entity_type="document",
            # min_confidence=0.9` returned the 0.1-belief rows, and the same read
            # at 0.0 returned the identical page. NOTE the wording: `operator`
            # rows ARE Points (security.py:166-174), so the reason is the literal
            # gate, never "this type has no Point rows" (round-4 P2 3).
            #
            # A USABLE floor only (round-20 P2 3, measured): this branch's reason,
            # its harm ("rows they excluded came back") and its route are all
            # false of a value the SDK itself rejects — `sdk.py:41222-41223`
            # range-checks `min_confidence` BEFORE any retrieval, so
            # `min_confidence=1.5` here was REFUSED BY THE SDK'S OWN CHECK and
            # never returned rows (it did not "raise" at the tool boundary —
            # `_safe` turns the exception into an `_SafeError`, round-26 P2 2), and
            # the offered `entity_type='point'` route lands on that same check.
            # Out-of-range and non-numeric floors are therefore left to the SDK,
            # the way `order_by="garbage"` already is (`sdk.py:41228`). The
            # `isinstance` test is load-bearing: a non-numeric floor makes the
            # SDK's own `not (0.0 <= …)` raise `TypeError`, and this guard must
            # not turn that into a scoping paragraph. A `bool` is NOT excluded
            # (round-21 P2 1, measured): `0.0 <= True <= 1.0` holds, so the SDK
            # does not reject it, and the fts leg then skips the floor on a
            # non-Point read (sdk.py:43377) — `min_confidence=True` came back with
            # the 0.01 rows, while `1` and `1.0` were refused. One floor must not
            # answer two ways depending on its Python spelling. `False` is still
            # served: it is falsy, so the first conjunct already excludes it.
            _unapplied.append((
                "min_confidence",
                f"the fts leg applies its floor under a literal `entity_type == "
                f"'point'` gate, and this read's entity_type={entity_type!r} does "
                f"not satisfy it"))

        if order_by in ("confidence", "graph") and entity_type in ("document", "source"):
            # Round-4 P2, measured live: `order_by="confidence"` sorts on the
            # persisted EP belief that `GraphRanker._fetch_signals` reads for
            # EPISTEMIC_LABELS = ("Point", "Subject", "Object", "Event")
            # (live.py:512) — and BOTH `document` and `source` map to the
            # `Source` label, which is not among them. The sweep answers `{}`,
            # every row's key falls to `(1, 0.0)`, the stable sort leaves the RRF
            # order untouched, and nothing on the wire marks it unapplied
            # (`annotate_belief_order` labels only rows carrying an `ep` dict).
            # `event`/`subject`/`object`/`operator` DO honour it — measured — so
            # this is not a blanket non-Point refusal.
            # Round-7: `graph` is the SAME defect one step further out —
            # measured live on a `:Source` corpus, `order_by="graph"` returned the
            # exact relevance order for every input, because BOTH of its
            # non-similarity terms are constant on those rows: `graph_boost`
            # needs an EPISTEMIC_LABELS read and `Source` is not one of them, and
            # `recency_boost` needs `createdAt`/`startedAt`, which a
            # `document`/`source` hit dict does not carry (`ranking.py` returns
            # 1.0 for an unknown age). The sort key is therefore monotone in the
            # same RRF score, so the caller gets a relevance page labelled as a
            # graph ordering — accepted and not applied, the class this guard
            # exists for. `relevance` IS applied to every type.
            _unapplied.append((
                "order_by",
                (f"`order_by='confidence'` sorts on an EP belief and the ranker "
                 f"reads that belief for the four epistemic labels only, so no "
                 f"entity_type={entity_type!r} row carries one")
                if order_by == "confidence" else
                (f"`order_by='graph'` adds an EP belief and a recency term to the "
                 f"similarity score, and an entity_type={entity_type!r} row "
                 f"carries neither (its label is outside the belief sweep and its "
                 f"hit dict carries no timestamp the ranker reads), so both extra "
                 f"terms are IDENTICAL on every row and the key is monotone in "
                 f"the relevance score — the order comes back unchanged")))

    if _unapplied:
        _names = [name for name, _ in _unapplied]
        # List punctuation, the way `_loss` is built below: a bare " and " chain
        # rendered a three-argument tag refusal as "min_confidence and order_by and
        # kind", one sentence after the harm clause spelled the same three as
        # "A, B and C" (round-31 P2 2, measured). Byte-identical for one or two
        # names, so no existing pin moves.
        _named = (", ".join(_names[:-1])
                  + (" and " if len(_names) > 1 else "") + _names[-1])
        # Agreement in number: two named arguments shipped as "min_confidence and
        # order_by IS not applied" (round-3 P2, measured on a real call).
        _verb = "are" if len(_names) > 1 else "is"
        _them = "them" if _verb == "are" else "it"
        # Every refused argument's OWN reason: a join that keeps only the first
        # names two arguments and explains one (round-6 P2 4, measured).
        _why = "; ".join(reason for _, reason in _unapplied)
        # What the caller actually LOST — per argument, not generic: a `kind`
        # refusal served a WIDER population, it did not serve excluded rows.
        _losses = []
        if "min_confidence" in _names:
            _losses.append("rows they excluded")
        if "order_by" in _names:
            _losses.append("an order they did not ask for")
        if "kind" in _names:
            _losses.append("a wider population than they asked for")
        _loss = ", ".join(_losses[:-1]) + (" and " if len(_losses) > 1 else "") + _losses[-1]
        # The paging requirement is a PRECONDITION of the whole route, so it is
        # emitted before it (set where the route is built, below).
        _page_note = ""
        # The route must terminate HERE. "Pass text=" was the round-1 dead end on
        # the tag arm (`tag=` takes precedence, so the caller re-reads the same
        # sentence); it is a second dead end on the text= arm, which is refused
        # precisely because text= is already set; and it is contradicted by the
        # `filters=` refusal below, so a caller holding both would ping-pong
        # between two messages that each undo the other (round-4 P1).
        if _arm == "tag=":
            if _names == ["kind"]:
                # `tag=` wins over `text=`, so with BOTH set, "drop tag=" alone
                # lands on the text= arm — not the structural arm this route
                # promises, and a PAGED caller then hits "offset/page not
                # supported with text" (round-11 P2, measured). Name every
                # argument that has to go for the destination to be reachable.
                _route = (
                    "To narrow by kind, drop tag= and text=, then pass kind= to "
                    "the structural arm, which applies it"
                    if text else
                    "To narrow by kind, drop tag= and pass kind= to the "
                    "structural arm, which applies it")
            else:
                _route = (f"To use {_them}, drop tag= and pass text= — tag= takes "
                          f"precedence, so keeping it re-reads this same arm")
        elif _arm == "text=":
            if "order_by" in _names and "min_confidence" in _names:
                # Offering order_by='relevance' beside "pass entity_type='point'"
                # implies both fix `them`, but relevance fixes only the ordering
                # and the floor is still refused — the caller lands on a second
                # refusal (round-5 P2, measured verbatim).
                _route = ("Passing entity_type='point' fixes both; "
                          "order_by='relevance' would fix only the ordering, "
                          "leaving the floor refused")
            elif "order_by" in _names:
                _route = (f"To use {_them}, pass entity_type='point' (whose rows "
                          f"carry the signals these orderings read) or "
                          f"order_by='relevance'")
            else:
                _route = "To have the floor applied, pass entity_type='point'"
        else:
            _route = (f"To use {_them}, pass text= — the floor and the ordering "
                      f"are applied on that arm")
        # The structural and tag arms DROP any value, so the SDK never judges it
        # — which means the refusal can be about a value the destination would
        # reject outright. `pass text=` with `min_confidence=1.5` lands on the
        # SDK's range refusal, and `order_by="garbage"` on its vocabulary one, so
        # the route must name the domain that arm actually applies rather than
        # promising the value is applied (round-26 P2 1, measured on both arms).
        # The clause's SUBJECT is the arguments it actually qualifies, not `_them`:
        # `_them` counts every refused argument, so a mixed refusal (one value
        # outside the domain, one inside it, or `kind`, which `text=` DOES apply)
        # told the caller that the perfectly good value was wrong too — round-27's
        # own P2 2 defect, reopened through round-27's pronoun fix (round-28 P2 1,
        # measured: `min_confidence=0.9, order_by="garbage"` "corrected" 0.9, and a
        # `kind` refusal was folded into an ordering domain).
        _domain = []
        _domain_names = []
        if "min_confidence" in _names and not (
                isinstance(min_confidence, (int, float))
                and 0.0 <= min_confidence <= 1.0):
            _domain.append("a floor of 0.0-1.0")
            _domain_names.append("min_confidence")
        if ("order_by" in _names
                and order_by not in ("relevance", "confidence", "graph")):
            # Rendered with braces, not "'a', 'b' or 'c'": the trailing `or` landed
            # immediately before the template's own ", or drop …" (round-27 P2 3c).
            _domain.append("an order in {'relevance', 'confidence', 'graph'}")
            _domain_names.append("order_by")
        if _domain:
            _accepted = (_domain[0] if len(_domain) == 1
                         else ", ".join(_domain[:-1]) + " and " + _domain[-1])
            # No trailing stop: the template appends ", or drop …" to the route,
            # and a full stop here produced "…0.0-1.0., or drop" — the same
            # junction defect round 22 removed from the paging note.
            #
            # The arm is NAMED, not "That arm" (round-27 P2 3a, measured): on the
            # tag route this clause lands straight after "…keeping it re-reads this
            # same arm", so "That arm" bound by proximity to the arm the same
            # message has just said CANNOT apply a floor — self-contradictory in
            # adjacent sentences. And the subject is `_domain_names` — only the
            # arguments actually out of domain — so an in-domain value is never
            # "corrected" and `kind` is never folded into a floor/ordering domain
            # (round-28 P2 1; the earlier `{_them}` counted every refused argument,
            # and restoring it reds EVERY param of the route test — named, not
            # counted: the count said nine and became ten when round 29 added a
            # param to that very test, in the same commit that fixed a stale count).
            _route += (f". The text= arm applies "
                       f"{' and '.join(_domain_names)} only as: {_accepted}")
        if paginated and not (_arm == "tag=" and _names == ["kind"]):
            # `text=` takes no offset/page (measured: following the route with
            # offset= kept answers "offset/page not supported with text"), so a
            # route that sends a PAGED caller there lands on a second refusal
            # (round-9 finding 3). The ONE route that does not land on `text=` is
            # the kind-only tag route — it sends the caller to the structural arm,
            # which pages fine — so the suffix there was advice to drop a
            # capability, naming an arm the route never mentions (round-10 P2).
            #
            # Its own SENTENCE, not a trailing parenthetical (round-21 P2 2,
            # measured): appended at the end of a route with two alternatives it
            # read as qualifying only the last one, and `text=`+`offset=` is
            # refused whatever `entity_type` says (the `text=` arm's `if paginated:`
            # → "offset/page not supported with text" — cited by that string, not
            # by a line number, because a count INSIDE this file drifts with every
            # edit above it; four rounds have now re-pointed this one, 2026-11) — so
            # following the FIRST alternative ("pass entity_type='point'") landed
            # on "offset/page not supported with text". The drop is required for
            # EVERY alternative, so it is stated once, for the route.
            #
            # It is emitted BEFORE the route (see `_page_note` below), not appended
            # to it: appended with its own full stop it collided with the
            # template's ", or drop …" and shipped "… takes no offset., or drop
            # min_confidence for this read" on every paged refusal (round-22 P2 2,
            # measured on all six paged shapes).
            _page_note = " Also drop offset=/page= — text= takes no offset."
        # Only where a floor/ordering is what was refused: the STRUCTURAL arm
        # applies `filters=` together with `kind=` quite happily, so this note on
        # a kind-only tag refusal told the caller to drop a filter that another
        # arm honours — and the route in the same sentence said to use that arm
        # (round-5 P2, measured).
        _filters_note = (
            " No arm applies a property `filters=` together with a confidence "
            "floor or an ordering, so drop filters= if you need this argument."
            if filters and ({"min_confidence", "order_by"} & set(_names)) else ""
        )
        return _SafeError({"error": (
            # "They"/"It" — the SECOND sentence has to agree too. It shipped "It
            # used to be dropped silently" for two arguments, inside one message
            # that then says "To use them", and nothing could tell the two apart
            # (round-30 P2 2, measured: singular kept the gate set green). Same
            # class as the round-3 aux verb and the round-27 domain pronoun.
            f"{_named} {_verb} not applied on the {_arm} arm (#12500): {_why}. "
            f"{'They' if _verb == 'are' else 'It'} "
            f"used to be dropped silently, so the caller got {_loss}.{_filters_note}"
            f"{_page_note} {_route}, or drop {_named} for this read."
        )})
    # ── #12455: `filters=` was ACCEPTED on the `text=` and `tag=` arms and DROPPED
    # `filters` is a STRUCTURAL-path argument. `text=` forwards
    # kind/entity_type/limit/min_confidence/order_by (plus `include_terminal`,
    # promoted from `include_retracted` — never a property filter) into
    # `sdk.tortoise_fts_query`, whose knobs are named (`exclude_status`,
    # `claim_class`, `exclude_turn_echo_session`, `relationship_filter`, …) and
    # which has NO property-filter parameter (sdk.py:40729-40909). `tag=` reads
    # `query_points_by_tag(tag)`, which has no filter parameter either. So a dict
    # a caller passed on EITHER arm was never looked at, and the answer was the
    # unfiltered population with `total`/ordering computed over it — the #6146
    # wrong-answer-indistinguishable-from-right class, the same one #12372
    # removed for `entity_type`.
    #
    # Both arms are covered by ONE guard, placed above them, for the reason
    # #12372 records at length: close the CLASS, not the instance. A guard on
    # `text=` alone left `tag=…, filters=…` (and `tag=…, text=…, filters=…`,
    # where tag takes precedence) still answering the unfiltered tag population
    # — round-1 review proved it with a stub: `[('tag', 'pricing')]`, no error,
    # every row.
    #
    # Honouring it is not the smaller change: it means teaching the fts leg (and
    # the tag reader) to apply property filters at a pre-truncation seam, i.e.
    # SDK SURFACE changes, which this repo's rule reserves to the owner. So the
    # fail-open is closed by REFUSING — the shape `offset=`/`page=` already have
    # on the `text=` arm.
    #
    # `include_retracted` is NOT refused and NOT dropped: it is popped out of
    # `filters` into its own parameter above, and the `text=` arm now forwards it
    # as the fts leg's `include_terminal`. Refusing a name that is not a property
    # filter would be a false block; leaving it unapplied was the same defect one
    # level down. NOTE the `tag=` arm APPLIES the flag through the SAME shared
    # predicate the other arms use (#12502, closed by #13034): it used to carry
    # its own `status != "retracted"` test — a narrower vocabulary than every
    # sibling arm — and now asks `live.is_terminal_status`, position axis
    # included.
    if filters and (text or tag is not None):
        _arm = "tag=" if tag is not None else "text="
        # A caller who set BOTH must drop both to reach the structural path —
        # naming only `tag=` (which wins) sends them back into the guard with
        # `_arm="text="` and the structural path still unreachable (#12455
        # round-2 finding 4, measured by re-running with `tag` removed).
        _also = " and text=" if (tag is not None and text) else ""
        return _SafeError({"error": (
            f"filters= is not applied on the {_arm} arm, and it used to be "
            f"dropped silently (#12455): that arm reads through a leg with no "
            f"property-filter parameter, so your filters would be ignored and "
            f"the UNFILTERED population returned as if they had applied. Drop "
            f"{_arm}{_also} to use the structural path "
            f"(tortoise_query(kind=..., filters={{...}})), or drop filters= for "
            f"this read. (`include_retracted` is NOT affected: it is promoted to "
            f"its own parameter, and the text= arm forwards it as the fts leg's "
            f"include_terminal.)"
        )})
    if tag is not None:
        # #7983: record what this call SERVES — the page delivered from the
        # post-filter list (at most `limit`), for a paginated or un-paginated
        # caller alike. Never inside the accessor: it runs BEFORE the retracted
        # filter below, so it would count Points the caller never receives
        # (f HIGH, the direction that must not happen), and the two tag modes
        # would measure different things.
        rows = _safe(_get_org_sdk()._query_points_by_tag, tag, _record_reads=False)
        if not isinstance(rows, list):
            return rows
        # #12502: this arm used to carry its OWN tombstone test
        # (``status != "retracted"``) — a hand-written SUBSET of the terminal
        # vocabulary, so a superseded / deprecated / archived / ``outdated``
        # row was served as current on the one arm whose docstring promises
        # tombstones on every path. #13034: it now asks the ONE shared predicate
        # (``live.is_terminal_status``) instead of re-spelling a status set, and
        # passes the POSITION axis too — the rows are full ``properties(p)``
        # dicts, so a closed Object (``isClosed``) or one parked in a
        # ``terminal`` pipeline stage is excluded like any other ended record.
        # ``include_retracted`` is still the escape hatch: an audit caller
        # asking for tombstones gets every ended row.
        if not include_retracted:
            rows = [r for r in rows if not _is_terminal_status(
                r.get("status"), bool(r.get("outdated")),
                is_closed=r.get("isClosed"),
                stage_slot=r.get("pipelineSlot"))]
        if not paginated:
            # #10602 review 3: a lone `limit=` used to be ignored HERE too, so a caller
            # asking for 2 rows of a large tag got the whole tagged population back —
            # the served description then told them that was capped. Bound the RESPONSE
            # to `eff_limit` (the same number the structural arm uses); `offset=`/`page=`
            # remain what switches on `{results,total,hasMore}`.
            page_rows = rows[:eff_limit]
            _ledger_record_page("Point", page_rows)  # #7983: the served page
            return page_rows
        eff_offset = offset if offset is not None else 0
        if page is not None:
            eff_offset = (page - 1) * eff_limit
        total = len(rows)
        page_rows = rows[eff_offset:eff_offset + eff_limit]
        _ledger_record_page("Point", page_rows)  # #7983: the page, not the tag
        return {"results": page_rows,
                "total": total,
                "hasMore": eff_offset + eff_limit < total}
    if text:
        if paginated:
            return _SafeError({"error": "offset/page not supported with text — "
                                        "use limit only, or tortoise_search"})
        # #12455 round-1 (P2): `include_retracted` was the same accepted-and-
        # dropped defect one level down — the tool's docstring promises it
        # "surfaces tombstones on every path", and this arm never applied it, so
        # a caller who asked for tombstoned rows got them excluded with no
        # signal. The fts leg already has the knob (`include_terminal`, an
        # EXISTING parameter — no surface change), and its documented semantics
        # are exactly this flag (sdk.py:40915-40924).
        return _safe(_get_org_sdk()._tortoise_fts_query, text, kind=kind,
                     entity_type=entity_type, limit=eff_limit,
                     min_confidence=min_confidence or 0.0,
                     order_by=order_by or "relevance",
                     include_terminal=include_retracted)
    # #10602 review (F3, then round-6 finding 2): `kind`, `skip` and `limit` are
    # reserved filter keys (`security.validate_filter_key`) AND names the binding
    # below already binds, so a caller's `filters={"limit": 5}` collides. The two
    # collisions FAIL DIFFERENTLY, and covering both is the point (both measured on
    # this tree by neutralising this guard):
    #   * `skip`/`limit` are passed to `_safe(...)` itself, so the duplicate is
    #     raised while BINDING THAT CALL — outside `_safe`'s try, which therefore
    #     never sees it — and escapes the tool body as a bare TypeError.
    #   * `kind` is the accessor's first POSITIONAL argument, so the duplicate forms
    #     INSIDE `_safe` (`paginated_query(kind, **{"kind": …})`) and is caught
    #     there — a structured error, but one carrying the internal signature
    #     `paginated_query() got multiple values for argument 'kind'` instead of the
    #     documented "Reserved filter key" refusal. Guarding only {skip, limit}
    #     left that message wrong, which is why the round-6 review reds it.
    # Refused ONCE here, above BOTH arms: the F3 finding was that the plain arm was
    # closed while the `offset=`/`page=` arm still raised (a pre-existing hole eight
    # lines away), and one guard above the branch closes the class rather than the
    # one instance of it.
    # The set is READ from its owner (`tortoise/security.py`), not re-typed here: a
    # second copy is what drifts. (A `frozenset` literal here ALSO used to make this
    # handler's fingerprint non-deterministic — `_code_digest` repr'd `co_consts`, and
    # a multi-element frozenset's repr order follows string hashes, so `served_from`
    # differed between processes over one unchanged tree. That hazard is FIXED at its
    # source: both digests now encode a set order-independently, #10602. The
    # single-owner reason above stands on its own.)
    # `tag`/`text` forward no caller filters at all, so a refusal on those arms is
    # redundant-but-harmless rather than a check on a real collision.
    from tortoise.security import _RESERVED_FILTER_KEYS

    _filters = _public_filters(filters)
    _collide = sorted(set(_filters) & _RESERVED_FILTER_KEYS)
    if _collide:
        return _SafeError({
            "error": f"Reserved filter key: {_collide[0]!r}. This name collides "
                     f"with internal query parameters (kind, skip, limit, "
                     f"kind_<n>). Rename the property.",
        })
    if paginated:
        eff_offset = offset if offset is not None else 0
        if page is not None:
            eff_offset = (page - 1) * eff_limit
        return _safe(_get_org_sdk()._paginated_query, kind, skip=eff_offset,
                     limit=eff_limit, include_retracted=include_retracted,
                     # #7983: the SAME underscore drop as the plain path below,
                     # so one filter dict cannot be a private switch here and a
                     # property filter there.
                     **_filters)
    # #7983: a caller-supplied filter may not set the SDK's PRIVATE switches
    # (PRIVATE_FILTER_KEYS), or a remote agent could turn the read ledger off
    # with a query parameter — a caller-controlled switch on a measurement that
    # is presented as authoritative. A tenant property named `_foo` is still a
    # filter (validate_filter_key accepts it), so ONLY the known switches go.
    # #10602 — the plain structural path is BOUNDED. `eff_limit` has always been
    # computed above (100 when the caller passes none) and was applied only on
    # the tag/text/paginated branches, so a `limit` passed WITHOUT offset=/page=
    # was silently dropped here and `sdk.query` was asked for the whole label.
    # `sdk.query` has no limit of its own (`MATCH (n:Point) WHERE … RETURN
    # properties(n)`, no LIMIT and no ORDER BY), so on the hosted graph
    # `tortoise_query(kind="statement", limit=3)` returned all 15,708 statements:
    # 15,417 ms with no data, and a deterministic `-32009`
    # "wait budget exceeded / retry_after 10" once the read + serialisation
    # outlived `mcp_auth._TRANSPORT_WAIT_BOUND_S` (10 s). Measured 2026-11-05;
    # the same logical read bounded at the source (`offset=0, limit=3`) answers
    # in 1,362 ms with `total=15708`. So the bound is pushed to the ACCESSOR —
    # `paginated_query` is the SDK method that applies LIMIT — rather than
    # slicing the full list here, which would still pay the unbounded read.
    # (`_filters` was computed once, above the paginated branch — this path does
    # not recompute it; one dict, one meaning.)
    bounded = _safe(_get_org_sdk()._paginated_query, kind, skip=0, limit=eff_limit,
                    include_retracted=include_retracted,
                    **_filters)
    # `_safe` returns an `_SafeError` (a dict SUBCLASS) instead of raising, so
    # reading `.get("results")` off it without this gate would turn every
    # database failure into a successful empty read — the false PASS #10602's
    # sibling defect exists to remove.
    if isinstance(bounded, _SafeError):
        return bounded
    # The un-paginated path's contract is a plain list; `paginated_query`
    # answers {results, total, hasMore}, so take only the page.
    result = bounded.get("results", []) if isinstance(bounded, dict) else bounded
    # If empty results and a kind filter was provided, attach suggestion.
    # #12582: `and kind`, not `kind is not None`. A falsy non-str `kind`
    # (`False`, `0`) is the shipped spelling of ABSENT — the same contract #12500
    # gave `min_confidence`/`order_by`, and the same test the SDK itself applies
    # (`sdk.py`: `if kind:` before it builds the clause) — so the read is served
    # the whole population, exactly as `kind=""` is. `kind` is provably a
    # non-empty string by the time this line runs: the validation block above
    # refuses a truthy non-str, so what is left is either falsy (excluded by
    # `and kind`) or a str. The old
    # `is not None` sent that value to `compute_suggestion`, whose `":" not in
    # kind` raised a bare TypeError out of the tool body: an IN-PROCESS caller
    # saw the exception instead of the served read this contract documents. (The
    # answer was never meant to be a refusal — the bullet above says a falsy
    # `kind` "stays served", and it is; the crash was the tool failing to deliver
    # what it had already promised.) Over MCP the wire already refuses a non-str
    # `kind` before dispatch — the published schema is `anyOf[string, null]`,
    # measured with `mcp.list_tools()` — so no client hit this; the body's
    # contract must not depend on the transport narrowing its types. The
    # suggestion feature is unchanged for a non-empty string — the only input it
    # can say anything about.
    if isinstance(result, list) and len(result) == 0 and kind:
        from tortoise.query_suggestions import compute_suggestion
        suggestion = compute_suggestion(kind)
        if suggestion:
            return {"results": result, "suggestion": suggestion}
    return result
