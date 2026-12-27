# Archived mcp-tool `tortoise_mitigate_operator` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_mitigate_operator'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_mitigate_operator",
        id="surface.mitigate_operator",
        description="Attach a relevance modifier controlling how much an operator's "
                    "connection BEARS on the matter (relevance, not truth) — neutral "
                    "exactly 1.0. charge='decrease' lowers relevance (slight x0.80, "
                    "moderate x0.625, strong x0.50, decisive x0.10); charge='increase' "
                    "raises it (slight x1.25, moderate x1.60, strong x2.00) — increase "
                    "stops at strong, so increase+decisive is REFUSED. The declared "
                    "effect scales smoothly with the relevance modifier Point's own EP "
                    "confidence across [0, 1]. "
                    "Idempotent for a CURRENT relevance modifier — a second call "
                    "updates it in place; once it has been withdrawn "
                    "(retracted/superseded/outdated/archived) a re-assertion mints a "
                    "NEW relevance modifier Point and returns its id.",
        risk="destructive",
        # ⛔ NOT idempotent — its own description above says a re-assertion after
        # withdrawal MINTS A NEW Point. So convergence is conditional on the
        # mitigation's current STATE, which no argument predicate can see, in
        # exactly the way this PR already ruled for `tortoise_onboarding_seed`.
        # Advertising it as repeatable told a caller "repeating it converges"
        # about a retry that mints a second mitigation (and, on an operator's
        # edge strength, applies it twice) — #10849 review.
        idempotent=False,
        http_policy=True,
        sdk_method="_mitigate_operator",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_mitigate_operator(id: str, reason: str,
                               magnitude: Literal[
                                   "slight", "moderate", "strong", "decisive"
                               ] | None = None,
                               charge: Literal["decrease", "increase"] | None = None,
                               credibility: str | int | float | None = None,
                               strength: float | None = None) -> dict:
    """Attach a relevance modifier Point adjusting an operator's edge strength.

    RELEVANCE MODIFIER SEMANTICS — single source of truth is the
    tortoise/weights.py module docstring (ONTOLOGY v3.47 §3.9: a relevance
    modifier is a signed modifier of the link's RELEVANCE, neutral exactly
    1.0 — not a one-way dampener). Two claims can both be true and still be
    irrelevant to each other, so relevance is its own axis; a relevance
    modifier says how much a connection BEARS on the matter, never whether it
    is true.

    TWO CLOSED CHOICES, NEVER A FREE NUMBER. The magnitude ladder is geometric,
    so up and down are equal and opposite in log space:

      charge='decrease' (lower the link's relevance)
          magnitude='slight'    ×0.80   barely less relevant
          magnitude='moderate'  ×0.625  (DEFAULT)
          magnitude='strong'    ×0.50   half as relevant
          magnitude='decisive'  ×0.10   nearly irrelevant
      charge='increase' (raise the link's relevance)
          magnitude='slight'    ×1.25
          magnitude='moderate'  ×1.60
          magnitude='strong'    ×2.00   as relevant as it gets
          magnitude='decisive'  REJECTED — no such cell (see below)

    ⛔ `increase` stops at `strong`: relevance has a FLOOR (zero bearing) and no
    ceiling above "fully bearing", so the asymmetric top is deliberate. Asking
    for `increase` × `decisive` is REFUSED at this door rather than evaluated,
    because any number it could return would be a down-shift handed to a caller
    who asked for up.

    The declared magnitude is the FULL effect; the ACTUAL effect scales
    smoothly with the relevance modifier Point's own EP confidence across
    `[0, 1]` (`0.0` disproven → exact neutral `1.0`; `0.5` unargued → half
    log-effect; `1.0` proven → full declared effect). A counter-argument
    against the reason therefore pulls the effect toward neutral from
    whichever side it was on — doubt means less reason to adjust relevance.
    The relevance modifier sends no confidence of its own (ONTOLOGY §2): its
    confidence is read only as that scaling factor.

    reason: Why the edge is less (or, on `increase`, more) relevant than it
      appears.
    magnitude: how far to move it — one of slight/moderate/strong/decisive
      (`decisive` is `decrease`-only). Never a numeric magnitude: free 0-100
      elicitation is measurably misread.
    charge: 'decrease' (default, the tool's downward default) or 'increase'.
    credibility: optional starting belief for the relevance modifier reason
      itself (plain-language ladder gold/high/medium/low/unverified, T0-T4, or
      numeric 0-4) — stamped 'set-by-author'. Omit for the universal 50%
      unsourced starting belief (ONTOLOGY v3.47 §5).
    Idempotent for a CURRENT relevance modifier — a second call updates it in
    place. Once it has been withdrawn (retracted/superseded/outdated/archived)
    the call mints a NEW relevance modifier Point and returns its id, because
    a retraction is terminal (#432/#2422) and is never revived by a
    re-assertion.
    """
    # ⛔ THIS DOOR IS RETIRED (#4282 Phase 2) AND STILL SERVED through the #3883
    # shim, so its OLD `strength=` spelling must keep answering — that is the
    # contract `tools/surface_capstone_probe.py` probes and
    # `tests/test_mcp_rename_table.py` pins. The free numeric magnitude is
    # therefore no longer a free DECLARATION on the live container
    # (`tortoise_adjust_relationship`): that door accepts `strength` again, but
    # only as a DEPRECATED DAMPENING alias that resolves to the closed pair
    # (direction preserved, no boost path) and never forwards a number down to
    # here. A bare uninterpreted `strength` is offered by the RETIRED doors alone,
    # on the compatibility surface only, exactly as `tortoise_operator_action`
    # and the `tortoise_delete` shim already are.
    if strength is not None and (charge is not None or magnitude is not None):
        return _SafeError({"error": (
            "mitigate_operator: 'strength' and 'magnitude'/'charge' are the same "
            "declaration in two spellings — pass the closed pair, or strength "
            "alone (legacy).")})
    if strength is not None:
        return _safe(
            _quota_gated(_get_org_sdk()._mitigate_operator, "points",
                         abuse_weight=1, truth_carried=True),
            id, reason, strength, credibility)
    from tortoise.weights import MITIGATION_CHARGE_DEFAULT, MITIGATION_MAGNITUDE_DEFAULT
    return _safe(_quota_gated(_get_org_sdk()._mitigate_operator, "points",
                              abuse_weight=1, truth_carried=True),
                 id, reason,
                 charge=MITIGATION_CHARGE_DEFAULT if charge is None else charge,
                 magnitude=(MITIGATION_MAGNITUDE_DEFAULT if magnitude is None
                            else magnitude),
                 credibility=credibility)
