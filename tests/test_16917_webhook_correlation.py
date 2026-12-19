"""#16917 item 4 — batch_id/operation_id echoed on completion webhooks.

The delivery envelope carries the operation correlation at its top level when
the event payload carries one (absent otherwise, so unrelated deliveries stay
byte-identical). A bundle write's `batch_id` is stamped onto the events it
emits via the `_correlate_batch_ingest` decorator.
"""
from __future__ import annotations

import json

from tortoise import webhook_delivery as wd
from tortoise.canonical import derive_batch_id
from tortoise.operation_correlation import correlation, current_ids, stamp_payload
from tortoise.sdk import _correlate_batch_ingest

_SUB = {"sub_id": "sub_1"}


def _envelope(payload: dict) -> dict:
    event = {"event_id": "evt_1", "seq": 7, "type": "PointAdded",
             "ts": "2026-12-19T00:00:00Z", "payload": payload}
    return json.loads(wd._delivery_body(_SUB, event))


def test_delivery_envelope_echoes_batch_and_operation_ids():
    env = _envelope({"id": "pt_1", "batch_id": "batch-abc",
                     "operation_id": "op-abc"})
    assert env["batch_id"] == "batch-abc"
    assert env["operation_id"] == "op-abc"
    # the nested event payload is unchanged
    assert env["event"]["payload"]["batch_id"] == "batch-abc"


def test_delivery_envelope_is_unchanged_without_correlation():
    env = _envelope({"id": "pt_1"})
    assert set(env) == {"subscription_id", "delivery_id", "event"}
    assert set(env["event"]) == {"event_id", "seq", "type", "ts", "payload"}


def test_correlation_context_binds_ids_and_resets():
    assert current_ids() == (None, None)
    with correlation(operation_id="op-1", batch_id="batch-1"):
        assert current_ids() == ("op-1", "batch-1")
        stamped = stamp_payload({"id": "pt_1"})
        assert stamped["operation_id"] == "op-1"
        assert stamped["batch_id"] == "batch-1"
        # an event that already carries its own id keeps it
        assert stamp_payload({"batch_id": "own"})["batch_id"] == "own"
    assert current_ids() == (None, None)
    assert stamp_payload({"id": "pt_1"}) == {"id": "pt_1"}


def test_bundle_write_events_carry_the_batch_id():
    bundle = {"points": [{"kind": "statement", "content": "x"}]}
    expected = derive_batch_id(bundle)

    @_correlate_batch_ingest
    def fake_write(self, bundle, *args, **kwargs):
        return current_ids()

    assert fake_write(object(), bundle) == (expected, expected)
    assert current_ids() == (None, None)
