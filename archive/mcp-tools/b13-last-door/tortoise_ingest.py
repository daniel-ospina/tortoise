# Archived mcp-tool `tortoise_ingest` — REMOVED from the product surface (#11609).
#
# batch:   b13-last-door
# reason:  the structured bundle's last caller now posts to POST /v1/graphs/{graph_id}/ingest (the destination #14919 names); the approved SDK spelling write_knowledge_batch still serves it, and this door was outside the approved 27 (#11609 2026-11-12 ruling removes, not forwards)
# source:  tortoise/tool_registry.py @ c50f38d3cf60b7af3be8b388ceec93826679f62a
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_ingest'
ARCHIVED_BATCH = 'b13-last-door'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = 'c50f38d3cf60b7af3be8b388ceec93826679f62a'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_ingest",
        id="surface.ingest",
        description="Heterogeneous bulk write (epic #888 W4) — one call writes points + "
                    "entities + sources + connections coherently (nodes first, then "
                    "connections). Connections carrying 'operator' (IMPL/NAND) create "
                    "operator Points per the reification rule (v3.5 §8); connections "
                    "carrying 'relation' stay plain structural edges. Local refs address "
                    "bundle items. Endpoint typing (#7925): connections on BOTH routes "
                    "— operator-routed (reify:true / mitigation / part-whole) and "
                    "direct-edge (plain IMPL/NAND) — accept the four epistemic endpoints "
                    "Point/Subject/Object/Event (by node id; Sources, operator-shaped "
                    "Points or entity items, and eventId-only Events stay violations). "
                    "granularity='bulk' (default) returns aggregated counts; "
                    "granularity='granular' returns per-item results. promotion_policy='gated' "
                    "(default) keeps points draft and never promotes connections (operator "
                    "path: promote_source=False via #780); under gated ANY effective "
                    "status other than 'draft' on a point item is REJECTED (INGEST_CONTRACT "
                    "row 9 — case variants, nested props={...}, and terminal statuses "
                    "included) — use promotion_policy='auto' or promote after ingest via "
                    "update_point(status='live'). promotion_policy='auto' preserves the #131 "
                    "promote-on-wire lifecycle (null-status sources only — an explicit draft "
                    "is never retro-promoted, #1088; terminal sources are never resurrected; "
                    "deduped connections never retro-promote). NOT declared "
                    "idempotent: points dedup by content hash + kind, sources by url "
                    "and operators by input set, but the entities leg is append-only "
                    "for document/event — a repeat can write a second Source.",
        risk="write",
        # ⛔ NOT idempotent — and this is a corrected declaration, not a tier
        # default (#10849 review). `ingest` looked convergent on three separate
        # readings and each was falsified: its `entities` leg is append-only for
        # document/event, a bundle may arrive as a JSON string parsed AFTER the
        # MCP seam, and a bundle's points splat `props` FLAT beside `kind`, so a
        # caller can pass `is_operator` outside `props` and defeat the fold. The
        # bundle's key space is open-ended, so no finite predicate can prove it
        # — a repeat is not safe to advertise.
        idempotent=False,
        http_policy=True,
        sdk_method="_ingest",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_ingest(bundle: Any = None, granularity: str = "bulk",
                    promotion_policy: str = "gated") -> dict:
    """Heterogeneous bulk write (epic #888 W4) — one call writes points +
    entities + sources + connections coherently. Nodes are written first, then
    the connections between them; connections carrying 'operator' (IMPL/NAND)
    create operator Points (reification rule v3.5 §8), connections carrying
    'relation' stay plain structural edges. Local refs address bundle items.
    Endpoint typing (#7925): connections on BOTH routes — operator-routed
    (reify:true / mitigation / part-whole) and direct-edge (plain IMPL/NAND)
    — accept the four epistemic endpoints Point/Subject/Object/Event (by node
    id; Sources, operator-shaped Points or entity items, and eventId-only
    Events stay violations).

    granularity='bulk' (default): aggregated {created, ids, nudges}.
    granularity='granular': per-item results for agent step-by-step control.
    promotion_policy='gated' (DEFAULT, Q2): points stay draft, connections
    never promote (operator path: promote_source=False via #780). ANY
    effective status other than 'draft' on a point item is REJECTED under
    gated (INGEST_CONTRACT row 9 — no bypass of the gated contract; case
    variants, nested props={...}, and terminal statuses included; use
    promotion_policy='auto' or promote after ingest via the SDK's
    update_point(status='live')).
    promotion_policy='auto': #131 parity — a no-status connection-source
    point goes live on first edge creation (null-status sources only; an
    explicit or prior draft is never retro-promoted, #1088; retracted/
    deprecated are never resurrected); the operator node is written 'live'
    (#5089 — it previously carried no status property, which excluded it from
    the strict grounding selector while a rebuild produced 'live'). Deduped
    connections never retro-promote (promotion fires on FIRST edge creation
    only).
    ⛔ NOT declared idempotent: points dedup by content hash + kind, sources by
    url and operators by input set — but the entities leg is APPEND-ONLY for
    document/event, so a repeat can write a second Source.
    """
    bundle = _parse(bundle)
    if bundle is None:
        bundle = {}
    if not isinstance(bundle, dict):
        return _SafeError({"error": "bundle must be a dict with points/entities/sources/"
                                     "connections sections", "code": ERR_INVALID})
    if granularity not in INGEST_GRANULARITIES:
        return _SafeError({"error": f"granularity must be 'bulk' or 'granular', got "
                                     f"{granularity!r}", "code": ERR_INVALID})
    if promotion_policy not in INGEST_PROMOTION_POLICIES:
        return _SafeError({"error": f"promotion_policy must be 'gated' or 'auto', got "
                                     f"{promotion_policy!r}", "code": ERR_INVALID})
    # Row-9 guard — the same reader and per-door depth as the SDK's
    # `_check_gated_status` (#7925): under gated, points must stay draft — ANY
    # effective status other than the exact canonical "draft" (top-level or
    # nested `props={...}`) is a violation.
    if promotion_policy == "gated":
        bad = _first_non_draft_status(bundle.get("points"))
        if bad is not None:
            i, st = bad
            return _SafeError({"error": f"points[{i}] status:{st!r} is not allowed "
                                         f"under promotion_policy 'gated' — under "
                                         f"gated points stay draft; pass "
                                         f"promotion_policy='auto' for explicit live, "
                                         f"or keep draft and promote via "
                                         f"update_point(status='live')",
                               "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._ingest, "points",
                          abuse_weight=lambda r, a, k: int(((r or {}).get("created") or {}).get("points") or 0)),
                 bundle, granularity=granularity, promotion_policy=promotion_policy)
