"""TORT-MCP-001: MCP server wrapping TortoiseSDK. Stdio transport, ~10 tools."""
from __future__ import annotations  # noqa: I001

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import math
import os
import sys
import threading
import time as _time
from contextvars import ContextVar
from collections.abc import Mapping
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import (AuthorizationError, FastMCPError, ToolError,
                                ValidationError as FastMCPValidationError)
from fastmcp.tools import ToolResult
from pydantic import ValidationError as PydanticValidationError
from tortoise.auth import is_dev_mode as _is_dev_mode
from tortoise import deletion as _deletion  # #9660 preview-then-confirm
from tortoise import dotenv_file as _dotenv_file  # #12407 shared .env parser
from tortoise.config import is_db_uri as _is_db_uri
from tortoise.sdk import (TortoiseSDK, _type_text,
                          _validate_option_labels,
                          _RESERVED_ACTOR_PROPS, SUPERSEDE_STRUCTURAL_RELS,
                          _supersede_window_end, _now_iso,
                          _drop_vector_props,  # #15429: the wire shape of a Point row
                          _key_matches,  # #16527 alias-key refusal
                          _ledger_record as _ledger_record_page)
# #11609 P2 review: the UC1 preset has ONE home (`sdk.RECALL_STATE_PRESET`, which
# `recall_state`'s own defaults mirror), and this module ALIASES it rather than
# keeping a second copy that could drift from the `recall=True` arm's resolution.
from tortoise.sdk import RECALL_STATE_PRESET
#: ⛔ #16026: the BYOK notice on a keyless ingest receipt is the SDK's OWN
#: sentence — imported, never copied. A hand-copied prefix goes stale the moment
#: the SDK rewords it, and the failure is silent and fail-OPEN (a tenant starts
#: seeing "set an extractor provider key" again with every test still green).
#: Same one-owner rule `hosted_errors` follows for `_CAPTURE_NO_PROVIDER_WARNING`.
from tortoise.sdk import _INGEST_NO_EXTRACTOR_WARNING
# ⛔ THE b13-last-door ARCHIVE'S RESTORE DEPENDENCIES (#14919). The frozen handler at
# `archive/mcp-tools/b13-last-door/tortoise_ingest.py` carries the banner
# `# ── verbatim from tortoise/mcp_server.py`, and the archive's restore recipe re-inserts
# it HERE — so the three module-level names it reads must keep resolving in this module
# even though no live door uses them any more. `tests/test_archive.py::
# test_every_free_name_in_a_frozen_handler_resolves_in_its_module` grades exactly that:
# an archive whose restore recipe raises NameError on its first call is not restorable,
# and `verify-anchors` (byte-identity only) cannot see it.
from tortoise.sdk import (  # noqa: F401  (b13-last-door restore dependencies)
    INGEST_GRANULARITIES, INGEST_PROMOTION_POLICIES, _first_non_draft_status,
)
from tortoise import ep_visibility as _ep
from tortoise import monitoring
# #9494: the loaded-module snapshot — used by `_safe` so a symbol failure on a
# STALE process is answered with the measurement instead of a symbol name.
from tortoise import code_freshness as _code_freshness
# #8622: the epistemic label vocabulary is the WRITER's constant (sdk.py's
# ``create_direct_edge`` / 2a-DIRECT transfer probe it in this exact order) —
# imported, never re-listed, so the preview cannot drift from the write.
from tortoise.live import EPISTEMIC_LABELS
from tortoise.project_routing import GRAPH_WRITE_TOOL_NAMES as _MCP_INTERACTIVE_WRITE_TOOLS
# #4282 owner decision 2026-12-07: `scope=` names the population on the search door.
# The vocabulary and the three-part refusal live in `state_intent` (stdlib-only, so
# no cycle) and are imported at module level rather than inline so the DOOR and the
# SDK cannot word the same refusal differently.
from tortoise.state_intent import (
    SCOPES,
    SCOPE_CURRENT,
    SCOPE_CURRENT_LINE,
    SCOPE_HISTORY,
    SCOPE_OMITTED_LINE,
    history_with_query_refusal,
    include_retracted_conflict_refusal,
    unknown_scope_refusal,
)
# ⛔ `is_terminal_status` is KEPT although no LIVE handler uses it (#11609 lane P12):
# its one live consumer was `tortoise_query`'s `tag=` arm, and that door was ARCHIVED. The
# CAPABILITY moved WITH it — `TortoiseSDK.search_knowledge`'s `tag=` arm now asks the
# predicate with #13034's `is_closed`/`stage_slot` axes, so nothing is lost on the served
# surface. What is still owed is the ARCHIVE: the frozen handler in
# `archive/mcp-tools/b12-last-three/tortoise_query.py` reads `_is_terminal_status`, and
# that record's restore recipe is "copy each block back into the file named in ITS OWN
# banner" — dropping this name makes a restore `NameError` on its first tombstone
# question while `archive_surface.py verify-anchors` stays green (it proves byte-identity
# only). `tests/test_archive.py::TestRestoreDependenciesResolve::\
# test_every_free_name_in_a_frozen_handler_resolves_in_its_module` is the DERIVED gate
# that caught exactly this, and the `noqa` below is the same shape as the
# `ERR_UNAUTHORIZED` one 12 lines down — a name the archived tool needs at RUNTIME, not
# the tool itself. Delete both this import and the archive record together, or neither.
from tortoise.live import is_terminal_status as _is_terminal_status  # noqa: F401  (archived-handler dependency)  # #12502/#13034
from tortoise.write_idempotency import (
    WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S as _WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S,
    IdempotencyAmbiguous as _IdempotencyAmbiguous,
    IdempotencyInFlight as _IdempotencyInFlight,
    IdempotencyStoreUnavailable as _IdempotencyStoreUnavailable,
    execute_idempotent as _execute_idempotent,
    graph_identity_for_sdk as _graph_identity_for_sdk,
    normalize_idempotency_key as _normalize_idempotency_key,
)
from tortoise.mcp_auth import (_current_org_id, _current_org_limits,
                               _current_scopes, _current_legacy_full_access,
                               _current_graph_id, _transport_mode, _tool_group,
                               _get_org_sdk, HTTP_ALLOWED,
                               ERR_EXCLUDED, ERR_TIMEOUT, SELFHOST_ORG_ID)
# ⛔ `ERR_UNAUTHORIZED` is KEPT although no live handler uses it (#11609 batch 1 review
# P2): the frozen `tortoise_packs_list` handler in
# `archive/mcp-tools/b1-removed-no-destination/tortoise_packs_list.py` raises it on its
# fail-closed path, and that record's restore recipe is "copy each block back into the
# file named in ITS OWN banner" — dropping the name makes a restore `NameError` on its
# first unauthenticated call while `archive_surface.py verify-anchors` stays green (it
# proves byte-identity only). It is the archived tool's runtime dependency, not the
# tool, so `dir(tortoise.mcp_server)` carrying it is the intended state.
from tortoise.mcp_auth import ERR_UNAUTHORIZED  # noqa: F401  (archived-handler dependency)
# #3834: the transport wait-bound vocabulary is read as a MODULE attribute
# (``tortoise.mcp_auth`` is its single home), so the fast path pays no
# ``hosted_api`` import — that import is ~1.7 s and builds the whole hosted
# FastAPI app — and a patch of the canonical constant reaches this surface.
from tortoise import mcp_auth as _mcp_auth
from tortoise import embed_metering as _embed_metering  # #4488 encode measurement
from tortoise.query_refusal import QueryOmitted as _QueryOmitted
from tortoise.query_refusal import bind_read_refusal as _bind_read_refusal
from tortoise.query_refusal import current_transport_signal as _current_transport_signal

_log = logging.getLogger(__name__)


def _load_dotenv(path: str | None = None) -> None:
    """Apply the repo-root ``.env`` — the daemon's half of the #12407 seam.

    The parser lives in :mod:`tortoise.dotenv_file` and is shared with the
    reporting verbs (``tortoise config show`` / ``doctor``), because a second
    parser would be a report that can disagree with the loader it describes.
    See that module for the file format and the regular-files-only rule.

    Only sets environment keys that are ABSENT from ``os.environ`` — a key
    that is explicitly set, even to the empty string, is never overridden.
    That presence test is load-bearing: ``tools/ask_shape_rate.py`` narrows
    the non-pinned provider keys to ``""`` (present-but-unkeyed) so a later
    ``_load_dotenv()`` cannot re-arm them and defeat the reader pin (#4582).
    An explicit TORTOISE_DB_URI in the process env always wins. Mirrors the
    hosted entrypoint philosophy: the DB target must be explicit, never
    accidental.

    ⚠️ The CLI verbs deliberately do NOT call this (#12407): loading here and
    not there is exactly the divergence ``config show`` now reports, and
    widening the load to every verb would change what every ``.env`` in the
    wild does to every command. The asymmetry is the disclosed contract, not
    an oversight.
    """
    _dotenv_file.load_dotenv(path)


if "pytest" not in sys.modules:
    _load_dotenv()  # resolve TORTOISE_DB_URI from repo-root .env (skipped under pytest)


# ── Safety annotations ───────────────────────────────────────────
# readOnlyHint=true: agent auto-approves, no confirmation needed
# destructiveHint=true: agent MUST get human confirmation
# idempotentHint=true: repeated calls have no extra side effects

# ----
# Server instructions (epic #2080 end-state seam #2126 — Claude-family
# priming). FastMCP exposes these via the MCP initialize handshake; Claude
# Code / Claude Desktop / Cursor / Codex attach them to the system prompt,
# so this block is the low-cost per-turn memory-usage guidance for every
# MCP-capable harness (the pull side of the seams; the per-turn push side is
# volunteer-turn.sh registered via `tortoise install <harness>`).
_MCP_INSTRUCTIONS = (
    "You are connected to Tortoise, an epistemic memory graph. "
    # ⛔ THE NAMES HERE ARE SERVED ON EVERY `initialize` — they must be names a client
    # can actually call (#11609 lane P12 review, finding 3). This text named
    # `tortoise_query`, which the P12 archive removed from BOTH registries (no shim, no
    # forwarding row), so every connecting client was pointed at a name that resolves
    # nowhere; it also still named `tortoise_session_capture`, which is RETIRED and only
    # answers through the #3883 shim. Both are replaced by their live destinations, read
    # from `RETIRED_USE_INSTEAD` rather than chosen here.
    "tortoise_search finds durable facts; tortoise_get fetches one thing with evidence; "
    "tortoise_explore walks connections; tortoise_ingest ingests text, a URL, or a file. "
    "Call tortoise_discover_tools to browse deferred atomic domain toolsets, then use "
    "tortoise_read_tool / tortoise_write_tool / tortoise_admin_tool (matching risk tier) "
    "to run them. "
    "Only persist information that is durable, factual, and reusable — "
    "not transient task chatter. Cite what you act on, and prefer the "
    "structured pointKinds over free text. If a search/query returns "
    "nothing relevant, say so plainly instead of fabricating recollection. "
    # #10084 / #17513: the RATIONALE and the detailed `graph` rules live HERE,
    # once per session, and not in `GRAPH_ARGUMENT_DESCRIPTION` — that string is
    # copied onto every advertising tool's schema, so a paragraph there is paid
    # N_tools times in every client payload (the schema is what a venue refuses,
    # #10084). What stays on the parameter is the compact guard a caller needs
    # even on a host that ignores or truncates `initialize.instructions`.
    "Write tools take an optional `graph` argument. It is optional because a "
    "graph is working context, not an identity, so the target is stated per "
    "call rather than bound into the connection (#9340). "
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
    "Accepts, in order of preference: the graph's id, its namespace (e.g. "
    "`org_<workspace>_<graph_id>`), or its name when unique in this workspace. On hosted connections, use "
    '`tortoise_read_tool(name="graph_overview", arguments={"section": "graph_metadata"})` for display names, '
    'IDs, and namespaces. Pass `{"section": "graphs"}` for namespaces alone. An unknown, '
    "ambiguous, deleted or other-workspace graph is refused. Any graph OTHER "
    "than `default` needs a HOSTED workspace connection: a stdio or self-host "
    "server has no workspace graph set to resolve a name or id against, so it "
    "refuses one rather than guessing a target."
)

mcp = FastMCP("tortoise", instructions=_MCP_INSTRUCTIONS)

# ── MCP tool-call telemetry (#889) ─────────────────────────────────
# One structured analytics event per MCP tool call — friction evidence for the
# surface-design epic (#888). Installed at mcp.call_tool, the single dispatch
# point every transport (stdio, streamable HTTP, programmatic) funnels
# through, so no per-tool instrumentation is needed. Transport-level auth
# (OrgResolutionMiddleware) runs BEFORE this point in HTTP mode: latency
# therefore measures tool execution only, and authenticated requests already
# carry the org_id ContextVar (empty string for unauthenticated paths).
# Fail-safe by construction: every emission path is try/except'd and
# fire-and-forget, so a telemetry failure can never break a tool call.


def _validation_error_kind(exc: PydanticValidationError) -> str:
    """error_kind for a pydantic validation failure: '<error_type>:<field>'.

    e.g. "missing:query" (required field absent) or "string_type:message"
    (wrong type). The #888 root-cause diagnostic (COUNT vs NAMING vs
    DESCRIPTIONS vs STEERING) needs bad calls distinguishable from execution
    failures, and the offending field is the steering signal.
    """
    try:
        errors = exc.errors()
    except Exception:
        return type(exc).__name__
    if not errors:
        return "validation"
    first = errors[0]
    err_type = str(first.get("type") or "validation")
    loc = first.get("loc") or ()
    field = ".".join(str(p) for p in loc)
    return f"{err_type}:{field}" if field else err_type


def _classify_mcp_call_error(exc: BaseException) -> tuple[str, str | None]:
    """Map a dispatch exception to (status, error_kind).

    validation_error → an ARGUMENT refusal: pydantic argument-validation
        failures (raised raw or wrapped by fastmcp's ValidationError, whose
        __cause__ carries the pydantic errors) with error_kind =
        '<error_type>:<field>'; a `graph` argument that names no reachable
        graph (`mcp_auth.GraphTargetError`, raised as a `ToolError` carrying its
        own machine-readable `code`) with error_kind = that code, e.g.
        `invalid_graph` — the caller's input, not a server fault, so it must
        not be bucketed with `exec_error`.
    auth_error → AuthorizationError.
    exec_error → everything else; error_kind = the exception class name,
        unwrapping fastmcp's ToolError/FastMCPError wrapper to the underlying
        cause so the class stays diagnostic (RuntimeError, not ToolError).
    """
    if isinstance(exc, PydanticValidationError):
        return "validation_error", _validation_error_kind(exc)
    if isinstance(exc, FastMCPValidationError):
        cause = exc.__cause__
        if isinstance(cause, PydanticValidationError):
            return "validation_error", _validation_error_kind(cause)
        return "validation_error", type(exc).__name__
    if isinstance(exc, AuthorizationError):
        return "auth_error", type(exc).__name__
    kind_exc = exc
    for _ in range(5):  # bounded unwrap: ToolError → cause (RuntimeError etc.)
        if (isinstance(kind_exc, (ToolError, FastMCPError))
                and kind_exc.__cause__ is not None
                and kind_exc.__cause__ is not kind_exc):
            kind_exc = kind_exc.__cause__
        else:
            break
    if isinstance(kind_exc, _mcp_auth.GraphTargetError):
        # #9340: the `graph` argument named no graph this caller may reach.
        # That is a CALLER-side argument refusal, not a server fault: bucketing
        # it as `exec_error / ToolError` made the class unmeasurable (and left
        # `GraphTargetError.code` written by nobody), so "how often do
        # connectors send an invalid graph" — the question this new surface most
        # needs to answer — was unanswerable from the mcp_tool_call series.
        return "validation_error", getattr(kind_exc, "code", None) or "invalid_graph"
    return "exec_error", type(kind_exc).__name__


# In-flight telemetry writes (executor futures) — kept so verification/tests
# can await them and so GC never collects a pending future mid-write.
_pending_telemetry: set = set()


# ── #3675: result-bearing telemetry on ``mcp_tool_call`` ────────────────────
# Until this, the row carried no result information at all, so ``status ==
# "ok"`` — which at the time meant ONLY "the tool did not raise" — was the
# entire success signal. (Since #8135 it means "the dispatch neither raised nor
# returned a failure `_safe` swallowed"; the definition below is the PRE-#8135
# one, kept because it is the reason this block exists.) A ``tortoise_search``
# that returned 8 relevant points and one that returned NOTHING were the same
# row. That is why the activation scorecard
# (#3674) ships ``recall_attempted`` and refuses to ship "answered from
# memory": it can see the ATTEMPT and not the ANSWER.
#
# ``result_count`` is the number of ITEMS the call returned. It is emitted when
# the result shape makes the count KNOWABLE, and ``None`` when it does not —
# ``None`` (or an absent key on a pre-#3675 row) and ``0`` are DIFFERENT FACTS:
# ``0`` is "the tool ran and returned nothing", ``None`` is "this call's result
# was not countable" (a write op returning ``{"id": ...}``, the wait-bound
# refusal, a transport error). A consumer that reads the first as the second
# recreates the exact ambiguity this prop exists to remove, so the two are never
# collapsed here.
#
# ⚠️ NOT ``abstained``. #3675's body pairs ``result_count`` with an ``abstained``
# flag for the ``POST /v1/ask`` abstention path (#1987) — but that path NO
# LONGER EXISTS: ``tortoise_ask`` was made eval-only and removed from the MCP
# surface, the SDK and REST (#3849 / #3929), and no MCP tool can abstain (the
# reader/abstention machinery is reachable only from the eval lane). An
# ``abstained`` prop would therefore have NO producer: it could only ever be
# ``None`` (unreadable as "did not abstain") or a hardcoded ``False`` (a
# fabricated fact about a call that never had the option). Neither is a
# measurement, so the key is deliberately NOT registered. If an abstaining MCP
# surface ever returns, register the prop together WITH its producer.
#
# ⚠️ COUNTS ONLY, never content. ``result_count`` is an integer, so no retrieved
# text, point id, label or other free text can reach the analytics sink through
# it — the PII guarantee (#501) is unaffected.

#: Keys under which a tool result carries its item collection, in priority
#: order. ``result`` is FastMCP's own ``x-fastmcp-wrap-result`` envelope for a
#: function annotated ``-> list[...]`` — measured on FastMCP 4.2.6 (the pin then;
#: 4.2.7 derives the same shape), where the wrap comes from the OUTPUT SCHEMA's
#: flag, and a tool with NO schema structures a dict ONLY — an unannotated list
#: has none (`fastmcp/tools/base.py:537-549`).
#: ``results`` is ``tortoise_recall``'s non-subgraph envelope and ``nodes`` its
#: subgraph one; both are on the scorecard's retrieval allowlist, so a shape
#: that stopped being countable would blind the measurement rather than be
#: silently miscounted.
_MCP_RESULT_COLLECTION_KEYS = ("result", "results", "nodes")


def _mcp_result_count(result: Any) -> int | None:
    """Items returned by a dispatched tool call, or ``None`` when UNKNOWABLE.

    Deliberately shape-driven and deliberately NOT a guess. Only a payload that
    IS a collection, or a mapping carrying one under a known key, yields a
    number. Everything else — a write op's ``{"id": ...}``, the wait-bound
    refusal's ``{"error": {...}}``, a mapping whose ``results`` value is not a
    list, a result with no structured payload — yields ``None`` and the key is
    emitted as null. A heuristic that picked "the longest list" would produce a
    PLAUSIBLE WRONG NUMBER, which is worse than no number: a consumer cannot
    tell it from a right one, and the scorecard's whole contract is that a
    count it reports is exact or refused.
    """
    payload = getattr(result, "structured_content", result)
    # Defensive, per this seam's governing rule ("a telemetry bug must never
    # mask or break the tool call itself"): the count is computed INSIDE the
    # dispatch try block, so anything escaping here would be classified as an
    # exec_error and RE-RAISED at the caller. The shapes above are plain
    # isinstance/len checks on a real list, so this cannot fire today — it is
    # the cost of a telemetry helper being allowed to sit on the hot path.
    try:
        if isinstance(payload, list):
            return len(payload)
        if isinstance(payload, dict):
            for key in _MCP_RESULT_COLLECTION_KEYS:
                value = payload.get(key)
                if isinstance(value, list):
                    return len(value)
    except Exception:
        return None
    return None


def _emit_mcp_tool_call_telemetry(org_id: str, tool_name: str, status: str,
                                  latency_ms: int, error_kind: str | None,
                                  result_count: int | None = None) -> None:
    """Fire-and-forget, fail-safe analytics write. Never raises, never blocks.

    ``status`` is one of this full set — the vocabulary is stated HERE because
    this is the single emission point for ``mcp_tool_call``:

    - ``ok`` — the call completed.
    - ``validation_error`` / ``auth_error`` / ``exec_error`` — mapped by
      ``_classify_mcp_call_error`` (``error_kind`` = the offending field, the
      exception class, or the unwrapped cause's class name, respectively);
      the #236 stdio auth gate is the OTHER ``auth_error`` producer, with
      ``error_kind = "stdio_auth_gate"`` — it is not an exception class, so it
      is not produced by that classifier. That kind is emitted ONLY when the
      transport in force is ``"stdio"``: the gate's message prefix is shared
      by the HTTP tenant-context refusal and by `_safe`'s unset-transport
      refusal, which record ``auth_error`` with ``error_kind = None`` rather
      than claim a gate they never touched. ``exec_error`` has ONE more
      producer family, with ``error_kind = "safe_error"``: a dispatch that
      answered with an `_SafeError` dict instead of raising. TWO producers
      write that kind, both deliberately, and it is the same class in both
      cases — "the tool answered with a failure payload, nothing raised":

      * a failure `_safe` CAUGHT — the general `_SafeError` payload (#8135) and
        the wrap envelope the tool's own schema forbids (#8482);
      * a TOOL-BODY refusal the SDK was never called for — an argument
        validation branch (`page must be >= 1`, an unrecognised recall mode, a
        tag/option cap), a caller-side gate (`GitHub not connected`), or a
        transport exclusion (`_http_excluded_error`). Before #9084 those were
        plain dicts and read ``ok``.

      Do NOT read ``error_kind == "safe_error"`` as "the SDK/backend failed":
      it covers both families, and NOTHING IN THIS ROW separates them — the
      emitted props are ``tool_name`` / ``status`` / ``latency_ms`` /
      ``error_kind`` / ``result_count``, so the row carries no payload at all.
      The payload's ``code`` does not separate them either, in EITHER
      direction: `_safe`'s generic branch carries no ``code`` and neither do
      most tool-body argument refusals, and where a code IS present it collides
      (``ERR_QUOTA`` is emitted by `_safe`'s quota branch AND by a tool body's
      own tag/option cap). Separating the families needs the call site and its
      payload, or a new prop carrying the producer. ``status ==
      "exec_error"`` is the failure column; ``safe_error`` names HOW it was
      reported.
    - ``timeout`` — the transport wait bound fired at this seam
      (``error_kind = "wait_bound"``).
    - ``cancelled`` — the caller cancelled the dispatch
      (``error_kind = "caller_cancelled"``).
    - ``refused`` — the TRANSPORT had already refused and answered this request
      before this seam could wait on it; the refusal is recorded once here
      instead of being duplicated as a false ``timeout``
      (``error_kind = "transport_wait_bound"``).

    The first four are the #889 set; ``timeout``, ``cancelled`` and ``refused``
    were added by #3834. ``result_count`` (#3675) is the result-bearing prop:
    the number of items the call returned, or ``None`` when the shape of the
    result makes the count unknowable — see the block above, and read ``0`` and
    ``None`` as two different facts.

    ⚠️ COMPARABILITY BREAK — #8135, and it must be stated rather than shipped as
    a silent improvement. ``mcp_tool_call`` is an established dispatch series:
    the p99 22.5 s population the #3834 wait bound was JUSTIFIED by, and the
    series the activation scorecard's stages 4/5 read. Before #8135 a call
    whose failure `_safe` swallowed was recorded ``ok``, so the ``ok`` RATE of
    any window that straddles that deploy is not comparable with one that does
    not — retroactively nothing changes (no row is rewritten), and only NEW rows
    carry the corrected classification. No reader changes behaviour: the
    scorecard's stage 4 counts by ``tool_name`` ALONE (#4039) and stage 5 reads
    ``result_count``, ``retention_indicator`` reads ``result_count``, and
    ``tools/surface_manifest.telemetry_tools`` reads ``tool_name`` — none of
    them filters on ``status`` (verified repo-wide). The break is therefore in
    what the series MEANS, not in what any consumer computes from it.

    The #888 research brief
    (``docs/epics/2026-08-11-888-surface-design/01-research-brief.md``) still
    lists only the original four — it is #888's artifact, not this lane's, so it
    is deliberately not edited here and this docstring is the live vocabulary.

    The Supabase write (sync httpx POST, up to 5s timeout in
    _track_analytics_event) runs OFF the tool-call hot path: on the bounded
    daemon telemetry control-plane pool when an event loop is running (all
    server transports; #16416 — never the loop's shared default executor,
    whose threads a slow read may hold), else on a daemon thread. Any failure
    is logged and swallowed — telemetry must never break a tool call.
    """
    # ``result_count`` stays INSIDE this literal dict (rather than being added
    # conditionally) on purpose: ``tests/test_telemetry_registration.py``'s
    # structural guard resolves an emit site's prop keys from its dict literal,
    # so a conditional add would put the new key OUTSIDE the guard that exists
    # to catch exactly this class of silent strip.
    props = {"tool_name": _mcp_auth._sanitize_for_log(tool_name),
             "status": status,
             "latency_ms": latency_ms, "error_kind": error_kind,
             "result_count": result_count}

    def _write() -> None:
        try:
            from tortoise.hosted_api import _track_analytics_event
            _track_analytics_event(org_id, "mcp_tool_call", props)
        except Exception:
            _log.debug("mcp_tool_call telemetry write failed", exc_info=True)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and not loop.is_closed():
        try:
            # #16416: the loop's shared default executor (`run_in_executor(None,
            # ...)`) is the same 8-thread pool a slow read can saturate; the
            # dedicated telemetry pool is daemon, bounded, and isolated from it.
            # Track the CONCURRENT future (not an `asyncio.wrap_future` result):
            # a process-lifetime worker may outlive the loop that submitted it,
            # so a loop-bound asyncio future would both strand the entry in
            # `_pending_telemetry` (its callback never runs after loop close)
            # and break a later `_flush_mcp_telemetry` on a different loop.
            # The flush wraps each entry on ITS OWN running loop.
            cfut = monitoring.control_plane_worker("telemetry").submit(_write)
            _pending_telemetry.add(cfut)
            cfut.add_done_callback(_telemetry_done)
            return
        except Exception:
            _log.debug("mcp_tool_call telemetry schedule failed", exc_info=True)
            return
    try:
        threading.Thread(target=_write, daemon=True).start()
    except Exception:
        _log.debug("mcp_tool_call telemetry thread start failed", exc_info=True)


def _telemetry_done(fut) -> None:
    """Settle one in-flight telemetry future (retrieves any backlog refusal)."""
    _pending_telemetry.discard(fut)
    if not fut.cancelled():
        exc = fut.exception()
        if exc is not None:
            _log.debug("mcp_tool_call telemetry dropped: %r", exc)


async def _flush_mcp_telemetry() -> None:
    """Await all in-flight telemetry writes (verification / tests)."""
    pending = list(_pending_telemetry)
    if pending:
        loop = asyncio.get_running_loop()
        await asyncio.gather(
            *(asyncio.wrap_future(fut, loop=loop) for fut in pending),
            return_exceptions=True,
        )


# ── #3834: the MCP-level wait bound ────────────────────────────────
# The HTTP transport's WaitBoundMiddleware bounds the REST routes, but it is
# INERT for MCP tool calls: FastMCP 4.2.6 runs Streamable-HTTP in SSE mode and
# starts the EventSourceResponse BEFORE dispatching the tool
# (``mcp/server/streamable_http.py`` — "Start the SSE response (this will send
# headers immediately)"), so ``http.response.start`` is on the wire within
# milliseconds and there is no refusal left to substitute. The measured
# population — the 7,795 ``mcp_tool_call`` events, p99 22.5 s, max 157 s — is
# exactly this dispatch, so the bound is enforced HERE, at ``mcp.call_tool``:
# the single seam every transport funnels through. It is applied across the
# registry rather than per tool (no tool name is referenced), so the 98→25
# surface rebuild (#4282) cannot throw it away.

#: Tool dispatches abandoned past the bound, held only so their late
#: result/exception is retrieved (never "exception was never retrieved"), so the
#: #2850 workload gauge stays non-idle while they run, and so a test can await
#: them. Entries remove themselves on completion.
_pending_mcp_wait_bound: set = set()

#: Breach-telemetry SCHEDULING futures (the telemetry pool's submit future),
#: tracked only so a late exception on it is retrieved. The write's own future
#: is tracked by the shared writer in ``hosted_api``.
_pending_mcp_wait_bound_telemetry: set = set()

#: The breach marker on a refused result's ``_meta``. A client can branch on it
#: without parsing prose; ``_wrapped_call_tool`` reads it to keep the
#: accompanying ``mcp_tool_call`` telemetry out of ``ok`` — ``timeout`` when this
#: seam's own deadline fires, or ``refused``/``transport_wait_bound`` when the
#: transport already refused the request and this seam suppresses its duplicate.
_WAIT_BOUND_META_KEY = "tortoise_wait_bound"


def _hold_mcp_dispatch_after_request(task, *, surface: str | None = None,
                                    org_id: str | None = None,
                                    tool_name: str | None = None,
                                    route_path: str | None = None,
                                    method: str | None = None,
                                    idempotency_fingerprint: str | None = None) -> None:
    """Keep an abandoned MCP dispatch tracked, and hold the #2850 gauge for it.

    The round-1 fix moved ``InFlightMiddleware`` inside ``WaitBoundMiddleware``
    so an abandoned REST handler keeps counting until it finishes — else the
    watchdog's idle predicate reads idle while abandoned work still runs. That
    ordering does NOT cover this seam: the abandoned MCP dispatch is a task
    created inside the MCP app, and the HTTP POST (which the gauge wraps) ends
    as soon as the SSE refusal is written. So this seam holds the gauge itself
    for the life of the abandoned dispatch.

    Called on the TIMEOUT path only. The cancellation path is the opposite case
    (the cancellation is propagated into the dispatch); see the ``except
    asyncio.CancelledError`` branch in ``_await_under_mcp_wait_bound``. The gauge
    exits in a ``finally`` so a raising abandoned dispatch cannot leak a slot.

    #13173: when the abandoned dispatch finally settles, its terminal outcome
    (landed / failed / cancelled) is recorded in the monitoring counter, a
    structured log line, and outcome telemetry — carrying org_id, tool name,
    and the server-computed idempotency fingerprint (empty when unkeyed).
    """
    if any(v is not None for v in (surface, org_id, tool_name, route_path,
                                   method, idempotency_fingerprint)):
        prev = _mcp_auth.wait_bound_outcome_meta(task)
        _mcp_auth.attach_wait_bound_outcome_meta(
            task,
            surface=surface if surface is not None else prev.get(
                "surface", monitoring.WAIT_BOUND_SURFACE_MCP),
            org_id=org_id if org_id is not None else prev.get("org_id", ""),
            tool_name=(tool_name if tool_name is not None
                       else prev.get("tool_name", "")),
            route_path=(route_path if route_path is not None
                        else prev.get("route_path", "")),
            method=method if method is not None else prev.get("method", ""),
            idempotency_fingerprint=(
                idempotency_fingerprint if idempotency_fingerprint is not None
                else prev.get("idempotency_fingerprint", "")))
    monitoring.workload_enter()
    _pending_mcp_wait_bound.add(task)

    def _done(t) -> None:
        _pending_mcp_wait_bound.discard(t)
        try:
            safe_failures = getattr(t, "_tortoise_wait_bound_safe_failures", None)
            outcome = _mcp_auth.abandoned_task_outcome(
                t, result_is_failure=lambda r: _mcp_result_is_failure(
                    r, safe_failures))
            error_class = _mcp_auth.abandoned_task_error_class(t)
            meta = _mcp_auth.wait_bound_outcome_meta(t)
            surface_name = (meta.get("surface")
                            or monitoring.WAIT_BOUND_SURFACE_MCP)
            org = meta.get("org_id") or ""
            tool = meta.get("tool_name") or ""
            route = meta.get("route_path") or "/mcp"
            meth = meta.get("method") or "POST"
            fp = meta.get("idempotency_fingerprint") or ""
            try:
                monitoring.record_wait_bound_outcome(
                    surface_name, outcome, tool=tool or route)
            except Exception:
                _log.warning("mcp wait-bound outcome count failed", exc_info=True)
            error_suffix = (f" error_class={error_class}"
                            if error_class is not None else "")
            with contextlib.suppress(Exception):
                _log.info(
                    "wait-bound abandoned dispatch outcome: surface=%s "
                    "outcome=%s tool=%s route=%s org_id=%s "
                    "idempotency_fingerprint=%s%s",
                    surface_name, outcome, tool, route, org, fp,
                    error_suffix)
            try:
                _emit_mcp_wait_bound_outcome_off_loop(
                    org, tool, outcome, idempotency_fingerprint=fp,
                    route_path=route, method=meth,
                    error_class=error_class)
            except Exception:
                _log.debug("mcp wait-bound outcome telemetry emit failed",
                           exc_info=True)
        finally:
            monitoring.workload_exit()

    task.add_done_callback(_done)


def _emit_mcp_wait_bound_breach_off_loop(org_id: str, latency_ms: int,
                                         name: str,
                                         stages: dict | None = None,
                                         idempotency_fingerprint: str = "") -> None:
    """Schedule the shared breach writer OFF the event loop (#3834 G1).

    The writer is ``hosted_api._emit_wait_bound_breach`` — the SAME single emit
    site the REST arm uses — but ``hosted_api`` imports ``mcp_server`` at module
    scope, so this module cannot import it back at module scope. Importing it
    lazily HERE, on the loop and on the BREACH path, built the whole hosted
    FastAPI app before the refusal could be written: measured in a fresh process
    against a 0.05 s bound, the refusal came back after ~2–4 s (load-dependent)
    with the event loop frozen for the same span — the refusal is the product on
    this path, so a late one defeats the unit. The lazy import therefore lives
    INSIDE the callable submitted to the telemetry pool
    (``monitoring.control_plane_worker("telemetry")``, daemon workers, bounded
    backlog; #3498): the worker thread pays the import, the loop writes the
    refusal. The single emit site is unchanged — only where its module is
    imported moved.
    """
    # #3834 F-3: sanitize the client-supplied tool name at the analytics sink.
    # The helper is shared with the REST arm (``mcp_auth``), not a third copy —
    # ``mcp_server`` already imports that module, so this pays no ``hosted_api``
    # import. Sanitized on the loop (pure and cheap), so the off-loop closure
    # carries only the safe value.
    safe_name = _mcp_auth._sanitize_for_log(name)
    # #10602: count the breach on THIS thread, before the emit is submitted.
    # ``submit`` returns a PRE-FAILED future when the telemetry pool's bounded
    # backlog is full — the saturation that also causes breaches — so a counter
    # incremented inside ``_emit`` would under-count precisely when it matters.
    #
    # EXACTLY-ONCE across the whole `/mcp` surface: the shared helper
    # `_count_mcp_wait_bound_breach_once` is the module's only
    # `record_wait_bound_breach` call site, and the seam reaches it from exactly
    # one place — the ``else`` of
    # ``if _wait_bound_refused():``. The two ``dispatched=False`` returns
    # deliberately emit nothing (the transport already answered and already
    # counted, as ``mcp``), so one refused MCP request is one count no matter
    # which detector saw it. `test_the_mcp_module_has_exactly_one
    # _breach_counting_site` pins that a second site is not added.
    #
    # ⛔ THE COUNT IS CLAIMED, not merely performed. `_wait_bound_refused()` is
    # one-directional (it suppresses THIS seam when the middleware went first),
    # so in the reverse order — the seam refusing first, the middleware's own
    # bound expiring later in the same request — the middleware would count a
    # second time for one refusal. `_claim_wait_bound_count()` makes whichever
    # detector fires FIRST the only counter, in both orders.
    #
    # ⛔ WRAPPED, the same rule the emit below carries: telemetry must never
    # turn a refusal into a generic error. This call sits on the refusal path
    # BEFORE `_wait_bound_refusal_result` builds its `-32009` body, so a raise
    # here would replace that legible refusal with a bare tool error — the
    # observation destroying the thing it observes (#3834/#10602).
    _count_mcp_wait_bound_breach_once()

    def _emit() -> None:
        try:
            from tortoise import hosted_api as _ha
            _ha._emit_wait_bound_breach(
                org_id, "/mcp", "POST", latency_ms, tool_name=safe_name,
                stages=stages,
                idempotency_fingerprint=idempotency_fingerprint)
        except Exception:  # telemetry must never turn a refusal into an error
            _log.debug("mcp wait-bound telemetry emit failed", exc_info=True)

    try:
        fut = monitoring.control_plane_worker("telemetry").submit(_emit)
    except Exception:  # telemetry must never turn a refusal into an error
        _log.debug("mcp wait-bound telemetry schedule failed", exc_info=True)
        return
    _pending_mcp_wait_bound_telemetry.add(fut)

    def _done(f) -> None:
        _pending_mcp_wait_bound_telemetry.discard(f)
        # ``submit`` returns a PRE-FAILED future when the telemetry worker's
        # bounded backlog is full (``_WorkerBacklogFull``) — the saturation
        # that also causes breaches. Mirror ``hosted_api._telemetry_done`` so
        # the outer hop's drop is traceable rather than silent (#3834 H3).
        if not f.cancelled() and f.exception() is not None:
            _log.debug(
                "mcp wait-bound telemetry schedule dropped: %r", f.exception())

    fut.add_done_callback(_done)


def _emit_mcp_wait_bound_outcome_off_loop(org_id: str, tool_name: str,
                                          outcome: str, *,
                                          idempotency_fingerprint: str = "",
                                          route_path: str = "/mcp",
                                          method: str = "POST",
                                          error_class: str | None = None) -> None:
    """Schedule the shared abandoned-outcome writer OFF the event loop (#13173).

    Mirrors ``_emit_mcp_wait_bound_breach_off_loop``: the lazy import of
    ``hosted_api`` lives inside the telemetry-worker closure so the completion
    callback never imports the hosted app on the loop. Outcome counting and the
    structured log already happened synchronously; this is best-effort telemetry.
    """
    safe_name = _mcp_auth._sanitize_for_log(tool_name or "")
    safe_route = _mcp_auth._sanitize_for_log(route_path or "/mcp")

    def _emit() -> None:
        try:
            from tortoise import hosted_api as _ha
            _ha._emit_wait_bound_outcome(
                org_id, safe_route, method or "POST", outcome,
                tool_name=safe_name or None, error_class=error_class,
                idempotency_fingerprint=idempotency_fingerprint)
        except Exception:
            _log.debug("mcp wait-bound outcome telemetry emit failed",
                       exc_info=True)

    try:
        fut = monitoring.control_plane_worker("telemetry").submit(_emit)
    except Exception:
        _log.debug("mcp wait-bound outcome telemetry schedule failed",
                   exc_info=True)
        return
    _pending_mcp_wait_bound_telemetry.add(fut)

    def _done(f) -> None:
        _pending_mcp_wait_bound_telemetry.discard(f)
        if not f.cancelled() and f.exception() is not None:
            _log.debug(
                "mcp wait-bound outcome telemetry schedule dropped: %r",
                f.exception())

    fut.add_done_callback(_done)


# Captured before wrapping — the middleware chain re-dispatches
# call_tool(run_middleware=False) internally; the wrapper passes those
# through untouched so exactly ONE event is emitted per client tool call.
_original_call_tool = mcp.call_tool

#: The key ``hosted_api.WaitBoundMiddleware`` writes the transport arrival time
#: under, on the shared ASGI ``scope["state"]`` dict (the same dict the auth
#: dependency writes ``org_id`` into).
_WAIT_BOUND_ARRIVAL_KEY = "_wait_bound_t0"

#: The key the middleware sets when IT has already emitted the breach event and
#: answered the caller (#3834 F-2). The seam reads it so one request records
#: exactly one ``transport_wait_bound_exceeded``.
_WAIT_BOUND_REFUSED_KEY = "_wait_bound_refused"

#: The key claiming the #10602 breach COUNT for this request. ``_WAIT_BOUND_REFUSED_KEY``
#: is one-directional — it suppresses this seam when the middleware went first,
#: never the other way — so a request whose seam refused first would be counted a
#: second time when the middleware's own bound expires later in the same request
#: (fastmcp's ``json_response`` mode: no response starts before dispatch, so the
#: seam's deadline has not collapsed and it can win the race).
#: Same literal as ``hosted_api._WAIT_BOUND_COUNTED_STATE``.
_WAIT_BOUND_COUNTED_KEY = "_wait_bound_counted"

#: #16154 — only these MCP tools may bind a child refusal signal.
#: Separately named tools (including recall) keep their work live even
#: when they reach the same collector.
_QUERY_REFUSAL_TOOLS = frozenset({
    "tortoise_search_knowledge", "tortoise_issue_insight", "tortoise_search",
})


def _wait_bound_http_scope() -> dict | None:
    """The HTTP ASGI scope for this tool call, or None off-HTTP."""
    candidates: list = []
    try:
        from fastmcp.server.dependencies import get_http_request
        candidates.append(get_http_request())
    except Exception:
        pass
    try:
        from fastmcp.server.http import _current_http_request
        candidates.append(_current_http_request.get())
    except Exception:
        pass
    for request in candidates:
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict):
            return scope
    return None


def _wait_bound_state() -> dict | None:
    """The shared ASGI ``scope["state"]`` dict, or None off-HTTP.

    Both the transport arrival stamp (#3834 F1) and the already-refused flag
    (#3834 F-2) ride this one dict, which ``hosted_api.WaitBoundMiddleware``
    writes and Starlette's ``Mount`` forwards to this sub-app as the SAME
    mapping.

    HTTP-only by construction: on stdio there is no request, so this returns
    None. It deliberately never raises — a missing dict means "no transport
    stamp / no refusal", never "fail the tool call". ``get_http_request`` is
    tried first because it is the public API, but its MCP-SDK ``request_ctx``
    branch can return a protocol object rather than the Starlette request, so
    FastMCP's HTTP ContextVar is the reliable fallback.
    """
    candidates: list = []
    try:
        from fastmcp.server.dependencies import get_http_request
        candidates.append(get_http_request())
    except Exception:
        pass
    try:
        from fastmcp.server.http import _current_http_request
        candidates.append(_current_http_request.get())
    except Exception:
        pass
    for request in candidates:
        scope = getattr(request, "scope", None)
        if not isinstance(scope, dict):
            continue
        state = scope.get("state")
        if isinstance(state, dict):
            return state
    return None


def _wait_bound_idempotency_key(arguments=None) -> str:
    """Optional ``X-Idempotency-Key`` header, else a tool-argument
    ``idempotency_key`` (#13173 Step 2 MCP surface), else ``""``.

    The returned raw value is only ever passed to
    :func:`mcp_auth.wait_bound_idempotency_fingerprint` (hashed); it is never
    logged or published.
    """
    scope = _wait_bound_http_scope()
    if scope is not None:
        header_key = _mcp_auth.idempotency_key_from_scope(scope)
        if header_key:
            return header_key
    if isinstance(arguments, dict):
        arg_key = arguments.get("idempotency_key")
        if isinstance(arg_key, str):
            return arg_key.strip()
    return ""


def _wait_bound_arrival() -> float | None:
    """When the HTTP request arrived at the transport, or None off-HTTP.

    The stamp is written by ``hosted_api.WaitBoundMiddleware`` and is what makes
    the bound ONE deadline instead of two (#3834 F1). The middleware cannot
    bound an MCP *tool call* — Streamable-HTTP starts the SSE response BEFORE
    dispatching the tool — so it hands this seam the SAME arrival time and the
    seam waits only the REMAINING part of the bound. Without it the
    caller-visible wait is pre-SSE cost + bound (measured: 0.522 s for an
    advertised 0.3 s bound) and a slow org resolution can push the total past
    the 15 s client budget with no legible refusal.

    HTTP-only by construction, so on stdio it returns None and the full bound
    applies.
    """
    state = _wait_bound_state()
    if state is not None:
        stamp = state.get(_WAIT_BOUND_ARRIVAL_KEY)
        if isinstance(stamp, (int, float)):
            return float(stamp)
    return None


#: #10749: the ABSOLUTE deadline (``time.monotonic()`` + the seam's ``remaining``) the wait-bound
#: seam will enforce for this dispatch, as a ContextVar.
#:
#: ⛔ It is the FIRST/initial deadline, not a hard cap on everything the seam may spend. On the
#: #4055 one-time cold-setup exemption the seam DRAINS the load and RE-ARMS
#: (``mcp_auth.await_under_wait_bound``: ``remaining = max(0.0, float(timeout))``), so it can
#: enforce up to 2x the original bound while the handler clamps under the EARLIER deadline — a
#: health call that takes the exemption can therefore report an avoidable ``status="unknown"``.
#: The direction is SAFE (over-clamped, never under), which is why the clamp keeps using this value
#: rather than tracking the re-arm; it is recorded so a future reader does not take the
#: ``unknown`` on that path for a store fault.
#:
#: ``_wait_bound_arrival()`` is None on stdio and on the self-hosted apps (only
#: ``hosted_api.WaitBoundMiddleware`` writes that stamp) — but the seam still enforces the FULL
#: ``_TRANSPORT_WAIT_BOUND_S`` there (``remaining = float(_mcp_auth._TRANSPORT_WAIT_BOUND_S)  #
#: stdio / no HTTP request``), so "no stamp" is NOT "no deadline": re-deriving the deadline from
#: the stamp alone read that arm as unbounded and left the tool's 26.0 s tail inside a 10.0 s
#: bound, which is #10749's defect preserved on stdio and self-hosted HTTP.
#:
#: ⛔ A DEADLINE, not the DURATION the seam happens to have left when it bound this. A duration is
#: frozen at bind time, and the seam's own ``wait_for(shield(task), remaining)`` clock started THEN
#: — so anything the dispatch spends before the handler clamps (graph resolution, `_get_org_sdk()`)
#: would be silently un-deducted, and the handler would claim an allowance it no longer has. Measured
#: with a 4.0 s in-dispatch spend: the duration shape granted the full ``bound − reserve`` and the
#: worst case became 13.5 s inside a 10.0 s bound, i.e. the -32009 refusal this change removes.
#: Reading the deadline back at the point of use is what makes the reserve arithmetic true where it
#: is enforced.
#: `None` therefore means "the seam never ran" — a direct in-process call (a unit test,
#: ``_original_call_tool`` reached unwrapped) — the only state where #3143's unclamped allowance is
#: still the right answer.
#: #17317: the current dispatch's write classification, set while
#: `_resolve_graph_argument` plans the target (keeps the helper's 2-arg
#: signature stable for monkeypatched unit tests).
_RESOLVE_GRAPH_WRITES: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_RESOLVE_GRAPH_WRITES", default=False)
_RESOLVE_GRAPH_DELETE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_RESOLVE_GRAPH_DELETE", default=False)
_CURRENT_TOOL_ARGS: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_CURRENT_TOOL_ARGS", default=None)
# The dispatch task inherits the event. Its caller can distinguish a timeout
# after graph authorization from a request that never reached the handler.
_AGENT_ADMITTED: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
    "_AGENT_ADMITTED", default=None)
_WAIT_BOUND_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "tortoise_wait_bound_deadline", default=None)


#: #10749: the margin kept back from the transport deadline AFTER the health tool's other three
#: bounded phases, so a clamped report still has time to be serialised and delivered before the
#: caller's own deadline expires. Nothing waits on it — it is a reserve, not a timeout.
_HEALTH_TAIL_MARGIN_S = 0.5


def _mcp_remaining_wait_bound() -> float | None:
    """Seconds left of the deadline the seam bound for THIS dispatch, or None if it never ran.

    Prefers the ContextVar deadline (it covers stdio and the self-hosted apps, where no arrival
    stamp exists but the bound is still enforced) and SUBTRACTS the time already spent in this
    dispatch, so the number returned is the deadline's remaining life NOW, not when the seam
    started. Falls back to the arrival stamp for a call that reached the tool body without the seam
    binding — the stamp is still a real deadline, and it too is read as of now.
    """
    deadline = _WAIT_BOUND_DEADLINE.get()
    if deadline is not None:
        return max(0.0, float(deadline) - _time.monotonic())
    arrival = _wait_bound_arrival()
    if arrival is None:
        return None
    return max(0.0, float(_mcp_auth._TRANSPORT_WAIT_BOUND_S)
               - (_time.monotonic() - arrival))


#: The documented per-phase bound for the ``quota`` block (``quota.QUOTA_STATE_TIMEOUT``).
#: ⛔ A FALLBACK, never a second source of truth — ``_quota_state_timeout`` reads the real constant
#: whenever the module can supply it, and ``tests/test_10749_health_tail_under_transport_bound.py``
#: pins this figure equal to ``quota.QUOTA_STATE_TIMEOUT`` so the two cannot drift apart silently.
_QUOTA_STATE_TIMEOUT_FALLBACK_S = 3.0

#: Documented defaults for the two ``monitoring`` phase constants, used only when a stale or
#: partially written module cannot supply them (#12482 fresh review, P3). Over-reserving only
#: SHORTENS the allowance and can never widen the tail, so the documented value is the safe
#: fallback. ``test_the_quota_timeout_fallback_is_the_documented_constant`` pins all three, so a
#: constant that moves cannot leave its fallback behind.
_PROBE_TIMEOUT_FALLBACK_S = 1.5
_GRAPH_SIZE_TIMEOUT_FALLBACK_S = 1.5


def _phase_timeout(value: object, fallback: float) -> float:
    """``value`` as a phase timeout in seconds, or ``fallback`` when it cannot be one.

    ⛔ FINITE AND NON-NEGATIVE, not merely convertible (#12482 cycle-5 review, P2 — measured).
    ``float()`` ADMITS ``nan`` and ``inf``, so a corrupted ``monitoring.PROBE_TIMEOUT = float('nan')``
    passed the conversion guard untouched and made ``_health_tail_reserve()`` ``nan``; then
    ``min(knob, remaining - nan)`` returned the KNOB (every ``nan`` comparison is False), so at
    ``remaining`` 10.0 the allowance came back **20.0** with no clamp marker — #10749's defect
    restored, through the helper built to make the arithmetic safe. It also FALSIFIED the
    fallback's own premise ("over-reserving only shortens the allowance and can never widen the
    tail"): ``nan`` widens the allowance back to the FULL unclamped knob — 20.0 at the shipped
    default — with no clamp marker, so the report claims a deep probe it cannot deliver. (Bounded
    by the knob, not by infinity: its ceiling is ``probe_setup_timeout()``'s 300.0. The ``inf``
    arm is the opposite extreme — a reserve of ``inf`` floors the allowance at 0.0.) A negative
    constant points the same way at the reserve (a smaller reserve widens the allowance) and is
    not a duration at the budget site, so both are rejected here rather than at each call site.

    ⛔ Only the DOMAIN is judged; the numeric arms still come from the constant or its documented
    fallback, exactly as before. ``except Exception`` is retained deliberately: this is a planning
    read on the health path, and a broken module can raise anything from ``__float__``.
    """
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except Exception:  # a planning read must never turn the health answer into an error
        return fallback
    return seconds if math.isfinite(seconds) and seconds >= 0.0 else fallback


def _monitoring_timeout(attribute: str, fallback: float) -> float:
    """``monitoring.<attribute>`` as a float, or ``fallback`` when the module cannot supply it.

    ⛔ NEVER RAISES, for the same reason ``_quota_state_timeout`` does not: ``_health_tail_reserve``
    is a PLANNING site outside any ``try`` in ``tortoise_health``'s tail, so an ``AttributeError``
    here reached ``_safe`` and REPLACED the health answer with ``{'error': ...}`` — a payload with
    no ``status`` key at all (measured on the pre-fix tree, ``monitoring.PROBE_TIMEOUT`` deleted and
    ``quota`` intact: ``keys ['error']``). That is a different observable from the stale-QUOTA case
    below, where the last mile depends on how stale the module is: a module that still carries
    ``QuotaCheckError``/``QuotaExceededError`` gets the same ``{'error': ...}`` shape, while one
    missing those classes too has the ``ImportError`` ESCAPE the tool entirely, because ``_safe``'s
    own handler imports them unguarded (#12647). Same class of harm, different last mile.
    Guarding the quota read alone closed ONE of the two modules this arithmetic depends on.

    ⛔ The VALUE is judged by ``_phase_timeout``, not merely converted: a name that exists and
    converts but is not a usable duration (``nan``/``inf``/negative) falls back too. This is the
    helper the cycle-5 review measured the hole ON (``PROBE_TIMEOUT`` is read only here) — its twin
    ``_quota_state_timeout`` already carried a non-numeric pin for the ``None``/``'3.0s'`` shapes,
    which is why the delta closed that class on one side and left ``float()``'s non-finite arm open
    on this one.
    """
    try:
        value = getattr(monitoring, attribute)
    except Exception:  # a planning read must never turn the health answer into an error
        return fallback
    return _phase_timeout(value, fallback)


def _quota_state_timeout() -> float:
    """``quota.QUOTA_STATE_TIMEOUT``, or its documented default when the module cannot supply it.

    ⛔ NEVER RAISES, and that is the whole point (#12482 fresh review, P3). Both callers are
    PLANNING sites in ``tortoise_health``'s tail, reached outside any ``try``: a bare ``from
    tortoise.quota import QUOTA_STATE_TIMEOUT`` at a stale or partially-written module raised
    ``ImportError``, and the last mile then depended on HOW stale the module was — measured: a
    module that still carries ``QuotaCheckError``/``QuotaExceededError`` is caught by ``_safe`` and
    answers ``{'error': ...}`` with no ``status`` key, while one missing those classes too leaves the
    tool ENTIRELY, because ``_safe``'s OWN handler imports them from ``tortoise.quota`` unguarded
    (#12647). Either way the clamp's own safety arithmetic took down the
    instrument that reports whether the product is up, on a box where ``/health`` on main answered
    normally. The ``#11892`` block below imports ``tortoise.quota`` INSIDE its own ``try`` for
    exactly this reason; this helper is that rule applied to the two planning sites that run BEFORE
    it.

    ⛔ The coercion is inside the guard too: a partially written module can supply the NAME and not
    a number (``QUOTA_STATE_TIMEOUT = None``), and ``float()`` outside the ``try`` raised
    ``TypeError`` out of the same planning site (measured, fresh review P2) — the identical last
    mile as the absent-name arm above, through the helper built to prevent it.

    Over-reserving only shortens the allowance and can never widen the tail, so the fallback is the
    constant's own documented value rather than ``0.0``: a phase whose bound cannot be read is
    still planned for, conservatively.

    ⛔ THE CONVERSION IS INSIDE THE GUARD TOO (cycle-4 review, P3). An importable module carrying a
    non-numeric constant raised ``TypeError``/``ValueError`` from ``float()`` OUTSIDE the ``try``,
    while the first paragraph claimed the helper never raises. Measured on the previous head: a
    ``None`` constant raised ``TypeError`` and ``'3.0s'`` raised ``ValueError``. The observable is
    the stale-quota one recorded in the first paragraph above, in whichever of its two shapes
    applies — the ``{'error': ...}`` payload when the module still carries the exception classes
    ``_safe`` needs, the escaped ``ImportError`` when it does not (#12647) — and NOT unconditionally
    the escape.

    ⛔ CONSERVATIVE ONLY AT THE RESERVE (cycle-4 review, P3): there the fallback merely over-reserves,
    which shortens the allowance. At the BUDGET site (``_health_quota_budget``) the same value is
    handed to the quota phase as its SPEND, so it is exact rather than conservative — benign only
    because the two are pinned equal by ``test_the_quota_timeout_fallback_is_the_documented_constant``.

    ⛔ The same DOMAIN rule applies at this site too (cycle-5 review, P2), though the review
    measured the hole on ``_monitoring_timeout`` rather than here: at the BUDGET site a ``nan``
    constant came back out of ``min(nan, remaining - margin)`` as ``nan`` — every comparison with
    it is False — so the quota phase was handed a budget that is not a duration. Sharing
    ``_phase_timeout`` is what keeps the two readers from drifting apart.
    """
    try:
        from tortoise.quota import QUOTA_STATE_TIMEOUT
    except Exception:  # a planning read must never turn the health answer into an error
        return _QUOTA_STATE_TIMEOUT_FALLBACK_S
    return _phase_timeout(QUOTA_STATE_TIMEOUT, _QUOTA_STATE_TIMEOUT_FALLBACK_S)


def _health_tail_reserve() -> float:
    """Everything ``tortoise_health`` spends AFTER its cold-start allowance (#10749).

    ``monitoring.probe_db`` charges an explicit ``setup_timeout`` ONE deadline of
    ``setup_timeout + PROBE_TIMEOUT``; ``metrics`` then spends up to ``GRAPH_SIZE_TIMEOUT`` on its
    own worker; and the ``quota`` block spends up to ``quota.QUOTA_STATE_TIMEOUT`` on its own daemon
    worker (#11892 option (3)).

    ⛔ This is the PLANNING budget — what the allowance must leave room for — not the enforcement
    mechanism. The two later phases are handed what is left in DIFFERENT ways, and the difference
    is deliberate (#12482 fresh review, P3): the COUNT (`metrics`' `graph_size_timeout=`) is planned
    at handler START off the probe's CEILING (`allowance + PROBE_TIMEOUT`), because a reserve can
    only plan — so on a call whose probe ran long the count receives less than the deadline
    actually had left. Only the QUOTA block (`_health_quota_budget`) measures its budget at its
    own start, which is what makes the total `remaining - margin` however slowly the earlier
    phases ran. If the deadline is shorter than this figure the allowance floors at 0.0 and the
    later phases would otherwise still spend their full constants.
    """
    return (_monitoring_timeout("PROBE_TIMEOUT", _PROBE_TIMEOUT_FALLBACK_S)
            + _monitoring_timeout("GRAPH_SIZE_TIMEOUT", _GRAPH_SIZE_TIMEOUT_FALLBACK_S)
            + _quota_state_timeout() + _HEALTH_TAIL_MARGIN_S)


def _health_setup_allowance(remaining: float) -> float:
    """The cold-start allowance ``tortoise_health`` may spend inside ``remaining`` (#10749).

    Unclamped, this tool's bounded tail is ``probe_setup_timeout() + PROBE_TIMEOUT +
    GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT`` — **26.0 s** at the shipped defaults — inside a
    **10.0 s** transport bound that ``_await_under_mcp_wait_bound`` applies to EVERY tool, with
    no allowlist and no exemption. A reachable store is therefore refused with the transport's
    own vocabulary (*"the server's wait budget for this request was exceeded"*), which reads as
    "the queue is busy" and says nothing about the tool's budget.

    Measured 2026-11-13 on the deployed process (#10749): the tool answered **2 of 27** attempts,
    and the one timed success spent **6.96 s** of its **10.77 s** round trip in the DB probe —
    i.e. ~3.8 s of the bound is gone before the probe's first byte, so the refusal becomes
    certain once ``db.latency_ms`` exceeds ~6.2 s.

    The clamp only ever REDUCES, so #3143's cold-start allowance is preserved wherever it fits —
    but the docstring has to say where it actually fits, rather than leave a conditional that reads
    as "usually unaffected": surviving requires ``remaining - reserve >= 20.0``, i.e.
    ``remaining >= 26.5 s``, while every seam-served dispatch has
    ``remaining <= _TRANSPORT_WAIT_BOUND_S`` (10.0 s). At a FULL bound the allowance is **3.5 s** —
    an 82 % cut on every seam-served call — so #3143's deep probe is now reachable only by a store
    that finishes its projection cold-start inside ~3.5 s. A slower one reports an UNOBSERVED
    result, ``metrics`` maps that to ``ok=None`` / ``status="unknown"`` (#3683), and the report
    carries ``setup_timeout_clamped_s`` — so the caller can tell "the allowance was clamped" from
    "the store is broken". A direct in-process call (a unit test, ``_original_call_tool`` reached
    unwrapped — ``remaining is None``) keeps the unclamped allowance.

    ⛔ BELOW THE CEILING THE KNOB IS THE SPEND — ON A DISPATCH WHOSE DEADLINE STILL LEAVES
    ``knob + reserve`` (fresh review, final round P3: the earlier wording scoped this to the
    CONFIGURATION and was false for a legal low knob). Configured under ``bound − reserve`` (the
    documented minimum is 1.5 s, well under 3.5 s) such a call receives the knob verbatim, no clamp
    marker fires, and raising the knob widens the window by that much. But the SAME configuration
    on a dispatch that has already burned ~3 s of its bound spends only ~0.5 s for knob 1.5, 2.0,
    3.0 or 3.4 alike, and ``setup_timeout_clamped`` IS set — so there, raising the knob widens
    nothing. The knob sets the CEILING; the deadline decides what is left under it.

    ⛔ THIS DOES NOT RESTORE THE DEEP REPORT — tracked in **#12481**, whose candidate shapes include
    serving the deep probe from a background refresher (the shape ``/health`` already uses), which may
    need no MCP-surface change at all; read that issue rather than assuming this is owner-gated code.
    Reading this docstring as "the deep probe still works" would be the same class of false claim as
    the counter docstring that said it answered a degradation rate: state the number, and route the
    remedy.

    ⛔ THE RESIDUAL IS AN ARITHMETIC BOUND, NOT A WINDOW THE TOOL REACHES (#12482 cycle 5,
    round 2). ``max(0.0, …)`` floors the allowance, and on the first version of this change the
    other three bounded phases still spent their own timeouts below the reserve, so a dispatch with
    ``remaining < reserve`` (~6.5 s) overran the deadline and was served the SAME ``-32009`` this
    change exists to remove. Both later phases are bounded too, in DIFFERENT ways — stated in full
    above, in ``_health_tail_reserve``'s docstring — because an earlier wording here said "each
    bounded by what is LEFT of the deadline", which is FALSE of the count:
    ``metrics(graph_size_timeout=…)`` is planned at handler start off the probe's CEILING (so it is
    the full constant on a fresh bound, and only shrinks when the reserve ate the deadline), while
    ``_health_quota_budget`` measures at its OWN start and is capped at its own constant as well.
    Together they bound the whole tail at ``remaining − margin`` however slowly the earlier phases
    ran. ⛔ The arithmetic still RESERVES ``PROBE_TIMEOUT`` for the probe
    even at a 0.0 allowance, and that reservation only makes the tail TIGHTER — it can never widen
    it, so the bound above is not eroded by it. ⛔ **The figures below are a PLANNING bound, not a
    measured spend** (fresh review of the final head, P3 — an earlier cut called them "spent"), and
    they hold only AT OR ABOVE the reserve (verified: at 3.00 s of remaining the allowance is a hard
    0.0, so the planned sum's four TERMS — that allowance plus ``PROBE_TIMEOUT +
    GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT`` — reach 6.00 s, which is not ``<= 2.50``; ⛔ an
    earlier wording said "the four constants sum to 6.00 s" and mislabelled them, because the
    RESERVE's four terms are 6.50 s and only these four, the 0.0 allowance included, are 6.00 —
    fresh review of the final head, P3): the property the tests pin is
    ``allowance + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT <= remaining − margin`` at
    ``remaining`` 10.00 and 6.50, i.e. 9.50 and 6.00. (An earlier cut of this paragraph read the
    reservation BACKWARDS and claimed the tail could come out up to 1.5 s short OF THE MARGIN; the
    direction is the other way — over-reserving the probe shrinks the phases after it.)
    ⛔ **And BELOW the reserve the allowance is a hard step, not a gradient** (above it, each second
    of remaining buys a second of allowance until the knob caps it): it is ``max(0.0, min(knob, remaining −
    6.5))``, so at ``remaining <= 6.5`` it is exactly **0.0**. In that band the probe is submitted and
    abandoned before its reachability query, so ``metrics`` skips the ``graph_size`` count (that
    branch is reached only when the probe was OBSERVED) and the 1.5 s planned for the count is spent
    on nothing; what the tool then spends is the ``quota`` phase's ``min(3.0, remaining − margin)`` —
    exactly ``remaining − margin`` at or below 3.5 s, at most 3.0 s above that. The over-reserve is
    conservative (it can only shorten the tail); 6.5 s is simply where the observable flips, so a
    store answering in milliseconds still reads ``status="unknown"`` on a dispatch whose pre-handler
    cost exceeded ~3.5 s — the shape #10749 measured, whose remedy is the deep report in #12481
    (candidate shapes, one of which needs no surface change), not a bigger knob. With a warm
    projection the tool RESPONDS WITHOUT A REFUSAL at ``remaining`` 2.5 /
    1.5 / 0.6 s (``status="unknown"`` wherever the allowance is 0.0). Read the figure as an upper
    bound the arithmetic permits, never as a refusal an operator should expect.
    ⛔ TWO TESTS, TWO DIFFERENT FACTS (fresh review of the final head, P2 — an earlier wording said
    both pin "the realised bound … not the constants", and the FIRST one does not):
    ``test_the_planned_phases_fit_the_bound_when_the_reserve_fits`` pins the **planning** bound — it
    sums ``allowance + PROBE_TIMEOUT + GRAPH_SIZE_TIMEOUT + QUOTA_STATE_TIMEOUT`` from the module
    constants and never enters the handler, which is exactly the arithmetic the paragraph above
    states, and it is that paragraph's pin — while
    ``test_the_quota_budget_shrinks_by_what_the_earlier_phases_actually_spent`` pins the
    **realised** budgets the handler actually hands each phase.
    """
    return max(0.0, min(monitoring.probe_setup_timeout(),
                       remaining - _health_tail_reserve()))


def _health_quota_budget() -> float | None:
    """The ``quota`` phase's budget: whatever is LEFT of the transport deadline (#10749).

    ``None`` means the seam never ran, so nothing is enforcing a bound and the phase keeps its own
    ``quota.QUOTA_STATE_TIMEOUT``.

    This is the phase that makes the whole tail bounded, and it is measured HERE rather than
    planned up front on purpose: it runs LAST, so its budget can be the deadline's remaining life
    without starving the phases before it, and no earlier phase's overrun can hide inside it.
    Measured before it existed: a dispatch with 2.0 s left spent 3.00 s in this phase alone and was
    refused inside the window where the runbook claimed a clamped probe never breaches the bound.

    ⛔ CAPPED at the phase's own constant, not at the deadline (#12482 cycle 5, round 2): a fast
    probe and count leave almost the whole bound here (~9 s of the 10.0 s — the exact figure moves
    with how fast those two return, so read it as "the deadline allows about nine"), and handing
    this phase all of it made a hung `resolve_org_limits`/count hold the SINGLE quota worker slot
    for that long on a health read whose documented per-phase bound is
    ``quota.QUOTA_STATE_TIMEOUT``. ``min(QUOTA_STATE_TIMEOUT, …)``
    keeps both properties: the total still fits (this is the last phase, so a smaller budget can
    only shorten it) and the documented 3.0 s stays true.
    """
    remaining = _mcp_remaining_wait_bound()
    if remaining is None:
        return None
    return min(_quota_state_timeout(), max(0.0, remaining - _HEALTH_TAIL_MARGIN_S))


def _wait_bound_refused() -> bool:
    """True when the transport already refused this request (#3834 F-2).

    ``hosted_api.WaitBoundMiddleware`` sets this on the shared
    ``scope["state"]`` when IT emits the breach event and answers the caller —
    the pre-SSE-stall path, where pre-SSE cost >= bound and this seam's own
    deadline has already collapsed to 0. The seam must then NOT emit a second
    ``transport_wait_bound_exceeded`` and must NOT record the redundant refusal
    as an ``mcp_tool_call`` ``timeout``. It still returns the refusal — and, since
    #9762, schedules NOTHING, so this path has no abandoned dispatch to drain.
    """
    state = _wait_bound_state()
    return bool(state.get(_WAIT_BOUND_REFUSED_KEY)) if state is not None else False


def _claim_wait_bound_count() -> bool:
    """Claim the breach count for this request; True when THIS detector owns it.

    #10602: the counter drives a capacity decision, so one refused request must
    move it by exactly one across the WHOLE ``/mcp`` surface — not once per
    detector that noticed. ``hosted_api.WaitBoundMiddleware`` and this seam can
    both observe the same refusal, and their order is not fixed (see
    ``_WAIT_BOUND_COUNTED_KEY``), so the claim is a checked write on the shared
    ``scope["state"]``: the first detector to reach it counts, every later one
    is a no-op.

    Off-HTTP there is no shared dict, so every call owns its own count — that is
    not a double count, it is two unrelated callers.
    """
    state = _wait_bound_state()
    if state is None:
        return True
    if state.get(_WAIT_BOUND_COUNTED_KEY):
        return False
    state[_WAIT_BOUND_COUNTED_KEY] = True
    return True


def _count_mcp_wait_bound_breach_once() -> None:
    """Count one MCP-surface wait-bound breach, claimed once per request.

    The module's SINGLE ``record_wait_bound_breach`` call site — the transport
    seam and the interactive lane both count through here so one refused MCP
    request is one count whichever detector fires first (#10602 / #16804).
    Telemetry must never turn a refusal into an error.
    """
    if not _claim_wait_bound_count():
        return
    try:
        monitoring.record_wait_bound_breach(
            monitoring.WAIT_BOUND_SURFACE_MCP)
    except Exception:  # measurement must never break a refusal
        _log.debug("mcp wait-bound count failed", exc_info=True)


#: The four retry rules shipped WITH a breached write's refusal. Exactly ONE is
#: returned for any breached write, so a caller is never left to infer a retry
#: protocol from prose. Which one, and why:
#:
#:   * NOT_SENT — no dispatch was started, so nothing was sent at all.
#:   * PREVIEW  — the call declared itself a preview (``dry_run=True`` — explicit
#:                or the handler's documented default — or a
#:                ``_confirmation_tool_names()`` door called with no
#:                ``confirmation``; the ADVERTISED one is
#:                ``tortoise_delete_knowledge``, and naming only its retired
#:                spelling here is what let the guard miss the live door) and
#:                wrote nothing, so a repeat is safe REGARDLESS of idempotency.
#:   * SAFE     — the registry declared the operation idempotent AND this call's
#:                arguments did not switch that off.
#:
#: NOT_SENT and PREVIEW are the TWO arms that say "retry" for a tool the
#: registry has not declared idempotent, and both are sound for the same reason:
#: nothing was written in the first place.
#:   * UNSAFE   — everything else: do not re-send.
#:
#: ⚠️ There is deliberately NO generic read-back recipe here, and that is a
#: correctness decision rather than an omission. A single recipe CANNOT be sound
#: across the write surface, and three ways it is unsound are all measured:
#:
#:   * ``tortoise_search`` (``entity_type="point"``) indexes ``content`` +
#:     ``search_keys`` only, while ``sdk.create_operator`` writes a ``:Point``
#:     with ``{id, is_operator, op_type, direction, direction_basis, status}``,
#:     plus ``label`` only ``if label:``, and NO ``content`` (``sdk.py:22403``) —
#:     so for EVERY created operator the recipe
#:     returns nothing, "nothing" reads as "it did not commit", and the retry
#:     duplicates the edge and double-counts its EP factor. That is the exact
#:     tool #10849 measured, so a recipe here would have instructed the
#:     duplicate it exists to prevent.
#:   * the inversion is not even uniform across the destructive tier, so no one
#:     sentence can describe it: for a hard delete (``DETACH DELETE``) and the
#:     terminal-marking doors (``supersede`` / ``invalidate`` / ``retract``,
#:     whose old node leaves the default ``include_terminal=False`` result set) a
#:     search HIT means the write did NOT commit — inverted.
#:   * and for ``update_point`` presence carries NO information at all: the node
#:     exists BEFORE the write, so a HIT is what a not-committed update produces
#:     exactly as much as a committed one (hit ⇒ committed is unsound); worse, a
#:     generic revision of an already-terminal point is ACCEPTED
#:     (``refuse_terminal=_temporal_restamp``) and the node stays terminal, so a
#:     COMMITTED update can also be a MISS. The default result set excludes it
#:     either way.
#:
#: So the machine-actionable answer is the one the registry can actually support:
#: ``retry_safe``. An idempotent operation converges on a repeat and needs no
#: read-back; a non-idempotent one must not be repeated at all, because no
#: read-back can be offered for it here.
#:
#: ⛔ ``idempotent=True`` is a SEQUENTIAL claim, and the rule must not silently
#: promote it to "re-send now". For the two members driven by a content fold —
#: ``create_point`` (`_resolve_dedup_hit(...)` then a separate `ulid()` + CREATE)
#: and ``checkpoint`` (`_content_exists` then `create_point`) — the write is now
#: ATOMIC (#9879): `dedup_service.claim_write_locks` serialises every identity
#: in-process and on the Postgres record lane a session advisory lock + record
#: dedup resolve spans the resolve and the PointAdded record commit (plus the
#: cache fold), so an overlapping retry folds onto the committed Point instead
#: of minting a second. The rule prose stays
#: conservative because it is the shipped wire contract for the whole write set
#: (and an in-flight attempt's outcome is still not reported to the caller; see
#: #13173). The other two members do not share that mechanism and are not
#: covered by this caveat: ``create_source`` converges in ONE
#: conditional statement, `_upsert_source`'s `MERGE (s:Source {id: $id})`
#: (`projection/entities.py:6534`; that function's own note there is "pin d").
#: ⛔ ``onboarding_demo_create`` is NOT one of them, though its seed is
#: sentinel-gated: the handler then writes its RECEIPT unconditionally
#: (`_update_onboarding_state(org_id, demo_created=True)`), `demo_created` is an
#: OPERATIONAL key, and the CAS leg has no value-unchanged short-circuit — so
#: every repeat re-stores the state and advances `state_version`. That is a real
#: write, and it is why that tool is not declared idempotent. Historically two
#: in-process concurrent `create_point(..., dedup=True)` calls minted two nodes
#: with the identical `content_hash` in 14 of 20 rounds (the then-absent fourth
#: precondition of #5064); #9879 has since made the point write atomic on both
#: the embedded and record lanes (see above), but the rule keeps its conservative
#: overlap caveat because an in-flight attempt's outcome is still not reported
#: to the caller (#13173) and `checkpoint`'s own content pre-read is not a
#: uniqueness guard. The promise is therefore bounded rather than asserted.
#:
#: A per-tool verify recipe is left to
#: #10849's remaining half (making ``create_operator`` adopt on endpoint-set +
#: label + direction the way ``ingest`` already does), which makes the question
#: moot for the family that needs it most.
_WAIT_BOUND_RETRY_RULE_SAFE = (
    "this operation converges when repeated, so a retry is safe once the first "
    "attempt can no longer be running. Do NOT re-send while it may still be in "
    "flight: an overlapping attempt is not a repeat."
)
#: No dispatch was ever STARTED (the transport refused before this seam scheduled
#: one, or the argument check bailed out having already been answered), so there
#: is nothing to reconcile and re-sending is safe.
_WAIT_BOUND_RETRY_RULE_NOT_SENT = (
    "this request was refused before any work started, so nothing was written "
    "and re-sending it is safe once the advertised delay has elapsed"
)

#: A call that is a PREVIEW wrote nothing, so none of the other rules describes
#: it: "may have committed" is false for it, and "do NOT repeat it" forbids the
#: one safe action — which is the action that matters most for a preview of a
#: destructive operation. Two shapes are previews: ``dry_run=True`` on a tool
#: that declares the parameter, and a ``_confirmation_tool_names()`` door (the
#: ADVERTISED one is ``tortoise_delete_knowledge``; the derivation is
#: signature-based precisely so a rename cannot move this arm off the door) with
#: no ``confirmation`` (its two-call design — the first call only mints the token).
_WAIT_BOUND_RETRY_RULE_PREVIEW = (
    "this call was a PREVIEW and wrote nothing, so repeating it is safe — no "
    "reconciliation is needed"
)

#: ⛔ Deliberately does NOT say what a repeat would do (a duplicate is true for a
#: creator; a re-issued hard delete returns ``False`` and is the door's own
#: "no-op") and deliberately does NOT send the caller to a read-back (there is
#: none on this surface for the family that needs it most). It states the rule
#: for a write that ACTUALLY WROTE — a preview of one takes the PREVIEW arm
#: instead, because it wrote nothing: do not re-send.
#:
#: ⛔ It is worded about THIS CALL, never about the operation, because the arm's
#: population is MIXED. Most of it is write-set tools that declare no idempotency
#: at all (``create_operator``, ``ingest``, …), for which "this operation is NOT
#: idempotent" would be true. But the arm also takes declared-idempotent tools
#: whose ARGUMENTS switched convergence off — ``create_point(dedup=False)``, or one
#: carrying ``props``/``authoredBy``/``credibility`` — and there the registry DOES
#: say the operation converges, served as ``idempotentHint: true``. A single rule
#: true of every arm is therefore the one the file already uses elsewhere: "the
#: declaration says the OPERATION converges; the ARGUMENTS decide whether this
#: CALL does". So: no claim either way about the operation.
_WAIT_BOUND_RETRY_RULE_UNSAFE = (
    "this call is NOT safe to repeat — do NOT re-send it. The write may already "
    "have committed, and nothing on this response tells you whether it did. "
    "Reconcile by other means rather than re-sending."
)


#: The ARGUMENT, of the ones this seam reads, that most plainly turns a
#: converging write into a diverging one: with ``dedup=False`` the SAME
#: `tortoise_create_point` call mints a second Point
#: instead of folding onto the existing one — its own docs say so ("pass a fresh
#: key with ``dedup=False`` to mint a second point", #6110), and ``sdk.py`` gates
#: the whole dedup branch on ``if dedup:``. A name-only verdict is therefore
#: WRONG for the call in front of it: it would ship ``retry_safe: true`` — and a
#: ``retry_rule`` reading "repeating it converges" — for the exact duplicate this
#: whole contract exists to prevent.
_CONVERGENCE_OFF_ARGUMENT = "dedup"


def _arguments_disable_convergence(name: str, arguments) -> bool:
    """Whether THIS call's arguments switch its convergence off (fail-closed).

    ⛔ The arguments read here are the RAW PRE-VALIDATION dict, and FastMCP
    COERCES them before the handler sees them (`dedup` is declared
    ``{"type": "boolean"}`` in the served schema, so ``"false"``, ``"False"``,
    ``"0"`` and ``"no"`` all arrive at the handler as ``False`` — measured, and
    the same coercion ``tests/test_10084_graph_disclosure.py`` pins for
    ``dry_run``). So a truthiness test on the raw value is WRONG in the dangerous
    direction: ``"false"`` is truthy, would read as "still converges", and would
    ship "a retry is safe" for a call that mints a second Point.

    Therefore the read is fail-closed on TYPE, not on truthiness:
      * key absent   → the tool's own default applies (``True``: converging);
      * a real bool  → use it (FastMCP only ever hands the handler a bool);
      * anything else → we cannot know what the handler will receive, so assume
        the divergence case.
    """
    if not isinstance(arguments, dict):
        return False
    # ⛔ THE INGEST BUNDLE HAS NO SAFE ARM — #14919 archived `tortoise_ingest` (now
    # `POST /v1/graphs/{graph_id}/ingest`) but the next caller inherits it: three
    # review rounds each closed one spelling; the enumeration is the defect:
    #   * `entities` of type document/event are APPEND-ONLY (`sdk.py` "Document
    #     records are append-only — never deduped"; `docs/INGEST_CONTRACT.md` row
    #     1 `append_only_items`), and the SDK lowercases the type on BOTH legs
    #     (`sdk.py:23717` admission, `sdk.py:27100` dispatch), so a case variant
    #     reaches the writer too;
    #   * `bundle` may arrive as a JSON STRING — the handler calls
    #     `_parse(bundle)` after this seam runs and the served schema puts no
    #     `type` on it — so `json.dumps(...)` bypassed the whole check;
    #   * and a bundle's points SPLAT `props` FLAT (`sdk.py:26647`: `[{kind,
    #     content, ref?, status?, **props}]`), so a caller puts `is_operator`
    #     BESIDE `kind` rather than inside `props` — measured, that mints a
    #     second node while every key-allow-list reads it as props-free.
    # `batch_id` does not save any of this: it is a STAMP (`_stamp_batch_id`),
    # never a dedup key. Since the bundle's key space is open-ended, no finite
    # predicate can prove convergence — so ingest reports UNSAFE, and its
    # registry `idempotent` flag is False for the same reason.
    if name != "tortoise_create_point":
        return False
    if _call_carries_props(arguments) or _call_folds_siblings_into_props(arguments):
        # ⛔ `props` DEFEATS the dedup fold, so no allow-list of prop keys can
        # prove convergence. Measured: `create_point(content=X, props={"is_operator":
        # True})` twice mints TWO nodes with DIFFERENT ids, because the fold's own
        # predicate EXCLUDES operator nodes (`sdk.py`: `WHERE (n.is_operator IS
        # NULL OR n.is_operator = false) AND (n.op_type IS NULL OR n.is_operator =
        # false)`), and `is_operator` is neither server-managed nor stripped — it
        # lands on the node via the plain props passthrough. Since `props` is
        # caller-controlled and open-ended, the only sound rule is: convergence
        # is PROVEN only for a props-free call.
        # Over-blocking here costs a legitimate retry; under-blocking duplicates.
        return True
    if _CONVERGENCE_OFF_ARGUMENT not in arguments:
        return False
    value = arguments[_CONVERGENCE_OFF_ARGUMENT]
    if isinstance(value, bool):
        return not value
    # A spelling the schema will coerce and we cannot evaluate: fail closed.
    _log.warning(
        "wait-bound refusal: non-boolean %s=%r on %s — treating the call as "
        "non-converging", _CONVERGENCE_OFF_ARGUMENT, value, name)
    return True


def _call_carries_props(scope) -> bool:
    """Whether this call/item carries a non-empty caller `props` payload.

    `props` is an open channel onto the node, so a key inside it can change what
    the writer DEDUPS on (measured: `is_operator` takes the node out of the dedup
    fold's own predicate; `op_type` alone does NOT, because the second conjunct
    is `n.is_operator = false`, which passes whatever `op_type` holds). A finite
    allow-list of "safe" prop keys would have to be re-derived every time a prop
    is added — so the sound question is only "is there any?".
    """
    if not isinstance(scope, dict):
        return False
    # Truthiness alone answers it: a non-empty dict (a nested `props={"props":
    # {...}}` spelling included — the outer dict is non-empty) is a payload, and
    # an empty one carries nothing. No recursion: it could only be reached with
    # `{}`, where it answers False anyway.
    return bool(scope.get("props"))


def _call_folds_siblings_into_props(arguments) -> bool:
    """Whether a named argument will be folded into props before the write.

    ⛔ Measured: `create_point(content=x, authoredBy="me", dedup=True)` twice
    returns the SAME id, but the second call lands on the dedup-hit UPDATE leg
    (`sdk.py` `if props or _word_applied: self.update_point(pid, **props)`) and
    emits `PointRevised`, bumping `updatedAt` — the one effect the props-free
    dedup path is explicitly protected from ("must not bump updatedAt or
    re-trigger EP dirty-marking"). So a repeat is NOT a no-op, and calling it
    `retry_safe: true` / "repeating it converges" is the same over-claim that
    got `tortoise_approve_merge` demoted in this PR.
    """
    if not isinstance(arguments, dict):
        return False
    # ⛔ Mirror the handler's OWN fold conditions EXACTLY — `merged = dict(props or
    # {}); if authoredBy: merged["authoredBy"] = authoredBy; if credibility is not
    # None: merged["credibility"] = credibility`. A generic "is it truthy" test is
    # WRONG here and fails OPEN: `credibility` is a documented numeric ladder
    # ("T0-T4 or numeric 0-4") and `0 == False` in Python, so `credibility=0` read
    # as ABSENT while the handler folds it — and the call was then advertised
    # `retry_safe: true` even though it carries a props payload.
    #
    # ⛔ Do not claim that repeat WRITES: measured with the handler's own argument
    # shape, the second `create_point(kind, C, credibility=0, dedup=True)` produced
    # a byte-identical node (no prop diff, `updatedAt` unchanged) and touched
    # neither `set_point_baseline` nor `update_point` — the dedup-hit word leg is
    # gated on `_existing_label and _existing.get("baseline_set")`, which a first
    # write has already satisfied. The rule still blocks it, for the reason the
    # `props` rule exists: the channel is caller-controlled, so convergence is not
    # PROVABLE — not because this particular value diverges.
    # ⛔ These are two DIFFERENT predicates and neither may absorb the other:
    # `authoredBy` folds on TRUTHINESS (handler: `if authoredBy:`), `credibility`
    # folds on PRESENCE (handler: `if credibility is not None:`) — `credibility=0`
    # is the real T0 tier, and `0 == False` in Python.
    #
    # ⛔ `bool(...)` is load-bearing, not decoration: `arguments.get("authoredBy")`
    # yields the RAW value (`"me"`), and SIM103's own "Fix safety" note says the
    # unwrapped form changes behaviour whenever the condition is not already a
    # Boolean — it would leak a string out of this `-> bool` function and out of
    # `_write_retry_safety`, whose `retry_safe` cell is compared with `is True/False`.
    return bool(arguments.get("authoredBy")) or (arguments.get("credibility") is not None)


def _declared_dry_run_default(name: str):
    """The served handler's declared `dry_run` default, or None.

    Read from the same signature `_dry_run_tool_names` uses, so a tool whose
    DEFAULT is the preview cannot be missed by a check that only looks for an
    explicit `dry_run=True`.
    """
    fn = globals().get(name)
    try:
        param = inspect.signature(fn).parameters.get("dry_run")
    except (TypeError, ValueError):  # pragma: no cover - non-callable
        return None
    return None if param is None else param.default


#: The STRING spellings pydantic's bool coercion maps to ``True``. Taken from the
#: coercion itself (`str_to_bool`: `s.lower()` looked up in a fixed table — note
#: there is NO `.strip()`, so a padded string is REJECTED rather than coerced).
#: ONLY the TRUE half is used below — see ``_coerces_to_true`` for why.
_COERCES_TO_TRUE = frozenset({"true", "1", "yes", "on", "t", "y"})

#: #10602: the cap the RETIRED `tortoise_query_points_by_tag` alias applies as its OWN
#: slice — the accessor it reads is unbounded, so the limit cannot be the container's.
#: A population-sized cap, NOT a validated ceiling: no SDK limit guard runs on this path at
#: all (`paginated_query` checks only `limit >= 1`, tortoise/sdk.py, and the `tag=` arm
#: slices a list — `rows[:eff_limit]` — consulting no validator), so "within the SDK's max"
#: would be false. 10_000 is chosen to exceed any realistic tag population: the alias's
#: contract is the RAW tag result set and its signature offers no `offset`/`page` with
#: which to walk a truncation. The alias is removed next release; so is this constant.
_TAG_ALIAS_LIMIT = 10_000


def _coerces_to_true(value) -> bool:
    """Whether FastMCP will coerce this raw argument to ``True`` — and only that.

    ⛔ The refusal runs on the PRE-VALIDATION dict, but the handler it stands in
    for runs AFTER pydantic coerces it. So `{"dry_run": "true"}` — a spelling an
    LLM client emits naturally, and one the served schema accepts — is a real
    preview (the handler sees ``True`` and every write sits behind ``if not
    dry_run``), while ``value is True`` is False for it. Measured: that shipped
    ``committed: "unknown"`` + "this call is NOT safe to repeat" for six of the
    seven ``dry_run`` tools, i.e. told a caller an unexecuted preview may have
    committed and forbade re-sending it.

    ⛔ ONLY the true-direction is admitted, and that asymmetry is load-bearing.
    Reading ``"false"``/``"0"`` as ``False`` would let a caller's spelling move
    the verdict toward "nothing was written"; leaving them unread can only fall
    through to the conservative write arm.

    The table is the coercion's OWN, checked against the pinned pydantic rather
    than guessed. Two corrections a first attempt got wrong, both measured:
    ``1.0`` IS coerced to ``True`` (a float is admitted, not only an int), and a
    PADDED string (``" true "``) is REJECTED by the coercion rather than
    accepted — so a ``.strip()`` here would claim a preview for a call that never
    reaches the handler. A rejected spelling cannot fail open anyway: validation
    refuses the call, so nothing is written.
    """
    # `bool` is a subclass of `int`, so these arms must come FIRST or `True` would
    # be re-read as the number 1 (harmless) and `False` as 0 (also harmless) — but
    # being explicit keeps the reading obvious.
    if isinstance(value, bool):
        return value is True
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.lower() in _COERCES_TO_TRUE
    return False


#: Names whose handler declares `confirmation`, computed once. See
#: `_confirmation_tool_names` for why this is DERIVED and not a literal.
_CONFIRMATION_TOOLS: frozenset[str] | None = None


def _confirmation_tool_names() -> frozenset[str]:
    """Names whose handler declares `confirmation` — the preview-then-confirm doors.

    ⛔ READ FROM THE SIGNATURE, NEVER FROM A NAME LITERAL (#11609 P7 review, P1).
    This population was previously spelled as one literal, `tortoise_delete`, and
    the P7 batch RETIRED that name forward into `tortoise_delete_knowledge`. The
    guard therefore fell through for the ADVERTISED door: a wait-bound breach on
    its preview call (`tortoise_delete_knowledge(id=…)`, no `confirmation`, which
    persists nothing) was answered `committed: "unknown"` + "this call is NOT
    safe to repeat — do NOT re-send it", which is false about the surface's most
    destructive write AND forbids the one call the delete cannot proceed without.

    A rename cannot move a signature, and one protocol covers every member:
    the call WITHOUT `confirmation` previews and writes nothing, the call WITH it
    performs the write. Membership is read across BOTH registries for the reason
    `_dry_run_tool_names` gives — a retired name is not advertised but still
    answers through the #3883 shim and still runs this very handler.
    """
    global _CONFIRMATION_TOOLS
    if _CONFIRMATION_TOOLS is None:
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        names = set()
        for entry in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY):
            fn = globals().get(entry.name)
            if fn is None:
                continue
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):  # pragma: no cover - non-callable
                continue
            if "confirmation" in params:
                names.add(entry.name)
        try:
            from tortoise.mcp_v2 import DEFERRED_TOOLS
            for deferred in DEFERRED_TOOLS.values():
                try:
                    params = inspect.signature(deferred.handler).parameters
                except (TypeError, ValueError):
                    continue
                if "confirmation" in params:
                    names.add(deferred.name)
        except Exception:
            pass
        _CONFIRMATION_TOOLS = frozenset(names)
    return _CONFIRMATION_TOOLS


def _arguments_say_preview(name: str, arguments) -> bool:
    """Whether this call declares itself a preview, so it writes nothing.

    A ``dry_run`` tool with ``dry_run=True`` returns a preview by construction —
    "Nothing was written: this call was a preview" is the recorded contract
    (#10084). Saying "the write may have committed" to such a caller is simply
    false, and worse, it FORBIDS the one safe action (re-sending the preview),
    which is the place a preview of a destructive operation matters most.

    Gated on the tool's own declared ``dry_run`` parameter, never on the raw
    argument dict. ⛔ The ``props={"dry_run": True}`` echo-forgery is real, but it
    lives on the PAYLOAD reader (``_payload_says_preview`` / ``_is_preview``,
    pinned by ``tests/test_10084_graph_disclosure.py``), NOT here: ``props`` stays
    nested inside ``arguments``, so this reader never sees it. Verified rather
    than assumed — deleting this gate leaves
    ``_wait_bound_refusal_result("tortoise_create_point", {"props": {"dry_run":
    True}})`` at ``committed: "unknown"``, i.e. this reader's answer does not
    depend on the props channel either way.
    """
    if not isinstance(arguments, dict):
        return False
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        inner_name = arguments.get("name")
        inner_args = arguments.get("arguments")
        if isinstance(inner_name, str) and inner_name.strip() in _mcp_v2.DEFERRED_TOOLS:
            return _arguments_say_preview(inner_name.strip(), inner_args)
    if name in _dry_run_tool_names():
        # ⛔ The DEFAULT can itself be the preview: the (`#11609` batch-1 ARCHIVED)
        # handler of `tortoise_backfill_v25` was `dry_run: bool = True`, so the
        # no-argument call (its most common invocation, a read-only schema
        # inspection) wrote nothing — while `arguments.get("dry_run") is True`
        # never fired for it. No LIVE `dry_run` tool defaults to True today; the arm
        # stays because a restore of that handler hits it again, and it is pinned by
        # `tests/test_wait_bound_write_ack.py::test_a_tool_whose_DECLARED_default_is_the_preview_is_recognised`
        # (a probe, for exactly that reason). Read the DECLARED default instead of
        # assuming "explicit True".
        if _coerces_to_true(arguments.get("dry_run")):
            return True
        if "dry_run" not in arguments and _declared_dry_run_default(name) is True:
            return True
    # A preview-then-confirm door's FIRST call is also a preview, and it is the
    # surface's most destructive family, so getting this wrong is the worst place
    # to get it wrong: with no `confirmation`, its own contract says "CHANGES
    # NOTHING: it reports … and returns a short-lived confirmation token bound to
    # this id" (`_preview_delete`; the token is signed, it persists nothing).
    # Reading only `dry_run` reported that call as a possible mutation and told the
    # caller NOT to re-send it — which is the one call the delete cannot proceed
    # without.
    #
    # ⛔ THE POPULATION IS DERIVED (`_confirmation_tool_names`, signature-read
    # across both registries), because this arm used to name `tortoise_delete` as a
    # LITERAL and the P7 batch retired that name into `tortoise_delete_knowledge`:
    # the live door then fell through to `False` and the falsehood came back for the
    # advertised spelling while the pin — itself written against the retired name —
    # stayed green. A rename cannot move a signature; a literal cannot survive one.
    if name in _confirmation_tool_names():
        return arguments.get("confirmation") is None
    return False


def _write_retry_safety(name: str, arguments=None) -> bool:
    """Whether REPEATING a breached write is safe — derived, fail-closed.

    The source of truth is the registry entry's own retry-safety declaration:
    ``ToolDefinition.idempotent`` (#4122), read through the derived
    ``entry.annotations.idempotent_hint`` (``annotations_for_risk`` returns the
    declared value when the entry sets one, else the tier's default — ``write``
    defaults to ``False``). It already exists and is already maintained per
    tool: ``tortoise_create_point`` declares ``idempotent=True`` (content-hash
    dedup), while ``tortoise_create_operator`` and ``tortoise_ingest`` do not —
    for an operator because it has no dedup at all, and for ingest because no
    finite predicate can prove its bundle converges (see
    ``_arguments_disable_convergence``). That is exactly the asymmetry #10849
    measured, and
    the reason a blind retry duplicates an edge and double-counts its EP weight.

    Deriving it from the entry rather than listing names here is the #4170 rule:
    a hand-maintained parallel list is what lets a new writer be silently
    missing from it. The default is FAIL-CLOSED — a name the registry cannot
    resolve is never advertised as safe to repeat.
    """
    # Use the same deferred declaration for direct calls and tier dispatch.
    # A dispatcher itself makes no unconditional promise about its targets.
    if name in ("tortoise_write_tool", "tortoise_admin_tool"):
        if not isinstance(arguments, dict) or not isinstance(arguments.get("name"), str):
            return False
        name = arguments["name"].strip()
        arguments = arguments.get("arguments")
        if name not in _mcp_v2.DEFERRED_TOOLS:
            return False
    spec = _mcp_v2.DEFERRED_TOOLS.get(name)
    if spec is not None:
        return spec.idempotent is True or _arguments_carry_idempotency_key(name, arguments)
    # #13173 Step 2: an explicit idempotency_key arms the write-surface replay
    # contract, so repeating a keyed call is safe even where the operation's
    # own idempotent_hint is false (e.g. operator writes have no dedup). Only
    # honoured where the handler's signature actually accepts the parameter.
    if _arguments_carry_idempotency_key(name, arguments):
        return True
    entry = get_tool_by_name().get(name)
    if entry is None:
        return False
    if not entry.annotations.idempotent_hint:
        return False
    # The declaration says the OPERATION converges; the ARGUMENTS decide whether
    # this CALL does. Both must hold.
    return not _arguments_disable_convergence(name, arguments)


def _wait_bound_write_fields(name: str, arguments, *, dispatched: bool) -> dict:
    """Shared #10849 outcome for a write-set tool on either MCP wait bound."""
    if not dispatched:
        return {"committed": "none", "retry_safe": True,
                "retry_rule": _WAIT_BOUND_RETRY_RULE_NOT_SENT}
    if _arguments_say_preview(name, arguments):
        return {"committed": "none", "retry_safe": True,
                "retry_rule": _WAIT_BOUND_RETRY_RULE_PREVIEW}
    retry_safe = _write_retry_safety(name, arguments)
    return {
        "committed": "unknown",
        "retry_safe": retry_safe,
        "retry_rule": (_WAIT_BOUND_RETRY_RULE_SAFE if retry_safe
                       else _WAIT_BOUND_RETRY_RULE_UNSAFE),
    }


def _wait_bound_refusal_result(name: str | None = None,
                               arguments=None, *, dispatched: bool = True,
                               stages: dict | None = None) -> ToolResult:
    """The ONE refusal result both wait-bound paths return.

    The message and the advertised delay come from the single module both
    surfaces read (``mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE`` /
    ``mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S``). Built in one place because two
    paths now deliver it (the seam's own breach, and the already-refused
    short-circuit #9762 added) and a second construction is how the two drift
    apart.

    ``name`` is the client-supplied tool name, and it decides whether this
    refusal may present itself as a plain FAILURE (#10849). For a call OUTSIDE
    the write set it may, and the shipped shape is returned unchanged. ⛔ That is
    membership in the WRITE SET, not a statement that the tool is pure — several
    non-write-set tools DO mutate: ``tortoise_compute_confidence`` /
    ``tortoise_get_confidence`` are ``maintenance``-tier and re-store a
    re-derived score on a repeat (why the tier refuses ``writes=True`` for them),
    and ``tortoise_onboarding_state`` was ``read``-tier but its registry leg
    ``_get_onboarding_state`` ran ``_cas_write_onboarding_state(org_id, state,
    0)`` when the state was missing — the same CAS that got the
    ``tortoise_manage_sources(action="list")`` read-only arm removed below. (That
    name left the surface in #4282 Phase 3.2 and is in neither registry, so it is
    history here, not a live example — the two ``maintenance``-tier names above
    carry the point.) So the
    non-write-set arm makes NO mutation claim either way; it only declines to add
    the write-ambiguity payload. For a
    WRITE it may not — the seam ABANDONS the dispatch rather than cancelling it
    (see ``_await_under_mcp_wait_bound``), so the write can still commit after
    the caller has been told the request failed. Measured on #10849: a
    ``tortoise_create_point`` answered ``-32009`` at 12.45 s and the Point
    existed on the next read.

    So a WRITE refusal carries a two-valued outcome and a retry RULE,
    additively — the ENVELOPE is unchanged (same ``code``, same ``message``,
    ``retry_after`` still where it was), because ``tests/_verdict.py``
    classifies the refusal by that envelope and a restructured one would read as
    a genuine product failure on a busy host:

    * ``data.committed`` — ``"unknown"`` for a write that may have been
      dispatched (the seam cannot know, and saying so is the whole fix), or
      ``"none"`` when nothing can have been committed. ``"none"`` has THREE
      producers, all knowable at this call site: ``dispatched=False`` (no
      dispatch was ever started), ``dry_run`` on a tool that declares it (the
      explicit true or the handler's own default), and a
      ``_confirmation_tool_names()`` door with no ``confirmation`` (the
      ADVERTISED one is ``tortoise_delete_knowledge``; its two-call design: the
      first call only mints the token). There is deliberately NO "this call only
      reads" producer: an
      argument that looks read-only cannot be trusted to be one — see
      ``_arguments_say_preview``'s neighbourhood and #10849's review, where
      ``tortoise_manage_sources(action="list")`` turned out to materialise
      onboarding state through a CAS write.
    * ``data.retry_safe`` — for a DISPATCHED write, the registry's own
      retry-safety verdict for this call, so the caller does not have to
      re-derive it from prose (a new writer defaults to UNSAFE). ⛔ On the
      NOT_SENT and PREVIEW arms it is forced ``true`` WITHOUT consulting the
      registry — nothing was written, so re-sending is safe whatever the
      operation is; ``tortoise_delete`` (``idempotentHint: false``) is the
      counter-example, and it returns ``true`` on both. ⛔ Derived from the NAME **and the ARGUMENTS**: a
      converging declaration can be switched off by the call itself
      (``tortoise_create_point(dedup=False)`` mints a second Point), and a
      name-only verdict would ship "repeating it converges" to exactly the
      duplicate this contract exists to prevent.
    * ``data.retry_rule`` — the prose of that verdict, because ``retry_safe``
      alone does not tell a caller what to do INSTEAD when it is false.

    ⛔ ``error.message`` STAYS the neutral ``_TRANSPORT_WAIT_BOUND_MESSAGE`` on
    EVERY arm; the write/read prose goes on ``content``, the human channel. That
    split is load-bearing, not tidiness: the fleet's verdict contract
    (``tests/_verdict.py::is_transport_wait_bound_refusal``) identifies a
    wait-bound refusal by ``code == ERR_TIMEOUT`` **AND an exact equality on
    ``error.message``**, and it is what converts a refusal on a busy host into
    INCONCLUSIVE instead of a false red charged to the product (#5049 / #8579).
    Putting the write message in ``error.message`` WOULD make that detector miss
    every refused WRITE — the reachable class, since #10849's own measured
    incident was a ``tortoise_create_point`` refused on the wire. (It is stated
    as a hazard, not as history: no revision of this branch ever shipped it that
    way — every commit from `e14945d59` on sets ``message`` to the neutral
    constant.) The message field is the refusal's IDENTITY; the write consequence
    is its PAYLOAD.

    ⚠️ ``dispatched=False`` is passed by EXACTLY the two arms that never schedule
    a dispatch (the ``transport_refused`` short-circuit, and the argument-check
    fall-through that has already been answered). On those nothing was sent and
    nothing can commit, so ALL THREE fields branch — ``committed: "none"``, a
    re-send-safe rule, AND their own message
    (``_TRANSPORT_WAIT_BOUND_NOT_SENT_MESSAGE``), because the dispatched-write
    prose says the write "may still complete", which is false here. Leaving them uniform with the real breach was a defect
    (#10849 review), not conservatism — for a non-idempotent write it told the
    caller to reconcile a write it never issued AND to withhold the safe
    re-send, i.e. it silently dropped it. Every other call site uses the
    default, because there the dispatch really was started and abandoned.
    """
    data: dict = {"retry_after": _mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S}
    if stages:
        # #10893: ADDITIVE, and only when a timeline was bound — the envelope
        # (`code` + the exact neutral `message`) is the refusal's IDENTITY for
        # `tests/_verdict.py::is_transport_wait_bound_refusal` and does not move.
        # ⛔ It rides BOTH arms deliberately, including the `committed: "none"`
        # write arm: "which stage was it in" is a fact about the WAIT, not a
        # claim about the write, so it cannot contradict `committed`.
        data["stage"] = stages.get("stage")
        if stages.get("stages_ms"):
            data["stages_ms"] = stages["stages_ms"]
    prose = _mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE
    if name and name in WRITE_TOOL_NAMES:
        prose = (_mcp_auth._TRANSPORT_WAIT_BOUND_WRITE_MESSAGE if dispatched
                 else _mcp_auth._TRANSPORT_WAIT_BOUND_NOT_SENT_MESSAGE)
        data.update(_wait_bound_write_fields(name, arguments, dispatched=dispatched))
    return ToolResult(
        content=prose,
        # The REST JSON-RPC error payload, carried on the channel this surface
        # has: same code, same message, same `data.retry_after`. ⛔ `message` is
        # the NEUTRAL one on both arms — see the docstring: it is the refusal's
        # identity for ``tests/_verdict.py``, not the place for the write prose.
        structured_content={"error": {
            "code": ERR_TIMEOUT,
            "message": _mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE,
            "data": data,
        }},
        meta={_WAIT_BOUND_META_KEY: True},
        is_error=True,
    )


async def _scoped_dispatch(name: str, arguments, graph_ref: str | None, *,
                           version):
    """Resolve the `graph` argument AND dispatch, inside ONE task (#9762).

    The resolution used to run in ``_wrapped_call_tool`` BEFORE the dispatch
    task existed, and that ordering was wrong in two independent ways:

    * the scope it applies is a set of ContextVars with no reset token
      (``mcp_auth.use_graph_target``), so a scope applied to the CALLER's
      context OUTLIVED the dispatch: the next call in that context that named no
      graph (the documented "untouched default path") inherited the previous
      call's graph, which is the silent-wrong-graph class #9340 closes;
    * it spends the SAME remaining transport deadline the dispatch does
      (#3834 F1), so a request the transport had already refused
      (``_wait_bound_refused()`` ⇒ ``remaining == 0``) raised a graph
      ``ToolError`` from the wrapper instead of returning the transport's own
      refusal — recorded ``exec_error``/``ToolError`` in the very
      ``mcp_tool_call`` series #3834 F-1/F-2 keep truthful, with a
      control-plane ``list_memory_graphs`` read issued for an answered request.

    Resolving INSIDE the task fixes both by construction: the scope moves with
    the task, so it cannot outlive it and the task's own result is scoped by
    construction.

    On the naive guard the review of #9762 considered (`if not refused:
    resolve`, left in the wrapper): it is wrong for the two reasons above — the
    caller-context leak, and scheduling a side-effecting dispatch whose result
    nothing will read. It would ALSO reopen the unscoped-result hazard in
    principle: ``mcp_auth.await_under_wait_bound`` returns ``task.result()`` when
    the task finished as the deadline expired, and a zero timeout does NOT make
    that impossible — ``wait_for(shield(task), 0)`` still lets an
    already-scheduled task run during its cancel wait (measured: a
    non-suspending body completes and its result is returned). That hazard
    belongs to the naive-guard VARIANT (resolve in the wrapper, plain dispatch).
    On THIS code it is unreachable because a refused request never creates a task
    at all — the entry short-circuit in ``_await_under_mcp_wait_bound`` — and
    what removing that short-circuit costs is different: a control-plane read
    issued for an answered request, and a side-effecting dispatch that keeps
    running after the caller was told the request was refused.

    The ``ExitStack`` is owned HERE, not by the caller: `use_record_tenant`
    carries a ContextVar token, and a token created in this task's context can
    only be reset in it (``ContextVar.reset`` from another context raises).
    Owning it here is also what closes the record scope when an ABANDONED
    (timed-out) dispatch finally finishes, rather than when the caller stopped
    waiting.
    """
    with contextlib.ExitStack() as stack:
        _prev_target = (
            _current_graph_id.get(),
            _mcp_auth._current_graph_namespace.get(),
        )
        _entry = get_tool_by_name().get(name)
        _writes_tool = (
            bool(getattr(_entry, "writes", False))
            or name in WRITE_TOOL_NAMES
        )
        _rw_tok = _RESOLVE_GRAPH_WRITES.set(_writes_tool)
        _del_tok = _RESOLVE_GRAPH_DELETE.set(
            _mcp_tool_action(name, arguments) == "delete")
        try:
            await _resolve_graph_argument(graph_ref, stack)
        finally:
            _RESOLVE_GRAPH_DELETE.reset(_del_tok)
            _RESOLVE_GRAPH_WRITES.reset(_rw_tok)
        # #17317: detect the switch from the ACTUAL effective target, not merely
        # from whether `graph` was passed — an omitted-argument resolution (a
        # read-only narrowed credential selecting its sole readable graph) can
        # switch the target too, and a restated bound graph does not.
        _graph_switched = (
            _current_graph_id.get(),
            _mcp_auth._current_graph_namespace.get(),
        ) != _prev_target
        return await _dispatch_with_ui_enrichment(
            name, arguments, version=version, _graph_switched=_graph_switched)


async def _await_under_mcp_wait_bound(name: str, arguments, *, version,
                                     graph_ref: str | None = None):
    """Await the real tool dispatch under the transport wait bound (#3834).

    On breach the caller gets a legible refusal that REUSES the shipped
    vocabulary: the message and the advertised delay come from the SINGLE module
    both surfaces read (``mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE`` /
    ``mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S``), and ``retry_after`` rides the
    result.

    ⚠️ Why the refusal is a ``CallToolResult(isError=True)`` and NOT a JSON-RPC
    ``error`` object: the MCP SDK's ``tools/call`` handler wraps every handler
    exception except ``UrlElicitationRequiredError`` into exactly that shape
    (``mcp/server/lowlevel/server.py::_make_error_result``), so a raised
    ``McpError`` loses its code and ``data`` on this surface. The result channel
    is the only one the SDK exposes once the SSE stream has started; carrying
    the same message plus ``error.data.retry_after`` inside the result keeps the
    retry signal shipped WITH the bound instead of dropping it.

    On the TIMEOUT path the dispatch is ABANDONED, never cancelled: cancelling
    an ``asyncio`` await runs every ``finally`` the handler owns, and would also
    release this seam's #2850 gauge hold (``_hold_mcp_dispatch_after_request``)
    while the dispatched work is still in flight — the exact
    busy-misread-as-idle the hold exists to prevent. (The SDK-closing
    ``finally`` that makes an early cancel destructive is a fact about the
    hosted handlers in ``hosted_api`` — #2988 / #3718 — not about this module.)
    On the CANCELLATION path the opposite holds — the cancellation is propagated
    INTO the dispatch, as the direct await this wrapper replaced did, so the
    tool's own cancellation cleanup runs.

    ``graph_ref`` is the `graph` argument the CALLER named, already popped off
    ``arguments`` (#9340). It is resolved INSIDE the dispatch task — see
    ``_scoped_dispatch`` (#9762): resolving it before the task is created makes
    an already-refused request raise a graph error under a spent deadline, and
    applies the scope to the caller's context.
    """
    t0 = _time.perf_counter()
    # #3834 F1: spend the TRANSPORT's REMAINING deadline, not a fresh one. The
    # caller-visible wait is pre-SSE cost + bound; a fresh bound here makes it a
    # SUM, and a slow org resolution can push the total past the client budget
    # with no legible refusal. ``_time.monotonic()`` matches the middleware's
    # clock (``time.monotonic``), NOT this function's ``perf_counter`` t0.
    arrival = _wait_bound_arrival()
    if arrival is None:
        remaining = float(_mcp_auth._TRANSPORT_WAIT_BOUND_S)  # stdio / no HTTP request
    else:
        remaining = max(
            0.0, _mcp_auth._TRANSPORT_WAIT_BOUND_S - (_time.monotonic() - arrival))
    # #4055: the mono-clock reference the cold-setup exemption attributes a
    # one-time embedder load to — the transport arrival when there is one, else
    # this seam's entry. Same clock as ``_wait_bound_arrival`` and
    # ``EmbeddingModel``'s own stamp.
    setup_ref = arrival if arrival is not None else _time.monotonic()
    # #3834 F-2: the transport already refused AND answered this request (a
    # pre-SSE stall, where pre-SSE cost >= bound and this seam's remaining
    # deadline was 0). Read here to decide whether to schedule ANYTHING: the
    # writer is ``hosted_api.WaitBoundMiddleware``, whose own ``task.done()`` /
    # ``response_started`` guards have already run, so a flag set at this point
    # means the caller holds a refusal and the dispatch's result is unreachable.
    # ⚠️ The flag CAN still flip LATER on a transport that does not start its
    # response before dispatching (fastmcp's ``json_response`` mode), which is
    # why the emit site re-reads it — neither read subsumes the other.
    transport_refused = _wait_bound_refused()
    if transport_refused:
        # #9762: do not even schedule the dispatch. Its result is unreachable
        # (the middleware dropped the SSE response and answered the caller), so
        # starting it would issue the control-plane read the `graph` resolution
        # performs — and, for a WRITE tool, mutate state on behalf of a caller
        # that was told the request had been refused. The refusal returned here
        # is the one the caller's transport already sent; nothing is emitted,
        # because the middleware's event is the truthful record.
        _log.debug(
            "MCP tools/call %s already refused at the transport; this seam's "
            "refusal is redundant and no dispatch is started",
            _mcp_auth._sanitize_for_log(name))
        return _wait_bound_refusal_result(name, arguments, dispatched=False)
    safe_name = _mcp_auth._sanitize_for_log(name)
    org_id_for_outcome = _current_org_id.get() or ""
    # Target is the ROUTE path, matching WaitBoundMiddleware's computation so
    # the same /mcp request joins its breach/outcome rows consistently; the
    # tool name rides its own prop.
    key_args = arguments
    if name in ("tortoise_write_tool", "tortoise_admin_tool") and isinstance(arguments, dict):
        key_args = arguments.get("arguments")
    idem_fp = _mcp_auth.wait_bound_idempotency_fingerprint(
        org_id_for_outcome, "/mcp", _wait_bound_idempotency_key(key_args))
    if arrival is not None:
        wait_state = _wait_bound_state()
        if isinstance(wait_state, dict):
            # Publish the identity BEFORE waiting so an outer middleware refusal
            # that fires while this seam is still waiting can emit a breach row
            # matching this dispatch's outcome row (org/tool/fingerprint).
            wait_state[_mcp_auth.WAIT_BOUND_IDENTITY_STATE_KEY] = {
                "org_id": org_id_for_outcome,
                "tool_name": safe_name,
                "idempotency_fingerprint": idem_fp,
            }
    # #4055 (P2): bind an opaque owner token for this dispatch, then create the
    # dispatch task INSIDE the binding so it copies the token. A one-time
    # embedder load this dispatch triggers stamps that token as the load's
    # owner; the shared wait admits the cold-setup exemption only for a load
    # THIS dispatch owns, never a concurrent request's.
    from tortoise.embeddings import request_load_owner
    owner = object()
    # #16154: capture the per-exchange parent and create an independent child
    # signal BEFORE task creation, only for a recognized hosted MCP search /
    # issue read. The child (or None for any other tool / stdio) is bound for
    # the task's copied context and reset immediately after task creation; the
    # pending ticket keeps the signal object itself.
    _parent_refusal = _current_transport_signal()
    _child_refusal = (
        _parent_refusal.child()
        if _parent_refusal is not None and name in _QUERY_REFUSAL_TOOLS
        else None)
    with request_load_owner(owner):
        # #9762: a graph-bearing dispatch is created from `_scoped_dispatch`,
        # so the resolution rides the task that owns the scope. A call that
        # named no graph dispatches directly — the fast path pays nothing.
        _discovery_no_plan = _is_graphs_discovery_call(name, arguments)
        _needs_scope_plan = (
            graph_ref is not None
            or (not _discovery_no_plan
                and bool(getattr(_mcp_auth.current_effective_policy(),
                                 "is_restricted", False)))
        )
        dispatch = (_dispatch_with_ui_enrichment(
            name, arguments, version=version) if not _needs_scope_plan else
            _scoped_dispatch(name, arguments, graph_ref, version=version))
        # #10749: bind the DEADLINE THIS seam is about to enforce, so a handler that
        # owns its own bounded phases (tortoise_health) can clamp them under it
        # instead of re-deriving a deadline from the arrival stamp — which does not
        # exist on stdio or the self-hosted apps even though the bound still applies.
        # An absolute deadline rather than the `remaining` duration on purpose: the
        # seam's `wait_for` clock starts HERE, so the handler must deduct whatever this
        # dispatch spends before it clamps (measured: a 4.0 s graph-resolution spend made
        # the duration shape grant an allowance whose worst case was 13.5 s inside 10.0 s).
        # Set BEFORE the task is created so the task's copied context carries it; the
        # reset below touches only this frame's binding, never the task's copy.
        #
        # ⚠️ THE THREAD HOP IS PART OF THE CONTRACT (cycle-6 review, P3). The tool bodies are
        # SYNC callables, and fastmcp runs a sync callable via `anyio.to_thread.run_sync` with
        # the default `abandon_on_cancel=False` — which is what propagates this ContextVar onto
        # the worker thread (fastmcp/utilities/async_utils.py: "properly propagates
        # contextvars"). A dispatch change to a bare `loop.run_in_executor` would NOT copy the
        # context (cpython#78195 — the reason `hosted_api.py:460` and `tortoise/quota.py:2376`
        # already say so), the body would read `None`, and #10749's unclamped tail would return
        # SILENTLY. `test_the_REAL_hop_hands_the_tool_body_a_clamped_allowance` is the guard for
        # exactly that class, and it is the ONLY one: it awaits the real chain and asserts the body
        # ran on a different thread. ⛔ DO NOT restate a case count here (cycle-4 review, P3 — and a
        # fresh review of the final head, P2, because that first correction left the counts in): this
        # comment has carried a count before and it went stale on every review round that added a
        # pin, which is BY DESIGN — the counts move, the RATIO does not. The ratio is the fact:
        # mutating this seam to a bare `run_in_executor` leaves that ONE case red, while losing the
        # deadline reds MANY. Keep that one case if this seam changes; the same dependency is
        # relied on at ``tortoise_session_capture``'s cancellation note.
        bound_token = _WAIT_BOUND_DEADLINE.set(_time.monotonic() + remaining)
        try:
            with _bind_read_refusal(_child_refusal):
                task = asyncio.ensure_future(dispatch)
        finally:
            _WAIT_BOUND_DEADLINE.reset(bound_token)
    try:
        # ``wait_for`` + ``shield`` rather than ``asyncio.wait`` — the same
        # primitive choice as ``hosted_api.WaitBoundMiddleware.__call__``. The
        # seam's cost is NOT the waiter: measured, the two are cost-neutral (same
        # trivial coroutine — ``wait_for(shield)`` 198 µs p50 vs ``asyncio.wait``
        # 199 µs p50, identical 53.8 µs floor; an inline ``asyncio.timeout`` is
        # 7.7 µs). It is the per-call ``ensure_future`` task indirection —
        # ABANDON-don't-cancel requires owning the task — measured as a dispatch
        # delta of p50 ≈ +0.48 ms, p95 ≈ +1.7 ms vs the unwrapped
        # ``_original_call_tool``. The ``shield`` is what preserves
        # ABANDON-don't-cancel: ``wait_for`` alone cancels the awaited future on
        # timeout, and cancelling here would run the SDK-closing ``finally``
        # under work still using it (#2988 / #3718). #4055: delegated to
        # ``mcp_auth`` so this seam and the REST middleware share ONE wait —
        # including the one-time embedder-setup exemption.
        return await _mcp_auth.await_under_wait_bound(
            task, remaining, reference=setup_ref, owner=owner)
    except asyncio.CancelledError:
        # Outer cancellation (client disconnect, server shutdown, transport
        # teardown). Propagate it INTO the dispatch and await it, so the tool's
        # own cancellation path runs — abandoning here would silently keep a
        # cancelled dispatch alive. Suppress only the child's CANCELLATION; a
        # genuine error from its cleanup must surface.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        raise
    except TimeoutError:
        if task.done():
            # The dispatch finished as the deadline expired: surface its own
            # result/exception. A handler's ``TimeoutError`` is NOT a wait
            # breach (``asyncio.TimeoutError`` IS builtin ``TimeoutError``).
            return task.result()
        # ``shield`` kept the inner dispatch RUNNING; the breach path below
        # abandons it on purpose.
        pass

    with contextlib.suppress(Exception):
        task._tortoise_wait_bound_safe_failures = _dispatch_safe_failures.get()
    _mcp_auth.attach_wait_bound_outcome_meta(
        task, surface=monitoring.WAIT_BOUND_SURFACE_MCP,
        org_id=org_id_for_outcome, tool_name=safe_name, route_path="/mcp",
        method="POST", idempotency_fingerprint=idem_fp)
    _hold_mcp_dispatch_after_request(task)
    # #3834 F-1: report the interval the bound actually governs — the
    # CALLER-VISIBLE wait, the SAME interval the REST arm's breach event reports
    # (``hosted_api`` uses ``time.monotonic() - transport arrival``). ``t0`` here
    # is THIS seam's entry, which is AFTER pre-SSE (org resolution, rate limit,
    # routing); because the seam spends only the transport's REMAINING deadline,
    # a ``t0``-based interval under-reports by the whole pre-SSE cost. On stdio
    # there is no transport arrival, so the seam-local ``t0`` stands in.
    if arrival is None:
        latency_ms = int((_time.perf_counter() - t0) * 1000)
    else:
        latency_ms = int((_time.monotonic() - arrival) * 1000)
    # #3834 F-3: the tool name is the client-supplied JSON-RPC ``params.name``.
    # On the SCOPED path ``_enforce_mcp_tool_scope`` has already resolved it
    # against the registry (and denies an unregistered name), but on the
    # UNscoped (org-wide / selfhost) path it reaches this seam without any
    # registry-membership guarantee — and the ``mcp_tool_call`` sink is always on,
    # so it is untrusted in the same class of sink the REST arm already sanitizes
    # its route path for. Escape it for the log line (the analytics sink
    # sanitizes its own copy).
    # #10893: WHICH read stage the budget went to — read from the timeline the
    # REST middleware bound around this request (this dispatch task inherits it),
    # so the MCP refusal and the REST refusal of the SAME request cannot describe
    # the same stall two different ways. Two views, on purpose: `stages_view`
    # (telemetry + log, ALWAYS when a timeline is bound) and `wire_stages`
    # (the refusal body, only once the read actually started — see
    # `read_stages.ReadStages.wire_snapshot`). ``None`` when nothing is bound
    # (stdio MCP, an in-process SDK call): both calls below then add nothing,
    # keeping those refusals byte-identical to the pre-#10893 shape.
    from tortoise.read_stages import stage_view as _read_stage_view
    from tortoise.read_stages import stage_wire_view as _read_stage_wire_view
    stages_view = _read_stage_view()
    if stages_view is not None and not stages_view.get("error_class"):
        stages_view["error_class"] = "TimeoutError"
    wire_stages = _read_stage_wire_view()
    # #3834 F-2 / #9762: RE-READ the flag here, not only at entry. The entry
    # short-circuit only sees a refusal that already happened; a transport that
    # does not start its response before dispatching (fastmcp's
    # ``json_response`` mode) can still reach the middleware's refusal branch
    # WHILE this seam waits, and then the middleware's event is again the
    # truthful one — emitting here would be the duplicate F-2 exists to prevent.
    if _wait_bound_refused():
        # The transport's warning already covers this request; a second
        # "refusing legibly" warning would describe a refusal the middleware
        # delivered, not this seam.
        _log.debug(
            "MCP tools/call %s refused at the transport while this seam "
            "waited; this seam's refusal is redundant", safe_name)
    else:
        # #16154: snapshots above are already captured; publish the FINAL inner
        # timeout for this child before handing off the refusal. A later refusal
        # can then omit only still-pending inputs of THIS dispatch.
        if _child_refusal is not None:
            _child_refusal.publish()
        # The SAME breach writer the REST arm uses — one emit site, one prop
        # vocabulary — scheduled OFF the loop (see
        # ``_emit_mcp_wait_bound_breach_off_loop``): the fast path must not pay
        # a ``hosted_api`` import, and neither must the breach path, where that
        # import froze the loop and delivered the refusal seconds late.
        _emit_mcp_wait_bound_breach_off_loop(
            _current_org_id.get() or "", latency_ms, name,
            stages=stages_view, idempotency_fingerprint=idem_fp)
        from tortoise.read_stages import log_suffix as _stage_log_suffix
        _log.warning(
            "transport wait bound (%.0fs) exceeded: MCP tools/call %s — "
            "refusing legibly%s idempotency_fingerprint=%s",
            _mcp_auth._TRANSPORT_WAIT_BOUND_S, safe_name,
            _stage_log_suffix(stages_view), idem_fp)
    return _wait_bound_refusal_result(name, arguments, stages=wire_stages)


def _is_graphs_discovery_call(name: str, arguments: Any) -> bool:
    if name == "tortoise_list_graphs":
        return True
    if not isinstance(arguments, dict):
        return False
    if name == "tortoise_read_tool" and arguments.get("name") == "graph_overview":
        arguments = arguments.get("arguments")
    elif name not in ("tortoise_graph_overview", "graph_overview"):
        return False
    return isinstance(arguments, dict) and arguments.get("section") in (
        "graphs", "graph_metadata",
    )


#: MCP tools whose effect deletes graph content — the `delete` capability.
#: Derived from tool semantics, NOT `risk == "destructive"`: that tier is the
#: MCP destructiveHint and marks ordinary writes (create_entity, update_point,
#: …) too.
_DELETE_CAPABILITY_TOOLS: frozenset[str] = frozenset({
    "tortoise_delete_point",
    "tortoise_delete_entity",
    "tortoise_delete_knowledge",
    "tortoise_delete",
    "tortoise_retract_point",
    "delete_entity",
    "retract_entity",
})


def _mcp_tool_action(name: str, arguments: Any = None) -> str:
    """Classify a tool call as read/write/delete, including container arms."""
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool") \
            and isinstance(arguments, dict) and isinstance(arguments.get("name"), str):
        inner = arguments.get("arguments")
        return _mcp_tool_action(arguments["name"],
                                inner if isinstance(inner, dict) else {})
    if name in _DELETE_CAPABILITY_TOOLS:
        return "delete"
    if name in ("tortoise_update_knowledge", "update_entity") and isinstance(arguments, dict):
        source = arguments
        if name == "update_entity" and isinstance(arguments.get("props"), dict):
            source = arguments["props"]
        temporal = (source.get("valid_until") is not None
                    or source.get("invalid_at") is not None)
        if (temporal and source.get("corrected_by_id") is None
                and source.get("props") is None
                and source.get("annotation") is None):
            return "delete"
    entry = get_tool_by_name().get(name)
    if entry is None:
        try:
            from tortoise.mcp_v2 import DEFERRED_TOOLS as _V2_D
            _d = _V2_D.get(name)
            if _d is not None:
                return "write" if _d.risk in ("write", "destructive", "admin") else "read"
        except Exception:
            pass
    return "write" if getattr(entry, "writes", False) else "read"


def _enforce_agent_graph_action(name: str, arguments: Any = None) -> None:
    """Per-graph action check for an agent principal AFTER graph resolution.

    `_enforce_mcp_tool_scope` runs before the `graph` argument is resolved
    (#9762), so the target graph must be checked here once the dispatch task
    has applied the planned graph.
    """
    caps = _mcp_auth._current_agent_capabilities.get()
    if caps is None or _mcp_tool_action(name, arguments) != "delete":
        return
    from tortoise.agent_permissions import graph_scope_allows
    entry = get_tool_by_name().get(name)
    target = (None if entry is not None
              and not getattr(entry, "graph_scoped", True)
              else (_mcp_auth._current_graph_id.get()
                    or _mcp_auth._current_default_graph_id.get()))
    if not graph_scope_allows(
            _mcp_auth._current_agent_graph_scope.get(), caps, "delete", target):
        raise AuthorizationError(
            f"{_mcp_auth._REFUSAL_AUTHZ_AGENT_ACTION_LEAD}{name} "
            f"(delete on the targeted graph).")


def _emit_mcp_agent_call_audit(*, tool: str, outcome: str,
                               action: str | None = None,
                               reason: str | None = None) -> None:
    """Dual-identity audit stamp for an agent MCP tool call (#17583)."""
    agent_id = _mcp_auth._current_agent_id.get()
    if not isinstance(agent_id, str) or not agent_id:
        return
    try:
        from tortoise.hosted_api import _emit_agent_call_audit_fields
        _emit_agent_call_audit_fields(
            org_id=_current_org_id.get() or "", agent_id=agent_id,
            acting_for_user_id=_mcp_auth._current_acting_for_user_id.get(),
            surface="mcp", outcome=outcome, tool=tool, action=action,
            reason=reason)
    except Exception:
        _log.debug("mcp agent audit emit failed", exc_info=True)


def _enforce_mcp_tool_scope(name: str) -> None:
    """Scope gate + dual-identity agent audit (see `_enforce_mcp_tool_scope_checked`)."""
    try:
        _enforce_mcp_tool_scope_checked(name)
    except AuthorizationError as exc:
        from tortoise.quota import bounded_reason
        _emit_mcp_agent_call_audit(
            tool=name, outcome="denied",
            reason=bounded_reason(str(exc), 160) or None)
        raise


def _enforce_mcp_tool_scope_checked(name: str) -> None:
    """C5 #2114 (D-C5-3, MCP half): pre-filter scope gate at the tool-call
    boundary — the single dispatch point every tenant tool call crosses.

    - legacy full-access keys (scopes None OR legacy_full_access) and OAuth/
      session resolutions (scopes None) pass the scope allowlist — but the
      credential's effective (credential ∩ project-narrowing) policy still
      gates writes/reads when project routing disabled them (#17317).
    - a SCOPED key is enforced: the tool's registry entry carries `risk`, from
      which the `writes` permission is DERIVED (#4122) — `write` / `destructive` /
      `admin` need graphs:write, `read` AND `maintenance` need only graphs:read
      (write implies read — graphs:write satisfies reads). `maintenance` is the
      read-through tier: a tool that refreshes stored state but is permissioned as
      a read. `WRITE_TOOL_NAMES` is the derived view of that flag (#4170).
    - an UNRESOLVABLE name is DENIED (`AuthorizationError`), never served as a
      read. The old else-branch treated any name missing from the parallel
      write list as a read, so a writer absent from that list was reachable by
      a graphs:read-only key (#4170).
    - deleg=0 children without a data scope never reach here (the
      middleware rejects them at resolution); deleg=0 children WITH a data
      scope are routed to their own graph by _get_org_sdk and enforced
      here like any scoped key.
    - an asymmetric read-only credential's effective policy has
      `read_mode="none"` when the read grant is exhausted — refused here before
      any dispatch, and a maintenance-tier tool is never allowed to mutate a
      graph the policy cannot read.

    Raises AuthorizationError (mapped to an authz error result + classified
    auth_error by _classify_mcp_call_error) — same failure family as the
    middleware's KEY_NOT_USER_MINTED / SUSPENDED signals."""

    scopes = _current_scopes.get()
    legacy = bool(_current_legacy_full_access.get())
    policy = _mcp_auth.current_effective_policy()
    from tortoise.mcp_v2 import DEFERRED_TOOLS as _V2_DEFERRED
    from tortoise.mcp_v2 import REMOVED_TOOL_MESSAGES as _V2_REMOVED
    if name in _V2_REMOVED:
        return  # removed name: the transform returns the actionable error
    entry = get_tool_by_name().get(name)
    if entry is None and name in _V2_DEFERRED:
        _d = _V2_DEFERRED[name]
        from tortoise.tool_registry import ToolDefinition as _TD
        entry = _TD(name=_d.name, id=f"deferred.{_d.name}",
                    description=_d.description, risk=_d.risk,
                    http_policy=True, sdk_method="")
    _args = _CURRENT_TOOL_ARGS.get()
    _is_graphs_discovery = _is_graphs_discovery_call(name, _args)
    # #17583: an agent principal (OAuth token / user-owned API key) is bound by
    # its User ∩ Agent action ceiling on every tool call, including destructive
    # tools that a plain graphs:write scope used to permit unconditionally.
    _agent_caps = _mcp_auth._current_agent_capabilities.get()
    _action = _mcp_tool_action(name, _args)
    if _agent_caps is not None:
        if entry is None:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_UNKNOWN_TOOL_LEAD}{name} — denied "
                "(not present in the registry).")
        _caps = set(_agent_caps)
        _ok = ("read" in _caps or "write" in _caps) if _action == "read" \
            else (_action in _caps)
        if not _ok:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_AGENT_ACTION_LEAD}{name} "
                f"({_action}).")
    if scopes is None or legacy:
        if entry is not None:
            _delete_ok = (
                _action == "delete"
                and (
                    (_agent_caps is not None and "delete" in set(_agent_caps))
                    or (_agent_caps is None
                        and getattr(policy, "delete_mode", None) not in (None, "none"))
                )
            )
            if entry.writes and policy.write_mode == "none" and not _delete_ok:
                raise AuthorizationError(
                    f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
            if not entry.writes and policy.read_mode == "none":
                if (_is_graphs_discovery
                        and policy.write_mode != "none"):
                    return
                raise AuthorizationError(
                    f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_READ_LEAD}{name}.")
        return
    have = set(scopes)
    if entry is None:
        # #4170: an unresolvable name is DENIED, never served as a read. The
        # default used to be "read", so a write missing from the parallel list
        # was reachable from a graphs:read-only key.
        raise AuthorizationError(
            f"{_mcp_auth._REFUSAL_AUTHZ_UNKNOWN_TOOL_LEAD}{name} — denied "
            "(not present in the registry).")
    if entry.writes:
        _agent_delete_ok = (
            _agent_caps is not None
            and _action == "delete"
            and "delete" in set(_agent_caps)
        )
        _key_delete_ok = (
            _agent_caps is None
            and _action == "delete"
            and "graphs:delete_content" in have
        )
        _delete_ok = _agent_delete_ok or _key_delete_ok
        if "graphs:write" not in have and not _delete_ok:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_WRITE_SCOPE_LEAD}{name}.")
        if policy.write_mode == "none" and not _delete_ok:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
        if _key_delete_ok and getattr(policy, "delete_mode", None) == "none":
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
        if (_mcp_auth._current_cred_bound_graph_id.get() is None
                and _mcp_auth._current_read_scope_asymmetric.get()
                and not _mcp_auth._current_write_scope_explicit.get()
                and "graphs:write" in have):
            # Mirror of the REST `_require_scope` malformed-row refusal (#17317):
            # an unbound write + asymmetric read scope must never write.
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_WRITE_LEAD}{name}.")
    else:
        if "graphs:read" not in have and "graphs:write" not in have:
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_READ_SCOPE_LEAD}{name}.")
        if policy.read_mode == "none":
            if (_is_graphs_discovery
                    and policy.write_mode != "none"):
                return
            raise AuthorizationError(
                f"{_mcp_auth._REFUSAL_AUTHZ_POLICY_READ_LEAD}{name}.")


def _reject_graph_bound_mcp_org_surface(surface: str) -> None:
    """C5 #2114 (re-review 3): MCP tools that write ORG-level state (the
    DEFAULT graph's onboarding node / pack installs / session-recording
    toggle — data that lives outside a custom graph) reject graph-bound
    keys outright, mirroring REST's _reject_graph_bound_org_surface. A
    per-graph key must never write the org default graph through an MCP
    org tool (cross-graph write). Org-wide keys / OAuth / selfhost
    (graph_id None) pass."""

    policy = _mcp_auth.current_effective_policy()
    cred_policy = _mcp_auth.current_credential_policy()
    if (_current_graph_id.get()
            or _mcp_auth._current_read_scope_asymmetric.get()
            or policy != cred_policy):
        raise AuthorizationError(
            f"{_mcp_auth._REFUSAL_AUTHZ_GRAPH_SCOPED_LEAD}{surface}.")


#: #2050 — MCP tools that perform a budgeted SENSITIVE OP in-process, mapped to
#: the ``_SENSITIVE_OP_LIMITS`` entry the op is governed by. Enforced at the
#: dispatch point below, NEVER inside a handler: a handler that charges its own
#: limit is the second implementation of one budget that this seam exists to
#: prevent, and it is the entry point the REST twin cannot see.
#:
#: ⛔ EMPTY since #11609 batch 1 removed `tortoise_pack_install` (owner ruling
#: comment 6831894340 — no destination in the approved 27-tool target), which was
#: this map's only member: `upsert_tenant_manifest` is unreachable from the MCP
#: without it, so `pack_manifest` (REST twin `POST /v1/packs/manifests`) has no
#: in-process MCP caller left. The SEAM stays — the dispatch point below is the one
#: funnel every client tool call passes through, so the next budgeted op belongs in
#: this map rather than in a second implementation inside its own handler.
_MCP_BUDGETED_OPS: dict[str, str] = {}


async def _check_mcp_op_budget(name: str, org_id: str) -> None:
    """#2050: charge the sensitive-op budget for an MCP tool, or refuse.

    `tortoise_pack_install` WAS the cheapest path to the same expensive operation
    the REST surface bounds: it called `upsert_tenant_manifest` in-process,
    consuming no `pack_manifest` budget at all and bounded only by the generic
    100/min per-key middleware — a ~1200x looser bound than the REST twin's 5/hr.
    That tool is REMOVED (#11609 batch 1), so `_MCP_BUDGETED_OPS` is empty and this
    function returns on its first line; the seam is kept for the next budgeted op
    (see the map's own note). The dispatch point is the ONE funnel every client
    tool call passes through on every transport, so a budget applied HERE is
    applied everywhere.

    Team scope, not IP: the caller is an authenticated agent server, and a
    per-IP frame would be both wrong (shared egress addresses) and unavailable
    (no Request at this seam). The team-scoped bucket is charged through
    `hosted_api._check_sensitive_op_budget` — the SAME shared
    `_SENSITIVE_BUCKETS` store, the SAME `_SENSITIVE_OP_LIMITS` table and the
    SAME refusal contract the REST arm uses.

    Ordering mirrors the REST twin (`upload_pack_manifest` charges before its
    scope check), so a scope-denied call still consumes budget there and here.
    Refusal is RAISED, not returned as a `{"installed": False}` dict: a dict
    would read to the caller as a completed call, not a refusal. Auth (401) is
    excluded by construction — transport middleware rejects it before this
    seam, exactly as the REST dependency does.

    No scope (stdio / operator) or the selfhost placeholder org → skip: there
    is no tenant registry to bill, mirroring `_enforce_quota`.
    """
    op = _MCP_BUDGETED_OPS.get(name)
    if op is None:
        return
    from tortoise.mcp_auth import SELFHOST_ORG_ID
    if not org_id or org_id == SELFHOST_ORG_ID:
        return
    from fastapi import HTTPException

    from tortoise.hosted_api import _check_sensitive_op_budget
    try:
        await _check_sensitive_op_budget(op, org_id)
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        raise ToolError(
            f"{_render_detail(exc.detail)} "
            f"(Retry-After: {exc.headers.get('Retry-After', '3600')}s)",
        ) from None


# ── #8482: a wrap-envelope tool must not ship a payload its schema forbids ──
#
# A tool annotated `-> list[dict]` gets FastMCP's wrap envelope: the output
# schema becomes `{result: <array schema>, required: [result],
# x-fastmcp-wrap-result: true}` and `Tool.convert_result` writes
# `structured_content = {"result": <value>}` (fastmcp/tools/base.py:543-548).
# The envelope is a promise about the SUCCESS shape, and every conforming
# client enforces it: the TS SDK validates `structuredContent` against the
# advertised `outputSchema` whenever that field is PRESENT and refuses the
# whole call with -32602 on a mismatch; an ABSENT payload is accepted only
# when `isError` is true (client `callTool`).
#
# `_safe` answers every failure with a dict (`_SafeError`, defined below) —
# never a list. So a FAILED wrap-envelope tool ships
# `{"result": {"error": ...}}`, which is not an array; the client then
# discards the SDK's real message and reports a schema complaint about a
# payload nobody can read. That is the whole of #8482: a failure delivered in
# the success channel. It is NOT "the tool returns a list" — the four sibling
# tools the issue could not separate (`tortoise_check_structure`,
# `tortoise_list_batches`, `tortoise_list_namespaces` — and `tortoise_packs_list`,
# which #11609 batch 1 later archived)
# carry the SAME envelope and work, because their SDK calls succeed. The
# discriminator is the RAISE.
#
# The repair is at the WIRE seam, and it does not relax the schema: the
# failure moves to the channel MCP has for it (`is_error`, no
# `structured_content`), where the client accepts it and the message survives.
# The declared schema is the product's success contract (`tortoise_search`
# does return an array) — widening it to admit the error dict would convert a
# loud failure into a silent false negative.

#: The `_meta` key a repaired failure uses to re-home the machine-readable
#: error payload its envelope could not carry — see :func:`_schema_error_result`.
_SCHEMA_ERROR_META_KEY = "tortoise_error"

#: JSON-schema ``type`` → the Python type a value must satisfy. Only the types
#: a wrap envelope can declare for its ``result`` key. A declared ``anyOf`` (or
#: no ``type`` at all) is deliberately ABSENT: a dict ``result`` is admissible
#: there, so there is nothing to repair (`tortoise_delete_entity`, a RETIRED row
#: with ``dict | bool``, is the served tool in that form; `tortoise_query` was
#: the other and #11609 lane P12 ARCHIVED it).
_WRAP_ENVELOPE_TYPE_CHECKS: dict[str, type | tuple[type, ...]] = {
    "array": list,
    "object": dict,
    "string": str,
    "boolean": bool,
    "number": (int, float),
    "integer": int,
}


#: Resolved wrap-envelope schemas, keyed by the LOCAL provider component key
#: (``tool:<name>@<version>``) the schema belongs to. ``mcp.get_tool`` REBUILDS
#: the tool on every call (measured p50 ≈ 0.13–0.4 ms), and a UNION envelope's
#: legitimate non-list success (`tortoise_delete_entity` → bool) reaches the
#: pre-filter on
#: EVERY call — without this the classification would be relearned at a full
#: rebuild, on the product's read path, for a repair the payload never needed.
#: The key carries the stored VERSION **and the identity of the live component**,
#: so a stale classification cannot be served even if a name is re-registered:
#: ``register_all`` skips a duplicate, but FastMCP's own ``add_tool`` REPLACES
#: on a duplicate name, and ``remove_tool`` + a re-add drops the object
#: entirely. The VALUE holds the component itself, not just its ``id`` — a
#: bare ``id`` is an address, and CPython recycles an address once the object
#: is freed, so a key built from it would collide with a later component and
#: serve the replaced schema. Holding the component pins that identity for as
#: long as the entry lives. An unreadable schema is never cached.
_WRAP_ENVELOPE_SCHEMA_CACHE: dict[str, tuple[object, dict | None]] = {}


def _local_tool_component(name: str):
    """The local provider's stored component for ``name``, or ``None``.

    Cheap by design (no tool rebuild): it reads the provider's component store
    directly — the same source ``FastMCPAdapter.register_all`` uses for its
    duplicate check — and is ``getattr``-guarded so an upstream layout change
    degrades to "not cached", never a crash.
    """
    provider = getattr(mcp, "_local_provider", None)
    components = getattr(provider, "_components", None)
    if not components:
        return None
    matches = [c for c in components.values()
               if getattr(c, "name", None) == name
               and hasattr(c, "output_schema")]
    if not matches:
        return None
    return max(matches,
               key=lambda c: (c.version is not None, str(c.version)))


def _local_tool_cache_key(name: str) -> str | None:
    """The local provider's stored key for ``name``, or ``None`` when the name
    is not served locally (a transform/shim or a mounted provider).

    ``None`` makes the caller read through ``get_tool`` without caching,
    exactly as before. The ``id`` half disambiguates a re-registration under
    the same key; the cache VALUE holds the component, which is what keeps
    that ``id`` from being recycled out from under the entry.
    """
    chosen = _local_tool_component(name)
    if chosen is None:
        return None
    return f"{chosen.key}#{id(chosen)}"


async def _wrap_envelope_schema(name: str) -> dict | None:
    """The tool's OWN advertised wrap-envelope output schema, or ``None``.

    ``None`` means "not a wrap-envelope tool, or the schema could not be
    read" — and the caller must then repair NOTHING. That is deliberately
    fail-OPEN: the repair is only ever applied to a payload PROVEN to violate
    the schema the tool itself advertises, so a schema this seam cannot read
    leaves a working tool working. (Fail-closed would be wrong here: an
    object-annotated tool's `_safe` error dict is perfectly valid, and a
    repair applied without the schema to prove the violation would break it.)

    The classification is memoised per stored tool (see
    ``_WRAP_ENVELOPE_SCHEMA_CACHE``) so a union tool's non-list success pays
    the rebuild ONCE, not once per call.
    """
    cache_key = _local_tool_cache_key(name)
    if cache_key is not None and cache_key in _WRAP_ENVELOPE_SCHEMA_CACHE:
        return _WRAP_ENVELOPE_SCHEMA_CACHE[cache_key][1]
    try:
        tool = await mcp.get_tool(name)
    except Exception:  # an unreadable schema must never break a tool call
        return None
    schema = getattr(tool, "output_schema", None)
    if not (isinstance(schema, dict) and schema.get("x-fastmcp-wrap-result")):
        schema = None
    if cache_key is not None:
        # Pin the component: the key embeds its address, and this reference is
        # what stops that address being reused by a later component.
        component = _local_tool_component(name)
        if component is not None:
            _WRAP_ENVELOPE_SCHEMA_CACHE[cache_key] = (component, schema)
    return schema


def _violates_wrap_envelope(schema: dict, structured: Any) -> bool:
    """Whether ``structured`` can satisfy ``schema``'s own envelope contract.

    Two producers reach this as a violation, and they are the two #8482
    observed:

    1. a ``result`` present but of the wrong type — `_safe`'s error dict inside
       an array envelope, `{"result": {"error": ...}}`;
    2. ``result`` MISSING entirely — the transport wait-bound refusal
       (:func:`_await_under_mcp_wait_bound`), which answers
       ``{"error": {...}}``. ``result`` is ``required``, so this is just as
       unreadable to a conforming client — and it hits the ``anyOf`` tools too,
       which is why the check is driven by ``required`` and not by the
       declared type alone.

    ``structured is None`` is NOT a violation, and it cannot reach this predicate
    from the dispatch path: :func:`_maybe_wrap_envelope_violation` returns early
    unless the payload is a dict, and :func:`_wrap_envelope_schema` yields a schema
    only for an ``x-fastmcp-wrap-result`` tool — whose value is wrapped, so a
    ``None`` return arrives as ``{"result": None}``, a dict. ⛔ FastMCP DOES omit
    the payload for a schema'd tool that returns ``None`` (measured on 4.2.6: a
    ``-> dict`` tool returning ``None`` keeps ``output_schema``
    ``{"type": "object", ...}`` and ships ``structured_content=None``), so "only
    for a tool with NO output schema" would be false; under a schema a
    serialization FAILURE raises `ToolError` (`fastmcp/tools/base.py:519-532`)
    rather than producing ``None``. Repairing either here would mark a
    possibly-successful call as an error.
    """
    if structured is None:
        return False
    if not isinstance(structured, dict):
        return True  # the envelope is an object; a list/scalar cannot be one
    if "result" not in structured:
        return True  # `result` is required — see (2) above
    prop = (schema.get("properties") or {}).get("result")
    declared = prop.get("type") if isinstance(prop, dict) else None
    check = _WRAP_ENVELOPE_TYPE_CHECKS.get(declared) if isinstance(declared, str) else None
    if check is None:
        return False  # anyOf / undeclared: a dict `result` is admissible
    return not isinstance(structured["result"], check)


def _maybe_wrap_envelope_violation(result) -> bool:
    """CHEAP pre-filter: could this result violate a wrap envelope at all?

    Resolving the schema is NOT free on the dispatch path — it goes through
    ``mcp.get_tool``, measured here at p50 ≈ 0.13–0.4 ms / p95 ≈ 1.2 ms per
    call because FastMCP rebuilds the tool. Probing it on every tool call
    would spend that on the whole surface to protect a failure path, so the
    shapes a violation can have are recognised from data ALREADY on the
    result, and the schema is resolved only when one is present:

    * the transport wait-bound refusal — its payload carries no ``result``;
    * a FastMCP-marked wrap envelope whose ``result`` is NOT a list — a dict is
      the only shape :func:`_safe` ever returns for a failure, and a scalar is
      a payload no array envelope can hold either. A UNION envelope
      legitimately admits the dict — and deciding THAT is precisely what the
      schema read is for. That read is MEMOISED per stored tool
      (:data:`_WRAP_ENVELOPE_SCHEMA_CACHE`), so the union success pays it once
      rather than on every dispatch.

    An ARRAY-envelope success costs two dict lookups and no schema read: it
    carries a list under ``result``, and an object-annotated tool carries no
    ``fastmcp`` wrap marker at all. One deliberate limit: this recognises the
    ENVELOPE, not the payload's contents, so an array whose ITEMS violate the
    declared ``items`` schema is not caught — that is validation of the tool's
    data rather than of the envelope, it has no producer in the registry
    today, and a partial re-implementation of JSON Schema would imply a
    completeness it would not have.
    """
    payload = getattr(result, "structured_content", None)
    if not isinstance(payload, dict):
        return False
    meta = getattr(result, "meta", None) or {}
    if meta.get(_WAIT_BOUND_META_KEY):
        return True
    wrapped = (meta.get("fastmcp") or {}).get("wrap_result")
    if not wrapped:
        return False
    return not isinstance(payload.get("result"), list)


# ── #8135: the discriminator for a payload-carried `_safe` failure ─────────
# `_safe` ANSWERS a failure with an `_SafeError` dict instead of raising, so the
# exception ladder in `_wrapped_call_tool` never sees it and the call was
# recorded `status="ok"`, `error_kind=None` — a failed retrieval
# indistinguishable from a successful one in the very series (#888/#3834) the
# friction evidence is measured from and the activation scorecard reads.
#
# The TYPE cannot be the discriminator AT THIS SEAM. FastMCP rebuilds the
# payload through ``pydantic_core.to_jsonable_python`` in
# ``FunctionTool.convert_result`` (``fastmcp/tools/base.py``), so the dict that
# arrives here is a plain dict and `isinstance(payload, _SafeError)` — the gate
# #3926 established INSIDE the tool bodies, where the type still exists — is
# False for a real failure (measured in this worktree). Key presence cannot be
# the discriminator either: a successful write may carry a user prop literally
# named ``error`` (that is WHY #3926 made `_SafeError` a dict subclass).
#
# So the failure is recorded WHERE THE TYPE IS KNOWN — `_safe`, the single
# funnel every SDK failure passes through — and matched here BY VALUE.

#: `_safe` failures produced by the dispatch currently being classified.
#: A mutable LIST held in a ContextVar (not one ContextVar per failure) because
#: the dispatch task AND the sync-threadpool worker that runs a tool body each
#: get a COPY of the context: a ``set()`` from inside the body would never reach
#: this seam, while a mutation of the object the copy points at does. The same
#: mechanism carries ``request_load_owner``'s token into the dispatch task in
#: ``_await_under_mcp_wait_bound``.
#: #16804: True while this thread is already inside the interactive-write
#: bulkhead (`hosted_api._INTERACTIVE_WRITE_EXECUTOR`). Prevents a nested
#: `_quota_gated` call from re-submitting to the same bounded pool.
_INTERACTIVE_WRITE_LANE: ContextVar[bool] = ContextVar(
    "_interactive_write_lane_16804", default=False)
_dispatch_safe_failures: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "tortoise_dispatch_safe_failures", default=None)
_dispatch_resolved_graph: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "tortoise_dispatch_resolved_graph", default=None)

#: Failures retained per dispatch. A tool body calls `_safe` a handful of times,
#: so this is not reached in practice; it bounds the holder for a body that
#: loops over caller-sized batches. Dropping the OLDEST can only make a failure
#: MISS — it can never misclassify a success, but a MISS now has a WIRE
#: consequence since #11153 (the verdict flip reads this list), not only a
#: telemetry one. `tortoise_overview`'s no-`section` aggregate constructs eleven
#: in one dispatch, so it is reachable: a producer that returns a refusal built
#: EARLY must re-record it (`_SafeError(dict(...))`, which re-appends) rather than
#: hand back an object already evicted from the window.
_MAX_RECORDED_SAFE_FAILURES = 8


def _note_safe_failure(payload: dict[str, Any]) -> None:
    """Record a `_safe` failure for the dispatch in flight (#8135).

    Called from `_safe` itself, so the seam learns the failure's TYPE while the
    type still exists. Outside a dispatch (`_safe` driven directly by a test, a
    tool function called without the MCP seam) no holder is set and this is a
    no-op — which is also why `_safe`'s behaviour is unchanged for every caller
    that does not go through `_wrapped_call_tool`.
    """
    recorded = _dispatch_safe_failures.get()
    if recorded is None:
        return
    recorded.append(payload)
    if len(recorded) > _MAX_RECORDED_SAFE_FAILURES:
        del recorded[:-_MAX_RECORDED_SAFE_FAILURES]


def _carried_error_text(payload: Any) -> str | None:
    """The `_safe` failure TEXT a dict carries, or ``None``.

    `_safe` answers every failure with a string ``error`` (``#329``'s quota
    branch adds ``code``; the auth gate and the generic branch carry the text
    alone). Reading that ONE identifying value — rather than comparing whole
    dicts — is what makes the match survive a tool body that SPREADS the
    failure into a wider payload instead of returning it verbatim.
    """
    if not isinstance(payload, dict):
        return None
    message = payload.get("error")
    return message if isinstance(message, str) else None


def _mcp_result_is_failure(result: Any,
                           failures: list[dict[str, Any]] | None = None) -> bool:
    """Whether an abandoned dispatch's returned result is a HANDLED failure.

    #13173 review: a tool that returns ``ToolResult(is_error=True)`` or a
    ``_safe`` failure payload settles without raising, so classifying only
    on ``task.exception()`` would count a failed write as ``landed``.
    """
    if getattr(result, "is_error", False):
        return True
    payload = getattr(result, "structured_content", result)
    try:
        return _returned_safe_failure(payload, failures=failures) is not None
    except Exception:
        return False


def _returned_safe_failure(payload: Any, *,
                           failures=None) -> dict[str, Any] | None:
    """The `_safe` failure THIS dispatch returned, or ``None`` (#8135).

    BY VALUE, not by identity: FastMCP has already serialized the payload, so
    the dict compared here is a rebuilt copy of the one `_safe` returned. Read
    THROUGH the wrap envelope for the same reason `_safe_failure_message` is —
    FastMCP wraps a ``-> list[dict]`` tool's result as ``{"result": ...}``, so
    a top-level-only read would miss every array-envelope tool.

    Two matches, in order, because a tool body may return the failure VERBATIM
    or RESHAPE it:

    * **Exact dict equality** — the common case (an object-annotated tool whose
      body is ``return _safe(...)``).
    * **The identifying ``error`` TEXT** `_safe` itself produced in THIS
      dispatch. ``tortoise_recall`` returns ``{"mode": mode, **results}`` — a
      NEW plain dict, so whole-dict equality missed it and the flagship
      retrieval tool recorded a swallowed quota/backend failure as ``ok``
      (#8135 review P1). Reading the text through the envelope as well as the
      top level covers both shapes, and a transform that ADDS keys (every tool
      in the tree) cannot hide the failure any more.

    The text is not key presence: it is equality against a string this
    dispatch's own `_safe` call produced, so #3926's false positive (a
    SUCCESSFUL write whose user props carry a key named ``error``) stays out — a
    user value equalling a message `_safe` produced in the same call is not a
    realistic collision, whereas ``"error" in payload`` reclassifies every such
    write.

    Identity is what keeps a RECOVERED failure out of the failure column.
    ``tortoise_suggest_entry_points`` calls `_safe(tortoise_fts_query)` and,
    when that fails, returns a DIFFERENT `_safe` call's result: its dispatch
    SUCCEEDED, and a "did any `_safe` call fail" flag would record it as
    ``exec_error``. Requiring the returned payload to CARRY a recorded
    failure's text does not — the recovered payload carries the SUCCESSFUL
    call's result, not the failed one's message.

    Residual, deliberate: a tool that REWRITES the text (prefixes it with its
    own prose) or buries it deeper than the top level / wrap envelope still
    reads ``ok``. That false-negative direction is preferred to inventing a
    failure the wire never showed.

    ⚠️ The second half of that sentence USED to read "No tool in the tree does
    either" — it was false, and #11153's contract depended on it: ``tortoise_
    overview()`` with no ``section`` copied each section's `_SafeError` into
    ``combined[sec]``, one level down, so a TOTAL outage shipped
    ``isError: false`` on the orientation door (measured, review round 6). Fixed
    at the producer instead: when NO section answered, the refusal is returned at
    the top level, where this gate sees it (a PARTIAL summary keeps the old
    shape). A tool that buries a failure today would still read ``ok`` here —
    that is the residual, stated as a property of a hypothetical rather than of
    a tool that exists.
    """
    if failures is None:
        failures = _dispatch_safe_failures.get()
    if not failures or not isinstance(payload, dict):
        return None
    candidates = [payload]
    inner = payload.get("result")
    if isinstance(inner, dict):
        candidates.append(inner)
    for candidate in candidates:
        for failure in failures:
            if candidate == failure:
                return failure
        carried = _carried_error_text(candidate)
        if carried is None:
            continue
        for failure in failures:
            if _carried_error_text(failure) == carried:
                return failure
    return None


def _safe_failure_message(payload: Any) -> str | None:
    """The `_safe` failure TEXT a payload carries, read THROUGH the envelope.

    `_safe` answers every failure with a string ``error``. `_wrapped_call_tool`
    uses this to classify the stdio auth gate (#236) — and that probe read the
    TOP LEVEL only, so for a wrap-envelope tool the gate's refusal
    (``{"result": {"error": "Authentication required..."}}``) was missed and
    the call was recorded as ``ok``. Same class as #8482: a failure that reads
    as a success. Both shapes are read here so the classification cannot
    depend on whether FastMCP wrapped the payload.

    Returns the message only when it IS a string — the wait-bound refusal's
    ``{"error": {"code": ..., "message": ...}}`` is not one, so it keeps its
    own ``timeout``/``refused`` classification.
    """
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("error"), str):
        return payload["error"]
    inner = payload.get("result")
    if isinstance(inner, dict) and isinstance(inner.get("error"), str):
        return inner["error"]
    return None


def _schema_error_result(result, name: str, schema: dict) -> ToolResult:
    """Rewrite a schema-violating envelope as an MCP ERROR result.

    ``content`` is kept verbatim — it already carries the SDK's real message —
    the invalid ``structured_content`` is dropped, and ``is_error`` is set.
    That pair is exactly what a conforming client accepts for a tool it holds
    an output schema for, so the caller can READ the failure instead of the
    -32602 that used to replace it.

    When the kept ``content`` is EMPTY (a tool that returned ``None`` produces
    ``{"result": None}`` with no text block), a message naming the tool and
    the violated schema is SYNTHESISED: a repaired error with no message is
    exactly the unreadable degradation #8482 exists to prevent, so this
    channel must never be empty.

    ``meta`` is preserved (the wait-bound marker decides how the call is
    classified downstream) except FastMCP's own ``wrap_result`` claim, which
    described a payload that is no longer there — a client that trusted it
    would unwrap a ``None``.

    A dropped payload whose TOP-LEVEL ``error`` is a MAPPING is re-homed under
    ``_SCHEMA_ERROR_META_KEY``, because it carries the machine-readable half of
    the failure. The one producer that meets that condition is the transport
    wait-bound refusal (`{"error": {code, message, data}}`): a `_safe` failure
    carries a mapping too (``code``/``violations``/``batch_id``), but inside a
    wrap envelope it sits under ``result``, so this top-level read does not
    reach it — it is kept verbatim as the JSON text in ``content`` and NOT
    re-homed. The refusal:
    its retry delay ships ONLY as ``error.data.retry_after`` (``mcp_auth`` keeps
    the refusal prose digit-free BECAUSE that payload is the delay's one
    source), so dropping it would tell the caller to wait for an advertised
    delay and then not advertise it. ``_meta`` is the other channel a conforming
    client accepts, and this seam already carries the wait-bound marker there.
    """
    meta = dict(getattr(result, "meta", None) or {})
    meta.pop("fastmcp", None)
    payload = getattr(result, "structured_content", None)
    inner = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(inner, dict):
        meta[_SCHEMA_ERROR_META_KEY] = inner
    content = getattr(result, "content", None)
    if not content:
        from mcp.types import TextContent
        declared = ((schema.get("properties") or {}).get("result") or {}).get(
            "type")
        detail = f" (result must be {declared})" if isinstance(declared, str) else ""
        content = [TextContent(type="text", text=(
            f"Tool '{name}' produced a result that violates its declared "
            f"output schema{detail}; the failure carried no message."))]
    return ToolResult(
        content=content,
        structured_content=None,
        meta=meta or None,
        is_error=True,
    )


def _payload_refusal_result(result) -> ToolResult:
    """Flip a payload-carried refusal's VERDICT: same payload, ``is_error=True`` (#11153).

    Why this exists at all. ``_safe`` answers a failure with an ``_SafeError`` dict, and
    for a DICT-annotated tool that dict is schema-valid — so FastMCP ships it as a
    *successful* payload and nothing in the envelope says the call failed::

        {"structuredContent": {"error": "Team points limit reached (25000)…",
                              "code": -32006},
         "isError": false}

    ``isError`` is the only failure signal uniform across MCP clients, so a client that
    keys on it records a REFUSED WRITE as a success — measured on the production
    workspace (#11153) and on the fleet's own graph CLI, which printed the refusal and
    exited 0.

    Why the payload is NOT dropped, unlike :func:`_schema_error_result`. #8482 has to
    drop its envelope because the payload VIOLATES the advertised schema. A dict tool's
    error dict does not: it is exactly the shape it advertised, so dropping it would
    cost the client the machine-readable half (``code``) for no gain, and break every
    reader that already parses ``payload["error"]``. The verdict was never the
    payload's business — only the envelope's.

    What this is NOT allowed to do. It is applied only to a payload the seam has already
    PROVEN to be this dispatch's `_safe` failure (:func:`_returned_safe_failure`), never
    to key presence: a successful write whose user props carry a key literally named
    ``error`` is not a failure (#3926), and a tool that RECOVERED from a secondary
    `_safe` failure answered successfully (#8135).
    """
    return ToolResult(
        content=getattr(result, "content", None),
        structured_content=getattr(result, "structured_content", None),
        meta=getattr(result, "meta", None),
        is_error=True,
    )


def _take_graph_argument(name: str,
                         arguments: dict[str, Any] | None) -> str | None:
    """Strip a tool call's optional `graph` argument, or refuse it (#9340).

    The graph is a TOOL ARGUMENT, not a token claim (the owner's 2026-10-22
    decision on #9340): a graph is working context inside one workspace, so a
    connector selects it per call and the token stays `(user, workspace,
    scope)`. Resolution + authorisation live in `mcp_auth` and are re-read on
    EVERY call — this function only decides whether the argument applies to
    THIS tool and turns a refusal into a tool error.

    Applied at the single dispatch point rather than inside each tool for two
    reasons: the dispatch point is where every tenant call already crosses
    (`_enforce_mcp_tool_scope` sits a few lines above), and a per-tool edit
    would leave the 70-odd tools that never got one silently pinned to the
    default graph — the exact defect #9340 names.

    The key is POPPED IN PLACE, so the dict the middleware chain carries
    downstream no longer holds it: without that, `call_tool` re-entry
    (`run_middleware=False`) would see the argument again, and the tool body
    would receive a keyword its signature does not declare.

    The excluded tools REFUSE rather than ignore: a call that names a graph on
    a tool that does not target graphs is under-specified in the other
    direction, and quietly dropping the argument is how a caller concludes
    "that is the graph I asked for" about a workspace-wide operation.
    """
    if not isinstance(arguments, dict):
        return None
    nested_ref = None
    has_nested = False
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        inner = arguments.get("arguments")
        if isinstance(inner, dict) and "graph" in inner:
            nested_ref = inner.pop("graph")
            has_nested = True
    has_top = "graph" in arguments
    top_ref = arguments.pop("graph") if has_top else None
    if not has_top and not has_nested:
        return None
    if has_top and has_nested and top_ref != nested_ref:
        raise ToolError(
            f"`{name}` received conflicting graph targets: top-level "
            f"{top_ref!r} and arguments.graph {nested_ref!r}. Pass one graph.")
    ref = top_ref if has_top else nested_ref
    check_name = name
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        if isinstance(arguments.get("name"), str):
            check_name = arguments["name"].strip()
        else:
            _inner = arguments.get("arguments")
            if isinstance(_inner, dict) and isinstance(_inner.get("name"), str):
                check_name = _inner["name"].strip()
    if check_name in _mcp_auth.GRAPH_ARGUMENT_EXCLUDED:
        raise ToolError(
            f"`{check_name}` does not take a `graph` argument — it targets the "
            "workspace or names its graph explicitly. Remove the argument.")
    return ref


# ── #10084: DEFAULT-GRAPH-WITH-DISCLOSURE ─────────────────────────────
#
# The owner ruling on #10084 (2026-11-02) is **default-graph-with-disclosure**:
# a write that names no `graph` RESOLVES to the workspace default graph — and
# that resolution is DISCLOSED to the caller instead of happening silently.
#
# Why the disclosure is the load-bearing half, in the ruling's own terms. The
# #9340 decision made the graph a tool argument so the target is visible at the
# call site (#9340); on the ChatGPT venue a write that CARRIES the argument is
# refused by the host, so the only form that arrives there is the OMITTED one —
# which lands on the default graph with nothing in the result to say so. That is
# the pre-#9340 defect reappearing on one venue, and the ruling accepts the
# resolution while refusing its SILENCE: the write result must name the graph it
# landed in. This is the same failure #9340 names ("a write whose target graph is
# invisible to the caller"), and the surface principle it rests on — "anything
# that changes what happens to the caller's data must be legible at the call
# site" (`docs/product/vision-mcp-sdk-surface.md`).
#
# ⛔ NOT a surface change, and it must stay that way: no tool is added, removed
# or renamed, no parameter or SDK method is touched, and the RESOLVED behaviour
# is unchanged — omission already resolved to the workspace default before this
# code existed. What changes is that the resolution is now reported. The
# disclosure rides the two channels `_warn_retired_result` already established
# for exactly this shape (see that function): an extra `TextContent` appended
# LAST, so the tool's own payload stays `content[0]` and `structured_content` is
# byte-identical. The reason is NOT that a merged field would break a schema —
# measured, it would not: the one write tool carrying `x-fastmcp-wrap-result`
# (`tortoise_delete_entity`, `result: object | boolean`) declares no
# envelope-level `additionalProperties: false`, so `{"result": …, "graph": …}`
# validates. The reason is that `structured_content` is the tool's OWN answer: a
# caller unwraps `result`, and adding a sibling key changes data the tool
# declared and every consumer would have to learn. Appending leaves both
# existing channels untouched BY CONSTRUCTION, needing no schema property to be
# false for that to hold. (#8482 is about a failure delivered in the SUCCESS
# channel — the `result` VALUE's type — not about extra keys.)
_GRAPH_DISCLOSURE_KEY = "graph_resolution"

#: The #9494 staleness stamp on a tool reply's ``_meta``. The value is
#: ``code_freshness.stamp()`` — the SAME shape ``tortoise_health`` serves under
#: ``server_code`` (both are ``check()``'s dict), deliberately: one stamp, two
#: doors, so a reader never has to learn a second vocabulary to ask "is this
#: process serving the repo?". The difference between the two doors is CADENCE,
#: not shape: health measures on demand, this door republishes at most once per
#: ``code_freshness.STAMP_TTL_S`` because it is charged to every reply.
#:
#: ⛔ AN ABSENT KEY IS NOT "FRESH" — it means the process predates this
#: measurement (or could not make one). Serving ``{stale: false}`` on a clean
#: process is what makes that distinction readable; the fleet's rule is that an
#: absence is not a verdict.
_SERVER_CODE_META_KEY = "server_code"


#: The own-graph selector names, for the seams that must not disclose over a
#: write that names its own target (`#9340`). Used by
#: `tests/test_10084_graph_disclosure.py` to derive that invariant from the
#: served tool signatures instead of trusting a hand-kept list.
GRAPH_SELECTOR_PARAMS = frozenset({"graph_id", "graph_name", "namespace"})


def _graph_disclosure(graph_ref: str | None,
                      *, preview: bool = False,
                      takes_no_argument: bool = False,
                      resolved_plan: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What graph THIS dispatch targets, for a write that named none (#10084).

    Read at the seam, from the scope the CREDENTIAL resolution already applied:

    * **no hosted workspace** — `_current_org_id` unset (stdio), OR set to
      `SELFHOST_ORG_ID` by `TransportModeMiddleware` on the self-host daemon
      (`auth_mode in static|none`). Those two are ONE lane for this purpose and
      the predicate here is the RESOLVER's own: `plan_graph_target` refuses every
      named `graph` on `org_id in (None, SELFHOST_ORG_ID)` **except the
      `"default"` no-op**, which it accepts there by design (`mcp_auth.py:515-538`,
      #9340 review P2) — so this arm must not name `"default"` as the write's
      target, and must not tell that caller to send a graph the lane would refuse.
      `_get_org_sdk` opens `namespace='selfhost'` (`org_selfhost`, else the URI's
      graph) — never an id spelled `"default"`, so this arm reports
      `server-configured` with NO id rather than inventing one.
    * `_current_graph_id` is None for an org-wide credential (OAuth, a workspace
      key, session) — `mcp_auth._get_org_sdk` then opens `namespace=<org>`,
      i.e. the workspace DEFAULT graph, whose id the readers spell `"default"`
      (`mcp_auth._DEFAULT_GRAPH_ID`) and which `graph="default"` names as a
      no-op. That is the case this feature exists for.
    * `_current_graph_id` is SET for a graph-BOUND key, and omission opens that
      key's OWN graph — never the workspace default (`mcp_auth._get_org_sdk`,
      the `gid and ns` branch). Disclosing "default" here would be a lie, so the
      two arms are reported as the different facts they are.

    A CALLER-NAMED graph is reported AS GIVEN — never canonicalised: the resolver
    accepts an id, a `stable_id`, a namespace or a name (`resolve_graph_target`),
    and the resolved plan lives inside the DISPATCH task (`_scoped_dispatch`,
    #9762), so its ContextVar is not readable from this one (#9762 confinement is
    also what stops the omitted arm inheriting a previous call's graph). The
    value is therefore the ACCEPTED REF, which is what the caller can check its
    own request against.

    `omitted` means **the CALLER named no graph** — never "the default graph was
    used". Those are different facts and only `source` separates them: a
    graph-bound credential's omission lands on that key's OWN graph, so a field
    reading "defaulted" would say the exact opposite of the arm it sits on and
    hand a connector the wrong-graph conclusion this feature exists to remove.

    `preview` never changes WHAT is disclosed, only whether the reply may say the
    write happened (see `_graph_disclosure_message`).

    `takes_no_argument` marks the EXCLUDED writers that write the workspace
    DEFAULT graph (`GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET`) — a
    workspace-level write for which `graph` is not a parameter at all. The
    resolution is the same fact, but the prose must not offer `graph` as a way
    to re-target a call that refuses it — in EVERY arm, including
    `server-configured`, where "this write named no `graph`" is the false
    implication that one could have been named (review P3).

    ⛔ `graph="default"` takes the OMITTED arm, not the named one. It is the
    resolver's own no-op — `plan_graph_target` short-circuits it ahead of the
    no-workspace and reachability refusals (`mcp_auth.py`, the
    `_is_default_graph_ref(ref)` branch). It is NOT lookup-free for a
    graph-BOUND credential on a hosted org: that branch reads the workspace's
    reachable rows to confirm the bound graph IS the default (#16890), which
    `_resolve_graph_argument` offloads and bounds — so it still resolves to
    exactly what omission resolves to, and the sibling sentence in
    `_MCP_INSTRUCTIONS` says so ("An explicit `graph=\"default\"`
    targets the same graph as omitting it"). Echoing the caller's spelling as the
    TARGET would name a graph id that does not exist on the no-workspace lanes
    (where `_get_org_sdk` opens `namespace='selfhost'` / the URI's graph) and
    would give the two equivalent forms opposite disclosures — which is the one
    thing this feature exists to prevent. Only `requested`/`omitted` differ, so a
    caller still sees what it sent.
    """
    named = graph_ref is not None
    if named and not isinstance(graph_ref, str):
        return None
    if named and not _mcp_auth._is_default_graph_ref(graph_ref):
        info = {"graph": graph_ref, "requested": graph_ref,
                "omitted": False, "source": "argument"}
    else:
        org = _mcp_auth._current_org_id.get()
        if not org or org == _mcp_auth.SELFHOST_ORG_ID:
            info = {"graph": None, "requested": None,
                    "omitted": True, "source": "server-configured"}
        elif isinstance(resolved_plan, dict) and not takes_no_argument:
            # #17583/#17317: a restricted credential whose omitted `graph`
            # auto-resolved via `plan_graph_target` inside `_scoped_dispatch`
            # landed on `resolved_plan`, NOT the caller context's default/bound
            # graph. Report the actual resolved target.
            plan_kind = resolved_plan.get("kind") or ""
            if plan_kind == _mcp_auth._DEFAULT_GRAPH_ID:
                info = {
                    "graph": _mcp_auth._DEFAULT_GRAPH_ID,
                    "requested": None, "omitted": True,
                    "source": "workspace-default",
                }
            else:
                target_graph = (
                    resolved_plan.get("graph_id")
                    or _mcp_auth._row_real_id(resolved_plan)
                )
                info = {
                    "graph": target_graph,
                    "requested": None, "omitted": True,
                    "source": "credential-scope",
                }
        else:
            bound = _mcp_auth._current_graph_id.get()
            bound_is_default = (
                not bound
                or bound == _mcp_auth._DEFAULT_GRAPH_ID
                or bool(_mcp_auth._current_graph_is_default.get())
            )
            info = {
                "graph": (_mcp_auth._DEFAULT_GRAPH_ID
                          if bound_is_default else bound),
                "requested": None, "omitted": True,
                # Classified by WHERE IT LANDS: a credential bound by real
                # stable_id to the kind='default' graph lands on the workspace
                # default and is disclosed as such (#10084/#17295), not as a
                # contradictory "its own graph — not the workspace default".
                "source": ("workspace-default"
                           if bound_is_default else "credential-graph"),
            }
        if named:
            # Same resolution, stated as NAMED: the caller did send the argument,
            # so `omitted` stays False and `requested` echoes it.
            info["requested"], info["omitted"] = graph_ref, False
    if preview:
        # A preview's write has not happened. Recorded as its own fact so a
        # consumer (and the prose below) cannot read a preview as a completed
        # write.
        info["preview"] = True
    if takes_no_argument:
        # This tool does not ADVERTISE `graph` at all (it is in
        # `GRAPH_ARGUMENT_EXCLUDED`), so `requested` can only ever be None and
        # the prose must not suggest passing one.
        info["excluded"] = True
    return info


def _graph_disclosure_message(info: dict[str, Any]) -> str:
    """The one sentence a caller (and the model) reads about the resolution.

    It states the FACT and never an OMIT instruction: it may tell the model to
    SEND `graph` (half 1's ruled instruction, which is the whole point of the
    anti-bypass clause) and it must never tell it to drop the argument —
    `tortoise_list_graphs()` returns flat names with no `is_default`, so an "omit
    it" rule makes a model in a two-graph workspace guess, and the guess it
    rewards is the default graph (#10504's re-brief removed exactly that
    imperative from `GRAPH_ARGUMENT_DESCRIPTION`).

    The tense is the CALL's target, not a completed write, on purpose: seven
    served write tools take `dry_run` and `tortoise_delete`'s default FIRST call
    changes nothing (`confirmation is None`), so "it landed in" would tell an
    agent a preview had executed. Where the call says it was a preview, the
    sentence says so too.
    """
    graph = info["graph"]
    source = info["source"]
    requested = info.get("requested")
    preview = " Nothing was written: this call was a preview (dry run)." \
        if info.get("preview") else ""
    # `graph="default"` is the resolver's no-op, so it is DISCLOSED as the arm it
    # actually resolves to — but the prose must not claim the caller named no
    # graph when it did.
    named_default = (f"`graph={requested!r}` (the same target as omitting it)"
                     if requested is not None else None)
    if source == "server-configured":
        if info.get("excluded"):
            # Same requirement as the workspace arm below: the prose must not
            # offer `graph` on a tool that REFUSES it (`_take_graph_argument`
            # raises). "this write named no `graph`" is the wrong sentence here
            # — it implies one COULD have been named (review P3).
            return (
                "Graph disclosure: this write takes no `graph` argument, and "
                "this transport has no workspace — so its target is the graph "
                "this server is configured with." + preview)
        if named_default:
            return (
                f"Graph disclosure: this write named {named_default}, and this "
                "transport has no workspace — so its target is the graph this "
                "server is configured with." + preview)
        return (
            "Graph disclosure: this write named no `graph`, and this transport "
            "has no workspace — so its target is the graph this server is "
            "configured with." + preview)
    if source == "workspace-default":
        if info.get("excluded"):
            return (
                "Graph disclosure: this workspace-level write takes no `graph` "
                f"argument, so its target is this workspace's default graph "
                f"({graph!r})." + preview)
        if named_default:
            return (
                f"Graph disclosure: this write named {named_default}, so its "
                f"target is this workspace's default graph ({graph!r})." + preview)
        return (
            f"Graph disclosure: this write named no `graph`, so its target is "
            f"this workspace's default graph ({graph!r}). If another graph was "
            f"meant, pass `graph` with that graph's id or name." + preview)
    if source == "credential-graph":
        if named_default:
            return (
                f"Graph disclosure: this write named {named_default}, so its "
                f"target is this credential's own graph ({graph!r}) — not the "
                f"workspace default." + preview)
        return (
            f"Graph disclosure: this write named no `graph`, so its target is "
            f"this credential's own graph ({graph!r}) — not the workspace "
            f"default. A graph-bound credential cannot be re-targeted." + preview)
    if source == "credential-scope":
        if named_default:
            return (
                f"Graph disclosure: this write named {named_default}, so its "
                f"target is the sole graph permitted by this credential's "
                f"scope ({graph!r}) — not the workspace default." + preview)
        return (
            f"Graph disclosure: this write named no `graph`, so its target is "
            f"the sole graph permitted by this credential's scope ({graph!r}) "
            f"— not the workspace default." + preview)
    return (f"Graph disclosure: this write's target is the graph you named "
            f"({graph!r})." + preview)


def _payload_says_preview(result: Any) -> bool:
    """Whether the tool's own payload declares the call a preview (#10084).

    The marker already exists: `tortoise_delete`'s unconfirmed first call and
    every `dry_run` tool return `dry_run: True` in the receipt — including the
    `confirmation is None` path, which sets no `dry_run` ARGUMENT at all. Reading
    the receipt is therefore the only way that call is labelled correctly, and it
    is the same marker the design already standardises on.

    ⛔ NEVER call this without the declared-set gate in :func:`_is_preview`: a
    tool's payload can contain the caller's own `props`, and `dry_run` is not a
    server-managed prop, so `props={"dry_run": True}` on
    `tortoise_create_point` comes back in the node it just created. This is the
    #3926 / #8135 class already fixed once in this file ("a SUCCESSFUL write may
    carry a user prop literally named `error` … key presence cannot
    distinguish"), and reading the marker ungated would let a caller forge
    "Nothing was written" over an executed write.
    """
    payload = getattr(result, "structured_content", None)
    if not isinstance(payload, dict):
        return False
    inner = payload.get("result")
    for candidate in (payload, inner if isinstance(inner, dict) else None):
        if isinstance(candidate, dict) and candidate.get("dry_run") is True:
            return True
    return False


def _is_preview(name: str, arguments: dict[str, Any] | None, result: Any) -> bool:
    """Whether this dispatch wrote nothing — the two shapes that mean it (#10084).

    ⛔ GATED ON `_dry_run_tool_names()` FIRST, for both halves. A tool that does
    not DECLARE `dry_run` cannot be a preview, and that is a correctness
    requirement rather than tidiness: its payload may echo the caller's own
    `props`, so an ungated receipt read lets a caller forge the marker. Measured
    before the gate existed — `tortoise_create_point` with `props={"dry_run":
    True}` created the point and the reply said "Nothing was written: this call
    was a preview". The declared set is exactly the set of write handlers that
    emit a `dry_run` key (measured: set difference is empty), so gating loses no
    real preview.

    * the `dry_run` ARGUMENT, read with `is True` and NOT `bool(...)`: `arguments`
      is the raw PRE-validation dict (the same trap the metering path at
      `maybe_record_mcp_read` documents, #4057), so `{"dry_run": "false"}` — a
      string the handler coerces to `False` — would otherwise be reported as a
      preview while a REAL write ran. A disclosure that says "nothing was
      written" over an executed write is the worst possible failure of this
      feature, so the truthiness coercion is deliberately not used.
    * the tool's own receipt marker (`_payload_says_preview`), which is the only
      way an unconfirmed `tortoise_delete` — no `dry_run` argument at all,
      nothing written — is labelled correctly.
    """
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        inner_name = (arguments or {}).get("name") if isinstance(arguments, dict) else None
        inner_args = (arguments or {}).get("arguments") if isinstance(arguments, dict) else None
        if isinstance(inner_name, str) and inner_name not in (
                "tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
            return _is_preview(inner_name, inner_args, result)
        return False
    if name not in _dry_run_tool_names():
        return False
    return ((isinstance(arguments, dict)
             and arguments.get("dry_run") is True)
            or _payload_says_preview(result))


def _excluded_writer_writes_the_default_graph(
        name: str, arguments: dict[str, Any] | None) -> bool:
    """Whether an EXCLUDED tool still writes the workspace DEFAULT graph (#10084).

    `GRAPH_ARGUMENT_EXCLUDED` answers "does this tool take the routing
    argument?" — NOT "does it touch a graph". The seam used to read the second
    answer out of the first, and that is false for
    `GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET`: `tortoise_onboarding_github_index`
    and `tortoise_manage_sources` each write graph data into the org's DEFAULT
    graph, and each REJECTS a graph-bound key
    (`_reject_graph_bound_mcp_org_surface`), so `workspace-default` is the only
    arm they can be on. Leaving them undisclosed left the #10084 defect in place
    on every tool except the one the issue measured (review P2).

    (#4282 Phase 3.2 removed `tortoise_onboarding_demo_create` and
    `tortoise_onboarding_seed` from that frozenset along with the tools
    themselves, and #11609 batch 1 archived `tortoise_pack_install` — the third
    member then — so both are no longer members here.)

    `configure_workspace_source` is CONDITIONAL on its own ARGUMENTS (recording,
    and GitHub enable), because only those branches write graph data.
    """
    if name not in _mcp_auth.GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET:
        return False
    if name == "tortoise_manage_sources":
        return _manage_sources_call_indexes_into_the_default_graph(arguments)
    if name == "configure_workspace_source":
        args = arguments if isinstance(arguments, dict) else {}
        src = str(args.get("source") or "github").strip().lower()
        action = str(args.get("action") or "list").strip().lower()
        recording = args.get("recording")
        if (src in ("recording", "graph_set_recording")
                or action == "set_recording" or recording is not None):
            return not bool(args.get("graph_id"))
        if src in ("github", "github_issues", "github_documents"):
            return action == "enable"
        return False
    return True


def _manage_sources_call_indexes_into_the_default_graph(
        arguments: dict[str, Any] | None) -> bool:
    """Whether THIS `tortoise_manage_sources` call writes graph DATA (#10084).

    `GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET`'s criterion is *"an excluded WRITE
    tool whose handler body writes GRAPH DATA into the org default graph"*, and
    exactly one branch of `tortoise_manage_sources` does:

    * **`enable` on a GitHub source** — `_set_source_state` takes the
      `spec["connection"] == "github"` arm, starts that source's index job and
      spawns `_run_indexing` / `_run_docs_indexing`, which walk the repo and
      project entities/events into the org's default graph. THIS is the call the
      registry rationale names.
    * **everything else writes a CONTROL-PLANE flag only** — `disable` on either
      GitHub source, and both `agent_sessions` directions, reach nothing but
      `_update_onboarding_state(...)` with an `_ALLOWED_STATE_KEYS` key
      (`issues_enabled` / `docs_enabled` / `session_recording` /
      `capture_revised`), whose routing leg is the org's onboarding `jsonb`
      (`hosted_api._update_onboarding_state`; the graph leg is reached only by
      the FLOW/step-edge arm). `agent_sessions` is *literally the same write*
      `tortoise_onboarding_session_recording` makes — and that tool is kept
      SILENT by `GRAPH_ARGUMENT_EXCLUDED` for "flips a control-plane flag".
      Disclosing a graph for one spelling and not the other is a
      self-contradiction in a SERVED sentence, and it asserts a target the call
      never had — the wrong-graph claim this feature exists to remove.

    So the gate is the PAIR: `action == "enable"` AND a GitHub source. The
    `connection` marker is read from `_SOURCE_ROSTER` rather than a hand-kept
    source list, so a source added there cannot silently acquire a graph
    disclosure. An `agent_sessions` enable and a `disable` get NO disclosure
    (review P2) — the round-12 seam disclosed them and said "its target is this
    workspace's default graph" over a config toggle.

    A malformed pair (`source` absent/unknown, or a non-`enable` action) returns
    False here; those calls answer `_SafeError` and never reach the seam's
    `status == "ok"` gate anyway.
    """
    args = arguments or {}
    action = str(args.get("action") or "").strip().lower()
    if action != "enable":
        return False
    source = str(args.get("source") or "").strip().lower()
    spec = _SOURCE_ROSTER.get(source)
    return bool(spec) and spec.get("connection") == "github"


def _disclose_server_code(result: Any) -> Any:
    """Attach the #9494 staleness stamp to a successful reply's ``_meta``.

    WHY THIS ARM EXISTS AT ALL. `tortoise_health` has carried `server_code` since
    #9538, and `_safe` answers a symbol-shaped failure on a measured-stale process
    with the drift + the restart. Both are pull/symptom paths: an agent that never
    calls health and never hits the `ImportError` learns nothing, so a read-path
    fix stays invisible for the whole life of its session (#8483) — and the
    failure it will eventually meet reads as a code defect (#8719). This is the
    third and only push path: every answer the server gives states what code it
    gave it from.

    ``_meta`` and NOT a content block. #10084 appends a text block because its
    disclosure changes what the caller should BELIEVE about their data; this one
    is a property of the transport process, and appending prose to every answer
    would (a) change every payload's ``content[0]`` contract that the CLI, the
    HTTP helpers and the CRM bridge parse, and (b) spend the caller's context on a
    fact that is almost always ``stale: false``. A client that cares branches on
    ``meta.tortoise.server_code``; a client that does not sees no change.

    Error results are left UNTOUCHED, and that is not a gap: a refusal is not
    being served stale DATA, and `_safe`'s stale branch already puts the drift and
    the restart in the message the caller reads. It also keeps the wait-bound
    refusal's ``meta`` contract exact (``{tortoise_wait_bound: True}``), which
    four suites assert as an equality.

    ``code_freshness.stamp()`` AND NOT ``check()`` — this door is paid on EVERY
    successful dispatch, and ``check()`` sweeps every tracked file (~0.55 ms for
    80 tracked modules on a laptop, about half of it the ``sys.modules`` walk).
    Measured on CI, that per-call sweep is not a rounding error: it took the two
    standing fast-path budgets over their limit — the telemetry wrapper's
    incremental median (budget **0.5 ms**, measured **1.695 ms**,
    ``tests/test_mcp_telemetry.py::TestOverhead::
    test_instrumentation_cost_is_bounded_relative_to_the_seam``) and the
    wait-bound seam's (budget **1.5 ms**, measured **3.353 ms**,
    ``tests/test_transport_wait_bound.py::
    test_mcp_wait_bound_fast_path_overhead_is_bounded``).

    ``stamp()`` is the SAME measurement and the SAME dict, revalidated off the
    event loop at most once per ``code_freshness.STAMP_TTL_S`` (1 s), so the
    stamp a caller reads is at most ``STAMP_TTL_S`` old in the common
    fast-sweep case and up to one sweep duration older in the transient where
    the worker re-reads a drifted module (stale-while-revalidate — see
    ``code_freshness.stamp``), and a cold call serves a stat-only report while
    the worker establishes the digests. The sweep runs once a second instead of
    once a call, and the loop is never blocked. That lag is invisible for what
    is being reported — a module file changes when a human or git touches the
    tree, not between adjacent tool calls — while a per-call sweep is a tax on
    the whole surface. ``check()`` itself stays EXACT, which is what the pull doors
    (``tortoise_health``, ``serve_health``) and the freshness tests use: the
    cadence is the hot path's, not the measurement's.

    ⛔ ``model_copy`` AND NOT ``ToolResult(...)`` — the construction call REBUILDS the
    payload through pydantic, which is both a cost and a hazard (review finding,
    both reproduced before fixing):

    * cost — on a 270 KB ``structured_content`` the rebuild measured **2.0 ms** per
      dispatch, on the event loop, versus **0.007 ms** for ``model_copy``. #10084
      gets away with the rebuild because it stamps WRITES only; this one rides
      EVERY successful call, so the difference is a per-call tax on the whole
      surface rather than on one tool class.
    * hazard — rebuilding as the base class drops a subclass:
      ``InputRequiredToolResult`` (SEP-2322 ``input_required``) would silently become
      a plain ``ToolResult``. ``model_copy`` preserves the class and the
      ``structured_content`` object identity.
    """
    if not isinstance(result, ToolResult) or getattr(result, "is_error", False):
        return result
    try:
        stamp = _code_freshness.stamp()
    except Exception:  # never turn a measurement bug into a failed tool call
        _log.debug("code_freshness.stamp failed at the MCP seam", exc_info=True)
        return result
    meta = dict(getattr(result, "meta", None) or {})
    tortoise_meta = meta.get("tortoise")
    meta["tortoise"] = {
        **(tortoise_meta if isinstance(tortoise_meta, dict) else {}),
        _SERVER_CODE_META_KEY: stamp,
    }
    try:
        return result.model_copy(update={"meta": meta})
    except Exception:  # a result shape we cannot copy: omit the stamp, never fail
        _log.debug("could not stamp server_code onto %r", type(result).__name__,
                   exc_info=True)
        return result


def _disclose_graph_resolution(result: Any, name: str,
                               graph_ref: str | None,
                               arguments: dict[str, Any] | None = None,
                               resolved_plan: dict[str, Any] | None = None) -> Any:
    """Attach the #10084 disclosure to a successful WRITE's result.

    Writes only: a read's target is not a change to the caller's data.
    `WRITE_TOOL_NAMES` is the registry's DERIVED write set
    (`risk in write|destructive|admin`), so neither side can drift from the
    surface.

    Of the `GRAPH_ARGUMENT_EXCLUDED` tools — the registry's declaration that a
    tool "targets the WORKSPACE or names its graph explicitly" — two groups are
    now separated, because "takes no routing argument" does not mean "touches no
    graph":

    * **writes NO graph** (`tortoise_onboarding_session_recording` flips a
      control-plane flag — it was joined by `tortoise_org_create` until #11609
      lane P12 archived that door): SKIPPED.
      Naming the credential's graph on them would assert a target the call never
      had — the wrong-graph claim this issue exists to remove, emitted by us.
    * **writes the workspace DEFAULT graph**
      (`GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET`): DISCLOSED, as
      `workspace-default` with the "takes no `graph` argument" wording — see
      `_excluded_writer_writes_the_default_graph`.

    ⚠️ One member of the write set is skipped on a CONDITION the registry states
    and this seam cannot improve on: `tortoise_graph_set_recording` takes its own
    `graph_id` **when given**, and with it omitted resolves to
    `_current_graph_id.get() or "default"` — the same silent default this issue
    is about. It is skipped here because the tool's own PAYLOAD already returns
    `{graph_id, recording}`, i.e. the caller is told the resolved target by the
    tool itself; a second statement here could only disagree with it. Disclosing
    for it would mean re-deriving a target this seam does not own.

    It leaves an `is_error` result and a non-`ToolResult` UNTOUCHED (the same
    object, by identity). For a `_safe`-answered failure TWO guards now cover it,
    and the ORDER matters when you are deciding what may be deleted:

    * since #11153 such a failure IS an `is_error` result, so this function's own
      check below would return it untouched — belt-and-braces;
    * but this function is never ENTERED for one: the caller gate
      `if status == "ok":` in `_wrapped_call_tool` is false first, because the
      payload was already classified `exec_error`/`safe_error` a few lines above
      (measured: wrapping this call in a recorder and driving a refused write
      through the seam records ZERO invocations).

    So the seam gate is the guard that RUNS and this check is the second layer —
    and that in turn is why `test_a_safe_answered_failure_is_not_disclosed` no
    longer kills the mutant that deletes the seam gate: with the gate replaced by
    `if True:`, this check still returns early. State that plainly rather than
    letting the test read as a non-vacuity proof it is not.
    """
    if (name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool")
            and isinstance(arguments, dict)
            and isinstance(arguments.get("name"), str)):
        _inner = arguments.get("name")
        _inner_args = arguments.get("arguments")
        name = _inner
        arguments = _inner_args if isinstance(_inner_args, dict) else None
    if name not in WRITE_TOOL_NAMES:
        return result
    excluded = name in _mcp_auth.GRAPH_ARGUMENT_EXCLUDED
    if excluded and not _excluded_writer_writes_the_default_graph(name, arguments):
        return result
    if not isinstance(result, ToolResult) or getattr(result, "is_error", False):
        return result
    info = _graph_disclosure(graph_ref,
                             preview=_is_preview(name, arguments, result),
                             takes_no_argument=excluded,
                             resolved_plan=resolved_plan)
    if info is None:
        return result
    if not getattr(result, "content", None):
        # No payload block to keep at `content[0]`: appending here would make the
        # DISCLOSURE the payload slot, and every consumer that reads `content[0]`
        # (the CLI, `test_mcp_client.py`, the HTTP/self-host helpers, the CRM
        # bridge) would parse prose as the answer. No served write handler
        # returns an empty payload today — this is the guard that keeps that
        # true when one does.
        return result
    from mcp.types import TextContent

    meta = dict(getattr(result, "meta", None) or {})
    tortoise_meta = meta.get("tortoise")
    meta["tortoise"] = {
        **(tortoise_meta if isinstance(tortoise_meta, dict) else {}),
        _GRAPH_DISCLOSURE_KEY: info,
    }
    return ToolResult(
        content=[*list(getattr(result, "content", None) or []),
                 TextContent(type="text", text=_graph_disclosure_message(info))],
        structured_content=getattr(result, "structured_content", None),
        meta=meta,
        is_error=False,
    )


#: #9762: the slice of the transport's residual budget the graph lookup must
#: leave on the clock, so its own refusal wins the race against the seam's
#: generic one deterministically (both deadlines are otherwise the same absolute
#: instant, and the seam's timer is armed first). Proportional to the residual,
#: capped so a long budget does not hand the lookup a materially shorter one.
#: THE TRADE: a lookup that would have finished inside this last slice is
#: refused instead of served, which is why ``_resolve_graph_argument`` gives that
#: refusal its OWN self-contained message — reusing the shared budget-breach
#: prefix there would claim an exceeded budget and "the work may still complete
#: on the server" for a call that never ran.
_GRAPH_LOOKUP_MARGIN_FRACTION = 0.05
_GRAPH_LOOKUP_MARGIN_CAP_S = 0.015


async def _resolve_graph_argument(ref: str | None,
                                  stack: contextlib.ExitStack) -> None:
    """Resolve a stripped `graph` OFF the event loop, then scope the dispatch.

    `plan_graph_target` reads the reachable graph set (a control-plane query —
    up to three synchronous PostgREST round trips), so it rides
    the bounded auth control-plane pool (`monitoring.control_plane_worker`,
    #16416 — never the loop's shared default executor, which slow reads can
    saturate); `confine_context` copies the caller's ContextVars onto the pool
    thread, so the plan is applied back here with `use_graph_target`.

    A selected CUSTOM graph also installs the RECORD tenant for the rest of the
    DISPATCH (`record_tenant_for_graph`), entered on the caller's `stack` so it
    exits with the dispatch. Without it an armed record write under an org-wide
    (OAuth) credential — the connection this feature exists for — would be
    refused `no_tenant`, or, under a declared single-tenant env pair, filed
    under a DIFFERENT graph than the data went to.

    #9762: the stack is the DISPATCH TASK's (see `_scoped_dispatch`), so both
    the ContextVars this applies and the record tenant it installs are confined
    to the task that is being scoped — and are closed when that task finishes,
    even if the caller has already stopped waiting.
    """
    if ref is None and not bool(getattr(
            _mcp_auth.current_effective_policy(), "is_restricted", False)):
        return
    # The read is BOUNDED by the same transport budget the dispatch itself
    # spends (#3834): a degraded control plane must produce a legible, retryable
    # refusal instead of silently consuming the caller's whole budget and then
    # having the dispatch abandoned mid-write (a retry would duplicate it). On
    # stdio there is no transport arrival, so the full bound applies — the same
    # rule `_await_under_mcp_wait_bound` uses.
    arrival = _wait_bound_arrival()
    remaining = (float(_mcp_auth._TRANSPORT_WAIT_BOUND_S) if arrival is None else max(
        0.0, _mcp_auth._TRANSPORT_WAIT_BOUND_S - (_time.monotonic() - arrival)))
    # #9762: the lookup's deadline is strictly EARLIER than the dispatch's, by a
    # small share of what is left. Both are armed from the same absolute
    # deadline (``arrival + bound``) while the seam's timer is created first —
    # before this task's first step — so with EQUAL deadlines the seam takes the
    # race, abandons this lookup and returns the GENERIC wait-bound refusal.
    # Measured on the equal-deadline code with a degraded control plane (lookup
    # length ≈ the whole residual): 3 of 4 runs recorded ``timeout/wait_bound``
    # and 1 the graph refusal — one failure class, two different rows in the
    # series this issue is about, and the actionable message usually lost. The
    # race is not reliably decided either way at equal deadlines (another
    # measurement saw 5/5 seam-wins), so a margin is what makes it deterministic
    # rather than lucky.
    #
    # THE TRADE, stated because it is real: a lookup that WOULD have finished
    # inside this last slice is refused instead of served. The slice is bounded
    # (≤15 ms, 5% of the residual) and the refusal it produces says only that the
    # lookup did not finish in the time left — never that the request's budget was
    # exceeded, which in that band would be false.
    margin = min(_GRAPH_LOOKUP_MARGIN_CAP_S, remaining * _GRAPH_LOOKUP_MARGIN_FRACTION)
    lookup_budget = max(0.0, remaining - margin)
    # `asyncio.timeout`, NOT `wait_for`: `wait_for` raises `TimeoutError` for
    # BOTH its own deadline and any builtin `TimeoutError` (`socket.timeout` IS
    # `TimeoutError` on 3.12) escaping the lookup — a control-plane read that
    # times out would be reported as a breach of OUR budget, discarding the
    # real cause. `cm.expired()` is the only thing that distinguishes them (the
    # same conflation `_await_under_mcp_wait_bound` guards for handler bodies).
    budget = None
    try:
        # #16416: submit to the bounded AUTH control-plane pool, NOT
        # `asyncio.to_thread` — the default executor is shared with the whole
        # request population, so slow reads (e.g. in-process embed encodes in
        # `volunteer_context`) park all 8 threads and starve this lookup past
        # its margin, turning setup into a spurious refusal. The pool thread
        # runs under a copy of the caller's ContextVars (`confine_context`),
        # and the bound above still abandons only the await on expiry.
        async with asyncio.timeout(lookup_budget) as budget:
            _writes_plan = bool(_RESOLVE_GRAPH_WRITES.get())
            _delete_plan = bool(_RESOLVE_GRAPH_DELETE.get())
            _plan_fut = monitoring.control_plane_worker("auth").submit(
                monitoring.confine_context(
                    (lambda: _mcp_auth.plan_graph_target(
                        ref, writes=True, delete=_delete_plan))
                    if (_writes_plan or _delete_plan) else
                    (lambda: _mcp_auth.plan_graph_target(ref))))
            plan = await asyncio.wrap_future(_plan_fut)
    except monitoring._WorkerBacklogFull:
        # The bounded auth pool refused the submission (saturated backlog):
        # nothing ran, so the call was not executed. Reuse a REGISTERED
        # graph-lookup refusal (listed in `mcp_auth.REFUSAL_PROSE_MESSAGES`)
        # so `mcp_client.refusal_message` keeps this a designed retryable
        # refusal rather than classifying brand-new prose as a server crash;
        # the message says POOL SATURATION, not a budget breach (the lookup
        # was never submitted, so no time budget was exceeded).
        raise ToolError(
            f"{_mcp_auth._REFUSAL_GRAPH_LOOKUP_POOL_SATURATED_MESSAGE}"
            f"Retry after {_mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S}s."
        ) from None
    except TimeoutError:
        if budget is None or not budget.expired():
            # Raised INSIDE the lookup, not by this deadline: re-raise so the
            # caller sees the real failure instead of a bogus "retry after Ns".
            raise
        if margin > 0:
            # The margin cut this lookup while the request still had time on the
            # clock, so the shared budget-breach wording below ("…was exceeded…
            # the work may still complete on the server") is FALSE here on both
            # counts: the budget was not exceeded, and nothing was executed —
            # the dispatch is never created. Hence a self-contained message
            # rather than that prefix with a different parenthetical.
            raise ToolError(
                f"{_mcp_auth._REFUSAL_GRAPH_LOOKUP_MARGIN_MESSAGE}"
                f"Retry after {_mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S}s."
            ) from None
        # No time left at all (the transport had already spent the bound): keep
        # #9340's shipped wording — that IS the vocabulary callers and tests
        # already read for this refusal. Its "the work may still complete on the
        # server" clause is not true of THIS arm (the lookup raises before the
        # tool is ever called), but the arm does not reach a caller through the
        # wrapper: at `remaining == 0` the seam's own deadline wins the race, so
        # this message is read by direct `_resolve_graph_argument` callers (and
        # the pin below). A future ordering change that surfaces it would need
        # the same self-contained treatment the margin arm got.
        raise ToolError(
            f"{_mcp_auth._TRANSPORT_WAIT_BOUND_MESSAGE} (The graph lookup "
            f"exceeded the wait budget.) Retry after "
            f"{_mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S}s.") from None
    except _mcp_auth.GraphTargetError as exc:
        # ToolError → an is_error tool result carrying the actionable message
        # (naming the graphs the caller CAN reach), the same shape the budget
        # refusal above uses. The CAUSE is kept deliberately (`from exc`, not
        # `from None`): `_classify_mcp_call_error` unwraps it to
        # `GraphTargetError` and records the refusal as an ARGUMENT error
        # (`validation_error / invalid_graph`) instead of an un-coded
        # `exec_error / ToolError` no series can count.
        raise ToolError(str(exc)) from exc
    _mcp_auth.use_graph_target(plan)
    if plan is not None:
        _resolved_holder = _dispatch_resolved_graph.get()
        if _resolved_holder is not None:
            _resolved_holder.clear()
            _resolved_holder.append(plan)
    tenant = _mcp_auth.record_tenant_for_graph(plan)
    if tenant is not None:
        from tortoise.record_writer import use_record_tenant

        stack.enter_context(use_record_tenant(*tenant))


def _dispatch_graph_name() -> str:
    """The graph NAME a handler must address for THIS dispatch (#9340).

    Some handlers name their graph themselves and hand the name to
    `tortoise.navigation`, whose `db.select_graph(graph_name)` is what actually
    picks the graph — `_get_org_sdk()`'s scoping alone cannot reach it. They
    must take the name from HERE, or `graph=` is advertised on them and then
    silently ignored: the call is scoped to the selected graph, the read lands
    on the workspace default, and the caller gets HTTP 200 from the wrong
    graph. That is the silent-wrong-graph class #9340 exists to close, so the
    rule lives in one function rather than in each handler.

    HTTP/self-host only — callers keep their stdio branch (it honours the
    handler's own `graph_name` argument for operator use). The namespace can
    only be non-None when `plan_graph_target` matched a `public.graphs` row
    whose own `org_id` is THIS workspace (and refused a graph-bound credential
    a re-target), so the value is the resolver's verified row, never caller
    input — the #236 cross-tenant guard is intact.
    """
    # Read through `_mcp_auth` rather than a module-level import of the
    # ContextVar: adding that global binding re-compiles
    # `tortoise_session_capture`'s code object (its own local import of the
    # same name compiles differently), which re-stamps an owner-reviewed
    # `served_from` row for a handler this change does not touch.
    name = (_mcp_auth._current_graph_namespace.get()
            or f"org_{_current_org_id.get()}")
    # #15138: the fourth open seam, and the one that names its graph ITSELF for a
    # handler (`tortoise_entity_profile` / `tortoise_traverse` hand this straight
    # to `navigation`'s `db.select_graph`). It takes the SAME guard as
    # `_get_org_sdk` and `hosted_api._data_graph_name` — `assert_tenant_locator`,
    # which is BOTH refusals, not the id shape alone. ⛔ The id-only guard that
    # stood here was still a fail-open one shape over: a namespace that EMBEDS a
    # DIFFERENT graph's id is not id-shaped, so it passed while the ACL fell back
    # to this tenant's derived pattern — an MCP write landing on graph A and filed
    # under graph B. `_current_org_id` / `_current_graph_id` are already imported
    # above, so the ids this seam needs are in hand (a `None` graph id — the
    # default-graph context — behaves exactly as before; `assert_tenant_locator`
    # states that residual).
    from tortoise.graph_identity import GraphIdentityError, assert_tenant_locator

    try:
        return assert_tenant_locator(
            name, org_id=str(_current_org_id.get() or ""),
            graph_id=_current_graph_id.get(),
            where="mcp_server._dispatch_graph_name")
    except GraphIdentityError as exc:
        # Refused as an AUTHORIZATION failure for the same reason `_get_org_sdk`
        # does: the row's namespace is defective, and the sanctioned repair is to
        # fix the row, never to serve a graph no other surface can name.
        # ⛔ The REFUSAL is caller-visible; the DIAGNOSIS is not — `exc` names the
        # offending namespace verbatim, which for a foreign embedded id is another
        # tenant's locator (see `mcp_auth._get_org_sdk`).
        _log.error(
            "mcp_server._dispatch_graph_name: this request names a graph whose "
            "stored name is not a namespace this workspace may open — row repair "
            "needed: %s", exc)
        raise AuthorizationError(
            "This request names a graph whose stored name is not a storage "
            "namespace this workspace may open. The graph row needs repair "
            "before this call can be served.") from exc


async def _wrapped_call_tool(name: str, arguments: dict[str, Any] | None = None, *,
                             version=None, run_middleware: bool = True):
    """Telemetry-instrumented single dispatch point (installed as mcp.call_tool).

    Emits one mcp_tool_call analytics event per client tool call — the ``status``
    vocabulary is documented at ``_emit_mcp_tool_call_telemetry`` — with
    latency measured around the tool execution only (transport auth runs
    before this point and is excluded).

    ⛔ NO ``task_meta`` PARAMETER, and its absence is not an oversight: ``mcp`` 2.x
    removed task-augmented ``tools/call`` from ``FastMCP.call_tool`` (fastmcp 4.x
    routes background work through Docket instead), so forwarding the argument became
    a ``TypeError`` on THIS seam — every dispatch that resolved a graph raised before
    reaching the tool (#15311). Our tools never used task metadata (the #888 evidence
    window runs normal synchronous clients), so the fix is to mirror the API we
    wrap rather than keep a parameter nothing can supply.
    """
    if not run_middleware:
        from tortoise.read_stages import note as _note_stage
        _note_stage("dispatch")
        return await _original_call_tool(name, arguments, version=version,
                                         run_middleware=False)
    org_id = _current_org_id.get() or ""
    # #17224: capture only the opaque correlation shape (tool + one target id)
    # before dispatch mutates arguments; the DB correlator runs off this path.
    _feedback_signal = None
    _feedback_tenant = None
    try:
        from tortoise import memory_feedback as _memory_feedback
        _feedback_signal = _memory_feedback.sanitize_tool_call_signal(
            name, arguments)
        if _feedback_signal is not None:
            from tortoise.record_writer import (
                current_record_tenant,
                record_tenant,
            )
            _feedback_tenant = current_record_tenant() or record_tenant()
    except Exception:
        _feedback_signal = None
        _feedback_tenant = None
    # #16894: the hosted MCP request's retrieval tally was armed by
    # RetrievalMeteringMiddleware around /mcp; bind the resolved org at the
    # single tool-dispatch point so EVERY hosted MCP read (including tools that
    # bypass the write-only _quota_gated gate) attributes its work at flush.
    # The selfhost HTTP transport stamps the placeholder org and sets
    # ``_selfhost_transport``; that TRANSPORT flag is the authoritative
    # exemption (the org VALUE is never the sole key — a hosted org whose raw
    # id is "selfhost" is legal and is bound by OrgResolutionMiddleware). The
    # placeholder-value arm is retained only for callers/tests that set
    # ``_current_org_id`` without the flag; unset (stdio) orgs stay unbound too.
    from tortoise.transport import _selfhost_transport
    if (org_id and org_id != SELFHOST_ORG_ID
            and not _selfhost_transport.get()):
        from tortoise import retrieval_metering as _retrieval_metering
        _retrieval_metering.bind_org(org_id)
    # #2050: budget BEFORE the scope gate — the REST twin charges before its
    # scope check too, so the two surfaces agree on what consumes budget.
    await _check_mcp_op_budget(name, org_id)
    _arg_tok = _CURRENT_TOOL_ARGS.set(arguments if isinstance(arguments, dict) else None)
    try:
        _enforce_mcp_tool_scope(name)
    finally:
        _CURRENT_TOOL_ARGS.reset(_arg_tok)
    _dry_run_name = name
    _dry_run_args = arguments if isinstance(arguments, dict) else {}
    if (name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool")
            and isinstance(arguments, dict)
            and isinstance(arguments.get("name"), str)):
        _dry_run_name = arguments.get("name")
        _inner = arguments.get("arguments")
        _dry_run_args = _inner if isinstance(_inner, dict) else {}
    maybe_record_mcp_read(
        name, org_id, _current_org_limits.get(),
        # REVIEW-FIX P2 (#4057): `arguments` is the raw PRE-validation dict, and
        # this metering runs BEFORE the dispatch. So a tool that does not
        # declare `dry_run` — whose schema will REJECT that key — would be
        # recorded as a READ the caller never performed. Gate on the declared
        # preview set, not on key presence in untrusted input.
        #
        # ⛔ AND READ THE SPELLING THE WAY THE HANDLER WILL (`_coerces_to_true`),
        # not with `bool()`: `bool("false")` is True while pydantic coerces
        # `"false"` to False, so the raw-dict truthiness counted a call that
        # WRITES as a preview read — the same raw-dict trap `_is_preview` and
        # `_arguments_say_preview` each document. Pre-existing for the live
        # `dry_run` tools and reachable for the three retired-but-answering ones
        # this batch added to the set; one predicate closes both (measured:
        # `dry_run="false"`/`"no"`/`"0"` took the WRITE branch and were metered
        # as reads under `bool`).
        dry_run=(
            _dry_run_name in _dry_run_tool_names()
             and _coerces_to_true((_dry_run_args or {}).get("dry_run"))
        ),
    )
    status, error_kind, result_count = "ok", None, None
    # #8135: open the per-dispatch failure holder BEFORE the dispatch task is
    # created, so the task's copied context carries this exact list object into
    # the tool body (see `_dispatch_safe_failures`).
    _safe_failure_token = _dispatch_safe_failures.set([])
    _resolved_graph_holder: list[dict[str, Any]] = []
    _resolved_graph_token = _dispatch_resolved_graph.set(
        _resolved_graph_holder)
    t0 = _time.perf_counter()
    # Wave 3B.3: schema-advertised optional/null choice (open decision) and the
    # plain-structural decision predicates' 1-element target list both need the
    # wire arguments shaped for the byte-identical registered handler (the
    # frozen surface manifest pins its code fingerprint).
    if isinstance(arguments, dict):
        if name == "tortoise_write_question":
            if "choice" in arguments and arguments.get("choice") is None:
                arguments = {
                    k: v for k, v in arguments.items() if k != "choice"
                }
        elif name == "tortoise_link_entities":
            _rel = arguments.get("relation")
            if isinstance(_rel, str) and _rel.strip().lower() in (
                    "selectedin", "consideredin"):
                for _key in ("to_id", "target_ids"):
                    _val = arguments.get(_key)
                    if isinstance(_val, list) and len(_val) == 1:
                        arguments = {**arguments, _key: _val[0]}
    admitted = asyncio.Event() if _mcp_auth._current_agent_id.get() else None
    admission_token = _AGENT_ADMITTED.set(admitted)
    try:
        # #9340: scope this dispatch to the graph the CALL named (no-op when it
        # named none). Inside the try so a refusal is classified and counted
        # like every other tool-level failure rather than bypassing the
        # telemetry seam.
        #
        # #9762: the argument is POPPED and VALIDATED here (`_take_graph_argument`
        # refuses a `graph` on a tool that does not target graphs — the handler
        # must also never receive a keyword its signature does not declare) and
        # RESOLVED inside the dispatch task (`_await_under_mcp_wait_bound` →
        # `_scoped_dispatch`). Resolving it here ran before the seam spent the
        # transport's remaining deadline, so on a request the transport had
        # already refused the lookup's `asyncio.timeout(0)` expired and turned
        # the transport's own refusal into a graph `ToolError` (a false
        # `exec_error` row in the `mcp_tool_call` series), and it left the scope
        # set in the CALLER's context after the dispatch.
        # #10084: bound defensively. Every fall-through branch from the refusal
        # arm below classifies non-`ok` (the `raise`, or a wait-bound refusal
        # whose meta marker sets `refused`/`timeout`), so the disclosure guard at
        # the return can never read an unbound name — this is belt-and-braces
        # against a future reordering, not a live path.
        graph_ref: str | None = None
        try:
            graph_ref = _take_graph_argument(name, arguments)
            if graph_ref is not None:
                # #17224: an explicit graph= switches the record tenant inside
                # the dispatch task; the scope captured here is the credential's
                # default graph, so skip the signal rather than attribute it to
                # the wrong graph.
                _feedback_tenant = None
        except ToolError:
            if not _wait_bound_refused():
                raise
            # #9762: the transport already answered this request, so the caller
            # can never receive this tool-level argument refusal — recording it
            # would be the same false `exec_error`/`ToolError` row, just from the
            # validation half instead of the resolution half. Assign the refusal
            # and FALL THROUGH, so the classification below still labels the row
            # (`refused`/`transport_wait_bound`) and the refusal is repaired by
            # the same envelope path as every other one.
            result = _wait_bound_refusal_result(name, arguments, dispatched=False)
        else:
            result = await _await_under_mcp_wait_bound(
                name, arguments, version=version, graph_ref=graph_ref)
        # #3675: the items this call RETURNED. Counted here, before the status
        # classification below, so the row carries the result of the dispatch
        # whether that dispatch succeeded or failed: a transport-wait-bound
        # refusal returns its own `{"error": ...}` result, which is not a
        # collection and therefore counts as None — a refusal never reads as
        # "returned 0 items".
        result_count = _mcp_result_count(result)
        if getattr(result, "meta", None) and result.meta.get(_WAIT_BOUND_META_KEY):
            # #3834: the transport wait bound refused this dispatch. Its own
            # status (not exec_error) so "how often are we breaching 10 s" is
            # answerable from the SAME mcp_tool_call series the bound was
            # justified by.
            if _wait_bound_refused():
                # #3834 F-2: the TRANSPORT already refused and answered this
                # request before this seam could wait on it (pre-SSE cost >=
                # bound, so the remaining deadline was 0). Recording ``timeout``
                # would be a second, FALSE row in the very series the bound is
                # measured from. ``refused`` is its own status: the dispatch was
                # abandoned by an OUTER refusal, not by this seam's deadline.
                status, error_kind = "refused", "transport_wait_bound"
            else:
                status, error_kind = "timeout", "wait_bound"
        # The stdio auth gate (#236) returns an error dict instead of raising
        # (TORTOISE_API_KEY set → every call is rejected). Classify it so
        # unauthenticated stdio calls don't masquerade as ok.
        payload = getattr(result, "structured_content", result)
        # #8482: read the `_safe` text THROUGH the wrap envelope — the stdio
        # auth gate is one of the failures FastMCP wraps, so a top-level probe
        # alone recorded it as `ok` for every array-envelope tool.
        failure = _safe_failure_message(payload)
        if failure is not None and failure.startswith("Authentication required"):
            status = "auth_error"
            # The prefix is shared by producers that are NOT the #236 gate:
            # `_safe`'s unset-transport refusal (`_transport_mode is None`) opens
            # with it too, and so did `tortoise_packs_list`'s HTTP no-tenant
            # refusal before #11609 batch 1 archived that tool. Stamping
            # `stdio_auth_gate` on those would make the metric's documented
            # meaning false and fold hosted tenant refusals into it, so the
            # KIND follows the transport that actually refused. The STATUS is
            # `auth_error` either way — each of them IS an auth refusal.
            error_kind = ("stdio_auth_gate"
                          if _transport_mode.get() == "stdio" else None)
        # #8135: a failure `_safe` SWALLOWED. It is not an exception at this seam
        # (`_safe` ANSWERED with a dict), so the ladder above never saw it, and
        # every such call used to be recorded `ok` with no kind — including a
        # quota wall, a bundle-validation rejection and an unrecognised recall
        # mode. `_returned_safe_failure` matches the payload this dispatch
        # actually RETURNED — by exact value, or by the identifying `error` text
        # when the tool body SPREAD the failure into a wider payload
        # (`tortoise_recall`'s `{"mode": mode, **results}`) — so a tool that
        # recovered from a secondary `_safe` failure stays `ok`.
        #
        # `exec_error` and NOT a new status member: the dispatch ANSWERED with a
        # failure payload instead of raising — either `_safe` caught the SDK's
        # exception (#8135) or the tool body refused before the SDK was ever
        # called (#9084) — so this is the same class the ladder's own
        # `exec_error` names. The kind is `safe_error` — the member #8482
        # already established for a `_safe`-answered failure (the envelope
        # repair below is the same producer class, so folding in a second name
        # would split one failure class across two kinds). The payload's own
        # `code` (`ERR_QUOTA` / `ERR_BUNDLE_INVALID` / …) is deliberately NOT
        # folded in: those are a MIXED int/string namespace (`-32006` vs
        # `"ERR_BUNDLE_INVALID"`) and `error_kind` is documented as the
        # offending field / exception class, so folding them in would put a bare
        # integer in a column of names — and the code is already on the payload
        # the caller receives.
        #
        # Only when nothing else has classified it: the wait-bound statuses and
        # the auth refusal above are more specific and set their own status, so
        # a `_safe` payload that reached them keeps THAT classification.
        if status == "ok" and _returned_safe_failure(payload) is not None:
            status, error_kind = "exec_error", "safe_error"
        # #8482: ...and repair the payload the tool's OWN schema forbids. Last,
        # so the classification above still sees the shape the dispatch
        # produced rather than the repaired one. The schema read is behind a
        # cheap pre-filter — see `_maybe_wrap_envelope_violation`.
        if _maybe_wrap_envelope_violation(result):
            envelope = await _wrap_envelope_schema(name)
            if envelope is not None and _violates_wrap_envelope(envelope, payload):
                result = _schema_error_result(result, name, envelope)
                if status == "ok":
                    # The seam has just PROVEN this dispatch failed and told the
                    # client so (`is_error`); leaving the row `ok` would put the
                    # scorecard and the wire in disagreement. Only when nothing
                    # else has classified it: the wait-bound and auth statuses
                    # are set above, and since #8135 the payload-carried
                    # `_safe` failure is already `exec_error`/`safe_error` — the
                    # SAME pair this line produces, so the two producers of one
                    # failure class agree on what it is called.
                    status, error_kind = "exec_error", "safe_error"
        # #11153: ...and the VERDICT must agree with the payload even when the payload
        # is schema-VALID. #8482 repaired only the tools whose declared schema forbids
        # the `_safe` error dict, which left every DICT-annotated tool shipping a
        # refusal as `isError: false` — a false PASS for the caller, and the reason a
        # refused write reads as a recorded one. The payload is kept byte-identical
        # here (see `_payload_refusal_result`); only `is_error` changes.
        #
        # Keyed on the seam's own proof (`_returned_safe_failure`, the discriminator
        # #8135 established) rather than on `status`/`error_kind`, so an auth refusal
        # (`auth_error`) is covered too and a payload the tool merely CONTAINS an
        # `error` key in stays a success. Applied AFTER #8482's repair, whose result is
        # already an error and must not be rebuilt.
        if not getattr(result, "is_error", False) and _returned_safe_failure(payload) is not None:
            result = _payload_refusal_result(result)
        # #10084 (owner ruling: default-graph-with-disclosure): a WRITE that
        # named no `graph` has just landed somewhere, and until now nothing in
        # the result said where. Applied LAST — after every classification and
        # after the envelope repair — so it can neither mask a refusal nor claim
        # a landing on a dispatch that failed, and only on an `ok` row.
        if status == "ok":
            _resolved_plan = (
                _resolved_graph_holder[-1] if _resolved_graph_holder else None
            )
            if _resolved_plan is not None and graph_ref is None:
                _feedback_tenant = _mcp_auth.record_tenant_for_graph(
                    _resolved_plan)
            result = _disclose_graph_resolution(
                result, name, graph_ref, arguments,
                resolved_plan=_resolved_plan)
        # #9494: ...and the SERVER'S OWN freshness rides every successful reply.
        # Applied LAST so it can neither mask nor be masked by any classification
        # above, and only on a non-error result (see `_disclose_server_code`).
        result = _disclose_server_code(result)
        return result
    except asyncio.CancelledError:
        # A cancelled dispatch is neither an "ok" nor an exec error — classifying
        # it as timeout or success would hide the cancellation rate in the same
        # mcp_tool_call series the bound is measured from. (Pre-existing: the
        # generic `except Exception` never saw CancelledError, so a cancelled
        # call emitted status="ok".)
        status, error_kind = "cancelled", "caller_cancelled"
        raise
    except Exception as exc:
        status, error_kind = _classify_mcp_call_error(exc)
        raise
    finally:
        _AGENT_ADMITTED.reset(admission_token)
        if admitted is not None:
            denied = (not admitted.is_set() or status == "auth_error"
                      or error_kind in ("AuthorizationError", "PermissionError"))
            _emit_mcp_agent_call_audit(
                tool=name, outcome="denied" if denied else "authorized",
                reason=error_kind if denied else None)
        # NOTE (#3834 F-1): this is deliberately the SEAM-LOCAL interval (tool
        # dispatch, transport cost excluded), NOT the caller-visible interval
        # the breach event above reports. ``mcp_tool_call`` is an established
        # dispatch series (#888/#889; the p99 22.5 s population the bound was
        # justified by), and its contract — documented at ``_wrapped_call_tool``
        # — excludes transport auth. Redefining it would silently break
        # comparability with that population. The bound's own telemetry is the
        # breach event, which measures the caller-visible wait on both arms.
        latency_ms = int((_time.perf_counter() - t0) * 1000)
        # #8135: close the failure holder before emitting. `reset` restores the
        # caller's context (None outside a dispatch), so the list cannot outlive
        # this call.
        _dispatch_safe_failures.reset(_safe_failure_token)
        _dispatch_resolved_graph.reset(_resolved_graph_token)
        try:
            _emit_mcp_tool_call_telemetry(org_id, name, status, latency_ms,
                                          error_kind, result_count)
        except Exception:
            # A telemetry bug must never mask or break the tool call itself.
            _log.debug("mcp_tool_call telemetry emit failed", exc_info=True)
        if _feedback_signal is not None and _feedback_tenant is not None \
                and status == "ok":
            try:
                from tortoise import memory_feedback as _memory_feedback
                _memory_feedback.record_tool_call_signal_best_effort(
                    _feedback_tenant, name, signal=_feedback_signal)
            except Exception:
                _log.debug("memory feedback tool signal emit failed",
                           exc_info=True)


mcp.call_tool = _wrapped_call_tool  # install at the single dispatch point

# ── Lazy SDK initialization (#451) ─────────────────────────────────
# sdk is None at import time — _get_sdk() lazily resolves and connects
# on first call. Prevents import-time network I/O (3x retry + sys.exit)
# in environments without a live FalkorDB server.
_sdk = None
sdk = None  # module-level override point (test swap pattern: mcp_mod.sdk = test_sdk)


def _get_sdk():
    """Lazily resolve TORTOISE_DB_URI, connect, and return TortoiseSDK.

    Cached after first successful call. URI branches + 3x Docker retry
    + sys.exit(1) on exhaustion are preserved exactly — but deferred
    from import time to first tool call (or first call to main()).
    The module-level ``sdk`` attribute acts as an override (set by
    test_enumeration_surfaces.py swap pattern) — when non-None it is
    returned directly, bypassing lazy init.

    Error surface: exceptions here (connection failure, sys.exit on retry
    exhaustion) propagate BEFORE _safe() wrapping in tool bodies (call
    arguments are evaluated first). In normal operation main() calls
    _get_sdk() before mcp.run(), so failures surface at server startup —
    equivalent to the pre-#451 import-time behavior. Only callers that
    invoke mcp.run() directly without main() see an unwrapped error.

    Reset semantics: restoring ``sdk = None`` after a test swap falls
    through to the CACHED _sdk instance — it does not re-connect. Set
    both ``sdk`` and ``_sdk`` to None to force re-initialization.
    """
    global _sdk
    # Module-level sdk override (test swap pattern) takes priority
    if sdk is not None:
        return sdk
    if _sdk is not None:
        return _sdk

    # The daemon's target comes from ONE implementation (`config.daemon_db_target`),
    # which the #12407 disclosure also consumes — so the report can never describe
    # a ladder this function does not run. Its rungs, verbatim: supported-scheme
    # URI -> from_uri; any other non-empty URI -> resolve_db_path(uri) (a bare
    # path, backward compat, and TORTOISE_DB_PATH is then IGNORED); else
    # TORTOISE_DB_PATH -> resolve_db_path(); else the canonical default (main()
    # refuses that last case unless TORTOISE_ALLOW_EMBEDDED=1).
    from tortoise.config import daemon_db_target as _daemon_db_target
    from tortoise.config import resolve_db_path
    _db_target, _db_rung = _daemon_db_target()
    if _db_rung == "uri":
        _db_uri = _db_target
        from tortoise.projection import FalkorProjection  # noqa: I001
        import time as _time
        # Retry Docker connection 3x with backoff; exit on exhaustion (#25 P3a, #32).
        # _sdk is cached ONLY on success — assigning before the retry loop left a
        # poisoned docker-URI SDK cached when the connection failed and a caller
        # caught the SystemExit, breaking every later tool call (localhost:6379
        # connection refused across the whole suite, #493).
        for attempt in range(3):
            try:
                # Connect FIRST (FalkorProjection.from_uri probes eagerly), then
                # commit to the global — TortoiseSDK() is lazy and never
                # connects, so assigning it before from_uri left a poisoned
                # docker-URI SDK cached when the connection failed and a caller
                # caught the SystemExit, breaking every later tool call
                # (localhost:6379 connection refused across the whole suite, #493).
                _proj = FalkorProjection.from_uri(_db_uri)
                if attempt > 0:
                    _log.warning("Docker connection succeeded on attempt %d", attempt + 1)
                _sdk = TortoiseSDK()
                # #7951 review P1: NO journal is bound here. This lane passes
                # ``namespace=None, graph_name=None``, and
                # ``config._resolve_event_log_path`` returns ``None`` for the
                # unnamed default graph by construction — so a bind here is a
                # provable no-op that only bought an import of
                # ``tortoise.hosted_api`` (and with it the loss of the
                # self-host deployment discriminator, which reads that module's
                # presence in ``sys.modules``). The guard is, and must remain,
                # INERT on a journal-less lane: with no journal there is no
                # truth store for the cache to be ahead of.
                _sdk._proj = _proj
                break
            except Exception as e:
                if attempt < 2:
                    _log.warning("Docker connection attempt %d failed: %s — retrying in 2s", attempt + 1, e)
                    _time.sleep(2)
                else:
                    _log.error("Docker connection failed after 3 attempts. Set TORTOISE_DB_URI or ensure FalkorDB is running.")
                    sys.exit(1)
    else:
        # Every other rung is already an absolute path (a bare-path URI,
        # TORTOISE_DB_PATH, or the canonical embedded default). The `refuses`
        # rung has NO target — pass the canonical default rather than `None`, or
        # `TortoiseSDK.__init__`'s own production guard raises RuntimeError and
        # pre-empts `main()`'s clean "set TORTOISE_DB_URI … in the environment or
        # .env" + exit 1 (measured on a `FLY_APP_NAME` host, #12428 review
        # round 2). `main()` still refuses right after this; the SDK merely
        # stays constructible so the refusal is the one the user sees.
        _sdk = TortoiseSDK(db_path=_db_target
                           if _db_rung != "refuses" else resolve_db_path())
    return _sdk

# #329: node/edge-creating MCP write tools that MUST be quota-gated. Completeness
# is enforced by an introspective test (tests/test_mcp_http.py) that scans every
# HTTP_ALLOWED tool body for node/edge-creating SDK calls and asserts membership.
# New node/edge-creating tools MUST be added here.
_QUOTA_GATED: frozenset[str] = frozenset({
    "tortoise_create_point", "tortoise_create_operator", "tortoise_create_event",
    "tortoise_create_subject", "tortoise_create_object", "tortoise_create_document",
    "tortoise_create_source", "tortoise_checkpoint", "tortoise_file_decision",
    "tortoise_update_entity", "tortoise_update_point", "tortoise_diary_write",
    "tortoise_mitigate_operator",
    # edge-creating tools — edge growth is the same graph-flood family
    "tortoise_create_edge", "tortoise_supersede", "tortoise_invalidate",
    "tortoise_retract_point",
    # epic #888 W2 consolidated write surface
    "tortoise_create_entity", "tortoise_update", "tortoise_operator_action",
    # #11609 Phase 2 (#4282): the container that ABSORBED the update doors above.
    # It is not in this set for parity's sake — its body reaches the same
    # node/edge-creating writers through `tortoise_update` (properties),
    # `invalidate_point` and `retract_point` (the temporal arms), so leaving it out
    # let the #329 completeness gate go red in the very batch that retires the
    # gates' own names (`tests/test_mcp_http.py::TestIntrospectiveQuotaCompleteness`
    # measures membership, not intent).
    "tortoise_update_knowledge",
    # #684: node-creating tools that were missed in the original #329 audit
    "tortoise_file_human_approval",  # creates Event + decision Point + IMPL edges
    "tortoise_assess_source",        # creates assessment Point
    # epic #900 T7 (#1043): the index path creates Sources + Events (a document
    # is a Source — D10) + references edges — node/edge-creating, quota-gated (S8 pin, I25)
    "tortoise_index_files",
    # #4282 Phase 2 (#11609 lane C): the containers that REPLACED the seven
    # members above. Each new name wraps `_quota_gated` in its handler body, and
    # this inventory is what the introspective completeness test cross-checks, so
    # a container whose gate was dropped in a later edit reds instead of silently
    # un-metering a write path. `check_connection` is absent on purpose: it is
    # read-only (`risk="read"`), and gating a read would meter nothing.
    "tortoise_register_source",          # replaces tortoise_create_source
    "tortoise_manage_source_trust",      # replaces tortoise_assess_source + tortoise_set_source_tier
    "tortoise_index_sources_from_directory",   # replaces tortoise_index_files
    "tortoise_ingest_knowledge",               # replaces tortoise_mine_knowledge_from_session (#15761)
    "tortoise_mine_knowledge_from_session",    # retired forward into tortoise_ingest_knowledge
    "tortoise_mine_knowledge_from_directory",  # replaces tortoise_mine_conversations
    # #11609 lane P7: the container that ABSORBED `tortoise_create_edge` and
    # `tortoise_create_operator` — both still named above, because this inventory is
    # what the #329 completeness gate cross-checks and a retired name is still a
    # served writer shape. Its OPERATOR arm wraps `_quota_gated(sdk._create_operator, …)`
    # and its relation-decided arm wraps `_quota_gated(sdk.link_entities, …)`; the
    # second wrapper is not decoration — `sdk.link_entities` reaches the same
    # node/edge writers and is NOT gated inside the SDK, so without it the door would
    # hand any HTTP caller un-metered edge creation and this membership row would be a
    # false claim.
    "tortoise_link_entities",
})


# #4170: the write permission lives on each ToolDefinition entry (`writes`),
# so WRITE_TOOL_NAMES is DERIVED — a rename or a merge edits the entry and the
# permission travels with it. It is no longer a hand-maintained parallel list
# that a new writer could silently be missing from.
#
# #308 (R3, scoping delta 11): this is also the read-velocity classification
# set — tools/call for a tool NOT in it counts as a read. It is NOT the
# complement of _QUOTA_GATED: tortoise_ingest is _quota_gated-wrapped but
# absent from that frozenset, and the demo-create tool writes Points via
# _enforce_quota without the wrapper.
#
# The E402 noqa is deliberate: the bottom `tool_registry` import exists
# for the adapter, and importing the derived helpers here keeps this module's
# import order unchanged (tool_registry does not import mcp_server — no cycle).
from tortoise.tool_registry import get_tool_by_name, get_write_tool_names  # noqa: E402

WRITE_TOOL_NAMES: frozenset[str] = get_write_tool_names()
try:
    from tortoise.mcp_v2 import deferred_risk_map as _v2_deferred_risk_map
    WRITE_TOOL_NAMES = frozenset(WRITE_TOOL_NAMES) | frozenset(
        name for name, risk in _v2_deferred_risk_map().items()
        if risk in ("write", "destructive", "admin")
    ) | frozenset({"tortoise_write_tool", "tortoise_admin_tool"})
except Exception:
    pass

# #4057: a tool is dry-run-capable iff its SERVED HANDLER declares a `dry_run`
# parameter — the fact this metering needs. It is deliberately NOT "the raw
# argument dict carries a `dry_run` key": that dict is the PRE-validation
# client input, read BEFORE the dispatch, so a caller could move the read
# counter for a tool whose schema REJECTS the key (a READ recorded for a call
# that is then refused). Computed from the declarations and cached (lazy — the
# handlers are defined below this point — because it sits on the per-call
# path). `tests/test_dry_run_preview.py::TestPreviewToolSetIsDeclared` pins it:
# the six preview tools must be in it, a write tool without `dry_run` must not,
# and the metering behaviour is verified through the real dispatch seam.
_DRY_RUN_TOOLS: frozenset[str] | None = None


def _dry_run_tool_names() -> frozenset[str]:
    """Names whose handler declares `dry_run` (computed once).

    Includes the live v2 registry and the v2 deferred tools that declare
    `dry_run` (currently `delete_entity`). Every member is verified by its own
    schema/signature so a client cannot move the read counter for a tool whose
    schema rejects the key.
    """
    global _DRY_RUN_TOOLS
    if _DRY_RUN_TOOLS is None:
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY

        names = set()
        for entry in (*TOOL_REGISTRY, *RETIRED_TOOL_REGISTRY):
            fn = globals().get(entry.name)
            if fn is None:
                continue
            try:
                params = inspect.signature(fn).parameters
            except (TypeError, ValueError):  # pragma: no cover - non-callable
                continue
            if "dry_run" in params:
                names.add(entry.name)
        try:
            from tortoise.mcp_v2 import DEFERRED_TOOLS
            for deferred in DEFERRED_TOOLS.values():
                try:
                    params = inspect.signature(deferred.handler).parameters
                except (TypeError, ValueError):
                    continue
                if "dry_run" in params:
                    names.add(deferred.name)
        except Exception:
            pass
        _DRY_RUN_TOOLS = frozenset(names)
    return _DRY_RUN_TOOLS


# #329: per-org per-minute LLM-call budget for the ARCHIVED `tortoise_analyze` tool.
# ⛔ KEPT, not deleted with the tool (#11609 batch 1 review P2): the frozen handler in
# `archive/mcp-tools/b1-removed-no-destination/tortoise_analyze.py` calls this and
# `_scrub_analyze_answer` below, and that file's restore path is "copy each block back" —
# so deleting them would make a restore `NameError` on its first call while
# `archive_surface.py verify-anchors` stayed green. They are the tool's runtime
# dependencies, not the tool: no live registry row reaches them. What keeps them alive is
# two guards, and they are different guards — `_ANALYZE_LLM_BUDGET` /
# `_analyze_llm_budget_available` is driven by
# `tests/test_mcp_server.py::TestAnalyzeLlmBudget::test_budget_exhausted_disables_llm`
# (which also asserts the frozen handler still CALLS it), while `_scrub_analyze_answer` had
# no guard at all until
# `tests/test_archive.py::TestRestoreDependenciesResolve` — a DERIVED arm that walks each
# frozen handler's AST and asserts every free name resolves in the module its `verbatim
# from` banner names. (Correction of a correction: this note first claimed "ruff sees them
# as used because the module still defines them" — ruff has no unused-function check —
# and the replacement named `tests/test_archive.py` for coverage it did not have at the
# time. The arm exists now.)
_ANALYZE_LLM_BUDGET: dict[str, list[float]] = {}


def _analyze_llm_budget_available() -> bool:
    """True if this org still has analyze LLM budget this minute (HTTP only).

    Beyond budget the tool degrades to keyword-only classification (no paid
    outbound call). Stdio (no org context) is not budgeted.
    """
    import time as _t  # noqa: I001
    from tortoise.mcp_auth import _current_org_id
    from tortoise.quota import MAX_ANALYZE_LLM_PER_MIN
    org_id = _current_org_id.get()
    if not org_id:
        return True  # stdio/operator — no org budget accounting
    now_ts = _t.time()
    bucket = _ANALYZE_LLM_BUDGET.setdefault(org_id, [])
    bucket[:] = [ts for ts in bucket if now_ts - ts < 60]
    # prune -> check -> append (never pop between check and append — that
    # orphans the appended timestamp and silently disables the budget)
    if len(bucket) >= MAX_ANALYZE_LLM_PER_MIN:
        return False
    bucket.append(now_ts)
    return True


def _carry_allowances(limits: dict | None, resource: str) -> dict | None:
    """#9567 D12: fill the ruled-dimension allowances this MCP lane is missing.

    **Why this exists.** ``enforce_org_limit`` enforces the owner-ruled
    dimensions from the dict it is GIVEN, so a key the surface never carried is
    not a warning — it reads as UNLIMITED (``allowance_gate.enforce_allowances``
    skips a missing ``limit_key``). ``_enforce_quota`` is the pre-write gate for
    every ``_quota_gated`` MCP tool (~19 ``points`` writers), and the dict it
    passes comes from ``mcp_auth``'s ContextVar, which is:

    * **Supabase mode** → ``limits = org``, the ``resolve_api_key`` dict. Its
      shape is the six resolved limit keys; it has no allowance key and no
      column to read one from.
    * **registry/self-host mode** → ``resolve_org_limits(...)``, i.e. the lane
      an arming edit lands on first.

    So without this carry, arming a dimension in the resolver REFUSES on the
    REST doors (``hosted_api._check_org_limit`` fills at its seam) and SERVES
    WITHOUT LIMIT on every points/documents MCP write tool — the fail-open the
    capture bridge was added for, one surface short.

    Only MISSING keys are filled (a lane that already resolved them pays no
    read and is never overridden), and the state-vs-fault split is
    ``carry_resolved_allowances``'s own: a resolver LOOKUP MISS leaves the dict
    unchanged, a read FAULT is the documented ``QuotaCheckError``.
    ⚠️ The ``limits is None`` fallback in ``_enforce_quota`` is ALREADY the
    resolver's own answer, so it skips this fill — otherwise the same read runs
    twice for one gate (pinned by
    ``test_the_resolver_fallback_does_not_read_the_resolver_a_SECOND_time``).

    ⚠️ The import is GUARDED, for the reason ``quota.enforce_org_limit`` states
    in-line about the SAME import: the gate's drift check is deliberately LOUD at
    import (a renamed/removed declared dimension is a hard failure), and an
    unguarded import would let that loudness escape as an unmapped
    ``ImportError``/``KeyError`` instead of the documented fail-closed refusal
    (#4051).
    """
    if limits is None:
        return None
    from tortoise.quota import QuotaCheckError
    try:
        from tortoise.allowance_gate import (
            ALLOWANCE_GATED_RESOURCES,
            carry_resolved_allowances,
        )
    except Exception as e:  # mapped below, never an unmapped 500
        logging.getLogger("tortoise.allowance_gate").error(
            "allowance gate unavailable on the MCP write lane (fail-closed): "
            "resource=%s error=%r", resource, e, exc_info=True)
        raise QuotaCheckError(
            f"the allowance gate is unavailable on the MCP {resource!r} lane "
            "- refusing rather than checking a limit whose guard cannot be imported") from e
    if resource not in ALLOWANCE_GATED_RESOURCES:
        # No declared dimension gates this resource (api_keys/users/graphs), so
        # there is nothing to fill and no control-plane read to pay.
        return limits
    return carry_resolved_allowances(limits)


def _enforce_quota(resource: str = "points", *, truth_carried: bool = False) -> None:
    """#329: fail-closed org quota pre-write for MCP write tools.

    HTTP mode: limits come from the middleware-resolved ContextVar (same
    limits REST sees); fallback resolves from the registry. Stdio mode
    (no org context) → skip — operator/trusted (batch caps still apply).

    #9567 D12: the dict is AUGMENTED here with the ruled-dimension allowances
    resolved by ``quota.resolve_org_limits`` — this lane's ContextVar carries
    none in Supabase mode, and an uncarried allowance is UNLIMITED to the gate
    (see ``_carry_allowances`` and ``tortoise/allowance_gate.py``).

    ``truth_carried`` (#13829) is the DOOR's declaration that the tool it guards
    reaches the record before it touches the derived cache — see
    ``allowance_gate.enforce_allowances``. It defaults to ``False`` because the
    default is the protection: only a door whose cache write consumes
    ``allowance_gate.cache_fold_denial()`` may set it, or the over-cap cache
    would simply keep growing on a path that never asks.

    The declaration is per CALL, not only per door: ``_quota_gated`` resolves a
    callable ``truth_carried`` before it reaches here, because one container's
    write arms can disagree about whether they carry truth first (#13829).
    """
    from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id, _current_org_limits
    from tortoise.quota import enforce_org_limit, resolve_org_limits
    # ⛔ FRESH PER DOOR CALL: a verdict published for the PREVIOUS write in this
    # context must not be consumable by this one. Cleared before the early
    # returns too, so a no-org (stdio) call cannot leave a stale verdict behind.
    try:
        from tortoise.allowance_gate import clear_cache_fold_denial
    except Exception:  # noqa: BLE001, RUF100 — a gate that will not import cannot publish
        clear_cache_fold_denial = None
    if clear_cache_fold_denial is not None:
        clear_cache_fold_denial()
    org_id = _current_org_id.get()
    if not org_id:
        return  # stdio/operator — no org context
    if org_id == SELFHOST_ORG_ID:
        # Selfhost transport placeholder (#338): no tenant registry exists —
        # quota is N/A (selfhost has no billing). Batch caps still apply.
        return
    limits = _current_org_limits.get()
    # ⛔ `limits is None` means the fallback IS the resolver read, so its answer
    # is already authoritative — carrying it afterwards would repeat the very
    # same control-plane read for one gate (#9567 review round 15).
    limits = (resolve_org_limits(org_id) if limits is None
              else _carry_allowances(limits, resource))
    # Count on the SAME org SDK the tool writes to (identical connection),
    # so the count and the write can never target different databases.
    enforce_org_limit(limits, resource, sdk=_get_org_sdk(),
                      truth_carried=truth_carried)


def _alert_unmetered(lane: str, org_id: str | None,
                     error: BaseException) -> None:
    """Emit the #3981 operator alert for a dropped increment, never raising.

    The import is itself guarded: ``tortoise.metering`` may be the thing that
    failed, and an unguarded import inside an ``except`` would turn a
    bookkeeping fault into the user-facing failure the owner's ruling forbids.
    """
    try:
        from tortoise.metering import report_unmetered_increment
    except Exception:  # noqa: BLE001, RUF100 — the alert must never raise
        logging.getLogger("tortoise.metering").error(
            "UNMETERED INCREMENT (#3981): lane=%s team=%s error=%s: %s "
            "(metering module unavailable)", lane, org_id or "<none>",
            type(error).__name__, error)
        # The fallback still ALERTS — a log line on an ephemeral Fly rootfs is
        # the #3677 loss class this lane exists to remove, and this is the one
        # case where the ledger AND the reporter are both down. The kind
        # constant lives in ``operator_alert``, importable when ``metering`` is not.
        with contextlib.suppress(Exception):
            from tortoise.operator_alert import alert_unmetered_increment

            alert_unmetered_increment(lane, org_id, error)
        return
    report_unmetered_increment(lane=lane, org_id=org_id, error=error)


def _mcp_post_write_offload_active(org_id: str | None) -> bool:
    """True on the hosted HTTP MCP write lane, which carries the 10s wait bound.

    Post-write metering/abuse bookkeeping is NOT durability: the write has
    already committed (record-first). On the hosted HTTP lane those control-
    plane calls are moved to their bounded daemon lanes so a slow control plane
    cannot push a write past the transport wait bound (#16700). Stdio/direct
    callers (and unit tests) keep the historical inline order.
    """
    try:
        from tortoise.mcp_auth import _transport_mode
        from tortoise.transport import _selfhost_transport

        # A hosted org can have the raw id "selfhost" (#16900). Byte and
        # embedding increments take the same lock, so defer both together.
        return bool(org_id) and _transport_mode.get() == "http" \
            and not _selfhost_transport.get()
    except Exception:  # noqa: BLE001, RUF100 — measurement must never fail a write
        return False


def _timed_write_stage(stage: str, *, op: str | None = None):
    """Wrap a callable so one write-stage duration is recorded (#16700).

    The wrapper is measurement-only: it never swallows or alters a return
    value or exception, and the stage recorder itself never raises.
    """
    import functools

    def _decorate(fn):
        _op = op or getattr(fn, "__name__", stage)

        @functools.wraps(fn)
        def _wrapped(*args, **kwargs):
            _t0 = _time.perf_counter()
            _outcome = "ok"
            try:
                return fn(*args, **kwargs)
            except BaseException:
                _outcome = "error"
                raise
            finally:
                monitoring.record_write_stage(
                    stage, _time.perf_counter() - _t0,
                    op=_op, outcome=_outcome)

        return _wrapped

    return _decorate


def _org_row_memo():
    """Best-effort per-call ``org_row_read_memo`` context manager (#16804)."""
    try:
        from tortoise.supabase_control import org_row_read_memo
        return org_row_read_memo()
    except Exception:  # noqa: BLE001, RUF100 — memo is an optimisation only
        return contextlib.nullcontext()


def _quota_gated(fn, resource: str = "points", abuse_weight=None,
                 truth_carried: bool = False):
    """Wrap a bound SDK method with a pre-write quota check + metering.

    Preserves the bound-callable style (_safe(_get_org_sdk().name, ...)):
    the quota check runs INSIDE _safe's try so errors surface as structured
    error dicts (see _safe's QuotaExceededError/QuotaCheckError mapping).

    #681: after a successful write (fn returns without raising), records a
    write op for overage metering. Best-effort — the increment never blocks the
    tool, and the drop is never silent (#3981): when the increment cannot be
    recorded the operator is alerted (lane=mcp_write_op) and the error is
    absorbed. The raise from an unresolvable metering window is a SIGNAL, not a
    refusal; the user-facing refusal here is ``_enforce_quota`` above, which
    runs BEFORE the write.

    #308 (R1, scoping delta 8): ``abuse_weight`` records a WEIGHTED
    point_create event after a successful Point-creating write — int for a
    fixed weight, or callable(result, args, kwargs) -> int for bulk ops
    (ingest/checkpoint/file_decision). Tools that do not create Points pass
    None and record nothing (an edit/update burst must never trip R1).

    ``truth_carried`` (#13829) is passed through to ``_enforce_quota`` and is
    OPT-IN PER DOOR: it asserts that ``fn``'s write reaches the record (journal
    append + record projection) before it touches the derived cache, and that
    the cache write it guards consumes ``allowance_gate.cache_fold_denial()``.
    Set it only where both halves are true and tested — an unproven door keeps
    the door-level refusal on the derived-cache dimension, which is the correct
    behaviour where the cache may be the write's only durable copy.

    It accepts a CALLABLE ``(args, kwargs) -> bool`` for a container whose write
    arms disagree (``tortoise_create_entity``: its ``point``/``diary`` arms reach
    the chokepoint, the other four do not). The callable is resolved BEFORE the
    gate runs — see the ``_gated`` body — never after the write it describes.

    #16700: on the hosted HTTP lane the post-write metering/abuse increments run
    on bounded daemon lanes instead of holding the response; the quota gate and
    the write itself stay synchronous. Every stage is timed and published under
    ``/health.write_stages``.
    """
    def _gated(*args, **kwargs):
        # #16804: hosted HTTP MCP writes run on the dedicated interactive-write
        # bulkhead pool (`hosted_api._INTERACTIVE_WRITE_EXECUTOR`) so a
        # saturated capture lane cannot queue or starve a user mutation. The
        # ContextVar guard keeps a nested/re-entrant gated call inline instead
        # of submitting to the same pool again.
        try:
            from tortoise.mcp_auth import _current_org_id as _org_id_var
            _lane_org = _org_id_var.get()
        except Exception:  # noqa: BLE001, RUF100 — telemetry lane lookups never gate
            _lane_org = None
        if (_lane_org and not _INTERACTIVE_WRITE_LANE.get()
                and _mcp_post_write_offload_active(_lane_org)):
            try:
                from tortoise.hosted_api import run_interactive_write
            except Exception:  # noqa: BLE001, RUF100 — no hosted module -> inline
                run_interactive_write = None
            if run_interactive_write is not None:
                _lane_tok = _INTERACTIVE_WRITE_LANE.set(True)
                try:
                    return run_interactive_write(_gated_body, *args, **kwargs)
                finally:
                    _INTERACTIVE_WRITE_LANE.reset(_lane_tok)
        return _gated_body(*args, **kwargs)

    def _gated_body(*args, **kwargs):
        # #17485 — the fold-skip marker is per WRITE: clear any stale one at the
        # tool boundary so a non-writing tool in the same context can never
        # inherit a previous write's record-only verdict.
        with contextlib.suppress(Exception):
            from tortoise.allowance_gate import clear_cache_fold_skipped

            clear_cache_fold_skipped()
        _op_name = _prepare_gated_operator_kwargs(fn, kwargs)
        try:
            from tortoise.supabase_control import org_row_read_memo
            _memo_cm = org_row_read_memo()
        except Exception:  # noqa: BLE001, RUF100 — memo is an optimisation only
            _memo_cm = contextlib.nullcontext()
        with _memo_cm:
            # #13829: `truth_carried` may be a CALLABLE when the answer depends on the
            # ARGUMENTS rather than on the door — a container with several write arms,
            # only some of which reach the record first. Resolved HERE, BEFORE the
            # gate, because unlike `abuse_weight` (whose callable is read after the
            # write it describes) this value decides whether the write runs at all.
            _truth_carried = (bool(truth_carried(args, kwargs))
                              if callable(truth_carried) else truth_carried)
            _quota_t0 = _time.perf_counter()
            try:
                _enforce_quota(resource, truth_carried=_truth_carried)
            except BaseException:
                monitoring.record_write_stage(
                    "quota", _time.perf_counter() - _quota_t0,
                    op=_op_name, outcome="refused")
                # ⛔ A REFUSAL THE UNIT NEVER SEES (#14891 review P1).
                # `enforce_org_limit` publishes the verdict inside `enforce_allowances`
                # and only THEN runs the legacy per-resource count, whose
                # `QuotaExceededError` refuses the call BEFORE `fn` is entered — so no
                # unit-level guard can run and the published verdict would survive into
                # the next fold in this context (a cache write nobody capped). Spend it
                # on the PATH, so the property the declaration claims — a raise anywhere
                # between the gate and the fold spends it — holds for every door,
                # present and future, and not just for the two raise sites this PR
                # enumerated.
                #
                # Guarded on `_truth_carried`: a call that declared nothing published
                # nothing, and discarding there could kill a verdict an ENCLOSING
                # declaring call still owns and has not yet folded.
                if _truth_carried:
                    from tortoise.sdk import _discard_published_cache_fold_denial

                    _discard_published_cache_fold_denial()
                raise
            monitoring.record_write_stage(
                "quota", _time.perf_counter() - _quota_t0, op=_op_name)
            try:
                from tortoise.mcp_auth import _current_org_id
                org_id = _current_org_id.get()
            except Exception:  # noqa: BLE001, RUF100 — no org context; metering is skipped
                org_id = None
            # #4488: own a FRESH embedding-encode tally for this tool call, so the
            # encodes it performs are attributed even though no HTTP middleware wraps
            # this lane. Fresh (never inherited) → it cannot double-count the hosted
            # capture lane's tally, and an exception still flushes what was encoded.
            # Resolved before the write so the tally knows its org from the start.
            #
            # ⛔ ARMED ONLY WHEN THERE IS AN ORG. On the stdio transport
            # ``_current_org_id`` is legitimately None (_enforce_quota says so:
            # "stdio/operator — no org context"), and every sibling writer exempts
            # ``not org_id`` — ``record_embedding_usage`` included. Arming a tally
            # with no org would make the write's encodes non-empty and
            # unattributable, so ``flush_tally`` would fire an UNMETERED_INCREMENT
            # incident on EVERY stdio write that encodes — a permanent false alarm
            # about attribution on a lane that has no tenant BY DESIGN. Guarding
            # here matches the write-op metering below (`if org_id:`) and the
            # writer's own exemption contract.
            _offload = _mcp_post_write_offload_active(org_id) if org_id else False
            write = fn
            if _ep.get_ep_write_hook() is not None and _op_name in _GOVERNED_MCP_WRITE_OPS:
                def write(*a, **kw):
                    return _governed_mcp_write(fn, _op_name, a, kw)

            _write_t0 = _time.perf_counter()
            if org_id:
                try:
                    if _offload:
                        with _embed_metering.defer_sync_flush(), \
                                _spend_on_meted_raise_13829(org_id, _truth_carried):
                            result = write(*args, **kwargs)
                    else:
                        with _spend_on_meted_raise_13829(org_id, _truth_carried):
                            result = write(*args, **kwargs)
                except BaseException:
                    monitoring.record_write_stage(
                        "write", _time.perf_counter() - _write_t0,
                        op=_op_name, outcome="error")
                    raise
            else:
                try:
                    result = write(*args, **kwargs)
                except BaseException:
                    monitoring.record_write_stage(
                        "write", _time.perf_counter() - _write_t0,
                        op=_op_name, outcome="error")
                    raise
            monitoring.record_write_stage(
                "write", _time.perf_counter() - _write_t0, op=_op_name)
            # Metering (#681): best-effort, after successful write
            if org_id:
                try:
                    from tortoise.mcp_auth import _current_org_limits
                    limits = _current_org_limits.get() or {}
                except Exception:  # noqa: BLE001, RUF100
                    limits = {}
                _tier = limits.get("tier")

                def _bill_write_op():
                    try:
                        from tortoise.metering import record_write_ops
                        record_write_ops(org_id, tier=_tier)
                    except Exception as e:  # noqa: BLE001, RUF100 — never block
                        _alert_unmetered("mcp_write_op", org_id, e)

                if _offload:
                    _m0 = _time.perf_counter()
                    monitoring.submit_control_plane_best_effort(
                        _bill_write_op, pool="metering", op="mcp.write_op",
                        on_refused=lambda exc: _alert_unmetered(
                            "mcp_write_op", org_id, exc))
                    monitoring.record_write_stage(
                        "metering", _time.perf_counter() - _m0,
                        op=_op_name, outcome="queued")
                else:
                    _m0 = _time.perf_counter()
                    try:
                        _bill_write_op()
                    finally:
                        monitoring.record_write_stage(
                            "metering", _time.perf_counter() - _m0, op=_op_name)
                # #308 (R1): weighted point_create recording + evaluation. The
                # engine piggybacks R2 evaluation on the same call. Its OWN
                # best-effort block — an abuse-recording failure is not a dropped
                # increment and must never be reported as one (#3981).
                if abuse_weight is not None and not _abuse_off():
                    try:
                        n = (int(abuse_weight(result, args, kwargs) or 0)
                             if callable(abuse_weight) else int(abuse_weight))
                    except Exception:  # noqa: BLE001, RUF100 — never block
                        n = 0
                    if n > 0:
                        def _record_abuse():
                            try:
                                from tortoise import abuse as _abuse
                                _abuse.get_engine().record_point_create(org_id, n)
                            except Exception:
                                pass  # best-effort — never block the tool

                        if _offload:
                            _a0 = _time.perf_counter()
                            monitoring.submit_control_plane_best_effort(
                                _record_abuse, pool="abuse",
                                op="abuse.record_points",
                                on_refused=lambda exc: monitoring.log_abuse_hook_refused(
                                    "abuse.record_points"))
                            monitoring.record_write_stage(
                                "abuse", _time.perf_counter() - _a0,
                                op=_op_name, outcome="queued")
                        else:
                            _a0 = _time.perf_counter()
                            try:
                                _record_abuse()
                            finally:
                                monitoring.record_write_stage(
                                    "abuse", _time.perf_counter() - _a0,
                                    op=_op_name)
            # #17485 — EVERY MCP write door discloses a skipped cache fold here,
            # once, instead of per tool: the reply says record-only with the
            # figures the gate compared rather than looking like a folded write.
            try:
                from tortoise.sdk import _cache_fold_disclosure_payload
            except Exception:  # noqa: BLE001, RUF100 — never fail a committed write
                _disclosure = {}
            else:
                _disclosure = _cache_fold_disclosure_payload()
                with contextlib.suppress(Exception):
                    from tortoise.allowance_gate import clear_cache_fold_skipped

                    clear_cache_fold_skipped()
            if isinstance(result, dict) and not isinstance(result, _SafeError):
                from tortoise.sdk import _merge_cache_fold_disclosure

                # Merge even with no verdict: the helper also strips a tenant
                # prop in the server-owned disclosure namespace from the reply.
                return _merge_cache_fold_disclosure(result, _disclosure)
            return result
    return _gated


def _abuse_off() -> bool:
    try:
        from tortoise.abuse import abuse_disabled
        return abuse_disabled()
    except Exception:
        return True


def maybe_record_mcp_read(name: str, org_id: str, limits: dict | None,
                          *, dry_run: bool = False) -> None:
    """#308 (R3, scoping delta 11): read-velocity counting for non-write
    tools/call. Explicit write set (WRITE_TOOL_NAMES) — writes never count
    as reads. A ``dry_run=True`` preview of a write tool performs only READS,
    so it is metered as a read (the alternative is an un-metered enumeration
    channel that no read-velocity alert can see). key_id rides the limits
    ContextVar (Supabase resolutions carry it; registry resolutions may not →
    per-org counting only there). Best-effort: telemetry never breaks the
    tool call."""
    try:
        if not org_id or org_id == SELFHOST_ORG_ID or _abuse_off():
            return
        if name in WRITE_TOOL_NAMES and not dry_run:
            return
        from tortoise import abuse as _abuse
        _abuse.record_read((limits or {}).get("key_id"), org_id)
    except Exception:
        pass


def _scrub_error(msg: str) -> str:
    """#43 sanitize: strip hostnames, ports, passwords from error messages."""
    import re
    msg = re.sub(r'://[^@]*@', '://***@', msg)  # password in URI
    # `host=…` (any token) and a bare host after `at `/`to ` — the rule, its
    return _scrub_error_hosts(msg)  # stoplist and why they sit BELOW are below.


#: Envelope keys that are OURS, so the door's typed block cannot overwrite them.
#:
#: Why the typed block exists at all (#11231). A door refuses with a TYPED `detail` so a
#: client can branch on the class and read the wait instead of prose-matching the
#: sentence (REST publishes exactly that: `detail.code`, `detail.retry_after`). The MCP
#: twin used to keep only the sentence, so the same refusal told a REST caller what to
#: do and left an MCP agent unable to act: `retry shortly` with no number, and no field
#: naming the class. A refusal whose third part ("what to do") is unusable on the
#: surface it is printed on is the AX failure class #10183 names.
#:
#: ⛔ EVERY REMAINING KEY IS PROMOTED, not a hand-picked allowlist (review P2). A
#: whitelist (`scope`, `resource`, `used`, `limit`, `unit`, `retry_after`, `in_flight`)
#: silently dropped `estimate`/`estimated` from the capture points 402 — the very
#: REST/MCP asymmetry this exists to remove — and would drop the next field a door
#: adds. The detail is already the client-facing REST body, so carrying it whole is
#: parity, not exposure.
#:
#: `code` is reserved, deliberately. It already carries the NUMERIC JSON-RPC vocabulary
#: on this envelope (`ERR_QUOTA = -32006`), and the door's class is a STRING
#: (`ingest_rate_limited`) — one field cannot hold both without one meaning silently
#: changing (recorded at `tortoise_session_capture` and `docs/infra-runbook.md`
#: §4.1.1b). The string class travels as `error_code` instead, which is the house's
#: existing field for exactly this (the 503 `{error_code, message}` shape,
#: `selfhost_api`), so neither vocabulary moves.
#:
#: ⛔ AND THE SEAM'S OWN KEYS ARE RESERVED TOO (review P2). `_mcp_result_count` reads
#: `result`/`results`/`nodes` (`_MCP_RESULT_COLLECTION_KEYS`) to emit the scorecard's
#: `result_count`; a refusal detail carrying one of them would make a FAILED call
#: report a non-null count — a plausible wrong number in the series whose contract is
#: "exact or refused". No door sends one today; the reservation is what keeps the
#: promote-everything decision from ever letting it.
_ENVELOPE_RESERVED = frozenset({"error", "status", "message", "code", "error_code",
                                "result", "results", "nodes"})

#: How deep `_jsonable` will walk before answering a placeholder. A refusal detail is
#: flat in this repo; the bound is what makes a cyclic payload terminate instead of
#: raising `RecursionError` out of a failure handler (review P2).
_MAX_DETAIL_DEPTH = 8


def _jsonable(value: object, _depth: int = 0) -> object:
    """A JSON-serialisable copy of a refusal payload — NO container is repr'd.

    `json.dumps` knows `dict`, not `Mapping`, and `default=str` answers a shape it
    cannot serialise by RE-ENCODING ITS REPR — so a `MappingProxyType` nested one level
    down came out as `"{'code': 'x'}"` inside otherwise-valid JSON (review P2). This
    walks the structure itself: mappings and sequences become the matching JSON types,
    bytes are decoded, sets become lists, a non-finite float becomes its name
    (`"nan"`, `"inf"`) because strict JSON has no such literal, and only a leaf that
    is none of those is `str()`-ed.
    """
    if _depth > _MAX_DETAIL_DEPTH:
        return "…(nested too deep to render)"
    if isinstance(value, Mapping):
        return {_detail_key_text(k): _jsonable(v, _depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v, _depth + 1) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, float) and not math.isfinite(value):
        # `json.dumps` emits bare `NaN`/`Infinity`, which `JSON.parse` rejects — the
        # message must stay PARSEABLE, so the value travels as its name (review P2).
        return str(value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def _detail_key_text(key: object) -> str:
    """A mapping KEY as JSON text — a tuple key becomes `["a", "b"]`, not `('a', 'b')`."""
    if isinstance(key, str):
        return key
    return json.dumps(_jsonable(key), ensure_ascii=False)


def _render_detail(detail: object) -> str:
    """Render a caught ``detail`` as the ONE message string on an agent surface.

    ⛔ NEVER ``str(detail)`` ON A CONTAINER. A dict stringifies to a Python repr with
    `'` quoting that no agent's parser reads, and it buries the sentence the refusal
    was worded as. Measured on this surface (#11231): a message-less structured
    detail reached the caller as
    ``{'code': 'ingest_rate_limited', 'scope': 'org', 'retry_after': 42}`` — and
    `tortoise_graph_set_recording` published one unconditionally.

    Order: a STRING detail is the message; a mapping's own ``message`` (or ``error``)
    is the message; any other mapping or SEQUENCE is rendered as **JSON** — parseable
    by the caller, which is the whole difference between a repr and a payload. A list
    matters on its own: it is exactly FastAPI's ``detail`` for a 422 validation error,
    and it was a repr under the old ``str(detail)`` too.

    No container reaches `str()`: `_jsonable` walks it first, bytes included. `str()`
    is reached only for a NON-container leaf (an int, `None`, an arbitrary object whose
    only readable form is its own `__str__`).

    The message branches are why a well-worded refusal keeps its exact sentence on
    the wire (that is the #12992 convention, now enforced here rather than assumed).

    ⛔ AND IT NEVER RAISES (review P2). It runs INSIDE an ``except`` arm, so an escape
    replaces the refusal with an unhandled exception — the opposite of the job. A
    virtual ``Mapping`` (registered, so the ABC's ``get``/``items`` mixins are absent)
    or a mapping whose ``items()`` yields non-pairs used to do exactly that; whatever
    defeats the reader now degrades to a named placeholder.
    """
    try:
        return _render_detail_text(detail)
    except Exception:  # the one place a broad catch is the point
        return f"<unrenderable {type(detail).__name__} detail>"


def _render_detail_text(detail: object) -> str:
    """`_render_detail`'s body — split out so the guard above covers every branch."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, Mapping):
        for key in ("message", "error"):
            value = detail.get(key)
            if isinstance(value, str) and value:
                return value
    if isinstance(detail, (Mapping, list, tuple)):
        return json.dumps(_jsonable(detail), ensure_ascii=False)
    return str(_jsonable(detail))


def _detail_envelope(status: int, detail: object) -> dict:
    """The failure envelope for a caught ``detail``: a sentence plus its typed facts.

    ``error`` is always the rendered message (see `_render_detail`); every other key the
    door's ``detail`` carries is published beside it (see `_ENVELOPE_RESERVED` for what
    cannot be), and omitted when the detail does not carry it — an untyped refusal keeps
    the shape it always had.

    ⛔ THE CLASS COMES FROM EITHER HOUSE KEY (review P2). ``code`` is what the capture
    door and ``quota`` publish; ``error_code`` is what ``hosted_api`` publishes at the
    control-plane 503s — including ``_capture_control_plane_unavailable``, which is
    wired onto the capture path. Promoting only ``code`` dropped the class from that
    one, so the surface whose whole purpose is branchability could not be branched on.
    """
    out: dict = {"error": _render_detail(detail), "status": status}
    if not isinstance(detail, Mapping):
        return out
    # ⛔ THE TYPED BLOCK IS GUARDED TOO (review P2). `_render_detail` is total, but this
    # body reads the SAME mapping with `.get`/`.items` — and a refusal handler that
    # raises replaces the refusal with a crash. A payload that defeats the reader loses
    # its typed block; the sentence survives, which is the whole point of `error`.
    try:
        code = detail.get("code")
        if not (isinstance(code, str) and code):
            code = detail.get("error_code")
        if isinstance(code, str) and code:
            out["error_code"] = code
        for key, value in detail.items():
            if isinstance(key, str) and key not in _ENVELOPE_RESERVED:
                # ⛔ NORMALISED, LIKE THE MESSAGE (review P2): a raw non-JSON value here
                # (`bytes`) makes the MCP seam's own serialisation raise `ToolError`, so a
                # REFUSAL reaches the client classified as a crash. Both halves of one
                # envelope must be renderable.
                out[key] = _jsonable(value)
    except Exception:  # the second place a broad catch is the point
        return out
    return out


class _SafeError(dict):
    """Failure result from :func:`_safe` (transport, auth, quota, exception).

    A ``dict`` *subclass*, deliberately not a plain dict. A successful SDK
    write returns the created node's own property dict, which may contain a
    user-supplied key literally named ``"error"`` — so key presence cannot
    distinguish "the call failed" from "the call succeeded and the user has a
    prop called error". Gating on ``"error" not in result`` therefore silently
    dropped the onboarding observation for such writes (#3926). Gate on
    ``isinstance(result, _SafeError)`` instead.

    As a dict subclass the value still indexes, compares, and serializes
    exactly as the plain error dict did — the wire shape is unchanged.

    ⚠️ Two separate questions, two separate gates — do not collapse them:

    * INSIDE a tool body, "did this call fail?" is answered by
      ``isinstance(result, _SafeError)`` (#3926). Key presence is wrong there
      because a SUCCESSFUL write's props may carry a user key named ``error``.
    * AT the telemetry seam (``_wrapped_call_tool``), the type no longer exists:
      FastMCP reserializes the payload (``pydantic_core.to_jsonable_python``),
      so a real failure arrives as a plain dict. The failure is therefore
      recorded HERE, on construction — the one moment the type is known — and
      matched by value at the seam. Zero wire change; see
      ``_dispatch_safe_failures`` (#8135).
    """

    __slots__ = ()

    def __init__(self, payload=None, **kwargs):
        super().__init__(payload if payload is not None else {}, **kwargs)
        # Registered on EVERY construction, so the seam's discriminator is the
        # TYPE rather than a list of the call sites that happen to build it —
        # a tool that answers with an `_SafeError` of its own is covered too.
        # Outside a dispatch this is a no-op (see `_note_safe_failure`), which
        # keeps `_safe`'s behaviour identical for every non-MCP caller.
        _note_safe_failure(self)


def _is_hosted_mcp() -> bool:
    """True when this tool call is a HOSTED MULTI-TENANT request (#16026).

    The boundary this module applies is hosted-only, and the test must be the
    same three-way test the rest of the file uses for "is this a tenant
    request": the HTTP transport, with a real org — stdio (local/dev), unset
    context, and ``SELFHOST_ORG_ID`` are all NOT hosted, and every one of them
    keeps the raw passthrough the SDK contract promises (#2335 WI-2).

    ⛔ ``_transport_mode == "http"`` ALONE is not enough: the self-host daemon
    also serves HTTP, and stamping ``SELFHOST_ORG_ID`` on it is exactly how it
    says "no tenant boundary here".
    """
    return (_transport_mode.get() == "http"
            and _current_org_id.get() not in (None, "", SELFHOST_ORG_ID))


_GOVERNED_MCP_ENTITY_OPS = frozenset({
    "create_entity", "_create_point", "_diary_write",
    "_create_subject", "_create_object", "_create_event", "_create_document",
})
_GOVERNED_MCP_WRITE_OPS = _GOVERNED_MCP_ENTITY_OPS | frozenset({
    "ingest_knowledge", "write_question", "record_decision",
})


def _mcp_write_refusal(exc):
    if isinstance(exc, _ep.EPWriteQuarantinedError):
        return _SafeError(exc.as_dict())
    return _SafeError({"error": "Write denied by policy.", "status": 403})


def _governed_mcp_write(fn, operation, args, kwargs):
    """Run inside the authenticated, quota-checked write worker.

    The session and checkpoint writers report individual IDs at persistence.
    Decision receipts contain both new IDs and references to existing items.
    Only report newly written items.
    """
    if operation == "ingest_knowledge":
        # Authorize the reference and persisted metadata before fetching or
        # decoding. The SDK checks the actual document and reports new points
        # at creation. Receipt IDs also include existing points and must never
        # be used for scoping.
        reference = kwargs.get("url") or kwargs.get("content_base64")
        if kwargs.get("filename") and kwargs.get("text"):
            # Inline tables are condensed to a brief before document ingestion.
            reference = kwargs["text"]
        if reference:
            meta = {
                k: kwargs[k]
                for k in ("title", "source_url", "doc_id", "source_kind", "document_kind", "date", "domain", "topics", "summary")
                if kwargs.get(k) not in (None, "", [])
            }
            pre_text = (
                f"{reference}\n{json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)}"
                if meta else reference
            )
            _ep.check_ep_write(pre_text)
        return fn(*args, **kwargs)
    elif operation == "mine_conversation":
        meta = {}
        if len(args) >= 2 and args[1] not in (None, ""):
            meta["source_id"] = args[1]
        for k, v in kwargs.items():
            if k != "on_point_written" and v is not None and v != "" and v != [] and v != {}:
                meta[k] = v
        content = (
            f"{args[0]}\n{json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)}"
            if meta else args[0]
        )
    elif operation == "record_decision" and len(args) >= 4 and args[3]:
        content = args[3]
    else:
        content = json.dumps({"args": args, **kwargs}, ensure_ascii=False, sort_keys=True, default=str)

    target = _ep.check_ep_write(content)

    reported: set[str] = set()

    def report_point(item_id):
        if item_id in reported:
            return
        reported.add(item_id)
        _ep.notify_ep_write("item_written", item_id=item_id, content=content,
                            target_scope_id=target)

    if operation == "mine_conversation":
        # Derived events use transcript scope. Keep a caller's point callback independent.
        kwargs["_on_transcript_item"] = report_point
    if operation in ("write_question", "record_decision") or operation in _GOVERNED_MCP_ENTITY_OPS:
        token = _ep._QUESTION_EVIDENCE_WRITER.set(report_point)
        try:
            receipt = fn(*args, **kwargs)
        finally:
            _ep._QUESTION_EVIDENCE_WRITER.reset(token)
    else:
        receipt = fn(*args, **kwargs)
    if (
        operation != "mine_conversation"
        and operation not in _GOVERNED_MCP_ENTITY_OPS
        and isinstance(receipt, dict)
        and not isinstance(receipt, _SafeError)
    ):
        ids = [receipt.get(key) for key in ("id", "decision_id", "event_id")]
        for key in ("point_ids", "event_ids"):
            ids.extend(receipt.get(key) or [])
        for item_id in dict.fromkeys(i for i in ids if isinstance(i, str) and i):
            report_point(item_id)
    return receipt


def _safe(fn, *args, **kwargs):
    """Call fn; return an _SafeError on exception instead of raising.

    #329: QuotaExceededError → {"error", "code": ERR_QUOTA}; QuotaCheckError
    → {"error", "code": ERR_QUOTA_SERVER} (fail-closed counting).

    Transport-aware auth gate (#236). Fail-closed: if _transport_mode is None
    (unset/misconfigured) ALL operations reject. HTTP mode trusts transport-level
    auth (OrgResolutionMiddleware 401'd pre-dispatch). Stdio mode keeps the
    dev-mode gate. NEVER depends on is_dev_mode() alone — it returns True in
    hosted production (TORTOISE_API_KEY unset), which would silently bypass auth.
    """
    mode = _transport_mode.get()
    if mode is None:
        return _SafeError({
            "error": (
                "Authentication required. MCP transport mode not initialized."
            )
        })
    if mode == "http":
        pass  # auth enforced at transport (OrgResolutionMiddleware)
    elif mode == "stdio":
        if not _is_dev_mode():
            return _SafeError({
                "error": (
                    "Authentication required. The MCP stdio transport cannot "
                    "carry auth tokens, so TORTOISE_API_KEY disables stdio. "
                    "Options: (1) self-hosted authenticated MCP — run "
                    "'tortoise serve --http' (tenant mode; bootstrap a key with "
                    "'tortoise key create'); (2) hosted — point your MCP client "
                    "at https://api.premiselabs.co/mcp/ with 'Authorization: "
                    "Bearer <tt_key>'; (3) local stdio dev mode — unset "
                    "TORTOISE_API_KEY."
                )
            })
    else:
        # Unknown transport mode — fail-closed (code-review fix)
        return _SafeError({"error": f"Unknown MCP transport mode: {mode!r}"})
    try:
        result = fn(*args, **kwargs)
        return result
    except (_ep.EPWriteQuarantinedError, _ep.EPWriteDeniedError) as exc:
        return _mcp_write_refusal(exc)
    except _ep.ActionDeniedError as exc:
        return _SafeError({"error": exc.detail, **exc.as_dict()})
    except _QueryOmitted:
        # #16154: a private omission from an already-refused exchange is not an
        # SDK failure — never record an error/fault for it.
        raise
    except Exception as e:
        monitoring.record_error()
        from tortoise.exceptions import BundleValidationError
        from tortoise.quota import QuotaCheckError, QuotaExceededError
        if isinstance(e, BundleValidationError):
            # A2: dedicated branch BEFORE the generic — violations survive
            # the MCP boundary INTACT (E2E-12.1/E2E-15(c)); the wire shape is
            # {error: <first message>, code: ERR_BUNDLE_INVALID, violations}.
            # REVIEW-FIX P2: message content scrubbed (#43) — violation
            # messages echo client-controlled refs/endpoints that could carry
            # URIs with credentials; structure (section/index/message keys)
            # survives intact.
            scrubbed = [{**v, "message": _scrub_error(v["message"])}
                        for v in e.violations]
            return _SafeError({"error": _scrub_error(str(e)),
                               "code": ERR_BUNDLE_INVALID,
                               "violations": scrubbed})
        if isinstance(e, QuotaExceededError):
            # #18102: a real Free-plan refusal carries the structured billing
            # destination (and the figures the gate compared) beside the
            # existing numeric JSON-RPC code. Non-Free/refused-without-context
            # shapes keep the historical two-key envelope byte-identical.
            from tortoise.quota import quota_refusal_payload

            detail = quota_refusal_payload(e)
            out = {"error": str(e), "code": ERR_QUOTA}
            if detail.get("billing_url"):
                out["error_code"] = detail.get("code")
                for key in ("billing_url", "resource", "used", "limit",
                            "estimate", "estimated", "feature",
                            "current_tier"):
                    if detail.get(key) is not None:
                        out[key] = detail[key]
            return _SafeError(out)
        # Epic 903-C11 (#1249): BudgetExceededError (full-mode dream budget
        # unsatisfiable — C6) is quota-class → ERR_QUOTA.
        from tortoise.exceptions import BudgetExceededError
        if isinstance(e, BudgetExceededError):
            return _SafeError({"error": str(e), "code": ERR_QUOTA})
        if isinstance(e, QuotaCheckError):
            # #16026: the counting fault's own text names the store, the query or
            # the plan table — a server-side fact. Hosted fails closed with a ref
            # (the text goes to the log beside it); self-host/stdio keeps the raw
            # message, which an operator there can act on.
            if not _is_hosted_mcp():
                return _SafeError({"error": str(e), "code": ERR_QUOTA_SERVER})
            from tortoise.hosted_errors import record_hosted_fault

            _ref = record_hosted_fault(
                surface="mcp_quota_check", raw=e,
                org_id=_current_org_id.get())
            return _SafeError({
                "error": ("The operation was not performed: this team's plan "
                          f"limits could not be read ({_ref}). Try again in a "
                          "moment, or quote the reference if you report this."),
                "code": ERR_QUOTA_SERVER,
                "error_ref": _ref,
            })
        from tortoise.exceptions import Phase2Error
        if isinstance(e, Phase2Error):
            # A2: Phase-2 failure — {error, batch_id} with NO code (distinct
            # from Phase-1's ERR_BUNDLE_INVALID); the batch_id lets the agent
            # audit the partial commit before re-sending (cycle-23/24 pin).
            # REVIEW-FIX P2: message scrubbed (#43).
            return _SafeError({"error": _scrub_error(str(e)),
                               **({"batch_id": e.batch_id} if e.batch_id else {})})
        # #9494: a symbol-shaped failure (`cannot import name '_ledger_record'
        # from 'tortoise.sdk'`) names the CODE, which sends the reader into
        # `sdk.py` — where the symbol is defined and correct. When the drift is
        # MEASURED, answer with it plus the fix (restart the server); when it is
        # not, this branch changes nothing and the ImportError keeps reading as
        # the real code defect it is.
        hint = _code_freshness.staleness_hint(e)
        # #16026: a symbol-drift hint names our own module/function — a
        # server-side fact with no action a tenant can take. Hosted therefore
        # falls through to the boundary below, while self-host/stdio keeps the
        # full hint, which is written FOR them. The hosted arm passes the hint
        # into the fault record, so the one MEASURED drift diagnosis (#9494) is
        # still in front of the operator — it is a derived string, not an
        # exception attribute, so it cannot be recovered from `e`.
        if hint is not None and not _is_hosted_mcp():
            return _SafeError({"error": f"{_scrub_error(str(e))}\n\n{hint}",
                               "stale_server": True})
        # #15761 Slice 3: the tabular parser raises a TYPED refusal carrying the
        # surface code it wants (ERR_INVALID for a malformed/unsupported
        # payload, ERR_QUOTA for one that is well-formed but over a bound). Read
        # it here rather than re-deriving the class from the message text: a
        # message-shaped classification is the "reads as success" failure the
        # #9494 hints above exist to avoid.
        from tortoise.tabular_ingest import TabularIngestError
        if isinstance(e, TabularIngestError):
            return _SafeError({
                "error": _scrub_error(str(e)),
                "code": ERR_QUOTA if e.code == "ERR_QUOTA" else ERR_INVALID,
            })
        # #15761 Slice 2: the document arm carries the same contract — a typed
        # refusal whose `code` decides the surface token and whose `reason` is one
        # of a CLOSED set (a scanned PDF stays `scanned_pdf_no_text` at the
        # boundary, because that is the token a caller can act on; "cannot parse"
        # is not).
        from tortoise.document_ingest import DocumentIngestError
        if isinstance(e, DocumentIngestError):
            payload = {
                "error": _scrub_error(str(e)),
                "code": ERR_QUOTA if e.code == "ERR_QUOTA" else ERR_INVALID,
            }
            if e.reason:
                payload["reason"] = e.reason
            return _SafeError(payload)
        # ── the hosted multi-tenant boundary (#16026) ─────────────────────────
        # Everything above is a caller-actionable refusal we WORDED (a bundle
        # violation, a quota, a parser's typed reason) — those keep their text on
        # every transport. Everything below is a catch-all.
        if _is_hosted_mcp():
            from tortoise.hosted_errors import (
                has_internal_error_markers,
                record_hosted_fault,
            )
            # ⛔ The ``ValueError`` split is the one thing that must NOT be a
            # blanket fail-closed: ``ValueError`` is how the SDK reports invalid
            # USER INPUT (a malformed field, an unknown state, a bad enum) — 327
            # call sites' worth. Those sentences are the agent's only route to
            # fixing its call, so they stay readable. A ``ValueError`` that names
            # our infrastructure or carries an exception-shaped message is a
            # server-config fault wearing the same class, and THAT fails closed.
            # ⛔ AND the user-input half may quote the CALLER'S OWN url or path
            # (`ValueError(f"Source {url} does not exist")`), which is not
            # evidence that the text is ours — hence
            # `ignore_url_and_path_shapes=True`. What still fails closed is a
            # server fact: a `TypeName:` message, a provider key name, a
            # `TORTOISE_*` switch.
            if isinstance(e, ValueError) and not has_internal_error_markers(
                    str(e), ignore_url_and_path_shapes=True):
                return _SafeError({"error": _scrub_error(str(e))})
            _ref = record_hosted_fault(
                surface="mcp_tool_exception",
                raw=f"{e}\n\n{hint}" if hint is not None else e,
                org_id=_current_org_id.get(),
                extra_tags={"code_freshness": hint} if hint is not None else None,
                exc_info=True)
            return _SafeError({
                "error": ("The operation could not be completed on the "
                          f"server ({_ref}). Retry it — if this continues, "
                          "quote the reference when you report it."),
                "error_ref": _ref,
            })
        msg = _scrub_error(str(e))
        return _SafeError({"error": msg})


def _scrub_analyze_answer(answer: str) -> str:
    """#329: boundary scrub for analyze() answers — strip common internals.

    analyze() already redacts its own error paths; this is defense-in-depth
    against future regressions (paths, hostnames, credentials). KEPT with the
    archived `tortoise_analyze` handler (#11609 batch 1 review P2) — see the note
    above `_ANALYZE_LLM_BUDGET`.
    """
    import re
    answer = re.sub(r"://[^@\s]*@", "://***@", answer)
    answer = re.sub(r"(?P<pre>[/\\])\w+\.(?:db|jsonl|log)(?=[\"'\s,)])", r"\g<pre>***", answer)
    return answer[:2000]


# #329: quota error codes. NOTE: the ERR_* namespace is split — the
# auth-side codes (ERR_UNAUTHORIZED/-32001, ERR_RATE_LIMIT/-32002,
# ERR_EXCLUDED/-32004, ERR_REGISTRY/-32005, ERR_SUSPENDED/-32006) live in
# mcp_auth.py; the quota + tool-validation codes live HERE in mcp_server.py.
# Pre-existing collision: ERR_QUOTA=-32006 (here) vs ERR_SUSPENDED=-32006
# (mcp_auth) — tracked as a follow-up (client cannot distinguish the two).
ERR_QUOTA = -32006
ERR_QUOTA_SERVER = -32007
# A2: Phase-1 bundle validation failure (carries .violations).
ERR_BUNDLE_INVALID = -32008
# Application-defined pre-SDK param errors (tool-level validation that never
# reaches the SDK): invalid granularity / promotion_policy on tortoise_ingest
# return {error, code: ERR_INVALID} naming the valid values (E2E-8.3 pin).
ERR_INVALID = -32003
# #13173 Step 2: a same-key write is still in flight — retryable conflict, NOT
# a malformed-argument refusal (ERR_INVALID would tell clients not to retry).
ERR_IDEMPOTENCY_IN_FLIGHT = -32010
# The idempotency ledger's cross-process lock could not be established (fail
# closed) — retryable, never a successful unkeyed fallback.
ERR_IDEMPOTENCY_STORE_UNAVAILABLE = -32011
# A stale primary claim has an unknown commit outcome — NOT retryable blindly.
ERR_IDEMPOTENCY_AMBIGUOUS = -32012


# #1486 (code-review P1): server-managed node properties tenant props must
# never set. is_episodic is the points-quota discriminator (quota.py counts
# only `is_episodic IS NULL OR = false` points) — a tenant setting it true
# would exclude their points from the quota (unlimited points past the
# paid-tier cap). sourcePath/source_path/id are the pre-existing #329
# denylist. The MCP tools reject these AT THE BOUNDARY (before the `**props`
# unpack can bind the SDK's explicit server-managed params); the SDK's
# _sanitize_props reject is the fail-closed backstop.
_SERVER_MANAGED_PROPS = frozenset({  # #3947: envelope capture directive (not a tenant prop)
    "is_episodic", "sourcePath", "source_path", "id", "_server_id", "outdated", "contains_session",
    "provenance_source_url", "provenance_source_kind",
    "_provenance_source_url", "_provenance_source_kind",
    # #5196 round 3: the index-merge run token is written to the node by
    # `_upsert_source`'s `run_clause`, so it is DECLARED — but it is
    # server-minted and must stay caller-unsettable. Declaring it without
    # refusing it here made it writable through `tortoise_update_entity`
    # (measured: accepted, journalled, and surviving `rebuild_all`).
    "__runId",
    # #5196 round 5: the PARAMETER spelling of the same token. The MCP tool
    # splats caller `props` into `create_source(**props)`, where this key binds
    # the parameter that writes `s.__runId` — closing only the property name left
    # this door open (measured: a forged token landed on a node).
    "_merge_run_id",
    # #5004: the embedding's journal IDENTITY keys are server-minted. Rejected
    # at this boundary AND in `sdk._sanitize_props` (the fail-closed backstop).
    # `embedding` ITSELF is deliberately NOT here — `create_point` has a
    # recorded decision (PR #3018 review P2) that a caller-supplied vector is
    # stored verbatim; the writer marks it `embedding_verbatim` instead.
    "embedding_model", "embedding_revision", "embedding_text_hash",
    "embedding_verbatim", "embedding_preserved",
    # #11821 P0: the journal payload's vector-WIDTH marker is writer-minted for
    # the same reason as the identity stamps — a caller-set `f32`/`f64` would
    # declare a width the text does not have, which is exactly the claim a later
    # width/base64 migration would act on.
    "embedding_width",
    # #17426: payload-only omission marker for PointPromoted snapshots.
    "embedding_omitted",
    # #8488 scope 1: the enriched text a turn's vector describes (schema A′ on
    # #8932) is writer-minted by the capture path and replayed from the
    # journaled snapshot; no `PointRevised` arm carries a caller-set value, so
    # accepting it here would persist live and vanish on a rebuild.
    "embeddingText",
    # #16224: the connector event's stable Object id (`targetObjectId`) is a
    # server-managed replay coordinate, not a tenant prop. Refusing it here AND
    # in `sdk._sanitize_props` (the fail-closed backstop) matches the two
    # discriminators above.
    "targetObjectId",
    # #17488: merge provenance is written only by approve_merge /
    # reverse_entity_merge through the internal provenance door.
    "merge_receipt", "merge_history",
    # #16527: the sibling connector SOURCE reference coordinate
    # (`sourceObjectId`) wires `(Source)-[:references]->(Object)` when the
    # event folds; a tenant able to set it could forge that edge onto any
    # Object. Same two-layer refusal as `targetObjectId`.
    "sourceObjectId",
    # #17495: alias/external-id provenance and merge-history/receipt fields are
    # server-managed; only internal merge writers may set them. Refusing them at
    # the MCP boundary prevents provenance rewriting from exposing private-scope
    # aliases or forging a merge receipt.
    "aliasSources", "alias_sources", "externalIdSources", "external_id_sources",
    "canonicalSources", "canonical_sources",
    "mergeHistory", "_mergeHistory",
    "mergeReceipt", "_mergeReceipt",
    "_merge_history", "_merge_receipt",
    # #3998 (D30): the absent-raw state is server-managed — minted only by
    # `_upsert_source`'s fixed clauses and validated by `validate_raw_state`.
    # The SDK rejects these on a `:Source` through the generic entity route
    # (`sdk._update_entity`); this is the fail-closed boundary in front of it,
    # so the rejection happens before the write is attempted. Without it a
    # tenant could `rawState=None` to CLEAR a recorded absence — silently
    # resurrecting a raw the record says is gone — or persist an unvalidated
    # `rawState='banana'`.
    "rawState", "rawStateAt", "raw_state",
    # #5256: the `extractedFrom` READ-VERSION anchor and its Point node carrier
    # are server-derived (read from the :Source on the live path and carried in
    # the Point's journaled snapshot). A tenant setting either would forge
    # provenance and break live/replay parity. Rejected on ALL spellings, at
    # this boundary AND in `sdk._sanitize_props` (the fail-closed backstop).
    "sourceVersion", "sourceVersions", "sourceVersionTransit",
    # #7704: the fold's accumulated ref SET is the same class of record —
    # server-minted by `_fold_source_evidence`, journalled on the Point's
    # snapshot, and re-derived into `extractedFrom` edges on replay. A tenant
    # setting it would put the payload's edges ahead of its writes. Entered here
    # as the fail-closed boundary IN FRONT of `sdk._sanitize_props` (its
    # backstop), matching the sibling keys' registration at every home.
    "extractedFromAll",
    # #10010: the FOLD's record FLAG is the same class of record — server-minted
    # by `_fold_source_evidence` onto the snapshot it re-emits, and read by the
    # replay's recreate anchor (`projection.record_is_evidence_fold`) to tell a
    # fold from a creation. A caller value would be a forged replay decision; the
    # entry here is the fail-closed boundary in front of `sdk._sanitize_props`
    # (its backstop), matching the sibling keys' registration at every home.
    "evidence_fold",
    # #3644 / PR #8016 code-review ISSUE 1: the version's TRANSITION facts are
    # server-minted/journalled and name a `:Source` transition — they can never
    # be a legitimate caller prop on ANY entity, so they belong in this
    # entity-agnostic set. They are ALSO rejected by `create_source`'s own
    # `**props` guard and by `_update_entity`'s `_SOURCE_SERVER_MANAGED_PROPS`
    # (both in sdk.py); this boundary entry is the fail-closed check IN FRONT of
    # them, so the write is refused before it is attempted. The hazard the
    # pair closes: a caller `previousValidTo` reaching the `SourceVersioned`
    # emit's explicit `previousValidTo=` keyword through the payload splat
    # would `TypeError`, and the swallowed exception would DROP the record while
    # the live node moved (fail-open, live != replay).
    #
    # ⛔ `validFrom`/`validTo`/`valid_to` are deliberately NOT in this set.
    # This helper is ENTITY-AGNOSTIC — it is the choke point for every MCP
    # entity tool, including `tortoise_create_point`/`tortoise_update_point`,
    # for which those ARE first-class caller props (§4.7 keeps the Point
    # column caller-writable; `sdk._refuse_inverted_point_window`'s docstring
    # states it). Listing them here refused a legitimate Point temporal write
    # at the boundary — a regression this PR introduced (PR #8016 code-review
    # ISSUE 1: measured `props={"validFrom": …}` → `-32003`, origin/main did
    # not carry the keys). The `:Source` window is guarded where it belongs —
    # on the Source routes, both fail-closed before any write:
    #   * `sdk.create_source` rejects the window/transition keys in its
    #     `**props` (sdk.py, before `ev` is built);
    #   * `sdk._update_entity` rejects them on a reachable `:Source` through
    #     `_SOURCE_SERVER_MANAGED_PROPS` (sdk.py).
    # Both raise before the write and surface as a structured error through
    # `_safe`, so the MCP Source routes stay closed without a denylist that
    # also closes the Point route.
    "previousValidTo", "previousContentHash",
    # #6151 review round 6 P1: the belief quartet + the #2199 birth marker are
    # server-managed on `tortoise_create_point` too. `tortoise_create_point`
    # does `merged = dict(props or {})` and splats it into
    # `sdk.create_point(**merged)`, and `sdk._sanitize_props` now refuses the
    # quartet UNGATED — this boundary entry refuses it BEFORE the write is
    # attempted (the fail-closed check IN FRONT of the backstop), matching the
    # `embedding_*`/`rawState` pattern above. `credibility` is deliberately NOT
    # here: it is a documented `create_point`/`mitigate_operator` input and the
    # SDK validates + accounts it. Harm the quartet closes at birth:
    # `ep_alpha=10.0` on a `baseline_set=True` row persisted a FROZEN prior a
    # real T1 source could never move, and `baseline_source='system-default'`
    # forged the #2199 provision.
    "ep_alpha", "ep_beta", "baseline_set", "baseline_source",
    "baseline_system_default",
    # #13207: the record's own names for the author-set prior. Same class — the
    # dedicated writers (`create_point(credibility=…)`, `set_point_baseline`)
    # own them, and a caller who forges them writes a "record prior" the EP
    # scalars beside it contradict. Refused BEFORE the write is attempted, with
    # `sdk._sanitize_props` as the fail-closed backstop on the direct route.
    "baseline_alpha", "baseline_beta",
    # #7936 (review P2): the event-name-stub DISCRIMINATOR. `_event_plain_merge`
    # marks its three name stubs `_stub=true` ON CREATE and
    # `_upsert_object`/`_upsert_subject` CLEAR it on adoption; the
    # first-registration probe in `sdk._create_entity` excludes marked nodes, so
    # a later `create_entity` for the name still journals its
    # `ObjectRegistered`/`SubjectAdded`. A caller able to write it can FORGE the
    # exclusion and silently stop the registration being journaled — measured
    # before this entry: `tortoise_update_entity(<stub id>, _stub=False)` was
    # accepted, journalled as an `EntityMutated` (surviving `rebuild_all`), and
    # the following `create_entity` skipped `ObjectRegistered` — the node then
    # vanished on rebuild and live != replay. Refused here BEFORE the write is
    # attempted, with `sdk._sanitize_props` as the fail-closed backstop for the
    # direct SDK route (the same two-layer shape as `__runId`/`baseline_*`).
    "_stub",
    # Lane L5 (#5097 review P1): the CAPTURE-COMPLETION discriminator is the
    # same shape one lane over. `sdk._upsert_source` reads it as a PARAMETER:
    # it suppresses the ON CREATE arm's creator-only defaults
    # (`id`/`version`/`externalId`) and widens the `:Source` passthrough to
    # `_SOURCE_CAPTURE_REPLAY_PROPS` (the capture writer's
    # `sessionId`/`capturedAt`/`eventId`). A tenant able to write it can forge
    # capture provenance AND strip a node's identity props, and the key rides
    # the journal so a rebuild restores the forgery (measured on the review
    # head through `tortoise_create_source(props={...})`). Refused here BEFORE
    # the write is attempted; `sdk.create_source` refuses it in its own
    # `**props` guard and `sdk._sanitize_props` is the direct-SDK backstop.
    "_stub_completion",
    # #9710: the record-only COLUMN spelling of the same discriminator (the
    # boundary matches on the SNAKE form, so this also catches `stubCompletion`).
    "stub_completion",
    # #9451: the sibling key on the same record — `True` states that the record's
    # `ingestedAt` is the instant the live write STORED (read back off the node)
    # rather than the capture clock, which is what licenses `_upsert_source`'s ON
    # MATCH arm to apply it. Forging it lets a tenant move a `:Source`'s
    # `ingestedAt` on replay (and out of the recency computation), so the same
    # three refusals as `_stub_completion`: MCP here, `sdk.create_source`'s own
    # `**props` guard, and `sdk._sanitize_props` as the direct-SDK backstop. The
    # ONE producer is `sdk._materialize_session_source`'s trailing `_emit_event`.
    "_ingestedAtStored",
})


# #2600: client-supplied actor claims are STRIP-AND-IGNORE (never a 4xx —
# the server owns attribution). Imported from tortoise/sdk.py — single
# source of truth (#2664 code-review P2: no duplicate frozenset drift).
# authoredBy is deliberately NOT here (pre-existing client author-label
# residual).


def _reject_server_managed_props(props: dict | None) -> str | None:
    """Strip client-forged actor claims, then reject remaining server-managed
    fields (#329/#1486). Returns an error message or None."""
    # #2600: strip + ignore FIRST — never stored, never a 4xx. Runs inside
    # this single choke point (11 tool call sites) so no per-tool strip is
    # missed. Guard None (optional props= kwargs on entity tools call with
    # no props dict).
    # In-place pop is the contract here: call sites ALWAYS pass a fresh
    # per-request dict (`props = _parse(props)` above each call — never a
    # shared/cached object), and the function returns only an error string,
    # so the stripped dict MUST be the caller's own for the strip to reach
    # storage. (Unlike sdk._sanitize_props, which copies and returns the
    # cleaned dict.) A warning is logged when a client-supplied actor key is
    # stripped, matching the SDK backstop's log evidence.
    if not props:
        return None
    for k in _RESERVED_ACTOR_PROPS:
        if k in props:
            _log.warning(
                "ignoring client-supplied %r at MCP boundary", k)
            props.pop(k)
    # ⛔ #13207: matched on the SNAKE FORM, not the literal spelling. The record
    # resolves a prop key through `record_projection.snake()`, so the camelCase
    # alias reaches the same `public.point` COLUMN as its snake spelling — a
    # spelling list let `baselineAlpha` through this boundary (measured: the
    # snake form was refused and the camel form was ACCEPTED, and the record then
    # held a forged author prior the rebuild hydrated into `ep_alpha`).
    from tortoise.record_projection import snake as _snake  # local: import weight
    # ⛔ Use the UNDERLYING string of a `str` subclass: a subclass can
    # override `__hash__`/`__eq__` so set membership misses while JSON
    # serializes the plain key the fold then reads.
    # Iterate the underlying table (`dict.items`) so a dict subclass hiding
    # entries from __iter__/keys cannot slip them past this boundary while
    # JSON still serializes them (#16527 review round 5).
    def _items(mapping):
        if isinstance(mapping, dict):
            return dict.items(mapping)
        if isinstance(mapping, Mapping):
            return Mapping.items(mapping)
        return ()

    bad = set()
    for k, _ in _items(props or {}):
        if not isinstance(k, str):
            continue
        text = str.__str__(k)
        if (text in _SERVER_MANAGED_PROPS
                or _snake(text) in _SERVER_MANAGED_PROPS):
            bad.add(text)
            continue
        # A str-subclass key can have innocent CONTENT while its hash/__eq__
        # make Python dict lookup match a managed name (and JSON writes the
        # content). Refuse it by the managed name it aliases (#16527).
        if type(k) is not str:
            for managed in _SERVER_MANAGED_PROPS:
                if _key_matches(k, managed):
                    bad.add(managed)
                    break
    # The Event fold unwraps a nested `event` map too, so the connector replay
    # coordinates stay refused there (only those two, not every entity-agnostic
    # managed name, to avoid over-blocking a legitimate nested event `id`).
    # Scan every key that can be read as `event` — including eq/hash aliases.
    for event_key, nested_event in _items(props or {}):
        if not _key_matches(event_key, "event"):
            continue
        if type(event_key) is not str:
            bad.add("event")
        if not isinstance(nested_event, dict):
            continue
        for coord in ("targetObjectId", "sourceObjectId"):
            if any(_key_matches(k, coord) for k, _ in _items(nested_event)):
                bad.add(coord)
    if not bad:
        return None
    return ("server-managed field(s) cannot be set via props: "
            f"{sorted(bad)}")



def _http_excluded_error() -> dict:
    """#236: JSON-RPC error for tools excluded from the tenant HTTP surface (D4).

    #9084: an `_SafeError`, not a plain dict — this is ONE funnel feeding nine
    tool bodies (three live, six retired-but-served), each of which returns it
    verbatim, so the dispatch used to be recorded ``status="ok"``. The wire
    payload is unchanged (`_SafeError` is a ``dict`` subclass); the seam matches
    it by value. Its ``error`` is a MAPPING, so the seam's text arm cannot see
    it — the exact-dict arm is what classifies it.

    `#12948`: the population moved from seven (four live, three retired) to
    nine (four live, five retired), then to TEN when the sibling WRITE/MUTATE
    lane landed its own retired-but-still-answering door. The six
    SOURCES/MINE/SESSION containers
    replaced the public `tortoise_index_files` / `tortoise_index_sessions` /
    `tortoise_ingest_corpus` / `tortoise_mine_conversations` doors, which keep
    answering from the retired table and therefore keep returning this funnel.
    The pin that measures it is
    `tests/test_mcp_refusal_telemetry_9084.py::test_the_funnel_docstring_states_the_population_it_actually_feeds`,
    which counts the call sites rather than trusting this sentence.
    """
    return _SafeError({
        "jsonrpc": "2.0",
        "error": {
            "code": ERR_EXCLUDED,
            "message": (
                "This tool is not available over HTTP. "
                "Use the hosted REST API or stdio MCP."),
        },
        "id": None,
    })


def _parse(v: Any) -> Any:
    """Parse JSON string inputs from LLM agents into native Python types.

    FastMCP strict-typed schemas reject JSON strings for list/dict params.
    LLM agents naturally emit JSON strings. This bridges the gap.
    """
    if isinstance(v, str):
        try:
            return json.loads(v)
        except (json.JSONDecodeError, TypeError):
            return v
    return v


def _idempotency_scope(sdk) -> tuple[str, str]:
    """The ``(org_id, graph_id)`` scope for a keyed MCP write.

    Reads the request's resolved context (set by the auth middleware / graph
    resolver), falling back to the SDK's own graph identity. Never client input.
    """
    org_id = _current_org_id.get() or "base"
    graph_ref = _mcp_auth._current_graph_namespace.get() or None
    graph_id = _graph_identity_for_sdk(sdk, graph_ref=graph_ref)
    return str(org_id), graph_id


def _trim_idempotent_mcp_result(result):
    """Drop bulky derived fields (e.g. the 384-float embedding) from a cached
    replay result so the ledger stays small; the keyed call and its replay both
    return the trimmed result."""
    if isinstance(result, dict) and isinstance(result.get("embedding"), list):
        return {k: v for k, v in result.items() if k != "embedding"}
    return result


def _run_idempotent_write(operation: str, idempotency_key: str, sdk,
                          write_fn):
    """Run an MCP write under an explicit idempotency key (#13173 Step 2).

    An empty/None key is a direct pass-through so unkeyed calls keep their
    existing semantics. A cached result replays verbatim; an in-flight peer
    raises ``_IdempotencyInFlight``, surfaced as a retryable refusal rather
    than minting a duplicate. Do NOT cache ``_SafeError`` results — a failed
    write must remain retryable under the same key.
    """
    org_id, graph_id = _idempotency_scope(sdk)
    try:
        return _execute_idempotent(
            org_id=org_id,
            graph_id=graph_id,
            operation=operation,
            idempotency_key=idempotency_key,
            write_fn=write_fn,
            should_cache=lambda result: not isinstance(result, _SafeError),
            cache_transform=_trim_idempotent_mcp_result,
        )
    except _IdempotencyAmbiguous as exc:
        return _SafeError({
            "error": str(exc),
            "code": ERR_IDEMPOTENCY_AMBIGUOUS,
            "retryable": False,
        })
    except _IdempotencyInFlight as exc:
        return _SafeError({
            "error": str(exc),
            "code": ERR_IDEMPOTENCY_IN_FLIGHT,
            "retryable": True,
            "retry_after": _WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S,
        })
    except _IdempotencyStoreUnavailable as exc:
        return _SafeError({
            "error": str(exc),
            "code": ERR_IDEMPOTENCY_STORE_UNAVAILABLE,
            "retryable": True,
            "retry_after": _WRITE_IDEMPOTENCY_INFLIGHT_WAIT_S,
        })
    except ValueError as exc:
        # confirm()/mark_pending() refuse a claim that is no longer owned
        # (stale reclaim) with ValueError; never let that escape the handler's
        # structured-dict contract.
        return _SafeError({
            "error": str(exc),
            "code": ERR_IDEMPOTENCY_AMBIGUOUS,
            "retryable": False,
        })


def _arguments_carry_idempotency_key(name: str, arguments) -> bool:
    """Whether this call supplies a non-empty ``idempotency_key`` to a door
    whose signature actually accepts one.

    Used by :func:`_write_retry_safety`: an explicit key makes a keyed write
    safe to repeat ONLY where the handler honours it. The signature read keeps
    this from advertising retry safety for a parameter the handler drops.
    """
    if not isinstance(arguments, dict):
        return False
    effective_name = name
    effective_args = arguments
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        inner_name = arguments.get("name")
        inner_args = arguments.get("arguments")
        if isinstance(inner_name, str):
            effective_name = inner_name
        if isinstance(inner_args, dict):
            effective_args = inner_args
    value = effective_args.get("idempotency_key")
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        if not _normalize_idempotency_key(value):
            return False
    except (TypeError, ValueError):
        # An invalid/oversized key is refused by the handler before any write,
        # so the call is not a keyed write whose repeat is replay-safe.
        return False
    fn = globals().get(effective_name)
    if fn is None:
        from tortoise.mcp_v2 import DEFERRED_TOOLS as _V2_DEF
        _spec = _V2_DEF.get(effective_name)
        if _spec is None and effective_name.startswith("tortoise_"):
            _spec = _V2_DEF.get(effective_name[len("tortoise_"):])
        fn = _spec.handler if _spec is not None else None
    if fn is None:
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "idempotency_key" in params


def _tag_gate(props: dict | None) -> dict | None:
    """The #329 tag batch cap + value validation — ONE spelling (#11609).

    Enforced here rather than in `create_point` because it is a QUOTA guard on the
    TOOL, not a property rule: the refusal carries `ERR_QUOTA`, which is what a
    client switches on. It used to live only in `tortoise_create_point`'s handler,
    so when that door retired FORWARD into `create_entity` the advertised
    point-write path was left with no tag gate at all — `create_point` writes every
    tag it is handed straight to `TAGGED` edges (`tortoise/sdk.py:18414`), i.e. an
    unbounded list and non-string tags, on a limit that was enforced yesterday.
    That is a fail-open on a quota, so the container applies the SAME gate to its
    point-shaped arms (#13556 review N2a).

    Returns the refusal body to wrap in `_SafeError`, or `None` when the tags are
    acceptable. Deliberately silent for a NON-list `tags` value: `create_point`
    itself drops a non-list (there is nothing to write), and inventing a refusal
    here would refuse writes the SDK accepts (#1934).
    """
    from tortoise.quota import MAX_TAGS_PER_POINT

    tags = (props or {}).get("tags") or []
    if not isinstance(tags, list):
        return None
    if len(tags) > MAX_TAGS_PER_POINT:
        return {"error": f"tags exceed the cap ({MAX_TAGS_PER_POINT})",
                "code": ERR_QUOTA}
    for t in tags:
        if not isinstance(t, str) or not t.strip() or len(t) > 200:
            return {"error": f"invalid tag value: {t!r} (must be a "
                             f"non-empty string ≤ 200 chars)"}
    return None


def _container_abuse_weight(_result, args, _kwargs) -> int:
    """R1 (#308): does THIS `create_entity` call create a Point?

    `_quota_gated` records a weighted `point_create` event for the write, and both
    retired doors recorded weight 1 (`:4285` create_point, `:6264` diary_write). The
    container passed no weight, so after the retirement `record_point_create`
    stopped firing for point creation on the advertised path — abuse-rate detection
    lost the signal exactly where the write moved (#13556 review N2b).

    A CALLABLE, not a constant: the answer depends on the `type=` argument, which
    only the call site knows — `subject`/`object`/`event`/`document` create no Point
    and must stay weight 0 (an edit/update burst must never trip R1).
    """
    declared = args[0] if args else ""
    return 1 if str(declared or "").strip().lower() in _POINT_SHAPED_ENTITY_TYPES else 0


def _container_truth_carried(args, _kwargs) -> bool:
    """#13829 / #16385: does THIS `create_entity` call reach the record before the cache?

    Every canonical arm of `create_entity` (`point`, `diary`, `subject`,
    `object`, `event`, `document`) now writes the record first and consumes
    `allowance_gate.cache_fold_denial()` before folding into FalkorDB
    (`_create_point` for `point`/`diary`, `_create_entity` + `_create_document`
    for `subject`/`object`/`event`/`document`, all wrapped in
    `cache_fold_denial_scope`). Unrecognised or blank `type=` values stay
    `False` so invalid arms never opt into a published denial verdict.

    A CALLABLE, not a constant (the `type=` argument decides), resolved BEFORE the
    gate — this value decides whether the write is refused. ⛔ Read by `_type_text`,
    CONTENT — never a `str` subclass's `str()` rendering, which declares an arm the
    write never reached (uncapped, #11825); the suite pins both directions.
    """
    declared = args[0] if args else ""
    return _type_text(declared) in _TRUTH_CARRIED_ENTITY_TYPES


def tortoise_create_point(kind: str, content: str,
                          authoredBy: str | None = None,
                          credibility: str | int | float | None = None,
                          props: Any = None,
                          dedup: bool = True,
                          goalState: str | None = None,
                          idempotency_key: str | None = None) -> dict:
    """Create a Point node (statement, decision, vision, hypothesis, etc.).

    On a successful write from an incomplete org, records the onboarding
    steps this write is evidence for (`harness-connected`,
    `first-points-filed`, plus `decide-completed` for a decision-shaped
    write) and hands completion to the canonical fork-aware gate — no
    separate ceremony needed, and no step the write did not observe (#3784).

    dedup=True (default) folds onto an existing Point when the content matches.
    ⛔ That is NOT a blanket idempotency claim: a call carrying props, authoredBy
    or credibility is not advertised as repeatable, because convergence is not
    provable across the props channel (a props payload can take the node out of
    the fold's own predicate).
    dedup=False: force-create even if content is identical.

    Decision parts (#2199) — pointKind option/criterion/evidence/decision
    created WITHOUT an explicit status land LIVE with an explicit starting
    belief, so the documented decide flow ranks on the first attempt (no
    promote/calibrate chores): omit ``credibility`` for the system starting
    belief 'medium' (provenance 'system-default', visible in
    tortoise_calibrate_summary), or pass your own via the plain-language
    ladder — gold / high / medium / low / unverified (also T0-T4 or numeric
    0-4) — stamped 'set-by-author'. Pass an explicit status=... via props to
    keep full manual control (capture/extraction paths use status='draft').
    Unknown ladder words are rejected (never a silent Beta(1,1) fallback).

    → See /skill:tortoise-graph-reasoning for pointKind guidance:
      evidence is a role (not a kind), use Source for provenance.

    idempotency_key (#13173 Step 2, owner-approved 2026-12-16) — optional
    client key scoped per (org, graph, operation). A replay with the same key
    returns the originally created Point without minting a duplicate, even if
    the first attempt was refused at the transport wait bound. Omitted/blank
    keeps the pre-existing behaviour unchanged (including dedup=False).
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    try:
        _idem_key = _normalize_idempotency_key(idempotency_key)
    except (TypeError, ValueError) as exc:
        return _SafeError({"error": str(exc), "code": ERR_INVALID})
    merged = dict(props or {})
    if authoredBy:
        merged["authoredBy"] = authoredBy
    if credibility is not None:
        merged["credibility"] = credibility
    # #329 tag batch cap + value validation — `_tag_gate` is the ONE spelling,
    # shared with `tortoise_create_entity`'s point-shaped arms (#11609 review N2a).
    _tag_error = _tag_gate(merged)
    if _tag_error:
        return _SafeError(_tag_error)
    merged["dedup"] = dedup
    # #13110: the LEGACY goal shape — a goal POINT (§4.1 carries `goalState`
    # too, and the objective map's goals are Points, #7856) — so the same field
    # is declared here rather than left to the `props` bag only. Placed last in
    # the signature so no existing positional argument rebinds.
    if goalState is not None:
        merged["goalState"] = goalState
    # ⛔ #13829 — THE ORIGINAL OPT-IN, and the proof it rests on. The
    # derived cache's cap (`graph_storage`) must not refuse the RECORD's write;
    # it moves to the cache FOLD instead. That is only sound here because BOTH
    # halves hold, measured in this tree:
    #   1. TRUTH FIRST — `TortoiseSDK._create_point` (the method this branch
    #      privatised; `create_point` before #13899) calls `_emit_event`
    #      (`journal append + record projection`) BEFORE its `CREATE (:Point)`
    #      block, so the record holds the write before the cache is touched, and
    #      `PointAdded` is one of the 11 journal-carried types `rebuild_all`
    #      replays. A `_record_committed is False` raise lands before any graph
    #      write at all.
    #   2. THE CACHE WRITE ASKS — that same block is guarded by
    #      `allowance_gate.cache_fold_denial()`: an over-cap reading makes it SKIP
    #      the fold and record the named decline, so the cache does not simply
    #      keep growing on a door that never consumes the verdict.
    # ⛔ THIS DOOR IS NOW A #3883 SHIM (its MCP name retired forward into
    # `tortoise_create_entity` by #11609), so the declaration below is no longer
    # the one the CANONICAL surface reads: `create_entity` declares it per arm
    # (`_container_truth_carried`) for its `point`/`diary` arms, which relay to
    # this same `_create_point` — the proof is not duplicated, it is SHARED.
    # Every other `_quota_gated` site keeps `truth_carried=False` — including
    # every path that has not been shown to reach the record — because there the
    # derived store may be the write's only durable copy and refusing is correct.
    # A door is opted in with its own proof, never by inheriting this one;
    # `tests/test_13829_cache_cap_at_fold.py` enumerates the opted-in call sites
    # so a future consolidation cannot orphan the declaration again.
    sdk = _get_org_sdk()
    _gated_create_point = _quota_gated(
        sdk._create_point, "points", abuse_weight=1, truth_carried=True)

    def _write() -> dict:
        result = _safe(_gated_create_point, kind, content, **merged)
        # #3926: gate on the typed failure result, never on key presence — a user
        # prop named "error" must not suppress the onboarding observation.
        if not isinstance(result, _SafeError):
            # #3784/#3916: only a decision-shaped write observes the decision
            # step. Read the PERSISTED pointKind when the write returned one (the
            # server must observe what was recorded, not what was asked for), then
            # match the set BOTH documented decide protocols file — `decision` or
            # `option` (see DECISION_SHAPED_POINT_KINDS). Any other kind observes
            # no decision: `criterion`/`evidence` are reasons for the choice, not
            # the choice, and a plain `statement` is the setup prompt (#3784).
            _recorded_kind = (result.get("pointKind") if isinstance(result, dict)
                              else kind)
            _maybe_onboarding_auto_complete(
                decision_observed=(str(_recorded_kind or kind).strip().lower()
                                   in DECISION_SHAPED_POINT_KINDS))
        return result

    if not _idem_key:
        return _write()
    return _run_idempotent_write(
        "mcp.tortoise_create_point", _idem_key, sdk, _write)


#: The SDK keyword-only switches a remote caller must never set. Named
#: explicitly, NOT "any key starting with `_`": `security.validate_filter_key`
#: ACCEPTS a leading underscore, so a tenant property literally named `_foo` is a
#: legitimate filter — and dropping it would silently turn a filter into "no
#: filter", i.e. return the whole collection.
PRIVATE_FILTER_KEYS = frozenset({"_record_reads"})


def _public_filters(filters: Any) -> dict:
    """A caller's filter dict MINUS the SDK's private switches (#7983).

    A remote caller may not switch the read ledger off with a query parameter —
    that is a caller-controlled switch on a measurement presented as
    authoritative — and the drop applies to the paginated and the plain path
    alike, so the same dict means the same thing on both.

    A non-empty, non-mapping `filters` raises `TypeError`, the type the plain
    path raised before this existed (`**` unpack of a str); the dict
    comprehension that replaced it raised `AttributeError` from `.items()`
    instead, which no caller or test expected. A FALSY value is still "no
    filters", as it was.
    """
    if not filters:
        # `None`, `0`, `False`, `""`, `[]` — the pre-existing code read every
        # FALSY value as "no filters" (`**(v or {})`), so raising for those would
        # turn a caller's empty payload into an error.
        return {}
    if not isinstance(filters, dict):
        raise TypeError("filters must be a mapping")
    return {k: v for k, v in filters.items() if k not in PRIVATE_FILTER_KEYS}


#: ⛔ NO *LIVE* HANDLER READS THIS TABLE ANY MORE, AND IT STAYS ANYWAY (#11609 lane P12
#: review, finding 2). Its one reader was `tortoise_query`'s `entity_type` refusal, and
#: that door is ARCHIVED — but the frozen handler in
#: `archive/mcp-tools/b12-last-three/tortoise_query.py` reads BOTH names at its
#: ``_ENTITY_TYPE_REMEDY.get(...)`` line, and that record's restore recipe is "copy each
#: block back into the file named in ITS OWN banner". Deleting the table would leave every
#: archive gate green and make a restore `NameError` on its first refused entity type —
#: the derived gate for this obligation is
#: `tests/test_archive.py::TestRestoreDependenciesResolve::\
#: test_every_free_name_in_a_frozen_handler_resolves_in_its_module`, which is why "no live
#: reader" is not "dead code" here. The table and the archive record leave together or not
#: at all (same reasoning as the `_is_terminal_status` import in this module's header).
#:
#: #12372 — where to enumerate each entity type, once `tortoise_query`'s
#: structural/tag arms have refused it. EVERY entry either completes in one
#: call, or states the bound it hits and where the layer's SIZE comes from —
#: because a remedy that answers `[]` (no conditions) or a `limit`-truncated
#: bare list is the same false PASS this guard removes, one level down:
#: `run_structural_query` returns `[]` when it has no conditions
#: (`tortoise/search_engine.py`, the `if not conditions` gate records
#: `reason="empty_results"`), and `tortoise_search` slices at `limit`
#: (default 10) with no total in the response. `operator` is the one type whose
#: bare search REACHES its layer directly (the leg appends
#: `n.is_operator = true`) — but through a status-filtered view, and only for
#: operators stated that way — and even that needs `limit` raised, which is why
#: the generic advice looked plausible when this was written.
_ENTITY_TYPE_REMEDY: dict[str, str] = {
    "operator": (
        "Enumerate it with tortoise_search_knowledge(entity_type='operator', "
        "limit=10000) — one call at the SDK's maximum. That tool has no "
        "offset walk and slices at `limit` (default 10), so a limit-less "
        "call answers a SILENTLY TRUNCATED layer, and a layer above 10,000 "
        "rows has no single-call read. It answers the CURRENT VIEW, not the "
        "label: the structural leg is status-filtered "
        "(`search_engine._STATUS_FILTERED_LABELS` includes `Point`), so a "
        "terminally-stated operator is not returned. A short answer therefore "
        "has NAMED causes — that status filter, and operators carrying only "
        "`op_type`, which this leg cannot see although "
        "tortoise_graph_overview(section='structure').operators counts them "
        "over EVERY status — and a SILENT one: the leg has a 500 ms driver "
        "budget and a circuit breaker, and on either it answers [] with no "
        "field reporting it."),
    "event": (
        "Enumerate it with tortoise_get_entity(None, type='events', "
        "limit=...) — reconcilable against the graph's own Event count — "
        "but it DEFAULTS TO 20 and answers a bare list with no total, so a "
        "limit-less call returns a SILENTLY TRUNCATED window: pass the "
        "limit you need. Or tortoise_search_knowledge(entity_type='event', "
        "kind=<eventKind>, limit=10000) — one kind per call, which also "
        "slices at `limit` (default 10, no total) — and that arm carries the "
        "structural leg's SILENT causes too: a 500 ms driver budget and a "
        "circuit breaker, either of which answers [] with no field reporting "
        "it."),
    "source": (
        "Enumerate it with tortoise_graph_overview(section='sources') — it "
        "lists every provenance Source with its point count, in one call."),
    "document": (
        "No bulk listing: tortoise_search_knowledge(entity_type='document', "
        "kind=<documentKind>, limit=10000) answers ONE kind at a time and "
        "slices at `limit` (default 10, no total). D10 retires :Document — a "
        "document IS a :Source — so the layer is counts.Source in "
        "tortoise_graph_overview(section='status') MINUS the provenance "
        "Sources that section 'sources' lists: those are the "
        "`documentKind IS NULL` complement (`sdk.list_sources`), and "
        "counts.Source is the union of both. A gap against that partition has "
        "NAMED causes (the kinds you did not name) and a SILENT one: the leg "
        "has a 500 ms driver budget and a circuit breaker, and on either it "
        "answers [] with no field reporting it."),
    "object": (
        "No bulk listing — and none is planned (#12378 keeps these as counts): "
        "tortoise_search_knowledge(entity_type='object', kind=<objectKind>, "
        "limit=10000) answers ONE kind at a time, slices at `limit` (default "
        "10, no total) and reads the CURRENT VIEW — a terminal-status Object "
        "is excluded (`search_engine._STATUS_FILTERED_LABELS`) — so a gap "
        "against counts.Object in tortoise_graph_overview(section='status') "
        "has NAMED causes (that status filter, and the kinds you did not "
        "name) and a SILENT one: the leg has a 500 ms driver budget and a "
        "circuit breaker, and on either it answers [] with no field "
        "reporting it."),
    "subject": (
        "No bulk listing — and none is planned (#12378 keeps these as counts): "
        "tortoise_search_knowledge(entity_type='subject', kind=<subjectKind>, "
        "limit=10000) answers ONE kind at a time, slices at `limit` (default "
        "10, no total) and reads the CURRENT VIEW — a terminal-status Subject "
        "is excluded (`search_engine._STATUS_FILTERED_LABELS`) — so a gap "
        "against counts.Subject in tortoise_graph_overview(section='status') "
        "has NAMED causes (that status filter, and the kinds you did not "
        "name) and a SILENT one: the leg has a 500 ms driver budget and a "
        "circuit breaker, and on either it answers [] with no field "
        "reporting it."),
}

#: #12372 — the remedy for a vocabulary member that arrives without an entry: a
#: refusal, never a `KeyError` out of the tool body (the docstring promises a
#: structured error dict for validation violations, and only a test — not the
#: code — would otherwise stand between the two).
_ENTITY_TYPE_REMEDY_FALLBACK = (
    "No bulk enumeration is known for this entity type yet; its size is in "
    "tortoise_graph_overview.")


# ⚠️ DOC NOTE (#10063) — the docstring below opens with "structural exact-match
# retrieval", and since #10063's fix that phrase is very slightly NARROW for
# exactly two keys: `extractedFrom` / `extractedFromAll` answer through a UNION
# (property equality OR `(n)-[:extractedFrom]->(:Source {url: $k})`), so a ref
# carried only by a fold's `:Source` edge matches too. Every match is still an
# EXACT one (no normalization, no prefix/fuzzy), which is why the served text is
# left standing rather than reworded: its opening is mirrored as the catalog
# `description` in `tortoise/tool_registry.py`, as the `job:` row in
# `config/surface-manifest.yml` and in the rendered `docs/product/mcp-sdk-surface.md`,
# so a reword is a surface-manifest re-cut — the surface gate's own artifact,
# which a documentation note must not move. Recorded here, in-tree, instead of
# only in a PR comment nobody greps (the
# `tests/test_orient_direct_consolidation.py:186-189` precedent).
# ⛔ `tortoise_query` ARCHIVED in #11609 lane P12 (batch `b12-last-three`).
# The handler body is frozen verbatim in
# `archive/mcp-tools/b12-last-three/tortoise_query.py`. Its two retired pointers
# now name `tortoise_search_knowledge(mode="full_text"|"tag", ...)`, the container
# arms that run the same `_paginated_query` / `_query_points_by_tag` accessors.




def tortoise_paginated_query(kind: str | None = None,
                             skip: int = 0, limit: int = 20,
                             filters: Any = None,
                             include_retracted: bool = False) -> dict:
    """DEPRECATED (Epic #888) — thin alias for `search_knowledge(mode="full_text")`.

    Kept for one release with grace; will be removed in the next release.
    Migrate to: tortoise_search_knowledge(mode="full_text", kind=..., offset=skip,
    limit=limit, ...) — the SAME `_paginated_query` accessor this alias always read.

    ⛔ `filters=` HAS NO MCP SPELLING, and this alias is the last place it works
    (#11609 lane P12, measured). The archived `tortoise_query` forwarded an arbitrary
    property-filter dict into `_paginated_query`; `tortoise_search_knowledge` cannot,
    because the MCP wrapper refuses a tool function declaring `**kwargs` ("Functions with
    **kwargs are not supported as tools") while the SDK method's own `**filters` exists and
    works. So the shim answers through the SDK method DIRECTLY — a deprecated alias may,
    and its callers keep their whole call for the grace period — and the migration text
    says plainly that the container's named arguments are the MCP path, with the remaining
    property filters available on `TortoiseSDK.search_knowledge`/`list_knowledge`.

    ⛔ #11609 lane P12: the body used to delegate to `tortoise_query`, which that lane
    ARCHIVED, so the delegation goes to the container method its
    `RETIRED_USE_INSTEAD` pointer names. The non-string `kind` refusal is kept HERE
    (#12582) as well as on the container: an alias that answered `kind=True` as an
    empty page would re-introduce the wrong-empty class the door was fixed for.
    """
    filters = _parse(filters)
    if kind and not isinstance(kind, str):
        return _SafeError({"error": (
            f"kind must be a string naming a point kind — got "
            f"{type(kind).__name__} ({kind!r}). Omit kind= for no kind filter "
            f"(a falsy value such as False/0 already means that), or pass the kind "
            f"name (#12582).")})
    # ⛔ THE DOOR'S `filters=` CONTRACT DID NOT TRAVEL WITH THE DELEGATION (#11609 lane
    # P12 review, finding 1 — measured on a live `http_policy=True` tool). The first draft
    # of this body took `extra = filters if isinstance(filters, dict) else {}` and spread
    # it into the call, which is a DIFFERENT contract from the archived `tortoise_query`'s
    # three steps, and each step's absence is a served defect:
    #   · `include_retracted` inside the dict was not promoted to the parameter, so
    #     `filters={"include_retracted": True}` collided with the binding and raised a bare
    #     `TypeError: _paginated_query() got multiple values ...` BEFORE `_safe` was
    #     entered (a raise, not even the structured refusal);
    #   · `kind` / `skip` / `limit` inside the dict hit the same duplicate-keyword raise
    #     instead of the documented "Reserved filter key" refusal;
    #   · a non-mapping (an unparseable JSON string) was silently read as "no filters" —
    #     the accepted-and-dropped class — where `_public_filters` raises `TypeError`;
    #   · and `_record_reads` was passed THROUGH as a property filter, so a remote caller
    #     could still switch the read ledger off / get `total: 0` on a served read (#7983,
    #     the #6146 wrong-empty class).
    # Restored verbatim in ORDER (promote, scrub, refuse) because the order is the contract:
    # promotion first so `include_retracted` cannot be mistaken for a reserved-key
    # collision, the scrub before the refusal so a private switch is never reported as a
    # property name.
    if isinstance(filters, dict) and "include_retracted" in filters:
        filters = dict(filters)
        if not include_retracted:
            include_retracted = bool(filters.pop("include_retracted"))
        else:
            filters.pop("include_retracted")
    from tortoise.security import _RESERVED_FILTER_KEYS

    _filters = _public_filters(filters)
    _collide = sorted(set(_filters) & _RESERVED_FILTER_KEYS)
    if _collide:
        return _SafeError({"error": (
            f"Reserved filter key: {_collide[0]!r}. This name collides with "
            f"internal query parameters (kind, skip, limit, kind_<n>). "
            f"Rename the property.")})
    # ⛔ The ACCESSOR, not the container: this row's declared `sdk_method` is
    # `_paginated_query` (#4337's validator reads the handler's first hop), and claiming
    # `search_knowledge` would both falsify that cell and trip the #4122 read-through-write
    # rule — `search_knowledge` can reach a dream write, so a `risk="read"` alias may not
    # advertise it as its bound method. The container's `full_text` arm reaches THIS very
    # accessor one hop further in, so the caller is served identically either way, and the
    # `RETIRED_USE_INSTEAD` pointer still names the container because that is what NEW
    # callers should adopt.
    return _safe(_get_org_sdk()._paginated_query, kind, skip=skip, limit=limit,
                 include_retracted=include_retracted, **_filters)


def tortoise_check_structure() -> list[dict]:
    """Check Gate 0→4 chain integrity (orphans, dangling refs).
    Alias → graph_overview(section='structure_check') (epic #888 W3)."""
    return _safe(_get_org_sdk()._check_structure)


def tortoise_validate_domain(domain: str) -> dict:
    """Validate a domain's ontology integrity — advisory, read-only (#405).

    Runs the domain's graph-surface validators (orphan useCase, dangling
    refs, draft hygiene) against the live graph and returns enriched,
    actionable violations ({rule, kind, ref, message, fix}) plus drift
    warnings for manifest chains with no registered validator. Never
    modifies the graph; violations are warnings, not blocks."""
    return _safe(_get_org_sdk().graph_overview, "validate_domain", domain=domain)


def tortoise_audit(point_kinds: list[str] | None = None) -> dict:
    """Audit graph wiring quality — 11 checks (epic #348).

    Returns structured JSON: per-check counts (uncapped) + capped samples +
    summary + exit_code (0 clean, 1 issues). Same surface as the
    `tortoise audit` CLI — both wrap the shared SDK audit() method.
    """
    return _safe(_get_org_sdk()._audit__svc, point_kinds=point_kinds)


def tortoise_summarize_structure() -> dict:
    """Structure summary — points on the graph across ALL point kinds (#2205).
    Returns {total, operators, gate0_jtbds..gate4_requirements, gate_total}.
    total counts every non-operator kind (statements, observations, decisions,
    ...), not just the product-strategy gates; operators is reported
    separately. Alias → graph_overview(section='structure') (epic #888 W3)."""
    return _safe(_get_org_sdk()._summarize_structure)


def tortoise_list_pointkinds() -> list[dict]:
    """List all pointKinds present in the graph with counts. What EXISTS.
    Alias → graph_overview(section='pointkinds') (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "pointkinds")


def tortoise_list_sources() -> list[dict]:
    """List all Sources with point counts. Where data came FROM.
    Alias → graph_overview(section='sources') (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "sources")


def tortoise_list_namespaces() -> list[dict]:
    """List installed pack namespaces.
    Alias → graph_overview(section='namespaces') (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "namespaces")


def tortoise_list_batch(batch_id: str) -> dict:
    """Audit one ingest bundle's stamped artifacts (epic #902 A13)."""
    return _safe(_get_org_sdk()._list_batch, batch_id)


def tortoise_list_batches(limit: int = 20) -> list[dict]:
    """Batch discovery — recent distinct ingest batch_ids (epic #902 A13)."""
    return _safe(_get_org_sdk()._list_batches, limit=limit)


def tortoise_list_tags() -> list[dict]:
    """List all Tag names with count of tagged Points. Where tags are USED.
    Alias → graph_overview(section='tags') (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "tags")


def tortoise_query_points_by_tag(tag: str) -> list[dict]:
    """DEPRECATED (Epic #888) — thin alias for `search_knowledge(mode="tag")`.

    Kept for one release with grace; will be removed in the next release.
    Migrate to: tortoise_search_knowledge(mode="tag", tag=tag, offset=0, limit=N),
    walking it while `hasMore` is true. The PAGED container returns
    {results, total, hasMore}; a bare un-paged tag read caps the RESPONSE at its own
    default and answers a plain list with no `hasMore`/`total`, so a large read through
    it cannot be told from a complete one — the loss this alias exists to avoid, and the
    #8447 §1 shape this tool's users would otherwise walk into.

    Note: reads the ACCESSOR, which returns the RAW tag population (tombstones
    included) — no `include_retracted=` is passed, and the container's `mode="tag"`
    default would exclude retracted points.

    #10602: the cap is this alias's own SLICE, because its whole purpose is the RAW,
    complete tag result set and the accessor it reads is unbounded — no container
    bound stands between the population and this response. The value is
    `_TAG_ALIAS_LIMIT` — a POPULATION-SIZED CAP, not a validated ceiling: no SDK limit
    guard runs on this path (see that constant's own comment, which this text must keep
    agreeing with), so it restores the pre-bound behaviour for any realistic tag and
    TRUNCATES above 10,000 tagged rows. The SERVED description of this tool says so out
    loud, because this signature offers no `offset`/`page` with which to walk the
    truncation.

    ⛔ #11609 lane P12: the body used to delegate to `tortoise_query`, which that lane
    ARCHIVED; it now reads the ACCESSOR its `RETIRED_USE_INSTEAD` pointer's `mode="tag"`
    arm reads (`_query_points_by_tag`), then slices the list itself, because
    this signature's callers were promised a bare list. ⛔ The accessor rather than the
    container METHOD: the container answers a page ({results, total, hasMore}) that this
    signature would have to unwrap, and an alias whose declared `sdk_method`/`risk="read"`
    does not advertise the container must not be routed through it (#4122, #4337) — the
    shape the two `test_..._alias_delegates` pins exist to catch.
    """
    # ⛔ The ACCESSOR, not the container — see the note on `tortoise_paginated_query`
    # above (the declared `sdk_method`, and #4122). This alias's contract is the RAW tag
    # population INCLUDING tombstones, so no terminal-status filter is applied here: that
    # is what `include_retracted=True` meant on the archived door's tag arm.
    rows = _safe(_get_org_sdk()._query_points_by_tag, tag, _record_reads=False)
    if not isinstance(rows, list):
        # A `_SafeError` (or any non-list refusal) must reach the caller as-is: slicing it
        # would turn a structured error into an empty answer — the #6146 wrong-empty class.
        return rows
    # #7983: record the page this call actually SERVES, not the whole population the
    # accessor read, so `f` is not biased high — the two steps the container performs.
    page = rows[:_TAG_ALIAS_LIMIT]
    if page:
        _ledger_record_page("Point", page, kind="lookup")
    # #15429: the accessor returns `properties(p)`, so this response carried the
    # same raw vectors the `mode="tag"` container did — this alias is the OTHER
    # door those rows leave by, and a leak fixed on one door is not fixed.
    return [_drop_vector_props(r, entity_fields=False) for r in page]


def _is_entity_payload_visible(
    sdk,
    req_id: str,
    out: dict,
    vis: frozenset[str],
) -> bool:
    """Return True iff *out* is caller-visible under *vis* (fail-closed).

    Checks canonical identity fields (``id`` / ``eventId`` / ``url``) plus
    operator participating endpoints when the payload describes an operator
    Point so neither hidden entities nor operators referencing hidden endpoints
    can leak over direct-by-ID MCP doors (#16596).
    """
    from tortoise.ep_visibility import is_id_visible, operator_visible_endpoints

    cand_ids = [
        v for v in (out.get("id"), out.get("eventId"), out.get("url"))
        if isinstance(v, str) and v
    ]
    if cand_ids:
        if not any(is_id_visible(cid, vis) for cid in cand_ids):
            return False
    elif not is_id_visible(req_id, vis):
        return False
    if bool(out.get("is_operator") or out.get("op_type")):
        op_id = out.get("id") or req_id
        try:
            ops_with_hidden, _ = operator_visible_endpoints(
                sdk._get_proj().g, [op_id], vis,
            )
        except Exception:
            return False
        if op_id in ops_with_hidden:
            return False
    return True


def _read_point_served(id: str) -> dict:
    """The ONE caller-facing point-by-id read: the seam's verdict, applied.

    Shared by `tortoise_get_point` and `tortoise_get_operator` so the two cannot
    disagree about an absence (#12941 review P1-1: the operator door reads a
    Point by id too, and the operators are the issue's OWN measured population —
    "5 operators were accepted by the record … 0 in the cache").

    Three shapes, and each is deliberate:

    * found → the node's properties, plus the attribution merged AFTER them, so
      a stored property of the same name cannot forge a fallback;
    * absent with the record's authority behind it (`record-miss`, `record`) —
      and, in an `off` deployment with the residency marker unarmed, an empty
      answer that establishes nothing at all (the pre-#12941 shape) — → `{}`
      — FALSY, because this tool's contract is "properties, or empty dict" and a
      verifier written as `if out:` must not read an absence as a success
      (#12941 review P0-1);
    * `not-hot` → a dict carrying `residency`, never an empty one (#7952: a
      store that cannot see the node must say so). In an ARMED mode the reason
      rides beside it; on the `off` + `TORTOISE_RESIDENCY` arm `off` emits no
      attribution, so there `residency` is the only key.
    """
    from tortoise.ep_visibility import (
        is_id_visible,
        resolve_visible_ids,
    )
    from tortoise.residency import RESIDENCY_FIELD

    vis = resolve_visible_ids()
    if vis is not None and not is_id_visible(id, vis):
        return {}

    served: dict = {}
    sdk = _get_org_sdk()
    out = _safe(sdk._get_point, id, served_out=served)
    if not isinstance(out, dict) or isinstance(out, _SafeError):
        return out
    if not out:
        marker = served.get(RESIDENCY_FIELD)
        return {RESIDENCY_FIELD: marker, **served} if marker else {}
    if vis is not None and not _is_entity_payload_visible(sdk, id, out, vis):
        return {}
    return {**out, **served}


def tortoise_get_point(id: str) -> dict:
    """Get a single Point by ID. Returns all properties, or empty dict.
    Alias → get(id, type='point') (epic #888 W3).

    ⚠️ ARMED MODES (`TORTOISE_RECORD_SERVE`) change what an ABSENT answer looks
    like, in one direction only: a node that does not exist still returns `{}`,
    while an answer the store could not SEE returns a dict carrying
    `residency: "not-hot"`. That is deliberate — `not-hot` is never an empty
    answer (#7952), and a found node additionally names the store that answered
    (`servedFrom` / `fallbackReason`). With `TORTOISE_RECORD_SERVE` unset the
    seam is never consulted — but `TORTOISE_RESIDENCY` arms the marker
    SEPARATELY, so on a cache that declares itself PARTIAL and does not cover
    the id this door answers `{"residency": "not-hot"}` where pre-#12941 it
    answered `{}` (#7952). Neither flag is set by default.

    #12941 — THIS DOOR HONOURS `TORTOISE_RECORD_SERVE`. The read runs through
    `TortoiseSDK.get_point(..., served_out=...)`, the opt-in caller-facing form
    of the one seam (`tortoise/record_serve.py`), so an agent that writes and
    then verifies does not read back ABSENT: the record answers when the cache
    is cold (`off` mode, the default, is unchanged). The store that answered is
    named on the response — `servedFrom` / `fallbackReason` — and an answer the
    store could not see carries `residency: "not-hot"` instead of an empty dict
    (#7952). The MCP lane already carries the record tenant ambiently
    (`mcp_auth._record_tenant_scope`, installed by `OrgResolutionMiddleware`
    since #9192/#10025/#10046), which is why this door can consult the record at
    all — `record_serve`'s `internal-accessor` exclusion was written when it
    could not.

    ⛔ AN ARMED ABSENCE STILL RETURNS `{}` (#12941 review P0-1). The seam's
    attribution is NOT merged into an answer that found nothing: this tool's
    contract is "properties, or empty dict", and a verifier written as
    `if out: my write landed` would read a TRUTHY attribution dict for a node
    that does not exist as a success — the same wrong answer this issue removes,
    inverted. So an absence the RECORD established (`servedFrom: record`, or a
    `record-miss` fallback) returns `{}` exactly as `off` mode does; only a
    `not-hot` answer — which is NOT an absence claim, and must never read as an
    empty one (#7952) — returns a non-empty dict, carrying the marker and the
    reason. The full attribution for an established absence stays available to
    SDK callers through the `served_out` sink, which is caller-owned and cannot
    be confused with the node.

    ⛔ OWNERSHIP OF THE OUT-DICT. `served_out` is filled by the seam and merged
    into a FOUND answer, and there the attribution WINS over a stored property
    of the same name: a caller that cannot tell a fallback from stored data
    would have exactly the invisible fallback this seam forbids (the
    reserved-name rule `hosted_api.get_point` states). In `off` mode with no
    marker armed the dict is empty, so the response is the pre-#12941 shape
    exactly.
    """
    return _read_point_served(id)


# ── Entity Resolution (GAP-01 #6987) ──────────────────────────

def tortoise_suggest_entry_points(query: str, limit: int = 5,
                                  kind_filter: str | None = None) -> list[dict]:
    """Entity resolution — NL query → matching entities from the graph.

    Uses hybrid search (tortoise_fts_query) for semantic entity resolution.
    Falls back to string match (CONTAINS) if hybrid search unavailable.
    Returns [{id, name, kind, confidence}] in the read's own order — the search
    door applies the supersede order to its served page (``#14853``), so a
    replaced claim never leads its successor; the ``suggest_entry_points``
    FALLBACK sorts the match by confidence DESC and applies the same constraint
    after that sort. The response contract stays the four keys: the carrier is an
    internal input to the ordering, not a served field (read
    ``tortoise_search`` for the epistemic state).
    """
    # An empty query is NOT a resolution request. `search_knowledge(mode=
    # 'entry_points')` REFUSES the empty string (it is a text-driven read), but this
    # door's contract is "no hits" → `[]`, so the refusal is answered here rather than
    # turned into a `_SafeError` (#12951 review P1: the retired `suggest_entry_points`
    # call raised instead). Two halves, and only one of them is that refusal:
    #   * `""` — refused by the container, answered `[]` here; this door answered `[]`
    #     before the guard too (the hybrid read returned `[]`, and so did the fallback).
    #   * `"   "` — the container does NOT refuse a blank string (it answers `[]`), so
    #     this half is a DELIBERATE CHANGE made here: the raw string used to reach
    #     `tortoise_fts_query`, which matches EVERY row for a blank query (measured: 5
    #     rows at `limit=5`, 6 of 6 rows at `limit=50`), so a blank query answered with
    #     arbitrary entities. That is a false resolution answer, not an enumeration
    #     request, so it is answered `[]`.
    if not (query or "").strip():
        return []
    try:
        # #12297: THE RETURNED PAGE **IS** THE RESOLUTION RESULT SET, at
        # ``limit`` default 5 — far inside the shipped pool width of 40 — so an
        # armed rerank changes WHICH entities resolve rather than merely their
        # order, and there is no ``leg_trace`` here to disclose it: the
        # "membership probe reading a page smaller than the pool width" class
        # this PR's own docstring defines. ⛔ This function does NOT sort (it
        # returns ``_safe(...)``'s list as-is, see the return below); the
        # confidence-DESC sort lives in the SDK lane it mirrors,
        # ``search_knowledge(mode='entry_points')``, which opts out for its own
        # reason.
        results = _safe(_get_org_sdk()._tortoise_fts_query, query,
                        kind=kind_filter, limit=limit,
                        _rerank_candidates=False)
        # #3926: a _safe failure is an _SafeError (never a list), so the
        # list check alone is the failure gate — a row whose props carry a
        # user key named "error" must still resolve.
        if isinstance(results, list) and results:
            return [{"id": r["id"], "name": r.get("content", ""),
                     "kind": r.get("point_kind", ""),
                     # #11702 cycle 17: stated exactly, because `.get(k, 0.0)`
                     # and `(… or 0.0)` are the SAME for every reachable value
                     # — this line is not a behaviour change and must not be
                     # read as one. An absent belief contributes `0.0` to an
                     # ADDITIVE score, which is the additive identity: the
                     # score is then the similarity half alone, the same choice
                     # `GraphRanker` makes when it drops the belief term. (The
                     # MULTIPLICATIVE gate is where the identity is 1.0 and
                     # absence must sort last — see `_claim_rank`.) The `or`
                     # form is kept so a `None` can never reach `round()`; the
                     # hit's own ``ep.ep_state`` says why, and a caller that
                     # needs that disclosure reads it from `tortoise_search`
                     # (this tool's response contract is {id,name,kind,confidence}
                     # and does not carry the state).
                     "confidence": round(
                         0.5 * r.get("scores", {}).get("rrf", 0.0) +
                         0.5 * (r.get("ep", {}).get("confidence_mean") or 0.0), 4)}
                    for r in results]
    except Exception:
        pass
    return _safe(_get_org_sdk().search_knowledge, query,
                 mode="entry_points", kind=kind_filter, limit=limit)


# ── Semantic Search (#6990) ────────────────────────────────────

def tortoise_search(query: str | None = None, kind: str | None = None,
                    threshold: float = 0.0, limit: int = 10,
                    min_confidence: float = 0.0,
                    order_by: str = "relevance",
                    entity_type: str = "point",
                    relationship_filter: str | None = None,
                    traversal_path: str | None = None) -> list[dict]:
    """Hybrid search with RRF fusion + EP annotation.

    entity_type: 'point' (default), 'event', 'subject', 'document', 'object', 'operator', or 'source'.
    Full-scan mode: omit query, set kind → all Points of kind (current-view
    by default — terminal statuses retracted/superseded/outdated/archived/
    deprecated excluded, #1391; the SDK tortoise_fts_query exposes
    include_terminal=True for the complete supersede-structure view).
    Best-match mode: provide query → RRF fusion of FTS + vector + structural.

    Two question shapes are answered from STATE instead of from the words, because
    their answer is a population and not a match set (#13557/#13558):
    a commitment question ("current commitments", "what are we committed to")
    reads the live commitments by KIND + STAGE — so it returns a plan/goal/target
    whose text never says "commitment" — and an ending question ("has anything
    been withdrawn", "what ended") reads the ended records, each with how it
    ended (its lifecycle word, the successor it names, or its terminal stage and
    outcome). No new argument and no new tool is needed for the ending question:
    the sentence reaches it. ⛔ THE COMMITMENT ONE HAS A FAMILY BOUNDARY, and it is
    a real caller obligation: the commitment kinds are OBJECT kinds (ONTOLOGY §5),
    so this call must pass `entity_type='object'` to receive them — with this
    tool's default `entity_type='point'` a commitment question still returns
    Points (the capstone's own Q1 point read, which already answered with the live
    claims). A single call does not return both families. The route is also taken
    only for a plain question: pass any retrieval knob (`threshold`,
    `min_confidence`, `order_by`, …) and this stays the relevance read it always
    was.

    ⛔ AND THE BOUNDARY IS THE WHOLE QUESTION, inclusive of what it must give up:
    the sentence is matched as a SHAPE, so an ending question with a trailing
    adverb or an added constraint keeps the relevance read instead of routing —
    `what has ended recently`, `have any claims been retracted in Q3` and
    `which claims were retracted by legal` are all RELEVANCE reads. That is
    deliberate, not an oversight: the population read cannot apply a narrowing,
    so routing would serve the whole ended set as if the caller's `in Q3` had
    been honoured. If you want the population, ask the question in its
    unqualified form (`what ended`, `have any claims been retracted`); if you want
    the narrowing applied, keep the qualified wording and this is the relevance
    read you asked for.

    Point results annotated with EP breakdown. confidence_mean is THE point's
    confidence (belief mean α/(α+β): persisted posterior when EP has run,
    else persisted prior mean) — and ``null`` with ``ep.ep_state: "absent"``
    when NOTHING is persisted, because there is then no belief to report.
    Never the neutral Beta(1,1) 0.5, which made "no evidence" and "a measured
    symmetric coin flip" the same number (#11702); ``tortoise_get_confidence``
    remains the EP prior read and still answers 0.5 for that case. contention
    is the structural edge-ratio family (a different quantity). min_confidence
    filters on confidence_mean (belief); defaults to 0.0 (no filter, and an
    absent claim is kept — any floor ABOVE 0.0 excludes it, since it has no
    number to clear it with).

    relationship_filter: 'predicate:target_id' — only return points connected to
        target_id via an operator with label=predicate
        (e.g., 'addresses:customerSegment-1').
    traversal_path: 'FromKind→ToKind' — only return points that participate in
        a relationship path of the form FromKind→ToKind (e.g., 'Product→Feature').

    order_by (#25, #560):
      - 'relevance' (default): pure RRF fusion order (FTS + vector + structural).
      - 'confidence': sort by the PERSISTED EP confidence (n.confidence — the
        same belief mean ep.confidence_mean carries, post-#2206).
      - 'graph': graph-informed rerank — weighted fusion of similarity +
        persisted EP confidence + operator connectivity + 30-day recency decay
        (tortoise.ranking.GraphRanker). Results annotated with a
        'graph_ranking' breakdown {similarity, graph_boost, recency_boost,
        final_score, variance, contested}.

    Contestation is surfaced, never scored: contested claims carry
    ep.contested=true + ep.variance (real EP posterior variance from persisted
    α/β) but are ranked exactly like any other claim with the same confidence
    (#580/#583).

    Note: threshold default changed from 0.3 (Phase 0 semantic search) to 0.0.
    RRF scores are rank-based (0.01-0.05 range typical), not cosine similarity (0-1).
    Use threshold > 0 to filter out very weak matches; the old 0.3 default would
    reject nearly all RRF results. (#20)
    """
    return _safe(_get_org_sdk()._tortoise_fts_query, query, kind=kind,
                 threshold=threshold, limit=limit,
                 entity_type=entity_type,
                 min_confidence=min_confidence, order_by=order_by,
                 relationship_filter=relationship_filter,
                 traversal_path=traversal_path)



def tortoise_expand_relationships(point_id: str) -> list[dict]:
    """Full relationship payload for ONE Point, incl. each related point's content.

    #1353 D14 — the expand side of the list/expand split: tortoise_search returns
    bounded state entries (IDs + labels + direction + peer state, no content);
    use this to read a single point's complete relationships, including the
    related points' full text, on demand (single-point fan-out is trivially cheap).
    """
    return _safe(_get_org_sdk().explore_connections, point_id,
                 include_content=True)


# ── Recall — epistemic intents (epic #898) ─────────────────────

# UC1 default exponents/weights for the multiplicative gate (Wave A).
# ⛔ ALIASED from `sdk.RECALL_STATE_PRESET`, never re-typed: the `recall=True` arm on
# `tortoise_check_confidence` resolves from the same dict, so a retune moves both.
_RECALL_STATE_DEFAULTS = RECALL_STATE_PRESET
# UC2 gap thresholds (Wave B).
_RECALL_GAPS_DEFAULTS = {"min_load": 1, "max_support": 2}
# UC3 subgraph expansion (Wave B).
_RECALL_SUBGRAPH_DEFAULTS = {"depth": 2, "completeness": "full"}
# Valid recall modes (preset + override pattern, #898 design-decision comment).
_RECALL_MODES = ("state", "gaps", "subgraph", "custom")


def tortoise_recall(query: str | None = None,
                    mode: str = "state",
                    kind: str | None = None,
                    limit: int | None = None,
                    include_superseded: bool = False,
                    min_confidence: float = 0.0,
                    relevance_exp: float | None = None,
                    confidence_exp: float | None = None,
                    centrality_weight: float | None = None,
                    seed: str | None = None,
                    depth: int | None = None,
                    completeness: str | None = None,
                    min_load: int | None = None,
                    max_support: int | None = None,
                    max_nodes: int | None = None) -> dict:
    """Epistemic recall — four intents via mode (preset + override pattern).

    mode="state" (default, UC1): "what is true and high-confidence right
    now". Multiplicative confidence gate
    (score = relevance^a × confidence^b × (1 + w_c·centrality)), excludes
    superseded/deprecated/retracted by default (include_superseded=True
    brings them back), object-centric (Objects + the Points about them
    ranked together), surfaces the most important arguments (operators),
    high-contention NANDs and mitigations, and flags contested claims with
    attached counter-evidence (never rank-penalized).

    mode="gaps" (UC2): load-bearing but under-supported claims — the weak
    links of a reasoning cycle. Graph-structure query (epistemic load vs
    epistemic support): score = load / (1 + support), with load = outgoing
    IMPL + outgoing NAND edges and support = incoming IMPL +
    extractedFrom→Source edges (reads IMPL/NAND whether operator-mediated
    or direct — reification rule). Requires ``query`` (topic scope) or
    ``kind`` (population scan). Preset: min_load=1, max_support=2, limit=20
    (all overridable).

    mode="subgraph" (UC3): the COMPLETE connected subgraph for a
    seed/topic — completeness-optimized (high recall, precision secondary),
    used before connecting a new document. Requires ``seed`` (node id,
    Source url, or topic text). Returns {nodes, edges, stats}.

    mode="custom": raw parameters, full control — params pass straight
    through to the state machinery with NO mode tuning (the underlying
    function defaults apply to anything unset). Mode-specific params
    (seed/depth/completeness/min_load/max_support/max_nodes) are NOT
    applicable to custom (custom is state-shaped).

    Per-mode defaults are set by the preset; every param is individually
    overridable per call.

    Returns {"mode": ..., "results": [...]} (state/gaps/custom — each result
    carries the standard SearchResult shape plus recall_ranking /
    gaps_ranking breakdowns) or {"mode": "subgraph", "nodes": [...],
    "edges": [...], "stats": {...}}.
    """
    if mode not in _RECALL_MODES:
        return _SafeError({
                       "mode": mode,
                       "error": f"recall mode {mode!r} not recognized — use "
                                f"state|gaps|subgraph|custom.",
                   })

    if mode == "gaps":
        results = _safe(
            _get_org_sdk()._recall_gaps, query, kind=kind,
            limit=limit if limit is not None else 20,
            min_load=min_load if min_load is not None else _RECALL_GAPS_DEFAULTS["min_load"],
            max_support=max_support if max_support is not None else _RECALL_GAPS_DEFAULTS["max_support"],
            include_superseded=include_superseded,
        )
    elif mode == "subgraph":
        results = _safe(
            _get_org_sdk()._recall_subgraph, seed or query,
            depth=depth if depth is not None else _RECALL_SUBGRAPH_DEFAULTS["depth"],
            completeness=completeness if completeness is not None else _RECALL_SUBGRAPH_DEFAULTS["completeness"],
            max_nodes=max_nodes if max_nodes is not None else 500,
        )
    elif mode == "custom":
        # Raw params, full control — no preset clamping.
        results = _safe(
            _get_org_sdk()._recall_state, query, kind=kind,
            limit=limit if limit is not None else 10,
            include_superseded=include_superseded,
            min_confidence=min_confidence,
            relevance_exp=relevance_exp if relevance_exp is not None else _RECALL_STATE_DEFAULTS["relevance_exp"],
            confidence_exp=confidence_exp if confidence_exp is not None else _RECALL_STATE_DEFAULTS["confidence_exp"],
            centrality_weight=centrality_weight if centrality_weight is not None else _RECALL_STATE_DEFAULTS["centrality_weight"],
        )
    else:  # state
        defaults = _RECALL_STATE_DEFAULTS
        results = _safe(
            _get_org_sdk()._recall_state, query, kind=kind,
            limit=limit if limit is not None else 10,
            include_superseded=include_superseded,
            min_confidence=min_confidence,
            relevance_exp=relevance_exp if relevance_exp is not None else defaults["relevance_exp"],
            confidence_exp=confidence_exp if confidence_exp is not None else defaults["confidence_exp"],
            centrality_weight=centrality_weight if centrality_weight is not None else defaults["centrality_weight"],
        )

    # _safe returns an _SafeError on SDK exceptions — surface it at the TOP
    # level so consumers never mis-parse results (#3926: never key presence).
    if isinstance(results, _SafeError):
        return {"mode": mode, **results}
    if mode == "subgraph":
        # recall_subgraph returns {nodes, edges, stats} — spread flat.
        return {"mode": mode, **results}
    return {"mode": mode, "results": results}


# ── EP Belief Propagation (#6908) ────────────────────────────────

def tortoise_compute_confidence(factors: Any = None,
                    evidence: Any = None,
                    anchors: Any = None,
                    max_hops: int = 1,
                    rel_filter: str = "IMPL|NAND",
                    direction: str = "both",
                    require_calibration: bool = True) -> dict:
    """Compute confidence via EP belief propagation. Returns {iterations, converged, confidences}.

    Pass anchors=[point_ids] for BFS subgraph selection.
    Calibration is required by default (#344): raises CalibrationError on
    uncalibrated graphs. Pass require_calibration=False to run on topology
    alone (explicit opt-out only).
    max_hops: BFS depth from anchors (default 1).
    rel_filter: edge types — "IMPL", "NAND", or "IMPL|NAND" (default).
    direction: IMPL traversal — "incoming", "outgoing", or "both" (default).

    #395 (delta C): no-arg (no factors/anchors) runs LOCAL EP over the dirty
    subgraph on stdio/embedded. Over HTTP the request-scoped SDK has no dirty
    state, so no-arg returns diagnostic "no_dirty_state_http" — factors or
    anchors are REQUIRED over HTTP. anchors + max_hops=None over HTTP is
    clamped to a deterministic bounded default (whole-component BFS is
    unbounded on a multi-tenant surface).
    """
    # #395 (delta C): HTTP no-arg is the disable-contract — a fresh
    # request-scoped SDK (mcp_auth.py:120) always has empty _dirty_roots, so
    # the no-arg path would silently return {} where today it runs whole-
    # graph EP (the #7288 timeout surface). Transport-aware branch lives in
    # the handler (precedent: _transport_mode checks at mcp_server.py:1304).
    # #1163: the graph is now the dirty-state source of truth — hydrate the
    # request-scoped SDK's persisted dirty roots; the diagnostic only fires
    # when the graph is TRULY clean (no persisted dirty state).
    if _transport_mode.get() == "http" and factors is None and anchors is None:
        sdk = _get_org_sdk()
        sdk._hydrate_dirty_roots()
        if not sdk._dirty_roots:
            return {"iterations": 0, "converged": True, "confidences": {},
                    "diagnostic": "no_dirty_state_http"}
    # anchors + max_hops=None over HTTP → clamp to a deterministic bounded
    # default (max_hops=None now means full connected subgraph — unbounded
    # BFS on a multi-tenant hosted surface is not acceptable).
    if _transport_mode.get() == "http" and max_hops is None:
        max_hops = 1
    factors = _parse(factors)
    evidence = _parse(evidence)
    anchors = _parse(anchors)
    return _safe(_get_org_sdk()._compute_confidence, factors, evidence,
                 anchors=anchors,
                 max_hops=max_hops, rel_filter=rel_filter,
                 direction=direction,
                 require_calibration=require_calibration)


def tortoise_set_point_baseline(claim_id: str, alpha: float, beta: float) -> dict:
    """Set Beta prior evidence for a claim."""
    return _safe(_get_org_sdk()._set_point_baseline, claim_id, alpha, beta)


def tortoise_get_confidence(claim_id: str,
                            require_calibration: bool | None = None) -> dict:
    """Get EP confidence for a claim: {mean, variance, alpha, beta}.

    #1157: the (possibly writing) lazy-dream read is gated on calibration
    state like the other EP surfaces — CalibrationError when evidence points
    are uncalibrated. None (default) resolves to the shared fail-closed
    posture TORTOISE_EP_REQUIRE_CALIBRATION (default True, post-#344); pass
    False explicitly to opt out.
    """
    return _safe(_get_org_sdk()._get_confidence, claim_id,
                 require_calibration=require_calibration)


def tortoise_calibrate_summary() -> list[dict]:
    """Audit graph calibration state. Returns per-point guidance."""
    return _safe(_get_org_sdk()._calibrate_summary)


def tortoise_dream(full: bool = False, dirty_only: bool = True,
                   max_hops: int = 2,
                   require_calibration: bool | None = None,
                   mode: str | None = None,
                   budget: int | None = None) -> dict:
    """Run EP stabilization (dreaming, #85).

    Stabilizes confidence values after batch writes without an explicit
    compute_confidence call. Default: dreams the accumulated dirty subgraph
    (incremental). Set full=True for whole-graph stabilization.

    mode (epic 903-C6, #1244): explicit strategy override ∈ {"local",
    "stale-first", "full"} — wins over full/dirty_only (I1 precedence);
    None → auto-select. budget: per-pass operator cap; an explicit budget a
    full pass cannot satisfy raises BudgetExceededError (→ ERR_QUOTA).

    #1157: the EP write is gated on calibration state — CalibrationError when
    evidence points are uncalibrated. None (default) resolves to the shared
    fail-closed posture TORTOISE_EP_REQUIRE_CALIBRATION (default True,
    post-#344); pass False explicitly to opt out.

    #329: EXCLUDED from tenant HTTP — whole-graph EP is CPU-heavy
    (operator/stdio only; REST /v1/dream is separately budgeted).
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    # Epic 903-C11 (#1249): validate mode BEFORE _safe (the wrapper swallows
    # exceptions into plain error dicts) — unknown mode → ERR_INVALID
    # (E2E-8.3 convention — named valid values in the message).
    if mode is not None and mode not in ("local", "stale-first", "full"):
        return _SafeError({"error": (
                       f"unknown dream mode {mode!r} — expected one of "
                       "'local', 'stale-first', 'full'"), "code": ERR_INVALID})
    return _safe(_get_org_sdk()._dream, dirty_only=dirty_only, full=full,
                 max_hops=max_hops,
                 require_calibration=require_calibration,
                 mode=mode, budget=budget)


def tortoise_dream_health() -> dict:
    """Dream observability (epic 903-C7, #1245): the zero-output silent-death
    alarm verdict + health record (last pass, coverage, failure rate,
    region_attempts, warm-start savings). Embedded call-triggered evaluator
    (no daemon per #176)."""
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    return _safe(_get_org_sdk()._dream_health_check)


def tortoise_update_point(id: str, props: Any) -> dict:
    """Update properties on a Point. Safe — modifies one Point only."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk().update_knowledge, "points",
                              truth_carried=True), id, **(props or {}))

def tortoise_create_operator(op_type: str, source_id: str, target_ids: Any,
                              direction: str = "bidirectional",
                              semantics: str | None = None) -> dict:
    """Create an operator connecting Points.
    
    op_type: 'IMPL' (A supports B), 'NAND' (A contradicts B),
             'coherence' (A is a NECESSARY CONDITION for B: an unmet condition
             drags B down, a met one never lifts it — #12067),
             'composedOf'/'decomposesInto'/'contains'/'wraps' → stored as hasPart edge.
    source_id: source/parent Point ID.
    target_ids: target/child Point IDs (1 for IMPL/NAND, N for part/whole).
    semantics: Layer-2 meaning — the closed vocabulary ('addresses',
      'supports', 'refutes', 'mutuallyExclusive', 'hasPart', 'related', …).
      Supplying it RESOLVES the direction: a one-way meaning records
      'unidirectional' (addresses / supports / refutes), a mutual one
      'bidirectional' (hasPart / mutuallyExclusive / mutuallySupportive).
      The basis used is recorded on the operator as 'direction_basis'. An
      unknown word warns and the write proceeds (warn-not-block). This is the
      write half of the three-layer relation model (#7852, owner-approved).
    direction: 'bidirectional' (default) or 'unidirectional' — EP propagation
      direction. Default is mutual (both directions); pass 'unidirectional'
      for a directed attack (attacker's truth penalizes the target, no
      back-pressure). An explicitly different value outranks `semantics`.

    → See /skill:tortoise-graph-reasoning for proper usage:
      annotation, mitigation, NAND constraints, veracity vs implication.
    """
    target_ids = _parse(target_ids)
    # #329 batch cap on operator target fan-out
    from tortoise.quota import MAX_OPERATOR_TARGETS
    if isinstance(target_ids, list) and len(target_ids) > MAX_OPERATOR_TARGETS:
        return _SafeError({"error": f"create_operator target_ids exceed the cap "
                                    f"({MAX_OPERATOR_TARGETS})",
                           "code": ERR_QUOTA})
    return _safe(_quota_gated(_get_org_sdk()._create_operator, "points",
                              abuse_weight=1, truth_carried=True),
                 op_type, source_id, target_ids,
                 direction=direction, semantics=semantics)


def tortoise_annotate_operator(id: str, bias: float, precision: float,
                                consistency: float, directness: float) -> dict:
    """Annotate an operator Point with structured epistemic dimensions.

    bias: 0-1 — hidden stake beyond stated position.
    precision: 0-1 — how narrow/well-defined the relevance claim is.
    consistency: 0-1 — stability across contexts.
    directness: 0-1 — how directly source bears on target.
    """
    return _safe(_quota_gated(_get_org_sdk()._annotate_operator, "points",
                              truth_carried=True),
                 id, bias, precision, consistency, directness)


def tortoise_get_operator(id: str) -> dict:
    """Get an operator Point by ID. Returns all properties including annotation dimensions.
    Raises error if the Point is not an operator.
    Alias → get(id, type='operator') (epic #888 W3).

    ⚠️ Extending its registry `description` (see `tool_registry.py`) is safe here
    ONLY because `tortoise_get_operator` is a RETIRED name, and both gates that
    would otherwise move are keyed to LIVE entries: a live description is
    snapshotted into `config/surface-manifest.yml`'s `job:` field and compared by
    `tools/surface_manifest.py check`, and the served row's handler docstring is
    digested by `tools/surface-guard.py`. The retired row carries `use_instead`
    and NEITHER a `job:` nor a `served_from`, so nothing derives a GATE from this
    entry's `description` — though its `use_instead`/`sdk_method`/`http_policy` ARE
    still compared, and the description is still what the RETIRED shim advertises.
    Editing the live `tortoise_get_entity` text is the change that needs the owner's
    approval and a manifest re-cut.

    ⚠️ ARMED MODES (`TORTOISE_RECORD_SERVE`) change TWO of those sentences (#12941):
    a found operator also names the store that answered (`servedFrom` /
    `fallbackReason`), and an answer no reachable store could SEE returns
    `residency: "not-hot"` — which is an IMPAIRMENT, deliberately not the "not an
    operator" error, because a store that could not see the node cannot establish
    anything about the graph. A genuine non-operator Point still answers the plain
    `{"error": "Point … is not an operator"}` dict, and an established absence is
    still `{}`.

    With `TORTOISE_RECORD_SERVE` unset the seam is never consulted and the answer is
    the pre-#12941 one — BUT the residency marker is armed SEPARATELY: with
    `TORTOISE_RESIDENCY` on, a cache that declares itself PARTIAL and does not cover
    the id still answers `{"residency": "not-hot"}` here, exactly as on every other
    point door (#7952). Neither flag is set by default."""
    # #12941: this door reads a POINT by id, so it honours the record seam like
    # `tortoise_get_point` does — an operator written and then verified must not
    # read back ABSENT (the issue's own measured population: 5 operators in the
    # record, 0 in the cache).
    point = _read_point_served(id)
    # _safe reports ANY failure as an _SafeError — itself a dict subclass — so
    # the non-operator guard below would match a failed call and fabricate a
    # domain fact ('is not an operator'), discarding the real cause. Surface
    # the typed failure FIRST (#4576; same pattern as #3926).
    if isinstance(point, _SafeError):
        return point
    if isinstance(point, dict) and point.get("residency") == "not-hot" \
            and "id" not in point:
        # ⛔ `not-hot` is an IMPAIRMENT, not a domain fact. Without this arm the
        # guard below would read a dict with no `is_operator` and answer "Point
        # … is not an operator" — inventing a fact about the graph from a store
        # that could not see it, which is the #4576 class in the other direction.
        return point
    if isinstance(point, dict) and point and not point.get("is_operator"):
        # ⛔ DELIBERATELY a plain dict, NOT `_SafeError` (#4576, pinned by
        # `test_get_operator_still_rejects_real_non_operator` and named as a
        # deliberate residual in `tortoise/activation_scorecard.py`'s refusal
        # telemetry contract): this is a SUCCESSFUL fetch reporting a domain fact,
        # not a refused call. Typing it would classify it `exec_error`/`safe_error`
        # and hand a caller a failure verdict for an answer that arrived.
        # #11153's verdict flip does NOT reach it, on purpose.
        return {"error": f"Point {id!r} is not an operator"}
    return point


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


def tortoise_file_decision(options: Any, evidence: Any,
                           choice: int | None = None,
                           option_entities: Any = None) -> dict:
    """File a simple decision directly to the graph.

    Writes the decision as an ``:Event {eventKind: decision}`` concluded at the
    chosen option (an ``endedAt``, a ``selectedIn`` edge and the lifecycle word),
    one ``consideredIn`` participation edge per option, one ``WorkItem`` entity
    per option description (or — when ``option_entities`` is passed — no new
    option node at all), and one ``statement`` Point per evidence string with an
    IMPL edge to the chosen option. No ``pointKind: option`` is minted (#15147
    S6). Under 5 graph writes per option.

    options: list of option descriptions (e.g. ["JSON", "YAML", "TOML"])
    evidence: list of evidence statements supporting the choice
    choice: 0-indexed option index (e.g. 0 = JSON), or None to file an OPEN
        decision (no selection, no endedAt)
    option_entities: ids of EXISTING entities to use as the options; when this is
        passed the option lists are read positionally and nothing is created

    Returns {decision_id, outcome, selected_option_id, status, option_ids:
    [...], evidence_ids: [...]}.
    """
    options = _parse(options)
    evidence = _parse(evidence)
    if option_entities is not None:
        option_entities = _parse(option_entities)
    # #329 batch caps
    from tortoise.quota import MAX_FILE_DECISION_EVIDENCE, MAX_FILE_DECISION_OPTIONS

    #: Containers whose `len` IS the walk — exactly these types, not subclasses.
    #: `__len__` on anything else is a CLAIM (a container of 51 ids may answer 1),
    #: and a cap that believes it is a cap the caller writes through.
    _COUNTED_BY_LEN = frozenset(
        {list, tuple, dict, set, frozenset, str, bytes, bytearray, range})

    def _menu(value: Any, truth_tested: bool = False) -> tuple[Any, int]:
        """The value the writer will iterate, and how many items that is.

        ⛔ THE CAP IS A SIZE TEST, NOT A TYPE TEST (#15520 review, rounds 2-6).
        `isinstance(value, list)` is a cap a caller steps around by wrapping the
        same ids in another container: `_parse` decodes JSON **strings** only, so
        a JSON OBJECT arrives as a `dict` and a direct caller can pass a tuple —
        and `sdk._file_decision` iterates whatever it gets (a dict iterates its
        KEYS), writing one `consideredIn` edge per element. Measured before this
        fix: 51 ids as a list → `ERR_QUOTA`, the same 51 as a tuple or as a dict's
        keys → 51 edges written.

        The count and the value are returned TOGETHER, and they are derived from
        ONE walk: a value whose type is in `_COUNTED_BY_LEN` is counted by its own
        `len` (the same number the writer walks — those are the builtins, where
        `len` IS the truth), and EVERYTHING ELSE is materialised through the
        ordinary iteration protocol and counted as the list the writer receives.
        Materialising is what makes the invariant hold rather than merely read
        well: a `__len__` of the caller's own invention cannot move the count, a
        generator cannot be counted and then written empty, and the legacy
        `__getitem__`-only sequence (no `__len__`, no `__iter__`, still iterable)
        still walks.

        A `str` is sized like any builtin, and NOT exempted: `_parse` has already
        decoded a real JSON list/object, so a string surviving to here is the
        un-decoded form the writer iterates one CHARACTER at a time
        (`labels = list(options)`, `for ev in evidence`) — 51 WorkItems out of one
        "option", which is the amplification this cap exists to stop.

        A value that cannot be walked at all — a scalar, or a container whose
        iteration raises — is REFUSED here as `-1`, and the caller answers
        `ERR_INVALID` (a tool-level param error, never a raise: this helper runs
        BEFORE `_safe`, so raising would take the exception out of the tool). The
        refusal is not an over-block: the write would fail on the same walk. It is
        also not the `#1934` case `_tag_gate` records — that note forbids refusing
        a NON-list value the SDK writes happily, and this is a value it cannot
        iterate at all.

        A non-list value that IS walkable is CAPPED, never refused outright, for
        that same #1934 reason — and `options` alone is exempt when it is FALSY, with
        a count of 0, because `sdk._file_decision` TRUTH-TESTS it (`if options:`, then
        labels from the graph) and skips it entirely. `evidence` and
        `option_entities` are iterated UNCONDITIONALLY (a `for` and a comprehension),
        so a falsy one is still walked and must still be sized — `truth_tested` says
        which argument this is, per call.

        The builtin test is IDENTITY, never `in`: a metaclass can define
        `__eq__`/`__hash__` so that `type(value) in frozenset({list, ...})` is True
        for its own class — the same `__len__` claim, one level up.
        """
        if value is None:
            return None, 0
        if any(type(value) is kind for kind in _COUNTED_BY_LEN):
            return value, len(value)
        if truth_tested:
            # ⛔ THE TRUTH TEST COMES FIRST, and it is the WRITER's own test: `options`
            # is reached through `if options:` and skipped entirely when falsy (labels
            # then come from the graph). Materialising it before this check would turn
            # a falsy container into a TRUTHY list — the caller's labels would silently
            # replace the graph's names — and would charge a cap on items nobody walks.
            try:
                if not value:
                    return value, 0
            except Exception:  # an uncooperative `__bool__` is not a refusal
                pass
        try:
            walkable = list(value)
        except Exception:
            # Not walkable. The WRITER cannot walk it either, so the write would fail
            # on the same iteration — that is what makes refusal safe for every
            # argument it iterates.
            return value, -1
        return walkable, len(walkable)

    options, n_options = _menu(options, truth_tested=True)
    evidence, n_evidence = _menu(evidence)
    if option_entities is not None:
        option_entities, n_option_entities = _menu(option_entities)
    else:
        n_option_entities = 0

    # ONE loop, so the three arguments cannot drift apart in shape: a value the
    # helper could not read is ERR_INVALID, a walkable one over its cap is
    # ERR_QUOTA, and the bodies are the ones these doors already answer with.
    for _name, _n, _cap in (
            ("options", n_options, MAX_FILE_DECISION_OPTIONS),
            ("evidence", n_evidence, MAX_FILE_DECISION_EVIDENCE),
            ("option_entities", n_option_entities, MAX_FILE_DECISION_OPTIONS)):
        if _n < 0:
            return _SafeError({"error": f"file_decision {_name} is not a readable "
                                        "list of items", "code": ERR_INVALID})
        if _n > _cap:
            return _SafeError({"error": f"file_decision {_name} exceed the cap "
                                        f"({_cap})",
                               "code": ERR_QUOTA})
    if options:
        try:
            _validate_option_labels(options)
        except ValueError as exc:
            return _SafeError({"error": str(exc), "code": ERR_INVALID})
    # ⛔ `option_entities` is on the SAME AXIS as `options`: it opens the MENU
    # instead of the labels (one `consideredIn` edge plus one existence probe per
    # id, `sdk._file_decision`), and it arrived as a kwarg the two caps above never
    # saw — 500 ids paid one quota unit and cleared a batch cap the description
    # path respects. It is in the weight too, because the cap bounds ONE call and
    # the weight is what the abuse engine sees.
    result = _safe(_quota_gated(_get_org_sdk()._write_question, "points",
                          abuse_weight=lambda r, a, k: (
                              1
                              + max(len(a[0] or []),
                                    len((k or {}).get("option_entities") or []))
                              + len(a[1] or [])),
                          truth_carried=True),
                   options, evidence, choice, **(
                       {} if option_entities is None
                       else {"option_entities": option_entities}))
    # #3926: gate on the typed failure result, never on key presence.
    if not isinstance(result, _SafeError):
        # #3784: this call IS the observation — a decision was filed.
        _maybe_onboarding_auto_complete(decision_observed=True)
    return result


def tortoise_file_human_approval(approver_id: str, artifact_id: str,
                                 point_ids: Any,
                                 decision_content: str | None = None) -> dict:
    """File a human approval of a planning artifact to the graph (#531).

    Records an Event (eventKind: humanApproval) with full provenance
    (approver, artifact, approved claims), carries the EP evidence prior on that
    Event, and fans out unidirectional IMPL edges (label approvedBy) from it to
    the approved claim Points so dependent claims strengthen. ⛔ No decision
    Point is created any more (#15147 S7: a decision IS an Event), so
    `decision_point_id` in the reply is always null.

    approver_id: Subject id of the human approving
    artifact_id: Object id, or the url of the document Source, of the artifact
        being approved
    point_ids: claim Point ids being approved
    decision_content: optional content override for the approval record

    Returns {event_id, decision_point_id, impl_operator_ids, confidence_delta}.
    """
    point_ids = _parse(point_ids)
    return _safe(_quota_gated(_get_org_sdk()._record_decision, "points",
                              abuse_weight=1, truth_carried=True),
                 approver_id, artifact_id, point_ids, decision_content)


def tortoise_delete_point(id: str, dry_run: bool = False) -> dict:
    """Delete a Point. DESTRUCTIVE — requires human confirmation. Cannot be undone.

    dry_run=True previews the blast radius — the point and every edge that
    would be removed — and changes nothing; dry_run=False (default) deletes.
    """
    if dry_run:
        return _safe(_preview_delete_point, _get_org_sdk(), id)
    return _safe(_get_org_sdk()._delete_point_wrapped, id)


def tortoise_invalidate(id: str, corrected_by_id: str,
                        dry_run: bool = False) -> dict:
    """Mark a Point outdated with a CORRECTS edge from the correcting Point.

    The `corrected_by_id` point CORRECTS the invalidated point.
    Returns {invalidated, id, corrected_by}.

    dry_run=True previews the transition (one point outdated, one CORRECTS
    edge added) and changes nothing; dry_run=False (default) applies it.
    """
    if dry_run:
        return _safe(_preview_invalidate, _get_org_sdk(), id, corrected_by_id)
    return _safe(_quota_gated(_get_org_sdk()._invalidate_point, "points",
                              truth_carried=True), id, corrected_by_id)


def tortoise_supersede(old_id: str, new_id: str, transfer_edges: bool | None = None,
                       dry_run: bool = False) -> dict:
    """Replace a node with a successor, keeping the history — the arm follows the OLD node's label.

    A Point gets the full supersede: CORRECTS edge + outdated flag + edge transfer.
    An Object/Subject gets the family supersede: status + successor NAME + instant,
    with no edge transfer.

    transfer_edges=None (default, NOT SUPPLIED): the SDK picks the arm by the
    OLD node's label. transfer_edges=True: full supersede — all edges move from
    old to new. transfer_edges=False: invalidate behavior — mark old outdated
    with a CORRECTS edge only (no edge transfer). Both explicit values are
    POINT-ONLY and are REFUSED on an Object/Subject. Absorbs tortoise_invalidate.
    Returns {invalidated, id, corrected_by} (+ edges_transferred when the
    supersede arm ran) for a Point, {superseded, id, label, superseded_by,
    superseded_at} for an Object/Subject.

    ⛔ The default is `None`, not `True` (#12914 review P3 + re-review finding 2):
    passing `True` is a CALLER CHOICE the Object/Subject arm cannot honour, so it
    is REFUSED there rather than silently dropped — and this container must not
    manufacture that choice on the caller's behalf by defaulting to it. It passes
    the value through UNCHANGED; the SDK owns the one dispatch rule.

    dry_run=True previews what would change — the same arm and the same FAMILY-ARM
    checks, nothing written — and reports the node count the write would touch.
    ⛔ It is NOT refusal parity with the write on every shape: the write continues
    into `update_knowledge` -> `_update_entity`, whose label-surface guards an
    `:Event` row and a `:Source` row fail, and the preview does not run those. On
    the hybrid shapes `:Object:Event` / `:Subject:Event` / `:Object:Source` /
    `:Subject:Source` the preview says "would supersede" and the write refuses
    (fail-closed, nothing written; tortoise#13114). dry_run=False (default)
    applies the supersede.
    """
    if dry_run:
        return _safe(_preview_supersede, _get_org_sdk(),
                     old_id, new_id, transfer_edges)
    res = _safe(_quota_gated(_get_org_sdk().supersede_knowledge, "points",
                             truth_carried=True),
                old_id, new_id, transfer_edges=transfer_edges)
    if isinstance(res, dict) and not res.get("error"):
        try:
            from tortoise import sense_making
            from tortoise.ep_visibility import current_ep_visibility_scope, is_id_visible

            target_id = str(res.get("id") or res.get("old_id") or old_id)
            vis_set = current_ep_visibility_scope()
            if vis_set is None or (
                is_id_visible(target_id, vis_set) and is_id_visible(str(new_id), vis_set)
            ):
                org_id = _current_org_id.get()
                graph_id = _current_graph_id.get()
                hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
                ws_url = sense_making.build_workspace_url(
                    "entity",
                    target_id,
                    graph_id=graph_id,
                    drawer="supersession",
                    hosted=hosted,
                )
                if ws_url:
                    res = {**res, "workspace_url": ws_url}
        except Exception:
            pass
    return res


def tortoise_retract_point(id: str, dry_run: bool = False) -> dict:
    """Tombstone-retract a Point — status='retracted' (point stays in graph).

    Terminal state transition; default query/list surfaces exclude retracted
    points (opt-in via include_retracted). Raises ValueError if the point is
    missing, is an operator, or is already terminal (the shared terminal
    vocabulary: status in live.TERMINAL_EXCLUDED_STATUSES OR the legacy
    outdated=true flag).

    dry_run=True previews the one-node status transition (and runs the same
    guard, so a rejected input is rejected here too) and changes nothing;
    dry_run=False (default) retracts.
    """
    if dry_run:
        return _safe(_preview_retract_point, _get_org_sdk(), id)
    return _safe(_quota_gated(_get_org_sdk()._retract_point, "points",
                              truth_carried=True), id)


def tortoise_poll_events(after: str | None = None, types: Any = None,
                         limit: int = 100) -> dict:
    """Poll graph/claim events after an opaque cursor (at-least-once).

    Returns {events: [...], next_cursor}. after=None → tail (oldest retained).
    Expired cursor → structured error ('cursor expired — replay from tail');
    malformed cursor → 'invalid cursor'. types: comma-free list of event types
    (12 registered claim types: PointAdded, OperatorAdded, PointRetracted,
    PointSuperseded, OperatorAnnotated, PointPromoted, OperatorPromoted,
    DedupeRecorded, DedupeRejected, ObjectSuperseded, PointInvalidated,
    PointRevised) or None for all. `PointRevised` rows exist, and the response
    additionally carries `changes` (per-claim before→after deltas, #2353), only
    while `TORTOISE_CHANGE_FEED` is enabled.

    readOnlyHint covers user-visible state: the poll NEVER mutates user
    content. A rare maintenance purge (retention) may run at most once per
    TORTOISE_EVENT_RETENTION_INTERVAL — an internal housekeeping DELETE of
    expired :GraphEvent nodes, gated so steady-state polls are read-only.
    """
    if types is not None:
        types = _parse(types)
        if not isinstance(types, list):
            types = [types]
    return _safe(_get_org_sdk().poll_events, after=after, types=types, limit=limit)


def tortoise_events_poll(after: str | None = None, types: Any = None,
                         limit: int = 100) -> dict:
    """RETIRED name, still served through the #3883 shim (#11609 lane P7).

    The approved target row 8 is `poll_events`, and this door's whole body is
    `tortoise_poll_events` — so the retirement loses no capability and the shim
    answers byte-identically. Kept as a module-level function because
    `build_retired_tools`/`FastMCPAdapter` resolve a handler by `globals()[name]`
    (#2210): a retired name with no function would be advertised and not served.
    """
    return tortoise_poll_events(after=after, types=types, limit=limit)


# ── Navigation (#6962, #6963, #6964) ─────────────────────────────

def tortoise_entity_profile(entity_id: str, hops: int = 2,
                             graph_name: str = "tortoise",
                             pointKind: str | None = None,
                             confidenceMin: float | None = None) -> dict:
    """Entity-centric traversal — BFS from entity node, categorize connected nodes.

    Returns {entity: {...}, connected: {points, operators, documents, events,
    subjects, objects, sessions, other}} — every bucket always present, and each
    neighbour filed under the ONE bucket its type declares (#15097; the mapping
    is the ontology's, `docs/ONTOLOGY.md` §2). ⛔ A `:Source` is NEVER a `point`
    (a document IS a Source — D10/§4.4) and an OPERATOR is filed under
    `operators`, not presented as a peer belief: before #15097 every label the
    walk did not recognise fell through to `points`, so a claim with provenance
    read as "no connections" to a caller reading the typed buckets.
    Optional filters: pointKind, confidenceMin.
    """
    from tortoise.navigation import entityProfile
    proj = _get_org_sdk()._get_proj()
    # #236: HTTP mode ignores the USER-SUPPLIED graph_name — org graph
    # authoritative (cross-tenant injection guard). Stdio honors it (operator
    # use). #9340: the graph the call SELECTED still wins over the workspace
    # default, or this tool advertises an argument it then ignores.
    if _transport_mode.get() == "http":
        graph_name = _dispatch_graph_name()
    return _safe(entityProfile, proj.db, graph_name, entity_id,
                  hops=hops, pointKind=pointKind, confidenceMin=confidenceMin)


def tortoise_traverse(entity_id: str, max_hops: int = 2,
                       graph_name: str = "tortoise") -> dict:
    """Multi-hop graph traversal from entity following ALL relationship types.

    Returns {entity: {...}, nodes: [{node, relationship, depth}, ...]}.
    """
    from tortoise.navigation import tortoise_traverse as _traverse
    proj = _get_org_sdk()._get_proj()
    # #236: HTTP mode ignores the user-supplied graph_name (cross-tenant
    # guard); #9340: the SELECTED graph is still honoured over the default.
    if _transport_mode.get() == "http":
        graph_name = _dispatch_graph_name()
    return _safe(_traverse, proj.db, graph_name, entity_id, max_hops)


def main():
    _transport_mode.set("stdio")
    # #2203: the stdio server must terminate its embedded redis-server child
    # when the parent is killed — SIGTERM from the harness/session teardown,
    # SIGHUP on terminal/session death, SIGINT when the process started with
    # it ignored (non-tty stdin). The guard's handler closes every live
    # embedded server INLINE (registry of guarded FalkorDB clients) and then
    # re-raises the signal, so the server dies with the parent on any of
    # those kills — no dependence on atexit or on unwinding the event loop.
    # (Client disconnect = stdin EOF → mcp.run returns → the explicit close
    # after it below.) Idempotent.
    from tortoise.embedded_lifecycle import (
        close_embedded_clients,
        embedded_clients_snapshot,
        install_embedded_signal_cleanup,
    )
    install_embedded_signal_cleanup()
    # #7728: this entrypoint owns only the embedded servers IT opens. Snapshot
    # the process's live embedded clients BEFORE `_get_sdk()` below opens
    # this server's, so the normal-return teardown closes ours and leaves a
    # co-tenant's running (e.g. the session-scoped `shared_proj` fixture in an
    # in-process pytest run, whose later tests would otherwise connect to a
    # socket dir we just rmtree'd). The terminating-signal path still closes
    # everything — there the process is dying, so every child must go. In a
    # real stdio process the snapshot is empty, so this is a no-op there.
    _clients_before_main = embedded_clients_snapshot()
    # #2204: announce dev mode (no auth) at the actual serve start, NOT at
    # module import — incidental importers (hosted_api, doctor, tests) must
    # stay quiet. Stdio is the only path that cannot carry auth headers, so
    # the announcement lives here (python -m tortoise.mcp_server and
    # `tortoise serve` both funnel through main()).
    if _is_dev_mode():
        _log.warning("TORTOISE_API_KEY not set — running in dev mode (no auth)")
    monitoring.register(_get_sdk())
    uri = os.environ.get("TORTOISE_DB_URI")
    db_path = os.environ.get("TORTOISE_DB_PATH")
    if not uri and not db_path:
        if os.environ.get("TORTOISE_ALLOW_EMBEDDED") == "1":
            _log.warning(
                "Neither TORTOISE_DB_URI nor TORTOISE_DB_PATH set — running "
                "embedded (empty graph). Test-only escape hatch."
            )
        else:
            _log.error(
                "Neither TORTOISE_DB_URI nor TORTOISE_DB_PATH is set. MCP would "
                "silently connect to an empty embedded DB. Set TORTOISE_DB_URI "
                "(docker://...) or TORTOISE_DB_PATH (canonical embedded path) in "
                "the environment or .env, then restart. "
                "Override with TORTOISE_ALLOW_EMBEDDED=1 (test only)."
            )
            sys.exit(1)
    # #942: embedded FalkorDBLite is SINGLE-WRITER / EVAL-ONLY. `not uri` is
    # NOT the predicate — _get_sdk treats a bare-path TORTOISE_DB_URI as
    # embedded (backward compat), and that path must warn too. Placed AFTER
    # the config-error guard above so a missing-config exit stays clean.
    # Single-fire: `tortoise serve` stdio and the tortoise-serve console
    # script both funnel here; no other entrypoint prints it for stdio.
    if not _is_db_uri(uri):
        from tortoise._embedded import EMBEDDED_EVAL_BANNER

        print(EMBEDDED_EVAL_BANNER, file=sys.stderr)
    # #9494: `main()`'s own import block above loads modules the module body
    # never did (`tortoise._embedded`, `embedded_lifecycle`), so baseline again
    # once they are in — otherwise their edits between start and the first health
    # call would be absorbed silently, the #9494 window in miniature.
    _code_freshness.observe(deep=True)
    from tortoise.transport import _stdio_transport
    token = _stdio_transport.set(True)
    try:
        mcp.run(transport="stdio")
    finally:
        _stdio_transport.reset(token)
        # #2203: deterministic teardown when the stdio session ends (client
        # disconnect / stdin EOF / abnormal session end) — close every
        # embedded server THIS main() opened NOW instead of relying on
        # atexit ordering; a no-op when nothing was opened (docker-URI
        # mode), idempotent (already-closed clients skip). #7728: scoped by
        # the pre-`_get_sdk()` snapshot so a co-tenant's server survives.
        close_embedded_clients(exclude=_clients_before_main)


# ── P0 Group 3: Checkpoint, Diary, Status, Ingest ──────────────

def tortoise_checkpoint(items: Any,
                        agent_name: str = "checkpoint",
                        threshold: float = 0.95) -> dict:
    """Session batch save — two-tier dedup (content hash + embedding similarity).

    items: [{wing, room, content}, ...]
    agent_name: name for provenance events (default: "checkpoint")
    threshold: cosine similarity for semantic dedup (0.0-1.0).
               Set to 1.0 to disable semantic dedup (hash-only).
    Returns {filed: N, duplicates: M}.
    """
    items = _parse(items)
    # #329 batch cap: a single checkpoint call must not create unbounded nodes
    from tortoise.quota import MAX_CHECKPOINT_ITEMS
    if isinstance(items, list) and len(items) > MAX_CHECKPOINT_ITEMS:
        return _SafeError({"error": f"checkpoint items exceed the batch cap "
                                    f"({MAX_CHECKPOINT_ITEMS})",
                           "code": ERR_QUOTA})
    return _safe(_quota_gated(_get_org_sdk()._checkpoint, "points",
                          abuse_weight=lambda r, a, k: int((r or {}).get("filed") or 0),
                          truth_carried=True), items,
                 agent_name=agent_name, threshold=threshold)


def tortoise_diary_write(agent_name: str, entry: str,
                         topic: str | None = None,
                         wing: str | None = None) -> dict:
    """Write an agent diary entry (AAAK format suggested).
    Creates a Point with pointKind=diary, authoredBy=agent.
    """
    # ⛔ #13829 — TRUTH-CARRIED, for the SAME reason `tortoise_create_point`'s
    # shim is: this retired door still ANSWERS, and its write relays to
    # `TortoiseSDK._create_point` (`sdk.py::_diary_write` → `self._create_point(
    # "diary", …)`), the one writer whose proof (journal first, then a cache fold
    # that consumes `cache_fold_denial`) the declaration rests on. ONE write per
    # call, so one published verdict and one consumer. Left undeclared, an
    # over-cap tenant's diary write was REFUSED at the door while the SAME write
    # through `tortoise_create_entity(type="diary")` was served — the two
    # spellings of one write disagreeing about the ruling on #13989.
    return _safe(_quota_gated(_get_org_sdk()._diary_write, "points",
                              abuse_weight=1, truth_carried=True),
                 agent_name, entry, topic=topic, wing=wing)


def tortoise_diary_read(agent_name: str, last_n: int = 10,
                        wing: str | None = None) -> list[dict]:
    """Read recent diary entries for an agent, newest first.

    Alias → list_knowledge(kind='diary', agent=...) (#4282 row 4)."""
    return _safe(_get_org_sdk()._list_knowledge, "diary", agent=agent_name,
                 limit=last_n, wing=wing)


def tortoise_list_graphs() -> list[str]:
    """List graph namespaces. HTTP: only namespaces reachable by the calling
    credential. Stdio: full namespace list in operator context.
    Alias → graph_overview(section='graphs') (epic #888 W3).
    """
    return _graph_discovery()


def _graph_discovery(*, include_metadata: bool = False) -> Any:
    """Apply the same hosted graph discovery policy to namespaces and metadata."""
    from tortoise.transport import _selfhost_transport

    http = _transport_mode.get() == "http"
    org_id = _mcp_auth._current_org_id.get()
    if include_metadata and (not http or not org_id or _selfhost_transport.get()):
        return {"graphs": []}

    graphs = _safe(_get_org_sdk()._list_graphs)
    if not isinstance(graphs, list) or not http:
        return graphs

    policy = _mcp_auth.current_effective_policy()
    restricted = bool(getattr(policy, "is_restricted", False))
    rows: list[dict] = []
    if org_id:
        # A control-plane failure cannot widen discovery for a restricted key.
        with contextlib.suppress(Exception):
            rows = _mcp_auth.reachable_graph_rows(org_id)

    if restricted and rows:
        read_mode = getattr(policy, "read_mode", "none")
        if read_mode == "none":
            rows = _mcp_auth._accessible_rows(rows, policy, writes=True)
        else:
            readable = _mcp_auth._accessible_rows(rows, policy, writes=False)
            # An explicit write target is discoverable alongside readable
            # graphs. A broad write grant cannot widen a narrowed read grant.
            if getattr(policy, "write_mode", "none") == "single":
                readable += _mcp_auth._accessible_rows(rows, policy, writes=True)
            rows = readable

    by_namespace = {row["namespace"]: row for row in rows if row.get("namespace")}
    if include_metadata:
        return {"graphs": [
            {
                "name": by_namespace[namespace].get("name"),
                "id": _mcp_auth._row_real_id(by_namespace[namespace]),
                "namespace": namespace,
            }
            for namespace in graphs if namespace in by_namespace
        ]}

    own = set(by_namespace)
    if not restricted and org_id:
        # Preserve the exact legacy fallback, including pre-rename namespaces.
        own.update((f"org_{org_id}", f"team_{org_id}"))
    return [namespace for namespace in graphs if namespace in own]


def tortoise_status() -> dict:
    """Graph health + entity counts + FalkorDB connectivity.
    Returns {connected, counts: {Point, Event, ...}, total_entities}.
    Alias → graph_overview(section='status') (epic #888 W3).
    """
    return _safe(_get_org_sdk().graph_overview, "status")


#: #13526: the truncation bound and marker, DUPLICATED here on purpose.
#:
#: ``quota.bounded_reason`` is the one implementation and it is used everywhere
#: else on this surface. This copy exists for exactly one arm — the hand-built
#: fallback below, whose whole reason for existing is that ``tortoise.quota``
#: could not be imported. A fallback that imports its own helper fails with the
#: module it is standing in for, so the bound is spelled here as well; the test
#: `test_the_health_block_fallback_arm_carries_the_same_keys` keeps the two in
#: step, and the defect this bound removes is the unmarked one — an exception's
#: text cut mid-number with nothing saying anything had been removed.
_QUOTA_FALLBACK_REASON_MAX = 2000
_QUOTA_FALLBACK_REASON_MARK = " …[truncated]"


def _fallback_reason(exc: BaseException) -> str:
    """``type: message``, bounded — and MARKED when it has to be cut."""
    text = f"{type(exc).__name__}: {exc}"
    if len(text) <= _QUOTA_FALLBACK_REASON_MAX:
        return text
    return text[:_QUOTA_FALLBACK_REASON_MAX].rstrip() + _QUOTA_FALLBACK_REASON_MARK


def _org_quota_block(sdk=None, timeout: float | None = None) -> dict:
    """The ``health.quota`` block: the ENFORCED boundary, from the gate's numbers.

    #11892 option (3). ``health`` reported ``graph_size`` and nothing about the
    quota gate, so a lane could not tell "the graph is healthy" from "the graph
    is healthy and will refuse every write" except by attempting one. Measured
    live: ``graph_size`` 31,248 against a ``max_points`` cap of 25,000, with every
    ``create_point`` refused ``-32006`` — and the CLI exiting **0** on it (#11153),
    so the refusal read as a successful write.

    Resolution follows ``_enforce_quota`` — so that a report cannot disagree with
    the gate it describes — and that includes the parts of its pipeline it would
    be easy to skip: the request's carried ContextVar limits are AUGMENTED with
    ``_carry_allowances(limits, resource)`` exactly as ``_enforce_quota`` does,
    and ``org_quota_state`` then runs the allowance gate itself (the gate's
    first check). ⛔ Skipping the carry published ``open`` for a tenant whose
    every write was refused by a control-plane fault in that read — the false
    PASS this report exists to remove, caught in fresh review of #12426. If the
    carry itself raises, the write gate refuses in that state, so the block says
    ``closed`` and names it rather than shrugging.

    The ruled dimensions are still not MEASURED here — graph MB / Postgres
    bytes / extraction tokens each have their own meter, and this block takes no
    reading of its own; it reports the ``points`` node cap. Their REFUSAL is
    honoured, because it refuses the same writes, and (below, #13526) the
    figures the gate compared are reported with it. Only the ``points`` resource
    is COUNTED: that is the one #11892 measured.

    #13526: when the refusal comes from a RULED DIMENSION, the block now carries
    that dimension's own facts as fields — ``dimension``, ``dimension_used``,
    ``dimension_limit``, ``dimension_unit``, ``dimension_estimated`` — instead
    of only a slice of prose. The gate's ``QuotaExceededError`` already held
    them (the values it COMPARED, #4614) and this report used to flatten them
    back into a 160-character string, which on the deployed graph published
    ``points_used: null`` and a threshold of ``"The hard stop is 15"`` — an
    order of magnitude under the real 153 MB — to every lane the write mandate
    tells to read this block first. ``resource``/``points_*`` keep their
    meaning: the resource ASKED ABOUT and its count, which a refusal may never
    reach. The five keys are present on every state, ``None`` when no dimension
    refused, so a consumer never has to infer the arm from the prose.

    #13526: never raises. A **genuinely closed** write path (``state: "closed"``
    — a reached points cap, a missing/unreadable limit, a gate fault, or a
    ``graph_storage`` hard stop when record-first is NOT armed) degrades the
    top-level ``status`` in ``tortoise_health`` away from a bare ``"ok"``: the
    report exists to make a closed write path loud, and a health call that
    answered ``ok`` while every mandated write was refused is the false PASS
    this issue measured. The **record-first** arm (#13829 / #16385) is the
    exception that is NOT degraded: with ``TORTOISE_RECORD_DSN`` armed,
    ``truth_carried=True`` writes commit to the Postgres record and the
    FalkorDB cache fold is declined, so the quota block reports ``state: "open"``
    with the dimension's figures and a degraded ``cache_fold`` block instead of
    claiming the write is refused. An unmeasurable (``unknown``) quota does not
    degrade ``status`` — it is reported honestly as unmeasured.

    ``timeout`` (#10749) is this phase's budget, defaulting to
    ``quota.QUOTA_STATE_TIMEOUT``. ``tortoise_health`` passes what is LEFT of its
    transport deadline, and that is load-bearing rather than decorative: this is the
    LAST bounded phase of the tail, so bounding it by the deadline at its own start
    is what makes the WHOLE tail bounded — every earlier phase's spend is already
    water under the bridge by then, and a budget measured at that moment can only be
    spent if the deadline still has it.
    """
    try:
        # ⛔ INSIDE the try (fresh review of #12426, P2): every other import here
        # is guarded, and this one sat outside — so with the module broken, the
        # ModuleNotFoundError escaped and `health` propagated an exception instead
        # of answering with the documented `unknown` block. The except branch
        # below therefore builds its dict BY HAND: the quota module may be exactly
        # what failed.
        from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id, _current_org_limits
        from tortoise.quota import (
            bounded_reason,
            count_resource_now,
            org_quota_state,
            quota_state_refused,
            run_bounded_quota_state,
        )
        # ⛔ ContextVars are PER-THREAD, so they are read HERE on the request
        # thread and the values (not the vars) are handed to the worker.
        org_id = _current_org_id.get()
        if not org_id or org_id == SELFHOST_ORG_ID:
            # stdio/operator/selfhost: no tenant registry, so the gate is a no-op.
            # Reported as `not_applicable`, NEVER as `open` (#11892).
            return org_quota_state(None, "points", sdk=sdk)
        carried = _current_org_limits.get()

        def _compute() -> dict:
            """Resolve/carry + measure — ALL of it, on the bounded worker.

            ⛔ The resolution is I/O too (registry `MATCH (:Team)`, or a PostgREST
            GET), so leaving it on the `health` thread contradicted the bounded
            tail this tool documents — the class `probe_db`/
            `_bounded_graph_size` exist to keep off it (fresh review of #12426).
            """
            limits = carried
            try:
                if limits is None:
                    from tortoise.quota import resolve_org_limits
                    limits = resolve_org_limits(org_id)
                else:
                    # ⛔ THE SAME AUGMENTATION `_enforce_quota` APPLIES: this
                    # lane's ContextVar dict carries no allowance keys, and the
                    # gate's allowance check reads the CARRIED dict. Omitting it
                    # made the report say `open` while every write was refused by
                    # a fault in that very read (fresh review of #12426).
                    limits = _carry_allowances(limits, "points")
            except Exception as exc:  # noqa: BLE001, RUF100 — the gate refuses here
                # A raise from this resolution IS a refusal in the write path
                # (`_enforce_quota` turns it into ``QuotaCheckError``), so the
                # honest state is `closed` with the fault named.
                return quota_state_refused(
                    "points",
                    f"the limits could not be resolved/carried for this request "
                    f"({type(exc).__name__}: {bounded_reason(str(exc))}), and "
                    f"the write gate refuses in that state")
            # ⛔ INLINE count: we are ALREADY on the single-slot worker, so a
            # nested submit would queue behind our own call and deadlock.
            return org_quota_state(limits, "points", sdk=sdk,
                                   count_runner=count_resource_now)

        return run_bounded_quota_state(_compute, timeout=timeout)
    except Exception as exc:  # noqa: BLE001, RUF100 — health must answer, always
        # Same shape as every other unmeasurable arm: `unknown` + None values +
        # a reason. NOT `open` and NOT zeros — see org_quota_state's docstring.
        # ⛔ The ruled-dimension keys are present here too (#13526), as the honest
        # ``None``: they are spelled LITERALLY rather than imported because this
        # arm exists precisely for the case where ``tortoise.quota`` could not be
        # imported — a fallback that imports its own helper fails with the module
        # it is standing in for.
        return {"resource": "points", "state": "unknown", "points_used": None,
                "points_limit": None, "points_remaining": None,
                "dimension": None, "dimension_used": None,
                "dimension_limit": None, "dimension_unit": None,
                "dimension_estimated": None,
                "error": f"quota state unavailable: {_fallback_reason(exc)}"}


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


def tortoise_session_context() -> dict:
    """Return 'what happened last session' — diary entries, recent Points, Events, confidence changes.
    Returns {no_prior_sessions, diary_entries, recent_points, recent_events, confidence_changes}.
    """
    return _safe(_get_org_sdk()._session_context)


def tortoise_issue_insight(title: str, body: str | None = None,
                           repo: str | None = None, limit: int = 2) -> dict:
    """Return a compact 'there's more in the graph' insight for a would-be issue.

    Call BEFORE filing an issue: surfaces cross-session decisions / EP-tagged
    claims matching the title (semantic stage) plus prior imported issues for
    the repo (repo stage, when repo= given — read from the indexer's issue
    Objects, identified by the shared import ID, AND the retained pre-#1714
    GitHub observation Points, #16155/#16172/#16178).
    Fail-closed: a graph with no Points and no Objects ->
    no_prior_knowledge; populated graph + repo with zero imported issues ->
    repo_not_indexed. Returns {has_prior, data_points, insight, more_in_graph}.
    """
    try:
        return _safe(_get_org_sdk()._issue_insight, title, body=body,
                     repo=repo, limit=limit)
    except _QueryOmitted:
        # #16154: consume the private omission only inside the already-refused
        # dispatch; the caller already has its final refusal.
        return {}


def tortoise_ingest_corpus(directory: str) -> dict:
    """Batch document ingestion — walk directory, parse YAML frontmatter
    from .md files, create/update document Sources (D10: a document is a :Source).
    Returns {ingested, updated, skipped}.

    #236: EXCLUDED from tenant HTTP — walks server filesystem with a
    user-supplied path (path-traversal vector). Stdio-only.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    return _safe(_get_org_sdk()._ingest_corpus, directory)

# ── Taxonomy ─────────────────────────────────────────────────

def tortoise_taxonomy() -> dict[str, int]:
    """Count entities by node label. Returns {Point: N, Event: N, Subject: N,
    Object: N, Source: N} (D10: a document is a Source, not a :Document node).
    Alias → graph_overview(section='taxonomy') (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "taxonomy")


def tortoise_list_topics(entity_id: str) -> dict:
    """entityProfile lite for an entity. Returns {id, pointKind, neighbors, neighborCounts}.
    Alias → graph_overview(section='topics', entity_id=...) (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "topics", entity_id=entity_id)


def tortoise_topic_summarize(topic: str,
                             max_seeds: int = 50,
                             max_hops: int = 1,
                             include_relationships: bool = True) -> dict:
    """Epistemic topic summarization — settled vs contested structure (#592).

    For a topic query (e.g. "pricing", "architecture"), returns the epistemic
    structure: what is significant/settled (high confidence, strong connections)
    and what is contested (elevated variance, NAND conflicts), plus the argument
    topology connecting them.

    Classification uses EP posterior variance from persisted posterior (posterior_alpha/beta, falling back to ep_alpha/beta priors):
    - significant/settled: confidence_mean >= 0.7 AND variance < 0.01
    - contested: variance > 0.04 (destabilized posterior)
    - disputed pairs: NAND-connected where both have variance > 0.02

    Args:
        topic: Topic string to summarize (e.g. "pricing", "security").
        max_seeds: Max seed Points to retrieve (default 50).
        max_hops: Operator-chain expansion from seeds (0 = seeds only).
        include_relationships: Fetch argument topology (default True).

    Returns:
        {topic, total_points, significant: [...], contested: [...],
         disputed_pairs: [...], argument_structure: {...}, meta: {...}}
    """
    return _safe(_get_org_sdk()._topic_summarize, topic,
                 max_seeds=max_seeds, max_hops=max_hops,
                 include_relationships=include_relationships)


# ── P1-3: Staleness Detection ─────────────────────────────────

def tortoise_stale(days: int = 30, limit: int = 50) -> dict:
    """Find Points not updated in N days. Returns {stale, count, cutoff, limit}.
    Alias → graph_overview(section='stale', days=, limit=) (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "stale", days=days, limit=limit)


def tortoise_review_connections(mode: str = "both", scope: str | None = None) -> dict:
    """Review graph connections (READ-ONLY) — the hygiene counterpart to connect.

    mode=add: surface related-but-MISSING connections as suggestions
        {from, to, suggested_relation, reason, similarity} — nudge, don't
        enforce (the agent decides, then acts via operator_action/create_edge).
    mode=prune: flag illogical/stale IMPL/NAND connections
        {from, to, relation, issue, suggested_action, detail} with
        issue in (contradictory, stale, contested) and suggested_action in
        (review, prune, re-point).
    mode=both: run both, return {add: [...], prune: [...]}.
    scope: optional topic text or Point id — narrows the candidate pool to the
        retrieval-NEAREST points. A focus filter, not an exact-match or
        relevance gate: near-but-not-exact is intended, and a scope matching
        nothing normally still returns its nearest neighbours — though a
        degraded single-leg run can score every hit 0 and return nothing. The
        result is empty when retrieval returns nothing, when every retrieved id
        is dropped (RRF score <= 0, e.g. the TF-IDF fallback, or an
        operator/terminal/outdated / [MITIGATION] row), or — for mode=add —
        when no candidate pair clears similarity_threshold. mode=prune applies
        no similarity bar.

    Never mutates the graph.
    """
    return _safe(_get_org_sdk()._review_connections, mode=mode, scope=scope)


def tortoise_find_cross_lens_candidates(
    threshold: float = 0.72,
    max_candidates: int = 200,
    routing: str = "truth",
    top_k: int = 20,
) -> dict:
    """Cross-lens candidate discovery (READ-ONLY, #438 bring-your-own-agent).

    Surface unverified candidate pairs between Points from DIFFERENT sources
    (cross-stream discovery over the vector index) with lens pair, cosine
    similarity, point context, and dedup vs existing operators. The payload
    carries a single #901 routing field ("truth"|"relevance") but stays
    NEUTRAL — no op_type hint; the customer agent decides semantics and
    writes operators via the normal API (no in-repo verifier, #438 D7).
    Gated on registered sourceKind (any tier, D3); hard cap 200
    candidates/cycle (D4). top_k is hard-clamped to 100 so an agent cannot
    inflate the per-cycle recall budget. Empty results (not errors) when
    there is nothing to see (D8). Never mutates the graph.
    """
    return _safe(_get_org_sdk()._get_cross_lens_candidates,
                 threshold=threshold, max_candidates=max_candidates,
                 routing=routing, top_k=top_k)


def tortoise_provenance(point_id: str) -> dict:
    """Provenance chain — "Who decided this?" Follows authoredBy → Subject → delegation."""
    return _safe(_check_confidence_provenance, point_id)


# ── Multi-tenancy (#7001) ────────────────────────────────────


def _check_confidence_provenance(point_id: str) -> dict:
    """The provenance chain alone, read through the `check_confidence` container.

    `TortoiseSDK.provenance` was retired into `check_confidence` (#4282 row 5), so a
    caller of the RETIRED `tortoise_provenance` tool (the #3883 shim) must reach the
    chain through the container rather than through the name that no longer resolves.
    The container's claim arm returns `{"confidence": …, "provenance": …}`; this peels
    the chain off and keeps the answer byte-identical to the live tool's.

    ⛔ `require_calibration=False` is not a relaxed gate: this door THROWS THE
    POSTERIOR AWAY and answers with the chain only, and the #344 / #7478 gate
    guards the EP posterior. ⚠️ It is NOT write-free either, and this docstring
    used to call it "a pure read" — that was wrong: `check_confidence` reaches
    `get_confidence`, whose lazy-consistency path dreams a DIRTY root
    (`self.dream(dirty_only=True, …)`, `sdk.py::get_confidence`), a write that
    PRE-DATES this shim and is unchanged by it. What this arm removes is the
    CALIBRATION GATE, not a write surface it never had: paying it here turned a
    chain-only answer ("who decided this?") into a `CalibrationError` on any
    graph with one uncalibrated
    evidence point — measured on this head, `sdk.check_confidence(id,
    include_provenance=True)` raised while the chain resolved fine (#12951
    review, found by the test sweep). The gate still governs every caller that
    serves the posterior, because the default posture is unchanged.
    """
    payload = _safe(_get_org_sdk()._check_confidence, point_id,
                    include_provenance=True, require_calibration=False)
    if isinstance(payload, _SafeError):
        return payload
    return (payload or {}).get("provenance", {}) if isinstance(payload, dict) else payload

# ⛔ `tortoise_org_create` ARCHIVED in #11609 lane P12 (batch `b12-last-three`).
# The handler body is kept verbatim in
# `archive/mcp-tools/b12-last-three/tortoise_org_create.py`; account provisioning
# is a console operation (`POST /internal/provision`) and the approved SDK tenancy
# block owns the builder path (`create_memory_graph`, row 29).


# ── Entity CRUD (ONTOLOGY v2.5) ───────────────────────────────

# ── Write/revise consolidation (epic #888 W2) ──────────────────────

def tortoise_create_entity(type: str, name: str, props: Any = None,
                           goalState: str | None = None) -> dict:
    """Create an entity — type: subject|object|event|document.

    ``goalState`` (#13110) is the goal's ACHIEVEMENT state — the closed
    vocabulary ``sdk.GOAL_STATE_VALUES``, a SEPARATE axis from the lifecycle
    ``status``. Declared here because this is the CANONICAL create door: the
    surface record has recommended merging ``tortoise_create_object`` into it
    (`config/surface-manifest.yml`, `docs/product/mcp-sdk-surface.md` §“absorbs
    4”), so declaring the field only on the alias would leave the recommended
    door without it — and would drop the declaration the day the alias is
    merged. ``props`` stays third for positional compatibility; the vocabulary
    and the ``None`` rules are the same as ``tortoise_create_object``'s.

    Event entities wire about* edges from aboutSubject/aboutObject/aboutPoint/
    aboutDocument props. Returns {node, nudges} — nudges suggest IMPL/NAND/
    mitigate connections to related Points (advisory, not enforced).

    Also returns ``advisories`` when the write lands with no source this door
    can honour — no materializable ``extractedFrom`` — ADVISORY only, it never
    blocks the write. A ``session_id`` or ``sourceKind`` does NOT count: only
    ``create_point`` derives a source from a session_id, and ``sourceKind`` is
    not stored on these nodes. MATERIALIZATION IS DOCUMENT-ONLY: for
    ``type='document'``, pass ``props={"extractedFrom": "session:<session_id>"}``
    explicitly and the ``:Source`` is materialized for you (#8171). For
    subject/object/event a declared ref is INERT — no ``:Source`` is created and
    the response carries an ``extracted_from_inert`` advisory instead.
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    if goalState is not None:
        props = {**(props or {}), "goalState": goalState}
    # ⛔ THE TAG GUARD THE RETIRED DOOR CARRIED (#13556 review N2a). #329's batch
    # cap and value rules lived ONLY in `tortoise_create_point`'s handler, so the
    # door's retirement would have left the advertised point-write path
    # accepting an unbounded tag list and non-string tags — a quota limit failing
    # OPEN, which is not a tidy-up. Gated on the POINT-SHAPED arms alone: the tag
    # list reaches `create_point` from nowhere else on this door.
    if str(type or "").strip().lower() in _POINT_SHAPED_ENTITY_TYPES:
        _tag_error = _tag_gate(props)
        if _tag_error:
            return _SafeError(_tag_error)
    result = _safe(_quota_gated(_get_org_sdk().create_entity, "points",
                                # R1 (#308) — the retired doors' abuse weight,
                                # decided by the arm the call lands on (N2b).
                                abuse_weight=_container_abuse_weight,
                                # #13829 / #16385 — per-call predicate covering
                                # all six canonical entity arms (point, diary,
                                # subject, object, event, document), each of
                                # which commits record-first and consumes
                                # `cache_fold_denial`; unknown arms stay False.
                                truth_carried=_container_truth_carried),
                   type, name, **(props or {}))
    # ⛔ THE ONBOARDING OBSERVATION MOVED WITH THE DOOR (#11609 lane P1).
    # `tortoise_create_point` carried TWO things: the node write and the
    # server-side completion signal (`_maybe_onboarding_auto_complete`). This
    # container had only the first, so retiring the door without this block
    # would have absorbed the node and DROPPED the signal — "file your first
    # memory" would stop flipping the dashboard to Connected for every harness
    # that follows the ADVERTISED call, which is now the only call a grant-based
    # client can make. It is #394's lesson exactly (`create_document`'s
    # `_link_source` half was lost in the move and had to be restored): a
    # retirement is legal when the container does EVERYTHING the door did.
    #
    # POINT-SHAPED ARMS ONLY, and `point` alone within them (#13556 review F2):
    # `tortoise_create_point` observed an onboarding step, while
    # `tortoise_diary_write` — the door `type="diary"` absorbs — never did, so
    # observing for the diary arm would be a product behaviour change smuggled
    # into a retirement (a diary entry flipping the dashboard to Connected).
    # `subject`/`object`/`document`/`diary` never observed and must not start;
    # `event` observes ONLY persisted decision events (#15763) — see below.
    #
    # #3926: gate on the typed failure result, never on key presence — a user
    # prop named "error" must not suppress the observation.
    if not isinstance(result, _SafeError):
        _entity_type = str(type or "").strip().lower()
        _node = result.get("node") if isinstance(result, dict) else None
        if _entity_type in _OBSERVING_ENTITY_TYPES:
            # Read the PERSISTED kind (the arm returns the node it wrote), never the
            # one that was asked for — the same rule `tortoise_create_point` applies
            # two hundred lines up, because the kind guard can re-route it (#9287).
            _recorded_kind = (_node.get("pointKind")
                              if isinstance(_node, dict) else None)
            _maybe_onboarding_auto_complete(
                decision_observed=(str(_recorded_kind or "").strip().lower()
                                   in DECISION_SHAPED_POINT_KINDS))
        elif _entity_type == "event":
            # #15763 (#15147): the live decision model records a decision as an
            # :Event with eventKind 'decision' (or namespaced 'core:decision')
            # rather than a Point. Observe ONLY persisted decision events so
            # ordinary events (meeting, deployment, etc.) still observe nothing.
            _recorded_event_kind = (_node.get("eventKind")
                                    if isinstance(_node, dict) else None)
            if _is_decision_event_kind(_recorded_event_kind):
                _maybe_onboarding_auto_complete(decision_observed=True)
    return result


def tortoise_update(id: str, props: Any = None) -> dict:
    """Update a Point OR entity by id. Points get point-lifecycle semantics
    (draft→live promote via status — an already-live point is an idempotent
    no-op, version increment for Point:Object, status validation, a journalled
    `restatus` for a status write, and a named refusal for an undeclared
    transition); entities get a plain property update.

    ⛔ Route is `sdk.update_knowledge`, **not** `sdk.update` (#12915 review F1).
    This door is the one `tortoise_update_knowledge`'s `props` arm delegates to,
    and `sdk.update` sends a Point to `update_point`, which (a) appends NO
    journal record for a status write — the `derived = replay(journal)` class,
    so a rebuild loses the transition — and (b) refuses every non-promote
    transition with one fixed sentence that names neither the target status nor
    the transition. `update_knowledge`'s property arm is the same RELAY the
    absorbed `tortoise_update_point` / `tortoise_update_entity` handlers below
    already call (`_update_entity_any` → `_update_entity`), so all four doors
    land on one writer and cannot disagree about behaviour.
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk().update_knowledge, "points",
                              truth_carried=True),
                 id, **(props or {}))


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


def tortoise_delete(id: str, dry_run: bool = False,
                    confirmation: str | None = None) -> dict:
    """RETIRED name, still served through the #3883 shim (#11609 lane P7).

    The kept delete entry took the approved target's spelling
    (`tortoise_delete_knowledge`); this name forwards to it so a caller of the old
    spelling keeps the SAME preview-then-confirm protocol — not a second, weaker
    delete path. Module-level because the shim resolves handlers by
    `globals()[name]` (#2210).
    """
    return tortoise_delete_knowledge(
        id, dry_run=dry_run, confirmation=confirmation)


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


def tortoise_create_subject(name: str, subjectKind: str, props: Any = None) -> dict:
    """Create a Subject node (org, role, organization, person)."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_subject, "points",
                              truth_carried=True), name, subjectKind, **(props or {}))

def tortoise_create_object(name: str, objectKind: str,
                          props: Any = None,
                          goalState: str | None = None) -> dict:
    """Create an Object node (product, customer, skill, etc.).

    ``goalState`` (#13110/#7856) is the goal's ACHIEVEMENT state — the closed
    vocabulary ``sdk.GOAL_STATE_VALUES``, a SEPARATE axis from the lifecycle
    ``status`` (ONTOLOGY §4.3). It is declared here, not just accepted through
    ``props``: the ``props`` bag is an untyped ``Any`` with no description, so
    before this an agent reading ``tools/list`` had no way to learn the field
    EXISTS and reached for ``goalState=`` as a top-level keyword — which failed
    with ``unexpected keyword argument`` even though the value was reachable the
    whole time through ``props`` (measured, #13110). Declaring it puts the field
    in the served schema without adding a tool or a public SDK method: the SDK's
    ``create_object`` already takes it through ``**props``, so this is a
    parameter on an existing door.

    ⚠️ What the schema now publishes is the field's EXISTENCE (a
    ``string|null``), not its members — the closed set reaches a caller through
    the refusal, which names every member, and through
    ``docs/ONTOLOGY.md`` §4.3. No tool on this surface publishes an enum, so
    declaring one here would make this door the exception rather than the rule.

    ``goalState`` is placed AFTER ``props`` on purpose: a third positional
    argument has always bound ``props``, and inserting the new parameter in
    front of it would silently rebind it.

    An unknown word is refused by the SDK's one guard
    (``sdk.validate_goal_state``, reached via ``_sanitize_props``) and the
    refusal names the whole closed set. ``None`` is legal and is NOT forwarded
    when the caller omits it — a re-create must not wipe a stored state (the
    #9572 clobber class).
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # #13110: an explicitly-passed goalState wins over a props copy of the same
    # key (the named parameter is the declared channel); the SDK's guard then
    # validates whichever value won, so an unknown word is refused either way.
    if goalState is not None:
        props = {**(props or {}), "goalState": goalState}
    return _safe(_quota_gated(_get_org_sdk()._create_object, "points",
                              truth_carried=True), name, objectKind, **(props or {}))

def tortoise_create_event(name: str, eventKind: str, props: Any = None) -> dict:
    """Create an Event node (meeting, decision, deployment, etc.)."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_event, "points",
                              truth_carried=True), name, eventKind, **(props or {}))


def tortoise_get_events(eventKind: str | None = None, limit: int = 20) -> list[dict]:
    """Get recent Events, optionally filtered by eventKind (e.g. 'AgentSession').
    Alias → get(id, type='events', limit=) (epic #888 W3)."""
    return _safe(_get_org_sdk()._get_events, eventKind=eventKind, limit=limit)

def tortoise_get_session(session_id: str) -> dict:
    """Get a single agent session Event by session_id.
    Alias → get(id, type='session') (epic #888 W3)."""
    return _safe(_get_org_sdk()._get_session, session_id)

def tortoise_index_sessions(directory: str, extract_metadata: bool = True, llm_model: str | None = None) -> dict:
    """Index session .md files as AgentSession Events. Returns {ingested, updated, skipped, failed, errors}.

    #236: EXCLUDED from tenant HTTP — walks server filesystem with a
    user-supplied path (path-traversal vector, same as ingest_corpus). Stdio-only.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid path to a directory containing .md session files."})
    return _safe(_get_org_sdk()._index_sessions, directory, extract_metadata=extract_metadata, llm_model=llm_model)

def tortoise_index_files(directory: str, corpus_name: str | None = None,
                        extract_metadata: bool = False) -> dict:
    """Index a corpus directory of .md files as Sources + Events (D10: a document
    is a Source; the unified index path, epic #900). Returns the honest §3.1 summary
    (file_count, indexed, updated, skipped, failed, aborted, ignored,
    errors[], by_kind). Idempotent: re-runs converge to skipped. On a shared
    graph, give each corpus a unique corpus_name (default = directory
    basename) to avoid cross-corpus url collisions.

    #329: EXCLUDED from tenant HTTP — walks server filesystem with a
    user-supplied path (path-traversal vector, same as index_sessions /
    ingest_corpus). Stdio-only. Node/edge-creating → quota-gated.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory containing .md files."})
    return _safe(_quota_gated(_get_org_sdk()._index_directory, "points"),
                 directory, corpus_name=corpus_name,
                 extract_metadata=extract_metadata)

def tortoise_search_sessions(query: str, agent: str | None = None, topics: Any = None,
                             after: str | None = None, before: str | None = None,
                             limit: int = 10, offset: int = 0) -> list[dict]:
    """Search indexed agent sessions. Returns Events with narrative_arc snippets.

    after/before bound the search to sessions whose startedAt falls in
    [after, before] (inclusive). Accept ISO-8601 strings (e.g.
    '2026-07-01T00:00:00Z' or '2026-07-31T23:59:59+00:00'); values are
    normalized to UTC. Sessions without startedAt are excluded when a bound
    is set.
    """
    topics = _parse(topics)
    if isinstance(topics, str):
        topics_list = [t.strip() for t in topics.split(",") if t.strip()]
    elif isinstance(topics, list):
        topics_list = topics
    else:
        topics_list = None
    return _safe(_get_org_sdk().search_knowledge, query, mode="sessions",
                 agent=agent, topics=topics_list, after=after, before=before,
                 limit=limit, offset=offset)

def tortoise_create_document(title: str, documentKind: str, props: Any = None) -> dict:
    """Create a document — a :Source keyed by url (research, planDoc,
    meetingNotes, etc.)."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_document, "points",
                              truth_carried=True), title, documentKind, **(props or {}))

def tortoise_create_source(url: str, sourceKind: str, tier: str | None = None,
                           sourceDate: str | None = None, props: Any = None) -> dict:
    """Create a Source node for provenance (document, web, db, etc.).

    Sources track content origin — url is the permalink key. Points link to
    Sources via extractedFrom edge (Ontology v2.5). ``tier`` (T0-T4) stores the
    credibility tier on ``credibilityTier`` (dual-write with tier-form
    sourceKind); ``sourceDate`` is the evidence-age clock for recency decay.
    """
    props = _parse(props) or {}
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # tier/sourceDate are first-class kwargs (#398) — pop from props if a legacy
    # caller passed them there (kwarg wins; avoids TypeError on splat).
    props.pop("tier", None)
    props.pop("sourceDate", None)
    return _safe(_quota_gated(_get_org_sdk()._create_source, "points",
                              truth_carried=True), url, sourceKind,
                 tier=tier, sourceDate=sourceDate, **props)


# #2204: decorator removed — the tool is registered by the registry adapter
# (TOOL_REGISTRY entry carries the same annotations; see module bottom). The
# stale @mcp.tool() decorator double-registered the name with fastmcp's local
# provider ("Component already exists" noise at import).
def tortoise_get_source_reliability(url: str) -> dict:
    """Derive a Source's reliability (0-1) — query-time, cache-consistency-checked.

    Reliability is the mean of the same modulated prior EP uses as base weight
    (tier + recency decay + reputation-weighted agent assessments). Untiered +
    unassessed → None. NOTE: refreshes the documented reliability cache on the
    Source node (write-through projection), so this tool is not read-only.
    """
    return _safe(_get_org_sdk()._get_source_reliability, url)


# #2204: decorator removed — registry adapter owns registration (see
# tortoise_create_source note).
def tortoise_assess_source(url: str, assessor: str, score: float,
                           rationale: str) -> dict:
    """Record an agent's assessment of a Source (0-1 score + rationale).

    Creates a pointKind='assessment' Statement Point (ontology §2 — evaluations
    are Points, not edges). Latest assessment per (url, assessor) wins; older
    are marked outdated. Weighted by the assessor's reputation snapshot
    (compute_reputation at write time). Feeds the source's reliability factor
    (clamped [0.1, 2.0]).
    """
    # ⛔ #13829 — TRUTH-CARRIED: `_assess_source` creates exactly ONE Point per
    # call, through `TortoiseSDK._create_point` (`sdk.py:62409`) — the door's ONE
    # write, and therefore the ONE consumer of the verdict this declaration
    # publishes. The `outdated` sweep that follows has NO consumer at all (#14891
    # review rounds 6-7): it marks the older rows with a raw projection
    # `SET p.outdated = true` (`sdk.py:62429`) plus `_emit_event`/`_mark_dirty`/
    # `_invalidate_*`, never `_update_point` — which DOES consume a published
    # verdict at its top (`sdk.py:23495`, #13835). ⛔ So "update" is not a synonym
    # for "no consumer", and "the sweep would spend the verdict" is not a reason
    # either: one write, one consumer, both inside `_create_point`, which is what
    # the declaration rests on.
    # One write, one consumer.
    return _safe(_quota_gated(_get_org_sdk()._assess_source, "points",
                              truth_carried=True),
                 url, assessor, score, rationale)


# #2204: decorator removed — registry adapter owns registration (see
# tortoise_create_source note).
def tortoise_set_source_tier(url: str, tier: str) -> dict:
    """Set (or change) a Source's credibility tier (T0-T4). Non-destructive.

    Writes credibilityTier only — never overwrites sourceKind type strings.
    Dirty-marks the inheritance gate + clears the reliability cache so EP and
    reliability reads reflect the new tier promptly.
    """
    return _safe(_get_org_sdk()._set_source_tier, url, tier)


# ── #4282 Phase 2 — the SOURCES / MINE / SESSION containers ──────
# One tool per OWNER-APPROVED target row (`tortoise/__all__.py`;
# `docs/product/beta-sdk-surface.md` rows 14-18 and 40). Each dispatches on the
# discriminator `docs/product/bridge-table.md` Part A records for it — by
# ARGUMENT (`tier=` vs `score=`, `items=` vs `conversation=`, `file_type=`) —
# never on a fresh invented one. The members they absorb are RETIRED in the
# same release (#3883): their names still answer through the warning shim with
# their ORIGINAL bodies, which is why the functions above are untouched.
#
# The containers are thin on purpose. The SDK method owns the dispatch and its
# refusals (one implementation of "which write did you mean"), so the MCP layer
# cannot drift from it; the layer here adds only what no SDK may assume: the
# transport exclusion for filesystem walks, the quota gate, and _safe's
# structured-error mapping.

def tortoise_register_source(url: str, sourceKind: str, tier: str | None = None,
                             sourceDate: str | None = None, props: Any = None) -> dict:
    """Declare a source exists — row 14.

    ⛔ **The `url` is NOT its identity since #15702 slice 2** — the source gets
    an immutable canonical `id` (`src_…`, returned in the result) and `url` is
    the lookup property. The `url` COLLISION rule below is unchanged: a second
    call naming the same identity (by any of its spellings) merges the one node.

    Absorbs `tortoise_create_source` (retired, still answering). `tier` (T0-T4)
    overrides the tier the source KIND would derive; `sourceDate` is the
    evidence-age clock. A URL collision never re-kinds the existing Source.
    """
    props = _parse(props) or {}
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # tier/sourceDate are first-class kwargs (#398) — pop from props if a legacy
    # caller passed them there (kwarg wins; avoids TypeError on splat).
    props.pop("tier", None)
    props.pop("sourceDate", None)
    return _safe(_quota_gated(_get_org_sdk().register_source, "points",
                              truth_carried=True), url, sourceKind,
                 tier=tier, sourceDate=sourceDate, **props)


def tortoise_manage_source_trust(url: str,
                                 tier: str | None = None,
                                 assessor: str | None = None,
                                 score: float | None = None,
                                 rationale: str | None = None) -> dict:
    """Set how far a source is trusted — row 18. Dispatch is BY ARGUMENT.

    `tier=` sets the credibility tier (T0-T4). `score=` + `assessor=` +
    `rationale=` records an assessment (a reputation-weighted Statement Point).
    Supplying both is refused: they are different writes, not two spellings of
    one. Reads are `tortoise_graph_overview(section="sources")` — the tier is a
    property of the source, so reading it is not a trust write.

    Absorbs `tortoise_assess_source` and `tortoise_set_source_tier` (retired,
    still answering).
    """
    return _safe(_quota_gated(_get_org_sdk().manage_source_trust, "points",
                              truth_carried=True), url,
                 tier=tier, assessor=assessor, score=score, rationale=rationale)


def tortoise_index_sources_from_directory(directory: str,
                                          file_type: str = "auto",
                                          corpus_name: str | None = None,
                                          extract_metadata: bool | None = None,
                                          llm_model: str | None = None,
                                          progress_file: str | None = None) -> dict:
    """Register a directory's files as sources — row 15. **Nothing is extracted.**

    `file_type` is the discriminator: `auto` (detect per file) | `agent_session`
    | `meeting` | `doc`. Batched and resumable (`progress_file`). Absorbs
    `tortoise_index_files` (retired, still answering) and the two tools already
    retired into it — `tortoise_index_sessions` (`file_type="agent_session"`) and
    `tortoise_ingest_corpus` (`file_type="doc"`).

    ⛔ The absorbed doors did NOT share one default for `extract_metadata`, and
    collapsing them onto one would silently change what a migrating caller gets
    (#12948 review P2-3): `tortoise_index_sessions` extracted metadata by DEFAULT
    (and took `llm_model`), while `tortoise_index_files` / `tortoise_ingest_corpus`
    did not. So the default is resolved PER ARM — `None` means "the absorbed door's
    own default": `True` for `agent_session` (the one arm a door defaulted ON),
    `False` for every other arm including `meeting`, where no retired door ever
    extracted by default. `llm_model` is forwarded on the arms that had it. Pass an
    explicit value to override either.

    #329: EXCLUDED from tenant HTTP — walks the server filesystem with a
    caller-supplied path. Stdio/CLI only; node-creating, so quota-gated.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory containing .md files."})
    # `tortoise_index_sessions`' own default (metadata extraction ON) applies to
    # the session-shaped arm it absorbed. `meeting` does NOT get it: no retired
    # door ever defaulted extraction ON for meetings, so flipping it there would
    # be this container inventing a default and calling it parity.
    metadata_arm = file_type == "agent_session"
    if extract_metadata is None:
        extract_metadata = metadata_arm
    # `tortoise_index_sessions` always FORWARDED `llm_model` (None when the caller
    # did not set it); the corpus doors passed no model at all and so took the
    # SDK's default. Mirroring that keeps each arm's behaviour, not just its flag.
    extra: dict[str, Any] = {}
    if llm_model is not None or metadata_arm:
        extra["llm_model"] = llm_model
    return _safe(_quota_gated(_get_org_sdk()._index_sources_from_directory, "points"),
                 directory, file_type=file_type, corpus_name=corpus_name,
                 extract_metadata=extract_metadata, progress_file=progress_file,
                 **extra)


def tortoise_ingest_knowledge(text: str | None = None,
                              content_base64: str | None = None,
                              url: str | None = None,
                              filename: str | None = None,
                              title: str | None = None,
                              source_url: str | None = None,
                              source_kind: str | None = None,
                              date: str | None = None,
                              domain: str | None = None,
                              conversation: Any = None,
                              session_id: str | None = None,
                              harness: str | None = None,
                              machine_id: str | None = None,
                              model: str | None = None,
                              source_id: str | None = None,
                              extract_entities: bool = True,
                              content_dedup: bool = True,
                              session_date: str | None = None,
                              participants: Any = None,
                              items: Any = None,
                              agent_name: str = "checkpoint",
                              threshold: float = 0.95) -> dict:
    """Ingest and extract knowledge from text/markdown, a spreadsheet, a document (PDF/DOCX/HTML), a URL, a session, or distilled items (#15761, row 16).

    Dispatch is BY ARGUMENT (mutually exclusive — supply exactly ONE of `text=`,
    `content_base64=`, `url=`, `conversation=`, or `items=`):

    - `text=` ingests raw plain text or Markdown (<= 100 KB sync cap) on BOTH
      hosted HTTP and stdio: scrubs secrets (#4911), registers a `:Source` with
      `contentHash` idempotency, extracts Points + IMPL/NAND operators with
      `extractedFrom` provenance, and observes onboarding completion when points
      are filed. Optional metadata: `title`, `source_url`, `source_kind`, `date`,
      `domain`. With a tabular `filename=` (`.csv`/`.tsv`) the text is parsed as
      a TABLE instead — see the tabular arm below.
    - `content_base64=` + `filename=` ingests the file's BYTES. A TABULAR name
      (`.csv`/`.tsv`/`.xlsx`) takes the Slice 3 two-layer route: the file is
      registered as a `:Source` carrying its structure (sheets, dimensions,
      headers, formula count) and only a bounded brief — explicit assumptions,
      drivers, constraints, labelled totals, and the text cells of qualitative
      tabs — reaches the extractor, so a 1,000-row model yields a handful of
      Points rather than one per row. Any OTHER name goes through `#14718`'s
      parse layer (Slice 2): PDF, DOCX and HTML are read as documents, and a
      scanned/encrypted/corrupt file is refused BY NAME (`scanned_pdf_no_text`,
      …) rather than filed as an empty `:Source`. `filename=` is REQUIRED.
      ⛔ The hosted HTTP carrier caps a request body at
      `RequestBodySizeMiddleware.MAX_BODY` (1 MB), so a base64 payload is in
      practice bounded near 730 KB decoded there — larger payloads go through
      the SDK or stdio (cap `MAX_TABULAR_BYTES` 5 MB for workbooks,
      `MAX_INGEST_BINARY_BYTES` 10 MB for documents) or through `url=`.
    - `url=` fetches a PUBLIC http(s) URL and ingests what it serves (Slice 2).
      SSRF-guarded (scheme/host policy, resolve-then-pin, every redirect
      re-validated and re-pinned) and bounded (10 MB, 15 s, 3 redirects). The
      bytes go through `#14718`'s parse layer, so a served PDF/DOCX/HTML is
      distilled as a document and a scanned/encrypted/corrupt one is refused BY
      NAME — never filed as an empty `:Source`.
    - `conversation=` files an agent session turn list (same gates/attribution as
      `tortoise_session_capture`), or a raw transcript string with `source_id=`
      (stdio/CLI only).
    - `items=` files an already-distilled batch ({wing, room, content}) with
      two-tier dedup (`agent_name`, `threshold`).

    Absorbs `tortoise_mine_knowledge_from_session`, `tortoise_checkpoint`,
    `tortoise_session_capture`, and the single-transcript arm of
    `tortoise_mine_conversations` (all retired forward via #3883, still answering).
    """
    provided = [
        name for name, val in (
            ("text", text), ("content_base64", content_base64), ("url", url),
            ("conversation", conversation), ("items", items),
        )
        if val is not None
    ]
    if len(provided) > 1:
        return _SafeError({"error": f"pass only ONE of text=, content_base64=, "
                                    f"url=, conversation=, or items= "
                                    f"(got {', '.join(provided)}) — they are different pipelines",
                           "code": ERR_INVALID})
    if source_id is not None and not isinstance(conversation, str):
        # `source_id` addresses the RAW-TRANSCRIPT arm only; on the capture or
        # text arms it would be accepted and ignored, which is the silent-drop
        # shape this container exists to avoid.
        return _SafeError({"error": "source_id= belongs to the raw-transcript arm: pass "
                                    "conversation= as a transcript STRING, or drop "
                                    "source_id= (the text arm uses source_url= and the "
                                    "capture arm keys on session_id=)",
                           "code": ERR_INVALID})
    if filename is not None and content_base64 is None and text is None and url is None:
        # A `filename=` with nothing to name is accepted-and-ignored by a
        # permissive signature — the silent-drop shape this container exists to
        # refuse.
        return _SafeError({
            "error": "filename= needs the payload it describes: pass "
                     "content_base64= (base64 .csv/.tsv/.xlsx/.pdf/.docx/.html) or "
                     "text= (inline CSV table)",
            "code": ERR_INVALID})
    if filename is not None and content_base64 is not None:
        # A tabular variant we RECOGNISE and cannot read is refused by name, on
        # both arms. For a non-tabular name `content_base64=` now takes the
        # document route (Slice 2), which decides the format by content.
        from tortoise.tabular_ingest import unsupported_tabular_reason
        unsupported = unsupported_tabular_reason(filename)
        if unsupported is not None:
            return _SafeError({"error": f"cannot ingest {filename!r}: {unsupported}",
                               "code": ERR_INVALID})
    if content_base64 is not None:
        if not filename:
            return _SafeError({
                "error": "content_base64= needs filename= — the filename is what "
                         "selects the parser (.csv, .tsv, .xlsx for spreadsheets; "
                         ".pdf, .docx, .html or any text file for documents)",
                "code": ERR_INVALID})
        if not isinstance(content_base64, str) or not content_base64.strip():
            return _SafeError({"error": "content_base64= must be a non-empty "
                                        "base64 string", "code": ERR_INVALID})
        # Bound the ENCODED form BEFORE decoding, and name the transport's own
        # cap: on the hosted carrier a body over `MAX_BODY` is rejected by the
        # ASGI middleware with a bare 413 before this function runs, so a
        # caller who only ever reads this tool would otherwise conclude the
        # cap figure is reachable there. It is not.
        #
        # The bound is the ARM's own (#15761 Slice 2): a workbook is measured
        # against MAX_TABULAR_BYTES, a document against MAX_INGEST_BINARY_BYTES.
        # One shared number would either refuse a 6 MB workbook the tabular
        # parser accepts or promise a document cap the parser refuses.
        from tortoise import mcp_auth as _auth_limits
        from tortoise.document_ingest import MAX_INGEST_BINARY_BYTES
        from tortoise.tabular_ingest import (
            MAX_TABULAR_BYTES,
        )
        from tortoise.tabular_ingest import (
            is_tabular_filename as _is_tabular_payload,
        )
        wire_cap = getattr(
            getattr(_auth_limits, "RequestBodySizeMiddleware", None),
            "MAX_BODY", 0) or 0
        is_table = _is_tabular_payload(filename)
        payload_cap = MAX_TABULAR_BYTES if is_table else MAX_INGEST_BINARY_BYTES
        what = "workbook" if is_table else "document"
        encoded_bound = payload_cap * 4 // 3 + 16
        if len(content_base64) > encoded_bound:
            return _SafeError({
                "error": (
                    f"content_base64= is {len(content_base64):,} characters, over "
                    f"the {encoded_bound:,}-character bound implied by the "
                    f"{payload_cap:,}-byte {what} cap; split the {what} "
                    + ("by tab and ingest each part" if is_table else
                       "and ingest each part, or pass its `url=`")
                ),
                "code": ERR_QUOTA,
                "transport_body_cap_bytes": wire_cap or None,
            })
        if wire_cap and _transport_mode.get() == "http" and len(content_base64) > wire_cap:
            decoded_hint = wire_cap * 3 // 4
            if is_table:
                remedy = (
                    "use the SDK "
                    "(`TortoiseSDK.ingest_knowledge(content_base64=...)`) or "
                    f"stdio, whose cap is {MAX_TABULAR_BYTES:,} bytes")
            else:
                remedy = (
                    "use the SDK "
                    "(`TortoiseSDK.ingest_knowledge(content_base64=...)`), stdio "
                    f"(cap {MAX_INGEST_BINARY_BYTES:,} bytes), or pass the "
                    "document's `url=` so its bytes never ride the request body")
            return _SafeError({
                "error": (
                    f"content_base64= is {len(content_base64):,} characters, over "
                    f"the hosted HTTP carrier's {wire_cap:,}-byte request-body cap "
                    f"(base64 inflates by 4/3, so ~{decoded_hint:,} bytes of "
                    f"{what}); {remedy}"
                ),
                "code": ERR_QUOTA,
                "transport_body_cap_bytes": wire_cap,
            })
        tabular = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            content_base64=content_base64,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(tabular, _SafeError) and int((tabular or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 1 of 3 — the receipt's warnings pass the boundary.
        return _sanitize_hosted_ingest_result(tabular)
    if url is not None:
        # The `url=` arm (#15761 Slice 2). Everything security-relevant happens
        # BELOW this boundary, in `document_ingest.fetch_document` (one SSRF
        # policy, resolve-then-pin, every redirect re-validated) — so this arm
        # validates only the SHAPE of its own arguments and keeps the tool's
        # contract (one pipeline per call, an honest typed refusal, onboarding
        # observed after extraction).
        if not isinstance(url, str) or not url.strip():
            return _SafeError({"error": "url= must be a non-empty string",
                               "code": ERR_INVALID})
        stripped_url = url.strip()
        if stripped_url.lower().startswith(("file:", "ftp:", "data:", "gopher:")):
            # A named early refusal for the schemes a caller most plausibly
            # reaches for: `fetch_document` would refuse them anyway, but its
            # refusal is about the URL policy, while the useful sentence here is
            # "we fetch http(s) only".
            from tortoise.document_ingest import REASON_URL_REFUSED
            return _SafeError({
                "error": f"url= must be an http(s) URL, not {stripped_url.split(':', 1)[0]}: "
                         "— only public http/https documents can be fetched",
                "code": ERR_INVALID,
                "reason": REASON_URL_REFUSED,
            })
        fetched = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            url=url,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(fetched, _SafeError) and int((fetched or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 2 of 3 (see arm 1).
        return _sanitize_hosted_ingest_result(fetched)
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            return _SafeError({"error": "text= must be a non-empty string",
                               "code": ERR_INVALID})
        from tortoise.quota import MAX_INGEST_TEXT_BYTES
        raw_bytes = len(text.encode("utf-8"))
        if raw_bytes > MAX_INGEST_TEXT_BYTES:
            return _SafeError({
                "error": (
                    f"text exceeds the {MAX_INGEST_TEXT_BYTES:,}-byte synchronous "
                    f"ingest cap ({raw_bytes:,} bytes); split the document by "
                    "section and ingest each part"
                ),
                "code": ERR_QUOTA,
            })
        result = _safe(
            _quota_gated(
                _get_org_sdk().ingest_knowledge,
                "points",
                abuse_weight=lambda r, a, k: int((r or {}).get("points") or 0),
                truth_carried=True,
            ),
            text=text,
            filename=filename,
            title=title,
            source_url=source_url,
            source_kind=source_kind,
            date=date,
            domain=domain,
        )
        if not isinstance(result, _SafeError) and int((result or {}).get("points") or 0) > 0:
            _maybe_onboarding_auto_complete()
        # #16026: hosted arm 3 of 3 (see arm 1).
        return _sanitize_hosted_ingest_result(result)
    if items is not None:
        items = _parse(items)
        # #329 batch cap: one call must not create unbounded nodes
        from tortoise.quota import MAX_CHECKPOINT_ITEMS
        if isinstance(items, list) and len(items) > MAX_CHECKPOINT_ITEMS:
            return _SafeError({"error": f"items exceed the batch cap "
                                        f"({MAX_CHECKPOINT_ITEMS})",
                               "code": ERR_QUOTA})
        return _safe(_quota_gated(_get_org_sdk().ingest_knowledge,
                                  "points",
                                  abuse_weight=lambda r, a, k: int((r or {}).get("filed") or 0),
                                  truth_carried=True),
            items=items, agent_name=agent_name, threshold=threshold)
    if conversation is not None:
        if isinstance(conversation, str):
            if _transport_mode.get() == "http":
                return _SafeError({"error": "the raw-transcript arm (conversation= as a "
                                            "transcript STRING with source_id=) is stdio/CLI "
                                            "only — it keeps the retired conversations-"
                                            "mining door's tenant-HTTP exclusion. Pass "
                                            "text= for document/text ingestion, conversation= "
                                            "as a turn list (the capture arm), or items= over HTTP.",
                                   "code": ERR_INVALID})
            if not source_id:
                return _SafeError({"error": "conversation= given as a transcript string "
                                            "needs source_id= — the source the transcript "
                                            "came from. (Pass conversation= as a turn list "
                                            "for the capture arm, or text= for a document.)",
                                   "code": ERR_INVALID})
            return tortoise_mine_conversations(
                transcript=conversation, source_id=source_id,
                extract_entities=extract_entities, content_dedup=content_dedup,
                session_date=session_date, participants=participants)
        return tortoise_session_capture(conversation, harness=harness,
                                        session_id=session_id,
                                        machine_id=machine_id, model=model)
    return _SafeError({"error": "nothing to ingest — pass text= for a document, note "
                                "or inline CSV table, content_base64=+filename= for a "
                                "spreadsheet or document (PDF/DOCX/HTML), url= for a "
                                "public document URL, conversation= for a session "
                                "transcript, or items= for a distilled batch",
                       "code": ERR_INVALID})


def tortoise_mine_knowledge_from_session(conversation: Any = None,
                                         session_id: str | None = None,
                                         harness: str | None = None,
                                         machine_id: str | None = None,
                                         model: str | None = None,
                                         source_id: str | None = None,
                                         extract_entities: bool = True,
                                         content_dedup: bool = True,
                                         session_date: str | None = None,
                                         participants: Any = None,
                                         items: Any = None,
                                         agent_name: str = "checkpoint",
                                         threshold: float = 0.95) -> dict:
    """Retired forward into `tortoise_ingest_knowledge` (#15761 / #3883).

    Delegates directly to `tortoise_ingest_knowledge` so existing callers keep
    working identically while `_RetiredToolTransform` surfaces the migration
    warning pointing to `tortoise_ingest_knowledge`.
    """
    return tortoise_ingest_knowledge(
        conversation=conversation,
        session_id=session_id,
        harness=harness,
        machine_id=machine_id,
        model=model,
        source_id=source_id,
        extract_entities=extract_entities,
        content_dedup=content_dedup,
        session_date=session_date,
        participants=participants,
        items=items,
        agent_name=agent_name,
        threshold=threshold,
    )


def tortoise_mine_knowledge_from_directory(directory: str,
                                           extract_entities: bool = True) -> dict:
    """Mine a FOLDER of files — row 17. Each file is mined by its own type.

    Absorbs `tortoise_mine_conversations` (retired, still answering). It is the
    BATCH FORM of `tortoise_mine_knowledge_from_session`, not an indexing mode:
    this call extracts, `tortoise_index_sources_from_directory` does not.

    #329: EXCLUDED from tenant HTTP — walks the server filesystem. Stdio/CLI only.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory of conversation files."})
    return _safe(_quota_gated(_get_org_sdk()._mine_knowledge_from_directory, "points"),
                 directory, extract_entities=extract_entities)


def tortoise_check_connection(key_id: str | None = None) -> dict:
    """What does this credential reach? — row 40. Read-only, and NOT a wizard.

    Omit `key_id` for this connection: connectivity, the resolved graph +
    namespace, and this caller's own account (one read, from the same
    `get_organisation_account` the plan gates use). Pass `key_id` to inspect a
    single credential's declared reach (graph, scopes, delegation depth,
    revocation, expiry).

    ⛔ The isolation promise is the KEY half, enforced by the answer shape: a key
    belonging to another account and a key that does not exist return the SAME
    `key_error`, so this call cannot be used as an existence oracle across
    tenants. Replaced the dropped `run_onboarding` (#3540).
    """
    return _safe(_get_org_sdk().check_connection, key_id)


def tortoise_get_entity(id: str | None = None, type: str | None = None,
                        limit: int = 20) -> Any:
    """Get any entity by ID, eventId, or url.

    This is the BROAD fetch tool (owner decision, `docs/product/canonical-mcp-tools.md`,
    approval_pr 4120): `type` selects the node kind exactly as `tortoise_get` did, so the
    retirement pointers that name `tortoise_get_entity(id, type=...)` resolve. With no
    `type`, it keeps its narrow meaning — the entity addressed by an id|eventId|url —
    and the SDK method `TortoiseSDK.get_entity` is untouched (the decision separates the
    tool's broad meaning from the SDK's narrow one).
    """
    if type is not None or id is None:
        return tortoise_get(id, type=type, limit=limit)
    return _safe(_get_org_sdk().get_entity, id)


def tortoise_get_historical_knowledge(point_id: str, at_date: str) -> dict:
    """Point-in-time read: what was true at `at_date` (#11609 lane P7, target row 5).

    Walks the CORRECTS chain from `point_id` — a current OR a superseded Point —
    to the point whose ``[validFrom, validTo]`` window covers ``at_date``. Every
    supersede/invalidate written by this SDK stamps contiguous windows
    (``old.validTo == successor.validFrom``), so the walk answers "what was true
    then" exactly. The three-state answer is the contract: ``status`` is
    ``found`` | ``ambiguous`` | ``absent`` and **the caller must branch on
    ``status``, never on ``found`` alone** — ``ambiguous`` carries ``found: true``
    with two or more ``candidates`` and NO ``valid_point``, so reading ``found``
    as "one claim was true" would silently pick nothing from two.

    The body is the SDK method and nothing else: no door existed for this and no
    shaping is added here, because the SDK's own docstring is the contract for
    the reply (including the inclusive-at-both-ends coverage rule that makes a
    shared chain boundary report ``ambiguous`` — an OPEN decision, ONTOLOGY §4.7).
    """
    return _safe(_get_org_sdk().get_historical_knowledge, point_id, at_date)

def tortoise_update_entity(id: str, props: Any = None) -> dict:
    """Update any entity's properties."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk().update_knowledge, "points",
                              truth_carried=True), id, **(props or {}))

def tortoise_delete_entity(id: str, dry_run: bool = False) -> dict | bool:
    """Delete any entity by ID.

    dry_run=True returns a preview dict naming the node(s) and every edge
    that would be removed, and changes nothing; dry_run=False (default)
    deletes and returns whether a node was found.
    """
    if dry_run:
        return _safe(_preview_delete_entity, _get_org_sdk(), id)
    return _safe(_get_org_sdk()._delete_entity__svc, id)

def _link_entities_scalar_abuse_weight(result, args, kwargs) -> int:
    """R1 point-create weight for `tortoise_link_entities`' RELATION-DECIDED arm.

    `1` when that call built a carrying OPERATOR, `0` otherwise. The asymmetry is
    the handler's own: the LIST/`operator=True` arm always writes one operator
    (`abuse_weight=1`), while the scalar arm — the only arm that reaches this
    helper — writes one only for an EPISTEMIC RELATION and a plain edge everywhere
    else (the `operator=True` term in the rule below is belt-and-braces, not a
    live path; the SCOPE note says why). So a blanket `1` would bill a linking
    burst of plain edges as Point creates — a false abuse signal on the most
    ordinary call this door serves — and a blanket `0` (the state this replaces)
    would let the operator half of the SAME call go uncounted, which is the
    metering gap the wrapper was added for.

    ⛔ The rule is READ from the SDK, not copied (#4170): it checks the returned
    operator result first, then `operator=True`, then
    `TortoiseSDK._scalar_relation_creates_operator` (which reads
    `_EPISTEMIC_RELATION_MEANINGS`, `coherence`, and pack-declared `coherence`
    verbs directly from the SDK's dispatch rules). A second, hand-maintained list
    here would silently disagree with the SDK the day a meaning or verb is added.

    ⚠️ SCOPE, MEASURED (#14237 review N2) — the `operator is True` term is UNREACHABLE
    from this door: `tortoise_link_entities` routes an explicit `operator=true` (and any
    LIST target) to the OPERATOR arm, which passes `abuse_weight=1` directly and never
    reaches this helper. The term is KEPT as belt-and-braces — it cannot add a wrong
    weight, and it keeps the helper honest if the arm split ever moves:
    `test_an_explicit_operator_true_is_weighted` exercises the helper in isolation,
    not a call the handler can make.
    """
    if isinstance(result, dict) and (
        result.get("is_operator") is True
        or (
            isinstance(result.get("relation_write"), dict)
            and result["relation_write"].get("path") == "create_operator"
        )
    ):
        return 1
    if kwargs.get("operator") is True:
        return 1
    relation = args[0] if args else kwargs.get("relation")
    try:
        classifier = getattr(TortoiseSDK, "_scalar_relation_creates_operator", None)
        if callable(classifier):
            return 1 if classifier(relation) else 0
        upper = str(relation or "").strip().upper()
        epistemic = getattr(TortoiseSDK, "_EPISTEMIC_RELATION_MEANINGS", None) or {}
    except Exception:  # metering must never block the write
        return 0
    return 1 if upper in epistemic else 0


def _link_entities_truth_carried(args: tuple, kwargs: dict) -> bool:
    """Does this scalar ``link_entities`` call reach a record-first writer (#16385)?

    Every arm of ``TortoiseSDK.link_entities`` commits to Postgres/journal
    before FalkorDB EXCEPT the provenance arm (which calls
    ``proj.link_source_to_entity`` directly with no journal record). No other
    arm honors ``entity_label`` (every other arm refuses it), and an omitted
    ``relation=""`` with ``entity_label`` can infer ``"references"`` and route
    to the provenance arm — so any truthy ``entity_label`` fails closed at the
    gate without publishing a ``CacheFoldDenial``.
    """
    return not bool(kwargs.get("entity_label"))


def tortoise_link_entities(relation: str, from_id: str, to_id: Any = None, *,
                           target_ids: Any = None,
                           operator: Any = None,
                           direction: str | None = None,
                           semantics: str | None = None,
                           confidence: float | None = None,
                           weight: float | None = None,
                           label: str | None = None,
                           batch_id: str | None = None,
                           entity_label: str | None = None,
                           source_kind: str | None = None,
                           promote_source: bool = True,
                           idempotency_key: str | None = None) -> dict:
    """Connect two nodes — **the relation decides how** (#11609 lane P7, row 19).

    ONE linking verb absorbing `tortoise_create_edge` and `tortoise_create_operator`
    (both retire FORWARD into it). `relation` alone picks the writer:

    * `wasDerivedFrom` → the derivation writer (the ontology owns the direction);
    * `IMPL`/`NAND` without `operator=True` → a bare direct edge (ONTOLOGY §5.3/v3.5 §8);
    * `supports`/`refutes`/`mutuallySupportive`/`mutuallyExclusive`, or
      `operator=True` → a carrying operator Point (an operator exists **iff**
      there is a mitigation, or the edge is Point↔Point support/contradict);
    * `references` + `entity_label` → the provenance writer, the only arm whose
      edge carries the `sourceVersion` anchor;
    * anything else → a plain typed structural edge.

    ⛔ A keyword the chosen arm cannot record is REFUSED, never dropped (the SDK's
    own rule; a dropped keyword returns success for a write that stored a subset).

    TWO SHAPES OF THE TARGET, and they select DIFFERENT writers on purpose:
    a SCALAR target follows the RELATION (the surface's own contract), while a
    LIST of targets — under either spelling, `target_ids` (the retired operator
    door's own argument) or `to_id`; the registered description advertises the
    list form on `to_id` too — selects the OPERATOR arm at any target count,
    INCLUDING one. It is the SHAPE that selects, never the count: a list of one
    is the same fan-out as a list of N. The list form is the part/whole
    fan-out: ONE operator over N targets, the shape
    `tortoise_create_operator` had and a per-target loop would NOT reproduce.
    Both operator spellings dispatch to the same `_create_operator` writer the
    door used, and `semantics` (the Layer-2 meaning that resolves the direction)
    is accepted on that arm alone. `operator=true` selects the same arm.

    ⛔ THE MEANING NEVER BECOMES THE `op_type`. A relation that is a Layer-2
    MEANING (`supports`, `refutes`, `mutuallySupportive`, `mutuallyExclusive`,
    `hasPart`, `dependsOn`, `addresses`, `causes`, `produces`) is mapped through
    `pack_registry.SEMANTICS_MECHANISMS` to the mechanism that goes in `op_type`,
    and the meaning travels in `semantics` — the SDK's own construction. Passing
    the meaning as `op_type` is refused by `create_operator` on every call (its
    allow-list is `IMPL`/`NAND`/`coherence` + the part/whole types), so this arm
    would advertise relations it could never write.

    `direction` is EP-propagation direction (`bidirectional` default,
    `unidirectional` for a directed attack). `operator` is the ONE explicit
    override, because IMPL/NAND is the only relation with two legitimate
    storages; `None` means "decide from the relation".

    idempotency_key (#13173 Step 2, owner-approved 2026-12-16) — optional
    client key scoped per (org, graph, operation). A replay with the same key
    returns the originally created operator/edge without minting a duplicate,
    including on the operator arm (`operator=True`/list targets) which has no
    content dedup of its own. Omitted/blank keeps the pre-existing behaviour
    unchanged (distinct unkeyed operators are never folded together).
    """
    try:
        _idem_key = _normalize_idempotency_key(idempotency_key)
    except (TypeError, ValueError) as exc:
        return _SafeError({"error": str(exc), "code": ERR_INVALID})
    parsed_to = _parse(target_ids if target_ids is not None else to_id)
    if parsed_to is None:
        return _SafeError({"error": (
            "link_entities requires a target: pass `to_id` (or the operator door's "
            "own `target_ids`)"), "code": ERR_INVALID})
    targets = parsed_to if isinstance(parsed_to, list) else [parsed_to]
    if not targets:
        return _SafeError({"error": "link_entities: target list is empty",
                           "code": ERR_INVALID})
    op_flag = _parse(operator)
    if isinstance(op_flag, str):
        op_flag = {"true": True, "false": False}.get(op_flag.lower(), op_flag)
    if op_flag not in (None, True, False):
        return _SafeError({"error": f"operator must be true/false/omitted, got {operator!r}",
                           "code": ERR_INVALID})
    sdk = _get_org_sdk()

    # ── The OPERATOR arm: one operator over 1..N targets ───────────────────
    # ⛔ THE SHAPE OF THE TARGET SELECTS THIS WRITER — a LIST, whichever argument carried
    # it (`target_ids=` at any count, or a list passed as `to_id`) — plus an explicit
    # `operator=true`. It is NEVER the COUNT. Measured failure this rule prevents
    # (capstone V2, #11609 lane P7): `tortoise_link_entities("NAND", a, [b])` with ONE
    # target fell through to the singular arm, where IMPL/NAND without `operator=True` is
    # the operator-LESS direct edge — so a caller migrating from the operator door got a
    # plain edge, a different write with the same arguments and no error (the #8447 shape).
    # ⛔ THE FIRST FIX CLOSED ONLY HALF OF IT: `len(targets) > 1` left the POSITIONAL list
    # spelling deciding by arity, so `link_entities("NAND", a, [b])` still took the
    # singular arm while `("NAND", a, [b, c])` took the operator arm — the same expression
    # shape writing two different things by count alone, which is exactly what the
    # retired door's positional signature (`create_operator(op_type, source_id,
    # target_ids)`) hands a mechanically-renamed caller. The shape is the discriminator
    # (cardinality is DECLARED in every comparable contract — proto3 `repeated`, AIP-158's
    # repeated field — because a count-based rule makes the write a function of the data).
    # A SCALAR `to_id` still follows the relation, which is `link_entities`'s own contract.
    operator_arm = (
        op_flag is True or target_ids is not None or isinstance(parsed_to, list))
    if operator_arm:
        if op_flag is False:
            return _SafeError({"error": (
                "link_entities: the operator arm (a LIST of targets, or `operator=true`) "
                "always writes a carrying operator — `operator=false` has no meaning "
                "there. Pass a SCALAR `to_id=` with no `operator` for a relation-decided "
                "write."),
                "code": ERR_INVALID})
        stray = [name for name, value in (
            ("confidence", confidence), ("weight", weight),
            ("batch_id", batch_id), ("entity_label", entity_label),
            ("source_kind", source_kind)) if value is not None]
        if stray:
            return _SafeError({"error": (
                f"link_entities: the operator arm writes through create_operator, "
                f"which records no {', '.join(stray)} — refusing rather than "
                "returning success for a write that dropped them"),
                "code": ERR_INVALID})
        from tortoise.quota import MAX_OPERATOR_TARGETS
        if len(targets) > MAX_OPERATOR_TARGETS:
            return _SafeError({"error": (
                f"link_entities: {len(targets)} targets exceed the operator fan-out "
                f"cap ({MAX_OPERATOR_TARGETS})"), "code": ERR_QUOTA})
        # ⛔ THE MEANING NAMES THE EDGE; `SEMANTICS_MECHANISMS` FIXES THE MECHANISM
        # (#11609 P7 review, P1). `_create_operator`'s FIRST positional argument is the
        # MECHANISM (`op_type`) and its allow-list is CLOSED
        # (`IMPL`/`NAND`/`coherence`/`composedOf`/`decomposesInto`/`contains`/`wraps`), so
        # passing the RELATION there refuses every relation this arm advertises:
        # `supports`, `refutes`, `mutuallySupportive`, `mutuallyExclusive` and `hasPart`
        # are MEANINGS (ONTOLOGY §8 Layer 2), not mechanisms, and `_create_operator`
        # answers them with `ValueError` — a write that never worked on the arm whose own
        # docstring advertises them. The SDK's `link_entities` arm already spells this
        # correctly (`_EPISTEMIC_RELATION_MEANINGS` -> `SEMANTICS_MECHANISMS[meaning]` as
        # `op_type`, the meaning as `semantics=`); the door reproduces that construction
        # here, so the two spellings of one write cannot disagree about where the meaning
        # goes. A MECHANISM name (`IMPL`, `NAND`, `coherence`) or a part/whole type is not
        # in the map and passes through unchanged, which is what keeps the retired door's
        # own positional signature working.
        from tortoise.pack_registry import SEMANTICS_MECHANISMS
        _meaning_by_fold = {k.lower(): k for k in SEMANTICS_MECHANISMS}
        door_meaning = (_meaning_by_fold.get(relation.lower())
                        if isinstance(relation, str) else None)
        if door_meaning is None:
            op_type = relation
        else:
            if semantics is not None and semantics != door_meaning:
                return _SafeError({"error": (
                    f"link_entities: relation {relation!r} IS the meaning "
                    f"{door_meaning!r}, so `semantics={semantics!r}` would state a "
                    "second, conflicting one — one keyword, one meaning. Pass the "
                    "MECHANISM (`IMPL`/`NAND`) as `relation` if you need to name the "
                    "meaning separately."),
                    "code": ERR_INVALID})
            op_type, semantics = SEMANTICS_MECHANISMS[door_meaning], door_meaning
        _gated_create_operator = _quota_gated(
            sdk._create_operator, "points",
            abuse_weight=1, truth_carried=True)

        def _write_operator():
            return _safe(
                _gated_create_operator,
                op_type, from_id, targets, label=label,
                direction=direction or "bidirectional",
                promote_source=promote_source, semantics=semantics)
        if not _idem_key:
            return _write_operator()
        return _run_idempotent_write(
            "mcp.tortoise_link_entities.operator", _idem_key, sdk,
            _write_operator)

    # ── The single-target arm: the SDK's own dispatch ──────────────────────
    # ⛔ QUOTA-GATED LIKE THE OPERATOR ARM ABOVE (#11609 P7 review, P1). The door
    # this absorbs, `tortoise_create_edge`, metered its writer
    # (`_quota_gated(_get_org_sdk()._create_edge, "points")`); routing the same
    # write through the SDK's public `link_entities` without the wrapper made the
    # ONE unmetered edge-write path on the surface, and the #329 inventory alone
    # would not have caught it — the scan sees the `.create_operator` call this arm
    # does not make.
    if semantics is not None:
        return _SafeError({"error": (
            "link_entities: `semantics` is the OPERATOR arm's meaning argument (pass a "
            "LIST of targets — `target_ids=` or a list as `to_id` — or `operator=true`). "
            "On the relation-decided arm the "
            "RELATION itself is the meaning (e.g. relation='supports'), so it has no "
            "slot here — name the meaning as the relation instead of dropping it."),
            "code": ERR_INVALID})
    # ⛔ THE WEIGHT IS DERIVED, NOT ASSUMED (#11609 P7 review, P1 — the metering half
    # the wrapper alone does not close). `_quota_gated` without `abuse_weight` checks
    # the cap and counts the write op, but records NO point_create — and this arm DOES
    # create a Point whenever the relation is epistemic (`link_entities("supports", a, b)`
    # -> `create_operator`). An explicit `operator=true` does NOT reach this arm — it
    # takes the OPERATOR arm above, which weighs 1 directly — so "an epistemic relation"
    # is the whole live rule here. Passing a flat 1 would over-count the plain-edge
    # majority; passing none under-counts the operator half. The helper reads the SDK's
    # own dispatch table, so the two spellings cannot drift.
    _gated_scalar = _quota_gated(
        sdk.link_entities, "points",
        abuse_weight=_link_entities_scalar_abuse_weight,
        truth_carried=_link_entities_truth_carried)

    def _write_scalar():
        return _safe(_gated_scalar,
                     relation, from_id, targets[0],
                     operator=op_flag, direction=direction, confidence=confidence,
                     weight=weight, label=label, batch_id=batch_id,
                     entity_label=entity_label, source_kind=source_kind,
                     promote_source=promote_source)
    if not _idem_key:
        return _write_scalar()
    return _run_idempotent_write(
        "mcp.tortoise_link_entities.edge", _idem_key, sdk, _write_scalar)


def tortoise_create_edge(source_id: str, target_id: str, predicate: str) -> dict:
    """Create a typed structural edge between two entities (reification rule).

    RETIRED name (#11609 lane P7) — still served through the #3883 shim. Unlike the
    other retired names in this batch it does NOT forward: its body calls
    `TortoiseSDK._create_edge` directly (the parenthetical below already named that
    writer). The EQUIVALENT call through the live verb is
    `tortoise_link_entities(relation=<predicate>, from_id=..., to_id=...)`, which the
    SDK routes to the plain-edge writer (`create_edge` → `_create_edge`) for every
    relation that is neither `wasDerivedFrom`, an epistemic relation needing a
    carrying operator, nor `references` + `entity_label`.

    Relation (predicate): performs, produces, uses (an ALIAS of `access(read)`,
    stored as `access`), memberOf, ownedBy, managedBy, about*, related,
    dependsOn, etc. `access` itself is refused here (see below). Operator-less by default — lazy promotion
    via operator_action(action='mitigate') when mitigation becomes needed.
    Returns {edge, created, nudges} — plus `relation_declaration` and
    `warnings[]` when the installed packs declare no relation FOR THAT PREDICATE
    between the two kinds (or declare it only for the REVERSE orientation): the
    write still lands (`#1934`, warn-not-block) and the judgement is reported,
    never used to refuse. ⛔ Read it per PREDICATE, not per pair: `contains`
    written between two kinds that OTHER predicates connect is still reported,
    and the payload's `declaredBetweenTheseKinds` names what those are.
    (Param order kept from the legacy surface:
    source_id, target_id, predicate → SDK create_edge(relation, from_id, to_id).)

    ⛔ A QUALIFIED PREDICATE IS REFUSED here as on every generic door (#14936
    review P1-C): `access` carries `read`/`write`/`read-write`, and this door has
    no qualifier parameter, so writing it would assert `uses` under another name.
    It is written from the RELATION RECORD (extraction/narrative), where the
    qualifier is validated (`pack_registry.validate_relation_qualifier`).
    """
    from tortoise.pack_registry import bare_edge_refusal
    _bare_refusal = bare_edge_refusal(predicate)
    if _bare_refusal is not None:
        return _SafeError({"error": _bare_refusal, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_edge, "points",
                              truth_carried=True),
                 predicate, source_id, target_id)


# ⛔ THE ANNOTATION IS PARAMETRIZED (`list[dict]`, not bare `list`) AND THAT IS THE
# WIRE SHAPE, not style. This door is a pass-through whose rows are dicts
# (`TortoiseSDK._get_owned_entities` returns `[{**dict(row), "direction": …}]`), and
# FastMCP derives the `x-fastmcp-wrap-result` envelope from THIS annotation.
# MEASURED: on fastmcp 3.4.6 a BARE `-> list` still got the envelope
# (`{"result": {"type": "array", "items": {}}}`), and on fastmcp 4.2.6 — the pin this
# tree carried from #15311 until the 4.2.7 bump, and still measured so on 4.2.7 — it
# derives NO output schema at all, so the door shipped
# a bare text block instead of `{"result": [...]}`: the #10085 shape, where a caller
# has to parse JSON twice and the failure arms lose the envelope the seam repairs.
# `tests/test_mcp_wrap_envelope_error_8482.py`'s class sweep is what caught it (typed
# carriers 15 against the floor 16).
# ⛔ SCOPE — this restores ONE door's ENVELOPE, and its declared item type is narrower than
# the pre-bump one (`items: {}` under 3.4.6 against `{type: object, additionalProperties:
# true}` here — every row IS a dict, so no real payload can fail it). It does not close the class.
# The nine `-> Any` container doors (`get`, `get_entity`, `overview`, `graph_overview`,
# `search_knowledge`, `list_knowledge`, `check_confidence`, `explore_connections`,
# `review_link_candidates`) all derive no output schema under fastmcp 4, but only THREE of
# them ship a bare text block for a list return — `get`, `get_entity` and
# `review_link_candidates`. SIX build `{"result": …}` by hand at the container boundary
# (`_row_section_envelope`: `overview` — which `graph_overview` delegates to —
# `search_knowledge`, `list_knowledge`, `check_confidence`, `explore_connections`), so
# they are already correct on the wire and typing them would REPLACE a working
# hand-built envelope on live contract doors. Typing any of them is an
# ADVERTISED-output-schema change without an owner approval behind it, so the scope here
# is stated as three doors, not nine: it is not a tidy-up for this lane.
def tortoise_get_governance(subject_id: str) -> list[dict]:
    """Every entity joined to a Subject by an ownedBy edge, each with its direction.

    Alias → get(id, type='governance') (epic #888 W3). Each row carries
    `direction` relative to `subject_id` (#14852): "in" is the DECLARED
    orientation (entity --ownedBy--> subject, so the subject owns it); "out"
    is the reverse, so the row owns the subject. Both are returned — an empty
    list is a claim that nothing is governed here, and a one-sided read
    answered exactly that for a graph written in the old stored order.
    """
    return _safe(_get_org_sdk()._get_owned_entities, subject_id)


# ── Orient / Direct consolidation (epic #888 W3) ─────────────────────
# PR #912 design: the list_* zoo + status/health/taxonomy/structure fold
# into ONE overview(section=) tool; the get_* zoo folds into ONE
# get(id, type=) tool with id auto-detection. The old tools below remain
# registered as thin aliases for one release (identical shapes).

_OVERVIEW_SECTIONS = (
    "taxonomy", "structure", "structure_check", "pointkinds", "tags",
    "sources", "namespaces", "graphs", "topics", "health", "status",
    "stale",
    # #4282 — the three sections the approved container `graph_overview` absorbs
    # (`docs/product/canonical-mcp-tools.md`, row 6). Each dispatches to the tool
    # body it replaces; none is re-implemented here.
    #
    # `issue_insight` is deliberately NOT here: its Phase-0.1 destination
    # (`tools/bridge_table.py` DESTINATION) is `search_knowledge`, so it travels with
    # that container rather than this one, and the door is still live. Adding a second
    # advertised door onto that read would also give one SDK method two different
    # defaults — the container's shared `limit=50` against the door's `limit=2`.
    "validate_domain", "audit", "dream_health",
    # #15195 — the choice-set landscape. A READ section only: the write door is
    # `tortoise_choices`, because a write and an orientation read answer
    # different questions (#4282's one-door-per-question rule).
    "choices", "graph_metadata",
)
# ⛔ This tuple is the approved container's set (`TortoiseSDK.GRAPH_OVERVIEW_SECTIONS`)
# PLUS `_OVERVIEW_TRANSPORT_ONLY_SECTIONS` below, and NOTHING else. It was an
# independent literal that happened to agree with the SDK tuple … except for the transport-only sections,
# which nothing declared or pinned (#12951 fresh-context review, ISSUE 4). The
# relationship is asserted by `tests/test_11609_read_containers.py`, in both directions:
# a section added to the container with no arm here reds, and a section served here
# without being either approved or declared transport-only reds.
#
# Kept as a LITERAL rather than derived (`… = TortoiseSDK.GRAPH_OVERVIEW_SECTIONS +
# _OVERVIEW_TRANSPORT_ONLY_SECTIONS`) because `tests/test_curation_11469.py` reads this
# constant out of the module SOURCE with `ast.literal_eval` — it must not import this
# module, whose import raises on an ambient `TORTOISE_API_KEY`. A pin that can FAIL is
# also the stronger statement here, the same reason `_OVERVIEW_DEFAULT_SUMMARY_KEYS` is
# pinned literally rather than derived.

#: The sections THIS TRANSPORT serves and `TortoiseSDK.GRAPH_OVERVIEW_SECTIONS` does
#: NOT — the whole difference between the approved container's set and this door's,
#: named in ONE place so a pin can hold it (`tests/test_11609_read_containers.py`)
#: instead of leaving it an accident of two literals that happened to agree
#: (#12951 fresh-context review, ISSUE 4: nothing compared the two, and the comments
#: on both sides claimed the SDK tuple drove this tuple).
#:
#:   graphs — `tortoise_list_graphs` is the door this section ABSORBS: #11609 lane P7
#:       retired it forward into `tortoise_graph_overview(section="graphs")`
#:       (`tool_registry.py`'s `RETIRED_TOOL_REGISTRY`; its bridge-table Part A
#:       destination is `graph_overview`, `docs/product/bridge-table.md` row 61).
#:       ⛔ This note used to argue the opposite — that the door was LIVE with a
#:       destination of `tenancy:list_memory_graphs`, which is not in that file at
#:       all — so it justified a section by the very fact the batch inverted. What
#:       is true is narrower and why the section lives HERE rather than on the SDK:
#:       the read is `list_graphs` plus the #9340 HTTP tenant filter, a transport
#:       concern an SDK section could not answer.
#:   health — this IS one of the container's approved sections
#:       (`docs/product/canonical-mcp-tools.md`'s `tortoise_health` pointer is
#:       `tortoise_graph_overview(section="health")`), but it has no SDK read to
#:       delegate to: `tortoise_health` is a monitoring probe bounded by a TRANSPORT
#:       deadline clamp (#10749 / `_health_setup_allowance`).
#:
#:   graph_metadata — hosted credential discovery uses the same HTTP policy
#:       as graphs and adds the control-plane display name and stable id (#17678).
_OVERVIEW_TRANSPORT_ONLY_SECTIONS = ("graphs", "health", "graph_metadata")

#: Sections that REQUIRE an argument, so the no-`section` combined summary cannot
#: call them. `topics` was the only one; #4282 added `validate_domain` (needs
#: `domain`). `audit`, `dream_health` and #15195's `choices` take no argument but are
#: ALSO kept out of the default summary on purpose: the summary a caller gets with no
#: `section` must stay byte-identical to what `tortoise_overview` returned before this
#: consolidation, and adding keys to it is a behaviour change nobody asked for.
#: Pass the section explicitly for any of them.
#:
#: ⛔ `choices` was approved as a SECTION (#15519, owner ruling 2026-12-07) — it is
#: dispatchable and named by the refusal like every other value. It is NOT part of the
#: default envelope: the approval covered the read, not a twelfth key on the summary
#: that every no-argument `tortoise_graph_overview()` call returns. Adding it there
#: would have changed what the door answers without anyone asking, which is the one
#: thing this set exists to prevent — so it is listed here and the eleven-key envelope
#: below is untouched.
#:
#: PINNED LITERALLY, not derived: `_OVERVIEW_DEFAULT_SUMMARY_KEYS` below is the
#: assertable form of "the default envelope did not move", and a test compares it to
#: the pinned tuple — a derivation from these two constants would agree with any
#: edit to them and could never fail.
_OVERVIEW_SUMMARY_SKIP = frozenset({"topics", "validate_domain", "audit", "dream_health",
                                  "choices", "graph_metadata"})

#: The exact keys (in dispatch order) the no-`section` summary returns. 11 before
#: #4282 and 11 after it — that equality is the claim this constant makes testable.
_OVERVIEW_DEFAULT_SUMMARY_KEYS = (
    "taxonomy", "structure", "structure_check", "pointkinds", "tags", "sources",
    "namespaces", "graphs", "health", "status", "stale",
)


#: #3510 — the no-arg combined summary reports DATA-PROPORTIONAL orient
#: sections as bounded counts, never as their full row array. A section is
#: data-proportional when it yields one row per graph row rather than one row
#: per graph-shape token (a fixed vocabulary) AND IS UNCAPPED — four qualify:
#: `sources` (one row per registered URL), `tags` (one row per :Tag node),
#: `pointkinds` (one row per pointKind PRESENT) and `structure_check` (one row
#: per violating Point). `stale` is also one row per graph row, but it is
#: CAPPED by the caller's `limit` (default 50 rows; still only ~3,000 rows at
#: limit=5000), so it is not folded here. Returning any of the four wholesale
#: made the orientation call more expensive than the list_* calls it was built
#: to replace — measured on an embedded graph: `sources` 35,190 of 36,498 bytes
#: (96.4%) at 300 sources, `tags` 14,000 of 15,187 bytes (92.2%) at 400 tags,
#: `structure_check` 73,490 of 93,829 bytes (78.3%) at 400 orphaned drafts,
#: `pointkinds` 19,200 bytes at 400 distinct kinds. Each wrapped section keeps
#: its full array reachable via its own section=.
_OVERVIEW_SUMMARY_TOP = 20


#: #3510 review (P2) — the folded remainder is a SIBLING field of the summary,
#: never a key inside the group map. `group_field` is free-form graph text (a
#: tag name, a `sourceKind` string), so there is no in-map sentinel string a
#: real group cannot produce: a genuine group named "other" used to be merged
#: with the remainder (3 real `sourceKind="other"` rows reported 14). Kept out
#: of the map, the collision is impossible by construction.
_OVERVIEW_SUMMARY_OTHER = "other"


def _overview_summary(rows: Any, group_field: str, out_field: str,
                      count_field: str | None = None, *,
                      unit: str = "rows") -> Any:
    """Bounded summary of a data-proportional orient section (#3510).

    Returns {total, <out_field>[, with_points][, other]} — never the rows.
    `<out_field>` groups the rows by `group_field`, keeps the
    _OVERVIEW_SUMMARY_TOP largest groups and reports the folded remainder as the
    sibling `other`. The bound is _OVERVIEW_SUMMARY_TOP, NOT the group
    vocabulary: `group_field` is graph text a caller can invent on every row, so
    the vocabulary is unbounded and the top-N cut is what bounds the map (see
    tests/test_orient_direct_consolidation.py::
    test_fold_is_bounded_when_the_group_vocabulary_is_unbounded).

    THE UNIT IS THE POINT — `unit` fixes what every number means (each
    `<out_field>` value, `total` and `other`), or the summary misinforms:

    * ``unit="magnitude"`` — the group's summed `count_field`. Used by `tags`
      and `pointkinds`, where a group is exactly ONE row, so a row count would
      report a literal 1 for every group while throwing away the count the row
      carries (`tortoise_list_tags` reports {"hot": 50}; the summary must say
      50, not 1).
    * ``unit="rows"`` — the group's row count. Used by `sources`, where a group
      aggregates many registered Sources, so the row count (how many sources of
      this kind) is a real magnitude and keeps the registry's mostly-`points:0`
      emptiness visible; and by `structure_check`, whose rows carry no separate
      magnitude, so a violation row's count IS its count of violations.

    The fold is a partition in that unit:
    ``sum(<out_field>.values()) + other == total``, always.

    `with_points` is emitted only when the unit is rows and a `count_field` was
    given: it counts rows whose magnitude is positive — the SAME row unit as
    `total` (e.g. "how many registered sources actually extracted points"). It
    is omitted for a magnitude section, where a row count stranded beside a
    magnitude `total` would be the very unit confusion this parameter exists to
    stop.

    A non-list input is an error envelope from _safe (or a mocked shape) and is
    passed through unchanged.
    """
    if not isinstance(rows, list):
        return rows
    if unit not in ("rows", "magnitude"):
        raise ValueError(f"_overview_summary: unknown unit {unit!r}")
    if unit == "magnitude" and count_field is None:
        raise ValueError("_overview_summary: unit='magnitude' needs a count_field")
    with_points = 0
    groups: dict[str, list[int]] = {}
    for row in rows:
        row = row if isinstance(row, dict) else {}
        magnitude = 0
        if count_field is not None:
            value = row.get(count_field)
            if isinstance(value, (int, float)) and value > 0:
                with_points += 1
                magnitude = int(value)
        raw = row.get(group_field)
        # "" is the group key for a row whose group value is absent or blank —
        # a real blank value and a missing one describe the same thing, so they
        # are the same group. (The previous "unknown" fallback was a synthetic
        # key a real group literally named "unknown" merged into: the same
        # collision class as the `other` remainder this function now keeps out
        # of the map.)
        key = raw if isinstance(raw, str) and raw else ""
        bucket = groups.setdefault(key, [0, 0])
        bucket[0] += 1
        bucket[1] += magnitude

    def _unit_value(bucket: list[int]) -> int:
        return bucket[1] if unit == "magnitude" else bucket[0]

    # The section's own unit ranks first: for `sources` the row count decides
    # (how many sources of this kind), for `tags`/`pointkinds` the row counts all
    # tie at 1 so the summed magnitude is the only thing that can order them
    # (most-used tags first).
    if unit == "magnitude":
        top = sorted(groups.items(),
                     key=lambda kv: (-_unit_value(kv[1]), -kv[1][0], kv[0]))
    else:
        top = sorted(groups.items(),
                     key=lambda kv: (-_unit_value(kv[1]), -kv[1][1], kv[0]))
    bounded = {k: _unit_value(b) for k, b in top[:_OVERVIEW_SUMMARY_TOP]}
    other = sum(_unit_value(b) for _, b in top[_OVERVIEW_SUMMARY_TOP:])
    total = sum(_unit_value(b) for _, b in top)
    summary: dict[str, Any] = {"total": total}
    if unit == "rows" and count_field is not None:
        summary["with_points"] = with_points
    summary[out_field] = bounded
    # SIBLING field, never a key in `<out_field>` — see _OVERVIEW_SUMMARY_OTHER.
    if other:
        summary[_OVERVIEW_SUMMARY_OTHER] = other
    return summary


def _overview_section(section: str, entity_id: str | None,
                      days: int, limit: int,
                      domain: str | None = None,
                      point_kinds: list[str] | None = None,
                      read: str | None = None,
                      source: str | None = None,
                      set: str | None = None,
                      decision: str | None = None) -> Any:
    """Dispatch one overview section to its original tool body."""
    if section == "taxonomy":
        return tortoise_taxonomy()
    if section == "structure":
        return tortoise_summarize_structure()
    if section == "structure_check":
        return tortoise_check_structure()
    if section == "pointkinds":
        return tortoise_list_pointkinds()
    if section == "tags":
        return tortoise_list_tags()
    if section == "sources":
        return tortoise_list_sources()
    if section == "namespaces":
        return tortoise_list_namespaces()
    if section == "graphs":
        return tortoise_list_graphs()
    if section == "graph_metadata":
        return _graph_discovery(include_metadata=True)
    if section == "topics":
        if not entity_id:
            return _SafeError(
                {"error": "overview(section='topics') requires entity_id"})
        return tortoise_list_topics(entity_id)
    if section == "health":
        return tortoise_health()
    if section == "status":
        return tortoise_status()
    if section == "stale":
        return tortoise_stale(days=days, limit=limit)
    # ── #4282: the three sections this batch adds (a fourth, `issue_insight`, is NOT
    # in this batch — its destination is `search_knowledge`) ──────────────────
    if section == "validate_domain":
        if not domain:
            return _SafeError(
                {"error": "graph_overview(section='validate_domain') requires "
                          "domain"})
        return tortoise_validate_domain(domain)
    if section == "audit":
        return tortoise_audit(point_kinds=point_kinds)
    if section == "dream_health":
        # Keeps the sibling door's own transport guard: `dream_health` is the one
        # member excluded from tenant HTTP (`http_policy=False`), and the guard
        # that refuses it there lives in the handler, not in the registry.
        return tortoise_dream_health()
    if section == "choices":
        # #15195. `read` DEFAULTS to `browse` — an omitted selector must not fail
        # the call, because "show me the choices" IS the orientation question
        # (AX: the intent is legible and only the selector is missing).
        return _safe(
            _get_org_sdk().graph_overview,
            section="choices", read=read or "browse", source=source,
            set_id=set, decision=decision)
    return _SafeError(
        {"error": f"overview: unknown section {section!r}. "
                  f"Valid sections: {', '.join(_OVERVIEW_SECTIONS)}"})


def tortoise_choices(operation: str = "add",
                     word: str | None = None,
                     source: str | None = None,
                     members: list[str] | None = None,
                     retire: list[str] | None = None,
                     set: str | None = None) -> Any:
    """Record and edit a SET of things that are alternatives or collaborators.

    #15195. One door, selected by `operation` (#4282's shape): a set has a SOURCE
    and a WORD, and the word alone decides how much belief the set carries.

    ⛔ `operation` DEFAULTS to `add` — the additive arm — so an omitted operation
    cannot retire anything.

    The reply is a receipt (§6.3) or a refusal (§7.6); a refusal is a VALUE,
    not an exception, because the fifteen states each carry a third part saying
    what to do next.
    """
    try:
        # ⛔ The seam's parameter is `set` (the door's own spelling), NOT `set_id`:
        # `read_choices` takes `set_id`, so the two differ on purpose and a
        # copy-paste between them is a TypeError the caller sees as `{"error": ...}`
        # instead of a receipt. Measured: it answered exactly that on the first
        # served call.
        return _get_org_sdk()._choice_set_write(
            operation=operation, word=word, source=source,
            members=members, retire=retire, set=set)
    except Exception as exc:
        # A SCHEMA usage error is not one of the fifteen states (§7.1 pins those as
        # emitting no refusal text), so it is surfaced verbatim rather than dressed
        # as a receipt a caller could mistake for guidance.
        return _SafeError({"error": str(exc)})


def _row_section_envelope(result: Any) -> Any:
    """Give a LIST-returning arm the wire shape its retired alias ships.

    ⛔ SCOPE (#11609 lane P11): this is the envelope mechanism for EVERY
    ``-> Any`` container, not only the ``overview`` row sections it was
    introduced for (#10085). It is applied at four container boundaries —
    ``search_knowledge``, ``list_knowledge``, ``check_confidence`` and
    ``explore_connections`` — so the list arms those containers absorbed from
    the retired doors keep answering ``{"result": [...]}``.

    Why this and not a ``list[dict] | dict`` annotation (the S1 shape in
    ``docs/architecture/11609-STRUCTURAL-BLOCKERS.md`` §2.1): the union's stated
    cost is that it RE-WRAPS every already-dict arm of the container (worst case
    ``list_knowledge(kind="claim")``, the default, whose ``{results,total,hasMore}``
    a client reads at ``sc["results"]``) — a customer-visible ``structuredContent``
    change on six live tools, and therefore a surface change needing Daniel's
    approval. Building the envelope at the container does the one thing the
    retirement actually requires and nothing else: a LIST is wrapped exactly as
    the door wrapped it, and a MAPPING (or a ``_SafeError`` refusal payload) is
    returned untouched, so no existing dict arm changes shape and no approval
    surface is touched. §1.1 of that document records the premise this rests on:
    "a container may also build the same ``ToolResult`` by hand".

    #10085: ``tortoise_overview`` is annotated ``-> Any``, so FastMCP derives NO
    output schema for it, and its ``Tool.convert_result``
    (``fastmcp/tools/base.py``) carries ``structured_content`` ONLY for a dict
    return when no schema is declared. A section that returns ROWS therefore
    reached a client as a bare text block — measured through the ChatGPT
    connector as ``{"text": "[\\"org_…\\"]"}``, a JSON string the model had to
    parse twice — while its own alias ``tortoise_list_graphs`` (annotated
    ``-> list[str]``, i.e. FastMCP's ``x-fastmcp-wrap-result`` envelope) shipped
    ``{"result": [...]}``. Same payload, two wire shapes — and the tool the
    SERVED DOCS tell users to call was the broken one, so "which graph did my
    write land in" came back as an opaque blob.

    The envelope is built here the way FastMCP builds it for a
    wrap-annotated tool: the rows' compact JSON in ``content``
    (``ensure_ascii=False`` and ``,``/``:`` separators, matching
    ``pydantic_core.to_json``) and ``structured_content = {"result": rows}``
    plus the same ``wrap_result`` meta claim, which is what a client that
    unwraps keys off.

    A MAPPING section is returned UNTOUCHED: with no output schema a dict
    return already ships structured content, so wrapping it would change a
    shape that works — and would nest a caller's payload one level deeper.
    """
    if not isinstance(result, (list, tuple)):
        return result
    rows = list(result)
    from mcp.types import TextContent
    return ToolResult(
        content=[TextContent(type="text",
                             text=json.dumps(rows, default=str,
                                             ensure_ascii=False,
                                             separators=(",", ":")))],
        structured_content={"result": rows},
        meta={"fastmcp": {"wrap_result": True}},
    )


def _with_scope_note(payload: Any, note: str) -> Any:
    """Add the ONE-LINE `scope` notice to the shape the arm returned (#15563).

    ⛔ WHY THIS EXISTS INSTEAD OF A DICT SPREAD. The first cut did
    `{**payload, "scopeNote": note}` behind an `isinstance(payload, dict)` gate, and
    `_row_section_envelope` turns every LIST arm into a `ToolResult` — so `hybrid`,
    the only arm whose PAGE is the routed population, never carried the note while the
    dict-shaped `issue_insight` arm (which runs its own search behind a relevance
    gate) did. A reviewer measured it end to
    end: `hybrid: type=ToolResult note=None`. The advertised feature was therefore
    absent from the surface it was written for.

    ⛔ SO THE MAPPING BRANCH IS GONE (#15583 review, P2 — measured): every call site is
    gated on the arm applying `scope`, and the ONE arm that does (`hybrid`) calls
    `_tortoise_fts_query`, which returns rows — so a successful payload is ALWAYS a
    ``ToolResult``, and a ``dict`` here is always a refusal (returned untouched).
    Keeping `{**payload, "scopeNote": note}` alive as a second branch would be a path
    no call can reach, which is exactly what a reader would take as evidence that some
    arm still answers a mapping.

    The note rides ``structured_content``, next to the ``result`` rows
    ``_row_section_envelope`` put there. ⚠️ The ``content`` text is the rows' JSON and
    stays a LIST: making it an object to carry a notice would change the wire shape of
    every search reply, which is the kind of collateral a notice does not get to cause.

    A refusal (``_SafeError``) is returned untouched — it already carries the reason.
    """
    if isinstance(payload, dict):
        return payload
    structured = getattr(payload, "structured_content", None)
    # ⛔ NO `"error"` TEST HERE (#15583 review, P2): a refusal is a `_SafeError`, which IS
    # a dict and returns above, and `_row_section_envelope` builds this dict as
    # `{"result": rows}` — so an error key can never be on this path.
    if isinstance(structured, dict):
        return payload.model_copy(
            update={"structured_content": {**structured, "scopeNote": note}})
    return payload


def tortoise_overview(section: str | None = None,
                      entity_id: str | None = None,
                      days: int = 30,
                      limit: int = 50,
                      domain: str | None = None,
                      point_kinds: list[str] | None = None,
                      read: str | None = None,
                      source: str | None = None,
                      set: str | None = None,
                      decision: str | None = None) -> Any:
    """Graph orientation in one call — consolidates the list_*/status/health/
    taxonomy/structure zoo (epic #888 W3, PR #912).

    section selects one orient surface. The full set is `_OVERVIEW_SECTIONS`:
      taxonomy | structure | structure_check | pointkinds | tags | sources |
      namespaces | graphs | topics | health | status | stale | validate_domain |
      audit | dream_health | choices
    Each section returns exactly what the legacy tool returned.

    Omit section → compact combined summary: {section: result} for every section NOT in
    `_OVERVIEW_SUMMARY_SKIP` — `topics` (requires entity_id), the three #4282 additions
    and #15195's `choices` are excluded, so the default envelope stays the eleven keys
    it has always had (`_OVERVIEW_DEFAULT_SUMMARY_KEYS`). The UNCAPPED sections
    whose size grows with the graph's ROWS rather than its shape (a fixed
    vocabulary) are reported as bounded counts, never as rows, so the summary
    stays compact as the graph grows (#3510). Each number in a section's
    summary is in that section's OWN unit:
      `sources`         → {total, with_points, by_kind} in SOURCES (a group is
                          many source rows, so `by_kind` counts sources)
      `tags`            → {total, by_name} in TAGGED-POINT counts
      `pointkinds`      → {total, by_kind} in POINT counts
      `structure_check` → {total, by_rule} in VIOLATIONS
    Each `by_*` map keeps its top 20 groups and reports the folded remainder as
    the sibling `other`, in the same unit. Pass the matching section= for the
    full array.

    topics: entityProfile lite for an entity — requires entity_id.
    stale: Points not updated in N days — honors days/limit.
    """
    if section is None:
        combined: dict[str, Any] = {}
        answered = 0
        first_refusal: Any = None
        for sec in _OVERVIEW_SECTIONS:
            if sec in _OVERVIEW_SUMMARY_SKIP:
                # requires an argument, or is deliberately not part of the
                # default summary — see `_OVERVIEW_SUMMARY_SKIP`.
                continue
            result = _overview_section(sec, entity_id, days, limit,
                                       read=read, source=source, set=set,
                                       decision=decision)
            if isinstance(result, _SafeError):
                # #11153: a section that was REFUSED is remembered, not buried.
                # Folding it into `combined[sec]` puts the failure one level down
                # where neither the verdict flip nor the #8135 telemetry arm can
                # see it — so a total outage shipped `isError: false` on the
                # orientation door (measured, review round 6).
                if first_refusal is None:
                    first_refusal = result
            else:
                answered += 1
            # #3510: every data-proportional section is folded to bounded
            # counts here — the rows themselves stay behind the explicit
            # section= calls. `tags`/`pointkinds` fold in their section's own
            # magnitude (each group is one row, so a row count would be a
            # literal 1); `sources`/`structure_check` fold in rows.
            if sec == "sources":
                result = _overview_summary(result, "sourceKind", "by_kind",
                                           "points")
            elif sec == "tags":
                result = _overview_summary(result, "name", "by_name", "count",
                                           unit="magnitude")
            elif sec == "pointkinds":
                result = _overview_summary(result, "kind", "by_kind", "count",
                                           unit="magnitude")
            elif sec == "structure_check":
                result = _overview_summary(result, "type", "by_rule")
            combined[sec] = result
        if answered == 0 and first_refusal is not None:
            # NOTHING answered: this is a refused call, not an empty graph. Return
            # the refusal at the payload's TOP level, where the seam's
            # `_returned_safe_failure` gate flips the verdict and the telemetry row
            # stops reading `ok`.
            #
            # ⛔ RE-CONSTRUCTED, not returned as-is: `_SafeError.__init__` is what
            # RECORDS the failure, and the holder keeps only the last
            # `_MAX_RECORDED_SAFE_FAILURES` (8) of them — while this aggregate
            # builds eleven. Returning the first section's object verbatim handed
            # the seam a payload that had already been evicted, so on a TOTAL
            # outage whose per-section texts DIFFER the match missed and the wire
            # still said `isError: false` (measured, review round 7). Building a
            # new `_SafeError` from it re-records it as the most recent one.
            return _SafeError(dict(first_refusal))
        return combined
    if not isinstance(section, str):
        return _SafeError({"error": f"overview: section must be a string, got "
                                    f"{type(section).__name__}"})
    result = _overview_section(section.strip().lower(), entity_id, days, limit,
                               read=read, source=source, set=set,
                               decision=decision,
                               domain=domain, point_kinds=point_kinds)
    # #10085: a ROW section (a list) needs the structured payload its own alias
    # ships; see `_row_section_envelope`. Deliberately written as `return
    # result` for the non-row case rather than wrapping both arms: this return
    # is a NAME assigned from `_overview_section`, which is the shape
    # `tests/test_mcp_refusal_telemetry_9084.py`'s served-tool walk follows to
    # prove a refusal cannot escape as a plain dict.
    if not isinstance(result, (list, tuple)):
        return result
    return _row_section_envelope(result)


def tortoise_graph_overview(section: str | None = None,
                            entity_id: str | None = None,
                            days: int = 30,
                            limit: int = 50,
                            domain: str | None = None,
                            point_kinds: list[str] | None = None,
                            read: str | None = None,
                            source: str | None = None,
                            set: str | None = None,
                            decision: str | None = None) -> Any:
    """What is in this memory graph and how it is shaped (#4282 row 6).

    The approved container name for the orientation family. `section` selects the
    view; every value dispatches to the tool body it replaces, so the absorbed
    doors and this one cannot disagree:

      taxonomy | structure | structure_check | pointkinds | tags | sources |
      namespaces | topics | health | status | stale        (`overview`)
      validate_domain   requires `domain`   — was `tortoise_validate_domain`
      audit             takes  `point_kinds` — was `tortoise_audit`
      dream_health                           — was `tortoise_dream_health`
      graphs             lists reachable graph namespaces
      graph_metadata     lists hosted graphs with display names, IDs, and namespaces
                         (ID is null when the graph has no stable ID)

    `structure_check` is the one section whose own door this batch ALSO retired
    (`tortoise_check_structure`, #11609 lane P11): that read is the member with a
    WRAP envelope (`-> list[dict]`), and this container returns `Any`, so the
    door's retirement is only safe because `_row_section_envelope` builds the SAME
    `{"result": [...]}` envelope here BY HAND — which is what carries the #8482
    failure repair now that no annotation does. The section and the door return
    the same rows, and that equality is measured on the wire by
    `tests/test_11609_read_containers.py::TestTheContainersCarryTheEnvelope`.

    Omit `section` → the compact combined summary `tortoise_overview` returned.
    That default is deliberately UNCHANGED by this consolidation: the four
    argument-taking or newly-absorbed sections stay out of it
    (`_OVERVIEW_SUMMARY_SKIP`), so a caller who passes no section sees exactly the
    envelope it saw before.
    """
    return tortoise_overview(section=section, entity_id=entity_id, days=days,
                             limit=limit, domain=domain,
                             point_kinds=point_kinds, read=read, source=source,
                             set=set, decision=decision)


# ── #11609 Phase 2 — the READ/QUERY containers (#4282) ────────────────────────
#
# Each handler is a DOOR onto its SDK container and nothing else: the discriminator
# dispatch, the closed value sets and every refusal message live in
# `tortoise/sdk.py` (`search_knowledge`, `list_knowledge`, `check_confidence`,
# `explore_connections`, `review_link_candidates`). Re-deciding any of it here would
# be a second dispatch table that can disagree with the SDK's — which is the drift
# Part C1 of `docs/product/bridge-table.md` exists to catch. The `mode=`/`kind=`
# enum is a closed set on both sides: an unknown value REFUSES with the valid set
# named (AIP-193), never silently falls through to a default.
#
# ⛔ ONE member of the six is NOT shaped that way, and saying so is the point of this
# paragraph: `tortoise_graph_overview` dispatches through `_overview_section`, whose
# arms include the epic-#888 `tortoise_overview` aliases. Its value set is
# `TortoiseSDK.GRAPH_OVERVIEW_SECTIONS` plus `_OVERVIEW_TRANSPORT_ONLY_SECTIONS`, and `tests/test_11609_read_containers.py` pins that relationship in both
# directions. The claim "there cannot be a second copy" was FALSE for this container
# (#12951 fresh-context review, ISSUE 4); the pin is what makes it true now.


def tortoise_search_knowledge(query: str | None = None, mode: str = "hybrid",
                              kind: str | None = None,
                              tag: str | None = None,
                              entity_type: str = "point",
                              limit: int | None = None,
                              offset: int = 0,
                              include_retracted: bool = False,
                              scope: str | None = None,
                              min_confidence: float = 0.0,
                              order_by: str = "relevance",
                              threshold: float = 0.0,
                              relationship_filter: str | None = None,
                              traversal_path: str | None = None,
                              agent: str | None = None,
                              topics: list[str] | None = None,
                              after: str | None = None,
                              before: str | None = None,
                              title: str | None = None,
                              body: str | None = None,
                              repo: str | None = None) -> Any:
    """Find things by text — full-text and hybrid (#4282 row 3).

    One search door; `mode` selects the question (hybrid | full_text | tag |
    sessions | entry_points | issue_insight). `scope` names the POPULATION
    (current | history | all). Every arm answers with the rows its own read
    returned, and an unknown mode or scope refuses naming the valid set.
    """
    # ── `scope=` — the caller-named population (owner decision 2026-12-07) ──
    #
    # ⛔ `scope: str | None = None` in the SIGNATURE, with `default: "current"`
    # advertised by `_with_search_scope_help` (tool_registry). `None` is what makes
    # "the caller never named a word" OBSERVABLE, which is the precondition for the
    # one-line notice below — with a `"current"` literal in the signature, an
    # explicit `scope='current'` would be indistinguishable from an omission and the
    # notice would fire on a caller who had already said exactly what they meant.
    # The SERVED schema is still the approved `scope="current"` (see the helper),
    # so a caller reading the tool sees the default the decision specified.
    scope_omitted = scope is None or (isinstance(scope, str) and not scope.strip())
    # ⛔ VALIDATED HERE *AND* IN THE SDK, deliberately: this door refuses before the
    # read so the sentence a caller sees is the `scope` one rather than an arm-guard
    # sentence about a different argument, and the SDK keeps its own guard for
    # non-MCP callers. Both render the SAME functions, so they cannot disagree.
    if not scope_omitted and (not isinstance(scope, str) or scope.strip().lower() not in SCOPES):
        return _SafeError({"error": unknown_scope_refusal(scope)})
    _scope_word = SCOPE_CURRENT if scope_omitted else scope.strip().lower()
    # ⛔ `history` IS AN ENUMERATION AND CANNOT CARRY A `query` (#15563 review, P1).
    # Refused at the DOOR, through the shared sentence, so the caller is told about
    # the word they passed — reaching the SDK instead produces a sentence about
    # `ended_scope`, a parameter this door does not expose.
    # ⛔ `query is not None`, NOT truthiness: `""` was SENT, and it is counted as
    # sent by the very list the arm refuses by (`_retrieval_knobs` reads
    # `query is not None`), so a truthy gate let `query=""` slip past this sentence
    # and reach `ended_scope`'s — the "parameter this door does not expose" sentence
    # this guard exists to prevent (#15563 review, P2).
    # ⛔ AND ONLY WHERE `scope` IS APPLIED (#15563 review, P2 — measured): on the arms
    # that refuse `scope`, this sentence's own remedy is refused as well, so firing it
    # there costs a second round trip where the arm's sentence names the mode. Read
    # from the SDK's table, never a literal, so the two cannot drift.
    #
    # ⛔ AND ONLY FOR A FAMILY THE ENDED READ SERVES (#15583 review, P2 — measured).
    # `history` maps to `enumerate_ended`, which REFUSES a family with no lifecycle
    # (`event`/`operator`/`source` — `tortoise/ended.py`), and the router gates on the
    # same table. Firing this sentence for `entity_type='event'` therefore prescribes
    # "keep `scope='history'`, omit `query`" — a call that arm REFUSES — which is the
    # two-hop repair this sentence exists to remove. The table is READ, not re-typed.
    #
    # ⛔ THE LOOKUP IS TYPED BEFORE IT NORMALISES (#15563 review, P2 — measured).
    # `(mode or "hybrid").strip().lower()` is the SDK's own expression and there it runs
    # INSIDE `_safe`, which converts a truthy non-str `mode` into an error payload; the
    # same expression here ran OUTSIDE `_safe`, so `mode=5` raised `AttributeError` out of
    # the tool body — a new un-funnelled crash path for a value the served schema cannot
    # describe (it types `mode` as a string, so only an in-process caller reaches it).
    # ⛔ IT MIRRORS `(mode or "hybrid")`, FALSY SPELLINGS INCLUDED (#15583 review, P2 —
    # measured): a plain `isinstance(mode, str)` guard dropped `mode=0`/`False`/`[]` from
    # the arm lookup, where the SDK reads every falsy value as `hybrid` and routes — so a
    # history-shaped question with `mode=0` lost its notice, condition 1's silence for a
    # spelling the SDK accepts. A TRUTHY non-str names no arm, so no `scope` guard fires
    # and the caller gets the funnelled `_safe` payload — as `main` did.
    _mode_or_default = mode or "hybrid"
    _arm_mode = (_mode_or_default.strip().lower()
                 if isinstance(_mode_or_default, str) else None)
    if _arm_mode is None:
        _scope_applies = False
    else:
        _scope_applies = "scope" in TortoiseSDK.SEARCH_ARM_ARGUMENTS.get(
            _arm_mode, frozenset())
    # The families `enumerate_ended`, the state router and `scope='history'` all serve —
    # one table (`tortoise/ended.FAMILIES`), read here so a sentence cannot prescribe a
    # value the read refuses on this `entity_type` (#15583 review, P2 — measured).
    from tortoise.ended import FAMILIES as _ENDED_FAMILIES
    # ⛔ TYPED BEFORE IT HASHES (#15583 review, P2 — measured): `entity_type in <dict>`
    # raises `TypeError: unhashable type: 'list'` for a list/dict, OUTSIDE `_safe` — the
    # same escape round 2 closed for `mode`. A non-str `entity_type` is served by no arm,
    # so no `scope` guard fires and the SDK's own `entity_type` sentence answers from
    # inside `_safe`, which is where `main` put it.
    _history_served = isinstance(entity_type, str) and entity_type in _ENDED_FAMILIES
    if (_scope_applies and _history_served and _scope_word == SCOPE_HISTORY
            and query is not None):
        return _SafeError({"error": history_with_query_refusal(
            include_retracted=bool(include_retracted))})
    # ⛔ ARM-GATED LIKE ITS SIBLING ABOVE (#15563 review, P2 — measured). Without
    # `_scope_applies`, `mode='sessions'` + `include_retracted=True` + a CONFLICTING
    # scope (`history`) was answered with "Pass `scope='all'` for both" — a call that arm
    # REFUSES — while the arm's own "cannot be applied on mode" sentence (the one-hop
    # repair) never got to speak.
    #
    # ⛔ AND `current` IS NOT A CONFLICT (#15563 review, P1 — measured). `current` is the
    # schema's advertised `default`, so a client that MATERIALISES that default sent
    # `scope='current'` beside `include_retracted=True` — a call `main` SERVED (resolved to
    # `all`) and that the first cut refused, against the owner decision's condition 2 ("the
    # deprecated spelling keeps an existing call's read"). The advertised default is read
    # as "the caller named no DIFFERENT population", and the deprecation resolves it to
    # `all` as before. `history` still conflicts: no client can restate it by materialising
    # a default, and it means a population `include_retracted` cannot widen.
    # ⛔ `history` IS THE ONLY REACHABLE CONFLICT (#15583 review, P2): an OMITTED word
    # IS `SCOPE_CURRENT` and `all` agrees with the alias, so `not in (all, current)`
    # was two conjuncts saying what this one value says.
    if (_scope_applies and include_retracted and _scope_word == SCOPE_HISTORY):
        return _SafeError({"error": include_retracted_conflict_refusal(
            scope, history_served=_history_served)})
    # ⛔ `scope` FORWARDED AS `None` WHEN OMITTED, never as `"current"`: the SDK
    # distinguishes the two (an explicit `current` suppresses the ENDED route, an
    # omission keeps today's behaviour), and collapsing them here would make the
    # served help false for one of the two spellings (#15563 review, P2).
    _scope_fwd = None if scope_omitted else _scope_word
    # ⛔ #12582 CARRIED TO THIS DOOR FROM THE ARCHIVED `tortoise_query` (#11609 lane
    # P12). A `kind` that is SET but not a string (`True`, `1`, `5`, `["statement"]`)
    # can never MATCH: the accessor builds an equality against a string property, so
    # the read answers an empty page and presents "this kind has no rows" as a true
    # answer when the population was simply unfilterable — the #6146 wrong-empty
    # class, and the exact defect #12582 removed one door over. The door carrying
    # that guard is archived, so the guard moves to the read it was protecting rather
    # than dying with the spelling. A FALSY non-str (`False`, `0`, `0.0`) is the
    # shipped spelling of "absent" and stays served.
    if kind and not isinstance(kind, str):
        return _SafeError({"error": (
            f"kind must be a string naming a point kind — got "
            f"{type(kind).__name__} ({kind!r}). Omit kind= for no kind filter "
            f"(a falsy value such as False/0 already means that), or pass the kind "
            f"name; a non-string is refused rather than served as an empty page, "
            f"because it cannot match any kind (#12582).")})
    # ⛔ NO `**filters` HERE, AND THAT IS A MEASURED CONSTRAINT, not an oversight (#11609
    # lane P12). `TortoiseSDK.search_knowledge` declares `**filters` (its `full_text` arm
    # forwards them to `list_knowledge`), and this handler is therefore NARROWER than the
    # method it calls — but the MCP wrapper REFUSES a tool function with `**kwargs`
    # ("Functions with **kwargs are not supported as tools", measured by adding it), so the
    # gap cannot be closed from this side without a schema change on the served surface.
    # The consequence for the archive: `tortoise_paginated_query`'s `filters=` has no MCP
    # equivalent, so that alias keeps answering through the SDK method DIRECTLY (a
    # deprecated shim may), and its migration text says there is no MCP spelling for
    # `filters=` rather than pointing at one that would TypeError.
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # the list arms (`hybrid`, `sessions`, `entry_points`) ship `{"result": [...]}`
    # exactly as the doors they absorbed did; the dict arms (`tag`'s page,
    # `issue_insight`) and any `_SafeError` refusal pass through untouched.
    try:
        _search_result = _safe(
            _get_org_sdk().search_knowledge, query, mode, kind=kind, tag=tag,
            entity_type=entity_type, limit=limit, offset=offset,
            include_retracted=include_retracted, scope=_scope_fwd,
            min_confidence=min_confidence,
            order_by=order_by, threshold=threshold,
            relationship_filter=relationship_filter,
            traversal_path=traversal_path, agent=agent, topics=topics,
            after=after, before=before, title=title, body=body, repo=repo)
    except _QueryOmitted:
        # #16154: consume the private omission only inside the already-refused
        # dispatch; end this abandoned tool branch before any notice/envelope.
        return {}
    payload = _row_section_envelope(_search_result)
    # ── THE UNCERTAINTY LINE (owner decision 2026-12-07, condition 1) ──
    #
    # "Omitting it must never be wrong silently." When the caller never named a
    # `scope` and the question LOOKS like a history question, say so in one line and
    # name the word — the caller learns the explicit spelling from the reply that
    # used the implicit one.
    #
    # ⛔ IT CLAIMS ONLY WHAT IS CERTAIN. The SDK's router fires only for a PLAIN
    # question (a retrieval knob at a non-default value suppresses it), and this note
    # does not know that gate's outcome — so it says the question LOOKS like a
    # history question and names the word. It must NOT claim "it was answered from
    # the ended population": with `threshold=0.3` that sentence would be false, and a
    # wrong cause is worse than no note.
    #
    # ⛔ IT MUST REACH THE SHAPE THE ARM ACTUALLY RETURNS (#15563 review, P1). The
    # first cut gated on `isinstance(payload, dict)`, and `_row_section_envelope`
    # turns every LIST arm into a `ToolResult` — so `hybrid` (the only arm whose PAGE
    # is the routed population; `entry_points`/`issue_insight` also reach the router,
    # then drop or gate its rows) never carried the note, while the dict-shaped
    # `issue_insight` arm, which the gate let through, did. Measured by a reviewer end
    # to end: `hybrid: type=ToolResult note=None`. The note now goes into
    # `structured_content` for a `ToolResult`; a mapping on this path is a REFUSAL and
    # is returned untouched (`_with_scope_note`), so there is no second shape.
    #
    # ⛔ ADDITIVE AND ONLY ON A WORD THAT DOES NOT ROUTE: a caller who named `history` or
    # `all` has nothing to be told — they already chose a population. `_SafeError` payloads
    # carry the refusal instead, and a non-`scope` arm has no population to report.
    #
    # ⛔ AND AN EXPLICIT `current` GETS ITS OWN LINE (#15563 review, P1 — measured).
    # `current` is the schema's advertised `default`, and NAMING it suppresses the ENDED
    # route (the LIVE commitments population still routes)
    # — so the client that materialises the advertised default holds a DIFFERENT read from
    # the one an omission gets, and the first cut said nothing at all about it
    # (`explicit current -> scopeNote: None`). That is condition 1's silence one spelling
    # over. `SCOPE_OMITTED_LINE` cannot be reused: it begins "`scope` was not given", which
    # is FALSE here, and a wrong cause is worse than no note.
    #
    # ⛔ AND ONLY ON AN ARM THAT APPLIES `scope` (#15563 review, P1 — measured).
    # `scope` is in ONE arm's argument set (`TortoiseSDK.SEARCH_ARM_ARGUMENTS`), so the
    # note's own prescription (`scope='all'`) is REFUSED on the other five — the reply
    # that told a caller to act would hand them an error. (Not "nothing routes there":
    # `entry_points` and `issue_insight` do reach the router; they just do not apply a
    # population, which is why their replies cannot be prescribed one.)
    # The table is READ, not re-typed: a second literal would be a second home, and
    # the note would outlive the set it describes.
    # ⛔ AND NOT BESIDE `include_retracted` (#15583 review, P1 — measured). The
    # deprecated flag resolves the read to `all` (`sdk.py` floors `scope_word` to
    # `SCOPE_ALL`), so on that path BOTH notes would be false: the omitted one tells a
    # caller holding both populations to pass `scope='all'`, and the explicit one says
    # the live graph was named while the read carried the ended rows too. A wrong cause
    # is worse than no note — and here the caller's read was never live-only, so there
    # is no silence to close either.
    # ⛔ AND ONLY FOR A FAMILY `scope='history'` SERVES (#15583 review, P2 — measured):
    # both notes name that value as one of the two ways out, and `enumerate_ended`
    # refuses a family with no lifecycle, so for `entity_type='event'` the note would
    # prescribe a call the read rejects. There is no silence to close on that path
    # either — the population does not exist for the family, so the relevance read is
    # the only answer. (The router's `missed_route` report exists but this door has no
    # sink for it, so there is no remedy a note could offer that the read accepts.)
    # ⛔ NORMALISED THE WAY THE SDK NORMALISES IT (#15563 review, P2 — measured):
    # `search_knowledge` does `(mode or "hybrid").strip().lower()`, and the served
    # `mode` is an unconstrained string, so `mode='Hybrid'` / `' hybrid '` route and
    # serve the ended rows — and an un-normalised lookup here dropped the note, which
    # is condition 1's silence for a spelling the SDK accepts.
    if (_scope_applies and _history_served and query and not include_retracted
            and _scope_word == SCOPE_CURRENT):
        from tortoise.state_intent import ENDED, detect_state_question
        if detect_state_question(query).population == ENDED:
            payload = _with_scope_note(
                payload,
                SCOPE_OMITTED_LINE if scope_omitted else SCOPE_CURRENT_LINE)
    return payload


def tortoise_list_knowledge(kind: str = "claim",
                            point_kind: str | None = None,
                            id: str | None = None,
                            url: str | None = None,
                            entity_id: str | None = None,
                            agent: str | None = None,
                            wing: str | None = None,
                            limit: int = 20,
                            offset: int = 0,
                            include_retracted: bool = False) -> Any:
    """One list method; `kind` selects the collection (#4282 row 4).

    kind: claim | source | source_reliability | batch | namespace | topic | diary.
    Browse and filter without a text search; an unknown kind refuses naming the
    valid set.
    """
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # `source` / `batch` (id-less) / `namespace` / `diary` are lists and ship
    # `{"result": [...]}` as their absorbed doors did; `claim`'s page,
    # `source_reliability`, `topic` and `batch` with an `id` are mappings and are
    # returned untouched — the default arm's `{results,total,hasMore}` keeps its
    # shape, which is the change the union annotation would have made.
    return _row_section_envelope(_safe(
        _get_org_sdk()._list_knowledge, kind, point_kind=point_kind, id=id,
        url=url, entity_id=entity_id, agent=agent, wing=wing, limit=limit,
        offset=offset, include_retracted=include_retracted))


def tortoise_check_confidence(claim_id: str | None = None,
                              topic: str | None = None,
                              session: bool = False,
                              calibrate: bool = False,
                              include_provenance: bool = False,
                              limit: int | None = None,
                              require_calibration: bool | None = None,
                              recompute: bool = False,
                              factors: Any = None,
                              evidence: Any = None,
                              anchors: Any = None,
                              max_hops: int | None = None,
                              rel_filter: str | None = None,
                              direction: str | None = None,
                              recall: bool = False,
                              mode: str | None = None,
                              query: str | None = None,
                              kind: str | None = None,
                              include_superseded: bool | None = None,
                              min_confidence: float | None = None,
                              relevance_exp: float | None = None,
                              confidence_exp: float | None = None,
                              centrality_weight: float | None = None,
                              seed: str | None = None,
                              depth: int | None = None,
                              completeness: str | None = None,
                              min_load: int | None = None,
                              max_support: int | None = None,
                              max_nodes: int | None = None) -> Any:
    """How confident the graph is — the view, plus the two arms it absorbed.

    Dispatch by argument: claim_id | topic | session | calibrate (the default
    when nothing is named) | recompute | recall. It is not write-free: the
    `claim_id` arm reaches `get_confidence`, whose lazy-consistency path dreams
    a DIRTY root (`self.dream(dirty_only=True, …)`) — a write that PRE-DATES
    this container and is unchanged by it, which is why the row is tiered
    `maintenance` rather than `read`. `recompute=True` writes by definition.

    `recompute=True` RE-DERIVES the posterior by EP belief propagation and is
    what `tortoise_compute_confidence` retires into; it DISPATCHES to that
    handler rather than re-implementing it, so the retired name (still served
    through the #3883 warning shim, on that exact function) and this arm cannot
    disagree.

    `recall=True` answers "what is true and high-confidence right now" and is
    what `tortoise_recall` retires into. It dispatches to that handler too, and
    therefore carries ALL FOUR of its intents (`state`, `gaps`, `subgraph`,
    `custom`) — the signature above names every argument both of the retired
    doors took, so a migrating caller keeps its whole call.

    ⛔ ONE arm per call: naming `recompute`/`recall` together, or either beside
    `claim_id`/`topic`/`session`/`calibrate`, is REFUSED below rather than
    answered partly. The legacy precedence among the four OLD selectors is
    untouched.

    ⛔ AND THE ARM'S OWN ARGUMENTS ARE REFUSED WITHOUT THE ARM. Every parameter
    the two arms added is `None`-defaulted — "not supplied" and "supplied" are
    different states, which is what makes the check possible at all. A call
    naming `query=` / `factors=` / `min_confidence=` … but NOT `recall=True` /
    `recompute=True` would otherwise answer the graph-wide calibration audit and
    drop the caller's argument with no error — the answers-one-drops-the-other
    shape this door refuses everywhere else. The refusal names the arm.

    `limit` is resolved per arm, never by one shared default: the `topic` arm
    keeps 50, the recall arm keeps the recalled door's own per-mode defaults.

    `require_calibration` is resolved per arm TOO, and the two differ ON PURPOSE:
    the `recompute=True` arm resolves `None` to `True` — the retired
    `tortoise_compute_confidence`'s own fail-closed default (#344), which a
    migrating caller keeps — while the legacy arms forward `None` through to the
    SDK's `_ep_require_calibration_default()` (the #1157 knob). Same parameter,
    two postures, because the doors it came from had two.
    """
    # ⛔ THE ARM-ONLY ARGUMENT SETS. `None` means NOT SUPPLIED — every one of these
    # is `None`-defaulted ON PURPOSE (see the docstring): a non-None default would
    # make "supplied" unknowable and the silent drop below un-refusable. The
    # shared parameters (`limit`, `require_calibration`) are deliberately NOT here:
    # they belong to a legacy arm too, so supplying them names no arm.
    _recompute_only = {
        "factors": factors, "evidence": evidence, "anchors": anchors,
        "max_hops": max_hops, "rel_filter": rel_filter, "direction": direction,
    }
    _recall_only = {
        "mode": mode, "query": query, "kind": kind,
        "include_superseded": include_superseded,
        "min_confidence": min_confidence,
        "relevance_exp": relevance_exp, "confidence_exp": confidence_exp,
        "centrality_weight": centrality_weight, "seed": seed, "depth": depth,
        "completeness": completeness, "min_load": min_load,
        "max_support": max_support, "max_nodes": max_nodes,
    }
    armed = [name for name, on in (("recompute", recompute),
                                   ("recall", recall)) if on]
    if len(armed) > 1:
        return _SafeError({
            "error": ("check_confidence: ONE arm per call — this call names "
                      f"{', '.join(sorted(armed))}. They answer different "
                      "questions (a re-derived posterior, an epistemic recall), "
                      "so a combined call would return one of them and drop the "
                      "other with no error. Send them as separate calls."),
            "code": ERR_INVALID})
    legacy = [name for name, on in (("claim_id", bool(claim_id)),
                                    ("topic", bool(topic)),
                                    ("session", session),
                                    ("calibrate", calibrate)) if on]
    if armed and legacy:
        return _SafeError({
            "error": (f"check_confidence: {armed[0]}=True cannot be combined "
                      f"with {', '.join(legacy)}. {armed[0]}=True selects its "
                      "own arm — a call naming both would answer one of them "
                      "and drop the other with no error. Send them as separate "
                      "calls."),
            "code": ERR_INVALID})
    if not armed:
        # Neither arm named: an arm-only argument is an ERROR, not a no-op. Both
        # sets are reported together (never just the first) so a caller that
        # named arguments from both arms gets the whole list in one round trip.
        _off_arm_recompute = sorted(
            n for n, v in _recompute_only.items() if v is not None)
        _off_arm_recall = sorted(
            n for n, v in _recall_only.items() if v is not None)
        if _off_arm_recompute or _off_arm_recall:
            parts = []
            add = []
            if _off_arm_recompute:
                parts.append(f"recompute arm: {', '.join(_off_arm_recompute)}")
                add.append("recompute=True")
            if _off_arm_recall:
                parts.append(f"recall arm: {', '.join(_off_arm_recall)}")
                add.append("recall=True")
            return _SafeError({
                "error": ("check_confidence: this call names arm-specific "
                          f"argument(s) belonging to the {'; '.join(parts)} — "
                          "but names NO arm. Without the arm it answers the "
                          "graph-wide calibration audit and these arguments are "
                          "DROPPED with no error. Add "
                          f"{' and/or '.join(add)}, or drop the arguments."),
                "code": ERR_INVALID})
    else:
        # ⛔ AND THE OTHER ARM'S ARGUMENTS ARE REFUSED TOO. The check above compares
        # the two sets against "nothing armed"; this one compares them against the arm
        # that IS armed, so `recall=True, factors=[…]` cannot be served with `factors`
        # on the floor — the same answers-one-drops-the-other shape, one level down.
        off = (sorted(n for n, v in _recall_only.items() if v is not None)
               if armed[0] == "recompute"
               else sorted(n for n, v in _recompute_only.items() if v is not None))
        if off:
            other = "recall" if armed[0] == "recompute" else "recompute"
            return _SafeError({
                "error": (f"check_confidence: {armed[0]}=True but this call also "
                          f"names {other}-arm argument(s): {', '.join(off)}. "
                          "This call answers the "
                          f"{armed[0]} arm and would DROP them with no error — "
                          f"send the {other} call separately."),
                "code": ERR_INVALID})
    if recompute:
        # `tortoise_compute_confidence`'s own default is True (fail-closed, #344);
        # `None` here means NOT SUPPLIED rather than False, so it resolves to it.
        # The other `None`-defaulted arm arguments resolve to that door's own
        # defaults here and only here, which is why the signature can keep
        # "not supplied" distinguishable at all.
        return tortoise_compute_confidence(
            factors, evidence, anchors=anchors,
            max_hops=1 if max_hops is None else max_hops,
            rel_filter="IMPL|NAND" if rel_filter is None else rel_filter,
            direction="both" if direction is None else direction,
            require_calibration=(True if require_calibration is None
                                 else require_calibration))
    if recall:
        return tortoise_recall(
            query,
            mode="state" if mode is None else mode, kind=kind, limit=limit,
            include_superseded=(False if include_superseded is None
                               else include_superseded),
            min_confidence=(0.0 if min_confidence is None else min_confidence),
            relevance_exp=relevance_exp, confidence_exp=confidence_exp,
            centrality_weight=centrality_weight,
            seed=seed, depth=depth, completeness=completeness,
            min_load=min_load, max_support=max_support, max_nodes=max_nodes)
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # `calibrate=True`, the no-selector default AND the `topic=` arm return a LIST
    # (the graph-wide audit, and `_belief_timeline` for `topic` — `-> list[dict]`
    # in the SDK) and ship `{"result": [...]}` as `tortoise_calibrate_summary`
    # did; `claim_id` / `session=True` return mappings and pass through.
    # ⚠️ `topic` was classified here as a mapping until the #14645 review (P3):
    # `check_confidence(topic=...)` returns `_belief_timeline(...)`, a list, so it
    # IS wrapped — and that is an improvement, because the retired
    # `tortoise_belief_timeline` shipped `{"result": [...]}` and the container now
    # agrees with it instead of dropping the envelope.
    return _row_section_envelope(_safe(
        _get_org_sdk()._check_confidence, claim_id, topic=topic, session=session,
        calibrate=calibrate, include_provenance=include_provenance,
        limit=limit, require_calibration=require_calibration))


def tortoise_explore_connections(node_id: str | None = None,
                                 query: str | None = None,
                                 hops: int = 2,
                                 include_content: bool = False,
                                 point_kind: str | None = None,
                                 confidence_min: float | None = None) -> Any:
    """Walk outward from a node through its links (#4282 row 8).

    node_id | node_id + include_content (the expand payload) | query (resolve a
    name, then walk from it). `hops` bounds the walk.
    """
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # the walk arms return a LIST and ship `{"result": [...]}` as
    # `tortoise_expand_relationships` did; the `error`/`entityProfile` mappings
    # pass through untouched.
    return _row_section_envelope(_safe(
        _get_org_sdk().explore_connections, node_id, query=query, hops=hops,
        include_content=include_content, point_kind=point_kind,
        confidence_min=confidence_min))


def tortoise_review_link_candidates(kind: str = "connections",
                                    mode: str = "both",
                                    scope: str | None = None,
                                    candidate_type: str = "content",
                                    limit: int | None = None,
                                    threshold: float | None = None) -> Any:
    """Connections found but not made — READ-ONLY (#4282 row 10).

    kind: connections | dedup | cross_lens. Nothing here writes; accepting a
    candidate is `link_entities` with its two endpoints.

    `limit` bounds every arm; omitted (the default) keeps each arm's own bound,
    which is what the SDK container documents at `review_link_candidates`.
    """
    return _safe(
        _get_org_sdk()._review_link_candidates, kind, mode=mode, scope=scope,
        candidate_type=candidate_type, limit=limit, threshold=threshold)

# ── The WRITE/MUTATE containers (#4282 Phase 2, #11609 lane B) ─────────────
#
# SIX approved target names (`tortoise/__all__.py` rows 20-26) replace FOURTEEN
# doors. Every container DISPATCHES to the handler it absorbs — never a
# re-implementation — so the retired door (which still answers through the #3883
# warning shim, on this exact function) and the container cannot disagree. That is
# the rule `tortoise_graph_overview` states for its sections and the reason these
# bodies are three lines each rather than a second copy of the logic.
#
# The DISCRIMINATOR is the one `docs/product/bridge-table.md` Part A records for
# each: `scope=` for refresh_confidence, "which fields" for update_knowledge, the
# link policy for supersede_knowledge, the adjustment (strength vs the four
# dimensions) for adjust_relationship. None is invented here.
#
# ⛔ A discriminator value outside the documented set is REFUSED, naming the field
# and the values that exist (AIP-193: the message must let a reasonably technical
# caller resolve it, and must not assume they know this implementation). Nothing
# falls through to "some arm" — a fall-through is how `operator_action` used to
# accept `credibility` and silently drop it.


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


def tortoise_supersede_knowledge(old_id: str, new_id: str,
                                 transfer_edges: bool | None = None,
                                 dry_run: bool = False) -> dict:
    """Replace a node with a successor — dispatching on the LINK POLICY (#4282 row 23).

      transfer_edges=None (default, NOT SUPPLIED) → the SDK picks the arm by the
                                       OLD node's label: a full supersede for a
                                       :Point, the family supersede for an
                                       :Object/:Subject.
      transfer_edges=True            → FULL SUPERSEED (Point only). CORRECTS edge,
                                       outdated flag, and every edge moves from
                                       old to new. Was `tortoise_supersede`.
      transfer_edges=False           → INVALIDATE ONLY (Point only). Outdated flag
                                       + a CORRECTS edge; nothing is transferred.
                                       This is the whole of `tortoise_invalidate`,
                                       so that door retires here rather than into a
                                       fourth verb.

    ⛔ The default is `None`, not `True` (#12914 re-review finding 2): either
    boolean is a Point-arm choice the family arm refuses, so defaulting to `True`
    made every Object/Subject call here hit that refusal — a regression on the
    only public route for a family supersede. The value is passed through
    UNCHANGED; the SDK owns the one dispatch rule.

    dry_run=True previews what would change — the same arm and the same FAMILY-ARM
    checks, nothing written — and reports the node count the write would touch (and
    the rows it would bind on the family arm, which transfers no edges).
    ⛔ It is NOT refusal parity with the write on every shape: the write continues
    into `update_knowledge` -> `_update_entity`, whose label-surface guards an
    `:Event` row and a `:Source` row fail, and the preview does not run those. On
    the hybrid shapes `:Object:Event` / `:Subject:Event` / `:Object:Source` /
    `:Subject:Source` the preview says "would supersede" and the write refuses
    (fail-closed, nothing written; tortoise#13114).
    """
    return tortoise_supersede(old_id, new_id, transfer_edges=transfer_edges,
                              dry_run=dry_run)


# ── the DEPRECATED numeric `strength` on `adjust_relationship` ───────────────
# `strength` is the PRE-#14936 spelling: a NON-NEGATIVE dampening amount over
# `[0.10, 0.50]` (`w_eff = w x (1 - strength)`), i.e. "how much LESS relevant".
# A caller that still sends it must not get a `TypeError` — the keyword was
# withdrawn from a tool that is still served, and a crash is not a refusal — so
# it answers again, as a DEPRECATED alias that keeps the DIRECTION it always had.
#
# The mapping is `weights.legacy_strength_grade`, not a table of this door's own:
# a caller-supplied legacy number is the SAME NUMBER a stored pre-#14936 row
# carries, from the same API, so it has to land on the same grade — `decrease`,
# banded `slight`/`moderate`/`strong` at the ladder's geometric midpoints (the
# thresholds and their derivation live in `weights.py`). One rule, one home: a
# ladder edit moves the stored-row migration and this alias together.
#
# ⛔ NO BOOST PATH. `weights.py` states the rule this alias obeys — "A legacy
# number can only have meant 'less relevant', so the charge is always `decrease`;
# a boost requires a new declaration." A boost is `charge='increase'` on the
# closed pair, and a deprecated spelling is the wrong place to invent one, so a
# NEGATIVE strength (never a legal pre-#14936 value: the legacy band is
# non-negative and the SDK range-checked 0-1) is REFUSED with the pair named
# rather than mapped onto `increase`. `decisive` is unreachable through this
# alias for the same reason it is unreachable in the migration: the band it
# preserves caps at 0.50 (x0.50 = exactly `strong`).


class _StrengthAliasRefusal(ValueError):
    """A `strength` value the deprecated alias cannot read as a legacy dampening.

    Raised for input that is not a legacy number AT ALL — non-numeric,
    non-finite, outside `[0, 1]`, or negative — never for a value the legacy band
    can grade. Inside `[0, 1]` the band edges CLAMP exactly as the stored-row read
    path grades the same number (`weights.legacy_strength_grade`, whose docstring
    documents the clamp), so a caller-supplied 0.7 and a stored 0.7 land on the
    same `strong`. A refusal is reserved for input whose direction cannot be read
    at all: guessing it would be a DIFFERENT declaration from the one the caller
    made, and the caller cannot see the difference on the wire (`weights.py`
    states the same rule for the ladder).
    """


def _safe_strength_repr(value: Any) -> str:
    """`repr` for the both-spellings refusal that can never be the failure.

    ⛔ The refusal text carries the value the caller sent, and `repr()` of a very
    large `int` RAISES — CPython caps int→str conversion at 4300 digits
    (`sys.get_int_max_str_digits`). Rendering the value would then escape as a
    `ValueError` traceback INSTEAD of the typed `ERR_INVALID` refusal, which is
    exactly the escape `_strength_alias_to_modulator`'s range guard avoids by
    grading on `bit_length()` and never on `str()`. The two-spellings guard runs
    BEFORE that range guard, so it needs the same discipline: a value too big to
    render is reported by its TYPE and bit length, never stringified.
    """
    try:
        # Use un-overridable C `int` slots: an `int` SUBCLASS can override
        # `__abs__` or `bit_length` (as well as `__repr__`), and a refusal must
        # not fail or stringify huge integers for well-behaved types alone.
        if (isinstance(value, int) and not isinstance(value, bool)
                and (int.__lt__(value, -1) or int.__gt__(value, 1))):
            return f"<int of {int.bit_length(value)} bits>"
        return repr(value)
    except Exception:  # rendering must never be the failure
        return f"<{type(value).__name__}>"


def _strength_alias_to_modulator(strength: Any) -> tuple[str, str]:
    """Map the DEPRECATED `strength` onto `(charge, magnitude)`.

    CHARGE: always `'decrease'`. `strength` is the pre-#14936 DAMPENING amount
    (`w_eff = w x (1 - strength)`, band [0.10, 0.50]), so it can only ever have
    meant "less relevant" — `weights.py` states that rule for the stored-row
    migration and this alias obeys the same one. A boost is a NEW declaration:
    `charge='increase'` with a `magnitude`.

    MAGNITUDE: `weights.legacy_strength_grade(strength)` — the SAME grade the same
    number migrates to when it is read off a stored pre-#14936 row
    (`≤ 0.293 ⇒ 'slight'`, `≤ 0.441 ⇒ 'moderate'`, else `'strong'`), INCLUDING the
    documented out-of-band clamp: the stored-row reader clamps `0.0`/`0.99` to the
    band edges rather than refusing them, so a caller-supplied `0.99` and a stored
    `0.99` (legal pre-#14936 — the SDK range-checked 0-1, not 0.10-0.50) still
    land on the same `strong`. The alias and the migration therefore cannot
    disagree about what a legacy 0.30 meant, and `'decisive'` is unreachable here
    exactly as it is there (the legacy band caps at 0.50 → `strong`).

    REFUSED rather than guessed: a non-number, NaN/±inf, a value outside `[0, 1]`
    (its magnitude IS the band, so 1.0 is the top of the scale), and any NEGATIVE
    value — the legacy reading of this parameter is a non-negative amount, so a
    negative can only be a *new* declaration, and a boost belongs on the closed
    pair rather than behind a number that reads as a dampening everywhere else.

    `strength=0.0` resolves to `('decrease', 'slight')` through the documented
    clamp — the weakest dampening, the direction the number always carried. A
    caller who means "leave it alone" does not call the door.
    """
    from tortoise.weights import legacy_strength_grade

    if isinstance(strength, bool) or not isinstance(strength, (int, float)):
        raise _StrengthAliasRefusal(
            f"'strength' must be a NUMBER (the deprecated 0-1 dampening amount), "
            f"got {type(strength).__name__} {_safe_strength_repr(strength)}. "
            "The supported spelling "
            "is magnitude= (slight/moderate/strong/decisive) with charge="
            "(increase/decrease).")
    # ⛔ DECIDE THE RANGE ON THE INT, BEFORE ANY CONVERSION. `10 ** 400` is a legal
    # Python integer (and a legal JSON number) that `float()` cannot represent —
    # `OverflowError` — and an int whose decimal expansion passes the interpreter's
    # 4300-digit limit raises `ValueError` when it is STRINGIFIED, which is why the
    # refusal message below reports `bit_length()` instead of the digits. Both would
    # otherwise escape this door as a traceback for an input its own docstring says
    # is REFUSED. pydantic rejects them on the MCP wire, but every direct caller
    # (tests, embedders, the probe tools) reaches this line. `bit_length()` is exact,
    # cheap, and converts nothing.
    if isinstance(strength, int) and not isinstance(strength, bool):
        # Guarded via C `int` slots like `_safe_strength_repr`: an `int`
        # SUBCLASS can override `__abs__`, `__lt__`, `__gt__`, or `bit_length`
        # (lying low on `__abs__` would let `10**400` reach `float()` and raise
        # `OverflowError`, or return an object whose comparison throws).
        try:
            out_of_range = bool(int.__lt__(strength, -1) or int.__gt__(strength, 1))
            integer_bits = int.bit_length(strength)
        except Exception:
            raise _StrengthAliasRefusal(
                "'strength' is an integer whose magnitude cannot be read "
                f"({type(strength).__name__}), so it cannot be graded as a legacy "
                "dampening amount on [0, 1]. Pass magnitude=/charge= instead."
            ) from None
        if out_of_range:
            raise _StrengthAliasRefusal(
                f"'strength' is an integer of {integer_bits} bits, "
                "outside the documented range [0, 1]: its magnitude IS the band, "
                "so 1.0 is the top of the scale. Pass magnitude=/charge= for "
                "anything else.")
    # Guard `float(strength)` too: `isinstance(strength, (int, float))` admits
    # subclasses whose `__float__` raises, returns a non-float, or returns a
    # `float` subclass with overridden comparisons. Strip any subclass down to a
    # plain built-in `float` before range-checking and grading.
    try:
        raw_float = float(strength)
        value = float.__add__(raw_float, 0.0)
    except Exception:
        raise _StrengthAliasRefusal(
            "'strength' must be a finite number in [0, 1], got "
            f"{_safe_strength_repr(strength)}.") from None
    # ⛔ EVERY refusal below echoes the caller's value through
    # `_safe_strength_repr`, never through a raw `!r`: this guard runs AFTER the
    # type gate, so `strength` can be an `int`/`float` SUBCLASS, and a subclass
    # that overrides `__repr__` to raise would otherwise make the refusal itself
    # throw — the one shape a refusal path must never have (`EvilFloat(1.5)`,
    # `EvilFloat(-0.5)`, `EvilFloat(nan)` all measured raising before this).
    if not math.isfinite(value):
        raise _StrengthAliasRefusal(
            "'strength' must be a finite number in [0, 1], got "
            f"{_safe_strength_repr(strength)}.")
    if value < 0:
        raise _StrengthAliasRefusal(
            f"'strength' {_safe_strength_repr(strength)} is NEGATIVE, which is not a legacy "
            "reading: `strength` is a DAMPENING AMOUNT, non-negative on "
            "[0.10, 0.50] (`w_eff = w x (1 - strength)`), so this deprecated "
            "alias only ever LOWERS relevance. ⛔ A boost is a new "
            "declaration — pass charge='increase' with magnitude= (slight/"
            "moderate/strong).")
    if value > 1.0:
        raise _StrengthAliasRefusal(
            "'strength' "
            f"{_safe_strength_repr(strength)} is outside the documented range [0, 1]: "
            "its magnitude IS the band, so 1.0 is the top of the scale. Pass "
            "magnitude=/charge= for anything else.")
    return "decrease", legacy_strength_grade(value)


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


def tortoise_refresh_confidence(scope: str | None = None,
                                point_id: str | None = None,
                                full: bool = False,
                                dirty_only: bool = True,
                                max_hops: int = 2,
                                require_calibration: bool | None = None,
                                mode: str | None = None,
                                budget: int | None = None,
                                alpha: float | None = None,
                                beta: float | None = None) -> dict:
    """Recompute or seed a belief's confidence — dispatching on SCOPE (#4282 row 26).

    The approved surface states the two scopes of a confidence refresh as a
    PARAMETER rather than choosing silently (`beta-sdk-surface.md` row 26):

      scope='dirty'  (default) → dream the accumulated dirty subgraph. Was
                                 `tortoise_dream(dirty_only=True)`.
      scope='full'             → whole-graph EP stabilization. Was
                                 `tortoise_dream(full=True)`.
      scope='promote'          → the reviewer-gated draft→live promotion of
                                 `point_id`. Was `tortoise_promote_point`.
      scope='baseline'         → set `point_id`'s Beta prior (`alpha`, `beta`).
                                 Was `tortoise_set_point_baseline`.

    ⚠️ RECORDED DISAGREEMENT, not decided here: `docs/product/sdk-rename-table.md`
    §C3b and `bridge-table.md` §D2c record that the beta doc names the promote and
    baseline states as FIELDS on `update_knowledge`, while this map places them in
    `refresh_confidence`. The map is owner-approved, so this door follows it and
    the disagreement stays visible there — reopening it is an owner decision, not
    a build step.

    `scope=None` resolves to 'dirty' (plus `full=True` ⇒ 'full') so the two
    dream call shapes that existed keep working verbatim through the shim.

    ⛔ ONE ARM PER CALL, and the knobs follow the arm (#12915 final review, F2-b):
    the four scopes take disjoint keyword sets. A point_id scope (`promote`,
    `baseline`) REFUSES `full`/`dirty_only`/`max_hops`/`require_calibration`/
    `mode`/`budget` rather than dropping them, exactly as the dream scopes
    already refuse `point_id`/`alpha`/`beta`; and an explicit `scope='dirty'`
    REFUSES `full=True`, which would otherwise be dropped because the dream arm
    derives `full` from the scope. Bound, stated in the handler: the three knobs
    whose defaults are not `None` (`full=False`, `dirty_only=True`,
    `max_hops=2`) are refused when they DIFFER from the default, because an
    explicit pass of the default value is indistinguishable from omission at
    this boundary.

    ⛔ HTTP-EXCLUDED (#329), and the refusal is TOTAL rather than per-arm: the
    registry policy that guards an `http_policy=False` tool requires the handler to
    reject HTTP as its FIRST statement, because an unadvertised tool is still
    callable BY NAME. Whole-graph EP is CPU-heavy and must not be reachable over the
    tenant HTTP surface, so the STRICTEST arm sets the policy for the tool. The
    DISCLOSED consequence of the #11609 lane B consolidation: `scope='promote'` and
    `scope='baseline'` are no longer advertised over tenant HTTP MCP (they were,
    as `tortoise_promote_point` / `tortoise_set_point_baseline`); they remain
    callable by name on the stdio/operator surface, and the REST door to whole-graph
    EP survives as `POST /v1/dream`, separately budgeted at the hosted layer.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if scope is None:
        scope = "full" if full else "dirty"
    if scope not in ("dirty", "full", "promote", "baseline"):
        return _SafeError({
            "error": (f"refresh_confidence: unknown scope {scope!r} — the "
                      "documented values are 'dirty' (the changed nodes), "
                      "'full' (the whole graph), 'promote' and 'baseline'."),
            "code": ERR_INVALID})
    if scope in ("dirty", "full"):
        if full and scope == "dirty":
            # ⛔ The SAME one-arm rule, one arm over (#12915 final review, P2):
            # `scope` and `full=` both name the mechanism, and a `full=True` on
            # an explicit `scope='dirty'` was silently DROPPED —
            # `tortoise_dream(full=(scope == "full"))` is computed from the scope,
            # so the caller asking for a whole-graph pass got a dirty dream with
            # no signal. `scope=None, full=True` is the supported spelling (it
            # RESOLVES to 'full' above); naming both is a contradiction.
            return _SafeError({
                "error": ("refresh_confidence(scope='dirty', full=True) names "
                          "two mechanisms — `full=True` is what selects the "
                          "whole-graph scope. Pass scope='full' (or omit scope "
                          "and let full=True resolve it) instead of asking for "
                          "a dirty pass and a whole-graph one in the same call."),
                "code": ERR_INVALID})
        if point_id is not None or alpha is not None or beta is not None:
            return _SafeError({
                "error": (f"refresh_confidence(scope={scope!r}) stabilizes a "
                          "subgraph and takes no point_id/alpha/beta — those "
                          "belong to scope='promote' and scope='baseline'."),
                "code": ERR_INVALID})
        return tortoise_dream(full=(scope == "full"), dirty_only=dirty_only,
                              max_hops=max_hops,
                              require_calibration=require_calibration,
                              mode=mode, budget=budget)
    if not point_id:
        return _SafeError({
            "error": (f"refresh_confidence(scope={scope!r}) requires point_id — "
                      f"scope names HOW to refresh, point_id names WHAT."),
            "code": ERR_INVALID})
    # ⛔ A keyword the chosen arm cannot record is REFUSED, never dropped — the
    # rule this container's siblings state in their own headers
    # (#12915 final review, F2-b). This door refused the point_id-scope fields on
    # the two DREAM scopes but not the reverse, so
    # `refresh_confidence(scope='promote', point_id='p1', mode='full', budget=7)`
    # returned success with both knobs silently discarded: a caller who asked for
    # a whole-graph pass got a single promotion and no signal that the rest was
    # ignored. Impact is small (`{ok: 1}`, the promotion does happen) but the
    # class is the one this batch exists to remove — it is exactly the defect the
    # `tortoise_adjust_relationship` header cites as the reason
    # `tortoise_operator_action` was retired (`credibility` dropped on a write).
    #
    # ⚠️ BOUND, stated rather than implied: `full`, `dirty_only` and `max_hops`
    # carry NON-None defaults (`False`, `True`, `2`), so an explicit pass of
    # exactly the default is indistinguishable from omission at this boundary.
    # Those three are refused only when they DIFFER from the default — which is
    # every pass whose value could have changed a dream. The three
    # `None`-defaulted knobs (`require_calibration`, `mode`, `budget`) are refused
    # on any non-`None` value. Widening this would need the parameters to default
    # to `None`, i.e. a change to the advertised tool's input schema, which is not
    # this fix.
    stray = [name for name, stated in (
        ("full", bool(full)),
        ("dirty_only", bool(dirty_only) is not True),
        ("max_hops", max_hops != 2),
        ("require_calibration", require_calibration is not None),
        ("mode", mode is not None),
        ("budget", budget is not None),
    ) if stated]
    if stray:
        return _SafeError({
            "error": (f"refresh_confidence(scope={scope!r}) takes no "
                      f"{', '.join(stray)} — those belong to scope='dirty' or "
                      "scope='full', the dream arms. The two mechanisms are "
                      "different (this scope promotes or seeds ONE belief), so "
                      "recording the scope and dropping the knobs would return "
                      "success for a pass that never ran. Send the dream knobs "
                      "to a dream scope, or drop them here."),
            "code": ERR_INVALID})
    if scope == "promote":
        if alpha is not None or beta is not None:
            return _SafeError({
                "error": ("refresh_confidence(scope='promote') promotes a draft "
                          "and takes no alpha/beta — use scope='baseline' to set "
                          "the Beta prior."),
                "code": ERR_INVALID})
        return tortoise_promote_point(point_id)
    if alpha is None or beta is None:
        return _SafeError({
            "error": ("refresh_confidence(scope='baseline') requires alpha and "
                      "beta — the Beta prior's two shape parameters."),
            "code": ERR_INVALID})
    return tortoise_set_point_baseline(point_id, alpha, beta)


def tortoise_write_question(options: Any, evidence: Any, choice: int,
                            option_entities: Any = None) -> dict:
    """File a QUESTION with its options and the evidence behind them (#4282 row 20).

    Was `tortoise_file_decision` — it was filing a *question* and calling it a
    decision (`beta-sdk-surface.md`). The body is that handler, and since #15147
    S6 it writes the decision MODEL rather than the retired one: the decision is
    an `:Event {eventKind: decision}` concluded at the chosen option, each option
    is an ENTITY joined by a `consideredIn` participation edge (one draft
    `WorkItem` per description, or the existing ids in `option_entities`), and the
    evidence statements are `statement` Points IMPL'd to the CHOSEN OPTION —
    reasons never hang off the decision (`ONTOLOGY.md` §2). No `pointKind: option`
    is written.

    Returns {decision_id, outcome, option_ids, evidence_ids}.
    """
    if option_entities is None:
        return tortoise_file_decision(options, evidence, choice)
    return tortoise_file_decision(options, evidence, choice,
                                  option_entities=option_entities)


def tortoise_record_decision(approver_id: str, artifact_id: str, point_ids: Any,
                             decision_content: str | None = None) -> dict:
    """Record that a question was resolved — the human-approval record (#4282 row 21).

    Was `tortoise_file_human_approval`. The body is that handler: an Event
    (eventKind humanApproval) with full provenance, the EP evidence prior carried
    on that Event, and unidirectional IMPL (approvedBy) edges to the approved
    claims. ⛔ It no longer creates a decision Point (#15147 S7), so
    `decision_point_id` in the reply is null.
    """
    return tortoise_file_human_approval(approver_id, artifact_id, point_ids,
                                        decision_content)


def tortoise_rank_options(decision: str) -> dict:
    """Rank the options one decision is weighing, against each other (#15147 S9).

    Read-only: a what-if scenario over the decision's committed neighbourhood plus
    its own drafts, boundary held still, writing no posterior, no edge message, no
    journal record and no dirty flag. Each row is
    {option_id, rank, confidence, role, basis}, and `basis` is mandatory — it says
    the number came from a `scenario`, which per-node basis it stood on, and the
    `ep_version` it stood on, so a what-if number can never be read as this
    graph's belief. `role` (considered / selected / rejected) is DERIVED from the
    decision's `selectedIn` edges, never stored.

    `decision` takes a decision Event's id (or eventId). Anything that is not
    `eventKind: decision` is refused — including a retired `pointKind: decision`
    Point, which is named as such rather than silently ranked.

    Returns {decision_id, selected, options, menu, basis, boundary, scope,
    non_participating, unresolved}. `selected` is a LIST: a decision may ratify
    more than one option (#15195), so a single value could not report it.
    """
    return _safe(_get_org_sdk()._rank_options, decision)


_GET_TYPES = ("point", "operator", "entity", "event", "session",
              "events", "governance")

def _get_auto_detect(id: str) -> dict:
    """Resolve a node id to its properties without a type hint.

    Order: canonical entity resolution (id | eventId | url, Point priority)
    then AgentSession lookup by session_id/sessionId. Returns {} when the
    id matches nothing (same contract as get_point/get_entity).

    In prefer mode, any resident match wins before consulting PostgreSQL.
    Record mode skips resident entities. Within each store, resolution follows
    projection order, so a cold Point beats a resident Object only in record mode.
    Retained history stays addressable by ID even when excluded from listings.
    """
    from tortoise import record_serve
    from tortoise.ep_visibility import resolve_visible_ids, strip_internal_ep_props

    vis = resolve_visible_ids()
    sdk = _get_org_sdk()
    mode = record_serve.serve_mode()
    resolved = []
    fallback = {}
    if mode != record_serve.MODE_RECORD:
        try:
            resolved = sdk._get_proj()._resolve_entity(id, by_id=True, by_eventId=True, by_url=True)
        except Exception:
            resolved = []
    if not resolved and mode != record_serve.MODE_OFF:
        from tortoise.ep_visibility import is_operator_payload
        from tortoise.projection import FalkorProjection

        answer = record_serve._auto_detect_in_record(
            sdk._pg_record_scope(), id, FalkorProjection._RESOLVE_BRANCHES, mode
        )
        if answer.fallback_reason:
            fallback = answer.absent_wire()
        if answer.props is not None:
            props = answer.props
            # The projection cannot prove endpoint visibility for a cold operator.
            if vis is not None and is_operator_payload(props, answer.labels):
                return {}
            if (
                props.get("status") in ("deleted", "tombstoned")
                or props.get("deletedAt")
                or props.get("tombstonedAt")
            ):
                return {}
            resolved = [{"properties": props, "labels": answer.labels}]
    if resolved:
        # ⛔ This arm applied no filter before (#14593 review P2, measured), so a
        # plain `:Source` — not only a hybrid — returned its stored map through
        # `tortoise_get(id)`. It now grades the label SET and filters through the
        # one `#3998` home.
        # Nothing is said here about any OTHER read door. Which doors grade, and
        # under which deployment, is `projection.entities.label_set_publishable`
        # and #14655 — read it there.
        entry = resolved[0]
        props = dict(entry["properties"])
        if vis is not None and not _is_entity_payload_visible(sdk, id, props, vis):
            return {}
        from tortoise.projection.entities import filter_source_props, label_set_publishable

        _labs = entry.get("labels")
        _publishable = label_set_publishable(
            _labs if _labs else (entry.get("label") or None))
        if not _publishable:
            props, _denied = filter_source_props(props)
        return strip_internal_ep_props(props, visible_ids=vis)
    session = _safe(sdk._get_session, id)
    if isinstance(session, dict) and session:
        if vis is not None and not _is_entity_payload_visible(sdk, id, session, vis):
            return {}
        return strip_internal_ep_props(session, visible_ids=vis)
    return fallback


def tortoise_get(id: str, type: str | None = None,
                 limit: int = 20) -> Any:
    """Fetch a node by id — consolidates get_point/get_entity/get_operator/
    get_events/get_session/get_governance (epic #888 W3, PR #912).

    type selects the node kind:
      point | operator | entity | event | session | events | governance
    Omitted type → auto-detect by id lookup (Point/Subject/Object/Source/Event
    by id|eventId|url; AgentSession by session_id|sessionId).

    Returns the node properties (same shape as the legacy tool it replaces).
    type='events': id is optional — recent Events list, id used as an
        eventKind filter when given (get_events(eventKind=id, limit=limit)).
    type='governance': entities joined to the Subject id by an ownedBy edge,
      each row carrying `direction` relative to it ("in" = declared, the Subject
      owns the row; "out" = the row owns the Subject — #14852).
    """
    if not isinstance(type, str) or not type.strip():
        if not isinstance(id, str) or not id.strip():
            return _SafeError(
                {"error": "get: 'id' is required when type is omitted"})
        return _get_auto_detect(id.strip())
    t = type.strip().lower()
    if t == "events":
        # get_events is a list surface — id is an optional eventKind filter
        return tortoise_get_events(eventKind=id or None, limit=limit)
    if not isinstance(id, str) or not id.strip():
        return _SafeError({"error": f"get: 'id' is required for type={t!r}"})
    id = id.strip()
    if t == "point":
        return tortoise_get_point(id)
    if t == "operator":
        return tortoise_get_operator(id)
    if t == "entity":
        return tortoise_get_entity(id)
    if t == "event":
        return tortoise_get_entity(id)  # Event nodes resolve via get_entity
    if t == "session":
        return _safe(_get_org_sdk()._get_session, id)
    if t == "governance":
        return tortoise_get_governance(id)
    return _SafeError({"error": f"get: unknown type {type!r}. "
                                f"Valid types: {', '.join(_GET_TYPES)}"})


# ── Phase-4 mining/promotion/dedup/timeline surface (#787, DE2E-7) ──
# J-6 error contract: every tool returns the SDK result on success or
# {"error": message} on failure (via _safe — the repo-wide convention).


def tortoise_mine_conversations(transcript: str | None = None,
                                corpus_dir: str | None = None,
                                source_id: str | None = None,
                                extract_entities: bool = True,
                                content_dedup: bool = True,
                                session_date: str | None = None,
                                participants: Any = None) -> dict:
    """Mine agent conversations into the graph (W-1..W-4, #787).

    Single transcript (transcript= + source_id=) or a batch corpus
    (corpus_dir= — per-file failures reported non-fatally in 'errors',
    mined-marker resume, R17 security validation). Returns the mine result
    incl. batch_id/batch_status (W-3 gate), dedup_* and temporal_* keys.
    """
    # Filesystem-walk vector (same as ingest_corpus/index_sessions): the
    # corpus path is caller-controlled and rglobs the HOST filesystem —
    # excluded from tenant HTTP; stdio/CLI only (#1090 review).
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    sdk = _get_org_sdk()
    if corpus_dir is not None:
        return _safe(sdk._mine_corpus, corpus_dir,
                     extract_entities=extract_entities)
    if not transcript or not source_id:
        return _SafeError({"error": "transcript= and source_id= are required "
                                    "(or corpus_dir= for a batch)"})
    try:
        from tortoise.api import EventAPI  # noqa: I001
        from tortoise.log import EventLog
        from tortoise.mining import mine_conversation
        import tempfile, os  # noqa: E401
        log = sdk._get_event_log()
        if log is None:
            # A SCRATCH buffer, never a journal: the miner appends to it and the
            # directory is referenced by nothing after this call, so a record
            # row filed from it can never be replayed or healed. `scratch()` is
            # the ONE place that marker is set, because the seam reads `durable`
            # off the log (#9231 review P1/P2) — the sdk returned None, i.e.
            # this lane is journal-less by design.
            log = EventLog.scratch(os.path.join(
                tempfile.mkdtemp(prefix="tortoise_mcp_mine_"), "events.jsonl"))
        api = EventAPI(log, initiated_by="extractor", agent_id="mcp",
                       projection=sdk._get_proj())
    except Exception as exc:
        # This `try` builds a `tempfile.mkdtemp()` path and opens an `EventLog`,
        # so an `OSError` here stringifies with an absolute server path.
        # `_scrub_error` removes hosts, NOT paths — so the fault is logged with
        # its traceback and the caller gets the curated refusal (#15356).
        _log.error("mine setup failed: %s", exc, exc_info=True)
        return _SafeError({
            "error": "mine setup failed - the miner could not be initialised; "
                     "the cause is in the server log"})
    if _ep.get_ep_write_hook() is not None:
        def mine(*args, **kwargs):
            return _governed_mcp_write(mine_conversation, "mine_conversation", args, kwargs)
    else:
        mine = mine_conversation
    return _safe(mine, transcript, source_id, api,
                 extract_entities=extract_entities,
                 content_dedup=content_dedup,
                 session_date=session_date,
                 participants=participants,
                 sdk=sdk)


def tortoise_list_dedup_candidates(candidate_type: str = "content",
                                   limit: int = 50) -> dict:
    """Review queue for dedup/temporal candidates (W-2/W-4, #787).

    candidate_type='content' → content-dedup candidates; 'temporal' →
    contradictory/replacement decision Points pending promotion wiring;
    'entity' → real entity-duplicate PAIRS from the exact → fuzzy → semantic
    chain (#12047), or a raised error when the scan cannot run — never an empty
    list standing in for "cannot answer". Each entry carries
    {id, content, pointKind, method/similarity (content) or replacement
    (temporal), target_id, candidate_type, status}; an entity row names the pair
    as candidate_id/existing_id with the method and similarity that proposed it.

    ⛔ The queue comes back INSIDE ``{"result": [...]}``, and the annotation
    stays ``-> dict``, because `TortoiseSDK.list_dedup_candidates` returns a LIST
    on every branch while FastMCP derives the `output_schema` from this
    annotation (#12364 class; found by the AREA B sweep in #11081). An
    annotation that disagreed with the value made FastMCP refuse its own
    result — EVERY call failed with "structured_content must be a dict or
    None", including on an empty queue, which is what proves it is type-level
    and not data-dependent. Enveloping the rows keeps the served declaration
    byte-identical (no owner approval owed) and gives the client one shape.
    """
    rows = _safe(_get_org_sdk()._review_link_candidates, "dedup",
                 candidate_type=candidate_type, limit=limit)
    if isinstance(rows, _SafeError):
        return rows  # the failure channel stays _safe's, never an envelope
    return {"result": rows}


def tortoise_approve_merge(candidate_id: str,
                           action: str = "merge",
                           target_id: str | None = None) -> dict:
    """Review a dedup/temporal candidate (W-2/W-4, #787).

    action='merge' → content: wire the alreadyDecided IMPL (draft prior) or
    defer to promotion (live prior); temporal: defer the NAND/supersede to
    promotion. action='reject' → the candidate stays separate and is no
    longer surfaced.

    ``target_id`` (#15708) names the survivor explicitly — a USER-FORCED merge.
    The merged-away name/content is preserved as a searchable alias on the
    survivor (entities: ``aliases[]``; Points: ``aliases[]`` + ``_aliasText``).
    Valid only with ``action='merge'``. Additive: no new tool, no new method.

    ⛔ NOT idempotent for every branch: the temporal branch guards a repeat of the
    same action, but the dedup branch emits its DedupeRecorded/DedupeRejected
    event unconditionally after the already-linked check — so a retry is visible
    twice to poll_events.
    """

    return _safe(_get_org_sdk()._approve_merge, candidate_id, action=action,
                 target_id=target_id)


def tortoise_promote_point(point_id: str) -> dict:
    """Reviewer-gated draft→live promotion (Phase-4, #785/#787).

    The ONLY path a draft extraction Point may go live: blocks on
    quarantined batches {blocked, reason, batch_id}, rejects operator
    nodes, no-ops on already-live (DE2E-N9), promotes incident draft
    operators once all endpoints are live (R16), and wires deferred
    dedup/temporal links (Variant C / W-4).
    """
    return _safe(_get_org_sdk()._promote_point, point_id)


def tortoise_belief_timeline(topic: str, limit: int = 50) -> dict:
    """Dated, ordered chain of DECISIONS about a topic (J-4, #786/#787).

    Concluded decision Events (`eventKind: decision`, `endedAt` set and at least
    one `selectedIn` edge) aboutObject-connected to the topic entity, oldest first,
    each with {decision_id, content, eventKind, endedAt, status, selected}. Since
    #15147 S7 the population is decision EVENTS, not Decision Points — a decision is
    an Event now, so a Point-shaped read silently stopped matching new decisions.
    `selected` is a list, because a decision may choose more than one option
    (#15195 retired the single-valued `outcome`).
    `status` lets a concluded-then-replaced decision read as replaced, which is
    how "which superseded which" is answered; a decision that ended WITHOUT a
    selection (called off, or replaced before concluding) did not conclude and is
    not in the chain. `limit` is a newest-end window.

    ⛔ The rows are returned INSIDE ``{"result": [...]}``, and the annotation
    stays ``-> dict``, because `TortoiseSDK.belief_timeline` returns a LIST
    while this wrapper must advertise a shape FastMCP will accept (#12364).
    FastMCP derives the tool's `output_schema` from the wrapper's annotation,
    so an annotation that disagreed with the value made FastMCP refuse its own
    result: every call failed with "structured_content must be a dict or None",
    and `_safe()` could not intercept it because the refusal happens after the
    SDK call returns. Enveloping the rows keeps the served declaration
    byte-identical (no owner approval owed) and gives the client one shape.
    Pinned by `tests/test_12364_mcp_list_return_annotations.py`.
    """
    rows = _safe(_get_org_sdk()._belief_timeline, topic, limit=limit)
    if isinstance(rows, _SafeError):
        return rows  # the failure channel stays _safe's, never an envelope
    return {"result": rows}


# ── Tool Registry Adapter (#454) ────────────────────────────────
# Replaces @mcp.tool() decorators with programmatic registration.
# Function bodies remain module-level callables; the adapter wraps each
# via FunctionTool.from_function() and registers them on the shared mcp.
# The register_all call lives at the MODULE BOTTOM — after every module-level
# tool definition (incl. the onboarding tools + tortoise_session_capture
# defined below) — so the adapter resolves a handler for every registry
# entry from globals() (#2210: entries defined after this point used to be
# logged "no handler — skipped" while decorators half-registered them).
# ── Onboarding MCP tools (#498/#499/#500) ───────────────────────
# Wrappers for the hosted onboarding flow. These call the org-scoped SDK
# directly (same pattern as all tools) — the REST endpoints in hosted_api.py
# expose the same operations to the welcome page.

# Epic #888 no-regret (HISTORICAL — read the frozenset below before trusting
# this paragraph): once an org's onboarding completed, the onboarding tools
# retired from that org's steady-state MCP surface (tools/list) while the REST
# /v1/onboarding/* endpoints stayed for the web onboarding flow. Function bodies
# were untouched; only the listing hid them. #2210: no @mcp.tool decorators
# here — the module-bottom register_all registers each from its registry entry
# (annotations are registry-canonical).
# See _HTTPToolFilter.list_tools.
# ⛔ SINCE #4282 Phase 3.2 THIS GATE HAS NO POPULATION: the set below is EMPTY,
# and five of the seven tools are UNREGISTERED, so they can never be listed in
# ANY team state — the hiding is not what keeps them off the surface. Do not read
# a served-name regression as "already covered by hiding".
# #3540: `tortoise_onboarding_session_recording` and
# `tortoise_onboarding_github_index` were RETIRED into
# `tortoise_manage_sources` (#3883), so they are no longer advertised and must
# not sit in this hide-after-onboarding set — a name that is never listed can
# never be gated. `tortoise_manage_sources` is deliberately NOT added here:
# it is the STEADY-STATE management surface, and the whole point of the set is
# that its members disappear once onboarding completes.
_ONBOARDING_TOOL_NAMES: frozenset[str] = frozenset({
    # EMPTY after #4282 Phase 3.2 — all five members were the `run_onboarding`
    # set and every one of them left the served surface: `demo_create`, `state`,
    # `seed` (moved off the MCP, owner ruling 2026-09-22) and `github_connect` /
    # `github_status`. See `tortoise/tool_registry.py` for the recorded reasons
    # and the REST routes that preserve each capability.
    #
    # ⚠️ CONSERVED, NOT REMOVED: the set is now INERT — `_HTTPToolFilter` hides
    # these names once onboarding completes, and with no members it hides
    # nothing. That is cosmetic (this gate fails OPEN by design and no permission
    # depends on it), so dismantling the filter + its 60s state cache is a
    # follow-up, not part of a surface-removal batch. Remove the seam, not just
    # this set, if a later lane picks it up.
})

# 60s per-org TTL cache for the tools/list gate — the onboarding-state read
# hits the control plane (Supabase orgs row / registry Org node); tools/list
# is called once per session but bounding the read to 1/min/org avoids any
# amplification (review fix, Epic #888). Staleness is fine: the gate is
# surface cosmetics and already fails open.
_onboarding_state_cache: dict[str, tuple[float, bool]] = {}
_ONBOARDING_STATE_TTL = 60.0
# One in-flight metering job per org: bursts of writes must not queue duplicate
# onboarding jobs ahead of the per-write `_bill_write_op` increments.
_onboarding_jobs_inflight: dict[str, dict[str, Any]] = {}
_onboarding_jobs_lock = threading.Lock()

# #3916: the two documented decide protocols file the SAME node (the option
# set) under two different labels, so the `decide-completed` observation must
# accept BOTH or it reports "not decided" for a decision that WAS recorded:
#   * `tortoise/onboarding/archive/SKILL.md` §7 — the generic MCP-tool protocol — files
#     one `decision` point per option; that is also the kind
#     `tortoise_file_decision` commits the chosen option as (sdk.file_decision),
#     and the label the #3784 observation originally keyed on;
#   * the shipped `tortoise-decide` skill (and `graph-scripts/decide.py`, the
#     self-host variant) files each option as `option` — a kind the SDK
#     registers (`tortoise/sdk.py`: `register_kind("option")` for #133) and
#     lists in `DECIDE_PART_KINDS`, and whose anti-pattern list forbids storing
#     the decision ITSELF as a Point (the decision is the decision-as-Event
#     timeline), so that protocol writes no `decision` point at all.
# Both file the option set at the SAME refinement step, so neither label is a
# stronger observation than the other; observing only one is an artifact of the
# label, not of the evidence. `criterion`/`evidence` are deliberately NOT in the
# set: both protocols file them as REASONS, and a bare reason is no decision.
DECISION_SHAPED_POINT_KINDS = frozenset({"decision", "option"})

# #15763 (#15147): the live decision model records decisions as :Event nodes
# with eventKind 'decision' (or namespaced 'core:decision'), matching
# `tortoise/onboarding/state.py::DECISION_EVIDENCE_EVENT_KINDS`.
DECISION_SHAPED_EVENT_KINDS = frozenset({"decision"})


def _is_decision_event_kind(kind: Any) -> bool:
    """True iff `kind` is a persisted decision Event kind (local name match)."""
    if not isinstance(kind, str) or not kind.strip():
        return False
    return kind.strip().lower().rsplit(":", 1)[-1] in DECISION_SHAPED_EVENT_KINDS

#: The `create_entity` discriminators that are POINT-SHAPED — i.e. the arms that
#: relay to `create_point` (#11609 lane P1). They carry the point write's
#: obligations — the #329 tag cap/value validation and the R1 point_create abuse
#: event — which is why the container gates BOTH of them on this set.
#: ⛔ It is NOT the observation set: see `_OBSERVING_ENTITY_TYPES` below, which is
#: narrower for a reason. Kept as a named set, not an inline tuple, so the
#: handler's guards and their tests read the SAME list.
_POINT_SHAPED_ENTITY_TYPES = frozenset({"point", "diary"})

#: The `create_entity` discriminators whose write carries truth in the record
#: before folding into FalkorDB (#13829 / #16385).
_TRUTH_CARRIED_ENTITY_TYPES = frozenset({
    "point", "diary", "subject", "object", "event", "document",
})

#: The `create_entity` discriminators whose write carries the ONBOARDING
#: completion signal. `point` ALONE, and deliberately not the whole point-shaped
#: family (#13556 review F2): `tortoise_create_point` fired
#: `_maybe_onboarding_auto_complete`; `tortoise_diary_write` — the door the
#: `type="diary"` arm absorbs — is a two-line passthrough that never did
#: (`:6258-6265`). Observing for `diary` would create a completion the retired
#: door could not, i.e. flip a dashboard to *Connected* on a diary entry. A
#: retirement may not widen the observation as a side effect; `diary` therefore
#: writes the same node and observes NOTHING, exactly as its door did.
_OBSERVING_ENTITY_TYPES = frozenset({"point"})

#: In-flight gate resolutions, keyed by org (#2924 review). The gate now AWAITS
#: between the cache lookup and the fill, so without this N concurrent
#: ``tools/list`` requests for ONE org all miss and each submits its own
#: graph-pool offload — a redundant stampede on the pool that also carries
#: graph WRITES, arriving exactly when the read is slow. Concurrent callers
#: share one task; the entry is dropped when it settles.
_onboarding_gate_inflight: dict[str, asyncio.Task[bool]] = {}


def _drop_gate_inflight(org_id: str, task: object) -> None:
    """Drop ``task`` from the in-flight map — ONLY if it is still the entry.

    #2924 review: a bare ``pop(org_id)`` is a real bug, not a simplification.
    The failed-read path deliberately leaves no cache entry, so the NEXT caller
    (same loop batch, same org) can install a replacement while the settled
    task's done-callbacks are still queued; a bare pop then evicts the LIVE
    replacement, and a third caller starts a duplicate read — two resolutions in
    flight for one org, on exactly the control-plane blip the single-flight
    exists to stop amplifying.
    """
    if _onboarding_gate_inflight.get(org_id) is task:
        _onboarding_gate_inflight.pop(org_id, None)


async def _resolve_onboarding_gate(org_id: str) -> bool:
    """Resolve the gate ONCE, for every concurrent caller (#2924).

    Fills the TTL cache on success; a FAILED read fills nothing, so the next
    ``list_tools`` retries rather than caching the failure. Never raises — the
    caller's fail-open contract is preserved by the caller.
    """
    from tortoise.hosted_api import _get_onboarding_projection_off_loop
    try:
        # #2001 (W5): the gate reads the merged projection — node-aware wire
        # completion; fail-open coercion (non-bool / 'unavailable' → False).
        projection = await _get_onboarding_projection_off_loop(org_id)
        complete = projection.get("onboarding_complete")
        complete = bool(complete) if isinstance(complete, bool) else False
    except Exception:
        return False  # never cache a failed read — retry next list
    _onboarding_state_cache[org_id] = (_time.time(), complete)
    return complete


async def _org_onboarding_complete() -> bool:
    """True when the current HTTP org's onboarding is complete.

    Fail-open: stdio/selfhost (no tenant Org row) and transient control-plane
    read failures return False — a read hiccup must never hide the tools a
    org still needs to finish onboarding. Reads the canonical onboarding
    state via hosted_api._get_onboarding_projection (jsonb ``teams`` row + the
    graph OnboardingState node), cached 60s per org.

    #2924: ``async`` because the read is OFF the event loop —
    ``_get_onboarding_projection`` is synchronous end to end (blocking PostgREST
    over ``httpx.Client`` AND a fresh FalkorDB client construction including
    ``ssl.create_default_context``), and calling it inline from this gate
    blocked the single loop on the MCP ``tools/list`` hot path. A ``py-spy``
    MainThread dump taken during a 1.08 s ``/health`` stall caught exactly this
    call chain; the app's own heartbeat recorded ``loop_lag_max_ms`` of 2033 ms.
    Only the cache MISS is offloaded, so the steady state stays a memory read;
    concurrent misses for one org share a single resolution
    (``_onboarding_gate_inflight``) so the await cannot become a stampede.
    """
    from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        return False
    now = _time.time()
    cached = _onboarding_state_cache.get(org_id)
    if cached is not None and now - cached[0] < _ONBOARDING_STATE_TTL:
        return cached[1]
    task = _onboarding_gate_inflight.get(org_id)
    if task is None or task.done():
        task = asyncio.ensure_future(_resolve_onboarding_gate(org_id))
        _onboarding_gate_inflight[org_id] = task
        task.add_done_callback(
            lambda _t, _org=org_id: _drop_gate_inflight(_org, _t))
    try:
        # shield: one caller hanging up must not cancel the shared resolution
        # out from under the others.
        return await asyncio.shield(task)
    except Exception:
        return False  # never cache a failed read — retry next list


def _onboarding_state() -> dict:
    """Read this org's onboarding progress — the merged projection (jsonb
    OPERATIONAL keys + graph FLOW keys; graph-down FLOW 'unavailable').

    #2007 (W12): the selfhost placeholder org has no control plane at all —
    its FLOW projection is read straight off the graph node (REST twin GET
    /v1/onboarding/state self-host leg; no Supabase, no hosted_api)."""
    from tortoise.mcp_auth import SELFHOST_ORG_ID
    org_id = _current_org_id.get()
    if org_id is None:
        # #9084: `_SafeError`, so a caller that returns this payload verbatim
        # records the dispatch as a refusal instead of `ok`. `_sources_view`
        # does exactly that; `tortoise_manage_sources` does NOT reach this
        # branch — it answers its own `_SafeError` when `org_id` is None
        # (its first guard) and never calls in here.
        return _SafeError({"error": "No team context (HTTP mode required)"})
    if org_id == SELFHOST_ORG_ID:
        from tortoise.mcp_auth import _get_org_sdk
        from tortoise.onboarding import selfhost as _sh
        return _sh.read_selfhost_state(_get_org_sdk())
    from tortoise.hosted_api import _get_onboarding_projection as _read_state
    return _read_state(org_id)


def tortoise_onboarding_demo_create() -> dict:
    """Create the demo epistemic graph (4 layers) for this org. Idempotent.

    Q4 — 'Create a demo graph?' — shows what Tortoise memory looks like.
    """
    from tortoise.hosted_api import _seed_demo_graph
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    # C5 #2114 (re-review 3): the demo seeds the org's DEFAULT graph —
    # graph-bound keys rejected (REST twin public_demo parity).
    _reject_graph_bound_mcp_org_surface("demo seed")
    # #329: demo graph creation creates nodes — quota-gate it
    _enforce_quota("points")
    result = _seed_demo_graph(org_id)
    # Auto-update onboarding state
    try:
        from tortoise.hosted_api import _update_onboarding_state
        _update_onboarding_state(org_id, demo_created=True)
    except Exception:
        pass
    return result


def tortoise_onboarding_state() -> dict:
    """Return this org's onboarding progress (Q6 verification step)."""
    # #2300: reads the org's DEFAULT-graph/control-plane onboarding
    # projection (org-level surface) — graph-bound keys rejected (REST
    # twin GET /v1/onboarding/state parity, C5 #2114). A per-graph key must
    # never observe the org's onboarding state outside its graph.
    _reject_graph_bound_mcp_org_surface("onboarding state")
    return _onboarding_state()


def tortoise_onboarding_seed(org_name: str | None = None,
                             person_name: str | None = None) -> dict:
    """File the two onboarding anchor Subjects for this org (#1999, W3):
    Organization (Subject/organization) + User (Subject/naturalPerson)
    linked memberOf — interactive, ontology-precise.

    Interactive (WF-2): call WITHOUT names to discover gaps (the person
    display name is email-derived and needs user confirmation — never
    invented) or collisions (a same-name Subject that is not this org/user —
    disambiguation required, never a silent merge); call WITH the
    user-confirmed names to file. Returns status:
    'needs_confirmation' (gaps[] — ask the user), 'collision'
    (collisions[] — ask for a disambiguated name), or 'seeded'
    (two Subjects + memberOf + org_subject_id + first-points-filed).
    Compact orgs seed-lite (org-anchor Subject only, no person ask)."""
    # C5 #2114: the anchors file into the org DEFAULT graph — graph-bound
    # keys rejected (REST twin onboarding seed parity).
    _reject_graph_bound_mcp_org_surface("onboarding seed")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    from tortoise.hosted_api import (
        HTTPException as _HTTPException,
    )
    from tortoise.hosted_api import (
        _org_email,
        _run_onboarding_seed,
    )
    try:
        return _run_onboarding_seed(
            org_id, org_name=org_name, person_name=person_name,
            person_email=_org_email(org_id))
    except _HTTPException as exc:
        # 503 graph-down (fail-loud FLOW write) etc. — surfaced honestly,
        # never a silent skip (agent retries when the graph is back).
        # ⛔ RENDERED, NOT `str()` (#11231): the 503's detail is
        # `{error_code, message}`, which `str()` turned into a Python repr.
        # ⚠️ THIS HANDLER IS NOT REGISTERED ON THE MCP SURFACE TODAY — `seed` moved
        # off it by the owner's 2026-09-22 ruling, so the repr this fixes was not
        # agent-visible here (a review P2 corrected an earlier claim that it was).
        # It is converted anyway because the renderer is the module's ONE contract:
        # leaving one `str()` beside it is how a re-registration reintroduces the
        # defect, and its `error_code` is now carried like every other refusal's.
        return _SafeError(_detail_envelope(
            getattr(exc, "status_code", 500), exc.detail))
    except Exception as exc:  # pragma: no cover - defensive
        # Not surface-reachable today (see the note above), converted anyway:
        # leaving one raw `str()` beside the renderer is how a re-registration
        # reintroduces the defect (#15356). `_scrub_error` removes hosts, not
        # paths, so the curated refusal is what the caller gets.
        _log.error("seed failed: %s", exc, exc_info=True)
        return _SafeError({
            "error": "seed failed - the seed could not be applied; the "
                     "cause is in the server log"})


def tortoise_onboarding_session_recording(enabled: bool) -> dict:
    """Toggle automatic session recording for this org (Q3 / dashboard
    Memory sources sessions toggle).

    #1927: session_recording is the OPTIONAL OFF-SWITCH (default ON,
    ToS-covered) — not a consent gate. The write flips the flag the capture
    pipeline checks (409 when off); ``capture_revised`` is written for
    backward-compatibility with the registered state keys (the exactly-once
    re-ask machinery it fed was removed with the gate)."""
    # C5 #2114 (re-review 3): org-level surface — graph-bound keys rejected
    # (REST twin set_session_recording parity).
    _reject_graph_bound_mcp_org_surface("session recording toggle")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    from tortoise.hosted_api import _update_onboarding_state
    state = _update_onboarding_state(org_id, session_recording=enabled,
                                     capture_revised=True)
    return {"onboarding": state}


# ── #3540 ruling B — ONE consolidated source-management tool ─────────────
# The roster is the product's MEMORY SOURCES (the places Tortoise reads from).
# It is NOT the graph's `Source` nodes — those are provenance
# (`tortoise_create_source`) and are a different concept that happens to share
# the word. Retiring the wrong pair here would leave the real gap open.
_SOURCE_ROSTER: dict[str, dict] = {
    "github_issues": {
        "label": "GitHub issues and pull requests",
        # The PRODUCT default is ON: `DEFAULT_ONBOARDING_STATE` and
        # `_ONBOARDING_DEFAULT_STATE` both carry `issues_enabled: True` (#1924,
        # "Both default ON so a connected org keeps today's behavior"). This
        # roster once said "off", so `list` reported `enabled: true` next to
        # `default: "off"` in one payload — a default the product does not
        # implement. Pinned against that dict by
        # `tests/test_manage_sources_3540.py::test_defaults_match_the_products_own_default_state`.
        "default": "on",
        "connection": "github",
        # #1924: the per-source OFF is an ENABLE-INTENT flag, NOT a disconnect.
        # The connection is shared; the intent is per source.
        "enable_flag": "issues_enabled",
        # The flag is recorded but no server-side reader honours it yet — this
        # tool must not claim a source stopped when nothing enforced it.
        "enforcement": "intent-only",
        "sibling": "github_documents",
    },
    "github_documents": {
        "label": "GitHub documents",
        "default": "on",  # `docs_enabled: True` in both default dicts (#1924)
        "connection": "github",
        "enable_flag": "docs_enabled",
        "enforcement": "intent-only",
        "sibling": "github_issues",
    },
    "agent_sessions": {
        # #1927: the OPTIONAL OFF-SWITCH — default ON, ToS-covered. Recorded
        # here because ruling B's "deny-by-default" would otherwise read as
        # authority to reverse that decision. It is not: the permission rule
        # governs what the ASSISTANT may do, not what the PRODUCT already does.
        # Reversing #1927 is a separate owner decision.
        "label": "Agent session recordings",
        "default": "on",
        "connection": None,
        "enable_flag": "session_recording",
        "enforcement": "enforced",
        "sibling": None,
    },
}


_UNAVAILABLE = object()


def _state_get(state: dict, key: str):
    """Read an onboarding key, tolerating the self-host NESTED shape (#3540).

    The hosted projection is FLAT, but `read_selfhost_state` puts the
    operational keys under `state["operational"]`, and reports that sub-read as
    the STRING `"unavailable"` when the graph is down. Reading only the top
    level made `list` report `agent_sessions.enabled: true` for a stored
    `operational.session_recording: false`, and made `enable` answer
    `already_on` while writing nothing — the pinned re-enable path
    (`tortoise/onboarding/archive/SKILL.md`, "re-sets the setting regardless") stranded
    on the self-host leg.

    `_UNAVAILABLE` is returned (not `None`) when the sub-read failed: an
    unreadable projection must not be reported as the product default.
    """
    if key in state:
        return state[key]
    operational = state.get("operational")
    if operational == "unavailable":
        return _UNAVAILABLE
    if isinstance(operational, dict):
        return operational.get(key)
    return None


def _flag_on(state: dict, key: str, default: bool = True):
    """True/False for an enable-intent flag, or None when it is UNKNOWN.

    `None` is not a third opinion: it is what an unreadable projection must
    produce, so `list` can emit `enabled: null` instead of fabricating the
    product default.
    """
    value = _state_get(state, key)
    if value is _UNAVAILABLE:
        return None
    return default if value is None else bool(value)


def _log_source_change(org_id: str, source: str, action: str, outcome: str,
                       scope: str = "source") -> None:
    """Ruling B: "the change is attributable" — one line per attempt.

    Logged BEFORE the effect is reported, and for refusals too, so an
    unauthorised or not-connected attempt is visible after the fact rather than
    only the successful ones.
    """
    _log.info(
        "source-management org=%s source=%s action=%s outcome=%s scope=%s",
        org_id, source, action, outcome, scope,
    )


def _sources_view() -> dict:
    """Every source's state, in one call (ruling B: "lists").

    `enabled` is the SOURCE's own enable intent (`issues_enabled` /
    `docs_enabled` / `session_recording`), not the shared GitHub connection: a
    team can keep the connection and have exactly one of the two GitHub sources
    switched off (#1924). The connection rides alongside as
    `connection_connected`, so the two facts are never conflated.
    """
    state = _onboarding_state()
    if "error" in state:
        return state
    connected = _known_bool(state, "github_connected")

    def _index_state(prefix: str) -> dict:
        """`indexed` / `indexed_at` for ONE GitHub source.

        The two GitHub sources share a key set on purpose: a caller iterating
        `sources` must not need to know which of them happens to carry the
        index state. Both onboarding tools that used to read this state are gone
        from the surface (#4282 Phase 3.2: `tortoise_onboarding_state`,
        `tortoise_onboarding_github_status`), so `tortoise_manage_sources` is the
        only SERVED reader of the projection — `onboarding` below carries the raw
        state `tortoise_onboarding_state` used to return. (That handler's BODY is
        retained and still reads it; nothing dispatches to it any more.) The
        issues walk stamps `github_indexed`, the docs walk `github_docs_indexed`.
        """
        raw = _state_get(state, f"{prefix}_at")
        return {
            "indexed": _known_bool(state, prefix),
            "indexed_at": None if raw is _UNAVAILABLE else raw,
        }

    return {
        "sources": {
            "github_issues": {
                **_SOURCE_ROSTER["github_issues"],
                "enabled": _flag_on(state, "issues_enabled"),
                "connection_connected": connected,
                **_index_state("github_indexed"),
                "scope": "source",
            },
            "github_documents": {
                **_SOURCE_ROSTER["github_documents"],
                "enabled": _flag_on(state, "docs_enabled"),
                "connection_connected": connected,
                **_index_state("github_docs_indexed"),
                "scope": "source",
            },
            "agent_sessions": {
                **_SOURCE_ROSTER["agent_sessions"],
                "enabled": _flag_on(state, "session_recording"),
                "scope": "source",
            },
        },
        # The raw projection rides along, so nothing about the team's state is
        # hidden behind this tool's interpretation of it.
        "onboarding": state,
    }


def _known_bool(state: dict, key: str, default: bool = False):
    """bool for a known value, False when unset, None when UNREADABLE.

    `bool(_state_get(...))` made the `_UNAVAILABLE` sentinel truthy, so a
    graph-down self-host read reported `connection_connected: true` and
    `indexed: true` — and leaked `<object object at 0x…>` into `indexed_at`.
    """
    value = _state_get(state, key)
    if value is _UNAVAILABLE:
        return None
    return default if value is None else bool(value)


def _source_payload(spec: dict, status: str, **extra) -> dict:
    """The fields EVERY state-change payload carries (#3540).

    A caller branching on `enforcement` — the field that tells intent from
    custody — must not hit KeyError on one of the documented `status` values,
    and `default` must not appear on only some responses.
    """
    return {"status": status,
            "enforcement": spec["enforcement"],
            "default": spec["default"],
            "enable_flag": spec["enable_flag"],
            **extra}


def _spawn_index_runner(runner, *args) -> bool:
    """Start an async index walk WITHOUT assuming this thread has a loop.

    FastMCP runs a SYNC tool on a worker thread, where
    `asyncio.get_event_loop()` returns a loop that is not running and
    `create_task` schedules nothing. A dedicated thread with its own loop is
    safe because the runners hold no loop-bound state — the REST twin creates
    the same coroutine on uvicorn's loop.

    The runner's own one-hour eviction is scheduled with
    `get_running_loop().call_later(...)` in its `finally`. That loop is OURS and
    closes when the walk returns, so the callback would never fire and the
    terminal `_INDEX_JOBS` entry would live forever (`GET /v1/index/{job_id}`
    answering 200 for a finished job indefinitely). The eviction is therefore
    re-armed on a wall clock before the loop closes.
    """
    import threading

    job_id = str(args[0]) if args else "?"

    def _target() -> None:
        import asyncio as _a

        from tortoise.hosted_api import (
            _INDEX_JOB_EVICT_S,
            _INDEX_JOB_OWNERS,
            _INDEX_JOBS,
        )

        loop = _a.new_event_loop()
        _a.set_event_loop(loop)
        try:
            loop.run_until_complete(runner(*args))
        except Exception:
            _log.warning("index run failed (job=%s)", job_id, exc_info=True)
        finally:
            def _evict() -> None:
                _INDEX_JOBS.pop(job_id, None)
                _INDEX_JOB_OWNERS.pop(job_id, None)

            try:
                threading.Timer(_INDEX_JOB_EVICT_S, _evict).start()
            except Exception:
                _log.warning("index eviction could not be armed (job=%s)",
                             job_id, exc_info=True)
            loop.close()

    try:
        threading.Thread(target=_target, name=f"index-{job_id}",
                         daemon=True).start()
    except Exception:
        _log.warning("index runner could not be started (job=%s)", job_id,
                     exc_info=True)
        return False
    return True


def _heal_github_org_sync(org_id: str, encrypted: str,
                          stored_org: str | None) -> str | None:
    """The REST twins' own #1845 heal, awaited from a SYNC tool.

    `_heal_github_org` is `async` and this handler is sync (FastMCP runs it on
    a worker thread), so it is driven to completion on a loop of its own — the
    same reason `_spawn_index_runner` does not borrow the caller's loop.

    Both REST twins that own this shape heal BEFORE they walk
    (`/v1/index/github/re-poll` and `/v1/index/docs` refuse only when the heal
    returns falsy — plain `POST /v1/index/github` takes `org` from the caller),
    and the heal is what makes the pre-#1845 shape — the internal org_id UUID
    stored as `github_org` — work again WITHOUT a reconnect. A None/UUID org
    read straight into the walk instead 404s every repo while the tool has
    already answered `enabled`.
    """
    import asyncio as _a

    from tortoise.hosted_api import _heal_github_org

    loop = _a.new_event_loop()
    try:
        return loop.run_until_complete(
            _heal_github_org(org_id, encrypted, stored_org))
    finally:
        loop.close()


def _set_source_state(source: str, enable: bool) -> dict:
    """Switch one source on or off, within the caller's own permission.

    Permission itself is enforced ABOVE this function, at the tool boundary:
    `_enforce_mcp_tool_scope` requires ``graphs:write`` for a tool whose derived
    ``writes`` permission is true (#4122: `writes` comes from the entry's `risk`)
    and denies an unresolvable name (#4170). Nothing here can widen that,
    and nothing here accepts a credential.
    """
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    from tortoise.hosted_api import (
        _INDEX_JOB_OWNERS,
        _INDEX_JOBS,
        _github_credentials,
        _run_docs_indexing,
        _run_indexing,
        _start_index_job,
        _update_onboarding_state,
    )

    spec = _SOURCE_ROSTER[source]
    state = _onboarding_state()
    if "error" in state:
        return state

    if spec["connection"] == "github":
        # #1924: the two GitHub sources share ONE connection, but switching a
        # source off is NOT a disconnect. The dashboard's own off-toggle writes
        # the per-source ENABLE-INTENT flag (`issues_enabled` / `docs_enabled`)
        # and never `github_connected` — a full disconnect would kill the
        # sibling source and force a fresh OAuth round-trip just to hide one
        # source. This tool writes the same key, so it cannot re-introduce the
        # behaviour #1924 removed.
        flag = spec["enable_flag"]
        current_on = _flag_on(state, flag)
        if current_on is None:
            _log_source_change(org_id, source,
                               "enable" if enable else "disable",
                               "refused_state_unavailable")
            return _SafeError({"error": (
                "The team's onboarding state could not be read (graph "
                "unavailable), so nothing was changed.")})
        if not enable:
            if not current_on:
                _log_source_change(org_id, source, "disable", "already_off")
                return {"source": source, "scope": "source",
                        **_source_payload(spec, "already_off")}
            # Ruling B: "the change is attributable" — the ATTEMPT is logged
            # before the write, so a crash inside the write still leaves it on
            # the record (the outcome line follows).
            _log_source_change(org_id, source, "disable", "attempt")
            try:
                _update_onboarding_state(org_id, _echo=False, **{flag: False})
            except Exception:
                # Same shape as the enable/agent-sessions writes: a plane
                # failure must come back as the documented error payload, not
                # as an exception escaping the tool.
                _log.warning("source-management flag write failed",
                             exc_info=True)
                _log_source_change(org_id, source, "disable",
                                   "error_flag_write")
                return _SafeError({"error": (
                    "The source's enable flag could not be written; nothing "
                    "changed. Retry.")})
            _log_source_change(org_id, source, "disable", "ok")
            return {
                "source": source,
                "scope": "source",
                **_source_payload(spec, "disabled"),
                "connection_untouched": True,
                "sibling_untouched": spec["sibling"],
                "note": (
                    "Switched off by recording the per-source enable intent "
                    f"({flag}=false, #1924) — the GitHub CONNECTION and the "
                    f"sibling source ({spec['sibling']}) are untouched, so "
                    "re-enabling needs no re-authorisation. This flag is "
                    "INTENT ONLY today: nothing server-side reads it yet, so an "
                    "in-flight index job is not cancelled. For a real GitHub "
                    "revocation use POST /v1/onboarding/github/disconnect "
                    "(it disconnects BOTH sources)."
                ),
            }
        _log_source_change(org_id, source, "enable", "attempt")
        try:
            encrypted, gh_org = _github_credentials(org_id)
        except Exception:
            # The retired handler named the plane here; an escaping exception
            # left the attempt unlogged and the caller with a bare traceback.
            _log.warning("source-management credential read failed",
                         exc_info=True)
            _log_source_change(org_id, source, "enable",
                               "error_credentials")
            return _SafeError({
                "error": (
                    "Could not read the stored GitHub credential (control "
                    "plane unavailable). NOTHING was changed — retry, or "
                    "re-authorise GitHub from the dashboard "
                    "(`POST /v1/onboarding/github/connect`)."
                )
            })
        if not encrypted:
            _log_source_change(org_id, source, "enable",
                               "refused_not_connected")
            return _SafeError({
                "error": (
                    "GitHub not connected. Authorise it first from the "
                    "dashboard (`POST /v1/onboarding/github/connect`) — this "
                    "tool never accepts credentials."
                )
            })
        # #1845: HEAL before walking, exactly as both REST twins do. The two
        # shapes this repairs — `github_org` missing, and the pre-#1845 connect
        # flow having stored the internal org_id UUID in it — index fine after
        # the heal, and the heal's own docstring is explicit that "a reconnect
        # is NOT required". Reading the stored value straight into the walk
        # instead 404s every repo while the tool answers `enabled`.
        stored_org = gh_org
        try:
            healed = _heal_github_org_sync(org_id, encrypted, stored_org)
        except Exception:
            # The heal is best-effort by contract; an escaping exception must
            # not skip the refusal below and hand the walk a value we never
            # checked.
            _log.warning("github org heal failed", exc_info=True)
            healed = stored_org
        if healed and healed != stored_org:
            _log_source_change(org_id, source, "enable", "healed_github_org")
            gh_org = healed
        if not gh_org or gh_org == org_id:
            # Fail CLOSED on the leftover: an unhealed `None` (or an unhealed
            # pre-#1845 UUID — `_heal_github_org` returns the stored value when
            # its `GET /user` fails) would reach the walk as `f"{org}/{repo}"`
            # over a value that is not a login.
            _log_source_change(org_id, source, "enable",
                               "refused_no_github_org")
            return _SafeError({
                "error": (
                    "GitHub org unknown for this team's stored credential and "
                    "it could not be derived from the stored token. Nothing "
                    "was started. Re-connect GitHub from the dashboard "
                    "(`POST /v1/onboarding/github/connect`)."
                )
            })
        kind = "docs" if source == "github_documents" else "github"
        runner = _run_docs_indexing if kind == "docs" else _run_indexing
        if kind == "github":
            from tortoise.hosted_api import (
                _mcp_prepare_github_index_scope,
                _start_index_job_scoped,
            )
            _scope = _mcp_prepare_github_index_scope(
                org_id, gh_org, None)
            job_id, is_new = _start_index_job_scoped(
                org_id, kind=kind,
                selection=_scope["selection"],
                target_graphs=_scope["target_graphs"],
                routing_snapshot=_scope["routing_map"],
                explicit_graph_id=_scope["explicit_graph_id"])
        else:
            job_id, is_new = _start_index_job(org_id, kind=kind)
        if is_new and not _spawn_index_runner(runner, job_id, org_id, gh_org,
                                             None):
            # Evict the claim we just minted: leaving it makes the ORG's next
            # start (this tool, or POST /v1/index/*) a silent 30-minute no-op.
            _INDEX_JOBS.pop(job_id, None)
            _INDEX_JOB_OWNERS.pop(job_id, None)
            _log_source_change(org_id, source, "enable", "error_spawn")
            return _SafeError({"error": ("The index job could not be started; nothing "
                                         "was left claimed. Retry.")})
        if not current_on:
            try:
                _update_onboarding_state(org_id, _echo=False, **{flag: True})
            except Exception:
                # The walk IS running; saying nothing here would leave a source
                # reported off while it indexes, with no outcome line at all.
                _log.warning("source-management flag write failed",
                             exc_info=True)
                _log_source_change(org_id, source, "enable",
                                   "error_flag_write")
                return _SafeError({
                    "error": (
                        "The index job started but the source's enable flag "
                        "could not be written, so it will still read as "
                        "off. Retry the enable."
                    ),
                    "job_id": job_id,
                    "state": "started" if is_new else "reused",
                })
        _log_source_change(org_id, source, "enable", "ok")
        return {
            "source": source,
            "scope": "source",
            **_source_payload(spec, "enabled"),
            "job_id": job_id,
            # `started: false` read as "nothing is running" when it actually
            # meant "an in-flight job was reused". Say which.
            "state": "started" if is_new else "reused",
        }

    # agent_sessions — the #1927 optional off-switch (ENFORCED, unlike the
    # GitHub intent flags: capture honours `session_recording`).
    current_on = _flag_on(state, "session_recording")
    if current_on is None:
        _log_source_change(org_id, source,
                           "enable" if enable else "disable",
                           "refused_state_unavailable")
        return _SafeError({"error": (
            "The team's onboarding state could not be read (graph "
            "unavailable), so nothing was changed.")})
    # `session_recording` defaults ON (#1927), so `current_on` alone does not say
    # whether a session-recording WRITE has ever landed — `capture_revised` is
    # that marker (both directions write it; there is no separate consent record
    # and none should be invented, SKILL §5). Short-circuiting on `current_on`
    # alone skipped the write on a fresh install, where the default is already
    # on: the SKILL's yes-branch ("both write session_recording +
    # capture_revised") silently became a no-op.
    write_recorded = _state_get(state, "capture_revised") is True
    if enable and current_on and write_recorded:
        _log_source_change(org_id, source, "enable", "already_on")
        return {
            "source": source,
            "scope": "source",
            **_source_payload(spec, "already_on"),
            "note": (
                "Agent session recording is ON (#1927: an optional off-switch, "
                "ToS-covered) and a recording-state write is already on record, "
                "so nothing changed. Use action=\"disable\" to stop it."
            ),
        }
    if not enable and not current_on:
        # Symmetry with the GitHub branch: repeating a switch that is already
        # off does not write (and does not pay the projection round trip).
        _log_source_change(org_id, source, "disable", "already_off")
        return {"source": source, "scope": "source",
                **_source_payload(spec, "already_off")}
    _log_source_change(org_id, source,
                       "enable" if enable else "disable", "attempt")
    try:
        _update_onboarding_state(org_id, _echo=False, session_recording=enable,
                                 capture_revised=True)
    except Exception:
        _log.warning("source-management flag write failed", exc_info=True)
        _log_source_change(org_id, source,
                           "enable" if enable else "disable",
                           "error_flag_write")
        return _SafeError({"error": (
            "The source's recording flag could not be written; nothing "
            "changed. Retry.")})
    _log_source_change(org_id, source,
                       "enable" if enable else "disable", "ok")
    return {"source": source, "scope": "source",
            **_source_payload(spec, "enabled" if enable else "disabled")}


def tortoise_manage_sources(action: str,
                            source: str | None = None) -> dict:
    """One consolidated operation over the team's memory sources (#3540).

    Ruling B: the assistant may configure the system itself, assuming it has
    permission. `action`: list | enable | disable. `source`: github_issues |
    github_documents | agent_sessions (required for enable/disable).

    - list      → every source with its state and its default, one call.
    - enable    → start the source (GitHub: start that source's index job).
    - disable   → switch that ONE source off. GitHub: records the per-source
                  enable intent (`issues_enabled` / `docs_enabled`, #1924) and
                  leaves the shared CONNECTION and the sibling source intact;
                  the payload reports `enforcement: "intent-only"` because
                  nothing server-side honours the flag yet. Agent sessions:
                  the #1927 off-switch.

    This REPLACES `tortoise_onboarding_github_index` and
    `tortoise_onboarding_session_recording`, which are retired (#3883): they
    still resolve and name this call. Retirement hides and redirects the NAME —
    it does not rewrite the call, so those two names still serve their LEGACY
    bodies for this release. With the GitHub flag being intent-only (nothing
    server-side reads it yet) that residual cannot be closed from here; the
    honest statement is that a `disable` records intent and does not cancel an
    index run, whether it arrives through this tool or an old name.
    `tortoise_onboarding_github_connect` was deliberately never folded in — it was
    the OAuth handshake, and credentials must never pass through the model. That
    tool has since left the MCP surface (#4282 Phase 3.2), so the handshake's only
    door is `POST /v1/onboarding/github/connect`.
    """
    # C5 #2114 parity: this writes ORG-level state, so a graph-bound key is
    # rejected rather than allowed to reconfigure the org from inside a graph.
    _reject_graph_bound_mcp_org_surface("manage sources")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})

    act = (action or "").strip().lower()
    if act == "list":
        return _sources_view()
    if act not in ("enable", "disable"):
        # A refusal is an ATTEMPT too (attributability): it is logged, not just
        # returned, so a caller probing for a write path leaves a record.
        _log_source_change(org_id, source or "?", str(action), "refused_action")
        return _SafeError({
                       "error": f"action must be one of list|enable|disable; got {action!r}"
                   })
    if source not in _SOURCE_ROSTER:
        _log_source_change(org_id, str(source), act, "refused_source")
        return _SafeError({
                       "error": (
                           f"source must be one of {sorted(_SOURCE_ROSTER)}; got {source!r}"
                       )
                   })
    return _set_source_state(source, act == "enable")


def tortoise_onboarding_github_connect(org: str | None = None) -> dict:
    """Initiate GitHub OAuth — returns the authorize URL + CSRF state (Q1)."""
    # #2300: initiates org-level GitHub OAuth + stores org CSRF/org state
    # (control-plane) — graph-bound keys rejected (REST twin
    # POST /v1/onboarding/github/connect parity, #2300 closes the REST
    # residual). A per-graph key must never start a ORG-wide OAuth.
    _reject_graph_bound_mcp_org_surface("github connect")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    import secrets  # noqa: I001
    from urllib.parse import urlencode
    import os as _os
    client_id = _os.environ.get("GITHUB_CLIENT_ID")
    if not client_id:
        # Prompt-canonical text (#496/#540): GitHub OAuth is hosted-mode only.
        # In self-host HTTP the env never exists — match the prompt's documented
        # recovery anchor instead of the misleading "OAuth not configured".
        # (hosted_api.py REST endpoints keep the 503 ops signal.)
        return _SafeError({"error": "No team context (HTTP mode required)"})
    state = secrets.token_urlsafe(24)
    # Store CSRF state so the callback can validate it (P2 review fix) —
    # shared across machines when the control plane is armed (#17954).
    import time as _time  # noqa: I001
    from tortoise.hosted_api import _store_github_oauth_state_sync
    _store_github_oauth_state_sync(
        state, {"org_id": org_id, "org": org or org_id,
                "created_at": _time.time()})
    callback = _os.environ.get("GITHUB_CALLBACK_URL",
                               "https://api.premiselabs.co/v1/onboarding/github/callback")
    params = {"client_id": client_id, "redirect_uri": callback,
              "scope": "repo", "state": state}
    auth_url = f"https://github.com/login/oauth/authorize?{urlencode(params)}"
    return {"auth_url": auth_url, "state": state}


def tortoise_onboarding_github_status() -> dict:
    """Return GitHub connection status for this org (Q1 verify)."""
    # #2300: reads org-level GitHub credential state (control-plane) —
    # graph-bound keys rejected (REST twin GET /v1/onboarding/github/status
    # parity, #2300 closes the REST residual).
    _reject_graph_bound_mcp_org_surface("github status")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})
    # Follows the hosted seam (plan Task 6): Supabase orgs row via the
    # service-role control plane in Supabase mode, registry for selfhost.
    from tortoise.hosted_api import _github_credentials
    try:
        enc, org = _github_credentials(org_id)
    except RuntimeError:
        # Fail-closed: a control-plane outage is an ERROR, not "disconnected"
        # — reporting connected=False would make the user think GitHub got
        # disconnected. Name the actual plane (registry vs Supabase) so
        # selfhost operators aren't misled (code-review P2, PR #861).
        from tortoise.supabase_control import is_supabase_enabled
        plane = "Supabase control plane" if is_supabase_enabled() else "registry"
        return _SafeError({"error": f"{plane} unavailable"})
    except Exception:
        return {"connected": False, "org": None, "repos_count": None}
    if not enc:
        return {"connected": False, "org": None, "repos_count": None}
    return {"connected": True, "org": org, "repos_count": None}


# ── Auto-complete onboarding on first real write ────────────────
# When an agent makes its first successful graph write (create_point or
# file_decision), the server records the onboarding steps THAT WRITE IS
# EVIDENCE FOR, then hands the completion decision to the canonical
# fork-aware gate — no agent-side state machine ceremony needed.
#
# #3784: a step edge is a record of something the server OBSERVED. Filing a
# step the write does not evidence records a fact the user never produced,
# and the Setup guide then reports complete for work that did not happen.

def _run_onboarding_auto_complete_sync(org_id: str,
                                       decision_observed: bool) -> None:
    """Execute hosted onboarding step recording + completion check (#16154)."""
    now = _time.time()
    try:
        from tortoise.hosted_api import (
            _emit_onboarding_step_events,
            _get_onboarding_projection,
            _get_onboarding_state,
            _maybe_apply_completion,
            _onboarding_distinct_id,
            _org_proj,
        )
        from tortoise.onboarding.state import (
            write_completed_step as _os_write_step,
        )
        proj = _org_proj(org_id)
        projection = _get_onboarding_projection(org_id)
        prog = projection.get("onboarding_complete")
        if isinstance(prog, bool) and prog:
            _onboarding_state_cache[org_id] = (now, True)
            return  # already complete
        # File ONLY the steps this write observed (#3784). Idempotent FWW
        # edges — a replay is a no-op.
        observed = ["harness-connected", "first-points-filed"]
        if decision_observed:
            observed.append("decide-completed")
        legacy_mirror = bool(
            _get_onboarding_state(org_id).get("onboarding_complete"))
        # #2006 (W11): emit IMMEDIATELY after each creating write, so a later
        # step's failure cannot discard an edge creation this call already
        # observed. Fail-safe (capture never raises, and the helper guards each
        # emit), so this can never block the agent's write.
        for step in observed:
            res = _os_write_step(proj, org_id, step,
                                 status_from_mirror=legacy_mirror)
            if res.get("created"):
                _emit_onboarding_step_events(
                    [step],
                    distinct_id=_onboarding_distinct_id(org_id),
                    org_id=org_id, source="mcp_auto")
        # Server-owned status → the canonical fork-aware gate decides, never
        # this function (monotonic; a no-op if already complete).
        if _maybe_apply_completion(org_id):
            # The helper returned a real TRANSITION to complete — cache the
            # tools/list verdict. An already-complete org never reaches here
            # (the projection short-circuit above cached it), and caching
            # True for an incomplete org would retire the onboarding tools
            # from tools/list — a second false "you're all set".
            _onboarding_state_cache[org_id] = (now, True)
    except Exception:
        # Fail-open: a transient graph/control-plane error must NOT block
        # the agent's write. Next write re-triggers this check.
        return


def _run_queued_onboarding_job(org_id: str, decision_observed: bool,
                               state: dict[str, Any]) -> None:
    """Run one deduplicated onboarding job, coalescing decision observations."""
    try:
        while True:
            _run_onboarding_auto_complete_sync(org_id, decision_observed)
            with _onboarding_jobs_lock:
                if (not decision_observed
                        and state.get("pending_decision")):
                    decision_observed = True
                    state["pending_decision"] = False
                    continue
                if _onboarding_jobs_inflight.get(org_id) is state:
                    _onboarding_jobs_inflight.pop(org_id, None)
                return
    finally:
        with _onboarding_jobs_lock:
            if _onboarding_jobs_inflight.get(org_id) is state:
                _onboarding_jobs_inflight.pop(org_id, None)


def _maybe_onboarding_auto_complete(*,
                                    decision_observed: bool = False) -> None:
    """After a successful agent write, record the onboarding facts that
    write is itself evidence for, then let the canonical gate decide
    completion. Idempotent: steps are FWW edges, replay is a no-op.

    Observed steps (#3784) — the step's own label is the claim, so the
    server may file it only on the event the label describes:
    - ``harness-connected`` + ``first-points-filed``: a successful agent
      tool call IS the observation for both — the harness reached the
      server, and the two triggering tools file points (label: "Seed your
      first memory").
    - ``decide-completed`` (label: "Make your first decision"): filed ONLY
      when the caller observed a decision-shaped write —
      ``tortoise_file_decision`` / ``tortoise_write_question`` succeeded,
      ``tortoise_create_point`` / ``tortoise_create_entity(type="point")``
      PERSISTED a pointKind in ``DECISION_SHAPED_POINT_KINDS`` (``decision``
      or ``option``), or ``tortoise_create_entity(type="event")`` PERSISTED an
      eventKind matching ``DECISION_SHAPED_EVENT_KINDS`` (``decision`` or
      ``core:decision``, #15763). Ordinary events (meeting, deployment, etc.),
      plain ``statement`` points, and ``criterion``/``evidence`` alone observe
      no decision (a reason is not a decision).
    - ``catalog-presented`` (label: "Review the catalog"): NEVER inferred
      from a write. Its presentation is observed by the agent catalog
      checkpoint (``hosted_api._CHECKPOINT_STEPS``), or asserted by an
      external caller through ``PATCH /v1/onboarding/state``
      (``catalog_presented``). The dashboard used to render-mark it on a
      build-fork pick, but that writer is deleted; the id stays an accepted,
      OPTIONAL record either way. #3913 (owner ruling 2026-09-20): it is NO
      LONGER a build-gate requirement — the build fork completes on the two
      observed acts above — so it is never a completion input.

    Status is SERVER-OWNED and fork-aware: completion is delegated to
    ``hosted_api._maybe_apply_completion`` (the canonical
    ``state.completion_gate_satisfied`` eval, honouring fork=None→self,
    compact-first and fork_unsure_at), so this function can never flip an
    org to complete while a required step is missing.

    ``decision_observed`` is keyword-only and defaults to False: a caller
    that forgets to declare its observation fails CLOSED (claims no
    decision), never open.

    Caches the ``tools/list`` verdict ``True`` only when ``_maybe_apply_completion``
    reports a real transition to complete; that helper pops the entry itself,
    so a completion is visible immediately.

    Only fires in HTTP (hosted) mode with a real org_id — stdio is a no-op;
    the SELFHOST placeholder org is delegated to the self-hosted twin
    (``onboarding/selfhost.py`` — graph-only, no Supabase, #2007 W12)."""
    from tortoise.mcp_auth import SELFHOST_ORG_ID, _current_org_id
    org_id = _current_org_id.get()
    if not org_id:
        return  # stdio/operator: no onboarding state
    if org_id == SELFHOST_ORG_ID:
        # #2007 (W12): the self-hosted observation lane. Same rule (#3784),
        # no control plane: a successful agent write observes
        # harness-connected + first-points-filed, a decision-shaped write
        # additionally observes decide-completed, and the canonical
        # fork-aware gate decides completion (monotonic). Fail-open.
        from tortoise.onboarding import selfhost as _sh
        _sh.observe_selfhost_write(decision_observed=decision_observed)
        return
    # Fast check: if the 60s cache says complete, skip.
    now = _time.time()
    cached = _onboarding_state_cache.get(org_id)
    if cached is not None and now - cached[0] < _ONBOARDING_STATE_TTL and cached[1]:
        return  # already known complete
    _o0 = _time.perf_counter()
    if _mcp_post_write_offload_active(org_id):
        # #16154: post-commit onboarding is advisory bookkeeping — offload it
        # on hosted HTTP MCP (matching metering/abuse in #16700) so a slow
        # control plane never pushes an already-committed write past the 10s
        # transport wait bound. Coalesce concurrent writes per tenant onto one
        # in-flight job so a burst cannot queue duplicates ahead of metering
        # increments. If the bounded lane REFUSES the submission, fall through
        # to the inline path instead of dropping the observed onboarding facts
        # while the stage metric claims they were queued.
        with _onboarding_jobs_lock:
            state = _onboarding_jobs_inflight.get(org_id)
            if state is not None:
                if decision_observed:
                    state["pending_decision"] = True
                deduped = True
            else:
                state = {"pending_decision": False}
                _onboarding_jobs_inflight[org_id] = state
                deduped = False
        if deduped:
            # ⚠️ This sample enters the same `onboarding` stage reservoir the
            # p50/p95 are computed from (monitoring._WRITE_STAGES[stage]["samples"],
            # cap _WRITE_STAGE_SAMPLE_CAP), so a
            # write burst drags the published onboarding p50 toward zero. Kept
            # deliberately: `record_write_stage` only counts
            # error/refused/timeout as errors, so the label is metrics-only and
            # removing the sample would hide how often coalescing fires.
            monitoring.record_write_stage(
                "onboarding", _time.perf_counter() - _o0,
                op="onboarding_auto_complete", outcome="deduped")
            return
        _submitted = monitoring.submit_control_plane_best_effort(
            lambda: _run_queued_onboarding_job(
                org_id, decision_observed, state),
            pool="metering",
            op="mcp.onboarding_auto_complete",
        )
        if _submitted:
            monitoring.record_write_stage(
                "onboarding", _time.perf_counter() - _o0,
                op="onboarding_auto_complete", outcome="queued")
            return
        with _onboarding_jobs_lock:
            if _onboarding_jobs_inflight.get(org_id) is state:
                _onboarding_jobs_inflight.pop(org_id, None)
            decision_observed = (
                decision_observed or bool(state.get("pending_decision")))
            state["pending_decision"] = False
    _outcome = "ok"
    try:
        _run_onboarding_auto_complete_sync(org_id, decision_observed)
    except BaseException:
        _outcome = "error"
        raise
    finally:
        monitoring.record_write_stage(
            "onboarding", _time.perf_counter() - _o0,
            op="onboarding_auto_complete", outcome=_outcome)


# ── #1727 Slice 2 (Task 13): tortoise_session_capture — the T3 filing tool ──
# Claude Web (and every harness with an MCP surface) files sessions through
# this tool. It calls the SAME capture pipeline as POST /v1/sessions
# (hosted_api._capture_session_impl) so the two surfaces can never drift on
# gate order: boundary 422 → admission 429 (#3060) / in-flight 409 (#3129)
# → session_recording opt-out 409 → turn cap 400 → empty 422 → quota 402
# → ingest_rate_limited 429 (#4051 §3.1 — the per-org window, NOT the
# admission 429 above); the tool docstring below carries the list through the
# 402 and NOT the 429 (see below), including the inner extractor-provider 503
# that can follow them.
# ⛔ The 429 note lives HERE and NOT in the tool docstring: the docstring is a
# `co_consts` member, so prose there moves `_code_digest` and reds the required
# `surface-guard` job (measured at head c0cb695152 — served_from
# `bd6dbf27d57b404c` → `d93e6d0ba135d51f`, rc=1, reversed to rc=0 by keeping
# this note here). A description change is a FROZEN-SURFACE change and needs
# Daniel's approval (#4282); a comment carries the same information to the same
# reader at no surface cost.
# A missing provider key is NOT a gate (#3892): the capture
# is STORED and only the LLM extraction is skipped, reported as
# `extraction_mode: "no-provider"`. Stdio/self-host returns an honest "requires
# hosted mode" error —
# there is deliberately NO local fallback that bypasses the capture pipeline
# (a prompt-injection exfiltration surface must not exist).
#
# ⛔ THE LAST-ERROR EXEMPTION IS EVERY 429, and the tool docstring below still
# names only the #3060 capacity one — kept that way on purpose, because a
# docstring edit is a FROZEN-SURFACE change (see the note above). The predicate
# it describes reads `if (status >= 400 and status != 429 and not
# _is_capture_in_flight_refusal(detail))` — modelled on `hosted_api.py`'s REST
# wrapper, which carries the same `!= 429` and the same shared predicate — so
# since #4051 §3.1 the per-org ingest throttle (#11214) is a THIRD exempt
# class: a transient server condition that must not paint a harness failure on
# the dashboard. ⛔ The in-flight 409 arm is `_is_capture_in_flight_refusal`
# (#14700), NOT the old `detail != _CAPTURE_SESSION_IN_FLIGHT_DETAIL` equality
# this comment used to quote: after the raise site was typed, an equality
# compare would have stopped matching it. Recorded here as a comment rather
# than in the docstring, for the reason above.


def tortoise_session_capture(conversation: list[dict],
                             harness: str | None = None,
                             session_id: str | None = None,
                             machine_id: str | None = None,
                             model: str | None = None) -> dict:
    """File an agent session into the graph (T3 workflows prompt surface).

    Server-enforced gates: 403 (missing client-carried consent assertion,
    #8547 — the caller supplies ``conversation=``, so the client host's
    explicit consent must arrive in the request's ``X-Tortoise-Capture``
    header; the connection alone is not consent) -> boundary 422
    (invalid harness/shape — SessionRequest construction below) -> 429
    (capture capacity saturated) / 409 (duplicate
    in-flight capture of the same session_id — both raised by the admission
    reservation at ``_reserve_capture_slot`` below, #3060/#3129) -> 409
    (recording off) -> 400 (turn cap) -> 422 (empty/blank transcript) -> 402
    (quota). The pre-#3892 "503 (no provider)" entry in that list is removed:
    a MISSING provider key is no longer a gate — since #3892 (owner ruling)
    the capture is STORED and only the LLM extraction is skipped (receipt mode
    "no-provider"). A provider refusal can still surface as a 503 from INSIDE
    extraction — after the gates above, with the turns already stored — when
    the configured provider selection cannot be satisfied (#1468/#1530); it is
    not part of the pre-write gate order above. Returns the
    capture result (a memory_write_v1 envelope, #2104) on success, or an
    honest error dict on failure. Per-harness last-error bookkeeping (same on
    the REST path): the key is SET on a non-2xx EXCEPT the #3060 capacity 429
    and the #3129 in-flight 409 (both server conditions), and is not written
    for the payload-boundary 422 above, which returns before the capture
    pipeline just as REST's Pydantic 422 does; on 2xx the shared pipeline
    clears the key for a fully processed capture and SETS it when extraction
    was attempted but did not complete (#3520).
    """
    from tortoise.mcp_auth import (  # noqa: I001
        SELFHOST_ORG_ID,
        _current_org_id,
        _current_org_limits,
        _current_graph_id,
        _current_graph_namespace,
        _current_scopes,
        _current_legacy_full_access,
    )
    from tortoise.sdk import _current_actor_user_id  # #2600
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        # stdio / self-host HTTP: no hosted state plane, no receipts — the
        # honest error (matching the onboarding-tool precedent), never a
        # local fallback that bypasses the server-enforced capture gates.
        return _SafeError({"error": "session capture requires hosted mode — the "
                                     "tortoise_session_capture tool files to Tortoise "
                                     "Cloud (server-enforced recording + receipts); "
                                     "self-hosted stdio capture is not available."})
    # #8547: the caller supplies ``conversation=``, and this tool executes on
    # the server where the client host's TORTOISE_CAPTURE is unreadable. A
    # prompt-injected or confused agent must not be able to file arbitrary
    # content the user never agreed to send, so consent travels as the
    # client-config-set header bound by the MCP middleware; absent/falsy is
    # DECLINED (fail closed).
    from tortoise.capture_consent import mcp_capture_declined_reason
    _consent_declined = mcp_capture_declined_reason()
    if _consent_declined is not None:
        return _SafeError({"error": _consent_declined,
                           "code": "capture_consent_required",
                           "status": 403})
    from tortoise.session_attribution import (
        derive_machine_id,
        sanitize_attribution_field,
    )
    # #2681: derive-only fallback when caller does not supply.
    if machine_id is None:
        machine_id = derive_machine_id()
    if machine_id is not None:
        machine_id = sanitize_attribution_field(machine_id, max_length=256)
    if model is not None:
        model = sanitize_attribution_field(model, max_length=128)

    from tortoise.hosted_api import (
        _CAPTURE_HARNESS_UNAVAILABLE,
        _CAPTURE_MARKER_EXECUTOR,
        SessionRequest,
        _capture_abandoned_marker,
        _capture_lane,
        _capture_refusal_elapsed_ms,
        _capture_session_impl,
        _capture_session_key,
        _count_capacity_refusal,
        _is_capture_capacity_refusal,
        _is_capture_in_flight_refusal,
        _observed_capture_harness,
        _record_capture_last_error_sync_bounded,
        _reserve_capture_slot,
        _stamp_capture_refusal_clock,
        _stored_session_harness,
        _submit_off_loop,
    )
    from tortoise.hosted_api import (
        HTTPException as _HTTPException,
    )
    limits = _current_org_limits.get() or {}
    org = {"org_id": org_id, "tier": limits.get("tier", "free"),
            "key_id": None}
    # #17317: carry the effective policy (credential ∩ project headers) into
    # the synthetic org so the capture pipeline's scope/target checks enforce
    # the same grant the MCP gate saw.
    org["_effective_policy"] = _mcp_auth.current_effective_policy()
    _default_gid = _mcp_auth._current_default_graph_id.get()
    if _default_gid:
        org["default_graph_id"] = _default_gid
    # #2600: carry the resolved human actor (set by OrgResolutionMiddleware)
    # into the impl's org dict so the Session MERGE + _data_sdk ContextVar
    # set see it — never depend on the asyncio.run context bridge.
    org["actor_user_id"] = _current_actor_user_id.get()
    # C6 #2115 (D-C6-4): a graph-bound key's capture must land in ITS graph
    # — carry the resolution ContextVars into the impl's org dict so
    # _data_sdk routes there (and the per-graph recording gate reads the
    # key's override). Session/OAuth/org-wide resolutions have empty
    # context → no graph fields → default graph (unchanged).
    _gid = _current_graph_id.get()
    if _gid:
        org["graph_id"] = _gid
        org["graph_namespace"] = _current_graph_namespace.get()
        org["scopes"] = _current_scopes.get() or []
        org["legacy_full_access"] = bool(_current_legacy_full_access.get())
    if limits.get("max_points") is not None:
        org["max_points"] = int(limits["max_points"])
    # #4010: carry the resolved sessions limit through the SAME bridge, but
    # ONLY when it is actually present. `_check_org_limit(org, "sessions")`
    # treats an EXPLICIT None as unlimited and a MISSING key as fail-closed
    # (#310 GAP-B) — so a presence guard is required, not `.get()`: the bridge
    # must not synthesize a key the resolver never produced (that would be the
    # same silent leniency the `enforce_org_limit` fallback removal exists to
    # kill, and it would make MCP capture succeed where REST 500s).
    if "max_sessions" in limits:
        org["max_sessions"] = limits["max_sessions"]
    # #9567 D11/D12: the ruled-dimension keys ride the SAME bridge, and its
    # import is guarded — see `_carry_capture_allowance_keys` for why a capture
    # whose gate cannot be loaded is REFUSED rather than served, and why the
    # import fault is never interpolated into the agent-visible text.
    _allowance_refusal = _carry_capture_allowance_keys(org, limits, org_id)
    if _allowance_refusal is not None:
        return _SafeError(_allowance_refusal)
    try:
        body = SessionRequest(conversation=conversation, harness=harness,
                              session_id=session_id,
                              machine_id=machine_id, model=model)
    except Exception as e:
        # Pydantic 422-equivalent (invalid harness / conversation shape).
        return _SafeError({"error": f"invalid capture payload: {e}", "status": 422})
    # #17817 (AT3): hoisted before the admission reservation so the refusal
    # clock stamped inside `_capture_session_impl` is readable on EVERY refusal
    # arm, including a capacity/session refusal raised by the reservation itself.
    _state: dict = {}
    try:
        import asyncio
        # #3060: the SAME admission reservation as the REST endpoint. This
        # surface shares `_CAPTURE_EXECUTOR`, so without reserving here the cap
        # would not bind MCP captures at all — they would queue unboundedly
        # behind a stalled pool, the exact failure mode the cap closes
        # (reviewer measurement: cap=2, 4 concurrent extractions). #3129:
        # the session_id goes with it, so a duplicate in-flight capture of the
        # same session is refused on this surface too (scoped to this tenant).
        slot = _reserve_capture_slot(_capture_session_key(org, session_id))
        # #3129: parity with the REST endpoint — a cancellation between the
        # attempt starting and its outcome being recorded would leave the
        # Session at `capture_ok=NULL`, which the replay rule reads as
        # "presumed captured" (see hosted_api._capture_abandoned_marker).
        try:
            return asyncio.run(_capture_session_impl(body, None, org,
                                                     slot=slot,
                                                     state=_state))
        except asyncio.CancelledError:
            # #3129: DEFENSIVE — parity with the REST endpoint, but not
            # reachable under the current dispatch: this tool is a SYNC
            # FastMCP callable, and fastmcp runs sync callables via
            # `anyio.to_thread.run_sync` with the default
            # `abandon_on_cancel=False`, so the inner `asyncio.run` loop is
            # never cancelled and no CancelledError reaches here (cycle-4
            # review). Kept because the cost is nil and a future async tool or
            # a cancellation-capable dispatcher would need it — see the
            # residual sentinel issue for real MCP abandonment coverage.
            _attempt = _state.get("attempt")
            if _attempt is not None:
                # #14280: the attempt's completion boundary sequences pending
                # status writes before cleanup and holds the session key.
                _attempt.mark_cancelled()
                _attempt.finish_inline()
            elif _state.get("attempted") and not _state.get("finalized"):
                # Off-loop, key held until it lands (see the REST endpoint and
                # hosted_api._CaptureSlot.hold_until).
                try:
                    slot.hold_until(_submit_off_loop(
                        _CAPTURE_MARKER_EXECUTOR, _capture_abandoned_marker,
                        _state.get("proj"), session_id,
                        _state.get("lane") or _capture_lane()))
                except Exception:  # pragma: no cover - pool shut down
                    _log.exception("abandoned-capture marker submit failed")
            raise
        finally:
            slot.release()
    except (_ep.EPWriteQuarantinedError, _ep.EPWriteDeniedError) as exc:
        return _mcp_write_refusal(exc)
    except _HTTPException as e:
        # ⛔ #16026 — THE SPLIT IS THE FIX. A `HTTPException` is a refusal WE
        # raised, so its status and detail are ours, and only its 402 is a quota
        # refusal. The `except Exception` arm below used to read `.status_code`
        # off ANY exception, so an upstream provider's own 402 (DeepSeek
        # "Payment Required", an OpenRouter-style balance refusal surfaced as
        # `httpx.HTTPError(status_code=402)`) was reported to the customer as
        # THEIR quota exhaustion (`ERR_QUOTA`) — a false billing statement with no
        # action behind it. Foreign exceptions are no longer classifiable.
        status = e.status_code
        detail = e.detail
        # ⛔ THE ANSWER IS WHAT COUNTS (#14707 review P2). `_reserve_capture_slot`
        # raises this 429 and this surface ANSWERS it as an error, so the refusal
        # is real here and is recorded here. The REST door does the same when it
        # ANSWERS a capacity refusal (its `capture_session` counts before
        # re-raising the 429); the converted arm (the #14342 intake's `202`)
        # does not, which is the whole point of moving the count out of the gate.
        if _is_capture_capacity_refusal(e):
            _count_capacity_refusal()
        # #3060: the capacity 429 is a SERVER condition, not an org capture
        # failure — never paint it on the dashboard (REST does the same).
        # #3129: likewise the in-flight 409.
        if (status >= 400 and status != 429
                and not _is_capture_in_flight_refusal(detail)):
            # #4898: attribute the failure to the SESSION's stored harness, NOT
            # the caller's raw ``harness`` argument — the SAME resolution the
            # REST capture applies to both per-harness keys
            # (``_observed_capture_harness``: stored or claimed,
            # first-writer-wins; #3681 / #3700). Without it, a failed
            # re-capture of an existing ``session_id`` whose stored harness
            # differs writes the error under the CALLER's declaration and the
            # dashboard paints the failure on another harness's row — the
            # relabel class #3681 closed for the receipt key, one key down.
            # ``_stored_session_harness`` returns None for a session with no
            # stored harness (the fresh-session rule: the claim only ever
            # introduces a harness the server has not stamped) and
            # `_CAPTURE_HARNESS_UNAVAILABLE` when the bounded lookup could not
            # answer — on that sentinel the write is SKIPPED, never attributed
            # to the caller's claim (#17882 review P1).
            #
            # ⛔ THE RAW `detail`, NEVER `str(detail)` (#12992 review P1). The
            # helper stringifies a TYPED detail to its message
            # (`hosted_api._record_capture_last_error`); pre-stringifying here
            # defeated that branch, so a PLAIN dict detail — the 403 scope /
            # graph-scoped-team refusals, the 503's `{error_code, message}`
            # `_capture_control_plane_unavailable` — was written to the
            # dashboard sub-line as a PYTHON REPR while the SAME refusal through
            # REST (which passes `e.detail` untouched) painted the sentence. One
            # detail, two renderings, and the org-visible one was the
            # unreadable one.
            #
            # ⚠️ THE 402 IS THE COUNTER-EXAMPLE HERE, not an instance (#12992
            # review P2): `quota_refusal_payload` returns a
            # `quota.RefusalPayload` — a `dict` SUBCLASS whose own `__str__`
            # returns `message` (#4614; `tortoise/quota.py:420-436` is the class
            # and its `__str__`) — so `str(detail)` already painted that one. The repr this
            # line fixes is the plain-dict arms above.
            # #17817 (AT3): the stored-harness lookup is BOUNDED and off the
            # loop's default executor (see hosted_api._stored_session_harness),
            # so this `asyncio.run` teardown cannot block on it — and the
            # last-error write is the SYNC bounded twin, so one slow onboarding
            # CAS cannot hold the refusal past its bookkeeping budget.
            # #17882 review P1: the refusal clock starts HERE, before the
            # bookkeeping below, so the shared 0.5 s deadline covers it and the
            # logged elapsed_ms includes the tail (the REST arm stamps at the
            # same point).
            _stamp_capture_refusal_clock(_state, e)
            with contextlib.suppress(Exception):
                _stored_harness = asyncio.run(
                    _stored_session_harness(
                        org, session_id, refusal_state=_state))
                if _stored_harness is not _CAPTURE_HARNESS_UNAVAILABLE:
                    # #17882 review P1: an unavailable lookup fails CLOSED —
                    # never attribute the failure to the caller's claim.
                    _record_capture_last_error_sync_bounded(
                        org_id,
                        _observed_capture_harness(
                            org, harness, _stored_harness),
                        detail, refusal_state=_state)
        # #17882 review P2: the refusal's own clock, on EVERY refusal arm — the
        # capacity 429 and in-flight 409 included (they carry the Outcome B
        # clock too), and stamped HERE when nothing inside
        # `_capture_session_impl` did: a refusal raised by the admission
        # reservation itself never enters that function.
        _stamp_capture_refusal_clock(_state, e)
        _refusal_ms = _capture_refusal_elapsed_ms(_state)
        if _refusal_ms is not None:
            _log.info(
                "capture_refusal_bookkeeping status=%s elapsed_ms=%.1f",
                status, _refusal_ms)
        # #3665: a 402 from the shared capture impl is ALWAYS a quota refusal
        # — the points-estimate gate, the cohort cost cap, or the
        # ``_check_org_limit(org, "sessions")`` limit — so carry the shared
        # ERR_QUOTA code rather than making the caller interpret a bare status.
        # One mapping site covers every 402 this impl can raise, so REST and
        # MCP cannot drift on the class of a refusal.
        #
        # ⛔ THE DETAIL IS RENDERED BY `_render_detail`, NEVER BY `str()` (#11231).
        # A dict's `str()` is a Python repr — `"{'code': 'capture_capacity_saturated',
        # 'message': '…', …}"` — which an agent's parser cannot read, and it buries
        # the sentence the refusal was worded as (#12992 review P2 measured the
        # repr). The renderer also covers the shapes that have no `message` at all
        # (a NEW dict detail), which `detail.get("message") or detail` did not: that
        # fell through to the same repr.
        #
        # ⛔ AND THE REFUSAL'S TYPED FACTS TRAVEL WITH IT (#11231). REST publishes
        # `detail.code` / `detail.retry_after` so a client branches on the class and
        # waits the advertised delay; this surface published neither, so the same
        # refusal told a REST caller what to do and left an MCP agent with the words
        # "retry shortly" and no number — a third part it could not act on (#10183).
        # `_detail_envelope` now publishes them beside `error`.
        #
        # ⛔ WHY THE CLASS IS `error_code` AND NOT `code` — the vocabulary, settled
        # in #12992's review and unchanged here. `code` on this surface is the NUMERIC
        # JSON-RPC vocabulary (`ERR_QUOTA = -32006` below), and the door's class is a
        # STRING (`capture_capacity_saturated`, `ingest_rate_limited`); putting the
        # string in `code` would silently change one of the two meanings. `error_code`
        # is the house's existing field for a string class (the 503's
        # `{error_code, message}`, `selfhost_api`), so the two vocabularies stay
        # separate and a caller branches on `error_code` + `retry_after`.
        out = _SafeError(_detail_envelope(status, detail))
        if status == 402:
            out["code"] = ERR_QUOTA
        return out
    except Exception as e:
        # #16026: an UNEXPECTED exception is not one of our refusals — it is a
        # server-side fault, and its text names our plumbing. Fail closed with a
        # ref; the raw text (and traceback) go to the log/Sentry beside it. The
        # dashboard sub-line gets the same ref, never the provider's words.
        from tortoise.hosted_errors import record_hosted_fault

        ref = record_hosted_fault(
            surface="mcp_session_capture", raw=e, org_id=org_id,
            session_id=session_id, exc_info=True)
        # #17882 review P1: stamp before the bookkeeping, as in the refusal arm.
        _stamp_capture_refusal_clock(_state, e)
        with contextlib.suppress(Exception):
            _stored_harness = asyncio.run(
                _stored_session_harness(
                    org, session_id, refusal_state=_state))
            if _stored_harness is not _CAPTURE_HARNESS_UNAVAILABLE:
                _record_capture_last_error_sync_bounded(
                    org_id,
                    _observed_capture_harness(
                        org, harness, _stored_harness),
                    f"internal capture error ({ref}) — quote this reference if "
                    f"you report this", refusal_state=_state)
        _stamp_capture_refusal_clock(_state, e)
        _refusal_ms = _capture_refusal_elapsed_ms(_state)
        if _refusal_ms is not None:
            _log.info(
                "capture_refusal_bookkeeping status=500 elapsed_ms=%.1f",
                _refusal_ms)
        return _SafeError({
            "error": ("The capture could not be completed on the server "
                      f"({ref}). Retry it — if this continues, quote the "
                      "reference when you report it."),
            "status": 500,
            "error_ref": ref,
        })


def tortoise_graph_set_recording(recording: bool | None,
                                 graph_id: str | None = None) -> dict:
    """Set or clear a graph's session-recording override (#2302) — the MCP
    twin of PATCH /v1/graphs/{graph_id} (recording), sharing the SAME
    hosted_api core (``_apply_graph_recording_override``) so the two
    surfaces can never drift on permission, semantics, or storage.

    recording: true|false sets the per-graph override; null removes it
    (inherit the org default — a null never flips an org ON, #1927
    default-ON preserved). Requires hosted mode + the same management
    permission as the REST PATCH: a team:manage-scoped key (or the legacy
    full-access class) — graph data scopes alone are NOT enough. A
    graph-bound owner-minted manager key may set ANY graph in the org
    (explicit graph_id), incl. the DEFAULT graph ('default').

    graph_id: the graph to change; when omitted, the calling key's OWN
    bound graph is the target (the override the capture 409 gate reads),
    else the org DEFAULT graph ('default').

    The capture 409 ("Session recording is disabled for this graph")
    routes agents here — call this tool to turn recording back on, then
    retry the capture. Returns {graph_id, recording}; errors return
    {error, status} (403 missing scope, 404 unknown graph, 422 bad body).
    """
    from tortoise.mcp_auth import (
        SELFHOST_ORG_ID,
        _current_graph_id,
        _current_legacy_full_access,
        _current_org_id,
        _current_scopes,
    )
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        # stdio / self-host HTTP: the per-graph override is control-plane
        # state with no local registry row to write — honest error, never a
        # silent local no-op (capture-tool parity).
        return _SafeError({"error": "graph recording is a hosted control-plane "
                                      "setting — requires hosted mode"})
    gid = graph_id or (_current_graph_id.get() or "default")
    # Permission gate mirrors the REST PATCH key branch: team:manage (or
    # the legacy full-access class). Graph data scopes alone 403.
    scopes = _current_scopes.get()
    legacy = bool(_current_legacy_full_access.get())
    if not (legacy or scopes is None or "team:manage" in (scopes or [])):
        return _SafeError({"error": "Missing team:manage scope — per-graph recording "
                                      "is a team-management setting (mirror of "
                                      "PATCH /v1/graphs/{graph_id})", "status": 403})
    # #17317 audit: an asymmetric / project-narrowed / graph-bound credential
    # must not flip recording on a graph outside its write grant via this
    # own-selector tool. The legacy graph-bound manager keeps its documented
    # default-graph recovery exception (C6 #2302) but not sibling custom graphs.
    _policy = _mcp_auth.current_effective_policy()
    _cred_policy = _mcp_auth.current_credential_policy()
    _bound_id = _mcp_auth._current_cred_bound_graph_id.get()
    _is_asym = _mcp_auth._current_read_scope_asymmetric.get()
    if _is_asym or _policy != _cred_policy or _bound_id:
        from tortoise.key_permissions import can_write_graph
        _target_real = gid
        if gid == "default" or not (isinstance(gid, str) and gid.startswith("g_")):
            try:
                _rows = _mcp_auth.reachable_graph_rows(org_id)
            except Exception:
                _rows = []
            if gid == "default":
                _drow = next((r for r in _rows
                              if (r.get("kind") or "") == "default"), None)
                _target_real = (_mcp_auth._row_real_id(_drow) if _drow else None) \
                    or _mcp_auth._current_default_graph_id.get()
            else:
                _row = next((r for r in _rows
                             if r.get("graph_id") == gid
                             or r.get("stable_id") == gid), None)
                _target_real = _mcp_auth._row_real_id(_row) if _row else gid
        _allowed = can_write_graph(_policy, _target_real)
        if (not _allowed and gid == "default" and not _is_asym
                and _policy == _cred_policy
                and not _mcp_auth._current_project_narrowed.get()
                and _bound_id and "team:manage" in set(scopes or [])
                and "graphs:write" in set(scopes or [])):
            _allowed = True
        if not _allowed:
            return _SafeError({
                "error": ("This credential cannot change recording for that "
                          "graph — it is outside the key's write grant."),
                "status": 403})
    from tortoise.hosted_api import (
        GraphRecordingPatch,
        _apply_graph_recording_override,
    )
    from tortoise.hosted_api import (
        HTTPException as _HTTPException,
    )
    key_ctx = {
        "org_id": org_id,
        "key_id": "mcp",
        "scopes": list(scopes) if scopes is not None else None,
        "legacy_full_access": legacy,
        "session_user_id": None,
    }
    try:
        # Strict bool/null (no truthy-string coercion) — REST body parity.
        body = GraphRecordingPatch(recording=recording)
    except Exception as e:
        return _SafeError({"error": f"recording must be true, false or null ({e})",
                           "status": 422})
    try:
        import asyncio
        return asyncio.run(
            _apply_graph_recording_override(gid, body, org_id, key_ctx))
    except _HTTPException as e:
        # #16026: split from the catch-all below for the same reason as the
        # capture tool — a refusal WE raised keeps its status/detail; a foreign
        # exception carries neither and must not be classified by
        # `.status_code` off an arbitrary object.
        #
        # ⛔ RENDERED, NOT `str()` (#11231): a dict detail stringified to a Python
        # repr on an agent surface, and the typed facts (the class, the wait) were
        # dropped. One renderer for every `detail` this module surfaces.
        return _SafeError(_detail_envelope(e.status_code, e.detail))
    except Exception as e:
        # #16026: fail closed. The raw text is a control-plane/graph message.
        from tortoise.hosted_errors import record_hosted_fault

        ref = record_hosted_fault(
            surface="mcp_graph_set_recording", raw=e, org_id=org_id,
            exc_info=True)
        return _SafeError({
            "error": ("The recording setting could not be changed on the "
                      f"server ({ref}). Retry it — if this continues, quote "
                      "the reference when you report it."),
            "status": 500,
            "error_ref": ref,
        })


def _sanitize_hosted_ingest_result(result):
    """#16026: a hosted ``tortoise_ingest_knowledge`` result, customer-safe.

    The SDK's ingest receipt is written for SELF-HOSTERS: when no extractor
    provider is configured it says so by name ("set an extractor provider
    key"), which is a server-side deployment task — a hosted tenant cannot
    perform it, so the instruction is both useless and an internals disclosure.
    The same applies to any warning an underlying write appended in
    ``TypeName: …`` shape.

    Returns the result UNCHANGED when it is not a plain dict success payload:
    ``_SafeError`` must keep its identity (the onboarding observer gates on
    ``isinstance``, #3926), and a non-dict is not ours to rewrite.
    """
    if not _is_hosted_mcp() or isinstance(result, _SafeError):
        return result
    if not isinstance(result, dict):
        return result
    warnings = result.get("warnings")
    if not isinstance(warnings, list) or not warnings:
        return result
    from tortoise.hosted_errors import (
        has_internal_error_markers,
        record_hosted_fault,
    )

    org_id = _current_org_id.get()
    safe_warnings: list[str] = []
    changed = False
    seen: set[str] = set()
    for raw in warnings:
        text = str(raw)
        if text == _INGEST_NO_EXTRACTOR_WARNING:
            ref = record_hosted_fault(
                surface="mcp_ingest_no_extractor", raw=text, org_id=org_id,
                level="warning")
            keep = ("The document was registered, but its claims could not be "
                    f"extracted ({ref}) — extraction is not available for this "
                    "team right now. Your document is searchable. Quote the "
                    "reference if you report this.")
            changed = True
        elif has_internal_error_markers(text):
            ref = record_hosted_fault(
                surface="mcp_ingest_warning", raw=text, org_id=org_id,
                level="warning")
            keep = ("Part of this ingest did not complete "
                    f"({ref}). Quote the reference if you report this.")
            changed = True
        else:
            keep = text
        if keep not in seen:
            seen.add(keep)
            safe_warnings.append(keep)
    if not changed:
        return result
    out = dict(result)
    out["warnings"] = safe_warnings
    return out


def tortoise_onboarding_github_index(org: str, repo: str | None = None) -> dict:
    """Start background GitHub indexing of an org's issues/PRs (Q2).

    Returns {job_id, status} — poll via the REST endpoint or check
    onboarding state for github_indexed.
    """
    # C5 #2114 (re-review 3): indexes into the DEFAULT graph — graph-bound
    # keys rejected (REST twin index_github parity).
    _reject_graph_bound_mcp_org_surface("github index")
    org_id = _current_org_id.get()
    if org_id is None:
        return _SafeError({"error": "No team context (HTTP mode required)"})

    from tortoise.hosted_api import (
        _github_token_enc,
        _mcp_prepare_github_index_scope,
        _run_indexing,
        _start_index_job_scoped,
        _validate_repo_scope,
    )
    try:
        encrypted = _github_token_enc(org_id)
    except Exception:
        # Name the actual plane (registry vs Supabase) so selfhost operators
        # aren't misled (code-review P2, PR #861).
        from tortoise.supabase_control import is_supabase_enabled
        plane = "Supabase control plane" if is_supabase_enabled() else "registry"
        return _SafeError({"error": f"{plane} unavailable"})
    if not encrypted:
        return _SafeError({"error": "GitHub not connected. Authorise it from the dashboard (`POST /v1/onboarding/github/connect`) first."})
    # #1725 + P1-1 (PR #1792): single-flight — an in-flight started job for
    # the org is reused AND the run is spawned ONLY when the job was
    # freshly minted (never two concurrent walks on one job).
    _repos = _validate_repo_scope([repo] if repo else None)
    _scope = _mcp_prepare_github_index_scope(org_id, org, _repos)
    job_id, is_new = _start_index_job_scoped(
        org_id, selection=_scope["selection"],
        target_graphs=_scope["target_graphs"],
        routing_snapshot=_scope["routing_map"],
        explicit_graph_id=_scope["explicit_graph_id"])
    if is_new and not _spawn_index_runner(
            # #1845: `_run_indexing` takes a repo LIST (None = all); the single
            # optional repo is wrapped into a one-item list through the same
            # allowlist validator as the REST re-poll — a bare str would be
            # iterated character-by-character by the list contract.
            _run_indexing, job_id, org_id, org, _repos):
        # Never leave the minted claim behind: it would make the org's next
        # start a silent 30-minute no-op.
        from tortoise.hosted_api import _INDEX_JOB_OWNERS, _INDEX_JOBS
        _INDEX_JOBS.pop(job_id, None)
        _INDEX_JOB_OWNERS.pop(job_id, None)
        return _SafeError({"error": ("The index job could not be started; nothing was "
                                     "left claimed. Retry.")})
    return {"job_id": job_id, "status": "started",
            "state": "started" if is_new else "reused"}


# ── HTTP Streamable transport (#236) ─────────────────────────────

# ── #3656: say WHY a `tools/call` is rejected ────────────────────
# The producer of the observed signature -- HTTP 200 carrying
# ``-32602 "Invalid request parameters"`` with ``data: ""`` -- is the SDK's
# admission path, and on MCP SDK v2 that path is two steps; the SECOND lands on
# that same wire form only for an `MCPError` carrying it or a `ValidationError`
# (the same mapping renders both so, not only in step 1); every exception that
# is NEITHER maps differently -- see "WHAT THIS CANNOT REACH" below (v1 MEASURED; the 2.3.0 wire
# form is read from the mapping's source, not executed). (The v1 framing named
# ``mcp/shared/session.py`` and ``BaseSession._receive_loop``; v2 deleted that
# module and that class -- the corrected v2 chain is stated here, and the stale
# names are not repeated.):
#
#   1. ``mcp/server/runner.py`` runs the method's params validation; a
#      ``pydantic.ValidationError`` is turned into error data by
#      ``mcp/shared/jsonrpc_dispatcher.py::handler_exception_to_error_data``,
#      whose ValidationError branch renders exactly ``-32602 "Invalid request
#      parameters"`` with ``data: ""`` -- the wire form #3656 observed.
#   2. The same wire form can also arrive from a handler that RAISES an
#      ``MCPError`` carrying it, or a ``pydantic.ValidationError`` -- the mapping
#      renders BOTH to that form wherever they are raised, not only in step 1 --
#      on that path, for a well-formed request, with no params validator involved.
#      Every escaping exception that is NEITHER maps elsewhere (``code=0``
#      legacy / ``-32603`` modern): the arm re-derivation #15318 owes.
#
# Two consequences follow, and both are tortoise's to fix:
#
#   1. The reason is DISCARDED — and on 2.3.0 SILENTLY, which is worse than the v1
#      framing this block carried: v1 logged ``Failed to validate request: ...``,
#      and no such server-side log exists now; both mapping call sites skip their
#      ``logger.exception``. So #3656's harm stands, not lessened.
#   2. The signature is unclassifiable after the fact. #3656 could only be
#      reported as an observation because no artifact said which member the
#      server objected to.
#
# Because a ``tools/call`` rejected here is one the SDK had already admitted at
# the transport layer, the only way this signature appears is the request
# reaching the session and being rejected there.
#
# WHAT THIS CANNOT REACH (measured, not assumed): on v1, an exception of any
# ``Exception`` type -- the ``except`` names no SDK class there -- escaping the
# SESSION'S HANDOFF to the server loop (``_handle_incoming``'s responder write;
# ``BrokenResourceError`` once that stream was closed -- NOT a handler, which v1
# answered ``code=0`` too) was ALSO answered with this exact ``-32602`` / ``data: ""``.
# ⛔ ``except Exception`` is still a TYPE test (a ``CancelledError`` propagates); it
# has no SDK-CLASS discrimination: an internal failure as INVALID_PARAMS.
#
# ⛔ THAT ARM'S REACHABILITY IS UNMEASURED ON MCP SDK v2, and its wire form is
# NOT the v1 one -- read from the mapping's source on 2.3.0, not executed: an
# exception the mapping returns ``None`` for is NOT reported as INVALID_PARAMS
# any more (``code=0`` legacy / ``-32603`` modern), so #15318 must measure it.
# ``mcp.shared.jsonrpc_dispatcher.handler_exception_to_error_data`` maps a
# ``pydantic.ValidationError`` to the ``-32602`` / ``data: ""`` form and passes an
# ``MCPError`` through with its OWN ``ErrorData`` (which can carry that same
# signature, so "no validator involved" does not make the signature
# validator-owned); every OTHER exception returns ``None`` there, and the two
# request-agnostic sites then answer differently from each other -- the legacy
# dispatcher emits ``code=0, message=str(e)`` and ``mcp/server/runner.py``'s
# modern path emits ``-32603`` ``INTERNAL_ERROR``.
#
# The v1 session this was reproduced against is gone as well (v2 deleted
# `BaseSession` / `_receive_loop` / `ServerSession._handle_incoming`;
# `mcp/shared/session.py` does not exist), so
# tests/test_mcp_http.py::TestToolCallAdmissionBoundary::
# test_second_arm_of_the_signature_is_a_broken_incoming_stream -- arm (c), its
# name predating the census -- now SKIPS and fails loudly if the seam returns.
# Nothing here shows the transport can reach that state, so whether it is
# client-visible on ``/mcp`` is unestablished. It is
# reported rather than papered over: there is no "member" to name in that arm, and
# inventing one would be a lie.
#
# The fix runs the SDK's OWN model for the ENVELOPE VERDICT, so an envelope is
# never refused that the session would serve. That guarantee is pinned in
# tests/test_mcp_http.py::TestToolCallAdmissionBoundary against the SDK's own
# decode + ``parse_client_request`` (``_sdk_session_verdict``) -- NOT against a
# live ``ServerSession``: mcp 2.3 KEEPS the class but replaced its stream pair
# with ``(DispatchContext, Connection)``, so it drives no incoming-message stream
# and the test class records the arm as unmeasurable here. That oracle cannot detect SDK-side
# drift (it calls the same functions the guard calls); what it pins is this
# guard's USE of them. It is NOT a claim about the transport gates, which are a
# transcription with a documented drift edge -- see
# `_transport_would_dispatch_jsonrpc_post`.
def _tools_call_rejection(raw: Any, *,
                          version: str | None = None) -> list[dict[str, Any]] | None:
    """The SDK's own validation errors for a ``tools/call`` envelope, or None.

    These are the SDK's own functions, in the order the SDK runs them -- not
    restatements of its expressions, so the guard cannot drift from its oracle:

    1. ``jsonrpc_message_adapter.validate_python(raw)`` -- the SDK's exported
       ``TypeAdapter`` for the ``JSONRPCMessage`` union (v2 made that union, and
       ``ClientRequest``, plain ``UnionType`` ALIASES: ``.model_validate`` and
       ``.root`` are gone). On failure the transport owns the answer (its 400
       carrying ``-32602 Validation error: ...``; ``-32700`` is the earlier
       ``json.loads`` failure), so this returns None and the request passes
       through untouched.
    2. ``isinstance(message, JSONRPCRequest)`` -- the transport dispatches ONLY
       a request; a notification / response / error body is answered
       ``202 Accepted`` (`mcp/server/streamable_http.py`). This gate is
       load-bearing for a body carrying ``method``/``id`` **and an ``error``
       member**, which the union resolves to ``JSONRPCError`` (measured: a
       ``result`` member instead resolves to a REQUEST, which always has a real
       rejection reason and is handled by gate 3). Without this gate the guard
       would replace that body's 202 with a ``-32602`` -- the over-strict
       direction, which breaks a working caller.
    3. ``mcp_types.methods.parse_client_request(method, version, params)`` --
       the SDK's own TWO-STAGE composition, which is what a v2 request path
       actually runs (`mcp/server/runner.py`): stage 1 validates against the
       per-version SURFACE model, stage 2 against the MONOLITH params model
       (``entry.params_type``, e.g. ``mcp_types.CallToolRequestParams``). EITHER
       stage raising becomes the same ``-32602`` / ``data: ""``, so the guard has
       to run both or it stays blind to one of them. Its ``loc`` paths are
       already the member paths this guard renders.

    ⛔ GATE 3 MUST BE THE COMPOSITION, NOT EITHER STAGE ALONE (measured against
    the installed mcp 2.3.0). Stage 1 alone ADMITS payloads the server refuses:
    ``{"name": …, "inputResponses": {"a": 1}}`` and ``{"name": …,
    "requestState": 5}`` both pass ``validate_client_request`` (the surface
    ignores extras and does not declare ``requestState``) and are then rejected
    by stage 2 -- so a surface-only guard leaves #3656's opaque ``-32602`` /
    ``data: ""`` in place for a real, client-reachable body. Judging the
    envelope with the monolith REQUEST model alone (``client_request_adapter``)
    is the other mistake: it carries no per-version surface at all. A previous
    revision of this docstring claimed the surface admitted a mapping/float
    ``_meta.progressToken`` -- measured, it REJECTS both (``progressToken`` is
    ``str | int``), and it admits ``meta`` only because that misspelling is an
    ignored extra. The claim is recorded here in its corrected form.

    Gate 3 is also the producer of the arms this guard names (one exception SITE,
    with TWO arms it cannot reach -- arms (b) and (c); see the module comment).
    On v2 that site is ``JSONRPCDispatcher._handle_request``'s ``except
    Exception`` (``mcp/shared/jsonrpc_dispatcher.py``), which answers a
    well-formed request out of the same mapping when a handler raises, and there
    is no member to name in that arm -- the caller passes through and the SDK
    keeps the last word, which is why this guard is a message fix and not a fix
    for #3656's transient. ⛔ The v1 names for this site (``BaseSession`` /
    ``_receive_loop`` / ``ServerSession._handle_incoming``) are DELETED in v2 and
    are not used as if they existed: ``grep -rn _handle_incoming`` over mcp 2.3.0
    and fastmcp 4.2.6 returns nothing.

    ``version`` is the request's ``mcp-protocol-version`` HEADER (the middleware
    passes it); absent means ``DEFAULT_NEGOTIATED_VERSION``, which is what the
    transport substitutes for era routing.

    ⛔ THAT HEADER IS THE SAME DATUM THE SERVER VALIDATES AGAINST — measured, not
    assumed. ``mcp/server/runner.py`` reads
    ``version = self.connection.protocol_version``, and on the surface this guard
    is installed on that connection is NOT negotiated: ``create_http_app`` runs
    the transport stateless (``stateless_http=True``), and mcp 2.3.0's
    ``StreamableHTTPSessionManager._handle_stateless_request`` builds
    ``Connection.from_envelope(pv if pv is not None else
    DEFAULT_NEGOTIATED_VERSION, …)`` from this very header, and
    ``mcp/server/runner.py`` then reads ``connection.protocol_version``. So guard
    and server path see the identical string — measured on the guard's side by
    spying ``parse_client_request`` across real HTTP posts, which reports
    ``'2025-11-25'`` for a ``tools/call`` carrying that header and
    ``'2025-03-26'`` for one carrying none (the same default the transport
    substitutes); on the server's side the value is read from the code path
    above, not from a spy (``runner.py`` calls ``validate_client_request``, which
    ``parse_client_request`` calls INTO — the direction does not run both ways).
    There is no over-strict case here to design around. (What makes the verdict
    insensitive to the VALUE is that every version in
    ``HANDSHAKE_PROTOCOL_VERSIONS`` resolves ``tools/call`` to one surface class;
    modern versions never reach this guard at all — era routing sends them to
    ``handle_modern_request``, see ``_transport_would_dispatch_jsonrpc_post``.)

    Returns None when the envelope is one the SDK admits -- and ALSO whenever
    the reproduction cannot be made (funcs unavailable, a version whose surface
    has no ``tools/call``, an unexpected exception). A guard that cannot
    reproduce the SDK's verdict must never invent one: pass-through is the
    fail-safe direction, and it is why this guard can rename an error but can
    never refuse a request the SDK would have served.
    """
    try:
        from mcp.types import JSONRPCRequest, jsonrpc_message_adapter  # noqa: I001
        from mcp.types import DEFAULT_NEGOTIATED_VERSION
        from mcp_types import methods as _methods
        from pydantic import ValidationError as _PydanticValidationError
    except Exception:  # pragma: no cover - import guard, never a request failure
        return None

    def _errors(exc) -> list[dict[str, Any]]:
        # ⛔ FIRST ERROR PER OFFENDING MEMBER. `parse_client_request`'s stage 2
        # validates ``inputResponses`` against a UNION of response types, so one
        # bad value fans out into one error per union variant (measured: 4 errors,
        # all under ``params.inputResponses.a``). Rendering the fan-out would bury
        # the member a client can fix under its own union variants, so the first
        # error per member is kept -- keyed three deep when there IS a third
        # element, so ``inputResponses.a`` and ``inputResponses.b`` stay SEPARATE
        # (measured: both are reported by the SDK, and keying two deep dropped
        # ``b``). Distinct members are therefore never collapsed; only the union
        # variants of the same member are.
        rendered, seen = [], set()
        for err in exc.errors():
            loc = [str(part) for part in err.get("loc", ())]
            if loc[:1] == ["params"]:
                key = tuple(loc[:3]) if len(loc) > 2 else tuple(loc[:2])
            else:
                key = tuple(loc[:1])
            if key in seen:
                continue
            seen.add(key)
            rendered.append({
                "loc": loc,
                "msg": str(err.get("msg", "invalid")),
                "type": str(err.get("type", "value_error")),
            })
        return rendered

    try:
        # ⛔ MCP SDK v2 made `JSONRPCMessage` and `ClientRequest` UnionType
        # ALIASES, so the v1 `JSONRPCMessage.model_validate(raw)` /
        # `ClientRequest.model_validate(dumped)` calls here raised
        # `AttributeError: 'types.UnionType' object has no attribute
        # 'model_validate'` — swallowed by this guard's own `except Exception`.
        # The feature was therefore OFF for EVERY body, and the tests that assert
        # `is None` kept passing VACUOUSLY, which is why nothing noticed. v2's own
        # way to decode these unions is the exported TypeAdapter, which returns the
        # MEMBER model directly (there is no `.root` wrapper).
        message = jsonrpc_message_adapter.validate_python(raw)
        # Gate 2: the transport dispatches only a REQUEST. A notification /
        # response / error body is answered 202, not "invalid params".
        if not isinstance(message, JSONRPCRequest):
            return None
    except Exception:
        return None  # the transport owns this failure; do not pre-empt it
    try:
        # ⛔ TWO STAGES, not one: `parse_client_request` runs the per-version
        # SURFACE model and then the MONOLITH params model, which is the pair
        # `mcp/server/runner.py` runs before any handler. Stage 1 alone admits
        # `inputResponses` and a numeric `requestState` that stage 2 then refuses
        # with the same opaque `-32602` / `data: ""` (measured).
        _methods.parse_client_request(
            message.method,
            version or DEFAULT_NEGOTIATED_VERSION,
            message.params)
    except KeyError:
        # (method, version) is absent from that version's surface (measured:
        # `parse_client_request('nope/nope', …)` raises
        # `KeyError(('nope/nope', '2025-11-25'))`): the SDK's answer is -32601
        # "Method not found", which is not a shape error.
        return None
    except _PydanticValidationError as exc:
        return _errors(exc)
    except Exception:  # pragma: no cover - never invent a reason
        return None
    return None


def _routed_path(request: Any) -> str:
    """The request path AS THE ROUTER SEES IT.

    A middleware inside a MOUNTED app receives the full path with the mount
    prefix still on it, plus ``root_path``: a POST to ``/mcp`` arrives as
    ``path='/mcp/'`` with ``root_path='/mcp'`` (measured — Starlette's ``Mount``
    leaves the prefix in place and the router strips it while matching). So a
    check against the transport's own endpoint has to strip it too, or the guard
    would never fire in production (mounted at ``/mcp``) while firing in a test
    that mounts at the root.
    """
    root = request.scope.get("root_path") or ""
    path = request.url.path
    if root and path.startswith(root):
        return path[len(root):] or "/"
    return path


def _transport_would_dispatch_jsonrpc_post(path: str, endpoint: str,
                                          headers: Any) -> bool:
    """True when the SDK's transport would DISPATCH this POST to the session.

    Every gate listed below is reproduced from the transport, so the guard
    speaks only where the SDK speaks. The middleware wraps the ROUTER, so
    without this predicate it can answer ``200 -32602`` for a request no part of
    the SDK ever saw. Each clause closes a MEASURED divergence of that kind:

    * ``endpoint`` -- the route. A POST to a path this app does not route is a
      404; the caller passes the same string it gives ``mcp.http_app(path=...)``
      and the request's path as the router sees it (``_routed_path``), so the
      guard's idea of "the endpoint" cannot drift from the route table.
    * ``TransportSecurityMiddleware._validate_content_type`` -- the raw header
      must START WITH ``application/json`` (its 400). This is a different and
      STRICTER gate than the transport's own part match below: ``text/plain,
      application/json`` is a 400, not a 415.
    * ``StreamableHTTPServerTransport._check_content_type`` -- an EXACT
      ``application/json`` part in the ``;``/``,``-split (its 415), so
      ``application/jsonx`` keeps the 415 that the prefix gate above let
      through.
    * ``StreamableHTTPServerTransport._validate_accept_header`` (which delegates
      to the module-level ``check_accept_headers``) -- both media types, because
      this app is built with ``json_response=False`` (SSE responses); otherwise
      the transport answers 406.
    * the VERSION clause -- absent means the negotiated default
      (``DEFAULT_NEGOTIATED_VERSION``, which IS in the handshake set); a value
      outside ``HANDSHAKE_PROTOCOL_VERSIONS`` never reaches the legacy transport
      at all, because the manager routes it to ``handle_modern_request``
      (``mcp/server/streamable_http_manager.py``), whose gates are a different
      ladder this predicate does not reproduce. The guard therefore stands down
      (returns False) for those, rather than judging them against legacy framing.
    * ``RequestBodyLimitMiddleware`` -- a DECLARED length within
      ``DEFAULT_MAX_REQUEST_BODY_SIZE``; without the bound this middleware would
      buffer an unbounded body and then replace that limit's 413. In THIS app
      ``mcp_auth.RequestBodySizeMiddleware`` (1 MB) binds first, so this clause
      is the belt to that braces: it keeps the guard's own memory bounded if
      that cap is ever reordered or removed. A chunked POST declares no length,
      so it is passed straight through to the limiter that counts bytes.

    NOT reproduced, deliberately, because each is answered before this
    middleware or is a no-op here -- named rather than silently assumed:

    * ``TransportSecurityMiddleware``'s **Host** (421) and **Origin** (403)
      checks: ``HostOriginGuardMiddleware`` sits OUTSIDE this middleware with
      the same allowlists and answers both
      (``test_origin_and_host_refusals_still_precede_the_guard``).
    * ``_validate_session``: a no-op under ``stateless_http=True``
      (``mcp_session_id`` is None), and the initialize-only session-id 404
      cannot apply to ``tools/call``.

    The order of the header clauses here is this function's, not the SDK's
    (the transport checks accept before content-type); each is independently
    decisive, so the order cannot admit a request the SDK refuses.

    Being STRICTER than the transport is always safe here: the request simply
    passes through and the SDK answers, so relaxing a gate, changing the
    response mode or raising a limit makes the guard stop intercepting rather
    than mislabel -- and an import failure returns False for the same reason
    (never pre-empt on a broken assumption). The converse does NOT hold, and is
    this design's known edge: a gate the SDK ADDS, or one narrowed here by
    mistake, makes the guard LOOSER and it would answer for a request the
    transport refuses. The tests pin the gates enumerated below; a new upstream
    gate is not detectable from here.
    """
    # ⛔ MCP SDK v2 DELETED `mcp.shared.version` (its names moved to
    # `mcp_types.version`) and SPLIT the list in two: the legacy transport serves
    # `HANDSHAKE_PROTOCOL_VERSIONS`, and every other value is routed to the modern
    # entry, which validates it itself ("the legacy version-gate is gone",
    # `mcp/server/streamable_http.py::_validate_request_headers`). Importing the v1
    # module name made THIS whole `try` raise, so the guard returned False for every
    # request — the #3656 middleware became inert and the opaque `-32602` /
    # `data: ""` came back, which is the exact regression the tests in
    # `tests/test_mcp_http.py::TestToolCallAdmissionBoundary` red on.
    #
    # ⛔ HANDSHAKE ONLY, NOT THE UNION. This predicate reproduces the LEGACY
    # transport, and v2 routes every version outside `HANDSHAKE_PROTOCOL_VERSIONS`
    # to `handle_modern_request` (`mcp/server/streamable_http_manager.py`), whose
    # gates are a DIFFERENT ladder — the `_meta` envelope pair, `Mcp-Method` /
    # `Mcp-Name` matching, `-32020` — answered as JSON with a mapped status, not
    # the SSE/200 framing this predicate's answer belongs to. Including MODERN
    # versions made the guard answer for requests the legacy transport never
    # dispatches, in the wrong framing; and with gate 3 now the SDK's two-stage
    # composition it would also judge those bodies against a surface requiring a
    # `_meta` envelope that only the arm the SDK handles itself carries. An
    # ABSENT header is fine: the transport substitutes
    # `DEFAULT_NEGOTIATED_VERSION` ('2025-03-26'), which IS in HANDSHAKE.
    try:
        from mcp.server.streamable_http import CONTENT_TYPE_JSON, CONTENT_TYPE_SSE
        from mcp.server.streamable_http_manager import DEFAULT_MAX_REQUEST_BODY_SIZE
        from mcp.types import DEFAULT_NEGOTIATED_VERSION
        from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
    except Exception:  # pragma: no cover - never pre-empt on an import failure
        return False
    known_protocol_versions = frozenset(HANDSHAKE_PROTOCOL_VERSIONS)
    if path != endpoint:  # ── the route: anything else is the router's 404
        return False
    # ── the transport's own gates, in its own order ──
    content_type = headers.get("content-type", "")
    if not content_type.lower().startswith(CONTENT_TYPE_JSON):
        return False  # TransportSecurityMiddleware: 400
    parts = [p.strip() for p in content_type.split(";")[0].split(",")]
    if not any(p == CONTENT_TYPE_JSON for p in parts):
        return False  # _check_content_type: 415
    # ⛔ RFC 7231 wildcards + case/parameter normalisation, mirroring the SDK's
    # own `check_accept_headers` (`mcp/server/streamable_http.py`). v1 compared
    # the raw comma parts with `startswith`, so a pre-bump transcription matched
    # it exactly; v2 normalises (`;`-params stripped, lower-cased) and honours
    # `*/*` (both types), `application/*` (JSON) and `text/*` (SSE). Without this
    # the guard returned False for every wildcard client — `*/*` is what several
    # real clients send — so the middleware was skipped and the SDK answered with
    # #3656's opaque `-32602` / `data: ""`: the feature off for those callers,
    # silently. `tests/test_mcp_http.py` pins the equivalence against the SDK's
    # function for these shapes.
    accepted = [m.strip().split(";")[0].strip().lower()
                for m in headers.get("accept", "").split(",")]
    has_wildcard = "*/*" in accepted
    has_json = has_wildcard or any(
        t in (CONTENT_TYPE_JSON, "application/*") for t in accepted)
    has_sse = has_wildcard or any(
        t in (CONTENT_TYPE_SSE, "text/*") for t in accepted)
    if not (has_json and has_sse):
        return False  # _validate_accept_header (check_accept_headers): 406
    # `.get(k, default)`, not `or`: the SDK substitutes its default only when the
    # header is ABSENT (`is None`), so a present-but-empty value must stay `""`
    # rather than be silently upgraded. It is then a non-handshake version like
    # any other unknown one, so the manager routes it to `handle_modern_request`
    # (below) and the modern ladder answers its 400 -- never the legacy transport.
    version = headers.get("mcp-protocol-version", DEFAULT_NEGOTIATED_VERSION)
    if version not in known_protocol_versions:
        # NOT a 400 of ours: v2 routes every non-handshake version to the modern
        # entry (see the bullet above), so the legacy transport never sees it and
        # this guard must not answer for a request it does not dispatch.
        return False
    declared = headers.get("content-length")
    if declared is None:
        return False  # chunked: RequestBodyLimitMiddleware counts the bytes
    try:
        if int(declared) > DEFAULT_MAX_REQUEST_BODY_SIZE:
            return False  # RequestBodyLimitMiddleware: 413
    except ValueError:  # pragma: no cover - a malformed length is not ours
        return False
    return True


def _tools_call_rejection_message(errors: list[dict[str, Any]]) -> str:
    """Render the field locations the SDK rejected, in the client's language.

    ``loc`` from a pydantic union error is the offending MEMBER PATH (e.g.
    ``params.name``), which is precisely what the discarded reason held and
    what a client needs to repair the call.
    """
    parts = []
    for err in errors:
        member = ".".join(err.get("loc") or []) or "<request>"
        parts.append(f"{member}: {err.get('msg', 'invalid')}")
    return "Invalid params: " + "; ".join(parts)


def create_http_app(*, allowed_origins: list[str] | None = None,
                    allowed_hosts: list[str] | None = None,
                    rate_limit: int = 100,
                    _registry_sdk=None,
                    auth_mode: Literal["tenant", "static", "none"] = "tenant",
                    api_key: str | None = None,
                    tool_group: str | None = None,
                    emit_oauth_challenge: bool = False) -> Any:
    """Configured Streamable HTTP app for the hosted platform (#236).

    IMPORTANT: ``emit_oauth_challenge`` defaults to **False** on purpose. Leave
    it alone unless this app is served alongside a real authorization server
    (i.e. ``hosted_api``). A challenge emitted where no
    ``/.well-known/oauth-protected-resource`` route exists points the client at a
    404 — strictly worse than the bare 401. Only ``tortoise/hosted_api.py``
    passes True.

    Mounted at /mcp on the existing FastAPI app. Auth + rate limiting +
    security headers + body-size caps live INSIDE this app's middleware
    stack — the parent FastAPI app.mount() does NOT propagate its own
    middleware to mounted sub-apps (verified Starlette behavior).

    auth_mode (additive, default "tenant" = hosted byte-identical):
      "tenant" → OrgResolutionMiddleware (registry Bearer tt_ keys)
      "static" → StaticKeyMiddleware (single TORTOISE_API_KEY, self-host LAN)
      "none"   → no auth middleware (localhost-bound self-host eval)

    tool_group: optional curation-group filter (#523) — role-scoped server
      (e.g. "memory" exposes only memory tools to the agent).

    path="/": the app is mounted at /mcp on the parent FastAPI app, which
    strips the mount prefix before dispatching to this sub-app — so routes
    must live at / (parent /mcp → sub-app /). The GET /mcp metadata route
    is registered on the shared module-level mcp instance — safe for stdio
    (route unused) and coexists with the POST/DELETE streamable-http route.
    """
    from starlette.middleware import Middleware  # noqa: I001
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse
    from tortoise.mcp_auth import (MCPRateLimitMiddleware,
                                   SecurityHeadersMiddleware,
                                   RequestBodySizeMiddleware)
    from fastmcp.server.transforms import Transform

    # #9494: this function's import block is the HTTP startup graph — baseline
    # it now, before the app serves, so drift is measurable from the first call.
    _code_freshness.observe(deep=True)

    # The transport's endpoint INSIDE this sub-app. One value, used both to
    # build the route and to gate the #3656 admission guard -- so the guard can
    # never intercept a path the route table does not serve (its 404).
    mcp_path = "/"

    # auth_mode middleware selection. OrgResolutionMiddleware (tenant mode) is
    # imported here but only ever INSTANTIATED in the tenant branch — static/none
    # modes never construct it, and hosted_api is only ever lazily imported when
    # a tenant token is verified (mcp_auth delegates via function-level import).
    auth_mw = None
    transport_mw = None
    group_mw = None
    if tool_group:
        from tortoise.mcp_auth import ToolGroupMiddleware
        group_mw = Middleware(ToolGroupMiddleware, tool_group=tool_group)
    if auth_mode == "tenant":
        from tortoise.mcp_auth import OrgResolutionMiddleware
        # #2864: only the HOSTED app passes emit_oauth_challenge=True. Tenant-mode
        # self-host (`tortoise serve --http`, this function's default) has no
        # authorization server and registers no /.well-known/* routes, so a
        # challenge there would point the client at a 404.
        auth_mw = Middleware(OrgResolutionMiddleware, registry_sdk=_registry_sdk,
                             emit_challenge=emit_oauth_challenge)
    elif auth_mode == "static":
        from tortoise.mcp_auth import StaticKeyMiddleware
        auth_mw = Middleware(StaticKeyMiddleware, api_key=api_key)
        from tortoise.mcp_auth import TransportModeMiddleware
        transport_mw = Middleware(TransportModeMiddleware)
    elif auth_mode == "none":
        from tortoise.mcp_auth import TransportModeMiddleware
        transport_mw = Middleware(TransportModeMiddleware)

    class _HTTPToolFilter(Transform):
        """Hide HTTP-excluded tools from tools/list (D4) + optional curation
        group scoping (#523).

        The HTTP-excluded tools — every registry entry whose `http_policy` is False
        (`org_create`, `index_files`, `dream`, `expand_relationships`,
        `mine_conversations`) plus the retired shims — remain
        registered on the shared module-level mcp instance for stdio, but are
        filtered out of the HTTP tool listing so tenants can't discover them.
        When tool_group is set, only that group's tools are listed — role-
        scoped servers keep the agent's tool-selection surface under ~20.

        #3877: the group is read from the SAME single source `tools_by_group()`
        reads — the group the registry APPLIED to the entry
        (`ToolDefinition.group`, assigned once by `_apply_groups`). Re-deriving it
        here from `GROUP_BY_NAME` with no default dropped every name the map does
        not list, so those tools were unreachable on EVERY group-scoped server
        while the registry had already assigned them "memory". One lookup, so the
        declared group and the served group cannot disagree.
        """
        async def list_tools(self, tools):
            group = _tool_group.get()
            _by_name = get_tool_by_name()
            # Skip the control-plane read when it can't change the outcome: in
            # a curation-group-scoped app (other than "onboarding") the group
            # filter below already excludes the onboarding tools — and since
            # #4282 Phase 3.2 the hide-list is EMPTY, so there is no population
            # left for this read to gate.
            onboarding_done = False
            if _ONBOARDING_TOOL_NAMES and not (group and group != "onboarding"):
                # #2924: awaited — the gate read is off the event loop (the
                # read is synchronous end to end; see _org_onboarding_complete).
                onboarding_done = await _org_onboarding_complete()

            def _visible(t):
                from tortoise.mcp_v2 import DEFERRED_TOOLS as _V2_DEFERRED_NAMES
                if t.name not in HTTP_ALLOWED and t.name not in _V2_DEFERRED_NAMES:
                    return False
                _entry = _by_name.get(t.name)
                tgroup = getattr(_entry, "group", None)
                # explicit curation-group request — serve that group's tools
                if group and tgroup != group:
                    return False
                # Epic #888: onboarding tools retire from the steady-state
                # surface once this org's onboarding is complete (fail-open
                # — state read errors keep them visible).
                #
                # #4282 Phase 3.2: the set is EMPTY (all five members left the
                # surface), so it is tested FIRST — without the short-circuit
                # every `tools/list` would still pay an `_org_onboarding_complete()`
                # control-plane read to gate a population that cannot exist.
                return not (_ONBOARDING_TOOL_NAMES and onboarding_done
                            and t.name in _ONBOARDING_TOOL_NAMES)

            return [t for t in tools if _visible(t)]

    class ToolCallAdmissionMiddleware(BaseHTTPMiddleware):
        """Answer a rejected ``tools/call`` with the SDK's OWN reason (#3656).

        See ``_tools_call_rejection`` above for why this surface has one producer
        SITE of the OPAQUE ``-32602`` signature -- this middleware, when it
        answers, is a second producer of ``-32602`` with a real reason -- and one
        validator for the envelope verdict (the SDK's own model, which the guard
        runs rather than replaces). Scope is deliberately narrow, and each
        narrowing is a case where the SDK does NOT emit the opaque signature:

        * ``POST`` only, and only to the transport's own endpoint
          (``mcp_path``), and only when the SDK's own gates would let the body
          through -- see ``_transport_would_dispatch_jsonrpc_post`` and
          ``_routed_path``. Everything the transport would answer itself (404
          for another path, 400/403/406/413/415 for its own refusals) stays the
          transport's answer.
        * ``jsonrpc == "2.0"`` and an ``id`` present -- so a
          ``tools/call`` NOTIFICATION passes through (the SDK only logs those)
          and a body missing ``jsonrpc`` passes through (the transport rejects
          it first, with a different message).
        * ``method == "tools/call"`` only -- every other method is untouched.
        * A JSON object only -- a batch array is left to the transport.
        * A body ``JSONRPCMessage`` resolves to a REQUEST -- a notification /
          response / error root is answered 202 by the transport, and this
          middleware must not turn that into a ``-32602``.

        As the transport does, this marks the response uncacheable and
        unbuffered (``Cache-Control: no-cache, no-transform`` and
        ``X-Accel-Buffering: no``): a proxy must not store or coalesce a
        JSON-RPC error, and the frame is one event long. The body framing is the
        transport's SSE event; the headers are pinned by
        ``test_the_named_error_is_uncacheable_and_unbuffered``.
        """

        async def dispatch(self, request, call_next):
            if request.method != "POST":
                return await call_next(request)
            if not _transport_would_dispatch_jsonrpc_post(
                    _routed_path(request), mcp_path, request.headers):
                return await call_next(request)
            try:
                raw = json.loads(await request.body())
            except Exception:
                # The transport owns parse errors (it answers -32700), and it
                # must still see the body -- BaseHTTPMiddleware replays it.
                return await call_next(request)
            if not isinstance(raw, dict):
                return await call_next(request)
            if (raw.get("jsonrpc") != "2.0" or "id" not in raw
                    or raw.get("method") != "tools/call"):
                return await call_next(request)
            errors = _tools_call_rejection(
                raw, version=request.headers.get("mcp-protocol-version"))
            if errors is None:
                return await call_next(request)
            from starlette.responses import Response
            # The auth plane's one envelope builder (#5281 house primitive),
            # framed here as the transport's SSE event instead of a JSON
            # HTTP error. Same code, same shape, one definition.
            body = json.dumps(_mcp_auth._jsonrpc_error_body(
                # The SDK's own code for this failure class -- unchanged.
                -32602,
                _tools_call_rejection_message(errors),
                {"method": "tools/call", "errors": errors},
                request_id=raw["id"],
            ))
            return Response(f"event: message\ndata: {body}\n\n",
                            status_code=200, media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache, no-transform",
                                     "X-Accel-Buffering": "no"})

    # Guard against transform accumulation: create_http_app() is called at
    # hosted_api import AND in every test fixture — each call would append a
    # new _HTTPToolFilter to the shared module-level mcp instance (code-review
    # P2 fix). Register once.
    if not getattr(mcp, "_http_tool_filter_registered", False):
        mcp.add_transform(_HTTPToolFilter())
        mcp._http_tool_filter_registered = True

    @mcp.custom_route("/", methods=["GET"])
    async def mcp_metadata(request):
        # Epic #529 E2E (T8): real Streamable HTTP clients (MCP TS SDK —
        # pi mcp-client v1.29.0 observed) open a GET listener that expects
        # an SSE stream. Returning the JSON self-test there fails their
        # JSON-RPC parse and aborts the whole connection. Per the
        # Streamable HTTP spec, a server that offers no SSE stream answers
        # GET with 405 — SDKs handle that gracefully. Non-SSE GETs (curl,
        # browsers, the self-test probe) keep the JSON metadata response.
        if "text/event-stream" in request.headers.get("accept", ""):
            return JSONResponse(
                {"error": "no SSE stream offered; use POST for JSON-RPC"},
                status_code=405)
        return JSONResponse({"status": "ok", "protocol": "mcp",
                             "transport": "streamable-http",
                             "endpoint": "/mcp"})

    middleware = [
        Middleware(SecurityHeadersMiddleware),
        Middleware(RequestBodySizeMiddleware),
    ]
    if auth_mw is not None and auth_mode == "tenant":
        # Original position: tenant auth sits between body-size and rate-limit
        # (byte-identical to pre-auth_mode hosted stack).
        middleware.append(auth_mw)
    middleware.append(Middleware(MCPRateLimitMiddleware, max_per_minute=rate_limit))
    if auth_mw is not None and auth_mode != "tenant":
        # Static mode: rate limiter sits OUTSIDE auth so failed-key attempts are
        # throttled (code-review P1 — unlimited brute force on a user-chosen key).
        middleware.append(auth_mw)
    if transport_mw is not None:
        # Innermost — runs after auth validated, right before the app:
        # initializes the transport-mode ContextVars selfhost tools need.
        middleware.append(transport_mw)
    if group_mw is not None:
        # Sets the curation-group ContextVar for the tools/list transform.
        middleware.append(group_mw)

    # #3656: INNERMOST — it runs after security headers / body-size / auth /
    # rate-limit have each had their say, immediately before the MCP transport,
    # so the reason it reports is the LAST word on the request rather than a
    # substitute for an auth or quota refusal. See the class docstring.
    middleware.append(Middleware(ToolCallAdmissionMiddleware))

    return mcp.http_app(
        transport="streamable-http",
        stateless_http=True,
        host_origin_protection=True,
        allowed_origins=allowed_origins or [],
        allowed_hosts=allowed_hosts or [],
        path=mcp_path,
        middleware=middleware,
    )


# #993: the stdio entrypoint guard MUST run AFTER every @mcp.tool decorator
# and the FastMCPAdapter.register_all() call above (every tool function in
# this module has been defined by this point, so the adapter below resolves
# a handler for EVERY registry entry — #2210). Placing it earlier (was
# line ~1211) made `python -m tortoise.mcp_server` enter mcp.run() with ZERO
# tools registered — onboarding's Step 0 (tortoise_health) failed with
# "Can't connect to Tortoise". Importing callers (tortoise serve via
# __main__.py, deployment.py) are unaffected: they import the module first
# (which executes register_all), then call main().


# ── Dry-run previews (#4057) ─────────────────────────────────────
# `dry_run=True` answers "what would this destroy?" and changes NOTHING.
#
# A preview is READ-ONLY: it runs the same existence/lifecycle validations
# the write path runs (so a bad input fails here exactly as the write would,
# with the same message), then enumerates the nodes and edges the write
# would touch. It never emits an event, never marks the projection dirty,
# and never enters `_quota_gated` — that wrapper meters a WRITE, and a
# preview performs none. It IS wrapped in `_safe`, so the same
# auth/transport gate that protects the write protects the preview: a dry
# run is a read, not an auth bypass.
#
# The flag is opt-in PREVIEW, not opt-in destruction: `dry_run` defaults to
# `False`, which is today's behaviour byte-for-byte, so no existing caller
# changes meaning. Flipping the default to True would make every existing
# `tortoise_delete(id)` call a silent no-op — a breaking change to the
# surface, not an additive off-by-default field (the #3986 carve-out).
#
# Every preview reports the concrete blast radius. Where the writer's
# transfer rule is non-trivial (supersede), the preview mirrors the rule and
# a differential test pins the preview count against the writer's OWN
# `edges_transferred`, so a drift fails the suite instead of shipping a
# preview that lies.

_PREVIEW_NOTE = "No changes were made — re-call with dry_run=false to apply."


def _preview_result(tool: str, would: str, **fields) -> dict:
    return {"dry_run": True, "tool": tool, "would": would, **fields,
            "note": _PREVIEW_NOTE}


def _preview_delete_edges(sdk, internal_ids: list) -> list[dict]:
    """All edges incident to ANY of the nodes, as {type, from, to}.

    Set-based and deduped by INTERNAL edge id. A per-node loop would
    double-count an edge whose BOTH endpoints are being deleted (once per
    endpoint), and a logical-id match would return both nodes' edges for each
    node; `ID(r)` dedup is exact in both cases. Endpoints are reported by
    LOGICAL identity (id, else eventId/name/url), never the internal id.
    DETACH DELETE removes each node and every incident edge, so this set IS
    the delete's edge blast radius.
    """
    if not internal_ids:
        return []
    rows = sdk._get_proj().g.query(
        "MATCH (a)-[r]-(b) WHERE (ID(a) IN $nids OR ID(b) IN $nids) "
        "AND NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN ID(r), type(r), "
        "coalesce(startNode(r).id, startNode(r).eventId, startNode(r).name, startNode(r).url), "
        "coalesce(endNode(r).id, endNode(r).eventId, endNode(r).name, endNode(r).url)",
        params={"nids": internal_ids},
    ).result_set
    seen: set = set()
    out: list[dict] = []
    for rid, rtype, src, tgt in rows:
        if rid in seen:
            continue
        seen.add(rid)
        out.append({"type": rtype, "from": src, "to": tgt})
    return out


def _preview_orphan_tags(sdk, internal_ids: list) -> list[str]:
    """OD-4 (#3856 / #15782): Topic Concepts are durable and never orphan-GC'd."""
    _ = sdk, internal_ids
    return []


def _preview_delete_point(sdk, id: str) -> dict:
    # The writer's `MATCH (n:Point {id:$id}) DETACH DELETE n` deletes EVERY
    # matching Point, so count internal ids — not a hardcoded 1.
    proj = sdk._get_proj()
    internals = [row[0] for row in proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN ID(n)",
        params={"id": id},
    ).result_set]
    edges = _preview_delete_edges(sdk, internals)
    # Tag GC is gated on the deleted point having a TAGGED edge.
    has_tags = bool(proj.g.query(
        "MATCH (n:Point {id:$id})-[:TAGGED]->() RETURN count(*) > 0",
        params={"id": id},
    ).result_set[0][0]) if internals else False
    tags = _preview_orphan_tags(sdk, internals) if has_tags else []
    return _preview_result(
        "tortoise_delete_point", "delete",
        found=bool(internals),
        target={"id": id, "label": "Point"},
        nodes_removed=len(internals),
        edges_removed=len(edges),
        tags_removed=len(tags),
        nodes=[id] * len(internals),
        edges=edges,
        tags=tags,
    )


def _preview_delete_entity(sdk, id: str) -> dict:
    # REVIEW-FIX P2 (#4057): the label→id-property table is IMPORTED, never
    # re-hardcoded. `_delete_entity` (sdk.py) and the replay fold
    # (`projection._delete_entity_by_id`) both read
    # `projection._CANONICAL_ENTITY_ID_PROPS`, so a local copy here could drift
    # — and drift makes this preview UNDER-report the blast radius (a label
    # whose id property moved would match nothing and silently drop out of the
    # count), which is the dangerous direction.
    from tortoise.projection import (
        _CANONICAL_ENTITY_ID_PROPS,
        secondary_entity_id_props,
    )
    proj = sdk._get_proj()
    seen: set = set()
    nodes: list[str] = []
    for label, prop in _CANONICAL_ENTITY_ID_PROPS:
        # Dedup by INTERNAL node id: a node carrying two matched labels
        # (`:Point:Object`) is deleted ONCE — the writer's first DETACH DELETE
        # removes it and the next label matches 0. Two DISTINCT nodes sharing
        # an id value are both deleted, and their internal ids differ, so
        # this neither over- nor under-counts. (Matches the writer, which
        # never dedups by logical id.)
        # #4649: the SAME OR-SET the writer and the replay fold use — primary
        # key first, the label's secondary key if the primary matched nothing.
        # A url-keyed :Source has no `id`, so without this the preview
        # UNDER-reports the blast radius (the dangerous direction).
        for match_prop in (prop, *secondary_entity_id_props(label)):
            # The fall-through condition must be the WRITER's, not "did this
            # key match anything": `_delete_entity` breaks on the DETACH
            # DELETE's count, so a primary key whose only match was ALREADY
            # deleted by an earlier label returns 0 and falls through to the
            # secondary key. Gating on a raw `hit` (any matched row, `seen` or
            # not) stops one label early and UNDER-reports the blast radius —
            # the dangerous direction on an irreversible op. Graph:
            # `(:Object:Source {id:X})` + `(:Source {url:X})` — the writer
            # deletes BOTH, a `hit`-gated preview claimed one.
            added = False
            for (internal,) in proj.g.query(
                f"MATCH (n:{label} {{{match_prop}:$id}}) RETURN ID(n)",
                params={"id": id},
            ).result_set:
                if internal in seen:
                    continue
                seen.add(internal)
                nodes.append(id)
                added = True
            if added:
                break
    # `_delete_entity` does NOT run the Tag GC (only `delete_point` does).
    edges = _preview_delete_edges(sdk, sorted(seen))
    return _preview_result(
        "tortoise_delete_entity", "delete",
        found=bool(nodes),
        target={"id": id},
        nodes_removed=len(nodes),
        edges_removed=len(edges),
        nodes=nodes,
        edges=edges,
    )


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
        # A cold (record-only / evicted) non-Point node still exists: the
        # preview must report its blast radius instead of found:false (#17483).
        # Cold Points are excluded because `_delete` reports False for them.
        record_hits = (
            sdk._lookup_entity_for_update_in_record(id)
            if (sdk._pg_record_scope() is not None
                or sdk._has_unprojected_jsonl_writes())
            else []
        )
        # Mirror `_delete`: any cold Point hit makes the writer return False;
        # otherwise every non-Point hit is tombstoned and its edges vanish.
        if record_hits and not any(h[0] == "Point" for h in record_hits):
            seen_edges: set = set()
            edges: list[dict] = []
            for hit_lbl, _hit_id, hit_props in record_hits:
                for edge in sdk._record_incident_edges(
                        id, hit_props, label=hit_lbl):
                    key = (edge["type"], edge["from"], edge["to"])
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append(edge)
            label = record_hits[0][0]
            out = _preview_result(
                "tortoise_delete_knowledge", "delete",
                found=True,
                target={"id": id, "label": label},
                nodes_removed=len(record_hits),
                edges_removed=len(edges),
                nodes=[id] * len(record_hits),
                edges=edges,
            )
            out["tool"] = "tortoise_delete_knowledge"
            out["target"] = {"id": id, "label": label}
            return out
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


def _preview_retract_point(sdk, id: str) -> dict:
    """Preview `tortoise_retract_point` — a ONE-node status flip.

    The shared lifecycle guard runs first, so a missing / operator / already
    terminal point raises exactly as the write would (no rosy preview over an
    input the write would reject).
    """
    guard = sdk._assert_lifecycle_guard(id, method="retraction")
    # The writer's CAS carries `WHERE <non-terminal>` and a duplicated id can
    # mix a live and a terminal node — count only the rows it would stamp.
    from tortoise.live import _terminal_excluded
    n_affected = sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) WHERE " + _terminal_excluded("n.status") +
        " RETURN count(n)",
        params={"id": id},
    ).result_set[0][0]
    return _preview_result(
        "tortoise_retract_point", "retract",
        found=True,
        target={"id": id},
        nodes_affected=n_affected,
        nodes_removed=0,
        edges_removed=0,
        edges_added=0,
        status={"id": id, "from": guard.get("status") or "live",
                "to": "retracted", "outdated": guard.get("outdated")},
    )


def _preview_invalidate(sdk, id: str, corrected_by_id: str) -> dict:
    """Preview `tortoise_invalidate` — outdate ONE point, add ONE CORRECTS
    edge. Both lifecycle guards AND the writer's #5358 inverted-window
    precondition run first, mirroring the write's validation order and
    messages.

    The #5358 check reads its own clock, which precedes the writer's. The
    guarantee is therefore ONE-WAY, in the safe direction: the preview refuses
    whenever the write would refuse (a start inside the preview→write interval
    may be refused here and accepted there — conservative, never a false
    "the write will succeed"). Do NOT "fix" that asymmetry by dropping the
    shared call: a green preview must mean the write accepts."""
    if id == corrected_by_id:
        raise ValueError(
            f"invalidate_point: corrected_by cannot be the point itself ({id!r})"
        )
    old = sdk._assert_lifecycle_guard(
        id, method="invalidation", role="source", missing_ok=True)
    if old is None:
        return _preview_result(
            "tortoise_invalidate", "invalidate",
            found=False, invalidated=False,
            target={"id": id, "corrected_by": corrected_by_id},
            nodes_affected=0, edges_removed=0, edges_added=0,
        )
    sdk._assert_lifecycle_guard(
        corrected_by_id, method="invalidation", role="corrector")
    # #5358: mirror the writer's inverted-window precondition — the SAME
    # shared check `invalidate_point` runs — so the preview cannot report
    # "would invalidate" for an input the write refuses (#4057's contract:
    # a preview over an input the write would reject must reject it too).
    # `_preview_supersede(transfer_edges=False)` reuses this function, so it
    # inherits the check.
    from datetime import datetime, timezone
    sdk._assert_window_start_not_inverted(
        id, datetime.now(timezone.utc).isoformat())  # noqa: UP017
    # The writer is `MATCH (a:Point {id:$new}), (b:Point {id:$old}) MERGE
    # (a)-[:CORRECTS]->(b)` — it binds EVERY matching pair, stamps EVERY
    # matching old node, and the MERGE adds only pairs that lack the edge.
    proj = sdk._get_proj()
    n_old = proj.g.query("MATCH (b:Point {id:$o}) RETURN count(b)",
                        params={"o": id}).result_set[0][0]
    pairs_added = proj.g.query(
        "MATCH (a:Point {id:$n}), (b:Point {id:$o}) "
        "WHERE NOT (a)-[:CORRECTS]->(b) RETURN count(*)",
        params={"n": corrected_by_id, "o": id},
    ).result_set[0][0]
    edges = [{"type": "CORRECTS", "from": corrected_by_id, "to": id}
             for _ in range(pairs_added)]
    return _preview_result(
        "tortoise_invalidate", "invalidate",
        found=True, invalidated=True,
        target={"id": id, "corrected_by": corrected_by_id},
        nodes_affected=n_old,
        nodes_removed=0,
        edges_removed=0,
        edges_added=len(edges),
        status={"id": id, "from": old.get("status") or "live",
                "to": "outdated", "outdated": True},
        edges=edges,
    )


def _preview_family_supersede(sdk, label: str, old_id: str, new_id: str) -> dict:
    """Preview the `:Object`/`:Subject` arm of `tortoise_supersede` (#12914).

    The guards are NOT restated here: this calls ``_supersede_entity(dry_run=True)``,
    which runs every FAMILY-ARM check — same family, not self, source not already
    terminal, successor current + named + unambiguous, no stranded sibling label —
    and skips only the write. A preview that restated them would be the second
    source of truth this lane exists to remove, and a preview that restated them
    WRONG is exactly what the round-3 finding measured (it refused a supersede the
    write accepted).

    ⛔ RESIDUAL (#12914 round-4 P1, filed not fixed): the family WRITE continues
    into ``update_knowledge`` -> ``_update_entity``, whose label-surface guards
    (``refuse_event_lifecycle_state`` on an ``:Event`` row, the ``:Source``
    closed-surface refusal) are NOT part of ``_supersede_entity``'s own checks. On
    the HYBRID shapes ``:Object:Event`` / ``:Subject:Event`` / ``:Object:Source`` /
    ``:Subject:Source`` this preview therefore answers `would supersede` and the
    write refuses. Fail-closed (nothing is written), single-label rows unaffected.

    ``superseded_at`` is the instant the write WOULD stamp; the real write mints its
    own, so a caller must not reserve this value.
    """
    out = sdk._supersede_entity(label, old_id, new_id, dry_run=True)
    return _preview_result(
        "tortoise_supersede", f"family supersede ({label}: status + successor name)",
        found=True, superseded=True, label=label,
        target={"id": old_id, "superseded_by": out["superseded_by"]},
        # ⛔ NOT a hardcoded 1 (#12914 round-4 P2): the family write is a bare
        # `MATCH (n:<label> {id:$id}) SET n += $props`, which binds EVERY row the
        # id names — the same fan-out the Point preview above mirrors instead of
        # hardcoding. Measured on the round-4 head: two `:Object` rows sharing one
        # id, preview said `nodes_affected: 1`, and the write terminalized BOTH.
        nodes_affected=out["rows"], edges_removed=0, edges_added=0,
        superseded_at=out["superseded_at"],
    )


def _preview_supersede(sdk, old_id: str, new_id: str,
                       transfer_edges: bool | None = None) -> dict:
    """Preview `tortoise_supersede`.

    ⛔ THE ARM IS CHOSEN BY THE OLD NODE'S LABEL, EXACTLY AS THE WRITE CHOOSES IT
    (#12914 round-3 finding 2). An `:Object`/`:Subject` takes
    `_preview_family_supersede`; a `:Point` takes the edge walk below. Before this
    the preview was Point-only, so `dry_run=True` refused — with the Point doors'
    `No point <id>` — the very family supersede the write accepts, and the `dry_run`
    contract two functions up ("it runs the same guards, so a rejected input is
    rejected in the preview too") was false in the OTHER direction.

    `transfer_edges=None` (the not-supplied default) is the only value that takes
    either arm; every supplied value keeps its meaning — `False` is the invalidate
    behaviour and reuses that preview, and on a family node anything else is
    REFUSED through the write's own helper rather than restated here.

    On a `:Point`, `transfer_edges=True` enumerates the edges the writer repoints,
    leg by leg:
      * 2a operator -> old, EXCEPT `alreadyDecided` (kept on the dead prior).
        The writer MERGEs (idx-keyed; an idx-less edge merges on the bare
        pattern — #6180): a pre-existing edge at the successor is
        a no-op rather than a second parallel edge, while the two rows
        `create_operator(op, old, [old])` mints (idx 0 and idx 1) stay distinct;
      * 2a-INPUT `(old)-[:INPUT]->(op)` mirrors, ALSO MERGE-backed (#6180). The
        writer transfers each mirror with its operator's support source so the
        successor's why/support chain resolves; they are removed from old and
        created at the successor, but are NOT part of
        `edges_transferred_from_old` (the writer's own counter excludes them);
      * 2a-DIRECT operator-less IMPL/NAND incident to old, excluding operator
        targets. The writer MERGEs, so rows to the same target collapse;
      * 2b the structural rels in `SUPERSEDE_STRUCTURAL_RELS` (imported from
        the writer — sdk.py's own named constant), also MERGEs.
    An edge whose far endpoint IS the successor is delete-only (no phantom
    self-edge) — reported under `edges_dropped`.

    `edges_transferred_from_old` is the writer's own old-side count — on any
    graph with no direct IMPL/NAND self-loop at `old` it equals the number the
    writer reports as `edges_transferred`, and a differential test pins the two
    together there. It is NOT equal when BOTH of two conditions hold: `old`
    carries a direct IMPL/NAND self-loop of type `T`, AND no edge
    `(new)-[r:T]->(old)` of that SAME type already exists. Then the writer is the
    one that over-counts: its out-pass repoints `(old)-[r:T]->(old)` to
    `(new)->(old)` and MERGEs that edge into existence — and the MERGE is typed
    by `rtype`, the self-loop's OWN type (`sdk.py`, `MERGE (new)-[nr:{rtype}]->(t)`) —
    and its in-pass then matches the freshly created edge and delete-onlys it,
    booking one removed edge twice — while this preview dedups the two matches
    and counts the edge ONCE. The TYPE matters: only a same-type edge suppresses
    the divergence, because only a same-type edge collapses that MERGE. Measured
    across all six states (self-loop type x pre-existing edge):

        no pre-existing edge   preview 2  writer 3  DIFFER
        same type              preview 3  writer 3  agree — the MERGE collapses onto
                                                     it and the in-pass delete-onlys
                                                     that pre-existing edge, which this
                                                     preview also counts, under
                                                     `edges_dropped`
        opposite type          preview 3  writer 4  DIFFER — nothing to collapse onto,
                                                     so the out-pass still creates

    Each condition has its own test. This
    value is the accurate one; the self-loop is reported under `edges_dropped`
    with the reason "self-loop on the old node". It counts every PRIMARY row
    the write removes from old, INCLUDING the delete-only rows (`edges_dropped`:
    a self-loop, or a far endpoint that is the successor) that the writer also
    books as "transferred" while creating nothing. The 2a-INPUT
    mirrors are removed from old but excluded from this count (and from
    `edges_transferred`), because the writer's own counter excludes them.
    It is therefore NOT "the edges that arrive at the successor": those are
    `edges_created_at_new` + `edges_already_present_at_new`.
    `edges_remaining_at_old` is the complementary count — the edges incident to
    old that the write neither repoints nor removes (e.g. `related`, `TAGGED`,
    an inbound `CORRECTS`, an `alreadyDecided` operator edge, or a direct
    IMPL/NAND whose far endpoint lacks an id or an epistemic label and
    is therefore preserved at old by the writer — all reported via
    `edges_kept_attached`). Without it a caller cannot read the residual blast
    radius from any field. The `CORRECTS` edge the write ADDS is not included
    (it does not exist yet) — see `corrects_edge`.
    `edges_created_at_new` is the NET-NEW edge count the write creates at the
    successor (MERGE destinations already present are excluded), and
    `edges_already_present_at_new` names those no-ops; both are multiplied by
    `successor_nodes` when a duplicate successor id fans the writer out.
    """
    # ⛔ THE FAMILY ARM IS DECIDED FIRST, BEFORE THE INVALIDATE SHORTCUT (#12914
    # round-3 finding 2). `_preview_invalidate` is a POINT writer, so routing a
    # family node through it answers a Point refusal (`No point <id>`) for an
    # Object the write accepts. The label read is the SAME one the write dispatches
    # on (`_supersession_label`, Point wins a #3311 hybrid tie), and the keyword
    # refusal is the write's OWN helper — never a restatement of its message.
    label = sdk._supersession_label(old_id)
    if label in ("Object", "Subject"):
        sdk._refuse_family_transfer_edges(label, old_id, transfer_edges)
        return _preview_family_supersede(sdk, label, old_id, new_id)
    if transfer_edges is not None and not transfer_edges:
        out = _preview_invalidate(sdk, old_id, new_id)
        out["tool"] = "tortoise_supersede"
        out["would"] = "invalidate (transfer_edges=false)"
        out["transfer_edges"] = False
        return out
    if old_id == new_id:
        raise ValueError("supersede_point: old_id and new_id must differ")
    sdk._assert_lifecycle_guard(old_id, method="supersession", role="source")
    sdk._assert_lifecycle_guard(new_id, method="supersession", role="target")
    proj = sdk._get_proj()
    from tortoise.security import validate_rel_type

    # #18001 record-armed preview parity: mirror the writer's read-only closure
    # repair checks (fail closed on truncation/timeout/error) and build the
    # record incident edges absent from the hot cache (cold old point or cold
    # far endpoint). Those overlay edges enter the same leg classification
    # below so preview counts match the real supersede.
    record_read, successor_read = sdk._preview_supersede_cache_repair(
        proj, old_id, new_id,
    )
    record_nodes: dict[tuple[str, str], Any] = {}
    overlay_2a: list[tuple] = []
    overlay_input: list[tuple] = []
    overlay_direct: list[tuple] = []
    overlay_struct: list[tuple] = []
    record_overlay_count = 0
    if record_read is not None:
        record_nodes = {(n.label, n.key): n for n in record_read.nodes}

        from tortoise.cache_projection import KEY_PROPERTY, hygiene_relations

        def _record_props(label: str, key: str) -> dict:
            node = record_nodes.get((label, key))
            return dict(getattr(node, "props", None) or {})

        def _graph_internal_id(label: str, key: str):
            """Resolve a record endpoint to its resident graph node id, when
            present, so overlay MERGE destinations compare against the graph's
            own pre_out/pre_in keys (internal ids) instead of synthetic tags."""
            prop = KEY_PROPERTY.get(label)
            if not isinstance(key, str) or not key or not prop:
                return None
            rows = proj.g.query(
                f"MATCH (n:{label} {{{prop}:$key}}) RETURN ID(n) LIMIT 1",
                params={"key": key},
            ).result_set
            if rows:
                return rows[0][0]
            if label == "Source":
                rows = proj.g.query(
                    "MATCH (n:Source {url:$key}) RETURN ID(n) LIMIT 1",
                    params={"key": key},
                ).result_set
                if rows:
                    return rows[0][0]
            return None

        def _record_is_operator(label: str, key: str) -> bool:
            props = _record_props(label, key)
            return bool(props.get("is_operator")) or (
                props.get("op_type") is not None)

        def _label_from_list(labels) -> str | None:
            for candidate in ("Point", "Subject", "Object", "Event",
                              "Source", "Session"):
                if candidate in (labels or ()):
                    return candidate
            return None

        def _edge_sig(rel_type, src_label, src_key, tgt_label, tgt_key, idx):
            idx_key = (
                (0 if idx is None else idx)
                if rel_type in ("IMPL", "NAND", "hasPart", "INPUT") else None
            )
            return (rel_type, src_label, src_key,
                    tgt_label, tgt_key, idx_key)

        graph_sigs = set()
        for row in proj.g.query(
            "MATCH (o:Point {id:$old})-[r]-() "
            "WITH r, startNode(r) AS s, endNode(r) AS t "
            "RETURN type(r), labels(s), "
            "coalesce(s.id, s.eventId, s.name, s.url), "
            "labels(t), coalesce(t.id, t.eventId, t.name, t.url), r.idx",
            params={"old": old_id},
        ).result_set:
            g_type, s_labels, s_key, t_labels, t_key, g_idx = row
            if g_type in ("HAS_KIND", "HAS_GENRE"):
                continue
            s_lbl = _label_from_list(s_labels)
            t_lbl = _label_from_list(t_labels)
            if s_lbl is None or t_lbl is None:
                continue
            graph_sigs.add(_edge_sig(
                g_type, s_lbl, s_key, t_lbl, t_key, g_idx))

        for rel in hygiene_relations(record_read.nodes, record_read.relations):
            if rel.rel_type in ("HAS_KIND", "HAS_GENRE"):
                continue
            sig = _edge_sig(
                rel.rel_type, rel.src_label, rel.src_key,
                rel.tgt_label, rel.tgt_key, rel.idx)
            if sig in graph_sigs:
                continue
            validate_rel_type(rel.rel_type)
            record_overlay_count += 1
            rid = ("record", rel.rel_type, rel.src_label, rel.src_key,
                   rel.tgt_label, rel.tgt_key, rel.idx)
            src_is_old = (rel.src_label == "Point"
                          and rel.src_key == old_id)
            tgt_is_old = (rel.tgt_label == "Point"
                          and rel.tgt_key == old_id)
            if (rel.rel_type == "INPUT" and src_is_old
                    and _record_is_operator(rel.tgt_label, rel.tgt_key)):
                overlay_input.append((
                    rel.tgt_key, rel.idx,
                    _record_props(rel.tgt_label, rel.tgt_key).get("label"),
                    rid,
                ))
            elif (tgt_is_old
                  and rel.rel_type in ("IMPL", "NAND", "hasPart")
                  and _record_is_operator(rel.src_label, rel.src_key)):
                overlay_2a.append((
                    rel.src_key, rel.rel_type, rel.idx,
                    _record_props(rel.src_label, rel.src_key).get("label"),
                    rid,
                ))
            elif rel.rel_type in ("IMPL", "NAND") and (src_is_old or tgt_is_old):
                if src_is_old and tgt_is_old:
                    direction = "out"
                    far_label, far_key = "Point", old_id
                elif src_is_old:
                    direction = "out"
                    far_label, far_key = rel.tgt_label, rel.tgt_key
                else:
                    direction = "in"
                    far_label, far_key = rel.src_label, rel.src_key
                if not _record_is_operator(far_label, far_key):
                    far_internal = _graph_internal_id(far_label, far_key)
                    if far_internal is None:
                        far_internal = ("record", far_label, far_key)
                    overlay_direct.append((
                        direction, rel.rel_type, far_key, (far_label,),
                        far_internal, rid,
                    ))
            elif rel.rel_type in SUPERSEDE_STRUCTURAL_RELS and src_is_old:
                tgt_internal = _graph_internal_id(rel.tgt_label, rel.tgt_key)
                if tgt_internal is None:
                    tgt_internal = ("record-target", rel.tgt_label, rel.tgt_key)
                overlay_struct.append((
                    rel.rel_type, rel.tgt_label, rel.tgt_key,
                    tgt_internal, rid))

    created: list[dict] = []   # net-new 2a operator edges only (that leg is MERGE-backed;
                              # 2a-INPUT net-new lives in `mirror_created`, the
                              # 2a-DIRECT/2b legs in `merged` until split below)
    merged: list[tuple] = []   # (merge_key, edge) — MERGE-backed legs
    dropped: list[dict] = []
    kept: list[dict] = []
    # Edges already present at the successor — a MERGE on them is a no-op, so
    # they are NOT net-new. `mirror_*` are the 2a-INPUT leg's (#6180); they
    # are counted in `edges_created_at_new`/`edges` but NOT in
    # `edges_transferred_from_old`, which mirrors the writer's own primary-edge
    # counter (INPUT mirrors ride along uncounted — see sdk.supersede_point).
    typed_present: list[dict] = []
    mirror_created: list[dict] = []
    mirror_present: list[dict] = []
    # INTERNAL ids of every edge the write removes from old (repointed OR
    # delete-only). Set-keyed so an edge matched by two passes is handled once;
    # `edges_remaining_at_old` is the incident count minus this set.
    handled_old_edge_ids: set = set()

    # Pre-existing operator edges/INPUT mirrors at the successor, keyed on the
    # operator's LOGICAL id — the writer's 2a/2a-INPUT MERGEs are per-operator
    # (the typed edge, idx-keyed, plus the reverse INPUT mirror), so one
    # operator's existing edge must not mark another operator's as present.
    # `idx` rides the key (the writer's MERGE pattern carries it), so the two
    # edges `create_operator(op, old, [old])` mints (idx 0 and idx 1) stay
    # distinct.
    pre_op_out = {(r[0], r[1], r[2]) for r in proj.g.query(
        "MATCH (op:Point {is_operator:true})-[r]->(new:Point {id:$n}) "
        "RETURN op.id, type(r), r.idx",
        params={"n": new_id}).result_set}
    pre_op_in = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (new:Point {id:$n})-[r:INPUT]->(op:Point {is_operator:true}) "
        "RETURN op.id, r.idx",
        params={"n": new_id}).result_set}
    # #6180 null-idx class: the writer MERGEs an idx-less edge on the BARE
    # pattern, which matches a same-type edge at ANY idx — so a null-idx row is
    # "already present" when the successor carries that operator edge at all.
    pre_op_out_any = {(a, b) for (a, b, _idx) in pre_op_out}
    pre_op_in_any = {a for (a, _idx) in pre_op_in}

    # #14894: operators the writer will NOT re-point because moving old→new
    # would leave new_id occupying more than one slot (a collapsed two-sided
    # relation). Their edges stay on the superseded prior as provenance.
    _cand_rows = proj.g.query(
        "MATCH (op:Point)-[r]-(old:Point {id:$old_id}) "
        "WHERE (op.is_operator = true OR op.op_type IS NOT NULL) "
        "RETURN DISTINCT op.id",
        params={"old_id": old_id},
    ).result_set
    _cand_ops = {row[0] for row in _cand_rows if isinstance(row[0], str)}
    _cand_ops |= {row[0] for row in overlay_2a}
    _cand_ops |= {row[0] for row in overlay_input}
    _slot_rows = (list(proj.g.query(
        "MATCH (op:Point) WHERE op.id IN $op_ids "
        "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
        "WITH op "
        "MATCH (op)-[r]-(p) "
        "WHERE (p.id = $old_id OR p.id = $new_id) "
        "AND type(r) IN ['IMPL','NAND','hasPart','coherence','INPUT'] "
        "RETURN op.id, p.id, r.idx, type(r)",
        params={"op_ids": sorted(_cand_ops), "old_id": old_id,
                "new_id": new_id},
    ).result_set) if _cand_ops else [])
    _slot_rows.extend(
        (op_id, old_id, idx, rtype)
        for op_id, rtype, idx, _lbl, _rid in overlay_2a)
    _slot_rows.extend(
        (op_id, old_id, idx, "INPUT")
        for op_id, idx, _lbl, _rid in overlay_input)
    _slots: dict = {}
    _typed_pairs: set[tuple[str, str]] = set()
    for _op_id, _pid, _idx, _rtype in _slot_rows:
        _slots.setdefault(_op_id, {}).setdefault(_pid, set()).add(_idx)
        if _rtype != "INPUT":
            _typed_pairs.add((_op_id, _pid))

    def _would_collapse(_op_id: str, _by_node: dict) -> bool:
        _new_idxs = _by_node.get(new_id, set())
        if not _new_idxs:
            return False
        if ((_op_id, old_id) not in _typed_pairs
                and (_op_id, new_id) not in _typed_pairs):
            return False
        _union = _by_node.get(old_id, set()) | _new_idxs
        return (0 in _union
                and any(_i is not None and _i != 0 for _i in _union))
    collapsed_ops = {
        _op_id for _op_id, _by_node in _slots.items()
        if _would_collapse(_op_id, _by_node)
    }

    # 2a — operator edges. The writer validates every relationship type BEFORE
    # any mutation (a raw/imported undeclared type is an injection primitive),
    # so the preview validates too. The writer MERGEs (idx-keyed), so an edge
    # the successor already carries is a no-op rather than a net-new one.
    two_a_rows = list(proj.g.query(
        "MATCH (op:Point {is_operator:true})-[r]->(o:Point {id:$old}) "
        "RETURN op.id, type(r), r.idx, op.label, ID(r)",
        params={"old": old_id},
    ).result_set) + overlay_2a
    for op_id, rtype, idx, op_label, op_rid in two_a_rows:
        validate_rel_type(rtype)
        if op_label == "alreadyDecided":
            kept.append({"type": rtype, "from": op_id, "to": old_id,
                         "reason": "alreadyDecided stays on the superseded prior"})
        elif op_id in collapsed_ops:
            kept.append({"type": rtype, "from": op_id, "to": old_id,
                         "reason": "re-pointing would collapse a two-sided "
                                   "relation onto one endpoint — stays on the "
                                   "superseded prior as provenance"})
        else:
            edge = {"type": rtype, "from": op_id, "to": new_id}
            present = ((op_id, rtype) in pre_op_out_any if idx is None
                       else (op_id, rtype, idx) in pre_op_out)
            (typed_present if present else created).append(edge)
            handled_old_edge_ids.add(op_rid)

    # 2a-INPUT (#6180) — the writer transfers the operator's reverse INPUT
    # mirror with its typed edge (`(support)-[:INPUT]->(operator)` is the
    # support source why.py reads). MERGE, so a mirror already at the successor
    # is a no-op. alreadyDecided operators keep their INPUT on the dead prior,
    # mirroring 2a.
    two_a_input_rows = list(proj.g.query(
        "MATCH (o:Point {id:$old})-[r:INPUT]->(op:Point {is_operator:true}) "
        "RETURN op.id, r.idx, op.label, ID(r)",
        params={"old": old_id},
    ).result_set) + overlay_input
    for op_id, idx, op_label, op_rid in two_a_input_rows:
        if op_label == "alreadyDecided":
            # #6180: the retained mirror must be VISIBLE in the kept set, like
            # 2a's typed branch — the writer keeps it on the dead prior, and a
            # caller enumerating edges + edges_kept_attached otherwise cannot
            # see it at all (only edges_remaining_at_old reflects it).
            kept.append({"type": "INPUT", "from": old_id, "to": op_id,
                         "reason": "alreadyDecided keeps its INPUT on the "
                                   "superseded prior"})
            continue
        if op_id in collapsed_ops:
            kept.append({"type": "INPUT", "from": old_id, "to": op_id,
                         "reason": "re-pointing would collapse a two-sided "
                                   "relation onto one endpoint — stays on the "
                                   "superseded prior as provenance"})
            continue
        edge = {"type": "INPUT", "from": new_id, "to": op_id}
        present = (op_id in pre_op_in_any if idx is None
                   else (op_id, idx) in pre_op_in)
        (mirror_present if present else mirror_created).append(edge)
        handled_old_edge_ids.add(op_rid)

    # #4021 parity — a window whose resolved END precedes the predecessor's own
    # validFrom is refused by the writer before it mutates anything, so the
    # preview must refuse it too (a `dry_run` that reports success on a write
    # that will raise is the fail-open direction of the same defect).
    # The writer validates relationship types before checking the window.
    old_rows = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN n.validFrom",
        params={"id": old_id},
    ).result_set
    new_rows = proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN n.validFrom, n.createdAt",
        params={"id": new_id},
    ).result_set
    old_seed = record_nodes.get(("Point", old_id))
    new_seed = record_nodes.get(("Point", new_id))
    if successor_read is not None:
        new_seed = next(
            (node for node in successor_read.nodes
             if node.label == "Point" and node.key == new_id),
            new_seed,
        )

    if old_seed is not None and (not old_rows or "validFrom" in old_seed.props):
        old_rows = [[old_seed.props.get("validFrom")]]
    if new_seed is not None:
        cached_start, cached_created_at = new_rows[0] if new_rows else (None, None)
        new_rows = [[
            new_seed.props.get("validFrom", cached_start),
            new_seed.props.get("createdAt", cached_created_at),
        ]]
    if old_rows and new_rows:
        _supersede_window_end(
            old_id=old_id, new_id=new_id,
            old_vfs=[row[0] for row in old_rows],
            valid_from=None,
            stored_vf=new_rows[0][0],
            successor_created_at=new_rows[0][1],
            now=_now_iso(),
        )
    succ_rows = proj.g.query("MATCH (n:Point {id:$id}) RETURN ID(n)",
                            params={"id": new_id}).result_set
    # 2b's self-edge guard mirrors the writer EXACTLY: the writer compares the
    # structural target against EVERY successor node (#7822) — point ids are
    # not unique, so the writer's MERGE binds every node carrying `new_id` and
    # a scalar read protected only the server's first row, minting the phantom
    # self-edge at the LATER successor nodes. `succ_count` models the writer's
    # MATCH fan-out.
    succ_internals = {r[0] for r in succ_rows}
    succ_count = max(len(succ_rows), 1)
    # Pre-existing edges at the successor: the MERGE-backed legs collapse into
    # an edge that is already there, so it is NOT net-new ("edges that would
    # transfer" must not claim a delta the write will not make). SDK-reachable
    # input: `new` already carrying an edge to the same destination.
    pre_out = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (new:Point {id:$n})-[r]->(t) RETURN type(r), ID(t)",
        params={"n": new_id}).result_set}
    pre_in = {(r[0], r[1]) for r in proj.g.query(
        "MATCH (t)-[r]->(new:Point {id:$n}) RETURN type(r), ID(t)",
        params={"n": new_id}).result_set}

    # 2a-DIRECT — operator-less IMPL/NAND, both directions. The writer's
    # exclusion set is built from the far LOGICAL ids (a far node sharing an
    # operator's id is excluded even if it is not itself an operator). Its
    # repoint MERGE anchors on the label that ACTUALLY resolved each endpoint
    # (#8622 / #7902): a direct IMPL/NAND may connect ANY two of
    # :Point/:Subject/:Object/:Event (owner ruling #7813), so a far endpoint
    # also needs a usable id. Without both, it cannot be re-anchored,
    # and since #18001 the writer
    # PRESERVES that old edge (no delete, no repoint descriptor) — reported as
    # kept_attached / still remaining at old, not dropped.
    seen_direct: set = set()
    for direction in ("out", "in"):
        if direction == "out":
            dq = ("MATCH (o:Point {id:$old})-[r:IMPL|NAND]->(t) "
                  "RETURN type(r), t.id, ID(t), labels(t), ID(r)")
        else:
            dq = ("MATCH (t)-[r:IMPL|NAND]->(o:Point {id:$old}) "
                  "RETURN type(r), t.id, ID(t), labels(t), ID(r)")
        direct_rows = list(proj.g.query(dq, params={"old": old_id}).result_set)
        direct_rows.extend(
            (rtype, tid, t_internal, t_labels, rid)
            for d, rtype, tid, t_labels, t_internal, rid in overlay_direct
            if d == direction)
        far_ids = [row[1] for row in direct_rows]
        op_ids = {r[0] for r in proj.g.query(
            "MATCH (p:Point) WHERE p.id IN $ids "
            "AND coalesce(p.is_operator,false) = true RETURN p.id",
            params={"ids": far_ids}).result_set} if far_ids else set()
        for rtype, tid, t_internal, t_labels, rid in direct_rows:
            if rid in seen_direct:
                continue  # a self-loop is matched by BOTH passes
            seen_direct.add(rid)
            if tid in op_ids:
                continue  # operator target — owned by 2a, never repointed
            if tid == old_id:
                handled_old_edge_ids.add(rid)
                dropped.append({"type": rtype, "other": tid,
                                "reason": "self-loop on the old node — its repoint is "
                                          "undone by the writer's in-pass delete-only"})
            elif tid == new_id:
                handled_old_edge_ids.add(rid)
                dropped.append({"type": rtype, "other": tid,
                                "reason": "far endpoint IS the successor — delete-only"})
            elif tid in (None, "") or not (set(t_labels or ()) & set(EPISTEMIC_LABELS)):
                # #8622: the writer transferred this edge before #8622 only
                # when the far endpoint was a :Point. It now resolves the
                # label that carries an epistemic endpoint and transfers it —
                # so a non-Point epistemic endpoint is NOT a drop. A far
                # endpoint carrying none of the four cannot be re-anchored;
                # since #18001 the writer leaves that old edge in place (no
                # delete, no repoint descriptor), so it is kept_attached and
                # still counted by edges_remaining_at_old.
                kept.append({
                    "type": rtype,
                    "from": old_id if direction == "out" else tid,
                    "to": tid if direction == "out" else old_id,
                    "reason": ("repoint cannot be anchored; old edge preserved"
                               if tid in (None, "") else
                               "far endpoint carries none of "
                               ":Point/:Subject/:Object/:Event — the repoint "
                               "cannot be anchored; old edge preserved"),
                })
            else:
                handled_old_edge_ids.add(rid)
                merged.append((
                    (rtype, direction, t_internal),
                    {"type": rtype,
                     "from": new_id if direction == "out" else tid,
                     "to": tid if direction == "out" else new_id},
                ))

    # 2b — structural rels (the writer's own constant — never a local copy).
    for rel in SUPERSEDE_STRUCTURAL_RELS:
        graph_struct_rows = list(proj.g.query(
            f"MATCH (o:Point {{id:$old}})-[r:{rel}]->(t) "
            "RETURN type(r), coalesce(t.id,t.eventId,t.name,t.url), ID(t), ID(r)",
            params={"old": old_id},
        ).result_set)
        for rtype, tid, t_internal, rid in graph_struct_rows:
            handled_old_edge_ids.add(rid)
            if t_internal in succ_internals:
                dropped.append({"type": rtype, "other": tid or new_id,
                                "reason": "far endpoint IS the successor — delete-only"})
            else:
                merged.append(((rtype, "out", t_internal),
                               {"type": rtype, "from": new_id, "to": tid}))
        for rel_name, tgt_label, tgt_key, t_internal, rid in overlay_struct:
            if rel_name != rel:
                continue
            handled_old_edge_ids.add(rid)
            if ((tgt_label == "Point" and tgt_key == new_id)
                    or t_internal in succ_internals):
                dropped.append({"type": rel, "other": tgt_key or new_id,
                                "reason": "far endpoint IS the successor — delete-only"})
            else:
                merged.append(((rel, "out", t_internal),
                               {"type": rel, "from": new_id, "to": tgt_key}))

    # Collapse ONLY the MERGE-backed legs, keyed on the far node's INTERNAL id
    # (the writer MERGEs by node identity, not by logical id).
    seen: set = set()
    merged_final: list[tuple] = []
    for key, edge in merged:
        if key in seen:
            continue
        seen.add(key)
        merged_final.append((key, edge))
    # A MERGE destination that already exists at the successor is a no-op.
    created_edges: list[dict] = list(created) + mirror_created
    already_present: list[dict] = list(typed_present) + mirror_present
    for (rtype, direction, t_internal), edge in merged_final:
        present = ((rtype, t_internal) in pre_out if direction == "out"
                   else (rtype, t_internal) in pre_in)
        (already_present if present else created_edges).append(edge)
    # Primary-edge old-side count, mirroring the writer's own
    # `edges_transferred`. The 2a-INPUT mirrors are removed from old (they ride
    # `handled_old_edge_ids` below) but are NOT counted here — the writer does
    # not count them either (see sdk.supersede_point).
    removed_raw = (len(created) + len(typed_present)
                   + len(merged) + len(dropped))
    # The writer's status write is a bare `MATCH (n:Point {id:$id}) SET …` — it
    # binds EVERY matching node (no cardinality guard), which is exactly what
    # `_preview_invalidate` already counts as `n_old`. Mirror it instead of
    # hardcoding 1.
    n_old = proj.g.query("MATCH (n:Point {id:$old}) RETURN count(n)",
                         params={"old": old_id}).result_set[0][0]
    if (n_old == 0 and record_read is not None
            and ("Point", old_id) in record_nodes):
        n_old = 1
    # Every edge still incident to old after the write removes the handled set.
    # The writer ADDS only `(new)-[:CORRECTS]->(old)` (reported separately), and
    # that edge does not exist yet, so it is correctly absent here.
    incident_at_old = proj.g.query(
        "MATCH (o:Point {id:$old})-[r]-() "
        "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
        "RETURN count(r)",
        params={"old": old_id},
    ).result_set[0][0] + record_overlay_count
    return _preview_result(
        "tortoise_supersede", "supersede",
        found=True,
        transfer_edges=True,
        target={"old_id": old_id, "new_id": new_id},
        nodes_affected=n_old,
        nodes_removed=0,
        edges_transferred_from_old=removed_raw,
        edges_remaining_at_old=incident_at_old - len(handled_old_edge_ids),
        edges_created_at_new=len(created_edges) * succ_count,
        edges_already_present_at_new=len(already_present) * succ_count,
        successor_nodes=succ_count,
        edges_transferred=removed_raw,
        edges=created_edges + already_present,
        edges_dropped=dropped,
        edges_kept_attached=kept,
        corrects_edge={"type": "CORRECTS", "from": new_id, "to": old_id},
        status={"id": old_id, "to": "superseded", "outdated": True},
    )


# ── Tool Registry Adapter (#454) — registration (module bottom) ──
# Executes after EVERY module-level tool function definition above, so the
# handlers dict covers the whole registry: the seven onboarding tools and
# tortoise_session_capture used to be logged "no handler — skipped" (they
# were defined after this block's old mid-module position) — #2210.
# Wave 3B.3: widen only the served signature metadata (omitted choice ->
# None). `served_attributes` hashes __defaults__/__annotations__, not
# __signature__, so the frozen manifest's registered-handler fingerprint is
# unchanged while the MCP inputSchema can advertise the optional opening.
_wq_params = [
    p.replace(default=None) if _name == "choice" else p
    for _name, p in inspect.signature(tortoise_write_question)
    .parameters.items()
]
tortoise_write_question.__signature__ = inspect.signature(
    tortoise_write_question).replace(parameters=_wq_params)

# ── MCP v2 core handlers (#17543) ───────────────────────────────────────────
# Capture the legacy readers before replacing the module-level names: the new
# surface is a clean break, but the old request helpers still resolve here.
_legacy_tortoise_get = globals().get("tortoise_get")
_legacy_tortoise_search = globals().get("tortoise_search")
from tortoise import mcp_v2 as _mcp_v2  # noqa: E402

globals().update(_mcp_v2.CORE_HANDLERS)

from tortoise.tool_registry import TOOL_REGISTRY, FastMCPAdapter  # noqa: E402

_adapter = FastMCPAdapter(mcp)
_adapter.register_all(TOOL_REGISTRY, {
    t.name: globals()[t.name]
    for t in TOOL_REGISTRY
    if t.name in globals()
})


# ── Retired names (#3883): a removed name RESOLVES and WARNS ────────────────
# #3836 (b): when a name is retired, a caller still gets an answer and is TOLD the
# name is retired, naming the replacement. A silent "tool not found" is not
# acceptable — which is why this exists BEFORE any name is retired (#3883 is a
# hard prerequisite for executing the #3863 removals).
#
# A retired name is deliberately NOT a registered component, so it is absent from
# `tools/list` and the advertised surface really does shrink. `_RetiredToolTransform`
# resolves it on `get_tool`, so `tools/call` still works. The shim reuses the
# ORIGINAL handler, so the answer is exactly what the live tool returned (same
# structured content, same inferred output schema); the warning is ADDED, never
# substituted. The warning rides BOTH the result content (so an agent sees it) and
# the result `_meta` (so a client can read it).


def _retired_warning(spec: Any) -> dict[str, Any]:
    """The machine-readable warning carried on the result and on the tool itself."""
    # The declared `sdk_method` is published only when it actually resolves. Five
    # registry entries declare a binding that does not exist (the #3838 drift), and
    # the generated doc marks them `~~method~~ (no such method)`; the runtime warning
    # is a machine-readable payload, so it must not assert as fact what the doc
    # calls out as a false declaration.
    from tortoise.sdk import TortoiseSDK

    declared = spec.sdk_method or None
    resolved = declared if declared and hasattr(TortoiseSDK, declared) else None
    return {
        "name": spec.name,
        "retired": True,
        "use_instead": spec.retired_use_instead,
        "sdk_method": resolved,
        "sdk_method_exists": resolved is not None,
        "message": (
            f"RETIRED TOOL: `{spec.name}` has been retired from the Tortoise MCP "
            f"surface. It still answers, but it is no longer advertised. Call "
            f"`{spec.retired_use_instead}` instead (#3883)."
        ),
    }


def _warn_retired_result(base: Any, spec: Any) -> Any:
    """The result the live tool produced, plus a warning that the name is retired."""
    from fastmcp.tools.base import ToolResult
    from mcp.types import TextContent

    if not isinstance(base, ToolResult):
        return base

    warning = _retired_warning(spec)
    meta = dict(base.meta or {})
    tortoise_meta = meta.get("tortoise")
    meta["tortoise"] = {
        **(tortoise_meta if isinstance(tortoise_meta, dict) else {}),
        "retired": warning,
    }
    # The warning goes LAST, not first: the payload stays `content[0]` and
    # `structured_content` is untouched, so a caller that reads the payload — the
    # normal path — is byte-identical to the live tool. Only a caller of the
    # RETIRED name sees the extra block, and seeing it is the point (#3883).
    return ToolResult(
        content=[*base.content, TextContent(type="text", text=warning["message"])],
        structured_content=base.structured_content,
        meta=meta,
        is_error=base.is_error,
    )


def build_retired_tools(retired_registry: list[Any], handlers: dict[str, Any]) -> dict[str, Any]:
    """Build the retired-name shims: same schema, same answer, plus a warning."""
    import functools

    from fastmcp.tools import FunctionTool

    def _make_shim(original: Any, base: Any, spec: Any) -> Any:
        # A factory, not a loop-local closure: a bare `def` inside the loop would
        # capture the LOOP variable and every shim would call the last handler.
        @functools.wraps(original)
        def retired_fn(*args, **kwargs):
            return _warn_retired_result(
                base.convert_result(original(*args, **kwargs)), spec
            )

        return retired_fn

    shims: dict[str, Any] = {}
    for spec in retired_registry:
        original = handlers.get(spec.name)
        if original is None:
            continue
        # `base` is the tool this name WOULD have been, so `convert_result` yields
        # byte-identical structured output (incl. the `x-fastmcp-wrap-result`
        # envelope for list-returning handlers).
        base = FunctionTool.from_function(
            original, name=spec.name,
            description=spec.description, annotations=spec.annotations,
        )
        retired_fn = _make_shim(original, base, spec)
        retired_fn.__doc__ = (
            f"RETIRED — use {spec.retired_use_instead}. {spec.description}"
        )
        shims[spec.name] = FunctionTool.from_function(
            retired_fn, name=spec.name, description=retired_fn.__doc__,
            annotations=spec.annotations,
            meta={"tortoise": {"retired": _retired_warning(spec)}},
        )
    return shims


from fastmcp.server.transforms import Transform  # noqa: E402


class _RetiredToolTransform(Transform):
    """Serve retired names on `get_tool` (with a warning) without advertising them.

    `list_tools` strips them so the advertised surface shrinks; `get_tool` falls
    back to the shim when no live tool owns the name. The v2 clean break registers
    no shims; this class remains as the retired-name shape for the surface gate.
    """

    def __init__(self, shims: dict[str, Any]) -> None:
        self._shims = dict(shims)

    async def list_tools(self, tools: Any) -> Any:
        return [t for t in tools if getattr(t, "name", None) not in self._shims]

    async def get_tool(self, name: str, call_next: Any, *, version: Any = None) -> Any:
        tool = await call_next(name, version=version)
        if tool is not None:
            return tool
        return self._shims.get(name)


from fastmcp.exceptions import ToolError as _V2ToolError  # noqa: E402


def _populate_removed_messages() -> dict[str, str]:
    """Complete the removed-name catalogue (all 29 live + 83 retired pre-v2 names)."""
    from tortoise.mcp_v2 import REMOVED_TOOL_MESSAGES, _removed
    try:
        import tortoise.tool_registry as _tr
        old_names = [t.name for t in getattr(_tr, "_ENTRY_DECLARATIONS", [])]
        old_names += list(getattr(_tr, "RETIRED_USE_INSTEAD", {}) or {})
        live_core = set(_mcp_v2.CORE_TOOLS)
        for old in set(old_names):
            if old in live_core or old in REMOVED_TOOL_MESSAGES:
                continue
            target = (getattr(_tr, "RETIRED_USE_INSTEAD", {}) or {}).get(old)
            if not target:
                target = (
                    "tortoise_search / tortoise_get / tortoise_explore / tortoise_ingest "
                    "or tortoise_discover_tools for the deferred toolsets"
                )
            _removed(old, target)
    except Exception:
        pass
    return REMOVED_TOOL_MESSAGES


_REMOVED_TOOL_MESSAGES = _populate_removed_messages()


def _make_removed_tool(name: str, message: str):
    """A non-advertised tool that raises the actionable removal error."""
    from fastmcp.tools import FunctionTool

    def _removed_call(**kwargs):
        raise _V2ToolError(message)

    return FunctionTool(
        name=name,
        description=message,
        parameters={"type": "object", "additionalProperties": True},
        fn=_removed_call,
    )


_REMOVED_TOOLS_CACHE: dict[str, Any] = {}


def _removed_tool(name: str):
    if name not in _REMOVED_TOOL_MESSAGES:
        return None
    tool = _REMOVED_TOOLS_CACHE.get(name)
    if tool is None:
        tool = _make_removed_tool(name, _REMOVED_TOOL_MESSAGES[name])
        _REMOVED_TOOLS_CACHE[name] = tool
    return tool


_DEFERRED_TOOL_CACHE: dict[str, Any] = {}


def _deferred_tool(name: str):
    """Build the FastMCP Tool for one deferred Layer-2 tool (lazy)."""
    tool = _DEFERRED_TOOL_CACHE.get(name)
    if tool is not None:
        return tool
    spec = _mcp_v2.DEFERRED_TOOLS.get(name)
    if spec is None:
        return None
    from fastmcp.tools import FunctionTool

    from tortoise.tool_registry import annotations_for_risk

    handler = spec.handler
    if spec.name == "configure_workspace_source":
        handler = _mcp_v2._configure_workspace_source_async
    elif handler is not None:
        import functools as _functools
        _orig_handler = handler

        @_functools.wraps(_orig_handler)
        def handler(**kwargs):
            _gate = _mcp_v2._transport_gate()
            if _gate is not None:
                return _gate
            return _orig_handler(**kwargs)
    tool = FunctionTool.from_function(
        handler,
        name=spec.name,
        description=spec.description,
        annotations=annotations_for_risk(spec.risk, spec.idempotent),
    )
    tool = tool.model_copy(update={"parameters": spec.parameters})
    cls = globals().get(
        "_WriteLaneFunctionTool"
        if spec.risk in ("write", "destructive", "admin")
        else "_ReadLaneFunctionTool")
    if cls is not None:
        tool.__class__ = cls
    _DEFERRED_TOOL_CACHE[name] = tool
    return tool


def _requested_toolsets() -> set[str]:
    """The `?toolsets=core,author,decide` profile for the current HTTP request."""
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
        raw = req.query_params.get("toolsets")
    except Exception:
        return set()
    if not raw:
        return set()
    return {part.strip().lower() for part in str(raw).split(",") if part.strip()}


class _MCPV2Transform(Transform):
    """Advertise the 8-tool core by default; defer Layer 2 toolsets behind
    `?toolsets=` / discovery. Removed pre-v2 names resolve to an actionable error."""

    async def list_tools(self, tools: Any) -> Any:
        base = list(tools)
        requested = _requested_toolsets()
        if not requested:
            return [t for t in base if getattr(t, "name", None) not in _mcp_v2.DEFERRED_TOOLS]
        all_on = "all" in requested or "*" in requested
        names = []
        for spec in _mcp_v2.DEFERRED_TOOLS.values():
            if all_on or spec.toolset in requested:
                tool = _deferred_tool(spec.name)
                if tool is not None:
                    names.append(tool)
        existing = {getattr(t, "name", None) for t in base}
        return [t for t in base if getattr(t, "name", None) not in _mcp_v2.DEFERRED_TOOLS] + [
            t for t in names if t.name not in existing
        ]

    async def get_tool(self, name: str, call_next: Any, *, version: Any = None) -> Any:
        tool = await call_next(name, version=version)
        if tool is not None:
            return tool
        deferred = _deferred_tool(name)
        if deferred is not None:
            return deferred
        return _removed_tool(name)


if not getattr(mcp, "_mcp_v2_transform_registered", False):
    mcp.add_transform(_MCPV2Transform())
    mcp._mcp_v2_transform_registered = True


# ── Read-only tortoise:// MCP Resources (human @-mentions, AD-6g) ────────────
def _read_resource_scoped(tool_name: str):
    """Scope, transport-gate, resolve-target and read-meter a data resource."""
    from tortoise import mcp_v2 as _v2
    gate = _v2._transport_gate()
    if gate is not None:
        raise PermissionError(str(gate.get("error", "authentication required")))
    _enforce_mcp_tool_scope(tool_name)
    plan = _mcp_auth.plan_graph_target(None, writes=False)
    _mcp_auth.use_graph_target(plan)
    maybe_record_mcp_read(
        tool_name, _current_org_id.get(), _current_org_limits.get())


@mcp.resource("tortoise://overview", mime_type="application/json")
def _tortoise_overview_resource() -> str:
    """Read-only workspace overview for human @-mentions."""
    import json as _json
    try:
        _read_resource_scoped("tortoise_search")
        data = _mcp_v2.graph_overview(section="summary")
    except Exception as exc:
        data = {"error": _scrub_error(str(exc))}
    return _json.dumps(data, default=str, ensure_ascii=False)


@mcp.resource("tortoise://entity/{entity_id}", mime_type="application/json")
def _tortoise_entity_resource(entity_id: str) -> str:
    """Read-only entity/claim view for human @-mentions."""
    import json as _json
    try:
        _read_resource_scoped("tortoise_get")
        data = _mcp_v2.tortoise_get(entity_id)
    except Exception as exc:
        data = {"error": _scrub_error(str(exc))}
    return _json.dumps(data, default=str, ensure_ascii=False)


# ── Wave 3B.3: module-level verb wrappers (post-registration) ────────────
# The FastMCP adapter above registered the byte-identical handler objects whose
# code fingerprints are pinned by the frozen surface manifest. The public
# module-level verbs keep their original behaviour and gain the Wave 3B.3
# refinements here without re-stamping those registered handlers.
_REGISTERED_WRITE_QUESTION = tortoise_write_question
_REGISTERED_LINK_ENTITIES = tortoise_link_entities


def tortoise_write_question(options: Any, evidence: Any,
                            choice: int | None = None,
                            option_entities: Any = None) -> dict:
    """File a QUESTION with its options and evidence (#4282 row 20).

    ``choice=None`` (or omitted) files an OPEN decision Event with the
    ``consideredIn`` menu and zero ``selectedIn`` edges.
    """
    if option_entities is None:
        return tortoise_file_decision(options, evidence, choice)
    return tortoise_file_decision(options, evidence, choice,
                                  option_entities=option_entities)


def tortoise_link_entities(relation: str, from_id: str, to_id: Any = None, *,
                           target_ids: Any = None,
                           operator: Any = None,
                           direction: str | None = None,
                           semantics: str | None = None,
                           confidence: float | None = None,
                           weight: float | None = None,
                           label: str | None = None,
                           batch_id: str | None = None,
                           entity_label: str | None = None,
                           source_kind: str | None = None,
                           promote_source: bool = True,
                           idempotency_key: str | None = None) -> dict:
    """Connect two nodes — the relation decides how (#11609 lane P7, row 19).

    Decision menu/selection predicates (`selectedIn`, `consideredIn`) are plain
    structural edges that can never carry a working operator, so a 1-element
    target LIST (`to_id=[decision_id]`) is routed to the scalar relation arm
    instead of being hijacked into the registered handler's ._create_operator /
    .link_entities operator arm. Everything else delegates unchanged.
    """
    if (isinstance(relation, str)
            and relation.strip().lower() in ("selectedin", "consideredin")):
        parsed = _parse(target_ids if target_ids is not None else to_id)
        if isinstance(parsed, list):
            if len(parsed) != 1:
                return _SafeError({"error": (
                    f"link_entities: {relation!r} is a single-target relation "
                    f"and takes exactly one target, got {len(parsed)}"),
                    "code": ERR_INVALID})
            if operator is True:
                return _SafeError({"error": (
                    f"link_entities: {relation!r} is a plain structural "
                    "decision relation and cannot carry an operator; drop "
                    "operator=true."), "code": ERR_INVALID})
            if target_ids is not None:
                target_ids = parsed[0]
            else:
                to_id = parsed[0]
    _dir_tok = _LINK_ENTITIES_RAW_DIRECTION.set(direction)
    try:
        return _REGISTERED_LINK_ENTITIES(
            relation, from_id, to_id, target_ids=target_ids, operator=operator,
            direction=direction, semantics=semantics, confidence=confidence,
            weight=weight, label=label, batch_id=batch_id,
            entity_label=entity_label, source_kind=source_kind,
            promote_source=promote_source, idempotency_key=idempotency_key)
    finally:
        _LINK_ENTITIES_RAW_DIRECTION.reset(_dir_tok)


_LINK_ENTITIES_RAW_DIRECTION_UNSET = object()
_LINK_ENTITIES_RAW_DIRECTION: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "_link_entities_raw_direction", default=_LINK_ENTITIES_RAW_DIRECTION_UNSET,
)


def _prepare_gated_operator_kwargs(fn: Any, kwargs: dict[str, Any]) -> str:
    """Restore raw caller ``direction`` before ``_create_operator`` runs.

    The frozen registered ``tortoise_link_entities`` operator arm passes
    ``direction=direction or "bidirectional"``, collapsing omitted ``None`` and
    explicit ``""`` onto ``"bidirectional"``. When the post-registration wrapper
    or FastMCP wire dispatch recorded the raw caller ``direction``, restore
    ``_UNSET_DIRECTION`` (for ``None``) or the exact explicit value so
    ``_create_operator`` enforces explicit direction constraints on ``serves``
    without modifying the frozen registered handler.
    """
    op_name = getattr(fn, "__name__", "write")
    if op_name == "_create_operator" and "direction" in kwargs:
        raw_dir = _LINK_ENTITIES_RAW_DIRECTION.get()
        if raw_dir is not _LINK_ENTITIES_RAW_DIRECTION_UNSET:
            from tortoise.sdk import _UNSET_DIRECTION

            kwargs["direction"] = _UNSET_DIRECTION if raw_dir is None else raw_dir
    return op_name

# #9494: baseline the WHOLE startup graph at startup, and hash it (`deep=True`,
# ~36 ms for this repo's 6 MB startup graph — invisible at boot). `monitoring`
# already pulled `code_freshness` in, but `tool_registry`, `mcp_auth`, `quota`
# and the rest load much later in this module body — without this call they would
# only be observed by the first `check()` (a health call, which on a long-lived
# server can be days away), and an edit to them in between would read as clean.
# Measured: 25 of the 58 `tortoise.*` modules a server loads were outside the
# baseline before this. `main()` and `create_http_app` call it again after THEIR
# import blocks, because each imports modules this body has not (e.g.
# `tortoise._embedded`, imported only when `main()` runs).
_code_freshness.observe(deep=True)

# ── bare-host redaction for `_scrub_error` (#43) ──────────────────────────────
#
# ⛔ WHY THESE LIVE HERE, BELOW `_scrub_error` AND ABOVE THE `__main__` GUARD —
# the same reason `live_write.py` carries the #14163 arm-naming helpers. This
# module's line count is itself cited by the prose corpus. Re-measured at this head
# (`git grep -oh -E 'mcp_server\.py:[0-9]+' HEAD -- docs`): 192 occurrences over 56
# files (176 matching lines — a line can carry two cites), 118 distinct addresses.
# The highest docs address is
# `:8137`, and it IS the highest LINE-NUMBER address anywhere in the tree: #15348
# re-keyed both higher ones to symbols (`tests/test_capture_session.py`'s `:10879`
# and `tests/test_13036_capstone_v2.py`'s `:8220`). The SAME PATTERN RUN OVER THE
# WHOLE TREE returns two larger hits, both `served_from:` git shas at `config/surface-manifest.yml:2146,2388`,
# not line numbers; the cite suites grade `sdk.py` rows and symbol-anchored anchors,
# and of THIS file's addresses they re-derive only the `:4568`/`:4676` rows that
# `tests/test_12184_shifted_cites.py` pins by content. Every OTHER address here is
# re-derived by no test, so a shift reddens those rows while every other address past it
# silently points at different code (fresh-context review of #14846, measured: a
# 19-line block at `_scrub_error` moved 35 of them, e.g. the D10 retirement prose
# cited as `:4543`, now at `:4676`).
#
# ⛔ THE INVARIANT IS LINE-COUNT NEUTRALITY ABOVE THIS BLOCK, NOT BYTE-IDENTITY:
# `_scrub_error`'s own body IS rewritten (two lines for two, at `:4003-4004`),
# which is exactly why the COUNT is what has to hold — and nothing mechanically
# checks it, so a comment claiming more than that would read as if something did.
#
# ⛔ AND BELOW THE GUARD IS NOT AN OPTION (finding P1, same review, verified):
# `main()` blocks in `mcp.run(transport="stdio")`, so on `python -m
# tortoise.mcp_server` / `python tortoise/mcp_server.py` the guard runs FIRST and
# anything defined after it is never bound while the server serves — the first
# error through `_scrub_error` (the LAST transform on every MCP error, `_safe`)
# raised `NameError: name '_scrub_error_hosts' is not defined`, replacing the whole
# error surface of that door, this PR's own headline refusal included. The block
# sat there in the first cut of this fix. `test_the_scrub_helpers_are_bound_before
# _the_main_guard` is the instrument: it grades the ORDER, which is the control.
#
# The rule they replace was `(host=|at |to )[\w.-]+`, which has NO word boundary
# before `at`/`to` and no notion of what a host looks like, so it rewrote ordinary
# ENGLISH: a refusal's own instruction came back as ``configured at ***`` (from
# ``at all``) and ``treat *** call`` (from the tail of ``treat this``). Two repo
# tests exist only to keep message wording OUT of those forms — the workaround
# signature — while every message that did not know about it was mangled silently
# (measured 2026-11-29 on the hosted graph's own refusal text).

#: The preposition and the token that follows it, with the token's optional port
#: so `10.0.1.5:6379` is redacted whole — and NOT a trailing full stop, which the
#: old `[\w.-]+` class swallowed: `at all.` tokenised as `all.`, missed the
#: stoplist, and came back `at ***` with the sentence's own terminator
#: deleted — a redaction of prose that IS on the list, contradicting this
#: block's contract, on the last transform before a caller reads the text
#: (#14846 review round 6).
#:
#: ⛔ THE BRACKETED ALTERNATIVE IS SHAPED, NOT "ANYTHING IN BRACKETS" (#14846
#: review round 11). A bracketed token is host-shaped only when it is an IPv6
#: literal, and an IPv6 literal always carries a colon: `[::1]`, `[::ffff:192.0.2.1]
#: (an IPv4-mapped address — dots inside the brackets) and `[fe80::1%eth0]` (a
#: zone id) are addresses, while `at [a] rate` and `at [0]` are prose and must
#: survive. The first cut of this alternative was `\[[0-9a-fA-F:]+\]`, which
#: leaked the dotted and zone-id forms (fail-OPEN, the direction this rule exists
#: to close) while redacting `[a]` and `[0]` (prose eaten). The 5326 decision
#: already counts "a bracketed IPv6 literal" as host-shaped
#: (`docs/scoping/2026-10-11-5326-connection-url-redaction.md:115`), so this is
#: that shape test applied, not a new rule.
#:
#: ⛔ THE COLON TEST IS A LOOKAHEAD, NOT A SECOND QUANTIFIED CLASS (#14846 review
#: round 12, measured). Written as `[0-9A-Fa-f:.]*` `:` `[0-9A-Fa-f:.]*`, the
#: SAME class sits on both sides of a required literal, so every colon in a run
#: is a split point and each split rescans the tail: on the shipped
#: `_scrub_error` with `"at [" + ":"*n` and no closing bracket, n=2000 took
#: 108 ms and n=8000 took 1,977 ms — quadratic. ⛔ THE SLOW FORM IS THIS
#: BRANCH'S OWN, NOT `main`'s, BUT IT IS NOT ROUND 11's EITHER (#14846 round
#: 13, corrected after measurement): round 11 shipped a SINGLE class,
#: `\[[0-9a-fA-F:]+\]`, where the one `+` backtracks one colon at a time — that
#: measured 0.02 / 0.10 / 0.13 ms at n=2,000 / 8,000 / 16,000, i.e. LINEAR. The
#: two-class form above is round 12's, and it measured 83 / 1,250 / 4,906 ms at
#: the same sizes. `main` has no bracket alternative at all (~0.035 ms). So the
#: quadratic form was introduced here, one round later than the comment first
#: said, and an earlier revision of this paragraph claimed round 11 was the
#: slow one — that inverted the measurement this paragraph exists to record.
#: The lookahead: 0.09 / 0.35 / 0.66 ms.
#: `_scrub_error` is the LAST transform on
#: every MCP error (`_safe`) and message text interpolates caller-supplied
#: strings, so a crafted `at [` + a long colon run stalls the error path. The
#: lookahead asks the colon question once, then consumes linearly; the pin is
#: `test_the_bracketed_alternative_does_not_backtrack_quadratically`.
#:
#: ⛔ THERE IS NO `\b` HERE, DELIBERATELY (#14846 review round 3, measured). A
#: boundary is tempting — ``treat this`` matches the `at ` fused inside
#: ``treat`` — but it also stops the rule matching ANY preposition fused to a
#: preceding word, and those positions leak real hosts that `main` masked:
#: ``went into falkordb``, ``written onto cache``, ``that db refused`` all came
#: back unchanged with it. The prose control is the STOPLIST, per token, not a
#: boundary: `at all` → `all`, ``treat this`` → `this`, `what next` → `next`, all
#: exempt by `_SCRUB_PROSE` while the fused-preposition host is still caught
#: (`into` ends in `to`, so `into falkordb` → `into ***`). Measured: with the
#: boundary dropped, every prose row is still unchanged and every host row is
#: still redacted; with it kept, three leak rows returned unchanged.
_SCRUB_AFTER_PREP = (r'(at |to )'
                    r'(\[(?=[0-9A-Fa-f:.]*:)[0-9A-Fa-f:.]*(?:%[\w.-]+)?\](?::\d+)?'
                    r'|[\w-]+(?:\.[\w-]+)*(?::\d+)?)')

#: Prose that may follow `at `/`to ` in a message and must NOT be redacted.
#:
#: ⛔ THE SECOND HALF OF THE FIX IS A STOPLIST, NOT A SHAPE GATE. A single-label
#: service name (`falkordb`, `cache`, `db`) has the SAME shape as an English word,
#: so requiring a dot or a port (the first cut of this fix) silently stopped
#: redacting the fleet's own container/k8s names — which is exactly what a
#: tenant-facing error must not leak, and the leak `docs/scoping/
#: 2026-10-11-5326-connection-url-redaction.md` rejected for the sibling scrubber
#: ("deliberately no dotted-host gate"). So every token IS redacted unless it is
#: on this list: redundancy over recall.
#:
#: Deliberately PROSE AND MESSAGE VOCABULARY — the words a refusal's own
#: instruction uses (`at all`, `at build time`, `to the record`, `at scale`) —
#: never a service label. `write`/`read`/`build`/`deploy`/`compile` are here
#: because they name a MOMENT in our messages (`at write time`), not a host; the
#: boundary is enforced by the direction of the miss, not by the word's class: a
#: word missing from here reads as a host and IS redacted (fail-SAFE), so adding
#: `db`/`cache`/`redis`/`falkordb`/`disk`/`run` to this list is the one edit that
#: re-opens the leak `docs/scoping/2026-10-11-5326-connection-url-redaction.md`
#: rejected — do not make it.
#:
#: ⛔ Every member is a fail-OPEN exemption, so this set IS the control's
#: boundary; both directions are pinned (`at write time` unchanged, `to db`
#: redacted), because an unpinned boundary rots into "the list is function words
#: only, so `db` belongs here".
_SCRUB_PROSE = frozenset({
    'a', 'an', 'any', 'all', 'also', 'least', 'most', 'more',
    'less', 'both', 'each', 'some', 'no', 'not', 'now', 'then',
    'once', 'the', 'this', 'that', 'these', 'those', 'there', 'here',
    'what', 'which', 'who', 'whom', 'when', 'where', 'why', 'how',
    'us', 'we', 'it', 'its', 'them', 'their', 'one', 'two',
    'three', 'zero', 'first', 'last', 'next', 'same', 'only', 'just',
    'times', 'scale', 'speed', 'runtime', 'hand', 'build', 'startup', 'boot',
    'shutdown', 'write', 'read', 'deploy', 'compile', 'best', 'worst', 'minimum',
    'maximum', 'be', 'is', 'are', 'was', 'were', 'been', 'being', 'am', 'does',
    'do', 'did', 'has', 'have', 'had', 'for', 'would', 'could', 'should', 'can',
    'may', 'might', 'must', 'will', 'shall', 'with', 'from', 'and', 'or', 'so',
    'if', 'of', 'in', 'on', 'by', 'as', 'than',
})


def _scrub_error_hosts(msg: str) -> str:
    """Redact ``host=<any token>`` and a bare host after `at `/`to ` (#43).

    ``host=`` is EXPLICIT — whatever follows it is a host, so ``host=db`` stays
    redacted with no shape requirement at all. ⛔ AND SO IS A BRACKETED LITERAL
    (#14846 review round 11): the plain token class stops at `]`, so
    ``host=[::1]:6379`` came back ``host=***]:6379`` — the address redacted, the
    bracket and port left dangling in the operator's text. A bracketed group is
    therefore its own alternative when `<host=` is explicit. After `at `/`to `
    the token is redacted unless `_SCRUB_PROSE` says it is prose. Split out of
    `_scrub_error` for the line-count reason stated at the block above;
    behaviour is the same one call later.
    """
    import re

    msg = re.sub(r'host=(?:\[[^\]]*\](?::\d+)?|[^\s,;)\]}"\']+)', 'host=***', msg)

    def _redact(m: re.Match) -> str:
        return (m.group(0) if m.group(2).lower() in _SCRUB_PROSE
                else m.group(1) + "***")

    return re.sub(_SCRUB_AFTER_PREP, _redact, msg)


@contextlib.contextmanager
def _spend_on_meted_raise_13829(org_id, truth_carried: bool):
    """Arm this call's embedding tally, spending a published verdict on ANY raise.

    ⛔ THE WINDOW IS THE WHOLE SPAN, NOT JUST THE GATE (#14891 review F3).
    `_gated` spends the verdict when `_enforce_quota` refuses, and the declaring
    SDK units spend it when THEY raise. Between the two sits
    `_embed_metering.meted(org_id)`, whose `__enter__` runs after the gate and
    before `fn` — no unit is entered, so no unit-level guard can fire, and the
    verdict would survive into the next fold in this context (a cache write
    nobody capped). Narrow in practice (`_install()` allocates a tally and sets a
    ContextVar), but the property this door's declaration writes down is that NO
    raise between the gate and the fold leaves it set; an unnamed exception is
    how the next lane re-opens it.

    Spending is idempotent — `cache_fold_denial` is consume-once and the declaring
    units discard on their own raises — and `truth_carried` keeps a call that
    published nothing from killing a verdict an ENCLOSING declaring call owns.

    Defined here, at the END of the module, for the line-count reason stated at
    the ``_scrub_error`` block above: this file's `mcp_server.py:NNNN` citations
    are pinned by ADDRESS across `docs/`, so a fix adds no line above them.
    """
    try:
        with _embed_metering.meted(org_id):
            yield
    except BaseException:
        if truth_carried:
            from tortoise.sdk import _discard_published_cache_fold_denial

            _discard_published_cache_fold_denial()
        raise


def _carry_capture_allowance_keys(
        org: dict, limits: dict, org_id: str | None) -> dict | None:
    """The CAPTURE bridge for #9567 D11/D12, and its guarded import.

    Carries the RULED-dimension allowance keys through the SAME bridge as the
    write lane. Enumerated from ``ALLOWANCE_KEYS`` (declared in
    ``allowance_gate``), not hand-listed: a hand-list is how the MCP capture
    lane would keep spending past a configured token allowance while REST
    refused — the gate reads the dict it is GIVEN, so a key this bridge drops
    reads as UNLIMITED. Only keys the resolver actually produced are carried
    (absent = unlimited, which is the gate's own declared default).

    ⚠️ The import is GUARDED, for the reason ``quota.enforce_org_limit`` states
    in-line about the SAME import: the gate's own drift check is deliberately
    LOUD at import (a renamed/removed declared dimension raises there), and an
    unguarded import would let that loudness escape the tool as an unmapped
    500/ImportError instead of the documented fail-closed refusal (#4051). A
    capture whose allowance gate cannot be loaded is REFUSED, never served —
    serving is what a dropped key would do.

    Returns ``None`` when the keys were carried, or the refusal payload the
    caller must return.

    ⛔ DEFINED HERE, at the END of the module, for the LINE-COUNT reason stated
    at the ``_scrub_error`` block above: docs cite ``mcp_server.py:<line>`` by
    absolute address (the highest is ``:8137``), so a helper placed beside its
    caller at ~``:3920`` moves every one of them. Nothing mechanically checks
    that count — the placement IS the control. A module-level helper rather than
    an inline block inside ``tortoise_session_capture`` makes the refusal's SHAPE
    reachable from a test without an org/auth context, which is why the fifth
    arm of this seam sat both unfixed and unpinned (#15559 review cycle 2).

    ⛔ THE SEAM'S RULE, for every arm of it (#15356): the ALLOWANCE-GATE IMPORT
    FAULT IS NEVER INTERPOLATED into caller-facing text. There are four arms, all
    pinned by ``tests/test_allowance_gate.py::test_a_missing_allowance_gate_module
    _is_the_documented_500`` — ``quota.enforce_org_limit``,
    ``hosted_api._carry_allowances``, ``mcp_server._carry_allowances`` (the write
    lane) and this capture bridge. Re-adding ``({type(e).__name__}: {e})`` to any
    one of them reds that test: an import-time ``OSError``/``SyntaxError``
    carries an absolute server path, and the cause is already logged at ERROR
    with its traceback.
    """
    try:
        from tortoise.allowance_gate import (
            carry_allowance_keys as _carry_allowance_keys,
        )
    except Exception as e:  # mapped to the refusal, never an unmapped 500
        logging.getLogger("tortoise.allowance_gate").error(
            "capture allowance gate unavailable (fail-closed, capture "
            "refused): team=%s error=%r", org_id, e, exc_info=True)
        return {
            # ⛔ NEVER interpolate the import fault (#15356): this text is
            # returned to the calling agent as the tool's `error`, and an
            # import-time `OSError`/`SyntaxError` carries an absolute server
            # path in its message. The cause is already logged at ERROR above.
            "error": "capture allowance gate unavailable - refusing rather "
                     "than serving a capture whose guard cannot be imported",
            "status": 500,
        }
    _carry_allowance_keys(org, limits)
    return None


# ── Sense-Making UI (#15703): MCP Apps & deep-link enrichment (EOF, zero shift) ─
_UI_ENRICHED_TOOLS = frozenset({
    "tortoise_rank_options",
    "tortoise_get_entity",
    "tortoise_write_question",
    "tortoise_create_entity",
    "tortoise_record_decision",
    "tortoise_search_knowledge",
    "tortoise_graph_overview",
    "graph_overview",
    "tortoise_supersede_knowledge",
    "tortoise_get",
    "tortoise_search",
    "tortoise_read_tool",
    "tortoise_write_tool",
    "tortoise_admin_tool",
})

_MCP_WORK_BARE_KINDS = frozenset({
    "workitem",
    "project",
    "initiative",
    "epic",
    "issue",
    "card",
    "sprint",
    "actionitem",
    "campaign",
    "program",
    "theme",
})


def _classify_workspace_route_kind(
    raw_kind: str | None,
    *,
    layer: str | None = None,
    raw_props: dict[str, Any] | None = None,
    registry: Any = None,
) -> Literal["goals", "work", "decisions", "entity"]:
    """Classify an entity into its Phase-1 canonical Web Map route kind."""
    from tortoise import sense_making

    props = raw_props or {}
    evt_kind = props.get("eventKind") or (raw_kind if layer == "Event" else None)
    if (layer == "Event" or props.get("eventKind")) and sense_making.names_a_decision(evt_kind):
        return "decisions"

    pt_kind = str(props.get("pointKind") or "").strip().lower()
    if pt_kind in ("goal", "core:goal"):
        return "goals"

    kind_str = str(raw_kind or props.get("objectKind") or props.get("pointKind") or "").strip()
    if kind_str:
        low = kind_str.lower()
        bare = low.rsplit(":", 1)[-1]
        if low in ("goal", "core:goal") or bare == "goal":
            return "goals"
        if bare in _MCP_WORK_BARE_KINDS:
            return "work"
        if registry is not None:
            try:
                expanded = set(registry.expand_kind(kind_str))
            except Exception:
                expanded = set()
            if "core:goal" in expanded:
                return "goals"
            if expanded & {"core:WorkItem", "core:Project"}:
                return "work"
    return "entity"


def _workspace_origin(ws_url: str | None) -> str | None:
    """Return the ``scheme://host[:port]`` origin of a server-built workspace URL."""
    if not ws_url:
        return None
    from urllib.parse import urlsplit

    parts = urlsplit(ws_url)
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _ui_bundle_with_configured_origin(name: str) -> str:
    """Serve a UI bundle with the deployment's dashboard origin in a trusted <meta>.

    The card's URL allowlist must NOT be authorized by the message payload it
    validates: a payload that names its own ``workspaceOrigin`` would make the
    allowlist self-authorizing. The served HTML document is the trusted channel
    (CSP-locked iframe, no payload-driven HTML sinks), so the ``TORTOISE_DASHBOARD_URL``
    origin is injected here and the bundle reads it from ``meta[name=tortoise-workspace-origin]``.
    """
    from html import escape as _html_escape

    from tortoise.ui_bundles import load_ui_bundle

    html = load_ui_bundle(name)
    origin = _workspace_origin((os.environ.get("TORTOISE_DASHBOARD_URL") or "").strip() or None)
    meta = (
        '<meta name="tortoise-workspace-origin" '
        f'content="{_html_escape(origin or "", quote=True)}" />'
    )
    marker = '<meta name="viewport"'
    if marker in html:
        return html.replace(marker, f"{meta}\n{marker}", 1)
    return html.replace("<head>", f"<head>\n{meta}", 1)


def _register_mcp_app_resources() -> None:
    """Register static tenant-free ui:// HTML bundles with deny-all ResourceCSP."""
    from fastmcp.apps import UI_MIME_TYPE, AppConfig, ResourceCSP

    deny_csp = ResourceCSP(
        connect_domains=[],
        resource_domains=[],
        frame_domains=[],
        base_uri_domains=[],
    )

    @mcp.resource(
        "ui://tortoise/decision-card.html",
        mime_type=UI_MIME_TYPE,
        app=AppConfig(csp=deny_csp),
    )
    def _decision_card_resource() -> str:
        return _ui_bundle_with_configured_origin("decision-card")

    @mcp.resource(
        "ui://tortoise/goal-cascade-card.html",
        mime_type=UI_MIME_TYPE,
        app=AppConfig(csp=deny_csp),
    )
    def _goal_cascade_card_resource() -> str:
        return _ui_bundle_with_configured_origin("goal-cascade-card")


_register_mcp_app_resources()


def _resolve_ui_visibility(org_id: str | None, graph_id: str | None):
    if not org_id or org_id == SELFHOST_ORG_ID:
        return None
    from tortoise.sense_making_routes import _resolve_read_visibility

    return _resolve_read_visibility({"org_id": org_id, "graph_id": graph_id})


def _drift_ui_summary(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact UI summary of a caller-visible canonical drift record (#16682)."""
    if not isinstance(state, dict):
        return None
    return {
        "entity_id": state.get("entity_id"),
        "system_name": state.get("system_name"),
        "external_id": state.get("external_id"),
        "status": state.get("status"),
        "reality_confidence": state.get("reality_confidence"),
        "headline": state.get("headline"),
        "last_synced_at": state.get("last_synced_at"),
        "signal_count": len(state.get("contradicting_signals") or ()),
    }


def _ui_enrichment_target(
    name: str, arguments: dict[str, Any] | None,
) -> tuple[str, dict[str, Any] | None]:
    """Normalize v2 core/deferred names onto the legacy enrichment branches."""
    args = arguments if isinstance(arguments, dict) else {}
    if name in ("tortoise_read_tool", "tortoise_write_tool", "tortoise_admin_tool"):
        inner = args.get("name")
        inner_args = args.get("arguments")
        if isinstance(inner, str):
            mapping = {
                "rank_options": "tortoise_rank_options",
                "create_entity": "tortoise_create_entity",
                "write_question": "tortoise_write_question",
                "file_decision": "tortoise_write_question",
                "record_decision": "tortoise_record_decision",
                "conclude_decision": "tortoise_record_decision",
                "graph_overview": "tortoise_graph_overview",
                "supersede_entity": "tortoise_supersede_knowledge",
            }
            return mapping.get(inner, inner), (
                inner_args if isinstance(inner_args, dict) else None)
    if name == "tortoise_get":
        return "tortoise_get_entity", args
    if name == "tortoise_search":
        return "tortoise_search_knowledge", args
    return name, arguments


def _build_ui_enrichment_sync(
    name: str,
    arguments: dict[str, Any] | None,
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Build offloaded ``_meta['ui']`` payload and concise ``workspace_url``."""
    from tortoise import sense_making

    graph_id = _current_graph_id.get()
    org_id = _current_org_id.get()
    hosted = bool(org_id and org_id != SELFHOST_ORG_ID)
    visibility = _resolve_ui_visibility(org_id, graph_id)

    if name == "tortoise_rank_options":
        dec_id = payload.get("decision_id") or (arguments or {}).get("decision")
        if not isinstance(dec_id, str) or not dec_id:
            return None, None
        ws_url = sense_making.build_workspace_url(
            "decisions", dec_id, graph_id=graph_id, hosted=hosted
        )
        arg_graph = sense_making.decision_argument_graph(
            _get_org_sdk(), dec_id, visibility=visibility
        )
        return {
            **arg_graph,
            "kind": "decision_ranking",
            "workspaceUrl": ws_url,
        }, ws_url

    if name == "tortoise_get_entity":
        ent = (
            payload.get("node")
            if isinstance(payload.get("node"), dict)
            else payload.get("point")
            if isinstance(payload.get("point"), dict)
            else payload.get("event")
            if isinstance(payload.get("event"), dict)
            else payload.get("entity")
            if isinstance(payload.get("entity"), dict)
            else payload
        )
        eid = ent.get("id") or ent.get("eventId") or (arguments or {}).get("id")
        if not isinstance(eid, str) or not eid:
            return None, None
        s = _get_org_sdk()
        proj = s._get_proj()
        resolved = sense_making._ro_resolve_entity(proj.g, eid)
        if resolved is None:
            return None, None
        labels, raw_props = resolved
        reg = sense_making._safe_registry()
        projected = sense_making._project_node(raw_props, labels, registry=reg)
        if visibility is not None and not sense_making._admit_node(visibility, projected["id"]):
            return None, None
        # #15903 (Wave 4A): emit at most 1 concise plain-English Clarify volunteer
        # nudge + ?drawer=clarify URL when a caller-visible high-VOI item exists.
        clarify_nudge: dict[str, Any] | None = None
        try:
            from tortoise.memory_consolidation import top_clarify_nudge_for_entity

            clarify_nudge = top_clarify_nudge_for_entity(
                s,
                projected["id"],
                visibility=visibility,
                graph_id=graph_id,
                hosted=hosted,
            )
        except Exception:
            clarify_nudge = None

        route_kind = _classify_workspace_route_kind(
            projected["kind"],
            layer=projected["layer"],
            raw_props=raw_props,
            registry=reg,
        )
        # #16682 (Wave 3C.1): attach ?drawer=drift when a caller-visible
        # canonical entity has active (un-snoozed, un-dismissed) drift.
        drift_state: dict[str, Any] | None = None
        try:
            from tortoise.canonical_drift import read_visible_drift_state

            drift_state = read_visible_drift_state(
                proj, raw_props, labels=labels, visibility=visibility
            )
        except Exception:
            drift_state = None
        drift_drawer = (
            "drift"
            if drift_state is not None and drift_state.get("status") == "drift"
            else None
        )
        if route_kind in ("goals", "work"):
            ws_url = (
                sense_making.build_workspace_url(
                    route_kind, eid, graph_id=graph_id, drawer=drift_drawer, hosted=hosted
                )
                if drift_drawer
                else (
                    clarify_nudge["workspace_url"]
                    if clarify_nudge and clarify_nudge.get("workspace_url")
                    else sense_making.build_workspace_url(
                        route_kind, eid, graph_id=graph_id, hosted=hosted
                    )
                )
            )
            cascade = sense_making.goal_cascade_projection(
                s, eid, depth=2, visibility=visibility
            )
            out: dict[str, Any] = {
                **cascade,
                "kind": "goal_cascade",
                "workspaceUrl": ws_url,
            }
            if drift_state is not None and drift_state.get("status") == "drift":
                out["canonicalDrift"] = _drift_ui_summary(drift_state)
            if clarify_nudge is not None:
                out["clarify_nudge"] = clarify_nudge
            return out, ws_url
        ws_url = (
            sense_making.build_workspace_url(
                route_kind, eid, graph_id=graph_id, drawer=drift_drawer, hosted=hosted
            )
            if drift_drawer
            else (
                clarify_nudge["workspace_url"]
                if clarify_nudge and clarify_nudge.get("workspace_url")
                else sense_making.build_workspace_url(
                    route_kind, eid, graph_id=graph_id, hosted=hosted
                )
            )
        )
        out = {
            "kind": "entity_summary",
            "entity": projected,
            "workspaceUrl": ws_url,
        }
        if drift_state is not None and drift_state.get("status") == "drift":
            out["canonicalDrift"] = _drift_ui_summary(drift_state)
        if clarify_nudge is not None:
            out["clarify_nudge"] = clarify_nudge
        return out, ws_url

    if name == "tortoise_write_question":
        dec_id = payload.get("decision_id")
        if not isinstance(dec_id, str) or not dec_id:
            return None, None
        ws_url = sense_making.build_workspace_url(
            "decisions", dec_id, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_create_entity":
        node = payload.get("node") if isinstance(payload.get("node"), dict) else payload
        eid = node.get("id") or node.get("eventId")
        if not isinstance(eid, str) or not eid:
            return None, None
        reg = sense_making._safe_registry()
        raw_kind = node.get("objectKind") or node.get("pointKind") or node.get("eventKind")
        layer = "Event" if node.get("eventKind") else None
        r_kind = _classify_workspace_route_kind(
            str(raw_kind) if raw_kind else None,
            layer=layer,
            raw_props=node,
            registry=reg,
        )
        ws_url = sense_making.build_workspace_url(
            r_kind, eid, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_record_decision":
        dec_id = payload.get("decision_id")
        evt_id = payload.get("event_id")
        target_id = dec_id if isinstance(dec_id, str) and dec_id else (
            evt_id if isinstance(evt_id, str) and evt_id else None
        )
        if not target_id:
            return None, None
        if visibility is not None and not sense_making._admit_node(visibility, target_id):
            return None, None
        rec_route: Literal["decisions", "entity"] = "decisions" if (isinstance(dec_id, str) and dec_id) else "entity"
        if rec_route == "entity":
            try:
                resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, target_id)
                if resolved is not None and sense_making.names_a_decision((resolved[1] or {}).get("eventKind")):
                    rec_route = "decisions"
            except Exception:
                pass
        ws_url = sense_making.build_workspace_url(
            rec_route, target_id, graph_id=graph_id, hosted=hosted
        )
        return None, ws_url

    if name == "tortoise_search_knowledge":
        rows_raw: Any = None
        for key in ("result", "results", "items", "points"):
            val = payload.get(key)
            if isinstance(val, list):
                rows_raw = val
                break
        reg = sense_making._safe_registry()
        if isinstance(rows_raw, list):
            for row in rows_raw:
                if not isinstance(row, dict):
                    continue
                cand_id = (
                    row.get("id")
                    or row.get("eventId")
                    or row.get("point_id")
                    or row.get("entity_id")
                )
                if not isinstance(cand_id, str) or not cand_id:
                    continue
                if visibility is not None and not sense_making._admit_node(visibility, cand_id):
                    continue
                raw_kind = (
                    row.get("objectKind")
                    or row.get("pointKind")
                    or row.get("eventKind")
                    or row.get("kind")
                )
                row_layer = "Event" if row.get("eventKind") else None
                if not raw_kind:
                    try:
                        resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, cand_id)
                        if resolved is not None:
                            r_lbls, r_props = resolved
                            proj_row = sense_making._project_node(r_props, r_lbls, registry=reg)
                            raw_kind = proj_row["kind"]
                            row_layer = proj_row["layer"]
                            row = r_props
                    except Exception:
                        pass
                s_route = _classify_workspace_route_kind(
                    str(raw_kind) if raw_kind else None,
                    layer=row_layer,
                    raw_props=row,
                    registry=reg,
                )
                # #16672 (Wave 2C.2): surface ?drawer=supersession only when a
                # caller-visible contested supersession exists on the hit.
                sup_drawer: str | None = None
                sup_meta: dict[str, Any] | None = None
                drift_meta: dict[str, Any] | None = None
                try:
                    from tortoise.probabilistic_supersession import (
                        BAND_LIKELY_SUPERSEDED,
                        BAND_UNVERIFIED_CHALLENGE,
                        read_visible_supersession_state,
                    )
                    _proj = _get_org_sdk()._get_proj()
                    _resolved_sup = sense_making._ro_resolve_entity(_proj.g, cand_id)
                    if _resolved_sup is not None:
                        _sup_state = read_visible_supersession_state(
                            _proj, _resolved_sup[1] or {}, visibility=visibility
                        )
                        if _sup_state and _sup_state.get("band") in (
                            BAND_UNVERIFIED_CHALLENGE,
                            BAND_LIKELY_SUPERSEDED,
                        ):
                            sup_drawer = "supersession"
                            sup_meta = _sup_state
                except Exception:
                    pass
                # #16682 (Wave 3C.1): surface ?drawer=drift for a caller-visible
                # canonical entity with active (un-snoozed) drift.
                if sup_drawer is None:
                    try:
                        from tortoise.canonical_drift import read_visible_drift_state

                        _proj_d = _get_org_sdk()._get_proj()
                        _resolved_d = sense_making._ro_resolve_entity(_proj_d.g, cand_id)
                        if _resolved_d is not None:
                            _d_labels, _d_props = _resolved_d
                            _d_state = read_visible_drift_state(
                                _proj_d,
                                dict(_d_props or {}),
                                labels=list(_d_labels or []),
                                visibility=visibility,
                            )
                            if _d_state is not None and _d_state.get("status") == "drift":
                                sup_drawer = "drift"
                                drift_meta = _drift_ui_summary(_d_state)
                    except Exception:
                        pass
                ws_url = sense_making.build_workspace_url(
                    s_route,
                    cand_id,
                    graph_id=graph_id,
                    drawer=sup_drawer,
                    hosted=hosted,
                )
                if sup_meta is not None:
                    return {
                        "kind": "contested_supersession",
                        "supersession": sup_meta,
                        "workspaceUrl": ws_url,
                    }, ws_url
                if drift_meta is not None:
                    return {
                        "kind": "canonical_drift",
                        "drift": drift_meta,
                        "workspaceUrl": ws_url,
                    }, ws_url
                # #15903 (Wave 4A): max 1 caller-visible Clarify volunteer nudge
                try:
                    from tortoise.memory_consolidation import top_clarify_nudge_for_entity

                    clarify_nudge = top_clarify_nudge_for_entity(
                        _get_org_sdk(),
                        cand_id,
                        visibility=visibility,
                        graph_id=graph_id,
                        hosted=hosted,
                    )
                    if clarify_nudge is not None:
                        nudge_url = clarify_nudge.get("workspace_url") or ws_url
                        return {
                            "kind": "clarify_nudge",
                            "clarify_nudge": clarify_nudge,
                            "workspaceUrl": nudge_url,
                        }, nudge_url
                except Exception:
                    pass
                return None, ws_url
        arg_kind = (arguments or {}).get("kind")
        if isinstance(arg_kind, str) and arg_kind.strip():
            lens_route = _classify_workspace_route_kind(arg_kind.strip(), registry=reg)
            if lens_route in ("goals", "work", "decisions"):
                ws_url = sense_making.build_workspace_url(
                    lens_route, None, graph_id=graph_id, hosted=hosted
                )
                return None, ws_url
        return None, None

    if name == "tortoise_graph_overview":
        if payload.get("ok") is False:
            return None, None
        raw_sec = (arguments or {}).get("section")
        sec = raw_sec.strip().lower() if isinstance(raw_sec, str) else ""
        if sec == "choices":
            dec_ref = (
                payload.get("decision_id")
                or payload.get("decision")
                or (arguments or {}).get("decision")
            )
            if isinstance(dec_ref, str) and dec_ref.strip():
                dec_clean = dec_ref.strip()
                if visibility is not None and not sense_making._admit_node(visibility, dec_clean):
                    return None, None
                ws_url = sense_making.build_workspace_url(
                    "decisions", dec_clean, graph_id=graph_id, hosted=hosted
                )
                return None, ws_url
            ws_url = sense_making.build_workspace_url(
                "decisions", None, graph_id=graph_id, hosted=hosted
            )
            return None, ws_url
        if sec == "structure":
            ws_url = sense_making.build_workspace_url(
                "data-model", None, graph_id=graph_id, hosted=hosted
            )
            return None, ws_url
        return None, None

    if name == "tortoise_supersede_knowledge":
        target_id = (
            payload.get("id")
            or payload.get("old_id")
            or (arguments or {}).get("old_id")
        )
        cand_id = (
            payload.get("new_id")
            or payload.get("corrected_by")
            or (arguments or {}).get("new_id")
        )
        if not isinstance(target_id, str) or not target_id:
            return None, None
        from tortoise.ep_visibility import current_ep_visibility_scope, is_id_visible

        vis_set = current_ep_visibility_scope()
        if visibility is not None and not sense_making._admit_node(visibility, target_id):
            return None, None
        if vis_set is not None and not is_id_visible(target_id, vis_set):
            return None, None
        if isinstance(cand_id, str) and cand_id:
            if visibility is not None and not sense_making._admit_node(visibility, cand_id):
                return None, None
            if vis_set is not None and not is_id_visible(cand_id, vis_set):
                return None, None
        s_route: Literal["goals", "work", "decisions", "entity"] = "entity"
        try:
            reg = sense_making._safe_registry()
            resolved = sense_making._ro_resolve_entity(_get_org_sdk()._get_proj().g, target_id)
            if resolved is not None:
                r_lbls, r_props = resolved
                proj_row = sense_making._project_node(r_props, r_lbls, registry=reg)
                s_route = _classify_workspace_route_kind(
                    proj_row["kind"],
                    layer=proj_row["layer"],
                    raw_props=r_props,
                    registry=reg,
                )
        except Exception:
            pass
        ws_url = sense_making.build_workspace_url(
            s_route,
            target_id,
            graph_id=graph_id,
            drawer="supersession",
            hosted=hosted,
        )
        ui_meta: dict[str, Any] | None = None
        if payload.get("band"):
            ui_meta = {
                "kind": "supersession_transition",
                "band": payload.get("band"),
                "band_label": payload.get("band_label"),
                "transition_id": payload.get("transition_id"),
                "old_id": target_id,
                "new_id": cand_id,
                "workspaceUrl": ws_url,
            }
        return ui_meta, ws_url

    return None, None


def _no_live_points(sdk) -> bool:
    """Probe the selected graph, independently of search filters or pagination."""
    from tortoise import record_writer
    from tortoise.live import DRAFT_STATUS, _live_only

    if record_writer.record_dsn() is not None:
        # Eviction can leave the projection empty. Never turn an unresolved
        # record tenant or an unavailable record into evidence of absence.
        from tortoise.record_projection import _terminal_point_sql

        scope = sdk._pg_record_scope()
        if scope is None:
            return False
        org_id, graph_id = scope
        with sdk._scoped_pg_record(org_id) as (_, cur):
            cur.execute(
                "SELECT NOT EXISTS (SELECT 1 FROM public.point p "
                "WHERE p.org_id = %s AND p.graph_id = %s "
                "AND p.is_operator IS NOT TRUE AND p.op_type IS NULL "
                "AND p.status IS DISTINCT FROM %s "
                f"AND ({_terminal_point_sql('p')}) IS NOT TRUE)",
                (org_id, graph_id, DRAFT_STATUS),
            )
            return cur.fetchone()[0] is True

    if sdk._has_unprojected_jsonl_writes():
        return False
    rows = sdk._get_proj()._ro_query(
        "MATCH (p:Point) WHERE coalesce(p.is_operator, false) = false "
        f"AND p.op_type IS NULL AND {_live_only('p.status')} RETURN 1 LIMIT 1"
    ).result_set
    return rows == []


def _has_capture_receipt(state: dict) -> bool:
    """Match captureStatusForHarness: an install alone is still waiting."""
    from datetime import datetime

    from tortoise.hosted_api import _capture_receipt_buckets

    for harness, key in _capture_receipt_buckets():
        receipt = state.get(key)
        if not receipt:
            continue
        if harness is None:
            return True
        stopped = state.get(f"record_off_{harness}")
        if not stopped:
            return True
        # A stop is current only if it follows both observed signals.
        probe = state.get(f"install_probe_{harness}")
        if any(datetime.fromisoformat(stamp) > datetime.fromisoformat(stopped)
               for stamp in (receipt, probe) if stamp):
            return True
    return False


def _offer_first_ingest() -> bool:
    """Only disclose workspace state to a caller with unrestricted visibility."""
    if not _is_hosted_mcp() or _ep.resolve_visible_ids() is not None:
        return False
    if not _ep.action_allowed("can_read") or not _ep.action_allowed("can_write"):
        return False
    policy = _mcp_auth.current_effective_policy()
    caps = _mcp_auth._current_agent_capabilities.get()
    if (policy.read_mode != "all" or policy.write_mode != "all"
            or (caps is not None and "write" not in caps)):
        return False
    org_id = _current_org_id.get()
    graph_id = _current_graph_id.get()
    if _resolve_ui_visibility(org_id, graph_id) is not None or not _no_live_points(_get_org_sdk()):
        return False

    from tortoise.hosted_api import _read_onboarding_state_and_version, _session_recording_allowed

    state, version = _read_onboarding_state_and_version(org_id)
    if version is None or not isinstance(state.get("session_recording"), bool):
        return False
    if not state["session_recording"] or not _has_capture_receipt(state):
        return True
    allowed, _ = _session_recording_allowed({"org_id": org_id, "graph_id": graph_id}, state)
    return not allowed


async def _dispatch_with_ui_enrichment(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    version=None,
    _graph_switched: bool = False,
):
    """Run ``_original_call_tool`` and attach O(1)-gated MCP App UI / workspace links."""
    _enforce_agent_graph_action(name, arguments)
    from tortoise.ep_visibility import (
        _resolve_request_visibility_offload,
        _switch_graph_ep_visibility,
        bind_request_ep_visibility,
        get_ep_visibility_resolver,
        get_ep_write_hook,
    )

    _vis_cm: contextlib.AbstractContextManager = contextlib.nullcontext()
    if get_ep_visibility_resolver() is not None or get_ep_write_hook() is not None:
        from tortoise import monitoring as _mon
        from tortoise.sdk import _current_actor_user_id

        _scopes = _current_scopes.get()
        _mcp_vis_ctx = {
            "surface": "mcp",
            "tool": name,
            "authenticated": bool(_current_org_id.get()),
            "org_id": _current_org_id.get(),
            "user_id": _current_actor_user_id.get(),
            "agent_id": _mcp_auth._current_agent_id.get(),
            "acting_for_user_id": _mcp_auth._current_acting_for_user_id.get(),
            "graph_id": _current_graph_id.get(),
            "graph_namespace": _mcp_auth._current_graph_namespace.get(),
            "key_id": _mcp_auth._current_key_id.get(),
            "scopes": tuple(_scopes) if _scopes is not None else None,
            "legacy_full_access": _current_legacy_full_access.get(),
            "transport": _transport_mode.get() or "stdio",
        }

        async def _offload_ep_vis(fn):
            return await _mon.run_control_plane_call(
                fn, op="ep_visibility.resolve", pool="auth")

        _resolved_vis = await _resolve_request_visibility_offload(
            _mcp_vis_ctx, _offload_ep_vis
        )
        if _graph_switched:
            # Per-call `graph` arg switched target graph after OrgResolutionMiddleware;
            # rebind against the pre-request outer scope (never widening past it, and
            # never intersecting with the pre-switch graph's disjoint ID set).
            _vis_cm = _switch_graph_ep_visibility(
                _mcp_vis_ctx, pre_resolved=_resolved_vis
            )
        else:
            _vis_cm = bind_request_ep_visibility(
                _mcp_vis_ctx, pre_resolved=_resolved_vis
            )

    # #16804: activate one org_row_read_memo across the whole MCP tool dispatch
    # (quota gate + post-write onboarding observation + UI enrichment) so all
    # org-row reads in one tool call share a single primary-key lookup.
    from tortoise.agent_permissions import agent_visibility
    from tortoise.ep_visibility import ep_visibility_scope
    action = _mcp_tool_action(name, arguments)
    ceiling = agent_visibility(
        _mcp_auth._current_agent_graph_scope.get(),
        _current_graph_id.get() or _mcp_auth._current_default_graph_id.get(), action,
        _mcp_auth._current_agent_space_items.get(),
        capabilities=_mcp_auth._current_agent_capabilities.get())
    with (_vis_cm, _org_row_memo(), _mcp_auth.org_sdk_memo(),
          ep_visibility_scope(ceiling) if ceiling else contextlib.nullcontext()):
        admitted = _AGENT_ADMITTED.get()
        if admitted is not None:
            admitted.set()
        return await _dispatch_with_ui_enrichment_inner(
            name, arguments, version=version,
        )


async def _dispatch_with_ui_enrichment_inner(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    version=None,
):
    _direction_arg = None
    if name == "tortoise_link_entities" and isinstance(arguments, dict):
        _direction_arg = arguments.get("direction")
    elif (name == "tortoise_write_tool" and isinstance(arguments, dict)
          and arguments.get("name") == "link_entities"
          and isinstance(arguments.get("arguments"), dict)):
        _direction_arg = arguments["arguments"].get("direction")
    _dir_tok = (
        _LINK_ENTITIES_RAW_DIRECTION.set(_direction_arg)
        if _direction_arg is not None or name in ("tortoise_link_entities", "tortoise_write_tool")
        else None
    )
    try:
        res = await _original_call_tool(
            name, arguments, version=version, run_middleware=True)
    finally:
        if _dir_tok is not None:
            _LINK_ENTITIES_RAW_DIRECTION.reset(_dir_tok)
    _ui_name, _ui_args = _ui_enrichment_target(name, arguments)
    if _ui_name not in _UI_ENRICHED_TOOLS:
        return res
    if not isinstance(res, ToolResult) or type(res).__name__ == "InputRequiredToolResult":
        return res
    if getattr(res, "is_error", False):
        return res

    import json as _json

    raw_sc = getattr(res, "structured_content", None)
    payload: Any = raw_sc
    if payload is None and getattr(res, "content", None):
        first = res.content[0]
        if getattr(first, "type", None) == "text" and isinstance(getattr(first, "text", None), str):
            try:
                payload = _json.loads(first.text)
            except Exception:
                return res
    if not isinstance(payload, dict) or not payload:
        return res
    if _returned_safe_failure(payload) is not None:
        return res
    if _ui_name == "tortoise_get_entity" and "result" in payload and isinstance(payload["result"], list):
        return res

    _enrich_timeout = 2.0
    _enrich_deadline = _WAIT_BOUND_DEADLINE.get()
    if _enrich_deadline is not None:
        _enrich_rem = _enrich_deadline - _time.monotonic()
        if _enrich_rem <= 0.5:
            return res
        _enrich_timeout = min(2.0, max(0.2, _enrich_rem - 0.3))

    finish_by = _time.monotonic() + _enrich_timeout
    try:
        from tortoise import monitoring as _mon

        ui_meta, ws_url = await _mon.run_control_plane_call(
            _mon.confine_context(
                lambda: _build_ui_enrichment_sync(_ui_name, _ui_args, payload)
            ),
            op=f"mcp.ui_enrich.{name}",
            pool="read",
            timeout=_enrich_timeout,
        )
    except Exception:
        _log.debug("MCP UI enrichment failed for %s", name, exc_info=True)
        return res

    # Spend only the remaining enrichment budget. A slow optional probe must
    # never discard the workspace link or UI metadata already computed.
    offer = False
    remaining = finish_by - _time.monotonic()
    # A stringified dispatcher argument can switch graphs inside the handler
    # and restore the outer graph before enrichment. Skip that ambiguous read.
    if (_ui_name in ("tortoise_search_knowledge", "tortoise_graph_overview", "graph_overview")
            and not (name == "tortoise_read_tool" and isinstance(arguments.get("arguments"), str))
            and _is_hosted_mcp() and isinstance(raw_sc, dict)
            and "error" not in payload and payload.get("ok") is not False and remaining > 0):
        try:
            offer = await _mon.run_control_plane_call(
                _mon.confine_context(_offer_first_ingest),
                op="mcp.first_ingest", pool="read", timeout=min(remaining, 0.5),
            )
        except Exception:
            _log.debug("First-ingest check unavailable for %s", name)

    if ui_meta is None and ws_url is None and not offer:
        return res

    updates: dict[str, Any] = {}
    if ui_meta is not None:
        merged_meta = dict(getattr(res, "meta", None) or {})
        merged_meta["ui"] = ui_meta
        updates["meta"] = merged_meta

    if ws_url is not None:
        if isinstance(raw_sc, dict):
            updates["structured_content"] = {
                **raw_sc,
                "workspace_url": ws_url,
            }
        content_list = list(getattr(res, "content", None) or ())
        if content_list and getattr(content_list[0], "type", None) == "text":
            txt = getattr(content_list[0], "text", None)
            if isinstance(txt, str):
                try:
                    parsed_txt = _json.loads(txt)
                    if isinstance(parsed_txt, dict):
                        content_list[0] = content_list[0].model_copy(
                            update={
                                "text": _json.dumps(
                                    {
                                        **parsed_txt,
                                        "workspace_url": ws_url,
                                    }
                                )
                            }
                        )
                        updates["content"] = content_list
                except Exception:
                    pass

    if offer:
        # HTTP clients concatenate text blocks and parse one JSON value.
        # Keep the hint on the structured envelope, including for bare lists.
        hint = {"nextStep": {"reason": "no_live_points", "action": "offer_ingest",
                             "tool": "tortoise_ingest",
                             "input": "user_approved_doc_or_decision"}}
        updates["structured_content"] = {**updates.get("structured_content", raw_sc), **hint}
    if not updates:
        return res
    return res.model_copy(update=updates)


# ── #16804: Dedicated interactive write-lane bulkhead for sync MCP tools ───
# FastMCP runs sync tool callables via `anyio.to_thread.run_sync`, which shares
# anyio's default 40-thread capacity limiter across every MCP call (including
# slow capture/mining/search calls). Routing interactive write tools onto the
# dedicated `tortoise-write` daemon pool isolates MCP writes from anyio limiter
# and default-executor saturation without modifying any `@mcp.tool` AST/schema.
# #16154: Dedicated interactive read-lane bulkhead for sync MCP read tools so
# slow capture/mining/other calls sharing anyio's default 40-thread limiter
# cannot starve interactive reads into 504 Gateway Timeouts.
_MCP_INTERACTIVE_READ_TOOLS: frozenset[str] = frozenset({
    "tortoise_search", "tortoise_get", "tortoise_explore",
    "tortoise_discover_tools", "tortoise_read_tool",
    "graph_overview", "show_goal_map", "list_workspace_sources",
    "check_connection", "check_ingest_status", "rank_options",
    "find_knowledge_gaps", "get_at_date", "belief_timeline",
})


def _record_mcp_lane_wait_breach() -> None:
    """Count one interactive-lane wait-bound breach on the MCP surface (#16804).

    The interactive write/read lane's 8s bound fires BEFORE the 10s transport
    bound, so its refusal returns a tool result and never reaches the transport
    seam that owns `wait_bound_breaches`. The abandoned-outcome channel already
    recorded this population (`wait_bound_outcomes.by_tool`), which left `/health`
    reading `wait_bound_breaches.by_surface.mcp: 0` over real MCP wait-bound
    refusals. Count through the shared claim so the lane and the transport seam
    cannot both count one request.
    """
    _count_mcp_wait_bound_breach_once()


def _salvage_or_track_write_timeout(in_flight: Any, tool_name: str, *,
                                   bound_expired: bool = True) -> tuple[bool, Any]:
    """Salvage a write that finished at the boundary, or track its outcome (#16154).

    ``bound_expired=False`` (a backlog-full refusal, not a missed wait bound)
    skips the wait-bound breach count.
    """
    if in_flight is not None and in_flight.done():
        if in_flight.cancelled():
            if bound_expired:
                _record_mcp_lane_wait_breach()
            return False, None
        exc_done = in_flight.exception()
        if exc_done is None:
            return True, in_flight.result()
        raise exc_done from exc_done.__cause__
    if bound_expired:
        _record_mcp_lane_wait_breach()
    # A completion during breach accounting still needs attribution. Future
    # invokes a newly registered callback immediately if it has already settled.
    if in_flight is not None:
        def _record_outcome(fut: Any) -> None:
            try:
                from tortoise import monitoring as _mon

                if fut.cancelled():
                    outcome = "cancelled"
                elif fut.exception() is not None or isinstance(fut.result(), _SafeError):
                    outcome = "failed"
                else:
                    outcome = "landed"
                _mon.record_wait_bound_outcome(
                    _mon.WAIT_BOUND_SURFACE_MCP, outcome, tool=tool_name)
            except Exception:  # noqa: BLE001, RUF100
                pass

        in_flight.add_done_callback(_record_outcome)
    return False, None


def _write_lane_error(name: str, arguments: dict[str, Any], *, refused: bool) -> _SafeError:
    """Keep the lane's tool error distinct from a transport refusal (#17675)."""
    payload: dict[str, Any] = {
        "error": (
            "Write lane temporarily saturated — retry shortly"
            if refused else "Write exceeded the interactive wait bound — "
                            "check state before retrying"
        ),
        "code": "graph_unavailable",
        "retryable": refused,
    }
    if name in WRITE_TOOL_NAMES:
        # A queued call cancelled at expiry also missed its bound, but only
        # refused proves it cannot commit. A missing future alone does not.
        payload["retry_after"] = _mcp_auth._TRANSPORT_WAIT_RETRY_AFTER_S
        payload.update(_wait_bound_write_fields(name, arguments, dispatched=not refused))
    return _SafeError(payload)


def _install_mcp_write_lane_bulkhead() -> None:
    """Route registered interactive sync MCP write/read tools onto dedicated pools."""
    try:
        from fastmcp.tools.function_tool import FunctionTool
    except Exception:  # noqa: BLE001, RUF100
        return

    class _WriteLaneFunctionTool(FunctionTool):
        async def _execute(
            self,
            type_adapter,
            exec_is_async: bool,
            arguments: dict[str, Any],
            *,
            strict: bool | None = None,
        ) -> Any:
            if exec_is_async or not self.run_in_thread:
                return await super()._execute(
                    type_adapter, exec_is_async, arguments, strict=strict,
                )
            import inspect
            import time

            from fastmcp.tools.function_tool import (
                _ToolBodyError,
                _validate_input,
            )
            from pydantic import ValidationError as PydanticValidationError

            from tortoise import monitoring as _mon

            if _transport_mode.get() == "http":
                bound = _mon.write_offload_timeout_s()
                _deadline = _WAIT_BOUND_DEADLINE.get()
                if _deadline is not None:
                    _rem = _deadline - time.monotonic()
                    bound = min(bound, max(0.5, _rem - 0.5))
            else:
                bound = 300.0
            try:
                from tortoise.embeddings import current_load_owner
            except Exception:  # noqa: BLE001, RUF100
                owner = None
            else:
                owner = current_load_owner()
            reference = time.monotonic()
            exempted = False

            # A deferred capture can arrive directly or via the generic
            # dispatcher, which strips whitespace before looking up the name.
            target = arguments.get("name") if self.name == "tortoise_write_tool" else self.name
            pool = ("mcp-capture" if isinstance(target, str) and target.strip() == "capture_session"
                    else "write")

            def _run_on_write_lane():
                # Mark already on the interactive-write bulkhead so `_quota_gated`
                # runs inline instead of paying a second thread hop onto
                # `_INTERACTIVE_WRITE_EXECUTOR`.
                tok = _INTERACTIVE_WRITE_LANE.set(True)
                try:
                    from tortoise.metering import batch_postgres_bytes

                    hosted = _mcp_post_write_offload_active(_current_org_id.get())
                    with batch_postgres_bytes() if hosted else contextlib.nullcontext():
                        return _validate_input(type_adapter, arguments, strict=strict)
                finally:
                    _INTERACTIVE_WRITE_LANE.reset(tok)

            result: Any = None
            while True:
                submitted = _mon.confine_context(_run_on_write_lane)
                try:
                    result = await _mon.run_control_plane_call(
                        submitted,
                        op=f"mcp.write.{self.name}",
                        pool=pool,
                        timeout=bound,
                    )
                    break
                except _mon.ControlPlaneOffloadError as exc:
                    if (
                        exempted
                        or exc.refused
                        or exc.in_flight is None
                        or not _mcp_auth._cold_setup_ran_during(reference, owner)
                    ):
                        salvaged, salvaged_res = _salvage_or_track_write_timeout(
                            exc.in_flight, self.name,
                            bound_expired=exc.bound_expired)
                        if salvaged:
                            result = salvaged_res
                            break
                        _log.warning(
                            "MCP write lane refusal/timeout for %s: %s",
                            self.name, exc,
                        )
                        return _write_lane_error(self.name, arguments, refused=exc.refused)
                    exempted = True
                    await _mcp_auth._drain_cold_setup()
                    try:
                        result = await _mon.reawait_control_plane_call(
                            exc.in_flight,
                            op=f"mcp.write.{self.name}",
                            pool=pool,
                            timeout=bound,
                        )
                        break
                    except _mon.ControlPlaneOffloadError as again:
                        salvaged, salvaged_res = _salvage_or_track_write_timeout(
                            again.in_flight, self.name,
                            bound_expired=again.bound_expired)
                        if salvaged:
                            result = salvaged_res
                            break
                        _log.warning(
                            "MCP write lane refusal/timeout after cold setup for %s: %s",
                            self.name, again,
                        )
                        return _write_lane_error(self.name, arguments, refused=again.refused)
            try:
                if inspect.isawaitable(result):
                    result = await result
                return await self._materialize_generator(result)
            except PydanticValidationError as e:
                raise _ToolBodyError(str(e)) from e

    class _ReadLaneFunctionTool(FunctionTool):
        async def _execute(
            self,
            type_adapter,
            exec_is_async: bool,
            arguments: dict[str, Any],
            *,
            strict: bool | None = None,
        ) -> Any:
            if (exec_is_async or not self.run_in_thread
                    or _transport_mode.get() != "http"):
                return await super()._execute(
                    type_adapter, exec_is_async, arguments, strict=strict,
                )
            import inspect
            import time

            from fastmcp.tools.function_tool import (
                _ToolBodyError,
                _validate_input,
            )
            from pydantic import ValidationError as PydanticValidationError

            from tortoise import monitoring as _mon

            _deadline = _WAIT_BOUND_DEADLINE.get()
            if _deadline is not None:
                _rem = _deadline - time.monotonic()
                read_bound = min(
                    _mon.read_offload_timeout_s(),
                    max(0.5, _rem - 0.5),
                )
            else:
                read_bound = _mon.read_offload_timeout_s()
            submitted = _mon.confine_context(
                lambda: _validate_input(type_adapter, arguments, strict=strict)
            )
            try:
                result = await _mon.run_control_plane_call(
                    submitted,
                    op=f"mcp.read.{self.name}",
                    pool="read",
                    timeout=read_bound,
                )
            except _mon.ControlPlaneOffloadError as exc:
                if exc.bound_expired:
                    _record_mcp_lane_wait_breach()
                _log.warning(
                    "MCP read lane refusal/timeout for %s: %s",
                    self.name, exc,
                )
                return _SafeError({
                    "error": (
                        "Read lane temporarily saturated — retry shortly"
                        if exc.refused
                        else "Read exceeded the interactive wait bound — retry shortly"
                    ),
                    "code": "graph_unavailable",
                    "retryable": True,
                })
            try:
                if inspect.isawaitable(result):
                    result = await result
                return await self._materialize_generator(result)
            except PydanticValidationError as e:
                raise _ToolBodyError(str(e)) from e

    globals()["_WriteLaneFunctionTool"] = _WriteLaneFunctionTool
    globals()["_ReadLaneFunctionTool"] = _ReadLaneFunctionTool
    provider = getattr(mcp, "_local_provider", None)
    components = getattr(provider, "_components", None)
    if not isinstance(components, dict):
        return
    for comp in components.values():
        if not isinstance(comp, FunctionTool):
            continue
        comp_name = getattr(comp, "name", None)
        if comp_name in _MCP_INTERACTIVE_WRITE_TOOLS:
            comp.__class__ = _WriteLaneFunctionTool
        elif comp_name in _MCP_INTERACTIVE_READ_TOOLS:
            comp.__class__ = _ReadLaneFunctionTool


_install_mcp_write_lane_bulkhead()


if __name__ == "__main__":
    main()
