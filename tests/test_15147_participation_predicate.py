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


def _conclude_decision(sdk, decision_id, outcome, at="2026-12-04T00:00:00Z"):
    """Close a decision event by its `outcome` slot — the ONLY write in this file.

    There is deliberately no SDK seam for "this decision concluded with this
    outcome": the role is DERIVED from `outcome`, never stored (#15147), so the
    fixture writes the event's own slot. It is the one `GRAPH.QUERY` here because
    it IS a write — `GRAPH.RO_QUERY` refuses writes outright, which is why every
    read in this file uses `ro_query` and only this one does not. Called with the
    literal `"none"` it records the concluded-with-no-choice case (§5), the same
    way a caller would.
    """
    proj = sdk._get_proj()
    proj.g.query(
        "MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did "
        "SET d.outcome = $o, d.endedAt = $at",
        params={"did": decision_id, "o": outcome, "at": at},
    )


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
        # Close the decision, naming the POINT option.
        _conclude_decision(client, ids["decision"], ids["point"])

        derived = participation_roles(client, ids["decision"])
        assert derived["roles"] == {
            ids["point"]: "selected",
            ids["object"]: "rejected",
            ids["subject"]: "rejected",
        }, derived
        assert derived["outcome"] == ids["point"]
        assert derived["outcome_not_in_menu"] is False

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
        assert derived["outcome"] is None

    def test_concluded_with_the_literal_none_rejects_the_whole_menu(self, sdk):
        """`none` is a RECORDED absence (§5's table), so it is not the same
        record as "still open" — and every weighed option was passed over."""
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        _conclude_decision(client, ids["decision"], "none")

        derived = participation_roles(client, ids["decision"])
        assert set(derived["roles"].values()) == {"rejected"}, derived
        assert derived["outcome"] is None

    def test_an_outcome_outside_the_menu_is_reported_not_silently_dropped(self, sdk):
        """An incomplete record must not read as "nothing was selected"."""
        from tortoise.decide_wiring import participation_roles

        client, _journal = sdk
        ids = _menu_world(client)
        stranger = client._create_object("never weighed",
                                        objectKind="WorkItem")["id"]
        _conclude_decision(client, ids["decision"], stranger)

        derived = participation_roles(client, ids["decision"])
        assert derived["outcome_not_in_menu"] is True, derived
        assert set(derived["roles"].values()) == {"rejected"}, derived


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
