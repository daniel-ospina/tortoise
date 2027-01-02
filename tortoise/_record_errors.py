"""Exceptions shared by the record writer and its callers."""

from __future__ import annotations


class StaleSourceRevisionError(RuntimeError):
    """A fenced analytic write was refused because a newer source revision exists."""


class OutcomeSinkRecordUnavailableError(RuntimeError):
    """A transactional outcome write required a record-owned ordinal, but none was active."""


class _RetryableAnalyticTxError(RuntimeError):
    """A retryable PG error occurred on a borrowed analytic transaction.

    Propagated to the transaction owner so it rolls back the aborted
    transaction and retries the whole fenced unit on a fresh transaction
    instead of issuing statements on an aborted connection (SQLSTATE 25P02).
    """

    def __init__(self, reason: str, cause: Exception) -> None:
        super().__init__(
            f"retryable error on borrowed analytic transaction ({reason}): {cause}"
        )
        self.reason = reason
        self.cause = cause


class _AppendVetoedError(RuntimeError):
    """Raised when a pre-write CAS guard vetoes a durable append or replay."""
