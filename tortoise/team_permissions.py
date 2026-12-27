"""Control-plane permission vocabulary, role bundles, and key-holder resolver (#8692).

Phase 3 of the #2427 team permission model (`docs/research/2026-10-15-2427-team-permission-model.md`).
Replaces binary owner/admin role checks on team, member, org, and API-key
control-plane surfaces with:

  1. A flat, machine-readable :class:`Permission` enum (preserving the flatness
     constraint from ``supabase/migrations/20260901000001_graphs_and_key_scopes.sql``).
  2. Coarse :data:`ROLE_BUNDLES` expressing the existing three roles
     (``owner``, ``admin``, ``member``) over that vocabulary, with
     ``org.export`` / ``org.import`` / ``org.delete`` strictly bound to ``owner``.
  3. One internal :func:`authorize` seam behind the existing endpoint gates
     (day-one behavioral parity; zero MCP/SDK surface change).
  4. :func:`key_holder_user_id` reading ``api_keys.owner_user_id`` (the holder,
     distinct from ``created_by``, the minter), with ``None`` meaning org-owned /
     shared (admin/owner-managed only).
  5. :data:`SURFACE_PERMISSIONS` — the declarative surface -> permission table
     asserted by ``tests/test_8692_permission_vocabulary.py`` so no new
     control-plane route can silently pick a raw role check again.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

#: Self-service session credential class backfilled to ``owner_user_id = created_by``.
SESSION_KEY_CREATED_VIA = "bootstrap"


class Role(StrEnum):
    """Coarse org membership roles (unchanged — three hats)."""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


class Permission(StrEnum):
    """Flat, machine-readable control-plane permission vocabulary (#8692)."""

    # Org / team control plane
    ORG_READ = "org.read"
    ORG_EXPORT = "org.export"
    ORG_IMPORT = "org.import"
    ORG_DELETE = "org.delete"
    TEAM_SETTINGS = "team.settings"

    # Members & invitations
    MEMBERS_READ = "members.read"
    MEMBERS_MANAGE = "members.manage"

    # Key lifecycle (control plane)
    KEYS_MINT_TEAM = "keys.mint.team"
    KEYS_MINT_OWN = "keys.mint.own"
    KEYS_RECOVER_ANY = "keys.recover.any"
    KEYS_READ_OWN = "keys.read.own"
    KEYS_READ_ALL = "keys.read.all"
    KEYS_ROTATE_OWN = "keys.rotate.own"
    KEYS_ROTATE_ANY = "keys.rotate.any"
    KEYS_REVOKE_OWN = "keys.revoke.own"
    KEYS_REVOKE_ANY = "keys.revoke.any"
    KEYS_TOGGLE_OWN = "keys.toggle.own"
    KEYS_TOGGLE_ANY = "keys.toggle.any"
    KEYS_AUDIT_READ = "keys.audit.read"

    # Existing flat data-plane / key-capability scopes (unchanged)
    GRAPHS_READ = "graphs:read"
    GRAPHS_WRITE = "graphs:write"
    GRAPHS_CREATE = "graphs:create"
    GRAPHS_DELETE = "graphs:delete"
    TEAM_MANAGE = "team:manage"
    KEYS_MANAGE = "keys:manage"


#: Existing data-plane / key-capability scope tokens (not role-bundle entries).
DATA_PLANE_SCOPES: frozenset[Permission] = frozenset({
    Permission.GRAPHS_READ,
    Permission.GRAPHS_WRITE,
    Permission.GRAPHS_CREATE,
    Permission.GRAPHS_DELETE,
    Permission.TEAM_MANAGE,
    Permission.KEYS_MANAGE,
})

#: All control-plane permissions governed by org role bundles.
CONTROL_PLANE_PERMISSIONS: frozenset[Permission] = frozenset(
    p for p in Permission if p not in DATA_PLANE_SCOPES
)

#: Strict owner-only permissions — never granted below ``Role.OWNER`` (#2427 §4.2).
OWNER_ONLY_PERMISSIONS: frozenset[Permission] = frozenset({
    Permission.ORG_EXPORT,
    Permission.ORG_IMPORT,
    Permission.ORG_DELETE,
})

#: Permissions scoped to a credential row held by the acting user (``owner_user_id``).
OWN_KEY_PERMISSIONS: frozenset[Permission] = frozenset({
    Permission.KEYS_READ_OWN,
    Permission.KEYS_ROTATE_OWN,
    Permission.KEYS_REVOKE_OWN,
    Permission.KEYS_TOGGLE_OWN,
})

#: Own-key mutations that MUST carry a concrete target row (fail-closed if omitted).
OWN_KEY_MUTATION_PERMISSIONS: frozenset[Permission] = frozenset({
    Permission.KEYS_ROTATE_OWN,
    Permission.KEYS_REVOKE_OWN,
    Permission.KEYS_TOGGLE_OWN,
})

#: Key-lifecycle control-plane permissions that require ``keys:manage`` on scoped API keys.
KEY_MANAGE_PERMISSIONS: frozenset[Permission] = frozenset({
    Permission.KEYS_MINT_TEAM,
    Permission.KEYS_READ_ALL,
    Permission.KEYS_ROTATE_ANY,
    Permission.KEYS_REVOKE_ANY,
    Permission.KEYS_TOGGLE_ANY,
    Permission.KEYS_RECOVER_ANY,
})

#: Coarse role bundles (#8692 scope §3 / #2427 brief §4.2).
#: Note: ``KEYS_MINT_OWN`` covers the ephemeral 24h bootstrap session lane only;
#: durable member key minting remains forbidden by POLICY A (#2297).
ROLE_BUNDLES: Mapping[str, frozenset[Permission]] = {
    Role.OWNER.value: CONTROL_PLANE_PERMISSIONS,
    Role.ADMIN.value: CONTROL_PLANE_PERMISSIONS - OWNER_ONLY_PERMISSIONS,
    Role.MEMBER.value: frozenset({
        Permission.ORG_READ,
        Permission.KEYS_MINT_OWN,
        Permission.KEYS_READ_OWN,
        Permission.KEYS_ROTATE_OWN,
        Permission.KEYS_REVOKE_OWN,
        Permission.KEYS_TOGGLE_OWN,
        Permission.KEYS_AUDIT_READ,
    }),
}


@dataclass(frozen=True, slots=True)
class Principal:
    """Caller identity evaluated by :func:`authorize`.

    Session callers supply ``user_id`` + active org ``role`` (``key_id=None``).
    API-key callers supply ``key_id`` + ``scopes`` + ``legacy_full_access``.
    """

    user_id: str | None = None
    role: str | None = None
    key_id: str | None = None
    scopes: frozenset[str] = frozenset()
    legacy_full_access: bool = False


def key_holder_user_id(row: Mapping[str, Any] | None) -> str | None:
    """Return the holder ``user_id`` of an ``api_keys`` row, or ``None`` if org-owned.

    Reads ``row["owner_user_id"]`` first (the #8692 holder column, distinct from
    ``created_by``, the minter). When ``owner_user_id`` is ``None`` or absent:

    * Durable / recovery / provisioned / legacy rows return ``None`` (org-owned /
      shared, admin-managed only — NEVER widens to ``created_by``).
    * Ephemeral self-service ``bootstrap`` rows fall back to ``created_by``
      (matching the #8692 migration backfill so rolling deploys, pre-#8692
      FalkorDB registry nodes, and pre-#8692 fixtures keep parity).
    """
    if not row:
        return None
    holder = row.get("owner_user_id")
    if isinstance(holder, str) and holder and holder != "api":
        return holder
    if row.get("created_via") != SESSION_KEY_CREATED_VIA:
        return None
    fallback = row.get("created_by")
    if not isinstance(fallback, str) or not fallback or fallback == "api":
        return None
    return fallback


def authorize(
    principal: Principal,
    permission: Permission,
    *,
    target: Mapping[str, Any] | None = None,
) -> bool:
    """Evaluate whether *principal* holds *permission* (optionally on *target*).

    Fail-closed on unknown permission, unknown/inactive role, missing target on
    own-key mutations, and non-owner calls to :data:`OWNER_ONLY_PERMISSIONS`.
    """
    if not isinstance(permission, Permission):
        return False

    # Key-authenticated lane: capability check against key scopes.
    if principal.key_id is not None:
        if permission in KEY_MANAGE_PERMISSIONS:
            return bool(
                principal.legacy_full_access
                or Permission.KEYS_MANAGE.value in principal.scopes
            )
        if permission in DATA_PLANE_SCOPES:
            return bool(
                principal.legacy_full_access
                or permission.value in principal.scopes
            )
        return False

    # Session-authenticated lane: role-bundle check.
    role = principal.role
    if not isinstance(role, str):
        return False
    if permission in OWNER_ONLY_PERMISSIONS:
        return role == Role.OWNER.value
    bundle = ROLE_BUNDLES.get(role)
    if bundle is None or permission not in bundle:
        return False

    if permission in OWN_KEY_PERMISSIONS:
        if not principal.user_id:
            return False
        if permission in OWN_KEY_MUTATION_PERMISSIONS:
            if target is None:
                return False
            return key_holder_user_id(target) == principal.user_id
        if target is not None:
            return key_holder_user_id(target) == principal.user_id
    return True


def is_owner_only_permission(permission: Permission) -> bool:
    """True when *permission* is strictly bound to ``Role.OWNER``."""
    return permission in OWNER_ONLY_PERMISSIONS


@dataclass(frozen=True, slots=True)
class SurfacePermission:
    """Declarative mapping from a hosted HTTP surface (and optional operation)
    to its named permission(s)."""

    method: str
    path: str
    handler: str
    permission: Permission
    own_permission: Permission | None = None
    key_scope: Permission | None = None
    operation: str | None = None
    allow_suspended: bool = False
    session_member_open: bool = False


#: Complete control-plane surface -> permission table (#8692 acceptance table).
#: Every hosted_api route that invokes a control-plane role or key-management gate
#: MUST appear here and route through its named Permission.
SURFACE_PERMISSIONS: tuple[SurfacePermission, ...] = (
    # Org overview
    SurfacePermission("GET", "/v1/team", "org_info", Permission.ORG_READ, session_member_open=True),
    # Key lifecycle
    SurfacePermission(
        "POST", "/v1/team/keys", "create_api_key",
        Permission.KEYS_MINT_TEAM, key_scope=Permission.KEYS_MANAGE,
    ),
    SurfacePermission(
        "POST", "/v1/team/keys/{key_id}/rotate", "rotate_api_key",
        Permission.KEYS_ROTATE_ANY, key_scope=Permission.KEYS_MANAGE,
    ),
    SurfacePermission(
        "GET", "/v1/team/keys", "list_api_keys",
        Permission.KEYS_READ_ALL, key_scope=Permission.KEYS_MANAGE, session_member_open=True,
    ),
    SurfacePermission(
        "DELETE", "/v1/team/keys/{key_id}", "revoke_api_key",
        Permission.KEYS_REVOKE_ANY, key_scope=Permission.KEYS_MANAGE,
    ),
    SurfacePermission(
        "PATCH", "/v1/team/keys/{key_id}", "toggle_api_key_enabled",
        Permission.KEYS_TOGGLE_ANY, own_permission=Permission.KEYS_TOGGLE_OWN,
    ),
    SurfacePermission(
        "POST", "/v1/session/key", "session_key",
        Permission.KEYS_MINT_OWN, operation="bootstrap", session_member_open=True,
    ),
    SurfacePermission(
        "POST", "/v1/session/key", "session_key",
        Permission.KEYS_RECOVER_ANY, operation="recovery",
    ),
    SurfacePermission(
        "POST", "/v1/session/key", "session_key",
        Permission.KEYS_ROTATE_OWN, operation="replace", session_member_open=True,
    ),
    # Team settings & operational controls
    SurfacePermission("PATCH", "/v1/team/dashboard-login", "toggle_dashboard_login", Permission.TEAM_SETTINGS),
    SurfacePermission(
        "POST", "/v1/team/alerts/ack", "ack_org_alert",
        Permission.TEAM_SETTINGS, allow_suspended=True,
    ),
    SurfacePermission(
        "PUT", "/v1/onboarding/github/repo-routing", "put_github_repo_routing",
        Permission.TEAM_SETTINGS, key_scope=Permission.TEAM_MANAGE,
    ),
    SurfacePermission(
        "PATCH", "/v1/onboarding/state", "patch_onboarding_state",
        Permission.TEAM_SETTINGS, key_scope=Permission.TEAM_MANAGE, session_member_open=True,
    ),
    SurfacePermission(
        "POST", "/v1/graphs", "create_graph",
        Permission.TEAM_SETTINGS, session_member_open=True,
    ),
    SurfacePermission(
        "PUT", "/v1/graphs/{graph_id}/packs", "put_graph_packs",
        Permission.TEAM_SETTINGS, key_scope=Permission.TEAM_MANAGE,
    ),
    SurfacePermission(
        "PATCH", "/v1/graphs/{graph_id}", "patch_graph",
        Permission.TEAM_SETTINGS, key_scope=Permission.TEAM_MANAGE,
    ),
    SurfacePermission(
        "POST", "/v1/graphs/{graph_id}/promote", "promote_graph",
        Permission.TEAM_SETTINGS, key_scope=Permission.TEAM_MANAGE,
    ),
    SurfacePermission(
        "DELETE", "/v1/graphs/{graph_id}", "delete_graph",
        Permission.TEAM_SETTINGS, key_scope=Permission.GRAPHS_DELETE,
    ),
    SurfacePermission("GET", "/v1/graphs/trash", "list_trash", Permission.TEAM_SETTINGS),
    SurfacePermission("POST", "/v1/graphs/trash/{graph_id}/restore", "restore_trash_graph", Permission.TEAM_SETTINGS),
    SurfacePermission("GET", "/v1/graphs/trash/{graph_id}/points", "trash_graph_points", Permission.TEAM_SETTINGS),
    # Members & invitations
    SurfacePermission("GET", "/v1/invites", "list_invites", Permission.MEMBERS_READ),
    SurfacePermission("POST", "/v1/invites", "invite_to_org", Permission.MEMBERS_MANAGE),
    SurfacePermission("POST", "/v1/invites/{invitation_id}/resend", "resend_invite", Permission.MEMBERS_MANAGE),
    SurfacePermission("POST", "/v1/invites/{invitation_id}/expire", "expire_invite", Permission.MEMBERS_MANAGE),
    SurfacePermission("DELETE", "/v1/invites/{invitation_id}", "rescind_invite", Permission.MEMBERS_MANAGE),
    SurfacePermission("GET", "/v1/organizations/{org_id}/members", "list_members", Permission.MEMBERS_READ),
    SurfacePermission("DELETE", "/v1/organizations/{org_id}/members/{user_id}", "remove_member", Permission.MEMBERS_MANAGE),
    SurfacePermission("PATCH", "/v1/organizations/{org_id}/members/{user_id}", "change_member_role", Permission.MEMBERS_MANAGE),
    # Strict owner-only org lifecycle
    SurfacePermission("GET", "/v1/organizations/{org_id}/export", "export_org", Permission.ORG_EXPORT),
    SurfacePermission("GET", "/v1/graphs/{graph_id}/export", "export_graph", Permission.ORG_EXPORT),
    SurfacePermission("POST", "/v1/organizations/{org_id}/import", "import_org", Permission.ORG_IMPORT),
    SurfacePermission("DELETE", "/v1/organizations/{org_id}", "delete_org", Permission.ORG_DELETE),
)


def _group_surfaces_by_handler(
    entries: tuple[SurfacePermission, ...],
) -> dict[str, tuple[SurfacePermission, ...]]:
    grouped: dict[str, list[SurfacePermission]] = {}
    for entry in entries:
        grouped.setdefault(entry.handler, []).append(entry)
    return {handler: tuple(rows) for handler, rows in grouped.items()}


SURFACES_BY_HANDLER: Mapping[str, tuple[SurfacePermission, ...]] = (
    _group_surfaces_by_handler(SURFACE_PERMISSIONS)
)
SURFACE_BY_KEY: Mapping[tuple[str, str | None], SurfacePermission] = {
    (entry.handler, entry.operation): entry for entry in SURFACE_PERMISSIONS
}
