"""In-memory fake of tortoise.supabase_control.SupabaseControlPlane (#767).

Implements the SAME ``query(table, select, filters, method, json_body, order,
limit)`` interface as the real PostgREST client, over plain dict rows — so
the shared resolution logic (resolve_api_key, user_memberships, ...) runs
verbatim in CI with zero network. Mirrors the backup-seam fake pattern
(plan Task 5 / P1-3): an adapter exposing query() over in-memory rows.

Filter ops: eq | neq | is (None → IS NULL) | gt | gte | lt | lte (all ordered
ops NULL-excluding, SQL semantics). PATCH applies json_body to matching
rows (an EMPTY body makes no updates and returns `[]`, matching PostgREST);
POST appends a row (return=representation semantics); DELETE
removes matching rows (mirrors PostgREST service-role deletes, #302).

``rpc(fn, body)`` simulates PostgREST RPC calls — ``provision_team``
(#765 plan Task 8: the atomic teams + org_memberships + api_keys upsert,
migration 0010; #1716: all-NULL key params → keyless provision, NO
api_keys row) plus the #1709 agent-signup-token trio
(``provision_team_with_token`` / ``resolve_signup_token`` /
``recover_team_key``, migration 20260814000001 — the recovery mint is
serialized under a process lock, emulating the RPC's FOR UPDATE row lock),
mirroring the SQL semantics the real functions execute
(idempotent upserts, identity anchor rows, deterministic api_keys id).
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import itertools
import json
import re
import threading
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any


def _utcnow() -> datetime:
    """One clock read for the timestamptz comparisons (#3524 §9 step 1)."""
    return datetime.now(UTC)


def _ts(value: object) -> datetime:
    """Parse a timestamptz the fake holds — an ISO-8601 string from PostgREST, or a datetime.

    A row written by the registry-lane doubles may hold a raw epoch number
    (``timestamptz_fidelity=False``); that shape is not used by the consent-ticket rows,
    so an unparseable value is raised rather than guessed — a silent default here would
    make a prune test pass for the wrong reason.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))

# #1719 (Task 3): columns whose PostgREST filter values are cast to uuid —
# a non-UUID literal 22P02s (HTTP 400) in prod. Default-on fidelity makes
# the fake raise the SAME RuntimeError surface the real query() raises, so
# a future unsanitized call site fails CI instead of silently no-matching
# ("CI green while prod 500s"). Extendable registry (mirrors missing_columns).
UUID_FILTER_COLUMNS: set[tuple[str, str]] = {
    ("org_memberships", "user_id"),
    # #17903: signup acquisition lookup/claim by auth user UUID.
    ("signup_acquisition", "user_id"),
    # #2636: `connectors.id` is uuid, and the per-id connector endpoints filter
    # it with the raw client path param — so the fake must reject a non-UUID
    # literal exactly as PostgREST does, or it stays green against the
    # production 500 (#2642 re-review P2).
    ("connectors", "id"),
    # #16575 (migration 20261217020000): analytic-feed staging & tombstone UUIDs.
    ("connector_snapshot_runs", "run_id"),
    ("connector_snapshot_runs", "connector_id"),
    ("connector_snapshot_rows", "row_id"),
    ("connector_snapshot_rows", "run_id"),
    ("connector_snapshot_rows", "connector_id"),
    ("connector_erasure_tombstones", "id"),
    ("connector_erasure_tombstones", "connector_id"),
    # #2639 (migration 20261227020000): durable connector sync job queue.
    ("connector_sync_jobs", "job_id"),
    ("connector_sync_jobs", "connector_id"),
    ("connector_sync_jobs", "lock_token"),
}


def _assert_uuid_fidelity(table: str, filters: list[tuple[str, str, object]] | None) -> None:
    """Raise RuntimeError("... HTTP 400") when a filter value on a registered
    uuid column is a non-None non-UUID string — mirroring PostgREST 22P02.
    None (is.null) and real UUIDs pass. Only eq/neq carry a cast; is does not."""
    if not filters:
        return
    for col, op, value in filters:
        if op not in ("eq", "neq"):
            continue
        if (table, col) not in UUID_FILTER_COLUMNS:
            continue
        if value is None or not isinstance(value, str):
            continue
        try:
            import uuid as _uuid
            _uuid.UUID(value)
        except (ValueError, TypeError, AttributeError):
            raise RuntimeError(
                f"Supabase control-plane query failed ({table}): HTTP 400"
            ) from None


# #4243: columns whose SQL type is ``timestamptz``. Postgres's timestamptz input
# function REJECTS a bare JSON number — the number reaches it as text and is not
# a valid timestamp literal — so PostgREST 400s. Verified against Postgres 18
# (PGlite 0.5.4, every migration applied):
# ``json_populate_record(NULL::organizations,
# '{"current_period_end":1756348800}')`` → `date/time field value out of
# range: "1756348800"`, and with ``'{"current_period_end":2024}'`` → `invalid
# input syntax for type timestamp with time zone: "2024"`, and a JSON
# boolean likewise; JSON null and an ISO-8601 string are accepted. The fake
# stored ANY JSON value verbatim, so it accepted an epoch int — exactly how
# #4216 (Stripe delivers the period bounds as Unix epoch ints, PATCHed into
# ``timestamptz`` columns) passed CI and 400'd in production. Default-on
# fidelity makes the fake raise the SAME RuntimeError surface the real query()
# raises, so "a write of a shape the real PostgREST rejects" fails in CI.
# Extendable registry (mirrors UUID_FILTER_COLUMNS).
#
# DERIVED, not hand-copied, from ``supabase/migrations/*.sql``: every column
# declared ``timestamptz`` in a CREATE TABLE body or an
# ``ALTER TABLE ... ADD COLUMN``, with the 20260915000001 renames applied
# transitively (``teams`` → ``organizations``, ``user_teams`` →
# ``team_memberships`` → ``org_memberships``). Regenerate rather than guess
# when a migration adds a column; ``tests/test_fake_control_plane.py`` pins the
# set against the migrations so a forgotten column fails the suite.
TIMESTAMPTZ_COLUMNS: set[tuple[str, str]] = {
    ("abuse_events", "created_at"),
    ("account_deletions", "created_at"),
    ("account_deletions", "deleted_at"),
    ("agent_signup_tokens", "created_at"),
    ("agent_signup_tokens", "last_used_at"),
    ("agent_signup_tokens", "revoked_at"),
    ("analytics_events", "created_at"),
    ("api_keys", "created_at"),
    ("api_keys", "expires_at"),
    ("api_keys", "last_used_at"),
    ("api_keys", "revoked_at"),
    ("audit_events", "created_at"),
    ("blog_admins", "created_at"),
    ("blog_agent_keys", "created_at"),
    ("blog_posts", "created_at"),
    ("blog_posts", "indexnow_submitted_at"),
    ("blog_posts", "published_at"),
    ("blog_posts", "reviewed_at"),
    ("blog_posts", "updated_at"),
    # #3524 steps 1/3 (migration 20261030000001): the shared consent-jti register.
    # `expires_at` is the fence the prune compares and `redeemed_at` the audit instant —
    # both `timestamptz` in the migration, so a numeric write must be REFUSED here too
    # (the #4243 class: the fake accepting what PostgREST 400s).
    ("oauth_consent_tickets", "expires_at"),
    ("oauth_consent_tickets", "redeemed_at"),
    # #17954 (migration 20261231240000): shared cross-machine coordination.
    ("hosted_coordination_kv", "expires_at"),
    ("hosted_coordination_kv", "created_at"),
    ("hosted_coordination_locks", "acquired_at"),
    ("hosted_coordination_locks", "expires_at"),
    # #2636 connectors (migration 20261001000003): the three timestamptz
    # columns the fake must type-check like the real seam.
    ("connectors", "created_at"),
    ("connectors", "last_sync_at"),
    ("concept", "created_at"),
    ("concept", "superseded_at"),
    ("concept", "updated_at"),
    ("concept_scheme", "created_at"),
    ("concept_scheme", "updated_at"),
    ("connectors", "updated_at"),
    # #16575 (migration 20261217020000): analytic-feed staging & tombstone timestamptz columns.
    ("connector_snapshot_runs", "period_start"),
    ("connector_snapshot_runs", "period_end"),
    ("connector_snapshot_runs", "observed_at"),
    ("connector_snapshot_runs", "completed_at"),
    ("connector_snapshot_runs", "created_at"),
    ("connector_snapshot_rows", "effective_at"),
    ("connector_snapshot_rows", "expires_at"),
    ("connector_snapshot_rows", "created_at"),
    ("connector_erasure_tombstones", "erased_at"),
    # #2639 (migration 20261227020000): durable connector sync job queue.
    ("connector_sync_jobs", "available_at"),
    ("connector_sync_jobs", "locked_until"),
    ("connector_sync_jobs", "started_at"),
    ("connector_sync_jobs", "finished_at"),
    ("org_group_members", "created_at"),
    ("org_groups", "created_at"),
    ("org_agents", "created_at"),
    ("org_agents", "revoked_at"),
    ("org_agent_grants", "created_at"),
    ("org_agent_grants", "revoked_at"),
    ("org_agent_grants", "expires_at"),
    ("org_space_grants", "created_at"),
    ("org_space_grants", "revoked_at"),
    ("org_space_grants", "expires_at"),
    ("connector_sync_jobs", "created_at"),
    ("connector_sync_jobs", "updated_at"),
    ("connector_sync_admitted_points", "created_at"),
    ("connector_sync_idempotency_keys", "created_at"),
    ("deck_views", "viewed_at"),
    # #13094 steps 1-2 (migration 20261201000001): `public.graph_event`, the change
    # feed's record home. `ts` is the node's own instant stored as `timestamptz`
    # ON PURPOSE (the migration header's retention argument) and `recorded_at` is the
    # mirror's own audit instant — both declared `timestamptz`, so the derivation sees
    # them and the registry must declare them too (a forgotten column is the #4243 bug
    # recurring: the fake silently accepts a write the real seam rejects).
    ("graph_event", "recorded_at"),
    ("graph_event", "ts"),
    ("graphs", "created_at"),
    ("graphs", "deleted_at"),
    ("graphs", "purged_at"),
    ("invitations", "accepted_at"),
    ("invitations", "created_at"),
    ("invitations", "email_sent_at"),
    ("invitations", "expires_at"),
    ("invitations", "otp_expires_at"),
    ("invitations", "otp_sent_at"),
    ("invitations", "otp_verified_at"),
    # #7968 the record: the journal's own append-only envelope (the event
    # stream layer). recorded_at is the row's write clock, not an ontology
    # property — the ontology instants ride the payload verbatim.
    ("journal_event", "recorded_at"),
    ("link_intents", "consumed_at"),
    ("link_intents", "created_at"),
    ("link_intents", "expires_at"),
    ("metering_records", "graph_storage_measured_at"),
    ("metering_records", "period_end"),
    ("metering_records", "period_start"),
    ("metering_records", "updated_at"),
    ("metering_unmetered_increments", "first_observed_at"),
    ("metering_unmetered_increments", "last_observed_at"),
    # #7968 the record: the (label, key) identity registry — one row per node in
    # every layer. key_property is generated from node_label (W1's contract).
    ("node_identity", "created_at"),
    ("oauth_access_tokens", "created_at"),
    ("oauth_access_tokens", "expires_at"),
    ("oauth_access_tokens", "revoked_at"),
    ("oauth_clients", "created_at"),
    ("oauth_clients", "revoked_at"),
    ("oauth_codes", "created_at"),
    ("oauth_codes", "expires_at"),
    ("oauth_codes", "redemption_settled_at"),
    ("oauth_codes", "used_at"),
    ("oauth_refresh_tokens", "created_at"),
    ("oauth_refresh_tokens", "expires_at"),
    ("oauth_refresh_tokens", "revoked_at"),
    ("org_attribution", "answered_at"),
    ("org_attribution", "created_at"),
    ("org_attribution", "skipped_at"),
    ("org_attribution", "updated_at"),
    ("org_attribution_shown", "created_at"),
    ("org_memberships", "created_at"),
    ("org_memberships", "updated_at"),
    # #13277's per-org residency gauge (`20261117000002_postgres_residency_gauge`).
    # It landed on `main` without this pin, so `test_registry_matches_the_migrations`
    # was RED there (#13316) — the set is DERIVED from the migrations, so a table
    # that declares `timestamptz` belongs here the moment its migration exists.
    ("org_postgres_residency", "measured_at"),
    ("org_postgres_residency", "updated_at"),
    ("organizations", "backup_latest_at"),
    ("organizations", "backup_restored_at"),
    ("organizations", "created_at"),
    ("organizations", "current_period_end"),
    ("organizations", "current_period_start"),
    ("organizations", "deleted_at"),
    ("organizations", "flagged_at"),
    ("organizations", "grace_until"),
    ("organizations", "onboarding_email_sent_at"),
    ("organizations", "suspended_at"),
    # #12894 stage C: the ordinal allocator's counter row. `updated_at` is the
    # allocation clock (the seed/heal stamps it), not an ontology instant — the
    # same reading the `journal_event.recorded_at` row above takes. Registered
    # because the registry is DERIVED: `test_registry_matches_the_migrations`
    # replays every migration and asserts equality, so a new timestamptz column
    # that is not named here reds that pin on the first run that reaches it.
    ("record_cursor", "updated_at"),
    ("user_unlink_permits", "consumed_at"),
    ("user_unlink_permits", "created_at"),
    ("waitlist_subscribers", "consented_at"),
    ("waitlist_subscribers", "created_at"),
    ("webhook_events", "first_seen"),
    # Pre-existing main-red registry drift (the #13316/#16056 class): these
    # timestamptz columns landed via recent migrations without a registry entry,
    # so `test_registry_matches_the_migrations` was red on main before #2639.
    ("capacity_census_snapshot", "captured_at"),
    ("connector_logical_source_state", "lease_expires_at"),
    ("connector_logical_source_state", "updated_at"),
    # #17642/#17643 (migrations 20261229000000, 20261229020000): the durable
    # consolidation schedule + sweep cursor timestamptz columns.
    ("memory_consolidation_schedule", "due_at"),
    # #17957 (migration 20261231180000): independent daily observation deadline.
    ("memory_consolidation_schedule", "observation_due_at"),
    ("memory_consolidation_schedule", "lease_expires_at"),
    ("memory_consolidation_schedule", "last_outcome_at"),
    ("memory_consolidation_schedule", "last_attempt_at"),
    ("memory_consolidation_schedule", "last_completed_at"),
    ("memory_consolidation_schedule", "overdue_flagged_at"),
    ("memory_consolidation_schedule", "updated_at"),
    ("memory_consolidation_sweep_cursor", "updated_at"),
    # #17644/#17645 (migration 20261229030000): eligibility anchor columns.
    ("memory_consolidation_eligibility", "first_seen_at"),
    ("memory_consolidation_eligibility", "updated_at"),
    ("memory_feedback_judgements", "created_at"),
    ("memory_injection_events", "created_at"),
    ("org_encryption_keys", "created_at"),
    ("org_encryption_keys", "destroyed_at"),
    ("org_encryption_keys", "rotated_at"),
    ("org_item_scopes", "created_at"),
    ("org_item_scopes", "updated_at"),
    ("org_permission_audit", "created_at"),
    ("org_permission_grants", "created_at"),
    ("org_permission_grants", "expires_at"),
    ("org_permission_grants", "revoked_at"),
    ("org_permission_key_bindings", "created_at"),
    ("org_permission_key_bindings", "revoked_at"),
    ("org_permission_quarantine", "created_at"),
    ("org_permission_quarantine", "reviewed_at"),
    ("org_permission_settings", "updated_at"),
    ("org_permission_spaces", "created_at"),
    ("record_vector_coverage", "updated_at"),
    ("record_vector_coverage", "verified_at"),
    # #17571 Stage 1: append-only talking-point outcome receipt timestamp.
    ("outcome_sink_receipts", "created_at"),
    # #17582 permission_v2 tables (migration 20261228000000).
    ("org_agent_grants", "created_at"),
    ("org_agent_grants", "expires_at"),
    ("org_agent_grants", "revoked_at"),
    ("org_agents", "created_at"),
    ("org_agents", "revoked_at"),
    ("org_group_members", "created_at"),
    ("org_groups", "created_at"),
    ("org_space_grants", "created_at"),
    ("org_space_grants", "expires_at"),
    ("org_space_grants", "revoked_at"),
    # #17583: connected-agent grants + OAuth last-used telemetry.
    ("agent_grants", "created_at"),
    ("agent_grants", "last_used_at"),
    ("agent_grants", "revoked_at"),
    ("agent_grants", "updated_at"),
    ("oauth_access_tokens", "last_used_at"),
    # #14245 (org_credit_ledger migration): the shared USD credit ledger and its
    # per-attempt capture receipt.
    ("credit_capture_receipts", "allowance_start"),
    ("org_credit_ledger", "created_at"),
    # #17903: signup acquisition timestamps.
    ("signup_acquisition", "created_at"),
    ("signup_acquisition", "x_conversion_claimed_at"),
}


def _assert_timestamptz_fidelity(table: str, json_body: dict | None) -> None:
    """Raise RuntimeError("... HTTP 400") when a POST/PATCH body carries a
    NUMBER on a registered ``timestamptz`` column — mirroring the Postgres
    ``timestamptz`` input function's rejection (``date/time field value out of
    range`` / ``invalid input syntax``) that PostgREST surfaces as HTTP 400.

    REJECT, not coerce: #4216 normalised the epoch at the single writer seam
    (``update_org_billing``) precisely because the control plane cannot bind a
    epoch; a fake that coerced would be MORE permissive than production and
    would keep hiding the next writer. ``None`` and every string pass — the fake
    has no timestamp parser, so only the number shape (``bool`` included, a
    Python ``int`` subclass, also rejected by Postgres) is provably rejected."""
    if not json_body:
        return
    for col, value in json_body.items():
        if (table, col) not in TIMESTAMPTZ_COLUMNS:
            continue
        if value is None:
            continue
        if isinstance(value, (int, float)):
            raise RuntimeError(
                f"Supabase control-plane query failed ({table}): HTTP 400"
            ) from None


# #4037: PostgREST's `order` grammar is a comma-separated list of
# `field[.asc|.desc][.nullsfirst|.nullslast]`. The fake used to speak a private
# `-col` dialect (`col = order.lstrip("-")`), which ACCEPTED the form PostgREST
# rejects (a leading `-` is not part of the grammar → PGRST100 / HTTP 400) AND
# silently NO-OP'd the form it accepts (`col.desc` looked up a column literally
# named `"created_at.desc"`). So `SupabaseAbuseStore`'s `order="-created_at"`
# was green in CI while 400ing in prod: Stage-2 suspension never ran and
# `/v1/team/alerts` was permanently empty (the 400 is swallowed fail-soft).
#
# This parser is deliberately an INDEPENDENT oracle — it must NOT import a
# production order helper, because a shared implementation would share its
# blind spot, which is the exact failure #4037 fixes. It is a stated SUBSET of
# the wire grammar: JSON-path (`col->>key`) and embedded-resource ordering raise
# loudly rather than being silently accepted, and no call site uses them.
_ORDER_DIRECTIONS = {"asc": False, "desc": True}
_ORDER_NULLS = {"nullsfirst": True, "nullslast": False}


def _is_order_field(token: str) -> bool:
    """A PostgREST field name, minus the JSON-path/embedded-resource forms the
    fake does not model. A leading `-` is refused — that is the #4037 defect."""
    if not token or token[0] == "-":
        return False
    if not (token[0].isalpha() or token[0] == "_"):
        return False
    return all(c.isalnum() or c in "_$-" for c in token)


def _parse_order(table: str, order: str) -> list[tuple[str, bool, bool | None]]:
    """Parse a PostgREST ``order`` string into ``(field, descending,
    nulls_first|None)`` terms. An unparseable term raises the same
    ``RuntimeError(... HTTP 400)`` surface the real client produces when
    PostgREST rejects the query string (``PGRST100``)."""
    terms: list[tuple[str, bool, bool | None]] = []
    for raw in order.split(","):
        parts = raw.split(".")
        field = parts.pop(0)
        if not _is_order_field(field):
            raise RuntimeError(
                f"Supabase control-plane query failed ({table}): HTTP 400")
        descending = False
        nulls_first: bool | None = None
        if parts and parts[0] in _ORDER_DIRECTIONS:
            descending = _ORDER_DIRECTIONS[parts.pop(0)]
        if parts and parts[0] in _ORDER_NULLS:
            nulls_first = _ORDER_NULLS[parts.pop(0)]
        if parts:
            raise RuntimeError(
                f"Supabase control-plane query failed ({table}): HTTP 400")
        terms.append((field, descending, nulls_first))
    return terms


def _apply_order(rows: list[dict],
                 terms: list[tuple[str, bool, bool | None]]) -> list[dict]:
    """Apply PostgREST order terms (most-significant first) as successive
    STABLE sorts, so a tie on a later term keeps the earlier term's order.
    NULL placement follows Postgres: ``asc`` → nulls last, ``desc`` → nulls
    first, overridable by an explicit ``nullsfirst``/``nullslast`` token."""
    for field, descending, nulls_first in reversed(terms):
        if nulls_first is None:
            nulls_first = descending
        present = [r for r in rows if r.get(field) is not None]
        nulls = [r for r in rows if r.get(field) is None]
        present.sort(key=lambda r: r.get(field), reverse=descending)
        rows = (nulls + present) if nulls_first else (present + nulls)
    return rows


# #2863: module-level registry of every control plane a `fail_query` was installed
# on. The autouse `_no_silent_faults` guard in the OAuth fault suite reads it to
# fail a test whose injector never fired (a stale matcher is a silent green test) —
# including bare `FakeControlPlane()` instances a test built itself, not just the
# fixture's.
_FAULT_CPS: list = []


def _now_iso() -> str:
    """The current UTC instant, ISO-8601 — the fake's ``now()``.

    A module-level helper, deliberately: ``FakeControlPlane.rpc`` has
    function-local ``from datetime import datetime, ...`` statements in
    branches further down, which makes ``datetime`` LOCAL to that whole
    function — so referencing it earlier in the same function is an
    ``UnboundLocalError``, not an import.
    """
    return datetime.now(UTC).isoformat()


def _metering_period_label(period_start) -> str | None:
    """The DERIVED ``'YYYY-MM'`` label the SQL RPC writes for a window start
    (``to_char(period_start AT TIME ZONE 'UTC', 'YYYY-MM')``). #3825: a
    derived label, a pure function of the key — never the row key itself."""
    dt = _as_dt(period_start)
    if dt is None:
        return None
    return f"{dt.year}-{dt.month:02d}"


def _refresh_period_end(row, p) -> None:
    """#4242: the ``ON CONFLICT (org_id, period_start) DO UPDATE`` also refreshes
    the WINDOW, exactly as the SQL does after
    ``20261010000001_metering_period_end_refresh.sql``.

    Every period-keyed writer in the real ledger used to update its COUNTERS
    only, so a row created under an APPROXIMATED anchor (20260918000001's
    ``end - 1 month`` backfill / 20260919000001's ``start + 1 month`` repair)
    kept that window after the authoritative ``current_period_end`` arrived —
    and the cohort read's half-open OVERLAP test could then miss the row, which
    is fail-OPEN on a spend ceiling.

    This lives in ONE place because five lanes share the semantics and a
    per-lane copy is how one of them gets forgotten: the fake is the ONLY
    behavioural proxy for these RPCs in CI (the SQL never runs here), so a fake
    that kept the old semantics would report the defect as fixed.
    """
    row["period_end"] = p.get("p_period_end")


def _as_dt(value):
    """Parse a stored metering instant for the fake's SQL-semantics
    comparisons. ``None`` in → ``None`` out (a row with no window cannot match
    a windowed read). An epoch int is accepted because the registry lane stores
    whatever the Stripe webhook wrote, and a naive string is read as UTC — the
    fake emulates a ``timestamptz`` column and every caller in this repo writes
    UTC."""
    from datetime import datetime
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _tombstone_tokens(coords: set[str]) -> set[str]:
    """Expand tombstoned coordinates into boundary-matched tokens (full + ``:`` suffix >= 4)."""
    tokens: set[str] = set()
    for raw in coords:
        coord = str(raw or "")
        if not coord:
            continue
        tokens.add(coord)
        _, sep, suffix = coord.rpartition(":")
        if sep and len(suffix) >= 4:
            tokens.add(suffix)
    return tokens


def _cursor_matches_tombstone(cursor: object, tokens: set[str]) -> bool:
    if cursor is None or not tokens:
        return False
    numeric_re = re.compile(
        r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?$")

    def _texts(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, bool):
            yield "true" if node else "false"
        elif isinstance(node, Mapping):
            for key, value in node.items():
                yield from _texts(key)
                yield from _texts(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                yield from _texts(value)

    def _numbers(node):
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            try:
                value = Decimal(str(node))
            except (InvalidOperation, ValueError):
                return
            if value.is_finite():
                yield value
        elif isinstance(node, str):
            if len(node) <= 200 and numeric_re.fullmatch(node):
                try:
                    value = Decimal(node)
                except (InvalidOperation, ValueError):
                    return
                if value.is_finite():
                    yield value
        elif isinstance(node, Mapping):
            for value in node.values():
                yield from _numbers(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                yield from _numbers(value)

    texts = list(_texts(cursor))
    numbers = list(_numbers(cursor))
    for tok in tokens:
        pat = re.compile(
            rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])"
        )
        if any(pat.search(text) for text in texts):
            return True
        if len(tok) <= 200 and numeric_re.fullmatch(tok):
            try:
                tok_num = Decimal(tok)
            except (InvalidOperation, ValueError):
                continue
            if any(value == tok_num for value in numbers):
                return True
    return False


class FakeControlPlane:
    def __init__(self, tables: dict[str, list[dict]] | None = None,
                 *, missing_columns: dict[str, set[str]] | None = None,
                 uuid_fidelity: bool = True,
                 timestamptz_fidelity: bool = True):
        # rows are stored as dicts keyed by column name
        self.tables: dict[str, list[dict]] = tables or {}
        self.query_count = 0
        self.rpc_calls: list[tuple[str, dict]] = []
        # #1096 drift mode: columns that are absent from the "schema" of a
        # table (mirrors PostgREST 400 PGRST204 on select/filter of an
        # absent column). Default None → behavior identical to before.
        self.missing_columns: dict[str, set[str]] | None = missing_columns
        self.uuid_fidelity = uuid_fidelity
        # #4243: timestamptz write fidelity — a JSON number on a registered
        # timestamptz column 400s (see TIMESTAMPTZ_COLUMNS). Opt out for the
        # registry-lane doubles, which store the raw epoch int the Stripe
        # webhook wrote (``metering._anchor_instant`` reads both shapes).
        # Independent of uuid_fidelity — each guard covers its own type.
        self.timestamptz_fidelity = timestamptz_fidelity
        # #1709/#1879: per-ORG mint lock — models the SQL `FOR NO KEY UPDATE`
        # on the `organizations` row that `recover_team_key`,
        # `session_key_mint` and `provision_api_key` all take. It is acquired
        # and released WITHIN one `rpc()` call, exactly like a real
        # transaction's row lock — so a production lane that split its
        # critical section across TWO rpc() calls would NOT be serialized here
        # and the concurrency tests would say so.
        import threading
        self._mint_org_locks: dict[str, threading.Lock] = {}
        self._mint_org_locks_guard = threading.Lock()
        # #1879 test hook: invoked INSIDE the emulated mint RPC while the org
        # lock is held (after the cap read, before the write). A test sets it
        # to force a DETERMINISTIC interleave instead of a flaky thread race.
        # None (default) = inert.
        self.mint_rendezvous = None
        # #1765: auth-side rows for user_identity_inventory/reserve_unlink
        # emulations (mirror auth.users + auth.identities shapes).
        self.auth_users: list[dict] = []
        self.auth_identities: list[dict] = []
        # #1765: serializes reserve_unlink check+insert (the real RPC's
        # partial unique index is the READ-COMMITTED backstop; the fake must
        # be atomic under the two-tab threading test).
        self._identity_lock = threading.Lock()
        # #4355: a conditional PATCH (the rotate CAS
        # ``UPDATE ... WHERE id = :id AND revoked_at IS NULL``) is ONE atomic
        # statement in Postgres — two concurrent statements serialize on the
        # row. The in-memory check-then-write below is NOT atomic under
        # threads (the `if _matches(...)` and the `r.update(...)` are separate
        # bytecodes a switch can land between), so two racing claims could
        # BOTH observe the row live and both report success — making a genuine
        # two-thread CAS test nondeterministic instead of red. Serialize the
        # write to model the statement the fake stands in for.
        self._patch_lock = threading.RLock()
        # #17666: thread-local MVCC staging overlay + per-agent lock for
        # `_rpc_patch_connected_agent_grant`, so concurrent readers never
        # observe uncommitted mutations, concurrent inserts into shared tables
        # are never erased on rollback, and same-agent RPCs serialize cleanly.
        self._tx_local = threading.local()
        self._agent_locks_guard = threading.Lock()
        self._agent_locks: dict[str, threading.RLock] = {}
        self._oauth_agent_locks: dict[tuple[str, str, str], threading.RLock] = {}
        # #2863: fault injectors, consumed in order (see fail_query/_take_fault).
        self._faults: list[dict] = []
        # #3025: SEAM-level RPC injectors (see fail_rpc). Kept separate from
        # `_faults` because an RPC is one round-trip that internally performs
        # several table calls — a fault at the seam and a fault inside it are
        # different failure events, and conflating them would make the
        # committed-then-lost-response path untestable.
        self._rpc_faults: list[dict] = []

    def seed(self, table: str, rows: list[dict]) -> "FakeControlPlane":  # noqa: UP037
        self.tables.setdefault(table, []).extend(rows)
        return self

    def rpc_value(self, fn: str, body: dict | None = None):
        """Scalar-returning RPC — the read counterpart of :meth:`rpc`
        (``SupabaseControlPlane.rpc_value``). #3825: ``metering_cohort_spend``
        is reached through this method, so a test that asserts the aggregate
        over a WINDOW needs it on the double; the RPC emulation in
        :meth:`_rpc_dispatch` already RETURNS the scalar, so this delegates and
        records the call exactly once in ``rpc_calls``.
        """
        return self.rpc(fn, body, representation=True)

    def _mint_org_lock(self, org_id: str):
        """Per-org mint lock (models the SQL `FOR NO KEY UPDATE` row lock)."""
        with self._mint_org_locks_guard:
            lock = self._mint_org_locks.get(org_id)
            if lock is None:
                import threading
                lock = threading.Lock()
                self._mint_org_locks[org_id] = lock
            return lock

    def _slot_rows(self, org_id: str, now, *,
                   exclude_bootstrap: bool = True) -> list[dict]:
        """#1879/#4550: the fake's ONE cap predicate — the rows
        `public.api_key_slot_count` would count.

        Non-revoked, non-expired, and (when `exclude_bootstrap`)
        created_via not bootstrap — NULL-TOLERANT so a legacy row with no
        created_via still COUNTS. Mirrors
        `quota._count_resource("api_keys")`.

        ⛔ #4550: this is the ONLY place the predicate is expressed. The
        `recover_team_key` emulation used to re-derive it inline and dropped
        the expiry arm, so the fake faithfully reproduced the RPC's own
        divergence — a second copy of a predicate is how one copy drifts.
        """
        from datetime import UTC, datetime
        now_dt = _as_dt(now) or datetime.now(UTC)
        rows: list[dict] = []
        for k in self.tables.get("api_keys", []):
            if k.get("org_id") != org_id or k.get("revoked_at") is not None:
                continue
            exp = _as_dt(k.get("expires_at"))
            if exp is not None and exp <= now_dt:
                continue
            if exclude_bootstrap and k.get("created_via") == "bootstrap":
                continue
            rows.append(k)
        return rows

    def _slot_count(self, org_id: str, now, *, exclude_bootstrap: bool = True) -> int:
        """#1879: the fake's SQL-side cap predicate — `api_key_slot_count`.

        Mirrors `quota._count_resource("api_keys")` / the migration's
        `public.api_key_slot_count`: non-revoked, non-expired, and (when
        `exclude_bootstrap`) created_via not bootstrap — NULL-TOLERANT so a
        legacy row with no created_via still COUNTS.
        """
        return len(self._slot_rows(org_id, now,
                                   exclude_bootstrap=exclude_bootstrap))

    def _claim_migrate_created_by(self, org_id: str, user_id: str) -> None:
        """#1765: claim attributes anon-/reg- created_by keys in the team to
        the claimer (parenthesized predicate parity — team-scoped)."""
        for k in self.tables.get("api_keys", []):
            cb = str(k.get("created_by") or "")
            if k.get("org_id") == org_id and (cb.startswith("anon-") or cb.startswith("reg-")):
                k["created_by"] = str(user_id)

    def _rpc_oauth_mint(self, fn: str, p: dict) -> dict:
        """#3025: the OAuth mint RPCs, ATOMIC over the in-memory rows.

        Both real functions are ONE Postgres transaction, so the emulation must be
        all-or-nothing too: every internal write goes through `self.query` (so a
        `fail_query` injector still fires at the same table/method boundary), and
        ANY raise restores the snapshotted rows. A fake that applied the writes
        incrementally would pass the atomicity drills without reproducing the real
        function's most important property, and every fault case built on it would
        be a silent false negative.

        The rollback restores the PRE-EXISTING dict objects IN PLACE (not by rebinding
        new copies), so a test holding a row reference — `row = cp.tables[...][0]` — sees
        the rolled-back state, exactly as a re-read from Postgres would. A transaction
        inside these functions only ever UPDATEs existing rows and APPENDs new ones, so
        restoring by index is exact.
        """
        import copy
        touched = ("oauth_codes", "oauth_refresh_tokens", "oauth_access_tokens", "agent_grants")
        oauth_lock = None
        if fn == "redeem_oauth_code":
            oauth_lock = self._oauth_agent_lock(
                p.get("p_org_id"), p.get("p_user_id"), p.get("p_client_id"))
        elif fn == "rotate_oauth_refresh":
            with self._patch_lock:
                prev_row = next(
                    (
                        r for r in self.tables.get("oauth_refresh_tokens", [])
                        if r.get("id") == p.get("p_prev_refresh_id")
                    ),
                    None,
                )
            if prev_row is not None:
                oauth_lock = self._oauth_agent_lock(
                    prev_row.get("org_id"),
                    prev_row.get("user_id"),
                    prev_row.get("client_id"),
                )
        lock_ctx = oauth_lock if oauth_lock is not None else contextlib.nullcontext()
        with lock_ctx:
            staged_tables: dict[str, list[dict]] = {}
            orig_refs: dict[str, dict[int, dict]] = {}
            with self._patch_lock:
                for tbl in touched:
                    committed = self.tables.setdefault(tbl, [])
                    copies: list[dict] = []
                    refs: dict[int, dict] = {}
                    for orig in committed:
                        dup = copy.deepcopy(orig)
                        copies.append(dup)
                        refs[id(dup)] = orig
                    staged_tables[tbl] = copies
                    orig_refs[tbl] = refs
            tx = {"tables": staged_tables, "orig_refs": orig_refs, "log": []}
            prev_tx = getattr(self._tx_local, "tx", None)
            self._tx_local.tx = tx
            try:
                if fn == "redeem_oauth_code":
                    res = self._rpc_redeem_oauth_code(p)
                else:
                    res = self._rpc_rotate_oauth_refresh(p)
            finally:
                self._tx_local.tx = prev_tx
            with self._patch_lock:
                for op, tbl, staged_row, payload in tx["log"]:
                    if op == "update":
                        target = tx["orig_refs"][tbl].get(id(staged_row))
                        if target is not None:
                            target.update(copy.deepcopy(payload))
                    elif op == "insert":
                        live_row = copy.deepcopy(staged_row)
                        self.tables.setdefault(tbl, []).append(live_row)
                        tx["orig_refs"][tbl][id(staged_row)] = live_row
            return res

    def _agent_lock(self, agent_id: str) -> threading.RLock:
        """Per-agent lock mirroring `pg_advisory_xact_lock(hashtextextended(p_agent_id, 0))`."""
        with self._agent_locks_guard:
            lock = self._agent_locks.get(agent_id)
            if lock is None:
                lock = threading.RLock()
                self._agent_locks[agent_id] = lock
            return lock

    def _oauth_agent_lock(
        self, org_id: object, user_id: object, client_id: object
    ) -> threading.RLock:
        """Shared per-OAuth-agent lock mirroring `public._oauth_agent_xact_lock`."""
        key = (str(org_id or ""), str(user_id or ""), str(client_id or ""))
        with self._agent_locks_guard:
            lock = self._oauth_agent_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._oauth_agent_locks[key] = lock
            return lock

    def _active_tx(self) -> dict | None:
        return getattr(self._tx_local, "tx", None)

    def _rpc_patch_connected_agent_grant(self, p: dict) -> dict:
        """Mirrors `public.patch_connected_agent_grant` (migration 20261229040000).

        Uses a per-agent lock (mirroring `pg_advisory_xact_lock`) plus the shared
        `_oauth_agent_lock` for OAuth agents, and a thread-local MVCC staging
        buffer committed atomically under `self._patch_lock`. Concurrent readers
        never observe uncommitted writes, and concurrent independent inserts are
        never erased by rollback or commit.
        """
        import copy

        agent_id = p["p_agent_id"]
        kind = p.get("p_credential_kind")
        touched = (
            "agent_grants",
            "api_keys",
            "oauth_access_tokens",
            "oauth_refresh_tokens",
            "audit_events",
        )
        oauth_lock = (
            self._oauth_agent_lock(
                p.get("p_org_id"), p.get("p_user_id"), p.get("p_client_id"))
            if kind == "oauth"
            else contextlib.nullcontext()
        )
        with self._agent_lock(agent_id), oauth_lock:
            staged_tables: dict[str, list[dict]] = {}
            orig_refs: dict[str, dict[int, dict]] = {}
            with self._patch_lock:
                for tbl in touched:
                    committed = self.tables.setdefault(tbl, [])
                    copies: list[dict] = []
                    refs: dict[int, dict] = {}
                    for orig in committed:
                        dup = copy.deepcopy(orig)
                        copies.append(dup)
                        refs[id(dup)] = orig
                    staged_tables[tbl] = copies
                    orig_refs[tbl] = refs
            tx = {"tables": staged_tables, "orig_refs": orig_refs, "log": []}
            prev_tx = getattr(self._tx_local, "tx", None)
            self._tx_local.tx = tx
            try:
                result = self._rpc_patch_connected_agent_grant_inner(p)
            finally:
                self._tx_local.tx = prev_tx

            # Atomic commit of ONLY this transaction's mutation log.
            with self._patch_lock:
                for op, tbl, staged_row, payload in tx["log"]:
                    if op == "update":
                        target = tx["orig_refs"][tbl].get(id(staged_row))
                        if target is not None:
                            target.update(copy.deepcopy(payload))
                    elif op == "insert":
                        if tbl == "audit_events":
                            ev_id = staged_row.get("id")
                            if ev_id is not None and any(
                                r.get("id") == ev_id
                                for r in self.tables.get("audit_events", [])
                            ):
                                continue
                        live_row = copy.deepcopy(staged_row)
                        self.tables.setdefault(tbl, []).append(live_row)
                        tx["orig_refs"][tbl][id(staged_row)] = live_row
            return result

    @staticmethod
    def _clamp_graph_scope_to_caps(scope: dict | None, caps: list[str]) -> dict:
        from tortoise import agent_permissions as ap
        norm = ap.normalize_graph_scope(scope)
        if norm["mode"] == "all":
            return {"mode": "all"}
        cap_set = set(caps)
        clamped: dict[str, list[str]] = {}
        for gid, acts in norm["graphs"].items():
            kept = [a for a in ap.ACTIONS if a in cap_set and a in acts]
            if kept:
                clamped[gid] = kept
        return ap.apply_space_ceiling(
            {"mode": "selected", "graphs": clamped}, None, norm.get("spaces"))

    def _rpc_patch_connected_agent_grant_inner(self, p: dict) -> dict:
        import copy

        from tortoise import agent_permissions as ap

        agent_id = p["p_agent_id"]
        org_id = p["p_org_id"]
        user_id = p["p_user_id"]
        kind = p["p_credential_kind"]
        client_id = p.get("p_client_id")
        key_id = p.get("p_key_id")
        label = p.get("p_label") or ""
        req_caps = list(ap.normalize_actions(p.get("p_capabilities") or []))
        graph_scope = p.get("p_graph_scope") or {"mode": "all"}
        status = p.get("p_status") or "active"
        now = p.get("p_now") or _now_iso()
        upd_caps = bool(p.get("p_update_capabilities", True))
        upd_scope = bool(p.get("p_update_graph_scope", True))
        upd_status = bool(p.get("p_update_status", True))
        clamp_explicit_scope = bool(p.get("p_clamp_explicit_scope", False))
        user_acts = set(ap.normalize_actions(
            p.get("p_user_actions") if p.get("p_user_actions") is not None else ap.ACTIONS))
        allow_extra_key_scopes = bool(p.get("p_allow_extra_key_scopes", True))
        revoke_cred = bool(p.get("p_revoke_credential", False))
        audit_event = p.get("p_audit_event")
        req_graph_actions = p.get("p_required_graph_actions")
        raw_initial_scope = p.get("p_initial_graph_scope")
        if raw_initial_scope is not None:
            initial_scope = copy.deepcopy(raw_initial_scope)
        elif upd_scope and not revoke_cred:
            initial_scope = {"mode": "all"}
        else:
            initial_scope = copy.deepcopy(graph_scope)

        if kind not in ("oauth", "api_key"):
            raise RuntimeError(f"invalid credential_kind: {kind!r}")
        if status not in ("active", "paused", "revoked"):
            raise RuntimeError(f"invalid grant status: {status!r}")

        grant_cols = [
            "agent_id", "org_id", "user_id", "credential_kind",
            "client_id", "key_id", "label", "capabilities",
            "graph_scope", "status", "created_at", "updated_at",
            "last_used_at", "revoked_at",
        ]
        existing = self.query(
            "agent_grants", select=grant_cols,
            filters=[("agent_id", "eq", agent_id)],
        )
        cur = existing[0] if existing else None

        if cur is not None and cur.get("status") == "revoked":
            if revoke_cred:
                return {
                    **dict(cur),
                    "already_revoked": True,
                    "audit_persisted": False,
                    "before": {
                        "capabilities": list(cur.get("capabilities") or []),
                        "graph_scope": copy.deepcopy(cur.get("graph_scope")),
                        "status": cur.get("status"),
                    },
                }
            raise RuntimeError(
                "Supabase control-plane RPC failed "
                f"(patch_connected_agent_grant): HTTP 400: agent_grant_revoked: {agent_id}"
            )

        def _persist_audit(saved_grant: dict, before_snap: dict, *, is_revoke: bool) -> bool:
            if not isinstance(audit_event, dict):
                return False
            detail = copy.deepcopy(audit_event.get("detail") or {})
            if is_revoke:
                detail["capabilities"] = list(saved_grant.get("capabilities") or [])
                detail["graph_scope"] = copy.deepcopy(saved_grant.get("graph_scope"))
            else:
                detail["before"] = copy.deepcopy(before_snap)
                detail["after"] = {
                    "capabilities": list(saved_grant.get("capabilities") or []),
                    "graph_scope": copy.deepcopy(saved_grant.get("graph_scope")),
                    "status": saved_grant.get("status"),
                }
            self.query(
                "audit_events", method="POST",
                json_body={
                    "id": audit_event.get("id"),
                    "org_id": org_id,
                    "actor_user_id": audit_event.get("actor_user_id"),
                    "operation": audit_event.get("operation"),
                    "resource_type": audit_event.get("resource_type"),
                    "resource_id": audit_event.get("resource_id"),
                    "ip_address": audit_event.get("ip_address"),
                    "user_agent": audit_event.get("user_agent"),
                    "detail": detail,
                    "created_at": now,
                },
            )
            return True

        # Revocation path (DELETE /v1/me/agents/{agent_id})
        if revoke_cred:
            if kind == "api_key":
                self.query(
                    "api_keys", method="PATCH",
                    filters=[("id", "eq", key_id), ("org_id", "eq", org_id),
                             ("revoked_at", "is", None)],
                    json_body={"revoked_at": now},
                )
            else:
                # Lock order matches SQL: refresh -> access
                for tbl in ("oauth_refresh_tokens", "oauth_access_tokens"):
                    self.query(
                        tbl, method="PATCH",
                        filters=[("user_id", "eq", user_id),
                                 ("org_id", "eq", org_id),
                                 ("client_id", "eq", client_id),
                                 ("revoked_at", "is", None)],
                        json_body={"revoked_at": now},
                    )
            if cur is not None:
                before_snap = {
                    "capabilities": list(cur.get("capabilities") or []),
                    "graph_scope": copy.deepcopy(cur.get("graph_scope")),
                    "status": cur.get("status"),
                }
                patched = self.query(
                    "agent_grants", method="PATCH", select=grant_cols,
                    filters=[("agent_id", "eq", agent_id)],
                    json_body={"status": "revoked", "updated_at": now, "revoked_at": now},
                )
                saved = dict(patched[0])
            else:
                before_snap = {
                    "capabilities": list(req_caps),
                    "graph_scope": copy.deepcopy(initial_scope),
                    "status": "active",
                }
                row = {
                    "agent_id": agent_id, "org_id": org_id, "user_id": user_id,
                    "credential_kind": kind, "client_id": client_id, "key_id": key_id,
                    "label": label, "capabilities": list(req_caps),
                    "graph_scope": copy.deepcopy(initial_scope), "status": "revoked",
                    "created_at": now, "updated_at": now, "last_used_at": None,
                    "revoked_at": now,
                }
                self.query("agent_grants", method="POST", json_body=row)
                saved = dict(row)
            audit_ok = _persist_audit(saved, before_snap, is_revoke=True)
            return {
                **saved,
                "already_revoked": False,
                "audit_persisted": audit_ok,
                "before": before_snap,
            }

        # PATCH path: lock credentials, validate against LOCKED state, and commit atomically.
        if kind == "api_key":
            krows = self.query(
                "api_keys",
                select=["id", "scopes", "delegation_depth", "revoked_at"],
                filters=[("id", "eq", key_id), ("org_id", "eq", org_id)],
            )
            if not krows or krows[0].get("revoked_at") is not None:
                raise RuntimeError(
                    f"api_keys PATCH matched 0 active rows for {key_id!r}"
                )
            krow = krows[0]
            cur_scopes = list(krow.get("scopes") or [])
            was_legacy = (krow.get("delegation_depth") is None) and (not cur_scopes)
            key_acts = set(ap.actions_from_api_scopes(
                cur_scopes, legacy_full_access=was_legacy))

            if cur is not None:
                before_snap = {
                    "capabilities": list(cur.get("capabilities") or []),
                    "graph_scope": copy.deepcopy(cur.get("graph_scope")),
                    "status": cur.get("status"),
                }
                base_caps = set(ap.normalize_actions(cur.get("capabilities") or []))
            else:
                base_caps = set(key_acts)
                before_snap = {
                    "capabilities": [a for a in ap.ACTIONS if a in base_caps],
                    "graph_scope": copy.deepcopy(initial_scope),
                    "status": "active",
                }

            if upd_caps:
                if set(req_caps) - user_acts:
                    raise RuntimeError(
                        "Supabase control-plane RPC failed "
                        f"(patch_connected_agent_grant): HTTP 400: user_capabilities_exceeded: {agent_id}"
                    )
                if set(req_caps) - key_acts:
                    raise RuntimeError(
                        "Supabase control-plane RPC failed "
                        f"(patch_connected_agent_grant): HTTP 400: api_key_scope_exceeded: {agent_id}"
                    )
                final_caps = list(req_caps)
            else:
                eff = base_caps & user_acts & key_acts
                if "write" in eff and "read" not in eff:
                    eff.discard("write")
                final_caps = [a for a in ap.ACTIONS if a in eff]

            cur_deleg = krow.get("delegation_depth")
            new_deleg = cur_deleg
            raw_extras = [
                s for s in cur_scopes
                if isinstance(s, str) and s and s not in ap.DATA_ACTION_API_SCOPES
            ]
            kept_extras = raw_extras if allow_extra_key_scopes else []
            if (not upd_caps and set(final_caps) == key_acts
                    and kept_extras == raw_extras):
                new_key_scopes = list(cur_scopes)
            elif (was_legacy and final_caps == ["read", "write", "delete"]
                  and not kept_extras):
                new_key_scopes = []
            else:
                new_key_scopes = ap.api_scopes_for_actions(final_caps) + kept_extras
                # #17846: Narrowing a non-delegated key (`delegation_depth is None`)
                # to empty scopes (`[]`) must stamp `delegation_depth = 0` so
                # `(None, [])` never reclassifies the key as `legacy_full_access`.
                if new_deleg is None and not new_key_scopes:
                    new_deleg = 0
            if new_key_scopes != cur_scopes or new_deleg != cur_deleg:
                patched_keys = self.query(
                    "api_keys", method="PATCH", select=["id"],
                    filters=[("id", "eq", key_id), ("org_id", "eq", org_id),
                             ("revoked_at", "is", None)],
                    json_body={
                        "scopes": new_key_scopes,
                        "delegation_depth": new_deleg,
                    },
                )
                if not patched_keys:
                    raise RuntimeError(
                        f"api_keys PATCH matched 0 active rows for {key_id!r}"
                    )
        else:
            now_dt = ap._parse_ts(now) or _utcnow()
            live_rt: list[dict] = []
            live_at: list[dict] = []
            live_union: set[str] = set()
            for tbl, bucket in (
                ("oauth_refresh_tokens", live_rt),
                ("oauth_access_tokens", live_at),
            ):
                trows = self.query(
                    tbl,
                    select=["id", "scope", "expires_at", "revoked_at"],
                    filters=[("user_id", "eq", user_id),
                             ("org_id", "eq", org_id),
                             ("client_id", "eq", client_id),
                             ("revoked_at", "is", None)],
                    order="id.asc",
                )
                for trow in sorted(trows, key=lambda r: str(r.get("id") or "")):
                    if ap._row_is_live(trow, now_dt):
                        bucket.append(trow)
                        live_union |= set(ap.actions_from_oauth_scope(trow.get("scope")))
            has_live_tokens = bool(live_rt or live_at)

            if cur is not None:
                before_snap = {
                    "capabilities": list(cur.get("capabilities") or []),
                    "graph_scope": copy.deepcopy(cur.get("graph_scope")),
                    "status": cur.get("status"),
                }
                base_caps = set(ap.normalize_actions(cur.get("capabilities") or []))
            else:
                base_caps = set(live_union) if has_live_tokens else set(req_caps)
                before_snap = {
                    "capabilities": [a for a in ap.ACTIONS if a in base_caps],
                    "graph_scope": copy.deepcopy(initial_scope),
                    "status": "active",
                }

            if upd_caps:
                if set(req_caps) - user_acts:
                    raise RuntimeError(
                        "Supabase control-plane RPC failed "
                        f"(patch_connected_agent_grant): HTTP 400: user_capabilities_exceeded: {agent_id}"
                    )
                final_caps = list(req_caps)
            else:
                eff = base_caps & user_acts
                if has_live_tokens:
                    eff &= live_union
                if "write" in eff and "read" not in eff:
                    eff.discard("write")
                final_caps = [a for a in ap.ACTIONS if a in eff]

            for tbl, bucket in (
                ("oauth_refresh_tokens", live_rt),
                ("oauth_access_tokens", live_at),
            ):
                for trow in bucket:
                    prev_scope = str(trow.get("scope") or "")
                    tok_caps = set(ap.actions_from_oauth_scope(prev_scope))
                    if upd_caps:
                        target_caps = list(final_caps)
                    else:
                        t_eff = tok_caps & set(final_caps)
                        if "write" in t_eff and "read" not in t_eff:
                            t_eff.discard("write")
                        if t_eff == tok_caps:
                            continue
                        target_caps = [a for a in ap.ACTIONS if a in t_eff]
                    keep_offline = "offline_access" in prev_scope.split()
                    new_tok_scope = ap.oauth_scope_for_actions(
                        target_caps, keep_offline=keep_offline)
                    if new_tok_scope != prev_scope:
                        tid = trow.get("id")
                        patched_tok = self.query(
                            tbl, method="PATCH", select=["id"],
                            filters=[("id", "eq", tid),
                                     ("user_id", "eq", user_id),
                                     ("org_id", "eq", org_id)],
                            json_body={"scope": new_tok_scope},
                        )
                        if not patched_tok:
                            raise RuntimeError(
                                f"{tbl} PATCH matched 0 rows for {tid!r}"
                            )

        # Resolve graph_scope against the LOCKED row and final_caps.
        if upd_scope:
            norm_req_scope = ap.normalize_graph_scope(graph_scope)
            if not upd_caps and not clamp_explicit_scope:
                cap_set = set(final_caps)
                if (isinstance(req_graph_actions, (list, tuple, set))
                        and set(req_graph_actions) - cap_set):
                    raise RuntimeError(
                        "Supabase control-plane RPC failed "
                        f"(patch_connected_agent_grant): HTTP 400: graph_actions_exceed_capabilities: {agent_id}"
                    )
                if norm_req_scope["mode"] == "selected":
                    for acts in norm_req_scope["graphs"].values():
                        if set(acts) - cap_set:
                            raise RuntimeError(
                                "Supabase control-plane RPC failed "
                                f"(patch_connected_agent_grant): HTTP 400: graph_actions_exceed_capabilities: {agent_id}"
                            )
            final_scope = self._clamp_graph_scope_to_caps(norm_req_scope, final_caps)
        elif cur is not None:
            final_scope = self._clamp_graph_scope_to_caps(cur.get("graph_scope"), final_caps)
        else:
            final_scope = self._clamp_graph_scope_to_caps(initial_scope, final_caps)

        final_status = status if upd_status else ((cur or {}).get("status") or status)
        if cur is not None:
            patch_body: dict = {
                "capabilities": list(final_caps),
                "graph_scope": final_scope,
                "status": final_status,
                "updated_at": now,
            }
            if upd_status:
                patch_body["revoked_at"] = now if final_status == "revoked" else None
            patched = self.query(
                "agent_grants", method="PATCH", select=grant_cols,
                filters=[("agent_id", "eq", agent_id)],
                json_body=patch_body,
            )
            if not patched:
                raise RuntimeError(
                    f"agent_grants PATCH matched 0 rows for {agent_id!r}"
                )
            saved = dict(patched[0])
        else:
            row = {
                "agent_id": agent_id, "org_id": org_id, "user_id": user_id,
                "credential_kind": kind, "client_id": client_id, "key_id": key_id,
                "label": label, "capabilities": list(final_caps),
                "graph_scope": final_scope, "status": final_status,
                "created_at": now, "updated_at": now, "last_used_at": None,
                "revoked_at": now if final_status == "revoked" else None,
            }
            self.query("agent_grants", method="POST", json_body=row)
            saved = dict(row)

        audit_ok = _persist_audit(saved, before_snap, is_revoke=False)
        return {
            **saved,
            "already_revoked": False,
            "audit_persisted": audit_ok,
            "before": before_snap,
        }

    def _rpc_get_oauth_clients_by_ids(self, p: dict) -> list[dict]:
        """Mirrors `public.get_oauth_clients_by_ids` (migration 20261229040000)."""
        wanted = {
            cid for cid in (p.get("p_client_ids") or [])
            if isinstance(cid, str) and cid
        }
        if not wanted:
            return []
        cols = (
            "id", "client_name", "redirect_uris", "grant_types",
            "response_types", "token_endpoint_auth_method",
            "scope", "created_at", "revoked_at",
        )
        with self._patch_lock:
            rows = [
                {col: r.get(col) for col in cols}
                for r in self.tables.get("oauth_clients", [])
                if r.get("id") in wanted and r.get("revoked_at") is None
            ]
        rows.sort(key=lambda r: str(r.get("id") or ""))
        return rows

    def _rpc_redeem_oauth_code(self, p: dict) -> dict:
        """Mirrors `public.redeem_oauth_code` (migrations 20261013000002 + 20261229040000 + 20261229050000)."""
        from tortoise import agent_permissions as ap

        matching_grants = sorted(
            self.query(
                "agent_grants",
                select=["agent_id", "status", "capabilities"],
                filters=[("org_id", "eq", p["p_org_id"]),
                         ("user_id", "eq", p["p_user_id"]),
                         ("credential_kind", "eq", "oauth"),
                         ("client_id", "eq", p["p_client_id"])],
            ),
            key=lambda r: r.get("agent_id") or "",
        )
        grant = matching_grants[0] if matching_grants else None
        burn_filters = [
            ("id", "eq", p["p_code_id"]),
            ("code_hash", "eq", p["p_code_hash"]),
            ("client_id", "eq", p["p_client_id"]),
            ("user_id", "eq", p["p_user_id"]),
            ("org_id", "eq", p["p_org_id"]),
            ("used_at", "is", None),
            ("redemption_state", "eq", "unclaimed"),
            ("expires_at", "gt", p["p_now"]),
        ]
        burn_body = {
            "used_at": p["p_now"],
            "redemption_state": "burned",
            "redemption_id": p["p_redemption_id"],
            "redemption_settled_at": p["p_now"],
            "redemption_note": "terminal",
        }
        if grant is not None and grant.get("status") == "revoked":
            burned = self.query(
                "oauth_codes", method="PATCH", select=["id"],
                filters=burn_filters, json_body=burn_body)
            return {"status": "burned" if burned else "not_claimable"}

        mint_scope = p["p_scope"]
        if grant is not None and not p.get("p_burn"):
            code_caps = ap.actions_from_oauth_scope(mint_scope)
            if code_caps:
                # `_normalize_agent_actions` FILTERS an unknown element out of the
                # stored jsonb array (`WHERE elem = ANY(v_order)`) instead of raising,
                # so the mirror must not raise where SQL clamps.
                raw_caps = grant.get("capabilities")
                known_caps = (
                    [c for c in raw_caps
                     if isinstance(c, str) and c in ap.ACTION_SET]
                    if isinstance(raw_caps, list) else []
                )
                grant_caps = ap.normalize_actions(known_caps)
                if not code_caps.issubset(grant_caps):
                    clamped = [a for a in ap.ACTIONS
                               if a in code_caps and a in grant_caps]
                    if not clamped:
                        burned = self.query(
                            "oauth_codes", method="PATCH", select=["id"],
                            filters=burn_filters, json_body=burn_body)
                        return {"status": "burned" if burned else "not_claimable"}
                    keep_offline = "offline_access" in mint_scope.split()
                    mint_scope = ap.oauth_scope_for_actions(
                        clamped, keep_offline=keep_offline)

        claimed = self.query(
            "oauth_codes", method="PATCH",
            select=["id", "used_at", "redemption_state", "redemption_id"],
            filters=[("id", "eq", p["p_code_id"]),
                     ("code_hash", "eq", p["p_code_hash"]),
                     ("client_id", "eq", p["p_client_id"]),
                     # The identity predicates are part of the REAL CAS too
                     # (migration: `AND user_id = p_user_id AND org_id = p_org_id`).
                     # Omitting them here was inert while the caller always passes
                     # identity read from the same row — but a double that accepts
                     # what production refuses is the false-green class the
                     # `Prefer` transport model exists to close.
                     ("user_id", "eq", p["p_user_id"]),
                     ("org_id", "eq", p["p_org_id"]),
                     ("used_at", "is", None),
                     ("redemption_state", "eq", "unclaimed"),
                     ("expires_at", "gt", p["p_now"])],
            json_body={"used_at": p["p_now"],
                       "redemption_state": "claimed",
                       "redemption_id": p["p_redemption_id"],
                       "redemption_settled_at": None,
                       "redemption_note": None})
        if not claimed:
            return {"status": "not_claimable"}
        if p.get("p_burn"):
            # The caller-detected refusal: claimed, then recorded terminal, in the
            # SAME transaction, with NO token row inserted.
            self.query("oauth_codes", method="PATCH", select=["id"],
                       filters=[("id", "eq", p["p_code_id"])],
                       json_body={"redemption_state": "burned",
                                  "redemption_settled_at": p["p_now"],
                                  "redemption_note": "terminal"})
            return {"status": "burned"}
        self.query("oauth_refresh_tokens", method="POST", json_body={
            "id": p["p_refresh_id"], "token_hash": p["p_refresh_hash"],
            "client_id": p["p_client_id"], "user_id": p["p_user_id"],
            "org_id": p["p_org_id"], "scope": mint_scope,
            "expires_at": p["p_refresh_expires_at"], "revoked_at": None,
            "rotated_from": None, "created_at": p["p_now"],
            "code_id": p["p_code_id"]})
        self.query("oauth_access_tokens", method="POST", json_body={
            "id": p["p_access_id"], "token_hash": p["p_access_hash"],
            "client_id": p["p_client_id"], "user_id": p["p_user_id"],
            "org_id": p["p_org_id"], "scope": mint_scope,
            "expires_at": p["p_access_expires_at"], "revoked_at": None,
            "refresh_token_id": p["p_refresh_id"], "created_at": p["p_now"],
            "code_id": p["p_code_id"]})
        return {"status": "minted", "scope": mint_scope}

    def _rpc_rotate_oauth_refresh(self, p: dict) -> dict:
        """Mirrors `public.rotate_oauth_refresh` (migration 20261013000002)."""
        claimed = self.query(
            "oauth_refresh_tokens", method="PATCH",
            select=["id", "client_id", "user_id", "org_id", "scope", "code_id"],
            filters=[("id", "eq", p["p_prev_refresh_id"]),
                     ("revoked_at", "is", None)],
            json_body={"revoked_at": p["p_now"]})
        if not claimed:
            return {"status": "not_claimable"}
        prev = claimed[0]
        self.query("oauth_refresh_tokens", method="POST", json_body={
            "id": p["p_refresh_id"], "token_hash": p["p_refresh_hash"],
            "client_id": prev.get("client_id"), "user_id": prev.get("user_id"),
            "org_id": prev.get("org_id"), "scope": prev.get("scope"),
            "expires_at": p["p_refresh_expires_at"], "revoked_at": None,
            "rotated_from": p["p_prev_refresh_id"], "created_at": p["p_now"],
            "code_id": prev.get("code_id")})
        self.query("oauth_access_tokens", method="POST", json_body={
            "id": p["p_access_id"], "token_hash": p["p_access_hash"],
            "client_id": prev.get("client_id"), "user_id": prev.get("user_id"),
            "org_id": prev.get("org_id"), "scope": prev.get("scope"),
            "expires_at": p["p_access_expires_at"], "revoked_at": None,
            "refresh_token_id": p["p_refresh_id"], "created_at": p["p_now"],
            "code_id": prev.get("code_id")})
        # The PREVIOUS family's live access rows (by `refresh_token_id`, so the
        # row just inserted — which points at the NEW id — is untouched).
        self.query("oauth_access_tokens", method="PATCH",
                   filters=[("refresh_token_id", "eq", p["p_prev_refresh_id"]),
                            ("revoked_at", "is", None)],
                   json_body={"revoked_at": p["p_now"]})
        return {"status": "rotated",
                "client_id": prev.get("client_id"),
                "user_id": prev.get("user_id"),
                "org_id": prev.get("org_id"),
                "scope": prev.get("scope"),
                "code_id": prev.get("code_id")}

    def _rpc_memory_consolidation_claim(self, p: dict) -> dict:
        # #17642/#17645 — mirrors public.claim_memory_consolidation_window
        # (migration 20261229000000): acquisition creates/claims a due row,
        # renewal-only (p_renew_only=true) extends ONLY the same live token +
        # owner + identity with an UNEXPIRED lease without creating a row.
        import math
        with self._patch_lock:
            def _s(name):
                v = p.get(name)
                return v.strip() if isinstance(v, str) else ""
            org_id = _s("p_org_id")
            graph_id = _s("p_graph_id")
            graph_namespace = _s("p_graph_namespace")
            worker_id = _s("p_worker_id")
            claim_token = _s("p_claim_token")
            ttl = p.get("p_ttl_seconds", 300)
            window = p.get("p_window_seconds", 86400)
            raw_now = p.get("p_now")
            renew_only = bool(p.get("p_renew_only", False))
            if not org_id:
                return {"claimed": False, "reason": "missing_org_id"}
            if not graph_id:
                return {"claimed": False, "reason": "missing_graph_id"}
            if not graph_namespace:
                return {"claimed": False, "reason": "missing_graph_namespace"}
            if not worker_id:
                return {"claimed": False, "reason": "missing_worker_id"}
            if not claim_token:
                return {"claimed": False, "reason": "missing_claim_token"}
            if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > 3600:
                return {"claimed": False, "reason": "invalid_ttl_seconds"}
            if isinstance(window, bool) or not isinstance(window, int) or window < 60 or window > 2678400:
                return {"claimed": False, "reason": "invalid_window_seconds"}
            now_dt = _ts(raw_now) if raw_now is not None else _utcnow()
            now_iso = now_dt.isoformat()
            org = next(
                (o for o in self.tables.get("organizations", [])
                 if o.get("id") == org_id
                 and o.get("deleted_at") is None),
                None,
            )
            if org is None:
                return {"claimed": False, "reason": "graph_unlisted"}
            listed = next(
                (g for g in self.tables.get("graphs", [])
                 if g.get("id") == graph_id
                 and g.get("org_id") == org_id
                 and g.get("kind") == "default"
                 and g.get("status") == "active"
                 and g.get("deleted_at") is None),
                None,
            )
            if listed is None:
                return {"claimed": False, "reason": "graph_unlisted"}
            if listed.get("namespace") != graph_namespace:
                return {
                    "claimed": False,
                    "reason": "identity_mismatch",
                    "listed_graph_namespace": listed.get("namespace"),
                }
            rows = self.tables.setdefault("memory_consolidation_schedule", [])
            row = next(
                (r for r in rows
                 if r.get("org_id") == org_id and r.get("graph_id") == graph_id),
                None,
            )
            if renew_only:
                # Renewal only: no row creation, no acquisition.
                if row is None:
                    return {"claimed": False, "renewed": False,
                            "reason": "not_claimed"}
                if row.get("graph_namespace") != graph_namespace:
                    return {"claimed": False, "renewed": False,
                            "reason": "identity_mismatch",
                            "stored_graph_namespace": row.get("graph_namespace")}
                if (row.get("claim_token") is None
                        or row.get("claim_token") != claim_token
                        or row.get("claimed_by") != worker_id):
                    return {"claimed": False, "renewed": False,
                            "reason": "stale_claim"}
                lease_exp = row.get("lease_expires_at")
                if lease_exp is None or _ts(lease_exp) <= now_dt:
                    return {"claimed": False, "renewed": False,
                            "reason": "lease_expired",
                            "lease_expires_at": lease_exp}
                row["lease_expires_at"] = (
                    now_dt + timedelta(seconds=ttl)).isoformat()
                row["window_seconds"] = window
                row["updated_at"] = now_iso
                return {
                    "claimed": True,
                    "renewed": True,
                    "reason": "renewed",
                    "claim_token": claim_token,
                    "lease_expires_at": row["lease_expires_at"],
                    "due_at": row["due_at"],
                    "coalesced_windows": int(row.get("coalesced_windows") or 0),
                    "attempt": int(row.get("attempts") or 0),
                    "graph_namespace": row["graph_namespace"],
                }
            if row is None:
                row = {
                    "org_id": org_id,
                    "graph_id": graph_id,
                    "graph_namespace": graph_namespace,
                    "due_at": now_iso,
                    "observation_due_at": now_iso,
                    "window_seconds": window,
                    "claim_token": None,
                    "claimed_by": None,
                    "lease_expires_at": None,
                    "attempts": 0,
                    "coalesced_windows": 0,
                    "last_outcome": None,
                    "last_outcome_at": None,
                    "last_error_class": None,
                    "last_attempt_at": None,
                    "last_completed_at": None,
                    "last_applied": False,
                    "overdue_flagged_at": None,
                    "overdue_owner": None,
                    "overdue_count": 0,
                    "updated_at": now_iso,
                }
                rows.append(row)
            if row.get("graph_namespace") != graph_namespace:
                return {
                    "claimed": False,
                    "reason": "identity_mismatch",
                    "stored_graph_namespace": row.get("graph_namespace"),
                }
            # Acquisition never renews — a live lease (any token) is held.
            lease_exp = row.get("lease_expires_at")
            if lease_exp is not None and _ts(lease_exp) > now_dt:
                return {
                    "claimed": False,
                    "reason": "lease_held",
                    "lease_expires_at": lease_exp,
                    "claimed_by": row.get("claimed_by"),
                }
            due_dt = _ts(row.get("due_at"))
            if due_dt > now_dt:
                return {"claimed": False, "reason": "not_due", "due_at": row.get("due_at")}
            coalesced = min(
                1000000,
                max(0, math.floor((now_dt - due_dt).total_seconds() / window)),
            )
            if row.get("observation_due_at") is None:
                row["observation_due_at"] = row.get("due_at")
            row["claim_token"] = claim_token
            row["claimed_by"] = worker_id
            row["lease_expires_at"] = (
                now_dt + timedelta(seconds=ttl)).isoformat()
            row["attempts"] = int(row.get("attempts") or 0) + 1
            row["coalesced_windows"] = coalesced
            row["window_seconds"] = window
            row["last_attempt_at"] = now_iso
            row["updated_at"] = now_iso
            return {
                "claimed": True,
                "reason": "claimed",
                "claim_token": claim_token,
                "lease_expires_at": row["lease_expires_at"],
                "due_at": row["due_at"],
                "coalesced_windows": coalesced,
                "attempt": row["attempts"],
                "graph_namespace": row["graph_namespace"],
            }

    def _rpc_memory_consolidation_complete(self, p: dict) -> dict:
        # #17642 (#16956) — mirrors public.complete_memory_consolidation_window:
        # fenced on the current claim token; stale/replaced tokens refused with
        # no row change; identity mismatch clears the claim; outcomes recorded
        # separately from last_applied.
        from tortoise.supabase_control import MEMORY_CONSOLIDATION_OUTCOMES
        with self._patch_lock:
            def _s(name):
                v = p.get(name)
                return v.strip() if isinstance(v, str) else ""
            org_id = _s("p_org_id")
            graph_id = _s("p_graph_id")
            graph_namespace = _s("p_graph_namespace")
            claim_token = _s("p_claim_token")
            outcome = p.get("p_outcome")
            error_class = p.get("p_error_class")
            window = p.get("p_window_seconds", 86400)
            retry = p.get("p_retry_seconds")
            applied = bool(p.get("p_applied", False))
            raw_now = p.get("p_now")
            if not org_id:
                return {"completed": False, "reason": "missing_org_id"}
            if not graph_id:
                return {"completed": False, "reason": "missing_graph_id"}
            if not graph_namespace:
                return {"completed": False, "reason": "missing_graph_namespace"}
            if not claim_token:
                return {"completed": False, "reason": "missing_claim_token"}
            if outcome not in MEMORY_CONSOLIDATION_OUTCOMES:
                return {"completed": False, "reason": "invalid_outcome"}
            if isinstance(window, bool) or not isinstance(window, int) or window < 60 or window > 2678400:
                return {"completed": False, "reason": "invalid_window_seconds"}
            if retry is not None and (
                    isinstance(retry, bool) or not isinstance(retry, int)
                    or retry < 1 or retry > 2678400):
                return {"completed": False, "reason": "invalid_retry_seconds"}
            now_dt = _ts(raw_now) if raw_now is not None else _utcnow()
            now_iso = now_dt.isoformat()
            org = next(
                (o for o in self.tables.get("organizations", [])
                 if o.get("id") == org_id
                 and o.get("deleted_at") is None),
                None,
            )
            if org is None:
                return {"completed": False, "reason": "graph_unlisted"}
            listed = next(
                (g for g in self.tables.get("graphs", [])
                 if g.get("id") == graph_id
                 and g.get("org_id") == org_id
                 and g.get("kind") == "default"
                 and g.get("status") == "active"
                 and g.get("deleted_at") is None),
                None,
            )
            if listed is None:
                return {"completed": False, "reason": "graph_unlisted"}
            listed_namespace = listed.get("namespace")
            rows = self.tables.setdefault("memory_consolidation_schedule", [])
            row = next(
                (r for r in rows
                 if r.get("org_id") == org_id and r.get("graph_id") == graph_id),
                None,
            )
            if row is None:
                return {"completed": False, "reason": "not_claimed"}
            if row.get("claim_token") is None or row.get("claim_token") != claim_token:
                return {
                    "completed": False,
                    "reason": "stale_claim",
                    "outcome_ignored": True,
                }
            if (row.get("graph_namespace") != graph_namespace
                    or listed_namespace != graph_namespace):
                row["claim_token"] = None
                row["claimed_by"] = None
                row["lease_expires_at"] = None
                row["updated_at"] = now_iso
                return {"completed": False, "reason": "identity_mismatch"}
            lease_exp = row.get("lease_expires_at")
            if lease_exp is None or _ts(lease_exp) <= now_dt:
                return {"completed": False, "reason": "lease_expired",
                        "outcome_ignored": True}
            retry_seconds = retry if retry is not None else window
            next_due = now_dt + timedelta(seconds=retry_seconds)
            completed = outcome in ("completed_empty", "completed_observed")
            previous_due = row.get("due_at")
            row["claim_token"] = None
            row["claimed_by"] = None
            row["lease_expires_at"] = None
            row["due_at"] = next_due.isoformat()
            if completed:
                row["observation_due_at"] = (
                    now_dt + timedelta(seconds=window)).isoformat()
            elif row.get("observation_due_at") is None:
                row["observation_due_at"] = previous_due
            row["window_seconds"] = window
            row["last_outcome"] = outcome
            row["last_outcome_at"] = now_iso
            row["last_error_class"] = error_class
            row["last_applied"] = applied
            if outcome in ("completed_empty", "completed_observed", "capped"):
                row["attempts"] = 0
            if completed:
                row["last_completed_at"] = now_iso
            row["updated_at"] = now_iso
            return {
                "completed": True,
                "outcome": outcome,
                "next_due_at": row["due_at"],
                "attempts": row["attempts"],
                "last_completed_at": row.get("last_completed_at"),
                "applied": applied,
            }

    def _rpc_memory_consolidation_overdue(self, p: dict) -> dict:
        # #17644 (#16956) — mirrors public.flag_memory_consolidation_overdue
        # (migration 20261229010000): refusals, observed-in-window refusal,
        # durable owner/count and the once-per-window throttle.
        with self._patch_lock:
            def _s(name):
                v = p.get(name)
                return v.strip() if isinstance(v, str) else ""
            org_id = _s("p_org_id")
            graph_id = _s("p_graph_id")
            graph_namespace = _s("p_graph_namespace")
            owner = _s("p_owner")
            window = p.get("p_window_seconds", 86400)
            raw_now = p.get("p_now")
            if not org_id:
                return {"flagged": False, "reason": "missing_org_id"}
            if not graph_id:
                return {"flagged": False, "reason": "missing_graph_id"}
            if not graph_namespace:
                return {"flagged": False, "reason": "missing_graph_namespace"}
            if not owner:
                return {"flagged": False, "reason": "missing_owner"}
            if isinstance(window, bool) or not isinstance(window, int) or window < 60 or window > 2678400:
                return {"flagged": False, "reason": "invalid_window_seconds"}
            now_dt = _ts(raw_now) if raw_now is not None else _utcnow()
            now_iso = now_dt.isoformat()
            org = next(
                (o for o in self.tables.get("organizations", [])
                 if o.get("id") == org_id
                 and o.get("deleted_at") is None),
                None,
            )
            if org is None:
                return {"flagged": False, "reason": "not_eligible"}
            listed = next(
                (g for g in self.tables.get("graphs", [])
                 if g.get("id") == graph_id
                 and g.get("org_id") == org_id
                 and g.get("kind") == "default"
                 and g.get("status") == "active"
                 and g.get("deleted_at") is None),
                None,
            )
            if listed is None:
                return {"flagged": False, "reason": "not_eligible"}
            if listed.get("namespace") != graph_namespace:
                return {"flagged": False, "reason": "identity_mismatch",
                        "listed_graph_namespace": listed.get("namespace")}
            rows = self.tables.setdefault("memory_consolidation_schedule", [])
            row = next(
                (r for r in rows
                 if r.get("org_id") == org_id and r.get("graph_id") == graph_id),
                None,
            )
            if row is None:
                return {"flagged": False, "reason": "not_scheduled"}
            if row.get("graph_namespace") != graph_namespace:
                return {"flagged": False, "reason": "identity_mismatch"}
            lease_exp = row.get("lease_expires_at")
            if lease_exp is not None and _ts(lease_exp) > now_dt:
                return {"flagged": False, "reason": "lease_held"}
            window_start = now_dt - timedelta(seconds=window)
            last_outcome_at = row.get("last_outcome_at")
            # #17957: only a successful observation in the trailing window is
            # coverage; failed/unavailable/capped attempts never suppress it.
            if (row.get("last_outcome") in ("completed_empty", "completed_observed")
                    and last_outcome_at is not None
                    and _ts(last_outcome_at) > window_start):
                return {"flagged": False, "reason": "observed_in_window",
                        "last_outcome": row.get("last_outcome")}
            due_raw = row.get("due_at")
            obs_due_raw = row.get("observation_due_at")
            if obs_due_raw is not None:
                deadline_dt = _ts(obs_due_raw)
            elif row.get("last_completed_at") is not None:
                deadline_dt = (_ts(row["last_completed_at"])
                               + timedelta(seconds=window))
            else:
                anchor = next(
                    (r for r in self.tables.get(
                        "memory_consolidation_eligibility", [])
                     if r.get("org_id") == org_id
                     and r.get("graph_id") == graph_id
                     and r.get("graph_namespace") == graph_namespace
                     and r.get("first_seen_at") is not None),
                    None)
                if anchor is not None:
                    deadline_dt = _ts(anchor["first_seen_at"])
                elif due_raw is not None:
                    deadline_dt = _ts(due_raw)
                else:
                    deadline_dt = None
            overdue_after = (
                (deadline_dt + timedelta(seconds=window)).isoformat()
                if deadline_dt is not None else None)
            observation_due_at = (
                deadline_dt.isoformat() if deadline_dt is not None else None)
            if deadline_dt is not None and deadline_dt > window_start:
                return {"flagged": False, "reason": "not_yet_overdue",
                        "due_at": due_raw,
                        "observation_due_at": observation_due_at,
                        "overdue_after": overdue_after}
            due_dt = _ts(due_raw) if due_raw is not None else None
            next_retry_at = (
                due_raw if due_dt is not None and due_dt > now_dt
                else now_iso)
            flagged_at = row.get("overdue_flagged_at")
            if flagged_at is not None and _ts(flagged_at) > window_start:
                return {"flagged": False, "reason": "already_flagged",
                        "overdue": True,
                        "overdue_count": int(row.get("overdue_count") or 0),
                        "owner": row.get("overdue_owner"),
                        "observation_due_at": observation_due_at,
                        "overdue_after": overdue_after,
                        "next_retry_at": next_retry_at}
            row["overdue_flagged_at"] = now_iso
            row["overdue_owner"] = owner
            row["overdue_count"] = int(row.get("overdue_count") or 0) + 1
            row["updated_at"] = now_iso
            return {"flagged": True, "overdue": True,
                    "overdue_count": row["overdue_count"],
                    "owner": owner,
                    "observation_due_at": observation_due_at,
                    "overdue_after": overdue_after,
                    "next_retry_at": next_retry_at}

    def _rpc_memory_consolidation_cursor_advance(self, p: dict) -> dict:
        # #17643/#17645 — mirrors public.advance_memory_consolidation_sweep_cursor
        # (migration 20261229020000): CAS on the expected cursor; the singleton
        # row is created on first advance.
        with self._patch_lock:
            def _s(name):
                v = p.get(name)
                return v.strip() if isinstance(v, str) else ""
            after_org = _s("p_after_org_id")
            after_graph = _s("p_after_graph_id")
            exp_org = p.get("p_expected_org_id")
            exp_graph = p.get("p_expected_graph_id")
            raw_now = p.get("p_now")
            if not after_org or not after_graph:
                return {"advanced": False, "reason": "missing_cursor_key"}
            if (exp_org is None) != (exp_graph is None):
                return {"advanced": False, "reason": "invalid_expected_cursor"}
            now_dt = _ts(raw_now) if raw_now is not None else _utcnow()
            rows = self.tables.setdefault("memory_consolidation_sweep_cursor", [])
            row = next((r for r in rows if r.get("id") == "global"), None)
            if row is None:
                if exp_org is not None or exp_graph is not None:
                    # Expected cursor is absent: cursor moved away, never seed.
                    return {"advanced": False, "reason": "cursor_moved",
                            "after_org_id": None, "after_graph_id": None}
                rows.append({
                    "id": "global",
                    "after_org_id": after_org,
                    "after_graph_id": after_graph,
                    "updated_at": now_dt.isoformat(),
                })
                return {"advanced": True, "after_org_id": after_org,
                        "after_graph_id": after_graph}
            if (row.get("after_org_id") != exp_org
                    or row.get("after_graph_id") != exp_graph):
                return {"advanced": False, "reason": "cursor_moved",
                        "after_org_id": row.get("after_org_id"),
                        "after_graph_id": row.get("after_graph_id")}
            if (row.get("after_org_id") == after_org
                    and row.get("after_graph_id") == after_graph):
                return {"advanced": False, "reason": "unchanged",
                        "after_org_id": row.get("after_org_id"),
                        "after_graph_id": row.get("after_graph_id")}
            row["after_org_id"] = after_org
            row["after_graph_id"] = after_graph
            row["updated_at"] = now_dt.isoformat()
            return {"advanced": True, "after_org_id": after_org,
                    "after_graph_id": after_graph}

    def _rpc_memory_consolidation_eligibility_anchor(self, p: dict) -> dict:
        # #17644/#17645 — mirrors public.anchor_memory_consolidation_eligibility
        # (migration 20261229030000): first sighting inserts; repeats preserve
        # first_seen_at; namespace mismatch is refused without overwriting.
        with self._patch_lock:
            def _s(name):
                v = p.get(name)
                return v.strip() if isinstance(v, str) else ""
            org_id = _s("p_org_id")
            graph_id = _s("p_graph_id")
            graph_namespace = _s("p_graph_namespace")
            raw_now = p.get("p_now")
            if not org_id:
                return {"anchored": False, "reason": "missing_org_id"}
            if not graph_id:
                return {"anchored": False, "reason": "missing_graph_id"}
            if not graph_namespace:
                return {"anchored": False, "reason": "missing_graph_namespace"}
            now_dt = _ts(raw_now) if raw_now is not None else _utcnow()
            now_iso = now_dt.isoformat()
            org = next(
                (o for o in self.tables.get("organizations", [])
                 if o.get("id") == org_id
                 and o.get("deleted_at") is None),
                None,
            )
            if org is None:
                return {"anchored": False, "reason": "not_eligible"}
            listed = next(
                (g for g in self.tables.get("graphs", [])
                 if g.get("id") == graph_id
                 and g.get("org_id") == org_id
                 and g.get("kind") == "default"
                 and g.get("status") == "active"
                 and g.get("deleted_at") is None),
                None,
            )
            if listed is None:
                return {"anchored": False, "reason": "not_eligible"}
            if listed.get("namespace") != graph_namespace:
                return {"anchored": False, "reason": "identity_mismatch",
                        "listed_graph_namespace": listed.get("namespace")}
            rows = self.tables.setdefault("memory_consolidation_eligibility", [])
            row = next(
                (r for r in rows
                 if r.get("org_id") == org_id and r.get("graph_id") == graph_id),
                None,
            )
            inserted = False
            if row is None:
                row = {
                    "org_id": org_id,
                    "graph_id": graph_id,
                    "graph_namespace": graph_namespace,
                    "first_seen_at": now_iso,
                    "updated_at": now_iso,
                }
                rows.append(row)
                inserted = True
            if row.get("graph_namespace") != graph_namespace:
                return {"anchored": False, "reason": "identity_mismatch",
                        "first_seen_at": row.get("first_seen_at"),
                        "stored_graph_namespace": row.get("graph_namespace")}
            return {"anchored": True, "created": inserted,
                    "first_seen_at": row["first_seen_at"],
                    "graph_namespace": row["graph_namespace"]}

    # ── #2639 connector sync queue RPCs (migration 20261227020000) ──────────
    def _emulate_connector_sync_queue_rpc(
            self, fn: str, p: dict) -> object:
        """Model the five durable queue RPCs over in-memory rows.

        Called under ``self._patch_lock`` so concurrent worker threads
        serialize the way concurrent SQL statements do: a claim takes the
        row/lease atomically, so two workers can never claim one job.
        """
        from datetime import timedelta

        jobs = self.tables.setdefault("connector_sync_jobs", [])
        idem_keys = self.tables.setdefault("connector_sync_idempotency_keys", [])
        conns = self.tables.get("connectors", [])
        now_raw = p.get("p_at")
        now = _as_dt(now_raw) if now_raw is not None else _utcnow()
        if now is None:
            now = _utcnow()

        def iso(dt):
            return dt.isoformat() if isinstance(dt, datetime) else str(dt)

        def find_conn(org_id, connector_id):
            return next(
                (c for c in conns
                 if str(c.get("id")) == str(connector_id)
                 and c.get("org_id") == org_id),
                None,
            )

        def gen_of(conn) -> int:
            g = conn.get("config_generation")
            return int(g) if g is not None else 1

        def job_copy(job):
            return copy.deepcopy(job)

        if fn == "enqueue_connector_sync_job":
            trigger = p.get("p_trigger", "schedule")
            if trigger not in ("schedule", "webhook", "manual", "backfill"):
                return {"enqueued": False, "reason": "invalid_trigger"}
            max_attempts = p.get("p_max_attempts", 5)
            if (isinstance(max_attempts, bool)
                    or not isinstance(max_attempts, int)
                    or max_attempts < 1 or max_attempts > 50):
                return {"enqueued": False, "reason": "invalid_max_attempts"}
            org_id = p.get("p_org_id")
            connector_id = p.get("p_connector_id")
            key_raw = p.get("p_idempotency_key")
            key = key_raw.strip() if isinstance(key_raw, str) else ""
            key = key or None
            conn = find_conn(org_id, connector_id)
            if conn is None:
                return {"enqueued": False, "reason": "connector_not_found"}
            if key is not None:
                key_row = next(
                    (k for k in idem_keys
                     if k.get("idempotency_key") == key
                     and k.get("org_id") == org_id
                     and str(k.get("connector_id")) == str(connector_id)),
                    None,
                )
                dup = None
                if key_row is not None:
                    dup = next(
                        (j for j in jobs
                         if str(j.get("job_id")) == str(key_row.get("job_id"))),
                        None,
                    )
                if dup is None:
                    dup = next(
                        (j for j in jobs
                         if j.get("idempotency_key") == key
                         and j.get("org_id") == org_id
                         and str(j.get("connector_id")) == str(connector_id)),
                        None,
                    )
                if dup is not None:
                    return {
                        "enqueued": False,
                        "reason": "duplicate_idempotency_key",
                        "job_id": dup.get("job_id"),
                        "status": dup.get("status"),
                        "config_generation": dup.get("config_generation"),
                    }
            if trigger == "schedule":
                parked = []
                for j in jobs:
                    if not (
                        j.get("org_id") == org_id
                        and str(j.get("connector_id")) == str(connector_id)
                        and j.get("status") == "dead_letter"
                        and int(j.get("config_generation") or 0) == gen_of(conn)
                    ):
                        continue
                    dead_at = j.get("finished_at") or j.get("updated_at") or ""
                    later_done = any(
                        d.get("org_id") == org_id
                        and str(d.get("connector_id")) == str(connector_id)
                        and int(d.get("config_generation") or 0) == gen_of(conn)
                        and d.get("status") == "done"
                        and (d.get("finished_at") or d.get("updated_at") or "") > dead_at
                        for d in jobs
                    )
                    if not later_done:
                        parked.append(j)
                if parked:
                    parked.sort(
                        key=lambda j: (j.get("finished_at") or "", j.get("created_at") or ""),
                        reverse=True,
                    )
                    newest = parked[0]
                    return {
                        "enqueued": False,
                        "reason": "dead_letter_parked",
                        "job_id": newest.get("job_id"),
                        "status": newest.get("status"),
                        "config_generation": newest.get("config_generation"),
                    }
            active = next(
                (j for j in jobs
                 if j.get("org_id") == org_id
                 and str(j.get("connector_id")) == str(connector_id)
                 and j.get("status") == "queued"
                 and int(j.get("config_generation") or 0) == gen_of(conn)),
                None,
            )
            if active is not None:
                if key is not None and not any(
                    k.get("idempotency_key") == key
                    and k.get("org_id") == org_id
                    and str(k.get("connector_id")) == str(connector_id)
                    for k in idem_keys
                ):
                    idem_keys.append({
                        "id": str(uuid.uuid4()),
                        "org_id": org_id,
                        "connector_id": str(connector_id),
                        "idempotency_key": key,
                        "job_id": active.get("job_id"),
                        "created_at": iso(now),
                    })
                return {
                    "enqueued": False,
                    "reason": "active_job_exists",
                    "job_id": active.get("job_id"),
                    "status": active.get("status"),
                    "config_generation": active.get("config_generation"),
                }
            job = {
                "job_id": str(uuid.uuid4()),
                "org_id": org_id,
                "connector_id": str(connector_id),
                "trigger": trigger,
                "idempotency_key": key,
                "config_generation": gen_of(conn),
                "status": "queued",
                "attempt": 0,
                "max_attempts": max_attempts,
                "available_at": iso(now),
                "locked_by": None,
                "lock_token": None,
                "locked_until": None,
                "started_at": None,
                "finished_at": None,
                "last_error": None,
                "result": None,
                "created_at": iso(now),
                "updated_at": iso(now),
            }
            jobs.append(job)
            if key is not None:
                idem_keys.append({
                    "id": str(uuid.uuid4()),
                    "org_id": org_id,
                    "connector_id": str(connector_id),
                    "idempotency_key": key,
                    "job_id": job["job_id"],
                    "created_at": iso(now),
                })
            return {
                "enqueued": True,
                "reason": "enqueued",
                "job_id": job["job_id"],
                "org_id": org_id,
                "connector_id": job["connector_id"],
                "trigger": trigger,
                "status": "queued",
                "config_generation": job["config_generation"],
                "max_attempts": max_attempts,
                "available_at": job["available_at"],
            }

        if fn == "claim_connector_sync_job":
            worker_id = p.get("p_worker_id")
            if not isinstance(worker_id, str) or not worker_id.strip():
                return {"claimed": False, "reason": "missing_worker_id"}
            lease = p.get("p_lease_seconds", 120)
            if (isinstance(lease, bool) or not isinstance(lease, int)
                    or lease < 1 or lease > 3600):
                return {"claimed": False, "reason": "invalid_lease_seconds"}
            max_tenant = p.get("p_max_tenant_running", 1)
            if (isinstance(max_tenant, bool) or not isinstance(max_tenant, int)
                    or max_tenant < 1 or max_tenant > 100):
                return {"claimed": False, "reason": "invalid_max_tenant_running"}

            source_types = p.get("p_source_types")
            allowed = set(source_types) if source_types is not None else None
            org_filter = p.get("p_org_id")
            graph_filter = p.get("p_graph_id")

            def job_in_scope(j, c) -> bool:
                if org_filter is not None and j.get("org_id") != org_filter:
                    return False
                if graph_filter is not None and (
                        c is None
                        or str(c.get("graph_id") or "") != str(graph_filter)):
                    return False
                return not (
                    allowed is not None
                    and (c is None
                         or str(c.get("source_type") or "") not in allowed)
                )

            reaped = 0
            for j in jobs:
                if j.get("status") == "running" and j.get("locked_until") is not None:
                    c = find_conn(j.get("org_id"), j.get("connector_id"))
                    if not job_in_scope(j, c):
                        continue
                    lu = _as_dt(j.get("locked_until"))
                    if lu is not None and lu <= now:
                        reaped += 1
                        exhausted = int(j.get("attempt") or 0) >= int(j.get("max_attempts") or 0)
                        j["status"] = "dead_letter" if exhausted else "queued"
                        j["finished_at"] = iso(now) if exhausted else None
                        j["available_at"] = iso(now)
                        j["last_error"] = (
                            "lease_expired_after_max_attempts" if exhausted
                            else "lease_expired"
                        )
                        j["locked_by"] = None
                        j["lock_token"] = None
                        j["locked_until"] = None
                        j["updated_at"] = iso(now)
                        if exhausted:
                            c = find_conn(j.get("org_id"), j.get("connector_id"))
                            if c is not None and gen_of(c) == int(j.get("config_generation") or 0):
                                c["sync_status"] = "error"
                                c["last_error"] = "lease_expired_after_max_attempts"
                                c["updated_at"] = iso(now)

            cancelled = 0
            for j in jobs:
                if j.get("status") in ("queued", "running"):
                    c = find_conn(j.get("org_id"), j.get("connector_id"))
                    if not job_in_scope(j, c):
                        continue
                    if c is None or gen_of(c) != int(j.get("config_generation") or 0):
                        cancelled += 1
                        j["status"] = "cancelled"
                        j["finished_at"] = iso(now)
                        j["last_error"] = "stale_config_generation"
                        j["locked_by"] = None
                        j["lock_token"] = None
                        j["locked_until"] = None
                        j["updated_at"] = iso(now)

            due = []
            for j in jobs:
                if j.get("status") != "queued":
                    continue
                if _as_dt(j.get("available_at")) > now:
                    continue
                c = find_conn(j.get("org_id"), j.get("connector_id"))
                if not job_in_scope(j, c):
                    continue
                due.append(j)
            orgs = sorted({j.get("org_id") for j in due})
            org_order = sorted(
                orgs,
                key=lambda o: (
                    min(_as_dt(j["available_at"]) for j in due if j.get("org_id") == o),
                    min(_as_dt(j["created_at"]) for j in due if j.get("org_id") == o),
                    str(o),
                ),
            )
            for org_id in org_order:
                running = sum(
                    1 for r in jobs
                    if r.get("org_id") == org_id
                    and r.get("status") == "running"
                    and (r.get("locked_until") is None
                         or _as_dt(r.get("locked_until")) > now)
                )
                if running >= max_tenant:
                    continue
                candidates = sorted(
                    (j for j in due
                     if j.get("org_id") == org_id),
                    key=lambda j: (
                        _as_dt(j["available_at"]),
                        _as_dt(j["created_at"]),
                        str(j["job_id"]),
                    ),
                )
                picked = None
                for j in candidates:
                    has_running = any(
                        r.get("org_id") == org_id
                        and str(r.get("connector_id")) == str(j.get("connector_id"))
                        and r.get("status") == "running"
                        and (r.get("locked_until") is None
                             or _as_dt(r.get("locked_until")) > now)
                        for r in jobs
                    )
                    if has_running:
                        continue
                    c = find_conn(org_id, j.get("connector_id"))
                    if c is not None and gen_of(c) == int(j.get("config_generation") or 0):
                        picked = j
                        break
                if picked is None:
                    continue
                picked["status"] = "running"
                picked["attempt"] = int(picked.get("attempt") or 0) + 1
                picked["locked_by"] = worker_id
                picked["lock_token"] = str(uuid.uuid4())
                picked["locked_until"] = iso(now + timedelta(seconds=lease))
                if picked.get("started_at") is None:
                    picked["started_at"] = iso(now)
                picked["updated_at"] = iso(now)
                return {
                    "claimed": True,
                    "reaped": reaped,
                    "cancelled_stale": cancelled,
                    "job": job_copy(picked),
                }
            return {
                "claimed": False,
                "reaped": reaped,
                "cancelled_stale": cancelled,
                "job": None,
            }

        if fn == "renew_connector_sync_job":
            lease = p.get("p_lease_seconds", 120)
            if (isinstance(lease, bool) or not isinstance(lease, int)
                    or lease < 1 or lease > 3600):
                return {"renewed": False, "reason": "invalid_lease_seconds"}
            token = p.get("p_lock_token")
            if token is None:
                return {"renewed": False, "reason": "missing_lock_token"}
            job = next(
                (j for j in jobs
                 if str(j.get("job_id")) == str(p.get("p_job_id"))
                 and j.get("org_id") == p.get("p_org_id")
                 and str(j.get("connector_id")) == str(p.get("p_connector_id"))),
                None,
            )
            if (job is None or job.get("status") != "running"
                    or str(job.get("lock_token")) != str(token)):
                return {
                    "renewed": False,
                    "reason": "not_running_or_lock_lost",
                }
            job["locked_until"] = iso(now + timedelta(seconds=lease))
            job["updated_at"] = iso(now)
            return {
                "renewed": True,
                "job_id": job["job_id"],
                "locked_until": job["locked_until"],
            }

        if fn == "complete_connector_sync_job":
            job = next(
                (j for j in jobs
                 if str(j.get("job_id")) == str(p.get("p_job_id"))
                 and j.get("org_id") == p.get("p_org_id")
                 and str(j.get("connector_id")) == str(p.get("p_connector_id"))),
                None,
            )
            new_cursor = p.get("p_new_cursor")
            if new_cursor is not None and not isinstance(new_cursor, dict):
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "invalid_cursor_shape",
                }
            if new_cursor is not None:
                conn_row = find_conn(p.get("p_org_id"), p.get("p_connector_id"))
                logical_key = None
                if conn_row is not None:
                    logical_key = (
                        str(conn_row.get("logical_source_key") or "").strip()
                        or f"{conn_row.get('source_type') or ''}:"
                           f"{conn_row.get('id')}"
                    )
                coords = set()
                for t in self.tables.get("connector_erasure_tombstones", []):
                    if t.get("org_id") != p.get("p_org_id"):
                        continue
                    if ((str(t.get("connector_id")) == str(p.get("p_connector_id"))
                            or (logical_key
                                and t.get("logical_source_key") == logical_key))
                            and t.get("external_coordinate")):
                        coords.add(str(t["external_coordinate"]))
                if _cursor_matches_tombstone(
                        new_cursor, _tombstone_tokens(coords)):
                    return {
                        "completed": False,
                        "cursor_advanced": False,
                        "reason": "erased_cursor_tombstoned",
                    }
            if job is None:
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "job_not_found",
                }
            token = p.get("p_lock_token")
            if (job.get("status") == "cancelled"
                    and job.get("last_error") == "stale_config_generation"):
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "stale_config_generation",
                }
            if job.get("status") == "done":
                if token is not None and job.get("lock_token") == str(token):
                    return {
                        "completed": True,
                        "already_completed": True,
                        "reason": "already_completed",
                        "cursor_advanced": False,
                        "job_id": job.get("job_id"),
                        "config_generation": job.get("config_generation"),
                    }
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "already_completed",
                }
            if job.get("status") != "running":
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "invalid_job_status",
                    "job_status": job.get("status"),
                }
            if token is None or job.get("lock_token") != str(token):
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "lock_token_mismatch",
                }
            conn = find_conn(p.get("p_org_id"), p.get("p_connector_id"))
            if conn is None or gen_of(conn) != int(job.get("config_generation") or 0):
                job["status"] = "cancelled"
                job["finished_at"] = iso(now)
                job["last_error"] = "stale_config_generation"
                job["locked_by"] = None
                job["lock_token"] = None
                job["locked_until"] = None
                job["updated_at"] = iso(now)
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "stale_config_generation",
                    "actual_config_generation": (
                        gen_of(conn) if conn is not None else None
                    ),
                }
            prev_cursor = conn.get("sync_cursor")
            advanced = new_cursor is not None and new_cursor != prev_cursor
            if new_cursor is not None:
                conn["sync_cursor"] = copy.deepcopy(new_cursor)
            conn["sync_status"] = "idle"
            conn["last_error"] = None
            conn["last_sync_at"] = iso(now)
            conn["updated_at"] = iso(now)
            job["status"] = "done"
            job["finished_at"] = iso(now)
            job["locked_until"] = None
            job["last_error"] = None
            job["result"] = copy.deepcopy(p.get("p_result") or {})
            job["updated_at"] = iso(now)
            return {
                "completed": True,
                "already_completed": False,
                "cursor_advanced": advanced,
                "job_id": job.get("job_id"),
                "config_generation": job.get("config_generation"),
                "attempt": job.get("attempt"),
            }

        if fn == "fail_connector_sync_job":
            raw_err = p.get("p_error")
            err = (raw_err.strip() if isinstance(raw_err, str) else "") or "unknown_error"
            err = err[:2000]
            delay_raw = p.get("p_retry_delay_seconds", 0)
            delay = 0.0 if delay_raw is None else float(delay_raw)
            if delay != delay or delay < 0 or delay > 86400:
                return {"failed": False, "reason": "invalid_retry_delay"}
            job = next(
                (j for j in jobs
                 if str(j.get("job_id")) == str(p.get("p_job_id"))
                 and j.get("org_id") == p.get("p_org_id")
                 and str(j.get("connector_id")) == str(p.get("p_connector_id"))),
                None,
            )
            if job is None:
                return {"failed": False, "reason": "job_not_found"}
            if (job.get("status") == "cancelled"
                    and job.get("last_error") == "stale_config_generation"):
                return {
                    "failed": True,
                    "status": "cancelled",
                    "reason": "stale_config_generation",
                }
            if job.get("status") == "done":
                return {"failed": False, "reason": "already_completed"}
            if job.get("status") != "running":
                return {
                    "failed": False,
                    "reason": "invalid_job_status",
                    "job_status": job.get("status"),
                }
            token = p.get("p_lock_token")
            if token is None or job.get("lock_token") != str(token):
                return {"failed": False, "reason": "lock_token_mismatch"}
            conn = find_conn(p.get("p_org_id"), p.get("p_connector_id"))
            if conn is None or gen_of(conn) != int(job.get("config_generation") or 0):
                job["status"] = "cancelled"
                job["finished_at"] = iso(now)
                job["last_error"] = "stale_config_generation"
                job["locked_by"] = None
                job["lock_token"] = None
                job["locked_until"] = None
                job["updated_at"] = iso(now)
                return {
                    "failed": True,
                    "status": "cancelled",
                    "reason": "stale_config_generation",
                    "actual_config_generation": (
                        gen_of(conn) if conn is not None else None
                    ),
                }
            retryable = p.get("p_retryable", True)
            if retryable is None:
                retryable = True
            if bool(retryable) and int(job.get("attempt") or 0) < int(job.get("max_attempts") or 0):
                status = "queued"
                available_at = iso(now + timedelta(seconds=delay))
                job["status"] = "queued"
                job["available_at"] = available_at
                job["locked_by"] = None
                job["lock_token"] = None
                job["locked_until"] = None
                job["last_error"] = err
                job["updated_at"] = iso(now)
            else:
                status = "dead_letter"
                available_at = iso(now)
                job["status"] = "dead_letter"
                job["finished_at"] = iso(now)
                job["locked_by"] = None
                job["lock_token"] = None
                job["locked_until"] = None
                job["last_error"] = err
                job["updated_at"] = iso(now)
            if conn is not None and gen_of(conn) == int(job.get("config_generation") or 0):
                conn["sync_status"] = "error"
                conn["last_error"] = err
                conn["updated_at"] = iso(now)
            return {
                "failed": True,
                "status": status,
                "attempt": job.get("attempt"),
                "max_attempts": job.get("max_attempts"),
                "available_at": available_at,
                "retry_delay_seconds": delay,
            }

        if fn == "record_connector_sync_admitted_points":
            points = p.get("p_points")
            if not isinstance(points, list):
                return {"recorded": 0, "reason": "invalid_points"}
            rows = self.tables.setdefault("connector_sync_admitted_points", [])
            recorded = 0
            for e in points:
                if not isinstance(e, dict):
                    continue
                coord = str(e.get("coordinate") or "")
                pid = str(e.get("point_id") or "")
                if not coord or not pid:
                    continue
                rows.append({
                    "id": str(uuid.uuid4()),
                    "job_id": str(p.get("p_job_id")),
                    "org_id": p.get("p_org_id"),
                    "connector_id": str(p.get("p_connector_id")),
                    "external_coordinate": hashlib.sha256(
                        coord.encode("utf-8")).hexdigest(),
                    "point_id": pid,
                    "created_at": iso(now),
                })
                recorded += 1
            return {"recorded": recorded}

        if fn == "list_connector_sync_admitted_points":
            rows = self.tables.setdefault("connector_sync_admitted_points", [])
            coord_hash = hashlib.sha256(
                str(p.get("p_coordinate") or "").encode("utf-8")).hexdigest()
            return {
                "point_ids": [
                    str(row.get("point_id"))
                    for row in rows
                    if row.get("org_id") == p.get("p_org_id")
                    and str(row.get("connector_id")) == str(p.get("p_connector_id"))
                    and row.get("external_coordinate") == coord_hash
                ]
            }

        if fn == "delete_connector_sync_admitted_point":
            rows = self.tables.setdefault("connector_sync_admitted_points", [])
            coord_hash = hashlib.sha256(
                str(p.get("p_coordinate") or "").encode("utf-8")).hexdigest()
            kept = []
            deleted = 0
            for row in rows:
                if (row.get("org_id") == p.get("p_org_id")
                        and str(row.get("connector_id")) == str(p.get("p_connector_id"))
                        and row.get("external_coordinate") == coord_hash
                        and str(row.get("point_id")) == str(p.get("p_point_id"))):
                    deleted += 1
                else:
                    kept.append(row)
            self.tables["connector_sync_admitted_points"] = kept
            return {"deleted": deleted}

        if fn == "clear_connector_sync_job_admissions":
            rows = self.tables.setdefault("connector_sync_admitted_points", [])
            kept = [
                row for row in rows
                if str(row.get("job_id")) != str(p.get("p_job_id"))
            ]
            cleared = len(rows) - len(kept)
            self.tables["connector_sync_admitted_points"] = kept
            return {"cleared": cleared}

        if fn == "scrub_connector_sync_erasure":
            org_id = p.get("p_org_id")
            conn_id = str(p.get("p_connector_id"))
            tokens = [str(t) for t in (p.get("p_tokens") or []) if t]
            numeric_re = re.compile(
                r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?$")
            patterns = [
                re.compile(
                    rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])")
                for tok in sorted(tokens, key=len, reverse=True)
            ]
            num_tokens = []
            for tok in tokens:
                if len(tok) <= 200 and numeric_re.fullmatch(tok):
                    with contextlib.suppress(InvalidOperation, ValueError):
                        num_tokens.append(Decimal(tok))

            def _num(node):
                if isinstance(node, bool):
                    return None
                if isinstance(node, (int, float, Decimal)):
                    try:
                        value = Decimal(str(node))
                    except (InvalidOperation, ValueError):
                        return None
                    return value if value.is_finite() else None
                if (isinstance(node, str) and len(node) <= 200
                        and numeric_re.fullmatch(node)):
                    try:
                        value = Decimal(node)
                    except (InvalidOperation, ValueError):
                        return None
                    return value if value.is_finite() else None
                return None

            def scrub_node(node):
                if isinstance(node, str):
                    out = node
                    for pat in patterns:
                        out = pat.sub("[ERASED]", out)
                    if out == node:
                        value = _num(node)
                        if value is not None and any(
                                value == tok for tok in num_tokens):
                            return "[ERASED]"
                    return out
                if isinstance(node, (int, float, Decimal)) and not isinstance(node, bool):
                    value = _num(node)
                    if value is not None and any(
                            value == tok for tok in num_tokens):
                        return "[ERASED]"
                    return node
                if isinstance(node, dict):
                    return {
                        scrub_node(k) if isinstance(k, str) else k: scrub_node(v)
                        for k, v in node.items()
                    }
                if isinstance(node, list):
                    return [scrub_node(v) for v in node]
                return node

            scrubbed = 0
            cursor_scrubbed = False
            error_scrubbed = False
            conn = find_conn(org_id, conn_id)
            if conn is not None:
                if conn.get("sync_cursor") is not None:
                    new = scrub_node(conn["sync_cursor"])
                    if new != conn["sync_cursor"]:
                        conn["sync_cursor"] = new
                        scrubbed += 1
                        cursor_scrubbed = True
                if conn.get("last_error") is not None:
                    new = scrub_node(conn["last_error"])
                    if new != conn["last_error"]:
                        conn["last_error"] = new
                        scrubbed += 1
                        error_scrubbed = True
            for j in jobs:
                if j.get("org_id") != org_id or str(j.get("connector_id")) != conn_id:
                    continue
                if j.get("last_error") is not None:
                    new = scrub_node(j["last_error"])
                    if new != j["last_error"]:
                        j["last_error"] = new
                        scrubbed += 1
                if j.get("result") is not None:
                    new = scrub_node(j["result"])
                    if new != j["result"]:
                        j["result"] = new
                        scrubbed += 1
                if j.get("idempotency_key") is not None:
                    new = scrub_node(j["idempotency_key"])
                    if new != j["idempotency_key"]:
                        j["idempotency_key"] = None
                        scrubbed += 1
            kept_keys = []
            for k in self.tables.get("connector_sync_idempotency_keys", []):
                if (k.get("org_id") == org_id
                        and str(k.get("connector_id")) == conn_id
                        and isinstance(k.get("idempotency_key"), str)
                        and scrub_node(k["idempotency_key"]) != k["idempotency_key"]):
                    scrubbed += 1
                else:
                    kept_keys.append(k)
            self.tables["connector_sync_idempotency_keys"] = kept_keys
            return {
                "scrubbed": scrubbed,
                "cursor_scrubbed": cursor_scrubbed,
                "error_scrubbed": error_scrubbed,
            }

        if fn == "prune_connector_sync_jobs":
            before_raw = p.get("p_before")
            before = _as_dt(before_raw) if before_raw is not None else now
            if before is None:
                before = now
            org_filter = p.get("p_org_id")
            deleted = 0
            remaining_jobs = []
            for j in jobs:
                finished = _as_dt(j.get("finished_at") or j.get("updated_at"))
                if (j.get("status") == "dead_letter"
                        and finished is not None and finished < before
                        and (org_filter is None or j.get("org_id") == org_filter)):
                    dead_at = j.get("finished_at") or j.get("updated_at") or ""
                    later_done = any(
                        d.get("org_id") == j.get("org_id")
                        and str(d.get("connector_id")) == str(j.get("connector_id"))
                        and int(d.get("config_generation") or 0)
                            >= int(j.get("config_generation") or 0)
                        and d.get("status") == "done"
                        and (d.get("finished_at") or d.get("updated_at") or "")
                            > dead_at
                        for d in jobs
                    )
                    if later_done:
                        deleted += 1
                        continue
                remaining_jobs.append(j)
            jobs = remaining_jobs
            kept = []
            for j in jobs:
                finished = _as_dt(j.get("finished_at") or j.get("updated_at"))
                if (j.get("status") in ("done", "cancelled")
                        and finished is not None and finished < before
                        and (org_filter is None or j.get("org_id") == org_filter)):
                    deleted += 1
                else:
                    kept.append(j)
            self.tables["connector_sync_jobs"] = kept
            idem = self.tables.get("connector_sync_idempotency_keys", [])
            if idem:
                kept_ids = {str(j.get("job_id")) for j in kept}
                self.tables["connector_sync_idempotency_keys"] = [
                    k for k in idem if str(k.get("job_id")) in kept_ids
                ]
            return {"deleted": deleted}

        if fn == "connector_sync_queue_health":
            org_filter = p.get("p_org_id")
            scoped = [
                j for j in jobs
                if org_filter is None or j.get("org_id") == org_filter
            ]
            org_ids = sorted({j.get("org_id") for j in scoped})
            by_org = []
            totals = {
                "queued": 0, "running": 0, "done": 0,
                "dead_letter": 0, "cancelled": 0,
                "expired_leases": 0, "oldest_queued_age_seconds": 0,
            }
            for org_id in org_ids:
                rows = [j for j in scoped if j.get("org_id") == org_id]
                def _count(status, _rows=rows):
                    return sum(1 for j in _rows if j.get("status") == status)
                expired = sum(
                    1 for j in rows
                    if j.get("status") == "running"
                    and j.get("locked_until") is not None
                    and _as_dt(j.get("locked_until")) <= now
                )
                queued_created = [
                    _as_dt(j.get("created_at")) for j in rows
                    if j.get("status") == "queued" and j.get("created_at")
                ]
                oldest = min(queued_created) if queued_created else None
                lag = (
                    int(max(0, (now - oldest).total_seconds()))
                    if oldest is not None else 0
                )
                done_finished = [
                    j.get("finished_at") for j in rows
                    if j.get("status") == "done" and j.get("finished_at")
                ]
                dead_rows = [
                    j for j in rows
                    if j.get("status") == "dead_letter" and j.get("last_error")
                ]
                last_dead_error = (
                    max(
                        dead_rows,
                        key=lambda j: (
                            j.get("finished_at") or j.get("updated_at") or "",
                            j.get("created_at") or "",
                        ),
                    ).get("last_error")
                    if dead_rows else None
                )
                entry = {
                    "org_id": org_id,
                    "queued": _count("queued"),
                    "running": _count("running"),
                    "done": _count("done"),
                    "dead_letter": _count("dead_letter"),
                    "cancelled": _count("cancelled"),
                    "expired_leases": expired,
                    "oldest_queued_age_seconds": lag,
                    "last_success_at": max(done_finished) if done_finished else None,
                    "last_dead_letter_error": last_dead_error,
                }
                by_org.append(entry)
                totals["queued"] += entry["queued"]
                totals["running"] += entry["running"]
                totals["done"] += entry["done"]
                totals["dead_letter"] += entry["dead_letter"]
                totals["cancelled"] += entry["cancelled"]
                totals["expired_leases"] += expired
                totals["oldest_queued_age_seconds"] = max(
                    totals["oldest_queued_age_seconds"], lag)
            return {
                "generated_at": iso(now),
                "org_id": org_filter,
                "totals": totals,
                "by_org": by_org,
            }

        raise AssertionError(f"unhandled connector sync queue RPC {fn!r}")

    def rpc(self, fn: str, body: dict | None = None, *,
            representation: bool = False) -> object | None:
        """The PostgREST TRANSPORT, modelled — `Prefer: return=minimal` does not
        echo the function's body (#3025).

        The effects are applied unconditionally (the function really ran); the
        RESULT is returned only when ``representation=True``, which is what
        ``SupabaseControlPlane.rpc`` does with the same header
        (``return=representation`` iff ``representation``). Modelling this is
        not pedantry: the repo measured the production behaviour twice
        (``resolve_signup_token`` — "in production the echo is ALWAYS empty …
        the token path 422'd in prod while passing against the fake's
        bare-string rpc" — and ``metering_increment``). A double that echoes
        anyway is a false-green generator: a caller that reads the envelope
        through ``rpc()`` passes the whole suite and gets ``None`` in
        production, which is exactly the #3025 P0 this guards.

        Kept as a thin wrapper so the emulator itself stays one method
        (:meth:`_rpc_dispatch`) and the transport rule is stated exactly once.
        """
        result = self._rpc_dispatch(fn, body)
        return result if representation else None

    def _rpc_dispatch(self, fn: str, body: dict | None = None) -> object | None:
        """Emulate the function body itself — effects + returned value.

        Simulate provision_team (migration 0010) over the in-memory rows.

        Mirrors the real SECURITY DEFINER function's observable effects:
        teams upsert on id (name/email refreshed), exactly one membership
        row per (user|identity, team) with owner/active + key material,
        api_keys row with the deterministic id 'key_<team>_<hash12>' and
        ON CONFLICT (lookup_hash) DO NOTHING. All writes happen on the
        shared row store, so auth resolution and listing see the rows.

        #308: also emulates migration 0015 — the api_keys INSERT trigger
        (key_create abuse_events row unless created_via='bootstrap') and the
        abuse_suspend/abuse_unsuspend RPCs (teams.suspended_at/flagged_at).
        """
        self.rpc_calls.append((fn, dict(body or {})))
        if fn == "claim_memory_consolidation_window":
            return self._rpc_memory_consolidation_claim(body or {})
        if fn == "complete_memory_consolidation_window":
            return self._rpc_memory_consolidation_complete(body or {})
        if fn == "flag_memory_consolidation_overdue":
            return self._rpc_memory_consolidation_overdue(body or {})
        if fn == "advance_memory_consolidation_sweep_cursor":
            return self._rpc_memory_consolidation_cursor_advance(body or {})
        if fn == "anchor_memory_consolidation_eligibility":
            return self._rpc_memory_consolidation_eligibility_anchor(body or {})
        if fn in (
            "enqueue_connector_sync_job",
            "claim_connector_sync_job",
            "renew_connector_sync_job",
            "complete_connector_sync_job",
            "fail_connector_sync_job",
            "record_connector_sync_admitted_points",
            "list_connector_sync_admitted_points",
            "delete_connector_sync_admitted_point",
            "clear_connector_sync_job_admissions",
            "scrub_connector_sync_erasure",
            "prune_connector_sync_jobs",
            "connector_sync_queue_health",
        ):
            with self._patch_lock:
                return self._emulate_connector_sync_queue_rpc(fn, dict(body or {}))
        if fn == "complete_connector_snapshot_run":
            with self._patch_lock:
                p = body or {}
                run_id = p.get("p_run_id")
                org_id = p.get("p_org_id")
                connector_id = p.get("p_connector_id")
                expected_gen = p.get("p_expected_config_generation")
                new_cursor = p.get("p_new_cursor")
                if expected_gen is None:
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "missing_config_generation",
                    }
                if isinstance(expected_gen, bool) or not isinstance(expected_gen, int):
                    raise ValueError("p_expected_config_generation must be an exact int")
                conn = next(
                    (
                        r for r in self.tables.get("connectors", [])
                        if str(r.get("id")) == str(connector_id)
                        and r.get("org_id") == org_id
                    ),
                    None,
                )
                if conn is None:
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "connector_not_found",
                    }
                actual_gen = conn.get("config_generation")
                if actual_gen is None or int(actual_gen) != int(expected_gen):
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "stale_config_generation",
                        "actual_config_generation": actual_gen,
                    }
                run = next(
                    (
                        r for r in self.tables.get("connector_snapshot_runs", [])
                        if str(r.get("run_id")) == str(run_id)
                        and r.get("org_id") == org_id
                        and str(r.get("connector_id")) == str(connector_id)
                    ),
                    None,
                )
                if run is None:
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "run_not_found",
                    }
                if int(run.get("config_generation") or 0) != int(expected_gen):
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "stale_config_generation",
                        "actual_config_generation": actual_gen,
                    }
                if run.get("status") != "running":
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "invalid_run_status",
                        "run_status": run.get("status"),
                        "config_generation": actual_gen,
                    }
                def _valid_pos_rev(value: Any) -> int | None:
                    if isinstance(value, bool) or not isinstance(value, int):
                        return None
                    if value < 1 or value > 999_999_999_999_999_999:
                        return None
                    return value

                def _cursor_rev_or_zero(cursor_obj: Any) -> int:
                    if isinstance(cursor_obj, dict) and "source_revision" in cursor_obj:
                        parsed = _valid_pos_rev(cursor_obj.get("source_revision"))
                        return parsed if parsed is not None else 0
                    return 0

                def _get_or_init_source_state(org_key: str, lsk_key: str) -> dict[str, Any]:
                    rows = self.tables.setdefault("connector_logical_source_state", [])
                    found = next(
                        (
                            s for s in rows
                            if s.get("org_id") == org_key and s.get("logical_source_key") == lsk_key
                        ),
                        None,
                    )
                    if found is None:
                        found = {
                            "org_id": org_key,
                            "logical_source_key": lsk_key,
                            "max_committed_revision": 0,
                            "max_allocated_revision": 0,
                            "active_lease_token": None,
                            "active_lease_rev": None,
                            "active_lease_connector_id": None,
                            "active_lease_generation": None,
                            "lease_expires_at": None,
                            "updated_at": _utcnow().isoformat(),
                        }
                        rows.append(found)
                    return found

                def _record_source_state_commit(
                    org_key: str,
                    lsk_key: str,
                    cid_key: str,
                    persist_rev: int,
                    incoming_rev_val: int | None,
                ) -> None:
                    st = _get_or_init_source_state(org_key, lsk_key)
                    st["max_committed_revision"] = max(int(st.get("max_committed_revision") or 0), persist_rev)
                    st["max_allocated_revision"] = max(int(st.get("max_allocated_revision") or 0), persist_rev)
                    if (
                        incoming_rev_val is not None
                        and str(st.get("active_lease_connector_id") or "") == str(cid_key)
                        and st.get("active_lease_rev") is not None
                        and int(st["active_lease_rev"]) == incoming_rev_val
                    ):
                        st["active_lease_token"] = None
                        st["active_lease_rev"] = None
                        st["active_lease_connector_id"] = None
                        st["active_lease_generation"] = None
                        st["lease_expires_at"] = None
                    st["updated_at"] = _utcnow().isoformat()

                def _lsk_of(c_row: dict[str, Any]) -> str:
                    return c_row.get("logical_source_key") or (
                        f"{c_row.get('source_type') or 'connector'}:{c_row.get('id')}"
                    )

                logical_key = _lsk_of(conn)
                source_state = _get_or_init_source_state(org_id, logical_key)
                sibling_conns = [
                    c for c in self.tables.get("connectors", [])
                    if c.get("org_id") == org_id and _lsk_of(c) == logical_key
                ]
                sibling_conns_by_id = {str(c.get("id")): c for c in sibling_conns}

                max_committed_rev = int((source_state or {}).get("max_committed_revision") or 0)
                for c_row in sibling_conns:
                    max_committed_rev = max(max_committed_rev, _cursor_rev_or_zero(c_row.get("sync_cursor")))
                for r in self.tables.get("connector_snapshot_runs", []):
                    if r.get("org_id") != org_id or r.get("status") != "committed":
                        continue
                    r_lsk = r.get("logical_source_key")
                    if not r_lsk:
                        owner_conn = sibling_conns_by_id.get(str(r.get("connector_id")))
                        if owner_conn is not None and r.get("config_generation") == owner_conn.get("config_generation"):
                            r_lsk = logical_key
                    if r_lsk == logical_key:
                        max_committed_rev = max(
                            max_committed_rev,
                            _cursor_rev_or_zero(r.get("watermark_cursor_snapshot")),
                        )

                run_wm = run.get("watermark_cursor_snapshot")
                run_has_rev = isinstance(run_wm, dict) and "source_revision" in run_wm
                if run_has_rev:
                    run_rev = _valid_pos_rev(run_wm.get("source_revision"))
                    if run_rev is None:
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "invalid_source_revision",
                            "config_generation": actual_gen,
                        }
                    if isinstance(new_cursor, dict) and "source_revision" in new_cursor:
                        param_rev = _valid_pos_rev(new_cursor.get("source_revision"))
                        if param_rev is None:
                            return {
                                "committed": False,
                                "cursor_advanced": False,
                                "reason": "invalid_source_revision",
                                "config_generation": actual_gen,
                            }
                        if param_rev != run_rev:
                            return {
                                "committed": False,
                                "cursor_advanced": False,
                                "reason": "source_revision_mismatch",
                                "expected_source_revision": run_rev,
                                "config_generation": actual_gen,
                            }
                effective_cursor = new_cursor if new_cursor is not None else run_wm
                if new_cursor is not None and not isinstance(new_cursor, dict):
                    if run_has_rev or max_committed_rev > 0:
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "invalid_cursor_shape",
                            "config_generation": actual_gen,
                        }
                elif (
                    isinstance(new_cursor, dict)
                    and "source_revision" not in new_cursor
                    and run_has_rev
                ):
                    effective_cursor = {
                        **new_cursor,
                        "source_revision": run_wm["source_revision"],
                    }

                if (
                    effective_cursor is not None
                    and not isinstance(effective_cursor, dict)
                    and (run_has_rev or max_committed_rev > 0)
                ):
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "invalid_cursor_shape",
                        "config_generation": actual_gen,
                    }

                incoming_rev: int | None = None
                if isinstance(effective_cursor, dict) and "source_revision" in effective_cursor:
                    incoming_rev = _valid_pos_rev(effective_cursor.get("source_revision"))
                    if incoming_rev is None:
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "invalid_source_revision",
                            "config_generation": actual_gen,
                        }
                    if incoming_rev <= max_committed_rev:
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "stale_source_revision",
                            "actual_source_revision": max_committed_rev,
                            "config_generation": actual_gen,
                        }

                if (
                    source_state.get("active_lease_token") is not None
                    and source_state.get("lease_expires_at") is not None
                    and _ts(source_state.get("lease_expires_at")) > _utcnow()
                    and source_state.get("active_lease_connector_id") is not None
                    and (
                        source_state.get("active_lease_rev") is None
                        or str(source_state.get("active_lease_connector_id")) != str(connector_id)
                        or source_state.get("active_lease_generation") != expected_gen
                        or incoming_rev is None
                        or incoming_rev != int(source_state["active_lease_rev"])
                    )
                ):
                    actual_lease_rev = source_state.get("active_lease_rev")
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "stale_sync_lease",
                        "actual_source_revision": (
                            int(actual_lease_rev) if actual_lease_rev is not None else None
                        ),
                        "config_generation": actual_gen,
                    }

                tombstoned_coords = {
                    t.get("external_coordinate")
                    for t in self.tables.get("connector_erasure_tombstones", [])
                    if t.get("org_id") == org_id
                    and t.get("logical_source_key") == logical_key
                    and t.get("external_coordinate")
                }
                tombstone_tokens = _tombstone_tokens(tombstoned_coords)
                if tombstoned_coords:
                    for sr in self.tables.get("connector_snapshot_rows", []):
                        if (
                            str(sr.get("run_id")) == str(run_id)
                            and sr.get("org_id") == org_id
                            and sr.get("external_coordinate") in tombstoned_coords
                        ):
                            return {
                                "committed": False,
                                "cursor_advanced": False,
                                "reason": "erased_coordinate_tombstoned",
                                "config_generation": actual_gen,
                            }
                    if _cursor_matches_tombstone(effective_cursor, tombstone_tokens):
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "erased_cursor_tombstoned",
                            "config_generation": actual_gen,
                        }

                prev_status = run.get("status")
                prev_completed_at = run.get("completed_at")
                prev_watermark = run.get("watermark_cursor_snapshot")
                now_iso = _utcnow().isoformat()
                run["status"] = "committed"
                run["completed_at"] = now_iso
                if not run.get("logical_source_key"):
                    run["logical_source_key"] = logical_key
                if effective_cursor is not None:
                    run["watermark_cursor_snapshot"] = copy.deepcopy(effective_cursor)

                gen_runs = [
                    r for r in self.tables.get("connector_snapshot_runs", [])
                    if r.get("org_id") == org_id
                    and str(r.get("connector_id")) == str(connector_id)
                    and int(r.get("config_generation") or 0) == int(expected_gen)
                ]
                committed_windows = {
                    (_ts(r.get("period_start")), _ts(r.get("period_end")))
                    for r in gen_runs
                    if r.get("status") == "committed"
                }
                incomplete: list[tuple[datetime, str]] = []
                for r in gen_runs:
                    st = r.get("status")
                    if st in ("running", "failed") and (
                        _ts(r.get("period_start")), _ts(r.get("period_end"))
                    ) not in committed_windows:
                        incomplete.append((_ts(r.get("period_start")), str(r.get("period_start") or "")))

                earliest_incomplete = min(incomplete, key=lambda pair: pair[0]) if incomplete else None
                if earliest_incomplete is not None and _ts(run.get("period_start")) >= earliest_incomplete[0]:
                    persist_rev = max(incoming_rev or 0, max_committed_rev)
                    if persist_rev > 0:
                        _record_source_state_commit(org_id, logical_key, str(connector_id), persist_rev, incoming_rev)
                    return {
                        "committed": True,
                        "cursor_advanced": False,
                        "reason": "earlier_incomplete_run",
                        "blocked_by_period_start": earliest_incomplete[1],
                    }

                prefix_committed = [
                    r for r in gen_runs
                    if r.get("status") == "committed"
                    and (
                        earliest_incomplete is None
                        or _ts(r.get("period_start")) < earliest_incomplete[0]
                    )
                ]
                prefix_max_rev = _cursor_rev_or_zero(conn.get("sync_cursor"))
                for r in prefix_committed:
                    prefix_max_rev = max(
                        prefix_max_rev,
                        _cursor_rev_or_zero(r.get("watermark_cursor_snapshot")),
                    )
                high_rev = max(incoming_rev or 0, prefix_max_rev)
                prefix_committed.sort(
                    key=lambda r: (
                        _ts(r.get("period_end")),
                        _ts(r.get("period_start")),
                        _cursor_rev_or_zero(r.get("watermark_cursor_snapshot")),
                        _ts(r.get("completed_at") or r.get("observed_at") or r.get("created_at")),
                        _ts(r.get("observed_at")),
                        _ts(r.get("created_at")),
                    ),
                    reverse=True,
                )
                frontier = prefix_committed[0] if prefix_committed else run
                cursor_carrier = next(
                    (r for r in prefix_committed if r.get("watermark_cursor_snapshot") is not None),
                    None,
                )
                frontier_cursor = (
                    copy.deepcopy(cursor_carrier.get("watermark_cursor_snapshot"))
                    if cursor_carrier is not None
                    else None
                )
                if high_rev > 0 and frontier_cursor is not None:
                    if not isinstance(frontier_cursor, dict):
                        run["status"] = prev_status
                        run["completed_at"] = prev_completed_at
                        run["watermark_cursor_snapshot"] = prev_watermark
                        return {
                            "committed": False,
                            "cursor_advanced": False,
                            "reason": "incompatible_frontier_cursor_shape",
                            "config_generation": actual_gen,
                        }
                    if _cursor_rev_or_zero(frontier_cursor) < high_rev:
                        frontier_cursor["source_revision"] = high_rev
                if _cursor_matches_tombstone(frontier_cursor, tombstone_tokens):
                    run["status"] = prev_status
                    run["completed_at"] = prev_completed_at
                    run["watermark_cursor_snapshot"] = prev_watermark
                    return {
                        "committed": False,
                        "cursor_advanced": False,
                        "reason": "erased_cursor_tombstoned",
                        "config_generation": actual_gen,
                    }
                persist_rev = max(incoming_rev or 0, max_committed_rev)
                if persist_rev > 0:
                    _record_source_state_commit(org_id, logical_key, str(connector_id), persist_rev, incoming_rev)
                if frontier_cursor is not None:
                    conn["sync_cursor"] = copy.deepcopy(frontier_cursor)
                if earliest_incomplete is None:
                    conn["sync_status"] = "completed"
                    conn["last_error"] = None
                conn["last_sync_at"] = now_iso
                conn["updated_at"] = now_iso
                return {
                    "committed": True,
                    "cursor_advanced": True,
                    "frontier_run_id": frontier.get("run_id"),
                    "sync_cursor": copy.deepcopy(frontier_cursor),
                }
        if fn == "acquire_connector_source_lease":
            with self._patch_lock:
                p = body or {}
                org_id = p.get("p_org_id")
                connector_id = p.get("p_connector_id")
                expected_gen = p.get("p_expected_config_generation")
                raw_lsk_val = p.get("p_logical_source_key")
                raw_lsk = raw_lsk_val.strip() if isinstance(raw_lsk_val, str) else ""
                raw_tok = p.get("p_lease_token")
                ttl_s = p.get("p_ttl_seconds", 120)
                min_floor = p.get("p_min_floor", 0)
                allocate_rev = bool(p.get("p_allocate_revision", True))
                renew_only = bool(p.get("p_renew_only", False))
                if expected_gen is None:
                    return {"acquired": False, "reason": "missing_config_generation"}
                if isinstance(expected_gen, bool) or not isinstance(expected_gen, int):
                    raise ValueError("p_expected_config_generation must be an exact int")
                if not isinstance(raw_tok, str) or not raw_tok.strip():
                    return {"acquired": False, "reason": "missing_lease_token"}
                lease_token = raw_tok
                if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s < 1 or ttl_s > 900:
                    return {"acquired": False, "reason": "invalid_ttl_seconds"}
                if isinstance(min_floor, bool) or not isinstance(min_floor, int) or min_floor < 0 or min_floor > 999_999_999_999_999_998:
                    return {"acquired": False, "reason": "invalid_min_floor"}
                conn = next(
                    (
                        r for r in self.tables.get("connectors", [])
                        if str(r.get("id")) == str(connector_id)
                        and r.get("org_id") == org_id
                    ),
                    None,
                )
                if conn is None:
                    return {"acquired": False, "reason": "connector_not_found"}
                actual_gen = conn.get("config_generation")
                if actual_gen is None or int(actual_gen) != expected_gen:
                    return {
                        "acquired": False,
                        "reason": "stale_config_generation",
                        "actual_config_generation": actual_gen,
                    }
                conn_lsk = conn.get("logical_source_key") or (
                    f"{conn.get('source_type') or 'connector'}:{conn.get('id')}"
                )
                if raw_lsk and raw_lsk != conn_lsk:
                    return {
                        "acquired": False,
                        "reason": "logical_source_key_mismatch",
                        "expected_logical_source_key": conn_lsk,
                        "config_generation": actual_gen,
                    }
                lsk = conn_lsk
                states = self.tables.setdefault("connector_logical_source_state", [])
                st = next(
                    (s for s in states if s.get("org_id") == org_id and s.get("logical_source_key") == lsk),
                    None,
                )
                if st is None:
                    st = {
                        "org_id": org_id,
                        "logical_source_key": lsk,
                        "max_committed_revision": 0,
                        "max_allocated_revision": 0,
                        "active_lease_token": None,
                        "active_lease_rev": None,
                        "active_lease_connector_id": None,
                        "active_lease_generation": None,
                        "lease_expires_at": None,
                        "updated_at": _utcnow().isoformat(),
                    }
                    states.append(st)

                def _rev_of(cur_obj: Any) -> int:
                    if isinstance(cur_obj, dict) and "source_revision" in cur_obj:
                        v = cur_obj.get("source_revision")
                        if not isinstance(v, bool) and isinstance(v, int) and 1 <= v <= 999_999_999_999_999_999:
                            return v
                    return 0

                sibling_conns = [
                    c for c in self.tables.get("connectors", [])
                    if c.get("org_id") == org_id
                    and (c.get("logical_source_key") or f"{c.get('source_type') or 'connector'}:{c.get('id')}") == lsk
                ]
                sibling_conns_by_id = {str(c.get("id")): c for c in sibling_conns}
                committed_floor = int(st.get("max_committed_revision") or 0)
                for c_row in sibling_conns:
                    committed_floor = max(committed_floor, _rev_of(c_row.get("sync_cursor")))
                for r in self.tables.get("connector_snapshot_runs", []):
                    if r.get("org_id") != org_id or r.get("status") != "committed":
                        continue
                    r_lsk = r.get("logical_source_key")
                    if not r_lsk:
                        owner_conn = sibling_conns_by_id.get(str(r.get("connector_id")))
                        if owner_conn is not None and r.get("config_generation") == owner_conn.get("config_generation"):
                            r_lsk = lsk
                    if r_lsk == lsk:
                        committed_floor = max(committed_floor, _rev_of(r.get("watermark_cursor_snapshot")))
                reported_alloc = max(int(st.get("max_allocated_revision") or 0), committed_floor)
                alloc_floor = max(reported_alloc, min_floor)
                from datetime import timedelta
                now_dt = _utcnow()
                new_expires = (now_dt + timedelta(seconds=ttl_s)).isoformat()
                lease_live = bool(
                    st.get("active_lease_token")
                    and st.get("lease_expires_at")
                    and _ts(st.get("lease_expires_at")) > now_dt
                    and st.get("active_lease_connector_id") is not None
                )
                if lease_live and st.get("active_lease_token") != lease_token:
                    return {
                        "acquired": False,
                        "reason": "sync_lease_held",
                        "max_committed_revision": committed_floor,
                        "max_allocated_revision": reported_alloc,
                        "lease_expires_at": st.get("lease_expires_at"),
                        "config_generation": actual_gen,
                    }
                if lease_live and st.get("active_lease_token") == lease_token:
                    if (
                        str(st.get("active_lease_connector_id")) != str(connector_id)
                        or int(expected_gen) < int(st.get("active_lease_generation") or 1)
                        or (st.get("active_lease_rev") is not None and int(st["active_lease_rev"]) <= committed_floor)
                    ):
                        return {
                            "acquired": False,
                            "reason": "stale_sync_lease",
                            "max_committed_revision": committed_floor,
                            "config_generation": actual_gen,
                        }
                    st["lease_expires_at"] = new_expires
                    st["active_lease_generation"] = int(expected_gen)
                    st["max_committed_revision"] = max(int(st.get("max_committed_revision") or 0), committed_floor)
                    st["max_allocated_revision"] = max(int(st.get("max_allocated_revision") or 0), committed_floor)
                    st["updated_at"] = now_dt.isoformat()
                    return {
                        "acquired": True,
                        "renewed": True,
                        "logical_source_key": lsk,
                        "source_revision": st.get("active_lease_rev"),
                        "max_committed_revision": committed_floor,
                        "max_allocated_revision": int(st["max_allocated_revision"]),
                        "lease_expires_at": new_expires,
                        "config_generation": actual_gen,
                    }
                if renew_only:
                    return {
                        "acquired": False,
                        "reason": "stale_sync_lease",
                        "max_committed_revision": committed_floor,
                        "max_allocated_revision": reported_alloc,
                        "config_generation": actual_gen,
                    }
                if allocate_rev:
                    if alloc_floor >= 999_999_999_999_999_999:
                        return {
                            "acquired": False,
                            "reason": "source_revision_exhausted",
                            "config_generation": actual_gen,
                        }
                    next_rev: int | None = alloc_floor + 1
                    st["max_allocated_revision"] = next_rev
                    st["active_lease_rev"] = next_rev
                else:
                    next_rev = None
                    st["max_allocated_revision"] = max(int(st.get("max_allocated_revision") or 0), committed_floor)
                    st["active_lease_rev"] = None
                st["max_committed_revision"] = max(int(st.get("max_committed_revision") or 0), committed_floor)
                st["active_lease_token"] = lease_token
                st["active_lease_connector_id"] = str(connector_id)
                st["active_lease_generation"] = int(expected_gen)
                st["lease_expires_at"] = new_expires
                st["updated_at"] = now_dt.isoformat()
                return {
                    "acquired": True,
                    "renewed": False,
                    "logical_source_key": lsk,
                    "source_revision": next_rev,
                    "max_committed_revision": int(st["max_committed_revision"]),
                    "max_allocated_revision": int(st["max_allocated_revision"]),
                    "lease_expires_at": new_expires,
                    "config_generation": actual_gen,
                }
        if fn == "release_connector_source_lease":
            with self._patch_lock:
                p = body or {}
                org_id = p.get("p_org_id")
                lsk = str(p.get("p_logical_source_key") or "")
                raw_tok = p.get("p_lease_token")
                if not isinstance(raw_tok, str) or not raw_tok.strip():
                    return {"released": False, "reason": "missing_lease_token"}
                lease_token = raw_tok
                for st in self.tables.get("connector_logical_source_state", []):
                    if (
                        st.get("org_id") == org_id
                        and st.get("logical_source_key") == lsk
                        and st.get("active_lease_token") == lease_token
                    ):
                        st["active_lease_token"] = None
                        st["active_lease_rev"] = None
                        st["active_lease_connector_id"] = None
                        st["active_lease_generation"] = None
                        st["lease_expires_at"] = None
                        st["updated_at"] = _utcnow().isoformat()
                        return {"released": True}
                return {"released": False, "reason": "lease_not_held"}
        if fn == "fail_connector_snapshot_run":
            with self._patch_lock:
                p = body or {}
                org_id = p.get("p_org_id")
                connector_id = p.get("p_connector_id")
                run_id = p.get("p_run_id")
                expected_gen = p.get("p_expected_config_generation")
                error_msg = p.get("p_error")
                if expected_gen is None:
                    return {"failed": False, "reason": "missing_config_generation"}
                if isinstance(expected_gen, bool) or not isinstance(expected_gen, int):
                    raise ValueError("p_expected_config_generation must be an exact int")
                conn = next(
                    (
                        r for r in self.tables.get("connectors", [])
                        if str(r.get("id")) == str(connector_id)
                        and r.get("org_id") == org_id
                    ),
                    None,
                )
                if conn is None:
                    return {"failed": False, "reason": "connector_not_found"}
                actual_gen = conn.get("config_generation")
                run = next(
                    (
                        r for r in self.tables.get("connector_snapshot_runs", [])
                        if str(r.get("run_id")) == str(run_id)
                        and r.get("org_id") == org_id
                        and str(r.get("connector_id")) == str(connector_id)
                    ),
                    None,
                )
                if run is None:
                    return {"failed": False, "reason": "run_not_found"}
                if int(run.get("config_generation") or 0) != int(expected_gen):
                    return {
                        "failed": False,
                        "reason": "stale_config_generation",
                        "actual_config_generation": actual_gen,
                    }
                if run.get("status") != "running":
                    return {
                        "failed": False,
                        "reason": "invalid_run_status",
                        "run_status": run.get("status"),
                        "config_generation": actual_gen,
                    }
                now_iso = _utcnow().isoformat()
                run["status"] = "failed"
                run["error_summary"] = "" if error_msg is None else str(error_msg)
                run["completed_at"] = now_iso
                if actual_gen is None or int(actual_gen) != int(expected_gen):
                    return {
                        "failed": True,
                        "connector_marked_error": False,
                        "stale_config_generation": True,
                        "reason": "stale_config_generation",
                        "actual_config_generation": actual_gen,
                        "config_generation": actual_gen,
                    }
                newer_committed = any(
                    r.get("org_id") == org_id
                    and str(r.get("connector_id")) == str(connector_id)
                    and int(r.get("config_generation") or 0) == int(expected_gen)
                    and r.get("status") == "committed"
                    and str(r.get("run_id")) != str(run_id)
                    and _ts(r.get("period_start")) >= _ts(run.get("period_start"))
                    for r in self.tables.get("connector_snapshot_runs", [])
                )
                if not newer_committed:
                    conn["sync_status"] = "error"
                    conn["last_error"] = "" if error_msg is None else str(error_msg)
                    conn["updated_at"] = now_iso
                return {
                    "failed": True,
                    "connector_marked_error": not newer_committed,
                }
        if fn == "renew_oauth_org_and_connector":
            with self._patch_lock:
                p = body or {}
                org_id = p.get("p_org_id")
                token_enc = p.get("p_token_enc")
                github_org = p.get("p_github_org")
                source_type = p.get("p_source_type")
                credential_enc = p.get("p_credential_enc")
                p_config = p.get("p_config")
                p_graph_id = p.get("p_graph_id")
                p_scope = p.get("p_admission_scope")
                p_logical_key = p.get("p_logical_source_key")
                expected_gen = p.get("p_expected_config_generation")

                org_row = next(
                    (r for r in self.tables.get("organizations", [])
                     if r.get("id") == org_id),
                    None,
                )
                if org_row is None and "organizations" in self.tables:
                    err = RuntimeError(f"organization_not_found: {org_id}")
                    err.status_code = 404  # type: ignore[attr-defined]
                    err.pg_code = "P0002"  # type: ignore[attr-defined]
                    raise err

                conn = next(
                    (
                        r for r in self.tables.get("connectors", [])
                        if r.get("org_id") == org_id
                        and r.get("source_type") == source_type
                    ),
                    None,
                )
                now_iso = _utcnow().isoformat()
                if conn is not None:
                    if expected_gen is None:
                        return {
                            "ok": False,
                            "reason": "connector_exists_conflict",
                            "connector_id": conn.get("id"),
                            "config_generation": conn.get("config_generation"),
                        }
                    if conn.get("config_generation") is None or int(conn["config_generation"]) != int(expected_gen):
                        return {
                            "ok": False,
                            "reason": "stale_config_generation",
                            "connector_id": conn.get("id"),
                            "config_generation": conn.get("config_generation"),
                        }
                    eff_config = p_config if p_config is not None else conn.get("config", {})
                    eff_graph = p_graph_id if p_graph_id is not None else conn.get("graph_id")
                    eff_scope = p_scope if p_scope is not None else conn.get("admission_scope", "org:default")
                    eff_key = p_logical_key if p_logical_key is not None else conn.get("logical_source_key", "")
                    rotating = (
                        (p_config is not None and p_config != conn.get("config"))
                        or (p_graph_id is not None and p_graph_id != conn.get("graph_id"))
                        or (p_scope is not None and p_scope != conn.get("admission_scope"))
                        or (p_logical_key is not None and p_logical_key != conn.get("logical_source_key"))
                    )
                    new_gen = int(conn.get("config_generation") or 1) + 1
                    if org_row is not None:
                        org_row["github_token_enc"] = token_enc
                        org_row["github_org"] = github_org
                    conn["credential_enc"] = credential_enc
                    conn["config"] = eff_config
                    conn["graph_id"] = eff_graph
                    conn["admission_scope"] = eff_scope
                    conn["logical_source_key"] = eff_key
                    conn["config_generation"] = new_gen
                    if rotating:
                        conn["sync_cursor"] = None
                        conn["last_error"] = None
                        conn["sync_status"] = "idle"
                    conn["updated_at"] = now_iso
                    return {
                        "ok": True,
                        "action": "rotated",
                        "connector": {k: v for k, v in conn.items() if k != "credential_enc"},
                    }

                if expected_gen is not None:
                    return {"ok": False, "reason": "connector_not_found"}

                new_conn = {
                    "id": str(uuid.uuid4()),
                    "org_id": org_id,
                    "source_type": source_type,
                    "credential_enc": credential_enc,
                    "config": dict(p_config) if p_config is not None else {},
                    "graph_id": p_graph_id,
                    "admission_scope": p_scope if p_scope is not None else "org:default",
                    "logical_source_key": p_logical_key if p_logical_key is not None else "",
                    "config_generation": 1,
                    "sync_status": "idle",
                    "sync_cursor": None,
                    "last_sync_at": None,
                    "last_error": None,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                if org_row is not None:
                    org_row["github_token_enc"] = token_enc
                    org_row["github_org"] = github_org
                self.tables.setdefault("connectors", []).append(new_conn)
                return {
                    "ok": True,
                    "action": "created",
                    "connector": {k: v for k, v in new_conn.items() if k != "credential_enc"},
                }
        if fn == "consume_oauth_consent_ticket":
            # #3524 §9 step 1: the shared single-use register, emulated the way the SQL
            # decides it — ONE statement, so the CONSTRAINT picks the winner rather than a
            # read-then-write (which two machines can both win). A replay returns False.
            #
            # This double deliberately models the ATOMICITY, not a query shape: a lane that
            # re-implemented the store as SELECT-then-INSERT would still pass here because
            # the emulation is single-threaded — so the property this table guarantees
            # (Postgres serialising the conflict) is stated in the migration, and what the
            # tests below prove is the STORE's contract around it (frame, message, and that
            # a non-boolean answer is never read as pass-or-replay).
            p = body or {}
            jti = p.get("p_jti")
            rows = self.tables.setdefault("oauth_consent_tickets", [])
            now = _utcnow()
            # The bounded prune the RPC performs first (LIMIT 500, oldest first).
            expired = sorted(
                (r for r in rows if _ts(r.get("expires_at")) < now),
                key=lambda r: _ts(r.get("expires_at")))
            for row in expired[:500]:
                rows.remove(row)
            if not isinstance(jti, str) or not jti:
                return False
            if any(r.get("jti") == jti for r in rows):
                return False
            rows.append({"jti": jti, "expires_at": p.get("p_expires_at"),
                         "redeemed_at": now.isoformat()})
            return True
        if fn in ("redeem_oauth_code", "rotate_oauth_refresh"):
            # #3025: the two mint RPCs are ONE transaction each, so they are
            # emulated atomically — see `_rpc_oauth_mint`. A seam-level injector
            # fires either BEFORE the call is dispatched (nothing ran) or AFTER
            # it committed (the response was lost); the emulator's own rollback
            # covers a raise from inside.
            fault = self._take_rpc_fault(fn)
            if fault is not None and not fault["after_commit"]:
                raise fault["exc"]
            result = self._rpc_oauth_mint(fn, dict(body or {}))
            if fault is not None:
                raise fault["exc"]
            return result
        if fn == "patch_connected_agent_grant":
            fault = self._take_rpc_fault(fn)
            if fault is not None and not fault["after_commit"]:
                raise fault["exc"]
            result = self._rpc_patch_connected_agent_grant(dict(body or {}))
            if fault is not None:
                raise fault["exc"]
            return result
        if fn == "get_oauth_clients_by_ids":
            fault = self._take_rpc_fault(fn)
            if fault is not None and not fault["after_commit"]:
                raise fault["exc"]
            result = self._rpc_get_oauth_clients_by_ids(dict(body or {}))
            if fault is not None:
                raise fault["exc"]
            return result
        if fn == "account_deletion_claim_org":
            # #4029 (cycle-2): the atomic per-org claim. Mirrors the SQL's
            # single `||` union — appends to claimed_org_ids AND org_ids,
            # idempotent. A read-then-PATCH would lose an id when two writers
            # overlap; this is one statement. NOT guarded on `deleted_at`:
            # the erasure sweep claims an in-window org AFTER the account is
            # stamped, and a guard there made the claim inert at the one
            # moment it is needed (#4029 cycle-3 P1).
            p = body or {}
            uid = p.get("p_user_id")
            oid = p.get("p_org_id")
            for r in self.tables.get("account_deletions", []):
                if str(r.get("user_id")) != str(uid):
                    continue
                if oid is None or not str(oid).strip():
                    return None
                claimed = [str(x) for x in (r.get("claimed_org_ids") or [])]
                if str(oid) in claimed:
                    return None
                r["claimed_org_ids"] = [*claimed, str(oid)]
                intent = [str(x) for x in (r.get("org_ids") or [])]
                if str(oid) not in intent:
                    r["org_ids"] = [*intent, str(oid)]
            return None
        if fn == "abuse_suspend":
            # Mirrors the SQL: set suspended_at only when NULL; flagged_at is
            # NOT touched (the engine's flag-episode state is event-derived).
            tid = (body or {}).get("p_org_id")
            for t in self.tables.get("organizations", []):
                if t.get("id") == tid and t.get("suspended_at") is None:
                    from datetime import datetime, timezone
                    t["suspended_at"] = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            from datetime import datetime, timezone
            self.tables.setdefault("abuse_events", []).append(
                {"org_id": tid, "event_type": "suspend", "weight": 1,
                 "created_at": datetime.now(timezone.utc).isoformat()})  # noqa: UP017
            return None
        if fn == "abuse_unsuspend":
            tid = (body or {}).get("p_org_id")
            for t in self.tables.get("organizations", []):
                if t.get("id") == tid:
                    t["suspended_at"] = None
                    t["flagged_at"] = None
            from datetime import datetime, timezone
            now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            events = self.tables.setdefault("abuse_events", [])
            events.append({"org_id": tid, "event_type": "unsuspend",
                           "weight": 1, "created_at": now_iso})
            # end every flag episode (mirrors the SQL)
            for rule in ("point_create", "key_create"):
                events.append({"org_id": tid, "event_type": "flag_clear",
                               "rule": rule, "weight": 1,
                               "created_at": now_iso})
            return None
        if fn == "metering_increment":
            # Emulate migration 0014's SQL function: atomic upsert + increment.
            p = body or {}
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            n = int(p.get("p_n") or 1)
            if row:
                _refresh_period_end(row, p)
                row["write_ops"] = row.get("write_ops", 0) + n
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             "write_ops": n})
            return None  # PostgREST minimal — no echo
        if fn == "metering_increment_ask":
            # #1987 Task 6 / #3825: the ask lane's additive upsert on the SAME
            # ``(org_id, period_start)`` row — the fake must model the shared
            # row, otherwise a test cannot tell a single-window ask+capture
            # pair from two month buckets (the defect #3825 removes).
            p = body or {}
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            calls = int(p.get("p_calls") or 1)
            tin = int(p.get("p_tokens_in") or 0)
            tout = int(p.get("p_tokens_out") or 0)
            cost = float(p.get("p_cost_usd") or 0.0)
            if row:
                _refresh_period_end(row, p)
                row["ask_calls"] = row.get("ask_calls", 0) + calls
                row["ask_tokens_in"] = row.get("ask_tokens_in", 0) + tin
                row["ask_tokens_out"] = row.get("ask_tokens_out", 0) + tout
                row["ask_cost_usd"] = (float(row.get("ask_cost_usd") or 0.0)
                                       + cost)
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             "ask_calls": calls, "ask_tokens_in": tin,
                             "ask_tokens_out": tout, "ask_cost_usd": cost})
            return None
        if fn == "metering_increment_capture_cost":
            # #3665/#5045: migrations 20260917000001 then 20260926000001 —
            # additive upsert mirroring metering_increment_capture_cost (the
            # capture lane's twin), re-keyed onto the window start by
            # 20260918000001 (#3825) and carrying the extraction TOKEN
            # counters as of 20260926000001 (#5045).
            p = body or {}
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            calls = int(p.get("p_calls") or 0)
            tin = int(p.get("p_tokens_in") or 0)
            tout = int(p.get("p_tokens_out") or 0)
            cost = float(p.get("p_cost_usd") or 0.0)
            if row:
                _refresh_period_end(row, p)
                row["capture_calls"] = row.get("capture_calls", 0) + calls
                row["capture_tokens_in"] = (
                    int(row.get("capture_tokens_in") or 0) + tin)
                row["capture_tokens_out"] = (
                    int(row.get("capture_tokens_out") or 0) + tout)
                row["capture_cost_usd"] = (
                    float(row.get("capture_cost_usd") or 0.0) + cost)
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             "capture_calls": calls,
                             "capture_tokens_in": tin,
                             "capture_tokens_out": tout,
                             "capture_cost_usd": cost})
            return None
        if fn == "metering_increment_embedding":
            # #4488: the embed lane's additive upsert on the SAME
            # ``(org_id, period_start)`` row (migration 20261001000004). The
            # fake models the sticky/paired/skip-safe mixed rule EXACTLY as the
            # SQL does, so a test can tell "the window used two encoders" from
            # "the window used one" and from "a skip-only flush erased it".
            p = body or {}
            # Mirror the SQL's degenerate-window guard: the real RPC RAISES
            # before the INSERT, so without this the fake would accept a window
            # production refuses, and a test would pass on behaviour that cannot
            # happen (the SQL never executes in CI — this fake is the only
            # behavioural proxy for the lane).
            _ps, _pe = _as_dt(p.get("p_period_start")), _as_dt(
                p.get("p_period_end"))
            if _ps is not None and _pe is not None and _pe <= _ps:
                raise RuntimeError(
                    "metering_increment_embedding: period_end must be after "
                    "period_start")
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            calls = int(p.get("p_calls") or 0)
            texts = int(p.get("p_texts") or 0)
            chars = int(p.get("p_chars") or 0)
            wall = float(p.get("p_wall_ms") or 0.0)
            skipped = int(p.get("p_skipped") or 0)
            model = p.get("p_model")
            revision = p.get("p_revision")
            if row:
                _refresh_period_end(row, p)
                mixed = bool(row.get("embed_identity_mixed"))
                if p.get("p_identity_mixed"):
                    mixed = True
                if (row.get("embed_model") is not None and model is not None
                        and (row.get("embed_model") != model
                             or row.get("embed_revision") != revision)):
                    mixed = True
                row["embed_identity_mixed"] = mixed
                row["embed_calls"] = row.get("embed_calls", 0) + calls
                row["embed_texts"] = row.get("embed_texts", 0) + texts
                row["embed_chars"] = row.get("embed_chars", 0) + chars
                row["embed_wall_ms"] = (float(row.get("embed_wall_ms") or 0.0)
                                       + wall)
                row["embed_skipped"] = row.get("embed_skipped", 0) + skipped
                # None must NOT erase the stored identity (skip-safe).
                if model is not None:
                    row["embed_model"] = model
                if revision is not None:
                    row["embed_revision"] = revision
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             "embed_calls": calls, "embed_texts": texts,
                             "embed_chars": chars, "embed_wall_ms": wall,
                             "embed_skipped": skipped, "embed_model": model,
                             "embed_revision": revision,
                             "embed_identity_mixed": bool(
                                 p.get("p_identity_mixed"))})
            return None
        if fn == "metering_increment_retrieval":
            # #4489: the retrieval lane's additive upsert on the SAME
            # ``(org_id, period_start)`` row (migration 20261013000001). The
            # fake is the ONLY behavioural proxy for this RPC in CI (the SQL
            # never runs in the Python lane), so it mirrors the SQL: additive
            # counters and the #4242 window refresh.
            p = body or {}
            _ps, _pe = _as_dt(p.get("p_period_start")), _as_dt(
                p.get("p_period_end"))
            if _ps is not None and _pe is not None and _pe <= _ps:
                raise RuntimeError(
                    "metering_increment_retrieval: period_end must be after "
                    "period_start")
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            counters = {
                "retrieval_queries": int(p.get("p_queries") or 0),
                "retrieval_leg_runs": int(p.get("p_leg_runs") or 0),
                "retrieval_leg_degraded": int(p.get("p_leg_degraded") or 0),
                "retrieval_wall_ms": float(p.get("p_wall_ms") or 0.0),
                "retrieval_leg_fts": int(p.get("p_leg_fts") or 0),
                "retrieval_leg_vector": int(p.get("p_leg_vector") or 0),
                "retrieval_leg_structural": int(
                    p.get("p_leg_structural") or 0),
            }
            if row:
                _refresh_period_end(row, p)
                for key, value in counters.items():
                    if key.endswith("wall_ms"):
                        row[key] = float(row.get(key) or 0.0) + value
                    else:
                        row[key] = int(row.get(key) or 0) + value
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             **counters})
            return None
        if fn == "metering_set_graph_storage":
            # #5331: migration 20261001000005_metering_graph_storage.sql — a GAUGE SETTER mirroring the SQL
            # RPC. The fake must OVERWRITE (``= EXCLUDED`` semantics), not add:
            # a test that cannot tell a gauge from an increment cannot catch the
            # double-count defect the gauge design exists to avoid.
            p = body or {}
            rows = self.tables.setdefault("metering_records", [])
            row = next((r for r in rows if r["org_id"] == p.get("p_org_id")
                        and r.get("period_start") == p.get("p_period_start")),
                       None)
            total = float(p.get("p_total_mb") or 0.0)
            values = {
                "graph_storage_mb": total,
                "graph_storage_indices_mb": p.get("p_indices_mb"),
                "graph_storage_samples": int(p.get("p_samples") or 0),
                "graph_storage_repeats": int(p.get("p_repeats") or 0),
                "graph_storage_min_mb": (
                    float(p["p_min_mb"])
                    if p.get("p_min_mb") is not None else total),
                "graph_storage_max_mb": (
                    float(p["p_max_mb"])
                    if p.get("p_max_mb") is not None else total),
                "graph_storage_spread_mb": float(p.get("p_spread_mb") or 0.0),
                "graph_storage_measured_at": p.get("p_measured_at"),
            }
            if row:
                _refresh_period_end(row, p)
                row.update(values)
            else:
                rows.append({"org_id": p.get("p_org_id"),
                             "period_start": p.get("p_period_start"),
                             "period_end": p.get("p_period_end"),
                             "period": _metering_period_label(
                                 p.get("p_period_start")),
                             **values})
            return None
        if fn == "metering_cohort_spend":
            # #3665/#3825: the SQL aggregate — one scalar, so no row cap can
            # truncate it (the reason it is an RPC and not a filtered read).
            # Mirrors the SQL's HALF-OPEN OVERLAP test
            # (``period_start < p_period_end AND period_end > p_period_start``),
            # not a ``period = p_period`` month equality.
            p = body or {}
            wanted = {str(i) for i in (p.get("p_org_ids") or [])}
            start = _as_dt(p.get("p_period_start"))
            end = _as_dt(p.get("p_period_end"))
            total = 0.0
            for r in self.tables.get("metering_records", []):
                if str(r.get("org_id")) not in wanted:
                    continue
                r_start = _as_dt(r.get("period_start"))
                r_end = _as_dt(r.get("period_end"))
                if r_start is None or r_end is None:
                    continue  # no window → not addressable by a window read
                if r_start < end and r_end > start:
                    total += float(r.get("ask_cost_usd") or 0.0)
                    total += float(r.get("capture_cost_usd") or 0.0)
            return total
        if fn == "metering_record_unmetered":
            # #4779: the SQL writer's atomic upsert. Mirrors
            # ``metering_record_unmetered`` (20260927000001): PK
            # (org_id, lane, drop_class), ``first_observed_at`` PRESERVED across
            # upserts, ``last_observed_at`` advanced, and the same strict
            # argument guards (an empty org/lane or a zero count is refused —
            # those are the states the table exists to distinguish). The FK and
            # the drop_class CHECK are modelled too, so a caller that leans on a
            # class the migration does not declare fails in CI (the fake is the
            # only schema the Python lane runs against).
            p = body or {}
            org_id = p.get("p_org_id")
            lane = p.get("p_lane")
            drop_class = p.get("p_drop_class")
            # An OMITTED p_n defaults to 1 (the SQL signature's DEFAULT); an
            # EXPLICIT None is refused, exactly as the migration's
            # ``IF p_n IS NULL OR p_n < 1 THEN RAISE`` does. Collapsing the two
            # would let the fake encode a row the real RPC rejects.
            if "p_n" in p and p["p_n"] is None:
                raise RuntimeError(
                    "metering_record_unmetered: p_n must be >= 1 (got NULL) — a "
                    "zero increment is the state this table exists to "
                    "distinguish")
            n = int(p["p_n"]) if p.get("p_n") is not None else 1
            # The RPC's guard is Python's own whitespace set, mirrored exactly by
            # the migration's ``blank_chars`` (a bare ``btrim(x)`` would refuse
            # fewer keys than the embedded lane does) — so this fake uses the
            # Python test as well, for BOTH keys.
            if org_id is None or not str(org_id).strip():
                raise RuntimeError(
                    "metering_record_unmetered: p_org_id is required")
            if lane is None or not str(lane).strip():
                raise RuntimeError(
                    "metering_record_unmetered: p_lane is required")
            if n < 1:
                raise RuntimeError(
                    f"metering_record_unmetered: p_n must be >= 1 (got {n}) — a "
                    "zero increment is the state this table exists to "
                    "distinguish")
            if drop_class not in ("window_unresolvable",
                                  "increment_write_unconfirmed"):
                raise RuntimeError(
                    "metering_record_unmetered: new row violates the declared "
                    f"drop_class vocabulary ({drop_class!r})")
            if not any(str(o.get("id")) == str(org_id)
                       for o in self.tables.get("organizations", [])):
                raise RuntimeError(
                    "metering_record_unmetered: org FK violation for "
                    f"{org_id!r}")
            now = _now_iso()
            rows = self.tables.setdefault("metering_unmetered_increments", [])
            row = next((r for r in rows
                        if str(r.get("org_id")) == str(org_id)
                        and r.get("lane") == lane
                        and r.get("drop_class") == drop_class), None)
            if row is None:
                row = {"org_id": str(org_id), "lane": lane,
                       "drop_class": drop_class, "increments": 0,
                       "last_error_type": p.get("p_error_type"),
                       "first_observed_at": now, "last_observed_at": now}
                rows.append(row)
            row["increments"] = int(row.get("increments") or 0) + n
            row["last_error_type"] = p.get("p_error_type")
            row["last_observed_at"] = now
            return row["increments"]
        if fn == "metering_unmetered_for_org":
            # #4779: the bounded per-org read (lanes x classes <= 12 rows).
            p = body or {}
            wanted = str(p.get("p_org_id"))
            return [
                {k: r.get(k) for k in
                 ("lane", "drop_class", "increments", "last_error_type",
                  "first_observed_at", "last_observed_at")}
                for r in sorted(
                    (r for r in self.tables.get(
                        "metering_unmetered_increments", [])
                     if str(r.get("org_id")) == wanted),
                    key=lambda r: (r.get("lane") or "",
                                   r.get("drop_class") or ""))
            ]
        if fn == "metering_unmetered_total":
            # #4779: ONE scalar over the cohort — a row cap cannot truncate it.
            p = body or {}
            wanted = {str(i) for i in (p.get("p_org_ids") or [])}
            return sum(int(r.get("increments") or 0)
                       for r in self.tables.get(
                           "metering_unmetered_increments", [])
                       if str(r.get("org_id")) in wanted)
        if fn == "cohort_org_ids_since":
            # #3665: array_agg over a bounded subquery — one row/one array,
            # so a row cap cannot truncate the org set. Mirror the SQL's
            # ``ORDER BY created_at, id LIMIT p_limit + 1``.
            p = body or {}
            since = str(p.get("p_since") or "")
            limit = int(p.get("p_limit") or 0)
            rows = [t for t in self.tables.get("organizations", [])
                    if t.get("id") and str(t.get("created_at") or "") > since]
            rows.sort(key=lambda t: (str(t.get("created_at") or ""),
                                     str(t["id"])))
            return [str(t["id"]) for t in rows[:limit + 1]]
        if fn == "claim_membership":
            # Emulate migration 20260813000004's SQL semantics over the
            # in-memory rows (mirrors the real SECURITY DEFINER function):
            #  1. resolve team from api_keys (lookup_hash + revoked_at IS
            #     NULL; REJECT created_via='bootstrap' session keys and
            #     expired keys)
            #  2. idempotent re-claim: owner (org_id, user_id) → noop
            #  3. find the NULL-user_id active owner row → 409 already_claimed
            #     when absent
            #  4. merge/promote when a (user_id, org_id) row exists (drop
            #     identity row first, copy key material, reactivate) else
            #     plain link (user_id set, identity NULL)
            #  5. teams.email overwrite (unconditional); cross-team collision
            #     → email_in_use (uq_teams_email parity)
            #  6. drop leftover placeholder (org_id='')
            # Errors raise RuntimeError with the RPC code embedded (the real
            # RPC raises → PostgREST 400 → supabase_control.claim_membership
            # maps the code via _CLAIM_ERROR_CODES).
            p = body or {}
            lookup = p.get("p_lookup_hash") or ""
            user_id = p.get("p_user_id")
            email = p.get("p_email")
            if not lookup:
                raise RuntimeError("claim_membership:key_required")
            if not user_id:
                raise RuntimeError("claim_membership:user_required")
            key = next((k for k in self.tables.get("api_keys", [])
                        if k.get("lookup_hash") == lookup
                        and k.get("revoked_at") is None), None)
            if key is None:
                raise RuntimeError("claim_membership:key_not_found")
            if key.get("created_via") == "bootstrap":
                raise RuntimeError("claim_membership:key_not_claimable")
            from datetime import datetime, timezone
            exp = key.get("expires_at")
            if exp is not None and isinstance(exp, str) \
                    and exp <= datetime.now(timezone.utc).isoformat():  # noqa: UP017
                raise RuntimeError("claim_membership:key_expired")
            org_id = key["org_id"]
            mem_rows = self.tables.setdefault("org_memberships", [])

            # idempotent re-claim (noop success)
            if any(m.get("org_id") == org_id and m.get("user_id") == user_id
                   and m.get("role") == "owner" and m.get("status") == "active"
                   for m in mem_rows):
                self._claim_migrate_created_by(org_id, user_id)
                return None

            owner = next((m for m in mem_rows
                          if m.get("org_id") == org_id
                          and m.get("role") == "owner"
                          and m.get("user_id") is None
                          and m.get("status") == "active"), None)
            if owner is None:
                raise RuntimeError("claim_membership:already_claimed")

            existing = next((m for m in mem_rows
                             if m.get("user_id") == user_id
                             and m.get("org_id") == org_id), None)
            if existing is not None:
                # merge/promote: drop identity row FIRST, then promote
                mem_rows.remove(owner)
                existing.update({"role": "owner", "status": "active",
                                 "identity": None,
                                 "lookup_hash": existing.get("lookup_hash")
                                                or owner.get("lookup_hash"),
                                 "key_hash": existing.get("key_hash")
                                             or owner.get("key_hash")})
            else:
                owner["user_id"] = user_id
                owner["identity"] = None

            # drop leftover placeholder (org_id='') for the user
            mem_rows[:] = [m for m in mem_rows
                           if not (m.get("user_id") == user_id
                                   and m.get("org_id") == "")]
            # #1765: created_by migration — anon-/reg- keys in the claiming
            # team are attributed to the claimer (teams.email is NEVER
            # written by claim — demotion, migration 20260827000001).
            self._claim_migrate_created_by(org_id, user_id)
            return None
        if fn == "user_identity_inventory":
            # #1765: mirror migration 20260827000001's SECURITY DEFINER RPC —
            # login_methods = oauth_count + email_method where
            # email_method := (email AND confirmed) OR has_password and
            # has_password := encrypted_password IS NOT NULL AND <> ''.
            p = body or {}
            uid = p.get("p_user_id")
            user = next((u for u in self.auth_users if u.get("id") == uid), None)
            ids = [i for i in self.auth_identities if i.get("user_id") == uid]
            if user is None and not ids:
                return {"methods": [], "has_password": False,
                        "email_method": False, "login_methods": 0,
                        "keys_tier": 0, "banner": {"show": False}}
            enc = (user or {}).get("encrypted_password")
            has_pwd = enc is not None and enc != ""
            email = (user or {}).get("email")
            confirmed = (user or {}).get("email_confirmed_at") is not None
            email_method = bool(email and confirmed) or has_pwd
            oauth = [i for i in ids if i.get("provider") not in ("email",)]
            login = len(oauth) + (1 if email_method else 0)
            keys_tier = sum(1 for k in self.tables.get("api_keys", [])
                            if k.get("created_by") == str(uid)
                            and k.get("revoked_at") is None
                            and k.get("enabled", True))
            return {
                "methods": [
                    {"id": i.get("id"), "provider": i["provider"],
                     "provider_id": i["provider_id"],
                     "email_confirmed_at": (user or {}).get("email_confirmed_at")}
                    for i in ids],
                "has_password": has_pwd, "email_method": email_method,
                "login_methods": login, "keys_tier": keys_tier,
                "banner": {"show": login <= 1
                           and not (email and confirmed and has_pwd)}}
        if fn == "reserve_unlink":
            # #1765: mirror reserve_unlink — TTL aging, ownership, floor
            # (login_methods - pending - 1 >= 2), and the one-pending-permit
            # invariant (partial unique index parity) with the SAME error
            # strings as the real RPC (test_unlink_two_tab depends on it).
            # The check+insert is ATOMIC under self._identity_lock (the real
            # backstop is the DB unique index; the fake must not double-grant).
            with self._identity_lock:
                p = body or {}
                uid = p.get("p_user_id")
                iid = p.get("p_identity_id")
                from datetime import datetime, timedelta, timezone
                now = datetime.now(UTC)
                permits = self.tables.setdefault("user_unlink_permits", [])
                for perm in permits:
                    if perm.get("user_id") == uid and perm.get("consumed_at") is None:
                        created = perm.get("created_at")
                        if created and created <= (now - timedelta(minutes=5)).isoformat():
                            perm["consumed_at"] = now.isoformat()
                if not any(i.get("id") == iid and i.get("user_id") == uid
                           for i in self.auth_identities):
                    raise RuntimeError("reserve_unlink:identity_not_found")
                inv = self.rpc("user_identity_inventory",
                               {"p_user_id": uid}, representation=True)
                login = int(inv["login_methods"])
                pending = sum(1 for p2 in permits
                              if p2.get("user_id") == uid and p2.get("consumed_at") is None)
                if login - pending - 1 < 2:
                    raise RuntimeError("reserve_unlink:floor_violated")
                if any(p2.get("user_id") == uid and p2.get("consumed_at") is None
                       for p2 in permits):
                    raise RuntimeError("reserve_unlink:floor_violated")
                permits.append({"id": str(uuid.uuid4()), "user_id": uid,
                                "identity_id": iid, "consumed_at": None,
                                "created_at": now.isoformat()})
                return {"status": "permit_granted", "identity_id": iid}
        if fn == "provision_team_with_token":
            # #1709 (20260814000001): the signup wrapper = provision_team + one
            # token row in the SAME emulated transaction. Unique-constraint
            # parity is checked BEFORE the provision (the real SQL rolls the
            # whole tx back on uq_agent_signup_tokens_team).
            p = body or {}
            th = p.get("p_signup_token_hash")
            tid = p.get("p_org_id") or ""
            if th:
                tokens = self.tables.setdefault("agent_signup_tokens", [])
                live = [t for t in tokens if t.get("org_id") == tid
                        and t.get("revoked_at") is None]
                if live:
                    raise RuntimeError(
                        "agent_signup_tokens: uq_agent_signup_tokens_team")
            self._provision_team_emulation(p)
            if th and not any(
                    t.get("token_hash") == th
                    for t in self.tables.get("agent_signup_tokens", [])):
                # ON CONFLICT (token_hash) DO NOTHING parity
                self.tables.setdefault("agent_signup_tokens", []).append({
                    "token_hash": th, "org_id": tid, "created_at": None,
                    "last_used_at": None, "revoked_at": None})
            return None
        if fn == "resolve_signup_token":
            # #1709: token → org_id (revocation-aware); NULL = unknown/revoked.
            from datetime import datetime, timezone
            p = body or {}
            th = p.get("p_token_hash") or ""
            tokens = self.tables.get("agent_signup_tokens", [])
            row = next((t for t in tokens
                        if t.get("token_hash") == th
                        and t.get("revoked_at") is None), None)
            if row is not None:
                row["last_used_at"] = datetime.now(timezone.utc).isoformat()  # noqa: UP017
                return row.get("org_id")
            return None
        if fn == "session_key_mint":
            # #1879: the whole session-mint critical section in ONE emulated
            # transaction, under the org lock (released at the end of THIS
            # call — exactly like the real RPC's commit).
            from datetime import datetime, timezone
            p = body or {}
            org_id = p.get("p_org_id") or ""
            user_id = p.get("p_user_id") or ""
            now = p.get("p_created_at")
            now_dt = _as_dt(now) or datetime.now(timezone.utc)  # noqa: UP017
            with self._mint_org_lock(org_id):
                key_rows = self.tables.setdefault("api_keys", [])
                if not any(o.get("id") == org_id
                           for o in self.tables.get("organizations", [])):
                    raise RuntimeError("session_key_mint: org not found")
                if self.mint_rendezvous is not None:
                    # Deterministic interleave point: the caller is INSIDE the
                    # lock here, so a second mint must block on it.
                    self.mint_rendezvous()
                rotated = False
                rotated_prefix = None
                if p.get("p_purpose") == "bootstrap":
                    cap = int(p.get("p_bootstrap_cap") or 3)
                    boot = [k for k in key_rows
                            if k.get("org_id") == org_id
                            and k.get("created_via") == "bootstrap"
                            and k.get("created_by") == user_id
                            and k.get("revoked_at") is None
                            and (_as_dt(k.get("expires_at")) is None
                                 or _as_dt(k.get("expires_at")) > now_dt)]
                    if len(boot) >= cap:
                        raise RuntimeError(
                            "session_key_mint: bootstrap cap reached")
                else:
                    max_keys = p.get("p_max_api_keys")
                    if max_keys is not None and self._slot_count(org_id, now) >= int(max_keys):
                        # older-OTHER: live, non-bootstrap, non-expired, owned
                        # by someone else (#750.10 / #1859 P3-1).
                        others = [k for k in key_rows
                                  if k.get("org_id") == org_id
                                  and k.get("revoked_at") is None
                                  and k.get("created_by") is not None
                                  and k.get("created_by") != user_id
                                  and k.get("created_via") != "bootstrap"
                                  and (_as_dt(k.get("expires_at")) is None
                                       or _as_dt(k.get("expires_at")) > now_dt)]
                        others.sort(key=lambda k: k.get("created_at") or "")
                        if others:
                            others[0]["revoked_at"] = now
                            # NO `_trigger_key_create` here: the real trigger is
                            # `AFTER INSERT ON public.api_keys` only
                            # (0015_abuse_events.sql), so a REVOKE must never
                            # emit a key_create abuse event (the rotation branch
                            # and the recover_team_key emulation don't either).
                            # Review P2: emitting one inflated key_create
                            # telemetry for rows that were never created, and
                            # `_abuse_evaluate_keys` consumes those events.
                            # FAIL-CLOSED RE-CHECK (#1879): the revoke frees a
                            # slot only if the target was still live.
                            if self._slot_count(org_id, now) >= int(max_keys):
                                raise RuntimeError(
                                    "session_key_mint: key limit reached")
                        else:
                            cands = [k for k in key_rows
                                     if k.get("org_id") == org_id
                                     and k.get("revoked_at") is None]
                            legacy = sorted(
                                [k for k in cands
                                 if k.get("created_by") is None
                                 and k.get("created_via") != "bootstrap"],
                                key=lambda k: k.get("created_at") or "")
                            own_recovery = sorted(
                                [k for k in cands
                                 if k.get("created_by") == user_id
                                 and k.get("created_via") == "recovery"],
                                key=lambda k: (k.get("last_used_at") is not None,
                                               k.get("last_used_at") or "",
                                               k.get("created_at") or ""))
                            own_boot = sorted(
                                [k for k in cands
                                 if k.get("created_by") == user_id
                                 and k.get("created_via") == "bootstrap"],
                                key=lambda k: k.get("created_at") or "")
                            rotatable = legacy or own_recovery or own_boot
                            if not rotatable:
                                raise RuntimeError(
                                    "session_key_mint: key limit reached")
                            rotatable[0]["revoked_at"] = now
                            rotated_prefix = rotatable[0].get("key_prefix")
                            if self._slot_count(org_id, now) >= int(max_keys):
                                raise RuntimeError(
                                    "session_key_mint: key limit reached")
                            rotated = True
                key_rows.append({
                    "id": p.get("p_key_id"),
                    "org_id": org_id,
                    "lookup_hash": p.get("p_lookup_hash"),
                    "key_prefix": p.get("p_key_prefix"),
                    "created_via": ("bootstrap" if p.get("p_purpose") == "bootstrap"
                                    else "recovery"),
                    "created_by": user_id,
                    "owner_user_id": (user_id if p.get("p_purpose") == "bootstrap"
                                      else None),
                    "created_at": now,
                    "revoked_at": None,
                    "expires_at": p.get("p_expires_at"),
                    "read_scope_mode": "legacy",
                    "read_graph_ids": [],
                })
                self._trigger_key_create(
                    org_id, p.get("p_key_id") or "",
                    "bootstrap" if p.get("p_purpose") == "bootstrap" else "recovery")
                return {"rotated": rotated, "rotated_key_prefix": rotated_prefix}
        if fn == "provision_api_key":
            # #1879: the atomic provisioned/rotate mint (cap gate + INSERT in
            # one emulated transaction under the org lock).
            p = body or {}
            org_id = p.get("p_org_id") or ""
            with self._mint_org_lock(org_id):
                if not any(o.get("id") == org_id
                           for o in self.tables.get("organizations", [])):
                    raise RuntimeError("provision_api_key: org not found")
                if self.mint_rendezvous is not None:
                    self.mint_rendezvous()
                max_keys = p.get("p_max_api_keys")
                credit = int(p.get("p_cap_slot_credit") or 0)
                if (max_keys is not None
                        and self._slot_count(org_id, p.get("p_created_at"))
                        - credit >= int(max_keys)):
                    raise RuntimeError("provision_api_key: key cap reached")
                key_rows = self.tables.setdefault("api_keys", [])
                if any(k.get("lookup_hash") == p.get("p_lookup_hash")
                       for k in key_rows):
                    # Mirrors uq_api_keys_lookup_hash: a plain INSERT raises,
                    # it is NOT an ON CONFLICT no-op (the caller must never
                    # receive a plaintext for a row it did not insert).
                    raise RuntimeError(
                        "provision_api_key: duplicate key value violates unique "
                        "constraint \"uq_api_keys_lookup_hash\"")
                key_rows.append({
                    "id": p.get("p_key_id"),
                    "org_id": org_id,
                    "lookup_hash": p.get("p_lookup_hash"),
                    "key_prefix": p.get("p_key_prefix"),
                    "created_via": p.get("p_created_via"),
                    "created_by": p.get("p_created_by"),
                    "owner_user_id": None,
                    "created_at": p.get("p_created_at"),
                    "revoked_at": None,
                    "expires_at": p.get("p_expires_at"),
                    "name": p.get("p_name"),
                    "graph_id": p.get("p_graph_id"),
                    "scopes": (p.get("p_scopes") if p.get("p_scopes") is not None
                               else []),
                    "created_by_key_id": p.get("p_created_by_key_id"),
                    "delegation_depth": p.get("p_delegation_depth"),
                    "read_scope_mode": "legacy",
                    "read_graph_ids": [],
                })
                self._trigger_key_create(org_id, p.get("p_key_id") or "",
                                         p.get("p_created_via"))
                return None
        if fn == "provision_api_key_v2":
            # #17316: asymmetric provisioned mint emulation.
            p = body or {}
            org_id = p.get("p_org_id") or ""
            with self._mint_org_lock(org_id):
                if not any(o.get("id") == org_id
                           for o in self.tables.get("organizations", [])):
                    raise RuntimeError("provision_api_key_v2: org not found")
                if self.mint_rendezvous is not None:
                    self.mint_rendezvous()
                max_keys = p.get("p_max_api_keys")
                credit = int(p.get("p_cap_slot_credit") or 0)
                if (max_keys is not None
                        and self._slot_count(org_id, p.get("p_created_at"))
                        - credit >= int(max_keys)):
                    raise RuntimeError("provision_api_key_v2: key cap reached")
                mode = p.get("p_read_scope_mode", "legacy")
                ids = p.get("p_read_graph_ids", [])
                if mode not in ("legacy", "selected", "all"):
                    raise RuntimeError(
                        "provision_api_key_v2: invalid read_scope_mode")
                if not isinstance(ids, list):
                    raise RuntimeError(
                        "provision_api_key_v2: read_graph_ids must be a JSON array")
                if len(ids) > 50:
                    raise RuntimeError(
                        "provision_api_key_v2: read_graph_ids exceeds 50 entries")
                if mode in ("legacy", "all") and ids:
                    raise RuntimeError(
                        "provision_api_key_v2: read_graph_ids must be empty for this mode")
                for gid in ids:
                    if (not isinstance(gid, str) or not gid
                            or gid == "default"):
                        raise RuntimeError(
                            "provision_api_key_v2: read_graph_ids entries must be "
                            "non-empty strings and never default")
                norm_ids = sorted(set(ids))
                graph_id = p.get("p_graph_id")
                if graph_id is not None and (graph_id == "default" or not any(
                        g.get("id") == graph_id
                        and g.get("org_id") == org_id
                        and g.get("status", "active") == "active"
                        for g in self.tables.get("graphs", []))):
                    raise RuntimeError(
                        "provision_api_key_v2: graph not found or not active: "
                        f"{graph_id}")
                for gid in norm_ids:
                    if gid == "default" or not any(
                            g.get("id") == gid
                            and g.get("org_id") == org_id
                            and g.get("status", "active") == "active"
                            for g in self.tables.get("graphs", [])):
                        raise RuntimeError(
                            "provision_api_key_v2: read graph not found or not active: "
                            f"{gid}")
                key_rows = self.tables.setdefault("api_keys", [])
                if any(k.get("lookup_hash") == p.get("p_lookup_hash")
                       for k in key_rows):
                    raise RuntimeError(
                        "provision_api_key_v2: duplicate key value violates unique "
                        "constraint \"uq_api_keys_lookup_hash\"")
                key_rows.append({
                    "id": p.get("p_key_id"),
                    "org_id": org_id,
                    "lookup_hash": p.get("p_lookup_hash"),
                    "key_prefix": p.get("p_key_prefix"),
                    "created_via": p.get("p_created_via"),
                    "created_by": p.get("p_created_by"),
                    "owner_user_id": None,
                    "created_at": p.get("p_created_at"),
                    "revoked_at": None,
                    "expires_at": p.get("p_expires_at"),
                    "name": p.get("p_name"),
                    "graph_id": graph_id,
                    "scopes": (p.get("p_scopes") if p.get("p_scopes") is not None
                               else []),
                    "created_by_key_id": p.get("p_created_by_key_id"),
                    "delegation_depth": p.get("p_delegation_depth"),
                    "read_scope_mode": mode,
                    "read_graph_ids": norm_ids,
                })
                self._trigger_key_create(org_id, p.get("p_key_id") or "",
                                         p.get("p_created_via"))
                return None
        if fn == "recover_team_key":
            # #1709: keyless recovery mint — atomic cap-check + insert under a
            # lock (emulates the RPC's FOR UPDATE row serialization so the
            # concurrency E2E can assert the cap never overshoots).
            from datetime import datetime, timezone
            p = body or {}
            th = p.get("p_token_hash") or ""
            tid = p.get("p_org_id") or ""
            lookup = p.get("p_lookup_hash") or ""
            with self._mint_org_lock(tid):
                tokens = self.tables.setdefault("agent_signup_tokens", [])
                row = next((t for t in tokens
                            if t.get("token_hash") == th
                            and t.get("revoked_at") is None
                            and t.get("org_id") == tid), None)
                if row is None:
                    raise RuntimeError(
                        "recover_team_key: token not found or revoked")
                if any(t.get("id") == tid and t.get("deleted_at")
                       for t in self.tables.get("organizations", [])):
                    raise RuntimeError("recover_team_key: team deleted")
                raw_cap = p.get("p_max_api_keys", 2)
                cap = None if raw_cap is None else int(raw_cap)
                key_rows = self.tables.setdefault("api_keys", [])
                now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
                if not any(k.get("lookup_hash") == lookup for k in key_rows):
                    # parity with the SQL reorder (review P2.8): the cap
                    # revoke fires ONLY when a key was genuinely inserted —
                    # a no-op retry with the same lookup_hash must never
                    # revoke a live key. (Count-before-insert with >= cap is
                    # outcome-equivalent to the SQL's count-after-insert with
                    # > cap.)
                    # #4550: the cap pool is the ONE predicate — `_slot_rows`
                    # (non-revoked, non-expired, non-bootstrap), exactly what
                    # the RPC's `api_key_slot_count` count and victim scan now
                    # share. Re-deriving the predicate inline here is what let
                    # the expiry arm go missing on this lane.
                    active = self._slot_rows(tid, now_iso)
                    if cap is not None and len(active) >= cap:
                        # #1872: the victim is the LEAST-RECENTLY-USED key
                        # (never-used first), mirroring recover_team_key's
                        # `(last_used_at IS NOT NULL) ASC, last_used_at ASC
                        # NULLS FIRST, created_at ASC NULLS FIRST` — NOT the
                        # oldest-created one (that rotated a live credential
                        # while an unused key sat beside it; #1854's bug class
                        # on the keyless lane). The row this call mints is not
                        # in `active` (it is appended below), which is the
                        # fake's structural equivalent of the RPC's
                        # `id IS DISTINCT FROM v_inserted_id` exclusion —
                        # without it a NULL-first order would make a
                        # freshly-minted key revoke itself.
                        victim = min(
                            active,
                            key=lambda k: (k.get("last_used_at") is not None,
                                           k.get("last_used_at") or "",
                                           k.get("created_at") or ""),
                        )
                        victim["revoked_at"] = now_iso
                    key_rows.append({
                        "id": f"key_{tid}_{lookup[:12]}",
                        "org_id": tid,
                        "lookup_hash": lookup,
                        "key_prefix": p.get("p_key_prefix") or tid[:8],
                        "created_via": "recovery",
                        "created_by": "st_" + th[:12],
                        # #1754 (c): the real RPC's created_at defaults to
                        # now() — a None here sorts as the OLDEST key in the
                        # cap-revoke targeting (min by created_at) and would
                        # be the cap-revoke target, masking revoke-oldest
                        # regressions in the Supabase lane.
                        "created_at": now_iso,
                        "expires_at": None,
                        "revoked_at": None,
                        "read_scope_mode": "legacy",
                        "read_graph_ids": [],
                    })
                    self._trigger_key_create(tid, f"key_{tid}_{lookup[:12]}",
                                             "recovery")
                return tid
        if fn == "revoke_signup_token":
            # #1715 (20260826000001): user-facing revocation — team-scoped +
            # idempotent (UPDATE ... WHERE token_hash AND org_id AND
            # revoked_at IS NULL); unknown/other-team/already-revoked is a
            # zero-row no-op, never an error.
            from datetime import datetime, timezone
            p = body or {}
            th = p.get("p_token_hash") or ""
            tid = p.get("p_org_id") or ""
            row = next((t for t in self.tables.get("agent_signup_tokens", [])
                        if t.get("token_hash") == th
                        and t.get("org_id") == tid), None)
            if row is not None and row.get("revoked_at") is None:
                row["revoked_at"] = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            return None
        if fn in ("hosted_kv_put", "hosted_kv_consume", "hosted_kv_get",
                  "hosted_lock_acquire", "hosted_lock_release",
                  "hosted_lock_renew"):
            # #17954: shared coordination emulations. Atomicity is modelled
            # under `_patch_lock` (the real table's PK / single UPSERT decides);
            # the SQL is the authority for cross-connection atomicity.
            import datetime as _coord_dt

            p = body or {}
            now = _utcnow()
            if fn == "hosted_kv_put":
                scope = p.get("p_scope")
                key = p.get("p_key")
                value = p.get("p_value")
                ttl = p.get("p_ttl_s")
                if not isinstance(scope, str) or not scope.strip():
                    raise RuntimeError("hosted_kv_put: scope is required")
                if not isinstance(key, str) or not key.strip():
                    raise RuntimeError("hosted_kv_put: key is required")
                if value is None:
                    raise RuntimeError("hosted_kv_put: value is required")
                if (not isinstance(ttl, (int, float))
                        or isinstance(ttl, bool) or ttl <= 0):
                    raise RuntimeError("hosted_kv_put: ttl must be positive")
                with self._patch_lock:
                    rows = self.tables.setdefault("hosted_coordination_kv", [])
                    _expired = sorted(
                        (r for r in rows if _ts(r["expires_at"]) <= now),
                        key=lambda r: _ts(r["expires_at"]))
                    for _r in _expired[:200]:
                        rows.remove(_r)
                    existing = next(
                        (r for r in rows
                         if r.get("scope") == scope
                         and r.get("kv_key") == key), None)
                    expires = (now + _coord_dt.timedelta(seconds=float(ttl))).isoformat()
                    if existing is None:
                        rows.append({
                            "scope": scope, "kv_key": key,
                            "value": copy.deepcopy(value),
                            "expires_at": expires,
                            "created_at": now.isoformat(),
                        })
                    else:
                        existing.update({
                            "value": copy.deepcopy(value),
                            "expires_at": expires,
                            "created_at": now.isoformat(),
                        })
                return None
            if fn == "hosted_kv_consume":
                scope = p.get("p_scope")
                key = p.get("p_key")
                if not isinstance(scope, str) or not isinstance(key, str):
                    return None
                with self._patch_lock:
                    rows = self.tables.setdefault("hosted_coordination_kv", [])
                    target = next(
                        (r for r in rows
                         if r.get("scope") == scope
                         and r.get("kv_key") == key
                         and _ts(r["expires_at"]) > now), None)
                    if target is None:
                        return None
                    # SQL deletes only the target live row; expired rows are
                    # left for the write RPCs' bounded prune.
                    rows.remove(target)
                    return copy.deepcopy(target.get("value"))
            if fn == "hosted_kv_get":
                scope = p.get("p_scope")
                key = p.get("p_key")
                if not isinstance(scope, str) or not isinstance(key, str):
                    return None
                with self._patch_lock:
                    target = next(
                        (r for r in self.tables.get(
                            "hosted_coordination_kv", [])
                         if r.get("scope") == scope
                         and r.get("kv_key") == key
                         and _ts(r["expires_at"]) > now), None)
                    return (copy.deepcopy(target.get("value"))
                            if target is not None else None)
            if fn == "hosted_lock_acquire":
                key = p.get("p_key")
                owner = p.get("p_owner")
                ttl = p.get("p_ttl_s")
                if not isinstance(key, str) or not key.strip():
                    return False
                if not isinstance(owner, str) or not owner.strip():
                    return False
                if (not isinstance(ttl, (int, float))
                        or isinstance(ttl, bool) or ttl <= 0):
                    return False
                with self._patch_lock:
                    rows = self.tables.setdefault(
                        "hosted_coordination_locks", [])
                    _expired = sorted(
                        (r for r in rows if _ts(r["expires_at"]) <= now),
                        key=lambda r: _ts(r["expires_at"]))
                    for _r in _expired[:200]:
                        rows.remove(_r)
                    existing = next(
                        (r for r in rows if r.get("lock_key") == key), None)
                    expires = (now + _coord_dt.timedelta(seconds=float(ttl))).isoformat()
                    if existing is None:
                        rows.append({
                            "lock_key": key, "owner": owner,
                            "acquired_at": now.isoformat(),
                            "expires_at": expires,
                        })
                        return True
                    if _ts(existing["expires_at"]) <= now or existing["owner"] == owner:
                        existing.update({
                            "owner": owner,
                            "acquired_at": now.isoformat(),
                            "expires_at": expires,
                        })
                        return True
                    return False
            if fn == "hosted_lock_renew":
                key = p.get("p_key")
                owner = p.get("p_owner")
                ttl = p.get("p_ttl_s")
                if not isinstance(key, str) or not key.strip():
                    return False
                if not isinstance(owner, str) or not owner.strip():
                    return False
                if (not isinstance(ttl, (int, float))
                        or isinstance(ttl, bool) or ttl <= 0):
                    return False
                with self._patch_lock:
                    rows = self.tables.setdefault(
                        "hosted_coordination_locks", [])
                    existing = next(
                        (r for r in rows
                         if r.get("lock_key") == key
                         and r.get("owner") == owner
                         and _ts(r["expires_at"]) > now), None)
                    if existing is None:
                        return False
                    existing["expires_at"] = (
                        now + _coord_dt.timedelta(seconds=float(ttl))).isoformat()
                    return True
            # hosted_lock_release
            key = p.get("p_key")
            owner = p.get("p_owner")
            if not isinstance(key, str) or not isinstance(owner, str):
                return False
            with self._patch_lock:
                rows = self.tables.setdefault(
                    "hosted_coordination_locks", [])
                before = len(rows)
                self.tables["hosted_coordination_locks"] = [
                    r for r in rows
                    if not (r.get("lock_key") == key
                            and r.get("owner") == owner)
                ]
                return len(self.tables["hosted_coordination_locks"]) < before
        if fn == "provision_team":
            # #1765: uq_member_identity_active parity — an UNCLAIMED owner row
            # with the same identity must reject the second (the register race
            # backstop). Mirrors the 20260827000001 partial unique index.
            p = body or {}
            identity = p.get("p_identity")
            uid = p.get("p_user_id")
            if uid is None and identity:
                with self._identity_lock:  # atomic check+insert (register race)
                    mem = self.tables.setdefault("org_memberships", [])
                    # same (identity, org_id) row is an UPSERT (in-place);
                    # only a DIFFERENT team with the same unclaimed owner
                    # identity hits uq_member_identity_active
                    org_id = p.get("p_org_id")
                    if any(m.get("identity") == identity
                           and m.get("role") == "owner"
                           and m.get("status") == "active"
                           and m.get("user_id") is None
                           and m.get("org_id") != org_id
                           for m in mem):
                        raise RuntimeError(
                            "duplicate key value violates unique constraint "
                            "\"uq_member_identity_active\"")
        if fn == "purge_org_record":
            # #7968 / PR #8179 P2: the SECURITY DEFINER org-erasure RPC
            # (migration 20261012000005). It sets
            # `app.record_journal_purge='on'` transaction-locally so the
            # organizations -> graphs -> journal_event cascade may pass the
            # append-only trigger, then hard-deletes the org row. The fake
            # models the OBSERVABLE effect (the org row is gone) — the GUC
            # and the cascade are the real DB's, exercised by the PGlite
            # suite. Returning None for this fn silently would let
            # `purge_org_control_plane` leave the org row behind and hide the
            # defect the RPC fixes.
            oid = (body or {}).get("p_org_id")
            self.tables["organizations"] = [
                t for t in self.tables.get("organizations", [])
                if t.get("id") != oid
            ]
            return None
        if fn == "promote_default_graph":
            # #10180 — the atomic default-graph move (migration
            # 20261102000001). Modelled as the ONE transaction the real plpgsql
            # function is: demote → promote → org namespace, with the
            # one-live-default UNIQUE INDEX checked at the end of every
            # mutation and a refusal raising BEFORE anything is committed.
            #
            # The index check is the point of the emulation. A double that let
            # two live `kind='default'` rows accumulate would make the
            # invariant test pass against a state the real database rejects —
            # a false-green generator for exactly the defect #10180 exists to
            # close.
            return self._rpc_promote_default_graph(dict(body or {}))
        if fn != "provision_team":
            return None
        return self._provision_team_emulation(body or {})

    # ── #10180: the default-graph move, emulated ATOMICALLY ────────────────
    def _live_default_rows(self, org_id: str) -> list[dict]:
        """`kind='default' AND status <> 'deleted'` rows, in table order.

        The predicate of `uq_graphs_org_default_active` (20261028000001),
        verbatim — a tombstone beside an active row is legal, two live rows are
        not.
        """
        return [r for r in self.tables.get("graphs", [])
                if r.get("org_id") == org_id
                and r.get("kind") == "default"
                and (r.get("status") or "active") != "deleted"]

    def _assert_one_live_default(self, org_id: str) -> None:
        """Raise exactly as Postgres would when the partial index is violated."""
        if len(self._live_default_rows(org_id)) > 1:
            raise RuntimeError(
                'duplicate key value violates unique constraint '
                '"uq_graphs_org_default_active"')

    def _graph_eligibility_transition(
        self, row: dict, *, old_kind: object, old_status: object,
        old_deleted_at: object, old_namespace: object,
    ) -> None:
        """Mirror the 20261229030000 trigger on public.graphs transitions.

        Any change of the active-default eligibility predicate, or a namespace
        change while active-default, ENDS the old eligibility period and
        discards its durable schedule + eligibility state transactionally.
        """
        old_status_norm = old_status or "active"
        new_status_norm = row.get("status") or "active"
        old_eligible = (
            old_kind == "default" and old_status_norm == "active"
            and old_deleted_at is None)
        new_eligible = (
            row.get("kind") == "default" and new_status_norm == "active"
            and row.get("deleted_at") is None)
        if (old_eligible is not new_eligible
                or (new_eligible and old_namespace != row.get("namespace"))):
            for table in ("memory_consolidation_schedule",
                          "memory_consolidation_eligibility"):
                if table in self.tables:
                    self.tables[table] = [
                        r for r in self.tables[table]
                        if not (r.get("org_id") == row.get("org_id")
                                and r.get("graph_id") == row.get("id"))
                    ]

    def _org_eligibility_transition(
        self, row: dict, *, old_deleted_at: object,
    ) -> None:
        """Mirror the 20261229030000 trigger on organizations.deleted_at."""
        old_active = old_deleted_at is None
        new_active = row.get("deleted_at") is None
        if old_active is not new_active:
            for table in ("memory_consolidation_schedule",
                          "memory_consolidation_eligibility"):
                if table in self.tables:
                    self.tables[table] = [
                        r for r in self.tables[table]
                        if r.get("org_id") != row.get("id")
                    ]

    def _rpc_promote_default_graph(self, p: dict) -> dict:
        org_id = p.get("p_org_id")
        graph_id = p.get("p_graph_id")
        if not org_id or not graph_id:
            raise RuntimeError(
                "promote_default_graph: org_id and graph_id are required")
        if not any(o.get("id") == org_id
                   for o in self.tables.get("organizations", [])):
            raise RuntimeError(
                f"promote_default_graph: unknown organization {org_id}")
        target = next(
            (r for r in self.tables.get("graphs", [])
             if r.get("id") == graph_id and r.get("org_id") == org_id), None)
        if target is None:
            raise RuntimeError("promote_default_graph: graph not found")
        status = target.get("status") or "active"
        if status == "deleted":
            raise RuntimeError("promote_default_graph: graph is in the trash")
        if status != "active":
            raise RuntimeError("promote_default_graph: graph is not active")
        if target.get("kind") == "default":
            # Idempotent success: no GRAPH row moves (so a retry cannot churn).
            # The one write this arm may make is the §3 repair of a drifted
            # `organizations.graph_name` — modelled here because the real
            # function does it and reports `namespace_repaired`.
            #
            # ⛔ The POST-CONDITION is checked on THIS arm too, exactly as the
            # SQL does (#10452 review round 8, P2): the arm returns before the
            # demote, so a double that answered `ok` here could green-light a
            # verb that reports `already_default: true` over an org still
            # holding two active defaults. `count != 1` (not `> 1`) because the
            # target is read as an active default just above.
            active = [r for r in self._live_default_rows(org_id)
                      if (r.get("status") or "active") == "active"]
            if len(active) != 1:
                raise RuntimeError(
                    "promote_default_graph: the org already holds more than "
                    "one active default, so promoting the current default "
                    "cannot repair it")
            repaired = False
            ns = target.get("namespace")
            if ns:
                for o in self.tables.get("organizations", []):
                    if o.get("id") == org_id and o.get("graph_name") != ns:
                        o["graph_name"] = ns
                        repaired = True
            return {"ok": True, "already_default": True,
                    "graph_id": graph_id, "name": target.get("name"),
                    "namespace": ns,
                    "previous_default_graph_id": graph_id,
                    "namespace_repaired": repaired}
        # ⛔ A target the ORG-WIDE LANES CANNOT FOLLOW is refused, exactly as the
        # SQL refuses it (#10452 review round 8, P1). The resolvers derive the
        # default from `organizations.graph_name` through ONE shape test, so
        # promoting a namespace of any other shape would succeed here and then
        # send every org-wide lane to the graph this very call demotes. Mirror of
        # the SQL's `left(...) = ...` prefix comparison (NOT `LIKE`: `_` is a
        # wildcard), built from the gate's OWN list so the two cannot drift.
        # ⛔ The bare `team_{org_id}` is deliberately NOT accepted (round 9, P1):
        # the historical open resolves `org_{org_id}`, not `team_{org_id}`.
        ns = target.get("namespace")
        if ns is not None:
            from tortoise.supabase_control import per_graph_namespace_prefixes

            followable = (
                ns == f"org_{org_id}"
                or ns.startswith(per_graph_namespace_prefixes(org_id)))
            if not followable:
                raise RuntimeError(
                    "promote_default_graph: the target namespace is not one "
                    "the org-wide lanes can follow")

        # Demote-then-promote: the only order the unique index permits (a
        # UNIQUE INDEX is checked per row). Both rows change before the index
        # is re-checked, so the intermediate zero-default state is invisible —
        # this fake keeps the same all-or-nothing shape by validating before
        # mutating and by rolling back on a raise.
        #
        # ⛔ The DEMOTE has NO row-count guard, exactly like the SQL: the real
        # statement demotes EVERY non-deleted `kind='default'` row other than
        # the target, so PRE-EXISTING duplicate-default drift is CONVERGED by
        # the call, not refused (uniqueness is a property of the AFTER-state,
        # and the migration's header lists "pre-existing duplicate-default
        # drift making the demote touch two rows" among the states its
        # POST-CONDITION covers). A stricter double would red the verb for a
        # state Postgres returns `ok` on — the double must model the function,
        # and the function's "never two" guard is the index, checked after.
        previous = [r for r in self._live_default_rows(org_id)
                    if r.get("id") != graph_id]
        # The receipt names ONE previous id: plpgsql's non-STRICT `RETURNING …
        # INTO` keeps the FIRST row when the demote touches several.
        prev = previous[0] if previous else None
        snapshot = ([dict(r) for r in self.tables.get("graphs", [])],
                    [dict(o) for o in self.tables.get("organizations", [])])
        schedule_snapshot = (
            [dict(r) for r in self.tables.get("memory_consolidation_schedule", [])]
            if "memory_consolidation_schedule" in self.tables else None)
        eligibility_snapshot = (
            [dict(r) for r in self.tables.get("memory_consolidation_eligibility", [])]
            if "memory_consolidation_eligibility" in self.tables else None)
        try:
            for row in previous:
                old_kind = row.get("kind")
                old_status = row.get("status")
                old_deleted = row.get("deleted_at")
                old_ns = row.get("namespace")
                row["kind"] = "custom"
                self._graph_eligibility_transition(
                    row, old_kind=old_kind, old_status=old_status,
                    old_deleted_at=old_deleted, old_namespace=old_ns)
            target_old_kind = target.get("kind")
            target_old_status = target.get("status")
            target_old_deleted = target.get("deleted_at")
            target_old_ns = target.get("namespace")
            target["kind"] = "default"
            self._graph_eligibility_transition(
                target, old_kind=target_old_kind, old_status=target_old_status,
                old_deleted_at=target_old_deleted, old_namespace=target_old_ns)
            if target.get("namespace"):
                for o in self.tables.get("organizations", []):
                    if o.get("id") == org_id:
                        o["graph_name"] = target["namespace"]
            self._assert_one_live_default(org_id)
            # The real function's POST-CONDITION (see the migration): exactly
            # one ACTIVE default, and it is the target. Modelled so a double
            # cannot report `ok` over a state the real RPC would roll back.
            active = [r for r in self._live_default_rows(org_id)
                      if (r.get("status") or "active") == "active"]
            if len(active) != 1 or active[0].get("id") != graph_id:
                raise RuntimeError(
                    "promote_default_graph: the default did not move "
                    f"(org {org_id} has no single active default at "
                    f"{graph_id} after the move)")
        except Exception:
            self.tables["graphs"], self.tables["organizations"] = snapshot
            for table, snap in (
                ("memory_consolidation_schedule", schedule_snapshot),
                ("memory_consolidation_eligibility", eligibility_snapshot),
            ):
                if snap is None:
                    self.tables.pop(table, None)
                else:
                    self.tables[table] = snap
            raise
        return {"ok": True, "already_default": False,
                "graph_id": graph_id, "name": target.get("name"),
                "namespace": target.get("namespace"),
                "previous_default_graph_id": (prev or {}).get("id"),
                "previous_namespace": (prev or {}).get("namespace")}

    def _provision_team_emulation(self, p: dict) -> None:
        """The provision_team RPC body (migration 0010) over the in-memory
        rows — shared by the plain RPC and the #1709 wrapper."""
        org_id = p.get("p_org_id") or ""
        org_name = p.get("p_org_name") or ""
        api_key = p.get("p_api_key") or ""
        lookup = p.get("p_lookup_hash")
        user_id = p.get("p_user_id")
        identity = p.get("p_identity")
        if not org_id or not org_name:
            raise RuntimeError("provision_team: required parameters missing")
        # #1716 all-or-none key guard (mirrors the RPC's SQL IS NULL
        # semantics EXACTLY — Python truthiness would diverge on "" values:
        # falsy-but-NOT-NULL): the three key params are ALL provided (a
        # minted key) or ALL None (keyless — the onboarding sub-team path) —
        # never a partial set.
        key_params = [p.get("p_api_key"), p.get("p_key_hash"),
                      p.get("p_lookup_hash")]
        n_present = sum(v is not None for v in key_params)
        if n_present not in (0, 3):
            raise RuntimeError(
                "provision_team: p_api_key/p_key_hash/p_lookup_hash must be "
                "all provided or all NULL (keyless)")
        if (user_id is None) == (identity is None):
            raise RuntimeError(
                "provision_team: exactly one of p_user_id / p_identity is required")

        # teams upsert on id (exactly one row)
        team_rows = self.tables.setdefault("organizations", [])
        team = next((t for t in team_rows if t.get("id") == org_id), None)
        if team is None:
            team = {"id": org_id, "name": org_name, "tier": p.get("p_tier", "free"),
                    "graph_name": p.get("p_graph_name", f"org_{org_id}"),
                    "max_users": p.get("p_max_users", 1),
                    "max_graphs": p.get("p_max_graphs", 1),
                    "ops_allowance": p.get("p_ops_allowance", 10000),
                    "graph_size_cap": p.get("p_graph_size_cap", 10000),
                    # #1859 P3-2: points-cap override column (migration
                    # 20260817000001, nullable — NULL = use graph_size_cap).
                    "max_points": None,
                    # #1148: dashboard key-login acceptance (migration default true)
                    "dashboard_key_login": True}
            if p.get("p_email"):
                team["email"] = p["p_email"]
            team_rows.append(team)
        else:
            team["name"] = org_name
            if p.get("p_email"):
                team["email"] = p["p_email"]

        # membership: refresh in place (user_id,org_id) or (identity,org_id),
        # else insert exactly one row
        mem_rows = self.tables.setdefault("org_memberships", [])
        if user_id is not None:
            mem = next((m for m in mem_rows
                        if m.get("user_id") == user_id and m.get("org_id") == org_id),
                       None)
            anchor = {"user_id": user_id}
        else:
            mem = next((m for m in mem_rows
                        if m.get("identity") == identity and m.get("org_id") == org_id),
                       None)
            anchor = {"user_id": None, "identity": identity}
        if mem is None:
            mem = {"id": uuid.uuid4().hex[:26], "org_id": org_id,
                   "org_name": org_name, "api_key": api_key,
                   "key_hash": p.get("p_key_hash") or "",
                   "lookup_hash": lookup,
                   "graph_name": p.get("p_graph_name", f"org_{org_id}"),
                   "role": "owner", "status": "active",
                   "created_at": None}
            mem.update(anchor)
            mem_rows.append(mem)
        else:
            mem.update({"org_name": org_name, "api_key": api_key,
                        "key_hash": p.get("p_key_hash") or "",
                        "lookup_hash": lookup, "role": "owner",
                        "status": "active"})

        # api_keys: deterministic id, ON CONFLICT (lookup_hash) DO NOTHING
        # (a re-provision inserts nothing → the 0015 trigger fires nothing —
        # no duplicate key_create event; cycle-2 test note). #1716: keyless
        # provision (all-NULL key params) writes NO api_keys row — the team
        # stays keyless until a session-key mint (mirrors the RPC's
        # conditional insert; no api_keys row → no 0015 key_create event).
        if lookup is not None:
            key_rows = self.tables.setdefault("api_keys", [])
            if not any(k.get("lookup_hash") == lookup for k in key_rows):
                key_rows.append({
                    "id": f"key_{org_id}_{lookup[:12]}",
                    "org_id": org_id,
                    "lookup_hash": lookup,
                    "key_prefix": p.get("p_key_prefix") or org_id[:8],
                    "created_via": "provisioned",
                    "created_by": str(user_id) if user_id is not None else identity,
                    "created_at": None,
                    "expires_at": None,
                    "revoked_at": None,
                    "read_scope_mode": "legacy",
                    "read_graph_ids": [],
                })
                self._trigger_key_create(org_id, f"key_{org_id}_{lookup[:12]}",
                                         "provisioned")
        return None


    def _trigger_key_create(self, org_id: str, key_id: str,
                            created_via: str | None) -> None:
        """Migration 0015 trigger emulation: AFTER INSERT on api_keys →
        key_create abuse event, EXCLUDING created_via='bootstrap'."""
        if created_via == "bootstrap":
            return
        from datetime import datetime, timezone
        self.tables.setdefault("abuse_events", []).append(
            {"org_id": org_id, "event_type": "key_create", "weight": 1,
             "key_id": key_id,
             "created_at": datetime.now(timezone.utc).isoformat()})  # noqa: UP017

    def fail_query(self, *, table=None, method=None, select=None, filters=None,
                   match=None, times: int = 1, after_mutation: bool = False,
                   exc: Exception | None = None) -> None:
        """Install a fault injector (#2863). The first unexhausted injector whose
        predicate accepts the call fires. Provide either the simple attribute matches
        or (preferred) ``match=fn(table, method, select, filters) -> bool`` — a callable
        does NOT go stale when a production select list changes (two review cycles were
        lost to hand-written select literals that never matched). ``after_mutation=True``
        applies the write THEN raises — the commit-then-lost-response case a plain
        raise-on-N cannot express."""
        self._faults.append({
            "table": table, "method": method, "select": select, "filters": filters,
            "match": match, "consumed": False,
            "times": times, "after_mutation": after_mutation,
            "exc": exc or RuntimeError("Supabase unreachable (simulated)"),
        })
        _FAULT_CPS.append(self)          # module-level registry: the guard's only view
                                         # of a bare `FakeControlPlane()` built by a test

    def fail_rpc(self, fn: str, *, after_commit: bool = True, times: int = 1,
                 exc: Exception | None = None) -> None:
        """#3025: make an RPC raise at the SEAM rather than inside it.

        `after_commit=True` models the ONE failure a transaction cannot remove: the
        function COMMITTED and the HTTP response never arrived. `after_commit=False`
        raises before the call is dispatched at all (nothing ran).

        This is deliberately a different injector from `fail_query`, which raises
        from a table call INSIDE the emulated transaction — and the emulator then
        rolls the whole thing back. Making the real seam's two shapes
        distinguishable is what lets the lost-response residue be tested while the
        rollback path stays honest.
        """
        self._rpc_faults.append({
            "fn": fn, "after_commit": after_commit, "consumed": False,
            "times": times,
            "exc": exc or RuntimeError("Supabase unreachable (simulated)"),
        })
        _FAULT_CPS.append(self)

    def _take_rpc_fault(self, fn: str) -> dict | None:
        for fault in self._rpc_faults:
            if fault["times"] <= 0 or fault["fn"] != fn:
                continue
            fault["times"] -= 1
            fault["consumed"] = True
            return fault
        return None

    def unfired_faults(self) -> list[dict]:
        """Injectors that did not do what the test intended — either never fired, or
        fired fewer times than `times` asked for. A test MUST fail on these; a stale
        matcher is otherwise a silent green test."""
        return ([f for f in self._faults if not f["consumed"] or f["times"] > 0]
                + [f for f in self._rpc_faults
                   if not f["consumed"] or f["times"] > 0])

    def _take_fault(self, table, method, select, filters):
        for fault in self._faults:
            if fault["times"] <= 0:
                continue
            # The table filter applies INDEPENDENTLY of `match` — otherwise a
            # shape-scoped injector would also fire on the other token table
            # (the rollback and lane 3 are both select-less PATCHes).
            if fault["table"] is not None and fault["table"] != table:
                continue
            if (fault["match"] is not None
                    and not fault["match"](table, method, select, filters)):
                continue
            if fault["method"] is not None and fault["method"] != method:
                continue
            if fault["select"] is not None and list(fault["select"]) != list(select or []):
                continue
            if fault["filters"] is not None and list(fault["filters"]) != list(filters or []):
                continue
            fault["times"] -= 1
            fault["consumed"] = True
            return fault
        return None

    def query(self, table: str, *, select: list[str] | None = None,
              filters: list[tuple[str, str, object]] | None = None,
              method: str = "GET", json_body: dict | None = None,
              order: str | None = None, limit: int | None = None,
              timeout: object | None = None,
              on_conflict: str | None = None,
              resolution: str | None = None,
              in_filter: tuple[str, object] | None = None) -> list[dict]:
        # ``timeout`` mirrors the real SupabaseControlPlane per-request
        # override (#2850/#2988): the health probe passes a composed
        # httpx.Timeout here. The fake performs no I/O, so it is accepted and
        # ignored — but it MUST be accepted, or the probe's query would raise
        # TypeError and /health/ready would 503 in tests.
        _ = timeout
        fault = self._take_fault(table, method, select, filters)
        if fault is not None and not fault["after_mutation"]:
            raise fault["exc"]
        result = self._query_impl(table, select=select, filters=filters, method=method,
                                  json_body=json_body, order=order, limit=limit,
                                  on_conflict=on_conflict, resolution=resolution,
                                  in_filter=in_filter)
        if fault is not None:
            raise fault["exc"]
        return result

    def query_with_total(self, table: str, *, select: list[str] | None = None,
                         filters: list[tuple[str, str, object]] | None = None,
                         method: str = "GET", json_body: dict | None = None,
                         order: str | None = None, limit: int | None = None,
                         timeout: object | None = None,
                         count_exact: bool = False,
                         on_conflict: str | None = None,
                         resolution: str | None = None,
                         in_filter: tuple[str, object] | None = None,
                         ) -> tuple[list[dict], int | None]:
        """#5388: the total-aware shape of :meth:`query`.

        The fake has no PostgREST ``Content-Range`` header, so it reports
        ``total=None`` — "the server did not state a count" — which is the
        honest double, NOT ``len(rows)`` (that would assert the page is always
        the whole result set and hide exactly the bug #5388 is about).

        A test that needs a KNOWN total must override this method (see
        ``tests/test_5388_org_enumeration_completeness.py``), which is the only
        way to exercise the complete-vs-truncated decision.
        """
        _ = count_exact
        # #5388: KEYSET paging. The cursor is an `id > last` filter, not an
        # offset — offset paging on a moving window can serve a row twice and
        # skip an original while still satisfying a stated total. The cursor
        # filter is stripped before delegating (the fake's `query` does not
        # implement ordering/range semantics) and applied here.
        last = None
        rest = []
        for f in (filters or []):
            if len(f) == 3 and f[0] == "id" and f[1] == "gt":
                last = f[2]
            else:
                rest.append(f)
        extra_kw = {"in_filter": in_filter} if in_filter is not None else {}
        rows_all = self.query(table, select=select, filters=rest or None,
                              method=method, json_body=json_body, order=order,
                              limit=None, timeout=timeout,
                              on_conflict=on_conflict, resolution=resolution,
                              **extra_kw)
        if last is not None:
            rows_all = [r for r in rows_all if r.get("id") and r["id"] > last]
        page = rows_all[:limit] if limit is not None else rows_all
        return page, None

    def query_by_ids(self, table: str, column: str, ids, *,
                     select: list[str] | None = None,
                     filters: list[tuple[str, str, object]] | None = None,
                     cursor: str = "id", chunk_size: int = 100,
                     max_url_chars: int = 2048, page_size: int = 1000,
                     max_pages: int = 100,
                     timeout: object | None = None) -> tuple[list[dict], bool]:
        from tortoise.supabase_control import SupabaseControlPlane
        return SupabaseControlPlane.query_by_ids(
            self, table, column, ids, select=select, filters=filters,
            cursor=cursor, chunk_size=chunk_size, max_url_chars=max_url_chars,
            page_size=page_size, max_pages=max_pages, timeout=timeout)

    def query_all(self, table: str, *, select: list[str] | None = None,
                  filters: list[tuple[str, str, object]] | None = None,
                  cursor: str = "id", page_size: int = 100,
                  max_pages: int = 100, timeout: object | None = None,
                  ) -> tuple[list[dict], bool]:
        """#4038 shape: walk EVERY matching row and certify completeness.

        The fake has no ``db-max-rows`` cap and no proxy in front of it, so a
        full read IS the whole set — returning ``complete=True`` is the honest
        double, not a claim the real client may make. A test that needs a
        TRUNCATED or uncertifiable walk must override this method (the same rule
        :meth:`query_with_total` states), which is the only way to exercise the
        complete-vs-truncated decision.

        ⛔ THE ``cursor``-IN-``select`` PRECONDITION IS MIRRORED, not dropped.
        The real seam raises ``ValueError`` when a caller asks for a walk but
        leaves the cursor column out of ``select`` (the cursor is read from the
        rows to advance) — and a fake that ``del``s the argument can never red
        on it. That matters the moment a call site STARTS depending on it (this
        was measured: ``_org_graph_names`` changed ``select=["namespace"]`` to
        ``select=["id", "namespace"]`` precisely to satisfy it). Without the
        mirror, dropping ``id`` back out leaves every caller's tests green while
        the real store refuses the walk and the org is never purged.
        """
        if select is not None and cursor not in select:
            raise ValueError(
                f"query_all: select must include the cursor column {cursor!r} "
                "— the cursor is read from the rows to continue the walk")
        del page_size, max_pages  # no paging: the fake is uncapped
        # ⛔ READ THROUGH `query_with_total` WHEN THE SEAM HAS IT — the real walk
        # does (``supabase_control.py:679``), and a fake that bypassed it would
        # SHADOW a subclass's total-aware override: the override becomes dead
        # code and its test stays green while exercising the other branch. That
        # defect was measured once already on this very fake (`test_billing`'s
        # `_Cp`, which had to grow a `query_all: None` hatch because of it).
        # No `limit`: the double is uncapped, so one page IS the whole set.
        total_aware = getattr(self, "query_with_total", None)
        if callable(total_aware):
            rows, total = total_aware(
                table, select=select, filters=filters, order=cursor,
                timeout=timeout, count_exact=True)
        else:
            rows, total = self.query(table, select=select, filters=filters,
                                     timeout=timeout), None
        return list(rows), self._certifiable(rows, total, cursor)

    @staticmethod
    def _certifiable(rows, total, cursor: str) -> bool:
        """Derive `complete` the way the real walk does — never assert it.

        ``SupabaseControlPlane.query_all`` certifies only when ALL THREE of its
        gates pass: (1) the walk could ADVANCE from every page it saw (a page
        where NO row carries a cursor value leaves ``advanceable`` empty, so it
        breaks with ``exhausted`` False); (2) every page is STRICTLY ASCENDING on
        the cursor (`if any(a >= b for a, b in itertools.pairwise(advanceable)):
        break` — a server that ignored `order` would otherwise step OVER rows and
        still certify); and (3) a stated total, if any, was met. The uncapped
        double reaches the end in one page, so "the page advances AND is
        ascending" IS "the walk could finish".

        ⛔ A MIXED PAGE IS NOT REFUSED — only a wholly uncursored one is. The
        real check is ``advanceable = [c for c in cursors if c]; if not
        advanceable: break``: a page carrying at least one cursor still ADVANCES
        (from its cursored rows, which the others cannot move) and the uncursored
        rows are kept in ``rows``. Requiring EVERY row to carry one would be
        STRICTER than production and would refuse walks the real store completes
        — the "an org can never be purged" direction, inverted. So this mirrors
        the real rule exactly: refuse only a page with no cursor at all.

        ⛔ AND IT IS LOAD-BEARING, not pedantry: three deprovision fixtures
        passed ``graphs`` rows carrying only ``namespace`` — a page with NO
        cursor anywhere, which the real walk refuses (``cursors=[None, …]`` →
        never certified → ``_org_graph_names`` raises). They were green only
        because this double certified unconditionally. The same argument the
        `cursor`-in-`select` check above makes, applied to the half that actually
        decides the certificate.
        """
        if not rows:
            # An EMPTY page is the sound end-of-walk signal (`if not page:
            # exhausted = True`) — the ONE thing the real walk trusts — so it
            # certifies unless a stated total says more rows exist.
            #
            # ⛔ AND THAT IS NOT A DETAIL: the real walk has TWO branches, and this
            # double mirrors BOTH — `if not page: exhausted = True; break`
            # (certifies) and, below, `advanceable = [c for c in cursors if c];
            # if not advanceable: break` (refuses). Answering False here would be
            # STRICTER than production in the direction that matters to a purge:
            # `_org_graph_names` RAISES on an uncertified walk, so an org owning NO
            # custom graphs could never be purged at all. Pinned both ways below
            # (`TestTheSharedDoubleDerivesItsCertificate`).
            return total is None or total <= 0
        cursors = [r.get(cursor) if isinstance(r, dict) else None for r in rows]
        if not any(cursors):
            return False
        # The stated-total arm compares DISTINCT CURSOR VALUES, not rows — the
        # real certificate is `len(seen) >= total` where `seen` is the set of
        # cursor values (a page may carry a row whose cursor could not be read,
        # and that row is kept in `rows` but cannot satisfy a total). Counting
        # rows here would certify a walk production refuses.
        # GATE 2 — STRICTLY ASCENDING. Mirrored because omitting it is the LOOSE
        # direction: a duplicated or descending page certifies here while the
        # store refuses the walk, and `_org_graph_names` deprovisions whatever the
        # double certified. `tools/…`-independent: it is two lines of the real rule.
        advanceable = [c for c in cursors if c]
        if any(a >= b for a, b in itertools.pairwise(advanceable)):
            return False
        if total is None:
            return True
        # GATE 3 — the stated total counts DISTINCT CURSOR VALUES, not rows (the
        # real certificate is `len(seen) >= total`, and `seen` is a set).
        return len(set(advanceable)) >= total

    def _query_impl(self, table: str, *, select: list[str] | None = None,
                    filters: list[tuple[str, str, object]] | None = None,
                    method: str = "GET", json_body: dict | None = None,
                    order: str | None = None, limit: int | None = None,
                    on_conflict: str | None = None,
                    resolution: str | None = None,
                    in_filter: tuple[str, object] | None = None) -> list[dict]:
        self.query_count += 1
        # #1719 (Task 3): fidelity check BEFORE method dispatch — GET builds
        # filters in the loop below, but PATCH/DELETE flow through _matches;
        # 22P02 in prod is method-agnostic.
        if self.uuid_fidelity:
            _assert_uuid_fidelity(table, filters)
        # #4243: the same fidelity for WRITE bodies — a JSON number bound to a
        # timestamptz column 400s in prod (method-agnostic: PATCH and POST
        # both carry json_body). Checked here so the raise precedes any
        # mutation, exactly as the real seam rejects before the row changes.
        if self.timestamptz_fidelity:
            _assert_timestamptz_fidelity(table, json_body)
        # #4037: an order term PostgREST would 400 on (PGRST100) must fail here
        # too — and, like 22P02, that is method-agnostic → parse BEFORE the
        # method dispatch below. `if order:` mirrors the real seam, which drops
        # a falsy order (`supabase_control.query`: `if order:`), so `""`/None
        # are NOT false refusals.
        order_terms = _parse_order(table, order) if order else []
        tx = self._active_tx()
        in_tx = tx is not None and table in tx["tables"]
        if method == "PATCH":
            # mutate the STORED rows (mirrors PostgREST update semantics);
            # return=representation when a select is given → the UPDATED
            # rows ([] when nothing matched), the atomic-claim path used by
            # OAuth single-use codes / rotation (PR #1264 review P2, and the
            # #4355 rotate claim). `_patch_lock` makes the check-then-write
            # atomic the way the real single UPDATE statement is (see
            # __init__) — required for the #4355 two-thread CAS test.
            #
            # An EMPTY JSON object updates NOTHING, so the representation is
            # empty even when the filter matched: PostgREST "makes no
            # updates" for a bodyless PATCH (UpdateSpec.hs, "when patching
            # with an empty body" — `PATCH /items?select=id` + `{}` → `[]`).
            # Returning the matched row here was the fake divergence that hid
            # the #2642 re-review P2 empty-body 404.
            #
            # Validate every filter op BEFORE the empty-body return: that
            # return scans no rows, so it would otherwise carry the query
            # straight past _matches' unsupported-op guard (a filter the fake
            # cannot model must raise for a bodyless PATCH too — #2642
            # re-review P2). Validating the whole list here also makes the
            # guard hold when an earlier filter would short-circuit the scan.
            _validate_filter_ops(filters)
            if not json_body:
                return []
            updated: list[dict] = []
            if in_tx:
                for r in tx["tables"][table]:
                    if _matches(r, filters or []):
                        r.update(json_body or {})
                        tx["log"].append(("update", table, r, dict(json_body or {})))
                        if select is not None:
                            updated.append({k: r.get(k) for k in select})
            else:
                with self._patch_lock:
                    for r in self.tables.get(table, []):
                        if _matches(r, filters or []):
                            old = dict(r)
                            r.update(json_body or {})
                            if table == "graphs":
                                self._graph_eligibility_transition(
                                    r, old_kind=old.get("kind"),
                                    old_status=old.get("status"),
                                    old_deleted_at=old.get("deleted_at"),
                                    old_namespace=old.get("namespace"))
                            elif table == "organizations":
                                self._org_eligibility_transition(
                                    r, old_deleted_at=old.get("deleted_at"))
                            if select is not None:
                                updated.append({k: r.get(k) for k in select})
            return updated if select is not None else []
        if method == "POST":
            row = dict(json_body or {})
            if table in ("org_attribution", "org_attribution_shown"):
                # #17566: PostgREST upsert parity, serialized atomically (the
                # check+insert is ONE statement in Postgres). `resolution=
                # ignore-duplicates` + `on_conflict=cols` models `INSERT ... ON
                # CONFLICT (cols) DO NOTHING RETURNING ...`: conflicted inserts
                # return [] and never update the stored row.
                with self._patch_lock:
                    if table == "org_attribution":
                        row.setdefault("created_at", _utcnow().isoformat())
                        row.setdefault("updated_at", _utcnow().isoformat())
                        row.setdefault("attribution_source", "unknown")
                        row.setdefault("question_version", "d8_v1")
                        row.setdefault("attribution_detail", None)
                        row.setdefault("attribution_free_text", None)
                        row.setdefault("answered_at", None)
                        row.setdefault("skipped_at", None)
                        conflict_cols = [
                            c.strip() for c in (on_conflict or "org_id,question_version").split(",")
                            if c.strip()
                        ]
                    else:
                        row.setdefault("created_at", _utcnow().isoformat())
                        row.setdefault("question_version", "d8_v1")
                        conflict_cols = [
                            c.strip()
                            for c in (on_conflict
                                      or "org_id,question_version,session_hash").split(",")
                            if c.strip()
                        ]
                    existing_conflict = any(
                        all(r.get(c) == row.get(c) for c in conflict_cols)
                        for r in self.tables.get(table, [])
                    )
                    if existing_conflict:
                        if resolution == "ignore-duplicates":
                            return []
                        raise RuntimeError(
                            f"Supabase control-plane query failed ({table}): HTTP 409")
                    self.tables.setdefault(table, []).append(row)
                    if select is not None:
                        return [{k: row.get(k) for k in select}]
                    return [row]
            if table == "account_deletions":
                # #4029: user_id is the PRIMARY KEY. A second INSERT (a
                # concurrent schedule racing the first) is a unique violation
                # → PostgREST 409, which DELETE /v1/user/account treats as
                # already-scheduled. Without this the fake would accept a
                # duplicate the real table rejects, and the endpoint's
                # first-write-wins promise would be untested.
                _uid = row.get("user_id")
                if _uid is not None and any(
                        str(r.get("user_id")) == str(_uid)
                        for r in self.tables.get(table, [])):
                    raise RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 409")
            if table == "abuse_events" and row.get("created_at") is None:
                # mirror the DB column default now() — window gt-filters need it
                from datetime import datetime, timezone
                row["created_at"] = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            if table == "oauth_codes" and row.get("id") is None:
                # mirror `id bigint GENERATED ALWAYS AS IDENTITY` (0016). #3027
                # records a redemption outcome BY id and links minted tokens
                # with `code_id`, so a fake row with no id would make the
                # durable path silently unwritable in tests. Derived from the
                # stored rows (not a counter) so it also cannot collide with a
                # row a test seeded by hand.
                numeric = [r.get("id") for r in self.tables.get(table, [])
                           if isinstance(r.get("id"), int)]
                row["id"] = (max(numeric) + 1) if numeric else 1
            # #4685: `connectors.id` is `UUID PRIMARY KEY DEFAULT
            # gen_random_uuid()`. Without the mint a row created through the
            # seam comes back with no id, so a caller that addresses the row it
            # just created (the OAuth completion's read-then-rotate) would be
            # exercising a shape the real table cannot produce. Minted before
            # the unique check so the stored row carries the id the echo does.
            if table == "connectors" and row.get("id") is None:
                row["id"] = str(uuid.uuid4())
            if table == "connectors":
                row.setdefault("admission_scope", "org:default")
                row.setdefault("config_generation", 1)
                row.setdefault("logical_source_key", "")
            if table == "connector_snapshot_runs":
                if row.get("run_id") is None:
                    row["run_id"] = str(uuid.uuid4())
                now_iso = _utcnow().isoformat()
                row.setdefault("status", "running")
                row.setdefault("observed_at", now_iso)
                row.setdefault("created_at", now_iso)
                if not row.get("logical_source_key"):
                    _c_match = next(
                        (
                            c for c in self.tables.get("connectors", [])
                            if str(c.get("id")) == str(row.get("connector_id"))
                            and c.get("org_id") == row.get("org_id")
                            and c.get("config_generation") == row.get("config_generation")
                        ),
                        None,
                    )
                    if _c_match is not None:
                        row["logical_source_key"] = _c_match.get("logical_source_key") or (
                            f"{_c_match.get('source_type') or 'connector'}:{_c_match.get('id')}"
                        )
            if table == "connector_snapshot_rows":
                if row.get("row_id") is None:
                    row["row_id"] = str(uuid.uuid4())
                row.setdefault("created_at", _utcnow().isoformat())
                if not any(
                    str(r.get("run_id")) == str(row.get("run_id"))
                    and r.get("org_id") == row.get("org_id")
                    for r in self.tables.get("connector_snapshot_runs", [])
                ):
                    fk = RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 409")
                    fk.status_code = 409  # type: ignore[attr-defined]
                    fk.pg_code = "23503"  # type: ignore[attr-defined]
                    raise fk
                conn = next(
                    (
                        c for c in self.tables.get("connectors", [])
                        if str(c.get("id")) == str(row.get("connector_id"))
                        and c.get("org_id") == row.get("org_id")
                    ),
                    None,
                )
                if conn is not None:
                    logical_key = conn.get("logical_source_key") or (
                        f"{conn.get('source_type') or 'connector'}:{conn.get('id')}"
                    )
                    if any(
                        t.get("org_id") == row.get("org_id")
                        and t.get("logical_source_key") == logical_key
                        and t.get("external_coordinate") == row.get("external_coordinate")
                        for t in self.tables.get("connector_erasure_tombstones", [])
                    ):
                        trig_err = RuntimeError(
                            f"erased_coordinate_tombstoned: {row.get('external_coordinate')!r}"
                        )
                        trig_err.status_code = 400  # type: ignore[attr-defined]
                        trig_err.pg_code = "P0001"  # type: ignore[attr-defined]
                        raise trig_err
                if any(
                    str(r.get("run_id")) == str(row.get("run_id"))
                    and r.get("entity_kind") == row.get("entity_kind")
                    and r.get("external_coordinate") == row.get("external_coordinate")
                    for r in self.tables.get(table, [])
                ):
                    conflict = RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 409")
                    conflict.status_code = 409  # type: ignore[attr-defined]
                    conflict.pg_code = "23505"  # type: ignore[attr-defined]
                    raise conflict
            if table == "connector_erasure_tombstones":
                if not isinstance(row.get("logical_source_key"), str) or not row["logical_source_key"]:
                    chk = RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 400 check constraint logical_source_key")
                    chk.status_code = 400  # type: ignore[attr-defined]
                    chk.pg_code = "23514"  # type: ignore[attr-defined]
                    raise chk
                if row.get("id") is None:
                    row["id"] = str(uuid.uuid4())
                row.setdefault("erased_at", _utcnow().isoformat())
                if (
                    row.get("connector_id") is not None
                    and not any(
                        str(r.get("id")) == str(row.get("connector_id"))
                        for r in self.tables.get("connectors", [])
                    )
                ):
                    fk = RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 409")
                    fk.status_code = 409  # type: ignore[attr-defined]
                    fk.pg_code = "23503"  # type: ignore[attr-defined]
                    raise fk
                if any(
                    r.get("org_id") == row.get("org_id")
                    and r.get("logical_source_key") == row.get("logical_source_key")
                    and r.get("external_coordinate") == row.get("external_coordinate")
                    for r in self.tables.get(table, [])
                ):
                    conflict = RuntimeError(
                        "Supabase control-plane query failed "
                        f"({table}): HTTP 409")
                    conflict.status_code = 409  # type: ignore[attr-defined]
                    conflict.pg_code = "23505"  # type: ignore[attr-defined]
                    raise conflict
            # #2636 unique parity (migration 20261001000003,
            # `idx_connectors_org_source`): ONE connector per (org_id,
            # source_type). Without this the fake silently ACCEPTS a duplicate
            # the real table rejects with 23505, so the handler's 409 mapping
            # would have no behavioural proxy and a missing mapping would read
            # as a green lane.
            if table == "connectors" and any(
                    r.get("org_id") == row.get("org_id")
                    and r.get("source_type") == row.get("source_type")
                    for r in self.tables.get(table, [])):
                raise RuntimeError(
                    'HTTP 409: duplicate key value violates unique constraint '
                    '"idx_connectors_org_source"')
            if table == "api_keys":
                row.setdefault("read_scope_mode", "legacy")
                row.setdefault("read_graph_ids", [])
            if in_tx:
                if table == "audit_events":
                    ev_id = row.get("id")
                    if ev_id is not None and any(
                        r.get("id") == ev_id for r in tx["tables"]["audit_events"]
                    ):
                        return []
                tx["tables"][table].append(row)
                tx["log"].append(("insert", table, row, None))
            else:
                with self._patch_lock:
                    self.tables.setdefault(table, []).append(row)
                    if table == "api_keys":
                        # migration 0015 trigger emulation (#308)
                        self._trigger_key_create(row.get("org_id", ""),
                                                 row.get("id", ""),
                                                 row.get("created_via"))
            # PostgREST honours ?select= on an INSERT with
            # `Prefer: return=representation` too — the projection is what
            # keeps a write path from echoing a column the read path withholds
            # (e.g. connectors.credential_enc, #2642 re-review P1).
            if select is not None:
                return [{k: row.get(k) for k in select}]
            return [row]
        if method == "DELETE":
            # PostgREST row-delete semantics (used by the #302 purge).
            #
            # Validate every filter op BEFORE the scan: _matches only reaches
            # its unsupported-op guard while it still has a row to test, so an
            # EMPTY table, or an earlier filter that fails first, would skip it
            # — an op the fake cannot model must raise for DELETE too (#2642
            # re-review P2). Scoped to THIS branch on purpose: POST never reads
            # ``filters`` (see _validate_filter_ops).
            _validate_filter_ops(filters)
            with self._patch_lock:
                existing_rows = self.tables.get(table, [])
                removed_rows = [r for r in existing_rows if _matches(r, filters or [])]
                self.tables[table] = [
                    r for r in existing_rows if not _matches(r, filters or [])
                ]
                if table == "connectors" and removed_rows:
                    removed_ids = {str(r.get("id")) for r in removed_rows if r.get("id")}
                    # Migration 20261217020000 FK parity:
                    # - connector_erasure_tombstones.connector_id ON DELETE SET NULL
                    # - connector_snapshot_runs / connector_snapshot_rows ON DELETE CASCADE
                    for tb in self.tables.get("connector_erasure_tombstones", []):
                        if tb.get("connector_id") is not None and str(tb["connector_id"]) in removed_ids:
                            tb["connector_id"] = None
                    for st in self.tables.get("connector_logical_source_state", []):
                        if st.get("active_lease_connector_id") is not None and str(st["active_lease_connector_id"]) in removed_ids:
                            st["active_lease_connector_id"] = None
                    for child in ("connector_snapshot_runs", "connector_snapshot_rows"):
                        if child in self.tables:
                            self.tables[child] = [
                                r for r in self.tables[child]
                                if str(r.get("connector_id")) not in removed_ids
                            ]
            if select:
                return [{k: r.get(k) for k in select} for r in removed_rows]
            return []
        if in_tx:
            rows = [dict(r) for r in tx["tables"][table]]
        else:
            with self._patch_lock:
                rows = [dict(r) for r in self.tables.get(table, [])]
        for col, op, value in filters or []:
            if op == "eq":
                rows = [r for r in rows if _col_value(r, col) == value]
            elif op == "neq":
                # SQL semantics: `col <> value` is NULL (not TRUE) when either
                # side is NULL, so a NULL column (or a NULL comparison value)
                # never matches. Python's bare `r.get(col) != value` would
                # KEEP the NULL row — a dialect divergence that would hide an
                # over-exemption regression (e.g. a `created_via=neq.bootstrap`
                # filter silently exempting legacy NULL rows — #4140 T4).
                rows = ([] if value is None else
                        [r for r in rows
                         if _col_value(r, col) is not None and _col_value(r, col) != value])
            elif op == "is":
                rows = [r for r in rows
                        if (_col_value(r, col) is None) == (value is None)]
            elif op == "gt":
                # SQL semantics: NULL never matches an ordered comparison
                rows = [r for r in rows
                        if _col_value(r, col) is not None and _col_value(r, col) > value]
            elif op == "gte":
                rows = [r for r in rows
                        if _col_value(r, col) is not None and _col_value(r, col) >= value]
            elif op == "lt":
                rows = [r for r in rows
                        if _col_value(r, col) is not None and _col_value(r, col) < value]
            elif op == "lte":
                rows = [r for r in rows
                        if _col_value(r, col) is not None and _col_value(r, col) <= value]
            else:
                raise ValueError(f"unsupported filter op {op!r}")
        if in_filter is not None:
            if method != "GET":
                raise ValueError("in_filter is only supported for GET queries")
            in_col, in_vals = in_filter
            if (self.missing_columns and table in self.missing_columns
                    and in_col in self.missing_columns[table]):
                raise RuntimeError(
                    f"Supabase control-plane query failed ({table}): HTTP 400")
            allowed_in = set(in_vals)
            rows = [r for r in rows if _col_value(r, in_col) in allowed_in]
        if method == "GET":
            if (self.missing_columns and table in self.missing_columns
                    and select and self.missing_columns[table] & set(select)):
                # Mirrors the #1001 failure: PostgREST HTTP 400 for an
                # absent column (PGRST204 per the error reference); the real
                # seam discards the body, so only HTTP 400 surfaces.
                raise RuntimeError(
                    f"Supabase control-plane query failed ({table}): HTTP 400")
            if (self.missing_columns and table in self.missing_columns
                    and filters
                    and self.missing_columns[table] & {c for c, _, _ in filters}):
                # Filter-column drift mirrors the same seam (the #302 sweeps
                # filter deleted_at). Out-of-slice scaffolding for the
                # escalation decomposition's sweep/health tests.
                raise RuntimeError(
                    f"Supabase control-plane query failed ({table}): HTTP 400")
            if (self.missing_columns and table in self.missing_columns
                    and order_terms
                    and self.missing_columns[table]
                    & {f for f, _, _ in order_terms}):
                # Ordering by an absent column is the SAME PostgREST rejection as
                # the `select`/`filter` drift above: real PostgREST 400s on an
                # undefined column (PGRST204) rather than returning the rows
                # unordered. Left accepted, it reintroduces the exact #4037 mask
                # — an invalid order term that 400s in production but is masked
                # in CI, with a fail-soft consumer reading `rows[0]` after
                # `limit=1`. The user-facing outcome is identical, so the fake
                # must not be the one place it stays invisible.
                raise RuntimeError(
                    f"Supabase control-plane query failed ({table}): HTTP 400")
            # #4037: order BEFORE the projection — PostgREST orders server-side
            # before projecting, so an ordered column need not be in `select`
            # (the old fake sorted after the projection, silently no-oping any
            # order on a non-selected column, e.g. `active_membership_org_ids`
            # `select=["org_id"], order="created_at.asc"`).
            if order_terms:
                rows = _apply_order(rows, order_terms)
            if select:
                if table == "api_keys" and "owner_user_id" in select:
                    def _proj_api_key_col(r: dict, col: str):
                        if col != "owner_user_id" or "owner_user_id" in r:
                            return r.get(col)
                        # Pre-#8692 fixtures that omit owner_user_id emulate
                        # migration 20261227010000's bootstrap backfill while
                        # preserving explicit owner_user_id=None as SQL NULL.
                        if r.get("created_via") == "bootstrap":
                            cb = r.get("created_by")
                            if isinstance(cb, str) and cb and cb != "api":
                                return cb
                        return None
                    rows = [{k: _proj_api_key_col(r, k) for k in select} for r in rows]
                else:
                    rows = [{k: r.get(k) for k in select} for r in rows]
            if limit is not None:
                rows = rows[:limit]
            return rows
        raise ValueError(f"unsupported method {method!r}")


# Filter ops the fake implements. One module-level set so the PATCH
# empty-body path can validate WITHOUT scanning rows (see
# _validate_filter_ops) — the guard must not depend on a row existing.
_SUPPORTED_FILTER_OPS = frozenset({"eq", "neq", "is", "gt", "gte", "lt", "lte"})


def _validate_filter_ops(filters: list[tuple[str, str, object]] | None) -> None:
    """Raise ValueError for a filter op the fake does not implement.

    The fake's unsupported-op guard covers every method that APPLIES filters —
    GET (in its own inline loop in ``_query_impl``), PATCH and DELETE (via this function) —
    regardless of body, row count, or whether an earlier filter short-circuits
    the scan.

    POST is deliberately excluded: it does not read ``filters`` (it inserts the
    body), so validating a POST filter list would newly reject a query whose
    filters the fake — like the real client — never applies.

    ``_matches`` raises the same error, but only while scanning rows and only
    for the filters it actually reaches, so a bodyless PATCH (which scans no
    rows), an empty table, or a filter list whose earlier predicate fails first
    would otherwise skip it — and a test could then pass against a query
    production would answer differently (#3665 / #2642 re-review P2).
    """
    for _col, op, _value in filters or []:
        if op not in _SUPPORTED_FILTER_OPS:
            raise ValueError(f"unsupported filter op {op!r}")


def _col_value(row: dict, col: str) -> object:
    """#3553: resolve a filter column — a plain column, or a PostgREST JSON path.

    ``organizations.onboarding_state`` is jsonb, and the CAS guard the
    onboarding write uses is the JSON PATH ``onboarding_state->>state_version``,
    which is not a column. A bare ``row.get(col)`` reads every such path as
    ``None``, and that is not a harmless no-match: ``IS NULL`` then matched
    EVERY row while ``eq`` matched NONE — so a guarded write could never apply,
    the empty result was read as a lost race, and the caller raised a spurious
    ``OnboardingStateConflictError`` (measured: the receipt clear on session
    delete, #4823). The real PostgREST evaluates the path, so the fake must
    too, or it cannot represent the production shape — the #1719/#4243 class
    this module exists to close.

    ``->>`` yields TEXT, as Postgres does, so a non-string is rendered as JSON
    text: the CAS guard compares that against ``str(version)``. ``->`` keeps the
    JSON type. An absent path is NULL, which is what lets the guard's
    ``IS NULL`` form (``expected_version == 0``) match a row whose version was
    never written.
    """
    if "->" not in col:
        return row.get(col)
    head, rest = col.split("->", 1)
    cur: object = row.get(head)
    while True:
        if rest.startswith(">"):       # ``->>``: the extra '>' is the text op
            rest = rest[1:]
            textify = True
        else:
            textify = False
        key, _, rest = rest.partition("->")
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        if cur is None:
            return None
        if not rest:
            if not textify:
                return cur
            # ``->>`` is TEXT: render a non-string as JSON text, as Postgres does.
            return cur if isinstance(cur, str) else json.dumps(cur)


def _matches(row: dict, filters: list[tuple[str, str, object]]) -> bool:
    for col, op, value in filters:
        cur = _col_value(row, col)
        if op == "eq" and cur != value:
            return False
        if op == "neq" and (value is None or cur is None or cur == value):
            return False
        if op == "is" and (cur is None) != (value is None):
            return False
        if op == "gt" and (cur is None or cur <= value):
            return False
        if op == "gte" and (cur is None or cur < value):
            return False
        if op == "lt" and (cur is None or cur >= value):
            return False
        if op == "lte" and (cur is None or cur > value):
            # ISO-8601 cutoff (mirrors the GET path — #302 purge).
            return False
        if op not in _SUPPORTED_FILTER_OPS:
            # #3665 review: an op this helper does not implement must RAISE,
            # not silently no-op. Silently ignoring an op makes PATCH/DELETE
            # match on the remaining filters — i.e. the fake mutates MORE rows
            # than the real client would, and a test can pass against
            # behaviour production does not have. The GET path above already
            # raises for an unsupported op; this mirrors it. PATCH and DELETE
            # additionally pre-validate via ``_validate_filter_ops`` (so the
            # guard holds even when there is no row to scan) — this raise is
            # their row-scan backstop, not their only line of defence.
            raise ValueError(f"unsupported filter op {op!r}")
    return True


class ErrorControlPlane(FakeControlPlane):
    """Control plane whose query() always raises — fail-closed testing.

    Keeps the PostgREST dialect signature (first positional = ``table``) so
    the #669 backup seam's dialect detection recognizes it as a Supabase
    source.
    """

    def __init__(self, exc: Exception | None = None):
        super().__init__()
        self._exc = exc or RuntimeError("Supabase unreachable (simulated)")

    def query(self, table: str, *args: Any, **kwargs: Any) -> list[dict]:
        raise self._exc

    def rpc(self, fn: str, body: dict | None = None, *,
            representation: bool = False) -> object | None:
        raise self._exc


def rpc_call_named(fake, name: str):
    """The request's OWN RPC, selected by NAME — never by index.

    Background boot-sweep RPCs share this fake and can land at ANY index:
    ``_run_boot_sweeps`` is armed as a task at boot (#4241's
    ``metering_repair_period_bounds`` is an ``rpc`` call, not a table read), and
    it races the request the test makes. ``fake.rpc_calls[0]`` therefore reads
    the SWEEP on some runs and the request's own call on others — a 1-in-N flake
    that is indistinguishable from a real break at the point it matters
    (#4816). Selecting by name also keeps the wrapper pin: a switch to a
    different provision wrapper finds nothing and raises.

    THE RULE THIS DOES NOT OVERRIDE (#8920): a fixture that QUIESCES the
    lifespan's background work (`tests._http_fixtures.quiesce_testclient_background_work`)
    gives the test exclusive ownership of `rpc_calls`, so an index pin there is
    legitimate — ``fake.rpc_calls[0]`` in `test_export_delete.py` and
    `test_pack_state.py` relies on exactly that. `test_supabase_control.py`'s
    index pin relies on a DIFFERENT fact: it has no `TestClient` at all, so no
    lifespan arms a sweep. Each site states which. "Never by index" applies to
    a fixture that lets the sweep run.

    Returns the ``(fn, body)`` tuple, so callers keep their body assertions.
    """
    for call in fake.rpc_calls:
        if call[0] == name:
            return call
    raise AssertionError(
        f"{name!r} was never called; observed RPCs: "
        f"{[c[0] for c in fake.rpc_calls]!r}"
    )
