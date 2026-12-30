"""Hosted MCP v2 by-id reads across the projection eviction boundary."""

from __future__ import annotations

from contextlib import closing

import pytest

from tests import test_record_serve_live as live
from tortoise import mcp_server, mcp_v2

pytest_plugins = ["tests.test_record_serve_live"]


@pytest.fixture(scope="module", autouse=True)
def require_stores():
    from tests.test_13337_cache_graph_declaration import _both_stores

    _both_stores()


@pytest.fixture(autouse=True)
def hosted(eviction_sdk, monkeypatch):
    from tortoise import mcp_auth

    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "prefer")
    mode = mcp_auth._transport_mode.set("http")
    org = mcp_auth._current_org_id.set(eviction_sdk._record_tenant[0])
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: eviction_sdk)
    try:
        yield
    finally:
        mcp_auth._current_org_id.reset(org)
        mcp_auth._transport_mode.reset(mode)


def test_get_evicted_work_item(eviction_sdk, tenant):
    sdk = eviction_sdk
    graph = sdk._get_proj().g
    item = dict(
        id="cold",
        name="windlass",
        objectKind="core:WorkItem",
        description="Recover the full work item",
        status="live",
    )
    sibling = dict(item, id="resident")
    graph._query("UNWIND $rows AS row CREATE (n:Object) SET n = row", {"rows": [item, sibling]})
    get = mcp_v2.tortoise_get
    before = get(id_or_url="resident")
    assert before.get("description") == item["description"], before
    events = [dict(type="ObjectRegistered", **row) for row in (item, sibling)]
    report = live._evict_batch(sdk, tenant, events, [("Object", "cold")])
    assert report.removed == 1, report
    assert not sdk._get_proj()._resolve_entity("cold")
    assert get(id_or_url="resident") == before
    cold = get(id_or_url="cold")
    assert item.items() <= cold.items(), cold


def test_historical_get_after_eviction(eviction_sdk, tenant):
    graph = eviction_sdk._get_proj().g
    rows = {
        "Object": [
            dict(id=key, name=key, objectKind="core:WorkItem", description="retained", **state)
            for key, state in [
                ("archived", dict(status="archived")),
                ("closed", dict(isClosed=True)),
                ("deleted", dict(status="deleted")),
                ("tombstoned", dict(status="tombstoned")),
                ("deletedAt", dict(deletedAt="2026-12-13")),
                ("tombstonedAt", dict(tombstonedAt="2026-12-13")),
            ]
        ],
        "Event": [
            dict(
                id="decision",
                eventId="decision",
                eventKind="decision",
                name="closed decision",
                isClosed=True,
            ),
            dict(
                id="ended",
                eventId="ended",
                eventKind="meeting",
                name="past meeting",
                endedAt="2026-12-13",
            ),
        ],
        "Point": [
            dict(id="superseded", pointKind="statement", content="past claim", status="superseded"),
            dict(id="outdated", pointKind="statement", content="old claim", outdated=True),
        ],
    }
    keys, events = [], []
    for label, group in rows.items():
        graph._query(f"UNWIND $rows AS row CREATE (n:{label}) SET n = row", {"rows": group})
        for row in group:
            keys.append((label, row["id"]))
            if label == "Point":
                events.append(dict(type="PointAdded", id=row["id"], point=row))
            else:
                events.append(
                    dict(type="ObjectRegistered" if label == "Object" else "EventRecorded", **row)
                )
    get = mcp_v2.tortoise_get
    before = {key: get(key) for _, key in keys}
    report = live._evict_batch(eviction_sdk, tenant, events, keys)
    assert report.removed == len(keys), report
    for group in rows.values():
        for row in group:
            key = row["id"]
            assert row.items() <= before[key].items()
            assert not eviction_sdk._get_proj()._resolve_entity(key)
            after = get(key)
            if key in {"deleted", "tombstoned", "deletedAt", "tombstonedAt"}:
                assert after == {}
            else:
                assert row.items() <= after.items(), after


def test_mixed_residency_precedence(eviction_sdk, tenant, monkeypatch):
    graph = eviction_sdk._get_proj().g
    graph._query("CREATE (:Object {id:'shared', name:'resident'})")
    point = dict(id="shared", pointKind="statement", content="cold")
    graph._query("CREATE (p:Point) SET p = $props", {"props": point})
    report = live._evict_batch(
        eviction_sdk,
        tenant,
        [
            dict(type="ObjectRegistered", id="shared", name="resident"),
            dict(type="PointAdded", id="shared", point=point),
        ],
        [("Point", "shared")],
    )
    assert report.removed == 1, report
    assert mcp_v2.tortoise_get("shared")["name"] == "resident"
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    assert mcp_v2.tortoise_get("shared")["content"] == "cold"


def test_cold_resolution_and_disclosure(eviction_sdk, tenant):
    from tortoise.ep_visibility import ep_visibility_scope
    from tortoise.record_projection import replay

    secret = "private body"
    url = "https://example.org/plain"
    events = [
        dict(
            type="OperatorAdded",
            id="operator",
            point=dict(id="operator", is_operator=True, op_type="IMPL", content="inference"),
        ),
        dict(type="ObjectRegistered", id="collision", name="lower priority"),
        dict(
            type="PointAdded",
            id="collision",
            point=dict(id="collision", content="winner", pointKind="statement"),
        ),
        dict(
            type="PointAdded",
            id="hybrid",
            point=dict(id="hybrid", content=secret, pointKind="statement"),
        ),
        dict(type="SourceCreated", id="hybrid", url="https://example.org/hybrid", text=secret),
        dict(type="SourceCreated", id="plain", url=url, text=secret),
        dict(
            type="EventRecorded",
            id="event",
            eventKind="meeting",
            name="event name",
        ),
        dict(type="PointAdded", id="withdrawn", point=dict(id="withdrawn", content="past")),
        dict(type="PointRetracted", id="withdrawn"),
        dict(type="ObjectRegistered", id="removed", name="removed"),
        dict(type="EntityMutated", op="delete", label="Object", id="removed"),
        dict(type="EventRecorded", id="zzz", eventKind="meeting", name="other event"),
        dict(type="ObjectRegistered", id="visible", name="public", ep_support_pressure=42),
        *[
            dict(type="ObjectRegistered", id=status, name=status, status=status)
            for status in ("deleted", "tombstoned")
        ],
    ]
    with closing(pytest.importorskip("psycopg2").connect(live._record_app_dsn())) as conn:
        replay(
            [dict(ts="2026-12-13T00:00:00Z", **e) for e in events],
            conn,
            org_id=tenant[0],
            graph_id=tenant[1],
        )
        # Current writers mirror id. Older records can carry a distinct alias.
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.event SET event_id = 'alias' "
                "WHERE org_id = %s AND graph_id = %s AND node_key IN ('event','zzz')",
                tenant,
            )
            assert cur.rowcount == 2
        conn.commit()

    get = mcp_v2.tortoise_get
    assert get("collision")["content"] == "winner"
    assert not eviction_sdk._get_proj()._resolve_entity("operator")
    assert get("operator")["op_type"] == "IMPL"
    assert mcp_server._get_auto_detect("operator")["op_type"] == "IMPL"
    with ep_visibility_scope({"operator"}):
        assert get("operator") == {}
        assert mcp_server._get_auto_detect("operator") == {}
        assert mcp_server._get_auto_detect("visible") == {}
    for key in ("plain", url, "hybrid"):
        result = get(key)
        assert result.get("id") == ("hybrid" if key == "hybrid" else "plain"), result
        assert secret not in repr(result)
    assert get("alias")["name"] == "event name"
    with ep_visibility_scope({"zzz"}):
        assert get("alias") == {}
    with ep_visibility_scope({"visible"}):
        assert get("collision") == {}
        assert get(url) == {}
        assert mcp_server._get_auto_detect("visible")["name"] == "public"
        visible = get("visible")
        assert visible.get("name") == "public" and "ep_support_pressure" not in visible
    assert get("withdrawn")["status"] == "retracted"
    for key in ("deleted", "tombstoned", "removed"):
        assert get(key) == {}
    eviction_sdk._get_proj().g._query(
        "CREATE (:Event {eventKind:'AgentSession', sessionId:'session', name:'session name'})"
    )
    assert get("session")["name"] == "session name"
    eviction_sdk._bind_record_tenant(tenant[0], "another-graph")
    assert get("visible") == {}
    eviction_sdk._bind_record_tenant("another-org", tenant[1])
    assert get("visible") == {}


def test_record_mode_and_unavailability(monkeypatch):
    from tortoise import record_serve as rs

    attempts = []
    failure = rs.RecordUnavailable("test outage")

    def unavailable(*args, **kwargs):
        attempts.append(True)
        raise failure

    monkeypatch.setattr(rs, "open_record", unavailable)
    get = mcp_v2.tortoise_get
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, "off")
    assert get("missing") == {}
    assert not attempts
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, "prefer")
    assert get("missing")["fallbackReason"] == rs.FALLBACK_RECORD_UNAVAILABLE
    failure = rs.RecordReadBoundMiss("test timeout")
    assert get("missing")["fallbackReason"] == rs.FALLBACK_RECORD_BOUND_MISS
    monkeypatch.setenv(rs.RECORD_SERVE_ENV, "record")
    assert "error" in get("missing")
