# Archived mcp-tool `tortoise_audit` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_audit'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_audit",
        id="surface.audit",
        description="Audit graph wiring quality — 11 checks: missing sourceKind "
                    "(point-level legacy + Source-level canonical), missing sourceDate, "
                    "superseded points without a CORRECTS edge, live IMPL/NAND edges "
                    "into superseded points, live IMPL/NAND edges into superseded "
                    "Objects (that lane moves no edges, so a survivor there is LOST "
                    "BELIEF — #11826), a superseded Object whose supersededBy name "
                    "resolves to no node, naive-IMPL contradiction heuristic, "
                    "low-confidence operators without a relevance modifier, legacy 'mitigates' "
                    "edges, and inverted validity windows. Returns structured JSON: "
                    "per-check counts (uncapped) + "
                    "capped samples + summary + exit_code (0 clean, 1 issues). "
                    "point_kinds: optional pointKind list to scope the audit.",
        risk="read",
        http_policy=True,
        sdk_method="_audit__svc",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_audit(point_kinds: list[str] | None = None) -> dict:
    """Audit graph wiring quality — 11 checks (epic #348).

    Returns structured JSON: per-check counts (uncapped) + capped samples +
    summary + exit_code (0 clean, 1 issues). Same surface as the
    `tortoise audit` CLI — both wrap the shared SDK audit() method.
    """
    return _safe(_get_org_sdk()._audit__svc, point_kinds=point_kinds)
