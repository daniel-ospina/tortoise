"""Supabase control-plane client for hosted auth resolution (#669 plan Task 3).

The FalkorDB ``control_plane`` registry is being retired in favor of Supabase
(orgs / org_memberships / api_keys, migrations 0006–0009). This module is
the read-side seam the hosted auth paths use AFTER the flip:

- API-key resolution (REST ``get_current_org`` + MCP
  ``OrgResolutionMiddleware``) hashes the presented ``tt_`` token with
  ``tortoise.auth.lookup_hash`` (SHA-256(pepper + key), plan P1-1) and does an
  exact-match indexed lookup — O(1), no registry scan.
- ``api_keys.revoked_at`` is the authoritative revocation source (plan P1-2):
  a revoked ``api_keys`` twin REJECTS even when the matching
  ``org_memberships`` row is active.
- Tier/quota come from the ``teams`` row (max_users/max_graphs/
  graph_size_cap); max_points (the 20260817000001 points-cap override
  column) takes precedence over graph_size_cap, which falls back to
  ``tortoise.pricing.tier_limits`` defaults (max_api_keys
  always fall back to pricing) — mirroring the registry path.
- Invitations (plan Task 4): mint/accept/rescind live here too — pending
  invitations are redeemed by plaintext token via indexed lookup_hash
  (SHA-256(pepper + token)), accept creates the real org_memberships row
  with the INVITED role, and dedup (org, email) + 7-day expiry are
  enforced (0008 partial unique index).
- Onboarding/GitHub (plan Task 6): onboarding_state (jsonb) + email are
  read/patched on ``teams``; github_token_enc/github_org are read/written
  ONLY through the service-role seam here — the column is REVOKEd from
  anon/authenticated in migration 0006, so this module is the sole access
  path for the encrypted token in Supabase mode.
- Health (plan Task 7): /health/ready probes this control plane as the
  second plane (AND with FalkorDB) in Supabase mode.

Fail-closed contract (backup-seam P1-3 pattern): every query error raises
``RuntimeError`` — auth never falls back to the registry and never
authenticates on error. ``update_last_used`` is the one best-effort exception
(#685 telemetry write-through must never gate auth). #1096 adds a second
exception at the resolve caller: a failure of the additive orgs read (0015
``suspended_at``/``flagged_at``) degrades to safe defaults
(un-suspended/un-flagged) at WARNING; base/deletion reads still raise.

Env gating (plan Task 8 names the variable): ``TORTOISE_CONTROL_PLANE``
accepts ``supabase|registry``. When unset, Supabase resolution is the default
WHEN ``SUPABASE_URL`` + a service-role key are configured; selfhost stays
registry-backed (no Supabase creds → registry). The SDK registry code paths
in ``tortoise/sdk.py`` are untouched — this flip only covers the HOSTED auth
paths (hosted_api.py + mcp_auth.py).

Transport: plain HTTP against PostgREST via httpx (already a dependency) —
no new deps, matching the analytics-write pattern in hosted_api.py.

Query dialect: ``query(table, select, filters, method, json_body, order,
limit)`` where filters are ``(column, op, value)`` tuples with ops
``eq | neq | is`` (None → ``IS NULL``) and the ordered, NULL-excluding
``gt | gte | lt | lte`` (``lte`` is the ISO-8601 cutoff used by the
deleted-org purge sweep, #302). ``method`` supports
``GET | POST | PATCH | DELETE`` (DELETE is used only by the post-grace
hard-delete purge). The test fake implements the SAME interface over
in-memory rows, so the resolution logic is shared verbatim between CI
and production.
"""
from __future__ import annotations

import itertools
import logging
import math
import os
import re
import threading
import time
import uuid as _uuid
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timezone

import httpx

from .retention import RESTORE_WINDOW_HOURS  # #4179 single window authority

_logger = logging.getLogger(__name__)


def _record_client_call(started: float) -> None:
    """Record ONE control-plane HTTP call as ``(duration, thread name)``.

    #3498 item 2 — the FALSIFIER: a call recorded on ``MainThread`` ran on the
    event loop, i.e. was never offloaded. Instrumentation is best-effort and
    must never affect auth, so every failure here is swallowed.
    """
    try:
        from .monitoring import record_control_plane_client_call
        record_control_plane_client_call(
            time.perf_counter() - started, threading.current_thread().name)
    except Exception:  # pragma: no cover — telemetry must never break auth
        pass

# Env-var names: SUPABASE_SERVICE_ROLE_KEY is the canonical name (edge
# functions, supabase/README.md); SUPABASE_SERVICE_KEY is the legacy name —
# accept either so the flip works with both. The analytics write path now reads
# BOTH (it previously read only the legacy name, so every hosted analytics
# event was written to ephemeral disk and lost — #3677), so no caller is left
# on a single name.
_SERVICE_KEY_ENV = ("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SERVICE_KEY")

# Base orgs columns (migration 0006 — the core orgs table; drift-safe).
# email is 0006, NOT 0015 — it rides the base read. deleted_at/graph_name
# are ALSO base: graph_name is 0006 and the token-recovery echo needs it;
# deleted_at is 20260813000001 and the #1709 recovery guard ("a deleted
# org is indistinguishable from never-existed → uniform 422") must read it
# for real — a deletion column belongs to the FAIL-CLOSED class (#1096),
# never an additive-fail-soft tier.
_ORG_BASE_SELECT = [
    "id", "name", "tier", "max_users", "max_graphs", "graph_size_cap",
    "ops_allowance", "email", "deleted_at", "graph_name",
    # #16700: both are 0006 base columns already read by the write path
    # (metering anchor; onboarding state) — carrying them on the auth/quota
    # row read lets the per-request memo serve those helpers without extra
    # `organizations` round trips.
    "subscription_id", "onboarding_state",
    # #3376: the org's backup flag rides the BASE read (0006 column, NOT an
    # additive tier) so the dashboard can tell an ineligible team from one
    # whose sweep simply has not run — the sweep predicate is
    # ``tier != 'free' AND backup_enabled = true`` (backup_sweep.py).
    "backup_enabled",
]
# Additive orgs columns, separately migrated after 0006 (0015 abuse state;
# 20260813000005 dashboard_key_login; 20260817000001 import ledger + points
# cap override, #1230). A schema one migration behind raises PostgREST HTTP
# 400 on these; the auth seam must degrade to safe defaults (un-suspended/
# un-flagged; key login allowed; import ledger unset), never take down all
# auth (#1096, defense-in-depth behind the #1095 deploy gate).
_ORG_ADDITIVE_SELECT = [
    "suspended_at", "flagged_at",
    # #1148: whether API-key login is accepted for the dashboard (management
    # surface). Default true; claimed owners toggle it (session-authed).
    "dashboard_key_login",
    # #1230: import idempotency ledger + quarantine record + points-cap
    # override (see _ORG_ADDITIVE_IMPORT_TIER).
    "last_import_sha256", "last_import_quarantined_sha256",
    # #2040 post-swap pack-failure marker (consulted by the import
    # already-fast-path through the same fail-soft seam).
    "last_import_pack_failed_sha256", "max_points",
    # #1623: Stripe billing state (0012 migration — the webhook's store) so
    # /v1/team can render plan state + the dashboard Billing page.
    # #8893: grace_until is the lazy-grace read side (billing.effective_tier)
    # — without it the degrade could never see the expiry the webhook writes.
    "subscription_status", "customer_email", "grace_until",
    # #16700: the metering billing-anchor columns ride the same row read so
    # `org_metering_anchor` can be served from the request memo instead of a
    # second `organizations` GET on every write. `current_period_start` has its
    # own tier (20260918000001) while `current_period_end` sits in the 0012
    # billing tier so a schema behind 20260918000001 drops only
    # `current_period_start` without discarding older enforcement columns.
    "current_period_start", "current_period_end",
    # #2406: onboarding-call offer email marker (20260907000001).
    "onboarding_email_sent_at",
    # #13998: the capacity-notice high-water mark (20261120000001).
    "storage_notice_pct",
    # #15816: org-level automatic memory injection ceiling (20261210000001).
    "auto_inject",
]
# Retry tiers for the fail-soft ladder (#1096): the NEWEST migration is
# dropped FIRST, so a schema missing only the newest additive (e.g.
# 20260813000005) still reads the older additive state (0015 carries REAL
# suspension data — discarding it would bypass enforcement with real data
# present).
_ORG_ADDITIVE_IMPORT_TIER = [
    # #1230 import idempotency ledger + quarantine record (Org-node props).
    "last_import_sha256", "last_import_quarantined_sha256",
    # points-cap override (the plan's max_points / graph_size_cap source).
    "max_points",
]
# #2040 post-swap pack-failure marker — its OWN tier (20260830000001, the
# NEWEST import migration) so a schema missing ONLY the marker column
# degrades just the marker (already-fast-path re-validates — convergent,
# never a lie) while the #1230 ledger + max_points stay readable. Dropped
# FIRST by the ladder (newest migration dropped first).
_ORG_ADDITIVE_2040_TIER = ["last_import_pack_failed_sha256"]
_ORG_ADDITIVE_DKL_TIER = ["dashboard_key_login"]      # 20260813000005
_ORG_ADDITIVE_0015_TIER = ["suspended_at", "flagged_at"]  # 0015
# Stripe billing state (0012 — OLDER than 0015). Dropped LAST in the retry
# ladder (newest migration is dropped first), so a schema missing only 0015
# still reads real billing state and a pre-0012 schema degrades to safe
# defaults (None) rather than taking down auth. #1623.
_ORG_ADDITIVE_BILLING_TIER = ["subscription_status", "customer_email",
                              "grace_until", "current_period_end"]

# #2406 signup-email marker (20260907000001): its OWN tier, dropped before
# older additive state so a schema missing ONLY the marker column degrades
# just the marker (the onboarding endpoint reads it as unset → one best-effort
# send attempt) while all older additive state stays readable. Written by the
# service-role seam only — no RLS change.
_ORG_ADDITIVE_ONBOARDING_TIER = ["onboarding_email_sent_at"]

# Metering billing-window anchor (20260918000001): its OWN tier, ordered
# between storage_notice_pct (20261120000001) and onboarding_email_sent_at
# (20260907000001) so a schema missing only 20260918000001 degrades just
# `current_period_start` without dropping older enforcement/billing tiers.
_ORG_ADDITIVE_METERING_PERIOD_TIER = ["current_period_start"]

# #13998 capacity-notice high-water mark (20261120000001 — the NEWEST additive
# migration): its OWN tier, dropped FIRST, so a schema one migration behind
# degrades just the mark while every older additive stays readable. Written by
# the service-role seam only — no RLS change.
#
# ⛔ THE LADDER DROPS THE TIER; IT DOES NOT MAKE THE SEND SAFE. Reading the mark
# as unset is right for the QUOTA path (which is what the ladder protects) and
# wrong for the NOTICE path, which OWNS this column: without a readable ledger
# every pass would re-send the same one-shot notice, and the provider key only
# collapses a SAME-threshold replay inside its 24 h window. So `capacity_notice.read_account`
# deliberately has NO ladder behind it and reports `notice-mark-unavailable`
# instead of sending — an earlier comment here claimed a "best-effort notice per
# pass" that no code implements (#14038 review, P2).
_ORG_ADDITIVE_STORAGE_NOTICE_TIER = ["storage_notice_pct"]

# #15816: organization-level automatic memory injection ceiling (20261210000001
# — the NEWEST additive migration). Dropped FIRST on schema drift (PostgREST
# HTTP 400 / PGRST204 / 42703) so a rolling deploy degrades to default True
# while older additive enforcement columns stay readable. On a NON-DRIFT error
# (5xx/timeout/connection), `_orgs_row_fail_soft` stamps `AUTO_INJECT_UNREADABLE`
# instead of `None` so `/v1/context?intent=auto` fails closed rather than
# bypassing Org-OFF.
_ORG_ADDITIVE_AUTO_INJECT_TIER = ["auto_inject"]
AUTO_INJECT_UNREADABLE = "unreadable"

#: THE ORDERED LADDER, one owner (#14038 review, P1). Every `_orgs_row_fail_soft`
#: caller over `_QUOTA_SELECT` must pass the tiers in NEWEST-migration-first
#: order, because `_orgs_row_fail_soft` drops `tier[0]`, then `tier[0..1]`, … and a
#: column added to `_ORG_ADDITIVE_SELECT` without its tier in a caller's list
#: survives EVERY rung — the for-else then re-raises and the read is a 500 on a
#: schema one migration behind, instead of a degrade of the one new column.
#:
#: ⛔ THAT IS EXACTLY WHAT HAPPENED (#14038): `storage_notice_pct` was appended to
#: `_ORG_ADDITIVE_SELECT` and TWO of the five ladders (`_session_user_org`,
#: `_agent_recover_flow` in ``hosted_api``) were missed — a session-authed
#: management lockout and a key-recovery lockout under drift, both green in tests
#: because no test drifts those two sites. So the ladder is now declared ONCE
#: here and every call site passes ``list(_ORG_ADDITIVE_TIERS)``: a future
#: additive column cannot be added to the select without landing in this tuple,
#: and a call site cannot spell a subset by accident.
_ORG_ADDITIVE_TIERS: tuple[list[str], ...] = (
    _ORG_ADDITIVE_AUTO_INJECT_TIER,      # 20261210000001
    _ORG_ADDITIVE_STORAGE_NOTICE_TIER,   # 20261120000001
    _ORG_ADDITIVE_METERING_PERIOD_TIER,  # 20260918000001
    _ORG_ADDITIVE_ONBOARDING_TIER,       # 20260907000001
    _ORG_ADDITIVE_2040_TIER,             # 20260830000001
    _ORG_ADDITIVE_IMPORT_TIER,           # 20260817000001
    _ORG_ADDITIVE_DKL_TIER,              # 20260813000005
    _ORG_ADDITIVE_0015_TIER,             # 0015
    _ORG_ADDITIVE_BILLING_TIER,          # 0012 — OLDER than 0015, dropped LAST
)

# Combined quota read (primary query) — the healthy path stays ONE round-trip.
_QUOTA_SELECT = _ORG_BASE_SELECT + _ORG_ADDITIVE_SELECT


def _service_key() -> str:
    for name in _SERVICE_KEY_ENV:
        val = os.environ.get(name)
        if val:
            return val
    return ""


# ── #16700: per-request memo of read-only `organizations` row fields ────────
#
# One MCP write used to fetch the same organizations row 4-9 times (quota
# allowance carry, metering billing anchor, abuse ops_allowance, onboarding
# default namespace / state / auto_inject). Every one is the SAME primary-key
# row read, serialised on the write response path before the 10s transport
# bound. The memo below is strictly REQUEST-SCOPED (a ContextVar reset by its
# context manager, never a process cache): quota/entitlement changes stay
# visible on the next request, and writers that mutate the row invalidate the
# matching entry. Only reads are cached — a failed read is never memoized.
_ORG_ROW_MEMO: ContextVar[tuple[threading.Lock, dict] | None] = ContextVar(
    "tortoise_org_row_read_memo", default=None)


@contextmanager
def org_row_read_memo():
    """Activate a per-request memo of read-only ``organizations`` row fields.

    Nested use reuses the active memo. Fields are merged as callers request
    different projections of the same row, so one primary-key read serves
    quota, metering, abuse and onboarding reads in the same request.
    """
    existing = _ORG_ROW_MEMO.get()
    if existing is not None:
        yield existing[1]
        return
    memo: dict = {}
    token = _ORG_ROW_MEMO.set((threading.Lock(), memo))
    try:
        yield memo
    finally:
        _ORG_ROW_MEMO.reset(token)


def _memo_org_row_get(cp, org_id: str, fields: list[str]) -> dict | None:
    entry = _ORG_ROW_MEMO.get()
    if entry is None:
        return None
    lock, memo = entry
    with lock:
        cached = memo.get((id(cp), org_id))
        if cached is None or not all(f in cached for f in fields):
            return None
        return {f: cached.get(f) for f in fields}


def _memo_org_row_put(cp, org_id: str, row: dict | None) -> None:
    entry = _ORG_ROW_MEMO.get()
    if entry is None or not isinstance(row, dict):
        return
    lock, memo = entry
    key = (id(cp), org_id)
    with lock:
        memo[key] = {**memo.get(key, {}), **row}


def _memo_load_full_org_row(cp, org_id: str) -> dict | None:
    """Load the full quota-row projection into an ACTIVE memo (one read).

    Only called while a memo is active: the first field a write path needs
    (onboarding state, auto_inject, graph_name, billing anchor) then seeds the
    same primary-key read every other helper in the request resolves from.
    Outside a memo this returns None and callers keep their narrow queries.
    `_orgs_row_fail_soft` memoizes only the actual DB-returned `rows[0]`
    columns so synthetic `additive_defaults` (including
    `AUTO_INJECT_UNREADABLE`) are never written into `_ORG_ROW_MEMO`.
    """
    if _ORG_ROW_MEMO.get() is None:
        return None
    return _orgs_row_fail_soft(
        cp, org_id, select=list(_QUOTA_SELECT),
        additive_tiers=list(_ORG_ADDITIVE_TIERS))


def invalidate_org_row_memo(org_id: str | None = None) -> None:
    """Drop cached org-row fields (all orgs when ``org_id`` is None)."""
    entry = _ORG_ROW_MEMO.get()
    if entry is None:
        return
    lock, memo = entry
    with lock:
        if org_id is None:
            memo.clear()
            return
        for key in [k for k in memo if k[1] == org_id]:
            memo.pop(key, None)


def org_row_field(cp, org_id: str, field: str):
    """Read ONE ``organizations`` column through the request memo.

    Returns the field value or ``None`` when the row is absent. Transport
    errors propagate (same fail-closed contract as ``cp.query``).
    """
    cached = _memo_org_row_get(cp, org_id, [field])
    if cached is not None:
        return cached.get(field)
    full = _memo_load_full_org_row(cp, org_id)
    if full is not None:
        return full.get(field)
    if _ORG_ROW_MEMO.get() is not None:
        return None
    row = _orgs_row_fail_soft(
        cp, org_id, select=[field], additive_tiers=[])
    return None if row is None else row.get(field)


def is_supabase_enabled() -> bool:
    """True when hosted auth should resolve from Supabase.

    ``TORTOISE_CONTROL_PLANE=registry`` forces the registry (selfhost).
    ``=supabase`` (or unset with creds configured) uses Supabase. Unset with
    no creds → registry (selfhost default, plan Task 8 env split).

    FAIL-CLOSED on explicit misconfiguration: ``TORTOISE_CONTROL_PLANE=
    supabase`` with missing creds returns True so ``get_control_plane()``
    raises → REST 500 / MCP 503 (code-review P2, PR #851). A deployment that
    opted into Supabase-only must NEVER silently authenticate via the
    registry — that would let registry-only keys pass in a Supabase-only
    deployment.
    """
    mode = os.environ.get("TORTOISE_CONTROL_PLANE", "").strip().lower()
    if mode == "registry":
        return False
    configured = bool(os.environ.get("SUPABASE_URL")) and bool(_service_key())
    if mode == "supabase":
        return True  # get_control_plane() raises when creds are missing
    return configured


def registry_lane_refusal(detail: str = "nothing to clear") -> str | None:
    """Refuse the FalkorDB registry graph when the control plane is Supabase.

    The #669 resurrection guard: a Supabase-mode control plane has NO registry
    graph — `registry_control_plane` is the graph the flip DELETED, and a
    MATCH/CREATE INDEX on it auto-creates it. Opening it from a registry-only
    sweep would resurrect a deliberately deleted production graph and then
    report a meaningless "0 rows — graph is clean" about the graph it just
    created. Returns the refusal reason, or None when the registry lane is the
    active control plane. Callers fail closed on an import error themselves.
    """
    try:
        enabled = is_supabase_enabled()
    except Exception as exc:  # pragma: no cover - exercised via monkeypatch
        return ("control plane mode could not be determined "
                f"({type(exc).__name__}: {exc}) — refusing to open the "
                "registry graph. Re-run once tortoise.supabase_control "
                "imports.")
    if enabled:
        return ("control plane is Supabase — the registry graph does not exist "
                f"({detail}). Refusing to open it; nothing to clear.")
    return None


_LOGIC_TREE_RESERVED = ',()"'
_IN_LIST_RESERVED = ',.:()"\\ \t\r\n'


def _encode_in_list(values: Iterable[object]) -> str:
    """Encode a PostgREST ``in.(...)`` list value, quoting reserved chars."""
    items: list[str] = []
    for value in values:
        text = "" if value is None else str(value)
        if not text or any(ch in text for ch in _IN_LIST_RESERVED):
            escaped = text.replace("\\", "\\\\").replace('"', '\\"')
            items.append(f'"{escaped}"')
        else:
            items.append(text)
    return f"in.({','.join(items)})"


def _quote_in_logic_tree(value: object) -> str:
    """Quote a value for a PostgREST logic tree.

    Inside ``and=(...)``, a value containing ``,`` ``(`` ``)`` or ``"`` is
    syntax, not data — ``a.gt.x,y`` is TWO conditions and ``a.gt.x)`` closes
    the group. PostgREST's escape is to wrap the value in double quotes, with
    an embedded ``"`` backslash-escaped. A value with none of the reserved
    characters is emitted bare, so the common timestamp/count case keeps the
    obvious form (#3686 re-review P2: the grouping added this hazard)."""
    text = "" if value is None else str(value)
    if not any(ch in text for ch in _LOGIC_TREE_RESERVED):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _encode(op: str, value: object, in_logic_tree: bool = False) -> str:
    """Encode one PostgREST filter condition. ``in_logic_tree`` applies the
    quoting rule that only applies inside ``and=(...)``."""
    if op == "is":
        return "is.null" if value is None else f"is.{value}"
    if op == "eq":
        rendered = f"eq.{value}"
    elif op == "neq":
        rendered = f"neq.{value}"
    elif op in ("gt", "lt", "gte", "lte"):
        rendered = f"{op}.{value}"
    else:
        raise ValueError(f"unsupported filter op {op!r}")
    if in_logic_tree:
        head, _, tail = rendered.partition(".")
        return f"{head}.{_quote_in_logic_tree(tail)}"
    return rendered


# ── #4038: the keyset walk ─────────────────────────────────────────────────
#: Default page size for :meth:`SupabaseControlPlane.query_all`. Chosen to
#: match PostgREST's own default ``db-max-rows`` (1000) so the common case is
#: one row per row; it is a HINT, not an assumption — the walk is sound when a
#: deployment is capped LOWER, because the end-of-walk signal is an EMPTY page
#: rather than a page shorter than this (see the method).
PAGE_READ_SIZE = 1000
#: The most pages :meth:`SupabaseControlPlane.query_all` walks before it
#: REFUSES to certify the read. A bound is required — the walk's length is the
#: caller's latency and memory — but exceeding it is reported as "not
#: certified", never as a partial result presented as complete.
PAGE_READ_MAX_PAGES = 100


def _content_range_total(raw: str | None) -> int | None:
    """The server's TOTAL matching-row count from a PostgREST ``Content-Range``.

    PostgREST answers ``Content-Range: <first>-<last>/<total>``. This is the
    only signal that distinguishes a COMPLETE page from one silently truncated
    at the deployment's ``max_rows`` cap (#5388): a row COUNT cannot, because a
    truncated page and a short fleet look identical.

    Returns ``None`` — never ``0`` — when the server did not state a number
    (header absent, or a ``*`` total, which is what PostgREST sends unless
    ``Prefer: count=exact`` was requested) or the value is unparseable. Callers
    must treat ``None`` as "could not be confirmed" and fail closed; collapsing
    it to ``0`` would report an empty fleet and PRUNE real orgs.
    """
    if not raw or "/" not in raw:
        return None
    total = raw.rsplit("/", 1)[1].strip()
    if not total or total == "*":
        return None
    try:
        return int(total)
    except ValueError:
        # A malformed/unknown total must NOT be mistaken for a count — the
        # caller's fail-closed branch keys on None.
        return None


def _build_postgrest_query_params(
    *,
    method: str,
    select: list[str] | None = None,
    filters: list[tuple[str, str, object]] | None = None,
    in_filter: tuple[str, Iterable[str]] | None = None,
    order: str | None = None,
    limit: int | None = None,
    on_conflict: str | None = None,
) -> dict[str, str]:
    """Build the PostgREST query parameter dict shared by execution and URL sizing.

    Groups repeated filter columns into a PostgREST ``and=(...)`` logic tree so
    a second condition on the same column never silently overwrites the first.
    """
    params: dict[str, str] = {}
    if select:
        params["select"] = ",".join(select)
    by_col: dict[str, list[tuple[str, object]]] = {}
    for col, op, value in filters or []:
        if col == "and":
            raise ValueError(
                "filter column 'and' collides with the PostgREST logic-"
                "tree key used to combine same-column conditions")
        by_col.setdefault(col, []).append((op, value))
    grouped: list[str] = []
    for col, conds in by_col.items():
        if len(conds) == 1:
            op, value = conds[0]
            params[col] = _encode(op, value)
        else:
            grouped.extend(
                f"{col}.{_encode(op, value, in_logic_tree=True)}"
                for op, value in conds)
    if grouped:
        params["and"] = f"({','.join(grouped)})"
    if in_filter is not None:
        if method != "GET":
            raise ValueError("in_filter is only supported for GET queries")
        in_col, in_vals = in_filter
        if in_col == "and" or in_col in by_col:
            raise ValueError(
                f"in_filter column {in_col!r} collides with filters")
        params[in_col] = _encode_in_list(in_vals)
    if order:
        params["order"] = order
    if limit is not None:
        params["limit"] = str(limit)
    if on_conflict:
        params["on_conflict"] = on_conflict
    return params


class SupabaseControlPlane:
    """PostgREST client for control-plane reads/writes (service role).

    Fail-closed: non-2xx responses and transport errors raise RuntimeError,
    so callers can never mistake an outage for "key not found" (a 401) or
    silently degrade to the registry. (Seam-level contract — the resolve
    caller may intentionally swallow an additive-read failure per #1096;
    base/deletion reads still raise.)
    """

    def __init__(self, url: str | None = None, service_key: str | None = None,
                 timeout: float = 5.0):
        self._url = (url or os.environ.get("SUPABASE_URL", "")).rstrip("/")
        self._key = service_key or _service_key()
        self._timeout = timeout
        if not self._url or not self._key:
            raise RuntimeError(
                "Supabase control plane not configured — SUPABASE_URL and a "
                "service-role key (SUPABASE_SERVICE_ROLE_KEY/SUPABASE_SERVICE_KEY) "
                "are required"
            )
        # Persistent client — one connection pool per control-plane instance
        # (created on first use via get_control_plane). Per-request clients
        # would pay a fresh TCP+TLS handshake on EVERY auth resolution
        # (resolve_api_key makes 2-3 queries per request; code-review P2,
        # PR #851). httpx.Client is safe for concurrent use.
        import httpx
        self._http = httpx.Client(timeout=self._timeout)

    def rpc(self, fn: str, body: dict | None = None, *,
            representation: bool = False) -> object | None:
        """Call a Postgres function via PostgREST RPC (#765 plan Task 8).

        ``POST {url}/rest/v1/rpc/{fn}`` with the service key and JSON body.
        Used by the writer flip for ``provision_org`` (the atomic
        orgs + org_memberships + api_keys upsert, migration 0010) — the
        agent-signup / register / org-create writers must NOT hand-roll
        three table writes when the RPC is one transaction.

        ``representation`` (#3665): the write lane wants ``return=minimal``
        (the default — no echo), but a SCALAR-returning read function has its
        body suppressed by that same header. ``representation=True`` sends
        ``Prefer: return=representation`` and returns the decoded JSON value
        (see :meth:`rpc_value`).

        Fail-closed contract (same as ``query``): non-2xx responses and
        transport errors raise RuntimeError. Uses the same persistent httpx
        client — never ``with self._http`` (httpx 0.28 closes externally-
        constructed clients on __exit__; re-review P0, PR #851).
        """
        from tortoise.hosted_coordination import write_headers

        url = f"{self._url}/rest/v1/rpc/{fn}"
        headers = {
            "apikey": self._key,
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            **({} if fn.startswith("hosted_lock_") else write_headers()),
            "Prefer": ("return=representation" if representation
                       else "return=minimal"),
        }
        try:
            import httpx  # noqa: F401
            started = time.perf_counter()
            try:
                resp = self._http.post(url, params={"select": "*"},
                                       headers=headers, json=body or {})
            finally:
                _record_client_call(started)
        except RuntimeError:
            raise
        except Exception as e:  # transport errors — fail closed
            raise RuntimeError(
                f"Supabase control-plane RPC failed ({fn}): {e}"
            ) from e
        if resp.status_code >= 300:
            # #1709 fixer P1: carry the PostgREST error body's "message"
            # (for a Postgres RAISE EXCEPTION it is the RAISE text, e.g.
            # "recover_team_key: token not found or revoked") so caller-side
            # code mappings (_RECOVER_ERROR_CODES / _CLAIM_ERROR_CODES) can
            # actually fire. The seam previously discarded the body and the
            # RuntimeError carried ONLY "HTTP 400" — every substring mapping
            # was dead in production (recover degraded to a 500 instead of
            # the uniform 422). Deliberately best-effort: a body that is not
            # JSON (or lacks "message") degrades to the old shape.
            detail = ""
            pg_code = None
            try:
                err = resp.json()
                if isinstance(err, dict):
                    pg_code = err.get("code")
                    detail = err.get("message") or ""
            except Exception:
                pass
            if pg_code == "PT503" and "x-hosted-lease" in headers:
                from tortoise.hosted_coordination import reject_stale_write

                reject_stale_write()
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(
                f"Supabase control-plane RPC failed ({fn}): "
                f"HTTP {resp.status_code}{suffix}"
            )
        if not resp.content:
            return None
        try:
            data = resp.json()
        except Exception as e:
            raise RuntimeError(
                f"Supabase control-plane bad RPC response ({fn}): {e}"
            ) from e
        # #3665: a scalar/array-returning RPC decodes to a bare JSON value
        # (a float, a text[] as a JSON array), NOT a dict. The value is
        # returned verbatim rather than coerced to None — coercion is what
        # made a scalar read indistinguishable from an empty one.
        return data

    def rpc_value(self, fn: str, body: dict | None = None):
        """Call a scalar-returning RPC and return its decoded value (#3665).

        The read counterpart of :meth:`rpc`. PostgREST returns a scalar /
        array-returning function's result as the bare JSON body (e.g. a
        number for ``double precision``, ``["a", "b"]`` for ``text[]``), so
        the decoded value IS the result — no unwrapping is applied here
        (guessing a wrapper shape would corrupt an array result).

        FAIL-CLOSED: transport/HTTP failures raise ``RuntimeError`` (from
        :meth:`rpc`); a body that cannot be decoded raises rather than
        reading as an empty result.
        """
        return self.rpc(fn, body, representation=True)

    def query(self, table: str, *, select: list[str] | None = None,
              filters: list[tuple[str, str, object]] | None = None,
              method: str = "GET", json_body: dict | None = None,
              order: str | None = None, limit: int | None = None,
              timeout: httpx.Timeout | float | None = None,
              on_conflict: str | None = None,
              resolution: str | None = None) -> list[dict]:
        """Run one PostgREST call. Returns row dicts; [] for PATCH/no rows.

        Thin wrapper over :meth:`query_with_total` that DISCARDS the row total,
        so every existing caller keeps its exact shape. Reach for
        ``query_with_total`` when you need to know whether the page you got was
        the WHOLE result set (#5388).

        ``on_conflict`` / ``resolution`` (#17566): PostgREST upsert controls for
        a POST. ``on_conflict="org_id,question_version"`` with
        ``resolution="ignore-duplicates"`` sends ``Prefer:
        resolution=ignore-duplicates`` so the INSERT becomes ``ON CONFLICT
        (...) DO NOTHING RETURNING ...`` — rows is empty on conflict.
        """
        rows, _total = self.query_with_total(
            table, select=select, filters=filters, method=method,
            json_body=json_body, order=order, limit=limit, timeout=timeout,
            on_conflict=on_conflict, resolution=resolution,
        )
        return rows

    def query_with_total(self, table: str, *, select: list[str] | None = None,
                         filters: list[tuple[str, str, object]] | None = None,
                         method: str = "GET", json_body: dict | None = None,
                         order: str | None = None, limit: int | None = None,
                         timeout: httpx.Timeout | float | None = None,
                         count_exact: bool = False,
                         on_conflict: str | None = None,
                         resolution: str | None = None,
                         in_filter: tuple[str, Iterable[object]] | None = None,
                         ) -> tuple[list[dict], int | None]:
        """Run one PostgREST call and return ``(rows, total)``.

        ``total`` is the SERVER's own count of matching rows, from the
        ``Content-Range`` header — the only way to tell a COMPLETE page from one
        PostgREST silently truncated at the deployment's ``max_rows`` cap
        (#5388). It is ``None`` when the server did not state a number (no
        ``Content-Range``, or a ``*`` total, which is what PostgREST returns
        unless ``count_exact`` is requested).

        ``count_exact=True`` sends ``Prefer: count=exact`` so the total is a
        real count rather than ``*``; it costs the server a COUNT over the
        filtered set, so it is opt-in and only the completeness-critical callers
        should ask for it. A ``None`` total means "the fleet could not be
        confirmed", NEVER "complete" — callers must fail closed on it.

        ⚠️ **The DELTA-PAGING CONTRACT is the caller's, and this method does not
        enforce it (round-6 review).** ``order`` and ``filters`` are opaque
        pass-throughs: a keyset caller (see ``hosted_api._iter_registered_orgs``)
        needs the server to apply a STABLE TOTAL ORDER on the cursor column and
        to apply the ``col gt value`` filter server-side, exactly and
        inclusively of neither boundary. This method asserts none of that, and
        it cannot — the guarantee lives in the RPC the request reaches. So a
        walk that certifies completeness rests on an assumption it can only
        PARTIALLY verify:

        * it checks each page is strictly ascending (`order` honoured per page);
        * it requires the walk to end on an EMPTY page, so a truncated page
          can never be the end signal;
        * it does NOT check that the order is monotonic ACROSS pages, because
          re-deriving the server's ordering in Python is not authoritative —
          the column's collation is the database's, not Python's.

        Cross-page monotonicity is therefore ASSUMED. A server that returns
        each page ordered yet skips or repeats a range between pages is not
        detectable here; the completeness guarantee for the destructive caller
        is only as strong as the server honouring ``ORDER BY``.

        Filters: (column, op, value) with ops ``eq``, ``neq``, ``is``
        (value None → ``col=is.null``), ``gt``, ``gte``, ``lt``, ``lte``.
        Raises RuntimeError on any failure.

        Filters may repeat a column. TWO OR MORE conditions on the same column
        are combined into one PostgREST ``and=(...)`` group — a flat query string
        carries one operator per column, so a second condition would otherwise
        silently REPLACE the first. A single condition keeps the plain flat form,
        so existing callers' requests are unchanged. A filter whose column is
        literally ``"and"`` raises ``ValueError``: it would collide with the
        logic-tree key this method writes. Values inside the group that carry a
        reserved character are quoted (see ``_LOGIC_TREE_RESERVED``).

        ``timeout`` (#2850/#2988): an optional PER-REQUEST override for the
        httpx call. ``None`` (the default) keeps the client-level timeout —
        i.e. today's behaviour for every normal caller. The health probe
        passes an explicit composed ``httpx.Timeout`` here, because the
        client's ``timeout=5.0`` is applied PER PHASE (connect / read / write
        / pool) rather than as a total deadline, so a multi-phase stall could
        outrun the coordinator's outer bound and strand the probe's worker
        thread (CPython #87185). NOTE ``timeout=None`` on httpx means "no
        timeout", so it is deliberately NOT forwarded.
        """
        url = f"{self._url}/rest/v1/{table}"
        params = _build_postgrest_query_params(
            method=method,
            select=select,
            filters=filters,
            in_filter=in_filter,
            order=order,
            limit=limit,
            on_conflict=on_conflict,
        )

        headers = {
            "apikey": self._key,
            "Authorization": f"Bearer {self._key}",
        }
        if method != "GET":
            from tortoise.hosted_coordination import write_headers

            headers.update(write_headers())
        if count_exact and method == "GET":
            # PostgREST answers `Content-Range: <first>-<last>/<total>`; without
            # count=exact the total half is `*`, which tells a caller nothing
            # about whether the page was truncated. Opt-in because it costs the
            # server a COUNT over the filtered set.
            headers["Prefer"] = "count=exact"
        try:
            import httpx  # noqa: F401
            # NOTE: do NOT use `with self._http as client:` here — for a
            # client constructed OUTSIDE the context manager, __exit__ CLOSES
            # it (httpx 0.28.1: "Cannot reopen a client instance, once it has
            # been closed"). resolve_api_key makes 2-3 queries per request;
            # the second would raise and kill every auth resolution. Direct
            # method calls on the persistent client are the documented pattern
            # (re-review P0, PR #851).
            # A per-request timeout is forwarded ONLY when supplied — httpx
            # reads ``timeout=None`` as "disable timeouts".
            req_kwargs = {} if timeout is None else {"timeout": timeout}
            started = time.perf_counter()
            try:
                if method == "GET":
                    resp = self._http.get(url, params=params, headers=headers,
                                          **req_kwargs)
                elif method == "PATCH":
                    headers["Content-Type"] = "application/json"
                    # return=representation when a select is given → the caller
                    # sees the UPDATED rows ([] when the WHERE matched nothing),
                    # enabling atomic conditional claims (single UPDATE ... WHERE
                    # + rowcount via body, PR #1264 review P2).
                    headers["Prefer"] = ("return=representation" if select
                                          else "return=minimal")
                    resp = self._http.patch(url, params=params, headers=headers,
                                            json=json_body or {}, **req_kwargs)
                elif method == "POST":
                    headers["Content-Type"] = "application/json"
                    prefer_parts = ["return=representation"]
                    if resolution in ("ignore-duplicates", "merge-duplicates"):
                        prefer_parts.append(f"resolution={resolution}")
                    headers["Prefer"] = ",".join(prefer_parts)
                    resp = self._http.post(url, params=params, headers=headers,
                                           json=json_body or {}, **req_kwargs)
                elif method == "DELETE":
                    # PostgREST row delete (service role). Only used by the
                    # post-grace hard-delete purge (#302) and conditional
                    # connector deletes — soft paths PATCH.
                    headers["Prefer"] = ("return=representation" if select
                                          else "return=minimal")
                    resp = self._http.delete(url, params=params, headers=headers,
                                             **req_kwargs)
                else:
                    raise ValueError(f"unsupported method {method!r}")
            finally:
                _record_client_call(started)
        except RuntimeError:
            raise
        except Exception as e:  # transport errors — fail closed
            raise RuntimeError(
                f"Supabase control-plane query failed ({table}): {e}"
            ) from e
        if resp.status_code >= 300:
            pg_code = None
            try:
                err_body = resp.json() if resp.content else None
                if isinstance(err_body, dict) and err_body.get("code"):
                    pg_code = str(err_body["code"])
            except Exception:
                pass
            if pg_code == "PT503" and "x-hosted-lease" in headers:
                from tortoise.hosted_coordination import reject_stale_write

                reject_stale_write()
            err = RuntimeError(
                f"Supabase control-plane query failed ({table}): "
                f"HTTP {resp.status_code}"
            )
            err.status_code = resp.status_code  # type: ignore[attr-defined]
            err.pg_code = pg_code  # type: ignore[attr-defined]
            raise err
        # ``getattr`` because a response double (and any non-httpx transport) may
        # not carry ``headers`` — an AttributeError here would be swallowed by
        # the callers' best-effort ``except`` and silently degrade a COMPLETE
        # enumeration to an empty one, i.e. a fail-OPEN hole exactly where this
        # change is supposed to fail closed.
        _hdrs = getattr(resp, "headers", None)
        total = _content_range_total(
            _hdrs.get("Content-Range") if hasattr(_hdrs, "get") else None)
        if not resp.content:
            return [], total
        try:
            data = resp.json()
        except Exception as e:
            raise RuntimeError(
                f"Supabase control-plane bad response ({table}): {e}"
            ) from e
        return (data if isinstance(data, list) else [data]), total

    def query_all(self, table: str, *, select: list[str] | None = None,
                  filters: list[tuple[str, str, object]] | None = None,
                  cursor: str = "id",
                  page_size: int = PAGE_READ_SIZE,
                  max_pages: int = PAGE_READ_MAX_PAGES,
                  timeout: httpx.Timeout | float | None = None,
                  ) -> tuple[list[dict], bool]:
        """Walk EVERY row matching ``filters``; return ``(rows, complete)``.

        #4038. The single-page :meth:`query` cannot count a busy tenant: a full
        page is only a LOWER BOUND, so every caller that needs a real count
        had to either refuse (the activation scorecard's stage 4 read did) or
        assume the page was the whole set. This is the seam for the first.

        KEY, and chosen over ``offset``/``Range`` paging deliberately:

        * **Keyset, not offset.** ``offset`` paginates a MOVING window. The
          filter here is on ``created_at``, so rows are still being written
          INTO the window while the walk runs; a concurrent INSERT shifts
          every later page by one, so one row is served TWICE and an original
          is SKIPPED. Additive counts then over-count the duplicate and
          under-count the skipped row, with no signal at all — the walk still
          ends on an empty page and certifies. The cursor is the LAST cursor
          value we SAW, which no concurrent write can move, and ``cursor`` must
          therefore name a UNIQUE, IMMUTABLE column (the default ``id``).
        * **An EMPTY page is the only sound end-of-walk signal.** A page
          shorter than ``page_size`` is NOT: it is indistinguishable from a
          deployment whose ``db-max-rows`` (or a proxy's) caps responses below
          our request — the exact silent under-count class #5388 fixed one
          layer down. So a short page continues the walk.
        * **The server total may only DOWNGRADE.** ``count_exact`` is asked for
          on the first page only, and a walk that reached an empty page but
          walked FEWER distinct rows than the server said it would is refused.
          The total is a page-1 SNAPSHOT (concurrent inserts pass it), so it
          can never promote a walk that did not reach an empty page — see
          ``_iter_registered_orgs``, which this mirrors.

        ``complete`` is the certificate. It is True ONLY when the walk reached
        an empty page AND the server's own count (when it stated one) was met.
        ``False`` means ``rows`` is a LOWER BOUND: never publish it as a count.
        Failures RAISE (``RuntimeError``) rather than returning a short list —
        an outage is not an incomplete result, and a caller that fails closed
        on an outage must not receive something that looks like data.

        ``cursor`` must be in ``select`` when ``select`` is given: the cursor
        value of the page's last row is what continues the walk, and a walker
        that silently added the column would change the row shape its caller
        asked for.
        """
        if select is not None and cursor not in select:
            raise ValueError(
                f"query_all: select must include the cursor column {cursor!r} "
                "— the cursor is read from the rows to continue the walk")
        if page_size < 1 or max_pages < 1:
            raise ValueError(
                "query_all: page_size and max_pages must both be >= 1")

        # Prefer the total-aware read; a seam double that predates it can still
        # WALK (it honours the cursor filter either way) — it simply cannot
        # state a total, which is the documented no-total case. Same dispatch
        # as ``_iter_registered_orgs``, so both walkers degrade identically.
        _total_aware = getattr(self, "query_with_total", None)
        if callable(_total_aware):
            def _read_page(page_filters, asked_for_count):
                return _total_aware(
                    table, select=select, filters=page_filters, order=cursor,
                    limit=page_size, timeout=timeout,
                    count_exact=asked_for_count)
        else:
            def _read_page(page_filters, asked_for_count):
                return self.query(
                    table, select=select, filters=page_filters, order=cursor,
                    limit=page_size, timeout=timeout), None

        rows: list[dict] = []
        seen: set = set()
        total: int | None = None
        exhausted = False
        last_cursor: object | None = None
        for _ in range(max_pages):
            page_filters = list(filters or [])
            if last_cursor is not None:
                page_filters.append((cursor, "gt", last_cursor))
            # The total is a property of the FILTER, not of the page, so one
            # exact count is enough — and a later, cursor-filtered page would
            # state the REMAINDER instead. Only page 1 may state the fleet.
            asked_for_count = last_cursor is None
            page, page_total = _read_page(page_filters or None,
                                          asked_for_count)
            if not isinstance(page, list):
                raise RuntimeError(
                    f"Supabase control-plane query_all ({table}): the store "
                    f"returned {type(page).__name__}, not a list of rows")
            if asked_for_count and page_total is not None:
                total = page_total
            if not page:
                # THE sound end-of-walk signal (see the docstring).
                exhausted = True
                break
            cursors = [r.get(cursor) if isinstance(r, dict) else None
                       for r in page]
            # Every element is KEPT, mapping or not: a non-mapping element is a
            # row the caller must be able to SEE (the activation scorecard's
            # fold counts it as unclassifiable, which makes its count a lower
            # bound) — what it cannot be is a CURSOR. A cursor is unique, so
            # re-serving one is not progress: the set published here is the
            # same SET the certificate counts (first occurrence wins, order
            # preserved — ``_iter_registered_orgs``'s rule). Kept BEFORE the
            # advance checks below, so a page the walk cannot ADVANCE from is
            # still returned to a best-effort caller.
            for row, value in zip(page, cursors, strict=True):
                if value:
                    if value in seen:
                        continue
                    seen.add(value)
                rows.append(row)
            advanceable = [c for c in cursors if c]
            if not advanceable:
                # Not one row carried a usable cursor, so the walk cannot move
                # and CANNOT certify — fall out rather than re-request page 1
                # until the cap. A falsy id is not a filter (`id > None` is a
                # restart), so certification is refused, not faked.
                break
            # The page must be STRICTLY ascending on the cursor, or the server
            # did not honour ``order``: `page[-1]` would then not be the page
            # maximum, the next cursor would step OVER rows that were never
            # served, and the walk would still end on an empty page and report
            # COMPLETE. Refusing to certify is the only correct response, and
            # this is the one place that can check it.
            if any(a >= b for a, b in itertools.pairwise(advanceable)):
                break
            max_cursor = advanceable[-1]
            if last_cursor is not None and max_cursor <= last_cursor:
                # We asked for `cursor > last_cursor` and got nothing above it:
                # the filter was not applied. The cursor cannot advance, so the
                # walk would serve the same page until the cap — stop now, and
                # do not certify.
                break
            last_cursor = max_cursor
        complete = exhausted and (total is None or len(seen) >= total)
        return rows, complete

    def query_by_ids(
        self,
        table: str,
        column: str,
        ids: Iterable[str],
        *,
        select: list[str] | None = None,
        filters: list[tuple[str, str, object]] | None = None,
        cursor: str = "id",
        chunk_size: int = 100,
        max_url_chars: int = 2048,
        page_size: int = PAGE_READ_SIZE,
        max_pages: int = PAGE_READ_MAX_PAGES,
        timeout: httpx.Timeout | float | None = None,
    ) -> tuple[list[dict], bool]:
        """Fetch rows whose ``column`` is in ``ids`` using bounded DB-filtered chunks.

        Each chunk stays within ``chunk_size`` items and ``max_url_chars`` encoded
        query bytes, and keyset-paginates over ``cursor`` so callers neither
        trigger N+1 queries nor scan an entire global table.
        """
        if select is not None and cursor not in select:
            raise ValueError(
                f"query_by_ids: select must include the cursor column {cursor!r} "
                "— the cursor is read from the rows to continue the walk")
        if chunk_size < 1 or page_size < 1 or max_pages < 1:
            raise ValueError(
                "query_by_ids: chunk_size, page_size, and max_pages must be >= 1")
        unique_ids = sorted({v for v in ids if isinstance(v, str) and v})
        if not unique_ids:
            return [], True

        import collections

        import httpx

        base_filters = list(filters or [])

        def _encoded_page_query_len(
            page_filters: list[tuple[str, str, object]],
            candidate: list[str],
        ) -> int:
            params = _build_postgrest_query_params(
                method="GET",
                select=select,
                filters=page_filters or None,
                in_filter=(column, candidate),
                order=cursor,
                limit=page_size,
            )
            return len(httpx.URL("http://localhost", params=params).query)

        # Enforce `max_url_chars` strictly on every singleton item up front so
        # `query_by_ids` never silently emits an over-budget URL.
        for item in unique_ids:
            single_len = _encoded_page_query_len(base_filters, [item])
            if single_len > max_url_chars:
                raise ValueError(
                    f"query_by_ids: single item exceeds max_url_chars "
                    f"({single_len} > {max_url_chars} encoded query bytes)")

        # Reserve cursor headroom when packing multi-item chunks for
        # `cursor != column`, while falling back to `base_filters` if the
        # probe itself would exceed a tight caller budget. Continuation pages
        # also re-verify against the actual cursor and split dynamically.
        sizing_filters = list(base_filters)
        if cursor != column:
            probe_filters = [*base_filters, (cursor, "gt", "0" * 128)]
            if _encoded_page_query_len(probe_filters, [unique_ids[0]]) <= max_url_chars:
                sizing_filters = probe_filters

        chunks: list[list[str]] = []
        cur_chunk: list[str] = []
        for item in unique_ids:
            if cur_chunk and (
                len(cur_chunk) >= chunk_size
                or _encoded_page_query_len(sizing_filters, [*cur_chunk, item]) > max_url_chars
            ):
                chunks.append(cur_chunk)
                cur_chunk = []
            cur_chunk.append(item)
        if cur_chunk:
            chunks.append(cur_chunk)

        rows: list[dict] = []
        seen: set = set()
        pages_used = 0
        if cursor == column:
            for chunk in chunks:
                chunk_seen: set = set()
                chunk_total: int | None = None
                chunk_exhausted = False
                remaining = list(chunk)
                while remaining and pages_used < max_pages:
                    actual_len = _encoded_page_query_len(base_filters, remaining)
                    if actual_len > max_url_chars:
                        raise ValueError(
                            f"query_by_ids: query ({actual_len} bytes) exceeds "
                            f"max_url_chars ({max_url_chars})")
                    pages_used += 1
                    asked_for_count = (
                        chunk_total is None and len(remaining) == len(chunk)
                    )
                    page, page_total = self.query_with_total(
                        table, select=select, filters=filters,
                        in_filter=(column, remaining), order=cursor,
                        limit=page_size, timeout=timeout,
                        count_exact=asked_for_count)
                    if not isinstance(page, list):
                        raise RuntimeError(
                            f"Supabase control-plane query_by_ids ({table}): "
                            f"the store returned {type(page).__name__}, not a list")
                    if asked_for_count and page_total is not None:
                        chunk_total = page_total
                    if not page:
                        chunk_exhausted = True
                        break
                    cursors = [r.get(cursor) if isinstance(r, dict) else None
                               for r in page]
                    for row, value in zip(page, cursors, strict=True):
                        if value:
                            if value in seen:
                                continue
                            seen.add(value)
                            chunk_seen.add(value)
                        rows.append(row)
                    advanceable = [c for c in cursors if c]
                    if not advanceable or any(
                            a >= b for a, b in itertools.pairwise(advanceable)):
                        break
                    if chunk_total is not None and len(chunk_seen) >= chunk_total:
                        chunk_exhausted = True
                        break
                    max_cursor = advanceable[-1]
                    remaining = [v for v in remaining if v > max_cursor]
                    if not remaining:
                        chunk_exhausted = True
                        break
                if not chunk_exhausted or (
                        chunk_total is not None and len(chunk_seen) < chunk_total):
                    return rows, False
            return rows, True

        # Track every server-stated `count_exact` obligation across arbitrary
        # continuation splits: when a chunk splits after receiving a page-1
        # total, all descendant sub-chunks inherit the parent group tracker so
        # a truncated continuation can never certify fewer rows than promised.
        all_groups: list[dict] = []
        pending: collections.deque[
            tuple[list[str], object | None, tuple[dict, ...]]
        ] = collections.deque((chunk, None, ()) for chunk in chunks)
        while pending:
            chunk, resume_cursor, ancestor_groups = pending.popleft()
            chunk_seen = set()
            chunk_total = None
            chunk_exhausted = False
            active_groups: tuple[dict, ...] = ancestor_groups
            last_cursor: object | None = resume_cursor
            first_page_of_chunk = True
            while pages_used < max_pages:
                page_filters = list(base_filters)
                if last_cursor is not None:
                    page_filters.append((cursor, "gt", last_cursor))
                actual_len = _encoded_page_query_len(page_filters, chunk)
                if actual_len > max_url_chars:
                    if len(chunk) > 1:
                        mid = len(chunk) // 2
                        pending.appendleft((chunk[mid:], last_cursor, active_groups))
                        pending.appendleft((chunk[:mid], last_cursor, active_groups))
                        chunk_exhausted = True
                        chunk_total = None
                        break
                    raise ValueError(
                        f"query_by_ids: continuation query ({actual_len} bytes) "
                        f"exceeds max_url_chars ({max_url_chars}) for cursor {cursor!r}")
                pages_used += 1
                asked_for_count = first_page_of_chunk
                first_page_of_chunk = False
                page, page_total = self.query_with_total(
                    table, select=select, filters=page_filters or None,
                    in_filter=(column, chunk), order=cursor,
                    limit=page_size, timeout=timeout,
                    count_exact=asked_for_count)
                if not isinstance(page, list):
                    raise RuntimeError(
                        f"Supabase control-plane query_by_ids ({table}): "
                        f"the store returned {type(page).__name__}, not a list")
                if asked_for_count and page_total is not None:
                    chunk_total = page_total
                    own_group: dict = {"seen": set(), "total": page_total}
                    all_groups.append(own_group)
                    active_groups = (*ancestor_groups, own_group)
                if not page:
                    chunk_exhausted = True
                    break
                cursors = [r.get(cursor) if isinstance(r, dict) else None
                           for r in page]
                for row, value in zip(page, cursors, strict=True):
                    if value:
                        for grp in active_groups:
                            grp["seen"].add(value)
                        if value in seen:
                            continue
                        seen.add(value)
                        chunk_seen.add(value)
                    rows.append(row)
                advanceable = [c for c in cursors if c]
                if not advanceable or any(
                        a >= b for a, b in itertools.pairwise(advanceable)):
                    break
                max_cursor = advanceable[-1]
                if last_cursor is not None and max_cursor <= last_cursor:
                    break
                if chunk_total is not None and len(chunk_seen) >= chunk_total:
                    chunk_exhausted = True
                    break
                last_cursor = max_cursor
            if not chunk_exhausted or (
                    chunk_total is not None and len(chunk_seen) < chunk_total):
                return rows, False
        if any(len(grp["seen"]) < grp["total"] for grp in all_groups):
            return rows, False
        return rows, True


# ── Singleton ──────────────────────────────────────────────────────────────

_control_plane: SupabaseControlPlane | None = None


def get_control_plane() -> SupabaseControlPlane:
    """Lazy process-wide control-plane client (tests monkeypatch this)."""
    global _control_plane
    if _control_plane is None:
        _control_plane = SupabaseControlPlane()
    return _control_plane


# ── Abuse store seam (#308) ─────────────────────────────────────────────────

_abuse_store = None


_REGISTRY_ABUSE_FIELDS = {"suspended_at", "flagged_at"}


def _registry_abuse_write(org_id: str, field: str, value) -> None:
    """Durable selfhost enforcement (scoping delta 4, code-review P1 fix):
    write ONE suspension/staging field onto the registry Org node so the
    auth seams' prop reads actually reject. Field-scoped (never both props
    at once) so concurrent flag/suspend writes cannot clobber each other
    (code-review P2). Lazy hosted_api import — the hosted_api→
    supabase_control import direction forbids module-level use."""
    if field not in _REGISTRY_ABUSE_FIELDS:
        raise ValueError(f"not an abuse state field: {field!r}")
    from tortoise import hosted_api as _ha
    sdk = _ha._make_sdk(namespace="registry")
    sdk._get_registry().query(
        f"MATCH (t:Team {{id: $id}}) SET t.{field} = $value",
        params={"id": org_id, "value": value},
    )


def _registry_abuse_read(org_id: str) -> dict:
    """The READ half of ``_registry_abuse_write`` (#4874 review P2): the
    durable enforcement props on the registry Team node, read exactly the way
    ``GET /v1/team`` reads them (the same MATCH, the same two props).

    This exists because the in-process ``MemoryAbuseStore`` dicts are NOT a
    source ``/v1/team`` shares: they are per-process and empty after a restart,
    so an operator read built on them answers "active" for an org whose chip
    says "flagged". Reading the props instead makes the two agree by sharing a
    source rather than by sharing an expression. ``found: False`` distinguishes
    "no such org" from "exists and is clean".

    Raises on a registry failure so the caller can render it as unknown state
    (never as a clean org). Lazy hosted_api import — same direction rule as the
    write half."""
    from tortoise import hosted_api as _ha
    sdk = _ha._make_sdk(namespace="registry")
    rows = sdk._get_registry().query(
        "MATCH (t:Team {id: $id}) RETURN t.flagged_at, t.suspended_at",
        params={"id": org_id},
    ).result_set
    if not rows:
        return {"found": False, "flagged_at": None, "suspended_at": None}
    flagged_at, suspended_at = rows[0]
    return {"found": True, "flagged_at": flagged_at,
            "suspended_at": suspended_at}


def get_abuse_store():
    """Lazy abuse-event store (tests monkeypatch this, mirroring
    get_control_plane). Supabase mode → durable SupabaseAbuseStore; registry
    mode → MemoryAbuseStore with registry-write + registry-read callbacks so
    enforcement is durable in selfhost too AND a read of that state sees the
    same props ``/v1/team`` renders (#4874; R2 session-mint under-counting
    remains the documented registry degradation)."""
    global _abuse_store
    if _abuse_store is None:
        from tortoise.abuse import MemoryAbuseStore, SupabaseAbuseStore
        if is_supabase_enabled():
            _abuse_store = SupabaseAbuseStore(get_control_plane())
        else:
            _abuse_store = MemoryAbuseStore(
                registry_write=_registry_abuse_write,
                registry_read=_registry_abuse_read)
    return _abuse_store


# ── Shared resolution logic (REST + MCP single source of truth) ────────────

def _parse_ts(value) -> datetime | None:
    """Parse a PostgREST/registry timestamp into an aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017
    return parsed


_DRIFT_PG_CODES = frozenset({"42703", "PGRST204"})
_PGRST_CODE_RE = re.compile(r"\bPGRST\d{3}\b")


def _is_schema_drift_error(exc: Exception) -> bool:
    """True when ``exc`` reflects a missing-column PostgREST/PG schema drift
    (PGRST204 / 42703 — or a bare synthetic HTTP 400 carrying no specific
    non-drift code), as opposed to a query syntax error (PGRST100), constraint
    violation, or transient 5xx/timeout/network error."""
    pg_code = getattr(exc, "pg_code", None)
    if pg_code is not None:
        return pg_code in _DRIFT_PG_CODES
    msg = str(exc)
    found_pgrst = _PGRST_CODE_RE.findall(msg)
    if found_pgrst:
        return any(code in _DRIFT_PG_CODES for code in found_pgrst)
    if getattr(exc, "status_code", None) == 400:
        return True
    return ("HTTP 400" in msg or "42703" in msg or "does not exist" in msg)


def _orgs_row_fail_soft(cp, org_id: str, *, select: list[str],
                         additive_tiers: list[list[str]]) -> dict | None:
    """Orgs row with fail-soft additive columns (#1096).

    Primary query selects base+additive (one round-trip). When it raises —
    a missing additive column → PostgREST HTTP 400, whose body carries EITHER
    ``PGRST204`` (a column missing from its schema cache) OR PostgreSQL's own
    ``42703`` — retry progressively dropping the additive TIERS (newest
    migration first: tier[0] dropped first), padding the dropped tier's fields
    to safe defaults. For ``auto_inject`` (#15816), a NON-DRIFT failure
    (5xx/timeout/connection) stamps ``AUTO_INJECT_UNREADABLE`` instead of
    ``None`` so ``/v1/context?intent=auto`` fails closed rather than bypassing
    Org-OFF.
    """
    additive = [c for tier in additive_tiers for c in tier]
    additive_defaults: dict[str, object] = {c: None for c in additive}
    _memo_row = _memo_org_row_get(cp, org_id, list(select))
    if _memo_row is not None:
        return {**additive_defaults, **_memo_row}
    # Retry ladder: full select → drop tier[0] → drop tier[0..1] → … → base.
    last_exc: Exception | None = None
    auto_inject_non_drift = False
    for k in range(len(additive_tiers) + 1):
        dropped = {c for tier in additive_tiers[:k] for c in tier}
        attempt_select = [c for c in select if c not in dropped]
        try:
            rows = cp.query("organizations", select=attempt_select,
                            filters=[("id", "eq", org_id)])
            break
        except Exception as e:
            last_exc = e
            if (k < len(additive_tiers)
                    and "auto_inject" in additive_tiers[k]
                    and not _is_schema_drift_error(e)):
                auto_inject_non_drift = True
            if not dropped:
                _logger.warning(
                    "teams read failed (select=%s) — retrying with "
                    "the newest additive tier dropped (%s); a missing "
                    "additive column degrades, a missing base/deletion "
                    "column fails closed (%s)",
                    select,
                    additive_tiers[0] if additive_tiers else None, e)
            elif set(additive) <= dropped:
                # Terminal rung — the for-else below logs the single fatal
                # WARNING and raises; log nothing here to avoid a duplicate.
                pass
            else:
                _logger.warning(
                    "teams read failed (select=%s) — retrying with "
                    "the next additive tier dropped (%s): %s",
                    select, additive_tiers[k], e)
    else:
        assert last_exc is not None
        _logger.warning(
            "teams base-only read failed (select=%s) — "
            "fail-closed (missing base column or control-plane outage): %s",
            [c for c in select if c not in additive], last_exc)
        raise last_exc
    if not rows:
        return None
    if auto_inject_non_drift and "auto_inject" in additive_defaults:
        additive_defaults["auto_inject"] = AUTO_INJECT_UNREADABLE
    _memo_org_row_put(cp, org_id, rows[0])
    return {**additive_defaults, **rows[0]}


def resolve_api_key(cp, token: str) -> dict | None:
    """Resolve a ``tt_`` token against Supabase. None = not found/rejected.

    Order (plan P1-1/P1-2):
    1. ``api_keys`` by lookup_hash (unique index — O(1)). Reject when
       ``revoked_at`` is set (AUTHORITATIVE — a revoked twin rejects even
       when the org_memberships row is active) or ``expires_at`` passed
       (#742 semantics).
    2. ``org_memberships`` by lookup_hash AND status='active' (long-lived
       keys; bootstrap/recovery session keys only exist in api_keys).
    3. tier/quota from the ``teams`` row.

    Fail-closed: a control-plane error raises (RuntimeError) — it never
    returns None (401) and never falls back to the registry. EXCEPTION
    (#1096): a failure of the additive orgs read (0015 suspended_at/
    flagged_at — separately-migrated columns) degrades to safe defaults
    (un-suspended/un-flagged) and is logged at WARNING; the drift-safe
    base read still raises on failure (a broken orgs table never
    authenticates).

    Returns the same dict shape as the registry get_current_org path
    (org_id, key_id, tier, max_users, max_graphs, max_points, max_api_keys,
    max_sessions — always None: unlimited, #4010) plus additive metadata
    (key_prefix/created_via/created_by)
    plus the C1 tenancy fields (graph_id, graph_namespace, scopes,
    legacy_full_access, delegation_depth, created_by_key_id).
    """
    from tortoise.auth import lookup_hash

    now = datetime.now(UTC)
    h = lookup_hash(token)
    org_id = key_id = created_via = created_by = key_prefix = None
    # C1 (#2110) tenancy fields — initialized BEFORE the row branch so the
    # membership path (no api_keys row) resolves safe defaults. A
    # membership-path key has no scopes/delegation → full legacy access,
    # matching today's behavior.
    graph_id = None
    scopes: list = []
    delegation_depth = None
    created_by_key_id = None
    legacy_full_access = True
    graph_namespace = None
    graph_is_default = False
    tenancy_unreadable = False
    _agent_holder = None
    read_scope_mode = "legacy"
    read_graph_ids: list[str] = []

    # api_keys read (step 1): "enabled" is an additive column
    # (20260813000005, #1148 — dashboard key-login toggle). A schema one
    # migration behind 400s on it; fail soft to the pre-#1148 default
    # (enabled), never take down all auth (#1096). Accepted-by-scope: the
    # error-blind seam swallows ANY combined-read failure (drift or a
    # transient base-ok/additive-fail error) — a stored enabled=False key
    # re-authenticates for the degrade duration (same fail-open class as
    # the orgs ladder; documented in the #1096 plan). The base api_keys
    # columns (0007) stay fail-closed: a failure of the base-only retry
    # propagates.
    #
    # C1: graph_id/scopes/delegation_depth/created_by_key_id join the
    # combined read as a SECOND additive tier (20260901000001). The retry
    # ladder drops NEWEST-FIRST (mirrors the orgs _orgs_row_fail_soft
    # pattern): a pre-C1 schema (C1 columns absent, enabled present) 400s
    # the combined select → retry base+enabled (C1 defaults hold) → only a
    # pre-20260813000005 schema drops enabled too (the pre-existing
    # accepted fail-open class). Never drop an OLDER gate to serve a
    # NEWER drift (history review P1: #1705 round-1 rejected stacking
    # additive columns on the auth read without their own rung).
    _API_KEY_ADDITIVE_C1_TIER = [
        "graph_id", "scopes", "delegation_depth", "created_by_key_id",
    ]
    _API_KEY_READ_SCOPE_TIER = ["read_scope_mode", "read_graph_ids"]
    _API_KEY_BASE_SELECT = ["id", "org_id", "key_prefix", "created_via",
                            "created_by", "expires_at", "revoked_at"]
    _API_KEY_LADDERS = [
        (_API_KEY_BASE_SELECT + ["enabled"] + _API_KEY_ADDITIVE_C1_TIER  # noqa: RUF005
         + _API_KEY_READ_SCOPE_TIER + ["owner_user_id"],
         "owner_user_id", "migration 20261227010000", False),
        (_API_KEY_BASE_SELECT + ["enabled"] + _API_KEY_ADDITIVE_C1_TIER  # noqa: RUF005
         + _API_KEY_READ_SCOPE_TIER,
         "asymmetric read-scope columns", "migration 20261225000000", False),
        (_API_KEY_BASE_SELECT + ["enabled"] + _API_KEY_ADDITIVE_C1_TIER,  # noqa: RUF005
         "additive C1 columns", "migration 20260901000001", False),
        (_API_KEY_BASE_SELECT + ["enabled"],  # noqa: RUF005
         "additive 'enabled'", "migration 20260813000005", True),
        (_API_KEY_BASE_SELECT, None, None, True),
    ]
    rows = None
    _last_drift = None
    for _sel, _dropped, _mig, _missing_tenancy in _API_KEY_LADDERS:
        try:
            rows = cp.query("api_keys", select=_sel,
                            filters=[("lookup_hash", "eq", h)])
            # Rung 4+ (pre-C1 schema): tenancy fields could not be read on
            # this rung, so mark it — a login exchange must not trust the
            # legacy defaults during a pre-C1 drift window (#17314).
            tenancy_unreadable = _missing_tenancy
            break
        except Exception as e:
            if not _is_schema_drift_error(e):
                raise
            _last_drift = e
            if _dropped is not None:
                _logger.warning(
                    "api_keys schema drift — retrying without %s; is %s applied?",
                    _dropped, _mig)
            else:
                _logger.warning(
                    "api_keys base-only read failed with schema drift")
    if rows is None:
        assert _last_drift is not None
        raise _last_drift
    if rows:
        row = rows[0]
        if row.get("revoked_at") is not None:
            # P1-2: api_keys.revoked_at is the revocation source of truth.
            return None
        if row.get("enabled") is False:
            # #1148: a disabled key stops authenticating (per-key toggle;
            # re-enable anytime). Hashes-only stored — same reject path as
            # revoked, distinct reason for the 401 detail.
            return None
        expires_at = _parse_ts(row.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            # #742: expired keys must NOT authenticate.
            return None
        org_id = row["org_id"]
        key_id = row["id"]
        created_via = row.get("created_via")
        created_by = row.get("created_by")
        from tortoise.team_permissions import key_holder_user_id
        _agent_holder = key_holder_user_id(row)
        key_prefix = row.get("key_prefix")
        # C1 (#2110): tenancy fields from the api_keys row. Safe defaults on
        # any additive-read degrade (pre-C1 schema → the base-only fallback
        # above leaves these unset → the initals at the top hold).
        graph_id = row.get("graph_id")
        scopes = row.get("scopes") or []
        delegation_depth = row.get("delegation_depth")
        created_by_key_id = row.get("created_by_key_id")
        _raw_mode = row.get("read_scope_mode")
        _raw_ids = row.get("read_graph_ids")
        if _raw_mode is None:
            _raw_mode = "legacy"
        if _raw_ids is None:
            _raw_ids = []
        from tortoise.key_permissions import normalize_read_scope_fields
        try:
            read_scope_mode, read_graph_ids = normalize_read_scope_fields(
                _raw_mode, _raw_ids)
        except ValueError as e_scope:
            raise RuntimeError(
                f"api_keys read scope malformed — fail-closed: {e_scope}") from e_scope
        # #8694: a DELEGATED key is authorized by inheritance, so an ancestor
        # that is revoked (or attests nothing) takes this branch down WITH it
        # — at RESOLUTION, not merely out of a listing. This is the gate that
        # makes every revoke path cascade, and REST ``get_current_org`` + MCP
        # ``OrgResolutionMiddleware`` both resolve through this function, so a
        # single check closes both lanes. A directly-minted key has a NULL
        # lineage and pays no extra round-trip.
        if created_by_key_id is not None and not key_lineage_live(
                cp, created_by_key_id):
            return None
        # D2 (epic key model): legacy full-access = owner-minted (deleg NULL)
        # with an empty allowlist — every pre-C1 key matches (E2E-5 zero
        # migration); a MINTED key (deleg=0) with empty scopes is a no-op
        # key, never full access. C5 enforces this flag; C1 reports it.
        legacy_full_access = (delegation_depth is None) and (scopes == [])
    else:
        memberships = cp.query(
            "org_memberships",
            select=["org_id"],
            filters=[("lookup_hash", "eq", h), ("status", "eq", "active")],
        )
        if not memberships:
            return None  # registry-only key → nothing resolves (E2E-7-negative)
        org_id = memberships[0]["org_id"]

    org_row = _orgs_row_fail_soft(
        cp, org_id, select=_QUOTA_SELECT,
        additive_tiers=list(_ORG_ADDITIVE_TIERS))
    if org_row is None:
        # Key's org vanished — fail closed (401), never authenticate.
        return None

    # #1082 PR2: anon-ceiling derivation at the auth boundary — an
    # unclaimed zero-email org resolves to the reduced ``anon`` tier until
    # claimed (owner user_id linked). Fail-open to stored tier on error.
    from tortoise.quota import coerce_limit, derived_tier
    base_tier = derived_tier({**org_row, "id": org_id})
    # #8893: lazy grace resolution at the auth boundary (plan 310 §2):
    # past_due past grace_until degrades the effective tier to free. The
    # stored caps were written at the paid tier by apply_limits, so a
    # degraded read must override them with the free tier's limits (same
    # read-time shape as the anon ceiling below) or the degrade would be
    # inert.
    from tortoise.billing import effective_tier
    tier = effective_tier({**org_row, "tier": base_tier})
    if base_tier == "anon" and tier == "free":
        # #8893: the grace degrade must never lift the anon ceiling.
        tier = base_tier
    grace_degraded = tier != base_tier
    from tortoise.pricing import tier_limits
    lim = tier_limits(tier)
    anon_override = tier == "anon"  # #1082 PR2: stored caps were minted at
    # free values (agent_signup provisions tier='free' columns); when the
    # unclaimed-owner predicate derives anon, override read-time with the
    # reduced anon tier values — never leave free caps on an anon org.
    cap_override = anon_override or grace_degraded
    max_users = org_row.get("max_users")
    max_graphs = org_row.get("max_graphs")
    # #1859 P3-2: honor the max_points column (points-cap override,
    # migration 20260817000001) with graph_size_cap fallback — mirror
    # import_org's precedence instead of reading graph_size_cap only.
    max_points = org_row.get("max_points")
    if max_points is None:
        max_points = org_row.get("graph_size_cap")
    # #1148: dashboard key-login acceptance — normalized BEFORE the dict so
    # a None (additive-read degrade, #1096) becomes the safe default True
    # (the column is NOT NULL DEFAULT true; a drifted schema must not 403
    # key-auth management for orgs that never disabled it). A stored False
    # is carried as-is (the gate stays closed).
    _dkl = org_row.get("dashboard_key_login")
    _org_ai = org_row.get("auto_inject")
    if graph_id:
        graph_namespace, graph_auto_inject, graph_kind = _graph_binding_for(
            cp, org_id, graph_id)
        graph_is_default = graph_kind == "default"
        default_graph_id = None
    else:
        _dg_res = default_graph_for_credential(
            cp, org_id, org_row.get("graph_name"),
            context="api-key auth self-heal",
            include_auto_inject=True)
        if len(_dg_res) == 3:
            graph_namespace, default_graph_id, graph_auto_inject = _dg_res
        else:
            graph_namespace, default_graph_id = _dg_res
            graph_auto_inject = None
    _limits = {
        "org_id": org_id,
        "key_id": key_id,
        "tier": tier,
        # max_users/max_graphs: preserve None (unlimited, Team tier) and fall
        # back to pricing when the column is missing (mirrors registry path).
        # anon tier overrides BOTH stored and pricing (reduced caps bind).
        # #10136: every stored limit is coerced through the one helper — a
        # present-but-unreadable value is a named QuotaCheckError, never a
        # bare int() crash in auth.
        "max_users": coerce_limit(
            lim["max_users_per_team"] if cap_override else max_users,
            "max_users", default=lim["max_users_per_team"], org_id=org_id),
        "max_graphs": coerce_limit(
            lim["max_graphs_per_team"] if cap_override else max_graphs,
            "max_graphs", default=lim["max_graphs_per_team"], org_id=org_id),
        # points counter counts graph nodes → max_points override with
        # graph_size_cap fallback (#310 GAP-B; #1859 P3-2); anon tier and
        # an expired past_due grace both force the reduced node cap.
        "max_points": coerce_limit(
            lim["max_graph_nodes"] if cap_override else max_points,
            "max_points", default=lim["max_graph_nodes"], org_id=org_id),
        # 0006 orgs has no max_api_keys column — pricing resolves it.
        # #4010: sessions are UNLIMITED for every tier; max_sessions has no
        # column either, and no constant supplies one.
        "max_api_keys": lim["max_api_keys"],
        "max_sessions": None,
        # #3376: per-org backup eligibility, read off the orgs row (base 0006
        # column). None when the row predates/omits it — the client renders
        # the NEUTRAL empty state rather than a definite "not enabled".
        "backup_enabled": org_row.get("backup_enabled"),
        # additive metadata (not part of the registry dict contract)
        "key_prefix": key_prefix,
        "created_via": created_via,
        "created_by": created_by,
        # #1148: per-key enabled state (dashboard toggle)
        "enabled": row.get("enabled", True) if rows else True,
        "dashboard_key_login": True if _dkl is None else _dkl,
        # #15816: automatic memory injection ceiling (Org-OFF > Graph-ON).
        # True if None (drift/default); False or AUTO_INJECT_UNREADABLE preserved.
        "auto_inject": True if _org_ai is None else _org_ai,
        "graph_auto_inject": graph_auto_inject,
        # #308: enforcement (403 SUSPENDED) + owner notification
        "suspended_at": org_row.get("suspended_at"),
        "flagged_at": org_row.get("flagged_at"),
        "email": org_row.get("email"),
        # #1623: Stripe billing state (webhook store, 0012) — /v1/team
        # renders plan state from these.
        "subscription_status": org_row.get("subscription_status"),
        "customer_email": org_row.get("customer_email"),
        # C1 (#2110) tenancy fields — the resolution point for the multi-graph
        # epic. graph_namespace: graph-bound key → the graphs row's namespace
        # (fail-soft None on drift); org-wide (graph_id NULL) → the default
        # graph = teams.graph_name (in _ORG_BASE_SELECT).
        "graph_id": graph_id,
        # #10025: the default graph's stable id, for the RECORD tenant only.
        # Deliberately NOT folded into `graph_id`: downstream authorization
        # treats a non-None `graph_id` as "this key is bound to that graph",
        # and an org-wide key must never widen into a graph binding.
        "default_graph_id": default_graph_id,
        "graph_namespace": graph_namespace,
        "scopes": scopes,
        "legacy_full_access": legacy_full_access,
        "delegation_depth": delegation_depth,
        "created_by_key_id": created_by_key_id,
        # #17316 Wave 1A: explicit asymmetric read scope, validated fail-closed.
        "read_scope_mode": read_scope_mode,
        "read_graph_ids": read_graph_ids,
        # #17295/#10084: whether a bound graph is the workspace default, read
        # from the same graphs row as graph_namespace (no extra I/O).
        "graph_is_default": graph_is_default,
        # #17314: True when the C1 additive read rung degraded — tenancy
        # fields fell back to legacy defaults and must not authorize login.
        "tenancy_unreadable": tenancy_unreadable,
    }
    # #16700: carry the resolved allowance dimension here, on the auth row read
    # that already selected the tier/entitlement columns. Without it every MCP
    # write paid a SECOND `organizations` GET in `carry_resolved_allowances`
    # (the auth dict had no allowance key), on the response path. The carried
    # marker tells `carry_resolved_allowances` this dict is already resolved;
    # a failure to resolve leaves the marker off so the gate's own fail-closed
    # resolver still runs.
    # #17583 — a user-owned key (api_keys.owner_user_id set) is a delegated
    # agent: its effective ceiling is User ∩ Agent, resolved LIVE on every
    # request. The owning human's missing membership refuses the key outright.
    if _agent_holder:
        from tortoise import agent_permissions as _agent_perm
        _bounded = _agent_perm.apply_api_key_agent_ceiling(
            cp, _limits, user_id=_agent_holder, key_id=key_id,
            raw_scopes=scopes, legacy_full_access=legacy_full_access)
        if _bounded is None:
            return None
        _limits = _bounded
    try:
        from tortoise.quota import _arm_graph_storage
        _arm_graph_storage(_limits, tier)
    except Exception:
        pass
    else:
        try:
            from tortoise.allowance_gate import CARRIED_MARKER_KEY
            _limits[CARRIED_MARKER_KEY] = True
        except Exception:
            pass
    return _limits


def _graph_binding_for(
        cp, org_id: str, graph_id: str | None,
) -> tuple[str | None, object, str | None]:
    """Resolve ``(namespace, auto_inject, kind)`` for a graph-bound key in ONE read.

    On a missing-column schema drift (``20261210000001`` not yet applied),
    retries once without ``auto_inject`` and returns ``(ns, None, kind)``. On
    any non-drift failure (5xx/timeout/connection), returns
    ``(None, AUTO_INJECT_UNREADABLE, None)`` so both graph binding and ceiling
    enforcement fail closed.
    """
    if not graph_id:
        return (None, None, None)
    try:
        rows = cp.query(
            "graphs", select=["namespace", "auto_inject", "kind"],
            filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                     ("status", "eq", "active")],
        )
    except Exception as e:
        if _is_schema_drift_error(e):
            try:
                rows = cp.query(
                    "graphs", select=["namespace", "kind"],
                    filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                             ("status", "eq", "active")],
                )
                if not rows:
                    return (None, None, None)
                return (rows[0]["namespace"], None, rows[0].get("kind"))
            except Exception as e2:
                _logger.warning(
                    "graphs namespace drift-retry failed — fail-closed: %s", e2)
                return (None, AUTO_INJECT_UNREADABLE, None)
        _logger.warning(
            "graphs binding read failed — graph-bound key resolves None "
            "(fail-closed): %s", e)
        return (None, AUTO_INJECT_UNREADABLE, None)
    if not rows:
        return (None, None, None)
    return (rows[0]["namespace"], rows[0].get("auto_inject"),
            rows[0].get("kind"))


def _graph_namespace_for(cp, org_id: str, graph_id: str | None,
                         default_namespace: str | None) -> str | None:
    """Resolve a GRAPH-BOUND key's namespace (C1 #2110)."""
    if not graph_id:
        return default_namespace
    ns, _ai, _kind = _graph_binding_for(cp, org_id, graph_id)
    return ns


def _default_graph_row_with_status(
        cp, org_id: str, *, include_auto_inject: bool = False,
        include_deleted_at: bool = False,
) -> tuple[dict | None, bool]:
    """Internal helper returning ``(row, unreadable)`` for the active default
    ``public.graphs`` row. ``unreadable`` is True ONLY on a non-drift read
    failure so ``/v1/context?intent=auto`` fails closed rather than silently
    bypassing a Graph-OFF override."""
    select = ["id", "namespace"]
    if include_auto_inject:
        select.append("auto_inject")
    if include_deleted_at:
        select.append("deleted_at")
    try:
        rows = cp.query(
            "graphs", select=select,
            filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                     ("status", "eq", "active")],
        )
        return (dict(rows[0]) if rows else None, False)
    except Exception as e:
        if include_auto_inject and _is_schema_drift_error(e):
            try:
                rows = cp.query(
                    "graphs", select=(
                        ["id", "namespace", "deleted_at"]
                        if include_deleted_at else ["id", "namespace"]),
                    filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                             ("status", "eq", "active")],
                )
                if not rows:
                    return (None, False)
                row = dict(rows[0])
                row.setdefault("auto_inject", None)
                return (row, False)
            except Exception:
                _logger.warning("graphs default-row drift-retry failed — fail-closed")
                return (None, True)
        _logger.warning(
            "graphs default-row read failed — the record tenant stays unnamed "
            "(fail-closed; migration 20261028000001 applied?)")
        return (None, True)


def default_graph_row_for(cp, org_id: str) -> dict | None:
    """The org's CURRENT default ``public.graphs`` row — ``id`` AND ``namespace``."""
    row, _unreadable = _default_graph_row_with_status(
        cp, org_id, include_auto_inject=False)
    return row


def default_graph_id_for(cp, org_id: str) -> str | None:
    """The org's CURRENT default graph's stable id (#10025), or None (fail-closed).

    "The default graph" is whichever ``public.graphs`` row carries
    ``kind='default' AND status='active'`` for the org. Until #10180 that was
    always the row provisioning mints (:func:`ensure_default_graph_row`),
    because no supported path could move the marker; since #10180
    ``POST /v1/graphs/{graph_id}/promote`` (→ :func:`promote_default_graph`,
    migration ``20261102000001``) moves it, together with the org's default
    NAMESPACE (``organizations.graph_name``), in one transaction. So this reads
    state, never a property of the organization: a caller that assumed the
    default was the organization's own graph — true only while the
    control-plane row and the org-ID derivation happen to agree — is reading a
    pointer that has moved. The measured reader inventory, the two facts that
    answer "where is the default" differently, and the reasoning for the move
    are in ``docs/ops/multi-graph-migration-runbook.md`` §6.

    Until #10025 it had **no row** in ``public.graphs``: its identity was the
    literal string ``"default"`` (see :func:`graph_metadata`), which is not an
    id, so the record's ``(org_id, graph_id) -> public.graphs`` foreign key
    could not name it. Both lanes then answered the SAME org-wide credential
    differently —
    :func:`_graph_namespace_for` resolved its namespace happily,
    :func:`tortoise.record_writer.record_tenant_for` refused it as
    ``no_tenant`` — and an armed deployment wrote nothing while reading green
    (the health counters are a DECLINE channel only).

    The id is **READ** from the control plane, never derived from the name and
    never a constant: a rename cannot change it (owner ruling, 2026-10-26 — the
    id is identity, the name is a user-editable label), a PROMOTION changes
    WHICH row carries it, and an absent row still returns None so the record
    keeps refusing rather than guessing.
    """
    row = default_graph_row_for(cp, org_id)
    return row["id"] if row else None


def default_graph_for_credential(
        cp, org_id: str,
        graph_name: str | None = None, *,
        context: str,
        include_auto_inject: bool = False,
) -> tuple[str | None, str | None] | tuple[str | None, str | None, object]:
    """``(namespace, id)`` (or ``(namespace, id, auto_inject)`` when
    ``include_auto_inject=True``) of the org's default graph, for a CREDENTIAL
    — ONE read.
    """
    row, unreadable = _default_graph_row_with_status(
        cp, org_id, include_auto_inject=include_auto_inject)
    if row is not None and row.get("id"):
        pair = (row.get("namespace") or graph_name, row["id"])
        if include_auto_inject:
            return (*pair, row.get("auto_inject"))
        return pair
    row_id = _mint_default_graph_row_best_effort(
        cp, org_id, graph_name, context=context)
    if include_auto_inject:
        ai_val: object = AUTO_INJECT_UNREADABLE if unreadable else None
        return (graph_name, row_id, ai_val)
    return (graph_name, row_id)


def default_graph_id_for_credential(cp, org_id: str,
                                   graph_name: str | None = None, *,
                                   context: str) -> str | None:
    """The org's default-graph id for a CREDENTIAL resolver, minting on a miss.

    The ID half of :func:`default_graph_for_credential`, which is the one home
    (and the one read) for the pair — kept as a named entry point for callers
    that need only the tenant, so nothing has to re-open the read the pair
    already performs. A resolver that also stamps ``graph_namespace`` must call
    the PAIR: two calls would be two instants (#10452 review F2).

    The READ is fail-closed — absent, tombstoned, another org's, or unreadable
    all return ``None``, which ``record_tenant_for`` turns into a counted
    ``no_tenant`` refusal rather than a guessed tenant.

    The WRITE (:func:`_mint_default_graph_row_best_effort`) runs ONLY on a miss
    and never fails the caller, for #10025 review F1's reason: ``20261028000001``
    backfills only the orgs that existed when it ran and provisioning's mint is
    best-effort, so without this an org would stay unnamed FOREVER — every
    record write refused, and a retry of the provisioning request cannot fix it
    (it 409s). Safe on an auth path for the mint's own stated reasons: only on
    the miss, idempotent and convergent under a race, and a failure still leaves
    the write REFUSED rather than misfiled.

    ``context`` names the calling resolver in the mint's log lines.
    """
    return default_graph_for_credential(
        cp, org_id, graph_name, context=context)[1]


def update_last_used(cp, key_id: str) -> bool:
    """#685 write-through on api_keys.last_used_at. Best-effort by contract —
    a telemetry write must NEVER gate authentication (registry path mirrors
    this with try/except around the SET).

    Returns whether the PATCH actually landed (#10893). ⛔ THE RETURN VALUE IS
    NOT DECORATION: this helper swallows its own transport failure, so a caller
    that only sees "the callable returned" cannot tell a written row from a
    degraded control plane — and the detached writer uses this to decide
    whether to release the coalescing window so the next request retries.
    """
    try:
        cp.query(
            "api_keys",
            method="PATCH",
            filters=[("id", "eq", key_id)],
            json_body={"last_used_at": datetime.now(timezone.utc).isoformat()},  # noqa: UP017
        )
    except Exception:
        _logger.debug("update_last_used failed for key %s (best-effort)", key_id)
        return False
    return True


# ── Session-path helpers (get_current_user memberships, E1/E6/E8) ──────────

def user_memberships(cp, user_id: str) -> list[dict]:
    """Active memberships for a JWT user: [{org_id, role}].

    Placeholder rows (org_id='') are excluded — mirrors the registry
    ``_user_memberships`` predicate (plan §4.1 step 6).
    """
    rows = cp.query(
        "org_memberships",
        select=["org_id", "role"],
        filters=[("user_id", "eq", user_id), ("status", "eq", "active"),
                 ("org_id", "neq", "")],
    )
    return [{"org_id": r["org_id"], "role": r["role"]} for r in rows]


def membership_for_user_org(cp, user_id: str, org_id: str) -> dict | None:
    """Active membership for (user, org) → {org_id, role} | None."""
    rows = cp.query(
        "org_memberships",
        select=["role"],
        filters=[("user_id", "eq", user_id), ("org_id", "eq", org_id),
                 ("status", "eq", "active")],
    )
    if not rows:
        return None
    return {"org_id": org_id, "role": rows[0]["role"]}


def _is_uuid(value: object) -> bool:
    """True when *value* is a UUID-shaped string, matching PostgreSQL's uuid
    parser acceptance (hyphenated, 32-hex without hyphens, braced, case-
    insensitive) — NOT Python's more permissive uuid.UUID() parser. Python
    accepts ``urn:uuid:...`` / ``uuid:...`` prefixed forms; Postgres REJECTS
    them (22P02 → PostgREST 400), so they must fail the gate before a
    ``user_id eq`` filter is built (#1738). A strict hyphenated regex would
    reject 32-hex/braced forms that Postgres accepts and that can therefore
    be real mint targets (solution-verify P2-B). Returns False for
    None/non-strings so callers can gate before building a ``user_id eq``
    filter on a uuid column (a non-UUID literal would 22P02 → PostgREST 400
    — the #1719 500 class).
    """
    if not isinstance(value, str) or not value:
        return False
    # Python's uuid.UUID() strips urn:/uuid: prefixes AND accepts braced
    # forms — so a braced urn like "{urn:uuid:...}" would parse. Postgres
    # REJECTS urn forms regardless of braces (22P02). Strip braces first so
    # the prefix check catches the braced variants too (code-review P2).
    probe = value.strip()
    if probe.startswith("{") and probe.endswith("}"):
        probe = probe[1:-1].strip()
    if probe.startswith(("urn:", "uuid:")):
        return False
    try:
        _uuid.UUID(probe)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _same_uuid(a: object, b: object) -> bool:
    """#4029 review P2-2: compare two uuid values BY VALUE, not as strings.

    Required because the two sides are stored in different forms. A ``uuid``
    column is returned by PostgREST in CANONICAL form (lower-case, hyphenated),
    while the value it is compared against is whatever the JWT ``sub`` carried.
    ``_is_uuid`` deliberately admits every form Postgres's uuid input accepts
    (upper-case, 32-hex without hyphens, braced), so a non-canonical ``sub``
    passes the shape gate and the ``user_id eq`` filter matches BY VALUE — but a
    raw string comparison then never equalises it with the stored canonical
    value, and a solely-owned org is judged shared (the account is erased
    leaving an ownerless org ``_purge_deleted_orgs`` never selects). Both sides
    are parsed so those accepted forms compare equal. ``None`` (the anonymous
    agent owner anchor, ``user_id IS NULL``) and any non-uuid value compare only
    directly, so a NULL second owner still blocks sole ownership and junk is
    never read as a match.
    """
    if a is None or b is None:
        return a is b
    if not _is_uuid(a) or not _is_uuid(b):
        return a == b
    return _uuid.UUID(str(a).strip()) == _uuid.UUID(str(b).strip())


def mint_target_user_for_key(cp, key_created_by, org_id: str) -> str | None:
    """#1511: the user a key's session-exchange should mint for.

    Returns the key's creator user_id when it is an ACTIVE member of the
    org (the exchange mints the CREATOR's session — no escalation: a
    member's key mints the member's session, org-scoped claims only), else
    None. The endpoint branches on the `created_by` SHAPE BEFORE calling:
    an anon/identity string on an owner-less org → ANON_TEAM_NO_OWNER; an
    "api"/NULL/unknown shape → KEY_NOT_USER_MINTED. Control-plane fact only
    (FakeControlPlane-testable); the GoTrue admin fetch + mint live in
    hosted_api.py.

    Shape-gate (#1719): a non-UUID creator ("api"/"anon-*"/"reg-*", NULL,
    junk) returns None WITHOUT querying — ``org_memberships.user_id`` is a
    uuid column, so a non-UUID literal would raise PostgREST 22P02 (HTTP 400)
    and surface as an unmapped 500. The endpoint's shape tree classifies
    these (ANON_TEAM_NO_OWNER / KEY_NOT_USER_MINTED). UUID-shaped values
    query normally (active member → the UUID; non-member → None).
    """
    if not key_created_by or not _is_uuid(key_created_by):
        return None
    mem = membership_for_user_org(cp, key_created_by, org_id)
    return key_created_by if mem is not None else None


def org_by_id(cp, org_id: str) -> dict | None:
    """Org row (registry-properties-shaped dict) or None.

    Additive columns fail soft (#1096): 0015 suspension/staging
    (suspended_at/flagged_at) + 20260813000005 dashboard_key_login (no
    org_by_id consumer reads it — included for seam uniformity). A schema
    missing them returns the row with safe None defaults, never raises.
    The #302 soft-delete columns (20260813000001 deleted_at/grace_hours)
    are NOT additive-fail-soft: the deletion kill-switch guard must fail
    closed, never open (a schema missing them cannot have soft-deleted
    rows — the write path is equally drifted — so fail-closed is safe).
    """
    return _orgs_row_fail_soft(
        cp, org_id,
        select=["id", "name", "tier", "email", "graph_name", "max_users",  # noqa: RUF005
                "max_orgs", "max_graphs", "ops_allowance", "graph_size_cap",
                "backup_enabled", "backup_latest_at", "backup_restored_at",
                "created_at", "deleted_at", "grace_hours"]
            + _ORG_ADDITIVE_SELECT,
        additive_tiers=list(_ORG_ADDITIVE_TIERS))


# ── Session-key mint writes (E2E-2 round-trip: mint → api_keys → resolve) ──

def active_api_keys(cp, org_id: str, *, created_via: str | None = None,
                    created_by: str | None = None) -> list[dict]:
    """Non-revoked, non-expired api_keys rows for an org (#742 expiry;
    #2481 — a REVOKED row is an audit tombstone, never a budget consumer).

    Optional created_via/created_by filters (bootstrap cap / recovery cap
    queries). Expiry is filtered here (PostgREST dialect stays minimal).
    """
    filters: list[tuple[str, str, object]] = [
        ("org_id", "eq", org_id), ("revoked_at", "is", None),
    ]
    if created_via is not None:
        filters.append(("created_via", "eq", created_via))
    if created_by is not None:
        filters.append(("created_by", "eq", created_by))
    rows = cp.query(
        "api_keys",
        select=["id", "org_id", "created_via", "created_by", "created_at",
                "expires_at", "revoked_at"],
        filters=filters,
    )
    now = datetime.now(UTC)
    return [
        r for r in rows
        if (exp := _parse_ts(r.get("expires_at"))) is None or exp > now
    ]


def insert_api_key(cp, row: dict) -> None:
    """Insert an api_keys row (session-key mint). Raises on failure (the mint
    must not claim success for a key that cannot resolve)."""
    cp.query("api_keys", method="POST", json_body=row)


# ── #8694: delegated-key LINEAGE — liveness at resolve + cascade at revoke ──
#
# A ``deleg=0`` child key is minted FROM a live caller key: the mint records
# ``created_by_key_id`` (see ``hosted_api._mint_key``), and that column is the
# join key every reader already carries. Until #8694 NOTHING on the resolution
# path consulted those ancestors, so a delegated child was authorized by its
# OWN row alone: an owner could revoke a compromised ``keys:manage`` parent and
# every credential it had handed out kept authenticating indefinitely.
#
# The fix is two halves, and the RESOLVE half is the load-bearing one:
#
#   * :func:`key_lineage_live` is called from ``resolve_api_key`` (the SAME
#     function REST ``get_current_org`` and MCP ``OrgResolutionMiddleware``
#     both resolve through) and fails closed on the first ancestor that is
#     revoked, unresolvable, or beyond ``KEY_LINEAGE_MAX_DEPTH``. Enforcing it
#     AT RESOLUTION is what makes EVERY revoke path cascade — including the
#     ones that grow no stamp of their own (graph-delete, the recovery-cap
#     auto-revoke, an out-of-band UPDATE).
#   * :func:`revoke_key_descendants` stamps the descendants' own
#     ``revoked_at`` so ``GET /v1/team/keys``, the key counts and the dashboards
#     read truthfully. A STAMP ALONE WOULD NOT BE A FIX: it leaves a resolve
#     window between the two writes, and it only covers the revoke paths that
#     remember to call it.


def key_lineage_live(cp, parent_key_id: str | None) -> bool:
    """#8694: is this key's DELEGATION LINEAGE still live?

    Walks ``created_by_key_id`` upward from ``parent_key_id`` and returns False
    as soon as an ancestor cannot be shown live. ``None`` (a directly-minted
    key — session mint, owner-class mint, or a pre-C1 node with no lineage) is
    TRIVIALLY live: no lineage means no inherited authority, so the #8694 gate
    is a no-op for it (acceptance: "No behaviour change for a child whose
    lineage is NULL").

    Fail-closed on all three unattested cases, on purpose:

      * **revoked ancestor** — the defect this fixes.
      * **ancestor row missing** — the child claims an authority that does not
        exist (row purged, hand-seeded lineage). A delegation we cannot verify
        is not a delegation we can honour; the caller re-mints in one call.
      * **cycle / depth exceeded** — a corrupt chain must not loop, and must
        not be read as "no revoked ancestor found".

    Deliberately narrow: only ``revoked_at`` is consulted. ``enabled`` /
    ``expires_at`` / scope narrowing on the ancestor are DIFFERENT questions
    (the #8692 permission vocabulary); widening this predicate silently would
    be a behaviour change nobody ruled on.
    """
    from tortoise.auth import KEY_LINEAGE_MAX_DEPTH

    seen: set[str] = set()
    current = parent_key_id
    depth = 0
    while current:
        if current in seen or depth >= KEY_LINEAGE_MAX_DEPTH:
            return False
        seen.add(current)
        depth += 1
        # ⛔ REUSE the by-id reader instead of a hand-rolled SELECT: the two
        # facts this walk needs (``revoked_at`` + ``created_by_key_id``) are
        # two of the columns ``api_key_by_id`` already projects, and ONE reader
        # means a column added for one caller cannot be forgotten in the other.
        row = api_key_by_id(cp, current)
        if row is None or row.get("revoked_at") is not None:
            return False
        current = row.get("created_by_key_id")
    return True


def _invalidate_mcp_auth_cache(**kwargs) -> None:
    """Evict matching warm entries from OrgResolutionMiddleware if loaded (#16444)."""
    import sys
    ma = sys.modules.get("tortoise.mcp_auth")
    if ma is not None:
        ma.invalidate_auth_cache(**kwargs)


def _stamp_key_revoked(cp, key_id: str, stamp: str) -> None:
    """#8694: the ONE unconditional ``revoked_at`` stamp on a single row.

    Shared by :func:`revoke_api_key` (the row the caller named) and
    :func:`revoke_key_descendants` (each descendant the cascade found), so a
    child is stamped by exactly the statement that stamps its parent — there is
    no second spelling of the write that a later column change could miss.
    Unconditional on purpose: the parent leg is the idempotent revoke, whose
    contract is "this row is revoked when I return", not a claim.
    """
    cp.query(
        "api_keys",
        method="PATCH",
        filters=[("id", "eq", key_id)],
        json_body={"revoked_at": stamp},
    )


def revoke_key_descendants(cp, key_id: str, now: str | None = None) -> list[str]:
    """#8694: stamp ``revoked_at`` on every DELEGATED DESCENDANT of ``key_id``.

    Returns the ids stamped, so the caller can put the cascade COUNT in its
    audit event ("one audit event naming the cascade count") instead of leaving
    the blast radius reconstructible only from the child rows.

    ⛔ ONE read of the org's key table builds the whole tree in memory
    (``org_api_keys`` — the reader the dashboard already uses, which projects
    both ``created_by_key_id`` and ``revoked_at``). A recursive filtered PATCH
    per level would be N round-trips to answer a question the org row already
    answers once, and it would need a second PATCH spelling of
    :func:`_stamp_key_revoked`.

    Breadth-first and bounded by ``KEY_LINEAGE_MAX_DEPTH`` — written for depths
    > 0 even though one level exists today, so a future change that lets a
    child delegate onward cannot leave grandchildren live behind a revoked
    grandparent. An id is stamped at most once, so a cyclic chain (which no
    mint produces) terminates instead of looping, and re-running this is free
    because an already-revoked descendant is skipped.
    """
    from tortoise.auth import KEY_LINEAGE_MAX_DEPTH

    stamp = now or datetime.now(timezone.utc).isoformat()  # noqa: UP017
    row = api_key_by_id(cp, key_id)
    if row is None:
        return []  # nothing to cascade from: the caller's own row is gone
    children: dict[str, list[str]] = {}
    live: dict[str, bool] = {}
    for r in org_api_keys(cp, row["org_id"]):
        parent = r.get("created_by_key_id")
        if parent:
            children.setdefault(parent, []).append(r["id"])
        live[r["id"]] = r.get("revoked_at") is None
    stamped: list[str] = []
    seen = {key_id}
    frontier = [key_id]
    depth = 0
    while frontier and depth < KEY_LINEAGE_MAX_DEPTH:
        depth += 1
        nxt = [
            child
            for parent in frontier
            for child in children.get(parent, ())
            if child not in seen
        ]
        seen |= set(nxt)
        for child in nxt:
            if live.get(child):
                _stamp_key_revoked(cp, child, stamp)
                stamped.append(child)
        frontier = nxt
    return stamped


def revoke_api_key(cp, key_id: str, now: str | None = None) -> list[str] | None:
    """Set revoked_at on an api_keys row (recovery-cap auto-revoke).

    #8694: revocation CASCADES — the row's delegated descendants are stamped in
    the same call, and the ids are returned so a caller can audit the blast
    radius. The cascade lives on this low-level primitive (not on one endpoint)
    on purpose: a caller that goes through this primitive (or through
    :func:`claim_api_key_revocation`, its claiming twin) cannot forget the
    cascade. The registry lane has its own twins — ``_apikey_revoke`` in
    ``sdk.py`` and ``_claim_key_revocation`` in ``hosted_api.py`` — and the REST
    DELETE door carries an arm per lane.

    ⛔ THIS IS NOT A COVERAGE GUARANTEE — a CENSUS, never a proof: the per-key
    writers MEASURED are below, plus the one RESTORE that leans on the
    no-cascade; a delegated child of a non-cascading revoke keeps
    ``revoked_at IS NULL`` (an INVENTORY lie, not an authority hole —
    ``key_lineage_live`` is the load-bearing half):
      Python — ``hosted_api.py`` ``SET k.revoked_at``: the ``session_key``
        recovery-cap claim, the ``session_key`` rotate branch, the REGISTRY arm
        of the bootstrap-expiry sweep, and ``_force_revoke_key_row``'s REGISTRY
        arm via ``sdk._registry_stamp_revoked`` (its Supabase arm DOES cascade);
        ``sdk.py``: the key-cap eviction on mint, which has NO restore — the one
        compensating ``SET k.revoked_at = NULL`` is the ``session_key``
        recovery-cap RESTORE, correct only because that revoke cannot cascade.
      SQL RPC — ``supabase/migrations/*_api_key_mint_serialization.sql``
        (``session_key_mint``'s cap eviction) and
        ``*_recover_team_key_expiry.sql`` (``recover_team_key``'s): pure SQL.
    (ORG-WIDE, hence child-safe: ``revoke_org_api_keys`` here and
    ``_soft_delete_registry_org`` in ``hosted_api.py`` stamp every live key of the org.)
    Treat the list as a census of what was measured, not as a proof of
    exhaustiveness — adding a writer makes it incomplete by construction.
    Routing these through the same primitive is the follow-up.

    The load-bearing half is still :func:`key_lineage_live` at resolution —
    a stamp only keeps the INVENTORY truthful.

    ⛔ NOT every revoke DOOR reaches this function: the SDK's ``revoke_key``
    (supabase arm) and ``_apikey_revoke`` (registry arm) answer ``already: true``
    on a row that is already revoked and return BEFORE the stamp, so a parent
    revoked before this rule existed is converged only through the REST DELETE
    lane (``hosted_api.revoke_api_key``), which re-sweeps on its already-revoked
    arm. Those arms are no-ops for INVENTORY; authority does not depend on them,
    because resolution refuses the children of a dead ancestor anyway.
    """
    stamp = now or datetime.now(timezone.utc).isoformat()  # noqa: UP017
    _stamp_key_revoked(cp, key_id, stamp)
    # ⛔ BEST-EFFORT ON PURPOSE (the same choice as :func:`claim_api_key_revocation`,
    # and for the same reason). The stamp above IS the revoke; the sweep only
    # keeps the descendants' inventory truthful, and resolution is the
    # load-bearing half. Letting a sweep failure escape would answer 500 to a
    # caller about a row this very call just revoked, and a retry would then
    # reply `already: true` — an operator told "could not revoke" holding a
    # revoke that in fact happened.
    #
    # ⛔ On a swallowed failure this returns **None**, never `[]`: an empty list
    # is the FACT "nothing was delegated", a failed sweep is the DIFFERENT fact
    # "unknown", and a caller writing an audit trail must not record the first
    # when it means the second.
    try:
        cascaded = revoke_key_descendants(cp, key_id, stamp)
    except Exception:
        _logger.exception(
            "#8694: the revoke cascade for %s failed AFTER the stamp — the row "
            "is revoked and the revoke stands; the descendants' inventory stamp "
            "is stale (resolution still refuses them)",
            key_id)
        _invalidate_mcp_auth_cache(key_id=key_id)
        return None
    _invalidate_mcp_auth_cache(key_id=key_id, key_ids=cascaded)
    return cascaded


def claim_api_key_revocation(cp, key_id: str, now: str | None = None) -> bool:
    """#4355: conditionally revoke a LIVE api_keys row and report whether THIS
    call claimed it.

    ``UPDATE api_keys SET revoked_at = :now WHERE id = :id AND revoked_at IS
    NULL`` with ``Prefer: return=representation`` (see ``ControlPlane.query``:
    a PATCH with a ``select`` returns the UPDATED rows, ``[]`` when the WHERE
    matched nothing). Returns True only when the row was live at the write —
    the single-statement claim the rotate primitive uses to admit exactly one
    concurrent rotation of a row.

    Distinct from :func:`revoke_api_key` on purpose: that one is the
    IDEMPOTENT revoke (an already-revoked row re-answers ``already: true``),
    whereas a rotate must be able to tell "I released this slot" from "someone
    else already did", so the loser can compensate and refuse. Never raises on
    a lost claim (only on a real transport failure, via the seam).

    ⛔ The CLAIM is the single statement above; #8694's descendant sweep follows
    it and is BEST-EFFORT (the ``try`` below). The two are deliberately not one
    verdict: the claim decides ownership of the slot, while the sweep only keeps
    the descendants' INVENTORY stamp truthful (authority is resolution's,
    ``key_lineage_live``). A sweep failure therefore must never surface as a
    LOST claim — that would make a rotate roll back a good replacement and 409
    over a row this very call revoked.
    """
    stamp = now or datetime.now(timezone.utc).isoformat()  # noqa: UP017
    updated = cp.query(
        "api_keys",
        select=["id"],
        method="PATCH",
        filters=[("id", "eq", key_id), ("revoked_at", "is", None)],
        json_body={"revoked_at": stamp},
    )
    if updated:
        # #8694: the claimant's victory cascades — a rotate (the primitive's
        # only caller) destroys a credential, so whatever that credential had
        # delegated dies with it. The WINNER only: the loser must not stamp
        # anything it did not release.
        #
        # ⛔ BEST-EFFORT ON PURPOSE, and this is NOT the same choice as
        # `revoke_api_key`. The claim's verdict is already decided by the PATCH
        # above; the cascade only keeps the INVENTORY truthful (resolution is
        # the load-bearing half — `key_lineage_live`). Letting a cascade raise
        # escape this function would tell the caller "you LOST the claim"
        # about a row this very call just revoked, and the rotate would then
        # roll back its (good) replacement and 409 — leaving a key-auth caller
        # with NO usable credential, the one thing the create-first contract
        # forbids. A transient read failure on the cascade must not be able to
        # do that.
        cascaded: list[str] = []
        try:
            cascaded = revoke_key_descendants(cp, key_id, stamp)
        except Exception:
            _logger.exception(
                "#8694: the revoke cascade for %s failed AFTER the claim — the "
                "row is revoked and the claim stands; the descendants' "
                "inventory stamp is stale (resolution still refuses them)",
                key_id)
        _invalidate_mcp_auth_cache(key_id=key_id, key_ids=cascaded)
    return bool(updated)

# ── #1879: durable multi-worker mint serialization ────────────────────────
#
# The mint critical sections below run as ONE Postgres transaction through a
# SECURITY DEFINER RPC (migration 20261001000002), which serializes on the
# `organizations` row (`FOR NO KEY UPDATE`). WHY a whole-section RPC: each
# `cp.query`/`cp.rpc` is its own PostgREST HTTP request, and PostgREST is
# stateless per request — a lock taken by a WRAPPER RPC releases at that
# request's commit (before the section runs), and a session-level advisory
# lock binds to a pooled connection the next request may not reuse. Only a
# lock taken INSIDE the same transaction as the whole section can serialize
# it. See the migration header for the lock-resource/mode reasoning.


class SessionKeyMintRefusal(RuntimeError):
    """A SEMANTIC refusal from ``session_key_mint`` (#1879).

    ``code`` is ``"bootstrap_cap"`` (→ 429) or ``"key_limit"`` (→ 402); the
    HTTP layer maps it. Every OTHER ``RuntimeError`` — transport failure, a
    missing RPC (PostgREST 404 on a not-yet-applied migration), a truncated
    response — MUST propagate: the caller fails CLOSED (500, no key) and must
    never fall back to the pre-#1879 multi-request section, which is exactly
    the race this RPC closes.
    """

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class KeyCapRefusal(RuntimeError):
    """The ATOMIC cap gate inside ``provision_api_key`` refused (#1879).

    Distinct from the Python pre-check's ``_KeyCapExceeded``: this one fired
    inside the serialized transaction, i.e. it is the authoritative refusal
    (#4355's ``cap_slot_credit`` is applied in the same place).
    """


class KeyMintValidationError(ValueError, RuntimeError):
    """Invalid scope/graph input on a ``provision_api_key_v2`` mint (#17316)."""


#: RAISE-message substrings → refusal code. The RAISE text is load-bearing
#: contract (``rpc()`` carries PostgREST's error body `message`), same pattern
#: as `_RECOVER_ERROR_CODES`.
_SESSION_MINT_ERROR_CODES = {
    "session_key_mint: bootstrap cap reached": "bootstrap_cap",
    "session_key_mint: key limit reached": "key_limit",
}


def mint_session_key(cp, *, org_id: str, user_id: str, purpose: str,
                     key_id: str, lookup_hash: str, key_prefix: str,
                     created_at: str, expires_at: str | None,
                     max_api_keys: int | None,
                     bootstrap_cap: int = 3) -> dict:
    """Mint a session key through the atomic ``session_key_mint`` RPC (#1879).

    ONE transaction: lock the org row → (bootstrap 3-active check | recovery
    cap count → oldest-OTHER revoke → fail-closed re-check → 3-tier rotation →
    fail-closed re-check) → INSERT. The whole ``_session_key_supabase``
    critical section lives in SQL so it is serialized across processes; the
    caller keeps its in-process lock as belt-and-braces only.

    Returns ``{"rotated": bool, "rotated_key_prefix": str | None}``.
    Raises :class:`SessionKeyMintRefusal` on a semantic refusal, ``RuntimeError``
    (fail-closed) on anything else.
    """
    try:
        result = cp.rpc_value("session_key_mint", {
            "p_org_id": org_id,
            "p_user_id": user_id,
            "p_purpose": purpose,
            "p_key_id": key_id,
            "p_lookup_hash": lookup_hash,
            "p_key_prefix": key_prefix,
            "p_created_at": created_at,
            "p_expires_at": expires_at,
            "p_max_api_keys": max_api_keys,
            "p_bootstrap_cap": bootstrap_cap,
        })
    except RuntimeError as e:
        msg = str(e)
        for marker, code in _SESSION_MINT_ERROR_CODES.items():
            if marker in msg:
                raise SessionKeyMintRefusal(msg, code) from e
        raise
    if not isinstance(result, dict):
        # The RPC returns jsonb; an unreadable envelope is a contract
        # violation, but the mint may ALREADY have committed — reporting a
        # failure there would strand a live key the client never saw. Confirm
        # from the row instead. The rotation envelope is advisory UX (the
        # dashboard's one-time banner), so a missing envelope degrades the
        # banner, never the key.
        rows = cp.query(
            "api_keys",
            select=["id"],
            filters=[("org_id", "eq", org_id),
                     ("lookup_hash", "eq", lookup_hash),
                     ("revoked_at", "is", None)],
        )
        if not rows:
            raise RuntimeError(
                "session_key_mint returned an unreadable envelope and no "
                "committed row (fail-closed)")
        result = {"rotated": False, "rotated_key_prefix": None}
    return {
        "rotated": bool(result.get("rotated")),
        "rotated_key_prefix": result.get("rotated_key_prefix"),
    }


def mint_provisioned_key(cp, row: dict, *, max_keys: int | None,
                         cap_slot_credit: int = 0) -> None:
    """Atomic provisioned/rotate key mint (``provision_api_key``, #1879).

    ``row`` is the ``_mint_key`` insert row (id/org_id/lookup_hash/key_prefix/
    created_via/created_by/created_at/expires_at/name/graph_id/scopes/
    created_by_key_id/delegation_depth). The cap gate and the INSERT are one
    transaction under the SAME org-row lock ``session_key_mint`` takes, so a
    provisioned mint cannot race a session mint (or another provisioned mint)
    past the cap. ``cap_slot_credit`` (#4355) is applied inside SQL exactly as
    the Python pre-check applies it: ``count - credit >= cap``.

    Raises :class:`KeyCapRefusal` when the serialized gate refuses; any other
    ``RuntimeError`` propagates (fail closed).
    """
    try:
        cp.rpc("provision_api_key", {
            "p_org_id": row["org_id"],
            "p_key_id": row["id"],
            "p_lookup_hash": row["lookup_hash"],
            "p_key_prefix": row["key_prefix"],
            "p_created_via": row["created_via"],
            "p_created_by": row.get("created_by"),
            "p_created_at": row["created_at"],
            "p_expires_at": row.get("expires_at"),
            "p_name": row.get("name"),
            "p_graph_id": row.get("graph_id"),
            "p_scopes": row.get("scopes") or [],
            "p_created_by_key_id": row.get("created_by_key_id"),
            "p_delegation_depth": row.get("delegation_depth"),
            "p_max_api_keys": max_keys,
            "p_cap_slot_credit": cap_slot_credit,
        })
    except RuntimeError as e:
        if "provision_api_key: key cap reached" in str(e):
            raise KeyCapRefusal(str(e)) from e
        raise


def mint_provisioned_key_v2(cp, row: dict, *, max_keys: int | None,
                            cap_slot_credit: int = 0) -> None:
    """Atomic asymmetric provisioned/rotate mint (``provision_api_key_v2``).

    Mirrors :func:`mint_provisioned_key` but carries and validates the
    read_scope_mode/read_graph_ids fields in the same transaction/RPC.
    Raises :class:`KeyCapRefusal` on the serialized cap refusal and
    :class:`KeyMintValidationError` on invalid scope/graph input.
    """
    from tortoise.key_permissions import normalize_read_scope_fields

    raw_mode = row.get("read_scope_mode", "legacy")
    raw_ids = row.get("read_graph_ids", [])
    try:
        mode, ids = normalize_read_scope_fields(raw_mode, raw_ids)
    except ValueError as e:
        raise KeyMintValidationError(str(e)) from e
    try:
        cp.rpc("provision_api_key_v2", {
            "p_org_id": row["org_id"],
            "p_key_id": row["id"],
            "p_lookup_hash": row["lookup_hash"],
            "p_key_prefix": row["key_prefix"],
            "p_created_via": row["created_via"],
            "p_created_by": row.get("created_by"),
            "p_created_at": row["created_at"],
            "p_expires_at": row.get("expires_at"),
            "p_name": row.get("name"),
            "p_graph_id": row.get("graph_id"),
            "p_scopes": row.get("scopes") or [],
            "p_created_by_key_id": row.get("created_by_key_id"),
            "p_delegation_depth": row.get("delegation_depth"),
            "p_max_api_keys": max_keys,
            "p_cap_slot_credit": cap_slot_credit,
            "p_read_scope_mode": mode,
            "p_read_graph_ids": ids,
        })
    except RuntimeError as e:
        msg = str(e)
        if "provision_api_key_v2: key cap reached" in msg:
            raise KeyCapRefusal(msg) from e
        if any(marker in msg for marker in (
            "invalid read_scope_mode", "read_graph_ids",
            "graph not found or not active", "read graph not found or not active",
        )):
            raise KeyMintValidationError(msg) from e
        raise


def set_api_key_enabled(cp, key_id: str, enabled: bool) -> None:
    """#1148: enable/disable an API key (per-key toggle). Disabled keys stop
    authenticating (resolve_api_key rejects enabled=false) but stay listed —
    re-enable anytime. The dashboard toggle (PATCH /v1/team/keys/{id}) calls
    this. Session-authed + owner-only enforced at the endpoint."""
    cp.query(
        "api_keys",
        method="PATCH",
        filters=[("id", "eq", key_id)],
        json_body={"enabled": bool(enabled)},
    )
    _invalidate_mcp_auth_cache(key_id=key_id)


def set_api_key_name(cp, key_id: str, name: str | None) -> None:
    """Rename an API key (user-facing label, PATCH /v1/team/keys/{id}).

    None clears the label back to unnamed. Never part of authentication —
    display metadata only. Session-authed + owner-only enforced at the
    endpoint (same guard as set_api_key_enabled)."""
    cp.query(
        "api_keys",
        method="PATCH",
        filters=[("id", "eq", key_id)],
        json_body={"name": name},
    )


def set_api_key_scopes(cp, key_id: str, scopes: list[str]) -> None:
    """C3 (#2112): shrink a key's scopes to a strict subset (PATCH
    /v1/team/keys/{id} {scopes}). The endpoint validates subset-ness before
    calling; expansion is 422 (expand = revoke+recreate, §5.4). The row's
    scopes column is the flat JSONB allowlist — resolve_api_key reads it,
    so a shrunken key's effective scopes change immediately."""
    cp.query(
        "api_keys",
        method="PATCH",
        filters=[("id", "eq", key_id)],
        json_body={"scopes": list(scopes)},
    )
    _invalidate_mcp_auth_cache(key_id=key_id)


def set_dashboard_key_login(cp, org_id: str, enabled: bool) -> None:
    """#1148: set whether API-key login is accepted for the dashboard
    (management surface). Claimed owners toggle this (session-authed,
    PATCH /v1/team/dashboard-login). When false, key-auth management calls
    return 403 dashboard_login_disabled; graph endpoints keep accepting the
    key. Anon orgs always keep it true (the Protect screen IS the bootstrap)."""
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"dashboard_key_login": bool(enabled)},
    )
    invalidate_org_row_memo(org_id)


def set_org_auto_inject(cp, org_id: str, enabled: bool) -> None:
    """#15816: set the Organization-level automatic memory injection ceiling.

    Written directly to ``public.organizations.auto_inject`` (single source of
    truth — never duplicated into ``onboarding_state`` JSONB).
    """
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"auto_inject": bool(enabled)},
    )
    invalidate_org_row_memo(org_id)

def get_org_auto_inject(cp, org_id: str) -> bool:
    """#15816: read ``organizations.auto_inject`` (fail-soft True on schema
    drift; propagates on non-drift errors)."""
    cached = _memo_org_row_get(cp, org_id, ["auto_inject"])
    if cached is not None:
        val = cached.get("auto_inject")
        if val != AUTO_INJECT_UNREADABLE:
            return True if val is None else bool(val)
    elif _ORG_ROW_MEMO.get() is not None:
        try:
            full = _memo_load_full_org_row(cp, org_id)
        except Exception as e:
            if _is_schema_drift_error(e):
                return True
            raise
        val = (full or {}).get("auto_inject")
        if val != AUTO_INJECT_UNREADABLE:
            return True if val is None else bool(val)
    try:
        rows = cp.query(
            "organizations", select=["auto_inject"],
            filters=[("id", "eq", org_id)],
        )
    except Exception as e:
        if _is_schema_drift_error(e):
            return True
        raise
    if not rows:
        return True
    _memo_org_row_put(cp, org_id, rows[0])
    val = rows[0].get("auto_inject")
    return True if val is None else bool(val)


# ── Invitations (plan Task 4: mint / accept / rescind via lookup_hash) ────

class InvitationError(Exception):
    """Semantic invitation rejection (dedup, expiry, single-use, role).

    Carries an HTTP status so hosted_api can translate directly (409 for
    dedup/already-member, 403 for role/email mismatch, 400 for
    invalid/expired/used/revoked, 404 unknown, 422 bad role). Deliberately
    NOT a RuntimeError: these are expected client outcomes, not control-
    plane failures — the fail-closed contract (query errors → RuntimeError
    → 500) is untouched.
    """

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status

    @property
    def detail(self) -> dict | str:
        """The wire `detail` the REST layer answers with (#5208).

        A raise site that built a structured refusal (a `RefusalPayload` — a
        dict whose ``__str__`` is the human message, from ``quota.
        tier_required_payload`` / ``member_limit_payload``) passes it as the
        message; the hosted layer forwards THIS, so a structured 402 is not
        flattened back to prose on the way out. Otherwise the prose itself.
        """
        arg = self.args[0] if self.args else ""
        return arg if isinstance(arg, dict) else str(arg)


def expire_stale_invitations(cp, *, now: str | None = None,
                            org_id: str | None = None,
                            email: str | None = None) -> int:
    """#8089: materialise the clock-expired terminal state — every ``pending``
    invitation whose ``expires_at`` has passed becomes ``expired``.

    Returns how many rows flipped, so a caller can report honestly and a no-op
    run is distinguishable from a silent one (0 rows is a real answer).

    WHY THIS EXISTS. ``expires_at`` is a DERIVED terminal state in this lane:
    ``invitation_accept``, ``invitation_accept_by_id``, ``invitation_resend``,
    ``pending_invitations_for_email`` and the hosted route's Builder-capacity read
    all compare it to now. The DEDUP did not. Its authoritative layer is the
    0008 partial unique index ``uq_invitations_org_email_pending ON (org_id,
    email) WHERE status = 'pending'``, and a partial-index predicate must be
    IMMUTABLE — so ``WHERE status='pending' AND expires_at > now()`` is not a
    legal predicate (``now()`` is STABLE, not IMMUTABLE). Nothing else ever
    wrote 'expired' for a CLOCK expiry either: ``invitation_expire`` is an
    ADMIN action reached only from the owner/admin route, and no sweep ran on
    this table — so an invite that expired by the clock kept
    ``status='pending'`` indefinitely, held its index entry, and rejected every
    re-invite for that address with 409 forever. That is #1890's defect (fixed
    there by deriving expiry, registry lane) reached here by a different
    mechanism that no predicate edit can close.

    ONE conditional ``UPDATE ... WHERE status='pending' AND expires_at <= now``
    is the whole fix, and it stays safe with the index as the authority:

    * the PATCH's OWN matched rows ARE the return value, so the count is exact
      and there is no read-then-write window (the same claim posture the
      accept / rotate / single-use paths already use);
    * a row a concurrent accept flipped is no longer ``pending`` → not matched,
      and an invite minted concurrently carries a FUTURE ``expires_at`` → not
      matched, so the sweep can never expire a live invite;
    * a NULL ``expires_at`` (legacy / never-expires) never satisfies an ordered
      comparison, so a sweep leaves it ``pending`` — exactly as every other
      expiry read treats a null expiry as "never expires".

    A concurrent double-mint window is NOT opened: the flip only removes rows
    whose link is already dead, and the partial unique index still serialises
    the two INSERTs (the loser is mapped to the documented 409).

    Two callers, deliberately: ``invitation_mint`` scopes it to the (org, email)
    it is about to replace, so a re-invite works whether or not a sweep has
    run; ``hosted_api._sweep_expired_invitations`` runs it unscoped on the
    boot/periodic sweep seam so the terminal-state backlog is materialised for
    EVERY other reader too. A sweep with no live caller is the #1890 bug — the
    mint-path call is what makes correctness independent of the sweep.
    """
    now = now or datetime.now(UTC).isoformat()
    filters: list[tuple[str, str, object]] = [
        ("status", "eq", "pending"), ("expires_at", "lte", now)]
    if org_id is not None:
        filters.append(("org_id", "eq", org_id))
    if email is not None:
        filters.append(("email", "eq", email))
    flipped = cp.query(
        "invitations",
        method="PATCH",
        select=["id"],
        filters=filters,
        json_body={"status": "expired"},
    )
    return len(flipped or [])


def invitation_mint(cp, org_id: str, email: str, role: str,
                    invited_by: str, expires_days: int = 7,
                    inviter_email: str | None = None) -> dict:
    """Create a pending invitations row; returns the plaintext token ONCE.

    The token is minted here and stored only as ``lookup_hash`` (SHA-256(pepper
    + token), plan P1-1) — the hash is computed in-process via
    ``tortoise.auth.lookup_hash``; the plaintext is returned to the caller
    exactly once. Acceptance is an O(1) indexed lookup_hash match, no scan.

    Dedup: the 0008 partial unique index (org_id, email) WHERE
    status='pending' — a duplicate PENDING invite raises InvitationError(409);
    accepted/revoked/EXPIRED invites don't block a fresh re-invite.
    "expired" is the load-bearing word there: the index predicate is IMMUTABLE,
    so it cannot compare ``expires_at`` to ``now()``, and an invite that dies by
    the clock used to keep ``status='pending'`` forever and 409 every re-invite
    (#8089). ``expire_stale_invitations`` is therefore run for THIS (org, email)
    before the dup pre-check — the stale row becomes ``expired``, drops out of
    the index, and the insert lands. The pre-check below stays the friendly
    fast-path and the index stays the authoritative dedup; the flip only ever
    touches a link that is already dead.

    Role: 0008 CHECK closes the enum to 'admin' | 'member' (owner is not
    invitable — single-owner model, D7 #574).
    """
    import uuid
    from datetime import datetime, timedelta

    from tortoise.auth import lookup_hash as _lookup_hash

    role = (role or "member").strip().lower()
    email = (email or "").strip().lower()
    if not org_id or not email or "@" not in email:
        raise InvitationError("org_id and valid email required", status=422)
    if role not in ("admin", "member"):
        raise InvitationError("role must be 'admin' or 'member'", status=422)

    # #8089: retire THIS address's clock-expired pending row BEFORE the dup
    # pre-check and the insert. Scoped (never a global sweep on a request path)
    # and conditional on status='pending' AND expires_at <= now, so a live
    # invite is untouched and the 409 below keeps its meaning.
    expire_stale_invitations(cp, org_id=org_id, email=email)

    dup = cp.query(
        "invitations",
        select=["id"],
        filters=[("org_id", "eq", org_id), ("email", "eq", email),
                 ("status", "eq", "pending")],
    )
    if dup:
        raise InvitationError(
            f"Pending invitation already exists for {email} in this organization",
            status=409,
        )

    token = str(uuid.uuid4())
    iid = uuid.uuid4().hex[:26]
    now = datetime.now(UTC)
    expires_at = (now + timedelta(days=expires_days)).isoformat()
    try:
        cp.query(
            "invitations",
            method="POST",
            json_body={
                "id": iid,
                "org_id": org_id,
                "lookup_hash": _lookup_hash(token),
                "role": role,
                "invited_by": invited_by,
                "inviter_email": inviter_email,
                "email": email,
                "status": "pending",
                "expires_at": expires_at,
            },
        )
    except RuntimeError as e:
        # Concurrent duplicate mint: the partial unique index (org_id, email)
        # WHERE status='pending' rejects the loser with PostgREST 409 — map
        # that to the documented InvitationError(409) instead of a 500
        # (code-review P2, PR #864). The pre-check above is a friendly
        # fast-path; the index is the authoritative dedup.
        if "HTTP 409" in str(e):
            raise InvitationError(
                f"Pending invitation already exists for {email} in this organization",
                status=409,
            ) from e
        raise
    return {"id": iid, "email": email, "role": role,
            "expires_at": expires_at, "status": "pending",
            "token": token}


def invitation_accept(cp, token: str, user_id: str,
                      user_email: str | None = None,
                      mismatch_override: str | None = None,
                      otp_code: str | None = None) -> dict:
    """Accept a pending invitation by plaintext token (lookup_hash verify).

    Atomic single-use (E2E-3): the invitation is PATCHed to status='accepted'
    with a conditional ``WHERE status='pending'`` filter carrying
    ``select=["id","status"]`` (PostgREST return=representation) — the
    PATCH's OWN matched-row count is the authoritative claim: a concurrent
    accept loses the race and its PATCH returns [] → it raises before any
    membership write (P2-1). On success the REAL org_memberships row is
    created with the INVITED role (O/I/T: accepted membership carries the
    invited role), status='active'.

    Rejects (InvitationError): unknown token (400), expired (400), used /
    already accepted (400), revoked (400), already an active member (409),
    JWT email vs invite email mismatch when the JWT carries an email (403).

    W7 v2 (#2003, invite fusion): ``mismatch_override`` ∈ {'fuse',
    'accept-mismatch'} turns the email-mismatch 403 into a mismatch-override
    accept — ONLY after the OTP proof-of-control has been verified on the
    invitation (``otp_verified_at`` recorded at the accept commit — verify
    is non-consuming and inline; a
    mismatch override without it is still a 403 — invite-hijack closed on
    BOTH override paths). The accept then proceeds under the CURRENT account
    and records the mismatch (accepted_via / accepted_mismatch /
    fused_from_email / otp_verified_by) on the invitation. Legacy callers
    (no override) keep the byte-unchanged 403.

    A previously removed/invited membership row for (user, org) is
    resurrected in place (registry MERGE semantics) rather than INSERTed —
    uq_member_org (user_id, org_id) would reject a duplicate row.
    """
    import uuid

    from tortoise.auth import lookup_hash as _lookup_hash

    now = datetime.now(UTC)
    h = _lookup_hash(token)
    rows = cp.query(
        "invitations",
        select=["id", "org_id", "email", "role", "status", "expires_at"],
        filters=[("lookup_hash", "eq", h)],
    )
    if not rows:
        raise InvitationError("Invalid or expired invite token")
    inv = rows[0]

    status = inv.get("status") or "pending"
    if status != "pending":
        if status == "accepted":
            raise InvitationError("Invitation has already been accepted")
        if status == "revoked":
            raise InvitationError("Invitation has been revoked")
        if status == "expired":
            # #8089: 'expired' used to be reachable only through the admin
            # expire-now action; the clock-expiry sweep now MATERIALISES it for
            # every invite whose expires_at passed, so this is the common shape
            # for a dead link. Same wording as the derived-expiry branch below:
            # the mechanism that retired the row is not the invitee's business,
            # and "not pending" told them nothing actionable.
            raise InvitationError("Invite token expired")
        raise InvitationError("Invitation is not pending")
    exp = _parse_ts(inv.get("expires_at"))
    if exp is not None and exp <= now:
        raise InvitationError("Invite token expired")

    email_mismatch = bool(
        user_email and (inv.get("email") or "").strip().lower()
        != user_email.strip().lower())
    if email_mismatch and mismatch_override is None:
        # Invitee must be the invitee's account (registry-path guard, #574).
        raise InvitationError("Invite email does not match this account",
                              status=403)
    otp_verified_by = None
    if email_mismatch and mismatch_override is not None:
        # W7 v2: BOTH mismatch-override paths (fuse + accept-mismatch) are
        # OTP-gated — the seam verifies the submitted code itself (defense
        # in depth: a code-less or wrong-code mismatch-override can never
        # reach the accept write). Verify is NON-consuming: the code is
        # consumed at the conditional single-use PATCH below, so the quota /
        # capacity 402s raised between here and the PATCH never burn it. The
        # otp_* columns are touched ONLY on the v2 path — legacy accepts
        # never read them (no schema coupling before the migration lands).
        if mismatch_override not in ("fuse", "accept-mismatch"):
            raise InvitationError(
                "path must be 'fuse' or 'accept-mismatch'", status=422)
        if not otp_code:
            raise InvitationError(
                "Verification code required to accept on a mismatched email",
                status=403)
        _otp_outcome = invitation_otp_verify(
            cp, inv["id"], code=otp_code, now=now.isoformat())
        if _otp_outcome != "ok":
            raise InvitationError(
                "Invalid or expired verification code", status=403)
        otp_verified_by = user_id

    # Existing membership for (user, org) — any status.
    existing = cp.query(
        "org_memberships",
        select=["id", "status"],
        filters=[("user_id", "eq", user_id), ("org_id", "eq", inv["org_id"])],
    )
    if existing and existing[0].get("status") == "active":
        raise InvitationError("Already a member of this team", status=409)

    # Quota/tier gate (code-review P2, PR #864): the registry accept path
    # routes through membership_create → max_users gate → 402 on quota. An
    # invite minted on Team tier and accepted after a downgrade to free must
    # not exceed the free tier's 1-user limit — mirror the gate here.
    org = org_by_id(cp, inv["org_id"])
    if org is None:
        raise InvitationError("Team no longer exists", status=404)
    if org.get("deleted_at"):
        # #302: a soft-deleted org must not mint memberships. Closes the
        # race between the delete cascade and a concurrent accept (the
        # membership kill-switch and the invitation revoke are separate
        # writes).
        raise InvitationError("Team is scheduled for deletion", status=410)
    if org.get("suspended_at"):
        # #1853: a suspended org must not mint memberships either — the
        # invite may predate the suspension, but the membership would be
        # dead on arrival (every subsequent call 403s). Parity with the
        # deleted_at kill-switch above.
        raise InvitationError("Team is suspended", status=403)
    # #8893: lazy grace degrade — past_due past grace_until resolves to free,
    # so both the join-side free-cap and the seat cap use the effective tier.
    from tortoise.billing import effective_tier
    from tortoise.pricing import tier_limits
    tier = effective_tier(org)
    grace_degraded = tier != (org.get("tier") or "free")
    # #1875/#1877 (P1 cycle-2): join-side free-cap on the TOKEN entry point
    # too — a free-capped invitee must not join a free (or downgraded-window)
    # org via the email link. Non-consuming (before the single-use PATCH).
    if (org.get("subscription_status") not in _BILLING_ACTIVE_STATUSES
            or grace_degraded) \
            and count_active_free_memberships(cp, user_id) >= 1:
        from tortoise.quota import tier_required_payload
        raise InvitationError(
            tier_required_payload(
                "You already have a free team — this team "
                "requires a paid plan to join",
                feature="team_join", current_tier=tier),
            status=402)
    lim = tier_limits(tier)
    from tortoise.quota import coerce_limit
    _max_users = coerce_limit(
        lim.get("max_users_per_team") if grace_degraded else org.get("max_users"),
        "max_users", default=lim.get("max_users_per_team"),
        org_id=inv["org_id"])
    if _max_users is not None:
        member_count = cp.query(
            "org_memberships",
            select=["id"],
            filters=[("org_id", "eq", inv["org_id"]),
                     ("status", "eq", "active")],
        )
        if len(member_count) >= _max_users:
            from tortoise.quota import member_limit_payload
            raise InvitationError(
                # The TARGET org's seat cap: the accepting user's Billing page
                # cannot lift it, so no Free billing nudge (#18102).
                member_limit_payload(
                    "Member limit reached",
                    used=len(member_count), limit=_max_users),
                status=402)

    # Single-use: conditional PATCH (status='pending' filter) then verify.
    accept_body: dict = {"status": "accepted", "accepted_at": now.isoformat()}
    if email_mismatch and mismatch_override is not None:
        # W7 v2 record: mismatch-override accepts are never silent — the
        # invite carries the path, the original invited email (fused_from)
        # and the OTP proof. The code is CONSUMED here (single-use at
        # commit — same conditional PATCH as the token single-use).
        accept_body.update({
            "accepted_via": mismatch_override,
            "accepted_mismatch": True,
            "fused_from_email": inv.get("email"),
            "otp_hash": None,
            "otp_expires_at": None,
            "otp_attempts": 0,
            "otp_verified_at": now.isoformat(),
            "otp_verified_by": otp_verified_by,
        })
    claimed = cp.query(
        "invitations",
        method="PATCH",
        select=["id", "status"],
        filters=[("id", "eq", inv["id"]), ("status", "eq", "pending")],
        json_body=accept_body,
    )
    if not claimed:
        # P2-1 (concurrency review): the single-use claim must be
        # AUTHORITATIVE — a concurrent accept's conditional PATCH (same
        # status='pending' filter) may have already flipped this row to
        # 'accepted', in which case OUR PATCH matched 0 rows and
        # return=representation returns []. A follow-up GET can't
        # distinguish "I won the race" from "someone else won first" — the
        # loser would read status='accepted' (the winner's) and fall
        # through to mint a SECOND membership. The PATCH's own matched-row
        # count IS the claim: non-empty ⟺ this request won the single-use
        # race. Loser raises here, never a second membership.
        raise InvitationError("Invitation has already been accepted")

    membership_id = uuid.uuid4().hex[:26]
    try:
        if existing:
            cp.query(
                "org_memberships",
                method="PATCH",
                filters=[("id", "eq", existing[0]["id"])],
                json_body={"role": inv["role"], "status": "active",
                           "invited_email": inv.get("email"),
                           "updated_at": now.isoformat()},
            )
        else:
            cp.query(
                "org_memberships",
                method="POST",
                json_body={
                    "id": membership_id,
                    "user_id": user_id,
                    "org_id": inv["org_id"],
                    # 0001 NOT NULL columns; key_hash='pending' is the
                    # reconcilable-placeholder sentinel (an invited member has no
                    # key of their own — session keys live in api_keys).
                    "org_name": (org or {}).get("name") or "",
                    "key_hash": "pending",
                    "graph_name": (org or {}).get("graph_name") or "",
                    "role": inv["role"],  # invited role preserved (O/I/T)
                    "status": "active",
                    "invited_email": inv.get("email"),
                },
            )
    except Exception:
        # Compensating write (code-review P2, PR #864): the invite was already
        # consumed above — if the membership write fails (transient
        # control-plane error), roll the invite back to pending so the invitee
        # can retry instead of burning the invite permanently. Best-effort:
        # if THIS rollback also fails, the original error propagates (500) and
        # the invite stays consumed — an operator can re-mint.
        try:  # noqa: SIM105
            cp.query(
                "invitations",
                method="PATCH",
                filters=[("id", "eq", inv["id"])],
                json_body={"status": "pending", "accepted_at": None},
            )
        except Exception:
            pass
        raise
    res = {"org_id": inv["org_id"], "role": inv["role"]}
    if email_mismatch and mismatch_override is not None:
        res["accepted_via"] = mismatch_override
        res["mismatch"] = {"invited_email": inv.get("email"),
                            "recorded": True}
    return res


def invitation_info_by_token(cp, token: str) -> dict | None:
    """Public invite-info lookup by plaintext token (#1177).

    Returns the display fields for the accept page: org_id, role, expires_at,
    inviter_email — or None for unknown/expired/consumed tokens. The token is
    matched via its lookup_hash (O(1) index, same as accept). Only display-safe
    fields are returned: never the lookup_hash or the invitee email.
    """
    from datetime import datetime  # noqa: F401, I001
    from tortoise.auth import lookup_hash as _lookup_hash

    rows = cp.query(
        "invitations",
        select=["id", "org_id", "role", "inviter_email", "expires_at",
                "status", "accepted_at"],
        filters=[("lookup_hash", "eq", _lookup_hash(token))],
    )
    if not rows:
        return None
    row = rows[0]
    # Consumed or revoked invites are not accept-able — treat as unknown.
    if row.get("status") not in (None, "pending") or row.get("accepted_at"):
        return None
    return {
        "org_id": row["org_id"],
        "role": row.get("role", "member"),
        "inviter_email": row.get("inviter_email"),
        "expires_at": row.get("expires_at"),
    }


def invitation_row_by_token(cp, token: str) -> dict | None:
    """Resolve a PENDING + unexpired invitation ROW by plaintext token
    (#2003 W7 v2 pre-resolution — the mismatch branch + OTP endpoint need the
    invite email/id BEFORE any accept write). Returns None on unknown /
    consumed / revoked / expired (the caller falls through to the legacy
    flow, which raises the matching 400)."""
    from tortoise.auth import lookup_hash as _lookup_hash

    rows = cp.query(
        "invitations",
        select=["id", "org_id", "email", "role", "status",
                "accepted_at", "expires_at"],
        filters=[("lookup_hash", "eq", _lookup_hash(token))],
    )
    if not rows:
        return None
    row = rows[0]
    if row.get("accepted_at") is not None or (
            row.get("status") or "pending") != "pending":
        return None
    exp = _parse_ts(row.get("expires_at"))
    if exp is not None and exp <= datetime.now(UTC):
        return None
    return row


def invitation_rescind(cp, invitation_id: str, org_id: str,
                       actor_user_id: str) -> dict:
    """Owner/admin rescind — set status='revoked' (soft delete).

    Scoped to the actor's org (an invite id from another org is a 404).
    Idempotent for already-revoked invites (mirrors the registry SDK); an
    ACCEPTED (used) invite cannot be rescinded — the membership already
    exists.

    #8089: 'expired' is idempotent too, for the same reason 'revoked' is. Until
    the clock-expiry sweep existed, nothing ever wrote 'expired' for a clock
    expiry, so a dead link still read ``pending`` here and the
    status-conditional PATCH below matched — this call answered
    ``{"revoked": True}``. Now either half of that fix RETIRES the row (the
    scheduled sweep, or the mint-path flip for that org+email), and the same
    admin call fell through to the concurrent-accept 409 — on a row the
    dashboard's pending list can still show (``pending_invitations`` has no
    expiry filter). 'expired' is as terminal as 'revoked', and the terminal
    answer must not depend on WHICH mechanism retired the row, so both are
    answered idempotently.
    """
    mem = membership_for_user_org(cp, actor_user_id, org_id)
    if not mem or mem["role"] not in ("owner", "admin"):
        raise InvitationError("Requires owner or admin role in team", status=403)

    rows = cp.query(
        "invitations",
        select=["id", "status", "org_id"],
        filters=[("id", "eq", invitation_id), ("org_id", "eq", org_id)],
    )
    if not rows:
        raise InvitationError("Invitation not found", status=404)
    inv = rows[0]
    if inv.get("status") == "accepted":
        raise InvitationError(
            "Invitation already accepted — cannot rescind", status=409)
    if inv.get("status") in ("revoked", "expired"):
        # 'expired' joins 'revoked': both are terminal, so both are a no-op
        # success (#8089). The row's status is deliberately NOT rewritten —
        # the expiry instant is the truth of when the invite died (only admin
        # expire-now stamps ``expires_at``).
        return {"revoked": True, "already": True,
                "invitation_id": invitation_id}
    # Status-conditional PATCH + re-read (code-review P2, PR #864): a
    # concurrent accept between our read and this PATCH must win — rescinding
    # a just-consumed invite would leave a membership with an invite that
    # says revoked. Only a row still 'pending' flips; otherwise 409.
    cp.query(
        "invitations",
        method="PATCH",
        filters=[("id", "eq", invitation_id), ("status", "eq", "pending")],
        json_body={"status": "revoked"},
    )
    check = cp.query(
        "invitations", select=["status"], filters=[("id", "eq", invitation_id)],
    )
    if not check or check[0].get("status") != "revoked":
        raise InvitationError(
            "Invitation no longer pending — cannot rescind", status=409)
    return {"revoked": True, "invitation_id": invitation_id}


def pending_invitations(cp, org_id: str) -> list[dict]:
    """Pending (unused) invites for an org — dashboard surface, oldest first.

    The actionable set: only status='pending' rows are returned (consumed /
    revoked invites are excluded; list_members shows the resulting
    memberships).
    """
    return cp.query(
        "invitations",
        select=["id", "org_id", "role", "invited_by", "email", "status",
                "expires_at", "created_at"],
        filters=[("org_id", "eq", org_id), ("status", "eq", "pending")],
        order="created_at",
    )


# ── Onboarding / email / GitHub connect (plan Task 6) ───────────────────────
#
# onboarding_state is jsonb in migration 0006 (real JSON object — no
# string-wrapping, unlike the FalkorDB registry path which stores a JSON
# string). github_token_enc is column-REVOKEd from anon/authenticated;
# service_role (this client) is the ONLY reader/writer in Supabase mode.


def org_onboarding_state(cp, org_id: str) -> dict | None:
    """Read ``teams.onboarding_state`` (jsonb) for an org.

    Returns the stored state merged over the hosted default shape
    (``hosted_api._ONBOARDING_DEFAULT_STATE`` — same shape the registry path
    auto-initializes to), so callers never see a partial dict for an existing
    row. None when the org row does not exist — the caller mirrors the
    registry ``MATCH``-no-op (a missing org reads as defaults without
    writing). Unknown stored keys are PRESERVED on the merge (mirrors the
    registry ``state.update(stored)`` semantics — dropping them would let a
    later write-back permanently erase keys the whitelist doesn't know,
    e.g. ``completed_at``/``github_index_job_id``; code-review P2, PR #861).
    """
    # Deferred import: hosted_api imports this module inside functions (#851
    # pattern), so a module-level import here would create a cycle. By call
    # time hosted_api is fully loaded.
    from tortoise.hosted_api import _ONBOARDING_DEFAULT_STATE
    cached = _memo_org_row_get(cp, org_id, ["onboarding_state"])
    if cached is None and _ORG_ROW_MEMO.get() is not None:
        full = _memo_load_full_org_row(cp, org_id)
        if full is None:
            return None
        stored_row = full
    elif cached is None:
        rows = cp.query(
            "organizations", select=["onboarding_state"],
            filters=[("id", "eq", org_id)]
        )
        if not rows:
            return None
        _memo_org_row_put(cp, org_id, rows[0])
        stored_row = rows[0]
    else:
        stored_row = cached
    state = dict(_ONBOARDING_DEFAULT_STATE)
    stored = stored_row.get("onboarding_state")
    if isinstance(stored, dict):
        state.update(stored)  # preserve unknown keys (registry parity)
    return state


def update_onboarding_state(cp, org_id: str, state_dict: dict) -> None:
    """PATCH ``teams`` SET onboarding_state = state_dict (jsonb).

    PostgREST accepts the JSON object directly in the PATCH body (the
    ``query()`` json_body path sends it verbatim) — no string-wrapping. Raises
    on failure (fail-closed): a dropped onboarding write must surface as an
    error, never silently lose progress.
    """
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"onboarding_state": state_dict},
    )
    invalidate_org_row_memo(org_id)

def cas_update_onboarding_state(cp, org_id: str, state_dict: dict,
                                expected_version: int) -> bool:
    """#3553: conditional (compare-and-set) PATCH of ``organizations.onboarding_state``.

    A TRUE atomic CAS on the Supabase leg: ONE PostgREST PATCH whose WHERE
    carries the version guard, with ``Prefer: return=representation`` (a
    non-empty ``select``; see ``query``) so the response body is non-empty IFF
    the row matched. PostgREST issues a single
    ``UPDATE ... WHERE id = ... AND <version guard>``; PostgreSQL re-evaluates
    the guard against the latest committed row under READ COMMITTED, so two
    racing writers cannot both match — the loser gets ``[]`` and retries.

    Returns True iff the guarded write applied.

    The version lives INSIDE the jsonb dict (``state_version``) — the
    ``organizations`` table has no version column, and adding one is a schema
    migration whose deploy order would be a launch-path hazard, while a jsonb
    path filter needs no migration. ``expected_version == 0`` means "never
    CAS-written": the guard is ``onboarding_state->>state_version IS NULL``,
    which is the only representable form of 0 — the CAS always stores
    ``expected + 1 >= 1``, so a stored literal 0 is unreachable.
    """
    from tortoise.hosted_api import _STATE_VERSION_KEY

    payload = dict(state_dict)
    payload[_STATE_VERSION_KEY] = expected_version + 1
    guard_col = f"onboarding_state->>{_STATE_VERSION_KEY}"
    guard = ((guard_col, "is", None) if expected_version == 0
             else (guard_col, "eq", str(expected_version)))
    rows = cp.query(
        "organizations",
        method="PATCH",
        select=["id"],
        filters=[("id", "eq", org_id), guard],
        json_body={"onboarding_state": payload},
    )
    if rows:
        invalidate_org_row_memo(org_id)
    return bool(rows)


def org_email(cp, org_id: str) -> str | None:
    """Read ``teams.email`` for an org (None when the row is missing)."""
    rows = cp.query("organizations", select=["email"], filters=[("id", "eq", org_id)])
    return rows[0]["email"] if rows else None


def org_name(cp, org_id: str) -> str | None:
    """Read ``teams.name`` (the org display name) for an org (None when the
    row is missing) — #1999 (W3) hosted seed anchor data (DM-3: org display
    name ← teams.name, never invented)."""
    rows = cp.query("organizations", select=["name"], filters=[("id", "eq", org_id)])
    return rows[0]["name"] if rows else None


def update_org_email(cp, org_id: str, email: str) -> None:
    """PATCH ``teams`` SET email (onboarding flow writes the signup email)."""
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"email": email},
    )
    invalidate_org_row_memo(org_id)


def org_onboarding_email_sent(cp, org_id: str) -> bool | None:
    """Marker read: True once the #2406 signup-email was accepted by the
    provider (teams.onboarding_email_sent_at set); False when unset; None
    when the org row does not exist."""
    rows = cp.query(
        "organizations", select=["onboarding_email_sent_at"],
        filters=[("id", "eq", org_id)],
    )
    if not rows:
        return None
    return rows[0].get("onboarding_email_sent_at") is not None


def set_org_onboarding_email_sent(cp, org_id: str) -> bool:
    """Rowcount-gated marker stamp (#2406): PATCH
    ``onboarding_email_sent_at = now()`` WHERE id AND the marker is still
    NULL (return=representation). True only when THIS call performed the
    stamp (one row updated) — a marker already set (concurrent provision /
    replay raced us) returns False and the provider Idempotency-Key
    ``onboarding:{org_id}`` collapsed the duplicate send, bounded by that key's 24 h window."""
    rows = cp.query(
        "organizations",
        select=["id"],
        filters=[("id", "eq", org_id),
                 ("onboarding_email_sent_at", "is", None)],
        method="PATCH",
        json_body={"onboarding_email_sent_at":
                   datetime.now(timezone.utc).isoformat()},  # noqa: UP017
    )
    return bool(rows)


# ── #13998 capacity-notice high-water mark (migration 20261120000001) ──────
#
# The durable "exactly one send per threshold per account, ever" ledger for the
# 80 %/100 % capacity notices (`tortoise/capacity_notice.py`). ONE integer
# column holding the HIGHEST threshold ever notified, not one column per
# threshold: two independent markers let a lagging 80 % pass email "at 80 %"
# AFTER a 100 % notice went out. A high-water mark makes the legal send
# `threshold > mark` and the sequence monotone by construction.

def org_storage_notice_pct(cp, org_id: str) -> int | None:
    """The highest capacity-notice threshold already sent for this account.

    ``None`` means NO NOTICE HAS BEEN SENT — and also covers an org row that
    does not exist, and a value that is not an integer. None of those are
    distinguished on purpose: every caller enumerates orgs from the table
    itself, so a missing row is not a state a caller can be in, and returning a
    sentinel for it would invite a caller to branch on a case that cannot
    occur; an unparseable figure is read as NO MARK because a re-send is the
    safe direction (the provider Idempotency-Key collapses the duplicate inside
    its 24 h window).

    ⛔ A row whose COLUMN is missing (one migration behind) does NOT read as
    ``None`` — it RAISES. ``cp.query`` raises ``RuntimeError`` on any status
    ≥ 300, and PostgREST answers an unknown column with HTTP 400 carrying one of
    TWO documented body shapes: ``PGRST204`` ("the column specified in the
    ``columns`` query parameter is not found") or PostgreSQL's own ``42703``
    forwarded as a 400. WHICH one a ``select=`` rejection carries is neither
    stated by the reference for ``select=`` nor observable here — this seam
    renders only the status and discards the body — so it is not claimed, and an
    earlier cut of this line concluded that ``42703`` "is the shape it would
    see" (#14038 fix lane, after the review's R2: an unmeasured vendor
    attribution, the same class the review found in the sentence it replaced). That is
    deliberate, not an oversight: the mark is the LEDGER, and an unreadable
    ledger must FAIL CLOSED (the caller reports ``notice-mark-unavailable``)
    rather than read as “never notified”, which would re-send the one-shot
    notice every interval forever — ``capacity_notice`` states the same rule at
    its ``_ACCOUNT_DRIFT_SOFT`` block, which lists the columns whose absence may
    DEGRADE and DELIBERATELY excludes this one. This reader therefore carries NO
    ladder (it is
    not an additive tier): the fail-soft half is the CALLER's
    ``try``/``except`` around the pre-send re-read, not this function's.
    """
    rows = cp.query(
        "organizations", select=["storage_notice_pct"],
        filters=[("id", "eq", org_id)],
    )
    if not rows:
        return None
    value = rows[0].get("storage_notice_pct")
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        # An unreadable figure is NO MARK, and a re-send is the direction that is
        # safe: the provider Idempotency-Key collapses the duplicate within its
        # 24 h window, and a customer receiving one extra capacity notice is a far
        # smaller harm than a mark that silently suppresses every future notice.
        return None


def set_org_storage_notice_pct(cp, org_id: str, pct: int,
                               *, previous: int | None) -> bool:
    """Rowcount-gated compare-and-swap of the capacity-notice mark (#13998).

    TRUE only when THIS call moved the mark: the PATCH carries the value the
    caller READ (``previous``) as its guard, so a concurrent pass holding a
    stale view cannot stamp over a newer one, and two passes that both saw
    ``None`` cannot both claim the same first send.

    ⛔ SEND-THEN-STAMP (the #2406 posture, mirrored): the caller stamps only
    after the provider ACCEPTS, so a failed send stays retryable. The crash
    window between accept and stamp is covered by the provider Idempotency-Key
    ``capacity-notice:{org_id}:{pct}``, inside its 24 h window and not beyond it.

    ⛔ MONOTONE: a stamp may never LOWER the mark. The guard already makes that
    unreachable (a lower threshold only reaches here when it is above the value
    it read), and the explicit comparison below keeps it true if a future caller
    arrives with a different read order.
    """
    if previous is not None and int(pct) <= int(previous):
        return False
    guard: tuple[str, str, object] = (
        ("storage_notice_pct", "is", None) if previous is None
        else ("storage_notice_pct", "eq", int(previous)))
    rows = cp.query(
        "organizations",
        select=["id"],
        filters=[("id", "eq", org_id), guard],
        method="PATCH",
        json_body={"storage_notice_pct": int(pct)},
    )
    return bool(rows)


# ── #1765 identity seam (migration 20260827000001) ──────────────────────────
_UNLINK_ERROR_CODES = {
    "floor_violated": (409, "Removing this login method would leave fewer than "
                            "two ways to sign in — add another first"),
    "identity_not_found": (409, "This login method does not belong to your account"),
}


def user_identity_inventory(cp, user_id: str) -> dict:
    """Call the user_identity_inventory SECURITY DEFINER RPC (20260827000001).

    Returns the login-method inventory: methods (provider/provider_id list),
    has_password, email_method, login_methods, keys_tier, banner.show.
    Raises RuntimeError (fail-closed) on control-plane failure.

    ⛔ ``rpc_value``, not ``rpc``: the function RETURNS jsonb, and
    ``Prefer: return=minimal`` (what ``rpc`` sends) does not echo a VOLATILE
    SECURITY DEFINER body — ``rpc`` returns ``None`` in production, and the
    caller then read ``None`` as the inventory. Found while fixing #3025, which
    hit the identical shape in the OAuth mint; the same-double change that
    models the transport reddened the three ``TestIdentitySeam`` tests that had
    been passing only because the double echoed the body.
    """
    return cp.rpc_value("user_identity_inventory", {"p_user_id": user_id})


def reserve_unlink(cp, user_id: str, identity_id: str) -> dict:
    """Call the reserve_unlink SECURITY DEFINER RPC (20260827000001).

    Atomically reserves an unlink permit iff (login_methods - pending - 1)
    >= 2 (the partial unique index is the two-tab backstop). Raises
    ClaimError (409) on floor violations / unknown identities; RuntimeError
    (fail-closed) on control-plane failure.

    ⛔ ``rpc_value`` for the same transport reason as
    :func:`user_identity_inventory` — the function RETURNS jsonb.
    """
    try:
        return cp.rpc_value("reserve_unlink", {
            "p_user_id": user_id, "p_identity_id": identity_id})
    except RuntimeError as e:
        msg = str(e)
        for code, (status, detail) in _UNLINK_ERROR_CODES.items():
            if code in msg:
                raise ClaimError(detail, status=status, code=f"unlink_{code}") from e
        raise


def store_link_intent(cp, *, nonce: str, user_id: str, provider: str,
                     expires_at: str) -> None:
    """Insert a link-intent row (20260827000001 link_intents table).

    Called by hosted_api link-intent AFTER the signed ref is minted. The
    row is the consumed-once + TTL + ownership backstop for link-commit.
    """
    cp.query("link_intents", method="POST", json_body={
        "nonce": nonce, "user_id": user_id, "provider": provider,
        "expires_at": expires_at,
    })


def consume_link_intent(cp, *, nonce: str, user_id: str,
                       consumed_at: str) -> int:
    """Guarded consume: mark an intent consumed iff it exists, is pending,
    unexpired, and belongs to the user. Returns rows affected (0 = already
    consumed / expired / wrong user — the caller rejects). SQL-level
    consumed-once parity (migration 20260827000001 suite asserts the same
    guarded-UPDATE semantics).
    """
    rows = cp.query(
        "link_intents",
        method="PATCH",
        select=["nonce"],  # return=representation — both backends echo rows
        filters=[("nonce", "eq", nonce),
                 ("user_id", "eq", user_id),
                 ("consumed_at", "is", None),
                 ("expires_at", "gt", consumed_at)],  # #1765 review: parity with
                                                     # the SQL guarded-UPDATE
                                                     # (expired intents are NOT
                                                     # consumed — the caller's
                                                     # expired branch handles)
        json_body={"consumed_at": consumed_at},
    )
    return len(rows)


def consume_unlink_permit(cp, *, user_id: str, consumed_at: str) -> int:
    """Mark a user's pending unlink permit consumed (unlink success OR
    compensation on failure — the permit must never deadlock the unique
    index). Returns rows affected."""
    rows = cp.query(
        "user_unlink_permits",
        method="PATCH",
        select=["id"],
        filters=[("user_id", "eq", user_id), ("consumed_at", "is", None)],
        json_body={"consumed_at": consumed_at},
    )
    return len(rows)


_EMAIL_CACHE_TTL_S = 60.0
_EMAIL_CACHE_MAX = 1024
_user_email_cache: dict[str, tuple[str | None, float]] = {}


def user_email(user_id: str, *, timeout: float = 2.0) -> str | None:
    """Resolve a Supabase auth user's email via the GoTrue admin API.

    Best-effort: missing config, non-UUID ids, transport errors, non-200
    responses and unreadable bodies all return None. Never raises and never
    logs the service key or response body. Results (including misses) are
    cached briefly so member listings do not re-hit GoTrue per request.
    """
    if not _is_uuid(user_id):
        return None
    uid = str(_uuid.UUID(user_id.strip()))
    now = time.monotonic()
    hit = _user_email_cache.get(uid)
    if hit is not None and hit[1] > now:
        return hit[0]
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = _service_key()
    if not url or not key:
        return None
    email: str | None = None
    try:
        resp = httpx.get(
            f"{url}/auth/v1/admin/users/{uid}",
            headers={"Authorization": f"Bearer {key}", "apikey": key},
            timeout=timeout,
        )
    except Exception:
        resp = None
    if resp is not None and resp.status_code == 200:
        try:
            email = (resp.json() or {}).get("email") or None
        except Exception:
            email = None
    if len(_user_email_cache) >= _EMAIL_CACHE_MAX:
        _user_email_cache.clear()
    _user_email_cache[uid] = (email, now + _EMAIL_CACHE_TTL_S)
    return email


def owner_email(cp, org_id: str) -> str | None:
    """Resolve an org's owner email (#1765 abuse-notify re-point): the
    ACTIVE owner's Supabase user email via the GoTrue admin API, falling
    back to None on anon/zero-owner orgs or any admin/transport error (the
    caller falls back to teams.email, then the ops inbox). Never raises.
    """
    uid = owner_user_id(cp, org_id)
    if not uid:
        return None
    return user_email(uid, timeout=10.0)


def membership_by_identity(cp, identity: str) -> dict | None:
    """Find an ACTIVE UNCLAIMED owner membership by its identity anchor
    (reg-<hash> / anon-). The #1765 register idempotency re-anchor: a
    leftover reg- owner row means the email was already registered."""
    rows = cp.query(
        "org_memberships",
        select=["org_id"],
        filters=[("identity", "eq", identity), ("role", "eq", "owner"),
                 ("status", "eq", "active"), ("user_id", "is", None)],
    )
    return rows[0] if rows else None


def owner_user_id(cp, org_id: str) -> str | None:
    """Resolve an org's ACTIVE OWNER user_id (None for anon/zero-owner
    orgs). The abuse-notify re-point (#1765) composes this with the GoTrue
    admin seam (hosted_api) to read the owner's email."""
    rows = cp.query(
        "org_memberships",
        select=["user_id"],
        filters=[("org_id", "eq", org_id), ("role", "eq", "owner"),
                 ("status", "eq", "active")],
    )
    return rows[0]["user_id"] if rows else None


def github_credentials(cp, org_id: str) -> dict:
    """Read the encrypted GitHub token + org from ``teams``.

    github_token_enc is column-REVOKEd from anon/authenticated (migration
    0006) — this service-role seam is the ONLY read path for it in Supabase
    mode. Returns ``{"github_token_enc": ..., "github_org": ...}`` (both None
    when the org row is missing).
    """
    rows = cp.query(
        "organizations",
        select=["github_token_enc", "github_org"],
        filters=[("id", "eq", org_id)],
    )
    if not rows:
        return {"github_token_enc": None, "github_org": None}
    return {
        "github_token_enc": rows[0].get("github_token_enc"),
        "github_org": rows[0].get("github_org"),
    }


def store_github_credentials(cp, org_id: str, *, token_enc: str, org: str) -> None:
    """PATCH ``teams`` SET github_token_enc + github_org (service role).

    Rotation (plan Task 6 "rotation documented"): every OAuth reconnect —
    ``github_callback`` running connect again — PATCHes a fresh encrypted
    token over the old one in place; the previous ciphertext is simply
    replaced, so rotation needs no separate endpoint or background job.
    """
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"github_token_enc": token_enc, "github_org": org},
    )


def clear_github_credentials(cp, org_id: str) -> None:
    """Clear ``teams.github_token_enc`` + ``github_org`` (service role).

    #4946: the disconnect endpoint's local half — the encrypted OAuth token
    is removed, not merely a dashboard flag flipped. ``None`` PATCHes both
    columns to NULL; a missing org row is a no-op, so a repeated disconnect
    is idempotent.
    """
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body={"github_token_enc": None, "github_org": None},
    )


# ── Connector CRUD (#2636, epic #2632) ─────────────────────────────────
# Follows the github_credentials pattern: service-role seam reads/writes
# credential_enc; anon/authenticated cannot access the encrypted credential.
#
# ⛔ TENANCY IS THE WHERE CLAUSE. Every call below runs on the service-role
# key, which BYPASSES RLS — so the filter this seam builds is the ONLY boundary
# between org A and org B. A helper that filtered on ``id`` alone let any
# authenticated session in ANY org read (receiving the ciphertext), mutate, or
# DELETE another org's connector (#2642 re-review P1, cross-tenant IDOR). Every
# per-connector helper therefore takes BOTH ``org_id`` and ``connector_id``
# and filters on both.
#
# ``_CONNECTOR_PUBLIC_SELECT`` is the column allow-list returned to API clients
# — everything EXCEPT ``credential_enc``. A ``select``-less PostgREST read
# returns ``*``, i.e. hands the encrypted credential back and defeats the
# column-level grants in migration 20261001000003_connectors.sql
# (renumbered forward from 20260922000001, #7634).
_CONNECTOR_PUBLIC_SELECT = [
    "id", "org_id", "source_type", "config", "sync_status",
    "sync_cursor", "last_sync_at", "last_error",
    # #16575 (migration 20261217020000): provider-neutral analytic-feed columns.
    # `graph_id` pins the target graph, `admission_scope` feeds the security
    # binding, `config_generation` is the fencing token a stale sync worker is
    # refused on, and `logical_source_key` stabilizes identity/tombstones across
    # connector disconnect/reconnect. `credential_enc` stays OUT of this list.
    "graph_id", "admission_scope", "config_generation", "logical_source_key",
    "created_at", "updated_at",
]
# The background sync sweep is the ONE intentional reader of credential_enc —
# it decrypts the credential to authenticate against the upstream API. It is
# not reachable from an HTTP handler and spans every org by design.
_CONNECTOR_SYNC_SELECT = [*_CONNECTOR_PUBLIC_SELECT, "credential_enc"]


def connector_create(cp, *, org_id: str, source_type: str,
                     config: dict | None = None,
                     credential_enc: str | None = None,
                     graph_id: str | None = None,
                     admission_scope: str = "org:default",
                     config_generation: int = 1,
                     logical_source_key: str = "") -> dict | None:
    """Create a connector row. Returns the row dict or None on failure.

    The POST echo is column-projected too: ``return=representation`` would
    otherwise hand back ``credential_enc`` (NULL at create — the OAuth seam
    sets it later) and re-expose the column this module keeps out of API
    responses.

    ``config_generation`` is the fencing token analytic-feed sync workers write
    with (#16575). It starts at 1 and every rotation-bearing write bumps it
    (``config``, ``graph_id``, ``admission_scope``, ``logical_source_key``, and
    credential rotation) so a stale worker cannot advance ``sync_cursor`` or
    commit a run under an older configuration.
    """
    rows = cp.query(
        "connectors",
        select=_CONNECTOR_PUBLIC_SELECT,
        method="POST",
        json_body={
            "org_id": org_id,
            "source_type": source_type,
            "config": config or {},
            "credential_enc": credential_enc,
            "graph_id": graph_id,
            "admission_scope": admission_scope,
            "config_generation": config_generation,
            "logical_source_key": logical_source_key,
        },
    )
    return rows[0] if rows else None


def connector_by_org(cp, org_id: str) -> list[dict]:
    """List all connectors for an org (credential_enc is NULL — only the
    service-role seam reads it)."""
    return cp.query(
        "connectors",
        select=_CONNECTOR_PUBLIC_SELECT,
        filters=[("org_id", "eq", org_id)],
        order="created_at",
    )


def connector_by_org_source(cp, org_id: str, source_type: str) -> dict | None:
    """Read THE connector for ``(org_id, source_type)`` — at most one row.

    The migration declares ``idx_connectors_org_source`` UNIQUE on
    ``(org_id, source_type)``, so this pair names exactly one connector — the
    identity an OAuth completion uses to ROTATE a credential in place rather
    than insert a second row (which the index rejects as a 23505 → HTTP 409).
    Returns None when the org has no connector for that source yet, i.e. the
    create path.

    Filters on BOTH terms, like every helper here: the service-role key
    bypasses RLS, so the WHERE clause is the tenancy boundary. The explicit
    ``select`` keeps ``credential_enc`` out of the returned row — the projection
    callers get never carries a ciphertext.
    """
    rows = cp.query(
        "connectors",
        select=_CONNECTOR_PUBLIC_SELECT,
        filters=[("org_id", "eq", org_id),
                 ("source_type", "eq", source_type)],
    )
    return rows[0] if rows else None


def connector_by_id(cp, org_id: str, connector_id: str) -> dict | None:
    """Read a single connector, scoped to its owning org.

    Filters on ``org_id`` AND ``id``: the service-role key bypasses RLS, so
    the WHERE clause is the tenancy boundary — an id-only read returned any
    org's row, ``credential_enc`` included. Returns None for a connector that
    does not exist in THIS org, so the API answers 404 instead of leaking the
    existence of another org's id."""
    rows = cp.query(
        "connectors",
        select=_CONNECTOR_PUBLIC_SELECT,
        filters=[("org_id", "eq", org_id), ("id", "eq", connector_id)],
    )
    return rows[0] if rows else None


def _cp_rows(cp, table: str, **kwargs) -> list[dict]:
    """Read/write control-plane rows through ``query_with_total`` (#16575)."""
    rows, _total = cp.query_with_total(table, **kwargs)
    return rows


def connector_by_id_with_secret(cp, org_id: str, connector_id: str) -> dict | None:
    """Read a single connector INCLUDING ``credential_enc``, org-scoped.

    The one read shape a sync worker needs (it decrypts the credential to
    authenticate upstream). Filters on ``org_id`` AND ``id`` because the
    service-role key bypasses RLS, so the WHERE clause is the ONLY tenancy
    boundary. Not reachable from an HTTP handler.
    """
    rows = _cp_rows(
        cp,
        "connectors",
        select=_CONNECTOR_SYNC_SELECT,
        filters=[("org_id", "eq", org_id), ("id", "eq", connector_id)],
    )
    return rows[0] if rows else None


_UNSET: object = object()


def connector_update(cp, org_id: str, connector_id: str, *,
                     config: dict | None = None,
                     credential_enc: str | None = None,
                     sync_status: str | None = None,
                     sync_cursor: object = _UNSET,
                     last_sync_at: str | None = None,
                     last_error: object = _UNSET,
                     graph_id: object = _UNSET,
                     admission_scope: str | None = None,
                     config_generation: int | None = None,
                     logical_source_key: str | None = None,
                     expected_config_generation: int | None = None) -> bool:
    """Update connector fields, scoped to its owning org.

    Returns True when a row in THIS org was updated and False when none
    matched (foreign or absent id, or mismatched ``expected_config_generation``).
    Asking for ``select=["id"]`` makes PostgREST answer ``return=representation``,
    which makes the affected-row count observable.
    """
    body: dict = {}
    if config is not None:
        body["config"] = config
    if credential_enc is not None:
        body["credential_enc"] = credential_enc
    if sync_status is not None:
        body["sync_status"] = sync_status
    if sync_cursor is not _UNSET:
        body["sync_cursor"] = sync_cursor
    if last_sync_at is not None:
        body["last_sync_at"] = last_sync_at
    if last_error is not _UNSET:
        body["last_error"] = last_error
    if graph_id is not _UNSET:
        body["graph_id"] = graph_id
    if admission_scope is not None:
        body["admission_scope"] = admission_scope
    if config_generation is not None:
        body["config_generation"] = config_generation
    if logical_source_key is not None:
        body["logical_source_key"] = logical_source_key
    filters: list[tuple[str, str, object]] = [
        ("org_id", "eq", org_id), ("id", "eq", connector_id),
    ]
    if expected_config_generation is not None:
        filters.append(("config_generation", "eq", expected_config_generation))
    if not body:
        return bool(cp.query(
            "connectors",
            select=["id"],
            filters=filters,
        ))
    rows = cp.query(
        "connectors",
        select=["id"],
        method="PATCH",
        filters=filters,
        json_body=body,
    )
    return bool(rows)


def oauth_org_and_connector_renew(
    cp,
    *,
    org_id: str,
    token_enc: str,
    github_org: str | None,
    source_type: str,
    credential_enc: str,
    config: dict | None = None,
    graph_id: str | None = None,
    admission_scope: str | None = None,
    logical_source_key: str | None = None,
    expected_config_generation: int | None = None,
) -> dict:
    """Atomically store OAuth org credentials and create/rotate the connector."""
    result = cp.rpc_value(
        "renew_oauth_org_and_connector",
        {
            "p_org_id": org_id,
            "p_token_enc": token_enc,
            "p_github_org": github_org,
            "p_source_type": source_type,
            "p_credential_enc": credential_enc,
            "p_config": config,
            "p_graph_id": graph_id,
            "p_admission_scope": admission_scope,
            "p_logical_source_key": logical_source_key,
            "p_expected_config_generation": expected_config_generation,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            "renew_oauth_org_and_connector returned non-dict result: "
            f"{result!r}")
    return result


def connector_delete(
    cp,
    org_id: str,
    connector_id: str,
    *,
    expected_config_generation: int | None = None,
) -> bool:
    """Delete a connector row, scoped to its owning org.

    Returns True when a row in THIS org was deleted and False when none
    exists (foreign, absent id, or mismatched generation) — the API maps False
    to 404 (or 409 when the caller checks for a concurrent reconnect).

    When ``expected_config_generation`` is provided, performs ONE atomic
    conditional ``DELETE ... WHERE org_id = ... AND id = ... AND
    config_generation = ...`` with ``select=["id"]`` (sending ``Prefer:
    return=representation``) so a stale disconnect can never delete a newly
    reconnected row. When omitted, preserves the legacy existence-read +
    DELETE sequence."""
    if expected_config_generation is not None:
        if (
            isinstance(expected_config_generation, bool)
            or not isinstance(expected_config_generation, int)
            or expected_config_generation < 1
        ):
            raise ValueError(
                "expected_config_generation must be a positive exact int, "
                f"got {expected_config_generation!r}"
            )
        deleted = cp.query(
            "connectors",
            method="DELETE",
            select=["id"],
            filters=[
                ("org_id", "eq", org_id),
                ("id", "eq", connector_id),
                ("config_generation", "eq", expected_config_generation),
            ],
        )
        return bool(deleted)
    if not cp.query(
        "connectors",
        select=["id"],
        filters=[("org_id", "eq", org_id), ("id", "eq", connector_id)],
    ):
        return False
    cp.query(
        "connectors",
        method="DELETE",
        filters=[("org_id", "eq", org_id), ("id", "eq", connector_id)],
    )
    return True


def connector_list_by_sync_eligible(cp) -> list[dict]:
    """List connectors with sync_status 'idle' or 'error' (for the background
    sync engine). Returns credential_enc for credential usage.

    Deliberately NOT org-scoped: this is the system-side sweep across every
    org (the engine holds the service-role key and iterates all tenants), not
    a caller-scoped read. The ``in`` filter op the query dialect does not
    implement is expressed as two ``eq`` reads instead of a nonexistent
    operator."""
    rows = cp.query(
        "connectors",
        select=_CONNECTOR_SYNC_SELECT,
        filters=[("sync_status", "eq", "idle")],
    )
    rows += cp.query(
        "connectors",
        select=_CONNECTOR_SYNC_SELECT,
        filters=[("sync_status", "eq", "error")],
    )
    return rows


# ── Connector sync job queue (migration 20261229060000, #2639) ──────────────
#
# Durable Postgres lease queue for the connector sync engine (AD-1: SELECT ...
# FOR UPDATE SKIP LOCKED — no Temporal / Inngest / Redis). Every RPC is
# service_role only. The queue carries SCOPED WORK REFERENCES ONLY (org_id,
# connector_id, trigger, config_generation) — never credentials or payloads.

def _connector_sync_rpc(cp, fn: str, body: dict) -> dict:
    result = cp.rpc_value(fn, body)
    if not isinstance(result, dict):
        raise RuntimeError(f"{fn} returned non-dict result: {result!r}")
    return result


def connector_sync_job_enqueue(cp, *, org_id: str, connector_id: str,
                               trigger: str = "schedule",
                               idempotency_key: str | None = None,
                               max_attempts: int = 5,
                               now: str | None = None) -> dict:
    body: dict = {
        "p_org_id": org_id,
        "p_connector_id": connector_id,
        "p_trigger": trigger,
        "p_idempotency_key": idempotency_key,
        "p_max_attempts": max_attempts,
    }
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "enqueue_connector_sync_job", body)


def connector_sync_job_claim(cp, *, worker_id: str, lease_seconds: int = 120,
                             max_tenant_running: int = 1,
                             source_types: list[str] | None = None,
                             now: str | None = None,
                             org_id: str | None = None,
                             graph_id: str | None = None) -> dict:
    body: dict = {
        "p_worker_id": worker_id,
        "p_lease_seconds": lease_seconds,
        "p_max_tenant_running": max_tenant_running,
    }
    if source_types is not None:
        body["p_source_types"] = list(source_types)
    if org_id is not None:
        body["p_org_id"] = org_id
    if graph_id is not None:
        body["p_graph_id"] = graph_id
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "claim_connector_sync_job", body)


def connector_sync_job_complete(cp, *, org_id: str, connector_id: str,
                                job_id: str, lock_token: str,
                                new_cursor: dict | None = None,
                                result: dict | None = None,
                                now: str | None = None) -> dict:
    body: dict = {
        "p_org_id": org_id,
        "p_connector_id": connector_id,
        "p_job_id": job_id,
        "p_lock_token": lock_token,
        "p_new_cursor": new_cursor,
        "p_result": result,
    }
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "complete_connector_sync_job", body)


def connector_sync_job_fail(cp, *, org_id: str, connector_id: str,
                            job_id: str, lock_token: str, error: str,
                            retryable: bool = True,
                            retry_delay_seconds: float = 0.0,
                            now: str | None = None) -> dict:
    body: dict = {
        "p_org_id": org_id,
        "p_connector_id": connector_id,
        "p_job_id": job_id,
        "p_lock_token": lock_token,
        "p_error": error,
        "p_retryable": retryable,
        "p_retry_delay_seconds": retry_delay_seconds,
    }
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "fail_connector_sync_job", body)


def connector_sync_job_renew(cp, *, org_id: str, connector_id: str,
                             job_id: str, lock_token: str,
                             lease_seconds: int, now: str | None = None) -> dict:
    body: dict = {
        "p_org_id": org_id,
        "p_connector_id": connector_id,
        "p_job_id": job_id,
        "p_lock_token": lock_token,
        "p_lease_seconds": lease_seconds,
    }
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "renew_connector_sync_job", body)


def connector_sync_record_admitted_points(cp, *, job_id: str, org_id: str,
                                          connector_id: str,
                                          points: list[dict],
                                          now: str | None = None) -> dict:
    body: dict = {
        "p_job_id": job_id,
        "p_org_id": org_id,
        "p_connector_id": connector_id,
        "p_points": points,
    }
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "record_connector_sync_admitted_points", body)


def connector_sync_list_admitted_points(cp, *, org_id: str, connector_id: str,
                                        coordinate: str) -> list[str]:
    result = _connector_sync_rpc(
        cp, "list_connector_sync_admitted_points",
        {"p_org_id": org_id, "p_connector_id": connector_id,
         "p_coordinate": coordinate})
    ids = result.get("point_ids")
    if not isinstance(ids, list):
        raise RuntimeError(
            "list_connector_sync_admitted_points returned invalid point_ids: "
            f"{result!r}")
    return [str(x) for x in ids if x]


def connector_sync_delete_admitted_point(cp, *, org_id: str, connector_id: str,
                                        coordinate: str, point_id: str) -> dict:
    return _connector_sync_rpc(
        cp, "delete_connector_sync_admitted_point",
        {"p_org_id": org_id, "p_connector_id": connector_id,
         "p_coordinate": coordinate, "p_point_id": point_id})


def connector_sync_clear_job_admissions(cp, *, job_id: str) -> dict:
    return _connector_sync_rpc(
        cp, "clear_connector_sync_job_admissions", {"p_job_id": job_id})


def connector_sync_jobs_scrub(cp, *, org_id: str, scrub, key_scrub=None,
                              connector_id: str | None = None) -> int:
    """Scrub erased tokens from queue-job error/result/key payloads for an org."""
    key_scrub = key_scrub or scrub
    base_filters: list[tuple[str, str, object]] = [("org_id", "eq", org_id)]
    if connector_id is not None:
        base_filters.append(("connector_id", "eq", connector_id))
    rows = _keyset_iter_all(
        cp, "connector_sync_jobs",
        id_col="job_id",
        select=["job_id", "last_error", "result", "idempotency_key"],
        base_filters=base_filters,
    )
    changed = 0
    for row in rows:
        patch: dict[str, object] = {}
        last_error = row.get("last_error")
        if isinstance(last_error, str):
            scrubbed = scrub(last_error)
            if scrubbed != last_error:
                patch["last_error"] = scrubbed
        result = row.get("result")
        if result is not None:
            scrubbed = scrub(result)
            if scrubbed != result:
                patch["result"] = scrubbed
        key = row.get("idempotency_key")
        if isinstance(key, str):
            scrubbed = key_scrub(key)
            if scrubbed != key:
                # Clear rather than rewrite the key so scrubbing can never
                # collide with another retained delivery key.
                patch["idempotency_key"] = None
        if not patch:
            continue
        _cp_rows(
            cp, "connector_sync_jobs", method="PATCH",
            filters=[("org_id", "eq", org_id),
                     ("job_id", "eq", row.get("job_id"))],
            json_body=patch,
        )
        changed += 1
    return changed


def connector_sync_idempotency_keys_scrub(cp, *, org_id: str, scrub,
                                          connector_id: str | None = None) -> int:
    """Scrub erased tokens from retained webhook delivery keys for an org."""
    base_filters: list[tuple[str, str, object]] = [("org_id", "eq", org_id)]
    if connector_id is not None:
        base_filters.append(("connector_id", "eq", connector_id))
    rows = _keyset_iter_all(
        cp, "connector_sync_idempotency_keys",
        id_col="id",
        select=["id", "idempotency_key"],
        base_filters=base_filters,
    )
    changed = 0
    for row in rows:
        key = row.get("idempotency_key")
        if not isinstance(key, str):
            continue
        scrubbed = scrub(key)
        if scrubbed == key:
            continue
        _cp_rows(
            cp, "connector_sync_idempotency_keys", method="DELETE",
            filters=[("org_id", "eq", org_id),
                     ("id", "eq", row.get("id"))],
        )
        changed += 1
    return changed


def connector_sync_queue_health(cp, *, org_id: str | None = None,
                                now: str | None = None) -> dict:
    body: dict = {"p_org_id": org_id}
    if now is not None:
        body["p_at"] = now
    return _connector_sync_rpc(cp, "connector_sync_queue_health", body)


def connector_sync_prune_jobs(cp, *, before: str,
                              org_id: str | None = None) -> dict:
    body: dict = {"p_before": before, "p_org_id": org_id}
    return _connector_sync_rpc(cp, "prune_connector_sync_jobs", body)


def scrub_connector_sync_erasure(cp, *, org_id: str, connector_id: str,
                                 tokens: list[str]) -> dict:
    return _connector_sync_rpc(
        cp, "scrub_connector_sync_erasure",
        {"p_org_id": org_id, "p_connector_id": connector_id,
         "p_tokens": list(tokens)})


# ── Analytic-feed staging (migration 20261217020000, #16575) ───────────────
#
# Shared Postgres staging bridge for provider-neutral analytic feeds. Strictly
# UPSTREAM of ``live_write`` and NEVER a ``rebuild_all`` / ``rebuild_from_record``
# authority: the authoritative copy of every reading is the record/journal.
# Every helper here is org-scoped because the service-role key bypasses RLS.

_SNAPSHOT_RUN_SELECT = [
    "run_id", "org_id", "graph_id", "connector_id", "config_generation",
    "logical_source_key", "provider", "period_start", "period_end", "observed_at",
    "definition_version", "status", "watermark_cursor_snapshot",
    "payload_hash", "error_summary", "completed_at", "created_at",
]

_SNAPSHOT_ROW_SELECT = [
    "row_id", "run_id", "org_id", "connector_id", "provider",
    "entity_kind", "external_coordinate", "effective_at",
    "normalized_payload_jsonb", "expires_at", "created_at",
]

_TOMBSTONE_SELECT = [
    "id", "org_id", "connector_id", "logical_source_key",
    "external_coordinate", "reason", "erased_at",
]

_STAGING_PAGE_SIZE = 500


def _keyset_iter_all(
    cp,
    table: str,
    *,
    id_col: str,
    select: list[str],
    base_filters: list[tuple[str, str, object]],
    page_size: int = _STAGING_PAGE_SIZE,
    max_pages: int = 10_000,
) -> list[dict]:
    """Read EVERY matching row across keyset pages ordered by ``id_col`` ASC.

    Avoids silent 1,000-row truncation on PostgREST endpoints when a connector
    accumulates more than one page of snapshot runs, rows, or tombstones,
    stopping ONLY on an empty page so smaller server-side caps cannot drop rows.
    """
    if page_size < 1:
        raise ValueError(f"page_size must be >= 1, got {page_size!r}")
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1, got {max_pages!r}")
    out: list[dict] = []
    cursor: str | None = None
    pages = 0
    while True:
        pages += 1
        if pages > max_pages:
            raise RuntimeError(
                f"_keyset_iter_all exceeded max_pages={max_pages} on {table!r}")
        filters = list(base_filters)
        if cursor is not None:
            filters.append((id_col, "gt", cursor))
        page = _cp_rows(
            cp,
            table,
            select=select,
            filters=filters,
            order=f"{id_col}.asc",
            limit=page_size,
        )
        if not page:
            break
        out.extend(page)
        last_id = page[-1].get(id_col)
        if last_id is None:
            raise RuntimeError(
                f"_keyset_iter_all row missing {id_col!r} on {table!r}")
        next_cursor = str(last_id)
        if cursor is not None and next_cursor <= cursor:
            raise RuntimeError(
                f"_keyset_iter_all cursor did not advance on {table!r}: "
                f"{next_cursor!r} <= {cursor!r}")
        cursor = next_cursor
    return out


def snapshot_run_create(cp, *, org_id: str, graph_id: str, connector_id: str,
                        config_generation: int, provider: str,
                        period_start: str, period_end: str,
                        payload_hash: str, observed_at: str | None = None,
                        definition_version: str = "v1",
                        watermark_cursor_snapshot: dict | None = None,
                        status: str = "running") -> dict | None:
    """Insert one snapshot run and return its row (or None on failure)."""
    body: dict = {
        "org_id": org_id,
        "graph_id": graph_id,
        "connector_id": connector_id,
        "config_generation": config_generation,
        "provider": provider,
        "period_start": period_start,
        "period_end": period_end,
        "definition_version": definition_version,
        "status": status,
        "payload_hash": payload_hash,
    }
    if observed_at is not None:
        body["observed_at"] = observed_at
    if watermark_cursor_snapshot is not None:
        if (
            isinstance(watermark_cursor_snapshot, dict)
            and "source_revision" in watermark_cursor_snapshot
            and isinstance(watermark_cursor_snapshot["source_revision"], float)
        ):
            raise ValueError(
                "watermark_cursor_snapshot.source_revision must be an exact int, not float"
            )
        body["watermark_cursor_snapshot"] = watermark_cursor_snapshot
    rows = _cp_rows(
        cp,
        "connector_snapshot_runs",
        select=_SNAPSHOT_RUN_SELECT,
        method="POST",
        json_body=body,
    )
    return rows[0] if rows else None


def snapshot_run_by_id(cp, run_id: str, *, org_id: str) -> dict | None:
    """Read one snapshot run, scoped to its org."""
    rows = _cp_rows(
        cp,
        "connector_snapshot_runs",
        select=_SNAPSHOT_RUN_SELECT,
        filters=[("run_id", "eq", run_id), ("org_id", "eq", org_id)],
    )
    return rows[0] if rows else None


def snapshot_run_update(cp, run_id: str, *, org_id: str, **fields) -> bool:
    """Update a snapshot run's own fields, scoped to its org."""
    body = {k: v for k, v in fields.items() if v is not None}
    filters: list[tuple[str, str, object]] = [
        ("run_id", "eq", run_id), ("org_id", "eq", org_id),
    ]
    if not body:
        return bool(_cp_rows(
            cp, "connector_snapshot_runs", select=["run_id"], filters=filters))
    return bool(_cp_rows(
        cp,
        "connector_snapshot_runs",
        select=["run_id"],
        method="PATCH",
        filters=filters,
        json_body=body,
    ))


def snapshot_runs_list(cp, *, org_id: str, connector_id: str,
                       limit: int = 20) -> list[dict]:
    """The most recent snapshot runs for one connector, newest first."""
    return _cp_rows(
        cp,
        "connector_snapshot_runs",
        select=_SNAPSHOT_RUN_SELECT,
        filters=[("org_id", "eq", org_id),
                 ("connector_id", "eq", connector_id)],
        order="observed_at.desc",
        limit=limit,
    )


def snapshot_runs_iter_all(cp, *, org_id: str, connector_id: str,
                           page_size: int = _STAGING_PAGE_SIZE) -> list[dict]:
    """Read EVERY snapshot run for one connector across keyset pages."""
    return _keyset_iter_all(
        cp,
        "connector_snapshot_runs",
        id_col="run_id",
        select=_SNAPSHOT_RUN_SELECT,
        base_filters=[("org_id", "eq", org_id),
                      ("connector_id", "eq", connector_id)],
        page_size=page_size,
    )


def snapshot_run_complete(cp, *, run_id: str, org_id: str, connector_id: str,
                          expected_config_generation: int,
                          new_cursor: dict | None = None) -> dict:
    """Atomically commit a snapshot run and advance the connector cursor via RPC.

    Calls ``public.complete_connector_snapshot_run`` which verifies
    ``config_generation`` AND ensures no earlier incomplete window blocks
    advancing ``connectors.sync_cursor`` / ``sync_status``.
    """
    if isinstance(expected_config_generation, bool) or not isinstance(expected_config_generation, int):
        raise ValueError("expected_config_generation must be an exact int")
    if (
        isinstance(new_cursor, dict)
        and "source_revision" in new_cursor
        and isinstance(new_cursor["source_revision"], float)
    ):
        return {
            "committed": False,
            "cursor_advanced": False,
            "reason": "invalid_source_revision",
        }
    result = cp.rpc_value(
        "complete_connector_snapshot_run",
        {
            "p_run_id": run_id,
            "p_org_id": org_id,
            "p_connector_id": connector_id,
            "p_expected_config_generation": expected_config_generation,
            "p_new_cursor": new_cursor,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            "complete_connector_snapshot_run returned non-dict result: "
            f"{result!r}")
    return result


def connector_source_lease_acquire(
    cp,
    *,
    org_id: str,
    connector_id: str,
    expected_config_generation: int,
    logical_source_key: str,
    lease_token: str,
    ttl_seconds: int = 120,
    min_floor: int = 0,
    allocate_revision: bool = True,
    renew_only: bool = False,
) -> dict:
    """Acquire or renew an exclusive cross-worker lease on ``(org_id, logical_source_key)``."""
    if isinstance(expected_config_generation, bool) or not isinstance(expected_config_generation, int):
        raise ValueError("expected_config_generation must be an exact int")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1 or ttl_seconds > 900:
        raise ValueError("ttl_seconds must be an exact int in 1..900")
    if isinstance(min_floor, bool) or not isinstance(min_floor, int) or min_floor < 0 or min_floor > 999_999_999_999_999_998:
        raise ValueError("min_floor must be an exact int in 0..999999999999999998")
    result = cp.rpc_value(
        "acquire_connector_source_lease",
        {
            "p_org_id": org_id,
            "p_connector_id": connector_id,
            "p_expected_config_generation": expected_config_generation,
            "p_logical_source_key": logical_source_key,
            "p_lease_token": lease_token,
            "p_ttl_seconds": ttl_seconds,
            "p_min_floor": min_floor,
            "p_allocate_revision": bool(allocate_revision),
            "p_renew_only": bool(renew_only),
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            "acquire_connector_source_lease returned non-dict result: "
            f"{result!r}")
    return result


def connector_source_lease_release(
    cp,
    *,
    org_id: str,
    logical_source_key: str,
    lease_token: str,
) -> dict:
    """Release a cross-worker source lease iff ``lease_token`` still owns it."""
    result = cp.rpc_value(
        "release_connector_source_lease",
        {
            "p_org_id": org_id,
            "p_logical_source_key": logical_source_key,
            "p_lease_token": lease_token,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            "release_connector_source_lease returned non-dict result: "
            f"{result!r}")
    return result


# ── #17642 (#16956): durable memory-consolidation schedule + fenced claims ───
#: Closed scheduling-outcome vocabulary. ``completed_empty`` and
#: ``completed_observed`` are the only outcomes that advance
#: ``last_completed_at``; ``capped``, ``failed``, ``unavailable``,
#: ``identity_changed`` and ``skipped`` are NOT successful completed passes.
MEMORY_CONSOLIDATION_OUTCOMES: frozenset[str] = frozenset({
    "completed_empty",
    "completed_observed",
    "capped",
    "failed",
    "unavailable",
    "identity_changed",
    "skipped",
})


def _consolidation_schedule_now(now: object) -> str | None:
    """ISO timestamp argument for the schedule RPCs (None -> server now())."""
    if now is None:
        return None
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=UTC)
        return dt.isoformat()
    if isinstance(now, str) and now.strip():
        return now
    raise ValueError("now must be a datetime, a non-empty ISO string, or None")


def _require_schedule_string(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_schedule_int(name: str, value: object, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < lo or value > hi:
        raise ValueError(f"{name} must be an exact int in {lo}..{hi}")
    return value


def memory_consolidation_window_claim(
    cp,
    *,
    org_id: str,
    graph_id: str,
    graph_namespace: str,
    worker_id: str,
    claim_token: str,
    ttl_seconds: int = 300,
    window_seconds: int = 86400,
    now: object = None,
    renew_only: bool = False,
) -> dict:
    """Acquire or (``renew_only``) renew an expiring per-graph window claim.

    ``renew_only=True`` mirrors the SQL renewal-only branch: it can ONLY
    extend an existing claim held by the SAME token + owner for the same
    identity with an UNEXPIRED lease — it never creates a schedule row and
    never reacquires work after expiry/completion (delayed heartbeat safety).
    """
    if not isinstance(renew_only, bool):
        raise ValueError("renew_only must be a bool")
    body: dict[str, object] = {
        "p_org_id": _require_schedule_string("org_id", org_id),
        "p_graph_id": _require_schedule_string("graph_id", graph_id),
        "p_graph_namespace": _require_schedule_string(
            "graph_namespace", graph_namespace),
        "p_worker_id": _require_schedule_string("worker_id", worker_id),
        "p_claim_token": _require_schedule_string("claim_token", claim_token),
        "p_ttl_seconds": _require_schedule_int(
            "ttl_seconds", ttl_seconds, 1, 3600),
        "p_window_seconds": _require_schedule_int(
            "window_seconds", window_seconds, 60, 2678400),
        "p_renew_only": renew_only,
    }
    now_arg = _consolidation_schedule_now(now)
    if now_arg is not None:
        body["p_now"] = now_arg
    result = cp.rpc_value("claim_memory_consolidation_window", body)
    if not isinstance(result, dict):
        raise RuntimeError(
            "claim_memory_consolidation_window returned non-dict result: "
            f"{result!r}")
    return result


def memory_consolidation_window_complete(
    cp,
    *,
    org_id: str,
    graph_id: str,
    graph_namespace: str,
    claim_token: str,
    outcome: str,
    error_class: str | None = None,
    window_seconds: int = 86400,
    retry_seconds: int | None = None,
    applied: bool = False,
    now: object = None,
) -> dict:
    """Fenced completion of a claimed window; refused once the token is replaced."""
    if outcome not in MEMORY_CONSOLIDATION_OUTCOMES:
        raise ValueError(
            f"outcome must be one of {sorted(MEMORY_CONSOLIDATION_OUTCOMES)}")
    if error_class is not None and not isinstance(error_class, str):
        raise ValueError("error_class must be a string or None")
    if not isinstance(applied, bool):
        raise ValueError("applied must be a bool")
    body: dict[str, object] = {
        "p_org_id": _require_schedule_string("org_id", org_id),
        "p_graph_id": _require_schedule_string("graph_id", graph_id),
        "p_graph_namespace": _require_schedule_string(
            "graph_namespace", graph_namespace),
        "p_claim_token": _require_schedule_string("claim_token", claim_token),
        "p_outcome": outcome,
        "p_error_class": error_class,
        "p_window_seconds": _require_schedule_int(
            "window_seconds", window_seconds, 60, 2678400),
        "p_applied": applied,
    }
    if retry_seconds is not None:
        body["p_retry_seconds"] = _require_schedule_int(
            "retry_seconds", retry_seconds, 1, 2678400)
    now_arg = _consolidation_schedule_now(now)
    if now_arg is not None:
        body["p_now"] = now_arg
    result = cp.rpc_value("complete_memory_consolidation_window", body)
    if not isinstance(result, dict):
        raise RuntimeError(
            "complete_memory_consolidation_window returned non-dict result: "
            f"{result!r}")
    return result


def memory_consolidation_overdue_flag(
    cp,
    *,
    org_id: str,
    graph_id: str,
    graph_namespace: str,
    owner: str,
    window_seconds: int = 86400,
    now: object = None,
) -> dict:
    """Durably flag an unknown-coverage window with its accountable owner.

    #17644 (#16956). Throttled per window by the SQL RPC; returns
    ``flagged: false, reason: 'already_flagged'`` on a repeat inside the same
    window. No customer message is sent.
    """
    body: dict[str, object] = {
        "p_org_id": _require_schedule_string("org_id", org_id),
        "p_graph_id": _require_schedule_string("graph_id", graph_id),
        "p_graph_namespace": _require_schedule_string(
            "graph_namespace", graph_namespace),
        "p_owner": _require_schedule_string("owner", owner),
        "p_window_seconds": _require_schedule_int(
            "window_seconds", window_seconds, 60, 2678400),
    }
    now_arg = _consolidation_schedule_now(now)
    if now_arg is not None:
        body["p_now"] = now_arg
    result = cp.rpc_value("flag_memory_consolidation_overdue", body)
    if not isinstance(result, dict):
        raise RuntimeError(
            "flag_memory_consolidation_overdue returned non-dict result: "
            f"{result!r}")
    return result


def memory_consolidation_sweep_cursor_read(
    cp,
) -> tuple[str | None, str | None]:
    """Read the durable fair-progress cursor (#17643/#17645).

    Returns ``(after_org_id, after_graph_id)``; ``(None, None)`` when no sweep
    has advanced it yet (or the table is empty). Raises on an unreadable
    control plane so the caller can record that visibility instead of
    pretending the cursor is absent.
    """
    rows = cp.query(
        "memory_consolidation_sweep_cursor",
        select=["after_org_id", "after_graph_id"],
        filters=[("id", "eq", "global")],
    )
    if not rows:
        return None, None
    row = rows[0] or {}
    org_id = row.get("after_org_id") or None
    graph_id = row.get("after_graph_id") or None
    if (org_id is None) != (graph_id is None):
        raise RuntimeError(
            "memory_consolidation_sweep_cursor has a half-set cursor")
    return (org_id, graph_id) if org_id is not None else (None, None)


def memory_consolidation_sweep_cursor_advance(
    cp,
    *,
    after_org_id: str,
    after_graph_id: str,
    expected_org_id: str | None = None,
    expected_graph_id: str | None = None,
    now: object = None,
) -> dict:
    """Compare-and-set advance of the durable sweep cursor (#17643/#17645).

    ``expected_*`` is the cursor the caller read at pass start. A concurrent
    worker that moved the cursor in between wins; this call returns
    ``advanced: false, reason: 'cursor_moved'`` with the current value rather
    than rolling the cursor backwards.
    """
    body: dict[str, object] = {
        "p_after_org_id": _require_schedule_string("after_org_id", after_org_id),
        "p_after_graph_id": _require_schedule_string(
            "after_graph_id", after_graph_id),
        "p_expected_org_id": expected_org_id,
        "p_expected_graph_id": expected_graph_id,
    }
    if (expected_org_id is None) != (expected_graph_id is None):
        raise ValueError("expected cursor must be both None or both set")
    if expected_org_id is not None:
        _require_schedule_string("expected_org_id", expected_org_id)
        _require_schedule_string("expected_graph_id", expected_graph_id)
    now_arg = _consolidation_schedule_now(now)
    if now_arg is not None:
        body["p_now"] = now_arg
    result = cp.rpc_value("advance_memory_consolidation_sweep_cursor", body)
    if not isinstance(result, dict):
        raise RuntimeError(
            "advance_memory_consolidation_sweep_cursor returned non-dict result: "
            f"{result!r}")
    return result


def memory_consolidation_eligibility_anchor(
    cp,
    *,
    org_id: str,
    graph_id: str,
    graph_namespace: str,
    now: object = None,
) -> dict:
    """Anchor an eligible graph's first-seen instant durably (#17644/#17645).

    Idempotent: a repeat (or concurrent first sighting / restart) preserves
    the original ``first_seen_at``. Never derived from graphs.created_at — an
    old graph newly promoted to default is eligible only from first sighting.
    """
    body: dict[str, object] = {
        "p_org_id": _require_schedule_string("org_id", org_id),
        "p_graph_id": _require_schedule_string("graph_id", graph_id),
        "p_graph_namespace": _require_schedule_string(
            "graph_namespace", graph_namespace),
    }
    now_arg = _consolidation_schedule_now(now)
    if now_arg is not None:
        body["p_now"] = now_arg
    result = cp.rpc_value("anchor_memory_consolidation_eligibility", body)
    if not isinstance(result, dict):
        raise RuntimeError(
            "anchor_memory_consolidation_eligibility returned non-dict result: "
            f"{result!r}")
    return result


def memory_consolidation_eligibility_read(cp) -> tuple[list[dict], bool]:
    """Read every durable eligibility anchor; returns ``(rows, complete)``."""
    rows, complete = cp.query_all(
        "memory_consolidation_eligibility",
        select=["org_id", "graph_id", "graph_namespace", "first_seen_at"],
        cursor="graph_id",
    )
    return list(rows or []), bool(complete)


def snapshot_run_fail(cp, *, run_id: str, org_id: str, connector_id: str,
                      expected_config_generation: int,
                      error: str = "") -> dict:
    """Atomically mark a running snapshot run failed via RPC without clobbering newer commits."""
    if isinstance(expected_config_generation, bool) or not isinstance(expected_config_generation, int):
        raise ValueError("expected_config_generation must be an exact int")
    result = cp.rpc_value(
        "fail_connector_snapshot_run",
        {
            "p_org_id": org_id,
            "p_connector_id": connector_id,
            "p_run_id": run_id,
            "p_expected_config_generation": expected_config_generation,
            "p_error": error,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            "fail_connector_snapshot_run returned non-dict result: "
            f"{result!r}")
    return result


def snapshot_row_insert(cp, *, run_id: str, org_id: str, connector_id: str,
                        provider: str, entity_kind: str,
                        external_coordinate: str, effective_at: str,
                        normalized_payload_jsonb: dict | None = None,
                        expires_at: str | None = None) -> dict | None:
    """Insert one PII-minimized staging row and return it."""
    body: dict = {
        "run_id": run_id,
        "org_id": org_id,
        "connector_id": connector_id,
        "provider": provider,
        "entity_kind": entity_kind,
        "external_coordinate": external_coordinate,
        "effective_at": effective_at,
        "normalized_payload_jsonb": normalized_payload_jsonb or {},
    }
    from tortoise.column_crypto import encrypt_snapshot_payload

    body["normalized_payload_jsonb"] = encrypt_snapshot_payload(
        normalized_payload_jsonb,
        org_id=org_id,
        external_coordinate=external_coordinate,
    )
    if expires_at is not None:
        body["expires_at"] = expires_at
    rows = _cp_rows(
        cp,
        "connector_snapshot_rows",
        select=_SNAPSHOT_ROW_SELECT,
        method="POST",
        json_body=body,
    )
    return rows[0] if rows else None


def snapshot_rows_delete_by_coordinate(cp, *, org_id: str, connector_id: str,
                                       external_coordinate: str,
                                       page_size: int = _STAGING_PAGE_SIZE) -> int:
    """Delete an org's staging rows for one coordinate across ALL pages."""
    filters: list[tuple[str, str, object]] = [
        ("org_id", "eq", org_id),
        ("connector_id", "eq", connector_id),
        ("external_coordinate", "eq", external_coordinate),
    ]
    matched = _keyset_iter_all(
        cp,
        "connector_snapshot_rows",
        id_col="row_id",
        select=["row_id"],
        base_filters=filters,
        page_size=page_size,
    )
    if not matched:
        return 0
    _cp_rows(cp, "connector_snapshot_rows", method="DELETE", filters=filters)
    return len(matched)


def erasure_tombstones_for_connector(
    cp, *, org_id: str, connector_id: str | None = None,
    logical_source_key: str | None = None,
    page_size: int = _STAGING_PAGE_SIZE,
) -> list[dict]:
    """Every durable erasure marker for a logical source / connector (paged).

    Queries by ``logical_source_key`` (so tombstones survive connector
    disconnect/reconnect under a new ``connector_id``) and merges any rows
    matched by ``connector_id``.
    """
    effective_key = logical_source_key
    if not effective_key and connector_id:
        conn = connector_by_id(cp, org_id, connector_id)
        if conn and conn.get("logical_source_key"):
            effective_key = str(conn["logical_source_key"])
    by_id: dict[str, dict] = {}
    if effective_key:
        for row in _keyset_iter_all(
            cp,
            "connector_erasure_tombstones",
            id_col="id",
            select=_TOMBSTONE_SELECT,
            base_filters=[
                ("org_id", "eq", org_id),
                ("logical_source_key", "eq", effective_key),
            ],
            page_size=page_size,
        ):
            by_id[str(row.get("id") or row.get("external_coordinate"))] = row
    if connector_id:
        for row in _keyset_iter_all(
            cp,
            "connector_erasure_tombstones",
            id_col="id",
            select=_TOMBSTONE_SELECT,
            base_filters=[
                ("org_id", "eq", org_id),
                ("connector_id", "eq", connector_id),
            ],
            page_size=page_size,
        ):
            by_id[str(row.get("id") or row.get("external_coordinate"))] = row
    return list(by_id.values())


def erasure_tombstone_exists(
    cp, *, org_id: str, external_coordinate: str,
    connector_id: str | None = None,
    logical_source_key: str | None = None,
) -> bool:
    """Point lookup: is ``external_coordinate`` tombstoned for this source?"""
    if not external_coordinate:
        return False
    effective_key = logical_source_key
    if not effective_key and connector_id:
        conn = connector_by_id(cp, org_id, connector_id)
        if conn and conn.get("logical_source_key"):
            effective_key = str(conn["logical_source_key"])
    if effective_key:
        rows = _cp_rows(
            cp,
            "connector_erasure_tombstones",
            select=["id"],
            filters=[
                ("org_id", "eq", org_id),
                ("logical_source_key", "eq", effective_key),
                ("external_coordinate", "eq", external_coordinate),
            ],
            limit=1,
        )
        if rows:
            return True
    if connector_id:
        rows = _cp_rows(
            cp,
            "connector_erasure_tombstones",
            select=["id"],
            filters=[
                ("org_id", "eq", org_id),
                ("connector_id", "eq", connector_id),
                ("external_coordinate", "eq", external_coordinate),
            ],
            limit=1,
        )
        if rows:
            return True
    return False


def _is_duplicate_key_conflict(exc: BaseException) -> bool:
    """Was this refusal a UNIQUE violation (PG ``23505`` → PostgREST 409)?

    ONLY ``23505`` is a duplicate. A bare HTTP 409 without ``23505`` (such as
    ``23503`` foreign-key violation) is UNKNOWN and must propagate so an
    erasure never reports success without a durable tombstone.
    """
    if getattr(exc, "pg_code", None) == "23505":
        return True
    text = str(exc).lower()
    return "23505" in text or "duplicate key value" in text


def erasure_tombstone_add(cp, *, org_id: str, external_coordinate: str,
                          logical_source_key: str,
                          connector_id: str | None = None,
                          reason: str = "gdpr_erasure") -> bool:
    """Record a durable erasure marker. Idempotent on ``23505``; True when new.

    Keyed uniquely on ``(org_id, logical_source_key, external_coordinate)`` so
    tombstones survive connector deletion and reconnection under a new
    ``connector_id``. Only ``23505`` is treated as already recorded; ``23503``
    (foreign-key violation) and all other errors propagate.
    """
    if not isinstance(logical_source_key, str) or not logical_source_key.strip():
        raise ValueError(
            "erasure_tombstone_add requires a non-empty logical_source_key")
    body: dict = {
        "org_id": org_id,
        "logical_source_key": logical_source_key.strip(),
        "external_coordinate": external_coordinate,
        "reason": reason,
    }
    if connector_id is not None:
        body["connector_id"] = connector_id
    try:
        _cp_rows(
            cp,
            "connector_erasure_tombstones",
            method="POST",
            json_body=body,
        )
    except RuntimeError as exc:
        if _is_duplicate_key_conflict(exc):
            return False
        raise
    return True


# ── Org deletion cascade (E2E-6-D, issue #302 security baseline) ──────────
#
# Two-phase deletion: soft delete (immediate access kill + grace stamp) then
# hard delete (post-grace purge). All soft phases are PATCH-based — rows stay
# for audit/forensics until the grace window elapses; the purge then DELETEs
# the control-plane rows. Immutable ``audit_events`` rows are preserved by
# design (no FK to orgs — the delete trail survives the org).


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def soft_delete_org(cp, org_id: str, now: str | None = None,
                     grace_hours: float = float(RESTORE_WINDOW_HOURS)) -> None:
    """Stamp ``teams.deleted_at`` + persist the grace window (#302).

    ``grace_hours`` is stored so the purge sweep and the idempotent replay
    honor the hard_delete_after the API promised at schedule time, even if
    TORTOISE_TEAM_DELETE_GRACE_HOURS changes before the sweep runs.
    Idempotent: guarded on ``deleted_at IS NULL``, so re-stamping an
    already-deleted org is a no-op PATCH — the account-deletion cascade
    re-runs this on every retry, and without the guard N retries retained the
    org's content for N x its window (a retention-promise violation: the
    advertised account ``hard_delete_after`` then preceded the org's real
    purge). The stamp is what makes an already-claimed org idempotent.
    """
    cp.query(
        "organizations",
        method="PATCH",
        filters=[("id", "eq", org_id), ("deleted_at", "is", None)],
        json_body={"deleted_at": now or _now_iso(), "grace_hours": grace_hours},
    )


# ── User-account deletion ledger (#4029) ──────────────────────────────────
#
# The account-level twin of the org soft-delete pair above. The account is a
# control-plane-only concept (a Supabase auth user); selfhost has none, so the
# caller short-circuits before these seams (mirrors /v1/user/identity).


def account_deletion_row(cp, user_id: str) -> dict | None:
    """The account-deletion ledger row, or None (#4029).

    A present row is the endpoint's retry anchor. When ``deleted_at`` is set
    the account is delete-pending and the endpoint answers from the STORED
    promise instead of re-cascading; when it is NULL the row is a PRIOR attempt
    that failed mid-cascade and ``claimed_org_ids`` is the durable claim set
    the retry replays (the cascade itself removes the membership discovery
    reads; ``org_ids`` is only the historical intent record and never gates a
    cascade on its own). ``created_at`` is read too (#4029 review P2-3): it is
    what distinguishes an un-stamped anchor another request is still cascading
    under from one a dead attempt left behind. Shape-gates user_id (#1719).
    """
    if not _is_uuid(user_id):
        return None
    rows = cp.query(
        "account_deletions",
        select=["user_id", "deleted_at", "grace_hours", "org_ids",
                "claimed_org_ids", "created_at"],
        filters=[("user_id", "eq", user_id)],
    )
    return rows[0] if rows else None


def begin_account_deletion(cp, user_id: str, org_ids: list[str]) -> None:
    """INSERT the account-deletion anchor BEFORE the cascade (#4029).

    Persists ``org_ids`` (the intended set, for the record) while the orgs are
    still discoverable — ``remove_org_memberships`` deletes the
    ``status='active'`` owner rows ``sole_owned_org_ids`` reads, so a set
    written after the cascade could never rediscover a partially-failed org.
    The cascade GATE is ``claimed_org_ids``, appended per org before that
    org's access-kill by :func:`claim_account_deletion_org`. ``deleted_at`` and
    ``grace_hours`` are deliberately left NULL: the stamp is written LAST by
    :func:`stamp_account_deletion`, so a partial failure leaves the account
    un-stamped (the fail-closed ordering the per-org cascade uses).

    INSERT, not upsert: a concurrent second schedule is a primary-key conflict
    (PostgREST 409) that the caller treats as already-scheduled — a
    first-write-wins promise. An upsert here would let the loser overwrite the
    winner's stored window.
    """
    cp.query(
        "account_deletions",
        method="POST",
        json_body={"user_id": user_id, "org_ids": list(org_ids),
                   "claimed_org_ids": [],
                   "deleted_at": None, "grace_hours": None},
    )


def claim_account_deletion_org(cp, user_id: str, org_id: str) -> None:
    """Durably claim one org for THIS account deletion — atomically (#4029).

    Called immediately BEFORE that org's access-kill. The claim is the replay
    gate: a retry cascades an org only while it is still solely owned OR
    already claimed, so an org whose cascade already began is completed
    (idempotently) while one that merely sat in the intent ``org_ids`` and has
    since lost sole ownership is dropped.

    ONE DB-side union (RPC), never a read-then-PATCH: a blind full-column PATCH
    writes a union computed from an earlier read, so two concurrent claims drop
    each other's org (the reproduced cycle-2 P2). The RPC's single ``||``
    statement makes the append atomic. Fail-closed: an RPC error raises, and
    the caller aborts the org's cascade rather than cascading an unclaimed org.
    """
    cp.rpc(
        "account_deletion_claim_org",
        {"p_user_id": user_id, "p_org_id": str(org_id)},
    )


def stamp_account_deletion(cp, user_id: str, now: str | None = None,
                           grace_hours: float = float(RESTORE_WINDOW_HOURS)) -> None:
    """Stamp the account soft-delete — the LAST cascade step (#4029).

    ``grace_hours`` is persisted so the purge sweep and the idempotent replay
    honor the ``hard_delete_after`` promised at schedule time, even if
    ``TORTOISE_USER_ACCOUNT_DELETE_GRACE_HOURS`` changes mid-grace — the same
    stored-promise contract ``soft_delete_org`` (#302/#4179) implements.

    PATCH guarded on ``deleted_at IS NULL`` (first-write-wins): a concurrent
    schedule that reaches the stamp second matches no row, so the winner's
    stored promise is never overwritten — the caller then answers from the
    stored row.
    """
    cp.query(
        "account_deletions",
        method="PATCH",
        filters=[("user_id", "eq", user_id), ("deleted_at", "is", None)],
        json_body={"deleted_at": now or _now_iso(), "grace_hours": grace_hours},
    )


def purge_account_deletion(cp, user_id: str) -> None:
    """Hard-delete the account ledger row — the LAST erasure step (#4029).

    The row is the purge's retry anchor (see the migration header): the auth
    user is erased first, so the sweep reaches this only after that succeeded.
    """
    cp.query(
        "account_deletions",
        method="DELETE",
        filters=[("user_id", "eq", user_id)],
    )


def revoke_org_api_keys(cp, org_id: str, now: str | None = None) -> None:
    """Revoke every non-revoked ``api_keys`` row for the org.

    The key-plane kill switch: ``resolve_api_key`` treats ``revoked_at`` as
    authoritative (P1-2), so all ``tt_`` keys for the org fail closed the
    moment the delete is requested.
    """
    cp.query(
        "api_keys",
        method="PATCH",
        filters=[("org_id", "eq", org_id), ("revoked_at", "is", None)],
        json_body={"revoked_at": now or _now_iso()},
    )
    _invalidate_mcp_auth_cache(org_id=org_id)


def remove_org_memberships(cp, org_id: str, now: str | None = None) -> None:
    """Mark active ``org_memberships`` removed (session-plane kill switch).

    ``user_memberships``/``membership_for_user_org`` only match
    ``status='active'``, so JWT-session access (orgs list, invites, owner
    checks) stops resolving immediately. ``now`` is accepted for signature
    symmetry but not written: org_memberships has no removed_at column
    (migration 0003/0009), and the owner-replay authz check distinguishes
    cascade-removal by role (owner can never be removed/demoted by any
    other path).
    """
    cp.query(
        "org_memberships",
        method="PATCH",
        filters=[("org_id", "eq", org_id), ("status", "eq", "active")],
        json_body={"status": "removed"},
    )
    _invalidate_mcp_auth_cache(org_id=org_id)


def revoke_org_invitations(cp, org_id: str, now: str | None = None) -> None:
    """Revoke pending ``invitations`` for the org (no redemption post-delete).

    ``invitation_accept`` rejects status != 'pending', so a pending invite
    can never mint a membership in a deleted org. invitations.status is
    NOT NULL DEFAULT 'pending' (migration 0008) — a single eq.pending
    PATCH covers every live row; the registry path additionally guards
    legacy NULL status (registry nodes have no NOT NULL constraint).
    ``now`` is accepted for signature symmetry but not written —
    invitations has no revoked_at column.
    """
    cp.query(
        "invitations",
        method="PATCH",
        filters=[("org_id", "eq", org_id), ("status", "eq", "pending")],
        json_body={"status": "revoked"},
    )


def purge_org_control_plane(cp, org_id: str) -> None:
    """Hard-delete all control-plane rows for an org (post-grace purge, #302).

    Deletes ``api_keys`` + ``org_memberships`` + ``invitations`` FIRST and
    the ``teams`` row LAST via the service-role seam: a partial failure
    leaves the orgs row as the retry anchor (the sweep re-scans
    ``deleted_at <= cutoff`` and finds the org again) — mirroring
    ``_purge_registry_org``. Only called once the soft-delete grace
    window has elapsed. Raises on failure (fail-closed) — the purge sweep
    logs and skips, never crashes.

    The orgs row goes through the SECURITY DEFINER RPC
    ``purge_org_record`` (migration 20261012000005), NOT a raw table
    DELETE: the organizations -> graphs -> journal_event cascade fires
    the append-only trigger on every journal row, and the trigger
    refuses unless ``app.record_journal_purge='on'`` — a GUC a PostgREST
    table DELETE cannot set. The RPC sets it transaction-locally and then
    deletes the row (review of PR #8179 P2: without this, the erasure
    would fail closed once the journal is populated and the org would
    never be purged).

    ``analytics_events`` is DELIBERATELY absent from this list — do not
    "complete" the erasure by adding it. The owner decided (#3843,
    2026-09-17) to keep the per-capture / per-team usage record
    (``capture_cost`` rows), and ruled (#3853) that product-usage
    analytics "can't be fully deleted but gets decoupled from your
    identity (which is fully deleted)". The decoupling IS this identity
    deletion: ``analytics_events`` has no FK to ``organizations``, so no
    cascade reaches it, and the hard-deleted ``organizations`` row is what
    carried the name. The surviving row keeps only a random ``org_id``.
    Guarded by
    ``tests/test_retention_promise.py::test_usage_record_is_retained_decoupled_on_purge``;
    the disposition is recorded in ``docs/retention-and-deletion.md``.
    """
    cp.query("api_keys", method="DELETE", filters=[("org_id", "eq", org_id)])
    cp.query("org_memberships", method="DELETE", filters=[("org_id", "eq", org_id)])
    cp.query("invitations", method="DELETE", filters=[("org_id", "eq", org_id)])
    # #17515 crypto-shredding: revoke the org's DEKs BEFORE the org row (and its
    # cascading rows) is deleted, and evict this process's cached plaintext DEKs.
    # Other processes observe the revoked row on their next decrypt lookup.
    cp.rpc("destroy_org_encryption_keys", {"p_org_id": org_id})
    try:
        from .envelope_crypto import evict_org_deks

        evict_org_deks(org_id)
    except Exception:
        pass
    cp.rpc("purge_org_record", {"p_org_id": org_id})


# ── Task 8 writer inventory: keys + members + provisioning (#765) ────────────
#
# The remaining hosted writers flip here (plan Task 8): POST/GET/DELETE
# /v1/team/keys, /v1/agent/signup + /v1/register + POST /v1/organizations (all via
# the atomic provision_org RPC, migration 0010), members DELETE/PATCH,
# member listing, reconcile, and the graph-metadata derivation for
# graph_list. Everything stays fail-closed: a query error raises RuntimeError
# and no writer ever falls back to the registry.


def active_membership_org_ids(cp, user_id: str) -> list[str]:
    """Active membership org ids for a user, oldest first (#2001 W5 — the
    compact discriminator + fork inheritance read: a user with prior
    memberships creates a compact org; the earliest org's fork is inherited
    with 'self' fallback — never re-asks the fork card)."""
    rows = cp.query("org_memberships", select=["org_id"], filters=[
        ("user_id", "eq", user_id),
        ("status", "eq", "active"),
    ], order="created_at.asc")
    return [row.get("org_id") for row in rows if row.get("org_id")]


def provision_org(cp, *, prior_org_ids: list[str] | None = None,
                  **params: object) -> None:
    """Call the atomic provision_org SECURITY DEFINER RPC (migration 0010).

    One transaction: orgs + org_memberships + api_keys (idempotent
    upserts; exactly one row each). Writer inventory (#765): agent_signup,
    /v1/register, POST /v1/organizations and the onboarding sub-org create all
    route their Supabase writes through this RPC — never hand-rolled table
    writes (an atomic provision cannot leave a half-org behind).

    Exactly one of ``user_id`` / ``identity`` is required (the RPC enforces
    it too); key hashes are computed by the caller (the pepper lives in app
    code, never the DB — plan P1-1). #1716: key material is OPTIONAL — pass
    ``p_api_key``/``p_key_hash``/``p_lookup_hash`` all NULL to provision a
    KEYLESS org (orgs + membership only, NO api_keys row; the RPC's
    all-or-none guard rejects a partial set). The onboarding sub-org path
    uses keyless; a session-key mint writes the api_keys row later. Raises
    RuntimeError on failure (fail-closed): a failed provision surfaces as a
    500, and the caller cleans up any data-plane graph it created first.

    ``prior_org_ids`` (#7678) is NOT part of the RPC body: it is the
    creator's active memberships a caller already read, handed to the
    post-RPC onboarding init so it does not re-issue the same control-plane
    read on the same request. ``None`` keeps the legacy behaviour. Keyword-
    only on purpose — it can never be smuggled into ``params`` and passed to
    the RPC. ``_ensure_onboarding_node_after_provision`` filters out the
    just-provisioned ``org_id``; the RPC inserts exactly one new active owner
    membership for ``org_id``, so the list is identical to the post-RPC read
    IT WOULD HAVE MADE in the absence of a concurrent membership mutation. A
    caller that supplies it therefore accepts that window (the create-org lane
    holds ``_org_create_lock`` across the read and the RPC, which serialises
    the invite-accept lane; it does NOT serialise the account-deletion cascade
    or owner-initiated member removal). Only the derived fork/compact choice
    is affected, never the provision itself.
    """
    cp.rpc("provision_team", params)

    # #10025: the FORWARD half of the default-row materialization. Covers every
    # provision_org caller, because they all come through here.
    #
    # ⛔ BEST-EFFORT, and that is a correctness requirement rather than
    # politeness (#10025 review F1). The RPC above COMMITTED org + membership +
    # api_keys in one transaction, while every caller reads a raise from this
    # function as "nothing was provisioned" and compensates destructively:
    # `/v1/register` deletes the data-plane graph it just created, agent signup
    # drops the ONLY copy of the plaintext key, and both then refuse a retry
    # (`409 already_registered` / the token is gone). A transient error on the
    # `graphs` read here would therefore cost an account. The mint cannot be
    # moved ahead of the RPC either: `graphs.org_id` (named `team_id` when the
    # table was created, renamed by `20260915000001`) is
    # `NOT NULL REFERENCES public.teams(id)` (20260901000001), so the org row
    # it names does not exist until the RPC commits.
    #
    # The row is not silently skipped when this fails — the helper logs it, and
    # the org's next credential resolution self-heals it (see
    # `default_graph_id_for_credential`, called by `resolve_api_key`,
    # `hosted_api._session_user_org` and `resolve_oauth_access_token`), so
    # `provision_org`'s documented "raise ⇒ nothing committed" contract holds
    # and the unnamed-record state is transient rather than permanent.
    if params.get("p_org_id"):
        _mint_default_graph_row_best_effort(
            cp, str(params["p_org_id"]),
            params.get("p_graph_name"),  # type: ignore[arg-type]
            context="provision_org")

    # #318 (multi-tenant pack isolation): post-RPC starter-pack activation.
    # The RPC transaction is Supabase-only; pack install-state lives in the
    # tenant graph (a different store), so activation rides AFTER the RPC as
    # an idempotent post-step (scoping: "idempotent post-step with retry-safe
    # semantics"). One hook here covers EVERY provision_org caller (/v1/register,
    # /v1/organizations, agent signup, onboarding sub-org). Best-effort: failure never
    # blocks provisioning — the introspection surface self-heals on first read.
    # Embedded-aware _make_sdk (code-review conf 60, PR #1261): a bare
    # TortoiseSDK(namespace=...) with no db_path/URI raises when
    # TORTOISE_DB_URI is unset, and the exception is swallowed here →
    # activation silently skipped. _make_sdk mirrors the hosted_api hooks.
    org_id = params.get("p_org_id")
    if org_id:
        try:
            from tortoise.pack_state import ensure_tenant_packs  # noqa: I001
            from tortoise import hosted_api as _ha
            ensure_tenant_packs(_ha._make_sdk(namespace=org_id))
        except Exception:
            _logger.warning(
                "pack activation failed for team %s — self-heals on first read",
                org_id, exc_info=True)
    # #2001 (W5): post-RPC OnboardingState init — covers EVERY provision_org
    # caller (register_user, /v1/organizations, onboarding sub-org). Idempotent
    # MERGE (no-op when a lane's eager statement already ran); computes
    # compact/fork from the caller's membership anchor (the RPC has just
    # inserted the NEW membership — exclude the new org so the count is
    # PRIOR memberships; the mirror reads jsonb onboarding_complete
    # one-directionally, never clobbers).
    if org_id:
        _ensure_onboarding_node_after_provision(cp, org_id, params,
                                                prior_org_ids=prior_org_ids)


# ── Agent signup tokens + keyless recovery (#1709, 20260814000001) ─────────
# Approach C: a server-issued 256-bit st_ token minted at first signup
# (hash-only at rest — SHA-256(PEPPER + token) via auth.lookup_hash, the
# pepper NEVER reaches SQL). Re-presenting the token is BOTH the dedupe
# check AND the keyless-recovery credential. All three RPCs are
# service_role-only SECURITY DEFINER (grant hygiene asserted in the PGlite
# suite) — an anon-executable resolve_signup_token would be a
# token-existence oracle; an anon-executable wrapper an unauthenticated mint.


def provision_org_with_token(cp, **params: object) -> None:
    """Signup mint: provision_org + one token row in ONE transaction.

    NEW-named wrapper (NOT CREATE OR REPLACE on provision_org — a trailing
    param would create a second OVERLOAD on PG16, see scope cycle-2 P1). The
    signup path calls this; every other provision_org caller (/v1/register,
    POST /v1/organizations, onboarding) keeps the 15-arg RPC. ``p_signup_token_hash``
    is the caller-computed SHA-256(PEPPER + st_ token); a failed provision
    rolls back the token insert (no orphan token). Raises RuntimeError on
    failure (fail-closed → 500).
    """
    cp.rpc("provision_team_with_token", params)

    # #10025: the FORWARD half of the default-row materialization — the signup
    # lane mints an organization like any other, so it must come out with the
    # same `kind='default'` row (see ensure_default_graph_row). Best-effort for
    # the same reason as `provision_org` above, and it is sharpest HERE: this
    # lane's `api_key` plaintext and signup token exist only in the response
    # that a raise would replace with a 500, so the agent would never be able to
    # authenticate to the org it just created.
    if params.get("p_org_id"):
        _mint_default_graph_row_best_effort(
            cp, str(params["p_org_id"]),
            params.get("p_graph_name"),  # type: ignore[arg-type]
            context="provision_org_with_token")

    # #2001 (W5): NEW post-RPC hook (agent_signup lane) — the signup path
    # has no eager TeamMeta statement, so the node is initialized here via
    # the write-time create-on-write seam. Idempotent MERGE; best-effort
    # (failure self-heals on the next FLOW write).
    org_id = params.get("p_org_id")
    if org_id:
        _ensure_onboarding_node_after_provision(cp, org_id, params)


def _ensure_onboarding_node_after_provision(cp, org_id: str,
                                            params: dict,
                                            *,
                                            prior_org_ids: list[str] | None = None) -> None:
    """Best-effort OnboardingState node init after an atomic provision.
    Never blocks provisioning (a graph failure self-heals on the next FLOW
    write via the create-on-write seam); the mirror read is one-directional
    (jsonb onboarding_complete → status 'complete', never clobber).

    ``prior_org_ids`` (#7678): when a caller already read the creator's active
    memberships (the create-org lane does, before this worker runs), pass them
    here and the duplicate ``active_membership_org_ids`` control-plane read is
    skipped. ``None`` keeps the legacy read for callers that have no such
    value (register/signup/onboarding).
    """
    try:
        from tortoise import hosted_api as _ha
        from tortoise.onboarding import state as _os
        mirror = None
        try:
            stored = org_onboarding_state(cp, org_id)
            if stored:
                mirror = stored.get("onboarding_complete")
        except Exception:
            mirror = None
        creator = params.get("p_user_id") or None
        if prior_org_ids is None:
            prior_org_ids = (active_membership_org_ids(cp, creator)
                             if creator else [])
        prior_ids = [tid for tid in prior_org_ids if tid != org_id]
        prior_fork = None
        if prior_ids:
            try:
                # #10452 review P3 (the RPC-side twin of the hosted lane's
                # P3): `prior_ids[0]` is a PRE-EXISTING org, so a #10180
                # promotion of it can predate this hook and its
                # `:OnboardingState` then lives in the PROMOTED default graph.
                # The historical `namespace=prior_ids[0]` open reads the graph
                # the promotion DEMOTED, where the node no longer is —
                # `read_prior_org_fork` answers None and
                # `resolve_init_fork_compact(True, None)` silently starts the
                # NEW org in `fork='self'`, a different onboarding mode than
                # the creator chose.
                #
                # ⛔ IT CALLS THE HOSTED LANE'S OWN HELPER, not `_org_sdk`
                # (#10510 — the finding this hook was fixed on). `_org_sdk`
                # RESOLVES the prior org's default name but never gates it on
                # the registry listing, so two of #10510's four rows went
                # wrong here: a pre-#3543 prior org (`organizations.
                # graph_name` = a bare `team_{prior}`, which the resolver
                # refuses by design, #10505) was opened through the
                # `namespace=` form, i.e. the absent `org_{prior}` — where the
                # node is not, so the fork was lost — and an UNLISTED prior org
                # (probe failure, or a hard-deleted graph: the #10450 arm) was
                # opened anyway, which MATERIALIZES that graph on a read path
                # (FalkorDB creates a graph on the first `GRAPH.QUERY` against
                # it; read-path write pin 4 bans it) with no
                # `journal_mint_write_ahead` on this lane.
                # `_prior_org_onboarding_fork` is the ONE door the hosted twin
                # opens a prior org through: it probes the listing, opens only
                # a name the probe observed (`_open_org_graph_sdk`), reads the
                # fork, and answers None on every failure — so the two lanes
                # cannot drift apart again.
                #
                # This costs ONE extra round trip (`db.list_graphs()`) on a
                # hook that already opens the prior graph and MATCHes a node in
                # it, and it runs where that read already ran: provision_org
                # and provision_org_with_token are submitted to `_cp_offload`,
                # so this is a POOL WORKER, never the event loop, and it issues
                # no second submission (a `_cp_offload` for a registry read
                # would charge it the 10 s PostgREST bound and map a bound miss
                # to the sign-in 503 — #3718/#3773/#7678). Fail-soft on the
                # same terms as the hosted helper: an unreadable control plane
                # or a failed probe answers the pre-#10452 behaviour, never a
                # guess.
                prior_fork = _ha._prior_org_onboarding_fork(prior_ids[0])
            except Exception:
                prior_fork = None
        fork, compact = _os.resolve_init_fork_compact(
            bool(prior_ids), prior_fork)
        _os.ensure_onboarding_state_node(
            _ha._make_sdk(namespace=org_id)._get_proj(), org_id,
            fork=fork, compact=compact,
            status_from_mirror=bool(mirror))
    except Exception:
        _logger.warning(
            "onboarding state init failed for team %s — self-heals on first write",
            org_id, exc_info=True)


def resolve_signup_token(cp, token_hash: str) -> str | None:
    """Resolve a signup-token hash → org_id; None = unknown/revoked.

    The caller (hosted_api) maps None to the UNIFORM 422 invalid_signup_token
    (same body for malformed/unknown/revoked/soft-deleted org — no existence
    signal). PostgREST does NOT echo SECURITY DEFINER RPC results with
    return=minimal (repo precedent: metering_increment) — the resolve RPC's
    scalar result is a VOLATILE return, so in production the echo is ALWAYS
    empty (the old echo-parsing here returned None for a VALID token → the
    token path 422'd in prod while passing against the fake's bare-string
    rpc). Read back the authoritative token row instead (the RPC already
    committed; a read-back failure raises fail-closed → 500, never a false
    422). A control-plane failure raises RuntimeError (fail-closed → 500,
    never 422).
    """
    try:
        cp.rpc("resolve_signup_token", {"p_token_hash": token_hash})
    except RuntimeError as e:
        _logger.warning(
            "resolve_signup_token RPC failed (%s) — fail-closed", e)
        raise
    rows = cp.query(
        "agent_signup_tokens",
        select=["org_id"],
        filters=[("token_hash", "eq", token_hash),
                 ("revoked_at", "is", None)],
    )
    return rows[0].get("org_id") if rows else None


class SignupTokenRecoveryError(Exception):
    """Semantic rejection of a recovery mint (token invalid/revoked, org
    deleted). Carries the HTTP status the caller should emit: uniform 422
    invalid_signup_token (indistinguishable from never-existed) — the RPC
    itself fails CLOSED on the FOR UPDATE zero-row lock and on soft-deleted
    orgs (never mints on a bad lock)."""

    def __init__(self, message: str, status: int = 422, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


_RECOVER_ERROR_CODES = {
    "token not found or revoked": (422, "invalid_signup_token"),
    "team deleted": (422, "invalid_signup_token"),
}


def recover_org_key(cp, *, token_hash: str, org_id: str,
                     lookup_hash: str,
                     key_prefix: str, max_api_keys: int | None) -> str:
    """Keyless recovery: mint a NEW key on the token's org (one RPC tx).

    The RPC (20260814000001) SELECTs the token row FOR UPDATE (serializes
    concurrent recoveries so the non-bootstrap cap cannot overshoot),
    rejects soft-deleted orgs, inserts the new api_keys row (created_via=
    'recovery', created_by='st_'||left(token_hash,12) — token-attributable,
    derived inside the RPC, never caller-supplied) and ONLY THEN, when a new
    row was actually inserted, revokes the OLDEST non-bootstrap key at the
    cap (deterministic, #750.10 semantics; a no-op retry must never revoke a
    live key). The plaintext api_key / key_hash are caller-held (they never
    reach SQL — the RPC binds auth on lookup_hash alone; review P2.8).

    PostgREST does NOT echo SECURITY DEFINER RPC results with return=minimal
    — read back the minted api_keys row (the RPC already committed; a missing
    row means the mint did NOT commit → fail-closed RuntimeError → 500,
    never a fabricated key). Raises SignupTokenRecoveryError (→ uniform 422)
    on semantic rejections; RuntimeError (fail-closed → 500) on control-plane
    failures. Returns org_id.
    """
    try:
        cp.rpc("recover_team_key", {
            "p_token_hash": token_hash,
            "p_org_id": org_id,
            "p_lookup_hash": lookup_hash,
            "p_key_prefix": key_prefix,
            "p_max_api_keys": max_api_keys,
        })
    except RuntimeError as e:
        msg = str(e)
        for code, (status, detail_code) in _RECOVER_ERROR_CODES.items():
            if code in msg:
                raise SignupTokenRecoveryError(
                    msg, status=status, code=detail_code) from e
        _logger.warning("recover_team_key RPC failed (%s) — fail-closed", e)
        raise
    # #16444: recover_team_key may revoke a key at the cap inside the RPC and
    # does not return the victim id — evict the org's warm MCP auth entries
    # immediately so the revoked key cannot keep authenticating from cache.
    _invalidate_mcp_auth_cache(org_id=org_id)
    rows = cp.query(
        "api_keys",
        select=["org_id"],
        filters=[("lookup_hash", "eq", lookup_hash),
                 ("org_id", "eq", org_id),
                 # [SECOND-MODEL-GATE] P2: a parallel sibling recovery can hit
                 # the cap and revoke the just-minted key between the RPC
                 # commit and this read-back — never return a dead key.
                 ("revoked_at", "is", None)],
    )
    if not rows:
        raise RuntimeError("recover_team_key returned no org_id")
    org_id = rows[0].get("org_id")
    if not isinstance(org_id, str) or not org_id:
        raise RuntimeError("recover_team_key returned no org_id")
    return org_id


def signup_token_row(cp, token_hash: str) -> dict | None:
    """Read a signup-token row (org_id, revoked_at) by its hash (#1715).

    Unlike resolve_signup_token, the read is UNFILTERED by revocation state
    — the revoke surface must distinguish live / already-revoked / unknown.
    None = no such token anywhere. A control-plane failure raises
    (fail-closed → 500, never a fabricated "unknown").
    """
    rows = cp.query(
        "agent_signup_tokens",
        select=["org_id", "revoked_at"],
        filters=[("token_hash", "eq", token_hash)],
    )
    return rows[0] if rows else None


def revoke_signup_token(cp, token_hash: str, org_id: str) -> None:
    """User-facing signup-token revocation (#1715, migration 20260826000001).

    Calls the service_role SECURITY DEFINER RPC — org-scoped + idempotent IN
    SQL: UPDATE ... WHERE token_hash AND org_id AND revoked_at IS NULL. An
    unknown token / another org's token / already-revoked is a zero-row
    NO-OP (no RAISE — the endpoint maps 404/403/already from its pre-read
    signup_token_row; the RPC's WHERE is the authoritative org-scope guard,
    so a caller can never revoke another org's token even with a wrong
    pre-read). The RPC is RETURNS void (PostgREST return=minimal does not
    echo volatile results) — the caller's pre-read is the state authority.
    A control-plane failure raises (fail-closed → 500, never a silent no-op).
    """
    try:
        cp.rpc("revoke_signup_token", {
            "p_token_hash": token_hash,
            "p_org_id": org_id,
        })
    except RuntimeError as e:
        _logger.warning(
            "revoke_signup_token RPC failed (%s) — fail-closed", e)
        raise


# ── Claim path (#1082, PR1 — 20260813000004) ────────────────────────────────
#
# claim_membership attaches a provider-verified Supabase user to the org
# resolved from an api_keys.lookup_hash (authoritative key→org binding,
# unique index 0007, revocation-aware). The RPC NEVER accepts org_id or
# identity from the caller (solution-verify P1): a client-supplied
# org_id/identity would let any key + any session JWT claim ANY org.


class ClaimError(Exception):
    """Semantic claim rejection (already_claimed / email_in_use / invalid key).

    Carries an HTTP status so hosted_api can translate directly (409 for
    already_claimed/email_in_use, 404/403 for key problems). Deliberately
    NOT a RuntimeError: these are expected client outcomes, not control-
    plane failures — the fail-closed contract (RPC errors → RuntimeError
    → 500) is untouched.
    """

    def __init__(self, message: str, status: int = 409, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


# RPC RAISE messages → (HTTP status, user-facing detail). The RPC codes are
# stable (SQL test suite 20260813000004 asserts them); PostgREST wraps them
# in a 400 with the message embedded.
_CLAIM_ERROR_CODES = {
    "key_required": (400, "api_key is required to claim a team"),
    "user_required": (400, "Claim requires a verified user"),
    "key_not_found": (404, "Invalid API key — no team resolves from this key"),
    "key_not_claimable": (403, "This is a session key and cannot claim a team"),
    "key_expired": (403, "This key has expired"),
    "already_claimed": (409, "Team has already been claimed by another user"),
}


def claim_membership(cp, *, lookup_hash: str, user_id: str, email: str) -> dict:
    """Call the claim_membership SECURITY DEFINER RPC (20260813000004).

    Attaches the verified Supabase user (user_id) + verified email to the
    org resolved from ``lookup_hash``'s api_keys row (authoritative
    key→org binding). Same key, same org, memories intact. Idempotent:
    an owner row already linked to ``user_id`` is a noop success.

    The caller (hosted_api) MUST have already verified the session JWT + the
    provider-verified-email invariant — the RPC is service-role and holds
    no auth.uid() (P2-FIX-J). Raises ClaimError on semantic rejections;
    RuntimeError (fail-closed) on control-plane failures.
    """
    try:
        cp.rpc("claim_membership", {
            "p_lookup_hash": lookup_hash,
            "p_user_id": user_id,
            "p_email": email,
        })
    except RuntimeError as e:
        msg = str(e)
        for code, (status, detail) in _CLAIM_ERROR_CODES.items():
            if code in msg:
                raise ClaimError(detail, status=status, code=code) from e
        raise
    # PostgREST return=minimal drops the jsonb body — success is 2xx.
    return {"status": "claimed"}


def is_anon_org(cp, org_id: str) -> bool:
    """True when *org_id* has an ACTIVE OWNER membership with user_id NULL.

    The shared anon predicate for the claim path (#1082 PR1: only an
    unclaimed org may be claimed) AND the derived-tier ceiling (#1082 PR2:
    unclaimed orgs run the reduced ``anon`` tier). Deliberately NOT the
    ``teams.email IS NULL`` proxy (reg- orgs set email at mint; legacy
    real-user orgs may have NULL email — both would misclassify).
    """
    rows = cp.query(
        "org_memberships",
        select=["id"],
        filters=[("org_id", "eq", org_id), ("role", "eq", "owner"),
                 ("status", "eq", "active"), ("user_id", "is", None)],
    )
    return bool(rows)


def org_by_email(cp, email: str) -> dict | None:
    """Org row for an email (register idempotency — 409 already_registered)."""
    rows = cp.query("organizations", select=["id"], filters=[("email", "eq", email)])
    return rows[0] if rows else None


def org_by_name(cp, name: str) -> dict | None:
    """Org row by display name (non-unique since #16821; informational only)."""
    rows = cp.query("organizations", select=["id"], filters=[("name", "eq", name)])
    return rows[0] if rows else None


def owned_org_replay_by_name(cp, user_id: str, name: str) -> dict | None:
    """#7677/#16821: the caller's own live org named *name*, or None.

    Display names are non-unique across orgs (#16821), so a globally named org
    is not a collision. The only idempotent-create replay is an org the caller
    actively owns (role='owner', status='active') that is live (not
    soft-deleted) and real (not pending_payment). Query the caller's own owner
    memberships only, oldest first, so another tenant's same-named org never
    resolves here; every non-replay case proceeds to the allowance gate.
    """
    if not _is_uuid(user_id):
        return None
    rows = cp.query(
        "org_memberships",
        select=["org_id"],
        filters=[("user_id", "eq", user_id), ("role", "eq", "owner"),
                 ("status", "eq", "active"), ("org_id", "neq", "")],
        order="created_at.asc",
    )
    for mem in rows:
        org_id = mem.get("org_id")
        if not org_id:
            continue
        row = org_by_id(cp, org_id)
        if row is None or row.get("name") != name:
            continue
        if row.get("deleted_at") is not None:
            continue
        if row.get("subscription_status") == _PENDING_PAYMENT_STATUS:
            continue
        return {
            "org_id": org_id,
            "graph_name": row.get("graph_name") or f"org_{org_id}",
            "tier": row.get("tier") or "free",
        }
    return None


def _api_keys_query_with_read_scope(cp, cp_select: list[str],
                                    filters: list[tuple]) -> list[dict]:
    """api_keys read with the #17316 + #8692 additive columns, drift-safe only.

    Retry ladder drops NEWEST-FIRST so a pre-#8692 schema never drops #17316's
    read_scope columns. When ``owner_user_id`` is dropped due to pre-migration
    drift, the key is deliberately left absent from each row so
    ``key_holder_user_id`` falls back to the pre-#8692 bootstrap derivation.
    """
    select_with_owner = [*cp_select, "read_scope_mode", "read_graph_ids", "owner_user_id"]
    select_with_scope = [*cp_select, "read_scope_mode", "read_graph_ids"]
    try:
        rows = cp.query("api_keys", select=select_with_owner, filters=filters)
    except Exception as e:
        if not _is_schema_drift_error(e):
            raise
        try:
            rows = cp.query("api_keys", select=select_with_scope, filters=filters)
        except Exception as e2:
            if not _is_schema_drift_error(e2):
                raise
            rows = cp.query("api_keys", select=list(cp_select), filters=filters)
    for row in rows:
        if row.get("read_scope_mode") is None:
            row["read_scope_mode"] = "legacy"
        if row.get("read_graph_ids") is None:
            row["read_graph_ids"] = []
    return rows


def org_api_keys(cp, org_id: str,
                  graph_id: str | None = None) -> list[dict]:
    """ALL api_keys rows for an org (revoked included — the dashboard lists
    them with their revoked_at; registry parity), newest first.
    #1708 D7: additive created_via/expires_at so the dashboard can classify
    ephemeral session keys from API data instead of a prefix heuristic.
    C3 (#2112): optional graph_id filter (surface 12 — per-graph key panel)
    + the C1 tenancy columns ride the select (scopes/delegation/graph_id/
    created_by_key_id) so the list renders scope state. #2380 (P2): the
    minting USER (created_by) rides the select too — hosted_api's supabase
    branch maps row.get("created_by") and would otherwise always see None
    in production (PostgREST only returns selected columns).
    """
    select = ["id", "key_prefix", "created_at", "last_used_at",
              "revoked_at", "enabled", "name", "created_via", "expires_at",
              "graph_id", "scopes", "delegation_depth", "created_by_key_id",
              "created_by"]
    filters = [("org_id", "eq", org_id)]
    if graph_id is not None:
        filters.append(("graph_id", "eq", graph_id))
    rows = _api_keys_query_with_read_scope(cp, select, filters)
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows


def api_key_by_id(cp, key_id: str) -> dict | None:
    """One api_keys row by id (revoke/shrink lookup — org-scoping +
    already-revoked + current scopes for the C3 shrink subset check).

    #4355: ``expires_at`` rides the select so the replacement-aware rotate can
    inherit the displaced row's expiry verbatim when the rotate body omits one
    (a body-omitted expiry must never WIDEN the replacement to a Never key).
    #2446: ``created_by`` rides it too — the member own-key gate reads it as
    the HOLDER of a self-service session row (`_session_key_holder`). The
    select is a projection, so adding a column is additive for every caller
    (rotate / revoke / PATCH / replace-own); omitting it would make every row
    look org-owned and silently 403 the whole member lane.
    """
    rows = _api_keys_query_with_read_scope(
        cp,
        ["org_id", "revoked_at", "created_via", "enabled", "name",
         "scopes", "graph_id", "delegation_depth", "created_by_key_id",
         "expires_at", "created_by"],
        [("id", "eq", key_id)],
    )
    return rows[0] if rows else None


# #1877: the per-person "one free org" entitlement — orgs WITHOUT an
# active paid subscription. Mirrors the dashboard ACTIVE_STATUSES
# (main.jsx:835) — keep the two definitions in sync (dual-maintenance).
_BILLING_ACTIVE_STATUSES = frozenset({"active", "past_due", "trialing"})


def count_active_free_memberships(cp, user_id: str) -> int:
    """Active memberships in orgs WITHOUT an active paid subscription — the
    Supabase twin of the registry count (tier='free' proxy; selfhost has no
    subscription model, #1877). Shape-gates user_id (#1719: a non-UUID
    literal would 22P02 → PostgREST 500) and skips dangling memberships
    (org_by_id None → not counted — the #302 soft-delete sweep can leave
    memberships for purged orgs).
    """
    if not _is_uuid(user_id):
        return 0
    count = 0
    for m in user_memberships(cp, user_id):
        org = org_by_id(cp, m["org_id"])
        if org is None:
            continue  # dangling membership — not counted, never a 500
        if org.get("subscription_status") not in _BILLING_ACTIVE_STATUSES:
            count += 1
    return count


# #2789: a not-yet-real org. An org in `pending_payment` has been minted but
# is not provisioned (no graph, no keys) and is hidden from every surface, so
# it must NOT consume the free-org allowance — excluded from the ownership
# count exactly like an active/paid subscription. (The #2789 design,
# webhook-provisioned org, never writes this state; the exclusion is the
# rules-table invariant plus a guard for any future writer.)
_PENDING_PAYMENT_STATUS = "pending_payment"


def owned_free_org_ids(cp, user_id: str) -> list[str]:
    """#2789: ids of orgs where *user_id* is an ACTIVE **owner** of an org
    with no active paid subscription — oldest first.

    The #1877 twin (`count_active_free_memberships`) counts MEMBERSHIPS; this
    counts OWNERSHIP. They are deliberately separate functions: the
    invite-join gates (`hosted_api.py:11393/11808/12320` and the two accept
    paths in this module) read the membership-scoped count, and #2789's
    out-of-scope list pins that semantics. Create-org gates read this one — a
    collaborator on someone else's free org owns nothing, so it must not block
    their own org (the trap that motivated #2789).

    Counting = active membership + ``role='owner'`` + org without an active
    paid subscription, excluding ``pending_payment`` (a not-yet-real org must
    not consume the allowance). Shape-gates user_id (#1719: a non-UUID literal
    would 22P02 → PostgREST 500) and skips dangling memberships
    (``org_by_id`` None → not counted — the #302 soft-delete sweep can leave
    memberships for purged orgs).
    """
    if not _is_uuid(user_id):
        return []
    ids: list[str] = []
    for row in cp.query(
        "org_memberships",
        select=["org_id", "role"],
        filters=[("user_id", "eq", user_id), ("status", "eq", "active"),
                 ("org_id", "neq", "")],
        order="created_at.asc",
    ):
        if (row.get("role") or "") != "owner":
            continue  # collaborator/invited-member — ownership is what counts
        org = org_by_id(cp, row["org_id"])
        if org is None:
            continue  # dangling membership — not counted, never a 500
        status = org.get("subscription_status")
        if status in _BILLING_ACTIVE_STATUSES:
            continue  # paid (or in the paying window) — not a free org
        if status == _PENDING_PAYMENT_STATUS:
            continue  # not real yet — does not consume the allowance
        ids.append(row["org_id"])
    return ids


def count_owned_free_orgs(cp, user_id: str) -> int:
    """#2789: ``len(owned_free_org_ids(...))`` — read-parity with the #1877
    twin (``count_active_free_memberships``) for callers that only need the
    count."""
    return len(owned_free_org_ids(cp, user_id))


def sole_owned_org_ids(cp, user_id: str) -> list[str]:
    """#4029: ids of orgs where *user_id* is the ONLY remaining owner.

    The account-deletion cascade (decision 1B, owner ruling on #4029) deletes
    the teams a departing person ALONE owns. An org qualifies when the user
    holds an ACTIVE ``role='owner'`` membership AND no OTHER active owner row
    exists for it.

    The other owners are read as ROWS and compared in Python, deliberately NOT
    with a ``user_id neq <id>`` PostgREST filter: SQL ``<>`` (and therefore the
    ``neq`` op, see the query dialect note) EXCLUDES NULL, so a second owner
    that is the anonymous agent anchor (``user_id IS NULL``) would be invisible
    and the user would be handed a team they are NOT solely responsible for.
    The placeholder membership (``org_id = ''``) is never an org.

    Shape-gates user_id (#1719: a non-UUID literal would 22P02 → 500).

    This gate is also the OWNERSHIP BOUNDARY, not just an id filter: memory
    belongs to the ACCOUNT (owner ruling on #3925), so a person's erasure may
    cascade only where that person *is* the account — an org they solely own.
    A member's or co-owner's erasure reaches no team memory. Do NOT widen this
    to "every org the caller belongs to", and do not read a per-subject erasure
    request as licence to build the account-side PII filter, which is deferred
    and unowned (#3925; the boundary is stated in
    ``docs/retention-and-deletion.md``).
    """
    if not _is_uuid(user_id):
        return []
    owned = cp.query(
        "org_memberships",
        select=["org_id"],
        filters=[("user_id", "eq", user_id), ("role", "eq", "owner"),
                 ("status", "eq", "active")],
        order="created_at.asc",
    )
    ids: list[str] = []
    for row in owned:
        org_id = row.get("org_id")
        if not org_id:
            continue
        owners = cp.query(
            "org_memberships",
            select=["user_id"],
            filters=[("org_id", "eq", org_id), ("role", "eq", "owner"),
                     ("status", "eq", "active")],
        )
        # An org reached from an active-owner row always yields >=1 owner row;
        # `owners and` keeps a defensive empty read from reading as "sole".
        # `_same_uuid` (P2-2), never `==`: the stored owner ids are canonical
        # while the caller's `user_id` may be any uuid form `_is_uuid` admits.
        if owners and all(_same_uuid(r.get("user_id"), user_id)
                          for r in owners):
            ids.append(org_id)
    return ids


def caller_membership_org_ids(cp, user_id: str) -> list[str]:
    """#4029 cycle-3: org ids where *user_id* has a membership row — ANY status.

    The account-deletion replay honours a durable claim
    (``account_deletions.claimed_org_ids``) for orgs whose cascade already
    began; ``remove_org_memberships`` sets those rows ``status='removed'`` but
    never deletes them, so an active-only read cannot see them and the claim
    is the only reach the org has. This read is therefore the CLAIM's
    ownership gate: a claimed id is honoured only when the caller actually
    holds a membership in the org, so a stale or malformed anchor naming a
    stranger's org cannot drive a cascade against it (the cycle-3 cross-user
    anchor shape).

    Shape-gates user_id (#1719: a non-UUID literal would 22P02 → 500).
    """
    if not _is_uuid(user_id):
        return []
    rows = cp.query(
        "org_memberships",
        select=["org_id"],
        filters=[("user_id", "eq", user_id)],
    )
    return [row.get("org_id") for row in rows if row.get("org_id")]


def membership_count_since(cp, *, cutoff: str, user_id: str | None = None,
                           identity: str | None = None,
                           role: str | None = None) -> int:
    """Membership rows created after ``cutoff`` for a user or an anon
    identity — the Supabase twin of the registry rate-limit counts
    (agent-signup per-identity 3/hour, org-create per-user 3/hour).
    NULL semantics: a row without the anchor column never matches.

    ``role`` narrows to owner rows when given (org-create parity: the
    registry counts ``(m:Membership {user_id:$uid, role:'owner'})`` — a
    user who accepted invites into other orgs must NOT be rate-limited
    from creating their own; review P2, PR #874).
    """
    filters: list[tuple[str, str, object]] = [("created_at", "gt", cutoff)]
    if user_id is not None:
        filters.append(("user_id", "eq", user_id))
    if identity is not None:
        filters.append(("identity", "eq", identity))
    if role is not None:
        filters.append(("role", "eq", role))
    return len(cp.query("org_memberships", select=["id"], filters=filters))


def org_members(cp, org_id: str, *, resolve_emails: bool = True) -> list[dict]:
    """Member listing (E8a): active + invited memberships for an org.

    Mirrors the registry ``list_members`` predicate (status active OR
    invited). Identity rows (NULL user_id — anon agents) surface their
    ``identity`` as ``user_id`` so the members API can round-trip
    DELETE/PATCH /members/{user_id} against them (the registry stores the
    anon anchor in user_id directly; 0009 keeps it in ``identity``).
    Emails prefer ``invited_email``; otherwise UUID member ids resolve via
    the GoTrue admin API (#17081), best-effort (None → "") within a 4s
    total budget. Callers that need only identity/counts pass
    ``resolve_emails=False`` to skip the lookups.
    """
    rows = cp.query(
        "org_memberships",
        select=["user_id", "identity", "role", "status", "invited_email"],
        filters=[("org_id", "eq", org_id)],
    )
    deadline = time.monotonic() + 4.0
    out = []
    for r in rows:
        if r.get("status") not in ("active", "invited"):
            continue
        uid = r.get("user_id")
        email = r.get("invited_email") or ""
        if resolve_emails and not email and _is_uuid(uid):
            remaining = deadline - time.monotonic()
            if remaining > 0:
                try:
                    email = user_email(uid, timeout=min(2.0, remaining)) or ""
                except Exception:
                    email = ""
        out.append({
            "user_id": uid or r.get("identity"),
            "role": r.get("role"),
            "status": r.get("status"),
            "email": email,
        })
    return out


def membership_role(cp, org_id: str, user_id: str) -> str | None:
    """Role of a member matched by user_id OR identity (agents), any status
    (mirrors the registry remove/role-change lookup which does not filter
    status). None when no row matches.

    #1719 (codebase-review P1-1): ``org_memberships.user_id`` is a uuid
    column — the two-column loop ran the ``user_id eq`` filter FIRST, so an
    identity anchor ("anon-abc") 22P02'd before the identity fallback ever
    matched → live 500 at remove_member/change_member_role. Branch on value
    shape: UUID values keep the lossless two-column loop (a duplicate
    identity-anchored row holding a UUID string still matches via identity);
    non-UUID values query identity only (they can never match a uuid column).
    """
    cols = ("user_id", "identity") if _is_uuid(user_id) else ("identity",)
    for col in cols:
        rows = cp.query(
            "org_memberships",
            select=["role"],
            filters=[("org_id", "eq", org_id), (col, "eq", user_id)],
        )
        if rows:
            return rows[0]["role"]
    return None


def set_membership(cp, org_id: str, user_id: str, **updates: object) -> None:
    """PATCH a membership row matched by user_id OR identity (remove =
    status 'removed'; role change = role). Raises on failure (fail-closed).
    Same #1719 shape-branch as membership_role — non-UUID anchors must never
    hit the uuid-typed ``user_id eq`` filter."""
    cols = ("user_id", "identity") if _is_uuid(user_id) else ("identity",)
    for col in cols:
        cp.query(
            "org_memberships",
            method="PATCH",
            filters=[("org_id", "eq", org_id), (col, "eq", user_id)],
            json_body=dict(updates),
        )
    _invalidate_mcp_auth_cache(org_id=org_id, user_id=user_id)


def expired_bootstrap_keys(cp, now: str) -> list[dict]:
    """Expired, non-revoked bootstrap api_keys (reconcile sweep — the
    ``created_via='bootstrap' AND revoked_at IS NULL AND expires_at < now``
    predicate, D3 #618 contract). NULL expires_at never matches (SQL
    semantics)."""
    return cp.query(
        "api_keys",
        select=["id"],
        filters=[("created_via", "eq", "bootstrap"),
                 ("revoked_at", "is", None),
                 ("expires_at", "lt", now)],
    )


def graph_metadata(cp, org_id: str) -> list[dict]:
    """Graph-metadata derivation for Supabase mode (reader inventory:
    graph_list). C1 (#2110): the graphs table (20260901000001) is the
    hosted SOR for org→graph 1:N — this seam now returns the default graph
    (derived from ``teams.graph_name``) PLUS custom graph rows
    (kind='custom' AND status='active'). Registry-shaped rows
    [{graph_id, org_id, name, kind, namespace, status}] so callers are
    mode-agnostic (plan §4.2 shared-seam contract, surface 10).

    Drift-safe: a schema one migration behind (no graphs table) degrades
    to default-only (the historical behavior) — logged, never 500s the
    dashboard.
    """
    rows = cp.query(
        "organizations", select=["id", "graph_name"], filters=[("id", "eq", org_id)]
    )
    if not rows or not rows[0].get("graph_name"):
        return []
    # C6 #2115: the default graph's override (kind='default' row, upserted by
    # set_graph_recording) rides the derived default row when present; None =
    # inherit org default (registry parity, #2110). #2701: a kind='default'
    # row also carries the DEFAULT graph's RENAMEABLE display name (upserted
    # by set_graph_name) — read it so a renamed default stays renamed across
    # reloads; the fallback stays the historical literal "default". The
    # namespace (teams.graph_name) is NEVER the display name — display is
    # cosmetic, the namespace is the data-plane storage key.
    default_rec = None
    default_name = "default"
    default_id = None
    # #10452 review P2: the default's NAMESPACE starts as the org pointer (the
    # pre-graphs-table answer) and is REPLACED by the value on the SAME row the
    # `stable_id` below comes from. The two are answers about ONE row, and this
    # function used to take one from `organizations.graph_name` and the other
    # from a later `public.graphs` statement — two statements, two snapshots
    # under READ COMMITTED (PostgreSQL 18 §13.2.1), so a
    # `promote_default_graph` committing between them published the default
    # with the DEMOTED namespace beside a `stable_id` naming the PROMOTED row.
    # `backup_sweep.enumerate_org_graphs` keys the dump off exactly this
    # namespace and labels it "default", so the torn pair dumps the demoted
    # graph's data under the default object key AND again as a custom graph.
    default_ns = rows[0]["graph_name"]
    default_auto_inject = None
    try:
        try:
            drow = cp.query(
                "graphs", select=["recording", "auto_inject", "name", "id", "namespace"],
                filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                         ("status", "eq", "active")],
            )
        except Exception as e_ai:
            if not _is_schema_drift_error(e_ai):
                raise
            drow = cp.query(
                "graphs", select=["recording", "name", "id", "namespace"],
                filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                         ("status", "eq", "active")],
            )
        if drow:
            default_rec = drow[0].get("recording")
            default_auto_inject = drow[0].get("auto_inject")
            default_id = drow[0].get("id")
            if drow[0].get("name"):
                default_name = drow[0]["name"]
            if drow[0].get("namespace"):
                default_ns = drow[0]["namespace"]
    except Exception:
        default_rec = None  # one migration behind → no default row support
        default_auto_inject = None
    default = {
        "graph_id": "default",
        "stable_id": default_id,
        "org_id": org_id,
        "name": default_name,
        "kind": "default",
        "namespace": default_ns,
        "status": "active",
        "recording": default_rec,  # inherit org default when None
        "auto_inject": default_auto_inject,  # inherit org default when None
    }
    try:
        try:
            custom = cp.query(
                "graphs",
                select=["id", "org_id", "name", "kind", "namespace", "status",
                        "recording", "auto_inject"],
                filters=[("org_id", "eq", org_id), ("kind", "eq", "custom"),
                         ("status", "eq", "active")],
                order="created_at",
            )
        except Exception as e_ai:
            if not _is_schema_drift_error(e_ai):
                raise
            custom = cp.query(
                "graphs",
                select=["id", "org_id", "name", "kind", "namespace", "status",
                        "recording"],
                filters=[("org_id", "eq", org_id), ("kind", "eq", "custom"),
                         ("status", "eq", "active")],
                order="created_at",
            )
    except Exception:
        _logger.warning("graphs table read failed — default-only list (migration 20260901000001 applied?)")
        return [default]
    out = [default]
    for r in custom:
        out.append({
            "graph_id": r["id"],
            "stable_id": r["id"],
            "org_id": r["org_id"],
            "name": r["name"],
            "kind": r.get("kind", "custom"),
            "namespace": r["namespace"],
            "status": r.get("status", "active"),
            "recording": r.get("recording"),
            "auto_inject": r.get("auto_inject"),
        })
    return out


# ── C2 (#2111): graph write + lifecycle seams (provisioning service) ────────

def insert_graph(cp, row: dict) -> None:
    """Insert a graphs row (Supabase-mode mint). C1 deliberately deferred
    the INSERT; C2's provisioning service owns the write. Raises on failure
    (a mint must not claim success for an unpersisted graph)."""
    cp.query("graphs", method="POST", json_body=row)


def _arming_remedy_for_log(org_id: str) -> str:
    """The arming remedy, for a log line that must NEVER raise (#14610 review F1).

    The ONE home of the command text is
    :func:`tortoise.record_writer.uncut_graph_remedy`, and this module keeps the
    record seam LAZY on purpose — so that name cannot be bound by the ``try``
    whose failure is being reported: a ``from X import Y`` inside a function makes
    ``Y`` LOCAL, and when ``X`` is the thing that failed to import, ``Y`` is
    unbound and the handler raises ``UnboundLocalError`` while BUILDING its
    message. That is the ONE failure this handler exists for, so the fallback
    below is the difference between a loud uncut row and an exception that
    :func:`_mint_default_graph_row_best_effort` swallows into a false "row NOT
    minted" (and a suppression window for the org).

    ⛔ The literal is duplicated only where the seam cannot be read AT ALL, and
    the duplication cannot drift: `tests/test_14582_creation_hook.py` asserts it
    is byte-for-byte :func:`record_writer.uncut_graph_remedy`'s own output.
    """
    try:
        from tortoise.record_writer import uncut_graph_remedy

        return uncut_graph_remedy(org_id)
    except Exception:  # noqa: BLE001, RUF100
        return (f"`tools/record_allocator_cli.py backfill --org-id {org_id} --arm "
                f"--acknowledge-cutover`")


def _provision_default_graph_record(org_id: str, graph_id: str) -> None:
    """#14582 — the CREATION HOOK for the org's `kind='default'` graph row.

    Called at every arm of :func:`ensure_default_graph_row` that yields a row id:
    the active-row short-circuit, the mint, and the convergent adopt. ⛔ ALL
    THREE, deliberately — the short-circuit is not just an optimisation here: a
    (re-)provision of an org whose default row already exists is the path that
    re-runs this hook over a row it did not mint. `provision_graph_record` is
    idempotent (`active` ⇒ no-op), so the repeat costs one scoped read.

    ⛔ AND TWO MORE DOORS MINT THIS SAME ROW ON DEMAND, so they call this hook
    too: :func:`set_graph_name` and :func:`set_graph_recording` create a
    `kind='default'` row when the org has none (a rename or a recording toggle is
    a plausible FIRST write), and neither is reachable from
    :func:`ensure_default_graph_row`. Their PATCH arms do NOT call it — a row
    that already exists is `backfill`/`sweep`'s population (see the scope note
    below).

    ⛔ AND IT IS **NOT** A SELF-HEAL FOR A PRE-EXISTING GRAPH (#14624 review
    ISSUE 2; an earlier revision of this docstring claimed it was, and that
    sentence is the one a maintainer reads when deciding whether the
    pre-existing population needs `backfill` at all). The reachability, read off
    the tree: :func:`ensure_default_graph_row`'s only production caller is
    :func:`_mint_default_graph_row_best_effort`, and the credential resolvers'
    one home :func:`default_graph_for_credential` returns a PRESENT row's id at
    its own short-circuit **without** calling the mint. So an org whose default
    graph was missed — the hook failed, or the graph predates it; both have the
    ROW and lack the cursor row — is **not** reached here by its next
    authenticated request. Its remedy is `tools/record_allocator_cli.py
    backfill --arm --acknowledge-cutover` (or `sweep`), which is what that CLI's
    own cutover text says and what `/health`'s `record.armed_but_uncut` entry
    names — ⛔ NOT a bare `backfill`, which only SEEDS the row and (a `seeded` row
    allocating nothing) leaves the graph red (#14610 review F1). The population this
    arm DOES cover is a re-provision (every provisioning wrapper —
    :func:`provision_org`, :func:`provision_org_with_token`, agent signup, the
    onboarding sub-org and the checkout replay — calls
    :func:`_mint_default_graph_row_best_effort`) and the race in
    which the row appears after the credential path's miss read.

    ⛔ WHEN IT DOES RUN OVER A PRE-EXISTING GRAPH — the re-provision and the race
    above — the floor is not this caller's business: the SHORT-CIRCUIT arm can
    select a graph that already exists and may carry a journal this hook never
    accounted for. The hook derives its floor from
    `record_allocator.JOURNAL_COUNT_SQL` in the same tenant-scoped transaction, so
    a graph with journal lines `1..N` seeds to `N` — the count is how many
    positions already exist. A hard-coded `0` here would refuse exactly the
    pre-existing population this arm can select (`SeedRefused(reason="divergence")`,
    with text claiming the record holds positions the journal cannot reproduce,
    which is false for a healthy pre-existing graph).

    ⛔ BEST-EFFORT, and this one is not even a choice: this function's caller
    (`_mint_default_graph_row_best_effort`) exists because `#10025` F1 forbids
    failing the caller — the provisioning RPC's own data-plane graph is already
    committed, and an agent-signup's plaintext key exists only in the response a
    raise would replace with a 500. So a record fault here is LOGGED and made
    VISIBLE (`/health` `record.armed_but_uncut`, and the arming remedy), never
    raised.
    """
    # ⛔ THE HANDLER CANNOT NAME A BINDING THIS `try` ESTABLISHES (#14610 review
    # F1): the import below is the thing that fails on the arm this handler exists
    # for, so the remedy text comes from `_arming_remedy_for_log`, which re-reads
    # the seam and falls back to a pinned literal. Both names used by the handler
    # are defined before it.
    try:
        from tortoise.record_writer import provision_graph_record

        provision_graph_record(org_id=org_id, graph_id=graph_id)
    except Exception:
        _logger.error(
            "the default graph row %s (%s) exists but its record cursor could "
            "NOT be provisioned (the record seam is unimportable, or the "
            "provision itself failed) — every record this org writes is refused "
            "until its row is ARMED: run %s",
            graph_id, org_id, _arming_remedy_for_log(org_id), exc_info=True)


def ensure_default_graph_row(cp, org_id: str,
                            graph_name: str | None = None) -> str | None:
    """Idempotently ensure the org's ``kind='default'`` graphs row (#10025).

    ``20261028000001`` BACKFILLS that row for the organizations that exist when
    it runs. Nothing re-runs it, so the forward half of the job is HERE: every
    organization minted afterwards must come out with the same row, or
    :func:`default_graph_id_for` returns ``None`` for it and
    :func:`tortoise.record_writer.record_tenant_for` refuses every record write
    as ``no_tenant`` for ever — while ``/health`` still reads armed and green
    (its counters are a DECLINE channel only). That is the measured production
    incident #10025 exists to close, re-created at one per signup.

    Called from :func:`provision_org` and :func:`provision_org_with_token` — the
    two RPC wrappers EVERY provisioning path routes through (``/v1/register``,
    ``POST /v1/organizations``, agent signup, the onboarding sub-org, the
    checkout replay). One hook at each chokepoint rather than a call site per
    lane, because a per-lane list is exactly how the NEXT provisioning path
    ships without it. Returns the row's id, or ``None`` when the mint is
    deliberately a no-op (below).

    Idempotent by the SAME guards the migration uses, read the same way: an
    ACTIVE ``kind='default'`` row short-circuits (its id is returned); a
    non-deleted graph already *named* ``'default'`` makes the mint a no-op
    instead of a ``uq_graphs_org_name_active`` violation (the residual the
    migration also documents — the operator renames the colliding graph);
    otherwise exactly one row is inserted, with the migration's shape
    (``namespace`` = the org's storage key, ``recording`` NULL).

    ⚠️ Those guards are read-then-write, so they are idempotent SEQUENTIALLY
    only. Two concurrent calls for one org — a client retry, or provisioning
    racing an operator re-run of ``20261028000001`` — can both pass them and
    both insert; the loser collides on ``uq_graphs_org_name_active`` and then
    ADOPTS the winner's row (the convergent arm below, the same one
    :func:`set_graph_name` uses) rather than 500ing a request whose org is
    fine. A collision with any OTHER graph is impossible here: the name-
    collision guard above already returned ``None`` for it.

    ⛔ RAISES on a failed insert, deliberately — that is THIS function's
    contract, and :func:`insert_graph`'s: a mint must not claim success for an
    unpersisted graph.

    ⚠️ Which is why the two PROVISIONING callers wrap it
    (:func:`_mint_default_graph_row_best_effort`) instead of letting it
    propagate. Raising out of ``provision_org`` is not free there: its RPC has
    already committed, while every caller treats a raise as "nothing was
    provisioned" and compensates destructively (the data-plane graph is
    deleted, an agent-signup key is lost, and the retry is refused). The mint
    cannot simply run BEFORE the RPC either: ``graphs.org_id`` (created as
    ``team_id``, renamed by ``20260915000001``) is
    ``NOT NULL REFERENCES public.teams(id)`` (``20260901000001``), so the org
    row it names does not exist until the RPC commits.

    ⛔ SO HOW DOES A MISSED MINT GET HEALED? Three ways, none of them
    operator-only: (1) the failure is logged at ERROR by the wrapper, naming
    the org and the residual state; (2) the org's next credential resolution
    self-heals it — :func:`default_graph_id_for_credential` calls this function
    when :func:`default_graph_id_for` finds no row, and every credential
    resolver (API key, hosted SESSION/JWT, OAuth) goes through it — so the
    unnamed window closes on first use rather than lasting forever; (3)
    re-running ``20261028000001`` or re-provisioning (both idempotent) heals it
    explicitly — documented in
    ``docs/ops/multi-graph-migration-runbook.md``.
    ⚠️ (2) and (3) hold for a TRANSIENT miss only. For the two PERSISTENT
    residuals (a graph already named ``default``; a ``kind='default'`` row
    whose status is neither ``active`` nor ``deleted``) NEITHER heals it: this
    function returns ``None``/raises for the first and the migration's index
    blocks the second, so the operator fix in that runbook's "Two real
    residuals" (rename the colliding graph / correct the row's status, then
    re-run) is the only path. The error text in
    :func:`_mint_default_graph_row_best_effort` states that split, because the
    operator's loudest channel must not promise a healing that cannot happen.
    """
    rows = cp.query(
        "graphs", select=["id", "status"],
        filters=[("org_id", "eq", org_id), ("kind", "eq", "default")],
    )
    for row in rows or []:
        # 'active' is the predicate `default_graph_id_for` names a tenant by,
        # and `graphs.status` is NOT NULL DEFAULT 'active' — so an absent value
        # IS an active row, while any OTHER value leaves the org unnamed, which
        # is exactly how the migration's `status = 'active'` guard reads it.
        if (row.get("status") or "active") == "active" and row.get("id"):
            # #14582: the short-circuit arm — a PRESENT default row returns here
            # without re-running the creation door, because the credential
            # resolvers reach this function only on their MISS path (see the
            # docstring: a graph that predates the hook is NOT healed by its next
            # authenticated request, and `record_allocator_cli.py backfill` is its
            # remedy). The hook call below therefore fires on the two routes the
            # docstring names — a re-provision of the default row, and the race in
            # which the row appears after the credential path's miss read — and it
            # is idempotent when the record is already `active`.
            _provision_default_graph_record(org_id, row["id"])
            return row["id"]
    if cp.query("graphs", select=["id"],
                filters=[("org_id", "eq", org_id),
                         ("name", "eq", "default"),
                         ("status", "neq", "deleted")]):
        # A live graph is already NAMED 'default' — see the docstring. This is
        # the migration's documented residual, and it is a PERMANENT one for
        # this org: no other path mints the row, `default_graph_id_for` keeps
        # returning None, and every record write for the org is refused
        # `no_tenant` while `/health` reads armed and green. The residual is
        # documented, but its OCCURRENCE must not be invisible too — the
        # operator's fix is to rename the colliding graph and re-run
        # `20261028000001`.
        _logger.warning(
            "default graph row NOT minted for org %s: a live graph is already "
            "named 'default' (name collision); the org's record writes will "
            "be refused `no_tenant` until that graph is renamed and "
            "20261028000001 is re-run", org_id)
        return None  # a live graph is already NAMED 'default' — see docstring
    if not isinstance(graph_name, str) or not graph_name:
        tro = cp.query("organizations", select=["graph_name"],
                       filters=[("id", "eq", org_id)])
        graph_name = tro[0].get("graph_name") if tro else None
    if not isinstance(graph_name, str) or not graph_name:
        # The migration guards `o.graph_name IS NOT NULL` for the same reason:
        # a default row with no namespace would point at no data plane. Also
        # permanent for this org unless the org row is repaired — so say so.
        _logger.warning(
            "default graph row NOT minted for org %s: organizations.graph_name "
            "is empty, so the row would have no data-plane namespace; the "
            "org's record writes will be refused `no_tenant`", org_id)
        return None
    graph_id = f"g_{_uuid.uuid4().hex[:16]}"
    try:
        insert_graph(cp, {
            "id": graph_id,
            "org_id": org_id,
            "name": "default",
            "kind": "default",
            "namespace": graph_name,
            "status": "active",
            "recording": None,
        })
    except Exception as insert_error:
        # Convergent upsert (the same arm `set_graph_name` uses below): the
        # guards above are read-then-write, so a CONCURRENT mint for the same
        # org — a client retry, or provisioning racing an operator re-run of
        # `20261028000001` — sees no row, inserts, and loses on one of TWO
        # arbiters: `uq_graphs_org_name_active`, or (since #10025)
        # `uq_graphs_org_default_active` (`(org_id) WHERE kind='default' AND
        # status <> 'deleted'`) when the winner is a default row under any name.
        # That is not an unpersisted graph: the winner's row is exactly the one
        # this call was trying to create, so adopt it rather than turning a
        # replay-safe mint into a provisioning 500. Any OTHER insert failure
        # still raises (`insert_graph`'s contract: a mint must not claim
        # success for an unpersisted graph).
        #
        # ⚠️ NO `name = 'default'` filter, deliberately: `set_graph_name`'s
        # insert arm mints `kind='default'` under the USER'S chosen name, so a
        # rename that wins this race leaves an ACTIVE default row called e.g.
        # `Team HQ`. Filtering on the name would miss it, re-raise, and log
        # "the org is unnamed" for an org that IS nameable — a false alarm on
        # the one channel the #10025 diagnosis depended on. This is the read
        # `set_graph_name`'s own convergent arm performs (org + kind + active).
        try:
            rows = cp.query(
                "graphs", select=["id", "status"],
                filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                         ("status", "neq", "deleted")],
            )
        except Exception:
            # The adopt read failed too. Re-raise the INSERT error, not this
            # one — the insert is the failure under investigation, and the
            # read is a recovery attempt whose own fault must not mask it.
            _logger.warning(
                "the adopt read after a failed default-graph insert also "
                "failed for org %s — re-raising the INSERT error",
                org_id, exc_info=True)
            raise insert_error from None
        for row in rows or []:
            if (row.get("status") or "active") == "active" and row.get("id"):
                # #14582: the CONVERGENT ADOPT arm mints no row of its own — it
                # adopts the winner's — so the hook runs for the id that
                # actually became durable, not for the one this call invented.
                _provision_default_graph_record(org_id, row["id"])
                return row["id"]
        raise
    # #14582: the MINT arm — this call created the row, so it owns provisioning.
    _provision_default_graph_record(org_id, graph_id)
    return graph_id


#: How long a mint that COULD NOT succeed is not re-attempted for the same org
#: (#10025 review round 13, F3). The auth-path self-heal would otherwise re-pay
#: the attempt — 3 synchronous control-plane point reads plus a WARNING, or plus
#: an ERROR with a traceback on a broken `graphs` table — on EVERY authenticated
#: request for an org whose mint cannot succeed, for ever: all 128 production
#: keys are org-wide, so that is unbounded log volume on the very channel the
#: #10025 diagnosis depended on, on a path no successful request can clear.
#:
#: ⚠️ This cache only ever suppresses a redundant WRITE attempt. The READ
#: (`default_graph_id_for`) still runs on every request, so a row that appears by
#: any other route (the migration re-run, an operator fix) is picked up
#: immediately — the cache can never hide a healing, it can only stop re-trying
#: a mint the org provably could not get.
_DEFAULT_ROW_MINT_RETRY_S = 300.0
_DEFAULT_ROW_MINT_RETRY: dict[str, float] = {}
#: Prune the cache above this many orgs (see `_record_default_row_mint_failure`).
_DEFAULT_ROW_MINT_RETRY_MAX = 1024
#: Serialises every access to `_DEFAULT_ROW_MINT_RETRY` (#10027 review F1).
#: The dict is PROCESS state, and this mint runs on several executors in the
#: same process — the auth pool (`resolve_api_key`, up to
#: `monitoring.CONTROL_PLANE_WORKERS` threads), the org pool (`provision_org`),
#: the telemetry pool (a hosted SESSION/JWT, `hosted_api._session_user_org`'s
#: best-effort offload, since #10046) and the event loop's DEFAULT EXECUTOR (the
#: MCP OAuth lane's `asyncio.to_thread`, since #10046) — so a bare
#: read-modify-write over it is not safe:
#: CPython documents that "iterating views while adding or deleting entries in
#: the dictionary may raise a RuntimeError or fail to iterate over all
#: entries", and a raise here is not a lost cache entry, it is an exception out
#: of a helper whose contract is "never fail the caller" (a 500 on the
#: org-wide-key auth lane, or an account lost after the provision RPC has
#: committed). Same shape as `hosted_api._DREAM_LOCKS_GUARD`.
_DEFAULT_ROW_MINT_RETRY_GUARD = threading.Lock()


def _mint_default_graph_row_best_effort(cp, org_id: str,
                                       graph_name: str | None = None, *,
                                       context: str) -> str | None:
    """Ensure the org's default row, never failing the caller (#10025 F1).

    The seam that must SURVIVE an unreadable control plane: both provisioning
    wrappers (their RPC has committed, and their callers compensate
    destructively on a raise) and the credential-resolution self-heal — an API
    key since #10025, and a hosted SESSION/JWT and an OAuth ``oat_`` token since
    #10046, all through :func:`default_graph_id_for_credential` (auth must not
    fail because a control-plane write did). Returns the row's id, or ``None``
    when the mint could not be done — which leaves the record write REFUSED
    ``no_tenant`` (the documented fail-closed direction), never filed under a
    guessed tenant.

    ⛔ The failure is logged at ERROR, naming the org, because the opposite
    failure is the one #10025 exists to close: an org whose record refuses
    every write with no signal anywhere.

    A failed attempt is not re-tried for the same org for
    :data:`_DEFAULT_ROW_MINT_RETRY_S` — see that constant: two of this
    function's exits are PERMANENT for the org (a live graph already named
    ``default``; an empty ``organizations.graph_name``) and a broken table is
    not fixed by the next request either, so the auth path must not pay and log
    the attempt per request. The row is still READ on every request.

    ⛔ Neither the read nor the write of that cache may raise: this runs on the
    auth lane and after a committed provision RPC, so the whole point of the
    seam is that a cache problem cannot fail the caller (see
    :data:`_DEFAULT_ROW_MINT_RETRY_GUARD`).
    """
    now = time.monotonic()
    with _DEFAULT_ROW_MINT_RETRY_GUARD:
        last_attempt = _DEFAULT_ROW_MINT_RETRY.get(org_id)
    if last_attempt is not None and (now - last_attempt) < _DEFAULT_ROW_MINT_RETRY_S:
        _logger.debug(
            "default graphs row for org %s: not re-attempting (%s) — last "
            "attempt %.0fs ago", org_id, context, now - last_attempt)
        return None
    try:
        row_id = ensure_default_graph_row(cp, org_id, graph_name)
    except Exception:
        _record_default_row_mint_failure(org_id, now)
        _logger.error(
            "default graphs row NOT minted for org %s (%s): the org's record "
            "writes stay refused `no_tenant` until it is healed — a TRANSIENT "
            "cause (an unreadable table, a race) heals on the org's next "
            "credential resolution — API key, hosted session/JWT or OAuth "
            "`oat_` token, which all re-attempt the mint. The two PERSISTENT "
            "shapes do not: a graph already named 'default', and a "
            "kind='default' row whose status is neither 'active' nor "
            "'deleted' — a re-run of 20261028000001 skips those too (it "
            "cannot mint beside them), so the operator fix is the one in "
            "docs/ops/multi-graph-migration-runbook.md 'Two real residuals' "
            "(rename the colliding graph, or correct that row's status, then "
            "re-run). The caller itself SUCCEEDED and must not be failed for "
            "this",
            org_id, context, exc_info=True)
        return None
    if row_id is None:
        # A deliberate no-op (name collision / no namespace): permanent for this
        # org, and the mint itself already logged the reason at WARNING.
        _record_default_row_mint_failure(org_id, now)
    else:
        with _DEFAULT_ROW_MINT_RETRY_GUARD:
            _DEFAULT_ROW_MINT_RETRY.pop(org_id, None)
    return row_id


def _record_default_row_mint_failure(org_id: str, now: float) -> None:
    """Mark an org's mint as un-retryable for the retry window.

    Bounded on purpose: an unbounded dict keyed by org is a leak in a
    long-lived process, so expired entries are pruned once it grows.

    ⛔ The prune iterates a SNAPSHOT, never the live view. This dict is
    process-global and is written from concurrent executors in ONE process —
    the auth pool (8 workers, through the API-key self-heal), the org pool (4,
    the provisioning wrappers), the telemetry pool (a hosted SESSION/JWT) and
    the loop's default executor (the MCP OAuth lane) — so one of them can run
    while another inserts a new org key.
    Mutating a dict during iteration "has an undefined effect and will in most
    cases raise a RuntimeError exception" (PEP 3106; CPython raises
    `dictionary changed size during iteration`), and that raise would not stay
    here: this function is called from INSIDE
    `_mint_default_graph_row_best_effort`'s `except Exception:` arm, and from the
    provisioning wrappers AFTER their RPC has committed. It would therefore
    escape a helper whose whole contract is "never fail the caller": an auth
    500 on the org-wide-key lane, and a costed account on the signup lane.

    ⛔ A snapshot ALONE does not exclude a peer thread: building it still walks
    the mapping, so a concurrent insert can raise inside the walk itself. The
    record-and-prune therefore also runs under
    :data:`_DEFAULT_ROW_MINT_RETRY_GUARD` — that is what actually excludes a
    second thread — while the snapshot (``dict.copy()``, a C-level copy of the
    table, and NOT ``dict.items()``, which is a live view) means the walk is
    never a view of the live mapping. The guard is uncontended on the common
    path, where nothing is written at all, so it does not serialise the auth
    hot path; and this function must never raise, because it is called from
    inside an ``except`` arm and after a committed provision RPC.
    """
    with _DEFAULT_ROW_MINT_RETRY_GUARD:
        _DEFAULT_ROW_MINT_RETRY[org_id] = now
        if len(_DEFAULT_ROW_MINT_RETRY) > _DEFAULT_ROW_MINT_RETRY_MAX:
            stale = [oid for oid, ts in _DEFAULT_ROW_MINT_RETRY.copy().items()
                     if (now - ts) >= _DEFAULT_ROW_MINT_RETRY_S]
            for oid in stale:
                _DEFAULT_ROW_MINT_RETRY.pop(oid, None)


def delete_graph_row(cp, org_id: str, graph_id: str) -> None:
    """Hard-delete a graphs row by (id, org) — the rollback path for a
    failed mint (D11: no orphan graph). Never touches the default graph.

    #10025: the default graph now HAS a `kind='default'` row, so "it has no
    row" is no longer what keeps this off it — the explicit `kind neq
    'default'` filter below is. It matters: the record's layer tables FK
    `(org_id, graph_id) -> public.graphs (org_id, id) ON DELETE CASCADE`, so a
    hard delete of the default row would silently take that org's record rows
    with it. A DELETE that matches nothing (the default) is a no-op."""
    cp.query("graphs", method="DELETE",
             filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                      ("kind", "neq", "default")])


def soft_delete_graph(cp, org_id: str, graph_id: str) -> bool:
    """Soft-delete a graphs row (status='deleted' tombstone — the v1
    lifecycle). Returns True when a non-default row was tombstoned, False
    when nothing matched (unknown graph OR the default — callers
    distinguish by a prior kind lookup for the 403 default-guard).

    #2304: stamps ``deleted_at`` (the trash grace window's start — the
    purge enforces the _GRAPH_PURGE_GRACE_DAYS recovery period off it; legacy tombstones
    (deleted_at NULL) predate the column and are treated as past-grace).

    #10180: the PATCH itself carries the ``kind != 'default'`` predicate and its
    rowcount IS the answer, exactly as :func:`restore_graph` does (#2463). The
    kind read above is only what lets a caller tell "default" from "unknown" for
    its 403; on its own it is a CHECK-THEN-ACT, and a graph can be PROMOTED
    between it and the write. Before this, the PATCH matched on id/org only, so
    that interleaving tombstoned the org's brand-new DEFAULT row — leaving zero
    live defaults, a state no surface can repair (`default_graph_id_for` filters
    `status='active'` → the record refuses `no_tenant` for ever; `trash_graphs`
    lists `kind='custom'` only, so the row is not in the trash; `restore_graph`
    refuses `kind='default'`).
    """
    rows = cp.query(
        "graphs", select=["kind"],
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id)],
    )
    if not rows:
        return False
    if rows[0].get("kind") == "default":
        return False
    updated = cp.query(
        "graphs", select=["id"], method="PATCH",
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                 ("kind", "neq", "default")],
        json_body={"status": "deleted",
                   "deleted_at": _now_iso()},
    )
    return bool(updated)


def restore_graph(cp, org_id: str, graph_id: str) -> bool:
    """#2304 trash restore: flip a tombstoned custom row back to active and
    clear the deletion stamp. Returns False when nothing matched (unknown /
    active / default / ALREADY PURGED — callers 404/403/410). Keys stay dead
    (revoked at delete; restore never resurrects them) — the owner mints
    fresh keys after. A purged row (purged_at set — data physically erased)
    is never restorable: False so callers can 410.

    The PATCH itself is CONDITIONED on the tombstone state (status eq
    deleted + purged_at null) and observes whether it matched: PATCH with a
    select returns the UPDATED rows ([] when the WHERE matched nothing — a
    concurrent purge stamp between the pre-read and the PATCH makes the
    flip a no-op and returns False, so a purge can never be clobbered and
    the caller is never told a phantom restore happened (#2463 P2).
    Callers additionally serialize on the per-org sweep lock."""
    rows = cp.query(
        "graphs", select=["kind", "status", "purged_at"],
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id)],
    )
    if not rows or rows[0].get("kind") == "default" \
            or rows[0].get("status") != "deleted" \
            or rows[0].get("purged_at"):
        return False
    updated = cp.query(
        "graphs", select=["id"], method="PATCH",
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                 ("status", "eq", "deleted"), ("purged_at", "is", None)],
        json_body={"status": "active", "deleted_at": None,
                   "purged_at": None, "purged_residual": False},
    )
    return bool(updated)


def trash_graphs(cp, org_id: str) -> list[dict]:
    """#2304: tombstoned custom rows of an org (the trash list) — the owner
    restore surface. ``deleted_at`` NULL = legacy tombstone (predates the
    column; purge treats it as past-grace). Purged rows (purged_at set) are
    excluded — data is physically gone; nothing to restore."""
    rows = cp.query(
        "graphs",
        select=["id", "name", "namespace", "deleted_at"],
        filters=[("org_id", "eq", org_id), ("status", "eq", "deleted"),
                 ("kind", "eq", "custom"), ("purged_at", "is", None)],
        order="deleted_at",
    )
    return [
        {"graph_id": r["id"], "name": r.get("name"),
         "namespace": r.get("namespace"),
         "deleted_at": r.get("deleted_at")}
        for r in rows
    ]


def purge_graph_row(cp, org_id: str, graph_id: str, *, now: str,
                    residual: bool = False) -> bool:
    """#2304: stamp a tombstoned row ``purged_at`` (data physically erased
    by the purge sweep). ``residual`` True = namespace retained (re-occupied
    — the ownership guard tripped; the row keeps its namespace for operator
    review). Keeps the row (audit tombstone). Returns False when the row is
    not a tombstone (idempotent re-runs: a purged row returns False too —
    the sweep treats that as done).

    The stamp PATCH is CONDITIONED on status=deleted and observes whether it
    matched (#2464 P2): a restore flipping the row to ACTIVE between the
    purge's pre-drop re-verify and the stamp must never get purged_at
    stamped onto a live graph — the conditional PATCH matches 0 rows and
    returns False (the registry-lane stamp conditions on status too)."""
    rows = cp.query(
        "graphs", select=["id"],
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                 ("status", "eq", "deleted")],
    )
    if not rows:
        return False
    updated = cp.query(
        "graphs", select=["id"], method="PATCH",
        filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                 ("status", "eq", "deleted")],
        json_body={"purged_at": now, "purged_residual": bool(residual)},
    )
    return bool(updated)


def set_graph_name(cp, org_id: str, graph_id: str, name: str) -> bool:
    """#2701: rename a graph's DISPLAY name on a graphs row.

    Custom rows PATCH directly. The DEFAULT graph is renamed on its
    `kind='default'` row — `20261028000001` mints one per organization (#10025)
    — created on demand by set_graph_recording / a prior rename when it is
    still absent. `#10025` keys that branch on the row's KIND, not on the
    `"default"` sentinel, because the default graph now has a real id of its
    own and renaming it by that id must take the same path. The row's
    namespace is NEVER touched by a rename — it is the org's data-plane
    storage key (teams.graph_name at upsert; graphs.namespace is text NOT
    NULL, 20260901000001). Returns True when the name was written against a
    known graph, False when the custom graph is unknown (the default graph
    is always known — its display row is created on demand). Live-name
    uniqueness (uq_graphs_org_name_active) is the DB backstop for the
    caller's pre-check (409), mirroring create-graph's pre-check-then-
    insert contract."""
    if graph_id != "default":
        # #10025: the branch is keyed on the row's KIND, not on the sentinel
        # id — the default graph now HAS a real id, and renaming it by that id
        # must still take the default path below (which refuses to touch the
        # namespace). A row that is not the default PATCHes its name directly.
        rows = cp.query(
            "graphs", select=["id", "kind"],
            filters=[("id", "eq", graph_id), ("org_id", "eq", org_id),
                     ("status", "eq", "active")],
        )
        if not rows:
            return False
        if rows[0].get("kind") != "default":
            cp.query(
                "graphs", method="PATCH",
                filters=[("id", "eq", graph_id), ("org_id", "eq", org_id)],
                json_body={"name": name},
            )
            return True
        # kind == 'default' → fall through: the default path renames THIS row and
        # never writes `namespace`. The caller NAMED a row above (and it is
        # known to be this org's ACTIVE default), so the PATCH targets THAT id —
        # never a re-resolved `rows[0]`. ⚠️ A tombstoned `kind='default'` row
        # beside an active one is POSSIBLE (defensively: `soft_delete_graph`
        # refuses `kind='default'`, so no supported path produces the
        # tombstone), and `20261028000001`'s `uq_graphs_org_default_active`
        # (`(org_id) WHERE kind='default' AND status <> 'deleted'`) makes TWO
        # LIVE rows impossible — a second live row now collides there instead
        # of silently existing, and this function's insert arm below converges
        # onto the winner. The tombstone pair is still reachable by raw SQL /
        # ops, and a fresh read returns the two in unspecified order, so a
        # re-resolve could PATCH the row nobody resolved, still return True, and
        # leave the visible rename unapplied.
        named_default_row_id: str | None = graph_id
    else:
        named_default_row_id = None
        # The sentinel `'default'` is not an id, so this path is the one case
        # that MUST resolve the row.
    # Default graph: rename the existing ACTIVE kind='default' display row,
    # else upsert one (namespace = the ORG graph name — never the display
    # name). The `status` filter is load-bearing: a tombstoned default row
    # beside an active one is POSSIBLE (defensively — `soft_delete_graph`
    # refuses `kind='default'`, so no supported path mints the tombstone, but
    # `20261028000001`'s guard would mint a second row if one existed), and
    # `graph_metadata`/`default_graph_id_for` read ACTIVE only — PATCHing
    # `rows[0]` blind would accept the rename (True, HTTP 200) and then never
    # show it. Two LIVE rows are not possible: `uq_graphs_org_default_active`
    # (same migration) covers `status <> 'deleted'`, and the insert arm below
    # already treats a collision as "someone else won" and PATCHes the winner.
    if named_default_row_id is None:
        rows = cp.query(
            "graphs", select=["id", "namespace"],
            filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                     ("status", "eq", "active")],
        )
        named_default_row_id = rows[0]["id"] if rows else None
    if named_default_row_id:
        cp.query(
            "graphs", method="PATCH",
            filters=[("id", "eq", named_default_row_id),
                     ("org_id", "eq", org_id)],
            json_body={"name": name},
        )
        return True
    import uuid as _uuid
    from datetime import UTC, datetime
    tro = cp.query(
        "organizations", select=["graph_name"], filters=[("id", "eq", org_id)])
    org_graph_name = tro[0].get("graph_name") if tro else None
    gid = f"g_{_uuid.uuid4().hex[:16]}"
    try:
        cp.query(
            "graphs", method="POST",
            json_body={
                "id": gid, "org_id": org_id, "name": name,
                "kind": "default", "namespace": org_graph_name,
                "status": "active", "recording": None,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
    except Exception:
        # Convergent upsert (mirror set_graph_recording): a concurrent write
        # created the kind='default' row first — re-read + PATCH the winner.
        # ⚠️ `status = 'active'` is load-bearing HERE too, for the reason stated
        # on the primary read above: a status-blind re-read adopts whichever
        # `kind='default'` row the server happens to return first, so on the
        # tombstone-beside-active shape it would PATCH the tombstone, return
        # True, and answer 200 for a rename no active-only reader will ever
        # show. Adopting nothing here is the honest outcome — the `raise`
        # surfaces the real insert error.
        rows = cp.query(
            "graphs", select=["id"],
            filters=[("org_id", "eq", org_id),
                     ("kind", "eq", "default"),
                     ("status", "eq", "active")],
        )
        if rows:
            cp.query(
                "graphs", method="PATCH",
                filters=[("id", "eq", rows[0]["id"]),
                         ("org_id", "eq", org_id)],
                json_body={"name": name},
            )
            return True
        raise
    # ⛔ THE MINT IS A CREATION DOOR, SO IT CALLS THE HOOK (#14624 review — the
    # finding carried from #14610). Reaching here means the POST above CREATED a
    # `kind='default'` graphs row; without this call that row is born UNCUT —
    # `write_live_record` is fail-soft by contract, so every record the graph
    # writes is refused `cursor_not_active` while nothing reds, and the loss only
    # surfaces at a rebuild. A rename is a plausible FIRST write for an org (the
    # default row is created on demand here), so this is a real door, not a
    # corner.
    #
    # ⛔ ONLY THE MINTING ARM. The two PATCH arms above write to a row that
    # already existed; a graph whose default row exists and lacks a cursor row is
    # `backfill`/`sweep`'s population, deliberately OUTSIDE the hook's scope
    # (`docs/plans/2026-11-15-issue-12894-storage-shape.md` §A8.3.13's scope
    # note), and `_provision_default_graph_record` states the same split.
    _provision_default_graph_record(org_id, gid)
    return True


_GRAPH_FLAG_COLUMNS = frozenset({"recording", "auto_inject"})


def _set_graph_flag(cp, org_id: str, graph_id: str, column: str,
                    value: bool | None) -> tuple[bool, str | None]:
    """Shared setter for tri-state boolean overrides on ``public.graphs``
    (``recording`` #2115, ``auto_inject`` #15816).

    Returns ``(updated_ok, newly_created_default_gid)`` so callers invoke the
    record-cursor creation hook directly on their own creation door (#14582).
    """
    if column not in _GRAPH_FLAG_COLUMNS:
        raise ValueError(f"unsupported graph flag column {column!r}")
    if graph_id != "default":
        rows = cp.query(
            "graphs", select=["id"],
            filters=[("id", "eq", graph_id), ("org_id", "eq", org_id)],
        )
        if not rows:
            return False, None
        cp.query(
            "graphs", method="PATCH",
            filters=[("id", "eq", graph_id), ("org_id", "eq", org_id)],
            json_body={column: value},
        )
        return True, None
    rows = cp.query(
        "graphs", select=["id"],
        filters=[("org_id", "eq", org_id), ("kind", "eq", "default"),
                 ("status", "eq", "active")],
    )
    if value is None and not rows:
        return True, None
    if rows:
        gid = rows[0]["id"]
        cp.query(
            "graphs", method="PATCH",
            filters=[("id", "eq", gid), ("org_id", "eq", org_id)],
            json_body={column: value},
        )
        return True, None
    import uuid as _uuid
    gid = f"g_{_uuid.uuid4().hex[:16]}"
    tro = cp.query(
        "organizations", select=["graph_name"], filters=[("id", "eq", org_id)])
    org_graph_name = tro[0].get("graph_name") if tro else None
    try:
        cp.query(
            "graphs", method="POST",
            json_body={
                "id": gid, "org_id": org_id, "name": "default",
                "kind": "default", "namespace": org_graph_name,
                "status": "active", column: value,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
    except Exception:
        rows = cp.query(
            "graphs", select=["id"],
            filters=[("org_id", "eq", org_id),
                     ("kind", "eq", "default"),
                     ("status", "eq", "active")],
        )
        if rows:
            cp.query(
                "graphs", method="PATCH",
                filters=[("id", "eq", rows[0]["id"]),
                         ("org_id", "eq", org_id)],
                json_body={column: value},
            )
            return True, None
        raise
    return True, gid


def set_graph_recording(cp, org_id: str, graph_id: str,
                        value: bool | None) -> bool:
    """C6 #2115: set the session_recording override on a graphs row."""
    ok, created_gid = _set_graph_flag(cp, org_id, graph_id, "recording", value)
    if created_gid:
        _provision_default_graph_record(org_id, created_gid)
    return ok


def set_graph_auto_inject(cp, org_id: str, graph_id: str,
                          value: bool | None) -> bool:
    """#15816: set the per-graph automatic memory injection override (None =
    inherit Organization setting)."""
    ok, created_gid = _set_graph_flag(cp, org_id, graph_id, "auto_inject", value)
    if created_gid:
        _provision_default_graph_record(org_id, created_gid)
    return ok


#: #10180 — the atomic default-graph move is a plpgsql FUNCTION, not a table
#: write, so the refusal codes RAISE inside it come back as an RPC error whose
#: body carries the message (`rpc` keeps it, see its docstring). The endpoint
#: maps them to its own statuses; every entry here names the remedy the caller
#: must take, never a bare 500.
_PROMOTE_DEFAULT_ERROR_CODES: dict[str, tuple[int, str]] = {
    "promote_default_graph: graph not found": (404, "GRAPH_NOT_FOUND"),
    "promote_default_graph: graph is in the trash": (409, "GRAPH_IN_TRASH"),
    "promote_default_graph: graph is not active": (409, "GRAPH_NOT_ACTIVE"),
    "promote_default_graph: unknown organization": (404, "UNKNOWN_ORG"),
    # The function's own POST-CONDITION ("exactly one active default, and it is
    # the target") firing: a concurrent writer won a race the row locks did not
    # cover. Nothing was written — the whole transaction rolled back — so this
    # is a RETRYABLE conflict, not a 500 and not a caller mistake. #10452 review
    # P2: the function's `EXCEPTION WHEN unique_violation` arm re-raises under
    # THIS SAME text, because losing `uq_graphs_org_default_active` to a racing
    # mint (the no-live-default window the demote cannot cover) is the same
    # state reached the other way — and a bare 23505 had no arm here at all, so
    # it surfaced as a 500 for a race that is safe to retry.
    "promote_default_graph: the default did not move": (409, "PROMOTE_CONFLICT"),
    # #10180 review round 8, P1: the target's namespace is not one the org-wide
    # lanes can FOLLOW, so promoting it would succeed and then route every
    # resolver back to the graph this transaction demotes. Not retryable as-is:
    # the caller must pick a graph whose namespace derives from this org
    # (`org_{org_id}_{gid}`, or the pre-#3543 `team_{org_id}_{gid}`).
    "promote_default_graph: the target namespace is not one the org-wide "
    "lanes can follow": (409, "GRAPH_NAMESPACE_UNFOLLOWABLE"),
    # #10180 review round 8, P2: the IDEMPOTENT arm is asked for a repair while
    # the org already holds two ACTIVE defaults. That arm returns before the
    # demote, so it cannot converge the drift — and neither can promoting either
    # drifted row (both take that same arm, i.e. the same 409; round 10 caught
    # this map advising exactly that). The converging route is a promotion of a
    # graph that is NOT currently a default (demote-then-promote converges the
    # drift), or tombstoning all but the intended row.
    "promote_default_graph: the org already holds more than one active "
    "default": (409, "GRAPH_DEFAULT_DRIFT"),
}


class PromoteDefaultGraphError(RuntimeError):
    """A refused default-graph move (#10180), carrying the remedy.

    Raised ONLY for the refusals the SQL function names — unknown/foreign
    graph, a tombstoned graph, a non-active status, an unknown org, an
    unfollowable target namespace, and an org already holding two active
    defaults. Anything else (transport, an unexpected Postgres error)
    propagates as the plain ``RuntimeError`` the ``rpc`` seam raises, so a
    genuine outage is never dressed up as a caller mistake.

    The 409s are the four states the caller (or an operator) must resolve: the
    post-condition's race (``PROMOTE_CONFLICT``, retryable), a target namespace
    no org-wide resolver can follow (``GRAPH_NAMESPACE_UNFOLLOWABLE`` — pick a
    graph whose namespace derives from this org), an org that already holds two
    active defaults when the idempotent arm was asked for a repair
    (``GRAPH_DEFAULT_DRIFT`` — promoting either drifted row is refused by the
    SAME arm, so the converging call is a promotion of a graph that is not
    currently a default, or tombstoning all but the intended row), and the
    trash/non-active refusals above.
    """

    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def per_graph_namespace_prefixes(org_id: str) -> tuple[str, ...]:
    """The prefixes a PER-GRAPH namespace of ``org_id`` may carry (#10180).

    TWO spellings, because the data has two: ``insert_graph``/
    ``_provision_graph`` mint ``org_{org_id}_{gid}``, and namespaces written
    before the #3543 tenancy rename still carry ``team_{org_id}_{gid}`` — no data
    migration rewrites them (``backup_sweep._purge`` accepts both for exactly
    that reason: the value derives from THIS org and THIS graph id whichever
    spelling minted it).

    ⛔ ONE list, two consumers that must not drift: `moved_default_namespace`
    below (which opens the graph) and `promote_default_graph`'s SQL, which
    REFUSES a target whose namespace is none of these — otherwise the verb could
    mint an ``organizations.graph_name`` its own resolvers cannot follow, and
    every org-wide lane would silently fall back to the graph the promotion just
    DEMOTED. The SQL cannot call this function, so the pair is pinned by
    `tests/test_10180_promote_default_graph.py`, in BOTH directions.

    ⚠️ The BARE org-level spellings are NOT in this list and that asymmetry is
    deliberate, not an omission: `moved_default_namespace` answers ``None`` for
    ``org_{org_id}`` (the historical open already resolves it, so no flip is
    needed) and for ``team_{org_id}`` (a flip would re-home a legacy org's data
    access without a promotion — the #2023 pin). A promotion target must be a
    name a resolver actually OPENS, which is why the SQL accepts the bare
    ``org_{org_id}`` and refuses the bare ``team_{org_id}``.
    """
    return (f"org_{org_id}_", f"team_{org_id}_")


def moved_default_namespace(org_id: str | None,
                            namespace: str | None) -> str | None:
    """The namespace an ORG-WIDE open must use when the default graph has MOVED
    (#10180), or ``None`` for every organization whose default never moved.

    ONE decision, shared by every resolver that opens "the org's default graph"
    — REST (``hosted_api._data_sdk`` / ``_org_sdk``), MCP
    (``mcp_auth._get_org_sdk``) and the quota counter. It is pure (no I/O) and
    the ``None`` is the whole safety property: the caller then takes the
    HISTORICAL open (``namespace=org_id`` → ``org_{org_id}``) exactly as before,
    so this moves no existing organization's data access.

    The test is a fact about the DATA, not a rule about the deployment:

    * hosted only — the self-host registry lane has no ``public.graphs`` row to
      move (the promote verb refuses there), so its ``graph_name`` is a name
      about a different mapping and must never open its default graph;
    * the value must have the SHAPE of a per-graph namespace of THIS org, i.e.
      one of the prefixes in `per_graph_namespace_prefixes` — ``org_{org_id}_``
      (what ``insert_graph`` / ``_provision_graph`` mint) or the pre-#3543
      ``team_{org_id}_`` that is still stored for older graphs. Both are values
      only a promotion puts in ``organizations.graph_name``; the untouched
      ``org_{org_id}``, the pre-#3543 org-level ``team_{org_id}`` and the
      registry's ``org_{name}`` (``sdk.org_create``, #2023) all fail the test and
      keep the historical open — the exact regression #2023's pin in
      ``_data_sdk`` exists to prevent.

    ⛔ WHY THE LEGACY ``team_`` PREFIX IS ACCEPTED (review round 8, P1): the
    target of a promotion is any active graph of the org, and the oldest orgs —
    the ones most likely to have outgrown their first graph — own graphs whose
    ``namespaces`` were minted before #3543. A gate that knew only ``org_``
    would make ``POST /v1/graphs/{id}/promote`` SUCCEED on such a graph (the row
    moves, the org pointer moves) while every resolver kept the historical open
    onto the graph it had just demoted: records filed under the promoted graph,
    nodes written to the demoted one, silent. Accepting the legacy spelling is
    what makes those graphs promotable; `promote_default_graph` refuses any
    OTHER shape, so the two halves cannot disagree.

    ⚠️ **Precisely: a PREFIX test, and its one residual.** The suffix is not
    checked against this org's ``public.graphs`` ids (that would cost a read on
    the capture path for every request), so nothing here PROVES "only a
    promotion can produce this value" — what makes it true is that
    ``organizations.graph_name`` has no other writer that can land a per-graph
    namespace: provisioning writes ``org_{org_id}``, and the only other UPDATE
    path is ``provision_team``'s ``ON CONFLICT (id) DO UPDATE``
    (``20260915000001``), which re-writes the value provisioning would write
    anyway (so re-provisioning an org would REVERT a promotion — an operator
    hazard, not a live path: the checkout replay short-circuits on
    ``org_by_id``). The residual that remains conceivable is the pre-#1903
    shape: a row whose stored ``graph_name`` is ``org_{name}`` and whose name
    happens to begin ``{org_id}_`` would be indistinguishable from a promotion.
    Org ids are 26-char hex, so that is a hypothetical, not a live shape — and
    pinning the equality properly is #10361, filed from the same measurement.
    """
    if not org_id or not isinstance(namespace, str) or not namespace:
        return None
    if not is_supabase_enabled():
        return None
    if not namespace.startswith(per_graph_namespace_prefixes(org_id)):
        return None
    return namespace


def promote_default_graph(cp, org_id: str, graph_id: str) -> dict:
    """Atomically move the org's `kind='default'` row to ``graph_id`` (#10180).

    ONE call, ONE transaction: `public.promote_default_graph`
    (``supabase/migrations/20261102000001_graphs_promote_default.sql``)
    serializes on the organization row, then demotes the current live default
    and promotes the target — so no other session can ever observe two
    defaults or zero. The one-live-default INVARIANT is not re-implemented
    here: it is the partial unique index ``uq_graphs_org_default_active``
    (``20261028000001``), which this move is careful never to violate.

    ⚠️ It also moves ``organizations.graph_name`` to the target row's
    namespace. That is not incidental: the default graph's data-plane key IS
    the org namespace, and every reader derives the default from that column
    (``graph_metadata`` → GET /v1/graphs + the per-graph backup sweep, and the
    ``graph_namespace`` carried on every resolved credential). Leaving it
    behind would publish the default with the OLD namespace while naming the
    NEW row — the graph and the record would disagree about where a capture
    went. The demoted row keeps its own namespace, so no data moves and the
    old graph stays addressable as a custom graph.

    Returns the function's jsonb payload as a dict:
    ``{ok, already_default, graph_id, name, namespace,
    previous_default_graph_id, previous_namespace}``.

    Refusals raise :class:`PromoteDefaultGraphError` (see
    ``_PROMOTE_DEFAULT_ERROR_CODES``); an outage or an unmodelled SQL error
    raises ``RuntimeError`` from the ``rpc`` seam.
    """
    try:
        payload = cp.rpc(
            "promote_default_graph",
            {"p_org_id": org_id, "p_graph_id": graph_id},
            representation=True,
        )
    except RuntimeError as e:
        msg = str(e)
        for code, (status, detail_code) in _PROMOTE_DEFAULT_ERROR_CODES.items():
            if code in msg:
                raise PromoteDefaultGraphError(
                    msg, status=status, code=detail_code) from e
        _logger.warning("promote_default_graph RPC failed (%s) — fail-closed", e)
        raise
    # PostgREST returns a scalar-returning function's value as the bare JSON
    # body, but a client double (and some proxies) wrap it in a one-element
    # list. Normalize BOTH rather than reading a shape and calling the other
    # one an outage — a silent `{}` here would report a promotion that never
    # happened.
    if isinstance(payload, list) and len(payload) == 1:
        payload = payload[0]
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError(
            f"promote_default_graph returned an unusable payload: {payload!r}")
    return payload


def count_graph_keys(cp, org_id: str, graph_id: str) -> int:
    """Active (non-revoked) api_keys bound to a graph — the key_count
    source for GET /v1/graphs (surface 5).

    #2306 (revised #17295): called with a graph's real ``g_<hex>`` id
    (``stable_id || graph_id``), including a ``kind='default'`` row. A key
    bound by real id to the default graph counts on that row; org-wide rows
    (graph_id NULL) are never counted here; the literal sentinel ``"default"``
    matches no real row and stays 0. #2481: revoked tombstones are excluded —
    they never consume the org's max_api_keys budget."""
    rows = cp.query(
        "api_keys", select=["id"],
        filters=[("graph_id", "eq", graph_id), ("org_id", "eq", org_id),
                 ("revoked_at", "is", None)],
    )
    return len(rows)


def graph_key_ids(cp, org_id: str, graph_id: str) -> list[str]:
    """All api_keys ids bound to a graph (revoked or not) — the delete
    cascade source (every key dies with the graph, E2E-8)."""
    rows = cp.query(
        "api_keys", select=["id"],
        filters=[("graph_id", "eq", graph_id), ("org_id", "eq", org_id)],
    )
    return [r["id"] for r in rows]


# ── Stripe webhook billing state (plan Task 10 — #771 review P1) ───────────
#
# The Stripe webhook (_webhook_apply_event) writes billing state on the
# control plane. Registry mode: Org node SETs. Supabase mode: PATCH the
# orgs row (0012 added subscription_status / customer_email / grace_until /
# current_period_end next to 0006's tier / stripe_customer_id /
# subscription_id). Without this branch the webhook would silently lose
# billing state post-registry-delete — or recreate the registry graph via
# an unguarded write (FalkorDB GRAPH.QUERY auto-creates missing graphs).


def org_id_for_stripe_customer(cp, customer_id: str) -> str | None:
    """Org id whose teams.stripe_customer_id matches (subscription events).

    Registry twin: MATCH (t:Team {stripe_customer_id:$cid}) RETURN t.id.
    None when no org is bound to the customer (webhook acks 200 "no org
    binding" — Stripe stops retrying).
    """
    rows = cp.query(
        "organizations", select=["id"], filters=[("stripe_customer_id", "eq", customer_id)]
    )
    return rows[0]["id"] if rows else None


def org_billing_state(cp, org_id: str) -> dict:
    """Billing-identity columns for one org (checkout guard + portal read).

    The FORWARD twin of :func:`org_id_for_stripe_customer` (the reverse
    webhook lookup). Supabase mode only: the registry lane keeps its
    ``Team``-node read inline in ``hosted_api`` (selfhost). ``{}`` when the
    org row is absent.

    ``stripe_customer_id`` is a 0006 base column; ``subscription_status`` /
    ``customer_email`` are the 0012 additive tier, read through the #1096
    fail-soft ladder so a pre-0012 schema degrades THESE READS to None instead
    of failing the portal. (The checkout WRITE stays fail-closed: on a first
    bind ``update_org_billing`` still PATCHes 0012 columns, so a pre-0012
    deployment cannot complete a checkout — deploy drift, not a normal path.)

    Used by the two billing routes that must agree on WHERE the
    ``stripe_customer_id`` mirror lives (#4640): the checkout sync-persist and
    the portal read. A registry-graph read here would miss the authoritative
    row the webhook wrote post-#669.

    ``subscription_id`` (0006 base) was added for ``billing.reconcile_org``
    (#4726), which reads the SAME identifiers the mirror writes — it must not
    construct a registry-namespaced SDK in Supabase mode (the #878
    resurrection vector).
    """
    row = _orgs_row_fail_soft(
        cp, org_id,
        select=["stripe_customer_id", "subscription_id",
                "subscription_status", "customer_email"],
        additive_tiers=[_ORG_ADDITIVE_BILLING_TIER],
    )
    return row or {}


def update_org_billing(cp, org_id: str, updates: dict) -> None:
    """PATCH billing state on the orgs row (the Supabase twin of every
    registry billing write — the webhook's ``_set``, the checkout customer
    binding, ``apply_limits``, and ``billing.mirror_subscription``).

    ``updates`` is a subset of {tier, stripe_customer_id, subscription_id,
    subscription_status, customer_email, grace_until, current_period_end,
    current_period_start} — only columns that exist on orgs (0006 + 0012 +
    20260918000001) are written. Raises on failure (fail-closed): a dropped
    billing write must surface, not silently lose an upgrade/downgrade/cancel.
    That includes a PATCH that matches NO row: PostgREST answers a
    ``return=minimal`` PATCH with an empty body whether it updated one row or
    zero, so this seam requests ``return=representation`` and raises on ``[]``
    — an absent/renamed org (or a row deleted under it) must not read as a
    successful write (#4726 F2).

    ``current_period_start`` (#3825) is the METER WINDOW ANCHOR, and its
    omission here is SILENT: the ``if k in allowed`` filter below drops the key
    and the PATCH still succeeds, leaving the column NULL — which the meter
    resolver then treats as an unresolvable anchor for a subscription org. Any
    webhook write of a new billing period column MUST be added to ``allowed``
    in the same change.
    """
    allowed = {"tier", "stripe_customer_id", "subscription_id",
               "subscription_status", "customer_email", "grace_until",
               "current_period_end", "current_period_start",
               # quota columns (0006) — apply_limits' Supabase branch writes
               # them; dropping them here would silently keep upgrades at
               # free-tier caps (re-review P1, PR #878)
               "max_users", "max_graphs", "ops_allowance", "graph_size_cap"}
    body = {k: v for k, v in updates.items() if k in allowed}
    if not body:
        return
    # #4216: Stripe delivers the period bounds as Unix EPOCH INTS. These
    # columns are ``timestamptz``, whose input function rejects a bare JSON
    # number (PostgREST populates the record and Postgres raises
    # ``date/time field value out of range: "1756348800"``) — verified against
    # PGlite. The REGISTRY twin stores the int verbatim because
    # ``metering._anchor_instant`` accepts both shapes, but the control plane
    # can only bind an ISO-8601 instant. Normalising HERE — the one seam every
    # Supabase-lane billing write passes through (checkout, the webhook's
    # ``_set``/``apply_limits``, and ``billing.mirror_subscription``) — fixes
    # every writer at once without changing what the callers pass. (The
    # registry twin does NOT use this seam: it writes the ``:Team`` node
    # directly and ``_anchor_instant`` reads its epoch ints.)
    for _col in ("current_period_start", "current_period_end"):
        _v = body.get(_col)
        if isinstance(_v, (int, float)) and not isinstance(_v, bool):
            body[_col] = datetime.fromtimestamp(float(_v), tz=UTC).isoformat()
    # ``select`` is what makes PostgREST return the updated rows
    # (``Prefer: return=representation``) instead of an empty 204 — the only
    # way a 0-row PATCH is distinguishable from a real write (see docstring).
    rows = cp.query(
        "organizations",
        select=["id"],
        method="PATCH",
        filters=[("id", "eq", org_id)],
        json_body=body,
    )
    if not rows:
        raise RuntimeError(
            f"update_org_billing: no organizations row matched id="
            f"{org_id!r} — the billing write was dropped (fail-closed)")


def webhook_event_marker(cp, event_id: str, etype: str) -> bool:
    """First-seen marker for a Stripe webhook event (Supabase twin of the
    registry WebhookEvent node — #771 re-review P1).

    Returns True when the event is NEW (marker created now), False when it
    was already seen. The apply itself is idempotent (replays converge);
    only side-effects (notify/audit/analytics) are gated on first-seen.
    """
    rows = cp.query(
        "webhook_events",
        select=["event_id"],
        filters=[("event_id", "eq", event_id)],
    )
    if rows:
        return False
    from datetime import datetime, timezone
    cp.query(
        "webhook_events",
        method="POST",
        json_body={
            "event_id": event_id,
            "first_seen": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
            "type": etype,
        },
    )
    return True


def org_tier(cp, org_id: str) -> str | None:
    """Current tier from the orgs row (webhook analytics twin of the
    registry tier read). #1082 PR2: derives the anon ceiling — an
    unclaimed zero-email org resolves to ``anon`` until claimed."""
    rows = cp.query("organizations", select=["tier"], filters=[("id", "eq", org_id)])
    if not rows:
        return None
    from tortoise.quota import derived_tier
    return derived_tier({"tier": rows[0].get("tier"), "id": org_id})


# ── Write-op metering (post-#669 flip fix — #669) ───────────────────────────
#
# Metering previously stored MeteringRecord nodes in the registry graph —
# post-flip that RECREATES the deleted registry on every /v1/team call and
# every write-op increment. Supabase mode stores rows in metering_records
# (0014): PK (org_id, period_start), service-role RLS.
#
# #3825: the row's identity is the START of a half-open metering window
# ``[period_start, period_end)`` — the subscription's billing period (D10),
# or the calendar month in UTC when the org has no subscription (D13). The
# month string ``period`` is still written but is a DERIVED label; filtering
# on it would be the month-granularity defect this issue removes.


def org_metering_anchor(cp, org_id: str) -> dict:
    """The org's billing anchor (#3825 / D10): ``subscription_id`` plus the
    subscription's period start/end.

    Returns ``{}`` when the org row does not exist — an unknown org has no
    subscription, so metering falls back to the D13 calendar month in UTC.
    A row that EXISTS but has not been populated by the webhook returns
    ``None`` values; ``metering._current_period`` distinguishes the two and
    RAISES for a subscription org whose period is unusable, because the
    alternative is silently metering a paying org on a month bucket. That
    raise is a SIGNAL, not enforcement (#3981): the write paths absorb it and
    alert the operator, and the pre-spend admission gate absorbs it too
    (``cohort_cost.report_unenforceable_cap``).

    ``current_period_start`` ships in migration 20260918000001. On a lane
    where the migration has NOT been applied this read 400s and NO window
    resolves for any org — a hard deploy-order dependency, not a silent
    degradation: the metering drop and the unenforceable cap are both alerted
    (``metering.report_unmetered_increment`` / #3981).
    """
    fields = ["subscription_id", "current_period_start",
              "current_period_end"]
    cached = _memo_org_row_get(cp, org_id, fields)
    if cached is not None:
        return cached
    if _ORG_ROW_MEMO.get() is not None:
        full = _memo_load_full_org_row(cp, org_id)
        return {} if full is None else {f: full.get(f) for f in fields}
    rows = cp.query(
        "organizations",
        select=fields,
        filters=[("id", "eq", org_id)],
    )
    if not rows:
        return {}
    row = rows[0]
    _memo_org_row_put(cp, org_id, row)
    return {
        "subscription_id": row.get("subscription_id"),
        "current_period_start": row.get("current_period_start"),
        "current_period_end": row.get("current_period_end"),
    }


def metering_get(cp, org_id: str, period_start: str) -> int:
    """Write-ops used by an org in the window STARTING at *period_start*
    (0 when absent).

    #3825: the ledger key is ``(org_id, period_start)`` — the window start,
    not a month label. Equality on the start is exact: one org has at most one
    row per start, and a renewal mints a new start, so the prior row is never
    overwritten. Filtering on ``period`` (the derived label) is NOT equivalent
    — two billing periods of one org can share a month label.
    """
    rows = cp.query(
        "metering_records",
        select=["write_ops"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    return int(rows[0]["write_ops"]) if rows else 0


def metering_get_write_op_counters(cp, org_id: str, period_start: str) -> dict:
    """BOTH write-op counters for an org's window STARTING at *period_start*
    — the supabase-mode READ path for ``metering.get_write_op_yield`` (#4495).

    Returns ``{write_ops, nodes_written}``, ZEROS when the row is absent (the
    MERGE/RPC only creates the record on the first write). A plain single-row
    PRIMARY-KEY read, deliberately mirroring ``metering_get_usage`` and
    ``metering_get_embed_usage`` rather than adding a SQL function.

    ``nodes_written`` has been incremented atomically beside ``write_ops``
    since ``supabase/migrations/20260813000002_metering_nodes_written.sql`` and is the
    net-new NON-EPISODIC node yield of the billed ops (epic #909 §4.4/W-4).
    It was recorded for the value-first commit cost driver and never READ for
    the stock/flow relationship; #4495 is the reader. Read-only: nothing here
    prices, caps or bills.

    #3825: keyed on ``period_start``, not the derived month label.
    """
    rows = cp.query(
        "metering_records",
        select=["write_ops", "nodes_written"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    if not rows:
        return {"write_ops": 0, "nodes_written": 0}
    return {
        "write_ops": int(rows[0].get("write_ops") or 0),
        "nodes_written": int(rows[0].get("nodes_written") or 0),
    }


def metering_increment(cp, org_id: str, period_start: str, period_end: str,
                      n: int = 1, nodes_written: int = 0) -> int:
    """Increment the org's write-op counter for the window
    ``[period_start, period_end)``; returns the new count. ATOMIC (review P2,
    PR #911): delegates to the ``metering_increment`` SQL RPC — write_ops =
    write_ops + n under Postgres row locking — so concurrent increments can
    never undercount (a GET-then-PATCH would lose updates). Best-effort by
    contract (metering failures never block a write): the caller swallows
    exceptions.

    nodes_written: net-new non-episodic nodes for the window (the value-first
    commit cost driver, epic #909 §4.4/W-4 — 0 on hold commits). The RPC
    increments both columns atomically under the same row lock.

    #925: the read-back is the only best-effort step. The RPC call itself
    still raises when it fails — though if the response is lost the write
    may still have committed, so callers treat a raise as best-effort (as
    before). If the RPC succeeded but the read-back fails (network blip),
    the stored counter is already correct server-side — only the current
    total is unknown — so return the known delta *n* instead of raising
    (the returned total is then approximate; a raising read-back would
    make record_write_ops return None and a caller retry would
    double-count).
    """
    cp.rpc(
        "metering_increment",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_n": n,
         "p_nodes_written": nodes_written},
    )
    # PostgREST does not echo SECURITY DEFINER RPC results with
    # return=minimal — read back the atomic new value. The RPC above already
    # committed; if this read-back fails, fall back to the known delta (#925).
    try:
        return metering_get(cp, org_id, period_start)
    except Exception:
        _logger.warning(
            "metering read-back failed after committed increment "
            "(non-fatal): team=%s period_start=%s n=%s",
            org_id, period_start, n,
        )
        return n


def metering_get_usage(cp, org_id: str, period_start: str) -> dict:
    """Ask usage for an org's window STARTING at *period_start* (#1987 Task
    6) — the supabase-mode READ path for ``get_ask_usage``. Returns the
    ask_* columns as a dict (all ZEROS when the row is absent — the MERGE
    only creates the record on the first write). Deliberately SEPARATE from
    ``metering_get`` (which stays int-returning write_ops — its int
    consumers: metering.py arithmetic, the metering_increment read-back, and
    test_supabase_control.py == 0/3 must not break).

    #3825: keyed on ``period_start``, not the derived month label.
    """
    rows = cp.query(
        "metering_records",
        select=["ask_calls", "ask_tokens_in", "ask_tokens_out",
                "ask_cost_usd"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    if not rows:
        return {"ask_calls": 0, "ask_tokens_in": 0, "ask_tokens_out": 0,
                "ask_cost_usd": 0.0}
    row = rows[0]
    return {
        "ask_calls": int(row.get("ask_calls") or 0),
        "ask_tokens_in": int(row.get("ask_tokens_in") or 0),
        "ask_tokens_out": int(row.get("ask_tokens_out") or 0),
        "ask_cost_usd": float(row.get("ask_cost_usd") or 0.0),
    }


def metering_get_capture_usage(cp, org_id: str, period_start: str | None) -> dict:
    """Capture (extractor) usage for an org's window starting at
    *period_start* (None for lifetime) — the supabase-mode READ path for
    ``metering.get_capture_usage`` (#4051, #5331).

    Returns the ``capture_*`` columns plus the PRESENCE fact, on ONE name:

    ``{measured, unmeasured_reason, capture_calls, capture_tokens_in,
    capture_tokens_out, capture_cost_usd}``

    ⚠️ ``measured``/``unmeasured_reason`` are load-bearing and are why this
    reader cannot simply return zeros for an absent row. #5045 records a capture
    whose extraction reported no provider usage as ZERO tokens, and that zero IS
    a reading; an absent row is not ("nobody has captured yet"). An allowance
    gate must tell them apart — a flattened zero makes every tenant look like it
    spent nothing, so the cap is present and vacuous (#4493's class) — while
    ``metering_get_usage`` (the ask lane) deliberately does flatten, because it
    has no gate reading it. ``unmeasured_reason`` is ``"absent"`` here and only
    here: a store FAULT propagates to ``metering.get_capture_usage``'s own
    ``read_error`` arm rather than being reported as an absence.

    ``capture_cost_usd`` is #4051's column and stays in the contract: landed
    tests assert this exact dict, and the spend ceiling reads that column.

    #3825: keyed on ``period_start``, not the derived month label.
    """
    columns = ["capture_calls", "capture_tokens_in", "capture_tokens_out",
               "capture_cost_usd"]
    if period_start is None:
        # Starter tokens never renew. A truncated page would silently grant
        # more capacity. Each period_start is unique within one org.
        rows, complete = cp.query_all(
            "metering_records", select=[*columns, "period_start"],
            filters=[("org_id", "eq", org_id)], cursor="period_start")
        if not complete:
            raise RuntimeError("Incomplete capture ledger")
    else:
        rows = cp.query(
            "metering_records", select=columns,
            filters=[("org_id", "eq", org_id), ("period_start", "eq", period_start)],
        )
    if not rows:
        # A successful read that returns NO row is an ABSENCE, not a zero
        # reading: the MERGE only creates the record on the first write.
        return {"measured": False, "unmeasured_reason": "absent",
                "capture_calls": 0, "capture_tokens_in": 0,
                "capture_tokens_out": 0, "capture_cost_usd": 0.0}
    # Both counters are NOT NULL bigint. Validate before summing so a
    # malformed row cannot disappear into a valid-looking lifetime total.
    for row in rows:
        for column in ("capture_tokens_in", "capture_tokens_out"):
            if type(row[column]) is not int or row[column] < 0:
                raise ValueError("Unreadable capture token counter")
    return {
        "measured": True,
        "unmeasured_reason": None,
        "capture_calls": sum(int(row.get("capture_calls") or 0) for row in rows),
        "capture_tokens_in": sum(row["capture_tokens_in"] for row in rows),
        "capture_tokens_out": sum(row["capture_tokens_out"] for row in rows),
        "capture_cost_usd": sum(float(row.get("capture_cost_usd") or 0.0) for row in rows),
    }


def metering_increment_ask(cp, org_id: str, period_start: str,
                           period_end: str, *, calls: int = 1,
                           tokens_in: int = 0, tokens_out: int = 0,
                           cost_usd: float = 0.0) -> None:
    """Increment the org's ask-usage counters for the window
    ``[period_start, period_end)`` (#1987 Task 6) via the
    ``metering_increment_ask`` SQL RPC (20260918000001 re-issues it) — the
    ask-side mirror of ``metering_increment`` (atomic under Postgres row
    locking; best-effort by contract — the caller swallows exceptions).

    #3825: the window, not a month label, is the row key.
    """
    cp.rpc(
        "metering_increment_ask",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_calls": calls,
         "p_tokens_in": tokens_in, "p_tokens_out": tokens_out,
         "p_cost_usd": cost_usd},
    )


def metering_increment_capture_cost(cp, org_id: str, period_start: str,
                                    period_end: str, *,
                                    calls: int = 0,
                                    tokens_in: int = 0,
                                    tokens_out: int = 0,
                                    cost_usd: float = 0.0) -> None:
    """Increment the org's MEASURED capture-extraction cost and TOKEN WORKLOAD
    for the window ``[period_start, period_end)`` (#3665, #5045) via the
    ``metering_increment_capture_cost`` SQL RPC (20260926000001 re-issues it)
    — the capture-side mirror of ``metering_increment_ask`` (atomic under
    Postgres row locking; best-effort by contract — the caller swallows
    exceptions).

    ``tokens_in``/``tokens_out`` are the extraction LLM token counts the
    caller ALREADY measured (``hosted_api._capture_cost_props`` reads them
    from ``meta["stats"]["llm"]``) — they are WORKLOAD, never price, and are
    never read by any spend cap (#5045).

    #3825/#5045: the window, not a month label, is the row key. NOTE the RPC
    is DROPPED and recreated (20260918000001, then 20260926000001) rather than
    replaced in place: a new argument list would otherwise be an OVERLOAD,
    leaving the old signature callable — the silent second path #3825 removes.
    """
    cp.rpc(
        "metering_increment_capture_cost",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_calls": calls,
         "p_tokens_in": tokens_in, "p_tokens_out": tokens_out,
         "p_cost_usd": cost_usd},
    )


def metering_get_embed_usage(cp, org_id: str, period_start: str) -> dict:
    """Embedding-encode WORKLOAD for an org's window STARTING at
    *period_start* (#4488) — the supabase-mode READ path for
    ``get_embedding_usage``. Returns the ``embed_*`` columns as a dict (ZEROS
    and a ``None`` identity when the row is absent — the MERGE only creates the
    record on the first write).

    A plain table READ, deliberately mirroring ``metering_get_usage`` rather
    than adding a SQL function: this is one row per (org, period) read by its
    PRIMARY KEY, so there is no row LIST for PostgREST's ``db-max-rows`` cap to
    truncate (the truncation mode ``metering_cohort_spend`` exists to design
    out applies to COHORT aggregates, not to a single-row PK read).

    #3825: keyed on ``period_start``, not the derived month label.
    """
    zeros = {"embed_calls": 0, "embed_texts": 0, "embed_chars": 0,
             "embed_wall_ms": 0.0, "embed_skipped": 0,
             "embed_model": None, "embed_revision": None,
             "embed_identity_mixed": False}
    rows = cp.query(
        "metering_records",
        select=["embed_calls", "embed_texts", "embed_chars", "embed_wall_ms",
                "embed_skipped", "embed_model", "embed_revision",
                "embed_identity_mixed"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    if not rows:
        return zeros
    row = rows[0]
    return {
        "embed_calls": int(row.get("embed_calls") or 0),
        "embed_texts": int(row.get("embed_texts") or 0),
        "embed_chars": int(row.get("embed_chars") or 0),
        "embed_wall_ms": float(row.get("embed_wall_ms") or 0.0),
        "embed_skipped": int(row.get("embed_skipped") or 0),
        "embed_model": row.get("embed_model"),
        "embed_revision": row.get("embed_revision"),
        "embed_identity_mixed": bool(row.get("embed_identity_mixed")),
    }


def metering_increment_embedding(cp, org_id: str, period_start: str,
                                 period_end: str, *, calls: int = 0,
                                 texts: int = 0, chars: int = 0,
                                 wall_ms: float = 0.0, skipped: int = 0,
                                 model: str | None = None,
                                 revision: str | None = None,
                                 identity_mixed: bool = False) -> None:
    """Increment the org's embedding-encode WORKLOAD for the window
    ``[period_start, period_end)`` (#4488) via the
    ``metering_increment_embedding`` SQL RPC — the embed-side mirror of
    ``metering_increment_capture_cost`` (atomic under Postgres row locking;
    best-effort by contract — the caller swallows exceptions).

    ``p_identity_mixed`` carries an IN-TALLY swap (two different encoders inside
    one work unit); a swap ACROSS windows is derived server-side from the stored
    identity, which is why the flag is sticky there too.

    #3825: the window, not a month label, is the row key. NOTE the RPC is
    DROPPED and recreated by its migration rather than replaced in place: a new
    argument list would otherwise be an OVERLOAD, leaving the old signature
    callable — the silent second path #3825 removes.
    """
    cp.rpc(
        "metering_increment_embedding",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_calls": calls, "p_texts": texts,
         "p_chars": chars, "p_wall_ms": wall_ms, "p_skipped": skipped,
         "p_model": model, "p_revision": revision,
         "p_identity_mixed": identity_mixed},
    )


def metering_increment_retrieval(cp, org_id: str, period_start: str,
                                 period_end: str, *, queries: int = 0,
                                 leg_runs: int = 0, leg_degraded: int = 0,
                                 wall_ms: float = 0.0, leg_fts: int = 0,
                                 leg_vector: int = 0,
                                 leg_structural: int = 0) -> None:
    """Increment the org's RETRIEVAL workload for the window
    ``[period_start, period_end)`` (#4489) via the
    ``metering_increment_retrieval`` SQL RPC — the retrieval-side mirror of
    ``metering_increment_embedding`` (atomic under Postgres row locking;
    best-effort by contract — the caller swallows exceptions).

    The per-leg counters are the RECORDED vocabulary (fts / vector /
    structural); the total ``p_leg_runs`` may exceed their sum, because a leg
    name outside the vocabulary advances the total and no per-leg column.

    #3825: the window, not a month label, is the row key. The RPC is DROPPED
    and recreated by its migration rather than replaced in place: a new
    argument list would otherwise be an OVERLOAD, leaving the old signature
    callable — the silent second path #3825 removes.
    """
    cp.rpc(
        "metering_increment_retrieval",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_queries": queries,
         "p_leg_runs": leg_runs, "p_leg_degraded": leg_degraded,
         "p_wall_ms": wall_ms, "p_leg_fts": leg_fts,
         "p_leg_vector": leg_vector,
         "p_leg_structural": leg_structural},
    )


def metering_get_retrieval_usage(cp, org_id: str, period_start: str) -> dict:
    """Retrieval workload for an org's window STARTING at *period_start*
    (#4489) — the supabase-mode READ path for ``get_retrieval_usage``. Returns
    the ``retrieval_*`` columns as a dict (all ZEROS when the row is absent —
    the ledger row is created by whichever lane writes FIRST, and a fresh org
    has none, P2-14).

    #3825: keyed on ``period_start``, not the derived month label.
    """
    rows = cp.query(
        "metering_records",
        select=["retrieval_queries", "retrieval_leg_runs",
                "retrieval_leg_degraded", "retrieval_wall_ms",
                "retrieval_leg_fts", "retrieval_leg_vector",
                "retrieval_leg_structural"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    if not rows:
        return {"retrieval_queries": 0, "retrieval_leg_runs": 0,
                "retrieval_leg_degraded": 0, "retrieval_wall_ms": 0.0,
                "retrieval_leg_fts": 0, "retrieval_leg_vector": 0,
                "retrieval_leg_structural": 0}
    row = rows[0]
    return {
        "retrieval_queries": int(row.get("retrieval_queries") or 0),
        "retrieval_leg_runs": int(row.get("retrieval_leg_runs") or 0),
        "retrieval_leg_degraded": int(
            row.get("retrieval_leg_degraded") or 0),
        "retrieval_wall_ms": float(row.get("retrieval_wall_ms") or 0.0),
        "retrieval_leg_fts": int(row.get("retrieval_leg_fts") or 0),
        "retrieval_leg_vector": int(row.get("retrieval_leg_vector") or 0),
        "retrieval_leg_structural": int(
            row.get("retrieval_leg_structural") or 0),
    }


def metering_set_graph_storage(cp, org_id: str, period_start: str,
                               period_end: str, *, total_mb: float,
                               indices_mb: float | None = None,
                               samples: int = 100, repeats: int = 1,
                               min_mb: float | None = None,
                               max_mb: float | None = None,
                               spread_mb: float = 0.0,
                               measured_at: str | None = None) -> None:
    """SET the org's graph-storage GAUGE for the window
    ``[period_start, period_end)`` (#5331) via the ``metering_set_graph_storage``
    SQL RPC.

    A GAUGE, not an increment: the latest reading in the window wins. Callers
    are best-effort by contract — ``metering.record_graph_storage_reading``
    absorbs a failure and the request is served.

    ``indices_mb`` is the index share of the total and ``min_mb``/``max_mb``/
    ``spread_mb`` are the observed range across the reading's repeats, so the
    figure's own precision (or lack of it) is stored WITH it.

    #3825: the window, not a month label, is the row key.
    """
    cp.rpc(
        "metering_set_graph_storage",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_total_mb": total_mb,
         "p_indices_mb": indices_mb, "p_samples": samples,
         "p_repeats": repeats, "p_min_mb": min_mb, "p_max_mb": max_mb,
         "p_spread_mb": spread_mb, "p_measured_at": measured_at},
    )


def metering_get_graph_storage(cp, org_id: str, period_start: str) -> dict:
    """The org's last graph-storage reading for the window STARTING at
    *period_start* (#5331) — the supabase-mode READ path for
    ``get_graph_storage_reading``. Returns the ``graph_storage_*`` columns as a
    dict (ZEROS and a ``None`` timestamp when the row is absent).

    A plain table READ, mirroring ``metering_get_usage``: one row per
    (org, period) read by its PRIMARY KEY, so there is no row LIST for
    PostgREST's ``db-max-rows`` cap to truncate.

    #3825: keyed on ``period_start``, not the derived month label.
    """
    zeros = {"graph_storage_mb": 0.0, "graph_storage_indices_mb": None,
             "graph_storage_samples": 0, "graph_storage_repeats": 0,
             "graph_storage_min_mb": 0.0, "graph_storage_max_mb": 0.0,
             "graph_storage_spread_mb": 0.0,
             "graph_storage_measured_at": None}
    rows = cp.query(
        "metering_records",
        select=["graph_storage_mb", "graph_storage_indices_mb",
                "graph_storage_samples", "graph_storage_repeats",
                "graph_storage_min_mb", "graph_storage_max_mb",
                "graph_storage_spread_mb", "graph_storage_measured_at"],
        filters=[("org_id", "eq", org_id),
                 ("period_start", "eq", period_start)],
    )
    if not rows:
        return zeros
    row = rows[0]
    return {
        "graph_storage_mb": float(row.get("graph_storage_mb") or 0.0),
        "graph_storage_indices_mb": (
            float(row["graph_storage_indices_mb"])
            if row.get("graph_storage_indices_mb") is not None else None),
        "graph_storage_samples": int(row.get("graph_storage_samples") or 0),
        "graph_storage_repeats": int(row.get("graph_storage_repeats") or 0),
        "graph_storage_min_mb": float(row.get("graph_storage_min_mb") or 0.0),
        "graph_storage_max_mb": float(row.get("graph_storage_max_mb") or 0.0),
        "graph_storage_spread_mb": float(
            row.get("graph_storage_spread_mb") or 0.0),
        "graph_storage_measured_at": row.get("graph_storage_measured_at"),
    }


def metering_cohort_spend(cp, org_ids: list[str], period_start: str,
                          period_end: str) -> float:
    """Measured LLM spend for a COHORT over one metering WINDOW
    (#3665/#3825).

    Aggregates ``SUM(ask_cost_usd + capture_cost_usd)`` over the cohort's
    ``metering_records`` rows for the window **server-side**, in the
    ``metering_cohort_spend`` SQL function (20260918000001).

    WHY AN RPC RATHER THAN A FILTERED ROW READ (code-review cycle 1, P1):
    PostgREST silently caps a row LIST at the project's ``db-max-rows``, and a
    silently short read UNDERSTATES spend — a fail-open on a spend ceiling.
    The row count cannot detect it (a short read returns FEWER rows; the
    ``(org_id, period_start)`` PK makes an over-return impossible, so the
    earlier "more rows than the cohort has orgs" guard was unreachable dead
    code). The function returns ONE scalar, so no row cap can apply.

    WHY A WINDOW RATHER THAN ``period = p_period`` (#3825): the month-equality
    read #3780 shipped filters on the DERIVED label, so two billing periods of
    one org that share a month label collapse into one bucket and a period
    that starts mid-month is matched by a label rather than by its bounds. The
    SQL applies an OVERLAP test (``period_start < end AND period_end > start``)
    so a straddling row is counted; the alternative (rows whose start falls
    inside the window) UNDER-reads and is therefore fail-OPEN on a ceiling.

    One row per ORG per window, never one per capture: the aggregate is
    bounded by the cohort size, not by capture volume — which is why the cap
    can afford this read on every admission (#3665 trade-off 2, decided: no
    cache, no weakened bound).

    FAIL-CLOSED: a failure raises (``RuntimeError`` from ``rpc``), never a
    partial or zero sum. A non-finite aggregate raises too — a poisoned SUM
    must not price as a cheap cohort.
    """
    wanted = sorted({str(i) for i in (org_ids or []) if i})
    if not wanted:
        return 0.0
    value = cp.rpc_value("metering_cohort_spend",
                         {"p_org_ids": wanted,
                          "p_period_start": period_start,
                          "p_period_end": period_end})
    total = float(value or 0.0)
    if not math.isfinite(total):
        raise RuntimeError(
            f"metering_records cohort aggregate is not finite ({value!r}) — "
            "refusing to price the cohort from it (fail-closed)")
    return total


# ── #4779: the UNMETERED-increment representation (leg 2 of #3981) ──────────
#
# A window-unresolvable (or RPC-failed) increment cannot be written to
# ``metering_records`` at all: its PK is (org_id, period_start) and both bounds
# are NOT NULL, so the row's identity IS the window that is missing. These three
# seams are the SIBLING surface — keyed by (org_id, lane, drop_class), which all
# exist when the window does not. They are deliberately NOT part of
# ``metering_cohort_spend`` / ``metering_get``: a count is not spend, and feeding
# an unattributable figure to a spend ceiling is a behaviour change (#4779
# constraint 1).

def metering_record_unmetered(cp, org_id: str, lane: str, drop_class: str,
                              error_type: str, n: int = 1) -> int:
    """Record *n* dropped increments for ``(org_id, lane, drop_class)``;
    returns the new cumulative count (#4779).

    ATOMIC: delegates to the ``metering_record_unmetered`` SQL RPC
    (20260927000001) — ``increments = increments + n`` under Postgres row
    locking, so two concurrent drops cannot lose an update (the same reason
    ``metering_increment`` is an RPC rather than a GET-then-PATCH; 0014's
    review P2, PR #911). ``first_observed_at`` is preserved by the RPC;
    ``last_observed_at`` advances.

    ``drop_class`` is a CHECK-enforced closed vocabulary
    (``window_unresolvable`` | ``increment_write_unconfirmed``) — an undeclared
    class is refused by the database rather than stored as an ad-hoc string.
    Best-effort by contract: the Python caller swallows failures so metering can
    never block a request.

    Uses ``rpc_value`` (``return=representation``) so the single round trip
    carries the new total back — the counter is the reader's whole subject, and
    a second read-back would be a second failure point for no gain.
    """
    value = cp.rpc_value(
        "metering_record_unmetered",
        {"p_org_id": org_id, "p_lane": lane, "p_drop_class": drop_class,
         "p_error_type": error_type, "p_n": n},
    )
    return int(value or 0)


def metering_unmetered_for_org(cp, org_id: str) -> list[dict]:
    """Every representation row for ONE org (#4779) — the triage read.

    A ``RETURNS TABLE`` RPC. The row count is bounded by the CALLERS' lane
    inventory (six swallow sites x two declared classes for this code), not by
    the schema — ``lane`` is deliberately unconstrained — which is what makes a
    row LIST safe here: the PostgreSQL ``db-max-rows`` cap PostgREST applies to
    a row list cannot truncate a set this small. The cohort-wide read is
    :func:`metering_unmetered_total`, which is a single scalar and therefore
    row-cap-proof BY CONSTRUCTION rather than by convention.

    Returns ``[]`` for an org with no drops — an org that has never been
    unmeterable genuinely has nothing to show, and that is the value a control
    org must produce.
    """
    rows = cp.rpc_value("metering_unmetered_for_org", {"p_org_id": org_id})
    if not isinstance(rows, list):
        raise RuntimeError("Missing unmetered increments response")
    return [dict(r) for r in rows]


def metering_unmetered_total(cp, org_ids: list[str]) -> int:
    """Dropped increments across a COHORT (#4779) — ONE scalar.

    Read this ALONGSIDE :func:`metering_cohort_spend`, never inside it: the
    spend ceiling keeps reading only ``ask_cost_usd + capture_cost_usd``.

    A single scalar by construction, so a silently short row list cannot
    understate how long a cohort has been unmeterable — the exact reason
    ``metering_cohort_spend`` is an RPC (20260917000001). Empty/NULL cohort
    reads 0 (``sum`` over an empty set is NULL; the RPC coalesces).
    """
    wanted = sorted({str(i) for i in (org_ids or []) if i})
    if not wanted:
        return 0
    return int(cp.rpc_value("metering_unmetered_total", {"p_org_ids": wanted}) or 0)


def cohort_org_ids_since(cp, since: str, limit: int) -> list[str]:
    """Org ids created after *since*, at most ``limit + 1`` of them (#3665).

    Server-side ``array_agg`` (RPC ``cohort_org_ids_since``,
    20260917000001) — ONE row, one column, so ``db-max-rows`` cannot
    truncate the cohort the way it could truncate a filtered row list. A
    truncated cohort is worse than an understated sum: every dropped org
    reads as "outside the cohort" and the cap is silently DISARMED for it.

    The comparison is ``timestamptz`` in SQL, so the value's format cannot
    change its meaning (an unvalidated string would compare lexicographically
    in the registry lane — ``cohort_cost.resolve_cohort_cost_cap`` validates
    and normalises the value before it reaches either lane).

    Returns up to ``limit + 1`` ids so the caller can detect an over-bound
    cohort and fail closed rather than pricing a partial set.

    FAIL-CLOSED: a failure raises (``RuntimeError`` from ``rpc``).
    """
    value = cp.rpc_value("cohort_org_ids_since",
                         {"p_since": since, "p_limit": limit})
    if value is None:
        return []
    ids = value if isinstance(value, (list, tuple)) else [value]
    return [str(i) for i in ids if i]


# ── #1875: invitee-side pending/accept/decline (by-id, email-scoped) ────────


def invitation_accept_by_id(cp, invitation_id: str, user_id: str,
                            user_email: str | None = None) -> dict:
    """Accept a pending invitation by invitation ID (token-less, #1875) —
    the invitee-side twin of the token-keyed ``invitation_accept`` (the
    pending list cannot carry a token: invitations store only lookup_hash).

    Preserves the token twin's checks (cycle-4 contract): pending-status
    rejection, expiry, email-match, existing-membership 409, the max_users
    quota gate, and the org deleted/suspended kill-switches. Additionally
    applies the #1877 free-org entitlement: when the target org has no
    active paid subscription and the invitee already holds a free org,
    the accept is blocked BEFORE the single-use PATCH (NON-consuming — the
    invitee can leave their free org and re-accept).
    """
    import uuid

    now = datetime.now(UTC)
    rows = cp.query(
        "invitations",
        select=["id", "org_id", "email", "role", "status", "expires_at"],
        filters=[("id", "eq", invitation_id)],
    )
    if not rows:
        raise InvitationError("Invitation not found", status=404)
    inv = rows[0]

    status = inv.get("status") or "pending"
    if status != "pending":
        if status == "accepted":
            raise InvitationError("Invitation has already been accepted")
        if status == "revoked":
            raise InvitationError("Invitation has been revoked")
        if status == "expired":
            # #8089: the by-id twin of the token path's 'expired' branch — the
            # clock-expiry sweep materialises this status, so a dead invite must
            # read as expired here too rather than as a generic "not pending".
            raise InvitationError("Invite token expired")
        raise InvitationError("Invitation is not pending")
    exp = _parse_ts(inv.get("expires_at"))
    if exp is not None and exp <= now:
        raise InvitationError("Invite token expired")

    if not user_email or user_email.strip().lower() != (inv.get("email") or "").lower():
        # security P2 (cycle-2): fail CLOSED — an email-less session cannot
        # act on invites by id.
        raise InvitationError("Invite email does not match this account",
                              status=404)

    existing = cp.query(
        "org_memberships",
        select=["id", "status"],
        filters=[("user_id", "eq", user_id), ("org_id", "eq", inv["org_id"])],
    )
    if existing and existing[0].get("status") == "active":
        raise InvitationError("Already a member of this team", status=409)

    org = org_by_id(cp, inv["org_id"])
    if org is None:
        raise InvitationError("Team no longer exists", status=404)
    if org.get("deleted_at"):
        raise InvitationError("Team is scheduled for deletion", status=410)
    if org.get("suspended_at"):
        raise InvitationError("Team is suspended", status=403)
    # #8893: lazy grace degrade — past_due past grace_until resolves to free,
    # so both the seat cap and the free-cap use the effective tier.
    from tortoise.billing import effective_tier
    from tortoise.pricing import tier_limits
    tier = effective_tier(org)
    grace_degraded = tier != (org.get("tier") or "free")
    lim = tier_limits(tier)
    from tortoise.quota import coerce_limit
    _max_users = coerce_limit(
        lim.get("max_users_per_team") if grace_degraded else org.get("max_users"),
        "max_users", default=lim.get("max_users_per_team"),
        org_id=inv["org_id"])
    if _max_users is not None:
        member_count = cp.query(
            "org_memberships",
            select=["id"],
            filters=[("org_id", "eq", inv["org_id"]),
                     ("status", "eq", "active")],
        )
        if len(member_count) >= _max_users:
            from tortoise.quota import member_limit_payload
            raise InvitationError(
                # The TARGET org's seat cap: the accepting user's Billing page
                # cannot lift it, so no Free billing nudge (#18102).
                member_limit_payload(
                    "Member limit reached",
                    used=len(member_count), limit=_max_users),
                status=402)

    # #1877 free-org entitlement (join side): the target org has no
    # active paid subscription AND the invitee already holds a free org →
    # blocked BEFORE the single-use PATCH (non-consuming; re-acceptable).
    from tortoise.supabase_control import _BILLING_ACTIVE_STATUSES
    if (org.get("subscription_status") not in _BILLING_ACTIVE_STATUSES
            or grace_degraded) \
            and count_active_free_memberships(cp, user_id) >= 1:
        from tortoise.quota import tier_required_payload
        raise InvitationError(
            tier_required_payload(
                "You already have a free team — this team "
                "requires a paid plan to join",
                feature="team_join", current_tier=tier),
            status=402)

    # Single-use: conditional PATCH (status='pending' filter) — the PATCH's
    # OWN matched-row count is the authoritative claim (P2-1 cross-lane
    # half, by-id twin). A concurrent winner (token/v2 accept racing this
    # by-id accept on the SAME invitation row, or a same-user double-submit)
    # that flipped the row first leaves THIS conditional PATCH matching 0
    # rows → return=representation returns [] → raise here, never a second
    # membership. A follow-up GET can't distinguish "I won" from "someone
    # else won first" (the loser would read the winner's status='accepted'
    # and fall through to mint) — the PATCH's own rowcount is the claim.
    claimed = cp.query(
        "invitations",
        method="PATCH",
        select=["id", "status"],
        filters=[("id", "eq", inv["id"]), ("status", "eq", "pending")],
        json_body={"status": "accepted", "accepted_at": now.isoformat()},
    )
    if not claimed:
        raise InvitationError("Invitation has already been accepted")

    membership_id = uuid.uuid4().hex[:26]
    try:
        if existing:
            cp.query(
                "org_memberships",
                method="PATCH",
                filters=[("id", "eq", existing[0]["id"])],
                json_body={"role": inv["role"], "status": "active",
                           "invited_email": inv.get("email"),
                           "updated_at": now.isoformat()},
            )
        else:
            cp.query(
                "org_memberships",
                method="POST",
                json_body={
                    "id": membership_id,
                    "user_id": user_id,
                    "org_id": inv["org_id"],
                    # 0001 NOT NULL columns (P1 cycle-2: the by-id accept
                    # omitted org_name/graph_name → null violations on every
                    # fresh accept in supabase mode; the token twin fills
                    # them).
                    "org_name": (org or {}).get("name") or "",
                    "graph_name": (org or {}).get("graph_name") or "",
                    "key_hash": "pending",
                    "role": inv["role"],
                    "status": "active",
                    "identity": None,
                    "invited_email": inv.get("email"),
                    "created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                },
            )
    except Exception as e:
        # P2 (second-model): compensating rollback — the token twin restores
        # the invite to pending on a membership-write failure; the by-id
        # accept must NOT permanently burn the invite on a transient error.
        cp.query(
            "invitations", method="PATCH", filters=[("id", "eq", inv["id"])],
            json_body={"status": "pending", "accepted_at": None},
        )
        raise InvitationError(f"Could not create membership: {e}",
                              status=402) from e
    return {"org_id": inv["org_id"], "role": inv["role"]}


def pending_invitations_for_email(cp, email: str) -> list[dict]:
    """#1875: pending invitations for the session user's email (invitee-side
    list). Returns org name + inviter for the dashboard surface; excludes
    consumed/revoked/expired invites."""
    import datetime as _dt
    now = _dt.datetime.now(_dt.UTC).isoformat()
    rows = cp.query(
        "invitations",
        select=["id", "org_id", "email", "role", "status",
                "expires_at", "invited_by", "inviter_email"],
        filters=[("email", "eq", email), ("status", "eq", "pending")],
        order="created_at",
    )
    out = []
    for r in rows:
        exp = r.get("expires_at")
        if exp and exp <= now:
            continue  # expired — not actionable
        org = org_by_id(cp, r["org_id"])
        out.append({
            "invitation_id": r["id"],
            "org_id": r["org_id"],
            "org_name": (org or {}).get("name") or r["org_id"],
            "role": r.get("role"),
            "inviter_email": r.get("inviter_email") or r.get("invited_by"),
            "expires_at": r.get("expires_at"),
        })
    return out


def decline_invitation_by_email(cp, invitation_id: str, email: str) -> dict:
    """#1875: invitee-side decline — revoke a pending invitation scoped to
    the invitee's email. Idempotent; an accepted invite cannot be declined
    (the membership exists)."""
    rows = cp.query(
        "invitations",
        select=["id", "email", "status", "org_id"],
        filters=[("id", "eq", invitation_id)],
    )
    if not rows:
        raise InvitationError("Invitation not found", status=404)
    inv = rows[0]
    if (inv.get("email") or "").lower() != (email or "").lower():
        raise InvitationError("Invitation not found", status=404)
    if inv.get("status") == "accepted":
        raise InvitationError(
            "Invitation already accepted — cannot decline", status=409)
    if inv.get("status") == "revoked":
        return {"revoked": True, "already": True,
                "invitation_id": invitation_id}
    cp.query(
        "invitations",
        method="PATCH",
        filters=[("id", "eq", invitation_id), ("status", "eq", "pending")],
        json_body={"status": "revoked"},
    )
    return {"revoked": True, "invitation_id": invitation_id}


# ── W7 (#2003): invite fusion v2 — OTP proof-of-control + admin resend/expire
# ─────────────────────────────────────────────────────────────────────────────
# The mismatch-override accept paths (fuse / accept-mismatch) are gated on
# proof-of-control of the INVITEE email: a 6-digit code emailed to the invite
# address (never returned by the API) is verified once (single-use). State is
# recorded on the invitations row via the deploy-time migration
# 20260902000001 (otp_hash / otp_expires_at / otp_attempts / otp_sent_at /
# otp_verified_at / otp_verified_by / accepted_via / accepted_mismatch /
# fused_from_email). FakeControlPlane's generic row store carries the columns
# without schema work, so these functions are unit-tested verbatim in CI; the
# registry (selfhost) lane mirrors the same fields on the Invitation graph
# node in hosted_api.py.


def invitation_otp_mint(cp, invitation_id: str, *, code_hash: str,
                        expires_at: str, sent_at: str) -> bool:
    """Record a fresh OTP (hash-only at rest — the code is never stored
    plaintext) on a PENDING invitation. Rotates any prior code (single
    outstanding code per invitation; a re-issue invalidates the old one).

    Returns False when the invitation is gone or no longer pending (a
    concurrent accept won) — the caller 4xxs instead of minting onto a
    consumed invite."""
    updated = cp.query(
        "invitations",
        method="PATCH",
        select=["id"],
        filters=[("id", "eq", invitation_id), ("status", "eq", "pending")],
        json_body={
            "otp_hash": code_hash,
            "otp_expires_at": expires_at,
            "otp_attempts": 0,
            "otp_sent_at": sent_at,
            "otp_verified_at": None,
            "otp_verified_by": None,
        },
    )
    return bool(updated)


def invitation_otp_verify(cp, invitation_id: str, *, code: str,
                          now: str) -> str:
    """Verify a submitted code against the invitation's recorded OTP.

    NON-consuming: "ok" leaves the code OUTSTANDING — it is consumed exactly
    once, atomically with the accept commit (invitation_accept's conditional
    single-use PATCH clears otp_hash and records otp_verified_at/by). A
    non-consuming 402 (capacity/free-cap) therefore never burns the code.

    Outcome strings (the HTTP layer maps them to error shapes):
      "ok"       — code matches (PBKDF2 verify via verify_api_key) + unexpired.
      "invalid"  — mismatch → otp_attempts += 1; at 5 attempts the code
                   is cleared (exhausted — a fresh send is required).
      "expired"  — past otp_expires_at (the code is cleared).
      "no_otp"   — no outstanding code (never sent / already consumed at a
                   prior accept / attempts exhausted).
    """
    from tortoise.auth import verify_api_key as _verify_otp

    rows = cp.query(
        "invitations",
        select=["otp_hash", "otp_expires_at", "otp_attempts",
                "otp_verified_at", "status"],
        filters=[("id", "eq", invitation_id)],
    )
    if not rows or rows[0].get("status") != "pending":
        return "no_otp"
    row = rows[0]
    if row.get("otp_verified_at") is not None:
        return "no_otp"  # already consumed at the accept commit
    otp_hash = row.get("otp_hash")
    if not otp_hash:
        return "no_otp"
    exp = _parse_ts(row.get("otp_expires_at"))
    if exp is not None and exp <= _parse_ts(now):
        # Expired code — clear so a re-send starts clean.
        cp.query(
            "invitations",
            method="PATCH",
            filters=[("id", "eq", invitation_id)],
            json_body={"otp_hash": None, "otp_expires_at": None,
                       "otp_attempts": 0},
        )
        return "expired"
    if not _verify_otp(code, otp_hash):
        attempts = int(row.get("otp_attempts") or 0) + 1
        body: dict = {"otp_attempts": attempts}
        if attempts >= 5:
            # Brute-force budget exhausted — clear the code entirely (a
            # fresh send mints a new one).
            body.update({"otp_hash": None, "otp_expires_at": None,
                         "otp_attempts": 0})
        cp.query(
            "invitations",
            method="PATCH",
            filters=[("id", "eq", invitation_id)],
            json_body=body,
        )
        return "invalid"
    # Match → reset the budget; the code stays outstanding until the accept
    # commit consumes it.
    cp.query(
        "invitations",
        method="PATCH",
        filters=[("id", "eq", invitation_id)],
        json_body={"otp_attempts": 0},
    )
    return "ok"


def invitation_resend(cp, invitation_id: str, org_id: str,
                      *, actor_user_id: str) -> dict:
    """Owner/admin resend (Slack-style, #2003): rotate the invitation token
    (a fresh plaintext is returned ONCE, hash-only at rest — same posture as
    invitation_mint) and refresh the expiry to +7 days. The invitee-side
    email send stays best-effort in the caller.

    Raises InvitationError: 404 unknown/mismatched org, 409 consumed
    (accepted) or revoked, 400 expired-pending (an expired pending invite
    must be re-minted, not resurrected by resend — seats and links stay
    honest)."""
    import uuid
    from datetime import timedelta

    from tortoise.auth import lookup_hash as _lookup_hash

    rows = cp.query(
        "invitations",
        select=["id", "org_id", "email", "role", "status",
                "accepted_at", "expires_at"],
        filters=[("id", "eq", invitation_id)],
    )
    if not rows:
        raise InvitationError("Invitation not found", status=404)
    inv = rows[0]
    if inv.get("org_id") != org_id:
        raise InvitationError("Invitation not found", status=404)
    if inv.get("accepted_at") is not None or inv.get("status") == "accepted":
        raise InvitationError(
            "Invitation already accepted — cannot resend", status=409)
    if inv.get("status") == "revoked":
        raise InvitationError(
            "Invitation has been revoked — cannot resend", status=409)
    exp = _parse_ts(inv.get("expires_at"))
    if exp is not None and exp <= datetime.now(UTC):
        raise InvitationError(
            "Invite token expired — create a new invite instead", status=400)
    token = str(uuid.uuid4())
    new_expires = (datetime.now(UTC) + timedelta(days=7)).isoformat()
    # Conditional rotate: the PATCH's OWN matched-row count is the claim — a
    # concurrent accept (read-then-write window above) flips the row first →
    # this PATCH matches 0 rows → raise, never return a token that was never
    # written (the admin would email a dead link). Mirrors the accept
    # lanes' authoritative single-write posture (P2-1 family).
    rotated = cp.query(
        "invitations",
        method="PATCH",
        select=["id"],
        filters=[("id", "eq", invitation_id), ("status", "eq", "pending")],
        json_body={
            "lookup_hash": _lookup_hash(token),
            "expires_at": new_expires,
            "invited_by": actor_user_id,
            # A resend invalidates any outstanding OTP — the proof must be
            # re-issued against the fresh link.
            "otp_hash": None,
            "otp_expires_at": None,
            "otp_attempts": 0,
            "otp_verified_at": None,
            "otp_verified_by": None,
        },
    )
    if not rotated:
        raise InvitationError(
            "Invitation already accepted — cannot resend", status=409)
    return {"token": token, "email": inv.get("email"),
            "role": inv.get("role"), "expires_at": new_expires}


def invitation_expire(cp, invitation_id: str, org_id: str,
                      *, actor_user_id: str) -> dict:
    """Owner/admin expire-now (Slack-style, #2003): a PENDING invitation is
    marked status='expired' with expires_at=now — the link dies, the invite
    leaves every actionable/pending list, and the Builder seat it held is freed.
    Consumed (accepted) invitations are not expire-able (409)."""
    now = datetime.now(UTC).isoformat()
    rows = cp.query(
        "invitations",
        select=["id", "org_id", "status", "accepted_at"],
        filters=[("id", "eq", invitation_id)],
    )
    if not rows:
        raise InvitationError("Invitation not found", status=404)
    inv = rows[0]
    if inv.get("org_id") != org_id:
        raise InvitationError("Invitation not found", status=404)
    if inv.get("accepted_at") is not None or inv.get("status") == "accepted":
        raise InvitationError(
            "Invitation already accepted — cannot expire", status=409)
    if inv.get("status") == "revoked":
        return {"expired": True, "already": True, "invitation_id": invitation_id}
    if inv.get("status") == "expired":
        return {"expired": True, "already": True, "invitation_id": invitation_id}
    cp.query(
        "invitations",
        method="PATCH",
        filters=[("id", "eq", invitation_id), ("status", "eq", "pending")],
        json_body={"status": "expired", "expires_at": now,
                   "expired_by": actor_user_id},
    )
    return {"expired": True, "invitation_id": invitation_id}


def metering_increment_postgres_bytes(cp, org_id: str, period_start: str,
                                      period_end: str, n_bytes: int,
                                      n_records: int = 0) -> None:
    """ACCUMULATE the org's stored journal bytes for the window
    ``[period_start, period_end)`` (#12762).

    An INCREMENT, not a gauge: every journal segment adds the stored size of
    the rows it wrote, so the window's figure is the sum of what landed in it.
    Best-effort by contract — ``metering.record_postgres_bytes_written`` absorbs
    a failure and the write path is served (a meter must never fail a write).

    The SQL refuses a degenerate window (``end <= start``) and a negative
    increment, because both would corrupt a figure that may later gate an
    allowance; that refusal reaches the caller as the seam's own error.
    """
    cp.rpc(
        "metering_increment_postgres_bytes",
        {"p_org_id": org_id, "p_period_start": period_start,
         "p_period_end": period_end, "p_bytes": int(n_bytes),
         "p_records": int(n_records)},
    )
