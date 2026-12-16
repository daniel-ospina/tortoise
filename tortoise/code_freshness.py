"""#9494: which module files this process loaded, and whether the repo moved on.

A long-lived process imports its module graph **once**. The MCP server, the HTTP
daemon and the standalone health server have no expiry, so a process started six
days ago keeps answering from the files it read then. Measured on 2026-10-21:
four live ``tortoise.mcp_server`` processes, the oldest started **2d 4h before**
``_ledger_record`` was added to ``tortoise/sdk.py`` — so every
``mcp__tortoise__*`` call failed with

    cannot import name '_ledger_record' from 'tortoise.sdk'

which reads as "the code is broken". The code was fine. The *process* was stale,
and nothing anywhere said so — no health field, no log line, and the error named
a symbol that exists in the repo.

This module makes that state OBSERVABLE and nothing more. It does not restart,
reload or refuse: those are runtime decisions (a reload can mid-flight break every
lane sharing the server, and a refuse-to-serve turns a stale process into an
outage). What it does is the part that was missing — a measurement.

## What is measured

A **per-module first-observation baseline**: the first time this process sees a
loaded ``tortoise`` module, its file's ``(mtime_ns, size)`` is recorded; a later
``check()`` re-stats every recorded file and reports the ones that no longer
match. Per-module rather than "the file is newer than process start" is
load-bearing: a module imported at 10:05 that was edited at 10:04 is FRESH, and a
start-time comparison would call it stale and hand the reader a restart that
cannot change anything.

Because mtime alone would false-alarm on a **content-identical rewrite** — which
is routine in this fleet (``git checkout <branch>``, ``git stash``/``lane_stash.py
pop``, ``git rebase`` all rewrite files byte-identically) — a mismatched stat is
then compared by **content digest**. A rewrite that left the bytes identical is
not drift: the process is serving exactly the repo's current code, so the stat
baseline is re-armed and the file is counted in ``mtime_only`` instead of
``changed``. Digest computation is deferred to the first ``check()`` (stat still
matching ⇒ the bytes are the ones that were loaded), so importing this module
costs a handful of ``stat`` calls, never a read of the package.

The baseline covers the graph that the README of this fix cares about: the
serving entrypoints call :func:`observe` at the END of their module body
(``tortoise.mcp_server``), so every module the server loaded at startup is
baselined at startup. Modules imported lazily at call time are baselined by the
next ``check()`` after that import; an edit inside that window is not seen. That
window is documented rather than closed with an import hook: closing it costs a
hook on every import in the process for a case the reported failure does not
need.

## Consumers (see the #9494 wiring)

* ``monitoring.metrics()`` → ``server_code`` — what ``tortoise_health`` and
  ``serve_health`` serve, so the first health call an agent makes can say
  "stale" before the first failing call does.
* ``mcp_server._safe`` — an ``ImportError``/``AttributeError`` that NAMES a
  module which actually drifted is answered with the drift AND the restart,
  instead of a symbol name that sends the reader into a correct file. The
  attribution is by PROVENANCE (the module the failure names), never by exception
  class alone: a ``ModuleNotFoundError`` (an absent extra), a ``NoneType``
  ``AttributeError``, or a symbol miss in a module that did NOT drift keeps
  reading as the code defect it is.
* ``mcp_server._disclose_server_code`` → ``_meta.tortoise.server_code`` on every
  successful tool reply. This door is the HOT one (once per dispatch), so it
  publishes :func:`stamp` — the same measurement, reused for :data:`STAMP_TTL_S`
  — rather than :func:`check` per call. See :func:`stamp` for why the cadence is
  part of the correctness here and not an optimisation.

## Two doors, one measurement, two cadences

:func:`check` is EXACT: it measures when you call it. That is what the pull doors
want (``tortoise_health``, ``serve_health``, a test asserting a file was noticed)
and it stays that way. The push door rides every successful MCP reply, where the
same sweep would be a per-call tax on the whole surface — measured at ~0.55 ms for
80 tracked modules, against fast-path budgets of 0.5 ms (the telemetry wrapper)
and 1.5 ms (the wait-bound seam). So a hot path calls :func:`stamp`, which reuses
a report for :data:`STAMP_TTL_S`; the published value is then at most
``STAMP_TTL_S`` old in the common fast-sweep case and up to one sweep duration
older in the transient where the background worker re-reads a drifted module
(stale-while-revalidate — the loop is never blocked), while a cold call serves a
stat-only report until the worker republishes. The exact sweep is handed to ONE
daemon thread behind a single-flight gate (``_refresh_in_flight``), so a burst of
concurrent tool replies buys one sweep, not one each, and the sweep runs at most
once per ``STAMP_TTL_S`` measured from the last worker's finish instead of once
a call. ``fresh=True`` is the explicit opt-in that runs a synchronous
:func:`check` (test and measurement only).

Scope, stated so it is not assumed: the HOSTED app builds its own ``/health``
dict (``hosted_api``) and does not route through ``monitoring.metrics()``, so that
endpoint does not carry ``server_code`` — the surfaces this reaches are
``tortoise_health`` (MCP, stdio and HTTP) and ``monitoring.serve_health``.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import threading
import time

_log = logging.getLogger("tortoise.code_freshness")

_PACKAGE = "tortoise"

#: When this process began. Reported so a stale report can be read as an AGE.
_STARTED_AT = time.time()

#: ``module name -> (file, mtime_ns, size, content digest | None)`` as first
#: observed by this process. The digest is filled in lazily by ``check()``.
_baseline: dict[str, tuple[str, int, int, str | None]] = {}
_baseline_at: float | None = None
#: ``(module, disk_mtime_ns, disk_size)`` already warned about — one WARNING per
#: distinct drift, never one per health call. Bounded: a process that drifts
#: hundreds of times must not grow this without limit.
_warned: set[tuple[str, int | None, str]] = set()
_WARNED_CAP = 512
#: ``module -> (disk mtime_ns, disk size, digest)`` — the last DISK snapshot we
#: hashed. Without it a persistently drifted module is re-read on every
#: ``check()``, i.e. on every health probe and every failing tool call, while
#: ``sdk.py`` alone is ~2 MB. The cache is keyed by the disk STAT, so a revert
#: (which moves the stat again) is re-read exactly once.
_disk: dict[str, tuple[int, int, str | None]] = {}
_lock = threading.Lock()

#: How long a PUBLISHED stamp may be reused before a hot path re-measures.
#:
#: The property this module reports moves at human/git speed — a ``git
#: checkout``, a rebase, an editor save — so a report one second old is the same
#: verdict for every purpose a caller has. It is NOT a tuning knob for the
#: measurement: :func:`check` stays exact and this bound applies only to the
#: value a hot path REPUBLISHES (:func:`stamp`).
#:
#: The bound exists because the naive wiring is measurably wrong. `#9494`
#: originally called ``check()`` on every successful tool reply; the sweep
#: (~0.55 ms for 80 tracked modules on a laptop, and the `sys.modules` walk is
#: about half of it) took two standing fast-path budgets over their limit, both
#: reproduced on CI:
#:
#: * ``tests/test_mcp_telemetry.py::TestOverhead::
#:   test_instrumentation_cost_is_bounded_relative_to_the_seam`` — the wrapper's
#:   incremental median, budget **0.5 ms**, measured **1.695 ms**;
#: * ``tests/test_transport_wait_bound.py::
#:   test_mcp_wait_bound_fast_path_overhead_is_bounded`` — the seam's, budget
#:   **1.5 ms**, measured **3.353 ms**.
#:
#: Those two guards are the reason this constant exists. Removing the rate limit
#: is not a simplification; it puts a file-stat sweep on every dispatch.
STAMP_TTL_S = 1.0

#: ``(monotonic_at, report)`` — the last published stamp. The lock is held for
#: the read and the write only: ``check()`` takes it itself, so it is never held
#: ACROSS a measurement.
_stamp: tuple[float, dict] | None = None

#: Single-flight background-refresh state, all guarded by ``_lock``. The MCP
#: seam is one event loop, and ``check()`` hashes the package synchronously — so
#: a sweep on the loop blocks every other tool call (measured: 5.5 s -> a 504).
#: A stale-while-revalidate refresh hands the expensive sweep to ONE daemon
#: thread, so event-loop callers pay zero source-file content reads and zero loop
#: hops (they still ``stat`` each tracked file). The
#: published stamp is at most ``STAMP_TTL_S`` old in the common fast-sweep case
#: and up to one sweep duration older in the transient where a sweep re-reads a
#: drifted module — the loop is never blocked either way.
_refresh_thread: threading.Thread | None = None
_refresh_in_flight = False
_last_refresh_finished: float | None = None
_generation = 0

#: How many drifted modules the report LISTS. ``changed`` is sliced to this and
#: ``hint`` names at most this many, so neither the structured field nor the
#: string field can grow with the size of the drift — and the size of the drift
#: is exactly what a ``git checkout``/rebase makes large (dozens of modules), so
#: a cap on one and not the other bounds nothing that matters.
_MAX_LISTED = 20

#: The sentence a stale report carries. Deliberately names the FIX, because the
#: reported failure mode is a reader who spends the time proving the code is
#: correct (`_ledger_record` was, all along). No relative wording ("the files
#: above"): the same sentence is served by ``_safe`` as a suffix to an
#: ``ImportError`` string, where there is no list above it to point at.
HINT = (
    "this process is serving the module graph it imported at start, and one or "
    "more of those files changed on disk since. Restart the MCP server so it "
    "serves the repo's current code — the symbol you are looking for may exist "
    "on disk already."
)

#: The two symbol-shaped failure messages a stale process produces, and the
#: module each one NAMES (the provenance the hint is gated on).
_CANNOT_IMPORT = re.compile(r"cannot import name .* from '([\w.]+)'")
_NO_ATTRIBUTE = re.compile(r"module '([\w.]+)' has no attribute")


def _stat(path: str) -> tuple[int, int] | None:
    """``(mtime_ns, size)`` for ``path``, or ``None`` when it cannot be read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _digest(path: str) -> str | None:
    """A content digest for ``path`` (16-byte blake2b), or ``None`` unreadable.

    Only ever called from ``check()`` — never from ``observe()`` — so importing
    this module reads no source files. 16 bytes is ample for equality here: the
    comparison is between two snapshots of the same file, not a security check.
    """
    try:
        with open(path, "rb") as fh:
            return hashlib.blake2b(fh.read(), digest_size=16).hexdigest()
    except OSError:
        return None


def _stable_digest(path: str, expected: tuple[int, int]) -> str | None:
    """Hash ``path`` only if its stat is ``expected`` BOTH before and after.

    A stat check followed by a separate read is a TOCTOU, and here the race is
    not theoretical: the concurrent writers are ``git checkout``,
    ``lane_stash.py pop`` and ``git rebase`` — the byte-identical rewrites this
    digest exists to recognise — and the window is entered exactly at boot and at
    the first ``check()`` of a lazily imported module. A pair recorded across the
    race ("stat of A, digest of B") would match on the next ``check()``, take the
    content-identical branch and publish ``stale: false`` while the process is
    still executing A — the #9494 failure direction, produced by its own fix.
    Refusing the sample is the conservative direction: the file simply stays
    unverified, which reports stale.
    """
    if _stat(path) != expected:
        return None
    digest = _digest(path)
    if digest is None or _stat(path) != expected:
        return None
    return digest


def _package_files() -> list[tuple[str, str]]:
    """``(module name, .py file)`` for every loaded ``tortoise`` module.

    Source files only: an extension module (``.so``) has no meaningful "newer
    source" relation, and a namespace module carries no ``__file__``.
    """
    out: list[tuple[str, str]] = []
    for name, module in list(sys.modules.items()):
        if name != _PACKAGE and not name.startswith(_PACKAGE + "."):
            continue
        path = getattr(module, "__file__", None)
        if not path or not path.endswith(".py"):
            continue
        out.append((name, path))
    return out


def observe(deep: bool = False) -> int:
    """Record a baseline for every loaded module not yet observed.

    Returns the number of modules newly recorded. The serving entrypoints call
    this at the END of their module body (``tortoise.mcp_server``) so the whole
    startup graph is baselined at startup rather than at the first health call,
    and :func:`check` calls it again to pick up lazily imported modules.

    ``deep=True`` also hashes each file NOW (it reads the package — ~36 ms for
    the 6 MB startup graph of this repo). The serving entrypoints use it at BOOT,
    where that cost is invisible, because it removes the one window a shallow
    baseline cannot: a module observed with no digest whose file is rewritten
    byte-identically before the first ``check()``. With a boot digest that
    rewrite is recognised as content-identical instead of being reported stale
    (conservatively — see :func:`check`) for the process's whole life.
    """
    global _baseline_at
    added = 0
    if deep:
        # Upgrade an entry the SHALLOW import-time observe() recorded with no
        # digest. Without this, `deep=True` could only hash modules that were
        # not yet known — and the import-time call runs first, so the boot hash
        # would never reach the modules loaded before `monitoring` imported this
        # file, `tortoise.sdk` (the file #9494 was about) among them. A stat
        # that still matches the baseline is the same proof `_drifted()` uses:
        # the on-disk bytes are the bytes that were loaded.
        with _lock:
            pending = [(name, entry[0], entry[1], entry[2])
                       for name, entry in _baseline.items() if entry[3] is None]
        for name, path, mtime_ns, size in pending:
            # `None` = the file moved (now, or during the read): cannot prove
            # which bytes were loaded, so leave the entry unverified (stale).
            digest = _stable_digest(path, (mtime_ns, size))
            if digest is None:
                continue
            with _lock:
                current = _baseline.get(name)
                if (current is not None and current[1] == mtime_ns
                        and current[2] == size and current[3] is None):
                    _baseline[name] = (path, mtime_ns, size, digest)
    # Collect the modules to add WITHOUT holding the lock: `_package_files()`
    # walks ``sys.modules`` and ``_stat``/``_stable_digest`` do disk I/O —
    # ``observe()`` runs at boot and on the event loop (via ``check()``), so
    # the lock must never be held ACROSS a stat or a read.
    with _lock:
        known = set(_baseline)
    new_entries: list[tuple[str, str, int, int, str | None]] = []
    for name, path in _package_files():
        if name in known:
            continue
        st = _stat(path)
        if st is None:
            continue
        new_entries.append(
            (name, path, st[0], st[1],
             _stable_digest(path, st) if deep else None))
    if new_entries:
        with _lock:
            for name, path, mtime_ns, size, digest in new_entries:
                if name in _baseline:
                    continue  # lost a race — never re-arm an existing entry
                _baseline[name] = (path, mtime_ns, size, digest)
                added += 1
            if added and _baseline_at is None:
                _baseline_at = time.time()
    return added


def _tracked_names() -> list[str]:
    with _lock:
        return sorted(_baseline)


def tracked() -> list[str]:
    """Names of the module files this process has a baseline for.

    Public so a caller (or a test) can assert WHICH graph the verdict covers
    without reaching into ``_baseline`` — the drift map is an implementation
    detail, the coverage is not.
    """
    observe()
    return _tracked_names()


def _display_path(path: str) -> str:
    """The repo-relative spelling of a tracked file, never an absolute one.

    ``metrics()`` is served to TENANTS (the ``tortoise_health`` MCP tool over
    HTTP), so an absolute ``/Users/<operator>/...`` path in the payload leaks the
    host's layout and user name. Two components identify the file
    (``tortoise/sdk.py``) and carry nothing about the host.
    """
    parts = path.replace(os.sep, "/").split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else path


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _compose_hint(
    names: list[str], total: int, process_started: str | None,
) -> str:
    """WHICH modules drifted, how old the process is, and the fix.

    A hint that does not name the drifted module leaves the reader exactly where
    the issue's ``ImportError`` did — guessing.

    ``names`` is the already-capped list and ``total`` the real drift count, so a
    truncated report says ``and N more`` instead of either dropping the fact that
    there are more (silently understating the drift) or enumerating every name
    (the unbounded string the cap exists to prevent).
    """
    shown = ", ".join(sorted(names))
    more = f" and {total - len(names)} more" if total > len(names) else ""
    return (
        f"STALE PROCESS (not stale code): this server imported {shown}{more} at "
        f"start and {'they have' if total > 1 else 'it has'} changed on disk "
        f"since (process started {process_started}). {HINT}"
    )


def _disk_digest(name: str, path: str, st: tuple[int, int] | None) -> str | None:
    """The digest of the file AS IT IS ON DISK now, memoised by its stat.

    Re-reading is the expensive half of a drift check (a module of this repo is
    up to 2 MB), and a persistent drift is exactly the state this module exists
    to describe — so the drifted row must not cost a full read per health probe.
    A revert moves the stat again, which invalidates the memo.
    """
    if st is None:
        return None
    with _lock:
        cached = _disk.get(name)
    if cached is not None and cached[0] == st[0] and cached[1] == st[1]:
        return cached[2]
    fresh = _stable_digest(path, st)
    if fresh is None:
        return None  # the file moved during the read — do not cache a lie
    with _lock:
        _disk[name] = (st[0], st[1], fresh)
    return fresh


def _drifted(*, hash_content: bool = True) -> tuple[list[dict], int]:
    """The FULL drift list (never capped) plus the content-identical count.

    ``check()`` caps what it publishes; ``staleness_hint()`` needs the whole set
    to decide whether a failure's named module is one that actually drifted.

    ``hash_content`` selects whether this pass may read source-file CONTENT. The
    cold ``stamp()`` path passes ``False`` so the event loop performs no content
    hash (it still ``stat``s every tracked file) — an unchanged module whose
    loaded bytes were never hashed stays unverified, and a CHANGED module is
    reported stale from its stat alone (a content-identical rewrite is not
    re-armed on that pass; the worker's exact sweep settles it off-loop). The
    exact ``check()`` passes ``True``.
    """
    observe()
    with _lock:
        items = list(_baseline.items())
    changed: list[dict] = []
    mtime_only = 0
    for name, (path, mtime_ns, size, blake) in items:
        st = _stat(path)
        if st == (mtime_ns, size):
            if blake is None and hash_content:
                # Deferred: establish the baseline digest now. The stat still
                # matches, so these bytes ARE the bytes that were loaded.
                fresh = _stable_digest(path, (mtime_ns, size))
                if fresh is not None:
                    with _lock:
                        current = _baseline.get(name)
                        if (current is not None and current[1] == mtime_ns
                                and current[2] == size and current[3] is None):
                            _baseline[name] = (path, mtime_ns, size, fresh)
            continue
        if st is not None and blake is not None and hash_content:
            disk_digest = _disk_digest(name, path, st)
            if disk_digest == blake:
                # A content-identical rewrite (git checkout / stash round-trip /
                # rebase): the bytes did not move, so this is NOT drift. Re-arm the
                # stat baseline so the next real edit is measured from here.
                mtime_only += 1
                with _lock:
                    _baseline[name] = (path, st[0], st[1], blake)
                continue
        # `content_verified` is False when this process never confirmed which
        # bytes it loaded (no digest yet — the server has not checked before).
        # Such a row is reported STALE anyway, deliberately: the two failure
        # directions are not symmetric. A conservative false alarm costs a
        # restart; a false pass is precisely the #9494 lie (an authoritative
        # answer computed by code that is not the repo's).
        changed.append({
            "module": name,
            "file": _display_path(path),
            "loaded_mtime": _iso(mtime_ns / 1e9),
            "disk_mtime": _iso(st[0] / 1e9) if st is not None else None,
            "removed": st is None,
            "content_verified": blake is not None,
        })
    return changed, mtime_only


def _check(*, hash_content: bool = True) -> dict:
    """The drift measurement, shared by :func:`check` and the cold :func:`stamp`.

    ``check()`` passes ``hash_content=True`` — its exact contract. The cold
    ``stamp()`` path passes ``False`` so the event loop performs no source-file
    CONTENT read (neither a deferred digest nor a drifted module's disk digest);
    it still ``stat``s every tracked file. Everything else — the drift list, the
    warning channel, the capped payload — is identical.
    """
    changed, mtime_only = _drifted(hash_content=hash_content)
    with _lock:
        tracked_count = len(_baseline)
    for row in changed:
        key = (row["module"], row["disk_mtime"], row["file"])
        # Membership test AND insert under the lock: `check()` is served by a
        # ThreadingHTTPServer and by concurrent tool calls, so an unlocked
        # test-then-add lets a burst of probes emit duplicate STALE PROCESS
        # lines — the invariant this set exists to hold ("one WARNING per
        # distinct drift"). The log call stays outside the lock so logging can
        # never hold it.
        with _lock:
            if key in _warned or len(_warned) >= _WARNED_CAP:
                continue
            _warned.add(key)
        _log.warning(
            "STALE PROCESS: %s changed on disk since this process imported it "
            "(%s -> %s). %s",
            row["module"], row["loaded_mtime"],
            row["disk_mtime"] or "removed", HINT,
        )
    started = _iso(_STARTED_AT)
    shown = changed[:_MAX_LISTED]
    return {
        "stale": bool(changed),
        "process_started_at": started,
        "baseline_at": _iso(_baseline_at),
        "tracked": tracked_count,
        "changed": shown,
        "changed_count": len(changed),
        "mtime_only": mtime_only,
        "unverified": sum(1 for row in changed if not row["content_verified"]),
        # The hint names the SAME capped list `changed` publishes, plus how many
        # it left out: the string is served on every health call and every
        # `_safe` error, so it must not grow with the drift either.
        "hint": (
            _compose_hint([row["module"] for row in shown], len(changed), started)
            if changed else None
        ),
    }


def check() -> dict:
    """Measure the drift between the loaded module graph and the repo's files.

    Returns::

        {"stale": bool,                     # ANY tracked file changed since load
         "process_started_at": iso,         # how long this process has served
         "baseline_at": iso,                # first observation of the graph
         "tracked": int,                    # module files compared
         "changed": [{module, file, loaded_mtime, disk_mtime, removed}],
                                            # `file` is repo-relative, never absolute;
                                            # at most ``_MAX_LISTED`` rows
         "changed_count": int,              # TOTAL drifted modules, NOT capped
         "mtime_only": int,                 # content-identical rewrites, NOT drift
         "unverified": int,                 # drifted rows whose loaded bytes were
                                            # never hashed (see `content_verified`)
         "hint": str | None}                # which modules drifted + the restart;
                                            # names at most ``_MAX_LISTED`` modules

    ``mtime_only`` exists so the mtime-vs-content distinction is VISIBLE: a
    rewrite that left the bytes identical is reported as such instead of being
    either a false alarm or a silent pass.
    """
    return _check(hash_content=True)


def _copy_report(report: dict) -> dict:
    """A caller-private copy of a report.

    A reused report is handed to many replies (and to whatever a transport does
    with ``_meta``), so it must not be the object a previous caller could still
    hold: one caller appending to ``changed`` would poison every reply for the
    rest of the TTL. Cheap by construction — ``changed`` is capped at
    ``_MAX_LISTED`` rows.
    """
    return {**report, "changed": [dict(row) for row in report["changed"]]}


def _on_running_event_loop() -> bool:
    """True when this thread is currently running an asyncio loop.

    ``stamp()`` rides the MCP dispatch path, which is one event loop; hashing the
    package there blocks every other tool call (measured: 5.5 s -> a 504). A
    ``get_running_loop()`` that does not raise is exactly that condition. Called
    from a worker thread (or any thread without a loop) it raises
    ``RuntimeError`` — the "off loop" case, where a synchronous sweep is safe.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _trigger_background_refresh(*, force: bool = False) -> None:
    """Kick the single-flight background sweep, unless one is already running.

    ``force=True`` bypasses the TTL gate (the cold path, which just paid a
    stat-only measurement and still owes the digests a worker can compute). The
    in-flight gate always applies: one worker is enough no matter how many
    callers ask. The TTL gate rate-limits spawns to one per ``STAMP_TTL_S``
    measured from the last worker's FINISH, so the served stamp's freshness
    bound is ``STAMP_TTL_S`` plus at most one sweep duration (see the state
    block above) — never a blocked loop.
    """
    global _refresh_in_flight, _refresh_thread, _generation
    with _lock:
        if _refresh_in_flight:
            return
        if (not force and _last_refresh_finished is not None
                and time.monotonic() - _last_refresh_finished < STAMP_TTL_S):
            return
        _refresh_in_flight = True
        gen = _generation
        thread = threading.Thread(
            target=_bg_refresh, args=(gen,), name="tortoise-code-freshness",
            daemon=True,
        )
        _refresh_thread = thread
    try:
        thread.start()
    except Exception:
        # A thread that cannot start must not strand the single-flight gate:
        # `_bg_refresh`'s finally would never run, so `_refresh_in_flight`
        # would stay True and every later on-loop `stamp()` would serve the
        # cached report forever with no worker to refresh it.
        with _lock:
            if _refresh_thread is thread:
                _refresh_thread = None
            _refresh_in_flight = False
        _log.warning(
            "code_freshness: background refresh thread failed to start; "
            "the single-flight gate was released so the next caller retries",
            exc_info=True,
        )


def _bg_refresh(gen: int) -> None:
    """One worker sweep: measure exactly, publish, and release single-flight.

    Runs off the event loop, so its hashing costs the loop nothing. If a test
    (or a later ``_reset_for_tests``) has bumped the generation, the stale
    worker's result is discarded rather than overwriting the newer state.
    """
    global _refresh_in_flight, _refresh_thread, _last_refresh_finished, _stamp
    started = time.monotonic()
    report: dict | None = None
    try:
        report = check()
    finally:
        finished = time.monotonic()
        with _lock:
            if _generation == gen and report is not None:
                _stamp = (started, report)
                _last_refresh_finished = finished
            _refresh_in_flight = False
            if _refresh_thread is threading.current_thread():
                _refresh_thread = None


def stamp(*, fresh: bool = False) -> dict:
    """The measurement a HOT PATH publishes: :func:`check`, reused for ``STAMP_TTL_S``.

    Same dict shape as :func:`check` — one stamp, one vocabulary — but at most
    one measurement per ``STAMP_TTL_S``. The trade this accepts, stated rather
    than left implicit: within the TTL a hot path may report the state as it was
    up to ``STAMP_TTL_S`` ago, and in the transient where the background sweep
    re-reads a drifted module it may serve that report for one extra sweep
    duration (stale-while-revalidate) — never by blocking the loop. That is
    invisible for the property being reported (a module file changes on disk when
    a human or git touches the tree, not between two adjacent tool calls) and it
    is what keeps the sweep off the per-call path (see ``STAMP_TTL_S`` for the
    two budgets that made this necessary).

    ⛔ THE CACHE IS TIMESTAMPED WHEN THE MEASUREMENT STARTS, not when it
    finishes, so each stored entry's own cache window is TTL and NOT
    ``TTL + one sweep`` (the separate stale-while-revalidate statement above is
    the bound on the SERVED report, not on the stored entry). Stamping the
    completion time would extend the entry's life by its own sweep duration and
    let a reader just inside the TTL receive content that was already
    ``TTL + duration(check())`` old. It also keeps a late-finishing slow sweep
    harmless: it publishes an OLDER start time, so the next reader sees an
    expired window and re-measures instead of serving that report for another
    TTL.

    ``fresh=True`` measures now and refreshes the cache — for a caller that must
    not serve a reused verdict, and for tests that need the cadence itself to be
    the only variable. ⛔ It is an EXPLICIT opt-in that runs a synchronous
    ``check()`` (a full package hash) even on the event loop; it has no
    serving-path caller.

    ⛔ THE DEFAULT HOT PATH NEVER READS SOURCE-FILE CONTENT ON THE EVENT LOOP.
    ``check()`` reads source-file content (a stale process re-reads drifted
    modules, up to 2 MB each; measured 5.5 s -> a 504). The MCP seam is one event
    loop, so an on-loop ``stamp()`` serves a reused or stat-only report and hands
    the exact sweep to ONE daemon thread (stale-while-revalidate): the cold path
    answers from ``_check(hash_content=False)`` (zero content hashes — no
    deferred digest and no drifted module's disk digest) and forces a background
    digest; an expired-cache hit returns the old report and schedules a refresh
    behind the single-flight gate. Off the loop the sweep is synchronous — there
    is no loop to block.
    """
    global _stamp
    if fresh:
        started = time.monotonic()
        report = check()
        with _lock:
            _stamp = (started, report)
        return _copy_report(report)

    now = time.monotonic()
    with _lock:
        cached = _stamp
    if cached is not None and now - cached[0] < STAMP_TTL_S:
        return _copy_report(cached[1])

    if not _on_running_event_loop():
        # No event loop to block: measure exactly, now (threaded health server,
        # a test, or any synchronous caller).
        started = time.monotonic()
        report = check()
        with _lock:
            _stamp = (started, report)
        return _copy_report(report)

    # On the event loop: never read source-file CONTENT here.
    if cached is not None:
        # Expired cache: serve the last-known report and hand the exact sweep to
        # the worker. The loop returns at once; the worker's finish republishes
        # the fresh report for the next reader.
        _trigger_background_refresh()
        return _copy_report(cached[1])

    # Cold: no report exists to serve. Answer from a STAT-ONLY sweep (zero
    # content hashes), then force the worker to establish the digests off the
    # loop.
    started = time.monotonic()
    report = _check(hash_content=False)
    with _lock:
        if _stamp is None:
            _stamp = (started, report)
    _trigger_background_refresh(force=True)
    return _copy_report(report)


def _named_module(exc: BaseException) -> str | None:
    """The MODULE a symbol-shaped failure names — the hint's provenance.

    ``None`` means "this failure names no module we could have loaded", which is
    the fail-safe direction: an unrelated error must never be relabelled.
    """
    # A ``ModuleNotFoundError`` is an ``ImportError``, but it means the module is
    # ABSENT (a ``uv sync`` without the extra), and no restart can create it.
    if isinstance(exc, ModuleNotFoundError):
        return None
    if isinstance(exc, ImportError):
        name = getattr(exc, "name", None)
        if isinstance(name, str) and name:
            return name
        match = _CANNOT_IMPORT.search(str(exc))
        return match.group(1) if match else None
    if isinstance(exc, AttributeError):
        # Only the MODULE-shaped message carries provenance. `'NoneType' object
        # has no attribute 'get'` names no module, and answering it with
        # "restart the server" would steer the reader away from a real bug.
        match = _NO_ATTRIBUTE.match(str(exc))
        return match.group(1) if match else None
    return None


def staleness_hint(exc: BaseException) -> str | None:
    """A restart hint for a failure whose NAMED module has actually drifted.

    The reported failure — ``cannot import name '_ledger_record' from
    'tortoise.sdk'`` — names a symbol that exists in the repo, so the reader is
    sent into a correct file. This answers that failure with the measurement
    instead. ``None`` when the named module is not a drifted one: a symbol miss
    on a FRESH process (or in a module that did not move) is a real code defect
    and must keep reading as one.
    """
    owner = _named_module(exc)
    if owner is None:
        return None
    drifted, _ = _drifted()
    if not any(row["module"] == owner for row in drifted):
        return None
    # Same cap as `check()`: the hint is a STRING field served over the MCP wire
    # by ``_safe``, so it must not enumerate an arbitrarily large drift either.
    return _compose_hint(
        [row["module"] for row in drifted[:_MAX_LISTED]],
        len(drifted),
        _iso(_STARTED_AT),
    )


def _reset_for_tests() -> None:
    """Forget the baseline, the disk-digest cache, the warned set, the published
    stamp and any in-flight background refresh (tests only — never a serving
    path)."""
    global _baseline_at, _stamp, _generation, _refresh_thread, _refresh_in_flight, _last_refresh_finished
    with _lock:
        _generation += 1  # invalidate any worker still running its sweep
        thread = _refresh_thread
        _refresh_thread = None
    if thread is not None and thread is not threading.current_thread():
        # Bounded: a worker that outlives the timeout is a test-only edge (tiny
        # probe files make it ~impossible), and the next test's reset self-heals
        # any repopulation by clearing again.
        thread.join(timeout=5.0)
    with _lock:
        _refresh_in_flight = False
        _baseline.clear()
        _disk.clear()
        _warned.clear()
        _stamp = None
        _baseline_at = None
        _last_refresh_finished = None


# The earliest observation this module can make, taken the moment a serving
# entrypoint pulls it in (`tortoise.monitoring` imports it, and `mcp_server`
# imports monitoring). SHALLOW: importing a diagnosis module must not read the
# package. The serving entrypoints then call `observe(deep=True)` once at boot
# (`tortoise.mcp_server`: end of module body, `main()`, `create_http_app`), which
# baselines the WHOLE startup graph AND hashes it — without that the 25 modules
# loaded long after monitoring (`tool_registry`, `mcp_auth`, `quota`) would be
# baselined days later, i.e. their edits would be invisible for exactly the
# window #9494 is about.
observe()
