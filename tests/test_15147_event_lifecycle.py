"""#15147 S2 — an event carries a lifecycle, and it LIFTS cleanly.

The reversal (owner ruling 2026-12-03; design of record
``docs/plans/2026-12-03-decision-process-and-options.md`` §1.1) gives ``:Event``
the same four-word lifecycle every knowledge kind carries, so a deliberation's
pre-open, open, concluded and called-off states read through ONE id. This file
pins the four surfaces the note says lifting it costs, and the read rule the
reversal deliberately keeps:

1. **the write path** — ``draft`` → ``live`` → ``endedAt``+``outcome`` →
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

Plus the read rule that SURVIVES #13100 as a rule rather than a refusal: a dated
fact's payload and ``startedAt`` are never edited; a revised decision is a NEW
decision event, and the only write that touches an earlier event's word is
supersession (the second OVERRIDES line).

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
    rows = sdk._get_proj().g.query(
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

        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-postgres",
                          status="live")
        stored = _event_props(sdk, eid)
        assert stored["status"] == "live"
        assert stored["endedAt"] == _DECIDED_AT
        assert stored["outcome"] == "opt-postgres"

        # Supersession writes the word on the EARLIER event — the second
        # OVERRIDES line — and touches nothing else it recorded.
        sdk.update_knowledge(eid, status="superseded")
        stored = _event_props(sdk, eid)
        assert stored["status"] == "superseded"
        assert stored["outcome"] == "opt-postgres"
        assert stored["endedAt"] == _DECIDED_AT

    def test_the_create_door_carries_a_lifecycle_word(self, sdk):
        """`create_entity(type='event')` — the door that relays from every
        create alias — accepts the word and STORES it."""
        node = sdk.create_entity("event", "Release", eventKind="deployment",
                                 status="draft")["node"]
        eid = node.get("eventId") or node.get("id")
        assert _event_props(sdk, eid)["status"] == "draft"

    def test_a_called_off_decision_records_no_outcome(self, sdk):
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, status="deprecated")
        stored = _event_props(sdk, eid)
        assert stored["status"] == "deprecated"
        assert "outcome" not in stored or stored["outcome"] is None

    def test_the_update_door_refuses_a_call_off_that_kept_its_winner(self, sdk):
        """The table is enforced at the MERGE point, not on the delta alone.

        The stored node already records an outcome, so a delta carrying only the
        word must be judged against what the node will hold afterwards.
        """
        eid = _decision(sdk, status="live")
        sdk.update_knowledge(eid, endedAt=_DECIDED_AT, outcome="opt-a", status="live")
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

    def test_the_concluded_read_returns_exactly_the_outcome_records(self, sdk):
        concluded = _decision(sdk, name="A", status="live")
        sdk.update_knowledge(concluded, endedAt=_DECIDED_AT, outcome="opt-a",
                          status="live")
        chose_nothing = _decision(sdk, name="B", status="live")
        sdk.update_knowledge(chose_nothing, endedAt=_DECIDED_AT,
                          outcome="none", status="live")
        called_off = _decision(sdk, name="C", status="live")
        sdk.update_knowledge(called_off, endedAt=_DECIDED_AT, status="deprecated")
        still_open = _decision(sdk, name="D", status="live")

        ids = {row["eventId"] for row in concluded_decisions(sdk._get_proj().g)}
        assert ids == {concluded, chose_nothing}
        assert called_off not in ids      # ended without an outcome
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

        current = sdk._get_proj().g.query(
            "MATCH (e:Event {eventKind:'decision'}) WHERE " + clause +
            " RETURN e.eventId").result_set
        assert [row[0] for row in current] == [], (
            "the default (current state) leg served an ended decision")
        every = sdk._get_proj().g.query(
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
        assert sdk._get_proj().g.query(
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
    declares `(endedAt, outcome)` and NO word. The door refuses it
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
        before = sdk._get_proj().g.query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        with pytest.raises(ValueError) as info:
            sdk._ingest(self._bundle())
        assert "no lifecycle word" in str(info.value), (
            "the refusal must reach the caller through Phase 1 (before any write), "
            f"not through step 3: {info.value}")
        after = sdk._get_proj().g.query(
            "MATCH (p:Point) RETURN count(p)").result_set[0][0]
        assert after == before, (
            f"the point committed before the refusal ({before} -> {after}): the "
            "partial-mutation class #2422/#7925 exists to prevent")

    def test_the_same_item_with_a_word_passes_phase_1(self, sdk):
        """Control — the arm must not red a well-formed decision."""
        bundle = self._bundle()
        bundle["entities"][0]["status"] = "live"
        assert sdk._validate_bundle(bundle) == []
