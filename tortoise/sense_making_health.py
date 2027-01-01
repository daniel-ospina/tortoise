"""Honest projection health for ``/v1/sense-making/*`` responses (#16988).

The dashboard's ``/map/*`` views read the hot graph directly.  When the hot
graph lags the durable record — eviction declared it partial, or the tenant's
cached graph-storage reading is at the hard stop so cache folds decline — the
response must say so instead of letting the view look complete.

Every signal is CURRENT runtime state read cheaply: the cache-only storage
reading the write gate already populated, and the graph's residency declaration
(only when ``TORTOISE_RESIDENCY`` arms it — with the flag off no declaration is
read anywhere, #7952 §17.2).  A probe that cannot answer stays QUIET, matching
``residency.read_declaration``'s fail-safe direction: a failed probe is never
turned into a degradation claim.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

REASON_EVICTION_PARTIAL_CACHE = "eviction_partial_cache"
REASON_PROJECTION_STORAGE_PRESSURE = "projection_storage_pressure"
REASON_PROJECTION_UNAVAILABLE = "projection_unavailable"

#: How long a read residency declaration is reused before querying again.  The
#: declaration changes only on eviction / reconcile, so a short window keeps a
#: hot-path request from paying a Cypher round trip on every call.
_DECLARATION_TTL_S = 5.0
_DECLARATION_CACHE: dict[str, tuple[float, bool]] = {}
_DECLARATION_CACHE_LOCK = threading.Lock()
_DECLARATION_CACHE_MAX = 512

__all__ = [
    "REASON_EVICTION_PARTIAL_CACHE",
    "REASON_PROJECTION_STORAGE_PRESSURE",
    "REASON_PROJECTION_UNAVAILABLE",
    "declaration_is_partial",
    "projection_status",
    "unavailable_status",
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


def unavailable_status() -> dict[str, Any]:
    """The status for a projection that could not be opened at all."""
    return _status(cache_degraded=True, reason=REASON_PROJECTION_UNAVAILABLE)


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

    Reads the CANONICAL cache-only reader the capacity notice uses
    (``allowance_gate.read_dimension`` over ``make_cached_graph_storage_meter``):
    no SDK, no projection, no I/O, and a cold or stale cache answers no reading
    — missing telemetry, never a degradation claim.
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
            make_cached_graph_storage_meter,
            read_dimension,
        )

        dimension = next(
            (d for d in DIMENSIONS if d.dimension == "graph_storage"), None
        )
        if dimension is None:
            return False
        reading = read_dimension(
            "graph_storage", org_id, meter=make_cached_graph_storage_meter()
        )
        if reading is None:
            return False
        return float(reading.used) >= float(_hard_stop(dimension, cap, reading))
    except Exception:
        return False


def _declaration_cache_key(proj: Any, g: Any) -> str:
    return "|".join(
        str(part)
        for part in (
            getattr(proj, "_path", None),
            getattr(proj, "_host", None),
            getattr(proj, "_graph_name", None) or getattr(g, "name", None),
        )
    )


def _declaration_is_partial(proj: Any, g: Any, *, fresh: bool = False) -> bool:
    """Is the graph's declared known-hot set partial? Missing telemetry is quiet.

    Gated on ``TORTOISE_RESIDENCY``: with the flag off the read path reads no
    declaration anywhere (#7952 §17.2), so this probe stays off too.

    ``fresh`` bypasses the short TTL cache. The cache is acceptable for the
    advisory health banner, but a fallback decision that would otherwise serve
    a hollow graph after an eviction must read the CURRENT declaration.
    """
    from .residency import read_declaration, residency_enabled

    if not residency_enabled():
        return False
    key = _declaration_cache_key(proj, g)
    now = time.monotonic()
    if not fresh:
        with _DECLARATION_CACHE_LOCK:
            hit = _DECLARATION_CACHE.get(key)
        if hit is not None and now - hit[0] < _DECLARATION_TTL_S:
            return hit[1]
    try:
        partial = bool(read_declaration(g).partial)
    except Exception:
        return False  # fail-safe: a probe that cannot answer stays quiet
    with _DECLARATION_CACHE_LOCK:
        if len(_DECLARATION_CACHE) >= _DECLARATION_CACHE_MAX:
            _DECLARATION_CACHE.clear()
        _DECLARATION_CACHE[key] = (now, partial)
    return partial


def _derive(*, sdk: Any, org: Mapping[str, Any]) -> dict[str, Any]:
    proj = getattr(sdk, "_proj", None) if sdk is not None else None
    g = getattr(proj, "g", None) if proj is not None else None
    if sdk is not None and g is None:
        return unavailable_status()

    org_id = str(org.get("org_id") or "")
    partial_cache = (
        _declaration_is_partial(proj, g) if g is not None else False
    )
    if _storage_at_hard_stop(org_id, org):
        return _status(
            cache_degraded=True,
            partial_cache=partial_cache,
            reason=REASON_PROJECTION_STORAGE_PRESSURE,
        )
    if partial_cache:
        return _status(
            partial_cache=True,
            reason=REASON_EVICTION_PARTIAL_CACHE,
        )
    return _status()


def declaration_is_partial(sdk: Any, *, fresh: bool = False) -> bool:
    """Whether the graph's residency declaration is PARTIAL (#18042).

    The same probe ``projection_status`` uses (gated on ``TORTOISE_RESIDENCY``,
    fail-safe: a probe that cannot answer is never a degradation claim), exposed
    so a read that must decide *"is an empty hot answer a residency miss?"*
    asks ONE declaration reader rather than re-reading the marker.
    """
    try:
        proj = getattr(sdk, "_proj", None)
        g = getattr(proj, "g", None) if proj is not None else None
        if g is None:
            return False
        return _declaration_is_partial(proj, g, fresh=fresh)
    except Exception:
        return False


def projection_status(
    *,
    sdk: Any = None,
    org: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the additive ``projection_status`` block for a sense-making response.

    Never raises: a status probe that fails stays quiet (healthy), matching the
    fail-safe direction of the instruments it reads.
    """
    try:
        return _derive(sdk=sdk, org=org or {})
    except Exception:
        return _status()
