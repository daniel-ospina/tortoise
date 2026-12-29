# Archived mcp-tool `tortoise_check_connection` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_check_connection'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_check_connection",
        id="surface.check_connection",
        description="What does this credential reach? (#4282 row 40 — programmatic, "
                    "returns a result, NOT a wizard). Omit key_id: connectivity, the "
                    "resolved graph + namespace, and this caller's own account. Pass "
                    "key_id: one credential's declared reach (graph, scopes, delegation "
                    "depth, revocation, expiry). Read-only. A key belonging to another "
                    "account and a key that does not exist give the SAME answer, so this "
                    "cannot be used to probe another tenant's key ids.",
        risk="read",
        http_policy=True,
        sdk_method="check_connection",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_check_connection(key_id: str | None = None) -> dict:
    """What does this credential reach? — row 40. Read-only, and NOT a wizard.

    Omit `key_id` for this connection: connectivity, the resolved graph +
    namespace, and this caller's own account (one read, from the same
    `get_organisation_account` the plan gates use). Pass `key_id` to inspect a
    single credential's declared reach (graph, scopes, delegation depth,
    revocation, expiry).

    ⛔ The isolation promise is the KEY half, enforced by the answer shape: a key
    belonging to another account and a key that does not exist return the SAME
    `key_error`, so this call cannot be used as an existence oracle across
    tenants. Replaced the dropped `run_onboarding` (#3540).
    """
    return _safe(_get_org_sdk().check_connection, key_id)
