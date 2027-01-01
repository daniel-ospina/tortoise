"""Durable due-state scheduler for the hosted memory-consolidation worker.

#17643 (#16956, owner decision 28 Dec option A): the hosted loop used to
``await asyncio.sleep(86400)`` BEFORE its first pass, so a deploy/restart every
1-3 h meant the pass never ran (#16956 comment 8077339370: 20 lifetimes of
4320 s -> 0 attempts). This module replaces the sleep-first trigger with a
startup check plus a periodic check against durable Postgres schedule state:

* eligibility scope is retained from the old sweep — registered non-deleted
  orgs whose default graph exists (``_iter_registered_orgs`` + scheduler-local
  write-free ``GRAPH.LIST`` through ``_list_graph_names_write_free``, default
  graph resolved through ``default_graph_row_for`` so a promoted default opens
  the promoted graph);
* each eligible ``(org_id, graph_id)`` is claimed through the fenced,
  expiring claim RPCs from migration 20261229000000; missed windows coalesce
  into one claim and interrupted claims are retried after lease expiry;
* the scheduler is **observation-only**: a bounded, read-only probe with no
  memory links, no model calls, no customer messages and no applied-mode
  switch. Publication worker wiring is intentionally out of scope (#17643);
* scheduling outcomes are recorded separately from applied graph changes
  (observation always records ``applied=False``), and one graph's failure or
  stall never blocks another (per-graph guard, finite observation deadline,
  bounded retry backoff).
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import inspect
import logging
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import supabase_control as _sc

_logger = logging.getLogger(__name__)

POLL_ENV = "TORTOISE_MEMORY_CONSOLIDATION_POLL_S"
DEFAULT_POLL_SECONDS = 300.0
DEFAULT_CLAIM_TTL_SECONDS = 300
MAX_CLAIMS_PER_PASS = 500
#: Roster entries inspected per pass = 2 x claim budget by default: bounded
#: idle cost, while leaving room to skip not-due/leased leading rows.
DEFAULT_INSPECTION_FACTOR = 2

OBSERVATION_MODE = "observation"


@dataclass(frozen=True)
class EligibleGraph:
    """One eligible (tenant, default graph) pair from the roster."""

    org_id: str
    graph_id: str
    graph_namespace: str


@dataclass(frozen=True)
class Observation:
    """The classified result of one claimed graph pass.

    ``outcome`` is the SCHEDULING outcome (closed vocabulary). ``applied`` is
    kept as an explicit DB-outcome-vs-applied-changes distinction; the hosted
    scheduler is observation-only and always records ``applied=False``.
    """

    outcome: str
    error_class: str | None = None
    applied: bool = False


#: Legacy/deprecated env key name, kept so callers/tests can name the switch
#: that MUST NOT activate publication. The scheduler is observation-only and
#: never reads this key to choose a writing path.
MODE_ENV = "TORTOISE_MEMORY_CONSOLIDATION_MODE"

#: Finite deadline for one graph observation. A stuck graph read is recorded
#: as unavailable (bounded retry) and the sweep moves to the next graph; the
#: observation runs in a bounded daemon pool so repeated stalls cannot create
#: unbounded abandoned threads or late completions.
OBSERVATION_TIMEOUT_S = 15.0
OBSERVATION_MAX_WORKERS = 4


def consolidation_mode(env: dict[str, str] | None = None) -> str:
    """Always observation.

    The hosted scheduler is observation-only: the old
    ``TORTOISE_MEMORY_CONSOLIDATION_MODE`` env value (including ``applied``)
    cannot activate publication or any writing path.
    """
    del env
    return OBSERVATION_MODE


class _BoundedObservationPool:
    """Bounded daemon-thread runner for one observation at a time.

    At most ``max_workers`` observations can be in flight. A timed-out
    observation's daemon thread may finish later, but its result is IGNORED:
    the caller records the timeout outcome and never lets a late completion
    overwrite scheduling state. If every slot is occupied by permanently
    stuck reads, new submissions fail fast (pool_exhausted) rather than
    spawning unbounded threads.
    """

    def __init__(self, max_workers: int):
        self._slots = threading.BoundedSemaphore(max(1, int(max_workers)))

    def submit(self, fn):
        if not self._slots.acquire(blocking=False):
            raise RuntimeError("observation_pool_exhausted")
        future: concurrent.futures.Future = concurrent.futures.Future()
        if not future.set_running_or_notify_cancel():
            self._slots.release()
            return future

        def _run():
            try:
                result = fn()
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)
            finally:
                self._slots.release()

        thread = threading.Thread(
            target=_run, name="consolidation-observation", daemon=True)
        try:
            thread.start()
        except Exception:
            self._slots.release()
            raise
        return future


_OBSERVATION_POOL = _BoundedObservationPool(OBSERVATION_MAX_WORKERS)
_OBSERVATION_TIMEOUT_CTX: contextvars.ContextVar[float | None] = (
    contextvars.ContextVar("memory_consolidation_observation_timeout", default=None))


@dataclass(frozen=True)
class _ObservationBudget:
    deadline: float
    cancel: threading.Event


class _ObservationCancelled(BaseException):
    """Cooperative expiry signal that broad ``except Exception`` must not swallow."""


_OBSERVATION_BUDGET_CTX: contextvars.ContextVar[_ObservationBudget | None] = (
    contextvars.ContextVar("memory_consolidation_observation_budget", default=None))


def _remaining_budget_ms(
        deadline: float | None, cancel: threading.Event | None) -> int | None:
    if cancel is not None and cancel.is_set():
        raise _ObservationCancelled("observation cancelled")
    if deadline is None:
        return None
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        raise _ObservationCancelled("observation deadline expired")
    return remaining_ms


def _raise_if_observation_cancelled() -> None:
    budget = _OBSERVATION_BUDGET_CTX.get()
    if budget is not None:
        _remaining_budget_ms(budget.deadline, budget.cancel)


def _consume_future_exception(future: concurrent.futures.Future) -> None:
    with contextlib.suppress(BaseException):
        if not future.cancelled():
            future.exception()


def poll_interval_s(window_seconds: int, env: dict[str, str] | None = None) -> float:
    """Seconds between due-state checks (never longer than the window)."""
    raw = str((env if env is not None else os.environ).get(POLL_ENV, "") or "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_POLL_SECONDS
    except ValueError:
        value = DEFAULT_POLL_SECONDS
    if value <= 0:
        value = DEFAULT_POLL_SECONDS
    return max(1.0, min(value, float(max(1, int(window_seconds)))))


def retry_delay_s(attempt: int, window_seconds: int) -> int:
    """Bounded retry backoff for failed/unavailable graph passes."""
    exp = max(0, min(int(attempt) - 1, 20))
    return int(min(int(window_seconds), 60 * (2 ** exp)))


def _sweep_window_s(env: dict[str, str] | None = None) -> int:
    """The daily window in seconds, clamped to the SQL-validated range.

    ``TORTOISE_MEMORY_CONSOLIDATION_INTERVAL_S`` accepts any positive int in
    ``memory_consolidation.sweep_interval_s``; an out-of-range value (e.g. 30)
    would otherwise make every claim raise ValueError and disable the sweep.
    """
    from .memory_consolidation import sweep_interval_s

    if env is not None:
        raw = str(env.get("TORTOISE_MEMORY_CONSOLIDATION_INTERVAL_S", "") or "")
        try:
            value = int(raw) if raw.strip() else 0
        except ValueError:
            value = 0
        value = value if value > 0 else 86400
    else:
        value = int(sweep_interval_s())
    return max(60, min(2678400, int(value)))


def _ref_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now if now.tzinfo else now.replace(tzinfo=UTC)


def _worker_id(worker_id: str | None) -> str:
    if worker_id:
        return worker_id
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def load_eligible_roster(
    cp,
    *,
    org_iter=None,
    listed_graphs=None,
) -> tuple[list[EligibleGraph], dict]:
    """Join registered organizations to listed, active default graphs.

    Read defaults in pages. The claim and observer still verify identity
    before processing a graph, including when the default has changed.
    """
    meta: dict[str, object] = {
        "reason": None,
        "orgs": 0,
        "skipped": [],
    }
    hosted = None
    if org_iter is None or listed_graphs is None:
        from . import hosted_api as _hosted

        hosted = _hosted
        if listed_graphs is None:
            listed_graphs = _list_graph_names_write_free

    listed = listed_graphs()
    if listed is None:
        meta["reason"] = "graph_probe_failed"
        _logger.warning(
            "memory consolidation sweep skipped: registry graph probe failed")
        return [], meta

    if org_iter is None:
        # require_complete=True tells the sweep whether the fleet walk was
        # truncated/unavailable; the best-effort pass still processes what it
        # returned (existing scope) while the meta records the incompleteness
        # instead of reporting a normal run.
        strict = hosted._iter_registered_orgs(require_complete=True)
        if strict is None:
            orgs = hosted._iter_registered_orgs()
            meta["reason"] = "org_enumeration_incomplete"
        else:
            orgs = strict
    else:
        orgs = org_iter()
    if orgs is None:
        meta["reason"] = "org_enumeration_unavailable"
        return [], meta
    meta["orgs"] = len(orgs)

    try:
        rows, complete = cp.query_all(
            "graphs", select=["id", "org_id", "namespace"],
            filters=[("kind", "eq", "default"), ("status", "eq", "active"),
                     ("deleted_at", "is", None)],
            cursor="id")
    except Exception as exc:
        meta["reason"] = "default_graph_read_failed"
        meta["error_class"] = type(exc).__name__
        _logger.warning("memory consolidation default graph lookup failed: %s", exc)
        return [], meta
    if not complete:
        meta["reason"] = "default_graph_enumeration_incomplete"
    defaults = {row["org_id"]: row for row in rows if row.get("org_id")}
    eligible: list[EligibleGraph] = []
    skipped: list[dict] = meta["skipped"]  # type: ignore[assignment]
    for org in orgs:
        org_id = str(org.get("org_id") or "")
        if not org_id:
            skipped.append({"org_id": "", "reason": "missing_org_id"})
            continue
        if org.get("deleted_at") is not None:
            skipped.append({"org_id": org_id, "reason": "org_deleted"})
            continue
        row = defaults.get(org_id)
        graph_id = str((row or {}).get("id") or "")
        namespace = str((row or {}).get("namespace") or "")
        if not graph_id or not namespace:
            skipped.append({"org_id": org_id, "reason": "no_default_graph"})
            continue
        if namespace not in listed:
            skipped.append({"org_id": org_id, "reason": "graph_not_listed"})
            continue
        eligible.append(EligibleGraph(
            org_id=org_id, graph_id=graph_id, graph_namespace=namespace))
    return eligible, meta


class _ProjectionShim:
    """Minimal SDK-shaped adapter for the read helpers (no writes possible)."""

    def __init__(self, proj):
        self._proj = proj

    def _get_proj(self):
        return self._proj

    def close(self):
        return None


def _open_write_free_projection(graph_namespace: str):
    """A projection whose OPEN and construction cannot write or mint a graph.

    ``FalkorProjection.__init__``/``from_uri`` run ``_ensure_indexes()`` schema
    DDL (and the open-time health probe) unless BOTH flags are passed; either
    one alone still creates a missing graph (#11113/#11112). Observation must
    issue no graph writes, so it opens the exact listed namespace through the
    proven write-free pair ``skip_health_check=True, ensure_indexes=False``
    (same pair as tools/graph_topology_census.py and the purge census).
    """
    from .projection import FalkorProjection

    db_uri = os.environ.get("TORTOISE_DB_URI")
    if db_uri:
        return FalkorProjection.from_uri(
            db_uri, graph_name=graph_namespace,
            skip_health_check=True, ensure_indexes=False)
    from .hosted_api import _resolve_embedded_db_path

    return FalkorProjection(
        path=_resolve_embedded_db_path(), graph_name=graph_namespace,
        skip_health_check=True, ensure_indexes=False)


def _list_graph_names_write_free() -> set[str] | None:
    """GRAPH.LIST through a write-free projection — never mints a graph.

    #17645 review: the hosted registry probe (``_registry_existing_graphs``)
    constructs an ordinary SDK/projection on cold boot and can materialize
    ``registry_tortoise`` even with no tenants. Listing only needs GRAPH.LIST,
    so it uses the same write-free projection pair (skip_health_check=True,
    ensure_indexes=False) as observation and closes the handle safely.
    Returns None on failure (caller reports graph_probe_failed).
    """
    proj = None
    try:
        # graph_name is immaterial to GRAPH.LIST and the open is write-free.
        proj = _open_write_free_projection("tortoise")
        return set(proj.db.list_graphs() or [])
    except Exception as exc:  #  - probe failure, never a silent empty list
        _logger.warning(
            "memory consolidation write-free graph listing failed: %s", exc)
        return None
    finally:
        if proj is not None:
            with contextlib.suppress(Exception):
                proj.close()


class _BudgetedRows:
    """Result rows that check the observation deadline during iteration."""

    __slots__ = ("_cancel", "_deadline", "_rows")

    def __init__(self, rows, deadline: float | None,
                 cancel: threading.Event | None):
        self._rows = () if rows is None else rows
        self._deadline = deadline
        self._cancel = cancel

    def __iter__(self):
        for row in self._rows:
            _remaining_budget_ms(self._deadline, self._cancel)
            yield row

    def __getitem__(self, index):
        _remaining_budget_ms(self._deadline, self._cancel)
        return self._rows[index]

    def __len__(self):
        return len(self._rows)

    def __bool__(self):
        return bool(self._rows)


class _BudgetedResult:
    """Wrap a graph query result so its rows stop on observation expiry."""

    __slots__ = ("_result", "_rows")

    def __init__(self, result, deadline: float | None,
                 cancel: threading.Event | None):
        self._result = result
        self._rows = _BudgetedRows(
            getattr(result, "result_set", ()), deadline, cancel)

    @property
    def result_set(self):
        return self._rows

    def __getattr__(self, name):
        return getattr(self._result, name)


class _TimedGraph:
    """Forward ro_query with the remaining observation budget as server timeout."""

    def __init__(self, inner, timeout_ms: int, *,
                 deadline: float | None = None,
                 cancel: threading.Event | None = None):
        self._inner = inner
        self._timeout_ms = max(1, min(600_000, int(timeout_ms)))
        self._deadline = deadline
        self._cancel = cancel
        accepts = False
        try:
            params = inspect.signature(inner.ro_query).parameters
            accepts = "timeout" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (AttributeError, TypeError, ValueError):
            accepts = False
        self._accepts_timeout = accepts

    def _chosen_timeout_ms(self, timeout) -> int:
        chosen = self._timeout_ms if timeout is None else max(1, int(timeout))
        remaining_ms = _remaining_budget_ms(self._deadline, self._cancel)
        if remaining_ms is not None:
            chosen = min(chosen, remaining_ms)
        return max(1, min(600_000, chosen))

    def ro_query(self, cypher, params=None, timeout=None):
        chosen = self._chosen_timeout_ms(timeout)
        if self._accepts_timeout:
            result = self._inner.ro_query(
                cypher, params=params, timeout=chosen)
        else:
            result = self._inner.ro_query(cypher, params=params)
        if self._deadline is None and self._cancel is None:
            return result
        return _BudgetedResult(result, self._deadline, self._cancel)


class _TimedObservationProjection:
    def __init__(self, inner, timeout_ms: int, *,
                 deadline: float | None = None,
                 cancel: threading.Event | None = None):
        self._inner = inner
        if deadline is None:
            deadline = time.monotonic() + max(
                1, min(600_000, int(timeout_ms))) / 1000.0
        self.g = _TimedGraph(
            inner.g, timeout_ms, deadline=deadline, cancel=cancel)

    def close(self):
        return None


def _graph_identity_guard(cp, graph: EligibleGraph) -> Observation | None:
    """Revalidate active org + active nondeleted default identity immediately
    before opening a graph. Returns a non-success Observation when the org or
    graph is soft-deleted/demoted/moved or the control-plane read fails."""
    try:
        org_rows = cp.query(
            "organizations", select=["id", "deleted_at"],
            filters=[("id", "eq", graph.org_id)])
    except Exception as exc:  #  - control-plane unavailable
        return Observation(
            "unavailable", f"identity_read_{type(exc).__name__}")
    if not org_rows or org_rows[0].get("deleted_at") is not None:
        return Observation("unavailable", "org_not_active")
    try:
        current, unreadable = _sc._default_graph_row_with_status(
            cp, graph.org_id, include_deleted_at=True)
    except Exception as exc:  #  - control-plane unavailable
        return Observation(
            "unavailable", f"identity_read_{type(exc).__name__}")
    if unreadable:
        return Observation("unavailable", "identity_read_failed")
    if current is None:
        return Observation("unavailable", "graph_not_active")
    if current.get("deleted_at") is not None:
        return Observation("unavailable", "graph_not_active")
    if (current.get("id") != graph.graph_id
            or current.get("namespace") != graph.graph_namespace):
        return Observation("identity_changed", "default_graph_changed")
    return None


def observe_graph_readonly(
    graph: EligibleGraph, now: datetime, cp,
) -> Observation:
    """Read-only observation probe: no graph writes, model calls or messages.

    Opens the graph only when it is listed (pin-4: a read must never mint a
    graph), revalidates active org + active nondeleted default graph identity,
    then reads the monthly budget state and spine/claim counts through a
    write-free projection (``skip_health_check=True, ensure_indexes=False``)
    and ``ro_query`` only. Under the scheduler's finite observation deadline,
    queries also receive an explicit timeout when the projection supports it.
    Outcome vocabulary is the closed set in ``MEMORY_CONSOLIDATION_OUTCOMES``.
    """
    from .memory_consolidation import (
        ConsolidationBudget,
        _read_monthly_spend_usd,
        measure_spine_connectedness,
    )

    _raise_if_observation_cancelled()
    listed = _list_graph_names_write_free()
    if listed is None:
        return Observation("unavailable", "graph_probe_failed")
    if graph.graph_namespace not in listed:
        return Observation("unavailable", "graph_not_listed")

    _raise_if_observation_cancelled()
    guard = _graph_identity_guard(cp, graph)
    if guard is not None:
        return guard
    _raise_if_observation_cancelled()

    proj = None
    try:
        # Exact listed namespace on a WRITE-FREE projection: construction does
        # not run schema DDL / health probe, so observation issues no graph
        # writes and cannot materialize a graph.
        proj = _open_write_free_projection(graph.graph_namespace)
        read_proj = proj
        deadline_s = _OBSERVATION_TIMEOUT_CTX.get()
        budget = _OBSERVATION_BUDGET_CTX.get()
        if budget is not None:
            timeout_ms = max(
                1, min(600_000, int(float(deadline_s) * 1000))
                if deadline_s is not None and float(deadline_s) > 0
                else max(1, int((budget.deadline - time.monotonic()) * 1000)))
            read_proj = _TimedObservationProjection(
                proj, timeout_ms,
                deadline=budget.deadline, cancel=budget.cancel)
        elif deadline_s is not None and float(deadline_s) > 0:
            timeout_ms = max(1, min(600_000, int(float(deadline_s) * 1000)))
            read_proj = _TimedObservationProjection(proj, timeout_ms)
        spend = _read_monthly_spend_usd(read_proj, now)
        connectedness = measure_spine_connectedness(_ProjectionShim(read_proj))
    except Exception as exc:  #  - graph unavailable / probe failed
        _logger.warning(
            "memory consolidation observation unavailable for %s/%s: %s",
            graph.org_id, graph.graph_id, exc)
        return Observation("failed", type(exc).__name__)
    finally:
        if proj is not None:
            with contextlib.suppress(Exception):
                proj.close()

    if spend >= ConsolidationBudget().monthly_cost_cap_usd:
        return Observation("capped")
    if int(connectedness.get("spine_node_count") or 0) == 0 and int(
            connectedness.get("total_claims") or 0) == 0:
        return Observation("completed_empty")
    return Observation("completed_observed")


LEASE_MAX_RENEWALS = 6


def _lease_heartbeat(
    cp, graph: EligibleGraph, claim_token: str, *, worker_id: str,
    window_seconds: int, ttl_seconds: int,
    renew_interval_s: float | None = None,
    max_renewals: int = LEASE_MAX_RENEWALS,
):
    """Run a claimed graph's observation while renewing its lease every ttl/3.

    The fence only rejects a REPLACED worker's completion; a pass longer than
    the TTL must keep its lease live so another worker cannot take over the
    same graph concurrently. Renewal is skipped when the caller passes a
    deterministic fixed clock (``now`` given) so tests stay deterministic.
    Production renewal sends NO p_now: SQL samples clock_timestamp() after
    its row lock, so a delayed heartbeat cannot revive/reacquire an expired
    claim.
    """
    stop = threading.Event()
    interval = (max(0.01, float(renew_interval_s))
                if renew_interval_s is not None
                else max(1.0, float(ttl_seconds) / 3.0))

    def _beat():
        # Bounded renewals (not forever): a hung pass stops extending its lease
        # so takeover/overdue can fire instead of hiding the graph behind a
        # permanently live lease. Production sends no client clock: the SQL
        # renewal branch samples clock_timestamp() after its row lock.
        for _ in range(max(0, int(max_renewals))):
            if stop.wait(interval):
                return
            try:
                renewed = _sc.memory_consolidation_window_claim(
                    cp,
                    org_id=graph.org_id,
                    graph_id=graph.graph_id,
                    graph_namespace=graph.graph_namespace,
                    worker_id=worker_id,
                    claim_token=claim_token,
                    ttl_seconds=ttl_seconds,
                    window_seconds=window_seconds,
                    renew_only=True,
                )
                if not renewed.get("claimed"):
                    _logger.warning(
                        "memory consolidation lease renewal refused for %s/%s: %s",
                        graph.org_id, graph.graph_id, renewed.get("reason"))
                    return
            except Exception as exc:
                _logger.warning(
                    "memory consolidation lease renewal failed for %s/%s: %s",
                    graph.org_id, graph.graph_id, exc)

    return stop, _beat


def _read_sweep_cursor(cp, summary: dict) -> tuple[str | None, str | None]:
    """Read the durable fair-progress cursor, recording read failures visibly."""
    cursor_info: dict = {
        "read": {"after_org_id": None, "after_graph_id": None},
        "advance": None,
    }
    summary["cursor"] = cursor_info
    try:
        org_id, graph_id = _sc.memory_consolidation_sweep_cursor_read(cp)
    except Exception as exc:  #  - visibility, fall back to start
        cursor_info["read_error"] = type(exc).__name__
        _logger.warning(
            "memory consolidation sweep cursor read failed (starting from "
            "roster start this pass): %s", exc)
        return None, None
    cursor_info["read"] = {"after_org_id": org_id, "after_graph_id": graph_id}
    return org_id, graph_id


def _rotate_roster(
    eligible: list[EligibleGraph],
    cursor_org: str | None,
    cursor_graph: str | None,
) -> list[EligibleGraph]:
    """Deterministic (org_id, graph_id) roster rotated to start AFTER the cursor.

    The durable cursor is the last INSPECTED key, so every pass starts at the
    next key and wraps once around the roster. This is what makes a bounded
    per-poll inspection budget fair across polls AND restarts: no graph can be
    starved behind not-due / leased / failed leading rows.
    """
    roster = sorted(eligible, key=lambda g: (g.org_id, g.graph_id))
    if cursor_org is None or cursor_graph is None:
        return roster
    cursor_key = (str(cursor_org), str(cursor_graph))
    for idx, graph in enumerate(roster):
        if (graph.org_id, graph.graph_id) > cursor_key:
            return roster[idx:] + roster[:idx]
    return roster


def _run_observation_bounded(
    observer, graph: EligibleGraph, step_now: datetime, cp, timeout_s: float,
) -> Observation:
    """Run one observation with a finite deadline in the bounded daemon pool.

    A timeout returns ``unavailable/observation_timeout`` and the late result
    is IGNORED (its future has no completion side effect), so the sweep moves
    to the next graph with no late state overwrite and no unbounded threads.
    """
    timeout_s = max(0.0, float(timeout_s))
    deadline = time.monotonic() + timeout_s
    cancel = threading.Event()
    budget = _ObservationBudget(deadline=deadline, cancel=cancel)

    def _call():
        timeout_token = _OBSERVATION_TIMEOUT_CTX.set(timeout_s)
        budget_token = _OBSERVATION_BUDGET_CTX.set(budget)
        try:
            return observer(graph, step_now, cp)
        finally:
            _OBSERVATION_BUDGET_CTX.reset(budget_token)
            _OBSERVATION_TIMEOUT_CTX.reset(timeout_token)

    try:
        future = _OBSERVATION_POOL.submit(_call)
    except RuntimeError:
        return Observation("unavailable", "observation_pool_exhausted")
    remaining = max(0.0, deadline - time.monotonic())
    done, _ = concurrent.futures.wait([future], timeout=remaining)
    if not done:
        cancel.set()
        future.add_done_callback(_consume_future_exception)
        return Observation("unavailable", "observation_timeout")
    try:
        result = future.result()
    except _ObservationCancelled:
        return Observation("unavailable", "observation_timeout")
    except Exception as exc:  #  - per-graph guard
        return Observation("failed", type(exc).__name__)
    return result if isinstance(result, Observation) else Observation(
        "failed", "invalid_observation_result")


def run_due_sweep(
    *,
    now: datetime | None = None,
    worker_id: str | None = None,
    cp=None,
    mode: str | None = None,
    window_seconds: int | None = None,
    claim_ttl_seconds: int = DEFAULT_CLAIM_TTL_SECONDS,
    max_claims: int = MAX_CLAIMS_PER_PASS,
    max_inspections: int | None = None,
    observation_timeout_s: float | None = None,
    env: dict[str, str] | None = None,
    roster=None,
    observe=None,
) -> dict:
    """One due-state sweep over the eligible roster (startup or periodic).

    Bounded and fair: a pass inspects at most ``max_inspections`` roster
    entries (default 2 x ``max_claims``) and makes at most ``max_claims``
    actual claims; the durable cursor (``advance_memory_consolidation_sweep_cursor``)
    rotates the next pass to start strictly after the last INSPECTED key, so
    a stable roster progresses even when a leading graph is not due,
    leased or failed. ``inspected`` and ``claimed_count`` are reported
    separately; ``deferred`` is the unscanned remainder.

    Independent coverage and the accountable overdue action run FIRST, before
    the registry roster lookup/enumeration and before any catch-up work can
    overwrite last_outcome evidence. If time advances across the overdue
    threshold during enumeration, a fresh-clock check at claim time preserves
    the overdue action before the claim's blocking work/outcome.

    Never raises for one graph: a claim/observe/complete failure is recorded
    as that graph's outcome and the sweep continues to the others. This
    scheduler is OBSERVATION-ONLY: mode/env/`mode='applied'` cannot activate a
    writing worker. Returns a JSON-friendly summary and performs NO graph
    writes, NO model calls and sends NO customer messages.
    """
    del mode  # observation-only: supplied mode can never activate writes
    active_mode = OBSERVATION_MODE
    deterministic = now is not None
    obs_timeout = (OBSERVATION_TIMEOUT_S if observation_timeout_s is None
                   else float(observation_timeout_s))
    obs_timeout = max(0.01, min(3600.0, obs_timeout))
    window = int(window_seconds if window_seconds is not None
                 else _sweep_window_s(env))
    window = max(60, min(2678400, window))
    worker = _worker_id(worker_id)

    if cp is None:
        if not _sc.is_supabase_enabled():
            return {
                "scheduler": "supabase_disabled",
                "mode": active_mode,
                "eligible": 0,
                "claims": {},
                "outcomes": {},
                "graphs": [],
                "errors": 0,
            }
        cp = _sc.get_control_plane()

    owner_name = accountable_owner(env)
    # #17644/#17645: independent coverage + overdue action BEFORE the registry
    # roster lookup / any blocking sweep work. Enumeration can take seconds; a
    # sweep that started just before the overdue threshold must not let a
    # later success overwrite the missed-window evidence.
    pre_now = _ref_now(now)
    pre_coverage = observation_window_report(
        cp, now=(pre_now if deterministic else None),
        window_seconds=window, owner=owner_name)
    pre_action = run_overdue_action(
        pre_coverage, cp=cp, now=(pre_now if deterministic else None))
    ref_now = pre_now

    if roster is None:
        eligible, roster_meta = load_eligible_roster(cp)
    elif callable(roster):
        eligible, roster_meta = roster(cp)
    else:
        eligible, roster_meta = roster, {}
    # Deterministic order is REQUIRED for a stable durable cursor: the same
    # (org_id, graph_id) key means the same position on every poll and restart.
    eligible = sorted(eligible, key=lambda g: (g.org_id, g.graph_id))

    claim_budget = max(0, int(max_claims))
    inspection_budget = (
        max(0, int(max_inspections)) if max_inspections is not None
        else max(1, claim_budget) * DEFAULT_INSPECTION_FACTOR
    )
    if claim_budget == 0:
        inspection_budget = 0

    observer = observe or observe_graph_readonly
    summary: dict[str, object] = {
        "scheduler": "ran",
        "mode": active_mode,
        "now": ref_now.isoformat(),
        "window_seconds": window,
        "worker_id": worker,
        "eligible": len(eligible),
        "inspected": 0,
        "claimed_count": 0,
        "deferred": 0,
        "claim_budget": claim_budget,
        "inspection_budget": inspection_budget,
        "roster": roster_meta,
        "claims": {},
        "outcomes": {},
        "graphs": [],
        "errors": 0,
        "applied": False,
    }
    claims: dict[str, int] = summary["claims"]  # type: ignore[assignment]
    outcomes: dict[str, int] = summary["outcomes"]  # type: ignore[assignment]
    entries: list[dict] = summary["graphs"]  # type: ignore[assignment]

    cursor_org, cursor_graph = _read_sweep_cursor(cp, summary)
    cursor_expected_org, cursor_expected_graph = cursor_org, cursor_graph
    cursor_info: dict = summary["cursor"]  # type: ignore[assignment]
    cursor_info["checkpoints"] = 0
    cursor_read_failed = "read_error" in cursor_info
    cursor_recovered = not cursor_read_failed
    ordered = _rotate_roster(eligible, cursor_org, cursor_graph)
    inspected = 0
    claimed_count = 0
    mid_actions: list[dict] = []

    def _checkpoint(graph: EligibleGraph, step_now: datetime) -> bool:
        """Persist the cursor BEFORE any blocking claim/observe/complete work.

        Returns False when the walk is STALE: another worker moved the cursor
        past our read, so this pass's ordered traversal is no longer valid.
        In that case the caller stops inspecting immediately — a stale walk
        must never keep checkpointing (the next graph in the stale order could
        roll the winner's cursor backwards from E to C).

        A pass interrupted inside one graph's observation (deploy, OOM, hang)
        must not restart at the same graph forever: the durable cursor already
        names the graph being worked, so the next pass starts strictly after
        it and reaches the rest of the roster (bounded rotation preserved).
        """
        nonlocal cursor_expected_org, cursor_expected_graph
        try:
            receipt = _sc.memory_consolidation_sweep_cursor_advance(
                cp,
                after_org_id=graph.org_id,
                after_graph_id=graph.graph_id,
                expected_org_id=cursor_expected_org,
                expected_graph_id=cursor_expected_graph,
                now=(step_now if deterministic else None),
            )
        except Exception as exc:  # progress still bounded; recorded visibly
            receipt = {"advanced": False,
                       "reason": f"cursor_advance_error:{type(exc).__name__}"}
            summary["errors"] = int(summary["errors"]) + 1
            _logger.warning(
                "memory consolidation sweep cursor checkpoint failed for "
                "%s/%s: %s", graph.org_id, graph.graph_id, exc)
        cursor_info["advance"] = receipt
        cursor_info["checkpoints"] = int(cursor_info["checkpoints"]) + 1
        if receipt.get("reason") == "cursor_moved":
            # Stale walk: stop here and do NOT adopt/advance the winner's
            # cursor with stale-order keys; the next pass recomputes traversal
            # from the durable cursor.
            cursor_info["conflict"] = receipt
            return False
        cur_o = receipt.get("after_org_id")
        cur_g = receipt.get("after_graph_id")
        if receipt.get("advanced") or receipt.get("reason") == "unchanged":
            if isinstance(cur_o, str) and isinstance(cur_g, str):
                cursor_expected_org, cursor_expected_graph = cur_o, cur_g
            elif receipt.get("advanced"):
                cursor_expected_org, cursor_expected_graph = (
                    graph.org_id, graph.graph_id)
        return True

    # A complete snapshot can rule out work until its recorded deadline.
    # Never grant work from the snapshot, or skip an unfamiliar identity.
    pre_entries: dict[tuple[str, str, str], dict] = {}
    if pre_coverage.get("coverage_known"):
        for e in pre_coverage.get("entries") or []:
            pre_entries[(str(e.get("org_id") or ""),
                         str(e.get("graph_id") or ""),
                         str(e.get("graph_namespace") or ""))] = e
    deadlines = {
        EligibleGraph(e["org_id"], e["graph_id"], e["graph_namespace"]):
            _parse_iso_dt(e["due_at"])
        for e in pre_coverage["entries"] if e["scheduled"] and e["due_at"]
    } if pre_coverage["coverage_known"] else {}

    def _maybe_mid_overdue(graph: EligibleGraph, at_now: datetime) -> None:
        """Fresh-clock overdue check at claim time.

        If the sweep started before the overdue threshold and enumeration (or
        a slow pass) crossed it, the pre-sweep action saw "not overdue". This
        check runs BEFORE the blocking claim/observation/worker work and the
        later success can overwrite the missed window; the durable flag RPC
        still enforces due+window and live-lease rules, so a lease held by
        another worker returns lease_held (no false alert).
        """
        if not pre_coverage.get("coverage_known"):
            return
        entry = pre_entries.get(
            (graph.org_id, graph.graph_id, graph.graph_namespace))
        if entry is None or entry.get("overdue"):
            return
        if entry.get("bucket") not in ("unknown", "failed", "capped"):
            return
        # The pre-sweep snapshot's lease_live and local overdue_after are NOT
        # authoritative at claim time. Compare raw lease expiry against the
        # fresh clock for non-scheduled rows, and for a scheduled row let the
        # durable flag RPC revalidate lease expiry + due+window AFTER locking
        # the schedule row (its production clock is sampled post-lock), even
        # when the local clock is still before the threshold: if the RPC waits
        # on a row lock through the threshold it still preserves the missed
        # window before the claim/observation can overwrite it.
        lease_expires = _parse_iso_dt(entry.get("lease_expires_at"))
        if not entry.get("scheduled"):
            if lease_expires is not None and lease_expires > at_now:
                return
            overdue_after = _parse_iso_dt(entry.get("overdue_after"))
            if overdue_after is None or at_now < overdue_after:
                return
        updated = dict(entry)
        updated.update({
            "overdue": True,
            "owner": owner_name,
            "next_retry_at": _next_retry_at_iso(
                _parse_iso_dt(entry.get("due_at")), at_now),
        })
        report = {
            "window_start": (at_now - timedelta(seconds=window)).isoformat(),
            "window_end": at_now.isoformat(),
            "window_seconds": window,
            "owner": owner_name,
            "coverage_known": True,
            "roster_complete": bool(pre_coverage.get("roster_complete", True)),
            "overdue": [updated],
            "entries": [updated],
        }
        act = run_overdue_action(
            report, cp=cp, now=(at_now if deterministic else None))
        if act.get("actioned"):
            mid_actions.append(act)
            summary["overdue_action_mid"] = act

    loop_state = {"idx": 0}

    def _recover_cursor_from_conflict() -> bool:
        """Bounded recovery ONLY after a failed cursor read.

        The read failed so the walk started at roster head; the first
        checkpoint returned the durable position as cursor_moved. Recompute
        the walk from that returned position (one recovery, no stale
        advancement). A later conflict is a genuine stale walk and stops.
        """
        nonlocal cursor_expected_org, cursor_expected_graph, ordered
        nonlocal cursor_read_failed, cursor_recovered
        conflict = cursor_info.get("conflict") or {}
        cur_o = conflict.get("after_org_id")
        cur_g = conflict.get("after_graph_id")
        if not (isinstance(cur_o, str) and isinstance(cur_g, str)):
            return False
        cursor_expected_org, cursor_expected_graph = cur_o, cur_g
        ordered = _rotate_roster(eligible, cur_o, cur_g)
        cursor_info["recovered_from"] = {
            "after_org_id": cur_o, "after_graph_id": cur_g}
        cursor_read_failed = False
        cursor_recovered = True
        loop_state["idx"] = 0
        return True

    while (inspected < inspection_budget and claimed_count < claim_budget
           and loop_state["idx"] < len(ordered)):
        graph = ordered[loop_state["idx"]]
        loop_state["idx"] += 1
        last_in_budget = (
            inspected + 1 >= min(len(ordered), inspection_budget))
        # A fixed caller clock stays constant; production (now=None) reads the
        # wall clock PER GRAPH so a long sweep does not hand later graphs a
        # lease that expired before the claim was even issued.
        step_now = _ref_now(now)
        due_at = deadlines.get(graph)
        if due_at is not None and step_now < due_at:
            # Coalesce consecutive idle checkpoints. The next attempted
            # claim advances the cursor before blocking. If we reach the end
            # of the inspection budget first, persist the last idle key.
            if last_in_budget and not _checkpoint(graph, step_now):
                if (cursor_read_failed and not cursor_recovered
                        and _recover_cursor_from_conflict()):
                    continue
                break
            inspected += 1
            claims["not_due"] = claims.get("not_due", 0) + 1
            entries.append({
                "org_id": graph.org_id, "graph_id": graph.graph_id,
                "graph_namespace": graph.graph_namespace,
                "claimed": False, "reason": "not_due",
            })
            continue
        # Checkpoint BEFORE the blocking claim/observation/worker work: an
        # interruption inside this graph cannot pin every future restart here.
        # A cursor_moved conflict means this walk is stale — stop inspecting
        # (never checkpoint stale C after a winner advanced to E).
        if not _checkpoint(graph, step_now):
            if (cursor_read_failed and not cursor_recovered
                    and _recover_cursor_from_conflict()):
                continue
            break
        inspected += 1
        # Preserve overdue evidence if the threshold crossed after the
        # pre-sweep report (enumeration/slow pass), before blocking work.
        _maybe_mid_overdue(graph, step_now)
        claim_token = uuid.uuid4().hex
        try:
            claim = _sc.memory_consolidation_window_claim(
                cp,
                org_id=graph.org_id,
                graph_id=graph.graph_id,
                graph_namespace=graph.graph_namespace,
                worker_id=worker,
                claim_token=claim_token,
                ttl_seconds=claim_ttl_seconds,
                window_seconds=window,
                now=(step_now if deterministic else None),
            )
        except Exception as exc:
            summary["errors"] = int(summary["errors"]) + 1
            entries.append({
                "org_id": graph.org_id,
                "graph_id": graph.graph_id,
                "graph_namespace": graph.graph_namespace,
                "claimed": False,
                "reason": "claim_error",
                "error_class": type(exc).__name__,
            })
            continue

        if not claim.get("claimed"):
            reason = str(claim.get("reason") or "claim_refused")
            claims[reason] = claims.get(reason, 0) + 1
            entries.append({
                "org_id": graph.org_id,
                "graph_id": graph.graph_id,
                "graph_namespace": graph.graph_namespace,
                "claimed": False,
                "reason": reason,
            })
            continue

        claimed_count += 1
        attempt = int(claim.get("attempt") or 1)
        coalesced = int(claim.get("coalesced_windows") or 0)
        stop_beat = None
        beat_thread = None
        if now is None:
            stop_beat, beat_fn = _lease_heartbeat(
                cp, graph, claim_token, worker_id=worker,
                window_seconds=window, ttl_seconds=claim_ttl_seconds)
            beat_thread = threading.Thread(
                target=beat_fn, name="consolidation-lease-heartbeat", daemon=True)
            beat_thread.start()
        try:
            obs = _run_observation_bounded(
                observer, graph, step_now, cp, obs_timeout)
        finally:
            if stop_beat is not None:
                stop_beat.set()
                if beat_thread is not None:
                    beat_thread.join(timeout=2.0)
        outcome = str(obs.outcome)
        retry_seconds: int | None = None
        if outcome in ("failed", "unavailable"):
            retry_seconds = retry_delay_s(attempt, window)
        elif outcome in ("identity_changed", "skipped"):
            retry_seconds = window
        # Observation-only: applied changes are ALWAYS false. The DB scheduling
        # outcome still records last_applied=false separately from the outcome.
        completion: dict = {}
        # Deterministic tests may supply a fixed clock; production sends NO
        # p_now so SQL samples clock_timestamp() after its row lock.
        complete_now = _ref_now(now) if deterministic else None
        try:
            completion = _sc.memory_consolidation_window_complete(
                cp,
                org_id=graph.org_id,
                graph_id=graph.graph_id,
                graph_namespace=graph.graph_namespace,
                claim_token=claim_token,
                outcome=outcome,
                error_class=obs.error_class,
                window_seconds=window,
                retry_seconds=retry_seconds,
                applied=False,
                now=complete_now,
            )
        except Exception as exc:
            summary["errors"] = int(summary["errors"]) + 1
            completion = {"completed": False, "reason": "complete_error",
                          "error_class": type(exc).__name__}
        if not completion.get("completed"):
            outcomes["completion_refused"] = outcomes.get("completion_refused", 0) + 1
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        entries.append({
            "org_id": graph.org_id,
            "graph_id": graph.graph_id,
            "graph_namespace": graph.graph_namespace,
            "claimed": True,
            "attempt": attempt,
            "coalesced_windows": coalesced,
            "outcome": outcome,
            "error_class": obs.error_class,
            "completed": bool(completion.get("completed")),
            "completion_reason": completion.get("reason"),
            "next_due_at": completion.get("next_due_at"),
            "retry_seconds": retry_seconds,
            "applied": False,
        })

    if entries or summary["errors"]:
        _logger.info(
            "memory consolidation sweep mode=%s eligible=%d outcomes=%s "
            "claims=%s errors=%d",
            active_mode, len(eligible), outcomes, claims, summary["errors"])

    summary["inspected"] = inspected
    summary["claimed_count"] = claimed_count
    summary["deferred"] = max(0, len(eligible) - inspected)

    end_now = _ref_now(now) if deterministic else None

    # Post-sweep coverage is maintained for the summary; the overdue action is
    # evaluated pre-sweep (evidence-preserving), at claim time when the
    # threshold crossed mid-pass, and again post-sweep for any graph that
    # became unknown/overdue during this pass. All use the same per-window
    # throttling (durable flag RPC + operator dedupe).
    coverage = observation_window_report(
        cp, now=end_now, window_seconds=window, owner=owner_name)
    post_action = run_overdue_action(
        coverage, cp=cp, now=end_now)
    mid_action = mid_actions[-1] if mid_actions else None
    summary["coverage"] = coverage
    summary["overdue_action_pre"] = pre_action
    summary["overdue_action_mid"] = mid_action
    summary["overdue_action_post"] = post_action
    summary["overdue_action"] = (
        pre_action if pre_action.get("actioned")
        else mid_action if mid_action is not None
        else post_action)
    summary["eligibility_reason"] = coverage.get("eligibility_reason")
    return summary

# ── #17644 (#16956): independent roster coverage + accountable overdue action ─
OWNER_ENV = "TORTOISE_MEMORY_CONSOLIDATION_OWNER"
DEFAULT_OWNER = "operator:epistemic-team"
COVERAGE_BUCKETS: tuple[str, ...] = (
    "completed_empty",
    "completed_observed",
    "capped",
    "failed",
    "unknown",
)
_SCHEDULE_COLUMNS = [
    "org_id",
    "graph_id",
    "graph_namespace",
    "due_at",
    "observation_due_at",
    "window_seconds",
    "claim_token",
    "claimed_by",
    "lease_expires_at",
    "attempts",
    "coalesced_windows",
    "last_outcome",
    "last_outcome_at",
    "last_error_class",
    "last_attempt_at",
    "last_completed_at",
    "last_applied",
    "overdue_flagged_at",
    "overdue_owner",
    "overdue_count",
    "updated_at",
]
#: Missing-row overdue entries have no durable row to flag; throttle their
#: operator log once per process. Durable rows are throttled by the SQL RPC.
#: Operator-alert dedupe for non-durable alerts (missing row, coverage
#: unknown, flag refusal), reset and bounded once per window index.
_OPERATOR_ALERT_WINDOW: dict[str, object] = {"index": None, "keys": set()}


def _operator_alert_seen(window_index: int, key: tuple, scope: object) -> bool:
    """True if this non-durable alert was already logged in this window.

    ``scope`` (the control-plane client identity) keeps independent stores —
    e.g. separate test fakes in one process — from suppressing each other's
    alerts while still deduping one deployment's repeated polls.
    """
    if _OPERATOR_ALERT_WINDOW.get("index") != window_index:
        _OPERATOR_ALERT_WINDOW["index"] = window_index
        _OPERATOR_ALERT_WINDOW["keys"] = set()
    keys = _OPERATOR_ALERT_WINDOW["keys"]
    assert isinstance(keys, set)
    composite = (scope, *key)
    if composite in keys:
        return True
    keys.add(composite)
    return False


def accountable_owner(env: dict[str, str] | None = None) -> str:
    """The named owner the overdue action reports (never a customer message)."""
    raw = str((env if env is not None else os.environ).get(OWNER_ENV, "") or "")
    return raw.strip() or DEFAULT_OWNER


def load_independent_roster(
    cp,
) -> tuple[list[EligibleGraph], bool, str | None]:
    """Eligible graphs from the control plane's ACTIVE DEFAULT graph rows.

    Independent of the sweep's enumerator (``_iter_registered_orgs`` +
    write-free ``_list_graph_names_write_free``): this reads ``public.organizations``
    (non-deleted) and ``public.graphs`` (kind='default', status='active')
    directly through ``query_all``, so coverage is computed against the roster
    rather than inferred from the scheduler's own rows. Raises nothing: an
    unreadable or incomplete walk returns ``(rows, False, reason)`` and the
    caller reports unknown coverage instead of an empty/green one.
    """
    try:
        orgs, orgs_complete = cp.query_all(
            "organizations", select=["id"],
            filters=[("deleted_at", "is", None)],
            cursor="id")
        graphs, graphs_complete = cp.query_all(
            "graphs", select=["id", "org_id", "namespace"],
            filters=[("kind", "eq", "default"), ("status", "eq", "active"),
                     ("deleted_at", "is", None)],
            cursor="id")
    except Exception as exc:  #  - unknown coverage, never green
        return [], False, f"roster_unavailable:{type(exc).__name__}"
    active_org_ids = {str(r.get("id")) for r in orgs if r.get("id")}
    roster: list[EligibleGraph] = []
    for g in graphs:
        org_id = str(g.get("org_id") or "")
        graph_id = str(g.get("id") or "")
        namespace = str(g.get("namespace") or "")
        if org_id in active_org_ids and graph_id and namespace:
            roster.append(EligibleGraph(org_id, graph_id, namespace))
    roster.sort(key=lambda e: (e.org_id, e.graph_id))
    complete = bool(orgs_complete and graphs_complete)
    return roster, complete, None if complete else "roster_incomplete"


def _parse_iso_dt(value: object) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _next_retry_at_iso(due_dt: datetime | None, ref_now: datetime) -> str:
    """Actual next retry: the retry clock when future, else due now."""
    if due_dt is not None and due_dt > ref_now:
        return due_dt.isoformat()
    return ref_now.isoformat()


def _coverage_bucket(
    row: dict | None, *, window_start: datetime, now: datetime,
) -> tuple[str, str | None]:
    if row is None:
        return "unknown", "never_scheduled"
    outcome = row.get("last_outcome")
    at = _parse_iso_dt(row.get("last_outcome_at"))
    in_window = at is not None and window_start < at <= now
    if in_window and outcome == "completed_empty":
        return "completed_empty", None
    if in_window and outcome == "completed_observed":
        return "completed_observed", None
    if in_window and outcome == "capped":
        return "capped", None
    if in_window:
        return "failed", str(outcome or "failed")
    return "unknown", "no_observation_in_window"


def _load_or_anchor_eligibility(
    cp,
    roster_entries: list[EligibleGraph],
    ref_now: datetime,
    *,
    explicit_now: bool = False,
) -> tuple[dict[tuple[str, str], dict], bool, str | None]:
    """Durable eligibility anchors for every roster graph (#17644/#17645).

    A graph's eligibility clock is the instant the independent roster FIRST
    observed it as eligible — deliberately NOT graphs.created_at: an old graph
    newly promoted to default is newly eligible and must not be instantly
    overdue. Missing anchors (including graphs that have never been scheduled
    and have no schedule row) are inserted once, idempotently; repeats and
    concurrent first sightings preserve the original first_seen_at.
    """
    anchors: dict[tuple[str, str], dict] = {}
    try:
        rows, complete = _sc.memory_consolidation_eligibility_read(cp)
    except Exception as exc:  # eligibility clock unavailable -> no false alerts
        return {}, False, f"eligibility_unavailable:{type(exc).__name__}"
    anchors_complete = bool(complete)
    reason: str | None = None if complete else "eligibility_incomplete"
    for row in rows:
        key = (str(row.get("org_id") or ""), str(row.get("graph_id") or ""))
        seen = _parse_iso_dt(row.get("first_seen_at"))
        if key[0] and key[1] and seen is not None:
            anchors[key] = {
                "first_seen_at": seen,
                "graph_namespace": str(row.get("graph_namespace") or ""),
            }
    for graph in roster_entries:
        key = (graph.org_id, graph.graph_id)
        existing = anchors.get(key)
        if existing is not None:
            if existing.get("graph_namespace") == graph.graph_namespace:
                continue
            # A stored anchor for the same graph_id under another namespace is
            # not usable as this graph's eligibility clock.
            anchors_complete = False
            reason = "eligibility_identity_mismatch"
            anchors.pop(key, None)
            continue
        try:
            receipt = _sc.memory_consolidation_eligibility_anchor(
                cp, org_id=graph.org_id, graph_id=graph.graph_id,
                graph_namespace=graph.graph_namespace,
                now=(ref_now if explicit_now else None))
        except Exception as exc:  #  - unknown clock, no false alert
            anchors_complete = False
            reason = f"eligibility_anchor_error:{type(exc).__name__}"
            continue
        if not receipt.get("anchored"):
            anchors_complete = False
            reason = f"eligibility_anchor_refused:{receipt.get('reason')}"
            continue
        seen = _parse_iso_dt(receipt.get("first_seen_at"))
        if seen is None:
            anchors_complete = False
            reason = "eligibility_anchor_missing_first_seen_at"
            continue
        anchors[key] = {
            "first_seen_at": seen,
            "graph_namespace": graph.graph_namespace,
        }
    return anchors, anchors_complete, reason


def observation_window_report(
    cp,
    *,
    now: datetime | None = None,
    window_seconds: int = 86400,
    owner: str | None = None,
    roster: tuple[list[EligibleGraph], bool, str | None] | None = None,
) -> dict:
    """Coverage of ONE trailing daily observation window ``(now-w, now]``.

    Reconciles every graph on the independent roster against its durable
    schedule outcome: completed_empty / completed_observed / capped / failed /
    unknown. ``unknown`` (no observation outcome in the window, or a roster
    graph with no schedule row at all) is DISTINCT from ``overdue``: overdue
    requires ONE FULL WINDOW PAST the independent daily observation deadline
    (#17957) — never the retry clock (``due_at`` advances on failures):

        observation_due_at = schedule.observation_due_at when present,
                             else last_completed_at + window (legacy rows),
                             else eligibility.first_seen_at (never completed/
                             never scheduled);
        overdue  <=> now >= observation_due_at + window
                    and no live lease and the window outcome is not a
                    successful completed observation.

    Every overdue entry carries the accountable owner and the next retry
    instant. Eligibility anchors are durably recorded for missing graphs from
    the independent roster (never graphs.created_at). Schedule outcome is never
    confused with applied graph changes (``last_applied`` is surfaced
    separately). ``reconciled`` is True only when the roster and schedule walks
    are complete and every roster graph is classified.
    """
    explicit_now = now is not None
    ref_now = _ref_now(now)
    window = int(window_seconds)
    owner_name = owner or accountable_owner()
    window_start = ref_now - timedelta(seconds=window)

    if roster is None:
        roster_entries, roster_complete, roster_reason = load_independent_roster(cp)
    else:
        roster_entries, roster_complete, roster_reason = roster
    roster_entries = sorted(roster_entries, key=lambda e: (e.org_id, e.graph_id))

    counts: dict[str, int] = {bucket: 0 for bucket in COVERAGE_BUCKETS}
    base: dict[str, object] = {
        "window_start": window_start.isoformat(),
        "window_end": ref_now.isoformat(),
        "window_seconds": window,
        "owner": owner_name,
        "roster_size": len(roster_entries),
        "roster_complete": bool(roster_complete),
        "roster_reason": roster_reason,
        "counts": counts,
        "entries": [],
        "overdue": [],
        "unknown_coverage": [],
        "stale_schedule_rows": 0,
        "stale_eligibility_rows": 0,
        "coverage_known": False,
        "reconciled": False,
        "schedule_rows_complete": False,
        "eligibility_complete": False,
        "eligibility_reason": None,
    }
    try:
        rows, rows_complete = cp.query_all(
            "memory_consolidation_schedule", select=_SCHEDULE_COLUMNS,
            cursor="graph_id")
    except Exception as exc:  #  - unreadable rows = unknown coverage
        base["schedule_reason"] = f"schedule_unavailable:{type(exc).__name__}"
        return base

    anchors, anchors_complete, anchor_reason = _load_or_anchor_eligibility(
        cp, roster_entries, ref_now, explicit_now=explicit_now)
    base["eligibility_complete"] = bool(anchors_complete)
    base["eligibility_reason"] = anchor_reason

    rows_by_key: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (str(row.get("org_id") or ""), str(row.get("graph_id") or ""))
        rows_by_key[key] = row

    entries: list[dict] = base["entries"]  # type: ignore[assignment]
    matched_keys: set[tuple[str, str]] = set()
    for graph in roster_entries:
        key = (graph.org_id, graph.graph_id)
        row = rows_by_key.get(key)
        namespace_mismatch = (
            row is not None
            and row.get("graph_namespace") != graph.graph_namespace
        )
        if namespace_mismatch:
            # A row stored under a different namespace is not coverage for the
            # roster graph's identity: unknown, never green.
            row = None
        elif row is not None:
            matched_keys.add(key)
        # A PARTIAL schedule walk can omit a completed row; never conclude
        # overdue from the eligibility anchor alone when the absence may be
        # an unread row. Coverage stays unknown and the coverage-unknown alert
        # still fires (coverage_known is False).
        row_missing_partial = (row is None and not rows_complete)
        bucket, reason = _coverage_bucket(
            row, window_start=window_start, now=ref_now)
        if namespace_mismatch:
            reason = "identity_mismatch"
        elif row_missing_partial:
            reason = "schedule_incomplete"
        counts[bucket] += 1
        lease_live = False
        due_dt = None
        lease_dt = None
        last_completed_dt = None
        obs_due_dt = None
        if row is not None:
            lease_dt = _parse_iso_dt(row.get("lease_expires_at"))
            lease_live = lease_dt is not None and lease_dt > ref_now
            due_dt = _parse_iso_dt(row.get("due_at"))
            last_completed_dt = _parse_iso_dt(row.get("last_completed_at"))
            obs_due_dt = _parse_iso_dt(row.get("observation_due_at"))
        anchor = anchors.get(key)
        eligible_since = (
            anchor.get("first_seen_at") if anchor is not None else None)
        # #17957: the missed-observation clock is independent of retry
        # backoff. Only a successful observation advances observation_due_at.
        if row is None:
            daily_due = eligible_since
        elif obs_due_dt is not None:
            daily_due = obs_due_dt
        elif last_completed_dt is not None:
            daily_due = last_completed_dt + timedelta(seconds=window)
        elif eligible_since is not None:
            daily_due = eligible_since
        else:
            daily_due = due_dt
        overdue_after = (
            daily_due + timedelta(seconds=window)
            if daily_due is not None else None
        )
        overdue = bool(
            bucket in ("unknown", "failed", "capped")
            and not lease_live
            and not row_missing_partial
            and overdue_after is not None
            and ref_now >= overdue_after
        )
        next_retry_at = _next_retry_at_iso(due_dt, ref_now)
        entries.append({
            "org_id": graph.org_id,
            "graph_id": graph.graph_id,
            "graph_namespace": graph.graph_namespace,
            "bucket": bucket,
            "reason": reason,
            "scheduled": row is not None,
            "last_outcome": None if row is None else row.get("last_outcome"),
            "last_outcome_at": None if row is None else row.get("last_outcome_at"),
            "last_completed_at": None if row is None else row.get("last_completed_at"),
            "last_error_class": None if row is None else row.get("last_error_class"),
            "last_applied": None if row is None else row.get("last_applied"),
            "attempts": None if row is None else row.get("attempts"),
            "due_at": None if due_dt is None else due_dt.isoformat(),
            "observation_due_at": (daily_due.isoformat()
                                   if daily_due is not None else None),
            "eligible_since": (eligible_since.isoformat()
                               if eligible_since is not None else None),
            "overdue_after": (overdue_after.isoformat()
                              if overdue_after is not None else None),
            "lease_expires_at": None if lease_dt is None else lease_dt.isoformat(),
            "lease_live": lease_live,
            "overdue": overdue,
            "owner": owner_name if overdue else None,
            "next_retry_at": next_retry_at,
        })

    stale = sum(1 for key in rows_by_key if key not in matched_keys)
    roster_keys = {(g.org_id, g.graph_id) for g in roster_entries}
    stale_anchors = sum(1 for key in anchors if key not in roster_keys)
    base["stale_schedule_rows"] = stale
    base["stale_eligibility_rows"] = stale_anchors
    base["schedule_rows_complete"] = bool(rows_complete)
    if not rows_complete:
        base["schedule_reason"] = "schedule_incomplete"
    base["coverage_known"] = bool(
        roster_complete and rows_complete and anchors_complete)
    base["reconciled"] = bool(
        roster_complete and rows_complete and anchors_complete
        and len(entries) == len(roster_entries)
        and sum(counts.values()) == len(roster_entries)
    )
    base["overdue"] = [e for e in entries if e["overdue"]]
    base["unknown_coverage"] = [
        {"org_id": e["org_id"], "graph_id": e["graph_id"],
         "reason": e["reason"], "next_retry_at": e["next_retry_at"],
         "owner": e["owner"], "overdue": e["overdue"]}
        for e in entries if e["bucket"] == "unknown"
    ]
    return base


def run_overdue_action(
    report: dict,
    *,
    cp=None,
    now: datetime | None = None,
    log=None,
) -> dict:
    """The accountable overdue action for unknown-coverage graphs.

    For every overdue entry: durably flag the schedule row with the owner
    (``flag_memory_consolidation_overdue``, throttled once per window — a
    missing row returns ``not_scheduled``) and emit one structured operator
    ERROR naming owner + next retry per newly flagged entry. Never sends a
    customer message.
    """
    overdue = list(report.get("overdue") or [])
    owner = report.get("owner") or DEFAULT_OWNER
    explicit_now = now is not None
    ref_now = _ref_now(now)
    window = max(60, min(2678400, int(report.get("window_seconds") or 86400)))
    window_index = int(ref_now.timestamp() // window)
    alert_scope = id(cp) if cp is not None else 0
    logger = log or _logger
    action: dict[str, object] = {
        "actioned": False,
        "count": 0,
        "overdue_total": len(overdue),
        "owner": owner,
        "entries": [
            {"org_id": e.get("org_id"), "graph_id": e.get("graph_id"),
             "owner": e.get("owner") or owner,
             "next_retry_at": e.get("next_retry_at"),
             "bucket": e.get("bucket"), "reason": e.get("reason")}
            for e in overdue
        ],
        "durable": [],
        "coverage_alert": False,
    }
    to_log: list[dict] = []
    durable: list[dict] = action["durable"]  # type: ignore[assignment]
    for entry in overdue:
        org_id = str(entry.get("org_id") or "")
        graph_id = str(entry.get("graph_id") or "")
        namespace = str(entry.get("graph_namespace") or "")
        receipt: dict = {"org_id": org_id, "graph_id": graph_id}
        if cp is not None and entry.get("scheduled"):
            try:
                receipt.update(_sc.memory_consolidation_overdue_flag(
                    cp, org_id=org_id, graph_id=graph_id,
                    graph_namespace=namespace, owner=owner,
                    window_seconds=window,
                    now=(ref_now if explicit_now else None)))
            except Exception as exc:  # operator alert still reports on failure
                receipt.update({"flagged": False,
                                "reason": f"flag_error:{type(exc).__name__}"})
            durable.append(receipt)
            if receipt.get("flagged"):
                to_log.append({**entry, "flag": "flagged"})
            elif receipt.get("reason") not in (
                    "already_flagged", "observed_in_window", "lease_held",
                    "not_yet_overdue"):
                # A refused flag (identity mismatch, flag_error, ...) is not
                # silent: one operator alert per graph per window.
                reason = str(receipt.get("reason") or "flag_refused")
                if not _operator_alert_seen(
                        window_index, ("flag", org_id, graph_id, reason),
                        alert_scope):
                    to_log.append({**entry, "flag": reason})
            continue
        # Missing schedule row: no durable row exists; log once per window.
        if not _operator_alert_seen(
                window_index, ("unscheduled", org_id, graph_id), alert_scope):
            to_log.append({**entry, "flag": "not_scheduled"})

    if to_log:
        logger.error(
            "memory consolidation OVERDUE window_end=%s owner=%s count=%d "
            "entries=%s",
            report.get("window_end"), owner, len(to_log),
            [{"org_id": e.get("org_id"), "graph_id": e.get("graph_id"),
              "next_retry_at": e.get("next_retry_at"),
              "reason": e.get("reason"), "flag": e.get("flag")}
             for e in to_log])
        action["actioned"] = True
        action["count"] = len(to_log)

    # A corrupt/unavailable roster or schedule read is itself unknown coverage:
    # never a silent no-op. One alert per reason per window.
    if report.get("coverage_known") is False:
        reason = str(report.get("roster_reason")
                     or report.get("schedule_reason")
                     or "coverage_unknown")
        if not _operator_alert_seen(
                window_index, ("coverage", reason), alert_scope):
            logger.error(
                "memory consolidation OVERDUE coverage=unknown reason=%s "
                "owner=%s window_end=%s roster_complete=%s",
                reason, owner, report.get("window_end"),
                report.get("roster_complete"))
            action["coverage_alert"] = True
            action["coverage_reason"] = reason
            action["actioned"] = True
    return action


async def sweep_loop(
    window_seconds: float,
    *,
    run_pass,
    poll_seconds: float | None = None,
    sleep=None,
    max_iterations: int | None = None,
) -> None:
    """Startup check FIRST, then periodic checks against durable due state.

    The old loop slept a full interval before its first pass (so a short-lived
    deploy never ran it). This loop runs ``run_pass`` immediately and then
    waits ``poll_seconds`` (default :func:`poll_interval_s`, clamped to the
    window). ``run_pass`` is an injected zero-arg async callable — the caller
    supplies the guarded daemon-worker wrapper; exceptions are the caller's
    guard to absorb, so one raising pass cannot end this loop either.
    """
    if sleep is None:
        import asyncio

        sleep = asyncio.sleep
    interval = poll_seconds if poll_seconds is not None else poll_interval_s(
        int(window_seconds))
    iterations = 0
    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        await run_pass()
        await sleep(interval)
