"""Canonical tool registry — single source of truth for all Tortoise operations.

One ToolDefinition per SDK operation. Both MCP and REST surfaces derive their
registrations from this registry. HTTP_ALLOWED is derived — zero manual sync.

⛔ SURFACE APPROVAL MANDATE (#4282, owner ruling)
    This registry IS the MCP tool surface. You may NOT add, remove, or rename an
    entry without human approval. The surface is the contract every agent and
    customer integration is built on, so changing it materially affects customer
    outcomes. GET APPROVAL FROM DANIEL FIRST — repo `AGENTS.md` → "USER QUESTIONS"
    / "DECISION RELAY" — and record it in `docs/product/canonical-mcp-tools.md`
    before the PR; the next `tools/surface_manifest.py cut` copies it into
    `config/surface-manifest.yml` (the manifest is a committed snapshot, never a live
    reader). The full procedure is in
    `CONTRIBUTING.md` ("The MCP tool surface and public SDK methods cannot grow by
    accident").

    `tools/surface-guard.py` is a DRIFT control, NOT an approval gate: an expansion
    that updates this registry and `config/surface-manifest.yml` consistently
    PASSES it. It cannot tell an approved addition from an unapproved one —
    Daniel's review is what carries the approval.
"""
from __future__ import annotations  # noqa: I001

from dataclasses import dataclass, replace, field  # noqa: F401
from typing import Any, Callable, Optional  # noqa: UP035

from mcp.types import ToolAnnotations

# #14033 / #15521: the caller-facing state-question guidance is owned by the
# recogniser module (`tortoise/state_intent.py`, stdlib-only — so this import cannot
# cycle). The DOOR serves the short pointer; the guidance itself is published from
# `ROUTING_DOC` (see `ROUTING_POINTER`'s own note on why it left the description).
from tortoise.state_intent import (
    INCLUDE_RETRACTED_IS_DEPRECATED_ALIAS,
    ROUTING_POINTER,
    SCOPES,
    SCOPE_ALL,
    SCOPE_CURRENT,
    SCOPE_HISTORY,
)


@dataclass(frozen=True)
class RestSpec:
    """REST route metadata for SDK-backed operations."""
    method: str          # "GET" | "POST" | "DELETE"
    path: str            # "/v1/points" etc.
    request_model: type | None = None  # Pydantic request model
    response_model: type | None = None  # Pydantic response model
    status_code: int = 200


@dataclass(frozen=True)
class ToolDefinition:
    """One entry per SDK-exposed operation."""
    name: str                    # e.g. "tortoise_create_point"
    id: str                      # immutable stable identity — `name` may change; a
                                 # retired id is reserved once a ledger exists (#3883)
    description: str             # Docstring for MCP + OpenAPI
    # ⛔ THE ONE RISK DECLARATION (#4122, owner ruling 2026-10-21). Everything the
    #    caller is allowed to do and every MCP hint is DERIVED from this — see
    #    `RISK_TIERS` below — so a permission and a hint can never drift apart
    #    (they were two independent fields, which is the whole defect #4122 named).
    #
    #    OVERRIDES: NIST SP 800-53 AC-6's read-low / write-high default — a tool is
    #    classified by USER-PERCEIVED RISK, not by whether its handler writes, so a
    #    confined, idempotent, derived-value write is permissioned as read
    #    (`maintenance`).
    risk: str                    # read | maintenance | write | destructive | admin
    http_policy: bool            # True = exposed on HTTP surfaces
    sdk_method: str              # Attribute name on TortoiseSDK, e.g. "create_point"
    handler_override: Optional[Callable] = None  # For raw-Cypher REST ops  # noqa: UP045
    rest_spec: Optional[RestSpec] = None         # For SDK-backed REST ops  # noqa: UP045
    group: str = "memory"        # Curation group (#523): memory|reasoning|graph|sessions|sources|journal|admin|onboarding
    hosted_only: bool = False    # #1935: register ONLY on the hosted surface
                                 # (deployment-gated; no live entry sets it since
                                 # #11609 batch 1 removed `tortoise_pack_install` —
                                 # self-host uses filesystem packs dir + CLI)
    #: Retry safety of the OPERATION — deliberately NOT a risk statement, and so
    #: deliberately not fully derivable from `risk`: `tortoise_create_point` is a
    #: `write` yet idempotent (content-hash dedup), and `maintenance` is idempotent
    #: by default but NOT always (`tortoise_compute_confidence` re-derives from the
    #: value the previous call stored — measured 0.693315 -> 0.693320 on #4122).
    #: `None` → derived from the tier (`_RISK_HINTS`).
    idempotent: Optional[bool] = None  # noqa: UP045
    #: ONLY for a probe/test that must construct a DISAGREEING entry so the drift
    #: guards can be proven to fire. Never set on a registry entry (#4122).
    annotations_override: Optional[ToolAnnotations] = None  # noqa: UP045
    retired_use_instead: Optional[str] = None  # noqa: UP045  # #3883: non-None ONLY
                                 # on a retired entry — the call that replaces this name.
    app_resource_uri: Optional[str] = None  # noqa: UP045  # #15703: FastMCP ui:// app URI

    def __post_init__(self) -> None:
        if self.risk not in RISK_TIERS:
            # A typo'd tier must not silently fall back to "read" — that is the
            # #4170 failure mode (an under-classified writer served as a read).
            raise ValueError(
                f"{self.name}: unknown risk {self.risk!r} — must be one of {RISK_TIERS}")

    @property
    def annotations(self) -> ToolAnnotations:
        """DERIVED MCP hints (#4122) — recomputed on every read, never stored.

        A property rather than a field on purpose: the only way to derive a
        variant of a frozen entry is `dataclasses.replace`, which copies stored
        fields verbatim — so a stored `annotations` would have stayed stale
        after `replace(risk=...)`, exactly the drift class this change closes.
        """
        if self.annotations_override is not None:
            return self.annotations_override
        return annotations_for_risk(self.risk, self.idempotent)

    @property
    def writes(self) -> bool:
        """DERIVED write permission (#4122) — never declared on an entry.

        Read by `mcp_server._enforce_mcp_tool_scope` (a `writes` entry needs
        `graphs:write`) and by `get_write_tool_names()` / `WRITE_TOOL_NAMES`
        (the read-velocity classification set), so it stays a plain attribute
        from their point of view while having exactly ONE source: `risk`."""
        return self.risk in WRITE_RISK_TIERS


# ── Risk tiers (#4122) ────────────────────────────────────────────
#
#   risk: read | maintenance | write | destructive | admin
#      ├─ writes (needs graphs:write) ← write | destructive | admin
#      ├─ readOnlyHint               ← read
#      └─ idempotentHint             ← maintenance (or an explicit `idempotent`)
#
# `maintenance` is a class of its own, following the PostgreSQL MAINTAIN privilege
# (added in **PostgreSQL 17**, not 16: `GRANT MAINTAIN ON <table>` alongside
# SELECT/INSERT/UPDATE/DELETE, plus the `pg_maintain` role). PostgreSQL's own
# answer is to mint a SEPARATE grant; ours cannot — a new scope would be a
# surface change — so we keep the read key and refuse to CLAIM read-only instead.
# A confined refresh that recomputes and stores a DERIVED value is therefore
# neither a plain read nor a caller-authored write — and calling it a
# write (`writes=True`) would break integrations AND stop metering the expensive
# recompute as a read (`maybe_record_mcp_read` skips writers), which is the cost
# lever OWASP API4 asks us to watch. Hence the third tier, and hence the
# `OVERRIDES:` line on the `risk` field above.
#
# The three tools that motivated it (#4122): `tortoise_get_confidence`,
# `tortoise_compute_confidence`, `tortoise_packs_list` — the third was REMOVED with the
# MCP pack tools in #11609 batch 1, so the `maintenance` tier is carried by the two
# confidence tools today (the tier, and #4122's reasoning, are unchanged). They keep
# `graphs:read` and stop claiming `readOnlyHint: true` — the hint is what clients auto-approve
# on. The hint was NOT the only wrong channel: the `tortoise_packs_list`
# `description` kept telling the agent it was "Read-only;" after the hint was
# fixed, and that second string was corrected under #9575 — the two are separate
# artifacts an agent reads before calling, and #4122 only closed the first.
#
# THE TIER AXIS, in one sentence each, so the next lane does not re-litigate a
# row (the split is what `destructiveHint` means to a client):
#   read        — reads only, plus system-owned RETENTION housekeeping on the one
#                 recorded carve-out (`tortoise_events_poll` → `purge_expired`,
#                 declared in `tests/tool_surface_capabilities.py` →
#                 RETENTION_CARVEOUTS so the guard sees it). It stays `read`
#                 because `writes=True` would take a poll away from read keys and
#                 `maintenance` would drop the read hint on a tool agents poll in a
#                 loop (a confirmation prompt per poll). Reopen #4122 rather than
#                 re-tiering it silently.
#   maintenance — a DERIVED value it owns is refreshed (the trio above, plus a
#                 confined housekeeping pass). Idempotent by default; an entry
#                 overrides `idempotent` where the behaviour differs (both
#                 confidence tools DO re-store on a repeat call).
#   write       — ADDITIVE, and it may also apply THE CALLER'S OWN property to the
#                 row THIS CALL identified (`create_source` sets `credibilityTier`).
#                 It never removes a row, never rewrites a row the caller did not
#                 name, and never stores a value the caller did not supply — a call
#                 that re-applies OUR OWN DEFAULT is `destructive` below. It is a
#                 WRITER either way, so "additive" must not be read as "changes
#                 nothing". `tortoise_onboarding_github_index` is here deliberately:
#                 it starts a background index of the org's GitHub issues/PRs — new
#                 rows from external content, no user-authored row rewritten.
#   destructive — removes, or overwrites in place, stored state that a user
#                 authored (delete family, in-place update family, terminal status
#                 writes, whole-graph rewrites, re-ingest that rewrites an existing
#                 corpus) — `destructiveHint: true`. A tool belongs here whenever a
#                 REPEAT or a WRAPPER call reaches one of these (`mitigate_operator`
#                 updates its mitigation point; `index_sessions` and
#                 `mine_conversations` wrap the corpus re-index), and whenever a bare
#                 repeat call applies values over a node that already exists:
#                 `create_subject` / `create_object` / `create_entity` write the
#                 caller's props ON MATCH (`_persist_extra_props`), so a re-create
#                 re-applies them — the same overwrite basis `tortoise_update` is in
#                 this tier for. The FABRICATED-DEFAULT half of that finding is
#                 FIXED (#9572: a caller who names no `subjectKind`/`objectKind` now
#                 journals none, and the fold supplies `"other"` ON CREATE only), so
#                 the reason these three stay here is the props lane, not the
#                 discriminator. Re-deriving the tier from #4122's axis now that the
#                 clobber is gone is a classification question of its own, deliberately
#                 NOT settled by a bug fix.
#   admin       — changes what the product DOES for the org/graph/install:
#                 provisioning, pack install, credentials, recording/monitoring and
#                 source switches. `destructiveHint: true`.
# Both writing tiers keep `graphs:write`; the split exists only so a client (and
# the per-tool consent UI the ruling defers) can tell "adds" from "replaces".

#: Every legal tier, least to most risk.
RISK_TIERS: tuple[str, ...] = ("read", "maintenance", "write", "destructive", "admin")

#: Tiers that require `graphs:write` — i.e. the meaning of `writes`.
WRITE_RISK_TIERS: frozenset[str] = frozenset({"write", "destructive", "admin"})

#: Tier for a confined, idempotent refresh of a derived value (PostgreSQL MAINTAIN).
MAINTENANCE_TIER = "maintenance"

#: risk → (readOnlyHint, destructiveHint, idempotentHint), the idempotency
#: default being `risk == maintenance` (an entry may override it, see
#: `ToolDefinition.idempotent`). `destructiveHint` is the MCP spec's "may this
#: perform destructive updates, or only additive ones": true for the tiers that
#: remove/overwrite stored data and for org-level admin, false for additive
#: writes — the `write` tier is additive BY DEFINITION, which is what makes it
#: a separate tier from `destructive` at all.
_RISK_HINTS: dict[str, tuple[bool, bool, bool]] = {
    "read":        (True,  False, False),
    "maintenance": (False, False, True),
    "write":       (False, False, False),
    "destructive": (False, True,  False),
    "admin":       (False, True,  False),
}


def annotations_for_risk(risk: str, idempotent: Optional[bool] = None) -> ToolAnnotations:  # noqa: UP045
    """The MCP hints for a tier — the ONLY place they are decided.

    Every hint a client sees comes from here, so `risk` cannot disagree with the
    hints (pinned by `tests/test_tool_risk_tiers.py`). A tier's row is the single
    statement: `idempotent` overrides ONLY the retry-safety element, for the tools
    whose operation is not idempotent despite its tier."""
    read_only, destructive, idem = _RISK_HINTS[risk]
    if idempotent is not None:
        idem = bool(idempotent)
    return ToolAnnotations(readOnlyHint=read_only, destructiveHint=destructive,
                           idempotentHint=idem)


# ── Shorthand annotations (probe/test only — the registry DERIVES its own) ──
# Kept because the capability guards construct deliberately-inconsistent probe
# entries with them (`tests/test_tool_registry.py::_probe`); NO registry entry
# declares annotations any more (#4122), which is why there is no `_idem()` — an
# idempotent write is expressed as `idempotent=True` on its entry.

def _ro() -> ToolAnnotations:
    return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False)


def _rw() -> ToolAnnotations:
    return ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)


# ── Registry Entries ────────────────────────────────────────────
# Maintained in the same order as mcp_server.py for diffability.
# New tools: add one entry here → both surfaces pick it up.
#
# ⛔ AN ENTRY HERE EXPANDS THE AGENT-FACING SURFACE, AND THAT NEEDS EXPLICIT
#    HUMAN APPROVAL (#3863). `tools/surface-guard.py` — CI job `surface-guard`,
#    part of `python-ci-gate` — compares this registry against the frozen
#    baseline in `config/surface-manifest.yml` and fails closed on ANY added
#    tool, removed tool, changed SDK binding, or an exemption that has become
#    reachable.
#
#    To propose an addition: change the registry, run
#    `uv run python tools/surface_manifest.py cut` to fold it into the baseline,
#    run `... render` to regenerate `docs/product/mcp-sdk-surface.md`, and record
#    the owner's approval in `docs/product/canonical-mcp-tools.md` — the next `cut`
#    copies it into the manifest, and the per-row `approval:` is only an audit
#    record, never the gate. A baseline that no longer matches this registry is a
#    red build by design — that red IS the gate. Do not "fix" it by editing the
#    baseline to match; see docs/product/mcp-sdk-surface.md for the curated list.

# The FULL declaration, live and retired together. `TOOL_REGISTRY` (the live,
# advertised surface) and `RETIRED_TOOL_REGISTRY` (the #3883 warning shims) are
# both derived from this at the module bottom — which entries land where is
# decided by `RETIRED_USE_INSTEAD` there, so an entry's retirement is legible in
# one place rather than implied by which list literal it sits in.
_ENTRY_DECLARATIONS: list[ToolDefinition] = [
    # ── Core CRUD ─────────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_create_point",
        id="surface.create_point",
        description="Create a Point node (statement, decision, vision, hypothesis, etc.). "
                    "dedup=True (default) folds onto an existing Point when the content "
                    "matches, but that is not unconditional: dedup=False mints a second "
                    "Point, and a props payload can take the node out of the fold's own "
                    "predicate. The idempotency hint below is per OPERATION; whether a "
                    "given call converges depends on its arguments, and a refused call "
                    "reports the per-call verdict on its own error payload. "
                    "Optional idempotency_key (#13173): a replay with the same key "
                    "returns the original result without minting a duplicate; omitted "
                    "keeps existing behavior. "
                    "Declaring extractedFrom materializes that :Source and links it (#8171); "
                    "a fresh write with no source and no provenance is advised (advisories: "
                    "[{code: no_source, node_id, message}] — advisory only, never a block). "
                    "validTo accepts an ISO-8601 instant (representational variance such as "
                    "'2024-3-1' or '2024/03/01' is normalised silently), or a DECLARED no-date "
                    "value — 'unknown', TBD, TBA, TBC, N/A, NA, -, --, an em dash, or '?' — which "
                    "is stored as the canonical un-datable end (no end plus "
                    "validToPrecision='unknown', reading end_state='unknown') and echoed back as "
                    "valid_to_shaped; None or omitted means the end is OPEN. An impossible "
                    "calendar day, a month outside 01-12, an epoch passed as a string, or prose "
                    "with no recoverable date is REFUSED, naming the fault and the accepted "
                    "forms (#9202).",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="_create_point",
        # #11609: NO `rest_spec` — `POST /v1/points` moved onto
        # `tortoise_create_entity` (the container whose `type='point'` arm
        # absorbs this door). `tortoise_dream` → `tortoise_refresh_confidence`
        # is the same move, and leaving the spec on a RETIRED entry would drop
        # the route from the registry-derived set while the surface still
        # claimed it.
    ),
    # ⛔ `tortoise_query` ARCHIVED in #11609 lane P12 (batch `b12-last-three`).
    # Its two retired pointers (`tortoise_paginated_query`,
    # `tortoise_query_points_by_tag`) now name `tortoise_search_knowledge(mode=…)`
    # directly, which runs the SAME accessors the door bound to
    # (`_paginated_query` / `_query_points_by_tag`), so no caller lands on a name
    # that no longer resolves. Code: `archive/mcp-tools/b12-last-three/
    # tortoise_query.py`; reason: `tools/bridge_table.py` `REMOVED_IN_LAST_THREE`.
    ToolDefinition(
        name="tortoise_paginated_query",
        id="surface.paginated_query",
        description="DEPRECATED (Epic #888) — thin alias for "
                    "tortoise_search_knowledge(mode='full_text', offset=, limit=). "
                    "Kept for one release; will be removed in the next release — migrate now.",
        risk="read",
        http_policy=True,
        sdk_method="_paginated_query",
    ),
    ToolDefinition(
        name="tortoise_check_structure",
        id="surface.check_structure",
        description="Check Gate 0→4 chain integrity (orphans, dangling refs).",
        risk="read",
        http_policy=True,
        sdk_method="_check_structure",
    ),
    ToolDefinition(
        name="tortoise_validate_domain",
        id="surface.validate_domain",
        description="Validate a domain's ontology integrity (issue #405) — advisory, read-only. "
                    "Runs the domain's graph-surface rules (orphan useCase, dangling refs, "
                    "draft hygiene) and returns enriched, actionable violations "
                    "({rule, kind, ref, message, fix}) + drift warnings. Never modifies "
                    "the graph; violations are warnings, not blocks.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'validate_domain\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_summarize_structure",
        id="surface.summarize_structure",
        description="Structure summary — points on the graph across ALL point "
                    "kinds (#2205). Returns {total, operators, gate0_jtbds.."
                    "gate4_requirements, gate_total}: total counts non-operator "
                    "Points of every kind (not just the product-strategy gates), "
                    "operators is reported separately, gate keys stay the "
                    "gate-kind breakdown, gate_total is the gate subtotal.",
        risk="read",
        http_policy=True,
        sdk_method="_summarize_structure",
    ),
    ToolDefinition(
        name="tortoise_audit",
        id="surface.audit",
        description="Audit graph wiring quality — 11 checks: missing sourceKind "
                    "(point-level legacy + Source-level canonical), missing sourceDate, "
                    "superseded points without a CORRECTS edge, live IMPL/NAND edges "
                    "into superseded points, live IMPL/NAND edges into superseded "
                    "Objects (that lane moves no edges, so a survivor there is LOST "
                    "BELIEF — #11826), a superseded Object whose supersededBy name "
                    "resolves to no node, naive-IMPL contradiction heuristic, "
                    "low-confidence operators without a relevance modifier, legacy 'mitigates' "
                    "edges, and inverted validity windows. Returns structured JSON: "
                    "per-check counts (uncapped) + "
                    "capped samples + summary + exit_code (0 clean, 1 issues). "
                    "point_kinds: optional pointKind list to scope the audit.",
        risk="read",
        http_policy=True,
        sdk_method="_audit__svc",
    ),
    ToolDefinition(
        name="tortoise_list_pointkinds",
        id="surface.list_pointkinds",
        description="List all pointKinds present in the graph with counts. What EXISTS.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'pointkinds\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_list_sources",
        id="surface.list_sources",
        description="List all Sources with point counts. Where data came FROM.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'sources\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_list_namespaces",
        id="surface.list_namespaces",
        description="List installed pack namespaces.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'namespaces\'); the handler answers through it
    ),
    # epic #902 A13 (#1051) — batch audit surface
    ToolDefinition(
        name="tortoise_list_batch",
        id="surface.list_batch",
        description="Audit one ingest bundle: the stamped artifacts (Points "
                    "created or adopted via dedup + direct edges) carrying the "
                    "given batch_id. Entities/sources are out of stamp scope; "
                    "editorial supersede artifacts are outside audit. "
                    "Completeness holds across rebuild_all.",
        risk="read",
        http_policy=True,
        sdk_method="_list_batch",
    ),
    ToolDefinition(
        name="tortoise_list_batches",
        id="surface.list_batches",
        description="Batch discovery — the most recent distinct ingest batch_ids "
                    "with their point/direct-edge counts (ordered by newest "
                    "stamp, capped at limit, default 20).",
        risk="read",
        http_policy=True,
        sdk_method="_list_batches",
    ),
    # ⛔ TWO pack tools are REMOVED from the MCP surface (#11609 batch 1, owner ruling
    # comment 6831894340): `tortoise_packs_list` and `tortoise_pack_install` have NO
    # destination in the approved 27-tool target, so they left the product with a record
    # instead of a replacement — `archive/mcp-tools/b1-removed-no-destination/` holds the
    # verbatim `ToolDefinition` + handler, and `TOOL_REGISTRY` no longer serves either name.
    # The CAPABILITY did not leave: `tortoise/pack_state.get_tenant_packs` (behind REST
    # `GET /v1/packs`) and `tortoise/pack_manifest_store.upsert_tenant_manifest` (behind
    # `POST /v1/packs/manifests`) are untouched, and self-host still configures packs via
    # `TORTOISE_PACKS_DIR` + the `tortoise pack` CLI. Only the MCP doors are gone.
    # ── Tags (#215) ───────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_list_tags",
        id="surface.list_tags",
        description="List all Tag names with count of tagged Points. Where tags are USED.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'tags\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_query_points_by_tag",
        id="surface.query_points_by_tag",
        description="DEPRECATED (Epic #888) — the raw-tag equivalent of "
                    "tortoise_search_knowledge(mode='tag', tag=, include_retracted=True): raw tag "
                    "rows incl. tombstones, NO terminal-status filter (unlike mode='tag'). It takes no "
                    "offset/page, so a truncated answer cannot be walked — keep that in mind "
                    "above 10000 tagged rows, where it truncates. "
                    "Kept for one release; will be removed in the next release — migrate now.",
        risk="read",
        http_policy=True,
        sdk_method="_query_points_by_tag",
    ),
    # ── Point accessors ───────────────────────────────────────────
    ToolDefinition(
        name="tortoise_get_point",
        id="surface.get_point",
        # #12941: an ARMED deployment (`TORTOISE_RECORD_SERVE`) adds two things a
        # client cannot infer from the pre-#12941 sentence: a found node names
        # the store that answered (`servedFrom` / `fallbackReason`), and an
        # answer no reachable store could SEE is a dict carrying
        # `residency: "not-hot"` rather than an empty one (#7952). ⛔ `{}` does
        # NOT mean "we checked and it is not there": it is an ESTABLISHED
        # absence when the record answered, and it is also what an `off`
        # deployment with the marker unarmed returns — an empty answer that says
        # NOTHING about whether the node exists (the pre-#12941 shape). So
        # `if result:` separates an empty answer from a found node and NOTHING
        # MORE: the marker shape is a TRUTHY dict carrying no node properties,
        # so a write-verification that stops at `if result:` reports a node this
        # store could not see as a successful write. It must ALSO read
        # `result.get("id")` or refuse the `residency` marker
        # (`tortoise/sdk.py::get_point` states the same rule for the SDK shape,
        # and the two must not disagree).
        # ⚠️ The LIVE canonical tool is `tortoise_get_entity` (this name is its
        # RETIRED alias); its description is the owner-approved surface text and
        # is NOT edited here.
        description=("Get a single Point by ID. Returns all properties, or empty dict "
                     "(with TORTOISE_RECORD_SERVE armed: found answers name the store "
                     "via servedFrom/fallbackReason, and an answer the store could not "
                     "see carries residency=\"not-hot\" instead of being empty)."),
        risk="read",
        http_policy=True,
        sdk_method="_get_point",
    ),
    ToolDefinition(
        name="tortoise_suggest_entry_points",
        id="surface.suggest_entry_points",
        description="Entity resolution — NL query → matching entities from the graph.",
        risk="read",
        http_policy=True,
        # #11609: the SDK method is private behind the container now; the handler
        # answers through `tortoise_search_knowledge(mode="entry_points")`.
        sdk_method="",
    ),
    # ── Semantic Search (#6990) ───────────────────────────────────
    ToolDefinition(
        name="tortoise_search",
        id="surface.search",
        # ⛔ THE POINTER IN THIS SERVED TEXT MUST RESOLVE (#11609 lane P12 review,
        # finding 4). It said "for exact structural/filter queries use tortoise_query",
        # and P12 ARCHIVED that name — it is in neither registry, so the row this text
        # points at answers `unknown tool`. `tortoise_query`'s own retired forwarders
        # (`tortoise_paginated_query`, `tortoise_query_points_by_tag`) name this same
        # container arm, which is why the container is what the sentence names.
        description="Hybrid semantic search — FTS + vector + structural RRF fusion with EP "
                    "confidence annotation. Use when matching by MEANING (natural-language "
                    "query); for exact structural/filter queries use "
                    "tortoise_search_knowledge(mode='full_text', kind=..., ...). "
                    "Full-scan mode: omit query, set kind → all Points of kind.",
        risk="read",
        http_policy=True,
        sdk_method="_tortoise_fts_query",
        rest_spec=RestSpec(method="GET", path="/v1/search"),
    ),
    ToolDefinition(
        name="tortoise_expand_relationships",
        id="surface.expand_relationships",
        description="Full relationship payload for ONE Point, incl. each related point's "
                    "content (the expand side of the #1353 list/expand split — search "
                    "returns bounded state entries; use this to read a neighbor's full "
                    "text on demand).",
        risk="read",
        http_policy=False,
        sdk_method="",  # #11609: the SDK method retired into explore_connections(id, include_content=True); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_recall",
        id="surface.recall",
        description="Epistemic recall — four intents via mode (preset + override). "
                    "mode='state' (UC1): current high-confidence state — "
                    "multiplicative confidence gate "
                    "(score = relevance^a × confidence^b × (1 + w_c·centrality)), "
                    "excludes superseded/deprecated/retracted by default "
                    "(include_superseded=True brings them back), object-centric "
                    "(Objects + their Points ranked together), surfaces the most "
                    "important arguments (operators), high-contention NANDs and "
                    "relevance modifiers, and flags contested claims with counter-evidence "
                    "attached (never rank-penalized). mode='gaps' (UC2): "
                    "load-bearing but under-supported claims — graph-structure "
                    "query (score = load/(1+support); load = outgoing IMPL+NAND, "
                    "support = incoming IMPL + Source edges; reads IMPL/NAND "
                    "operator-mediated or direct per the reification rule); needs "
                    "query (topic scope) or kind (population scan). mode='subgraph' "
                    "(UC3): complete connected subgraph for a seed/topic — "
                    "completeness-optimized (high recall, precision secondary), "
                    "returns {nodes, edges, stats}; needs seed (node id, Source url, "
                    "or topic text); depth 1-5, completeness core|full. "
                    "mode='custom': raw params, full control.",
        risk="read",
        http_policy=True,
        sdk_method="_recall_state",
    ),
    # ── Phase-4 mining/promotion/dedup/timeline (#787) ────────────
    ToolDefinition(
        name="tortoise_mine_conversations",
        id="surface.mine_conversations",
        description="Mine agent conversations (single transcript or corpus "
                    "batch) into the graph — extraction, entity reification, "
                    "content dedup, temporal wiring, W-3 batch gate. Batch "
                    "per-file failures reported non-fatally in 'errors'. "
                    "WRITES to the graph; corpus mode walks the server "
                    "filesystem — stdio/CLI only (excluded from tenant HTTP).",
        risk="destructive",  # wraps ingest_corpus — the same corpus re-ingest
        http_policy=False,
        sdk_method="mine_corpus",
    ),
    ToolDefinition(
        name="tortoise_list_dedup_candidates",
        id="surface.list_dedup_candidates",
        description="Review queue for dedup/temporal candidates "
                    "(candidate_type=content|temporal|entity). Returns an object "
                    "envelope whose `result` key holds the rows — see the "
                    "wrapper's note (#12364).",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into review_link_candidates(kind=\'dedup\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_approve_merge",
        id="surface.approve_merge",
        description="Review a dedup/temporal candidate — action=merge|reject. "
                    # ⛔ #15708: this text is COMPRESSED, not extended — a CHANGED
                    # description is not an incumbent (cap 300, #15147), so the
                    # target_id clause cost words instead of gaining them.
                    "Optional target_id (#15708) picks a user-forced merge's "
                    "survivor and keeps the merged-away name as a searchable "
                    "alias. Wiring deferred for live priors. WRITES review "
                    "flags + wires edges. Not idempotent for DEDUP: a repeat "
                    "re-records its event.",
        risk="write",
        # ⛔ NOT idempotent for every branch (#10849 review). The TEMPORAL branch
        # guards a re-approval ("re-approving with the SAME action is a no-op —
        # no duplicate event"), but the DEDUP branch does not: after its
        # already-linked check it falls through unconditionally to
        # `_emit_event("DedupeRecorded"|"DedupeRejected", …)`, which writes a
        # journal line AND a graph event record — so a retry is visible twice to
        # `poll_events`. The two branches disagree; the flag is the half that is
        # wrong, and a repeat is not safe until the guard matches.
        http_policy=True,
        sdk_method="approve_merge",
    ),
    ToolDefinition(
        name="tortoise_promote_point",
        id="surface.promote_point",
        description="Reviewer-gated draft→live promotion — the only path a "
                    "draft extraction Point may go live (quarantine lock, "
                    "R16 operator promotion, deferred dedup/temporal wiring). "
                    "WRITES status + wires edges.",
        risk="destructive",
        http_policy=True,
        sdk_method="_promote_point",
    ),
    ToolDefinition(
        name="tortoise_belief_timeline",
        id="surface.belief_timeline",
        # #15147 S7 — the POPULATION changed, so the text does: a decision is an
        # :Event now, and the read serves concluded decision Events rather than
        # Decision Points. Retired into `check_confidence(topic=...)` (#11609
        # Phase 2), so this is the shim's description — still the string a caller of
        # the retired name reads, which is why it is corrected rather than frozen.
        description="The dated chain of decisions about a topic, oldest first. "
                    "Use to see how a topic's decisions evolved and which "
                    "superseded which. Serves concluded decisions; for one "
                    "claim's confidence, use `tortoise_check_confidence`.",
        risk="read",
        http_policy=True,
        sdk_method="_belief_timeline",
    ),
    # ── EP Belief Propagation (#6908) ─────────────────────────────
    ToolDefinition(
        name="tortoise_compute_confidence",
        id="surface.compute_confidence",
        description="Compute confidence via EP belief propagation. "
                    "Returns {iterations, converged, confidences}. "
                    "#395: no-arg (no factors/anchors) runs LOCAL EP over "
                    "the dirty subgraph on stdio/embedded; over HTTP, the "
                    "no-arg path serves the graph-persisted dirty subgraph "
                    "(#1163) and only returns diagnostic "
                    "'no_dirty_state_http' when the graph is truly clean. "
                    "anchors+max_hops=None is "
                    "clamped to a bounded default over HTTP. "
                    "Calibration is required by default (#344): raises "
                    "CalibrationError on uncalibrated graphs. Pass "
                    "require_calibration=False to run on topology alone "
                    "(explicit opt-out).",
        risk="maintenance",
        # measured on #4122: call 2 starts from the value call 1 stored
        # (0.693315 -> 0.693320), so repeated calls DO have an additional effect
        idempotent=False,
        http_policy=True,
        sdk_method="_compute_confidence",
    ),
    ToolDefinition(
        name="tortoise_set_point_baseline",
        id="surface.set_point_baseline",
        description="Set Beta prior evidence for a claim.",
        risk="destructive",
        http_policy=True,
        sdk_method="_set_point_baseline",
    ),
    ToolDefinition(
        name="tortoise_get_confidence",
        id="surface.get_confidence",
        description="Get EP confidence for a claim: {mean, variance, alpha, beta}.",
        risk="maintenance",
        # same lazy refresh path as compute_confidence: a repeat call can store a
        # re-derived score, so it is NOT a no-op (#4122 review)
        idempotent=False,
        http_policy=True,
        sdk_method="_get_confidence",
    ),
    ToolDefinition(
        name="tortoise_calibrate_summary",
        id="surface.calibrate_summary",
        description="Audit graph calibration state. Returns per-point guidance.",
        risk="read",
        http_policy=True,
        sdk_method="_calibrate_summary",
    ),
    ToolDefinition(
        name="tortoise_dream",
        id="surface.dream",
        description="Run EP stabilization (dreaming, #85). "
                    "Default: incremental dirty subgraph. Set full=True for whole-graph. "
                    "mode (epic 903): explicit strategy override "
                    "{\"local\", \"stale-first\", \"full\"} — wins over full; "
                    "budget: per-pass operator cap.",
        # #329: whole-graph EP is CPU-heavy — tenant MCP surface excluded
        # (stdio/operator only). REST /v1/dream remains tenant-reachable but is
        # separately budgeted at MAX_DREAM_FULL_PER_HOUR (hosted_api).
        risk="destructive",
        http_policy=False,
        sdk_method="_dream",
        rest_spec=RestSpec(method="POST", path="/v1/dream"),
    ),
    ToolDefinition(
        name="tortoise_dream_health",
        id="surface.dream_health",
        description="Dream observability (epic 903-C7): zero-output "
                    "silent-death alarm verdict + health record (last pass, "
                    "coverage, failure rate, region_attempts, warm-start "
                    "savings). Embedded call-triggered evaluator.",
        risk="read",
        http_policy=False,
        sdk_method="_dream_health_check",
        rest_spec=RestSpec(method="GET", path="/v1/dream/health"),
    ),
    # ── Updates ───────────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_update_point",
        id="surface.update_point",
        description="Update properties on a Point. Safe — modifies one Point only. "
                    "validTo takes the same forms as tortoise_create_point: an ISO-8601 "
                    "instant, a declared no-date value ('unknown', TBD, TBA, TBC, N/A, NA, -, "
                    "--, — or ? — stored as no end plus validToPrecision='unknown' and echoed "
                    "back as valid_to_shaped), or None for an OPEN end; an impossible date, a "
                    "month outside 01-12, an epoch as a string or unreadable prose is refused "
                    "naming the repair. Existing rows are never re-validated or migrated "
                    "(#9202).",
        risk="destructive",
        http_policy=True,
        sdk_method="update_knowledge",  # #11609 lane B: the SDK name retired into the container
    ),
    # ── Operators ─────────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_create_operator",
        id="surface.create_operator",
        description="Create an operator connecting Points. "
                    "op_type: IMPL, NAND, coherence, composedOf, decomposesInto, contains, wraps. "
                    "semantics: the Layer-2 meaning (addresses, supports, refutes, "
                    "mutuallyExclusive, hasPart, related, …) — it resolves the direction.",
        risk="write",
        # ⛔ NOT idempotent, and it must not say it is (#10849). The tier default
        # (write → idempotentHint False) is the correct answer here, so this
        # entry declares nothing. A retry of `create_operator` writes a SECOND
        # operator over the same endpoints: `sdk.create_operator` has no
        # adoption/existence check — `_find_operator`, the adopt-by-endpoint-set
        # path `ingest` uses, is called from `ingest`'s connection loop only
        # (`sdk.py:27339`, verified) — and its `_distinct_preserving_order`
        # collapse only removes repeats WITHIN one request. `ep.py` builds its
        # factor from the edge list, so the duplicate double-counts the claim's
        # EP weight. Declaring `idempotent=True` here (as this entry did until
        # #10849) advertised retry-safety to every MCP client through
        # `idempotentHint`, and is the exact hint that turns the wait-bound
        # refusal's "retry" into a duplicated edge.
        http_policy=True,
        sdk_method="_create_operator",
    ),
    ToolDefinition(
        name="tortoise_annotate_operator",
        id="surface.annotate_operator",
        description="Annotate an operator Point with structured epistemic dimensions "
                    "(bias, precision, consistency, directness).",
        risk="destructive",
        http_policy=True,
        sdk_method="_annotate_operator",
    ),
    ToolDefinition(
        name="tortoise_get_operator",
        id="surface.get_operator",
        description=("Get an operator Point by ID. Returns all properties including "
                     "annotation dimensions. TORTOISE_RECORD_SERVE armed: a found answer names the store; residency=not-hot when unseeable."),
        risk="read",
        http_policy=True,
        sdk_method="_get_point",  # get_operator uses get_point + is_operator check
    ),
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
    # ── Decisions ─────────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_file_decision",
        id="surface.file_decision",
        description="File a simple decision directly to the graph. "
                    "Creates decision + options + evidence + IMPL edges atomically.",
        risk="write",
        http_policy=True,
        sdk_method="write_question",  # #11609 lane B: retired into the container
    ),
    ToolDefinition(
        name="tortoise_file_human_approval",
        id="surface.file_human_approval",
        description="File a human approval of a planning artifact to the graph. "
                    "Creates Event (eventKind: humanApproval) + decision Point "
                    "(pointKind: humanApproval) + unidirectional IMPL fan-out "
                    "(label approvedBy) so dependent claims strengthen.",
        risk="write",
        http_policy=True,
        sdk_method="record_decision",  # #11609 lane B: retired into the container
    ),
    # ── Deletion / Invalidation ───────────────────────────────────
    ToolDefinition(
        name="tortoise_delete_point",
        id="surface.delete_point",
        description="Delete a Point. DESTRUCTIVE — requires human confirmation. Cannot be undone. "
                    "dry_run=True previews the blast radius (the point and every edge that "
                    "would be removed) and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete_point_wrapped",
    ),
    ToolDefinition(
        name="tortoise_invalidate",
        id="surface.invalidate",
        description="Mark a Point outdated with a CORRECTS edge from the correcting Point. "
                    "dry_run=True previews the one-point transition + one edge and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_invalidate_point",
    ),
    ToolDefinition(
        name="tortoise_supersede",
        id="surface.supersede",
        description="Atomically replace a node with its successor. The arm follows the OLD "
                    "node's label: a Point gets a full supersede — CORRECTS edge + outdated "
                    "flag + every edge moved to the new node; an Object/Subject gets the "
                    "family supersede — status='superseded' + supersededBy (the successor's "
                    "NAME) + supersededAt, with no edge transfer. transfer_edges=None "
                    "(default, not supplied) takes that label-driven arm; True/False are "
                    "POINT-ONLY and are REFUSED on an Object/Subject rather than silently "
                    "dropped. dry_run=True previews with the same arm and the same "
                    "FAMILY-ARM checks, writing nothing — not refusal parity on the hybrid "
                    ":Object:Event / :Subject:Event / :Object:Source / :Subject:Source "
                    "shapes (fail-closed; tortoise#13114).",
        risk="destructive",
        http_policy=True,
        sdk_method="supersede_knowledge",  # #11609 lane B: retired into the container
    ),
    # ── Subscriptions / claim lifecycle (#432) ─────────────────────
    # #11609 lane P7: the approved target row 8. `tortoise_events_poll` retires
    # FORWARD into this name (its handler is the same body), because the reason it
    # was held — "`poll_events` not live" — is false the moment this entry exists.
    ToolDefinition(
        name="tortoise_poll_events",
        id="surface.poll_events",
        description="Poll graph/claim events after an opaque cursor (at-least-once). "
                    "Returns {events, next_cursor}. Event types: 12 registered claim "
                    "types (PointAdded, OperatorAdded, PointRetracted, PointSuperseded, "
                    "OperatorAnnotated, PointPromoted, OperatorPromoted, DedupeRecorded, "
                    "DedupeRejected, ObjectSuperseded, PointInvalidated, PointRevised). "
                    "PointRevised reaches the store, and the response adds `changes` "
                    "(per-claim before→after deltas), only while TORTOISE_CHANGE_FEED "
                    "is enabled.",
        # ⚠️ `read` IS DELIBERATE, AND IT IS A RECORDED CARVE-OUT (#9576, the
        # #4122 defect class). The handler path also runs interval-gated retention
        # housekeeping on SYSTEM-owned rows (`poll_events` -> `_maybe_purge_events`
        # -> `event_store.purge_expired`/`purge_overflow`, a `DETACH DELETE` of
        # expired-or-over-cap `:GraphEvent` rows, then `_refresh_first_seq` SETs the
        # `(:GraphEventMeta).first_seq` watermark), so a read-only key CAN cause a
        # DELETE and a watermark write. It stays `risk="read"` because both
        # alternatives are worse for the caller: `risk="write"` would take a poll
        # away from `graphs:read` keys entirely, and any non-read tier
        # (`maintenance` included) derives `readOnlyHint: false`, i.e. a
        # confirmation prompt in front of a tool agents poll in a loop. The rows are
        # the store's own bookkeeping, deleted by policy and never replayed by a
        # rebuild —
        # `docs/retention-and-deletion.md` records the window as an OPERATIONAL
        # property, not user content.
        #
        #   OVERRIDES: `risk="read"` ⇒ `readOnlyHint: true` ⇒ the call changes
        #   nothing the caller owns — this poll purges `:GraphEvent` rows the store
        #   owns, on a timer, idempotently. (#4122's tier axis was written for a
        #   DERIVED-value write; this is system-owned RETENTION, and #9576 is the
        #   ruling that it stays `read` rather than `maintenance`.)
        #
        # The decision is checkable, not just written down: the carve-out is
        # declared in `tests/tool_surface_capabilities.py` -> RETENTION_CARVEOUTS
        # (with the out-of-boundary mutation it covers), and a guard fails if this
        # entry moves to a WRITING tier (the carve-out then no longer covers a read),
        # if it stops reaching the purge, or if ANY other reading-tier
        # (`read | maintenance`) tool reaches one of those DECLARED mutations
        # without a carve-out. A new cross-module mutation is not auto-detectable
        # (that is the #9576 gap), so it must be added to `OUT_OF_BOUNDARY_MUTATORS`
        # alongside the code that introduces it.
        # Re-tier it deliberately or not at all: a move to a WRITING tier must
        # delete the carve-out with it, while a move to `maintenance` KEEPS it
        # (that tier must still declare the deletion, and the ledger has a green
        # state for both reading tiers). Either re-tier reds the ruling pin,
        # `test_the_read_classification_this_issue_asked_about`, which names
        # #9576/#4122 — see the `TestReadTierCannotHideAnOutOfBoundaryWrite`
        # family in `tests/test_tool_registry.py`.
        risk="read",
        http_policy=True,
        sdk_method="poll_events",
    ),
    # ⛔ RETIRED DECLARATION, KEPT ON PURPOSE (#11609 lane P7) — same reason as
    # `tortoise_delete` above: `RETIRED_TOOL_REGISTRY` is built from this list.
    ToolDefinition(
        name="tortoise_events_poll",
        id="surface.events_poll",
        description="RETIRED — use `tortoise_poll_events(after=..., types=..., "
                    "limit=...)`. Poll graph/claim events after an opaque cursor "
                    "(at-least-once); returns {events, next_cursor}.",
        risk="read",
        http_policy=True,
        sdk_method="poll_events",
    ),
    ToolDefinition(
        name="tortoise_retract_point",
        id="surface.retract_point",
        description="Tombstone-retract a Point — status='retracted' (point stays "
                    "in graph, excluded from default surfaces). Terminal; cannot "
                    "retract operators or already-terminal points. "
                    "dry_run=True previews the status transition and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_retract_point",
    ),
    # ── Navigation (#6962, #6963, #6964) ──────────────────────────
    ToolDefinition(
        name="tortoise_entity_profile",
        id="surface.entity_profile",
        # ⛔ This description reaches the CALLER (the retired-call message is
        # `RETIRED — use {pointer}. {description}`), so it is a POINTER, not prose:
        # naming a retired sibling sends the caller into a second hop that resolves
        # nowhere (#12948 review F1, #12951 fallout). It names the live shallow door
        # `tortoise_list_topics` itself retired into, not the retired name.
        description="Multi-hop BFS from an entity with optional filters (pointKind, "
                    "confidenceMin) — full neighborhood categorized by node type. Use for deep "
                    'entity analysis; for a fast neighbor list use '
                    'tortoise_list_knowledge(kind="topic", entity_id=...).',
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (calls navigation.entityProfile)
    ),
    ToolDefinition(
        name="tortoise_traverse",
        id="surface.traverse",
        description="Multi-hop graph traversal from entity following ALL relationship types. "
                    "Returns {entity, nodes: [{node, relationship, depth}]}.",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (tortoise.navigation.tortoise_traverse on sdk._get_proj(); #3904)
    ),
    # ── P0 Group 3: Checkpoint, Diary, Status, Ingest ─────────────
    ToolDefinition(
        name="tortoise_checkpoint",
        id="surface.checkpoint",
        description="Session batch save — two-tier dedup (content hash + embedding similarity). "
                    "Returns {filed: N, duplicates: M}.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="checkpoint",
    ),
    ToolDefinition(
        name="tortoise_diary_write",
        id="surface.diary_write",
        description="Write an agent diary entry (AAAK format suggested). "
                    "Creates a Point with pointKind=diary, authoredBy=agent.",
        risk="write",
        http_policy=True,
        sdk_method="_diary_write",
    ),
    ToolDefinition(
        name="tortoise_diary_read",
        id="surface.diary_read",
        description="Read recent diary entries for an agent, newest first.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into list_knowledge(kind=\'diary\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_list_graphs",
        id="surface.list_graphs",
        description="List all graph names in the database. Useful for namespace discovery.",
        risk="read",
        http_policy=True,
        sdk_method="_list_graphs",
    ),
    ToolDefinition(
        name="tortoise_status",
        id="surface.status",
        description="Graph health + entity counts + FalkorDB connectivity. "
                    "Returns {connected, counts, total_entities}.",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'status\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_health",
        id="surface.health",
        description="Health check + basic metrics: graph_size, last_ingest, error_count, uptime.",
        risk="read",
        http_policy=True,
        sdk_method="health",  # monitoring.metrics — not a direct SDK method
    ),
    ToolDefinition(
        name="tortoise_session_context",
        id="surface.session_context",
        description="Return 'what happened last session' — diary entries, recent Points, "
                    "Events, confidence changes.",
        risk="read",
        http_policy=True,
        sdk_method="_session_context",
        rest_spec=RestSpec(method="GET", path="/v1/context"),
    ),
    ToolDefinition(
        name="tortoise_session_capture",
        id="surface.session_capture",
        description="File an agent session into the graph (epic #909 capture path): "
                    "turns become episodic Points, the conversation is LLM-extracted into "
                    "epistemic Points, and the Session links to subject/project entities. "
                    "#1927: session_recording is default-ON (ToS-covered) with an "
                    "optional off-switch — returns 409 when the team disabled capture; "
                    "402 at quota; a missing LLM provider key is NOT a refusal — the "
                    "capture is STORED and only extraction is skipped "
                    '(extraction_mode "no-provider"); '
                    "422 for an invalid harness. session_id is the idempotency key (re-filing "
                    "the same id mints zero new nodes). Only call this when the team has "
                    "session recording enabled (the dashboard 'Data sources > Agent sessions' "
                    "toggle); if the call fails, tell the user it wasn't filed and do NOT "
                    "retry. Consent: this tool runs server-side and cannot read the caller's "
                    "TORTOISE_CAPTURE, so capture requires the client-config consent header "
                    "X-Tortoise-Capture: 1 (the bridge forwards TORTOISE_CAPTURE=1) — "
                    "absent/falsy returns 403 (#8547); tell the user you are filing the "
                    "session before you call, so they can decline. Requires hosted mode — "
                    "stdio/self-hosted returns an honest error (no local fallback that "
                    "bypasses the capture pipeline).",
        risk="write",
        http_policy=True,
        # Custom handler in mcp_server.py — the REST /v1/sessions route stays
        # hand-written in hosted_api.py (raw-Cypher op, Gate 3 pre-step
        # decision); no rest_spec here so the router adapter never double-
        # registers the hand-written route.
        sdk_method="",
    ),
    ToolDefinition(
        name="tortoise_graph_set_recording",
        id="surface.graph_set_recording",
        description="Set or clear a graph's session-recording override (#2302) — the MCP "
                    "twin of PATCH /v1/graphs/{graph_id} (recording), sharing the same "
                    "hosted_api core so the surfaces never drift. recording: true/false "
                    "sets the per-graph override, null removes it (inherit the team "
                    "default — never flips a team ON). Requires hosted mode + a "
                    "team:manage-scoped key (or legacy full-access) — the capture 409 "
                    "('Session recording is disabled for this graph') routes agents here; "
                    "call this tool to turn recording back on, then retry the capture.",
        risk="admin",
        http_policy=True,
        # Custom handler in mcp_server.py (ContextVar auth gate); the REST twin
        # is the hand-written PATCH /v1/graphs/{graph_id} in hosted_api.py — no
        # rest_spec so the router adapter never double-registers it.
        sdk_method="",
    ),
    ToolDefinition(
        name="tortoise_issue_insight",
        id="surface.issue_insight",
        description="Return a compact 'there's more in the graph' insight for a would-be "
                    "issue — call BEFORE filing. Surfaces cross-session decisions / EP-tagged "
                    "claims matching the title (semantic stage) plus prior indexed issues for "
                    "the repo (repo= given). Fail-closed: empty graph -> no_prior_knowledge; "
                    "populated graph + unindexed repo -> repo_not_indexed.",
        risk="read",
        http_policy=True,
        sdk_method="_issue_insight",
        rest_spec=RestSpec(method="GET", path="/v1/issue-insight"),
    ),
    # ── Excluded from HTTP ────────────────────────────────────────
    ToolDefinition(
        name="tortoise_ingest_corpus",
        id="surface.ingest_corpus",
        description="DEPRECATED — use "
                    "tortoise_index_sources_from_directory(directory, file_type=\"doc\"). "
                    "Batch document ingestion — walk directory, parse YAML frontmatter "
                    "from .md files, create/update document Sources "
                    "(D10: a document is a :Source). "
                    "EXCLUDED from tenant HTTP — walks server filesystem with user-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="_ingest_corpus",
    ),
    # ── Taxonomy ──────────────────────────────────────────────────
    ToolDefinition(
        name="tortoise_taxonomy",
        id="surface.taxonomy",
        description="Count entities by node label. "
                    "Returns {Point: N, Event: N, Subject: N, Object: N, Source: N} "
                    "(D10: a document is a Source, not a :Document node).",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'taxonomy\'); the handler answers through it
    ),
    ToolDefinition(
        name="tortoise_list_topics",
        id="surface.list_topics",
        # ⛔ Same rule as `tortoise_entity_profile` above: the description is the
        # caller's next hop, so it names the LIVE multi-hop door, never the retired
        # `tortoise_entity_profile` it used to point at (#12951 fallout).
        description="Fast one-hop neighbor enumeration for an entity — quick discovery and "
                    "navigation. Use for shallow context; for multi-hop filtered BFS use "
                    "tortoise_explore_connections(node_id, hops=...).",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'topics\'); the handler answers through it
    ),
    # ── Graph Analysis ────────────────────────────────────────────
    # ⛔ `tortoise_analyze` is REMOVED from the MCP surface (#11609 batch 1, owner ruling
    # comment 6831894340): no destination in the approved 27-tool target, no replacement.
    # The tool's `ToolDefinition` + handler are frozen verbatim in
    # `archive/mcp-tools/b1-removed-no-destination/tortoise_analyze.py`;
    # `tortoise/analyze.py` itself stays (it is a module with non-MCP callers, and a module
    # removal is its own batch kind).
    # ── P1-3: Staleness Detection ─────────────────────────────────
    ToolDefinition(
        name="tortoise_stale",
        id="surface.stale",
        description="Find Points not updated in N days. Returns {stale, count, cutoff, limit}.",
        risk="read",
        http_policy=True,
        # ⛔ `stale_points` did NOT retire (#12951 review P3): the owner's narrow-alias
        # row names `stale`, the TOOL, not this method name, so no approving region
        # authorises its retirement and it stays public in `sdk.py`. The empty binding
        # is a different fact — this door answers through the orientation container
        # (`graph_overview(section='stale')`), which dispatches to `stale_points`, so
        # there is no single SDK method for the row to name.
        sdk_method="",
    ),
    ToolDefinition(
        name="tortoise_review_connections",
        id="surface.review_connections",
        description="Review graph connections (READ-ONLY — never mutates the graph). "
                    "Hygiene counterpart to connect: mode=add surfaces related-but-missing "
                    "connections as suggestions {from, to, suggested_relation, reason, "
                    "similarity} (nudge, don't enforce; pairs extracted from the SAME "
                    "DOCUMENT Source are EXCLUDED — shared provenance is not a missing "
                    "connection — while a shared capture-session Source is a window, not a "
                    "document, and excludes nothing, so a short or empty add list is the "
                    "exclusion working, not a graph with nothing to connect); "
                    "mode=prune flags illogical/stale "
                    "IMPL/NAND connections {from, to, relation, issue, suggested_action, "
                    "detail} with issue in (contradictory, stale, contested) and action in "
                    "(review, prune, re-point); mode=both runs both and returns "
                    "{add: [...], prune: [...]}. Optional scope (topic text or Point id) "
                    "narrows the candidate pool to the retrieval-NEAREST points — a focus "
                    "filter, not an exact-match or relevance gate (mode=add also applies "
                    "similarity_threshold; mode=prune has no similarity bar).",
        risk="read",
        http_policy=True,
        sdk_method="_review_connections",
    ),
    ToolDefinition(
        name="tortoise_find_cross_lens_candidates",
        id="surface.find_cross_lens_candidates",
        description="Cross-lens candidate discovery (READ-ONLY, #438 bring-your-own-agent): "
                    "surface unverified candidate pairs between Points from DIFFERENT "
                    "sources (cross-stream discovery over the vector index) with lens "
                    "pair, cosine similarity, point context, and dedup vs existing "
                    "operators. Payload carries a single #901 routing field "
                    "(truth|relevance) but stays NEUTRAL — no op_type hint; the "
                    "customer agent decides semantics and writes operators via the "
                    "normal API. Gated on registered sourceKind (any tier, D3); hard "
                    "cap 200 candidates/cycle (D4); top_k is hard-clamped to 100 so an "
                    "agent cannot inflate the per-cycle recall budget. Empty results "
                    "(not errors) when there is nothing to see (D8).",
        risk="read",
        http_policy=True,
        sdk_method="_get_cross_lens_candidates",
    ),
    ToolDefinition(
        name="tortoise_provenance",
        id="surface.provenance",
        description="Provenance chain — 'Who decided this?' "
                    "Follows authoredBy → Subject → delegation.",
        # ⛔ maintenance, NOT read (#12951 review, P1): the handler answers through
        # `check_confidence(claim_id, include_provenance=True)`, whose claim arm reaches
        # `get_confidence` — and that read's lazy-consistency path DREAMS a dirty root
        # (`dream(dirty_only=True, …)` SETs `n.confidence`), a graph write. The tier is
        # what produces `readOnlyHint`, so a `read` tier here advertised "this call
        # writes nothing" over a call that does — the exact #4122 defect this file's
        # `READ_THROUGH_WRITE_METHODS` ledger exists to refuse. `require_calibration=False`
        # is forwarded into that dream, so the write happens on the uncalibrated path too.
        # A `graphs:read` key can still call it: maintenance is the third state, for
        # exactly this shape — it just does not auto-approve. Same tier as
        # `tortoise_check_confidence` / `tortoise_get_confidence`, which reach the same
        # writer.
        risk="maintenance",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into check_confidence(claim_id, include_provenance=True); the handler answers through it
    ),
    # ── Multi-tenancy (#7001) ─────────────────────────────────────
    # ⛔ `tortoise_org_create` ARCHIVED in #11609 lane P12 (batch `b12-last-three`).
    # Account provisioning is not on the MCP (settled 2026-09-22) and the door was
    # already excluded from tenant HTTP — it answered only a stdio caller, while the
    # console path (`/internal/provision`) and the approved SDK tenancy block
    # (`create_memory_graph`, row 29) serve the operation. Code: `archive/mcp-tools/
    # b12-last-three/tortoise_org_create.py`; recorded reason: `tools/bridge_table.py`
    # `REMOVED_IN_LAST_THREE`. Do not re-add without reopening that ruling.
    # ── Entity CRUD (ONTOLOGY v2.5) ───────────────────────────────
    ToolDefinition(
        name="tortoise_create_subject",
        id="surface.create_subject",
        description=(
            "Create a Subject node (team, role, organization, person), unless the "
            "kind names the other entity layer: the KIND decides the LABEL "
            "(#9964), so a kind the classifier partitions as an Object (e.g. "
            "subjectKind='core:skill') writes an :Object and is reported as "
            "advisories.kind_layer_routed."),
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="_create_subject",
    ),
    ToolDefinition(
        name="tortoise_create_object",
        id="surface.create_object",
        description=(
            "Create an Object node (product, customer, skill, etc.), unless the "
            "kind is a §5 Subject kind: the KIND decides the LABEL (#9964), so "
            "objectKind='core:organization' writes a :Subject and is reported "
            "as advisories.kind_layer_routed."),
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="_create_object",
    ),
    ToolDefinition(
        name="tortoise_create_event",
        id="surface.create_event",
        description="Create an Event node (meeting, decision, deployment, etc.).",
        risk="write",
        http_policy=True,
        sdk_method="_create_event",
    ),
    ToolDefinition(
        name="tortoise_get_events",
        id="surface.get_events",
        description="Get recent Events, optionally filtered by eventKind (e.g. 'AgentSession').",
        risk="read",
        http_policy=True,
        sdk_method="_get_events",
    ),
    ToolDefinition(
        name="tortoise_get_session",
        id="surface.get_session",
        description="Get a single agent session Event by session_id.",
        risk="read",
        http_policy=True,
        sdk_method="_get_session",
    ),
    ToolDefinition(
        name="tortoise_index_sessions",
        id="surface.index_sessions",
        description="DEPRECATED — use "
                    "tortoise_index_sources_from_directory(directory, "
                    "file_type=\"agent_session\"). "
                    "Index session .md files "
                    "as AgentSession Events. "
                    "EXCLUDED from tenant HTTP — walks server filesystem with user-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="index_sessions",
    ),
    ToolDefinition(
        name="tortoise_index_files",
        id="surface.index_files",
        description="Index a corpus directory of .md files as Sources + Events "
                    "(D10: a document is a Source) (the unified index path — replaces "
                    "tortoise_index_sessions + tortoise_ingest_corpus file semantics "
                    "for local corpora). Returns the honest summary (file_count, "
                    "indexed, updated, skipped, failed, aborted, ignored, errors[], "
                    "by_kind). Idempotent — re-runs converge to skipped. On a shared "
                    "graph, give each corpus a unique corpus_name (default = directory "
                    "basename) to avoid cross-corpus url collisions. "
                    "EXCLUDED from tenant HTTP — walks server filesystem with user-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="index_directory",
    ),
    ToolDefinition(
        name="tortoise_search_sessions",
        id="surface.search_sessions",
        description="Search indexed agent sessions. Returns Events with narrative_arc snippets.",
        risk="read",
        http_policy=True,
        # #11609: the member SDK method is PRIVATE behind the container; this door
        # answers through it and keeps its own declared list envelope (see
        # `RETIRED_USE_INSTEAD`'s note on the six wrap-envelope doors).
        sdk_method="",  # tortoise_search_knowledge(mode="sessions")
    ),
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
    ToolDefinition(
        name="tortoise_create_source",
        id="surface.create_source",
        description="Create a Source node for provenance (document, web, db, etc.). "
                    "Sources track content origin — url is the permalink key. "
                    "tier (T0-T4 / legacy alias) stores the credibility tier; "
                    "sourceDate is the evidence-age clock.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="create_source",
    ),
    ToolDefinition(
        name="tortoise_get_source_reliability",
        id="surface.get_source_reliability",
        description="Derive a Source's reliability (0-1) — query-time, "
                    "cache-consistency-checked. NOTE: refreshes the reliability "
                    "cache on the Source node (write-through projection), so not read-only.",
        risk="write",
        # ⛔ NOT idempotent, and an earlier revision of this PR declared it so
        # (#10849 review). The reasoning was "a repeat converges on the same
        # value" — but the value is CLOCK-dependent: `mean = alpha / (alpha +
        # beta)` over `_compute_source_prior` → `aggregate_prior(recency_decay=…)`,
        # whose `now` defaults to the wall clock, so a repeat past the cache
        # interval re-derives and re-STORES a different float (measured 0.65087406
        # → 0.65087345 at +1 h → 0.65043060 at +30 d). That is the same property
        # this file already uses to keep the `maintenance` tier non-idempotent —
        # `tortoise_compute_confidence`'s own note is "call 2 starts from the value
        # call 1 stored (0.693315 -> 0.693320), so repeated calls DO have an
        # additional effect". So the `write` tier default stands: a repeat is a
        # real write.
        idempotent=False,
        http_policy=True,
        sdk_method="_get_source_reliability",
    ),
    ToolDefinition(
        name="tortoise_assess_source",
        id="surface.assess_source",
        description="Record an agent's assessment of a Source (0-1 score + rationale). "
                    "Creates a pointKind='assessment' Statement Point; latest per "
                    "(url, assessor) wins; weighted by assessor reputation.",
        risk="destructive",
        http_policy=True,
        sdk_method="assess_source",
    ),
    ToolDefinition(
        name="tortoise_set_source_tier",
        id="surface.set_source_tier",
        description="Set (or change) a Source's credibility tier (T0-T4). "
                    "Non-destructive — never overwrites sourceKind type strings.",
        risk="destructive",
        http_policy=True,
        sdk_method="set_source_tier",
    ),
    ToolDefinition(
        name="tortoise_get_entity",
        id="surface.get_entity",
        description="Get any entity by ID, eventId, or url. `type` selects the node kind "
                    "(point | entity | operator | event | session | events | governance), "
                    "dispatching exactly as the retired per-type getters did; omit it to "
                    "look the entity up by id. The canonical fetch-by-id tool. "
                    "type='governance' returns every entity joined to the Subject by an "
                    "`ownedBy` edge, each row carrying `direction` relative to that "
                    "Subject (#14852): \"in\" means the edge runs (entity)->(subject) — "
                    "the DECLARED orientation, so the Subject owns the row; \"out\" "
                    "means it runs the other way, i.e. the row owns the Subject and the "
                    "edge is stored against the declaration. Both are returned because "
                    "an empty list is a positive claim; filter on direction==\"in\" for "
                    "owned entities only.",
        risk="read",
        http_policy=True,
        sdk_method="get_entity",
        app_resource_uri="ui://tortoise/goal-cascade-card.html",
    ),
    ToolDefinition(
        name="tortoise_update_entity",
        id="surface.update_entity",
        description="Update any entity's properties.",
        risk="destructive",
        http_policy=True,
        sdk_method="update_knowledge",  # #11609 lane B: retired into the container
    ),
    ToolDefinition(
        name="tortoise_delete_entity",
        id="surface.delete_entity",
        description="Delete any entity by ID. DESTRUCTIVE — cannot be undone. "
                    "dry_run=True previews the node(s) and every edge that would be "
                    "removed and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete_entity__svc",
    ),
    ToolDefinition(
        name="tortoise_create_entity",
        id="surface.create_entity",
        description="Create an entity — type: subject|object|event|document|point|diary. "
                    "Event entities wire about* edges from aboutSubject/aboutObject/"
                    "aboutPoint/aboutDocument props. Returns {node, nudges, "
                    "advisories?} — nudges suggest IMPL/NAND/mitigate connections "
                    "to related Points; advisories notes a write that declared no "
                    "source and no provenance (advisory only, never a block). "
                    "For type='document', declaring extractedFrom materializes "
                    "the :Source (#8171); on subject/object/event it is inert "
                    "and an extracted_from_inert advisory is returned. "
                    # ⛔ A LIVE DESCRIPTION MAY NOT NAME A RETIRED DOOR — a grant-based
                    # client builds its tool grant from `tools/list`, so a retired
                    # name here is a call it can never make
                    # (`tests/test_9664_capstone_connector_to_record.py` is the pin,
                    # and it caught exactly this when the arms landed). The
                    # ABSORPTION is recorded where a reader looks it up — the retired
                    # name's own `RETIRED_USE_INSTEAD` pointer, served by the shim —
                    # while this description states what the arm DOES.
                    "type='point' writes a belief: `name` is the claim's "
                    "content and props={\"pointKind\": ...} is the kind "
                    "(default 'statement'); dedup defaults to True, so a repeat "
                    "folds into the existing point by content. type='diary' writes "
                    "a journal entry pinned to kind 'diary': `name` is the entry "
                    "and props carries authoredBy (required), topic and wing.",
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="create_entity",
        # #11609: `POST /v1/points` is the REST twin of the POINT arm, and the
        # registry entry is where the surface records that pairing — so the spec
        # MOVES here when `tortoise_create_point` retires, exactly as
        # `POST /v1/dream` moved onto `tortoise_refresh_confidence` when
        # `tortoise_dream` retired. Leaving it behind would delete the route from
        # `FastAPIRouterAdapter`'s registry-derived set
        # (`tests/test_tool_registry.py::TestFastAPIRouterAdapter` asserts
        # `("POST", "/v1/points")` is registered) and would leave the surface
        # claiming a REST route no advertised tool answers. ⚠️ The route the
        # SERVERS actually serve is hand-written (`hosted_api.py`'s
        # `@app.post("/v1/points")`, `selfhost_api.py`'s router) and is untouched
        # by this — the spec is the surface RECORD, and it stays with the door
        # that covers the capability.
        rest_spec=RestSpec(method="POST", path="/v1/points",
                           request_model="CreatePointRequest",
                           response_model="PointResponse"),
    ),
    ToolDefinition(
        name="tortoise_update",
        id="surface.update",
        description="Update a Point OR entity by id. Points get point-lifecycle semantics "
                    "(draft→live promote via status — an already-live point is an idempotent "
                    "no-op, version increment for Point:Object, status validation); entities "
                    "get a plain property update.",
        risk="destructive",
        http_policy=True,
        # #12915 review F1: this door routes through `sdk.update_knowledge` (the
        # relay `_update_entity_any`, which the absorbed `tortoise_update_point` /
        # `tortoise_update_entity` handlers already call), NOT `sdk.update` —
        # `update` sends a Point to `update_point`, which journals no `restatus`
        # record and refuses every non-promote transition by a fixed sentence.
        # This door is what `tortoise_update_knowledge`'s `props` arm delegates to,
        # so the container and the doors it absorbs cannot disagree about behaviour.
        sdk_method="update_knowledge",
    ),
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
    # ⛔ RETIRED DECLARATION, KEPT ON PURPOSE (#11609 lane P7). `RETIRED_TOOL_REGISTRY`
    # is built from THIS list, so a name that is retired but whose declaration is
    # deleted does not resolve at all — a caller would get "unknown tool" instead
    # of the #3883 warning naming `tortoise_delete_knowledge`. Its handler stays in
    # `mcp_server.py` and forwards to the live entry, so the two answer identically.
    ToolDefinition(
        name="tortoise_delete",
        id="surface.delete",
        description="RETIRED — use `tortoise_delete_knowledge(id, dry_run=True)` for "
                    "the preview, then `tortoise_delete_knowledge(id, "
                    "confirmation=<token>)`. Delete one item by id — a Point, a "
                    "relation (operators are Points), a Source, an Object, a "
                    "Subject, or an Event. DESTRUCTIVE and PERMANENT.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete",
    ),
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
    ToolDefinition(
        name="tortoise_create_edge",
        id="surface.create_edge",
        description="Create a typed structural edge between two entities. "
                    "Relation: performs, produces, uses (aliased to access(read), "
                    "stored as access), memberOf, ownedBy, managedBy, about*, related, "
                    "dependsOn, etc. Operator-less per the reification "
                    "rule (v3.5 §8) — lazy promotion via operator_action when a "
                    "relevance modifier is needed. Returns {edge, created, nudges}, plus "
                    "relation_declaration and warnings[] when the packs declare no "
                    "relation FOR THAT PREDICATE between the two kinds (or only "
                    "the reverse one) — the edge still lands (#1934, "
                    "warn-not-block). Read it per PREDICATE, never per pair: a "
                    "predicate the packs do not declare for those kinds is "
                    "reported even when OTHER predicates are declared between "
                    "them.",
        risk="write",
        http_policy=True,
        sdk_method="_create_edge",
    ),
    ToolDefinition(
        name="tortoise_get_governance",
        id="surface.get_governance",
        description="Get all entities joined to a Subject by an `ownedBy` edge, each row "
                    "carrying `direction` relative to that Subject (#14852): \"in\" = "
                    "the edge runs (entity)->(subject), the DECLARED orientation, so the "
                    "Subject owns it; \"out\" = the reverse, so the row owns the Subject.",
        risk="read",
        http_policy=True,
        sdk_method="_get_owned_entities",
    ),
    # ── #11609 lane P7 — the approved target row 5 ──────────────────
    # `get_historical_knowledge` is the only one of the four unregistered targets
    # that absorbs NO existing door: it is a capability the SDK has carried since
    # #1538/E2E-9 and the MCP surface never exposed. So there is no forward entry
    # for it and no door retires with it — it is the "40 − 17 + 4" arithmetic's
    # fourth `+1` and nothing else changes.
    ToolDefinition(
        name="tortoise_get_historical_knowledge",
        id="surface.get_historical_knowledge",
        description="Point-in-time read: what was true at `at_date`. Walks the CORRECTS "
                    "chain from `point_id` (a current or superseded Point) to the "
                    "point whose [validFrom, validTo] window covers the date. "
                    "EVERY reply carries `status` (found | ambiguous | absent) and "
                    "`found`; branch on `status`, never on `found` alone — "
                    "`ambiguous` carries `found: true` with two or more "
                    "`candidates` and NO `valid_point`. A `found` reply carries "
                    "`valid_point` plus `current` (the chain head) and `chain`.",
        risk="read",
        http_policy=True,
        sdk_method="get_historical_knowledge",
    ),
    # ── #11609 lane P7 — the approved target row 19 ────────────────
    # ONE linking verb: `relation` alone decides the writer (derivation, direct
    # edge, carrying operator, provenance anchor, or plain typed edge). It absorbs
    # `tortoise_create_edge` and `tortoise_create_operator`, both of which retire
    # FORWARD into it below — the third and fourth `-1`s of this lane's arithmetic.
    ToolDefinition(
        name="tortoise_link_entities",
        id="surface.link_entities",
        description="Connect two nodes — the relation decides HOW: `wasDerivedFrom` -> derivation; "
                    "`IMPL`/`NAND` without operator=true -> bare direct edge; "
                    "`supports`/`refutes`/`mutuallySupportive`/`mutuallyExclusive` or operator=true -> "
                    "carrying operator Point; a LIST of targets -> one operator fan-out with `semantics`; "
                    "`references` + entity_label -> provenance (sourceVersion anchored); else plain typed edge. "
                    "Keywords an arm cannot record are refused, never dropped. Optional idempotency_key "
                    "(#13173) replays the original result; omitted keeps existing behavior.",
        risk="write",
        http_policy=True,
        sdk_method="link_entities",
    ),
    # ── Orient / Direct consolidation (epic #888 W3) ────────────────
    ToolDefinition(
        name="tortoise_graph_overview",
        id="surface.graph_overview",
        description="What is in this memory graph and how it is shaped — ONE orientation "
                    "call (#4282 row 6). section: taxonomy|structure|structure_check|"
                    "pointkinds|tags|sources|namespaces|graphs|topics|health|status|"
                    "stale (the consolidated list_*/status/health zoo); validate_domain "
                    "(requires domain); audit (optional point_kinds); dream_health. "
                    "Omit section → a compact combined summary in the same envelope "
                    "this family has always returned. topics requires entity_id; "
                    "stale takes days (default 30) and limit (default 50).",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches per section)
    ),
    # ── #11609 Phase 2 — the READ/QUERY family's containers (#4282) ──────
    # Each is ONE approved read verb whose `mode=`/`kind=` (or argument) selects
    # the question, and each DELEGATES to `sdk.<the same name>` — the SDK method
    # `docs/product/bridge-table.md` Part C1 recorded as missing. The member
    # tools a container covers retire in the same batch through
    # `RETIRED_USE_INSTEAD` (#3883), so a client that still calls one gets the
    # same rows plus a warning.
    ToolDefinition(
        name="tortoise_search_knowledge",
        id="surface.search_knowledge",
        description="Find things by text — ONE search door (#4282 row 3). mode selects: "
                    "hybrid (default) = meaning-ranked RRF fusion, EP-annotated "
                    "(omit query + set kind to enumerate); full_text = exact "
                    "pointKind/property match, NO ranking, "
                    "paged over a total order, returns {results,total,hasMore} "
                    "(`query` refused); "
                    "tag = Points reachable through one Tag, sliced from a full scan — a "
                    "walked page is APPROXIMATE; sessions = indexed agent sessions "
                    "(agent/topics/after/before); entry_points = query → entities; "
                    "issue_insight = 'more in the graph' for a would-be issue "
                    "(title/body/repo); call before filing. One id → "
                    "tortoise_get_entity.\n\n"
                    # ⛔ #15521: the how-to left this description. The state-question routing
                    # note (#14033) is ~832 of the ~1,019 tokens this row used to spend, and a
                    # description is read on EVERY call while the guidance is read once — so
                    # the guidance moved to `state_intent.ROUTING_DOC` (linked from the shipped
                    # `how-to-use-tortoise` skill) and the served text keeps only what changes
                    # what a caller DOES: which wordings route, and that an empty reply is not
                    # evidence (#10183 — a legible intent, so no refusal, just the fact).
                    + ROUTING_POINTER,
        # ⛔ maintenance, NOT read: its `full_text` arm delegates to `list_knowledge`,
        # whose `source_reliability` arm reaches the caching `get_source_reliability` —
        # and #4122 refuses a read-only hint over a declared read-through write (the
        # declaration is `READ_THROUGH_WRITE_METHODS` in
        # `tests/tool_surface_capabilities.py`). A `graphs:read` key can still call it:
        # maintenance is the tier for exactly that shape — it does not auto-approve.
        risk="maintenance",
        http_policy=True,
        # The handler is custom (it dispatches per `mode`), but the BINDING is real:
        # the tool answers through `TortoiseSDK.search_knowledge`. Declared as the
        # method rather than blanked so the write ledger can see that the guard-relevant
        # `search_knowledge` this handler reaches has a declaring tool (#4035's blanking
        # would remove exactly that evidence).
        sdk_method="search_knowledge",
    ),
    ToolDefinition(
        name="tortoise_list_knowledge",
        id="surface.list_knowledge",
        description="One list method; kind selects the collection (#4282 row 4). Browse "
                    "and filter WITHOUT a text search. kind: claim (default) = Points "
                    "by pointKind/property filters, paged over a total order with "
                    "{results,total,hasMore}; source = every provenance Source with its "
                    "point count; source_reliability = one Source's derived reliability "
                    "(url required — recomputes and caches the derivation); batch = one "
                    "bundle's stamped artifacts with id, or the recent batch ids "
                    "without; namespace = installed pack namespaces with kind counts; "
                    "topic = one entity's topic profile (entity_id required); diary = an "
                    "agent's recent diary entries (agent required).",
        # ⛔ maintenance, NOT read: one arm refreshes a stored projection —
        # its `source_reliability` arm reaches the caching
        # `get_source_reliability`, which recomputes and re-caches `s.reliability` — and #4122
        # refuses a read-only hint over a declared read-through write (the declaration is
        # `READ_THROUGH_WRITE_METHODS` in `tests/tool_surface_capabilities.py`). A
        # `graphs:read` key can still call it: maintenance is the tier for exactly that
        # shape — it just does not auto-approve.
        risk="maintenance",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="list_knowledge",
    ),
    ToolDefinition(
        name="tortoise_check_confidence",
        id="surface.check_confidence",
        description="How confident the graph is — the confidence view, its recompute, "
                    "and its recall (#4282 row 5). Dispatch is by argument: claim_id = "
                    "one claim's EP posterior {mean,variance,alpha,beta}, and "
                    "include_provenance adds the chain behind it; topic = the dated "
                    "belief chain for a topic; session = what happened last session, "
                    "including its confidence changes; calibrate (or no selector) = the "
                    "graph-wide calibration audit; recompute=True = RE-DERIVE the "
                    "posterior by EP belief propagation (factors/evidence/anchors, "
                    "max_hops, rel_filter, direction); recall=True = what is true and "
                    "high-confidence right now, re-ranked by the multiplicative "
                    "confidence gate, with mode=state|gaps|subgraph|custom. ONE arm per "
                    "call. It is NOT "
                    "write-free: the claim_id arm reaches get_confidence, whose lazy "
                    "consistency pass dreams a dirty root, and recompute=True writes "
                    "posteriors by definition — which is why this door is tiered "
                    "maintenance rather than read.",
        # ⛔ maintenance, NOT read: one arm refreshes a stored projection through a write
        # — the `claim_id` arm reaches `get_confidence`, whose lazy `dream(dirty_only=True)`
        # writes `n.confidence` (the no-selector default answers from `calibrate_summary`,
        # a pure projection query that calls neither `dream` nor `get_confidence`) — and #4122
        # refuses a read-only hint over a declared read-through write (the declaration is
        # `READ_THROUGH_WRITE_METHODS` in `tests/tool_surface_capabilities.py`). A
        # `graphs:read` key can still call it: maintenance is the tier for exactly that
        # shape — it just does not auto-approve.
        risk="maintenance",
        # ⛔ NOT IDEMPOTENT, and the hint must say so. The maintenance TIER derives
        # `idempotentHint=True` (`_RISK_HINTS`), but this container's arms WRITE a value
        # that a retry re-derives: the `claim_id` arm reaches `get_confidence` (pinned
        # False in `tests/test_tool_risk_tiers.py` for exactly this), and `recompute=True`
        # absorbs `tortoise_compute_confidence`, whose own override records the #4122
        # measurement — a repeat call re-stores a re-derived score (0.693315 -> 0.693320).
        # The absorbed door carried its declaration; the arm carries its operation, so the
        # declaration has to move with it or a client that retries on `idempotentHint:
        # true` repeats a call that RETURNS A DIFFERENT ANSWER and writes again.
        # Fail-closed on ONE hint over five arms: an arm that is safe to retry cannot make
        # an advertised "safe to retry" true, and the arms that are not would make it false.
        idempotent=False,
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="check_confidence",
    ),
    ToolDefinition(
        name="tortoise_explore_connections",
        id="surface.explore_connections",
        description="Walk outward from a node through its links (#4282 row 8). "
                    "node_id = the entity-centric BFS from that node, neighbours "
                    "categorised by layer; node_id + include_content = the full "
                    "payload for one Point, every neighbour's text included; query = "
                    "resolve a natural-language query to the node it names, then walk "
                    "from it. hops bounds the walk (default 2). Every neighbour from "
                    "the BFS arm carries the traversed edge: _relationship (its "
                    "type), _idx, and _from/_to (#14852) — the edge's two endpoint "
                    "ids in the edge's own order, so which way it runs is readable "
                    "from the reply and not only from the order the nodes are listed "
                    "in. _from/_to are orientation-exact at any depth; a direction "
                    "token would not be, because a depth-2 neighbour's edge is "
                    "relative to the depth-1 node rather than to the one you asked "
                    "about.",
        risk="read",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="explore_connections",
    ),
    ToolDefinition(
        name="tortoise_review_link_candidates",
        id="surface.review_link_candidates",
        description="Connections found but not made — READ-ONLY (#4282 row 10). kind: "
                    "connections (default) = related-but-missing suggestions and "
                    "illogical/stale links, mode=add|prune|both with an optional scope; "
                    "dedup = the deduplication review queue (candidate_type=content|entity); "
                    "cross_lens = unverified cross-source candidate pairs. Nothing here "
                    "writes: accept a candidate by calling link_entities with its two "
                    "endpoints.",
        risk="read",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="review_link_candidates",
    ),
    ToolDefinition(
        name="tortoise_overview",
        id="surface.overview",
        description="Graph orientation in one call — consolidates the list_*/status/health/"
                    "taxonomy/structure zoo. section: taxonomy|structure|structure_check|"
                    "pointkinds|tags|sources|namespaces|graphs|topics|health|status|stale. "
                    "Omit section → compact combined summary. topics requires entity_id.",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches to legacy tools)
    ),
    ToolDefinition(
        name="tortoise_get",
        id="surface.get",
        description="Fetch a node by id — consolidates get_point/get_entity/get_operator/"
                    "get_events/get_session/get_governance. type: point|operator|entity|"
                    "event|session|events|governance. Omitted type → auto-detect by id "
                    "lookup (id|eventId|url, then session_id/sessionId).",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches to legacy tools)
    ),
    # ── The WRITE/MUTATE containers (#4282 Phase 2, #11609 lane B) ──────
    # Six approved target names (`tortoise/__all__.py` rows 20-26) as ONE tool each,
    # dispatching on the discriminator `docs/product/bridge-table.md` Part A records.
    # Every member keeps its handler FUNCTION and its `sdk_method` binding; only the
    # NAME retires (#3883), so a caller of a retired name still resolves through the
    # warning shim and gets exactly what it got before, plus the redirect.
    #
    # ⛔ THE RULE THAT KEEPS THIS HONEST: a member is retired only because its
    # container's handler DELEGATES to that member's handler. Each container body
    # below calls the legacy tool function, so the two doors cannot disagree about
    # behaviour — the same rule `tortoise_graph_overview` states for its sections.
    #
    # ⚠️ THREE of the recorded beta rows name TWO destinations for one group
    # (`update_knowledge` for the state, `list_knowledge` for the filter;
    # `adjust_relationship` for strength, `update_knowledge` for annotation), so the
    # SDK-level retirement of `promote_point` / `set_point_baseline` /
    # `annotate_operator` / `mitigate_operator` cannot cite a single approved
    # replacement and stays OPEN (bridge-table.md §D2c, sdk-rename-table.md §C3b).
    # Their MCP names retire here regardless: the bridge map is owner-approved and
    # places each of them in exactly one container.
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
    ToolDefinition(
        name="tortoise_supersede_knowledge",
        id="surface.supersede_knowledge",
        description="Replace a node with a successor, keeping the history. The arm follows "
                    "the OLD node's label: a Point gets a full supersede — CORRECTS edge, "
                    "outdated flag, and every edge moved from old to new; an Object/Subject "
                    "gets the family supersede — status='superseded' + supersededBy (the "
                    "successor's NAME) + supersededAt, no edge transfer. transfer_edges=None "
                    "(default, not supplied) takes that label-driven arm; True/False are "
                    "POINT-ONLY and are REFUSED on an Object/Subject rather than silently "
                    "dropped. dry_run=True previews with the same arm and the same "
                    "FAMILY-ARM checks, writes nothing, and reports the node count the "
                    "write would touch; it is NOT refusal parity on the hybrid shapes "
                    ":Object:Event / :Subject:Event / :Object:Source / :Subject:Source, "
                    "where the preview says would-supersede and the write refuses "
                    "(fail-closed; tortoise#13114).",
        risk="destructive",
        http_policy=True,
        sdk_method="supersede_knowledge",
    ),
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
    ToolDefinition(
        name="tortoise_refresh_confidence",
        id="surface.refresh_confidence",
        description="Recompute or seed a belief's confidence. Dispatches on SCOPE: "
                    "scope='dirty' (default) → dream the accumulated dirty subgraph; "
                    "scope='full' → whole-graph stabilization; scope='promote' → the "
                    "reviewer-gated draft→live promotion of point_id; "
                    "scope='baseline' → set point_id's Beta prior (alpha, beta). The two "
                    "scopes are stated as a parameter, never chosen silently.",
        risk="destructive",
        # #329, carried over with the container: whole-graph EP is CPU-heavy, so the
        # MCP surface excludes it for tenants and the REST route below is the
        # separately-budgeted path (MAX_DREAM_FULL_PER_HOUR, hosted_api). The policy
        # is the STRICTEST member's: `tortoise_dream` was `http_policy=False` and a
        # container that reaches it must be too. Disclosed consequence of the
        # #11609 lane B consolidation: `promote`/`baseline` are no longer ADVERTISED
        # over tenant HTTP MCP (they were) — the handler still answers them by name,
        # and the dream arms refuse over HTTP exactly as `tortoise_dream` did.
        http_policy=False,
        # SPLIT (disclosed), same reason as `tortoise_adjust_relationship`:
        # `promote_point` / `set_point_baseline` sit on a beta row that names two
        # destinations, so the SDK `def` waits on that ruling and this row is a custom
        # handler over the member handlers (`graph_overview`'s shape).
        sdk_method="",  # custom handler in mcp_server.py (dispatches per scope)

        # The REST route survives the container: this is the one HTTP door to whole-
        # graph EP and it is BUDGETED at the hosted layer, so retiring the tool row
        # must not retire the route with it.
        rest_spec=RestSpec(method="POST", path="/v1/dream"),
    ),
    ToolDefinition(
        name="tortoise_write_question",
        id="surface.write_question",
        # #15147 S6 — options are ENTITIES now and the decision is an Event, so the
        # text that taught `option`/`evidence` Points is replaced (≤300 chars: the
        # AX cap, `tests/test_tool_registry.py::TestDescriptionCap`).
        description="File a question with the options it weighs, the evidence, and "
                    "the outcome. Use for a low-stakes decision whose answer is "
                    "clear: one call records the menu, the evidence and what was "
                    "chosen. Pass `option_entities` when the options already "
                    "exist; omit it and one work item is created per option.",
        risk="write",
        http_policy=True,
        sdk_method="write_question",
    ),
    ToolDefinition(
        name="tortoise_record_decision",
        id="surface.record_decision",
        # #15147 S7 — no decision Point is created, so the text stops promising one.
        description="Record that a question was resolved — the human-approval "
                    "record. Use when a person approves an artifact: writes the "
                    "approval event and the `approvedBy` edges. The decision itself "
                    "is the event; no separate decision claim is created.",
        risk="write",
        http_policy=True,
        sdk_method="record_decision",
    ),
    ToolDefinition(
        name="tortoise_rank_options",
        id="surface.rank_options",
        # #15147 S9 — the read-only what-if. ⛔ NOT an arm of
        # `tortoise_check_confidence`: that tool PERSISTS (`recompute=True` writes
        # posteriors and edge messages), and a non-writing contract cannot live on a
        # writing tool (design §10.2). The boundary clause names that neighbour,
        # because it is the one an agent could otherwise pick by mistake.
        description="Rank the options a decision is weighing, against each other. "
                    "Use when choosing between candidates: returns a number per "
                    "option plus the basis it came from. The number is a what-if "
                    "for that decision, not this graph's belief — for a belief "
                    "about one claim, use `tortoise_check_confidence`.",
        risk="read",
        http_policy=True,
        # ⛔ PRIVATE binding, deliberately: the approval covers the TOOL, and the SDK
        # surface is separately owner-gated (AGENTS.md) — the `_belief_timeline`
        # shape. Adding a public `rank_options` would grow `sdk_public_methods` past
        # its 39-name pin without an approval entry that names it.
        sdk_method="_rank_options",
        app_resource_uri="ui://tortoise/decision-card.html",
    ),
    # ⛔ `tortoise_backfill_v25` is REMOVED from the MCP surface (#11609 batch 1, owner
    # ruling comment 6831894340): it targets ONTOLOGY v2.5 against a v3.13 schema, has no
    # destination in the approved 27-tool target, and no replacement. Its `ToolDefinition`
    # + handler are frozen in `archive/mcp-tools/b1-removed-no-destination/`. The SDK
    # method `backfill_v25` followed it one wave later: #12901 wave 1 deleted it from the
    # public SDK surface and froze the body in
    # `archive/sdk-methods/b2-sdk-retirement-wave-1/`.
    # ── Onboarding tools (#498/#499/#500) ─────────────────────────
    # ⛔ FIVE of the seven `onboarding_*` tools are REMOVED from the MCP surface
    # (#4282 Phase 3.2). Owner ruling 2026-09-22: the `run_onboarding` container
    # is DROPPED for `check_connection`, and its two tenant-visible reads are
    # REHOMED to the tenancy block (SDK/REST) — so the MCP loses them by design,
    # not by accident. Removed here: `tortoise_onboarding_demo_create`,
    # `tortoise_onboarding_state`, `tortoise_onboarding_seed`,
    # `tortoise_onboarding_github_connect`, `tortoise_onboarding_github_status`.
    #
    # NO capability is lost on the HOSTED surface — every one of these routes is
    # HAND-WRITTEN in `tortoise/hosted_api.py` (`POST /v1/demo`,
    # `GET|PATCH /v1/onboarding/state`, `POST /v1/onboarding/seed`,
    # `POST /v1/onboarding/github/connect`, `GET /v1/onboarding/github/status`).
    # ⚠️ SELF-HOST is narrower, and stated so the claim is not read as universal:
    # `tortoise/selfhost_api.py` serves only TWO of the five (`GET
    # /v1/onboarding/state`, `POST /v1/onboarding/seed`), so `demo_create` and the
    # two `github_*` tools are HOSTED-ONLY. A self-hosting operator loses the
    # demo-graph step; its fallback is the ordinary write path (file the demo
    # points with `tortoise_create_point`).
    # `tortoise_manage_sources` is the surviving
    # agent-callable source-management tool, and the two per-source switches it
    # replaced stay RETIRED (see `RETIRED_USE_INSTEAD`).
    ToolDefinition(
        name="tortoise_manage_sources",
        id="surface.manage_sources",
        description=(
            "Configure the memory sources this team uses (the ones Tortoise "
            "reads FROM). action: list|enable|disable; source: github_issues|"
            "github_documents|agent_sessions. list returns EVERY source with "
            "its current state and its default, in one call. enable/disable "
            "act only within the caller's own permission for this team — a key "
            "without graphs:write is REFUSED, never self-granted — and no "
            "action accepts, returns or echoes a credential: authorising "
            "GitHub stays a host/user-side step — the OAuth handshake is "
            "deliberately not an agent-callable operation (it runs from the "
            "dashboard, `POST /v1/onboarding/github/connect`). source is required "
            "for enable/disable and ignored by list. The two GitHub sources "
            "share ONE connection but have SEPARATE enable intent (#1924), so "
            "disable switches off only the named source and leaves the "
            "connection and the sibling source intact; that flag is intent-only "
            "today and the payload says so. "
            "agent_sessions is ON by default (an optional off-switch, #1927): "
            "disable stops recording; enable there reports already-on rather "
            "than changing a recorded default."
        ),
        risk="admin",
        http_policy=True,
        # Custom handler in mcp_server.py, following `tortoise_overview`'s
        # consolidation precedent (one entry point, dispatching). NO `rest_spec`
        # — per the ruling the tool sits ON TOP OF the existing endpoints
        # (POST /v1/index/github, /v1/index/docs, /v1/onboarding/session-recording)
        # and adds no live route of its own.
        sdk_method="",
    ),
    ToolDefinition(
        name="tortoise_onboarding_session_recording",
        id="surface.onboarding_session_recording",
        description="Toggle automatic session recording for this team (Q3).",
        risk="admin",
        http_policy=True,
        sdk_method="",
        rest_spec=RestSpec(method="POST", path="/v1/onboarding/session-recording"),
    ),
    ToolDefinition(
        name="tortoise_onboarding_github_index",
        id="surface.onboarding_github_index",
        description="Start background GitHub indexing of an org's issues/PRs (Q2).",
        risk="write",
        http_policy=True,
        sdk_method="",
        rest_spec=RestSpec(method="POST", path="/v1/index/github"),
    ),

    # ── #4282 Phase 2 — the SOURCES / MINE / SESSION containers ──────
    #
    # ⛔ APPENDED AT THE END OF THE LIST ON PURPOSE. Every entry above keeps its
    # line number, so the ~20 files that cite `tool_registry.py:NNNN` (including
    # `tools/surface_manifest.py` and the #9664 capstone pin) are NOT re-staled
    # by this batch. Inserting in the middle of the list is a cite migration,
    # not a feature, and it costs a whole repair round.
    #
    # Each name is an OWNER-APPROVED target row (`tortoise/__all__.py`). The
    # members they absorb were moved to `RETIRED_USE_INSTEAD` below in the SAME
    # change (#3883): they leave `tools/list` and still answer through the
    # warning shim with their original bodies. `sdk_method` names the SDK method
    # the container dispatches through — a binding that RESOLVES now (Part C1's
    # finding was that these rows had no `def` at all).
    ToolDefinition(
        name="tortoise_register_source",
        id="surface.register_source",
        description="Declare a source exists — the URL is its identity (#4282 row 14). "
                    "The one declaring door: the retired per-kind entry points "
                    "redirect here. `tier` (T0-T4) overrides the tier "
                    "the source KIND derives; `sourceDate` is the evidence-age clock. "
                    "An existing Source (URL collision) is never re-kinded.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="register_source",
    ),
    ToolDefinition(
        name="tortoise_manage_source_trust",
        id="surface.manage_source_trust",
        description="Set how far a source is trusted (#4282 row 18). Dispatch is BY "
                    "ARGUMENT: `tier=` (T0-T4) sets the credibility tier; `score=` with "
                    "`assessor=` and `rationale=` records an assessment (a "
                    "reputation-weighted Statement Point). Passing both is refused — "
                    "they are different writes. The one trust door — both former arms "
                    "(set a tier, or record a scored assessment) live here. Reads: "
                    "tortoise_graph_overview(section='sources').",
        risk="destructive",
        http_policy=True,
        sdk_method="manage_source_trust",
    ),
    ToolDefinition(
        name="tortoise_index_sources_from_directory",
        id="surface.index_sources_from_directory",
        description="Register a directory's files as sources — NOTHING is extracted "
                    "(#4282 row 15). The three older per-kind indexing doors "
                    "redirect here: `file_type='agent_session'` files a session "
                    "transcript and `file_type='doc'` a document corpus. "
                    "`extract_metadata` defaults PER ARM to the absorbed door's own "
                    "value (`true` for `agent_session` only) "
                    "and `llm_model` is forwarded on the arms that had it. "
                    "`file_type`: auto | "
                    "agent_session | meeting | doc. Batched and resumable "
                    "(progress_file). Returns the honest summary (file_count, indexed, "
                    "updated, skipped, failed, aborted, ignored, errors[], by_kind); "
                    "idempotent — re-runs converge to skipped. On a shared graph, give "
                    "each corpus a unique corpus_name (default = directory basename) to "
                    "avoid cross-corpus url collisions. EXCLUDED from tenant HTTP — "
                    "walks the server filesystem with a caller-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="index_sources_from_directory",
    ),
    ToolDefinition(
        name="tortoise_ingest_knowledge",
        id="surface.ingest_knowledge",
        description="Ingest & extract knowledge (#15761 row 16). Pass ONE of: "
                    "`text=`, `content_base64=`+`filename=`, `url=`, "
                    "`conversation=` (turns), or `items=` (batch). CONSENT "
                    "(#8547): `conversation=` needs `X-Tortoise-Capture: 1` "
                    "from client config; tell the user before you call.",
        risk="destructive",
        http_policy=True,
        sdk_method="ingest_knowledge",
    ),
    ToolDefinition(
        name="tortoise_mine_knowledge_from_session",
        id="surface.mine_knowledge_from_session",
        description="Retired forward into tortoise_ingest_knowledge (#15761, row 16). "
                    "Pass `conversation=` (session turns; CONSENT #8547: needs "
                    "`X-Tortoise-Capture: 1` from client config — tell the user before "
                    "you call) or `items=` (distilled batch).",
        risk="destructive",
        http_policy=True,
        sdk_method="ingest_knowledge",
    ),
    ToolDefinition(
        name="tortoise_mine_knowledge_from_directory",
        id="surface.mine_knowledge_from_directory",
        description="Mine a FOLDER of files, each by its own content type (#4282 row "
                    "17) — the batch form of tortoise_ingest_knowledge, not a "
                    "kind of indexing: this call EXTRACTS, "
                    "tortoise_index_sources_from_directory does not. It absorbs the "
                    "retired conversations-mining door. EXCLUDED from tenant HTTP — walks the "
                    "server filesystem.",
        risk="destructive",
        http_policy=False,
        sdk_method="mine_knowledge_from_directory",
    ),
    # ── #15195 — the CHOICE-SET door (owner-approved 2026-12-07) ──────────
    #
    # ⛔ APPENDED, for the same reason the #4282 batch above is: every entry
    # keeps its line number, so the files that cite `tool_registry.py:NNNN` are
    # not re-staled by a feature.
    #
    # WHY A DOOR AND NOT A `link_entities` ARM. `hasMember` is in the structural
    # vocabulary, so `tortoise_link_entities` used to mint a membership edge with
    # NO journal record — a set that has edges, prices nothing and never appears
    # in `browse`. That arm now REFUSES (see `link_entities`'s `hasMember`
    # guard) and this door is the one writer. It is also the shape the recorded
    # consolidation decision (#4282) requires: ONE door per question, selected by
    # a parameter — not four tools, and not an overloaded `link_entities`.
    ToolDefinition(
        name="tortoise_choices",
        id="surface.choices",
        description=(
            "Record and edit a SET of things that are alternatives, "
            "collaborators, or members of one arena. A set has a SOURCE (the "
            "thing they are alternatives FOR) and a WORD that says what the "
            "relationship is; the word alone decides how much belief the set "
            "carries, so there is no charge parameter.\n\n"
            "operation (default \"add\"): add | retire | merge. add records "
            "members (re-adding one changes nothing); retire ends memberships "
            "and DELETES the couplings and mitigation history that set recorded "
            "for them — the reply counts both; merge retires `retire` and adds "
            "`members` in one call — use it when two things became one.\n\n"
            "word — THREE, one per kind of belief: "
            "mutuallyExclusive (they cannot both hold, pick one: a company's "
            "RIVALS, or a decision's ALTERNATIVES — the source decides which "
            "reading), hasPart (the source is made of these), hasMember (these "
            "are members of the source: a market's participants, or those who "
            "collaborate with it). Synonyms are accepted and normalised, and the "
            "reply echoes the word it stored: competesWith and options mean "
            "mutuallyExclusive; participants and partner mean hasMember. "
            "`chosen` is NOT a word — what a decision settled is its "
            "`selectedIn` edges (see tortoise_link_entities). The same pair may "
            "be rivals in one set and collaborators in another: that is "
            "co-opetition, not a contradiction.\n\n"
            "members accepts ids or names. source may be omitted to mean \"us\" "
            "(the seeded organisation) — except for options/chosen, whose source "
            "is the decision. `set` addresses one set by id (the id "
            "graph_overview(section=\"choices\") prints) and is only accepted "
            "on retire.\n\n"
            "USE THIS, NOT tortoise_link_entities, for membership: a bare "
            "`hasMember` edge carries no set record and is refused. USE THIS, "
            "NOT tortoise_write_question, when a decision's options must be "
            "mutually EXCLUSIVE: write_question records IMPL support edges, this "
            "records the pick-one belief. To record what a decision SETTLED, use "
            "`link_entities('selectedIn', <option>, <decision>)` \u2014 one edge per "
            "chosen option, which also concludes it.\n\n"
            "To READ a landscape — our competitors, which sets a member shares "
            "with us, a decision's options and what it settled — call "
            "graph_overview(section=\"choices\")."
        ),
        # ⛔ `destructive`, not `write`: `operation="retire"` DELETES the operator Points
        # this set recorded (`_retire` -> `_delete_operators` -> `sdk._delete_point`) and
        # reports the distinct mitigations they carried as lost — the #4122 axis is the
        # caller's PERCEIVED risk, and "ends these memberships and deletes their couplings"
        # is the `destructiveHint: true` class the add-only `write` tier exists to exclude.
        # It shipped `write` in #15540; `test_the_write_set_is_additive_only` is the pin that
        # caught it. `add` (and `merge`'s add half) stay additive, but a tool carries ONE
        # tier, so its strongest arm decides it.
        risk="destructive",
        http_policy=True,
        # Served by the SDK's PRIVATE `_choice_set_write` seam on purpose: the
        # surface freeze counts TOOLS and PUBLIC methods, and the owner approved
        # the tool (27 -> 28), not a 40th public method.
        sdk_method="",
    ),

    ToolDefinition(
        name="tortoise_check_connection",
        id="surface.check_connection",
        description="What does this credential reach? (#4282 row 40 — programmatic, "
                    "returns a result, NOT a wizard). Omit key_id: connectivity, the "
                    "resolved graph + namespace, and this caller's own account. Pass "
                    "key_id: one credential's declared reach (graph, scopes, delegation "
                    "depth, revocation, expiry). Read-only. A key belonging to another "
                    "account and a key that does not exist give the SAME answer, so this "
                    "cannot be used to probe another tenant's key ids.",
        risk="read",
        http_policy=True,
        sdk_method="check_connection",
    ),

]


# ── Derived sets ─────────────────────────────────────────────────

def get_http_allowed() -> frozenset[str]:
    """Derive HTTP_ALLOWED from registry — zero manual sync."""
    return frozenset(t.name for t in TOOL_REGISTRY if t.http_policy)


def get_write_tool_names() -> frozenset[str]:
    """Derive the write-tool name set from each entry's `risk` tier.

    `writes` is a DERIVED permission (#4122): a tool needs `graphs:write` iff its
    tier is `write` / `destructive` / `admin`. This is the set `WRITE_TOOL_NAMES`
    and the read-velocity meter both consume, so a rename or a merge cannot leave
    the permission behind (#4170).

    Covers the SERVED set (#3883): a retired name still answers through the
    warning shim, so a write served under a retired name must not be recorded as
    a read. FOUR retired shims ARE writers (`tortoise_ingest_corpus`,
    `tortoise_index_sessions`, and the two #3540 onboarding retirements
    `tortoise_onboarding_github_index` / `tortoise_onboarding_session_recording`),
    so the served census (45) exceeds the live census (41) — the derivation over
    the served set is what keeps them counted, and it stops the census from
    silently shrinking when a live writer is retired.

    Both censuses moved 48/44 -> 45/41 in #4282 Phase 3.2, which deleted the
    three SERVED writers `tortoise_onboarding_github_connect` (admin),
    `tortoise_onboarding_seed` and `tortoise_onboarding_demo_create` (write).
    The four-shim / live gap is unchanged by that: the two #3540 retirements
    are still members of the four shims, so 45 - 41 = 4 still holds."""
    return frozenset(
        t.name for t in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY) if t.writes
    )


_TOOL_BY_NAME: dict[str, ToolDefinition] | None = None


def get_tool_by_name() -> dict[str, ToolDefinition]:
    """Registry indexed by tool name — the scope gate's single lookup.

    Retired entries are INCLUDED (#3883): a retired name still resolves and is
    still served (through the warning shim), so it must carry a permission the
    gate can read. Omitting them made the gate answer a scoped caller with
    "Unknown tool — denied" instead of the retirement warning.

    Cached: the registry is immutable after import, and this is on the
    per-tool-call hot path."""
    global _TOOL_BY_NAME
    if _TOOL_BY_NAME is None:
        _TOOL_BY_NAME = {t.name: t for t in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY)}
    return _TOOL_BY_NAME


# ── Adapters ────────────────────────────────────────────────────

# ── #9340: the optional `graph` tool argument ─────────────────
#
# The owner's 2026-10-22 decision on #9340 makes the graph a TOOL ARGUMENT,
# not a token claim: a graph is working context inside one workspace, so a
# connector selects it per call and the token stays (user, workspace, scope).
# The resolver + the reachability check live in `tortoise.mcp_auth`
# (`apply_graph_target`); these two declarations are the SURFACE half — which
# tools advertise the argument, and what the schema says it means — and they
# live here because this module owns the tool surface.
#
# **OVERRIDES:** the tenant-level consent scope used by most MCP connectors (a
# `graph_id` claim minted at consent) — see the decision comment on #9340 and
# `mcp_auth.apply_graph_target`'s note; binding the graph at consent would make
# a four-graph account addressable only by four connections and force a
# re-consent on every graph switch.

#: Tools that must NOT advertise (nor honour) the `graph` argument: they
#: already name a graph explicitly (`graph_id`), address the WORKSPACE rather
#: than a graph, or are the discovery surface itself. ONE constant, read by
#: both the schema extension below and the dispatch seam
#: (`mcp_server._take_graph_argument` for the strip + exclusion refusal,
#: `mcp_server._resolve_graph_argument` for the resolve/scope half), so the
#: advertised set and the honoured set cannot drift apart.
#:
#: ⛔ The WORKSPACE-level entries are not a judgement call: each one calls
#: `mcp_server._reject_graph_bound_mcp_org_surface`, which refuses whenever a
#: graph is selected. Advertising `graph` there would mean a connector that
#: selects a graph uniformly (the whole point of the argument) silently loses
#: pack install, sources management and every onboarding tool — and would be
#: told its credential is graph-bound when it is not. `tests/
#: test_9340_graph_tool_argument.py` derives exactly this set from the source
#: and reds if a new `_reject_graph_bound_mcp_org_surface` caller is added
#: without an entry here.
GRAPH_ARGUMENT_EXCLUDED: frozenset[str] = frozenset({
    "tortoise_list_graphs",          # the discovery surface — lists them all
    "tortoise_graph_set_recording",  # names its target with `graph_id`
    # workspace-level state (sources / onboarding) — see the note above
    "tortoise_manage_sources",
    "tortoise_onboarding_session_recording",
    "tortoise_onboarding_github_index",
})

#: The SUBSET of `GRAPH_ARGUMENT_EXCLUDED` that still WRITES to the workspace
#: DEFAULT graph, and is therefore DISCLOSED by #10084's seam.
#:
#: `GRAPH_ARGUMENT_EXCLUDED` answers ONE question — "does this tool take the
#: routing argument?" — and the disclosure used to read a second answer out of
#: it ("so it touches no graph"), which is false for these members. Each says the
#: opposite in its own body, and each rejects a graph-BOUND key outright
#: (`_reject_graph_bound_mcp_org_surface`), so `workspace-default` is the only
#: arm they can be on and the disclosure is true unconditionally:
#:   * `tortoise_onboarding_github_index` — "indexes into the DEFAULT graph".
#:   * `tortoise_manage_sources` — a `source` **enable** of a GITHUB source
#:     starts the index job that writes into that same default graph. The seam
#:     gates on that PAIR (`enable` + a `connection == "github"` source), not on
#:     `action != "list"`: `disable`, and both `agent_sessions` directions, write
#:     a control-plane flag through `_update_onboarding_state` into the org's
#:     onboarding `jsonb` — the IDENTICAL write `tortoise_onboarding_session_recording`
#:     makes, which this set keeps silent — so disclosing a graph for them was a
#:     self-contradiction that asserted a target the call never had (#10084
#:     review P2, `mcp_server._manage_sources_call_indexes_into_the_default_graph`).
#:
#: ⛔ The remaining excluded writer stays SILENT because it writes NO graph at
#: all, and a graph on it would be the wrong-graph claim this feature removes:
#: `tortoise_onboarding_session_recording` flips a control-plane flag.
#: (`tortoise_org_create` was the second such writer — it provisioned the
#: WORKSPACE — and left with the `GRAPH_ARGUMENT_EXCLUDED` row it sat in when
#: #11609 lane P12 archived it.)
#:
#: ⛔ #4282 Phase 3.2 removed the other three members this set used to carry
#: (`tortoise_onboarding_demo_create`, `tortoise_onboarding_seed` and
#: `tortoise_onboarding_github_connect`, which wrote no graph) together with the
#: rest of the dropped `run_onboarding` tools, so the set SHRANK rather than
#: changed meaning. A tool re-added here without that history re-derives the
#: disclosure for a call that no longer exists.
#:
#: Membership criterion, in one line: an excluded WRITE tool whose handler body
#: writes GRAPH DATA into the org default graph. The invariant the disclosure's
#: truthfulness rests on — every member rejects a graph-bound key, so it cannot
#: be on the `credential-graph` arm — is derived and pinned by
#: `tests/test_10084_graph_disclosure.py`
#: (`test_every_disclosed_excluded_writer_refuses_a_graph_bound_key`), not
#: assumed here.
GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET: frozenset[str] = frozenset({
    "tortoise_manage_sources",
    "tortoise_onboarding_github_index",
})

#: ⛔ The OPENING of this description is load-bearing, not prose (#10084). A model
#: shapes the call payload FROM this text, and a host may refuse a WRITE payload
#: that carries a routing argument: measured on the ChatGPT venue, a
#: `tortoise_create_point` carrying `graph` was blocked client-side while the same
#: call without it succeeded — and the blocked no-op form `graph="default"` is
#: the one this text used to bless as an equivalent alternative. The block is
#: value-independent (a non-existent graph id was refused the same way), so the
#: text does NOT promise that a non-redundant argument is safe.
#:
#: ⛔ The description states that `graph` is OPTIONAL — the FACT #9340 decided —
#: and states what omission means. It does not INSTRUCT omission as the form to
#: send (#10084 decision card, comment 6576482268 / `NOT-A-DECISION(10504, re-brief to the
#: optional-graph form)`): `tortoise_list_graphs()` returns flat names with no
#: `is_default`, so in a workspace with two or more graphs an "omit it" rule makes
#: the model GUESS, and the guess that rule rewards lands the write on the
#: default graph. The redundant no-op form `graph="default"` is still described
#: as what it is — the same target as omitting it — as a FACT, never as
#: permission to drop the argument.
#:
#: ⛔ The SEND rule is TARGET-based, never ask-based, and carries its anti-bypass
#: clause on purpose: "omit unless the user asked" would let a target established
#: by a system prompt or an earlier turn be omitted, and teaching that a host
#: refuses routing arguments invites the obvious retry — drop `graph` after a
#: block — which lands the write on the DEFAULT graph. That is the silent
#: wrong-graph write #9340 names as this feature's most likely failure.
#:
#: Two qualifications the wording must keep, both measured against the code (a
#: #10084 review round found the first draft without them):
#:   * OMISSION is only "the default" for an UNBOUND credential —
#:     `mcp_auth._get_org_sdk` opens a graph-bound key's OWN graph on the
#:     `mcp_auth.py::plan_graph_target(None) -> None` path, so an unqualified
#:     "omission targets the default" would tell a bound key's caller to omit
#:     its way into the WRONG graph.
#:   * The host observation is VALUE-INDEPENDENT and names its object — "a host
#:     may refuse a write that carries `graph`, whatever its value" — never
#:     "hosts refuse a routing argument", which the nearest-noun reading turns
#:     into the very drop-the-argument bypass the next sentence forbids.
#:   * The anti-bypass clause needs a STOP: a resend after a refusal is right
#:     (the venue's filter is intermittent), an unbounded loop is not, and the
#:     only acceptable exit is telling the user — never a retry with the
#:     argument dropped.
#:
#: What may change here is what the model is TOLD TO SEND, never what the surface
#: ACCEPTS: `graph` is still advertised and honoured everywhere it was
#: (`tests/test_10084_graph_argument_omit_first.py`).
#:
#: ⛔ BUDGETED, because this string is served ONCE PER ADVERTISING TOOL — the
#: parameter schema is copied onto every non-excluded tool, so every character
#: here costs `N_tools x len` in the payload a client sends (and, on the venue
#: #10084 is about, in the payload that was being refused). The rationale for
#: `graph` being a per-call argument rather than a connection binding is NOT
#: operative instruction, so it lives once in `mcp_server._MCP_INSTRUCTIONS`
#: (the server `instructions` field, sent once per session) instead of here.
#: `tests/test_10084_graph_argument_omit_first.py` pins the ceiling so the
#: rationale cannot drift back in one well-meaning paragraph at a time.
GRAPH_ARGUMENT_DESCRIPTION = (
    "Optional graph to act on: this parameter MAY be omitted. Omitting it is legal, "
    "and for a workspace credential, omission targets the default graph (a graph-bound "
    "credential's omission stays on its own graph, never on the default) — that is what "
    "omission MEANS, not a form to prefer. "
    "An explicit `graph=\"default\"` targets the same graph as omitting it (a "
    "graph-bound credential is refused rather than re-pointed); a host may refuse a "
    "write call that carries `graph` whatever its value (measured on the ChatGPT "
    "venue), which is a fact about hosts, never permission to drop the argument. "
    "If the graph you are acting on is NOT this workspace's default, SEND it — "
    "including when a host has already refused an earlier call. Never drop `graph` to "
    "get a write through: the write would land on the default graph instead of the one "
    "asked for. If the refusal repeats with the graph you were asked for, stop and tell "
    "the user which graph was refused — never retry with `graph` dropped. "
    "Accepts, in order of preference: the graph's id, the namespace string "
    "`tortoise_graph_overview(section=\"graphs\")` returns for it (e.g. "
    "`org_<workspace>_<graph_id>` — listings report namespaces, not ids), "
    "or its name when unique in this workspace. An unknown, "
    "ambiguous, deleted or other-workspace graph is refused. Any graph OTHER "
    "than `default` needs a HOSTED workspace connection: a stdio or self-host "
    "server has no workspace graph set to resolve a name or id against, so it "
    "refuses one rather than guessing a target."
)


#: The served help for `tortoise_search_knowledge`'s `scope=` — the ONE clause that
#: replaces the eight-hundred-token how-to the description used to carry (#15521).
#: Short on purpose: it states the closed set, which value is the default, and what
#: each means, which is everything a caller needs to CHOOSE. The worked phrasings
#: live in `state_intent.ROUTING_DOC`.
#:
#: ⛔ THE SET IS NOT RESTATED HERE. It is `state_intent.SCOPES` — the same tuple the
#: SDK validates against — because a second literal is a second home, and the served
#: `enum` could then advertise a value the read refuses (or omit one it accepts)
#: with nothing red. The first cut DID carry a local tuple (#15563 review, P2).
#:
#: ⛔ `history` SAYS IT IS AN ENUMERATION. It maps to `ended_scope`, which cannot
#: apply a `query`; the door refuses that combination, so the help must not promise
#: a text search over that population — a caller who reads "the ended records" and
#: passes their question meets a refusal instead of an answer.
#:
#: ⛔ AND THE OTHER ARMS' READ IS NOT "THE LIVE GRAPH". It said so, and the same
#: schema's `include_retracted` field says the opposite — on `full_text`/`tag` the
#: alias is the ONLY ended-rows switch — while `_suggest_entry_points`' CONTAINS
#: stage carries no status filter at all (measured: a retracted claim is returned by
#: a text match on the default `entry_points` read). The clause now names the read
#: each arm actually serves, which is also why `current` on those arms is not a
#: promise of a live page.
SEARCH_SCOPE_HELP = (
    f"Which population to answer from: `{SCOPE_CURRENT}` = the live graph only "
    f"(naming it stops a history-shaped question being routed) — UNLESS "
    f"`include_retracted=True` is also set, whose own label makes it the deprecated "
    f"spelling of `'{SCOPE_ALL}'` and which resolves the read to BOTH populations; "
    f"OMIT it for the "
    f"default read, which still routes one in `mode='hybrid'` — the only arm whose "
    f"PAGE is the routed population (`entry_points` routes and then drops those rows; "
    f"`issue_insight` can still surface one through its own relevance gate). The "
    f"advertised `default: {SCOPE_CURRENT}` is "
    f"the schema's spelling for \"not supplied\": naming it is a CHOICE, and it "
    f"suppresses that route. `{SCOPE_HISTORY}` = the ENDED point/object/subject "
    f"records (withdrawn/superseded/closed), ENUMERATED — it takes no `query`; "
    f"`{SCOPE_ALL}` = both, and the value that answers a TEXT question across "
    f"them — but only in `mode='hybrid'`: the other arms REFUSE `'{SCOPE_HISTORY}'` "
    f"and `'{SCOPE_ALL}'` (they have no population to name) and serve their own read — "
    f"the live graph by default, with `include_retracted` reaching the ended rows on "
    f"`full_text`/`tag` and a text or relevance match able to return one on "
    f"`entry_points`/`issue_insight`. "
    f"An unknown value is refused naming the set. On `mode='hybrid'`, a "
    f"history-shaped question with `scope` omitted or `'{SCOPE_CURRENT}'`, on a "
    f"`point`/`object`/`subject` family and without `include_retracted`, also "
    f"returns a one-line `scopeNote` naming the word that reaches the ended records.")

#: `include_retracted` is the door's OLD spelling of `scope='all'` (owner decision
#: 2026-12-07, condition 2: "do not leave two spellings unlabelled"). The schema
#: says BOTH things — that it still works, and that it is the old spelling — so a
#: caller reading the tool cannot mistake the overlap for two different capabilities.
#:
#: ⛔ THE LABEL IS `state_intent`'s CONSTANT, not a second sentence: the first cut
#: defined the constant, exported it, and served a DIFFERENT wording, so the two
#: could drift with nothing red (#15563 review, P2).
SEARCH_INCLUDE_RETRACTED_HELP = INCLUDE_RETRACTED_IS_DEPRECATED_ALIAS


def _with_search_scope_help(tool: Any, name: str) -> Any:
    """Author the served schema for the search door's population switches (#15521).

    ⛔ WHY A SCHEMA AUGMENTATION AND NOT A DOCSTRING `Args:` SECTION: the entry's
    `description=` is explicit, and the handler's `scope` default is `None` (so an
    OMITTED word is distinguishable from an explicit `scope='current'` — see
    `mcp_server.tortoise_search_knowledge`). The APPROVED served shape is
    `scope="current"`, so this writes the property out in full: a closed `enum`, the
    default the decision specified, and the help. Doing it here rather than in the
    signature keeps the handler's own default free to be the sentinel it needs.

    The same call labels `include_retracted` as the deprecated alias — one place, so
    the two spellings cannot be left unlabelled (owner decision 2026-12-07, cond. 2).

    Scoped by NAME: only `tortoise_search_knowledge` declares either property, so an
    unattached call is a no-op rather than an error (a future rename must not crash
    registration).
    """
    if name != "tortoise_search_knowledge":
        return tool
    parameters = dict(getattr(tool, "parameters", None) or {})
    properties = dict(parameters.get("properties") or {})
    if "scope" not in properties:
        return tool
    properties["scope"] = {
        "type": "string",
        "enum": list(SCOPES),
        "default": SCOPE_CURRENT,
        "description": SEARCH_SCOPE_HELP,
    }
    if "include_retracted" in properties:
        _retracted = dict(properties["include_retracted"])
        _retracted["description"] = SEARCH_INCLUDE_RETRACTED_HELP
        properties["include_retracted"] = _retracted
    parameters["properties"] = properties
    return tool.model_copy(update={"parameters": parameters})


def _with_write_question_open_choice(tool: Any, name: str) -> Any:
    """Advertise `choice: int | None = None` on `tortoise_write_question`.

    Schema-only widening (same pattern as `_with_search_scope_help`): the
    registered handler's fingerprint and `served_attributes` are pinned by the
    frozen `config/surface-manifest.yml`, so the served default/nullable shape
    is authored here instead of in the handler's signature. The handler accepts
    an omitted/None choice at runtime through the SDK's open-decision arm.
    """
    if name != "tortoise_write_question":
        return tool
    parameters = dict(getattr(tool, "parameters", None) or {})
    properties = dict(parameters.get("properties") or {})
    if "choice" not in properties:
        return tool
    properties["choice"] = {
        "anyOf": [{"type": "integer"}, {"type": "null"}],
        "default": None,
        "title": "Choice",
        "description": (
            "0-indexed option index, or null/omitted to file an OPEN decision "
            "(no selection)."
        ),
    }
    required = [
        r for r in (parameters.get("required") or []) if r != "choice"
    ]
    parameters["properties"] = properties
    parameters["required"] = required
    return tool.model_copy(update={"parameters": parameters})


def _with_graph_argument(tool: Any, name: str) -> Any:
    """Advertise the optional `graph` parameter on a registered tool (#9340).

    Applied to the registered Tool's JSON schema, never to the handler's
    signature: `served_attributes` / the code fingerprint in
    `config/surface-manifest.yml` are derived from the HANDLER, and a per-tool
    signature edit would re-stamp every row of an owner-reviewed baseline for
    one uniform argument. The parameter is honoured centrally, at the single
    dispatch point (`mcp_server._take_graph_argument` strips it and refuses it
    on an excluded tool; `mcp_server._resolve_graph_argument` resolves and
    scopes the request), so this declaration and the behaviour cannot disagree.

    `GRAPH_ARGUMENT_EXCLUDED` tools keep their schema untouched; a caller that
    sends the argument to one of them is refused centrally, so an excluded tool
    never silently ignores it.
    """
    if name in GRAPH_ARGUMENT_EXCLUDED:
        return tool
    parameters = dict(getattr(tool, "parameters", None) or {})
    properties = dict(parameters.get("properties") or {})
    if "graph" in properties:
        return tool
    properties["graph"] = {
        "type": "string",
        "description": GRAPH_ARGUMENT_DESCRIPTION,
    }
    parameters["properties"] = properties
    return tool.model_copy(update={"parameters": parameters})


class FastMCPAdapter:
    """Register all TOOL_REGISTRY entries on a FastMCP instance via add_tool().

    Replaces the 58 @mcp.tool() decorators with a single adapter call.
    Tool function bodies remain in mcp_server.py as module-level callables;
    this adapter wraps each via FunctionTool.from_function() and registers
    them through mcp.add_tool().

    Registration is additive-only: entries whose name is ALREADY on the mcp
    instance (stale @mcp.tool() decorators, other registration paths) are
    skipped, never replaced — see register_all (#2204 dedupe).

    Usage (in mcp_server.py):
        adapter = FastMCPAdapter(mcp)
        adapter.register_all(TOOL_REGISTRY, _handler_map)
    """

    def __init__(self, mcp: Any) -> None:
        self._mcp = mcp

    def register_all(self, registry: list[ToolDefinition], handlers: dict[str, Callable]) -> None:
        """Register every registry entry as an MCP tool, skipping names that
        are already registered on the mcp instance.

        The skip (#2204 dedupe) covers stale @mcp.tool() decorator
        registrations and any other registration path that ran first —
        fastmcp's default on_duplicate="warn" would otherwise log
        "Component already exists" and REPLACE the existing tool at import
        time. Skipped entries are still served; they are simply served by
        whichever registration happened first.

        Args:
            registry: TOOL_REGISTRY list of ToolDefinition entries.
            handlers: dict mapping tool_name → callable function body.
        """
        from fastmcp.tools import FunctionTool

        missing = [e.name for e in registry if e.name not in handlers]
        if missing:
            import logging
            logging.getLogger(__name__).warning(
                "FastMCPAdapter: %d registry entries have no handler — skipped: %s",
                len(missing), ", ".join(sorted(missing)),
            )
        for entry in registry:
            handler = handlers.get(entry.name)
            if handler is None:
                continue
            # #2204: skip names already registered on the mcp instance (stale
            # @mcp.tool() decorators / other registration paths). fastmcp's
            # default on_duplicate="warn" logs "Component already exists" and
            # REPLACES — double registration at import is pure noise, and
            # replacing a live tool is never intended when the first
            # registration came from an identical decorator. Sync existence
            # check via the local provider's component store (get_tool is
            # async; _components is keyed "tool:<name>@..." — scanning by
            # component name avoids the key format). getattr-guarded so an
            # upstream layout change degrades to a duplicate warning, never
            # a crash.
            _provider = getattr(self._mcp, "_local_provider", None)
            _components = getattr(_provider, "_components", None)
            if _components is not None:
                _dup = any(
                    getattr(c, "name", None) == entry.name
                    for c in _components.values()
                )
                if _dup:
                    continue
            from fastmcp.apps import AppConfig, app_config_to_meta_dict

            tool_meta = (
                {"ui": app_config_to_meta_dict(AppConfig(resource_uri=entry.app_resource_uri))}
                if entry.app_resource_uri
                else None
            )
            tool = FunctionTool.from_function(
                handler,
                name=entry.name,
                description=entry.description,
                annotations=entry.annotations,
                meta=tool_meta,
            )
            tool = _with_graph_argument(tool, entry.name)
            tool = _with_search_scope_help(tool, entry.name)
            tool = _with_write_question_open_choice(tool, entry.name)
            self._mcp.add_tool(tool)


# ── REST endpoint classification (Gate 3 pre-step, #454) ─────────
# 9 REST tool-ops classified for the FastAPIRouterAdapter:
#
# | REST endpoint            | SDK-backed? | Registry entry      | RestSpec            |
# |--------------------------|-------------|---------------------|---------------------|
# | POST /v1/points          | YES         | tortoise_create_entity | populated above   |
#   ⛔ #11609 lane P1: this row named `tortoise_create_point` until the door retired.
#   The spec MOVED with the door's absorption (`create_entity`'s `type="point"` arm
#   answers the capability), the same move `POST /v1/dream` made from
#   `tortoise_dream` to `tortoise_refresh_confidence`. The route the SERVERS serve is
#   hand-written and unchanged (`hosted_api.py`'s `@app.post("/v1/points")`,
#   `selfhost_api.py`'s router).
# | GET  /v1/points          | RAW CYPHER  | (no SDK method)     | — extract list_points |
# | GET  /v1/points/{id}     | RAW CYPHER  | (differs from sdk.get_point) | — extract |
# | POST /v1/dream           | YES         | tortoise_dream      | populated above    |
# | GET  /v1/search          | YES         | tortoise_search     | populated above    |
# | POST /v1/sessions        | RAW CYPHER  | (content_hash dedup bug — filed as tortoise#490) | — extract capture_session |
# | GET  /v1/sessions        | RAW CYPHER  | (no SDK method)     | — extract list_sessions |
# | GET  /v1/context         | YES         | tortoise_session_context | populated above |
# | GET  /v1/issue-insight   | YES         | tortoise_issue_insight | populated above |
#
# Raw-Cypher ops are NOT added to the registry (no SDK method to register).
# Gate 3 pre-step: extract SDK methods for list_points/get_point_by_id/
# capture_session/list_sessions OR keep them hand-written in hosted_api.py
# and document the drift (control-plane-style). capture_session dedup bug
# tracked as tortoise#490.
#
# Control-plane endpoints (/internal/*, /v1/team*, /v1/team/keys) stay
# hand-written — out of registry scope per the epic scope guard.


class FastAPIRouterAdapter:
    """Register REST tool-ops from the registry onto a FastAPI APIRouter.

    Reads entries with rest_spec populated and registers routes. Surface
    policies (audit logging, org limits, dream enqueue) stay in the route
    handlers — the adapter only wires registration.

    Raw-Cypher ops (list_points, get_point, capture_session, list_sessions)
    have NO sdk_method — they are registered via handler_override with their
    existing hosted_api handler functions, OR kept hand-written in
    hosted_api.py with drift documented (Gate 3 pre-step decision).
    """

    def __init__(self, router: Any) -> None:
        self._router = router

    def register_all(self, registry: list[ToolDefinition],
                     handlers: dict[str, Callable]) -> None:
        """Register every rest_spec entry as a route.

        Args:
            registry: TOOL_REGISTRY entries.
            handlers: dict mapping tool_name → FastAPI route handler callable.
        """
        for entry in registry:
            if entry.rest_spec is None:
                continue
            handler = handlers.get(entry.name)
            if handler is None:
                continue
            self._router.add_api_route(
                entry.rest_spec.path,
                handler,
                methods=[entry.rest_spec.method],
                response_model=entry.rest_spec.response_model,
                name=entry.name,
            )


# ── Tool curation groups (#523) ──────────────────────────────────
# Role-scoped grouping so agents can be served a curated subset (tool-selection
# accuracy degrades past ~20 tools). Groups:
#   memory    — point CRUD, queries, confidence, search
#   reasoning — structure checks, EP, analysis, taxonomy, provenance
#   graph     — operators, entities, events, edges
#   sessions  — session context, indexing, search
#   sources   — sources, documents, corpus ingestion
#   journal   — checkpoints, diary, decisions, approvals
#   admin     — status, health, orgs, governance, migrations
#   onboarding — hosted onboarding flows

GROUP_BY_NAME: dict[str, str] = {
    # memory
    "tortoise_create_point": "memory", "tortoise_update_point": "memory",
    "tortoise_update": "memory",
    "tortoise_get_point": "memory",
    # ⛔ `tortoise_query` left this map in #11609 lane P12 with the registry row it
    # classifies — its two served aliases below keep their groups, and those are what a
    # telemetry reader still resolves.
    "tortoise_paginated_query": "memory", "tortoise_query_points_by_tag": "memory",
    "tortoise_delete_point": "memory", "tortoise_delete": "memory",
    "tortoise_delete_knowledge": "memory",
    "tortoise_get_historical_knowledge": "memory",
    "tortoise_link_entities": "graph",
    "tortoise_poll_events": "sessions",
    "tortoise_supersede": "memory",
    "tortoise_invalidate": "memory", "tortoise_retract_point": "memory",
    "tortoise_list_tags": "memory",
    "tortoise_list_pointkinds": "memory", "tortoise_search": "memory",
    "tortoise_expand_relationships": "memory",
    "tortoise_recall": "memory",
    "tortoise_issue_insight": "memory",
    "tortoise_mine_conversations": "mining",
    "tortoise_list_dedup_candidates": "review",
    "tortoise_approve_merge": "review",
    "tortoise_promote_point": "review",
    "tortoise_belief_timeline": "memory",
    "tortoise_compute_confidence": "memory", "tortoise_get_confidence": "memory",
    "tortoise_set_point_baseline": "memory", "tortoise_calibrate_summary": "memory",
    "tortoise_suggest_entry_points": "memory",
    # reasoning
    "tortoise_check_structure": "reasoning", "tortoise_validate_domain": "reasoning",
    "tortoise_summarize_structure": "reasoning",
    "tortoise_graph_overview": "reasoning",
    "tortoise_overview": "reasoning",
    # #11609 Phase 2 — the READ/QUERY containers. Grouped by the QUESTION they
    # answer, not by the discriminator they dispatch on: a container that lands in
    # the wrong curation group is invisible to exactly the role-scoped surface that
    # needed it (the #1727 lesson).
    "tortoise_search_knowledge": "memory",
    "tortoise_list_knowledge": "memory",
    "tortoise_check_confidence": "memory",
    "tortoise_explore_connections": "reasoning",
    "tortoise_review_link_candidates": "reasoning",
    "tortoise_traverse": "reasoning", "tortoise_entity_profile": "reasoning",
    "tortoise_taxonomy": "reasoning",
    "tortoise_list_topics": "reasoning", "tortoise_provenance": "reasoning",
    "tortoise_stale": "reasoning", "tortoise_dream": "reasoning",
    "tortoise_review_connections": "reasoning",
    "tortoise_find_cross_lens_candidates": "reasoning",
    # ── The WRITE/MUTATE containers (#4282 Phase 2, #11609 lane B) ────────────
    # Each is grouped where its absorbed members already sat, so a role-scoped
    # server that served `tortoise_update_point` still serves the container that
    # now answers for it.
    "tortoise_update_knowledge": "memory",
    "tortoise_supersede_knowledge": "memory",
    "tortoise_adjust_relationship": "graph",
    "tortoise_refresh_confidence": "reasoning",
    "tortoise_write_question": "journal",
    "tortoise_record_decision": "journal",
    # #15147 S9: a decision-scoped READ that returns a ranking, not a status —
    # grouped with the reasoning reads a role-scoped surface needs it for.
    "tortoise_rank_options": "reasoning",
    # graph
    "tortoise_create_operator": "graph", "tortoise_annotate_operator": "graph",
    "tortoise_get_operator": "graph", "tortoise_mitigate_operator": "graph",
    "tortoise_operator_action": "graph",
    "tortoise_get": "graph",
    "tortoise_create_subject": "graph", "tortoise_create_object": "graph",
    "tortoise_create_event": "graph", "tortoise_create_entity": "graph",
    "tortoise_get_events": "graph",
    "tortoise_create_edge": "graph", "tortoise_get_entity": "graph",
    "tortoise_update_entity": "graph", "tortoise_delete_entity": "graph",
    "tortoise_list_sources": "sources", "tortoise_create_source": "sources",
    "tortoise_create_document": "sources", "tortoise_ingest_corpus": "sources",
    # sessions
    "tortoise_session_context": "sessions", "tortoise_get_session": "sessions",
    "tortoise_index_sessions": "sessions", "tortoise_search_sessions": "sessions",
    "tortoise_list_graphs": "sessions", "tortoise_list_namespaces": "sessions",
    "tortoise_events_poll": "sessions",  # #432 CDC/subscription — not a memory tool
    # #1727 (Task 13): the session-capture filing tool groups under
    # "sessions" (else it falls to the "memory" default and is filtered out
    # of sessions-group surfaces — pinned by test_session_tool_grouped_sessions).
    "tortoise_session_capture": "sessions",
    # #2302: the per-graph recording override write rides the sessions
    # curation group with capture + graph listing (graph recording settings
    # are session-capture management state).
    "tortoise_graph_set_recording": "sessions",
    # journal
    "tortoise_checkpoint": "journal", "tortoise_diary_write": "journal",
    "tortoise_diary_read": "journal", "tortoise_file_decision": "journal",
    "tortoise_file_human_approval": "journal",
    # admin
    "tortoise_status": "admin", "tortoise_health": "admin",
    "tortoise_get_governance": "admin",
    # onboarding
    # #3540 ruling B: the consolidated source-management tool. The two
    # per-source switches it replaces keep their entries (they are RETIRED via
    # RETIRED_USE_INSTEAD, so they resolve and warn) and therefore keep their
    # group mapping too.
    "tortoise_manage_sources": "onboarding",
    "tortoise_onboarding_session_recording": "onboarding",
    "tortoise_onboarding_github_index": "onboarding",
    # #4282 Phase 2 — the SOURCES / MINE / SESSION containers. Same families as
    # the members they absorbed, so a curated view keeps the shape its readers
    # already navigate by (the absorbed names keep THEIR entries below/above — a
    # retired entry still renders).
    "tortoise_register_source": "sources",
    "tortoise_manage_source_trust": "sources",
    "tortoise_index_sources_from_directory": "sources",
    "tortoise_ingest_knowledge": "sessions",
    "tortoise_mine_knowledge_from_session": "sessions",
    "tortoise_mine_knowledge_from_directory": "mining",
    "tortoise_check_connection": "onboarding",
}


# ── Retired names (#3883 / #3863) ─────────────────────────────────────────
# A name in this mapping is RETIRED: it is not in TOOL_REGISTRY, so it is not
# registered as an MCP tool and never appears in `tools/list`. It is NOT gone —
# `_RetiredToolTransform` in mcp_server.py resolves it on `get_tool` and serves
# a shim that answers exactly as the live tool did AND warns the caller, naming
# the replacement. That is the #3836 (b) decision: a retired name keeps working
# and tells us who still calls it.
#
# The handler FUNCTION (mcp_server.py) and the SDK METHOD (sdk.py) both stay: the
# consolidating tool calls the function internally, so retiring the NAME loses no
# capability.
#
# Retiring a name SHRINKS the agent-facing surface, so it is a surface change:
# `tools/surface-guard.py` requires every name here to be recorded in the
# frozen baseline's `retired:` block, and re-cut by a human, exactly as an
# addition requires approval.
RETIRED_USE_INSTEAD: dict[str, str] = {
    # Tier 1 — `tortoise_get_entity` is the canonical fetch-by-id tool; the
    # per-type getters and `tortoise_get` are redundant names for it.
    #
    # ⚠ This direction is an OWNER DECISION, not an implementation preference:
    # `docs/product/canonical-mcp-tools.md` (approved, approval_pr 4120) rules
    # that `tortoise_get_entity` must NOT be retired and that the map must
    # retire `tortoise_get` in its place. Retiring the pair the other way sends
    # every caller of `get_entity` to a name that is itself retired — a churn
    # loop — which is why the pointers below name `tortoise_get_entity`.
    "tortoise_get_point": 'tortoise_get_entity(id, type="point")',
    "tortoise_get": 'tortoise_get_entity(id, type=...)',
    "tortoise_get_events": 'tortoise_get_entity(None, type="events")',
    "tortoise_get_operator": 'tortoise_get_entity(id, type="operator")',
    "tortoise_get_governance": 'tortoise_get_entity(id, type="governance")',
    # Tier 1 — `tortoise_graph_overview` is the approved container for the whole
    # orientation family (#4282 row 6, `docs/product/canonical-mcp-tools.md`).
    # `tortoise_overview` retires INTO it and the seven pointers that used to name
    # `tortoise_overview(section=...)` name the container directly: a replacement
    # must RESOLVE in one hop. GitHub's own `DeprecatedToolAliases` states the same
    # limit (aliases are not transitive), and a chain here would send a caller of
    # `tortoise_health` to a name that is itself retired.
    "tortoise_overview": 'tortoise_graph_overview(section=...)',
    "tortoise_list_pointkinds": 'tortoise_graph_overview(section="pointkinds")',
    "tortoise_list_tags": 'tortoise_graph_overview(section="tags")',
    "tortoise_list_sources": 'tortoise_graph_overview(section="sources")',
    "tortoise_taxonomy": 'tortoise_graph_overview(section="taxonomy")',
    "tortoise_health": 'tortoise_graph_overview(section="health")',
    "tortoise_status": 'tortoise_graph_overview(section="status")',
    # `days`/`limit` are shown for the same reason `point_kinds` is: the door took them
    # (`tortoise_stale(days=30, limit=50)`), so a migrating caller that omits them silently
    # narrows its window and row cap.
    "tortoise_stale": 'tortoise_graph_overview(section="stale", days=..., limit=...)',
    # #4282 row 6 — the remaining four members the approved container absorbs. Each
    # was reachable only as its own tool; the section names above are the container's
    # own dispatch values, so every pointer names a call that resolves.
    #
    # The destinations come from `tools/bridge_table.py`'s authored Phase-0.1 map, which
    # is the finer-grained record where the two disagree: `tortoise_issue_insight` goes to
    # `search_knowledge`, and `tortoise_list_graphs` / `_namespaces` / `_topics` go to the
    # tenancy block and to `list_knowledge` respectively. ⛔ All four are RETIRED at this
    # head, in the batch that made each destination live: `issue_insight` in #11609 lane P6,
    # `list_graphs` in lane P7, `list_namespaces` in lane P11, and `list_topics` with it
    # (`tortoise_list_knowledge(kind="topic")`). `tortoise_check_structure` was the last of
    # this family to go: it was held longest because it is the one member with a WRAP
    # envelope, so it carried the #8482 failure repair a `-> Any` container could not — and
    # it retired in lane P11, the batch that made `_row_section_envelope` build that same
    # envelope at the container boundary (see `tortoise_graph_overview`'s docstring).
    # `docs/product/canonical-mcp-tools.md` describes them as absorbed transitively
    # through `overview`; the authored map names where each capability actually lands, and
    # that is the one `tools/mcp_rename_table.py` cross-checks against.
    "tortoise_summarize_structure": 'tortoise_graph_overview(section="structure")',
    "tortoise_validate_domain": 'tortoise_graph_overview(section="validate_domain", domain=...)',
    # `point_kinds` is shown, not dropped: a caller migrating an `audit(point_kinds=[...])`
    # call must keep its scope, and calling the container without it audits the whole
    # graph (different per-check counts, different `exit_code`).
    "tortoise_audit": 'tortoise_graph_overview(section="audit", point_kinds=...)',
    "tortoise_dream_health": 'tortoise_graph_overview(section="dream_health")',
    # ── #11609 Phase 2 — the READ/QUERY family retires into its containers ──
    # Each pointer names the CONTAINER and the discriminator value that answers the
    # question, and every one resolves in ONE hop (aliases are not transitive —
    # GitHub's own `DeprecatedToolAliases` states the same limit). A member retires
    # only in the batch that lands the container covering it, so no pointer ever
    # names a replacement that does not exist.
    # ⛔ SIX of this family's members were DELIBERATELY NOT retired at the time this block
    # was written, for the reason #10914 recorded for `tortoise_check_structure`:
    # `search_sessions`, `suggest_entry_points`, `list_batches`, `list_namespaces`,
    # `diary_read` and `expand_relationships` all declare a LIST envelope (`-> list[dict]`),
    # which is what carried the #8482 failure repair, and their containers return `Any`.
    # ⛔ THEY ARE NO LONGER LIVE: #11609 lane P11 retired all six FORWARD, in the batch that
    # made the reason false by applying `_row_section_envelope` at the containers' list
    # arms — the hand-built envelope is what carries the repair now. The property is
    # asserted on the wire (not inferred from the doors' existence) by
    # `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`.
    # ⛔ `tortoise_issue_insight` and `tortoise_session_context` USED to sit above, held by
    # "retiring the registry entry deletes its REST route with it". That reason was
    # MEASURED FALSE (#11609 lane P4, `docs/architecture/11609-STRUCTURAL-BLOCKERS.md`
    # §1.5): the only thing that would derive a route from a `rest_spec`
    # (`FastAPIRouterAdapter.register_all`) is instantiated in NO product module, and the
    # two served routes are hand-written decorators in `hosted_api.py` / `selfhost_api.py`
    # that call the SDK directly — so the row going changes nothing on the wire. Both
    # retire FORWARD here, in the batch that makes the reason false, into the container
    # arms that already carry their capability (see the P6 block near the end of this map).
    "tortoise_list_topics": 'tortoise_list_knowledge(kind="topic", entity_id=...)',
    # `include_provenance` is named because it is what makes the two answers equal:
    # the confidence read alone is not the chain.
    "tortoise_provenance": 'tortoise_check_confidence(claim_id, include_provenance=True)',
    # Members that carry NO `rest_spec` AND no wrap-envelope repair record, so retiring
    # them removes no REST route and no list envelope: purely the MCP consolidation this
    # batch is for. ⛔ `tortoise_calibrate_summary` is NOT here for the second reason —
    # it returns a LIST, so its `_meta.tortoise_error` repair would move off the
    # advertised path into a `-> Any` container that cannot carry it (the rule #10914
    # recorded for `tortoise_check_structure`).
    "tortoise_get_confidence": 'tortoise_check_confidence(claim_id=...)',
    "tortoise_belief_timeline": 'tortoise_check_confidence(topic=...)',
    # ── #11609 lane P6 — the `rest_spec` pair retires on P4's measured finding ──
    # Each pointer names the CONTAINER ARM that dispatches to the very method the door
    # called, so a migrating caller keeps the whole call and cannot land on a different
    # operation by omission:
    #   · `search_knowledge(mode="issue_insight")` dispatches to `TortoiseSDK.issue_insight`
    #     — the same body the door runs — and the arm REQUIRES `title=` (or `query=`),
    #     which is why `mode` is named in the pointer: the container's default `hybrid`
    #     arm is a different read, not a smaller one.
    #   · `check_confidence(session=True)` dispatches to `TortoiseSDK.session_context`.
    #     The door took NO arguments, so the pointer shows none: naming `limit=` here would
    #     advertise an argument the `session` arm DROPS (the #8447 shape — a familiar name,
    #     a narrower answer, no way to tell).
    # The `rest_spec` stays ON both entries because the route does: this retires the
    # registry ROW from the advertised surface, not the hand-written `GET
    # /v1/issue-insight` / `GET /v1/context` decorators that serve it. Pinned by
    # `tests/test_11609_structural_blockers.py`'s route pins, which read a retired entry
    # too.
    "tortoise_issue_insight":
        'tortoise_search_knowledge(title=..., body=..., repo=..., '
        'mode="issue_insight")',
    "tortoise_session_context": 'tortoise_check_confidence(session=True)',
    # ── #11609 lane P6 — the two DELETE doors retire into the KEPT single entry ──
    # These two sat in `NO_CONTAINER_YET` as "`delete_knowledge` not live". That reason is
    # FALSE on a ruling the owner already recorded: the canonical row 18 is **executed by
    # keeping the single `tortoise_delete` entry and widening what it deletes** (#9660,
    # owner ruling 2026-10-25 — *"the absorbed names stay retired-forward entries, not new
    # siblings"*). `TortoiseSDK.delete` dispatches by LABEL (Point -> `delete_point`, every
    # other entity -> `delete_entity`), so the kept entry carries both doors' whole
    # capability, and it adds the preview-then-confirm protocol (#9660) neither door had.
    #
    # ⛔ The pointer names `dry_run`/`confirmation` because the container's DEFAULT is a
    # PREVIEW, not a smaller delete: a migrating caller pointed at `tortoise_delete(id)`
    # alone would file a token-less call, read the receipt, and believe it had deleted
    # something. The retired name keeps serving its OLD handler through the #3883 shim, so
    # an existing caller's immediate-delete behaviour is unchanged — only a caller who
    # FOLLOWS the pointer meets the confirmation step, which is the point of it.
    "tortoise_delete_point":
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)',
    "tortoise_delete_entity":
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)',
    # ── #11609 Phase 2 — the two arms `tortoise_check_confidence` now carries ──
    # These two doors were held live by a reason with an ABSENCE behind it: the
    # container "does not recompute" and "has no recall arm". Both arms LAND here,
    # so the reasons are FALSE and the names retire FORWARD in the same PR that
    # makes them false — the rule `PROTECTED` states in
    # `tests/test_11609_door_retirement.py`, which drops both rows in this batch.
    #
    # Each pointer NAMES the arm (`recompute=True` / `recall=True`) because the
    # container's default is a DIFFERENT operation, not a smaller one: a caller
    # pointed at `tortoise_check_confidence(...)` without the arm gets the stored
    # calibration view, which would look like a successful migration.
    # The rest of each pointer shows the arguments a caller most often passes, and
    # every one of them is a real parameter of the container (the door-retirement
    # suite BINDS these against its signature). `rel_filter` is shown without its
    # value on purpose — the literal default contains a `|`, which is a markdown
    # cell delimiter in the rendered table.
    "tortoise_compute_confidence":
        'tortoise_check_confidence(recompute=True, factors=..., evidence=..., '
        'anchors=...)',
    "tortoise_recall":
        'tortoise_check_confidence(recall=True, query=..., mode="state", '
        'min_confidence=..., limit=...)',
    # ⛔ `tortoise_expand_relationships` retires HERE, in the batch that gave
    # `explore_connections` the list envelope (#11609 lane P11). Its handler already
    # answered through the container (`include_content=True`); what held it was that
    # the container was `-> Any`, so a list came back as a bare text block where the
    # door shipped `{"result": [...]}` — the #10085 shape. `_row_section_envelope`
    # at the container boundary closes exactly that, so the reason is now false.
    "tortoise_entity_profile": 'tortoise_explore_connections(node_id, hops=...)',
    "tortoise_traverse": 'tortoise_explore_connections(node_id, hops=...)',
    "tortoise_review_connections": 'tortoise_review_link_candidates(kind="connections", mode=...)',
    "tortoise_list_dedup_candidates": 'tortoise_review_link_candidates(kind="dedup", candidate_type=...)',
    # The reliability read RECOMPUTES and caches, which is why its own door is not a
    # read-tier tool; the container keeps that arm and says so.
    "tortoise_get_source_reliability": 'tortoise_list_knowledge(kind="source_reliability", url=...)',
    # Tier 2 — the entry's own description already named its replacement.
    # ⛔ #11609 lane P12 RE-POINTED THIS PAIR because `tortoise_query` is ARCHIVED, so a
    # pointer naming it would land on a name that no longer resolves. Both now name the
    # container ARM that runs the very accessor the door ran, plus the discriminator that
    # selects it: `mode="full_text"` is `list_knowledge(kind="claim")` →
    # `sdk._paginated_query(skip=offset, limit=limit)` — the identical path
    # `tortoise_query(offset=, limit=)` took on its structural arm, so the walk survives.
    "tortoise_paginated_query":
        'tortoise_search_knowledge(mode="full_text", offset=..., limit=...)',
    # #11057 review F3: the walk, not the bare read. `tortoise_query(tag=...)`
    # caps its RESPONSE at the un-paginated default and answers a plain list with
    # no `hasMore`/`total`, so pointing a retired-tool caller at it lands them on a
    # truncated answer they cannot distinguish from a complete one — the #8447 §1
    # shape the alias's own `Migrate to:` text repudiates 1000 lines away. The
    # paged form is the only destination that can be walked to the whole population.
    # #11609 lane P12: `mode="tag"` keeps BOTH halves — the paged page
    # (`{results,total,hasMore}`) and the accessor (`_query_points_by_tag`) the tag door
    # ran, so the walk survives the archive of `tortoise_query`.
    "tortoise_query_points_by_tag":
        'tortoise_search_knowledge(mode="tag", tag=..., offset=..., limit=...)',
    # #12948 review F1: these two pointed at `tortoise_index_files`, which THIS batch
    # also retires — so the pointer resolved to a retired name and dead-ended in two
    # hops, the rule `TestEveryPointerResolvesInOneHop` states and neither test covered
    # (both are parameterized over their own batch). They now name the live container
    # directly, pinning the `file_type` discriminator the two doors differ on: a caller
    # redirected without it would silently walk the wrong file class.
    "tortoise_index_sessions":
        'tortoise_index_sources_from_directory(directory, file_type="agent_session")',
    "tortoise_ingest_corpus":
        'tortoise_index_sources_from_directory(directory, file_type="doc")',
    # #3540 ruling B (owner, 2026-10-12): ONE consolidated source-management
    # operation replaces the two per-source switches, so the surface ends one
    # tool FEWER while the number of agent-settable sources grows (the
    # github-documents gap closes through the same tool, without an addition).
    #
    # These two are RETIRED, not deleted: #3883 requires a retired name to keep
    # resolving and to name its replacement, and a deletion would answer "tool
    # not found" instead. (`tortoise_onboarding_github_connect` was never here —
    # the OAuth handshake, and the ruling's own "credentials never pass through
    # the model" condition kept it out of an agent-callable list/enable/disable
    # operation; #4282 Phase 3.2 removed that tool from the MCP surface entirely,
    # leaving `POST /v1/onboarding/github/connect` as its only door.)
    # A `|` in these values is a CALL SIGNATURE, not a table delimiter: the pointer
    # is contractual (`scope="dirty"|"full"`, `action="mitigate"|"annotate"`), so it
    # is ESCAPED at RENDER time — `tools/mcp_rename_table._cell()` and
    # `tools/surface_manifest.py` write `\|` — and NEVER rewritten to avoid the
    # character. Rewriting the signature is how the value a caller needs got
    # TRUNCATED (an unescaped pipe ends the GFM cell: MD056, one cell too many).
    # Consumers unescape (`_parse_part_a` / `_parse_part_b`).
    "tortoise_onboarding_github_index":
        'tortoise_manage_sources(action="enable", source="github_issues")'
        ' (no per-repo scope: it indexes every connected repo)',
    "tortoise_onboarding_session_recording":
        'tortoise_manage_sources(action="enable" or "disable", '
        'source="agent_sessions")',

    # ── #4282 Phase 2 — the SOURCES / MINE / SESSION members ──────────────────
    #
    # The seven names the containers above absorb. Each pointer RESOLVES in one
    # hop (the same rule the `graph_overview` block states: aliases are not
    # transitive, and a chain would send a caller to a name that is itself
    # retired), and each SHOWS the discriminator the container dispatches on —
    # dropping it would silently change what the caller gets, which is the #8447
    # shape: a familiar name, a narrower answer, no way to tell.
    #
    # NB: no `|` in these values (see the note above — these are rendered into
    # markdown table cells).
    "tortoise_create_source":
        "tortoise_register_source(url, sourceKind, tier=...)",
    "tortoise_assess_source":
        'tortoise_manage_source_trust(url, score=..., assessor=..., rationale=...)',
    "tortoise_set_source_tier":
        'tortoise_manage_source_trust(url, tier="T0"-"T4")',
    # `file_type` and `progress_file` are shown for the same reason `days`/`limit`
    # are shown on `tortoise_stale`: the door took them, and a migrating caller
    # that omits `file_type` silently changes which files are indexed as what.
    "tortoise_index_files":
        'tortoise_index_sources_from_directory(directory, file_type=..., '
        'progress_file=...)',
    # `items`/`agent_name`/`threshold` are the batch arm's own knobs: a caller
    # that drops `threshold` gets the 0.95 near-identical bar instead of its own.
    "tortoise_checkpoint":
        'tortoise_ingest_knowledge(items=..., agent_name=..., '
        'threshold=...)',
    # The session arm keeps the server's own gates (429 capacity, 409 duplicate /
    # recording-off, 400 turn cap, 422 empty transcript, 402 quota) — which is
    # why the pointer names `conversation`/`session_id` and not a knob. The two
    # ATTRIBUTION claims are named for the same reason (#12948 review round 2):
    # they are client-declared and stamped set-if-absent downstream, so a caller
    # that drops them loses attribution with no error — `machine_id` at least has
    # a derive fallback, `model` has none.
    "tortoise_session_capture":
        'tortoise_ingest_knowledge(conversation=..., '
        'harness=..., session_id=..., machine_id=..., model=...)',
    "tortoise_mine_conversations":
        "tortoise_mine_knowledge_from_directory(directory=..., "
        "extract_entities=...) for a corpus — the single-transcript arm is "
        "tortoise_ingest_knowledge(conversation=<transcript>, "
        "source_id=...)",
    # #15761 (Option A — Net 0 tools): row 16 widened to accept raw text/markdown
    # documents alongside sessions and distilled batches.
    "tortoise_mine_knowledge_from_session":
        'tortoise_ingest_knowledge(text=..., conversation=..., items=...)',

    # ── #4282 Phase 2 WRITE/MUTATE containers (#11609 lane B) ────────────────
    # ONE hop to a LIVE name in every pointer below (GitHub's own
    # `DeprecatedToolAliases` limit: aliases are not transitive), and the container
    # delegates to the very handler this name still runs through the shim — so a
    # migrating caller lands on the same body, not a re-implementation.
    #
    # Arguments are shown where the door took them (`props=`, `days=`,
    # `point_kinds=` precedent). ⛔ Dropping `transfer_edges` does NOT select the
    # full supersede any more (#12914): the arm follows the OLD node's label — a
    # Point gets the full supersede (every edge moves), an Object/Subject gets the
    # family supersede (status + successor name, no edge transfer). An explicit
    # `True` is POINT-ONLY and is REFUSED on an Object/Subject, so the pointer
    # passes the caller's value rather than a default.
    "tortoise_update": 'tortoise_update_knowledge(id, props=...)',
    "tortoise_update_point": 'tortoise_update_knowledge(id, props=...)',
    "tortoise_update_entity": 'tortoise_update_knowledge(id, props=...)',
    # The retraction is a TEMPORAL FIELD on the container (Zep's shape,
    # `beta-sdk-surface.md`): `invalid_at`/`valid_until` is the instant the claim
    # stopped holding, and it MUST be passed — that field is what selects the
    # retract arm. ⛔ Omitting it does NOT retain the old door's `now` default
    # (#12915 review F7): with no temporal field and no `props` the call falls
    # through to the PROPERTY arm (`tortoise_update(id, props=None)`), which is a
    # different operation, not a smaller one. The pointer below passes
    # `invalid_at=...` for exactly that reason.
    "tortoise_retract_point": 'tortoise_update_knowledge(id, invalid_at=...)',
    # `transfer_edges=False` is the INVALIDATE arm. It is still named explicitly
    # because it differs in what it destroys — but it is POINT-ONLY: on an
    # Object/Subject an explicit `False` is REFUSED, while OMITTING the keyword
    # takes the label's arm (Point: full supersede, every edge moves;
    # Object/Subject: family supersede, no edge transfer) (#12914).
    "tortoise_supersede": 'tortoise_supersede_knowledge(old_id, new_id, transfer_edges=...)',
    "tortoise_invalidate":
        'tortoise_supersede_knowledge(id, corrected_by_id, transfer_edges=False)',
    "tortoise_annotate_operator":
        'tortoise_adjust_relationship(id, bias=..., precision=..., consistency=..., '
        'directness=...)',
    "tortoise_mitigate_operator":
        'tortoise_adjust_relationship(id, reason=..., magnitude=..., charge=..., '
        'credibility=...)',
    # `credibility` is carried by BOTH spellings of the mitigate arm — the
    # `action='mitigate'` form forwards it to `mitigate_operator` rather than
    # dropping it (#12915 review F4).
    "tortoise_operator_action": 'tortoise_adjust_relationship(id, action="mitigate"|"annotate", ...)',
    # `scope` names the arm: dream's two scopes, the reviewer-gated promotion, and
    # the Beta prior are DIFFERENT writes behind one verb, so the pointer names it.
    "tortoise_dream": 'tortoise_refresh_confidence(scope="dirty"|"full", ...)',
    "tortoise_promote_point": 'tortoise_refresh_confidence(scope="promote", point_id=...)',
    "tortoise_set_point_baseline":
        'tortoise_refresh_confidence(scope="baseline", point_id=..., alpha=..., beta=...)',
    "tortoise_file_decision": 'tortoise_write_question(options, evidence, choice)',
    "tortoise_file_human_approval":
        'tortoise_record_decision(approver_id, artifact_id, point_ids, decision_content=...)',

    # ── #11609 lane E — the doors no recorded decision protects ──────────────
    # #11609's three Phase 2 container waves landed the containers (#12951
    # READ/QUERY, #12915 WRITE/MUTATE, #12948 SOURCES/MINE). This is the wave that
    # takes the doors they absorb off the ADVERTISED surface — but ONLY the ones
    # that are safe to take, which is a much smaller set than "every live name
    # absent from the 27-target":
    #
    # ⛔ EVERY other read door this wave could have retired was protected by a
    # RECORDED DECISION above, and none of them retired HERE — every one of them has since
    # retired in the batch that made its reason FALSE:
    #
    #   · `search_sessions`, `suggest_entry_points`, `list_batches`,
    #     `list_namespaces`, `diary_read`, `expand_relationships` — the SIX the
    #     READ batch left live on purpose. Each declares `-> list[dict]`, the array
    #     envelope that carries the #8482 `_safe` failure repair; their containers
    #     returned `Any`, so retiring a door would have moved that repair off the advertised
    #     path. ⛔ RETIRED in #11609 lane P11, the batch that closed that gap:
    #     `_row_section_envelope` builds `{"result": [...]}` at each container's list arm,
    #     so the repair is on the container's wire and the door is free to go. The property
    #     is pinned at the container by
    #     `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`.
    #   · `check_structure` and `calibrate_summary` — the same envelope reason
    #     (`list[dict]`, no `rest_spec`), stated at #10914 and #12951. ⛔ RETIRED with the
    #     six above in #11609 lane P11.
    #   · `issue_insight` and `session_context` — RETIRED in #11609 lane P6, the batch
    #     that ACTED on lane P4's measurement that this reason was FALSE: the only thing
    #     that would derive a route from a `rest_spec` (`FastAPIRouterAdapter.register_all`)
    #     is instantiated in NO product module, and `GET /v1/issue-insight` / `GET /v1/context`
    #     are hand-written decorators in `hosted_api.py` that call the SDK directly — so
    #     retiring the row deletes nothing on the wire, and the "public API removal" the old
    #     reason feared does not exist to be made. Pinned by
    #     `docs/architecture/11609-STRUCTURAL-BLOCKERS.md` §1.5 and this wave's own
    #     `tests/test_11609_door_retirement.py` rows. Their `rest_spec` cell stays ON the
    #     retired row — it is the recorded evidence the route exists independently, and
    #     `tests/test_11609_structural_blockers.py` reads a retired entry too.
    #   · `search` — held by its `list[dict]` ENVELOPE, and by nothing else: its
    #     `rest_spec` (`GET /v1/search`) is a recorded CELL for a route that exists
    #     independently, and lane P4 measured the coupling FALSE (§1.5) — so "it has a
    #     REST route" is NOT a second reason, and removing that cell would not gate it.
    #     ⛔ RETIRED in #11609 lane P11 with the six + the two above; its `rest_spec` cell
    #     STAYS on the retired row as the record that the route exists independently.
    #   · `query` — the paged destination two ALREADY-retired pointers name
    #     (`paginated_query`, `query_points_by_tag`), and the UNION envelope the
    #     #8482 sweep's shrinkage floor measures alone at this head (the second,
    #     `delete_entity`, retired in #11609 lane P6 and survives as a shim, which
    #     the sweep does not read). Retiring `query` is a re-pointing decision,
    #     not a door removal, so it was not THIS wave's — ⛔ it LEFT in #11609 lane
    #     P12 by ARCHIVE (`archive/mcp-tools/b12-last-three/`), with its role moved
    #     to `tortoise_search_knowledge`'s `mode=` arms.
    #   · `create_point`, `diary_write` — RETIRED in #11609 lane P1, which BUILT
    #     the arms that made their recorded reason false (`create_entity` now
    #     dispatches `type="point"` and `type="diary"`, see the residue block
    #     below). Their reason was the prototype of this rule: the `PROTECTED`
    #     contract named "create_entity has no point arm" / "…no diary arm", and
    #     the arm had to land BEFORE the door could leave the table.
    #   · `compute_confidence` and `recall` — RETIRED in #11609 lane P2, the
    #     confidence-arms batch, on exactly that rule. Both WERE the same shape at
    #     `check_confidence`, which had neither a recompute nor a recall arm and
    #     took no `mode`/`query` selector at all: ⛔ BOTH ARMS LANDED in that same
    #     PR, so the reasons are FALSE and both names retire FORWARD above. A door
    #     may leave the held list only in the batch that makes its stated reason
    #     untrue, and only with a test proving it (the rule
    #     `tests/test_11609_door_retirement.py::TestProtectedDoorsStayLive`
    #     states and enforces). `recall`'s four-intent dispatch is reachable
    #     through the container now, `gaps`/`subgraph` included — see
    #     `tortoise_check_confidence`'s own docstring for why those two stay
    #     graph-structure reads rather than confidence reads at the SDK layer.
    #   · `delete_point` and `delete_entity` — RETIRED in #11609 lane P6, the wave's second
    #     unit, on a ruling the owner had ALREADY recorded: the canonical row is executed
    #     by KEEPING the single `tortoise_delete` entry and WIDENING what it deletes
    #     (#9660, `docs/product/canonical-mcp-tools.md`, amended 2026-10-25, principal
    #     daniel-ospina — *"the absorbed names stay retired-forward entries, not new
    #     siblings"*). `TortoiseSDK.delete` dispatches by LABEL (Point -> `delete_point`,
    #     every other entity -> `delete_entity`), so the kept entry carries both doors'
    #     whole capability, and both retire FORWARD into it above.
    #   · `delete`, `create_edge`/`create_operator`, `events_poll`, `org_create`,
    #     `ingest`, `list_graphs` — their destinations were NOT live when this block was
    #     written, so there was no container to answer through, and that is why they were
    #     the last held names rather than an omission. ⛔ ALL SIX HAVE SINCE LEFT: `delete`
    #     (→ `delete_knowledge`), `create_edge`/`create_operator` (→ `link_entities`),
    #     `events_poll` (→ `poll_events`) and `list_graphs`
    #     (→ `graph_overview(section="graphs")`) retired FORWARD in #11609 lane P7, the lane
    #     that REGISTERED those destinations; `org_create` left in lane P12 and `ingest` in
    #     #14919, each by ARCHIVE (`archive/mcp-tools/b12-last-three/`, `b13-last-door/`).
    #     The KEPT entry is `tortoise_delete_knowledge` — it took the target's own spelling
    #     in P7 and `tortoise_delete` retired onto it; it is the container
    #     `delete_point`/`delete_entity` retire INTO.
    #
    # ⛔ THE HELD POPULATION IS TYPED NOWHERE IN THIS BLOCK (#15154). It is the two tables in
    # `tests/test_11609_door_retirement.py`, which are the only place it is GRADED — read the
    # count and the members there, never from prose. Every restatement of it here has gone
    # stale: this block said ONE name remained (`tortoise_ingest`), and #14919 ARCHIVED that
    # last name once its destination (the REST ingest route) was BUILT and its only product
    # caller MOVED onto it. `tortoise_query` / `tortoise_org_create` left earlier in #11609
    # lane P12, each by ARCHIVE (`archive/mcp-tools/b12-last-three/`).
    # ⛔ The two tables in `tests/test_11609_door_retirement.py` are what pin that population:
    # read the graded tables themselves, never this prose (#15154). If you
    # find a live name that is not on the target and not in those tables, the tables are
    # incomplete and that name is NOT safe to retire. (The earlier form of this sentence read
    # "the names above PLUS these seven are 17 of the 17 live names" — it printed 17, but it
    # folded the seven RETIRED rows INTO that 17, implying the held bullets above add up to 10
    # when they add up to 17. The summands were 17 + 7 = 24 against a stated total of 17; a
    # review of #13687 measured it and the clause was dropped.)
    # (It was 25 before the #11609 P1, P2 and P6 waves left it there, with their arms:
    # `create_point`/`diary_write` in P1, `compute_confidence`/`recall` in P2, the
    # `rest_spec` pair and the DELETE pair in P6 — 25 -> 23 -> 21 -> 19 -> 17, one pair per
    # unit. P7 then took FIVE, and lane P11 took the last NINE (the envelope category):
    # 17 -> 12 -> 3. ⛔ THIS BLOCK ONCE SAID 21 AND LISTED BOTH P6 PAIRS AS HELD after #13626
    # merged, which is why `tests/test_11609_door_retirement.py`'s population check
    # (then 17 = 10 + 7) and this prose disagreed on `main` — #13626 review ISSUE 2. The same
    # drift hit the held-door count at lane P11, which is why the figures in THIS parenthesis
    # are stated WITH the wave that moved them and none is restated as current (#15154).)
    # ⛔ ONE HOP to a live name in every pointer (GitHub's own
    # `DeprecatedToolAliases` states the limit: aliases are not transitive).
    # Arguments are named where dropping one changes the operation — `type=` and
    # `kind=` are the targets' OWN discriminators (bridge table Part A), the rule
    # the WRITE block above states for `transfer_edges`.
    "tortoise_get_session": 'tortoise_get_entity(id, type="session")',
    "tortoise_find_cross_lens_candidates":
        'tortoise_review_link_candidates(kind="cross_lens", limit=..., threshold=...)',
    "tortoise_list_batch": 'tortoise_list_knowledge(kind="batch", id=...)',
    # ⛔ THE KIND RIDES INSIDE `props`, because that is the only place the container
    # accepts it: `tortoise_create_entity(type, name, props=None)` has no
    # `subjectKind`/`objectKind`/`eventKind`/`documentKind` PARAMETER — the SDK pops
    # each from `props` and REFUSES the write without one ("create_entity(type='event')
    # requires eventKind"). A pointer naming it as a top-level kwarg is a `TypeError`
    # for the migrating caller, and one naming it nowhere silently files the entity as
    # `'other'` (`entities.py`'s `coalesce($sk, 'other')`), so both are written out.
    # `create_entity`'s document arm also materialises the `:Source` a declared
    # `extractedFrom` names (#8171), so the pointer carries `documentKind` too rather
    # than leaving it to be guessed.
    "tortoise_create_subject":
        'tortoise_create_entity(type="subject", name=..., props={"subjectKind": ...})',
    "tortoise_create_object":
        'tortoise_create_entity(type="object", name=..., props={"objectKind": ...})',
    "tortoise_create_event":
        'tortoise_create_entity(type="event", name=..., props={"eventKind": ...})',
    "tortoise_create_document":
        'tortoise_create_entity(type="document", name=<title>, '
        'props={"documentKind": ..., ...})',
    # ── #11609 lane P1 — the two POINT-shaped doors ───────────────────────
    # These retire because the arms they need now EXIST (`type="point"`,
    # `type="diary"`); for three waves they were held by exactly one reason,
    # "create_entity has no arm", recorded in `tests/test_11609_door_retirement.py`'s
    # `PROTECTED` table with the note that a door may only leave that table in the
    # batch that makes its reason FALSE.
    #
    # ⛔ `pointKind` rides INSIDE `props` for the same mechanical reason the four
    # `create_*` pointers do (see the block above): `tortoise_create_entity(type,
    # name, props=None)` has no `pointKind` parameter. But unlike them it is not a
    # bare "do not drop the discriminator" note — an UNSENT `pointKind` is not an
    # error here, it DEFAULTS to `statement`, so a `tortoise_create_point(
    # kind="hypothesis", …)` caller migrated by the pointer alone would silently
    # file a statement. Hence the kind is named in the pointer.
    #
    # ⛔ `name` is the CONTENT on both, and that is stated rather than implied: the
    # point door's second argument is `content`, so `name=...` alone reads as an
    # entity label. The fold is named in prose, NOT as a kwarg — `dedup` is not a
    # parameter of the container (it rides `props`), and a pointer spelling it as
    # one is a `TypeError` for the migrating caller
    # (`test_every_named_argument_is_one_the_container_accepts` binds every
    # `name=` in a pointer against the live tool's signature).
    "tortoise_create_point":
        'tortoise_create_entity(type="point", name=<content>, '
        'props={"pointKind": ..., ...})  (a repeat folds by content, as this '
        'door did)',
    # `authoredBy` is REQUIRED by the diary arm, exactly as `agent_name` was
    # required by the door, and it is the only argument that cannot be omitted.
    # `topic`/`wing` are named because they are the door's other two and dropping
    # either narrows what the entry records.
    "tortoise_diary_write":
        'tortoise_create_entity(type="diary", name=<entry>, '
        'props={"authoredBy": ..., "topic": ..., "wing": ...})',

    # ── #11609 lane P7 — the four doors the four newly-registered targets absorb ──
    # Each of these sat in `NO_CONTAINER_YET` (or, for `tortoise_delete`, was the
    # KEPT entry the #9660 ruling keeps under a name that is not on the target).
    # Their recorded reason was "<destination> not live", and the reason is FALSE
    # the moment the destination's own registry row exists — so they retire
    # FORWARD in the same change that registers it, which is the only shape the
    # `PROTECTED` contract permits.
    #
    # ⛔ `tortoise_delete` is retired onto the entry it USED to be. The kept entry
    # kept every byte of its behaviour (its handler body is the same function) and
    # took the target's own spelling, so a caller that follows this pointer lands
    # on the same preview-then-confirm protocol — `dry_run`/`confirmation` are
    # named because that protocol is the difference between a preview and a
    # destruction.
    #
    # ⓘ `tortoise_events_poll`'s replacement takes exactly its three arguments (the
    # handler is the same body), so no discriminator needs naming.
    "tortoise_delete":
        'tortoise_delete_knowledge(id, dry_run=True) for the preview, then '
        'tortoise_delete_knowledge(id, confirmation=<token>)',
    "tortoise_events_poll":
        'tortoise_poll_events(after=..., types=..., limit=...)',
    # ⛔ `predicate`/`source_id`/`target_id` mirror the door's own argument names,
    # and `target_id` accepts a LIST so the part/whole fan-out the operator door
    # performed (one operator over N targets) still has a single call.
    "tortoise_create_edge":
        'tortoise_link_entities(relation=<predicate>, from_id=..., to_id=...)',
    # `operator=True` is named because it is what selects the carrying-operator
    # arm on a relation the ontology would otherwise store as a plain edge, and
    # `semantics` because it is the tool's own resolved direction.
    "tortoise_create_operator":
        'tortoise_link_entities(relation=<op_type>, from_id=..., target_ids=..., '
        'direction=..., semantics=...)',
    # ── #11609 lane P7 — `list_graphs` retires on the container it already reaches ──
    # Its `NO_CONTAINER_YET` reason was "inside `overview`; no container row yet".
    # `tortoise_graph_overview` has dispatched `section="graphs"` to THIS VERY
    # door's body since #4282 (`_dispatch_overview_section`), including the #9340
    # HTTP tenant filter that is the reason it is a section rather than an SDK
    # read — so "no container row yet" is false, and the door retires forward.
    "tortoise_list_graphs": 'tortoise_graph_overview(section="graphs")',
    # ── #11609 lane P11 — the LAST NINE envelope doors retire forward ──
    #
    # Every one of these was held by the SAME reason: it declares `-> list[dict]`, so
    # it ships `{"result": [...]}` (FastMCP's `x-fastmcp-wrap-result` envelope), and
    # its container is annotated `-> Any`, so the container's list arm shipped a bare
    # text block with NO `structuredContent` (#10085, measured through a connector as
    # `{"text": "[\"org_…\"]"}`). Retiring the door first would have moved a caller
    # from a structured reply to an opaque one — the silent shape change those doors
    # existed to prevent.
    #
    # ⛔ THE ENABLING CHANGE IS AT THE CONTAINER, NOT IN THIS MAP. Each container now
    # runs its result through `_row_section_envelope` (`mcp_server.py`), which wraps a
    # LIST exactly as FastMCP wraps a wrap-annotated tool and returns a MAPPING
    # untouched — so the list arms ship the retired door's own bytes, every already-dict
    # arm keeps its shape, and no customer-visible `structuredContent` re-wrap occurs.
    # That is why this batch needs no `list[dict] | dict` annotation and therefore no
    # surface approval: the approval gate was written for the RE-WRAP, and there is none.
    #
    # Arguments are named wherever the container RENAMES one — `agent_name` → `agent` and
    # `last_n` → `limit` on the diary, `kind_filter` → `kind` on entry points,
    # `point_id` → `node_id` on the relationship walk — because a pointer that drops a
    # renamed argument either raises `TypeError` for the migrating caller or silently
    # widens the read. `mode=`/`kind=`/`section=`/`calibrate=` are the containers' OWN
    # discriminators (bridge table Part A) and every pointer resolves in ONE hop.
    "tortoise_search":
        'tortoise_search_knowledge(query=..., kind=..., limit=..., entity_type=..., '
        'order_by=..., min_confidence=..., threshold=..., relationship_filter=..., '
        'traversal_path=...)',
    "tortoise_search_sessions":
        'tortoise_search_knowledge(mode="sessions", query=..., agent=..., topics=..., '
        'after=..., before=..., limit=..., offset=...)',
    "tortoise_suggest_entry_points":
        'tortoise_search_knowledge(mode="entry_points", query=..., limit=..., kind=...)',
    "tortoise_list_batches": 'tortoise_list_knowledge(kind="batch", limit=...)',
    # ⛔ `list_knowledge(kind="namespace")`, NOT `graph_overview(section="namespaces")`,
    # although the door's own handler reaches `sdk.graph_overview("namespaces")` and that
    # section ALSO wraps its list today. Two reasons, both recorded artifacts: the authored
    # Phase-0.1 destination in `tools/bridge_table.py` `DESTINATION` names
    # `list_knowledge`, and `tools/mcp_rename_table.py` treats a pointer that disagrees with
    # it as a FINDING (`DISAGREEMENTS`), which the pinned empty set would red on. Reaching
    # the same body is not the test — agreeing with the map that decides where the
    # capability lands is.
    "tortoise_list_namespaces": 'tortoise_list_knowledge(kind="namespace")',
    # ⛔ `limit=10`, NOT `limit=...`: THE DEFAULT IS PART OF THE MIGRATION. The door's
    # `last_n` default was 10 and the container's `limit` default is 20 (`mcp_server.py`),
    # which the SDK forwards as `_diary_read(last_n=limit)`. A caller who migrates without
    # naming the argument therefore gets TWICE the rows the door gave it — the same "silently
    # widens the read" class the paragraph above names, riding the DEFAULT rather than the
    # rename. Naming the value keeps the absorbed read byte-identical, and
    # `tests/test_11609_door_retirement.py::TestThePointerIsCallableAtTheContainer::
    # test_a_renamed_argument_keeps_the_door_default` derives it from the retired door's own
    # signature, so the pointer and the door cannot drift apart.
    "tortoise_diary_read":
        'tortoise_list_knowledge(kind="diary", agent=..., limit=10, wing=...)',
    "tortoise_expand_relationships":
        'tortoise_explore_connections(node_id, include_content=True, hops=...)',
    "tortoise_check_structure": 'tortoise_graph_overview(section="structure_check")',
    "tortoise_calibrate_summary": 'tortoise_check_confidence(calibrate=True)',
}


def _apply_groups(entries: list[ToolDefinition]) -> list[ToolDefinition]:
    """Assign curation groups + the retirement pointer to a list of entries."""
    return [
        replace(
            t,
            group=GROUP_BY_NAME.get(t.name, "memory"),
            retired_use_instead=RETIRED_USE_INSTEAD.get(t.name),
        )
        for t in entries
    ]


# The LIVE, advertised surface. Every entry here is registered on both surfaces.
TOOL_REGISTRY = _apply_groups(
    [t for t in _ENTRY_DECLARATIONS if t.name not in RETIRED_USE_INSTEAD]
)
# The RETIRED names: served ONLY through the warning shim, never advertised.
RETIRED_TOOL_REGISTRY = _apply_groups(
    [t for t in _ENTRY_DECLARATIONS if t.name in RETIRED_USE_INSTEAD]
)


def tools_by_group(group: str) -> list[ToolDefinition]:
    """Tools in a curation group (e.g. "memory" — role-scoped server surface)."""
    return [t for t in TOOL_REGISTRY if t.group == group]


def tool_groups() -> dict[str, list[str]]:
    """Group name → tool names (for docs / surface introspection)."""
    out: dict[str, list[str]] = {}
    for t in TOOL_REGISTRY:
        out.setdefault(t.group, []).append(t.name)
    return out


# ── Builder capability catalog (#2004 W8 — epic #1976 WF-6/DM-5/I-7) ──────
# The pullable indexers+extractors catalog a BUILD-fork org sees once on the
# build path. R2-9: lives HERE (no new infra). Registry rows are the canonical
# builder-facing module names (the presented copy — the dashboard fallback
# mirrors them byte-for-byte); each row names the REAL code module(s) that
# implement the capability, and every named module carries the catalog note
# in its module docstring (W8b sweep — tests/test_capability_catalog.py
# TestModuleNoteInventory reds on any missed note).
#
# Mapping evidence (2026-09-02, repo-wide class search): session recording =
# the hosted POST /v1/sessions capture (the SDK's `capture_session` lost its public
# name to #4282 and survives as the private `_capture_session`); session
# extraction = extractor.py (Extractor/LLMExtractor) + extractor_v2.py (5-stage
# pipeline) + session_indexer.py (session-file metadata); document indexing =
# ingest.py (corpus) + file_indexer.py (file identity) + session_indexer.py
# (session .md files).
#
# Deliberately OUTSIDE this sweep (legacy/internal seams, not builder-facing
# capabilities — no note added, keep the list honest if they resurface):
# mining.py (internal batch conversation-mining pipeline over recorded
# sessions), value_extractor.py (extractor-v1 production seam behind
# TORTOISE_EXTRACTOR=v1 in sdk.py), session_import/parsers.py (recorder-side
# importers feeding POST /v1/sessions). A future "extractor" catalog row must
# add each implementing module to its modules tuple + the note to its file.
#
# DELIBERATELY EXCLUDED: the GitHub source indexers (tortoise/indexer/
# github_indexer.py + github_docs.py). They are the SELF-use Settings
# memory-source surface (github_* toggles, epic #1976 scope boundary: webhook
# GitHub ingestion is out of epic scope) — build-fork orgs see THIS catalog,
# not GitHub toggles. If GitHub ingestion becomes a buildable module, add a
# row here + the note to those files.

CATALOG_NOTE = (
    "This module is referenced in the builder capability catalog (onboarding) — "
    "tortoise/tool_registry.py CAPABILITY_CATALOG. If you add or rename an "
    "extractor/indexer, update the catalog reference."
)


@dataclass(frozen=True)
class CatalogModule:
    """One builder-facing data-input module in the capability catalog.

    ``modules`` lists the real code module(s) implementing the capability —
    each file's module docstring carries :data:`CATALOG_NOTE` (W8b sweep;
    inventory test iterates this tuple). ``available=False`` marks a planned
    module (the registry's honest future entry).
    """
    name: str                       # canonical builder-facing name
    kind: str                       # "indexer" | "extractor"
    description: str                # builder-facing one-liner (presented copy)
    modules: tuple[str, ...]        # real module paths (W8b note homes)
    available: bool = True          # False = planned/future


CAPABILITY_CATALOG: tuple[CatalogModule, ...] = (
    CatalogModule(
        name="Session recorder",
        kind="indexer",
        description="Files agent conversations to the graph.",
        modules=("tortoise/sdk.py", "tortoise/hosted_api.py"),
    ),
    CatalogModule(
        name="Session extractor",
        kind="extractor",
        description=("Pulls decisions and findings out of recorded "
                     "sessions."),
        modules=("tortoise/extractor.py", "tortoise/extractor_v2.py",
                 "tortoise/session_indexer.py"),
    ),
    CatalogModule(
        name="Document indexer",
        kind="indexer",
        description="Indexes documents you point your agent at.",
        modules=("tortoise/ingest.py", "tortoise/file_indexer.py",
                 "tortoise/session_indexer.py"),
    ),
    CatalogModule(
        name="Document extractor",
        kind="extractor",
        description=("Extracts claims and decisions from indexed documents "
                     "(planned)."),
        modules=(),
        available=False,
    ),
)


def capability_catalog() -> list[dict]:
    """Pullable catalog rows — the GET /v1/capabilities payload (#2004 W8).

    Returns the canonical module list (presented once on the build path):
    ``[{name, kind, description, available}, ...]``. Names/kinds/descriptions
    are the source of truth the dashboard fallback mirrors — rename here AND
    in the module docstrings (W8b), never one without the other.
    """
    return [
        {"name": m.name, "kind": m.kind, "description": m.description,
         "available": m.available}
        for m in CAPABILITY_CATALOG
    ]
