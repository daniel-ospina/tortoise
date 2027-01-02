"""Unit tests for the Supabase control-plane auth resolution (#767, plan Task 3).

Covers the lookup scheme (plan P1-1: lookup_hash exact-match against
api_keys then org_memberships), authoritative revocation (P1-2:
api_keys.revoked_at), #742 expiry, E2E-7-negative (registry-only key → None),
fail-closed error behavior (P1-3 pattern), and tier/quota from organizations — all
against the in-memory FakeControlPlane (zero network).

See also tests/test_auth_flip.py for the REST + MCP end-to-end flips.
"""
from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise.auth import lookup_hash  # noqa: I001
from tortoise.hosted_api import _ONBOARDING_DEFAULT_STATE
from tortoise.supabase_control import (
    ClaimError,
    InvitationError,
    active_api_keys,
    api_key_by_id,
    claim_membership,
    clear_github_credentials,
    count_graph_keys,
    delete_graph_row,
    expired_bootstrap_keys,
    expire_stale_invitations,
    get_control_plane,
    github_credentials,
    graph_key_ids,
    graph_metadata,
    insert_api_key,
    insert_graph,
    invitation_accept,
    invitation_accept_by_id,
    invitation_expire,
    invitation_mint,
    invitation_otp_mint,
    invitation_otp_verify,
    invitation_rescind,
    invitation_resend,
    is_anon_org,
    is_supabase_enabled,
    membership_count_since,
    membership_for_user_org,
    membership_role,
    pending_invitations,
    provision_org,
    resolve_api_key,
    revoke_api_key,
    restore_graph,
    purge_graph_row,
    set_membership,
    soft_delete_graph,
    store_github_credentials,
    org_by_email,
    org_by_id,
    org_by_name,
    trash_graphs,
    org_email,
    org_members,
    org_onboarding_email_sent,
    org_onboarding_state,
    org_api_keys,
    update_last_used,
    update_onboarding_state,
    update_org_email,
    user_memberships,
    user_identity_inventory,
    reserve_unlink,
    set_org_onboarding_email_sent,
    owner_user_id,
)

from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane

# ── Fixtures / helpers ──────────────────────────────────────────────────────

TOKEN = "tt_unit_test_session_key_00000000001"

FREE_TEAM = {
    "id": "team-free-001", "name": "Free Team", "tier": "free",
    "max_users": 1, "max_graphs": 1, "graph_size_cap": 10000,
    "ops_allowance": 1000,
}
TEAM_TIER_TEAM = {
    "id": "team-team-001", "name": "Team Tier", "tier": "team",
    "max_users": None, "max_graphs": None, "graph_size_cap": 500000,
    "ops_allowance": None,
}


# #1719 (Task 3): org_memberships.user_id is a uuid column — real JWT
# subjects are UUIDs, so non-UUID user_id literals are prod-impossible test
# artifacts (a non-UUID literal 22P02s → PostgREST 400, which
# FakeControlPlane's fidelity check raises). Fixtures/filters use these
# constants; identity / api_keys.created_by / invitations.invited_by stay
# TEXT and remain non-UUID.
_U1 = "9f2c1a40-0000-4a00-8000-000000000001"
_U2 = "9f2c1a40-0000-4a00-8000-000000000002"
_U3 = "9f2c1a40-0000-4a00-8000-000000000003"
_U4 = "9f2c1a40-0000-4a00-8000-000000000004"
_U5 = "9f2c1a40-0000-4a00-8000-000000000005"
_U6 = "9f2c1a40-0000-4a00-8000-000000000006"
_U7 = "9f2c1a40-0000-4a00-8000-000000000007"
_U8 = "9f2c1a40-0000-4a00-8000-000000000008"
_U9 = "9f2c1a40-0000-4a00-8000-000000000009"


def _key_row(**overrides) -> dict:
    row = {
        "id": "key-001", "org_id": "team-free-001",
        # Computed at CALL time, not import time: other test modules reload
        # tortoise.auth with different peppers (test_hosted_auth #6984 suite),
        # which mutates auth._PEPPER_BYTES mid-session — a frozen import-time
        # hash would silently mismatch resolve_api_key's runtime lookup_hash
        # and 401 in full-suite runs (#767).
        "lookup_hash": lookup_hash(TOKEN),
        "key_prefix": TOKEN[:10], "created_via": "bootstrap",
        "created_by": "user-1", "expires_at": None, "revoked_at": None,
    }
    row.update(overrides)
    return row


def _membership_row(**overrides) -> dict:
    row = {
        "user_id": _U1, "org_id": "team-free-001",
        "lookup_hash": lookup_hash(TOKEN),
        "role": "owner", "status": "active", "identity": None,
    }
    row.update(overrides)
    return row


@pytest.fixture
def fake() -> FakeControlPlane:
    # The invitation-seam tests use team-1 (with a generous member cap for
    # the accept quota gate, PR #864 review P2); FREE_TEAM serves the
    # resolve/session tests.
    return FakeControlPlane({
        "api_keys": [],
        "org_memberships": [],
        "organizations": [dict(FREE_TEAM),
                   {"id": "team-1", "name": "Invite Team", "tier": "free",
                    "max_users": 100, "graph_name": "team_team-1"}],
    })


def test_fake_filter_column_drift_raises():
    """Fake fidelity (#1096; out-of-slice scaffolding for the escalation
    decomposition's sweep/health tests): PostgREST 400s on a FILTER of an
    absent column just as on a select — the #302 sweeps filter deleted_at."""
    fake = FakeControlPlane(
        {"organizations": [dict(FREE_TEAM)]},
        missing_columns={"organizations": {"deleted_at"}})
    with pytest.raises(RuntimeError):
        fake.query("organizations", select=["id"],
                   filters=[("deleted_at", "is", None)])


# ── Resolve: api_keys path (E2E-2) ──────────────────────────────────────────

class TestResolveApiKey:
    def test_session_key_resolves_via_api_keys(self, fake):
        """E2E-2: a minted session key (api_keys row) resolves via lookup_hash."""
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["org_id"] == "team-free-001"
        assert team["key_id"] == "key-001"
        assert team["tier"] == "free"
        assert team["created_via"] == "bootstrap"
        assert team["created_by"] == "user-1"
        assert team["key_prefix"] == TOKEN[:10]
        # exact-match index: only the api_keys table is consulted, no scans
        # (#10025 adds ONE read on the HIT path: this key is org-wide, so its
        # record tenant is the org's default-graph ROW. It is a point read on
        # idx_graphs_org_id, not a scan — the property this pin protects is
        # "no scans", and it still holds. Paid once per request, on the same
        # path that already builds the SDK for that request.)
        #
        # 6 rather than 3 on THIS fixture because it is the MISS path: this
        # FREE_TEAM row has no `graph_name`, so the resolver's self-heal
        # (#10025 review F1 — `resolve_api_key` mints the row when
        # `default_graph_id_for` finds none, which is what keeps a missed
        # provisioning mint from being permanent) runs the mint's three guard
        # reads and then declines to write a row that would carry no namespace.
        # The HIT path is 3 — api_keys + organizations + the one graphs point
        # read — i.e. no fixed cost is added by the self-heal.
        # Deterministic because `conftest._fresh_default_row_mint_window`
        # (autouse) clears the process-global retry window: without it this pin
        # depends on whether an EARLIER suite already marked `team-free-001` in
        # it, which `tests/test_auth_flip.py` does inside a `verify-cutover` run
        # (`flip-gate`, run 40315422548).
        assert fake.query_count == 6  # api_keys + org + graphs + 3 self-heal guards
        # The mint is a no-op here (no `graph_name`), so the record tenant stays
        # UNNAMED (refused as `no_tenant`) rather than falling back to a guess.
        assert team["default_graph_id"] is None

    def test_an_org_wide_key_carries_its_default_graph_id(self, fake):
        """#10025 indicator (b) through the REAL resolver — not a hand-built dict.

        Pins the WIRING, which the graph-identity suite cannot: that suite
        feeds `record_tenant_for` a credential it constructed, so deleting the
        `"default_graph_id": default_graph_id` line, replacing it with a
        constant None, or folding it into `graph_id` would all have stayed
        green there. This asserts the field is on the resolved credential and
        that `graph_id` stays None — the widening the resolver comment forbids
        (a non-None `graph_id` means "this key is bound to that graph").
        """
        fake.seed("api_keys", [_key_row()])
        fake.seed("graphs", [
            {"id": "g_default_free", "org_id": "team-free-001",
             "name": "default", "kind": "default", "status": "active",
             "namespace": "team_team-free-001"},
        ])
        team = resolve_api_key(fake, TOKEN)
        assert team["default_graph_id"] == "g_default_free"
        assert team["graph_id"] is None

    def test_a_graph_bound_key_does_not_gain_a_default_graph_id(self, fake):
        """The default must never displace, or shadow, a credential's own graph."""
        fake.seed("api_keys", [_key_row(graph_id="g_bound")])
        fake.seed("graphs", [
            {"id": "g_bound", "org_id": "team-free-001", "name": "bound",
             "kind": "custom", "status": "active",
             "namespace": "team_free_bound"},
            {"id": "g_default_free", "org_id": "team-free-001",
             "name": "default", "kind": "default", "status": "active",
             "namespace": "team_team-free-001"},
        ])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_id"] == "g_bound"
        assert team["graph_namespace"] == "team_free_bound"
        assert team["default_graph_id"] is None

    def test_long_lived_key_resolves_via_org_memberships(self, fake):
        """Long-lived (provisioned) key with no api_keys row → membership path."""
        fake.seed("org_memberships", [_membership_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["org_id"] == "team-free-001"
        assert team["key_id"] is None  # no api_keys row to point at
        assert team["tier"] == "free"

    def test_resolve_api_key_carries_backup_enabled(self, fake):
        """#3376: the per-org backup flag rides the BASE orgs read (0006), so
        /v1/team can tell an ineligible team from one whose sweep has not run
        yet. An absent column reads None (the client keeps the neutral copy);
        a present False must survive verbatim — never normalized away."""
        fake.seed("org_memberships", [_membership_row()])
        assert resolve_api_key(fake, TOKEN)["backup_enabled"] is None
        fake.tables["organizations"][0]["backup_enabled"] = True
        assert resolve_api_key(fake, TOKEN)["backup_enabled"] is True
        fake.tables["organizations"][0]["backup_enabled"] = False
        assert resolve_api_key(fake, TOKEN)["backup_enabled"] is False

    def test_revoked_twin_rejects_even_when_membership_matches(self, fake):
        """P1-2: api_keys.revoked_at is AUTHORITATIVE — a revoked twin rejects
        even when the org_memberships row is active."""
        fake.seed("api_keys", [_key_row(revoked_at="2026-08-01T00:00:00Z")])
        fake.seed("org_memberships", [_membership_row()])
        assert resolve_api_key(fake, TOKEN) is None

    def test_expired_key_rejects(self, fake):
        """#742: expired keys must NOT authenticate."""
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()  # noqa: UP017
        fake.seed("api_keys", [_key_row(expires_at=past)])
        assert resolve_api_key(fake, TOKEN) is None

    def test_unexpired_key_passes(self, fake):
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()  # noqa: UP017
        fake.seed("api_keys", [_key_row(expires_at=future)])
        assert resolve_api_key(fake, TOKEN) is not None

    def test_unknown_key_returns_none(self, fake):
        assert resolve_api_key(fake, "tt_no_such_key_anywhere_00000000001") is None

    def test_registry_only_key_returns_none(self, fake):
        """E2E-7-negative: a key that exists ONLY in the FalkorDB registry
        resolves to nothing in Supabase → None → 401 on both paths."""
        fake.seed("api_keys", [_key_row(lookup_hash="deadbeef" * 8)])
        assert resolve_api_key(fake, TOKEN) is None

    # ── C1 (#2110): tenancy fields on the resolve dict ─────────────────────

    def test_c1_legacy_key_resolves_default_graph(self, fake):
        """E2E-5: a pre-C1 key (no graph_id/scopes/delegation columns in the
        row) resolves as the legacy full-access class → default graph."""
        fake.tables["organizations"] = [{
            "id": "team-free-001", "name": "Free Team", "tier": "free",
            "max_users": 1, "max_graphs": 1, "graph_size_cap": 10000,
            "ops_allowance": 1000, "graph_name": "team_team-free-001",
        }]
        fake.seed("api_keys", [_key_row()])  # no C1 columns in the row
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["graph_id"] is None           # team-wide key
        assert team["graph_namespace"] == "team_team-free-001"  # default graph
        assert team["scopes"] == []               # empty allowlist
        assert team["legacy_full_access"] is True  # deleg NULL + empty = legacy
        assert team["delegation_depth"] is None
        assert team["created_by_key_id"] is None

    def test_c1_minted_key_reports_scopes_and_no_legacy(self, fake):
        """E2E-9: a C1-minted key (graph_id set, scopes, deleg=0) reports its
        allowlist and is NOT legacy full-access.

        #8694: the delegated child's LINEAGE must resolve — a child is only as
        live as the key that minted it — so the fixture seeds the parent it
        names. Before #8694 a `created_by_key_id` pointing at nothing was
        inert; the mint never produces one (the column is the minting caller's
        id), and an unverifiable delegation now fails closed.
        """
        fake.tables["organizations"] = [dict(FREE_TEAM)]
        fake.seed("api_keys", [_key_row(id="key-000", lookup_hash="not-this-token")])
        fake.seed("api_keys", [_key_row(
            graph_id="g_abc123def4567890",
            scopes=["graphs:read", "graphs:write"],
            delegation_depth=0,
            created_by_key_id="key-000",
        )])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_id"] == "g_abc123def4567890"
        assert team["scopes"] == ["graphs:read", "graphs:write"]
        assert team["delegation_depth"] == 0
        assert team["created_by_key_id"] == "key-000"
        assert team["legacy_full_access"] is False  # deleg=0 → not legacy

    def test_c1_membership_path_is_legacy_full_access(self, fake):
        """A long-lived key with no api_keys row (membership path) has no
        scopes/delegation → legacy full access (matches today)."""
        fake.tables["organizations"] = [dict(FREE_TEAM)]
        fake.seed("org_memberships", [_membership_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_id"] is None
        assert team["scopes"] == []
        assert team["delegation_depth"] is None
        assert team["legacy_full_access"] is True
        assert team["graph_namespace"] is None  # FREE_TEAM has no graph_name

    def test_c1_graph_bound_namespace_resolved_from_graphs_table(self, fake):
        """A graph-bound key resolves its namespace from the graphs row."""
        fake.tables["organizations"] = [dict(FREE_TEAM)]
        fake.seed("api_keys", [_key_row(
            graph_id="g_abc123def4567890",
            scopes=["graphs:read"],
            delegation_depth=0,
        )])
        fake.seed("graphs", [{
            "id": "g_abc123def4567890", "org_id": "team-free-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-free-001_g_g_abc123def4567890",
            "status": "active",
        }])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_namespace"] == (
            "team_team-free-001_g_g_abc123def4567890")
        assert team["graph_is_default"] is False

    def test_c1_graph_bound_default_graph_flag(self, fake):
        """#17295: a key bound to a kind='default' graphs row resolves
        graph_is_default True from the same binding read."""
        fake.tables["organizations"] = [dict(FREE_TEAM)]
        fake.seed("api_keys", [_key_row(
            graph_id="g_defrow0000001",
            scopes=["graphs:read"],
            delegation_depth=None,
        )])
        fake.seed("graphs", [{
            "id": "g_defrow0000001", "org_id": "team-free-001",
            "name": "default", "kind": "default",
            "namespace": "team_team-free-001",
            "status": "active",
        }])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_id"] == "g_defrow0000001"
        assert team["graph_is_default"] is True

    def test_c1_drift_safe_pre_c1_schema(self, fake):
        """D3 (#1096): a schema one migration behind (no C1 columns) fails
        soft to the pre-C1 shape — and the #1148 enabled gate SURVIVES the
        drift (ladder drops the C1 tier first, never `enabled`; history
        review P1: #1705 round-1 rejected dropping an older gate)."""
        fake = FakeControlPlane(
            {"organizations": [dict(FREE_TEAM)]},
            missing_columns={"api_keys": {
                "graph_id", "scopes", "delegation_depth", "created_by_key_id"}})
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["graph_id"] is None
        assert team["scopes"] == []
        assert team["delegation_depth"] is None
        assert team["legacy_full_access"] is True
        assert team["tenancy_unreadable"] is True

    def test_c1_drift_preserves_enabled_gate(self):
        """P1 fix: a pre-C1 schema (C1 columns missing, enabled present) must
        still REJECT a disabled key — the ladder drops the C1 tier first,
        never the #1148 enabled gate."""
        fake = FakeControlPlane(
            {"organizations": [dict(FREE_TEAM)]},
            missing_columns={"api_keys": {
                "graph_id", "scopes", "delegation_depth", "created_by_key_id"}})
        fake.seed("api_keys", [_key_row(enabled=False)])
        assert resolve_api_key(fake, TOKEN) is None  # disabled key stays rejected

    def test_c1_graph_bound_missing_row_fails_closed(self):
        """Security review P1: a graph-bound key whose graphs row is missing
        (drift race / soft-deleted graph) resolves graph_namespace None —
        NEVER the team default graph (a scoped key must not widen onto the
        default graph boundary)."""
        fake = FakeControlPlane({"organizations": [{
            "id": "team-free-001", "name": "Free Team", "tier": "free",
            "max_users": 1, "max_graphs": 1, "graph_size_cap": 10000,
            "ops_allowance": 1000, "graph_name": "team_team-free-001",
        }]})
        fake.seed("api_keys", [_key_row(
            graph_id="g_missingrow00", scopes=["graphs:read"],
            delegation_depth=0)])
        team = resolve_api_key(fake, TOKEN)
        assert team["graph_id"] == "g_missingrow00"
        assert team["graph_namespace"] is None  # fail-closed, not default
        assert team["legacy_full_access"] is False

    def test_inactive_membership_does_not_resolve(self, fake):
        fake.seed("org_memberships",
                  [_membership_row(status="removed"), _membership_row(status="invited")])
        assert resolve_api_key(fake, TOKEN) is None

    def test_missing_team_fails_closed(self, fake):
        """A key whose team row vanished → None (401), never authenticate."""
        fake.tables["organizations"] = []
        fake.seed("api_keys", [_key_row()])
        assert resolve_api_key(fake, TOKEN) is None

    def test_control_plane_error_raises_fail_closed(self):
        """P1-3: a Supabase query error RAISES — never None (401) and never a
        registry fallback."""
        with pytest.raises(RuntimeError):
            resolve_api_key(ErrorControlPlane(), TOKEN)

    def test_tier_and_quota_from_teams_row(self, fake):
        """Tier/quota come from the teams row (plan Task 3)."""
        fake.tables["organizations"] = [dict(TEAM_TIER_TEAM)]
        fake.seed("api_keys", [_key_row(org_id="team-team-001")])
        team = resolve_api_key(fake, TOKEN)
        assert team["tier"] == "team"
        # Team tier = unlimited → None preserved (matches registry path)
        assert team["max_users"] is None
        assert team["max_graphs"] is None
        # points counter counts graph nodes → graph_size_cap (#310 GAP-B)
        assert team["max_points"] == 500000
        # Team tier API keys are unlimited (None, Option B / #14245)
        assert team["max_api_keys"] is None
        # #4010: sessions are unlimited for every tier — always None.
        assert team["max_sessions"] is None

    def test_free_tier_quota_falls_back_to_pricing(self, fake):
        """0006 teams has no max_api_keys/max_sessions columns → pricing
        resolves max_api_keys; max_sessions is unlimited (#4010)."""
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team["max_users"] == 1
        assert team["max_graphs"] == 1
        assert team["max_points"] == 10000
        assert team["max_sessions"] is None
        assert team["max_api_keys"] > 0

    def test_max_points_override_honored_over_graph_size_cap(self, fake):
        """#1859 P3-2: a teams.max_points override (migration
        20260817000001) wins over graph_size_cap at resolve_api_key; a NULL
        override falls back to graph_size_cap (GAP-B), then pricing."""
        fake.tables["organizations"] = [dict(FREE_TEAM, max_points=12345)]
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team["max_points"] == 12345
        # NULL override → graph_size_cap fallback
        fake.tables["organizations"] = [dict(FREE_TEAM, max_points=None)]
        team = resolve_api_key(fake, TOKEN)
        assert team["max_points"] == FREE_TEAM["graph_size_cap"]

    def test_dict_shape_matches_registry_contract(self, fake):
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        for key in ("org_id", "key_id", "tier", "max_users", "max_graphs",
                    "max_points", "max_api_keys", "max_sessions"):
            assert key in team, f"missing {key}"

    def test_resolve_api_key_refuses_corrupt_limit_by_field(self, fake, caplog):
        """#10136: a present-but-unreadable stored limit is refused by field
        name at the resolver, not a bare int() ValueError swallowed into an
        unnamed 500 by the auth wrapper."""
        import logging

        from tortoise.quota import QuotaCheckError
        fake.seed("api_keys", [_key_row()])
        for field_name in ("max_users", "max_graphs", "max_points"):
            fake.tables["organizations"][0][field_name] = "unreadable"
            with pytest.raises(QuotaCheckError, match=field_name) as ei:
                resolve_api_key(fake, TOKEN)
            assert ei.value.field == field_name
            assert ei.value.code == "quota_limit_unreadable"
            fake.tables["organizations"][0][field_name] = FREE_TEAM.get(field_name)
        errors = [r.getMessage() for r in caplog.records
                  if r.levelno >= logging.ERROR]
        assert any("field=max_points" in m for m in errors), errors

    def test_auth_wrapper_returns_structured_refusal(self, fake, monkeypatch):
        """#10136: the auth wrapper maps the resolver's named fault to
        {code, field, message} — never the opaque {"detail": "Auth error"}."""
        import asyncio

        from starlette.datastructures import Headers
        from starlette.requests import Request

        import tortoise.supabase_control as sc
        from tortoise.hosted_api import _get_current_org_supabase
        monkeypatch.setenv("SUPABASE_URL", "https://10136.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-10136")
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        fake.seed("api_keys", [_key_row()])
        fake.tables["organizations"][0]["max_points"] = "unreadable"
        request = Request({
            "type": "http", "method": "GET", "path": "/v1/sessions",
            "query_string": b"", "headers": Headers({}).raw,
        })
        with pytest.raises(Exception) as ei:
            asyncio.run(_get_current_org_supabase(request, TOKEN))
        assert ei.type.__name__ == "HTTPException"
        assert ei.value.status_code == 500
        detail = ei.value.detail
        assert isinstance(detail, dict), detail
        assert detail["code"] == "quota_limit_unreadable"
        assert detail["field"] == "max_points"
        assert "max_points" in detail["message"]

    def test_invitation_accept_refuses_corrupt_stored_max_users(self, fake):
        """#10136: the invitation seat writer coerces stored max_users through
        the shared helper instead of int() crashing unnamed."""
        from tortoise.quota import QuotaCheckError
        org = next(o for o in fake.tables["organizations"]
                   if o["id"] == "team-1")
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        org["max_users"] = "unreadable"
        with pytest.raises(QuotaCheckError, match="max_users") as ei:
            invitation_accept(fake, inv["token"], _U2)
        assert ei.value.field == "max_users"

    def test_invitation_accept_by_id_refuses_corrupt_stored_max_users(self, fake):
        from tortoise.quota import QuotaCheckError
        org = next(o for o in fake.tables["organizations"]
                   if o["id"] == "team-1")
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        org["max_users"] = "unreadable"
        with pytest.raises(QuotaCheckError, match="max_users") as ei:
            invitation_accept_by_id(fake, inv["id"], _U2,
                                    user_email="bob@example.com")
        assert ei.value.field == "max_users"

    def test_session_user_org_refuses_corrupt_limit_by_field(self, fake,
                                                            monkeypatch):
        """#10136: the session-lane resolver refuses a corrupt stored limit by
        field name (the key-auth twin is covered above)."""
        import asyncio

        from starlette.datastructures import Headers
        from starlette.requests import Request

        import tortoise.supabase_control as sc
        from tortoise.hosted_api import _session_user_org
        from tortoise.quota import QuotaCheckError
        monkeypatch.setenv("SUPABASE_URL", "https://10136.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc-10136")
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        fake.seed("org_memberships", [{
            "user_id": _U1, "org_id": "team-free-001", "role": "owner",
            "status": "active", "org_name": "free-team"}])
        fake.tables["organizations"][0]["max_points"] = "unreadable"
        request = Request({
            "type": "http", "method": "GET", "path": "/v1/team",
            "query_string": b"", "headers": Headers({}).raw,
        })
        with pytest.raises(QuotaCheckError, match="max_points") as ei:
            asyncio.run(_session_user_org(request, {"user_id": _U1}))
        assert ei.value.field == "max_points"



# ── #1096 fail-soft additive teams columns (post-#1001 auth resilience) ───

class TestResolveApiKeyFailSoft:
    def test_resolve_api_key_additive_columns_missing_fail_soft(self, fake,
                                                               caplog):
        """#1096: teams missing 0015 additive columns (the #1001 drift) →
        resolve returns the team, NOT RuntimeError; additive fields default
        to safe values (un-suspended/un-flagged; key login allowed); the
        base read still carries real values (email, 0006) and the degrade
        is logged (drift stays diagnosable)."""
        fake.tables["organizations"][0]["email"] = "owner@example.com"
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        fake.seed("api_keys", [_key_row()])
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["org_id"] == "team-free-001"
        assert team["tier"] == "free"
        assert team["max_points"] == 10000
        assert team["suspended_at"] is None
        assert team["flagged_at"] is None
        # 0006 base column — the base retry carries the REAL value (not a
        # None pad): proves the base-vs-additive split is discriminating.
        assert team["email"] == "owner@example.com"
        # 20260813000005 additive — safe default is ALLOWED (matches the
        # column's NOT NULL DEFAULT true; the #1148 gate must not 403
        # key-auth management during drift).
        assert team["dashboard_key_login"] is True
        assert any("additive" in r.message for r in caplog.records)

    def test_resolve_api_key_dashboard_key_login_only_drift(self, fake,
                                                           caplog):
        """#1096: the 20260813000005 additive class alone (dashboard_key_login
        missing while 0015 present) fails soft the same way — key login
        degrades to the safe default True."""
        fake.missing_columns = {"organizations": {"dashboard_key_login"}}
        fake.seed("api_keys", [_key_row()])
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["dashboard_key_login"] is True
        assert any("additive" in r.message for r in caplog.records)

    def test_resolve_api_key_dkl_only_drift_keeps_suspension(self, fake):
        """#1096 (code-review fix): a 20260813000005-ONLY drift must NOT
        discard real 0015 suspension state — the tiered retry reads
        suspended_at/flagged_at on the second attempt (discarding it would
        bypass enforcement with REAL data present)."""
        fake.tables["organizations"][0]["suspended_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        fake.missing_columns = {"organizations": {"dashboard_key_login"}}
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["suspended_at"] is not None  # real 0015 data kept
        assert team["dashboard_key_login"] is True  # dkl tier padded to default

    def test_resolve_api_key_api_keys_enabled_drift_fail_soft(self, fake,
                                                             caplog):
        """#1096 (code-review fix): api_keys.enabled is additive
        (20260813000005) — a schema missing it fails soft to the pre-#1148
        default True instead of taking down ALL key auth at step 1 (the
        realistic drift fails the api_keys read first; the caplog WARNING
        discriminates the degrade)."""
        fake.missing_columns = {"api_keys": {"enabled"}}
        fake.seed("api_keys", [_key_row()])
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["enabled"] is True
        assert any("enabled" in r.message for r in caplog.records)

    def test_resolve_api_key_api_keys_base_column_drift_fails_closed(self,
                                                                    fake,
                                                                    caplog):
        """#1096 (code-review fix): an api_keys BASE-column drift (0007) fails
        the auth hot path CLOSED at step 1 — combined read raises → base
        retry also raises (revoked_at stays in the base set) → RuntimeError
        + the fatal-path tripwire (symmetric with the teams ladder)."""
        fake.missing_columns = {"api_keys": {"revoked_at"}}
        fake.seed("api_keys", [_key_row()])
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):  # noqa: SIM117
            with pytest.raises(RuntimeError):
                resolve_api_key(fake, TOKEN)
        assert any("api_keys base-only read failed" in r.message
                   for r in caplog.records)

    def test_marker_column_drift_degrades_marker_only(self, fake, caplog):
        """#2040 (code-review round 3): a schema missing ONLY the
        post-swap pack-failure marker column (20260830000001) must degrade
        just the marker (already-fast-path re-validates — convergent) while
        the #1230 ledger + max_points stay readable. The marker's OWN tier
        (dropped first) prevents a single missing column from dropping the
        whole import tier (which would break the idempotency read)."""
        from tortoise.supabase_control import org_by_id
        fake.tables["organizations"][0]["last_import_sha256"] = "sha-a"
        fake.tables["organizations"][0]["max_points"] = 999
        fake.missing_columns = {"organizations": {"last_import_pack_failed_sha256"}}
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = org_by_id(fake, "team-free-001")
        assert team is not None
        # marker padded to safe None (its tier dropped first)
        assert team.get("last_import_pack_failed_sha256") is None
        # #1230 ledger + points-cap override still readable (import tier intact)
        assert team.get("last_import_sha256") == "sha-a"
        assert team.get("max_points") == 999
        assert any("additive" in r.message for r in caplog.records)

    def test_marker_column_drift_session_lane_keeps_suspension(self, fake):
        """#2040 (code-review round 4): the SESSION lane's team resolver
        (_session_user_org, hosted_api.py) runs the SAME full additive
        ladder — a schema missing ONLY the marker column must degrade the
        marker tier alone so the #1828 suspension gate still sees REAL
        suspended_at data (fail-closed on drift, not fail-open)."""
        import asyncio
        from datetime import datetime, timezone

        from starlette.datastructures import Headers
        from starlette.requests import Request

        # hosted-mode env (session auth is hosted-only)
        import tortoise.supabase_control as sc
        from tortoise.hosted_api import _session_user_org
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        try:
            fake.seed("org_memberships", [{
                "user_id": "9f2c1a40-0000-4a00-8000-000000000001",
                "org_id": "team-free-001", "role": "owner",
                "status": "active", "org_name": "free-team",
            }])
            fake.tables["organizations"][0]["suspended_at"] = \
                datetime.now(timezone.utc).isoformat()  # noqa: UP017
            fake.tables["organizations"][0]["max_points"] = 999
            fake.missing_columns = {"organizations": {"last_import_pack_failed_sha256"}}
            request = Request({
                "type": "http", "method": "GET", "path": "/v1/team",
                "query_string": b"",
                "headers": Headers({"cf-ipcountry": "MX"}).raw,
            })
            with pytest.raises(Exception) as ei:
                asyncio.run(_session_user_org(
                    request, {"user_id": "9f2c1a40-0000-4a00-8000-000000000001"}))
            assert ei.type.__name__ == "HTTPException"
            assert ei.value.status_code == 403
            assert "suspended" in str(ei.value.detail)
        finally:
            monkeypatch.undo()

    def test_session_lane_dkl_carries_stored_flag_and_drift_default(self,
                                                                    fake):
        """#2475: _session_user_org (the session-lane /v1/team resolver) must
        carry the REAL dashboard_key_login column — the dashboard switch
        renders from this lane, and a hardcoded True made a persisted
        toggle-off snap back ON on reload. Null/missing (additive drift)
        still degrades to the safe default True, mirroring the key lane's
        `True if _dkl is None else _dkl` (#1096)."""
        import asyncio

        from starlette.datastructures import Headers
        from starlette.requests import Request

        import tortoise.supabase_control as sc
        from tortoise.hosted_api import _session_user_org
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        # the post-auth abuse hook is best-effort but needs an engine — keep
        # this auth-resolution unit test offline/deterministic.
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        try:
            fake.seed("org_memberships", [{
                "user_id": "9f2c1a40-0000-4a00-8000-000000000001",
                "org_id": "team-free-001", "role": "owner",
                "status": "active", "org_name": "free-team",
            }])
            request = Request({
                "type": "http", "method": "GET", "path": "/v1/team",
                "query_string": b"",
                "headers": Headers({"cf-ipcountry": "MX"}).raw,
            })
            user = {"user_id": "9f2c1a40-0000-4a00-8000-000000000001"}
            # stored False → the session team dict carries False (#2475 fix;
            # pre-fix this was the hardcoded True that broke the reload).
            fake.tables["organizations"][0]["dashboard_key_login"] = False
            team = asyncio.run(_session_user_org(request, user))
            assert team["dashboard_key_login"] is False
            # stored True rides as True (the common case)
            fake.tables["organizations"][0]["dashboard_key_login"] = True
            team = asyncio.run(_session_user_org(request, user))
            assert team["dashboard_key_login"] is True
            # drift: additive DKL column missing → safe default True (the
            # #1148 gate must not 403 key-auth management during drift; the
            # UI switch renders "on" for teams that never disabled it).
            fake.missing_columns = {"organizations": {"dashboard_key_login"}}
            team = asyncio.run(_session_user_org(request, user))
            assert team["dashboard_key_login"] is True
            # #4010: the session-lane resolver, like every other limit
            # builder, must carry `max_sessions` — present with None
            # (unlimited). A missing key is fail-closed at the sessions gate
            # (#310 GAP-B), so this is a contract assertion, not a nicety.
            assert "max_sessions" in team, (
                "_session_user_org dropped max_sessions — a sessions-gated "
                "write through this dict would 500 (#4010)")
            assert team["max_sessions"] is None
        finally:
            monkeypatch.undo()

    def test_marker_column_drift_quota_keeps_max_points(self, fake):
        """#2040 (code-review round 5): resolve_org_limits runs the SAME
        full additive ladder — marker-column-only drift must degrade just
        the marker while max_points (the #1859 points-cap override) stays
        readable; a missing 2040 tier would 400 every rung → hard 500 on
        every quota-enforced write (the exact #1832 class)."""
        from tortoise.quota import resolve_org_limits
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_role_key_test")
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        try:
            import tortoise.supabase_control as sc
            monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
            fake.tables["organizations"][0]["max_points"] = 999
            fake.missing_columns = {"organizations": {"last_import_pack_failed_sha256"}}
            limits = resolve_org_limits("team-free-001")
            assert limits["max_points"] == 999  # override survives drift
        finally:
            monkeypatch.undo()

    def test_resolve_api_key_api_keys_enabled_false_drift_fail_open(self,
                                                                   fake):
        """#1096 accepted-risk doc (code-review fix): a per-key DISABLED
        key (enabled=False, #1148) re-authenticates under enabled-column
        drift — the base retry cannot read the stored False, so the reject
        never fires (the same fail-open class as the teams dashboard-key
        gate). Pins the actual behavior so a future change cannot silently
        flip it; healthy-mode reject unchanged."""
        fake.seed("api_keys", [_key_row(enabled=False)])
        fake.missing_columns = {"api_keys": {"enabled"}}
        assert resolve_api_key(fake, TOKEN) is not None  # fail-open under drift
        fake.missing_columns = None
        assert resolve_api_key(fake, TOKEN) is None  # healthy reject unchanged

    def test_resolve_api_key_stored_false_drift_fail_open(self, fake):
        """#1096 accepted-risk doc: additive drift loses ALL additive state —
        a stored dashboard_key_login=False is not readable through the base
        retry, so the gate degrades to the pre-20260813000005 default True
        (fail-open, same class as the suspension degrade). Pins the actual
        behavior so a future change cannot silently flip it closed."""
        fake.tables["organizations"][0]["dashboard_key_login"] = False
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        fake.seed("api_keys", [_key_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["dashboard_key_login"] is True  # drift lose-all-additive
        # healthy-mode False is still carried (the gate stays closed)
        fake.missing_columns = None
        assert resolve_api_key(fake, TOKEN)["dashboard_key_login"] is False

    def test_resolve_api_key_deletion_columns_drift_fails_closed(self, caplog):
        """#1096/#1709-fixer-P1: the 20260813000001 class (deleted_at/
        grace_hours) now RIDES _TEAM_BASE_SELECT (the #1709 recovery guard
        reads deleted_at for real) → a schema missing it FAILS CLOSED on
        resolve — never authenticates a team whose soft-delete state cannot
        be read (same contract as org_by_id's deletion guard; suspension
        stays fail-soft, deletion fails-closed)."""
        fake = FakeControlPlane(
            {"api_keys": [_key_row()], "org_memberships": [],
             "organizations": [dict(FREE_TEAM)]},
            missing_columns={"organizations": {"deleted_at", "grace_hours"}})
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):  # noqa: SIM117
            with pytest.raises(RuntimeError):
                resolve_api_key(fake, TOKEN)
        assert any("base-only read failed" in r.message for r in caplog.records)

    def test_quota_select_reads_deleted_at_and_graph_name(self, fake):
        """#1709-fixer-P1: deleted_at + graph_name ride _TEAM_BASE_SELECT (so
        _QUOTA_SELECT) — the app-layer deleted-team check in
        _agent_recover_flow reads REAL state (previously a dead .get() on an
        unselected column)."""
        fake.tables["organizations"][0]["deleted_at"] = "2026-01-01T00:00:00Z"
        fake.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        from tortoise.supabase_control import _QUOTA_SELECT, _orgs_row_fail_soft

        row = _orgs_row_fail_soft(fake, "team-free-001", select=_QUOTA_SELECT,
                                   additive_tiers=[])
        assert row is not None
        assert row["deleted_at"] == "2026-01-01T00:00:00Z"
        assert row["graph_name"] == "team_team-free-001"
        # not-drifted: deleted_at is carried as-is (None when unset)
        fake.tables["organizations"][0]["deleted_at"] = None
        row = _orgs_row_fail_soft(fake, "team-free-001", select=_QUOTA_SELECT,
                                   additive_tiers=[])
        assert row["deleted_at"] is None

    def test_org_billing_state_reads_the_row_and_fails_soft(self, fake):
        """#4640: the forward twin of org_id_for_stripe_customer — the portal
        read and the checkout guard both consume it. Absent row → {}; a
        pre-0012 schema degrades the additive columns to None while the 0006
        base ``stripe_customer_id`` survives."""
        from tortoise.supabase_control import org_billing_state

        fake.tables["organizations"][0].update({
            "stripe_customer_id": "cus_4640",
            "subscription_status": "active",
            "customer_email": "owner@example.com",
        })
        state = org_billing_state(fake, "team-free-001")
        assert state["stripe_customer_id"] == "cus_4640"
        assert state["subscription_status"] == "active"
        assert state["customer_email"] == "owner@example.com"
        # absent row → no customer anywhere
        assert org_billing_state(fake, "no-such-org") == {}
        # pre-0012 drift: the additive tier drops, the base column survives
        fake.missing_columns = {"organizations": {
            "subscription_status", "customer_email"}}
        state = org_billing_state(fake, "team-free-001")
        assert state["stripe_customer_id"] == "cus_4640"
        assert state["subscription_status"] is None
        assert state["customer_email"] is None

    def test_past_due_expired_grace_degrades_resolved_limits(self, monkeypatch, fake):
        """#8893: Supabase production auth seam enforces the lazy grace ladder.

        The real row shape — ``past_due`` + ISO-8601 ``grace_until`` stored by
        the webhook + paid ``pro`` tier/limits — must resolve to FREE limits
        once grace expires, refuse at the free cap, keep PRO inside the window,
        and match ``quota.resolve_org_limits``.
        """
        from datetime import UTC, datetime, timedelta

        import tortoise.quota as quota
        import tortoise.supabase_control as sc
        from tortoise.pricing import tier_limits
        from tortoise.quota import QuotaExceededError, enforce_org_limit

        fake.seed("api_keys", [_key_row()])
        free = tier_limits("free")
        pro = tier_limits("pro")
        free_mp = int(free["max_graph_nodes"])
        pro_mp = int(pro["max_graph_nodes"])
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        row = fake.tables["organizations"][0]
        row["tier"] = "pro"
        row["max_users"] = pro["max_users_per_team"]
        row["max_graphs"] = pro["max_graphs_per_team"]
        row["max_points"] = pro_mp
        row["graph_size_cap"] = pro_mp
        row["subscription_status"] = "past_due"
        row["grace_until"] = past

        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["tier"] == "free"
        assert team["max_points"] == free_mp
        assert team["max_users"] == free["max_users_per_team"]
        assert team["max_graphs"] == free["max_graphs_per_team"]
        monkeypatch.setattr(quota, "_count_resource", lambda *a, **k: free_mp + 1)
        with pytest.raises(QuotaExceededError) as exc_info:
            enforce_org_limit(team, "points", sdk=object())
        assert exc_info.value.limit == free_mp

        # Inside the grace window the paid tier stays.
        row["grace_until"] = future
        team = resolve_api_key(fake, TOKEN)
        assert team["tier"] == "pro"
        assert team["max_points"] == pro_mp
        enforce_org_limit(team, "points", sdk=object())

        # quota.resolve_org_limits agrees in the Supabase lane.
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        row["grace_until"] = past
        limits = quota.resolve_org_limits("team-free-001")
        assert limits["tier"] == "free"
        assert limits["max_points"] == free_mp
        assert limits["max_users"] == free["max_users_per_team"]
        assert limits["max_graphs"] == free["max_graphs_per_team"]

        # OAuth MCP credential resolver uses the same composition.
        import tortoise.oauth as oauth
        oauth_limits = oauth._quota_fields(
            fake, {"id": "team-free-001", **row})
        assert oauth_limits["tier"] == "free"
        assert oauth_limits["max_points"] == free_mp
        assert oauth_limits["max_users"] == free["max_users_per_team"]
        row["grace_until"] = future
        oauth_limits = oauth._quota_fields(
            fake, {"id": "team-free-001", **row})
        assert oauth_limits["tier"] == "pro"
        assert oauth_limits["max_points"] == pro_mp

        # Session-JWT auth lane (_session_user_org) applies the same degrade.
        import asyncio

        from starlette.datastructures import Headers
        from starlette.requests import Request

        from tortoise.hosted_api import _session_user_org
        monkeypatch.setenv("TORTOISE_ABUSE_DISABLED", "1")
        fake.seed("org_memberships", [{
            "user_id": "9f2c1a40-0000-4a00-8000-000000000001",
            "org_id": "team-free-001", "role": "owner",
            "status": "active", "org_name": "free-team",
        }])
        row["grace_until"] = past
        sess = asyncio.run(_session_user_org(
            Request({
                "type": "http", "method": "GET", "path": "/v1/team",
                "query_string": b"",
                "headers": Headers({"cf-ipcountry": "MX"}).raw,
            }),
            {"user_id": "9f2c1a40-0000-4a00-8000-000000000001"}))
        assert sess["tier"] == "free"
        assert sess["max_points"] == free_mp
        assert sess["max_users"] == free["max_users_per_team"]

        # grace_until rides the 0012 billing ladder: a schema missing that
        # column degrades the billing fields rather than failing auth.
        fake.missing_columns = {"organizations": {"grace_until"}}
        drift_team = resolve_api_key(fake, TOKEN)
        assert drift_team is not None
        assert drift_team["tier"] == "pro"

    def test_resolve_api_key_carries_suspension_state(self, fake):
        """O/I/T target 2: with the columns PRESENT, suspension state still
        resolves (enforcement is unchanged — REST 403 / MCP -32006 consume
        this field)."""
        fake.seed("api_keys", [_key_row()])
        fake.tables["organizations"][0]["suspended_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["suspended_at"] is not None

    def test_resolve_api_key_degrade_then_recover(self, fake):
        """#1096: degrade-then-recover — the helper is stateless; after the
        additive columns become readable again, enforcement resumes (a
        future latch/cache in the degrade path must not stick)."""
        fake.seed("api_keys", [_key_row()])
        fake.tables["organizations"][0]["suspended_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        assert resolve_api_key(fake, TOKEN)["suspended_at"] is None  # degraded
        fake.missing_columns = None
        assert resolve_api_key(fake, TOKEN)["suspended_at"] is not None  # recovered

    def test_resolve_api_key_missing_team_under_drift_returns_none(self, fake):
        """#1096: drift + absent team — the base retry returns [] → None
        (401), never a raise (fail-closed on not-found, fail-soft on drift)."""
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        fake.seed("api_keys", [_key_row(org_id="team-gone")])
        assert resolve_api_key(fake, TOKEN) is None

    def test_long_lived_key_resolves_under_0015_drift(self, fake):
        """#1096: the org_memberships (long-lived key) branch drifts the
        same way — the shared _orgs_row_fail_soft teams read degrades
        identically; the membership query itself is drift-scoped."""
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        fake.seed("org_memberships", [_membership_row()])
        team = resolve_api_key(fake, TOKEN)
        assert team is not None
        assert team["org_id"] == "team-free-001"
        assert team["suspended_at"] is None
        assert team["flagged_at"] is None

    def test_resolve_api_key_base_column_drift_fails_closed(self, fake,
                                                           caplog):
        """#1096: a drifted BASE column (0006) fails the auth hot path
        CLOSED — combined read raises → base retry also raises (ops_allowance
        stays in the base set) → RuntimeError + the fatal-path WARNING."""
        fake.missing_columns = {"organizations": {"ops_allowance"}}
        fake.seed("api_keys", [_key_row()])
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):  # noqa: SIM117
            with pytest.raises(RuntimeError):
                resolve_api_key(fake, TOKEN)
        assert any("base-only read failed" in r.message for r in caplog.records)


class TestUpdateOrgBillingSeam:
    """#4726 F2: ``update_org_billing`` is documented fail-closed, and a
    PATCH that matches no row is a dropped write — not a success."""

    def test_update_org_billing_raises_when_the_row_is_absent(self, fake):
        """Absent org row → loud RuntimeError, never a silent 0-row no-op.

        Failing value: a PATCH result of ``[]`` for an id not present in
        ``organizations`` (PostgREST's ``return=minimal`` body is empty for
        both 0 and 1 matched rows, so the seam requests representation).
        Reachable in the fixture: ``fake`` holds ``team-free-001`` / ``team-1``,
        so ``no-such-org`` matches nothing.
        """
        from tortoise.supabase_control import update_org_billing

        with pytest.raises(RuntimeError, match="no organizations row matched"):
            update_org_billing(fake, "no-such-org", {"tier": "pro"})

    def test_update_org_billing_writes_the_present_row(self, fake):
        """The 0-row guard must not red the normal path: an existing row
        PATCHes and returns None. Reachable in the fixture:
        ``team-free-001`` exists.
        """
        from tortoise.supabase_control import update_org_billing

        update_org_billing(fake, "team-free-001", {"tier": "pro"})
        assert fake.tables["organizations"][0]["tier"] == "pro"


class TestTeamByID:
    def test_team_by_id_additive_columns_missing_fail_soft(self, fake,
                                                           caplog):
        """#1096: org_by_id survives 0015 + 20260813000005 drift
        (suspension/staging + key-login columns) — returns the row with
        safe None defaults, no raise; the caplog WARNING discriminates the
        degrade actually firing (a None assert alone would pass without
        drift, since FREE_TEAM lacks the columns)."""
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at",
                                           "dashboard_key_login"}}
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = org_by_id(fake, "team-free-001")
        assert team is not None
        assert team["name"] == "Free Team"
        assert team["suspended_at"] is None
        assert team["flagged_at"] is None
        assert team["dashboard_key_login"] is None  # raw seam value
        assert team["deleted_at"] is None  # base column read via retry
        assert any("additive" in r.message for r in caplog.records)

    def test_team_by_id_missing_team_under_drift_returns_none(self, fake):
        """#1096: org_by_id drift + absent team — the base retry returns
        [] → None, never a raise (fail-closed on not-found)."""
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        assert org_by_id(fake, "missing") is None

    def test_team_by_id_dkl_only_drift_keeps_suspension(self, fake):
        """#1096 (code-review fix): org_by_id's tiered retry — a
        20260813000005-ONLY drift keeps real 0015 suspension state."""
        fake.tables["organizations"][0]["suspended_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        fake.missing_columns = {"organizations": {"dashboard_key_login"}}
        team = org_by_id(fake, "team-free-001")
        assert team is not None
        assert team["suspended_at"] is not None  # real 0015 data kept
        assert team["dashboard_key_login"] is None  # dkl tier padded (raw seam)

    def test_team_by_id_deleted_at_survives_0015_drift(self, fake, caplog):
        """#1096: the deletion kill-switch must survive 0015 drift — a SET
        deleted_at (soft-deleted team) is carried by the base retry, so
        invitation_accept/export_team 410 guards keep firing. The caplog
        WARNING proves the retry (not just the select) fired."""
        fake.tables["organizations"][0]["deleted_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = org_by_id(fake, "team-free-001")
        assert team is not None
        assert team["deleted_at"] is not None
        assert any("additive" in r.message for r in caplog.records)

    def test_team_by_id_deletion_columns_drift_fails_closed(self, caplog):
        """#1096: the #302 soft-delete columns are NOT fail-soft — a schema
        missing deleted_at/grace_hours fails the deletion guard CLOSED
        (RuntimeError propagates), never opening the 410 kill-switch; the
        fatal-path WARNING (the drift-diagnosability tripwire) fires and
        names the retry select."""
        fake = FakeControlPlane(
            {"api_keys": [], "org_memberships": [], "organizations": [dict(FREE_TEAM)]},
            missing_columns={"organizations": {"deleted_at", "grace_hours"}})
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):  # noqa: SIM117
            with pytest.raises(RuntimeError):
                org_by_id(fake, "team-free-001")
        assert any("base-only read failed" in r.message for r in caplog.records)

    def test_team_by_id_base_read_fails_closed(self):
        """#1096: the base-only retry must NOT swallow a real outage — a
        broken teams read still propagates RuntimeError (fail-closed)."""
        with pytest.raises(RuntimeError):
            org_by_id(ErrorControlPlane(), "team-free-001")

    def test_invitation_accept_410_under_0015_drift(self, fake):
        """#1096: the deletion kill-switch fires at the CONSUMER level under
        0015 drift — a soft-deleted team still 410s invitation_accept (the
        deleted_at-carried test proves the mechanism; this proves the
        contract the Architecture section claims)."""
        inv = invitation_mint(fake, "team-free-001", "bob@example.com",
                              "member", "owner-1")
        fake.tables["organizations"][0]["deleted_at"] = \
            datetime.now(timezone.utc).isoformat()  # noqa: UP017
        fake.missing_columns = {"organizations": {"suspended_at", "flagged_at"}}
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2)
        assert ei.value.status == 410


# ── update_last_used (#685 write-through) ───────────────────────────────────

class TestUpdateLastUsed:
    def test_sets_last_used_at_on_api_keys_row(self, fake):
        fake.seed("api_keys", [_key_row()])
        # ⛔ #10893: the RETURN VALUE IS THE RETRY SIGNAL. A landed write must
        # report True or the detached writer releases the coalescing window after
        # EVERY success — one PATCH per authenticated request, the defect this
        # PR removes. Pinned here, where the contract is produced, because every
        # other test fakes this helper out.
        assert update_last_used(fake, "key-001") is True
        assert fake.tables["api_keys"][0]["last_used_at"] is not None

    def test_best_effort_never_raises(self):
        """Telemetry write must never gate auth — errors are swallowed."""
        # NOT landed → False, so the caller retries instead of sitting out a
        # window in which nothing was written (#10893).
        assert update_last_used(ErrorControlPlane(), "key-001") is False


# ── Env gating (plan Task 8 variable, minimal here) ─────────────────────────

class TestEnvGating:
    def test_registry_forced_when_toggle_set(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
        monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc")
        assert is_supabase_enabled() is False

    def test_supabase_default_when_configured(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
        monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc")
        assert is_supabase_enabled() is True

    def test_registry_default_without_creds(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        assert is_supabase_enabled() is False

    def test_supabase_mode_requires_creds(self, monkeypatch):
        """Explicit TORTOISE_CONTROL_PLANE=supabase with missing creds is
        FAIL-CLOSED (code-review P2, PR #851): enabled=True so
        get_control_plane() raises RuntimeError (→ REST 500 / MCP 503) — a
        Supabase-only deployment must never silently authenticate via the
        registry."""
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        assert is_supabase_enabled() is True
        from tortoise.supabase_control import SupabaseControlPlane
        with pytest.raises(RuntimeError, match="not configured"):
            SupabaseControlPlane()

    def test_legacy_service_key_env_accepted(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_CONTROL_PLANE", raising=False)
        monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_KEY", "svc-legacy")
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        assert is_supabase_enabled() is True


# ── Session-path helpers (get_current_user memberships, E1/E6/E8) ──────────

class TestSessionHelpers:
    def test_user_memberships_active_only_no_placeholder(self, fake):
        fake.seed("org_memberships", [
            _membership_row(org_id="team-a", user_id=_U1, lookup_hash=None),
            _membership_row(org_id="team-b", user_id=_U1, lookup_hash=None,
                            status="removed"),
            _membership_row(org_id="", user_id=_U1, lookup_hash=None),
        ])
        got = user_memberships(fake, _U1)
        assert got == [{"org_id": "team-a", "role": "owner"}]

    def test_membership_for_user_team(self, fake):
        fake.seed("org_memberships", [
            _membership_row(org_id="team-a", user_id=_U1, lookup_hash=None),
        ])
        assert membership_for_user_org(fake, _U1, "team-a") == {
            "org_id": "team-a", "role": "owner"}
        assert membership_for_user_org(fake, _U1, "team-b") is None

    def test_team_by_id_returns_row(self, fake):
        row = org_by_id(fake, "team-free-001")
        assert row is not None
        assert row["name"] == "Free Team"
        assert org_by_id(fake, "missing") is None

    def test_active_api_keys_excludes_expired(self, fake):
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()  # noqa: UP017
        fake.seed("api_keys", [
            _key_row(id="k1", expires_at=past, created_via="bootstrap"),
            _key_row(id="k2", expires_at=None, created_via="recovery"),
            _key_row(id="k3", revoked_at="2026-08-01T00:00:00Z"),
        ])
        active = active_api_keys(fake, "team-free-001")
        assert [r["id"] for r in active] == ["k2"]

    def test_active_api_keys_created_via_filter(self, fake):
        fake.seed("api_keys", [
            _key_row(id="k1", created_via="bootstrap", created_by="user-1"),
            _key_row(id="k2", created_via="recovery", created_by="user-2"),
        ])
        boot = active_api_keys(fake, "team-free-001", created_via="bootstrap",
                               created_by="user-1")
        assert [r["id"] for r in boot] == ["k1"]

    def test_insert_and_revoke_api_key(self, fake):
        insert_api_key(fake, _key_row())
        assert len(fake.tables["api_keys"]) == 1
        revoke_api_key(fake, "key-001", now="2026-08-02T00:00:00Z")
        assert fake.tables["api_keys"][0]["revoked_at"] == "2026-08-02T00:00:00Z"


# ── _is_uuid gate (#1738: match PG's uuid parser, not Python's) ──────────

class TestIsUUID:
    """#1738: _is_uuid must match PostgreSQL's uuid parser, NOT Python's
    permissive uuid.UUID(). Python accepts ``urn:uuid:...`` / ``uuid:...``
    prefixed forms; Postgres REJECTS them (22P02 → PostgREST 400), so they
    must fail the gate before a ``user_id eq`` filter is built."""

    @staticmethod
    def _is_uuid(value):
        from tortoise.supabase_control import _is_uuid
        return _is_uuid(value)

    def test_urn_form_rejected(self):
        # uuid.UUID("urn:uuid:...") succeeds — PG's parser rejects it.
        assert self._is_uuid(
            "urn:uuid:e7e0794e-267d-427c-a3a2-7d01cfd5611e") is False

    def test_uuid_prefix_form_rejected(self):
        assert self._is_uuid(
            "uuid:e7e0794e-267d-427c-a3a2-7d01cfd5611e") is False

    def test_braced_urn_form_rejected(self):
        # Python accepts "{urn:uuid:...}" (strips braces AND prefix) —
        # Postgres rejects it. The prefix check must strip braces first.
        assert self._is_uuid(
            "{urn:uuid:e7e0794e-267d-427c-a3a2-7d01cfd5611e}") is False
        assert self._is_uuid(
            "{uuid:e7e0794e-267d-427c-a3a2-7d01cfd5611e}") is False

    def test_braced_plain_accepted(self):
        assert self._is_uuid(
            "{e7e0794e-267d-427c-a3a2-7d01cfd5611e}") is True

    def test_hyphenated_accepted(self):
        assert self._is_uuid(
            "e7e0794e-267d-427c-a3a2-7d01cfd5611e") is True

    def test_32_hex_accepted(self):
        assert self._is_uuid(
            "e7e0794e267d427ca3a27d01cfd5611e") is True

    def test_braced_accepted(self):
        assert self._is_uuid(
            "{e7e0794e-267d-427c-a3a2-7d01cfd5611e}") is True

    def test_non_string_rejected(self):
        assert self._is_uuid(None) is False
        assert self._is_uuid(12345) is False
        assert self._is_uuid("") is False


# ── Invitations seam (plan Task 4: mint / accept / rescind) ───────────────

class TestInvitationSeam:
    """Mint/accept/rescind against the invitations table (E2E-3 owns).

    Covers the O/I/T contract: dedup (team,email) pending + 7-day expiry
    enforced at mint; accept verifies via lookup_hash and creates the REAL
    membership with the INVITED role; used/expired/revoked invites are
    rejected (E2E-3).
    """

    def _owner(self, fake, org_id="team-1", user_id=_U3):
        fake.seed("org_memberships", [{
            "user_id": user_id, "org_id": org_id,
            "role": "owner", "status": "active",
        }])
        # Accept's quota/tier gate (PR #864 review P2) reads the teams row —
        # seed it with a generous member cap unless a test overrides.
        if not any(t.get("id") == org_id for t in fake.tables.get("organizations", [])):
            fake.seed("organizations", [{
                "id": org_id, "name": "Invite Team", "tier": "free",
                "max_users": 100, "graph_name": f"org_{org_id}",
            }])

    # ── mint ───────────────────────────────────────────────────────────

    def test_mint_creates_pending_row_with_lookup_hash(self, fake):
        inv = invitation_mint(fake, "team-1", "bob@example.com", "admin",
                              "owner-1")
        assert inv["token"]
        assert inv["role"] == "admin"
        assert inv["status"] == "pending"
        rows = fake.tables["invitations"]
        assert len(rows) == 1
        row = rows[0]
        # token stored ONLY as SHA-256(pepper + token) — O(1) indexed verify
        assert row["lookup_hash"] == lookup_hash(inv["token"])
        assert row["status"] == "pending"
        assert row["org_id"] == "team-1"
        assert row["email"] == "bob@example.com"
        assert row["invited_by"] == "owner-1"
        # 7-day expiry (default)
        exp = datetime.fromisoformat(row["expires_at"])
        now = datetime.now(timezone.utc)  # noqa: UP017
        assert timedelta(days=6) < exp - now < timedelta(days=8)

    def test_mint_rejects_duplicate_pending(self, fake):
        """Dedup: partial unique (org_id, email) WHERE status='pending'."""
        invitation_mint(fake, "team-1", "bob@example.com", "admin", "u1")
        with pytest.raises(InvitationError) as ei:
            invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        assert ei.value.status == 409
        assert len(fake.tables["invitations"]) == 1

    def test_mint_reinvite_allowed_after_consumed(self, fake):
        """Dedup is on PENDING only — a consumed invite doesn't block a
        fresh re-invite (NULLs are distinct; the partial index enforces)."""
        inv1 = invitation_mint(fake, "team-1", "bob@example.com", "admin", "u1")
        invitation_accept(fake, inv1["token"], _U2)
        inv2 = invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        assert inv2["token"] != inv1["token"]
        assert len(fake.tables["invitations"]) == 2

    def test_mint_validates_role_and_email(self, fake):
        """0008 CHECK closes role to admin|member (owner is NOT invitable)."""
        with pytest.raises(InvitationError) as ei:
            invitation_mint(fake, "team-1", "bob@example.com", "owner", "u1")
        assert ei.value.status == 422
        with pytest.raises(InvitationError):
            invitation_mint(fake, "team-1", "not-an-email", "member", "u1")

    # ── accept ──────────────────────────────────────────────────────────

    def test_accept_creates_membership_with_invited_role(self, fake):
        """E2E-3 core: mint → lookup_hash verify → accept → REAL membership
        carrying the INVITED role; pending invite consumed."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "admin",
                              "owner-1")
        result = invitation_accept(fake, inv["token"], _U2)
        assert result == {"org_id": "team-1", "role": "admin"}

        mem = fake.tables["org_memberships"]
        assert len(mem) == 1
        assert mem[0]["user_id"] == _U2
        assert mem[0]["org_id"] == "team-1"
        assert mem[0]["role"] == "admin"  # invited role preserved (O/I/T)
        assert mem[0]["status"] == "active"
        assert mem[0]["invited_email"] == "bob@example.com"

        inv_row = fake.tables["invitations"][0]
        assert inv_row["status"] == "accepted"  # pending invite consumed
        assert inv_row["accepted_at"] is not None

    def test_accept_role_member_preserved(self, fake):
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_accept(fake, inv["token"], _U2)
        assert fake.tables["org_memberships"][0]["role"] == "member"

    def test_accept_unknown_token_rejected(self, fake):
        invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        with pytest.raises(InvitationError, match="Invalid or expired"):
            invitation_accept(fake, "not-the-token", _U2)

    def test_accept_expired_rejected(self, fake):
        """E2E-3: expiry enforced (expires_at <= now → rejected)."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()  # noqa: UP017
        fake.tables["invitations"][0]["expires_at"] = past
        with pytest.raises(InvitationError, match="expired"):
            invitation_accept(fake, inv["token"], _U2)
        assert fake.tables["org_memberships"] == []

    def test_accept_used_invite_rejected(self, fake):
        """E2E-3: a used invite cannot be re-accepted."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_accept(fake, inv["token"], _U2)
        with pytest.raises(InvitationError, match="accepted"):
            invitation_accept(fake, inv["token"], _U5)
        assert len(fake.tables["org_memberships"]) == 1  # no double join

    def test_accept_revoked_invite_rejected(self, fake):
        """E2E-3: a revoked invite cannot be accepted."""
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_rescind(fake, inv["id"], "team-1", _U3)
        with pytest.raises(InvitationError, match="revoked"):
            invitation_accept(fake, inv["token"], _U2)
        # no membership created for the invitee (owner-1's row is the actor)
        assert all(m["user_id"] != _U2
                   for m in fake.tables["org_memberships"])

    def test_accept_rejects_when_already_active_member(self, fake):
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        fake.seed("org_memberships", [{
            "user_id": _U2, "org_id": "team-1",
            "role": "member", "status": "active"}])
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2)
        assert ei.value.status == 409

    def test_accept_resurrects_removed_membership(self, fake):
        """A previously removed member re-joining is resurrected in place
        (registry MERGE semantics — uq_member_team would reject a second
        row)."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "admin",
                              "owner-1")
        fake.seed("org_memberships", [{
            "id": "mem-1", "user_id": _U2, "org_id": "team-1",
            "role": "member", "status": "removed"}])
        invitation_accept(fake, inv["token"], _U2)
        rows = fake.tables["org_memberships"]
        assert len(rows) == 1
        assert rows[0]["status"] == "active"
        assert rows[0]["role"] == "admin"  # invited role wins

    def test_accept_email_mismatch_403(self, fake):
        """Invitee must be the invitee's account (JWT email guard, #574)."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="mallory@example.com")
        assert ei.value.status == 403
        assert fake.tables["org_memberships"] == []

    def test_accept_email_guard_skipped_without_jwt_email(self, fake):
        """No email claim in the JWT → no guard (mirrors registry path)."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_accept(fake, inv["token"], _U2, user_email=None)
        assert len(fake.tables["org_memberships"]) == 1

    def test_accept_402_when_team_at_member_cap(self, fake):
        """Quota/tier gate parity with the registry accept path (code-review
        P2, PR #864): a free-tier team at its 1-user cap rejects with 402."""
        # free tier: max_users=1; the owner already occupies the slot
        for t in fake.tables["organizations"]:
            if t["id"] == "team-1":
                t.update({"tier": "free", "max_users": 1})
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2)
        assert ei.value.status == 402
        # #5208: the supabase lane answers the SAME structured payload the
        # registry lane does (the hosted layer forwards `e.detail`)
        detail = ei.value.detail
        assert detail["code"] == "quota_exceeded"
        assert detail["resource"] == "users"
        assert (detail["used"], detail["limit"]) == (1, 1)
        assert "Member limit reached" in detail["message"]
        # The TARGET org's seat cap cannot be lifted from the accepting user's
        # Billing page, so no Free billing nudge (#18102).
        assert "billing_url" not in detail
        # invite still pending — the gate fires BEFORE consumption
        assert fake.tables["invitations"][0]["status"] == "pending"

    def test_accept_compensates_invite_when_membership_write_fails(self, fake):
        """Burn-window fix (code-review P2, PR #864): if the membership write
        fails after the invite was consumed, the invite rolls back to pending
        so the invitee can retry."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        fake.seed("organizations", [{"id": "team-1", "name": "T", "tier": "free",
                              "max_users": 10, "graph_name": "team_team-1"}])
        # Fail the membership POST only (first failing call after accept)
        class _FlakyAfterAccept(FakeControlPlane):
            def __init__(self, base):
                self._base = base
                self._fail_next_membership = False

            def query(self, table, **kw):
                if table == "org_memberships" and kw.get("method") == "POST":
                    self._fail_next_membership = True
                    raise RuntimeError("simulated membership write failure")
                return self._base.query(table, **kw)

        flaky = _FlakyAfterAccept(fake)
        with pytest.raises(RuntimeError):
            invitation_accept(flaky, inv["token"], _U2)
        # compensating rollback: invite is pending again, not burned
        row = fake.tables["invitations"][0]
        assert row["status"] == "pending"
        assert row["accepted_at"] is None

    def test_rescind_loses_race_to_concurrent_accept_409(self, fake):
        """Race fix (code-review P2, PR #864): a rescind racing a concurrent
        accept must not flip a consumed invite to revoked — 409 instead."""
        self._owner(fake)
        fake.seed("organizations", [{"id": "team-1", "name": "T", "tier": "free",
                              "max_users": 10, "graph_name": "team_team-1"}])
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        # simulate: accept consumed the invite between rescind's read + PATCH
        class _AcceptMidRace(FakeControlPlane):
            def __init__(self, base):
                self._base = base

            def query(self, table, **kw):
                # on the rescind PATCH, consume first (the concurrent accept)
                if table == "invitations" and kw.get("method") == "PATCH" \
                        and kw.get("json_body", {}).get("status") == "revoked":
                    for r in self._base.tables["invitations"]:
                        if r["id"] == inv["id"]:
                            r["status"] = "accepted"
                return self._base.query(table, **kw)

        racer = _AcceptMidRace(fake)
        with pytest.raises(InvitationError) as ei:
            invitation_rescind(racer, inv["id"], "team-1", _U3)
        assert ei.value.status == 409
        assert fake.tables["invitations"][0]["status"] == "accepted"

    def test_mint_concurrent_duplicate_maps_to_409(self, fake):
        """Concurrent dedup (code-review P2, PR #864): when the partial
        unique index rejects the loser (PostgREST HTTP 409), mint surfaces
        InvitationError(409) — not a 500."""
        class _UniqueViolation(FakeControlPlane):
            def __init__(self, base):
                self._base = base

            def query(self, table, **kw):
                if table == "invitations" and kw.get("method") == "POST":
                    raise RuntimeError(
                        "Supabase control-plane query failed (invitations): "
                        "HTTP 409 (duplicate key value violates unique "
                        "constraint uq_invitations_team_email_pending)")
                return self._base.query(table, **kw)

        with pytest.raises(InvitationError) as ei:
            invitation_mint(_UniqueViolation(fake), "team-1",
                            "bob@example.com", "member", "owner-1")
        assert ei.value.status == 409

    # ── rescind ─────────────────────────────────────────────────────────

    def test_rescind_owner_admin_only(self, fake):
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        with pytest.raises(InvitationError) as ei:
            invitation_rescind(fake, inv["id"], "team-1", _U4)
        assert ei.value.status == 403
        assert fake.tables["invitations"][0]["status"] == "pending"

    def test_rescind_sets_revoked(self, fake):
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        result = invitation_rescind(fake, inv["id"], "team-1", _U3)
        assert result == {"revoked": True, "invitation_id": inv["id"]}
        assert fake.tables["invitations"][0]["status"] == "revoked"

    def test_rescind_idempotent_for_already_revoked(self, fake):
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_rescind(fake, inv["id"], "team-1", _U3)
        again = invitation_rescind(fake, inv["id"], "team-1", _U3)
        assert again["already"] is True

    def test_rescind_rejects_accepted_invite(self, fake):
        """A used invite cannot be rescinded — the membership already exists."""
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        invitation_accept(fake, inv["token"], _U2)
        with pytest.raises(InvitationError) as ei:
            invitation_rescind(fake, inv["id"], "team-1", _U3)
        assert ei.value.status == 409

    def test_rescind_unknown_or_other_team_404(self, fake):
        self._owner(fake)
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        # an owner of ANOTHER team cannot see this team's invite → 404
        # (role check passes for team-OTHER, but the id is not scoped there)
        self._owner(fake, org_id="team-OTHER")
        with pytest.raises(InvitationError) as ei:
            invitation_rescind(fake, inv["id"], "team-OTHER", _U3)
        assert ei.value.status == 404
        with pytest.raises(InvitationError) as ei:
            invitation_rescind(fake, "no-such-id", "team-1", _U3)
        assert ei.value.status == 404

    # ── list ────────────────────────────────────────────────────────────

    def test_pending_invitations_lists_only_pending(self, fake):
        inv = invitation_mint(fake, "team-1", "bob@example.com", "admin",
                              "u1")
        invitation_mint(fake, "team-1", "carol@example.com", "member", "u1")
        invitation_mint(fake, "team-2", "other@example.com", "member", "u1")
        used = invitation_mint(fake, "team-1", "dave@example.com", "member",
                               "u1")
        invitation_accept(fake, used["token"], _U2)
        rows = pending_invitations(fake, "team-1")
        assert [r["email"] for r in rows] == ["bob@example.com", "carol@example.com"]
        assert all(r["status"] == "pending" for r in rows)
        assert inv["id"] in [r["id"] for r in rows]

    # ── fail-closed ─────────────────────────────────────────────────────

    def test_invitation_seam_fail_closed_on_query_error(self):
        """P1-3: a control-plane error RAISES (RuntimeError) — mint/accept
        must never silently succeed or fall back to the registry."""
        cp = ErrorControlPlane()
        with pytest.raises(RuntimeError):
            invitation_mint(cp, "team-1", "bob@example.com", "member", "u1")
        with pytest.raises(RuntimeError):
            invitation_accept(cp, "some-token", _U2)
        with pytest.raises(RuntimeError):
            invitation_rescind(cp, "inv-1", "team-1", _U3)


# ── #8089: clock-expiry must stop blocking a re-invite ─────────────────────

class TestExpiredInvitationRemint:
    """#8089: an invitation that expires BY THE CLOCK must not hold the dedup.

    The 0008 partial unique index is ``(org_id, email) WHERE status='pending'``
    and a partial-index predicate must be IMMUTABLE, so ``expires_at > now()``
    can never be part of it. Nothing flipped a clock-expired row out of
    ``pending`` either (``invitation_expire`` is an admin action, this table had
    no sweep), so the row held its index entry forever and every re-mint for
    that address was a 409 — the #1890 defect in the registry lane, reached
    here by a mechanism no predicate edit can close.

    These are the O/I/T indicators: (1) a re-invite after ``expires_at`` passed
    mints (200, not 409) and (2) the stale row leaves ``pending``, so an
    unprompted sweep of the backlog reports/zeroes it.
    """

    def _mint_expired(self, fake, *, ahead: bool = False):
        """Mint an invite, then move its expiry into the past by the clock.

        The row is left ``status='pending'`` on purpose — that IS the defect
        state (no writer ever moved it to 'expired').
        """
        inv = invitation_mint(fake, "team-1", "bob@example.com", "admin",
                             "owner-1")
        delta = timedelta(days=1) if ahead else timedelta(minutes=1)
        fake.tables["invitations"][0]["expires_at"] = (
            datetime.now(UTC) + (delta if ahead else -delta)).isoformat()
        return inv

    def test_reinvite_after_clock_expiry_mints(self, fake):
        """Indicator 1: expired-by-the-clock → re-mint succeeds (was 409)."""
        first = self._mint_expired(fake)
        second = invitation_mint(fake, "team-1", "bob@example.com", "member",
                                 "owner-1")

        assert second["token"] and second["token"] != first["token"]
        assert second["status"] == "pending"
        rows = fake.tables["invitations"]
        assert len(rows) == 2
        # The stale row is MATERIALISED as terminal, not merely ignored: it
        # leaves 'pending' so the partial unique index no longer holds it.
        stale = next(r for r in rows if r["id"] == first["id"])
        assert stale["status"] == "expired"
        assert stale["expires_at"] < second["expires_at"]

    def test_live_pending_still_409s(self, fake):
        """The dedup must NOT weaken: an UNEXPIRED pending invite blocks."""
        self._mint_expired(fake, ahead=True)
        with pytest.raises(InvitationError) as ei:
            invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        assert ei.value.status == 409
        assert len(fake.tables["invitations"]) == 1
        assert fake.tables["invitations"][0]["status"] == "pending"

    def test_never_expiring_pending_still_409s(self, fake):
        """A NULL ``expires_at`` never expires — the flip must not touch it."""
        invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        fake.tables["invitations"][0]["expires_at"] = None
        with pytest.raises(InvitationError) as ei:
            invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        assert ei.value.status == 409
        assert fake.tables["invitations"][0]["status"] == "pending"

    def test_expiry_flip_is_scoped_to_the_minted_address(self, fake):
        """The mint-path flip is scoped: another org's stale row is untouched.

        A global sweep belongs to the scheduled caller, never to a request
        path — a request must not pay for the fleet's backlog.
        """
        other = invitation_mint(fake, "team-2", "bob@example.com", "member",
                                "u1")
        fake.tables["invitations"][0]["expires_at"] = (
            datetime.now(UTC) - timedelta(minutes=1)).isoformat()

        invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")

        other_row = next(r for r in fake.tables["invitations"]
                         if r["id"] == other["id"])
        assert other_row["status"] == "pending"

    def test_sweep_flips_the_terminal_state_backlog(self, fake):
        """Indicator 2: the backlog is zeroed by a sweep and the count reported.

        Nothing else in the lane ever wrote 'expired' for a clock expiry, so
        this count IS the operator-visible indicator.
        """
        stale = self._mint_expired(fake)
        live = invitation_mint(fake, "team-2", "carol@example.com", "member",
                               "u1")
        stale_expiry = fake.tables["invitations"][0]["expires_at"]

        swept = expire_stale_invitations(fake)

        assert swept == 1
        rows = {r["id"]: r for r in fake.tables["invitations"]}
        assert rows[stale["id"]]["status"] == "expired"
        assert rows[live["id"]]["status"] == "pending"
        # The expiry instant is the TRUTH of when it died — a clock expiry does
        # not rewrite it (only an admin expire-now stamps expires_at=now).
        assert rows[stale["id"]]["expires_at"] == stale_expiry

    def test_sweep_is_idempotent(self, fake):
        """Hourly cadence: a second run finds nothing (a real 0, not silence)."""
        self._mint_expired(fake)
        assert expire_stale_invitations(fake) == 1
        assert expire_stale_invitations(fake) == 0
        assert fake.tables["invitations"][0]["status"] == "expired"

    def test_sweep_leaves_terminal_and_null_expiry_rows_alone(self, fake):
        """Only PENDING rows are swept, and only those with a real deadline."""
        accepted = invitation_mint(fake, "team-1", "bob@example.com", "member",
                                   "u1")
        invitation_accept(fake, accepted["token"], _U2)
        forever = invitation_mint(fake, "team-1", "carol@example.com", "member",
                                 "u1")
        fake.tables["invitations"][-1]["expires_at"] = None

        assert expire_stale_invitations(fake) == 0
        by_id = {r["id"]: r for r in fake.tables["invitations"]}
        assert by_id[accepted["id"]]["status"] == "accepted"
        assert by_id[forever["id"]]["status"] == "pending"

    def test_sweep_honours_the_supplied_clock(self, fake):
        """``now`` is injectable, so the sweep is testable without waiting."""
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        cutoff = (datetime.now(UTC) + timedelta(days=30)).isoformat()
        assert expire_stale_invitations(fake, now=cutoff) == 1
        assert fake.tables["invitations"][0]["status"] == "expired"
        assert inv["status"] == "pending"  # the mint's own return is historical

    def test_a_materialised_expired_row_reads_as_expired_on_both_accept_paths(
            self, fake):
        """A row the SWEEP retired must still tell the invitee it expired.

        'expired' used to be reachable only via the admin expire-now action, so
        both accept paths lumped it into "Invitation is not pending" — a 400
        with nothing actionable in it. The sweep makes it the COMMON shape for
        a dead link, and the answer must not depend on WHICH mechanism retired
        the row: the derived-expiry branch and the materialised-status branch
        say the same thing.
        """
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member", "u1")
        # The sweep-won order (a background sweep landing before the accept).
        expire_stale_invitations(
            fake, now=(datetime.now(UTC) + timedelta(days=30)).isoformat())
        assert fake.tables["invitations"][0]["status"] == "expired"

        with pytest.raises(InvitationError, match="expired") as ei:
            invitation_accept(fake, inv["token"], _U2)
        assert ei.value.status == 400
        with pytest.raises(InvitationError, match="expired") as ei:
            invitation_accept_by_id(fake, inv["id"], _U2,
                                    user_email="bob@example.com")
        assert ei.value.status == 400
        assert fake.tables["org_memberships"] == []

    def test_rescind_of_a_materialised_expired_row_is_idempotent(self, fake):
        """The THIRD reader of this status must not 409 on a retired row.

        ``DELETE /v1/invites/{id}`` → ``invitation_rescind`` is the admin
        surface for exactly the rows the dashboard lists, and
        ``pending_invitations`` (``GET /v1/invites``) filters ``status`` with no
        expiry filter — so an admin can act on a row a sweep has just retired.
        Before #8089 nothing wrote 'expired' for a clock expiry, so the
        status-conditional PATCH matched and the call answered
        ``{"revoked": True}``; materialising the terminal state must not turn
        that same admin call (or a retried one) into a 409.
        """
        fake.seed("org_memberships", [{
            "user_id": _U3, "org_id": "team-1", "role": "owner",
            "status": "active",
        }])
        inv = invitation_mint(fake, "team-1", "bob@example.com", "member",
                              "owner-1")
        assert expire_stale_invitations(
            fake, now=(datetime.now(UTC) + timedelta(days=30)).isoformat()) == 1
        assert fake.tables["invitations"][0]["status"] == "expired"

        result = invitation_rescind(fake, inv["id"], "team-1", _U3)
        assert result == {"revoked": True, "already": True,
                          "invitation_id": inv["id"]}
        # Terminal means terminal: rescind answers, it does not re-classify —
        # the expiry instant stays the truth of when the invite died.
        assert fake.tables["invitations"][0]["status"] == "expired"
        # Idempotent on the retry too (the dashboard double-click case).
        assert invitation_rescind(fake, inv["id"], "team-1", _U3)["already"]
# ── Onboarding / email / GitHub connect (plan Task 6, issue #764) ─────────

class TestOnboardingState:
    """teams.onboarding_state (jsonb) read-patch via the seam (E2E-5)."""

    def _set_state(self, fake, state):
        fake.tables["organizations"][0]["onboarding_state"] = state

    def test_read_returns_merged_defaults_for_empty_state(self, fake):
        """A team row with empty onboarding_state reads as the full hosted
        default shape (registry auto-initialize parity).

        #1859 P3-4: asserted against the CANONICAL default itself
        (hosted_api._ONBOARDING_DEFAULT_STATE) — the previous hardcoded
        key list drifted as the default grew (#1725/#1726/#1727; now 27
        keys). The merge must return every canonical key with its default
        value for an empty stored state."""
        self._set_state(fake, {})
        state = org_onboarding_state(fake, "team-free-001")
        assert _ONBOARDING_DEFAULT_STATE.items() <= state.items(), (
            f"merged default missing canonical keys; got {sorted(state)}")

    def test_read_merges_partial_state_over_defaults(self, fake):
        self._set_state(fake, {"demo_created": True})
        state = org_onboarding_state(fake, "team-free-001")
        assert state["demo_created"] is True
        assert state["org_created"] is False  # default preserved

    def test_read_preserves_unknown_keys(self, fake):
        """Unknown stored keys are PRESERVED on the merge — registry parity
        (code-review P2, PR #861): dropping them would let a later write-back
        permanently erase keys the whitelist doesn't know (e.g.
        completed_at / github_index_job_id)."""
        self._set_state(fake, {"not_a_field": 1})
        state = org_onboarding_state(fake, "team-free-001")
        assert state["not_a_field"] == 1

    def test_read_missing_team_returns_none(self, fake):
        assert org_onboarding_state(fake, "no-such-team") is None

    def test_patch_round_trip_no_string_wrapping(self, fake):
        """PATCH stores the dict directly (jsonb — migration 0006), unlike
        the registry path's JSON-string wrapping."""
        self._set_state(fake, {})
        update_onboarding_state(fake, "team-free-001", {"demo_created": True})
        stored = fake.tables["organizations"][0]["onboarding_state"]
        assert isinstance(stored, dict)  # jsonb object, NOT a string
        assert stored == {"demo_created": True}
        # and the read back merges over defaults

    def test_email_read_patch_round_trip(self, fake):
        """E2E-5: team email read-patch from organizations (wired via the onboarding
        endpoints — #764 review P2: the email seam must not be dead code)."""
        fake.tables["organizations"][0]["email"] = None  # fixture has none set
        assert org_email(fake, "team-free-001") is None
        update_org_email(fake, "team-free-001", "owner@premise-labs.dev")
        assert org_email(fake, "team-free-001") == "owner@premise-labs.dev"
        # missing team → None (no exception)
        assert org_email(fake, "no-such-team") is None

    def test_fail_closed_on_error(self):
        with pytest.raises(RuntimeError):
            org_onboarding_state(ErrorControlPlane(), "team-free-001")
        with pytest.raises(RuntimeError):
            update_onboarding_state(ErrorControlPlane(), "team-free-001", {})


class TestTeamEmail:
    """teams.email read-patch via the seam (E2E-5)."""

    def test_read_and_patch_round_trip(self, fake):
        fake.tables["organizations"][0]["email"] = None
        assert org_email(fake, "team-free-001") is None
        update_org_email(fake, "team-free-001", "owner@example.com")
        assert org_email(fake, "team-free-001") == "owner@example.com"

    def test_read_missing_team_returns_none(self, fake):
        assert org_email(fake, "no-such-team") is None

    def test_fail_closed_on_error(self):
        with pytest.raises(RuntimeError):
            org_email(ErrorControlPlane(), "team-free-001")
        with pytest.raises(RuntimeError):
            update_org_email(ErrorControlPlane(), "team-free-001", "a@b.co")


class TestGithubCredentials:
    """github_token_enc/github_org via the service-role seam (E2E-5).

    github_token_enc is column-REVOKEd from anon/authenticated (0006) — the
    seam is the ONLY read/write path in Supabase mode."""

    def test_store_then_read_round_trip(self, fake):
        fake.tables["organizations"][0].update(
            {"github_token_enc": None, "github_org": None})
        store_github_credentials(
            fake, "team-free-001", token_enc="enc-blob", org="acme")
        got = github_credentials(fake, "team-free-001")
        assert got == {"github_token_enc": "enc-blob", "github_org": "acme"}

    def test_rotation_overwrites_in_place(self, fake):
        """Re-connecting PATCHes a fresh encrypted token over the old one —
        rotation is the reconnect itself (plan Task 6 'rotation documented')."""
        fake.tables["organizations"][0].update(
            {"github_token_enc": "old", "github_org": "acme"})
        store_github_credentials(
            fake, "team-free-001", token_enc="new", org="acme")
        assert github_credentials(fake, "team-free-001") == {
            "github_token_enc": "new", "github_org": "acme"}

    def test_missing_team_returns_none_creds(self, fake):
        assert github_credentials(fake, "no-such-team") == {
            "github_token_enc": None, "github_org": None}

    def test_fail_closed_on_error(self):
        with pytest.raises(RuntimeError):
            github_credentials(ErrorControlPlane(), "team-free-001")
        with pytest.raises(RuntimeError):
            store_github_credentials(ErrorControlPlane(), "team-free-001",
                                     token_enc="x", org="acme")

    def test_clear_then_read_round_trip(self, fake):
        """#4946: the disconnect path's local half is a real clear (both
        columns NULL), not merely a dashboard flag flip."""
        fake.tables["organizations"][0].update(
            {"github_token_enc": "enc-blob", "github_org": "acme"})
        clear_github_credentials(fake, "team-free-001")
        assert github_credentials(fake, "team-free-001") == {
            "github_token_enc": None, "github_org": None}

    def test_clear_missing_team_is_a_noop(self, fake):
        """Idempotent: a repeated disconnect (or a missing org row) must not
        raise — the endpoint calls this unconditionally."""
        clear_github_credentials(fake, "no-such-team")

    def test_clear_fail_closed_on_error(self):
        with pytest.raises(RuntimeError):
            clear_github_credentials(ErrorControlPlane(), "team-free-001")


# ── Real-client request encoding (#3686 review) ─────────────────────────────

class TestRealQueryParamEncoding:
    """#3686 review: ``query`` builds its query string in a dict keyed by
    COLUMN, so two conditions on the SAME column overwrote each other —
    ``created_at gt since`` was silently DROPPED when a ``created_at lt until``
    followed, and the analytics read lost its lower bound while still reporting
    a confident count. ``FakeControlPlane`` applies ``filters`` as a list, so no
    fake-based test could ever catch it; these assert the transmitted params."""

    @staticmethod
    def _capturing_cp():
        from tortoise.supabase_control import SupabaseControlPlane
        cp = SupabaseControlPlane(url="https://x.supabase.co", service_key="k")
        seen: dict = {}

        class _Resp:
            status_code = 200
            content = b"[]"

            def json(self):
                return []

        class _HTTP:
            def get(self, url, params=None, headers=None, **kw):
                seen["params"] = dict(params or {})
                seen["url"] = url
                return _Resp()

        cp._http = _HTTP()
        return cp, seen

    def test_two_conditions_on_one_column_both_survive(self):
        cp, seen = self._capturing_cp()
        cp.query("analytics_events",
                 filters=[("org_id", "eq", "o1"),
                          ("created_at", "gt", "2026-09-01T00:00:00+00:00"),
                          ("created_at", "lt", "2026-10-01T00:00:00+00:00")])
        p = seen["params"]
        assert p["org_id"] == "eq.o1", p
        # Collapsed into one AND group — neither bound is left as a bare key.
        assert "created_at" not in p, p
        assert p["and"] == (
            "(created_at.gt.2026-09-01T00:00:00+00:00,"
            "created_at.lt.2026-10-01T00:00:00+00:00)"), p

    def test_single_condition_columns_keep_the_flat_form(self):
        cp, seen = self._capturing_cp()
        cp.query("t", filters=[("a", "eq", 1), ("b", "neq", 2)])
        assert seen["params"]["a"] == "eq.1", seen["params"]
        assert seen["params"]["b"] == "neq.2", seen["params"]
        assert "and" not in seen["params"], seen["params"]

    def test_is_null_and_multi_column_groups_coexist(self):
        cp, seen = self._capturing_cp()
        cp.query("t", filters=[("a", "is", None),
                               ("c", "gt", 1), ("c", "lt", 9),
                               ("d", "eq", "z")])
        p = seen["params"]
        assert p["a"] == "is.null", p
        assert p["d"] == "eq.z", p
        assert p["and"] == "(c.gt.1,c.lt.9)", p

    def test_unsupported_op_still_raises(self):
        cp, _ = self._capturing_cp()
        with pytest.raises(ValueError):
            cp.query("t", filters=[("a", "wat", 1)])

    def test_reserved_chars_in_a_grouped_value_are_quoted(self):
        """A ``,`` or ``)`` inside a grouped value is PostgREST SYNTAX, not data:
        ``a.gt.x,y`` is two conditions and ``a.gt.x)`` closes the group. Values
        are quoted when they carry a reserved character (re-review P2)."""
        cp, seen = self._capturing_cp()
        cp.query("t", filters=[("a", "gt", "x,y"), ("a", "lt", "z)")])
        assert seen["params"]["and"] == '(a.gt."x,y",a.lt."z)")', seen["params"]

    def test_an_embedded_quote_is_escaped(self):
        cp, seen = self._capturing_cp()
        cp.query("t", filters=[("a", "eq", 'he said "hi"'), ("a", "neq", 1)])
        assert seen["params"]["and"] == '(a.eq."he said \\"hi\\"",a.neq.1)', seen["params"]

    def test_a_SINGLE_condition_on_and_is_refused(self):
        """Cycle 3 widened the guard from multi-condition-only to every count.
        Without this case the narrower form passes the suite (review cycle 4
        mutation-verified), because the multi-condition test is rejected by
        BOTH forms."""
        cp, _ = self._capturing_cp()
        with pytest.raises(ValueError, match="collides"):
            cp.query("t", filters=[("and", "eq", "x")])

    def test_a_grouped_column_named_and_is_refused(self):
        """``and`` is the logic-tree key itself; grouping onto it would silently
        drop the flat ``and=`` condition."""
        cp, _ = self._capturing_cp()
        with pytest.raises(ValueError, match="collides"):
            cp.query("t", filters=[("and", "gt", 1), ("and", "lt", 2)])

    def test_order_is_transmitted_verbatim(self):
        """#4037: the wire ``order`` param is exactly what the caller passed.
        `SupabaseAbuseStore`'s three sites are pinned to ``created_at.desc`` by
        ``tests/test_abuse.py::TestAbuseOrderParam``; this pins the seam's half
        — no translation, no ``-col`` → ``col.desc`` rewrite."""
        cp, seen = self._capturing_cp()
        cp.query("abuse_events", order="created_at.desc")
        assert seen["params"]["order"] == "created_at.desc", seen["params"]

    def test_legacy_dash_order_is_not_translated(self):
        """The seam is a deliberate pass-through: it does NOT rewrite the
        invalid ``-col`` dialect (that 400 is PostgREST's to give). Validation
        lives in the double + the wire-param tests, so a future "helpful"
        translation reds here."""
        cp, seen = self._capturing_cp()
        cp.query("abuse_events", order="-created_at")
        assert seen["params"]["order"] == "-created_at", seen["params"]


# ── Fake adapter semantics (query dialect parity) ───────────────────────────

class TestFakeControlPlane:
    def test_eq_neq_is_filters(self):
        cp = FakeControlPlane({"t": [
            {"a": 1, "b": None}, {"a": 2, "b": "x"}, {"a": 1, "b": "y"},
        ]})
        assert cp.query("t", filters=[("a", "eq", 1)]) == [
            {"a": 1, "b": None}, {"a": 1, "b": "y"}]
        assert cp.query("t", filters=[("a", "neq", 1)]) == [{"a": 2, "b": "x"}]
        assert cp.query("t", filters=[("b", "is", None)]) == [{"a": 1, "b": None}]
        assert cp.query("t", filters=[("a", "eq", 1)], select=["a"]) == [
            {"a": 1}, {"a": 1}]

    def test_neq_excludes_null_like_sql(self):
        """#4140: PostgREST `neq`/`<>` has SQL three-valued semantics — a
        NULL column is NOT `<> value` (it is NULL → excluded). The Pythonic
        `r.get(col) != value` would KEEP the NULL row, which is how a
        `created_via=neq.bootstrap` filter could silently over-exempt a
        legacy NULL durable key. Pinned directly so a revert of the
        NULL-excluding semantics reddens here."""
        cp = FakeControlPlane({"t": [
            {"a": 1, "b": None}, {"a": 2, "b": "x"},
        ]})
        # b == NULL never matches `b <> 'x'` (SQL: NULL <> 'x' is NULL)
        assert cp.query("t", filters=[("b", "neq", "x")]) == []
        assert cp.query("t", filters=[("a", "neq", 1)]) == [{"a": 2, "b": "x"}]
        # ...and `col <> NULL` matches NOTHING (SQL: every comparison is NULL)
        assert cp.query("t", filters=[("b", "neq", None)]) == []

    def test_gt_lt_filters_null_excluding(self):
        """#765 dialect: gt/lt mirror SQL NULL semantics — a NULL column
        never matches an ordered comparison."""
        cp = FakeControlPlane({"t": [
            {"a": 1, "b": None}, {"a": 2, "b": "x"}, {"a": 3, "b": "y"},
        ]})
        assert cp.query("t", filters=[("a", "gt", 1)]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]
        assert cp.query("t", filters=[("a", "lt", 3)]) == [
            {"a": 1, "b": None}, {"a": 2, "b": "x"}]
        # NULL b never matches gt/lt
        assert cp.query("t", filters=[("b", "gt", "a")]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]
        assert cp.query("t", filters=[("b", "lt", "z")]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]

    def test_gte_lte_filters_null_excluding(self):
        """`gte` matters: the activation scorecard's analytics leg reads its
        window with `gte since` / `lt until`, so the real client and this fake
        must agree on the operator. Before this test the fake RAISED
        ``unsupported filter op 'gte'`` — a trap for the next test that wires
        the two together (review cycle 6, F8)."""
        cp = FakeControlPlane({"t": [
            {"a": 1, "b": None}, {"a": 2, "b": "x"}, {"a": 3, "b": "y"},
        ]})
        # Boundary is INCLUSIVE for gte, EXCLUSIVE for lt.
        assert cp.query("t", filters=[("a", "gte", 2)]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]
        assert cp.query("t", filters=[("a", "gt", 2)]) == [{"a": 3, "b": "y"}]
        assert cp.query("t", filters=[("a", "lte", 2)]) == [
            {"a": 1, "b": None}, {"a": 2, "b": "x"}]
        # NULL never matches an ordered comparison.
        assert cp.query("t", filters=[("b", "gte", "a")]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]
        assert cp.query("t", filters=[("b", "lte", "z")]) == [
            {"a": 2, "b": "x"}, {"a": 3, "b": "y"}]
        # ...and the window the scorecard actually issues.
        rows = [{"c": "2026-09-15T00:00:00+00:00"},
                {"c": "2026-09-16T00:00:00+00:00"},
                {"c": "2026-09-17T00:00:00+00:00"}]
        cp2 = FakeControlPlane({"e": rows})
        assert cp2.query("e", filters=[
            ("c", "gte", "2026-09-16T00:00:00+00:00"),
            ("c", "lt", "2026-09-17T00:00:00+00:00")]) == [
            {"c": "2026-09-16T00:00:00+00:00"}]

    def test_matches_helper_agrees_with_the_get_path(self):
        """`_matches` (the PATCH/DELETE path) must mirror the GET semantics.

        This test used to be named for an agreement it never checked: it issued
        no GET at all. It now runs the SAME filter set through both paths, over
        a fixture that includes a NULL-valued row, and asserts the two select
        the same rows — which is the property the name claims (review cycle 7,
        P3-1/P3-2). The NULL row matters: `gte` over NULL must be "no match"
        (SQL semantics), not a TypeError.
        """
        rows = [
            {"c": "2026-09-15T00:00:00+00:00", "n": 1},
            {"c": "2026-09-16T00:00:00+00:00", "n": 2},
            {"c": "2026-09-17T00:00:00+00:00", "n": 3},
            {"c": None, "n": 4},
        ]
        window = [("c", "gte", "2026-09-16T00:00:00+00:00"),
                  ("c", "lt", "2026-09-17T00:00:00+00:00")]

        get_cp = FakeControlPlane({"e": [dict(r) for r in rows]})
        got_get = get_cp.query("e", filters=window)

        patch_cp = FakeControlPlane({"e": [dict(r) for r in rows]})
        patch_cp.query("e", method="PATCH", json_body={"seen": True},
                       filters=window)
        got_patch = [r for r in patch_cp.tables["e"] if r.get("seen")]

        assert got_get == [{"c": "2026-09-16T00:00:00+00:00", "n": 2}], got_get
        # The two paths must AGREE — this is the assertion the name promised.
        assert [r["n"] for r in got_get] == [r["n"] for r in got_patch], (
            got_get, got_patch)
        # ...and neither may match the NULL row (SQL: NULL never compares).
        assert 4 not in [r["n"] for r in got_get], got_get
        assert 4 not in [r["n"] for r in got_patch], got_patch

    def test_matches_gte_excludes_a_null_row(self):
        """Isolated so the NULL rule on the PATCH/DELETE path is pinned on its
        own: removing it raised TypeError instead of excluding the row, and the
        whole `TestFakeControlPlane` class still passed (review cycle 7, P3-1)."""
        cp = FakeControlPlane({"e": [{"c": None, "n": 1},
                                     {"c": "2026-09-16T00:00:00+00:00", "n": 2}]})
        cp.query("e", method="PATCH", json_body={"seen": True},
                 filters=[("c", "gte", "2026-09-16T00:00:00+00:00")])
        marked = [r["n"] for r in cp.tables["e"] if r.get("seen")]
        assert marked == [2], cp.tables["e"]

    def test_patch_and_post(self):
        cp = FakeControlPlane({"t": [{"id": "k1", "x": None}]})
        assert cp.query("t", method="PATCH", filters=[("id", "eq", "k1")],
                        json_body={"x": 1}) == []
        assert cp.tables["t"][0]["x"] == 1
        row = cp.query("t", method="POST", json_body={"id": "k2"})
        assert row == [{"id": "k2"}]
        assert len(cp.tables["t"]) == 2

    def test_rpc_records_calls(self):
        cp = FakeControlPlane()
        cp.rpc("some_fn", {"a": 1})
        assert cp.rpc_calls == [("some_fn", {"a": 1})]


# ── Task 8 seam helpers (#765 writer/reader inventory) ───────────────────────

class TestTask8Helpers:
    """The migrated writers/readers' seam helpers (plan Task 8)."""

    def test_provision_team_via_rpc(self, fake):
        """provision_team() routes through the RPC and lands teams +
        membership + api_keys rows (fake mirrors the 0010 SQL)."""
        from tortoise.auth import lookup_hash
        key = "tt_provision_test_key_0000000000001"
        provision_org(fake, **{
            "p_user_id": None, "p_identity": "anon-abc123",
            "p_org_id": "team-new-1", "p_org_name": "agent-new",
            "p_api_key": key, "p_key_hash": "salt:hash",
            "p_lookup_hash": lookup_hash(key),
            "p_graph_name": "team_team-new-1",
            "p_tier": "free", "p_max_users": 1, "p_max_graphs": 1,
            "p_ops_allowance": 10000, "p_graph_size_cap": 10000,
        })
        # Index pin, deliberately (#8920): this test drives
        # `provision_org(fake, ...)` DIRECTLY — no `TestClient`, therefore no
        # lifespan and no boot sweep — so no background RPC can precede the
        # provision call and index 0 is the request's own by construction.
        assert fake.rpc_calls[0][0] == "provision_team"
        assert any(t["id"] == "team-new-1" for t in fake.tables["organizations"])
        mem = [m for m in fake.tables["org_memberships"]
               if m["org_id"] == "team-new-1"]
        assert len(mem) == 1
        assert mem[0]["user_id"] is None
        assert mem[0]["identity"] == "anon-abc123"
        assert mem[0]["role"] == "owner" and mem[0]["status"] == "active"
        keys = [k for k in fake.tables["api_keys"]
                if k["org_id"] == "team-new-1"]
        assert len(keys) == 1
        assert keys[0]["lookup_hash"] == lookup_hash(key)
        assert keys[0]["created_via"] == "provisioned"
        assert keys[0]["id"] == f"key_team-new-1_{lookup_hash(key)[:12]}"

    def test_provision_team_idempotent(self, fake):
        """Re-invocation is an idempotent upsert (0010 ON CONFLICT) — no
        duplicate rows, key material refreshed."""
        from tortoise.auth import lookup_hash
        key = "tt_provision_test_key_0000000000002"
        params = {
            "p_user_id": None, "p_identity": "anon-abc123",
            "p_org_id": "team-new-2", "p_org_name": "agent-new",
            "p_api_key": key, "p_key_hash": "salt:hash",
            "p_lookup_hash": lookup_hash(key),
            "p_graph_name": "team_team-new-2", "p_tier": "free",
            "p_max_users": 1, "p_max_graphs": 1,
            "p_ops_allowance": 10000, "p_graph_size_cap": 10000,
        }
        provision_org(fake, **params)
        key2 = "tt_provision_test_key_0000000000003"
        params["p_api_key"] = key2
        params["p_lookup_hash"] = lookup_hash(key2)
        params["p_key_hash"] = "salt2:hash"
        provision_org(fake, **params)
        assert len([t for t in fake.tables["organizations"]
                    if t["id"] == "team-new-2"]) == 1
        assert len([m for m in fake.tables["org_memberships"]
                    if m["org_id"] == "team-new-2"]) == 1
        # rotated key lands as a SECOND api_keys row (multi-key valid; free
        # tier caps at 2) — matching 0010's ON CONFLICT (lookup_hash)
        assert len([k for k in fake.tables["api_keys"]
                    if k["org_id"] == "team-new-2"]) == 2

    def test_provision_team_fail_closed_on_rpc_error(self):
        with pytest.raises(RuntimeError):
            provision_org(ErrorControlPlane(), p_org_id="t")

    def test_team_by_email_and_name(self, fake):
        fake.seed("organizations", [{"id": "t1", "name": "acme",
                              "email": "a@example.com"}])
        assert org_by_email(fake, "a@example.com") == {"id": "t1"}
        assert org_by_email(fake, "nope@example.com") is None
        assert org_by_name(fake, "acme") == {"id": "t1"}
        assert org_by_name(fake, "other") is None

    def test_team_api_keys_all_rows_newest_first(self, fake):
        fake.seed("api_keys", [
            _key_row(id="k1", created_at="2026-07-01T00:00:00Z"),
            _key_row(id="k2", created_at="2026-08-01T00:00:00Z"),
            _key_row(id="k3", created_at="2026-08-02T00:00:00Z",
                     revoked_at="2026-08-03T00:00:00Z"),
            _key_row(id="k4", org_id="team-other"),
        ])
        rows = org_api_keys(fake, "team-free-001")
        assert [r["id"] for r in rows] == ["k3", "k2", "k1"]
        assert rows[0]["revoked_at"] == "2026-08-03T00:00:00Z"  # revoked shown
        assert {"id", "key_prefix", "created_at", "last_used_at",
                "revoked_at"} <= set(rows[0])

    def test_team_api_keys_selects_created_via_expires_at(self, fake):
        fake.seed("api_keys", [_key_row(id="k1", created_via="bootstrap",
                                        expires_at="2026-08-02T00:00:00Z")])
        rows = org_api_keys(fake, "team-free-001")
        assert rows[0]["created_via"] == "bootstrap"
        assert rows[0]["expires_at"] == "2026-08-02T00:00:00Z"

    def test_team_api_keys_missing_created_via_fails_closed(self, fake):
        fake.missing_columns = {"api_keys": {"expires_at"}}
        fake.seed("api_keys", [_key_row()])
        with pytest.raises(RuntimeError):
            org_api_keys(fake, "team-free-001")

    def test_api_key_by_id(self, fake):
        fake.seed("api_keys", [_key_row()])
        row = api_key_by_id(fake, "key-001")
        # #1148: api_key_by_id now returns created_via + enabled for the
        # key-toggle guard (bootstrap keys can't be toggled).
        assert row["org_id"] == "team-free-001"
        assert row["revoked_at"] is None
        assert row["created_via"] == "bootstrap"
        assert row["enabled"] is None
        assert api_key_by_id(fake, "missing") is None

    def test_membership_count_since(self, fake):
        """Rate-limit counts: gt cutoff + anchor match, NULL-anchored rows
        excluded."""
        recent = "2026-08-01T00:00:00Z"
        fake.seed("org_memberships", [
            {"id": "m1", "user_id": _U1, "identity": None,
             "created_at": "2026-08-02T00:00:00Z"},
            {"id": "m2", "user_id": _U1, "identity": None,
             "created_at": "2026-07-01T00:00:00Z"},  # old — excluded
            {"id": "m3", "user_id": None, "identity": "anon-x",
             "created_at": "2026-08-03T00:00:00Z"},
            {"id": "m4", "user_id": _U1, "identity": None,
             "created_at": None},  # NULL — excluded (SQL semantics)
        ])
        assert membership_count_since(
            fake, cutoff=recent, user_id=_U1) == 1
        assert membership_count_since(
            fake, cutoff=recent, identity="anon-x") == 1
        assert membership_count_since(
            fake, cutoff=recent, identity="anon-other") == 0

    def test_team_members_active_and_invited_with_identity(self, fake):
        fake.seed("org_memberships", [
            {"id": "m1", "user_id": _U1, "org_id": "team-free-001",
             "identity": None, "role": "owner", "status": "active",
             "invited_email": None},
            {"id": "m2", "user_id": None, "org_id": "team-free-001",
             "identity": "anon-abc", "role": "member", "status": "active",
             "invited_email": None},
            {"id": "m3", "user_id": _U2, "org_id": "team-free-001",
             "identity": None, "role": "member", "status": "invited",
             "invited_email": "bob@example.com"},
            {"id": "m4", "user_id": _U3, "org_id": "team-free-001",
             "identity": None, "role": "member", "status": "removed",
             "invited_email": None},
            {"id": "m5", "user_id": _U4, "org_id": "team-other",
             "identity": None, "role": "member", "status": "active",
             "invited_email": None},
        ])
        rows = org_members(fake, "team-free-001")
        assert len(rows) == 3  # removed + other-team excluded
        # identity rows surface their anon anchor as user_id (round-trip)
        by_id = {r["user_id"]: r for r in rows}
        assert by_id["anon-abc"]["role"] == "member"
        assert by_id[_U2]["email"] == "bob@example.com"

    def test_membership_role_and_set_membership(self, fake):
        # #1719 split (codebase-review cycle-2 P1): the user_id fixture is a
        # REAL UUID (a "u1" literal in the uuid column is prod-impossible —
        # would 22P02 on INSERT); identity anchors stay non-UUID so the
        # identity path stays exercised.
        user_uuid = str(uuid.uuid4())
        fake.seed("org_memberships", [
            {"id": "m1", "user_id": user_uuid, "org_id": "team-free-001",
             "identity": None, "role": "owner", "status": "active",
             "invited_email": None},
            {"id": "m2", "user_id": None, "org_id": "team-free-001",
             "identity": "anon-abc", "role": "member", "status": "active",
             "invited_email": None},
        ])
        assert membership_role(fake, "team-free-001", user_uuid) == "owner"
        # identity rows match by their anchor (the #1719 shape-branch must
        # query identity-only for non-UUID values — never the uuid filter)
        assert membership_role(fake, "team-free-001", "anon-abc") == "member"
        assert membership_role(fake, "team-free-001", "ghost") is None
        set_membership(fake, "team-free-001", "anon-abc", status="removed")
        assert fake.tables["org_memberships"][1]["status"] == "removed"
        set_membership(fake, "team-free-001", user_uuid, role="admin")
        assert fake.tables["org_memberships"][0]["role"] == "admin"

    def test_expired_bootstrap_keys(self, fake):
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()  # noqa: UP017
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()  # noqa: UP017
        fake.seed("api_keys", [
            _key_row(id="e1", created_via="bootstrap", expires_at=past),
            _key_row(id="e2", created_via="bootstrap", expires_at=past,
                     revoked_at="2026-01-01T00:00:00Z"),  # already revoked
            _key_row(id="e3", created_via="recovery", expires_at=past),
            _key_row(id="e4", created_via="bootstrap", expires_at=None),
            _key_row(id="e5", created_via="bootstrap", expires_at=future),
        ])
        got = expired_bootstrap_keys(fake, datetime.now(timezone.utc).isoformat())  # noqa: UP017
        assert [r["id"] for r in got] == ["e1"]

    def test_graph_metadata_derives_default(self, fake):
        """C1 (#2110): the seam emits the registry-shaped row
        {graph_id, org_id, name, kind, namespace, status} — default derived
        from organizations.graph_name (no row needed), status active.

        The key SET is the shape this asserts (a registry row, one dict per
        graph), never a frozen length: #15816's per-graph `auto_inject`
        override is additive to it and `None` here because this fake derives
        the default graph from `organizations.graph_name` and no
        `kind='default'` graphs row exists to carry an override."""
        fake.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        assert graph_metadata(fake, "team-free-001") == [{
            "graph_id": "default", "org_id": "team-free-001",
            "name": "default", "kind": "default",
            "namespace": "team_team-free-001", "status": "active",
            "recording": None,
            # #10025: additive — the default graph's STABLE row id, None when
            # no `kind='default'` row exists yet (`graph_id` keeps the
            # historical sentinel every existing consumer compares against).
            "stable_id": None,
            # #15816: additive — the per-graph inject override; None = inherit
            # the org ceiling (which is what a derived default graph means).
            "auto_inject": None}]  # recording key present both modes (#2110)
        assert graph_metadata(fake, "no-such-team") == []
        assert graph_metadata(fake, "team-free-001")[0]["graph_id"] == "default"

    def test_graph_count_supabase_branch(self, fake, monkeypatch):
        """C1 (#2110): the quota count source in Supabase mode =
        1 (default, derived) + count(custom active). Deleted excluded;
        missing graphs table (pre-C1 drift) degrades to default-only."""
        from tortoise.sdk import TortoiseSDK
        sdk = TortoiseSDK(db_path="unused")
        # Force the Supabase branch (_graph_count routes via
        # is_supabase_enabled + get_control_plane).
        monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
        monkeypatch.setattr(
            "tortoise.supabase_control.get_control_plane", lambda: fake)
        fake.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        # default only → 1
        assert sdk._graph_count("team-free-001") == 1
        # default + 1 active custom; deleted excluded → 2
        fake.seed("graphs", [{
            "id": "g_abc123def4567890", "org_id": "team-free-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-free-001_g_g_abc123def4567890",
            "status": "active",
        }, {
            "id": "g_deleted0000000", "org_id": "team-free-001",
            "name": "old", "kind": "custom",
            "namespace": "team_team-free-001_g_g_deleted0000000",
            "status": "deleted",
        }])
        assert sdk._graph_count("team-free-001") == 2
        # drift: missing graphs table → default-only (count 1), no raise
        fake2 = FakeControlPlane({"organizations": [dict(FREE_TEAM)]})
        fake2.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        monkeypatch.setattr(
            "tortoise.supabase_control.get_control_plane", lambda: fake2)
        assert sdk._graph_count("team-free-001") == 1

    def test_graph_metadata_lists_custom_graphs_from_table(self, fake):
        """C1 (#2110): custom graphs table rows (active) ride the seam after
        the default — deleted rows excluded, missing table degrades to
        default-only (D3 drift-safe)."""
        fake.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        fake.seed("graphs", [{
            "id": "g_abc123def4567890", "org_id": "team-free-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-free-001_g_g_abc123def4567890",
            "status": "active",
        }, {
            "id": "g_deleted0000000", "org_id": "team-free-001",
            "name": "old", "kind": "custom",
            "namespace": "team_team-free-001_g_g_deleted0000000",
            "status": "deleted",
        }])
        got = graph_metadata(fake, "team-free-001")
        assert [g["graph_id"] for g in got] == [
            "default", "g_abc123def4567890"]
        assert got[1]["status"] == "active"
        # drift: missing graphs table (pre-C1 schema) → default-only, no raise
        fake2 = FakeControlPlane({"organizations": [dict(FREE_TEAM)]})
        fake2.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        assert graph_metadata(fake2, "team-free-001")[0]["graph_id"] == "default"

    def test_graph_metadata_foreign_team_sees_own_rows_only(self, fake):
        """C1 (#2110): another team's graphs don't leak into the list."""
        fake.tables["organizations"][0]["graph_name"] = "team_team-free-001"
        fake.seed("graphs", [{
            "id": "g_otherteam0001", "org_id": "team-other-000",
            "name": "theirs", "kind": "custom",
            "namespace": "team_team-other-000_g_g_otherteam0001",
            "status": "active",
        }])
        got = graph_metadata(fake, "team-free-001")
        assert [g["graph_id"] for g in got] == ["default"]

    def test_seam_helpers_fail_closed(self):
        cp = ErrorControlPlane()
        for fn in (org_api_keys, api_key_by_id, org_members,
                   expired_bootstrap_keys, graph_metadata):
            with pytest.raises(RuntimeError):
                fn(cp, "team-x")
        with pytest.raises(RuntimeError):
            org_by_email(cp, "a@b.co")
        with pytest.raises(RuntimeError):
            org_by_name(cp, "acme")
        with pytest.raises(RuntimeError):
            membership_count_since(cp, cutoff="2026-01-01", user_id=_U1)
        with pytest.raises(RuntimeError):
            membership_role(cp, "team-x", _U1)
        with pytest.raises(RuntimeError):
            set_membership(cp, "team-x", _U1, status="removed")


# ── Constructor sanity ──────────────────────────────────────────────────────

class TestClientConstruction:
    def test_requires_config(self, monkeypatch):
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
        monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
        from tortoise.supabase_control import SupabaseControlPlane
        with pytest.raises(RuntimeError):
            SupabaseControlPlane()

    def test_get_control_plane_singleton(self, monkeypatch):
        monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc")
        cp = get_control_plane()
        assert cp is get_control_plane()

    def test_real_client_survives_multiple_queries(self):
        """The REAL httpx client must serve 2+ queries on one instance — the
        persistent-client regression (re-review P0, PR #851): `with client:`
        on an externally-constructed httpx.Client CLOSES it on exit, so the
        second resolve_api_key query raised "Cannot reopen a client" and
        every auth resolution died. The FakeControlPlane cannot catch this
        class of bug, so this test drives a local HTTP server with the real
        client."""
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        calls = {"n": 0}

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls["n"] += 1
                body = json.dumps([{"id": "team-1"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):  # silence
                pass

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            from tortoise.supabase_control import SupabaseControlPlane
            cp = SupabaseControlPlane(
                url=f"http://127.0.0.1:{server.server_port}",
                service_key="svc",
            )
            # resolve_api_key makes 2-3 queries per auth — the second one
            # must not fail on a persistent client.
            r1 = cp.query("organizations", select=["id"], filters=[("id", "eq", "team-1")])
            r2 = cp.query("organizations", select=["id"], filters=[("id", "eq", "team-1")])
            assert r1 == [{"id": "team-1"}] and r2 == [{"id": "team-1"}]
            assert calls["n"] == 2
        finally:
            server.shutdown()
            server.server_close()

    def test_real_client_rpc_persistent_and_fail_closed(self):
        """#765: rpc() uses the SAME persistent httpx client (no `with
        client:` close hazard) and fails closed on non-2xx (RuntimeError,
        never a silent pass)."""
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        calls = {"n": 0}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                calls["n"] += 1
                if self.path.startswith("/rest/v1/rpc/provision_team"):
                    body = b""
                    self.send_response(204)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = json.dumps({"message": "boom"}).encode()
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *a):  # silence
                pass

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            from tortoise.supabase_control import SupabaseControlPlane
            cp = SupabaseControlPlane(
                url=f"http://127.0.0.1:{server.server_port}",
                service_key="svc",
            )
            # two RPC calls on one persistent client (the #851 regression
            # class: `with client:` would close it after the first call)
            assert cp.rpc("provision_team", {"a": 1}) is None
            assert cp.rpc("provision_team", {"a": 2}) is None
            assert calls["n"] == 2
            # fail-closed: non-2xx raises RuntimeError with the PostgREST
            # error body's message embedded (review P1 — the seam used to
            # discard the body, which killed every caller-side code mapping
            # like _RECOVER_ERROR_CODES / _CLAIM_ERROR_CODES).
            with pytest.raises(RuntimeError, match="HTTP 500: boom"):
                cp.rpc("no_such_fn")
            # and the client still works after the failure
            assert cp.rpc("provision_team", {"a": 3}) is None
        finally:
            server.shutdown()
            server.server_close()


class TestPerRequestTimeout:
    """#2850/#2988: ``query(timeout=...)`` must reach the outgoing httpx call.

    The health probe passes an explicit composed ``httpx.Timeout`` because the
    client-level timeout is applied PER PHASE (connect/read/write/pool), not as
    a total deadline. Without this coverage, deleting the forwarding from any
    call site left the whole suite green while the client silently kept its
    per-phase default — the exact regression the plumbing exists to prevent.
    """

    @staticmethod
    def _plane():
        from tortoise.supabase_control import SupabaseControlPlane

        plane = SupabaseControlPlane(url="https://proj.supabase.co",
                                     service_key="svc")
        calls: list[dict] = []

        class _Resp:
            status_code = 200
            content = b"[]"

            @staticmethod
            def json():
                return []

        class _StubHttp:
            def __getattr__(self, method):
                def _call(url, **kwargs):
                    calls.append({"method": method, "url": url,
                                  "kwargs": kwargs})
                    return _Resp()
                return _call

        plane._http = _StubHttp()
        return plane, calls

    def test_supplied_timeout_is_forwarded_to_the_request(self):
        import httpx

        plane, calls = self._plane()
        composed = httpx.Timeout(connect=1.0, read=2.0, write=3.0, pool=4.0)
        plane.query("organizations", select=["id"], timeout=composed)
        assert calls and calls[-1]["kwargs"].get("timeout") is composed, (
            "the per-request timeout was not forwarded — the client silently "
            "kept its per-phase default (the regression this seam prevents)"
        )

    def test_supplied_timeout_is_forwarded_for_every_method(self):
        import httpx

        plane, calls = self._plane()
        composed = httpx.Timeout(1.0)
        for method in ("GET", "PATCH", "POST", "DELETE"):
            plane.query("organizations", method=method, json_body={}, timeout=composed)
        assert len(calls) == 4
        assert all(c["kwargs"].get("timeout") is composed for c in calls), (
            f"not every method forwarded the timeout: {calls}"
        )

    def test_none_timeout_is_not_forwarded(self):
        """``httpx`` reads ``timeout=None`` as "disable timeouts", so the
        default (and an explicit ``None``) must OMIT the kwarg entirely — the
        code comment says that is deliberate; this pins it."""
        plane, calls = self._plane()
        plane.query("organizations", select=["id"])
        assert "timeout" not in calls[-1]["kwargs"]
        plane.query("organizations", select=["id"], timeout=None)
        assert "timeout" not in calls[-1]["kwargs"]


# ── Metering (post-#669 flip — PR #911) ─────────────────────────────────────

class TestMeteringSeam:
    """metering_records read/increment via the seam (the registry path is
    deleted post-flip; these cover the Supabase branches the reviewer noted
    had zero direct tests).

    #3825: the ledger key is the WINDOW START (``period_start``), a
    ``timestamptz`` — not a ``'YYYY-MM'`` month label. The literals below are
    ISO-8601 UTC instants, exactly the shape ``metering._current_period``
    hands the seam.
    """

    #: ``[start, end)`` for the window these tests write to.
    W1 = ("2026-08-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00")

    def test_metering_get_absent_is_zero(self):
        from tortoise.supabase_control import metering_get  # noqa: I001
        from tests.fake_control_plane import FakeControlPlane

        fake = FakeControlPlane({"metering_records": []})
        assert metering_get(fake, "team-1", self.W1[0]) == 0

    def test_metering_increment_creates_and_reads_back(self):
        from tortoise.supabase_control import metering_get, metering_increment  # noqa: I001
        from tests.fake_control_plane import FakeControlPlane

        start, end = self.W1
        fake = FakeControlPlane({"metering_records": []})
        n = metering_increment(fake, "team-1", start, end, 3)
        assert n == 3
        assert metering_get(fake, "team-1", start) == 3
        # increment again → 5
        assert metering_increment(fake, "team-1", start, end, 2) == 5
        # a different WINDOW is isolated — the key is the window start, not the
        # month label
        assert metering_get(fake, "team-1", "2026-07-01T00:00:00+00:00") == 0

    def test_metering_rpc_called_with_args(self):
        """The atomic increment goes through the RPC path (not GET-PATCH)."""
        from tortoise.supabase_control import metering_increment  # noqa: I001
        from tests.fake_control_plane import FakeControlPlane

        class _Spy(FakeControlPlane):
            def __init__(self):
                super().__init__({"metering_records": []})
                self.rpc_calls = []

            def rpc(self, fn, body):
                self.rpc_calls.append((fn, body))
                # emulate the SQL function: upsert + increment on the WINDOW
                # START (#3825), the real PK
                rows = self.tables["metering_records"]
                row = next((r for r in rows
                            if r["org_id"] == body["p_org_id"]
                            and r.get("period_start")
                            == body["p_period_start"]), None)
                if row:
                    row["write_ops"] += body["p_n"]
                else:
                    rows.append({"org_id": body["p_org_id"],
                                 "period_start": body["p_period_start"],
                                 "period_end": body["p_period_end"],
                                 "write_ops": body["p_n"]})
                return None  # PostgREST minimal — no echo

        spy = _Spy()
        start, end = self.W1
        assert metering_increment(spy, "team-1", start, end, 2) == 2
        assert metering_increment(spy, "team-1", start, end, 4) == 6
        # #953: the RPC body carries p_nodes_written (epic #909 W-4 commit
        # cost driver; default 0 on plain increments). #3825: the month label
        # is replaced by the half-open WINDOW.
        assert spy.rpc_calls == [
            ("metering_increment", {"p_org_id": "team-1",
                                    "p_period_start": start,
                                    "p_period_end": end, "p_n": 2,
                                    "p_nodes_written": 0}),
            ("metering_increment", {"p_org_id": "team-1",
                                    "p_period_start": start,
                                    "p_period_end": end, "p_n": 4,
                                    "p_nodes_written": 0}),
        ]

    def test_metering_increment_passes_nodes_written(self):
        """#953: a non-zero nodes_written flows through to the RPC body."""
        from tortoise.supabase_control import metering_increment  # noqa: I001
        from tests.fake_control_plane import FakeControlPlane

        class _Spy(FakeControlPlane):
            def __init__(self):
                super().__init__({"metering_records": []})
                self.rpc_calls = []

            def rpc(self, fn, body):
                self.rpc_calls.append((fn, body))
                return None

        spy = _Spy()
        start, end = self.W1
        metering_increment(spy, "team-1", start, end, 3, nodes_written=5)
        assert spy.rpc_calls == [
            ("metering_increment", {"p_org_id": "team-1",
                                    "p_period_start": start,
                                    "p_period_end": end, "p_n": 3,
                                    "p_nodes_written": 5}),
        ]

    def test_metering_increment_readback_failure_returns_delta(self):
        """#925: the atomic RPC committed but the read-back fails (network
        blip) → return the known delta instead of raising. The stored
        counter is correct server-side; only the current total is unknown.
        A raising read-back would make record_write_ops return None and a
        caller retry would double-count."""
        from tortoise.supabase_control import metering_increment  # noqa: I001
        from tests.fake_control_plane import FakeControlPlane

        class _ReadbackFails(FakeControlPlane):
            """rpc() succeeds (SQL increment emulated); the subsequent
            metering_records read-back query raises."""

            def __init__(self):
                super().__init__({"metering_records": []})
                self.fail_readback = False

            def rpc(self, fn, body):
                result = super().rpc(fn, body)
                self.fail_readback = True
                return result

            def query(self, table, *args, **kwargs):
                if self.fail_readback:
                    raise RuntimeError("read-back failed (simulated blip)")
                return super().query(table, *args, **kwargs)

        fake = _ReadbackFails()
        n = metering_increment(fake, "team-1", self.W1[0], self.W1[1], 3)
        assert n == 3
        # the atomic increment really did land server-side
        assert fake.tables["metering_records"][0]["write_ops"] == 3

    def test_metering_increment_rpc_failure_still_raises(self):
        """#925: the RPC call itself is NOT best-effort — if the atomic
        write genuinely failed, metering_increment raises (record_write_ops
        turns that into a logged None; nobody retries a failed write)."""
        import pytest  # noqa: I001
        from tortoise.supabase_control import metering_increment
        from tests.fake_control_plane import ErrorControlPlane

        with pytest.raises(RuntimeError):
            metering_increment(ErrorControlPlane(), "team-1", self.W1[0],
                               self.W1[1], 1)


# ── resolve_org_limits Supabase mode (PR #911 review P2) ───────────────────

class TestResolveTeamLimitsSupabase:
    def test_supabase_mode_never_touches_registry(self, monkeypatch):
        """resolve_org_limits reads the teams row via the seam in Supabase
        mode; a registry-namespaced SDK must NOT be constructed."""
        import tortoise.quota as q
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_key")
        import tortoise.supabase_control as sc
        fake = FakeControlPlane({"organizations": [{"id": "team-1", "tier": "free",
                                             "max_users": 1, "max_graphs": 1,
                                             "graph_size_cap": 10000,
                                             "ops_allowance": 1000}]})
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)

        class _Boom:
            def _get_registry(self):
                raise AssertionError("registry touched in Supabase mode")

        monkeypatch.setattr(q, "_make_sdk", lambda **kw: _Boom())
        limits = q.resolve_org_limits("team-1")
        assert limits["org_id"] == "team-1"
        assert limits["tier"] == "free"
        assert limits["max_users"] == 1
        assert limits["max_points"] == 10000
        # #4010: the Supabase branch must carry EVERY resource key and
        # sessions has no cap at all. (This branch is the one the registry-
        # forced contract test in tests/test_issue_4010_sessions_unlimited.py
        # cannot reach — it is the resolver the guard used to miss.)
        from tortoise.quota import _RESOURCE_LIMIT_KEYS
        missing = [k for k in _RESOURCE_LIMIT_KEYS.values() if k not in limits]
        assert not missing, f"Supabase resolve_org_limits is missing {missing}"
        assert limits["max_sessions"] is None

    def test_supabase_mode_preserves_none_as_unlimited(self, monkeypatch):
        """NULL max_users/max_graphs = UNLIMITED (registry parity, PR #911
        review P2) — never substitute pricing defaults."""
        import tortoise.quota as q
        from tests.fake_control_plane import FakeControlPlane

        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "svc_key")
        import tortoise.supabase_control as sc
        fake = FakeControlPlane({"organizations": [{"id": "team-1", "tier": "team",
                                             "max_users": None,
                                             "max_graphs": None,
                                             "graph_size_cap": 500000}]})
        monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
        limits = q.resolve_org_limits("team-1")
        assert limits["max_users"] is None  # unlimited, not pricing default
        assert limits["max_graphs"] is None
        assert limits["max_points"] == 500000
        # #10136 regression pin: a PAID tier's NULL columns are unlimited too —
        # the pricing default belongs to a MISSING key, not a present NULL.
        fake.tables["organizations"][0]["tier"] = "pro"
        limits = q.resolve_org_limits("team-1")
        assert limits["max_users"] is None
        assert limits["max_graphs"] is None


# ── Claim seam (#1082, PR1 — 20260813000004) ────────────────────────────────
# TestClaimSeam exercises the Python claim_membership wrapper + is_anon_org
# over the FakeControlPlane emulation (which mirrors the SQL RPC semantics).


def _provision_anon_team(fake: FakeControlPlane, *, org_id: str, identity: str,
                         api_key: str, lookup: str | None = None,
                         email: str | None = None) -> None:
    """Provision an anonymous (NULL user_id) team via the fake RPC."""
    provision_org(fake, **{
        "p_user_id": None, "p_identity": identity, "p_org_id": org_id,
        "p_org_name": f"Anon {org_id}", "p_api_key": api_key,
        "p_key_hash": "salt:hash",
        "p_lookup_hash": lookup or lookup_hash(api_key),
        "p_graph_name": f"org_{org_id}", "p_email": email,
        "p_key_prefix": api_key[:10], "p_tier": "free",
        "p_max_users": 1, "p_max_graphs": 1, "p_ops_allowance": 10000,
        "p_graph_size_cap": 10000,
    })


class TestClaimSeam:
    def test_claim_links_owner_clears_identity_no_email_write(self, fake):
        """link + clear-identity + created_by migration (#1765): the
        NULL-user_id owner row gets user_id + identity=NULL; teams.email is
        NEVER written by claim (demotion) — same key intact, anon-/reg- keys
        attributed to the claimer."""
        _provision_anon_team(fake, org_id="team-claim-1",
                             identity="anon-claim-1", api_key="tt_claim_1")
        fake.tables["api_keys"][0]["created_by"] = "anon-claim-1"
        claim_membership(fake, lookup_hash=lookup_hash("tt_claim_1"),
                         user_id=_U6, email="verified@example.com")

        rows = fake.tables["org_memberships"]
        owner = next(r for r in rows if r["org_id"] == "team-claim-1")
        assert owner["user_id"] == _U6
        assert owner["identity"] is None
        assert owner["role"] == "owner"
        assert owner["status"] == "active"
        team = next(t for t in fake.tables["organizations"]
                    if t["id"] == "team-claim-1")
        assert team.get("email") is None  # demotion: claim never writes teams.email
        # created_by migration: anon- key attributed to the claimer
        assert fake.tables["api_keys"][0]["created_by"] == _U6
        # same key still resolves (indicator 1) — api_keys row untouched
        assert resolve_api_key(fake, "tt_claim_1")["org_id"] == "team-claim-1"
        # anon predicate flips
        assert is_anon_org(fake, "team-claim-1") is False

    def test_claim_merge_promotes_existing_member(self, fake):
        """P3-FIX-R/P4: an existing (user, team) row is promoted to owner
        with the identity row's key material; a 'removed' row reactivates."""
        _provision_anon_team(fake, org_id="team-merge-1",
                             identity="anon-merge-1", api_key="tt_merge_1")
        fake.seed("org_memberships", [{
            "id": "mem-user-merge", "user_id": _U7,
            "org_id": "team-merge-1", "role": "member", "status": "removed",
            "identity": None, "lookup_hash": None, "key_hash": "old-hash",
        }])
        claim_membership(fake, lookup_hash=lookup_hash("tt_merge_1"),
                         user_id=_U7, email="m@example.com")

        rows = [r for r in fake.tables["org_memberships"]
                if r["org_id"] == "team-merge-1"]
        assert len(rows) == 1, f"merge must collapse to one row: {rows}"
        row = rows[0]
        assert row["user_id"] == _U7
        assert row["role"] == "owner"
        assert row["status"] == "active"  # removed row reactivated (P4)
        # key material copied from the identity row (same-key continuity)
        assert row["lookup_hash"] == lookup_hash("tt_merge_1")

    def test_second_claim_409(self, fake):
        """first-claim-wins: a DIFFERENT user's claim raises ClaimError 409
        already_claimed after the team is claimed."""
        _provision_anon_team(fake, org_id="team-wins-1",
                             identity="anon-wins-1", api_key="tt_wins_1")
        claim_membership(fake, lookup_hash=lookup_hash("tt_wins_1"),
                         user_id=_U8, email="a@example.com")
        with pytest.raises(ClaimError) as ei:
            claim_membership(fake, lookup_hash=lookup_hash("tt_wins_1"),
                             user_id=_U9, email="b@example.com")
        assert ei.value.status == 409
        assert ei.value.code == "already_claimed"

    def test_claim_idempotent_same_user(self, fake):
        """P3-FIX-Q: re-claim by the SAME user is a noop success."""
        _provision_anon_team(fake, org_id="team-idem-1",
                             identity="anon-idem-1", api_key="tt_idem_1")
        claim_membership(fake, lookup_hash=lookup_hash("tt_idem_1"),
                         user_id=_U8, email="a@example.com")
        claim_membership(fake, lookup_hash=lookup_hash("tt_idem_1"),
                         user_id=_U8, email="a2@example.com")  # no raise
        rows = [r for r in fake.tables["org_memberships"]
                if r["org_id"] == "team-idem-1"]
        assert len(rows) == 1

    def test_claim_rejects_non_owner_row(self, fake):
        """non-owner-reject: an anon MEMBER row (role != 'owner') is never
        linked — the RPC only claims owner rows."""
        _provision_anon_team(fake, org_id="team-nonown-1",
                             identity="anon-nonown-1", api_key="tt_nonown_1")
        for r in fake.tables["org_memberships"]:
            if r["org_id"] == "team-nonown-1" and r["user_id"] is None:
                r["role"] = "member"  # demote to anon member
        with pytest.raises(ClaimError) as ei:
            claim_membership(fake, lookup_hash=lookup_hash("tt_nonown_1"),
                             user_id=_U8, email="a@example.com")
        assert ei.value.code == "already_claimed"
        row = next(r for r in fake.tables["org_memberships"]
                   if r["org_id"] == "team-nonown-1")
        assert row["user_id"] is None
        assert row["identity"] == "anon-nonown-1"

    def test_claim_leaves_unrelated_null_user_rows_untouched(self, fake):
        """null-row-untouched: anon rows on OTHER teams (or non-owner rows on
        the same team) are never touched by a claim."""
        _provision_anon_team(fake, org_id="team-t1",
                             identity="anon-t1", api_key="tt_t1")
        _provision_anon_team(fake, org_id="team-t2",
                             identity="anon-t2", api_key="tt_t2")
        claim_membership(fake, lookup_hash=lookup_hash("tt_t1"),
                         user_id=_U8, email="a@example.com")
        other = next(r for r in fake.tables["org_memberships"]
                     if r["org_id"] == "team-t2")
        assert other["user_id"] is None
        assert other["identity"] == "anon-t2"

    def test_claim_bootstrap_key_rejected(self, fake):
        """implementer advisory 1: session keys (created_via='bootstrap') can
        never claim — future-proofs merge/promote against member→owner."""
        _provision_anon_team(fake, org_id="team-boot-1",
                             identity="anon-boot-1", api_key="tt_boot_1")
        # add a bootstrap session key for the SAME team
        fake.seed("api_keys", [{
            "id": "key-sess-1", "org_id": "team-boot-1",
            "lookup_hash": lookup_hash("tt_sess_1"), "created_via": "bootstrap",
            "created_by": "anon-boot-1", "expires_at": None, "revoked_at": None,
        }])
        with pytest.raises(ClaimError) as ei:
            claim_membership(fake, lookup_hash=lookup_hash("tt_sess_1"),
                             user_id=_U8, email="a@example.com")
        assert ei.value.code == "key_not_claimable"

    def test_claim_unknown_key_404(self, fake):
        with pytest.raises(ClaimError) as ei:
            claim_membership(fake, lookup_hash=lookup_hash("tt_nope"),
                             user_id=_U8, email="a@example.com")
        assert ei.value.code == "key_not_found"
        assert ei.value.status == 404

    def test_claim_shared_email_across_teams_succeeds(self, fake):
        """#1765 demotion: claim never writes teams.email, so the same
        email across teams is legal — the claim SUCCEEDS and links the owner
        (uq_teams_email dropped; email_in_use is gone)."""
        _provision_anon_team(fake, org_id="team-e1", identity="anon-e1",
                             api_key="tt_e1", email="shared@example.com")
        _provision_anon_team(fake, org_id="team-e2", identity="anon-e2",
                             api_key="tt_e2")
        claim_membership(fake, lookup_hash=lookup_hash("tt_e2"),
                         user_id=_U8, email="shared@example.com")
        row = next(r for r in fake.tables["org_memberships"]
                   if r["org_id"] == "team-e2")
        assert row["user_id"] == _U8  # linked — no collision
        team2 = next(t for t in fake.tables["organizations"] if t["id"] == "team-e2")
        assert team2.get("email") is None  # claim never writes it

    def test_claim_drops_leftover_placeholder(self, fake):
        """P3-FIX-Q tail: the user's placeholder row (org_id='') is dropped
        on claim — fresh, merge, AND idempotent paths."""
        _provision_anon_team(fake, org_id="team-ph-1",
                             identity="anon-ph-1", api_key="tt_ph_1")
        fake.seed("org_memberships", [{
            "id": "ph-user", "user_id": _U8, "org_id": "",
            "role": "owner", "status": "active", "identity": None,
        }])
        claim_membership(fake, lookup_hash=lookup_hash("tt_ph_1"),
                         user_id=_U8, email="a@example.com")
        assert not any(r["org_id"] == "" and r["user_id"] == _U8
                       for r in fake.tables["org_memberships"])

    def test_is_anon_team_predicate(self, fake):
        """The shared anon predicate: EXISTS active owner with user_id NULL.
        NOT the email proxy (reg- teams with teams.email set are anon)."""
        _provision_anon_team(fake, org_id="team-anon-p", identity="anon-p",
                             api_key="tt_anon_p", email="reg@example.com")
        assert is_anon_org(fake, "team-anon-p") is True  # email set but anon
        claim_membership(fake, lookup_hash=lookup_hash("tt_anon_p"),
                         user_id=_U8, email="reg@example.com")
        assert is_anon_org(fake, "team-anon-p") is False
        assert is_anon_org(fake, "no-such-team") is False
class TestIdentitySeam:
    """#1765 seam helpers: user_identity_inventory / reserve_unlink /
    owner_user_id (migration 20260827000001 parity)."""

    def _seed_auth(self, fake, *, uid, email=None, confirmed=False, enc=None,
                   identities=()):
        fake.auth_users.append({
            "id": uid, "email": email,
            "email_confirmed_at": "2026-01-01T00:00:00Z" if confirmed else None,
            "encrypted_password": enc})
        for (iid, provider, pid) in identities:
            fake.auth_identities.append({
                "id": iid, "user_id": uid, "provider": provider,
                "provider_id": pid})

    def test_inventory_login_method_shapes(self, fake):
        # OAuth user, empty-string password (OAuth-created), unconfirmed
        # email → 1 method; has_password FALSE ('' not counted)
        self._seed_auth(fake, uid="u-oauth", email="a@x.com", enc="",
                        identities=[("i-gh", "github", "gh1")])
        inv = user_identity_inventory(fake, "u-oauth")
        assert inv["login_methods"] == 1
        assert inv["has_password"] is False

        # confirmed-email user, no password → 1 method (email_method)
        self._seed_auth(fake, uid="u-conf", email="b@x.com", confirmed=True)
        inv = user_identity_inventory(fake, "u-conf")
        assert inv["login_methods"] == 1

        # OAuth + email identity row + password + confirmed email → 2, NOT 3
        self._seed_auth(fake, uid="u-multi", email="c@x.com", confirmed=True,
                        enc="pwd",
                        identities=[("i-g1", "google", "g1"),
                                    ("i-em", "email", "c@x.com")])
        inv = user_identity_inventory(fake, "u-multi")
        assert inv["login_methods"] == 2  # count-FILTER guard parity

        # unknown user → 0, never an error
        inv = user_identity_inventory(fake, "u-unknown")
        assert inv["login_methods"] == 0

    def test_inventory_keys_tier_excludes_agent_principals(self, fake):
        self._seed_auth(fake, uid="u-keys", email="k@x.com", confirmed=True)
        fake.seed("api_keys", [
            {"id": "k1", "org_id": "t1", "created_by": "u-keys",
             "revoked_at": None, "enabled": True},
            {"id": "k2", "org_id": "t2", "created_by": "anon-agent",
             "revoked_at": None, "enabled": True},
            {"id": "k3", "org_id": "t3", "created_by": "u-keys",
             "revoked_at": "2026-01-01T00:00:00Z", "enabled": True},
        ])
        inv = user_identity_inventory(fake, "u-keys")
        assert inv["keys_tier"] == 1  # only the user-minted active key

    def test_reserve_unlink_floor_and_invariant(self, fake):
        # login_methods=3: two oauth + confirmed email
        self._seed_auth(fake, uid="u-r", email="r@x.com", confirmed=True,
                        identities=[("i-a", "github", "a"),
                                    ("i-b", "google", "b")])
        r = reserve_unlink(fake, "u-r", "i-a")
        assert r["status"] == "permit_granted"
        # second reserve → ClaimError (seam maps the RPC code, claim pattern)
        with pytest.raises(ClaimError) as ei:
            reserve_unlink(fake, "u-r", "i-b")
        assert ei.value.code == "unlink_floor_violated"
        assert ei.value.status == 409
        # bad identity → identity_not_found
        with pytest.raises(ClaimError) as ei2:
            reserve_unlink(fake, "u-r", "i-missing")
        assert ei2.value.code == "unlink_identity_not_found"
        # consume → grant again
        for p in fake.tables["user_unlink_permits"]:
            p["consumed_at"] = "2026-01-02T00:00:00Z"
        r = reserve_unlink(fake, "u-r", "i-b")
        assert r["status"] == "permit_granted"

    def test_reserve_unlink_floor_at_two(self, fake):
        # single oauth + confirmed email = 2 methods → floor blocks (2-0-1 < 2)
        self._seed_auth(fake, uid="u-f", email="f@x.com", confirmed=True,
                        identities=[("i-1", "github", "g1")])
        with pytest.raises(ClaimError) as ei:
            reserve_unlink(fake, "u-f", "i-1")
        assert ei.value.code == "unlink_floor_violated"

    def test_owner_user_id_resolution(self, fake):
        fake.seed("org_memberships", [
            {"id": "m1", "org_id": "t-own", "user_id": "u-owner",
             "role": "owner", "status": "active"},
            {"id": "m2", "org_id": "t-anon", "user_id": None,
             "role": "owner", "status": "active", "identity": "anon-1"},
        ])
        assert owner_user_id(fake, "t-own") == "u-owner"
        assert owner_user_id(fake, "t-anon") is None  # anon owner → None
        assert owner_user_id(fake, "t-none") is None  # zero-owner → None


# ── C2 (#2111): graph write + lifecycle seams ────────────────────────────────

class TestGraphLifecycleSeam:
    """Supabase-mode seams for the provisioning service: insert/delete/
    soft-delete graph rows + graph-key counting + delete cascade source."""

    def _seed_team(self, fake):
        fake.seed("organizations", [{
            "id": "team-c2-001", "name": "C2 Team", "tier": "solo",
            "max_graphs": 2, "graph_name": "team_team-c2-001",
        }])

    def test_insert_graph_writes_row(self, fake):
        self._seed_team(fake)
        insert_graph(fake, {
            "id": "g_c2test00000001", "org_id": "team-c2-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test00000001",
            "status": "active", "recording": None,
        })
        rows = fake.query("graphs", select=["id", "name", "status"],
                          filters=[("org_id", "eq", "team-c2-001")])
        assert rows == [{"id": "g_c2test00000001", "name": "prod",
                         "status": "active"}]

    def test_soft_delete_tombstones_non_default(self, fake):
        self._seed_team(fake)
        insert_graph(fake, {
            "id": "g_c2test00000002", "org_id": "team-c2-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test00000002",
            "status": "active", "recording": None,
        })
        assert soft_delete_graph(fake, "team-c2-001",
                                 "g_c2test00000002") is True
        rows = fake.query("graphs", select=["status"],
                          filters=[("id", "eq", "g_c2test00000002")])
        assert rows[0]["status"] == "deleted"

    def test_soft_delete_unknown_returns_false(self, fake):
        self._seed_team(fake)
        assert soft_delete_graph(fake, "team-c2-001", "g_ghost00000000") is False

    def test_delete_graph_row_rollback(self, fake):
        self._seed_team(fake)
        insert_graph(fake, {
            "id": "g_c2test00000003", "org_id": "team-c2-001",
            "name": "rb", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test00000003",
            "status": "active", "recording": None,
        })
        delete_graph_row(fake, "team-c2-001", "g_c2test00000003")
        assert fake.query("graphs", select=["id"],
                          filters=[("org_id", "eq", "team-c2-001")]) == []

    def test_count_graph_keys_active_only(self, fake):
        self._seed_team(fake)
        insert_graph(fake, {
            "id": "g_c2test00000004", "org_id": "team-c2-001",
            "name": "keys", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test00000004",
            "status": "active", "recording": None,
        })
        fake.seed("api_keys", [
            {"id": "k1", "org_id": "team-c2-001", "lookup_hash": "h1",
             "graph_id": "g_c2test00000004", "revoked_at": None},
            {"id": "k2", "org_id": "team-c2-001", "lookup_hash": "h2",
             "graph_id": "g_c2test00000004",
             "revoked_at": "2026-09-01T00:00:00Z"},
            {"id": "k3", "org_id": "team-c2-001", "lookup_hash": "h3",
             "graph_id": None, "revoked_at": None},
        ])
        assert count_graph_keys(fake, "team-c2-001",
                                "g_c2test00000004") == 1  # k1 only
        assert graph_key_ids(fake, "team-c2-001",
                             "g_c2test00000004") == ["k1", "k2"]  # cascade all

    def test_count_graph_keys_literal_default_never_matches(self, fake):
        """#2306 (revised #17295; supabase half of the lane-consistency pin):
        keys bind by real graph id (`stable_id`), never the literal sentinel
        'default', so `count_graph_keys(..., 'default')` stays 0 while a
        kind='default' graphs row's REAL g_<hex> id is counted (and org-wide
        graph_id-NULL keys remain separate)."""
        self._seed_team(fake)
        fake.seed("api_keys", [
            {"id": "tw1", "org_id": "team-c2-001", "lookup_hash": "h1",
             "graph_id": None, "revoked_at": None},
            {"id": "tw2", "org_id": "team-c2-001", "lookup_hash": "h2",
             "graph_id": None, "revoked_at": None},
        ])
        assert count_graph_keys(fake, "team-c2-001", "default") == 0
        # A kind='default' graphs row exists after a recording-override
        # upsert (set_graph_recording) and, since #10025, is minted on demand
        # for every org; it carries its OWN g_ id, and any api_keys row bound
        # to it references THAT id, never 'default' (nothing in the schema
        # refuses such a raw write any more — only admission does; see the
        # docstring. This pin is about the COUNT, not the binding).
        insert_graph(fake, {
            "id": "g_defrow0000001", "org_id": "team-c2-001",
            "name": "default", "kind": "default",
            "namespace": "team_team-c2-001",
            "status": "active", "recording": None,
        })
        fake.seed("api_keys", [
            {"id": "bd1", "org_id": "team-c2-001", "lookup_hash": "h3",
             "graph_id": "g_defrow0000001", "revoked_at": None},
        ])
        # The default row's count (literal 'default') stays 0 …
        assert count_graph_keys(fake, "team-c2-001", "default") == 0
        # … while the raw-bound row IS counted when addressed by its real
        # row id and remains listable/revocable via the key list.
        assert count_graph_keys(fake, "team-c2-001",
                                "g_defrow0000001") == 1
        assert graph_key_ids(fake, "team-c2-001",
                             "g_defrow0000001") == ["bd1"]

    # ── #2304 trash seam (delete = quarantine → restore / purge) ──────────
    def _seed_tombstone(self, fake, gid="g_c2test00000005", purged_at=None):
        self._seed_team(fake)
        insert_graph(fake, {
            "id": gid, "org_id": "team-c2-001", "name": "old",
            "kind": "custom",
            "namespace": f"team_team-c2-001_{gid}",
            "status": "deleted", "recording": None,
            "deleted_at": "2026-09-01T00:00:00Z", "purged_at": purged_at,
        })

    def test_soft_delete_stamps_deleted_at(self, fake):
        """#2304: soft_delete_graph records the deletion instant (the purge
        grace window's start) alongside the tombstone flag."""
        self._seed_team(fake)
        insert_graph(fake, {
            "id": "g_c2test00000009", "org_id": "team-c2-001",
            "name": "prod", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test00000009",
            "status": "active", "recording": None,
        })
        assert soft_delete_graph(fake, "team-c2-001",
                                 "g_c2test00000009") is True
        rows = fake.query("graphs", select=["deleted_at"],
                          filters=[("id", "eq", "g_c2test00000009")])
        assert rows[0]["deleted_at"]  # deletion instant recorded

    def test_trash_graphs_lists_unpurged_tombstones_only(self, fake):
        self._seed_tombstone(fake, "g_c2test00000005")
        self._seed_tombstone(fake, "g_c2test00000006", purged_at="2026-09-03T00:00:00Z")
        rows = trash_graphs(fake, "team-c2-001")
        ids = [r["graph_id"] for r in rows]
        assert "g_c2test00000005" in ids
        assert "g_c2test00000006" not in ids  # purged — nothing to restore

    def test_restore_graph_flips_tombstone_only(self, fake):
        """#2304: restore_graph flips an UNPURGED tombstone back to active
        and clears the stamps; active/default/purged rows are refused."""
        self._seed_tombstone(fake, "g_c2test00000005")
        assert restore_graph(fake, "team-c2-001", "g_c2test00000005") is True
        rows = fake.query("graphs", select=["status", "deleted_at"],
                          filters=[("id", "eq", "g_c2test00000005")])
        assert rows[0]["status"] == "active"
        assert rows[0]["deleted_at"] is None
        # Second flip: now active → refused.
        assert restore_graph(fake, "team-c2-001", "g_c2test00000005") is False
        # Purged tombstone → refused (410 territory; data physically erased).
        self._seed_tombstone(fake, "g_c2test00000007",
                             purged_at="2026-09-03T00:00:00Z")
        assert restore_graph(fake, "team-c2-001", "g_c2test00000007") is False
        # Default kind → refused.
        insert_graph(fake, {
            "id": "g_c2test00000008", "org_id": "team-c2-001",
            "name": "default", "kind": "default",
            "namespace": "team_team-c2-001", "status": "deleted",
            "recording": None,
        })
        assert restore_graph(fake, "team-c2-001", "g_c2test00000008") is False

    def test_purge_graph_row_stamps_only_tombstones(self, fake):
        """#2304: purge_graph_row stamps purged_at (+residual) and keeps the
        row (audit tombstone); non-deleted rows are refused (idempotent)."""
        self._seed_tombstone(fake, "g_c2test00000005")
        assert purge_graph_row(fake, "team-c2-001", "g_c2test00000005",
                               now="2026-09-08T00:00:00Z") is True
        rows = fake.query(
            "graphs", select=["purged_at", "purged_residual"],
            filters=[("id", "eq", "g_c2test00000005")])
        assert rows[0]["purged_at"] == "2026-09-08T00:00:00Z"
        assert rows[0]["purged_residual"] is False
        # A restored (active) row is never purge-stamped.
        insert_graph(fake, {
            "id": "g_c2test0000000a", "org_id": "team-c2-001",
            "name": "live", "kind": "custom",
            "namespace": "team_team-c2-001_g_g_c2test0000000a",
            "status": "active", "recording": None,
        })
        assert purge_graph_row(fake, "team-c2-001", "g_c2test0000000a",
                               now="2026-09-08T00:00:00Z") is False


# ── C3 (#2112): key lifecycle seams ─────────────────────────────────────────

class TestC3KeyLifecycleSeam:
    """Supabase-mode seams for the C3 key lifecycle: scoped-row writes
    (mint with C1 columns), list graph_id filter + tenancy columns, shrink
    (set_api_key_scopes) reflected in api_key_by_id, and the api_keys cap
    count."""

    def _seed_team(self, fake):
        fake.seed("organizations", [{
            "id": "team-c3-001", "name": "C3 Team", "tier": "pro",
            "max_api_keys": 5, "graph_name": "team_team-c3-001",
        }])

    def _seed_graph(self, fake, gid="g_c3test00000001"):
        fake.seed("graphs", [{
            "id": gid, "org_id": "team-c3-001", "name": "acme",
            "kind": "custom", "namespace": f"team_team-c3-001_g_{gid}",
            "status": "active", "recording": None,
        }])

    def test_insert_scoped_key_row_round_trips(self, fake):
        """Mint row carries the C1 columns (scopes/delegation/graph_id/
        created_by_key_id) and api_key_by_id returns them."""
        from tortoise.auth import lookup_hash
        self._seed_team(fake)
        self._seed_graph(fake)
        token = "tk_c3test000000000000000001"
        insert_api_key(fake, {
            "id": "k-c3-1", "org_id": "team-c3-001",
            "lookup_hash": lookup_hash(token), "key_prefix": token[:10],
            "created_via": "provisioned", "created_by": "user-1",
            "created_at": "2026-09-03T00:00:00Z", "revoked_at": None,
            "expires_at": None, "name": "ci",
            "graph_id": "g_c3test00000001",
            "scopes": ["graphs:read", "graphs:write"],
            "created_by_key_id": "parent-key", "delegation_depth": 0,
        })
        row = api_key_by_id(fake, "k-c3-1")
        assert row["graph_id"] == "g_c3test00000001"
        assert row["scopes"] == ["graphs:read", "graphs:write"]
        assert row["delegation_depth"] == 0
        assert row["created_by_key_id"] == "parent-key"
        # list with the graph_id filter narrows.
        rows = org_api_keys(fake, "team-c3-001", graph_id="g_c3test00000001")
        assert [r["id"] for r in rows] == ["k-c3-1"]
        rows_all = org_api_keys(fake, "team-c3-001")
        assert len(rows_all) == 1

    def test_team_api_keys_graph_filter_omits_unbound(self, fake):
        """A team-wide key (graph_id null) is invisible under a graph filter."""
        from tortoise.auth import lookup_hash
        self._seed_team(fake)
        token = "tt_c3test000000000000000002"
        insert_api_key(fake, {
            "id": "k-c3-2", "org_id": "team-c3-001",
            "lookup_hash": lookup_hash(token), "key_prefix": token[:10],
            "created_via": "provisioned", "created_by": "user-1",
            "created_at": "2026-09-03T00:00:00Z", "revoked_at": None,
            "expires_at": None, "name": None,
            "graph_id": None, "scopes": [], "delegation_depth": None,
            "created_by_key_id": None,
        })
        rows = org_api_keys(fake, "team-c3-001", graph_id="g_other000000")
        assert rows == []
        rows_all = org_api_keys(fake, "team-c3-001")
        assert [r["id"] for r in rows_all] == ["k-c3-2"]

    def test_set_api_key_scopes_shrinks_row(self, fake):
        """set_api_key_scopes replaces the row's scopes (subset validated at
        the endpoint) — api_key_by_id reflects the shrunken set."""
        from tortoise.auth import lookup_hash
        from tortoise.supabase_control import set_api_key_scopes
        self._seed_team(fake)
        token = "tk_c3test000000000000000003"
        insert_api_key(fake, {
            "id": "k-c3-3", "org_id": "team-c3-001",
            "lookup_hash": lookup_hash(token), "key_prefix": token[:10],
            "created_via": "provisioned", "created_by": "user-1",
            "created_at": "2026-09-03T00:00:00Z", "revoked_at": None,
            "expires_at": None, "name": None,
            "graph_id": None, "scopes": ["graphs:read", "graphs:write"],
            "delegation_depth": None, "created_by_key_id": None,
        })
        set_api_key_scopes(fake, "k-c3-3", ["graphs:read"])
        row = api_key_by_id(fake, "k-c3-3")
        assert row["scopes"] == ["graphs:read"]

# ── W7 #2003: invite fusion v2 — OTP proof-of-control + mismatch override ──

class TestInviteFusionV2Seam:
    """W7 (#2003) seam functions over the invitations table (hosted lane).

    invitation_otp_mint / invitation_otp_verify / invitation_accept
    mismatch_override / invitation_resend / invitation_expire. The registry
    lane mirrors the same semantics on the Invitation graph node (tested in
    tests/test_invite_fusion_http.py). The otp_* columns come from the
    deploy-time migration 20260902000001; FakeControlPlane's generic row
    store carries them without schema work.
    """

    def _owner(self, fake, org_id="team-1", user_id=_U3):
        fake.seed("org_memberships", [{
            "user_id": user_id, "org_id": org_id,
            "role": "owner", "status": "active",
        }])
        if not any(t.get("id") == org_id for t in fake.tables.get("organizations", [])):
            fake.seed("organizations", [{
                "id": org_id, "name": "Invite Team", "tier": "team",
                "max_users": 100, "graph_name": f"org_{org_id}",
            }])

    def _pending_invite(self, fake, *, email="bob@example.com",
                        org_id="team-1") -> dict:
        self._owner(fake, org_id=org_id)
        inv = invitation_mint(fake, org_id, email, "member", "owner-1")
        return inv

    def _otp_for(self, fake, invitation_id: str, code: str) -> str:
        """Mint + return the stored otp_hash (hash_api_key is salted — the
        verify path uses verify_api_key, so the test stores what the seam
        would)."""
        from datetime import timedelta

        from tortoise.auth import hash_api_key
        exp = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        ok = invitation_otp_mint(
            fake, invitation_id, code_hash=hash_api_key(code),
            expires_at=exp, sent_at=datetime.now(UTC).isoformat())
        assert ok is True
        return code

    # ── OTP mint / verify ──────────────────────────────────────────────

    def test_otp_mint_stores_hash_and_rotates(self, fake):
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        row = fake.tables["invitations"][0]
        assert row["otp_hash"]  # hash-only, never the plaintext
        assert row["otp_hash"] != "123456"
        assert row["otp_attempts"] == 0
        assert row["otp_expires_at"]
        # a second mint rotates the code (single outstanding code)
        self._otp_for(fake, inv["id"], "654321")
        row = fake.tables["invitations"][0]
        assert row["otp_attempts"] == 0

    def test_otp_mint_on_consumed_invite_returns_false(self, fake):
        inv = self._pending_invite(fake)
        invitation_accept(fake, inv["token"], _U2, user_email="bob@example.com")
        from datetime import timedelta
        ok = invitation_otp_mint(
            fake, inv["id"], code_hash="x",
            expires_at=(datetime.now(UTC)
                        + timedelta(minutes=10)).isoformat(),
            sent_at=datetime.now(UTC).isoformat())
        assert ok is False

    def test_otp_verify_ok_non_consuming(self, fake):
        """Verify is NON-consuming: ok leaves the code outstanding — it is
        consumed exactly once, atomically at the ACCEPT COMMIT (a pre-commit
        402 like the capacity gate never burns it)."""
        inv = self._pending_invite(fake)
        code = self._otp_for(fake, inv["id"], "123456")
        now = datetime.now(UTC).isoformat()
        assert invitation_otp_verify(fake, inv["id"], code=code,
                                     now=now) == "ok"
        row = fake.tables["invitations"][0]
        assert row["otp_hash"] is not None      # still outstanding
        assert row["otp_verified_at"] is None   # consumed only at commit

    def test_otp_verify_wrong_code_budget(self, fake):
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        now = datetime.now(UTC).isoformat()
        for _ in range(5):
            assert invitation_otp_verify(fake, inv["id"], code="000000",
                                         now=now) == "invalid"
        row = fake.tables["invitations"][0]
        assert row["otp_attempts"] == 0          # budget exhausted → reset
        assert row["otp_hash"] is None           # code cleared
        assert invitation_otp_verify(fake, inv["id"], code="000000",
                                     now=now) == "no_otp"

    def test_otp_verify_expired(self, fake):
        inv = self._pending_invite(fake)
        from tortoise.auth import hash_api_key
        invitation_otp_mint(
            fake, inv["id"], code_hash=hash_api_key("123456"),
            expires_at=(datetime.now(UTC)
                        - timedelta(minutes=1)).isoformat(),
            sent_at=datetime.now(UTC).isoformat())
        now = datetime.now(UTC).isoformat()
        assert invitation_otp_verify(fake, inv["id"], code="123456",
                                     now=now) == "expired"
        assert fake.tables["invitations"][0]["otp_hash"] is None

    # ── mismatch-override accept (both paths OTP-gated) ────────────────

    def test_mismatch_override_without_code_blocked(self, fake):
        """The seam verifies the code itself — a mismatch-override accept
        without a code is a 403 (invite-hijack closed on BOTH paths)."""
        inv = self._pending_invite(fake)
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com",
                              mismatch_override="fuse")
        assert ei.value.status == 403
        assert "Verification code required" in str(ei.value)

    def test_wrong_code_blocked_at_accept(self, fake):
        """A wrong code at the mismatch-override accept is a 403 — nothing
        is accepted and no code is consumed."""
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com",
                              mismatch_override="fuse", otp_code="000000")
        assert ei.value.status == 403
        assert "Invalid or expired verification code" in str(ei.value)
        assert fake.tables["invitations"][0].get("accepted_at") is None
        assert fake.tables["invitations"][0]["otp_hash"] is not None

    def test_legacy_mismatch_still_403(self, fake):
        """No mismatch_override → the pre-W7 403 message (byte-unchanged)."""
        inv = self._pending_invite(fake)
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com")
        assert ei.value.status == 403
        assert str(ei.value) == "Invite email does not match this account"

    def test_invalid_override_path_422(self, fake):
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com",
                              mismatch_override="hijack", otp_code="123456")
        assert ei.value.status == 422

    def test_fuse_override_accepts_under_current_account(self, fake):
        """fuse + OTP → membership under the CURRENT account, the invitation
        records accepted_via/accepted_mismatch/fused_from_email, and the code
        is consumed atomically at the accept commit."""
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        res = invitation_accept(fake, inv["token"], _U2,
                                user_email="alice@example.com",
                                mismatch_override="fuse", otp_code="123456")
        assert res["org_id"] == "team-1"
        assert res["role"] == "member"
        assert res["accepted_via"] == "fuse"
        assert res["mismatch"] == {"invited_email": "bob@example.com",
                                   "recorded": True}
        row = fake.tables["invitations"][0]
        assert row["status"] == "accepted"
        assert row["accepted_mismatch"] is True
        assert row["fused_from_email"] == "bob@example.com"
        # code consumed at commit (single-use) + proof recorded
        assert row["otp_hash"] is None
        assert row["otp_verified_at"] is not None
        assert row["otp_verified_by"] == _U2
        # membership row under the CURRENT user (not bob)
        mem = [m for m in fake.tables["org_memberships"]
               if m.get("user_id") == _U2 and m.get("org_id") == "team-1"]
        assert len(mem) == 1 and mem[0]["role"] == "member"
        # single-use token consumed
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com",
                              mismatch_override="fuse", otp_code="123456")
        assert ei.value.status == 400

    def test_accept_mismatch_override_path(self, fake):
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        res = invitation_accept(fake, inv["token"], _U2,
                                user_email="alice@example.com",
                                mismatch_override="accept-mismatch",
                                otp_code="123456")
        assert res["accepted_via"] == "accept-mismatch"
        assert fake.tables["invitations"][0]["accepted_mismatch"] is True

    def test_capacity_402_does_not_burn_code(self, fake):
        """The quota/capacity 402s fire BEFORE the conditional commit — a
        legit user who proved email control keeps their code (retryable with
        the SAME code once a seat frees)."""
        inv = self._pending_invite(fake)
        self._otp_for(fake, inv["id"], "123456")
        for t in fake.tables["organizations"]:          # cap at current members
            if t.get("id") == "team-1":
                t["max_users"] = 1
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="alice@example.com",
                              mismatch_override="fuse", otp_code="123456")
        assert ei.value.status == 402
        row = fake.tables["invitations"][0]
        assert row.get("accepted_at") is None  # invite NOT consumed
        assert row["otp_hash"] is not None     # code NOT burned
        # free the seat → the SAME code accepts
        for t in fake.tables["organizations"]:
            if t.get("id") == "team-1":
                t["max_users"] = 100
        res = invitation_accept(fake, inv["token"], _U2,
                                user_email="alice@example.com",
                                mismatch_override="fuse", otp_code="123456")
        assert res["org_id"] == "team-1"

    # ── admin resend / expire ──────────────────────────────────────────

    def test_resend_rotates_token_and_expiry(self, fake):
        inv = self._pending_invite(fake)
        old_hash = fake.tables["invitations"][0]["lookup_hash"]
        res = invitation_resend(fake, inv["id"], "team-1",
                                actor_user_id=_U3)
        assert res["token"] and res["token"] != inv["token"]
        assert res["email"] == "bob@example.com"
        row = fake.tables["invitations"][0]
        assert row["lookup_hash"] == lookup_hash(res["token"])
        assert row["lookup_hash"] != old_hash
        assert row["expires_at"] > inv["expires_at"]  # refreshed +7d
        # a rotated-in OTP is cleared by the resend
        self._otp_for(fake, inv["id"], "123456")
        invitation_resend(fake, inv["id"], "team-1", actor_user_id=_U3)
        assert fake.tables["invitations"][0]["otp_hash"] is None

    def test_resend_accepted_409(self, fake):
        inv = self._pending_invite(fake)
        invitation_accept(fake, inv["token"], _U2, user_email="bob@example.com")
        with pytest.raises(InvitationError) as ei:
            invitation_resend(fake, inv["id"], "team-1", actor_user_id=_U3)
        assert ei.value.status == 409

    def test_expire_marks_pending_and_blocks_accept(self, fake):
        inv = self._pending_invite(fake)
        res = invitation_expire(fake, inv["id"], "team-1", actor_user_id=_U3)
        assert res["expired"] is True
        row = fake.tables["invitations"][0]
        assert row["status"] == "expired"
        assert row["expires_at"]
        # the expired invite cannot be accepted (token or by-id)
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U2,
                              user_email="bob@example.com")
        assert ei.value.status == 400
        # expire is idempotent for already-expired
        res2 = invitation_expire(fake, inv["id"], "team-1", actor_user_id=_U3)
        assert res2.get("already") is True

    def test_expire_accepted_409(self, fake):
        inv = self._pending_invite(fake)
        invitation_accept(fake, inv["token"], _U2, user_email="bob@example.com")
        with pytest.raises(InvitationError) as ei:
            invitation_expire(fake, inv["id"], "team-1", actor_user_id=_U3)
        assert ei.value.status == 409


class _InterleaveLoserFake(FakeControlPlane):
    """Deterministic P2-1 simulation: inject a REAL concurrent winner's
    commit at the loser's claim boundary. The loser's invitation_accept
    passes all pre-checks (its token read sees status='pending'), then — at
    the moment of ITS conditional claim PATCH — a winner (alice) commits
    first (status flip + her membership). The loser's own conditional PATCH
    (WHERE status='pending') then matches 0 rows → returns [] → the loser
    must raise BEFORE any membership write.

    Pre-fix: the loser's PATCH matched 0 rows but the code IGNORED the
    return and re-read the row — seeing the WINNER's status='accepted' —
    then fell through to membership_create: a SECOND membership (carol).
    The fix makes the PATCH's own matched-row count (return=representation)
    the claim, so the loser raises here instead.
    """

    def __init__(self, tables: dict, *, winner_uid: str,
                 winner_email: str, trigger_claim: bool = True):
        super().__init__(tables)
        self.winner_uid = winner_uid
        self.winner_email = winner_email
        self.armed = trigger_claim

    def _commit_winner(self, inv_id: str) -> None:
        from datetime import UTC
        from datetime import datetime as _dt
        row = next(r for r in self.tables["invitations"]
                   if r.get("id") == inv_id)
        now = _dt.now(UTC).isoformat()
        row.update({"status": "accepted",
                    "accepted_at": now,
                    "accepted_via": "fuse",
                    "accepted_mismatch": True,
                    "fused_from_email": row.get("email"),
                    "otp_hash": None,
                    "otp_expires_at": None,
                    "otp_attempts": 0,
                    "otp_verified_at": now,
                    "otp_verified_by": self.winner_uid})
        self.tables.setdefault("org_memberships", []).append({
            "id": f"mem-winner-{len(self.tables['org_memberships'])}",
            "user_id": self.winner_uid,
            "org_id": row["org_id"],
            "org_name": "", "key_hash": "pending",
            "graph_name": "", "role": "member",
            "status": "active",
            "invited_email": row.get("email"),
        })

    def query(self, table: str, *, select=None, filters=None,
              method: str = "GET", json_body=None, order=None,
              limit=None, timeout=None):
        is_claim = (table == "invitations" and method == "PATCH"
                    and (json_body or {}).get("accepted_at") is not None
                    and filters
                    and any(f[0] == "status" and f[1] == "eq"
                           and f[2] == "pending" for f in filters))
        if is_claim and self.armed:
            # Winner commits first → OUR conditional PATCH matches 0 rows.
            self.armed = False  # once per accept attempt
            for f in (filters or []):
                if f[0] == "id" and f[1] == "eq":
                    self._commit_winner(f[2])
        return super().query(table, select=select, filters=filters,
                             method=method, json_body=json_body,
                             order=order, limit=limit, timeout=timeout)


class _ResendRaceFake(FakeControlPlane):
    """Deterministic resend-vs-accept race (W7 review P3): an invitee
    accepts between the admin resend's token-read and its rotate PATCH. On
    the rotate PATCH (invitations PATCH carrying lookup_hash + pending
    filter), a winner's accept commits FIRST (status flip) so the resend's
    own conditional rotate matches 0 rows → it must 409 instead of
    returning a fresh token that was never written (a dead email link).
    Pre-fix the rotate PATCH ignored its matched-row count → the admin got
    a phantom token."""

    def __init__(self, tables: dict, *, winner_uid: str):
        super().__init__(tables)
        self.winner_uid = winner_uid
        self.armed = True

    def query(self, table: str, *, select=None, filters=None,
              method: str = "GET", json_body=None, order=None,
              limit=None, timeout=None):
        is_rotate = (table == "invitations" and method == "PATCH"
                     and (json_body or {}).get("lookup_hash") is not None
                     and filters
                     and any(f[0] == "status" and f[1] == "eq"
                            and f[2] == "pending" for f in filters))
        if is_rotate and self.armed:
            self.armed = False
            from datetime import UTC
            from datetime import datetime as _dt
            now = _dt.now(UTC).isoformat()
            for f in (filters or []):
                if f[0] == "id" and f[1] == "eq":
                    row = next(r for r in self.tables["invitations"]
                               if r.get("id") == f[2])
                    row.update({"status": "accepted",
                                "accepted_at": now})
        return super().query(table, select=select, filters=filters,
                             method=method, json_body=json_body,
                             order=order, limit=limit, timeout=timeout)


class TestConcurrentAcceptSingleUseSupabase:
    """P2-1 concurrency regression (supabase lane): a concurrent loser of
    the single-use token/OTP claim must raise BEFORE minting a membership
    (InvitationError → HTTP 400 at the route, mirroring the pre-fix
    replay status — the registry lane's equivalent is a 409).
    invitation_accept is synchronous; the race lives in the control-plane
    round trips (a real deploy has two PostgREST calls with a window).
    _InterleaveLoserFake makes that window deterministic: the winner
    commits at the loser's claim boundary."""

    def _seed(self, fake):
        fake.seed("org_memberships", [{
            "user_id": _U3, "org_id": "team-race-sb",
            "role": "owner", "status": "active",
        }])
        fake.seed("organizations", [{
            "id": "team-race-sb", "name": "Race Team",
            "tier": "team", "max_users": 100,
            "graph_name": "team_team-race-sb",
            "subscription_status": "active",
        }])
        inv = invitation_mint(fake, "team-race-sb", "bob@example.com",
                              "member", _U3)
        return inv

    def _otp_for(self, fake, invitation_id: str, code: str) -> str:
        from datetime import timedelta

        from tortoise.auth import hash_api_key
        exp = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        ok = invitation_otp_mint(
            fake, invitation_id, code_hash=hash_api_key(code),
            expires_at=exp, sent_at=datetime.now(UTC).isoformat())
        assert ok is True
        return code

    def test_loser_claim_before_membership_write(self):
        """Carol races alice on one token (both control the invitee mailbox
        — same code). Alice's accept commits at the boundary of Carol's own
        claim PATCH (the interleaving window a real deploy has). Carol's
        conditional PATCH returns [] → she raises before ANY membership
        write. Pre-fix Carol's post-PATCH re-read saw alice's
        status='accepted' and minted a SECOND membership — assert she did
        NOT."""
        base = FakeControlPlane({"api_keys": [], "org_memberships": [],
                                 "invitations": [], "organizations": []})
        fake = _InterleaveLoserFake(base.tables, winner_uid=_U2,
                                    winner_email="alice@example.com")
        inv = self._seed(fake)
        self._otp_for(fake, inv["id"], "123456")
        # Carol's single accept: all pre-checks pass (invite still pending),
        # then at HER claim PATCH the fake commits alice's win first.
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U4,
                              user_email="carol@example.com",
                              mismatch_override="fuse", otp_code="123456")
        assert "already been accepted" in str(ei.value)
        # Carol (_U4, the loser) has NO membership — the claim gated the write
        mems = [m for m in fake.tables["org_memberships"]
                if m.get("org_id") == "team-race-sb"]
        uids = [m["user_id"] for m in mems]
        assert uids.count(_U3) == 1   # owner
        assert uids.count(_U2) == 1   # winner alice
        assert _U4 not in uids        # loser carol never written
        # invite is accepted exactly once, by the winner
        row = fake.tables["invitations"][0]
        assert row["status"] == "accepted"
        assert row["otp_verified_by"] == _U2

    def test_sequential_replay_never_second_membership(self, fake):
        """Replay after a normal accept (the pre-existing sequential guard):
        the second accept 400s at the status gate — never a dup."""
        inv = self._pending_invite_team1(fake)
        invitation_accept(fake, inv["token"], _U2,
                          user_email="bob@example.com")
        with pytest.raises(InvitationError) as ei:
            invitation_accept(fake, inv["token"], _U4,
                              user_email="bob@example.com")
        assert ei.value.status == 400
        mems = [m for m in fake.tables["org_memberships"]
                if m.get("org_id") == "team-1"
                and m.get("user_id") in (_U2, _U4)]
        assert len(mems) == 1 and mems[0]["user_id"] == _U2

    def test_by_id_loser_claim_before_membership_write(self):
        """P2-1 by-id twin (same race, token-less accept): the invitee's
        by-id accept races a token/v2 winner on the SAME invitation row. The
        winner's conditional PATCH commits at the boundary of the loser's
        own claim → the loser's PATCH returns [] → raises before ANY
        membership write (pre-fix the follow-up GET saw the winner's
        status='accepted' and minted a second membership)."""
        base = FakeControlPlane({"api_keys": [], "org_memberships": [],
                                 "invitations": [], "organizations": []})
        fake = _InterleaveLoserFake(base.tables, winner_uid=_U2,
                                    winner_email="alice@example.com")
        inv = self._seed(fake)
        # bob (invitee, email match) accepts by id; at HIS claim PATCH the
        # fake commits alice's token-accept win first (same row, cross-lane)
        with pytest.raises(InvitationError) as ei:
            invitation_accept_by_id(fake, inv["id"], _U4,
                                    user_email="bob@example.com")
        assert "already been accepted" in str(ei.value)
        # loser _U4 (bob's OTHER session / racing user) never minted
        mems = [m for m in fake.tables["org_memberships"]
                if m.get("org_id") == "team-race-sb"]
        uids = [m["user_id"] for m in mems]
        assert uids.count(_U3) == 1   # owner
        assert uids.count(_U2) == 1   # winner alice
        assert _U4 not in uids        # loser never written
        # invite accepted exactly once (winner's proof stands)
        row = fake.tables["invitations"][0]
        assert row["status"] == "accepted"
        assert row["otp_verified_by"] == _U2

    def _pending_invite_team1(self, fake):
        # reuse the TestInvitationSeam team-1 owner seed (free tier, cap 100)
        if not any(t.get("id") == "team-1"
                   for t in fake.tables.get("organizations", [])):
            fake.seed("organizations", [{
                "id": "team-1", "name": "Invite Team", "tier": "free",
                "max_users": 100, "graph_name": "team_team-1",
            }])
        fake.seed("org_memberships", [{
            "user_id": _U3, "org_id": "team-1",
            "role": "owner", "status": "active",
        }])
        return invitation_mint(fake, "team-1", "bob@example.com",
                               "member", _U3)

    def test_resend_concurrent_accept_never_phantom_token(self):
        """W7 review P3: an invitee accepts between the admin resend's
        token-read and its rotate PATCH → the rotate matches 0 rows → the
        resend 409s and NEVER returns a token that wasn't written (no dead
        email link). Pre-fix the rotate PATCH ignored its matched-row count
        → phantom token."""
        base = FakeControlPlane({"api_keys": [], "org_memberships": [],
                                 "invitations": [], "organizations": []})
        fake = _ResendRaceFake(base.tables, winner_uid=_U2)
        inv = self._seed(fake)
        with pytest.raises(InvitationError) as ei:
            invitation_resend(fake, inv["id"], "team-race-sb",
                              actor_user_id=_U3)
        assert ei.value.status == 409
        # no phantom token written: the rotate never landed
        row = fake.tables["invitations"][0]
        assert row.get("status") == "accepted"  # winner's commit stands
        assert row.get("accepted_at") is not None


# ── #2406: onboarding-email marker (teams.onboarding_email_sent_at) ─────────

class TestOnboardingEmailMarker:
    def test_marker_unset_then_rowcount_gated_stamp(self, fake):
        """Fresh team: marker unset → the stamp performs the write once; a
        second stamp is a zero-row no-op (rowcount-gated — a concurrent
        sender can never clobber the first provider-accept timestamp)."""
        assert org_onboarding_email_sent(fake, "team-free-001") is False
        assert set_org_onboarding_email_sent(fake, "team-free-001") is True
        assert org_onboarding_email_sent(fake, "team-free-001") is True
        first = fake.tables["organizations"][0]["onboarding_email_sent_at"]
        assert set_org_onboarding_email_sent(fake, "team-free-001") is False
        assert fake.tables["organizations"][0]["onboarding_email_sent_at"] == first

    def test_marker_helpers_unknown_team(self, fake):
        assert org_onboarding_email_sent(fake, "no-such-team") is None
        assert set_org_onboarding_email_sent(fake, "no-such-team") is False

    def test_team_by_id_reads_marker_column(self, fake):
        fake.tables["organizations"][0]["onboarding_email_sent_at"] = \
            "2026-09-06T10:00:00+00:00"
        team = org_by_id(fake, "team-free-001")
        assert team is not None
        assert team["onboarding_email_sent_at"] == "2026-09-06T10:00:00+00:00"

    def test_marker_column_drift_degrades_marker_tier_only(self, fake,
                                                           caplog):
        """#2406: a schema missing ONLY onboarding_email_sent_at (deploy
        ordering drift) fails soft — the marker's OWN tier is dropped first by
        the #1096 ladder (marker reads unset → one best-effort send attempt,
        logged) while real billing/import/suspension state stays readable."""
        fake.tables["organizations"][0]["subscription_status"] = "active"
        fake.tables["organizations"][0]["suspended_at"] = \
            "2026-09-01T00:00:00+00:00"
        fake.missing_columns = {"organizations": {"onboarding_email_sent_at"}}
        with caplog.at_level("WARNING", logger="tortoise.supabase_control"):
            team = org_by_id(fake, "team-free-001")
        assert team is not None
        assert team.get("onboarding_email_sent_at") is None  # padded unset
        assert team.get("subscription_status") == "active"   # billing tier intact
        assert team.get("suspended_at") == "2026-09-01T00:00:00+00:00"
        assert any("additive" in r.message for r in caplog.records)


# ── The abuse enforcement consumer of the same-column grouping (#3686) ─────

def test_rule_event_between_passes_both_bounds_to_the_control_plane():
    """The abuse enforcement path must hand BOTH `created_at` bounds to the
    client. Before the same-column grouping fix in #3686 the second condition
    overwrote the first in the flat PostgREST query string, so `continuity` was
    essentially always True and the enforcement outcome changed silently. This
    pins the CONSUMER's side of the fix (the wire grouping itself is pinned by
    `TestRealQueryParamEncoding`), so a future edit cannot drop a bound again.
    """
    from datetime import UTC, datetime

    from tortoise.abuse import SupabaseAbuseStore

    seen: list[list] = []

    class _CapturingCP:
        def query(self, table, **kw):
            seen.append(kw.get("filters"))
            return []

    store = SupabaseAbuseStore(_CapturingCP())
    after = datetime(2026, 9, 1, tzinfo=UTC)
    before = datetime(2026, 9, 2, tzinfo=UTC)
    assert store.rule_event_between("org-x", "point_create", after, before) is False
    conds = [c for c in seen[0] if c[0] == "created_at"]
    assert [op for _, op, _ in conds] == ["gt", "lte"], seen[0]


# ── #4038: the keyset walk (query_all) ─────────────────────────────────────
# The activation scorecard's stage-4 read needs a REAL count over a tenant's
# analytics window. ``query`` could not give one: a full page is a lower bound,
# so the read refused whenever a busy org filled one — landing `unavailable` on
# exactly the orgs the lane exists to measure. ``query_all`` walks the window to
# completion and certifies it. These tests pin the walk's own contract: what it
# SENDS and what it accepts as proof that it reached the end.

def _page(*ids: str) -> list[dict]:
    return [{"id": i} for i in ids]


class _StubResponse:
    status_code = 200
    content = b"[]"  # truthy: the client decodes the body rather than short-circuiting

    def __init__(self, payload, content_range: str):
        self._payload = payload
        self.headers = {"Content-Range": content_range}

    def json(self):
        return self._payload


class _ScriptedHttp:
    """Serve a SCRIPTED sequence of pages, recording every request.

    Deliberately NOT a PostgREST emulator. The walk's contract is what is under
    test — what it SENDS (cursor filter, sort key, limit, count request) and
    what it accepts as the END of the walk — and a correct emulator could never
    produce the pages the refusal cases need (an unsorted page, a stale one, or
    one that ignores the cursor).

    ``Content-Range`` mimics PostgREST: a total only when ``Prefer:
    count=exact`` was sent, ``*`` otherwise — so a test cannot accidentally
    pass by reading a total the real server never volunteers.
    """

    def __init__(self, pages, *, state_total: int | None = None):
        self.pages = list(pages)
        self.state_total = state_total
        self.requests: list[dict] = []

    def get(self, url, params=None, headers=None, **kwargs):
        self.requests.append({"url": url, "params": dict(params or {}),
                              "headers": dict(headers or {})})
        payload = self.pages.pop(0) if self.pages else []
        said = (self.state_total
                if (headers or {}).get("Prefer") == "count=exact"
                and self.state_total is not None else "*")
        span = f"0-{len(payload) - 1}" if payload else "*"
        return _StubResponse(payload, f"{span}/{said}")


def _walking_plane(http):
    """A REAL ``SupabaseControlPlane`` over a scripted transport — so the params
    under test are the ones the production client actually builds."""
    from tortoise.supabase_control import SupabaseControlPlane

    plane = SupabaseControlPlane(url="https://proj.supabase.co", service_key="svc")
    plane._http = http
    return plane


class TestQueryAllKeysetWalk:

    def test_walks_every_page_and_certifies_on_the_empty_one(self):
        http = _ScriptedHttp([_page("a", "b"), _page("c"), []], state_total=3)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id", "created_at"],
            filters=[("org_id", "eq", "o1")], page_size=2)
        assert [r["id"] for r in rows] == ["a", "b", "c"], rows
        assert complete is True
        first, second, third = http.requests
        # Page 1: the caller's filter, the cursor column as the SORT KEY (keyset
        # paging is only sound when the cursor is the sort key), and the count.
        assert first["params"]["org_id"] == "eq.o1", first
        assert first["params"]["order"] == "id", first
        assert first["params"]["limit"] == "2", first
        assert "id" not in first["params"], "page 1 must not carry a cursor"
        assert first["headers"]["Prefer"] == "count=exact", first
        # The cursor is the LAST cursor VALUE SEEN, `gt`-filtered — never an
        # offset (an offset paginates a moving window: a concurrent INSERT
        # serves one row twice and SKIPS an original, silently).
        assert second["params"]["id"] == "gt.b", second
        assert third["params"]["id"] == "gt.c", third
        # The total is a property of the FILTER, not of a cursor-filtered page,
        # so it is asked for ONCE.
        assert "Prefer" not in second["headers"], second
        assert "Prefer" not in third["headers"], third

    def test_a_short_page_is_not_the_end_of_the_walk(self):
        """A page shorter than ``page_size`` is a per-request cap (PostgREST
        ``db-max-rows``, a proxy), not the end of the data — treating it as one
        is the fail-OPEN #5388 removed one layer down. Only an EMPTY page ends
        the walk, so a deployment capped BELOW our page size costs requests
        instead of a silently smaller number."""
        http = _ScriptedHttp([_page("a"), _page("b"), _page("c"), []],
                             state_total=3)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=1000)
        assert [r["id"] for r in rows] == ["a", "b", "c"], rows
        assert complete is True
        assert len(http.requests) == 4, http.requests

    def test_a_stated_total_the_walk_did_not_reach_refuses_certification(self):
        """The server's own count may only ever DOWNGRADE: a walk that ended on
        an empty page but saw FEWER rows than the server said are there is not
        certified."""
        http = _ScriptedHttp([_page("a"), _page("b"), _page("c"), []],
                             state_total=5)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=1000)
        assert len(rows) == 3, rows
        assert complete is False

    def test_the_page_cap_exit_cannot_certify_a_satisfied_total(self):
        """A bounded walk is REQUIRED (its length is the caller's latency and
        memory), so the cap exit is a real path — and it must never certify,
        however well the stated total is satisfied so far."""
        http = _ScriptedHttp([_page("a"), _page("b"), _page("c")],
                             state_total=3)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=1, max_pages=2)
        assert [r["id"] for r in rows] == ["a", "b"], rows
        assert complete is False
        assert len(http.requests) == 2, http.requests

    def test_an_unsorted_page_cannot_certify(self):
        """If the server ignores ``order``, the page's last row is NOT the page
        maximum: the next cursor steps over rows that were never served, the
        walk still ends on an empty page, and it would certify an incomplete
        set. The rows are still returned — what is refused is the CERTIFICATE."""
        http = _ScriptedHttp([_page("b", "a"), []], state_total=2)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=2)
        assert [r["id"] for r in rows] == ["b", "a"], rows
        assert complete is False

    def test_a_store_that_ignores_the_cursor_stops_rather_than_spinning(self):
        """The second page came back un-advanced, so the `gt` filter was not
        applied. The walk must stop AT ONCE (not re-request the same page until
        the cap) and refuse to certify; the duplicate is not republished."""
        http = _ScriptedHttp([_page("a", "b"), _page("a", "b")], state_total=2)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=2)
        assert len(http.requests) == 2, http.requests
        assert [r["id"] for r in rows] == ["a", "b"], rows
        assert complete is False

    def test_a_page_with_no_usable_cursor_cannot_certify(self):
        """A falsy id is not a cursor (`id > None` is a restart), and a
        non-mapping element cannot carry one. Both are KEPT for a best-effort
        caller; neither can certify the walk."""
        http = _ScriptedHttp([[{"id": None}, {"nope": 1}]], state_total=None)
        rows, complete = _walking_plane(http).query_all(
            "analytics_events", select=["id"], page_size=2)
        assert rows == [{"id": None}, {"nope": 1}], rows
        assert complete is False

    def test_select_must_carry_the_cursor(self):
        """A walker that silently ADDED the cursor column would change the row
        shape its caller asked for; one that continued without it could not
        advance at all. Refuse the call instead."""
        with pytest.raises(ValueError, match="cursor column"):
            _walking_plane(_ScriptedHttp([])).query_all(
                "analytics_events", select=["event_name"])

    def test_a_seam_without_query_with_total_still_walks(self):
        """A pre-#5388 seam object can still WALK (it honours the cursor filter
        either way) — it simply cannot STATE a total, which is the documented
        no-total case: the empty page is then the whole certificate."""

        class _QueryOnly:
            def __init__(self):
                self.cursors: list[object] = []

            def query(self, table, *, select=None, filters=None, order=None,
                      limit=None, timeout=None):
                last = None
                for col, op, value in filters or []:
                    if col == "id" and op == "gt":
                        last = value
                self.cursors.append(last)
                rows = [{"id": i} for i in ("a", "b", "c")]
                return [r for r in rows if last is None or r["id"] > last][:limit]

        from tortoise.supabase_control import SupabaseControlPlane

        seam = _QueryOnly()
        rows, complete = SupabaseControlPlane.query_all(
            seam, "analytics_events", select=["id"], page_size=2)
        assert [r["id"] for r in rows] == ["a", "b", "c"], rows
        assert complete is True
        assert seam.cursors == [None, "b", "c"], seam.cursors

    def test_a_non_list_response_fails_loudly(self):
        """A store that answers with something other than a row list is a BROKEN
        seam, not an incomplete result: raising keeps the caller's fail-closed
        handler in charge rather than iterating a dict's keys as rows."""
        from tortoise.supabase_control import SupabaseControlPlane

        class _NotAList:
            def query(self, table, **kwargs):
                return {"rows": []}

        with pytest.raises(RuntimeError, match="not a list of rows"):
            SupabaseControlPlane.query_all(
                _NotAList(), "analytics_events", select=["id"])


# ── #9567 D11/D12 / #4051: the capture-token READER, production mode ───
#
# ``metering_get_capture_usage`` is the distinction the whole fail-closed
# extraction allowance rests on: NO ROW is "no reading", while a row of ZEROS is
# a real reading (#5045: a capture whose extraction reported no provider usage
# records zero tokens). The registry-mode test in ``tests/test_allowance_gate.py``
# cannot cover this branch, because the test lane runs registry mode — so a
# regression that flattened an absent row into a measured zero would pass every
# other test and silently DISARM the allowance.
#
# ⚠️ ONE reader name, deliberately. #4051 landed ``metering_get_capture_usage``
# returning the columns as a dict; the #9567 branch defined ``metering_get_capture``
# returning ``None`` for an absent row. Two names for one read is how a merge
# keeps both sides silently (Python does not error on a duplicate ``def``) and how
# the LAST definition wins while both callers keep importing. The presence fact
# travels as ``measured`` / ``unmeasured_reason`` instead of as ``None``, so the
# landed name and the landed ``capture_cost_usd`` column survive.


class _StubCp:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def query(self, table, select=None, filters=None):
        self.calls.append({"table": table, "select": select, "filters": filters})
        return self._rows


def test_metering_get_capture_usage_reports_no_reading_for_an_absent_row():
    """NO ROW ⇒ ``measured`` False / ``"absent"`` — never a measured zero."""
    from tortoise.supabase_control import metering_get_capture_usage

    row = metering_get_capture_usage(_StubCp([]), "org-x", "2026-10-01")
    assert row == {"measured": False, "unmeasured_reason": "absent",
                   "capture_calls": 0, "capture_tokens_in": 0,
                   "capture_tokens_out": 0, "capture_cost_usd": 0.0}


def test_metering_get_capture_usage_returns_a_recorded_zero_row_as_a_reading():
    """A RECORDED zero (#5045) IS a reading — the distinction the gate needs."""
    from tortoise.supabase_control import metering_get_capture_usage

    row = metering_get_capture_usage(
        _StubCp([{"capture_calls": 0, "capture_tokens_in": 0,
                  "capture_tokens_out": 0, "capture_cost_usd": 0.0}]),
        "org-x", "2026-10-01")
    assert row == {"measured": True, "unmeasured_reason": None,
                   "capture_calls": 0, "capture_tokens_in": 0,
                   "capture_tokens_out": 0, "capture_cost_usd": 0.0}


def test_get_capture_usage_reads_no_reading_from_an_absent_row(monkeypatch):
    """The supabase branch of ``get_capture_usage``: absent row ⇒ measured False."""
    from tortoise import metering

    monkeypatch.setattr(metering, "_supabase_mode", lambda: True)
    from datetime import UTC, datetime

    monkeypatch.setattr(
        metering, "_current_period",
        lambda org_id: metering.MeteringPeriod(
            start=datetime(2026, 10, 1, tzinfo=UTC),
            end=datetime(2026, 11, 1, tzinfo=UTC)))
    monkeypatch.setattr(
        "tortoise.supabase_control.get_control_plane", lambda: _StubCp([]))
    usage = metering.get_capture_usage("org-x")
    assert usage["measured"] is False
    assert usage["unmeasured_reason"] == "absent"
