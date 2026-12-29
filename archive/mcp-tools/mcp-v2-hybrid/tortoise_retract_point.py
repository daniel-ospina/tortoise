# Archived mcp-tool `tortoise_retract_point` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_retract_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_retract_point",
        id="surface.retract_point",
        description="Tombstone-retract a Point — status='retracted' (point stays "
                    "in graph, excluded from default surfaces). Terminal; cannot "
                    "retract operators or already-terminal points. "
                    "dry_run=True previews the status transition and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_retract_point",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_retract_point(id: str, dry_run: bool = False) -> dict:
    """Tombstone-retract a Point — status='retracted' (point stays in graph).

    Terminal state transition; default query/list surfaces exclude retracted
    points (opt-in via include_retracted). Raises ValueError if the point is
    missing, is an operator, or is already terminal (the shared terminal
    vocabulary: status in live.TERMINAL_EXCLUDED_STATUSES OR the legacy
    outdated=true flag).

    dry_run=True previews the one-node status transition (and runs the same
    guard, so a rejected input is rejected here too) and changes nothing;
    dry_run=False (default) retracts.
    """
    if dry_run:
        return _safe(_preview_retract_point, _get_org_sdk(), id)
    return _safe(_quota_gated(_get_org_sdk()._retract_point, "points",
                              truth_carried=True), id)

# ── verbatim from tortoise/mcp_server.py ──

def _preview_retract_point(sdk, id: str) -> dict:
    """Preview `tortoise_retract_point` — a ONE-node status flip.

    The shared lifecycle guard runs first, so a missing / operator / already
    terminal point raises exactly as the write would (no rosy preview over an
    input the write would reject).
    """
    guard = sdk._assert_lifecycle_guard(id, method="retraction")
    # The writer's CAS carries `WHERE <non-terminal>` and a duplicated id can
    # mix a live and a terminal node — count only the rows it would stamp.
    from tortoise.live import _terminal_excluded
    n_affected = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) WHERE " + _terminal_excluded("n.status") +
        " RETURN count(n)",
        params={"id": id},
    ).result_set[0][0]
    return _preview_result(
        "tortoise_retract_point", "retract",
        found=True,
        target={"id": id},
        nodes_affected=n_affected,
        nodes_removed=0,
        edges_removed=0,
        edges_added=0,
        status={"id": id, "from": guard.get("status") or "live",
                "to": "retracted", "outdated": guard.get("outdated")},
    )
