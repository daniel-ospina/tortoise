# Archived mcp-tool `tortoise_update_knowledge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_update_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_update_knowledge",
        id="surface.update_knowledge",
        description="Change what a stored thing says — ONE revise verb for a Point, an "
                    "entity or an epistemic link — or retract it. Dispatches on WHICH "
                    "FIELDS are set: props → a property update (point-lifecycle for a "
                    "Point, plain properties for an entity); annotation={bias,precision,"
                    "consistency,directness} → annotate the link; invalid_at=/valid_until="
                    " (+ corrected_by_id=) → retract, or invalidate against a successor. "
                    "Retraction is a TEMPORAL FIELD here, not a separate verb. One arm per "
                    "call: a keyword the chosen arm cannot record is refused, never dropped.",
        risk="destructive",
        http_policy=True,
        # #4282 Phase 2: this container BINDS NO SINGLE SDK METHOD — it dispatches
        # per arm to the handler it absorbed (`props` -> `tortoise_update` ->
        # `sdk.update_knowledge`, the `_update_entity_any` relay; `annotation` ->
        # `sdk.annotate_operator`; the temporal arms ->
        # `sdk.retract_point` / `sdk.invalidate_point`), which is the SAME shape its
        # two sibling containers ship with (`tortoise_adjust_relationship`,
        # `tortoise_refresh_confidence`) and the shape `tortoise_graph_overview`
        # already declares for a per-section dispatcher. Declaring the SDK verb
        # `update_knowledge` here was a claim the code does not consume: two
        # independent gates red on it —
        #   #4337 `binding_resolution_violations`: "declares sdk_method
        #        'update_knowledge' that its handler never reaches (reaches:
        #        ['annotate_operator','invalidate_point','retract_point','update'])"
        #   #3904 `_classify`: DECLARED_BINDING_NOT_CONSUMED, reads=['update']
        # `tests/tool_surface_capabilities.py::NON_SDK_WRITER_TOOLS` carries the
        # declaration that this is a handler-served WRITE (the #4035 idiom).
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_update_knowledge(id: str, props: Any = None,
                              annotation: Any = None,
                              valid_until: str | None = None,
                              invalid_at: str | None = None,
                              corrected_by_id: str | None = None,
                              dry_run: bool = False) -> dict:
    """Change what a stored thing says — or retract it (#4282 row 22).

    Dispatches on WHICH FIELDS are set, exactly as `TortoiseSDK.update_knowledge`
    does at the SDK layer:

      props=                      → property update. Was `tortoise_update` (which
                                    already dispatches Point-lifecycle vs plain
                                    entity), so `tortoise_update_point` and
                                    `tortoise_update_entity` are the same arm.
      annotation={bias, precision, consistency, directness}
                                  → annotate the LINK. Was `tortoise_annotate_operator`.
      invalid_at=/valid_until=    → retract the claim: a tombstone whose window
        (no corrected_by_id)       END is the instant given. Was `tortoise_retract_point`.
      invalid_at=/valid_until=    → invalidate: mark outdated and link to the
        + corrected_by_id=         successor. Was `tortoise_invalidate`.

    ⛔ ONE arm per call. Two arms in one call is REFUSED below rather than
    recorded partly — that is the contract the SDK verb states and the one this
    door honours, because a caller cannot tell a partial write from a full one.
    """
    arms = {
        "props": props is not None,
        "annotation": annotation is not None,
        "temporal": valid_until is not None or invalid_at is not None,
    }
    chosen = [name for name, on in arms.items() if on]
    if len(chosen) > 1:
        return _SafeError({
            "error": ("update_knowledge: ONE arm per call — this call names "
                      f"{', '.join(sorted(chosen))}. They record different "
                      "things (a property bag, the four annotation dimensions, "
                      "a window end + tombstone) and the writers take one each, "
                      "so a combined call would return success having stored "
                      "only part of it. Send them as separate calls."),
            "code": ERR_INVALID})

    if annotation is not None:
        annotation = _parse(annotation)
        if not isinstance(annotation, dict):
            return _SafeError({"error": "update_knowledge: annotation= must be an "
                                        "object of the four epistemic dimensions",
                               "code": ERR_INVALID})
        # ⛔ `dry_run` on THIS arm is REFUSED, never ignored (#12915 review F2).
        # It used to be: the arm neither previewed nor refused, so it WROTE —
        # while `_dry_run_tool_names()` lists this container (it declares a
        # `dry_run` parameter) and `_arguments_say_preview` therefore recorded
        # the call as a preview that "writes nothing". An agent asking for a
        # preview got a real graph write plus a write-ack saying nothing had
        # been written: a false PASS in the disclosure path (#10084), not a UX
        # nit. The property arm refuses with the same shape — only the two
        # temporal arms have a preview to return.
        if dry_run:
            return _SafeError({
                "error": ("update_knowledge: dry_run applies to the retract and "
                          "invalidate arms only — annotating a link has no "
                          "preview, so this call would have WRITTEN the four "
                          "dimensions while reporting a preview. Drop dry_run "
                          "to record the annotation."),
                "code": ERR_INVALID})
        try:
            return tortoise_annotate_operator(id, **annotation)
        except TypeError as exc:
            # `annotate_operator` takes four REQUIRED dimensions, so a partial or
            # typo'd dict raises TypeError out of a public verb whose every other
            # malformed input raises a structured error. Name what is missing.
            return _SafeError({
                "error": ("update_knowledge: annotation= takes exactly bias, "
                          f"precision, consistency, directness — {exc}. A partial "
                          "rating is not a smaller update: leaving them unset is "
                          "the neutral default (factor 1.0), so pass all four."),
                "code": ERR_INVALID})

    if corrected_by_id is not None:
        if not arms["temporal"]:
            return _SafeError({
                "error": ("update_knowledge: corrected_by_id needs a temporal "
                          "field — pass invalid_at= or valid_until= with it "
                          "(that is what makes it an invalidation rather than a "
                          "silent no-op)."),
                "code": ERR_INVALID})
        # Two spellings of ONE field with different values cannot both be the
        # window end: refuse rather than record one and drop the other.
        if (valid_until is not None and invalid_at is not None
                and valid_until != invalid_at):
            return _SafeError({
                "error": (f"update_knowledge: valid_until={valid_until!r} and "
                          f"invalid_at={invalid_at!r} name two different window "
                          "ends. They are two spellings of the same `validTo` — "
                          "pass one (or two equal values)."),
                "code": ERR_INVALID})
        end = invalid_at if invalid_at is not None else valid_until
        if dry_run:
            return _safe(_preview_invalidate, _get_org_sdk(), id, corrected_by_id)
        return _safe(_quota_gated(_get_org_sdk()._invalidate_point, "points",
                                  truth_carried=True),
                     id, corrected_by_id, valid_to=end)

    if arms["temporal"]:
        if (valid_until is not None and invalid_at is not None
                and valid_until != invalid_at):
            return _SafeError({
                "error": (f"update_knowledge: valid_until={valid_until!r} and "
                          f"invalid_at={invalid_at!r} name two different window "
                          "ends. They are two spellings of the same `validTo` — "
                          "pass one (or two equal values)."),
                "code": ERR_INVALID})
        end = invalid_at if invalid_at is not None else valid_until
        if dry_run:
            return _safe(_preview_retract_point, _get_org_sdk(), id)
        return _safe(_quota_gated(_get_org_sdk()._retract_point, "points",
                                  truth_carried=True),
                     id, valid_to=end)

    if dry_run:
        return _SafeError({"error": "update_knowledge: dry_run applies to the "
                                    "retract and invalidate arms only — a property "
                                    "update has no preview.",
                           "code": ERR_INVALID})
    # The property arm: `tortoise_update` IS the Point/entity dispatcher, so this
    # does not choose a type and cannot choose it wrongly. It routes through
    # `sdk.update_knowledge` (#12915 review F1), the same relay the absorbed
    # `tortoise_update_point` / `tortoise_update_entity` handlers call — so the
    # Point arm journals its `restatus` and names a refused transition here too.
    return tortoise_update(id, props=props)
