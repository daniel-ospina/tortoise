"""#15147 S2 — an event carries a lifecycle, and it LIFTS cleanly.

The reversal (owner ruling 2026-12-03; design of record
``docs/plans/2026-12-03-decision-process-and-options.md`` §1.1) gives ``:Event``
the same four-word lifecycle every knowledge kind carries, so a deliberation's
pre-open, open, concluded and called-off states read through ONE id. This file
pins the four surfaces the note says lifting it costs, and the read rule the
reversal deliberately keeps:

1. **the write path** — ``draft`` → ``live`` → ``endedAt``+``selectedIn`` →
   ``superseded`` round-trips on one event id, at the same doors that used to
   refuse the word outright;
2. **the projection/journal** — a status write is journalled and REPLAYS, so an
   ended decision survives ``rebuild_all`` (a word that does not survive a
   rebuild is worse than no word at all);
3. **the parity gate** — ``consistency._STATUS_COMPARED_LABELS`` admits ``Event``,
   so a status the graph lost is reported rather than read CLEAN;
4. **the retrieval legs** — ``search_engine._STATUS_FILTERED_LABELS`` learns
   ``Event`` with its OWN ``_status_vocab_for`` arm, while the **by-name read
   returns an ended decision unconditionally** (hiding is a caller's option,
   never a field on the record — note §8.8).

Plus the rule that SURVIVES #13100 as a rule rather than a refusal: editing an
event's content or times is ordinary knowledge correction and never changes its
``status``; the word is owned by lifecycle writes, and a replacement writes
``superseded`` (plus ``endedAt`` when unset) on the earlier event (the second
OVERRIDES line; #15688).

  uv run python tools/test_lane.py run -- tests/test_15147_event_lifecycle.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.decision_lifecycle import concluded_decisions, finished_decisions
from tortoise.sdk import TortoiseSDK

_DECIDED_AT = "2026-12-03T10:00:00Z"


class _SpoofedStatus(str):
    """A str subclass whose methods lie; the write door reads its CONTENT."""

    def strip(self, *args):
        return "live"

    def lower(self):
        return "live"

    def __str__(self):
        return "live"


class _SpoofedKind(str):
    """A str subclass claiming to be a decision via overrides."""

    def strip(self, *args):
        return "decision"

    def lower(self):
        return "decision"

    def __str__(self):
        return "decision"


@pytest.fixture()
def sdk():
    root = tempfile.mkdtemp(prefix="tortoise_15147_")
    db = os.path.join(root, "t.db")
    log = os.path.join(root, "events.jsonl")
    client = TortoiseSDK(db, event_log_path=log)
    client._test_root = root
    client._test_log = log
    try:
        yield client
    finally:
        client.close()
        shutil.rmtree(root, ignore_errors=True)


def _event_props(sdk, eid):
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event {eventId:$e}) RETURN properties(e)",
        params={"e": eid},
    ).result_set
    assert rows, f"no :Event with eventId={eid!r}"
    return rows[0][0]


def _operator_over(sdk, endpoints, op_id):
    """A draft operator with IMPL edges to every endpoint (the #7853 shape)."""
    g = sdk._get_proj().g
    g.query(
        "CREATE (o:Point {id:$opid, is_operator:true, op_type:'IMPL', "
        "direction:'bidirectional', status:'draft'})", params={"opid": op_id})
    for idx, sid in enumerate(endpoints):
        g.query(
            "MATCH (o:Point {id:$opid}), (s) WHERE s.id = $sid "
            "CREATE (o)-[:IMPL {idx:$idx}]->(s) "
            "CREATE (s)-[:INPUT {idx:$idx}]->(o)",
            params={"opid": op_id, "sid": sid, "idx": idx})


def _decision(sdk, name="PickADatabase", **props):
    node = sdk.create_entity("event", name, eventKind="decision", **props)["node"]
    return node.get("eventId") or node.get("id")


# ── 1. the write path ───────────────────────────────────────────────────────

class TestTheWritePath:
    def test_a_decision_round_trips_draft_live_concluded_superseded(self, sdk):
        """The whole lifecycle on ONE id — the point of the reversal.

        Pre-#15147 every one of these writes raised (`refuse_event_lifecycle_state`
        refused ANY ``status`` on an :Event), which is why the same deliberation
        had to be split across a plan and a second event object.
        """
        eid = _decision(sdk, status="draft")
        assert _event_props(sdk, eid)["status"] == "draft"

        sdk.update_knowledge(eid, status="live")
        assert _event_props(sdk, eid)["status"] == "live"

        # ⛔ #15195: a decision concludes by SELECTING an option, which writes a
        # `selectedIn` edge (and stamps `endedAt` when unset). There is no
        # `outcome` field any more — it could not hold more than one choice.
        option = sdk._create_object("postgres", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, eid)
        sdk.link_entities("selectedIn", option, eid)
        stored = _event_props(sdk, eid)
        assert stored["status"] == "live"
        assert stored["endedAt"], "a selection concludes the decision"
        assert "outcome" not in stored, (
            "the `outcome` field is gone; the selection is the edge")

        # Supersession writes the word on the EARLIER event and touches nothing
        # else it recorded — the selected option must survive it.
        from tortoise.decide_wiring import participation_roles
        sdk.update_knowledge(eid, status="superseded")
        stored = _event_props(sdk, eid)
        assert stored["status"] == "superseded"
        assert participation_roles(sdk, eid)["selected"] == [option]

    def test_the_create_door_carries_a_lifecycle_word(self, sdk):
        """`create_entity(type='event')` — the door that relays from every
        create alias — accepts the word and STORES it."""
        node = sdk.create_entity("event", "Release", eventKind="deployment",
                                 status="draft")["node"]
        eid = node.get("eventId") or node.get("id")
        assert _event_props(sdk, eid)["status"] == "draft"

    def test_a_called_off_decision_records_no_selection(self, sdk):
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, status="deprecated")
        stored = _event_props(sdk, eid)
        assert stored["status"] == "deprecated"
        from tortoise.decide_wiring import participation_roles
        assert participation_roles(sdk, eid)["selected"] == []

    def test_the_update_door_refuses_a_call_off_that_kept_its_winner(self, sdk):
        """The table is enforced at the MERGE point, not on the delta alone.

        The stored node already records an outcome, so a delta carrying only the
        word must be judged against what the node will hold afterwards.
        """
        eid = _decision(sdk, status="live")
        option = sdk._create_object("opt-a", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, eid)
        sdk.link_entities("selectedIn", option, eid)
        with pytest.raises(ValueError) as info:
            sdk.update_knowledge(eid, status="deprecated")
        assert "deprecated" in str(info.value)
        # …and nothing was written: the guard runs BEFORE the write.
        assert _event_props(sdk, eid)["status"] == "live"

    def test_a_meeting_with_an_end_time_needs_no_outcome(self, sdk):
        """The table is the DECISION state model, scoped by `eventKind`.

        Refusing this would break every connector/heartbeat event in the graph —
        the over-rejection direction this repo's guards keep recording.
        """
        node = sdk.create_entity("event", "Standup", eventKind="meeting",
                                 endedAt=_DECIDED_AT)["node"]
        eid = node.get("eventId") or node.get("id")
        sdk.update_knowledge(eid, status="live")
        assert _event_props(sdk, eid)["status"] == "live"

    def test_the_outdated_flag_is_still_refused(self, sdk):
        """The reversal lifted the WORD refusal; the retired-word contract did
        not move — `outdated` names an ending without saying which one."""
        with pytest.raises(ValueError):
            sdk.update_knowledge(_decision(sdk), outdated=True)


# ── 2. the projection and the journal ──────────────────────────────────────

class TestTheJournal:
    def test_a_status_write_is_journalled_and_replays(self, sdk):
        """⛔ An Event status that does not survive `rebuild_all` is worse than no
        word at all: live and replay would disagree about whether a decision is
        current, and the parity gate would then report an unrecorded mutation for
        every write it *did* record."""
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-a",
                          status="live")
        sdk.update_knowledge(eid, status="superseded")
        before = _event_props(sdk, eid)

        sdk._get_proj().rebuild_all(os.path.dirname(str(sdk._test_log)),
                                    confirm_destructive=True)

        after = _event_props(sdk, eid)
        assert after["status"] == before["status"] == "superseded"
        assert after["endedAt"] == before["endedAt"]
        assert after["outcome"] == before["outcome"]

    def test_the_parity_gate_compares_an_event_status(self, sdk):
        """`consistency._STATUS_COMPARED_LABELS` admits Event, so a status the
        graph LOST is reported rather than read CLEAN — the 'buried behind a live
        status' shape the Object/Subject legs already catch."""
        from tortoise.consistency import check_consistency

        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-a", status="live")
        sdk.update_knowledge(eid, status="superseded")

        clean = check_consistency(str(sdk._test_log), sdk._get_proj())
        assert clean["ok"], clean

        # A graph-only burying write — no journal record to reproduce it.
        sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$e}) SET e.status='live'",
            params={"e": eid})
        dirty = check_consistency(str(sdk._test_log), sdk._get_proj())
        assert not dirty["ok"], "an Event status the graph lost was not reported"
        mismatches = dirty.get("divergent_entities") or []
        assert any(m.get("label") == "Event" and m.get("field") == "status"
                   and m.get("found") == "live" for m in mismatches), dirty


# ── 3. the reads ───────────────────────────────────────────────────────────

class TestTheReads:
    def test_the_by_name_read_returns_an_ended_decision_unconditionally(self, sdk):
        """⛔ Hiding is a CALL OPTION, never a field (note §8.8).

        The by-name/list Event read has no status filter and must not gain one:
        an agent that asks "what happened to decision D?" gets the answer whether
        or not D concluded.
        """
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, status="deprecated")
        served = sdk._get_events(eventKind="decision")
        assert [row.get("eventId") for row in served] == [eid]
        assert served[0]["status"] == "deprecated"

    def test_the_concluded_read_returns_exactly_the_SELECTION_records(self, sdk):
        """⛔ #15195: concluded = ended AND at least one `selectedIn` edge.

        "Chose nothing" is zero edges, so it is EXCLUDED from `concluded` — the
        old `outcome: "none"` sentinel used to make it look concluded.
        """
        concluded = _decision(sdk, name="A", status="live")
        option = sdk._create_object("opt-a", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, concluded)
        sdk.link_entities("selectedIn", option, concluded)
        chose_nothing = _decision(sdk, name="B", status="live")
        sdk.update_knowledge(chose_nothing, endedAt=_DECIDED_AT, status="live")
        called_off = _decision(sdk, name="C", status="live")
        sdk.update_knowledge(called_off, endedAt=_DECIDED_AT, status="deprecated")
        still_open = _decision(sdk, name="D", status="live")

        ids = {row["eventId"] for row in concluded_decisions(sdk._get_proj().g)}
        assert ids == {concluded}
        assert chose_nothing not in ids   # ended WITHOUT choosing — zero edges
        assert called_off not in ids      # ended without a selection
        assert still_open not in ids      # not ended

        ended = {row["eventId"] for row in finished_decisions(sdk._get_proj().g)}
        assert ended == {concluded, chose_nothing, called_off}
        assert still_open not in ended

    def test_search_excludes_an_ended_decision_by_default_and_honours_the_optin(self, sdk):
        """The retrieval leg learned `Event`, and the exclusion is the CALLER's.

        Asserted on the graph predicate the legs compose (the FTS leg needs a
        fulltext index the embedded engine does not carry), so the claim is about
        the actual clause and not a mock.
        """
        from tortoise.search_engine import (
            _STATUS_FILTERED_LABELS,
            _exclude_status_clause,
            _status_vocab_for,
        )

        assert "Event" in _STATUS_FILTERED_LABELS
        vocab, flag = _status_vocab_for("Event")
        assert not flag, "no Event writer sets the legacy `outdated` flag"
        clause = _exclude_status_clause("e", vocab, include_outdated_flag=flag)
        assert "deprecated" in clause and "superseded" in clause

        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, status="deprecated")

        current = sdk._get_proj().g.ro_query(
            "MATCH (e:Event {eventKind:'decision'}) WHERE " + clause +
            " RETURN e.eventId").result_set
        assert [row[0] for row in current] == [], (
            "the default (current state) leg served an ended decision")
        every = sdk._get_proj().g.ro_query(
            "MATCH (e:Event {eventKind:'decision'}) RETURN e.eventId").result_set
        assert [row[0] for row in every] == [eid], (
            "the audit opt-in must still return the ended record")


# ── 4. the re-checked gate (#7853) ─────────────────────────────────────────

class TestPromotionGate:
    def test_a_draft_decision_endpoint_blocks_operator_promotion(self, sdk):
        """`_promote_incident_operators` reads an endpoint's `status` as a
        live/draft gate. Before the reversal that read was of a prop the model
        disowned; now it is a SUPPORTED state, and its answers must still be
        right: a planned-not-opened decision is not live."""
        from tortoise.live import endpoint_permits_operator_promotion

        assert endpoint_permits_operator_promotion("draft") is False
        assert endpoint_permits_operator_promotion("live") is True
        for ending in ("deprecated", "superseded"):
            assert endpoint_permits_operator_promotion(ending) is False

    def test_an_operator_on_a_draft_decision_stays_draft(self, sdk):
        """The end-to-end shape of the gate over a SUPPORTED Event word.

        Same construction as `tests/test_13100_planned_occurrences.py` uses: a
        draft operator with an IMPL edge to each endpoint, promoted through the
        real `_promote_incident_operators` sweep.
        """
        eid = _decision(sdk, status="draft")
        live_point = sdk._create_point("statement", "a live fact")["id"]
        op = f"op-draft-decision-{eid}"
        _operator_over(sdk, (live_point, eid), op)

        promoted = sdk._promote_incident_operators(
            sdk._get_proj(), live_point, "2026-12-03T10:00:00+00:00")
        assert op not in promoted, "promoted over a draft (planned) decision"
        assert sdk._get_proj().g.ro_query(
            "MATCH (o:Point {id:$o}) RETURN o.status",
            params={"o": op}).result_set[0][0] == "draft"

    def test_the_same_operator_promotes_once_the_decision_is_live(self, sdk):
        """Control, so the negative above cannot pass vacuously."""
        eid = _decision(sdk, status="live")
        live_point = sdk._create_point("statement", "a live fact")["id"]
        op = f"op-live-decision-{eid}"
        _operator_over(sdk, (live_point, eid), op)

        promoted = sdk._promote_incident_operators(
            sdk._get_proj(), live_point, "2026-12-03T10:00:00+00:00")
        assert op in promoted, "a live decision endpoint blocked promotion"


# ── 5. the bundle door (Phase 1) ────────────────────────────────────────────

class TestTheBundleDoor:
    """`_validate_bundle` runs BEFORE anything is written, so it must reach every
    refusal the write door can raise.

    ⛔ The shape below is the one the #15147 review found: a `decision` item that
    declares `endedAt` and NO word. The door refuses it
    (`decision_state_violation`'s `word is None` branch), but Phase 1 only entered
    the table check from a status value, so it returned CLEAN and step 3 raised
    AFTER the point items had committed — the #2422/#7925 partial-mutation class
    the arm exists to close. Pinned at the OUTCOME, not only at the verdict: the
    point count is asserted unchanged, because "validation reported a problem" and
    "nothing was written" are different claims.
    """

    def _bundle(self):
        return {
            "points": [{"content": "a fact that must not be committed alone"}],
            "entities": [{
                "ref": "e1", "type": "event", "name": "NoWord",
                "eventKind": "decision",
                "endedAt": _DECIDED_AT, "outcome": "opt-1",
            }],
        }

    def test_a_decision_with_ending_fields_and_no_word_is_a_phase_1_violation(self, sdk):
        violations = sdk._validate_bundle(self._bundle())
        assert violations, "Phase 1 called a bundle clean that the write door refuses"
        assert any("endedAt" in v["message"] for v in violations), (
            f"the violation must name the declared ending fields: {violations}")

    def test_that_bundle_commits_nothing(self, sdk):
        """Same construction, run through ingest: the point must NOT land."""
        before = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        with pytest.raises(ValueError) as info:
            sdk._ingest(self._bundle())
        assert "no lifecycle word" in str(info.value), (
            "the refusal must reach the caller through Phase 1 (before any write), "
            f"not through step 3: {info.value}")
        after = sdk._get_proj().g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        assert after == before, (
            f"the point committed before the refusal ({before} -> {after}): the "
            "partial-mutation class #2422/#7925 exists to prevent")

    def test_the_same_item_with_a_word_passes_phase_1(self, sdk):
        """Control — the arm must not red a well-formed decision."""
        bundle = self._bundle()
        bundle["entities"][0]["status"] = "live"
        assert sdk._validate_bundle(bundle) == []

    @pytest.mark.parametrize("status", [
        "deprecated", "superseded", "DEPRECATED", "SUPERSEDED",
        " archived ", "retracted", _SpoofedStatus("deprecated"),
    ])
    def test_selectedIn_to_a_called_off_decision_is_refused_in_phase_1(
            self, sdk, status):
        """#15608: the bundle connections leg must reach the selection door's
        target refusal, with ZERO partial writes."""
        bundle = {
            "points": [{"ref": "opt", "content": "the chosen option"}],
            "entities": [{
                "ref": "d1", "type": "event", "name": "D1",
                "eventKind": "decision", "status": status,
                "endedAt": _DECIDED_AT,
            }],
            "connections": [{
                "from": "opt", "to": "d1", "relation": "selectedIn",
            }],
        }
        violations = sdk._validate_bundle(bundle)
        assert violations, "Phase 1 called a refused selectedIn bundle clean"
        assert any("selectedIn" in v["message"] for v in violations), violations
        g = sdk._get_proj().g
        before_points = g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        before_events = g.ro_query(
            "MATCH (e:Event) RETURN count(e)").result_set[0][0]
        with pytest.raises(ValueError, match="selectedIn"):
            sdk._ingest(bundle)
        assert g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0] == before_points
        assert g.ro_query(
            "MATCH (e:Event) RETURN count(e)").result_set[0][0] == before_events

    def test_a_valid_selectedIn_bundle_concludes_and_self_heals(self, sdk):
        """#15608: the bundle route now stamps `endedAt` and heals the menu."""
        bundle = {
            "points": [{"ref": "opt", "content": "the chosen option"}],
            "entities": [{
                "ref": "d1", "type": "event", "name": "D1",
                "eventKind": "decision", "status": "live",
            }],
            "connections": [{
                "from": "opt", "to": "d1", "relation": "selectedIn",
            }],
        }
        result = sdk._ingest(bundle, granularity="granular")
        option_id = result["ids"]["points"][0]
        decision_id = result["ids"]["entities"][0]
        assert result["created"]["connections"] == 1, result
        conn_entry = next(
            r for r in result["results"]
            if r["section"] == "connections")["result"]
        assert conn_entry.get("concluded"), (
            "the bundle reply must echo that the decision was concluded")
        assert conn_entry.get("added_to_menu"), (
            "the bundle reply must echo the menu edge it supplied")
        assert "close_readings" in conn_entry, conn_entry
        for key in ("concluded", "added_to_menu", "close_readings"):
            assert key not in result["ids"]["connections"][0], (
                "the docs-stable ids connection shape grew " + key)
        stored = _event_props(sdk, decision_id)
        assert stored.get("endedAt"), (
            "a bundle selectedIn edge did not conclude the decision (#15608)")
        g = sdk._get_proj().g
        for predicate in ("selectedIn", "consideredIn"):
            count = g.ro_query(
                f"MATCH (o)-[:{predicate}]->(d:Event) "
                "WHERE o.id = $o AND (d.id = $d OR d.eventId = $d) "
                "RETURN count(o)",
                params={"o": option_id, "d": decision_id},
            ).result_set[0][0]
            assert count == 1, (predicate, count)

    def test_selectedIn_to_a_non_decision_or_missing_target_is_refused_phase_1(
            self, sdk):
        """#15608: every Phase-1 refusal class, each with ZERO partial writes."""
        bad_bundles = [
            {
                "points": [{"ref": "opt", "content": "the chosen option"}],
                "entities": [{
                    "ref": "d1", "type": "event", "name": "NotADecision",
                    "eventKind": "occurrence", "status": "live",
                }],
                "connections": [{
                    "from": "opt", "to": "d1", "relation": "selectedIn",
                }],
            },
            {
                "points": [
                    {"ref": "opt", "content": "the chosen option"},
                    {"ref": "tgt", "content": "not an event at all"},
                ],
                "connections": [{
                    "from": "opt", "to": "tgt", "relation": "selectedIn",
                }],
            },
            {
                "points": [{"ref": "opt", "content": "the chosen option"}],
                "connections": [{
                    "from": "opt", "to": "no-such-decision-target",
                    "relation": "selectedIn",
                }],
            },
            {
                "points": [{"ref": "opt", "content": "the chosen option"}],
                "entities": [{
                    "ref": "d1", "type": "event", "name": "SpoofedKind",
                    "eventKind": _SpoofedKind("occurrence"),
                    "status": "live",
                }],
                "connections": [{
                    "from": "opt", "to": "d1", "relation": "selectedIn",
                }],
            },
        ]
        g = sdk._get_proj().g
        before_points = g.ro_query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        before_events = g.ro_query(
            "MATCH (e:Event) RETURN count(e)").result_set[0][0]
        for bundle in bad_bundles:
            violations = sdk._validate_bundle(bundle)
            assert violations, bundle
            assert any("selectedIn" in v["message"] for v in violations), (
                bundle, violations)
            with pytest.raises(ValueError, match="selectedIn"):
                sdk._ingest(bundle)
            assert g.ro_query(
                "MATCH (p:Point) RETURN count(p)").result_set[0][0] == before_points
            assert g.ro_query(
                "MATCH (e:Event) RETURN count(e)").result_set[0][0] == before_events

    def test_external_selectedIn_bundle_dedups_and_keeps_historical_end(self, sdk):
        """#15608: external target path + created/deduped accounting on retry."""
        decision_id = _decision(sdk, name="ExternalDecision", status="live")
        bundle = {
            "points": [{"ref": "opt", "content": "external chosen option"}],
            "connections": [{
                "from": "opt", "to": decision_id, "relation": "selectedIn",
            }],
        }
        first = sdk._ingest(bundle)
        assert first["created"]["connections"] == 1, first
        assert first["deduped"]["connections"] == 0, first
        ended_at = _event_props(sdk, decision_id)["endedAt"]
        assert ended_at

        second = sdk._ingest(bundle)
        assert second["created"]["connections"] == 0, second
        assert second["deduped"]["connections"] == 1, second
        assert _event_props(sdk, decision_id)["endedAt"] == ended_at
        g = sdk._get_proj().g
        option_id = first["ids"]["points"][0]
        for predicate in ("selectedIn", "consideredIn"):
            count = g.ro_query(
                f"MATCH (o)-[:{predicate}]->(d:Event) "
                "WHERE o.id = $o AND (d.id = $d OR d.eventId = $d) "
                "RETURN count(o)",
                params={"o": option_id, "d": decision_id},
            ).result_set[0][0]
            assert count == 1, (predicate, count)


# ── 5. the STATE-OP door (the repair #15179's review measured) ───────────────


class TestTheStateOpDoor:
    """A `EntityMutated` state op is a WRITE DOOR onto a decision's row.

    The table judges the triple that will RESULT, and a restatus record carries
    the DELTA only — one or two of ``status``/``endedAt``/``outcome``. Before this
    repair the arm read ``eventKind`` off the state map (absent), so
    ``names_a_decision(None)`` was False, ARM 2 never ran, and only the four-word
    arm applied. Measured at the reviewed head: a concluded decision accepted
    ``state={"status": "deprecated"}`` and stored exactly the row §4.5 declares
    impossible, and a called-off decision accepted ``state={"status": "live"}``
    and became the ambiguity the outcome slot exists to remove. Nothing reds on
    those rows — the consistency gate compares the WORD, and the word is legal;
    the COMBINATION is what only the table judges.
    """

    def _api(self, sdk):
        from tortoise.api import EventAPI
        from tortoise.log import EventLog
        return EventAPI(
            EventLog(os.path.join(sdk._test_root, "stateop.jsonl")),
            initiated_by="user", projection=sdk._get_proj())

    def _restatus(self, api, eid, **state):
        api.emit_belief("EntityMutated", id=eid, label="Event", op="restatus",
                        state=state)

    def test_a_call_off_cannot_land_on_a_decision_that_SELECTED(self, sdk):
        """⛔ The rule the TABLE cannot express, because a selection is EDGES.

        `deprecated` + `endedAt` is a legal row on its own, so only the selection
        count separates "we chose, then called it off" — impossible without
        retracting the choice — from "we called off an open deliberation".
        """
        eid = _decision(sdk, status="live")
        option = sdk._create_object("opt-a", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, eid)
        sdk.link_entities("selectedIn", option, eid)
        before = _event_props(sdk, eid)
        with pytest.raises(ValueError, match="already SELECTED"):
            self._restatus(self._api(sdk), eid, status="deprecated")
        assert _event_props(sdk, eid) == before, (
            "the refusal must precede the write (the atomicity rule every guard "
            "beside this one states)")

    def test_a_called_off_decision_can_be_REOPENED_as_live(self, sdk):
        """⛔ The #15195 change, stated as a test.

        Under the removed `outcome` field, `live` + `endedAt` was AMBIGUOUS —
        concluded, or a called-off record wrongly restated? — so the door refused
        it. With the selection in edges the ambiguity is gone: `live` + `endedAt`
        is *concluded with zero selection edges*, which is exactly what reopening
        a called-off decision produces. The read is no longer a guess.
        """
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, status="deprecated")
        # the reopen: the same end time, the word back to `live`
        self._restatus(self._api(sdk), eid, status="live")
        after = _event_props(sdk, eid)
        assert after["status"] == "live"
        from tortoise.decide_wiring import participation_roles
        assert participation_roles(sdk, eid)["selected"] == [], (
            "reopened with nothing chosen — zero selection edges, not a sentinel")

    def test_the_emit_chokepoint_refuses_the_same_row(self, sdk):
        """`_emit` is reachable too, so the refusal cannot live on one door."""
        eid = _decision(sdk, status="live")
        option = sdk._create_object("opt-a", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, eid)
        sdk.link_entities("selectedIn", option, eid)
        with pytest.raises(ValueError, match="already SELECTED"):
            self._api(sdk)._emit(
                "EntityMutated", {"id": eid, "label": "Event",
                                  "op": "restatus",
                                  "state": {"status": "deprecated"}})

    def test_a_re_record_cannot_land_the_same_impossible_row(self, sdk):
        """The SAME root cause, one arm over: `EventRecorded` on an existing id.

        `_upsert_event` MERGEs by `id`/`eventId`, so a re-record is an UPDATE of
        the node's declared keys — and judged on the declared half alone the
        caller's `deprecated` looks like the legal "called off" row while the node
        still carries its selection edges.
        """
        eid = _decision(sdk, status="live")
        option = sdk._create_object("opt-a", objectKind="WorkItem")["id"]
        sdk.link_entities("consideredIn", option, eid)
        sdk.link_entities("selectedIn", option, eid)
        before = _event_props(sdk, eid)
        with pytest.raises(ValueError, match="already SELECTED"):
            self._api(sdk).emit_belief(
                "EventRecorded", id=eid, eventKind="decision",
                status="deprecated", endedAt=_DECIDED_AT,
                content="re-recorded", startedAt=_DECIDED_AT)
        assert _event_props(sdk, eid) == before, "refused BEFORE the write"

    def test_the_legal_conclude_still_lands(self, sdk):
        """Control: no over-block on the row the table DEFINES.

        The state map declares no word, so the word can only come from the node —
        which is why the stored half carries ``status`` as well as the triple.
        """
        eid = _decision(sdk, status="live")
        self._restatus(self._api(sdk), eid, endedAt=_DECIDED_AT, outcome="opt-z")
        row = _event_props(sdk, eid)
        assert (row["status"], row["endedAt"], row["outcome"]) == (
            "live", _DECIDED_AT, "opt-z")


class TestTheStoredHalvesCost:
    def test_a_transport_outage_does_not_escape_the_eager_arm(self, sdk,
                                                              monkeypatch):
        """#15179 review F2 — a degrade guard must catch what the transport RAISES.

        The arm's fallback was `except OSError`, and the class a FalkorDB outage
        actually raises is `redis.exceptions.ConnectionError`, whose MRO is
        `[ConnectionError, RedisError, Exception]` — so the guard could never fire
        and `emit_belief` died exactly as it would have without it. The premise is
        ASSERTED first, so the day redis's hierarchy changes this test says so
        instead of quietly passing on a revived hole.
        """
        import redis

        from tortoise import decision_lifecycle
        from tortoise.api import EventAPI
        from tortoise.log import EventLog


        assert not issubclass(redis.exceptions.ConnectionError, OSError), (
            "the F2 premise: ConnectionError is not an OSError, which is why "
            "`except OSError` was inert")

        eid = _decision(sdk, status="live")

        def _boom(graph, event_id):
            raise redis.exceptions.ConnectionError("the graph is down")

        monkeypatch.setattr(decision_lifecycle, "stored_event_lifecycle", _boom)
        api = EventAPI(EventLog(os.path.join(sdk._test_root, "outage.jsonl")),
                       initiated_by="user", projection=sdk._get_proj())
        # Declares a lifecycle key, so the read IS attempted and the outage lands
        # in the arm under test. Before the fix this raised out of the door.
        api.emit_belief("EventRecorded", id=eid, eventKind="decision",
                        content="an outage", startedAt=_DECIDED_AT,
                        status="deprecated", endedAt=_DECIDED_AT)
        # …and nothing was written: the commit-point re-read refuses before the
        # fold, so an outage can never land a half-judged row.
        assert _event_props(sdk, eid)["status"] == "live"

    def test_a_re_record_that_declares_no_state_does_not_read_the_node(self, sdk):
        """The read is gated on a DECLARED lifecycle key, and both sides matter.

        Without the gate every `EventRecorded` write would judge the stored
        triple, so re-recording a LEGACY illegal row — `_upsert_event` MERGEs, and
        ingest re-runs over ids that already exist — would be refused while
        changing no state at all. Pinned on the OUTCOME: the row the call did not
        touch must still be there afterwards.
        """
        from tortoise.api import EventAPI
        from tortoise.log import EventLog

        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-a",
                             status="live")
        # A row no live door can mint today, written under the guard's nose —
        # the shape every deployment that ran an earlier head still carries.
        sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$e}) SET e.status = 'deprecated'",
            params={"e": eid})
        api = EventAPI(
            EventLog(os.path.join(sdk._test_root, "reingest.jsonl")),
            initiated_by="user", projection=sdk._get_proj())
        api.emit_belief("EventRecorded", id=eid, eventKind="decision",
                        content="re-ingested", startedAt=_DECIDED_AT)
        row = _event_props(sdk, eid)
        assert (row["status"], row["outcome"]) == ("deprecated", "opt-a"), row


class TestTheStoredHalf:
    def test_a_delta_without_the_word_is_judged_against_the_stored_word(self, sdk):
        """#15179 review: the update door's stored read omitted `status`.

        A delta that declares only ``outcome``/``endedAt`` then made the table
        see ``word=None`` on a node that HAS a word, and refused the most natural
        conclude correction as "declares `endedAt`/`outcome` but no lifecycle
        word" — an over-block whose DIAGNOSIS is false, which is the class this
        file's guards keep recording.
        """
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-a",
                             status="live")
        sdk.update_knowledge(eid, outcome="opt-b")
        row = _event_props(sdk, eid)
        assert (row["status"], row["endedAt"], row["outcome"]) == (
            "live", _DECIDED_AT, "opt-b")

    def test_the_read_legs_and_the_write_predicate_agree_on_the_kind(self, sdk):
        """#15179 review P2 — one scope, two answers, in one change.

        The write predicate tolerates a NAMESPACED kind (``core:decision``,
        ``pkg:x:decision``: the segment after the LAST colon is the local name a
        pack declares) and a decision written that way was table-ENFORCED at the
        door while ABSENT from both reads — so the rows the table protects were
        invisible to the readers that serve them.

        Graded through BOTH ends at once, over spelling the acceptance boundary
        from either side, so an edit to the Python predicate or to the Cypher
        mirror reds here rather than drifting silently.
        """
        from tortoise.lifecycle_vocabulary import names_a_decision

        # ⛔ THE WHITESPACE SPELLINGS ARE #15179 REVIEW F3 AND BELONG IN THIS
        # LIST: Cypher's `trim()` removes SPACES while `names_a_decision` calls
        # `.strip()`, which removes every whitespace character — so a tab-,
        # newline-, `\r`- or `\x0b…\x0c`-padded kind was TABLE-ENFORCED at the
        # write door and invisible to both reads. The interior case is here to
        # keep the normalisation STRICT: mapping whitespace to a space must not
        # make `'deci\tsion'` a decision on either side.
        # ⛔ F3's FULL SET, and it is DERIVED rather than listed: Python's
        # `.strip()` removes every character `str.isspace()` names — 29 of them,
        # including `0x1c`-`0x1f`, `0x85`, `0xa0`, `0x1680`, the `0x2000`-`0x200a`
        # spaces, `0x2028`/`0x2029`, `0x202f`, `0x205f` and `0x3000` — so the
        # walk enumerates them from the runtime instead of trusting a hand-list
        # that could miss one (which is exactly how the ASCII-only version got
        # in). A CYPHER MIRROR CANNOT PASS THIS: the 28-deep `replace()` chain
        # needed to reproduce `.strip()` times out on FalkorDB (measured), which
        # is why the rule is applied in Python and the Cypher half is only a
        # superset prefilter.
        _ws = tuple(chr(c) for c in range(0x110000) if chr(c).isspace())
        kinds = ["decision", "DECISION", " decision ", "core:decision",
                 "pkg:x:decision", "decision_x", "core:notdecision", "point",
                 "deci\tsion", "core:decision\t"]
        kinds += [f"{w}decision" for w in _ws]
        kinds += [f"decision{w}" for w in _ws]
        g = sdk._get_proj().g
        ids: dict[str, str] = {}
        for idx, kind in enumerate(kinds):
            eid = f"kind-scope-{idx}"
            g.query(
                "CREATE (e:Event {eventId:$id, eventKind:$k, status:'live', "
                "endedAt:$t, startedAt:$t})",
                params={"id": eid, "k": kind, "t": _DECIDED_AT})
            # A `selectedIn` edge, because `concluded` now means "chose something"
            # (#15195) — the walk is about the KIND scope, not about selection.
            g.query(
                "MATCH (e:Event {eventId:$id}) "
                "CREATE (o:Object {id:$oid, objectKind:'ps:feature'})"
                "-[:selectedIn]->(e)",
                params={"id": eid, "oid": f"opt-{idx}"})
            ids[kind] = eid

        # `limit` is explicit and generous: the default is 50, and this walk
        # seeds one row per whitespace character on both edges, so a default
        # would truncate the population and read as a disagreement (measured —
        # it did, on `0x2002`, before this was passed).
        _cap = len(kinds) + 10
        concluded = {r["eventId"] for r in concluded_decisions(g, limit=_cap)}
        finished = {r["eventId"] for r in finished_decisions(g, limit=_cap)}
        for kind, eid in ids.items():
            expected = names_a_decision(kind)
            assert (eid in concluded) is expected, (
                f"`concluded_decisions` and `names_a_decision` disagree about "
                f"{kind!r}: predicate={expected}, read={eid in concluded}")
            assert (eid in finished) is expected, (
                f"`finished_decisions` and `names_a_decision` disagree about "
                f"{kind!r}: predicate={expected}, read={eid in finished}")
