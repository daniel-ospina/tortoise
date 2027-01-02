"""#2639 — durable connector sync engine worker (AD-1 / AD-4).

Covers the full queue lifecycle against the control-plane double AND (when the
PGlite package is installed) the real SQL RPCs migrated by
``supabase/migrations/20261229060000_connector_sync_jobs.sql``:

1. enqueue -> SKIP LOCKED claim -> poll -> draft admission with provenance ->
   atomic cursor completion -> health/lag telemetry;
2. crash recovery: lease expiry reaps and re-claims, stale lock tokens cannot
   complete or fail;
3. retry with exponential + jittered backoff, dead-letter, parked dead-letter;
4. per-tenant isolation (a failing tenant never stalls a peer) and per-tenant
   running cap;
5. concurrent workers zero double-processing;
6. idempotent cursor resume after a complete-RPC fault (admitted items dedupe,
   cursor stays at the committed prefix until completion lands);
7. config-generation fencing before and during polling;
8. real PGlite SQL end-to-end (job state transition + cursor advance + graph
   points landed with provenance and draft status).

The SQL-level RPC assertions live in
``supabase/tests/20261229060000_connector_sync_jobs.sql`` (schema-drill CI).
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY", Fernet.generate_key().decode())

import pytest

from tests.fake_control_plane import FakeControlPlane
from tortoise import supabase_control as sc
from tortoise.connectors.sync_worker import (
    AdmissionReport,
    ConnectorSyncItem,
    ConnectorSyncWorker,
    StaleSyncGenerationError,
    SyncBatch,
    SyncJob,
    SyncPermanentError,
    SyncRetryableError,
    build_admission_bundle,
    compute_backoff_seconds,
)
from tortoise.exceptions import BundleValidationError

REPO_ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 1, 5, 12, 0, 0, tzinfo=UTC)
ORG_A = "org-sync-a"
ORG_B = "org-sync-b"
CONN_A = "11111111-0000-0000-0000-00000000000a"
CONN_A2 = "11111111-0000-0000-0000-0000000000a2"
CONN_B = "22222222-0000-0000-0000-00000000000b"
_RealConnectorSyncWorker = ConnectorSyncWorker


class _FactoryCompatWorker(_RealConnectorSyncWorker):
    """Tests passing sdk= get an explicit per-call factory wrapper."""

    def __init__(self, *args, sdk=None, sdk_factory=None, sdk_scope=None,
                 **kwargs):
        if sdk is not None and sdk_factory is None:
            _sdk = sdk
            sdk_factory = lambda **_: _sdk  # noqa: E731
            sdk = None
        super().__init__(
            *args, sdk=sdk, sdk_factory=sdk_factory,
            sdk_scope=sdk_scope, **kwargs)


ConnectorSyncWorker = _FactoryCompatWorker


# ── fakes ───────────────────────────────────────────────────────────────────


class _RecordingSDK:
    """Minimal authoritative write-door double: gated draft admission + dedup."""

    def __init__(self) -> None:
        self.batches: list[dict] = []
        self.points: dict[tuple, dict] = {}
        self.sources: dict[str, dict] = {}
        self._lock = threading.Lock()

    def write_knowledge_batch(self, bundle: dict, *, granularity: str = "bulk",
                              promotion_policy: str = "gated") -> dict:
        assert promotion_policy == "gated", "worker must use draft-by-default admission"
        created_points = 0
        created_sources = 0
        deduped_points = 0
        point_ids: list[str] = []
        source_ids: list[str] = []
        refs: dict[str, dict] = {}
        results: list[dict] = []
        with self._lock:
            for src in bundle.get("sources") or []:
                url = src["url"]
                if url not in self.sources:
                    self.sources[url] = {
                        "id": f"src-{len(self.sources) + 1}",
                        "url": url,
                        "sourceKind": src["sourceKind"],
                        "props": {k: v for k, v in src.items()
                                  if k not in ("ref", "url", "sourceKind")},
                    }
                    created_sources += 1
                    was_deduped = False
                else:
                    was_deduped = True
                refs[src["ref"]] = self.sources[url]
                source_ids.append(self.sources[url]["id"])
                results.append({
                    "section": "sources", "index": len(source_ids) - 1,
                    "ref": src.get("ref"), "item": src,
                    "result": self.sources[url], "deduped": was_deduped,
                })
            for pt in bundle.get("points") or []:
                key = (pt.get("kind"), pt["content"])
                if key not in self.points:
                    source = refs.get(pt.get("extractedFrom"))
                    self.points[key] = {
                        "id": pt.get("id") or f"pt-{len(self.points) + 1}",
                        "kind": pt.get("kind"),
                        "content": pt["content"],
                        "status": "draft",
                        "props": dict(pt.get("props") or {}),
                        "source_url": source["url"] if source else None,
                        "source_kind": source["sourceKind"] if source else None,
                    }
                    created_points += 1
                    was_deduped = False
                else:
                    deduped_points += 1
                    incoming_props = pt.get("props") or {}
                    existing_props = self.points[key]["props"]
                    prov_keys = (
                        "externalCoordinate", "connectorId",
                        "logicalSourceKey", "orgId", "graphId",
                        "admissionScope", "sourceUrl", "configGeneration",
                    )
                    identity_keys = (
                        "externalCoordinate", "connectorId",
                        "orgId", "graphId",
                    )
                    if any(k in incoming_props for k in prov_keys):
                        same_owner = all(
                            str(existing_props.get(k) or "")
                            == str(incoming_props.get(k) or "")
                            for k in identity_keys
                        )
                        if same_owner:
                            existing_props.update(incoming_props)
                    else:
                        existing_props.update(incoming_props)
                    was_deduped = True
                point_ids.append(self.points[key]["id"])
                results.append({
                    "section": "points", "index": len(point_ids) - 1,
                    "ref": pt.get("ref"), "item": pt,
                    "result": {"id": self.points[key]["id"]},
                    "deduped": was_deduped,
                })
            self.batches.append(bundle)
        out = {
            "created": {
                "points": created_points,
                "sources": created_sources,
                "entities": 0,
                "connections": 0,
            },
            "deduped": {
                "points": deduped_points,
                "sources": 0,
                "entities": 0,
                "connections": 0,
            },
            "ids": {"points": point_ids, "sources": source_ids},
        }
        if granularity == "granular":
            out["results"] = results
        return out

    def delete_knowledge(self, entity_id: str) -> bool:
        with self._lock:
            for key, pt in list(self.points.items()):
                if pt["id"] == entity_id:
                    del self.points[key]
                    return True
        return False


class _StaticAdapter:
    def __init__(self, *, items=(), cursor=None, error=None, side_effect=None):
        self.items = tuple(items)
        self.cursor = cursor
        self.error = error
        self.side_effect = side_effect
        self.calls: list[dict] = []

    def poll(self, *, connector, cursor, credential):
        self.calls.append({
            "connector_id": str(connector.get("id")),
            "cursor": dict(cursor) if cursor is not None else None,
            "credential": credential,
        })
        if self.side_effect is not None:
            self.side_effect(connector=connector, cursor=cursor)
        if self.error is not None:
            raise self.error
        return SyncBatch(
            items=self.items,
            next_cursor=self.cursor,
            metrics={"scanned": len(self.items)},
        )


def _item(coord: str, content: str | None = None) -> ConnectorSyncItem:
    return ConnectorSyncItem(
        external_coordinate=coord,
        content=content or f"statement for {coord}",
        kind="statement",
        source_url=f"https://source.example.test/{coord}",
        source_kind="document",
    )


def _cp() -> FakeControlPlane:
    return FakeControlPlane(tables={
        "organizations": [
            {"id": ORG_A, "name": "Org A", "graph_name": "org_sync_a"},
            {"id": ORG_B, "name": "Org B", "graph_name": "org_sync_b"},
        ],
        "connectors": [
            {"id": CONN_A, "org_id": ORG_A, "source_type": "synthetic_feed",
             "config": {}, "sync_status": "idle", "sync_cursor": None,
             "credential_enc": None, "config_generation": 1,
             "graph_id": "graph-sync-a", "created_at": T0.isoformat()},
            {"id": CONN_A2, "org_id": ORG_A, "source_type": "synthetic_feed",
             "config": {}, "sync_status": "idle", "sync_cursor": None,
             "credential_enc": None, "config_generation": 1,
             "graph_id": "graph-sync-a", "created_at": T0.isoformat()},
            {"id": CONN_B, "org_id": ORG_B, "source_type": "synthetic_feed",
             "config": {}, "sync_status": "idle", "sync_cursor": None,
             "credential_enc": None, "config_generation": 1,
             "graph_id": "graph-sync-b", "created_at": T0.isoformat()},
        ],
        "connector_sync_jobs": [],
    })


def _connector(cp: FakeControlPlane, connector_id: str) -> dict:
    return next(c for c in cp.tables["connectors"] if c["id"] == connector_id)


def _job_rows(cp: FakeControlPlane) -> list[dict]:
    return cp.tables["connector_sync_jobs"]


def _add_org_connector(cp: FakeControlPlane, org: str, conn: str,
                       *, source_type: str = "synthetic_feed",
                       config_generation: int = 1) -> None:
    cp.tables.setdefault("organizations", []).append(
        {"id": org, "name": org, "graph_name": f"org_{org}"})
    cp.tables["connectors"].append({
        "id": conn, "org_id": org, "source_type": source_type,
        "config": {}, "sync_status": "idle", "sync_cursor": None,
        "credential_enc": None, "config_generation": config_generation,
        "graph_id": "graph-" + org, "created_at": T0.isoformat(),
    })


# ── 1. backoff math ─────────────────────────────────────────────────────────


def test_compute_backoff_is_exponential_bounded_and_jittered() -> None:
    assert compute_backoff_seconds(1, base=10, cap=100, jitter=0.0) == 10
    assert compute_backoff_seconds(2, base=10, cap=100, jitter=0.0) == 20
    assert compute_backoff_seconds(3, base=10, cap=100, jitter=0.0) == 40
    assert compute_backoff_seconds(4, base=10, cap=100, jitter=0.0) == 80
    assert compute_backoff_seconds(5, base=10, cap=100, jitter=0.0) == 100

    for attempt in (1, 2, 3, 4):
        raw = min(100.0, 10.0 * (2 ** (attempt - 1)))
        for seed in range(5):
            val = compute_backoff_seconds(
                1 if attempt == 1 else attempt, base=10, cap=100,
                jitter=0.2, rng=random.Random(seed))
            assert 0 <= val <= 100
            if attempt >= 2:
                lo = raw * 0.8
                assert lo - 1 <= val <= raw * 1.2 + 1
    with pytest.raises(ValueError):
        compute_backoff_seconds(0)


# ── 2. admission bundle provenance + validation ─────────────────────────────


def test_build_admission_bundle_dedupes_and_carries_provenance() -> None:
    job = _make_job(config_generation=3)
    connector = {"id": CONN_A, "source_type": "synthetic_feed"}
    items = [_item("coord-1"), _item("coord-1"), _item("coord-2")]
    bundle = build_admission_bundle(job=job, connector=connector, items=items)
    assert len(bundle["sources"]) == 2
    assert len(bundle["points"]) == 2
    for src, pt in zip(bundle["sources"], bundle["points"], strict=True):
        assert pt["extractedFrom"] == src["ref"]
        assert src["sourceKind"] == "document"
        assert src["url"].startswith("connector://")
        props = pt["props"]
        assert props["connectorId"] == CONN_A
        assert props["configGeneration"] == 3
        assert props["sourceUrl"] == src["url"]
        assert props["externalCoordinate"] in ("coord-1", "coord-2")
    assert "status" not in bundle["points"][0]

    # Default Source URL hashes the coordinate (no raw coordinate/PII embedded).
    hashed = build_admission_bundle(
        job=job, connector=connector,
        items=[ConnectorSyncItem(
            external_coordinate="secret-coord", content="hashed source item")])
    assert len(hashed["sources"]) == 1
    assert "secret-coord" not in hashed["sources"][0]["url"]
    assert hashed["sources"][0]["url"].startswith(f"connector://{CONN_A}/")
    assert set(hashed["sources"][0]) == {"ref", "url", "sourceKind"}

    with pytest.raises(SyncPermanentError, match="item_missing_external_coordinate"):
        build_admission_bundle(
            job=job, connector=connector,
            items=[ConnectorSyncItem(external_coordinate="  ", content="x")])
    with pytest.raises(SyncPermanentError, match="item_missing_content"):
        build_admission_bundle(
            job=job, connector=connector,
            items=[ConnectorSyncItem(external_coordinate="c", content="  ")])


def _make_job(**kwargs):
    from tortoise.connectors.sync_worker import SyncJob

    base = dict(
        job_id="job-1", org_id=ORG_A, connector_id=CONN_A, trigger="manual",
        idempotency_key=None, config_generation=1, status="running",
        attempt=1, max_attempts=5,
    )
    base.update(kwargs)
    return SyncJob(**base)


# ── 3. full happy path: enqueue -> claim -> admit -> cursor -> metrics ──────


def test_enqueue_claim_complete_advances_cursor_and_emits_metrics() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-2")],
        cursor={"page": 1, "last": "coord-2"},
    )
    events: list[dict] = []
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter},
        metrics_sink=events.append, clock=lambda: T0,
    )

    enq = worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    assert enq["enqueued"] is True
    assert _job_rows(cp)[0]["status"] == "queued"
    assert _job_rows(cp)[0]["attempt"] == 0

    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "done"
    assert outcome.items_admitted == 2
    assert outcome.cursor_advanced is True
    assert outcome.error is None

    conn = _connector(cp, CONN_A)
    assert conn["sync_cursor"] == {"page": 1, "last": "coord-2"}
    assert conn["sync_status"] == "idle"
    assert conn["last_error"] is None
    assert conn["last_sync_at"] is not None

    job = _job_rows(cp)[0]
    assert job["status"] == "done"
    assert job["attempt"] == 1
    assert job["finished_at"] is not None
    assert job["locked_until"] is None
    assert job["result"] == {
        "items_seen": 2, "items_admitted": 2,
        "items_created": 2, "items_deduped": 0,
        "items_withheld": 0,
        "adapter_metrics": {"scanned": 2},
    }
    assert adapter.calls[0]["cursor"] is None

    # draft admission + provenance through the authoritative write door
    assert len(sdk.batches) == 1
    assert len(sdk.points) == 2
    for pt in sdk.points.values():
        assert pt["status"] == "draft"
        assert pt["source_url"].startswith("connector://")
        assert pt["props"]["externalCoordinate"] in ("coord-1", "coord-2")

    # structured telemetry: enqueue metric + sync outcome metric
    assert events[0]["event"] == "connector_sync_enqueue"
    sync_ev = next(e for e in events if e["event"] == "connector_sync")
    assert sync_ev["status"] == "done"
    assert sync_ev["items_admitted"] == 2
    assert sync_ev["cursor_advanced"] is True
    assert sync_ev["duration_seconds"] >= 0

    health = worker.health(now=T0)
    assert health["totals"]["done"] == 1
    assert health["totals"]["queued"] == 0
    assert health["by_org"][0]["org_id"] == ORG_A
    # Admission ledger is recorded on write and cleared on successful completion.
    rpc_names = [fn for fn, _ in cp.rpc_calls]
    assert "record_connector_sync_admitted_points" in rpc_names
    assert "clear_connector_sync_job_admissions" in rpc_names
    assert cp.tables.get("connector_sync_admitted_points", []) == []

    # Resume: the second job polls from the committed cursor.
    adapter.cursor = {"page": 2, "last": "coord-3"}
    adapter.items = (_item("coord-3"),)
    assert worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0)["enqueued"] is True
    outcome2 = worker.run_one(T0)
    assert outcome2 is not None and outcome2.status == "done"
    assert adapter.calls[1]["cursor"] == {"page": 1, "last": "coord-2"}
    assert _connector(cp, CONN_A)["sync_cursor"] == {"page": 2, "last": "coord-3"}
    assert outcome2.cursor_advanced is True


def test_credential_decrypt_failure_is_retryable_and_redacted(monkeypatch) -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    _connector(cp, CONN_A)["credential_enc"] = "ciphertext"
    adapter = _StaticAdapter(items=[], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        max_attempts=2, backoff_base_seconds=10.0, backoff_jitter=0.0,
    )

    def _fail(*args, **kwargs):
        raise RuntimeError("KMS timeout sk_live_secret")

    monkeypatch.setattr("tortoise.crypto.decrypt_token_for", _fail)
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "queued"
    assert outcome.error == "SyncRetryableError: credential_decrypt_failed"
    job = _job_rows(cp)[0]
    assert job["last_error"] == "SyncRetryableError: credential_decrypt_failed"
    assert _connector(cp, CONN_A)["last_error"] == (
        "SyncRetryableError: credential_decrypt_failed")
    assert "sk_live_secret" not in json.dumps(
        [outcome.as_metrics(), job, _connector(cp, CONN_A)])
    assert adapter.calls == []
    assert sdk.batches == []


def test_worker_decrypts_credential_for_adapter() -> None:
    cp = _cp()
    from tortoise.crypto import encrypt_token

    _connector(cp, CONN_A)["credential_enc"] = encrypt_token('{"access_token":"tok-abc"}')
    adapter = _StaticAdapter(items=(), cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert adapter.calls[0]["credential"] == '{"access_token":"tok-abc"}'


def test_worker_decrypts_per_org_envelope_credential() -> None:
    """The worker's AAD context matches the hosted_api writer's exactly."""
    import base64

    from tortoise import secret_store as ss
    from tortoise.crypto import encrypt_token
    from tortoise.envelope_crypto import (
        InMemoryOrgKeyRepository,
        OrgEnvelopeCipher,
        use_org_cipher,
    )

    cipher = OrgEnvelopeCipher(
        repository=InMemoryOrgKeyRepository(),
        provider=ss.EnvKeyWrappingProvider(
            {ss.ORG_MASTER_KEY_ENV: base64.b64encode(b"\x11" * 32).decode()}),
    )
    cp = _cp()
    with use_org_cipher(cipher):
        encrypted = encrypt_token(
            '{"access_token":"tok-env"}',
            org_id=ORG_A, table="connectors", column="credential_enc",
        )
        assert encrypted.startswith("tenv1:")
        _connector(cp, CONN_A)["credential_enc"] = encrypted
        adapter = _StaticAdapter(items=(), cursor={"page": 1})
        worker = ConnectorSyncWorker(
            cp, sdk=_RecordingSDK(), worker_id="w1",
            adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        )
        worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
        outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert adapter.calls[0]["credential"] == '{"access_token":"tok-env"}'


# ── 4. retry backoff, dead-letter and parked dead-letter ────────────────────


def test_retry_backoff_dead_letter_and_schedule_parking() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        error=SyncRetryableError("upstream 429 token=sk-secret"))
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        max_attempts=2, backoff_base_seconds=10.0,
        backoff_cap_seconds=100.0, backoff_jitter=0.0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)

    first = worker.run_one(T0)
    assert first is not None
    assert first.status == "queued"
    assert first.retry_delay_seconds == 10
    assert first.error == "SyncRetryableError: adapter_poll_failed"
    assert "upstream 429" not in (first.error or "")
    assert "sk-secret" not in (first.error or "")
    job = _job_rows(cp)[0]
    assert job["status"] == "queued"
    assert job["attempt"] == 1
    assert job["last_error"] == "SyncRetryableError: adapter_poll_failed"
    conn = _connector(cp, CONN_A)
    assert conn["sync_status"] == "error"
    assert conn["last_error"] == "SyncRetryableError: adapter_poll_failed"
    assert "sk-secret" not in json.dumps(
        [first.as_metrics(), job, conn, worker.recent_metrics()])
    assert sdk.batches == []

    # Inside the backoff window: nothing is due.
    assert worker.run_one(T0 + timedelta(seconds=5)) is None
    # After the backoff window: second attempt fails -> dead_letter.
    second = worker.run_one(T0 + timedelta(seconds=11))
    assert second is not None
    assert second.status == "dead_letter"
    assert second.attempt == 2
    job = _job_rows(cp)[0]
    assert job["status"] == "dead_letter"
    assert job["finished_at"] is not None
    assert _connector(cp, CONN_A)["sync_status"] == "error"

    # Scheduled sweep cannot resurrect a parked dead-letter job.
    parked = worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0 + timedelta(seconds=20))
    assert parked["enqueued"] is False
    assert parked["reason"] == "dead_letter_parked"
    # An explicit manual replay creates fresh work.
    replay = worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0 + timedelta(seconds=20))
    assert replay["enqueued"] is True
    # Once a manual replay succeeds, the historical dead-letter no longer parks
    # scheduled sweeps for this generation.
    adapter.error = None
    adapter.items = ()
    adapter.cursor = {"page": 1}
    replayed = worker.run_one(T0 + timedelta(seconds=20))
    assert replayed is not None and replayed.status == "done"
    unparked = worker.enqueue(
        ORG_A, CONN_A, trigger="schedule", now=T0 + timedelta(seconds=25))
    assert unparked["enqueued"] is True


def test_permanent_failure_dead_letters_on_first_attempt() -> None:
    cp = _cp()
    adapter = _StaticAdapter(error=SyncRetryableError("placeholder"))
    adapter.error = SyncPermanentError("bad scope token=sk-secret")
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert outcome.attempt == 1
    assert outcome.error == "SyncPermanentError: adapter_poll_failed"
    assert "bad scope" not in (outcome.error or "")
    assert "sk-secret" not in json.dumps(
        [outcome.as_metrics(), _job_rows(cp)[0], _connector(cp, CONN_A)])


# ── 5. lease expiry recovery + token fencing ────────────────────────────────


def test_lease_expiry_recovery_reclaims_and_old_token_cannot_complete() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w-new",
        adapters={"synthetic_feed": _StaticAdapter(
            items=[_item("coord-1")], cursor={"page": 1})},
        clock=lambda: T0 + timedelta(seconds=61),
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)

    crashed = sc.connector_sync_job_claim(
        cp, worker_id="crashed", lease_seconds=60, now=T0.isoformat())
    assert crashed["claimed"] is True
    old_token = crashed["job"]["lock_token"]
    old_job = crashed["job"]["job_id"]

    # A new worker reaps the expired lease and re-claims the same job (attempt 2).
    reaped = sc.connector_sync_job_claim(
        cp, worker_id="w-new", lease_seconds=60,
        now=(T0 + timedelta(seconds=61)).isoformat())
    assert reaped["claimed"] is True
    assert reaped["reaped"] == 1
    new_token = reaped["job"]["lock_token"]
    assert reaped["job"]["attempt"] == 2
    assert reaped["job"]["job_id"] == old_job

    # The crashed worker's old token can no longer complete or fail the job.
    stale_complete = sc.connector_sync_job_complete(
        cp, org_id=ORG_A, connector_id=CONN_A, job_id=old_job,
        lock_token=old_token, new_cursor={"page": 99},
        now=(T0 + timedelta(seconds=62)).isoformat(),
    )
    assert stale_complete["completed"] is False
    assert stale_complete["reason"] == "lock_token_mismatch"
    stale_fail = sc.connector_sync_job_fail(
        cp, org_id=ORG_A, connector_id=CONN_A, job_id=old_job,
        lock_token=old_token, error="crashed", retryable=True,
        retry_delay_seconds=1,
        now=(T0 + timedelta(seconds=62)).isoformat(),
    )
    assert stale_fail["failed"] is False
    assert stale_fail["reason"] == "lock_token_mismatch"
    assert _connector(cp, CONN_A)["sync_cursor"] is None

    done = sc.connector_sync_job_complete(
        cp, org_id=ORG_A, connector_id=CONN_A, job_id=old_job,
        lock_token=new_token, new_cursor={"page": 1},
        now=(T0 + timedelta(seconds=63)).isoformat(),
    )
    assert done["completed"] is True and done["cursor_advanced"] is True
    assert _connector(cp, CONN_A)["sync_cursor"] == {"page": 1}

    # Now the worker path: a crashed lease on another connector is reclaimed by
    # a fresh worker and completes through the normal flow.
    worker.enqueue(ORG_B, CONN_B, trigger="manual", now=T0)
    crashed_b = sc.connector_sync_job_claim(
        cp, worker_id="crashed-2", lease_seconds=60, now=T0.isoformat())
    assert crashed_b["claimed"] is True
    outcome = worker.run_one(T0 + timedelta(seconds=61))
    assert outcome is not None and outcome.status == "done"
    assert outcome.attempt == 2
    jobs_b = [j for j in _job_rows(cp) if j["connector_id"] == CONN_B]
    assert jobs_b[0]["attempt"] == 2
    assert jobs_b[0]["status"] == "done"
    assert _connector(cp, CONN_B)["sync_cursor"] == {"page": 1}


def test_lease_expiry_after_max_attempts_dead_letters() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w",
        adapters={"synthetic_feed": _StaticAdapter()},
        clock=lambda: T0 + timedelta(seconds=61), max_attempts=1,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    claimed = sc.connector_sync_job_claim(
        cp, worker_id="crashed", lease_seconds=60, now=T0.isoformat())
    assert claimed["claimed"] is True

    outcome = worker.run_one(T0 + timedelta(seconds=61))
    assert outcome is None  # nothing claimable: the job dead-lettered on reap
    job = _job_rows(cp)[0]
    assert job["status"] == "dead_letter"
    assert job["last_error"] == "lease_expired_after_max_attempts"
    assert _connector(cp, CONN_A)["sync_status"] == "error"


# ── 6. config-generation fencing ────────────────────────────────────────────


def test_stale_generation_is_cancelled_at_claim_and_mid_poll() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )

    # (a) rotation between enqueue and claim: the claim cancels the stale job.
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    _connector(cp, CONN_A)["config_generation"] = 2
    assert worker.run_one(T0) is None
    job = _job_rows(cp)[0]
    assert job["status"] == "cancelled"
    assert job["last_error"] == "stale_config_generation"
    assert adapter.calls == []

    # (b) rotation DURING poll: the pre-admission fence stops the write.
    def _rotate(**kwargs):
        if kwargs["connector"].get("id") == CONN_A2:
            _connector(cp, CONN_A2)["config_generation"] = 2

    adapter.side_effect = _rotate
    adapter.error = None
    worker.enqueue(ORG_A, CONN_A2, trigger="manual", now=T0 + timedelta(seconds=1))
    outcome = worker.run_one(T0 + timedelta(seconds=1))
    assert outcome is not None
    assert outcome.status == "cancelled"
    assert "stale_config_generation" in (outcome.error or "")
    assert outcome.items_admitted == 0
    assert sdk.batches == []
    assert _connector(cp, CONN_A2)["sync_cursor"] is None
    jobs = {j["connector_id"]: j for j in _job_rows(cp)}
    assert jobs[CONN_A2]["status"] == "cancelled"

    # (c) an adapter-raised StaleSyncGenerationError carrying an arbitrary
    # snake_case secret is collapsed to the fixed code before persistence.
    adapter.side_effect = None
    adapter.error = StaleSyncGenerationError("sk_live_51abc: upstream")
    worker.enqueue(ORG_A, CONN_A2, trigger="manual", now=T0 + timedelta(seconds=2))
    leaked = worker.run_one(T0 + timedelta(seconds=2))
    assert leaked is not None
    assert leaked.error == "StaleSyncGenerationError: stale_config_generation"
    assert "sk_live_51abc" not in json.dumps(
        [leaked.as_metrics(), _job_rows(cp), _connector(cp, CONN_A2)])
    assert _connector(cp, CONN_A2)["last_error"] == (
        "StaleSyncGenerationError: stale_config_generation")


# ── 7. per-tenant isolation + tenant running cap ────────────────────────────


def test_per_tenant_isolation_failing_tenant_does_not_stall_peer() -> None:
    cp = _cp()
    sdk = _RecordingSDK()

    class _Adapter:
        def __init__(self) -> None:
            self.seen = []

        def poll(self, *, connector, cursor, credential):
            self.seen.append(connector.get("id"))
            if connector.get("org_id") == ORG_A:
                raise SyncRetryableError("tenant A rate limited")
            return SyncBatch(
                items=(_item("b-1"),), next_cursor={"page": 1})

    adapter = _Adapter()
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        backoff_base_seconds=60.0, backoff_jitter=0.0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0)
    worker.enqueue(ORG_A, CONN_A2, trigger="schedule", now=T0)
    worker.enqueue(ORG_B, CONN_B, trigger="schedule", now=T0)

    out_a = worker.run_one(T0)
    assert out_a is not None and out_a.status == "queued"
    out_a2 = worker.run_one(T0)
    assert out_a2 is not None and out_a2.status == "queued"
    out_b = worker.run_one(T0)
    assert out_b is not None and out_b.status == "done"
    assert out_b.org_id == ORG_B
    assert _connector(cp, CONN_B)["sync_cursor"] == {"page": 1}
    assert _connector(cp, CONN_A)["sync_status"] == "error"
    assert _connector(cp, CONN_A)["sync_cursor"] is None

    # Per-tenant cap: one org cannot occupy two running slots.
    _add_org_connector(cp, "org-sync-c", "33333333-0000-0000-0000-00000000000c")
    _add_org_connector(cp, "org-sync-c", "33333333-0000-0000-0000-0000000000c2")
    sc.connector_sync_job_enqueue(
        cp, org_id="org-sync-c", connector_id="33333333-0000-0000-0000-00000000000c",
        trigger="manual", max_attempts=5, now=T0.isoformat())
    sc.connector_sync_job_enqueue(
        cp, org_id="org-sync-c", connector_id="33333333-0000-0000-0000-0000000000c2",
        trigger="manual", max_attempts=5, now=T0.isoformat())
    first = sc.connector_sync_job_claim(
        cp, worker_id="holder", lease_seconds=120, max_tenant_running=1,
        now=T0.isoformat())
    assert first["claimed"] is True
    assert first["job"]["org_id"] == "org-sync-c"
    second = sc.connector_sync_job_claim(
        cp, worker_id="other", lease_seconds=120, max_tenant_running=1,
        now=T0.isoformat())
    assert second["claimed"] is False


# ── 8. concurrent workers: zero double-processing ───────────────────────────


def test_concurrent_workers_process_each_job_exactly_once() -> None:
    cp = FakeControlPlane(tables={"organizations": [], "connectors": [],
                                  "connector_sync_jobs": []})
    n_jobs = 8
    conn_ids = []
    for i in range(n_jobs):
        org = f"org-conc-{i}"
        conn = f"44444444-0000-0000-0000-{i:012d}"
        conn_ids.append(conn)
        _add_org_connector(cp, org, conn)
        sc.connector_sync_job_enqueue(
            cp, org_id=org, connector_id=conn, trigger="manual",
            max_attempts=5, now=T0.isoformat())

    sdk = _RecordingSDK()
    processed: list[str] = []
    processed_lock = threading.Lock()

    class _SlowAdapter:
        def poll(self, *, connector, cursor, credential):
            with processed_lock:
                processed.append(str(connector.get("id")))
            time.sleep(0.01)
            return SyncBatch(
                items=(_item(f"coord-{connector.get('id')}"),),
                next_cursor={"page": 1})

    outcomes: list = []
    outcomes_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def _run(worker_num: int) -> None:
        worker = ConnectorSyncWorker(
            cp, sdk_factory=lambda **_: sdk, worker_id=f"w-{worker_num}",
            adapters={"synthetic_feed": _SlowAdapter()},
            clock=lambda: T0,
        )
        barrier.wait()
        while True:
            out = worker.run_one(T0)
            if out is None:
                return
            with outcomes_lock:
                outcomes.append(out)

    threads = [threading.Thread(target=_run, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert sorted(processed) == sorted(conn_ids)
    assert len(processed) == n_jobs
    assert len(outcomes) == n_jobs
    assert all(o.status == "done" for o in outcomes)
    assert len(sdk.points) == n_jobs
    for job in _job_rows(cp):
        assert job["status"] == "done"
        assert job["attempt"] == 1

    # Single job, four racing workers: exactly one claims it.
    cp2 = FakeControlPlane(tables={"organizations": [], "connectors": [],
                                   "connector_sync_jobs": []})
    _add_org_connector(cp2, "org-race", "55555555-0000-0000-0000-000000000001")
    sc.connector_sync_job_enqueue(
        cp2, org_id="org-race", connector_id="55555555-0000-0000-0000-000000000001",
        trigger="manual", max_attempts=5, now=T0.isoformat())
    wins: list = []
    wins_lock = threading.Lock()
    barrier2 = threading.Barrier(4)

    def _race(num: int) -> None:
        worker = ConnectorSyncWorker(
            cp2, sdk=sdk, worker_id=f"race-{num}",
            adapters={"synthetic_feed": _SlowAdapter()},
            clock=lambda: T0,
        )
        barrier2.wait()
        out = worker.run_one(T0)
        if out is not None:
            with wins_lock:
                wins.append(out)

    threads2 = [threading.Thread(target=_race, args=(i,)) for i in range(4)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join(timeout=10)
    assert len(wins) == 1
    assert wins[0].status == "done"


# ── 9. idempotent cursor resume after a completion fault ────────────────────


class _FaultyCompleteCP:
    """Proxy cp injecting complete-RPC faults (pre-commit or lost response)."""

    def __init__(self, inner, *, fail_before: int = 0, fail_after: int = 0) -> None:
        self._inner = inner
        self.fail_before = fail_before
        self.fail_after = fail_after

    def rpc_value(self, fn, body=None):
        if fn == "complete_connector_sync_job":
            if self.fail_before > 0:
                self.fail_before -= 1
                raise RuntimeError("simulated pre-commit complete RPC failure")
            result = self._inner.rpc_value(fn, body)
            if self.fail_after > 0:
                self.fail_after -= 1
                raise RuntimeError("simulated lost complete response after commit")
            return result
        return self._inner.rpc_value(fn, body)

    def query(self, *args, **kwargs):
        return self._inner.query(*args, **kwargs)

    def query_with_total(self, *args, **kwargs):
        return self._inner.query_with_total(*args, **kwargs)


def test_idempotent_cursor_resume_after_complete_fault() -> None:
    inner = _cp()
    # Fail both complete attempts in the first run (pre-commit), forcing a requeue.
    cp = _FaultyCompleteCP(inner, fail_before=2)
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-2")],
        cursor={"page": 1, "last": "coord-2"},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        backoff_base_seconds=5.0, backoff_jitter=0.0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)

    # First attempt: items admitted, complete RPC faults -> job requeues and
    # the cursor remains at the last committed prefix (None).
    first = worker.run_one(T0)
    assert first is not None
    assert first.status == "queued"
    assert first.retry_delay_seconds == 5
    assert _connector(inner, CONN_A)["sync_cursor"] is None
    job = _job_rows(inner)[0]
    assert job["status"] == "queued"
    assert job["attempt"] == 1
    assert len(sdk.points) == 2

    # Retry after backoff: the adapter polls from the SAME cursor, re-submits
    # the same items (admission dedupes -> still 2 points), and the cursor
    # advances only now that completion landed.
    second = worker.run_one(T0 + timedelta(seconds=6))
    assert second is not None
    assert second.status == "done"
    assert second.attempt == 2
    assert adapter.calls[1]["cursor"] is None
    assert len(sdk.points) == 2  # idempotent admission, no duplicate points
    assert _connector(inner, CONN_A)["sync_cursor"] == {"page": 1, "last": "coord-2"}
    assert second.cursor_advanced is True
    assert _job_rows(inner)[0]["status"] == "done"


def test_lost_complete_response_is_retried_as_success() -> None:
    inner = _cp()
    cp = _FaultyCompleteCP(inner, fail_after=1)
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-2")],
        cursor={"page": 1, "last": "coord-2"},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "done"
    assert outcome.items_admitted == 2
    assert outcome.cursor_advanced is False
    assert adapter.calls and len(adapter.calls) == 1
    assert len(sdk.points) == 2
    assert _connector(inner, CONN_A)["sync_cursor"] == {"page": 1, "last": "coord-2"}
    assert _job_rows(inner)[0]["status"] == "done"
    stats = worker.stats()
    assert stats["jobs_done"] == 1 and stats["jobs_errored"] == 0


def test_lost_complete_responses_reconcile_already_completed_as_done() -> None:
    inner = _cp()
    cp = _FaultyCompleteCP(inner, fail_after=2)
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-2")],
        cursor={"page": 1, "last": "coord-2"},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "done"
    assert outcome.items_admitted == 2
    assert outcome.cursor_advanced is False
    assert outcome.error is None
    assert _job_rows(inner)[0]["status"] == "done"
    assert inner.tables["connector_sync_admitted_points"] == []
    stats = worker.stats()
    assert stats["jobs_done"] == 1 and stats["jobs_errored"] == 0


# ── 10. sweep + health telemetry loop ───────────────────────────────────────


def test_run_forever_sweeps_drains_and_emits_health() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    adapter = _StaticAdapter(items=[_item("coord-1")], cursor={"page": 1})
    events: list[dict] = []
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w-loop",
        adapters={"synthetic_feed": adapter},
        metrics_sink=events.append, clock=lambda: T0,
    )
    iterations = worker.run_forever(
        poll_interval=0.0, sweep_interval=0.0, max_iterations=1)
    assert iterations == 1
    # Sweep enqueued a job for every sync-eligible connector (3 connectors),
    # the drain processed what the tenant cap allowed.
    assert worker.stats()["jobs_claimed"] >= 1
    assert worker.stats()["jobs_done"] >= 1
    health_metrics = [e for e in events if e["event"] == "connector_sync_queue_health"]
    assert len(health_metrics) == 1
    hm = health_metrics[0]
    assert "totals" in hm and "by_org" in hm
    assert hm["totals"]["done"] >= 1


def test_empty_cursor_preserves_committed_checkpoint_and_bad_cursor_dead_letters() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    _connector(cp, CONN_A)["sync_cursor"] = {"page": 5, "last": "coord-5"}
    adapter = _StaticAdapter(items=[_item("coord-6")])  # next_cursor default None
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.cursor_advanced is False
    # An adapter that returns no new checkpoint must NOT wipe the old cursor.
    assert _connector(cp, CONN_A)["sync_cursor"] == {"page": 5, "last": "coord-5"}

    # A non-mapping cursor is a permanent shape refusal, not a transient retry.
    adapter.cursor = ["not", "a", "mapping"]
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0 + timedelta(seconds=1))
    bad = worker.run_one(T0 + timedelta(seconds=1))
    assert bad is not None and bad.status == "dead_letter"
    assert "invalid_cursor_shape" in (bad.error or "")
    assert _connector(cp, CONN_A)["sync_cursor"] == {"page": 5, "last": "coord-5"}


def test_sdk_factory_binds_tenant_graph_and_point_props_carry_tenancy() -> None:
    cp = _cp()
    conn = _connector(cp, CONN_A)
    conn.update({
        "graph_id": "graph-tenant-a",
        "admission_scope": "org:default",
        "logical_source_key": "synthetic_feed:acct-a",
    })
    sdk = _RecordingSDK()
    factory_calls: list[dict] = []

    def _factory(*, org_id: str, graph_id: str):
        factory_calls.append({"org_id": org_id, "graph_id": graph_id})
        return sdk

    worker = ConnectorSyncWorker(
        cp, sdk_factory=_factory, worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=[_item("coord-1")], cursor={"page": 1})},
        clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert factory_calls == [{"org_id": ORG_A, "graph_id": "graph-tenant-a"}]
    pt = next(iter(sdk.points.values()))
    assert pt["props"]["orgId"] == ORG_A
    assert pt["props"]["graphId"] == "graph-tenant-a"
    assert pt["props"]["admissionScope"] == "org:default"
    assert pt["props"]["logicalSourceKey"] == "synthetic_feed:acct-a"


def test_worker_does_not_claim_source_types_it_cannot_run() -> None:
    cp = _cp()
    from tortoise.crypto import encrypt_token

    conn = _connector(cp, CONN_A)
    conn["source_type"] = "github"
    conn["credential_enc"] = encrypt_token('{"access_token":"tenant-tok"}')
    sdk = _RecordingSDK()
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    assert worker.run_one(T0) is None
    assert _job_rows(cp)[0]["status"] == "queued"
    assert sdk.batches == []


def test_rotation_after_admission_cancels_without_cursor_advance() -> None:
    cp = _cp()
    sdk = _RecordingSDK()

    def _admit(job, connector, items):
        # Simulate a configuration rotation landing between the pre-admission
        # fence read and the atomic completion fence.
        _connector(cp, CONN_A)["config_generation"] = 2
        return AdmissionReport(submitted=len(items), created=len(items), deduped=0)

    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=[_item("coord-1")], cursor={"page": 1})},
        admit_items=_admit, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None
    assert outcome.status == "cancelled"
    assert outcome.error == "stale_config_generation"
    assert outcome.cursor_advanced is False
    assert outcome.items_admitted == 1
    assert _connector(cp, CONN_A)["sync_cursor"] is None
    assert _job_rows(cp)[0]["status"] == "cancelled"


def test_admission_enforces_tombstone_and_canonical_logical_source_key() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    canonical_key = f"synthetic_feed:{CONN_A}"
    cp.tables["connector_erasure_tombstones"] = [{
        "id": "tomb-1", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical_key,
        "external_coordinate": "erased-coord",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    adapter = _StaticAdapter(
        items=[_item(" erased-coord "), _item("kept-coord")],
        cursor={"page": 1},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.items_withheld == 1
    assert outcome.items_admitted == 1
    assert outcome.items_created == 1
    assert len(sdk.points) == 1
    kept = next(iter(sdk.points.values()))
    assert kept["props"]["externalCoordinate"] == "kept-coord"
    assert kept["props"]["logicalSourceKey"] == canonical_key
    assert _job_rows(cp)[0]["result"]["items_withheld"] == 1


def test_cancelled_stale_job_completion_reports_stale_not_invalid_status() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    claimed = sc.connector_sync_job_claim(
        cp, worker_id="w1", lease_seconds=60, now=T0.isoformat())
    assert claimed["claimed"] is True
    token = claimed["job"]["lock_token"]
    job_id = claimed["job"]["job_id"]
    _connector(cp, CONN_A)["config_generation"] = 2
    # Another worker's claim observes the rotation and cancels the stale job.
    sweep = sc.connector_sync_job_claim(
        cp, worker_id="w2", lease_seconds=60,
        now=(T0 + timedelta(seconds=1)).isoformat())
    assert sweep["claimed"] is False
    assert sweep["cancelled_stale"] == 1

    done = sc.connector_sync_job_complete(
        cp, org_id=ORG_A, connector_id=CONN_A, job_id=job_id,
        lock_token=token, new_cursor={"page": 9},
        now=(T0 + timedelta(seconds=2)).isoformat())
    assert done["completed"] is False
    assert done["reason"] == "stale_config_generation"
    failed = sc.connector_sync_job_fail(
        cp, org_id=ORG_A, connector_id=CONN_A, job_id=job_id,
        lock_token=token, error="stale", retryable=False,
        retry_delay_seconds=0, now=(T0 + timedelta(seconds=2)).isoformat())
    assert failed["failed"] is True
    assert failed["status"] == "cancelled"
    assert failed["reason"] == "stale_config_generation"
    assert _connector(cp, CONN_A)["sync_cursor"] is None


def test_pii_coordinate_and_cursor_refusals_do_not_leak_pii() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    secret_coord = "alice@example.com"
    bad_item = ConnectorSyncItem(
        external_coordinate=secret_coord,
        content="statement about alice",
        source_url="https://source.example.test/1",
        source_kind="document",
    )
    adapter = _StaticAdapter(items=[bad_item], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert "coordinate_refused" in (outcome.error or "")
    assert secret_coord not in (outcome.error or "")
    rendered = json.dumps([outcome.as_metrics(), _job_rows(cp)[0], _connector(cp, CONN_A)])
    assert secret_coord not in rendered
    assert sdk.batches == []

    # PII in a proposed cursor is refused permanently and never persisted.
    pii_cursor = {"email": secret_coord}
    adapter.items = ()
    adapter.cursor = pii_cursor
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0 + timedelta(seconds=1))
    outcome2 = worker.run_one(T0 + timedelta(seconds=1))
    assert outcome2 is not None and outcome2.status == "dead_letter"
    assert "cursor_refused_pii" in (outcome2.error or "")
    assert secret_coord not in (outcome2.error or "")
    assert _connector(cp, CONN_A)["sync_cursor"] is None
    assert secret_coord not in json.dumps(_job_rows(cp)[1])


def test_tombstone_landing_during_write_is_compensated() -> None:
    cp = _cp()
    canonical_key = f"synthetic_feed:{CONN_A}"

    class _LateTombstoneSDK(_RecordingSDK):
        def write_knowledge_batch(self, bundle, *, granularity="bulk",
                                  promotion_policy="gated"):
            result = super().write_knowledge_batch(
                bundle, granularity=granularity,
                promotion_policy=promotion_policy)
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-late", "org_id": ORG_A, "connector_id": CONN_A,
                "logical_source_key": canonical_key,
                "external_coordinate": "erased-during-write",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
            return result

    sdk = _LateTombstoneSDK()
    adapter = _StaticAdapter(
        items=[_item("erased-during-write"), _item("kept-coord")],
        cursor={"page": 1},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.items_withheld == 1
    assert outcome.items_admitted == 1
    assert outcome.items_created == 1
    assert len(sdk.points) == 1
    survivor = next(iter(sdk.points.values()))
    assert survivor["props"]["externalCoordinate"] == "kept-coord"


def test_tombstoned_coordinate_cleanup_deletes_prior_worker_residue() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables["connector_erasure_tombstones"] = [{
        "id": "tomb-1", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "erased-coord",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    }]
    erased_hash = hashlib.sha256(b"erased-coord").hexdigest()
    other_hash = hashlib.sha256(b"other-coord").hexdigest()
    cp.tables["connector_sync_admitted_points"] = [
        {"id": "adm-1", "job_id": "job-old", "org_id": ORG_A,
         "connector_id": CONN_A, "external_coordinate": erased_hash,
         "point_id": "old-worker-point", "created_at": T0.isoformat()},
        {"id": "adm-2", "job_id": "job-old", "org_id": ORG_A,
         "connector_id": CONN_A, "external_coordinate": other_hash,
         "point_id": "other-coord-point", "created_at": T0.isoformat()},
    ]

    class _CleanupSDK(_RecordingSDK):
        def __init__(self):
            super().__init__()
            self.deleted: list[str] = []

        def delete_knowledge(self, entity_id: str) -> bool:
            self.deleted.append(entity_id)
            return True

    sdk = _CleanupSDK()
    adapter = _StaticAdapter(
        items=[_item("erased-coord"), _item("kept-coord")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert sdk.deleted == ["old-worker-point"]
    assert outcome.items_withheld == 1
    assert outcome.items_created == 1
    remaining_ledger = cp.tables["connector_sync_admitted_points"]
    assert all(r["external_coordinate"] != erased_hash for r in remaining_ledger)
    assert any(r["point_id"] == "other-coord-point" for r in remaining_ledger)


def test_tombstone_during_write_does_not_delete_deduped_existing_point() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"

    class _DedupTombstoneSDK(_RecordingSDK):
        def __init__(self):
            super().__init__()
            self.deleted: list[str] = []
            # Pre-existing point with the same kind/content (fold/dedup hit).
            self.points[("statement", "existing content")] = {
                "id": "pt-existing", "kind": "statement",
                "content": "existing content", "status": "draft",
                "props": {"externalCoordinate": "other-coord"},
                "source_url": None, "source_kind": None,
            }

        def write_knowledge_batch(self, bundle, *, granularity="bulk",
                                  promotion_policy="gated"):
            result = super().write_knowledge_batch(
                bundle, granularity=granularity,
                promotion_policy=promotion_policy)
            cp.tables.setdefault("connector_erasure_tombstones", []).append({
                "id": "tomb-dedup", "org_id": ORG_A, "connector_id": CONN_A,
                "logical_source_key": canonical,
                "external_coordinate": "erased-dedup",
                "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
            })
            return result

        def delete_knowledge(self, entity_id: str) -> bool:
            self.deleted.append(entity_id)
            return super().delete_knowledge(entity_id)

    sdk = _DedupTombstoneSDK()
    adapter = _StaticAdapter(
        items=[_item("erased-dedup", content="existing content")],
        cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert sdk.deleted == []
    assert ("statement", "existing content") in sdk.points
    assert outcome.items_admitted == 0
    assert outcome.items_created == 0
    assert outcome.items_deduped == 0
    assert outcome.items_withheld == 1


def test_partial_write_failure_keeps_ledger_for_erasure_cleanup() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"

    class _PartialFailSDK(_RecordingSDK):
        def __init__(self):
            super().__init__()
            self.fail_first = True

        def write_knowledge_batch(self, bundle, *, granularity="bulk",
                                  promotion_policy="gated"):
            if self.fail_first:
                self.fail_first = False
                pt = bundle["points"][0]
                self.points[(pt.get("kind"), pt["content"])] = {
                    "id": pt["id"], "kind": pt.get("kind"),
                    "content": pt["content"], "status": "draft",
                    "props": dict(pt.get("props") or {}),
                    "source_url": None, "source_kind": None,
                }
                raise RuntimeError("simulated mid-write failure")
            return super().write_knowledge_batch(
                bundle, granularity=granularity,
                promotion_policy=promotion_policy)

    sdk = _PartialFailSDK()
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-2")],
        cursor={"page": 1},
    )
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        backoff_base_seconds=5.0, backoff_jitter=0.0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    first = worker.run_one(T0)
    assert first is not None and first.status == "queued"
    created_key = ("statement", "statement for coord-1")
    assert created_key in sdk.points
    ledger = cp.tables["connector_sync_admitted_points"]
    assert any(r["point_id"] == sdk.points[created_key]["id"]
               for r in ledger), "ledger row for created point must survive failure"

    # A tombstone lands on coord-1; retry must find the ledger row, delete the
    # partially-created point, and admit only coord-2.
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-partial", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "coord-1",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    second = worker.run_one(T0 + timedelta(seconds=6))
    assert second is not None and second.status == "done"
    assert second.items_withheld == 1
    assert second.items_admitted == 1
    assert second.items_created == 1
    assert created_key not in sdk.points
    assert ("statement", "statement for coord-2") in sdk.points
    assert cp.tables["connector_sync_admitted_points"] == []


def test_dedup_hit_does_not_reassign_existing_connector_provenance() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    sdk.points[("statement", "statement for coord-1")] = {
        "id": "pt-existing-other-connector",
        "kind": "statement",
        "content": "statement for coord-1",
        "status": "draft",
        "props": {
            "connectorId": "other-connector",
            "logicalSourceKey": "synthetic_feed:other",
            "externalCoordinate": "other-coord",
            "orgId": "other-org",
            "admissionScope": "org:default",
        },
        "source_url": None,
        "source_kind": None,
    }
    adapter = _StaticAdapter(items=[_item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.items_deduped == 1
    assert outcome.items_admitted == 1
    assert outcome.items_created == 0
    existing = sdk.points[("statement", "statement for coord-1")]
    assert existing["id"] == "pt-existing-other-connector"
    assert existing["props"]["connectorId"] == "other-connector"
    assert existing["props"]["logicalSourceKey"] == "synthetic_feed:other"
    assert existing["props"]["externalCoordinate"] == "other-coord"
    assert "configGeneration" not in existing["props"]


def test_worker_rejects_invalid_configuration() -> None:
    cp = _cp()
    bad = [
        {"lease_seconds": 0},
        {"lease_seconds": 3601},
        {"max_attempts": 0},
        {"max_attempts": 51},
        {"max_tenant_running": 0},
        {"max_tenant_running": 101},
        {"backoff_base_seconds": 0},
        {"backoff_cap_seconds": -1},
        {"backoff_cap_seconds": 86401},
        {"backoff_jitter": 1.5},
        {"lease_seconds": 1, "heartbeat_interval_seconds": 1},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            ConnectorSyncWorker(cp, sdk=_RecordingSDK(), **kwargs)
    short_lease = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), lease_seconds=1)
    assert short_lease.heartbeat_interval_seconds < short_lease.lease_seconds


def test_sweep_only_enqueues_supported_source_types_and_missing_graph_dead_letters() -> None:
    cp = _cp()
    gh_conn = "99999999-0000-0000-0000-000000000001"
    cp.tables["connectors"].append({
        "id": gh_conn, "org_id": ORG_A, "source_type": "github",
        "config": {}, "sync_status": "idle", "sync_cursor": None,
        "credential_enc": None, "config_generation": 1,
        "graph_id": "graph-sync-a", "created_at": T0.isoformat(),
    })
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()}, clock=lambda: T0,
    )
    results = worker.sweep_due(T0)
    enqueued_connectors = {j["connector_id"] for j in _job_rows(cp)}
    assert gh_conn not in enqueued_connectors
    assert all(r.get("connector_id") != gh_conn for r in results)

    # A connector without a target graph is refused before admission.
    _job_rows(cp).clear()
    _connector(cp, CONN_A)["graph_id"] = None
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0 + timedelta(seconds=1))
    outcome = worker.run_one(T0 + timedelta(seconds=1))
    assert outcome is not None and outcome.status == "dead_letter"
    assert "connector_missing_graph_id" in (outcome.error or "")


def test_health_reports_latest_dead_letter_error() -> None:
    cp = _cp()
    cp.tables["connector_sync_jobs"] = [
        {"job_id": "j-old", "org_id": ORG_A, "connector_id": CONN_A,
         "trigger": "manual", "config_generation": 1, "status": "dead_letter",
         "attempt": 1, "max_attempts": 1, "created_at": T0.isoformat(),
         "updated_at": T0.isoformat(), "finished_at": T0.isoformat(),
         "last_error": "zzz older error"},
        {"job_id": "j-new", "org_id": ORG_A, "connector_id": CONN_A,
         "trigger": "manual", "config_generation": 1, "status": "dead_letter",
         "attempt": 1, "max_attempts": 1,
         "created_at": (T0 + timedelta(seconds=10)).isoformat(),
         "updated_at": (T0 + timedelta(seconds=10)).isoformat(),
         "finished_at": (T0 + timedelta(seconds=10)).isoformat(),
         "last_error": "aaa newer error"},
    ]
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1", adapters={},
        clock=lambda: T0 + timedelta(seconds=20))
    health = worker.health(org_id=ORG_A, now=T0 + timedelta(seconds=20))
    assert health["by_org"][0]["last_dead_letter_error"] == "aaa newer error"


def test_webhook_while_job_running_queues_follow_up_and_keeps_key() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0,
    )
    first = worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0)
    assert first["enqueued"] is True
    claimed = sc.connector_sync_job_claim(
        cp, worker_id="other", lease_seconds=60, now=T0.isoformat())
    assert claimed["claimed"] is True
    webhook = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-run",
        now=T0 + timedelta(seconds=1))
    assert webhook["enqueued"] is True
    assert webhook["job_id"] != first["job_id"]
    dup = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-run",
        now=T0 + timedelta(seconds=2))
    assert dup["enqueued"] is False
    assert dup["reason"] == "duplicate_idempotency_key"
    assert dup["job_id"] == webhook["job_id"]


def test_validation_failure_dead_letters_without_retry_and_clears_ledger() -> None:
    cp = _cp()

    class _ValidationFailSDK(_RecordingSDK):
        def write_knowledge_batch(self, bundle, *, granularity="bulk",
                                  promotion_policy="gated"):
            raise BundleValidationError([
                {"section": "points", "index": 0, "message": "bad item"}
            ])

    adapter = _StaticAdapter(items=[_item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=_ValidationFailSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        max_attempts=3,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert outcome.error == "SyncPermanentError: admission_bundle_invalid"
    assert len(adapter.calls) == 1
    assert cp.tables["connector_sync_admitted_points"] == []


def test_duplicate_tombstoned_coordinate_counts_withheld_once() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-dup", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "coord-1",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    adapter = _StaticAdapter(
        items=[_item("coord-1"), _item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert outcome.items_withheld == 1
    assert outcome.items_admitted == 0


def test_erasure_scrubs_queue_ledger_and_job_payloads() -> None:
    import hashlib

    from tortoise.connectors.analytic_base import erase_customer_pii

    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0,
    )
    enq = worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    job = _job_rows(cp)[0]
    job["status"] = "dead_letter"
    job["last_error"] = "SyncPermanentError: bad coordinate coord-pii"
    job["result"] = {"note": "coord-pii"}
    coord_hash = hashlib.sha256(b"coord-pii").hexdigest()
    cp.tables.setdefault("connector_sync_admitted_points", []).append({
        "id": "ledger-1", "job_id": enq["job_id"], "org_id": ORG_A,
        "connector_id": CONN_A, "external_coordinate": coord_hash,
        "point_id": "pt-1", "created_at": T0.isoformat(),
    })
    job["idempotency_key"] = "delivery-coord-pii"
    cp.tables["connector_sync_idempotency_keys"] = [{
        "id": "idem-1", "org_id": ORG_A, "connector_id": CONN_A,
        "idempotency_key": "delivery-coord-pii", "job_id": enq["job_id"],
        "created_at": T0.isoformat(),
    }, {
        "id": "idem-b", "org_id": ORG_A, "connector_id": CONN_A2,
        "idempotency_key": "delivery-coord-pii", "job_id": "job-b",
        "created_at": T0.isoformat(),
    }]
    cp.tables["connector_sync_jobs"].append({
        "job_id": "job-b", "org_id": ORG_A, "connector_id": CONN_A2,
        "trigger": "webhook", "idempotency_key": "delivery-coord-pii",
        "config_generation": 1, "status": "done", "attempt": 1,
        "max_attempts": 5, "available_at": T0.isoformat(),
        "locked_by": None, "lock_token": None, "locked_until": None,
        "started_at": None, "finished_at": T0.isoformat(),
        "last_error": "other-coord-pii", "result": {"note": "coord-pii"},
        "created_at": T0.isoformat(), "updated_at": T0.isoformat(),
    })
    erase_customer_pii(
        cp, org_id=ORG_A, connector_id=CONN_A,
        external_coordinate="coord-pii")
    ledger = cp.tables["connector_sync_admitted_points"]
    assert len(ledger) == 1
    assert "coord-pii" not in json.dumps(ledger)
    assert job.get("idempotency_key") is None
    assert "coord-pii" not in (job.get("last_error") or "")
    assert "coord-pii" not in json.dumps(job.get("result"))
    other_job = next(
        j for j in cp.tables["connector_sync_jobs"] if j["job_id"] == "job-b")
    assert other_job["idempotency_key"] == "delivery-coord-pii"
    assert other_job["last_error"] == "other-coord-pii"
    keys = cp.tables["connector_sync_idempotency_keys"]
    assert any(k["id"] == "idem-b" for k in keys)
    assert all(k.get("id") != "idem-1" for k in keys)
    other_key = next(k for k in keys if k["id"] == "idem-b")
    assert other_key["idempotency_key"] == "delivery-coord-pii"


def test_erasure_scrubs_numeric_cursor_values() -> None:
    from tortoise.connectors.analytic_base import erase_customer_pii

    cp = _cp()
    _connector(cp, CONN_A)["sync_cursor"] = {"since_id": 1234}
    erase_customer_pii(
        cp, org_id=ORG_A, connector_id=CONN_A,
        external_coordinate="acct:item:1234")
    assert _connector(cp, CONN_A)["sync_cursor"] == {"since_id": "[ERASED]"}


def test_long_poll_heartbeat_renews_lease() -> None:
    import time as _time

    cp = _cp()

    class _SlowAdapter(_StaticAdapter):
        def poll(self, *, connector, cursor, credential):
            _time.sleep(0.15)
            return super().poll(
                connector=connector, cursor=cursor, credential=credential)

    adapter = _SlowAdapter(items=[_item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        lease_seconds=3, heartbeat_interval_seconds=0.05,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert worker.stats()["lease_renewals"] >= 1


def test_run_forever_survives_transient_control_plane_errors() -> None:
    class _FlakyCP:
        def __init__(self, inner):
            self._inner = inner
            self._fail_claim = True
            self._fail_health = True

        def rpc_value(self, fn, body=None):
            if fn == "claim_connector_sync_job" and self._fail_claim:
                self._fail_claim = False
                raise RuntimeError("transient claim timeout")
            if fn == "connector_sync_queue_health" and self._fail_health:
                self._fail_health = False
                raise RuntimeError("transient health timeout")
            return self._inner.rpc_value(fn, body)

        def query(self, *args, **kwargs):
            return self._inner.query(*args, **kwargs)

        def query_with_total(self, *args, **kwargs):
            return self._inner.query_with_total(*args, **kwargs)

    worker = ConnectorSyncWorker(
        _FlakyCP(_cp()), sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()}, clock=lambda: T0,
    )
    iterations = worker.run_forever(
        poll_interval=0, sweep_interval=1e9, run_sweep=False,
        max_iterations=2)
    assert iterations == 2


def test_cursor_embedding_erased_coordinate_dead_letters_without_advance() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-cursor", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "acct:item:2",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    adapter = _StaticAdapter(
        items=[_item("coord-1")], cursor={"page": 1, "last": "acct:item:2"})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert "erased_cursor_tombstoned" in (outcome.error or "")
    assert _connector(cp, CONN_A)["sync_cursor"] is None


def test_cursor_hyphen_adjacent_tombstone_dead_letters() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-cursor-hyphen", "org_id": ORG_A,
        "connector_id": CONN_A, "logical_source_key": canonical,
        "external_coordinate": "acct:2", "reason": "gdpr_erasure",
        "erased_at": T0.isoformat(),
    })
    adapter = _StaticAdapter(
        items=[_item("coord-1")],
        cursor={"page_token": "cursor-acct:2"})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert "erased_cursor_tombstoned" in (outcome.error or "")


def test_adapter_reserved_properties_are_filtered() -> None:
    job = _make_job()
    connector = {"id": CONN_A, "org_id": ORG_A, "graph_id": "g1",
                 "logical_source_key": f"synthetic_feed:{CONN_A}"}
    item = ConnectorSyncItem(
        external_coordinate="coord-1", content="kept content",
        properties={"status": "open", "sourcePath": "/secret",
                    "props": {"status": "live", "batch_id": "forged"},
                    "providerStage": "closed-won"},
    )
    bundle = build_admission_bundle(
        job=job, connector=connector, items=[item])
    props = bundle["points"][0]["props"]
    assert "status" not in props and "sourcePath" not in props
    assert "props" not in props
    assert props["providerProperty_providerStage"] == "closed-won"


def test_single_sdk_requires_scope_and_filters_claim_to_scope() -> None:
    cp = _cp()
    with pytest.raises(ValueError):
        _RealConnectorSyncWorker(cp, sdk=_RecordingSDK(), worker_id="w1",
                                 adapters={"synthetic_feed": _StaticAdapter()})
    worker = _RealConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        sdk_scope=(ORG_A, "graph-sync-a"),
        adapters={"synthetic_feed": _StaticAdapter(
            items=[_item("coord-a")], cursor={"page": 1})},
        clock=lambda: T0,
    )
    sc.connector_sync_job_enqueue(
        cp, org_id=ORG_B, connector_id=CONN_B, trigger="manual",
        now=T0.isoformat())
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    out = worker.run_one(T0)
    assert out is not None and out.status == "done"
    assert out.org_id == ORG_A
    b_job = next(j for j in _job_rows(cp) if j["connector_id"] == CONN_B)
    assert b_job["status"] == "queued"


def test_prune_terminal_jobs_removes_old_done_rows() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0, job_retention_days=7,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    out = worker.run_one(T0)
    assert out is not None and out.status == "done"
    dead = dict(_job_rows(cp)[0])
    dead.update({
        "job_id": "dead-parked", "status": "dead_letter",
        "finished_at": T0.isoformat(), "updated_at": T0.isoformat(),
    })
    _job_rows(cp).append(dead)
    future = T0 + timedelta(days=8)
    pruned = worker.prune_terminal_jobs(future)
    assert pruned["deleted"] == 1
    remaining = _job_rows(cp)
    assert len(remaining) == 1
    assert remaining[0]["job_id"] == "dead-parked"


def test_cursor_embedding_erased_numeric_suffix_dead_letters() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-cursor-num", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "acct:item:123456",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    adapter = _StaticAdapter(
        items=[_item("coord-1")],
        cursor={"page": 1, "since_id": 123456})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert "erased_cursor_tombstoned" in (outcome.error or "")
    assert _connector(cp, CONN_A)["sync_cursor"] is None


def test_cursor_tombstone_precheck_handles_escaped_and_unicode_values() -> None:
    canonical = f"synthetic_feed:{CONN_A}"
    for coord in ['a"b', "line\nbreak", "客户:用户id"]:
        cp = _cp()
        cp.tables.setdefault("connector_erasure_tombstones", []).append({
            "id": "tomb-cursor-esc", "org_id": ORG_A, "connector_id": CONN_A,
            "logical_source_key": canonical, "external_coordinate": coord,
            "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
        })
        sdk = _RecordingSDK()
        adapter = _StaticAdapter(
            items=[_item("coord-1")], cursor={"last": coord})
        worker = ConnectorSyncWorker(
            cp, sdk=sdk, worker_id="w1",
            adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        )
        worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
        outcome = worker.run_one(T0)
        assert outcome is not None and outcome.status == "dead_letter"
        assert "erased_cursor_tombstoned" in (outcome.error or "")
        assert sdk.points == {}


def test_cursor_tombstone_precheck_handles_scientific_and_decimal_numbers() -> None:
    canonical = f"synthetic_feed:{CONN_A}"
    cases = [
        (1e20, "acct:item:100000000000000000000"),
        (1e20, "acct:item:1e+20"),
        (10**20, "acct:item:1e+20"),
        (1e15, "acct:item:1e+15"),
        (5e-7, "acct:item:0.0000005"),
        ("1e+20", "acct:item:100000000000000000000"),
        ("1e+15", "acct:item:1000000000000000"),
    ]
    for number, coord in cases:
        cp = _cp()
        cp.tables.setdefault("connector_erasure_tombstones", []).append({
            "id": "tomb-cursor-numfmt", "org_id": ORG_A,
            "connector_id": CONN_A, "logical_source_key": canonical,
            "external_coordinate": coord, "reason": "gdpr_erasure",
            "erased_at": T0.isoformat(),
        })
        sdk = _RecordingSDK()
        adapter = _StaticAdapter(
            items=[_item("coord-1")], cursor={"since_id": number})
        worker = ConnectorSyncWorker(
            cp, sdk=sdk, worker_id="w1",
            adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        )
        worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
        outcome = worker.run_one(T0)
        assert outcome is not None and outcome.status == "dead_letter"
        assert "erased_cursor_tombstoned" in (outcome.error or "")
        assert sdk.points == {}

    # Adjacent large integer ID is numerically distinct from 1e20 and allowed.
    cp = _cp()
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-cursor-num-boundary", "org_id": ORG_A,
        "connector_id": CONN_A, "logical_source_key": canonical,
        "external_coordinate": "acct:item:1e+20",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    adapter = _StaticAdapter(
        items=[], cursor={"since_id": 100000000000000000001})
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "done"
    assert _connector(cp, CONN_A)["sync_cursor"] == {
        "since_id": 100000000000000000001}


def test_fake_complete_enforces_cursor_tombstone_fence() -> None:
    cp = _cp()
    canonical = f"synthetic_feed:{CONN_A}"
    cp.tables.setdefault("connector_erasure_tombstones", []).append({
        "id": "tomb-fake-fence", "org_id": ORG_A, "connector_id": CONN_A,
        "logical_source_key": canonical, "external_coordinate": "acct:item:2",
        "reason": "gdpr_erasure", "erased_at": T0.isoformat(),
    })
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()}, clock=lambda: T0,
    )
    enq = worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    claimed = sc.connector_sync_job_claim(
        cp, worker_id="w1", lease_seconds=60,
        max_tenant_running=1, now=T0.isoformat())
    assert claimed["claimed"] is True
    token = claimed["job"]["lock_token"]
    receipt = sc.connector_sync_job_complete(
        cp, org_id=ORG_A, connector_id=CONN_A,
        job_id=enq["job_id"], lock_token=token,
        new_cursor={"last": "acct:item:2"}, result={},
        now=T0.isoformat())
    assert receipt["completed"] is False
    assert receipt["reason"] == "erased_cursor_tombstoned"
    assert _connector(cp, CONN_A)["sync_cursor"] is None
    assert _job_rows(cp)[0]["status"] == "running"


def test_complete_refusal_erased_cursor_dead_letters_job() -> None:
    inner = _cp()

    class _RefuseCompleteCP:
        def rpc_value(self, fn, body=None):
            if fn == "complete_connector_sync_job":
                return {
                    "completed": False,
                    "cursor_advanced": False,
                    "reason": "erased_cursor_tombstoned",
                }
            return inner.rpc_value(fn, body)

        def query(self, *args, **kwargs):
            return inner.query(*args, **kwargs)

        def query_with_total(self, *args, **kwargs):
            return inner.query_with_total(*args, **kwargs)

    worker = ConnectorSyncWorker(
        _RefuseCompleteCP(), sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=[_item("coord-1")], cursor={"page": 1})},
        clock=lambda: T0,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert outcome is not None and outcome.status == "dead_letter"
    assert "erased_cursor_tombstoned" in (outcome.error or "")
    assert _job_rows(inner)[0]["status"] == "dead_letter"


def test_stale_worker_lease_reclaim_blocks_graph_admission() -> None:
    cp = _cp()
    sdk = _RecordingSDK()
    reclaim: dict = {}

    class _ReclaimDuringPoll(_StaticAdapter):
        def poll(self, *, connector, cursor, credential):
            result = sc.connector_sync_job_claim(
                cp, worker_id="reclaimer", lease_seconds=120,
                max_tenant_running=1,
                now=(T0 + timedelta(seconds=121)).isoformat())
            reclaim.update(result)
            return super().poll(
                connector=connector, cursor=cursor, credential=credential)

    adapter = _ReclaimDuringPoll(
        items=[_item("coord-1")], cursor={"page": 1})
    worker = ConnectorSyncWorker(
        cp, sdk=sdk, worker_id="w1",
        adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        lease_seconds=120,
    )
    worker.enqueue(ORG_A, CONN_A, trigger="manual", now=T0)
    outcome = worker.run_one(T0)
    assert reclaim.get("claimed") is True
    assert outcome is not None and outcome.status != "done"
    assert sdk.points == {}


def test_sweep_enqueue_failure_isolated_per_tenant() -> None:
    cp = _cp()
    events: list[dict] = []

    class _FailFirstEnqueue:
        def __init__(self, inner):
            self._inner = inner

        def rpc_value(self, fn, body=None):
            if (fn == "enqueue_connector_sync_job"
                    and str((body or {}).get("p_connector_id")) == CONN_A):
                raise RuntimeError("transient enqueue failure")
            return self._inner.rpc_value(fn, body)

        def query(self, *args, **kwargs):
            return self._inner.query(*args, **kwargs)

        def query_with_total(self, *args, **kwargs):
            return self._inner.query_with_total(*args, **kwargs)

    worker = ConnectorSyncWorker(
        _FailFirstEnqueue(cp), sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter()},
        metrics_sink=events.append, clock=lambda: T0,
    )
    results = worker.sweep_due(T0)
    failed = [r for r in results if r.get("reason") == "enqueue_error"]
    assert failed and failed[0]["connector_id"] == CONN_A
    assert any(r.get("enqueued") for r in results)
    assert any(e.get("event") == "connector_sync_enqueue_error"
               for e in events)


def test_build_admission_bundle_hashes_coordinate_source_url() -> None:
    job = SyncJob(
        job_id="j1", org_id=ORG_A, connector_id=CONN_A, trigger="manual",
        idempotency_key=None, config_generation=1, status="running",
        attempt=1, max_attempts=5,
    )
    connector = {"id": CONN_A, "org_id": ORG_A, "graph_id": "graph-sync-a",
                 "logical_source_key": f"synthetic_feed:{CONN_A}"}
    bundle = build_admission_bundle(
        job=job, connector=connector, items=[_item("coord-pii")])
    source_url = bundle["sources"][0]["url"]
    assert source_url.startswith("connector://")
    assert "coord-pii" not in source_url
    safe = build_admission_bundle(
        job=job, connector=connector,
        items=[ConnectorSyncItem(
            external_coordinate="coord-pii", content="safe url",
            source_url="https://source.example.test/other")])
    assert safe["sources"][0]["url"].startswith("connector://")
    assert "source.example.test" not in safe["sources"][0]["url"]


def test_enqueue_does_not_coalesce_onto_stale_generation_queued_job() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0,
    )
    stale = worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0)
    assert stale["enqueued"] is True
    _connector(cp, CONN_A)["config_generation"] = 2
    fresh = worker.enqueue(
        ORG_A, CONN_A, trigger="schedule", now=T0 + timedelta(seconds=1))
    assert fresh["enqueued"] is True
    assert fresh["job_id"] != stale["job_id"]
    assert fresh["config_generation"] == 2


def test_coalesced_webhook_key_is_retained_after_active_job_completes() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0,
    )
    scheduled = worker.enqueue(ORG_A, CONN_A, trigger="schedule", now=T0)
    assert scheduled["enqueued"] is True
    coalesced = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-9", now=T0)
    assert coalesced["enqueued"] is False
    assert coalesced["reason"] == "active_job_exists"
    assert coalesced["job_id"] == scheduled["job_id"]
    out = worker.run_one(T0)
    assert out is not None and out.status == "done"
    retry = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-9",
        now=T0 + timedelta(seconds=1))
    assert retry["enqueued"] is False
    assert retry["reason"] == "duplicate_idempotency_key"
    assert retry["job_id"] == scheduled["job_id"]
    assert len(cp.tables["connector_sync_jobs"]) == 1


def test_idempotency_key_backfill_trigger_and_expired_lease_health() -> None:
    cp = _cp()
    worker = ConnectorSyncWorker(
        cp, sdk=_RecordingSDK(), worker_id="w1",
        adapters={"synthetic_feed": _StaticAdapter(
            items=(), cursor={"page": 1})},
        clock=lambda: T0,
    )
    first = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-1", now=T0)
    assert first["enqueued"] is True
    dup = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-1", now=T0)
    assert dup["enqueued"] is False
    assert dup["reason"] == "duplicate_idempotency_key"
    assert dup["job_id"] == first["job_id"]

    out = worker.run_one(T0)
    assert out is not None and out.status == "done"
    # The delivery identity is still deduped after completion.
    replay = worker.enqueue(
        ORG_A, CONN_A, trigger="webhook", idempotency_key="delivery-1",
        now=T0 + timedelta(seconds=1))
    assert replay["reason"] == "duplicate_idempotency_key"

    backfill = worker.enqueue(
        ORG_A, CONN_A, trigger="backfill", idempotency_key="backfill-1",
        now=T0 + timedelta(seconds=2))
    assert backfill["enqueued"] is True

    # Expired-lease health visibility.
    claimed = sc.connector_sync_job_claim(
        cp, worker_id="crashed", lease_seconds=60,
        now=(T0 + timedelta(seconds=2)).isoformat())
    assert claimed["claimed"] is True
    health = worker.health(org_id=ORG_A, now=T0 + timedelta(seconds=63))
    assert health["totals"]["expired_leases"] == 1
    assert health["by_org"][0]["expired_leases"] == 1


# ── 11. real PGlite SQL end-to-end ──────────────────────────────────────────

_PGLITE_DRIVER = r"""
import { PGlite } from '@electric-sql/pglite';
import { pg_trgm } from '@electric-sql/pglite/contrib/pg_trgm';
import { readFileSync, readdirSync } from 'node:fs';
import { createInterface } from 'node:readline';

const db = new PGlite({ extensions: { pg_trgm } });
await db.exec(readFileSync('bootstrap.sql', 'utf8'));
function stripSqlComments(sql) {
  let out = '';
  let i = 0;
  while (i < sql.length) {
    const ch = sql[i];
    if (ch === "'") {
      out += ch;
      i += 1;
      while (i < sql.length) {
        out += sql[i];
        if (sql[i] === "'") {
          if (sql[i + 1] === "'") { out += sql[i + 1]; i += 2; continue; }
          i += 1;
          break;
        }
        i += 1;
      }
      continue;
    }
    if (ch === '-' && sql[i + 1] === '-') {
      while (i < sql.length && sql[i] !== '\n') i += 1;
      continue;
    }
    if (ch === '/' && sql[i + 1] === '*') {
      i += 2;
      while (i < sql.length && !(sql[i] === '*' && sql[i + 1] === '/')) i += 1;
      i += 2;
      out += '\n';
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}
const migDir = process.env.MIG_DIR;
const versionOf = (f) => (f.match(/^([0-9]+)_/) || [, f])[1];
const files = readdirSync(migDir)
  .filter((f) => f.endsWith('.sql'))
  .sort((a, b) => (versionOf(a) < versionOf(b) ? -1 : versionOf(a) > versionOf(b) ? 1 : 0));
for (const f of files) {
  const sql = readFileSync(`${migDir}/${f}`, 'utf8');
  const executable = stripSqlComments(sql);
  if (/CREATE\s+EXTENSION\s+(?:IF\s+NOT\s+EXISTS\s+)?["']?vector\b/i.test(executable)) continue;
  if (f === '20260813000002_metering_nodes_written.sql') {
    await db.exec('DROP FUNCTION IF EXISTS public.metering_increment(text, text, integer);');
  }
  try {
    await db.exec(sql);
  } catch (err) {
    throw new Error(`migration ${f} failed: ${err && err.message || err}`);
  }
}
process.stdout.write(JSON.stringify({ ready: true }) + '\n');
const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  if (!line.trim()) continue;
  const req = JSON.parse(line);
  try {
    if (req.op === 'exec') {
      await db.exec(req.sql);
      process.stdout.write(JSON.stringify({ ok: true }) + '\n');
    } else if (req.op === 'query') {
      const res = await db.query(req.sql, req.params || []);
      process.stdout.write(JSON.stringify({
        ok: true,
        fields: res.fields || [],
        rows: res.rows || [],
        affectedRows: res.affectedRows ?? 0,
      }, (k, v) => (typeof v === 'bigint' ? Number(v) : v)) + '\n');
    } else if (req.op === 'close') {
      await db.close();
      process.stdout.write(JSON.stringify({ ok: true }) + '\n');
      process.exit(0);
    }
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(err && err.message || err) }) + '\n');
  }
}
"""


class _PGliteConn:
    def __init__(self) -> None:
        env = dict(os.environ)
        env["MIG_DIR"] = str(REPO_ROOT / "supabase" / "migrations")
        self._proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", _PGLITE_DRIVER],
            cwd=str(REPO_ROOT / "supabase" / "tests" / "pglite"),
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline()
        if not ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"PGlite helper failed to boot: {err}")
        if not json.loads(ready_line).get("ready"):
            raise RuntimeError(f"PGlite helper not ready: {ready_line}")

    def rpc(self, op: str, payload: dict) -> dict:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps({"op": op, **payload}) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"PGlite EOF on {op}: {err}")
        res = json.loads(line)
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or f"PGlite error on {op}")
        return res

    def exec_raw(self, sql: str) -> None:
        self.rpc("exec", {"sql": sql})

    def query(self, sql: str, params: list | None = None) -> list[dict]:
        # Translate DB-API %s placeholders to Postgres $1..$n (the PGlite
        # protocol binds positional params; no driver wrapper is in play).
        out: list[str] = []
        idx = 0
        n = 1
        while idx < len(sql):
            if sql[idx:idx + 2] == "%s":
                out.append(f"${n}")
                n += 1
                idx += 2
                continue
            out.append(sql[idx])
            idx += 1
        return self.rpc("query", {"sql": "".join(out), "params": params or []})["rows"]

    def close(self) -> None:
        if self._proc.poll() is None:
            try:
                self.rpc("close", {})
            except Exception:
                self._proc.kill()
            self._proc.wait(timeout=5)


_RPC_CASTS = {
    "p_connector_id": "uuid",
    "p_job_id": "uuid",
    "p_lock_token": "uuid",
    "p_new_cursor": "jsonb",
    "p_result": "jsonb",
    "p_points": "jsonb",
    "p_max_attempts": "integer",
    "p_lease_seconds": "integer",
    "p_max_tenant_running": "integer",
    "p_retry_delay_seconds": "double precision",
    "p_retryable": "boolean",
    "p_source_types": "text[]",
    "p_at": "timestamptz",
}


class _PGliteCP:
    """Minimal control-plane double over real PGlite SQL RPCs + SELECTs."""

    def __init__(self, pg: _PGliteConn) -> None:
        self.pg = pg

    def rpc_value(self, fn: str, body: dict | None = None):
        body = dict(body or {})
        parts: list[str] = []
        params: list = []
        for idx, (key, value) in enumerate(body.items(), start=1):
            cast = _RPC_CASTS.get(key, "text")
            parts.append(f"{key} => ${idx}::{cast}")
            if cast == "text[]":
                if value is None:
                    params.append(None)
                else:
                    elems = [
                        '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'
                        for v in value
                    ]
                    params.append("{" + ",".join(elems) + "}")
            elif isinstance(value, (dict, list)):
                params.append(json.dumps(value))
            elif value is None:
                params.append(None)
            elif cast in ("integer", "double precision", "boolean"):
                params.append(value)
            else:
                params.append(str(value))
        sql = f"SELECT to_jsonb(public.{fn}({', '.join(parts)})) AS res"
        rows = self.pg.query(sql, params)
        res = rows[0]["res"]
        return json.loads(res) if isinstance(res, str) else res

    def query_with_total(self, table, *, select=None, filters=None,
                         method="GET", json_body=None, order=None,
                         limit=None, **kwargs):
        if method != "GET":
            raise AssertionError(f"PGliteCP only models GET, got {method}")
        cols = ", ".join(select) if select else "*"
        where: list[str] = []
        params: list = []
        for col, op, value in filters or []:
            sql_op = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=",
                      "lt": "<", "lte": "<="}.get(op)
            if op == "is":
                if value is None:
                    where.append(f"{col} IS NULL")
                else:
                    where.append(f"{col} IS NOT NULL")
                continue
            if sql_op is None:
                raise AssertionError(f"unsupported filter op {op!r}")
            cast = "::uuid" if col in ("id", "connector_id", "job_id") else ""
            params.append(value)
            where.append(f"{col} {sql_op} %s{cast}")
        sql = f"SELECT {cols} FROM public.{table}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if order:
            parts = []
            for part in str(order).split(","):
                piece = part.strip()
                if "." in piece:
                    col, direction = piece.rsplit(".", 1)
                    if direction.lower() in ("asc", "desc"):
                        piece = f"{col} {direction.upper()}"
                parts.append(piece)
            sql += " ORDER BY " + ", ".join(parts)
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        rows = self.pg.query(sql, params)
        return rows, len(rows)

    def query(self, table, **kwargs):
        rows, _ = self.query_with_total(table, **kwargs)
        return rows


def test_pglite_worker_end_to_end_state_cursor_and_draft_admission(sdk_factory) -> None:
    pglite_pkg = (REPO_ROOT / "supabase" / "tests" / "pglite" / "node_modules"
                  / "@electric-sql" / "pglite")
    if not pglite_pkg.exists():
        pytest.skip("pglite node_modules not installed; SQL suite runs in schema-drill")

    pg = _PGliteConn()
    try:
        org_id = "org-pg-2639"
        conn_id = "66666666-0000-0000-0000-000000000001"
        graph_id = "graph-pg-2639"
        pg.exec_raw(
            f"INSERT INTO public.organizations (id, name, graph_name) "
            f"VALUES ('{org_id}', '{org_id}', 'org_{org_id}');\n"
            f"INSERT INTO public.graphs (id, org_id, name, namespace) "
            f"VALUES ('{graph_id}', '{org_id}', '{graph_id}', "
            f"'org_{org_id}_{graph_id}');\n"
            f"INSERT INTO public.connectors "
            f"(id, org_id, source_type, config, graph_id, config_generation, "
            f" logical_source_key) VALUES "
            f"('{conn_id}', '{org_id}', 'synthetic_feed', '{{}}'::jsonb, "
            f"'{graph_id}', 1, 'synthetic_feed:acct');"
        )
        cp = _PGliteCP(pg)
        sdk = sdk_factory()
        adapter = _StaticAdapter(
            items=[
                ConnectorSyncItem(
                    external_coordinate="acct:item:1",
                    content="Acme Corp signed an annual contract",
                    kind="statement",
                    source_url="https://crm.example.test/acct/item/1",
                    source_kind="document",
                ),
                ConnectorSyncItem(
                    external_coordinate="acct:item:2",
                    content="Acme Corp expanded to 40 seats",
                    kind="statement",
                    source_url="https://crm.example.test/acct/item/2",
                    source_kind="document",
                ),
            ],
            cursor={"page": 1, "last": "acct:item:2"},
        )
        worker = ConnectorSyncWorker(
            cp, sdk=sdk, worker_id="pg-worker",
            adapters={"synthetic_feed": adapter}, clock=lambda: T0,
        )

        enq = worker.enqueue(org_id, conn_id, trigger="manual", now=T0)
        assert enq["enqueued"] is True
        job_id = enq["job_id"]
        before = pg.query(
            "SELECT status, attempt FROM public.connector_sync_jobs WHERE job_id = %s::uuid",
            [job_id])[0]
        assert before["status"] == "queued" and before["attempt"] == 0

        outcome = worker.run_one(T0)
        assert outcome is not None and outcome.status == "done"
        assert outcome.items_admitted == 2
        assert outcome.cursor_advanced is True

        job_after = pg.query(
            "SELECT status, attempt, result, finished_at, locked_until "
            "FROM public.connector_sync_jobs WHERE job_id = %s::uuid",
            [job_id])[0]
        assert job_after["status"] == "done"
        assert job_after["attempt"] == 1
        assert job_after["result"]["items_admitted"] == 2
        assert job_after["finished_at"] is not None
        assert job_after["locked_until"] is None

        conn_after = pg.query(
            "SELECT sync_cursor, sync_status, last_sync_at, last_error "
            "FROM public.connectors WHERE id = %s::uuid",
            [conn_id])[0]
        assert conn_after["sync_cursor"] == {"page": 1, "last": "acct:item:2"}
        assert conn_after["sync_status"] == "idle"
        assert conn_after["last_sync_at"] is not None
        assert conn_after["last_error"] is None

        health = worker.health(now=T0)
        assert health["totals"]["done"] == 1
        assert health["by_org"][0]["org_id"] == org_id

        # Extracted items landed in the graph with provenance + draft status.
        g = sdk._get_proj().g
        point_rows = g.ro_query(
            "MATCH (p:Point) WHERE p.externalCoordinate IN $coords "
            "RETURN p.content, p.status, p.externalCoordinate, p.connectorId, "
            "       p.sourceUrl",
            params={"coords": ["acct:item:1", "acct:item:2"]},
        ).result_set
        assert len(point_rows) == 2
        for content, status, coord, cid, src_url in point_rows:
            del content
            assert status == "draft"
            assert cid == conn_id
            assert coord in ("acct:item:1", "acct:item:2")
            assert src_url.startswith("connector://")
        assert {r[0] for r in point_rows} == {
            "Acme Corp signed an annual contract",
            "Acme Corp expanded to 40 seats",
        }
        source_rows = g.ro_query(
            "MATCH (s:Source) WHERE s.url STARTS WITH 'connector://' "
            "RETURN s.url, s.sourceKind"
        ).result_set
        assert len(source_rows) == 2
        assert all(row[1] == "document" for row in source_rows)

        # Cleanup SQL fixtures.
        pg.exec_raw(
            f"DELETE FROM public.connector_sync_jobs WHERE org_id = '{org_id}';\n"
            f"DELETE FROM public.connectors WHERE org_id = '{org_id}';\n"
            f"DELETE FROM public.organizations WHERE id = '{org_id}';"
        )
    finally:
        pg.close()
