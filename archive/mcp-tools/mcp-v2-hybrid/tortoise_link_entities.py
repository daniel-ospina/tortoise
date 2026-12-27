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

def tortoise_link_entities(relation: str, from_id: str, to_id: Any = None, *,
                           target_ids: Any = None,
                           operator: Any = None,
                           direction: str | None = None,
                           semantics: str | None = None,
                           confidence: float | None = None,
                           weight: float | None = None,
                           label: str | None = None,
                           batch_id: str | None = None,
                           entity_label: str | None = None,
                           source_kind: str | None = None,
                           promote_source: bool = True,
                           idempotency_key: str | None = None) -> dict:
    """Connect two nodes — **the relation decides how** (#11609 lane P7, row 19).

    ONE linking verb absorbing `tortoise_create_edge` and `tortoise_create_operator`
    (both retire FORWARD into it). `relation` alone picks the writer:

    * `wasDerivedFrom` → the derivation writer (the ontology owns the direction);
    * `IMPL`/`NAND` without `operator=True` → a bare direct edge (ONTOLOGY §5.3/v3.5 §8);
    * `supports`/`refutes`/`mutuallySupportive`/`mutuallyExclusive`, or
      `operator=True` → a carrying operator Point (an operator exists **iff**
      there is a mitigation, or the edge is Point↔Point support/contradict);
    * `references` + `entity_label` → the provenance writer, the only arm whose
      edge carries the `sourceVersion` anchor;
    * anything else → a plain typed structural edge.

    ⛔ A keyword the chosen arm cannot record is REFUSED, never dropped (the SDK's
    own rule; a dropped keyword returns success for a write that stored a subset).

    TWO SHAPES OF THE TARGET, and they select DIFFERENT writers on purpose:
    a SCALAR target follows the RELATION (the surface's own contract), while a
    LIST of targets — under either spelling, `target_ids` (the retired operator
    door's own argument) or `to_id`; the registered description advertises the
    list form on `to_id` too — selects the OPERATOR arm at any target count,
    INCLUDING one. It is the SHAPE that selects, never the count: a list of one
    is the same fan-out as a list of N. The list form is the part/whole
    fan-out: ONE operator over N targets, the shape
    `tortoise_create_operator` had and a per-target loop would NOT reproduce.
    Both operator spellings dispatch to the same `_create_operator` writer the
    door used, and `semantics` (the Layer-2 meaning that resolves the direction)
    is accepted on that arm alone. `operator=true` selects the same arm.

    ⛔ THE MEANING NEVER BECOMES THE `op_type`. A relation that is a Layer-2
    MEANING (`supports`, `refutes`, `mutuallySupportive`, `mutuallyExclusive`,
    `hasPart`, `dependsOn`, `addresses`, `causes`, `produces`) is mapped through
    `pack_registry.SEMANTICS_MECHANISMS` to the mechanism that goes in `op_type`,
    and the meaning travels in `semantics` — the SDK's own construction. Passing
    the meaning as `op_type` is refused by `create_operator` on every call (its
    allow-list is `IMPL`/`NAND`/`coherence` + the part/whole types), so this arm
    would advertise relations it could never write.

    `direction` is EP-propagation direction (`bidirectional` default,
    `unidirectional` for a directed attack). `operator` is the ONE explicit
    override, because IMPL/NAND is the only relation with two legitimate
    storages; `None` means "decide from the relation".

    idempotency_key (#13173 Step 2, owner-approved 2026-12-16) — optional
    client key scoped per (org, graph, operation). A replay with the same key
    returns the originally created operator/edge without minting a duplicate,
    including on the operator arm (`operator=True`/list targets) which has no
    content dedup of its own. Omitted/blank keeps the pre-existing behaviour
    unchanged (distinct unkeyed operators are never folded together).
    """
    try:
        _idem_key = _normalize_idempotency_key(idempotency_key)
    except (TypeError, ValueError) as exc:
        return _SafeError({"error": str(exc), "code": ERR_INVALID})
    parsed_to = _parse(target_ids if target_ids is not None else to_id)
    if parsed_to is None:
        return _SafeError({"error": (
            "link_entities requires a target: pass `to_id` (or the operator door's "
            "own `target_ids`)"), "code": ERR_INVALID})
    targets = parsed_to if isinstance(parsed_to, list) else [parsed_to]
    if not targets:
        return _SafeError({"error": "link_entities: target list is empty",
                           "code": ERR_INVALID})
    op_flag = _parse(operator)
    if isinstance(op_flag, str):
        op_flag = {"true": True, "false": False}.get(op_flag.lower(), op_flag)
    if op_flag not in (None, True, False):
        return _SafeError({"error": f"operator must be true/false/omitted, got {operator!r}",
                           "code": ERR_INVALID})
    sdk = _get_org_sdk()

    # ── The OPERATOR arm: one operator over 1..N targets ───────────────────
    # ⛔ THE SHAPE OF THE TARGET SELECTS THIS WRITER — a LIST, whichever argument carried
    # it (`target_ids=` at any count, or a list passed as `to_id`) — plus an explicit
    # `operator=true`. It is NEVER the COUNT. Measured failure this rule prevents
    # (capstone V2, #11609 lane P7): `tortoise_link_entities("NAND", a, [b])` with ONE
    # target fell through to the singular arm, where IMPL/NAND without `operator=True` is
    # the operator-LESS direct edge — so a caller migrating from the operator door got a
    # plain edge, a different write with the same arguments and no error (the #8447 shape).
    # ⛔ THE FIRST FIX CLOSED ONLY HALF OF IT: `len(targets) > 1` left the POSITIONAL list
    # spelling deciding by arity, so `link_entities("NAND", a, [b])` still took the
    # singular arm while `("NAND", a, [b, c])` took the operator arm — the same expression
    # shape writing two different things by count alone, which is exactly what the
    # retired door's positional signature (`create_operator(op_type, source_id,
    # target_ids)`) hands a mechanically-renamed caller. The shape is the discriminator
    # (cardinality is DECLARED in every comparable contract — proto3 `repeated`, AIP-158's
    # repeated field — because a count-based rule makes the write a function of the data).
    # A SCALAR `to_id` still follows the relation, which is `link_entities`'s own contract.
    operator_arm = (
        op_flag is True or target_ids is not None or isinstance(parsed_to, list))
    if operator_arm:
        if op_flag is False:
            return _SafeError({"error": (
                "link_entities: the operator arm (a LIST of targets, or `operator=true`) "
                "always writes a carrying operator — `operator=false` has no meaning "
                "there. Pass a SCALAR `to_id=` with no `operator` for a relation-decided "
                "write."),
                "code": ERR_INVALID})
        stray = [name for name, value in (
            ("confidence", confidence), ("weight", weight),
            ("batch_id", batch_id), ("entity_label", entity_label),
            ("source_kind", source_kind)) if value is not None]
        if stray:
            return _SafeError({"error": (
                f"link_entities: the operator arm writes through create_operator, "
                f"which records no {', '.join(stray)} — refusing rather than "
                "returning success for a write that dropped them"),
                "code": ERR_INVALID})
        from tortoise.quota import MAX_OPERATOR_TARGETS
        if len(targets) > MAX_OPERATOR_TARGETS:
            return _SafeError({"error": (
                f"link_entities: {len(targets)} targets exceed the operator fan-out "
                f"cap ({MAX_OPERATOR_TARGETS})"), "code": ERR_QUOTA})
        # ⛔ THE MEANING NAMES THE EDGE; `SEMANTICS_MECHANISMS` FIXES THE MECHANISM
        # (#11609 P7 review, P1). `_create_operator`'s FIRST positional argument is the
        # MECHANISM (`op_type`) and its allow-list is CLOSED
        # (`IMPL`/`NAND`/`coherence`/`composedOf`/`decomposesInto`/`contains`/`wraps`), so
        # passing the RELATION there refuses every relation this arm advertises:
        # `supports`, `refutes`, `mutuallySupportive`, `mutuallyExclusive` and `hasPart`
        # are MEANINGS (ONTOLOGY §8 Layer 2), not mechanisms, and `_create_operator`
        # answers them with `ValueError` — a write that never worked on the arm whose own
        # docstring advertises them. The SDK's `link_entities` arm already spells this
        # correctly (`_EPISTEMIC_RELATION_MEANINGS` -> `SEMANTICS_MECHANISMS[meaning]` as
        # `op_type`, the meaning as `semantics=`); the door reproduces that construction
        # here, so the two spellings of one write cannot disagree about where the meaning
        # goes. A MECHANISM name (`IMPL`, `NAND`, `coherence`) or a part/whole type is not
        # in the map and passes through unchanged, which is what keeps the retired door's
        # own positional signature working.
        from tortoise.pack_registry import SEMANTICS_MECHANISMS
        _meaning_by_fold = {k.lower(): k for k in SEMANTICS_MECHANISMS}
        door_meaning = (_meaning_by_fold.get(relation.lower())
                        if isinstance(relation, str) else None)
        if door_meaning is None:
            op_type = relation
        else:
            if semantics is not None and semantics != door_meaning:
                return _SafeError({"error": (
                    f"link_entities: relation {relation!r} IS the meaning "
                    f"{door_meaning!r}, so `semantics={semantics!r}` would state a "
                    "second, conflicting one — one keyword, one meaning. Pass the "
                    "MECHANISM (`IMPL`/`NAND`) as `relation` if you need to name the "
                    "meaning separately."),
                    "code": ERR_INVALID})
            op_type, semantics = SEMANTICS_MECHANISMS[door_meaning], door_meaning
        _gated_create_operator = _quota_gated(
            sdk._create_operator, "points",
            abuse_weight=1, truth_carried=True)

        def _write_operator():
            return _safe(
                _gated_create_operator,
                op_type, from_id, targets, label=label,
                direction=direction or "bidirectional",
                promote_source=promote_source, semantics=semantics)
        if not _idem_key:
            return _write_operator()
        return _run_idempotent_write(
            "mcp.tortoise_link_entities.operator", _idem_key, sdk,
            _write_operator)

    # ── The single-target arm: the SDK's own dispatch ──────────────────────
    # ⛔ QUOTA-GATED LIKE THE OPERATOR ARM ABOVE (#11609 P7 review, P1). The door
    # this absorbs, `tortoise_create_edge`, metered its writer
    # (`_quota_gated(_get_org_sdk()._create_edge, "points")`); routing the same
    # write through the SDK's public `link_entities` without the wrapper made the
    # ONE unmetered edge-write path on the surface, and the #329 inventory alone
    # would not have caught it — the scan sees the `.create_operator` call this arm
    # does not make.
    if semantics is not None:
        return _SafeError({"error": (
            "link_entities: `semantics` is the OPERATOR arm's meaning argument (pass a "
            "LIST of targets — `target_ids=` or a list as `to_id` — or `operator=true`). "
            "On the relation-decided arm the "
            "RELATION itself is the meaning (e.g. relation='supports'), so it has no "
            "slot here — name the meaning as the relation instead of dropping it."),
            "code": ERR_INVALID})
    # ⛔ THE WEIGHT IS DERIVED, NOT ASSUMED (#11609 P7 review, P1 — the metering half
    # the wrapper alone does not close). `_quota_gated` without `abuse_weight` checks
    # the cap and counts the write op, but records NO point_create — and this arm DOES
    # create a Point whenever the relation is epistemic (`link_entities("supports", a, b)`
    # -> `create_operator`). An explicit `operator=true` does NOT reach this arm — it
    # takes the OPERATOR arm above, which weighs 1 directly — so "an epistemic relation"
    # is the whole live rule here. Passing a flat 1 would over-count the plain-edge
    # majority; passing none under-counts the operator half. The helper reads the SDK's
    # own dispatch table, so the two spellings cannot drift.
    _gated_scalar = _quota_gated(
        sdk.link_entities, "points",
        abuse_weight=_link_entities_scalar_abuse_weight,
        truth_carried=_link_entities_truth_carried)

    def _write_scalar():
        return _safe(_gated_scalar,
                     relation, from_id, targets[0],
                     operator=op_flag, direction=direction, confidence=confidence,
                     weight=weight, label=label, batch_id=batch_id,
                     entity_label=entity_label, source_kind=source_kind,
                     promote_source=promote_source)
    if not _idem_key:
        return _write_scalar()
    return _run_idempotent_write(
        "mcp.tortoise_link_entities.edge", _idem_key, sdk, _write_scalar)
