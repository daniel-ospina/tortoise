# Archived mcp-tool `tortoise_onboarding_github_index` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_onboarding_github_index'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_onboarding_github_index",
        id="surface.onboarding_github_index",
        description="Start background GitHub indexing of an org's issues/PRs (Q2).",
        risk="write",
        http_policy=True,
        sdk_method="",
        rest_spec=RestSpec(method="POST", path="/v1/index/github"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_onboarding_github_index(org: str, repo: str | None = None) -> dict:
    """Start background GitHub indexing of an org's issues/PRs (Q2).

    Returns {job_id, status} — poll via the REST endpoint or check
    onboarding state for github_indexed.
    """
    # C5 #2114 (re-review 3): indexes into the DEFAULT graph — graph-bound
    # keys rejected (REST twin index_github parity).
    _reject_graph_bound_mcp_org_surface("github index")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})

    from tortoise.hosted_api import (
        _github_token_enc,
        _mcp_prepare_github_index_scope,
        _run_indexing,
        _start_index_job_scoped,
        _validate_repo_scope,
    )
    try:
        encrypted = _github_token_enc(org_id)
    except Exception:
        # Name the actual plane (registry vs Supabase) so selfhost operators
        # aren't misled (code-review P2, PR #861).
        from tortoise.supabase_control import is_supabase_enabled
        plane = "Supabase control plane" if is_supabase_enabled() else "registry"
        return _SafeError({"error": f"{plane} unavailable"})
    if not encrypted:
        return _SafeError({"error": "GitHub not connected. Authorise it from the dashboard (`POST /v1/onboarding/github/connect`) first."})
    # #1725 + P1-1 (PR #1792): single-flight — an in-flight started job for
    # the org is reused AND the run is spawned ONLY when the job was
    # freshly minted (never two concurrent walks on one job).
    _repos = _validate_repo_scope([repo] if repo else None)
    _scope = _mcp_prepare_github_index_scope(org_id, org, _repos)
    job_id, is_new = _start_index_job_scoped(
        org_id, selection=_scope["selection"],
        target_graphs=_scope["target_graphs"],
        routing_snapshot=_scope["routing_map"],
        explicit_graph_id=_scope["explicit_graph_id"])
    if is_new and not _spawn_index_runner(
            # #1845: `_run_indexing` takes a repo LIST (None = all); the single
            # optional repo is wrapped into a one-item list through the same
            # allowlist validator as the REST re-poll — a bare str would be
            # iterated character-by-character by the list contract.
            _run_indexing, job_id, org_id, org, _repos):
        # Never leave the minted claim behind: it would make the org's next
        # start a silent 30-minute no-op.
        from tortoise.hosted_api import _INDEX_JOB_OWNERS, _INDEX_JOBS
        _INDEX_JOBS.pop(job_id, None)
        _INDEX_JOB_OWNERS.pop(job_id, None)
        return _SafeError({"error": ("The index job could not be started; nothing was "
                                     "left claimed. Retry.")})
    return {"job_id": job_id, "status": "started",
            "state": "started" if is_new else "reused"}
