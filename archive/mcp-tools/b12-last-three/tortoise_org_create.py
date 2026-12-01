# Archived mcp-tool `tortoise_org_create` — REMOVED from the product surface (#11609).
#
# batch:   b12-last-three
# reason:  account tenancy is not on the MCP (settled 2026-09-22); provisioning is the console/internal path and create_memory_graph is the approved SDK row 29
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
ARCHIVED_SYMBOL = 'tortoise_org_create'
ARCHIVED_BATCH = 'b12-last-three'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '30674016dfb79314b2289bfdd7ffb596820e94e0'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_org_create",
        id="surface.org_create",
        description="Create isolated team graph via FalkorDB select_graph. "
                    "EXCLUDED from tenant HTTP — provisioning belongs to "
                    "/internal/provision behind FASTAPI_INTERNAL_KEY.",
        risk="admin",
        http_policy=False,
        sdk_method="_org_create",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_org_create(name: str) -> dict:
    """Create isolated org graph via FalkorDB select_graph.
    Generates a per-org API key. Returns {name, graph_name, api_key, id}.
    destructiveHint=true — creates persistent resources.
    idempotentHint=false — duplicate org names raise an error.

    #236: EXCLUDED from tenant HTTP — provisioning belongs to
    /internal/provision behind FASTAPI_INTERNAL_KEY (privilege boundary).
    Stdio-only.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    return _safe(_get_org_sdk()._org_create, name)
