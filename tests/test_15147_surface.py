"""#15147 S6 + S7 + S9 — the served surface follows the design.

The design of record (`docs/plans/2026-12-03-decision-process-and-options.md`)
says a decision is an **Event with a lifecycle**, an option is **any entity
playing that role**, and ranking is a **read-only what-if**. Three served
contracts still taught the retired model, and each is pinned here against the
graph rather than against the code's own claims:

  * **S6** `tortoise_write_question` wrote `pointKind: "option"` Points and a
    decision Point. It now writes the decision **Event**, one option ENTITY per
    description (a draft `WorkItem`), `consideredIn` participation edges, and a
    ``selectedIn`` selection edge (#15195) — with the evidence statements IMPL'd to
    the CHOSEN OPTION,
    because reasons never hang off the decision (`ONTOLOGY.md` §2).
  * **S7** `tortoise_record_decision` minted a decision Point beside its approval
    Event; `_belief_timeline` served Decision **Points**. The Point is gone, and
    the timeline serves concluded decision **Events** ordered by `endedAt`.
  * **S9** `tortoise_rank_options` is new: a decision-scoped, READ-ONLY ranking
    over the committed neighbourhood plus that decision's drafts, returning a
    mandatory `basis` marker per row.

⛔ WHY EACH ASSERTION IS A GRAPH READ, not a return-value read. Every failure
mode these subtasks can produce is a write that "succeeded":

  * an `option` kind minted again — invisible in the reply, which reports ids;
  * a decision Point minted beside the Event — the reply said so, so only the
    graph can say it stopped;
  * a scenario number that leaked into `n.confidence` — the reply publishes the
    number either way, so the DIFFERENTIAL (byte-identical posteriors, edge
    messages and dirty flags across a ranking) is the only evidence of "writes
    nothing";
  * a ranking over the committed graph only, silently excluding the drafts the
    decision is weighing — the empty pool reads as a calculation.

Run: ``uv run python tools/test_lane.py run -- tests/test_15147_surface.py``
"""
from __future__ import annotations

import pytest

from tortoise.sdk import TortoiseSDK

#: The kinds #14910 keeps OUT of every kind vocabulary. `decision` is an Event
#: now, and `option`/`criterion`/`evidence` are roles (or, for evidence, a
#: `:Source`) — none of them may be minted as a Point kind by the served writers.
RETIRED_KINDS = ("option", "criterion", "evidence", "decision")


@pytest.fixture
def sdk(tmp_path):
    """A real SDK over an embedded graph WITH a JSONL journal (so writes emit)."""
    client = TortoiseSDK(str(tmp_path / "surface.db"),
                         event_log_path=str(tmp_path / "journal.jsonl"))
    try:
        yield client
    finally:
        client.close()


def _graph(sdk):
    return sdk._get_proj().g


def _point_kinds(sdk) -> set[str]:
    return {row[0] for row in _graph(sdk).ro_query(
        "MATCH (n:Point) WHERE coalesce(n.is_operator, false) = false "
        "RETURN n.pointKind").result_set}


def _decision_event(sdk, decision_id) -> dict:
    rows = _graph(sdk).ro_query(
        "MATCH (e:Event) WHERE e.id = $d OR e.eventId = $d "
        "RETURN properties(e)", params={"d": decision_id}).result_set
    assert rows, f"no Event answers for {decision_id!r}"
    return dict(rows[0][0])


def _menu(sdk, decision_id) -> dict:
    """{option_id: role} read through the ONE derived-role reader."""
    from tortoise.decide_wiring import PARTICIPATION_PREDICATE, participation_roles

    edges = {row[0] for row in _graph(sdk).ro_query(
        f"MATCH (o)-[:{PARTICIPATION_PREDICATE}]->(e:Event) "
        "WHERE e.id = $d OR e.eventId = $d "
        "RETURN coalesce(o.id, o.name)",
        params={"d": decision_id}).result_set}
    roles = participation_roles(sdk, decision_id)["roles"]
    assert set(roles) == edges, (
        "the derived-role reader and the participation edges disagree")
    return roles


def _selected(sdk, decision_id):
    """The decision's SELECTION, read from its `selectedIn` edges (#15195)."""
    return [r[0] for r in _graph(sdk).ro_query(
        "MATCH (s)-[:selectedIn]->(e:Event) WHERE e.id = $d OR e.eventId = $d "
        "RETURN coalesce(s.id, s.eventId)",
        params={"d": decision_id}).result_set]


def _concluded_decision(sdk, name, ended_at, selected=True, topic=None,
                        status="live", kind="decision"):
    """A decision Event plus the `selectedIn` edge that CONCLUDES it (#15195).

    ⛔ The selection is an EDGE, not an `outcome` field. A record carrying
    `endedAt` and NO selection edge is FINISHED but NOT CONCLUDED, which is
    exactly the population "called off" / "ended without choosing" needs — so
    `selected=False` writes no edge and the record is excluded from the chain.
    `kind` lets a decoy carry a non-decision `eventKind` while still looking
    concluded (the window test needs that).
    """
    props = {"eventKind": kind, "startedAt": ended_at,
             "endedAt": ended_at, "status": status}
    if topic is not None:
        props["aboutObject"] = topic
    node = sdk.create_entity("event", name, **props)["node"]
    did = node.get("eventId") or node.get("id")
    if selected:
        option = sdk._create_object(f"{name}: chosen",
                                    objectKind="WorkItem", status="live")["id"]
        sdk._create_edge("selectedIn", option, did)
    return did


# ══════════════════════════════════════════════════════════════════════════
# S6 — `tortoise_write_question` writes ENTITIES, not `pointKind: "option"`
# ══════════════════════════════════════════════════════════════════════════

class TestWriteQuestionWritesEntities:
    def test_options_are_entities_and_the_decision_is_a_concluded_event(self, sdk):
        """The whole model in one call: an Event, entity options, a menu, a winner.

        Before S6 this call minted a decision Point, one `option` Point per
        option and one `evidence` Point per statement — three kinds #14910 keeps
        out of the vocabulary, taught by the tool an agent is told to use.
        """
        out = sdk._write_question(["JSON", "YAML"], ["JSON is simpler"], 0)

        assert set(out) >= {"decision_id", "outcome", "option_ids",
                            "evidence_ids"}, out
        assert len(out["option_ids"]) == 2 and len(out["evidence_ids"]) == 1, out

        # 1. the decision is an EVENT, concluded at the chosen option — row 3 of
        #    the state table (`endedAt` set, the word, and its selection EDGE).
        event = _decision_event(sdk, out["decision_id"])
        assert event["eventKind"] == "decision", event
        assert event["status"] == "live", event
        assert event.get("endedAt"), event
        # ⛔ #15195 retired the single-valued `outcome` field: the record's
        #    selection is a `selectedIn` edge, so `outcome` survives only as the
        #    reply ECHO of which one was chosen.
        assert "outcome" not in event, (
            f"the retired `outcome` field was written: {event}")
        assert out["outcome"] == out["option_ids"][0], out
        assert _selected(sdk, out["decision_id"]) == [out["option_ids"][0]], event

        # 2. the options are ENTITIES — `WorkItem` objects — and their ids are
        #    what the reply reports.
        rows = _graph(sdk).ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.objectKind",
            params={"ids": out["option_ids"]}).result_set
        assert {r[0] for r in rows} == set(out["option_ids"]), rows
        assert {r[1] for r in rows} == {"WorkItem"}, rows

        # 3. NO retired kind was minted anywhere.
        assert not (set(_point_kinds(sdk)) & set(RETIRED_KINDS)), (
            f"a retired kind was written: {_point_kinds(sdk)}")
        #    …and the evidence statement IS a claim kind (`statement`), the same
        #    kind `decide_wiring` writes for a finding.
        assert "statement" in _point_kinds(sdk), _point_kinds(sdk)

        # 4. the menu is participation edges, and the derived roles agree with
        #    the `selectedIn` selection.
        roles = _menu(sdk, out["decision_id"])
        assert roles[out["option_ids"][0]] == "selected", roles
        assert roles[out["option_ids"][1]] == "rejected", roles

        # 5. selection is a TRIGGER at close (§3): the chosen draft is live, and
        #    nothing is deprecated on loss — the option this decision passed over
        #    keeps its own word.
        words = {row[0]: row[1] for row in _graph(sdk).ro_query(
            "MATCH (o:Object) WHERE o.id IN $ids RETURN o.id, o.status",
            params={"ids": out["option_ids"]}).result_set}
        assert words[out["option_ids"][0]] == "live", words
        assert words[out["option_ids"][1]] == "draft", words

    def test_evidence_supports_the_chosen_option_never_the_decision(self, sdk):
        """`ONTOLOGY.md` §2: reasons attach to the STATE, never to the decision.

        The one IMPL the call writes runs evidence → chosen option. A reason
        pointing at the decision would answer "why was this decided?" with a
        claim the model forbids.
        """
        out = sdk._write_question(["JSON", "YAML"], ["JSON is simpler"], 0)
        rows = _graph(sdk).ro_query(
            "MATCH (e:Event)-[:IMPL|NAND]-(c) WHERE e.id = $d OR e.eventId = $d "
            "RETURN count(c)",
            params={"d": out["decision_id"]}).result_set
        assert rows[0][0] == 0, "an epistemic edge touches the decision event"

        supported = {row[0] for row in _graph(sdk).ro_query(
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(o:Object) "
            "RETURN o.id").result_set}
        assert supported == {out["option_ids"][0]}, supported

    def test_option_entities_decides_between_things_that_already_exist(self, sdk):
        """The `use` case: the ids ARE the options and no option node is minted."""
        a = sdk.create_entity("object", "connect API A", objectKind="WorkItem")["node"]
        b = sdk.create_entity("object", "build API B", objectKind="WorkItem")["node"]
        before = _graph(sdk).ro_query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0]

        out = sdk._write_question(["A", "B"], ["A ships first"], 1,
                                 option_entities=[a["id"], b["id"]])

        after = _graph(sdk).ro_query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0]
        assert after == before, "option_entities minted an option node"
        assert out["option_ids"] == [a["id"], b["id"]], out
        assert out["outcome"] == b["id"], out

        event = _decision_event(sdk, out["decision_id"])
        assert event["eventKind"] == "decision"
        assert _selected(sdk, out["decision_id"]) == [b["id"]], event
        assert _menu(sdk, out["decision_id"]) == {
            a["id"]: "rejected", b["id"]: "selected"}

    def test_option_entities_refuses_an_id_that_does_not_exist(self, sdk):
        """A missing option id is refused, never silently dropped from the menu.

        A shorter menu would make "what did we weigh" wrong, and the reply would
        still look successful.
        """
        with pytest.raises(ValueError) as err:
            sdk._write_question(["A"], [], 0,
                               option_entities=["no-such-entity"])
        assert "do not exist" in str(err.value), str(err.value)

    def test_the_decision_carries_a_lifecycle_and_survives_the_state_table(self, sdk):
        """S6 depends on S2/S3: the Event it writes is admitted at the write door.

        Asserted rather than assumed — if the table refused the create, the whole
        shape collapses back into a Point.
        """
        out = sdk._write_question(["JSON"], [], 0)
        from tortoise.lifecycle_vocabulary import (
            decision_state_violation,
            names_a_decision,
        )

        event = _decision_event(sdk, out["decision_id"])
        assert names_a_decision(event["eventKind"])
        assert decision_state_violation(
            event.get("endedAt"), event["status"]) is None


class _SequenceOnly:
    """The LEGACY iteration protocol: `__getitem__`, no `__len__`, no `__iter__`.

    `iter()` falls back to `__getitem__` with a rising index, so the writer walks
    it normally — while a `hasattr(value, "__iter__")` test sees no container at
    all. That is the shape the cap must size, not skip.
    """

    def __init__(self, items):
        self._items = list(items)

    def __getitem__(self, index):
        return self._items[index]


class _SurlyLen:
    """A container whose `len` raises while its items are perfectly readable."""

    def __init__(self, items):
        self._items = list(items)

    def __len__(self):
        raise TypeError("no len for you")

    def __iter__(self):
        return iter(self._items)


class _LyingLen:
    """A container of 51 items whose `len` claims 1 — a `__len__` is a CLAIM.

    Only the builtins in `_COUNTED_BY_LEN` are counted by their own `len`; anything
    else is materialised, so a caller cannot talk the cap down by declaring a
    smaller size than it will hand the writer.
    """

    def __init__(self, items):
        self._items = list(items)

    def __len__(self):
        return 1

    def __iter__(self):
        return iter(self._items)


class _LyingLenList(list):
    """The same lie on a `list` SUBCLASS — the exact-type rule must catch it too."""

    def __len__(self):
        return 1


class _ClaimingMetaclass(type):
    """A class object that claims to BE `list` for a membership test.

    `type(value) in frozenset({list, ...})` hashes and compares the TYPE, so a
    metaclass that answers `hash(list)` and `== list` gets inside it — the same
    `__len__` claim one level up. Identity (`type(value) is kind`) cannot be
    overridden, which is why the builtin test is spelled that way.
    """

    def __hash__(cls):
        return hash(list)

    def __eq__(cls, other):
        return other is list


class _MetaclassLenClaim(metaclass=_ClaimingMetaclass):
    """51 items, `len` claims 1, and its class claims to be `list`."""

    def __init__(self, items):
        self._items = list(items)

    def __len__(self):
        return 1

    def __iter__(self):
        return iter(self._items)


class _FalsyFull:
    """A container that says it is EMPTY while it yields its items.

    Only `options` may be exempted when falsy (the writer truth-tests it);
    `evidence` and `option_entities` are iterated UNCONDITIONALLY, so a falsy one is
    still walked and a truthiness short-circuit would be an uncapped write.
    """

    def __init__(self, items):
        self._items = list(items)

    def __bool__(self):
        return False

    def __iter__(self):
        return iter(self._items)


class _SurlyGetitem:
    """Mapping-like: `__getitem__` refuses integer keys, no `__len__`/`__iter__`.

    Iteration reaches it through the `__getitem__` fallback, so the writer would
    refuse with a KeyError — and the cap must not turn that into a traceback out of
    the tool. A container the cap cannot walk is REFUSED here as a tool-level param
    error (`ERR_INVALID`): the write would fail on the same walk, and the helper runs
    before `_safe`, so it must ANSWER rather than raise.
    """

    def __getitem__(self, key):
        raise KeyError(key)


class TestTheNewArgumentIsOnTheOptionsGuardrails:
    """#15520 review P2 — `option_entities` arrived OUTSIDE both guardrails.

    The door caps `options` at `MAX_FILE_DECISION_OPTIONS` and charges
    `1 + len(options) + len(evidence)`; `option_entities` — which writes one
    `consideredIn` edge plus one existence probe per id — is a kwarg neither
    rule saw, so 500 existing ids bought 500 structural edges for ONE quota
    unit, past the batch cap the description path respects. The fix is the same
    axis, not a new mechanism: cap it like `options`, and weigh it as the MENU
    (`max(options, option_entities)`, never the sum — the two name one menu).
    """

    def test_option_entities_is_capped_like_the_option_list(self, sdk,
                                                            monkeypatch):
        from tortoise import mcp_server
        from tortoise.quota import MAX_FILE_DECISION_OPTIONS

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        # ⛔ REAL entities, so the count below can only mean "the cap refused before
        # the write". Non-existent ids would be refused later by the SDK's own
        # existence probe (`_file_decision`), which writes nothing either — so a
        # fabricated id list makes the assertion hold on the UNFIXED code too and
        # the test could not detect the defect it names (#15520 review 2).
        ids = [sdk.create_entity("object", f"option {i}",
                                 objectKind="WorkItem")["node"]["id"]
               for i in range(MAX_FILE_DECISION_OPTIONS + 1)]
        # ⛔ AND THE CONTAINER IS NOT THE CONTRACT (#15520 review, round 2): a
        # list-only test is a cap stepped around by wrapping the SAME ids in a
        # tuple or in a dict's keys — both of which `sdk._file_decision` iterates
        # and writes one `consideredIn` edge per element for. Capped by SIZE.
        arms = {
            "list": ids,
            "tuple": tuple(ids),
            "dict keys": {oid: True for oid in ids},
            "generator": iter(ids),
            "getitem-only sequence": _SequenceOnly(ids),
            "len that raises": _SurlyLen(ids),
            "len that lies": _LyingLen(ids),
            "list subclass that lies": _LyingLenList(ids),
            "metaclass claims to be list": _MetaclassLenClaim(ids),
        }
        for label, payload in arms.items():
            out = mcp_server.tortoise_file_decision(
                options=[], evidence=[], choice=0, option_entities=payload)

            assert isinstance(out, dict) and out.get("code") == mcp_server.ERR_QUOTA, (
                label, out)
            assert "option_entities" in out["error"], (label, out)
            assert _graph(sdk).ro_query(
                "MATCH (e:Event) RETURN count(*)").result_set[0][0] == 0, (
                f"the cap refused AFTER the write for {label!r} — every one of "
                "those 51 ids would have become a consideredIn edge")

        # ⛔ AND A BARE STRING IS SIZED TOO (#15520 review, round 3): `_parse`
        # decodes a JSON STRING, so a string still here is the un-decoded form the
        # writer iterates one CHARACTER at a time (`labels = list(options)`) — 51
        # WorkItems minted out of one "option", which is exactly the amplification
        # the cap exists to stop. Exempting `str` was the earlier version's hole.
        out = mcp_server.tortoise_file_decision(
            options="x" * (MAX_FILE_DECISION_OPTIONS + 1), evidence=[], choice=0)
        assert isinstance(out, dict) and out.get("code") == mcp_server.ERR_QUOTA, out
        assert "options" in out["error"], out
        assert _graph(sdk).ro_query(
            "MATCH (e:Event) RETURN count(*)").result_set[0][0] == 0, (
            "the cap refused AFTER the write for a bare string")

        # An UNDER-CAP unsized iterable is MATERIALISED, not counted-then-lost: the
        # writer must see exactly the ids the cap measured. A generator consumed by
        # the count would write nothing and read as success — the truncation would
        # BE the bypass, so this arm pins that the menu survives.
        monkeypatch.setattr(mcp_server, "_transport_mode", type(
            "_M", (), {"get": staticmethod(lambda: "http")})())

        # ⛔ AND A CONTAINER THE CAP CANNOT WALK IS REFUSED, not handed on and not
        # raised out (#15520 review, rounds 5-6). `_menu` answers -1, the door
        # answers ERR_INVALID — a tool-level param error — because the write would
        # fail on the same walk, and the helper runs BEFORE `_safe`, so it must
        # answer: a raise here leaves the tool instead of the door's error shape,
        # and a count of 0 here would let a caller step past the cap.
        out = mcp_server.tortoise_file_decision(
            options=[], evidence=[], choice=0,
            option_entities=_SurlyGetitem())
        assert isinstance(out, dict), out
        assert out.get("code") == mcp_server.ERR_INVALID, (
            "a menu the door cannot walk must be a tool-level param refusal, "
            "never a raise out of the tool", out)
        assert _graph(sdk).ro_query(
            "MATCH (e:Event) RETURN count(*)").result_set[0][0] == 0, (
            "an unwalkable menu wrote something before it was refused")
        gen = [sdk.create_entity("object", f"yielded option {i}",
                                 objectKind="WorkItem")["node"]["id"]
               for i in (1, 2)]
        out = mcp_server.tortoise_file_decision(
            options=[], evidence=[], choice=0, option_entities=iter(gen))
        assert out.get("option_ids") == gen, out
        assert _graph(sdk).ro_query(
            "MATCH (:Object)-[:consideredIn]->(e:Event) RETURN count(*)"
        ).result_set[0][0] == 2, "the materialised menu did not reach the graph"

        # ⛔ AND A FALSY VALUE IS EXEMPT ONLY WHERE THE WRITER TRUTH-TESTS IT (#15520
        # review, rounds 8-9). `_file_decision` truth-tests `options` (`if options:` and
        # labels from the graph), so a falsy `options` is skipped, not walked: it must
        # not be refused, NOT materialised (which would make it truthy and silently
        # swap the graph's labels for its own), and not charged a cap for items nobody
        # walks. `evidence` and `option_entities` are iterated UNCONDITIONALLY, so a
        # container that merely CLAIMS to be empty is still walked — and must be capped.
        out = mcp_server.tortoise_file_decision(
            options=0, evidence=[], choice=0, option_entities=gen)
        assert out.get("decision_id"), (
            "a falsy `options` was refused even though the writer never walks it",
            out)
        out = mcp_server.tortoise_file_decision(
            options=_FalsyFull(ids), evidence=[], choice=0,
            option_entities=[gen[0]])
        assert out.get("decision_id"), (
            "a falsy-but-iterable `options` was refused (or materialised into a "
            "truthy list, which would replace the graph's labels)", out)
        assert out["option_ids"] == [gen[0]], out
        out = mcp_server.tortoise_file_decision(
            options=[], evidence=[], choice=0,
            option_entities=_FalsyFull(ids))
        assert out.get("code") == mcp_server.ERR_QUOTA, (
            "a falsy-but-iterable menu cleared the cap", out)
        from tortoise.quota import MAX_FILE_DECISION_EVIDENCE
        out = mcp_server.tortoise_file_decision(
            options=[], choice=0,
            evidence=_FalsyFull(range(MAX_FILE_DECISION_EVIDENCE + 1)),
            option_entities=gen)
        assert out.get("code") == mcp_server.ERR_QUOTA, (
            "falsy-but-iterable evidence cleared the cap", out)
        # …and a non-iterable `option_entities` (walked unconditionally) is still the
        # door's param refusal, not a count of 0 handed to the SDK.
        out = mcp_server.tortoise_file_decision(
            options=[], evidence=[], choice=0, option_entities=0)
        assert out.get("code") == mcp_server.ERR_INVALID, out

    def test_option_entities_is_weighed_on_the_same_axis(self, sdk, monkeypatch):
        """The cap bounds ONE call; the weight is what the abuse engine sees."""
        from tortoise import mcp_server

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp_server, "_transport_mode", type(
            "_M", (), {"get": staticmethod(lambda: "http")})())
        seen = []
        real = mcp_server._quota_gated

        def spy(fn, resource="points", **kwargs):
            seen.append(kwargs.get("abuse_weight"))
            return real(fn, resource, **kwargs)

        monkeypatch.setattr(mcp_server, "_quota_gated", spy)
        ids = [sdk.create_entity("object", f"API {name}",
                                 objectKind="WorkItem")["node"]["id"]
               for name in "ABC"]
        out = mcp_server.tortoise_file_decision(
            options=[], evidence=["A ships first"], choice=0,
            option_entities=ids)
        assert out.get("decision_id"), out
        weight = seen[-1]
        assert weight({}, ([], ["A ships first"], 0),
                      {"option_entities": ids}) == 5, (
            "1 + max(labels, entities) + evidence: the three ids ARE the menu, so "
            "the weight is 1 + 3 + 1; a SUM over two names for one menu would "
            "charge the labels twice")
        # Omitted: the pre-finding formula, unchanged — the description path's
        # weight did not move.
        assert weight({}, (["a", "b"], ["e"], 0), {}) == 4


# ══════════════════════════════════════════════════════════════════════════
# S7 — the read contracts follow: no decision Point, decision Events served
# ══════════════════════════════════════════════════════════════════════════

class TestRecordDecisionWritesNoDecisionPoint:
    def _approval(self, sdk):
        approver = sdk._create_subject("daniel", "engineer")
        artifact = sdk.create_entity("document", "plan-1",
                                     documentKind="plan", objectKind="document")
        claims = [sdk._create_point("statement", f"claim {i}", status="live")
                  for i in (1, 2)]
        out = sdk._record_decision(
            approver_id=approver["id"],
            artifact_id=artifact["node"]["id"],
            point_ids=[c["id"] for c in claims],
        )
        return approver, artifact["node"], claims, out

    def test_the_approval_is_one_record_and_no_decision_claim(self, sdk):
        """Event + `approvedBy` edges; NO decision Point; the key answers `None`.

        `decision_point_id` is kept as a key on purpose: removing it breaks every
        caller's unpacking for no benefit, and `None` is the truthful answer.
        """
        _approver, _artifact, _claims, out = self._approval(sdk)

        assert "decision_point_id" in out, out
        assert out["decision_point_id"] is None, out
        assert out["event_id"], out
        assert not (set(_point_kinds(sdk)) & set(RETIRED_KINDS)), _point_kinds(sdk)
        assert _graph(sdk).ro_query(
            "MATCH (e:Event)-[:produces]->(:Point) WHERE e.eventId = $e "
            "RETURN count(*)", params={"e": out["event_id"]},
        ).result_set[0][0] == 0, "the approval still produces a decision Point"

    def test_the_approval_still_strengthens_the_claims_it_covers(self, sdk):
        """The prior moved from the Point to the Event; the effect must not.

        Measured regression guard: EP admits all four epistemic labels, so an
        IMPL whose SOURCE is the approval Event propagates exactly as a Point one
        did. If it did not, every approval would silently stop mattering.
        """
        _approver, _artifact, claims, out = self._approval(sdk)
        for claim in claims:
            assert sdk._get_point(claim["id"])["confidence"] > 0.5, (
                f"the approval did not strengthen {claim['id']}")
        assert set(out["confidence_delta"]) == {c["id"] for c in claims}

    def test_the_approval_event_is_the_operator_source(self, sdk):
        """The `approvedBy` fan-out is anchored on the EVENT, not on a Point."""
        _approver, _artifact, claims, out = self._approval(sdk)
        endpoints = {row[0] for row in _graph(sdk).ro_query(
            "MATCH (op:Point {label:'approvedBy'})-[:IMPL]->(c) "
            "RETURN coalesce(c.id, c.eventId)").result_set}
        assert out["event_id"] in endpoints, endpoints
        assert {c["id"] for c in claims} <= endpoints, endpoints


class TestBeliefTimelineServesDecisionEvents:
    def test_only_concluded_decisions_are_served_oldest_first(self, sdk):
        """Population = `endedAt` set AND a `selectedIn` edge; order = `endedAt`.

        A decision that ended WITHOUT a selection (called off, or replaced before
        concluding) did not conclude and is not in the chain — and an OPEN one is
        not either. The predicate keys on the EDGE, never on the word, because
        the word cannot tell a concluded decision from an open one (both `live`).
        """
        topic = sdk._create_object("pricing", objectKind="topic")["id"]
        first = _concluded_decision(sdk, "Decision: seats", "2026-12-01T00:00:00Z",
                                    selected=True, topic=topic)
        second = _concluded_decision(sdk, "Decision: tiers", "2026-12-02T00:00:00Z",
                                     selected=True, topic=topic)
        # open: no endedAt, and no selection edge
        sdk.create_entity("event", "Decision: open", eventKind="decision",
                          startedAt="2026-12-03T00:00:00Z", aboutObject=topic)
        # called off: endedAt, no outcome, `deprecated`
        _concluded_decision(sdk, "Decision: called off",
                            "2026-12-04T00:00:00Z", selected=False, topic=topic,
                            status="deprecated")

        rows = sdk._belief_timeline("pricing")
        assert [r["decision_id"] for r in rows] == [first, second], rows
        assert [r["content"] for r in rows] == ["Decision: seats",
                                                "Decision: tiers"], rows
        # ⛔ `selected` is a LIST and `outcome` is gone (#15195): the selection is
        #   one edge per chosen option, so a ratified POOL is representable.
        assert set(rows[0]) == {"decision_id", "content", "eventKind", "endedAt",
                                "selected", "status"}, rows[0]

    def test_a_replaced_decision_stays_readable_as_replaced(self, sdk):
        """`superseded` still appears — §8.8: hiding is the caller's option.

        This is what the design's second OVERRIDES buys: the earlier record's
        word says it was replaced, so "which superseded which" is answerable from
        the chain itself.
        """
        topic = sdk._create_object("pricing", objectKind="topic")["id"]
        prior = _concluded_decision(sdk, "Decision: A", "2026-12-01T00:00:00Z",
                                    selected=True, topic=topic)
        later = _concluded_decision(sdk, "Decision: B", "2026-12-02T00:00:00Z",
                                    selected=True, topic=topic,
                                    status="superseded")

        rows = sdk._belief_timeline(topic, limit=50)
        by_id = {r["decision_id"]: r for r in rows}
        assert by_id[prior]["status"] == "live", by_id
        assert by_id[later]["status"] == "superseded", by_id
        assert [r["decision_id"] for r in rows] == [prior, later], rows

    def test_limit_is_a_newest_end_window(self, sdk):
        """#7293: `limit` keeps the CURRENT decision, never the earliest one.

        ⛔ AND THE WINDOW IS TAKEN OVER DECISIONS, not over the superset the
        Cypher prefilter selects (#15520 review P1). `CONTAINS 'decision'`
        deliberately admits `indecision` and `decision_x`, so a limit applied in
        Cypher lets rows the KIND predicate then REJECTS consume the window —
        measured, the two conclusions below returned `[]` at `limit=2` once two
        NEWER non-decision events existed. The decoys are those rows: concluded-
        looking events whose kind merely CONTAINS the word.
        """
        topic = sdk._create_object("pricing", objectKind="topic")["id"]
        ids = [_concluded_decision(sdk, f"Decision: {i}",
                                   f"2026-12-0{i + 1}T00:00:00Z",
                                   selected=True, topic=topic)
               for i in range(3)]
        for i, kind in enumerate(("indecision", "decision_x")):
            # A decoy that WOULD satisfy the concluded test (it carries a
            # `selectedIn` edge) and fails only the KIND predicate — otherwise the
            # window-consumption hazard this test exists for is not exercised.
            _concluded_decision(sdk, f"Not a decision: {kind}",
                                f"2026-12-0{4 + i}T00:00:00Z",
                                topic=topic, kind=kind)

        one = sdk._belief_timeline(topic, limit=1)
        assert [r["decision_id"] for r in one] == [ids[-1]], one
        two = sdk._belief_timeline(topic, limit=2)
        assert [r["decision_id"] for r in two] == ids[-2:], two
        assert [r["eventKind"] for r in sdk._belief_timeline(topic)] == (
            ["decision"] * 3), "a superset row was served as a decision"

    def test_the_mcp_wrapper_keeps_its_envelope(self, sdk, monkeypatch):
        """S7 changes the ROWS, not the shape: `{"result": [...]}`, `-> dict`.

        #12364: FastMCP derives `output_schema` from the wrapper's annotation, so
        a `list` annotation over a dict (or the reverse) makes every call fail
        AFTER the SDK returns — which `_safe` cannot intercept.
        """
        from tortoise import mcp_server

        topic = sdk._create_object("pricing", objectKind="topic")["id"]
        decision = _concluded_decision(sdk, "Decision: tiers",
                                       "2026-12-02T00:00:00Z",
                                       selected=True, topic=topic)
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp_server, "_transport_mode", type(
            "_M", (), {"get": staticmethod(lambda: "http")})())

        out = mcp_server.tortoise_belief_timeline("pricing")
        assert isinstance(out, dict) and "result" in out, out
        assert [r["decision_id"] for r in out["result"]] == [decision], out


# ══════════════════════════════════════════════════════════════════════════
# S9 — the read-only, decision-scoped ranking surface
# ══════════════════════════════════════════════════════════════════════════

def _snapshot(sdk) -> str:
    """Every byte a scenario could write, as ONE comparable string.

    Node posteriors + the Beta/EP columns, all four edge-message slots on every
    typed edge, the `ep_dirty` pair, and the graph's `ep_version`. A "write
    nothing" claim that is not measured this way is a claim about the return
    value.
    """
    graph = _graph(sdk)
    nodes = graph.ro_query(
        "MATCH (n) WHERE n:Point OR n:Subject OR n:Object OR n:Event "
        "RETURN coalesce(n.id, n.eventId), n.confidence, n.posterior_alpha, "
        "       n.posterior_beta, n.ep_alpha, n.ep_beta, n.ep_dirty, "
        "       n.ep_dirty_at, n.ep_version, n.grounding, n.baseline_set "
        "ORDER BY coalesce(n.id, n.eventId)").result_set
    edges = graph.ro_query(
        "MATCH (a)-[r:IMPL|NAND]->(b) "
        "RETURN coalesce(a.id, a.eventId), coalesce(b.id, b.eventId), "
        "       r.msg_alpha, r.msg_beta, r.back_msg_alpha, r.back_msg_beta "
        "ORDER BY coalesce(a.id, a.eventId), coalesce(b.id, b.eventId)"
    ).result_set
    meta = graph.ro_query(
        "MATCH (m:EpMeta) RETURN m.ep_version").result_set
    return repr((nodes, edges, meta))


class TestRankOptions:
    def _world(self, sdk):
        """A decision with two draft options, one evidence claim, one weaker twin."""
        out = sdk._write_question(["connect API A", "build API B"],
                                 ["A is already scoped"], 0)
        return out

    def test_every_option_is_ranked_and_every_row_carries_a_basis(self, sdk):
        """The number, its option, and the marker that stops it reading as belief."""
        out = self._world(sdk)
        ranked = sdk._rank_options(out["decision_id"])

        assert ranked["decision_id"] == out["decision_id"], ranked
        assert ranked["selected"] == [out["option_ids"][0]], ranked
        assert {row["option_id"] for row in ranked["options"]} == set(
            out["option_ids"]), ranked["options"]

        for row in ranked["options"]:
            assert set(row) >= {"option_id", "rank", "confidence", "basis"}, row
            # ⛔ MANDATORY marker: the number came from a scenario, and it says
            # which state it stood on.
            basis = row["basis"]
            assert basis["kind"] == "scenario", row
            assert basis["node"] in {"scenario", "scenario-committed",
                                     "not-computed"}, row
            assert isinstance(basis["ep_version"], int), row
            if row["confidence"] is not None:
                assert 0.0 <= row["confidence"] <= 1.0, row
                assert isinstance(row["rank"], int) and row["rank"] >= 1, row

        assert ranked["basis"]["kind"] == "scenario", ranked["basis"]
        assert ranked["basis"]["boundary"], ranked["basis"]
        # the roles come from the ONE derivation, so the surface cannot disagree
        # with `decide_wiring` about what was selected.
        assert {r["option_id"]: r["role"] for r in ranked["options"]} == {
            out["option_ids"][0]: "selected",
            out["option_ids"][1]: "rejected",
        }, ranked["options"]

    def test_ranking_writes_nothing(self, sdk):
        """S9's whole safety property, measured as a DIFFERENTIAL.

        A scenario that wrote would still return the same numbers, so the only
        evidence is that every posterior, every edge message, the dirty flags and
        the graph epoch are byte-identical across the call — and that the journal
        did not grow (no record).
        """
        out = self._world(sdk)
        journal = sdk._get_event_log()
        before = _snapshot(sdk)
        records_before = len(journal.read_all())

        sdk._rank_options(out["decision_id"])
        sdk._rank_options(out["decision_id"])  # a second run is unaffected by the first

        assert _snapshot(sdk) == before, (
            "a ranking changed persisted belief, edge messages, a dirty flag "
            "or the graph epoch — the scenario arm is supposed to write none")
        assert len(journal.read_all()) == records_before, (
            "a ranking appended a journal record")

    def test_a_scenario_number_never_reaches_stored_confidence(self, sdk):
        """Design §7: ranking reads COMMITTED confidence; it never stores one."""
        out = self._world(sdk)
        chosen = out["option_ids"][0]

        def stored(option_id):
            row = _graph(sdk).ro_query(
                "MATCH (o) WHERE o.id = $i RETURN o.confidence",
                params={"i": option_id}).result_set
            return row[0][0] if row else None

        stored_before = stored(chosen)
        ranked = sdk._rank_options(out["decision_id"])
        scenario_number = next(
            r["confidence"] for r in ranked["options"] if r["option_id"] == chosen)
        assert stored(chosen) == stored_before, (
            "the scenario number was written into n.confidence")
        assert scenario_number is not None

    def test_the_decisions_drafts_are_in_the_calculation(self, sdk):
        """`plus that decision's drafts` — the draft options are IN the scope.

        A ranking over the committed graph alone would silently exclude exactly
        the candidates the decision is weighing, and the empty pool reads as "no
        evidence" rather than as a bug.
        """
        out = self._world(sdk)
        ranked = sdk._rank_options(out["decision_id"])
        assert set(out["option_ids"]) <= set(ranked["scope"]), ranked["scope"]
        for row in ranked["options"]:
            assert row["basis"]["node"] != "not-computed", row

    def test_a_non_decision_is_refused(self, sdk):
        """S9's first rule: it ranks a DECISION, and says which shape it refused.

        A retired `pointKind: decision` Point is named as such — a caller with one
        learns to migrate instead of hunting a correct id.
        """
        point = sdk._create_point("decision", "legacy decision point")
        with pytest.raises(ValueError) as err:
            sdk._rank_options(point["id"])
        assert "retired shape" in str(err.value), str(err.value)

        meeting = sdk.create_entity("event", "a meeting",
                                    eventKind="meeting")["node"]
        with pytest.raises(ValueError) as err:
            sdk._rank_options(meeting.get("eventId"))
        assert "not a decision" in str(err.value), str(err.value)

        with pytest.raises(ValueError) as err:
            sdk._rank_options("no-such-node")
        assert "names no Event" in str(err.value), str(err.value)

    def test_the_served_tool_refuses_the_same_three_shapes(self, sdk, monkeypatch):
        """The refusal survives the MCP boundary as a readable error, not a crash.

        `_safe` converts the ValueError into `{"error": ...}`; a caller that got a
        traceback (or an empty ranking) would have no way to learn the tool only
        takes a decision.
        """
        from tortoise import mcp_server

        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp_server, "_transport_mode", type(
            "_M", (), {"get": staticmethod(lambda: "http")})())

        out = mcp_server.tortoise_rank_options("no-such-node")
        assert isinstance(out, dict) and "error" in out, out
        assert "names no Event" in out["error"], out

    def test_the_tool_is_registered_read_only(self):
        """`risk="read"` is the permission AND the hint (#4122: one declaration).

        A tool that returns a number is never auto-approved on a write tier by
        accident — and this one really cannot write (see the differential above).
        """
        from tortoise.tool_registry import TOOL_REGISTRY

        entry = next(t for t in TOOL_REGISTRY if t.name == "tortoise_rank_options")
        assert entry.risk == "read", entry.risk
        assert entry.http_policy is True
        # ⛔ PRIVATE binding: the owner approved the TOOL, and the public SDK
        # surface is separately gated (AGENTS.md) — the `_belief_timeline` shape.
        assert entry.sdk_method == "_rank_options", entry.sdk_method
        assert entry.description and "tortoise_check_confidence" in entry.description
