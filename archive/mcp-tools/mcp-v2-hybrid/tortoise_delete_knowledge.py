# Archived mcp-tool `tortoise_delete_knowledge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_delete_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        # #11609 lane P7: the approved target row 18, BY THIS NAME. The #9660 ruling
        # (owner 2026-10-25) executes that row by KEEPING **one** delete entry and
        # widening it — it never says the entry must be spelled `delete`, and `delete`
        # is not on the approved 27. So the kept entry takes the target's own name and
        # `tortoise_delete` retires FORWARD into it below: one entry, widened, with the
        # preview-then-confirm protocol intact (its handler body is the same).
        name="tortoise_delete_knowledge",
        id="surface.delete_knowledge",
        # #9660 (owner ruling 2026-10-25): ONE delete for every kind, behind a
        # preview-then-confirm protocol — not a family of per-kind delete tools,
        # because every agent that connects re-reads the tool list every session,
        # so each extra tool is a cost every customer pays forever.
        description="Delete one item by id — a Point, a relation (operators are "
                    "Points), a Source, an Object, a Subject, or an Event. "
                    "DESTRUCTIVE and PERMANENT: cannot be undone. The FIRST call "
                    "changes nothing: it previews which node resolves and every "
                    "edge that would go with it, and returns a confirmation token. "
                    "Call again with confirmation=<token> to delete. When the item "
                    "is wrong rather than unwanted, supersede it or retract it "
                    "instead.",
        risk="destructive",
        http_policy=True,
        # ⛔ `_delete`, NOT the public `delete_knowledge` (#4337). The binding must be
        # what THIS handler reaches: the preview-then-confirm body resolves
        # `sdk._delete` and runs the token protocol on top, so `delete_knowledge` is
        # the SDK's public name for the same writer but is not the call the door
        # makes. Declaring the public name put a binding in the manifest that the
        # handler never reaches — the false-declaration drift #3838 calls out.
        sdk_method="_delete",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_delete_knowledge(id: str, dry_run: bool = False,
                              confirmation: str | None = None) -> dict:
    """Delete one item by id — a Point, a relation (operators are Points), a Source,
    an Object, a Subject, or an Event. DESTRUCTIVE and PERMANENT: cannot be undone.

    ⛔ THIS IS THE APPROVED TARGET ROW 18 (`delete_knowledge`), executed by the
    #9660 ruling's shape: ONE delete entry for every kind, behind
    preview-then-confirm, rather than a family of per-kind doors. #11609 lane P7
    moved the entry onto the target's own spelling; `tortoise_delete` retires
    forward into it and its handler forwards here, so the two names answer
    identically.

    Preview, then confirm (#9660, owner ruling 2026-10-25). The FIRST call —
    ``dry_run=True``, or simply no ``confirmation`` — CHANGES NOTHING: it reports
    which node resolves and every edge that would go with it, and returns a
    short-lived ``confirmation`` token bound to this id. Call again with
    ``confirmation=<token>`` to delete. An invalid, foreign, or expired token
    RAISES and destroys nothing — it never falls through to a delete.

    Why a token and not a ``confirm=True`` flag: an assistant can set a flag in
    the same breath as the call, which leaves nothing between a misread
    instruction and a destroyed claim. When the item is wrong rather than
    unwanted, supersede it or retract it instead.
    """
    sdk = _get_org_sdk()
    # Read the declared binding HERE, on every path (#3904): the confirmation
    # protocol means the default path returns before the write, so a read that
    # lived only in the delete branch would leave `sdk_method="delete"` declared
    # but never consumed on the call an agent actually makes first.
    delete = sdk._delete
    if confirmation is None or dry_run:
        preview = _safe(_preview_delete, sdk, id)
        if isinstance(preview, _SafeError):
            return preview
        target = preview.get("target") or {}
        kind = target.get("label") or ""
        try:
            edges = int(preview.get("edges_removed") or 0)
        except (TypeError, ValueError):
            edges = -1
        token = _deletion.issue(id, kind=kind)
        receipt = _deletion.receipt(target=id, kind=kind, edges=edges, token=token)
        # The existing preview already resolves nodes/edges for a person to read;
        # keep it rather than describing the blast radius a second time.
        # Same `dry_run: True` marker the other five preview tools return, so a
        # caller treats every preview the same way (tests/test_dry_run_preview.py
        # pins it for all six).
        receipt["dry_run"] = True
        receipt["found"] = preview.get("found", False)
        receipt["target"] = target or {"id": id, "label": None}
        receipt["nodes_removed"] = preview.get("nodes_removed", 0)
        receipt["edges_removed"] = preview.get("edges_removed", 0)
        receipt["nodes"] = preview.get("nodes", [])
        receipt["edges"] = preview.get("edges", [])
        return receipt
    _deletion.verify(confirmation, target=id)
    # ⛔ #15195: a delete is not BELIEF-NEUTRAL, and the caller must be told. A
    # member or a source carries choice-set memberships, and removing one deletes
    # the couplings (pair operators) that set recorded for it, plus any mitigation
    # history hanging off them — both irreversible. The SDK cannot see this: its
    # `delete_knowledge` returns a bool by contract, so the cascade publishes its
    # receipt on the instance and this door attaches it. Additive: the two keys
    # that were always here are unchanged, and `choice_sets` appears only when a
    # cascade actually removed something.
    result = _safe(delete, id)
    if isinstance(result, _SafeError):
        return result
    reply: dict = {"deleted": bool(result), "id": id}
    _cascade = getattr(sdk, "last_choice_set_receipt", None)
    if _cascade:
        reply["choice_sets"] = _cascade
    return reply

# ── verbatim from tortoise/mcp_server.py ──

def _preview_delete(sdk, id: str) -> dict:
    """Preview `tortoise_delete_knowledge` — resolve the label first, exactly as the
    writer does (`TortoiseSDK._delete`, the method the live door binds), then preview
    the branch it would take.

    ⛔ THE PREVIEW'S `tool` NAMES THE LIVE DOOR (#11609 P7 review, P2). It used to
    hard-code `tortoise_delete` — the spelling this batch RETIRED forward into
    `tortoise_delete_knowledge` — i.e. the value a caller would naturally re-call,
    while the old name is absent from `tools/list` and so cannot be re-called by a
    tool-grant client. Both spellings still reach this preview (the retired shim
    forwards to the live handler), so naming the advertisement is honest for either
    caller.

    ⚠️ SCOPE, MEASURED — the finding's premise was WIDER than the defect (see
    `TestThePreviewReceiptIsNotWiderThanTheDefect`). The review said the CALLER's
    receipt carried the retired name; it did not. `tortoise_delete_knowledge` REBUILDS
    the reply through `_deletion.receipt(...)`, which carries no `tool` key at all and
    copies only `target`/`found`/`nodes_removed`/`edges_removed`/`nodes`/`edges` from
    this dict — so the literal was a DEAD assignment, one future consumer away from the
    reported bug, never the live one. Recorded because a fix whose stated blast radius
    is larger than the real one teaches the next reader a false fact about the
    destructive path's receipt.

    #4649: the resolution is the SAME OR-set as the writer's — `by_url=True`
    included. Without it a url-keyed `:Source` (no `id`, minted by
    `_link_source`) previewed as `found=False, nodes_removed=0` while
    `tortoise_delete(url)` DELETED the node and all its edges, so the
    destructive tool's only blast-radius surface under-reported (the leaf
    preview `_preview_delete_entity` was already OR-set-aware; this dispatcher
    is what routes to it).
    """
    resolved = sdk._get_proj()._resolve_entity(
        id, by_id=True, by_eventId=True, by_url=True)
    if not resolved:
        return _preview_result(
            "tortoise_delete_knowledge", "delete",
            found=False,
            target={"id": id, "label": None},
            nodes_removed=0,
            edges_removed=0,
            nodes=[],
            edges=[],
        )
    label = resolved[0]["label"]
    out = (_preview_delete_point(sdk, id) if label == "Point"
           else _preview_delete_entity(sdk, id))
    out["tool"] = "tortoise_delete_knowledge"
    out["target"] = {"id": id, "label": label}
    return out
