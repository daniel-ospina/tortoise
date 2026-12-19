"""Operation correlation ids for emitted events (#16917 item 4).

An async/long operation binds its identity — a bundle write's ``batch_id``, a
session commit's ``client_commit_id`` (``operation_id``) — for the duration of
its writes via :func:`correlation`. Every ``:GraphEvent`` emitted while bound
carries those ids in its payload, and ``webhook_delivery`` echoes them at the
top level of the delivery envelope so a subscriber can join the event stream
to the operation it asked for.

Outside an operation the ContextVars are unset: payloads and envelopes stay
byte-identical to what shipped before.
"""
from __future__ import annotations

import contextlib
import contextvars

_current_operation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_operation_id", default=None)
_current_batch_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_current_batch_id", default=None)

#: The ids echoed from an event payload onto the webhook delivery envelope.
CORRELATION_KEYS = ("operation_id", "batch_id")


def current_ids() -> tuple[str | None, str | None]:
    """``(operation_id, batch_id)`` bound in this context, else ``(None, None)``."""
    return _current_operation_id.get(), _current_batch_id.get()


@contextlib.contextmanager
def correlation(*, operation_id: str | None = None,
                batch_id: str | None = None):
    """Bind ``operation_id``/``batch_id`` for events emitted in this context."""
    tokens: list[tuple[contextvars.ContextVar, contextvars.Token]] = []
    if operation_id:
        tokens.append((_current_operation_id,
                       _current_operation_id.set(operation_id)))
    if batch_id:
        tokens.append((_current_batch_id, _current_batch_id.set(batch_id)))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


def stamp_payload(payload: dict) -> dict:
    """Copy ``payload`` and add the bound ids (never overwriting a carried one)."""
    out = dict(payload)
    for key, value in zip(CORRELATION_KEYS, current_ids(), strict=True):
        if value is not None and key not in out:
            out[key] = value
    return out
