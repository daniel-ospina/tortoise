"""MCP HTTP transport auth, rate limit, security headers, SDK resolution (#236).

Serves as the auth/rate-limit boundary for the MCP Streamable HTTP endpoint
mounted at /mcp on the hosted FastAPI app. Imports ONLY starlette plus
``tortoise`` modules that carry no hosted app (``sdk``, ``body_limits``,
``rate_buckets``, ``tool_registry``) — mcp_server imports from here
(one-directional; no circular import). ⛔ Never import ``hosted_api`` here: it
is a cycle, and its *presence* in ``sys.modules`` is the runtime deployment
discriminator the self-host branches read (see ``_journal_path_for``).

Design: per-request org-scoped SDK via ContextVar. OrgResolutionMiddleware
validates the Bearer tt_/tk_ token (API_KEY_PREFIXES) against the control
plane — Supabase
(lookup_hash, #767 plan Task 3) when SUPABASE_URL + service key are set,
otherwise the FalkorDB registry (apikey_verify) — and sets
_current_org_id / _transport_mode. Tools resolve the request-scoped SDK via
_get_org_sdk(). Fail-closed: if _transport_mode is None (unset/misconfigured),
_safe() rejects ALL operations — it never depends on is_dev_mode(), which
returns True in hosted production (TORTOISE_API_KEY unset).
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import hmac
import inspect
import ipaddress
import logging
import os
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from typing import Any

from fastmcp.exceptions import AuthorizationError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from tortoise.body_limits import BodyTooLargeError, read_capped_body
from tortoise.rate_buckets import (
    _BUCKET_OVERFLOW_KEY,
    _bucket_route,
    _bucket_touch,
)
from tortoise.sdk import TortoiseSDK

# Captured before any test monkeypatches `mcp_auth.time` with a SimpleNamespace
# carrying only `.time` (e.g. test_oauth_mcp.py TTL-shift tests).
_monotonic = time.monotonic

#: This module had no logger before the wait-bound `on_starved` seam (#10602
#: residual): a monitoring failure there must be FINDABLE, and an `async def`
#: callback that nothing awaits is a silent black hole unless something says so.
_logger = logging.getLogger(__name__)

# ── ContextVars ─────────────────────────────────────────────────────────────
# Reserved placeholder org id for selfhost transports (auth_mode "static"/"none",
# #338): no tenant resolution happens, and the graph namespace is isolated under
# org_selfhost. Quota is N/A for this placeholder — selfhost has no billing.
SELFHOST_ORG_ID = "selfhost"
_current_org_id: ContextVar[str | None] = ContextVar("_current_org_id", default=None)
# #329: resolved org quota limits (from the registry Org node), cached 60s
# with the auth cache so MCP write tools enforce the SAME limits REST sees.
_current_org_limits: ContextVar[dict | None] = ContextVar("_current_org_limits", default=None)
# C5 #2114 (D-C5-4): graph scope rides the ContextVars — the resolved org's
# C1 tenancy fields (graph_id / FULL graph namespace / flat scopes /
# legacy_full_access), set by OrgResolutionMiddleware at resolution time so
# _get_org_sdk() + the tool-call scope gate see the SAME scope REST sees.
_current_graph_id: ContextVar[str | None] = ContextVar("_current_graph_id", default=None)
_current_graph_namespace: ContextVar[str | None] = ContextVar(
    "_current_graph_namespace", default=None)
_current_graph_is_default: ContextVar[bool | None] = ContextVar(
    "_current_graph_is_default", default=None)
_current_scopes: ContextVar[list | None] = ContextVar("_current_scopes", default=None)
_current_legacy_full_access: ContextVar[bool | None] = ContextVar(
    "_current_legacy_full_access", default=None)
# #17317 Wave 2: the credential's IMMUTABLE policy (normalized once at auth
# resolution) is stored separately from the mutable effective target
# (`_current_graph_id` / `_current_graph_namespace`). `_current_effective_policy`
# is credential ∩ project narrowing headers for THIS request; strict narrowing
# only, never widening.
_current_cred_policy: ContextVar[object | None] = ContextVar(
    "_current_cred_policy", default=None)
_current_effective_policy: ContextVar[object | None] = ContextVar(
    "_current_effective_policy", default=None)
_current_default_graph_id: ContextVar[str | None] = ContextVar(
    "_current_default_graph_id", default=None)
_current_key_id: ContextVar[str | None] = ContextVar(
    "_current_key_id", default=None)
_current_cred_bound_graph_id: ContextVar[str | None] = ContextVar(
    "_current_cred_bound_graph_id", default=None)
_current_read_scope_asymmetric: ContextVar[bool] = ContextVar(
    "_current_read_scope_asymmetric", default=False)
# #17583: agent-principal ceiling (User ∩ Agent). None for non-agent principals.
_current_agent_capabilities: ContextVar[list | None] = ContextVar(
    "_current_agent_capabilities", default=None)
_current_agent_graph_scope: ContextVar[dict | None] = ContextVar(
    "_current_agent_graph_scope", default=None)
_current_agent_space_items: ContextVar[dict | None] = ContextVar(
    "_current_agent_space_items", default=None)
_current_agent_id: ContextVar[str | None] = ContextVar(
    "_current_agent_id", default=None)
_current_acting_for_user_id: ContextVar[str | None] = ContextVar(
    "_current_acting_for_user_id", default=None)
_current_write_scope_explicit: ContextVar[bool] = ContextVar(
    "_current_write_scope_explicit", default=False)
_current_project_narrowed: ContextVar[bool] = ContextVar(
    "_current_project_narrowed", default=False)
_transport_mode: ContextVar[str | None] = ContextVar("_transport_mode", default=None)
# #16804: request-scoped memo of the org-scoped SDK (`_get_org_sdk`).
# Every hosted MCP write used to construct TWO SDKs for one tool call — one for
# the quota gate's `_count_resource` and one for the tool body — and each new
# SDK opens its OWN FalkorProjection (connection selection + `_schema_is_current`
# scan + index probe). One memo per dispatch means the quota gate and the write
# share ONE handle and ONE projection. Strictly request-scoped (a dict reset by
# its context manager), never a process cache: a reused handle across requests
# would carry stale `_record_tenant`/journal binding (#14002).
_current_org_sdk_memo: ContextVar[dict | None] = ContextVar(
    "_current_org_sdk_memo", default=None)
# Curation group for the active MCP app (#523) — set per request by the app's
# middleware so the shared tools/list transform filters correctly even when
# multiple apps exist in one process.
_tool_group: ContextVar[str | None] = ContextVar("_tool_group", default=None)

# mcp_server.py owns lazy SDK init (URI resolution, 3x retry, test-swap
# pattern). mcp_auth delegates via a function-level import to avoid the
# circular import (mcp_server imports mcp_auth at module level).


def _record_tenant_scope(org: dict, *, control_plane_ids: bool):
    """The record's tenant for ONE request: a `with` scope, or a no-op.

    #9192. The record's write seam (:mod:`tortoise.record_writer`) refuses an
    armed write that cannot name its tenant (`no_tenant`) instead of filing it
    under a process-global guess. This is the per-request carrier that names it
    — installed by :class:`OrgResolutionMiddleware` around the whole request,
    from the `(org_id, graph_id)` the resolution just produced, so no tool and
    no write door has to remember it.

    A credential that resolves NO named graph (session / legacy / OAuth: an
    org-wide key opens the org's default graph) is named by
    :func:`tortoise.record_writer.record_tenant_for` from the credential's
    ``default_graph_id`` — the id of the org's active ``kind='default'``
    ``public.graphs`` row, resolved by the credential's own resolver through
    ``supabase_control.default_graph_id_for_credential`` (``resolve_api_key``
    for a ``tt_``/``tk_`` key since #10025; ``hosted_api._session_user_org`` and
    :func:`tortoise.oauth.resolve_oauth_access_token` since #10046; and
    `20261028000001` mints that row per organization). When the control plane
    cannot name it — no row, no field — the write is REFUSED and counted
    (``no_tenant``) instead. Nothing is guessed here: a guess is the
    cross-tenant write this whole seam exists to prevent.

    ⚠️ ``control_plane_ids`` IS NOT DECORATION — it is the id-space precondition,
    and the caller passes whether the resolution came from the control plane
    (`is_supabase_enabled()`, the same predicate that chose the resolver). The
    record's layer tables FK `(org_id, graph_id) -> public.graphs(org_id, id)`, so
    ONLY a control-plane resolution carries a graph id the record can key on.
    The SELF-HOST registry lane's `graph_id` is a Falkor ``:Graph`` node id
    (``g_<hex>``) that is never inserted into `public.graphs`, so installing it
    would replace a correctly declared single-tenant pair with a value the FK
    cannot satisfy — that lane installs nothing and keeps arming by declaration
    (or refuses), its pre-#9192 behaviour exactly.

    WHICH ``(org, graph)`` COUNTS is not decided here: it is
    :func:`tortoise.record_writer.record_tenant_for`, the ONE declaration this
    lane and the hosted REST lane both call, so the two lanes cannot drift into
    filing one request's rows under different tenants. This function only wraps
    that answer in the ambient carrier this lane can use.
    """
    from tortoise.record_writer import record_tenant_for, use_record_tenant

    tenant = record_tenant_for(org, control_plane_ids=control_plane_ids)
    if tenant is None:
        return contextlib.nullcontext()
    return use_record_tenant(*tenant)


def _get_base_sdk() -> TortoiseSDK:
    """Lazy module-level SDK for stdio mode. Never touched in HTTP mode.

    Delegates to tortoise.mcp_server._get_sdk() (the #451 canonical lazy
    init) so there is exactly ONE source of truth for DB resolution. The
    function-level import avoids the mcp_server ↔ mcp_auth cycle.
    """
    from tortoise import mcp_server as _ms
    return _ms._get_sdk()


# ── Org-scoped SDK (D2) ────────────────────────────────────────────────────
@contextlib.contextmanager
def org_sdk_memo():
    """Bind ONE request-scoped `_get_org_sdk()` memo for this dispatch (#16804).

    A nested use reuses the active memo (the outer scope owns the reset). Set
    before the dispatch task is created or around the dispatch so the sync tool
    body runs on a worker thread with the same dict (contextvars are copied by
    FastMCP's thread hop).
    """
    if _current_org_sdk_memo.get() is not None:
        yield _current_org_sdk_memo.get()
        return
    memo: dict = {}
    token = _current_org_sdk_memo.set(memo)
    try:
        yield memo
    finally:
        _current_org_sdk_memo.reset(token)


def _journal_path_for(namespace: str | None,
                      graph_name: str | None) -> str | None:
    """The per-graph JSONL journal path for an MCP-lane SDK (`#7951` P0).

    Delegates to ``config._resolve_event_log_path`` — the ONE derivation
    of namespace/graph_name → ``<base>/<graph>/events.jsonl`` (#4240) — so an
    MCP-lane SDK can never key its journal to a graph the SDK does not open.
    Inventing a second derivation here is exactly the #4240 review's
    divergence class (``namespace='test-foo'`` opens
    ``test_foo_tortoise``, NOT ``org_test-foo``).

    Returns ``None`` when ``TORTOISE_EVENT_LOG_BASE_DIR`` is unset (the
    journal-less lanes stay byte-identical) AND for the unnamed default /
    registry graphs, which are not org data graphs — the same boundary
    ``hosted_api._make_sdk`` draws. A ``None`` here means the SDK is NOT
    journal-backed, so `#7951`'s guard has nothing to enforce (there is no
    truth store for its cache to be ahead of) — not that the gate was
    forgotten.

    ⛔ The derivation lives in ``tortoise.config`` (no FastAPI import), NOT in
    ``hosted_api``. Importing ``hosted_api`` here put the whole hosted app in
    ``sys.modules`` on EVERY stdio/self-host MCP process — and that module's
    *presence* is the runtime deployment discriminator the self-host branches
    read (``operator_alert.alert_store``'s light leg, the fast-path invariant at the
    top of ``mcp_server``, and — while it existed — ``tortoise_pack_install``'s
    HOSTED-only stub, archived in #11609 batch 1). The import also cost ~1 s on a lane whose result is
    usually ``None``. Re-exported from ``hosted_api`` for its own callers, so
    there is still exactly ONE derivation (#7951 review P1).
    """
    from tortoise.config import _resolve_event_log_path
    return _resolve_event_log_path(namespace=namespace, graph_name=graph_name)


def _get_org_sdk() -> TortoiseSDK:
    """Request-scoped SDK: org namespace in HTTP mode, base SDK in stdio.

    C5 #2114 (D-C5-4): a graph-bound key (graph_id + namespace ContextVars
    set at resolution) opens ITS OWN graph via the SDK graph-name seam
    (TortoiseSDK(graph_name=ns) — the namespace derivation would prepend
    org_). The middleware resolution already proved key→graph ownership
    (the same trusted resolver REST uses: graph_id/scopes only resolve from
    the owned Graph node / graphs row) and graph-delete revokes the graph's
    keys (C3) — a deleted graph's key fails resolution (401), so no
    per-call re-probe (REST's _data_sdk probe is defense-in-depth for the
    resolve→open window; MCP's resolve→open window is the same request).
    Org-wide keys / OAuth / selfhost → the default graph (unchanged).

    #7951 P0: every SDK built here is handed its per-graph JSONL journal
    (``_journal_path_for``), so ``TortoiseSDK._get_proj`` binds it and §17.1's
    single-writer guard is ARMED on this lane. Before this, no MCP-lane SDK
    carried an ``event_log_path`` and the guard was inert on the surface
    agents actually write through.

    ⛔ BOUNDARY, corrected so it is not over-read: the guard is armed on the
    ORG-SCOPED lane — including the SELF-HOST lane (``SELFHOST_ORG_ID`` →
    ``namespace='selfhost'`` → ``<base>/org_selfhost/events.jsonl`` when
    ``TORTOISE_EVENT_LOG_BASE_DIR`` is set). It is the BASE/stdio lane
    (``_get_base_sdk``, no org) that is journal-less and therefore unarmed;
    that lane's journal resolves to ``None`` by construction and is not this
    function's concern. So the earlier claim that the self-host lane "could
    not be armed" was wrong: it is armed whenever the journal base dir is
    set."""
    org_id = _current_org_id.get()
    if org_id is None:
        return _get_base_sdk()
    _memo = _current_org_sdk_memo.get()
    _memo_key = None
    if _memo is not None:
        _memo_key = (org_id, _current_graph_id.get(),
                     _current_graph_namespace.get())
        _cached = _memo.get(_memo_key)
        if _cached is not None:
            return _cached
    _sdk = _get_org_sdk_uncached(org_id)
    if _memo is not None and _memo_key is not None:
        _memo[_memo_key] = _sdk
    return _sdk


def _get_org_sdk_uncached(org_id: str) -> TortoiseSDK:
    """Build the org-scoped SDK (memo bypass) — see :func:`_get_org_sdk`."""
    if org_id == SELFHOST_ORG_ID:
        # #8497: arm the self-host deployment's default journal BEFORE the path
        # is resolved. `tortoise.selfhost` arms it for the docker daemon, but
        # `tortoise serve --http` is a documented self-host daemon that never
        # imports that module — so without this the self-host MCP door resolved
        # a `None` journal and wrote an UNRECORDED org_selfhost graph.
        # Memoized in `config` — the probe runs once per base dir per process,
        # so this is a lookup after the first call.
        from tortoise.config import ensure_selfhost_event_log

        ensure_selfhost_event_log()
    gid = _current_graph_id.get()
    ns = _current_graph_namespace.get()
    if gid and not ns:
        # A graph-BOUND credential whose storage namespace did not resolve must
        # not be served the workspace DEFAULT graph. Both producers document
        # this half-resolved state as fail-closed: `supabase_control.
        # _graph_namespace_for` returns None on a missing `graphs` row OR on any
        # read exception, and `sdk._apikey_verify` returns None on a missing
        # `:Graph` node. The REST lane refuses the identical state (403
        # GRAPH_NOT_FOUND), so falling through to line below would open the
        # default graph with a graph-scoped key — silently, on the lane where
        # every other cross-graph move is an explicit refusal.
        raise AuthorizationError(
            "This credential is bound to a graph whose storage namespace could "
            "not be resolved. Retry the call; if it persists, mint a key for "
            "the graph again.")
    if gid and ns:
        # #15138: ONE guard, shared with the REST lane (`hosted_api._data_graph_name`)
        # and the ACL — a graph-bound credential may not open a graph whose name is
        # a control-plane ID. Refused as an authorization failure, which is what it
        # is: the row's namespace is defective, and the sanctioned repair is to fix
        # the row, never to read a graph no other surface can name.
        from tortoise.graph_identity import (
            GraphIdentityError,
            assert_tenant_locator,
        )

        try:
            ns = assert_tenant_locator(
                ns, org_id=org_id, graph_id=gid, where="mcp_auth._get_org_sdk")
        except GraphIdentityError as exc:
            # ⛔ The REFUSAL is caller-visible (it becomes an `auth_error` result);
            # the DIAGNOSIS is not. `exc` names the offending namespace verbatim,
            # and for the embedded-foreign-id row this guard exists to refuse, that
            # namespace IS another tenant's locator — so echoing it here hands the
            # caller a name `GET /v1/graphs` never exposes. The operator gets the
            # full text in the log; the caller gets the column to repair.
            _logger.error(
                "mcp_auth._get_org_sdk: this credential's graph locator is not a "
                "namespace this tenant may open — row repair needed: %s", exc)
            raise AuthorizationError(
                "This credential is bound to a graph whose stored name is not a "
                "storage namespace this tenant may open. The graph row needs "
                "repair before this key can be used.") from exc
        # #7951 P0: pass the journal so `_get_proj`'s `_bind_journal` ARMS
        # §17.1's guard on THIS lane. Without it the MCP surface built a
        # journal-backed-intent SDK with no `event_log_path`, so the guard was
        # inert exactly where agents write (the reviewer's reproduction).
        return TortoiseSDK(
            graph_name=ns,
            event_log_path=_journal_path_for(namespace=None, graph_name=ns))
    # ── ORG-WIDE: the org's DEFAULT graph ──
    # #10180: that pointer can MOVE. A promotion
    # (`POST /v1/graphs/{id}/promote`) moves `kind='default'` AND
    # `organizations.graph_name` to the promoted graph's own namespace, and the
    # credential carries that namespace as `_current_graph_namespace` (the same
    # field REST's `_data_sdk` opens by). Open it by name when it has moved, so
    # this lane writes where the record tenant points; otherwise open the
    # historical `namespace=org_id` graph — byte-identical, and the ONLY case
    # that exists for a deployment whose org never promoted.
    #
    # The gate is shared (`supabase_control.moved_default_namespace`), so MCP,
    # REST and the quota counter cannot disagree. It is also why the resolver
    # cache's 60s TTL is the read window a promotion has on this lane: a call
    # made with an already-cached resolution keeps the graph it resolved.
    from tortoise.supabase_control import moved_default_namespace

    moved = moved_default_namespace(org_id, ns)
    if moved:
        return TortoiseSDK(
            graph_name=moved,
            event_log_path=_journal_path_for(
                namespace=None, graph_name=moved))
    sdk = TortoiseSDK(
        namespace=org_id,
        event_log_path=_journal_path_for(namespace=org_id, graph_name=None))
    if org_id == SELFHOST_ORG_ID:
        # #2007 (W12): the selfhost SDK-init seam — the selfhost MCP transport
        # (`tortoise/selfhost.py`'s mounted /mcp, and `serve --http --auth
        # static|none`) reaches the graph ONLY through here, so this is where
        # the selfhost OnboardingState node must exist from. ONE owned write
        # point (`onboarding/selfhost.py`), memoized per target, best-effort —
        # a graph failure must never fail the tool call that triggered it.
        from tortoise.onboarding.selfhost import (
            ensure_selfhost_onboarding_once,
        )
        _target = (os.environ.get("TORTOISE_DB_URI")
                   or os.environ.get("TORTOISE_DB_PATH") or "default")
        ensure_selfhost_onboarding_once(sdk, target=_target)
    return sdk


# ── #9340: the graph is a TOOL ARGUMENT, not a token claim ────────────
#
# The owner's 2026-10-22 decision on #9340 supersedes requirements 1 and 5 of
# that issue: a graph is working context INSIDE one identity, not a tenant
# boundary, so it is selected per call rather than frozen into the token.
#
#   resource URL  → the WORKSPACE (unchanged, RFC 8707 §3 path component)
#   token         → (user, workspace, scope) — unchanged, no migration
#   tool argument → the GRAPH, defaulting to the workspace's default graph
#
# **OVERRIDES:** the tenant-level consent scope used by most MCP connectors (a
# `graph_id` claim minted at consent) — a graph is context within a workspace,
# so binding it at consent would make one account's four graphs addressable
# only by four connections and would force a re-consent (and a token
# re-issue) every time a user switched graph. The owner decision is recorded on
# #9340 (comment "DECISION (2026-10-22): the graph is a **tool argument**, not
# a token claim").
#
# Two properties of this resolver are load-bearing, and both are re-checked on
# EVERY call — never cached at resolution time:
#
#   1. **The reachable set is the token's workspace only.** An id belonging to
#      another workspace must read as "not reachable from this workspace",
#      never as a hit: an unfiltered list plus an unchecked argument is a plain
#      IDOR (a token for workspace A naming workspace B's graph).
#   2. **A soft-deleted graph stops resolving.** The reader is not trusted to
#      filter — the Supabase lane omits deleted rows while the selfhost registry
#      lane still carries a `status='deleted'` row — so the reachable set applies
#      the status filter in BOTH lanes, and the next call after a delete refuses
#      instead of falling back to the default graph: a live connection must never
#      keep reading a graph the user deleted.

from tortoise.tool_registry import (  # noqa: E402, I001
    GRAPH_ARGUMENT_DESCRIPTION as _GRAPH_ARGUMENT_DESCRIPTION,
    GRAPH_ARGUMENT_EXCLUDED as _GRAPH_ARGUMENT_EXCLUDED,
    GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET as _GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET,
)

#: MCP tools that must NOT advertise (or honour) the `graph` argument: they
#: already name a graph explicitly (`graph_id`), address the WORKSPACE rather
#: than a graph, or are the discovery surface itself. The declaration lives in
#: `tortoise.tool_registry` (that module owns the surface); it is re-exported
#: here because this is where the resolution lives, and ONE import site is
#: what keeps the advertised set and the honoured set from drifting.
GRAPH_ARGUMENT_EXCLUDED = _GRAPH_ARGUMENT_EXCLUDED
GRAPH_ARGUMENT_DESCRIPTION = _GRAPH_ARGUMENT_DESCRIPTION

#: The excluded tools that still WRITE the workspace DEFAULT graph (`#10084`):
#: they take no routing argument, but "no routing argument" is not "no graph",
#: so the disclosure fires on these and not on the workspace/control-plane ones.
#: Re-exported from `tortoise.tool_registry` for the same one-import-site reason
#: as `GRAPH_ARGUMENT_EXCLUDED`.
GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET = _GRAPH_ARGUMENT_EXCLUDED_DEFAULT_TARGET


#: The bad-argument refusal for a `graph` that is not even a string. ONE
#: constant because the refusal must not depend on the TRANSPORT either: an
#: int/list arriving on stdio must be the type error it is, not "this
#: transport has no graph set".
_GRAPH_TYPE_REFUSAL = (
    "The `graph` argument must be a graph id or name (a string). "
    "Omit it to use this workspace's default graph."
)

#: The `graph` id of the workspace-default graph in BOTH readers
#: (`supabase_control.graph_metadata` derives the default row with
#: `graph_id: "default"`; the registry lane carries the same literal). Naming
#: it is a NO-OP for an unbound credential — see :func:`plan_graph_target`.
#: For a graph-BOUND credential it still consults the workspace's reachable
#: rows (hosted orgs only) to confirm the bound graph IS the default one
#: (#16890); a credential bound to a different graph is refused.
_DEFAULT_GRAPH_ID = "default"


class GraphTargetError(ValueError):
    """A `graph` argument named no graph this caller may reach (#9340).

    Raised — never swallowed — because the two silent alternatives are both
    wrong: falling back to the default graph reads/writes the wrong graph with
    no signal, and an empty result is indistinguishable from a graph that is
    genuinely empty. The message names what the caller CAN reach so the
    refusal teaches.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "invalid_graph"


def _is_default_graph_ref(ref: Any) -> bool:
    """True when `ref` names the workspace DEFAULT graph.

    Only the exact id (stripped, case-insensitively) qualifies. A *name* is not
    accepted here: a workspace may rename its default graph (`graph_metadata`
    reads `graphs.name` for it), so a name can only be resolved against the
    workspace's own rows. An unbound credential's default ref needs no lookup
    at all; a graph-BOUND credential still reads the workspace rows to confirm
    its bound graph is that default (#16890) — see :func:`plan_graph_target`.
    """
    return isinstance(ref, str) and ref.strip().casefold() == _DEFAULT_GRAPH_ID


def _retarget_refusal(requested: str) -> GraphTargetError:
    """The ONE refusal for a `graph` that would widen a graph-bound credential."""
    return GraphTargetError(
        "This credential is bound to one graph and cannot be re-targeted "
        f"by a `graph` argument (requested {requested}).")


def _describe_graph(row: dict) -> str:
    """One graph as a caller can act on it: `name (graph_id)`.

    Every refusal the resolver raises routes its reachable set through here, so
    this is the ONE place that tells a caller what to pass instead. When the
    #10025 `stable_id` differs from `graph_id` it is therefore part of the hint:
    the default row carries the `"default"` SENTINEL in `graph_id` — explicitly
    not an id — and its `stable_id` is the only real id it has, so a hint shaped
    `name (graph_id)` named nothing that identifies that row while the id it
    omitted is exactly the value `graph_metadata` / `GET /v1/graphs` hand out
    (and now a value this resolver accepts). A custom row's two ids are the same
    string, so its hint stays the single short form.
    """
    gid = row.get("graph_id")
    name = row.get("name") or gid
    stable_id = row.get("stable_id")
    if stable_id and stable_id != gid:
        return f"{name!r} (id {stable_id}, graph_id {gid!r})"
    return f"{name!r} ({gid})"


def _active(rows: list[dict], org_id: str) -> list[dict]:
    """The rows a `graph` argument may name, for THIS workspace and ACTIVE.

    Two filters, both load-bearing:

    * **the workspace** — `list_memory_graphs(org_id)` is already org-scoped, but this
      does not TRUST the reader: a row that declares a different ``org_id`` is
      dropped here, so a future reader change (or any row that slips into an
      org-scoped read) cannot turn this resolver into the IDOR the decision
      names — a token for workspace A opening workspace B's graph through a
      namespace nobody re-checked.
    * **the tombstone** — the Supabase reader already omits deleted custom
      graphs; the registry lane can still carry a deleted status, and a
      soft-deleted graph must stop resolving on the NEXT call (a live
      connector must not keep reading a graph the user deleted).

    A row that declares NO ``org_id`` is kept: the resolver's job is to refuse
    an explicitly foreign row, not to invent a tenancy claim a reader never
    made (both shipped readers do set it).
    """
    return [r for r in rows if isinstance(r, dict)
            and (r.get("status") or "active") == "active"
            and r.get("org_id") in (None, org_id)]


def reachable_graph_rows(org_id: str, *, sdk: TortoiseSDK | None = None) -> list[dict]:
    """The ACTIVE graphs of `org_id` — the only set a `graph` argument may name.

    `list_memory_graphs` is the control-plane reader (Supabase `graphs` table / selfhost
    registry Graph nodes). The `status` filter here is what carries the
    tombstone guarantee into the registry lane, whose rows may still be present
    with a deleted status.

    `sdk` is injectable so a test can pin the reachable set without a database.
    """
    if not org_id:
        return []
    reader = sdk if sdk is not None else _get_org_sdk()
    rows = reader.list_memory_graphs(org_id)
    return _active(rows, org_id) if isinstance(rows, list) else []


def _row_real_id(row: dict) -> str | None:
    """The real graph id a control-plane row carries, or None.

    A Supabase default row carries the historical `"default"` sentinel in
    `graph_id` and its real `g_<hex>` id in `stable_id`; a registry row carries
    the real id in `graph_id`. The sentinel is never a grant id (#10180).
    """
    for field in ("stable_id", "graph_id"):
        value = row.get(field)
        if isinstance(value, str) and value and value != _DEFAULT_GRAPH_ID:
            return value
    return None


def _accessible_rows(rows: Iterable[dict], policy: object, *,
                     writes: bool = False) -> list[dict]:
    """Active rows this policy permits for the requested direction.

    The ONLY rows a discovery listing or refusal hint may name. A row readable
    but not writable (or vice versa) is NOT offered for the other direction —
    otherwise a read-narrowed credential would disclose every writable graph.
    """
    from tortoise.key_permissions import filter_accessible_graphs
    return filter_accessible_graphs(policy, rows, write=writes)


def _rows_for_target(policy: object, org_id: str | None) -> list[dict]:
    if not org_id or org_id == SELFHOST_ORG_ID:
        return []
    try:
        return reachable_graph_rows(org_id)
    except Exception:
        # A degraded control plane must not widen a restricted credential's
        # answer (nor leak the error prose to a caller). Unrestricted legacy
        # behaviour keeps propagating as before.
        if bool(getattr(policy, "is_restricted", False)):
            return []
        raise


def _default_row_and_id(rows: list[dict], org_id: str | None) -> tuple[dict | None, str | None]:
    default_row = next(
        (r for r in rows if isinstance(r, dict)
         and (r.get("kind") or "") == _DEFAULT_GRAPH_ID),
        None,
    )
    default_id = _row_real_id(default_row) if default_row else None
    if not default_id:
        default_id = _current_default_graph_id.get()
    return default_row, default_id


def _default_allowed(policy: object, *, writes: bool, default_id: str | None) -> bool:
    from tortoise.key_permissions import can_read_graph, can_write_graph
    if writes:
        mode = getattr(policy, "write_mode", "none")
        return mode == "all" or (
            mode == "single" and bool(default_id)
            and can_write_graph(policy, default_id)
        ) or (
            mode == "selected" and bool(default_id)
            and can_write_graph(policy, default_id)
        )
    mode = getattr(policy, "read_mode", "none")
    return mode == "all" or (
        mode == "selected" and bool(default_id)
        and can_read_graph(policy, default_id)
    )


def _target_refusal_for_policy(
    row: dict,
    policy: object,
    rows: list[dict],
    *,
    writes: bool,
    delete: bool = False,
) -> GraphTargetError:
    bound = _current_graph_id.get()
    if bound and not _row_matches_bound_graph(
            row, bound, _current_graph_namespace.get()):
        # Preserve the graph-bound refusal vocabulary existing callers/tests
        # rely on (the policy is what makes it broader than the old single
        # bound check: an asymmetric key may READ a secondary graph; a row the
        # policy permits never reaches this refusal).
        return _retarget_refusal(_describe_graph(row))
    accessible = _accessible_rows(rows, policy, writes=writes)
    names = ", ".join(_describe_graph(r) for r in accessible) or "none"
    if writes:
        verb = "delete" if delete else "write"
        adj = "Deletable" if delete else "Writable"
        return GraphTargetError(
            f"This credential cannot {verb} graph {_describe_graph(row)}. "
            f"{adj} graphs: {names}.")
    return GraphTargetError(
        f"This credential cannot read graph {_describe_graph(row)}. "
        f"Readable graphs: {names}.")


def _openable_row_plan(row: dict) -> dict:
    """Return *row* if it can be opened, else refuse without disclosing others."""
    gid = row.get("graph_id")
    kind = row.get("kind") or ""
    rid = _row_real_id(row)
    namespace = row.get("namespace")
    if kind == _DEFAULT_GRAPH_ID:
        # A default row needs its real id (stable_id) AND namespace to switch
        # away from a custom-bound credential safely.
        if not rid or not namespace:
            raise GraphTargetError(
                f"Graph {_describe_graph(row)} cannot be opened: it is missing "
                "its real graph id or its storage namespace. Omit `graph` to "
                "use the workspace default graph.")
        return row
    if not gid or not namespace:
        raise GraphTargetError(
            f"Graph {_describe_graph(row)} cannot be opened: it is missing its "
            "graph id or its storage namespace. Omit `graph` to use the "
            "default graph.")
    return row


def _plan_omitted_target(policy: object, *, writes: bool,
                         delete: bool = False) -> dict | None:
    """Plan the target when no `graph` argument was supplied (#17317).

    Legacy credentials keep the untouched path (None). A restricted credential
    that is READ-ONLY (`write_mode="none"`, `read_mode="selected"`):
    * targets the default graph only when the default's real id is in
      `read_graph_ids`;
    * otherwise targets the sole readable graph when there is exactly one;
    * otherwise refuses with a hint naming ONLY readable graphs.
    The same fallback applies to a write credential narrowed to a single
    writable graph whose default is not writable.
    """
    from tortoise.key_permissions import (
        can_read_graph,
        can_write_graph,
    )
    if not bool(getattr(policy, "is_restricted", False)):
        return None
    bound = _current_graph_id.get()
    org_id = _current_org_id.get()
    # Short-circuit the control-plane read when an unbound policy already
    # grants the default graph unconditionally for this direction.
    if not bound and getattr(
            policy, "write_mode" if writes else "read_mode", "none") == "all":
        return None
    # Bound credentials stay on their own graph when it is permitted — the
    # common path for every graph-bound key (and a no-op for the target).
    if bound:
        if writes and can_write_graph(policy, bound):
            return None
        if not writes and can_read_graph(policy, bound):
            return None
    rows = _rows_for_target(policy, org_id)
    default_row, default_id = _default_row_and_id(rows, org_id)
    # Unbound credential (or one whose current target is not permitted): the
    # untouched path is the workspace default graph. Keep it only when allowed;
    # a bound credential whose own graph is not permitted can switch to the
    # default row when the policy permits it.
    if _default_allowed(policy, writes=writes, default_id=default_id):
        if not bound:
            return None
        if default_row is None or not _row_real_id(default_row) or not default_row.get("namespace"):
            accessible = _accessible_rows(rows, policy, writes=writes)
            names = ", ".join(_describe_graph(r) for r in accessible) or "none"
            raise GraphTargetError(
                "The workspace default graph cannot be opened from this "
                f"credential. Accessible graphs: {names}.")
        return _openable_row_plan(default_row)
    if writes:
        adj = "deletable" if delete else "writable"
        cap_adj = "Deletable" if delete else "Writable"
        wmode = getattr(policy, "write_mode", "none")
        if wmode == "selected":
            accessible = _accessible_rows(rows, policy, writes=writes)
            if len(accessible) == 1:
                target_row = accessible[0]
                if (target_row.get("kind") or "") == _DEFAULT_GRAPH_ID and not bound:
                    return None
                return _openable_row_plan(target_row)
            names = ", ".join(_describe_graph(r) for r in accessible) or "none"
            raise GraphTargetError(
                "This credential is restricted to specific graphs and the call "
                f"omitted `graph`. The workspace default is not {adj}; pass "
                f"`graph` with one of: {names}.")
        if wmode == "single":
            wid = getattr(policy, "write_graph_id", None)
            if wid and (bound == wid or default_id == wid):
                # Target is already the bound/default graph; permission checked
                # above for bound, and default allowed handles the other case.
                pass
            target_row = next(
                (r for r in _accessible_rows(rows, policy, writes=writes)
                 if _row_real_id(r) == wid), None)
            if target_row is None and default_row is not None and default_id == wid:
                target_row = default_row
            if target_row is not None:
                # A default row that is also the untouched default opens via
                # the legacy path; switching from a custom binding needs a plan.
                if (target_row.get("kind") or "") == _DEFAULT_GRAPH_ID and not bound:
                    return None
                return _openable_row_plan(target_row)
            accessible = _accessible_rows(rows, policy, writes=writes)
            names = ", ".join(_describe_graph(r) for r in accessible) or "none"
            raise GraphTargetError(
                f"This credential has no {adj} graph for a call that omitted "
                f"`graph`. {cap_adj} graphs: {names}.")
        accessible = _accessible_rows(rows, policy, writes=writes)
        names = ", ".join(_describe_graph(r) for r in accessible) or "none"
        raise GraphTargetError(
            f"This credential has no {adj} graph for a call that omitted "
            f"`graph`. {cap_adj} graphs: {names}.")
    rmode = getattr(policy, "read_mode", "none")
    if rmode == "all":
        # Unbound default was already allowed above; a bound credential whose
        # own graph is readable returned earlier. Nothing else to resolve.
        return None
    if rmode == "selected":
        ids = tuple(sorted(getattr(policy, "read_graph_ids", frozenset())))
        accessible = _accessible_rows(rows, policy, writes=writes)
        if len(ids) == 1:
            target_id = ids[0]
            target_row = next(
                (r for r in accessible if _row_real_id(r) == target_id), None)
            if target_row is None and default_row is not None and default_id == target_id:
                target_row = default_row
            if target_row is not None:
                if (target_row.get("kind") or "") == _DEFAULT_GRAPH_ID and not bound:
                    return None
                return _openable_row_plan(target_row)
        names = ", ".join(_describe_graph(r) for r in accessible) or "none"
        raise GraphTargetError(
            "This credential is restricted to specific graphs and the call "
            "omitted `graph`. The workspace default is not readable; pass "
            f"`graph` with one of: {names}.")
    names = ", ".join(_describe_graph(r) for r in _accessible_rows(rows, policy, writes=writes)) or "none"
    raise GraphTargetError(
        "This credential has no readable graph. Readable graphs: "
        f"{names}.")


def _plan_explicit_default(policy: object, *, writes: bool,
                           delete: bool = False) -> dict | None:
    """Plan an explicit `graph="default"` reference (#9340 + #17317)."""
    bound = _current_graph_id.get()
    org_id = _current_org_id.get()
    if not bool(getattr(policy, "is_restricted", False)):
        # #9340: an unrestricted unbound credential's explicit `default` is
        # the untouched path — no workspace check and no control-plane read.
        if not bound or bound == _DEFAULT_GRAPH_ID:
            return None
        # A bound custom credential still checks whether its bound row IS the
        # default row (degraded control plane keeps the old fail-closed path).
        try:
            rows = reachable_graph_rows(org_id) if org_id and org_id != SELFHOST_ORG_ID else []
        except Exception:
            rows = []
        bound_ns = _current_graph_namespace.get()
        if any(
            (r.get("kind") or "") == _DEFAULT_GRAPH_ID
            and _row_matches_bound_graph(r, bound, bound_ns)
            for r in rows
        ):
            return None
        raise _retarget_refusal("the workspace default graph")
    if not bound and getattr(
            policy, "write_mode" if writes else "read_mode", "none") == "all":
        return None
    rows = _rows_for_target(policy, org_id)
    default_row, default_id = _default_row_and_id(rows, org_id)
    bound_ns = _current_graph_namespace.get()
    bound_is_default = bool(bound) and (
        bound == _DEFAULT_GRAPH_ID
        or (default_id is not None and bound == default_id)
        or (default_row is not None
            and _row_matches_bound_graph(default_row, bound, bound_ns))
    )
    allowed = _default_allowed(policy, writes=writes, default_id=default_id)
    if bound and not bound_is_default:
        # A credential bound to a CUSTOM graph may reach the default only when
        # its asymmetric grant includes the default graph's real id.
        if allowed:
            if (default_row is None or not _row_real_id(default_row)
                    or not default_row.get("namespace")):
                accessible = _accessible_rows(rows, policy, writes=writes)
                names = ", ".join(_describe_graph(r) for r in accessible) or "none"
                raise GraphTargetError(
                    "The workspace default graph cannot be opened from this "
                    f"credential. Accessible graphs: {names}.")
            return _openable_row_plan(default_row)
        if bool(getattr(policy, "is_restricted", False)):
            raise _target_refusal_for_policy(
                default_row or {"graph_id": _DEFAULT_GRAPH_ID,
                                "kind": _DEFAULT_GRAPH_ID},
                policy, rows, writes=writes, delete=delete)
        raise _retarget_refusal("the workspace default graph")
    # Bound to the default row itself, or unbound: `default` is the untouched
    # path only when the policy permits it. Unbound legacy always does.
    if bound_is_default:
        from tortoise.key_permissions import can_read_graph, can_write_graph
        _bound_checker = can_write_graph if writes else can_read_graph
        if _bound_checker(policy, bound):
            return None
    if not allowed:
        accessible = _accessible_rows(rows, policy, writes=writes)
        names = ", ".join(_describe_graph(r) for r in accessible) or "none"
        if writes:
            verb = "delete" if delete else "write"
            cap_adj = "Deletable" if delete else "Writable"
            raise GraphTargetError(
                f"This credential cannot {verb} the workspace default graph. "
                f"{cap_adj} graphs: {names}.")
        raise GraphTargetError(
            "This credential cannot read the workspace default graph. "
            f"Readable graphs: {names}.")
    return None


def resolve_graph_target(org_id: str, ref: str, *,
                         rows: list[dict] | None = None,
                         policy: object | None = None,
                         writes: bool = False) -> dict:
    """Resolve one `graph` argument to a row this caller may reach (#9340).

    Resolution order is the owner-decided rule, and the order is the point:
    an **id** always wins over a name, and a **name** resolves only when it is
    unique within the token's workspace. A name matching two graphs is refused
    with the candidates, because picking one silently is a wrong-graph write
    the caller cannot detect — the failure class this feature is most likely
    to cause.

    Both spellings of a row's id are accepted, because a caller may have read
    either one off another surface: `graph_id` (the storage/registry id — and,
    for the DEFAULT row, the `"default"` SENTINEL) and `stable_id` (#10025's
    identity field). For the default graph `stable_id` is the ONLY real id, so
    without it the value `graph_metadata`/`GET /v1/graphs` calls a graph's
    identity was REFUSED here while the sentinel — explicitly not an id —
    resolved: a dual-surface caller (list over REST, write over MCP, the shape
    this repo's own agents take) could not use the id it had just been handed.

    Raises :class:`GraphTargetError` for anything that is not exactly one
    reachable graph: unknown id/name, a name matching several, a graph that is
    soft-deleted (absent from the reachable set), and a graph belonging to
    another workspace (indistinguishable from unknown ON PURPOSE — the refusal
    must not confirm that another tenant's graph id exists).

    When *policy* is given (#17317), the reachable set is filtered to graphs
    that policy can read or write BEFORE matching and BEFORE any hint is
    constructed — an unreadable graph is indistinguishable from unknown.
    """
    ref = ref.strip() if isinstance(ref, str) else None
    if ref is None:
        raise GraphTargetError(_GRAPH_TYPE_REFUSAL)
    reachable = _active(reachable_graph_rows(org_id) if rows is None else rows,
                        org_id)
    if policy is not None:
        reachable = _accessible_rows(reachable, policy, writes=writes)
    names = ", ".join(_describe_graph(r) for r in reachable) or "none"
    if not ref:
        raise GraphTargetError(
            "The `graph` argument is empty. Omit it to use this workspace's "
            f"default graph, or pass one of: {names}.")
    # 1. id — exact, and allowed to win over a name that happens to collide.
    for row in reachable:
        if ref == row.get("graph_id"):
            return row
    # 1b. the #10025 identity id, matched over the SAME `reachable` set — the
    #     workspace + tombstone filters above are exactly what keeps this from
    #     becoming an IDOR: a foreign or soft-deleted row's stable id is not in
    #     the list, so it stays indistinguishable from unknown. The default
    #     row carries the sentinel in `graph_id`, so `stable_id` is the only
    #     field that can name it by id at all.
    for row in reachable:
        if row.get("stable_id") and ref == row["stable_id"]:
            return row
    # 2. namespace — the storage spelling `list_memory_graphs` returns, so a caller
    #    that read it from `tortoise_list_graphs` can pass it straight back.
    for row in reachable:
        if row.get("namespace") and ref == row["namespace"]:
            return row
    # 3. name — only when unique, case-insensitively (a user types a name, not
    #    its casing). Several matches is a REFUSAL, not a guess.
    wanted = ref.casefold()
    by_name = [r for r in reachable
               if (r.get("name") or "").casefold() == wanted]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise GraphTargetError(
            f"Graph name {ref!r} matches {len(by_name)} graphs in this "
            f"workspace: {', '.join(_describe_graph(r) for r in by_name)}. "
            "Pass the graph id instead.")
    raise GraphTargetError(
        f"No graph {ref!r} is reachable from this workspace. "
        f"Reachable graphs: {names}.")


def _row_matches_bound_graph(
    row: dict,
    bound_graph_id: str,
    bound_namespace: str | None,
) -> bool:
    """True when *row* is the same graph this credential is bound to (#16890).

    A graph-bound credential may hold a row's ``stable_id`` while
    ``graph_metadata()`` publishes the ``"default"`` sentinel in ``graph_id``
    for the workspace default row. Matching ``graph_id``, ``stable_id``, and
    (only for an id-less default row) ``namespace`` lets a credential restate
    its own bound graph as a no-op without widening reachability.
    """
    if row.get("graph_id") == bound_graph_id:
        return True
    stable_id = row.get("stable_id")
    if stable_id and stable_id == bound_graph_id:
        return True
    return bool(
        (row.get("kind") or "") == _DEFAULT_GRAPH_ID
        and not stable_id
        and bound_namespace
        and row.get("namespace") == bound_namespace
    )


def plan_graph_target(ref: Any, *, writes: bool = False,
                      delete: bool = False) -> dict | None:
    """Resolve + authorise a `graph` argument — and DO the I/O, changing nothing.

    Split from :func:`use_graph_target` because the dispatch seam is an async
    coroutine: `reachable_graph_rows` is a control-plane read (in the Supabase
    lane, up to three PostgREST round trips on a synchronous client), so it must
    run OFF the event loop. A ContextVar `.set()` inside `asyncio.to_thread`
    would die with the thread's context copy, so the read rides the thread and
    the ScopeVars are applied back on the loop — hence two functions rather than
    one. `apply_graph_target` keeps the synchronous pairing for tests and any
    caller already on a worker thread.

    `writes` selects the permission checked against the credential's immutable,
    project-narrowed effective policy: `can_write_graph` for a mutating tool,
    `can_read_graph` for a read (and maintenance) tool (#17317).

    Raises :class:`GraphTargetError` for every refusal (all of them BEFORE any
    ContextVar moves, so a refused argument cannot half-scope a request).
    """
    policy = current_effective_policy()
    if delete:
        # An agent's Delete column is independent of Write: plan graph targets
        # against write ∪ delete reachability, and let the post-resolution
        # per-graph delete gate decide the action. Legacy credentials leave
        # delete_mode None and keep mirroring their write grant.
        if getattr(policy, "delete_mode", None) is not None:
            from dataclasses import replace
            d_mode = policy.delete_mode
            if policy.write_mode == "all" or d_mode == "all":
                policy = replace(policy, write_mode="all",
                                 write_graph_id=None,
                                 write_graph_ids=frozenset())
            else:
                ids: set[str] = set()
                if policy.write_mode == "single" and policy.write_graph_id:
                    ids.add(policy.write_graph_id)
                elif policy.write_mode == "selected":
                    ids.update(policy.write_graph_ids)
                if d_mode == "single" and policy.delete_graph_id:
                    ids.add(policy.delete_graph_id)
                elif d_mode == "selected":
                    ids.update(policy.delete_graph_ids)
                if not ids:
                    policy = replace(policy, write_mode="none",
                                     write_graph_id=None,
                                     write_graph_ids=frozenset())
                elif policy.write_mode == "single" and d_mode == "single" \
                        and policy.write_graph_id == policy.delete_graph_id:
                    policy = replace(policy, write_mode="single",
                                     write_graph_id=policy.write_graph_id,
                                     write_graph_ids=frozenset())
                else:
                    policy = replace(policy, write_mode="selected",
                                     write_graph_id=None,
                                     write_graph_ids=frozenset(ids))
        writes = True
    if ref is None:
        return _plan_omitted_target(policy, writes=writes, delete=delete)
    if not isinstance(ref, str):
        # Before the transport check, so a caller's TYPE error is answered as
        # one on every transport instead of being blamed on the transport.
        raise GraphTargetError(_GRAPH_TYPE_REFUSAL)
    if _is_default_graph_ref(ref):
        return _plan_explicit_default(policy, writes=writes, delete=delete)
    org_id = _current_org_id.get()
    if not org_id or org_id == SELFHOST_ORG_ID:
        # No workspace to resolve against: stdio/self-host has no control-plane
        # graph set, so a name cannot be checked. Refusing beats attaching a
        # connection to a graph the caller did not choose.
        raise GraphTargetError(
            "The `graph` argument requires a hosted workspace connection "
            "(an OAuth or tenant-key MCP session) — this transport has no "
            "graph set to resolve it against. Omit `graph` to use the "
            "default graph.")
    rows = _rows_for_target(policy, org_id)
    bound = _current_graph_id.get()
    if bool(getattr(policy, "is_restricted", False)):
        try:
            row = resolve_graph_target(org_id, ref, rows=rows, policy=policy,
                                       writes=writes)
        except GraphTargetError:
            if bound:
                # A graph-bound credential gets its bound-refusal vocabulary
                # without naming any graph outside its effective policy.
                raise _retarget_refusal(ref) from None
            raise
    else:
        row = resolve_graph_target(org_id, ref, rows=rows)
    from tortoise.key_permissions import can_read_graph, can_write_graph
    rid = _row_real_id(row)
    if bool(getattr(policy, "is_restricted", False)):
        permitted = (can_write_graph(policy, rid) if writes
                     else can_read_graph(policy, rid))
        if not permitted:
            raise _target_refusal_for_policy(row, policy, rows, writes=writes,
                                             delete=delete)
    if (row.get("kind") or "") == _DEFAULT_GRAPH_ID:
        # An explicit default that is allowed: a bound custom credential gets
        # a real plan to switch to the default row; everything else keeps the
        # untouched path (None).
        if bound and bound != _DEFAULT_GRAPH_ID:
            return _openable_row_plan(row)
        return None
    return _openable_row_plan(row)


def use_graph_target(plan: dict | None) -> dict | None:
    """Apply a :func:`plan_graph_target` result to THIS request. No I/O.

    A resolved CUSTOM graph sets the same two ContextVars the credential
    resolution sets (`_current_graph_id` / `_current_graph_namespace`), so
    `_get_org_sdk()` opens that graph through the SAME seam — no second way to
    open a graph, and every tool benefits without a per-tool change.

    #17317: a `kind="default"` plan that carries its REAL id + namespace (the
    custom-bound asymmetric key reaching the workspace default) now switches
    the target too. The legacy default plan with no real id keeps the old
    no-op behaviour (byte-identical untouched path).
    """
    if plan is None:
        return plan
    kind = plan.get("kind") or ""
    if kind == "default":
        real_id = _row_real_id(plan)
        namespace = plan.get("namespace")
        if not real_id or not namespace:
            return plan
        current_gid = _current_graph_id.get()
        current_ns = _current_graph_namespace.get()
        if current_gid is None and current_ns is None:
            # Unbound legacy default — the untouched path sets nothing.
            return plan
        if current_gid != real_id or current_ns != namespace:
            _current_graph_id.set(real_id)
            _current_graph_namespace.set(namespace)
        _current_graph_is_default.set(True)
        return plan
    _current_graph_id.set(plan.get("graph_id"))
    _current_graph_namespace.set(plan.get("namespace"))
    _current_graph_is_default.set(False)
    return plan


def apply_graph_target(ref: str | None, *, writes: bool = False) -> dict | None:
    """Synchronous convenience: plan + use, for callers already off the loop.

    The async dispatch seam MUST use the two halves separately (see
    :func:`plan_graph_target`); tests and worker-thread callers use this.
    """
    return use_graph_target(plan_graph_target(ref, writes=writes))


def record_tenant_for_graph(plan: dict | None) -> tuple[str, str] | None:
    """The record tenant a SELECTED custom graph implies, or None (#9340).

    #17317: a default-row plan that carries its REAL id (a custom-bound
    asymmetric credential switching to the workspace default) ALSO names the
    record tenant, so the record row files under the graph the data went to.
    A legacy default row with only the `"default"` sentinel stays None (the
    credential's own `default_graph_id` already names it — #10047/#10046).
    """
    if plan is None:
        return None
    kind = plan.get("kind") or ""
    if kind == "default":
        real_id = _row_real_id(plan)
        if not real_id:
            return None
        org_id = _current_org_id.get()
        if not org_id:
            return None
        # A credential ALREADY bound to the default row has an ambient tenant
        # that names it (#10047/#10046) — install nothing. Only a credential
        # bound elsewhere switching TO the default needs this install (#17317).
        bound_id = _current_cred_bound_graph_id.get()
        if bound_id is not None and bound_id == real_id:
            return None
        if bound_id is None:
            policy = current_credential_policy()
            if (getattr(policy, "write_mode", "") == "single"
                    and getattr(policy, "write_graph_id", None) == real_id):
                return None
            if (getattr(policy, "read_mode", "") == "selected"
                    and getattr(policy, "read_graph_ids", frozenset())
                    == frozenset({real_id})):
                return None
        from tortoise.record_writer import record_tenant_for
        from tortoise.supabase_control import is_supabase_enabled

        return record_tenant_for({"org_id": org_id, "graph_id": real_id},
                                 control_plane_ids=is_supabase_enabled())
    org_id = _current_org_id.get()
    graph_id = plan.get("graph_id")
    if not org_id or not graph_id:
        return None
    from tortoise.record_writer import record_tenant_for
    from tortoise.supabase_control import is_supabase_enabled

    return record_tenant_for({"org_id": org_id, "graph_id": graph_id},
                             control_plane_ids=is_supabase_enabled())


# ── #17317 Wave 2: credential policy + project narrowing ────────────────


class ProjectOrgMismatchError(ValueError):
    """A project routing header named a different workspace than the credential."""


def _fallback_context_policy():
    """Derive a policy from the legacy ContextVars when none was set (#17317).

    Real requests always have `_current_cred_policy` set by the middleware; this
    keeps direct unit-test / worker callers that only set `_current_graph_id`
    working with the same old semantics (a bound graph is read/writable, other
    graphs refused; unbound is unrestricted).
    """
    from tortoise.key_permissions import normalize_credential_policy
    bound = _current_graph_id.get()
    raw_scopes = _current_scopes.get()
    raw_legacy = _current_legacy_full_access.get()
    if raw_scopes is None and raw_legacy is None:
        legacy_flag = True
        scopes: list = []
    else:
        legacy_flag = bool(raw_legacy)
        scopes = list(raw_scopes or [])
    return normalize_credential_policy({
        "key_id": "ctx",
        "graph_id": bound,
        "scopes": scopes,
        "legacy_full_access": legacy_flag,
        "delegation_depth": None,
        "read_scope_mode": "legacy",
        "read_graph_ids": [],
    })


def current_credential_policy():
    """The IMMUTABLE credential policy for this request (never header-narrowed)."""
    policy = _current_cred_policy.get()
    if policy is not None:
        return policy
    return _fallback_context_policy()


def current_effective_policy():
    """The effective policy: credential ∩ project narrowing headers (#17317)."""
    policy = _current_effective_policy.get()
    if policy is not None:
        return policy
    return current_credential_policy()


def _row_id_resolver(rows: list[dict] | None):
    if rows is None:
        return None
    active = [r for r in rows if isinstance(r, dict)
              and (r.get("status") or "active") == "active"]

    def _resolve(ref: str) -> str | None:
        if not isinstance(ref, str):
            return None
        value = ref.strip()
        if not value or value == "*":
            return None
        for row in active:
            if (value == row.get("graph_id")
                    or (row.get("stable_id") and value == row["stable_id"])
                    or (row.get("namespace") and value == row["namespace"])):
                return _row_real_id(row)
        wanted = value.casefold()
        matches = [r for r in active
                   if (r.get("name") or "").casefold() == wanted]
        if len(matches) == 1:
            return _row_real_id(matches[0])
        # A value that names no row is treated as a direct graph-id token (the
        # intersection can only NARROW — a name that equals a grant id is that
        # id; anything else drops out). The default sentinel is never an id.
        if value == _DEFAULT_GRAPH_ID:
            return None
        return value
    return _resolve


def project_narrowing_needs_graph_rows(headers: object) -> bool:
    """True when a narrowing header carries a graph value that may need mapping."""
    from tortoise.project_routing import parse_project_narrowing_headers
    narrowing = parse_project_narrowing_headers(headers)
    if not (narrowing.write_graph_present or narrowing.read_graphs_present):
        return False
    if narrowing.write_graph_present and narrowing.write_graph is not None:
        return True
    if narrowing.read_graphs_present:
        reads = narrowing.read_graphs
        if reads == ("*",) or reads == " *":
            return False
        if reads:
            return True
    return False


def apply_project_narrowing_headers(
    policy: object,
    headers: object,
    *,
    org_id: str | None,
    rows: list[dict] | None = None,
):
    """Narrow *policy* by the request's secret-less project headers (#17317).

    Raises :class:`ProjectOrgMismatchError` when `X-Tortoise-Org` is present and
    does not match the credential's resolved workspace. The result is ALWAYS
    `credential ∩ header`: strictly narrowing, never widening.
    """
    from tortoise.key_permissions import intersect_project_narrowing
    from tortoise.project_routing import parse_project_narrowing_headers
    narrowing = parse_project_narrowing_headers(headers)
    if narrowing.org is not None and narrowing.org != (org_id or ""):
        raise ProjectOrgMismatchError(
            "X-Tortoise-Org does not match the credential's workspace.")
    if not (narrowing.write_graph_present or narrowing.read_graphs_present):
        return policy
    reads = narrowing.read_graphs
    if reads == ("*",):
        reads_value: object = "*"
    else:
        reads_value = tuple(reads) if reads else ()
    return intersect_project_narrowing(
        policy,
        write_graph=narrowing.write_graph,
        write_graph_present=narrowing.write_graph_present,
        read_graphs=reads_value,
        read_graphs_present=narrowing.read_graphs_present,
        resolve_id=_row_id_resolver(rows),
    )


# ── HTTP tool allow-list (derived from registry; #454) ────────────────
# New tools are EXCLUDED from the tenant HTTP surface unless registered with
# http_policy=True in tool_registry.py. Zero manual sync — see #454.
from tortoise.tool_registry import get_http_allowed as _get_http_allowed  # noqa: E402, I001
HTTP_ALLOWED: frozenset[str] = _get_http_allowed()


# JSON-RPC error codes (D9)
ERR_UNAUTHORIZED = -32001
ERR_RATE_LIMIT = -32002
ERR_EXCLUDED = -32004
ERR_REGISTRY = -32005
# #308 (R5): suspended org — mirrors REST 403 SUSPENDED (appeal link in data)
ERR_SUSPENDED = -32006
# #3834: the transport-level wait bound was breached — the server stopped
# waiting before a response was ready. On the REST surface this is the code in
# the JSON-RPC 504 body returned by ``hosted_api.WaitBoundMiddleware``. On the
# MCP surface it is the code in the refused tool result
# (``mcp_server._await_under_mcp_wait_bound``): the MCP SDK converts
# tool-handler exceptions to ``CallToolResult(isError=True)``
# (``mcp/server/lowlevel/server.py::_make_error_result``), so once the SSE
# stream is open a raised ``McpError`` loses its code and ``data`` — the result
# is the channel that can still carry the retry signal.
#
# WHICH field inside that result carries it depends on the tool's envelope
# (#8482). For a tool with no wrap envelope it is ``structuredContent.error``.
# For the 13 wrap-envelope tools (``x-fastmcp-wrap-result``) the payload is
# re-homed on the result's ``_meta.tortoise_error`` instead — the same
# ``{code, message, data}`` mapping — because the repair that moves a
# schema-violating payload off ``structuredContent`` is exactly what drops it
# (``mcp_server._schema_error_result``). Either way the advertised delay is
# ``error.data.retry_after`` (#3851's shape).
#
# -32009, NOT -32007: the ERR_* namespace is split across this module and
# ``mcp_server.py``, and -32007 is already ``ERR_QUOTA_SERVER`` there (see the
# ``#329`` namespace note above ``ERR_QUOTA_SERVER`` in ``mcp_server.py``, which
# already tracks the ``-32006`` quota/suspended collision as a known defect).
# Reusing -32007 would make a wait-bound refusal indistinguishable from a
# server-quota refusal.
ERR_TIMEOUT = -32009


# ── #3834: the transport-level wait bound's VALUE and refusal vocabulary ───
# The bound is enforced at two seams — ``hosted_api.WaitBoundMiddleware`` for
# the REST routes and ``mcp_server._await_under_mcp_wait_bound`` for the MCP
# tool dispatch — and this module is the only place both can share without an
# import cycle (``hosted_api`` imports ``mcp_server``, which imports this
# module). It is also the transport-NEUTRAL home: these three constants carry no
# REST- or MCP-specific behaviour, unlike ``hosted_api._TRANSPORT_WAIT_BOUND_
# EXEMPT``, which is a REST-only route exemption and stays there.
#
# The number is not chosen here: it is the value the owner pinned for this
# question (10 s, under the 15 s flat budget of the narrowest uncontrolled
# client, D-12) and it is re-homed unchanged. It is a module constant rather
# than an env knob on purpose — once a caller codes to the number, a silent
# env change is a client-visible contract change (owner's own framing).
#
# Why the bound is justified even though the tail it cuts is small: the measured
# maximum MCP tool-call latency sits ABOVE the 15 s client budget, so for that
# tail the bound does not abandon work that would otherwise have succeeded — it
# converts an opaque client-side timeout into a legible refusal. Measured on the
# TRANSPORT-wide population (the 7,795 `mcp_tool_call` events in
# `~/.tortoise/analytics_fallback.jsonl`; 22,510 events in the file at this
# measurement, nearest-rank quantiles on `latency_ms`): p50 26 ms, p95 2,213 ms,
# p99 22,476 ms, max 157,116 ms; 162 calls (2.1%) exceed the bound. ⚠️ Caveat
# that travels with these numbers: this is the MCP transport PER TOOL CALL, not
# the REST HTTP request wait — the best available proxy, not the same quantity.
# The 10 s value itself was derived from the ask lane's distribution at
# derivation time (n=573, 1 call > 10 s) and re-homed onto this wider one; the
# breach event exists so that the difference is measurable in production rather
# than assumed.
_TRANSPORT_WAIT_BOUND_S = 10.0

#: Seconds advertised as the back-off on a breach. Ships WITH the bound as one
#: unit — a bound alone turns an invisible failure into a visible one with no
#: recovery. This is the single source for the number: the message below carries
#: no literal, and the REST ``Retry-After`` header and the JSON-RPC
#: ``error.data.retry_after`` both read it.
#:
#: ⚠️ It MUST NOT be shorter than ``_TRANSPORT_WAIT_BOUND_S``. Every breach was
#: caused by work that exceeded the bound, so a shorter advertised delay tells a
#: compliant caller to re-enter the SAME slow operation while the abandoned
#: attempt is still running. What the SHIPPED pair 10/10 BUYS is only a FLOOR:
#: a compliant caller cannot re-enter before the bound elapses, so overlap now
#: requires work that outlives ``bound + retry_after`` (≈20 s). That is NOT an
#: elimination — the measured tail above exceeds it (p99 22,476 ms, max
#: 157,116 ms), so a retry can still land while the abandoned original runs,
#: and for a non-idempotent tool the original can still commit AFTER the caller
#: was told to retry — duplicate side effects. The record below is for the
#: PRE-FIX pair: at the pre-fix bound/retry = 10/2 the steady-state concurrent
#: copies of one logical operation WERE 5 (measured at 1/50 scale: refusals=5,
#: dispatches_started=5, peak_concurrent=5 for ONE logical operation). A prose
#: caveat does not discharge this: retry middleware acts on status/code/header,
#: not on the body. Do NOT "simplify" the retry constant back to 2. Pinned by
#: ``tests/test_transport_wait_bound.py::
#: test_retry_signal_is_never_shorter_than_the_bound``.
_TRANSPORT_WAIT_RETRY_AFTER_S = 10

#: The readable refusal. Static and digit-free (the advertised delay has exactly
#: one source, above) and transport-neutral (it also ships on the MCP surface,
#: which has no header). Answers the three things a caller must be able to read
#: at the call site: what happened, whether to retry, and how long to wait.
_TRANSPORT_WAIT_BOUND_MESSAGE = (
    "The server's wait budget for this request was exceeded before a response "
    "was ready. The work may still complete on the server. Wait for the "
    "advertised delay before retrying, and retry only if repeating the "
    "operation is safe."
)

#: The refusal for a WRITE that was never DISPATCHED — the transport refused
#: before the seam scheduled any work (or the argument check had already been
#: answered). Its own message, because it says the OPPOSITE of the
#: dispatched-write one below about whether a write can be in flight: here
#: nothing was sent, so nothing can complete, and re-sending is the safe action
#: rather than a risk. Serving the dispatched-write prose on this arm told a
#: caller to reconcile a write it never issued AND to withhold the safe re-send
#: (#10849 review).
_TRANSPORT_WAIT_BOUND_NOT_SENT_MESSAGE = (
    "The server's wait budget for this request was exceeded before a response "
    "was ready, and this request was refused BEFORE any work started — nothing "
    "was sent, so nothing was written and there is nothing to reconcile. "
    "Re-sending it is safe once the advertised delay has elapsed."
)

#: The refusal when the graph LOOKUP's own margin cut the call while the request
#: still had time on the clock (#11153 review round 9). Deliberately NOT the
#: shared wording above: there the budget was not exceeded and nothing was
#: executed, so "the work may still complete on the server" is false on both
#: counts. Declared HERE, next to its siblings, so the classifier below can see it
#: — the producer (`mcp_server._resolve_graph_argument`) writes this constant, and
#: a copy of the sentence in two files is how a reworded message silently turns a
#: designed refusal into a "crash" at every consumer.
_REFUSAL_GRAPH_LOOKUP_MARGIN_MESSAGE = (
    "The graph lookup for this request did not finish inside the time it had "
    "left, so the call was not executed. "
)

#: #16416: the auth control-plane pool REFUSED the graph lookup (saturated
#: backlog) — the lookup was never submitted, so no time budget was exceeded.
#: Registered below so it stays a DESIGNED retryable refusal, not a crash.
_REFUSAL_GRAPH_LOOKUP_POOL_SATURATED_MESSAGE = (
    "The graph lookup for this request could not be started because the "
    "server's lookup pool is saturated, so the call was not executed. "
)

#: The LEAD of the sensitive-op rate-limit refusal (429) — the last designed
#: refusal a tool caller can receive as prose (the per-op detail is appended by
#: `hosted_api._sensitive_op_budget`, the producer, which writes this constant).
_REFUSAL_RATE_LIMIT_LEAD = "Rate limit exceeded for "

#: The leads of the GRAPH-TARGET refusals — `_retarget_refusal`, the resolver's
#: "No graph … is reachable" answer, and the `graph`-argument guards all raise this
#: family, and each reaches a caller as `ToolError(str(exc))`
#: (`mcp_server._resolve_graph_argument`). They are DESIGNED refusals: a graph-bound
#: credential declining to be re-targeted is the surface working correctly. Two
#: consumers need the classification (#11153 review round 10, measured):
#: `read_points` has only `except C.CurationRefused` around its query, so an
#: unclassified refusal escaped as an uncaught `ToolError` traceback (rc 1) instead of
#: the rc-3 path that keeps its offset/row diagnostic — ⛔ and NOT because it takes a
#: graph fallback: it deliberately does NOT (it has no `_looks_like_graph_refusal` arm,
#: and adding one would re-read a DIFFERENT graph while the artifact is stamped with the
#: requested one, the census-mixing failure `_section`'s own comment forbids); and
#: `tortoise-client call` printed `call failed:` for a refusal.
#: ⛔ LEADS, not whole messages: each embeds caller-specific detail (the requested
#: graph, this transport's capabilities), and they live HERE beside their siblings so
#: a reworded producer cannot silently re-open rc 1.
#: ⛔ DELIBERATELY EXCLUDED — TWO arms, named so the gap is not rediscovered as a bug:
#: (a) "`<tool>` does not take a `graph` argument" (`mcp_server._take_graph_argument`):
#: a USAGE error the caller fixes by removing the argument, and its message begins
#: with the tool NAME, so no stable prefix exists to key on;
#: (b) the cannot-be-opened arm (`plan_graph_target`'s
#: `f"Graph {_describe_graph(row)} cannot be opened: …"`): the GRAPH NAME sits
#: immediately after "Graph ", so no prefix short of the name itself exists.
#: ⛔ The bare lead `"Graph "` was tried and REMOVED — it is 6 characters and matched
#: unrelated prose that must stay CRASH-class: measured, it classified
#: "Graph disclosure: 3 rows were read from …" (an informational note),
#: "Graph limit reached for this workspace." and "Graph was purged by an operator."
#: as DESIGNED REFUSALS, which silences a crash page — the exact INVERSE of the
#: defect #11153 fixes. A generic lead is worse than a missing one.
#: Both arms stay crash-class on purpose; the CLI still surfaces their text through
#: `describe_failure`, and no census site would take a graph fallback for them.
_REFUSAL_GRAPH_TARGET_LEADS = (
    "This credential is bound to one graph and cannot be re-targeted ",
    "The `graph` argument requires a hosted workspace connection ",
    "The `graph` argument must be a graph id or name ",
    "The `graph` argument is empty. ",
)

#: Refusals whose VARIABLE comes FIRST, so no prefix can carry their identity: matched
#: on a stable INTERIOR phrase instead of a lead. Their two messages are the resolver's
#: (`No graph {ref!r} is reachable from this workspace. Reachable graphs: …` and
#: `Graph name {ref!r} matches {n} graphs in this workspace: …`), so the only text that
#: survives a caller-supplied name is in the middle — and a lead that stops at the
#: variable (`"No graph "`, `"Graph name "`) matches neighbours, which is the measured
#: failure that removed the bare `"Graph "` lead (see the note beside
#: `_REFUSAL_AUTHZ_LEADS`).
_REFUSAL_GRAPH_RESOLVER_PHRASES = (
    "is reachable from this workspace.",
    "graphs in this workspace:",
)

#: The leads of the AUTHORIZATION refusals — the ones a scoped or graph-bound key
#: receives from the dispatch seam itself (`mcp_server._enforce_mcp_tool_scope`,
#: `_reject_graph_bound_mcp_org_surface`). They are DESIGNED refusals: the seam
#: classifies them `auth_error` (`_classify_mcp_call_error`), and fastmcp hands their
#: text to the caller as a bare `ToolError`. They were registered by NOBODY until
#: round 11, so both consumers reported a scope denial as a crash — `curate_graph`
#: re-raised it (uncaught traceback, rc 1, instead of rc 3 with the actionable text)
#: and the CLI printed `call failed:` for the most common refusal a scoped key gets.
#: ⛔ Each lead is the message's own stable opening INCLUDING the words after the
#: variable ("for tool …", "cannot access …"): a lead short enough to match a
#: neighbour is worse than a missing one, because it silences a crash page
#: (see `_REFUSAL_GRAPH_TARGET_LEADS` for the measured example).
_REFUSAL_AUTHZ_UNKNOWN_TOOL_LEAD = "Unknown tool "
_REFUSAL_AUTHZ_WRITE_SCOPE_LEAD = "Key lacks graphs:write scope for tool "
_REFUSAL_AUTHZ_READ_SCOPE_LEAD = "Key lacks a graph data scope (graphs:read) for tool "
_REFUSAL_AUTHZ_GRAPH_SCOPED_LEAD = "Graph-scoped keys cannot access "
_REFUSAL_AUTHZ_POLICY_WRITE_LEAD = "Writes are disabled by this credential's or request's graph policy for tool "
_REFUSAL_AUTHZ_POLICY_READ_LEAD = "Reads are disabled by this credential's or request's graph policy for tool "
_REFUSAL_AUTHZ_AGENT_ACTION_LEAD = "Agent credential lacks the required capability for tool "
_REFUSAL_AUTHZ_LEADS = (
    _REFUSAL_AUTHZ_UNKNOWN_TOOL_LEAD,      # "… — denied (not present in the registry)."
    _REFUSAL_AUTHZ_WRITE_SCOPE_LEAD,
    _REFUSAL_AUTHZ_READ_SCOPE_LEAD,
    _REFUSAL_AUTHZ_GRAPH_SCOPED_LEAD,
    _REFUSAL_AUTHZ_POLICY_WRITE_LEAD,
    _REFUSAL_AUTHZ_POLICY_READ_LEAD,
    _REFUSAL_AUTHZ_AGENT_ACTION_LEAD,
)

#: The refusal as a caller of a MUTATING tool must read it (#10849).
#:
#: ``_TRANSPORT_WAIT_BOUND_MESSAGE`` above is transport-neutral, so on the write
#: surface it says something true but not actionable: "the work may still
#: complete" is a fact a caller cannot branch on, and the two natural readings of
#: a refusal are BOTH wrong for a write. Read as "nothing happened" it makes the
#: caller skip a write that landed — the false negative #10849 reports the
#: fleet's lanes recording on this signal. Read as "failed, so retry" it
#: duplicates every non-idempotent write (``tortoise_create_operator`` has no
#: dedup, and a duplicated IMPL/NAND double-counts the claim's EP weight —
#: measured on #10849).
#:
#: This is a SEPARATE constant rather than an edit to ``_TRANSPORT_WAIT_BOUND_
#: MESSAGE`` on purpose: the REST arm (``hosted_api.WaitBoundMiddleware``) never
#: learns which tool was called, so it cannot claim anything about a mutation,
#: and that body is read by identity from every caller (`tests/_verdict.py`
#: compares against this same constant, and
#: ``tests/test_transport_wait_bound.py`` asserts its shape: three substrings and
#: digit-freeness). A rewrite that keeps that shape would pass every test — so it
#: is the IDENTITY and the shape that are pinned, not the bytes. The write
#: ambiguity belongs to the seam that DOES know the tool name —
#: ``mcp_server._wait_bound_refusal_result``.
#:
#: Static and digit-free for the same reason as the messages above: the
#: advertised delay has exactly one source (``_TRANSPORT_WAIT_RETRY_AFTER_S``).
_TRANSPORT_WAIT_BOUND_WRITE_MESSAGE = (
    "The server's wait budget for this request was exceeded before a response "
    "was ready. This call targets a WRITE surface: unless it was a preview, the "
    "write may still complete on the server, so this refusal is NOT a statement "
    "that nothing was written. Read error.data.committed — or, on a tool with a "
    "wrapped result, _meta.tortoise_error.data.committed — then follow its "
    "retry_rule: that field — not this message, and not the tool's idempotency "
    "hint — is what decides whether a repeat is safe for THIS call, because a "
    "converging operation can still be called in a way that does not converge. "
    "Wait for the advertised delay before retrying."
)

#: The prose refusals `mcp_client.refusal_message` recognises. ONE collection, read
#: by the classifier that keeps a designed refusal apart from a server CRASH
#: (`Error calling tool: TypeError: …`). A refusal added without an entry here does
#: not merely go unclassified: it reads as a crash at every consumer (rc 1 instead
#: of rc 3 in `tools/curate_graph.py`, `call failed:` instead of the refusal payload
#: in the CLI, round 9's measured finding). The JSON-envelope arm is matched
#: separately, by parsing.
#:
#: ⛔ SCOPE: an earlier version of this comment said "Every DESIGNED tool-level
#: refusal whose MESSAGE is PROSE", which was FALSE at the time — the
#: `graph`-ARGUMENT family (`mcp_auth.GraphTargetError`) was missing and the CLI
#: reported it as a crash. It is registered now, through
#: `_REFUSAL_GRAPH_TARGET_LEADS` above (declared there, beside the producers' other
#: constants), so the exhaustive claim holds for the arms that carry a STABLE lead.
#: ⛔ TWO arms remain OUT by design, and they are named beside that tuple so neither
#: gap is rediscovered as a bug: `_take_graph_argument`'s "`<tool>` does not take a
#: `graph` argument" (tool NAME leads) and the cannot-be-opened arm (GRAPH NAME
#: leads). Both stay crash-class (the CLI still prints their text through
#: `describe_failure`). A bare `"Graph "` lead was tried and removed — it classified
#: "Graph disclosure: …" and "Graph was purged…" as refusals, silencing crashes.
#: ⛔ The other graph-target arms are classified where it matters for routing —
#: `curate_graph` reads them through `_looks_like_graph_refusal` — for the arms whose
#: wording that classifier matches (`cannot be re-targeted`, `No graph …
#: reachable`, `graph-bound`). ⚠️ It does NOT match the hosted-workspace or
#: multi-match arms, which still raise rather than taking the credential-bound
#: fallback; that predates this PR (they raised as `ToolError` before) and is
#: tracked separately rather than claimed here.
#:
#: ⛔ ALL THREE `-32009` wait-bound arms are named, including the WRITE one, rather
#: than leaning on the base message's leading 60 characters: they agree today only
#: by that prefix coincidence, and the prose is user-facing text a human may reword.
#: A reworded WRITE arm would slip the match and a refused WRITE would re-raise as
#: rc 1 "the run crashed" — the class rounds 4 and 8 closed.
REFUSAL_PROSE_MESSAGES = (
    _TRANSPORT_WAIT_BOUND_MESSAGE,
    _TRANSPORT_WAIT_BOUND_NOT_SENT_MESSAGE,
    _TRANSPORT_WAIT_BOUND_WRITE_MESSAGE,
    _REFUSAL_GRAPH_LOOKUP_MARGIN_MESSAGE,
    _REFUSAL_GRAPH_LOOKUP_POOL_SATURATED_MESSAGE,
    _REFUSAL_RATE_LIMIT_LEAD,
    *_REFUSAL_GRAPH_TARGET_LEADS,
    *_REFUSAL_AUTHZ_LEADS,
)

#: Every DESIGNED refusal whose identity is a stable INTERIOR phrase rather than a lead
#: — the ones whose producer puts a caller-supplied value first. Read by
#: `mcp_client.refusal_message` through the same registry path as the leads; kept
#: SEPARATE so no one "tidies" a free-floating `"No graph "` lead back into the tuple.
REFUSAL_PROSE_PHRASES = (
    *_REFUSAL_GRAPH_RESOLVER_PHRASES,
)


def idempotency_key_from_scope(scope) -> str:
    """Read the optional ``X-Idempotency-Key`` header from an ASGI scope.

    Returns ``""`` when absent or when the scope is not an HTTP mapping. The
    raw value is never logged or published; callers pass it only to
    :func:`wait_bound_idempotency_fingerprint` (or the demand route's own
    server-built key) and publish the resulting fingerprint.
    """
    if not isinstance(scope, dict):
        return ""
    for key, value in scope.get("headers") or ():
        try:
            key_b = (key.encode("latin-1") if isinstance(key, str)
                     else bytes(key))
            if key_b.lower() != b"x-idempotency-key":
                continue
            val_b = (value.encode("latin-1") if isinstance(value, str)
                     else bytes(value))
            return val_b.decode("latin-1").strip()
        except Exception:
            continue
    return ""


def wait_bound_idempotency_fingerprint(org_id: str, target: str,
                                       idem_key: str | None) -> str:
    """Server-computed observation fingerprint for wait-bound telemetry (#13173).

    ``""`` when unkeyed. When a client supplied ``X-Idempotency-Key``, the
    identity is built server-side from org + target + header and hashed: the
    raw client string never reaches analytics, a log line, or an in-process
    label.

    ⛔ This is the WAIT-BOUND OBSERVATION fingerprint (joins a breach row to
    its abandoned-dispatch outcome row for one request). It is NOT the demand
    store's record fingerprint (``demand.idempotency_fingerprint`` hashes
    ``org_key:integration_key:header``): cross-reconciling to a stored demand
    record still requires that route's own computed fingerprint.
    """
    key = (idem_key or "").strip()
    if not key:
        return ""
    raw = f"{org_id or ''}:{target or ''}:{key}".encode()
    return hashlib.sha256(b"tortoise:wait_bound:idem:v1:" + raw).hexdigest()[:32]


#: Shared ASGI ``scope["state"]`` key carrying the identity the MCP seam
#: stamps at dispatch entry (org, tool, fingerprint). WaitBoundMiddleware
#: adopts it on a later refusal so a reverse-order breach row and the seam's
#: outcome row share org/tool/fingerprint for joinability (#13173 review).
WAIT_BOUND_IDENTITY_STATE_KEY = "_wait_bound_outcome_identity"

#: Task attribute used to carry the wait-bound outcome context from the
#: detector (which knows org/tool/route/fingerprint) to the abandonment
#: callback (which runs later, when the dispatch finally settles). Keeping it
#: on the task preserves the existing single-argument tracker signatures that
#: tests monkeypatch.
_WAIT_BOUND_TASK_META_ATTR = "_tortoise_wait_bound_outcome_meta"


def attach_wait_bound_outcome_meta(task, *, surface: str, org_id: str = "",
                                   tool_name: str = "", route_path: str = "",
                                   method: str = "",
                                   idempotency_fingerprint: str = "") -> None:
    """Attach the outcome context a late abandonment callback must report."""
    with contextlib.suppress(Exception):
        setattr(task, _WAIT_BOUND_TASK_META_ATTR, {
            "surface": surface,
            "org_id": org_id or "",
            "tool_name": tool_name or "",
            "route_path": route_path or "",
            "method": method or "",
            "idempotency_fingerprint": idempotency_fingerprint or "",
        })


def wait_bound_outcome_meta(task) -> dict:
    """Read the outcome context attached to an abandoned task (or ``{}``)."""
    meta = getattr(task, _WAIT_BOUND_TASK_META_ATTR, None)
    return dict(meta) if isinstance(meta, dict) else {}


def abandoned_task_outcome(task, *, result_is_failure=None) -> str:
    """Classify a settled abandoned task as landed / failed / cancelled.

    Retrieves the task's exception (so it is never reported as un-retrieved)
    and classifies: cancelled tasks are ``cancelled``, a raised exception is
    ``failed``, and a completed dispatch without an exception is ``landed`` —
    unless the caller supplies ``result_is_failure(result)`` and it reports a
    handled failure (e.g. an HTTP error status or an MCP error result), in
    which case the outcome is ``failed`` (no exception but the write did not
    succeed).
    """
    try:
        if task.cancelled():
            return "cancelled"
        if task.exception() is not None:
            return "failed"
        if result_is_failure is not None:
            try:
                if result_is_failure(task.result()):
                    return "failed"
            except BaseException:
                return "failed"
        return "landed"
    except BaseException:
        try:
            return "cancelled" if task.cancelled() else "failed"
        except BaseException:
            return "failed"


#: A bounded exception CLASS name for wait-bound telemetry. This is an
#: allow-list of class-name shapes only — never an exception message, path,
#: query or tenant datum (#17072).
_ERROR_CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def bounded_error_class(value: object) -> str | None:
    """Return a publishable exception class name, else ``None``."""
    if isinstance(value, BaseException):
        value = type(value).__name__
    if isinstance(value, str) and _ERROR_CLASS_RE.match(value):
        return value
    return None


def abandoned_task_error_class(task) -> str | None:
    """The bounded exception class of a settled abandoned task, or ``None``.

    Reads the task exception (marking it retrieved) and returns only its class
    name. Cancelled tasks report ``CancelledError``; a task that completed
    normally (including a handled non-2xx HTTP response) reports ``None`` — its
    handled failure has no exception class to report honestly.
    """
    try:
        if task.cancelled():
            return "CancelledError"
        exc = task.exception()
        if exc is not None:
            return bounded_error_class(exc)
    except BaseException:
        return None
    return None


def _sanitize_for_log(value: str) -> str:
    """Escape the control characters that can forge a log line or an ANSI
    escape, for a log AND a telemetry sink (the sanitized form is passed to
    both).

    Lives HERE, not in ``hosted_api``, for the same reason the bound's
    constants do (#3834): both surfaces need it — the REST arm sanitizes the
    route path, the MCP arm the client-supplied tool name — and ``mcp_server``
    must not import ``hosted_api`` on the fast path (that import builds the
    whole hosted FastAPI app). This module is the neutral home both surfaces
    already share.

    The ASGI server percent-DECODES the path, so ``/v1/x/%0d%0aFORGED`` arrives
    with embedded CR/LF; escaped verbatim it forges log lines. CR/LF alone is
    not the whole class (code-review round 2): VT/FF/ESC/NUL, DEL, the C1 range
    (U+0085 NEL and U+009B CSI are line-break / escape introducers to Unicode-
    aware readers) and U+2028/U+2029 all do the same. CR/LF/TAB keep their
    readable backslash escapes so existing log greps still match. This is
    deliberately BROADER than ``tortoise/schemas.py``'s C0-only control-char
    validation: that rejects a user field; this escapes a value bound for a log
    line and a telemetry sink.
    """
    out = []
    for ch in value:
        if ch == "\r":
            out.append("\\r")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch < " " or "\x7f" <= ch <= "\x9f":
            out.append(f"\\x{ord(ch):02x}")
        elif ch in ("\u2028", "\u2029"):
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


# ── #4055: keep one-time PROCESS SETUP out of the wait budget ──────────────
# The bound times the WAITING, not the SETTING UP (owner ruling on #4055,
# comment 5845912938: "Option 2 — lift the one-time load out of the bounded
# section"). The collision it fixes: the first embedding request after a
# process start runs ``EmbeddingModel.get()``, whose one-time load is sized
# above this bound by the codebase's own constant (``_LOAD_TIMEOUT_S``, 300.0
# since #13674; 90.0 when this was written, 270.0 in the test lane, #6960) and
# measured ~27s cold — so the request was
# refused 504 while the load still ran, order- and env-dependently (the
# rotating `python-ci` red on `main`).
#
# Why a clock exemption and not a startup pre-warm: the owner rejected the
# startup pre-warm (it changes the selfhost startup contract and needs no
# change here), and a route/tool allowlist for eager warming would drift
# across 126 routes / ~80 tools and load a model on shards that never embed.
# This reads the embedder's own one-time-load state (``embeddings.EmbeddingModel``)
# only when a deadline has ALREADY fired, so the ordinary path pays nothing.
# ``TORTOISE_EMBEDDER_WARMUP`` does NOT gate this path, and that is the point:
# the exemption reads the embedder's load state, not the flag. A hosted
# lifespan pre-warm that DOES run (``hosted_api._prewarm_embeddings`` — itself
# gated on the flag as of #7809, so ``=0`` skips it entirely) is process setup
# no request owns: it stamps no setup clock (``EmbeddingModel.background_load``),
# so a process that runs the hosted lifespan can hold a load no request asked
# for. Background pre-warms are excluded at the source, so this exemption
# fires for the REQUEST that triggered a load and nothing else.
#
# ⚠️ OPEN (measured, #4055) — this exemption does NOT close that issue:
#   1. The load that blocks the issue's own reproduction is the LIFESPAN
#      PRE-WARM. It is ownerless by design, so it never stamps the clock this
#      reads and the request is still refused 504. #4055 records the
#      reproduction failing at head b38fc2219 for exactly this reason.
#   2. A SECOND concurrent request that blocks on the same in-flight
#      REQUEST-owned load is refused as well: admission is by owner IDENTITY,
#      so it does not inherit the triggering request's exemption.
# Both belong to #4055, not to this change — which is why the PR references the
# issue rather than closing it.
_COLD_SETUP_POLL_S = 0.05


def _cold_setup_ran_during(reference: float, owner: object | None = None) -> bool:
    """True when a REQUEST-OWNED one-time embedder load sits in this wait.

    A load is admitted only when ALL of the following hold (see
    ``EmbeddingModel.one_time_setup_owned_and_started_since``):

    * it is currently IN FLIGHT — a load that started during the wait but
      COMPLETED before the deadline is not setup this request is still waiting
      on, so exempting it would re-arm the full bound for work that is entirely
      the request's own (P1);
    * it STARTED at/after ``reference`` — the request whose wait began at
      ``reference`` did not merely overlap an older load;
    * ``owner`` IDENTIFIES this request — a concurrent request that started the
      one-time load inside this request's wait is not this request's setup
      (P2). ``owner`` is the token the caller bound with
      ``embeddings.request_load_owner``; ``None`` never admits.

    A BACKGROUND pre-warm (#2952, the hosted ``_prewarm_embeddings`` thread) is
    deliberately NOT admitted: it is process setup no request owns, so it never
    stamps the clock this reads (``EmbeddingModel.background_load``). A request
    that merely overlaps a pre-warm is waiting on init it did not trigger, and
    exempting it turned a genuine breach into a false success (a sibling test's
    app lifespan pre-warm leaked its load into the next request's wait).

    Never raises: the embedder is optional (the ``embeddings`` extra may be
    absent), and a wait-bound seam must not fail because a probe did.
    """
    try:
        from tortoise.embeddings import EmbeddingModel
    except Exception:  # noqa: BLE001, RUF100 — the embedder is optional; no bound may depend on it
        return False
    return EmbeddingModel.one_time_setup_owned_and_started_since(reference, owner)


async def _drain_cold_setup() -> None:
    """Wait out an in-flight one-time embedder load, OFF the request budget.

    Bounded by the embedder's OWN ``_LOAD_TIMEOUT_S`` (the load attempt cannot
    outlive its join timeout), so this cannot hang a request on a wedged model.
    Polling, not an event await: the check is a lock-free bool read, this fires
    at most once per process, and a poll keeps the ordinary path free of any
    thread hand-off.
    """
    try:
        from tortoise.embeddings import EmbeddingModel
    except Exception:  # noqa: BLE001, RUF100 — the embedder is optional
        return
    while EmbeddingModel.one_time_setup_in_progress():
        deadline = EmbeddingModel.one_time_setup_deadline()
        if deadline is None:
            # No recorded start to bound against (the two are set together in
            # ``__init__``, so this is defensive): stop rather than spin, and
            # let the caller's re-armed bound decide.
            return
        if time.monotonic() >= deadline:
            return
        await asyncio.sleep(_COLD_SETUP_POLL_S)


async def await_under_wait_bound(task: asyncio.Task, timeout: float, *,
                                 reference: float, owner: object | None = None,
                                 on_starved: Callable[[float], None] | None = None,
                                 budget_state: dict | None = None):
    """Await ``task`` under ``timeout``, exempting one-time PROCESS SETUP (#4055).

    Both bound seams (REST ``hosted_api.WaitBoundMiddleware`` and MCP
    ``mcp_server._await_under_mcp_wait_bound``) delegate here, for the same
    reason the number itself lives in this module: one implementation, no
    drift between the surfaces.

    Semantics, stated precisely because a bound is a promise:

    * the ORDINARY request is unchanged — the task gets ``timeout`` and a
      breach raises ``TimeoutError`` exactly as the bare
      ``asyncio.wait_for(asyncio.shield(task), timeout=…)`` did;
    * when the deadline fires while the process's ONE-TIME embedder load, OWNED
      BY THIS REQUEST AND STILL IN FLIGHT, ran during this wait, the load is
      drained OUTSIDE the budget and the bound THIS SEAM WAS GIVEN is re-armed
      for the request's own work — **at most once**, so a genuinely slow
      request still breaches. WHICH bound that is differs by seam: REST passes
      the transport constant, so it re-arms a full bound; the MCP seam passes
      ``remaining``, which is the residual
      (``_TRANSPORT_WAIT_BOUND_S - elapsed``) when there is a transport
      arrival, and the FULL constant when there is none (stdio). This helper
      re-arms its argument and cannot know which it was given, so a seam that
      wants a full re-arm must pass a full bound;
    * ``timeout <= 0`` never exempts: a deadline that was already spent before
      this seam (the pre-SSE-stall path, where ``remaining`` collapsed to 0)
      is not a cold-start case, and the exactly-once refusal contract on that
      path must not be reopened;
    * ``task`` MUST already be owned by the caller — this helper only SHIELDS
      it, never cancels it, so a breach still leaves it to the caller's
      ABANDON-never-cancel path.

    ``reference`` is the mono-clock instant the caller's wait began (the
    transport arrival on the REST middleware, the same on the MCP arm; the
    seam's own entry off-HTTP). ``owner`` is the identity token the caller
    bound with ``embeddings.request_load_owner`` BEFORE spawning ``task``; it
    is what attributes a load to THIS request (identity, not merely a time
    window — see ``_cold_setup_ran_during``). ``owner=None`` never exempts.

    ``on_starved`` is an optional **synchronous** one-argument callable, invoked
    with this seam's effective budget ORIGIN (the possibly re-armed ``reference``)
    when this wait returns the task's own result — OR re-raises the finished
    task's own exception — AFTER the bound had elapsed: the breach the timer
    could not turn into a refusal (the handler finished, whether or not the
    deadline callback ran first). It is the only
    place that fact is knowable: this helper owns ``exempted`` and ``reference``,
    and a caller can see neither an exemption nor the true arrival from the
    outside.

    ⛔ It is never reached by the cold-setup FIRST arm: that arm ``continue``s
    into a RE-ARMED budget with ``reference`` re-stamped beside it, so the
    measured interval is always the arm that actually answered. (The re-stamp
    matters when the drain outlasts the original budget — an instant answer after
    a 0.9 s drain on a 0.5 s bound must not read as a 0.9 s breach of the
    request's own budget.) The exemption FLAG is not a mute: leaving it in the
    guard made the re-armed arm uncountable, measured as a 10x starved breach
    reported nowhere.

    ``budget_state`` is an optional mutable dict this seam keeps in step with
    the budget an answer is being served under: it is stamped with the effective
    ORIGIN (the possibly re-armed ``reference``) and it is the only way a caller
    that keeps its OWN arm — the REST middleware's already-started-response arm,
    which never sees this helper's `reference` — can decide "did the head reach
    the caller inside the budget that governed the answer?" without re-deriving
    an origin it cannot know. ⛔ Without it, that arm compared a re-armed answer's
    head against the ORIGINAL arrival and counted a served-in-time cold start as
    a breach (measured).

    ⛔ It never converts the answer into a refusal — the caller HAS a response,
    and refusing a computed answer late is worse than serving it. The callable is
    wrapped: measurement must never become a new failure mode of the request it
    measures. It MUST be synchronous; an ``async def`` callback is rejected with
    a warning rather than silently dropped (a dropped coroutine would count
    nothing, forever, with no failure anywhere).
    """
    remaining = max(0.0, float(timeout))
    exempted = False
    if budget_state is not None:
        budget_state["origin"] = reference

    def _note_starved() -> None:
        """Report a return AFTER the bound, when the caller asked to know.

        ⛔ Swallowed, not propagated: this is a monitoring write on the
        caller's happy path, and an exception escaping here would turn a served
        response into a 500 — measurement must never become a new failure mode
        of the request it measures (the rule every `record_*` write in
        `monitoring` carries). Nothing is lost by the swallow: every caller
        wraps its own counter and logs the failure there at WARNING
        (`hosted_api`'s `_count_starved` does), and the callable is arbitrary, so
        the belt belongs here too. ⛔ WARNING rather than debug on purpose: the
        hosted process runs uvicorn's default logging config, so a DEBUG record
        is dropped in production and a dead counter would read a silent zero.
        """
        if on_starved is None:
            return
        try:
            if time.monotonic() - reference > float(timeout):
                returned = on_starved(reference)
                # ⛔ An `async def` callback returns a coroutine that nobody
                # awaits: it would be garbage-collected un-executed, so the
                # channel would go permanently silent with NO exception and no
                # log line (the call itself succeeds). Close it and say so.
                if inspect.isawaitable(returned):
                    _close = getattr(returned, "close", None)
                    if callable(_close):
                        _close()
                    _logger.warning(
                        "wait-bound on_starved must be SYNCHRONOUS; the async "
                        "callback was dropped un-awaited (nothing was counted)")
        except Exception:
            # Measurement must never become a new failure mode of the request it
            # measures — but it must stay FINDABLE, so this is WARNING, not
            # debug: the hosted process runs uvicorn's default logging config and
            # nothing raises this logger's level, so a DEBUG record would be
            # dropped in production and a dead counter would read a silent zero.
            _logger.warning("wait-bound starved observation failed",
                            exc_info=True)

    while True:
        try:
            # ``wait_for`` + ``shield``: the primitive both seams already used.
            # ``shield`` is REQUIRED — ``wait_for`` alone CANCELS the awaited
            # future on timeout, and these bounds ABANDON, never cancel.
            result = await asyncio.wait_for(asyncio.shield(task),
                                            timeout=remaining)
        except TimeoutError:
            if task.done():
                # The dispatch finished as the deadline expired: surface its own
                # result/exception. A handler's ``TimeoutError`` is NOT rewritten
                # into a refusal — it IS counted by the served-late channel below
                # when the bound was already blown (measured), so do not read the
                # next words as "not a breach".
                # Counted as starved when the clock says the bound had already
                # been blown by the time this answer existed — the same hidden
                # breach as the normal-return arm below, reached when the timer
                # callback and the completion raced.
                _note_starved()
                return task.result()
            if (exempted or float(timeout) <= 0.0
                    or not _cold_setup_ran_during(reference, owner)):
                raise
            exempted = True
            await _drain_cold_setup()
            remaining = max(0.0, float(timeout))
            # ⛔ RE-STAMP THE REFERENCE WITH THE BUDGET. The lateness this helper
            # reports must be measured against the budget the ANSWER was served
            # under, and after this arm that budget is brand new. Leaving
            # ``reference`` at the original arrival (and/or treating ``exempted``
            # as a permanent mute, which an earlier revision of this change did)
            # makes the re-armed arm uncountable: measured on a 0.05 s bound with
            # an instant drain and the request's OWN work blocking the loop 0.4 s
            # — result returned at 0.501 s, `on_starved` fired 0 times, i.e. a
            # 10x starved breach reported nowhere. The cold-setup arm itself
            # still never counts: it reaches this line by ``continue``, never by a
            # normal return.
            reference = time.monotonic()
            if budget_state is not None:
                budget_state["origin"] = reference
            continue
        # ── returned NORMALLY: inside the bound, or AFTER it ─────────────
        # One of the two ways a served-late breach reaches the caller. ⛔ Which arm
        # fires is a scheduling detail, and BOTH are pinned synthetically
        # (`test_the_normal_return_arm_is_counted`, `test_the_timeout_race_arm_is
        # _counted`) precisely because it is NOT predictable: instrumented, the
        # blocked-loop tests in `test_10602` reach the ``task.done()`` race arm
        # 3/3, while a 260-request probe of the same shape reached it 0/260. What
        # both arms share is the outcome — nothing was refused and the caller is
        # served its own answer after the bound — which is what the callback
        # counts; ⛔ do not restate it as "the deadline never fired". Measured on
        # a private lane with a 0.05 s bound and a handler blocking the loop
        # 0.4 s: ``elapsed 0.400 s``, status 401, and NOTHING in the breach
        # channel moved before this change.
        _note_starved()
        return result


# ── #3144 / #3812: the Retry-After contract on an auth-plane 503 ───────────
# An org-resolution outage (control plane or registry unreachable) is a
# RETRYABLE dependency condition, not a hard outage. Before this the 503
# carried no ``Retry-After``, so an MCP client connecting at startup had no
# instruction to back off — and the reported symptom is exactly that: Pi's
# ``mcp-client`` connects eagerly with a 15s connect budget and NO retry, so a
# single 503 during the startup connect silently costs the whole session its
# Tortoise tools (#3144). The header (integer seconds, RFC 7231 §7.1.3) is what
# turns an unrecoverable-looking failure into an actionable one.
#
# Env-overridable and clamped to a sane range: an operator may tune the
# advertised back-off, but a misconfigured value can never advertise 0 seconds
# (a busy-retry that hammers a down dependency) or an absurd window.
#
# Read at CALL time, not frozen in a module constant: ``mcp_server`` imports
# this module BEFORE its ``_load_dotenv()`` runs, so an import-time read would
# silently ignore a value set in ``.env`` (the #880 freeze class — the sibling
# health-probe knobs are call-time reads for exactly this reason).
def _resolve_auth_retry_after_s() -> int:
    """Seconds advertised in ``Retry-After`` on the auth-plane 503 (clamped)."""
    try:
        v = int(os.environ.get("TORTOISE_MCP_AUTH_RETRY_AFTER", "5"))
    except (TypeError, ValueError):
        return 5
    return max(1, min(v, 3600))


def _jsonrpc_error_body(code: int, message: str,
                        data: dict | None = None, *,
                        request_id: Any = None) -> dict[str, Any]:
    """The auth plane's one JSON-RPC error envelope.

    Split out of ``_jsonrpc_error`` so an error that is framed differently on
    the wire -- ``mcp_server``'s ``tools/call`` admission guard answers 200 with
    an SSE frame instead of a JSON HTTP error -- shares the SAME envelope
    definition rather than hand-building a second one. (The SSE framing around
    it is still the guard's own.) ``request_id`` defaults to null, i.e. the
    pre-existing behaviour for every auth-plane caller (a rejected request has
    no trustworthy id to echo).
    """
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "error": {"code": code, "message": message},
        "id": request_id,
    }
    if data is not None:
        body["error"]["data"] = data
    return body


def _jsonrpc_error(code: int, message: str, data: dict | None = None,
                   status: int = 400,
                   headers: dict[str, str] | None = None) -> JSONResponse:
    """Build an MCP-compatible JSON-RPC error response with an HTTP status."""
    return JSONResponse(_jsonrpc_error_body(code, message, data),
                        status_code=status, headers=headers)


def _resource_metadata_url(request: Request) -> str | None:
    """Absolute PRM URL for the RFC 9728 challenge (#2864), or None.

    Built from ``scheme`` + the ``Host`` header rather than
    ``request.base_url``: this middleware runs INSIDE the sub-app mounted at
    ``/mcp`` (``hosted_api.py``: ``app.mount("/mcp", mcp_http_app)``), where
    ``base_url`` carries ``root_path="/mcp"`` and would yield
    ``…/mcp/.well-known/oauth-protected-resource/mcp`` — a 404. ``Host`` is the
    client-visible host in both production and tests, and ``scheme`` has already
    been corrected by ``ForwardedProtoMiddleware`` (#985).

    Returns ``None`` — meaning "emit no challenge" — when the host is absent or
    is not a syntactically valid URI host. This is a *syntax* filter, not the
    authorization decision: whether the host is one we are willing to serve at
    all is decided separately by FastMCP's ``HostOriginGuardMiddleware`` allowlist
    (``host_origin_protection=True``), which rejects a non-allowlisted host with
    421 before this middleware runs. Two different jobs — syntax here, allowlist
    there — and both must pass.

    It is nonetheless load-bearing on its own, because the app's guard does NOT
    cover every *host form* that reaches this function — it wraps every request,
    but its normalizer mis-parses some values. The value here is reflected into a
    response header that steers the client's OAuth discovery, and FastMCP's
    ``_normalize_host`` splits on the LAST ``:``, so
    ``Host: api.premiselabs.co:443@evil.com`` normalizes to the allowlisted host
    while its raw form resolves to ``evil.com`` per RFC 3986 — reflecting it would
    hand the attacker the client's authorization-code exchange. Verified
    exploitable before this check existed.
    """
    scheme = request.scope.get("scheme") or "https"
    host = request.headers.get("host")
    if not host or len(host) > 255:
        return None
    match = _SAFE_HOST_RE.match(host)
    if match is None:
        return None
    port = match.group("port")
    if port is not None and not 0 < int(port) <= 65535:
        # `:99999` / `:00000` are RFC 3986-parseable but not usable URL ports —
        # WHATWG/Node reject the URL, so the client's discovery would fail.
        return None
    if host.startswith("["):
        # The grammar in the regex accepts any hex-and-colon run inside brackets,
        # which also admits malformed literals (`[:]`, `[:::]`, `[1::2::3]`,
        # `[12345::1]`). Those are REJECTED by ``urlsplit``/WHATWG just like
        # ``[127.0.0.1]``, so emitting one would be the same silent discovery
        # failure. Validate the literal properly rather than trusting the shape.
        try:
            ipaddress.IPv6Address(host[1:host.index("]")])
        except ValueError:
            return None
    return f"{scheme}://{host}/.well-known/oauth-protected-resource/mcp"


# RFC 3986 host: a reg-name (letters/digits/hyphen/dot) or a bracketed IP-LITERAL,
# plus an optional numeric port. Deliberately narrow — anything outside this
# grammar (userinfo `@`, `/`, `"`, `,`, `%`, whitespace, controls) makes
# _resource_metadata_url return None rather than reflect attacker-controlled text.
#
# `\Z`, NOT `$`: Python's `$` also matches immediately BEFORE a trailing newline,
# so `$` would accept `"api.premiselabs.co\n"` and reflect it (h11 rejects CR/LF
# on both the request and the response side, so that is not reachable through a
# real server — but the grammar should say what it means).
#
# The bracketed branch REQUIRES a colon: RFC 3986's IP-literal is
# `"[" ( IPv6address / IPvFuture ) "]"`, so `[127.0.0.1]` is not a legal host —
# `urlsplit` rejects it outright and WHATWG/Node refuse the URL, which would turn
# the challenge into a silent discovery failure. Shape alone is not enough, so the
# literal is additionally validated with `ipaddress.IPv6Address` (see
# _resource_metadata_url). The port is range-checked separately: `:99999` parses
# here but is not a usable URL port.
_SAFE_HOST_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9.\-]*|\[[0-9A-Fa-f]*:[0-9A-Fa-f:.]*\])"
    r"(?::(?P<port>[0-9]{1,5}))?\Z"
)


def _unauthorized_challenge(request: Request,
                            enabled: bool) -> dict[str, str] | None:
    """``WWW-Authenticate`` headers for a 401 on the OAuth-protected MCP
    resource (#2864), or ``None`` when no challenge must be emitted.

    MCP 2025-11-25 requires a *discovery mechanism* - either the resource
    metadata URL in the ``WWW-Authenticate`` header or a well-known URI. The
    challenge form itself is RFC 9728 section 5.1's
    ``Bearer resource_metadata="…"`` form. Without this header an MCP client has
    no discoverable path from the 401 to the authorization server — this is the
    defect that blocks the Claude Desktop/Web connector on accounts lacking the
    beta ``Request headers`` field.

    Two independent conditions suppress the challenge, and both matter:

    * ``enabled`` is False — the surface has no authorization server, so the
      header would point at a 404. That is ``StaticKeyMiddleware`` (self-host
      single-key) AND tenant-mode self-host (``tortoise serve --http``, the
      ``create_http_app`` default), which runs this same middleware against a
      registry with no ``/.well-known/*`` routes. Only the hosted app passes
      ``emit_challenge=True``.
    * the origin cannot be safely determined (see ``_resource_metadata_url``).
    """
    if not enabled:
        return None
    url = _resource_metadata_url(request)
    if url is None:
        return None
    return {"WWW-Authenticate": f'Bearer resource_metadata="{url}"'}


# ── Auth cache invalidation & revocation epochs (#16444) ───────────────────
#
# OrgResolutionMiddleware caches (ts, org, limits) for 60s to absorb MCP init
# bursts. Without explicit invalidation, revoking a tt_/tk_ key, revoking an
# oat_ token, or removing a member left up to a 60s stale window on warm cache
# hits. Two layers close this cleanly:
#   1. Immediate in-process eviction + monotonic revocation epochs:
#      `invalidate_auth_cache(...)` bumps a monotonic epoch for the targeted
#      scope (token_hash, key_id(s), (org_id, user_id), user_id, org_id, or
#      global) AND actively pops matching entries from every live
#      OrgResolutionMiddleware._cache. Capturing the epoch BEFORE a cache-miss
#      resolution also prevents an in-flight resolution from caching a result
#      that was invalidated while the control-plane read was in flight.
#   2. Cross-worker revocation/policy epoch seam:
#      `set_auth_revocation_epoch_reader(fn)` lets a multi-worker deployment
#      supply a shared per-org revocation epoch reader `(org_id) -> int`. Any
#      increase beyond the epoch recorded when the entry was cached forces a
#      fresh resolution (fail-closed if the reader raises).
#      ⚠️ RESIDUAL (#16444): NO production caller installs a reader yet — the
#      only callers of `set_auth_revocation_epoch_reader` are tests. On a
#      multi-worker / multi-machine deployment, a revocation performed by
#      worker A therefore leaves worker B serving a warm cached entry for up
#      to AUTH_CACHE_TTL_S (60s); the durable DB row is authoritative and
#      fails the NEXT resolution, but the cross-worker stale window remains
#      the cache TTL until a shared epoch producer/reader is wired at startup.
AUTH_CACHE_TTL_S = 60
_AUTH_EPOCH_PRUNE_AGE_S = AUTH_CACHE_TTL_S * 2
_AUTH_EPOCH_PRUNE_THRESHOLD = 1024

_AUTH_CACHE_LOCK = threading.Lock()
_LIVE_AUTH_MIDDLEWARES: weakref.WeakSet[OrgResolutionMiddleware] = weakref.WeakSet()
_AUTH_CACHE_EPOCH: int = 0
_GLOBAL_INVALIDATION_EPOCH: int = 0
_ORG_INVALIDATION_EPOCHS: dict[str, tuple[int, float]] = {}
_USER_ORG_INVALIDATION_EPOCHS: dict[tuple[str, str], tuple[int, float]] = {}
_USER_INVALIDATION_EPOCHS: dict[str, tuple[int, float]] = {}
_KEY_INVALIDATION_EPOCHS: dict[str, tuple[int, float]] = {}
_TOKEN_HASH_INVALIDATION_EPOCHS: dict[str, tuple[int, float]] = {}
_EXTERNAL_REVOCATION_EPOCH_READER: Callable[[str | None], int] | None = None


def _token_cache_hash(token: str) -> str:
    """SHA-256 hex digest of a raw Bearer token (matches oauth._sha256)."""
    return hashlib.sha256(token.encode()).hexdigest()


def _entry_user_ids(org: dict) -> set[str]:
    """All user identifiers carried on a resolved credential dict."""
    out: set[str] = set()
    for field in ("user_id", "actor_user_id", "created_by"):
        val = org.get(field)
        if isinstance(val, str) and val:
            out.add(val)
    return out


def _prune_epoch_map(store: dict[Any, tuple[int, float]], cutoff: float) -> None:
    if len(store) <= _AUTH_EPOCH_PRUNE_THRESHOLD:
        return
    stale = [k for k, (_, ts) in store.items() if ts < cutoff]
    for k in stale:
        store.pop(k, None)


def _current_auth_cache_epoch() -> int:
    with _AUTH_CACHE_LOCK:
        return _AUTH_CACHE_EPOCH


def _read_external_revocation_epoch(org_id: str | None) -> tuple[bool, int | None]:
    """Return ``(configured, epoch)``. On reader failure returns ``(True, None)``."""
    with _AUTH_CACHE_LOCK:
        reader = _EXTERNAL_REVOCATION_EPOCH_READER
    if reader is None:
        return False, None
    try:
        return True, int(reader(org_id))
    except Exception:
        _logger.warning(
            "mcp_auth: external revocation epoch reader failed for org=%s — "
            "forcing fresh auth resolution", org_id, exc_info=True)
        return True, None


def set_auth_revocation_epoch_reader(
    reader: Callable[[str | None], int] | None,
) -> None:
    """Register (or clear) the cross-worker revocation/policy epoch reader (#16444)."""
    global _EXTERNAL_REVOCATION_EPOCH_READER
    with _AUTH_CACHE_LOCK:
        _EXTERNAL_REVOCATION_EPOCH_READER = reader


def _is_cache_entry_invalidated(
    cached_epoch: int,
    cached_ext_epoch: int | None,
    *,
    token: str,
    org: dict,
) -> bool:
    """True when an invalidation epoch has superseded a cached resolution."""
    oid = org.get("org_id")
    kid = org.get("key_id")
    parent_kid = org.get("created_by_key_id")
    uids = _entry_user_ids(org)
    th = _token_cache_hash(token)
    with _AUTH_CACHE_LOCK:
        if cached_epoch < _GLOBAL_INVALIDATION_EPOCH:
            return True
        if oid:
            rec = _ORG_INVALIDATION_EPOCHS.get(oid)
            if rec is not None and rec[0] > cached_epoch:
                return True
        if kid:
            rec = _KEY_INVALIDATION_EPOCHS.get(kid)
            if rec is not None and rec[0] > cached_epoch:
                return True
        if parent_kid:
            rec = _KEY_INVALIDATION_EPOCHS.get(parent_kid)
            if rec is not None and rec[0] > cached_epoch:
                return True
        rec = _TOKEN_HASH_INVALIDATION_EPOCHS.get(th)
        if rec is not None and rec[0] > cached_epoch:
            return True
        for uid in uids:
            if oid:
                rec = _USER_ORG_INVALIDATION_EPOCHS.get((oid, uid))
                if rec is not None and rec[0] > cached_epoch:
                    return True
            rec = _USER_INVALIDATION_EPOCHS.get(uid)
            if rec is not None and rec[0] > cached_epoch:
                return True
        # Legacy org_memberships-path keys carry no key_id and no user_id on the
        # resolved dict; any member removal/change in their org forces a re-read.
        if oid and kid is None and not uids:
            for (o, _), (ep, _) in _USER_ORG_INVALIDATION_EPOCHS.items():
                if o == oid and ep > cached_epoch:
                    return True
        ext_reader = _EXTERNAL_REVOCATION_EPOCH_READER
    if ext_reader is not None:
        try:
            cur_ext = int(ext_reader(oid))
        except Exception:
            _logger.warning(
                "mcp_auth: external revocation epoch check failed for org=%s — "
                "failing closed to fresh resolution", oid, exc_info=True)
            return True
        if cached_ext_epoch is None or cur_ext > cached_ext_epoch:
            return True
    return False


def _entry_matches_invalidation(
    token: str,
    org: dict,
    *,
    org_id: str | None,
    user_id: str | None,
    key_ids: set[str],
    token_hashes: set[str],
    global_clear: bool,
) -> bool:
    if global_clear:
        return True
    if token_hashes and _token_cache_hash(token) in token_hashes:
        return True
    if key_ids:
        kid = org.get("key_id")
        parent_kid = org.get("created_by_key_id")
        if (kid and kid in key_ids) or (parent_kid and parent_kid in key_ids):
            return True
    if user_id and (org_id is None or org.get("org_id") == org_id):
        uids = _entry_user_ids(org)
        if user_id in uids:
            return True
        if (org_id is not None and org.get("org_id") == org_id
                and org.get("key_id") is None and not uids):
            return True
    return bool(
        org_id and not user_id and not key_ids and not token_hashes
        and org.get("org_id") == org_id
    )


def invalidate_auth_cache(
    *,
    org_id: str | None = None,
    user_id: str | None = None,
    key_id: str | None = None,
    key_ids: Iterable[str] | None = None,
    token: str | None = None,
    token_hash: str | None = None,
) -> int:
    """Immediately invalidate matching cached MCP auth entries (#16444).

    Scoping rules:
      * ``token`` / ``token_hash`` — invalidates that specific bearer token
        (e.g., ``POST /oauth/revoke``).
      * ``key_id`` / ``key_ids`` — invalidates those API keys and any cached
        delegated children carrying them as ``created_by_key_id``.
      * ``(org_id, user_id)`` — invalidates that user's credentials in
        ``org_id`` (and any legacy membership-path keys in ``org_id`` that carry
        no ``key_id``/``user_id``), leaving other members' entries warm.
      * ``user_id`` alone — invalidates that user across all orgs.
      * ``org_id`` alone (no ``user_id``, ``key_id``/``key_ids``, or
        ``token``/``token_hash``) — invalidates every cached entry for the org.
      * No arguments — global invalidation of all cached entries.

    Returns the new monotonic invalidation epoch.
    """
    global _AUTH_CACHE_EPOCH, _GLOBAL_INVALIDATION_EPOCH
    all_key_ids: set[str] = set()
    if isinstance(key_id, str) and key_id:
        all_key_ids.add(key_id)
    if key_ids:
        for kid in key_ids:
            if isinstance(kid, str) and kid:
                all_key_ids.add(kid)
    all_token_hashes: set[str] = set()
    if isinstance(token, str) and token:
        all_token_hashes.add(_token_cache_hash(token))
    if isinstance(token_hash, str) and token_hash:
        all_token_hashes.add(token_hash)

    clean_org = org_id if isinstance(org_id, str) and org_id else None
    clean_user = user_id if isinstance(user_id, str) and user_id else None
    has_specific = bool(all_key_ids or all_token_hashes or clean_user)
    global_clear = not has_specific and clean_org is None

    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE_EPOCH += 1
        ep = _AUTH_CACHE_EPOCH
        mono = _monotonic()
        cutoff = mono - _AUTH_EPOCH_PRUNE_AGE_S
        if global_clear:
            _GLOBAL_INVALIDATION_EPOCH = ep
        else:
            for th in all_token_hashes:
                _TOKEN_HASH_INVALIDATION_EPOCHS[th] = (ep, mono)
            for kid in all_key_ids:
                _KEY_INVALIDATION_EPOCHS[kid] = (ep, mono)
            if clean_user and clean_org:
                _USER_ORG_INVALIDATION_EPOCHS[(clean_org, clean_user)] = (ep, mono)
            elif clean_user:
                _USER_INVALIDATION_EPOCHS[clean_user] = (ep, mono)
            if clean_org and not has_specific:
                _ORG_INVALIDATION_EPOCHS[clean_org] = (ep, mono)
            _prune_epoch_map(_TOKEN_HASH_INVALIDATION_EPOCHS, cutoff)
            _prune_epoch_map(_KEY_INVALIDATION_EPOCHS, cutoff)
            _prune_epoch_map(_USER_ORG_INVALIDATION_EPOCHS, cutoff)
            _prune_epoch_map(_USER_INVALIDATION_EPOCHS, cutoff)
            _prune_epoch_map(_ORG_INVALIDATION_EPOCHS, cutoff)
        middlewares = list(_LIVE_AUTH_MIDDLEWARES)

    for mw in middlewares:
        mw.evict_matching(
            org_id=clean_org,
            user_id=clean_user,
            key_ids=all_key_ids,
            token_hashes=all_token_hashes,
            global_clear=global_clear,
        )
    return ep


async def _offload_ep_visibility(fn):
    """Run one ep_visibility resolver computation on the bounded auth worker."""
    from tortoise.monitoring import run_control_plane_call
    return await run_control_plane_call(
        fn, op="ep_visibility.resolve", pool="auth")


class OrgResolutionMiddleware(BaseHTTPMiddleware):
    """Bearer token → org_id ContextVar. 401 pre-tool-leak (D3, D17).

    Accepts THREE credential families (#524, C2 #2111 — additive, never
    breaking):
      * ``tt_<key>`` / ``tk_<key>`` — tenant API keys (tt_ = legacy/owner
        mints; tk_ = C2 per-graph scoped keys, both in API_KEY_PREFIXES).
        Supabase-backed
        (#767): resolves via tortoise.supabase_control.resolve_api_key
        (lookup_hash exact-match; api_keys.revoked_at authoritative;
        tier/quota from orgs) — the SAME shared function REST
        get_current_org uses. Registry apikey_verify (O(keys) salted-hash
        scan) stays for selfhost.
      * ``oat_<token>`` — OAuth 2.1 access tokens (hosted-only, D3):
        introspected via tortoise.oauth.resolve_oauth_access_token (D6 —
        self-sufficient at the MCP boundary, no tt_ key minting). Registry
        mode has no OAuth tables → oat_ always 401s there.
    Bounded 60s true-LRU cache protects against MCP init bursts.
    """

    def __init__(self, app, *, max_cache: int = 10000,
                 registry_sdk: TortoiseSDK | None = None,
                 emit_challenge: bool = False):
        super().__init__(app)
        self._registry_sdk = registry_sdk  # test injection
        # #2864: only the hosted surface has an authorization server to point
        # at. Default False so every other caller (tenant-mode self-host via
        # create_http_app's default) stays challenge-free rather than emitting
        # a header that 404s.
        self._emit_challenge = emit_challenge
        self._init_lock = asyncio.Lock()
        self._cache: OrderedDict[str, tuple[float, dict, dict]] = OrderedDict()  # (ts, org, limits)
        self._cache_epochs: dict[str, tuple[int, int | None]] = {}
        self._cache_lock = threading.Lock()
        self._max_cache = max_cache
        with _AUTH_CACHE_LOCK:
            _LIVE_AUTH_MIDDLEWARES.add(self)

    def evict_matching(
        self,
        *,
        org_id: str | None = None,
        user_id: str | None = None,
        key_ids: set[str] | None = None,
        token_hashes: set[str] | None = None,
        global_clear: bool = False,
    ) -> int:
        """Evict cached entries matching the given invalidation criteria."""
        k_ids = key_ids or set()
        t_hashes = token_hashes or set()
        with self._cache_lock:
            if global_clear:
                removed = len(self._cache)
                self._cache.clear()
                self._cache_epochs.clear()
                return removed
            to_pop = [
                tok for tok, (_, org, _) in self._cache.items()
                if _entry_matches_invalidation(
                    tok,
                    org,
                    org_id=org_id,
                    user_id=user_id,
                    key_ids=k_ids,
                    token_hashes=t_hashes,
                    global_clear=False,
                )
            ]
            for tok in to_pop:
                self._cache.pop(tok, None)
                self._cache_epochs.pop(tok, None)
            return len(to_pop)

    async def _get_registry_sdk(self) -> TortoiseSDK:
        if self._registry_sdk is None:
            async with self._init_lock:
                if self._registry_sdk is None:
                    # Delegate to hosted_api._make_sdk (canonical SDK builder —
                    # handles TORTOISE_DB_URI vs embedded TORTOISE_DB_PATH vs
                    # /data fallback). Function-level import avoids any cycle.
                    from tortoise import hosted_api as _ha
                    self._registry_sdk = _ha._make_sdk(namespace="registry")
        return self._registry_sdk

    async def dispatch(self, request: Request, call_next):
        """Wrap the whole authenticated MCP request in the org-row read memo.

        #16700: the memo must cover auth resolution too — a cache-miss
        `resolve_api_key` reads the organizations row on its offloaded worker,
        and because the memo's backing dict is shared through the copied
        context, seeding it there lets the subsequent write path (quota,
        metering, abuse, onboarding) reuse that single row read.
        """
        from tortoise.supabase_control import org_row_read_memo
        with org_row_read_memo():
            return await self._dispatch_inner(request, call_next)

    async def _dispatch_inner(self, request: Request, call_next):
        # GET metadata route + DELETE (stateless no-op) skip auth (cycle-2 P1 fix)
        if request.method != "POST":
            return await call_next(request)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Unauthorized: invalid or missing Bearer token. "
                "Expected format: Authorization: Bearer tt_<key>/tk_<key> "
                "(or an OAuth access token for #524 OAuth clients)",
                status=401,
                headers=_unauthorized_challenge(request, self._emit_challenge),
            )
        token = auth[7:]
        # C2 (#2111): accept tk_ scoped keys too. Lazy import preserves the
        # module's documented "imports ONLY tortoise.sdk + starlette"
        # contract (auth.py triggers pepper env checks at module import).
        # #10893: ``last_used_due`` rides THIS import for the same reason — a
        # module-level ``from tortoise.auth import ...`` here would make the
        # pepper env check an import-time failure of the MCP process.
        from tortoise.auth import (
            API_KEY_PREFIXES,
            last_used_due,
            release_last_used,
        )
        if not (token.startswith(API_KEY_PREFIXES) or token.startswith("oat_")):
            if not token:
                return _jsonrpc_error(
                    ERR_UNAUTHORIZED,
                    "Unauthorized: invalid or missing Bearer token. "
                    "Expected format: Authorization: Bearer tt_<key>/tk_<key> "
                    "(or an OAuth access token for #524 OAuth clients)",
                    status=401,
                    headers=_unauthorized_challenge(request, self._emit_challenge),
                )
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Unauthorized: invalid Bearer token format. "
                "Expected tt_<tenant key> or an OAuth access token.",
                status=401,
                headers=_unauthorized_challenge(request, self._emit_challenge),
            )
        is_oauth = token.startswith("oat_")
        now = time.time()
        with self._cache_lock:
            cached = self._cache.get(token)
            cached_meta = self._cache_epochs.get(token, (0, None))
        if cached and now - cached[0] < AUTH_CACHE_TTL_S:
            # #308 (delta 14): a suspension signal forces a FRESH resolution —
            # a cached entry can never serve a suspended org. The set is a
            # cache-invalidation signal only; durable suspended_at decides.
            from tortoise.abuse import is_suspended_signal
            if is_suspended_signal(cached[1].get("org_id") or ""):
                cached = None
            # #16444: reject warm entries superseded by a key/token revocation,
            # seat removal, or cross-worker revocation epoch bump.
            if cached is not None and _is_cache_entry_invalidated(
                    cached_meta[0], cached_meta[1], token=token, org=cached[1]):
                with self._cache_lock:
                    self._cache.pop(token, None)
                    self._cache_epochs.pop(token, None)
                cached = None
            # C2 (#2111) defense-in-depth: a deleg=0 minted key must never
            # ride a warm cache entry. Fresh resolution gates BEFORE the
            # cache is written, so this can only trip on an entry cached
            # before the mint stamped delegation_depth — a 60s TTL edge
            # that costs one dict lookup to close.
            if cached is not None and not is_oauth \
                    and cached[1].get("delegation_depth") == 0:
                with self._cache_lock:
                    self._cache.pop(token, None)
                    self._cache_epochs.pop(token, None)
                cached = None
            # #17583: an agent principal (OAuth token / user-owned API key) is
            # re-resolved LIVE on every request — its effective User ∩ Agent
            # ceiling depends on the owning human's current role, membership,
            # and graph access, which can change without touching the token.
            if cached is not None and cached[1].get("agent_scoped"):
                with self._cache_lock:
                    self._cache.pop(token, None)
                    self._cache_epochs.pop(token, None)
                cached = None
        if cached and now - cached[0] < AUTH_CACHE_TTL_S:
            org, limits = cached[1], cached[2]
            with self._cache_lock:
                if token in self._cache:
                    self._cache.move_to_end(token)  # true LRU
        else:
            resolve_epoch = _current_auth_cache_epoch()
            try:
                # #767 (plan Task 3): Supabase-backed resolution (lookup_hash)
                # when the control plane is Supabase-backed — the SAME shared
                # function REST get_current_org uses (single source of truth,
                # REST + MCP cannot drift). Registry apikey_verify stays for
                # selfhost. #524: OAuth access tokens (oat_) introspect via
                # tortoise.oauth — hosted-only (registry mode has no OAuth
                # tables → None → 401).
                from tortoise.supabase_control import (  # noqa: I001
                    get_control_plane, is_supabase_enabled, resolve_api_key,
                )
                if is_supabase_enabled():
                    # ⛔ NOTHING IN THIS BLOCK RUNS ON THE EVENT LOOP OR ON THE
                    # LOOP'S SHARED DEFAULT EXECUTOR (#10720 review P2/P3).
                    # Both resolutions are sync PostgREST ladders (up to 8
                    # dependent round trips for a key; three graph reads + an
                    # org read + an insert + an adopt-read for a MISS on the
                    # OAuth path), awaited BEFORE ``call_next`` on the same path
                    # every authenticated `/mcp` request takes.
                    #
                    # * ``resolve_api_key`` used to be called INLINE, i.e. ON
                    #   the loop — the #16149 defect: no worker and no bound at
                    #   all, so one degraded control plane stalled EVERY
                    #   concurrent request in the process, ``/health`` included.
                    #   REST already offloads the identical call through this
                    #   same bounded seam with ``op="resolve_api_key"``
                    #   (`hosted_api._cp_offload`), so MCP now matches it
                    #   instead of diverging one line away.
                    # * ``resolve_oauth_access_token`` used to ride
                    #   ``asyncio.to_thread`` — the loop's SHARED pool, exactly
                    #   the mechanism #10618/#10720 remove. OAuth is a
                    #   first-class hosted path: `/mcp` is mounted with
                    #   ``emit_oauth_challenge=True`` under tenant auth, so a
                    #   connector's ``oat_`` token lands here.
                    #
                    # ``pool="auth"`` (not ``abuse``): these are
                    # AUTH-CRITICAL resolutions, so they belong on the auth lane
                    # and must NOT consume the best-effort hooks' capacity —
                    # the two-lane split #10618 made for exactly this reason. A
                    # bound miss raises ``ControlPlaneOffloadError`` and falls
                    # into the ``except`` below, which is the SAME retryable 503
                    # this block has always returned on a resolution failure, so
                    # the seam changes WHERE the call runs, never what its
                    # failure means. ``confine_context`` is wrapped per
                    # submission: the pool thread is process-lifetime.
                    from tortoise.monitoring import (  # noqa: I001
                        confine_context, run_control_plane_call,
                    )
                    if is_oauth:
                        from tortoise.oauth import resolve_oauth_access_token
                        # #10046 review P2: this resolution is no longer read-only.
                        # It stamps the org's default-graph row id for the
                        # record tenant, and on a MISS that means
                        # `default_graph_id_for_credential` MINTS the row (up to
                        # three graph reads, an org read, an insert and an
                        # adopt-read, each with its own per-phase timeout on the
                        # sync PostgREST client). Since #3773/#3718 that class of
                        # sync control-plane I/O must ride a worker, not the
                        # event loop — on the loop one degraded control plane
                        # stalls EVERY concurrent request on the process, auth
                        # included. Same offload PRINCIPLE as the geo hook below
                        # (a worker, not the loop) — but a DIFFERENT LANE: the
                        # geo hook is a per-request hook on the bounded
                        # ``abuse`` pool, while this is an auth-critical
                        # resolution and rides ``auth``.
                        # Safe to thread: the resolver writes no ContextVar (it
                        # returns the dict; the #9192 ScopeVars are applied back
                        # on the loop by the caller), so the worker's context
                        # copy loses nothing.
                        org = await run_control_plane_call(
                            confine_context(functools.partial(
                                resolve_oauth_access_token,
                                get_control_plane(), token)),
                            op="oauth.resolve_access_token", pool="auth")
                    else:
                        org = await run_control_plane_call(
                            confine_context(functools.partial(
                                resolve_api_key, get_control_plane(), token)),
                            op="resolve_api_key", pool="auth")
                else:
                    if is_oauth:
                        org = None
                    else:
                        sdk = await self._get_registry_sdk()
                        org = sdk._apikey_verify(token)
            except Exception:
                # Registry/control plane down → 503, never 500/stack-trace.
                # The 503 carries ``Retry-After`` (#3144/#3812): an auth-plane
                # outage is retryable, and an MCP client that cannot read a
                # back-off treats it as a hard outage and gives up on the
                # startup connect.
                return _jsonrpc_error(
                    ERR_REGISTRY,
                    "Authentication temporarily unavailable. Try again shortly.",
                    status=503,
                    headers={"Retry-After": str(_resolve_auth_retry_after_s())},
                )
            if org is None:
                return _jsonrpc_error(
                    ERR_UNAUTHORIZED,
                    "Unauthorized: invalid API key. "
                    "Expected format: Authorization: Bearer tt_<key>/tk_<key>",
                    status=401,
                    headers=_unauthorized_challenge(request, self._emit_challenge),
                )
            # C2 (#2111) → C5 (#2114) one-level-deep guard (code-review P1,
            # #2b): a MINTED (deleg=0) key drives MCP tools ONLY when it
            # carries a data scope (graphs:read/write) — C5 routes it to its
            # OWN graph (_get_org_sdk) and the tool-call scope gate enforces
            # read/write. A deleg=0 key WITHOUT a data scope stays rejected
            # (a keys:manage/team:manage-only child has no graph data to
            # exercise; escalation scopes never land on children). Pre-C5
            # this rejected ALL deleg=0 keys blanket (dormancy). resolve_api_key
            # (Supabase) and apikey_verify (registry, extended in C2) both
            # carry delegation_depth + scopes. tk_ keys minted with deleg=NULL
            # (an owner-minted scoped key — C3 surface) pass regardless.
            if not is_oauth and org.get("delegation_depth") == 0 and not (
                    {"graphs:read", "graphs:write"}
                    & set(org.get("scopes") or [])):
                # jsonrpc -32001 (ERR_UNAUTHORIZED) with HTTP 403 — mirrors
                # the ERR_SUSPENDED precedent (403 status + data payload
                # carrying a machine-readable code): MCP clients switching
                # on the jsonrpc code get a distinct authz signal.
                return _jsonrpc_error(
                    ERR_UNAUTHORIZED,
                    "Minted keys cannot be used over MCP without a data "
                    "scope (graphs:read/write).",
                    {"code": "KEY_NOT_USER_MINTED"},
                    status=403,
                )
            # #1854 (review P2): best-effort #685 write-through on MCP
            # resolution — a recovery key used ONLY via MCP (never REST)
            # must still bump last_used_at, else NULL-first rotation treats
            # a LIVE MCP credential as never-used and rotates it (the #1854
            # bug class on the MCP surface). Mirrors the REST lanes'
            # best-effort write; telemetry must NEVER gate auth, so a write
            # failure is swallowed. OAuth tokens have no api_keys row
            # (key_id None) → no write.
            # #10893: COALESCED per key (``auth.last_used_due``). ⚠️ WHAT THIS
            # DOES *NOT* CLAIM: this block sits inside the CACHE-MISS branch, so
            # it already ran at most once per 60 s per token rather than on
            # every tool call ON THE WARM PATH (a suspended org and a
            # population above the cache's max both resolve cold every time, and
            # there the pre-#10893 code did bump per request) — the gate is
            # belt-and-braces against the REST lane's window, not the removal of
            # a per-call cost on the cold path. What REMAINS is the same-key
            # PATCH on the loop the first time each window opens.
            # ⛔ THE PER-WINDOW LOOP BLOCK THAT USED TO BE DESCRIBED HERE IS
            # GONE (#10720 review P3): ``resolve_api_key`` — 3+ sequential
            # PostgREST round trips (``api_keys``, the orgs row, the ``graphs``
            # row, plus a lineage read per ancestor; ``monitoring``'s seam
            # docstring counts up to 8) — is now offloaded through the bounded
            # ``auth`` lane exactly as REST's ``_cp_offload(op="resolve_api_key")``
            # does, and its OAuth twin with it, so #16149 is delivered by this
            # change rather than deferred. What REMAINS is the same-key PATCH
            # BELOW the first time each window opens — still called INLINE, on
            # the loop, a separate pre-existing defect of this same class
            # (#16147), deliberately not folded in: it sits inside #10893's
            # coalescing window, whose release/retry contract needs its own pins.
            # ⛔ BOUND BEFORE THE ``try`` (#10893 review cycle 8, P3): the
            # ``except`` arm below releases the window by ``_key_id``, so an
            # assignment that happened INSIDE the ``try`` would make that arm
            # raise ``UnboundLocalError`` — a telemetry hiccup turning a
            # SUCCEEDED authentication into a request failure on the one path
            # whose contract is "telemetry must NEVER gate auth". Unreachable
            # for a plain dict, which is why it was never observed; binding it
            # here costs nothing and makes the ``except`` arm total. Guarding the
            # release instead does NOT close this: ``if _key_id:`` reads the same
            # name, so an assignment that raised still leaves it unbound.
            _key_id: str | None = None
            _oauth_id: str | None = None
            try:
                _key_id = org.get("key_id")
                if is_oauth:
                    _oauth_id = org.get("oauth_token_id")
                    if (isinstance(_oauth_id, str) and _oauth_id
                            and last_used_due("oat:" + _oauth_id)
                            and is_supabase_enabled()):
                        from tortoise.monitoring import (
                            confine_context,
                            run_control_plane_call,
                        )
                        from tortoise.oauth import update_oauth_last_used
                        from tortoise.supabase_control import get_control_plane
                        if await run_control_plane_call(
                            confine_context(functools.partial(
                                update_oauth_last_used,
                                get_control_plane(), _oauth_id)),
                            op="oauth.update_last_used", pool="auth",
                        ) is False:
                            release_last_used("oat:" + _oauth_id)
                if _key_id and last_used_due(_key_id):
                    from datetime import UTC, datetime

                    # #13722/#16147: the pre-`call_next` `last_used_at` bump is
                    # synchronous PostgREST (Supabase) or FalkorDB (registry)
                    # I/O, so it runs on the bounded seam — never on the event
                    # loop (the sibling auth resolutions above already do).
                    # `confine_context` is wrapped per submission: the pool
                    # thread is process-lifetime and must not carry a previous
                    # request's context vars. The release-before-return
                    # contract (#10893) is unchanged: any failure, refusal,
                    # bound miss or False return releases the window so the
                    # next request retries immediately; telemetry never gates
                    # auth.
                    from tortoise.monitoring import (
                        confine_context,
                        run_control_plane_call,
                    )
                    if is_supabase_enabled():
                        from tortoise.supabase_control import (  # noqa: I001
                            get_control_plane, update_last_used,
                        )
                        # ⛔ THE HELPER SWALLOWS its own transport failure
                        # and returns False — without reading it, a degraded
                        # control plane never raises, so the release below
                        # never fires and the window stays armed for a full
                        # window with nothing written (#10893 review cycle 3).
                        if await run_control_plane_call(
                            confine_context(functools.partial(
                                update_last_used, get_control_plane(),
                                _key_id)),
                            op="update_last_used", pool="auth",
                        ) is False:
                            release_last_used(_key_id)
                    else:
                        _sdk = await self._get_registry_sdk()

                        def _bump_registry_last_used() -> None:
                            _sdk._get_registry().query(
                                "MATCH (k:APIKey {id: $id}) SET k.last_used_at = $now",
                                params={"id": _key_id,
                                        "now": datetime.now(UTC).isoformat()},
                            )

                        # Registry reads belong on the graph lane (#3718) —
                        # `_get_registry()` uses the existing graph connection.
                        await run_control_plane_call(
                            confine_context(_bump_registry_last_used),
                            op="update_last_used", pool="graph")
            except Exception:
                # telemetry — auth already succeeded. #10893: release the
                # coalescing window so the next resolution retries immediately
                # instead of sitting out a window in which nothing was written.
                # ``_key_id`` is bound above the ``try``, so this arm is total:
                # a release with nothing to release is a no-op, never a raise.
                if _key_id:
                    release_last_used(_key_id)
                if _oauth_id:
                    release_last_used("oat:" + _oauth_id)
            # #308 (R5): durable suspension check — the sole rejection
            # authority. Pop the LRU entry so a re-resolution is required
            # after un-suspension; clear the signal when the fresh
            # resolution says the org is NOT suspended (AC8 self-heal).
            from tortoise.abuse import (appeal_url, clear_suspended,  # noqa: I001
                                        is_suspended_signal, suspended_message)
            suspended_at = org.get("suspended_at")
            if suspended_at is None and not is_supabase_enabled():
                # Registry mode: apikey_verify returns no suspension state —
                # read the durable Org prop the abuse store writes (delta 4).
                try:
                    sdk = await self._get_registry_sdk()
                    rows = sdk._get_registry().query(
                        "MATCH (t:Team {id: $id}) RETURN t.suspended_at",
                        params={"id": org.get("org_id")},
                    ).result_set
                    suspended_at = rows[0][0] if rows else None
                except Exception:
                    suspended_at = None  # best-effort selfhost enforcement
            if suspended_at is not None:
                with self._cache_lock:
                    self._cache.pop(token, None)
                    self._cache_epochs.pop(token, None)
                return _jsonrpc_error(
                    ERR_SUSPENDED, suspended_message(),
                    {"code": "SUSPENDED", "appeal_url": appeal_url()},
                    status=403,
                )
            if is_suspended_signal(org.get("org_id") or ""):
                clear_suspended(org.get("org_id") or "")
            if is_supabase_enabled():
                # The Supabase resolution already carries tier/quota from the
                # orgs row (one round-trip) — use it directly as the limits
                # dict so REST and MCP enforce identical limits (#329).
                limits = org
            else:
                # #329: resolve quota limits (registry Org node). A resolution
                # FAILURE leaves a keyless {"org_id": ...} — fail-closed, not
                # "defaults": `enforce_org_limit` raises QuotaCheckError on a
                # MISSING limit key for every resource (#310 GAP-B, #4010), so
                # a degraded resolution refuses writes rather than granting
                # them. (The old comment claimed "defaults" applied; there are
                # none, and sessions' 1000 fallback was deleted in #4010.)
                from tortoise.quota import resolve_org_limits
                try:
                    limits = resolve_org_limits(org["org_id"])
                except Exception:
                    limits = {"org_id": org["org_id"]}
            # #2600 (#2664, review #8): alias actor_user_id before caching
            # so the cache always holds an already-aliased dict — never
            # mutates a cached object on a warm hit.
            from tortoise.sdk import _alias_actor_user_id
            _alias_actor_user_id(org)
            ext_configured, ext_epoch = _read_external_revocation_epoch(
                org.get("org_id"))
            # #16444: only cache if no invalidation occurred while resolution
            # was in flight (and if an external reader is configured, it
            # succeeded so we have a valid epoch baseline).
            if (not org.get("agent_scoped")
                    and (not ext_configured or ext_epoch is not None)
                    and not _is_cache_entry_invalidated(
                        resolve_epoch, ext_epoch, token=token, org=org)):
                with self._cache_lock:
                    if len(self._cache) >= self._max_cache:
                        evicted_tok, _ = self._cache.popitem(last=False)  # evict LRU
                        self._cache_epochs.pop(evicted_tok, None)
                    self._cache[token] = (now, org, limits)
                    self._cache_epochs[token] = (resolve_epoch, ext_epoch)
        _current_org_id.set(org["org_id"])
        # #16894: bind the hosted org onto the active retrieval tally — the
        # hosted /mcp route is wrapped by RetrievalMeteringMiddleware, whose
        # finally flush reads the tally's bound org because this ASGI layer
        # never publishes scope["state"]["org_id"]. Without this every hosted
        # MCP read is dropped as an UNMETERED INCREMENT (#3981, lane=retrieval).
        # Lazy import keeps mcp_auth's documented import contract. Every org
        # reaching this line is hosted: TransportModeMiddleware (the selfhost
        # lane) never enters OrgResolutionMiddleware, and a tenant-mode org
        # whose raw id happens to be "selfhost" is legal and must bind (the
        # selfhost exemption here is the transport lane, not the org value;
        # see tortoise/transport.py).
        if org["org_id"]:
            from tortoise import retrieval_metering as _retrieval_metering
            _retrieval_metering.bind_org(org["org_id"])
        _current_org_limits.set(limits)
        # #2600: canonical actor_user_id ContextVar — the org dict is
        # already aliased before it was cached (cache-miss) or is carrying
        # actor_user_id from the cached entry (cache-hit); this line reads
        # whichever is present (None → unattributed).
        from tortoise.sdk import _current_actor_user_id
        _current_actor_user_id.set(org.get("actor_user_id"))
        # C5 #2114 (D-C5-4): graph scope rides the resolution — the SAME C1
        # tenancy fields REST get_current_org carries. Session/legacy/OAuth
        # resolutions (no graph_id) leave the defaults → org-wide SDK.
        _current_graph_id.set(org.get("graph_id"))
        _current_graph_namespace.set(org.get("graph_namespace"))
        _current_graph_is_default.set(org.get("graph_is_default"))
        _current_scopes.set(org.get("scopes"))
        _current_legacy_full_access.set(org.get("legacy_full_access"))
        # #17317 Wave 2: normalize the IMMUTABLE credential policy and narrow it
        # by the request's secret-less project headers (strictly
        # credential ∩ header, never widening, never mutating the cached org).
        try:
            from tortoise.key_permissions import normalize_credential_policy
            _cred_policy = normalize_credential_policy(org)
        except ValueError:
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Unauthorized: invalid API key policy.",
                status=401,
                headers=_unauthorized_challenge(request, self._emit_challenge),
            )
        _current_cred_policy.set(_cred_policy)
        _current_read_scope_asymmetric.set(
            org.get("read_scope_mode", "legacy") != "legacy"
            or bool(org.get("read_graph_ids") or [])
        )
        _current_write_scope_explicit.set(
            org.get("write_scope_mode") is not None)
        _current_agent_capabilities.set(org.get("agent_capabilities"))
        _current_agent_graph_scope.set(org.get("agent_graph_scope"))
        _current_agent_space_items.set(org.get("agent_space_items"))
        _current_agent_id.set(org.get("agent_id"))
        _current_acting_for_user_id.set(org.get("acting_for_user_id"))
        try:
            from tortoise.project_routing import parse_project_narrowing_headers
            _pn = parse_project_narrowing_headers(request.headers)
            _current_project_narrowed.set(
                bool(_pn.write_graph_present or _pn.read_graphs_present))
        except Exception:
            _current_project_narrowed.set(True)
        _current_default_graph_id.set(org.get("default_graph_id"))
        _current_key_id.set(org.get("key_id"))
        _current_cred_bound_graph_id.set(org.get("graph_id"))
        try:
            _narrow_rows = None
            if project_narrowing_needs_graph_rows(request.headers):
                try:
                    from tortoise.monitoring import (
                        confine_context,
                        run_control_plane_call,
                    )
                    _narrow_rows = await run_control_plane_call(
                        confine_context(
                            lambda: reachable_graph_rows(org["org_id"])),
                        op="project_narrowing.graphs", pool="auth",
                    )
                except Exception:
                    _narrow_rows = None
            _effective_policy = apply_project_narrowing_headers(
                _cred_policy, request.headers, org_id=org["org_id"],
                rows=_narrow_rows,
            )
        except ProjectOrgMismatchError:
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Forbidden: X-Tortoise-Org does not match the credential's workspace.",
                {"code": "PROJECT_ORG_MISMATCH"},
                status=403,
            )
        _current_effective_policy.set(_effective_policy)
        _transport_mode.set("http")
        # #308 (R4, delta 10): geo check on EVERY post-auth request —
        # cache-hit and cache-miss alike, so an IP-rotation burst cannot ride
        # the 60s LRU past detection. Best-effort; in-process seen-cache makes
        # the hot path allocation-free (durable lookup once/org/24h).
        #
        # #10720: THIS HOP RIDES THE BOUNDED ``abuse`` LANE, NOT THE LOOP'S
        # SHARED DEFAULT EXECUTOR. It was ``await asyncio.to_thread(...)`` — the
        # exact mechanism #10618 removed from the REST side — and `/mcp` is
        # mounted in the SAME hosted process and the SAME event loop, so the
        # hook was awaited BEFORE ``call_next`` on a pool of ``min(32, cpu+4)``
        # (**6** on prod's 2 vCPU) whose queue is UNBOUNDED and shared with ~180
        # other ``to_thread`` sites: a stalled pool parked every authenticated
        # `/mcp` request before its handler, which is the #10602 shape ("the
        # endpoint accepted the request, then missed its own wait budget") and
        # is visible from outside as ``-32009`` on a verb that reads no data at
        # all (``tools/list`` breached at 13.4 s in this issue's record).
        #
        # ``monitoring.run_abuse_hook_off_loop`` is the ONE implementation both
        # surfaces share (this module may not import ``hosted_api`` — see the
        # module docstring — so the seam could not stay there). It is bounded,
        # DELIVERY-preserving (``cancel_on_timeout=False``: the bound abandons
        # the AWAIT, so a queued geo record still lands), it reports a REFUSED
        # submission on a named rate-limited ERROR line instead of dropping it
        # silently, and it wraps the callable in ``confine_context`` so the
        # org/graph ContextVars set above (#2600/C5: ``_current_org_id``,
        # ``_current_graph_id``, …) are still visible inside the hook and nothing
        # the hook sets can leak into the next request the worker serves.
        #
        # ⛔ CORRECTION (review round 2): this is NOT the #9192 record tenant
        # scope. ``tenant_scope``/``recording_scope`` are entered BELOW, wrapping
        # only ``call_next``, so no record-layer scope is active in this hook.
        # (No line count here, deliberately — the one this comment used to carry
        # had already rotted, and its sibling at ``monitoring``'s seam docstring
        # dropped the same number for the same reason.) That is fine — ``check_new_country`` reads a seen-countries
        # set and writes no record — but the distinction is load-bearing: a later
        # change that adds a RECORD write inside this hook would write
        # UNATTRIBUTED, and this paragraph must not be read as permission.
        #
        # ⛔ R4 is NOT dropped for the hop: only its EXECUTOR changed, so the
        # check still runs on every authenticated request — that is what makes
        # an IP-rotation burst unable to ride the 60 s LRU past detection
        # (#308 delta 10). The ONE narrow exception is a REFUSED submission (the
        # ``abuse`` pool's backlog is full, 256): that request's geo record
        # never runs, which the seam reports on the rate-limited named
        # ``ABUSE_OFFLOAD_REFUSED`` ERROR line with ``op="abuse.mcp_post_auth"``
        # — attributable, never silent. A BOUND MISS never drops it
        # (``cancel_on_timeout=False`` abandons only the await).
        try:
            from tortoise import abuse as _abuse
            from tortoise.monitoring import run_abuse_hook_off_loop
            if not _abuse.abuse_disabled():
                country = _abuse.resolve_country(request.headers)
                if country and org.get("org_id"):
                    # ``request`` is not thread-safe and a worker must not touch
                    # it: read what the hook needs HERE, on the loop.
                    await run_abuse_hook_off_loop(
                        functools.partial(
                            _abuse.check_new_country, org["org_id"], country,
                            _abuse.get_engine().store),
                        op="abuse.mcp_post_auth")
        except Exception:
            pass  # best-effort — geo telemetry never breaks the request
        # No .reset() needed for the ContextVars above: Starlette creates a
        # fresh asyncio task per request; ContextVars are copy-on-write per task
        # (verified by test_contextvar_not_leaked_to_next_request).
        #
        # #9192 — THE PRODUCTION CALLER of the record's tenant scope, and the
        # reason it lives HERE: this dispatch is the ONE place every
        # authenticated MCP request resolves its `(org_id, graph_id)` (the C5
        # ContextVars set just above), so a write that runs anywhere under
        # `call_next` is filed under the REQUEST's tenant — the request task, a
        # task spawned from it (Starlette runs the downstream app that way), or
        # an offload that COPIES the context (`asyncio.to_thread`, the repo's
        # `_submit_off_loop`). ⚠️ A bare `ThreadPoolExecutor.submit` does NOT
        # copy it (cpython#78195), so a lane that submits without
        # `copy_context()` must install the scope in the worker instead.
        # Installing it at a tool would be forgotten by the next tool;
        # installing it at the write door would be too late (the door knows the
        # graph, not the control-plane ids).
        #
        # It is a SCOPE, not a bare set: a `with` cannot leak this request's
        # tenant into the next request served on the same connection, and it
        # nests. It is installed for a CONTROL-PLANE resolution only
        # (`is_supabase_enabled()` — the same predicate that chose the resolver
        # two blocks up, so a cache hit is covered too): the record's layer
        # tables FK to `public.graphs`, and the self-host registry lane's
        # `g_<hex>` Falkor ids have no row there, so installing one would
        # displace a declared single-tenant pair with an id the FK cannot
        # satisfy (`write_failed`, cause unattributable).
        #
        # An ORG-WIDE **API KEY** (`tt_`/`tk_`, `graph_id` None) IS named on
        # this lane since #10025: `resolve_api_key` puts the org's active
        # `kind='default'` row id on the credential as `default_graph_id`, and
        # `record_tenant_for` files the write under it — the same answer the
        # hosted REST lane gives for that credential. Since #10046 the OAuth
        # family (`oat_`, introspected by
        # `tortoise.oauth.resolve_oauth_access_token`) and the hosted
        # SESSION/JWT credential (`hosted_api._session_user_org`) answer the
        # same way: both stamp `default_graph_id` from
        # `supabase_control.default_graph_id_for_credential`, so this lane
        # carries whatever the resolver handed it and still guesses nothing.
        #
        # It also stays REFUSED and counted (`no_tenant`) whenever the control
        # plane could not name that row (unset, tombstoned, unreadable), which
        # is the fail-closed direction. Guessing it here is exactly the
        # cross-tenant write #9192 exists to stop.
        from tortoise.supabase_control import (
            is_supabase_enabled,
            org_row_read_memo,
        )

        tenant_scope = _record_tenant_scope(
            org, control_plane_ids=is_supabase_enabled())
        # #15707 axis 3: bind the RECORDING audit context for this request —
        # the caller-declared harness/client/model/session the harness sent as
        # headers. It is a SCOPE beside `tenant_scope` for the same reason that
        # one is: a bare `set` cannot be un-set, and a credential-attested org
        # resolution is per-request. `from_headers` returns None when the
        # request declares nothing, which binds nothing — so an MCP client that
        # sends neither an `X-Tortoise-*` header NOR a protocol
        # `Mcp-Session-Id` binds no recorder for THIS request; a
        # `Mcp-Session-Id` alone is a declaration, and it records transport +
        # session.
        #
        # ⛔ That is the REQUEST side only, and it is half the additivity
        # contract — this middleware is not what writes the journal line. The
        # SDK resolves the recorder on its own, per write: `_emit_event` ->
        # `_recorded_by_envelope()` -> `recording_context.resolve()`, whose
        # last step falls back to `from_env()`. So a journal line stays
        # byte-identical to what shipped before this ONLY when the MCP server
        # PROCESS declares no recorder either: if it exports
        # `TORTOISE_HARNESS` / `TORTOISE_CLIENT` / `TORTOISE_MODEL` /
        # `TORTOISE_SESSION_ID` (any capture field other than transport),
        # `resolve()` returns that context and every write of a request that
        # declared neither header DOES carry `recorded_by`. The environment is
        # a declaration too — just not this request's.
        #
        # #15707 slice 3 — the CREDENTIAL-attested half. `org` carries
        # `client_id` for an OAuth access token and for nothing else
        # (`tortoise.oauth.resolve_oauth_access_token` stamps it from the
        # token's own row), so an API-key request resolves no client identity and
        # records none. The composition itself lives in
        # `recording_context.compose_request_context` — NOT here — because every
        # rule that matters (env still reaching a credentialed request; a
        # header-declared name never riding under the credential's attestation
        # label) is invisible from inside an ASGI middleware and therefore
        # untestable there. Passing the process environment explicitly is what
        # keeps `TORTOISE_HARNESS`/`TORTOISE_MODEL`/… reaching an OAuth write:
        # `resolve()` only falls back to `from_env()` when NOTHING is bound.
        from tortoise.recording_context import (
            compose_request_context,
            from_oauth_client,
            use_recording_context,
        )
        recording_scope = use_recording_context(compose_request_context(
            request.headers,
            from_oauth_client(org.get("client_id")),
            os.environ,
            transport="mcp-http"))
        # #8547: the server-executed MCP capture door cannot read the client
        # host's TORTOISE_CAPTURE, so consent travels in the request's
        # X-Tortoise-Capture header (bridge/CLI config sets it, never the
        # model). Bind the answer for THIS request only — an absent header is
        # a declined answer, not an inherited one.
        from tortoise.capture_consent import (
            capture_consent_from_headers,
            use_request_capture_consent,
        )
        capture_consent_scope = use_request_capture_consent(
            capture_consent_from_headers(request.headers))
        # #16596: bind caller EP visibility scope at the authenticated MCP HTTP
        # request boundary via the policy-agnostic process-level resolver hook.
        from tortoise.ep_visibility import (
            _request_ep_visibility_frame,
            _resolve_request_visible_ids_offload,
            get_ep_visibility_resolver,
            get_ep_write_hook,
        )
        if get_ep_visibility_resolver() is not None or get_ep_write_hook() is not None:
            _scopes = org.get("scopes")
            _ep_vis_ctx = {
                "surface": "mcp_http",
                "authenticated": True,
                "org_id": org.get("org_id"),
                "user_id": org.get("actor_user_id") or org.get("created_by"),
                "agent_id": org.get("agent_id"),
                "acting_for_user_id": org.get("acting_for_user_id"),
                "key_id": org.get("key_id"),
                "graph_id": org.get("graph_id"),
                "graph_namespace": org.get("graph_namespace"),
                "scopes": tuple(_scopes) if _scopes is not None else None,
                "legacy_full_access": org.get("legacy_full_access"),
                "path": request.url.path,
                "method": request.method,
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "state": request.state,
            }
            _ep_vis_resolved = await _resolve_request_visible_ids_offload(
                _ep_vis_ctx, _offload_ep_visibility
            )
            with (
                tenant_scope,
                recording_scope,
                capture_consent_scope,
                org_row_read_memo(),
                _request_ep_visibility_frame(
                    _ep_vis_ctx, pre_resolved=_ep_vis_resolved
                ),
            ):
                return await call_next(request)
        with (
            tenant_scope,
            recording_scope,
            capture_consent_scope,
            org_row_read_memo(),
        ):
            return await call_next(request)


class TransportModeMiddleware(BaseHTTPMiddleware):
    """Self-host transport init (auth_mode="static" | "none", #338).

    OrgResolutionMiddleware sets these ContextVars for tenant mode; selfhost
    modes have no tenant resolution, so this middleware initializes them:
    _transport_mode="http" (passes _safe()'s fail-closed gate — auth was
    enforced at transport: static key check or localhost-bound none mode) and
    _current_org_id="selfhost" (isolated org_selfhost graph namespace).

    #1987 Task 8 (P1-2/P1-4): ALSO sets the ``_selfhost_transport`` ContextVar
    (tortoise/transport.py) — the transport-keyed metering/budget exemption
    channel. The selfhost HTTP MCP transport is the ONLY selfhost path whose
    org_id is truthy ("selfhost"), so it is the only one that NEEDS the
    flag: ``record_ask_usage`` and the ask budget helper no-op on it alongside
    ``not org_id`` (stdio org_id=None needs no flag), closing the
    phantom-record hole — the value "selfhost" is NEVER the exemption key (a
    hosted org with the raw id "selfhost" is legal and must record usage).
    """

    async def dispatch(self, request: Request, call_next):
        _transport_mode.set("http")
        _current_org_id.set(SELFHOST_ORG_ID)
        # C5: selfhost/static transports have no graph scope — clear any
        # prior tenant request's ContextVars (ContextVar defaults are
        # per-request here, but an explicit reset is cheap + future-proof).
        _current_graph_id.set(None)
        _current_graph_namespace.set(None)
        _current_graph_is_default.set(None)
        _current_scopes.set(None)
        _current_legacy_full_access.set(None)
        _current_cred_policy.set(None)
        _current_effective_policy.set(None)
        _current_default_graph_id.set(None)
        _current_key_id.set(None)
        _current_cred_bound_graph_id.set(None)
        _current_read_scope_asymmetric.set(False)
        _current_write_scope_explicit.set(False)
        _current_agent_capabilities.set(None)
        _current_agent_graph_scope.set(None)
        _current_agent_space_items.set(None)
        _current_agent_id.set(None)
        _current_acting_for_user_id.set(None)
        _current_project_narrowed.set(False)
        # #2600: selfhost/static transports have no tenant resolution → no
        # human actor (ContextVar default is None per request; explicit reset
        # mirrors the sibling ContextVars above).
        from tortoise.sdk import _current_actor_user_id
        _current_actor_user_id.set(None)
        from tortoise.transport import _selfhost_transport
        _selfhost_transport.set(True)
        # #15707 axis 3: the same recording-audit capture as the tenant lane
        # above — a self-host deployment's HTTP MCP client declares itself the
        # same way, and this lane has no org resolution to hang it on.
        from tortoise.recording_context import from_headers, use_recording_context
        recording_scope = use_recording_context(
            from_headers(request.headers, transport="mcp-http"))
        from tortoise.capture_consent import (
            capture_consent_from_headers,
            use_request_capture_consent,
        )
        capture_consent_scope = use_request_capture_consent(
            capture_consent_from_headers(request.headers))
        try:
            with recording_scope, capture_consent_scope:
                return await call_next(request)
        finally:
            _selfhost_transport.set(False)


class ToolGroupMiddleware(BaseHTTPMiddleware):
    """Set the curation group ContextVar per request (#523).

    The tools/list transform is registered ONCE on the shared module-level mcp
    instance, so per-app group scoping must come from request context — not
    capture at app construction (which would let the first app win).
    """

    def __init__(self, app, *, tool_group: str | None):
        super().__init__(app)
        self._tool_group = tool_group

    async def dispatch(self, request: Request, call_next):
        _tool_group.set(self._tool_group)
        return await call_next(request)


class StaticKeyMiddleware(BaseHTTPMiddleware):
    """Static API-key auth for single-tenant self-host (auth_mode="static").

    Validates a single configured key (TORTOISE_API_KEY) with constant-time
    compare. Fail-closed: if api_key is None (misconfiguration), all POSTs
    are rejected 503 — never allow unauthenticated writes.
    """

    def __init__(self, app, *, api_key: str | None):
        super().__init__(app)
        self._api_key = api_key

    async def dispatch(self, request: Request, call_next):
        # GET metadata route + DELETE (stateless no-op) skip auth, matching
        # OrgResolutionMiddleware behavior.
        if request.method != "POST":
            return await call_next(request)
        if self._api_key is None:
            return _jsonrpc_error(
                -32099,
                "Static auth misconfigured: no API key set.",
                status=503,
            )
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Unauthorized: missing Bearer token.",
                status=401,
            )
        token = auth[7:]
        if not hmac.compare_digest(token.encode(), self._api_key.encode()):
            return _jsonrpc_error(
                ERR_UNAUTHORIZED,
                "Unauthorized: invalid API key.",
                status=401,
            )
        return await call_next(request)


class MCPRateLimitMiddleware(BaseHTTPMiddleware):
    """Per-key token bucket for ALL POSTs to /mcp (D8). 429 JSON-RPC -32002.

    limit_get=True (parent app / #525): rate-limits GETs too — /v1/* endpoints
    accept the static key and would otherwise be an unthrottled brute-force
    surface. The /mcp sub-app keeps the default (GET = metadata/SSE only).

    #5518: the store is BOUNDED (owned-key cap + exactly ONE shared overflow
    bucket) and the hot path is O(1) in store size, via the SAME capacity
    policy the REST lanes use (``tortoise/rate_buckets`` — the neutral home
    this module can import without pulling in ``hosted_api``). This lane's key
    space is FULLY attacker-chosen (``key_id = auth[7:]`` accepts ANY
    ``Bearer <string>`` — no ``tt_``/``tk_`` prefix gate, unlike the hosted
    limiter), so the old arrangement was the defect, not a bound: a
    rotating-key flood pruned nothing (every bucket was charged inside the
    window), and the 60 s wholesale sweep was O(n) over that growing store.
    ``_bucket_route`` never inserts, so a 429 leaves NO bucket behind. The
    old read ``self._buckets[key_id]`` on a ``defaultdict`` inserted the bucket
    on the LOOKUP path (#1719's insertion-discipline defect) — but that is not
    a per-429 leak: a fresh key's bucket is empty, so it is under any
    ``max_per_minute >= 1`` and the pre-insert is always followed by a charge.
    Only the degenerate ``max_per_minute == 0`` config (the off switch is
    ``RATE_LIMIT_DISABLED=1``) could refuse a key the lookup had just created.
    The sweep is gone entirely; the deadline attribute with it.
    """

    #: Hard cap on OWNED (client-keyed) buckets. Mirrors
    #: ``hosted_api.RateLimitMiddleware.MAX_BUCKETS`` — the two lanes must not
    #: drift; ``len(store) <= MAX_BUCKETS + 1`` (the shared overflow).
    MAX_BUCKETS = 10_000

    def __init__(self, app, max_per_minute: int = 100, limit_get: bool = False,
                 paths_prefix: tuple[str, ...] = (),
                 max_buckets: int | None = None):
        super().__init__(app)
        self.max_per_minute = max_per_minute
        self._limit_get = limit_get
        self._paths_prefix = paths_prefix
        self.max_buckets = (
            self.MAX_BUCKETS if max_buckets is None else max_buckets)
        # A PLAIN dict, never a ``defaultdict``: `_bucket_route` resolves a
        # fresh key WITHOUT inserting (#1719), and the write-back below is the
        # only charge path — so a 429 leaves no entry behind.
        self._buckets: dict[str, list] = {}
        self._lock = asyncio.Lock()
        self._disabled = os.environ.get("RATE_LIMIT_DISABLED") == "1"

    async def dispatch(self, request: Request, call_next):
        if self._disabled:
            return await call_next(request)
        if self._paths_prefix and not any(request.url.path.startswith(p) for p in self._paths_prefix):
            return await call_next(request)  # scope to /v1 (code-review P2, #525)
        if request.method != "POST" and not self._limit_get:
            return await call_next(request)  # GET metadata not rate-limited (unless limit_get)
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            key_id = auth[7:]
        else:
            # IP fallback; guard None client
            ip = request.client.host if request.client and request.client.host else "unknown"
            key_id = f"ip:{ip}"
        now = time.time()
        async with self._lock:
            # #5518: bounded key space + O(1) hot path, via the SAME
            # `_bucket_route` policy as the REST lanes. Inactive
            # insertion-order-head buckets are reclaimed ONLY on the new-key
            # path (a tracked key is pruned in place and never scans the
            # store); a new key at a full store is charged to the one shared
            # overflow bucket (capped at this lane's limit) instead of growing
            # the store. Replaces the old 60 s wholesale O(n) prune.
            bucket, on_overflow = _bucket_route(
                self._buckets, key_id, now, 60, self.max_buckets)
            if len(bucket) >= self.max_per_minute:
                resp = _jsonrpc_error(ERR_RATE_LIMIT, "Rate limit exceeded",
                                      {"retry_after": 30}, status=429)
                resp.headers["Retry-After"] = "30"
                return resp
            bucket.append((now, key_id) if on_overflow else now)
            dest = _BUCKET_OVERFLOW_KEY if on_overflow else key_id
            self._buckets[dest] = bucket
            _bucket_touch(self._buckets, dest)
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """HSTS + X-Content-Type-Options + X-Frame-Options on /mcp responses.

    Parent FastAPI middleware does NOT propagate to mounted sub-apps, so the
    MCP stack needs its own security headers.
    """

    async def dispatch(self, request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("Strict-Transport-Security",
                                "max-age=31536000; includeSubDomains")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp


class RequestBodySizeMiddleware(BaseHTTPMiddleware):
    """Cap request bodies at 1 MB (D13) — INCLUDING chunked bodies (#2048).

    The parent FastAPI app's middleware does NOT propagate into this mounted
    sub-app's stack, so the cap lives here. The original implementation checked
    the ``content-length`` HEADER only: a chunked ``Transfer-Encoding`` body
    (RFC 7230 §3.3.3 — it overrides Content-Length; HTTP/2 has no CL framing)
    carried no header and bypassed the check entirely. This middleware streams
    the body under the same 1 MB cap instead.

    REPLAY MECHANISM. Assigning ``request._body`` after the capped read hands
    the cached bytes downstream via Starlette's ``_CachedRequest`` — the SAME
    path ``await request.body()`` uses. A raw-ASGI receive wrapper is brittle
    here: a downstream ``BaseHTTPMiddleware`` whose app has consumed the
    request calls ``receive`` again on the response path expecting
    ``http.disconnect``, and a synthetic ``http.request`` there raises
    ``RuntimeError: Unexpected message received`` (it broke the SSE response
    path). ``_body`` is the private field ``Request.body()`` itself populates.

    POST-only, preserving the original scope: the Streamable-HTTP JSON-RPC
    carrier is POST; GET (SSE listener / metadata) and DELETE carry no body.
    """

    MAX_BODY = 1_000_000
    MAX_BODY_DETAIL = "Request body too large (max 1MB)"

    async def dispatch(self, request: Request, call_next):
        if request.method == "POST":
            try:
                request._body = await read_capped_body(
                    request, self.MAX_BODY, self.MAX_BODY_DETAIL)
            except BodyTooLargeError:
                return _jsonrpc_error(
                    -32600, self.MAX_BODY_DETAIL, status=413)
            except ClientDisconnect:
                # #16972: a client hanging up mid-body must not unwind through
                # the middleware stack into uvicorn's error logger.
                return Response(status_code=499)
        return await call_next(request)
