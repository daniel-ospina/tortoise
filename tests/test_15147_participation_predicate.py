"""#15147 S4 — the participation predicate: ONE predicate, the role DERIVED.

The design (`docs/plans/2026-12-03-decision-process-and-options.md` §3) names three
role words — `considered` / `selected` / `rejected` — and originally put them on the
participation edge. The owner's 2026-12-04 ruling settles that the role needs **no
carrier**: the menu is one declared predicate, the selection is the decision event's
own `outcome` slot, and `rejected` is derived.

⛔ WHAT THESE TESTS ARE FOR, measured rather than stylistic. Three failure modes are
invisible to every other suite at this head:

  1. **A menu edge that dies at the next rebuild.** A predicate the structural-edge
     lane can WRITE but has not classified into
     `RECORD_CARRIED_STRUCTURAL_RELS` is live-only: the edge exists until
     `rebuild_all`, then it is gone and *"what did we weigh"* with it. Nothing reds —
     the write succeeded.
  2. **A menu that is only expressible for one label.** The menu used to be a
     hardcoded `aboutObject`, so an option that is a `:Point` or a `:Subject` got a
     mis-typed edge (a label-typed rel against `STRUCTURAL_REL_LABELS`) with no
     warning. The menu must work for all four epistemic labels, so this test builds
     one over an `:Object`, a `:Point` and a `:Subject`.
  3. **A role that is stored instead of derived**, or derived two-way. A two-way
     `rejected = in the menu and not the selection` makes `considered` unreachable
     and silently asserts that an OPEN decision already passed over everything it is
     still weighing. `considered` is asserted explicitly for that reason.
"""
from __future__ import annotations

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    """A real SDK over an embedded graph WITH a JSONL journal (so edges emit)."""
    journal = tmp_path / "journal.jsonl"
    client = TortoiseSDK(str(tmp_path / "participation.db"),
                         event_log_path=str(journal))
    try:
        yield client, journal
    finally:
        client.close()


def _menu_world(sdk):
    """One option per epistemic label, plus the decision event.

    The three options are deliberately created through their own doors — an
    option is *whatever entity already exists*, never re-minted by the decision
    writer (#15147 S5).
    """
    obj = sdk._create_object("considered object option", objectKind="WorkItem")
    point = sdk._create_point("claim", "considered point option",
                              pointKind="statement")
    subj = sdk._create_subject("considered-subject-option")
    decision = sdk._create_event("the decision", eventKind="decision")
    ids = {
        "object": obj["id"],
        "point": point["id"],
        "subject": subj["id"],
        "decision": decision.get("eventId") or decision["id"],
    }
    for label in ("object", "point", "subject"):
        created = sdk._create_edge("consideredIn", ids[label], ids["decision"])
        assert created["created"] is True, (label, created)
    return ids


def _edge_pairs(sdk, predicate="consideredIn"):
    rows = sdk._get_proj().g.ro_query(
        f"MATCH (a)-[r:{predicate}]->(b) "
        "RETURN coalesce(a.id, a.name), coalesce(b.id, b.eventId) "
    ).result_set
    return {(row[0], row[1]) for row in rows}


def _select(sdk, decision_id, option_ids, at="2026-12-04T00:00:00Z"):
    """Conclude a decision by SELECTING options — the #15195 write.

    Since #15195 a decision's selection is its `selectedIn` EDGES, not an
    `outcome` slot: one edge per chosen option, so several (a pool) and none
    (concluded without choosing) are both ordinary. This goes through the public
    door, so the fixture exercises the same path a caller does — the door also
    stamps `endedAt` and self-heals the menu edge.
    """
    for option_id in option_ids:
        sdk.link_entities("selectedIn", option_id, decision_id)
    return at


class TestTheMenuIsOnePredicate:
    def test_the_menu_is_label_agnostic_and_survives_a_rebuild(self, sdk, tmp_path):
        """All three labels, then `rebuild_all` — the edges are still there.

        The rebuild leg is the one that matters (this is failure mode 1): it is
        the ONLY thing that proves the edge is carried by the record. A predicate
        missing from `RECORD_CARRIED_STRUCTURAL_RELS` passes every assertion
        before the rebuild and loses the menu here.
        """
        client, _journal = sdk
        ids = _menu_world(client)
        before = _edge_pairs(client)
        assert before == {
            (ids["object"], ids["decision"]),
            (ids["point"], ids["decision"]),
            (ids["subject"], ids["decision"]),
        }, before

        proj = client._get_proj()
        report = proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert report is not None

        after = _edge_pairs(client)
        assert after == before, (
            "the decision menu did not survive `rebuild_all` — the predicate is "
            "writable but not RECORD-CARRIED, so the edges are live-only and "
            f"\"what did we weigh\" dies with the next rebuild: {before} -> {after}")

    def test_the_menu_predicate_is_not_the_schema_attendee_rel(self):
        """`participatesIn` means `schema:attendee` (`Subject -> Event`) and is
        written AUTOMATICALLY by the event write path from the participant list —
        reusing it would say an option ATTENDED the decision. The menu is its own
        predicate, declared in both sets the drift tests read."""
        from tortoise.decide_wiring import PARTICIPATION_PREDICATE
        from tortoise.projection.edges import (
            _VALID_EDGE_PREDICATES,
            RECORD_CARRIED_STRUCTURAL_RELS,
        )

        assert PARTICIPATION_PREDICATE == "consideredIn"
        assert PARTICIPATION_PREDICATE != "participatesIn"
        for declared in (_VALID_EDGE_PREDICATES, RECORD_CARRIED_STRUCTURAL_RELS):
            assert PARTICIPATION_PREDICATE in declared, (
                "the menu predicate must be declared in every set the drift "
                "tests check — a writable-but-uncarried predicate is live-only")


class TestTheRoleIsDerived:
    def test_a_concluded_decision_selects_one_and_passes_over_the_rest(self, sdk):
        """THE BOTH-CASES ASSERTION: one member selected, the others rejected.

        This is the pair a stored role can get wrong — and the pair a two-way
        derivation cannot tell apart from an open decision.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        # Conclude the decision by SELECTING the POINT option.
        _select(client, ids["decision"], [ids["point"]])

        derived = participation_roles(client, ids["decision"])
        assert derived["roles"] == {
            ids["point"]: "selected",
            ids["object"]: "rejected",
            ids["subject"]: "rejected",
        }, derived
        assert derived["selected"] == [ids["point"]]
        assert derived["selected_not_in_menu"] == []

        # ⛔ The derivation is a READ: nothing wrote a role anywhere.
        stored = client._get_proj().g.ro_query(
            "MATCH (a)-[r:consideredIn]->() RETURN properties(r)"
        ).result_set
        assert all(not props for (props,) in stored), (
            "a role was STORED on a participation edge — the role is derived; a "
            f"stored copy is a cache that can only disagree: {stored}")

    def test_an_open_decision_has_not_passed_over_anything(self, sdk):
        """`considered` must be REACHABLE.

        A two-way `rejected = in the menu and not the selection` reports every
        option of an OPEN decision as rejected — asserting a verdict the record
        does not contain. The design's third word exists precisely for this.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)

        derived = participation_roles(client, ids["decision"])
        assert derived["roles"] == {
            ids["object"]: "considered",
            ids["point"]: "considered",
            ids["subject"]: "considered",
        }, derived
        assert derived["selected"] == []

    def test_concluded_with_NO_selection_rejects_the_whole_menu(self, sdk):
        """⛔ "Concluded without choosing" is ZERO selection edges (#15195).

        It is a DIFFERENT record from "still open" — the difference is
        `endedAt` — and every weighed option was passed over.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        # End it without selecting anything: `live` + `endedAt` is legal, and
        # the absence of selection edges is the "chose nothing" record.
        client.update_knowledge(ids["decision"], status="live",
                                endedAt="2026-12-04T00:00:00Z")

        derived = participation_roles(client, ids["decision"])
        assert set(derived["roles"].values()) == {"rejected"}, derived
        assert derived["selected"] == []

    def test_a_POOL_selects_several_out_of_one_menu(self, sdk):
        """⛔ The case the removed `outcome` string could not express.

        A decision that ratifies more than one option is ordinary: several
        `selectedIn` edges. Under the old single-valued field the second choice
        was derived as `rejected` — which is why the field is gone.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        _select(client, ids["decision"], [ids["point"], ids["object"]])

        derived = participation_roles(client, ids["decision"])
        assert derived["roles"] == {
            ids["point"]: "selected",
            ids["object"]: "selected",
            ids["subject"]: "rejected",
        }, derived
        assert sorted(derived["selected"]) == sorted([ids["point"], ids["object"]])

    def test_selecting_something_not_weighed_SUPPLIES_the_menu_edge(self, sdk):
        """⛔ AX rule 1: a legible intent in an illegible form is SELF-HEALED.

        "We selected X" is legible and unambiguous — X was necessarily weighed —
        so the door SUPPLIES the missing `consideredIn` edge and ECHOES it, rather
        than refusing or writing an inconsistent record.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        stranger = client._create_object("never weighed",
                                        objectKind="WorkItem")["id"]

        result = client.link_entities("selectedIn", stranger, ids["decision"])

        assert result["added_to_menu"]["relation"] == "consideredIn", result
        derived = participation_roles(client, ids["decision"])
        assert derived["selected"] == [stranger], derived
        assert derived["selected_not_in_menu"] == [], (
            "the door supplied the menu edge, so the record is CONSISTENT")
        # …and the supplied option is not read as passed over
        assert derived["roles"][stranger] == "selected", derived

    def test_the_menu_echo_is_not_reported_when_the_edge_was_NOT_written(self, sdk):
        """⛔ AX rule 1: a supplied meaning must not be a fiction.

        `create_edge` returns `created: False` (no raise) when it cannot resolve an
        endpoint, and its resolver is WIDER than the `s.id = $sid` probe that
        decides the menu edge is missing (`id|eventId|url` for the source). So an
        echo written unconditionally reports `added_to_menu` beside
        `created: False` — claiming a menu edge was supplied when none was written.
        """
        client, _journal = sdk
        ids = _menu_world(client)

        result = client.link_entities("selectedIn", "no-such-object-anywhere",
                                      ids["decision"])

        assert result["created"] is False, result
        assert "added_to_menu" not in result, (
            "the reply claims a menu edge was supplied, but none was written")

    def test_an_unresolvable_option_leaves_the_decision_OPEN(self, sdk):
        """#15676: a selection naming nothing must not conclude the decision.

        `create_edge` answers `created: False` (no raise) for an unresolvable
        endpoint, and the door used to stamp `endedAt` BEFORE that write — so a
        typo'd option id concluded the decision and derived every weighed option
        as `rejected`.
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)

        result = client.link_entities(
            "selectedIn", "no-such-object-anywhere", ids["decision"])

        assert result["created"] is False, result
        for key in ("concluded", "added_to_menu", "close_readings"):
            assert key not in result, (key, result)
        row = client._get_proj().g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt, d.status",
            params={"d": ids["decision"]},
        ).result_set[0]
        assert not row[0], (
            "the decision was stamped as concluded beside a selection edge that "
            "never landed (#15676)")
        derived = participation_roles(client, ids["decision"])
        assert set(derived["roles"].values()) == {"considered"}, derived
        assert derived["selected"] == []

    def test_an_interrupted_selection_retry_converges_and_keeps_the_end(self,
                                                                       sdk):
        """#15676: an interrupted write leaves the decision OPEN, and a retry
        concludes it cleanly while preserving a historical `endedAt`. """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        original = client._create_edge

        def _interrupt(relation, from_id, to_id):
            if relation == "selectedIn":
                raise RuntimeError("interrupted just before selectedIn write")
            return original(relation, from_id, to_id)

        client._create_edge = _interrupt
        try:
            with pytest.raises(RuntimeError, match="interrupted"):
                client.link_entities("selectedIn", ids["point"], ids["decision"])
        finally:
            client._create_edge = original

        row = client._get_proj().g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt", params={"d": ids["decision"]},
        ).result_set[0]
        assert not row[0], "an interrupted write left the decision concluded"
        derived = participation_roles(client, ids["decision"])
        assert set(derived["roles"].values()) == {"considered"}, derived

        # Retry: the edge lands, the decision concludes, the menu is intact.
        retried = client.link_entities(
            "selectedIn", ids["point"], ids["decision"])
        assert retried["created"] is True, retried
        assert retried.get("concluded"), retried
        decided_at = client._get_proj().g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt", params={"d": ids["decision"]},
        ).result_set[0][0]
        assert decided_at, "the retry did not conclude the decision"
        derived = participation_roles(client, ids["decision"])
        assert derived["roles"][ids["point"]] == "selected", derived
        assert derived["roles"][ids["object"]] == "rejected", derived

        # A second retry is idempotent and keeps the original end time.
        again = client.link_entities(
            "selectedIn", ids["point"], ids["decision"])
        assert again["created"] is True, again
        assert "concluded" not in again, (
            "an already-set historical endedAt was overwritten by a retry")
        assert client._get_proj().g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt", params={"d": ids["decision"]},
        ).result_set[0][0] == decided_at

    def test_a_selection_keeps_an_already_set_historical_end(self, sdk):
        """#15676: `endedAt` already present is preserved, never re-stamped."""
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        historical = "2026-11-01T00:00:00Z"
        client.update_knowledge(ids["decision"], status="live",
                                endedAt=historical)

        result = client.link_entities(
            "selectedIn", ids["point"], ids["decision"])

        assert result["created"] is True, result
        assert "concluded" not in result, result
        stored = client._get_proj().g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt", params={"d": ids["decision"]},
        ).result_set[0][0]
        assert stored == historical, stored
        assert participation_roles(client, ids["decision"])["selected"] == [
            ids["point"]]

    def test_a_SELECTION_with_no_menu_edge_is_still_REPORTED_by_the_read(self, sdk):
        """⛔ The read keeps its distinct state, so rule 2's "do not flatten" holds.

        The door prevents the shape; a record written some other way (a raw edge,
        or a record older than the rule) must not read as "nothing was selected".
        """
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        stranger = client._create_object("never weighed",
                                        objectKind="WorkItem")["id"]
        # The RAW write the door refuses to make — no `consideredIn` edge.
        client._get_proj().g.query(
            "MATCH (s:Object {id:$sid}),(d:Event {id:$did}) "
            "MERGE (s)-[:selectedIn]->(d)",
            params={"sid": stranger, "did": ids["decision"]},
        )

        derived = participation_roles(client, ids["decision"])
        assert derived["selected_not_in_menu"] == [stranger], derived
        assert stranger not in derived["roles"], (
            "a selection outside the menu is NOT a menu role")

    def test_a_selection_on_a_CALLED_OFF_decision_is_refused(self, sdk):
        """The one state the edge write refuses: reopening is a separate act."""
        client, _journal = sdk
        ids = _menu_world(client)
        client.update_knowledge(ids["decision"], status="deprecated",
                                endedAt="2026-12-04T00:00:00Z")
        with pytest.raises(ValueError) as excinfo:
            client.link_entities("selectedIn", ids["point"], ids["decision"])
        message = str(excinfo.value)
        assert "deprecated" in message, message
        assert "reopen" in message.lower(), message

    @pytest.mark.parametrize("stored_status", [
        " archived ", "DEPRECATED", "SUPERSEDED",
    ])
    def test_a_selection_on_a_legacy_spelling_is_refused(self, sdk,
                                                          stored_status):
        """#15608 review: the door's ending check normalizes stored spellings.

        A legacy/case-variant stored status must read as ending at the direct
        door too, not only in Phase 1's normalized comparison.
        """
        client, _journal = sdk
        ids = _menu_world(client)
        g = client._get_proj().g
        g.query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "SET d.status = $s",
            params={"d": ids["decision"], "s": stored_status})
        with pytest.raises(ValueError) as excinfo:
            client.link_entities("selectedIn", ids["point"], ids["decision"])
        assert "cannot select" in str(excinfo.value), str(excinfo.value)
        row = g.ro_query(
            "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
            "RETURN d.endedAt", params={"d": ids["decision"]},
        ).result_set[0]
        assert not row[0], "the refused selection still stamped endedAt"
        assert g.ro_query(
            "MATCH (o)-[:selectedIn]->(d:Event) "
            "WHERE d.id = $d OR d.eventId = $d RETURN count(o)",
            params={"d": ids["decision"]},
        ).result_set[0][0] == 0


class TestTheDecideWriterUsesTheMenu:
    def test_file_decision_wires_considered_in_for_three_labels(self, sdk):
        """The PRODUCTION path: `graph-scripts/decide.py::file_decision`.

        Before S4 this wrote a hardcoded `aboutObject` per option — a mis-typed
        edge for any option that is not an `:Object`, and no warning. The menu
        must now be `consideredIn` for every label, and no `aboutObject` menu edge
        may be written at all.
        """
        client, _journal = sdk
        obj = client._create_object("option one", objectKind="WorkItem")
        point = client._create_point("claim", "option two",
                                     pointKind="statement")
        subj = client._create_subject("option-three")

        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location(
            "decide_script_15147", root / "graph-scripts" / "decide.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        module.file_decision(client, {
            "context": "s4-menu",
            "options": {
                "opt:o": {"id": obj["id"]},
                "opt:p": {"id": point["id"]},
                "opt:s": {"id": subj["id"]},
            },
            "criteria": {},
            "findings": {},
            "edges": [],
            # ⛔ THE LIFECYCLE WORD AND ITS DATE ARE DECLARED, and this line is the SEAM with
            # #15179, not a weakening of this test: the write door on `main` (#15147 S3, landed
            # after this PR's first cut) refuses an `:Event` whose state has no row — `outcome`
            # without `endedAt` claims a conclusion with no date, and `outcome` without `status`
            # claims one with no word — so a decision spec that declares only `outcome` is refused
            # BEFORE the menu is ever wired. The menu assertion below is untouched: this test
            # grades the PREDICATE and its role derivation, and the door's five-row rule is S3's
            # to grade (it has its own suite: `tests/test_15147_event_lifecycle.py`).
            "decision": {"outcome": "opt:p", "status": "live",
                         "endedAt": "2026-12-04T00:00:00Z"},
        }, context_free=True)

        menu = _edge_pairs(client)
        assert {(obj["id"], _decision_id(client)),
                (point["id"], _decision_id(client)),
                (subj["id"], _decision_id(client))} <= menu, (
            f"the menu is not label-agnostic: {menu}")
        about = _edge_pairs(client, "aboutObject")
        assert about == set(), (
            "the decision writer still writes `aboutObject` menu edges — that "
            f"rel is label-typed and mis-types any non-Object option: {about}")


def _decision_id(sdk, context="s4-menu"):
    rows = sdk._get_proj().g.ro_query(
        "MATCH (d:Event {eventKind:'decision'}) WHERE d.name = $n "
        "RETURN coalesce(d.eventId, d.id) LIMIT 1", params={"n": context},
    ).result_set
    assert rows, f"no decision event named {context!r}"
    return rows[0][0]
