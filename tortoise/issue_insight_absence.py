"""Bounded, read-only absence proof helpers for #16154 issue lookup.

The issue-insight shortcut may skip the claim search only when the graph holds
no Point at all, the configured record proves no Point for the same scoped
Organization/graph on both sides of that count with unchanged visibility, and
no fallback corpus/build can serve one. This module owns the optional, bounded
record half: two fresh scoped existence reads in one transaction on a daemon
worker, admitted by at most two nonblocking process-wide permits and one short
monotonic budget. Anything uncertain declines to ordinary search.
"""
from __future__ import annotations

import contextlib
import threading
import time

#: Below the existing 500 ms retrieval-leg budget; one elapsed limit from
#: before starting through receiving the complete proof (cleanup may lag).
PROBE_BUDGET_S = 0.300
PROBE_STATEMENT_TIMEOUT_MS = int(PROBE_BUDGET_S * 1000)
PROBE_MAX_CONCURRENCY = 2

_PERMITS = threading.BoundedSemaphore(PROBE_MAX_CONCURRENCY)


MAX_UINT64 = (1 << 64) - 1
FIRST_NORMAL_XID = 3  # PostgreSQL FirstNormalTransactionId


def _canonical_uint(text: object) -> int | None:
    """Parse one canonical unsigned decimal 64-bit value from snapshot text."""
    if (not isinstance(text, str) or not text or not text.isascii()
            or not text.isdigit()):
        return None
    if len(text) > 1 and text[0] == "0":
        return None
    value = int(text)
    if value > MAX_UINT64:
        return None
    return value


def _valid_xid_bound(value: int | None) -> bool:
    """A PostgreSQL full xid is valid when its low 32 bits are a normal xid."""
    return (value is not None
            and (value & 0xFFFFFFFF) >= FIRST_NORMAL_XID)


def _valid_snapshot(value: object) -> bool:
    """True only for the complete output grammar of PostgreSQL 16 ``pg_snapshot``.

    ``pg_snapshot_out`` emits ``xmin:xmax:xip1,xip2,...`` (empty ``xip_list`` is
    ``xmin:xmax:``). ``parse_snapshot`` requires valid (non-zero) xmin/xmax with
    ``xmax >= xmin``, and the stored xip list is sorted, unique, and every entry
    satisfies ``xmin <= xip < xmax``. Anything else is malformed and stays on
    ordinary search.
    """
    if not isinstance(value, str) or not value:
        return False
    if "\n" in value or "\r" in value or value.strip() != value:
        return False
    parts = value.split(":")
    if len(parts) != 3:
        return False
    xmin = _canonical_uint(parts[0])
    xmax = _canonical_uint(parts[1])
    if (not _valid_xid_bound(xmin) or not _valid_xid_bound(xmax)
            or xmax < xmin):
        return False
    xips = parts[2]
    if xips == "":
        return True
    last: int | None = None
    for item in xips.split(","):
        val = _canonical_uint(item)
        if (not _valid_xid_bound(val) or val < xmin or val >= xmax):
            return False
        if last is not None and val <= last:
            return False
        last = val
    return True


class _Signals:
    """Per-call signals passed to the worker; never shared across calls."""

    __slots__ = ("abort", "count_done", "first_done", "second_done")

    def __init__(self) -> None:
        self.first_done = threading.Event()
        self.count_done = threading.Event()
        self.second_done = threading.Event()
        self.abort = threading.Event()


class _Probe:
    """Caller-side handle for one bounded record-absence probe."""

    __slots__ = ("_deadline", "_result", "_signals")

    def __init__(self, deadline: float, signals: _Signals,
                 result: dict) -> None:
        self._deadline = deadline
        self._signals = signals
        self._result = result

    def _wait(self, event: threading.Event) -> bool:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            return False
        if not event.wait(remaining):
            return False
        # A caller descheduled between the worker's publication and its own
        # wakeup must still observe the original deadline, not take a late
        # proof because the event was already set.
        return time.monotonic() < self._deadline

    def wait_first(self) -> bool:
        if not self._wait(self._signals.first_done):
            self.abort()
            return False
        if time.monotonic() >= self._deadline:
            self.abort()
            return False
        ok = self._result.get("first_ok") is True
        if not ok:
            self.abort()
        return ok

    def signal_count_done(self) -> None:
        if self._signals.abort.is_set() or time.monotonic() >= self._deadline:
            self.abort()
            return
        self._signals.count_done.set()

    def wait_second(self) -> bool:
        if not self._wait(self._signals.second_done):
            self.abort()
            return False
        if time.monotonic() >= self._deadline:
            self.abort()
            return False
        ok = self._result.get("second_ok") is True
        if not ok:
            self.abort()
        return ok

    def abort(self) -> None:
        self._signals.abort.set()
        self._signals.count_done.set()


def _scoped_negative(cur, org_id: str, graph_id: str) -> str | None:
    """One scoped existence read; returns the snapshot text on a clean negative."""
    from .record_projection import TENANT_GUC

    cur.execute(
        "SELECT NOT pg_is_in_recovery(), "
        "current_setting('transaction_isolation'), "
        f"current_setting('{TENANT_GUC}', true), "
        "pg_current_snapshot()::text, "
        "EXISTS (SELECT 1 FROM public.point "
        "WHERE org_id = %s AND graph_id = %s)",
        (org_id, graph_id),
    )
    row = cur.fetchone()
    if not isinstance(row, (tuple, list)) or len(row) != 5:
        return None
    is_primary, isolation, tenant, snapshot, present = row
    if is_primary is not True:
        return None
    if not isinstance(isolation, str) or isolation != "read committed":
        return None
    if not isinstance(tenant, str) or tenant != org_id:
        return None
    if not _valid_snapshot(snapshot):
        return None
    if present is not False:
        return None
    return snapshot


def _run_probe(signals: _Signals, result: dict, dsn: str, org_id: str,
               graph_id: str, deadline: float, permits) -> None:
    conn = None
    try:
        if signals.abort.is_set() or time.monotonic() >= deadline:
            return
        from . import record_projection, record_serve

        conn = record_serve.open_record(
            dsn, statement_timeout_ms=PROBE_STATEMENT_TIMEOUT_MS)
        if signals.abort.is_set() or time.monotonic() >= deadline:
            return
        cur = record_projection.scope_connection(conn, org_id)
        if signals.abort.is_set() or time.monotonic() >= deadline:
            return
        first = _scoped_negative(cur, org_id, graph_id)
        if first is None or time.monotonic() >= deadline:
            return
        result["first_ok"] = True
        signals.first_done.set()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if not signals.count_done.wait(timeout=remaining):
            return
        if signals.abort.is_set() or time.monotonic() >= deadline:
            return
        second = _scoped_negative(cur, org_id, graph_id)
        if (second is None or second != first
                or time.monotonic() >= deadline):
            return
        result["second_ok"] = True
    except BaseException:
        # Proof failure is uncertainty; never leak scope, DSN or snapshots.
        return
    finally:
        signals.first_done.set()
        signals.second_done.set()
        if conn is not None:
            # Existing pooled read path: close() returns the handle to the
            # pool, which resets a parked transaction at the next BORROW
            # (#9558). No commit and no extra rollback round trip on release.
            with contextlib.suppress(Exception):
                conn.close()
        permits.release()


def start_record_absence_probe(dsn: str, org_id: str, graph_id: str):
    """Admit and start one bounded probe, or return None when unavailable."""
    if not (isinstance(dsn, str) and dsn.strip()):
        return None
    if not (isinstance(org_id, str) and org_id
            and isinstance(graph_id, str) and graph_id):
        return None
    deadline = time.monotonic() + PROBE_BUDGET_S
    if not _PERMITS.acquire(blocking=False):
        return None
    signals = _Signals()
    result = {"first_ok": False, "second_ok": False}
    try:
        worker = threading.Thread(
            target=_run_probe,
            args=(signals, result, dsn, org_id, graph_id, deadline, _PERMITS),
            name="issue-insight-absence-probe",
            daemon=True,
        )
        worker.start()
    except BaseException:
        _PERMITS.release()
        return None
    return _Probe(deadline, signals, result)


def valid_positive_history(stats: object, repo_key: str) -> bool:
    """A coherent non-empty repository history is required to omit the search."""
    if not isinstance(stats, dict) or stats.get("repo") != repo_key:
        return False
    prior = stats.get("prior_issues")
    open_ = stats.get("open")
    if type(prior) is not int or type(open_) is not int:
        return False
    return prior > 0 and 0 <= open_ <= prior
