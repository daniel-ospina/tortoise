# Archived mcp-tool `tortoise_onboarding_session_recording` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_onboarding_session_recording'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_onboarding_session_recording",
        id="surface.onboarding_session_recording",
        description="Toggle automatic session recording for this team (Q3).",
        risk="admin",
        http_policy=True,
        sdk_method="",
        rest_spec=RestSpec(method="POST", path="/v1/onboarding/session-recording"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_onboarding_session_recording(enabled: bool) -> dict:
    """Toggle automatic session recording for this org (Q3 / dashboard
    Memory sources sessions toggle).

    #1927: session_recording is the OPTIONAL OFF-SWITCH (default ON,
    ToS-covered) — not a consent gate. The write flips the flag the capture
    pipeline checks (409 when off); ``capture_revised`` is written for
    backward-compatibility with the registered state keys (the exactly-once
    re-ask machinery it fed was removed with the gate)."""
    # C5 #2114 (re-review 3): org-level surface — graph-bound keys rejected
    # (REST twin set_session_recording parity).
    _reject_graph_bound_mcp_org_surface("session recording toggle")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    from tortoise.hosted_api import _update_onboarding_state
    state = _update_onboarding_state(org_id, session_recording=enabled,
                                     capture_revised=True)
    return {"onboarding": state}
