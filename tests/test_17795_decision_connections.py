"""Decision exploration must not depend on which graph copies survived cleanup."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import closing, contextmanager

import pytest

from tortoise import record_serve as rs
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


def _require_record_db():
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres for the live record leg")
    psycopg2 = pytest.importorskip("psycopg2")
    return dsn, psycopg2


@pytest.fixture(scope="module")
def record_schema():
    from tests.test_9078_record_written_by_production_path import _ensure_record_schema

    dsn, psycopg2 = _require_record_db()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
    return dsn, psycopg2


def _provision_tenant(monkeypatch, psycopg2, dsn):
    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _new_tenant,
        _seed_tenant,
    )

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _seed_tenant(admin, tenant)
    monkeypatch.setenv("TORTOISE_RECORD_DSN", _app_role_dsn(dsn))
    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.delenv("TORTOISE_RECORD_SERVE", raising=False)
    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    return tenant


def _sdk_for(tmp_path, tenant, name="db"):
    events = tmp_path / "events"
    events.mkdir(exist_ok=True)
    sdk = TortoiseSDK(
        str(tmp_path / f"{name}.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    sdk._bind_record_tenant(*tenant)
    return sdk


@pytest.fixture
def live_sdk(tmp_path, monkeypatch, record_schema):
    dsn, psycopg2 = record_schema
    tenant = _provision_tenant(monkeypatch, psycopg2, dsn)
    rs.reset_fallback_counts()
    from tortoise import cache_rehydrate

    cache_rehydrate.reset_rehydrate_counts()
    cache_rehydrate.reset_admission_state()
    sdk = _sdk_for(tmp_path, tenant)
    try:
        yield sdk, tenant, psycopg2, dsn
    finally:
        sdk.close()
        rs.reset_fallback_counts()
        cache_rehydrate.reset_rehydrate_counts()
        cache_rehydrate.reset_admission_state()


def _decision_with_options(sdk, *, n=3, with_criterion=False):
    with use_record_tenant(*sdk._record_tenant):
        dec = sdk.create_entity(
            "event", f"Decision {uuid.uuid4().hex[:6]}", eventKind="decision", status="live"
        )["node"]["id"]
        options = []
        for i in range(n):
            oid = sdk.create_entity(
                "object", f"Option {i} {uuid.uuid4().hex[:4]}", objectKind="core:Object", status="draft"
            )["node"]["id"]
            options.append(oid)
            assert sdk.link_entities("consideredIn", oid, dec).get("created") is True
        criterion = operator = None
        if with_criterion:
            criterion = sdk._create_point("statement", "Criterion 17795")["id"]
            res = sdk.link_entities("IMPL", criterion, options[0], operator=True)
            operator = res.get("operator_id") or res.get("id")
    return dec, options, criterion, operator


def _evict(sdk, ids):
    sdk._get_proj().g.query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId) IN $ids DETACH DELETE n",
        params={"ids": list(ids)},
    )


def _cache_node_count(sdk):
    return int(
        sdk._get_proj()
        .g.query(
            "MATCH (n) WHERE NOT n:Concept AND NOT n:ConceptScheme AND NOT n:Meta RETURN count(n)"
        )
        .result_set[0][0]
    )


def _views(sdk, key, hops=2):
    profile = sdk.explore_connections(key, hops=hops)
    entries = sdk.explore_connections(key, hops=hops, include_content=True)
    for bucket in profile["connected"].values():
        bucket.sort(key=lambda item: item["id"])
    return profile, sorted(entries, key=lambda item: item["related_id"])


def test_links_survive_partial_then_full_eviction(live_sdk, monkeypatch):
    sdk, *_ = live_sdk
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_OFF)
    dec, options, _, _ = _decision_with_options(sdk)
    baseline = _views(sdk, dec)
    assert {n["id"] for n in baseline[0]["connected"]["objects"]} == set(options)
    assert {n["related_id"] for n in baseline[1]} == set(options)
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    from tortoise import cache_rehydrate

    monkeypatch.setenv(cache_rehydrate.REHYDRATE_ENV, "1")
    monkeypatch.setattr(cache_rehydrate, "_org_over_rehydration_budget", lambda _org: True)

    def unexpected_cache_access(*args, **kwargs):
        pytest.fail("the saved decision read accessed the graph or requested a refill")

    monkeypatch.setattr(cache_rehydrate, "enqueue_rehydration", unexpected_cache_access)
    for ids in ([options[0]], [dec], options):
        _evict(sdk, ids)
        with monkeypatch.context() as guard:
            guard.setattr(sdk, "_get_proj", unexpected_cache_access)
            assert _views(sdk, dec) == baseline
    assert _cache_node_count(sdk) == 0
    assert cache_rehydrate._PENDING == 0
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    assert _views(sdk, dec) == baseline
    assert _cache_node_count(sdk) == 0


def test_record_reads_stay_tenant_scoped_and_visibility_scoped(tmp_path, live_sdk, monkeypatch):
    sdk_a, _tenant_a, psycopg2, dsn = live_sdk
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    dec_a, options_a, _c1, _o1 = _decision_with_options(sdk_a)
    _evict(sdk_a, [dec_a, *options_a])

    tenant_b = _provision_tenant(monkeypatch, psycopg2, dsn)
    # `_provision_tenant` resets env for a fresh fixture; re-arm this test too.
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    sdk_b = _sdk_for(tmp_path, tenant_b, name="db_b")
    try:
        dec_b, options_b, _c2, _o2 = _decision_with_options(sdk_b)
        # Tenant A cannot see tenant B's decision through the record walk.
        with use_record_tenant(*tenant_b):
            profile, expand = _views(sdk_a, dec_b)
            assert _views(sdk_a, dec_a)[0]["entity"]["id"] == dec_a
        dumped = json.dumps([profile, expand], default=str)
        for hidden in (dec_b, *options_b):
            assert hidden not in dumped, hidden

        # Visibility scope hides a neighbour (and a hidden root) on the record path.
        from tortoise.ep_visibility import ep_visibility_scope

        with ep_visibility_scope(frozenset({dec_a, options_a[0], options_a[1]})):
            vis_profile = sdk_a.explore_connections(dec_a, hops=2)
            vis_expand = sdk_a.explore_connections(dec_a, hops=2, include_content=True)
        assert {n["id"] for n in vis_profile["connected"]["objects"]} == set(options_a[:2])
        assert {e["related_id"] for e in vis_expand} == set(options_a[:2])
        dumped_vis = json.dumps([vis_profile, vis_expand], default=str)
        assert options_a[2] not in dumped_vis

        with ep_visibility_scope(frozenset({options_a[0]})):
            hidden_profile = sdk_a.explore_connections(dec_a, hops=1)
            hidden_expand = sdk_a.explore_connections(dec_a, hops=1, include_content=True)
        assert hidden_profile["entity"] == {}
        assert hidden_expand == []
        assert dec_a not in json.dumps([hidden_profile, hidden_expand], default=str)
    finally:
        sdk_b.close()


def test_record_walk_query_count_is_bounded_per_hop(live_sdk, monkeypatch):
    sdk, _tenant, _psycopg2, _dsn = live_sdk
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    dec, options, _criterion, _operator = _decision_with_options(sdk, n=5)
    _evict(sdk, [dec, *options])
    from tortoise import decision_connections as dc

    calls = []
    real_scope = dc.scope_connection

    class CountingCursor:
        def __init__(self, cur):
            self.cur = cur

        def __getattr__(self, name):
            return getattr(self.cur, name)

        def execute(self, query, *args, **kwargs):
            calls.append(query)
            return self.cur.execute(query, *args, **kwargs)

    @contextmanager
    def counted_scope(conn, org):
        with real_scope(conn, org) as cur:
            yield CountingCursor(cur)

    monkeypatch.setattr(dc, "scope_connection", counted_scope)
    profile = sdk.explore_connections(dec, hops=2)
    assert {n["id"] for n in profile["connected"]["objects"]} == set(options)
    # Five data queries plus a lifecycle batch and its two savepoint commands.
    assert 0 < len(calls) <= 8, (
        f"the record walk issued {len(calls)} queries for 5 options: {calls}"
    )
    calls.clear()
    expanded = sdk.explore_connections(dec, hops=2, include_content=True)
    assert {e["related_id"] for e in expanded} == set(options)
    assert 0 < len(calls) <= 8, f"the expand record walk issued {len(calls)} queries: {calls}"
    monkeypatch.setattr("tortoise.decision_connections._MAX_EDGES", 4)
    with pytest.raises(rs.RecordServeError, match="exceeds read limit"):
        sdk.explore_connections(dec, hops=1)


@pytest.mark.parametrize("evict_root", [False, True])
def test_explore_refuses_to_publish_unverified_cache(live_sdk, monkeypatch, evict_root):
    sdk, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    _evict(sdk, [dec if evict_root else options[0]])
    release = threading.Event()

    def slow_open(*args, **kwargs):
        release.wait(2)
        raise rs.RecordUnavailable("simulated unavailable database")

    monkeypatch.setattr(rs, "open_record", slow_open)
    monkeypatch.setattr("tortoise.monitoring.record_read_timeout_s", lambda: 0.025)
    try:
        for mode in (rs.MODE_PREFER, rs.MODE_RECORD):
            monkeypatch.setenv("TORTOISE_RECORD_SERVE", mode)
            for expand in (False, True):
                started = time.monotonic()
                with pytest.raises(rs.RecordUnavailable) as exc:
                    sdk.explore_connections(dec, hops=1, include_content=expand)
                elapsed = time.monotonic() - started
                assert elapsed < 1, f"explore waited {elapsed:.2f}s past the bound"
                assert isinstance(exc.value.__cause__, rs.RecordReadBoundMiss)
        assert not rs.fallback_counts()

        release.set()
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
        with pytest.raises(rs.RecordUnavailable) as exc:
            sdk.explore_connections(dec)
        assert isinstance(exc.value.__cause__, rs.RecordUnavailable)
        assert not rs.fallback_counts()
    finally:
        release.set()


def test_prefer_outage_keeps_resident_non_decision_exploration(live_sdk, monkeypatch):
    sdk, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    baseline = _views(sdk, options[0], hops=1)
    assert baseline[0]["connected"]["events"][0]["id"] == dec
    assert baseline[1][0]["related_id"] == dec

    def unavailable(*args, **kwargs):
        raise rs.RecordUnavailable("simulated unavailable database")

    monkeypatch.setattr(rs, "open_record", unavailable)
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    assert _views(sdk, options[0], hops=1) == baseline
    assert rs.fallback_counts() == {rs.FALLBACK_RECORD_UNAVAILABLE: 2}


def test_saved_links_are_never_published_with_a_missing_endpoint(live_sdk, monkeypatch):
    sdk, (org, graph), psycopg2, dsn = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    with closing(psycopg2.connect(dsn)) as admin, admin, admin.cursor() as cur:
        cur.execute(
            "DELETE FROM public.object WHERE org_id=%s AND graph_id=%s AND node_key=%s",
            (org, graph, options[0]),
        )
        assert cur.rowcount == 1
    for mode in (rs.MODE_PREFER, rs.MODE_RECORD):
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", mode)
        for expand in (True, False):
            with pytest.raises(rs.RecordServeError, match="missing endpoint"):
                sdk.explore_connections(dec, include_content=expand)


def test_decision_only_and_id_precedence(live_sdk, monkeypatch):
    sdk, (org, graph), psycopg2, dsn = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    # Remove one graph copy, so the store answering is observable.
    _evict(sdk, [options[0]])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    assert len(sdk.explore_connections(dec)["connected"]["objects"]) == 3
    with closing(psycopg2.connect(dsn)) as admin, admin.cursor() as cur:
        admin.autocommit = True
        for change in ("event_kind='meeting'", "event_kind='decision', format=NULL"):
            cur.execute(
                f"UPDATE public.event SET {change} WHERE org_id=%s AND graph_id=%s AND node_key=%s",
                (org, graph, dec),
            )
            assert cur.rowcount == 1
            assert len(sdk.explore_connections(dec)["connected"]["objects"]) == 2
        cur.execute(
            "UPDATE public.event SET format='jsonl' WHERE org_id=%s AND graph_id=%s "
            "AND node_key=%s",
            (org, graph, dec),
        )
        cur.execute(
            "INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key) "
            "VALUES (%s, %s, 'Point', %s)",
            (org, graph, dec),
        )
        sdk._get_proj().g.query(
            "CREATE (:Point {id:$id, content:'precedence'})", params={"id": dec}
        )
        assert sdk.explore_connections(dec)["entity"]["type"] == "Point"


def test_visible_operator_and_direct_evidence(live_sdk, monkeypatch):
    from tortoise.ep_visibility import ep_visibility_scope

    sdk, tenant, *_ = live_sdk
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_OFF)
    dec, options, criterion, op = _decision_with_options(sdk, with_criterion=True)
    with use_record_tenant(*tenant):
        direct = sdk._create_point("statement", "Direct evidence")["id"]
        assert sdk.link_entities("IMPL", direct, dec, operator=False).get("created")
        link = sdk.link_entities("IMPL", criterion, dec, operator=True)
        op2 = link.get("operator_id") or link.get("id")
    assert op and op2
    baseline = _views(sdk, dec)
    shallow = _views(sdk, dec, hops=0)
    assert {op, op2} == {n["id"] for n in baseline[0]["connected"]["operators"]}
    assert {n["related_id"] for n in baseline[1]} == {*options, criterion, direct}
    _evict(sdk, [dec, *options, criterion, direct, op, op2])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    assert _views(sdk, dec, hops=0) == shallow
    profile, expanded = _views(sdk, dec)
    assert expanded == baseline[1]
    assert profile["connected"]["operators"] == baseline[0]["connected"]["operators"]
    assert {n["id"] for n in profile["connected"]["points"]} == {criterion, direct}
    with ep_visibility_scope(frozenset({dec, *options, direct, op, op2})):
        visible = _views(sdk, dec)
        assert {n["related_id"] for n in visible[1]} == {*options, direct}
        assert not visible[0]["connected"]["operators"]
        assert criterion not in json.dumps(visible)


def test_confidence_floor_uses_persisted_graph_belief(live_sdk, monkeypatch):
    sdk, tenant, *_ = live_sdk
    dec, _, *_ = _decision_with_options(sdk)
    with use_record_tenant(*tenant):
        high = sdk._create_point("statement", "Evidence above threshold")["id"]
        low = sdk._create_point("statement", "Evidence below threshold")["id"]
        for point in (high, low):
            assert sdk.link_entities("IMPL", point, dec, operator=False).get("created")
    sdk._get_proj().g.query(
        "MATCH (p:Point) WHERE p.id IN $ids "
        "SET p.confidence = CASE WHEN p.id = $high THEN 0.9 ELSE 0.3 END",
        params={"ids": [high, low], "high": high},
    )
    filters = dict(confidence_min=0.6, point_kind="statement")
    baseline = sdk.explore_connections(dec, **filters)
    assert [p["id"] for p in baseline["connected"]["points"]] == [high]
    for mode in (rs.MODE_PREFER, rs.MODE_RECORD):
        monkeypatch.setenv("TORTOISE_RECORD_SERVE", mode)
        assert sdk.explore_connections(dec, **filters) == baseline


def test_mitigation_and_lifecycle_survive_eviction(live_sdk, monkeypatch):
    sdk, tenant, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    with use_record_tenant(*tenant):
        evidence = sdk._create_point("statement", "Proposed evidence")["id"]
        link = sdk.link_entities("IMPL", evidence, dec, operator=True)
        op = link.get("operator_id") or link.get("id")
        reason = sdk._mitigate_operator(op, "Evidence is indirect")["id"]
        sdk.update_knowledge(options[0], status="live")
    baseline = _views(sdk, dec)
    assert next(e["related_status"] for e in baseline[1] if e["related_id"] == options[0]) == "live"

    def link_fields(view):
        node = next(p for p in view[0]["connected"]["points"] if p["id"] == reason)
        return tuple(node[k] for k in ("_relationship", "_idx", "_from", "_to"))

    assert link_fields(baseline) == ("mitigated_by", None, op, reason)
    _evict(sdk, [dec, *options, evidence, op, reason])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    saved = _views(sdk, dec)
    assert link_fields(saved) == link_fields(baseline)
    assert saved[0]["connected"]["objects"] == baseline[0]["connected"]["objects"]
    assert saved[1] == baseline[1]


def test_operator_provenance_has_no_input_position(live_sdk, monkeypatch):
    sdk, tenant, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    with use_record_tenant(*tenant):
        evidence = sdk._create_point("statement", "Evidence with a source")["id"]
        link = sdk.link_entities("IMPL", evidence, dec, operator=True)
        op = link.get("operator_id") or link.get("id")
        source = sdk.register_source("https://example.invalid/evidence", "web")["id"]
        assert sdk.link_entities("aboutSource", op, source)["created"]
    baseline = sdk.explore_connections(dec)["connected"]
    [doc] = baseline["documents"]
    assert (doc["id"], doc["_relationship"], doc["_idx"]) == (source, "aboutSource", None)
    assert baseline["operators"][0]["_idx"] == 1
    _evict(sdk, [dec, *options, evidence, op, source])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    saved = sdk.explore_connections(dec)["connected"]
    # Source.version is a graph-only counter (#9710). Compare every other
    # field, including the direction, relation type and absent input index.
    [saved_doc] = saved["documents"]
    if "version" not in saved_doc:
        doc.pop("version", None)
    assert saved_doc == doc
    assert saved["operators"] == baseline["operators"]


@pytest.mark.parametrize("winner_index", range(3))
def test_selected_outcome_wins_over_considered_edge(live_sdk, monkeypatch, winner_index):
    sdk, tenant, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    winner = options[winner_index]
    with use_record_tenant(*tenant):
        assert sdk.link_entities("selectedIn", winner, dec)["created"]
        sdk.update_knowledge(dec, endedAt="2026-12-29T09:00:00Z")

    expected = {option: "selectedIn" if option == winner else "consideredIn" for option in options}

    def option_edges():
        profile, expanded = _views(sdk, dec, hops=1)
        return (
            {item["id"]: item["_relationship"] for item in profile["connected"]["objects"]},
            {item["related_id"]: item["relationship"] for item in expanded},
        )

    assert option_edges() == (expected, expected)
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    assert option_edges() == (expected, expected)
    _evict(sdk, [dec, *options])
    assert option_edges() == (expected, expected)


def test_superseded_evidence_retains_successor_at_two_hops(live_sdk, monkeypatch):
    sdk, tenant, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    with use_record_tenant(*tenant):
        old = sdk._create_point("statement", "Original decision evidence")["id"]
        new = sdk._create_point("statement", "Corrected decision evidence")["id"]
        assert sdk.link_entities("IMPL", old, dec, operator=False)["created"]
        sdk.supersede_knowledge(old, new, transfer_edges=False)

    def successor_link(hops):
        profile = sdk.explore_connections(dec, hops=hops)
        return [
            (p["_relationship"], p["_idx"], p["_from"], p["_to"])
            for p in profile["connected"]["points"]
            if p["id"] == new
        ]

    expected = [("CORRECTS", None, new, old)]
    assert successor_link(1) == []
    assert successor_link(2) == expected
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_PREFER)
    assert successor_link(2) == expected
    _evict(sdk, [dec, old, new, *options])
    assert successor_link(1) == []
    assert successor_link(2) == expected


def test_decision_walk_uses_one_snapshot(live_sdk, monkeypatch):
    from tortoise import decision_connections as dc

    sdk, (org, graph), psycopg2, dsn = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    _evict(sdk, [dec, *options])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    adjacent = dc._Neighbourhood.adjacent

    def delete_before_adjacency(walk, frontier):
        with closing(psycopg2.connect(dsn)) as admin, admin, admin.cursor() as cur:
            cur.execute(
                "DELETE FROM public.relation WHERE org_id=%s AND graph_id=%s "
                "AND rel_type='consideredIn' AND src_key=%s AND tgt_key=%s",
                (org, graph, options[0], dec),
            )
            assert cur.rowcount == 1
        return adjacent(walk, frontier)

    with monkeypatch.context() as guard:
        guard.setattr(dc._Neighbourhood, "adjacent", delete_before_adjacency)
        expanded = sdk.explore_connections(dec, hops=1, include_content=True)
        assert {item["related_id"] for item in expanded} == set(options)

    expanded = sdk.explore_connections(dec, hops=1, include_content=True)
    assert {item["related_id"] for item in expanded} == set(options[1:])


def test_decision_as_operator_source_keeps_outgoing_direction(live_sdk, monkeypatch):
    sdk, tenant, *_ = live_sdk
    dec, options, *_ = _decision_with_options(sdk)
    with use_record_tenant(*tenant):
        evidence = sdk._create_point("statement", "Consequence of the decision")["id"]
        link = sdk.link_entities("IMPL", dec, evidence, operator=True)
        operator = link.get("operator_id") or link["id"]

    def directions():
        return [
            item["direction"]
            for item in sdk.explore_connections(dec, include_content=True)
            if item["operator_id"] == operator and item["related_id"] == evidence
        ]

    assert directions() == ["outgoing"]
    _evict(sdk, [dec, evidence, operator, *options])
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", rs.MODE_RECORD)
    assert directions() == ["outgoing"]
