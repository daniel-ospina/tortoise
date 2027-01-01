"""Option B-tx Postgres driver and authoritative post-commit fold for ``dmeer.outcome_sink.v1``.

Implements the transactional hosted receipt path backed by
``public.outcome_sink_receipts``:

1. Preliminary lookup (borrow site 1) — route-owned ``READ COMMITTED`` read.
2. Locked quota recheck (borrow site 2) — bounded ``'outcome-sink:'`` advisory
   lock + ``READ COMMITTED`` re-read before ever finalizing HTTP ``402``.
3. Atomic dual-write transaction (borrow site 3) — ``reading_event_lock_for``
   acquired BEFORE borrowing ``pg_tx_conn``, shared advisory lock, ``READ COMMITTED``
   re-read, ``INSERT ... ON CONFLICT DO NOTHING RETURNING event_id``, insert-only
   ``EventRecorded`` via ``sdk._create_event`` inside ``cache_fold_denial_scope``,
   ``_write_outcome_scope(strict_durable=True)``, ``_use_analytic_tx_conn``,
   ``_require_record_owned_ordinal``, and ``_use_insert_only_event_key``,
   pre-commit outcome verification, ``TRANSACTION_STATUS_INTRANS`` + 3-table SQL
   existence proof, then ``pg_tx_conn.commit()``.
4. Isolated ambiguous-commit reconciliation (borrow site 4) — brand-new
   route-owned connection + shared advisory lock + strict 10-column validation
   before ``commit_attempt_id`` branching.
5. Unified once-only ``finalize_outcome_winning_commit`` + authoritative
   post-commit deferred FalkorDB fold reconciliation (borrow site 5) — pre-fold
   and post-fold ``public.event`` reads with guarded Cypher and SKOS pin/edge
   parity.
"""
from __future__ import annotations

import contextlib
import logging
import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ._record_errors import OutcomeSinkRecordUnavailableError
from .allowance_gate import build_cache_fold_disclosure, cache_fold_denial_scope
from .live import reading_event_lock_for
from .outcome_sink import (
    OUTCOME_SINK_SCHEMA_VERSION,
    ValidatedPgReceipt,
    _payloads_equal,
    _validate_pg_receipt_row,
    _validate_stored_outcome_disclosure,
    build_outcome_event_spec,
)

_logger = logging.getLogger(__name__)

_ADVISORY_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock("
    "hashtextextended('outcome-sink:' || %s || ':' || %s || ':' || %s, 0))"
)
_SELECT_RECEIPT_SQL = (
    "SELECT org_id, graph_id, receipt_id, metrics_window, event_id, "
    "schema_version, payload_json, cache_fold_disclosure, "
    "commit_attempt_id, created_at "
    "FROM public.outcome_sink_receipts "
    "WHERE org_id = %s AND graph_id = %s AND receipt_id = %s AND metrics_window = %s"
)
_INSERT_RECEIPT_SQL = (
    "INSERT INTO public.outcome_sink_receipts "
    "(org_id, graph_id, receipt_id, metrics_window, event_id, schema_version, "
    " payload_json, cache_fold_disclosure, commit_attempt_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::uuid) "
    "ON CONFLICT (org_id, graph_id, receipt_id, metrics_window) DO NOTHING "
    "RETURNING event_id"
)
_PRE_COMMIT_PROOF_SQL = (
    "SELECT 1 "
    "FROM public.outcome_sink_receipts r "
    "JOIN public.journal_event j "
    "  ON j.org_id = r.org_id AND j.graph_id = r.graph_id AND j.seq = %s "
    "JOIN public.event e "
    "  ON e.org_id = r.org_id AND e.graph_id = r.graph_id AND e.node_key = r.event_id "
    "WHERE r.org_id = %s AND r.graph_id = %s AND r.receipt_id = %s "
    "  AND r.metrics_window = %s AND r.commit_attempt_id = %s::uuid "
    "  AND j.event_type = 'EventRecorded' AND j.payload->>'id' = r.event_id "
    "LIMIT 1"
)
_SELECT_EVENT_ROW_SQL = (
    "SELECT * FROM public.event WHERE org_id = %s AND graph_id = %s AND node_key = %s LIMIT 1"
)


class OutcomeSinkTxError(Exception):
    """Structured error carrying HTTP status, public code, field, and fixed text."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.field = field
        self.public_message = message


@dataclass
class _TxControl:
    committed: bool = False
    uncertain: bool = False


@dataclass
class OutcomeTxResult:
    """Result returned by lookup / recheck / Option B-tx / reconciliation."""

    status: str  # "accepted" | "duplicate"
    http_status: int  # 201 | 200
    body: dict[str, Any]
    winning_commit: bool = False
    reconciled: bool = False
    event_id: str = ""
    canonical_graph_id: str = ""
    window: str = ""
    validated_disclosure: dict[str, Any] | None = None
    post_commit_hooks: list[Callable[[], None]] = field(default_factory=list)
    deferred_applies: list[Callable[[], Any]] = field(default_factory=list)
    committed_event_row: dict[str, Any] | None = None
    _finalized: bool = False


def _pgcode(exc: BaseException | None) -> str | None:
    seen: set[int] = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, "pgcode", None)
        if isinstance(code, str) and code:
            return code
        cur = cur.__cause__ or cur.__context__
    return None


def _is_undefined_table(exc: BaseException) -> bool:
    return _pgcode(exc) == "42P01"


def _is_unique_violation(exc: BaseException) -> bool:
    return _pgcode(exc) == "23505"


def _is_retryable_pg_error(exc: BaseException) -> bool:
    return _pgcode(exc) in ("40P01", "40001")


def _build_success_body(
    *,
    status: str,
    canonical_graph_id: str,
    receipt_id: str,
    window: str,
    canonical_key: str,
    event_id: str,
    disclosure: dict[str, Any] | None,
) -> dict[str, Any]:
    accepted = status == "accepted"
    body: dict[str, Any] = {
        "schema_version": OUTCOME_SINK_SCHEMA_VERSION,
        "status": status,
        "accepted": accepted,
        "duplicate": not accepted,
        "idempotent": True,
        "graph_id": canonical_graph_id,
        "receipt_id": receipt_id,
        "window": window,
        "key": canonical_key,
        "event_id": event_id,
    }
    if disclosure is not None:
        body.update(disclosure)
    return body


def _acquire_outcome_advisory_lock(
    cur: Any, pg_org_id: str, pg_graph_id: str, expected_event_id: str,
) -> None:
    cur.execute(_ADVISORY_LOCK_SQL, (pg_org_id, pg_graph_id, expected_event_id))


@contextlib.contextmanager
def _route_pg_tx(sdk: Any, pg_org_id: str):
    """Borrow one route-owned pooled connection with explicit READ COMMITTED and rollback/discard."""
    from . import record_allocator, record_projection, record_writer

    ctrl = _TxControl()
    with sdk._open_pg_record() as conn:
        try:
            cur = record_projection.scope_connection(conn, pg_org_id)
            try:
                record_allocator.require_read_committed(conn)
                yield conn, cur, ctrl
            finally:
                with contextlib.suppress(Exception):
                    cur.close()
        except BaseException:
            if ctrl.uncertain:
                with contextlib.suppress(Exception):
                    record_writer.discard_connection(conn)
            elif not ctrl.committed:
                try:
                    conn.rollback()
                except Exception:
                    with contextlib.suppress(Exception):
                        record_writer.discard_connection(conn)
            raise
        else:
            if ctrl.uncertain:
                with contextlib.suppress(Exception):
                    record_writer.discard_connection(conn)
            elif not ctrl.committed:
                try:
                    conn.rollback()
                except Exception:
                    with contextlib.suppress(Exception):
                        record_writer.discard_connection(conn)


def _fetch_and_validate_receipt(
    cur: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    receipt_id: str,
    window: str,
) -> ValidatedPgReceipt | None:
    cur.execute(_SELECT_RECEIPT_SQL, (pg_org_id, pg_graph_id, receipt_id, window))
    row = cur.fetchone()
    if row is None:
        return None
    from .outcome_sink import OutcomeSinkCorruptionError

    try:
        return _validate_pg_receipt_row(
            row,
            pg_org_id=pg_org_id,
            pg_graph_id=pg_graph_id,
            canonical_graph_id=canonical_graph_id,
            expected_receipt_id=receipt_id,
            expected_window=window,
        )
    except OutcomeSinkCorruptionError as exc:
        raise OutcomeSinkTxError(
            500, "outcome_sink_corrupt", "Stored receipt failed integrity verification.",
        ) from exc


def _classify_existing_receipt(
    validated: ValidatedPgReceipt,
    *,
    canonical_graph_id: str,
    canonical_key: str,
    normalized_payload: Mapping[str, Any],
) -> OutcomeTxResult:
    if not _payloads_equal(validated.payload, normalized_payload):
        raise OutcomeSinkTxError(
            409,
            "outcome_sink_conflict",
            "Receipt already recorded with a different payload.",
            field="receipt_id",
        )
    return OutcomeTxResult(
        status="duplicate",
        http_status=200,
        body=_build_success_body(
            status="duplicate",
            canonical_graph_id=canonical_graph_id,
            receipt_id=validated.receipt_id,
            window=validated.metrics_window,
            canonical_key=canonical_key,
            event_id=validated.event_id,
            disclosure=validated.cache_fold_disclosure,
        ),
        winning_commit=False,
        event_id=validated.event_id,
        canonical_graph_id=canonical_graph_id,
        window=validated.metrics_window,
        validated_disclosure=validated.cache_fold_disclosure,
    )


def _map_pg_exception(exc: BaseException) -> OutcomeSinkTxError:
    if isinstance(exc, OutcomeSinkTxError):
        return exc
    from .outcome_sink import OutcomeSinkCorruptionError, OutcomeSinkUnavailableError

    if isinstance(exc, OutcomeSinkCorruptionError):
        return OutcomeSinkTxError(
            500, "outcome_sink_corrupt", "Stored receipt failed integrity verification.",
        )
    if isinstance(exc, OutcomeSinkUnavailableError):
        return OutcomeSinkTxError(
            503,
            "outcome_sink_unavailable",
            "Outcome receipt storage is temporarily unavailable; retry the identical payload.",
        )
    if _is_undefined_table(exc) or _is_retryable_pg_error(exc):
        return OutcomeSinkTxError(
            503,
            "outcome_sink_unavailable",
            "Outcome receipt storage is temporarily unavailable; retry the identical payload.",
        )
    if _is_unique_violation(exc):
        return OutcomeSinkTxError(
            500,
            "outcome_sink_corrupt",
            "Outcome receipt collided with an existing record identity.",
        )
    return OutcomeSinkTxError(
        503,
        "outcome_sink_unavailable",
        "Outcome receipt storage is temporarily unavailable; retry the identical payload.",
    )


def preliminary_lookup_pg(
    sdk: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    canonical_key: str,
    normalized_payload: Mapping[str, Any],
) -> OutcomeTxResult | None:
    """Borrow site 1: unlocked preliminary READ COMMITTED receipt lookup."""
    receipt_id = normalized_payload["receipt_id"]
    window = normalized_payload["metrics_snapshot"]["window"]
    try:
        with _route_pg_tx(sdk, pg_org_id) as (_conn, cur, _ctrl):
            validated = _fetch_and_validate_receipt(
                cur,
                pg_org_id=pg_org_id,
                pg_graph_id=pg_graph_id,
                canonical_graph_id=canonical_graph_id,
                receipt_id=receipt_id,
                window=window,
            )
            if validated is None:
                return None
            return _classify_existing_receipt(
                validated,
                canonical_graph_id=canonical_graph_id,
                canonical_key=canonical_key,
                normalized_payload=normalized_payload,
            )
    except OutcomeSinkTxError:
        raise
    except Exception as exc:
        raise _map_pg_exception(exc) from exc


def locked_quota_recheck_pg(
    sdk: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    canonical_key: str,
    expected_event_id: str,
    normalized_payload: Mapping[str, Any],
) -> OutcomeTxResult | None:
    """Borrow site 2: advisory-locked READ COMMITTED recheck before returning HTTP 402."""
    receipt_id = normalized_payload["receipt_id"]
    window = normalized_payload["metrics_snapshot"]["window"]
    try:
        with _route_pg_tx(sdk, pg_org_id) as (_conn, cur, _ctrl):
            _acquire_outcome_advisory_lock(cur, pg_org_id, pg_graph_id, expected_event_id)
            validated = _fetch_and_validate_receipt(
                cur,
                pg_org_id=pg_org_id,
                pg_graph_id=pg_graph_id,
                canonical_graph_id=canonical_graph_id,
                receipt_id=receipt_id,
                window=window,
            )
            if validated is None:
                return None
            return _classify_existing_receipt(
                validated,
                canonical_graph_id=canonical_graph_id,
                canonical_key=canonical_key,
                normalized_payload=normalized_payload,
            )
    except OutcomeSinkTxError:
        raise
    except Exception as exc:
        raise _map_pg_exception(exc) from exc


def _is_intrans(conn: Any) -> bool:
    try:
        import psycopg2.extensions as _pg_ext
    except ImportError:
        return False
    info = getattr(conn, "info", None)
    status = getattr(info, "transaction_status", None)
    return status == _pg_ext.TRANSACTION_STATUS_INTRANS


def reconcile_ambiguous_commit_pg(
    sdk: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    canonical_key: str,
    expected_event_id: str,
    normalized_payload: Mapping[str, Any],
    this_attempt_id: uuid.UUID,
    expected_disclosure: dict[str, Any] | None,
    post_commit_hooks: list[Callable[[], None]],
) -> OutcomeTxResult:
    """Borrow site 4: isolated advisory-locked reconciliation on a brand-new connection."""
    receipt_id = normalized_payload["receipt_id"]
    window = normalized_payload["metrics_snapshot"]["window"]
    try:
        with _route_pg_tx(sdk, pg_org_id) as (_conn, cur, _ctrl):
            _acquire_outcome_advisory_lock(cur, pg_org_id, pg_graph_id, expected_event_id)
            validated = _fetch_and_validate_receipt(
                cur,
                pg_org_id=pg_org_id,
                pg_graph_id=pg_graph_id,
                canonical_graph_id=canonical_graph_id,
                receipt_id=receipt_id,
                window=window,
            )
    except OutcomeSinkTxError:
        raise
    except Exception as exc:
        raise _map_pg_exception(exc) from exc

    if validated is None:
        raise OutcomeSinkTxError(
            503,
            "outcome_sink_unavailable",
            "Outcome receipt commit status could not be confirmed; retry the identical payload.",
        )

    if validated.commit_attempt_id == this_attempt_id:
        if (
            not _payloads_equal(validated.payload, normalized_payload)
            or validated.cache_fold_disclosure != expected_disclosure
        ):
            raise OutcomeSinkTxError(
                500,
                "outcome_sink_corrupt",
                "Reconciled receipt disagrees with the submitted outcome payload.",
            )
        return OutcomeTxResult(
            status="accepted",
            http_status=201,
            body=_build_success_body(
                status="accepted",
                canonical_graph_id=canonical_graph_id,
                receipt_id=receipt_id,
                window=window,
                canonical_key=canonical_key,
                event_id=validated.event_id,
                disclosure=validated.cache_fold_disclosure,
            ),
            winning_commit=True,
            reconciled=True,
            event_id=validated.event_id,
            canonical_graph_id=canonical_graph_id,
            window=window,
            validated_disclosure=validated.cache_fold_disclosure,
            post_commit_hooks=list(post_commit_hooks),
            deferred_applies=[],
            committed_event_row=None,
        )

    return _classify_existing_receipt(
        validated,
        canonical_graph_id=canonical_graph_id,
        canonical_key=canonical_key,
        normalized_payload=normalized_payload,
    )


def execute_option_b_tx(
    sdk: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    canonical_graph_id: str,
    canonical_key: str,
    expected_event_id: str,
    normalized_payload: Mapping[str, Any],
    denial: Any,
) -> OutcomeTxResult:
    """Borrow site 3: single ACID Option B-tx transaction writing receipt + EventRecorded."""
    import json

    from . import cache_projection, live_write, record_writer
    from . import sdk as _sdk_mod
    from .connectors.analytic_base import IncompleteFeedProjectionError
    from .outcome_sink import OutcomeSinkCorruptionError
    from .quota import QuotaExceededError
    from .record_projection import OutcomeSinkCollisionError

    log = sdk._get_event_log() if hasattr(sdk, "_get_event_log") else None
    if log is None or getattr(log, "durable", False) is not True:
        raise OutcomeSinkTxError(
            503,
            "outcome_sink_unavailable",
            "Durable event log is required for transactional outcome ingestion.",
        )

    receipt_id = normalized_payload["receipt_id"]
    window = normalized_payload["metrics_snapshot"]["window"]
    raw_disclosure = build_cache_fold_disclosure(denial) if denial is not None else None
    try:
        expected_disclosure = _validate_stored_outcome_disclosure(raw_disclosure)
    except OutcomeSinkCorruptionError as exc:
        raise OutcomeSinkTxError(
            500, "outcome_sink_corrupt", "Cache-fold disclosure failed validation.",
        ) from exc

    attempt_uuid = uuid.uuid4()
    post_commit_hooks: list[Callable[[], None]] = []
    deferred_applies: list[Callable[[], Any]] = []
    committed_event_row: dict[str, Any] | None = None
    commit_attempted = False

    with reading_event_lock_for(expected_event_id):
        try:
            with _route_pg_tx(sdk, pg_org_id) as (pg_tx_conn, cur, ctrl):
                _acquire_outcome_advisory_lock(cur, pg_org_id, pg_graph_id, expected_event_id)

                existing = _fetch_and_validate_receipt(
                    cur,
                    pg_org_id=pg_org_id,
                    pg_graph_id=pg_graph_id,
                    canonical_graph_id=canonical_graph_id,
                    receipt_id=receipt_id,
                    window=window,
                )
                if existing is not None:
                    return _classify_existing_receipt(
                        existing,
                        canonical_graph_id=canonical_graph_id,
                        canonical_key=canonical_key,
                        normalized_payload=normalized_payload,
                    )

                try:
                    cur.execute(
                        _INSERT_RECEIPT_SQL,
                        (
                            pg_org_id,
                            pg_graph_id,
                            receipt_id,
                            window,
                            expected_event_id,
                            OUTCOME_SINK_SCHEMA_VERSION,
                            json.dumps(normalized_payload, sort_keys=True),
                            json.dumps(expected_disclosure) if expected_disclosure is not None else None,
                            str(attempt_uuid),
                        ),
                    )
                except Exception as exc:
                    if _is_unique_violation(exc):
                        raise OutcomeSinkTxError(
                            500,
                            "outcome_sink_corrupt",
                            "Outcome receipt collided with an existing record identity.",
                        ) from exc
                    raise _map_pg_exception(exc) from exc

                inserted_row = cur.fetchone()
                if inserted_row is None:
                    winner = _fetch_and_validate_receipt(
                        cur,
                        pg_org_id=pg_org_id,
                        pg_graph_id=pg_graph_id,
                        canonical_graph_id=canonical_graph_id,
                        receipt_id=receipt_id,
                        window=window,
                    )
                    if winner is None:
                        raise OutcomeSinkTxError(
                            503,
                            "outcome_sink_unavailable",
                            "Outcome receipt winner could not be observed; retry the identical payload.",
                        )
                    return _classify_existing_receipt(
                        winner,
                        canonical_graph_id=canonical_graph_id,
                        canonical_key=canonical_key,
                        normalized_payload=normalized_payload,
                    )

                built_event_id, event_name, event_props = build_outcome_event_spec(
                    canonical_key, normalized_payload,
                )
                if built_event_id != expected_event_id:
                    raise OutcomeSinkTxError(
                        500, "outcome_sink_corrupt", "Derived outcome event ID mismatch.",
                    )

                ws: list[Any] = []
                rs: list[Any] = []
                try:
                    defer_tok = _sdk_mod._deferred_graph_cache_applies.set(deferred_applies)
                    try:
                        with (
                            cache_fold_denial_scope(denial),
                            _sdk_mod._write_outcome_scope(
                                write_sink=ws, record_sink=rs, strict_durable=True,
                            ),
                            record_writer._use_analytic_tx_conn(
                                pg_tx_conn, pg_org_id, pg_graph_id,
                            ) as hooks,
                            live_write._require_record_owned_ordinal(),
                            record_writer._use_insert_only_event_key(
                                pg_org_id, pg_graph_id, expected_event_id,
                            ),
                        ):
                            sdk._create_event(
                                event_name,
                                "occurrence",
                                _server_id=expected_event_id,
                                **event_props,
                            )
                            skip_disclosure = _sdk_mod._cache_fold_disclosure_payload()
                        post_commit_hooks = hooks
                    finally:
                        _sdk_mod._deferred_graph_cache_applies.reset(defer_tok)
                except OutcomeSinkCollisionError as exc:
                    raise OutcomeSinkTxError(
                        500,
                        "outcome_sink_corrupt",
                        "Outcome event collided with an existing event row.",
                    ) from exc
                except (
                    OutcomeSinkRecordUnavailableError,
                    IncompleteFeedProjectionError,
                    QuotaExceededError,
                    _sdk_mod.WriteNotLandedError,
                ) as exc:
                    raise OutcomeSinkTxError(
                        503,
                        "outcome_sink_unavailable",
                        "Outcome receipt storage is temporarily unavailable; retry the identical payload.",
                    ) from exc

                # Step 5: strict pre-commit outcome verification.
                if len(ws) != 1 or len(rs) != 1:
                    raise OutcomeSinkTxError(
                        503,
                        "outcome_sink_unavailable",
                        "Outcome write did not produce exactly one durable record emission.",
                    )
                lw = ws[0]
                rec = lw.record
                if (
                    lw.event.get("type") != "EventRecorded"
                    or lw.event.get("id") != expected_event_id
                    or lw.appended is not False
                    or lw.seq is not None
                    or rec is None
                    or rs[0] is not rec
                    or getattr(rec, "applied", False) is not True
                    or getattr(rec, "events", None) != 1
                    or not isinstance(getattr(rec, "first_seq", None), int)
                    or rec.first_seq <= 0
                    or rec.first_seq != getattr(rec, "last_seq", None)
                ):
                    raise OutcomeSinkTxError(
                        503,
                        "outcome_sink_unavailable",
                        "Outcome write did not commit a verified record-owned Event ordinal.",
                    )
                allocated_seq = rec.first_seq

                # Skip-vs-disclosure parity check before commit.
                if denial is not None:
                    if deferred_applies or skip_disclosure != expected_disclosure:
                        raise OutcomeSinkTxError(
                            500,
                            "outcome_sink_corrupt",
                            "Cache-fold skip state disagreed with persisted disclosure.",
                        )
                else:
                    if (
                        expected_disclosure is not None
                        or not deferred_applies
                        or bool(skip_disclosure)
                    ):
                        raise OutcomeSinkTxError(
                            500,
                            "outcome_sink_corrupt",
                            "Non-denied outcome write had unexpected cache-fold skip state.",
                        )

                # Step 6a: transaction_status MUST be INTRANS before issuing proof SQL.
                if not _is_intrans(pg_tx_conn):
                    raise OutcomeSinkTxError(
                        503,
                        "outcome_sink_unavailable",
                        "Outcome transaction entered an unhealthy state before commit.",
                    )

                # Step 6b: 3-table SQL existence proof (both denial states).
                cur.execute(
                    _PRE_COMMIT_PROOF_SQL,
                    (
                        allocated_seq,
                        pg_org_id,
                        pg_graph_id,
                        receipt_id,
                        window,
                        str(attempt_uuid),
                    ),
                )
                if cur.fetchone() is None:
                    raise OutcomeSinkTxError(
                        503,
                        "outcome_sink_unavailable",
                        "Outcome transaction failed pre-commit durability verification.",
                    )

                if denial is None:
                    committed_rows = cache_projection._rows(
                        cur,
                        _SELECT_EVENT_ROW_SQL,
                        (pg_org_id, pg_graph_id, expected_event_id),
                    )
                    if len(committed_rows) != 1:
                        raise OutcomeSinkTxError(
                            503,
                            "outcome_sink_unavailable",
                            "Committed event row could not be captured for post-commit fold.",
                        )
                    committed_event_row = committed_rows[0]

                # Step 7: commit atomically.
                commit_attempted = True
                try:
                    pg_tx_conn.commit()
                    ctrl.committed = True
                except BaseException:
                    ctrl.uncertain = True
                    raise
        except OutcomeSinkTxError:
            raise
        except Exception as exc:
            if not commit_attempted:
                raise _map_pg_exception(exc) from exc
            # Commit outcome is ambiguous — original connection is already rolled back/discarded.
            return reconcile_ambiguous_commit_pg(
                sdk,
                pg_org_id=pg_org_id,
                pg_graph_id=pg_graph_id,
                canonical_graph_id=canonical_graph_id,
                canonical_key=canonical_key,
                expected_event_id=expected_event_id,
                normalized_payload=normalized_payload,
                this_attempt_id=attempt_uuid,
                expected_disclosure=expected_disclosure,
                post_commit_hooks=post_commit_hooks,
            )

    return OutcomeTxResult(
        status="accepted",
        http_status=201,
        body=_build_success_body(
            status="accepted",
            canonical_graph_id=canonical_graph_id,
            receipt_id=receipt_id,
            window=window,
            canonical_key=canonical_key,
            event_id=expected_event_id,
            disclosure=expected_disclosure,
        ),
        winning_commit=True,
        reconciled=False,
        event_id=expected_event_id,
        canonical_graph_id=canonical_graph_id,
        window=window,
        validated_disclosure=expected_disclosure,
        post_commit_hooks=post_commit_hooks,
        deferred_applies=deferred_applies,
        committed_event_row=committed_event_row,
    )


def _read_authoritative_event_row(
    sdk: Any, pg_org_id: str, pg_graph_id: str, expected_event_id: str,
) -> dict[str, Any] | None:
    """Borrow site 5: short route-owned READ COMMITTED read of ``public.event``."""
    from . import cache_projection

    with _route_pg_tx(sdk, pg_org_id) as (_conn, cur, _ctrl):
        rows = cache_projection._rows(
            cur,
            _SELECT_EVENT_ROW_SQL,
            (pg_org_id, pg_graph_id, expected_event_id),
        )
        return rows[0] if rows else None


def _build_authoritative_event_props(
    row: Mapping[str, Any], expected_event_id: str,
) -> tuple[dict[str, Any], list[tuple[str, str]], dict[str, Any]]:
    from . import cache_projection

    auth_node = cache_projection.node_from_row("Event", row)
    stmt = cache_projection.node_statement(auth_node)
    auth_props = dict(stmt.params.get("props") or {})
    auth_props["id"] = expected_event_id
    auth_props["eventId"] = expected_event_id
    vector_clauses: list[tuple[str, str]] = []
    extra_params: dict[str, Any] = {}
    for prop in sorted(cache_projection.stored_vector_props()):
        if prop in stmt.params:
            extra_params[prop] = stmt.params[prop]
            form = f"${prop}" if f"e.{prop} = ${prop}" in stmt.cypher or f"n.{prop} = ${prop}" in stmt.cypher else f"vecf32(${prop})"
            vector_clauses.append((prop, form))
    return auth_props, vector_clauses, extra_params


def _vector_set_sql(vector_clauses: list[tuple[str, str]]) -> str:
    if not vector_clauses:
        return ""
    return ", " + ", ".join(f"e.{prop} = {form}" for prop, form in vector_clauses)


def _fetch_observed_cache_props(proj: Any, expected_event_id: str) -> dict[str, Any] | None:
    rows = proj.g.query(
        "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid RETURN properties(e) LIMIT 1",
        params={"eid": expected_event_id},
    ).result_set
    if not rows or not rows[0] or not isinstance(rows[0][0], Mapping):
        return None
    return dict(rows[0][0])


def _build_observed_props_guard(
    observed_cache_props: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any]] | None:
    """Build a FalkorDB-safe per-key optimistic property guard (avoids #7369 dict degradation)."""
    from . import cache_projection

    if observed_cache_props is None:
        return None
    vector_props = cache_projection.stored_vector_props()
    clauses = ["size(keys(e)) = $__obs_len"]
    guard_params: dict[str, Any] = {"__obs_len": len(observed_cache_props)}
    for idx, (k, v) in enumerate(sorted(observed_cache_props.items())):
        if not isinstance(k, str) or not k or "\x00" in k:
            return None
        if isinstance(v, dict) or (isinstance(v, float) and not math.isfinite(v)):
            return None
        ek = "`" + k.replace("`", "``") + "`"
        pname = f"__obs_v_{idx}"
        if v is None:
            clauses.append(f"e.{ek} IS NULL")
        elif (
            k in vector_props
            and isinstance(v, list)
            and len(v) > 0
            and all(
                isinstance(x, (int, float))
                and not isinstance(x, bool)
                and math.isfinite(float(x))
                for x in v
            )
        ):
            clauses.append(f"e.{ek} = vecf32(${pname})")
            guard_params[pname] = list(v)
        elif isinstance(v, float):
            tol = 1e-13 * (1.0 + abs(v))
            clauses.append(f"(e.{ek} >= ${pname}_lo AND e.{ek} <= ${pname}_hi)")
            guard_params[f"{pname}_lo"] = v - tol
            guard_params[f"{pname}_hi"] = v + tol
        elif isinstance(v, list) and any(isinstance(x, float) for x in v):
            if any(
                isinstance(x, dict) or (isinstance(x, float) and not math.isfinite(x))
                for x in v
            ):
                return None
            clauses.append(f"size(e.{ek}) = ${pname}_len")
            guard_params[f"{pname}_len"] = len(v)
            for j, x in enumerate(v):
                if isinstance(x, float):
                    tol = 1e-13 * (1.0 + abs(x))
                    clauses.append(f"(e.{ek}[{j}] >= ${pname}_lo_{j} AND e.{ek}[{j}] <= ${pname}_hi_{j})")
                    guard_params[f"{pname}_lo_{j}"] = x - tol
                    guard_params[f"{pname}_hi_{j}"] = x + tol
                else:
                    clauses.append(f"e.{ek}[{j}] = ${pname}_{j}")
                    guard_params[f"{pname}_{j}"] = x
        else:
            clauses.append(f"e.{ek} = ${pname}")
            guard_params[pname] = v
    return " AND ".join(clauses), guard_params


def _sync_authoritative_kind_and_pins(
    proj: Any,
    row: Mapping[str, Any],
    auth_props: Mapping[str, Any],
    expected_event_id: str,
    *,
    already_cleared_inferred_pin: bool = False,
) -> None:
    from . import cache_projection

    explicit_pins = cache_projection._explicit_type_pins(row)
    rows: Any = ()
    if "kind" in explicit_pins:
        rows = proj._apply_type_pins(
            "Event", "id", expected_event_id, {"kind": explicit_pins["kind"]},
        )
    elif not already_cleared_inferred_pin:
        proj.g.query(
            "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
            "WITH e, 'skos:Event:' + coalesce(e.eventId, e.id) AS pinKey "
            "OPTIONAL MATCH (p:Meta {key: pinKey}) DELETE p",
            params={"eid": expected_event_id},
        )
    ev_kcid = (
        (rows[0][0] if rows else None)
        or auth_props.get("kindConceptId")
        or proj._resolve_live_kind_concept_id(
            auth_props.get("eventKind", ""),
            table="event",
            explicit_id=None,
            fallback_to_other=False,
        )
    )
    proj._sync_entity_kind_concept_edges(
        "Event",
        "id",
        expected_event_id,
        kind_concept_id=ev_kcid,
        supplied=None,
    )


def _apply_outcome_deferred_cache_fold(
    sdk: Any,
    *,
    pg_org_id: str,
    pg_graph_id: str,
    expected_event_id: str,
    deferred_applies: list[Callable[[], Any]],
    committed_event_row: dict[str, Any] | None,
) -> None:
    """Authoritatively reconcile a non-denied post-commit deferred FalkorDB fold."""
    from . import cache_projection
    from .sdk import _live_write_scope

    proj = sdk._get_proj()
    with reading_event_lock_for(expected_event_id):
        pg_pre = _read_authoritative_event_row(sdk, pg_org_id, pg_graph_id, expected_event_id)
        if pg_pre is None:
            # Competing DELETE after commit: do not resurrect :Event.
            return

        observed_cache_props: dict[str, Any] | None
        if committed_event_row is not None and pg_pre == committed_event_row:
            explicit_pins = cache_projection._explicit_type_pins(pg_pre)
            if "kind" not in explicit_pins:
                with sdk._record_tenant_scope(), _live_write_scope("create_entity"):
                    proj.g.query(
                        "OPTIONAL MATCH (p:Meta {key: $pin_key}) DELETE p",
                        params={"pin_key": f"skos:Event:{expected_event_id}"},
                    )
            for apply_fn in deferred_applies:
                apply_fn()
            observed_cache_props = _fetch_observed_cache_props(proj, expected_event_id)
        else:
            auth_props, vec_clauses, vec_params = _build_authoritative_event_props(
                pg_pre, expected_event_id,
            )
            vec_sql = _vector_set_sql(vec_clauses)
            params = {"eid": expected_event_id, "auth_props": auth_props, **vec_params}
            with sdk._record_tenant_scope(), _live_write_scope("create_entity"):
                res = proj.g.query(
                    "MATCH (e:Event) WHERE e.id = $eid OR e.eventId = $eid "
                    f"SET e = $auth_props{vec_sql} RETURN count(e)",
                    params=params,
                ).result_set
                matched = int(res[0][0]) if res and res[0] else 0
                if matched == 0:
                    proj.g.query(
                        f"CREATE (e:Event {{id: $eid}}) SET e = $auth_props{vec_sql}",
                        params=params,
                    )
                _sync_authoritative_kind_and_pins(
                    proj, pg_pre, auth_props, expected_event_id,
                )
            observed_cache_props = _fetch_observed_cache_props(proj, expected_event_id)

        # Post-fold authoritative re-read & guarded corrective Cypher.
        pg_post = _read_authoritative_event_row(sdk, pg_org_id, pg_graph_id, expected_event_id)
        if pg_post is None:
            guard = _build_observed_props_guard(observed_cache_props)
            if guard is None:
                return
            obs_where, obs_params = guard
            with sdk._record_tenant_scope(), _live_write_scope("create_entity"):
                proj.g.query(
                    "MATCH (e:Event) "
                    f"WHERE (e.id = $eid OR e.eventId = $eid) AND {obs_where} "
                    "WITH e, 'skos:Event:' + coalesce(e.eventId, e.id) AS pinKey "
                    "OPTIONAL MATCH (p:Meta {key: pinKey}) "
                    "DETACH DELETE e, p RETURN count(e)",
                    params={"eid": expected_event_id, **obs_params},
                )
            return

        if pg_post != pg_pre:
            guard = _build_observed_props_guard(observed_cache_props)
            if guard is None:
                return
            obs_where, obs_params = guard
            auth_props, vec_clauses, vec_params = _build_authoritative_event_props(
                pg_post, expected_event_id,
            )
            vec_sql = _vector_set_sql(vec_clauses)
            explicit_pins = cache_projection._explicit_type_pins(pg_post)
            params = {
                "eid": expected_event_id,
                "auth_props": auth_props,
                **obs_params,
                **vec_params,
            }
            with sdk._record_tenant_scope(), _live_write_scope("create_entity"):
                if "kind" not in explicit_pins:
                    res = proj.g.query(
                        "MATCH (e:Event) "
                        f"WHERE (e.id = $eid OR e.eventId = $eid) AND {obs_where} "
                        f"SET e = $auth_props{vec_sql} "
                        "WITH e, 'skos:Event:' + coalesce(e.eventId, e.id) AS pinKey "
                        "OPTIONAL MATCH (p:Meta {key: pinKey}) DELETE p "
                        "RETURN count(e)",
                        params=params,
                    ).result_set
                    matched = int(res[0][0]) if res and res[0] else 0
                    if matched == 1:
                        _sync_authoritative_kind_and_pins(
                            proj,
                            pg_post,
                            auth_props,
                            expected_event_id,
                            already_cleared_inferred_pin=True,
                        )
                else:
                    res = proj.g.query(
                        "MATCH (e:Event) "
                        f"WHERE (e.id = $eid OR e.eventId = $eid) AND {obs_where} "
                        f"SET e = $auth_props{vec_sql} "
                        "RETURN count(e)",
                        params=params,
                    ).result_set
                    matched = int(res[0][0]) if res and res[0] else 0
                    if matched == 1:
                        _sync_authoritative_kind_and_pins(
                            proj, pg_post, auth_props, expected_event_id,
                        )


def finalize_outcome_winning_commit(
    sdk: Any,
    result: OutcomeTxResult,
    *,
    pg_org_id: str,
    pg_graph_id: str,
) -> None:
    """Unified once-only post-commit finalizer shared by ordinary and reconciled wins."""
    if not result.winning_commit or result._finalized:
        return
    result._finalized = True

    for hook in result.post_commit_hooks:
        try:
            hook()
        except Exception as exc:
            _logger.warning(
                "outcome sink post-commit hook failed (event_id=%s, error=%s)",
                result.event_id,
                type(exc).__name__,
            )

    if result.validated_disclosure is None and (result.deferred_applies or result.reconciled):
        try:
            _apply_outcome_deferred_cache_fold(
                sdk,
                pg_org_id=pg_org_id,
                pg_graph_id=pg_graph_id,
                expected_event_id=result.event_id,
                deferred_applies=result.deferred_applies,
                committed_event_row=result.committed_event_row,
            )
        except Exception as exc:
            _logger.warning(
                "outcome sink deferred cache fold failed after commit "
                "(event_id=%s, error=%s)",
                result.event_id,
                type(exc).__name__,
            )
