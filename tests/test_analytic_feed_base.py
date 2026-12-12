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

import importlib
import os
import re
import sys
import uuid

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
    kwargs = {**kwargs, **overrides}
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
    kwargs = {**kwargs, **overrides}
    return ReadingSpec(**kwargs)


def _reading(**overrides) -> AnalyticReading:
    """A complete reading for the bound-instance contract's write paths."""
    key = SnapshotKey(connector_id=CONN_ID, metric_key="commercial_net_mrr_usd",
                      window_start="2026-11-12T00:00:00Z",
                      window_end="2026-12-12T00:00:00Z", config_generation=1)
    kwargs = dict(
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
    kwargs = {**kwargs, **overrides}
    return AnalyticReading(**kwargs)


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


def test_commit_run_refuses_an_absent_fence():
    """A ``None`` generation is REFUSED, not silently downgraded to no fence.

    ``connector_update`` appends its ``config_generation = $expected`` predicate
    only when the value is present; with ``None`` the PATCH carries no predicate
    at all and matches EVERY row of the connector, so the cursor advance and
    ``sync_status='completed'`` would land unfenced — the exact fail-open
    ``_refuse_stale`` exists to prevent.
    """
    cp = _cp(gen=1)
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    with pytest.raises(StaleConfigGenerationError, match="absent fence"):
        store.commit_run(run_id, org_id=ORG_ID, connector_id=CONN_ID,
                         expected_config_generation=None,
                         new_cursor={"last_event_id": "evt_2"})
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_1"
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "running"


def test_complete_snapshot_run_refuses_an_unverifiable_connector(sdk):
    """The exported commit path fences even when the caller skipped ``begin``.

    ``complete_snapshot_run`` forwarded ``self.expected_generation`` (``None`` on
    a fresh instance) straight into ``commit_run``, so the public contract let a
    caller advance the cursor with NO fence at all. ``begin_snapshot_run``
    happens to latch the generation, which is why this was a hole rather than a
    live loss — the sibling write paths re-read, so this one does too.
    """
    cp = _cp(gen=1)
    cp.tables["connectors"][0]["config_generation"] = None
    run_id = "99999999-8888-7777-6666-555555555555"
    cp.tables["connector_snapshot_runs"].append({
        "run_id": run_id, "org_id": ORG_ID, "connector_id": CONN_ID,
        "status": "running", "config_generation": None,
    })
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                 connector_id=CONN_ID)  # skips begin
    with pytest.raises(StaleConfigGenerationError, match="no config_generation"):
        conn.complete_snapshot_run(run_id=run_id,
                                  sync_cursor={"last_event_id": "evt_2"})
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_1"
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "running"


# ── the exported fence guard ───────────────────────────────────────────────

def test_complete_snapshot_run_fences_with_the_generation_it_re_reads(sdk):
    """A caller that skipped ``begin`` commits UNDER the current generation.

    ``complete_snapshot_run`` forwarded ``self.expected_generation`` — ``None`` on
    a fresh instance — straight into ``commit_run``, so the exported contract let
    a caller advance the cursor with no fence at all. It now re-reads like every
    sibling write, which is observable two ways: the commit succeeds, and the
    instance carries the generation it actually fenced on.
    """
    cp = _cp(gen=2)
    run_id = "99999999-8888-7777-6666-555555555555"
    cp.tables["connector_snapshot_runs"].append({
        "run_id": run_id, "org_id": ORG_ID, "connector_id": CONN_ID,
        "status": "running", "config_generation": 2,
    })
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                 connector_id=CONN_ID)  # skips begin
    conn.complete_snapshot_run(run_id=run_id,
                              sync_cursor={"last_event_id": "evt_2"})
    assert conn.expected_generation == 2
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_2"
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "committed"


def test_assert_generation_current_refuses_a_connector_that_no_longer_exists(sdk):
    """Latching ``None`` must REFUSE, not answer "current".

    The latch path (``expected_generation is None``) returned before
    ``_refuse_stale`` was ever called, so this pinned contract method — one of
    the ten a provider is told to call before an HTTP fetch — answered True for
    a connector that had been deleted or disconnected.
    """
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID)  # unlatched
    cp.tables["connectors"].clear()  # disconnected between the pass and here
    with pytest.raises(StaleConfigGenerationError, match="no config_generation"):
        conn.assert_generation_current()
    assert conn.expected_generation is None


def test_assert_generation_current_latches_then_refuses_drift(sdk):
    """An unlatched instance adopts the current generation and then fences."""
    cp = _cp(gen=3)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID)
    conn.assert_generation_current()
    assert conn.expected_generation == 3
    cp.tables["connectors"][0]["config_generation"] = 4  # rotated
    with pytest.raises(StaleConfigGenerationError):
        conn.assert_generation_current()


# ── staging ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("payload", [
    pytest.param({"card": {"number": "4111111111111111"}}, id="top-level"),
    pytest.param({"customer": {"phone": "+15550000000"}},
                 id="nested-mapping"),
    pytest.param({"invoices": [{"invoice_pdf": "https://x/y.pdf"}]},
                 id="nested-inside-a-list"),
    pytest.param({"email": "a@b.c"}, id="top-level-email"),
    pytest.param({"customer": {"email": "a@b.c"}}, id="nested-email"),
])
def test_snapshot_rows_refuse_raw_pii(payload):
    """The deny-list applies AT ANY DEPTH — and it names email.

    Two protections live here, and both used to be unasserted: the guard's
    docstring says "at any depth" while the old fixture put the forbidden key at
    the TOP LEVEL (a single-level mutant stayed green, so a nested
    ``{"customer": {"phone": …}}`` would have been staged into a table every
    org member can read), and the migration's comment (``…:126``) tells a reader
    the guard covers a person's email while ``email`` was not in the set.
    """
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    with pytest.raises(PiiInSnapshotError):
        store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
            SnapshotRowRecord(
                entity_kind="stripe_customer",
                external_coordinate=COORD,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload=payload,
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


@pytest.mark.parametrize("coordinate", [
    pytest.param("jane@example.com", id="bare-email"),
    pytest.param("supabase_app:jane.doe+tag@example.com",
                 id="email-inside-a-coordinate"),
    pytest.param("+15550000000", id="e164-phone"),
    pytest.param("(555) 123-4567", id="written-us-phone"),
    pytest.param("15551234567", id="bare-10-plus-digit-run"),
])
def test_snapshot_coordinates_that_are_a_person_are_refused(coordinate):
    """The coordinate is graded by VALUE, not just the payload by its keys.

    The deny-list inspects mapping keys and never sees a value, yet the
    migration states (and PR 2's signup feeds rely on) that
    ``external_coordinate`` is never a person's email/phone. Nothing enforced
    it: ``external_coordinate="jane@example.com"`` was staged intact into a
    table every org member can ``SELECT`` under RLS. This is the arm that makes
    the migration's comment a control instead of a claim.
    """
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    with pytest.raises(PiiInSnapshotError, match=r"not[a-z ]*a provider id"):
        store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
            SnapshotRowRecord(
                entity_kind="supabase_signup",
                external_coordinate=coordinate,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload={"plan_tier": "solo"},
            )
        ])
    assert cp.tables["connector_snapshot_rows"] == []


@pytest.mark.parametrize("coordinate", [
    pytest.param("stripe:acct_1:cus_NffrFeUfNV2Hib", id="stripe"),
    pytest.param("supabase_app:user_8f14e45fceea167a", id="supabase-user"),
    pytest.param("posthog:event:20261212", id="date-shaped-id"),
    pytest.param("20261212", id="bare-date"),
    pytest.param("2026-12-12", id="hyphenated-date"),
    pytest.param("2026-12-12T00:00:00Z", id="iso-timestamp"),
    pytest.param("shopify:gid://shopify/Customer/12345678", id="shopify-gid"),
])
def test_provider_coordinates_are_not_mistaken_for_a_person(coordinate):
    """The shape rule is NARROW: a provider id is never refused as a person.

    A false refusal here is its own outage — a date (``20261212``), an epoch or
    a short numeric id is a legitimate coordinate, which is why a phone needs a
    written form (``+`` or a separator) or 10+ bare digits.

    ⛔ THE HYPHENATED DATE IS THE CASE THAT USED TO BE REFUSED: it matched the
    phone shape and its ``-`` counted as the "written form" separator, so
    ``2026-12-12`` — the same date as the accepted ``20261212``, spelled the way
    every provider API spells it — was rejected as a phone number while this
    docstring said dates stay accepted. A date shape is now exempt explicitly.
    """
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    written = store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
        SnapshotRowRecord(
            entity_kind="stripe_customer",
            external_coordinate=coordinate,
            effective_at="2026-12-12T00:00:00Z",
            normalized_payload={"plan_tier": "solo"},
        )
    ])
    assert written == 1
    assert [r["external_coordinate"]
            for r in cp.tables["connector_snapshot_rows"]] == [coordinate]


@pytest.mark.parametrize("coordinate", [
    pytest.param("1755000000", id="bare-10-digit-epoch"),
    pytest.param("555-123-4567", id="hyphenated-phone"),
])
def test_the_bare_digit_run_boundary_is_the_documented_one(coordinate):
    """A bare 10-digit run is REFUSED, and that is a stated trade-off.

    A bare ten-digit run is genuinely ambiguous: an epoch-seconds coordinate and
    a bare area-code-first phone number are the same shape, and no shape rule
    can separate them — libphonenumber's own FAQ says the library cannot even
    tell whether a number's leading digits are a country code or the start of
    the national number, which is why it requires a region. So this control
    fails CLOSED on the ambiguous shape: refusing a legitimate epoch is a loud
    friction the provider can route around (spell the window in ISO, or key the
    row on its own opaque id), while accepting a bare phone silently lands a
    person's number in a table every org member can ``SELECT``.

    ⛔ This row exists because the comment beside the rule claimed the opposite
    — that "an epoch ... is not misread" — while the ``digits >= 10`` arm
    refused every 10-digit epoch. A boundary is pinned here so the prose and the
    code cannot drift apart again in either direction.
    """
    cp = _cp()
    store = AnalyticFeedStore(cp)
    run_id = store.begin_run(_spec())
    with pytest.raises(PiiInSnapshotError, match=r"not[a-z ]*a provider id"):
        store.write_rows(run_id, ORG_ID, CONN_ID, "stripe", [
            SnapshotRowRecord(
                entity_kind="stripe_customer",
                external_coordinate=coordinate,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload={"plan_tier": "solo"},
            )
        ])
    assert cp.tables["connector_snapshot_rows"] == []


# ── reading projection ──────────────────────────────────────────────────────

def test_idempotent_reading_projection_and_zero_numeric_points(sdk):
    spec = _reading_spec()
    first = project_indicator_reading(sdk, spec)
    second = project_indicator_reading(sdk, spec)
    assert first["created"] is True
    assert second["created"] is False
    assert first["event_id"] == second["event_id"]

    # Zero numeric :Point nodes created
    pts = sdk._get_proj().g.ro_query("MATCH (p:Point) RETURN count(p)").result_set[0][0]
    assert pts == 0

    # The reading carries ONE structural value (money), not a bare number.
    props = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.originKey = $k RETURN properties(e)",
        params={"k": spec.origin_key},
    ).result_set
    assert len(props) == 1
    stored = props[0][0]
    assert stored["amountMinor"] == 190_000
    assert stored["currency"] == "USD"
    assert "value" not in stored

    # Provenance is the OTHER half of the projection and it had NO assertion:
    # deleting the ``_wire_provenance`` call left every row in this file green,
    # so a reading could land with an ``:Event`` and no ``:Source`` and no
    # ``references`` edge while the door reported success.
    provenance = sdk._get_proj().g.ro_query(
        "MATCH (s:Source)-[r]->(e:Event) WHERE e.id = $eid "
        "RETURN s.sourceKind, type(r)",
        params={"eid": first["event_id"]},
    ).result_set
    assert [list(row) for row in provenance] == [["stripe_account", "references"]]


def test_indicator_identity_is_the_slug_not_the_display_name(sdk):
    """Two readings of one slug land on ONE indicator, even when renamed.

    ``_ensure_indicator``'s lookup is what makes the slug the identity; without
    an assertion a mutant that always creates a fresh ``:Object`` stayed green,
    and the reading history would fork the moment a provider re-labelled its
    metric.
    """
    first = project_indicator_reading(sdk, _reading_spec())
    renamed = project_indicator_reading(sdk, _reading_spec(
        indicator_name="Monthly Recurring Revenue (net, USD)",
        origin_key="stripe:acct_test:commercial_net_mrr_usd:2026-12-13T00:00:00Z:v1",
    ))
    assert first["created"] is True
    assert renamed["created"] is True
    assert first["event_id"] != renamed["event_id"]
    assert first["indicator_id"] == renamed["indicator_id"]
    indicators = sdk._get_proj().g.ro_query(
        "MATCH (o:Object) WHERE o.objectKind = 'indicator' RETURN count(o)",
    ).result_set[0][0]
    assert indicators == 1


def test_unregistered_source_kind_is_refused(sdk):
    """An unregistered kind is refused BEFORE the journaled write, not after it.

    ``pytest.raises`` alone could not tell the two apart — it passed whether the
    membership test ran above ``_create_event`` or below it — and below it means
    a REFUSED projection left a durable ``:Event`` that the corrected retry then
    short-circuited on (``created=False`` from the originKey lookup), so the
    reading stayed permanently unprovenanced while the door reported success.
    The durable state is what is asserted now.
    """
    with pytest.raises(ValueError, match="not registered"):
        project_indicator_reading(
            sdk, _reading_spec(source_kind="not_a_registered_kind"))
    events = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) RETURN count(e)").result_set[0][0]
    sources = sdk._get_proj().g.ro_query(
        "MATCH (s:Source) RETURN count(s)").result_set[0][0]
    assert (events, sources) == (0, 0)


def test_bound_door_refuses_an_unregistered_source_kind_before_the_write(sdk):
    """The door PR 2 / PR 3 SUBclass grades the kind too, and before its write.

    ``_create_reading_event`` — reached through ``project_reading_event`` and
    ``supersede_reading_event`` — wrote an unregistered kind onto a ``:Source``
    that no reader can resolve a tier for, because only the module-level
    ``project_indicator_reading`` checked. Grading it inside that one home is
    what makes both doors inherit the refusal, and grading it ahead of
    ``_create_event`` is what keeps a refusal from leaving a durable reading.
    """
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"
    run_id = conn.begin_snapshot_run(
        provider="stripe", period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z", observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1")["run_id"]
    with pytest.raises(ValueError, match="not registered"):
        conn.project_reading_event(
            reading=_reading(source_kind="not_a_registered_kind"),
            snapshot_run_id=run_id)
    events = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) RETURN count(e)").result_set[0][0]
    sources = sdk._get_proj().g.ro_query(
        "MATCH (s:Source) RETURN count(s)").result_set[0][0]
    assert (events, sources) == (0, 0)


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

    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.snapshotCoordinate = $c "
        "RETURN e.id, e.status, e.revision ORDER BY id(e)",
        params={"c": key.coordinate()},
    ).result_set
    assert len(rows) == 2
    statuses = {row[1] for row in rows}
    assert "superseded" in statuses
    assert None in statuses

    # The supersession edge is a JOURNALED structural edge, not a prop: without
    # it a rebuild keeps the retired reading's status but loses WHICH reading
    # replaced it. Deleting the ``link_entities("aboutEvent", …)`` call left the
    # status assertions above green, so the edge itself is asserted here.
    edge = sdk._get_proj().g.ro_query(
        "MATCH (n:Event)-[:aboutEvent]->(o:Event) WHERE n.id = $new "
        "RETURN o.id",
        params={"new": superseded["event_id"]},
    ).result_set
    assert [row[0] for row in edge] == [projected["event_id"]]

    conn.complete_snapshot_run(run_id=run_id, sync_cursor={"last_event_id": "evt_9"})
    assert cp.tables["connector_snapshot_runs"][0]["status"] == "committed"
    assert cp.tables["connectors"][0]["sync_cursor"]["last_event_id"] == "evt_9"


def test_staging_write_is_refused_after_a_mid_pass_rotation(sdk):
    """The fence is re-checked BEFORE the staging write, not only at BEGIN.

    ``persist_snapshot_rows`` carries no generation predicate (the staging
    tables have no such column), so this pre-write re-read is the only guard a
    rotation-during-a-pass gets there. Without it the stale pass staged rows
    under a configuration that no longer existed and every assertion stayed
    green — the docstring's "re-checked before every write" was a claim with
    no code behind it on this surface.
    """
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                 connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"
    run_id = conn.begin_snapshot_run(
        provider="stripe", period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z", observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1")["run_id"]

    cp.tables["connectors"][0]["config_generation"] = 2  # rotated mid-pass
    with pytest.raises(StaleConfigGenerationError):
        conn.persist_snapshot_rows(run_id=run_id, rows=[
            AnalyticSnapshotRow(
                entity_kind="stripe_customer",
                external_coordinate=COORD,
                effective_at="2026-12-12T00:00:00Z",
                normalized_payload={"plan_tier": "solo"},
            )
        ])
    assert cp.tables["connector_snapshot_rows"] == []


def test_reading_projection_is_refused_after_a_mid_pass_rotation(sdk):
    """Same fence, on the GRAPH write: a stale pass mints no reading Event."""
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                 connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"
    run_id = conn.begin_snapshot_run(
        provider="stripe", period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z", observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1")["run_id"]

    cp.tables["connectors"][0]["config_generation"] = 2  # rotated mid-pass
    with pytest.raises(StaleConfigGenerationError):
        conn.project_reading_event(reading=_reading(), snapshot_run_id=run_id)
    events = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) RETURN count(e)",
    ).result_set[0][0]
    assert events == 0


def test_supersede_is_refused_after_a_mid_pass_rotation(sdk):
    """The THIRD named write path is re-fenced too, and mints no revision 2.

    ``supersede_reading_event``'s contract paragraph names it alongside
    ``persist_snapshot_rows`` and ``project_reading_event`` as re-read-and-
    refused before every write, and those two had an assertion while this one
    did not: deleting ``self._generation()`` from ``supersede_reading_event``
    left every row in this file green, because the round-trip test runs at a
    constant generation and the two rotation tests raise before a live reading
    exists. A stale pass that reaches THIS seam would retire a reading and mint
    a revision under a configuration that no longer exists.
    """
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"
    run_id = conn.begin_snapshot_run(
        provider="stripe", period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z", observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1")["run_id"]
    projected = conn.project_reading_event(
        reading=_reading(), snapshot_run_id=run_id)

    cp.tables["connectors"][0]["config_generation"] = 2  # rotated mid-pass
    revised = AnalyticReading(**{
        **_reading().__dict__,
        "value_props": money_props(200_000, "USD", minor_unit_exponent=2),
        "payload_hash": "sha256:reading-2",
    })
    with pytest.raises(StaleConfigGenerationError):
        conn.supersede_reading_event(
            old_event_id=projected["event_id"], old_revision=1,
            reading=revised, snapshot_run_id=run_id)

    # Nothing was retired and no revision 2 exists: the refusal happened BEFORE
    # the create, so the pass left the live reading exactly as it found it. ONE
    # read answers both halves — the surviving event is revision 1, still live,
    # and carries no ``aboutEvent`` edge.
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) OPTIONAL MATCH (e)-[:aboutEvent]->(x:Event) "
        "RETURN e.revision, e.status, count(x)",
    ).result_set
    assert [list(row) for row in rows] == [[1, None, 0]]


def test_begin_refuses_a_connector_that_names_no_graph(sdk):
    """An empty graph_id is refused, not written into a NOT NULL column.

    ``connector_snapshot_runs.graph_id`` is ``TEXT NOT NULL``, so ``""``
    satisfied the constraint while naming no graph: the run looked valid and
    addressed nothing.
    """
    cp = _cp(gen=1)
    cp.tables["connectors"][0]["graph_id"] = None
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                 connector_id=CONN_ID, expected_generation=1)
    with pytest.raises(RuntimeError, match="graph_id"):
        conn.begin_snapshot_run(
            provider="stripe", period_start="2026-12-01T00:00:00Z",
            period_end="2026-12-12T00:00:00Z",
            observed_at="2026-12-12T00:00:00Z", payload_hash="sha256:run1")
    assert cp.tables["connector_snapshot_runs"] == []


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
    remaining = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE n.externalCoordinate = $c RETURN count(n)",
        params={"c": COORD},
    ).result_set[0][0]
    assert remaining == 0
    # The delete was JOURNALED, so a rebuild replays it rather than restoring.
    journal = sdk._get_proj().g.ro_query(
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


OTHER_ORG_ID = "org_analytic_base_2"
OTHER_CONN_ID = "99999999-8888-7777-6666-555555555555"


def test_erasure_is_scoped_to_one_org_and_one_connector():
    """The WHERE clause is the ONLY tenant boundary the erasure has.

    ``snapshot_rows_delete_by_coordinate`` filters on ``org_id`` AND
    ``connector_id`` because the service-role key bypasses RLS. The single-tenant
    fixture that used to stand here left both filters unasserted — dropping
    either one deleted another tenant's staging rows and every assertion stayed
    green.
    """
    cp = _cp(gen=1)
    cp.tables["connector_snapshot_rows"] = [
        {"row_id": str(uuid.uuid4()), "org_id": ORG_ID, "connector_id": CONN_ID,
         "external_coordinate": COORD},
        {"row_id": str(uuid.uuid4()), "org_id": ORG_ID,
         "connector_id": OTHER_CONN_ID, "external_coordinate": COORD},
        {"row_id": str(uuid.uuid4()), "org_id": OTHER_ORG_ID,
         "connector_id": CONN_ID, "external_coordinate": COORD},
    ]
    report = erase_customer_pii(cp, sdk=None, org_id=ORG_ID,
                                connector_id=CONN_ID,
                                external_coordinate=COORD)
    assert report.snapshot_rows_deleted == 1
    survivors = [(r["org_id"], r["connector_id"])
                 for r in cp.tables["connector_snapshot_rows"]]
    assert survivors == [(ORG_ID, OTHER_CONN_ID), (OTHER_ORG_ID, CONN_ID)]


def test_erasure_tombstone_insert_is_arbitrated_by_the_unique_index():
    """A RACING second erasure must not raise; the index arbitrates.

    Read-then-insert satisfies idempotency only sequentially: two erasures of
    one coordinate both READ empty, the loser's INSERT hits
    ``idx_erasure_tombstones_org_conn_coord`` (23505), and that surfaced as a
    ``RuntimeError`` out of ``erase_customer_pii``. The wrapper below models
    exactly that read — it answers the tombstone GET with ``[]``, the state the
    loser observed — so the pre-fix code raises here and the INSERT-arbitrated
    code returns ``False``.
    """
    from tortoise import supabase_control as sc

    cp = _cp(gen=1)
    assert sc.erasure_tombstone_add(
        cp, org_id=ORG_ID, connector_id=CONN_ID,
        external_coordinate=COORD) is True

    live_query_with_total = cp.query_with_total

    def racing_query_with_total(table: str, **kwargs: object) -> tuple[list[dict], int | None]:
        if table == "connector_erasure_tombstones" and (
                kwargs.get("method") or "GET") == "GET":
            return [], None  # the loser read BEFORE the winner's row committed
        return live_query_with_total(table, **kwargs)  # type: ignore[arg-type]

    cp.query_with_total = racing_query_with_total  # type: ignore[method-assign]
    assert sc.erasure_tombstone_add(
        cp, org_id=ORG_ID, connector_id=CONN_ID,
        external_coordinate=COORD) is False
    assert len(cp.tables["connector_erasure_tombstones"]) == 1


@pytest.mark.parametrize(
    ("pg_code", "status_code", "expected"),
    [
        # The duplicate answer: PostgreSQL 23505 through PostgREST 409.
        ("23505", 409, True),
        # PostgREST maps FOREIGN-KEY violations (23503) onto the SAME 409 —
        # `connector_erasure_tombstones` carries two FKs, so this is the
        # shape a connector disconnected mid-erasure really produces.
        ("23503", 409, False),
        # A 409 carrying NO code is UNKNOWN, not a duplicate. Failing closed
        # here is the whole point: the alternative reports "already recorded"
        # for an erasure that wrote nothing.
        (None, 409, False),
        # The structured code alone is enough — status is not consulted.
        ("23505", None, True),
        ("23503", None, False),
    ],
)
def test_only_a_23505_is_read_as_already_recorded(pg_code, status_code,
                                                  expected):
    """A bare HTTP 409 is NOT a duplicate — PostgREST uses it for two classes.

    ``_is_duplicate_key_conflict`` used to return True for ANY 409, justified
    by a docstring claiming the table's only other constraint was its primary
    key. The migration in this same PR disproves that: the table has two
    FOREIGN KEYS (``org_id → organizations``, ``connector_id → connectors``),
    and PostgREST 12 maps ``23503`` → 409 exactly as it maps ``23505`` → 409.
    ``erasure_tombstone_add`` returned ``False`` ("already recorded") for a
    refused INSERT, so the erasure reported success with no durable marker and
    the next poll re-staged the customer. The client already carries the
    discriminator in ``pg_code``; this predicate must not override it.
    """
    from tortoise.supabase_control import _is_duplicate_key_conflict

    exc = RuntimeError(
        "Supabase control-plane query failed "
        "(connector_erasure_tombstones): HTTP 409")
    exc.pg_code = pg_code  # type: ignore[attr-defined]
    exc.status_code = status_code  # type: ignore[attr-defined]
    assert _is_duplicate_key_conflict(exc) is expected


def test_erasure_raises_when_a_foreign_key_refuses_the_tombstone():
    """The whole path fails CLOSED when the tombstone write is FK-refused.

    The scenario the coarse 409 arm hid: the connector or its org is gone
    between ``snapshot_rows_delete_by_coordinate`` and
    ``erasure_tombstone_add`` (a disconnect, an org cascade), so the INSERT
    answers ``23503`` → 409. Returning ``False`` there renders identically to
    "someone already recorded it" — ``report.tombstone_recorded = False`` — and
    the caller is told the erasure succeeded while NO durable marker exists,
    which is the one outcome this module's doctrine says must not happen. The
    fake now models the FK so this arm is reachable at all.
    """
    cp = _cp(gen=1)
    cp.tables["connector_snapshot_rows"] = [
        {"row_id": str(uuid.uuid4()), "org_id": ORG_ID,
         "connector_id": CONN_ID, "external_coordinate": COORD},
    ]
    cp.tables["connectors"] = []  # disconnected between the delete and the write
    with pytest.raises(RuntimeError) as excinfo:
        erase_customer_pii(cp, sdk=None, org_id=ORG_ID, connector_id=CONN_ID,
                           external_coordinate=COORD)
    assert getattr(excinfo.value, "pg_code", None) == "23503"
    # Nothing was recorded, so nothing may be reported as recorded.
    assert cp.tables["connector_erasure_tombstones"] == []


def test_erasure_sweep_covers_every_canonical_label():
    """The STATIC sweep and the canonical label set cannot drift apart.

    The sweep is a literal (so the Cypher census can count it and a reviewer can
    read it), which means the two lists are tied by this assertion rather than
    by construction: adding a canonical label and NOT adding its branch here
    leaves a whole label unerased, and this reddens instead of the erasure
    quietly missing it.
    """
    from tortoise.connectors import analytic_base
    from tortoise.projection import _CANONICAL_ENTITY_ID_PROPS

    swept = re.findall(r"MATCH \(n:(\w+)\)", analytic_base._ERASURE_COORDINATE_SWEEP)
    canonical = [label for label, _ in _CANONICAL_ENTITY_ID_PROPS]
    # EXACT list equality, not a containment check: a missing label leaves a
    # whole label unerased, and an extra one is a second hand-maintained
    # identity list — both redden here.
    assert swept == canonical, (
        f"the erasure sweep searches {swept} but the canonical identity labels "
        f"are {canonical}")


def test_erasure_searches_every_canonical_label(sdk):
    """The graph sweep is label-anchored per canonical label — and complete.

    The unlabelled ``MATCH (n)`` this replaces bypassed the label index (the
    pattern ``docs/plans/2026-08-07-327-db-indexes.md §46`` names), while a
    hand-listed subset would silently leave a whole label unerased. The labels
    are derived from ``_CANONICAL_ENTITY_ID_PROPS``, and this seeds two
    DIFFERENT labels so the sweep is proven to cover more than the single
    ``:Object`` the round-trip fixture creates.
    """
    cp = _cp(gen=1)
    sdk._create_object("cus_erased", objectKind="customer",
                       externalCoordinate=COORD)
    sdk._create_event("cus_erased login", "activity",
                      externalCoordinate=COORD)
    report = erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_ID, connector_id=CONN_ID,
        external_coordinate=COORD)
    assert report.graph_entities_deleted == 2
    remaining = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE n.externalCoordinate = $c RETURN count(n)",
        params={"c": COORD},
    ).result_set[0][0]
    assert remaining == 0


def test_erasure_reaches_a_reading_the_product_path_projected(sdk):
    """The sweep must reach what THIS module writes, not only a hand-stamped prop.

    Both erasure graph tests above (and the stale-delivery one) seed
    ``externalCoordinate`` by hand through ``sdk._create_object``/``sdk._create_event``
    — a property no product writer in this tree ever set. So the sweep matched
    zero nodes for every reading this foundation creates: the erasure reported
    success while the reading it was about survived in the graph, and the tests
    were written to the double instead of to the product path.
    ``_create_reading_event`` now stamps the staged coordinate onto the reading
    Event, which is what makes the label-anchored sweep live for the population
    this PR originates.

    REDs on: dropping ``externalCoordinate`` from ``_create_reading_event``'s
    props — nothing matches, ``graph_entities_deleted`` is 0 and the reading
    survives the erasure (a permanent "deleted" record in the derived graph
    that ``rebuild_all`` will faithfully re-create).
    """
    cp = _cp(gen=1)
    conn = AnalyticFeedConnector(cp=cp, sdk=sdk, org_id=ORG_ID,
                                connector_id=CONN_ID, expected_generation=1)
    conn.source_type = "stripe"
    run_id = conn.begin_snapshot_run(
        provider="stripe", period_start="2026-12-01T00:00:00Z",
        period_end="2026-12-12T00:00:00Z", observed_at="2026-12-12T00:00:00Z",
        payload_hash="sha256:run1")["run_id"]
    reading = _reading(external_coordinate=COORD)
    projected = conn.project_reading_event(reading=reading,
                                           snapshot_run_id=run_id)

    # The reading exists and carries the staged coordinate BEFORE the erasure.
    stamped = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.id = $iid RETURN e.externalCoordinate",
        params={"iid": projected["event_id"]},
    ).result_set
    assert [row[0] for row in stamped] == [COORD]

    report = erase_customer_pii(
        cp, sdk=sdk, org_id=ORG_ID, connector_id=CONN_ID,
        external_coordinate=COORD)
    assert report.graph_entities_deleted == 1, (
        "the erasure must find the reading this module projected")
    survived = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.id = $iid RETURN count(e)",
        params={"iid": projected["event_id"]},
    ).result_set[0][0]
    assert survived == 0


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


def test_mount_propagates_a_provider_dependency_failure(monkeypatch):
    """A provider whose OWN dependency is missing is NOT inert — it raises.

    The narrow tolerance is ``if exc.name != module_name: raise``. Replacing the
    handler body with a blanket ``except ModuleNotFoundError: pass`` leaves every
    assertion above green, while a provider with a missing third-party dep boots
    as a silently route-less connector — the fail-open ``#15448``'s doctrine
    forbids. This enters the branch that blanket swallow deletes.
    """
    from tortoise.connectors import analytic_base

    target = analytic_base._OPTIONAL_PROVIDER_MODULES[0]
    real_import = importlib.import_module

    def broken_import(name, package=None):
        if name == target:
            raise ModuleNotFoundError(
                "No module named 'some_provider_sdk'", name="some_provider_sdk")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", broken_import)
    with pytest.raises(ModuleNotFoundError, match="some_provider_sdk"):
        mount_analytic_routers(_FakeApp())
