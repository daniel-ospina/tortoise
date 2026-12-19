"""#16917 item 4 — batch_id/operation_id echoed on completion webhooks.

The delivery envelope carries the operation correlation at its top level when
the event payload carries one (absent otherwise, so unrelated deliveries stay
byte-identical). A bundle write's `batch_id`, a batch item run, and a hosted
session commit bind their correlation in the real write paths and stamp it
onto the events they emit — asserted here at the emitted `:GraphEvent` and
the runner boundary, not on a copied decorator.
"""
from __future__ import annotations

import json
import os
import tempfile

import pytest

from tortoise import webhook_delivery as wd
from tortoise.canonical import derive_batch_id
from tortoise.operation_correlation import correlation, current_ids, stamp_payload

_SUB = {"sub_id": "sub_1"}
_TEAM_ORG_ID = "team-001"
_TEAM = {
    "org_id": _TEAM_ORG_ID,
    "key_id": "test-key-001",
    "legacy_full_access": True,
    "tier": "free",
    "max_users": 1,
    "max_graphs": 1,
    "max_points": 10000,
    "max_api_keys": 2,
    "max_sessions": None,
}
_TELEMETRY = {
    "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok"},
    "model": {"provider": "anthropic", "id": "claude-3-7", "cfg_hash": "h1"},
    "counts": {"kept": 5, "candidate": 10, "segment": 12, "window": 3,
               "empty_windows": 0},
    "keep_ratio": 0.5,
    "dedup_hits": 0,
    "frontier_calls": 1,
    "llm_cost_usd": 0.02,
    "extraction_ms": 1234,
    "retry_count": 0,
    "last_error_code": None,
    "confidence_histogram": [0, 0, 0, 0, 0, 0, 0, 1, 2, 2],
}


def _envelope(payload: dict) -> dict:
    event = {"event_id": "evt_1", "seq": 7, "type": "PointAdded",
             "ts": "2026-12-19T00:00:00Z", "payload": payload}
    return json.loads(wd._delivery_body(_SUB, event))


def _graph_events(proj) -> list[dict]:
    rows = proj.g.query(
        "MATCH (e:GraphEvent) RETURN properties(e) ORDER BY e.seq").result_set
    return [r[0] for r in rows]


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


def test_bundle_write_events_carry_the_batch_id(
        sdk_factory, force_embedder_on, tmp_path):
    bundle = {"points": [{"kind": "statement", "content": "x"}]}
    expected = derive_batch_id(bundle)
    sdk = sdk_factory(tmp_path)
    try:
        sdk.write_knowledge_batch(bundle)
        rows = [e for e in _graph_events(sdk._get_proj())
                if e.get("type") == "PointAdded"]
    finally:
        sdk.close()
    assert rows
    payloads = [json.loads(r["payload"]) for r in rows]
    assert all(p.get("batch_id") == expected for p in payloads)
    assert all(p.get("operation_id") == expected for p in payloads)
    assert current_ids() == (None, None)


def test_batch_item_runner_events_carry_the_batch_id():
    from tortoise.batch_ingest import (
        BatchCoordinator,
        BatchItemState,
        InMemoryBatchStore,
        ItemOutcome,
    )

    coord = BatchCoordinator(InMemoryBatchStore())
    batch, items = coord.submit(_TEAM_ORG_ID, ["/a.md"])
    seen: list[tuple[str | None, str | None]] = []

    def runner(item):
        seen.append(current_ids())
        return ItemOutcome(BatchItemState.INDEXED)

    coord.run_item(_TEAM_ORG_ID, items[0], runner)
    assert seen == [(batch.batch_id, batch.batch_id)]
    assert current_ids() == (None, None)


@pytest.fixture
def hosted_commit_client():
    os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    os.environ.setdefault("RATE_LIMIT_DISABLED", "1")
    from tests._http_fixtures import patched_tortoise_sdk
    from tests._verdict import verdict_client
    import tortoise.hosted_api as ha_mod
    from tortoise.hosted_api import app, get_current_org

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        app.dependency_overrides[get_current_org] = lambda: dict(_TEAM)
        with patched_tortoise_sdk(db_path):
            ha_mod._make_sdk(namespace="registry")._get_registry().query(
                "MERGE (t:Team {id:$id})", params={"id": _TEAM_ORG_ID})
            with verdict_client(app) as tc:
                yield tc


def test_hosted_commit_events_carry_the_operation_id(
        hosted_commit_client, force_embedder_on):
    from tortoise.commit_schema import compute_client_commit_id
    from tortoise.file_indexer import hash_text
    import tortoise.hosted_api as ha_mod

    raw = {
        "schema_version": "1",
        "session_id": "s_corr",
        "client_commit_id": "",
        "captured_at": "2026-12-19T10:00:00Z",
        "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "summary text",
        "story_arc": "arc text",
        "provenance_refs": [{
            "path": "session.md", "spans": ["0-10"],
            "contentHash": hash_text("raw session transcript"),
        }],
        "sources": [],
        "entities": [{"name": "Alpha", "kind": "Project",
                      "passes_frequency_gate": True}],
        "points": [{
            "id": "pt_" + "0" * 64,
            "content": "point 0",
            "pointKind": "decision",
            "reason": "NEW",
            "confidence": 0.9,
            "c_cal": 0.8,
            "about_entities": ["Alpha"],
            "source_ref": "session.md",
            "quote": "",
            "status": "live",
        }],
        "operators": [],
        "telemetry": _TELEMETRY,
    }
    raw["client_commit_id"] = compute_client_commit_id(
        raw["session_id"], raw["points"], raw["entities"], raw["operators"],
        raw["summary"], raw["story_arc"], raw.get("events", []),
        raw.get("supersessions", []))
    resp = hosted_commit_client.post("/v1/sessions/commit", json=raw)
    assert resp.status_code == 200, resp.text
    sdk = ha_mod._make_sdk(namespace=_TEAM_ORG_ID)
    rows = [e for e in _graph_events(sdk._get_proj())
            if e.get("type") == "PointAdded"]
    assert rows
    payloads = [json.loads(r["payload"]) for r in rows]
    assert all(p.get("operation_id") == raw["client_commit_id"]
               for p in payloads)
