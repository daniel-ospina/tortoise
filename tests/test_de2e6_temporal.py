"""DE2E-6 — Temporal belief tracking (#786).

Epic plan §7 DE2E-6: dated NAND chain (D1/D2), CORRECTS branch via
supersede_point (D3), live-prior variant (wire at promotion), no-date
leg (no validFrom at all ⇒ open/unbounded start, §4.7 — never the ingest
wall clock, #3654). #438 carve-out: TemporalWire runs only inside the
mining post-pass with source_session provenance.

⛔ #15147 S7 — THE TIMELINE READ'S POPULATION CHANGED, so the assertions that
described it changed with it. `_belief_timeline` serves concluded decision
**Events** (`endedAt` + `outcome`) ordered by `endedAt`; it no longer serves
`pointKind:'decision'` Points, and its rows no longer carry `validFrom`,
`linked_by` or `outdated` — a decision Point is the retired shape (#14910).
This file still owns the TEMPORAL PASS (the NAND wires, the CORRECTS branch, the
date stamping, the candidate review), which is what DE2E-6 is about; the read's
own contract — population, order, newest-end window, `superseded` visibility —
now lives in `tests/test_15147_surface.py::TestBeliefTimelineServesDecisionEvents`
and is converted here where the temporal pass was the thing being observed.
"""
from __future__ import annotations

import os
import tempfile

import pytest

from tortoise.extractor import entity_stage_fixture
from tortoise.sdk import TortoiseSDK

T1 = "2026-07-01T10:00:00Z"
T2 = "2026-07-05T10:00:00Z"
T3 = "2026-07-10T10:00:00Z"

D1_TX = "Alice: We decided to use port 16379 for FalkorDB.\n"
D2_TX = "Alice: We decided to revert to port 16380 because the port 16379 decision was wrong.\n"
D3_TX = "Alice: We decided to supersede the port 16379 decision and use port 16380.\n"


@pytest.fixture()
def sdk(tmp_path):
    return TortoiseSDK(db_path=str(tmp_path / "t.db"),
                       event_log_path=str(tmp_path / "events.jsonl"))


def _mine(sdk, transcript, source_id, session_date, tmp):
    from tortoise.api import EventAPI
    from tortoise.log import EventLog
    from tortoise.mining import mine_conversation
    base = tmp or tempfile.mkdtemp()
    api = EventAPI(EventLog(os.path.join(base, "e.jsonl")),
                   initiated_by="extractor", agent_id="t",
                   projection=sdk._get_proj())
    return mine_conversation(
        transcript, source_id, api,
        entity_stage=entity_stage_fixture(),
        content_dedup=False,  # isolate the temporal pass (dedup is #784's)
        session_date=session_date,
        sdk=sdk)


def _decision_points(sdk):
    rows = sdk._get_proj().g.query(
        "MATCH (n:Point {pointKind:'decision'}) "
        "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
        "RETURN n.id, n.content, n.validFrom, n.status, n.outdated "
        "ORDER BY n.validFrom"
    ).result_set
    return rows


def _seed_topic(sdk, topic):
    """Create the topic Object the timeline query joins on."""
    sdk._get_proj().g.query("CREATE (o:Object {name:$t})", params={"t": topic})


def _set_valid_from(sdk, point_id, valid_from):
    """Stamp ``validFrom`` on an existing Point (the create path does not
    accept it — it is computed from the session date, #3654)."""
    sdk._get_proj().g.query(
        "MATCH (p:Point {id:$id}) SET p.validFrom = $vf",
        params={"id": point_id, "vf": valid_from})


def _seed_decision(sdk, topic, content, valid_from):
    """Seed one decision Point aboutObject-connected to ``topic``.

    Direct graph construction (no mining), so the timeline's window and
    ordering are exercised deterministically; the mining ingest path is
    covered by the tests above (#7293).
    """
    g = sdk._get_proj().g
    pid = f"tl-{topic}-{content}".replace(" ", "-")
    props = "id:$id, content:$c, status:'live', pointKind:'decision'"
    params = {"topic": topic, "id": pid, "c": content}
    if valid_from is not None:
        props += ", validFrom:$vf"
        params["vf"] = valid_from
    g.query(
        f"MATCH (o:Object {{name:$topic}}) "
        f"CREATE (p:Point {{{props}}})-[:aboutObject]->(o)",
        params=params)
    return pid


def _nand_between(sdk, a_id, b_id):
    rows = sdk._get_proj().g.query(
        "MATCH (op:Point {is_operator:true})-[:NAND]->(:Point {id:$a}), "
        "(op)-[:NAND]->(:Point {id:$b}) RETURN count(op)",
        params={"a": a_id, "b": b_id},
    ).result_set
    return rows[0][0]


class TestDe2e6:
    def test_dated_nand_chain(self, sdk, tmp_path):
        """D1 (T1) + D2 (T2, refute cues) → draft-to-draft NAND; validFrom
        stamped from the session dates."""
        r1 = _mine(sdk, D1_TX, "s-d1", T1, str(tmp_path))  # noqa: F841
        r2 = _mine(sdk, D2_TX, "s-d2", T2, str(tmp_path))
        assert r2["temporal_wired"] >= 1, r2
        pts = _decision_points(sdk)
        assert len(pts) >= 2
        by_content = {p[1]: p for p in pts}
        d1 = by_content.get("We decided to use port 16379 for FalkorDB.")
        d2 = by_content.get("We decided to revert to port 16380 because the port 16379 decision was wrong.")
        assert d1 and d2, f"decision points not found: {list(by_content)}"
        assert d1[2] == T1 and d2[2] == T2, (d1[2], d2[2])
        assert d1[3] == "draft" and d2[3] == "draft"
        assert _nand_between(sdk, d2[0], d1[0]) >= 1, (
            "D1/D2 must be linked by a draft-to-draft NAND"
        )
        # ⛔ The `belief_timeline` half that stood here asserted a `linked_by`
        # NAND chain over decision POINTS. That population is retired (#15147
        # S7) — a decision is an Event, and the timeline serves concluded
        # decision Events, which carry no NAND `linked_by`. The temporal WIRE is
        # what this test owns, and `_nand_between` above is its assertion.

    def test_live_prior_variant_wires_at_promotion(self, sdk, tmp_path):
        """D1 promoted live, then D2 mined: NO NAND at extraction, the
        temporal candidate surfaces to the review queue; after D2's
        promotion the NAND is wired live→live and the timeline shows both."""
        r1 = _mine(sdk, D1_TX, "s-v-d1", T1, str(tmp_path))  # noqa: F841
        pts = _decision_points(sdk)
        d1 = [p for p in pts if p[1].startswith("We decided to use port")][0]  # noqa: RUF015
        sdk._promote_point(d1[0])
        r2 = _mine(sdk, D2_TX, "s-v-d2", T2, str(tmp_path))
        assert r2["temporal_wired"] == 0, r2
        assert r2["temporal_candidates"] >= 1, r2
        cands = sdk.review_link_candidates("dedup", candidate_type="temporal")
        assert cands, "temporal candidate must surface to the review queue"
        assert cands[0]["target_id"] == d1[0]
        pts2 = _decision_points(sdk)
        d2 = [p for p in pts2 if p[1].startswith("We decided to revert")][0]  # noqa: RUF015
        assert _nand_between(sdk, d2[0], d1[0]) == 0, (
            "no NAND may be wired to a live prior at extraction"
        )
        approved = sdk.approve_merge(cands[0]["id"], action="merge")
        assert approved["deferred_to_promotion"] is True
        promoted = sdk._promote_point(d2[0])
        assert promoted["temporal_wired"] is True, promoted
        assert _nand_between(sdk, d2[0], d1[0]) == 1
        assert sdk._get_point(d1[0])["status"] == "live"
        assert sdk._get_point(d2[0])["status"] == "live"

    def test_explicit_replacement_supersedes(self, sdk, tmp_path):
        """D3 with supersede cues (prior live) → replacement candidate;
        approve + promote → supersede_point: D1 outdated:true + CORRECTS."""
        r1 = _mine(sdk, D1_TX, "s-r-d1", T1, str(tmp_path))  # noqa: F841
        d1 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to use port")][0]
        sdk._promote_point(d1[0])
        r3 = _mine(sdk, D3_TX, "s-r-d3", T3, str(tmp_path))
        assert r3["temporal_replacements"] >= 1, r3
        cands = sdk.review_link_candidates("dedup", candidate_type="temporal")
        repl = [c for c in cands if c["replacement"]]
        assert repl, f"replacement candidate expected: {cands}"
        sdk.approve_merge(repl[0]["id"], action="merge")
        d3 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to supersede")][0]
        promoted = sdk._promote_point(d3[0])
        assert promoted["superseded"] is True, promoted
        after = {p[1]: p for p in _decision_points(sdk)}
        assert after[d1[1]][4] is True or after[d1[1]][4] == "true", (
            "superseded prior must be outdated:true"
        )
        rows = sdk._get_proj().g.query(
            "MATCH (:Point {id:$new})-[:CORRECTS]->(:Point {id:$old}) "
            "RETURN count(*)",
            params={"new": d3[0], "old": d1[0]},
        ).result_set
        assert rows[0][0] >= 1, "CORRECTS edge must exist after supersede"

    def test_no_date_leaves_valid_from_absent(self, sdk, tmp_path):
        """No frontmatter date → NO ``validFrom`` property at all.

        §4.7: an absent ``validFrom`` is an **open/unbounded start** — the
        honest representation when the session date is unknown. The code
        must NOT stamp the ingest wall clock into the valid-time slot
        (#3654); the ingest instant stays on the transaction-time axis as
        ``createdAt``, so no information is lost.
        """
        r1 = _mine(sdk, D1_TX, "s-n-d1", None, str(tmp_path))  # noqa: F841
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {pointKind:'decision'}) "
            "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
            "RETURN n.id, n.content, n.validFrom, n.createdAt, "
            "       [k IN keys(n) WHERE k = 'validFrom']"
        ).result_set
        d1 = next(r for r in rows
                  if r[1].startswith("We decided to use port"))
        assert d1[2] is None, (
            "undated session must stamp no validFrom — absent is an open "
            "start (§4.7), not the ingest wall clock (#3654)"
        )
        assert d1[4] == [], (
            "validFrom must be ABSENT from the node, not merely NULL"
        )
        assert d1[3], "createdAt must still carry the ingest instant"
        assert d1[3] != T1, "createdAt is the ingest time, not a session date"
        # The undated leg must not change the wiring: a second undated
        # decision with refute cues still wires the draft-to-draft NAND.
        r2 = _mine(sdk, D2_TX, "s-n-d2", None, str(tmp_path))
        assert r2["temporal_wired"] >= 1, r2
        pts = {p[1]: p for p in _decision_points(sdk)}
        d2 = pts["We decided to revert to port 16380 because the port "
                 "16379 decision was wrong."]
        assert d2[2] is None, d2[2]
        assert _nand_between(sdk, d2[0], d1[0]) >= 1, (
            "undated decisions must still be wired by the draft-to-draft NAND"
        )

    def test_empty_string_session_date_is_undated_too(self, sdk, tmp_path):
        """#3654: the EMPTY string is the other undated form.

        ``""`` reaches the miner when a caller passes it directly or when
        the frontmatter carries an empty ``startedAt``. Since the #6140 ruling
        the read path reads ``validFrom=""`` as NO START RECORDED — i.e. an
        open start, the same answer an absent property gives — so the stored
        ``""`` is not hidden and not wrong, it is just the less honest spelling
        of the same fact: a datum that names no instant, which every reader has
        to interpret and which the write boundary warns about. Stamping nothing
        says it once.
        """
        _mine(sdk, D1_TX, "s-e-d1", "", str(tmp_path))
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {pointKind:'decision'}) "
            "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
            "RETURN n.content, n.validFrom, "
            "       [k IN keys(n) WHERE k = 'validFrom']"
        ).result_set
        d1 = next(r for r in rows
                  if r[0].startswith("We decided to use port"))
        assert d1[2] == [], (
            "an empty-string session date must stamp no validFrom at all — "
            f"'' is neither absent nor a start (#3654): {d1}"
        )
        assert d1[1] is None, d1[1]

    def test_padded_session_date_is_stored_stripped(self, sdk, tmp_path):
        """Undated-ness is decided on the STRIPPED form, so the stored value
        must be stripped too.

        Storing ``" 2026-07-01T10:00:00Z"`` verbatim would write a value that
        names no instant — read, since the #6140 ruling, as NO START RECORDED
        rather than as the date the caller meant. So the harm is not
        invisibility: a DATED session would silently become an undated one, and
        the point would sort as if it had always been true.
        """
        _mine(sdk, D1_TX, "s-p-pad", f"  {T1}  ", str(tmp_path))
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {pointKind:'decision'}) "
            "WHERE (n.is_operator IS NULL OR n.is_operator = false) "
            "RETURN n.content, n.validFrom"
        ).result_set
        d1 = next(r for r in rows
                  if r[0].startswith("We decided to use port"))
        assert d1[1] == T1, (
            f"a whitespace-padded session date must be stored stripped: {d1[1]!r}"
        )

    def test_source_session_provenance(self, sdk, tmp_path):
        """#438 carve-out audit: temporal candidates carry source_session."""
        r1 = _mine(sdk, D1_TX, "s-p-d1", T1, str(tmp_path))  # noqa: F841
        d1 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to use port")][0]
        sdk._promote_point(d1[0])
        _mine(sdk, D2_TX, "s-p-d2", T2, str(tmp_path))
        cands = sdk.review_link_candidates("dedup", candidate_type="temporal")
        rows = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.source_session",
            params={"id": cands[0]["id"]},
        ).result_set
        assert rows and rows[0][0] == "s-p-d2", (
            "temporal candidate must carry the source_session provenance"
        )


class TestDe2e6ReviewFixes:
    """#1080 code-review regressions."""

    def test_replace_wording_is_replacement(self, sdk, tmp_path):
        """P1: 'replace' wording must be an explicit-replacement candidate
        (was: treated as a plain contradiction — no supersede)."""
        r1 = _mine(sdk, D1_TX, "s-f-r1", T1, str(tmp_path))  # noqa: F841
        d1 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to use port")][0]
        sdk._promote_point(d1[0])
        r3 = _mine(sdk,
                   "Alice: We decided to replace the port 16379 decision with port 16390.\n",
                   "s-f-r3", T3, str(tmp_path))
        assert r3["temporal_replacements"] >= 1, r3
        cands = sdk.review_link_candidates("dedup", candidate_type="temporal")
        assert any(c["replacement"] for c in cands), cands

    def test_no_double_nand_same_session(self, sdk, tmp_path):
        """P2: both sides of a contradictory pair carrying refute cues →
        exactly ONE NAND operator (was: wired twice, doubling the EP
        penalty).

        ⛔ #12067 UPDATE, and the reason the old expectation is now false: this
        pair already carries an IMPL from the SAME mining pass, and the CLOSED
        MECHANISM SET refuses a DIFFERENT mechanism on one pair — so the NAND is
        not written at all (measured: 0 NAND, 1 IMPL) and the refusal is NAMED in
        the mining report (`temporal_nand_refused`) instead of escaping
        `_temporal_wire` into `mine`'s `except Exception`, which used to abandon
        the whole temporal pass for the batch and zero every temporal key.

        ⛔ WHAT THIS TEST DOES **NOT** PROVE, stated so a later lane cannot read
        it as cover (review round 9, P3 — measured): the closure refuses only a
        DIFFERENT mechanism on the pair (`_mechanism_conflicts_for_pairs` skips
        `otype == mechanism`), so a SECOND NAND over one pair is still accepted.
        The "wired twice" defect this test is titled for is therefore still
        prevented by `wired_pairs` in `_temporal_wire`, NOT by the closure — and
        this fixture cannot tell them apart, because the IMPL is already on the
        pair, so both arms produce 0 NAND either way. Do not delete
        `wired_pairs` on the strength of this test; the same-mechanism duplicate
        needs its own pin.
        """
        report = _mine(
            sdk,
            "Alice: We decided to use port 16379.\nBob: We decided to revert to port 16380 because the port 16379 decision was wrong.\n",
            "s-dbl", T1, str(tmp_path))
        nand_rows = sdk._get_proj().g.query(
            "MATCH (op:Point {is_operator:true})-[:NAND]->(:Point) "
            "RETURN count(DISTINCT op)"
        ).result_set
        assert nand_rows[0][0] == 0, nand_rows
        mech = sdk._get_proj().g.query(
            "MATCH (op:Point {is_operator:true}) RETURN op.op_type"
        ).result_set
        assert [r[0] for r in mech] == ["IMPL"], mech
        assert report["temporal_wired"] == 0, report
        assert report.get("temporal_nand_refused"), report

    def test_yaml_date_object_no_crash(self, sdk, tmp_path):
        """P2: unquoted YAML date (datetime.date) must not crash the pass —
        validFrom normalized to ISO."""
        from tortoise.sdk import TortoiseSDK  # noqa: F401
        d1 = sdk._create_point("decision", "We decided to use port 16379.",  # noqa: F841
                              status="live")
        corpus = tmp_path / "corpus-y"
        corpus.mkdir()
        (corpus / "s.md").write_text(
            "---\nsessionId: s-yaml\n"
            "date: 2026-07-01\n"  # YAML → datetime.date
            "---\n\n"
            "Alice: We decided to revert to port 16380 because the port 16379 decision was wrong.\n")
        res = sdk.mine_knowledge_from_directory(str(corpus), extract_entities=False)
        assert res.get("temporal_error") is None, res
        pts = _decision_points(sdk)
        d2 = [p for p in pts if p[1].startswith("We decided to revert")]
        if d2:
            assert d2[0][2] == "2026-07-01", d2[0][2]

    def test_reapprove_same_action_noop(self, sdk, tmp_path):
        """P2: re-approving with the same action emits no duplicate event."""
        import json  # noqa: F401
        r1 = _mine(sdk, D1_TX, "s-i-d1", T1, str(tmp_path))  # noqa: F841
        d1 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to use port")][0]
        sdk._promote_point(d1[0])
        _mine(sdk, D2_TX, "s-i-d2", T2, str(tmp_path))
        cand = sdk.review_link_candidates("dedup", candidate_type="temporal")[0]
        sdk.approve_merge(cand["id"], action="merge")
        sdk.approve_merge(cand["id"], action="merge")
        log = sdk._get_event_log().read_all()
        rec = [e for e in log if e.get("type") == "DedupeRecorded"]
        assert len(rec) == 1, f"no duplicate events expected, got {len(rec)}"

    def test_superseding_marks_the_prior_outdated(self, sdk, tmp_path):
        """P2: after a replacement supersede the PRIOR is outdated and a CORRECTS
        edge names its successor — the temporal pass's own contract.

        ⛔ The `belief_timeline` half that stood here (a CORRECTS `linked_by` and
        an `outdated` row) described the decision-POINT population, which #15147
        S7 retired. The replaced-record read now lives in
        `tests/test_15147_surface.py` and asserts the EVENT form: a superseded
        decision Event stays in the chain and is marked `superseded`.
        """
        r1 = _mine(sdk, D1_TX, "s-t-d1", T1, str(tmp_path))  # noqa: F841
        d1 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to use port")][0]
        sdk._promote_point(d1[0])
        r3 = _mine(sdk, D3_TX, "s-t-d3", T3, str(tmp_path))  # noqa: F841
        cands = sdk.review_link_candidates("dedup", candidate_type="temporal")
        repl = [c for c in cands if c["replacement"]][0]  # noqa: RUF015
        sdk.approve_merge(repl["id"], action="merge")
        d3 = [p for p in _decision_points(sdk)  # noqa: RUF015
              if p[1].startswith("We decided to supersede")][0]
        sdk._promote_point(d3[0])
        after = {p[1]: p for p in _decision_points(sdk)}
        assert after[d1[1]][4] is True or after[d1[1]][4] == "true", (
            "the superseded prior must be outdated:true")
        rows = sdk._get_proj().g.query(
            "MATCH (:Point {id:$new})-[:CORRECTS]->(:Point {id:$old}) "
            "RETURN count(*)",
            params={"new": d3[0], "old": d1[0]},
        ).result_set
        assert rows[0][0] >= 1, "CORRECTS edge must exist after supersede"


