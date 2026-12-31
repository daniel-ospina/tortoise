# Archived mcp-tool `tortoise_validate_domain` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_validate_domain'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_validate_domain",
        id="surface.validate_domain",
        description="Validate a domain's ontology integrity (issue #405) — advisory, read-only. "
                    "Runs the domain's graph-surface rules (orphan useCase, dangling refs, "
                    "draft hygiene) and returns enriched, actionable violations "
                    "({rule, kind, ref, message, fix}) + drift warnings. Never modifies "
                    "the graph; violations are warnings, not blocks.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'validate_domain\'); the handler answers through it
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_validate_domain(domain: str) -> dict:
    """Validate a domain's ontology integrity — advisory, read-only (#405).

    Runs the domain's graph-surface validators (orphan useCase, dangling
    refs, draft hygiene) against the live graph and returns enriched,
    actionable violations ({rule, kind, ref, message, fix}) plus drift
    warnings for manifest chains with no registered validator. Never
    modifies the graph; violations are warnings, not blocks."""
    return _safe(_get_org_sdk().graph_overview, "validate_domain", domain=domain)
