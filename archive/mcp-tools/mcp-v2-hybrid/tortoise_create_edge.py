# Archived mcp-tool `tortoise_create_edge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_edge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_edge",
        id="surface.create_edge",
        description="Create a typed structural edge between two entities. "
                    "Relation: performs, produces, uses (aliased to access(read), "
                    "stored as access), memberOf, ownedBy, managedBy, about*, related, "
                    "dependsOn, etc. Operator-less per the reification "
                    "rule (v3.5 §8) — lazy promotion via operator_action when a "
                    "relevance modifier is needed. Returns {edge, created, nudges}, plus "
                    "relation_declaration and warnings[] when the packs declare no "
                    "relation FOR THAT PREDICATE between the two kinds (or only "
                    "the reverse one) — the edge still lands (#1934, "
                    "warn-not-block). Read it per PREDICATE, never per pair: a "
                    "predicate the packs do not declare for those kinds is "
                    "reported even when OTHER predicates are declared between "
                    "them.",
        risk="write",
        http_policy=True,
        sdk_method="_create_edge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_edge(source_id: str, target_id: str, predicate: str) -> dict:
    """Create a typed structural edge between two entities (reification rule).

    RETIRED name (#11609 lane P7) — still served through the #3883 shim. Unlike the
    other retired names in this batch it does NOT forward: its body calls
    `TortoiseSDK._create_edge` directly (the parenthetical below already named that
    writer). The EQUIVALENT call through the live verb is
    `tortoise_link_entities(relation=<predicate>, from_id=..., to_id=...)`, which the
    SDK routes to the plain-edge writer (`create_edge` → `_create_edge`) for every
    relation that is neither `wasDerivedFrom`, an epistemic relation needing a
    carrying operator, nor `references` + `entity_label`.

    Relation (predicate): performs, produces, uses (an ALIAS of `access(read)`,
    stored as `access`), memberOf, ownedBy, managedBy, about*, related,
    dependsOn, etc. `access` itself is refused here (see below). Operator-less by default — lazy promotion
    via operator_action(action='mitigate') when mitigation becomes needed.
    Returns {edge, created, nudges} — plus `relation_declaration` and
    `warnings[]` when the installed packs declare no relation FOR THAT PREDICATE
    between the two kinds (or declare it only for the REVERSE orientation): the
    write still lands (`#1934`, warn-not-block) and the judgement is reported,
    never used to refuse. ⛔ Read it per PREDICATE, not per pair: `contains`
    written between two kinds that OTHER predicates connect is still reported,
    and the payload's `declaredBetweenTheseKinds` names what those are.
    (Param order kept from the legacy surface:
    source_id, target_id, predicate → SDK create_edge(relation, from_id, to_id).)

    ⛔ A QUALIFIED PREDICATE IS REFUSED here as on every generic door (#14936
    review P1-C): `access` carries `read`/`write`/`read-write`, and this door has
    no qualifier parameter, so writing it would assert `uses` under another name.
    It is written from the RELATION RECORD (extraction/narrative), where the
    qualifier is validated (`pack_registry.validate_relation_qualifier`).
    """
    from tortoise.pack_registry import bare_edge_refusal
    _bare_refusal = bare_edge_refusal(predicate)
    if _bare_refusal is not None:
        return _SafeError({"error": _bare_refusal, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_edge, "points",
                              truth_carried=True),
                 predicate, source_id, target_id)
