# Archived mcp-tool `tortoise_manage_sources` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_manage_sources'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_manage_sources",
        id="surface.manage_sources",
        description=(
            "Configure the memory sources this team uses (the ones Tortoise "
            "reads FROM). action: list|enable|disable; source: github_issues|"
            "github_documents|agent_sessions. list returns EVERY source with "
            "its current state and its default, in one call. enable/disable "
            "act only within the caller's own permission for this team — a key "
            "without graphs:write is REFUSED, never self-granted — and no "
            "action accepts, returns or echoes a credential: authorising "
            "GitHub stays a host/user-side step — the OAuth handshake is "
            "deliberately not an agent-callable operation (it runs from the "
            "dashboard, `POST /v1/onboarding/github/connect`). source is required "
            "for enable/disable and ignored by list. The two GitHub sources "
            "share ONE connection but have SEPARATE enable intent (#1924), so "
            "disable switches off only the named source and leaves the "
            "connection and the sibling source intact; that flag is intent-only "
            "today and the payload says so. "
            "agent_sessions is ON by default (an optional off-switch, #1927): "
            "disable stops recording; enable there reports already-on rather "
            "than changing a recorded default."
        ),
        risk="admin",
        http_policy=True,
        # Custom handler in mcp_server.py, following `tortoise_overview`'s
        # consolidation precedent (one entry point, dispatching). NO `rest_spec`
        # — per the ruling the tool sits ON TOP OF the existing endpoints
        # (POST /v1/index/github, /v1/index/docs, /v1/onboarding/session-recording)
        # and adds no live route of its own.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def _excluded_writer_writes_the_default_graph(
        name: str, arguments: dict[str, Any] | None) -> bool:
    """Whether an EXCLUDED tool still writes the workspace DEFAULT graph (#10084).

    `GRAPH_ARGUMENT_EXCLUDED` answers "does this tool take the routing
    argument?" — NOT "does it touch a graph". The seam used to read the second
    answer out of the first, and that is false for
    `GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET`: `tortoise_onboarding_github_index`
    and `tortoise_manage_sources` each write graph data into the org's DEFAULT
    graph, and each REJECTS a graph-bound key
    (`_reject_graph_bound_mcp_org_surface`), so `workspace-default` is the only
    arm they can be on. Leaving them undisclosed left the #10084 defect in place
    on every tool except the one the issue measured (review P2).

    (#4282 Phase 3.2 removed `tortoise_onboarding_demo_create` and
    `tortoise_onboarding_seed` from that frozenset along with the tools
    themselves, and #11609 batch 1 archived `tortoise_pack_install` — the third
    member then — so both are no longer members here.)

    `tortoise_manage_sources` is CONDITIONAL on its own ARGUMENTS, because only
    one branch writes graph data; see
    `_manage_sources_call_indexes_into_the_default_graph`.
    """
    if name not in _mcp_auth.GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET:
        return False
    if name == "tortoise_manage_sources":
        return _manage_sources_call_indexes_into_the_default_graph(arguments)
    return True

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_manage_sources(action: str,
                            source: str | None = None) -> dict:
    """One consolidated operation over the team's memory sources (#3540).

    Ruling B: the assistant may configure the system itself, assuming it has
    permission. `action`: list | enable | disable. `source`: github_issues |
    github_documents | agent_sessions (required for enable/disable).

    - list      → every source with its state and its default, one call.
    - enable    → start the source (GitHub: start that source's index job).
    - disable   → switch that ONE source off. GitHub: records the per-source
                  enable intent (`issues_enabled` / `docs_enabled`, #1924) and
                  leaves the shared CONNECTION and the sibling source intact;
                  the payload reports `enforcement: "intent-only"` because
                  nothing server-side honours the flag yet. Agent sessions:
                  the #1927 off-switch.

    This REPLACES `tortoise_onboarding_github_index` and
    `tortoise_onboarding_session_recording`, which are retired (#3883): they
    still resolve and name this call. Retirement hides and redirects the NAME —
    it does not rewrite the call, so those two names still serve their LEGACY
    bodies for this release. With the GitHub flag being intent-only (nothing
    server-side reads it yet) that residual cannot be closed from here; the
    honest statement is that a `disable` records intent and does not cancel an
    index run, whether it arrives through this tool or an old name.
    `tortoise_onboarding_github_connect` was deliberately never folded in — it was
    the OAuth handshake, and credentials must never pass through the model. That
    tool has since left the MCP surface (#4282 Phase 3.2), so the handshake's only
    door is `POST /v1/onboarding/github/connect`.
    """
    # C5 #2114 parity: this writes ORG-level state, so a graph-bound key is
    # rejected rather than allowed to reconfigure the org from inside a graph.
    _reject_graph_bound_mcp_org_surface("manage sources")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})

    act = (action or "").strip().lower()
    if act == "list":
        return _sources_view()
    if act not in ("enable", "disable"):
        # A refusal is an ATTEMPT too (attributability): it is logged, not just
        # returned, so a caller probing for a write path leaves a record.
        _log_source_change(org_id, source or "?", str(action), "refused_action")
        return _SafeError({
                       "error": f"action must be one of list|enable|disable; got {action!r}"
                   })
    if source not in _SOURCE_ROSTER:
        _log_source_change(org_id, str(source), act, "refused_source")
        return _SafeError({
                       "error": (
                           f"source must be one of {sorted(_SOURCE_ROSTER)}; got {source!r}"
                       )
                   })
    return _set_source_state(source, act == "enable")
