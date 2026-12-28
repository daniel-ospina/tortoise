"""#17483 — a decision Event created without `status` stays usable (live, replayed, cold write).

The Dec-27 host reproduction created a decision Event with `eventKind="decision"`
and no explicit `status`, linked three draft options with `consideredIn`, and
observed `rank_options` returning all three while `get_entity` answered
`not-hot`, `explore_connections` answered an empty entity, `choices` answered
`source unresolved`, and `update_knowledge(status="live")` answered `{}`.

The record-only state came from a denied cache fold at the hot-capacity ceiling
(#17485); an absent `status` is legal and reads live (ONTOLOGY §4.5). These
tests pin that a status-less decision Event agrees across `rank_options`,
`get_entity`, `explore_connections` and `choices` both live and after journal
replay, and that a cold (record-only) Event still enforces its lifecycle guards
while accepting status/description updates and a delete tombstone.
"""
from __future__ import annotations

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture()
def lane(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "decisions.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    try:
        yield sdk, events
    finally:
        sdk.close()


def _decision_with_draft_options(sdk):
    """Create a status-less decision Event + 3 draft options via consideredIn."""
    dec = sdk.create_entity(
        "event", "Adopt the receipt store", eventKind="decision")["node"]["id"]
    options = []
    for name in ("Option A", "Option B", "Option C"):
        oid = sdk.create_entity(
            "object", name, objectKind="option", status="draft")["node"]["id"]
        options.append(oid)
        res = sdk.link_entities("consideredIn", oid, dec)
        assert res.get("created") is True, res
    return dec, options


def _assert_reads_agree(sdk, dec, options):
    ranked = sdk._rank_options(dec)
    ranked_ids = {o["option_id"] for o in ranked["options"]}
    assert ranked_ids == set(options), ranked
    assert ranked["unresolved"] == []

    got = sdk.get_entity(dec)
    assert isinstance(got, dict) and got.get("id") == dec, got
    assert got.get("eventKind") == "decision", got
    assert (got.get("status") or "live") == "live", got

    profile = sdk.explore_connections(dec)
    assert (profile.get("entity") or {}).get("id") == dec, profile
    connected_objects = {
        n["id"] for n in (profile.get("connected") or {}).get("objects", [])
    }
    assert set(options) <= connected_objects, connected_objects

    choices = sdk._choice_set_read(read="decision", decision=dec)
    assert choices.get("ok") is True, choices
    assert "alternatives: 3" in choices.get("receipt", ""), choices
    for oid in options:
        assert sdk.get_entity(oid).get("id") == oid


def test_decision_event_without_status_agrees_across_doors_live_and_replayed(lane):
    sdk, events = lane
    dec, options = _decision_with_draft_options(sdk)
    _assert_reads_agree(sdk, dec, options)

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    _assert_reads_agree(sdk, dec, options)


def test_update_knowledge_projects_a_status_transition_on_a_cold_event(lane):
    sdk, events = lane
    dec, options = _decision_with_draft_options(sdk)

    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    updated = sdk.update_knowledge(
        dec, status="live", description="receipt store adopted")
    assert updated.get("id") == dec, updated
    assert updated.get("status") == "live", updated
    assert updated.get("description") == "receipt store adopted", updated

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    replayed = sdk.get_entity(dec)
    assert replayed.get("status") == "live", replayed
    assert replayed.get("description") == "receipt store adopted", replayed
    _assert_reads_agree(sdk, dec, options)


def test_update_knowledge_projects_a_status_transition_on_a_cold_point(lane):
    sdk, events = lane
    pid = sdk.create_entity("point", "draft claim", status="draft")["node"]["id"]
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    updated = sdk.update_knowledge(pid, status="live")
    assert updated.get("id") == pid, updated
    assert updated.get("status") == "live", updated

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert sdk.get_entity(pid).get("status") == "live"


def test_delete_knowledge_tombstones_a_record_only_event(lane):
    sdk, events = lane
    dec, _options = _decision_with_draft_options(sdk)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    assert sdk.delete_knowledge(dec) is True
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert sdk.get_entity(dec) == {}


def test_a_cold_event_still_refuses_illegal_lifecycle_words(lane):
    sdk, _events = lane
    dec, _options = _decision_with_draft_options(sdk)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    with pytest.raises(ValueError):
        sdk.update_knowledge(dec, status="garbage")


def test_a_cold_event_still_refuses_the_server_managed_event_id(lane):
    sdk, _events = lane
    dec, _options = _decision_with_draft_options(sdk)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    with pytest.raises(ValueError, match="server-managed"):
        sdk.update_knowledge(dec, eventId="other-id")


def test_the_record_selected_in_count_folds_deletes_and_relinks(lane):
    sdk, _events = lane
    dec, options = _decision_with_draft_options(sdk)
    linked = sdk.link_entities("selectedIn", options[0], dec)
    assert linked.get("created") is True, linked
    sdk._mark_cache_skipped_write()
    assert sdk._selected_in_count_in_record(dec) == 1

    removed = sdk._delete_structural_edge(
        options[0], dec, "selectedIn",
        src_label="Object", tgt_label="Event")
    assert removed == 1, removed
    assert sdk._selected_in_count_in_record(dec) == 0

    sdk.link_entities("selectedIn", options[1], dec)
    sdk.link_entities("selectedIn", options[1], dec)
    assert sdk._selected_in_count_in_record(dec) == 1
    sdk._delete_structural_edge(
        options[1], dec, "selectedIn",
        src_label="Object", tgt_label="Event")
    assert sdk._selected_in_count_in_record(dec) == 0


def test_a_cold_event_after_unlink_can_still_be_called_off(lane):
    sdk, _events = lane
    dec, options = _decision_with_draft_options(sdk)
    assert sdk.link_entities("selectedIn", options[0], dec).get("created") is True
    assert sdk._delete_structural_edge(
        options[0], dec, "selectedIn",
        src_label="Object", tgt_label="Event") == 1
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    updated = sdk.update_knowledge(
        dec, status="deprecated", endedAt="2026-12-27T00:00:00Z")
    assert updated.get("status") == "deprecated", updated


def test_delete_preview_finds_a_cold_record_only_event(lane):
    from tortoise import mcp_server as ms

    sdk, _events = lane
    dec, options = _decision_with_draft_options(sdk)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    preview = ms._preview_delete(sdk, dec)
    assert preview["found"] is True, preview
    assert preview["nodes_removed"] == 1, preview
    assert preview["edges_removed"] == 3, preview
    assert {(e["type"], e["from"], e["to"]) for e in preview["edges"]} == {
        ("consideredIn", oid, dec) for oid in options
    }, preview


def test_cold_delete_preview_includes_entity_linked_edges(lane):
    from tortoise import mcp_server as ms

    sdk, _events = lane
    obj = sdk.create_entity("object", "about target", objectKind="goal")["node"]["id"]
    dec = sdk.create_entity(
        "event", "Decision with about", eventKind="decision", status="live",
        about_entities=[obj])["node"]["id"]
    hot = ms._preview_delete(sdk, dec)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    cold = ms._preview_delete(sdk, dec)
    assert cold["found"] is True, cold
    assert cold["edges_removed"] == hot["edges_removed"], (cold, hot)
    assert ("aboutObject", dec, obj) in {
        (e["type"], e["from"], e["to"]) for e in cold["edges"]
    }, cold


def test_delete_preview_matches_the_writer_when_the_cache_is_cold_without_skipped_write(lane):
    from tortoise import mcp_server as ms

    sdk, _events = lane
    dec, _options = _decision_with_draft_options(sdk)
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)

    preview = ms._preview_delete(sdk, dec)
    assert preview["found"] is False, preview
    assert sdk.delete_knowledge(dec) is False


def test_a_status_less_decision_event_is_rejected_before_record_when_fold_is_denied(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
        sdk.create_entity("event", "Denied decision", eventKind="decision")
    assert (log.read_text() if log.exists() else "") == before
    assert sdk._get_proj().g.query(
        "MATCH (e:Event) RETURN count(e)").result_set[0][0] == 0


def test_a_denied_status_less_decision_rejects_namespaced_and_cased_kinds(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    for kind in ("core:decision", "Decision", " decision "):
        denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
        with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
            sdk.create_entity("event", f"Denied {kind}", eventKind=kind)
    assert (log.read_text() if log.exists() else "") == before


def test_a_denied_decision_with_a_renderer_only_status_key_is_not_rejected(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope

    class _StatusKey(str):
        def __hash__(self):
            return 424242

    sdk, _events = lane
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    with cache_fold_denial_scope(denial):
        res = sdk.create_entity(
            "event", "Renderer status decision",
            eventKind="decision", **{_StatusKey("status"): "live"})
    assert (res.get("node") or {}).get("id"), res


def test_a_denied_decision_with_null_status_is_rejected(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
        sdk.create_entity(
            "event", "Denied null status", eventKind="decision", status=None)
    assert (log.read_text() if log.exists() else "") == before
    assert sdk._get_proj().g.query(
        "MATCH (e:Event) RETURN count(e)").result_set[0][0] == 0


def test_a_denied_decision_rejects_a_status_key_whose_content_is_not_status(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    class _FakeStatusKey(str):
        def __str__(self):
            return "status"

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
        sdk.create_entity(
            "event", "Denied fake status",
            eventKind="decision", **{_FakeStatusKey("harmless"): "live"})
    assert (log.read_text() if log.exists() else "") == before


def test_a_denied_decision_rejects_a_hidden_duplicate_event_kind_key(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    class _HiddenKindKey(str):
        def __hash__(self):
            return 424242

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    dup = {"eventKind": "meeting"}
    dup[_HiddenKindKey("eventKind")] = "decision"
    with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
        sdk.create_entity("event", "Denied hidden kind", **dup)
    assert (log.read_text() if log.exists() else "") == before


def test_a_denied_decision_rejects_a_str_subclass_event_kind(lane):
    from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
    from tortoise.quota import QuotaExceededError

    class _SneakyKind(str):
        def strip(self):
            return "meeting"
        def lower(self):
            return "meeting"

    sdk, events = lane
    log = events / "events.jsonl"
    before = log.read_text() if log.exists() else ""
    denial = CacheFoldDenial("graph_storage", 200, 150, 100, False, "at cap")
    with cache_fold_denial_scope(denial), pytest.raises(QuotaExceededError):
        sdk.create_entity(
            "event", "Denied sneaky kind",
            eventKind=_SneakyKind("decision"))
    assert (log.read_text() if log.exists() else "") == before


def test_record_incident_edges_excludes_kind_and_genre_edges(lane, monkeypatch):
    import contextlib
    import json

    sdk, events = lane
    ev = sdk.create_entity(
        "event", "Kind edge event", eventKind="decision", status="live",
    )["node"]["id"]
    with open(events / "events.jsonl", "a", encoding="utf-8") as fh:
        for edge_type, tgt in (("HAS_KIND", "kc1"), ("HAS_GENRE", "gc1")):
            fh.write(json.dumps({
                "type": "EntityLinked", "source_id": ev,
                "source_label": "Event", "target_id": tgt,
                "target_label": "Concept", "edge_type": edge_type,
            }) + "\n")
    edges = sdk._record_incident_edges(ev, {"id": ev}, label="Event")
    assert not any(
        e["type"] in ("HAS_KIND", "HAS_GENRE") for e in edges), edges

    class FakeCur:
        def execute(self, sql, params):
            self.sql = sql
        def fetchall(self):
            if "public.relation" not in self.sql:
                return []
            return [("HAS_KIND", ev, "kc1"), ("HAS_GENRE", ev, "gc1")]

    cur = FakeCur()

    @contextlib.contextmanager
    def fake_scoped(_org):
        yield None, cur

    monkeypatch.setattr(sdk, "_scoped_pg_record", fake_scoped)
    monkeypatch.setattr(sdk, "_pg_record_scope", lambda: ("org-1", "graph-1"))
    assert sdk._record_incident_edges(ev, {"id": ev}, label="Event") == []


def test_a_selected_in_edge_from_a_point_option_is_counted_cold(lane):
    sdk, _events = lane
    dec, _options = _decision_with_draft_options(sdk)
    pid = sdk.create_entity("point", "chosen option")["node"]["id"]
    assert sdk.link_entities("selectedIn", pid, dec).get("created") is True
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    assert sdk._selected_in_count_in_record(dec) == 1
    with pytest.raises(ValueError):
        sdk.update_knowledge(
            dec, status="deprecated", endedAt="2026-12-27T00:00:00Z")


def test_a_points_merged_source_is_discarded_from_record_selected_in_count(lane):
    sdk, _events = lane
    dec, _options = _decision_with_draft_options(sdk)
    pid = sdk.create_entity("point", "merged option")["node"]["id"]
    assert sdk.link_entities("selectedIn", pid, dec).get("created") is True
    sdk._mark_cache_skipped_write()
    assert sdk._selected_in_count_in_record(dec) == 1
    sdk._emit_event("PointsMerged", id=pid, merge_ids=[pid])
    assert sdk._selected_in_count_in_record(dec) == 0


def test_a_stale_cache_event_row_still_sees_record_selected_in(lane):
    sdk, _events = lane
    dec, options = _decision_with_draft_options(sdk)
    assert sdk.link_entities("selectedIn", options[0], dec).get("created") is True
    # Simulate the record-only edge: the Event row stays resident while the
    # edge never folded into the graph.
    sdk._get_proj().g.query(
        "MATCH ()-[r:selectedIn]->() DELETE r", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    with pytest.raises(ValueError):
        sdk.update_knowledge(
            dec, status="deprecated", endedAt="2026-12-27T00:00:00Z")


def test_a_cold_point_delete_is_not_a_false_success(lane):
    sdk, _events = lane
    pid = sdk.create_entity("point", "claim to delete")["node"]["id"]
    sdk._get_proj().g.query("MATCH (n) DETACH DELETE n", confirm_destructive=True)
    sdk._mark_cache_skipped_write()

    assert sdk.delete_knowledge(pid) is False


def test_a_cold_point_delete_does_not_run_the_choice_set_cascade(lane):
    sdk, _events = lane
    source = sdk.create_entity("object", "Menu source", objectKind="goal")["node"]["id"]
    pid = sdk.create_entity("point", "member claim")["node"]["id"]
    created = sdk._choice_set_write(
        operation="add", word="mutuallyExclusive", source=source, members=[pid])
    assert created.get("ok") is True, created

    # Keep :GraphEvent rows: embedded `choice_sets.read_journal` reads them, so
    # deleting them would make the cascade test pass even without the guard.
    sdk._get_proj().g.query(
        "MATCH (n) WHERE NOT n:GraphEvent AND NOT n:Meta DETACH DELETE n",
        confirm_destructive=True,
    )
    sdk._mark_cache_skipped_write()

    assert sdk.delete_knowledge(pid) is False
    assert sdk.last_choice_set_receipt is None
