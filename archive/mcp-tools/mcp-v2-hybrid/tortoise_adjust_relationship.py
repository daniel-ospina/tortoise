# Archived mcp-tool `tortoise_adjust_relationship` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_adjust_relationship'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_adjust_relationship",
        id="surface.adjust_relationship",
        description="Adjust an existing epistemic link. Dispatches on the ADJUSTMENT: "
                    "reason=/magnitude=/charge=/credibility= → add a RELEVANCE "
                    "MODIFIER on how much the link bears on the matter (decrease "
                    "x0.80/0.625/0.50/0.10, increase x1.25/1.60/2.00, neutral 1.0; "
                    "`strength` = deprecated dampening alias: 0-1, lowers only; "
                    "boosts need `charge`); bias/precision/consistency/directness → "
                    "annotate its four dimensions; action=mitigate|annotate keeps "
                    "the legacy spelling. Annotating a link is `update_knowledge` — "
                    "this verb is for RELEVANCE. ⛔ Idempotent only for a CURRENT "
                    "relevance modifier; once withdrawn "
                    "(retracted/superseded/outdated/archived) re-assertion mints a "
                    "NEW Point and returns its id, so a refused retry does NOT "
                    "converge by repeating.",
        risk="destructive",
        http_policy=True,
        # #4282 Phase 2, SPLIT (disclosed): the container ships now, its SDK `def` does
        # NOT. `annotate_operator` and `mitigate_operator` cannot be retired yet — the
        # beta row that authorises them names TWO destinations ("`adjust_relationship`
        # for strength, `update_knowledge` for annotation"), so
        # `tests/test_sdk_retirement.py` cannot derive a single approved replacement for
        # either, and retiring a live name with a hint the owner never approved is the
        # one thing that gate exists to refuse. So this row is a CUSTOM HANDLER, the
        # shape `tortoise_graph_overview` uses: it dispatches to the member handlers and
        # declares no SDK binding it cannot honour.
        sdk_method="",  # custom handler in mcp_server.py (dispatches per adjustment)
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_adjust_relationship(id: str,
                                 reason: str | None = None,
                                 strength: float | None = None,
                                 magnitude: Literal[
                                     "slight", "moderate", "strong", "decisive"
                                 ] | None = None,
                                 charge: Literal["decrease", "increase"] | None = None,
                                 credibility: str | int | float | None = None,
                                 bias: float | None = None,
                                 precision: float | None = None,
                                 consistency: float | None = None,
                                 directness: float | None = None,
                                 action: str | None = None) -> dict:
    """Adjust an existing epistemic link (#4282 row 25).

    Dispatches on the ADJUSTMENT:

      reason=/magnitude=/charge=/credibility=
                                      → attach a RELEVANCE MODIFIER on the link
                                        (signed modifier, neutral exactly 1.0).
                                        Was `tortoise_mitigate_operator`.
      strength=  (DEPRECATED)
                                      → the same modulation, declared as ONE
                                        non-negative dampening amount in [0, 1].
                                        Accepted for compatibility with callers
                                        written before #14936 removed it; move
                                        to magnitude + charge.
      bias/precision/consistency/directness
                                      → ANNOTATE the four dimensions. Was
                                        `tortoise_annotate_operator`.

    `action='mitigate'|'annotate'` keeps the spelling `tortoise_operator_action`
    published, and selects the same two arms explicitly — so that door retires
    here as well, with no third code path. An unknown `action` is refused with the
    two values that exist (never defaulted: a wrong arm writes the wrong thing).

    ⛔ `strength` is DEPRECATED HERE, NOT WITHDRAWN. #14936 removed it from this
    door, and a withdrawn keyword on a served tool is a `TypeError` — a crash,
    not a refusal — for every caller written before that ruling. It answers again
    as a COMPATIBILITY ALIAS, and it keeps the DIRECTION it always had: ONE
    non-negative number in [0, 1] mapping DETERMINISTICALLY onto the closed pair.

      charge    always 'decrease'. `strength` is a DAMPENING AMOUNT
                (`w_eff = w x (1 - strength)`, band [0.10, 0.50]), so it can
                only ever have meant "less relevant" — `weights.py`: "A legacy
                number can only have meant 'less relevant' … a boost requires a
                new declaration".
      magnitude `weights.legacy_strength_grade(strength)` — the SAME grade the
                same number migrates to off a STORED pre-#14936 row (one rule,
                one home, so the two cannot drift):
                  ≤ 0.293 → 'slight'      (ladder x0.80)
                  ≤ 0.441 → 'moderate'    (x0.625)
                  else    → 'strong'      (x0.50; `decisive` is unreachable —
                                           the legacy band caps at 0.50)

    ⛔ SO THERE IS NO BOOST PATH HERE. `strength=0.5` used to lower relevance and
    still does (x0.50 — exactly the closed pair's `decrease` x `strong`); reach
    for `charge='increase'` with a `magnitude` (x1.25/1.60/2.00) when a link
    matters MORE. That is a new declaration, and this deprecated spelling will not
    invent one: a NEGATIVE strength is refused rather than read as a boost.

    ⛔ REFUSED rather than guessed: `strength` together with `magnitude`/`charge`
    (the same declaration in two spellings — a silent preference is
    indistinguishable from the other spelling winning), a NEGATIVE value, a value
    outside [0, 1], or a non-finite/non-numeric one. ⚠️ THE BOOL/STR REFUSALS ARE
    THIS FUNCTION'S OWN BOUNDARY, NOT THE WIRE'S: the served schema is a
    `number`, so the transport validates and coerces BEFORE this handler runs —
    a JSON `true` reaches here as `1.0`, a numeric string as the number it
    spells. That can move the BAND (it lands on `decrease` x `strong`), never the
    DIRECTION: no wire input reaches `increase` either. INSIDE [0, 1] the magnitude
    band CLAMPS at its edges, exactly as the stored-row read path grades the same
    number — `strength=0.7` reads as `decrease` x `strong`, which is what a stored
    0.7 was graded as all along. The ladder's own holes are unreachable through
    this alias (it never emits `increase`), so the refusal that would name
    `increase` x `decisive` has nothing to answer here.

    ⚠️ THE DEPRECATION IS THE PART TO NOT MISS, and it is carried in both places
    an agent can read it: this docstring and the SERVED description in
    `tortoise/tool_registry.py`. ⛔ Adding a keyword to a served tool is a SURFACE
    change: `CONTRIBUTING.md` → "The MCP tool surface and public SDK methods
    cannot grow by accident" requires the owner's approval, recorded in
    `docs/product/canonical-mcp-tools.md` and then cut into
    `config/surface-manifest.yml`. This change adds NO tool and NO SDK method
    (29 / 39, unchanged) and restores a WITHDRAWN keyword rather than adding a
    capability, so what moves is the frozen row's DECLARATION cells —
    `served_from` and `served_attributes` re-stamp because the tool gained a
    parameter and its handler body changed. The cut RE-READS the standing
    approval from `docs/product/canonical-mcp-tools.md`; it never writes one, and
    a re-stamped row records that a declaration changed — it is not itself a new
    approval.

    `charge`/`magnitude` remain the supported spelling, with the ladder bracketed
    in `tortoise_mitigate_operator`'s description; the numeric spelling also still
    answers on the retired `tortoise_operator_action` shim and on the SDK method,
    which the ingest connection contract depends on.

    ⚠️ WHERE IT SITS IN THE SIGNATURE, and the two compat limits that follow:
    `strength` is restored in its HISTORICAL POSITION — third, right after
    `reason` — so a pre-#14936 POSITIONAL call that passed only `strength` lands
    on it. Two other shapes are REFUSED, loudly rather than mis-recorded:

      * a pre-#14936 FOURTH positional argument (`strength`, then `credibility`)
        lands on `magnitude`, and the two-spellings guard refuses the call;
      * a POST-#14936 positional call (`id, reason, "strong"`) also lands on
        `strength` now, and is refused because a magnitude is not a number.

    That is the price of the historical slot. Keyword calls — everything the MCP
    wire sends — are unaffected.

    ⛔ Annotating a link IS `update_knowledge` on it (`beta-sdk-surface.md` row 25,
    which states it in both directions) — the container accepts it because the
    approved bridge map absorbs `annotate_operator` here, and mirrors it rather
    than introducing a second annotation writer.
    """
    dims = (bias, precision, consistency, directness)
    # ⛔ `strength` and the closed pair are the SAME declaration in two
    # spellings, so declaring both is REFUSED rather than silently letting one
    # win — the caller cannot tell which the graph recorded (the same rule
    # `tortoise_mitigate_operator` and `tortoise_operator_action` already
    # enforce one door down). This sits ABOVE the arm dispatch so no arm can
    # invent a different precedence.
    if strength is not None and (magnitude is not None or charge is not None):
        return _SafeError({
            "error": (f"adjust_relationship: BOTH spellings arrived — "
                      f"strength={_safe_strength_repr(strength)} and "
                      f"magnitude={_safe_strength_repr(magnitude)}"
                      f"/charge={_safe_strength_repr(charge)}. They are the "
                      "same declaration, so this is refused rather than letting "
                      "one win silently: a declaration the graph did not record "
                      "is indistinguishable, on the wire, from one it did. Pass "
                      "EITHER the closed pair (magnitude=/charge=) OR 'strength' "
                      "alone (the DEPRECATED alias), by KEYWORD. ⚠️ A pre-#14936 "
                      "FOURTH positional argument (id, reason, strength, "
                      "credibility) now binds `magnitude`: the `credibility` you "
                      "meant is read as a magnitude, so pass credibility= by "
                      "keyword."),
            "code": ERR_INVALID})
    legacy_pair: tuple[str, str] | None = None
    if strength is not None:
        try:
            legacy_pair = _strength_alias_to_modulator(strength)
        except _StrengthAliasRefusal as exc:
            return _SafeError({
                "error": f"adjust_relationship: {exc}", "code": ERR_INVALID})
    if action is not None:
        if action not in ("mitigate", "annotate"):
            return _SafeError({
                "error": (f"adjust_relationship: unknown action {action!r} — the "
                          "documented values are 'mitigate' (reason=/magnitude=/"
                          "charge=) and 'annotate' "
                          "(bias/precision/consistency/directness)."),
                "code": ERR_INVALID})
        if action == "annotate" and any(d is None for d in dims):
            return _SafeError({
                "error": ("adjust_relationship(action='annotate') requires all "
                          "four dimensions: bias, precision, consistency, "
                          "directness."),
                "code": ERR_INVALID})
        if action == "mitigate" and not reason:
            return _SafeError({
                "error": "adjust_relationship(action='mitigate') requires 'reason'.",
                "code": ERR_INVALID})
        # ⛔ ONE arm per call — the SAME rule the fields-only spelling below
        # enforces. A keyword the chosen arm cannot record is REFUSED here, not
        # dropped: the `action=` spelling used to hand `credibility` (and
        # `bias..directness` under 'mitigate', `reason`/`magnitude` under
        # 'annotate') to `tortoise_operator_action`, which discarded whatever its
        # single branch did not read and returned success (#12915 review F4).
        if action == "annotate":
            stray = [name for name, value in
                     (("reason", reason), ("strength", strength),
                      ("magnitude", magnitude), ("charge", charge),
                      ("credibility", credibility))
                     if value is not None]
        else:
            stray = [name for name, value in zip(
                ("bias", "precision", "consistency", "directness"), dims,
                strict=True)
                if value is not None]
        if stray:
            return _SafeError({
                "error": (f"adjust_relationship(action={action!r}) cannot record "
                          f"{', '.join(stray)} — that keyword belongs to the "
                          f"{'mitigate' if action == 'annotate' else 'annotate'} "
                          "arm. ONE arm per call: send them as two calls, "
                          "because a silent partial write is indistinguishable "
                          "from a full one."),
                "code": ERR_INVALID})
        if action == "mitigate":
            # Routed through the retired shim, exactly as before (#14936 kept the
            # ROUTE and changed the KEYWORDS): `tortoise_operator_action` owns the
            # one-arm rules for this arm, and sending this spelling straight to
            # `tortoise_mitigate_operator` would leave the two doors disagreeing
            # again — the #12915 F4 defect this routing exists to close.
            # ⛔ An alias-resolved `strength` is forwarded as the PAIR, never
            # as the raw number — the shim's `strength` arm would store the number
            # with its legacy dampener reading rather than the grade this door
            # resolved and documented.
            if legacy_pair is not None:
                charge, magnitude = legacy_pair
            return tortoise_operator_action(
                action, id, reason=reason,
                **({} if magnitude is None else {"magnitude": magnitude}),
                **({} if charge is None else {"charge": charge}),
                credibility=credibility)
        # The annotate arm takes the four dimensions and NOTHING else: every
        # mitigate-side keyword has a default, so forwarding one here would hand
        # the annotate branch a keyword it must refuse (#12915 review).
        return tortoise_operator_action(
            action, id, bias=bias, precision=precision, consistency=consistency,
            directness=directness)

    named_dims = [name for name, value in zip(("bias", "precision", "consistency",
                                               "directness"), dims, strict=True)
                  if value is not None]
    if named_dims and len(named_dims) != 4:
        return _SafeError({
            "error": (f"adjust_relationship: the annotation arm takes all four "
                      f"dimensions — this call named {', '.join(named_dims)}. "
                      "Leaving them unset is the neutral default (factor 1.0), "
                      "so pass all four or none."),
            "code": ERR_INVALID})
    if named_dims:
        # ⛔ The refusal NAMES the keywords this call declared. The old text
        # said only "ONE arm per call", so a caller that supplied `strength` (or
        # `magnitude`) learned the rule but not which of its own arguments broke
        # it — the same defect the `action=` arm's `stray` list already avoids.
        declared = [name for name, value in
                    (("reason", reason), ("strength", strength),
                     ("magnitude", magnitude), ("charge", charge),
                     ("credibility", credibility)) if value is not None]
        if declared:
            return _SafeError({
                "error": ("adjust_relationship: ONE arm per call — the annotation "
                          "arm records the four dimensions and the relevance-modifier "
                          "arm records a reason + magnitude/charge; this call also "
                          f"named {', '.join(declared)}. Send them as two "
                          "calls."),
                "code": ERR_INVALID})
        return tortoise_annotate_operator(id, bias, precision, consistency,
                                         directness)

    if (reason is not None or strength is not None or magnitude is not None
            or charge is not None or credibility is not None):
        if not reason:
            return _SafeError({
                "error": ("adjust_relationship: the relevance-modifier arm requires "
                          "'reason' — magnitude=/charge= (or the deprecated "
                          "strength=) alone says how far to move the edge "
                          "without saying why."),
                "code": ERR_INVALID})
        if legacy_pair is not None:
            charge, magnitude = legacy_pair
        return tortoise_mitigate_operator(
            id, reason,
            **({} if magnitude is None else {"magnitude": magnitude}),
            **({} if charge is None else {"charge": charge}),
            credibility=credibility)

    return _SafeError({
        "error": ("adjust_relationship: nothing to adjust — pass reason=/magnitude=/"
                  "charge= to add a relevance modifier on the edge, or all four of "
                  "bias/precision/consistency/directness to annotate it."),
        "code": ERR_INVALID})
