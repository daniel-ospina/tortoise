# Archived mcp-tool `tortoise_choices` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_choices'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_choices",
        id="surface.choices",
        description=(
            "Record and edit a SET of things that are alternatives, "
            "collaborators, or members of one arena. A set has a SOURCE (the "
            "thing they are alternatives FOR) and a WORD that says what the "
            "relationship is; the word alone decides how much belief the set "
            "carries, so there is no charge parameter.\n\n"
            "operation (default \"add\"): add | retire | merge. add records "
            "members (re-adding one changes nothing); retire ends memberships "
            "and DELETES the couplings and mitigation history that set recorded "
            "for them — the reply counts both; merge retires `retire` and adds "
            "`members` in one call — use it when two things became one.\n\n"
            "word — THREE, one per kind of belief: "
            "mutuallyExclusive (they cannot both hold, pick one: a company's "
            "RIVALS, or a decision's ALTERNATIVES — the source decides which "
            "reading), hasPart (the source is made of these), hasMember (these "
            "are members of the source: a market's participants, or those who "
            "collaborate with it). Synonyms are accepted and normalised, and the "
            "reply echoes the word it stored: competesWith and options mean "
            "mutuallyExclusive; participants and partner mean hasMember. "
            "`chosen` is NOT a word — what a decision settled is its "
            "`selectedIn` edges (see tortoise_link_entities). The same pair may "
            "be rivals in one set and collaborators in another: that is "
            "co-opetition, not a contradiction.\n\n"
            "members accepts ids or names. source may be omitted to mean \"us\" "
            "(the seeded organisation) — except for options/chosen, whose source "
            "is the decision. `set` addresses one set by id (the id "
            "graph_overview(section=\"choices\") prints) and is only accepted "
            "on retire.\n\n"
            "USE THIS, NOT tortoise_link_entities, for membership: a bare "
            "`hasMember` edge carries no set record and is refused. USE THIS, "
            "NOT tortoise_write_question, when a decision's options must be "
            "mutually EXCLUSIVE: write_question records IMPL support edges, this "
            "records the pick-one belief. To record what a decision SETTLED, use "
            "`link_entities('selectedIn', <option>, <decision>)` \u2014 one edge per "
            "chosen option, which also concludes it.\n\n"
            "To READ a landscape — our competitors, which sets a member shares "
            "with us, a decision's options and what it settled — call "
            "graph_overview(section=\"choices\")."
        ),
        # ⛔ `destructive`, not `write`: `operation="retire"` DELETES the operator Points
        # this set recorded (`_retire` -> `_delete_operators` -> `sdk._delete_point`) and
        # reports the distinct mitigations they carried as lost — the #4122 axis is the
        # caller's PERCEIVED risk, and "ends these memberships and deletes their couplings"
        # is the `destructiveHint: true` class the add-only `write` tier exists to exclude.
        # It shipped `write` in #15540; `test_the_write_set_is_additive_only` is the pin that
        # caught it. `add` (and `merge`'s add half) stay additive, but a tool carries ONE
        # tier, so its strongest arm decides it.
        risk="destructive",
        http_policy=True,
        # Served by the SDK's PRIVATE `_choice_set_write` seam on purpose: the
        # surface freeze counts TOOLS and PUBLIC methods, and the owner approved
        # the tool (27 -> 28), not a 40th public method.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_choices(operation: str = "add",
                     word: str | None = None,
                     source: str | None = None,
                     members: list[str] | None = None,
                     retire: list[str] | None = None,
                     set: str | None = None) -> Any:
    """Record and edit a SET of things that are alternatives or collaborators.

    #15195. One door, selected by `operation` (#4282's shape): a set has a SOURCE
    and a WORD, and the word alone decides how much belief the set carries.

    ⛔ `operation` DEFAULTS to `add` — the additive arm — so an omitted operation
    cannot retire anything.

    The reply is a receipt (§6.3) or a refusal (§7.6); a refusal is a VALUE,
    not an exception, because the fifteen states each carry a third part saying
    what to do next.
    """
    try:
        # ⛔ The seam's parameter is `set` (the door's own spelling), NOT `set_id`:
        # `read_choices` takes `set_id`, so the two differ on purpose and a
        # copy-paste between them is a TypeError the caller sees as `{"error": ...}`
        # instead of a receipt. Measured: it answered exactly that on the first
        # served call.
        return _get_org_sdk()._choice_set_write(
            operation=operation, word=word, source=source,
            members=members, retire=retire, set=set)
    except Exception as exc:
        # A SCHEMA usage error is not one of the fifteen states (§7.1 pins those as
        # emitting no refusal text), so it is surfaced verbatim rather than dressed
        # as a receipt a caller could mistake for guidance.
        return _SafeError({"error": str(exc)})
