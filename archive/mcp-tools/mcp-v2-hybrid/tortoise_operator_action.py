# Archived mcp-tool `tortoise_operator_action` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_operator_action'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_operator_action",
        id="surface.operator_action",
        description="Consolidated operator write action — action=mitigate|annotate. "
                    "mitigate: reason + strength (0-1) — creates/updates a CURRENT "
                    "relevance modifier Point; a re-assertion after withdrawal MINTS "
                    "A NEW Point, so NOT idempotent then. annotate: "
                    "bias/precision/consistency/directness (0-1).",
        risk="destructive",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches to sdk.mitigate_operator / sdk.annotate_operator; #3904)
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_operator_action(action: str, id: str, reason: str | None = None,
                             strength: float | None = None,
                             credibility: str | int | float | None = None,
                             bias: float | None = None,
                             precision: float | None = None,
                             consistency: float | None = None,
                             directness: float | None = None,
                             magnitude: str | None = None,
                             charge: str | None = None) -> dict:
    """Consolidated operator write action — action=mitigate|annotate.

    mitigate: reason (required) + magnitude/charge (the closed choices, see
    `tortoise_mitigate_operator`) or the LEGACY `strength` (0-1) + credibility
    (an optional validated label) — creates/updates a CURRENT mitigation Point
    (idempotent only while it is current: a re-assertion after withdrawal mints
    a NEW Point). annotate: bias/precision/consistency/directness (all
    required, 0-1).

    ⛔ `strength` SURVIVES ON THE RETIRED DOORS ON PURPOSE (#14936). This is the
    RETIRED spelling, kept answering through the #3883 shim precisely so an old
    caller keeps working; `tortoise_mitigate_operator` keeps its own `strength`
    arm for the same reason. ⚠️ The door #14936 WITHDREW it from is the LIVE one,
    `tortoise_adjust_relationship` — and it answers there again as a DEPRECATED
    DAMPENING alias that resolves to the closed pair before any write and never
    forwards the number here. Keeping the compatibility arm here is the same
    asymmetry the `tortoise_delete` shim above already has.

    ⛔ `credibility` is CARRIED here, never dropped (#12915 review F4):
    `mitigate_operator` takes it as a validated label, and this handler used to
    accept it and silently discard it — the exact defect the
    `tortoise_adjust_relationship` container header cites as the reason
    `operator_action` was retired.

    ⛔ AND ONE ARM PER CALL, here too (#12915 review, P2). This door is retired
    but still SERVED through the #3883 shim, and the shim calls THIS function —
    not the container — so fixing only the container left the two disagreeing:
    a #3883 caller could still pass `bias=` to the mitigate arm and get success
    with the dimension discarded. A keyword the chosen arm cannot record is now
    refused here as well, naming the arm it belongs to.
    """
    if action == "mitigate":
        if not reason:
            return _SafeError({"error": "operator_action(action='mitigate') requires 'reason'"})
        stray = [name for name, value in zip(
            ("bias", "precision", "consistency", "directness"),
            (bias, precision, consistency, directness), strict=True) if value is not None]
        if stray:
            return _SafeError({"error": (
                f"operator_action(action='mitigate') cannot record "
                f"{', '.join(stray)} — those belong to the 'annotate' arm. "
                "ONE arm per call: a silent partial write is indistinguishable "
                "from a full one.")})
        # `strength` and the closed pair are the SAME declaration in two
        # spellings, so declaring both is refused rather than silently letting
        # one win — the caller cannot tell which the graph recorded (#14936).
        if strength is not None and (magnitude is not None or charge is not None):
            return _SafeError({"error": (
                "operator_action(action='mitigate') cannot record both "
                "'strength' and 'magnitude'/'charge' — they are the same "
                "declaration in two spellings. Pass magnitude/charge (the "
                "closed choices), or strength alone (legacy).")})
        if magnitude is not None or charge is not None:
            return _safe(
                _quota_gated(_get_org_sdk()._mitigate_operator, "points",
                             abuse_weight=1, truth_carried=True),
                id, reason,
                **({} if magnitude is None else {"magnitude": magnitude}),
                **({} if charge is None else {"charge": charge}),
                credibility=credibility)
        if strength is None:
            # ⛔ NEITHER spelling declared, so the DOCUMENTED DEFAULT governs
            # (#14936: `decrease` × `moderate`, ×0.625). It must NOT fall through
            # to the legacy 0.5, which the ladder reads as `strong` (×0.50): that
            # was the old implicit default, and it is a different effect from the
            # one every other door advertises.
            from tortoise.weights import MITIGATION_CHARGE_DEFAULT, MITIGATION_MAGNITUDE_DEFAULT
            return _safe(
                _quota_gated(_get_org_sdk()._mitigate_operator, "points",
                             abuse_weight=1, truth_carried=True),
                id, reason, charge=MITIGATION_CHARGE_DEFAULT,
                magnitude=MITIGATION_MAGNITUDE_DEFAULT, credibility=credibility)
        return _safe(_quota_gated(_get_org_sdk()._mitigate_operator, "points",
                                  abuse_weight=1, truth_carried=True),
                     id, reason, strength, credibility)
    if action == "annotate":
        dims = (bias, precision, consistency, directness)
        if any(d is None for d in dims):
            return _SafeError({"error": "operator_action(action='annotate') requires "
                                         "bias, precision, consistency, directness"})
        stray = [name for name, value in zip(
            ("reason", "strength", "credibility", "magnitude", "charge"),
            (reason, strength, credibility, magnitude, charge), strict=True)
            if value is not None]
        if stray:
            return _SafeError({"error": (
                f"operator_action(action='annotate') cannot record "
                f"{', '.join(stray)} — those belong to the 'mitigate' arm. "
                "ONE arm per call.")})
        return _safe(_quota_gated(_get_org_sdk()._annotate_operator, "points",
                                  truth_carried=True),
                     id, *dims)
    return _SafeError({"error": f"operator_action: unknown action {action!r} — "
                                 f"must be 'mitigate' or 'annotate'"})
