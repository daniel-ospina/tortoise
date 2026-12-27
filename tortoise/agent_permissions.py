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
from datetime import UTC, datetime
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

    A legacy full-access key (delegation NULL + empty scopes) or an empty
    scope list carries the agent default (read + write + delete, share OFF).
    ``graphs:write`` keeps its historical meaning: it also permits content
    deletion unless an agent grant overlay carries an explicit narrower set.
    """
    if legacy_full_access:
        return DEFAULT_AGENT_ACTIONS
    if not scopes:
        return DEFAULT_AGENT_ACTIONS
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
        if raw.get("graphs"):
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
    return {"mode": "selected", "graphs": graphs}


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


def graph_scope_policy_fields(graph_scope: Any, *,
                              write_actions: Iterable[str] = ("write",)) -> dict[str, Any]:
    """Translate a graph matrix into `key_permissions` credential fields."""
    scope = normalize_graph_scope(graph_scope)
    write_wanted = set(write_actions)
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
        if acts & write_wanted:
            write_ids.append(gid)
    return {
        "read_scope_mode": "selected",
        "read_graph_ids": read_ids,
        "write_scope_mode": "selected",
        "write_graph_ids": write_ids,
    }


def intersect_graph_scopes(a: Any, b: Any, *,
                           actions: Iterable[str]) -> dict:
    """Intersect two graph matrices: a graph/action survives only if BOTH grant it."""
    sa = normalize_graph_scope(a)
    sb = normalize_graph_scope(b)
    caps = set(actions)
    if sa["mode"] == "all" and sb["mode"] == "all":
        return {"mode": "all"}
    if sa["mode"] == "all":
        out = {gid: [x for x in ACTIONS if x in acts and x in caps]
               for gid, acts in sb["graphs"].items()}
    elif sb["mode"] == "all":
        out = {gid: [x for x in ACTIONS if x in acts and x in caps]
               for gid, acts in sa["graphs"].items()}
    else:
        out = {}
        for gid in sorted(set(sa["graphs"]) & set(sb["graphs"])):
            acts = [x for x in ACTIONS
                    if x in sa["graphs"][gid] and x in sb["graphs"][gid]
                    and x in caps]
            if acts:
                out[gid] = acts
    return {"mode": "selected",
            "graphs": {g: acts for g, acts in out.items() if acts}}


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
    if any(g.get("restricted") for g in org_graphs):
        # A restricted graph is never grantable, so an explicit matrix in an
        # org that has one is a real narrowing — never equivalent to "all",
        # which would put the restricted graph back in reach at resolve time.
        return False
    graphs = normalized["graphs"]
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
                 credential_id: str) -> str:
    """Deterministic opaque id for a connected agent credential."""
    raw = f"{kind}:{org_id}:{user_id}:{credential_id}"
    return "agt_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ── Control-plane helpers (Supabase seam; drift-safe) ─────────────────────

def _schema_drift(exc: Exception) -> bool:
    from tortoise.supabase_control import _is_schema_drift_error
    return _is_schema_drift_error(exc)


def _safe_query(cp, table: str, **kwargs: Any) -> list[dict]:
    """Read *table*, degrading a missing-table/missing-column drift to ``[]``."""
    try:
        rows = cp.query(table, **kwargs)
    except Exception as exc:
        if _schema_drift(exc):
            logger.debug("agent_permissions: %s read degraded on drift: %s",
                         table, exc)
            return []
        raise
    return rows or []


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
        rows = cp.query(
            "graphs",
            select=["id", "name", "kind", "status", "namespace",
                    "restricted"],
            filters=[("org_id", "eq", org_id)],
        )
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        rows = cp.query(
            "graphs",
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


def _enforced_user_graph_ids(cp, user_id: str, org_id: str,
                             graph_rows: list[dict]) -> set[str] | None:
    """Per-graph user restriction when the org policy is in ``enforce`` mode.

    Returns ``None`` when enforcement is off (the historical all-graphs
    behavior). When ``org_permission_settings.mode == 'enforce'``, the user's
    accessible graphs are the active graphs named by their active
    ``org_permission_grants`` rows (a scope_id may name a graph id, a graph
    namespace, ``graph:<id>``, or the wildcard ``*``). No matching grant means
    NO graph access (fail-closed).
    """
    settings = _safe_query(
        cp, "org_permission_settings",
        select=["org_id", "mode", "enabled"],
        filters=[("org_id", "eq", org_id)],
    )
    if (not settings or settings[0].get("mode") != "enforce"
            or settings[0].get("enabled") is False):
        return None
    grants = _safe_query(
        cp, "org_permission_grants",
        select=["grant_id", "org_id", "principal_id", "principal_type",
                "scope_id", "grant_kind", "status", "expires_at"],
        filters=[("org_id", "eq", org_id),
                 ("principal_id", "eq", user_id),
                 ("status", "eq", "active")],
    )
    now = datetime.now(UTC)
    scope_ids: set[str] = set()
    for grant in grants:
        if grant.get("principal_type") not in (None, "user"):
            continue
        if grant.get("status") not in (None, "active"):
            continue
        expires = grant.get("expires_at")
        if isinstance(expires, str) and expires:
            try:
                parsed = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                if parsed <= now:
                    continue
            except ValueError:
                continue
        scope = grant.get("scope_id")
        if isinstance(scope, str) and scope:
            scope_ids.add(scope)
    if not scope_ids:
        return set()
    if scope_ids & {"*", "all", "org", org_id,
                    "org:*", "organization:*"}:
        return {g["graph_id"] for g in graph_rows}
    allowed: set[str] = set()
    for graph in graph_rows:
        gid = graph["graph_id"]
        ns = graph.get("namespace")
        candidates = {gid, f"graph:{gid}"}
        if (graph.get("kind") or "") == "default":
            candidates.update({"default", "graph:default"})
        if isinstance(ns, str) and ns:
            candidates.update({ns, f"graph:{ns}"})
        if candidates & scope_ids:
            allowed.add(gid)
    return allowed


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
    enforced = _enforced_user_graph_ids(cp, user_id, org_id, graph_rows)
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
) -> dict:
    """Create or update a connected-agent grant row. Returns the row shape."""
    normalized_caps = list(normalize_actions(capabilities))
    normalized_scope = normalize_graph_scope(graph_scope)
    stamp = now or _utcnow()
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
    existing = _safe_query(cp, "agent_grants",
                           filters=[("agent_id", "eq", agent_id)])
    if existing:
        _safe_patch(cp, "agent_grants",
                    filters=[("agent_id", "eq", agent_id)],
                    values=row)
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
    scopes = api_scopes_for_actions(caps)
    if "delete" in caps and "graphs:write" not in scopes:
        # Delete needs a write-target so the graph it deletes in can be
        # resolved; the per-action capability gates still deny ordinary
        # writes for a delete-only ceiling.
        scopes.append("graphs:write")
    out["scopes"] = scopes + extra
    out["legacy_full_access"] = bool(legacy_full_access) and not paused
    out.update(graph_scope_policy_fields(
        scope,
        write_actions=("write", "delete") if "delete" in caps else ("write",)))
    if paused:
        out["agent_paused"] = True
    return out


def _derived_key_graph_scope(
    cp, org: dict, agent_actions: frozenset[str]
) -> dict:
    """Best-effort graph matrix derived from an API key's legacy scope fields."""
    gid = org.get("graph_id")
    if isinstance(gid, str) and gid and gid != "default":
        return {"mode": "selected",
                "graphs": {gid: [a for a in ACTIONS if a in agent_actions]}}
    mode = org.get("read_scope_mode", "legacy")
    read_ids = [i for i in (org.get("read_graph_ids") or [])
                if isinstance(i, str) and i and i != "default"]
    write_all = "write" in agent_actions
    if mode == "legacy" and not read_ids:
        return {"mode": "all"}
    if mode == "all" and not read_ids:
        return {"mode": "all"}
    if write_all:
        org_graphs = [g["graph_id"] for g in list_org_graphs(
            cp, org.get("org_id") or "")]
        if not org_graphs:
            # No graph listing available: only the explicit read set is named
            # (never widen reads to graphs we could not enumerate).
            per = {gid_: ["read"] for gid_ in read_ids}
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
    if grant is not None:
        if grant.get("status") == "revoked":
            return None
        paused = grant.get("status") == "paused"
        try:
            grant_actions = normalize_actions(grant.get("capabilities") or [])
            grant_scope = normalize_graph_scope(grant.get("graph_scope"))
        except ValueError:
            return None
        # The key's OWN recorded scopes remain an upper bound: narrowing it
        # (PATCH /v1/team/keys/{id}) must keep taking effect even after a
        # grant row exists.
        key_actions = actions_from_api_scopes(
            raw_scopes, legacy_full_access=legacy_full_access)
        agent_actions = intersect_actions(
            frozenset(grant_actions), key_actions)
        agent_scope = intersect_graph_scopes(
            grant_scope, _derived_key_graph_scope(cp, org, key_actions),
            actions=agent_actions)
        agent_id = grant.get("agent_id") or agent_id_for(
            kind="api_key", org_id=org_id, user_id=user_id,
            credential_id=key_id or "")
    else:
        paused = False
        agent_actions = actions_from_api_scopes(
            raw_scopes, legacy_full_access=legacy_full_access)
        agent_scope = _derived_key_graph_scope(cp, org, agent_actions)
        agent_id = agent_id_for(
            kind="api_key", org_id=org_id, user_id=user_id,
            credential_id=key_id or "")
    effective = (frozenset() if paused
                 else intersect_actions(caps["actions"], agent_actions))
    eff_scope = effective_graph_scope(
        agent_scope, caps.get("graph_ids"), effective_actions=effective)
    # Control-plane scopes survive only while the human still holds write
    # (a downgrade to read-only strips management); a paused agent holds none.
    human_can_write = "write" in caps["actions"]
    control_extras = []
    if human_can_write and not paused and isinstance(raw_scopes, (list, tuple)):
        control_extras = [s for s in raw_scopes
                          if isinstance(s, str) and s
                          and s not in DATA_ACTION_API_SCOPES]
    keep_legacy = bool(legacy_full_access) and human_can_write and not paused
    out = stamp_agent_principal(
        org, agent_id=agent_id, acting_for_user_id=user_id,
        capabilities=effective, graph_scope=eff_scope,
        legacy_full_access=keep_legacy, paused=paused,
        preserve_scopes=control_extras)
    out["user_id"] = user_id
    out["membership_role"] = caps.get("role")
    return out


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


def _org_name_map(cp, org_ids: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for oid in {o for o in org_ids if isinstance(o, str) and o}:
        rows = _safe_query(cp, "organizations", select=["id", "name"],
                           filters=[("id", "eq", oid)])
        if rows:
            out[oid] = rows[0].get("name") or oid
    return out


def _oauth_client_names(cp, client_ids: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for cid in {c for c in client_ids if isinstance(c, str) and c}:
        rows = _safe_query(cp, "oauth_clients", select=["id", "client_name"],
                           filters=[("id", "eq", cid)])
        if rows:
            out[cid] = rows[0].get("client_name") or cid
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


def _oauth_agent_entries(cp, user_id: str, now: datetime, *, include_inactive: bool) -> list[dict]:
    try:
        access_rows = cp.query(
            "oauth_access_tokens",
            select=["id", "client_id", "user_id", "org_id", "scope",
                    "expires_at", "revoked_at", "created_at", "last_used_at"],
            filters=[("user_id", "eq", user_id)])
    except Exception as exc:
        if not _schema_drift(exc):
            raise
        access_rows = cp.query(
            "oauth_access_tokens",
            select=["id", "client_id", "user_id", "org_id", "scope",
                    "expires_at", "revoked_at", "created_at"],
            filters=[("user_id", "eq", user_id)])
    refresh_rows = _safe_query(
        cp, "oauth_refresh_tokens",
        select=["id", "client_id", "user_id", "org_id", "scope",
                "expires_at", "revoked_at", "created_at"],
        filters=[("user_id", "eq", user_id)])
    groups: dict[tuple[str, str], dict] = {}
    for row in list(access_rows or []) + list(refresh_rows or []):
        cid = row.get("client_id")
        oid = row.get("org_id")
        if not cid or not oid:
            continue
        key = (oid, cid)
        grp = groups.setdefault(key, {"live": False, "rows": [],
                                      "scope": row.get("scope"),
                                      "created_at": [], "last_used": []})
        grp["rows"].append(row)
        if _row_is_live(row, now):
            grp["live"] = True
            if row.get("scope"):
                grp["scope"] = row.get("scope")
        grp["created_at"].append(row.get("created_at"))
        if row.get("last_used_at") is not None:
            grp["last_used"].append(row.get("last_used_at"))
    org_names = _org_name_map(cp, [oid for oid, _ in groups])
    client_names = _oauth_client_names(cp, [cid for _, cid in groups])
    out: list[dict] = []
    for (oid, cid), grp in groups.items():
        grant = get_agent_grant(
            cp, org_id=oid, user_id=user_id, credential_kind="oauth",
            client_id=cid)
        status = (grant or {}).get("status") or "active"
        if status == "revoked" and not include_inactive:
            continue
        if not grp["live"] and status != "paused" and not include_inactive:
            continue
        if grant:
            try:
                caps = list(normalize_actions(grant.get("capabilities") or []))
                gscope = normalize_graph_scope(grant.get("graph_scope"))
            except ValueError:
                caps, gscope = [], empty_graph_scope()
        else:
            caps = sorted(actions_from_oauth_scope(grp.get("scope")))
            gscope = {"mode": "all"}
        agent_id = (grant or {}).get("agent_id") or agent_id_for(
            kind="oauth", org_id=oid, user_id=user_id, credential_id=cid)
        expires = [r.get("expires_at") for r in grp["rows"]
                   if r.get("revoked_at") is None]
        out.append({
            "agent_id": agent_id,
            "kind": "oauth",
            "label": (grant or {}).get("label") or client_names.get(cid)
                     or cid,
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


def _api_key_agent_entries(cp, user_id: str, now: datetime, *, include_inactive: bool) -> list[dict]:
    try:
        rows = cp.query(
            "api_keys",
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
    org_names = _org_name_map(cp, [r.get("org_id") for r in rows or []])
    out: list[dict] = []
    for row in rows or []:
        if row.get("owner_user_id") != user_id:
            continue
        key_id = row.get("id")
        oid = row.get("org_id")
        if not key_id or not oid:
            continue
        grant = get_agent_grant(
            cp, org_id=oid, user_id=user_id, credential_kind="api_key",
            key_id=key_id)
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
        if grant:
            try:
                caps = list(normalize_actions(grant.get("capabilities") or []))
                gscope = normalize_graph_scope(grant.get("graph_scope"))
            except ValueError:
                caps, gscope = [], empty_graph_scope()
        else:
            caps = sorted(actions_from_api_scopes(
                row.get("scopes"),
                legacy_full_access=(row.get("delegation_depth") is None
                                    and not row.get("scopes"))))
            gscope = _derived_key_graph_scope_display(cp, row)
        agent_id = (grant or {}).get("agent_id") or agent_id_for(
            kind="api_key", org_id=oid, user_id=user_id,
            credential_id=key_id)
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


def list_connected_agents(cp, user_id: str, *, include_inactive: bool = False) -> list[dict]:
    """The authenticated user's connected agents (OAuth grants + personal keys)."""
    if not isinstance(user_id, str) or not user_id:
        return []
    now = datetime.now(UTC)
    agents = (_oauth_agent_entries(cp, user_id, now,
                                   include_inactive=include_inactive)
              + _api_key_agent_entries(cp, user_id, now,
                                       include_inactive=include_inactive))
    agents.sort(key=lambda a: (a["org_id"], a["kind"], a["agent_id"]))
    return agents


def find_connected_agent(cp, user_id: str, agent_id: str,
                         *, include_inactive: bool = True) -> dict | None:
    for agent in list_connected_agents(cp, user_id,
                                       include_inactive=include_inactive):
        if agent.get("agent_id") == agent_id:
            return agent
    return None
