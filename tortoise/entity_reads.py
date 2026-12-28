"""#14592 Phase A — the ONE read layer behind the entity/layer read routes.

The product could WRITE all four ontology layers (Point · Object · Subject ·
Source) and read back only Points. Object and Subject were write-only over REST,
Source had no route at all, and neither relations nor confidence had one — while
every one of those reads already existed behind the MCP door. REST parity is
therefore a REUSE problem, not a query problem, and this module exists so it
stays one: the routes in ``hosted_api`` hold no Cypher of their own.

**What delegates to what** (the table the PR body restates):

===========================================  =========================================
route                                         the function it calls
===========================================  =========================================
``GET /v1/objects``, ``/v1/subjects``         :func:`list_layer` (this module)
``GET /v1/sources``                           ``TortoiseSDK.list_knowledge(kind='source')``
                                              — the ``tortoise_list_knowledge`` door's arm
``GET /v1/{objects,subjects,sources}/{id}``   ``FalkorProjection._resolve_entity`` +
                                              ``projection.entities.filter_source_props``
                                              — the two functions ``TortoiseSDK.get_entity``
                                              (the ``tortoise_get_entity`` door) is composed of
``GET /v1/entities/{id}/relations``           :func:`entity_relations` (this module)
``GET /v1/entities/{id}/belief``              ``TortoiseSDK.check_confidence(claim_id=…)`` +
                                              ``TortoiseSDK._provenance`` +
                                              ``event_store.latest_for_node``
===========================================  =========================================

⛔ **NO MCP TOOL AND NO PUBLIC SDK METHOD IS ADDED OR RENAMED.** The two reads
that had no reusable function (``list_layer``, ``entity_relations``) live here,
free functions over a projection, so Phase B's ``entity_profile`` can adopt them
without a surface change and so this module adds nothing to ``TOOL_REGISTRY`` or
to the public ``TortoiseSDK`` methods (#14592's contradiction test (a)).

⛔ **§2.0 THE RECORD IS TRUTH — these reads do not consult ``TORTOISE_RECORD_SERVE``.**
They read the graph, exactly as ``GET /v1/points`` (the list route this parity
mirrors) and ``GET /v1/search`` already do. The record seam is armed on the
ANCHORED single-point read (``GET /v1/points/{id}``) only; extending it here
would be a second, divergent implementation of a seam with six named fallback
reasons, and pretending otherwise in the response shape would be worse than
saying it: a client of these routes is told nothing about which store answered
because there is only one store being asked. Phase D re-derives against the
record.
"""
from __future__ import annotations

from typing import Any

#: The ontology layers this module can list, with the property that holds each
#: layer's KIND discriminator. Read from the writers' own vocabulary rather than
#: re-spelled here: ``POST /v1/objects`` writes ``objectKind``, ``POST
#: /v1/subjects`` writes ``subjectKind`` (both via ``TortoiseSDK._create_object``
#: / ``_create_subject``), and a filter naming a different property would answer
#: an empty page for a graph full of the thing the caller asked for.
#:
#: ⚠️ These names ride the RESPONSE too — this module returns the layer's stored
#: properties rather than renaming them, which is a deliberate departure from
#: ``GET /v1/points``' ``pointKind`` → ``kind``. There, `kind` is the REST name
#: for a property the point doors never accept as `pointKind`; here the write
#: door's own field name is `objectKind`/`subjectKind`, so a client writes and
#: reads the same word (and `?kind=` filters the thing it names).
#:
#: ⛔ THAT SENTENCE HOLDS FOR EVERY ROW EXCEPT A REDACTED ONE, and the exception is
#: the point of the paragraph rather than a footnote. The name rides the response
#: only through the OPEN arm of the shared predicate —
#: ``projection.entities.label_set_publishable`` — which ``publishable_payload``
#: composes for the REST doors while ``sdk._get_entity`` and ``mcp_server``'s
#: ``_get_auto_detect`` compose it INLINE (⛔ grep the PREDICATE, not
#: ``publishable_payload``: that name occurs ZERO times in ``sdk.py`` or
#: ``mcp_server.py``, so searching for the COMPOSER finds no guard where one
#: exists and sends the reader looking for a filter that is not there). A node
#: whose label set is not entirely publishable — ``(:Object:Source)``,
#: ``(:Subject:Source)`` — takes the ``filter_source_props`` arm, whose allowlist
#: (``_SOURCE_NODE_PROP_NAMES``) carries neither ``objectKind`` nor
#: ``subjectKind``. So a hybrid Object answers ``GET /v1/objects`` (and its by-id
#: route) WITHOUT its kind, while the same node's ``?kind=`` filter still SELECTS
#: it: the row is redacted, never dropped (``list_layer``'s docstring), and a
#: caller must not read the absence as "this row has no kind".
#: ⛔ The withholding is the RECORDED DECISION, not an oversight, so it must not be
#: "fixed" by re-attaching here: ``objectKind`` is **RETIRED** on the document
#: surface (``docs/architecture/STORAGE-ARCHITECTURE.md`` §Q3 — *"a document is not
#: an Object"*, D10/v3.15 §4.4), enforced on the WRITE side by
#: ``_DOC_RETIRED_KEYS`` (#5135) and on the READ side by the allowlist above.
#: ⚠️ Scoped honestly, because the sentence is easy to over-read: ``POST
#: /v1/objects`` DOES write ``objectKind`` — on an ``:Object``, which is why a plain
#: row echoes it. What no shipped door mints is the TWO-LABEL node, so the fixture
#: that seeds one uses a raw write below the doors, and the SDK names the key as
#: undeclared on the way out (its WARNING tells the reader to ``rebuild_all``).
#: Re-attaching it would resurrect a retired field on a hybrid at every door at
#: once. #14659 was filed as an MCP-vs-REST divergence on this field and measured
#: as NO divergence on main: the echo it cites survives only on unmerged #14621
#: review refs and never landed. ⚠️ WHICH refs those are CHURNS as lanes are reaped
#: and worktrees are pruned, so it is a COMMAND's answer and never this sentence's
#: — run ``git for-each-ref --contains 9c42c8ded470`` and read what it prints. A
#: ref name typed here rots into an unfalsifiable claim, and a lane that cannot
#: resolve it reads a live risk as retired. The parity pin lives in
#: ``tests/test_14592_read_parity.py``.
LAYER_KIND_PROP: dict[str, str] = {
    "Object": "objectKind",
    "Subject": "subjectKind",
}

#: The property a layer's rows are ordered by. Objects and Subjects both carry
#: ``name`` (the identity the create doors key them by). Kept as a declaration
#: rather than a query literal so ``list_layer`` cannot order by a property the
#: layer does not have — an ordering property absent from every row makes
#: ``SKIP``/``LIMIT`` windows non-adjacent slices of anything (#5346).
LAYER_ORDER_PROP: dict[str, str] = {"Object": "name", "Subject": "name"}


def _layer_terminal_predicate(label: str) -> str:
    """The layer's OWN terminal vocabulary, through the shared predicate.

    ⛔ ``live._terminal_excluded``'s default is the POINT family
    (``TERMINAL_EXCLUDED_STATUSES``) and it ANDs the legacy ``outdated`` flag,
    which is a Point-only marker. Its docstring says so explicitly: *"The OBJECT
    read surfaces (#3301) pass ``commit_ops.OBJECT_TERMINAL_STATUSES`` — a
    different family with no ``outdated`` member — and must pass
    ``include_outdated_flag=False``"*. Handing an Object/Subject list the Point
    family would hide an entity ended by a word the entity family declares and
    nothing can mark, so the family is chosen per label here rather than
    defaulted.

    Behaviour-preserving TODAY — ``live.py:792`` records that the Object and
    Subject sets are subsets of the Point set and that no entity writer sets
    ``outdated`` — which is exactly why the wrong family would never show up as a
    visible bug, only as a silent drift when either set changes.
    """
    from .commit_ops import OBJECT_TERMINAL_STATUSES, SUBJECT_TERMINAL_STATUSES
    from .live import _terminal_excluded

    family = (SUBJECT_TERMINAL_STATUSES if label == "Subject"
              else OBJECT_TERMINAL_STATUSES)
    return _terminal_excluded("n.status", family, include_outdated_flag=False)


def _safe_label(label: str) -> str:
    """Refuse a label that is not an identifier before it reaches query text.

    The labels this module queries are all constants from :data:`LAYER_KIND_PROP`
    and from navigation's own root table, so this can only fire on a programming
    error — which is exactly when a data-derived value must not be interpolated
    (``navigation._SAFE_LABEL_RE``'s rule, applied at this module's boundary too
    rather than trusting every caller).
    """
    from .navigation import _SAFE_LABEL_RE

    if not _SAFE_LABEL_RE.match(label or ""):
        raise ValueError(f"refusing a non-identifier graph label: {label!r}")
    return label


def list_layer(
    proj: Any,
    label: str,
    *,
    limit: int,
    offset: int = 0,
    kind: str | None = None,
) -> tuple[list[dict], int]:
    """``(rows, total)`` for one ontology layer, paged over a TOTAL order.

    The read behind ``GET /v1/objects`` and ``GET /v1/subjects``. There was no
    list read for either layer anywhere in the tree (verified: no
    ``list_knowledge`` arm, no SDK method, no MCP tool), which is what made the
    layers write-only; this is that read, in ONE place.

    ``total`` is an EXACT ``count()`` under the same WHERE as the page, not a
    ``limit+1`` probe — so the route can publish a real total rather than a
    lower bound wearing a total's clothes (``truncation.py``'s recorded rule),
    and a caller can walk ``offset`` to completion.

    ``skip``/``limit`` paging requires the order to be TOTAL (#5346): ``name``
    alone is not (two Objects may share one name — #3590 D2 makes same-name
    carriers legal), and with a non-total order the separate query each page
    issues returns non-adjacent slices, so a walk drops rows and repeats others
    while the count still reports the enumeration complete. ``id(n)`` is unique
    per node, so ``(name, id(n))`` is total. Deliberately ``id(n)`` rather than
    ``n.id``: entity ids are NOT unique across labels and ids are the thing this
    layer's own writes can collide on.

    ⛔ ENDED ROWS ARE EXCLUDED from the list, and reachable by id — the same
    tombstone contract ``GET /v1/points`` states (#432/#689/#13034), read through
    the SAME shared predicate (``live._terminal_excluded``) so the vocabulary and
    the position axis cannot drift between the two list routes — with the layer's
    OWN status family (see ``_layer_terminal_predicate``), never the Point one.

    ⛔ AND EVERY ROW IS GRADED BY ITS LABEL SET (#14593 review P1, measured).
    ``MATCH (n:Object)`` matches a hybrid ``(:Object:Source)`` — the shape
    ``mcp_server``'s #4649 blast-radius case and ``tool_registry``'s #13114 note
    both name as real — so ``RETURN properties(n)`` published that node's stored
    ``text``/``content`` here while the BY-ID route withheld it through the same
    ``#3998`` rule (``hosted_api._layer_payload``). A disclosure guarantee that
    holds on one read path and not another is not a guarantee, which is #3998's
    own argument one route over. The page query therefore returns ``labels(n)``
    with each row — a row carrying only ``properties(n)`` CANNOT be graded, and
    an ungraded row is what the finding measured — and each map goes through
    ``projection.entities.publishable_payload``, the one composition of the
    shared decision and the shared filter.

    ⛔ The row is REDACTED, never DROPPED. A hybrid node genuinely IS this layer
    — ``POST /v1/objects`` can reach it, its by-id route answers it — so hiding
    it from the list would make ``total`` disagree with what a by-id walk can
    reach and would answer "this layer holds N" over N rows of which one is
    unreachable. Withholding the denied properties is the same answer the by-id
    route gives for the same node.
    """
    label = _safe_label(label)
    order_prop = LAYER_ORDER_PROP.get(label)
    kind_prop = LAYER_KIND_PROP.get(label)
    if order_prop is None or kind_prop is None:
        raise ValueError(f"list_layer has no declaration for label {label!r}")

    # #8447's sibling hazard, one direction over: an offset past the end is a
    # legitimate EMPTY page (not an error), but a NEGATIVE one is a caller bug
    # that would otherwise reach Cypher. The route's own ``Query(ge=0)`` refuses
    # it at the door; this is the belt to that braces so a direct caller cannot
    # smuggle one in.
    if offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset}")
    if limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")

    conditions = [_layer_terminal_predicate(label)]
    params: dict[str, Any] = {}
    if kind:
        # ⛔ THE TWO SPELLINGS OF ONE KIND ARE THE SAME KIND, so the filter is an
        # equivalence set, not equality. `core:team` and `team` are both admitted
        # by the route's validator, and both are storable: a blank kind is
        # DROPPED by `kind_fallbacks.named_kind` (which also TRIMS surrounding
        # whitespace, so the stored value is the caller's spelling apart from
        # that trim), an uninstalled NAMESPACE is refused by
        # `hosted_api._require_approved_kind` when the graph's approval set is
        # not ``None`` — the #2714 back-compat rule in
        # `pack_state.kind_namespace_is_approved`: ``None`` means no
        # `:PackInstall` records AND no `:PackSelection` marker (every namespace
        # admitted), while a graph CONFIGURED empty (`set_graph_packs(packs=[])`,
        # #2728) resolves to ``frozenset()`` and refuses — UNLESS its data leg
        # already carries the namespace (`recorded ∪ data`, #2714 indicator 2, so
        # a namespace this graph has written stays writable). That is a check on
        # the namespace, never on the spelling — and nothing else rewrites the
        # value.
        # Measured: one
        # graph holds `team` and `core:team` side by side. So an EQUALITY filter
        # answered `200 count: 0, truncated: false` for the spelling that
        # happened not to be the stored one — the "byte-identical to *this graph
        # names no such thing*" page this read exists not to produce, and it was
        # a spelling the route's own refusal list recommends. The set is
        # {bare, core:bare} for a `core:`-namespaced kind and its bare form, plus
        # any RETIRED spelling declared in `LEGACY_KIND_ALIASES` (#16871 — e.g.
        # `dev:risk` for `core:risk`); any other arbitrary namespace stays exact
        # — `zzz:goal` names one value and must not pull in the bare `goal` rows.
        # ⛔ `kind_is_known` appears nowhere in this rule: it is a boolean
        # VALIDATOR (reached on a create through the warn-not-block
        # `kind_other_layer` advisory, and none of those calls raises or
        # rewrites), and a count of its calls is a property of the door and the
        # spelling, so no number for it is quoted here.
        from tortoise.kind_layers import NIL_KINDS

        kinds = kind_equivalents(kind)
        kcids: list[str] = []
        if kind not in NIL_KINDS:
            from tortoise.concept_cache import ConceptCache
            from tortoise.skos_kind_resolver import (
                legacy_alias_concept_ids,
                resolve_kind_concept_id,
            )

            _cc = None
            try:
                _loaded_cc = ConceptCache.snapshot_for_projection(proj)
                if getattr(_loaded_cc, "_concepts", None):
                    _cc = _loaded_cc
            except Exception:
                _cc = None
            _table_map = {
                "Subject": "subject",
                "Object": "object",
                "Event": "event",
                "Source": "document" if kind_prop == "documentKind" else "source",
            }
            _cid = resolve_kind_concept_id(
                kind,
                table=_table_map.get(label),
                concept_cache=_cc,
                fallback_to_other=False,
            )
            if _cid:
                if _cc is not None and _cid in _cc._concepts:
                    kcids = sorted(_cc.read_filter_concepts(_cid) or (_cid,))
                else:
                    kcids = [_cid]
            # #16871: pre-promotion rows keep their retired Concept's id (e.g.
            # old dev:risk); include those ids so a kind filter finds them.
            for alias_cid in legacy_alias_concept_ids(
                    kind, table=_table_map.get(label)):
                if alias_cid not in kcids:
                    kcids.append(alias_cid)
        kcid_prop = "genreConceptId" if kind_prop == "documentKind" else "kindConceptId"
        if kcids:
            conditions.append(f"(n.{kind_prop} IN $kinds OR n.{kcid_prop} IN $kcids)")
            params = {"kinds": kinds, "kcids": kcids}
        else:
            conditions.append(f"n.{kind_prop} IN $kinds")
            params = {"kinds": kinds}
    from tortoise.ep_visibility import resolve_visible_ids

    _vis = resolve_visible_ids()
    if _vis is not None and len(_vis) == 0:
        return [], 0
    if _vis is not None:
        conditions.append("n.id IN $vis_ids")
        params["vis_ids"] = sorted(_vis)
    where = " AND ".join(conditions)

    # ⛔ `ro_query` (GRAPH.RO_QUERY), never `query`, on every read in this module.
    # The verb is part of the contract, not a style choice (`cache_eviction.py`
    # states the same rule at its own boundary): `query` is GRAPH.QUERY, which
    # MINTS the named graph when it does not exist, and it is also the verb this
    # repo's privatisation ratchet counts as residue on an untyped receiver. A
    # GET that creates the store it was asked to read is a write, and this module
    # holds only reads.
    #
    # ⚠️ INHERITED RESIDUE, stated rather than implied — SEVEN delegated helpers
    # behind these GETs still resolve through GRAPH.QUERY (`query`), the verb
    # that MINTS a graph which does not exist; this module's OWN calls hold the
    # `ro_query` rule above. `proj.g.query` is the wrapper that dispatches that
    # minting verb (`projection/__init__.py::_ProjectionHandle.query` →
    # `_dispatch_decided(…, "query", …)`), which is why this is residue and not
    # a style note. Enumerated PER ROUTE rather than counted, because a count
    # with no route beside it is what let this paragraph read two of five, and
    # then four of five, and then five of six, under three separate reviewers:
    #
    #   * `projection.FalkorProjection._resolve_entity`
    #     (`projection/__init__.py:21546`) — behind every by-id route
    #     (`/v1/objects/{id}`, `/v1/subjects/{id}`, `/v1/sources/{id}`) AND
    #     `/belief`'s own resolution;
    #   * `navigation._resolve_root` (`navigation.py:111`) — behind
    #     `entity_relations`;
    #   * `TortoiseSDK._list_sources` (`sdk.py:32338`) — behind `/v1/sources`,
    #     which reaches it through `list_knowledge(kind='source')`;
    #   * `ep.TortoiseEP._read_node` (`ep.py:825`, the `self.g.query` at `:839`)
    #     — behind `/belief`, through `sdk.check_confidence(claim_id=…)` →
    #     `_get_confidence` → `ep.compute_confidence`;
    #   * `TortoiseSDK._get_point` (`sdk.py:31173`, the cache arm's
    #     `_cache_handle().g.query` at `:31258`) — behind `/belief`'s evidence
    #     arm for a Point, through `sdk._provenance`;
    #   * `TortoiseSDK._provenance` itself (`sdk.py:39069`) — the CALLER of
    #     `_get_point` above, and its own minting reads are the Subject arm at
    #     `:39105` and the delegation rels at `:39142`, on top of
    #     `_raw_entry_for_point`'s `proj.g.query` at `:39052` and
    #     `resolve_entity_id_same_entity(proj.g, …)` at `:39101`
    #     (`entity_identity.py`'s `g.query`) — so listing only its callee would
    #     read as one locus where there are three;
    #   * `TortoiseSDK._uncalibrated_ep_participants` (`sdk.py:44601`, the
    #     `proj.g.query` inside its per-label loop) — behind EVERY `/belief` that
    #     has a belief to report, through `sdk.check_confidence` →
    #     `_get_confidence` → `_ensure_calibrated` (that gate is on by default:
    #     `_ep_require_calibration_default()` is `True`).
    #
    # The unit is ENTRY-POINT HELPERS (seven), over nine query-issuing functions
    # once the callees named above are counted — stated explicitly because the
    # sentence that follows is easy to read as a complete census of FUNCTIONS.
    #
    # So "the new GETs cannot mint a graph" is true of the Cypher IN THIS MODULE
    # and NOT yet of those seven resolutions: the object/subject by-id routes
    # inherit one, `entity_relations` one, `/v1/sources` one, and `/belief` four
    # (`_read_node` + `_provenance` + its `_get_point` callee +
    # `_uncalibrated_ep_participants`) on top of the
    # `_resolve_entity` its own resolution already reaches. Fixing them is pre-existing debt in their own
    # homes; it is not a guarantee this module's comment can confer. ⛔ A reader
    # auditing these routes' write-verb exposure takes this paragraph as the
    # COMPLETE residual, so an enumeration that is short by even one is a false
    # clean verdict on a route — the "claim wider than the measurement" class
    # this comment exists to prevent.
    #
    # ⛔ And ONE MORE, which the SEVEN above do not cover and a review measured
    # (P3): every one of the eight routes is served with
    # `attach_projection=True` (`hosted_api._data_sdk_with_projection`), and
    # `Projection.__init__` runs `_ensure_indexes()`, whose body issues
    # `self.g.query("CREATE INDEX …")` / a `DROP INDEX …` — so on a graph whose
    # schema is not current, the FIRST GET of ANY route here mints schema. That
    # is a SEPARATELY DECLARED write class (`_graph_metadata_write_scope(
    # "schema-ddl")`, #9124), not an undeclared one, and it is conditional on
    # `_schema_is_current()` — but it does mean no route in this file is literally
    # free of `GRAPH.QUERY`, so a reader must not take the seven resolutions above
    # as the whole story: "the new GETs cannot mint a graph" is true of the Cypher
    # in THIS MODULE and of those resolutions only.
    #
    # ⛔ AND THE HANDLE OPEN IS NOT FREE EITHER, measured rather than assumed
    # (review at 6c6b0f88): an instrumented census of `_GuardedGraph.query` shows
    # FOUR statements issued by the projection open on EVERY one of the eight
    # routes, before the route's own read — `FalkorProjection._probe_ok` (×2),
    # `_schema_is_current` and `_array_valued_fts_prop_exists` — all through
    # `query`, the minting verb. So this paragraph's "seven resolutions" is a
    # census of ROUTE-LEVEL reads, NOT of every GRAPH.QUERY a request can emit:
    # the open is shared, pre-existing machinery (`_data_sdk_offloaded(
    # attach_projection=True)`), it fires whether or not the schema is current,
    # and fixing the seven does not make these GETs non-minting. Anyone auditing
    # write-verb exposure must count the open too.
    total_rows = proj.g.ro_query(
        f"MATCH (n:{label}) WHERE {where} RETURN count(n)", params=params,
    ).result_set
    total = int(total_rows[0][0]) if total_rows else 0
    # ``labels(n)`` rides the page so each row can be graded; without it a row's
    # label set is unknowable here and the page cannot apply the ``#3998`` rule
    # at all (see the docstring). ``count(n)`` above is deliberately UNCHANGED by
    # that rule: the row is redacted, not dropped, so the total still counts the
    # rows the page can return.
    from .ep_visibility import strip_internal_ep_props
    from .projection.entities import publishable_payload

    rows = proj.g.ro_query(
        f"MATCH (n:{label}) WHERE {where} RETURN properties(n), labels(n) "
        f"ORDER BY n.{order_prop}, id(n) SKIP $skip LIMIT $limit",
        params={**params, "skip": offset, "limit": limit},
    ).result_set
    # A 1-column row is the pre-fix shape (mock fixtures, older drivers): the
    # label set is then unknowable, and the branch label is the strongest thing
    # the row states — the same fallback the by-id routes take for an entry that
    # carries no ``labels``, rather than a silent skip of the rule.
    return [
        strip_internal_ep_props(
            publishable_payload(dict(r[0]), r[1] if len(r) > 1 else [label]),
            visible_ids=_vis,
        )
        for r in rows
    ], total


def kind_equivalents(kind: str) -> list[str]:
    """The spellings that NAME THE SAME KIND as ``kind`` on the read path.

    The base rule is ``[bare, core:bare]`` — deliberately NOT a namespace-stripping
    generalisation: an arbitrary namespace (``zzz:goal``) is its own vocabulary
    item, so it answers only itself, while the repo's ``core:`` namespace and the
    bare form are two spellings of one value (``kind_layers.declares_subject``
    states the same equivalence for the binder). ``NIL_KINDS`` is its own pair.

    #16871: a RETIRED spelling declared in ``pack_registry.LEGACY_KIND_ALIASES``
    (e.g. ``dev:risk`` for ``core:risk``, ``agent-ops:rule`` for ``core:rule``) is
    also an equivalence member — stored rows carry those spellings verbatim.
    """
    from tortoise.kind_layers import NIL_KINDS

    if kind in NIL_KINDS:
        return sorted(NIL_KINDS)
    from tortoise.skos_kind_resolver import legacy_equivalence_spellings

    equivalents = set(legacy_equivalence_spellings(kind))
    namespace, sep, bare = kind.partition(":")
    if not sep:
        equivalents |= {kind, f"core:{kind}"}
    elif namespace == "core":
        equivalents |= {kind, bare}
    return sorted(equivalents)


def layer_kind_values(proj: Any, label: str) -> frozenset[str]:
    """The ``<layer>Kind`` spellings this graph actually CARRIES on ``label``.

    The second half of the vocabulary a layer list route validates its ``kind``
    filter against (``hosted_api._refuse_unknown_layer_kind``); the first half is
    the DECLARED vocabulary (:func:`tortoise.kind_layers.declared_layers`).

    ⛔ It is read from the GRAPH and not from a constant because the write doors
    on this property are OPEN: ``POST /v1/objects`` persists an ``objectKind`` no
    vocabulary declares (``commit_schema``'s #5202 note),
    ``create_subject(subjectKind="Subject")`` is accepted and STORED, and a pack
    names its own spellings (``venture:tranche``). A validator built ONLY from the
    declared vocabulary would refuse a filter over a row that exists — a false
    block on data the caller can otherwise page to and read by id, which is the
    over-block direction and worse than the silence it would be replacing.

    ⛔ NO terminal predicate and NO ``kind`` filter of its own: this answers
    "which spellings does this layer hold", so a kind whose rows are ALL
    tombstoned is still a real kind and its filtered page is honestly EMPTY.
    Reusing the list read's own WHERE here would make a fully-ended kind
    unanswerable by filter — reintroducing the same ambiguity one level down.

    ``label`` is a constant from :data:`LAYER_KIND_PROP`, and the property name
    comes from that map rather than from any caller, so nothing here is
    caller-controlled query text. ``ro_query`` on the same contract as every
    other call in this module.
    """
    label = _safe_label(label)
    kind_prop = LAYER_KIND_PROP.get(label)
    if kind_prop is None:
        raise ValueError(
            f"layer_kind_values has no declaration for label {label!r}")
    rows = proj.g.ro_query(
        f"MATCH (n:{label}) WHERE n.{kind_prop} IS NOT NULL "
        f"RETURN DISTINCT n.{kind_prop}",
    ).result_set
    return frozenset(str(r[0]) for r in rows if r[0] is not None)


#: The most characters of a neighbour's own text a relation row carries. The
#: same VALUE as the inline ``[:200]`` in ``search_engine.get_relationships``'
#: ``related_content`` (there is no named constant there to share) — a relation
#: list is per-EDGE, so an unbounded preview scales as
#: ``limit × largest neighbour body`` (#14593 review P2, measured at 4000 chars
#: through a Point). Deliberately NOT imported from ``search_engine``: that slice
#: is inline to its own rendering, and coupling the two would mean a change there
#: silently re-caps a public REST field here.
_ENDPOINT_NAME_MAX = 200

#: ⛔ THE NEIGHBOUR'S PREVIEW IS GRADED BY ITS WHOLE LABEL SET (#14641).
#: ``_endpoint_name`` below is the per-layer SELECTION (``:Source`` → url,
#: ``:Point`` → content else name, every other label → name/url/id/eventId, and
#: the fallback deliberately never reads ``content``: it is a LEGACY DOCUMENT
#: PAYLOAD per ``projection.entities._DOC_RETIRED_KEYS``, and a bare
#: ``(:Document {id})`` left behind by an interrupted
#: ``relabel_legacy_documents`` was MEASURED to answer ``other.name`` with its
#: full planted body under the old blanket coalesce). ⛔ What the selection may
#: READ is decided FIRST, by ``projection.entities.publishable_payload`` — the
#: shared composition of ``label_set_publishable`` + ``filter_source_props``
#: the ROOT half (``_root_preview``) grades through. A Cypher ``CASE`` keyed on
#: one label was the hole #14641's comment measured: a ``(:Point:Document)``
#: neighbour took the ``m:Point`` arm and published up to ``_ENDPOINT_NAME_MAX``
#: characters of its ``content`` as ``other.name`` while the root half of the
#: SAME response withheld it. A ``CASE`` in Cypher can only test label
#: MEMBERSHIP, never run the shared allow-list, so the rule lives in
#: ``_endpoint_name`` beside ``_root_preview``'s own call; the query returns the
#: candidate properties, and both sides grade through the same
#: ``publishable_payload`` so neither can publish a property the other withholds
#: (their *selection* still differs — see ``_root_preview``).
_ENDPOINT_NAME_KEYS = ("url", "name", "content", "id", "eventId")

#: The row shape ``entity_relations``' query returns, in order —
#: ``_endpoint_preview`` pins the candidate slice with ``zip(..., strict=True)``
#: (slice length only); the relation loop reads the positions below, so
#: reordering the outer ``RETURN`` (the CALL wrapper that projects the inner
#: arms' columns by name) must update both:
#: 0 ``oid`` · 1 ``labels`` · 2 ``url`` · 3 ``name`` · 4 ``content`` ·
#: 5 ``nid`` · 6 ``eid`` · 7 ``mechanism`` · 8 ``declared`` · 9 ``idx`` ·
#: 10 ``direction`` · 11 ``rid``.


def _root_preview(entity_id: str, root_label: str, root: dict,
                  labels: list[str] | None = None) -> dict:
    """The entity the caller ASKED for — same BOUND, same FLAG, not same coalesce.

    ⛔ THE PARITY IS CAP + FLAG, AND ONLY THAT (#14593 review, four rounds). The
    CAP (``_ENDPOINT_NAME_MAX``) and the ``nameTruncated`` FLAG are shared with a
    neighbour's preview, so a client may treat both sides the same way.

    ⛔ THE COALESCE IS NOT SHARED, and this docstring does NOT paraphrase it —
    earlier revisions did, three times, and each copy was wider than the code:
    "the same coalesce … so the two sides render the same way" (wrong: they do
    not), "the asymmetry is SOURCE-SHAPED" (wrong: it is not layer-specific), and
    a per-layer restatement that gave ``:Point → content`` while the arm is
    ``coalesce(m.content, m.name)``. The rule has ONE home — the code:
    ``_endpoint_name`` BELOW (the neighbour side, per layer, graded by the whole
    label set) and ``raw = …`` BELOW (the root side, one ``or``-chain over the
    published map). Read those two sites.

    What is asserted HERE is only what was measured, and it is enough to stop the
    mistake this paragraph exists for: the two sides CAN answer different strings
    for the same node — MEASURED on this head for a ``:Point`` carrying both
    ``name`` and ``content``, for a ``:Source`` carrying a ``name``, and for an
    ``:Event`` carrying ``content``. ``_create_source(url, "web",
    name="My Doc Name")`` is the shortest of the three: ``name: "My Doc Name"`` as
    a ROOT, ``name: <url>`` as a neighbour.
    ⛔ Operationally: do not dedupe ``entity.name`` against ``other.name`` on any
    layer, and do not infer the per-layer rule from this comment — it does not
    state one.

    The full body of a Point is not lost by the cap: the root is by definition
    reachable at its own route (``/v1/points/{id}`` and siblings), and this route
    answers "what is this entity connected to", not "give me its text".

    ``:Source`` cannot reach ``content`` here, and the reason is a GRADED LABEL
    SET rather than the resolution branch. ⛔ An earlier revision said
    ``navigation._resolve_root`` "filters a Source root before this point" — true
    of a plain ``:Source``, FALSE of a hybrid, because that helper tested the
    branch label it matched (``label == "Source"``) and a ``(:Object:Source)``
    root resolves through the ``Object`` branch (#14593 review P2, measured: the
    hybrid's stored ``content`` came back as ``entity.name`` here). Both halves
    are fixed: ``_resolve_root`` now grades ``labels(n)``, AND this helper grades
    the propagated label set through the same shared
    ``projection.entities.publishable_payload`` before the coalesce runs — so a
    caller that ever hands this function an unfiltered map cannot re-open the
    disclosure through the name field.
    """
    from .projection.entities import publishable_payload

    published = publishable_payload(root, labels if labels else [root_label])
    raw = (published.get("name") or published.get("content")
           or published.get("url") or published.get("eventId"))
    name = None if raw is None else str(raw)
    return {
        "id": entity_id,
        "label": root_label,
        "name": None if name is None else name[:_ENDPOINT_NAME_MAX],
        "nameTruncated": name is not None and len(name) > _ENDPOINT_NAME_MAX,
    }


def _endpoint_preview(row: Any) -> dict:
    """The OTHER endpoint of one edge, as identity + label + its own name.

    ⛔ Deliberately NOT ``properties(m)``. Two reasons, and the second is not
    stylistic: (1) a relation list's payload is per-EDGE, so returning whole
    nodes multiplies a dense node's fan-out by its neighbours' size; (2) a
    ``:Source`` neighbour would hand back its stored payload — the exact
    disclosure ``#3998``'s filter exists to stop, on a route that never asked for
    it.

    ⛔ THE BOUND IS PART OF THE CONTRACT, not a nicety (#14593 review P2). The
    field is a *preview*, and ``_ENDPOINT_NAME_MAX`` is the same 200-character
    limit ``search_engine.get_relationships`` applies to the equivalent
    ``related_content``. Without it this route's per-request size scaled as
    ``limit × largest neighbour body``: MEASURED on this tree, one ``related``
    edge between two Points whose ``content`` was 4000 characters returned
    ``other.name`` at 4000 — a ``:Point`` carries no ``name``, so the fallback
    landed on ``content`` — and ``limit`` is ``le=1000``. A cut is MARKED
    (``nameTruncated`` below) rather than silent, because a shortened value a
    caller cannot detect is the "absence read as an answer" class this PR
    removes elsewhere.

    ⛔ The per-layer SELECTION is ``_endpoint_name`` below, run over the map
    ``publishable_payload`` graded from the WHOLE label set — the arms are not
    restated here, read that helper. A single blanket ``coalesce(m.name,
    m.content, m.url)`` reached ``content`` for a ``:Source`` too — the ``#3998``
    payload disclosure arriving through the name field, which
    ``filter_source_props`` never sees — and a Cypher ``CASE`` keyed on one
    label reached ``content`` for a ``(:Point:Document)`` hybrid (#14641's
    comment). The row's ``url``/``name``/``content``/``id``/``eventId`` columns
    are the only candidate properties the query returns.
    """
    labels = list(row[1] or [])
    props = dict(zip(_ENDPOINT_NAME_KEYS, row[2:7], strict=True))
    raw = _endpoint_name(props, labels)
    name = None if raw is None else str(raw)
    return {
        "id": row[0],
        "label": (labels[0] if labels else None),
        "name": None if name is None else name[:_ENDPOINT_NAME_MAX],
        "nameTruncated": name is not None and len(name) > _ENDPOINT_NAME_MAX,
    }


def _endpoint_name(props: dict, labels: list[str]) -> Any:
    """The neighbour's published name, graded by its WHOLE label set (#14641).

    The selection is the per-layer rule the Cypher ``CASE`` used to spell —
    ``:Source`` answers its ``url``, ``:Point`` its ``content`` else ``name``,
    every other label its ``name``/``url``/``id``/``eventId`` — run over the map
    ``projection.entities.publishable_payload`` has ALREADY graded. A node whose
    label set is not entirely publishable therefore reaches the selection with
    its denied properties removed (``content`` is not on
    ``_SOURCE_NODE_PROP_NAMES``), so a ``(:Point:Document)`` neighbour answers
    its ``name`` or identity rather than its stored body — the same decision the
    ROOT half of the response makes in ``_root_preview``.

    ⛔ ``coalesce`` semantics, not Python truthiness: an empty string is a VALUE
    (Cypher's ``coalesce`` skips only NULL), so ``name=""`` must not fall
    through to the next property.
    ⛔ ``m.eventId`` last in the fallback, the same order the IDENTITY
    projection uses in the SELECT beside this one (``coalesce(m.id, m.eventId,
    m.url) AS oid``): since #15734 an ``:Event``'s canonical identity key is
    ``id`` and every writer mirrors ``eventId`` beside it, but the alias is
    still read here because a legacy graph may hold a node an older build
    minted with ``eventId`` only (``_heal_event_identity`` repairs those on
    open, and until it has, this coalesce is what keeps an unnamed Event
    neighbour from answering ``name: null`` while the SAME row carried its
    eventId as ``other.id`` — measured (#14593 review P3)). ``:Event`` loses
    nothing from the fallback: its narrative lives in ``session_narrative``,
    never on the node (``_EVENT_SERVER_MANAGED_PROPS``).
    """
    from .projection.entities import publishable_payload

    published = publishable_payload(props, labels)

    def coalesce(*values: Any) -> Any:
        for value in values:
            if value is not None:
                return value
        return None

    if "Source" in labels:
        return coalesce(published.get("url"))
    if "Point" in labels:
        return coalesce(published.get("content"), published.get("name"))
    return coalesce(published.get("name"), published.get("url"),
                    published.get("id"), published.get("eventId"))


def entity_relations(
    proj: Any,
    entity_id: str,
    *,
    limit: int,
    offset: int = 0,
) -> tuple[dict, int]:
    """``(body, candidates)`` for every directed edge touching ``entity_id``.

    The read behind ``GET /v1/entities/{id}/relations``. ⛔ **No existing
    function returns this**, which is why it is extracted rather than reused —
    and the two nearest neighbours each answer a different question, stated here
    so a future lane does not "consolidate" onto the wrong one:

    * ``navigation.entityProfile`` follows EVERY edge type and (since #14852)
      reports each hop's edge endpoints in the edge's own order — but as a HOP
      pair, relative to the walked node (a depth>=2 hop leaves the root), deduped
      by ``visited``: a profile, not a paginated list of one entity's edges.
    * ``search_engine.get_relationships`` (one of the two legs behind
      ``sdk._expand_relationships``) carries direction, but only for the
      EPISTEMIC predicates (``IMPL|NAND|hasPart``, direct or operator-mediated).
      ⚠️ SINCE #15097 the expand arm itself is WIDER than this accessor: it also
      walks every structural edge (provenance, containment, entity links) through
      ``navigation.walk(..., structural_only=True)``. It still answers a
      DIFFERENT question than this route — a walk from one root (``hops`` deep,
      deduped by ``visited``, one entry per traversed edge with
      ``from``/``to`` and ``depth``) rather than a paginated list of ONE entity's
      directly-touching edges across both orientations, each with its
      ``declaredBy`` packs and a ``candidates`` probe. Answering this route from
      a walk would lose the paging contract and the declaration, which is why it
      is not consolidated here.

    Direction, predicate and mechanism are kept as three separate facts rather
    than folded into one string, because they are three: ``mechanism`` is the
    stored edge type (``IMPL``/``NAND``/``hasPart`` for an operator's typed edge,
    or the predicate itself for a structural edge), ``predicate`` is the verb the
    edge carries (``r.label`` where an operator named one, else the type), and
    ``direction`` says which end of it this node sits on. That vocabulary is
    ``get_relationships``', not a second one invented here.

    ⛔ **THE DECLARATION IS THREE-VALUED, NEVER TWO.** ``declaredBy`` is a list of
    pack namespaces, ``[]`` means *"no installed pack is NAMED for this
    predicate"* (a core or structural predicate — legal and ordinary), and
    ``declarationsReadable: false`` means *"the registry could not be asked"*.
    Flattening the third into ``[]`` would report an unreadable registry as a
    positive finding about a vocabulary we could not see.

    ``candidates`` is the ``limit + 1`` PROBE row, exactly as ``GET /v1/points``
    reads its own cap: it proves *there are more edges than this page delivers*
    without a second COUNT over the whole edge set, so the caller passes
    ``exact=False`` and never publishes the probe as a total.
    """
    from .ep_visibility import resolve_visible_ids as _resolve_visible_ids_early
    from .navigation import _HOP_KEYS, _resolve_root
    _vis_early = _resolve_visible_ids_early()
    if _vis_early is not None and len(_vis_early) == 0:
        return ({"entity": None, "relations": [], "count": 0,
                 "declarationsReadable": True}, 0)

    # Identity comes from navigation's own root table (`_resolve_root` is the
    # index-backed labeled union `entityProfile`/`tortoise_traverse` resolve a
    # traversal root with), so a url-keyed `:Source` — which carries no `id` —
    # is addressable here exactly as it is there, and there is no second
    # label→identity table to drift (#5448).
    #
    # ⚠️ A URL cannot be passed on the ROUTE (`{entity_id}` is one segment, and a
    # URL contains `/`), so a url-keyed Source reaches its relations only through
    # this function, not through `GET /v1/entities/{id}/relations`. Its own
    # document read is `/v1/sources/{url}` (which uses the `:path` converter).
    # Stated rather than implied, because the alternative — a `:path` converter
    # here — would greedily swallow the trailing `/relations`.
    root_label, root, root_key, root_labels = _resolve_root(
        proj.g, entity_id, visible_ids=_vis_early)
    if root_label is None:
        return ({"entity": None, "relations": [], "count": 0,
                 "declarationsReadable": True}, 0)
    _safe_label(root_label)
    if root_key not in _HOP_KEYS:
        # `_resolve_root` can only produce a key from its own constant table;
        # this cannot fire unless that table gained a fourth identity key that
        # this build's `_HOP_KEYS` has not seen. Refuse rather than interpolate.
        raise ValueError(
            f"resolution produced an unsupported identity key {root_key!r}")

    # ⛔ `CALL { … } RETURN … ORDER BY … SKIP/LIMIT`, NOT `… UNION ALL … ORDER BY
    # … SKIP/LIMIT` directly. The flat form SILENTLY DROPS the window on the
    # deployed engine (FalkorDB graph module 42006): measured at three parallel
    # edges, `SKIP 0/1/2/3 LIMIT 2` each returned the SAME first rows, so
    # `offset` was inert and the store returned the node's ENTIRE edge set on
    # every request — `rows[:limit]` below would have been the only bound. The
    # single-branch form is unaffected (which is why `list_layer`'s paging
    # works), so this is the UNION shape's bug, not a parameter problem. The
    # wrapped form was measured to page correctly (`skip=0 → [B,C]`,
    # `skip=1 → [C,D]`).
    from .ep_visibility import (
        is_id_visible as _is_id_visible,
    )
    from .ep_visibility import (
        operator_visible_endpoints as _operator_visible_endpoints,
    )
    from .ep_visibility import (
        resolve_visible_ids as _resolve_visible_ids,
    )

    _vis = _resolve_visible_ids()
    _vis_clause = (
        "AND coalesce(m.id, m.eventId, m.url) IN $_ep_vis_ids "
        if _vis is not None
        else ""
    )
    inner = (
        f"MATCH (n:{root_label} {{{root_key}:$eid}})-[r]->(m) "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE', 'BROADER', 'RELATED', 'EXACT_MATCH'] "
        "AND NOT m:Concept AND NOT m:ConceptScheme "
        f"{_vis_clause}"
        "RETURN coalesce(m.id, m.eventId, m.url) AS oid, labels(m) AS labels, "
        "       m.url AS url, m.name AS name, m.content AS content, "
        "       m.id AS nid, m.eventId AS eid, "
        "       type(r) AS mechanism, coalesce(r.label, '') AS declared, "
        "       r.idx AS idx, 'out' AS direction, id(r) AS rid "
        "UNION ALL "
        f"MATCH (n:{root_label} {{{root_key}:$eid}})<-[r]-(m) "
        # ⛔ A SELF-LOOP matches BOTH orientations, so without this it is
        # returned TWICE — two rows, one edge, and `count` double-counts it.
        # Excluded on the reverse branch only, so a self-edge is reported once,
        # as outgoing (it is both; there is no third value that would be true).
        #
        # ⛔ THE GUARD IS `id(m) <> id(n)`, NOT the coalesced identity. The
        # coalesce form (`coalesce(m.id, m.eventId, m.url) <> coalesce(n.id,
        # n.eventId, n.url)`) answers NULL for a neighbour that carries NO
        # identity property, and a NULL WHERE drops the row — so every INBOUND
        # edge from an identity-less node silently vanished from the answer,
        # which is the "read as isolated" defect this read exists to avoid.
        # `id()` is total (every node has one), so the self-loop test is exact
        # and no neighbour is filtered out for lacking a name.
        "WHERE id(m) <> id(n) "
        "AND NOT type(r) IN ['HAS_KIND', 'HAS_GENRE', 'BROADER', 'RELATED', 'EXACT_MATCH'] "
        "AND NOT m:Concept AND NOT m:ConceptScheme "
        f"{_vis_clause}"
        "RETURN coalesce(m.id, m.eventId, m.url) AS oid, labels(m) AS labels, "
        "       m.url AS url, m.name AS name, m.content AS content, "
        "       m.id AS nid, m.eventId AS eid, "
        "       type(r) AS mechanism, coalesce(r.label, '') AS declared, "
        "       r.idx AS idx, 'in' AS direction, id(r) AS rid"
    )
    query = (
        f"CALL {{ {inner} }} RETURN oid, labels, url, name, content, nid, eid, "
        "      mechanism, declared, idx, direction, rid "
        "ORDER BY direction, mechanism, oid, idx, rid SKIP $skip LIMIT $limit"
    )
    # `limit + 1`: the INTERNAL probe, never a caller-visible cap — the caller's
    # bound still governs what is delivered (`rows[:limit]` below), so the
    # route's `le=1000` stays the ceiling and no cap VALUE changes here.
    q_params: dict[str, Any] = {"eid": entity_id, "skip": offset, "limit": limit + 1}
    if _vis is not None:
        q_params["_ep_vis_ids"] = sorted(_vis)
    rows = proj.g.ro_query(query, params=q_params).result_set
    if _vis is not None and rows:
        rows = [r for r in rows if _is_id_visible(r[0], _vis)]
        cand_oids = list(dict.fromkeys(str(r[0]) for r in rows if r[0]))
        if cand_oids:
            try:
                op_rows = proj.g.ro_query(
                    "MATCH (n:Point) WHERE n.id IN $ids "
                    "AND (n.is_operator = true OR n.op_type IS NOT NULL) "
                    "RETURN n.id",
                    params={"ids": cand_oids},
                ).result_set
                op_ids = [str(r[0]) for r in (op_rows or ()) if r and r[0]]
                if op_ids:
                    ops_hidden, _ = _operator_visible_endpoints(proj.g, op_ids, _vis)
                    if ops_hidden:
                        rows = [r for r in rows if str(r[0]) not in ops_hidden]
            except Exception:
                rows = []
    candidates = len(rows)
    rows = rows[:limit]

    from .pack_registry import declared_relation_packs

    declared = declared_relation_packs()
    relations: list[dict] = []
    for row in rows:
        mechanism = row[7]
        declared_spelling = row[8]
        predicate = declared_spelling or mechanism
        relations.append({
            "direction": row[10],
            "predicate": predicate,
            "mechanism": mechanism,
            "other": _endpoint_preview(row),
            "idx": row[9],
            # `None` (not `[]`) when the registry could not be read: see the
            # three-valued rule in this function's docstring.
            "declaredBy": (None if declared is None
                           else list(declared.get(predicate, ()))),
        })
    from .ep_visibility import strip_raw_source_fields as _strip_raw
    return _strip_raw({
        "entity": _root_preview(entity_id, root_label, root, root_labels),
        "relations": relations,
        "count": len(relations),
        "declarationsReadable": declared is not None,
    }), candidates
