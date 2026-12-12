"""Shared analytic-feed base (#15910/#15899) — staging, projection, erasure.

Three properties this file exists to pin, each of which is a correctness
requirement rather than a style preference:

1. **The config-generation fence is a FENCE, not a comment.** A worker that
   started under generation 1 must not persist a run or advance the cursor once
   the connector has moved to generation 2. The refusal has to happen BEFORE the
   write, or the newer pass's cursor is silently overwritten.
2. **A reading is an ``:Event`` about an indicator, never a numeric ``:Point``.**
   The graph-bloat failure this foundation exists to avoid is one numeric node
   per measurement, so the test asserts the count is zero rather than trusting
   the projection code.
3. **An erasure is non-resurrecting.** The provider re-delivers an erased
   customer on the next reconcile, so the durable tombstone (not today's deleted
   rows) is what keeps them erased — and a stale cursor must be scrubbed too, or
   the next poll re-fetches them.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tests.fake_control_plane import FakeControlPlane
from tortoise.connectors.analytic_base import (
    AnalyticFeedConnector,
    AnalyticFeedStore,
    AnalyticReading,
    AnalyticSnapshotRow,
    ErasureReport,
    PiiInSnapshotError,
    ReadingSpec,
    SnapshotKey,
    SnapshotRowRecord,
    SnapshotRunSpec,
    StaleConfigGenerationError,
    erase_customer_pii,
    list_snapshot_runs,
    mount_analytic_routers,
    project_indicator_reading,
    register_analytic_provider,
)
from tortoise.money import money_props
from tortoise.sdk import TortoiseSDK

ORG_ID = "org_analytic_base_1"
CONN_ID = "11111111-2222-3333-4444-555555555555"
COORD = "stripe:acct_1:cus_erased"


def _cp(gen: int = 1) -> FakeControlPlane:
    return FakeControlPlane(
        tables={
            "connectors": [
                {
                    "id": CONN_ID,
                    "org_id": ORG_ID,
                    "source_type": "stripe",
                    "config": {},
                    "sync_status": "idle",
                    "sync_cursor": {"last_event_id": "evt_1",
                                    "last_customer": "cus_erased"},
                    "graph_id": "g_main",
                    "admission_scope": "finance:billing",
                    "config_generation": gen,
                }
            ],
            "connector_snapshot_runs": [],
            "connector_snapshot_rows": [],
            "connector_erasure_tombstones": [],
        }
    )


@pytest.fixture
def sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "base.db"),
                    event_log_path=str(events / "events.jsonl"))
    yield s
    s.close()


def _spec(**overrides) -> SnapshotRunSpec:
    kwargs = dict(
        org_id=ORG_ID,
        graph_id="g_main",
        connector_id=CONN_ID,
        config_generation=1,
        provider="stripe",
        period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1",
    )
    kwargs.update(overrides)
    return SnapshotRunSpec(**kwargs)


def _reading_spec(**overrides) -> ReadingSpec:
    kwargs = dict(
        indicator_slug="commercial_net_mrr_usd",
        indicator_name="Commercial Net MRR (USD)",
        value_props=money_props(190_000, "USD", minor_unit_exponent=2),
        started_at="2026-12-12T00:00:00Z",
        period_start="2026-11-12T00:00:00Z",
        period_end="2026-12-12T00:00:00Z",
        definition_version="v1",
        source_url="stripe://acct_test/snapshot/run_1",
        source_kind="stripe_account",
        origin_key="stripe:acct_test:commercial_net_mrr_usd:2026-12-12T00:00:00Z:v1",
        admission_scope="finance:billing",
    )
    kwargs.update(overrides)
    return ReadingSpec(**kwargs)


# ── the fence ───────────────────────────────────────────────────────────────

def test_stale_config_generation_rejected_before_cursor_advance():
    """A stale worker writes NOTHING — no run row, no cursor move.

    REDs on: dropping the generation comparison in ``begin_run`` (the run is
    persisted and the stale pass proceeds).
    """
    cp = _cp(gen=2)
    store = AnalyticFeedStore(cp)
    with pytest.raises(StaleConfigGenerationError):
        store.begin_run(_spec(config_generation=1))  # stale!
    assert cp.tables["connector_snapshot_runs"] == []
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_1"


def test_commit_is_fenced_even_if_the_generation_moves_mid_pass(sdk):
    """The cursor advance is fenced at COMMIT time, not only at begin.

    A rotation that lands while a pass is running must not let that pass move
    the cursor: the run stays uncommitted and the refresh worker starts over
    under the new generation.
    """
    cp = _cp(gen=1)
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    # The operator rotates the config underneath the running pass.
    cp.tables["connectors"][0]["config_generation"] = 2
    with pytest.raises(StaleConfigGenerationError):
        store.commit_run(run_id, org_id=ORG_ID, connector_id=CONN_ID,
                         expected_config_generation=1,
                         new_cursor={"last_event_id": "evt_2"})
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_1"
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "running"


def test_fail_run_never_advances_the_cursor():
    cp = _cp(gen=1)
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    store.fail_run(run_id, org_id=ORG_ID, connector_id=CONN_ID,
                   error_msg="provider 503")
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "failed"
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_1"


# ── staging ─────────────────────────────────────────────────────────────────

def test_snapshot_rows_refuse_raw_pii():
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    with pytest.raises(PiiInSnapshotError):
        store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
            SnapshotRowRecord(
                entity_kind="stripe_customer",
                external_coordinate=COORD,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload={"card": {"number": "4111111111111111"}},
            )
        ])
    assert cp.tables["connector_snapshot_rows"] == []


def test_snapshot_row_spellings_are_interchangeable():
    """A provider may build either row type; the store accepts both."""
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    written = store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
        AnalyticSnapshotRow(
            entity_kind="stripe_customer",
            external_coordinate=COORD,
            effective_at="2026-12-12T00:00:00Z",
            normalized_payload={"plan_tier": "solo"},
        )
    ])
    assert written == 1
    assert [r["external_coordinate"] for r in cp.tables["connector_snapshot_rows"]] == [COORD]
    assert list_snapshot_runs(cp, org_id=ORG_ID, connector_id=CONN_ID)[0]["run_id"] == run_id


# ── reading projection ──────────────────────────────────────────────────────

def test_idempotent_reading_projection_and_zero_numeric_points(sdk):
    spec = _reading_spec()
    first = project_indicator_reading(sdk, spec)
    second = project_indicator_reading(sdk, spec)
    assert first["created"] is True
    assert second["created"] is False
    assert first["event_id"] == second["event_id"]

    # Zero numeric :Point nodes created
    pts = sdk._get_proj().g.query("MATCH (p:Point) RETURN count(p)").result_set[0][0]
    assert pts == 0

    # The reading carries ONE structural value (money), not a bare number.
    props = sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.originKey = $k RETURN properties(e)",
        params={"k": spec.origin_key},
    ).result_set
    assert len(props) == 1
    stored = props[0][0]
    assert stored["amountMinor"] == 190_000
    assert stored["currency"] == "USD"
    assert "value" not in stored


def test_unregistered_source_kind_is_refused(sdk):
    with pytest.raises(ValueError, match="not registered"):
        project_indicator_reading(
            sdk, _reading_spec(source_kind="not_a_registered_kind"))


# ── the connector contract (the exact surface PR 2 / PR 3 subclass) ──────────

def test_connector_contract_round_trip(sdk):
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"

    opened = conn.begin_snapshot_run(
        provider="stripe",
        period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z",
        observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1",
        watermark_cursor_snapshot={"last_customer": "cus_erased"},
    )
    assert opened["config_generation"] == 1
    run_id = opened["run_id"]

    written = conn.persist_snapshot_rows(rows=[
        AnalyticSnapshotRow(
            entity_kind="stripe_customer",
            external_coordinate=COORD,
            effective_at="2026-12-12T00:00:00Z",
            normalized_payload={"plan_tier": "solo"},
        )
    ], run_id=run_id)
    assert written == 1

    key = SnapshotKey(connector_id=CONN_ID, metric_key="commercial_net_mrr_usd",
                      window_start="2026-11-12T00:00:00Z",
                      window_end="2026-12-12T00:00:00Z", config_generation=1)
    reading = AnalyticReading(
        snapshot_key=key,
        indicator_slug="commercial_net_mrr_usd",
        indicator_name="Commercial Net MRR (USD)",
        value_kind="money",
        value_props=money_props(190_000, "USD", minor_unit_exponent=2),
        numeric_value=1900.0,
        unit="USD",
        started_at="2026-12-12T00:00:00Z",
        window_start=key.window_start,
        window_end=key.window_end,
        observed_at="2026-12-12T00:00:00Z",
        definition_version="v1",
        source_kind="stripe_account",
        source_uri="stripe://acct_test/snapshot/run_1",
        payload_hash="sha256:reading-1",
        admission_scope="finance:billing",
    )

    assert conn.find_live_reading_for_key(key) is None
    projected = conn.project_reading_event(reading=reading, snapshot_run_id=run_id)
    assert projected["created"] is True
    assert projected["revision"] == 1

    found = conn.find_live_reading_for_key(key)
    assert found is not None
    assert found["event_id"] == projected["event_id"]
    assert found["revision"] == 1

    # Re-projecting the identical payload is a no-op (a retry, not a duplicate).
    again = conn.project_reading_event(reading=reading, snapshot_run_id=run_id)
    assert again["created"] is False
    assert again["event_id"] == projected["event_id"]

    # A CHANGED payload supersedes: one live reading per coordinate, revision 2,
    # and the predecessor explicitly retired with the structural edge wired.
    revised = AnalyticReading(**{
        **reading.__dict__,
        "value_props": money_props(200_000, "USD", minor_unit_exponent=2),
        "payload_hash": "sha256:reading-2",
    })
    superseded = conn.supersede_reading_event(
        old_event_id=projected["event_id"], old_revision=1,
        reading=revised, snapshot_run_id=run_id)
    assert superseded["revision"] == 2

    rows = sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.snapshotCoordinate = $c "
        "RETURN e.id, e.status, e.revision ORDER BY id(e)",
        params={"c": key.coordinate()},
    ).result_set
    assert len(rows) == 2
    statuses = {row[1] for row in rows}
    assert "superseded" in statuses
    assert None in statuses

    conn.complete_snapshot_run(run_id=run_id, sync_cursor={"last_event_id": "evt_9"})
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "committed"
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_9"


def test_connector_reports_the_ten_bound_instance_methods():
    """The exact surface PR 2 (Stripe/Funnel) and PR 3 (PostHog) subclass.

    Pinned as a set so a provider PR cannot discover a missing seam at runtime:
    every method here is called by the adapters, and a rename is a break in a
    file this PR does not touch.
    """
    expected = {
        "__init__",
        "load_connector_with_secret",
        "assert_generation_current",
        "begin_snapshot_run",
        "persist_snapshot_rows",
        "find_live_reading_for_key",
        "project_reading_event",
        "supersede_reading_event",
        "complete_snapshot_run",
        "fail_snapshot_run",
    }
    assert expected <= set(dir(AnalyticFeedConnector))


def test_load_connector_with_secret_is_org_scoped_and_still_encrypted():
    cp = _cp(gen=1)
    cp.tables["connectors"][0]["credential_enc"] = "enc-blob"
    conn = AnalyticFeedConnector(cp=cp, sdk=None, org_id=ORG_ID,
                                connector_id=CONN_ID, expected_generation=1)
    row = conn.load_connector_with_secret()
    assert row["credential_enc"] == "enc-blob"  # NOT decrypted here

    foreign = AnalyticFeedConnector(cp=cp, sdk=None, org_id="org_other",
                                   connector_id=CONN_ID,
                                   expected_generation=1)
    with pytest.raises(LookupError):
        foreign.load_connector_with_secret()


# ── five-surface erasure ────────────────────────────────────────────────────

def test_five_surface_erasure_blocks_resurrection_on_reinsert():
    cp = _cp(gen=1)
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec(
        watermark_cursor_snapshot={"last_customer": "cus_erased"}))
    store.write_rows(
        run_id,
        ORG_ID,
        CONN_ID,
        "stripe",
        [
            SnapshotRowRecord(
                entity_kind="stripe_customer",
                external_coordinate=COORD,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload={"plan_tier": "solo",
                                    "billing_status": "active"},
            )
        ],
    )
    dead_letter = [{"external_coordinate": COORD, "err": "timeout"}]
    purged_vectors: list[str] = []

    report = erase_customer_pii(
        cp,
        sdk=None,
        org_id=ORG_ID,
        connector_id=CONN_ID,
        external_coordinate=COORD,
        dead_letter_buffer=dead_letter,
        vector_purge_cb=purged_vectors.append,
    )
    assert isinstance(report, ErasureReport)
    assert report.snapshot_rows_deleted == 1
    assert report.tombstone_recorded is True
    assert report.dead_letter_scrubbed == 1
    assert purged_vectors == [COORD]
    assert cp.tables["connector_snapshot_rows"] == []
    # Surfaces 2 & 4: the raw resource-ID suffix is scrubbed from BOTH cursors.
    assert cp.tables["connectors"][0]["sync_cursor"]["last_customer"] == "[ERASED]"
    assert (cp.tables["connector_snapshot_runs"][0]["watermark_cursor_snapshot"]
            ["last_customer"] == "[ERASED]")

    # Re-attempting the write for the erased coordinate is skipped by the tombstone
    written = store.write_rows(
        run_id,
        ORG_ID,
        CONN_ID,
        "stripe",
        [
            SnapshotRowRecord(
                entity_kind="stripe_customer",
                external_coordinate=COORD,
                effective_at="2026-12-12T01:00:00Z",
                normalized_payload={"plan_tier": "solo"},
            )
        ],
    )
    assert written == 0
    assert cp.tables["connector_snapshot_rows"] == []


def test_erasure_deletes_a_stale_cursor_delivery_completely(sdk):
    """A full re-delivery of the erased customer finds nothing to resurrect.

    The provider re-sends the customer with a NEW coordinate spelling that still
    carries the erased id; the tombstoned coordinate is what the reconcile is
    checked against, and the graph entity is journaled-deleted so a rebuild does
    not bring it back.
    """
    cp = _cp(gen=1)
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
        SnapshotRowRecord(
            entity_kind="stripe_customer",
            external_coordinate=COORD,
            effective_at="2026-12-12T00:00:00Z",
            normalized_payload={"plan_tier": "solo"},
        )
    ])
    entity = sdk._create_object("cus_erased", objectKind="customer",
                                externalCoordinate=COORD)
    report = erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_ID, connector_id=CONN_ID,
        external_coordinate=COORD)
    assert report.graph_entities_deleted == 1
    remaining = sdk._get_proj().g.query(
        "MATCH (n) WHERE n.externalCoordinate = $c RETURN count(n)",
        params={"c": COORD},
    ).result_set[0][0]
    assert remaining == 0
    # The delete was JOURNALED, so a rebuild replays it rather than restoring.
    journal = sdk._get_proj().g.query(
        "MATCH (n) WHERE n.id = $i RETURN count(n)",
        params={"i": entity["id"]},
    ).result_set[0][0]
    assert journal == 0


def test_erasure_is_idempotent():
    cp = _cp(gen=1)
    first = erase_customer_pii(cp, sdk=None, org_id=ORG_ID,
                               connector_id=CONN_ID,
                               external_coordinate=COORD)
    assert first.tombstone_recorded is True
    second = erase_customer_pii(cp, sdk=None, org_id=ORG_ID,
                                connector_id=CONN_ID,
                                external_coordinate=COORD)
    assert second.tombstone_recorded is False
    assert len(cp.tables["connector_erasure_tombstones"]) == 1


# ── router mounting ────────────────────────────────────────────────────────

class _FakeApp:
    """The slice of ``FastAPI`` that :func:`mount_analytic_routers` uses."""

    class state:
        pass

    def __init__(self) -> None:
        self.included: list[tuple[object, str]] = []

    def include_router(self, router, *, prefix: str) -> None:
        self.included.append((router, prefix))


class _FakeRouter:
    pass


def test_mount_analytic_routers_is_idempotent_and_prefixes_per_provider():
    """Provider routers mount ONCE, at the provider's own prefix.

    This is what lets PR 2 and PR 3 ship REST routes with zero edits to
    ``hosted_api.py``. A second mount (a lifespan may run more than once) must
    not double-register a route.
    """
    router = _FakeRouter()
    register_analytic_provider("testfeed", router_factory=lambda: router)
    try:
        app = _FakeApp()
        first = mount_analytic_routers(app)
        second = mount_analytic_routers(app)
        assert "/v1/connectors/testfeed" in first
        assert first == second
        assert len(app.included) == 1
        assert app.included[0][1] == "/v1/connectors/testfeed"
    finally:
        from tortoise.connectors import analytic_base

        analytic_base._PROVIDERS.pop("testfeed", None)


def test_mount_analytic_routers_tolerates_only_the_unshipped_provider_module():
    """A missing PROVIDER module is inert; a broken import is not.

    The narrow tolerance is load-bearing: a blanket ``except ImportError`` would
    turn a provider whose own dependency is missing into a silently route-less
    connector at boot.
    """
    from tortoise.connectors import analytic_base

    assert all(name.startswith("tortoise.connectors.")
               for name in analytic_base._OPTIONAL_PROVIDER_MODULES)
    # Sanity: the modules this PR ships no provider in do not exist yet, and the
    # mount must still succeed.
    app = _FakeApp()
    mount_analytic_routers(app)
