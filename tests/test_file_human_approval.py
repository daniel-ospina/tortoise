"""Tests for #531: file_human_approval — Event + IMPL fan-out.

Covers the O/I/T from issue #531:
- dependent claim confidence rises after approval EP
- reputation unchanged by approvals (compute_reputation excludes humanApproval)
- mined 'decision' points never register as approvals
- revocation via an event status write

⛔ #15147 S7 — THERE IS NO DECISION POINT. The approval used to also write a
`pointKind: humanApproval` Point that carried the EP evidence prior and the
grounding seed. A decision IS an Event now (design §1), so the approval Event is
the one record: the Beta(10,1) prior is applied to the EVENT id and the
`approvedBy` fan-out is anchored on it. Two consequences this file states rather
than hides:

  * `decision_point_id` is still a key in the reply, and its value is `None`;
  * the approval no longer seeds the grounding a-vector, whose population is
    `:Point` claims (`projection/grounding.py`). The EP prior is the mechanism
    that carries an approval into its dependents' belief, and that is unchanged.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    db_path = f"{tempfile.mkdtemp(prefix='tt_531_')}/test.db"
    s = TortoiseSDK(db_path)
    s._test_guard = lambda: None  # bypass production guard for test graph
    yield s
    s.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


def _setup_approval(sdk):
    """Create approver, artifact, claims; file an approval; return ids."""
    subj = sdk._create_subject("daniel", "engineer")
    doc = sdk._create_document("customer-profile-cp-001", "artifact")
    c1 = sdk._create_point("statement", "CP-001 targets the SMB segment", status="live")  # #992: live — draft stripped by EP filter
    c2 = sdk._create_point("statement", "CP-001 addresses the onboarding pain", status="live")
    result = sdk.record_decision(
        approver_id=subj["id"],
        artifact_id=doc["id"],
        point_ids=[c1["id"], c2["id"]],
    )
    return subj, doc, c1, c2, result


# ── Core pattern ──────────────────────────────────────────────────

class TestFileHumanApproval:
    def test_creates_the_event_and_the_impl_fan_out_with_no_decision_point(self, sdk):
        """Event (humanApproval) + IMPL fan-out — and NO decision Point (#15147 S7)."""
        subj, doc, c1, c2, result = _setup_approval(sdk)
        proj = sdk._get_proj()

        # Event exists with right kind
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.eventKind",
            params={"eid": result["event_id"]},
        ).result_set
        assert r[0][0] == "humanApproval"

        # ⛔ No decision Point is minted, and the key says so.
        assert result["decision_point_id"] is None, result
        r = proj.g.query(
            "MATCH (p:Point {pointKind:'humanApproval'}) RETURN count(p)",
        ).result_set
        assert r[0][0] == 0, "a decision Point was minted beside the approval Event"

        # Provenance edges: approver performs, accesses artifact (the `uses`
        # alias of `access(read)` is stored as `access`, #15674). `produces` is
        # GONE with the Point it pointed at.
        for rel, tail, head in [  # noqa: B007
            ("performs", subj["id"], result["event_id"]),
            ("access", result["event_id"], doc["id"]),
        ]:
            r = proj.g.query(
                f"MATCH (a)-[:{rel}]->(b) WHERE a.id = $t OR a.eventId = $t "
                "RETURN count(*) > 0",
                params={"t": tail},
            ).result_set
            assert r[0][0] is True, f"{rel} edge missing"
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[:produces]->(:Point) RETURN count(*)",
            params={"eid": result["event_id"]},
        ).result_set
        assert r[0][0] == 0, "the approval still produces a decision Point"

        # aboutPoint edges to both claims
        for c in (c1, c2):
            r = proj.g.query(
                "MATCH (e:Event {eventId:$eid})-[:aboutPoint]->(p:Point {id:$pid}) "
                "RETURN count(*) > 0",
                params={"eid": result["event_id"], "pid": c["id"]},
            ).result_set
            assert r[0][0] is True, "aboutPoint edge missing"

        # Unidirectional IMPL fan-out, label approvedBy — the operator node
        # carries direction/label as properties; IMPL edges go operator → each
        # endpoint, and one of those endpoints is the approval EVENT.
        op_id = result["impl_operator_ids"][0]
        r = proj.g.query(
            "MATCH (o:Point {id:$oid}) RETURN o.direction, o.label",
            params={"oid": op_id},
        ).result_set
        assert r[0][0] == "unidirectional", f"got direction {r[0][0]}"
        assert r[0][1] == "approvedBy", f"got label {r[0][1]}"
        r = proj.g.query(
            "MATCH (o:Point {id:$oid})-[:IMPL]->(c) RETURN count(*)",
            params={"oid": op_id},
        ).result_set
        assert r[0][0] == 3, f"expected 3 IMPL edges (source + 2 claims), got {r[0][0]}"
        r = proj.g.query(
            "MATCH (o:Point {id:$oid})-[:IMPL]->(e:Event {eventId:$eid}) "
            "RETURN count(*)",
            params={"oid": op_id, "eid": result["event_id"]},
        ).result_set
        assert r[0][0] == 1, "the fan-out must be anchored on the approval Event"

    def test_dependent_claims_strengthen_after_approval(self, sdk):
        """EP with Beta(10,1) evidence prior raises dependent claim confidence."""
        subj, doc, c1, c2, result = _setup_approval(sdk)  # noqa: RUF059
        proj = sdk._get_proj()  # noqa: F841
        for c in (c1, c2):
            p = sdk._get_point(c["id"])
            assert p["confidence"] > 0.5, f"claim {c['id']} not strengthened: {p['confidence']}"

    def test_confidence_delta_is_null_when_the_claim_had_no_belief(self, sdk):
        """#11702: a delta needs TWO numbers — no prior belief means no delta.

        These claims are created with no persisted belief, so the pre-run value
        is `None` (it used to be fabricated as 0.5, and a claim taken from
        "nothing measured" to 0.9 reported `+0.4` — movement on an axis it was
        never on). The APPROVAL still landed, which is what the second half
        asserts: `None` here is about the delta's arithmetic, not about the run.
        """
        subj, doc, c1, c2, result = _setup_approval(sdk)  # noqa: RUF059
        assert set(result["confidence_delta"].keys()) == {c1["id"], c2["id"]}
        for c in (c1, c2):
            assert result["confidence_delta"][c["id"]] is None, c["id"]
            assert sdk._get_point(c["id"])["confidence"] > 0.5, (
                f"the approval did not strengthen {c['id']}")

    def test_confidence_delta_is_numeric_when_a_belief_existed(self, sdk):
        """The complementary direction: two real measurements still report one."""
        subj, doc, c1, c2, _ = _setup_approval(sdk)
        # Give both claims a persisted prior, so the pre-run value is a number.
        for c in (c1, c2):
            sdk._set_point_baseline(c["id"], 2.0, 2.0)
        result = sdk.record_decision(
            approver_id=subj["id"], artifact_id=doc["id"],
            point_ids=[c1["id"], c2["id"]],
        )
        for c in (c1, c2):
            delta = result["confidence_delta"][c["id"]]
            assert isinstance(delta, float) and delta > 0, (c["id"], delta)

    def test_validates_approver_artifact_and_points(self, sdk):
        """Fail loudly on missing approver / artifact / point ids."""
        subj = sdk._create_subject("daniel", "engineer")
        doc = sdk._create_document("cp-002", "artifact")
        c1 = sdk._create_point("statement", "some claim")

        with pytest.raises(ValueError):
            sdk.record_decision("ghost", doc["id"], [c1["id"]])
        with pytest.raises(ValueError):
            sdk.record_decision(subj["id"], "ghost-artifact", [c1["id"]])
        with pytest.raises(ValueError):
            sdk.record_decision(subj["id"], doc["id"], [])
        with pytest.raises(ValueError):
            sdk.record_decision(subj["id"], doc["id"], ["ghost-point"])

    def test_revocation_is_a_word_on_the_event(self, sdk):
        """Revoking an approval is a status write on the record, not a deletion.

        #15147 S7 removed the decision Point the old revocation test drove with
        `_supersede_point`. The replacement keeps the product claim — a withdrawn
        approval is findable AS withdrawn, and nothing it recorded is destroyed —
        on the one record that exists now.
        """
        subj, doc, c1, c2, result = _setup_approval(sdk)  # noqa: RUF059
        sdk.update_knowledge(result["event_id"], status="deprecated")
        proj = sdk._get_proj()
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid}) RETURN e.status",
            params={"eid": result["event_id"]},
        ).result_set
        assert r[0][0] == "deprecated", r
        # the provenance it recorded survives the word — a revocation is not a
        # retraction of the dated fact
        r = proj.g.query(
            "MATCH (e:Event {eventId:$eid})-[:aboutPoint]->(p:Point) "
            "RETURN count(*)",
            params={"eid": result["event_id"]},
        ).result_set
        assert r[0][0] == 2, r


# ── Grounding ──────────────────────────────────────────────────────

class TestGroundingSeeding:
    """#15147 S7 — the approval no longer seeds the grounding a-vector.

    ⛔ RECORDED CONSEQUENCE, measured rather than glossed: `compute_grounding`
    seeds `a_i = 1.0` for `humanApproval` **Points** (`projection/grounding.py`),
    and the approval is an Event now. So an approval contributes no seed. What
    carries an approval into its dependents' belief is the Beta(10,1) prior on the
    Event plus the `approvedBy` IMPL fan-out — asserted by
    `test_dependent_claims_strengthen_after_approval` above, which is the claim
    that matters to a caller.

    The seed test that stood here measured the retired Point; leaving it would
    have pinned a record the model no longer writes. Teaching grounding to seed
    from decision/humanApproval EVENTS is a separate change (its population is
    `:Point` claims), not this lane's.
    """

    def test_mined_decision_does_not_seed_grounding(self, sdk):
        """A mined 'decision' point is NOT an approval seed."""
        sdk._create_point("decision", "let's use postgres")
        proj = sdk._get_proj()
        if hasattr(proj, "compute_grounding"):
            g = proj.compute_grounding()
            # No humanApproval point in graph → grounding all-zero
            assert all(v == 0.0 for v in g.values()) or len(g) == 0


# ── Reputation exclusion ──────────────────────────────────────────

class TestReputationExclusion:
    def test_reputation_not_inflated_by_own_approval(self, sdk):
        """compute_reputation excludes humanApproval events from outcomes."""
        subj, doc, c1, c2, result = _setup_approval(sdk)  # noqa: RUF059
        # An approval alone must not inflate the approver's reputation.
        # Beta reputation starts at (1,1) → mean 0.5; an approval-induced
        # IMPL counted as success would push it > 0.5.
        rep = sdk._compute_reputation(subj["id"])
        # If the exclusion works, reputation stays at baseline (no outcomes).
        assert rep.get("successes", 0) == 0 or rep.get("mean", 0.5) <= 0.6, \
            f"reputation inflated by own approval: {rep}"


# ── Tool registry surface ─────────────────────────────────────────

class TestToolRegistry:
    def test_human_approval_in_tool_registry(self):
        """The approval write is registered, through its #11609 lane B container.

        #4282 Phase 2: `tortoise_file_human_approval` retired into
        `tortoise_record_decision` (the approved target name for this write,
        beta-sdk-surface.md row 21), and the SDK method retired with it
        (`record_decision`). The capability assertion follows the container — and the
        retired name still ANSWERS through the #3883 shim, which is why SERVED did not
        shrink.
        """
        from tortoise.tool_registry import RETIRED_TOOL_REGISTRY, TOOL_REGISTRY
        names = [t.name for t in TOOL_REGISTRY]
        assert "tortoise_record_decision" in names
        td = next(t for t in TOOL_REGISTRY
                  if t.name == "tortoise_record_decision")
        assert td.sdk_method == "record_decision"
        assert td.http_policy is True
        retired = next(t for t in RETIRED_TOOL_REGISTRY
                       if t.name == "tortoise_file_human_approval")
        assert "tortoise_record_decision" in retired.retired_use_instead
