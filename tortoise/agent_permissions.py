"""Agent principal policy: User ∩ Agent effective capabilities and graph scope (#17583).

An agent credential (an OAuth 2.1 access token or a user-owned API key with
``api_keys.owner_user_id`` set) never exceeds the human it acts for. Every
request resolves BOTH:

  * the owning human's LIVE organization membership, role capabilities, and
    accessible graphs (never cached in the token), and
  * the agent credential's granted capability ceiling (per action and per
    graph, from the OAuth consent matrix / API-key scopes / agent grant row).

Effective capabilities are the intersection. Removing the human from the org,
downgrading their role, or removing their access to a graph therefore narrows
(or rejects) every connected agent on the very next request, without waiting
for a token to expire.

The four symmetric consent columns map to five flat capability actions:
``read``, ``write``, ``delete``, ``share_internal``, ``share_external``.
OAuth scope tokens are ``mcp:read`` / ``mcp:write`` / ``mcp:delete`` /
``mcp:share_internal`` / ``mcp:share_external`` (the legacy ``mcp`` umbrella
stays accepted and expands to read + write + delete, never share). Internal
capability scope tokens used by the REST/MCP gates are the existing
``graphs:read`` / ``graphs:write`` vocabulary plus the additive
``graphs:delete_content`` / ``graphs:share_internal`` /
``graphs:share_external``. ``graphs:delete`` stays the graph-lifecycle
escalation scope and is deliberately NOT reused for content deletion.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger("tortoise.agent_permissions")

#: Canonical action names (the four symmetric consent columns, Share split in two).
ACTIONS: tuple[str, ...] = (
    "read",
    "write",
    "delete",
    "share_internal",
    "share_external",
)
ACTION_SET: frozenset[str] = frozenset(ACTIONS)

#: Default agent ceiling when a credential carries only the legacy umbrella scope.
DEFAULT_AGENT_ACTIONS: frozenset[str] = frozenset({"read", "write", "delete"})

#: OAuth 2.1 scope token ↔ capability action.
OAUTH_SCOPE_TO_ACTION: dict[str, str] = {
    "mcp:read": "read",
    "mcp:write": "write",
    "mcp:delete": "delete",
    "mcp:share_internal": "share_internal",
    "mcp:share_external": "share_external",
}
ACTION_TO_OAUTH_SCOPE: dict[str, str] = {
    action: scope for scope, action in OAUTH_SCOPE_TO_ACTION.items()
}
#: Accepted OAuth scope tokens beyond the legacy ``mcp`` / ``offline_access``.
OAUTH_GRANULAR_SCOPES: tuple[str, ...] = tuple(OAUTH_SCOPE_TO_ACTION)

#: Internal capability scope vocabulary (used by REST `_require_scope` / MCP gates).
API_SCOPE_TO_ACTION: dict[str, str] = {
    "graphs:read": "read",
    "graphs:write": "write",
    "graphs:delete_content": "delete",
    "graphs:share_internal": "share_internal",
    "graphs:share_external": "share_external",
}
ACTION_TO_API_SCOPE: dict[str, str] = {
    action: scope for scope, action in API_SCOPE_TO_ACTION.items()
}
DATA_ACTION_API_SCOPES: frozenset[str] = frozenset(API_SCOPE_TO_ACTION)

#: The legacy umbrella OAuth scope (backward compatible: read + write + delete).
LEGACY_OAUTH_SCOPE = "mcp"
OFFLINE_SCOPE = "offline_access"

#: Role → data-plane capability bundles. ``viewer`` is a read-only role;
#: an unknown or inactive role fails closed to an EMPTY bundle.
_ROLE_ACTIONS: dict[str, frozenset[str]] = {
    "owner": frozenset(ACTIONS),
    "admin": frozenset(ACTIONS),
    "member": frozenset({"read", "write", "delete", "share_internal"}),
    "viewer": frozenset({"read"}),
}


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def normalize_actions(values: Iterable[Any], *,
                      imply_read: bool = True) -> tuple[str, ...]:
    """Validate + canonicalize an action list (fail-closed on unknown names)."""
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError("actions must be a list of action names")
    out: set[str] = set()
    for value in values:
        if not isinstance(value, str) or value not in ACTION_SET:
            raise ValueError(f"unknown action: {value!r}")
        out.add(value)
    if imply_read and "write" in out:
        # Write implies read at the CAPABILITY level (the flat vocabulary's
        # long-standing rule). Per-graph matrices keep read explicit (an
        # asymmetric key can write a graph it may not read).
        out.add("read")
    return tuple(a for a in ACTIONS if a in out)


def user_actions_for_role(role: Any) -> frozenset[str]:
    """The owning human's live data-plane capabilities for an active role."""
    if not isinstance(role, str) or not role:
        return frozenset()
    return _ROLE_ACTIONS.get(role.strip().lower(), frozenset())


def actions_from_oauth_scope(scope: Any) -> frozenset[str]:
    """Capabilities carried by an OAuth ``scope`` string.

    * granular ``mcp:*`` tokens → exactly those actions (write implies read;
      delete is NOT implied by write when the credential is granular — the
      consent matrix's Delete checkbox is what emits ``mcp:delete``);
    * legacy bare ``mcp`` (no granular token) → read + write + delete;
    * unknown-only / blank scope → fail closed (empty set).
    """
    if not isinstance(scope, str):
        return frozenset()
    tokens = [t for t in scope.split() if t and t != OFFLINE_SCOPE]
    granular: set[str] = set()
    has_granular = False
    has_legacy = False
    for token in tokens:
        action = OAUTH_SCOPE_TO_ACTION.get(token)
        if action is not None:
            has_granular = True
            granular.add(action)
        elif token == LEGACY_OAUTH_SCOPE:
            has_legacy = True
    if has_granular:
        if "write" in granular:
            granular.add("read")
        return frozenset(granular)
    if has_legacy:
        return DEFAULT_AGENT_ACTIONS
    return frozenset()


def oauth_scope_for_actions(actions: Iterable[str],
                            *, keep_offline: bool = False) -> str:
    """Render canonical granular OAuth scope tokens for *actions*."""
    normalized = normalize_actions(actions)
    parts = [ACTION_TO_OAUTH_SCOPE[a] for a in normalized]
    if keep_offline:
        parts.append(OFFLINE_SCOPE)
    return " ".join(parts)


def actions_from_api_scopes(
    scopes: Any, *, legacy_full_access: bool = False
) -> frozenset[str]:
    """Capabilities carried by an API key's flat ``scopes`` jsonb array.

    A legacy full-access key (delegation NULL + empty scopes) carries the
    agent default (read + write + delete, share OFF); a minted key with empty
    scopes is a no-op, never full access. ``graphs:write`` keeps its historical
    meaning: it also permits content
    deletion unless an agent grant overlay carries an explicit narrower set.
    """
    if legacy_full_access:
        return DEFAULT_AGENT_ACTIONS
    if not scopes:
        return frozenset()
    if not isinstance(scopes, (list, tuple)) or any(
            not isinstance(s, str) for s in scopes):
        return frozenset()
    out: set[str] = set()
    for token in scopes:
        action = API_SCOPE_TO_ACTION.get(token)
        if action is not None:
            out.add(action)
    if "graphs:write" in scopes:
        # Backward-compatible: before the Delete column existed, every delete
        # route gated on graphs:write.
        out.update({"read", "write", "delete"})
    if "write" in out:
        out.add("read")
    return frozenset(out)


def api_scopes_for_actions(actions: Iterable[str]) -> list[str]:
    """Canonical internal capability scope tokens for *actions*."""
    normalized = normalize_actions(actions)
    return [ACTION_TO_API_SCOPE[a] for a in normalized]


def empty_graph_scope() -> dict:
    return {"mode": "selected", "graphs": {}}


def normalize_graph_scope(raw: Any) -> dict:
    """Validate a graph-scope matrix payload (fail-closed).

    ``{"mode": "all"}``           — every graph the user can access.
    ``{"mode": "selected", "graphs": {gid: [actions...]}}`` — explicit set.
    ``None`` normalizes to ``{"mode": "all"}`` (legacy/back-compat).
    """
    if raw is None:
        return {"mode": "all"}
    if not isinstance(raw, Mapping):
        raise ValueError("graph_scope must be an object")
    mode = raw.get("mode", "selected" if "graphs" in raw else "all")
    if mode == "all":
        if raw.get("graphs") or "spaces" in raw:
            raise ValueError("graph_scope mode 'all' must not carry a graphs map")
        return {"mode": "all"}
    if mode != "selected":
        raise ValueError(f"unknown graph_scope mode: {mode!r}")
    graphs_raw = raw.get("graphs")
    if not isinstance(graphs_raw, Mapping):
        raise ValueError("graph_scope.graphs must be an object")
    graphs: dict[str, list[str]] = {}
    for gid, actions in graphs_raw.items():
        if not isinstance(gid, str) or not gid or gid == "default":
            raise ValueError(f"invalid graph id in graph_scope: {gid!r}")
        if isinstance(actions, Mapping):
            actions = [a for a, on in actions.items() if on]
        try:
            normalized = normalize_actions(actions, imply_read=False)
        except ValueError as exc:
            raise ValueError(f"graph_scope[{gid}]: {exc}") from exc
        if normalized:
            graphs[gid] = list(normalized)
    result: dict = {"mode": "selected", "graphs": graphs}
    if "spaces" in raw:
        nested = raw["spaces"]
        if not isinstance(nested, Mapping) or set(nested) != set(graphs):
            raise ValueError("Spaces must be specified for every selected graph")
        result["spaces"] = {}
        for gid, rows in nested.items():
            if not isinstance(rows, Mapping) or not rows:
                raise ValueError("A selected graph must contain a Space")
            spaces = {}
            union: set[str] = set()
            for sid, row in rows.items():
                if not isinstance(sid, str) or not sid or not isinstance(row, Mapping):
                    raise ValueError("Invalid Space selection")
                acts = normalize_actions(row.get("actions", ()), imply_read=False)
                raw_ok = row.get("allow_raw_sources", False)
                if not acts or not isinstance(raw_ok, bool) or (raw_ok and "read" not in acts):
                    raise ValueError("Raw Source access requires Space read access")
                union.update(acts)
                spaces[sid] = {"actions": list(acts), "allow_raw_sources": raw_ok}
            if union != set(graphs[gid]):
                raise ValueError("Graph actions must match the selected Space actions")
            result["spaces"][gid] = spaces
    return result


def graph_scope_actions(graph_scope: Any) -> frozenset[str]:
    """Union of every action granted on any graph in *graph_scope*."""
    scope = normalize_graph_scope(graph_scope)
    if scope["mode"] == "all":
        return frozenset()
    out: set[str] = set()
    for actions in scope["graphs"].values():
        out.update(actions)
    return frozenset(out)


def intersect_actions(user_actions: Iterable[str],
                      agent_actions: Iterable[str]) -> frozenset[str]:
    """Effective User ∩ Agent capability ceiling (with write → read closure)."""
    effective = set(user_actions) & set(agent_actions) & ACTION_SET
    if "write" in effective:
        if "read" not in user_actions or "read" not in agent_actions:
            # Never synthesize a capability the intersection did not contain.
            effective.discard("write")
        else:
            effective.add("read")
    return frozenset(effective)


def effective_graph_scope(
    agent_graph_scope: Any,
    user_graph_ids: Iterable[str] | None,
    *,
    effective_actions: Iterable[str],
) -> dict:
    """Intersect the agent's graph matrix with the user's graph access.

    ``user_graph_ids is None`` means the user can access every active graph in
    the org (no per-graph enforcement is active). Returns a canonical matrix
    whose per-graph action lists are already bounded by *effective_actions*.
    """
    scope = normalize_graph_scope(agent_graph_scope)
    caps = set(effective_actions)
    if scope["mode"] == "all":
        if user_graph_ids is None:
            return {"mode": "all"}
        out: dict[str, list[str]] = {}
        for gid in sorted(set(user_graph_ids)):
            acts = [a for a in ACTIONS if a in caps]
            if acts:
                out[gid] = acts
        return {"mode": "selected", "graphs": out}
    allowed_ids = None if user_graph_ids is None else set(user_graph_ids)
    out = {}
    for gid in sorted(scope["graphs"]):
        if allowed_ids is not None and gid not in allowed_ids:
            continue
        acts = [a for a in ACTIONS if a in caps and a in scope["graphs"][gid]]
        if acts:
            out[gid] = acts
    return {"mode": "selected", "graphs": out}


def _intersect_graph_scopes(a: Any, b: Any) -> dict:
    """Intersect two graph matrices (mode all = every graph)."""
    na = normalize_graph_scope(a)
    nb = normalize_graph_scope(b)
    if na["mode"] == "all" and nb["mode"] == "all":
        return {"mode": "all"}
    if na["mode"] == "all":
        return {"mode": "selected",
                "graphs": {g: list(acts) for g, acts in nb["graphs"].items()}}
    if nb["mode"] == "all":
        return {"mode": "selected",
                "graphs": {g: list(acts) for g, acts in na["graphs"].items()}}
    graphs = {}
    for gid in sorted(set(na["graphs"]) & set(nb["graphs"])):
        acts = [x for x in ACTIONS
                if x in na["graphs"][gid] and x in nb["graphs"][gid]]
        if acts:
            graphs[gid] = acts
    return {"mode": "selected", "graphs": graphs}


def graph_scope_allows(
    graph_scope: Any,
    capabilities: Iterable[str],
    action: str,
    graph_id: str | None,
) -> bool:
    """True iff *action* is permitted on *graph_id* for this capability set."""
    if action not in ACTION_SET or action not in set(capabilities):
        return False
    scope = normalize_graph_scope(graph_scope)
    if scope["mode"] == "all":
        return True
    if not isinstance(graph_id, str) or not graph_id:
        return False
    return action in scope["graphs"].get(graph_id, ())


def graph_scope_policy_fields(graph_scope: Any) -> dict[str, Any]:
    """Translate a graph matrix into `key_permissions` credential fields."""
    scope = normalize_graph_scope(graph_scope)
    if scope["mode"] == "all":
        # Org-wide agent ceiling: keep the read-scope fields in the legacy
        # shape so org-level surfaces / target planning keep the org-wide
        # behaviour; the capability scopes + write_scope_mode carry the
        # actual ceiling.
        return {
            "read_scope_mode": "legacy",
            "read_graph_ids": [],
            "write_scope_mode": "all",
            "write_graph_ids": [],
        }
    read_ids: list[str] = []
    write_ids: list[str] = []
    for gid in sorted(scope["graphs"]):
        acts = set(scope["graphs"][gid])
        if "read" in acts:
            read_ids.append(gid)
        if "write" in acts:
            write_ids.append(gid)
    return {
        "read_scope_mode": "selected",
        "read_graph_ids": read_ids,
        "write_scope_mode": "selected",
        "write_graph_ids": write_ids,
    }


def scope_equivalent_to_all(
    scope: Any,
    caps: Iterable[str],
    *,
    allowed_graph_ids: Iterable[str] | None,
    org_graphs: list[dict],
) -> bool:
    """True iff a graph matrix grants the same ceiling as ``{"mode": "all"}``.

    The consent page always posts an explicit matrix — including for its
    "all graphs" default — so a selection that covers every accessible active
    graph at the full granted action set must be stored as ``mode: all``
    instead: an explicit ``read_graph_ids`` matrix is what the org-level
    surface gates read as a narrowed credential and refuse.
    """
    normalized = normalize_graph_scope(scope)
    if normalized["mode"] == "all":
        return True
    if "spaces" in normalized or any(g.get("restricted") for g in org_graphs):
        # A restricted graph is never grantable, so an explicit matrix in an
        # org that has one is a real narrowing — never equivalent to "all",
        # which would put the restricted graph back in reach at resolve time.
        return False
    graphs = normalized["graphs"]
    if not graphs:
        # An explicit EMPTY selection grants nothing; it must never normalize
        # to "all" just because the user currently has no accessible graphs.
        return False
    accessible = {g["graph_id"] for g in org_graphs}
    if allowed_graph_ids is not None:
        accessible &= set(allowed_graph_ids)
    if set(graphs) != accessible:
        return False
    want = set(caps)
    return all(set(acts) == want for acts in graphs.values())


def default_consent_actions(*, restricted: bool = False) -> dict[str, bool]:
    """The consent matrix's safe default for one graph (D16-A).

    Read + Write + Delete ON, Share OFF (both directions) for a normal graph;
    all columns OFF for a restricted graph/space.
    """
    if restricted:
        return {a: False for a in ACTIONS}
    return {
        "read": True,
        "write": True,
        "delete": True,
        "share_internal": False,
        "share_external": False,
    }


def agent_id_for(*, kind: str, org_id: str, user_id: str,
                 subject_id: str) -> str:
    """Deterministic opaque id for a connected agent (public DB IDs only)."""
    fingerprint_input = f"{kind}:{org_id}:{user_id}:{subject_id}"
    return "agt_" + hashlib.sha256(
        fingerprint_input.encode("utf-8"), usedforsecurity=False,
    ).hexdigest()[:24]


# ── Control-plane helpers (Supabase seam; drift-safe) ─────────────────────

class IncompletePaginationError(RuntimeError):
    """Raised when a paginated control-plane walk does not reach completion."""


_AGENT_DRIFT_PG_CODES = frozenset({"42703", "42P01", "PGRST204", "PGRST205"})


def _schema_drift(exc: Exception) -> bool:
    if isinstance(exc, IncompletePaginationError):
        return False
    pg_code = getattr(exc, "pg_code", None)
    if pg_code is not None:
        return pg_code in _AGENT_DRIFT_PG_CODES
    from tortoise.supabase_control import _PGRST_CODE_RE, _is_schema_drift_error
    found_pgrst = _PGRST_CODE_RE.findall(str(exc))
    if found_pgrst:
        return any(code in _AGENT_DRIFT_PG_CODES for code in found_pgrst)
    return _is_schema_drift_error(exc)


def _safe_query(cp, table: str, **kwargs: Any) -> list[dict]:
    """Read *table*, degrading a missing-table/missing-column drift to ``[]``."""
    try:
        rows = cp.query(table, **kwargs)
    except IncompletePaginationError:
        raise
    except Exception as exc:
        if _schema_drift(exc):
            logger.debug("agent_permissions: %s read degraded on drift: %s",
                         table, exc)
            return []
        raise
    return rows or []


def _query_all(cp, table: str, *, select: list[str] | None = None,
               filters: list[tuple[str, str, Any]] | None = None,
               cursor: str = "id") -> list[dict]:
    """Walk every matching row via keyset pagination (PostgREST 1,000-row cap).

    Raises :class:`IncompletePaginationError` if the walk cannot certify
    completeness — callers must never silently treat truncated results as
    empty or missing.
    """
    walker = getattr(cp, "query_all", None)
    if callable(walker):
        rows, complete = walker(
            table, select=select, filters=filters, cursor=cursor)
        if not complete:
            raise IncompletePaginationError(
                f"agent_permissions: incomplete pagination reading {table} "
                f"({len(rows or [])} rows returned)")
        return list(rows or [])
    out: list[dict] = []
    seen: set = set()
    last_cursor: Any = None
    exhausted = False
    for _ in range(100):
        page_filters = list(filters or [])
        if last_cursor is not None:
            page_filters.append((cursor, "gt", last_cursor))
        page = cp.query(
            table, select=select, filters=page_filters or None,
            order=cursor, limit=1000) or []
        if not page:
            exhausted = True
            break
        progressed = False
        for row in page:
            cid = row.get(cursor) if isinstance(row, dict) else None
            if cid is not None and cid not in seen:
                seen.add(cid)
                out.append(row)
                last_cursor = cid
                progressed = True
            elif cid is None:
                out.append(row)
        if not progressed:
            break
    if not exhausted:
        raise IncompletePaginationError(
            f"agent_permissions: incomplete pagination reading {table} "
            f"({len(out)} rows returned)")
    return out


def _safe_query_all(cp, table: str, *, select: list[str] | None = None,
                    filters: list[tuple[str, str, Any]] | None = None,
                    cursor: str = "id") -> list[dict]:
    """Paginated read that degrades a missing-table/column drift to ``[]``."""
    try:
        return _query_all(cp, table, select=select, filters=filters,
                          cursor=cursor)
    except IncompletePaginationError:
        raise
    except Exception as exc:
        if _schema_drift(exc):
            logger.debug("agent_permissions: %s read degraded on drift: %s",
                         table, exc)
            return []
        raise


def _query_by_ids(cp, table: str, column: str, ids: Iterable[str], *,
                  select: list[str] | None = None,
                  filters: list[tuple[str, str, Any]] | None = None,
                  cursor: str = "id") -> list[dict]:
    """Bounded DB-filtered batch lookup for *ids* on *column*."""
    unique = sorted({v for v in ids if isinstance(v, str) and v})
    if not unique:
        return []
    batcher = getattr(cp, "query_by_ids", None)
    if callable(batcher):
        rows, complete = batcher(
            table, column, unique, select=select, filters=filters,
            cursor=cursor)
        if not complete:
            raise IncompletePaginationError(
                f"agent_permissions: incomplete pagination reading {table} "
                f"({len(rows or [])} rows returned)")
        return list(rows or [])
    out: list[dict] = []
    for item in unique:
        out.extend(_query_all(
            cp, table, select=select,
            filters=[*(filters or []), (column, "eq", item)], cursor=cursor))
    return out


def _safe_query_by_ids(cp, table: str, column: str, ids: Iterable[str], *,
                       select: list[str] | None = None,
                       filters: list[tuple[str, str, Any]] | None = None,
                       cursor: str = "id") -> list[dict]:
    """Bounded DB-filtered batch read that degrades only on schema drift."""
    try:
        return _query_by_ids(
            cp, table, column, ids, select=select, filters=filters,
            cursor=cursor)
    except IncompletePaginationError:
        raise
    except Exception as exc:
        if _schema_drift(exc):
            logger.debug("agent_permissions: %s batch read degraded on drift: %s",
                         table, exc)
            return []
        raise


def _safe_patch(cp, table: str, *, filters: list[tuple], values: dict) -> None:
    try:
        cp.query(table, method="PATCH", filters=filters, json_body=values)
    except Exception as exc:
        if _schema_drift(exc):
            logger.debug("agent_permissions: %s PATCH degraded on drift: %s",
                         table, exc)
            return
        raise


def _safe_insert(cp, table: str, row: dict) -> None:
    cp.query(table, method="POST", json_body=row)


def list_org_graphs(cp, org_id: str) -> list[dict]:
    """Active graph rows of *org_id* in a normalized shape.

    Tries to read the optional ``restricted`` flag; a schema one migration
    behind degrades to ``restricted=False``. An empty listing is left empty
    (callers treat an unreadable/empty graph set fail-closed when a selected
    graph scope is in force, and org-wide credentials keep legacy behaviour).
    """
    if not isinstance(org_id, str) or not org_id:
        return []
    try:
        rows = _query_all(
            cp, "graphs",
            select=["id", "name", "kind", "status", "namespace",
                    "restricted"],
            filters=[("org_id", "eq", org_id)],
        )
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        rows = _query_all(
            cp, "graphs",
            select=["id", "name", "kind", "status", "namespace"],
            filters=[("org_id", "eq", org_id)],
        )
    out: list[dict] = []
    for row in rows or []:
        if (row.get("status") or "active") != "active":
            continue
        rid = row.get("id")
        if not isinstance(rid, str) or not rid or rid == "default":
            continue
        out.append({
            "graph_id": rid,
            "name": row.get("name") or rid,
            "kind": row.get("kind") or "custom",
            "namespace": row.get("namespace"),
            "restricted": bool(row.get("restricted")),
        })
    out.sort(key=lambda g: g["graph_id"])
    return out


def _user_spaces(cp, user_id: str, org_id: str, graph_rows: list[dict]) -> dict | None:
    """Resolve active, tenant-local user/group grants. Only v2 names a graph."""
    settings = _safe_query(
        cp, "org_permission_settings",
        select=["org_id", "mode", "enabled"],
        filters=[("org_id", "eq", org_id)],
    )
    if (not settings or settings[0].get("mode") != "enforce"
            or settings[0].get("enabled") is False):
        return None
    tenant = [("org_id", "eq", org_id)]
    groups = _safe_query_all(
        cp, "org_group_members", select=["group_id"],
        filters=[*tenant, ("user_id", "eq", user_id)], cursor="group_id")
    group_ids = sorted({g["group_id"] for g in groups if g.get("group_id")})
    principals = {("user", user_id)}
    principals.update(("group", gid) for gid in group_ids)
    now = datetime.now(UTC)

    def active(row):
        expiry = row.get("expires_at")
        return (row.get("status") == "active" and not row.get("revoked_at")
                and (expiry is None or (_parse_ts(expiry) or now) > now))

    # An older Space entitlement can constrain a matching mapping, but never
    # creates a graph grant by itself. Native v2 grants can stand alone.
    # org_permission_grants only admits user and api_key principals (never groups).
    legacy: dict[tuple, bool] = {}
    for row in _safe_query_all(
        cp, "org_permission_grants",
        filters=[*tenant, ("principal_type", "eq", "user"),
                 ("principal_id", "eq", user_id)],
        cursor="grant_id",
    ):
        key = (row.get("principal_type"), row.get("principal_id"), row.get("scope_id"))
        legacy[key] = legacy.get(key, False) or active(row)
    graph_ids = {g["graph_id"] for g in graph_rows}
    default = next((g["graph_id"] for g in graph_rows if g["kind"] == "default"), None)
    space_grant_rows = _safe_query_all(
        cp, "org_space_grants",
        filters=[*tenant, ("principal_type", "eq", "user"),
                 ("principal_id", "eq", user_id),
                 ("status", "eq", "active"), ("revoked_at", "is", None)],
        cursor="grant_id",
    )
    if group_ids:
        space_grant_rows.extend(_safe_query_by_ids(
            cp, "org_space_grants", "principal_id", group_ids,
            filters=[*tenant, ("principal_type", "eq", "group"),
                     ("status", "eq", "active"), ("revoked_at", "is", None)],
            cursor="grant_id",
        ))
    candidates: list[tuple[dict, str, str]] = []
    for row in space_grant_rows:
        principal = (row.get("principal_type"), row.get("principal_id"))
        sid = row.get("scope_id")
        gid = row.get("graph_id")
        if gid == "default":
            gid = default
        if (principal not in principals or not active(row) or gid not in graph_ids
                or not sid or not legacy.get((*principal, sid), True)):
            continue
        candidates.append((row, gid, sid))
    metadata: dict[str, dict] = {}
    if candidates:
        needed_sids = {sid for _, _, sid in candidates}
        for srow in _safe_query_by_ids(
            cp, "org_permission_spaces", "scope_id", needed_sids,
            filters=tenant, select=["scope_id", "name", "preset"],
            cursor="scope_id",
        ):
            sid = srow.get("scope_id")
            if sid in needed_sids:
                metadata[sid] = srow
    result: dict = {}
    for row, gid, sid in candidates:
        info = metadata.get(sid, {})
        actions = {a for a in ACTIONS if row.get("can_" + a) is True}
        if not actions:
            continue
        space = result.setdefault(gid, {}).setdefault(sid, {
            "name": info.get("name") or sid,
            "restricted": info.get("preset") == "restricted_exec_hr_finance",
            "actions": set(), "allow_raw_sources": False,
        })
        space["actions"].update(actions)
        space["allow_raw_sources"] |= ("read" in actions and row.get("allow_raw_sources") is True)
    return result


def apply_space_ceiling(scope: dict, live: dict | None, selected: dict | None) -> dict:
    """Intersect per-Space actions and raw access, then rebuild graph unions."""
    if live is None and selected is None:
        return scope
    result = empty_graph_scope()
    spaces: dict = {}
    for gid, actions in scope.get("graphs", {}).items():
        available = (live if live is not None else selected or {}).get(gid, {})
        for sid, row in available.items():
            if row.get("restricted"):
                continue
            choice = selected.get(gid, {}).get(sid, {}) if selected is not None else row
            kept = [a for a in actions if a in row["actions"] and a in choice.get("actions", ())]
            if not kept:
                continue
            spaces.setdefault(gid, {})[sid] = {
                "actions": kept,
                "allow_raw_sources": bool("read" in kept and row["allow_raw_sources"]
                                          and selected is not None and choice.get("allow_raw_sources")),
            }
        if gid in spaces:
            result["graphs"][gid] = [a for a in actions if any(
                a in r["actions"] for r in spaces[gid].values())]
    if spaces or (live is not None and selected == {} and not result["graphs"]):
        result["spaces"] = spaces
    return result


def bind_space_items(cp, org: dict, caps: dict) -> None:
    """Resolve item IDs off-loop, only for the effective graph/Space pairs.

    Graph reads need an explicit ID set in addition to the SQL Space filter.
    Keep item IDs on the request principal, never in the persisted grant.
    Pushes the selected Space filter to PostgreSQL via bounded ``query_by_ids``
    chunks and propagates :class:`IncompletePaginationError` (fail closed)
    instead of silently discarding truncated walks.
    """
    selected = org["agent_graph_scope"].get("spaces")
    if not selected:
        return
    items: dict = {}
    for gid, spaces in selected.items():
        namespace = caps["graph_namespaces"].get(gid)
        if not namespace:
            continue
        space_ids = sorted(spaces)
        if not space_ids:
            items[gid] = {}
            continue
        rows = _safe_query_by_ids(
            cp, "org_item_scopes", "scope_id", space_ids,
            select=["item_id", "scope_id"],
            filters=[("org_id", "eq", org["org_id"]),
                     ("graph_namespace", "eq", namespace)],
            cursor="item_id",
        )
        items[gid] = {row["item_id"]: row["scope_id"] for row in rows
                      if row.get("scope_id") in spaces and row.get("item_id")}
    org["agent_space_items"] = items


def agent_visibility(scope: dict | None, graph_id: str | None, action: str,
                     items: dict | None = None,
                     capabilities: Iterable[str] | None = None):
    """Bind the selected target's Space/Raw Source limits and action gates."""
    from tortoise.ep_visibility import VisibilityFrame
    gates = None
    if capabilities is not None:
        caps = set(capabilities)
        gates = {
            "can_read": "read" in caps or "write" in caps,
            "can_write": "write" in caps,
            "can_delete": "delete" in caps,
            "can_share_internal": "share_internal" in caps,
            "can_share_external": "share_external" in caps,
        }
    if not scope or "spaces" not in scope:
        if gates is None:
            return None
        # No Space matrix: keep data visibility unfiltered, but still carry
        # the agent's action gates so Share/Delete checks cannot bypass them.
        return VisibilityFrame(all_spaces=True, allow_raw_sources=True,
                               action_gates=gates)
    rows = scope["spaces"].get(graph_id, {})
    allowed = frozenset(s for s, row in rows.items() if action in row["actions"])
    raw = frozenset(s for s in allowed if rows[s]["allow_raw_sources"])
    visible = frozenset(item for item, sid in (items or {}).get(graph_id, {}).items()
                        if sid in allowed)
    return VisibilityFrame(visible_ids=visible, all_spaces=False, allowed_space_ids=allowed,
                           raw_source_allowed_spaces=raw, action_gates=gates)


def user_capabilities(cp, user_id: str, org_id: str) -> dict | None:
    """Resolve the owning human's live capabilities for *org_id*.

    ``None`` means no active membership — every connected agent must then
    fail closed. Otherwise returns ``{user_id, org_id, role, actions,
    graph_ids}`` where ``graph_ids is None`` means every active graph.
    """
    from tortoise.supabase_control import membership_for_user_org

    if not isinstance(user_id, str) or not user_id:
        return None
    membership = membership_for_user_org(cp, user_id, org_id)
    if membership is None:
        return None
    role = membership.get("role")
    actions = user_actions_for_role(role)
    graph_rows = list_org_graphs(cp, org_id)
    spaces = _user_spaces(cp, user_id, org_id, graph_rows)
    enforced = None if spaces is None else set(spaces)
    restricted_ids = {g["graph_id"] for g in graph_rows
                      if g.get("restricted")}
    if enforced is not None:
        graph_ids: frozenset[str] | None = frozenset(
            enforced - restricted_ids)
    elif restricted_ids:
        # Restricted graphs are never implicitly granted to agents. Expose
        # the explicit non-restricted set so an agent "all graphs" scope
        # resolves to it instead of widening onto a restricted graph.
        graph_ids = frozenset({g["graph_id"] for g in graph_rows}
                              - restricted_ids)
    else:
        graph_ids = None
    return {
        "user_id": user_id,
        "org_id": org_id,
        "role": role,
        "actions": actions,
        "graph_ids": graph_ids,
        "spaces": spaces,
        "graph_namespaces": {g["graph_id"]: g["namespace"] for g in graph_rows},
        "active_graph_ids": [g["graph_id"] for g in graph_rows],
        "active_graphs": [
            {
                "graph_id": g["graph_id"],
                "name": g["name"],
                "kind": g["kind"],
                "status": "active",
            }
            for g in graph_rows
            if not g.get("restricted")
            and (graph_ids is None or g["graph_id"] in graph_ids)
        ],
        "has_restricted_graphs": bool(restricted_ids),
        # Full human access (including restricted graphs) for display-only
        # consumers such as the consent preview; agent grants use graph_ids.
        "accessible_graph_ids": (None if enforced is None
                                 else frozenset(enforced)),
    }


def get_agent_grant(cp, *, org_id: str, user_id: str, credential_kind: str,
                    client_id: str | None = None,
                    key_id: str | None = None) -> dict | None:
    """One connected-agent grant row (or None). Drift-safe: absent table → None."""
    filters: list[tuple] = [("org_id", "eq", org_id),
                            ("credential_kind", "eq", credential_kind)]
    if credential_kind == "oauth":
        if not client_id:
            return None
        filters.extend([("user_id", "eq", user_id),
                        ("client_id", "eq", client_id)])
    elif credential_kind == "api_key":
        if not key_id:
            return None
        filters.append(("key_id", "eq", key_id))
    else:
        return None
    rows = _safe_query(cp, "agent_grants", filters=filters)
    return rows[0] if rows else None


def upsert_agent_grant(
    cp,
    *,
    agent_id: str,
    org_id: str,
    user_id: str,
    credential_kind: str,
    capabilities: Iterable[str],
    graph_scope: Any,
    client_id: str | None = None,
    key_id: str | None = None,
    label: str = "",
    status: str = "active",
    now: str | None = None,
    preserve_label_on_update: bool = False,
) -> dict:
    """Create or update a connected-agent grant row. Returns the row shape."""
    normalized_caps = list(normalize_actions(capabilities))
    normalized_scope = normalize_graph_scope(graph_scope)
    existing = cp.query("agent_grants", select=["agent_id", "updated_at", "label"],
                        filters=[("agent_id", "eq", agent_id)])
    stamp = now or _utcnow()
    if existing and existing[0].get("updated_at") == stamp:
        # Guarantee a strictly distinct OCC version stamp even when two updates
        # fall within the same clock tick.
        parsed_stamp = _parse_ts(stamp) or datetime.now(UTC)
        stamp = (parsed_stamp + timedelta(microseconds=1)).isoformat()
    row = {
        "agent_id": agent_id,
        "org_id": org_id,
        "user_id": user_id,
        "credential_kind": credential_kind,
        "client_id": client_id,
        "key_id": key_id,
        "label": label or "",
        "capabilities": normalized_caps,
        "graph_scope": normalized_scope,
        "status": status,
        "updated_at": stamp,
        "revoked_at": stamp if status == "revoked" else None,
    }
    if existing:
        patch_body = dict(row)
        if preserve_label_on_update:
            patch_body.pop("label", None)
            row["label"] = existing[0].get("label") or row["label"]
        patched = cp.query("agent_grants", method="PATCH",
                           select=["agent_id"],
                           filters=[("agent_id", "eq", agent_id)],
                           json_body=patch_body)
        if not patched:
            raise RuntimeError(
                f"agent_grants PATCH matched 0 rows for {agent_id!r}")
    else:
        row["created_at"] = stamp
        row["last_used_at"] = None
        _safe_insert(cp, "agent_grants", row)
    return row


def stamp_agent_principal(
    org: dict,
    *,
    agent_id: str,
    acting_for_user_id: str,
    capabilities: Iterable[str],
    graph_scope: Any,
    legacy_full_access: bool = False,
    paused: bool = False,
    preserve_scopes: Iterable[str] = (),
) -> dict:
    """Return a COPY of the resolved org dict carrying the effective agent ceiling.

    Stamps the canonical internal capability scopes (`scopes`) so both
    ``_require_scope`` and ``key_permissions.normalize_credential_policy`` see
    the same ceiling, plus the graph matrix (and its `key_permissions` fields).
    """
    caps = frozenset() if paused else normalize_actions(capabilities)
    out = dict(org)
    out["agent_scoped"] = True
    out["agent_id"] = agent_id
    out["acting_for_user_id"] = acting_for_user_id
    out["agent_capabilities"] = sorted(caps)
    scope = empty_graph_scope() if paused else normalize_graph_scope(graph_scope)
    out["agent_graph_scope"] = scope
    extra = [s for s in preserve_scopes
             if isinstance(s, str) and s and s not in DATA_ACTION_API_SCOPES]
    out["scopes"] = api_scopes_for_actions(caps) + extra
    out["legacy_full_access"] = bool(legacy_full_access) and not paused
    out.update(graph_scope_policy_fields(scope))
    if paused:
        out["agent_paused"] = True
    return out


def _derived_key_graph_scope(
    cp, org: dict, agent_actions: frozenset[str], *,
    org_graph_ids: Iterable[str] | None = None,
) -> dict:
    """Best-effort graph matrix derived from an API key's legacy scope fields."""
    gid = org.get("graph_id")
    bound = isinstance(gid, str) and bool(gid) and gid != "default"
    mode = org.get("read_scope_mode", "legacy")
    read_ids = [i for i in (org.get("read_graph_ids") or [])
                if isinstance(i, str) and i and i != "default"]
    if bound:
        per: dict[str, list[str]] = {}
        primary = [a for a in ACTIONS if a in agent_actions]
        if primary:
            per[gid] = primary
        if "read" in agent_actions:
            if mode == "all":
                all_gids = (
                    list(org_graph_ids)
                    if org_graph_ids is not None
                    else [row.get("graph_id") for row in list_org_graphs(cp, org.get("org_id") or "")]
                )
                for gid_ in all_gids:
                    if isinstance(gid_, str) and gid_ and gid_ != gid:
                        per.setdefault(gid_, ["read"])
            elif mode == "selected":
                for gid_ in read_ids:
                    if gid_ != gid:
                        acts = set(per.get(gid_, ()))
                        acts.add("read")
                        per[gid_] = [a for a in ACTIONS if a in acts]
        return {"mode": "selected", "graphs": per}
    non_read_all = bool(agent_actions - {"read"})
    if mode == "legacy" and not read_ids:
        return {"mode": "all"}
    if mode == "all" and not read_ids:
        return {"mode": "all"}
    if non_read_all:
        org_graphs = (
            [gid_ for gid_ in org_graph_ids if isinstance(gid_, str) and gid_]
            if org_graph_ids is not None
            else [g["graph_id"] for g in list_org_graphs(cp, org.get("org_id") or "")]
        )
        if not org_graphs:
            # No graph listing available: only the explicit read set is named
            # (never widen reads to graphs we could not enumerate).
            per = {gid_: [a for a in ACTIONS if a in agent_actions]
                   for gid_ in read_ids}
            return {"mode": "selected", "graphs": per}
        per: dict[str, list[str]] = {}
        for gid_ in sorted(set(org_graphs) | set(read_ids)):
            acts: list[str] = []
            if "read" in agent_actions and gid_ in read_ids:
                acts.append("read")
            for a in ("write", "delete", "share_internal",
                      "share_external"):
                if a in agent_actions:
                    acts.append(a)
            if acts:
                per[gid_] = acts
        return {"mode": "selected", "graphs": per}
    per = {gid_: ["read"] for gid_ in read_ids
           if "read" in agent_actions}
    return {"mode": "selected",
            "graphs": {k: v for k, v in per.items() if v}}


def apply_api_key_agent_ceiling(
    cp, org: dict, *, user_id: str, key_id: str | None,
    raw_scopes: Any, legacy_full_access: bool,
) -> dict | None:
    """Intersect a user-owned API key with its owner's LIVE capabilities.

    Returns a stamped copy of *org*, or ``None`` when the owning human is no
    longer an active member of the org (the key must fail closed).
    """
    org_id = org.get("org_id")
    from tortoise.supabase_control import _is_uuid
    if not _is_uuid(user_id):
        # Only a legacy bootstrap SESSION key (created_via=bootstrap whose
        # synthesized holder equals its minter) keeps the pre-#8692 passthrough
        # for non-UUID test artifacts. Any other non-UUID owner_user_id cannot
        # resolve a live membership and MUST fail closed.
        legacy_bootstrap = (
            org.get("created_via") == "bootstrap"
            and user_id == org.get("created_by"))
        return org if legacy_bootstrap else None
    caps = user_capabilities(cp, user_id, org_id)
    if caps is None:
        return None
    grant = get_agent_grant(
        cp, org_id=org_id, user_id=user_id, credential_kind="api_key",
        key_id=key_id)
    key_actions = actions_from_api_scopes(
        raw_scopes, legacy_full_access=legacy_full_access)
    key_scope = _derived_key_graph_scope(cp, org, key_actions)
    if grant is not None:
        if grant.get("status") == "revoked":
            return None
        paused = grant.get("status") == "paused"
        try:
            grant_actions = normalize_actions(grant.get("capabilities") or [])
            # The API key row's own scopes (and the admin scope-shrink route
            # PATCH /v1/team/keys) remain an independent ceiling: a grant can
            # narrow the key, never widen past it.
            agent_actions = frozenset(key_actions) & frozenset(grant_actions)
            agent_scope = _intersect_graph_scopes(
                grant.get("graph_scope"), key_scope)
        except ValueError:
            return None
        agent_id = grant.get("agent_id") or agent_id_for(
            kind="api_key", org_id=org_id, user_id=user_id,
            subject_id=key_id or "")
    else:
        paused = False
        agent_actions = key_actions
        agent_scope = key_scope
        agent_id = agent_id_for(
            kind="api_key", org_id=org_id, user_id=user_id,
            subject_id=key_id or "")
    effective = (frozenset() if paused
                 else intersect_actions(caps["actions"], agent_actions))
    eff_scope = effective_graph_scope(
        agent_scope, caps.get("graph_ids"), effective_actions=effective)
    selected = normalize_graph_scope((grant or {}).get("graph_scope")).get("spaces")
    eff_scope = apply_space_ceiling(eff_scope, caps["spaces"], selected)
    # Control-plane scopes and legacy authority survive only while the human
    # still holds the matching control-plane permissions (a role downgrade to
    # member strips keys:manage/team:manage/lifecycle scopes and legacy bypass).
    from tortoise.team_permissions import ROLE_BUNDLES
    from tortoise.team_permissions import Permission as _Perm
    _role = caps.get("role")
    _bundle = ROLE_BUNDLES.get(
        _role.strip().lower() if isinstance(_role, str) else "", frozenset())
    _control_scope_permission = {
        "keys:manage": _Perm.KEYS_MINT_TEAM,
        "team:manage": _Perm.TEAM_SETTINGS,
        "graphs:create": _Perm.TEAM_SETTINGS,
        "graphs:delete": _Perm.TEAM_SETTINGS,
    }
    _allowed_control_scopes = {
        scope for scope, perm in _control_scope_permission.items()
        if perm in _bundle
    }
    control_extras = []
    if not paused and isinstance(raw_scopes, (list, tuple)):
        control_extras = [s for s in raw_scopes
                          if isinstance(s, str) and s
                          and s in _allowed_control_scopes]
    _can_control = (
        _Perm.TEAM_SETTINGS in _bundle and _Perm.KEYS_MINT_TEAM in _bundle)
    keep_legacy = (bool(legacy_full_access) and _can_control
                   and not paused
                   and {"read", "write", "delete"} <= set(effective))
    out = stamp_agent_principal(
        org, agent_id=agent_id, acting_for_user_id=user_id,
        capabilities=effective, graph_scope=eff_scope,
        legacy_full_access=keep_legacy, paused=paused,
        preserve_scopes=control_extras)
    bind_space_items(cp, out, caps)
    out["user_id"] = user_id
    out["membership_role"] = caps.get("role")
    return out


def carry_api_key_grant(cp, *, org_id: str, old_key_id: str,
                        new_key_id: str) -> str | None:
    """Copy an API-key agent grant onto its rotated replacement key.

    Rotation replaces the credential row (new ``key_id``/``agent_id``), so a
    paused/narrowed grant must ride along instead of being dropped (which would
    widen the replacement back to the raw key scopes). Returns the replacement
    grant's agent_id, or None when the displaced key had no grant row.
    """
    grant = get_agent_grant(
        cp, org_id=org_id, user_id="", credential_kind="api_key",
        key_id=old_key_id)
    if grant is None:
        return None
    new_agent_id = agent_id_for(
        kind="api_key", org_id=org_id,
        user_id=grant.get("user_id") or "", subject_id=new_key_id)
    caps = list(normalize_actions(grant.get("capabilities") or []))
    scope = normalize_graph_scope(grant.get("graph_scope"))
    stamp = _utcnow()
    status = grant.get("status") or "active"
    row = {
        "agent_id": new_agent_id,
        "org_id": org_id,
        "user_id": grant.get("user_id"),
        "credential_kind": "api_key",
        "client_id": None,
        "key_id": new_key_id,
        "label": grant.get("label") or "",
        "capabilities": caps,
        "graph_scope": scope,
        "status": status,
        "created_at": stamp,
        "updated_at": stamp,
        "last_used_at": None,
        "revoked_at": (grant.get("revoked_at") or stamp)
        if status == "revoked" else None,
    }
    cp.query("agent_grants", method="POST", json_body=row)
    return new_agent_id


def revoke_api_key_grant(cp, *, org_id: str, key_id: str,
                         now: str | None = None) -> None:
    """Best-effort: mark an API-key grant row revoked in *org_id*."""
    stamp = now or _utcnow()
    try:
        cp.query(
            "agent_grants", method="PATCH",
            filters=[("org_id", "eq", org_id),
                     ("credential_kind", "eq", "api_key"),
                     ("key_id", "eq", key_id)],
            json_body={"status": "revoked", "revoked_at": stamp,
                       "updated_at": stamp})
    except Exception as exc:
        logger.warning(
            "agent_permissions: best-effort revoke of api_key grant %s "
            "failed: %s", key_id, exc)


def revoke_user_agent_grants(cp, user_id: str, org_id: str,
                             now: str | None = None) -> None:
    """Best-effort: mark a removed member's agent grants revoked in *org_id*."""
    stamp = now or _utcnow()
    _safe_patch(
        cp, "agent_grants",
        filters=[("user_id", "eq", user_id), ("org_id", "eq", org_id),
                 ("status", "neq", "revoked")],
        values={"status": "revoked", "revoked_at": stamp,
                "updated_at": stamp})


def revoke_user_owned_api_keys(cp, user_id: str, org_id: str,
                               now: str | None = None) -> None:
    """Best-effort: revoke a removed member's personal (user-owned) API keys."""
    stamp = now or _utcnow()
    _safe_patch(
        cp, "api_keys",
        filters=[("org_id", "eq", org_id), ("owner_user_id", "eq", user_id),
                 ("revoked_at", "is", None)],
        values={"revoked_at": stamp})


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _row_is_live(row: Mapping, now: datetime) -> bool:
    if row.get("revoked_at") is not None:
        return False
    exp = _parse_ts(row.get("expires_at"))
    return exp is None or exp > now


def _latest_ts(values: Iterable[Any]) -> str | None:
    best: datetime | None = None
    for value in values:
        parsed = _parse_ts(value)
        if parsed is not None and (best is None or parsed > best):
            best = parsed
    return best.isoformat() if best is not None else None


def _org_name_map(cp, org_ids: Iterable[str],
                  *, cache: dict[str, str] | None = None) -> dict[str, str]:
    out: dict[str, str] = {} if cache is None else cache
    missing = sorted({
        o for o in org_ids if isinstance(o, str) and o and o not in out
    })
    if not missing:
        return out
    for row in _safe_query_by_ids(
        cp, "organizations", "id", missing,
        select=["id", "name"], cursor="id",
    ):
        oid = row.get("id")
        if oid:
            out[oid] = row.get("name") or oid
    for oid in missing:
        out.setdefault(oid, oid)
    return out


def _oauth_client_labels(cp, client_ids: Iterable[str]) -> dict[str, str]:
    # Route through client_identity: only an allowlist/CIMD-backed display name
    # may label an OAuth client; an unbacked self-asserted name is withheld and
    # the client_id is shown instead (#8218).
    from tortoise.client_identity import (
        _cimd_host,
        attested_clients,
        resolve_client_identity,
    )
    from tortoise.oauth import get_clients

    unique = {c for c in client_ids if isinstance(c, str) and c}
    if not unique:
        return {}
    attested = attested_clients()
    out: dict[str, str] = {}
    need_lookup: set[str] = set()
    for cid in unique:
        # Self-declared DCR clients outside the allowlist and CIMD scheme can
        # never resolve a display_name regardless of client registry content.
        if cid not in attested and _cimd_host(cid) is None:
            out[cid] = cid
        else:
            need_lookup.add(cid)
    if not need_lookup:
        return out
    try:
        rows_by_id = get_clients(cp, need_lookup)
    except IncompletePaginationError:
        raise
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        logger.debug("agent_permissions: oauth client labels degraded: %s", exc)
        rows_by_id = {}
    for cid in need_lookup:
        out[cid] = resolve_client_identity(
            rows_by_id.get(cid)).display_name or cid
    return out


def _derived_key_graph_scope_display(cp, row: Mapping) -> dict:
    """Same derivation the live resolver uses (display + PATCH no-op parity)."""
    caps = actions_from_api_scopes(
        row.get("scopes"),
        legacy_full_access=(row.get("delegation_depth") is None
                            and not row.get("scopes")))
    org_like = {
        "org_id": row.get("org_id"),
        "graph_id": row.get("graph_id"),
        "read_scope_mode": row.get("read_scope_mode") or "legacy",
        "read_graph_ids": row.get("read_graph_ids") or [],
    }
    return _derived_key_graph_scope(cp, org_like, caps)


def _oauth_agent_entries(
    cp, user_id: str, now: datetime, *, include_inactive: bool,
    target_agent_id: str | None = None,
    org_cache: dict[str, str] | None = None,
) -> list[dict]:
    token_filters: list[tuple[str, str, Any]] = [("user_id", "eq", user_id)]
    try:
        access_rows = _query_all(
            cp, "oauth_access_tokens",
            select=["id", "client_id", "user_id", "org_id", "scope",
                    "expires_at", "revoked_at", "created_at", "last_used_at"],
            filters=token_filters)
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        access_rows = _query_all(
            cp, "oauth_access_tokens",
            select=["id", "client_id", "user_id", "org_id", "scope",
                    "expires_at", "revoked_at", "created_at"],
            filters=token_filters)
    # `oauth_refresh_tokens` was created in the same migration (0016) as
    # `oauth_access_tokens`; never swallow read errors (including PGRST204 /
    # HTTP 400) as schema drift, or a refresh-token outage would look like zero
    # refresh tokens during listing or mutation preflight.
    refresh_rows = _query_all(
        cp, "oauth_refresh_tokens",
        select=["id", "client_id", "user_id", "org_id", "scope",
                "expires_at", "revoked_at", "created_at"],
        filters=token_filters)
    groups: dict[tuple[str, str], dict] = {}
    for row in list(access_rows or []) + list(refresh_rows or []):
        cid = row.get("client_id")
        oid = row.get("org_id")
        if not cid or not oid:
            continue
        key = (oid, cid)
        grp = groups.setdefault(key, {"live": False, "rows": [],
                                      "scope": row.get("scope"),
                                      "live_actions": set(),
                                      "created_at": [], "last_used": []})
        grp["rows"].append(row)
        if _row_is_live(row, now):
            grp["live"] = True
            if row.get("scope"):
                grp["scope"] = row.get("scope")
                grp["live_actions"].update(
                    actions_from_oauth_scope(row.get("scope")))
        grp["created_at"].append(row.get("created_at"))
        if row.get("last_used_at") is not None:
            grp["last_used"].append(row.get("last_used_at"))
    if not groups:
        return []
    grant_rows = _safe_query_all(
        cp, "agent_grants",
        filters=[("user_id", "eq", user_id),
                 ("credential_kind", "eq", "oauth")],
        cursor="agent_id")
    grants_by_pair = {
        (r.get("org_id"), r.get("client_id")): r
        for r in grant_rows
        if r.get("org_id") and r.get("client_id")
    }
    kept: list[tuple[str, str, dict, dict | None, str, str]] = []
    for (oid, cid), grp in groups.items():
        grant = grants_by_pair.get((oid, cid))
        status = (grant or {}).get("status") or "active"
        if status == "revoked" and not include_inactive:
            continue
        if not grp["live"] and status != "paused" and not include_inactive:
            continue
        agent_id = (grant or {}).get("agent_id") or agent_id_for(
            kind="oauth", org_id=oid, user_id=user_id, subject_id=cid)
        if target_agent_id is not None and agent_id != target_agent_id:
            continue
        kept.append((oid, cid, grp, grant, status, agent_id))
    if not kept:
        return []
    org_names = _org_name_map(cp, [oid for oid, *_ in kept], cache=org_cache)
    client_labels = _oauth_client_labels(cp, [cid for _, cid, *_ in kept])
    out: list[dict] = []
    for oid, cid, grp, grant, status, agent_id in kept:
        if grant:
            try:
                caps = list(normalize_actions(grant.get("capabilities") or []))
                gscope = normalize_graph_scope(grant.get("graph_scope"))
            except ValueError:
                caps, gscope = [], empty_graph_scope()
        else:
            caps = sorted(
                grp["live_actions"] if grp["live"]
                else actions_from_oauth_scope(grp.get("scope")))
            gscope = {"mode": "all"}
        expires = [r.get("expires_at") for r in grp["rows"]
                   if r.get("revoked_at") is None]
        out.append({
            "agent_id": agent_id,
            "kind": "oauth",
            # Older grant labels can contain an unverified registration claim.
            "label": client_labels[cid],
            "client_id": cid,
            "org_id": oid,
            "org_name": org_names.get(oid, oid),
            "status": status,
            "capabilities": caps,
            "graph_scope": gscope,
            "last_used_at": _latest_ts(grp["last_used"] + [
                (grant or {}).get("last_used_at")]),
            "created_at": _latest_ts(grp["created_at"]),
            "expires_at": _latest_ts(expires),
        })
    return out


def compute_api_key_ceiling(
    cp, key_row: Mapping | None, org_id: str, *,
    org_graph_ids: Iterable[str] | None = None,
) -> dict:
    """Compute a personal API key's immutable capability and graph ceiling."""
    row = key_row or {}
    k_scopes = row.get("scopes")
    k_legacy = (row.get("delegation_depth") is None and not k_scopes)
    key_actions = actions_from_api_scopes(k_scopes, legacy_full_access=k_legacy)
    raw_gid = row.get("graph_id")
    bound_gid = (raw_gid if isinstance(raw_gid, str) and raw_gid and raw_gid != "default"
                 else None)
    key_graph_ceiling = _derived_key_graph_scope(
        cp,
        {
            "org_id": org_id,
            "graph_id": bound_gid,
            "read_scope_mode": row.get("read_scope_mode") or "legacy",
            "read_graph_ids": row.get("read_graph_ids") or [],
        },
        key_actions,
        org_graph_ids=org_graph_ids,
    )
    return {
        "actions": key_actions,
        "bound_gid": bound_gid,
        "graph_scope": key_graph_ceiling,
    }


def _api_key_agent_entries(
    cp, user_id: str, now: datetime, *, include_inactive: bool,
    target_agent_id: str | None = None,
    org_cache: dict[str, str] | None = None,
    key_ceilings_out: dict[str, dict] | None = None,
) -> list[dict]:
    try:
        rows = _query_all(
            cp, "api_keys",
            select=["id", "org_id", "key_prefix", "name", "scopes",
                    "graph_id", "read_scope_mode", "read_graph_ids",
                    "delegation_depth", "created_via", "enabled",
                    "revoked_at", "expires_at", "last_used_at",
                    "created_at", "owner_user_id"],
            filters=[("owner_user_id", "eq", user_id)])
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        return []
    if not rows:
        return []
    grant_rows = _safe_query_all(
        cp, "agent_grants",
        filters=[("user_id", "eq", user_id),
                 ("credential_kind", "eq", "api_key")],
        cursor="agent_id")
    grants_by_pair = {
        (r.get("org_id"), r.get("key_id")): r
        for r in grant_rows
        if r.get("org_id") and r.get("key_id")
    }
    kept: list[tuple[dict, str, str, dict | None, str, str]] = []
    for row in rows or []:
        if row.get("owner_user_id") != user_id:
            continue
        key_id = row.get("id")
        oid = row.get("org_id")
        if not key_id or not oid:
            continue
        grant = grants_by_pair.get((oid, key_id))
        if (row.get("created_via") == "bootstrap" and grant is None):
            continue
        status = (grant or {}).get("status") or "active"
        if (status == "revoked" or row.get("revoked_at") is not None) \
                and not include_inactive:
            continue
        if not include_inactive and status != "paused":
            if row.get("enabled") is False:
                continue
            exp = _parse_ts(row.get("expires_at"))
            if exp is not None and exp <= now:
                continue
        agent_id = (grant or {}).get("agent_id") or agent_id_for(
            kind="api_key", org_id=oid, user_id=user_id,
            subject_id=key_id)
        if target_agent_id is not None and agent_id != target_agent_id:
            continue
        kept.append((row, key_id, oid, grant, status, agent_id))
    if not kept:
        return []
    org_names = _org_name_map(cp, [oid for _, _, oid, *_ in kept],
                              cache=org_cache)
    out: list[dict] = []
    for row, key_id, oid, grant, status, agent_id in kept:
        key_ceiling = compute_api_key_ceiling(cp, row, oid)
        if key_ceilings_out is not None:
            key_ceilings_out[agent_id] = key_ceiling
        if grant:
            try:
                caps = list(normalize_actions(grant.get("capabilities") or []))
                gscope = normalize_graph_scope(grant.get("graph_scope"))
            except ValueError:
                caps, gscope = [], empty_graph_scope()
        else:
            caps = [a for a in ACTIONS if a in key_ceiling["actions"]]
            gscope = key_ceiling["graph_scope"]
        out.append({
            "agent_id": agent_id,
            "kind": "api_key",
            "label": (grant or {}).get("label") or row.get("name")
                     or row.get("key_prefix") or key_id,
            "key_id": key_id,
            "key_prefix": row.get("key_prefix"),
            "org_id": oid,
            "org_name": org_names.get(oid, oid),
            "status": status,
            "capabilities": caps,
            "graph_scope": gscope,
            "last_used_at": _latest_ts([row.get("last_used_at"),
                                        (grant or {}).get("last_used_at")]),
            "created_at": row.get("created_at"),
            "expires_at": row.get("expires_at"),
        })
    return out


def _serialize_allowed_spaces(
    spaces: dict | None,
    *,
    allowed_actions: set[str] | frozenset[str] | None = None,
    allowed_graph_ids: set[str] | frozenset[str] | None = None,
    allowed_graph_actions: Mapping[str, list[str]] | None = None,
) -> dict | None:
    """Serialize live user Space grants for `/v1/me/agents` (non-restricted only)."""
    if spaces is None:
        return None
    out: dict[str, dict[str, dict]] = {}
    for gid, s_map in spaces.items():
        if not isinstance(gid, str) or not gid or not isinstance(s_map, Mapping):
            continue
        if allowed_graph_ids is not None and gid not in allowed_graph_ids:
            continue
        graph_act_limit = (set(allowed_graph_actions.get(gid, ()))
                           if allowed_graph_actions is not None else None)
        if graph_act_limit is not None and not graph_act_limit:
            continue
        allowed_for_gid: dict[str, dict] = {}
        for sid, row in s_map.items():
            if not isinstance(sid, str) or not sid or not isinstance(row, Mapping):
                continue
            if row.get("restricted"):
                continue
            acts = [
                a for a in ACTIONS
                if a in (row.get("actions") or ())
                and (allowed_actions is None or a in allowed_actions)
                and (graph_act_limit is None or a in graph_act_limit)
            ]
            if not acts:
                continue
            allowed_for_gid[sid] = {
                "name": row.get("name") or sid,
                "actions": acts,
                "allow_raw_sources": bool("read" in acts and row.get("allow_raw_sources")),
            }
        if allowed_for_gid:
            out[gid] = allowed_for_gid
    return out


def attach_user_ceiling_fields(
    entry: dict,
    caps_info: dict | None,
    *,
    key_ceiling: Mapping | None = None,
) -> dict:
    """Attach the effective owning-human (∩ personal API key) ceiling to an agent view."""
    if caps_info is None:
        entry["space_enforcement_enabled"] = False
        entry["allowed_spaces"] = None
        entry["allowed_graph_ids"] = []
        entry["allowed_actions"] = []
        entry["allowed_graph_actions"] = {}
        entry["allow_all_graphs"] = False
        entry["all_graphs_equivalent_ids"] = None
        entry["available_graphs"] = []
        return entry
    user_actions = set(caps_info.get("actions") or ())
    key_actions = (set(key_ceiling["actions"])
                   if isinstance(key_ceiling, Mapping) and key_ceiling.get("actions") is not None
                   else None)
    eff_actions_set = (user_actions & key_actions) if key_actions is not None else user_actions
    eff_actions = [a for a in ACTIONS if a in eff_actions_set]

    bound_gid = key_ceiling.get("bound_gid") if isinstance(key_ceiling, Mapping) else None
    key_scope = key_ceiling.get("graph_scope") if isinstance(key_ceiling, Mapping) else None
    key_selected = bool(
        bound_gid is not None
        or (isinstance(key_scope, Mapping) and key_scope.get("mode") == "selected")
    )
    raw_active_gids = caps_info.get("active_graph_ids")
    active_gid_set = (
        {
            gid for gid in raw_active_gids
            if isinstance(gid, str) and gid and gid != "default"
        }
        if isinstance(raw_active_gids, (list, tuple, set, frozenset))
        else None
    )
    user_gids = caps_info.get("graph_ids")
    if key_selected:
        raw_kgraphs = (key_scope or {}).get("graphs") or {}
        eff_graph_actions: dict[str, list[str]] | None = {}
        for gid, k_acts in raw_kgraphs.items():
            if not isinstance(gid, str) or not gid:
                continue
            if active_gid_set is not None and gid not in active_gid_set:
                continue
            if user_gids is not None and gid not in user_gids:
                continue
            g_acts = [a for a in ACTIONS if a in eff_actions_set and a in (k_acts or ())]
            if g_acts:
                eff_graph_actions[gid] = g_acts
        eff_graph_ids: list[str] | None = sorted(eff_graph_actions.keys())
        allow_all_graphs = False
    else:
        eff_graph_actions = None
        eff_graph_ids = sorted(user_gids) if user_gids is not None else None
        allow_all_graphs = True

    spaces = caps_info.get("spaces")
    serialized_spaces = _serialize_allowed_spaces(
        spaces,
        allowed_actions=eff_actions_set,
        allowed_graph_ids=set(eff_graph_ids) if eff_graph_ids is not None else None,
        allowed_graph_actions=eff_graph_actions,
    )
    if serialized_spaces is not None:
        space_gids = set(serialized_spaces.keys())
        if eff_graph_ids is not None:
            eff_graph_ids = sorted(g for g in eff_graph_ids if g in space_gids)
        else:
            eff_graph_ids = sorted(space_gids)
        if eff_graph_actions is not None:
            eff_graph_actions = {
                g: acts for g, acts in eff_graph_actions.items() if g in space_gids
            }

    has_restricted = bool(caps_info.get("has_restricted_graphs"))
    if (allow_all_graphs
            and spaces is None
            and not has_restricted
            and active_gid_set is not None):
        collapse_set = set(active_gid_set)
        if eff_graph_ids is not None:
            collapse_set &= set(eff_graph_ids)
        collapse_ids: list[str] | None = (
            sorted(collapse_set) if collapse_set else None
        )
    else:
        collapse_ids = None

    raw_active_graphs = caps_info.get("active_graphs")
    if isinstance(raw_active_graphs, list):
        available_graphs: list[dict] | None = [
            {
                "graph_id": g["graph_id"],
                "name": g.get("name") or g["graph_id"],
                "kind": g.get("kind") or "custom",
                "status": "active",
            }
            for g in raw_active_graphs
            if isinstance(g, Mapping)
            and isinstance(g.get("graph_id"), str)
            and g["graph_id"]
            and g["graph_id"] != "default"
        ]
    else:
        available_graphs = None

    entry["space_enforcement_enabled"] = spaces is not None
    entry["allowed_spaces"] = serialized_spaces
    entry["allowed_graph_ids"] = eff_graph_ids
    entry["allowed_actions"] = eff_actions
    entry["allowed_graph_actions"] = eff_graph_actions
    entry["allow_all_graphs"] = allow_all_graphs
    entry["all_graphs_equivalent_ids"] = collapse_ids
    entry["available_graphs"] = available_graphs
    return entry


def list_connected_agents(cp, user_id: str, *, include_inactive: bool = False) -> list[dict]:
    """The authenticated user's connected agents (OAuth grants + personal keys)."""
    if not isinstance(user_id, str) or not user_id:
        return []
    now = datetime.now(UTC)
    org_cache: dict[str, str] = {}
    key_ceilings: dict[str, dict] = {}
    agents = (_oauth_agent_entries(cp, user_id, now,
                                   include_inactive=include_inactive,
                                   org_cache=org_cache)
              + _api_key_agent_entries(cp, user_id, now,
                                       include_inactive=include_inactive,
                                       org_cache=org_cache,
                                       key_ceilings_out=key_ceilings))
    caps_cache: dict[str, dict | None] = {}
    for entry in agents:
        oid = entry.get("org_id")
        if not oid:
            continue
        if oid not in caps_cache:
            caps_cache[oid] = user_capabilities(cp, user_id, oid)
        attach_user_ceiling_fields(
            entry,
            caps_cache[oid],
            key_ceiling=key_ceilings.get(entry.get("agent_id") or ""),
        )
    agents.sort(key=lambda a: (a["org_id"], a["kind"], a["agent_id"]))
    return agents


def find_connected_agent(cp, user_id: str, agent_id: str,
                         *, include_inactive: bool = True) -> dict | None:
    if not isinstance(user_id, str) or not user_id or not agent_id:
        return None
    now = datetime.now(UTC)
    org_cache: dict[str, str] = {}
    for agent in _oauth_agent_entries(cp, user_id, now,
                                      include_inactive=include_inactive,
                                      target_agent_id=agent_id,
                                      org_cache=org_cache):
        if agent.get("agent_id") == agent_id:
            return agent
    for agent in _api_key_agent_entries(cp, user_id, now,
                                        include_inactive=include_inactive,
                                        target_agent_id=agent_id,
                                        org_cache=org_cache):
        if agent.get("agent_id") == agent_id:
            return agent
    return None
