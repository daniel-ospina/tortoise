# Archived mcp-tool `tortoise_health` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_health'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_health",
        id="surface.health",
        description="Health check + basic metrics: graph_size, last_ingest, error_count, uptime.",
        risk="read",
        http_policy=True,
        sdk_method="health",  # monitoring.metrics — not a direct SDK method
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_health() -> dict:
    """Health check + basic metrics: graph_size, last_ingest, error_count, uptime.
    Alias → graph_overview(section='health') (epic #888 W3).

    #2202 (health-truthful): probes the SDK THIS server actually serves —
    the request-scoped org SDK over HTTP and the base SDK over stdio — so the
    report reflects the caller's own graph, never monitoring's module-global
    handle.
    #3143 correction: this tool and hosted /health do NOT probe the same
    graph, so they can disagree about reachability. This tool probes the
    CALLER'S ORG graph (``_get_org_sdk()``); hosted /health probes the
    DEFAULT graph (``_make_sdk(namespace=None)`` through
    ``hosted_api._probe_db()``). They share a FalkorDB SERVER, not a graph,
    and the probe is not a bare reachability check: ``_probe_once`` runs
    ``sdk._get_proj()`` (connect + version probe + ``_ensure_indexes()``),
    whose cost scales with the PROBED graph. So an org graph can time out
    while the default graph answers ok — #3143 is that case. Their budgets
    differ by design too: this tool gives the reachability query a fresh
    ``PROBE_TIMEOUT``, /health spends one shared budget across both phases
    (its cached-verdict staleness window is #3062).
    The pre-#2202 code probed monitoring's module-global handle, which ONLY
    the stdio entrypoint (main()) registers: on the HTTP daemon/hosted
    surfaces it stayed None and every call reported degraded/no_sdk_registered
    while /health (fresh SDK probe) said ok — the first call every onboarding
    script makes lied. graph_size likewise counts the SERVED graph, never an
    empty unregistered handle.

    #3143 (health-truthful): the probe's 1.5s budget was written to bound the
    sub-millisecond ``RETURN 1`` reachability query, but it also bounded the
    projection cold-start (``_get_proj()``: connect + ``_ensure_indexes()`` —
    ~28 round trips, and an index build over the whole graph when one is
    missing). That cost scales with graph size, so a large, fully-reachable
    org (9,019 entities) timed out during setup and reported
    ``degraded``/``graph_size 0`` while ``tortoise_status`` worked. The tool
    now passes the cold-start allowance it always pays for — it builds a
    request-scoped SDK per call — while the platform liveness gate keeps the
    tight fast-degrade bound. The allowance is resolved at CALL time
    (``monitoring.probe_setup_timeout()``) so ``TORTOISE_PROBE_SETUP_TIMEOUT``
    set in the repo-root ``.env`` — loaded after this module imports
    ``tortoise.monitoring`` — is honoured instead of frozen at import.

    #3253 (health-truthful): the ``graph_size`` taxonomy count is bounded by
    ``monitoring.GRAPH_SIZE_TIMEOUT`` on its own worker, so this tool's total
    is ``probe_setup_timeout() + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT`` at
    worst — never as long as a half-broken server stalls. When the count
    cannot be measured, the report carries the per-call ``graph_size_error``
    marker (``None`` when ``graph_size`` was really measured, so a 0 is a
    genuinely empty graph; a string otherwise), instead of the previous
    distinguishable ok/0.

    #11892 option (3): the report carries a ``quota`` block — the ENFORCED
    boundary (``state``: open/closed/unknown/not_applicable, plus
    ``points_used``/``points_limit``/``points_remaining``) — so a caller can
    learn that the write path is closed BEFORE it drafts the finding it cannot
    record. Its own bounded phase (``quota.QUOTA_STATE_TIMEOUT``, 3.0s on a
    dedicated daemon worker), so this tool's worst case becomes
    ``probe_setup_timeout() + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT +
    QUOTA_STATE_TIMEOUT`` — still a bounded tail, never "as long as the server
    stalls". #13526: a genuinely closed quota (``state == "closed"``) flips a
    bare ``status: "ok"`` to ``"degraded"`` so a lane cannot read health as
    green while its mandated write is refused; the record-first graph_storage
    arm stays ``open`` because truth-carried writes are served and only the
    derived cache fold is degraded. The block never raises.

    #10749 (health-honest): that 26.0 s tail is a budget this tool was never ALLOWED
    to spend. ``_await_under_mcp_wait_bound`` serves EVERY tool under
    ``mcp_auth._TRANSPORT_WAIT_BOUND_S`` (10.0 s) — no allowlist, no exemption — so the
    handler was arithmetically guaranteed to be refused on a reachable store once its
    probe ran slower than ~6.2 s. Measured 2026-11-13 on the deployed process: **2 of 27**
    attempts answered, the one timed success spending 6.96 s of a 10.77 s round trip in the
    DB probe. The allowance is therefore CLAMPED to
    ``remaining − (PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT + margin)``
    (``_health_setup_allowance``) under the deadline the seam itself bound into
    ``_WAIT_BOUND_DEADLINE`` — NOT re-derived from the arrival stamp, which does not exist on
    stdio or the self-hosted apps even though the bound still applies there. The clamp only
    REDUCES, so #3143's allowance stands wherever it fits; where it does not, the probe is
    unobserved and ``status="unknown"`` (#3683) carries the truth, and ``setup_timeout_clamped``
    (a boolean — the duration beside it can be a falsy 0.0) names the clamp so an unknown is
    never read as a broken store. The clamp is a SAFETY NET, not the shape: where it bites, this
    tool can no longer report a truthful deep state for a cold-but-reachable store at all — and at
    or below the reserve it cannot for ANY store, because the allowance there is a hard 0.0 s (see
    ``_health_setup_allowance``). Restoring the deep report is #12481, whose candidate shapes include
    a background refresher that may need no MCP-surface change."""
    # #236: route through _safe() so every tool is gated (defense-in-depth;
    # reachable only post-auth over HTTP).
    # #3143: pass the cold-start allowance (call-time resolved) so a reachable
    # graph whose cold-start exceeds /health's shared budget is reported ok
    # with its real graph_size instead of degraded/0.
    # #11892: the SDK is acquired ONCE and shared with the quota block, so the
    # block's count is measured on the SAME handle this report uses — "count on
    # the SAME org SDK the tool writes to" is the gate's own rule
    # (quota.enforce_org_limit); a second handle could open another graph.
    # #10749: the allowance is CLAMPED under the transport deadline the tool is served under.
    # Unclamped, this handler's tail (26.0 s) is 2.6x the 10.0 s bound, so a reachable store was
    # refused with the transport's "wait budget exceeded" text. The clamp only reduces, and the
    # report says when it did, so `status="unknown"` is never mistaken for a broken store.
    def _report() -> dict:
        sdk = _get_org_sdk()
        remaining = _mcp_remaining_wait_bound()
        allowance = (monitoring.probe_setup_timeout() if remaining is None
                     else _health_setup_allowance(remaining))
        # #10749 (fresh review, cycle 5, round 2; CORRECTED by a later fresh review, P2): the
        # allowance bounds only the FIRST phase. The two phases after it are bounded in DIFFERENT
        # ways, and that difference is deliberate — it is stated in full in
        # `_health_setup_allowance`'s docstring:
        #   * the COUNT is planned HERE, at handler start, off the probe's CEILING. Its budget is
        #     ``remaining − (allowance + PROBE_TIMEOUT) − margin``, i.e. it subtracts the phase
        #     BEFORE it. On a fresh 10.0 s bound that is ``10 − 5.0 − 0.5 = 4.5``, which SATURATES
        #     at ``GRAPH_SIZE_TIMEOUT`` — so it is the full constant unless the probe's reserve ate
        #     the deadline. ⛔ An earlier wording said "each is handed what is actually LEFT" and
        #     "rather than its full constant"; both are FALSE of this phase, because a reserve can
        #     only PLAN — it cannot know what the probe went on to spend.
        #   * the QUOTA block is the LAST phase, so its budget IS measured at its own start, and that
        #     is what makes the TOTAL ``remaining − margin`` however slowly the earlier ones ran.
        # Measured before this: a dispatch with 2.0 s left spent 3.00 s in the quota phase alone and
        # was refused inside the window where the runbook claimed a clamped probe never breaches the
        # bound.
        probe_ceiling = allowance + _monitoring_timeout(
            "PROBE_TIMEOUT", _PROBE_TIMEOUT_FALLBACK_S)
        graph_budget = None
        if remaining is not None:
            graph_budget = max(0.0, min(
                _monitoring_timeout("GRAPH_SIZE_TIMEOUT", _GRAPH_SIZE_TIMEOUT_FALLBACK_S),
                remaining - probe_ceiling - _HEALTH_TAIL_MARGIN_S))
        metrics_kwargs: dict = {"sdk": sdk, "setup_timeout": allowance}
        if graph_budget is not None:
            # Only under a live deadline: an ABSENT kwarg is what every other caller and every test
            # stub already sees, and `metrics`' own default is the full constant.
            metrics_kwargs["graph_size_timeout"] = graph_budget
        report = monitoring.metrics(**metrics_kwargs)
        if isinstance(report, dict):
            if allowance < monitoring.probe_setup_timeout():
                # #10749 review: TWO views of one decision, because either alone is misread.
                # The BOOLEAN is the discriminator — the duration can legitimately be `0.0`
                # (a spent deadline), which is falsy, so `if report.get("setup_timeout_clamped_s")`
                # would read the most severe clamp as "not clamped" (the repo's `graph_size_error
                # is None` / `db.ok is None` convention: a marker must never be falsy when it
                # fires).
                report["setup_timeout_clamped"] = True
                # ⛔ THE VALUE IS THE ALLOWANCE IN EFFECT, not the reduction. A caller reading
                # `3.49` could take it either as "3.49 s granted" or "3.49 s clamped away"; it is
                # the former (`0.0` on a spent deadline means NOTHING was granted). The reduction
                # is `monitoring.probe_setup_timeout() - this`.
                report["setup_timeout_clamped_s"] = allowance
                # #10749 cycle-5 review (P2): the COUNT must count the FACT its justification
                # names — this call came back UNOBSERVED, so the caller got `status="unknown"` —
                # NOT "a clamp was applied". The clamp is applied on essentially EVERY
                # seam-served call (while the seam enforces the bound `remaining <= 10.0 s`, and
                # an unclamped 20.0 s allowance needs `remaining > 26.5 s`), so counting the
                # APPLICATION made this key an MCP-health-call counter: a healthy store
                # answering `ok` in 50 ms incremented it, and a real degradation still moved
                # nothing — the blindness the counter exists to remove, reintroduced one layer
                # down. `observed is False` is #3683's own bit for "never reached the
                # reachability query", which is precisely the answer the clamp costs.
                # #10749 cycle-6 review (P2): unobserved ALONE is not "the clamp cost the answer".
                # `observed=False` is ALSO returned when the single-slot worker REFUSED the
                # submission (a saturated `_WorkerBacklogFull` backlog,
                # monitoring._probe_once's backlog arm) — there the store may be perfectly fast and
                # the SAME call would be `unknown` under the unclamped 20.0 s allowance too, so the
                # counter would rise while the clamp cost nothing and an operator reading the
                # runbook would narrow the allowance instead of adding probe capacity.
                #
                # So the gate requires the SPELLING the clamp actually produces, not just the
                # observation bit: the setup-timeout message covers BOTH arms a smaller allowance
                # genuinely worsens — the cold-start that overran it, and the submission that was
                # queued and never ran for its whole budget — and excludes the backlog refusal,
                # which carries the worker's own message.
                db = report.get("db")
                if isinstance(db, dict) and db.get("observed", True) is False:
                    err = str(db.get("error") or "")
                    if err.startswith(monitoring._PROBE_SETUP_TIMEOUT_MSG):
                        monitoring.record_health_setup_clamp()
            report["quota"] = _org_quota_block(sdk, timeout=_health_quota_budget())
            quota_block = report.get("quota")
            # #13526 (health honesty): a bare "ok" must not describe a write
            # path the quota gate has genuinely closed. `tortoise_health` is
            # the surface the graph mandate tells a lane to read first; when
            # its quota block says closed, the top-level status is degraded.
            # "unknown" is left as unknown (unmeasured reachability/quota),
            # and an already-degraded report stays degraded.
            if (report.get("status") == "ok"
                    and isinstance(quota_block, dict)
                    and quota_block.get("state") == "closed"):
                report["status"] = "degraded"
        return report

    return _safe(_report)
