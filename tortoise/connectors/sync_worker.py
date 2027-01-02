"""Durable connector sync engine worker (#2639, epic #17497).

WHY THIS MODULE EXISTS
======================
The connector control plane already had a ``connectors`` row (cursor, sync
status, encrypted credential) and a CRUD surface, but **no durable scheduler**:
``connector_list_by_sync_eligible`` had no product caller. AD-1 decided the
substrate: a Postgres queue claimed with ``SELECT ... FOR UPDATE SKIP LOCKED``
(migration ``20261229060000_connector_sync_jobs.sql``) — no Temporal, Inngest
or Redis operational tax. This module is the Python half of that decision:

* enqueue scoped sync work (scheduled sweep, webhook trigger, manual replay),
* claim a job under a lease (crash recovery reaps expired leases),
* poll the connector adapter from the connector's committed cursor,
* admit extracted items through the existing authoritative write door with
  provenance and **draft-by-default** admission (AD-4),
* commit the new cursor atomically with job completion (never advance past an
  unaccounted prefix),
* fail into retry-with-backoff or dead-letter (parked, never silently lost),
* emit structured health / lag / error telemetry and isolate per-tenant
  failures (one broken credential or rate-limited tenant never stalls peers).

BOUNDARIES, STATED SO THEY CANNOT DRIFT
=======================================
* The queue is a **transport of scoped work references**, never the authority
  for knowledge, source versions or durable completion (INTEGRATION-ARCHITECTURE
  §6a). No credential, raw transcript or payload is written into a job row.
* The visibility lease is **at-least-once**, not exactly-once processing. A
  crashed worker's job is reclaimed and re-polled from the connector's last
  **committed** cursor; admission is idempotent (the SDK bundle deduplicates
  points/sources) and the cursor only advances after admission succeeded.
* ``complete_connector_sync_job`` is fenced on the connector's
  ``config_generation`` and the claim's ``lock_token``: a stale worker cannot
  advance a rotated connector's cursor and cannot complete a re-claimed job.
* Adapters are an injected seam. A provider registers an adapter
  implementing :class:`ConnectorSyncAdapter` via :meth:`ConnectorSyncWorker.register_adapter`;
  the adapter receives the decrypted tenant credential — there is deliberately no
  ambient-environment poller bridge, so one tenant's sync never runs on the
  worker process's shared credential.
* Admission targets the connector's own graph through the injected ``sdk_factory``
  (or the single ``sdk`` for single-tenant deployments) and stamps the connector
  tenancy fields (``orgId``, ``graphId``, ``admissionScope``, ``logicalSourceKey``)
  on every admitted point.
* **Cross-store fence residual:** the Postgres completion fence is atomic, but the
  graph write and the connector's ``config_generation`` check cannot share one
  transaction. A rotation between the pre-admission check and the write can
  leave a just-admitted point stamped with the old ``configGeneration``; the
  cursor never advances for it, the job is cancelled as
  ``stale_config_generation``, and the old generation stays visible on the point
  for reconciliation.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import random
import re
import socket
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from tortoise import supabase_control as sc
from tortoise.connectors.event_feed import (
    ConnectorEvent,
    ConnectorEventBatch,
    EventAdmissionReport,
    admit_connector_events,
    event_record_identities,
    event_source_urls,
)

__all__ = [
    "DEFAULT_BACKOFF_BASE_SECONDS",
    "DEFAULT_BACKOFF_CAP_SECONDS",
    "DEFAULT_BACKOFF_JITTER",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_TENANT_RUNNING",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_SWEEP_INTERVAL_SECONDS",
    "ConnectorEvent",
    "ConnectorEventBatch",
    "ConnectorSyncAdapter",
    "ConnectorSyncError",
    "ConnectorSyncItem",
    "ConnectorSyncWorker",
    "EventAdmissionReport",
    "StaleSyncGenerationError",
    "SyncBatch",
    "SyncCycleOutcome",
    "SyncJob",
    "SyncPermanentError",
    "SyncRetryableError",
    "build_admission_bundle",
    "compute_backoff_seconds",
]

_logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 120
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BACKOFF_BASE_SECONDS = 30.0
DEFAULT_BACKOFF_CAP_SECONDS = 3600.0
DEFAULT_BACKOFF_JITTER = 0.2
DEFAULT_POLL_INTERVAL_SECONDS = 15.0
DEFAULT_JOB_RETENTION_DAYS = 30
_ADMISSION_RESERVED_PROP_KEYS = frozenset({
    "status", "sourcePath", "id", "key", "kind", "ref", "extractedFrom",
    "batch_id", "is_episodic", "context", "outdated", "evidence_fold",
    "sourceUrl", "externalCoordinate", "connectorId", "configGeneration",
    "orgId", "graphId", "admissionScope", "logicalSourceKey",
    "occurredAt", "credibility", "pointKind", "props",
})
DEFAULT_SWEEP_INTERVAL_SECONDS = 60.0
DEFAULT_MAX_TENANT_RUNNING = 1


class ConnectorSyncError(Exception):
    """Base error for connector sync execution."""


class SyncRetryableError(ConnectorSyncError):
    """Transient failure: requeue with exponential backoff."""


class SyncPermanentError(ConnectorSyncError):
    """Permanent failure: dead-letter immediately, keep the job parked."""


class StaleSyncGenerationError(ConnectorSyncError):
    """The connector's configuration rotated after the job was enqueued."""

_SAFE_ERROR_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,80}$")


def _safe_error_code(exc: BaseException) -> str:
    """Return a bounded, non-secret error code for logs and queue rows.

    Internal connector-sync errors carry a stable snake_case code as the first
    token (before any ``:`` detail). Any other exception — including arbitrary
    adapter or SDK errors that can embed URLs/tokens/payloads — is reduced to
    its class name only.
    """
    if isinstance(exc, (SyncRetryableError, SyncPermanentError,
                        StaleSyncGenerationError)):
        head = str(exc).split(":", 1)[0].strip()
        if _SAFE_ERROR_CODE_RE.fullmatch(head):
            return head
    return type(exc).__name__


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {_safe_error_code(exc)}"[:2000]


# ── time helpers ────────────────────────────────────────────────────────────


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return _utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str:
    return _as_utc(value).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(parsed)


def compute_backoff_seconds(
    attempt: int,
    *,
    base: float = DEFAULT_BACKOFF_BASE_SECONDS,
    cap: float = DEFAULT_BACKOFF_CAP_SECONDS,
    jitter: float = DEFAULT_BACKOFF_JITTER,
    rng: random.Random | None = None,
) -> int:
    """Exponential backoff with bounded jitter for a failed attempt (1-based).

    ``base * 2**(attempt-1)`` capped at ``cap``, then multiplied by a uniform
    factor in ``[1 - jitter, 1 + jitter]`` and re-clamped to ``cap``. Returning
    whole seconds keeps the SQL ``make_interval(secs => ...)`` receipt exact.
    """
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise ValueError(f"attempt must be a positive integer, got {attempt!r}")
    if base <= 0 or cap <= 0 or not (0.0 <= jitter <= 1.0):
        raise ValueError("invalid backoff parameters")
    raw = min(float(cap), float(base) * (2 ** (attempt - 1)))
    rand = rng if rng is not None else random.Random()
    spread = raw * float(jitter)
    delay = raw + rand.uniform(-spread, spread)
    return int(max(0.0, min(float(cap), delay)))


# ── adapter contract ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ConnectorSyncItem:
    """One extracted item ready for provenance-bearing draft admission."""

    external_coordinate: str
    content: str
    kind: str = "statement"
    source_url: str = ""
    source_kind: str = "document"
    occurred_at: str | None = None
    properties: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SyncBatch:
    """One adapter poll result: items plus the cursor checkpoint they imply.

    ``next_cursor=None`` (and an empty mapping) means "leave the committed
    cursor unchanged" — an adapter returning items without a new checkpoint
    must not wipe an existing cursor.
    """

    items: tuple[ConnectorSyncItem, ...] = ()
    next_cursor: Mapping[str, Any] | None = None
    metrics: Mapping[str, Any] = field(default_factory=dict)
    #: Optional refreshed provider credential (JSON text) the adapter minted
    #: during this poll (e.g. an expired OAuth access token). Persisted
    #: encrypted onto the connector row by the worker, fenced on the job's
    #: config generation, before any graph admission. Never logged.
    refreshed_credential: str | None = None
    #: True when a complete fresh listing needs a post-admission scope sweep
    #: (provider adapters whose config/cursor change can drop previously-synced
    #: items without per-item deletion events, e.g. Google Drive).
    scope_sweep: bool = False


class ConnectorSyncAdapter(Protocol):
    """Poll one connector from its committed cursor."""

    def poll(
        self,
        *,
        connector: Mapping[str, Any],
        cursor: Mapping[str, Any] | None,
        credential: str | None,
    ) -> SyncBatch: ...


@dataclass(frozen=True)
class AdmissionReport:
    """Outcome of one admission write through the authoritative write door."""

    submitted: int = 0
    created: int = 0
    deduped: int = 0
    withheld: int = 0


def _canonical_logical_source_key(connector: Mapping[str, Any]) -> str:
    """Resolve the source key exactly as the erasure/tombstone scope does."""
    stored = connector.get("logical_source_key")
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    stype = str(connector.get("source_type") or "connector")
    connector_id = str(connector.get("id") or "")
    return f"{stype}:{connector_id}" if connector_id else ""



# ── admission (provenance + draft-by-default, AD-4) ─────────────────────────


def build_admission_bundle(
    *,
    job: SyncJob,
    connector: Mapping[str, Any],
    items: Sequence[ConnectorSyncItem],
) -> dict[str, Any]:
    """Turn extracted items into one provenance-bearing ingest bundle.

    Every point is written with ``promotion_policy='gated'`` by the caller, so
    with no explicit status it is born ``draft`` (AD-4 draft-by-default messy
    prose admission — never an in-force belief on first capture). Provenance is
    the bundle's ``sources[]`` row (URL + registered sourceKind) linked through
    ``extractedFrom``; the durable external coordinate and connector generation
    ride the point props so a replay and a fence are both checkable.
    """
    sources: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []
    seen: set[str] = set()
    connector_id = str(connector.get("id") or job.connector_id)
    for item in items:
        coordinate = (item.external_coordinate or "").strip()
        if not coordinate:
            raise SyncPermanentError("item_missing_external_coordinate")
        if coordinate in seen:
            continue
        seen.add(coordinate)
        if not item.content or not str(item.content).strip():
            raise SyncPermanentError("item_missing_content")
        idx = len(points)
        src_ref = f"csrc-{idx}"
        pt_ref = f"cpt-{idx}"
        # The real :Source writer has a closed property allowlist, so do not put
        # undeclared tenancy props on Source rows; the default URL hashes the
        # coordinate so no raw coordinate/PII is embedded in a source URL.
        coord_hash = hashlib.sha256(coordinate.encode("utf-8")).hexdigest()[:16]
        # Always use the hashed connector URL: adapter-supplied URLs may embed
        # the coordinate (raw, encoded, or partial) and :Source nodes have no
        # tenancy props for erasure scope, so the identifier would survive.
        url = f"connector://{connector_id}/{coord_hash}"
        org_id = str(connector.get("org_id") or job.org_id)
        logical_key = _canonical_logical_source_key(connector)
        sources.append({
            "ref": src_ref,
            "url": url,
            "sourceKind": item.source_kind or "document",
        })
        props: dict[str, Any] = {}
        for _k, _v in dict(item.properties or {}).items():
            if (not isinstance(_k, str) or _k.startswith("_")
                    or not isinstance(_v, (str, int, float, bool))):
                continue
            props[f"providerProperty_{_k}"] = _v
        props.update({
            "externalCoordinate": coordinate,
            "connectorId": connector_id,
            "configGeneration": int(job.config_generation),
            "orgId": org_id,
            "graphId": connector.get("graph_id"),
            "admissionScope": connector.get("admission_scope") or "org:default",
            "logicalSourceKey": logical_key,
            "sourceUrl": url,
        })
        if item.occurred_at:
            props["occurredAt"] = item.occurred_at
        points.append({
            "ref": pt_ref,
            "kind": item.kind or "statement",
            "content": str(item.content),
            "extractedFrom": src_ref,
            "props": props,
        })
    return {"sources": sources, "points": points}


# ── job + outcome records ───────────────────────────────────────────────────


@dataclass(frozen=True)
class SyncJob:
    job_id: str
    org_id: str
    connector_id: str
    trigger: str
    idempotency_key: str | None
    config_generation: int
    status: str
    attempt: int
    max_attempts: int
    available_at: str | None = None
    locked_by: str | None = None
    lock_token: str | None = None
    locked_until: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    last_error: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SyncJob:
        if not isinstance(row, Mapping):
            raise ValueError("sync job row must be a mapping")
        try:
            job_id = str(row["job_id"])
            org_id = str(row["org_id"])
            connector_id = str(row["connector_id"])
            config_generation = int(row["config_generation"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid sync job row: {exc}") from exc
        lock_token = row.get("lock_token")
        return cls(
            job_id=job_id,
            org_id=org_id,
            connector_id=connector_id,
            trigger=str(row.get("trigger") or "schedule"),
            idempotency_key=row.get("idempotency_key"),
            config_generation=config_generation,
            status=str(row.get("status") or "queued"),
            attempt=int(row.get("attempt") or 0),
            max_attempts=int(row.get("max_attempts") or DEFAULT_MAX_ATTEMPTS),
            available_at=row.get("available_at"),
            locked_by=row.get("locked_by"),
            lock_token=str(lock_token) if lock_token else None,
            locked_until=row.get("locked_until"),
            started_at=row.get("started_at"),
            finished_at=row.get("finished_at"),
            last_error=row.get("last_error"),
        )


@dataclass(frozen=True)
class SyncCycleOutcome:
    """What one claimed job did, plus the structured telemetry payload."""

    job_id: str
    org_id: str
    connector_id: str
    status: str  # done | queued | dead_letter | cancelled | error
    attempt: int
    max_attempts: int
    trigger: str = "schedule"
    items_admitted: int = 0
    items_created: int = 0
    items_deduped: int = 0
    items_withheld: int = 0
    events_admitted: int = 0
    events_created: int = 0
    events_deduped: int = 0
    events_withheld: int = 0
    cursor_advanced: bool = False
    retry_delay_seconds: int | None = None
    error: str | None = None
    duration_seconds: float = 0.0
    adapter_metrics: Mapping[str, Any] = field(default_factory=dict)

    def as_metrics(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": "connector_sync",
            "job_id": self.job_id,
            "org_id": self.org_id,
            "connector_id": self.connector_id,
            "trigger": self.trigger,
            "status": self.status,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "items_admitted": self.items_admitted,
            "items_created": self.items_created,
            "items_deduped": self.items_deduped,
            "items_withheld": self.items_withheld,
            "events_admitted": self.events_admitted,
            "events_created": self.events_created,
            "events_deduped": self.events_deduped,
            "events_withheld": self.events_withheld,
            "cursor_advanced": self.cursor_advanced,
            "retry_delay_seconds": self.retry_delay_seconds,
            "error": self.error,
            "duration_seconds": round(self.duration_seconds, 6),
        }
        if self.adapter_metrics:
            payload["adapter_metrics"] = dict(self.adapter_metrics)
        return payload


AdmitItemsFn = Callable[
    ["SyncJob", Mapping[str, Any], Sequence[ConnectorSyncItem]], AdmissionReport]
AdmitEventsFn = Callable[
    ["SyncJob", Mapping[str, Any], Sequence[ConnectorEvent]],
    EventAdmissionReport]


# ── worker ──────────────────────────────────────────────────────────────────


class ConnectorSyncWorker:
    """Claim and execute durable connector sync jobs from Postgres.

    One instance is one worker identity; run several instances in threads or
    processes against the same control plane for concurrent processing — the
    SQL claim's ``SKIP LOCKED`` + per-tenant lock keep them disjoint.
    """

    def __init__(
        self,
        cp: Any,
        *,
        sdk: Any = None,
        sdk_factory: Callable[..., Any] | None = None,
        worker_id: str | None = None,
        adapters: Mapping[str, ConnectorSyncAdapter] | None = None,
        admit_items: AdmitItemsFn | None = None,
        admit_items_by_source: Mapping[str, AdmitItemsFn] | None = None,
        admit_sweep_by_source: Mapping[str, Callable[[Any, Any], Any]] | None = None,
        admit_events: AdmitEventsFn | None = None,
        metrics_sink: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        backoff_cap_seconds: float = DEFAULT_BACKOFF_CAP_SECONDS,
        backoff_jitter: float = DEFAULT_BACKOFF_JITTER,
        max_tenant_running: int = DEFAULT_MAX_TENANT_RUNNING,
        heartbeat_interval_seconds: float | None = None,
        job_retention_days: int = DEFAULT_JOB_RETENTION_DAYS,
        sdk_scope: tuple[str, str] | None = None,
    ) -> None:
        self.cp = cp
        self.sdk = sdk
        self._sdk_factory = sdk_factory
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int)
                or not 1 <= lease_seconds <= 3600):
            raise ValueError("lease_seconds must be an int in 1..3600")
        if (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                or not 1 <= max_attempts <= 50):
            raise ValueError("max_attempts must be an int in 1..50")
        if (isinstance(max_tenant_running, bool)
                or not isinstance(max_tenant_running, int)
                or not 1 <= max_tenant_running <= 100):
            raise ValueError("max_tenant_running must be an int in 1..100")
        if backoff_base_seconds <= 0 or backoff_cap_seconds <= 0:
            raise ValueError("backoff base/cap must be positive")
        if backoff_cap_seconds > 86400:
            raise ValueError("backoff_cap_seconds must not exceed 86400")
        if not 0.0 <= backoff_jitter <= 1.0:
            raise ValueError("backoff_jitter must be in 0..1")
        if heartbeat_interval_seconds is not None and (
                not isinstance(heartbeat_interval_seconds, (int, float))
                or heartbeat_interval_seconds <= 0):
            raise ValueError("heartbeat_interval_seconds must be positive")
        if (heartbeat_interval_seconds is not None
                and heartbeat_interval_seconds >= lease_seconds):
            raise ValueError(
                "heartbeat_interval_seconds must be smaller than lease_seconds")
        if (isinstance(job_retention_days, bool)
                or not isinstance(job_retention_days, int)
                or job_retention_days < 0):
            raise ValueError("job_retention_days must be a non-negative int")
        self.worker_id = worker_id or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        )
        self._adapters: dict[str, ConnectorSyncAdapter] = dict(adapters or {})
        self._admit = admit_items or self._default_admit_items
        self._admit_by_source: dict[str, AdmitItemsFn] = dict(
            admit_items_by_source or {})
        self._admit_sweep_by_source = dict(admit_sweep_by_source or {})
        self._admit_events = admit_events or self._default_admit_events
        self._metrics_sink = metrics_sink
        self._clock = clock or _utc_now
        self._rng = rng or random.Random()
        self.lease_seconds = int(lease_seconds)
        self.max_attempts = int(max_attempts)
        self.backoff_base_seconds = float(backoff_base_seconds)
        self.backoff_cap_seconds = float(backoff_cap_seconds)
        self.backoff_jitter = float(backoff_jitter)
        self.max_tenant_running = int(max_tenant_running)
        self.job_retention_days = int(job_retention_days)
        if sdk_factory is None and sdk is not None:
            if (not isinstance(sdk_scope, tuple) or len(sdk_scope) != 2
                    or not all(isinstance(v, str) and v for v in sdk_scope)):
                raise ValueError(
                    "single sdk requires sdk_factory or "
                    "sdk_scope=(org_id, graph_id)")
            self._single_sdk_scope: tuple[str, str] | None = (
                sdk_scope[0], sdk_scope[1])
        else:
            self._single_sdk_scope = None
        self.heartbeat_interval_seconds = (
            float(heartbeat_interval_seconds)
            if heartbeat_interval_seconds is not None
            else max(0.05, min(self.lease_seconds / 3.0, 30.0))
        )
        self._recent_metrics: deque[dict[str, Any]] = deque(maxlen=100)
        self._stats: dict[str, Any] = {
            "jobs_claimed": 0,
            "jobs_done": 0,
            "jobs_retried": 0,
            "jobs_dead_lettered": 0,
            "jobs_cancelled": 0,
            "jobs_errored": 0,
            "items_admitted": 0,
            "last_error": None,
            "last_success_at": None,
            "last_outcome": None,
            "lease_renewals": 0,
        }

    # -- public API ---------------------------------------------------------

    def register_adapter(self, source_type: str, adapter: ConnectorSyncAdapter) -> None:
        if not isinstance(source_type, str) or not source_type.strip():
            raise ValueError("source_type must be a non-empty string")
        if not callable(getattr(adapter, "poll", None)) and not callable(
                getattr(adapter, "poll_events", None)):
            raise ValueError(
                "adapter must expose poll(connector=, cursor=, credential=) "
                "or poll_events(connector=, cursor=, credential=)")
        self._adapters[source_type] = adapter

    def get_adapter(self, source_type: str) -> Any | None:
        return self._adapters.get(source_type)

    def enqueue(
        self,
        org_id: str,
        connector_id: str,
        *,
        trigger: str = "schedule",
        idempotency_key: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        result = sc.connector_sync_job_enqueue(
            self.cp,
            org_id=org_id,
            connector_id=str(connector_id),
            trigger=trigger,
            idempotency_key=idempotency_key,
            max_attempts=self.max_attempts,
            now=_iso(now) if now is not None else None,
        )
        if result.get("reason") == "invalid_max_attempts":
            raise RuntimeError("connector_sync enqueue refused: invalid_max_attempts")
        self._emit_metric({
            "event": "connector_sync_enqueue",
            "org_id": org_id,
            "connector_id": str(connector_id),
            "trigger": trigger,
            "enqueued": bool(result.get("enqueued")),
            "reason": result.get("reason"),
            "job_id": result.get("job_id"),
        })
        return result

    def prune_terminal_jobs(self, now: datetime | None = None) -> dict[str, Any]:
        when = _as_utc(now) if now is not None else _as_utc(self._clock())
        cutoff = when - timedelta(days=self.job_retention_days)
        return sc.connector_sync_prune_jobs(
            self.cp, before=_iso(cutoff),
            org_id=(self._single_sdk_scope[0]
                    if self._single_sdk_scope is not None else None))

    def sweep_due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Enqueue scheduled sync jobs for sync-eligible connectors.

        Enqueue is idempotent/coalescing: a connector with an active or parked
        dead-letter job reports ``active_job_exists``/``dead_letter_parked``
        instead of stacking duplicate work.
        """
        when = _as_utc(now) if now is not None else _as_utc(self._clock())
        try:
            self.prune_terminal_jobs(when)
        except Exception as exc:
            _logger.warning("connector_sync prune failed type=%s",
                            type(exc).__name__)
        supported = set(self._adapters)
        results: list[dict[str, Any]] = []
        for connector in sc.connector_list_by_sync_eligible(self.cp):
            org_id = connector.get("org_id")
            connector_id = connector.get("id")
            if not org_id or not connector_id:
                continue
            if self._single_sdk_scope is not None and (
                    str(org_id), str(connector.get("graph_id") or "")
            ) != self._single_sdk_scope:
                continue
            if str(connector.get("source_type") or "") not in supported:
                # This worker does not own an adapter for that source type;
                # another worker (or a later deploy) may enqueue it.
                continue
            try:
                results.append(self.enqueue(
                    str(org_id),
                    str(connector_id),
                    trigger="schedule",
                    now=when,
                ))
            except Exception as exc:
                error_tag = type(exc).__name__
                _logger.warning(
                    "connector_sync sweep enqueue failed org=%s connector=%s: %s",
                    org_id, connector_id, error_tag)
                self._emit_metric({
                    "event": "connector_sync_enqueue_error",
                    "org_id": str(org_id),
                    "connector_id": str(connector_id),
                    "trigger": "schedule",
                    "error": error_tag,
                })
                results.append({
                    "enqueued": False,
                    "reason": "enqueue_error",
                    "org_id": str(org_id),
                    "connector_id": str(connector_id),
                    "error": error_tag,
                })
        return results

    def health(
        self,
        *,
        org_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return sc.connector_sync_queue_health(
            self.cp,
            org_id=org_id,
            now=_iso(now) if now is not None else _iso(self._clock()),
        )

    def current_time(self) -> datetime:
        return _as_utc(self._clock())

    def stats(self) -> dict[str, Any]:
        return dict(self._stats)

    def recent_metrics(self) -> list[dict[str, Any]]:
        return list(self._recent_metrics)

    def run_one(self, now: datetime | None = None) -> SyncCycleOutcome | None:
        """Claim one due job and execute it. Returns None when nothing is due."""
        when = _as_utc(now) if now is not None else _as_utc(self._clock())
        claim = sc.connector_sync_job_claim(
            self.cp,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            max_tenant_running=self.max_tenant_running,
            source_types=sorted(self._adapters),
            now=_iso(when),
            org_id=(self._single_sdk_scope[0]
                    if self._single_sdk_scope is not None else None),
            graph_id=(self._single_sdk_scope[1]
                      if self._single_sdk_scope is not None else None),
        )
        if not claim.get("claimed"):
            reason = claim.get("reason")
            if reason in (
                "missing_worker_id", "invalid_lease_seconds",
                "invalid_max_tenant_running",
            ):
                raise RuntimeError(f"connector_sync claim refused: {reason}")
            return None
        raw_job = claim.get("job")
        if not isinstance(raw_job, Mapping):
            raise RuntimeError(f"claim returned no job row: {claim!r}")
        job = SyncJob.from_row(raw_job)
        hb_stop = threading.Event()
        lease_lost = threading.Event()

        def _heartbeat() -> None:
            while not hb_stop.wait(self.heartbeat_interval_seconds):
                try:
                    receipt = sc.connector_sync_job_renew(
                        self.cp,
                        org_id=job.org_id,
                        connector_id=job.connector_id,
                        job_id=job.job_id,
                        lock_token=job.lock_token or "",
                        lease_seconds=self.lease_seconds,
                        now=_iso(self._completion_time(when)),
                    )
                except Exception as exc:
                    _logger.warning(
                        "connector_sync lease renew failed job=%s type=%s",
                        job.job_id, type(exc).__name__)
                    continue
                if receipt.get("renewed"):
                    self._stats["lease_renewals"] += 1
                else:
                    lease_lost.set()
                    break

        hb_thread = threading.Thread(
            target=_heartbeat, name=f"sync-heartbeat-{job.job_id[:8]}",
            daemon=True)
        hb_thread.start()
        try:
            outcome = self._execute(job, when, lease_lost=lease_lost)
        finally:
            hb_stop.set()
            hb_thread.join(timeout=1.0)
        self._stats["jobs_claimed"] += 1
        self._record_outcome(outcome)
        return outcome

    def run_forever(
        self,
        stop_event: threading.Event | None = None,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        sweep_interval: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
        run_sweep: bool = True,
        max_iterations: int | None = None,
    ) -> int:
        """Drain due jobs, wait, repeat until ``stop_event`` is set.

        Returns the number of iterations executed. Each iteration emits one
        queue-health metric payload (totals + per-org lag/errors).
        """
        stop = stop_event or threading.Event()
        iterations = 0
        last_sweep: datetime | None = None
        while not stop.is_set():
            iterations += 1
            now = _as_utc(self._clock())
            if run_sweep and (
                last_sweep is None
                or (now - last_sweep).total_seconds() >= sweep_interval
            ):
                try:
                    self.sweep_due(now)
                except Exception as exc:
                    _logger.warning(
                        "connector_sync sweep failed type=%s",
                        type(exc).__name__)
                    self._stats["last_error"] = f"sweep_error: {type(exc).__name__}"
                last_sweep = now
            while True:
                try:
                    outcome = self.run_one()
                except Exception as exc:
                    _logger.warning(
                        "connector_sync run_one failed type=%s",
                        type(exc).__name__)
                    self._stats["last_error"] = f"run_error: {type(exc).__name__}"
                    break
                if outcome is None:
                    break
            try:
                self._emit_metric({
                    "event": "connector_sync_queue_health",
                    **self.health(
                        org_id=(self._single_sdk_scope[0]
                                if self._single_sdk_scope is not None else None),
                        now=_as_utc(self._clock())),
                })
            except Exception as exc:
                _logger.warning(
                    "connector_sync health failed type=%s",
                    type(exc).__name__)
            if max_iterations is not None and iterations >= max_iterations:
                break
            if stop.wait(poll_interval):
                break
        return iterations

    # -- execution ----------------------------------------------------------

    def _execute(
        self, job: SyncJob, now: datetime, *,
        lease_lost: threading.Event | None = None,
    ) -> SyncCycleOutcome:
        started = time.monotonic()

        def elapsed() -> float:
            return time.monotonic() - started

        try:
            connector = sc.connector_by_id_with_secret(
                self.cp, job.org_id, job.connector_id)
            if connector is None:
                raise SyncPermanentError(
                    f"connector_not_found: {job.connector_id}")
            actual_gen = int(connector.get("config_generation") or 1)
            if actual_gen != job.config_generation:
                raise StaleSyncGenerationError(
                    f"stale_config_generation: job={job.config_generation} "
                    f"connector={actual_gen}")
            if not connector.get("graph_id"):
                raise SyncPermanentError("connector_missing_graph_id")
            self._assert_sdk_scope(connector)
            credential = self._decrypt_credential(connector)
            raw_cursor = connector.get("sync_cursor")
            cursor = raw_cursor if isinstance(raw_cursor, Mapping) else None
            adapter = self._adapter_for(connector.get("source_type") or "")
            event_mode = callable(getattr(adapter, "poll_events", None))
            try:
                if event_mode:
                    poll_cursor = (
                        dict(cursor) if cursor is not None else None)
                    if job.trigger == "webhook":
                        poll_cursor = dict(poll_cursor or {})
                        poll_cursor["__trigger"] = "webhook"
                        key_parts = (job.idempotency_key or "").split(":")
                        if len(key_parts) >= 3:
                            poll_cursor["__trigger_event"] = key_parts[2]
                    event_batch = adapter.poll_events(
                        connector=connector,
                        cursor=poll_cursor,
                        credential=credential,
                    )
                    batch = None
                else:
                    event_batch = None
                    batch = adapter.poll(
                        connector=connector,
                        cursor=dict(cursor) if cursor is not None else None,
                        credential=credential,
                    )
            except StaleSyncGenerationError:
                raise StaleSyncGenerationError("stale_config_generation") from None
            except SyncPermanentError:
                raise SyncPermanentError("adapter_poll_failed") from None
            except SyncRetryableError:
                raise SyncRetryableError("adapter_poll_failed") from None
            except Exception:
                raise SyncRetryableError("adapter_poll_failed") from None
            if event_mode:
                if not isinstance(event_batch, ConnectorEventBatch):
                    raise SyncPermanentError("adapter_returned_invalid_batch")
                items = ()
                events = tuple(event_batch.events)
                raw_next = event_batch.next_cursor
                batch_metrics = event_batch.metrics
            else:
                if not isinstance(batch, SyncBatch):
                    raise SyncPermanentError("adapter_returned_invalid_batch")
                items = tuple(batch.items)
                events = ()
                raw_next = batch.next_cursor
                batch_metrics = batch.metrics
            if raw_next is not None and not isinstance(raw_next, Mapping):
                raise SyncPermanentError("invalid_cursor_shape")
            next_cursor = dict(raw_next) if raw_next is not None else None
            if next_cursor is not None:
                from tortoise.connectors.analytic_base import _refuse_pii_in_cursor

                try:
                    _refuse_pii_in_cursor(next_cursor)
                except ValueError:
                    # Never echo the offending coordinate/value into last_error.
                    raise SyncPermanentError("cursor_refused_pii") from None
            if next_cursor == {}:
                # An empty default checkpoint must never wipe a committed cursor.
                next_cursor = None
            if next_cursor is not None and self._cursor_hits_tombstone(
                    job=job, connector=connector, cursor=next_cursor):
                raise SyncPermanentError("erased_cursor_tombstoned")
            # Re-check the fence before admitting so a rotation observed after
            # the poll does not reach the write door at all. (The residual race
            # between this check and the graph write is stated in the module
            # docstring: complete_connector_sync_job is the atomic fence.)
            fresh = sc.connector_by_id(self.cp, job.org_id, job.connector_id)
            fresh_gen = (
                int(fresh.get("config_generation") or 1)
                if isinstance(fresh, Mapping) else None
            )
            if fresh_gen != job.config_generation:
                raise StaleSyncGenerationError(
                    f"stale_config_generation: job={job.config_generation} "
                    f"connector={fresh_gen}")
            # Lease ownership must still be ours immediately before any graph
            # admission: a heartbeat loss or another worker's reclaim after the
            # poll must not let a stale attempt write points.
            if lease_lost is not None and lease_lost.is_set():
                raise SyncRetryableError("lease_lost")
            try:
                ownership = sc.connector_sync_job_renew(
                    self.cp,
                    org_id=job.org_id,
                    connector_id=job.connector_id,
                    job_id=job.job_id,
                    lock_token=job.lock_token or "",
                    lease_seconds=self.lease_seconds,
                    now=_iso(self._completion_time(now)),
                )
            except Exception as exc:
                raise SyncRetryableError(
                    f"lease_verify_failed: {type(exc).__name__}") from exc
            if not ownership.get("renewed"):
                raise SyncRetryableError("lease_lost")
            if not event_mode and batch is not None:
                refreshed = getattr(batch, "refreshed_credential", None)
                if refreshed:
                    self._persist_refreshed_credential(job, connector, refreshed)
            report: AdmissionReport | None = None
            event_report: EventAdmissionReport | None = None
            if event_mode:
                event_report = self._admit_events(job, connector, events)
                if not isinstance(event_report, EventAdmissionReport):
                    raise SyncPermanentError("admission_door_invalid_report")
                result: dict[str, Any] = {
                    "events_seen": len(events),
                    "events_admitted": event_report.submitted,
                    "events_created": event_report.created,
                    "events_deduped": event_report.deduped,
                    "events_withheld": event_report.withheld,
                }
            else:
                source_type = str(connector.get("source_type") or "")
                admit_fn = self._admit_by_source.get(
                    source_type, self._admit)
                report = admit_fn(job, connector, items)
                if not isinstance(report, AdmissionReport):
                    raise SyncPermanentError("admission_door_invalid_report")
                scope_swept = 0
                sweep_fn = self._admit_sweep_by_source.get(source_type)
                if getattr(batch, "scope_sweep", False) and sweep_fn is not None:
                    scope_swept = int(sweep_fn(job, connector) or 0)
                result = {
                    "items_seen": len(items),
                    "items_admitted": report.submitted,
                    "items_created": report.created,
                    "items_deduped": report.deduped,
                    "items_withheld": report.withheld,
                }
                if scope_swept:
                    result["scope_swept"] = scope_swept
            if batch_metrics:
                result["adapter_metrics"] = dict(batch_metrics)
            completed = None
            last_complete_exc: BaseException | None = None
            for _attempt in range(2):
                try:
                    completed = sc.connector_sync_job_complete(
                        self.cp,
                        org_id=job.org_id,
                        connector_id=job.connector_id,
                        job_id=job.job_id,
                        lock_token=job.lock_token or "",
                        new_cursor=next_cursor,
                        result=result,
                        now=_iso(self._completion_time(now)),
                    )
                    last_complete_exc = None
                    break
                except Exception as exc:
                    last_complete_exc = exc
            if completed is None:
                # The first call may have committed and lost its response; the
                # idempotent retry above resolves that. Two failures = retryable.
                return self._fail_job(
                    job, now,
                    SyncRetryableError(
                        f"complete_rpc_failed: {type(last_complete_exc).__name__}"),
                    retryable=True, elapsed=elapsed,
                    completion_cursor=next_cursor, report=report,
                    event_report=event_report, adapter_metrics=batch_metrics,
                )
            if not completed.get("completed") and not completed.get("already_completed"):
                reason = str(completed.get("reason") or "complete_refused")
                if reason == "stale_config_generation":
                    return self._outcome(
                        job, status="cancelled", elapsed=elapsed,
                        report=report, event_report=event_report,
                        cursor_advanced=False, error=reason,
                        adapter_metrics=batch_metrics,
                    )
                return self._fail_job(
                    job, now, SyncPermanentError(reason),
                    retryable=False, elapsed=elapsed,
                    report=report, event_report=event_report,
                    adapter_metrics=batch_metrics,
                )
            try:
                sc.connector_sync_clear_job_admissions(
                    self.cp, job_id=job.job_id)
            except Exception as exc:
                _logger.warning(
                    "connector_sync clear admission ledger failed job=%s type=%s",
                    job.job_id, type(exc).__name__)
            return self._outcome(
                job, status="done", elapsed=elapsed,
                report=report, event_report=event_report,
                cursor_advanced=bool(completed.get("cursor_advanced")),
                adapter_metrics=batch_metrics,
            )
        except StaleSyncGenerationError as exc:
            return self._fail_job(job, now, exc, retryable=False, elapsed=elapsed)
        except SyncPermanentError as exc:
            return self._fail_job(job, now, exc, retryable=False, elapsed=elapsed)
        except SyncRetryableError as exc:
            return self._fail_job(job, now, exc, retryable=True, elapsed=elapsed)
        except Exception as exc:
            _logger.warning(
                "connector_sync unexpected error job=%s org=%s type=%s",
                job.job_id, job.org_id, type(exc).__name__,
            )
            return self._fail_job(job, now, exc, retryable=True, elapsed=elapsed)

    def _outcome(
        self,
        job: SyncJob,
        *,
        status: str,
        elapsed: Callable[[], float],
        report: AdmissionReport | None = None,
        event_report: EventAdmissionReport | None = None,
        cursor_advanced: bool = False,
        error: str | None = None,
        retry_delay_seconds: int | None = None,
        adapter_metrics: Mapping[str, Any] | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
    ) -> SyncCycleOutcome:
        return SyncCycleOutcome(
            job_id=job.job_id,
            org_id=job.org_id,
            connector_id=job.connector_id,
            status=status,
            attempt=attempt if attempt is not None else job.attempt,
            max_attempts=(max_attempts if max_attempts is not None
                          else job.max_attempts),
            trigger=job.trigger,
            items_admitted=report.submitted if report else 0,
            items_created=report.created if report else 0,
            items_deduped=report.deduped if report else 0,
            items_withheld=report.withheld if report else 0,
            events_admitted=event_report.submitted if event_report else 0,
            events_created=event_report.created if event_report else 0,
            events_deduped=event_report.deduped if event_report else 0,
            events_withheld=event_report.withheld if event_report else 0,
            cursor_advanced=cursor_advanced,
            retry_delay_seconds=retry_delay_seconds,
            error=error,
            duration_seconds=elapsed(),
            adapter_metrics=dict(adapter_metrics or {}),
        )

    def _fail_job(
        self,
        job: SyncJob,
        now: datetime,
        exc: BaseException,
        *,
        retryable: bool,
        elapsed: Callable[[], float],
        completion_cursor: Mapping[str, Any] | None = None,
        report: AdmissionReport | None = None,
        event_report: EventAdmissionReport | None = None,
        adapter_metrics: Mapping[str, Any] | None = None,
    ) -> SyncCycleOutcome:
        error_text = _error_text(exc)
        completed_at = self._completion_time(now)
        delay = 0
        if retryable:
            delay = compute_backoff_seconds(
                job.attempt,
                base=self.backoff_base_seconds,
                cap=self.backoff_cap_seconds,
                jitter=self.backoff_jitter,
                rng=self._rng,
            )
        try:
            receipt = sc.connector_sync_job_fail(
                self.cp,
                org_id=job.org_id,
                connector_id=job.connector_id,
                job_id=job.job_id,
                lock_token=job.lock_token or "",
                error=error_text,
                retryable=retryable,
                retry_delay_seconds=float(delay),
                now=_iso(completed_at),
            )
        except Exception as fail_exc:
            _logger.error(
                "connector_sync fail RPC failed job=%s org=%s type=%s",
                job.job_id, job.org_id, type(fail_exc).__name__,
            )
            return SyncCycleOutcome(
                job_id=job.job_id,
                org_id=job.org_id,
                connector_id=job.connector_id,
                status="error",
                attempt=job.attempt,
                max_attempts=job.max_attempts,
                trigger=job.trigger,
                error=f"{error_text}; fail_rpc_error={type(fail_exc).__name__}"[:2000],
                duration_seconds=elapsed(),
            )
        if not receipt.get("failed"):
            if receipt.get("reason") == "already_completed":
                # The completion committed server-side even though both
                # complete responses were lost. Treat it as done and clear the
                # admission ledger instead of recording an error.
                try:
                    sc.connector_sync_clear_job_admissions(
                        self.cp, job_id=job.job_id)
                except Exception as exc:
                    _logger.warning(
                        "connector_sync clear admission ledger failed job=%s type=%s",
                        job.job_id, type(exc).__name__)
                return self._outcome(
                    job, status="done", elapsed=elapsed, report=report,
                    event_report=event_report, cursor_advanced=False,
                    adapter_metrics=adapter_metrics,
                )
            return self._outcome(
                job, status="error", elapsed=elapsed,
                error=str(receipt.get("reason") or "fail_refused"),
            )
        status = str(receipt.get("status") or "dead_letter")
        return self._outcome(
            job, status=status, elapsed=elapsed,
            cursor_advanced=False,
            retry_delay_seconds=delay if status == "queued" else None,
            error=error_text,
            attempt=int(receipt.get("attempt") or job.attempt),
            max_attempts=int(receipt.get("max_attempts") or job.max_attempts),
        )

    # -- helpers ------------------------------------------------------------

    def _completion_time(self, claim_time: datetime) -> datetime:
        """Timestamp completion/failure when it actually happened.

        ``claim_time`` is the baseline (deterministic tests may pass an explicit
        clock far from wall-clock); a real clock that advanced during the poll
        wins, so backoff delays start at failure time, not claim time.
        """
        current = _as_utc(self._clock())
        return current if current >= claim_time else claim_time

    def _adapter_for(self, source_type: str) -> ConnectorSyncAdapter:
        adapter = self._adapters.get(source_type)
        if adapter is not None:
            return adapter
        # Retryable (not permanent): another worker may own this source type,
        # and a single missing adapter must not park the connector forever.
        raise SyncRetryableError("no_sync_adapter")

    def _persist_refreshed_credential(
        self, job: SyncJob, connector: Mapping[str, Any], credential: str,
    ) -> None:
        """Store a rotated/refreshed provider credential on the connector row.

        Fenced on the job's ``config_generation`` so a stale worker cannot
        overwrite a newer configuration's credential. The plaintext never
        reaches logs or error text; only a bounded exception class name does.
        """
        from tortoise.crypto import encrypt_token

        encrypted = encrypt_token(
            credential,
            org_id=str(connector.get("org_id") or job.org_id),
            table="connectors",
            column="credential_enc",
        )
        try:
            updated = sc.connector_update(
                self.cp,
                str(connector.get("org_id") or job.org_id),
                str(connector.get("id") or job.connector_id),
                credential_enc=encrypted,
                expected_config_generation=int(job.config_generation),
            )
        except Exception as exc:
            raise SyncRetryableError(
                f"credential_persist_failed: {type(exc).__name__}") from exc
        if not updated:
            raise StaleSyncGenerationError(
                f"stale_config_generation: credential persist job={job.config_generation}")
        if isinstance(connector, dict):
            connector["credential_enc"] = encrypted

    def _decrypt_credential(self, connector: Mapping[str, Any]) -> str | None:
        encrypted = connector.get("credential_enc")
        if not encrypted:
            return None
        try:
            from tortoise.crypto import decrypt_token_for

            return decrypt_token_for(
                str(encrypted),
                org_id=str(connector.get("org_id") or ""),
                table="connectors",
                column="credential_enc",
            )
        except Exception:
            # KMS/secret-store transport blips are transient; classify retryable
            # so max_attempts/backoff bound a bad secret without parking the
            # connector on the first outage. Raw crypto error text is dropped.
            raise SyncRetryableError("credential_decrypt_failed") from None

    def _sdk_for(self, connector: Mapping[str, Any]) -> Any:
        if self._sdk_factory is not None:
            return self._sdk_factory(
                org_id=str(connector.get("org_id") or ""),
                graph_id=str(connector.get("graph_id") or ""),
            )
        if self.sdk is None:
            raise SyncPermanentError("no_admission_door_configured")
        self._assert_sdk_scope(connector)
        return self.sdk

    def _assert_sdk_scope(self, connector: Mapping[str, Any]) -> None:
        if self._sdk_factory is not None or self._single_sdk_scope is None:
            return
        scope = (
            str(connector.get("org_id") or ""),
            str(connector.get("graph_id") or ""),
        )
        if scope != self._single_sdk_scope:
            raise SyncRetryableError("sdk_scope_mismatch")

    def _cursor_hits_tombstone(
        self,
        *,
        job: SyncJob,
        connector: Mapping[str, Any],
        cursor: Mapping[str, Any],
    ) -> bool:
        from tortoise.connectors.analytic_base import (
            _erase_tokens,
            _key_scrub_patterns,
        )

        def _scalar_texts(node: Any):
            if isinstance(node, str):
                yield node
            elif isinstance(node, bool):
                yield "true" if node else "false"
            elif isinstance(node, Mapping):
                for key, value in node.items():
                    yield from _scalar_texts(key)
                    yield from _scalar_texts(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    yield from _scalar_texts(value)

        def _numeric_values(node: Any):
            if isinstance(node, bool):
                return
            if isinstance(node, (int, float)):
                with contextlib.suppress(
                        InvalidOperation, ValueError, OverflowError):
                    value = Decimal(str(node))
                    if value.is_finite():
                        yield value
            elif isinstance(node, str):
                if numeric_re.fullmatch(node) and len(node) <= 200:
                    with contextlib.suppress(InvalidOperation, ValueError):
                        value = Decimal(node)
                        if value.is_finite():
                            yield value
            elif isinstance(node, Mapping):
                for value in node.values():
                    yield from _numeric_values(value)
            elif isinstance(node, (list, tuple)):
                for value in node:
                    yield from _numeric_values(value)

        numeric_re = re.compile(
            r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?$")

        try:
            rows = sc.erasure_tombstones_for_connector(
                self.cp,
                org_id=job.org_id,
                connector_id=job.connector_id,
                logical_source_key=_canonical_logical_source_key(connector),
            )
        except Exception as exc:
            raise SyncRetryableError(
                f"cursor_tombstone_check_failed: {type(exc).__name__}") from exc
        texts = list(_scalar_texts(cursor))
        numbers = list(_numeric_values(cursor))
        for row in rows:
            coord = str(row.get("external_coordinate") or "")
            if not coord:
                continue
            tokens = _erase_tokens(coord, ())
            patterns = _key_scrub_patterns(tokens)
            if any(pat.search(text) for text in texts for pat in patterns):
                return True
            for token in tokens:
                if len(token) > 200 or not numeric_re.fullmatch(token):
                    continue
                try:
                    token_number = Decimal(token)
                except (InvalidOperation, ValueError):
                    continue
                if any(value == token_number for value in numbers):
                    return True
        return False

    def _coordinate_admitted(
        self,
        *,
        job: SyncJob,
        connector: Mapping[str, Any],
        coordinate: str,
        logical_key: str,
    ) -> bool:
        from tortoise.connectors.analytic_base import assert_coordinate_admitted

        try:
            return bool(assert_coordinate_admitted(
                self.cp,
                org_id=str(connector.get("org_id") or job.org_id),
                external_coordinate=coordinate,
                connector_id=str(connector.get("id") or job.connector_id),
                logical_source_key=logical_key,
            ))
        except ValueError:
            # Never persist the refused coordinate/PII in last_error/logs.
            raise SyncPermanentError("coordinate_refused") from None

    def _cleanup_admitted_points(
        self,
        sdk: Any,
        *,
        job: SyncJob,
        org_id: str,
        connector_id: str,
        coordinate: str,
    ) -> int:
        """Delete only points this connector's worker created for a coordinate.

        Reads the ledger WITHOUT deleting it, checks the write door can delete,
        then deletes each point and only afterwards removes its ledger row. A
        crash or failed delete leaves the ledger row for the next retry.
        """
        del job  # kept for signature stability
        try:
            point_ids = sc.connector_sync_list_admitted_points(
                self.cp, org_id=org_id, connector_id=connector_id,
                coordinate=coordinate)
        except Exception as exc:
            raise SyncRetryableError(
                f"erasure_cleanup_query_failed: {type(exc).__name__}") from exc
        if not point_ids:
            return 0
        deleter = getattr(sdk, "delete_knowledge", None)
        if not callable(deleter):
            raise SyncPermanentError("admission_door_cannot_compensate_erasure")
        deleted = 0
        for pid in point_ids:
            try:
                if deleter(pid) is not False:
                    deleted += 1
            except Exception as exc:
                raise SyncRetryableError(
                    f"erasure_cleanup_delete_failed: {type(exc).__name__}") from exc
            try:
                sc.connector_sync_delete_admitted_point(
                    self.cp, org_id=org_id, connector_id=connector_id,
                    coordinate=coordinate, point_id=pid)
            except Exception as exc:
                raise SyncRetryableError(
                    f"erasure_cleanup_ledger_failed: {type(exc).__name__}") from exc
        return deleted

    def _default_admit_events(
        self,
        job: SyncJob,
        connector: Mapping[str, Any],
        events: Sequence[ConnectorEvent],
    ) -> EventAdmissionReport:
        """Admit canonical connector events through the journaled SDK door."""
        if not events:
            return EventAdmissionReport()
        sdk = self._sdk_for(connector)
        org_id = str(connector.get("org_id") or job.org_id)
        connector_id = str(connector.get("id") or job.connector_id)
        logical_key = _canonical_logical_source_key(connector)
        admission_scope = {
            "orgId": org_id,
            "graphId": connector.get("graph_id"),
            "connectorId": connector_id,
            "logicalSourceKey": logical_key,
            "admissionScope": connector.get("admission_scope") or "org:default",
        }

        def _gate(event: ConnectorEvent) -> bool:
            coordinate = (event.world_coordinate or event.subject
                          or event.event_id or "").strip()
            if not coordinate:
                return True
            return self._coordinate_admitted(
                job=job, connector=connector,
                coordinate=coordinate, logical_key=logical_key,
            )

        events = tuple(events)
        # Durable admission ledger (the #2639 crash-recovery contract): every
        # newly created event record is recorded under its coordinate so a
        # crashed/retried attempt can clean tombstoned residue even after the
        # pre-write gate withholds the event.
        def _ledger_record(coordinate: str, record_id: str) -> None:
            try:
                sc.connector_sync_record_admitted_points(
                    self.cp, job_id=job.job_id, org_id=org_id,
                    connector_id=connector_id,
                    points=[{"coordinate": coordinate,
                             "point_id": record_id}],
                )
            except Exception as exc:
                raise SyncRetryableError(
                    f"admission_ledger_failed: {type(exc).__name__}") from exc

        def _coord(event: ConnectorEvent) -> str:
            return (event.world_coordinate or event.subject
                    or event.event_id or "").strip()

        # Clean any prior worker-created residue for coordinates already
        # tombstoned (a previous crashed attempt left ledger rows).
        for event in events:
            coordinate = _coord(event)
            if coordinate and not _gate(event):
                self._cleanup_admitted_points(
                    sdk, job=job, org_id=org_id,
                    connector_id=connector_id, coordinate=coordinate)

        report = admit_connector_events(
            sdk, events, coordinate_gate=_gate,
            admission_scope=admission_scope,
            ledger_record=_ledger_record,
        )
        # Post-write compensation for a tombstone landing mid-write: delete
        # ONLY nodes created for the blocked event(s), never peers or
        # pre-existing knowledge; fail closed when compensation is impossible.
        reported_withheld = set(report.withheld_event_ids)
        post_ids = [
            (event.event_id or event.subject)
            for event in events
            if not _gate(event)
            and (event.event_id or event.subject) not in reported_withheld
        ]
        if not post_ids:
            return report
        post_set = set(post_ids)
        coord_by_key = {
            (event.event_id or event.subject): _coord(event)
            for event in events
        }
        # Shared nodes an allowed peer in the same batch still addresses are
        # protected from deletion (their ledger row is still dropped so a later
        # retry cannot delete the peer's node either).
        protected_ids: set[str] = set()
        proj = sdk._get_proj()
        for event in events:
            key = event.event_id or event.subject
            if key in post_set or key in reported_withheld:
                continue
            protected_ids.update(event_record_identities(event))
            urls = event_source_urls(event)
            if urls:
                rows = proj.g.query(
                    "MATCH (s:Source) WHERE s.url IN $urls RETURN s.id",
                    params={"urls": list(urls)},
                ).result_set
                for row in rows:
                    if row and row[0]:
                        protected_ids.add(str(row[0]))
        created_by_event = dict(report.created_record_ids_by_event)
        touched_by_event = dict(report.touched_record_ids_by_event)
        blocked_ids: list[str] = []
        for key in post_ids:
            blocked_ids.extend(created_by_event.get(key, ()))
            blocked_ids.extend(touched_by_event.get(key, ()))
        blocked_ids = list(dict.fromkeys(blocked_ids))
        ids_to_delete = [rid for rid in blocked_ids
                         if rid not in protected_ids]
        if ids_to_delete:
            deleter = getattr(sdk, "delete_knowledge", None)
            if not callable(deleter):
                raise SyncPermanentError(
                    "admission_door_cannot_compensate_erasure")
        for record_id in ids_to_delete:
            try:
                deleter(record_id)
            except Exception as exc:
                raise SyncRetryableError(
                    f"erasure_cleanup_delete_failed: "
                    f"{type(exc).__name__}") from exc
        for key in post_ids:
            coordinate = coord_by_key.get(key, "")
            for record_id in created_by_event.get(key, ()):
                try:
                    sc.connector_sync_delete_admitted_point(
                        self.cp, org_id=org_id,
                        connector_id=connector_id,
                        coordinate=coordinate, point_id=record_id)
                except Exception as exc:
                    raise SyncRetryableError(
                        f"erasure_cleanup_ledger_failed: "
                        f"{type(exc).__name__}") from exc
        created_event_ids = tuple(
            key for key in report.created_event_ids if key not in post_set)
        deleted_set = set(ids_to_delete)
        remaining_ids = tuple(
            rid for rid in report.created_record_ids
            if rid not in deleted_set
        )
        remaining_by_event = tuple(
            (key, tuple(rid for rid in ids if rid not in deleted_set))
            for key, ids in report.created_record_ids_by_event
        )
        remaining_touched = tuple(
            (key, tuple(rid for rid in ids if rid not in deleted_set))
            for key, ids in report.touched_record_ids_by_event
        )
        post_deduped = sum(
            1 for key in post_ids
            if key not in set(report.created_event_ids)
        )
        return EventAdmissionReport(
            submitted=max(0, report.submitted - len(post_ids)),
            created=len(created_event_ids),
            deduped=max(0, report.deduped - post_deduped),
            withheld=report.withheld + len(post_ids),
            records_created=max(0, report.records_created - len(ids_to_delete)),
            records_deduped=report.records_deduped,
            created_record_ids=remaining_ids,
            created_event_ids=created_event_ids,
            withheld_event_ids=report.withheld_event_ids + tuple(post_ids),
            created_record_ids_by_event=remaining_by_event,
            touched_record_ids_by_event=remaining_touched,
        )

    def _default_admit_items(
        self,
        job: SyncJob,
        connector: Mapping[str, Any],
        items: Sequence[ConnectorSyncItem],
    ) -> AdmissionReport:
        if not items:
            return AdmissionReport()
        sdk = self._sdk_for(connector)
        org_id = str(connector.get("org_id") or job.org_id)
        connector_id = str(connector.get("id") or job.connector_id)
        logical_key = _canonical_logical_source_key(connector)
        kept: list[ConnectorSyncItem] = []
        seen: set[str] = set()
        withheld = 0
        for item in items:
            coordinate = (item.external_coordinate or "").strip()
            if coordinate in seen:
                continue
            seen.add(coordinate)
            if not self._coordinate_admitted(
                job=job, connector=connector,
                coordinate=coordinate, logical_key=logical_key,
            ):
                # Erased coordinates stay erased: never resurrect them, and
                # clean up any residue from a crashed earlier attempt.
                self._cleanup_admitted_points(
                    sdk, job=job, org_id=org_id, connector_id=connector_id,
                    coordinate=coordinate)
                withheld += 1
                continue
            kept.append(item)
        if not kept:
            return AdmissionReport(withheld=withheld)

        # Re-check immediately before writing (closes the common tombstone
        # window); the post-write check below compensates the residual race.
        pre_written: list[ConnectorSyncItem] = []
        for item in kept:
            coordinate = (item.external_coordinate or "").strip()
            if not self._coordinate_admitted(
                job=job, connector=connector,
                coordinate=coordinate, logical_key=logical_key,
            ):
                self._cleanup_admitted_points(
                    sdk, job=job, org_id=org_id, connector_id=connector_id,
                    coordinate=coordinate)
                withheld += 1
                continue
            pre_written.append(item)
        kept = pre_written
        if not kept:
            return AdmissionReport(withheld=withheld)

        bundle = build_admission_bundle(job=job, connector=connector, items=kept)
        if not bundle["points"]:
            return AdmissionReport(withheld=withheld)
        # Pre-mint point ids and record the admission ledger BEFORE the graph
        # write so a crash between write and ledger cannot leave unledgered
        # created points. Dedup hits are reconciled after the write below.
        from tortoise.ids import ulid

        bundle_coord_by_ref = {
            str(pt["ref"]): str((pt.get("props") or {})["externalCoordinate"])
            for pt in bundle["points"]
        }
        pre_ids: dict[str, str] = {}
        for pt in bundle["points"]:
            pid = ulid()
            pt["id"] = pid
            pre_ids[str(pt["ref"])] = pid
        pre_entries = [
            {"coordinate": bundle_coord_by_ref[ref], "point_id": pid}
            for ref, pid in pre_ids.items()
        ]
        try:
            sc.connector_sync_record_admitted_points(
                self.cp, job_id=job.job_id, org_id=org_id,
                connector_id=connector_id, points=pre_entries)
        except Exception as exc:
            raise SyncRetryableError(
                f"admission_ledger_failed: {type(exc).__name__}") from exc
        # promotion_policy="gated" is the draft-by-default admission contract:
        # every point with no explicit status is born draft (AD-4).
        try:
            with getattr(
                    sdk, "_connector_ownership_write_scope",
                    contextlib.nullcontext)():
                report = sdk.write_knowledge_batch(
                    bundle, granularity="granular", promotion_policy="gated")
        except Exception as exc:
            from tortoise.exceptions import BundleValidationError, Phase2Error

            if isinstance(exc, BundleValidationError):
                # Phase-1 validation aborted before any graph write: drop the
                # pre-recorded ledger rows and dead-letter permanently.
                for entry in pre_entries:
                    try:
                        sc.connector_sync_delete_admitted_point(
                            self.cp, org_id=org_id,
                            connector_id=connector_id,
                            coordinate=entry["coordinate"],
                            point_id=entry["point_id"])
                    except Exception as exc:
                        _logger.warning(
                            "admission ledger validation cleanup failed "
                            "job=%s type=%s", job.job_id, type(exc).__name__)
                raise SyncPermanentError("admission_bundle_invalid") from None
            if isinstance(exc, (Phase2Error, ValueError)):
                raise SyncPermanentError("admission_validation_failed") from None
            # KEEP the pre-recorded ledger rows: the write is non-transactional
            # and may have created some pre-minted ids before raising. A never-
            # created id is harmless (delete_knowledge returns False and the row
            # is removed), while dropping the row would lose the only record of
            # a created point.
            raise
        if not isinstance(report, Mapping) or not isinstance(report.get("created"), Mapping):
            raise SyncPermanentError("admission_door_invalid_result")
        created = report["created"]
        deduped = report.get("deduped")
        if not isinstance(deduped, Mapping):
            deduped = {}
        created_count = int(created.get("points") or 0)

        results = report.get("results")
        created_by_ref: dict[str, str] = {}
        deduped_coords: set[str] = set()
        if isinstance(results, list):
            for entry in results:
                if not isinstance(entry, Mapping) or entry.get("section") != "points":
                    continue
                ref = str(entry.get("ref") or "")
                result = entry.get("result")
                pid = result.get("id") if isinstance(result, Mapping) else None
                coord = bundle_coord_by_ref.get(ref)
                if not coord or not pid:
                    continue
                if entry.get("deduped"):
                    deduped_coords.add(coord)
                    # The pre-minted id was not created; drop its ledger row.
                    pre_pid = pre_ids.get(ref)
                    if pre_pid:
                        try:
                            sc.connector_sync_delete_admitted_point(
                                self.cp, org_id=org_id,
                                connector_id=connector_id,
                                coordinate=coord, point_id=pre_pid)
                        except Exception as exc:
                            _logger.warning(
                                "admission ledger dedup cleanup failed job=%s type=%s",
                                job.job_id, type(exc).__name__)
                    continue
                actual = str(pid)
                created_by_ref[ref] = actual
                pre_pid = pre_ids.get(ref)
                if pre_pid and pre_pid != actual:
                    # Defensive: explicit ids should be honoured on create.
                    try:
                        sc.connector_sync_record_admitted_points(
                            self.cp, job_id=job.job_id, org_id=org_id,
                            connector_id=connector_id,
                            points=[{"coordinate": coord, "point_id": actual}])
                    except Exception as exc:
                        _logger.warning(
                            "admission ledger id reconcile failed job=%s type=%s",
                            job.job_id, type(exc).__name__)

        # Post-write compensation: if a tombstone landed during the write, the
        # newly created point must not survive; delete ONLY ledger-recorded
        # worker-created points (never a dedup/fold hit onto pre-existing knowledge).
        tombstoned_after = [
            item for item in kept
            if not self._coordinate_admitted(
                job=job, connector=connector,
                coordinate=(item.external_coordinate or "").strip(),
                logical_key=logical_key,
            )
        ]
        if tombstoned_after:
            created_coords = {
                bundle_coord_by_ref[ref] for ref in created_by_ref
            }
            created_tombstoned = 0
            for item in tombstoned_after:
                coordinate = (item.external_coordinate or "").strip()
                self._cleanup_admitted_points(
                    sdk, job=job, org_id=org_id, connector_id=connector_id,
                    coordinate=coordinate)
                if coordinate in created_coords:
                    created_tombstoned += 1
            withheld += len(tombstoned_after)
            created_count = max(0, created_count - created_tombstoned)

        tombstoned_coords = [
            (item.external_coordinate or "").strip()
            for item in tombstoned_after
        ]
        deduped_tombstoned = sum(
            1 for coord in tombstoned_coords if coord in deduped_coords
        )
        deduped_count = max(
            0,
            int(deduped.get("points") or 0) - deduped_tombstoned,
        )
        submitted_count = max(0, len(bundle["points"]) - len(tombstoned_after))
        return AdmissionReport(
            submitted=submitted_count,
            created=created_count,
            deduped=deduped_count,
            withheld=withheld,
        )

    def _emit_metric(self, payload: dict[str, Any]) -> None:
        self._recent_metrics.append(payload)
        if self._metrics_sink is not None:
            try:
                self._metrics_sink(payload)
            except Exception as exc:
                _logger.warning("connector_sync metrics_sink failed type=%s",
                                type(exc).__name__)
        _logger.info("connector_sync metric", extra={"connector_sync": payload})

    def _record_outcome(self, outcome: SyncCycleOutcome) -> None:
        self._stats["last_outcome"] = outcome.status
        if outcome.status == "done":
            self._stats["jobs_done"] += 1
            self._stats["items_admitted"] += outcome.items_admitted
            self._stats["last_success_at"] = _iso(self._clock())
            self._stats["last_error"] = None
        elif outcome.status == "queued":
            self._stats["jobs_retried"] += 1
            self._stats["last_error"] = outcome.error
        elif outcome.status == "dead_letter":
            self._stats["jobs_dead_lettered"] += 1
            self._stats["last_error"] = outcome.error
        elif outcome.status == "cancelled":
            self._stats["jobs_cancelled"] += 1
            self._stats["last_error"] = outcome.error
        else:
            self._stats["jobs_errored"] += 1
            self._stats["last_error"] = outcome.error
        self._emit_metric(outcome.as_metrics())
