"""Tests for #211: wire remaining about* edges — aboutEvent, aboutPoint,
aboutDocument producers.

Covers:
- create_event wires aboutPoint + aboutDocument edges
  (⚠️ the `backfill_about_entities` arm was REMOVED with the method itself — one of
  the 26 public SDK methods #4282 deleted, 2026-10-27 — so this module covers the
  producer half that survives; the backfill's own tests went with it)
- existing aboutSubject/aboutObject edges unbroken
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.projection import FalkorProjection
from tortoise.sdk import TortoiseSDK, _is_entity_id


@pytest.fixture
def sdk():
    """Create a fresh SDK connected to an isolated test graph."""
    db_path = f"{tempfile.mkdtemp(prefix='tt_211_')}/test.db"
    s = TortoiseSDK(db_path)
    s._test_guard = lambda: None  # bypass production guard for test graph
    yield s
    s.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def test_about_edge_resolves_label_before_deduplicating_ids(tmp_path):
    proj = FalkorProjection(str(tmp_path / "test.db"))
    try:
        proj.g.query(
            "CREATE (:Point {id:'source'}), (:Point {id:'shared'}), "
            "(:Object {id:'shared'}), (:Point {id:'point-only'})"
        )
        assert proj.create_about_edge(
            "source", "shared", "aboutObject", target_label="Object"
        ) is True
        assert proj.create_about_edge(
            "source", "point-only", "aboutObject", target_label="Object"
        ) is False
        assert proj.create_about_edge(
            "source", "point-only", "aboutObject", target_label=None
        ) is True
        assert proj.g.ro_query(
            "MATCH (:Point {id:'source'})-[:aboutObject]->(t) "
            "RETURN t.id, labels(t) ORDER BY t.id"
        ).result_set == [["point-only", ["Point"]], ["shared", ["Object"]]]
    finally:
        proj.close()


# ── create_event aboutPoint / aboutDocument ─────────────────────────────

class TestCreateEventAboutEdges:
    """create_event wires aboutPoint and aboutDocument when params provided."""

    def test_create_event_wires_about_point(self, sdk):
        """create_event with aboutPoint creates aboutPoint edge."""
        pt = sdk._create_point("statement", "deploy completed successfully")
        ev = sdk._create_event("deploy-2026", "deployment",
                              aboutPoint=pt["id"])
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutPoint]->(p:Point {id:$pid}) "
            "RETURN count(a) > 0",
            params={"eid": ev["eventId"], "pid": pt["id"]},
        ).result_set
        assert r[0][0] is True

    def test_create_event_wires_about_document(self, sdk):
        """create_event with aboutDocument creates aboutDocument edge."""
        doc = sdk._create_document("meeting-notes-42", "notes")
        ev = sdk._create_event("sync-42", "meeting",
                              aboutDocument=doc["id"])
        proj = sdk._get_proj()
        # D10: the document is a :Source keyed url = doc id.
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutDocument]->"
            "(s:Source {url:$did}) RETURN count(a) > 0",
            params={"eid": ev["eventId"], "did": doc["id"]},
        ).result_set
        assert r[0][0] is True

    def test_create_event_wires_multiple_about_edges(self, sdk):
        """create_event with all four about* params creates all edges."""
        subj = sdk._create_subject("dave", "engineer")
        obj = sdk._create_object("release-3", "dev:software")
        pt = sdk._create_point("statement", "all tests green")
        doc = sdk._create_document("release-notes-3", "notes")

        ev = sdk._create_event("release-event-3", "release",
                              aboutSubject=subj["id"],
                              aboutObject=obj["id"],
                              aboutPoint=pt["id"],
                              aboutDocument=doc["id"])
        proj = sdk._get_proj()
        eid = ev["eventId"]

        # Verify all four edges exist
        for edge, target_id in [
            ("aboutSubject", subj["id"]),
            ("aboutObject", obj["id"]),
            ("aboutPoint", pt["id"]),
            ("aboutDocument", doc["id"]),
        ]:
            r = proj.g.query(
                f"MATCH (e:Event {{eventId:$eid}})-[:{edge}]->(t) "
                "WHERE t.id = $tid OR t.eventId = $tid "
                "RETURN count(*) > 0",
                params={"eid": eid, "tid": target_id},
            ).result_set
            assert r[0][0] is True, f"{edge} edge missing"

    def test_create_event_prefixed_id_no_stub(self, sdk):
        """#1516: prefixed entity ids (sub-<hex26>) must NOT run the name
        fallback (which minted stub Subject nodes named after the id and
        wired spurious aboutSubject edges). The edge must land on the
        canonical node only, with zero stubs."""
        subj = sdk._create_subject("ida", "engineer")
        ev = sdk._create_event("prefixed-id-event", "meeting",
                              aboutSubject=subj["id"])
        proj = sdk._get_proj()
        eid = ev["eventId"]
        # (a) no stub Subject node whose name equals the id
        stub = proj.g.query(
            "MATCH (s:Subject {name:$name}) RETURN count(s)",
            params={"name": subj["id"]},
        ).result_set
        assert stub[0][0] == 0, \
            f"stub Subject created named after the id: {subj['id']}"
        # (b) exactly one Subject node with the canonical id
        canon = proj.g.query(
            "MATCH (s:Subject {id:$sid}) RETURN count(s)",
            params={"sid": subj["id"]},
        ).result_set
        assert canon[0][0] == 1, "canonical Subject not unique"
        # (c) the aboutSubject edge lands on the canonical node only
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutSubject]->"
            "(s:Subject {id:$sid}) RETURN count(a)",
            params={"eid": eid, "sid": subj["id"]},
        ).result_set
        assert r[0][0] == 1, "aboutSubject edge did not land on canonical node"

    def test_create_event_name_still_resolves(self, sdk):
        """#1516: a PLAIN-NAME aboutSubject still runs the name fallback
        (creates/resolves the Subject by name) — the guard must only skip
        id-shaped values, not names."""
        ev = sdk._create_event("name-event", "meeting",
                              aboutSubject="brand-new-team")
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutSubject]->"
            "(s:Subject {name:'brand-new-team'}) RETURN count(a) > 0",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r[0][0] is True, "name-valued aboutSubject no longer resolves"

    def test_create_event_prefixed_object_no_stub(self, sdk):
        """#1516: same invariants for the aboutObject branch (obj-<hex26>)
        — the four about* guards are copy-paste identical, so cover more
        than one to catch a future divergence."""
        obj = sdk._create_object("gadget-x", "product")
        ev = sdk._create_event("prefixed-obj-event", "deployment",
                              aboutObject=obj["id"])
        proj = sdk._get_proj()
        eid = ev["eventId"]
        stub = proj.g.query(
            "MATCH (o:Object {name:$name}) RETURN count(o)",
            params={"name": obj["id"]},
        ).result_set
        assert stub[0][0] == 0, \
            f"stub Object created named after the id: {obj['id']}"
        canon = proj.g.query(
            "MATCH (o:Object {id:$oid}) RETURN count(o)",
            params={"oid": obj["id"]},
        ).result_set
        assert canon[0][0] == 1, "canonical Object not unique"
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutObject]->"
            "(o:Object {id:$oid}) RETURN count(a)",
            params={"eid": eid, "oid": obj["id"]},
        ).result_set
        assert r[0][0] == 1, "aboutObject edge did not land on canonical node"

    # ── #3586: classify by PROVENANCE, not by shape ─────────────────────
    #
    # `_is_entity_id` is a shape test, so it cannot say which node (if any) an
    # about* value addresses: an opaque id's spelling belongs to the MINTER
    # (epic #2835 Stage 3 mints new ones). The three cases below pin the three
    # wrong branches the shape-only guard took — each pinned here because the
    # pre-fix suite covered only MATCHING ids (`test_create_event_prefixed_
    # id_no_stub` / `..._object_no_stub`) and the plain-name path.

    def test_create_event_minted_id_unrecognized_shape_resolves(self, sdk):
        """#3586 provenance: a value that RESOLVES to a node is an id, whatever
        its spelling — the shape test must not decide.

        Before: `create_about_edge`'s result was discarded and the name
        fallback ran on `not _is_entity_id(value)`. For a minted id whose
        spelling the shape test did not recognize (here a plausible Stage-3
        minted id), the fallback found no node NAMED after the id, minted a
        stub via `_mint_subject_stub`, and wired the edge to that junk Subject
        — so the Event was 'about' a fabricated node, never the real one.
        """
        minted = "entity-01h8z9x5m4k7p2q3r6t8v0w1y4"
        assert _is_entity_id(minted) is False, "spelling must stay unrecognized"
        # The canonical Subject, created under the minted id (the Stage-3 shape:
        # the id is opaque and no longer a function of the name).
        sdk._create_entity(
            "Subject", minted,
            {"name": "acme", "subjectKind": "company", "status": "live"},
            "SubjectAdded")
        ev = sdk._create_event("minted-id-event", "meeting", aboutSubject=minted)
        proj = sdk._get_proj()
        # no stub whose name is the identifier
        stub = proj.g.query(
            "MATCH (s:Subject {name:$name}) RETURN count(s)",
            params={"name": minted},
        ).result_set
        assert stub[0][0] == 0, \
            f"junk Subject minted named after the id: {minted}"
        # the edge lands on the canonical node, not on a stub
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[:aboutSubject]->(s:Subject) "
            "RETURN s.id, count(s)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r == [[minted, 1]], f"edge did not land on the canonical node: {r}"

    def test_create_event_nonmatching_id_shaped_no_stub(self, sdk):
        """#3586: an id-shaped value that resolves to NO node must not be
        minted as a stub.

        `sub-0123456789ABCDEF0123456789` is a well-formed-looking id the
        canonical minted shape did not accept (upper-case digest). Before, the
        shape test called it a NAME, so `_mint_subject_stub` made the
        identifier BOTH the Subject's name and its id and attached a spurious
        `aboutSubject` edge to that junk node — a graph write a caller cannot
        tell apart from data.
        """
        bogus = "sub-0123456789ABCDEF0123456789"
        assert _is_entity_id(bogus) is True, "id-shaped spelling must be refused"
        ev = sdk._create_event("uppercase-id-event", "meeting",
                              aboutSubject=bogus)
        proj = sdk._get_proj()
        stub = proj.g.query(
            "MATCH (s:Subject {name:$name}) RETURN count(s)",
            params={"name": bogus},
        ).result_set
        assert stub[0][0] == 0, \
            f"identifier minted as a Subject name: {bogus}"
        by_id = proj.g.query(
            "MATCH (s:Subject {id:$id}) RETURN count(s)",
            params={"id": bogus},
        ).result_set
        assert by_id[0][0] == 0, \
            f"identifier minted as a Subject id: {bogus}"
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutSubject]->(x) "
            "RETURN count(a)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r[0][0] == 0, "spurious aboutSubject edge to a stub named after the id"

    def test_create_event_unresolved_id_shaped_is_reported(self, sdk, caplog):
        """#3586: an unresolved id-shaped value must fail LOUDLY, not silently
        no-op — a cached legacy alias is shape-identical to a minted id, so the
        shape test cannot tell 'no such node' from 'not an id'.

        Before, this case produced no edge, no node and no signal at all.
        """
        caplog.set_level(logging.WARNING, logger="tortoise.sdk")
        bogus = "sub-0123456789abcdef0123456789"  # valid shape, absent node
        ev = sdk._create_event("unresolved-id-event", "meeting",
                              aboutSubject=bogus)
        proj = sdk._get_proj()
        stub = proj.g.query(
            "MATCH (s:Subject {name:$name}) RETURN count(s)",
            params={"name": bogus},
        ).result_set
        assert stub[0][0] == 0, "unresolved id must never become a stub's name"
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutSubject]->(x) "
            "RETURN count(a)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r[0][0] == 0, "no edge can exist for an unresolvable handle"
        assert any("does not resolve to a" in rec.getMessage()
                   for rec in caplog.records), \
            "unresolved about* handle must be reported, not silently dropped"

    def test_create_event_about_subject_not_stolen_by_event_id(self, sdk):
        """#3586 review: `create_about_edge` resolves its target across ALL
        labels by id/eventId, so a value that collides with ANOTHER node's
        eventId used to win — the edge attached to the wrong-label node and the
        intended Subject target was dropped.

        Provenance-first made this worse for the name case: the value RESOLVED
        (to the Event), so the result was accepted and the name/mint path never
        ran — `aboutSubject="acme"` linked an Event and never created the
        Subject `acme`. Pin the label-scoped resolution: aboutSubject must land
        on the Subject named `acme`, never on the Event whose eventId is it.
        """
        # an Event whose eventId collides with the aboutSubject value
        sdk._create_event("first event", "meeting", _server_id="acme")
        ev = sdk._create_event("second event", "meeting", aboutSubject="acme")
        proj = sdk._get_proj()
        # the intended Subject exists and carries the edge
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[:aboutSubject]->"
            "(s:Subject {name:'acme'}) RETURN count(s)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r[0][0] == 1, \
            "aboutSubject must land on the Subject named 'acme'"
        # the wrong-label Event must NOT be the aboutSubject target
        wrong = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[:aboutSubject]->(x:Event) "
            "RETURN count(x)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert wrong[0][0] == 0, \
            "aboutSubject must not land on an Event (wrong label)"


# ── Existing edges unbroken (regression) ────────────────────────────────

class TestAboutEdgesRegression:
    """Verify existing aboutSubject/aboutObject producers are unbroken."""

    def test_create_event_wires_about_subject_still_works(self, sdk):
        """create_event with aboutSubject still works (pre-existing)."""
        subj = sdk._create_subject("eve", "pm")
        ev = sdk._create_event("planning", "meeting",
                              aboutSubject=subj["id"],
                              subject="eve")
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutSubject]->"
            "(s:Subject {id:$sid}) RETURN count(a) > 0",
            params={"eid": ev["eventId"], "sid": subj["id"]},
        ).result_set
        assert r[0][0] is True

    def test_create_event_wires_about_object_still_works(self, sdk):
        """create_event with aboutObject still works (pre-existing)."""
        obj = sdk._create_object("component-x", "dev:software")
        ev = sdk._create_event("deploy-x", "deployment",
                              aboutObject=obj["id"],
                              subject="frank")
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutObject]->"
            "(o:Object {id:$oid}) RETURN count(a) > 0",
            params={"eid": ev["eventId"], "oid": obj["id"]},
        ).result_set
        assert r[0][0] is True


# ── proj.apply path: about* keys must NOT persist as node properties ─────

class TestProjApplyAboutMetaKeys:
    """#486: direct proj.apply consumers must not persist aboutEvent/
    aboutPoint/aboutDocument as node properties — _META_KEYS must cover
    all five about* edge types (only aboutSubject/aboutObject did).
    Edge wiring stays in the SDK create_event layer (pops + create_about_edge);
    the projection's contract is: never store about* keys as properties."""

    def test_apply_event_with_about_point_not_property(self, sdk):
        """EventRecorded event dict with aboutPoint → no aboutPoint property
        on the Event node (edge wiring is SDK-layer, create_event)."""
        proj = sdk._get_proj()
        proj.apply({
            "type": "EventRecorded",
            "id": "ev-486-a",
            "event": {
                "eventId": "ev-486-a",
                "eventKind": "review",
                "subject": "agent",
                "object": "deploy",
                "startedAt": "2026-08-07T00:00:00Z",
                "aboutPoint": "pt-486-a",
            },
        })
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN exists(e.aboutPoint), e.aboutPoint",
            params={"eid": "ev-486-a"},
        ).result_set
        assert r[0][0] is False, "aboutPoint persisted as node property"

    def test_apply_event_with_about_document_not_property(self, sdk):
        """EventRecorded event dict with aboutDocument → no aboutDocument
        property on the Event node."""
        proj = sdk._get_proj()
        proj.apply({
            "type": "EventRecorded",
            "id": "ev-486-b",
            "event": {
                "eventId": "ev-486-b",
                "eventKind": "review",
                "subject": "agent",
                "object": "doc",
                "startedAt": "2026-08-07T00:00:00Z",
                "aboutDocument": "doc-486-b",
            },
        })
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN exists(e.aboutDocument)",
            params={"eid": "ev-486-b"},
        ).result_set
        assert r[0][0] is False, "aboutDocument persisted as node property"

    def test_apply_event_with_about_event_not_property(self, sdk):
        """EventRecorded event dict with aboutEvent → no aboutEvent property
        on the Event node."""
        proj = sdk._get_proj()
        proj.apply({
            "type": "EventRecorded",
            "id": "ev-486-c",
            "event": {
                "eventId": "ev-486-c",
                "eventKind": "review",
                "subject": "agent",
                "object": "target",
                "startedAt": "2026-08-07T00:00:00Z",
                "aboutEvent": "target-event-486",
            },
        })
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN exists(e.aboutEvent)",
            params={"eid": "ev-486-c"},
        ).result_set
        assert r[0][0] is False, "aboutEvent persisted as node property"

    def test_apply_event_with_about_subject_still_skipped(self, sdk):
        """Regression: aboutSubject/aboutObject still skipped (pre-existing)."""
        proj = sdk._get_proj()
        proj.apply({
            "type": "EventRecorded",
            "id": "ev-486-d",
            "event": {
                "eventId": "ev-486-d",
                "eventKind": "review",
                "subject": "agent",
                "object": "target",
                "startedAt": "2026-08-07T00:00:00Z",
                "aboutSubject": "subj-486-d",
            },
        })
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN exists(e.aboutSubject)",
            params={"eid": "ev-486-d"},
        ).result_set
        assert r[0][0] is False, "aboutSubject persisted as node property"

    def test_create_event_wires_about_point_still_works(self, sdk):
        """SDK create_event still wires aboutPoint edge (regression for #486)."""
        pt = sdk._create_point("statement", "deploy completed successfully")
        ev = sdk._create_event("deploy-486", "deployment",
                              aboutPoint=pt["id"])
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[a:aboutPoint]->(p:Point {id:$pid}) "
            "RETURN count(a) > 0",
            params={"eid": ev["eventId"], "pid": pt["id"]},
        ).result_set
        assert r[0][0] is True
        # and no property pollution on the Event node
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN exists(e.aboutPoint)",
            params={"eid": ev["eventId"]},
        ).result_set
        assert r[0][0] is False, "aboutPoint property leaked onto Event node"
