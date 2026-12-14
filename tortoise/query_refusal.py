"""#16154 — private, data-free final-refusal state for hosted reads.

A final timeout refused to the caller does not cancel the dispatched task
(#3834).  This module carries the one extra fact the embed seam needs to omit
ONLY an already-refused, not-yet-started model input: a request-local refusal
signal shared between the transport seam (which publishes the final refusal)
and the collector ticket (which makes one ordered choice among omission, a
genuine local terminal event and commitment to the model).

The marker is deliberately small and data-free: it holds a lock, a monotonic
refusal instant and parent/child links.  It carries no query text, vector,
request, tenant or user identifier.  Unbound callers (stdio MCP, standalone
SDK, tests, non-eligible tools) see ``None`` and keep their existing
behaviour.

Ordering contract
-----------------
Publication and every ticket decision take the SAME short critical section
(``RefusalSignal._gate.lock``).  Therefore a ticket has exactly one of:

* ``pending`` — no outcome yet;
* ``committed`` — included in one model call; later refusal cannot omit it;
* ``exited`` — a genuine local terminal event won (local waiter expiry, stop,
  closed collector, setup/backing failure); later refusal cannot relabel it;
* ``omitted`` — a prior final refusal won; its waiter receives
  :class:`QueryOmitted` exactly once and no model work is started for it.

The lock is never held across a blocking preparation or a model call.
"""
from __future__ import annotations

import contextlib
import contextvars
import threading
import time

__all__ = [
    "QueryOmitted",
    "RefusalChoice",
    "RefusalSignal",
    "bind_read_refusal",
    "bind_transport_refusal",
    "current_read_signal",
    "current_transport_signal",
    "new_refusal_signal",
]


class QueryOmitted(Exception):
    """Private outcome: an already-refused eligible query was omitted.

    Distinct from ``None`` (a normal encoder decline), empty answers, failures
    and ordinary exceptions.  Consumed by the eligible read's own handler
    after the caller has already received its final refusal.
    """

    __slots__ = ()


class _Gate:
    __slots__ = ("lock",)

    def __init__(self) -> None:
        self.lock = threading.Lock()


class RefusalSignal:
    """One request-local (or child) final-refusal marker."""

    __slots__ = ("_gate", "_refused_at", "_parent")

    def __init__(self, gate: _Gate, parent: "RefusalSignal | None") -> None:
        self._gate = gate
        self._parent = parent
        self._refused_at: float | None = None

    def _refused_at_locked(self) -> float | None:
        if self._refused_at is not None:
            return self._refused_at
        if self._parent is not None:
            return self._parent._refused_at_locked()
        return None

    def refused(self) -> bool:
        with self._gate.lock:
            return self._refused_at_locked() is not None

    def publish(self) -> None:
        """Commit this signal's final refusal (idempotent, monotonic)."""
        with self._gate.lock:
            if self._refused_at is None:
                self._refused_at = time.monotonic()

    def child(self) -> "RefusalSignal":
        """An independent child sharing this signal's ordering lock."""
        if not isinstance(self, RefusalSignal):  # pragma: no cover — defensive
            raise TypeError("child() requires a RefusalSignal")
        return RefusalSignal(self._gate, self)

    def locked(self):
        """Context manager exposing the shared ordering lock to helpers."""
        return self._gate.lock


def new_refusal_signal() -> RefusalSignal:
    """Create a fresh root signal for one exchange or request."""
    return RefusalSignal(_Gate(), None)


#: Per-exchange parent (also read by the MCP seam to create an eligible child).
_transport_signal: contextvars.ContextVar[RefusalSignal | None] = (
    contextvars.ContextVar("tortoise_transport_refusal", default=None))
#: Active eligibility for the embed seam.  Only a trusted, eligible scope binds
#: this; an MCP exchange binds the inactive parent above until a recognized
#: tool dispatch creates and binds its child.
_read_signal: contextvars.ContextVar[RefusalSignal | None] = (
    contextvars.ContextVar("tortoise_read_refusal", default=None))


@contextlib.contextmanager
def bind_transport_refusal(signal: RefusalSignal | None):
    token = _transport_signal.set(signal)
    try:
        yield signal
    finally:
        _transport_signal.reset(token)


@contextlib.contextmanager
def bind_read_refusal(signal: RefusalSignal | None):
    token = _read_signal.set(signal)
    try:
        yield signal
    finally:
        _read_signal.reset(token)


def current_transport_signal() -> RefusalSignal | None:
    return _transport_signal.get()


def current_read_signal() -> RefusalSignal | None:
    return _read_signal.get()


class RefusalChoice:
    """One ticket's ordered choice, serialized with refusal publication."""

    __slots__ = ("_signal", "_state")

    PENDING = "pending"
    COMMITTED = "committed"
    EXITED = "exited"
    OMITTED = "omitted"

    def __init__(self, signal: RefusalSignal | None) -> None:
        self._signal = signal
        self._state = self.PENDING

    @property
    def signal(self) -> RefusalSignal | None:
        return self._signal

    def admit(self) -> bool:
        """Ordered admission before submission.

        ``False`` means a prior refusal won: omit before submitting.  An
        unmarked ticket (``signal is None``) is always admitted.
        """
        signal = self._signal
        if signal is None:
            return True
        with signal.locked():
            if self._state == self.OMITTED:
                return False
            if self._state != self.PENDING:
                return True
            if signal._refused_at_locked() is not None:
                self._state = self.OMITTED
                return False
            return True

    def cancel_if_refused(self) -> bool:
        """Omit a still-pending ticket if a refusal already published.

        Returns ``True`` when this ticket is (or already was) omitted.  A
        ticket that already committed or took a genuine local exit is not
        relabelled by a later refusal.
        """
        signal = self._signal
        if signal is None:
            return False
        with signal.locked():
            if self._state == self.OMITTED:
                return True
            if self._state != self.PENDING:
                return False
            if signal._refused_at_locked() is not None:
                self._state = self.OMITTED
                return True
            return False

    def local_exit(self) -> bool:
        """Ordered genuine local terminal event (timeout/stop/fault/closed).

        Returns ``True`` if a prior refusal won (omit); ``False`` if the
        existing local exit must proceed unchanged.  An earlier local exit or
        commitment is never relabelled by a later refusal.
        """
        signal = self._signal
        if signal is None:
            return False
        with signal.locked():
            if self._state == self.OMITTED:
                return True
            if self._state == self.PENDING:
                if signal._refused_at_locked() is not None:
                    self._state = self.OMITTED
                    return True
                self._state = self.EXITED
                return False
            return False

    def commit(self) -> bool:
        """Ordered final commitment to the model call.

        Returns ``True`` when the ticket participates in the call.  A pending
        ticket is omitted if a refusal won; an earlier local exit is included
        exactly as it was before this change (existing behaviour preserved).
        """
        signal = self._signal
        if signal is None:
            return True
        with signal.locked():
            if self._state == self.OMITTED:
                return False
            if self._state in (self.COMMITTED, self.EXITED):
                self._state = self.COMMITTED
                return True
            if signal._refused_at_locked() is not None:
                self._state = self.OMITTED
                return False
            self._state = self.COMMITTED
            return True

    def is_omitted(self) -> bool:
        signal = self._signal
        if signal is None:
            return False
        with signal.locked():
            return self._state == self.OMITTED
