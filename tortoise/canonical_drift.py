"""Wave 3C.1 (#16682): Canonical Systems of Record, Dual-Layer Drift Engine & Reconciliation.

Implements Owner-ratified Decision D2c Option A for canonical external systems of
record, provider-agnostic and strictly OSS-side (zero managed-provider code, zero
hosted ``security_bindings``):

  - **Canonical binding** via explicit ``canonicalSystem`` / ``externalId`` /
    ``lastSyncedAt`` / ``officialState`` node properties, or via a registered
    canonical system found in the node's ``externalIds`` records. Default
    registered systems are the public OSS connectors ``github`` and ``linear``;
    any provider can be registered with :func:`register_canonical_system`.
  - **Invariant 1 — Official State untouched:** contradicting internal signals
    (fresher Points/Events/notes disagreeing with the synced Official State) are
    NEVER written over the Official State. The Official State keeps its
    canonical authority; drift lives in a derived layer.
  - **Invariant 2 — Dynamic Reality Confidence:** a derived ``reality_confidence``
    in ``[0.0, 1.0]`` (1.0 = internal reality agrees with the Official State)
    computed from the credibility tiers of contradicting signals
    (``tortoise/source_credibility.py``), their recency, and corroboration count
    via a noisy-OR aggregation. Zero persisted EP mutation on the official record.
  - **Invariant 3 — Ranked Drift Queue ("Out of sync with {System}"):** drifted
    items are ranked by severity (reality-confidence drop), grounding/altitude
    importance, and recency. Actively snoozed (until ``lastSyncedAt`` advances)
    and dismissed items are excluded from the queue.

Reconciliation actions (snooze/dismiss reversible; writeback audited):
  - ``writeback`` — gated by the auth-free OSS :class:`WriteAuthorityPolicy`
    protocol (``can_writeback`` defaults to ``False``; fails closed with
    ``403 INSUFFICIENT_WRITEBACK_AUTHORITY``). Invokes a registered
    provider-agnostic writeback adapter; the default OSS seam is a dry run that
    records the writeback intent without confirming an external write, so
    ``lastSyncedAt`` only advances (and drift only reconverges) when an adapter
    confirms the re-sync. Writeback pushes to the external system and is not
    locally undoable (another sync/writeback reverses it).
  - ``snooze`` — suppresses drift until ``lastSyncedAt`` advances (next sync) or
    explicit un-snooze.
  - ``dismiss`` — dismisses the drift alert with audit metadata; fully reversible
    via :func:`restore_drift` (8-second Undo toast).

Visibility (#16596 / perm-d7): every signal is filtered through the caller's
visibility scope BEFORE contradiction evaluation, so hidden signals/sources can
never surface a drift item, lower the caller-visible ``reality_confidence``, or
leak through the queue. Zero new MCP tools, zero public SDK surface changes.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .ep_visibility import (
    INTERNAL_DRIFT_VISIBILITY_PROPS as DRIFT_STATE_PROPS,
)
from .ep_visibility import (
    current_ep_visibility_scope,
    is_id_visible,
    resolve_visible_ids,
)
from .projection_eviction import _graph_query
from .source_credibility import TIER_ORDER, canonical_tier, resolve_tier

# ── Canonical binding & persisted drift reconciliation state ─────────────────
# Canonical binding (preserved on the node, owned by the external system):
CANONICAL_BINDING_PROPS: frozenset[str] = frozenset({
    "canonicalSystem",
    "externalId",
    "lastSyncedAt",
    "officialState",
})

# Reconciliation action state persisted on the node. Episode-scoped by a snapshot
# of ``lastSyncedAt`` so a re-sync (next sync) naturally lapses snooze/dismiss.
# Stripped from raw-property read/export payloads whenever a caller-visibility
# scope is active (see ``tortoise/ep_visibility.py``).
DRIFT_ACTION_PROPS: frozenset[str] = frozenset(DRIFT_STATE_PROPS)

_DRIFT_SNOOZE_PROPS = (
    "driftSnoozedAt",
    "driftSnoozedBy",
    "driftSnoozedUntilSync",
    "driftSnoozedReason",
)
_DRIFT_DISMISS_PROPS = (
    "driftDismissedAt",
    "driftDismissedBy",
    "driftDismissedAtSync",
    "driftDismissReason",
)

# ── Provider-agnostic canonical system registry ──────────────────────────────
# Public OSS connectors registered by default. Zero managed-provider systems here
# (#14934 D2): callers register any additional canonical system they sync from.
_DEFAULT_CANONICAL_SYSTEMS: dict[str, str] = {
    "github": "GitHub",
    "linear": "Linear",
}
_CANONICAL_SYSTEMS: dict[str, str] = dict(_DEFAULT_CANONICAL_SYSTEMS)


def _system_key(name: str) -> str:
    return str(name or "").strip().lower()


def register_canonical_system(name: str, *, display_name: str | None = None) -> str:
    """Register a canonical external system of record (provider-agnostic).

    Returns the display name stored for the system. Idempotent.
    """
    key = _system_key(name)
    if not key:
        raise ValueError("canonical system name must be a non-empty string")
    display = (display_name or str(name)).strip() or key
    _CANONICAL_SYSTEMS[key] = display
    return display


def unregister_canonical_system(name: str) -> None:
    """Remove a registered canonical system (no-op when absent)."""
    _CANONICAL_SYSTEMS.pop(_system_key(name), None)


def reset_canonical_systems() -> None:
    """Restore the default registry (public OSS connectors only)."""
    _CANONICAL_SYSTEMS.clear()
    for key, display in _DEFAULT_CANONICAL_SYSTEMS.items():
        _CANONICAL_SYSTEMS[key] = display


def registered_canonical_systems() -> dict[str, str]:
    """Return a copy of the registered ``{key: display_name}`` map."""
    return dict(_CANONICAL_SYSTEMS)


def canonical_system_display(name: str) -> str:
    """Display name for a canonical system (registered display or given name)."""
    key = _system_key(name)
    return _CANONICAL_SYSTEMS.get(key, str(name).strip() or key)


# ── Provider-agnostic writeback adapters ─────────────────────────────────────
WritebackAdapter = Callable[[dict[str, Any]], dict[str, Any]]
_WRITEBACK_ADAPTERS: dict[str, WritebackAdapter] = {}


def register_writeback_adapter(system_name: str, adapter: WritebackAdapter) -> None:
    """Register a provider-agnostic writeback callback for ``system_name``.

    The adapter receives the writeback request dict and returns a dict with
    ``confirmed: bool`` and optionally ``synced_at`` (ISO timestamp of the
    confirmed re-sync) and ``official_state`` (snapshot returned by the external
    system after the write). Raising surfaces an error to the caller.
    """
    if not callable(adapter):
        raise TypeError("writeback adapter must be callable")
    _WRITEBACK_ADAPTERS[_system_key(system_name)] = adapter


def unregister_writeback_adapter(system_name: str) -> None:
    """Remove a registered writeback adapter (no-op when absent)."""
    _WRITEBACK_ADAPTERS.pop(_system_key(system_name), None)


def reset_writeback_adapters() -> None:
    """Clear every registered writeback adapter (restores the OSS dry-run seam)."""
    _WRITEBACK_ADAPTERS.clear()


def _default_dry_run_writeback(request: dict[str, Any]) -> dict[str, Any]:
    """OSS default writeback seam: records intent, never fabricates a sync.

    No external system is contacted, so the seam reports ``confirmed: False``.
    Drift only reconverges once a real provider-agnostic adapter confirms and
    returns the re-sync timestamp."""
    return {
        "confirmed": False,
        "mode": "dry_run",
        "dry_run": True,
        "synced_at": None,
    }


# ── Time helpers ─────────────────────────────────────────────────────────────
def _now_dt() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _now_dt().isoformat()


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)).isoformat()


# ── Visibility helpers (#16596 / perm-d7) ────────────────────────────────────
def _is_visible_to_caller(
    node_id: str | None,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> bool:
    if not node_id:
        return False
    if visibility is not None:
        allowed_ids = getattr(visibility, "allowed_ids", None)
        if allowed_ids is not None and node_id not in allowed_ids:
            return False
        allows = getattr(visibility, "allows_node", None)
        if callable(allows) and not bool(allows(node_id)):
            return False
    return not (vis_set is not None and not is_id_visible(node_id, vis_set))


def _resolve_visibility_scope(
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> tuple[Any, frozenset[str] | None]:
    vis_set = resolve_visible_ids(
        frozenset(visible_ids) if visible_ids is not None else None
    )
    if vis_set is None:
        vis_set = current_ep_visibility_scope()
    return visibility, vis_set


# ── Official state / signal helpers ──────────────────────────────────────────
def _parse_official_state(raw: Any) -> Any:
    """Decode the Official State snapshot (JSON object/list or plain string)."""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                return json.loads(stripped)
            except ValueError:
                return raw
        return raw
    return raw


def encode_official_state(value: Any) -> str:
    """Encode an Official State snapshot into the stored graph scalar."""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _decode_external_ids(props: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = props.get("externalIds")
    if raw is None:
        return []
    try:
        from .projection.entities import normalize_external_ids

        return list(normalize_external_ids(raw) or [])
    except Exception:
        return []


def canonical_binding_from_props(props: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Extract canonical binding metadata from a node's properties, or ``None``.

    Explicit binding wins: ``canonicalSystem`` + ``externalId`` (+ optional
    ``lastSyncedAt`` / ``officialState``). When those are absent, the node's
    ``externalIds`` records are consulted for a provider that is a registered
    canonical system (public OSS ``github`` / ``linear`` by default, or any
    registered system).
    """
    if not isinstance(props, Mapping):
        return None
    system_raw = props.get("canonicalSystem") or props.get("canonical_system")
    external_raw = props.get("externalId") or props.get("external_id")
    last_synced = props.get("lastSyncedAt") or props.get("last_synced_at")
    official_raw = (
        props.get("officialState")
        if props.get("officialState") is not None
        else props.get("official_state")
    )

    if isinstance(system_raw, str) and system_raw.strip() and isinstance(external_raw, str) and external_raw.strip():
        key = _system_key(system_raw)
        return {
            "system_key": key,
            "system_name": canonical_system_display(system_raw),
            "external_id": external_raw.strip(),
            "last_synced_at": str(last_synced) if isinstance(last_synced, str) and last_synced.strip() else None,
            "official_state": _parse_official_state(official_raw),
        }

    for rec in _decode_external_ids(props):
        provider = rec.get("provider")
        ext = rec.get("id")
        if not isinstance(provider, str) or not isinstance(ext, str):
            continue
        key = _system_key(provider)
        if key in _CANONICAL_SYSTEMS:
            return {
                "system_key": key,
                "system_name": canonical_system_display(provider),
                "external_id": ext.strip(),
                "last_synced_at": str(last_synced) if isinstance(last_synced, str) and last_synced.strip() else None,
                "official_state": _parse_official_state(official_raw),
            }
    return None


_TRUTHY = frozenset({"true", "1", "yes", "y", "t"})
_CONTRADICTS_FLAGS = (
    "contradictsOfficialState",
    "contradictsOfficial",
    "contradictsCanonical",
    "contradicts_official_state",
    "contradicts_official",
)
_STATUS_OBSERVATION_KEYS = (
    "signalStatus",
    "reportedStatus",
    "observedStatus",
    "contradictsStatus",
    "contradicts_status",
)


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return False


def _signal_contradicts_official(
    sig_props: Mapping[str, Any],
    official_state: Any,
    binding: Mapping[str, Any],
    entity_id: str,
) -> bool:
    """Deterministic structured contradiction check (no LLM, provider-agnostic)."""
    for flag in _CONTRADICTS_FLAGS:
        if _is_truthy(sig_props.get(flag)):
            return True
    ref = sig_props.get("contradicts")
    if isinstance(ref, str) and ref.strip():
        ref_clean = ref.strip()
        # A bare system name is deliberately NOT a target: naming only the
        # system would contradict every entity bound to it.
        targets = {
            str(binding.get("external_id") or ""),
            str(entity_id or ""),
            f"{binding.get('system_name')}:{binding.get('external_id')}",
            f"{binding.get('system_key')}:{binding.get('external_id')}",
        }
        targets.discard("")
        if ref_clean in targets:
            return True

    official_status: str | None = None
    if isinstance(official_state, Mapping):
        raw_status = official_state.get("status") or official_state.get("state")
        if isinstance(raw_status, str) and raw_status.strip():
            official_status = raw_status.strip().lower()
    elif isinstance(official_state, str) and official_state.strip():
        official_status = official_state.strip().lower()
    if official_status is not None:
        for key in _STATUS_OBSERVATION_KEYS:
            val = sig_props.get(key)
            if isinstance(val, str) and val.strip() and val.strip().lower() != official_status:
                return True
    return False


# Observation/evidence-age clock preference for a signal node: explicit
# ``observedAt`` first, then the repo's canonical evidence-age clock
# ``sourceDate`` / ``validFrom`` / ``startedAt`` / ``createdAt`` / ``ingestedAt``
# (see source_credibility), so a Source's node-creation/update metadata never
# re-freshens old evidence and an old Source is never mistaken for a post-sync
# observation. ``updatedAt`` is last: metadata bumps cannot resurrect a stale
# signal.
_SIGNAL_EXPLICIT_AT_KEYS = (
    "observedAt",
    "observed_at",
    "sourceDate",
    "source_date",
    "validFrom",
    "valid_from",
    "startedAt",
    "started_at",
)
_SIGNAL_OBSERVED_AT_KEYS = (
    *_SIGNAL_EXPLICIT_AT_KEYS,
    "createdAt",
    "created_at",
    "ingestedAt",
    "ingested_at",
    "timestamp",
    "updatedAt",
    "updated_at",
)


def _signal_observed_at(sig_props: Mapping[str, Any]) -> str | None:
    for key in _SIGNAL_OBSERVED_AT_KEYS:
        val = sig_props.get(key)
        if isinstance(val, str) and val.strip() and _parse_ts(val.strip()) is not None:
            return val.strip()
    return None


def _signal_explicit_observed_at(sig_props: Mapping[str, Any]) -> str | None:
    """Only the signal's own evidence clock — never its node-creation
    metadata (``createdAt`` / ``ingestedAt``), which would re-freshen old
    evidence extracted after the last sync."""
    for key in _SIGNAL_EXPLICIT_AT_KEYS:
        val = sig_props.get(key)
        if isinstance(val, str) and val.strip() and _parse_ts(val.strip()) is not None:
            return val.strip()
    return None


def _signal_text(sig_props: Mapping[str, Any], sid: str) -> str:
    for key in ("name", "content", "title", "statement", "description", "url"):
        val = sig_props.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return sid


def _signal_declared_tier(sig_props: Mapping[str, Any]) -> str | None:
    tier_raw = sig_props.get("credibilityTier") or sig_props.get("credibility_tier")
    source_kind = (
        sig_props.get("sourceKind")
        or sig_props.get("source_kind")
        or sig_props.get("sourceType")
        or sig_props.get("documentKind")
    )
    if isinstance(tier_raw, str) and tier_raw.strip():
        mapped = canonical_tier(tier_raw.strip())
        if mapped:
            return mapped
    if isinstance(tier_raw, str) and isinstance(source_kind, str):
        resolved = resolve_tier(tier_raw.strip(), source_kind.strip())
        if resolved:
            return resolved
    if isinstance(source_kind, str) and source_kind.strip():
        resolved = resolve_tier(None, source_kind.strip())
        if resolved:
            return resolved
    return None


def _visible_provenance_sources(
    proj: Any,
    signal_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Props of the caller-visible ``:Source`` nodes linked to a signal node
    in either provenance direction."""
    if not signal_id:
        return []
    try:
        rows = proj.g.ro_query(
            "MATCH (m)-[:references|extractedFrom]->(s:Source) "
            "WHERE coalesce(m.id, m.eventId, m.url) = $sid "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp "
            "UNION "
            "MATCH (s:Source)-[:references]->(m) "
            "WHERE coalesce(m.id, m.eventId, m.url) = $sid "
            "RETURN DISTINCT coalesce(s.id, s.url) AS sid, properties(s) AS sp",
            params={"sid": signal_id},
        ).result_set
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for sid, sp in rows:
        if not sid or not _is_visible_to_caller(str(sid), visibility=visibility, vis_set=vis_set):
            continue
        out.append(dict(sp or {}))
    return out


def _best_tier_from_sources(source_props: list[dict[str, Any]]) -> str | None:
    best: str | None = None
    for props in source_props:
        tier = _signal_declared_tier(props)
        if tier and (best is None or TIER_ORDER.get(tier, 99) < TIER_ORDER.get(best, 99)):
            best = tier
    return best


def _latest_source_date(source_props: list[dict[str, Any]]) -> str | None:
    """Freshest evidence date across the signal's visible provenance sources."""
    best: str | None = None
    best_dt: datetime | None = None
    for props in source_props:
        raw = _signal_explicit_observed_at(props) or _signal_observed_at(props)
        if not raw:
            continue
        dt = _parse_ts(raw)
        if dt is None:
            if best is None:
                best = raw
            continue
        if best_dt is None or dt > best_dt:
            best, best_dt = raw, dt
    return best


def _inherit_tier_from_sources(
    proj: Any,
    signal_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> str | None:
    """Best (most credible) tier among caller-visible ``:Source`` nodes linked
    to a signal node."""
    return _best_tier_from_sources(
        _visible_provenance_sources(
            proj, signal_id, visibility=visibility, vis_set=vis_set
        )
    )


_SIGNAL_REL_TYPES = (
    "references",
    "extractedFrom",
    "aboutObject",
    "aboutSubject",
    "aboutPoint",
    "aboutEvent",
    "mentions",
    "contradicts",
    "disputes",
)


def fetch_entity_signals(
    proj: Any,
    node_id: str,
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch caller-visible internal signal nodes linked to ``node_id``.

    A signal is a non-SKOS neighbor reachable through a provenance/claim/about/
    contradiction relationship. Signals hidden from the caller's visibility
    scope are excluded BEFORE contradiction evaluation (#16596 / perm-d7).
    """
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    rel_list = ", ".join(f"'{r}'" for r in _SIGNAL_REL_TYPES)
    rows = proj.g.ro_query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId, n.url) = $nid "
        "MATCH (n)-[r]-(m) "
        f"WHERE type(r) IN [{rel_list}] "
        "AND NOT m:Concept AND NOT m:ConceptScheme AND NOT m:Tag AND NOT m:GraphEvent "
        "RETURN DISTINCT coalesce(m.id, m.eventId, m.url) AS sid, labels(m) AS labels, properties(m) AS props",
        params={"nid": node_id},
    ).result_set
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sid, labels, raw_props in rows:
        if not sid:
            continue
        sid_str = str(sid)
        if sid_str == node_id or sid_str in seen:
            continue
        if not _is_visible_to_caller(sid_str, visibility=visibility, vis_set=vis_set):
            continue
        seen.add(sid_str)
        props = dict(raw_props or {})
        prov_sources = _visible_provenance_sources(
            proj, sid_str, visibility=visibility, vis_set=vis_set
        )
        tier = _signal_declared_tier(props)
        if tier is None:
            tier = _best_tier_from_sources(prov_sources)
        # Prefer the signal's own evidence clock, then its visible provenance
        # sources' clock, and only then node-creation metadata — so a Point/
        # Event extracted after the sync from old evidence is not re-freshened.
        observed_at = _signal_explicit_observed_at(props)
        if observed_at is None:
            observed_at = _latest_source_date(prov_sources) or _signal_observed_at(props)
        out.append({
            "id": sid_str,
            "labels": list(labels or []),
            "text": _signal_text(props, sid_str),
            "credibility_tier": tier,
            "observed_at": observed_at,
            "props": props,
        })
    # Deterministic order: newest observation first, then id.
    out.sort(key=lambda s: (str(s.get("observed_at") or ""), s["id"]), reverse=True)
    return out


# ── Reality Confidence & ranking (Invariants 1-3) ────────────────────────────
# Credibility-tier weights for contradicting signals. Derived from the
# source_credibility T0-T4 tier model (T0 highest authority, T4 unverified).
_TIER_SIGNAL_WEIGHT: dict[str, float] = {
    "T0": 1.00,
    "T1": 0.90,
    "T2": 0.75,
    "T3": 0.55,
    "T4": 0.35,
}
_UNTIERED_SIGNAL_WEIGHT = 0.45
_RECENCY_HALF_LIFE_DAYS = 30.0
_RECENCY_FLOOR = 0.15

_ALTITUDE_WEIGHT: dict[str, float] = {
    "spine": 1.0,
    "execution": 0.7,
    "ops": 0.45,
}
_DEFAULT_ALTITUDE_WEIGHT = 0.6

# Queue priority blend weights — severity (reality-confidence drop) dominates,
# then grounding/altitude importance, then recency.
_PRIORITY_SEVERITY_W = 0.60
_PRIORITY_IMPORTANCE_W = 0.25
_PRIORITY_RECENCY_W = 0.15


def _recency_factor(age_days: float) -> float:
    age = max(0.0, float(age_days))
    decay = 0.5 ** (age / _RECENCY_HALF_LIFE_DAYS)
    return max(_RECENCY_FLOOR, decay)


def _sync_snapshot_matches(snapshot: Any, current: str | None) -> bool:
    """Compare an episode snapshot with ``lastSyncedAt`` by instant, never by
    raw string serialization (equivalent ISO spellings are the same sync)."""
    snap_raw = str(snapshot) if snapshot is not None else ""
    curr_raw = str(current) if current is not None else ""
    if not snap_raw and not curr_raw:
        return True
    snap_dt = _parse_ts(snapshot)
    curr_dt = _parse_ts(current)
    if snap_dt is not None and curr_dt is not None:
        return snap_dt == curr_dt
    return snap_raw == curr_raw


def _drift_status_for(
    props: Mapping[str, Any],
    last_synced_at: str | None,
    *,
    has_drift: bool,
) -> str:
    """Derive the item status; snooze/dismiss are episode-scoped by ``lastSyncedAt``."""
    if not has_drift:
        return "clean"
    dismissed_at = props.get("driftDismissedAt")
    if dismissed_at is not None and _sync_snapshot_matches(
        props.get("driftDismissedAtSync"), last_synced_at
    ):
        return "dismissed"
    snoozed_at = props.get("driftSnoozedAt")
    if snoozed_at is not None and _sync_snapshot_matches(
        props.get("driftSnoozedUntilSync"), last_synced_at
    ):
        return "snoozed"
    return "drift"


def evaluate_entity_drift(
    entity_id: str,
    node_props: Mapping[str, Any],
    signals: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    importance: float | None = None,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """Evaluate dual-layer drift for one canonical-bound entity.

    Returns ``None`` when the entity has no canonical binding. Otherwise returns
    the derived drift record (with ``status`` in ``clean | drift | snoozed |
    dismissed``). NEVER mutates ``official_state`` or any persisted EP field.
    """
    binding = canonical_binding_from_props(node_props)
    if binding is None:
        return None

    ref_now = now or _now_dt()
    last_synced_iso = binding["last_synced_at"]
    last_synced_dt = _parse_ts(last_synced_iso)

    contradicting: list[dict[str, Any]] = []
    for sig in signals:
        sig_id = str(sig.get("id") or "")
        if not sig_id:
            continue
        if not _is_visible_to_caller(sig_id, visibility=visibility, vis_set=vis_set):
            continue
        props = sig.get("props") if isinstance(sig.get("props"), Mapping) else {}
        if not _signal_contradicts_official(
            props, binding.get("official_state"), binding, entity_id
        ):
            continue
        sig_ts = _parse_ts(sig.get("observed_at"))
        # Fresher-than-sync gate: a signal observed at or before the last sync
        # is already incorporated into that sync and cannot drive drift. A
        # signal with no parseable observation time cannot be shown to be
        # fresher than the sync either, so it is excluded (never treated as
        # "now").
        if last_synced_dt is not None and (sig_ts is None or sig_ts <= last_synced_dt):
            continue
        if sig_ts is not None:
            age_days: float | None = max(
                0.0, (ref_now - sig_ts).total_seconds() / 86400.0
            )
            recency = _recency_factor(age_days)
        else:
            # No sync baseline and no observation time: keep it low-weight.
            age_days = None
            recency = _RECENCY_FLOOR
        tier = sig.get("credibility_tier")
        base_weight = _TIER_SIGNAL_WEIGHT.get(str(tier or ""), _UNTIERED_SIGNAL_WEIGHT)
        weight = max(0.0, min(0.999999, base_weight * recency))
        contradicting.append({
            "id": sig_id,
            "text": str(sig.get("text") or sig_id),
            "credibility_tier": tier,
            "observed_at": sig.get("observed_at"),
            "age_days": round(age_days, 4) if age_days is not None else None,
            "recency": round(recency, 6),
            "weight": round(weight, 6),
        })

    contradicting.sort(key=lambda s: (-float(s["weight"]), s["id"]))
    has_drift = bool(contradicting)

    if has_drift:
        # Noisy-OR corroboration: independent corroborating signals accumulate
        # contradiction pressure with diminishing returns.
        survival = 1.0
        for s in contradicting:
            survival *= 1.0 - float(s["weight"])
        pressure = max(0.0, min(1.0, 1.0 - survival))
        reality_confidence = round(max(0.0, min(1.0, 1.0 - pressure)), 4)
        severity = round(1.0 - reality_confidence, 4)
        recency_score = max(float(s["recency"]) for s in contradicting)
        newest_observed = max(
            (str(s.get("observed_at") or "") for s in contradicting),
            default="",
        )
    else:
        reality_confidence = 1.0
        severity = 0.0
        recency_score = 0.0
        newest_observed = None

    importance_score = (
        round(max(0.0, min(1.0, float(importance))), 4)
        if importance is not None
        else _importance_from_props(node_props)
    )
    priority = round(
        _PRIORITY_SEVERITY_W * severity
        + _PRIORITY_IMPORTANCE_W * importance_score
        + _PRIORITY_RECENCY_W * float(recency_score),
        6,
    )
    status = _drift_status_for(node_props, last_synced_iso, has_drift=has_drift)

    return {
        "entity_id": entity_id,
        "entity_name": str(
            node_props.get("name")
            or node_props.get("title")
            or node_props.get("url")
            or entity_id
        ),
        "system_name": binding["system_name"],
        "system_key": binding["system_key"],
        "external_id": binding["external_id"],
        "last_synced_at": last_synced_iso,
        "official_state": binding["official_state"],
        "contradicting_signals": contradicting,
        "reality_confidence": reality_confidence,
        "severity": severity,
        "importance": importance_score,
        "recency": round(float(recency_score), 6),
        "newest_signal_at": newest_observed,
        "priority": priority,
        "status": status,
        "has_drift": has_drift,
        "headline": f"Out of sync with {binding['system_name']}",
        "official_state_preserved": True,
    }


def _importance_from_props(node_props: Mapping[str, Any]) -> float:
    altitude = node_props.get("altitude")
    if isinstance(altitude, str) and altitude in _ALTITUDE_WEIGHT:
        return round(_ALTITUDE_WEIGHT[altitude], 4)
    return round(_DEFAULT_ALTITUDE_WEIGHT, 4)


def _entity_importance(
    proj: Any,
    entity_id: str,
    labels: Sequence[str],
    props: Mapping[str, Any],
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
    now: datetime | None = None,
) -> float:
    """Grounding/altitude importance in ``[0, 1]`` (derived, zero persistence)."""
    altitude = props.get("altitude")
    if not (isinstance(altitude, str) and altitude in _ALTITUDE_WEIGHT):
        kind = (
            props.get("objectKind")
            or props.get("subjectKind")
            or props.get("pointKind")
            or props.get("eventKind")
            or props.get("documentKind")
        )
        layer = next(
            (lbl for lbl in ("Object", "Subject", "Point", "Event", "Source") if lbl in set(labels or ())),
            "Object",
        )
        try:
            from .sense_making import resolve_kind_altitude

            altitude = resolve_kind_altitude(
                str(kind) if kind else None, layer, proj=proj
            )
        except Exception:
            altitude = None
    alt_weight = _ALTITUDE_WEIGHT.get(altitude, _DEFAULT_ALTITUDE_WEIGHT)

    grounding_score = 0.0
    try:
        from .probabilistic_supersession import fetch_node_grounding

        grounding, _locked = fetch_node_grounding(
            proj, entity_id, visibility=visibility, vis_set=vis_set
        )
        grounding_score = float((grounding or {}).get("score") or 0.0)
    except Exception:
        grounding_score = 0.0
    return round(min(1.0, max(0.0, 0.5 * grounding_score + 0.5 * alt_weight)), 4)


# ── Read surface ─────────────────────────────────────────────────────────────
def read_visible_drift_state(
    proj: Any,
    node_props: Mapping[str, Any],
    *,
    labels: Sequence[str] | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Return the caller-visible drift record for one entity, or ``None``.

    ``None`` means the entity has no canonical binding. Hidden contradicting
    signals are filtered BEFORE evaluation so an unauthorized caller sees a
    clean state (zero drift leak, zero confidence drop) — #16596 / perm-d7.
    """
    binding = canonical_binding_from_props(node_props)
    if binding is None:
        return None
    entity_id = str(
        node_props.get("id") or node_props.get("eventId") or node_props.get("url") or ""
    )
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    if entity_id and not _is_visible_to_caller(entity_id, visibility=visibility, vis_set=vis_set):
        return None
    signals = (
        fetch_entity_signals(proj, entity_id, visibility=visibility, visible_ids=visible_ids)
        if entity_id
        else []
    )
    importance = (
        _entity_importance(
            proj, entity_id, list(labels or ()), node_props,
            visibility=visibility, vis_set=vis_set, now=now,
        )
        if entity_id
        else _importance_from_props(node_props)
    )
    return evaluate_entity_drift(
        entity_id,
        node_props,
        signals,
        now=now,
        importance=importance,
        visibility=visibility,
        vis_set=vis_set,
    )


def _load_entity(
    proj: Any,
    entity_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Resolve one entity fail-closed; raise ``SenseMakingNotFoundError`` when
    missing or hidden (never echoes hidden details)."""
    from .sense_making import SenseMakingNotFoundError, _entity_id_of, _ro_resolve_entity

    resolved = _ro_resolve_entity(proj.g, entity_id)
    if resolved is None:
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    labels, raw_props = resolved
    props = dict(raw_props or {})
    canonical = _entity_id_of(props) or entity_id
    if not _is_visible_to_caller(canonical, visibility=visibility, vis_set=vis_set):
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    return canonical, list(labels or []), props


def _require_binding(
    proj: Any,
    entity_id: str,
    *,
    visibility: Any = None,
    vis_set: frozenset[str] | None = None,
) -> tuple[str, list[str], dict[str, Any], dict[str, Any]]:
    from .sense_making import SenseMakingNotFoundError

    canonical, labels, loaded = _load_entity(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    binding = canonical_binding_from_props(loaded)
    if binding is None:
        raise SenseMakingNotFoundError(f"Drift item not found: {entity_id!r}")
    return canonical, labels, loaded, binding


def list_drift_queue(
    sdk: Any,
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    limit: int = 50,
    base_can_write: bool = False,
    write_authority_policy: Any = None,
    promotion_policy: Any = None,
    graph_id: str | None = None,
    hosted: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the ranked caller-visible Drift Queue ("Out of sync with {System}").

    Excludes clean, actively snoozed (until ``lastSyncedAt`` advances), and
    dismissed items. Ranks by severity (reality-confidence drop), then
    grounding/altitude importance, then recency. Every item carries per-item
    ``capabilities`` (``can_writeback`` from the OSS ``WriteAuthorityPolicy``
    hook, fail-closed ``False`` by default) and a ``?drawer=drift`` deep link.
    """
    from .sense_making import build_workspace_url, resolve_item_capabilities

    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    cap = max(1, min(int(50 if limit is None else limit), 200))

    rows = proj.g.ro_query(
        "MATCH (n) "
        "WHERE coalesce(n.id, n.eventId, n.url) IS NOT NULL "
        "AND (n.canonicalSystem IS NOT NULL OR n.canonical_system IS NOT NULL "
        "     OR n.externalIds IS NOT NULL) "
        "RETURN coalesce(n.id, n.eventId, n.url) AS eid, labels(n) AS labels, "
        "       properties(n) AS props"
    ).result_set

    items: list[dict[str, Any]] = []
    for eid, labels, raw_props in rows:
        if not eid:
            continue
        eid_str = str(eid)
        if not _is_visible_to_caller(eid_str, visibility=visibility, vis_set=vis_set):
            continue
        props = dict(raw_props or {})
        if canonical_binding_from_props(props) is None:
            continue
        labels_list = list(labels or [])
        signals = fetch_entity_signals(
            proj, eid_str, visibility=visibility, visible_ids=visible_ids
        )
        importance = _entity_importance(
            proj, eid_str, labels_list, props,
            visibility=visibility, vis_set=vis_set, now=now,
        )
        record = evaluate_entity_drift(
            eid_str,
            props,
            signals,
            now=now,
            importance=importance,
            visibility=visibility,
            vis_set=vis_set,
        )
        if record is None or record["status"] != "drift":
            continue
        item_caps = resolve_item_capabilities(
            eid_str,
            can_write=bool(base_can_write),
            promotion_policy=promotion_policy,
            write_authority_policy=write_authority_policy,
        )
        record["capabilities"] = item_caps
        try:
            record["workspace_url"] = build_workspace_url(
                "entity",
                eid_str,
                graph_id=graph_id,
                drawer="drift",
                hosted=hosted,
            )
        except Exception:
            record["workspace_url"] = None
        items.append(record)

    # Ranked by (severity / reality-confidence drop, importance, recency, id).
    items.sort(
        key=lambda r: (
            -float(r.get("severity") or 0.0),
            -float(r.get("importance") or 0.0),
            -float(r.get("recency") or 0.0),
            str(r.get("entity_id") or ""),
        )
    )
    total = len(items)
    return {
        "items": items[:cap],
        "total": total,
        "count": len(items[:cap]),
        "ranking": ["severity", "importance", "recency"],
    }


# ── Reconciliation actions (reversible) ──────────────────────────────────────
def _set_node_props(
    proj: Any,
    entity_id: str,
    updates: Mapping[str, Any],
    *,
    labels: Sequence[str] | None = None,
) -> None:
    if not updates:
        return
    set_parts: list[str] = []
    params: dict[str, Any] = {"nid": entity_id}
    for idx, (key, value) in enumerate(updates.items()):
        if value is None:
            set_parts.append(f"n.{key} = null")
        else:
            pk = f"p{idx}"
            params[pk] = value
            set_parts.append(f"n.{key} = ${pk}")
    where = "coalesce(n.id, n.eventId, n.url) = $nid"
    label_list = [str(lbl) for lbl in (labels or ()) if lbl]
    if label_list:
        # Scope the write to the resolved node's labels so a shared id across
        # labels cannot stamp drift state onto a different entity kind.
        params["node_labels"] = label_list
        where += " AND any(l IN labels(n) WHERE l IN $node_labels)"
    _graph_query(
        proj.g,
        "MATCH (n) WHERE " + where + " SET " + ", ".join(set_parts),
        params,
    )


def _snapshot_sync(last_synced_at: str | None) -> str:
    return last_synced_at or ""


def _visible_contradicting_signals(
    proj: Any,
    entity_id: str,
    props: Mapping[str, Any],
    *,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    state = read_visible_drift_state(
        proj, {**props, "id": entity_id}, visibility=visibility, visible_ids=visible_ids, now=now
    )
    if not state:
        return []
    return list(state.get("contradicting_signals") or [])


def _reload_props(
    proj: Any,
    entity_id: str,
    visibility: Any,
    vis_set: frozenset[str] | None,
) -> dict[str, Any]:
    """Re-read the entity after a reconciliation write.

    Fail closed: a failed reload raises rather than returning ``{}`` (which
    would read as ``clean``/``reconverged`` over an unverified write).
    """
    _canonical, _labels, props = _load_entity(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    return props


def perform_drift_writeback(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Authorized writeback to the canonical external system.

    Gated by ``WriteAuthorityPolicy`` at the route layer (fail closed ``403
    INSUFFICIENT_WRITEBACK_AUTHORITY``). Invokes the registered provider-
    agnostic writeback adapter (default OSS dry-run hook). On confirmed re-sync
    the node's ``lastSyncedAt`` advances, so signals older than the new sync no
    longer drive drift and the item reconverges to clean. The Official State is
    never overwritten by contradicting internal signals.
    """
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    requested_at = _iso(ref_now)
    signals = _visible_contradicting_signals(
        proj, canonical, props, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )

    request_payload: dict[str, Any] = {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "system_key": binding["system_key"],
        "external_id": binding["external_id"],
        "official_state": binding["official_state"],
        "contradicting_signals": [
            {
                "id": s.get("id"),
                "text": s.get("text"),
                "credibility_tier": s.get("credibility_tier"),
                "observed_at": s.get("observed_at"),
                "weight": s.get("weight"),
            }
            for s in signals
        ],
        "actor_id": actor_id,
        "reason": reason,
        "requested_at": requested_at,
    }

    adapter = _WRITEBACK_ADAPTERS.get(binding["system_key"], _default_dry_run_writeback)
    try:
        adapter_result = adapter(request_payload) or {}
    except Exception as exc:  # surface adapter failure clearly
        raise RuntimeError(
            f"writeback adapter for {binding['system_name']!r} failed: {exc}"
        ) from exc

    # Strict booleans only: bool("false") is True, and a malformed adapter
    # must never fail open into a reconverged state.
    confirmed = adapter_result.get("confirmed") is True
    mode = str(adapter_result.get("mode") or ("dry_run" if adapter is _default_dry_run_writeback else "adapter"))
    raw_dry = adapter_result.get("dry_run")
    dry_run = (
        raw_dry
        if isinstance(raw_dry, bool)
        else (adapter is _default_dry_run_writeback)
    )
    new_last_synced = (
        str(adapter_result.get("synced_at") or adapter_result.get("last_synced_at") or requested_at)
        if confirmed
        else None
    )
    new_official = adapter_result.get("official_state") if confirmed else None

    intent = {
        "at": requested_at,
        "by": actor_id,
        "reason": reason,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "mode": mode,
        "confirmed": confirmed,
        "signal_ids": [s.get("id") for s in signals],
    }
    updates: dict[str, Any] = {
        "driftWritebackAt": requested_at,
        "driftWritebackBy": actor_id,
        "driftWritebackMode": mode,
        "driftWritebackIntent": json.dumps(intent, sort_keys=True, separators=(",", ":"), default=str),
    }
    if confirmed:
        updates["lastSyncedAt"] = new_last_synced
        updates["driftLastSyncSource"] = "writeback"
        updates["driftLastSyncAt"] = new_last_synced
        if new_official is not None:
            updates["officialState"] = encode_official_state(new_official)
        # Confirmed re-sync closes the drift episode: lapse episode-scoped actions.
        for key in _DRIFT_SNOOZE_PROPS + _DRIFT_DISMISS_PROPS:
            updates[key] = None
    _set_node_props(proj, canonical, updates, labels=labels)

    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    status_after = (after or {}).get("status") or "unknown"
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "writeback",
        "writeback": {
            "confirmed": confirmed,
            "mode": mode,
            "dry_run": dry_run,
            "requested_at": requested_at,
            "requested_by": actor_id,
            "reason": reason,
            "signal_count": len(signals),
        },
        "last_synced_at": (after or {}).get("last_synced_at") or new_last_synced or binding["last_synced_at"],
        "official_state": (after or {}).get("official_state", binding["official_state"]),
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "status": status_after,
        "reconverged": confirmed and status_after == "clean",
        # Writeback pushes to the external canonical system; there is no local
        # undo endpoint (re-sync/another writeback is the reversal path).
        "reversible": False,
        "capabilities": None,
    }


def set_drift_snooze(
    sdk: Any,
    entity_id: str,
    *,
    snoozed: bool = True,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Snooze drift until ``lastSyncedAt`` advances (next sync) or explicit
    un-snooze. Reversible."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    if snoozed:
        updates: dict[str, Any] = {
            "driftSnoozedAt": at,
            "driftSnoozedBy": actor_id,
            "driftSnoozedUntilSync": _snapshot_sync(binding["last_synced_at"]),
            "driftSnoozedReason": reason,
        }
        action = "snooze"
    else:
        updates = {key: None for key in _DRIFT_SNOOZE_PROPS}
        action = "unsnooze"
    _set_node_props(proj, canonical, updates, labels=labels)
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": action,
        "snoozed": bool(snoozed) and (after or {}).get("status") == "snoozed",
        "snoozed_at": at if snoozed else None,
        "snoozed_until_sync": _snapshot_sync(binding["last_synced_at"]) if snoozed else None,
        "status": (after or {}).get("status") or "unknown",
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "last_synced_at": (after or {}).get("last_synced_at") or binding["last_synced_at"],
        "reversible": True,
    }


def dismiss_drift(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Dismiss the drift alert with audit metadata (reversible via
    :func:`restore_drift` for the 8-second Undo toast)."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    _set_node_props(
        proj,
        canonical,
        {
            "driftDismissedAt": at,
            "driftDismissedBy": actor_id,
            "driftDismissedAtSync": _snapshot_sync(binding["last_synced_at"]),
            "driftDismissReason": reason,
        },
        labels=labels,
    )
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "dismiss",
        "dismissed": (after or {}).get("status") == "dismissed",
        "dismissed_at": at,
        "dismissed_by": actor_id,
        "reason": reason,
        "status": (after or {}).get("status") or "unknown",
        "reversible": True,
        "undo_window_seconds": 8,
    }


def restore_drift(
    sdk: Any,
    entity_id: str,
    *,
    actor_id: str | None = None,
    reason: str | None = None,
    visibility: Any = None,
    visible_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Undo dismiss/snooze — restores the drift alert into the active queue."""
    proj = sdk._get_proj()
    visibility, vis_set = _resolve_visibility_scope(visibility, visible_ids)
    canonical, labels, _props, binding = _require_binding(
        proj, entity_id, visibility=visibility, vis_set=vis_set
    )
    ref_now = now or _now_dt()
    at = _iso(ref_now)
    updates: dict[str, Any] = {
        "driftRestoredAt": at,
        "driftRestoredBy": actor_id,
        "driftRestoreReason": reason,
    }
    for key in _DRIFT_SNOOZE_PROPS + _DRIFT_DISMISS_PROPS:
        updates[key] = None
    _set_node_props(proj, canonical, updates, labels=labels)
    refreshed = _reload_props(proj, canonical, visibility, vis_set)
    after = read_visible_drift_state(
        proj, {**refreshed, "id": canonical}, visibility=visibility, visible_ids=visible_ids, now=ref_now
    )
    return {
        "entity_id": canonical,
        "system_name": binding["system_name"],
        "external_id": binding["external_id"],
        "action": "restore",
        "restored": after is not None,
        "restored_at": at,
        "restored_by": actor_id,
        "status": (after or {}).get("status") or "unknown",
        "reality_confidence": (after or {}).get("reality_confidence", 1.0),
        "last_synced_at": (after or {}).get("last_synced_at") or binding["last_synced_at"],
        "reversible": True,
    }


__all__ = [
    "CANONICAL_BINDING_PROPS",
    "DRIFT_ACTION_PROPS",
    "canonical_binding_from_props",
    "canonical_system_display",
    "dismiss_drift",
    "encode_official_state",
    "evaluate_entity_drift",
    "fetch_entity_signals",
    "list_drift_queue",
    "perform_drift_writeback",
    "read_visible_drift_state",
    "register_canonical_system",
    "register_writeback_adapter",
    "registered_canonical_systems",
    "reset_canonical_systems",
    "reset_writeback_adapters",
    "restore_drift",
    "set_drift_snooze",
    "unregister_canonical_system",
    "unregister_writeback_adapter",
]
