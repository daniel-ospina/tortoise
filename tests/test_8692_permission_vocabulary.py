"""#8692 — Permission vocabulary, role bundles, authorize seam, and api_keys.owner_user_id.

Phase 3 of the #2427 team permission model (`docs/research/2026-10-15-2427-team-permission-model.md`).
Verifies:
  1. Flat, machine-readable `Permission` enum and exact `ROLE_BUNDLES`
     (`owner` = all; `admin` = all minus strict owner-only `org.export` /
     `org.import` / `org.delete`; `member` = `org.read`, `keys.mint.own`,
     `keys.*.own`, `keys.audit.read`).
  2. Fail-closed `authorize(principal, permission, *, target=None)` across
     session and API-key lanes, including own-key target enforcement.
  3. `key_holder_user_id` separation of holder (`owner_user_id`) from minter
     (`created_by`), with `None` = org-owned / admin-managed only.
  4. AST surface -> permission -> role-bundle contract over `tortoise/hosted_api.py`
     so no control-plane route can silently fall back to a raw role check.
  5. Migration `20261227010000_api_keys_owner_user_id.sql` contract and
     `supabase_control` drift-ladder compatibility.
  6. End-to-end HTTP holder semantics (owner-assigned durable key toggle,
     org-owned refusal, durable-key replace refusal on `/v1/session/key`,
     `owner_user_id` parity on `GET /v1/team/keys`, strict `_require_owner`).
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import re
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tests.fake_control_plane import FakeControlPlane
from tortoise import hosted_api
from tortoise.supabase_control import api_key_by_id, org_api_keys
from tortoise.team_permissions import (
    CONTROL_PLANE_PERMISSIONS,
    DATA_PLANE_SCOPES,
    KEY_MANAGE_PERMISSIONS,
    OWN_KEY_MUTATION_PERMISSIONS,
    OWN_KEY_PERMISSIONS,
    OWNER_ONLY_PERMISSIONS,
    ROLE_BUNDLES,
    SURFACE_BY_KEY,
    SURFACE_PERMISSIONS,
    SURFACES_BY_HANDLER,
    Permission,
    Principal,
    Role,
    SurfacePermission,
    authorize,
    is_owner_only_permission,
    key_holder_user_id,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOSTED_API_PATH = REPO_ROOT / "tortoise" / "hosted_api.py"
MIGRATION_PATH = (
    REPO_ROOT / "supabase" / "migrations" / "20261227010000_api_keys_owner_user_id.sql"
)

_ORG_ID = "org-8692-1"
_OWNER_ID = "86920000-0000-4000-8000-000000000001"
_ADMIN_ID = "86920000-0000-4000-8000-000000000002"
_MEMBER_ID = "86920000-0000-4000-8000-000000000003"
_OTHER_MEMBER_ID = "86920000-0000-4000-8000-000000000004"
_FAR_FUTURE = "2099-01-01T00:00:00+00:00"

_GATE_HELPERS = frozenset({
    "_require_owner",
    "_require_owner_admin",
    "_require_owner_admin_session",
    "_require_owner_admin_if_session",
    "_require_owner_admin_or_own_key",
    "_require_keys_manage",
    "_require_key_scope_or_session_permission",
    "authorize",
})

# Internal helpers called by registered route handlers to enforce their
# control-plane permissions (resolved transitively by the AST surface check).
_HELPER_TO_ROUTES: dict[str, set[str]] = {
    "_apply_graph_recording_override": {"patch_graph"},
    "_apply_graph_auto_inject_override": {"patch_graph"},
    "_apply_graph_rename": {"patch_graph"},
    "_apply_graph_packs_put": {"put_graph_packs"},
    "_session_key_supabase": {"session_key"},
    "_resolve_replace_target": {"session_key"},
}

# Non-route internal helpers permitted to call authorize() directly.
_INTERNAL_AUTH_HELPERS = frozenset({
    "_require_keys_manage",
    "_require_key_scope_or_session_permission",
    "_require_owner_admin_session",
    "_require_owner_admin",
    "_require_owner_admin_or_own_key",
    "_require_owner_admin_if_session",
    "_require_owner",
    "_connector_visible_to_caller",
})

# Raw role-string comparisons that are NOT permission gates: input validation,
# owner-target protection, and owner-count classification. Anything else is a
# gate and MUST go through tortoise.team_permissions.authorize.
# (enclosing function, sorted role literals compared)
_NON_GATE_ROLE_COMPARISONS = {
    ("invite_to_org", ("admin", "member")),   # requested-role 422 validation
    ("change_member_role", ("admin", "member")),  # requested-role 422 validation
    ("remove_member", ("owner",)),  # owner cannot be removed (409)
    ("change_member_role", ("owner",)),  # owner role cannot be changed (409)
    ("_registry_org_is_unclaimed", ("owner",)),  # owner-count classification
    ("claim_status", ("owner",)),  # claimed-owner classification
}


def test_permission_vocabulary_is_flat_and_complete():
    expected_control = {
        "org.read",
        "org.export",
        "org.import",
        "org.delete",
        "team.settings",
        "members.read",
        "members.manage",
        "keys.mint.team",
        "keys.mint.own",
        "keys.recover.any",
        "keys.read.own",
        "keys.read.all",
        "keys.rotate.own",
        "keys.rotate.any",
        "keys.revoke.own",
        "keys.revoke.any",
        "keys.toggle.own",
        "keys.toggle.any",
        "keys.audit.read",
    }
    expected_data = {
        "graphs:read",
        "graphs:write",
        "graphs:create",
        "graphs:delete",
        "team:manage",
        "keys:manage",
    }
    assert {p.value for p in CONTROL_PLANE_PERMISSIONS} == expected_control
    assert {p.value for p in DATA_PLANE_SCOPES} == expected_data
    assert CONTROL_PLANE_PERMISSIONS.isdisjoint(DATA_PLANE_SCOPES)
    assert frozenset(Permission) == CONTROL_PLANE_PERMISSIONS | DATA_PLANE_SCOPES

    # Flatness constraint: lowercase machine-readable tokens, no wildcards/slashes/spaces.
    for perm in Permission:
        assert re.fullmatch(r"[a-z]+([.:][a-z]+){1,2}", perm.value), perm.value


def test_role_bundles_exact_membership_and_owner_only_isolation():
    assert set(ROLE_BUNDLES.keys()) == {
        Role.OWNER.value,
        Role.ADMIN.value,
        Role.MEMBER.value,
    }
    assert set(OWNER_ONLY_PERMISSIONS) == {
        Permission.ORG_EXPORT,
        Permission.ORG_IMPORT,
        Permission.ORG_DELETE,
    }
    assert ROLE_BUNDLES[Role.OWNER.value] == CONTROL_PLANE_PERMISSIONS
    assert ROLE_BUNDLES[Role.ADMIN.value] == (
        CONTROL_PLANE_PERMISSIONS - OWNER_ONLY_PERMISSIONS
    )
    assert ROLE_BUNDLES[Role.MEMBER.value] == frozenset({
        Permission.ORG_READ,
        Permission.KEYS_MINT_OWN,
        Permission.KEYS_READ_OWN,
        Permission.KEYS_ROTATE_OWN,
        Permission.KEYS_REVOKE_OWN,
        Permission.KEYS_TOGGLE_OWN,
        Permission.KEYS_AUDIT_READ,
    })

    # POLICY A (#2297): durable team key minting and recovery never live in member bundle.
    for forbidden in (
        Permission.KEYS_MINT_TEAM,
        Permission.KEYS_RECOVER_ANY,
        Permission.KEYS_READ_ALL,
        Permission.KEYS_ROTATE_ANY,
        Permission.KEYS_REVOKE_ANY,
        Permission.KEYS_TOGGLE_ANY,
        Permission.MEMBERS_READ,
        Permission.MEMBERS_MANAGE,
        Permission.TEAM_SETTINGS,
        Permission.ORG_EXPORT,
        Permission.ORG_IMPORT,
        Permission.ORG_DELETE,
    ):
        assert forbidden not in ROLE_BUNDLES[Role.MEMBER.value]

    for perm in Permission:
        assert is_owner_only_permission(perm) is (perm in OWNER_ONLY_PERMISSIONS)


def test_authorize_session_and_key_lanes_fail_closed():
    own_row = {
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
        "owner_user_id": _MEMBER_ID,
    }
    assigned_durable_row = {
        "created_via": "provisioned",
        "created_by": _OWNER_ID,
        "owner_user_id": _MEMBER_ID,
    }
    org_owned_row = {
        "created_via": "provisioned",
        "created_by": _MEMBER_ID,
        "owner_user_id": None,
    }
    other_row = {
        "created_via": "bootstrap",
        "created_by": _OTHER_MEMBER_ID,
        "owner_user_id": _OTHER_MEMBER_ID,
    }

    owner = Principal(user_id=_OWNER_ID, role=Role.OWNER.value)
    admin = Principal(user_id=_ADMIN_ID, role=Role.ADMIN.value)
    member = Principal(user_id=_MEMBER_ID, role=Role.MEMBER.value)

    # Owner holds every control-plane permission (target required on own-key mutations).
    for perm in CONTROL_PLANE_PERMISSIONS:
        if perm in OWN_KEY_MUTATION_PERMISSIONS:
            assert authorize(owner, perm, target=None) is False
            assert authorize(owner, perm, target={"owner_user_id": _OWNER_ID}) is True
        else:
            assert authorize(owner, perm) is True

    # Admin holds all non-owner-only control-plane permissions and NEVER owner-only ones.
    for perm in OWNER_ONLY_PERMISSIONS:
        assert authorize(admin, perm) is False
        assert authorize(member, perm) is False
    for perm in (CONTROL_PLANE_PERMISSIONS - OWNER_ONLY_PERMISSIONS - OWN_KEY_PERMISSIONS):
        assert authorize(admin, perm) is True

    # Member own-key slice: target is mandatory on mutations, holder must match user_id.
    assert authorize(member, Permission.ORG_READ) is True
    assert authorize(member, Permission.KEYS_MINT_OWN) is True
    assert authorize(member, Permission.KEYS_AUDIT_READ) is True
    assert authorize(member, Permission.KEYS_READ_OWN) is True
    assert authorize(member, Permission.KEYS_READ_OWN, target=own_row) is True
    assert authorize(member, Permission.KEYS_READ_OWN, target=other_row) is False

    for perm in OWN_KEY_MUTATION_PERMISSIONS:
        assert authorize(member, perm) is False  # fail-closed without target
        assert authorize(member, perm, target=own_row) is True
        assert authorize(member, perm, target=assigned_durable_row) is True
        assert authorize(member, perm, target=org_owned_row) is False
        assert authorize(member, perm, target=other_row) is False

    # Missing user_id fails closed on own-key permissions even for member role.
    anon_member = Principal(user_id=None, role=Role.MEMBER.value)
    for perm in OWN_KEY_PERMISSIONS:
        assert authorize(anon_member, perm, target=own_row) is False

    # Unknown / inactive roles and raw non-Permission strings always fail closed.
    for bad_role in (None, "", "guest", "superadmin", "OWNER"):
        bad = Principal(user_id=_MEMBER_ID, role=bad_role)
        for perm in Permission:
            assert authorize(bad, perm, target=own_row) is False
    assert authorize(owner, "org.delete") is False  # type: ignore[arg-type]

    # Key-authenticated lane.
    legacy_key = Principal(key_id="k-leg", scopes=frozenset(), legacy_full_access=True)
    keys_manage_key = Principal(
        key_id="k-km", scopes=frozenset({"keys:manage"}), legacy_full_access=False,
    )
    team_manage_key = Principal(
        key_id="k-tm", scopes=frozenset({"team:manage"}), legacy_full_access=False,
    )
    read_only_key = Principal(
        key_id="k-ro", scopes=frozenset({"graphs:read"}), legacy_full_access=False,
    )
    for perm in KEY_MANAGE_PERMISSIONS:
        assert authorize(legacy_key, perm) is True
        assert authorize(keys_manage_key, perm) is True
        assert authorize(team_manage_key, perm) is False
        assert authorize(read_only_key, perm) is False

    assert authorize(legacy_key, Permission.TEAM_MANAGE) is True
    assert authorize(team_manage_key, Permission.TEAM_MANAGE) is True
    assert authorize(read_only_key, Permission.TEAM_MANAGE) is False
    assert authorize(read_only_key, Permission.GRAPHS_READ) is True
    assert authorize(read_only_key, Permission.GRAPHS_DELETE) is False
    # Keys never pass session-only control-plane permissions.
    assert authorize(legacy_key, Permission.ORG_DELETE) is False
    assert authorize(legacy_key, Permission.MEMBERS_MANAGE) is False


def test_key_holder_user_id_separates_holder_from_minter():
    # Holder != minter (owner minted durable key assigned to member).
    assert key_holder_user_id({
        "created_via": "provisioned",
        "created_by": _OWNER_ID,
        "owner_user_id": _MEMBER_ID,
    }) == _MEMBER_ID

    # Org-owned durable key stays org-owned even if a member originally minted it.
    assert key_holder_user_id({
        "created_via": "provisioned",
        "created_by": _MEMBER_ID,
        "owner_user_id": None,
    }) is None
    assert key_holder_user_id({
        "created_via": "recovery",
        "created_by": _OWNER_ID,
        "owner_user_id": None,
    }) is None
    assert key_holder_user_id({
        "created_via": None,
        "created_by": _MEMBER_ID,
        "owner_user_id": None,
    }) is None

    # Bootstrap rows: explicit owner_user_id is authoritative (including explicit SQL NULL = org-owned);
    # absent owner_user_id (pre-migration drift / legacy node) falls back to created_by.
    assert key_holder_user_id({
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
        "owner_user_id": _MEMBER_ID,
    }) == _MEMBER_ID
    assert key_holder_user_id({
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
        "owner_user_id": _OTHER_MEMBER_ID,
    }) == _OTHER_MEMBER_ID
    assert key_holder_user_id({
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
        "owner_user_id": None,
    }) is None
    assert key_holder_user_id({
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
    }) == _MEMBER_ID

    # Non-user / empty sentinels never count as a holder.
    assert key_holder_user_id(None) is None
    assert key_holder_user_id({}) is None
    assert key_holder_user_id({
        "created_via": "bootstrap", "created_by": "api", "owner_user_id": "api",
    }) is None
    assert key_holder_user_id({
        "created_via": "bootstrap", "created_by": "", "owner_user_id": "",
    }) is None


def _extract_permission_attr(node: ast.AST) -> Permission | None:
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "Permission"
    ):
        return Permission[node.attr]
    return None


def _parse_hosted_api_gates(
    source: str | None = None,
) -> tuple[
    ast.Module,
    dict[str, tuple[str, str]],
    dict[str, list[tuple[str, set[Permission], set[Permission], int]]],
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
]:
    """Parse tortoise/hosted_api.py once into routes, per-function
    `(callee, session_perms, key_scopes, lineno)` gate invocations, and AST nodes."""
    text = HOSTED_API_PATH.read_text(encoding="utf-8") if source is None else source
    tree = ast.parse(text, filename=str(HOSTED_API_PATH))

    routes: dict[str, tuple[str, str]] = {}
    func_gate_calls: dict[
        str, list[tuple[str, set[Permission], set[Permission], int]]
    ] = {}
    func_nodes: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        func_nodes[node.name] = node
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "app"
                and dec.func.attr in {"get", "post", "put", "patch", "delete"}
                and dec.args
                and isinstance(dec.args[0], ast.Constant)
                and isinstance(dec.args[0].value, str)
            ):
                routes[node.name] = (dec.func.attr.upper(), dec.args[0].value)

        calls: list[tuple[str, set[Permission], set[Permission], int]] = []
        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue
            callee = (
                child.func.id if isinstance(child.func, ast.Name)
                else (child.func.attr if isinstance(child.func, ast.Attribute) else None)
            )
            if callee not in _GATE_HELPERS:
                continue
            session_perms: set[Permission] = set()
            key_scopes: set[Permission] = set()
            if callee == "_require_keys_manage":
                key_scopes.add(Permission.KEYS_MANAGE)
                for arg in child.args:
                    p = _extract_permission_attr(arg)
                    if p is not None:
                        session_perms.add(p)
                for kw in child.keywords:
                    p = _extract_permission_attr(kw.value)
                    if p is not None:
                        session_perms.add(p)
            elif callee == "_require_key_scope_or_session_permission":
                for kw in child.keywords:
                    p = _extract_permission_attr(kw.value)
                    if p is None:
                        continue
                    if kw.arg == "key_scope":
                        key_scopes.add(p)
                    else:
                        session_perms.add(p)
            elif callee == "authorize":
                for arg in child.args:
                    p = _extract_permission_attr(arg)
                    if p is None:
                        continue
                    if p in DATA_PLANE_SCOPES:
                        key_scopes.add(p)
                    else:
                        session_perms.add(p)
                for kw in child.keywords:
                    p = _extract_permission_attr(kw.value)
                    if p is None:
                        continue
                    if p in DATA_PLANE_SCOPES:
                        key_scopes.add(p)
                    else:
                        session_perms.add(p)
            else:
                for arg in child.args:
                    p = _extract_permission_attr(arg)
                    if p is not None:
                        session_perms.add(p)
                for kw in child.keywords:
                    p = _extract_permission_attr(kw.value)
                    if p is not None:
                        session_perms.add(p)
            calls.append((callee, session_perms, key_scopes, child.lineno))
        if calls:
            func_gate_calls[node.name] = calls

    return tree, routes, func_gate_calls, func_nodes


def _extract_permissions_in_stmts(stmts: list[ast.stmt]) -> set[Permission]:
    perms: set[Permission] = set()
    for stmt in stmts:
        for child in ast.walk(stmt):
            if not isinstance(child, ast.Call):
                continue
            for arg in child.args:
                p = _extract_permission_attr(arg)
                if p is not None:
                    perms.add(p)
            for kw in child.keywords:
                p = _extract_permission_attr(kw.value)
                if p is not None:
                    perms.add(p)
    return perms


def _assert_session_key_operations_per_backend(
    func_nodes: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    by_key: dict[tuple[str, str | None], SurfacePermission],
) -> None:
    """Assert each POST /v1/session/key operation (bootstrap, recovery, replace)
    maps to its exact declared permission in EVERY backend (registry + Supabase)."""
    boot_perm = by_key[("session_key", "bootstrap")].permission
    rec_perm = by_key[("session_key", "recovery")].permission
    rep_perm = by_key[("session_key", "replace")].permission

    for backend_fn in ("session_key", "_session_key_supabase"):
        fn_node = func_nodes[backend_fn]
        matched_branches = 0
        for node in ast.walk(fn_node):
            if not isinstance(node, ast.If):
                continue
            test = node.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "purpose"
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "recovery"
            ):
                rec_observed = _extract_permissions_in_stmts(node.body)
                boot_observed = _extract_permissions_in_stmts(node.orelse)
                if not rec_observed and not boot_observed:
                    continue
                matched_branches += 1
                assert rec_observed == {rec_perm}, (
                    f"{backend_fn} recovery branch permission drift: "
                    f"observed={rec_observed}, declared={{{rec_perm}}}"
                )
                assert boot_observed == {boot_perm}, (
                    f"{backend_fn} bootstrap branch permission drift: "
                    f"observed={boot_observed}, declared={{{boot_perm}}}"
                )
        assert matched_branches == 1, (
            f"{backend_fn} expected 1 permission-dispatch `if purpose == 'recovery'`, "
            f"found {matched_branches}"
        )

    rep_observed = _extract_permissions_in_stmts(func_nodes["_resolve_replace_target"].body)
    assert rep_observed == {rep_perm}, (
        f"_resolve_replace_target replace permission drift: "
        f"observed={rep_observed}, declared={{{rep_perm}}}"
    )

    # Also verify each backend's `if replace_key_id is not None:` block routes
    # exclusively through `_resolve_replace_target` with zero extra inline gates.
    for backend_fn in ("session_key", "_session_key_supabase"):
        fn_node = func_nodes[backend_fn]
        replace_blocks = 0
        for node in ast.walk(fn_node):
            if not isinstance(node, ast.If):
                continue
            test = node.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "replace_key_id"
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.IsNot)
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value is None
            ):
                replace_blocks += 1
                calls_resolver = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Name)
                    and c.func.id == "_resolve_replace_target"
                    for stmt in node.body
                    for c in ast.walk(stmt)
                )
                assert calls_resolver, (
                    f"{backend_fn} replace_key_id branch must call _resolve_replace_target"
                )
                gate_names = sorted({
                    (c.func.id if isinstance(c.func, ast.Name) else c.func.attr)
                    for stmt in node.body
                    for c in ast.walk(stmt)
                    if isinstance(c, ast.Call)
                    and (
                        (isinstance(c.func, ast.Name) and c.func.id in _GATE_HELPERS)
                        or (
                            isinstance(c.func, ast.Attribute)
                            and c.func.attr in _GATE_HELPERS
                        )
                    )
                })
                assert not gate_names, (
                    f"{backend_fn} replace_key_id branch extra gate drift: "
                    f"{gate_names}"
                )
        assert replace_blocks == 1, (
            f"{backend_fn} expected 1 `if replace_key_id is not None:` branch, "
            f"found {replace_blocks}"
        )


def _assert_no_raw_role_comparisons(
    tree: ast.Module,
) -> set[tuple[str | None, tuple[str, ...]]]:
    """Assert no raw role comparison outside _NON_GATE_ROLE_COMPARISONS; return
    the allowlist entries actually observed."""
    parent_map: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[child] = parent

    def _enclosing_fn(node: ast.AST) -> str | None:
        cur = node
        while cur in parent_map:
            cur = parent_map[cur]
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return cur.name
        return None

    def _role_literals(node: ast.AST) -> set[str]:
        found: set[str] = set()
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
        elif isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            for elt in node.elts:
                found |= _role_literals(elt)
        elif isinstance(node, ast.Attribute):
            if node.attr == "value":
                found |= _role_literals(node.value)
            elif isinstance(node.value, ast.Name) and node.value.id == "Role":
                found.add(node.attr.lower())
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            found |= _role_literals(node.func.value)
        return found

    role_literals = {"owner", "admin", "member"}
    used_allowed: set[tuple[str | None, tuple[str, ...]]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        literals = _role_literals(node.left)
        for comp in node.comparators:
            literals |= _role_literals(comp)
        hit = literals & role_literals
        if not hit:
            continue
        key = (_enclosing_fn(node), tuple(sorted(hit)))
        assert key in _NON_GATE_ROLE_COMPARISONS, (
            f"Raw role comparison on {HOSTED_API_PATH}:{node.lineno} "
            f"(in {key[0]}) — route through "
            "tortoise.team_permissions.authorize instead."
        )
        used_allowed.add(key)
    return used_allowed


def test_ast_validator_rejects_raw_role_comparisons():
    for source in (
        "def f(role):\n    return role == Role.OWNER.value\n",
        "def f(role):\n    return Role.ADMIN.value in (role,)\n",
        "def f(role):\n    return role not in ('owner', 'admin')\n",
        "def f(role):\n    return role == 'member'\n",
    ):
        with pytest.raises(AssertionError, match="Raw role comparison"):
            _assert_no_raw_role_comparisons(ast.parse(source))


def _assert_surface_table_matches_hosted_api(
    surfaces: tuple[SurfacePermission, ...],
    *,
    source: str | None = None,
) -> None:
    tree, routes, func_gate_calls, func_nodes = _parse_hosted_api_gates(source=source)

    # 1. No raw role comparison anywhere in hosted_api.py outside the explicit
    #    non-gate allowlist (input validation / owner protection / classification).
    used_allowed = _assert_no_raw_role_comparisons(tree)
    assert used_allowed == _NON_GATE_ROLE_COMPARISONS, (
        "stale _NON_GATE_ROLE_COMPARISONS entry: one of the allowlisted raw "
        "role comparisons no longer exists — remove it from the allowlist"
    )

    # 2. Every (handler, operation) key is unique and matches a real route (method + path).
    by_key: dict[tuple[str, str | None], SurfacePermission] = {}
    by_handler: dict[str, list[SurfacePermission]] = {}
    for entry in surfaces:
        key = (entry.handler, entry.operation)
        assert key not in by_key, f"Duplicate surface key: {key}"
        by_key[key] = entry
        by_handler.setdefault(entry.handler, []).append(entry)
        assert entry.handler in routes, (
            f"Unknown handler in SURFACE_PERMISSIONS: {entry.handler}"
        )
        method, path = routes[entry.handler]
        assert (method, path) == (entry.method, entry.path), (
            f"Surface drift for {entry.handler}: table=({entry.method} {entry.path}) "
            f"!= code=({method} {path})"
        )

    # 3. Every route/helper invoking a control-plane gate is declared in surfaces
    #    and passes an explicit Permission.* enum matching BOTH session permissions
    #    and key capabilities independently.
    route_session_perms: dict[str, set[Permission]] = {}
    route_key_scopes: dict[str, set[Permission]] = {}
    for func_name, calls in func_gate_calls.items():
        if func_name in _INTERNAL_AUTH_HELPERS:
            continue
        if func_name in _HELPER_TO_ROUTES:
            target_routes = _HELPER_TO_ROUTES[func_name]
        else:
            assert func_name in by_handler, (
                f"Unregistered control-plane gated handler {func_name!r} — "
                "add it to tortoise.team_permissions.SURFACE_PERMISSIONS."
            )
            target_routes = {func_name}
        for callee, s_perms, k_scopes, lineno in calls:
            assert s_perms or k_scopes, (
                f"{func_name}:{lineno} calls {callee}() without an explicit "
                "Permission.* argument."
            )
            for route_name in target_routes:
                route_session_perms.setdefault(route_name, set()).update(s_perms)
                route_key_scopes.setdefault(route_name, set()).update(k_scopes)

    for handler_name, entries in by_handler.items():
        declared_session = {e.permission for e in entries} | {
            e.own_permission for e in entries if e.own_permission is not None
        }
        declared_keys = {
            e.key_scope for e in entries if e.key_scope is not None
        }
        if handler_name == "org_info":
            assert declared_keys == set()
            assert authorize(
                Principal(user_id=_MEMBER_ID, role=Role.MEMBER.value),
                entries[0].permission,
            )
            continue
        observed_session = route_session_perms.get(handler_name, set())
        observed_keys = route_key_scopes.get(handler_name, set())
        assert observed_session == declared_session, (
            f"Session permission drift for {handler_name}: "
            f"observed={observed_session}, declared={declared_session}"
        )
        assert observed_keys == declared_keys, (
            f"Key-scope capability drift for {handler_name}: "
            f"observed={observed_keys}, declared={declared_keys}"
        )

    # 3b. Per-operation + per-backend verification for multi-operation session_key.
    _assert_session_key_operations_per_backend(func_nodes, by_key)

    # 4. Surface -> permission -> role-bundle truth table check per declared operation.
    owner = Principal(user_id=_OWNER_ID, role=Role.OWNER.value)
    admin = Principal(user_id=_ADMIN_ID, role=Role.ADMIN.value)
    member = Principal(user_id=_MEMBER_ID, role=Role.MEMBER.value)
    for entry in surfaces:
        target_for_owner = (
            {"owner_user_id": _OWNER_ID}
            if entry.permission in OWN_KEY_MUTATION_PERMISSIONS else None
        )
        target_for_admin = (
            {"owner_user_id": _ADMIN_ID}
            if entry.permission in OWN_KEY_MUTATION_PERMISSIONS else None
        )
        target_for_member = (
            {"owner_user_id": _MEMBER_ID}
            if entry.permission in OWN_KEY_MUTATION_PERMISSIONS else None
        )
        assert authorize(owner, entry.permission, target=target_for_owner) is True
        if entry.permission in OWNER_ONLY_PERMISSIONS:
            assert authorize(admin, entry.permission) is False
            assert authorize(member, entry.permission) is False
        elif entry.permission in (
            Permission.ORG_READ,
            Permission.KEYS_MINT_OWN,
            Permission.KEYS_ROTATE_OWN,
        ):
            assert authorize(admin, entry.permission, target=target_for_admin) is True
            assert authorize(member, entry.permission, target=target_for_member) is True
            if entry.permission in OWN_KEY_MUTATION_PERMISSIONS:
                assert authorize(member, entry.permission, target=None) is False
        else:
            assert authorize(admin, entry.permission) is True
            assert authorize(member, entry.permission) is False


def test_surface_permission_table_matches_hosted_api_ast():
    assert len(SURFACE_PERMISSIONS) == len(SURFACE_BY_KEY)
    assert ("session_key", "bootstrap") in SURFACE_BY_KEY
    assert ("session_key", "recovery") in SURFACE_BY_KEY
    assert ("session_key", "replace") in SURFACE_BY_KEY
    assert len(SURFACES_BY_HANDLER["session_key"]) == 3
    _assert_surface_table_matches_hosted_api(SURFACE_PERMISSIONS)


def test_ast_validator_rejects_mismatched_key_scope_declaration():
    mutated = tuple(
        dataclasses.replace(entry, key_scope=Permission.GRAPHS_CREATE)
        if entry.handler == "create_api_key" else entry
        for entry in SURFACE_PERMISSIONS
    )
    with pytest.raises(AssertionError, match="Key-scope capability drift for create_api_key"):
        _assert_surface_table_matches_hosted_api(mutated)


def test_ast_validator_rejects_swapped_operation_or_backend_drift():
    # 1. Swapping bootstrap and recovery permissions in SURFACE_PERMISSIONS must fail.
    swapped = tuple(
        dataclasses.replace(entry, permission=Permission.KEYS_RECOVER_ANY)
        if (entry.handler, entry.operation) == ("session_key", "bootstrap")
        else (
            dataclasses.replace(entry, permission=Permission.KEYS_MINT_OWN)
            if (entry.handler, entry.operation) == ("session_key", "recovery")
            else entry
        )
        for entry in SURFACE_PERMISSIONS
    )
    with pytest.raises(AssertionError, match=r"session_key (recovery|bootstrap) branch permission drift"):
        _assert_surface_table_matches_hosted_api(swapped)

    # 2. Mutating ONLY the registry bootstrap branch while Supabase stays valid must fail.
    original = HOSTED_API_PATH.read_text(encoding="utf-8")
    mutated_src = original.replace(
        "        Principal(user_id=user_id, role=membership[0][0]),\n"
        "        Permission.KEYS_MINT_OWN,",
        "        Principal(user_id=user_id, role=membership[0][0]),\n"
        "        Permission.KEYS_RECOVER_ANY,",
        1,
    )
    assert mutated_src != original
    with pytest.raises(AssertionError, match="session_key bootstrap branch permission drift"):
        _assert_surface_table_matches_hosted_api(SURFACE_PERMISSIONS, source=mutated_src)

    # 3. Adding an extra gate call (even with the declared permission) or
    #    bypassing _resolve_replace_target in ONLY ONE backend's replace_key_id
    #    branch must fail, with the offending backend named. Edit within each
    #    function's AST line range so the two identical blocks cannot collide.
    def _mutate_in_backend(src: str, backend_fn: str, old: str, new: str) -> str:
        node = next(
            n for n in ast.parse(src).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == backend_fn
        )
        lines = src.splitlines(keepends=True)
        start, end = node.lineno - 1, node.end_lineno
        segment = "".join(lines[start:end])
        assert old in segment, f"pattern not found in {backend_fn}"
        segment = segment.replace(old, new, 1)
        return "".join(lines[:start]) + segment + "".join(lines[end:])

    replace_anchor = (
        "    if replace_key_id is not None:\n"
        "        replace_target = await _resolve_replace_target(tid, replace_key_id, user_id)"
    )
    for backend_fn in ("session_key", "_session_key_supabase"):
        mutated_extra = _mutate_in_backend(
            original, backend_fn, replace_anchor,
            "    if replace_key_id is not None:\n"
            "        await _require_owner_admin(user_id, tid, permission=Permission.KEYS_ROTATE_OWN)\n"
            "        replace_target = await _resolve_replace_target(tid, replace_key_id, user_id)",
        )
        assert mutated_extra != original
        with pytest.raises(
            AssertionError,
            match=f"{backend_fn} replace_key_id branch extra gate drift",
        ):
            _assert_surface_table_matches_hosted_api(SURFACE_PERMISSIONS, source=mutated_extra)

        mutated_bypass = _mutate_in_backend(
            original, backend_fn, replace_anchor,
            "    if replace_key_id is not None:\n        replace_target = None",
        )
        assert mutated_bypass != original
        with pytest.raises(
            AssertionError,
            match=f"{backend_fn} replace_key_id branch must call _resolve_replace_target",
        ):
            _assert_surface_table_matches_hosted_api(SURFACE_PERMISSIONS, source=mutated_bypass)


def test_migration_20261227010000_owner_user_id_contract():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    guard_match = re.search(
        r"IF NOT EXISTS\s*\(.*?information_schema\.columns.*?column_name\s*=\s*'owner_user_id'.*?\)\s*THEN(.*?)END IF;",
        sql,
        re.DOTALL | re.IGNORECASE,
    )
    assert guard_match is not None, (
        "owner_user_id ADD COLUMN and legacy backfill must be gated on first creation "
        "so migration replay cannot overwrite explicit SQL NULL holders"
    )
    guarded_block = guard_match.group(1)
    assert "ADD COLUMN owner_user_id text" in guarded_block
    assert "UPDATE public.api_keys" in guarded_block
    assert "SET owner_user_id = created_by" in guarded_block
    assert "created_via = 'bootstrap'" in guarded_block
    assert "created_by <> 'api'" in guarded_block
    # Ensure no unguarded backfill UPDATE exists outside the first-creation block.
    outside_guard = sql[:guard_match.start()] + sql[guard_match.end():]
    assert "SET owner_user_id = created_by" not in outside_guard
    assert "idx_api_keys_org_owner_user_id" in sql
    assert "CREATE OR REPLACE FUNCTION public.session_key_mint(" in sql
    assert "CASE WHEN p_purpose = 'bootstrap' THEN p_user_id ELSE NULL END" in sql
    assert "REVOKE ALL ON FUNCTION public.session_key_mint(" in sql
    assert "GRANT EXECUTE ON FUNCTION public.session_key_mint(" in sql
    assert "TO service_role;" in sql


def test_supabase_control_owner_user_id_drift_ladder():
    cp = FakeControlPlane(missing_columns={"api_keys": {"owner_user_id"}})
    cp.tables.setdefault("api_keys", []).extend([
        {
            "id": "k-boot-drift",
            "org_id": _ORG_ID,
            "key_prefix": "tt_boot01",
            "created_via": "bootstrap",
            "created_by": _MEMBER_ID,
            "created_at": "2026-12-27T00:00:00Z",
            "revoked_at": None,
            "expires_at": _FAR_FUTURE,
            "enabled": True,
            "scopes": [],
            "delegation_depth": None,
            "graph_id": None,
            "created_by_key_id": None,
            "read_scope_mode": "selected",
            "read_graph_ids": ["g_alpha"],
        },
        {
            "id": "k-dur-drift",
            "org_id": _ORG_ID,
            "key_prefix": "tt_dur001",
            "created_via": "provisioned",
            "created_by": _MEMBER_ID,
            "created_at": "2026-12-27T00:00:01Z",
            "revoked_at": None,
            "expires_at": None,
            "enabled": True,
            "scopes": [],
            "delegation_depth": None,
            "graph_id": None,
            "created_by_key_id": None,
            "read_scope_mode": "all",
            "read_graph_ids": [],
        },
    ])

    boot = api_key_by_id(cp, "k-boot-drift")
    assert boot is not None
    assert "owner_user_id" not in boot
    # #17316 asymmetric columns remain intact when only owner_user_id drifts.
    assert boot["read_scope_mode"] == "selected"
    assert boot["read_graph_ids"] == ["g_alpha"]
    assert key_holder_user_id(boot) == _MEMBER_ID

    listed = org_api_keys(cp, _ORG_ID)
    by_id = {row["id"]: row for row in listed}
    assert key_holder_user_id(by_id["k-boot-drift"]) == _MEMBER_ID
    assert key_holder_user_id(by_id["k-dur-drift"]) is None

    # Non-drift error (HTTP 500) must still fail closed.
    class _BrokenCP:
        def query(self, *args, **kwargs):
            raise RuntimeError("Supabase control-plane query failed (api_keys): HTTP 500")

    with pytest.raises(RuntimeError, match="HTTP 500"):
        api_key_by_id(_BrokenCP(), "k-boot-drift")


def test_fake_control_plane_session_key_mint_stamps_owner_user_id():
    cp = FakeControlPlane()
    cp.tables.setdefault("organizations", []).append({
        "id": _ORG_ID, "name": "Acme", "tier": "team", "suspended_at": None,
    })

    cp.rpc("session_key_mint", {
        "p_org_id": _ORG_ID,
        "p_user_id": _MEMBER_ID,
        "p_purpose": "bootstrap",
        "p_key_id": "k-rpc-boot",
        "p_lookup_hash": "lh-boot",
        "p_key_prefix": "tt_rpc001",
        "p_created_at": "2026-12-27T00:00:00+00:00",
        "p_expires_at": _FAR_FUTURE,
        "p_max_api_keys": 5,
        "p_bootstrap_cap": 3,
    })
    cp.rpc("session_key_mint", {
        "p_org_id": _ORG_ID,
        "p_user_id": _OWNER_ID,
        "p_purpose": "recovery",
        "p_key_id": "k-rpc-rec",
        "p_lookup_hash": "lh-rec",
        "p_key_prefix": "tt_rpc002",
        "p_created_at": "2026-12-27T00:00:01+00:00",
        "p_expires_at": None,
        "p_max_api_keys": 5,
        "p_bootstrap_cap": 3,
    })

    rows = {r["id"]: r for r in cp.tables["api_keys"]}
    assert rows["k-rpc-boot"]["owner_user_id"] == _MEMBER_ID
    assert rows["k-rpc-rec"]["owner_user_id"] is None


def test_end_to_end_owner_user_id_holder_and_strict_owner_gates(monkeypatch):
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://perm-8692.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test")
    cp = FakeControlPlane({
        "organizations": [{
            "id": _ORG_ID,
            "name": "Acme",
            "tier": "team",
            "graph_name": f"org_{_ORG_ID}",
            "suspended_at": None,
            "deleted_at": None,
        }],
        "org_memberships": [
            {"org_id": _ORG_ID, "user_id": _OWNER_ID, "role": "owner", "status": "active"},
            {"org_id": _ORG_ID, "user_id": _ADMIN_ID, "role": "admin", "status": "active"},
            {"org_id": _ORG_ID, "user_id": _MEMBER_ID, "role": "member", "status": "active"},
            {"org_id": _ORG_ID, "user_id": _OTHER_MEMBER_ID, "role": "member", "status": "active"},
        ],
        # Owner-assigned durable key (holder != minter) + org-owned durable key minted by member.
        "api_keys": [
            {
                "id": "k-assigned-durable",
                "org_id": _ORG_ID,
                "key_prefix": "tt_asgn01",
                "lookup_hash": "lh-assigned",
                "created_via": "provisioned",
                "created_by": _OWNER_ID,
                "owner_user_id": _MEMBER_ID,
                "created_at": "2026-12-27T00:00:00+00:00",
                "revoked_at": None,
                "expires_at": _FAR_FUTURE,
                "enabled": True,
                "name": "Member Assigned Key",
                "scopes": ["graphs:read"],
                "delegation_depth": None,
                "graph_id": None,
                "created_by_key_id": None,
                "read_scope_mode": "legacy",
                "read_graph_ids": [],
            },
            {
                "id": "k-org-owned-by-member-minter",
                "org_id": _ORG_ID,
                "key_prefix": "tt_org001",
                "lookup_hash": "lh-org-owned",
                "created_via": "provisioned",
                "created_by": _MEMBER_ID,
                "owner_user_id": None,
                "created_at": "2026-12-27T00:00:01+00:00",
                "revoked_at": None,
                "expires_at": _FAR_FUTURE,
                "enabled": True,
                "name": "Shared Org Key",
                "scopes": [],
                "delegation_depth": None,
                "graph_id": None,
                "created_by_key_id": None,
                "read_scope_mode": "legacy",
                "read_graph_ids": [],
            },
        ],
        "invitations": [],
        "abuse_events": [],
    })

    import tortoise.supabase_control as sb_ctrl

    monkeypatch.setattr(sb_ctrl, "get_control_plane", lambda: cp)

    acting_user = {"user_id": _MEMBER_ID, "email": "member@example.com"}
    acting_org = {
        "org_id": _ORG_ID,
        "tier": "team",
        "session_user_id": _MEMBER_ID,
    }
    monkeypatch.setitem(
        hosted_api.app.dependency_overrides,
        hosted_api.get_current_user,
        lambda: dict(acting_user),
    )
    monkeypatch.setitem(
        hosted_api.app.dependency_overrides,
        hosted_api.get_current_org_session,
        lambda: dict(acting_org),
    )

    client = TestClient(hosted_api.app)

    # 1. Holding member can disable/enable their owner-assigned durable key (KEYS_TOGGLE_OWN).
    r = client.patch(
        "/v1/team/keys/k-assigned-durable",
        json={"enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False

    # Rename / scope edits on own key remain refused with POLICY A 403.
    r_name = client.patch(
        "/v1/team/keys/k-assigned-durable",
        json={"name": "Nope"},
    )
    assert r_name.status_code == 403
    assert r_name.json()["detail"] == "Requires owner or admin role in team"

    # 2. Replacing a durable assigned key via POST /v1/session/key MUST fail closed 403
    #    (cannot exchange a scoped durable key for a 24h unscoped bootstrap key).
    r_replace = client.post(
        "/v1/session/key",
        json={"purpose": "bootstrap", "replace_key_id": "k-assigned-durable"},
    )
    assert r_replace.status_code == 403, r_replace.text
    assert r_replace.json()["detail"] == "Not your API key"

    # 2b. Plain bootstrap mint stays member-open via KEYS_MINT_OWN and stamps owner_user_id.
    r_boot = client.post("/v1/session/key", json={"purpose": "bootstrap"})
    assert r_boot.status_code == 200, r_boot.text
    boot_rows = [
        k for k in cp.tables["api_keys"]
        if k.get("created_via") == "bootstrap" and k.get("created_by") == _MEMBER_ID
    ]
    assert len(boot_rows) == 1
    assert boot_rows[0]["owner_user_id"] == _MEMBER_ID

    # 3. Org-owned durable key (owner_user_id=None) AND explicit-NULL bootstrap key
    #    are both refused 403 for their minter (NULL = org-owned, never widens to created_by).
    cp.tables["api_keys"].append({
        "id": "k-bootstrap-explicit-null-owner",
        "org_id": _ORG_ID,
        "key_prefix": "tt_null01",
        "lookup_hash": "lh-null-owner",
        "created_via": "bootstrap",
        "created_by": _MEMBER_ID,
        "owner_user_id": None,
        "created_at": "2026-12-27T00:00:02+00:00",
        "revoked_at": None,
        "expires_at": _FAR_FUTURE,
        "enabled": True,
        "name": None,
        "scopes": [],
        "delegation_depth": None,
        "graph_id": None,
        "created_by_key_id": None,
        "read_scope_mode": "legacy",
        "read_graph_ids": [],
    })
    r_boot_null = client.patch(
        "/v1/team/keys/k-bootstrap-explicit-null-owner",
        json={"enabled": False},
    )
    assert r_boot_null.status_code == 403
    assert r_boot_null.json()["detail"] == "Requires owner or admin role in team"

    r_org_owned = client.patch(
        "/v1/team/keys/k-org-owned-by-member-minter",
        json={"enabled": False},
    )
    assert r_org_owned.status_code == 403
    assert r_org_owned.json()["detail"] == "Requires owner or admin role in team"

    # 4. Another member gets byte-identical 403 on k-assigned-durable.
    acting_user["user_id"] = _OTHER_MEMBER_ID
    r_other = client.patch(
        "/v1/team/keys/k-assigned-durable",
        json={"enabled": True},
    )
    assert r_other.status_code == 403
    assert r_other.json()["detail"] == "Requires owner or admin role in team"

    # 5. GET /v1/team/keys exposes owner_user_id distinct from created_by.
    r_list = client.get("/v1/team/keys")
    assert r_list.status_code == 200, r_list.text
    by_id = {k["id"]: k for k in r_list.json()["keys"]}
    assert by_id["k-assigned-durable"]["created_by"] == _OWNER_ID
    assert by_id["k-assigned-durable"]["owner_user_id"] == _MEMBER_ID
    assert by_id["k-org-owned-by-member-minter"]["created_by"] == _MEMBER_ID
    assert by_id["k-org-owned-by-member-minter"]["owner_user_id"] is None
    assert by_id["k-bootstrap-explicit-null-owner"]["created_by"] == _MEMBER_ID
    assert by_id["k-bootstrap-explicit-null-owner"]["owner_user_id"] is None

    # 6. Strict _require_owner: owner allowed on ORG_EXPORT/ORG_IMPORT/ORG_DELETE;
    #    admin refused; non-owner-only permission fails closed even for owner.
    for perm in OWNER_ONLY_PERMISSIONS:
        res = asyncio.run(
            hosted_api._require_owner(_OWNER_ID, _ORG_ID, permission=perm)
        )
        assert res == {"org_id": _ORG_ID, "role": "owner"}
        with pytest.raises(HTTPException) as exc_admin:
            asyncio.run(
                hosted_api._require_owner(_ADMIN_ID, _ORG_ID, permission=perm)
            )
        assert exc_admin.value.status_code == 403
        assert exc_admin.value.detail == "Requires owner role in team"

    with pytest.raises(HTTPException) as exc_bad_perm:
        asyncio.run(
            hosted_api._require_owner(
                _OWNER_ID, _ORG_ID, permission=Permission.TEAM_SETTINGS
            )
        )
    assert exc_bad_perm.value.status_code == 403
    assert exc_bad_perm.value.detail == "Requires owner role in team"
