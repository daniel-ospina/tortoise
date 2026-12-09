"""Capability model for the tool-surface guards (#4113).

The guards in ``tests/test_tool_registry.py`` and
``tests/test_abuse_integration.py`` protect *properties of operations* — does
an operation create/mutate graph nodes, reach the filesystem, or mutate the
control plane — but they used to assert those properties by comparing
hardcoded **tool-name strings**.  A rename or a merge in the #3863/#3994
surface cutover then made the assertions trivially true or trivially false.

This module derives the properties from the code itself (AST analysis), keyed
on the *operation* (the SDK method / the handler's call graph), so a rename or
a merge cannot blind a guard.  Every derivation accepts an injectable
``source``/``tree`` so a falsifiability test can feed a synthetic violation and
prove the predicate can fail — an assertion that survives its own bug is dead.

Nothing here imports production state mutably; it is read-only introspection.

Sibling name-keyed guards in ``tests/test_mcp_http.py`` are the same class but
are filed separately (#4121) and out of scope here.
"""

from __future__ import annotations

import ast
import pathlib
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple

import tortoise.mcp_server as mcp_server
import tortoise.sdk as sdk_module
from tortoise.tool_registry import MAINTENANCE_TIER, WRITE_RISK_TIERS

# ── Declared sets (each with a reason; exactness is asserted by the guards) ──

# Operator-only operations whose exclusion from tenant HTTP is a *policy*
# decision, not a structural capability (#329).  Keyed on the operation, not
# the tool name.
#
# ⛔ `backfill_v25` LEFT this set in #11609 batch 1: its only MCP binding,
# `tortoise_backfill_v25`, is ARCHIVED
# (`archive/mcp-tools/b1-removed-no-destination/tortoise_backfill_v25.py`), so there is no
# `http_policy` left to check and the "has no tool binding" arm would (correctly) red.
# The SDK method itself still exists — the SDK surface is trimmed by its own batch — so a
# future MCP row that re-declares `backfill_v25` must re-add it here.
# ⛔ #12901 (final batch) PRIVATISED `dream` to `_dream`: the public name left the
# surface and the body stayed on the class, so the declared set follows the name the
# code actually holds — an operation string that no longer resolves reds the liveness
# arm (`declared_set_violations`), which is the whole point of keeping this key a KEY.
HTTP_EXCLUDED_SDK_METHODS: dict[str, str] = {
    "_dream": "CPU-heavy whole-graph EP (#329)",
}

# Operations that DO write on an internal self-heal / cache-refresh path but
# are deliberately PERMISSIONED AS READ (a `graphs:read` key may call them).
# The posture is #4122's owner ruling: they are `risk="maintenance"` — a
# confined, idempotent refresh of a DERIVED value (PostgreSQL's `MAINTAIN`),
# which is neither a pure read nor a caller-authored write.  They keep
# `graphs:read` and, because they are not `read`, they must NOT claim
# `readOnlyHint: true` — that hint is what clients auto-approve on.  The arms
# below therefore require `risk == "maintenance"`: the declared set moves with
# the code, so the posture cannot silently re-stale.
READ_THROUGH_WRITE_METHODS: dict[str, str] = {
    # #12901 (final batch): the two refresh methods themselves left the public surface
    # (`_compute_confidence`, `_get_confidence`) — the ROW is about the OPERATION, and the
    # operation is still reached by the same containers below, so the key follows the
    # spelling the code holds rather than the one it used to advertise.
    "_compute_confidence": "persists computed `SET n.confidence` (#1157/#4122)",
    "_get_confidence": "lazy `_dream(dirty_only=True)` writes n.confidence (#1157/#4122)",
    # #11609 Phase 2 — the READ/QUERY containers. Each of these reaches a refresh that
    # is ALREADY declared above or below; the container does not add a new writer, it
    # aggregates reads that one of its arms performs. Named individually because the
    # #4122 arm reads the HANDLER-reached set, and a container's arm is invisible to it.
    # ⛔ `get_source_reliability` is deliberately NOT listed here: its own retired door
    # declares `risk="write"` (it recomputes and caches), so it needs no read-through
    # exemption — it IS a writer, and the ledger already sees it as one. What needs
    # declaring is the READ container whose arm reaches it.
    "list_knowledge": "kind='source_reliability' reaches the declared read-through "
                      "writer `get_source_reliability` (#11609)",
    "search_knowledge": "mode='full_text' delegates to `list_knowledge`, whose "
                        "'source_reliability' arm is the read-through writer above (#11609)",
    "check_confidence": "lazily reaches `get_confidence`, the declared read-through "
                        "writer that `dream(dirty_only=True)` writes through (#11609)",
    # `get_tenant_packs` LEFT this set in #11609 batch 1 with its only MCP door
    # (`tortoise_packs_list`, ARCHIVED); the read-through posture it recorded is
    # unchanged on the REST twin `GET /v1/packs`. A future MCP door must re-add it —
    # until then it is declared in REST_READ_THROUGH_WRITERS below, so no gate loses
    # sight of it.
}

# Read-through writers whose only MCP **door** was archived (#11609 batch 1) while the
# writer itself stayed live on the REST surface. Same authority as the maps above — kept
# in this file so there is no second ledger to fall out of date — narrowed to the routes
# that outlived their MCP door.
REST_READ_THROUGH_WRITERS: dict[str, str] = dict(
    get_tenant_packs=(
        "self-heal `ensure_tenant_packs` MERGEs a missing starter `:PackInstall` "
        "activation (#2728/#8648); reached by `GET /v1/packs`, whose handler says so "
        "(#9583)"
    ),
)

# Graph writers reached through helpers OUTSIDE the sdk.py derivation boundary
# (pack_manifest_store.py, mining.py, hosted_api.py).  Each must be bound to a
# writer-annotated tool that is in WRITE_TOOL_NAMES.
NON_SDK_WRITER_OPERATIONS: dict[str, str] = {
    # EMPTY since #11609 batch 1: `upsert_tenant_manifest` was reached from the MCP by
    # `tortoise_pack_install`, which is now ARCHIVED
    # (`archive/mcp-tools/b1-removed-no-destination/tortoise_pack_install.py`). The
    # helper itself is untouched — `POST /v1/packs/manifests` still calls it, inside
    # `hosted_api`, where the writer annotation is the REST route's business rather than a
    # registry row's. A future MCP door onto it must re-declare it here AND bind it below.
}

# The TOOL that carries each non-SDK writer operation.  #4035 corrected the
# `tortoise_pack_install` declaration to the handler-served idiom
# (`sdk_method=""`; the helper is reached from `mcp_server.py`), so the
# operation is no longer a declared SDK label — the binding is by TOOL NAME.
NON_SDK_WRITER_BINDINGS: dict[str, str] = {
    # EMPTY since #11609 batch 1, with NON_SDK_WRITER_OPERATIONS above.
}

# Reads reached through helpers OUTSIDE the sdk.py derivation boundary.  A
# read-through op that WRITES on a self-heal path (`get_tenant_packs` →
# `ensure_tenant_packs` MERGE (:PackInstall)) is covered by
# READ_THROUGH_WRITE_METHODS; it lands here for the *declared-binding* half,
# because #4035 blanked that method's only declaration
# (`tortoise_packs_list.sdk_method=""` — handler-served, #4035) and a
# declared-set entry with no declaring registry row is otherwise unchecked.
NON_SDK_READ_OPERATIONS: dict[str, str] = {
    # EMPTY since #11609 batch 1: `get_tenant_packs`' only MCP declaration was
    # `tortoise_packs_list` (`sdk_method=""`), and that tool is ARCHIVED
    # (`archive/mcp-tools/b1-removed-no-destination/tortoise_packs_list.py`). The read is
    # still served by `GET /v1/packs` (`hosted_api`), which is outside this file's
    # MCP-surface population. A future MCP door onto it must re-declare it here.
}

# The TOOL that carries each non-SDK read operation, mirroring
# NON_SDK_WRITER_BINDINGS.  A blanked declaration removes the op from the
# `by_method` index, so the read-classification property must also be asserted
# per TOOL NAME or it silently stops being checked (#4035 review).
NON_SDK_READ_BINDINGS: dict[str, str] = {
    # #12951 review (P1): `tortoise_provenance` is handler-served (`sdk_method=""`)
    # and its reach to the read-through writer `check_confidence` lives inside the
    # `_check_confidence_provenance` HELPER, not in the handler body. Between the two,
    # the op-keyed `by_method` arm above had no declaration to key on and the door was
    # observed by NOTHING — so the maintenance tier it now carries was a comment: a
    # later lane could demote it back to `read` (a `readOnlyHint: true` over a call that
    # dreams a dirty root) and no arm would red. Declared by TOOL NAME so the tier arm
    # below actually checks it.
    "check_confidence": "tortoise_provenance",
}

# ── #9576: read-classified RETENTION housekeeping through another module ─────
#
# `tortoise_events_poll` declares `readOnlyHint: true` and needs only
# `graphs:read`, yet its handler path (`poll_events` -> `_maybe_purge_events`)
# runs an interval-gated `DETACH DELETE` of expired-or-over-cap `:GraphEvent` rows
# through
# `event_store.purge_expired` / `purge_overflow`. That mutation lives OUTSIDE the
# `sdk.py` derivation boundary, so `sdk_graph_mutators()` cannot see it: the
# derivative sets are silent, `reached_writes` is EMPTY, and every arm below
# would report a clean surface while a read-key call deletes rows (#9576).
#
# THE RECORDED DECISION (owner-facing answer to #9576) is that this stays `read`,
# and it is a deliberate departure from "a read hint means nothing is deleted":
#
#   OVERRIDES: `readOnlyHint: true` ⇒ the call deletes nothing at all — the poll
#   runs retention housekeeping on SYSTEM-owned `:GraphEvent` rows it owns on a
#   timer. Both alternatives are worse for the caller: `writes=True` would take a
#   poll away from read-only keys entirely (a subscription feed that now needs
#   `graphs:write`), and a non-read tier would drop the hint on a tool agents poll
#   in a loop, i.e. a confirmation prompt per poll. The rows are the store's own
#   bookkeeping, deleted by policy and never replayed by a rebuild
#   (`docs/retention-and-deletion.md`), and the delete is confined, timer-driven
#   and idempotent.
#
# Two declarations make that decision checkable instead of a comment: the
# CARVE-OUT (which tool, and why) and the OUT-OF-BOUNDARY MUTATOR (which
# operation, and where the DELETE lives). The guard arms below are what make them
# load-bearing — an UNDECLARED read tool that reaches one of these operations
# fails, so "tidy it silently" is not available to the next lane, and neither is
# adding a second one.
RETENTION_CARVEOUTS: dict[str, str] = {
    # #11609 lane P7: the LIVE name is the approved target spelling
    # (`tortoise_poll_events`). The carve-out belongs to the TOOL, not to a name, so it
    # moves with it — the retired `tortoise_events_poll` declaration keeps the same
    # handler and would otherwise be the only declared member while the advertised
    # door went unnamed (which is the "ledger is a comment" shape #9576 exists to red).
    "tortoise_poll_events":
        "poll_events -> event_store.purge_expired/purge_overflow: DETACH DELETE "
        "of expired-or-over-cap :GraphEvent rows, then `_refresh_first_seq` SETs the "
        "(:GraphEventMeta).first_seq watermark — both system-owned, "
        "interval-gated — #9576/#4122",
    # Its RETIRED declaration is served too (#3883), and `served_registry()` reads
    # retired entries — so the same reach is detected on both names. One carve-out
    # per SERVED name, or the ledger leaves the shim undeclared while it serves the
    # very DELETE the record is about.
    "tortoise_events_poll":
        "the retired declaration of `tortoise_poll_events` (#11609 lane P7): same "
        "handler, same interval-gated `:GraphEvent` retention DELETE — #9576/#4122",
}

# SDK operations that MUTATE storage from a module OUTSIDE the `sdk.py` derivation
# boundary, so `sdk_graph_mutators()` cannot see them and `reached_writes` is empty
# for any tool that reaches one. Declared so a read-classified entry touching one
# must be named in `RETENTION_CARVEOUTS` — without this arm the carve-out ledger
# was a comment and a NEW read tool that purged through another module would be
# caught by nothing (#9576).
OUT_OF_BOUNDARY_MUTATORS: dict[str, str] = {
    "poll_events": "event_store.purge_expired/purge_overflow (DETACH DELETE of "
                   "expired-or-over-cap :GraphEvent rows + the `_refresh_first_seq` "
                   "(:GraphEventMeta).first_seq SET) — invisible to "
                   "sdk_graph_mutators()",
}

# Registry `sdk_method` labels that do not resolve to a TortoiseSDK attribute.
# These are the #3994 `fix-declaration` rows (declared-SDK-link drift, not
# missing features).  Kept exact so a *new* dangling declaration fails.
# #4035 blanked `analyze`/`entity_profile`/`upsert_tenant_manifest` and
# `get_tenant_packs`, so only the retired `tortoise_health` (`health`) is still a
# registry row.  `get_tenant_packs` moved to NON_SDK_READ_OPERATIONS: its only
# declaration is gone, so keeping it here would exempt a *future* row that
# re-declares it from resolution — a re-declaration on a handler-served tool is
# the defect, not an exemption.
#: Declared `sdk_method` values that DO NOT resolve on `TortoiseSDK`, by name.
#:
#: `health` went private in #4282 and `tortoise_health` (a retired shim) still declares
#: it. #11609 batch 2 (the SOURCES/MINE/SESSION containers) added SEVEN more of the same
#: shape: each is a RETIRED tool whose frozen original body (#3883) calls the private
#: door the container now fronts — `create_source` -> `_create_source`,
#: `assess_source` -> `_assess_source`, `set_source_tier` -> `_set_source_tier`,
#: `index_directory` -> `_index_directory`, `index_sessions` -> `_index_sessions`,
#: `mine_corpus` -> `_mine_corpus`, `checkpoint` -> `_checkpoint`. The declaration is
#: kept as the historical binding rather than blanked, because the retired table is what
#: a caller reads to find the migration; the exemption is on the METHOD name, so a LIVE
#: tool declaring one of these still reds (no live tool can: none of the seven resolves).
#:
#: ⛔ The alternative — pointing a retired row at the container — was rejected: a retired
#: shim serves the ORIGINAL body, several of whose legacy branches deliberately diverge
#: from the unified walker (see `_index_sessions`'s embedding behaviour), so a
#: declaration naming the container would be a claim about reach the frozen body does not
#: honour.
DANGLING_SDK_DECLARATIONS: frozenset[str] = frozenset({
    "health",
    "create_source",
    "assess_source",
    "set_source_tier",
    "index_directory",
    "index_sessions",
    "mine_corpus",
    "checkpoint",
})

class DeclaredBindingDivergence(NamedTuple):
    """One recorded declared-binding divergence (#4337).

    Records the WHOLE divergence — the declared method, the public destinations the
    handler actually reaches, and why — not just the tool name.  A name-only ledger
    would be a blanket exemption: the tool could re-diverge to a *different* method
    and stay green.  Recording both sides means the entry cannot outlive the
    specific defect it records.
    """
    declared: str
    reached: frozenset[str]
    reason: str


# Entries whose handler does NOT reach the SDK method the entry declares — the
# DECLARED-BINDING DIVERGENCE class (#4337).  A declaration that merely RESOLVES is
# not a declaration that is USED.  Both entries passed every check here, because no
# arm compared the DECLARATION against the operations the handler reaches.
#
# KNOWN BOUND, inherited from `handler_operations`: it records an attribute
# REFERENCE to an SDK method, not a call.  A handler that merely names its declared
# method in dead code (`if False: return _get_org_sdk().query`) would satisfy the
# arm.  Both real defects are genuine calls to *other* methods with no mention of
# the declared one, so both are caught; tightening the reach semantics is a
# `handler_operations` change that would move every other check that consumes it,
# and is deliberately not done here.
DECLARED_BINDING_DIVERGENCES: dict[str, DeclaredBindingDivergence] = {
    # EMPTY as of #3904. Both original entries were declarations that named an SDK
    # method the handler never reached:
    #   * ``tortoise_operator_action`` declared ``operator_action`` while the handler
    #     branches to ``mitigate_operator`` / ``annotate_operator``; and
    #   * ``tortoise_traverse`` declared ``traverse`` (a LIVE but unrelated method —
    #     signature ``(id, relationship_type, direction)``) while the handler reached
    #     only ``_get_proj``.
    # Both were repaired to the handler-served idiom (``sdk_method=""``), so there is
    # no declared binding left to diverge. The DYNAMIC instrument for this class is
    # ``tests/test_consumed_sdk_binding_3904.py`` — it drives the real handler with a
    # recording-stub SDK and asserts the declared name is actually READ — and the
    # synthetic probes in ``tests/test_tool_registry.py`` keep this arm falsifiable.
    # Re-populate ONLY for a newly discovered divergence, recording the WHOLE
    # divergence, and never to silence a red.
}

# Operations a handler reaches that are reads with no registry binding (they
# need no binding).  Enumerated so the binding-resolution guard is scoped.
UNBOUND_READ_OPERATIONS: frozenset[str] = frozenset({
    # #12901: both are private now (`tortoise_recall`'s modes reach them).
    "_recall_gaps", "_recall_subgraph",
})

# Filesystem-api users on internal/derived paths — NOT caller-supplied walks,
# so they are not "reaches a filesystem path" for the HTTP-exclusion guard.
INTERNAL_PATH_READERS: frozenset[str] = frozenset({
    "_probe_embedded_busy", "_session_index_health",
})

# The wrap sites that pass `abuse_weight` (R1 point-create metering).  Every
# other `_quota_gated` site must NOT.  A row here means the SITE passes a weight
# (constant or callable) — not that the weight is always 1.
# #4282 Phase 2 folded the two decision doors into containers; the WEIGHT travels
# with the CAPABILITY, so the two weighted sites are the new names — `write_question`
# (`_quota_gated(..., abuse_weight=lambda r, a, k: 1 + len(options) + len(evidence))`)
# and `record_decision` (`abuse_weight=1`). Keeping the retired keys here would
# assert a weight on a method that no longer has a wrap site, which is exactly the
# `test_point_creating_wrap_sites_have_weights` red this re-key closes.
WEIGHT_BEARING_METHODS: frozenset[str] = frozenset({
    # #12901 (final batch) privatised these five; their `_quota_gated` wrap sites in
    # `mcp_server.py` were re-pointed to the private spelling, so the declaration follows
    # the ATTRIBUTE THE CODE CALLS — the same rule the `_checkpoint` row below states.
    "_create_point", "_create_operator", "_mitigate_operator", "write_question",
    "record_decision", "_diary_write",
    # ⛔ `_ingest` LEFT THIS SET IN #14919, for the same reason it left
    # `DECLARED_WRITE_SURFACE_MAP` (see that row): the door was ARCHIVED, so
    # `mcp_server.py` has no `_quota_gated(..., abuse_weight=)` site left for it and
    # this set is the declaration that grades THOSE sites —
    # `test_point_creating_wrap_sites_have_weights` asserts the weighted set equals
    # this one, so a name with no site reds. The R1 weight did NOT go away: the REST
    # route that replaced the door records it itself
    # (`tortoise/hosted_api.py`: `points_created = int(created.get("points") or 0)`
    # then `await _abuse_record_points(request, org, points_created)`), which
    # `test_abuse_integration.py::test_weight_arithmetic_pins` pins. A route is not a
    # `_quota_gated` wrap site, so it has no business in either declaration.
    # #11609 lane C retires the PUBLIC `checkpoint` method; its still-served door
    # wraps the SDK's private seam, and the weight is unchanged (the `filed`
    # count), so the weight class follows the name the wrap site actually calls.
    "_checkpoint",
    # #11609 lane C: the mining container weights by the `filed` count its result
    # carries — the same bulk-write shape `checkpoint` had (#4113's reason).
    "mine_knowledge_from_session",
    # ⛔ #11609 lane B retired `file_decision` / `file_human_approval` in the SAME
    # release that landed `write_question` / `record_decision`: the two container names
    # above are the ones the merged tree actually weights, and the retired pair is
    # in no `_quota_gated(..., abuse_weight=)` site any more (measured, see the
    # module's own wrap-site arm).
    # ⛔ #13556: `create_entity` absorbed the POINT and DIARY doors, so their R1
    # weight moved WITH the capability — the container's `_quota_gated` site passes
    # `abuse_weight=_container_abuse_weight` and this row is the declaration catching
    # UP with it. Without it the partition reds on a site that legitimately weighs
    # (`wrap_site_violations` → `_quota_gated(create_entity)@…: abuse_weight=True`).
    # The weight is a CALLABLE, not the `1` both retired doors passed: only the
    # point-shaped arms create a Point, so `subject`/`object`/`event`/`document`
    # record 0 and an edit burst never trips R1 (`tests/test_11609_create_arms.py`
    # pins that 1/0 split, and `test_abuse_integration.py`'s
    # `test_the_container_write_is_declared_weight_bearing` pins that BOTH halves of
    # this win — the site weighs AND the name is declared — stay).
    "create_entity",
    # ⛔ #11609 lane P7 (#14237 review F1): the relation-decided `link_entities` arm DOES
    # create a Point — an epistemic relation (`supports`/`refutes`/
    # `mutuallySupportive`/`mutuallyExclusive`) routes through `SEMANTICS_MECHANISMS` to
    # `create_operator` — that is the LIVE rule (#14237 N2). `operator=True` is NOT a path
    # this helper sees: the handler takes an explicit `operator=true` (like any LIST
    # target) to its OPERATOR arm, which passes `abuse_weight=1` directly. Its `_quota_gated`
    # site passes `abuse_weight=_link_entities_scalar_abuse_weight`, a CALLABLE for the
    # same reason `create_entity`'s is: a plain edge (`performs`, `ownedBy`, `IMPL`) writes
    # no Point and must record 0, or a linking burst of the most ordinary call this door
    # serves trips R1. Without this row the partition reds on a site that legitimately
    # weighs (`wrap_site_violations` → `_quota_gated(link_entities)@…: abuse_weight=True`),
    # and the tempting green is the fail-open one — dropping the weight to match the
    # declaration — which `test_abuse_integration.py` forbids in so many words.
    "link_entities",
})

# #11609 lane C: four retired methods are still SERVED, through doors that call the
# SDK's PRIVATE seam (`_checkpoint`, `_create_source`, `_assess_source`,
# `_index_directory`). The wrap-site scan reads the attribute the code CALLS, so the
# registry-binding arm needs to know which REGISTRY method that seam belongs to —
# without this declaration the four legitimately-served doors read as "no registry
# binding". Declared, not inferred from the leading underscore: an underscore is a
# naming convention, and guessing would hide a genuinely unbound site.
SDK_SEAM_ALIASES: dict[str, str] = {
    "_checkpoint": "checkpoint",
    "_create_source": "create_source",
    "_assess_source": "assess_source",
    "_index_directory": "index_directory",
}

# The DECLARED write surface: operation -> surface label.  This is the one
# place a tool name is declared (not looked up) — the issue's inverse assertion
# ("every mapped write method must still have a wrap site") is meaningful only
# against a declared map.  Staleness fails loudly (both directions + name
# liveness).
DECLARED_WRITE_SURFACE_MAP: dict[str, str] = {
    # ⛔ #12901 (final batch) PRIVATISED the method column of this map; the LABEL column
    # (the door) is untouched, because the doors still exist and still `_quota_gated` the
    # same body — what moved is the name the wrap site calls.
    "_create_point": "tortoise_create_point",
    "_create_operator": "tortoise_create_operator",
    "_mitigate_operator": "tortoise_mitigate_operator",
    # #4282 Phase 2: the four container names replace the five retired ones
    # (`file_decision`->`write_question`, `file_human_approval`->`record_decision`,
    # `supersede`->`supersede_knowledge`, `update_entity`/`update_point`->`update_knowledge`).
    # This map is checked in BOTH directions against the AST wrap-site scan, so the
    # retired keys red as "declared write methods with no wrap site" and the new ones
    # red as "unmapped _quota_gated wrap sites" until they are re-keyed here.
    "write_question": "tortoise_write_question",
    "record_decision": "tortoise_record_decision",
    "supersede_knowledge": "tortoise_supersede_knowledge",
    "update_knowledge": "tortoise_update_knowledge",
    "_invalidate_point": "tortoise_invalidate",
    "_retract_point": "tortoise_retract_point",
    "_checkpoint": "tortoise_checkpoint",  # retired method, seam-wrapping door (#11609)
    "_diary_write": "tortoise_diary_write",
    "create_entity": "tortoise_create_entity",
    # ⛔ `update` LEFT this map in #11609 lane B (#12915 review F1): no MCP handler
    # quota-gates `sdk.update` any more. `tortoise_update` — the door the
    # `tortoise_update_knowledge` container's `props` arm delegates to — routes
    # through `sdk.update_knowledge` (the same `_update_entity_any` relay
    # `tortoise_update_point` and `tortoise_update_entity` call), because `update`
    # sends a Point to `update_point`, which journals no `restatus` record and
    # refuses every non-promote transition by a fixed sentence. Keeping the key
    # would red the inverse arm ("declared write methods with no wrap site") on a
    # method nothing writes through.
    "_annotate_operator": "tortoise_operator_action",
    "_create_subject": "tortoise_create_subject",
    "_create_object": "tortoise_create_object",
    "_create_event": "tortoise_create_event",
    "_create_document": "tortoise_create_document",
    # #11609 lane C: `create_source` / `assess_source` are RETIRED (`register_source` /
    # `manage_source_trust` absorb them) and their doors wrap the private seams. The
    # key is the wrap site's name; the label is the retired-but-served door, which the
    # #3883 shim still resolves — so the binding stays checked rather than dropped.
    "_create_source": "tortoise_create_source",
    "_assess_source": "tortoise_assess_source",
    # ⛔ `update_entity` LEFT this map for TWO compounding reasons. #12901 (wave 2)
    # retired the public `sdk.update_entity` (body kept as the private `_update_entity`),
    # and before that #11609 lane B had already re-pointed `tortoise_update_entity` at
    # `sdk.update_knowledge` — the same `_update_entity_any` relay `tortoise_update_point`
    # calls — so no wrap site for `update_entity` survived in `mcp_server.py`.
    # Either one alone reds the inverse arm ("declared write methods with no wrap site")
    # on a method nothing writes through, and the stale key had in fact gone red on `main`
    # in lane B's wake with nothing repairing it — a permanently red gate enforces nothing.
    # The entity write is still mapped, under the method its door actually wraps:
    # `update_knowledge` above.

    "_create_edge": "tortoise_create_edge",
    # ⛔ #14169 (#11609 P7) added the `_quota_gated(sdk.link_entities, …)` wrap site
    # — the SECOND of the two wrappers inside `tortoise_link_entities` (its operator
    # arm wraps `sdk._create_operator`; this one is the relation-decided arm, at
    # `mcp_server.py:7925`) — and did not re-key this map, so the forward arm redded
    # `main` on "unmapped _quota_gated wrap sites: ['link_entities']" while the door's
    # write classification stayed green. That is the drift this map exists to catch,
    # caught: the key is the WRAP SITE's method, the label is the live door, and
    # `tortoise_link_entities` is already in `WRITE_TOOL_NAMES` (the fourth arm),
    # so nothing about the door changed — only the binding was unchecked. The method
    # has exactly ONE wrap site, so the forward and inverse arms constrain the same
    # site; a "second site for link_entities" is NOT what landed.
    # ⛔ ONE ENTRY ONLY. The fold of `origin/main` `ff2218b6a7` brought main's own
    # `link_entities` entry in beside this one — the two sides had added the same pair
    # with different comments, so the merge produced a literal duplicate key, which is
    # SILENT to every test in the tree and visible only to `ruff` (`F601 Dictionary
    # key literal "link_entities" repeated`). The second copy's unique rationale is
    # folded into this comment; the second `("link_entities", …)` pair is deleted.
    "link_entities": "tortoise_link_entities",
    # ⛔ `"_ingest": "tortoise_ingest"` LEFT THIS MAP IN #14919. The door was ARCHIVED,
    # so the SDK method has no `_quota_gated` wrap site left in `mcp_server.py` — and a
    # stale entry here reds the inverse arm ("declared write methods with no wrap site").
    # The write itself did not go away: it is served by
    # `POST /v1/graphs/{graph_id}/ingest` in `tortoise/hosted_api.py`, whose quota gate is
    # the route's own `_check_org_limit_off_loop` pre-gate plus the post-write metering,
    # NOT `_quota_gated`. This map exists to check MCP wrap sites, so a route-served
    # method has no business in it — adding a "route:" convention here would make this
    # gate grade two different mechanisms with one arm.
    "_index_directory": "tortoise_index_files",  # retired method, seam-wrapping door
    # #11609 lane C's containers: each wraps its own SDK operation, so each is a
    # declared write surface of its own (the forward arm would otherwise report them
    # as unmapped wrap sites).
    "index_sources_from_directory": "tortoise_index_sources_from_directory",
    "mine_knowledge_from_directory": "tortoise_mine_knowledge_from_directory",
    "mine_knowledge_from_session": "tortoise_mine_knowledge_from_session",
    "register_source": "tortoise_register_source",
    "manage_source_trust": "tortoise_manage_source_trust",
}

# Tenant-scoped control-plane labels: a registry mutation whose labels are
# ENTIRELY within this set is a tenant graph-admin write (HTTP-allowed by
# design), not an operator-only operation.
TENANT_SCOPED_LABELS: frozenset[str] = frozenset({":Graph"})

# Registry entries with an EMPTY `sdk_method` whose write happens in hosted_api
# (outside the sdk.py derivation).  Writer ones must be writer-annotated +
# WRITE_TOOL_NAMES; the reads are the declared read side.  Kept exact so a new
# empty-binding entry must be declared.  Liveness — every member still resolving
# in the SERVED registry — is asserted by
# `tests/test_tool_registry.py::test_every_non_sdk_writer_is_still_served`,
# because `declared_set_violations` is also called on probe SUBSETS and so
# cannot host a "missing" arm here.
NON_SDK_WRITER_TOOLS: frozenset[str] = frozenset({
    "tortoise_session_capture", "tortoise_graph_set_recording",
    # #4282 Phase 3.2 removed `tortoise_onboarding_demo_create`,
    # `tortoise_onboarding_seed` and `tortoise_onboarding_github_connect` from the
    # served registry (the dropped `run_onboarding` container, owner ruling
    # 2026-09-22), so their empty bindings are no longer unchecked here — the
    # import-time orphan arm in `tests/test_tool_registry.py` refuses a member
    # that names no served tool.
    # #3540: RETIRED-but-SERVED. `RETIRED_USE_INSTEAD` hides these two from
    # `list_tools` and redirects the name, but both still resolve and still
    # serve a write, so they belong here for as long as they resolve — dropping
    # them would leave a served writer's empty binding unchecked (#3883).
    "tortoise_onboarding_session_recording",
    "tortoise_onboarding_github_index",
    # #3540 ruling B: the consolidated source-management operation — its write
    # happens through hosted_api helpers (index job / onboarding state), so it
    # is an empty-binding writer here. It deliberately does NOT tear the GitHub
    # connection down: #1924 made the per-source switch intent, not a disconnect.
    # #4282 Phase 2: the two containers that ship with `sdk_method=""` because they
    # DELEGATE to the handler they absorbed (`adjust_relationship` ->
    # `tortoise_operator_action` -> sdk.mitigate_operator/annotate_operator;
    # `refresh_confidence` -> dream/promote_point/set_point_baseline). Both are
    # writer-classified (`risk="destructive"`), so they belong in this declared set —
    # without them `empty_writers == set(NON_SDK_WRITER_TOOLS)` reds and a
    # graphs:read-only HTTP key could reach a write through a container nobody
    # declared.
    "tortoise_adjust_relationship", "tortoise_refresh_confidence",
    # #15195: the choice-set write door is served by the SDK's PRIVATE
    # `_choice_set_write` seam deliberately — the freeze counts public SDK methods,
    # and the owner approved the TOOL (27 -> 28), not a 40th public method. An empty
    # `sdk_method` is therefore correct, and declaring it here keeps the binding
    # checked rather than merely blank (#4035's shape).
    "tortoise_choices",
    # Same shape, same reason: `update_knowledge` dispatches per arm to the handler
    # it absorbed, so it binds no single SDK method either (#4337 + #3904 both red
    # on the old `sdk_method="update_knowledge"` declaration).
    "tortoise_update_knowledge",
    "tortoise_manage_sources",
    # #4035: handler-served writer (reaches pack_manifest_store.upsert_tenant_manifest)
    # ⛔ `tortoise_pack_install` LEFT this set in #11609 batch 1: it is ARCHIVED
    # (`archive/mcp-tools/b1-removed-no-destination/tortoise_pack_install.py`), so it no
    # longer resolves. The helper and its REST door (`POST /v1/packs/manifests`) are
    # untouched; a future MCP door must re-add the tool here AND bind the op above.
    # #3904: handler-served writer (dispatches to sdk.mitigate_operator / sdk.annotate_operator)
    "tortoise_operator_action",
})
NON_SDK_READ_TOOLS: frozenset[str] = frozenset({
    # #4282: the `graph_overview` container. It dispatches per `section` to the doors it
    # absorbed, so it binds no single SDK method — the same shape `tortoise_overview` had
    # before it retired into this container.
    "tortoise_graph_overview",
    # `tortoise_overview` is RETIRED into the container above, not gone: the #3883 shim
    # still resolves it, so its empty binding is still checked here.
    "tortoise_overview", "tortoise_get",
    # #4035: handler-served reads (declaration corrected to sdk_method="")
    # ⛔ `tortoise_packs_list` and `tortoise_analyze` LEFT this set in #11609 batch 1 —
    # both are ARCHIVED (`archive/mcp-tools/b1-removed-no-destination/`). The read
    # declarations they carried went with them; a future MCP door onto either must
    # re-add the name here.
    "tortoise_entity_profile",
    # #3904: handler-served read (navigation.tortoise_traverse on sdk._get_proj())
    "tortoise_traverse",
    # #11609 Phase 2 — the READ/QUERY containers and the doors that now answer through
    # them. Each of these declares `sdk_method=""` because its handler dispatches on a
    # discriminator (`section=`, `kind=`, `mode=`) rather than onto one SDK method; the
    # container tools themselves carry their own binding (`sdk_method="list_knowledge"`
    # etc.) so the write ledger can still see the methods they reach.
    # ⛔ The five CONTAINERS are deliberately ABSENT: each declares its own
    # `sdk_method` (`list_knowledge` etc.), so it is BOUND, not handler-served. The
    # declarations below are the member DOORS that dispatch into them.
    # …and the doors whose member SDK method was re-privatised behind its container
    # (the public name is gone, so a non-empty `sdk_method` would not resolve).
    "tortoise_taxonomy", "tortoise_list_pointkinds", "tortoise_list_tags",
    "tortoise_list_sources", "tortoise_list_namespaces", "tortoise_status",
    "tortoise_validate_domain", "tortoise_diary_read", "tortoise_search_sessions",
    "tortoise_suggest_entry_points", "tortoise_expand_relationships",
    # ⛔ NOT that reason: `tortoise_stale`'s member `stale_points` is STILL PUBLIC
    # (`sdk_retired.py` says so explicitly, and the owner's narrow-alias row names the
    # TOOL `stale`, not the method). Its binding is empty because the door answers
    # through `graph_overview(section='stale')` — a discriminator dispatch, like the
    # containers above (#12951 review P3).
    "tortoise_stale",
    # …and the RETIRED names the #3883 shim still serves, for the same reason: a
    # retired name that still resolves is still checked here (#4170/#4035 precedent).
    "tortoise_list_topics", "tortoise_provenance", "tortoise_list_dedup_candidates",
})

# #4474 removed `NON_HTTP_WRITER_TOOLS` — the last hand-maintained parallel name
# list of writer-annotated, `http_policy=False` entries that were served as reads.
# The five it named now declare `writes=True` (#4170: the permission lives on the
# entry), so `WRITE_TOOL_NAMES` is the single authority and the exemption is
# empty by construction. `exemption_set_violations` below is the property that
# replaced it — an annotation/flag coherence check, broader than the name list it
# stood in for.


def served_registry() -> list:
    """Every entry the server can RESOLVE — live plus retired (#3883).

    A retired name is not advertised, but it is still served (through the
    warning shim) and still callable by name, so the capability guards must
    cover it: an HTTP-excluded retired writer is exposed by exactly the same
    path as a live one, and exempting it from the guard removes the only
    tripwire on the self-guard that keeps it off the tenant surface.
    """
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

    return [*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY]

# Filesystem-walk API method names.  A call to one of these (on a non-projection
# receiver) marks the operation as reaching a filesystem path.
_FS_ATTRS: frozenset[str] = frozenset({
    "walk", "scandir", "listdir", "rglob", "glob", "iterdir", "read_text",
    "read_bytes", "open",
})

# Cypher clause shape + mutating keyword.
_MUTATING = re.compile(r"\b(CREATE|MERGE|DETACH\s+DELETE|DELETE|SET|REMOVE|DROP)\b")
# A decisive mutating clause (`CREATE (`, `MERGE (`, `DETACH DELETE`) is
# sufficient on its own — a bare `CREATE (g:Graph {...})` has no MATCH hint.
# Schema DDL (CREATE INDEX/CONSTRAINT) is deliberately NOT matched: _get_registry()
# lazily runs _ensure_registry_indexes(), so counting DDL as mutation would make
# every control-plane READ (graph_list, apikey_list, org_get, …) a "mutator"
# and false-red a legitimate read tool after the cutover.  The schema bootstrap
# is not a tool-surface node write.
_MUTATING_STRONG = re.compile(r"\b(CREATE|MERGE)\s*[\(\{]|DETACH\s+DELETE")
_CYPHER_HINT = re.compile(r"\b(MATCH|RETURN|WHERE|UNWIND|CALL|WITH)\b")
_LABEL = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")

# Projection write helpers — a call to one of these mutates the graph.
_PROJ_WRITE = re.compile(
    r"^_?(apply$|create_|update_|delete_|merge_|link_|add_|remove_|set_|upsert_|journal_)"
)

# Attribute receivers treated as NOT filesystem roots.
_NON_FS_RECEIVERS = frozenset({"proj", "reg", "registry", "g", "log", "logger"})


# ── Source loading ──────────────────────────────────────────────────────────


def sdk_source() -> str:
    return pathlib.Path(sdk_module.__file__).read_text()


def mcp_source() -> str:
    return pathlib.Path(mcp_server.__file__).read_text()


def _tree(source: str | None, default: str) -> ast.Module:
    return ast.parse(source if source is not None else default)


@lru_cache(maxsize=8)
def _mcp_tree(source: str | None) -> ast.Module:
    return _tree(source, mcp_source())


@lru_cache(maxsize=8)
def _sdk_tree(source: str | None) -> ast.Module:
    return _tree(source, sdk_source())


def _first_docstring_ids(node: ast.AST) -> set[int]:
    body = getattr(node, "body", None)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        return {id(body[0].value)}
    return set()


# ── SDK method derivations ──────────────────────────────────────────────────


def _sdk_methods(tree: ast.Module) -> tuple[dict[str, ast.AST], dict[str, ast.AST]]:
    """Return (TortoiseSDK methods, module-level functions) from an SDK tree."""
    methods: dict[str, ast.AST] = {}
    funcs: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node
        if isinstance(node, ast.ClassDef) and node.name == "TortoiseSDK":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods[item.name] = item
    return methods, funcs


def _is_projection(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in ("proj", "projection")
    if isinstance(node, ast.Call):
        return _is_projection(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr == "_get_proj"
    return False


def _scan_body(node: ast.AST, const_map: dict[str, str] | None = None) \
        -> tuple[bool, bool, bool, set, set[str]]:
    """Scan one function body.

    Returns (mutates_directly, reaches_fs_directly, uses_registry,
             callees: set[(receiver_id|None, attr)], labels: set[str]).
    """
    doc_ids = _first_docstring_ids(node)
    mutates = False
    reaches_fs = False
    uses_registry = False
    labels: set[str] = set()
    callees: set[tuple[str | None, str]] = set()

    const_map = const_map or {}
    for sub in ast.walk(node):
        text: str | None = None
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                and id(sub) not in doc_ids:
            text = sub.value
        elif isinstance(sub, ast.JoinedStr):
            text = ast.unparse(sub)
        elif isinstance(sub, ast.Name) and sub.id in const_map:
            # Cypher held in a module-level constant and passed by name
            text = const_map[sub.id]
        if text is not None and _MUTATING.search(text) and (
                _CYPHER_HINT.search(text) or _MUTATING_STRONG.search(text)):
            mutates = True
            labels.update(":" + m for m in _LABEL.findall(text))
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Attribute):
                receiver = getattr(fn.value, "id", None)
                callees.add((receiver, fn.attr))
                if fn.attr == "_get_registry":
                    uses_registry = True
                if fn.attr in _FS_ATTRS and receiver not in _NON_FS_RECEIVERS:
                    reaches_fs = True
                if _is_projection(fn.value) and _PROJ_WRITE.match(fn.attr):
                    mutates = True
            elif isinstance(fn, ast.Name):
                callees.add((None, fn.id))
                if fn.id in _FS_ATTRS:
                    reaches_fs = True
    return mutates, reaches_fs, uses_registry, callees, labels


def _closure(
    seeds: set[str],
    calls: dict[str, set[tuple[str | None, str]]],
    module_funcs: set[str],
) -> set[str]:
    """Transitive closure over `self.<m>()` and module-level `<f>()` calls."""
    result = set(seeds)
    changed = True
    while changed:
        changed = False
        for name, callees in calls.items():
            if name in result:
                continue
            for receiver, attr in callees:
                if receiver == "self" and attr in result:
                    result.add(name)
                    changed = True
                    break
                if receiver is None and f"mod:{attr}" in module_funcs \
                        and f"mod:{attr}" in result:
                    result.add(name)
                    changed = True
                    break
    return result


@lru_cache(maxsize=8)
def _sdk_analysis(source: str | None) -> dict:
    tree = _sdk_tree(source)
    methods, funcs = _sdk_methods(tree)
    calls: dict[str, set] = {}
    direct_mut: set[str] = set()
    direct_fs: set[str] = set()
    registry_users: set[str] = set()
    method_labels: dict[str, set[str]] = {}

    const_map: dict[str, str] = {}
    for item in tree.body:
        if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant) \
                and isinstance(item.value.value, str):
            for t in item.targets:
                if isinstance(t, ast.Name):
                    const_map[t.id] = item.value.value

    all_nodes = {**{f"mod:{k}": v for k, v in funcs.items()}, **methods}
    for name, node in all_nodes.items():
        mut, fs, reg, callees, labels = _scan_body(node, const_map)
        calls[name] = callees
        if mut:
            direct_mut.add(name)
        if fs:
            direct_fs.add(name)
        if reg:
            registry_users.add(name)
        method_labels[name] = labels

    module_funcs = set(f"mod:{k}" for k in funcs)
    mutators = _closure(direct_mut, calls, module_funcs)
    fs_methods = _closure(direct_fs, calls, module_funcs)
    # registry reach is TRANSITIVE too: a public wrapper that delegates the
    # control-plane mutation to a private helper must still be operator-only.
    registry_users = _closure(registry_users, calls, module_funcs)

    # transitive label union
    transit_labels: dict[str, set[str]] = {}
    for name in all_nodes:
        seen: set[str] = set()
        own: set[str] = set()
        stack = [name]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            own |= method_labels.get(cur, set())
            for receiver, attr in calls.get(cur, set()):
                nxt = attr if receiver == "self" else (f"mod:{attr}" if receiver is None else None)
                if nxt and nxt in all_nodes:
                    stack.append(nxt)
        transit_labels[name] = own

    operator_only: set[str] = set()
    for name in mutators:
        if name not in registry_users:
            continue
        labels = transit_labels.get(name, set())
        if not labels:
            # registry mutation with no literal label → fail closed (operator-only)
            operator_only.add(name)
            continue
        if not labels.issubset(TENANT_SCOPED_LABELS):
            operator_only.add(name)

    return {
        "methods": set(methods),
        "module_funcs": set(funcs),
        "calls": calls,
        "mutators": mutators,
        "fs_methods": fs_methods,
        "operator_only": operator_only,
    }


def sdk_graph_mutators(source: str | None = None) -> frozenset[str]:
    """Operations whose body creates/mutates graph nodes (transitively).

    Members are TortoiseSDK method names, plus module-level helpers as
    ``mod:<name>`` (the closure traverses them).  Schema DDL (CREATE
    INDEX/CONSTRAINT) is NOT a node mutation and is excluded.
    """
    return frozenset(_sdk_analysis(source)["mutators"])


def sdk_filesystem_methods(source: str | None = None) -> frozenset[str]:
    """Operations reaching a filesystem walk (transitively; ``mod:<name>``
    entries included), minus the declared INTERNAL_PATH_READERS."""
    return frozenset(_sdk_analysis(source)["fs_methods"] - INTERNAL_PATH_READERS)


def sdk_operator_only_mutators(source: str | None = None) -> frozenset[str]:
    """Graph mutators that mutate the control-plane registry (fail-closed)."""
    return frozenset(_sdk_analysis(source)["operator_only"])


def sdk_method_names(source: str | None = None) -> frozenset[str]:
    return frozenset(_sdk_analysis(source)["methods"])


# ── MCP handler analysis ────────────────────────────────────────────────────


@dataclass(frozen=True)
class HandlerOperations:
    operations: frozenset[str]
    unresolved: tuple[str, ...]  # human-readable dynamic-dispatch sites


def _module_level_funcs(tree: ast.Module) -> dict[str, ast.AST]:
    """Only MODULE-LEVEL defs — `register_all` resolves `globals()[name]`, so a
    nested def or a class method is not a handler."""
    out: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = node
    return out


def _mcp_functions(tree: ast.Module) -> dict[str, ast.AST]:
    funcs: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, node)
    return funcs


def _is_sdk_factory(call: ast.AST) -> bool:
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id in ("_get_org_sdk", "_get_sdk")
    )


def _recv_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    try:
        return ast.unparse(node)
    except Exception:
        return None


def _param_names(node: ast.AST) -> set[str]:
    args = getattr(node, "args", None)
    if not isinstance(args, ast.arguments):
        return set()
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def _dynamic_dispatch(node: ast.AST) -> list[str]:
    """Detect dispatch shapes whose target cannot be statically resolved.

    Covers the immediate forms (`_HANDLERS[name](...)`, `getattr(x, y)(...)`,
    `partial(..)(...)`) AND the resolve-then-call form (`h = _TABLE[name];
    h()`, `fn = getattr(sdk, "create_point"); fn()`) — the merge shape a
    name-keyed dispatch table produces.
    """
    def _has_lookup(value: ast.AST) -> bool:
        for n in ast.walk(value):
            if isinstance(n, ast.Subscript):
                return True
            if isinstance(n, ast.Call) and (
                    (getattr(n.func, "id", None) or getattr(n.func, "attr", None))
                    in ("get", "setdefault", "pop", "getattr", "partial")):
                return True
        return False

    found: list[str] = []
    dynamic: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Assign, ast.AnnAssign)):
            value = sub.value
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            if value is not None and _has_lookup(value):
                for t in targets:
                    for elt in (t.elts if isinstance(t, ast.Tuple) else [t]):
                        key = _recv_key(elt)
                        if key:
                            dynamic.add(key)
        elif isinstance(sub, ast.NamedExpr):
            if _has_lookup(sub.value):
                key = _recv_key(sub.target)
                if key:
                    dynamic.add(key)
        elif isinstance(sub, ast.For):
            it = ast.unparse(sub.iter)
            if ".values()" in it or ".items()" in it or ".keys()" in it:
                for n in ast.walk(sub.target):
                    if isinstance(n, ast.Name):
                        dynamic.add(n.id)
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        fn = sub.func
        # an immediately-invoked computed value: `_HANDLERS[k]()`,
        # `_HANDLERS.get(k)()`, `getattr(x, y)()`, `partial(...)()`
        if isinstance(fn, ast.Subscript):
            found.append(f"line {sub.lineno}: subscript-call dispatch")
        elif isinstance(fn, ast.Call):
            found.append(f"line {sub.lineno}: call-of-call dispatch")
        elif isinstance(fn, ast.Name) and fn.id in dynamic:
            found.append(f"line {sub.lineno}: resolve-then-call dispatch ({fn.id})")
        elif isinstance(fn, ast.Attribute) and fn.attr in ("getattr", "partial"):
            found.append(f"line {sub.lineno}: {fn.attr}() dispatch")
    return found


@lru_cache(maxsize=8)
def _handler_operations_cached(tool_name: str, source: str | None) -> HandlerOperations:
    tree = _mcp_tree(source)
    funcs = _mcp_functions(tree)
    start = funcs.get(tool_name)
    if start is None:
        # Fail closed: a registry entry with no resolvable handler (register_all
        # silently skips one — #2210) must not silently yield "no operations".
        return HandlerOperations(frozenset(), (f"no handler for {tool_name}",))

    # module-level simple aliases: `_alias = _helper` (a merge-time refactor)
    func_alias: dict[str, str] = {}
    module_aliases: set[str] = set()  # `import tortoise.sdk as s`
    for item in tree.body:
        if isinstance(item, ast.Assign):
            for t in item.targets:
                if isinstance(t, ast.Name) and isinstance(item.value, ast.Name) \
                        and item.value.id in funcs:
                    func_alias[t.id] = item.value.id
        if isinstance(item, ast.Import):
            for alias in item.names:
                if alias.name in ("tortoise.sdk", "tortoise.sdk.sdk"):
                    module_aliases.add(alias.asname or alias.name.split(".")[-1])
                    module_aliases.add(alias.asname or ".".join(alias.name.split(".")[:-1]))
        if isinstance(item, ast.ImportFrom) and item.module == "tortoise":
            for alias in item.names:
                if alias.name == "sdk":
                    module_aliases.add(alias.asname or "sdk")

    sdk_methods = sdk_method_names()
    ops: set[str] = set()
    unresolved: list[str] = []
    seen: set[str] = set()
    stack: list[ast.AST] = [start]
    while stack:
        node = stack.pop()
        unresolved.extend(_dynamic_dispatch(node))
        params = _param_names(node)
        # function-local imports (`import tortoise.sdk as s` inside the body)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Import):
                for alias in sub.names:
                    if alias.name == "tortoise.sdk":
                        module_aliases.add(alias.asname or "sdk")
            if isinstance(sub, ast.ImportFrom) and sub.module == "tortoise":
                for alias in sub.names:
                    if alias.name == "sdk":
                        module_aliases.add(alias.asname or "sdk")
        aliases: set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, (ast.Assign, ast.AnnAssign)):
                value = sub.value
                targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                if value is not None and _is_sdk_factory(value):
                    for t in targets:
                        if isinstance(t, ast.Tuple):
                            for elt in t.elts:
                                key = _recv_key(elt)
                                if key:
                                    aliases.add(key)
                        else:
                            key = _recv_key(t)
                            if key:
                                aliases.add(key)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute):
                receiver = sub.value
                key = _recv_key(receiver)
                if _is_sdk_factory(receiver) or (key is not None and key in aliases):
                    ops.add(sub.attr)
                elif key is not None and key in params and sub.attr in sdk_methods:
                    # an SDK handle passed into a helper: `_do(_get_org_sdk())`
                    ops.add(sub.attr)
                elif key in module_aliases and sub.attr in sdk_methods:
                    # `import tortoise.sdk as s; s.create_point(...)`
                    ops.add(sub.attr)
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                callee_name = sub.func.id
                if callee_name in sdk_methods and callee_name not in funcs:
                    # `from tortoise.sdk import create_point; create_point(...)`
                    ops.add(callee_name)
                callee = func_alias.get(callee_name, callee_name)
                if callee in funcs and callee not in seen:
                    seen.add(callee)
                    stack.append(funcs[callee])
    # Private (`_`-prefixed) attributes are kept: a directly-reached private
    # mutator (e.g. `_get_org_sdk()._graph_create`) is a hidden write.  The
    # binding guard filters `_`-internals itself.
    return HandlerOperations(frozenset(ops), tuple(unresolved))


def handler_operations(tool_name: str, source: str | None = None) -> HandlerOperations:
    return _handler_operations_cached(tool_name, source)


def all_handler_operations(source: str | None = None) -> dict[str, HandlerOperations]:
    # The SERVED set (#3883): a retired name is still resolvable and callable by name,
    # so a guard that reads the live list alone leaves a retired entry's handler
    # unchecked. `served_registry()` is live + retired.
    return {e.name: handler_operations(e.name, source) for e in served_registry()}


# ── Wrap-site analysis ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class WrapSites:
    # (method, lineno) -> has abuse_weight
    sites: tuple[tuple[str, int, bool], ...]
    unresolved: tuple[str, ...]


@lru_cache(maxsize=8)
def _wrap_sites_cached(source: str | None) -> WrapSites:
    tree = _mcp_tree(source)
    sites: list[tuple[str, int, bool]] = []
    unresolved: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_quota_gated"):
            continue
        if not node.args:
            unresolved.append(f"line {node.lineno}: _quota_gated with no positional arg")
            continue
        first = node.args[0]
        method: str | None = None
        if isinstance(first, ast.Attribute):
            if _is_sdk_factory(first.value):
                method = first.attr
            elif isinstance(first.value, ast.Name):
                method = first.attr  # aliased sdk handle
        if method is None:
            unresolved.append(f"line {node.lineno}: _quota_gated(<unresolvable>)")
            continue
        has_weight = any(k.arg == "abuse_weight" for k in node.keywords)
        sites.append((method, node.lineno, has_weight))
    return WrapSites(tuple(sites), tuple(unresolved))


def quota_gated_wrap_sites(source: str | None = None) -> WrapSites:
    return _wrap_sites_cached(source)


# ── Registry helpers ────────────────────────────────────────────────────────


def registry_entries_by_method() -> dict[str, list]:
    # Served set (#3883) — see all_handler_operations().
    out: dict[str, list] = {}
    for entry in served_registry():
        if entry.sdk_method:
            out.setdefault(entry.sdk_method, []).append(entry)
    return out


def tools_reaching(operation: str, source: str | None = None) -> set[str]:
    """Served tool names whose handler reaches `operation` (retired included, #3883)."""
    return {
        e.name for e in served_registry()
        if operation in handler_operations(e.name, source).operations
    }


@lru_cache(maxsize=8)
def _self_guard_cached(tool_name: str, source: str | None) -> bool:
    """True iff the handler's first COMPOUND statement is the HTTP guard — simple
    statements (assignments) may precede it.

    An `http_policy=False` tool is still callable by name over HTTP (only
    `tools/list` is filtered), so it must reject HTTP calls itself. Production
    uses a leading `if _transport_mode.get() == "http": return
    _http_excluded_error()`. The test must be a POSITIVE transport-is-http check
    (`_transport... == "http"` or `*_transport*http*()`), so a negated,
    conjunctive or dead guard does not count.
    """
    tree = _mcp_tree(source)
    # module-level only: a nested stub is NOT a real HTTP check
    funcs = _module_level_funcs(tree)
    start = funcs.get(tool_name)
    if start is None:
        return False
    body = [s for s in getattr(start, "body", [])
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]
    # Find the leading HTTP `If` guard, allowing only simple (non-compound)
    # statements before it — a benign assignment must not cause a false-red,
    # while a nested/dead guard (a compound first statement, or a test that
    # does not reference the transport signal) is still rejected.
    guard = None
    for stmt in body:
        if isinstance(stmt, ast.If):
            guard = stmt
            break
        if isinstance(stmt, (ast.If, ast.For, ast.While, ast.Try, ast.With,
                             ast.Return, ast.Raise, ast.AsyncFor, ast.AsyncWith)):
            return False
    if guard is None or not _positive_http_test(guard.test, funcs):
        return False
    return _returns_directly_guards(guard.body, funcs)


def _positive_http_test(test: ast.AST, funcs: dict[str, ast.AST]) -> bool:
    """A POSITIVE check that the transport IS http — an inverted
    (`if not _transport...`) or conjunctive guard must NOT count."""
    if isinstance(test, (ast.UnaryOp, ast.BoolOp)):
        return False
    if isinstance(test, ast.Compare):
        left = ast.unparse(test.left)
        return "_transport" in left and any(
            isinstance(c, ast.Constant) and c.value == "http" for c in test.comparators)
    if isinstance(test, ast.Call):
        name = ast.unparse(test.func)
        if "transport" in name and "http" in name:
            # must be a MODULE-LEVEL callee — a nested stub returning False is
            # not a real HTTP check.
            return isinstance(test.func, ast.Name) and test.func.id in funcs
        return False
    return False


def _returns_directly_guards(body: list, funcs: dict, _depth: int = 0) -> bool:
    """True if `body` directly returns `_http_excluded_error()` (possibly via a
    module-level helper that returns it)."""
    if _depth > 4:
        return False
    for stmt in body:
        if isinstance(stmt, ast.Return) and stmt.value is not None:
            value = stmt.value
            if isinstance(value, ast.Call):
                callee = getattr(value.func, "id", None)
                if callee == "_http_excluded_error":
                    return True
                helper = funcs.get(callee) if callee else None
                if helper is not None and _returns_directly_guards(
                        getattr(helper, "body", []), funcs, _depth + 1):
                    return True
    return False


def handler_self_guards(tool_name: str, source: str | None = None) -> bool:
    """True if the handler rejects HTTP calls (an HTTP-excluded tool is still
    callable by name; only `tools/list` is filtered)."""
    return _self_guard_cached(tool_name, source)


# ── Guard predicates ────────────────────────────────────────────────────────
# Each returns a list of human-readable violations; the real tests assert the
# list is empty, and the falsifiability tests feed a synthetic input and assert
# it is NOT empty.  Pure functions — no global registry state — so a synthetic
# entry list can be evaluated.


def privileged_exposure_violations(entries, mcp_src: str | None = None) -> list[str]:
    """Operator-only / filesystem operations must be HTTP-excluded, and an
    HTTP-excluded tool must self-guard (it is still callable by name)."""
    by_method: dict[str, list] = {}
    for e in entries:
        if e.sdk_method:
            by_method.setdefault(e.sdk_method, []).append(e)
    operator_only = (sdk_filesystem_methods() | sdk_operator_only_mutators()
                     | set(HTTP_EXCLUDED_SDK_METHODS))
    out: list[str] = []
    for e in entries:
        reached = handler_operations(e.name, mcp_src).operations & operator_only
        declares = e.sdk_method in operator_only
        if (declares or reached) and e.http_policy:
            out.append(
                f"{e.name}: binds/reaches operator-only or filesystem operation "
                f"{sorted(reached or {e.sdk_method})} but is HTTP-exposed")
        if (declares or reached) and e.http_policy is False \
                and not handler_self_guards(e.name, mcp_src):
            out.append(
                f"{e.name}: HTTP-excluded but its handler does not "
                f"self-guard (_http_excluded_error) — callable by name over HTTP")
    return out


def write_classification_violations(entries, mcp_src: str | None = None) -> list[str]:
    """Every handler-reached graph mutation must be write-classified (or the
    carrying tool must be a self-guarding HTTP-excluded tool), and every
    writer-annotated tool must be in WRITE_TOOL_NAMES."""
    import tortoise.mcp_server as _ms
    mutators = sdk_graph_mutators()
    by_method: dict[str, list] = {}
    for e in entries:
        if e.sdk_method:
            by_method.setdefault(e.sdk_method, []).append(e)
    out: list[str] = []
    for e in entries:
        reached_writes = (
            handler_operations(e.name, mcp_src).operations & mutators
        ) - set(READ_THROUGH_WRITE_METHODS)
        # 2a-prime (#4122 review): the RUNG ITSELF must be honest. An HTTP-excluded
        # entry that self-guards is safe from the SURFACE, but a `read`/`maintenance`
        # tier on a handler that reaches a graph mutation is exactly the #4122
        # defect, and the self-guard branch below used to excuse the tier along with
        # the surface — leaving four destructive rows (`dream`, `backfill_v25`,
        # `index_files`, `ingest_corpus`) unpinned if a later lane demoted one.
        # `maintenance` is exempt only for its declared derived-value refresh, which
        # is what `READ_THROUGH_WRITE_METHODS` subtracts above.
        if reached_writes and e.risk in ("read", MAINTENANCE_TIER):
            out.append(
                f"{e.name}: risk={e.risk!r} but its handler reaches "
                f"write(s) {sorted(reached_writes)} (#4122: only `maintenance` may "
                f"refresh, and only the operations READ_THROUGH_WRITE_METHODS names)")
        # 2a-double-prime (#9576): a mutation that lives OUTSIDE the sdk.py boundary
        # is invisible to `sdk_graph_mutators()`, so `reached_writes` above is empty
        # and NOTHING else in this function can see the tool deleting rows — the
        # surface reports clean (#9576's measurement). An entry on the READING side
        # that reaches one of those operations must therefore be DECLARED, with its
        # reason, in `RETENTION_CARVEOUTS`. Without this arm the ledger was a
        # comment: a new read-classified tool purging through another module was
        # caught by nothing.
        #
        # The predicate is the RISK TIER, not the hint (#4122 + #9576 review round
        # 3), and it is deliberately the SAME WIDTH as the sibling arm above. Both
        # reading tiers must be covered, and a hint-keyed predicate misses one of
        # them: `maintenance` derives `readOnlyHint: false` (it refreshes stored
        # state on purpose) while remaining callable by a `graphs:read` key, so
        # `readOnlyHint is True` would let a maintenance-tier purger through
        # silently — and `readOnlyHint is not False` would then also catch every
        # writer, which is the other arm's job. `read | maintenance` is exactly the
        # set of tiers a read-only key can reach (`writes` is derived only for
        # `WRITE_RISK_TIERS`).
        out_of_boundary = (
            handler_operations(e.name, mcp_src).operations
            & set(OUT_OF_BOUNDARY_MUTATORS)
        )
        reading_tier = e.risk in ("read", MAINTENANCE_TIER)
        if out_of_boundary and reading_tier and e.name not in RETENTION_CARVEOUTS:
            out.append(
                f"{e.name}: risk={e.risk!r} but its handler reaches "
                f"out-of-boundary mutation(s) {sorted(out_of_boundary)} — declare it "
                f"in RETENTION_CARVEOUTS with the reason, or take it off the reading "
                f"tiers (#9576)")
        if reached_writes:
            if e.http_policy:
                if e.annotations is None or e.annotations.read_only_hint is not False:
                    out.append(
                        f"{e.name}: read-only annotation but handler reaches "
                        f"write(s) {sorted(reached_writes)}")
                if e.name not in _ms.WRITE_TOOL_NAMES:
                    out.append(f"{e.name}: reaches a write but not in WRITE_TOOL_NAMES")
            elif not handler_self_guards(e.name, mcp_src):
                out.append(
                    f"{e.name}: HTTP-excluded writer whose handler does not self-guard")
        # 2b — a tool that is NOT a pure read must be write-classified, be a
        # declared `maintenance` tool, or self-guard as an HTTP-excluded tool.
        # The self-guard branch is deliberate and stays (#4474's issue comment
        # pins it; `test_T1_exempted_tool_without_self_guard_fails` exercises
        # it): an HTTP-excluded graph writer must self-guard. The `maintenance`
        # branch is #4122's third state — the tool refreshes stored state and so
        # correctly drops `readOnlyHint`, yet a `graphs:read` key must still be
        # able to call it — so it is legitimate for such an entry to sit OUTSIDE
        # WRITE_TOOL_NAMES. Without that branch this arm would red on every
        # read-through tool, and the only ways to green would be to re-declare
        # the false read hint or to take the tool away from read keys.
        writer_annotated = (
            e.annotations is not None and e.annotations.read_only_hint is False
        )
        if writer_annotated and e.name not in _ms.WRITE_TOOL_NAMES and not (
                e.risk == MAINTENANCE_TIER
                or (e.http_policy is False and handler_self_guards(e.name, mcp_src))):
            out.append(
                f"{e.name}: writer-annotated but not in WRITE_TOOL_NAMES "
                f"and not a declared maintenance / self-guarding HTTP-excluded tool")
        # 2c — empty sdk_method must be declared
        if not e.sdk_method and e.name not in (NON_SDK_WRITER_TOOLS | NON_SDK_READ_TOOLS):
            out.append(f"{e.name}: empty sdk_method but not declared non-SDK")
    # non-SDK writer operations must be bound to a writer tool in WRITE_TOOL_NAMES.
    # TWO arms, deliberately.  The TOOL-NAME arm (NON_SDK_WRITER_BINDINGS) is what
    # survives the #4035 declaration blanking; the OP-KEYED arm below still fires
    # for any OTHER entry that *declares* a non-SDK writer op — the name-keyed arm
    # alone checked one named tool and let a second read-annotated declarer pass
    # both this function and the resolution exemption (#4035 review).
    by_name = {e.name: e for e in entries}
    for operation, tool_name in sorted(NON_SDK_WRITER_BINDINGS.items()):
        e = by_name.get(tool_name)
        if e is None:
            # liveness (the bound tool exists) is asserted by
            # declared_set_violations against the SERVED set; here `entries`
            # may be a synthetic subset, so a missing tool is skipped.
            continue
        if e.name not in _ms.WRITE_TOOL_NAMES or (
                e.annotations is None or e.annotations.read_only_hint is not False):
            out.append(
                f"{e.name}: non-SDK writer operation {operation!r} not "
                f"writer-classified in WRITE_TOOL_NAMES")
    for operation in sorted(NON_SDK_WRITER_OPERATIONS):
        for e in by_method.get(operation, []):
            if e.name not in _ms.WRITE_TOOL_NAMES or (
                    e.annotations is None or e.annotations.read_only_hint is not False):
                out.append(
                    f"{e.name}: non-SDK writer operation {operation!r} not "
                    f"writer-classified in WRITE_TOOL_NAMES")
    return out


def binding_resolution_violations(entries, mcp_src: str | None = None) -> list[str]:
    """Every declared sdk_method resolves AND IS REACHED, every entry has a
    handler, and no handler hides a call behind dynamic dispatch.

    Resolution alone is not enough (#4337): a name that exists on ``TortoiseSDK``
    can still be a name the handler never calls.  Declaring a method is a claim
    about what a tool does; reaching it is the fact.
    """
    methods = sdk_method_names()
    funcs = set(_module_level_funcs(_mcp_tree(mcp_src)))
    out: list[str] = []
    for e in entries:
        if e.sdk_method and e.sdk_method not in methods and \
                e.sdk_method not in DANGLING_SDK_DECLARATIONS and \
                e.sdk_method not in NON_SDK_WRITER_OPERATIONS:
            out.append(f"{e.name}: sdk_method {e.sdk_method!r} does not resolve")
        if e.name not in funcs:
            out.append(f"{e.name}: no module-level handler (register_all skips it)")
        for site in handler_operations(e.name, mcp_src).unresolved:
            out.append(f"{e.name}: {site}")
    # The declared binding must be REACHED, not merely resolvable (#4337).
    # Independent of the resolution arm above, and exact in both directions.
    for e in entries:
        # A LEDGERED entry is checked even when its declaration does not resolve:
        # otherwise a ledgered binding that drifts to an already-exempt dangling
        # name (or to empty) would be skipped here and pass the liveness arm too,
        # leaving a stale entry green — the exact case this ledger exists to close.
        recorded = DECLARED_BINDING_DIVERGENCES.get(e.name)
        if recorded is None and (not e.sdk_method or e.sdk_method not in methods):
            continue
        # TWO sets, deliberately.  PRESENCE of the declared method is asked of the
        # RAW reach set (a declared private SDK method is still a real binding —
        # filtering first would report it unreached and could never clear its
        # ledger entry).  The ledger's DESTINATION comparison uses the PUBLIC set,
        # because a private helper call (`_get_proj`) is not a binding claim: the
        # filter is load-bearing for `tortoise_traverse` (raw `{_get_proj}` vs
        # public `{}`) and a no-op for `tortoise_operator_action`.
        reached = frozenset(handler_operations(e.name, mcp_src).operations)
        public_reached = frozenset(x for x in reached if not x.startswith("_"))
        if e.name not in funcs:
            # no handler at all — the first arm reports that; asserting a missing
            # handler "never reaches" its declaration is noise, not a finding.
            continue
        if recorded is None:
            if e.sdk_method in reached:
                continue
            out.append(
                f"{e.name}: declares sdk_method {e.sdk_method!r} that its handler never "
                f"reaches (reaches: {sorted(public_reached) or 'nothing public'}) — #4337")
            continue
        # Ledgered: the ledger must still describe THIS divergence exactly.
        if e.sdk_method in reached:
            out.append(
                f"{e.name}: listed in DECLARED_BINDING_DIVERGENCES but its handler "
                f"now reaches {e.sdk_method!r} — delete the ledger entry")
        elif e.sdk_method != recorded.declared or public_reached != recorded.reached:
            out.append(
                f"{e.name}: DECLARED_BINDING_DIVERGENCES records declared="
                f"{recorded.declared!r} reached={sorted(recorded.reached)} but it is now "
                f"declared={e.sdk_method!r} reached={sorted(public_reached)} "
                f"— update the entry")
    # every guard-relevant operation a handler reaches must be bound to a tool
    guard_relevant = (sdk_graph_mutators() | sdk_operator_only_mutators()
                      | sdk_filesystem_methods())
    bound = {e.sdk_method for e in entries if e.sdk_method}
    for e in entries:
        for op in handler_operations(e.name, mcp_src).operations:
            if op.startswith("_"):
                continue
            if op in guard_relevant and op not in bound and \
                    op not in NON_SDK_WRITER_OPERATIONS:
                out.append(
                    f"{e.name}: reaches guard-relevant {op!r} with no tool binding")
    for op in sorted(UNBOUND_READ_OPERATIONS):
        if op in bound:
            out.append(f"{op}: declared an unbound read but is bound to a tool")
        if op in guard_relevant:
            out.append(f"{op}: declared an unbound read but is a write/privileged op")
    return out


def exemption_set_violations(entries) -> list[str]:
    """An entry's MCP hints and its declared `risk` tier must be one statement,
    over the whole served set — the drift guard #4122's ruling demands.

    Two independent statements are checked, because the tier model has THREE
    hint/permission states, not two (`read`, `maintenance`, and the writing
    tiers):

    1. `readOnlyHint` must be True exactly for `risk == "read"`.  A
       `readOnlyHint: true` on a tool that is not a pure read is the #4122
       defect: clients auto-approve on that hint, so a wrong one changes client
       approval behaviour with no visible description change.
    2. `writes` (needs `graphs:write`) must be True exactly for the writing
       tiers `write|destructive|admin`.  A writer served as a read is the #4170
       defect; a read served as a writer is the #4474 defect.

    `maintenance` is the state that used to be unrepresentable — `readOnlyHint:
    false` (correctly, it does refresh stored state) while `writes` is False
    (correctly, a `graphs:read` key may call it) — and it is why this is no
    longer the single `annotated_write == bool(writes)` equality it was.

    History: this replaced a hard-coded name list (`NON_HTTP_WRITER_TOOLS`) in
    #4474 with the property that list approximated. Both directions still fail
    loudly — pinned by the rogue probes in `test_exemption_set_is_exact`.

    Note this is the HINT half, not the handler half: a handler that reaches a
    graph mutation is caught by `write_classification_violations`.
    """
    out: list[str] = []
    for e in entries:
        if e.annotations is None:
            continue
        read_hint = e.annotations.read_only_hint is True
        if read_hint != (e.risk == "read"):
            out.append(
                f"{e.name}: readOnlyHint disagrees with the risk tier — "
                f"risk={e.risk!r}, readOnlyHint={e.annotations.read_only_hint} "
                f"(#4122: only risk='read' may claim readOnlyHint)")
        if bool(e.writes) != (e.risk in WRITE_RISK_TIERS):
            out.append(
                f"{e.name}: `writes` disagrees with the risk tier — "
                f"risk={e.risk!r}, writes={e.writes} "
                f"(#4122: writes is derived, writing tiers are "
                f"{sorted(WRITE_RISK_TIERS)})")
    return out


def declared_set_violations(entries, sdk_src: str | None = None) -> list[str]:
    """Every declared set is live + exact: a stale entry fails loudly.

    Without this, renaming a declared operation (`dream`, `upsert_tenant_manifest`,
    an `INTERNAL_PATH_READERS` member) silently drops it from its check — the same
    name-goes-stale vacuity #4113 exists to remove.
    """
    methods = sdk_method_names(sdk_src)
    by_method: dict[str, list] = {}
    for e in entries:
        if e.sdk_method:
            by_method.setdefault(e.sdk_method, []).append(e)
    out: list[str] = []
    for op in sorted(HTTP_EXCLUDED_SDK_METHODS):
        if op not in methods:
            out.append(f"HTTP_EXCLUDED_SDK_METHODS entry {op!r} does not resolve")
        bound = by_method.get(op, [])
        if not bound:
            out.append(f"HTTP_EXCLUDED_SDK_METHODS entry {op!r} has no tool binding")
        for e in bound:
            if e.http_policy:
                out.append(f"{e.name}: declared HTTP-excluded operation {op!r} is HTTP-exposed")
    by_name = {e.name: e for e in entries}
    for op in sorted(NON_SDK_WRITER_OPERATIONS):
        bound_tool = NON_SDK_WRITER_BINDINGS.get(op)
        if bound_tool is None or bound_tool not in by_name:
            out.append(f"NON_SDK_WRITER_OPERATIONS entry {op!r} has no tool binding")
    for op in sorted(NON_SDK_READ_OPERATIONS):
        bound_tool = NON_SDK_READ_BINDINGS.get(op)
        if bound_tool is None or bound_tool not in by_name:
            out.append(f"NON_SDK_READ_OPERATIONS entry {op!r} has no tool binding")
    for op in sorted(READ_THROUGH_WRITE_METHODS):
        if op not in methods and op not in NON_SDK_WRITER_OPERATIONS \
                and op not in NON_SDK_READ_OPERATIONS \
                and op not in DANGLING_SDK_DECLARATIONS:
            out.append(f"READ_THROUGH_WRITE_METHODS entry {op!r} does not resolve")
        for e in by_method.get(op, []):
            if not e.http_policy or e.annotations is None \
                    or e.risk != MAINTENANCE_TIER:
                out.append(
                    f"{e.name}: READ_THROUGH_WRITE_METHODS entry {op!r} bound to a "
                    f"non-maintenance HTTP tool — a read-through write must declare "
                    f"risk={MAINTENANCE_TIER!r} (#4122), not {e.risk!r}")
        # #4035 split: a read-through op carried by a handler-served tool has no
        # `sdk_method` declaration left for the `by_method` loop above to key on,
        # so it becomes UNREACHABLE and the read-classification property stops
        # being checked at all.  Assert it per TOOL NAME as well — the same repair
        # NON_SDK_WRITER_BINDINGS already carries for the writer half.  This is an
        # ADDITIONAL arm, never a replacement: the op-keyed loop still covers every
        # entry that does declare the op (compute_confidence / get_confidence).
        bound_tool = NON_SDK_READ_BINDINGS.get(op)
        if bound_tool is None:
            continue
        e = by_name.get(bound_tool)
        if e is None:
            continue  # liveness ('has no tool binding') is asserted above
        if not e.http_policy or e.annotations is None \
                or e.risk != MAINTENANCE_TIER:
            out.append(
                f"{bound_tool}: READ_THROUGH_WRITE_METHODS entry {op!r} bound to a "
                f"non-maintenance HTTP tool — must declare "
                f"risk={MAINTENANCE_TIER!r} (#4122), not {e.risk!r}")
    for op in sorted(INTERNAL_PATH_READERS):
        if op not in methods:
            out.append(f"INTERNAL_PATH_READERS entry {op!r} does not resolve")
    # RETENTION_CARVEOUTS and OUT_OF_BOUNDARY_MUTATORS are LIVE (#9576): a carved-out
    # tool that no longer exists, has moved to a WRITING tier, or no longer reaches
    # the operation it was carved out for is a record that stopped describing the
    # code, and it must be deleted deliberately rather than left to read as a
    # standing decision. (⚠️ NOT "no longer claims the read hint": a `maintenance`
    # move drops the hint and KEEPS the carve-out — see the arm below.)
    #
    # ⚠️ SUBSET SEMANTICS: `entries` may be a synthetic subset (`without_dream` and
    # `without` in `tests/test_tool_registry.py` pass "served set minus one tool"),
    # so an absent tool proves NOTHING on its own — the file's own
    # `NON_SDK_WRITER_BINDINGS` idiom is to skip a missing tool rather than report
    # it. Reporting on absence would make a future probe aimed at
    # `tortoise_events_poll` emit `delete the carve-out (#9576)` — i.e. delete the
    # decision record — which is the opposite of this ledger's purpose. Liveness is therefore decided against
    # the SERVED set, not against whatever subset the caller handed in: an entry that
    # is missing here but present there is a filtered call, not a dead declaration.
    served_names = {e.name for e in served_registry()}
    for op in sorted(OUT_OF_BOUNDARY_MUTATORS):
        if op not in methods:
            out.append(
                f"OUT_OF_BOUNDARY_MUTATORS entry {op!r} does not resolve to an SDK "
                f"method — delete the declaration (#9576)")
    for name, reason in sorted(RETENTION_CARVEOUTS.items()):
        if not reason.strip():
            out.append(
                f"{name}: RETENTION_CARVEOUTS entry carries no reason — the recorded "
                f"decision is the point (#9576)")
        e = by_name.get(name)
        if e is None:
            if name in served_names:
                continue  # synthetic subset — not a liveness signal (see above)
            out.append(
                f"RETENTION_CARVEOUTS entry {name!r} names no served tool — "
                f"delete the carve-out (#9576)")
            continue
        # ⚠️ The carve-out is invalidated by a WRITING tier, NOT by any non-`read`
        # tier (review round 7): this arm and the retention arm must be satisfiable
        # together. The retention arm demands a declaration for every READING tier
        # (`read | maintenance`) that reaches the purge, so refusing a declaration on
        # a `maintenance` entry made that the one state with no green — the
        # prescribed "delete the carve-out" immediately tripped "declare it". A
        # re-tier off `read` is NOT silently allowed by this: the ruling is pinned by
        # `test_the_read_classification_this_issue_asked_about`, which reds on any
        # re-tier and names #9576/#4122. The ledger's own job is only to stop a
        # WRITER inheriting a reading-tier deletion record.
        if bool(getattr(e, "writes", False)):
            out.append(
                f"{name}: RETENTION_CARVEOUTS records a reading-tier carve-out for "
                f"retention housekeeping, but the entry is now a WRITING tier "
                f"risk={getattr(e, 'risk', None)!r} — delete the carve-out entry "
                f"(#9576)")
        # ⚠️ RECORDED BOUND (review P3, deliberate): the carve-out is keyed on the
        # TOOL, not the `(tool, mutation)` pair, and this arm asks only for a
        # NON-EMPTY reach — so if the poll ever reached a SECOND declared
        # out-of-boundary mutation it would stay green and the reason's named pair
        # would drift out of date. That is inside the disclosed scope (the arm
        # enforces the DECLARATION, not the discovery, `docs/retention-and-deletion.md`)
        # — re-read the reason when the reach widens, and prefer a `(tool, op)` key
        # here if a second reach ever appears.
        reached = (handler_operations(name).operations
                   & set(OUT_OF_BOUNDARY_MUTATORS))
        if not reached:
            out.append(
                f"{name}: RETENTION_CARVEOUTS entry no longer reaches "
                f"{sorted(OUT_OF_BOUNDARY_MUTATORS)} — the carve-out is stale, delete "
                f"it (#9576)")
    # DECLARED_BINDING_DIVERGENCES liveness (#4337).  The divergence arm iterates
    # the ENTRIES, so a ledger key whose registry entry was removed or renamed is
    # never visited and would persist unexamined.  This function is the home for
    # declared-set liveness, and the ledger arm follows the SAME subset semantics
    # the binding arms here already have: the ledger is compared against whatever
    # `entries` it is handed, so a caller passing a filtered registry sees the
    # same treatment for the ledger as for any other declared set.  (Not every arm
    # below is subset-sensitive — `INTERNAL_PATH_READERS` checks only resolution —
    # but `READ_THROUGH_WRITE_METHODS` asks for a tool binding in BOTH the
    # `by_method` and the `NON_SDK_READ_BINDINGS` arms, so it is subset-sensitive
    # too, and a filtered caller is expected to know it passed a filtered set.)
    # The divergence arm cannot host
    # this check: it is also called on probe SUBSETS, where the real ledger keys
    # are legitimately absent.
    known = {e.name for e in entries}
    for name in sorted(set(DECLARED_BINDING_DIVERGENCES) - known):
        out.append(
            f"DECLARED_BINDING_DIVERGENCES entry {name!r} has no registry entry "
            f"— delete the ledger entry")
    return out


def wrap_site_violations(mcp_src: str | None = None) -> list[str]:
    """Every _quota_gated site resolves; the weight partition is exact; every
    wrapped method is bound to a tool."""
    sites = quota_gated_wrap_sites(mcp_src)
    by_method = registry_entries_by_method()
    out: list[str] = list(sites.unresolved)
    for method, lineno, has_weight in sites.sites:
        if (method in WEIGHT_BEARING_METHODS) != has_weight:
            out.append(f"_quota_gated({method})@{lineno}: abuse_weight={has_weight}")
    wrapped = {s[0] for s in sites.sites}
    for method in sorted(wrapped):
        if method in by_method:
            continue
        alias = SDK_SEAM_ALIASES.get(method)
        if alias is not None and alias in by_method:
            continue  # a still-served door wrapping the SDK's private seam (#11609)
        out.append(f"wrap site for {method!r} has no registry binding")
    return out


@lru_cache(maxsize=8)
def _reach_index(source: str | None) -> dict[str, frozenset[str]]:
    """tool name -> the operations its handler reaches, for the served set.

    Cached because building it is one AST pass PER TOOL (~9 s over 112 entries), and
    `write_surface_map_violations` is called with several candidate maps by the same test.
    """
    return {
        entry.name: frozenset(handler_operations(entry.name, source).operations)
        for entry in served_registry()
    }


def write_surface_map_violations(method_to_tool: dict[str, str] | None = None,
                                 entries=None, mcp_src: str | None = None) -> list[str]:
    """The declared write-surface map is live BOTH ways: every wrap site is
    mapped (forward), every mapped method still has a wrap site (the inverse),
    every mapped name resolves, and every wrap site's tool is write-classified.
    A stale entry fails LOUDLY — never silently stops being checked."""
    import tortoise.mcp_server as _ms

    mapping = DECLARED_WRITE_SURFACE_MAP if method_to_tool is None else method_to_tool
    # Served set (#3883): the default must cover retired entries too, or a retired
    # write tool's binding silently stops being checked.
    entries = list(entries) if entries is not None else list(served_registry())
    wrapped = {m for m, _, _ in quota_gated_wrap_sites(mcp_src).sites}
    out: list[str] = []
    forward = wrapped - set(mapping)
    if forward:
        out.append(f"unmapped _quota_gated wrap sites: {sorted(forward)}")
    inverse = set(mapping) - wrapped
    if inverse:
        out.append(f"declared write methods with no wrap site (stale map): {sorted(inverse)}")
    live = {e.name for e in entries}
    dead = set(mapping.values()) - live
    if dead:
        out.append(f"write-surface map names non-existent tools (update the map): {sorted(dead)}")
    # ⛔ THE VALUE IS GRADED, not just the key (`#14249` review P2-1). `live` and
    # `WRITE_TOOL_NAMES` only prove the mapped name EXISTS and is write-classified — so
    # pointing a method at any live write tool left this gate GREEN, while the entry's own
    # comment claimed the pair is what makes the wrap site checkable. Measured before this
    # arm existed: `"link_entities": "tortoise_create_point"` passed every clause here.
    #
    # The association is the SOURCE's own: the mapped TOOL's handler must reach the mapped
    # method. ⛔ NOT `entry.sdk_method == m` — six of the 28 entries map a method their tool
    # does not DECLARE (`_annotate_operator` -> `tortoise_operator_action`,
    # `_index_directory` -> `tortoise_index_files`), so an sdk_method arm would red six
    # correct rows (measured). ⛔ AND NOT "the module-level function enclosing this wrap
    # site" — one method has wrap sites in SEVERAL tools (`update_knowledge` sits in
    # `tortoise_update_point`/`tortoise_update`/`tortoise_update_entity`) and the map records
    # one canonical tool, so that rule reds four correct rows (measured).
    #
    # ⛔ AND THE INDEX IS BUILT ONCE AND CACHED. Reaching per entry re-parses
    # `mcp_server.py` 28 times and measurably blew this gate's 300 s pytest timeout
    # (`test_guard4_rename_simulation_fails_loudly`: 308 s, `#14249` review P2-1's first
    # attempt). One pass over the served registry is 8.9 s measured, paid once per process.
    reach = _reach_index(mcp_src)
    wrong_door = {m: t for m, t in mapping.items()
                  if t in live and m not in reach.get(t, frozenset())}
    if wrong_door:
        out.append("write-surface map pairs a method with a tool whose handler never "
                   f"reaches it (wrong door): {sorted(wrong_door.items())}")
    missing = {mapping[m] for m in (wrapped & set(mapping))} - _ms.WRITE_TOOL_NAMES
    if missing:
        out.append(f"write tools missing from WRITE_TOOL_NAMES: {sorted(missing)}")
    return out
