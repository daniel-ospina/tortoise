# Archived mcp-tool `tortoise_create_object` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_object'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_object",
        id="surface.create_object",
        description=(
            "Create an Object node (product, customer, skill, etc.), unless the "
            "kind is a §5 Subject kind: the KIND decides the LABEL (#9964), so "
            "objectKind='core:organization' writes a :Subject and is reported "
            "as advisories.kind_layer_routed."),
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="_create_object",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_object(name: str, objectKind: str,
                          props: Any = None,
                          goalState: str | None = None) -> dict:
    """Create an Object node (product, customer, skill, etc.).

    ``goalState`` (#13110/#7856) is the goal's ACHIEVEMENT state — the closed
    vocabulary ``sdk.GOAL_STATE_VALUES``, a SEPARATE axis from the lifecycle
    ``status`` (ONTOLOGY §4.3). It is declared here, not just accepted through
    ``props``: the ``props`` bag is an untyped ``Any`` with no description, so
    before this an agent reading ``tools/list`` had no way to learn the field
    EXISTS and reached for ``goalState=`` as a top-level keyword — which failed
    with ``unexpected keyword argument`` even though the value was reachable the
    whole time through ``props`` (measured, #13110). Declaring it puts the field
    in the served schema without adding a tool or a public SDK method: the SDK's
    ``create_object`` already takes it through ``**props``, so this is a
    parameter on an existing door.

    ⚠️ What the schema now publishes is the field's EXISTENCE (a
    ``string|null``), not its members — the closed set reaches a caller through
    the refusal, which names every member, and through
    ``docs/ONTOLOGY.md`` §4.3. No tool on this surface publishes an enum, so
    declaring one here would make this door the exception rather than the rule.

    ``goalState`` is placed AFTER ``props`` on purpose: a third positional
    argument has always bound ``props``, and inserting the new parameter in
    front of it would silently rebind it.

    An unknown word is refused by the SDK's one guard
    (``sdk.validate_goal_state``, reached via ``_sanitize_props``) and the
    refusal names the whole closed set. ``None`` is legal and is NOT forwarded
    when the caller omits it — a re-create must not wipe a stored state (the
    #9572 clobber class).
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # #13110: an explicitly-passed goalState wins over a props copy of the same
    # key (the named parameter is the declared channel); the SDK's guard then
    # validates whichever value won, so an unknown word is refused either way.
    if goalState is not None:
        props = {**(props or {}), "goalState": goalState}
    return _safe(_quota_gated(_get_org_sdk()._create_object, "points",
                              truth_carried=True), name, objectKind, **(props or {}))
