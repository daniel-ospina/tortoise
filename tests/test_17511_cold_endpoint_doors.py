"""#17511 — cold/evicted endpoint doors persist through the truth store.

Three write/read doors silently dropped or failed when an endpoint was absent
from the derived FalkorDB cache (evicted) while the Postgres record still held
it and ``CacheFoldDenial`` was inactive:

1. ``update_knowledge`` / ``_update_entity`` returned ``{}`` on cold Points,
   Objects and Events (``status``, ``endedAt``, ``content`` …) because the
   record-eviction branch was gated on ``tags`` and the Point status arm only
   journaled when the FalkorDB SET matched a row.
2. ``link_entities("references", source, cold_target, entity_label=...)``
   returned ``None`` with no record/journal carrier because
   ``proj.link_source_to_entity`` only MERGEd in FalkorDB.
3. ``choice_sets.read_nodes()`` queried only hot FalkorDB, so a cold Decision
   Event / option returned ``source unresolved`` / ``member unresolved`` and
   ``graph_overview(section="choices")`` omitted cold choice sets (and
   ``_write_membership``'s bare ``hasMember`` cache MERGE missed a cold source).

Local unit legs use the JSONL journal / a fake Postgres record read; the
``TEST_RECORD_DB_URI`` leg runs against a real Postgres record (the
``test-record-postgres`` CI job).
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest

from tortoise import choice_sets, record_serve
from tortoise import record_projection as rp
from tortoise.allowance_gate import (
    CacheFoldDenial,
    cache_fold_denial_scope,
    clear_cache_fold_denial,
)
from tortoise.projection import _live_write_scope
from tortoise.sdk import TortoiseSDK

pytestmark = pytest.mark.record_postgres

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


def _evict_from_falkor(sdk: TortoiseSDK, ids: list[str]) -> None:
    """Delete *ids* ONLY from the derived FalkorDB cache (simulating eviction)."""
    proj = sdk._get_proj()
    with _live_write_scope("test_17511_evict"):
        for label in ("Point", "Subject", "Object", "Event", "Source"):
            if label == "Source":
                proj.g.query(
                    "MATCH (n:Source) WHERE n.id IN $ids OR n.url IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )
            elif label == "Event":
                proj.g.query(
                    "MATCH (n:Event) WHERE n.id IN $ids OR n.eventId IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )
            else:
                proj.g.query(
                    f"MATCH (n:{label}) WHERE n.id IN $ids DETACH DELETE n",
                    params={"ids": list(ids)},
                )


def _journal_events(sdk: TortoiseSDK) -> list[dict]:
    with open(sdk._event_log_path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


@pytest.fixture()
def journal_sdk(tmp_path):
    clear_cache_fold_denial()
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_17511.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk
    finally:
        clear_cache_fold_denial()
        sdk.close()


# ── 1. update_knowledge on cold endpoints (JSONL + fake Postgres record) ────


class _FakeConn:
    def __init__(self, pg_nodes=None, selected_sources=None):
        self.tenant_org_id = None
        self._pg_nodes = pg_nodes
        self._selected_sources = selected_sources or {}

    def cursor(self):
        return _FakeCursor(self._pg_nodes, self._selected_sources)

    def close(self):
        return None


class _FakeCursor:
    def __init__(self, pg_nodes=None, selected_sources=None):
        self._pg_nodes = pg_nodes
        self._selected_sources = selected_sources or {}
        self._rows: list = []

    def execute(self, sql: str, params=()):
        self._rows = []
        if "count(DISTINCT src_key) FROM public.relation" in sql and params:
            decision_id = params[-1]
            self._rows = [(len(self._selected_sources.get(decision_id, ())),)]
            return
        if self._pg_nodes and "FROM public.source" in sql and params:
            candidates = set(params[-3] if len(params) >= 3 else params[-1])
            for (lbl, key), props in self._pg_nodes.items():
                if lbl != "Source":
                    continue
                addresses = {
                    str(props.get("id") or key),
                    str(props.get("url") or ""),
                    str(props.get("canonicalUrl") or ""),
                }
                if addresses & candidates:
                    self._rows = [(props.get("id") or key,)]
                    break

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        return None


def _install_fake_pg(monkeypatch, sdk, pg_nodes, *, selected_sources=None):
    """Wire a fake Postgres record lookup onto *sdk* (door 1 / door 2)."""
    monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))

    @contextlib.contextmanager
    def _fake_open_pg():
        yield _FakeConn(pg_nodes, selected_sources)

    monkeypatch.setattr(sdk, "_open_pg_record", _fake_open_pg)
    monkeypatch.setattr(
        rp, "scope_connection", lambda conn, org_id: conn.cursor())
    monkeypatch.setattr(
        "tortoise.record_serve.read_node",
        lambda _conn, *, org_id, graph_id, label, key: (
            dict(pg_nodes[(label, key)])
            if (label, key) in pg_nodes else None
        ),
    )


def test_cold_update_knowledge_persists_status_ended_at_and_content(
    journal_sdk, monkeypatch,
):
    """Cold Point content/status, Object status and Event endedAt persist."""
    sdk = journal_sdk
    point = sdk._create_point("statement", "original claim")["id"]
    obj = sdk.create_entity(
        "object", "cold plan", objectKind="core:plan", status="draft"
    )["node"]["id"]
    event = sdk._create_event("cold meeting", "meeting")["id"]
    live_point = sdk._create_point("statement", "live claim")["id"]

    pg_nodes = {
        ("Point", point): {
            "id": point, "content": "original claim", "status": "draft",
            "pointKind": "statement",
        },
        ("Object", obj): {
            "id": obj, "name": "cold plan", "objectKind": "core:plan",
            "status": "draft",
        },
        ("Event", event): {
            "id": event, "eventId": event, "eventKind": "meeting",
            "status": "pending",
        },
    }
    _install_fake_pg(monkeypatch, sdk, pg_nodes)
    _evict_from_falkor(sdk, [point, obj, event])

    _ep_before_rows = sdk._get_proj().g.query(
        "MATCH (m:EpMeta) RETURN coalesce(m.ep_version, 0)").result_set
    _ep_before = int(_ep_before_rows[0][0]) if _ep_before_rows else 0
    sdk._dirty_roots.discard(point)
    _dirty_before = set(sdk._dirty_roots)
    revised_point = sdk.update_knowledge(point, content="revised claim")
    assert revised_point.get("content") == "revised claim", revised_point
    assert revised_point.get("id") == point
    assert revised_point.get("updatedAt"), revised_point
    _ep_after_rows = sdk._get_proj().g.query(
        "MATCH (m:EpMeta) RETURN coalesce(m.ep_version, 0)").result_set
    _ep_after = int(_ep_after_rows[0][0]) if _ep_after_rows else 0
    assert _ep_after > _ep_before, (_ep_before, _ep_after)
    assert sdk._dirty_roots == _dirty_before

    restatus_point = sdk.update_knowledge(point, status="live")
    assert restatus_point.get("status") == "live", restatus_point

    obj_out = sdk.update_knowledge(obj, status="live")
    assert obj_out.get("status") == "live", obj_out

    event_out = sdk.update_knowledge(event, endedAt="2026-12-27T00:00:00Z")
    assert event_out.get("endedAt") == "2026-12-27T00:00:00Z", event_out

    events = _journal_events(sdk)
    content_revisions = [
        e for e in events
        if e.get("type") == "PointRevised"
        and e.get("id") == point
        and e.get("new_content") == "revised claim"
    ]
    assert content_revisions, events
    assert all(e.get("updatedAt") for e in content_revisions), content_revisions
    assert all("search_keys" in e for e in content_revisions), content_revisions
    assert any(
        e.get("type") == "EntityMutated"
        and e.get("id") == point
        and e.get("op") == "restatus"
        and (e.get("state") or {}).get("status") == "live"
        for e in events
    ), events
    assert any(
        e.get("type") == "EntityMutated"
        and e.get("id") == obj
        and e.get("label") == "Object"
        and (e.get("state") or {}).get("status") == "live"
        for e in events
    ), events
    assert any(
        e.get("type") == "EntityMutated"
        and e.get("id") == event
        and e.get("label") == "Event"
        and (e.get("state") or {}).get("endedAt") == "2026-12-27T00:00:00Z"
        for e in events
    ), events

    # A hot/resident Point still writes normally (no regression).
    hot_out = sdk.update_knowledge(live_point, content="still hot")
    assert hot_out.get("content") == "still hot", hot_out


def test_cold_guard_parity_refusals(journal_sdk, monkeypatch):
    """Cold endpoints still run the hot path's pre-write guards."""
    sdk = journal_sdk
    evt = sdk._create_event("cold decision", "decision")["id"]
    pt = sdk._create_point("statement", "guarded point")["id"]
    pg_nodes = {
        ("Event", evt): {
            "id": evt, "eventId": evt, "eventKind": "decision",
        },
        ("Point", pt): {
            "id": pt, "content": "guarded point", "pointKind": "statement",
        },
    }
    _install_fake_pg(monkeypatch, sdk, pg_nodes)
    _evict_from_falkor(sdk, [evt, pt])
    before = len(_journal_events(sdk))

    with pytest.raises(ValueError, match="lifecycle word"):
        sdk.update_knowledge(evt, status="banana")
    with pytest.raises(ValueError, match="server-managed"):
        sdk.update_knowledge(evt, eventId="renamed-17511")
    with pytest.raises(ValueError, match="pointKind"):
        sdk.update_knowledge(pt, pointKind="\u2003statement\u2003")
    with pytest.raises(TypeError, match="content must be a str"):
        sdk.update_knowledge(pt, content=5)
    assert len(_journal_events(sdk)) == before


def test_cold_decision_with_selection_cannot_be_called_off(
    journal_sdk, monkeypatch,
):
    """A cold decision's record-held selectedIn edges still block deprecation."""
    sdk = journal_sdk
    evt = sdk._create_event("concluded decision", "decision")["id"]
    option = sdk._create_point("statement", "chosen option")["id"]
    pg_nodes = {
        ("Event", evt): {
            "id": evt, "eventId": evt, "eventKind": "decision",
            "status": "live", "endedAt": "2026-12-20T00:00:00Z",
        },
        ("Point", option): {
            "id": option, "content": "chosen option",
            "pointKind": "statement",
        },
    }
    _install_fake_pg(
        monkeypatch, sdk, pg_nodes,
        selected_sources={evt: {option}},
    )
    _evict_from_falkor(sdk, [evt])
    before = len(_journal_events(sdk))

    with pytest.raises(ValueError, match="already SELECTED"):
        sdk.update_knowledge(evt, status="deprecated")
    assert len(_journal_events(sdk)) == before


# ── 2. Provenance references on a cold target ───────────────────────────────


def test_cold_provenance_references_records_direct_edge(
    journal_sdk, monkeypatch,
):
    """``link_entities(..., entity_label=...)`` on a cold target journals the edge."""
    sdk = journal_sdk
    source = sdk.register_source(
        "https://17511.test/provenance", sourceKind="document")
    src_url = source["url"]
    src_id = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1",
        params={"url": src_url},
    ).result_set[0][0]
    obj = sdk._create_object("cold referenced object")["id"]

    pg_nodes = {
        ("Source", src_id): {
            "id": src_id, "url": src_url, "sourceKind": "document",
            "contentHash": "",
        },
        ("Object", obj): {"id": obj, "name": "cold referenced object"},
    }
    _install_fake_pg(monkeypatch, sdk, pg_nodes)
    _evict_from_falkor(sdk, [obj])

    sdk.link_entities(
        "references", src_url, obj, entity_label="Object")

    direct = [
        e for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
        and e.get("edge_type") == "references"
    ]
    assert direct, "no DirectEdgeCreated emitted for the cold provenance link"
    assert any(
        e.get("src") == src_id
        and e.get("tgt") == obj
        and e.get("source_label") == "Source"
        and e.get("target_label") == "Object"
        for e in direct
    ), direct

    # Genuinely missing target stays a no-op (no phantom record).
    before = len(_journal_events(sdk))
    sdk.link_entities(
        "references", src_url, "missing-17511", entity_label="Object")
    assert len(_journal_events(sdk)) == before

    # An unregistered source is not record-resolvable, so no phantom record
    # carrier is emitted for it (the record relation would land zero rows).
    sdk.link_entities(
        "references", "https://17511.test/unregistered", obj,
        entity_label="Object")
    assert len(_journal_events(sdk)) == before

    # Derivation link: the cold record carrier carries source_version and a
    # journal rebuild re-applies it as the edge's sourceVersion anchor.
    evt = sdk._create_event("cold referenced event", "meeting")["id"]
    pg_nodes[("Event", evt)] = {
        "id": evt, "eventId": evt, "eventKind": "meeting",
        "name": "cold referenced event",
    }
    pg_nodes[("Source", src_id)]["contentHash"] = "h-cold-17511"
    _evict_from_falkor(sdk, [evt])
    sdk.link_entities(
        "references", src_url, evt, entity_label="Event")
    derived = [
        e for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
        and e.get("edge_type") == "references"
        and e.get("tgt") == evt
    ]
    assert derived and derived[-1].get("source_version") == "h-cold-17511", derived
    sdk._get_proj().rebuild_all(
        os.path.dirname(sdk._event_log_path), confirm_destructive=True)
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source)-[r:references]->(e:Event {id:$id}) "
        "RETURN r.sourceVersion",
        params={"id": evt},
    ).result_set
    assert rows and rows[0][0] == "h-cold-17511", rows

    # An edge already journaled bare must stay unanchored after the cold
    # derivation re-link replays (ON CREATE semantics on both routes).
    bare_evt = sdk._create_event("bare referenced event", "meeting")["id"]
    sdk.link_entities("references", src_url, bare_evt)
    pg_nodes[("Event", bare_evt)] = {
        "id": bare_evt, "eventId": bare_evt, "eventKind": "meeting",
        "name": "bare referenced event",
    }
    _evict_from_falkor(sdk, [bare_evt])
    sdk.link_entities("references", src_url, bare_evt, entity_label="Event")
    sdk._get_proj().rebuild_all(
        os.path.dirname(sdk._event_log_path), confirm_destructive=True)
    bare_rows = sdk._get_proj().g.query(
        "MATCH (s:Source)-[r:references]->(e:Event {id:$id}) "
        "RETURN r.sourceVersion",
        params={"id": bare_evt},
    ).result_set
    assert bare_rows and bare_rows[0][0] is None, bare_rows


# ── 3. Choice sets on cold endpoints via the record fallback ───────────────


class _FakeRecordStore:
    def __init__(self):
        self.nodes: dict[tuple[str, str], dict] = {}
        self.has_member: dict[str, set[str]] = {}

    def cursor(self):
        return _FakeRecordCursor(self)


class _FakeRecordCursor:
    def __init__(self, store: _FakeRecordStore):
        self._store = store
        self._rows: list = []

    def execute(self, sql: str, params=()):
        self._rows = []
        if "SELECT DISTINCT src_key FROM public.relation" in sql:
            org_id, graph_id, wanted = params
            assert org_id == "org-1" and graph_id == "graph-1"
            for src, members in self._store.has_member.items():
                if src in wanted and members:
                    self._rows.append((src,))

    def fetchall(self):
        return list(self._rows)

    def close(self):
        return None


def test_cold_choice_set_add_and_browse_use_record_fallback(
    journal_sdk, monkeypatch,
):
    """Cold Decision Event source resolves from the record; browse sees the set."""
    sdk = journal_sdk
    decision = sdk._create_event("cold choice decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Option A cold", objectKind="core:Object", status="draft"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Option B cold", objectKind="core:Object", status="draft"
    )["node"]["id"]
    opt_c = sdk.create_entity(
        "object", "Option C hot", objectKind="core:Object", status="draft"
    )["node"]["id"]

    created = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source=decision, members=[opt_a, opt_b],
    )
    assert created["ok"], created
    set_id = created["set_id"]

    store = _FakeRecordStore()
    store.nodes[("Event", decision)] = {
        "id": decision, "eventId": decision, "eventKind": "decision",
        "name": "cold choice decision",
    }
    store.nodes[("Object", opt_a)] = {
        "id": opt_a, "name": "Option A cold", "objectKind": "core:Object",
        "status": "draft",
    }
    store.nodes[("Object", opt_b)] = {
        "id": opt_b, "name": "Option B cold", "objectKind": "core:Object",
        "status": "draft",
    }
    store.has_member[decision] = {opt_a, opt_b}

    fake_conn = _FakeConn()
    fake_conn.cursor = lambda: _FakeRecordCursor(store)

    @contextlib.contextmanager
    def _fake_scope(_proj):
        yield (fake_conn, "org-1", "graph-1")

    monkeypatch.setattr(choice_sets, "_pg_record_scope_for_proj", _fake_scope)
    monkeypatch.setattr(rp, "scope_connection",
                        lambda conn, org_id: conn.cursor())

    def _fake_read_nodes_batch(conn, *, org_id, graph_id, label, keys, **kw):
        return {
            key: dict(props)
            for (lbl, key), props in store.nodes.items()
            if lbl == label and key in set(keys)
        }

    monkeypatch.setattr(
        record_serve, "read_nodes_batch", _fake_read_nodes_batch)

    # Evict the cold Decision Event + existing options from FalkorDB.
    _evict_from_falkor(sdk, [decision, opt_a, opt_b])

    # Read path: browse must still see the cold set.
    browsed = sdk._choice_set_read(read="browse")
    assert browsed["ok"], browsed
    assert set_id in browsed["receipt"], browsed["receipt"]

    # Write path: add a 5th option (hot member) to the cold Decision Event.
    added = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source=decision, members=[opt_c],
    )
    assert added["ok"], added
    assert added.get("set_id") == set_id
    assert "source unresolved" not in added.get("receipt", "")

    direct = [
        e for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
        and e.get("edge_type") == "hasMember"
        and e.get("src") == decision
        and e.get("tgt") == opt_c
    ]
    assert direct, "cold-source hasMember edge was not record-carried"

    # graph_overview(section="choices") routes through the same browse read.
    overview = sdk.graph_overview(section="choices")
    assert overview["ok"], overview
    assert set_id in overview["receipt"], overview["receipt"]


@pytest.mark.parametrize("word", ["hasMember", "mutuallyExclusive", "hasPart"])
@pytest.mark.parametrize("evict", ["member", "source", "after"])
def test_cold_choice_batch_retry(journal_sdk, word, evict):
    sdk = journal_sdk
    kind = "core:WorkItem" if word == "hasPart" else "core:Object"
    source, member = [sdk.create_entity("object", name, objectKind=kind)["node"]["id"]
                      for name in ("Oak", "Gamma")]
    bundle = {"choice_sets": [{"source": source, "word": word, "members": [member]}]}
    if evict == "after":
        first = sdk.write_knowledge_batch(bundle)
    _evict_from_falkor(sdk, [source if evict == "source" else member])
    sdk._mark_cache_skipped_write()
    if evict != "after":
        first = sdk.write_knowledge_batch(bundle)
    before = _journal_events(sdk)
    assert sdk.write_knowledge_batch(bundle)["batch_id"] == first["batch_id"]
    assert _journal_events(sdk) == before
    assert sdk._create_structural_edge_with_denial(source, member, "hasMember")
    before = _journal_events(sdk)
    assert sdk.write_knowledge_batch(bundle)["batch_id"] == first["batch_id"]
    sdk._get_proj().rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    assert sdk.write_knowledge_batch(bundle)["batch_id"] == first["batch_id"]
    assert _journal_events(sdk) == before


_DENIAL = CacheFoldDenial("graph_storage", 200, 150, 100, False, "test")


def _choice_snapshot(sdk):
    graph = sdk._get_proj().g
    nodes = graph.ro_query("MATCH (n) RETURN id(n), properties(n) ORDER BY id(n)")
    edges = graph.ro_query(
        "MATCH (a)-[r]->(b) RETURN id(r), id(a), id(b), type(r), properties(r) ORDER BY id(r)")
    return _journal_events(sdk), nodes.result_set, edges.result_set


def _recycle_cached_object(sdk, b):
    graph = sdk._get_proj().g
    with _live_write_scope("test_recycle_member"):
        props = graph.ro_query("MATCH (b:Object {id:$id}) RETURN properties(b)",
                               params={"id": b}).result_set[0][0]
        graph.query("MATCH (b:Object {id:$id}) DETACH DELETE b", params={"id": b})
        graph.query("CREATE (b:Object) SET b = $props", params={"props": props})


@pytest.mark.parametrize("rebuild,unrelated", [(False, True), (True, False), (True, True)])
def test_unrelated_denial_cannot_revive_replaced_member(journal_sdk, rebuild, unrelated):
    from tortoise.exceptions import BundleValidationError

    sdk = journal_sdk
    a, b, c, d = [sdk.create_entity("object", name, objectKind="core:Object")["node"]["id"]
                  for name in ("Oak", "Pine", "Maple", "Birch")]
    original = {"entities": [{"type": "event", "ref": "u", "name": "Fresh",
                              "eventKind": "occurrence"}],
                "choice_sets": [{"source": a, "word": "hasMember", "members": [b, "u"]}]}
    with cache_fold_denial_scope(_DENIAL if rebuild else None):
        sdk.write_knowledge_batch(original)
    if rebuild:
        sdk._get_proj().rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
    if unrelated:
        with cache_fold_denial_scope(_DENIAL):
            sdk.write_knowledge_batch({"choice_sets": [
                {"source": c, "word": "hasMember", "members": [d]}]})
    _recycle_cached_object(sdk, b)
    before = _choice_snapshot(sdk)
    with pytest.raises(BundleValidationError):
        sdk.write_knowledge_batch(original)
    assert _choice_snapshot(sdk) == before


@pytest.mark.parametrize("case", ["hot_first", "denied_first", "plain", "replaced"])
def test_choice_projection_is_per_binding(journal_sdk, case):
    from tortoise.exceptions import BundleValidationError

    sdk = journal_sdk
    a, b, c = [sdk.create_entity("object", name, objectKind="core:Object")["node"]["id"]
               for name in ("Oak", "Pine", "Maple")]
    one = {"choice_sets": [{"source": a, "word": "hasMember", "members": [b]}]}
    both = {"choice_sets": [{"source": a, "word": "hasMember", "members": [b, c]}]}
    if case == "hot_first":
        sdk.write_knowledge_batch(one)
    denied = both if case == "hot_first" else one
    with cache_fold_denial_scope(_DENIAL):
        first = sdk.write_knowledge_batch(denied)
    graph = sdk._get_proj().g
    if case == "replaced":
        birth = graph.ro_query("MATCH (n:Object {id:$id}) RETURN n.createdAt",
                               params={"id": b}).result_set[0][0]
        assert sdk.delete_knowledge(b)
        new = sdk.create_entity("object", "Replacement", _server_id=b, createdAt=birth,
                                objectKind="core:Object")
        assert new["node"]["createdAt"] == birth
    if case == "plain":
        assert sdk.manage_choices(operation="add", source=a, word="hasMember", members=[b, c])["ok"]
        # A live member may be a no-op for manage_choices. Exercise an
        # explicit plain edge upsert as well.
        assert sdk._create_structural_edge_with_denial(a, b, "hasMember")
    elif case != "hot_first":
        sdk.write_knowledge_batch(both)
    assert graph.ro_query("MATCH (:Object {id:$a})-[r:hasMember]->(:Object {id:$b}) RETURN count(r)",
                          params={"a": a, "b": b}).result_set == [[1]]
    before = _choice_snapshot(sdk)
    if case == "replaced":
        with pytest.raises(BundleValidationError):
            sdk.write_knowledge_batch(denied)
    else:
        assert sdk.write_knowledge_batch(denied)["batch_id"] == first["batch_id"]
    assert _choice_snapshot(sdk) == before
    for expand in (False, True):
        profile = sdk.explore_connections(a, hops=2, include_content=expand)
        assert "unprojectedMembers" not in json.dumps(profile, default=str)

    if case != "replaced":
        proj = sdk._get_proj()
        proj.rebuild_all(str(Path(sdk._event_log_path).parent), confirm_destructive=True)
        before = _choice_snapshot(sdk)
        assert sdk.write_knowledge_batch(denied)["batch_id"] == first["batch_id"]
        assert _choice_snapshot(sdk) == before
        proj.rebuild(sdk._get_event_log(), confirm_destructive=True)
        before = _choice_snapshot(sdk)
        with pytest.raises(BundleValidationError):
            sdk.write_knowledge_batch(denied)
        assert _choice_snapshot(sdk) == before


def test_denied_fresh_member_keeps_original_carrier(journal_sdk):
    sdk = journal_sdk
    source = sdk.create_entity("object", "Oak", objectKind="core:Object")["node"]["id"]
    bundle = {"entities": [{"type": "event", "ref": "u", "name": "Fresh",
                            "eventKind": "occurrence"}],
              "choice_sets": [{"source": source, "word": "hasMember", "members": ["u"]}]}
    with cache_fold_denial_scope(_DENIAL):
        first = sdk.write_knowledge_batch(bundle)
    binding = next(row["choiceBinding"] for row in _journal_events(sdk) if "choiceBinding" in row)
    assert binding["unprojectedMembers"] == [binding["carrierMember"]] == [first["ids"]["refs"]["u"]]
    second = sdk.write_knowledge_batch(bundle)
    assert second["batch_id"] == first["batch_id"]
    assert second["ids"]["refs"]["u"] != first["ids"]["refs"]["u"]


@pytest.mark.parametrize("denied", [False, True])
def test_resident_choice_carrier_requires_cache_or_skipped_write(journal_sdk, denied):
    from tortoise.exceptions import BundleValidationError

    sdk = journal_sdk
    source, member = [sdk.create_entity("object", name, objectKind="core:Object")["node"]["id"]
                      for name in ("Oak", "Gamma")]
    bundle = {"choice_sets": [{"source": source, "word": "hasMember", "members": [member]}]}
    with cache_fold_denial_scope(_DENIAL if denied else None):
        first = sdk.write_knowledge_batch(bundle)
    graph = sdk._get_proj().g
    with _live_write_scope("test_resident_carrier"):
        if not denied:
            graph.query("MATCH ()-[r:hasMember]->() DELETE r")
        assert graph.ro_query("MATCH (:Object)-[r:hasMember]->() RETURN count(r)").result_set == [[0]]
        assert graph.ro_query("MATCH (o:Object) RETURN count(o)").result_set == [[2]]
        before = _journal_events(sdk)
        if denied:
            assert sdk.write_knowledge_batch(bundle)["batch_id"] == first["batch_id"]
        else:
            with pytest.raises(BundleValidationError):
                sdk.write_knowledge_batch(bundle)
            # A new quota verdict cannot explain a previously deleted edge.
            with cache_fold_denial_scope(_DENIAL), pytest.raises(BundleValidationError):
                sdk.write_knowledge_batch(bundle)
        assert _journal_events(sdk) == before


@pytest.mark.parametrize("as_source", [True, False])
def test_legacy_event_choice_carrier(journal_sdk, as_source):
    sdk = journal_sdk
    graph = sdk._get_proj().g
    event = sdk._create_event("Meeting", "meeting")["id"]
    obj = sdk.create_entity("object", "Oak", objectKind="core:Object")["node"]["id"]
    with _live_write_scope("test_legacy_event"):
        graph.query("MATCH (e:Event) SET e.eventId=$key REMOVE e.id", params={"key": event})
    source, member = (event, obj) if as_source else (obj, event)
    bundle = {"choice_sets": [{"source": source, "word": "hasMember", "members": [member]}]}
    first = sdk.write_knowledge_batch(bundle)
    before = _journal_events(sdk)
    token, = [e["carrierToken"] for e in before if e.get("carrierToken")]
    assert sdk.write_knowledge_batch(bundle)["batch_id"] == first["batch_id"]
    assert _journal_events(sdk) == before
    assert sdk._create_structural_edge_with_denial(source, member, "hasMember", carrier_token=token)
    assert graph.ro_query(
        "MATCH (s)-[r:hasMember]->(m) RETURN coalesce(s.id,s.eventId), "
        "coalesce(m.id,m.eventId), r.carrierTokens").result_set == [[source, member, [token]]]


@pytest.mark.parametrize("deleted", ["edge", "member", "source", "same_birth"])
def test_cold_choice_replay_rejects_replaced_carrier(journal_sdk, deleted):
    from tortoise.exceptions import BundleValidationError

    sdk = journal_sdk
    source, member, extra = [sdk.create_entity("object", name, objectKind="core:Object")["node"]["id"]
                             for name in ("Oak", "Gamma", "Pine")]
    item = {"source": source, "word": "hasMember", "members": [member]}
    # Keep another carrier alive across an edge-only deletion so the set
    # remains addressable without minting a second set for the same word.
    original = {"choice_sets": [dict(item, members=[member, extra])]}
    other = {"choice_sets": [item]}
    sdk.write_knowledge_batch(original)
    key = source if deleted == "source" else member
    if deleted == "edge":
        sdk._delete_structural_edge(source, member, "hasMember")
    else:
        birth = sdk._get_proj().g.ro_query(
            "MATCH (n:Object {id:$key}) RETURN n.createdAt", params={"key": key}).result_set[0][0]
        _evict_from_falkor(sdk, [key])
        sdk._mark_cache_skipped_write()
        assert sdk.delete_knowledge(key)
        replacement = sdk.create_entity("object", "Replacement", _server_id=key,
                                        objectKind="core:Object",
                                        **({"createdAt": birth} if deleted == "same_birth" else {}))
        if deleted == "same_birth":
            assert birth and replacement["node"]["createdAt"] == birth
        assert replacement["node"]["id"] == key
    _evict_from_falkor(sdk, [key])
    sdk._mark_cache_skipped_write()
    second = sdk.write_knowledge_batch(other)

    before = _choice_snapshot(sdk)
    assert sdk.write_knowledge_batch(other)["batch_id"] == second["batch_id"]
    assert _choice_snapshot(sdk) == before
    with pytest.raises(BundleValidationError) as exc:
        sdk.write_knowledge_batch(original)
    assert "resolve unambiguously" in str(exc.value.violations)
    assert _choice_snapshot(sdk) == before


def test_cold_choice_set_jsonl_fallback(journal_sdk):
    """Journal-only cold choice sets resolve via the JSONL truth snapshot."""
    sdk = journal_sdk
    decision = sdk._create_event("jsonl cold decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "JSONL Option A", objectKind="core:Object",
        status="draft",
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "JSONL Option B", objectKind="core:Object",
        status="draft",
    )["node"]["id"]
    opt_c = sdk.create_entity(
        "object", "JSONL Option C", objectKind="core:Object",
        status="draft",
    )["node"]["id"]
    created = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source=decision, members=[opt_a, opt_b],
    )
    assert created["ok"], created
    set_id = created["set_id"]

    _evict_from_falkor(sdk, [decision, opt_a, opt_b])
    sdk._mark_cache_skipped_write()

    browsed = sdk._choice_set_read(read="browse")
    assert browsed["ok"], browsed
    assert set_id in browsed["receipt"], browsed["receipt"]

    added = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source="jsonl cold decision", members=[opt_c],
    )
    assert added["ok"], added
    assert added.get("set_id") == set_id
    assert "source unresolved" not in added.get("receipt", "")

    # Snake-case kind props in the journal must still drive grammar checks.
    market = sdk.create_entity(
        "object", "JSONL Market", object_kind="market",
    )["node"]["id"]
    _evict_from_falkor(sdk, [market])
    charged = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source="JSONL Market", members=[opt_c],
    )
    assert not charged["ok"], charged
    assert "market source charged" in charged.get("receipt", "")

    # A snake-case organisation anchor still resolves when cold.
    anchor = sdk.create_entity(
        "subject", "JSONL Anchor", subject_kind="organization",
    )["node"]["id"]
    _evict_from_falkor(sdk, [anchor])
    anchor_set = sdk._choice_set_write(
        operation="add", word="hasMember",
        members=["JSONL Option C"],
    )
    assert anchor_set["ok"], anchor_set


def test_cold_membership_edge_failure_emits_no_journal(
    journal_sdk, monkeypatch,
):
    """A failed cold hasMember carrier raises before SetCreated/MemberAdded."""
    sdk = journal_sdk
    decision = sdk._create_event("cold failure decision", "decision")["id"]
    opt = sdk.create_entity(
        "object", "Cold failure option", objectKind="core:Object",
        status="draft",
    )["node"]["id"]
    pg_nodes = {
        ("Event", decision): {
            "id": decision, "eventId": decision, "eventKind": "decision",
            "name": "cold failure decision",
        },
        ("Object", opt): {
            "id": opt, "name": "Cold failure option",
            "objectKind": "core:Object", "status": "draft",
        },
    }

    @contextlib.contextmanager
    def _fake_choice_scope(_proj):
        yield (_FakeConn(pg_nodes), "org-1", "graph-1")

    monkeypatch.setattr(
        choice_sets, "_pg_record_scope_for_proj", _fake_choice_scope)

    def _fake_read_nodes_batch(conn, *, org_id, graph_id, label, keys, **kw):
        return {
            key: dict(props)
            for (lbl, key), props in pg_nodes.items()
            if lbl == label and key in set(keys)
        }

    monkeypatch.setattr(
        record_serve, "read_nodes_batch", _fake_read_nodes_batch)
    _evict_from_falkor(sdk, [decision])
    monkeypatch.setattr(
        sdk, "_create_structural_edge_with_denial",
        lambda *args, **kwargs: False,
    )
    before = len(_journal_events(sdk))
    with pytest.raises(RuntimeError, match="did not land"):
        sdk._choice_set_write(
            operation="add", word="mutuallyExclusive",
            source=decision, members=[opt],
        )
    new_types = [e.get("type") for e in _journal_events(sdk)[before:]]
    assert "SetCreated" not in new_types, new_types
    assert "MemberAdded" not in new_types, new_types


def test_preexisting_member_edge_not_deleted_by_rollback(
    journal_sdk, monkeypatch,
):
    """A pre-existing retired carrier edge survives a later member failure."""
    sdk = journal_sdk
    decision = sdk._create_event("cold preexisting decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Preexisting A", objectKind="core:Object", status="draft",
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Preexisting B", objectKind="core:Object", status="draft",
    )["node"]["id"]
    pg_nodes = {
        ("Event", decision): {
            "id": decision, "eventId": decision, "eventKind": "decision",
            "name": "cold preexisting decision",
        },
        ("Object", opt_a): {
            "id": opt_a, "name": "Preexisting A",
            "objectKind": "core:Object", "status": "draft",
        },
        ("Object", opt_b): {
            "id": opt_b, "name": "Preexisting B",
            "objectKind": "core:Object", "status": "draft",
        },
    }

    @contextlib.contextmanager
    def _fake_choice_scope(_proj):
        yield (_FakeConn(pg_nodes), "org-1", "graph-1")

    monkeypatch.setattr(
        choice_sets, "_pg_record_scope_for_proj", _fake_choice_scope)

    def _fake_read_nodes_batch(conn, *, org_id, graph_id, label, keys, **kw):
        return {
            key: dict(props)
            for (lbl, key), props in pg_nodes.items()
            if lbl == label and key in set(keys)
        }

    monkeypatch.setattr(
        record_serve, "read_nodes_batch", _fake_read_nodes_batch)
    sdk._emit_event(
        "DirectEdgeCreated",
        id=f"{decision}->{opt_a}:hasMember",
        src=decision, tgt=opt_a, edge_type="hasMember",
        source_label="Event", target_label="Object",
    )
    sdk._mark_cache_skipped_write()
    _evict_from_falkor(sdk, [decision])
    real_fallback = sdk._create_structural_edge_with_denial
    calls = 0

    def _flaky_fallback(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            return False
        return real_fallback(*args, **kwargs)

    monkeypatch.setattr(
        sdk, "_create_structural_edge_with_denial", _flaky_fallback)
    before = len(_journal_events(sdk))
    with pytest.raises(RuntimeError, match="did not land"):
        sdk._choice_set_write(
            operation="add", word="mutuallyExclusive",
            source=decision, members=[opt_a, opt_b],
        )
    new_events = _journal_events(sdk)[before:]
    assert not any(
        e.get("type") == "DirectEdgeDeleted"
        and e.get("tgt") == opt_a
        for e in new_events
    ), new_events


def test_jsonl_selected_count_discards_merged_sources(journal_sdk):
    """PointsMerged removes the merged-away point from the selectedIn count."""
    sdk = journal_sdk
    evt = sdk._create_event("jsonl concluded decision", "decision")["id"]
    option = sdk._create_point("statement", "merged option")["id"]
    sdk.link_entities("selectedIn", option, evt)
    sdk._mark_cache_skipped_write()
    assert sdk._selected_count_in_record(evt) == 1
    sdk._emit_event("PointsMerged", id=option, merge_ids=[option])
    assert sdk._selected_count_in_record(evt) == 0


def test_partial_member_edges_roll_back_before_journal(
    journal_sdk, monkeypatch,
):
    """A failure on a later member edge removes earlier carriers too."""
    sdk = journal_sdk
    decision = sdk._create_event("cold partial decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Partial A", objectKind="core:Object", status="draft",
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Partial B", objectKind="core:Object", status="draft",
    )["node"]["id"]
    pg_nodes = {
        ("Event", decision): {
            "id": decision, "eventId": decision, "eventKind": "decision",
            "name": "cold partial decision",
        },
        ("Object", opt_a): {
            "id": opt_a, "name": "Partial A",
            "objectKind": "core:Object", "status": "draft",
        },
        ("Object", opt_b): {
            "id": opt_b, "name": "Partial B",
            "objectKind": "core:Object", "status": "draft",
        },
    }

    @contextlib.contextmanager
    def _fake_choice_scope(_proj):
        yield (_FakeConn(pg_nodes), "org-1", "graph-1")

    monkeypatch.setattr(
        choice_sets, "_pg_record_scope_for_proj", _fake_choice_scope)

    def _fake_read_nodes_batch(conn, *, org_id, graph_id, label, keys, **kw):
        return {
            key: dict(props)
            for (lbl, key), props in pg_nodes.items()
            if lbl == label and key in set(keys)
        }

    monkeypatch.setattr(
        record_serve, "read_nodes_batch", _fake_read_nodes_batch)
    _evict_from_falkor(sdk, [decision])
    real_fallback = sdk._create_structural_edge_with_denial
    calls = 0

    def _flaky_fallback(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            return False
        return real_fallback(*args, **kwargs)

    monkeypatch.setattr(
        sdk, "_create_structural_edge_with_denial", _flaky_fallback)
    before = len(_journal_events(sdk))
    with pytest.raises(RuntimeError, match="did not land"):
        sdk._choice_set_write(
            operation="add", word="mutuallyExclusive",
            source=decision, members=[opt_a, opt_b],
        )
    new_events = _journal_events(sdk)[before:]
    new_types = [e.get("type") for e in new_events]
    assert "SetCreated" not in new_types, new_types
    assert "MemberAdded" not in new_types, new_types
    assert any(
        e.get("type") == "DirectEdgeDeleted"
        and e.get("edge_type") == "hasMember"
        and e.get("src") == decision and e.get("tgt") == opt_a
        for e in new_events
    ), new_events
    assert not sdk._has_edge_in_record(decision, opt_a, "hasMember")
    snapshot = sdk._journal_truth_snapshot()
    assert not any(
        e.get("rel") == "hasMember" and e.get("src") == decision
        and e.get("tgt") == opt_a
        for e in snapshot["edges"]
    ), snapshot["edges"]


def test_member_journal_failure_keeps_committed_carrier_and_retry_succeeds(
    journal_sdk, monkeypatch,
):
    """A mid-loop MemberAdded failure rolls back only uncommitted carriers."""
    sdk = journal_sdk
    decision = sdk._create_event("journal failure decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Journal A", objectKind="core:Object", status="draft",
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Journal B", objectKind="core:Object", status="draft",
    )["node"]["id"]

    real_emit = choice_sets._emit_journal
    member_added = 0

    def _flaky_emit(inner_sdk, kind, set_id, **fields):
        nonlocal member_added
        if kind == choice_sets.MEMBER_ADDED:
            member_added += 1
            if member_added == 2:
                raise RuntimeError("second MemberAdded failed")
        return real_emit(inner_sdk, kind, set_id, **fields)

    monkeypatch.setattr(choice_sets, "_emit_journal", _flaky_emit)
    before = len(_journal_events(sdk))
    with pytest.raises(RuntimeError, match="second MemberAdded failed"):
        sdk._choice_set_write(
            operation="add", word="mutuallyExclusive",
            source=decision, members=[opt_a, opt_b],
        )
    new_events = _journal_events(sdk)[before:]
    added_members = [
        e.get("member") for e in new_events if e.get("type") == "MemberAdded"
    ]
    assert added_members == [opt_a], new_events
    assert not any(
        e.get("type") == "DirectEdgeDeleted" and e.get("tgt") == opt_a
        for e in new_events
    ), new_events
    assert any(
        e.get("type") == "DirectEdgeDeleted" and e.get("tgt") == opt_b
        for e in new_events
    ), new_events

    proj = sdk._get_proj()

    def _has_member_edge(member: str) -> bool:
        rows = proj.g.ro_query(
            "MATCH (s)-[:hasMember]->(m) "
            "WHERE coalesce(s.id, s.eventId) = $s "
            "AND coalesce(m.id, m.eventId) = $m "
            "RETURN count(*) > 0",
            params={"s": decision, "m": member},
        ).result_set
        return bool(rows and rows[0] and rows[0][0])

    assert _has_member_edge(opt_a)
    assert not _has_member_edge(opt_b)

    monkeypatch.setattr(choice_sets, "_emit_journal", real_emit)
    retried = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source=decision, members=[opt_a, opt_b],
    )
    assert retried["ok"] is True, retried
    assert "set reused" in retried["receipt"], retried
    assert _has_member_edge(opt_a)
    assert _has_member_edge(opt_b)


# ── Real Postgres record integration leg ───────────────────────────────────


def test_postgres_record_cold_doors_round_trip(tmp_path, monkeypatch):
    """Real Postgres record: all three cold doors commit durable rows."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")
    from contextlib import closing

    from tests.test_9078_record_written_by_production_path import (
        _app_role_dsn,
        _ensure_record_schema,
        _new_tenant,
        _seed_tenant,
    )
    from tortoise import record_writer
    from tortoise.record_writer import use_record_tenant

    tenant = _new_tenant()
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)

    monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))
    monkeypatch.setenv("TORTOISE_RECORD_SERVE", "record")
    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "mirror")
    clear_cache_fold_denial()
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "test_17511_pg.db"),
        event_log_path=str(events / "events.jsonl"),
        graph_name="test_17511_" + tenant[1].replace("-", "_"),
    )
    try:
        with use_record_tenant(*tenant):
            point = sdk._create_point("statement", "cold pg claim")["id"]
            obj = sdk.create_entity(
                "object", "cold pg plan", objectKind="core:plan",
                status="draft",
            )["node"]["id"]
            evt = sdk._create_event("cold pg decision", "decision")["id"]
            meeting = sdk._create_event("cold pg meeting", "meeting")["id"]
            anchor = sdk.create_entity(
                "subject", "PG Anchor", subjectKind="organization",
            )["node"]["id"]
            source = sdk.register_source(
                "https://17511.test/pg", sourceKind="document")
            src_url = source["url"]
            src_id = sdk._get_proj().g.query(
                "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1",
                params={"url": src_url},
            ).result_set[0][0]
            opt_a = sdk.create_entity(
                "object", "PG Option A", objectKind="core:Object",
                status="draft",
            )["node"]["id"]
            opt_b = sdk.create_entity(
                "object", "PG Option B", objectKind="core:Object",
                status="draft",
            )["node"]["id"]
            opt_c = sdk.create_entity(
                "object", "PG Option C", objectKind="core:Object",
                status="draft",
            )["node"]["id"]
            created = sdk._choice_set_write(
                operation="add", word="mutuallyExclusive",
                source=evt, members=[opt_a, opt_b],
            )
            assert created["ok"], created
            set_id = created["set_id"]

            # Evict every cold endpoint from FalkorDB; record still holds them.
            _evict_from_falkor(sdk, [
                point, obj, evt, meeting, anchor, opt_a, opt_b,
            ])
            sdk._mark_cache_skipped_write()

            # Door 1: update_knowledge on cold Point / Object / Event.
            rev = sdk.update_knowledge(point, content="revised pg claim")
            assert rev.get("content") == "revised pg claim", rev
            st = sdk.update_knowledge(point, status="live")
            assert st.get("status") == "live", st
            obj_st = sdk.update_knowledge(obj, status="live")
            assert obj_st.get("status") == "live", obj_st
            evt_end = sdk.update_knowledge(
                meeting, endedAt="2026-12-27T00:00:00Z")
            assert evt_end.get("endedAt") == "2026-12-27T00:00:00Z", evt_end

            # Door 2: provenance references with entity_label on a cold target.
            sdk.link_entities(
                "references", src_url, obj, entity_label="Object")

            # Door 3: cold choice set browse + add on a cold Decision Event.
            browsed = sdk._choice_set_read(read="browse")
            assert browsed["ok"] and set_id in browsed["receipt"], browsed
            added = sdk._choice_set_write(
                operation="add", word="mutuallyExclusive",
                source="cold pg decision", members=[opt_c],
            )
            assert added["ok"], added
            assert "source unresolved" not in added.get("receipt", "")
            overview = sdk.graph_overview(section="choices")
            assert overview["ok"] and set_id in overview["receipt"], overview
            anchor_set = sdk._choice_set_write(
                operation="add", word="hasMember",
                members=["PG Option A"],
            )
            assert anchor_set["ok"], anchor_set

            # Two batches can independently bind the same cold relation.
            item = {"source": anchor, "word": "hasMember", "members": [opt_b]}
            one = {"choice_sets": [item]}
            both = {"choice_sets": [dict(item, members=[opt_b, opt_c])]}
            first = sdk.write_knowledge_batch(one)
            second = sdk.write_knowledge_batch(both)
            assert sdk._create_structural_edge_with_denial(anchor, opt_b, "hasMember")
            before = _journal_events(sdk)
            assert sdk.write_knowledge_batch(one)["batch_id"] == first["batch_id"]
            assert sdk.write_knowledge_batch(both)["batch_id"] == second["batch_id"]
            assert _journal_events(sdk) == before

            # Record-backed GraphEvents keep the original skip metadata.
            # A complete projection must nevertheless require the resident token.
            from tortoise.cache_projection import read_record_view
            from tortoise.exceptions import BundleValidationError
            from tortoise.residency import declare_residency, read_declaration

            monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "record_read")
            src, dst = [sdk.create_entity("object", name, objectKind="core:Object")["node"]["id"]
                        for name in ("Record Oak", "Record Pine")]
            denied = {"choice_sets": [{"source": src, "word": "hasMember", "members": [dst]}]}
            with cache_fold_denial_scope(_DENIAL):
                receipt = sdk.write_knowledge_batch(denied)
            proj = sdk._get_proj()
            # A second eviction revises coverage without completing the cache.
            assert read_declaration(proj.g).partial
            with _live_write_scope("test_partial_redeclaration"):
                declare_residency(proj.g, read_declaration(proj.g))
            before = _choice_snapshot(sdk)
            assert sdk.write_knowledge_batch(denied)["batch_id"] == receipt["batch_id"]
            assert _choice_snapshot(sdk) == before
            with closing(psycopg2.connect(_app_role_dsn(dsn))) as app:
                view = read_record_view(app, org_id=tenant[0], graph_id=tenant[1])
                proj.rebuild_from_record(view, confirm_destructive=True)
            assert not read_declaration(proj.g).partial
            before = _choice_snapshot(sdk)
            assert sdk.write_knowledge_batch(denied)["batch_id"] == receipt["batch_id"]
            assert _choice_snapshot(sdk) == before
            _recycle_cached_object(sdk, dst)
            for unrelated in (False, True):
                if unrelated:
                    with cache_fold_denial_scope(_DENIAL):
                        sdk.write_knowledge_batch({"choice_sets": [
                            {"source": opt_a, "word": "hasMember", "members": [opt_c]}]})
                    assert read_declaration(proj.g).partial
                before = _choice_snapshot(sdk)
                with pytest.raises(BundleValidationError):
                    sdk.write_knowledge_batch(denied)
                assert _choice_snapshot(sdk) == before

        with closing(psycopg2.connect(dsn)) as check, check.cursor() as cur:
            cur.execute(
                "SELECT content FROM public.point "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (*tenant, point),
            )
            assert cur.fetchone()[0] == "revised pg claim"
            cur.execute(
                "SELECT 1 FROM public.object "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (*tenant, obj),
            )
            assert cur.fetchone() is not None
            cur.execute(
                "SELECT event_type, payload FROM public.journal_event "
                "WHERE org_id = %s AND graph_id = %s "
                "AND event_type = 'EntityMutated' AND payload ->> 'id' = %s",
                (*tenant, obj),
            )
            obj_events = cur.fetchall()
            assert any(
                (payload.get("state") or {}).get("status") == "live"
                for _type, payload in obj_events
            ), obj_events
            cur.execute(
                "SELECT status FROM public.point "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (*tenant, point),
            )
            assert cur.fetchone()[0] == "live"
            cur.execute(
                "SELECT updated_at FROM public.point "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (*tenant, point),
            )
            assert cur.fetchone()[0] is not None
            cur.execute(
                "SELECT ended_at FROM public.event "
                "WHERE org_id = %s AND graph_id = %s AND node_key = %s",
                (*tenant, meeting),
            )
            event_row = cur.fetchone()
            assert event_row is not None
            assert event_row[0] == "2026-12-27T00:00:00Z", event_row
            cur.execute(
                "SELECT rel_type, src_key, tgt_key FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s AND rel_type IN "
                "('references','hasMember')",
                (*tenant,),
            )
            rels = set(cur.fetchall())
            assert ("references", src_id, obj) in rels, rels
            assert ("hasMember", evt, opt_a) in rels, rels
            assert ("hasMember", evt, opt_b) in rels, rels
            assert ("hasMember", evt, opt_c) in rels, rels
            assert ("hasMember", anchor, opt_a) in rels, rels
            # Exercise a nonempty plain props tail too. An empty tail is
            # already contained by every object and hides a NULL append.
            plain, = rp._relation_upsert_statement(
                *tenant, rp.RelationUpsert(attrs=("note",)),
                {"src": anchor, "tgt": opt_b, "edge_type": "hasMember",
                 "source_label": "Subject", "target_label": "Object", "note": "plain"},
                {"relation": frozenset()}, {})
            cur.execute(plain.sql, plain.params)
            cur.execute(
                "SELECT props FROM public.relation WHERE org_id=%s AND graph_id=%s "
                "AND src_key=%s AND tgt_key=%s AND rel_type='hasMember'",
                (*tenant, anchor, opt_b))
            props = cur.fetchone()[0]
            assert props["note"] == "plain" and len(set(props["carrierTokens"])) == 2
    finally:
        sdk.close()
        clear_cache_fold_denial()
