# Archived mcp-tool `tortoise_issue_insight` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_issue_insight'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_issue_insight",
        id="surface.issue_insight",
        description="Return a compact 'there's more in the graph' insight for a would-be "
                    "issue — call BEFORE filing. Surfaces cross-session decisions / EP-tagged "
                    "claims matching the title (semantic stage) plus prior indexed issues for "
                    "the repo (repo= given). Fail-closed: empty graph -> no_prior_knowledge; "
                    "populated graph + unindexed repo -> repo_not_indexed.",
        risk="read",
        http_policy=True,
        sdk_method="_issue_insight",
        rest_spec=RestSpec(method="GET", path="/v1/issue-insight"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_issue_insight(title: str, body: str | None = None,
                           repo: str | None = None, limit: int = 2) -> dict:
    """Return a compact 'there's more in the graph' insight for a would-be issue.

    Call BEFORE filing an issue: surfaces cross-session decisions / EP-tagged
    claims matching the title (semantic stage) plus prior imported issues for
    the repo (repo stage, when repo= given — read from the indexer's issue
    Objects, identified by the shared import ID, AND the retained pre-#1714
    GitHub observation Points, #16155/#16172/#16178).
    Fail-closed: a graph with no Points and no Objects ->
    no_prior_knowledge; populated graph + repo with zero imported issues ->
    repo_not_indexed. Returns {has_prior, data_points, insight, more_in_graph}.
    """
    try:
        return _safe(_get_org_sdk()._issue_insight, title, body=body,
                     repo=repo, limit=limit)
    except _QueryOmitted:
        # #16154: consume the private omission only inside the already-refused
        # dispatch; the caller already has its final refusal.
        return {}
