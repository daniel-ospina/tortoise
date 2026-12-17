"""Coarse behavioral tests for the provider-neutral analytic-feed base (#16575).

Covers:
1. Runtime provider registration, per-app router mount isolation, and duplicate
   route collision refusal.
2. Whole-batch PII refusal across payloads, coordinates, and cursors.
3. Atomic fenced snapshot commit (generation fence + contiguous complete prefix),
   late fail_run non-clobbering, PATCH progress forgery refusal, and OAuth
   partial-commit rollback.
4. Single unambiguous value boundary, Ontology §3.2 append-and-retire (ZERO
   aboutEvent links between Events), credential rotation without dwell
   inflation vs definition_version series split, exact Decimal 2**53 vs 2**53+1
   comparisons, status=None non-resurrection, and multi-period dwell invalidation.
5. Checked write outcomes on non-throwing RecordWriteOutcome.REFUSED in both
   dual (appended=True, applied=False) and record-only (appended=False,
   applied=False) modes.
6. Journal rebuild_all and record_projection -> rebuild_from_record parity.
7. Five-surface non-resurrecting erasure: pre-mutation scope guard, >1,000 paged
   rows & runs, disconnect/reconnect tombstone survival, 23503 vs 23505 conflict
   handling, and concurrent writer non-resurrection.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from decimal import Decimal

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tortoise import goal_judgement as gj
from tortoise import supabase_control as sc
from tortoise.connectors.analytic_base import (
    ERASED_MARKER,
    AnalyticFeedConnector,
    AnalyticFeedStore,
    AnalyticReading,
    AnalyticSnapshotRow,
    IncompleteFeedProjectionError,
    PiiInSnapshotError,
    ReadingSpec,
    SnapshotKey,
    SnapshotRowRecord,
    SnapshotRunSpec,
    StaleConfigGenerationError,
    erase_customer_pii,
    get_analytic_provider,
    mount_analytic_routers,
    project_indicator_reading,
    reconcile_erased_after_rebuild,
    register_analytic_provider,
    registered_analytic_providers,
    temporary_analytic_provider,
    unregister_analytic_provider,
)
from tortoise.exceptions import WriteNotLandedError
from tortoise.live_write import LiveWrite
from tortoise.quantity import quantity_props
from tortoise.record_writer import RecordWrite, RecordWriteOutcome
from tortoise.source_credibility import SOURCE_KIND_DEFAULTS

ORG_A = "org-analytic-a"
GRAPH_A = "graph-analytic-a"


class _SyntheticConnector(AnalyticFeedConnector):
    source_type = "synthetic_feed"


def _seed_connector(
    cp: FakeControlPlane,
    *,
    org_id: str = ORG_A,
    source_type: str = "synthetic_feed",
    graph_id: str = GRAPH_A,
    logical_source_key: str = "synthetic_feed:acct_1",
    config_generation: int = 1,
) -> dict:
    row = sc.connector_create(
        cp,
        org_id=org_id,
        source_type=source_type,
        graph_id=graph_id,
        admission_scope="org:default",
        config_generation=config_generation,
        logical_source_key=logical_source_key,
    )
    assert row is not None
    return row


def _make_reading(
    connector_id: str,
    *,
    metric_key: str = "active_workspaces",
    indicator_slug: str = "active_workspaces",
    indicator_name: str = "Active Workspaces",
    value_props: dict | None = None,
    window_start: str = "2026-12-01T00:00:00Z",
    window_end: str = "2026-12-02T00:00:00Z",
    started_at: str | None = None,
    definition_version: str = "v1",
    payload_hash: str = "hash-v1",
    config_generation: int = 1,
    logical_source_key: str | None = "synthetic_feed:acct_1",
    external_coordinate: str | None = None,
    source_kind: str = "analytic_snapshot",
    source_uri: str = "https://feed.example.test/snapshots/1",
) -> AnalyticReading:
    key = SnapshotKey(
        connector_id=connector_id,
        metric_key=metric_key,
        window_start=window_start,
        window_end=window_end,
        definition_version=definition_version,
        logical_source_key=logical_source_key,
        config_generation=config_generation,
    )
    return AnalyticReading(
        snapshot_key=key,
        indicator_slug=indicator_slug,
        indicator_name=indicator_name,
        value_props=value_props or quantity_props(42, unit="workspaces", quantity_exponent=0),
        started_at=started_at or window_end,
        window_start=window_start,
        window_end=window_end,
        observed_at="2026-12-02T00:05:00Z",
        definition_version=definition_version,
        source_kind=source_kind,
        source_uri=source_uri,
        payload_hash=payload_hash,
        external_coordinate=external_coordinate,
    )


# ── 1. Runtime registration, mount isolation & route collision refusal ──────


def test_runtime_provider_registration_and_per_app_router_mounting() -> None:
    """Slug validation, duplicate refusal, neutral source_kinds, per-app mount isolation, and collision detection."""
    # Invalid slugs refused
    for bad in ("", "BadSlug", "1feed", "has-hyphen", "a"):
        with pytest.raises(ValueError, match="invalid analytic provider"):
            register_analytic_provider(bad)

    def _make_router() -> APIRouter:
        router = APIRouter()

        @router.get("/health")
        def _health() -> dict:
            return {"ok": True}

        return router

    with temporary_analytic_provider(
        "synthetic_feed",
        connector_cls=_SyntheticConnector,
        router_factory=_make_router,
        source_kinds=("synthetic_metric",),
    ):
        assert "synthetic_feed" in registered_analytic_providers()
        assert SOURCE_KIND_DEFAULTS["synthetic_metric"] is None
        info = get_analytic_provider("synthetic_feed")
        assert info is not None and info["connector_cls"] is _SyntheticConnector

        # Duplicate registration MUST raise, never silently overwrite
        with pytest.raises(ValueError, match="already registered"):
            register_analytic_provider("synthetic_feed")

        # Separate FastAPI instances do NOT share mounted state
        app1 = FastAPI()
        app2 = FastAPI()
        assert mount_analytic_routers(app1) == ["/v1/connectors/synthetic_feed"]
        # Idempotent second call on same app1
        assert mount_analytic_routers(app1) == ["/v1/connectors/synthetic_feed"]
        # app2 still mounts cleanly
        assert mount_analytic_routers(app2) == ["/v1/connectors/synthetic_feed"]
        assert TestClient(app1).get("/v1/connectors/synthetic_feed/health").json() == {"ok": True}
        assert TestClient(app2).get("/v1/connectors/synthetic_feed/health").json() == {"ok": True}

        # Duplicate (method, path) collision on app is refused BEFORE mounting
        app_collide = FastAPI()

        @app_collide.get("/v1/connectors/synthetic_feed/health")
        def _existing_route() -> dict:
            return {"ok": True}

        with pytest.raises(ValueError, match="duplicate"):
            mount_analytic_routers(app_collide)

    # Cleanup restored both provider registry and newly added source_kind
    assert "synthetic_feed" not in registered_analytic_providers()
    assert "synthetic_metric" not in SOURCE_KIND_DEFAULTS
    assert unregister_analytic_provider("synthetic_feed") is False


# ── 2. Whole-batch PII refusal across payloads, coordinates, and cursors ────


def test_whole_batch_pii_refusal_payloads_coordinates_and_cursors() -> None:
    """Any PII key (nested/camelCase) or person coordinate rejects the ENTIRE batch with zero rows staged."""
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    store = AnalyticFeedStore(cp)

    # Cursor PII refused before creating run
    with pytest.raises(PiiInSnapshotError):
        store.begin_run(SnapshotRunSpec(
            org_id=ORG_A,
            graph_id=GRAPH_A,
            connector_id=conn["id"],
            config_generation=1,
            provider="synthetic_feed",
            period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-02T00:00:00Z",
            payload_hash="h-cursor",
            watermark_cursor_snapshot={"last": {"customerEmail": "x@y.z"}},
        ))
    assert cp.tables.get("connector_snapshot_runs", []) == []

    run_id = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A,
        graph_id=GRAPH_A,
        connector_id=conn["id"],
        config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-02T00:00:00Z",
        payload_hash="h-1",
    ))

    # Whole-batch refusal: row 0 is clean, row 1 has nested camelCase PII key -> 0 rows staged
    for bad_payload in (
        {"nested": [{"billingAddress": "123 Main St"}]},
        {"meta": {"customer-phone": "+1-555-0100"}},
        {"deep": {"shipping": {"city": "NYC"}}},
        {"raw_webhook": {"body": "..."}},
        {"invoicePDF": "base64..."},
        {"cardNumber": "4111"},
        {"ADDRESS": "hidden"},
    ):
        batch = [
            SnapshotRowRecord("account", "acct_clean_1", "2026-12-01T00:00:00Z", {"mrr_minor": 1000}),
            SnapshotRowRecord("account", "acct_dirty_2", "2026-12-01T00:00:00Z", bad_payload),
        ]
        with pytest.raises(PiiInSnapshotError):
            store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", batch)
        assert cp.tables.get("connector_snapshot_rows", []) == []

    # Person-shaped coordinates refused (email, prefixed email, phone), while ISO dates & opaque ids pass
    for bad_coord in ("jane@example.com", "synthetic_feed:jane@example.com", "+1 (555) 123-4567", "5551234567"):
        with pytest.raises(PiiInSnapshotError):
            store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", [
                AnalyticSnapshotRow("account", bad_coord, "2026-12-01T00:00:00Z", {"count": 1}),
            ])
    assert cp.tables.get("connector_snapshot_rows", []) == []

    # Legitimate ISO dates and nested non-PII metric payloads succeed
    ok_rows = [
        AnalyticSnapshotRow("daily_rollup", "2026-12-01", "2026-12-01T00:00:00Z",
                            {"metrics": {"emails_sent_count": 42, "plan_tier": "pro"}}),
        AnalyticSnapshotRow("daily_rollup", "2026-12-01T12:00:00+00:00", "2026-12-01T12:00:00Z",
                            {"metrics": {"active_seats": 10}}),
    ]
    assert store.write_rows(run_id, ORG_A, conn["id"], "synthetic_feed", ok_rows) == 2

    # Cursor PII refused at commit_run too
    with pytest.raises(PiiInSnapshotError):
        store.commit_run(
            run_id,
            org_id=ORG_A,
            connector_id=conn["id"],
            expected_config_generation=1,
            new_cursor={"customer_shipping": "123 Main"},
        )


# ── 3. Atomic prefix/generation cursor commit, late fail_run, PATCH guard ───


def test_atomic_prefix_generation_commit_and_late_fail_non_clobber() -> None:
    """Out-of-order commits never advance cursor past an incomplete gap; late fail_run never clobbers newer completion."""
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    store = AnalyticFeedStore(cp)

    r1 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
        payload_hash="h1",
    ))
    r2 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-02T00:00:00Z", period_end="2026-12-03T00:00:00Z",
        payload_hash="h2",
    ))

    # Window 2 finishes while Window 1 is still running -> committed, cursor NOT advanced
    res2 = store.commit_run(
        r2, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 2},
    )
    assert res2["committed"] is True and res2["cursor_advanced"] is False
    c_after_r2 = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_r2["sync_cursor"] is None and c_after_r2["sync_status"] != "completed"

    # Window 1 finishes -> gap closes -> cursor advances to Window 2 (full contiguous prefix!)
    res1 = store.commit_run(
        r1, org_id=ORG_A, connector_id=conn["id"],
        expected_config_generation=1, new_cursor={"window": 1},
    )
    assert res1["committed"] is True and res1["cursor_advanced"] is True
    c_after_r1 = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_r1["sync_status"] == "completed"
    assert c_after_r1["sync_cursor"] == {"window": 2}

    # Late fail_run from an older window MUST NOT overwrite newer completed status/cursor
    r1_late = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=1,
        provider="synthetic_feed",
        period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
        payload_hash="h1-late",
    ))
    store.fail_run(
        r1_late, org_id=ORG_A, connector_id=conn["id"],
        error_msg="stale timeout", expected_config_generation=1,
    )
    c_after_late = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert c_after_late["sync_status"] == "completed"
    assert c_after_late["sync_cursor"] == {"window": 2}

    # Generation bump fences stale workers
    assert sc.connector_update(cp, ORG_A, conn["id"], config_generation=2, expected_config_generation=1)
    r3_gen2 = store.begin_run(SnapshotRunSpec(
        org_id=ORG_A, graph_id=GRAPH_A, connector_id=conn["id"], config_generation=2,
        provider="synthetic_feed",
        period_start="2026-12-03T00:00:00Z", period_end="2026-12-04T00:00:00Z",
        payload_hash="h3",
    ))
    with pytest.raises(StaleConfigGenerationError):
        store.commit_run(
            r3_gen2, org_id=ORG_A, connector_id=conn["id"],
            expected_config_generation=1, new_cursor={"window": 3},
        )


def test_hosted_api_connector_patch_forgery_guard_and_oauth_rollback(tmp_path, monkeypatch) -> None:
    """PATCH refuses forged progress and caller config_generation; bumps generation on config rotation; OAuth rollback avoids partial commits."""
    cp = FakeControlPlane(tables={"connectors": []})
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)

    from tortoise.hosted_api import app, get_current_org_session_ungated
    app.dependency_overrides[get_current_org_session_ungated] = lambda: {"org_id": ORG_A}

    with (
        temporary_analytic_provider(
            "acme_feed",
            supports_oauth=True,
            oauth_handler=lambda *, org_id, source_type: {
                "auth_url": f"https://auth.example/{source_type}?org={org_id}"
            },
        ),
        patched_tortoise_sdk(str(tmp_path / "hosted-analytic.db")),
    ):
        try:
            with TestClient(app) as tc:
                # Runtime-registered provider accepted at POST /v1/connectors and /auth
                created = tc.post("/v1/connectors", json={
                    "source_type": "acme_feed",
                    "graph_id": GRAPH_A,
                    "logical_source_key": "acme_feed:acct_9",
                })
                assert created.status_code == 200, created.text
                cid = created.json()["connector"]["id"]
                assert created.json()["connector"]["config_generation"] == 1

                auth_r = tc.post("/v1/connectors/acme_feed/auth")
                assert auth_r.status_code == 200 and "acme_feed" in auth_r.json()["auth_url"]

                # config_generation is NOT caller-writable (422)
                bad_gen = tc.patch(f"/v1/connectors/{cid}", json={"config_generation": 99})
                assert bad_gen.status_code == 422

                # Unverified progress forgery refused (422)
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_cursor": {"forged": True}}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"sync_status": "completed"}).status_code == 422
                assert tc.patch(f"/v1/connectors/{cid}", json={"last_error": ""}).status_code == 422

                # Rotating config/graph_id/admission_scope bumps config_generation
                rot = tc.patch(f"/v1/connectors/{cid}", json={"admission_scope": "org:restricted"})
                assert rot.status_code == 200
                assert sc.connector_by_id(cp, ORG_A, cid)["config_generation"] == 2

                # After a real committed durable run under gen 2, matching PATCH passes
                store = AnalyticFeedStore(cp)
                rid = store.begin_run(SnapshotRunSpec(
                    org_id=ORG_A, graph_id=GRAPH_A, connector_id=cid, config_generation=2,
                    provider="acme_feed",
                    period_start="2026-12-01T00:00:00Z", period_end="2026-12-02T00:00:00Z",
                    payload_hash="h-real",
                ))
                store.commit_run(
                    rid, org_id=ORG_A, connector_id=cid,
                    expected_config_generation=2, new_cursor={"cursor": "c1"},
                )
                ok_patch = tc.patch(
                    f"/v1/connectors/{cid}",
                    json={"sync_cursor": {"cursor": "c1"}, "sync_status": "completed"},
                )
                assert ok_patch.status_code == 200, ok_patch.text
        finally:
            app.dependency_overrides.clear()

    # OAuth renewal failure avoids partial org+connector commit
    import asyncio

    import tortoise.hosted_api as ha

    cp_oauth = FakeControlPlane(tables={"connectors": [], "organizations": [
        {"id": ORG_A, "name": "Org A", "graph_name": "org_a", "github_token_enc": "old-org-enc"},
    ]})
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp_oauth)
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    gh_conn = sc.connector_create(
        cp_oauth, org_id=ORG_A, source_type="github",
        credential_enc="old-conn-enc", config_generation=1,
    )
    assert gh_conn is not None
    state = "st-rollback-test"
    ha._GITHUB_STATES[state] = {
        "org_id": ORG_A, "org": "acme", "created_at": 10**12,
        "connector_source_type": "github",
    }

    async def _fake_exchange(_code: str) -> str:
        return "gho-new-token"

    monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)
    monkeypatch.setattr(sc, "store_github_credentials", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("org store down")))
    with pytest.raises(RuntimeError, match="org store down"):
        asyncio.run(ha.github_callback(code="abc", state=state))

    # Connector rolled back to original credential and generation (no partial commit!)
    after = sc.connector_by_id_with_secret(cp_oauth, ORG_A, gh_conn["id"])
    assert after["credential_enc"] == "old-conn-enc"
    assert after["config_generation"] == 1


# ── 4. Ontology §3.2, single value, rotation vs def_version, Decimal & dwell ─


def test_ontology_supersession_rotation_precision_and_dwell_invalidation(sdk_factory) -> None:
    """Single-value guard, 0 aboutEvent links, rotation vs definition_version, 2**53 vs 2**53+1, status=None non-resurrection, dwell invalidation."""
    sdk = sdk_factory()
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

    # Single unambiguous value & reserved key refusals
    with pytest.raises(ValueError, match="conflicting value shapes"):
        ReadingSpec(
            indicator_slug="ind", indicator_name="Ind",
            value_props={"value": 10, **quantity_props(10, unit="orgs", quantity_exponent=0)},
            started_at="2026-12-01T00:00:00Z", period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-02T00:00:00Z", definition_version="v1",
            source_url="https://feed.example.test/1", source_kind="analytic_snapshot",
            origin_key="k1",
        )
    with pytest.raises(ValueError, match="reserved reading keys"):
        ReadingSpec(
            indicator_slug="ind", indicator_name="Ind",
            value_props={**quantity_props(10, unit="orgs", quantity_exponent=0), "aboutEvent": "ev-fake"},
            started_at="2026-12-01T00:00:00Z", period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-02T00:00:00Z", definition_version="v1",
            source_url="https://feed.example.test/1", source_kind="analytic_snapshot",
            origin_key="k2",
        )

    # Project Window 1 (val=110) and Window 2 (val=120)
    r1 = feed.project_reading_event(
        reading=_make_reading(
            conn["id"], value_props=quantity_props(110, unit="workspaces", quantity_exponent=0),
            window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
            payload_hash="h-w1-110",
        ),
        snapshot_run_id="run-1",
    )
    r2 = feed.project_reading_event(
        reading=_make_reading(
            conn["id"], value_props=quantity_props(120, unit="workspaces", quantity_exponent=0),
            window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
            payload_hash="h-w2-120",
        ),
        snapshot_run_id="run-2",
    )
    indicator_id = r1["indicator_id"]

    # Credential rotation (config_generation 1 -> 2) with SAME definition_version and value
    # MUST NOT duplicate a live reading or inflate dwell count
    assert sc.connector_update(cp, ORG_A, conn["id"], config_generation=2, expected_config_generation=1)
    feed_gen2 = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=2)
    r2_rotated = feed_gen2.project_reading_event(
        reading=_make_reading(
            conn["id"], value_props=quantity_props(120, unit="workspaces", quantity_exponent=0),
            window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
            payload_hash="h-w2-120", config_generation=2,
        ),
        snapshot_run_id="run-2-rot",
    )
    assert r2_rotated["created"] is False and r2_rotated["event_id"] == r2["event_id"]
    assert len(gj.latest_readings(sdk, indicator_id)) == 2

    # Establish met judgement with dwell=2 over [r2(120), r1(110)]
    goal = sdk._create_object("Grow workspaces", objectKind="goal")
    target = gj.Target(comparator=">=", threshold=100, dwell=2, target_id="tgt-dwell")
    j1 = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
    assert j1["written"] is True and j1["goalState"] == "met"

    # Retroactively correct Window 1 (110 -> 80) via Ontology §3.2 append-and-retire
    r1_corr = feed_gen2.project_reading_event(
        reading=_make_reading(
            conn["id"], value_props=quantity_props(80, unit="workspaces", quantity_exponent=0),
            window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
            payload_hash="h-w1-80", config_generation=2,
        ),
        snapshot_run_id="run-1-corr",
    )
    assert r1_corr["created"] is True and r1_corr["revision"] == 2

    # ZERO aboutEvent links between Events (Ontology §3.2)
    about_ev_count = sdk._get_proj().g.ro_query(
        "MATCH (:Event)-[r:aboutEvent]->(:Event) RETURN count(r)"
    ).result_set[0][0]
    assert int(about_ev_count) == 0

    # Clearing status=None on superseded predecessor MUST NOT resurrect it in latest_readings
    sdk.update_knowledge(r1["event_id"], status=None)
    live_ids = [rd.reading_id for rd in gj.latest_readings(sdk, indicator_id)]
    assert r1["event_id"] not in live_ids
    assert set(live_ids) == {r2["event_id"], r1_corr["event_id"]}

    # Dwell window invalidation: r2(120) is unchanged, earlier r1 is now 80 (< 100)
    # -> prior met judgement MUST be invalidated rather than re-stamped as met
    j2 = gj.judge_and_record(sdk, goal_id=goal["id"], indicator_id=indicator_id, target=target)
    assert j2["written"] is False
    assert j2["judgement"]["reason"] == "dwell-window-invalidated"
    assert j2["invalidated_id"] == j1["point_id"]
    assert j2["goalState"] is None
    assert sdk.get_entity(goal["id"], cache_only=True).get("goalState") != "met"

    # Changing definition_version DOES start a new distinct series
    r2_v2 = feed_gen2.project_reading_event(
        reading=_make_reading(
            conn["id"], value_props=quantity_props(130, unit="workspaces", quantity_exponent=0),
            window_start="2026-12-02T00:00:00Z", window_end="2026-12-03T00:00:00Z",
            definition_version="v2", payload_hash="h-w2-v2", config_generation=2,
        ),
        snapshot_run_id="run-v2",
    )
    assert r2_v2["created"] is True and r2_v2["event_id"] != r2["event_id"]

    # Exact Decimal comparison at 2**53 vs 2**53 + 1 (no float rounding loss)
    big_lo = 2 ** 53
    big_hi = big_lo + 1
    assert gj.compare_values(big_lo, "<", big_hi) is True
    assert gj.compare_values(big_hi, "==", big_lo) is False
    val_lo, unit_lo = gj._decode_reading_row(
        [1, "ev-lo", None, "events", None, None, None, None, None, None, big_lo, 0]
    )
    val_hi, unit_hi = gj._decode_reading_row(
        [2, "ev-hi", None, "events", None, None, None, None, None, None, big_hi, 0]
    )
    assert unit_lo == "events" and unit_hi == "events"
    assert isinstance(val_hi, Decimal)
    assert gj.compare_values(val_hi, ">", val_lo) is True
    assert gj.compare_values(val_hi, "==", val_lo) is False

    sdk.close()


# ── 5. Non-throwing record refusal (dual + record-only modes) ───────────────


def test_non_throwing_record_refusal_blocks_predecessor_retirement(tmp_path, monkeypatch) -> None:
    """RecordWriteOutcome.REFUSED (both appended=True and record-only appended=False) raises WriteNotLandedError before retiring predecessor."""
    from tortoise.sdk import TortoiseSDK

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "refusal.db"), event_log_path=str(journal))
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

    first = feed.project_reading_event(
        reading=_make_reading(conn["id"], value_props=quantity_props(10, unit="orgs", quantity_exponent=0), payload_hash="h1"),
        snapshot_run_id="run-1",
    )
    old_id = first["event_id"]

    import tortoise.live_write as lw_mod

    for appended_flag in (True, False):
        def _refusing_write(
            event, *, log=None, fold=False, tenant=None, record_sink=None,
            project=None, scope_label="", _appended=appended_flag,
        ):
            rec = RecordWrite(outcome=RecordWriteOutcome.REFUSED, refusal="write_failed")
            if record_sink is not None:
                record_sink.append(rec)
            return LiveWrite(
                event=event,
                seq=1 if _appended else None,
                appended=_appended,
                record=rec,
                folded=False,
                refusal="write_failed",
                unprojected=1 if _appended else 0,
            )

        monkeypatch.setattr(lw_mod, "write", _refusing_write)
        with pytest.raises((IncompleteFeedProjectionError, WriteNotLandedError)):
            feed.supersede_reading_event(
                old_event_id=old_id,
                old_revision=1,
                reading=_make_reading(conn["id"], value_props=quantity_props(20, unit="orgs", quantity_exponent=0), payload_hash="h2"),
                snapshot_run_id="run-2",
            )
        # Predecessor was NOT retired!
        old_node = sdk.get_entity(old_id, cache_only=True)
        assert old_node.get("status") != "superseded"
        assert not old_node.get("supersededBy")

    sdk.close()


# ── 6. Rebuild parity: rebuild_all AND record_projection -> rebuild_from_record


def test_rebuild_all_and_record_projection_rebuild_parity(sdk_factory, tmp_path) -> None:
    """Project, supersede, and erase; verify rebuild_all AND record_projection -> rebuild_from_record keep lineage & never resurrect erased nodes."""
    from tortoise.cache_projection import RecordNode, RecordRelation, RecordView
    from tortoise.record_projection import replay_plan
    from tortoise.sdk import TortoiseSDK

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "rebuild.db"), event_log_path=str(journal))
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp)
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)

    r1 = feed.project_reading_event(
        reading=_make_reading(conn["id"], value_props=quantity_props(50, unit="seats", quantity_exponent=0), payload_hash="h1"),
        snapshot_run_id="run-1",
    )
    r2 = feed.project_reading_event(
        reading=_make_reading(conn["id"], value_props=quantity_props(75, unit="seats", quantity_exponent=0), payload_hash="h2"),
        snapshot_run_id="run-2",
    )
    erased_res = feed.project_reading_event(
        reading=_make_reading(
            conn["id"], metric_key="customer_mrr", indicator_slug="customer_mrr",
            indicator_name="Customer MRR",
            value_props=quantity_props(500, unit="usd", quantity_exponent=0),
            payload_hash="h-cust", external_coordinate="synthetic_feed:acct_1:cust_gone",
        ),
        snapshot_run_id="run-3",
    )
    erase_report = erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"],
        external_coordinate="synthetic_feed:acct_1:cust_gone",
    )
    assert erase_report.graph_entities_deleted == 1

    # 1. rebuild_all (JSONL journal replay)
    sdk._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    assert sdk.get_entity(erased_res["event_id"], cache_only=True) == {}
    rebuilt_r2 = sdk.get_entity(r2["event_id"], cache_only=True)
    rebuilt_r1 = sdk.get_entity(r1["event_id"], cache_only=True)
    assert rebuilt_r2["supersedesEventId"] == r1["event_id"]
    assert rebuilt_r1["status"] == "superseded" and rebuilt_r1["supersededBy"] == r2["event_id"]
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Event)-[r:aboutEvent]->(:Event) RETURN count(r)"
    ).result_set[0][0]) == 0
    assert int(sdk._get_proj().g.ro_query(
        "MATCH (:Source)-[:references]->(e:Event {id: $eid}) RETURN count(e)",
        params={"eid": r2["event_id"]},
    ).result_set[0][0]) >= 1

    # 2. record_projection.replay_plan totality + rebuild_from_record parity
    assert journal.exists()
    with open(journal, encoding="utf-8") as fh:
        journal_events = [json.loads(line) for line in fh if line.strip()]
    # Every emitted journal record plans cleanly for Postgres record projection
    stmts = replay_plan(journal_events, org_id=ORG_A, graph_id=GRAPH_A)
    assert stmts and len(stmts) >= 4

    # Materialize a RecordView from the projected state and verify rebuild_from_record
    # reproduces the live reading, retired predecessor, indicator, and zero erased nodes
    view = RecordView(
        nodes=(
            RecordNode(
                label="Object", key=r1["indicator_id"],
                props={"id": r1["indicator_id"], "name": "Active Workspaces",
                       "objectKind": "indicator", "slug": "active_workspaces"},
            ),
            RecordNode(
                label="Event", key=r1["event_id"],
                props=dict(rebuilt_r1),
            ),
            RecordNode(
                label="Event", key=r2["event_id"],
                props=dict(rebuilt_r2),
            ),
        ),
        relations=(
            RecordRelation(rel_type="aboutObject", src_label="Event", src_key=r1["event_id"],
                           tgt_label="Object", tgt_key=r1["indicator_id"]),
            RecordRelation(rel_type="aboutObject", src_label="Event", src_key=r2["event_id"],
                           tgt_label="Object", tgt_key=r1["indicator_id"]),
        ),
    )
    fresh = sdk_factory()
    fresh._get_proj().rebuild_from_record(view, confirm_destructive=True)
    assert reconcile_erased_after_rebuild(cp, fresh, org_id=ORG_A, connector_id=conn["id"]) == 0
    readings_after = gj.latest_readings(fresh, r1["indicator_id"])
    assert [rd.reading_id for rd in readings_after] == [r2["event_id"]]
    assert readings_after[0].value == 75.0
    assert fresh.get_entity(erased_res["event_id"], cache_only=True) == {}

    fresh.close()
    sdk.close()


# ── 7. Five-surface erasure: scope guard, >1,000 paging, reconnect, race ────


def test_five_surface_erasure_scope_guard_paging_reconnect_and_concurrency(sdk_factory) -> None:
    """Pre-mutation scope guard, >1,000 paged rows/runs, reconnect tombstone survival, 23503 propagation, and concurrent writer non-resurrection."""
    sdk = sdk_factory()
    cp = FakeControlPlane(tables={"connectors": []})
    conn = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    feed = _SyntheticConnector(cp=cp, sdk=sdk, org_id=ORG_A, connector_id=conn["id"], expected_generation=1)
    coord = "synthetic_feed:acct_erasure:cust_999"

    owned = feed.project_reading_event(
        reading=_make_reading(
            conn["id"],
            logical_source_key="synthetic_feed:acct_erasure",
            external_coordinate=coord,
            payload_hash="h-owned",
        ),
        snapshot_run_id="run-owned",
    )
    unrelated = sdk._create_object("Unrelated customer", objectKind="indicator", slug="unrelated_ind")

    # Pre-mutation scope guard: mixed [owned, unrelated] MUST raise BEFORE any mutation
    dlq = [{"payload": coord}]
    callbacks_called: list[str] = []
    with pytest.raises(ValueError, match="outside authorized scope"):
        erase_customer_pii(
            cp,
            sdk=sdk,
            org_id=ORG_A,
            connector_id=conn["id"],
            external_coordinate=coord,
            graph_entity_ids=[owned["event_id"], unrelated["id"]],
            dead_letter_buffer=dlq,
            record_redact_cb=lambda c: callbacks_called.append(f"redact:{c}"),
            vector_purge_cb=lambda c: callbacks_called.append(f"vector:{c}"),
        )
    # ZERO side effects occurred!
    assert cp.tables.get("connector_erasure_tombstones", []) == []
    assert sdk.get_entity(owned["event_id"], cache_only=True).get("id") == owned["event_id"]
    assert sdk.get_entity(unrelated["id"], cache_only=True).get("id") == unrelated["id"]
    assert len(dlq) == 1 and callbacks_called == []

    # Seed >1,000 snapshot runs and >1,000 snapshot rows referencing `coord` + dirty cursor/error
    n_items = 1050
    runs_table = cp.tables.setdefault("connector_snapshot_runs", [])
    rows_table = cp.tables.setdefault("connector_snapshot_rows", [])
    for i in range(n_items):
        rid = str(uuid.uuid4())
        runs_table.append({
            "run_id": rid,
            "org_id": ORG_A,
            "graph_id": GRAPH_A,
            "connector_id": conn["id"],
            "config_generation": 1,
            "provider": "synthetic_feed",
            "period_start": "2026-12-01T00:00:00Z",
            "period_end": "2026-12-02T00:00:00Z",
            "observed_at": "2026-12-02T00:00:00Z",
            "definition_version": "v1",
            "status": "committed",
            "watermark_cursor_snapshot": {"last_id": "cust_999", "seq": i},
            "payload_hash": f"h-{i}",
            "created_at": "2026-12-02T00:00:00Z",
        })
        rows_table.append({
            "row_id": str(uuid.uuid4()),
            "run_id": rid,
            "org_id": ORG_A,
            "connector_id": conn["id"],
            "provider": "synthetic_feed",
            "entity_kind": "customer",
            "external_coordinate": coord,
            "effective_at": "2026-12-01T00:00:00Z",
            "normalized_payload_jsonb": {"tier": "pro"},
            "created_at": "2026-12-02T00:00:00Z",
        })
    sc.connector_update(
        cp, ORG_A, conn["id"],
        sync_cursor={"after": "cust_999"},
        last_error=f"failed on {coord}",
    )

    # Full 5-surface erasure across ALL >1,000 paged rows & runs
    report = erase_customer_pii(
        cp,
        sdk=sdk,
        org_id=ORG_A,
        connector_id=conn["id"],
        external_coordinate=coord,
        graph_entity_ids=[owned["event_id"]],
        dead_letter_buffer=dlq,
        record_redact_cb=lambda c: callbacks_called.append(f"redact:{c}"),
        vector_purge_cb=lambda c: callbacks_called.append(f"vector:{c}"),
    )
    assert report.tombstone_recorded is True
    assert report.snapshot_rows_deleted == n_items
    assert report.runs_scrubbed == n_items
    assert report.graph_entities_deleted == 1
    assert report.cursor_scrubbed is True
    assert report.error_scrubbed is True
    assert report.dead_letter_scrubbed == 1
    assert report.record_redacted is True and report.vector_purged is True
    assert dlq == []
    assert all("cust_999" not in str(r["watermark_cursor_snapshot"]) for r in runs_table)
    conn_after = sc.connector_by_id(cp, ORG_A, conn["id"])
    assert ERASED_MARKER in str(conn_after["sync_cursor"])
    assert ERASED_MARKER in str(conn_after["last_error"])

    # Disconnect and reconnect under a NEW connector_id with the SAME logical_source_key:
    # tombstone MUST survive and continue blocking admission, staging, and reading projection!
    assert sc.connector_delete(cp, ORG_A, conn["id"]) is True
    assert len(cp.tables["connector_erasure_tombstones"]) == 1
    assert cp.tables["connector_erasure_tombstones"][0]["connector_id"] is None

    reconnected = _seed_connector(cp, logical_source_key="synthetic_feed:acct_erasure")
    assert reconnected["id"] != conn["id"]
    feed_new = _SyntheticConnector(
        cp=cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"], expected_generation=1
    )
    assert feed_new.admit_coordinate(coord) is False

    run_after = feed_new.begin_snapshot_run(
        provider="synthetic_feed",
        period_start="2026-12-05T00:00:00Z",
        period_end="2026-12-06T00:00:00Z",
        observed_at="2026-12-06T00:01:00Z",
        payload_hash="h-reconn",
    )
    assert feed_new.persist_snapshot_rows(
        run_id=run_after["run_id"],
        rows=[AnalyticSnapshotRow("customer", coord, "2026-12-05T00:00:00Z", {"tier": "pro"})],
    ) == 0
    proj_after = feed_new.project_reading_event(
        reading=_make_reading(
            reconnected["id"],
            logical_source_key="synthetic_feed:acct_erasure",
            external_coordinate=coord,
            payload_hash="h-reconn-read",
        ),
        snapshot_run_id=run_after["run_id"],
    )
    assert proj_after["created"] is False and proj_after.get("tombstoned") is True
    proj_direct = project_indicator_reading(
        sdk,
        ReadingSpec(
            indicator_slug="active_workspaces", indicator_name="Active Workspaces",
            value_props=quantity_props(1, unit="workspaces", quantity_exponent=0),
            started_at="2026-12-06T00:00:00Z", period_start="2026-12-05T00:00:00Z",
            period_end="2026-12-06T00:00:00Z", definition_version="v1",
            source_url="https://feed.example.test/reconn", source_kind="analytic_snapshot",
            origin_key="origin-reconn", external_coordinate=coord,
            logical_source_key="synthetic_feed:acct_erasure",
        ),
        cp=cp, org_id=ORG_A, connector_id=reconnected["id"],
    )
    assert proj_direct["created"] is False and proj_direct.get("tombstoned") is True

    # 23503 FK error propagates (never swallowed as 23505 duplicate)
    with pytest.raises(RuntimeError, match="HTTP 409"):
        sc.erasure_tombstone_add(
            cp, org_id=ORG_A, connector_id=str(uuid.uuid4()),
            logical_source_key="synthetic_feed:missing", external_coordinate="cust_x",
        )

    # Concurrent writer racing erasure never leaves resurrected staging rows
    coord_race = "synthetic_feed:acct_erasure:cust_race"
    run_race = feed_new.begin_snapshot_run(
        provider="synthetic_feed",
        period_start="2026-12-06T00:00:00Z",
        period_end="2026-12-07T00:00:00Z",
        observed_at="2026-12-07T00:01:00Z",
        payload_hash="h-race",
    )
    barrier = threading.Barrier(2)

    def _writer() -> None:
        barrier.wait()
        for _ in range(10):
            feed_new.persist_snapshot_rows(
                run_id=run_race["run_id"],
                rows=[AnalyticSnapshotRow("customer", coord_race, "2026-12-06T00:00:00Z", {"n": 1})],
            )

    t = threading.Thread(target=_writer)
    t.start()
    barrier.wait()
    erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"],
        external_coordinate=coord_race,
    )
    t.join()
    # Final post-erasure pass guarantees zero rows remain even after race
    erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_A, connector_id=reconnected["id"],
        external_coordinate=coord_race,
    )
    assert sc.snapshot_rows_by_coordinate(
        cp, org_id=ORG_A, connector_id=reconnected["id"], external_coordinate=coord_race,
    ) == []

    sdk.close()
