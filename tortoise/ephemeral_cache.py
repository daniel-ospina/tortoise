"""D3-D Phase 1 — policy-agnostic, byte-bounded in-process volatile RAM LRU cache.

Stdlib-only helper for short-lived leaf lookups in a single-process deployment
(zero Redis, zero disk I/O, zero Postgres/FalkorDB/EP interaction, and zero
logging of cached values).

Key invariants:

* **Hard byte budget**: ``current_bytes <= max_bytes`` (default ``128 MiB``)
  is enforced on every store and re-measured on every read, so a cached
  container mutated past ``max_entry_bytes`` (default ``256 KiB``) or
  ``max_bytes`` is evicted instead of being served. Entries exceeding
  ``max_entry_bytes`` at insertion are returned to the caller without being
  cached and never evict existing entries. Callers should still treat cached
  payloads as snapshots: external mutation cannot be observed between cache
  operations.
* **Strict zero-TTL bypass**: ``ttl_s <= 0`` is a strict pass-through — it
  neither reads from nor writes to the cache, and does not join in-flight
  singleflight coalescing (preserving strict zero-storage connectors).
* **Opaque composite keys**: :meth:`EphemeralCache.make_key` and
  :meth:`EphemeralCache.make_scoped_key` hash caller-supplied composite tuples
  such as ``(org_id, principal_id, policy_epoch, connector_id, external_ref_id,
  field_mask_hash)`` with SHA-256 / HMAC-SHA256 so bumping ``policy_epoch``
  instantaneously orphans prior entries in ``O(1)`` with zero cross-principal
  sharing.
* **Singleflight coalescing**: concurrent identical misses via
  :meth:`EphemeralCache.get_or_fetch_async` (``asyncio``) or
  :meth:`EphemeralCache.get_or_fetch` (sync threads) share one upstream fetch.
  Errors propagate to all waiters and are **never** cached.
* **Monotonic clock**: expiry uses ``time.monotonic`` (injectable for tests),
  never wall-clock time.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import math
import sys
import threading
import time
import types
import weakref
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ENTRY_BYTES",
    "MISSING",
    "CacheStats",
    "EphemeralCache",
    "estimate_size_bytes",
]

DEFAULT_MAX_BYTES: int = 128 * 1024 * 1024  # 128 MiB
DEFAULT_MAX_ENTRY_BYTES: int = 256 * 1024  # 256 KiB
_ENTRY_OVERHEAD_BYTES: int = 64


class _MissingType:
    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"


#: Sentinel returned by :meth:`EphemeralCache.get` when a key is absent or
#: expired, allowing ``None`` itself to be cached unambiguously.
MISSING: Any = _MissingType()

T = TypeVar("T")

_NON_TRAVERSED_TYPES = (
    type,
    types.ModuleType,
    types.FunctionType,
    types.MethodType,
    types.BuiltinFunctionType,
    types.BuiltinMethodType,
    types.CodeType,
)


def estimate_size_bytes(value: Any) -> int:
    """Estimate deep in-memory byte size of ``value`` with cycle protection.

    Unlike bare ``sys.getsizeof``, this traverses nested mappings, sequences,
    sets, and object attributes iteratively so large payloads inside containers
    cannot bypass ``max_entry_bytes`` or ``max_bytes``.
    """
    seen: set[int] = set()
    stack: list[Any] = [value]
    total = 0

    while stack:
        obj = stack.pop()
        obj_id = id(obj)
        if obj_id in seen:
            continue
        seen.add(obj_id)

        try:
            total += sys.getsizeof(obj)
        except TypeError:
            total += 64

        if isinstance(obj, _NON_TRAVERSED_TYPES):
            # Count the object's own footprint, but never traverse its internals
            # (a module's dict or a function's globals would pull in the world).
            continue

        if isinstance(obj, (str, bytes, bytearray, int, float, bool, type(None))):
            continue
        if isinstance(obj, memoryview):
            total += obj.nbytes
            continue
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                stack.append(k)
                stack.append(v)
            continue
        if isinstance(obj, (list, tuple, set, frozenset, deque)):
            stack.extend(obj)
            continue

        obj_dict = getattr(obj, "__dict__", None)
        if isinstance(obj_dict, dict):
            stack.append(obj_dict)
        slots = getattr(type(obj), "__slots__", None)
        if slots:
            if isinstance(slots, str):
                slots = (slots,)
            for slot in slots:
                if slot in ("__dict__", "__weakref__"):
                    continue
                with contextlib.suppress(AttributeError):
                    stack.append(getattr(obj, slot))

    return total


def _canonical_key_part(part: Any) -> Any:
    """Encode one composite-key component into a type-tagged JSON-safe value."""
    if part is None:
        return ["null", None]
    if isinstance(part, bool):
        return ["bool", part]
    if isinstance(part, int):
        return ["int", part]
    if isinstance(part, float):
        if not math.isfinite(part):
            raise ValueError(f"Key part float must be finite, got {part!r}")
        return ["float", repr(part)]
    if isinstance(part, str):
        return ["str", part]
    if isinstance(part, (bytes, bytearray, memoryview)):
        raw = bytes(part)
        return ["bytes", hashlib.sha256(raw).hexdigest(), len(raw)]
    if isinstance(part, Mapping):
        items = sorted(
            ((_canonical_key_part(k), _canonical_key_part(v)) for k, v in part.items()),
            key=lambda kv: json.dumps(kv[0], separators=(",", ":"), sort_keys=True),
        )
        return ["map", items]
    if isinstance(part, (list, tuple)):
        return ["seq", [_canonical_key_part(item) for item in part]]
    if isinstance(part, (set, frozenset)):
        encoded = [_canonical_key_part(item) for item in part]
        encoded.sort(key=lambda x: json.dumps(x, separators=(",", ":"), sort_keys=True))
        return ["set", encoded]
    return ["repr", type(part).__qualname__, str(part)]


def _validate_ttl(ttl_s: float) -> float:
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)):
        raise ValueError(f"ttl_s must be a finite number, got {ttl_s!r}")
    out = float(ttl_s)
    if not math.isfinite(out):
        raise ValueError(f"ttl_s must be finite, got {ttl_s!r}")
    return out


@dataclass(frozen=True)
class CacheStats:
    """Numeric telemetry snapshot (contains zero cached keys or payloads)."""

    entries: int
    current_bytes: int
    max_bytes: int
    max_entry_bytes: int
    hits: int
    misses: int
    bypasses: int
    evictions: int
    oversized_skips: int
    coalesced_hits: int
    inflight_async: int
    inflight_sync: int


class _CacheEntry:
    __slots__ = ("expires_at", "size_bytes", "value")

    def __init__(self, value: Any, expires_at: float, size_bytes: int) -> None:
        self.value = value
        self.expires_at = expires_at
        self.size_bytes = size_bytes


class _SyncFlight:
    __slots__ = ("event", "exc", "value")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = MISSING
        self.exc: BaseException | None = None


class _AsyncFlight:
    __slots__ = ("task", "waiters")

    def __init__(self) -> None:
        self.task: asyncio.Task[Any] | None = None
        self.waiters: int = 1


class EphemeralCache:
    """Thread-safe and ``asyncio``-safe byte-bounded volatile RAM LRU cache.

    Never writes to disk, never logs cached payloads, and carries zero auth or
    ACL policy logic. Callers construct opaque composite keys via
    :meth:`make_key` / :meth:`make_scoped_key`.
    """

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entry_bytes: int = DEFAULT_MAX_ENTRY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}")
        if (
            isinstance(max_entry_bytes, bool)
            or not isinstance(max_entry_bytes, int)
            or max_entry_bytes <= 0
        ):
            raise ValueError(
                f"max_entry_bytes must be a positive integer, got {max_entry_bytes!r}"
            )
        if max_entry_bytes > max_bytes:
            raise ValueError(
                f"max_entry_bytes ({max_entry_bytes}) cannot exceed max_bytes ({max_bytes})"
            )

        self._max_bytes: int = max_bytes
        self._max_entry_bytes: int = max_entry_bytes
        self._clock: Callable[[], float] = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._current_bytes: int = 0

        self._sync_inflight: dict[str, _SyncFlight] = {}
        self._async_inflight: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, _AsyncFlight]
        ] = weakref.WeakKeyDictionary()

        self._hits: int = 0
        self._misses: int = 0
        self._bypasses: int = 0
        self._evictions: int = 0
        self._oversized_skips: int = 0
        self._coalesced_hits: int = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def max_entry_bytes(self) -> int:
        return self._max_entry_bytes

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return self._current_bytes

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @classmethod
    def make_key(
        cls,
        *parts: Any,
        namespace: str | None = None,
        key_salt: bytes | None = None,
    ) -> str:
        """Derive a collision-resistant opaque digest key from composite parts.

        Uses type-tagged canonical JSON framing hashed with SHA-256 (or
        HMAC-SHA256 when ``key_salt`` is provided) so tuple-boundary shifts
        (e.g. ``("a:b", "c")`` vs ``("a", "b:c")``) never collide.
        """
        payload = json.dumps(
            {
                "ns": namespace,
                "parts": [_canonical_key_part(p) for p in parts],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if key_salt is not None:
            if not isinstance(key_salt, (bytes, bytearray, memoryview)) or len(key_salt) == 0:
                raise ValueError("key_salt must be non-empty bytes when provided")
            return hmac.new(bytes(key_salt), payload, hashlib.sha256).hexdigest()
        return hashlib.sha256(payload).hexdigest()

    @classmethod
    def make_scoped_key(
        cls,
        *,
        org_id: str,
        principal_id: str,
        policy_epoch: str | int,
        connector_id: str,
        external_ref_id: str,
        field_mask_hash: str = "",
        extra: Sequence[Any] = (),
        namespace: str | None = None,
        key_salt: bytes | None = None,
    ) -> str:
        """Build an opaque D3-D scoped cache key.

        Includes ``(org_id, principal_id, policy_epoch, connector_id,
        external_ref_id, field_mask_hash)`` so bumping ``policy_epoch``
        instantaneously orphans prior entries in ``O(1)`` and guarantees zero
        cross-principal or cross-tenant sharing.
        """
        return cls.make_key(
            str(org_id),
            str(principal_id),
            str(policy_epoch),
            str(connector_id),
            str(external_ref_id),
            str(field_mask_hash),
            *extra,
            namespace=namespace,
            key_salt=key_salt,
        )

    def _remove_entry_locked(self, key: str) -> bool:
        removed = self._entries.pop(key, None)
        if removed is None:
            return False
        self._current_bytes = max(0, self._current_bytes - removed.size_bytes)
        return True

    def _purge_expired_locked(self, now: float) -> int:
        expired_keys = [k for k, entry in self._entries.items() if now >= entry.expires_at]
        for k in expired_keys:
            self._remove_entry_locked(k)
        return len(expired_keys)

    def _reconcile_entry_size_locked(self, key: str, entry: _CacheEntry) -> bool:
        """Re-measure a cached value and keep byte accounting honest.

        Cached mutable containers can grow after insertion, which would
        otherwise undercut the byte ceilings. If the growth pushes the entry
        past ``max_entry_bytes``/``max_bytes`` the entry is evicted (never
        served); otherwise its recorded size and the global byte total are
        updated and LRU entries are evicted as needed to restore ``max_bytes``.
        """
        resized = (
            estimate_size_bytes(key)
            + estimate_size_bytes(entry.value)
            + _ENTRY_OVERHEAD_BYTES
        )
        if resized == entry.size_bytes:
            return True
        if resized > self._max_entry_bytes or resized > self._max_bytes:
            self._remove_entry_locked(key)
            self._oversized_skips += 1
            return False

        self._current_bytes = max(0, self._current_bytes - entry.size_bytes + resized)
        entry.size_bytes = resized

        while self._current_bytes > self._max_bytes:
            victim_key = next((k for k in self._entries if k != key), None)
            if victim_key is None:
                self._remove_entry_locked(key)
                self._oversized_skips += 1
                return False
            evicted: _CacheEntry = self._entries.pop(victim_key)
            self._current_bytes = max(0, self._current_bytes - evicted.size_bytes)
            self._evictions += 1
        return True

    def _get_locked(self, key: str, now: float) -> Any:
        entry = self._entries.get(key)
        if entry is None:
            return MISSING
        if now >= entry.expires_at:
            self._remove_entry_locked(key)
            return MISSING
        if not self._reconcile_entry_size_locked(key, entry):
            return MISSING
        self._entries.move_to_end(key)
        return entry.value

    def _store_locked(self, key: str, value: Any, *, ttl_s: float, now: float) -> bool:
        size_bytes = estimate_size_bytes(key) + estimate_size_bytes(value) + _ENTRY_OVERHEAD_BYTES
        if size_bytes > self._max_entry_bytes or size_bytes > self._max_bytes:
            self._oversized_skips += 1
            return False

        # Replace existing entry first so its bytes are accounted accurately.
        self._remove_entry_locked(key)

        if self._current_bytes + size_bytes > self._max_bytes:
            self._purge_expired_locked(now)

        while self._entries and (self._current_bytes + size_bytes > self._max_bytes):
            _, evicted = self._entries.popitem(last=False)
            self._current_bytes = max(0, self._current_bytes - evicted.size_bytes)
            self._evictions += 1

        if self._current_bytes + size_bytes > self._max_bytes:  # pragma: no cover - defensive
            self._oversized_skips += 1
            return False

        self._entries[key] = _CacheEntry(
            value=value,
            expires_at=now + ttl_s,
            size_bytes=size_bytes,
        )
        self._current_bytes += size_bytes
        return True

    def get(self, key: str, default: Any = MISSING) -> Any:
        """Read ``key`` from volatile RAM; updates LRU recency on hit."""
        with self._lock:
            found = self._get_locked(key, self._clock())
            if found is MISSING:
                self._misses += 1
                return default
            self._hits += 1
            return found

    def set(self, key: str, value: Any, *, ttl_s: float) -> bool:
        """Store ``value`` under ``key`` for ``ttl_s`` seconds.

        Returns ``False`` without modifying existing entries when ``ttl_s <= 0``
        (strict pass-through bypass) or when the entry exceeds
        ``max_entry_bytes``.
        """
        ttl = _validate_ttl(ttl_s)
        if ttl <= 0.0:
            with self._lock:
                self._bypasses += 1
            return False
        with self._lock:
            return self._store_locked(key, value, ttl_s=ttl, now=self._clock())

    def delete(self, key: str) -> bool:
        """Remove a single key from the cache if present."""
        with self._lock:
            return self._remove_entry_locked(key)

    def clear(self) -> None:
        """Drop all cached entries from volatile RAM."""
        with self._lock:
            self._entries.clear()
            self._current_bytes = 0

    def purge_expired(self) -> int:
        """Eagerly remove all expired entries and return the count removed."""
        with self._lock:
            return self._purge_expired_locked(self._clock())

    def stats(self) -> CacheStats:
        """Return a thread-safe numeric telemetry snapshot."""
        with self._lock:
            async_count = sum(len(m) for m in self._async_inflight.values())
            return CacheStats(
                entries=len(self._entries),
                current_bytes=self._current_bytes,
                max_bytes=self._max_bytes,
                max_entry_bytes=self._max_entry_bytes,
                hits=self._hits,
                misses=self._misses,
                bypasses=self._bypasses,
                evictions=self._evictions,
                oversized_skips=self._oversized_skips,
                coalesced_hits=self._coalesced_hits,
                inflight_async=async_count,
                inflight_sync=len(self._sync_inflight),
            )

    def get_or_fetch(
        self,
        key: str,
        fetcher: Callable[[], T],
        *,
        ttl_s: float,
    ) -> T:
        """Synchronous read-through with per-key singleflight coalescing.

        ``ttl_s <= 0`` is a strict pass-through bypass (neither reads nor
        writes cache, nor joins an in-flight fetch). Exceptions from
        ``fetcher`` propagate to all waiters and are never cached.
        """
        ttl = _validate_ttl(ttl_s)
        if ttl <= 0.0:
            with self._lock:
                self._bypasses += 1
            return fetcher()

        with self._lock:
            cached = self._get_locked(key, self._clock())
            if cached is not MISSING:
                self._hits += 1
                return cached
            existing = self._sync_inflight.get(key)
            if existing is not None:
                self._coalesced_hits += 1
                flight = existing
                is_owner = False
            else:
                self._misses += 1
                flight = _SyncFlight()
                self._sync_inflight[key] = flight
                is_owner = True

        if not is_owner:
            flight.event.wait()
            if flight.exc is not None:
                raise flight.exc
            return flight.value

        try:
            value = fetcher()
            flight.value = value
            with self._lock:
                self._store_locked(key, value, ttl_s=ttl, now=self._clock())
        except BaseException as exc:
            flight.exc = exc
            raise
        finally:
            # Every exit path (fetch error, sizing/store/clock error, success)
            # MUST clear the flight and wake waiters, or later calls deadlock.
            with self._lock:
                if self._sync_inflight.get(key) is flight:
                    del self._sync_inflight[key]
            flight.event.set()
        return value

    async def get_or_fetch_async(
        self,
        key: str,
        fetcher: Callable[[], Awaitable[T]],
        *,
        ttl_s: float,
    ) -> T:
        """``asyncio`` read-through with singleflight coalescing.

        Concurrent identical misses on the same event loop share a single
        upstream ``fetcher()`` call. ``ttl_s <= 0`` is a strict pass-through
        bypass (neither reads nor writes cache, nor joins singleflight).
        Exceptions propagate to all waiters and are never cached.
        """
        ttl = _validate_ttl(ttl_s)
        if ttl <= 0.0:
            with self._lock:
                self._bypasses += 1
            return await fetcher()

        loop = asyncio.get_running_loop()
        with self._lock:
            cached = self._get_locked(key, self._clock())
            if cached is not MISSING:
                self._hits += 1
                return cached
            loop_flights = self._async_inflight.get(loop)
            if loop_flights is None:
                loop_flights = {}
                self._async_inflight[loop] = loop_flights
            existing = loop_flights.get(key)
            if existing is not None:
                existing.waiters += 1
                self._coalesced_hits += 1
                flight = existing
            else:
                self._misses += 1
                flight = _AsyncFlight()
                loop_flights[key] = flight

                async def _run_fetch() -> T:
                    try:
                        value = await fetcher()
                    except BaseException:
                        with self._lock:
                            cur = self._async_inflight.get(loop)
                            if cur is not None and cur.get(key) is flight:
                                del cur[key]
                        raise
                    with self._lock:
                        self._store_locked(key, value, ttl_s=ttl, now=self._clock())
                        cur = self._async_inflight.get(loop)
                        if cur is not None and cur.get(key) is flight:
                            del cur[key]
                    return value

                flight.task = loop.create_task(_run_fetch())

                def _on_done(done_task: asyncio.Task[Any], _f: _AsyncFlight = flight) -> None:
                    with self._lock:
                        cur = self._async_inflight.get(loop)
                        if cur is not None and cur.get(key) is _f:
                            del cur[key]
                    # Prevent "Task exception was never retrieved" if all waiters
                    # cancelled right as the underlying task failed; remaining
                    # waiters awaiting asyncio.shield(task) still receive the
                    # original exception.
                    if not done_task.cancelled():
                        done_task.exception()

                flight.task.add_done_callback(_on_done)

        task = flight.task
        assert task is not None  # set before lock release
        try:
            return await asyncio.shield(task)
        finally:
            with self._lock:
                flight.waiters -= 1
                if flight.waiters <= 0 and not task.done():
                    cur = self._async_inflight.get(loop)
                    if cur is not None and cur.get(key) is flight:
                        del cur[key]
                    task.cancel()
