"""Pure credential-policy engine for asymmetric graph access (#17316).

No FastAPI, Supabase, or FalkorDB imports: this module only normalizes an
already-resolved credential mapping into explicit graph read/write grants and
answers graph-level authorization questions. Enforcement seams (MCP, REST,
Spaces) consume these pure decisions in Wave 2.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

_READ_SCOPE_MODES = frozenset({"legacy", "selected", "all"})
_GRAPH_SENTINEL = "default"
MAX_READ_GRAPH_IDS = 50


@dataclass(frozen=True)
class EffectiveKeyPolicy:
    write_mode: Literal["none", "single", "selected", "all"]
    write_graph_id: str | None
    read_mode: Literal["none", "selected", "all"]
    read_graph_ids: frozenset[str]
    is_legacy_full: bool
    is_restricted: bool
    write_graph_ids: frozenset[str] = frozenset()
    # Agent-scoped credentials carry an independent Delete ceiling: a
    # read+delete agent has no write grant, and a per-graph Delete edge must
    # not require Write. ``None`` keeps the legacy behaviour where delete
    # mirrors write (non-agent keys/sessions).
    delete_mode: Literal["none", "single", "selected", "all"] | None = None
    delete_graph_id: str | None = None
    delete_graph_ids: frozenset[str] = frozenset()


def _valid_graph_id(value: Any, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value == _GRAPH_SENTINEL
    ):
        raise ValueError(
            f"{field} must be a real graph id (not empty or {_GRAPH_SENTINEL!r}), "
            f"got {value!r}"
        )
    return value


def normalize_read_scope_fields(
    read_scope_mode: Any,
    read_graph_ids: Any,
    *,
    max_ids: int | None = MAX_READ_GRAPH_IDS,
) -> tuple[str, list[str]]:
    """Validate and canonicalize the stored read-scope fields.

    Fail-closed: an unknown mode, a non-array id list, a non-string/empty id, or
    the literal ``"default"`` sentinel raises ``ValueError``. Order is preserved
    while duplicates are removed; legacy/all must carry no explicit extra reads.
    """
    if not isinstance(read_scope_mode, str) or read_scope_mode not in _READ_SCOPE_MODES:
        raise ValueError(f"invalid read_scope_mode: {read_scope_mode!r}")
    if not isinstance(read_graph_ids, (list, tuple)):
        raise ValueError(
            f"read_graph_ids must be a list of strings, got {type(read_graph_ids).__name__}"
        )
    seen: set[str] = set()
    out: list[str] = []
    for raw in read_graph_ids:
        if not isinstance(raw, str) or not raw or raw == _GRAPH_SENTINEL:
            raise ValueError(
                "read_graph_ids entries must be non-empty real graph ids "
                f"(never {_GRAPH_SENTINEL!r}), got {raw!r}"
            )
        if raw in seen:
            continue
        seen.add(raw)
        out.append(raw)
    if max_ids is not None and len(out) > max_ids:
        raise ValueError(
            f"read_graph_ids carries more than {max_ids} graphs"
        )
    if read_scope_mode in ("legacy", "all") and out:
        raise ValueError(
            f"read_graph_ids must be empty when read_scope_mode={read_scope_mode!r}"
        )
    return read_scope_mode, out


def _mapping_read_scope(org: Mapping[str, Any]) -> tuple[str, list[str]]:
    # Absent fields are the pre-Wave-1A legacy shape. A present-but-null or
    # malformed value is invalid (never silently widened to legacy/all).
    # Agent-scoped credentials derive read_graph_ids from JSONB agent_grants
    # (already bounded by the org's active graphs) rather than the 50-entry
    # api_keys column input bound.
    raw_mode = org.get("read_scope_mode", "legacy")
    raw_ids = org.get("read_graph_ids", [])
    max_ids = None if org.get("agent_scoped") else MAX_READ_GRAPH_IDS
    return normalize_read_scope_fields(raw_mode, raw_ids, max_ids=max_ids)


def _mapping_scopes(org: Mapping[str, Any]) -> list[str]:
    raw = org.get("scopes")
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or any(
        not isinstance(s, str) for s in raw
    ):
        raise ValueError(f"scopes must be a list of strings, got {raw!r}")
    return list(raw)


def normalize_credential_policy(org: Mapping[str, Any]) -> EffectiveKeyPolicy:
    """Normalize any resolved credential into explicit graph permissions.

    Handles legacy full-access keys, scoped/graph-bound keys, asymmetric
    ``read_scope_mode``/``read_graph_ids`` credentials, session JWT principals,
    and OAuth (``oat_``) principals. Invalid read-scope fields raise ``ValueError``
    rather than falling open. An exhausted grant (``selected`` with no primary
    graph and ``[]``) is ``read_mode="none"`` — zero reads, never ``"all"``.
    """
    if not isinstance(org, Mapping):
        raise ValueError("credential policy input must be a mapping")

    mode, read_ids = _mapping_read_scope(org)
    scopes = _mapping_scopes(org)

    graph_raw = org.get("graph_id")
    graph_id = (
        _valid_graph_id(graph_raw, field="graph_id")
        if graph_raw is not None
        else None
    )

    raw_legacy = org.get("legacy_full_access")
    if raw_legacy is None:
        # Session/OAuth principals carry no legacy_full_access field and no
        # key_id/scopes/binding; they resolve to the unrestricted principal.
        legacy = (
            org.get("key_id") is None
            and not scopes
            and graph_id is None
            and mode == "legacy"
            and not read_ids
            and org.get("delegation_depth") is None
        )
    else:
        if not isinstance(raw_legacy, bool):
            raise ValueError(f"legacy_full_access must be a boolean, got {raw_legacy!r}")
        # legacy_full_access is defined as (deleg NULL + scopes []); an
        # inconsistent credential carrying scopes is not granted full access.
        legacy = raw_legacy and not scopes

    has_write = legacy or "graphs:write" in scopes
    has_read = legacy or "graphs:read" in scopes or "graphs:write" in scopes

    if not has_write:
        write_mode: Literal["none", "single", "selected", "all"] = "none"
        write_graph_id = None
    elif graph_id is not None:
        write_mode = "single"
        write_graph_id = graph_id
    else:
        write_mode = "all"
        write_graph_id = None
    write_set: set[str] = set()
    raw_wmode = org.get("write_scope_mode")
    raw_wids = org.get("write_graph_ids")
    if raw_wmode is not None or raw_wids is not None:
        if raw_wmode is None:
            raw_wmode = "selected"
        if raw_wmode not in ("none", "selected", "all"):
            raise ValueError(f"invalid write_scope_mode: {raw_wmode!r}")
        if raw_wids is None:
            raw_wids = []
        if not isinstance(raw_wids, (list, tuple)):
            raise ValueError(
                f"write_graph_ids must be a list of strings, got {type(raw_wids).__name__}")
        for raw in raw_wids:
            write_set.add(_valid_graph_id(raw, field="write_graph_ids"))
        if not org.get("agent_scoped") and len(write_set) > MAX_READ_GRAPH_IDS:
            raise ValueError(
                f"write_graph_ids carries more than {MAX_READ_GRAPH_IDS} graphs")
        if raw_wmode in ("all", "none") and write_set:
            raise ValueError(
                f"write_graph_ids must be empty when write_scope_mode={raw_wmode!r}")
        if not has_write or raw_wmode == "none":
            write_mode, write_graph_id, write_set = "none", None, set()
        elif raw_wmode == "all":
            write_mode, write_graph_id, write_set = "all", None, set()
        elif write_set:
            write_mode, write_graph_id = "selected", None
        else:
            write_mode, write_graph_id, write_set = "none", None, set()

    # A graph-bound credential stays pinned to its `graph_id`: an agent
    # graph-scope matrix must never widen writes past that binding.
    if graph_id is not None and has_write:
        if write_mode == "all":
            write_mode, write_graph_id, write_set = "single", graph_id, set()
        elif write_mode == "selected":
            if graph_id in write_set:
                write_mode, write_graph_id, write_set = (
                    "single", graph_id, set())
            else:
                write_mode, write_graph_id, write_set = "none", None, set()

    if not has_read:
        read_mode: Literal["none", "selected", "all"] = "none"
        read_set: set[str] = set()
    elif mode == "all":
        read_mode = "all"
        read_set = set()
    elif mode == "legacy":
        if graph_id is not None:
            read_mode = "selected"
            read_set = {graph_id}
        else:
            read_mode = "all"
            read_set = set()
    else:  # selected
        read_set = set(read_ids)
        if graph_id is not None and not org.get("agent_scoped"):
            read_set.add(graph_id)
        read_mode = "selected" if read_set else "none"

    # Agent graph scope bounds a graph-bound credential's reads too: the
    # matrix's read set is authoritative (it may include an explicit
    # secondary read grant), while "all" stays pinned to the bound graph.
    if (graph_id is not None and org.get("agent_scoped")
            and read_mode == "all"):
        read_mode = "selected"
        read_set = {graph_id}

    delete_mode: Literal["none", "single", "selected", "all"] | None = None
    delete_graph_id: str | None = None
    delete_set: set[str] = set()
    if org.get("agent_scoped"):
        caps = org.get("agent_capabilities")
        caps_set = set(caps) if isinstance(caps, (list, tuple, set, frozenset)) else set()
        if "delete" not in caps_set:
            delete_mode = "none"
        else:
            raw_scope = org.get("agent_graph_scope")
            raw_scope = raw_scope if isinstance(raw_scope, Mapping) else {}
            if raw_scope.get("mode") == "all":
                delete_mode = "all"
            else:
                graphs = raw_scope.get("graphs")
                graphs = graphs if isinstance(graphs, Mapping) else {}
                ids = {
                    gid for gid, acts in graphs.items()
                    if isinstance(gid, str) and gid and gid != _GRAPH_SENTINEL
                    and isinstance(acts, (list, tuple, set, frozenset))
                    and "delete" in acts
                }
                if graph_id is not None:
                    if graph_id in ids:
                        delete_mode, delete_graph_id = "single", graph_id
                    else:
                        delete_mode = "none"
                elif ids:
                    delete_mode, delete_set = "selected", set(ids)
                else:
                    delete_mode = "none"
    elif "graphs:delete_content" in scopes:
        # Independent Delete scope on a non-agent-scoped credential (or a
        # rotation child policy check): binds to `graph_id` if graph-bound,
        # otherwise all graphs, without requiring `graphs:write`.
        if graph_id is not None:
            delete_mode, delete_graph_id = "single", graph_id
        else:
            delete_mode = "all"
    # A graph-bound credential stays pinned to its `graph_id` for Delete too:
    # the agent matrix may narrow it, never widen it to another graph.
    if graph_id is not None and delete_mode is not None:
        if delete_mode == "all":
            delete_mode, delete_graph_id, delete_set = "single", graph_id, set()
        elif delete_mode == "selected":
            if graph_id in delete_set:
                delete_mode, delete_graph_id, delete_set = (
                    "single", graph_id, set())
            else:
                delete_mode, delete_graph_id, delete_set = (
                    "none", None, set())

    is_legacy_full = (
        legacy
        and not scopes
        and graph_id is None
        and mode == "legacy"
        and not read_ids
        and write_mode == "all"
        and read_mode == "all"
    )
    is_restricted = (
        bool(scopes)
        or graph_id is not None
        or write_mode != "all"
        or read_mode != "all"
        or (delete_mode is not None and delete_mode != "all")
    )

    return EffectiveKeyPolicy(
        write_mode=write_mode,
        write_graph_id=write_graph_id,
        read_mode=read_mode,
        read_graph_ids=frozenset(read_set),
        is_legacy_full=is_legacy_full,
        is_restricted=is_restricted,
        write_graph_ids=frozenset(write_set),
        delete_mode=delete_mode,
        delete_graph_id=delete_graph_id,
        delete_graph_ids=frozenset(delete_set),
    )


def _is_grant_graph_id(graph_id: Any) -> bool:
    return isinstance(graph_id, str) and bool(graph_id) and graph_id != _GRAPH_SENTINEL


def can_write_graph(policy: EffectiveKeyPolicy, graph_id: str | None) -> bool:
    if not _is_grant_graph_id(graph_id):
        return False
    if policy.write_mode == "all":
        return True
    if policy.write_mode == "single":
        return (
            _is_grant_graph_id(policy.write_graph_id)
            and policy.write_graph_id == graph_id
        )
    if policy.write_mode == "selected":
        return graph_id in policy.write_graph_ids
    return False


def can_read_graph(policy: EffectiveKeyPolicy, graph_id: str | None) -> bool:
    if not _is_grant_graph_id(graph_id):
        return False
    if policy.read_mode == "all":
        return True
    if policy.read_mode == "selected":
        return graph_id in policy.read_graph_ids
    return False


def can_delete_graph(policy: EffectiveKeyPolicy, graph_id: str | None) -> bool:
    """True iff *graph_id* is within the credential's Delete ceiling/action.

    Non-agent credentials fall back to the write grant (legacy graphs:write
    keys keep their historical delete permission); agent credentials carry an
    explicit delete policy independent of write.
    """
    if not _is_grant_graph_id(graph_id):
        return False
    mode = policy.delete_mode if policy.delete_mode is not None else policy.write_mode
    if mode == "all":
        return True
    if mode == "single":
        did = (policy.delete_graph_id if policy.delete_mode is not None
               else policy.write_graph_id)
        return _is_grant_graph_id(did) and did == graph_id
    if mode == "selected":
        ids = (policy.delete_graph_ids if policy.delete_mode is not None
               else policy.write_graph_ids)
        return graph_id in ids
    return False


def filter_accessible_graphs(
    policy: EffectiveKeyPolicy,
    rows: Iterable[dict],
    *,
    write: bool = False,
) -> list[dict]:
    checker = can_write_graph if write else can_read_graph
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if (row.get("status") or "active") != "active":
            continue
        resolved_id = row.get("stable_id") or row.get("graph_id")
        if not _is_grant_graph_id(resolved_id):
            continue
        if checker(policy, resolved_id):
            out.append(row)  # type: ignore[arg-type]
    return out


def intersect_project_narrowing(
    policy: EffectiveKeyPolicy,
    *,
    write_graph: str | None = None,
    write_graph_present: bool = False,
    read_graphs: tuple[str, ...] | Literal["*"] | None = None,
    read_graphs_present: bool = False,
    resolve_id: Callable[[str], str | None] | None = None,
) -> EffectiveKeyPolicy:
    """Strictly narrow a credential by a project's requested targets."""
    write_mode = policy.write_mode
    write_graph_id = policy.write_graph_id
    write_graph_ids = policy.write_graph_ids
    delete_mode = policy.delete_mode
    delete_graph_id = policy.delete_graph_id
    delete_graph_ids = policy.delete_graph_ids
    if write_graph_present:
        if write_graph is None:
            write_mode, write_graph_id, write_graph_ids = "none", None, frozenset()
            if delete_mode is not None:
                delete_mode, delete_graph_id, delete_graph_ids = "none", None, frozenset()
        else:
            if not isinstance(write_graph, str) or not write_graph:
                raise ValueError(f"write_graph must be a non-empty string, got {write_graph!r}")
            target = resolve_id(write_graph) if resolve_id is not None else write_graph
            if (
                not _is_grant_graph_id(target)
                or policy.write_mode == "none"
                or (policy.write_mode == "single"
                    and policy.write_graph_id != target)
                or (policy.write_mode == "selected"
                    and target not in policy.write_graph_ids)
            ):
                write_mode, write_graph_id, write_graph_ids = "none", None, frozenset()
            else:
                write_mode, write_graph_id, write_graph_ids = (
                    "single", target, frozenset())
            if delete_mode is not None:
                if (
                    not _is_grant_graph_id(target)
                    or delete_mode == "none"
                    or (delete_mode == "single" and delete_graph_id != target)
                    or (delete_mode == "selected"
                        and target not in delete_graph_ids)
                ):
                    delete_mode, delete_graph_id, delete_graph_ids = "none", None, frozenset()
                else:
                    delete_mode, delete_graph_id, delete_graph_ids = (
                        "single", target, frozenset())

    read_mode = policy.read_mode
    read_ids = policy.read_graph_ids
    if read_graphs_present and read_graphs != "*":
        if read_graphs is None:
            requested: set[str] = set()
        elif isinstance(read_graphs, str):
            raise ValueError(
                f"read_graphs must be a sequence or '*', got {read_graphs!r}"
            )
        elif isinstance(read_graphs, (list, tuple, set, frozenset)):
            requested = set()
            for item in read_graphs:
                if not isinstance(item, str) or not item:
                    raise ValueError(
                        f"read_graphs entries must be non-empty strings, got {item!r}"
                    )
                target = resolve_id(item) if resolve_id is not None else item
                if not _is_grant_graph_id(target):
                    continue
                requested.add(target)
        else:
            raise ValueError(
                f"read_graphs must be a sequence or '*', got {read_graphs!r}"
            )

        if policy.read_mode == "none":
            read_mode, read_ids = "none", frozenset()
        elif policy.read_mode == "all":
            if requested:
                read_mode, read_ids = "selected", frozenset(requested)
            else:
                read_mode, read_ids = "none", frozenset()
        else:  # selected
            narrowed = policy.read_graph_ids & requested
            if narrowed:
                read_mode, read_ids = "selected", frozenset(narrowed)
            else:
                read_mode, read_ids = "none", frozenset()

    is_legacy_full = (
        policy.is_legacy_full
        and write_mode == "all"
        and read_mode == "all"
    )
    is_restricted = (
        policy.is_restricted
        or write_mode != "all"
        or write_graph_id is not None
        or read_mode != "all"
        or (delete_mode is not None and delete_mode != "all")
    )
    return EffectiveKeyPolicy(
        write_mode=write_mode,
        write_graph_id=write_graph_id,
        read_mode=read_mode,
        read_graph_ids=read_ids,
        is_legacy_full=is_legacy_full,
        is_restricted=is_restricted,
        write_graph_ids=write_graph_ids,
        delete_mode=delete_mode,
        delete_graph_id=delete_graph_id,
        delete_graph_ids=delete_graph_ids,
    )


def child_within_issuer(
    issuer: EffectiveKeyPolicy,
    child: EffectiveKeyPolicy,
) -> bool:
    """True iff the child's write/read/delete grants are subsets of issuer's."""
    if child.write_mode != "none":
        if issuer.write_mode == "none":
            return False
        if issuer.write_mode == "single":
            if child.write_mode != "single":
                return False
            if child.write_graph_id != issuer.write_graph_id:
                return False
        elif issuer.write_mode == "selected":
            if child.write_mode == "all":
                return False
            child_ids = (
                {child.write_graph_id} if child.write_mode == "single"
                else set(child.write_graph_ids)
            )
            if not child_ids or not child_ids <= set(issuer.write_graph_ids):
                return False
        # issuer write_mode == "all" permits any child write grant.

    if child.read_mode != "none":
        if issuer.read_mode == "none":
            return False
        if issuer.read_mode == "selected":
            if child.read_mode == "all":
                return False
            if child.read_mode == "selected" and not (
                child.read_graph_ids <= issuer.read_graph_ids
            ):
                return False
        # issuer read_mode == "all" permits any child read grant.

    # Delete ceiling: a child with delete_mode=None mirrors its write grant, so
    # a write-all child would otherwise gain delete on an issuer whose explicit
    # agent Delete capability is narrower.
    c_mode = child.delete_mode if child.delete_mode is not None else child.write_mode
    c_single = (child.delete_graph_id if child.delete_mode is not None
                else child.write_graph_id)
    c_ids = (child.delete_graph_ids if child.delete_mode is not None
             else child.write_graph_ids)
    i_mode = issuer.delete_mode if issuer.delete_mode is not None else issuer.write_mode
    i_single = (issuer.delete_graph_id if issuer.delete_mode is not None
                else issuer.write_graph_id)
    i_ids = (issuer.delete_graph_ids if issuer.delete_mode is not None
             else issuer.write_graph_ids)
    if c_mode != "none":
        if i_mode == "none":
            return False
        if i_mode == "single":
            if c_mode != "single" or c_single != i_single:
                return False
        elif i_mode == "selected":
            if c_mode == "all":
                return False
            child_ids = {c_single} if c_mode == "single" else set(c_ids)
            if not child_ids or not child_ids <= set(i_ids):
                return False
        # issuer delete mode == "all" permits any child delete grant.
    return True
