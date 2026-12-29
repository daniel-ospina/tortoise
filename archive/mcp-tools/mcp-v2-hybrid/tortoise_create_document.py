# Archived mcp-tool `tortoise_create_document` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_document'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_document",
        id="surface.create_document",
        description="Create a document — a :Source (research, planDoc, "
                    "meetingNotes, etc.). NOT keyed by url: every call mints a fresh "
                    "id, so a repeat writes a second Source and a second "
                    "DocumentCreated.",
        risk="write",
        # ⛔ NOT idempotent, and it must not say it is (#10849 review). The
        # description says ":Source keyed by url", but the DOOR does not key by
        # url: `sdk.create_document` mints a FRESH id per call
        # (`did = self.ulid()`), and `_upsert_document` MERGEs the :Source on
        # that id — so a retry writes a second Document Source and a second
        # `DocumentCreated` (the SDK's own note on `_create_entity`, #2296).
        # `write` tier already defaults to `idempotentHint: false`.
        http_policy=True,
        sdk_method="_create_document",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_document(title: str, documentKind: str, props: Any = None) -> dict:
    """Create a document — a :Source keyed by url (research, planDoc,
    meetingNotes, etc.)."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_document, "points",
                              truth_carried=True), title, documentKind, **(props or {}))
