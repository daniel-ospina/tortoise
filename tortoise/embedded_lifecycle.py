"""Fast interpreter-exit close for ephemeral embedded servers (#1371).

At interpreter exit, ~200 leaked embedded redislite servers are closed by
their atexit handlers. redislite's `close()` is slow (~3-4s/server): it runs
`shutdown(save=True)` via redis-py's `execute_command`, which blocks waiting
for the server's +OK response, then polls the process. With hundreds of
leaked servers this is a 10-15 minute tail that counts inside the CI fast
gate's 45m watchdog.

This module replaces that with a fire-and-forget `SHUTDOWN NOSAVE` at the
interpreter-exit seam for the *ephemeral test-tree* case. NOSAVE is safe for
test-tree servers: the RDB snapshot is a fallback, not the persistence
contract — the cross-process reopen/restore classes persist via EXPLICIT
close()/SAVE (test_index_cli, test_flip_gate, test_ingest_rebuild_durability
CLI subprocesses all call proj.close() in their main flows), and leaked
servers' in-memory state is discarded with the process. Each send is ~0.00s
and the servers die in parallel (~0.05s), so 200 leaks exit in seconds
instead of 13 minutes. redislite's own `_cleanup` atexit handler then finds
the server dead and no-ops fast.

Scope (deliberately narrow — the safety boundary):
- ONLY at the interpreter-exit seam (each tortoise atexit handler routes
  through `_atexit_close`, which calls `atexit_fast_close` first).
- ONLY when `TORTOISE_FAST_ATEXIT` resolves truthy through the declared contract
  (`1`/`true`/`yes`/`on`, any case — `tortoise/env_truthy.py`; opt-in, set by
  tests/conftest.py and the CI workflow env — never in hosted/production paths).
- ONLY for servers whose dbdir is an ephemeral test tree
  (`embedded_reaper._is_ephemeral_dir` + `EPHEMERAL_PREFIXES` — the same
  classification the reaper uses for reap-safety).
- Explicit `close()` / `__exit__` keep redislite's exact semantics (SAVE).
- A client that fails the gating (or a send failure) falls through to the
  normal close (never skip close — the #1005 hygiene contract).

#3653 — a LIVE co-tenant must never be torn down. redislite decides
"last client" from its own `_connection_count()`, which is **0** whenever
`_is_redis_running()` is False — and that is exactly what happens once the
shared `<dbdir>/<dbname>.settings` registry file is removed by an earlier
close. `0 <= 1` then reads as "last client", so the close SHUTDOWNs the live
server and `shutil.rmtree`s its socket dir out from under every live
co-tenant (the observed `redis.socket. No such file or directory` /
`FATAL CONFIG FILE ERROR ... 'dir '/tmp/tmpXXXX''`). The guard below is the
registry-INDEPENDENT co-tenant test used by every teardown seam, and it is
fail-CLOSED in every ambiguous case.

Residual limits (declared, not silently carried):
- Two processes that begin exiting at the SAME instant can each still see
the other as a live owner and both decline the shutdown, orphaning the
server (and its dir). The reaper + owner records are the backstop; this is
the same window redislite's own count has.
- A SIGKILLed (or OOM-killed, or crashed) process runs no teardown at all —
its owner record reads as a provably dead owner and the reaper reclaims the
server and its dir. The in-process seams cannot run for a process that is
gone.
- An uninstrumented peer (a raw redislite client that never went through the
guarded `tortoise.FalkorDB` constructor) has no owner record; the guard
fails closed on a missing record dir, but a peer that attaches AFTER the
record dir is dropped is caught only by the CLIENT LIST probe.
- `RedisMixin.__init__` starts the embedded server BEFORE it builds its
redis-py `ConnectionPool`. If that window fails (a vanished `<db>.settings`
parent), the client is left with a live pidfile and no pool; redislite's
own atexit `_cleanup`/`__del__` then abort and leak one server each. Those
clients never reach a `tortoise.FalkorDB` close seam, so redislite's own
`_cleanup` is guarded too (`_install_partial_init_cleanup_guard`) — it
reclaims the orphan over the raw socket instead of raising.
- `RedisMixin.__init__` reads `_is_redis_running()` and then starts a server
with nothing between them, so two concurrent constructions of one
`<dbdir>/<dbfilename>` can each bring up a server over the SAME RDB. A
reentrant per-key lock brackets the constructor
(`_install_construct_lock_guard`) to serialise that check-then-act span.
"""
from __future__ import annotations  # noqa: I001

import math
import os
import contextlib
import errno
import fcntl
import hashlib
import logging

import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import time

from tortoise.embedded_reaper import (
    OWNER_INFLIGHT_PREFIX,
    OWNERS_DIRNAME,
    OWNER_LOCK_NAME,
    _is_ephemeral_dir,
)
from tortoise.env_truthy import is_truthy  # #4097: the declared truthy contract

# #4879: this module was silent at every decision. The dead-socket guard below
# STOPS a process and REMOVES a registry, and its loud branch deliberately
# PRESERVES a failure — two outcomes a reader of a CI run must be able to tell
# apart. Without these lines, "the lane is green" cannot be distinguished from
# "the lane is green because the loud branch fired and the original defect is
# still armed".
logger = logging.getLogger(__name__)

# ── #4214: the exit seam must not stat the temp root once per client ───────
#
# `os.path.realpath()` `lstat`s EVERY path component. On a box whose per-user
# temp root has accumulated tens of thousands of unterminated test dirs (the
# #2875/#3685 leak) that single stat is not free. Measured on the filing box:
# `lstat('/var/folders/…/T')` = 13 ms–3.4 s (median ≈0.43 s) at nlink 55 k,
# while `lstat` of a CHILD of it — and of a synthetic 55 000-subdirectory
# directory on the same APFS volume — is 0.00 ms. So the cost is the temp
# root's own stat, and every `realpath` of any path under the root pays it.
#
# The teardown seams below called realpath ~9 times PER LEAKED CLIENT
# (measured: 9 calls / 8.4 s for one client, all of it after the suite had
# already printed its summary). With the hundreds of clients a suite leaks,
# that is the multi-minute tail in `Py_FinalizeEx` — flat CPU, `STAT=U`,
# stacks pinned in `os_lstat`. `pytest-timeout` cannot interrupt
# interpreter finalisation, so the process simply never exits: the observed
# "hung pytest" that wedges an agent child until an outer bound kills it.
#
# Two changes remove it: resolve the temp root at most ONCE per process (it
# cannot change mid-process), and decide containment from the raw spelling
# whenever no symlink sits below the root — so the common case needs no
# `lstat` of the root at all.
_TMPDIR_RESOLVED: str | None = None
_TMPDIR_RESOLVED_RAW: str | None = None


def _resolved_tempdir() -> str:
    """``os.path.realpath(tempfile.gettempdir())``, memoized per process.

    #4214: the resolve is a full per-component ``lstat`` walk and the temp
    root's own stat is the expensive one on a leak-degraded box. The value is
    a process constant — but ``tempfile.tempdir`` is assignable (the reaper's
    own suite redirects it), so the memo is keyed on the raw value and is
    recomputed when that changes. A pure memo with no key made the fast path
    mix a new-root candidate with a stale resolved root.
    """
    global _TMPDIR_RESOLVED, _TMPDIR_RESOLVED_RAW
    raw = tempfile.gettempdir()
    if _TMPDIR_RESOLVED is None or raw != _TMPDIR_RESOLVED_RAW:
        try:
            _TMPDIR_RESOLVED = os.path.realpath(raw)
        except Exception:  # realpath is non-raising in practice; fail open
            _TMPDIR_RESOLVED = os.path.abspath(raw)
        _TMPDIR_RESOLVED_RAW = raw
    return _TMPDIR_RESOLVED


def _containment_pair(candidate: str) -> tuple[str, str]:
    """``(path, temp_root)`` to feed :func:`_is_ephemeral_dir` — the raw
    spelling when no ``lstat`` of the temp root is needed (#4214).

    Every ephemeral test dir is built by ``tempfile.mkdtemp()`` as
    ``join(gettempdir(), <prefix>…)``, so ``realpath(candidate)`` and
    ``realpath(gettempdir())`` share their whole ancestor chain and the part
    below the temp root is unchanged — UNLESS a component below the root is a
    symlink, which is the only way the two spellings can disagree. So: walk
    the part below the raw root with cheap ``islink`` calls (final component
    small → 0.00 ms) and classify raw-vs-raw; fall back to the original
    realpath-both-sides form the moment the path is not lexically under the
    raw root, a component below it IS a symlink, the link check itself fails,
    or the spelling carries a ``..`` component. The classification is
    therefore exactly the pre-#4214 one, not an approximation of it.

    The ``..`` guard is load-bearing, not defensive noise: ``abspath``
    collapses ``..`` LEXICALLY, while ``realpath`` resolves a symlink BEFORE
    applying ``..`` — so ``<root>/link/../x`` (with ``<root>/link`` a symlink
    out of the root) lands outside on the realpath side and inside on the
    lexical side. That divergence is in the PERMISSIVE direction for a
    destructive call, so it is excluded rather than documented. redislite's
    own paths are ``mkdtemp()`` products and never contain ``..``.
    """
    raw = os.fspath(candidate)
    if ".." in raw.replace("\\", os.sep).split(os.sep):
        return os.path.realpath(candidate), _resolved_tempdir()
    cand = os.path.abspath(candidate)
    base = os.path.abspath(tempfile.gettempdir())
    if cand == base or cand.startswith(base + os.sep):
        rel = cand[len(base):].lstrip(os.sep)
        parts = [p for p in rel.split(os.sep) if p] if rel else []
        cur = base
        for part in parts:
            cur = os.path.join(cur, part)
            try:
                link = os.path.islink(cur)
            except OSError:
                link = True  # cannot tell -> take the slow path
            if link:
                break
        else:
            return cand, base
    return os.path.realpath(candidate), _resolved_tempdir()


def _is_ephemeral_test_server(client) -> bool:
    """True when the client's DB dir sits in an ephemeral test tree.

    Mirrors the reaper's containment check on BOTH sides through realpath
    (a symlinked TMPDIR would otherwise fail the strict relative_to test and
    silently disable the fast path — safe direction, but slow). #4214: the
    realpath walk is now taken only when the raw spellings cannot decide (see
    :func:`_containment_pair`) — it used to re-stat the temp root on every
    call, which is what made interpreter exit unbounded.
    """
    dbdir = getattr(client, "dbdir", None)
    if not dbdir:
        return False
    return _is_ephemeral_dir(*_containment_pair(dbdir))


# ── #4214: bound the interpreter-exit seam ────────────────────────────────
#
# `Py_FinalizeEx` runs atexit handlers synchronously and in-process; nothing
# at the Python level can preempt a slow one, and `pytest-timeout` cannot
# interrupt finalisation at all. The fixes above remove the measured slow
# operation, and this budget is the belt: it caps the AGGREGATE work the exit
# seam may do, so a future regression (or a slower box) degrades into "a few
# servers are left for the reaper" instead of "the child never exits".
#
# Only the EXIT-path teardown is bounded: the `atexit` seams, `weakref`'s
# exit pass, and the #2203 terminating-signal handler (the process is about
# to die there). Explicit `close()` / `__exit__` and ordinary mid-run GC stay
# unbounded — a caller there can still observe and fix a slow path, and
# truncating a deliberate close would be a correctness change.
_ATEXIT_BUDGET_DEFAULT = 30.0
_atexit_deadline: float | None = None


def _in_weakref_exit_finalizer() -> bool:
    """True when this call runs from ``weakref.finalize``'s exit pass.

    ``weakref`` runs its remaining finalizers at interpreter exit from its own
    atexit handler, ``weakref._exitfunc``; a GC-time finalizer never carries
    that frame. This is the reliable "we are exiting" signal for the
    ``_gc_close`` seam — **not** ``sys.is_finalizing()``, which CPython 3.12.13
    still reports as ``False`` inside atexit callbacks AND inside these
    finalizers (measured). The first cut of the #4214 fix guarded on it and
    was therefore a silent no-op.
    """
    try:
        frame = sys._getframe(1)
    except ValueError:  # no Python caller (a C atexit dispatch)
        return False
    while frame is not None:
        if (frame.f_code.co_name == "_exitfunc"
                and frame.f_globals.get("__name__") == "weakref"):
            return True
        frame = frame.f_back
    return False


def _atexit_budget_seconds() -> float:
    """``TORTOISE_ATEXIT_BUDGET`` seconds, or the 30 s default.

    Blank/garbage, and anything that is not a finite positive number
    (``nan``, ``inf``), keeps the default — never "unbounded by accident".
    An explicit ``0`` or negative value is the deliberate opt-out.
    """
    try:
        val = float(os.environ.get("TORTOISE_ATEXIT_BUDGET", ""))
    except (TypeError, ValueError):
        return _ATEXIT_BUDGET_DEFAULT
    if val <= 0:
        return float("inf")  # deliberate opt-out
    return val if math.isfinite(val) else _ATEXIT_BUDGET_DEFAULT


def _atexit_budget_expired() -> bool:
    """True once this process's interpreter-exit teardown has spent the
    wall-clock budget.

    Anchored ONCE, on the first exit-seam call, and **never re-armed**.
    That is deliberate: an earlier revision tried a gap heuristic ("a silence
    longer than the budget ends the cascade") so that a stray mid-run
    ``_atexit_close`` could not consume a later cascade's budget — but the
    thing being bounded is the CALLER's own slow step, which this function
    cannot see. Every call in a slow cascade arrives more than `budget` after
    the previous one, so each would read as "a new cascade", re-arm, and
    return False forever: the bound would never fire in exactly the regime it
    exists to bound. (Found in review; the closure that makes it real is
    ``test_exit_budget_cannot_be_re_armed_by_a_slow_step``.)

    The consequence of the stricter form is conservative in the safe
    direction: a mid-run ``_atexit_close`` consumes the process's exit budget
    early, which can only make the exit MORE bounded (skipped clients keep
    their `redis.socket`/`redis.pid`, so the reaper still finds them), never
    less.
    """
    global _atexit_deadline
    if _atexit_deadline is None:
        _atexit_deadline = time.monotonic() + _atexit_budget_seconds()
    return time.monotonic() >= _atexit_deadline


def _fast_atexit_enabled() -> bool:
    """The ``TORTOISE_FAST_ATEXIT`` opt-in (#1371), through the declared contract.

    #4097: truthy spellings (1/true/yes/on) enable it; unset/blank/falsy/garbage
    stay OFF. Previously only the exact string ``"1"`` enabled it, so
    ``=true``/``=yes``/``=on`` silently fell through to the slow close. The fast
    path is additionally gated by `_is_ephemeral_test_server` + an ephemeral
    socket dir, so widening cannot reach a production data file.
    """
    return is_truthy(os.environ.get("TORTOISE_FAST_ATEXIT"))


def atexit_fast_close(client, *, at_exit: bool = False) -> bool:
    """Fast-close an ephemeral test-tree redislite client at interpreter exit.

    ``at_exit`` marks a call made from the interpreter-exit cascade (the
    ``_atexit_close`` seams, and ``weakref``'s exit pass for ``_gc_close``).
    It enables the wall-clock budget, which is what makes the process able to
    exit: `Py_FinalizeEx` runs these handlers synchronously and
    `pytest-timeout` cannot interrupt it, so a per-client cost that is merely
    slow (the #4214 `os.lstat` walk) is otherwise indistinguishable from a
    hang. Mid-run calls are unbounded as before — a caller there can still
    observe and fix a slow close.

    The budget can only ever short-circuit a client that WOULD have taken the
    fast path (flag on + ephemeral). A path-based/non-ephemeral server runs
    redislite's normal SAVE close and the #2052 reaper protects it by design —
    so skipping it would strand a user's DB and could hold the single-writer
    embedded file into the next run. (Found in review: an earlier revision
    checked the budget before those gates.)

    Returns True when the close was handled by the fast path (or there was
    nothing to do); False when the caller must fall through to the normal
    close().

    #4214: at interpreter exit the seam is additionally bounded by
    ``TORTOISE_ATEXIT_BUDGET`` (default 30 s, see
    :func:`_atexit_budget_expired`). Once that budget is spent this returns
    True without doing the close — the client's redislite atexit `_cleanup`
    is neutralised so it cannot re-run the slow path, and the server is left
    to the #2052 reaper. **Nothing is stranded by that skip:** a client this
    seam never touched still has its on-disk `redis.socket`/`redis.pid` —
    the marker the reaper's discovery requires — and the caller releases its
    owner record, so the server reads as a provable orphan (#3599). A
    bounded "leave it to the reaper" beats an unbounded interpreter exit.

    Gating (all three must hold):
      1. TORTOISE_FAST_ATEXIT truthy (1/true/yes/on, opt-in flag).
      2. Ephemeral test-tree dbdir.
      3. NO live co-tenant — decided by `cotenant_holds_server()`, NOT by
         redislite's registry-based `_connection_count()` (#3653). A failed
         probe falls through to the normal close (safe direction): the old
         `_connection_count() > 1` test read 0 as "last client" the moment
         the shared registry file was gone, and this CI-default path then
         sent SHUTDOWN NOSAVE to a peer's live server.

    The close itself is a fire-and-forget `SHUTDOWN NOSAVE` over the unix
    socket (~0.00s send; the server exits in ~0.05s). We do NOT wait for a
    response — that wait (plus redislite's serialized per-server polls) is
    the 3-4s/server cost this module eliminates. redislite's own atexit
    `_cleanup` then finds the server dead and no-ops fast; the ephemeral
    socket dir is reclaimed here because redislite only rmtrees it from
    inside `if self.pid:` and never touches a dead server's dir (#3653 F3).
    """
    # #4214: the budget is checked AFTER the two gates that decide whether
    # this client is fast-closeable at all, so it can only ever skip work the
    # fast path would have done. Both checks are cheap (the classification is
    # lexical — that is the whole point of `_containment_pair`).
    if not _fast_atexit_enabled():
        return False

    # Already handled by an earlier seam for the same server (the projection
    # and the db wrapper both register exit handlers) — skip the liveness
    # probe entirely: on a NOSAVEd server redis-py's reconnect-retry on the
    # stale connection costs ~3.9s per server (the CI tail we are removing).
    # #4214: this short-circuit comes FIRST — `_is_ephemeral_test_server` is
    # a filesystem walk, and running it before this test made every repeat
    # seam invocation pay for a client that was already handled.
    if getattr(client, "_tortoise_fast_closed", False):
        return True
    if not _is_ephemeral_test_server(client):
        return False

    # #4214: only now may a spent budget short-circuit this client. It is
    # neutralised so redislite's own atexit `_cleanup` (registered
    # independently at construction) cannot re-run the slow close we just
    # declined. Nothing is stranded: the client's on-disk
    # `redis.socket`/`redis.pid` are untouched, so the reaper's discovery
    # still sees it, and the caller releases the owner record — the #3599
    # "no live owner" signal that makes it a provable orphan. Same declared
    # residual this module already carries for SIGKILL.
    if at_exit and _atexit_budget_expired():
        _neutralize_redislite_cleanup(client)
        return True

    # #3653 F2: a live co-tenant must never be SHUTDOWN. Use the
    # registry-independent co-tenant test instead of redislite's own
    # registry-based `_connection_count() > 1`; a probe failure falls through
    # to the normal close rather than assuming "last client".
    try:
        if cotenant_holds_server(client):
            # #3653 F1: this path is only one of redislite's teardown seams.
            # Neutralize the atexit-registered `_cleanup` and `__del__` too,
            # or they rmtree the live co-tenant's dir / stop the daemon at
            # our exit even though this seam declined the shutdown.
            # `cotenant_holds_server` may return True from its in-process
            # refcount / owner-record branches WITHOUT touching the pool, so
            # disconnect here unconditionally — a stale connection left open
            # would otherwise be seen as a "peer" by the LAST client's close
            # and the server would never shut down.
            disconnect_only(client)
            _neutralize_redislite_cleanup(client)
            return True
    except Exception:
        return False  # cannot reason about sharing -> normal close

    rdir = getattr(client, "redis_dir", None)
    sock_path = getattr(client, "socket_file", None)
    if not sock_path:
        return False  # cannot reach the server socket -> normal close
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        s.connect(sock_path)
        s.sendall(b"*2\r\n$8\r\nSHUTDOWN\r\n$6\r\nNOSAVE\r\n")
        s.close()
    except OSError:
        # Server already gone / unreachable (including socket.timeout, an
        # OSError subclass). Disconnect the pool and neutralize redislite's
        # atexit _cleanup (below) so it cannot poll a zombie — the #1005
        # "never skip close" contract is satisfied because there is nothing
        # left to close.
        client._tortoise_fast_closed = True
        _neutralize_redislite_cleanup(client)
        try:  # noqa: SIM105
            client.connection_pool.disconnect()
        except Exception:
            pass
        # #3653 F3: reclaim the ephemeral dir only when the socket is
        # provably gone (a connect TIMEOUT means the server may still be
        # alive — never unlink a live server's socket dir).
        if not os.path.exists(sock_path):
            _remove_ephemeral_socket_dir(rdir, sock_path)
        return True

    # Fire-and-forget: the server exits in ~0.05s. Do NOT send SIGTERM —
    # redis's SIGTERM handler performs a graceful SAVE, which would
    # reintroduce the slow per-server save we are eliminating.
    # Neutralize redislite's atexit _cleanup: it would otherwise see the
    # (now-dying) server's pidfile and poll the zombie for up to 10s per
    # server. Nulling pidfile makes `pid = self.pid` return 0 and the
    # whole cleanup block skip.
    client._tortoise_fast_closed = True
    _neutralize_redislite_cleanup(client)
    try:  # noqa: SIM105
        client.connection_pool.disconnect()
    except Exception:
        pass
    # #3653 F3: we are the last client and just sent SHUTDOWN NOSAVE, so
    # redislite's dead-pid `_cleanup` will never rmtree this dir. Reclaim it
    # here — this is the CI-default path and the source of the measured
    # 10,711 orphaned tempdirs. #4214: this is not deferred. After this
    # NOSAVE the server unlinks its socket and pidfile, and the #4068
    # reaper's discovery needs one of those markers — so a dir left here
    # would be invisible to the reaper and leak forever. The exit cascade's
    # BUDGET is what bounds the aggregate cost of this call.
    _remove_ephemeral_socket_dir(rdir, sock_path)
    return True


def _neutralize_redislite_cleanup(client) -> None:
    """Make redislite's own atexit `_cleanup` a fast no-op for this client.

    `_cleanup` reads `self.pid` (a property over `self.pidfile`); with the
    pidfile gone it returns 0 and skips the ENTIRE destructive block — the
    shutdown, the zombie poll, and the `shutil.rmtree(self.redis_dir)`.
    Two uses:
      - the fast path (server already NOSAVEd — skip the redundant slow
        shutdown + zombie poll), and
      - #3653 F1: a SHARED server this client declined to tear down. The
        guard lives in the close seam we patched; redislite's OWN
        atexit-registered `_cleanup` and `__del__` still run, and with the
        shared registry file gone `_connection_count()` reads 0 -> they
        would stop the live server and delete its socket dir from under a
        live co-tenant. Nulling the pidfile makes both no-ops.

    Idempotent and safe to call repeatedly (setting `pidfile = None` twice
    is a no-op): every teardown seam,
    `_reclaim_partial_init_server`, and the guarded redislite `_cleanup` may
    each call it for the same client.
    """
    try:  # noqa: SIM105
        client.pidfile = None
    except Exception:
        pass


def _server_pid(client) -> int:
    """The client's server pid, or 0 when it cannot be read (dead/unknown).

    redislite's ``pid`` property is a pidfile read; it returns 0 for a dead
    process and may raise on a mid-write pidfile. Wrapped so teardown paths
    can use it as a plain boolean.
    """
    try:
        return int(getattr(client, "pid", 0) or 0)
    except Exception:
        return 0


def _remove_ephemeral_socket_dir(redis_dir, socket_file=None) -> bool:
    """#3653 F3: reclaim the ephemeral socket dir of a server we stopped.

    redislite's `_cleanup` only rmtrees `self.redis_dir` INSIDE
    `if self.pid:` — and `self.pid` is 0 once the server is dead. So every
    server that dies BEFORE `_cleanup` runs (the #1371 fire-and-forget
    NOSAVE path, an externally killed server, a crash) strands its socket
    dir forever. Measured on this box: 10,834 embedded tempdirs, 10,711 of
    them dead/orphaned, oldest ~2h — the "left for the reaper" claim was
    false in practice.

    Both the dir the creator made (`redis_dir`) and the dir the socket
    actually lives in are considered: a co-tenant loaded from the registry
    has `redis_dir is None` but still knows the shared socket path, and the
    LAST client of a shared server owns that dir's reclamation.

    The deletion is gated on the SAME ephemeral-temp-tree classification the
    fast-close gate and the reaper use, so a user-path server is never
    touched. Never raises.

    #4214 note: this is NOT made conditional on being at interpreter exit.
    Removing a direct child of a leak-degraded temp root is expensive there
    (measured 14 ms–4.5 s on the filing box), but it is also the ONLY path
    that reclaims such a dir: after a clean NOSAVE shutdown the server has
    unlinked both `redis.socket` and `redis.pid`, and the #4068 reaper's
    discovery requires one of those markers — so a deferred dir is invisible
    to the reaper and leaks permanently. Bounding the exit CASCADE (see
    `_atexit_budget_expired`) is the correct lever; skipping the removal is
    not.
    """
    candidates = []
    if redis_dir:
        candidates.append(redis_dir)
    if socket_file:
        candidates.append(os.path.dirname(os.path.abspath(socket_file)))
    removed = False
    for d in candidates:
        try:
            # #4214: `_containment_pair` returns the raw spelling when no
            # symlink sits below the temp root, so this no longer re-stats
            # the (potentially 55 k-entry) temp root once per candidate. The
            # rmtree target is that same pair member: rmtree is agnostic to
            # the shared `/var` → `/private/var` ancestor spelling, and the
            # realpath form is still used whenever a symlink below the root
            # could make the raw form point elsewhere.
            target, tmpdir = _containment_pair(d)
            if not _is_ephemeral_dir(target, tmpdir):
                continue
            shutil.rmtree(target, ignore_errors=True)
            removed = True
        except Exception:
            continue
    return removed


def disconnect_only(client) -> None:
    """Drop THIS client's connection without touching the shared server.

    The safe half of redislite's teardown — exactly its own shared-server
    branch (``client.py`` `_cleanup`'s ``else``: connection_pool.disconnect()),
    with none of the kill/rmtree.
    """
    try:  # noqa: SIM105
        client.connection_pool.disconnect()
    except Exception:
        pass


def cotenant_holds_server(client) -> bool:
    """True when another live client still shares this embedded server (#3653).

    redislite's ``RedisMixin._cleanup()`` deletes the server's socket dir
    (``shutil.rmtree(self.redis_dir)``) whenever its own
    ``_connection_count() <= 1`` — and that returns **0** the moment
    ``_is_redis_running()`` is False, i.e. once the shared ``.settings``
    registry file is missing (a previous close removes it: ``_cleanup`` does
    ``os.remove(self.settingregistryfile)``), and also for a client built with
    an explicit ``unix_socket_path``. Zero is then read as "last client", so
    closing ONE client tears the server down and deletes its socket dir out
    from under every live co-tenant — mid-test, surfacing as
    ``Error 2 connecting to /tmp/tmpXXXX/redis.socket. No such file or
    directory`` / ``FATAL CONFIG FILE ERROR ... 'dir '/tmp/tmpXXXX''``.

    This is the registry-INDEPENDENT co-tenant test that decision needs
    (fail CLOSED in every ambiguous case — the cost is a socket dir left for
    the reaper, the cost of failing open is the #3653 data loss):

    - in-process: the #3599 per-process owner refcount counts THIS process's
      live clients on the socket (recorded at construction, released at every
      close seam). ``> 1`` -> the process itself holds a co-tenant.
    - in-process, MID-CONSTRUCTION: a redislite construction that is still
      inside ``__init__`` and has already committed to replaying this socket
      is a co-tenant before it can record itself (``_in_flight_replays``,
      #4879). Its claim is registered before the replay can block, so the
      socket it is about to ping is never read as "last client".
    - cross-process, MID-CONSTRUCTION: the same window in ANOTHER process
      (``_inflight_claim_holds``, #4926). ``_in_flight_replays`` is this
      process's memory only, and a peer process mid-attach has neither an
      owner RECORD (``record_owner`` runs after the hand-off) nor a
      connection (it has not pinged), so it is invisible to ``_owner_records``
      and to a raw CLIENT LIST alike. The construction publishes its claim on
      disk before it can attach, in the same owner-record store this branch
      reads. It is also RE-READ as the last evidence before any teardown
      (``_late_claim_holds``), so a peer that publishes during the probes
      below is still seen; the decision is a snapshot, not a barrier — full
      mutual exclusion is #4921.
    - cross-process: the #3599 per-server owner RECORDS name every owning
      process; ``live_owners > 1`` -> another process holds a co-tenant.
    - an uninstrumented spawn (no owner-record dir) cannot be reasoned about
      -> co-tenant.
    - finally, a raw non-destructive ``CLIENT LIST`` on the socket
      (``embedded_reaper._client_list`` — never builds a redislite client,
      #849) catches an unrecorded live client; a probe failure falls back to
      the raw socket verdict and only a provably dead/missing socket lets
      the teardown proceed.

    #3653 F4: this probe is AGE-INDEPENDENT. The previous cut used
    ``embedded_reaper._active_client_count``, whose SKIPME heuristic counts
    only connections older than 2s (or named) — a peer that attached in the
    last two seconds, or carries no name, was MISSED and the teardown then
    proceeded against a live co-tenant. Instead we disconnect THIS client's
    pool first, so the only connection we still own is the transient probe
    itself: a CLIENT LIST of more than one entry is a live co-tenant of ANY
    age.

    NOTE (caller contract): the in-process refcount and owner-record branches
    return WITHOUT disconnecting this client's pool (they prove sharing and
    stop). Every caller must still call ``disconnect_only(client)`` on the
    shared path; leaving a stale connection open makes the LAST client's
    probe see a phantom "peer" and the server is then never shut down.
    """
    sock = getattr(client, "socket_file", None)
    if not sock:
        return False  # server mode / :memory: — no child socket dir to delete
    key = os.path.abspath(sock)
    try:
        if _owner_refcounts.get(key, 0) > 1:
            return True  # an in-process co-tenant holds the server
    except Exception:
        return True  # cannot reason about sharing -> fail closed
    # #4879: a construction that is MID-REPLAY in this process is a co-tenant
    # the refcount above cannot see yet — its claim is only written after
    # `RedisMixin.__init__` returns (`_in_flight_replays`). It has not finished
    # attaching, but it HAS committed to this socket, so tearing the server
    # down here unlinks the socket it is about to ping (the deterministic
    # `Error 2 connecting to .../redis.socket. No such file or directory` of
    # test_pack_state.py). This is a proven co-tenant, not a hedge: a claim is
    # only ever registered for a construction whose OWN registry resolves to
    # this exact socket.
    if _inflight_replay_holds(key):
        return True
    # #4926: the same window ACROSS processes. The check above reads this
    # process's memory only; a peer process that has adopted this socket and
    # is still attaching has no owner record and no connection, so neither
    # the record branch nor the CLIENT LIST fallback below can see it. Its
    # construction published the claim on disk before it could attach.
    # Wrapped fail-closed like every neighbouring signal (the guard family
    # must never raise out of a close seam).
    try:
        if _inflight_claim_holds(key):
            return True
    except Exception:
        return True  # cannot reason about the cross-process claim
    from tortoise.embedded_reaper import (
        _client_list,
        _owner_records,
        _probe_socket_any,
    )
    try:
        owners = _owner_records(key)
    except Exception:
        return True
    if owners is None:
        return True  # uninstrumented spawn -> cannot prove last client
    live_owners, _total = owners
    if live_owners > 1:
        return True  # another PROCESS holds a co-tenant
    # #3653 F4: decide from the SERVER, not from ages. redislite's own count
    # and `embedded_reaper._active_client_count` both parse CLIENT LIST and
    # deliberately exclude connections younger than an age floor — a peer
    # that attached in the last two seconds (or carries no name) is MISSED,
    # and the teardown then proceeds against a live co-tenant. Detect it
    # without an age heuristic: drop THIS client's pool first, then a raw
    # CLIENT LIST sees exactly one connection of our own (the transient
    # probe). More than one means a live co-tenant of ANY age.
    # #4926 review: the claim above is read BEFORE the probes below
    # (`_owner_records` forks `ps`; `_client_list` is a socket round-trip), so
    # a peer that publishes DURING them would be missed. A claim's lifetime
    # strictly covers the window in which its peer has neither an owner record
    # nor a connection, so re-reading it here — as the LAST evidence before the
    # teardown — catches exactly those peers. This narrows the window; it does
    # NOT close it: the decision is a SNAPSHOT, not a barrier (full mutual
    # exclusion is #4921).
    def _late_claim_holds() -> bool:
        try:
            return _inflight_claim_holds(key)
        except Exception:
            return True  # cannot reason about the claim -> fail closed

    disconnect_only(client)
    try:
        clients = _client_list(key)
    except Exception:
        return True
    if clients:
        return len(clients) > 1 or _late_claim_holds()
    # The probe failed, or reported zero clients while accepting our own
    # connection (the server is going down). Fall back to a raw socket
    # verdict: only a provably dead/missing socket means nothing live is
    # left to protect.
    try:
        verdict = _probe_socket_any(key)
    except Exception:
        return True
    return verdict not in ("dead", "missing") or _late_claim_holds()


# ── #3653: reclaim a partially-initialized client's orphaned server ────────
#
# `RedisMixin.__init__` starts the embedded server (and writes its pidfile)
# BEFORE it constructs the redis-py `ConnectionPool` (redislite `client.py`:
# `_start_redis()` runs ahead of `super().__init__()`, which is what sets
# `self.connection_pool`). If anything in that window fails — the
# `<db>.settings` parent vanished under the tempdir race, a registry read
# lost its file — the object is left with a live pidfile and NO
# `connection_pool`. redislite's own atexit-registered `_cleanup` and its
# `__del__` then both run it and abort at `self.shutdown(...)` with
# ``AttributeError: 'Redis' object has no attribute 'connection_pool'``, so
# the server is never stopped: one orphan per aborted `__del__` (CI measured
# 43).
#
# These objects never pass through any `tortoise.FalkorDB` close seam (the
# wrapper registers its handlers only AFTER `super().__init__()` returns),
# so per-seam neutralization cannot reach them. Cover redislite's own
# teardown seam instead: reclaim the orphan and make the
# connection-pool-dependent body a no-op.
_ORIGINAL_REDISLITE_CLEANUP = None


def _reclaim_partial_init_server(client) -> None:
    """#3653: reap a server whose `Redis.__init__` aborted after start.

    A partial client knows `socket_file`/`redis_dir`/`pidfile` but has no
    `connection_pool`, so redislite's destructive teardown cannot run. Stop
    the server over the raw unix socket (the same #1371 fire-and-forget
    `SHUTDOWN NOSAVE` — no pool needed), fall back to `SIGTERM` on the
    readable pid, neuter the client's own atexit/`__del__`, and reclaim the
    ephemeral socket dir. Idempotent; never raises.
    """
    sock = getattr(client, "socket_file", None)
    pid = _server_pid(client)
    if sock:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(sock)
            s.sendall(b"*2\r\n$8\r\nSHUTDOWN\r\n$6\r\nNOSAVE\r\n")
            s.close()
        except OSError:
            pass
    if pid:
        try:  # noqa: SIM105
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    rdir = getattr(client, "redis_dir", None)
    _neutralize_redislite_cleanup(client)
    _remove_ephemeral_socket_dir(rdir, sock)


class EmbeddedDbDirGoneError(RuntimeError):
    """#3653: the embedded db's directory is gone — refuse to start a server into it.

    redislite renders ``dir <dirname(db)>`` into the redis-server config
    (``configuration.py``: ``config_dict['dir'] = config_dict['dbdir']``;
    ``client.py``: ``self.dbdir = os.path.dirname(db_filename)``). Starting with
    that directory removed therefore kills redis-server inside its own config
    parse, printing

        *** FATAL CONFIG FILE ERROR (Redis 8.6.2) ***
        >>> 'dir '/tmp/tmpXXXX''
        No such file or directory

    — a line naming neither the db nor the fixture that owned the tree, landing
    in whichever leg's log happened to be open. Observed on main 2026-09-28:
    six of them, six different dirs, all inside one test file, in a PASSING lane.
    A held path whose tree was removed is a lifetime bug in the holder; the
    trustworthy behaviour is to say so by name, here, while both the path and
    the reason are still in hand.
    """


def _install_missing_dbdir_guard() -> None:
    """#3653: refuse an embedded start whose config ``dir`` no longer exists.

    See `EmbeddedDbDirGoneError`. Raising BEFORE the server is spawned is what
    keeps this honest: a refused construction never spawns redis-server, so no
    ``FATAL CONFIG FILE ERROR`` line and no partial-init orphan (it dies with no
    `connection_pool`, which the partial-init cleanup guard handles).

    The check is check-then-spawn, so a removal landing between the `isdir` and
    redislite's own ``subprocess.call`` still races the render — a residual no
    snapshot closes, because the holder can always delete the tree one instant
    later. What this changes is the window: from "whenever a holder deleted the
    tree before the next start, at any distance in the past" to "inside this
    call". It does not make the window empty, and does not claim to.
    """
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to guard
        return
    if getattr(RedisMixin, "_tortoise_missing_dbdir_guard", False):
        return
    original = RedisMixin._start_redis

    def _start_redis(self, *args, **kwargs):
        dbdir = getattr(self, "dbdir", None)
        if dbdir and not os.path.isdir(dbdir):
            raise EmbeddedDbDirGoneError(
                f"embedded redis db directory is gone: {dbdir!r} "
                f"(db={getattr(self, 'dbfilename', None)!r}) — refusing to start "
                f"a server whose config `dir` does not exist (#3653)")
        return original(self, *args, **kwargs)

    RedisMixin._start_redis = _start_redis
    RedisMixin._tortoise_missing_dbdir_guard = True


# ── #4921: one construction lock per <dbdir>/<dbfilename> ──────────────────
#
# `RedisMixin.__init__` reads `_is_redis_running()` (client.py:449) and then
# starts a server (client.py:462) with NOTHING between them, so two concurrent
# constructions of the same `<dbdir>/<dbfilename>` can each bring up a server
# over the SAME RDB — two writers on one file, the silent-divergence class this
# guard family exists to prevent. #4879's repair narrowed the window (a registry
# re-check immediately before its unlink, backing off if it changed) but only
# inside that one unlink; a plain cold start on two processes at once is
# untouched.
#
# Three properties are forced by the seam, and each rules out the obvious
# cheaper lock:
#   * REENTRANT as stated CONTRACT, not as an observed failure — a nested
#     acquisition must not deadlock, and a plain `threading.Lock` would break
#     that. MEASURED: a real `tortoise.FalkorDB(path)` construction reaches
#     depth 1, i.e. today's constructions do NOT nest through this seam (the
#     only nesting in the vendored package is `_EmbeddedFalkorDBMixin` ->
#     `Redis`, and `FalkorDB` is not a `RedisMixin`). The RLock is kept because
#     the price of a wrong premise here is a deadlocked constructor and because
#     a guard that assumes no nesting is a trap for the next caller that adds
#     one — but nobody should read this line as "the constructor nests today";
#     it does not (processing-weight rule: name which of the two it is);
#   * CROSS-PROCESS — the race is between processes, so an in-process lock
#     alone cannot close it;
#   * PER-KEY — the file at risk is one `<dbdir>/<dbfilename>`, so a single
#     global lock would serialise unrelated stores for no reason.
# A `threading.RLock` answers the first and `fcntl.flock` the second. The flock
# is taken only on the 0→1 depth transition because flock locks are per
# open-file-description: a second `os.open` in the same process would block
# against our own outer lock, a self-deadlock the RLock cannot see.
#
# `_CONSTRUCT_LOCKS_GUARD` is NEVER held across the flock. That wait is
# unbounded (another PROCESS holds it), so holding this mutex across it would
# (a) serialise every other key in this process — destroying the PER-KEY
# property above — and (b) complete a wait-for cycle with any peer's nested
# construction: this thread holds the guard waiting on key A, a peer inside key
# B cannot run its release path because that path needs the same guard. The
# entry's own `rlock` is already held at the mutation, so the guard is only
# needed to look the entry up.
# `_CONSTRUCT_LOCKS` is keyed on the canonical path (or on `_MEMORY_DB_KEY`
# for the `:memory:` sentinel, #7943, or on the lock FILE when a `sidecar` is
# supplied, #7935's journal lock) and is never pruned: an
# entry is one `RLock` + one int per DISTINCT `<dbdir>/<dbfilename>` for the
# process lifetime — the same shape and the same accepted bound as
# `_owner_refcounts` / `_own_start_cache` in this module (bounded in practice by
# the process's own embedded DBs, i.e. its test fixtures).
_CONSTRUCT_LOCKS: dict[str, _ConstructLock] = {}
_CONSTRUCT_LOCKS_GUARD = threading.Lock()

# #7943: the `:memory:` sentinel is a legitimate tortoise DB key but NOT a
# filesystem path. redislite anchors it to `<cwd>/:memory:` (client.py:435-436),
# so the lock's `<key>.tortoise-construct.lock` derivation used to create
# `<cwd>/:memory:.tortoise-construct.lock` — an untracked file in the repo/
# worktree root after any pytest run. The sentinel therefore gets its own
# (non-path) `_CONSTRUCT_LOCKS` key for the in-process RLock, and
# `_open_construct_lock` relocates its flock sidecar out of the cwd
# (`_memory_construct_lock_path`) instead of dropping the lock — the sentinel
# still names a SHARED `<cwd>/:memory:` RDB, so the cross-process half of the
# `#4921` guard is required.
_MEMORY_DB_KEY = ":memory:"


class _ConstructLock:
    """#4921: the per-`<dbdir>/<dbfilename>` construction lock's state."""

    __slots__ = ("depth", "fd", "path", "rlock")

    def __init__(self, path: str) -> None:
        self.path = path
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd = -1


def _requested_db_filename(args, kwargs) -> str | None:
    """The `<dbdir>/<dbfilename>` a `RedisMixin.__init__` call will use, or None.

    Mirrors redislite EXACTLY (client.py:415-441): a positional `args[0]` is the
    db filename only while the `dbfilename` KEYWORD is ABSENT — when the keyword
    is present redislite overrides the positional UNCONDITIONALLY — and a bare
    name is anchored to the cwd. None means "this construction names no db
    file": redislite then mints its own `mkdtemp()`, which no second
    construction can share, and a `bytes` filename makes redislite's own
    `os.path.join(str, bytes)` raise (client.py:435) and abort the construction.

    SHARED with `_replay_socket_for_init` on purpose. The drift is not
    hypothetical: `_construction_key` first derived this with the positional
    winning, so `Redis("a.rdb", dbfilename="b.rdb")` took the #4921 lock on
    `a.rdb` while redislite opened `b.rdb` — the intended RDB raced unlocked.
    One derivation, two callers, no second chance to disagree.
    """
    if "dbfilename" in kwargs:
        db_filename = kwargs["dbfilename"]
    elif args:
        db_filename = args[0]
    else:
        db_filename = None
    try:
        db_filename = os.fspath(db_filename)
    except TypeError:
        return None
    if isinstance(db_filename, bytes):
        # redislite ABORTS on a bytes filename: its registry name is built as
        # `self.dbfilename + '.settings'` (client.py:442), and `bytes + str`
        # raises. True for a bare name (the cwd join raises first) and for an
        # absolute one (this join does), so there is no construction to
        # serialise either way — and no key this function can return.
        return None
    if not db_filename:
        return None
    try:
        if db_filename == os.path.basename(db_filename):
            db_filename = os.path.join(os.getcwd(), db_filename)  # client.py:435-436
    except TypeError:
        return None
    return db_filename


def _construction_key(args: tuple, kwargs: dict) -> str | None:
    """#4921: the `<dbdir>/<dbfilename>` this construction will use, or None.

    Derived from the ARGUMENTS by `_requested_db_filename`, never from `self`:
    this runs BEFORE the wrapped constructor has set
    `self.dbdir`/`self.dbfilename`, so the arguments are the only honest input,
    and the derivation is shared with `_replay_socket_for_init` so the two
    cannot drift into disagreeing about which file a call touches.

    None means there is nothing to serialise: `host`/`port` names a server we do
    not start, and a construction naming no db file lets redislite mint its own
    `mkdtemp()`. The `:memory:` sentinel is the one non-None key that is NOT a
    filesystem path: it returns `_MEMORY_DB_KEY` itself so the caller gets the
    in-process RLock without deriving (and littering) a `<key>.lock` sidecar
    (#7943).

    `realpath` is what makes two spellings of one file SHARE a lock — the
    symlinked temp root this box produces is the realistic case. It is a
    per-component `lstat` walk, which #4214 measured as expensive on a
    leak-degraded temp root; that fix's `_resolved_tempdir()`/`_containment_pair`
    fast path is deliberately NOT used here, because those return a
    classification PAIR for an ephemeral-directory test, not the single
    canonical path this key needs. Stated residual, not an oversight: the cost
    returns only under the leak conditions #4214 describes, and correctness of
    the key is what closes #4921.
    """
    if "host" in kwargs or "port" in kwargs:
        return None
    db_filename = _requested_db_filename(args, kwargs)
    if not db_filename:
        return None
    if db_filename == os.path.join(os.getcwd(), _MEMORY_DB_KEY):
        # #7943: `:memory:` is not a filesystem path. `_requested_db_filename`
        # anchors it to the cwd to mirror redislite client.py:435-436, but the
        # lock path is `<key>.tortoise-construct.lock`, so any path-returning
        # key here litters the process cwd. Return the sentinel itself: the
        # in-process RLock still serialises it, and `_open_construct_lock`
        # relocates its flock sidecar out of the cwd — the flock is KEPT, not
        # dropped, because the sentinel names a shared `<cwd>/:memory:` RDB.
        return _MEMORY_DB_KEY
    return os.path.realpath(db_filename)


def _memory_construct_lock_path() -> str:
    """The `:memory:` construction lock's sidecar — OUTSIDE the process cwd.

    #7943 kept the sentinel from littering `<cwd>/:memory:.tortoise-construct.lock`
    by returning no lock at all, which also removed the CROSS-PROCESS half of the
    `#4921` guard. That half is required here: redislite anchors `:memory:` to a
    SHARED `<cwd>/:memory:` RDB (plus a `<cwd>/:memory:.settings` registry) with no
    internal lock, so two processes in one cwd are two writers over one file.
    Measured with 4 concurrent processes in one cwd: with no flock one process's
    key was destroyed (split-brain check-then-start); with the flock restored all
    four survived.

    So relocate the sidecar rather than drop it. The path is derived from the
    REALPATH of the cwd, so (a) every process in the same cwd derives the SAME
    path and still serialises cross-process, and (b) nothing is written into the
    worktree — the litter `#7943` filed is gone, and the guard stays.
    """
    digest = hashlib.sha256(
        os.path.realpath(os.getcwd()).encode("utf-8", "surrogateescape")
    ).hexdigest()[:32]
    return os.path.join(tempfile.gettempdir(),
                        f"tortoise-memory-construct-{digest}.lock")


def _construct_lock_path(key: str) -> str:
    """The flock file `_open_construct_lock` takes for `key` when no `sidecar`
    is given.

    One derivation, so a caller that needs to know WHICH file a construction
    locks (rather than to take it) cannot disagree with the opener: #7935's
    `_destination_lock` compares this path against the journal lock's file to
    decide whether taking both would self-deadlock on one file, and a second
    spelling of the suffix here would make that comparison lie.

    `:memory:` is the one key that is not a filesystem path, so it resolves to
    the relocated sidecar (see `_memory_construct_lock_path`) rather than
    littering `<cwd>/:memory:.tortoise-construct.lock`.
    """
    if key == _MEMORY_DB_KEY:
        return _memory_construct_lock_path()
    return key + ".tortoise-construct.lock"


def _open_construct_lock(key: str, *, sidecar: str | None = None) -> int:
    """Open + LOCK_EX the lock file for `key`, or -1 when no lock can be taken.

    `sidecar` overrides the derived `<key>.tortoise-construct.lock` path, so a
    caller can reuse this whole discipline (O_NOFOLLOW, the regular-file check,
    the announced wait, the -1-not-raise failures) for a DIFFERENT file that
    still needs one exclusive cross-process flock — #7935's restore-journal
    lock, which cannot share the store's key but must not grow a second,
    divergent lock implementation.

    Two failures deliberately yield -1 ("no lock", the caller keeps the
    in-process RLock) rather than raising, mirroring `_acquire_owner_lock`'s
    #4098/#4577 discipline for a lock file in a shared directory:

    * a vanished db directory — that refusal belongs to #3653's missing-dbdir
      guard one call later, and two constructions into a directory that does
      not exist cannot both create an RDB;
    * a planted symlink (`O_NOFOLLOW` refuses it) or a non-regular file — on
      Linux `flock` on a FIFO SUCCEEDS, so without the `S_ISREG` check the
      guard would "hold" a lock no reader may take.

    Any OTHER failure to open does raise: redislite is about to write the RDB in
    that directory, so continuing unlocked would trade a loud failure for
    exactly the silent two-writer divergence this guard exists to prevent. That
    is the polarity `_acquire_owner_lock` deliberately does NOT take (there "no
    lock" is only a missing optimisation); here the lock IS the fix for #4921,
    so only the cases above and the not-usable-as-a-lock family yield -1.
    Enumerated, because an `except OSError` that returns -1 for everything makes
    the sentence above false: ELOOP (the `O_NOFOLLOW` refusal), ENXIO (a FIFO
    opened without O_NONBLOCK), EISDIR and ENOTDIR (not a regular file, or a
    broken path) are warned and swallowed; EACCES, EMFILE, ENOSPC, EROFS,
    EPERM and ENAMETOOLONG propagate.

    A failure to FLOCK closes the just-opened fd before propagating — the fd
    would otherwise leak on every construction of that key.
    """
    path = sidecar if sidecar is not None else _construct_lock_path(key)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if not os.path.isdir(os.path.dirname(
                sidecar if sidecar is not None else key)):
            return -1
        raise
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENXIO, errno.EISDIR, errno.ENOTDIR):
            raise
        logger.warning(
            "#4921: %s is not usable as a construction lock (%s) — this "
            "process still serialises its own constructions on that RDB, but "
            "not against another process", path, exc)
        return -1
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            logger.warning(
                "#4921: %s is not a regular file — not using it as a "
                "construction lock (#4577: `flock` on a FIFO succeeds)", path)
            with contextlib.suppress(OSError):
                os.close(fd)
            return -1
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno != errno.EWOULDBLOCK:
                raise
            # Say so BEFORE waiting. An unannounced wait in a constructor is
            # indistinguishable from a wedged lane, and reading it costs a full
            # debugging cycle — the diagnosis cost this module's loud branches
            # exist to remove.
            logger.warning(
                "#4921: another process is constructing %s — waiting for its "
                "server to come up rather than starting a second one over the "
                "same RDB", key)
            fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    return fd


def _release_construct_lock(entry: _ConstructLock) -> None:
    """#4921: drop `entry`'s flock fd, never raising and never stranding it.

    Every step is suppressed/ordered so that a failure cannot skip the rest: a
    stale `fd` left at `depth == 0` breaks the `fd >= 0 <=> held` invariant and
    would have a later construction `os.close` a descriptor the process has
    since reused, and a skipped `RLock.release()` wedges that key for the rest
    of the process's life.
    """
    fd, entry.fd = entry.fd, -1
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


@contextlib.contextmanager
def _construction_lock(key: str, *, sidecar: str | None = None):
    """#4921: hold `key`'s construction lock for the block, reentrantly.

    `sidecar` is passed through to `_open_construct_lock` to lock a DIFFERENT
    file than `<key>.tortoise-construct.lock` (#7935's journal lock). The
    registry is keyed on the lock FILE — `sidecar` when given, else `key` — so
    one entry still means one flock, and reentrancy is per lock file rather
    than per derivation.
    """
    lock_id = sidecar if sidecar is not None else key
    with _CONSTRUCT_LOCKS_GUARD:
        entry = _CONSTRUCT_LOCKS.get(lock_id)
        if entry is None:
            entry = _CONSTRUCT_LOCKS[lock_id] = _ConstructLock(lock_id)
    entry.rlock.acquire()
    try:
        # NOT under `_CONSTRUCT_LOCKS_GUARD`: `_open_construct_lock` blocks for
        # as long as another process holds the flock, and `entry.rlock` is
        # already held, so this thread is the only one that can be mutating
        # `entry` here. See the module comment above for the two failures the
        # naive "hold the mutex" version causes.
        entry.depth += 1
        if entry.depth == 1:
            entry.fd = _open_construct_lock(key, sidecar=sidecar)
        yield
    finally:
        try:
            if entry.depth == 1 and entry.fd >= 0:
                _release_construct_lock(entry)
        finally:
            entry.depth -= 1
            entry.rlock.release()


def _install_construct_lock_guard() -> None:
    """#4921: serialize `RedisMixin.__init__` per `<dbdir>/<dbfilename>` (once).

    Wrapping `__init__` — not `_start_redis` — is what makes this airtight: the
    read (`_is_redis_running()`) and the start (`_start_redis()`) are BOTH
    inside `__init__`, so bracketing the constructor is the only way one lock
    can cover the whole check-then-act span. A guard on `_start_redis` alone
    would engage entirely AFTER the read it is meant to protect.
    """
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to guard
        return
    if getattr(RedisMixin, "_tortoise_construct_lock_guard", False):
        return
    original = RedisMixin.__init__

    def __init__(self, *args, **kwargs):
        key = _construction_key(args, kwargs)
        if key is None:
            original(self, *args, **kwargs)
            return
        with _construction_lock(key):
            original(self, *args, **kwargs)

    RedisMixin.__init__ = __init__
    RedisMixin._tortoise_construct_lock_guard = True


def _install_partial_init_cleanup_guard() -> None:
    """#3653: make redislite's `_cleanup` safe for partial clients (once).

    A client with no `connection_pool` cannot run redislite's teardown (it
    raises before reaching the server), so the guard reclaims its orphaned
    server instead. Every complete client delegates to the original
    `_cleanup` unchanged.
    """
    global _ORIGINAL_REDISLITE_CLEANUP
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to guard
        return
    if getattr(RedisMixin, "_tortoise_partial_init_guard", False):
        return
    original = RedisMixin._cleanup
    _ORIGINAL_REDISLITE_CLEANUP = original

    def _cleanup(self, *args, **kwargs):
        if not hasattr(self, "connection_pool"):
            _reclaim_partial_init_server(self)
            return None
        return original(self, *args, **kwargs)

    RedisMixin._cleanup = _cleanup
    RedisMixin._tortoise_partial_init_guard = True


# NOT called here — see `install_redislite_guards()` at the END of this module
# (#5386). Redislite's own `atexit.register(self._cleanup, ...)` resolves
# `self._cleanup` through the class, so both its atexit seam and `__del__`
# pick up the guarded version; the guard is installed the moment redislite is
# imported, which is the earliest point at which a client can exist.


# ── Issue #1475: deterministic close-on-GC (lifecycle finalize) ────────────
#
# Leaked (never-explicitly-closed) SDK/projection objects used to be pinned
# alive until interpreter exit by atexit strong-refs (both ours and
# redislite's internal `atexit.register(self._cleanup, ...)` at client.py),
# so ~200 embedded servers/suite accumulated and were only closed at exit.
# Close-on-GC cuts that surface mid-suite.
#
# The weakref.finalize dead-referent constraint ("finalizer callbacks cannot
# dereference their own referent — it is already dead") is worked around
# here: the finalizer is attached to the OWNER (the SDK/projection layer),
# which is kept collectable by the deref-and-call atexit seams
# (register_atexit_close). It never touches its own (dead) referent — it
# derefs a weakref to the DB client, which redislite's own atexit pin keeps
# alive for the process lifetime, and closes via that client. The captured
# weakref IS the "registry entry"; the pinned client is the liveness anchor.

import weakref as _weakref  # noqa: E402


def register_atexit_close(obj) -> None:
    """#1475: register ``obj._atexit_close`` at exit WITHOUT pinning ``obj``
    alive until exit.

    A plain ``atexit.register(obj._atexit_close)`` holds a strong bound-method
    ref and would make close-on-GC impossible (the object could never be
    collected). ``weakref.WeakMethod`` cannot be registered directly either:
    atexit invokes the registered callable and discards the return value,
    and ``WeakMethod.__call__`` RETURNS the bound method instead of invoking
    it — the seam would silently no-op for BOTH live and dead objects. This
    wrapper derefs a plain weakref and invokes the method only while the
    object is still alive — behavior for live objects is byte-identical to
    the pre-#1475 strong registration.
    """
    import atexit as _atexit
    _atexit.register(_atexit_call_if_alive, _weakref.ref(obj))


def _atexit_call_if_alive(ref) -> None:
    """atexit callback: invoke ``_atexit_close`` only if the referent is
    still alive (collected objects were already closed by their finalizer
    on GC — no double close; collected or not, the exit close stays exactly
    as it was before #1475 for live objects)."""
    obj = ref()
    if obj is not None:
        obj._atexit_close()


def register_gc_close(owner, db) -> None:
    """Register a finalizer that closes `db` deterministically when `owner`
    is garbage-collected (issue #1475).

    `owner` is the collectable layer (FalkorProjection); `db` is its
    embedded FalkorDB client. The finalizer never dereferences its own
    (dead) referent — it derefs the captured weakref to the pinned client
    (kept alive by redislite's own atexit) and closes through that. The
    #1371 shared-server guard and ephemeral fast-close gating apply
    unchanged. Idempotent; never raises.

    #4214: reaching here during the exit cascade, the per-client dir removal
    is the only remaining filesystem work and the exit budget bounds how much
    of it the cascade may do before it stops.

    NOTE: host-mode (docker/URI) clients are not pinned by redislite — the
    captured weakref derefs to None when `owner` is collected and the
    finalizer no-ops (safe by construction).

    ⛔ THAT ARGUMENT DOES NOT COVER A SHARED CLIENT (#10893): a client held for
    the life of the process by the projection's shared-connection cache keeps
    its referent ALIVE, so the weakref proves nothing about the owner's death.
    The CALLER therefore skips this seam for a shared client
    (`FalkorProjection.__init__`), rather than relying on the dying weakref.
    """
    if owner is None or db is None:
        return
    _weakref.finalize(owner, _gc_close, _weakref.ref(db))


def _gc_close(db_ref) -> None:
    """GC-time close callback (issue #1475).

    Mirrors redislite's own last-client close semantics so leaked servers
    die deterministically mid-suite while shared servers are never killed
    out from under a live co-tenant:
      - explicitly closed clients (``_t_closed``) -> strict no-op (the
        server stays under its remaining owners and dies at exit — the
        exact pre-#1475 semantics; never double-close)
      - probe failure (pool already disconnected by a bare close()) -> no-op
        (never assume last-client on a failed probe at GC time — that
        shortcut is only safe at interpreter exit, where every client of
        this process is dying anyway)
      - shared server (count > 1) -> disconnect our pool only; the last
        owner's close/GC/exit shuts the server down
      - last client -> #1371 fast-close (ephemeral test-tree + flag:
        fire-and-forget NOSAVE) else redislite's normal close
        (``_cleanup``: SAVE + pidfile/socket cleanup)
    Never raises (GC context).
    """
    db = db_ref()
    if db is None:
        return  # not a redislite-pinned client — nothing to do
    # #4487 review: `getattr(db, "client", db)` is NOT safe — a raw embedded
    # `Redis` exposes `.client` as a BOUND METHOD (its self-constructing clone
    # helper), so the old form treated that method as the inner client and
    # bailed at the `socket_file is None` guard below, leaving the owner
    # record (which the #4487 patch now writes) unreleased. A callable is
    # never an inner client.
    _inner = getattr(db, "client", None)
    client = _inner if (_inner is not None and not callable(_inner)) else db
    # #4214: `_gc_close` runs both on ordinary mid-run collection and on
    # `weakref`'s exit pass. Only the latter may skip work: mid-run GC-time
    # reclamation is the #1475 close-on-GC contract and must keep running.
    at_exit = _in_weakref_exit_finalizer()
    # Explicit close()/__exit__ are routed through db._t_close by the
    # projection, which sets _t_closed — the finalizer is a strict no-op
    # then (the socket_file guard below would not catch it: redislite's
    # close() is a redis-py pool disconnect that keeps the server and the
    # socket path intact; only _cleanup nulls socket_file).
    if getattr(db, "_t_closed", False):
        return
    if getattr(client, "_tortoise_fast_closed", False):
        return  # already fast-closed by an earlier seam (NOSAVE)
    if getattr(client, "socket_file", None) is None:
        return  # server already shut down
    # #4214: a spent exit budget skips the co-tenant probe too (the probe is
    # bounded per call, but N clients x probe is the same aggregate tail the
    # budget exists to cap). Gated on the same eligibility as the fast path:
    # only a fast-closeable client may be skipped, because a path-based server
    # runs redislite's normal SAVE close and is reaper-PROTECTED by design.
    if (at_exit and _fast_atexit_enabled()
            and _is_ephemeral_test_server(client)
            and _atexit_budget_expired()):
        _neutralize_redislite_cleanup(client)
        _release_owner_quietly(db)
        return

    # #3653: redislite's own count is registry-based and reads 0 once the
    # shared registry file is gone — a GC-time close would then SHUTDOWN the
    # live server and delete its socket dir under a live co-tenant. Use the
    # registry-independent co-tenant test instead (strictly stronger: it also
    # covers an unrecorded/uninstrumented peer, fail closed).
    try:
        shared = cotenant_holds_server(client)
    except Exception:
        return  # cannot determine sharing -> leave the server alone
    if shared:
        # Other clients (this process or another) share the server — drop
        # our connection only; the last owner's close/GC/exit shuts it down.
        disconnect_only(client)
        # #3653 F1: redislite's OWN atexit `_cleanup` + `__del__` are not
        # covered by this seam; neutralise them so our exit cannot stop the
        # live co-tenant's server (the registry-based `_connection_count`
        # reads 0 once the shared registry file is gone).
        _neutralize_redislite_cleanup(client)
        # #3599: release THIS client's owner-record claim. A shared server
        # would otherwise keep the record (and the per-process refcount)
        # until process exit, so a later construct/close on the same socket
        # path could never drive the refcount to 0 and drop the record.
        _release_owner_quietly(db)
        return
    rdir = getattr(client, "redis_dir", None)
    sock_path = getattr(client, "socket_file", None)
    pid_before = _server_pid(client)
    try:
        if atexit_fast_close(client, at_exit=at_exit):
            _release_owner_quietly(db)
            return
    except Exception:
        pass  # probe/gating failure -> fall through to the normal close
    try:  # noqa: SIM105
        client._cleanup()
    except Exception:
        pass
    # #3653: `cotenant_holds_server()` above already dropped this client's
    # pool (its F4 probe). A `_cleanup()` that aborts (a partially-created
    # redislite client with no `connection_pool`, a vanished socket dir)
    # leaves the live pidfile in place, and redislite's own atexit
    # `_cleanup` + `__del__` then run it again and throw. Neutralize every
    # such client here so it reaches `__del__` already neutralized
    # (idempotent — a no-op when `_cleanup` succeeded).
    # #3653 F3: redislite's `_cleanup` only rmtrees inside `if self.pid:`,
    # so a server that was already dead (pid 0) strands its dir. Reclaim it
    # here — the fast path above already does this for the CI-default case,
    # this covers the flag-off / non-ephemeral fall-through.
    _neutralize_redislite_cleanup(client)
    if not pid_before:
        _remove_ephemeral_socket_dir(rdir, sock_path)
    # #4487 review: `_cleanup()` can null `socket_file`, so hand the socket we
    # captured BEFORE it to the release fallback (a raw client has no
    # idempotent `_t_release_owner` to fall back on).
    _release_owner_quietly(db, sock_path)


def _release_owner_quietly(db, sock: str | None = None) -> None:
    """#3599: release a client's owner claim from GC/**non-raising** contexts.

    Prefers the guarded wrapper's idempotent ``_t_release_owner``; a raw
    redislite client has no such method and falls back to a direct
    ``forget_owner`` on ``sock`` (the caller-captured path) or its own socket
    path.
    """
    try:
        release = getattr(db, "_t_release_owner", None)
        if release is not None:
            release()
            return
        forget_owner(sock or owner_socket_of(db))
    except Exception:  # GC/teardown context: never raise
        pass


# ── Issue #2203: terminating-signal teardown guard ────────────────────────
#
# redislite's redis-server child DAEMONIZES at startup (`daemonize yes` in
# the config redislite writes; empirically ppid=1 in its own session), so it
# is never in the Python parent's process group: a terminating signal that
# kills the parent can never reach the server by process-group delivery.
# Python's DEFAULT disposition for SIGTERM/SIGHUP is immediate process death
# WITHOUT running atexit handlers — and SIGINT is IGNORED for the whole
# process lifetime when the interpreter started with stdin not a tty
# (CPython sets SIG_IGN; the reported "tortoise index github ignores
# Ctrl-C/kill -INT" symptom). Every OTHER exit path (normal return, sys.exit,
# uncaught exception, interactive KeyboardInterrupt) runs the registered
# atexit teardown — redislite's own `_cleanup` and the
# register_atexit_close / register_gc_close seams above — which shuts each
# server down with last-client semantics (SAVE on the last client,
# disconnect-only for a shared server). A process killed with
# SIGTERM/SIGHUP, or SIGINT-ed while ignored, skipped all of it and orphaned
# its redis-server: the 2026-09-03 first-run trial left orphans outliving
# (a) the selfhost daemon (SIGTERM), (b) the stdio MCP server (client
# disconnect → harness kill), and (c) `tortoise index github`. Orphans hold
# the single-writer embedded file for the next run.
#
# The guard below closes the gap. It does NOT raise SystemExit from the
# handler (the obvious "unwind to atexit" move): inside an asyncio event
# loop the raised exception can land inside a task and be swallowed as a
# never-retrieved task exception, leaving the server process running with
# its embedded server still open (observed against the MCP stdio transport).
# Instead the handler (1) closes every live embedded client INLINE — the
# pool lock redis-py uses is an RLock, so a handler preempting the main
# thread mid-command re-acquires it reentrantly instead of deadlocking, and
# redislite's cleanup falls back to pid SIGTERM/SIGKILL if the shutdown
# command errors — then (2) restores the default disposition and re-raises
# the signal, so the process dies with the conventional signal semantics
# (WIFSIGNALED; shell status 143/130/129) regardless of what the preempted
# code was doing. No reliance on unwinding, no asyncio task to swallow the
# exception, no dependency on atexit running.
#
# To close the clients the guard tracks them in a process-wide weak registry
# (`register_embedded_client`, called from the guarded tortoise.FalkorDB
# subclass at construction). Weak refs keep the #1475 close-on-GC semantics
# intact (a leaked client is still collectable; the finalizer still closes
# it) — the registry is only a liveness view, not a pin.
#
# Coverage (idempotent install — call from the entry points that own the
# process; NEVER from client construction — see
# tests/test_projection_lifecycle.py::test_no_per_instance_signal_handlers):
#   SIGTERM, SIGHUP — replaced while still at the default disposition. A
#       host that installed its OWN handler keeps it during its run — e.g.
#       uvicorn replaces SIGTERM with its graceful-shutdown handler while
#       serving, then RESTORES the pre-existing disposition (this guard) and
#       re-raises the signal at the end of the drain, so the embedded close
#       still runs before the final death. The drain is bounded by
#       timeout_graceful_shutdown so a `docker stop` cannot SIGKILL the
#       process before that close finishes.
#   SIGINT — only when the interpreter started with it IGNORED. Interactive
#       SIGINT keeps raising KeyboardInterrupt, which reaches atexit.
#
# Residual boundary (unchanged by design): SIGKILL and hard crashes cannot
# run Python, so nothing in-process can clean up — those orphans are the
# reaper's job (embedded_reaper + the conftest/CI hygiene sweeps, #2052;
# reaper pidfile-identity work, #1448).
import signal as _signal  # noqa: E402
import weakref as _weakref_registry  # noqa: E402

_TERM_HANDLED_SIGNALS = ("SIGTERM", "SIGHUP")
_signal_guard_installed = False
# Live embedded redislite clients this process opened (weak: never pins a
# client — #1475 close-on-GC stays intact; dead referents vanish on
# iteration). Registered by tortoise.FalkorDB.__init__ (the guarded subclass
# every embedded construction funnels through).
_embedded_clients: _weakref_registry.WeakSet = _weakref_registry.WeakSet()


def register_embedded_client(client) -> None:
    """Track a live embedded redislite client for the #2203 signal teardown.

    Weak (WeakSet) — registration must never pin the client alive (that
    would defeat the #1475 close-on-GC finalizer for leaked clients). Called
    from the guarded ``tortoise.FalkorDB`` subclass after the server starts;
    never registers host/port (server-mode) constructions — they have no
    redis child to reap and their pools belong to a live remote server.
    """
    try:  # noqa: SIM105
        _embedded_clients.add(client)
    except TypeError:
        pass  # unweakrefable client — teardown just skips it


def embedded_clients_snapshot() -> set:
    """Snapshot the live embedded clients of THIS process.

    The weakset above is process-global; a caller that owns only the clients
    it opens (``mcp_server.main()``) needs to
    distinguish "already here when I started" from "mine". A co-tenant
    (e.g. a session-scoped ``shared_proj`` in an in-process pytest run) IS
    live here, and closing it tears down a server the caller never owned.
    Take this before opening anything, pass it to ``close_embedded_clients``
    as ``exclude``.
    """
    return set(_embedded_clients)


def close_embedded_clients(*, exclude: set | None = None) -> int:
    """Close every live embedded client this process opened (issue #2203).

    ``exclude`` — a set from :func:`embedded_clients_snapshot` — leaves the
    clients in it running. Pass it whenever the caller owns only the clients
    IT opened: the default (``None``) is the process-owning / terminating-
    signal path, where closing everything is correct. Without it, an
    in-process caller shuts down a co-tenant's server and rmtree's its socket
    dir, so the co-tenant's later tests die on
    ``redis.socket: No such file or directory`` (#7728).

    Routes each client through the SAME idempotent seams normal teardown
    uses (redislite last-client semantics: the final close shuts the server
    down with a save; shared servers survive for their other clients):
      1. the #1371 ephemeral fast-close (NOSAVE, only for test-tree servers
         whose TORTOISE_FAST_ATEXIT resolves truthy) and
      2. the guarded subclass ``_t_close`` (``FalkorDB.close`` →
         redislite ``_cleanup``) — the raw-client fallback mirrors that.
    Signal-handler-safe in practice: redis-py's pool lock is an RLock, so a
    handler that preempted the main thread mid-command re-enters instead of
    deadlocking, and ``_cleanup`` escalates to pid SIGTERM/SIGKILL when the
    shutdown command itself errors. Never raises. Returns the number of
    clients closed.
    """
    closed = 0
    for client in list(_embedded_clients):
        if exclude is not None and client in exclude:
            continue  # co-tenant: not ours to close
        # The registry holds the guarded ``tortoise.FalkorDB`` wrapper; the
        # #1371 fast-close probe reads ``dbdir``/``socket_file`` off the
        # INNER redislite client (the wrapper has neither — it only owns
        # ``close()`` → ``client._cleanup()``).
        # #4487 review: a raw embedded `Redis` exposes `.client` as a bound
        # method; never treat a callable as the inner client.
        _c = getattr(client, "client", None)
        inner = _c if (_c is not None and not callable(_c)) else client
        # #4487 review (cycle 2): capture the socket BEFORE any teardown —
        # redislite's `_cleanup()` nulls `socket_file`, and a raw client has
        # no idempotent `_t_release_owner` to fall back on, so a post-teardown
        # `owner_socket_of(inner)` resolves None and STRANDS the claim (the
        # refcount then short-circuits `record_owner` forever, leaving a later
        # live server on this path uninstrumented — the #4487 class).
        sock_before = getattr(inner, "socket_file", None) or owner_socket_of(inner)
        try:
            # #4214: this is the #2203 terminating-signal teardown — the
            # process is about to die (`os.kill(self, signum)` follows), so
            # it takes the exit-seam semantics: a spent budget stops the
            # close rather than delaying the death it exists to perform.
            if atexit_fast_close(inner, at_exit=True):
                closed += 1
                _release_owner(client, inner, sock_before)
                continue
        except Exception:
            pass  # probe/gating failure -> fall through to the normal close
        t_close = getattr(client, "_t_close", None)
        if t_close is not None:
            try:  # noqa: SIM105
                t_close()
            except Exception:
                pass  # teardown context: never raise
            _release_owner(client, inner, sock_before)
            closed += 1
            continue
        cleanup = getattr(client, "_cleanup", None)
        if cleanup is not None:
            try:  # noqa: SIM105
                cleanup()
            except Exception:
                pass
            # #3653: same contract as `_gc_close` — a raw client whose
            # `_cleanup` aborted must not re-run it from `__del__`.
            _neutralize_redislite_cleanup(inner)
            closed += 1
        _release_owner(client, inner, sock_before)
    return closed


def _release_owner(client, inner, sock: str | None = None) -> None:
    """#3599: release a client's owner-record claim (never raises).

    Prefers the guarded wrapper's idempotent ``_t_release_owner`` (which
    also handles the refcount when one process holds several clients on a
    shared server); a raw redislite client has no such method and falls
    back to a direct ``forget_owner`` on ``sock`` (the caller-captured path,
    taken BEFORE teardown nulls ``socket_file``) or its own socket path.
    """
    try:
        release = getattr(client, "_t_release_owner", None)
        if release is not None:
            release()
            return
        forget_owner(sock if sock is not None else owner_socket_of(inner))
    except Exception:  # teardown context: never raise
        pass


# ── #3055: the construction window defers a terminating signal ────────────
#
# The #2203 guard above closes every live embedded client when a terminating
# signal lands. It is only correct when the process is QUIESCENT at signal
# time: `close_embedded_clients` reaches redislite's `_cleanup`, which takes
# the server down only when `_connection_count() <= 1` — and during an
# embedded CONSTRUCTION the process holds an in-flight server command, so the
# count is 2, `_cleanup` disconnects the pool only, and the daemonized
# `redis-server` (ppid=1, own session) is ORPHANED.
#
# `tortoise.FalkorDB.__init__` registers the client for teardown AFTER
# `super().__init__()` returns (redislite can only hand back a socket once the
# server is up), so a signal inside that window finds an EMPTY registry and
# there is nothing to close at all. MEASURED on this tree (2026-11-28): a
# SIGTERM delivered between redislite publishing `<db>.settings` and
# construction returning orphaned the server in 6 of 6 runs (`rc=-15`, redis
# pid alive after the parent was gone), and the server carried NO owner record
# (the #4487 patch writes one only after `RedisMixin.__init__` returns), so the
# reaper's fail-closed rule — no record ⇒ unknown ⇒ never reaped — left it for
# good.
#
# The fix is not "shut down harder". From a signal handler the process cannot
# tell its OWN in-flight connection from a CO-TENANT's, and embedded servers
# are shared across processes, so a forceful SHUTDOWN could kill a server
# another live process is using (the design decision recorded on #3055,
# comment #issuecomment-7236177327: option 1, "defer terminating signals
# across the construction window"; option 2, fd-held ownership in the reaper,
# is already landed as #3599/#4487/#4577). Deferring is
# safe precisely because construction is BOUNDED, and it needs no mask: the
# signal is recorded here and re-delivered through the ordinary #2203 teardown
# once the window closes, at which point the process IS quiescent and the
# last-client close does the drain redislite already knows how to do.
#
# Why a HANDLER-level deferral rather than `signal.pthread_sigmask`:
# a mask is PER-THREAD. `mcp_server` / `selfhost` / `hosted_api` are threaded,
# and a thread that already exists when the window opens keeps its unblocked
# mask, so it would still receive the signal and run the handler mid-window
# (reproduced by the #3055 solution-verify round). CPython runs Python signal
# handlers on the MAIN thread only, from a flag the C handler sets, so
# recording the request in the handler is thread-agnostic by construction:
# whichever thread the kernel picks, the request is parked and the window's
# exit honours it. No mask means nothing to restore either — there is no
# disposition left changed if the window is exited by an exception.
#
# Bounds and residuals, stated rather than implied:
#   * The window is the construction only — never a long-running or blocking
#     operation — so a stop is deferred by a server start (seconds), not
#     indefinitely.
#   * `_DEFER_DEADLINE_S` bounds a construction that is SLOW rather than
#     hung, and it bounds BOTH ends of it (review F2): a signal arriving after
#     the deadline is honoured immediately instead of parked, and a signal
#     parked BEFORE it is honoured by a watchdog thread once the deadline
#     passes — so a construction that never returns cannot hold a stop
#     forever. (Bounding only the arrival decision was the first cut's defect:
#     `_defer_started_at` had no second reader, so a parked request waited on
#     the window's `finally`, which a blocked construction never reaches.)
#     A construction blocked inside C still runs no Python handler at all —
#     pre-existing behaviour, not something the deferral changes.
#   * The bound is PROCESS-WIDE, not per window (declared, review round 3):
#     `_defer_started_at` is stamped by the first window and cleared only when
#     the LAST window closes, so overlapping constructions share one 30 s
#     epoch. A chain of overlapping windows therefore cannot defer a stop
#     forever — which is the intent — at the cost that a later overlapping
#     window opens with a partly spent bound and can be torn down mid-
#     construction. Bounded, logged, and preferable to an unbounded deferral.
#   * The design this implements is the recorded decision on #3055 (comment
#     #issuecomment-7236177327: option 1, "defer terminating signals across the
#     construction window", with option 2 — fd-held ownership in the reaper —
#     already landed as #3599/#4487/#4577). The longer scoping document lives
#     on the unmerged branch `docs/scoping-3055` (commit 667761108); it is
#     cited by branch and commit rather than by path because a path that is
#     not in the tree is a 404 for the next reader.
#   * A construction that ABORTS (raises) still leaves the window through the
#     context manager's `finally`, and a deferred request is still honoured
#     there: the termination request wins over the exception, which is what a
#     SIGTERM means.
#   * Constructions that bypass `tortoise.FalkorDB` (raw `redislite` clients)
#     are NOT deferred, but they do get an owner record from the #4487 patch,
#     so an orphan they leave is one the reaper can confirm and reap — the
#     fail-closed path, not the permanent leak.
_DEFER_DEADLINE_S = 30.0
#: How often the watchdog re-reads the parked state. A tick, not a timer: the
#: bound only has to be true, not precise, and a poll costs one wake-up per
#: tick instead of a thread per construction.
_DEFER_WATCHDOG_TICK_S = 0.5

#: ⛔ THE HANDLER NEVER TAKES THIS LOCK (fresh-context review F1). Python runs
#: signal handlers on the MAIN thread, at a bytecode boundary — including
#: while that same thread is part-way through a critical section of this lock.
#: `threading.Lock` is not reentrant, so a handler that took it would block on
#: a lock its own thread holds and nothing could release it: no death, no
#: teardown, no close, and the supervisor's SIGKILL then leaves exactly the
#: unrecorded orphan this seam exists to prevent. (`RLock` is not the fix
#: either — its ownership bookkeeping is not signal-safe.) The lock is
#: therefore WINDOW-SIDE ONLY, guarding the depth counter against two
#: construction threads; the handler reads plain ints and does one
#: first-writer-wins store, all of which are single bytecodes under the GIL.
_defer_lock = threading.Lock()
_defer_depth = 0
_defer_started_at: float | None = None
_deferred_signum: int | None = None
#: True from the moment the teardown starts. A signal that re-enters the
#: handler while this is set is the "hurry up and die" case AND the guard
#: against a recursion: on a non-main thread `signal.signal` raises, so the
#: re-raised signal would land in this handler again instead of the default
#: disposition.
_teardown_in_progress = False
#: The one watchdog thread that bounds how long a PARKED request may wait (F2).
#: Nothing bounds it otherwise: `_DEFER_DEADLINE_S` is read by the handler to
#: decide whether to park a NEW signal, and the parked one is otherwise
#: honoured only by the window's `finally` — which a construction that never
#: returns never reaches. The watchdog exists to be the second reader.
_defer_watchdog: threading.Thread | None = None


def _defer_terminating_signal(signum) -> bool:
    """Park a terminating signal while a construction window is open (#3055).

    Returns True when the signal was parked (the handler must return without
    tearing anything down) and False when it must be honoured immediately —
    no window open, or the window has already outrun `_DEFER_DEADLINE_S`.

    ⛔ LOCK-FREE BY CONSTRUCTION (review F1): this is called ONLY from the
    signal handler, on the main thread, at an arbitrary bytecode boundary of
    that same thread. Taking `_defer_lock` here would deadlock whenever the
    signal interrupted the window's own critical section — and it would break
    the recorded wiring row "a second terminating signal inside the window is
    parked like the first" into a hang on the path an operator reaches
    precisely BECAUSE the first stop looked ineffective. Every read below is a
    plain int/float load and the single write is idempotent (first request
    wins), so no lock is needed for correctness.
    """
    global _deferred_signum
    if _defer_depth <= 0:
        return False
    started = _defer_started_at
    if started is not None and (time.monotonic() - started) > _DEFER_DEADLINE_S:
        return False
    if _deferred_signum is None:
        # First request wins: a second terminating signal inside the same
        # window is the same request ("stop"), and re-raising the FIRST one
        # keeps the exit convention the caller observed.
        _deferred_signum = int(signum)
        # ⛔ RE-READ THE DEPTH — the store above is not atomic WITH the window's
        # close (review round 3, F1). A WORKER thread can own the window
        # (`mcp_server`/`selfhost`/`hosted_api`), and the GIL can switch
        # between the depth check at the top of this function and this store:
        # the close then harvests `_deferred_signum is None`, clears the
        # stamps and returns normally, and no `finally` will ever come back
        # for the request this caller just parked — the stop is dropped and
        # the caller never dies (a Python handler cannot interleave with its
        # OWN thread's `finally`, which is why only the multi-threaded case
        # reaches this). The store is first-writer-wins, so the re-read is the
        # proof that THIS caller owns the parked request; if no window is open
        # any more, the stop is ours to honour now rather than park.
        if _defer_depth <= 0:
            return False
    return True


def _defer_watchdog_loop() -> None:
    """Honour a PARKED request once the window has overrun its bound (#3055 F2).

    The parked state is otherwise bounded by nothing: the window's `finally`
    is the only reader, and a construction that blocks (a peer's `flock`, a
    stale `<db>.settings`, an NFS `dir` — all reachable from
    `RedisMixin.__init__`) never reaches it. Without this loop the stop is
    simply dropped and the supervisor's SIGKILL produces the unrecorded
    orphan the deferral exists to prevent.

    Started OUTSIDE any signal context (never from the handler), so creating
    the thread cannot itself re-enter the machinery it is bounding. It exits
    on its own once the window is closed and no request is parked — i.e. as
    soon as the state it bounds cannot exist — so it is one sleeping daemon
    thread for the duration of a construction and nothing at rest.
    """
    global _defer_watchdog, _deferred_signum
    while True:
        time.sleep(_DEFER_WATCHDOG_TICK_S)
        with _defer_lock:
            depth = _defer_depth
            started = _defer_started_at
            parked = _deferred_signum
            if depth <= 0 and parked is None:
                _defer_watchdog = None
                return
            if parked is not None and (
                    started is None
                    or (time.monotonic() - started) > _DEFER_DEADLINE_S):
                # `started is None` with a parked request is the stranded-park
                # state (F1): the window that should carry it closed before the
                # handler finished storing it. Honouring it here is the belt to
                # the handler's re-read braces — whichever thread gets there
                # first, the stop is honoured exactly once (`_teardown_and_die`
                # is re-entrancy-safe).
                _deferred_signum = None
                overran = True
            else:
                overran = False
        if overran:
            logger.warning(
                "#3055: embedded construction overran the %.0fs deferral bound "
                "(or closed under a parked request) — honouring the terminating "
                "signal (%d) now instead of holding the stop indefinitely. "
                "NOTE: the in-flight construction guarantees redislite's "
                "last-client close DECLINES here, so the server may survive as "
                "an orphan — reaped when it carries an owner record, and "
                "fail-closed (never reaped) if it never got one. Bounding the "
                "STOP is the contract on this path; closing the server is not "
                "available from a non-main thread mid-construction.",
                _DEFER_DEADLINE_S, parked)
            # EXIT CONVENTION ON THIS PATH, stated rather than accidental: the
            # callback is not the main thread, so `signal.signal` is refused and
            # the default disposition CANNOT be restored — re-raising would land
            # in this module's own handler instead of killing the process. So
            # `_teardown_and_die` takes its documented `os._exit(128+signum)`
            # arm: status 143 for SIGTERM, not WIFSIGNALED. The supervisor sees
            # the same "stopped" either way; what it must never see is a live
            # process still serving. (The warning above states the server's own
            # survival honestly — review round 3, F4.)
            _teardown_and_die(parked)


def _arm_defer_watchdog() -> None:
    """Start the watchdog unless it is already running (never holds the lock).

    NEVER RAISES (review round 3, F2): this runs on the construction path, so
    `threading.Thread.start()`'s `RuntimeError` (pthread_create failing on
    thread/FD exhaustion) must not fail an embedded construction. Losing the
    watchdog degrades to "a parked request waits for the window's `finally`" —
    the pre-round-2 behaviour — while the ARRIVAL-time deadline still declines
    to park anything past the bound, so the degradation is bounded and logged
    rather than silent.
    """
    global _defer_watchdog
    thread = _defer_watchdog
    if thread is not None and thread.is_alive():
        return
    # Two constructions can reach here at once; both may spawn a thread, and
    # the loser simply exits on its first tick (depth/parked are re-read under
    # the lock). One spare sleeping thread for one tick is cheaper than
    # holding `_defer_lock` across `Thread.start()`.
    try:
        thread = threading.Thread(target=_defer_watchdog_loop,
                                  name="tortoise-defer-watchdog", daemon=True)
        _defer_watchdog = thread
        thread.start()
    except (RuntimeError, MemoryError, OSError) as exc:
        _defer_watchdog = None
        logger.warning(
            "#3055: could not start the deferral watchdog (%s) — a parked "
            "terminating signal now waits for the construction window to "
            "close instead of being honoured at the %.0fs bound",
            exc, _DEFER_DEADLINE_S)


@contextlib.contextmanager
def defer_terminating_signals():
    """Hold a terminating signal until an embedded construction completes.

    Wrap a construction window (see `tortoise.FalkorDB.__init__`): a
    SIGTERM/SIGHUP/ignored-SIGINT delivered inside it is PARKED by
    `_embedded_term_handler` instead of tearing down a half-built client, and
    is re-delivered through the ordinary #2203 teardown on exit — when the
    process is quiescent, so redislite's last-client close actually stops the
    server (#3055).

    Exit by exception is not a special case: the `finally` closes the window
    like any other exit, and a parked request is honoured there — the
    termination request outranks the exception.

    When the signal was parked, this context manager DOES NOT RETURN from the
    `finally`: the process dies by the signal, exactly as it would have
    without the deferral, only after the server has been closed. Callers must
    therefore not depend on running code after the `with` block on that path.
    """
    global _defer_depth, _defer_started_at, _deferred_signum
    with _defer_lock:
        _defer_depth += 1
        if _defer_started_at is None:
            _defer_started_at = time.monotonic()
    try:
        # ⛔ INSIDE the `try` (review round 3, F2): if arming ever raised, the
        # increment and the stamp above would never be unwound — the depth
        # would stay >= 1 for the rest of the process and, once the stale stamp
        # passed the deadline, `_defer_terminating_signal` would decline every
        # later signal, silently reverting to the pre-fix behaviour this whole
        # seam exists to remove. `_arm_defer_watchdog` is itself never-raise;
        # this is the second lock on that door.
        _arm_defer_watchdog()
        yield
    finally:
        parked: int | None = None
        with _defer_lock:
            # max(0, …): an out-of-order exit (a caller that swallows the
            # generator, or a re-entrant window) must not drive the counter
            # negative and silently disable deferral for the next window.
            _defer_depth = max(0, _defer_depth - 1)
            if _defer_depth == 0:
                _defer_started_at = None
                parked = _deferred_signum
                _deferred_signum = None
        if parked is not None:
            _teardown_and_die(parked)


def _teardown_and_die(signum) -> None:
    """Close every live embedded client, then die by ``signum`` (#2203/#3055).

    The one death path for the immediate case, the deferred case and the
    watchdog's overrun case, so they cannot drift apart. `_teardown_in_progress`
    makes a re-entrant signal an instant death — a second stop request while
    this one is running is "hurry up and die".

    Two exit conventions, and which one is taken is a property of the CALLER,
    not a detail: on the main thread the default disposition is restored and
    the signal re-raised, so the process dies by the signal (WIFSIGNALED, the
    #2203 contract). `signal.signal` is refused off the main thread, so when
    the restore does not happen the only honest exit is `os._exit(128+signum)`
    — re-raising there would re-enter this module's own handler instead of
    killing the process (review F2).
    """
    global _teardown_in_progress, _deferred_signum
    if _teardown_in_progress:
        os._exit(128 + int(signum))
    _teardown_in_progress = True
    _deferred_signum = None
    try:
        _signal.signal(signum, _signal.SIG_DFL)
        restored = True
    except (ValueError, OSError, RuntimeError):
        restored = False
    try:
        close_embedded_clients()
    finally:
        if not restored:
            # Not the main thread (or an unsupported signal): the disposition
            # is still our handler, so the process must be terminated here.
            os._exit(128 + int(signum))
        try:
            os.kill(os.getpid(), signum)
        except (OSError, ValueError):
            # Signal delivery failed (e.g. signum became invalid) — never
            # leave the process alive after a termination request.
            os._exit(128 + int(signum))


def _embedded_term_handler(signum, _frame) -> None:
    """Terminating-signal handler (issue #2203, #3055).

    While a construction window is open (#3055) the request is PARKED —
    tearing down mid-construction is what orphaned the server — and the
    window's exit re-delivers it. Otherwise: restore the default disposition
    FIRST (a second signal during teardown means "hurry up and die" — instant
    default death), then close every live embedded client (see
    close_embedded_clients — inline, never raises), then re-raise the original
    signal so the process dies with the conventional signal semantics
    (WIFSIGNALED; shell status 128+signum) no matter what the preempted code
    was doing. The re-raised signal is blocked while the handler runs (Python
    installs handlers without SA_NODEFER), so the default-action death lands
    the moment this handler returns.
    """
    if _defer_terminating_signal(signum):
        return
    _teardown_and_die(signum)


def install_embedded_signal_cleanup() -> bool:
    """Wire terminating signals to embedded-server teardown (issue #2203).

    Installs the #2203 guard on the signals whose DEFAULT disposition would
    kill the process without closing its embedded redis-server children:
      - SIGTERM / SIGHUP: replaced only while still SIG_DFL — a host that
        installed its own handler keeps it (its graceful path also ends in
        interpreter exit → atexit).
      - SIGINT: replaced only when the interpreter started with SIG_IGN
        (stdin not a tty) — a real Ctrl-C on a tty keeps raising
        KeyboardInterrupt (which already reaches atexit).

    Idempotent per process. Safe to call from every owning entry point (CLI
    main, MCP stdio main, selfhost daemon import) — the second call no-ops.
    Never raises; returns True when at least one disposition was replaced
    (False when everything was already handled or the platform lacks the
    signal).
    """
    global _signal_guard_installed
    if _signal_guard_installed:
        return False

    replaced = False
    for name in _TERM_HANDLED_SIGNALS:
        signum = getattr(_signal, name, None)
        if signum is None:
            continue  # platform lacks the signal (e.g. SIGHUP on Windows)
        try:
            if _signal.getsignal(signum) in (_signal.SIG_DFL, None):
                _signal.signal(signum, _embedded_term_handler)
                replaced = True
        except (ValueError, OSError, RuntimeError):
            pass  # non-main thread or unsupported — skip, never raise
    # SIGINT: only the ignored-at-startup case (non-tty). Interactive SIGINT
    # (KeyboardInterrupt) is left alone — it already reaches atexit.
    try:
        if _signal.getsignal(_signal.SIGINT) is _signal.SIG_IGN:
            _signal.signal(_signal.SIGINT, _embedded_term_handler)
            replaced = True
    except (ValueError, OSError, RuntimeError):
        pass
    _signal_guard_installed = True
    return replaced


# ── #3599: per-server owner records ────────────────────────────────────
# The reaper's only_safe mode could not distinguish a SIGKILLed suite's
# orphan from a live suite's between-tests idle server on pid/detachment
# alone (#1557 — every redislite server daemonizes to ppid=1), so #1642
# gated orphan confirmation on a GLOBAL condition (`not suites_active`).
# On a host running a fleet of concurrent sessions that condition is never
# true, so `_orphan_confirmed` was never set and the only_safe reaper
# (launchd cron + the conftest end-sweep) was permanently a no-op — every
# SIGKILLed lane left its servers behind (#3599: 527 orphans, load 98 on
# 10 CPUs).
#
# Fix: record the OWNERS of each server — one file per owning process, in
# the server's OWN socket dir — so orphanhood becomes a per-server
# question ("does this server still have a live owner?") that needs no
# reference to any other suite. A shared server is safe by construction:
# every constructor writes its own record, so a co-tenant that attaches
# after the creator has exited keeps its own live entry and the server is
# never confirmed.
#
# The reaper owns the format and the constant (OWNERS_DIRNAME); this module
# is the only writer. Identity is (pid, process start time) — the #1642
# FIX 5 recycled-pid defence — so a record left behind by a SIGKILLed owner
# reads as provably dead instead of aliasing a later process.


def owner_record_dir(socket_file: str) -> str:
    """Dir holding the owner records for the server at ``socket_file``."""
    return os.path.join(os.path.dirname(os.path.abspath(socket_file)),
                        OWNERS_DIRNAME)


#: Per-process refcount of live clients per socket path (see record_owner/
#: forget_owner — several clients in ONE process share a single record, so a
#: record is only dropped when the last of them closes).
_owner_refcounts: dict[str, int] = {}

#: #4577: per-process fd holding the SHARED ``flock`` on each socket's owner
#: dir ``.lock``, keyed by the same abspath key as `_owner_refcounts`. The fd
#: is kept OPEN for the process lifetime and closed only when the refcount
#: reaches 0, so the kernel holds the lock exactly as long as this process is
#: a live owner. Kept in lockstep with `_owner_refcounts` so no fd leaks
#: (every key is popped and closed on the last `forget_owner`; the at-fork
#: hook re-acquires fresh descriptors, see `_adopt_owner_records_after_fork`).
_owner_lock_fds: dict[str, int] = {}

#: #3630 F1: guarded clients whose owner-record release is IN FLIGHT in this
#: process, keyed by the same abspath as `_owner_refcounts`, each entry a list
#: of the clients mid-release. `_t_release_owner` publishes its client here
#: (`begin_owner_release`) BEFORE it sets `_t_owner_released` and before it
#: calls `forget_owner`; `forget_owner` consumes THIS client's entry and the
#: at-fork adoption hook reconciles the rest. A `fork()` from another thread
#: can land BETWEEN the flag-set and the decrement, and the child inherits no
#: threads — so a release that had already passed the flag-set can NEVER
#: complete in the child. Without this ledger the child would inherit that
#: client's claim with no way to ever decrement it, the count could never
#: reach 0, and the child's own record would keep naming a LIVE owner for a
#: child with no live client: the server is then never reaped (a leak — the
#: opposite polarity to the #1557 kill, but the same never-reaped outcome).
#:
#: ⛔ The ledger is IDENTITY-keyed, and it is only ever retracted by the
#: client it names (`_retract_one_owner_release`). The pre-fix positional
#: `entries.pop()` retracted the youngest marker instead, so under two
#: concurrent releases one client's `forget_owner` could consume another's
#: marker — leaving a marker whose claim was already gone and a live client
#: unmarked, and the at-fork correction (which then subtracted by COUNT but
#: assigned the flag by IDENTITY) dropped a live client's claim to 0 (#3630
#: P1). Identity alignment is what makes `L - M ≥ live` hold BY
#: CONSTRUCTION rather than by an argument about interleavings.
_owner_releases_in_flight: dict[str, list] = {}

#: #3630 F2: sockets whose THIS-process owner record is known to be MISSING
#: even though `_owner_refcounts` holds a claim for them. The at-fork adoption
#: writes the child's own record outside `record_owner`; when that write fails
#: the inherited claim is kept (fail loud, never drop a live owner), and
#: without this ledger every later `record_owner` would short-circuit on the
#: count and never retry — leaving the child's record absent for the rest of
#: its life even after the cause cleared. `record_owner` retries the write
#: while the key is here, and the key is dropped as soon as the file exists.
_owner_record_pending: set[str] = set()


def _acquire_owner_lock(socket_file: str) -> int | None:
    """Take and HOLD a shared ``flock`` on the owner dir's ``.lock`` (#4577).

    The reaper's liveness question ("does this server still have a live
    owner?") becomes a KERNEL FACT when it is answered by a held lock: the
    kernel releases the lock when the last fd referring to the open file
    description is closed, i.e. when this process dies. That is strictly
    stronger than the pid+start inference (#3599 / #1642 FIX 5), which needs
    a ``ps`` read and still has a recycled-pid / unreadable-start failure
    class (an inference can be wrong; a held lock cannot).

    ``O_NOFOLLOW`` so a symlink planted at ``.lock`` in a shared tempdir is
    never followed (#4098 discipline): the open fails with ELOOP and this
    process simply carries no lock, which the reader treats as "unknown" and
    falls back to the records. Never raises — a lock we cannot take is a
    missing optimisation, never a construction failure.

    Returns the held fd (the caller keeps it open for the process lifetime)
    or None when no lock could be taken.
    """
    path = os.path.join(owner_record_dir(socket_file), OWNER_LOCK_NAME)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return None
    try:
        # #4577 review, #4098 discipline: reject a planted NON-REGULAR file.
        # On Linux `flock` on a FIFO SUCCEEDS, so without this the writer
        # would "hold" a lock the reader must then refuse to open (which,
        # unguarded, blocks forever). No lock -> the records stay the
        # fallback signal.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            with contextlib.suppress(OSError):
                os.close(fd)
            return None
    except OSError:
        with contextlib.suppress(OSError):
            os.close(fd)
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError:
        # A lock we cannot take is "no lock"; close the fd rather than leak
        # it — the record files remain the fallback liveness signal.
        with contextlib.suppress(OSError):
            os.close(fd)
        return None
    return fd


def _release_owner_lock(key: str) -> None:
    """Drop this process's shared ``flock`` for ``key`` (last owner only).

    Closing the fd is what releases the lock (the kernel drops it with the
    open file description); the explicit ``LOCK_UN`` just makes the release
    immediate and self-documenting. Never raises.

    Then reclaim the ``.lock`` file so the owner dir can be removed when this
    process was the LAST owner on the host — otherwise every close would
    strand a ``.lock``-only ``.tortoise-owners`` dir (the temp-dir leak class
    #3599 exists to fight). The reclaim is gated on an EXCLUSIVE
    non-blocking lock taken AFTER our own release: a competing live owner's
    shared lock makes the attempt fail, and the file is then left in place
    for it. (Unlinking would be safe even then — a live owner always has a
    record file, which is the fallback signal — but keeping the stronger
    signal whenever any other owner exists is strictly better.)
    """
    fd = _owner_lock_fds.pop(key, None)
    if fd is None:
        return
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)
    path = os.path.join(owner_record_dir(key), OWNER_LOCK_NAME)
    try:
        probe = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return  # already gone / unreadable — nothing to reclaim
    try:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another live owner still holds it -> leave the file
        with contextlib.suppress(OSError):
            os.unlink(path)
    finally:
        with contextlib.suppress(OSError):
            os.close(probe)

#: Cache of THIS process's start time, keyed by pid (#4487).
#: `record_owner` runs on EVERY construction now, and `_process_start_time`
#: shells out to `ps` — a fork+exec per client, which on a loaded runner is
#: real load and was implicated in the carve-out lane's time-bounded waits.
#: A process's own start time never changes, so resolve it once; the pid key
#: keeps this correct across `fork()` (a child sees its own pid).
_own_start_cache: dict[int, float | None] = {}


def _own_start_time() -> float | None:
    """This process's start time, resolved at most ONCE per pid (#4487)."""
    pid = os.getpid()
    if pid not in _own_start_cache:
        from tortoise.embedded_reaper import _process_start_time
        try:
            _own_start_cache[pid] = _process_start_time(pid)
        except Exception:
            _own_start_cache[pid] = None
    return _own_start_cache[pid]


def _owner_record_stamp() -> str:
    """This process's owner-record filename stamp: ``<pid>-<start>``.

    An undeterminable start time is stamped ``unknown``; ``_owner_records``
    treats that as LIVE (fail closed) — never as a dead owner.
    """
    start = _own_start_time()
    return f"{os.getpid()}-{'unknown' if start is None else int(start)}"


def _write_owner_record_file(socket_file: str) -> bool:
    """Write THIS process's ``<pid>-<start>`` owner record for a socket.

    Split out of `record_owner` so the at-fork adoption (#3630) can write the
    child's own record WITHOUT touching the inherited per-socket refcount.
    The old hook conflated the two jobs — it cleared the (already correct)
    inherited counts purely to force this write, and rebuilt every count as
    1 in the process.

    Idempotent (``O_EXCL``; a pre-existing record is success). Never raises —
    an unwritable socket dir leaves the server uninstrumented and the reaper
    falls back to its global gate (fail closed). Returns True when this
    process's record file exists afterwards.
    """
    try:
        os.makedirs(owner_record_dir(socket_file), exist_ok=True)
    except OSError:
        return False
    try:
        fd = os.open(os.path.join(owner_record_dir(socket_file),
                                  _owner_record_stamp()),
                     os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        return True  # already recorded by this process' first client
    except OSError:
        return False
    return True


def _write_owner_record_file_tracked(socket_file: str) -> bool:
    """`_write_owner_record_file` plus the #3630 F2 retry ledger.

    Records whether THIS process's ``<pid>-<start>`` record for the socket is
    still MISSING (`_owner_record_pending`), so the next `record_owner` claim
    can retry the write instead of short-circuiting on the inherited refcount
    forever. A transient failure — an owner dir unwritable at the fork, a peer
    mid-unlink — therefore HEALS on the next claim; the ledger entry is
    dropped the moment the file exists (or the claim is forgotten).
    """
    key = os.path.abspath(socket_file)
    ok = _write_owner_record_file(socket_file)
    if ok:
        _owner_record_pending.discard(key)
    else:
        _owner_record_pending.add(key)
    return ok


def begin_owner_release(client, socket_file: str | None) -> str | None:
    """Publish a guarded client's owner-record release as IN FLIGHT (#3630 F1).

    MUST run BEFORE the caller sets ``client._t_owner_released``. A `fork()`
    landing after this call is corrected by the child's adoption hook. Whether
    the inherited claim is KEPT or DROPPED is decided there by the client's
    own flag at the moment of the fork, NOT by the presence of the marker:

      * flag ALREADY True — the release passed the point of no return, so the
        child (no threads) can never complete it: subtract the claim;
      * flag still False — the child's own ``_t_release_owner`` has not
        short-circuited yet and WILL decrement this claim: keep it.

    Publishing before the flag is set is what makes both sides correct: a
    fork in the flag-set gap leaves a marker whose claim is kept (the child
    releases it), and a fork in the flag-set→decrement gap leaves a marker
    whose claim is dropped (the child cannot).

    At most ONE marker per (socket, client): a duplicate would make the
    at-fork subtraction count two pending decrements for one claim. The
    publish is therefore idempotent for a client already in flight.

    Returns the socket key to hand back to `end_owner_release`, or None when
    there is no socket to key on (nothing was published).
    """
    if not socket_file:
        return None
    key = os.path.abspath(socket_file)
    entries = _owner_releases_in_flight.setdefault(key, [])
    if not any(entry is client for entry in entries):
        entries.append(client)
    return key


def _drop_owner_release_marker(key: str, client) -> None:
    """Remove ``client``'s OWN in-flight release marker for ``key`` (#3630).

    IDENTITY-keyed (`is`), the single retraction primitive: the marker names
    the client whose claim it accounts for, so only that client may consume it
    — never a positional pop and never an ``==`` match. Leaves every other
    client's marker untouched, and drops the list (and its key) once empty.
    """
    entries = _owner_releases_in_flight.get(key)
    if not entries:
        return
    for index, entry in enumerate(entries):
        if entry is client:
            entries.pop(index)
            break
    else:
        return  # not THIS client's marker (already consumed) — leave the rest
    if not entries:
        _owner_releases_in_flight.pop(key, None)


def end_owner_release(key: str | None, client) -> None:
    """Retract a release published by `begin_owner_release` (#3630 F1).

    Only removes ``client``'s OWN entry (never another client's), so it is
    safe to call unconditionally in a `finally`: a concurrent release on the
    same socket keeps its marker. `forget_owner` retracts this client's marker
    itself (see `_retract_one_owner_release`); this is the cleanup net for the
    path where the caller never reaches `forget_owner` (an exception between
    publish and consume).
    """
    if key is None:
        return
    _drop_owner_release_marker(key, client)


def _retract_one_owner_release(key: str, client=None) -> None:
    """Drop ``client``'s OWN in-flight release marker for ``key`` (#3630).

    Called by `forget_owner` BEFORE it moves the refcount: each forget
    decrements exactly ONE client's claim, so it must consume exactly THAT
    client's marker. The pre-fix `entries.pop()` retracted by POSITION
    (youngest first), so with two concurrent releases client A's forget could
    steal client B's marker and leave A's behind — the marker set and the
    count then disagreed about WHICH client was being released, and the
    at-fork correction (count by `len`, flag by identity) dropped a live
    client's claim (#3630 P1). Identity alignment here is what makes
    `L - M ≥ live` hold by construction.

    An identity-less caller (a RAW redislite client, which never publishes a
    marker) consumes NOTHING: popping an unrelated guarded client's marker
    would recreate exactly the divergence this exists to prevent.
    """
    if client is None:
        return
    _drop_owner_release_marker(key, client)


def _owner_release_is_committed(client) -> bool:
    """Has ``client`` passed its owner release's point of no return? (#3630)

    `_t_release_owner` sets ``_t_owner_released`` immediately AFTER publishing
    its marker, so at a fork the flag tells the adoption hook which side of
    that boundary the release is on: True means the child (no threads) can
    never complete it and the claim must be dropped; False means the child's
    own release still will. Never raises, and an unreadable flag reads as NOT
    committed — the safe direction, because keeping an unreleasable claim is a
    leak (never reaped) while dropping a live one is the #1557 kill.
    """
    try:
        return bool(getattr(client, "_t_owner_released", False))
    except Exception:
        return False  # cannot read it -> keep the claim (leak, not kill)


def _adopt_owner_records_after_fork() -> None:
    """Re-establish owner records for inherited clients in a forked child.

    #3599 adversarial review (fail-open): `_owner_refcounts` is inherited
    across `fork()` but the child is a DIFFERENT process, so the parent's
    record does not name it. Without this hook the child's `record_owner`
    would short-circuit on the inherited count and write no
    `<child-pid>-<start>` file; when the parent was then SIGKILLed (no
    `forget_owner` runs) the child — a live owner holding the inherited
    connection — would be invisible, `_owner_records` would report 0 live
    owners, and the reaper would kill the server out from under it.

    So in the child: write the child's own `<child-pid>-<start>` record for
    every socket the parent had claimed, making the child an explicit owner
    in its own right.

    #3630: the inherited per-socket REFCOUNT is KEPT, not reset. It already
    holds the number of live clients this child inherited, and the child's
    `forget_owner` needs exactly that to know when its record is the last
    claim. The previous cut cleared the map and called `record_owner` once per
    socket purely to force the record write — which rebuilt every count as 1,
    so closing one of two inherited clients unlinked the child's record while
    the other was still live (the #1557 fail-open, one fork deep). Writing the
    record file and counting the clients are SEPARATE jobs; only the first
    belongs in this hook (`_write_owner_record_file` does it without a count).

    #4487 review: `_own_start_cache` is inherited too, and a stale entry for
    a pid the KERNEL later reassigns to this child would make `record_owner`
    stamp the child's record with a dead ancestor's start — `_owner_records`
    compares it against the real start, reads the record DEAD, and the reaper
    kills a live owner's server (the #1642 FIX 5 fail-open class). Drop it so
    the child resolves its own start fresh.
    """
    _own_start_cache.clear()
    # #3630: snapshot the inherited counts (do NOT clear them — see above).
    inherited = dict(_owner_refcounts)
    # #3630 F1: reconcile every release that was IN FLIGHT when the fork
    # landed. A guarded client's `_t_release_owner` publishes its release in
    # `_owner_releases_in_flight` (via `begin_owner_release`) BEFORE it sets
    # `_t_owner_released` and BEFORE `forget_owner` moves the count, so a fork
    # on EITHER side of that flag leaves the child correctly counted. The
    # correction splits the markers on the client's OWN flag at fork time:
    #
    #   * flag True  — the release is past the point of no return; the child
    #     inherits no THREADS, so it can never complete it. Without the
    #     subtraction its claim would be inherited but unreleasable,
    #     `forget_owner` could never drive the count to 0, and this child's
    #     record would keep naming a LIVE owner for a child with no live
    #     client — the server is then never reaped (`after_both_closed=1`; a
    #     leak, the opposite polarity to the #1557 kill, but the same
    #     never-reaped outcome).
    #
    #   * flag False — the parent forked in the `begin_owner_release` →
    #     flag-set gap. The child's own `_t_release_owner` has NOT
    #     short-circuited, so it WILL decrement this claim: KEEP it (and leave
    #     the flag False, or the child's release would look already-done and
    #     the claim would leak). Subtracting these — as the pre-fix cut did by
    #     subtracting `len(clients)` while flagging every client True — left a
    #     live, still-releasable client with count 0, no record and no lock:
    #     the #1557 kill polarity, one fork deep (#3630 P1).
    #
    # `L - M ≥ live` now holds BY CONSTRUCTION: retraction is IDENTITY-keyed
    # (`_retract_one_owner_release`), so the marker set can no longer name a
    # different client than the decrement it accounts for, and each marker
    # that is subtracted is exactly one client whose claim the child can never
    # release. A fork landing between `forget_owner`'s retraction and its
    # decrement leaves the count HIGH and no marker — a LEAK, never a dropped
    # live claim.
    stale: set[str] = set()
    for key, clients in list(_owner_releases_in_flight.items()):
        committed = [c for c in clients
                     if _owner_release_is_committed(c)]
        # Leave every flag EXACTLY as inherited: committed clients are already
        # True (and must stay so — the child must not decrement twice), and a
        # still-running release stays False so the child completes it.
        remaining = inherited.get(key, 0) - len(committed)
        if remaining > 0:
            inherited[key] = remaining
        else:
            stale.add(key)
            inherited.pop(key, None)
    # The child has no release of its OWN in flight — the parent's call stacks
    # were not cloned. Drop the inherited markers.
    _owner_releases_in_flight.clear()
    # The child's live-claim map must be the CORRECTED map, not the raw
    # inherited one: `forget_owner` reads it to decide the last claim.
    _owner_refcounts.clear()
    _owner_refcounts.update(inherited)
    # #3630 F2: a pending (unwritten) record for a socket this child no longer
    # claims is meaningless — drop it so a later construction starts clean.
    for _pending_key in [k for k in _owner_record_pending if k not in inherited]:
        _owner_record_pending.discard(_pending_key)
    # #4879: a forked child inherits no THREADS, so no in-flight replay claim
    # can belong to it. `_in_flight_replays` is copied into the child by the
    # fork, but the thread that registered a claim (one still inside
    # `RedisMixin.__init__`) does not exist here — nothing can ever release it,
    # so `cotenant_holds_server` would read "co-tenant" forever and the socket
    # would never be torn down (a leaked server + socket dir, the failure mode
    # #4879 exists to prevent). Drop the inherited claims (the inherited
    # refcounts above are deliberately KEPT, #3630 — claims and counts differ).
    _in_flight_replays.clear()
    # #4926: `_inflight_claim_lock` must NOT be inherited. This hook runs in
    # the CHILD; if another thread held the lock at fork time, the child's
    # copy is locked with no thread alive to release it, and the child's next
    # construction would deadlock. The child has no construction in flight
    # (the claims above are cleared), so a fresh lock is the correct state.
    global _inflight_claim_lock
    _inflight_claim_lock = threading.Lock()
    # #4921: the construction lock is the same hazard, on the third registry. A
    # child that inherited `_CONSTRUCT_LOCKS_GUARD` held deadlocks on EVERY
    # construction, not just one key; one that inherited an entry at
    # `depth >= 1` deadlocks on that key, and — because the inherited fds refer
    # to the PARENT's open file descriptions — it is not actually holding the
    # lock it believes it holds. Drop the inherited state: closing our inherited
    # fds does NOT release the parent's flock (the parent still has that
    # description open), and the child starts clean.
    global _CONSTRUCT_LOCKS, _CONSTRUCT_LOCKS_GUARD
    for _inherited in _CONSTRUCT_LOCKS.values():
        if _inherited.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(_inherited.fd)
    _CONSTRUCT_LOCKS = {}
    _CONSTRUCT_LOCKS_GUARD = threading.Lock()
    # #3055 (fresh-context review F3): the signal-deferral state is the same
    # hazard, on a fourth registry — and it is the WIDEST of them, because the
    # window it describes spans a whole construction (seconds), not a
    # microsecond critical section. Three separate failures, all reachable from
    # a fork taken by ANOTHER thread while any construction is in flight:
    #   1. an inherited `_defer_depth >= 1` can never return to 0 in this child
    #      (the thread that opened the window does not exist here), so the
    #      child's first terminating signal — parked inside the inherited
    #      window's apparent bound — would never be re-delivered: a stop
    #      silently swallowed, the fail-open class #4879 fixed for
    #      `_in_flight_replays` and #4926 for the claim lock;
    #   2. an inherited `_teardown_in_progress == True` makes the child's FIRST
    #      signal an `os._exit` with no `close_embedded_clients()` — an
    #      untorn-down orphan;
    #   3. an inherited `_defer_lock` held by a thread that is not here
    #      deadlocks the child's next construction.
    # The child has no window open and no teardown running, so the correct
    # state is the pristine one, exactly as the two locks above are reset.
    global _defer_lock, _defer_depth, _defer_started_at, _deferred_signum
    global _teardown_in_progress, _defer_watchdog
    _defer_lock = threading.Lock()
    _defer_depth = 0
    _defer_started_at = None
    _deferred_signum = None
    _teardown_in_progress = False
    # The parent's watchdog thread is not inherited either: the child re-arms
    # its own on its first window (a stale binding would just be a dead thread
    # object, but clearing it keeps the state honest and testable).
    _defer_watchdog = None
    # #4926: the ON-DISK claim is deliberately NOT retracted here. Its
    # filename names the PARENT's pid, and a claim is retracted only by the
    # construction that published it — a forked child unlinking it would drop
    # a LIVE parent construction's cross-process signal. The child's own
    # constructions publish their own (child-pid) claims, and a claim whose
    # pid is provably dead is ignored by `_inflight_claim_holds` anyway.
    # #4577: the child inherits the parent's lock fds, which refer to the
    # SAME open file descriptions. Those must not stay in the child's map:
    # `flock(LOCK_UN)` on a duplicate releases the lock for the PARENT too
    # (a lock belongs to the open file description, not the fd), so a child
    # `forget_owner` could unlock a still-live parent's server — the exact
    # #1557 fail-open this lock exists to prevent. Re-acquire a fresh
    # description for every inherited socket FIRST (a second SHARED lock is
    # compatible, so it succeeds while the inherited one is still held),
    # then close the inherited fds — which never leaves a free-lock window
    # for a concurrent reaper.
    inherited_locks = dict(_owner_lock_fds)
    _owner_lock_fds.clear()
    # For the union of counted sockets and held locks: write THIS child's own
    # record and re-acquire a fresh descriptor. A held fd whose refcount entry
    # was somehow missing must still get a fresh descriptor, or the child would
    # drop a lock it inherited without replacing it.
    for sock in dict.fromkeys([*inherited, *inherited_locks]):
        key = os.path.abspath(sock)
        # #3630 F1: a socket whose inherited count was reduced to ZERO by an
        # in-flight release has no live client in this child. It must not be
        # recorded as an owner and must not keep a lock — the record (and the
        # held lock, #4577's primary liveness signal) would otherwise keep
        # naming a live owner and the dead child's server would never be
        # reaped.
        live = inherited.get(key, 0) > 0
        if live:
            # #3630: write the child's own record WITHOUT a count (the
            # inherited refcount above is kept). A write failure is the
            # fail-OPEN state #3599 exists to prevent — a live owner invisible
            # to the reaper — so it fails LOUDLY, and it is RETRYABLE (#3630
            # F2): the ledger below makes the next `record_owner` claim retry
            # the write, so a transient failure heals instead of leaving the
            # child unrecorded for the rest of its life.
            try:
                if not _write_owner_record_file_tracked(sock):
                    logger.error(
                        "#3630: forked child %s could NOT write its owner "
                        "record for the inherited socket %s (inherited client "
                        "count=%s) — until a later record_owner claim retries "
                        "the write this live owner is invisible to the reaper "
                        "and its server can be read as orphaned; NOT silently "
                        "ignored",
                        os.getpid(), key, inherited.get(key))
            except Exception:
                logger.error(
                    "#3630: forked child %s raised while adopting the inherited "
                    "owner record for %s — the child is a live owner with no "
                    "record (fail-open); re-check the socket dir",
                    os.getpid(), key)
        if key in stale:
            continue  # no live client here: do not re-acquire its lock
        if key not in _owner_lock_fds:
            with contextlib.suppress(Exception):
                fd = _acquire_owner_lock(sock)
                if fd is not None:
                    _owner_lock_fds[key] = fd
    for fd in inherited_locks.values():
        with contextlib.suppress(OSError):
            os.close(fd)


if hasattr(os, "register_at_fork"):  # POSIX; absent on Windows
    os.register_at_fork(after_in_child=_adopt_owner_records_after_fork)


def owner_socket_of(client) -> str | None:
    """Socket path of the redislite server a client owns, or None.

    Accepts EITHER shape so record/forget stay symmetric: the guarded
    ``tortoise.FalkorDB`` wrapper (whose redislite server lives on the INNER
    client at ``.client``) and a raw redislite client (which owns
    ``socket_file`` directly). Host/port (server-mode) constructions have no
    ``socket_file`` and correctly yield None — there is no child to reap.

    #4487 review: the client's OWN ``.socket_file`` is read FIRST. An embedded
    redislite ``Redis`` exposes ``.client`` as a BOUND METHOD (its
    self-constructing clone helper), so the old
    ``getattr(client, "client", None) or client`` resolved a raw client's
    inner to that method, found no ``socket_file`` there, and returned None —
    silently breaking every RELEASE fallback for raw clients (the record the
    #4487 patch writes was then never released). A callable ``.client`` is
    never an inner client.
    """
    sock = getattr(client, "socket_file", None)
    if isinstance(sock, str) and sock:
        return sock
    inner = getattr(client, "client", None)
    if inner is None or callable(inner):
        return None
    sock = getattr(inner, "socket_file", None)
    return sock if isinstance(sock, str) and sock else None


#: `record_owner`'s tri-state answer (#4944). The in-flight hand-off must
#: tell "this call JOINED a record this process already holds" (this client
#: IS counted, so the last-client decision sees it) apart from "this call
#: wrote NOTHING and counted nothing" (the client is live but UNRECORDED). A
#: bool cannot, and the hand-off used to infer it from a refcount DELTA
#: (`_owner_refcounts[key] > before`) whose two reads are not atomic — a
#: same-process, same-socket concurrent construction whose increment landed
#: between them made a FAILED write look recorded, releasing the in-flight
#: claim for a live, unrecorded client (#4944, measured).
#:
#: `True`/`False`/`None` keep every existing caller correct: only the FAILURE
#: arm moved, from `False` to `None` (both falsy, so `if record_owner(...)` is
#: unchanged, and `False` still means exactly what it did — "a claim already
#: existed and was re-used").
OWNER_RECORD_CREATED = True
OWNER_RECORD_JOINED = False
OWNER_RECORD_FAILED = None


def record_owner(socket_file: str | None) -> bool | None:
    """Record THIS process as a live owner of the server at ``socket_file``.

    Called from the guarded ``tortoise.FalkorDB`` constructor (the single
    embedded choke-point). Reference-counted PER PROCESS: several clients
    in one process share one record, so closing the first of two clients on
    a shared server must not drop the record that still protects the
    second (that would let the reaper kill a live co-tenant's server).

    TRI-STATE answer (#4944) — never infer it from a counter delta:

      * ``OWNER_RECORD_CREATED`` (True)  — this call wrote the record;
      * ``OWNER_RECORD_JOINED``  (False) — this call incremented a record
        this process already held, so the client IS recorded;
      * ``OWNER_RECORD_FAILED``  (None)  — nothing was written and the count
        was left untouched: the client is live but UNRECORDED.

    Never raises — an unwritable socket dir simply leaves the server
    uninstrumented, and the reaper falls back to its global gate (fail
    closed).
    """
    if not socket_file:
        return OWNER_RECORD_FAILED
    key = os.path.abspath(socket_file)
    if _owner_refcounts.get(key, 0) > 0:
        _owner_refcounts[key] += 1  # this process already owns the record
        # #3630 F2: a claim can be held while THIS process's record file is
        # MISSING — the at-fork adoption's write failed, or a first
        # construction hit an unwritable owner dir. Short-circuiting on the
        # count alone would never retry, so a transient failure would leave
        # this live owner invisible to the reaper forever. Retry only while
        # the ledger says a write is missing, so the common path stays a pure
        # dict update. The return value is unchanged (this claim did not
        # CREATE the record), and the write is never-raise.
        if key in _owner_record_pending:
            with contextlib.suppress(Exception):
                _write_owner_record_file_tracked(socket_file)
        # The increment above DID count this client (whether or not the
        # pending retry landed) — the COUNTED answer, never the failure one.
        return OWNER_RECORD_JOINED
    # #4487: this process's own start time is invariant — resolved once in
    # `_owner_record_stamp` (see `_own_start_time`), not a `ps` fork on every
    # construction. #3630: the record write is split out so the at-fork
    # adoption can reuse it without moving the refcount.
    if not _write_owner_record_file_tracked(socket_file):
        # Nothing written, count untouched — the ONLY arm the hand-off must
        # read as "unrecorded" (#4944).
        return OWNER_RECORD_FAILED
    _owner_refcounts[key] = _owner_refcounts.get(key, 0) + 1
    # #4577: hold the shared liveness lock alongside the record file. The
    # `key not in` guard keeps the fd map consistent with the refcount map —
    # re-acquiring when a descriptor is already held would overwrite (and
    # leak) it. A None fd is "no lock": the records stay the fallback.
    if key not in _owner_lock_fds:
        fd = _acquire_owner_lock(socket_file)
        if fd is not None:
            _owner_lock_fds[key] = fd
    return OWNER_RECORD_CREATED


def forget_owner(socket_file: str | None, client=None) -> bool:
    """Release one client's claim on this process's owner record.

    Idempotent per client at the CALLER (the guarded wrapper's
    ``_t_release_owner``); here it decrements the per-process refcount and
    removes the record only when the LAST client on that server releases
    it. A shared server keeps the records of its other owner PROCESSES, so
    forgetting one never orphans it.

    ``client`` is the guarded wrapper whose claim this call releases, when
    there is one. It is passed through so the in-flight release marker is
    retracted BY IDENTITY (#3630); a raw redislite client (or any other
    identity-less caller) never published a marker and passes nothing, so it
    consumes none.
    """
    if not socket_file:
        return False
    key = os.path.abspath(socket_file)
    # #3630: consume THIS client's in-flight release marker BEFORE the count
    # moves. Each `forget_owner` retracts exactly one claim, so the marker
    # ledger stays in lockstep with the pending decrements, and the at-fork
    # subtraction reads the same clients the parent is about to drop. This is
    # IDENTITY-keyed: the pre-fix positional pop could consume a DIFFERENT
    # client's marker and leave this client's stale, which is what let the
    # at-fork correction drop a live client's claim (#3630 P1). Consuming it
    # HERE (not after the decrement) keeps the only residual fork window on
    # the SAFE side: a `fork()` landing in the few bytecodes between this
    # retraction and the decrement leaves the child counting a client that
    # will never be released there — a LEAK, never a claim dropped while a
    # client is live (the kill polarity).
    _retract_one_owner_release(key, client)
    held = _owner_refcounts.get(key, 0)
    if held > 1:
        _owner_refcounts[key] = held - 1
        return False  # another client in this process still owns it
    _owner_refcounts.pop(key, None)
    _owner_record_pending.discard(key)
    # #4577: the LAST client in this process drops this process's shared
    # lock — the kernel-visible signal that this owner is gone. Released
    # here (after the count, before the record unlink) so the migration of
    # the two signals always overlaps; either order is safe because a free
    # lock only ever falls back to the records.
    _release_owner_lock(key)
    d = owner_record_dir(socket_file)
    try:
        names = os.listdir(d)
    except OSError:
        return False
    prefix = f"{os.getpid()}-"
    removed = False
    for n in names:
        if not n.startswith(prefix):
            continue  # '123-' never matches '1234-...' — the dash is the guard
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(d, n))
            removed = True
    # server-scoped dir: drop it once the last owner is gone (another
    # owner's records may remain, so a failure here is expected).
    with contextlib.suppress(OSError):
        os.rmdir(d)
    return removed


# ── #4487: instrument EVERY redislite construction, not just the guarded one ─
#
# `record_owner` is called from the guarded `tortoise.FalkorDB` constructor
# (tortoise/__init__.py), so a spawn that goes through that choke-point is
# instrumented. But a RAW `redislite.falkordb_client.FalkorDB(...)` or
# `redislite.client.Redis(...)` bypasses the guard entirely and writes NO
# owner record. Measured 2026-09-21 on this host: an active lane's raw
# reproduction script left a live, detached redis-server with no
# `.tortoise-owners` dir — exactly the class the reaper cannot confirm under
# `--only-safe` while any suite is live (#4487).
#
# Patch redislite's OWN constructor seam — `RedisMixin.__init__`, the base of
# both `Redis` and `FalkorDB` — so EVERY construction in a process that
# imports tortoise records an owner, including raw ones. This mirrors the
# existing #3653 `_cleanup` patch above: installed once at import, additive,
# and it leaves a process that never imports tortoise untouched (the
# documented "non-tortoise users unaffected" boundary is preserved — the
# patch is a property of importing tortoise, not of importing redislite).
#
# The guarded constructor's own `record_owner` call is REMOVED in the same
# change: `record_owner` is refcounted per (process, socket path), so two
# writers for one client would make close() release only one claim and leave
# the record (with a LIVE pid) pinning the server forever — a fail-closed
# leak the reaper could never clear. ONE writer only.
_ORIGINAL_REDISLITE_INIT = None


# ── #4879: a construction that is MID-REPLAY is already a co-tenant ───────
#
# `cotenant_holds_server` is the last-client test every teardown seam
# consults, and its in-process branch reads `_owner_refcounts` — which the
# `_init` patch below only increments AFTER `original(...)` returns. A
# construction that is still INSIDE `original(...)` has therefore already
# read the registry and adopted its socket while remaining invisible to that
# test. In that window a GC pass that collects an earlier client reads "one
# claim" as "last client", runs redislite's destructive `_cleanup` (SHUTDOWN
# + rmtree), and unlinks the socket the in-flight construction is about to
# ping — the deterministic `Error 2 connecting to .../redis.socket. No such
# file or directory` of
# `tests/test_pack_state.py::TestBackfillScript::test_apply_writes_to_introspection_read_target`.
#
# Close the ORDERING hole by registering the claim BEFORE `original(...)`:
# the socket a construction is about to replay is already on disk, in the
# same `<dbdir>/<dbfilename>.settings` registry redislite is about to load,
# so it is resolvable without redislite having run. The claim is held for the
# whole construction and released in a `finally`, so an aborted construction
# releases it and the hand-off to `record_owner` is seamless (one claim is
# live at every instant).
#
# Deliberately kept SEPARATE from `_owner_refcounts`: that map is
# reference-counted per process and decremented by `forget_owner` at every
# close seam, so pre-claiming in it would have to be reconciled against the
# post-`original` record on every path — and a double-count there means the
# record is never dropped and the shared server is NEVER torn down. A
# distinct in-flight counter has no reconciliation: it is registered and
# released exactly once, around the one call it describes.
#
# #4926: this map is process-local, so a peer PROCESS mid-attach is invisible
# to it; `_publish_inflight_claim` mirrors each entry on disk (in the owner
# record store) for exactly the same lifetime, which is what
# `cotenant_holds_server`'s cross-process branch reads.
_in_flight_replays: dict[str, int] = {}


def _replay_socket_for_init(args, kwargs) -> str | None:
    """The socket a pending `RedisMixin.__init__` will REPLAY, or None (#4879).

    Mirrors redislite's own registry-path derivation (client.py:415-447) and
    returns `settings['unixsocket']` only for the shape that actually takes
    the registry-load branch (client.py:449 — `_is_redis_running()` and no
    `socket_file`). Anything else yields None: a `host`/`port` construction
    has no embedded child, an explicit `unix_socket_path` makes
    `not self.socket_file` False, and a missing/unparseable registry has no
    socket to replay.

    Never raises — the patch must never break construction. (The docstring
    said so before the code did: a `bytes` `dbfilename` reaches redislite's
    own `os.path.join(str, bytes)` TypeError, client.py:432; that path is
    caught below and yields None, which is the right answer because redislite
    aborts that construction too — there is no replay to claim.)
    """
    if "host" in kwargs or "port" in kwargs:
        return None
    if kwargs.get("unix_socket_path"):
        return None  # client.py:449 requires `not self.socket_file`
    db_filename = _requested_db_filename(args, kwargs)
    if not db_filename:
        return None
    try:
        registry = repr(os.path.join(
            os.path.dirname(db_filename),
            os.path.basename(db_filename) + ".settings")).strip("'")
    except TypeError:
        # A `bytes` filename: redislite's own `os.path.join(str, bytes)`
        # (client.py:432) raises and aborts construction, so there is no
        # replay to claim.
        return None
    settings = _registry_settings(registry)
    if settings is None:
        return None
    sock = settings.get("unixsocket")
    return sock if isinstance(sock, str) and sock else None


def _inflight_replay_holds(key: str) -> bool:
    """True when a construction in THIS process is mid-replay on `key` (#4879).

    Fail CLOSED on any doubt, exactly like the refcount branch beside it in
    `cotenant_holds_server`: the cost is a socket dir left for the reaper, the
    cost of failing open is the #3653 data loss.
    """
    try:
        return _in_flight_replays.get(key, 0) > 0
    except Exception:
        return True


# ── #4926: the mid-construction claim must be visible CROSS-PROCESS ───────
#
# `_in_flight_replays` above is process-local memory, so it closes the
# ordering hole only for co-tenants of the SAME process. The last-client
# decision's cross-process evidence is `embedded_reaper._owner_records`,
# which counts only owners that have FINISHED constructing (`record_owner`
# runs after `original(...)` returns). A peer process that has adopted this
# socket from the registry and is blocked before its first ping therefore
# holds neither an owner record nor a connection: `_owner_records` reads
# `live_owners == 1` and a raw `CLIENT LIST` sees only the probe, so the
# guard reads "last client" and SHUTDOWNs + rmtrees the server the peer is
# about to ping. (Consolidation parent: #5043.)
#
# Publish the SAME claim on disk for the SAME lifetime as the in-memory one,
# in the store the cross-process reader already owns
# (`<socket dir>/.tortoise-owners`). The filename carries `record_owner`'s
# `<pid>-<start>` stamp plus a digest of the socket path — one file per
# (process, socket) — behind a prefix that makes BOTH reaper parsers
# (`_owner_records` and `_owner_record_dir_present`, hence
# `_has_ownership_claim` and the `unattributed` flag) IGNORE it. A
# construction claim is not an owner record: it must never move the reaper's
# `total`/`live` arithmetic.
#
# Direction of failure. Where a claim is READ, every ambiguity counts LIVE (a
# holder whose pid cannot be probed, or whose recorded start cannot be
# verified, holds the server) — a claim can only ever HOLD a server, never
# authorize a kill. A claim that cannot be WRITTEN is the opposite: a missing
# cross-process signal, i.e. a fail-OPEN gap for the cross-process reader.
# `_publish_inflight_claim` therefore swallows its own I/O failure (it must
# never break a construction) and retries the one race that can lose a claim
# outright (a peer's `rmdir` between our `makedirs` and our `open`). The gap
# is NOT bounded by the `_owner_records` branch: that branch fails CLOSED only
# when the record dir is missing or holds no parseable record — a NORMAL
# instrumented server's dir holds the holder's record, so a publish failure
# (ENOSPC/EMFILE/EACCES on a zero-byte create) leaves the cross-process
# reader seeing `live_owners == 1` and re-opens the #4926 window for THAT
# construction. The in-memory claim still protects same-process co-tenants;
# the cross-process gap is bounded only by the rarity of that create failing
# while the socket dir's owner-record store is readable.
#
# Residuals, named rather than implied: the publish/retract decisions and
# the dictionary they are derived from are taken under
# `_inflight_claim_lock`, so two constructions in THIS process cannot lose
# each other's claim.
#
# #4944 — CLOSED for this claim's sake. The hand-off no longer infers "this
# client is recorded" from a refcount DELTA (`_owner_refcounts[key] >
# before`); it reads `record_owner`'s tri-state answer directly, so a
# same-process, same-socket increment landing inside the window can no longer
# make a FAILED write look recorded and retract this claim with it. The
# measured interleaving is `fail_with_concurrent_increment`, pinned by
# `test_owner_handoff_counter_move_cannot_mask_a_failed_write`. A publisher
# SIGKILLed between publish and retract leaves
# a file whose pid is provably dead: `_inflight_claim_holds` ignores it and no
# reader's verdict changes (a claim-only dir reads as "no owner evidence"
# exactly as a missing one); the file is reclaimed with the socket dir.

#: Serialises the `_in_flight_replays` read-modify-write together with the
#: on-disk publish/retract it gates, so the in-memory and on-disk halves of a
#: claim cannot disagree under concurrent same-process constructions (#4926).
_inflight_claim_lock = threading.Lock()


def _inflight_claim_digest(socket_key: str) -> str:
    """Short, stable digest binding a claim file to ONE socket (#4926).

    redislite's socket dir is normally per-server, but an explicit
    `unix_socket_path` can place two sockets in one directory, and the owner
    records already share that directory. Without the digest a claim for one
    socket would hold — and a retraction for one would remove — the other's;
    the scoping declares one claim per (process, socket). `abspath`, NOT
    `realpath`: `cotenant_holds_server` calls this on every close, and #4214
    measures that a per-client `realpath` walk of the temp root hangs
    `Py_FinalizeEx` (pinned by
    `test_embedded_lifecycle_fast_close.py::test_interpreter_exits_after_a_slow_temp_root_stat`).
    `owner_record_dir` normalises its directory with `abspath` too, so the
    digest's spelling class matches the record dir it names.
    """
    return hashlib.sha1(os.path.abspath(socket_key).encode()).hexdigest()[:12]


def _inflight_claim_path(socket_key: str) -> str:
    """Path of THIS process's mid-construction claim for ``socket_key``."""
    stamp = _own_start_time()
    suffix = "unknown" if stamp is None else str(int(stamp))
    return os.path.join(
        owner_record_dir(socket_key),
        f"{OWNER_INFLIGHT_PREFIX}{os.getpid()}-{suffix}"
        f"-{_inflight_claim_digest(socket_key)}",
    )


def _publish_inflight_claim(socket_key: str) -> None:
    """Create this process's on-disk mid-construction claim (#4926).

    Called (under `_inflight_claim_lock`) on the in-memory claim's 0 -> 1
    transition, BEFORE ``original(...)`` can block inside the replay, so
    another process's last-client decision sees the construction while it
    attaches. Never raises: a claim we cannot publish is a missing
    cross-process signal — the module note above states the residual, and the
    in-memory claim still protects same-process co-tenants — so it must never
    break a client construction. `ENOENT` from the `open` is retried ONCE — it is the one
    race that can lose a claim outright, a peer's `_retract`/`forget_owner`
    `rmdir` landing between our `makedirs` and our `open`.
    """
    path = _inflight_claim_path(socket_key)
    for attempt in range(2):
        try:
            os.makedirs(owner_record_dir(socket_key), exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            return
        except FileExistsError:
            return  # a claim this process left behind (a failed retract)
        except FileNotFoundError:
            if attempt == 0:
                continue  # the dir was reclaimed under us — recreate once
            return
        except Exception:
            return


def _retract_inflight_claim(socket_key: str) -> None:
    """Remove THIS process's on-disk claim for ``socket_key`` (#4926).

    Called (under `_inflight_claim_lock`) on the in-memory claim's 1 -> 0
    transition. On the success path the owner record was written by the
    caller's `try` BEFORE this `finally` runs, so the retraction can only
    remove the claim once the record is there to replace it.

    Only this process's own file for THIS socket is unlinked (pid prefix AND
    socket digest), so a peer's claim — including a forked child's inherited
    copy, which names the parent — is never touched. The directory is then
    best-effort reclaimed as hygiene; that is NOT what protects the verdict:
    a missing dir, an empty dir and a claim-only dir all read as "no owner
    evidence" to every reader. Never raises.
    """
    try:
        d = owner_record_dir(socket_key)
        prefix = f"{OWNER_INFLIGHT_PREFIX}{os.getpid()}-"
        suffix = f"-{_inflight_claim_digest(socket_key)}"
        for n in os.listdir(d):
            if n.startswith(prefix) and n.endswith(suffix):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(d, n))
        with contextlib.suppress(OSError):
            os.rmdir(d)
    except Exception:
        pass


def _inflight_claim_holds(socket_key: str) -> bool:
    """True when a live process is mid-construction on ``socket_key`` (#4926).

    The cross-process companion of `_inflight_replay_holds`, read by
    `cotenant_holds_server`. Scans the server's owner-record dir for claim
    files FOR THIS SOCKET (`_inflight_claim_digest`) and counts one LIVE
    holder. A claim whose pid is provably dead is a construction that died
    before it attached: it has no live co-tenant, so it must not hold the
    server — holding it would pin the server and its socket dir forever, the
    #3599 failure the pid-liveness rule exists to prevent. A live pid whose
    recorded start cannot be verified counts LIVE (fail closed), decided with
    the same explicit cases `embedded_reaper` `_owner_records` uses: pid dead
    -> not a holder; start unreadable -> LIVE; start matches -> LIVE; start
    differs (recycled pid) -> not a holder.

    An unreadable/missing dir yields False, deliberately: the caller's
    `_owner_records` branch already fails closed on a missing record dir, so a
    second fail-closed here would only add a failure mode. Never raises — the
    caller still wraps it, because a future edit here must not be able to
    break the guard family's never-raise contract.
    """
    try:
        names = os.listdir(owner_record_dir(socket_key))
    except OSError:
        return False
    suffix = f"-{_inflight_claim_digest(socket_key)}"
    from tortoise.embedded_reaper import (
        _owner_pid_alive,
        _process_start_time,
    )
    for n in names:
        if not n.startswith(OWNER_INFLIGHT_PREFIX) or not n.endswith(suffix):
            continue
        body = n[len(OWNER_INFLIGHT_PREFIX):-len(suffix)]
        pid_s, _, start_s = body.partition("-")
        try:
            pid = int(pid_s)
        except ValueError:
            continue  # foreign file: the prefix is ours, the body is not
        if pid <= 0:
            continue
        try:
            if not _owner_pid_alive(pid):
                continue
        except Exception:
            return True  # cannot reason about the holder -> fail closed
        start: float | None = None
        if start_s and start_s != "unknown":
            try:
                start = float(start_s)
            except ValueError:
                start = None
            else:
                if not math.isfinite(start):
                    start = None
        if start is None:
            return True  # unverifiable identity -> LIVE (fail closed)
        try:
            current = _process_start_time(pid)
        except Exception:
            return True
        if current is None or abs(current - start) < 2.0:
            return True  # unreadable start -> fail closed; match -> LIVE
        # start differs -> the pid was recycled: this claim's construction is
        # provably gone, so it does not hold the server.
    return False


def _install_owner_record_patch() -> None:
    """#4487: record an owner for every redislite construction (once).

    Wraps `RedisMixin.__init__` so that a client constructed by ANY caller —
    guarded or raw — records this process as an owner of the server it just
    started. Runs AFTER the original init (redislite sets `socket_file`
    inside it); a construction that aborts mid-init leaves no owner RECORD,
    matching the guard's previous behaviour. The #4879 in-flight claim that
    spans the call is released in the same `finally` on the abort and on a
    successful hand-off; if the HAND-OFF itself raises it is deliberately KEPT
    (fail CLOSED — the client is alive but unrecorded), and so is a hand-off
    that answers `OWNER_RECORD_FAILED` (#4944). Never raises — a
    `record_owner` I/O failure must never break client construction.
    """
    global _ORIGINAL_REDISLITE_INIT
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to patch
        return
    if getattr(RedisMixin, "_tortoise_owner_record_patch", False):
        return
    original = RedisMixin.__init__
    _ORIGINAL_REDISLITE_INIT = original

    def _init(self, *args, **kwargs):
        # #4879: claim the socket this construction is about to REPLAY before
        # `original` can block inside the replay (and before any GC pass can
        # collect an earlier client and read this construction as absent) —
        # see `_in_flight_replays`. Held across the whole construction and
        # handed off to the owner RECORD written below, with no instant in
        # which neither claim is live.
        #
        # The claim's lifetime is explicit so the invariant is readable. A
        # claim is RELEASED only when the construction left no live claim
        # behind: it either aborted inside `original(...)` (`release_claim`
        # stays True), or the owner record was written successfully. A
        # HAND-OFF that did not record the client — `record_owner` answered
        # `OWNER_RECORD_FAILED` (#4944) OR raised — is deliberately
        # NOT released: the client is alive but UNRECORDED, so dropping the
        # claim would make the last-client decision blind to a live client
        # (the #3653 failure this guard exists to stop), while a claim left
        # behind only costs a socket dir left for the reaper (the guard's
        # documented cheaper error). The increment is OUTSIDE the `try`, so
        # the counter can never underflow: the release below runs only under
        # `claimed`.
        try:
            pending = _replay_socket_for_init(args, kwargs)
        except Exception:
            pending = None
        inflight_key = os.path.abspath(pending) if pending else None
        claimed = inflight_key is not None
        if claimed:
            # #4926 review: warm the per-process start-time cache OUTSIDE the
            # lock. The first `_own_start_time()` shells `ps` (bounded by
            # `_process_start_time`'s 2 s timeout), and holding this
            # process-global lock across a subprocess would stall every other
            # in-process construction — unrelated sockets included.
            _own_start_time()
            # #4926: the read-modify-write and the on-disk publish it gates
            # are ONE atomic step, so two constructions in this process cannot
            # lose each other's claim (the disk half must not disagree with
            # the map).
            with _inflight_claim_lock:
                before_count = _in_flight_replays.get(inflight_key, 0)
                _in_flight_replays[inflight_key] = before_count + 1
                if before_count == 0:
                    # #4926: publish the SAME claim cross-process, in the
                    # owner-record store the last-client decision already
                    # reads, so a peer PROCESS cannot tear the server down
                    # while this construction is still attaching. Lifetime is
                    # identical to the in-memory claim's: released with it
                    # below, and deliberately KEPT with it on a failed owner
                    # hand-off.
                    _publish_inflight_claim(inflight_key)
            # F2: the dead-socket guard's #4879 gate line is gated on THIS
            # claim being live, so it can never fire on a close-path call
            # whose `socket_file` merely happens to be empty. Stash the key
            # on the object the guard will see (the same `self`).
            self._tortoise_inflight_replay_key = inflight_key
        release_claim = True
        try:
            original(self, *args, **kwargs)
            # `record_owner` / `owner_socket_of` are defined above and resolved
            # at call time; the guard keeps construction unconditional.
            #
            # Resolve the socket from the object we are patching FIRST: this
            # seam fires on the object that OWNS the server (redislite's `Redis`,
            # including the inner client a `FalkorDB` wrapper builds), whose own
            # `.socket_file` is authoritative. `owner_socket_of` is the fallback
            # for any wrapper shape — it is NOT the primary read here because an
            # inner embedded `Redis` carries its own `.client` attribute, and
            # `owner_socket_of`'s `getattr(client, 'client', ...)` would then
            # follow that to a client with no `socket_file` and wrongly report
            # None (measured: the first cut of this patch wrote no record).
            try:
                sock = getattr(self, "socket_file", None)
                if not (isinstance(sock, str) and sock):
                    sock = owner_socket_of(self)
                # `record_owner` is documented NEVER-RAISE, so its RETURN
                # VALUE — not the `except` below — is the real failure
                # signal; the exception branch is a net, not the contract.
                # #4944: READ THE ANSWER FROM THE CALLEE, never from a
                # refcount delta. The old delta (`_owner_refcounts[key] >
                # before`) was not atomic, so a same-process, same-socket
                # concurrent construction whose increment landed between the
                # two reads made a FAILED write look recorded and released
                # this claim for a client that was live and UNRECORDED
                # (measured: `fail_with_concurrent_increment`).
                # `OWNER_RECORD_FAILED` — a falsy socket, or a write that
                # wrote nothing and counted nothing — is live-but-UNRECORDED
                # and must KEEP the claim (fail CLOSED, lifetime note above);
                # BOTH counted arms (created, joined) release it.
                recorded = record_owner(sock) is not OWNER_RECORD_FAILED
                if not recorded:
                    release_claim = False
            except Exception:
                # Fail CLOSED: the client is live but has no owner record, so
                # keep the in-flight claim (the lifetime note above).
                release_claim = False
        finally:
            if claimed and release_claim:
                # #4926: the decrement and the on-disk retract are one atomic
                # step (see the increment above), so a concurrent construction
                # in THIS process on this socket can neither lose the file nor
                # keep a stale one — `_inflight_claim_lock` is a `threading.Lock`,
                # so a PEER process races it exactly as before; what keeps a
                # peer's file safe is the pid-prefix + socket-digest match in
                # `_retract_inflight_claim`. No `except` is needed and none is
                # used: the dict ops
                # cannot raise and `_retract_inflight_claim` is never-raise.
                # An `except` that popped unconditionally HERE would drop a
                # live co-construction's count and unlink its claim OUTSIDE
                # the lock — re-opening the exact window this lock closes.
                with _inflight_claim_lock:
                    remaining = _in_flight_replays.get(inflight_key, 0) - 1
                    if remaining > 0:
                        _in_flight_replays[inflight_key] = remaining
                    else:
                        _in_flight_replays.pop(inflight_key, None)
                        _retract_inflight_claim(inflight_key)

    RedisMixin.__init__ = _init
    RedisMixin._tortoise_owner_record_patch = True


# ── #4879: a DEAD recorded socket must not be replayed ────────────────────
#
# redislite's `RedisMixin._is_redis_running()` (client.py:305-332) answers
# "is a server here?" from THREE checks only: the `<db>.settings` registry
# exists, the recorded `pidfile` exists, and that pid is live. It NEVER
# validates the recorded `unixsocket`, and `_load_setting_registry()`
# (client.py:351-378) then assigns `self.socket_file = settings['unixsocket']`
# UNCONDITIONALLY (client.py:376). So a registry + pidfile that SURVIVE a
# previous construction — with a still-live pid — while the socket FILE is
# gone makes the predicate True: the dead path is replayed, `__init__`
# (client.py:449-450) loads it, `_wait_for_server_start()` pings it, and the
# caller dies with the deterministic main-branch failure
#     redis.exceptions.ConnectionError: Error 2 connecting to
#     /tmp/tmpXXXX/redis.socket. No such file or directory.
# (tests/test_pack_state.py::TestBackfillScript::test_apply_writes_to_introspection_read_target).
#
# WHY "THE RECORDED SOCKET IS GONE" ALONE MUST NOT ANSWER False — the
# #4879-review hole: answering False routes `__init__` into its `else:`
# branch (client.py:454-462), which calls `_create_redis_directory_tree()`
# (client.py:203-216 — a NEW mkdtemp, pidfile, logfile and socket, but the
# SAME dbdir) and then `_start_redis()` (client.py:218-236), whose kwargs
# pass `'dbdir': self.dbdir, 'dbfilename': self.dbfilename`
# (client.py:234-235) straight through. That is THE SAME RDB FILE, and
# nothing in redislite guards "a server is already live on this dbdir". The
# registry file lives at `<dbdir>/<dbfilename>.settings`, so a registry that
# exists belongs to THIS dbdir — and it can be left behind by a server that
# is STILL ALIVE holding that RDB. Answering False there starts a SECOND
# redis-server against the same dbfilename: two writers on one RDB,
# last-writer-wins on SAVE, one server's in-memory writes clobbering the
# other's — a SILENT divergence, strictly worse than the loud
# ConnectionError it removes.
#
# So the repair is ORDERED — prove, stop, drop — and it is the only thing
# this patch does on that state: the recorded pid is proven to be this
# registry's own live server, that server is stopped GRACEFULLY, and only
# then is the stale registry removed so redislite starts clean. That ordering is
# safe against the holder THIS PATCH PROVED — the RDB is released before the
# record is dropped — and nothing wider: there is still no per-<dbdir>/
# <dbfilename> construction lock, so a second construction racing here can also
# start a server over the same RDB (tortoise#4921). Both provenance legs
# exist because the recorded pid may be a recycled number pointing at an
# unrelated process — and signalling THAT, or starting a second server while
# the real holder lives, are the two ways this predicate can do harm.
_ORIGINAL_REDISLITE_IS_RUNNING = None

#: Bounded graceful-stop budget: SIGTERM, then wait this long before
#: `embedded_reaper._kill` escalates to SIGKILL.
_STALE_HOLDER_SIGTERM_TIMEOUT = 5.0
#: `_kill` fires its SIGKILL and returns WITHOUT waiting for the death
#: (#1383's primitive is fire-and-forget there), so the exit is awaited here
#: with its own bound before this patch may conclude the pid is gone.
_STALE_HOLDER_DEATH_TIMEOUT = 5.0
#: Start-time slack for the pidfile-mtime provenance leg — the same 2 s
#: tolerance `embedded_reaper._pid_identity_matches` uses.
_STALE_HOLDER_START_SLACK = 2.0


def _registry_settings(registry_path: str | None) -> dict | None:
    """Parse a redislite `.settings` registry; None when unreadable.

    None (not {}) for every failure — a missing file, an OSError, unparseable
    JSON, or a JSON value that is not an object — because the caller must be
    able to tell "nothing was proven" from "proven empty". Never raises.
    """
    import json as _json
    if not registry_path:
        return None
    try:
        with open(registry_path) as file_handle:
            settings = _json.load(file_handle)
    except Exception:  # the patch must never raise
        return None
    return settings if isinstance(settings, dict) else None


def _registry_still_records(registry: str | None, pidfile: str,
                            pid: int) -> bool:
    """True when `registry` STILL records the proven `pidfile`/`pid`.

    #4879 review: the repair reads the registry, then spends up to
    `_STALE_HOLDER_SIGTERM_TIMEOUT + _STALE_HOLDER_DEATH_TIMEOUT` (~10 s)
    proving and stopping the holder, and only THEN unlinks it. A concurrent
    construction on the same `<dbdir>/<dbfilename>` can, inside that window,
    stop the same holder and rewrite the registry with a NEW, live
    pidfile/socket; unlinking THAT would destroy the concurrent construction's
    registry and let this one start a second writer over the same RDB — the
    exact divergence this patch exists to prevent. So the registry is re-read
    at the last moment and the unlink proceeds only while it still matches
    what was proven.

    The recorded pid is compared only while the pidfile is still READABLE:
    redis-server unlinks its own pidfile on the graceful SIGTERM shutdown
    `_stop_proven_holder` performs, so an absent pidfile is the expected
    post-stop state, not evidence of a change. A registry that vanished or
    cannot be parsed, a different `pidfile`, or a pidfile rewritten with a
    DIFFERENT pid is a change. Never raises.
    """
    fresh = _registry_settings(registry)
    if fresh is None or fresh.get("pidfile") != pidfile:
        return False
    try:
        with open(pidfile) as file_handle:
            fresh_pid = int(file_handle.read().strip())
    except Exception:  # own graceful stop removed it, or unreadable
        return True
    return fresh_pid == pid


def _proven_stale_holder_pid(settings: dict) -> int | None:
    """The registry's recorded server pid, ONLY when provenance proves it.

    Two independent legs, BOTH required — either alone can name an innocent
    process, and the caller SIGTERMs whatever this returns:

    1. **Start time.** The registry records no start time, so the derivable
       anchor is the pidfile's own mtime: redis-server writes that file at
       startup, so a live pid whose process STARTED after it was written
       cannot be the process that wrote it — the number was recycled (the
       #1642 FIX 5 pid-reuse class). Reuses `embedded_reaper.
       _process_start_time` (embedded_reaper.py:663, via `_parse_lstart`
       :638) — the repo's existing portable start-time helper — with the same
       2 s tolerance `_pid_identity_matches` (:711) uses. A start time we
       cannot derive fails closed.

    2. **argv binding.** The live process must be a redis-server
       (`_pid_is_redis`, embedded_reaper.py:688) whose own argv — or the
       config file that argv names — names the RECORDED SOCKET's directory,
       via `_pid_cmdline_names_dir` (embedded_reaper.py:298), the unforgeable
       provenance binding #4136 built for exactly this socket-less kill arm.
       NOTE the directory compared is the recorded socket's, NOT
       `settings['dbdir']`: redislite starts the server as
       `redis-server unixsocket:<socket_dir>/redis.socket` (or
       `<socket_dir>/redis.config`), so the argv carries the SOCKET tempdir
       and never the RDB dir — `_pid_cmdline_names_dir(pid, dbdir)` is False
       for every genuine server (verified against a live one). The recorded
       socket is the tighter binding in any case: the registry records that
       exact socket, so it ties the process to THIS registry.
       `_pid_cmdline_names_dir` never resolves its own dbdir argument (by
       design, #4136), so the recorded side is canonicalised here first.

    Returns None — never raises — whenever either leg is unproven or anything
    is unreadable; the caller must then refuse to signal.
    """
    from tortoise.embedded_reaper import (
        _pid_alive,
        _pid_cmdline_names_dir,
        _pid_is_redis,
        _process_start_time,
    )
    pidfile = settings.get("pidfile")
    recorded_socket = settings.get("unixsocket")
    if not pidfile or not recorded_socket:
        return None
    try:
        with open(pidfile) as file_handle:
            pid = int(file_handle.read().strip())
        pidfile_written = os.path.getmtime(pidfile)
        socket_dir = os.path.dirname(os.path.realpath(recorded_socket))
    except Exception:  # unreadable/unparseable evidence
        return None
    if pid <= 0 or not _pid_alive(pid) or not _pid_is_redis(pid):
        return None
    started = _process_start_time(pid)
    if started is None or started > pidfile_written + _STALE_HOLDER_START_SLACK:
        return None  # recycled pid (or undeterminable start) — not ours
    if not socket_dir or not _pid_cmdline_names_dir(pid, socket_dir):
        return None  # a live redis-server, but not THIS registry's
    return pid


def _stop_proven_holder(pid: int) -> bool:
    """Stop a provenance-proven recorded server; True once the pid is gone.

    GRACEFUL by default: `embedded_reaper._kill` (embedded_reaper.py:2257) is
    the repo's one bounded stop primitive — SIGTERM, poll for a bounded
    budget, escalate to SIGKILL only if that budget expires — and it is what
    the reaper uses on every live orphan, so this inherits its semantics
    (including redis's own SIGTERM shutdown, which SAVES when save points are
    configured).

    The SIGKILL escalation is a DELIBERATE choice with a known cost: it
    abandons the server's own save, so whatever it held only in memory since
    its last save point is lost. The alternative — leaving a PROVEN holder of
    this RDB alive — is the two-writer divergence the caller exists to
    prevent, and the process is unreachable by path (its socket is gone), so
    the graceful SHUTDOWN-over-socket path (#1371) is not available here.

    `_kill` does not wait out its own SIGKILL, so the death is awaited here
    under its own bound: reporting a false "still alive" would send the
    caller to the loud-failure branch with the server already dying. Never
    raises.
    """
    from tortoise.embedded_reaper import _kill, _pid_alive
    try:
        _kill(pid, _STALE_HOLDER_SIGTERM_TIMEOUT)
    except Exception:
        return False
    deadline = time.monotonic() + _STALE_HOLDER_DEATH_TIMEOUT
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _install_dead_socket_guard() -> None:
    """#4879: never replay a DEAD recorded socket; repair instead (once).

    Wraps `RedisMixin._is_redis_running` (client.py:305-332) on the same
    patch seam as #4487's `RedisMixin.__init__` wrapper. The ORIGINAL
    predicate stays authoritative for "is there a live server"; this adds the
    socket-file check the original omits AND, for a recorded socket that is
    GONE under a live pid, the ordered repair (prove -> stop -> drop the
    stale registry) that keeps redislite from REPLAYING that dead socket. It is
    safe against the holder THIS REPAIR PROVED, and nothing wider: without a
    per-<dbdir>/<dbfilename> construction lock, a construction racing here can
    also start a server over the same RDB (tortoise#4921). Idempotent, and never
    raises: a patch that broke construction would be worse than the bug.
    """
    global _ORIGINAL_REDISLITE_IS_RUNNING
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to patch
        return
    if getattr(RedisMixin, "_tortoise_dead_socket_guard", False):
        return
    original = RedisMixin._is_redis_running
    _ORIGINAL_REDISLITE_IS_RUNNING = original

    def _is_redis_running(self):
        registry = getattr(self, "settingregistryfile", None)
        if registry and os.path.exists(registry):
            # Shape guard, BEFORE the original: a registry that parses but
            # carries NO `pidfile` can be neither assessed nor REPLAYED —
            # `_load_setting_registry` returns early (client.py:369-374) and
            # leaves `socket_file` at None, which would hand the construction
            # to redis-py's TCP defaults: a SILENT cross-connection to whatever
            # listens on localhost:6379. There is no replay here to repair (and
            # no holder record to protect): start clean. (Not a shape redislite
            # writes; it is the first cut's behaviour for a corrupt/hand-made
            # registry.)
            pre = _registry_settings(registry)
            if pre is not None and not pre.get("pidfile"):
                return False
        # The ORIGINAL is otherwise authoritative and is consulted next: it is
        # the one that reports "there is no registry here at all" (the
        # overwhelmingly common construction, short-circuited at
        # client.py:310/333 before any registry read) and it owns the pid
        # liveness verdict.
        try:
            running = original(self)
        except Exception:
            # The registry exists but the original could not read it as a
            # holder record (client.py:314-315/317/320-322): unparseable
            # (possibly a registry a live server is MID-WRITE — `json.dump` is
            # not atomic), a mangled pid, an unreadable pidfile, or a psutil
            # AccessDenied. Answer True, NEVER False: False would START a
            # server over an RDB whose holder we could not rule out
            # (client.py:454-462), while True lets the replay re-raise the same
            # error (client.py:356/363-366) — the UNPATCHED loud failure, with
            # no server started.
            return True
        if not running:
            return False
        # #4879 gate visibility: once the ORIGINAL says a server is there, the
        # DEAD-SOCKET GUARD's own gates decide whether a REPLAY is allowed or
        # repaired. Every "allow" leaves this function through `_allow_replay`,
        # which emits one DEBUG naming the gate that let the replay through —
        # without it a guard that never fired is indistinguishable from a guard
        # that had nothing to do ("no branch fired" with no way to tell which
        # gate stopped it).
        #
        # DEBUG, not WARNING: as a WARNING this line collided with an
        # UNRELATED test's `caplog` filter (#4954). At the time,
        # `tests/test_metering.py::TestThresholdEvents::test_no_threshold_for_free_tier`
        # filtered every captured record by the bare substring "threshold",
        # and pytest names that test's tmpdir `test_no_threshold_for_free_tie0`,
        # so the registry PATH embedded in this line matched it. (#4957/#4964
        # has since scoped that capture to the `tortoise.metering` logger.)
        # At DEBUG the line is not captured by a WARNING-level `caplog` filter.
        #
        # The DEBUG is gated on THIS construction's claim actually being live
        # in `_in_flight_replays` (the key the `RedisMixin.__init__` patch
        # stashed on `self`), NOT on `socket_file` being empty: redislite nulls
        # `socket_file` in `_cleanup` (client.py:146) BEFORE `pidfile`
        # (client.py:181), so a mid-teardown `_cleanup` -> `_connection_count`
        # -> here also has an empty `socket_file` and used to log a replay it
        # was not part of. Only the construction that registered the claim
        # logs, at most once. `replaying_here` remains the (unchanged) test for
        # whether redislite can take the registry-load branch below.
        replaying_here = not getattr(self, "socket_file", None)
        claim_key = getattr(self, "_tortoise_inflight_replay_key", None)

        def _allow_replay(gate: str, **detail) -> bool:
            if (claim_key
                    and not getattr(self, "_tortoise_replay_logged", False)
                    and _in_flight_replays.get(claim_key, 0) > 0):
                self._tortoise_replay_logged = True
                logger.debug(
                    "#4879: replay allowed for registry %s — gate=%s%s"
                    " (this construction holds the in-flight replay claim)",
                    registry, gate,
                    "".join(f" {k}={v!r}" for k, v in detail.items()))
            return True

        # The original returned True, so the registry exists, parses, carries a
        # pidfile whose file exists, and that pid is live (client.py:313-332).
        settings = _registry_settings(registry)
        if settings is None:
            # vanished/mutated between the two reads -> unproven
            return _allow_replay("registry-vanished")
        recorded_socket = settings.get("unixsocket")
        if not recorded_socket:
            return _allow_replay("no-recorded-socket")
        if os.path.exists(recorded_socket):
            return _allow_replay("recorded-socket-present",
                                 recorded_socket=recorded_socket)
        if not replaying_here:
            # This client already has a socket, so `__init__` (client.py:449:
            # `... and not self.socket_file`) can NEVER take the registry-load
            # branch: there is no replay here to repair. Keep the original
            # answer — `_cleanup` asks this predicate through
            # `_connection_count` (client.py:188), and a predicate must not
            # kill a live server on a path that is not about to start one
            # (the #3653 fail-open class).
            return True
        # Registry present + recorded socket GONE + pid LIVE (the original
        # said so). Repair only a PROVEN holder; otherwise fail loud.
        pid = _proven_stale_holder_pid(settings)
        if pid is None:
            # DELIBERATE, not a fall-through. The evidence cannot prove the
            # live pid is this registry's server, and THIS is the branch that
            # could double-start: a second redis-server on the same
            # dbfilename while an unproven live process may still hold it.
            # Answering True keeps TODAY's behaviour — redislite replays the
            # registry and the ping fails LOUDLY with the ConnectionError
            # above, with no server started and nothing signalled. An
            # unrepaired loud failure is recoverable; a silent two-writer
            # divergence is not. (The failed construction leaves a
            # partially-built client whose own atexit `_cleanup` also meets
            # the dead socket — today's behaviour, unchanged.)
            logger.warning(
                "#4879: registry %s records a socket that is gone (%s) with a "
                "live pid, but the holder could not be PROVEN this registry's "
                "server — NOT repairing (a double-start over a live RDB is "
                "worse than a loud failure); the replay will fail loudly",
                registry, recorded_socket)
            return True
        proven_pidfile = settings.get("pidfile")
        if not _stop_proven_holder(pid):
            logger.warning(
                "#4879: stale holder pid %s was proven ours but did not stop; "
                "not rebuilding (never double-start over its RDB)", pid)
            return True  # proven ours but not stopped -> never double-start
        # Last-moment re-validation (see `_registry_still_records`): the
        # window between the registry read above and this unlink is up to
        # `_STALE_HOLDER_SIGTERM_TIMEOUT + _STALE_HOLDER_DEATH_TIMEOUT` (~10 s),
        # long enough for a concurrent construction on the same
        # `<dbdir>/<dbfilename>` to stop the same holder and install a NEW,
        # live registry. Unlinking THAT would make this construction start a
        # second writer over the same RDB — the divergence this patch exists
        # to prevent. An unchanged registry (or one whose pidfile the stopped
        # server removed on its way out) is still ours to drop.
        if not _registry_still_records(registry, proven_pidfile, pid):
            logger.warning(
                "#4879: registry %s changed while proven holder pid %s was "
                "being stopped — it is no longer this repair's stale record "
                "(a concurrent construction owns it); leaving it alone and "
                "NOT starting a server (never double-start over its RDB)",
                registry, pid)
            return True
        try:
            os.remove(registry)
        except OSError as exc:
            # Still there -> it would replay the dead socket, so do not let a
            # server be started yet.
            logger.warning(
                "#4879: stopped stale holder pid %s but could not remove the "
                "registry %s (%s); not rebuilding", pid, registry, exc)
            return True
        # The recorded server is confirmed dead (the RDB is released) and the
        # stale registry is gone: `__init__`'s else branch starts a clean
        # server over the same dbdir/dbfilename. What THIS repair closes is the
        # REGISTRY REPLAY — a proven-dead holder's stale record — and nothing
        # wider. The unlink-to-start window it used to leave open is closed by
        # `_install_construct_lock_guard` (#4921), which serialises
        # constructions of one <dbdir>/<dbfilename> across processes. What
        # remains open is narrower and different in kind: `_save_setting_registry`
        # still overwrites the registry unconditionally, which no construction
        # lock can make safe against a NON-constructor writer.
        logger.warning(
            "#4879: REPAIRED a stale embedded-redis registry %s — stopped the "
            "proven holder pid %s (recorded socket %s was gone) and removed "
            "the registry; the construction rebuilds over the same RDB",
            registry, pid, recorded_socket)
        return False

    RedisMixin._is_redis_running = _is_redis_running
    RedisMixin._tortoise_dead_socket_guard = True


# ── the BOOT WINDOW: a refused connect is "not up yet", not a fatal start ──
#
# `_wait_for_server_start` (client.py:282-303) exists precisely to WAIT for a
# just-spawned server, and it loops for `start_timeout` x 0.1 s — but it
# tolerates exactly ONE arm of "not ready yet": `redis.BusyLoadingError`,
# the reply a server that is loading its RDB gives AFTER it is accepting
# connections. A connect that is REFUSED — the server has bound its unix
# socket but is not listening yet (bind()/listen() are separate syscalls and
# the file exists at bind), or its listen backlog is momentarily full — is a
# DIFFERENT "not ready yet", and it propagates out of `ping()` on the FIRST
# attempt, so the whole construction dies instantly.
#
# MEASURED, and why this is not theoretical: `test-slow (a)` on PR #10467
# (run 41269839713, job 124746933422, 2026-11-01) redded at
# `tests/test_mcp_http.py::TestContextVarNoLeak` setup with
#     redis.exceptions.ConnectionError: Error 111 connecting to
#     /tmp/tt_bb_3f48q/tmpp7l87lx_/redis.socket. Connection refused.
# raised from `client.py:471 -> _wait_for_server_start -> ping -> _connect`,
# AFTER 676 tests had passed in the same leg. The file is untouched by that
# PR and passed 123/123 locally on the same tree; the leg's own orphan gate
# recorded the host carrying 476 redislite servers from 2 OTHER concurrent
# suites (`other_suites=2`). A loaded host is exactly when bind->listen (and
# backlog) stops being instantaneous.
#
# TRACKED AS #10492. The provenance above is a CI run, and a CI run is not a
# tracker record — the next lane that hits this cannot scope, cite or reopen
# one. #10492 is the defect record this guard and its pins answer to.
#
# WHAT THIS PATCH DOES, and its limits: it re-runs the ORIGINAL wait while
# the failure is a REFUSED connect and the total wall time is still inside the
# server's OWN declared `start_timeout` budget, then re-raises the last
# connection error unchanged. So (a) it can never turn a real failure into a
# pass — a missing socket file (ENOENT, the #3653/#4961 signature; "Connection
# refused" is not in that message) and an exhausted budget both raise exactly
# what they raise today, and (b) it adds no new knob: the budget is read from
# the server's own `start_timeout`.
#
# WHAT THE CEILING ACTUALLY IS (review P2 — this comment used to overstate it).
# The deadline is only tested when an attempt RETURNS, so the real bound is
# `start_timeout` + ONE in-flight attempt, not `start_timeout` exactly: a
# refusal that lands a millisecond before the deadline is followed by one more
# attempt before the guard gives up. That overshoot is inherent to bounding a
# call you cannot interrupt mid-flight, and it is bounded (one attempt, then
# `raise`). The pin in `tests/test_embedded_lifecycle.py` asserts it by ATTEMPT
# COUNT for that reason, not only against the clock.
#
# THE RESIDUAL, stated rather than denied: a socket FILE with no listener is
# `ECONNREFUSED` — the same errno as "starting, not listening yet" — so a
# genuinely dead server now costs up to that budget before raising the SAME
# error, instead of failing in milliseconds. It stays bounded, it stays
# fail-closed (raw error, no re-wrap), and the #4879 dead-socket guard above is
# what removes the recorded-socket replay that made this instant before; but the
# added latency on that failure path is real and is not something this guard can
# distinguish.
#
# SO IT IS ANNOUNCED (review P2). A bounded wait that leaves no trace is
# indistinguishable from a wedged lane — the same diagnosis cost the #4921
# lock branch states the rule for, three functions above: "Say so BEFORE
# waiting." A retry here spends up to `start_timeout` (60 s under the test
# floor, `tests/_embedded.py:301`), so it is warned once at the FIRST refusal
# — naming the socket and the budget — and warned again when the budget is
# spent, naming the attempt count. Both warnings are the only trace an
# operator has that a stall was a retry rather than a hang, and without them
# the `test-slow` legs this guard exists for are the ones hardest to attribute.

#: Bounded pause between refused-connect attempts; the same 0.1 s redislite's
#: own wait loop sleeps between pings.
_REFUSED_CONNECT_RETRY_S = 0.1

#: Captured ONLY so the guard's non-vacuity can be proved against the
#: unpatched seam (a test constructs a client whose first ping is refused and
#: asserts THIS raises while the patched one survives).
_ORIGINAL_WAIT_FOR_SERVER_START = None


def _is_refused_connect(exc: BaseException) -> bool:
    """True only for a REFUSED connect — socket present, nothing listening.

    Deliberately narrow. `ECONNREFUSED` is read from `errno` when redis-py
    preserves it, and otherwise from the message redis-py actually builds
    (`"Error 111 connecting to <path>. Connection refused."` — the C strerror
    text, stable on Linux and macOS). A missing socket file (ENOENT) and every
    other connection failure answer False, so they keep failing immediately
    and unslowed. Never raises.
    """
    if getattr(exc, "errno", None) == errno.ECONNREFUSED:
        return True
    try:
        return "Connection refused" in str(exc)
    except Exception:  # a `__str__` that blows up is not a refusal
        return False


def _install_boot_window_guard() -> None:
    """Tolerate a REFUSED connect DURING the boot wait, within redislite's
    own `start_timeout` budget (once).

    Wraps `RedisMixin._wait_for_server_start` (client.py:282-303). Every
    non-refused outcome — success, `BusyLoadingError` exhaustion, ENOENT, any
    other transport error — is delegated to the ORIGINAL wait unchanged, so
    this patch cannot make a start look healthier than it is. Idempotent, and
    never raises at install time: a patch that broke construction would be
    worse than the flake it removes.
    """
    global _ORIGINAL_WAIT_FOR_SERVER_START
    try:
        from redislite.client import RedisMixin
    except Exception:  # redislite absent — nothing to patch
        return
    if getattr(RedisMixin, "_tortoise_boot_window_guard", False):
        return
    try:
        from redis.exceptions import ConnectionError as RedisConnectionError
    except Exception:  # pragma: no cover — redis is redislite's own dep
        return
    original = RedisMixin._wait_for_server_start
    _ORIGINAL_WAIT_FOR_SERVER_START = original

    def _wait_for_server_start(self, *args, **kwargs):
        # The budget is measured from the FIRST attempt, not per attempt, so the
        # bound is the server's declared `start_timeout` plus at most ONE
        # in-flight attempt (see the ceiling note above), never a fresh budget
        # per retry.
        try:
            budget = float(getattr(self, "start_timeout", 10) or 10)
        except (TypeError, ValueError):  # pragma: no cover — a broken override
            budget = 10.0
        started = time.monotonic()
        deadline = started + budget
        attempts = 0
        announced = False

        def _where() -> object:
            # `socket_file` is the module's own idiom for naming the server a
            # client talks to (`getattr(client, "socket_file", None)`); the
            # db file is the honest fallback for a client that has no socket
            # yet, and nothing must raise from a log line.
            return (getattr(self, "socket_file", None)
                    or getattr(self, "dbfilename", None)
                    or "<unknown socket>")

        while True:
            try:
                return original(self, *args, **kwargs)
            except RedisConnectionError as exc:
                # `raise` (never a re-wrapped error) keeps the caller's
                # signature: the #4879 docstring cites the raw
                # "ConnectionError: Error 2 ... No such file or directory"
                # that this must keep producing.
                if not _is_refused_connect(exc):
                    raise
                attempts += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # Announce the EXHAUSTION too, with the attempt count: the
                    # raw error alone cannot say whether this was one refusal or
                    # a whole budget of them, which is the difference between a
                    # dead server and a slow one.
                    logger.warning(
                        "#10447 boot window: gave up after %d refused connect(s) "
                        "to %s over %.1fs (the server's own start_timeout "
                        "budget) — re-raising the connection error unchanged",
                        attempts, _where(), time.monotonic() - started)
                    raise
                if not announced:
                    # Say so BEFORE waiting (the #4921 rule above): an
                    # unannounced wait in a constructor reads as a wedged lane.
                    announced = True
                    logger.warning(
                        "#10447 boot window: %s exists but is not accepting "
                        "connections yet — retrying for up to %.1fs (the "
                        "server's own start_timeout) rather than failing the "
                        "construction on the first refused connect",
                        _where(), budget)
                # Never sleep PAST the deadline: the pause is capped by what is
                # left of the budget, so the loop cannot overshoot by a sleep on
                # top of the one attempt it already paid for.
                time.sleep(min(_REFUSED_CONNECT_RETRY_S, remaining))

    RedisMixin._wait_for_server_start = _wait_for_server_start
    RedisMixin._tortoise_boot_window_guard = True


_REDISLITE_GUARDS_INSTALLED = False


def install_redislite_guards() -> None:
    """Install all six redislite patches, once (#5386).

    Order is NOT arbitrary: `_install_construct_lock_guard` and
    `_install_owner_record_patch` both wrap `RedisMixin.__init__`, so the last
    installer is the OUTERMOST wrapper. The lock is installed first so the owner
    patch's #4879/#4926 in-flight claim is published BEFORE the flock wait
    rather than after it (#4921).

    Apart from that pair the patch targets are disjoint, and each installer
    is itself idempotent and a no-op when redislite is absent; this wrapper
    adds the single once-only guard so a repeated or re-entrant call cannot
    re-wrap an already-wrapped seam.
    """
    global _REDISLITE_GUARDS_INSTALLED
    if _REDISLITE_GUARDS_INSTALLED:
        return
    _REDISLITE_GUARDS_INSTALLED = True
    _install_partial_init_cleanup_guard()
    # #4921: installed BEFORE the owner-record patch on purpose — both wrap
    # `RedisMixin.__init__`, so the LAST installer is the OUTERMOST wrapper. The
    # owner patch publishes this construction's #4879/#4926 in-flight claim
    # before delegating; with the lock outermost, a construction blocked on the
    # flock would publish no claim for the whole wait — exactly the invisible
    # peer state #5481 made visible. Lock first => lock is the INNER wrapper:
    # claim, then wait.
    _install_construct_lock_guard()
    _install_owner_record_patch()
    _install_dead_socket_guard()
    _install_missing_dbdir_guard()
    _install_boot_window_guard()


class _RedisliteGuardInstaller:
    """Install the redislite patches the moment redislite finishes importing.

    #5386: `import tortoise` must not import redislite (it is ~90% of that
    module's import cost), yet the SIX patches above MUST be in place before
    the first redislite client of ANY kind is constructed — including RAW
    constructions that never go through the guarded `tortoise.FalkorDB`
    (#4487: the reaper's per-server "all owners dead" signal has no other
    input; #3653/#4879 ride the same seam). Those two requirements are only
    compatible if the trigger is redislite's OWN import: a client cannot exist
    before the module defining its class has been loaded.

    This finder provides that trigger. It claims only the top-level
    `redislite` package, builds the spec through the normal `PathFinder` (so
    every other finder keeps its usual say in the import), and wraps only that
    spec's `exec_module` — redislite's module object and resolution order are
    unchanged.
    """

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "redislite":
            return None
        import importlib.machinery
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None or spec.loader is None:
            return None
        original_exec_module = spec.loader.exec_module

        def exec_module(module):
            original_exec_module(module)
            with contextlib.suppress(Exception):  # pragma: no cover - a patch must never break an import
                install_redislite_guards()

        spec.loader.exec_module = exec_module
        return spec


def _arm_redislite_guard_installer() -> None:
    """Install the patches now if redislite is loaded, else when it is imported.

    Called at the end of this module — which `tortoise/__init__.py` imports at
    `import tortoise` time — so the trigger exists before any code can reach
    redislite, while redislite itself is never imported here.
    """
    if "redislite" in sys.modules:
        # redislite was imported before tortoise: patch it now, exactly as the
        # pre-#5386 import-time calls did.
        install_redislite_guards()
        return
    import importlib.machinery
    finder = _RedisliteGuardInstaller()
    for index, existing in enumerate(sys.meta_path):
        if existing is importlib.machinery.PathFinder:
            # Immediately BEFORE `PathFinder` so that every finder which would
            # have preceded it still does (a blocker still blocks) while the
            # spec itself is still built by `PathFinder`.
            sys.meta_path.insert(index, finder)
            return
    sys.meta_path.insert(0, finder)


# Armed at import, at the END of the module so `record_owner` and
# `owner_socket_of` are defined first.
_arm_redislite_guard_installer()
