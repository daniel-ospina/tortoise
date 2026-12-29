# Archived mcp-tool `tortoise_diary_write` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_diary_write'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_diary_write",
        id="surface.diary_write",
        description="Write an agent diary entry (AAAK format suggested). "
                    "Creates a Point with pointKind=diary, authoredBy=agent.",
        risk="write",
        http_policy=True,
        sdk_method="_diary_write",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_diary_write(agent_name: str, entry: str,
                         topic: str | None = None,
                         wing: str | None = None) -> dict:
    """Write an agent diary entry (AAAK format suggested).
    Creates a Point with pointKind=diary, authoredBy=agent.
    """
    # ⛔ #13829 — TRUTH-CARRIED, for the SAME reason `tortoise_create_point`'s
    # shim is: this retired door still ANSWERS, and its write relays to
    # `TortoiseSDK._create_point` (`sdk.py::_diary_write` → `self._create_point(
    # "diary", …)`), the one writer whose proof (journal first, then a cache fold
    # that consumes `cache_fold_denial`) the declaration rests on. ONE write per
    # call, so one published verdict and one consumer. Left undeclared, an
    # over-cap tenant's diary write was REFUSED at the door while the SAME write
    # through `tortoise_create_entity(type="diary")` was served — the two
    # spellings of one write disagreeing about the ruling on #13989.
    return _safe(_quota_gated(_get_org_sdk()._diary_write, "points",
                              abuse_weight=1, truth_carried=True),
                 agent_name, entry, topic=topic, wing=wing)
