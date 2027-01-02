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
tables and atomic RPCs are `supabase/migrations/20261231240000_hosted_coordination.sql`.

WHY LEASE ROWS, NOT `pg_advisory_lock`
--------------------------------------
PostgREST serves every request from a pooled HTTP connection, so a
session-level advisory lock would be bound to a connection that is not kept for
the rest of the request. Instead the lock is a row with an expiry: acquiring is
a single `INSERT ... ON CONFLICT DO UPDATE ... WHERE` (the table's primary key
decides the winner), releasing is a delete fenced on the owner token, and a dead
holder's row expires after `ttl_s`. A held lock renews itself while the critical
section runs (and a single daemon pass renews while the step runs), so a long
step can be interrupted on renewal loss. Protected PostgREST mutations
carry the owner token into a statement trigger that locks the lease row
until the write commits. External effects can only be stopped between calls.

FAILURE POSTURE
---------------
A shared guarantee that cannot reach its store is not silently downgraded to
"unlocked": `CoordinationUnavailable` is raised and request-path callers map it
to a 503 (via `hosted_api._coordination_unavailable_handler`). The one
deliberate exception is the periodic daemon gates: on an unavailable store they
log a warning and RUN the step (availability of the DR watchdog and erasure
sweeps over duplicate suppression during a control-plane outage).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import socket
import threading
import time
from contextvars import ContextVar
from typing import Any

_logger = logging.getLogger(__name__)

#: Poll interval while waiting for a contended shared lock.
_LOCK_POLL_INTERVAL_S = 0.05

#: Lease TTLs in seconds. Callers pass their own; these are the defaults.
_LOCK_DRAIN_TIMEOUT_S = 1.0
DEFAULT_LOCK_TTL_S = 120.0
DEFAULT_LOCK_WAIT_S = 30.0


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


def _daemon_owner(lease_key: str) -> str:
    # Stable for this process + lease key: the same machine's next interval
    # renews its own lease (SQL owner arm) while another machine's owner differs.
    return f"{socket.gethostname()}:{os.getpid()}:daemon:{lease_key}"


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
            f"hosted coordination is unavailable ({fn})") from None
    if not isinstance(answer, bool):
        _logger.warning(
            "hosted coordination RPC %s returned %s; expected bool",
            fn, type(answer).__name__)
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
            f"hosted coordination is unavailable ({fn})") from None


def _call_value(fn: str, body: dict[str, Any], client: Any = None) -> Any:
    try:
        return _rpc_value(fn, body, client)
    except Exception as exc:
        _logger.warning(
            "hosted coordination RPC %s failed (%s)", fn, type(exc).__name__)
        raise CoordinationUnavailable(
            f"hosted coordination is unavailable ({fn})") from None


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


def kv_put_sync(scope: str, key: str, value: Any, *, ttl_s: float,
                client: Any = None) -> None:
    """Synchronous `kv_put` (for sync callers off the event loop)."""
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
    _call_void("hosted_kv_put", body, client)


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


def _renew_sync(lock_key: str, owner: str, ttl_s: int, client: Any) -> bool:
    return _call_bool(
        "hosted_lock_renew",
        {"p_key": lock_key, "p_owner": owner, "p_ttl_s": ttl_s},
        client,
    )


def _release_sync(lock_key: str, owner: str, client: Any) -> bool:
    return _call_bool(
        "hosted_lock_release",
        {"p_key": lock_key, "p_owner": owner},
        client,
    )


def _consume_task_result(task: asyncio.Task) -> None:
    """Mark a task's exception retrieved so a cancelled heartbeat is quiet."""
    with contextlib.suppress(Exception, asyncio.CancelledError):
        task.exception()


def _acquire_with_retry(lock_key: str, owner: str, ttl_s: int,
                        client: Any) -> bool:
    """Acquire, retrying once with the SAME owner on a transport failure.

    A lost response may hide a committed acquire. Retrying with the same owner
    hits the SQL `l.owner = EXCLUDED.owner` arm: it recovers that lease instead
    of leaking it for the full TTL. A second failure propagates.
    """
    try:
        return _acquire_sync(lock_key, owner, ttl_s, client)
    except CoordinationUnavailable:
        return _acquire_sync(lock_key, owner, ttl_s, client)


class Lease:
    """One acquisition. Workers retain this generation even after a later acquire."""

    def __init__(self, key: str, owner: str, deadline: float) -> None:
        self.key = key
        self.owner = owner
        self.deadline = deadline
        self.lost = threading.Event()
        self.stop_renewal = threading.Event()
        self.pending: list[Any] = []

    def check(self) -> None:
        if self.lost.is_set() or time.monotonic() >= self.deadline:
            self.lost.set()
            raise CoordinationUnavailable("shared coordination lease lost")

    async def drain(self, drain_timeout_s: float) -> None:
        pending = [asyncio.wrap_future(f) for f in self.pending if not f.done()]
        if pending:
            for future in pending:
                future.add_done_callback(_consume_task_result)
            await asyncio.wait(
                pending,
                timeout=min(drain_timeout_s, max(0.0, self.deadline - time.monotonic())),
            )


_current: ContextVar[Lease | None] = ContextVar("hosted_lease", default=None)


def check_lease() -> None:
    lease = _current.get()
    if lease is not None:
        lease.check()


def write_headers() -> dict[str, str]:
    """Pass the fence to PostgREST for verification inside the write transaction."""
    lease = _current.get()
    if lease is None:
        return {}
    lease.check()
    return {"x-hosted-lease": json.dumps([lease.key, lease.owner])}


def reject_stale_write() -> None:
    lease = _current.get()
    if lease is not None:
        lease.lost.set()
    raise CoordinationUnavailable("shared coordination lease lost")


def submit(worker, fn):
    """Propagate only the lease to dedicated pools, preserving caller confinement."""
    lease = _current.get()
    if lease is None:
        return worker.submit(fn)
    lease.check()

    def run():
        token = _current.set(lease)
        try:
            lease.check()
            return fn()
        finally:
            _current.reset(token)

    future = worker.submit(run)
    # Do not retain completed results for the lifetime of a long sweep.
    lease.pending = [f for f in lease.pending if not f.done()]
    lease.pending.append(future)
    return future


class SharedLock:
    """Async context manager for a cross-machine lease-backed lock.

    Mirrors the `asyncio.Lock` subset the hosted API uses: `async with`,
    `await acquire()`, `release()`. `acquire` polls until the row can be taken
    or `wait_s` elapses; a timeout raises `CoordinationUnavailable` (fail
    closed) instead of entering the critical section without the lock.

    While held, the lease is renewed every `ttl_s / 3` so a critical section
    that outlives its TTL does not silently lose mutual exclusion. Each
    acquire attempt uses a fresh owner token (reused by that attempt's retry)
    so a retry after a lost response recovers the lease without a cancelled
    attempt ever being able to release a later caller's lease.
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
        self._owner_task: asyncio.Task | None = None
        self._held = False
        # Serializes callers of THIS instance (asyncio.Lock semantics) — a
        # concurrent second `acquire` waits rather than observing `_held` and
        # entering the critical section twice.
        self._local = asyncio.Lock()
        self._renew_task: asyncio.Task | None = None

    @property
    def locked(self) -> bool:
        return self._held

    async def _renew_loop(self) -> None:
        lease = self._lease

        def renew() -> bool:
            # An executor job may have been queued before exit started.
            if lease.stop_renewal.is_set():
                return False
            return _renew_sync(self.key, lease.owner, self.ttl_s, self._client)

        while self._held:
            await asyncio.sleep(self.ttl_s / 3)
            start = time.monotonic()
            try:
                async with asyncio.timeout(lease.deadline - start):
                    renewed = await asyncio.to_thread(renew)
            except Exception:
                _logger.warning("shared lease renewal failed", exc_info=True)
                renewed = False
            if not renewed or lease.lost.is_set() or time.monotonic() >= lease.deadline:
                lease.lost.set()
                if self._owner_task is not None:
                    self._owner_task.cancel()
                return
            lease.deadline = start + self.ttl_s

    async def acquire(self, timeout: float | None = None) -> bool:
        wait_s = self.wait_s if timeout is None else max(0.0, float(timeout))
        if wait_s <= 0:
            if self._local.locked():
                raise CoordinationUnavailable(
                    f"timed out waiting for shared coordination lock "
                    f"{self.key!r}")
            await self._local.acquire()
        else:
            try:
                await asyncio.wait_for(self._local.acquire(), timeout=wait_s)
            except TimeoutError:
                raise CoordinationUnavailable(
                    f"timed out waiting for shared coordination lock "
                    f"{self.key!r}") from None
        # Fresh owner per acquire attempt (stable across this attempt's
        # retry): a cancelled attempt's cleanup can therefore never release a
        # later caller's lease on the same instance.
        owner = _process_owner()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_s
        try:
            while True:
                start = time.monotonic()
                fut = loop.run_in_executor(
                    None, _acquire_with_retry, self.key, owner,
                    self.ttl_s, self._client)
                try:
                    acquired = await asyncio.shield(fut)
                except asyncio.CancelledError:
                    # The worker thread may still complete the RPC after this
                    # coroutine is cancelled. Attach the release to the FUTURE
                    # so it runs only if that RPC actually acquired the lease.
                    def _cleanup_done(_fut) -> None:
                        # Always attempt an owner-fenced release: the first
                        # attempt may have committed before the retry failed,
                        # and releasing an unowned key is a harmless false.
                        with contextlib.suppress(Exception):
                            loop.run_in_executor(
                                None, _release_sync, self.key, owner,
                                self._client)

                    fut.add_done_callback(_cleanup_done)
                    raise
                if acquired:
                    self._lease = Lease(self.key, owner, start + self.ttl_s)
                    self._lease.check()
                    self._owner = owner
                    self._owner_task = asyncio.current_task()
                    self._held = True
                    self._renew_task = asyncio.create_task(self._renew_loop())
                    self._renew_task.add_done_callback(_consume_task_result)
                    return True
                if loop.time() >= deadline:
                    raise CoordinationUnavailable(
                        f"timed out acquiring shared coordination lock "
                        f"{self.key!r}")
                await asyncio.sleep(self.poll_s)
        except BaseException:
            self._held = False
            self._local.release()
            raise

    async def release(self) -> None:
        if not self._held:
            return
        current = asyncio.current_task()
        if (self._owner_task is not None and current is not None
                and current is not self._owner_task):
            _logger.warning(
                "shared coordination lock %r release called by a task that "
                "does not own it; ignored", self.key)
            return
        self._lease.stop_renewal.set()
        self._held = False
        self._owner_task = None
        task = self._renew_task
        self._renew_task = None
        if task is not None:
            # Cancel only: awaiting a never-started
            # cancelled child while releasing can livelock the event loop.
            task.cancel()
        owner = self._owner or ""
        self._owner = None
        try:
            await asyncio.to_thread(
                _release_sync, self.key, owner, self._client)
        except Exception:
            # The lease expires on its own; never mask the body's outcome.
            _logger.warning(
                "shared coordination lock %r release failed; it will expire "
                "after %ss", self.key, self.ttl_s)
        finally:
            if self._local.locked():
                self._local.release()

    async def __aenter__(self) -> SharedLock:
        await self.acquire()
        self._token = _current.set(self._lease)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        lease = self._lease
        lease.stop_renewal.set()
        if self._renew_task is not None:
            self._renew_task.cancel()
            self._renew_task = None
        _current.reset(self._token)
        lost_on_entry = lease.lost.is_set()
        try:
            if not isinstance(exc, asyncio.CancelledError):
                await lease.drain(_LOCK_DRAIN_TIMEOUT_S)
            if any(not future.done() for future in lease.pending):
                lease.lost.set()
            if exc is None or lost_on_entry:
                lease.check()
        finally:
            lease.lost.set()
            pending = {future for future in lease.pending if not future.done()}
            if pending:
                loop = asyncio.get_running_loop()

                def settled(_future) -> None:
                    if pending and all(future.done() for future in pending):
                        pending.clear()
                        with contextlib.suppress(RuntimeError):
                            release = loop.run_in_executor(
                                None, _release_sync, lease.key, lease.owner, self._client)
                            release.add_done_callback(_consume_task_result)

                def schedule_settlement(future) -> None:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(settled, future)

                for future in tuple(pending):
                    future.add_done_callback(schedule_settlement)
                self._held = False
                self._owner = None
                self._owner_task = None
                self._local.release()
            else:
                await self.release()


async def try_lease(lease_key: str, *, ttl_s: float,
                    client: Any = None) -> bool:
    """Try to take a one-shot lease; True when this caller won it.

    The lease is intentionally NOT released by the caller: its TTL is the
    interval it protects (e.g. one drill-cooldown window). Another machine can
    take over once the lease expires, including after a crash. Each call uses a
    fresh owner, so a second call in the same process does NOT renew the first
    lease — use `try_daemon_lease` for a periodic step.
    """
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    owner = _process_owner()
    ttl = _ttl_seconds(ttl_s)
    return await asyncio.to_thread(
        _acquire_with_retry, lease_key, owner, ttl, client)


def try_lease_sync(lease_key: str, *, ttl_s: float,
                   client: Any = None) -> bool:
    """Synchronous variant of `try_lease` for daemon threads."""
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    owner = _process_owner()
    ttl = _ttl_seconds(ttl_s)
    return _acquire_with_retry(lease_key, owner, ttl, client)


def try_daemon_lease_sync(lease_key: str, *, ttl_s: float,
                          client: Any = None) -> bool:
    """Take/renew a periodic-step lease from a daemon thread.

    The owner is stable per (process, lease_key), so this machine's next pass
    renews its own lease once the step it just ran has finished; another
    machine's owner differs and is excluded while the lease is live.
    """
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    ttl = _ttl_seconds(ttl_s)
    return _acquire_with_retry(lease_key, _daemon_owner(lease_key), ttl, client)


async def try_daemon_lease(lease_key: str, *, ttl_s: float,
                           client: Any = None) -> bool:
    """Async variant of `try_daemon_lease_sync`."""
    if not isinstance(lease_key, str) or not lease_key.strip():
        raise ValueError("lease_key is required")
    ttl = _ttl_seconds(ttl_s)
    return await asyncio.to_thread(
        _acquire_with_retry, lease_key, _daemon_owner(lease_key), ttl, client)


def renew_daemon_lease_sync(lease_key: str, *, ttl_s: float,
                            client: Any = None) -> bool:
    """Synchronous heartbeat for a watcher thread's daemon lease."""
    ttl = _ttl_seconds(ttl_s)
    return _renew_sync(lease_key, _daemon_owner(lease_key), ttl, client)


async def renew_daemon_lease(lease_key: str, *, ttl_s: float,
                             client: Any = None) -> bool:
    """Heartbeat a live daemon lease while its step runs (False if lost)."""
    ttl = _ttl_seconds(ttl_s)
    return await asyncio.to_thread(
        _renew_sync, lease_key, _daemon_owner(lease_key), ttl, client)


def release_daemon_lease_sync(lease_key: str, *,
                              client: Any = None) -> bool:
    """Release this process's daemon lease (clean shutdown path)."""
    return _release_sync(lease_key, _daemon_owner(lease_key), client)


async def run_leased_step(key: str, ttl: float, started: float, step) -> None:
    """Cancel just this pass on loss. The periodic runner must survive."""
    lease = Lease(key, _daemon_owner(key), started + ttl)

    async def run():
        token = _current.set(lease)
        try:
            lease.check()
            await step()
        finally:
            _current.reset(token)

    work = asyncio.create_task(run())
    try:
        while True:
            done, _ = await asyncio.wait({work}, timeout=ttl / 3)
            if done:
                await work
                return
            started = time.monotonic()
            async with asyncio.timeout(lease.deadline - started):
                if not await renew_daemon_lease(key, ttl_s=ttl):
                    raise CoordinationUnavailable("daemon lease lost")
            lease.check()
            lease.deadline = started + ttl
    finally:
        lease.lost.set()
        if not work.done():
            work.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await work


class WatcherLease:
    """Thread-local poll scope. Stop admission of effects on heartbeat loss."""

    def __init__(self, key: str, ttl: float) -> None:
        self.key = key
        self.ttl = ttl
        self._token = None

    def before(self) -> bool:
        start = time.monotonic()
        try:
            if not try_daemon_lease_sync(self.key, ttl_s=self.ttl):
                return False
        except CoordinationUnavailable:
            _logger.warning("watcher lease unavailable, polling without coordination")
            return True
        lease = Lease(self.key, _daemon_owner(self.key), start + self.ttl)
        stop = self._stop = threading.Event()
        self._token = _current.set(lease)

        def renew():
            while not stop.wait(self.ttl / 3):
                started = time.monotonic()
                try:
                    if not renew_daemon_lease_sync(self.key, ttl_s=self.ttl):
                        break
                    lease.check()
                    lease.deadline = started + self.ttl
                except Exception:
                    _logger.warning("backup watcher renewal failed", exc_info=True)
                    break
            lease.lost.set()

        threading.Thread(target=renew, name="backup-watcher-lease", daemon=True).start()
        return True

    def after(self, polled: bool) -> None:
        if self._token is not None:
            self._stop.set()
            _current.reset(self._token)
            self._token = None
