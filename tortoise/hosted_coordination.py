"""Shared cross-machine coordination for the hosted API (#17954).

The hosted deployment runs on more than one Fly machine and may run more than
one uvicorn worker. State that used to live in a process-local dict (the GitHub
OAuth CSRF register, provisioning/team/invite locks, periodic-task leases)
therefore has to live somewhere every instance can see.

WHY THE CONTROL PLANE
---------------------
The Supabase control plane is already the shared store for the hosted lane and
already carries the single-use consent-token register (`consent_token.py`,
migration `20261030000001`). Using the same Postgres/PostgREST seam adds no new
dependency, no new credential and no FalkorDB working-set RAM. The backing
tables and atomic RPCs are `supabase/migrations/20261231200000_hosted_coordination.sql`.

WHY LEASE ROWS, NOT `pg_advisory_lock`
--------------------------------------
PostgREST serves every request from a pooled HTTP connection, so a
session-level advisory lock would be bound to a connection that is not kept for
the rest of the request. Instead the lock is a row with an expiry: acquiring is
a single `INSERT ... ON CONFLICT DO UPDATE ... WHERE` (the table's primary key
decides the winner), releasing is a delete fenced on the owner token, and a dead
holder's row expires after `ttl_s`. No read-then-write anywhere.

FAILURE POSTURE
---------------
A shared guarantee that cannot reach its store is not silently downgraded:
`CoordinationUnavailable` is raised so callers can fail closed. The only
exceptions are the daemon gates, which treat an unavailable store as "not
leader this round" (skip the duplicate-sensitive work and log).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import socket
import time
from typing import Any

_logger = logging.getLogger(__name__)

#: Poll interval while waiting for a contended shared lock.
_LOCK_POLL_INTERVAL_S = 0.05

#: Lease TTLs in seconds. Callers pass their own; these are the defaults.
DEFAULT_LOCK_TTL_S = 120.0
DEFAULT_LOCK_WAIT_S = 30.0
DAEMON_LEASE_TTL_FLOOR_S = 60.0


class CoordinationUnavailable(RuntimeError):
    """The shared coordination store could not answer.

    Callers must treat this as a refusal, never as "acquired" or "absent".
    The message deliberately carries no driver/DSN detail (the same contract
    `consent_token._SHARED_STORE_UNAVAILABLE` follows).
    """


def shared_armed() -> bool:
    """True when this deployment has a shared control plane to coordinate on.

    The Supabase control plane is the hosted lane's shared store. A self-host
    or registry deployment has no such store and keeps its single-instance
    in-process behaviour. Resolution is delegated to
    `supabase_control.is_supabase_enabled` (read at call time so tests that
    monkeypatch it keep working).
    """
    try:
        from tortoise.supabase_control import is_supabase_enabled

        return bool(is_supabase_enabled())
    except Exception:  # pragma: no cover - import/env failure is "not armed"
        return False


def _process_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(6)}"


def _rpc_value(fn: str, body: dict[str, Any], client: Any = None) -> Any:
    if client is None:
        from tortoise.supabase_control import get_control_plane

        client = get_control_plane()
    rpc_value = getattr(client, "rpc_value", None)
    if callable(rpc_value):
        return rpc_value(fn, body)
    # A minimal double that only implements the PostgREST transport's `rpc`
    # (the real client's `rpc_value` is exactly this call).
    return client.rpc(fn, body, representation=True)


def _call_bool(fn: str, body: dict[str, Any], client: Any = None) -> bool:
    try:
        answer = _rpc_value(fn, body, client)
    except Exception as exc:
        _logger.warning(
            "hosted coordination RPC %s failed (%s)", fn, type(exc).__name__)
        raise CoordinationUnavailable(
            f"hosted coordination is unavailable ({fn})") from exc
    if not isinstance(answer, bool):
        _logger.warning(
            "hosted coordination RPC %s answered %r, not a boolean", fn, answer)
        raise CoordinationUnavailable(
            f"hosted coordination returned a non-boolean ({fn})")
    return answer


def _call_void(fn: str, body: dict[str, Any], client: Any = None) -> None:
    try:
        _rpc_value(fn, body, client)
    except Exception as exc:
        _logger.warning(
            "hosted coordination RPC %s failed (%s)", fn, type(exc).__name__)
        raise CoordinationUnavailable(
            f"hosted coordination is unavailable ({fn})") from exc


def _call_value(fn: str, body: dict[str, Any], client: Any = None) -> Any:
    try:
        return _rpc_value(fn, body, client)
    except Exception as exc:
        _logger.warning(
            "hosted coordination RPC %s failed (%s)", fn, type(exc).__name__)
        raise CoordinationUnavailable(
            f"hosted coordination is unavailable ({fn})") from exc


def _ttl_seconds(ttl_s: Any) -> int:
    try:
        ttl = float(ttl_s)
    except (TypeError, ValueError):
        raise ValueError("ttl_s must be a positive number") from None
    if not ttl > 0:
        raise ValueError("ttl_s must be a positive number")
    # Postgres make_interval(secs => integer) — round up so a sub-second TTL
    # never becomes 0 and gets refused by the RPC.
    return max(1, int(ttl + 0.999999))


# ── shared short-lived key/value store ─────────────────────────────────────


async def kv_put(scope: str, key: str, value: Any, *, ttl_s: float,
                 client: Any = None) -> None:
    """Store `value` under `(scope, key)` until it expires."""
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope is required")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("key is required")
    if value is None:
        raise ValueError("value is required")
    body = {
        "p_scope": scope,
        "p_key": key,
        "p_value": value,
        "p_ttl_s": _ttl_seconds(ttl_s),
    }
    await asyncio.to_thread(_call_void, "hosted_kv_put", body, client)


async def kv_consume(scope: str, key: str, *, client: Any = None) -> Any | None:
    """Atomically read-and-delete `(scope, key)`. Returns None when absent."""
    body = {"p_scope": scope, "p_key": key}
    return await asyncio.to_thread(_call_value, "hosted_kv_consume", body, client)


async def kv_get(scope: str, key: str, *, client: Any = None) -> Any | None:
    """Read `(scope, key)` without consuming it. Returns None when absent."""
    body = {"p_scope": scope, "p_key": key}
    return await asyncio.to_thread(_call_value, "hosted_kv_get", body, client)


# ── shared leases / locks ──────────────────────────────────────────────────


def _acquire_sync(lock_key: str, owner: str, ttl_s: int, client: Any) -> bool:
    return _call_bool(
        "hosted_lock_acquire",
        {"p_key": lock_key, "p_owner": owner, "p_ttl_s": ttl_s},
        client,
    )


def _release_sync(lock_key: str, owner: str, client: Any) -> bool:
    return _call_bool(
        "hosted_lock_release",
        {"p_key": lock_key, "p_owner": owner},
        client,
    )


class SharedLock:
    """Async context manager for a cross-machine lease-backed lock.

    Mirrors the `asyncio.Lock` subset the hosted API uses: `async with`,
    `await acquire()`, `release()`. `acquire` polls until the row can be taken
    or `wait_s` elapses; a timeout raises `CoordinationUnavailable` (fail
    closed) instead of entering the critical section without the lock.
    """

    def __init__(self, key: str, *, ttl_s: float = DEFAULT_LOCK_TTL_S,
                 wait_s: float = DEFAULT_LOCK_WAIT_S,
                 poll_s: float = _LOCK_POLL_INTERVAL_S,
                 client: Any = None) -> None:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("lock key is required")
        self.key = key
        self.ttl_s = _ttl_seconds(ttl_s)
        self.wait_s = max(0.0, float(wait_s))
        self.poll_s = max(0.001, float(poll_s))
        self._client = client
        self._owner: str | None = None
        self._held = False

    @property
    def locked(self) -> bool:
        return self._held

    async def acquire(self, timeout: float | None = None) -> bool:
        if self._held:
            return True
        wait_s = self.wait_s if timeout is None else max(0.0, float(timeout))
        owner = _process_owner()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        while True:
            try:
                acquired = await asyncio.to_thread(
                    _acquire_sync, self.key, owner, self.ttl_s, self._client)
            except asyncio.CancelledError:
                # The worker thread may still complete the RPC after this
                # coroutine is cancelled. Schedule a best-effort release with
                # the same owner token so a cancelled wait cannot hold the lock
                # for its whole TTL.
                def _cleanup() -> None:
                    with contextlib.suppress(Exception):
                        _release_sync(self.key, owner, self._client)

                with contextlib.suppress(Exception):
                    loop.run_in_executor(None, _cleanup)
                raise
            if acquired:
                self._owner = owner
                self._held = True
                return True
            if loop.time() >= deadline:
                raise CoordinationUnavailable(
                    f"timed out acquiring shared coordination lock {self.key!r}")
            await asyncio.sleep(self.poll_s)

    async def release(self) -> None:
        if not self._held:
            return
        owner = self._owner or ""
        self._held = False
        self._owner = None
        try:
            await asyncio.to_thread(
                _release_sync, self.key, owner, self._client)
        except Exception:
            # The lease expires on its own; never mask the body's outcome.
            _logger.warning(
                "shared coordination lock %r release failed; it will expire "
                "after %ss", self.key, self.ttl_s)

    async def __aenter__(self) -> SharedLock:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.release()


async def try_lease(lease_key: str, *, ttl_s: float,
                    client: Any = None) -> bool:
    """Try to take a one-shot lease; True when this caller won it.

    The lease is intentionally NOT released by the caller: its TTL is the
    interval it protects (e.g. one periodic daemon pass). Another machine can
    take over once the lease expires, including after a crash.
    """
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    owner = _process_owner()
    ttl = _ttl_seconds(ttl_s)
    return await asyncio.to_thread(
        _acquire_sync, lease_key, owner, ttl, client)


def try_lease_sync(lease_key: str, *, ttl_s: float,
                   client: Any = None) -> bool:
    """Synchronous variant of `try_lease` for daemon threads."""
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    owner = _process_owner()
    ttl = _ttl_seconds(ttl_s)
    return _acquire_sync(lease_key, owner, ttl, client)


# ── local fallback used when the control plane is NOT armed ────────────────


class LocalSingleUseStore:
    """Process-local single-use store — the fallback for selfhost/tests."""

    def __init__(self, *, clock=time.time) -> None:
        self._entries: dict[tuple[str, str], tuple[Any, float]] = {}
        self._clock = clock

    def put(self, scope: str, key: str, value: Any, *, ttl_s: float) -> None:
        self._entries[(scope, key)] = (
            value, self._clock() + max(0.0, float(ttl_s)))

    def consume(self, scope: str, key: str) -> Any | None:
        now = self._clock()
        entry = self._entries.pop((scope, key), None)
        if entry is None:
            return None
        value, expires_at = entry
        return value if expires_at > now else None

    def get(self, scope: str, key: str) -> Any | None:
        entry = self._entries.get((scope, key))
        if entry is None:
            return None
        value, expires_at = entry
        return value if expires_at > self._clock() else None
