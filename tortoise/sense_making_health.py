"""Honest projection health for ``/v1/sense-making/*`` responses (#16988).

The dashboard's ``/map/*`` views read the hot graph directly.  When the hot
graph lags the durable record — a cache fold declined or failed a write,
eviction declared the hot graph partial, or storage pressure is at the hard
stop — the response must say so instead of letting the view look complete.

This module derives that status from runtime state only, with no extra
FalkorDB Cypher beyond the existing keyed residency-declaration lookup:

* cache-fold errors — the in-process write-stage snapshot's ``cache_fold``
  error count (a record write that landed while the cache fold did not);
* storage pressure — the cached live graph-storage reading the write gate
  already populated, compared against the tier's hard stop (no new I/O);
* partial cache — the graph's existing ``:Meta {key: "residency"}``
  declaration (written by eviction / partial cache projection);
* unavailable projection — a missing handle or an error while reading status.

Missing optional telemetry (a graph double with no query door, an uncached
storage reading, an unarmed cache) is healthy: the status never invents a
degradation signal.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REASON_EVICTION_PARTIAL_CACHE = "eviction_partial_cache"
REASON_CACHE_FOLD_LAG = "cache_fold_lag"
REASON_PROJECTION_STORAGE_PRESSURE = "projection_storage_pressure"
REASON_PROJECTION_UNAVAILABLE = "projection_unavailable"

__all__ = [
    "REASON_CACHE_FOLD_LAG",
    "REASON_EVICTION_PARTIAL_CACHE",
    "REASON_PROJECTION_STORAGE_PRESSURE",
    "REASON_PROJECTION_UNAVAILABLE",
    "projection_status",
]


def _status(
    *,
    cache_degraded: bool = False,
    partial_cache: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "healthy": not (cache_degraded or partial_cache),
        "cache_degraded": bool(cache_degraded),
        "partial_cache": bool(partial_cache),
        "reason": reason,
    }


def _cache_fold_failed() -> bool:
    """True when this process recorded a cache-fold failure on a write."""
    try:
        from . import monitoring

        snapshot = monitoring.write_stage_latency_snapshot()
    except Exception:
        return False
    row = snapshot.get("cache_fold") if isinstance(snapshot, Mapping) else None
    if not isinstance(row, Mapping):
        return False
    errors = row.get("errors")
    return isinstance(errors, int) and errors > 0


def _storage_cap_mb(org: Mapping[str, Any]) -> float | None:
    raw = org.get("max_graph_storage_mb")
    if raw is None:
        tier = org.get("tier")
        if not isinstance(tier, str) or not tier:
            return None
        try:
            from .pricing import storage_limits

            raw = storage_limits(tier).get("max_graph_storage_mb")
        except Exception:
            return None
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def _storage_at_hard_stop(org_id: str, org: Mapping[str, Any]) -> bool:
    """True when the cached live reading is at the graph-storage hard stop.

    Reads the cache-only meter the write gate already populated (no SDK open,
    no projection, no I/O).  A cold cache or a non-live meter is missing
    telemetry, not a degradation signal.
    """
    if not org_id:
        return False
    cap = _storage_cap_mb(org)
    if cap is None:
        return False
    try:
        from .allowance_gate import (
            DIMENSIONS,
            _hard_stop,
            cached_graph_storage_usable,
            make_cached_graph_storage_meter,
            meter_is_live,
        )

        if not meter_is_live():
            return False
        reading = make_cached_graph_storage_meter()(org_id)
        if reading is None or not cached_graph_storage_usable(reading):
            return False
        dimension = next(
            (d for d in DIMENSIONS if d.dimension == "graph_storage"), None
        )
        if dimension is None:
            return False
        return float(reading.used) >= float(_hard_stop(dimension, cap, reading))
    except Exception:
        return False


def _declaration_is_partial(g: Any) -> bool:
    """Read the graph's residency declaration; missing telemetry is healthy."""
    from .residency import read_declaration

    declaration = read_declaration(g)
    source = str(getattr(declaration, "source", "") or "")
    if source.startswith("unreadable:"):
        # A graph double with no read door is missing optional telemetry; a
        # read that raised on a present door is a projection error.
        if source == "unreadable:AttributeError":
            return False
        raise RuntimeError(source)
    return bool(getattr(declaration, "partial", False))


def _derive(*, sdk: Any, org: Mapping[str, Any]) -> dict[str, Any]:
    cache_degraded = False
    cache_reason: str | None = None

    proj = getattr(sdk, "_proj", None) if sdk is not None else None
    g = getattr(proj, "g", None) if proj is not None else None
    if sdk is not None and g is None:
        return _status(
            cache_degraded=True,
            reason=REASON_PROJECTION_UNAVAILABLE,
        )

    if _cache_fold_failed():
        cache_degraded = True
        cache_reason = REASON_CACHE_FOLD_LAG

    org_id = str(org.get("org_id") or "")
    if _storage_at_hard_stop(org_id, org):
        cache_degraded = True
        if cache_reason is None:
            cache_reason = REASON_PROJECTION_STORAGE_PRESSURE

    partial_cache = _declaration_is_partial(g) if g is not None else False
    if cache_degraded:
        return _status(
            cache_degraded=True,
            partial_cache=partial_cache,
            reason=cache_reason,
        )
    if partial_cache:
        return _status(
            partial_cache=True,
            reason=REASON_EVICTION_PARTIAL_CACHE,
        )
    return _status()


def projection_status(
    *,
    sdk: Any = None,
    org: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the additive ``projection_status`` block for a sense-making response."""
    try:
        return _derive(sdk=sdk, org=org or {})
    except Exception:
        return _status(
            cache_degraded=True,
            reason=REASON_PROJECTION_UNAVAILABLE,
        )
