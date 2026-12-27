"""#17511 — cold/evicted endpoint writes must not silently no-op.

Covers the four cold-endpoint paths recorded on the issue:

1. ``update_knowledge`` (``_update_entity``) property updates on evicted
   Objects/Events (status, endedAt) persist to the truth store.
2. Provenance ``references`` with ``entity_label`` on a cold target writes a
   record carrier instead of returning a silent no-op.
3. ``tortoise_choices(source=<cold source>, ...)`` resolves the cold source and
   ``graph_overview(section="choices")`` does not omit its cold choice set.
4. ``selectedIn`` on a cold Decision still writes its close readings.
"""
from __future__ import annotations

import json
import os
from contextlib import closing

import pytest

from tortoise.allowance_gate import clear_cache_fold_denial
from tortoise.sdk import TortoiseSDK

RECORD_DB_ENV = "TEST_RECORD_DB_URI"


def _evict_from_falkor(sdk: TortoiseSDK, ids: list[str]) -> None:
    """Delete *ids* ONLY from the derived FalkorDB cache (simulating eviction)."""
    proj = sdk._get_proj()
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


def _cold_setup(sdk: TortoiseSDK) -> dict:
    obj = sdk.create_entity(
        "object", "Cold plan object", objectKind="core:plan", status="draft"
    )["node"]["id"]
    ev = sdk._create_event("Cold decision event", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Cold option A", objectKind="core:concept", status="live"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Cold option B", objectKind="core:concept", status="live"
    )["node"]["id"]
    return {"obj": obj, "ev": ev, "opt_a": opt_a, "opt_b": opt_b}


def test_cold_property_updates_persist_and_preserve_tags(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    obj, ev = world["obj"], world["ev"]
    sdk._update_entity(obj, tags=["Keep This Tag"])
    _evict_from_falkor(sdk, [obj, ev])

    obj_res = sdk._update_entity(obj, status="live")
    assert obj_res.get("status") == "live", obj_res
    ev_stamp = "2026-12-27T12:00:00+00:00"
    ev_res = sdk._update_entity(ev, status="live", endedAt=ev_stamp)
    assert ev_res.get("endedAt") == ev_stamp, ev_res

    mutations = [
        e for e in _journal_events(sdk) if e.get("type") == "EntityMutated"
    ]
    assert any(
        e.get("label") == "Object" and e.get("id") == obj
        and (e.get("state") or {}).get("status") == "live"
        for e in mutations
    ), mutations
    assert any(
        e.get("label") == "Event" and e.get("id") == ev
        and (e.get("state") or {}).get("endedAt") == ev_stamp
        for e in mutations
    ), mutations

    rec_obj = sdk._lookup_nodes_in_record([obj], labels=("Object",)).get(obj)
    assert rec_obj is not None and rec_obj[1].get("status") == "live"
    assert rec_obj[1].get("tags") == ["Keep This Tag"]
    rec_ev = sdk._lookup_nodes_in_record([ev], labels=("Event",)).get(ev)
    assert rec_ev is not None and rec_ev[1].get("endedAt") == ev_stamp


def test_cold_provenance_references_writes_record_carrier(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    source = sdk.register_source("https://17511.test/prov-src", sourceKind="document")
    src_url = source["url"]
    src_id = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1", params={"url": src_url},
    ).result_set[0][0]
    obj = world["obj"]
    _evict_from_falkor(sdk, [src_url, src_id, obj])

    result = sdk.link_entities("references", src_url, obj, entity_label="Object")
    assert result is None
    assert sdk._has_edge_in_record(src_id, obj, "references") is True
    kinds = [
        (e.get("edge_type"), e.get("src"), e.get("tgt"))
        for e in _journal_events(sdk) if e.get("type") == "DirectEdgeCreated"
    ]
    assert ("references", src_id, obj) in kinds, kinds


def test_cold_choice_set_write_and_browse(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    dec, opt_a, opt_b = world["ev"], world["opt_a"], world["opt_b"]
    _evict_from_falkor(sdk, [dec, opt_a, opt_b])

    res = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive", source=dec,
        members=[opt_a, opt_b],
    )
    assert res.get("ok") is True, res
    assert "set created" in res.get("receipt", ""), res

    browse = sdk.graph_overview(section="choices", read="browse")
    assert browse.get("ok") is True, browse
    assert any(
        "Cold decision event" in line and "2 members" in line
        for line in browse.get("lines") or []
    ), browse

    competitors = sdk.graph_overview(
        section="choices", read="competitors", source=dec)
    assert competitors.get("ok") is True, competitors
    assert "2 competitors" in competitors.get("receipt", ""), competitors
    assert "Cold option A" in competitors.get("receipt", ""), competitors

    decision_read = sdk.graph_overview(
        section="choices", read="decision", decision=dec)
    assert decision_read.get("ok") is True, decision_read
    assert "alternatives: 2" in decision_read.get("receipt", ""), decision_read


def test_cold_choice_set_name_resolution(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    _evict_from_falkor(sdk, [world["ev"], world["opt_a"], world["opt_b"]])
    res = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive",
        source="Cold decision event",
        members=["Cold option A", "Cold option B"],
    )
    assert res.get("ok") is True, res
    assert "2 members" in res.get("receipt", ""), res


def test_cold_option_rank_and_close_reading_hydrates_from_record(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    dec, opt_a, opt_b = world["ev"], world["opt_a"], world["opt_b"]
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True
    hot_rank = sdk._rank_options(dec)
    assert {row["option_id"] for row in hot_rank["options"]} == {opt_a, opt_b}
    _evict_from_falkor(sdk, [opt_b])
    cold_rank = sdk._rank_options(dec)
    by_id = {row["option_id"]: row for row in cold_rank["options"]}
    assert set(by_id) == {opt_a, opt_b}, cold_rank
    assert by_id[opt_b]["confidence"] is not None, by_id[opt_b]
    assert by_id[opt_b]["basis"]["node"] == "scenario-committed", by_id[opt_b]
    sel = sdk.link_entities("selectedIn", opt_a, dec)
    assert sel["close_readings"]["written"] == 2, sel["close_readings"]
    assert sel["close_readings"]["provenance_unlinked"] == [], sel["close_readings"]


def test_partial_cold_option_read_decision_includes_record_menu(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    dec, opt_a, opt_b = world["ev"], world["opt_a"], world["opt_b"]
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True
    _evict_from_falkor(sdk, [opt_a])
    read = sdk.graph_overview(
        section="choices", read="decision", decision=dec)
    assert read.get("ok") is True, read
    assert "alternatives: 2" in read.get("receipt", ""), read
    assert "Cold option A" in read.get("receipt", ""), read


def test_cold_selected_in_writes_close_readings(journal_sdk):
    sdk = journal_sdk
    world = _cold_setup(sdk)
    dec, opt_a, opt_b = world["ev"], world["opt_a"], world["opt_b"]
    _evict_from_falkor(sdk, [dec, opt_a, opt_b])
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True

    sel = sdk.link_entities("selectedIn", opt_a, dec)
    assert sel["created"] is True, sel
    assert sel["close_readings"]["reason"] != "decision_not_resident", sel
    assert sel["close_readings"]["written"] == 2, sel["close_readings"]
    assert "error" not in sel["close_readings"], sel["close_readings"]
    assert sel["close_readings"]["unlinked"] == [], sel["close_readings"]
    assert sel["close_readings"]["provenance_unlinked"] == [], sel["close_readings"]

    readings = [
        e for e in _journal_events(sdk)
        if e.get("type") == "EventRecorded"
        and (e.get("event") or e).get("eventKind") == "decisionReading"
    ]
    assert len(readings) == 2, readings
    for ev in readings:
        inner = ev.get("event") or ev
        rid = inner.get("eventId") or inner.get("id")
        option = inner.get("optionId")
        assert option in (opt_a, opt_b)
        assert sdk._has_edge_in_record(rid, option, "aboutObject", force=True)


def test_cold_point_content_update_and_lifecycle_guard(journal_sdk):
    sdk = journal_sdk
    point = sdk._create_point("statement", "Invoice INV-12345 is due")["id"]
    dead = sdk._create_point("statement", "cold point retracted")["id"]
    sdk._retract_point(dead)
    _evict_from_falkor(sdk, [point, dead])

    res = sdk._update_entity(point, content="Invoice INV-99999 is due")
    assert res.get("content") == "Invoice INV-99999 is due"
    assert res.get("content_hash")
    assert res.get("search_keys") == "inv99999"
    rec = sdk._lookup_nodes_in_record([point], labels=("Point",)).get(point)
    assert rec is not None
    assert rec[1].get("content") == "Invoice INV-99999 is due"
    assert rec[1].get("updatedAt")
    assert sdk._has_unprojected_jsonl_writes() is True

    point_mutations = [
        e for e in _journal_events(sdk)
        if e.get("type") == "EntityMutated" and e.get("id") == point
    ]
    for ev in point_mutations:
        state = ev.get("state") or {}
        assert "embedding" not in state
        assert "content_hash" not in state
        assert "search_keys" not in state

    with pytest.raises(ValueError):
        sdk._update_entity(dead, status="live")


def test_cold_point_status_update_persists(journal_sdk):
    sdk = journal_sdk
    point = sdk._create_point(
        "statement", "Cold point status update", status="draft")["id"]
    _evict_from_falkor(sdk, [point])

    res = sdk.update_knowledge(point, status="live")
    assert res.get("status") == "live", res
    rec = sdk._lookup_nodes_in_record([point], labels=("Point",)).get(point)
    assert rec is not None and rec[1].get("status") == "live"
    assert sdk._has_unprojected_jsonl_writes() is True

    point2 = sdk._create_point(
        "statement", "Cold point status combo", status="draft")["id"]
    _evict_from_falkor(sdk, [point2])
    res2 = sdk.update_knowledge(
        point2, status="live", content="Revised content")
    assert res2.get("status") == "live", res2
    assert res2.get("content") == "Revised content", res2
    rec2 = sdk._lookup_nodes_in_record([point2], labels=("Point",)).get(point2)
    assert rec2 is not None
    assert rec2[1].get("status") == "live"
    assert rec2[1].get("content") == "Revised content"


def test_cold_update_point_tags_reconcile_on_jsonl(journal_sdk):
    sdk = journal_sdk
    point = sdk._create_point("statement", "cold tagged point")["id"]
    _evict_from_falkor(sdk, [point])
    sdk._update_point(point, tags=["Cold Topic"])
    tagged = [
        e for e in _journal_events(sdk)
        if e.get("type") == "EntityTagged" and e.get("entity_id") == point
    ]
    assert tagged, "cold update_point(tags=...) must emit EntityTagged from JSONL"


def test_cold_terminal_subject_cannot_be_resurrected(journal_sdk):
    sdk = journal_sdk
    subj = sdk.create_entity(
        "subject", "Cold terminal subject", subjectKind="naturalPerson"
    )["node"]["id"]
    sdk._update_entity(subj, status="deprecated")
    _evict_from_falkor(sdk, [subj])
    with pytest.raises(ValueError):
        sdk._update_entity(subj, status="live")


def test_choice_set_resident_source_with_cold_members(journal_sdk):
    sdk = journal_sdk
    dec = sdk._create_event("Resident choice decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Cold member A", objectKind="core:concept", status="live"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Cold member B", objectKind="core:concept", status="live"
    )["node"]["id"]
    _evict_from_falkor(sdk, [opt_a, opt_b])

    res = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive", source=dec,
        members=[opt_a, opt_b],
    )
    assert res.get("ok") is True, res
    browse = sdk.graph_overview(section="choices", read="browse")
    assert any(
        "Resident choice decision" in line and "2 members" in line
        for line in browse.get("lines") or []
    ), browse


def test_direct_close_readings_repairs_cold_decision(journal_sdk):
    from tortoise import decision_readings

    sdk = journal_sdk
    dec = sdk._create_event("Cold repair decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Repair option A", objectKind="core:concept", status="live"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Repair option B", objectKind="core:concept", status="live"
    )["node"]["id"]
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True
    assert sdk._create_edge("selectedIn", opt_a, dec)["created"] is True
    sdk._journal_entity_mutation(
        "Event", dec, "revise",
        state={"endedAt": "2026-12-27T12:00:00+00:00", "status": "live"},
    )
    _evict_from_falkor(sdk, [dec, opt_a, opt_b])

    close = decision_readings.close_readings(sdk, dec, if_absent=True)
    assert close["reason"] is None, close
    assert len(close["written"]) == 2, close
    assert close["unlinked"] == [], close


def test_cold_lifecycle_carrier_guard_consults_record(journal_sdk):
    sdk = journal_sdk
    obj = sdk.create_entity(
        "object", "Cold carrier object", objectKind="core:concept",
        status="live")["node"]["id"]
    _evict_from_falkor(sdk, [obj])
    with pytest.raises(ValueError):
        sdk._update_entity(obj, supersededBy="successor")
    res = sdk._update_entity(obj, status="superseded", supersededBy="successor")
    assert res.get("status") == "superseded", res


def test_cold_terminal_object_cannot_be_resurrected(journal_sdk):
    sdk = journal_sdk
    obj = sdk.create_entity(
        "object", "Cold terminal object", objectKind="core:plan", status="live"
    )["node"]["id"]
    sdk._update_entity(obj, status="deprecated")
    _evict_from_falkor(sdk, [obj])
    with pytest.raises(ValueError):
        sdk._update_entity(obj, status="live")


def test_cold_event_option_close_reading_links_about_event(journal_sdk):
    sdk = journal_sdk
    dec = sdk._create_event("Cold event option decision", "decision")["id"]
    ev_opt = sdk._create_event("Cold event option", "Observation")["id"]
    assert sdk.link_entities("consideredIn", ev_opt, dec)["created"] is True
    _evict_from_falkor(sdk, [dec, ev_opt])

    sel = sdk.link_entities("selectedIn", ev_opt, dec)
    assert sel["created"] is True, sel
    assert sel["close_readings"]["unlinked"] == [], sel["close_readings"]
    reading = next(
        (e.get("event") or e) for e in _journal_events(sdk)
        if e.get("type") == "EventRecorded"
        and (e.get("event") or e).get("optionId") == ev_opt
    )
    rid = reading.get("eventId") or reading.get("id")
    assert sdk._has_edge_in_record(rid, ev_opt, "aboutEvent", force=True)


def test_cold_event_references_carries_source_version_anchor(journal_sdk):
    sdk = journal_sdk
    source = sdk.register_source("https://17511.test/anchor-src", sourceKind="document")
    src_url = source["url"]
    src_id = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1", params={"url": src_url},
    ).result_set[0][0]
    sdk._update_entity(src_id, contentHash="h-cold-anchor")
    ev = sdk._create_event("Cold anchor event", "Observation")["id"]
    _evict_from_falkor(sdk, [src_url, src_id, ev])

    assert sdk.link_entities(
        "references", src_url, ev, entity_label="Event") is None
    record_events = [
        e for e in _journal_events(sdk)
        if e.get("type") == "DirectEdgeCreated"
        and e.get("edge_type") == "references"
        and e.get("tgt") == ev
    ]
    assert record_events and record_events[-1].get("source_version") == "h-cold-anchor"
    assert sdk._has_edge_in_record(src_id, ev, "references") is True

    import os
    sdk._get_proj().rebuild_all(
        os.path.dirname(sdk._event_log_path), confirm_destructive=True)
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {id:$sid})-[r:references]->(e:Event {id:$eid}) "
        "RETURN r.sourceVersion",
        params={"sid": src_id, "eid": ev},
    ).result_set
    assert rows and rows[0][0] == "h-cold-anchor", rows


def test_cold_source_hot_target_provenance_references_recorded(journal_sdk):
    import os

    sdk = journal_sdk
    source = sdk.register_source(
        "https://17511.test/cold-source-src", sourceKind="document")
    src_url = source["url"]
    src_id = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1", params={"url": src_url},
    ).result_set[0][0]
    sdk._update_entity(
        src_id, contentHash="h-hot-target", title="Recorded Source Title",
        sourceDate="2026-01-02")
    obj = sdk.create_entity(
        "object", "Hot provenance target", objectKind="core:concept",
        status="live")["node"]["id"]
    _evict_from_falkor(sdk, [src_url, src_id])
    sdk._get_proj().g.query(
        "MATCH (m:Meta) WHERE m.key STARTS WITH 'skos:Source:' DETACH DELETE m")

    assert sdk.link_entities(
        "references", src_url, obj, entity_label="Object") is None
    assert sdk._has_edge_in_record(src_id, obj, "references") is True
    live_ids = sdk._get_proj().g.query(
        "MATCH (s:Source {url:$url}) RETURN s.id", params={"url": src_url},
    ).result_set
    assert live_ids and live_ids[0][0] == src_id, live_ids
    assert any(
        e.get("type") == "DirectEdgeCreated"
        and e.get("edge_type") == "references"
        and e.get("src") == src_id and e.get("tgt") == obj
        for e in _journal_events(sdk)
    )
    sdk._get_proj().rebuild_all(
        os.path.dirname(sdk._event_log_path), confirm_destructive=True)
    rows = sdk._get_proj().g.query(
        "MATCH (s:Source {id:$sid})-[:references]->(o:Object {id:$oid}) "
        "RETURN s.contentHash, s.title, s.sourceDate",
        params={"sid": src_id, "oid": obj},
    ).result_set
    assert rows and rows[0][0] == "h-hot-target", rows
    assert rows[0][1] == "Recorded Source Title", rows
    assert rows[0][2] == "2026-01-02", rows


def test_cold_object_superseded_event_blocks_resurrection(journal_sdk):
    sdk = journal_sdk
    obj = sdk.create_entity(
        "object", "Cold ObjectSuperseded event object",
        objectKind="core:concept", status="live")["node"]["id"]
    sdk._emit_event(
        "ObjectSuperseded", id=obj, name="Cold ObjectSuperseded event object",
        supersedes_by="successor")
    sdk._get_proj()._fold_object_superseded({
        "id": obj, "name": "Cold ObjectSuperseded event object",
        "supersedes_by": "successor",
    })
    _evict_from_falkor(sdk, [obj])
    with pytest.raises(ValueError):
        sdk.update_knowledge(obj, status="live")
    rec = sdk._lookup_nodes_in_record([obj], labels=("Object",))[obj][1]
    assert rec.get("status") == "superseded", rec


def test_partial_evicted_reading_does_not_duplicate(journal_sdk):
    from tortoise import decision_readings

    sdk = journal_sdk
    dec = sdk._create_event("Partial eviction decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Partial option A", objectKind="core:concept",
        status="live")["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Partial option B", objectKind="core:concept",
        status="live")["node"]["id"]
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True
    sel = sdk.link_entities("selectedIn", opt_a, dec)
    assert sel["close_readings"]["written"] == 2, sel["close_readings"]
    reading_ids = [
        ((e.get("event") or e).get("eventId") or (e.get("event") or e).get("id"))
        for e in _journal_events(sdk)
        if e.get("type") == "EventRecorded"
        and (e.get("event") or e).get("eventKind") == "decisionReading"
    ]
    assert len(reading_ids) == 2
    _evict_from_falkor(sdk, [reading_ids[0]])
    again = decision_readings.close_readings(sdk, dec, if_absent=True)
    assert again["written"] == [], again
    assert again["reason"] == "already recorded", again


def test_cold_superseded_status_still_requires_successor(journal_sdk):
    sdk = journal_sdk
    obj = sdk.create_entity(
        "object", "Cold supersede object", objectKind="core:concept",
        status="live")["node"]["id"]
    pt = sdk._create_point("statement", "Cold supersede point", status="live")["id"]
    _evict_from_falkor(sdk, [obj, pt])
    with pytest.raises(ValueError):
        sdk._update_entity(obj, status="superseded")
    with pytest.raises(ValueError):
        sdk._update_entity(pt, status="superseded")
    rec_obj = sdk._lookup_nodes_in_record([obj], labels=("Object",))[obj][1]
    rec_pt = sdk._lookup_nodes_in_record([pt], labels=("Point",))[pt][1]
    assert rec_obj.get("status") == "live"
    assert rec_pt.get("status") == "live"


def test_cold_identity_and_padded_kind_guards_still_refuse(journal_sdk):
    sdk = journal_sdk
    ev = sdk._create_event("Cold identity event", "Observation")["id"]
    pt = sdk._create_point("statement", "cold padded kind point")["id"]
    _evict_from_falkor(sdk, [ev, pt])
    with pytest.raises(ValueError, match="eventId"):
        sdk._update_entity(ev, eventId="ev_new_identity")
    with pytest.raises(ValueError):
        sdk._update_entity(pt, pointKind="\u2003observation\u2003")


def test_close_readings_idempotent_with_evicted_readings(journal_sdk):
    from tortoise import decision_readings

    sdk = journal_sdk
    dec = sdk._create_event("Evicted readings decision", "decision")["id"]
    opt_a = sdk.create_entity(
        "object", "Reading option A", objectKind="core:concept", status="live"
    )["node"]["id"]
    opt_b = sdk.create_entity(
        "object", "Reading option B", objectKind="core:concept", status="live"
    )["node"]["id"]
    assert sdk.link_entities("consideredIn", opt_a, dec)["created"] is True
    assert sdk.link_entities("consideredIn", opt_b, dec)["created"] is True
    sel = sdk.link_entities("selectedIn", opt_a, dec)
    assert sel["close_readings"]["written"] == 2, sel["close_readings"]
    reading_ids = [
        ((e.get("event") or e).get("eventId") or (e.get("event") or e).get("id"))
        for e in _journal_events(sdk)
        if e.get("type") == "EventRecorded"
        and (e.get("event") or e).get("eventKind") == "decisionReading"
    ]
    assert len(reading_ids) == 2
    _evict_from_falkor(sdk, reading_ids)

    again = decision_readings.close_readings(sdk, dec, if_absent=True)
    assert again["reason"] == "already recorded", again
    assert again["written"] == [], again
    assert again["unlinked"] == [], again
    assert again["provenance_unlinked"] == [], again
    readings_after = [
        e for e in _journal_events(sdk)
        if e.get("type") == "EventRecorded"
        and (e.get("event") or e).get("eventKind") == "decisionReading"
    ]
    assert len(readings_after) == 2


def test_durable_considered_in_delete_not_resurrected_by_participation(journal_sdk):
    from tortoise.decide_wiring import participation_roles

    sdk = journal_sdk
    dec = sdk._create_event("Deleted menu decision", "decision")["id"]
    opt = sdk.create_entity(
        "object", "Deleted menu option", objectKind="core:concept", status="live"
    )["node"]["id"]
    assert sdk.link_entities("consideredIn", opt, dec)["created"] is True
    assert sdk._delete_structural_edge(opt, dec, "consideredIn") >= 1
    sdk._mark_cache_skipped_write()
    roles = participation_roles(sdk, dec)
    assert opt not in roles["roles"], roles


def test_postgres_record_cold_endpoint_parity(tmp_path, monkeypatch):
    """The same four cold-endpoint paths against a real Postgres truth store."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip(
        "psycopg2", reason="psycopg2-binary is the record's driver")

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
            obj = sdk.create_entity(
                "object", "PG cold object", objectKind="core:plan",
                status="draft")["node"]["id"]
            ev = sdk._create_event("PG cold event", "decision")["id"]
            dec_choice = sdk._create_event("PG cold choice decision", "decision")["id"]
            opt_a = sdk.create_entity(
                "object", "PG option A", objectKind="core:concept",
                status="live")["node"]["id"]
            opt_b = sdk.create_entity(
                "object", "PG option B", objectKind="core:concept",
                status="live")["node"]["id"]
            source = sdk.register_source(
                "https://17511.test/pg-src", sourceKind="document")
            src_url = source["url"]
            src_id = sdk._get_proj().g.query(
                "MATCH (s:Source {url:$url}) RETURN s.id LIMIT 1",
                params={"url": src_url},
            ).result_set[0][0]
            _evict_from_falkor(sdk, [
                obj, ev, dec_choice, opt_a, opt_b, src_url, src_id,
            ])

            # 1. cold property updates
            assert sdk._update_entity(obj, status="live").get("status") == "live"
            stamp = "2026-12-27T12:00:00+00:00"
            assert sdk._update_entity(
                ev, status="live", endedAt=stamp).get("endedAt") == stamp
            assert sdk._lookup_nodes_in_record(
                [obj], labels=("Object",))[obj][1].get("status") == "live"

            # 2. provenance references on cold endpoints
            assert sdk.link_entities(
                "references", src_url, obj, entity_label="Object") is None
            assert sdk._has_edge_in_record(src_id, obj, "references") is True

            # 3. cold choice set write + browse
            res = sdk._choice_set_write(
                operation="add", word="mutuallyExclusive", source=dec_choice,
                members=[opt_a, opt_b],
            )
            assert res.get("ok") is True, res
            browse = sdk.graph_overview(section="choices", read="browse")
            assert any(
                "PG cold choice decision" in line and "2 members" in line
                for line in browse.get("lines") or []
            ), browse

            # 4. selectedIn on a cold decision writes close readings
            assert sdk.link_entities("consideredIn", opt_a, dec_choice)["created"] is True
            assert sdk.link_entities("consideredIn", opt_b, dec_choice)["created"] is True
            sel = sdk.link_entities("selectedIn", opt_a, dec_choice)
            assert sel["close_readings"]["reason"] is None, sel
            assert sel["close_readings"]["written"] == 2, sel["close_readings"]
            assert sel["close_readings"]["unlinked"] == [], sel["close_readings"]

        with closing(psycopg2.connect(dsn)) as check, check.cursor() as cur:
            cur.execute(
                "SELECT rel_type, src_key, tgt_key FROM public.relation "
                "WHERE org_id = %s AND graph_id = %s",
                tenant,
            )
            rows = set(cur.fetchall())
        assert ("references", src_id, obj) in rows
        assert ("hasMember", dec_choice, opt_a) in rows
        assert ("hasMember", dec_choice, opt_b) in rows
        assert ("selectedIn", opt_a, dec_choice) in rows
    finally:
        sdk.close()
        clear_cache_fold_denial()
