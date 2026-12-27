# Archived mcp-tool `tortoise_dream` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_dream'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_dream",
        id="surface.dream",
        description="Run EP stabilization (dreaming, #85). "
                    "Default: incremental dirty subgraph. Set full=True for whole-graph. "
                    "mode (epic 903): explicit strategy override "
                    "{\"local\", \"stale-first\", \"full\"} — wins over full; "
                    "budget: per-pass operator cap.",
        # #329: whole-graph EP is CPU-heavy — tenant MCP surface excluded
        # (stdio/operator only). REST /v1/dream remains tenant-reachable but is
        # separately budgeted at MAX_DREAM_FULL_PER_HOUR (hosted_api).
        risk="destructive",
        http_policy=False,
        sdk_method="_dream",
        rest_spec=RestSpec(method="POST", path="/v1/dream"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_dream(full: bool = False, dirty_only: bool = True,
                   max_hops: int = 2,
                   require_calibration: bool | None = None,
                   mode: str | None = None,
                   budget: int | None = None) -> dict:
    """Run EP stabilization (dreaming, #85).

    Stabilizes confidence values after batch writes without an explicit
    compute_confidence call. Default: dreams the accumulated dirty subgraph
    (incremental). Set full=True for whole-graph stabilization.

    mode (epic 903-C6, #1244): explicit strategy override ∈ {"local",
    "stale-first", "full"} — wins over full/dirty_only (I1 precedence);
    None → auto-select. budget: per-pass operator cap; an explicit budget a
    full pass cannot satisfy raises BudgetExceededError (→ ERR_QUOTA).

    #1157: the EP write is gated on calibration state — CalibrationError when
    evidence points are uncalibrated. None (default) resolves to the shared
    fail-closed posture TORTOISE_EP_REQUIRE_CALIBRATION (default True,
    post-#344); pass False explicitly to opt out.

    #329: EXCLUDED from tenant HTTP — whole-graph EP is CPU-heavy
    (operator/stdio only; REST /v1/dream is separately budgeted).
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    # Epic 903-C11 (#1249): validate mode BEFORE _safe (the wrapper swallows
    # exceptions into plain error dicts) — unknown mode → ERR_INVALID
    # (E2E-8.3 convention — named valid values in the message).
    if mode is not None and mode not in ("local", "stale-first", "full"):
        return _SafeError({"error": (
                       f"unknown dream mode {mode!r} — expected one of "
                       "'local', 'stale-first', 'full'"), "code": ERR_INVALID})
    return _safe(_get_org_sdk()._dream, dirty_only=dirty_only, full=full,
                 max_hops=max_hops,
                 require_calibration=require_calibration,
                 mode=mode, budget=budget)
