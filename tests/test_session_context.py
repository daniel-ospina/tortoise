"""Tests for session_context() (#6989) — what happened last session.

Runnable with: .venv/bin/python -m pytest tests/test_session_context.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk():
    """SDK with temp database."""
    db_path = os.path.join(tempfile.mkdtemp(prefix="tortoise_sc_test_"), "test.db")
    sdk = TortoiseSDK(db_path)
    yield sdk
    sdk.close()
    shutil.rmtree(os.path.dirname(db_path), ignore_errors=True)


class TestSessionContext:
    def test_empty_db_returns_no_prior_sessions(self, sdk):
        """Empty database → no_prior_sessions=true, all lists empty."""
        result = sdk._session_context()
        assert result["no_prior_sessions"] is True
        assert result["diary_entries"] == []
        assert result["recent_points"] == []
        assert result["recent_events"] == []
        assert result["confidence_changes"] == []

    def test_with_diary_entries(self, sdk):
        """Diary entries populate diary_entries, no_prior_sessions becomes false."""
        sdk._diary_write("pi-agent", "SESSION:2026-07-19|built.session.context|★★★")
        sdk._diary_write("claude-agent", "SESSION:2026-07-19|reviewed.code|★★")

        result = sdk._session_context()
        assert result["no_prior_sessions"] is False
        assert len(result["diary_entries"]) == 2
        assert result["diary_entries"][0]["pointKind"] == "diary"

    def test_with_points(self, sdk):
        """Non-diary points populate recent_points, no_prior_sessions false."""
        sdk._create_point("statement", "something happened")
        sdk._create_point("decision", "we decided X")

        result = sdk._session_context()
        assert result["no_prior_sessions"] is False
        assert len(result["recent_points"]) == 2
        assert result["diary_entries"] == []
        assert result["recent_events"] == []

    def test_with_confidence_changes(self, sdk):
        """Points with computed confidence populate confidence_changes section."""
        import datetime as _dt
        proj = sdk._get_proj()
        # Write confidence to graph directly (EP requires operator chains)
        p = sdk._create_point("statement", "a test claim")
        now = _dt.datetime.now(_dt.timezone.utc).isoformat()  # noqa: UP017
        proj.g.query(
            "MATCH (n:Point {id:$id}) SET n.confidence = 0.85, n.updatedAt = $now",
            params={"id": p["id"], "now": now},
        )

        result = sdk._session_context()
        assert result["no_prior_sessions"] is False
        assert len(result["confidence_changes"]) >= 1
        cc = result["confidence_changes"][0]
        assert cc["id"] == p["id"]
        assert cc["confidence"] == 0.85
        assert "updatedAt" in cc

    def test_with_events(self, sdk):
        """Events populate recent_events section."""
        # checkpoint emits EventRecorded → Event nodes
        sdk.mine_knowledge_from_session(items=[{"wing": "proj", "room": "decisions", "content": "decision X"}], agent_name="test-agent")

        result = sdk._session_context()
        assert result["no_prior_sessions"] is False
        assert len(result["recent_events"]) >= 1
        ev = result["recent_events"][0]
        assert ev["eventKind"] == "pointAdded"
        assert ev["subject"] == "test-agent"

    def test_operator_exclusion(self, sdk):
        """Operator Points are excluded from recent_points."""
        # Create normal points first (operators need source/target points)
        a = sdk._create_point("statement", "claim A")
        b = sdk._create_point("statement", "claim B")
        sdk._create_operator("IMPL", a["id"], [b["id"]])

        result = sdk._session_context()
        # Should have 2 regular points, not the operator
        point_kinds = [p["pointKind"] for p in result["recent_points"] if p.get("pointKind")]
        assert "statement" in point_kinds
        # No operator points should leak in
        for p in result["recent_points"]:
            assert not p.get("is_operator")

    # ── #2207: digest noise filter ────────────────────────────────────
    # The session-start digest must surface genuine decision/claim points —
    # markdown rule lines ('---', '*Gate: filed as child issue…'), list/table
    # fragments and 'Label: value' config residue are filtered out.

    def test_digest_excludes_markdown_rule_noise(self, sdk):
        """#2207: markdown HR/bullet-rule/table/heading fragments and config
        label lines never appear in recent_points as 'recent decisions'."""
        sdk._create_point("decision", "We decided to adopt BSL 1.1 for the engine")
        for content in (
            "---",
            "*Gate: filed as child issue via `issue-creation` — number "
            "recorded in the epic plan doc (Stage 4).",
            "| Trigger | Must invoke | Consequence |",
            "## Git Workflow",
            "model: gpt-5",
            "* HARD RULE: Skill Compliance",
        ):
            sdk._create_point("statement", content)

        result = sdk._session_context()
        contents = [p.get("content", "") for p in result["recent_points"]]
        assert any("BSL 1.1" in c for c in contents), contents
        for noise in ("Gate:", "| Trigger", "## Git", "model: gpt-5",
                      "HARD RULE"):
            assert not any(noise in c for c in contents), contents
        # Bare '---' must not appear as a line (structural separator)
        assert not any(c.strip() == "---" for c in contents), contents
        print("PASS test_digest_excludes_markdown_rule_noise")

    def test_digest_keeps_genuine_points_of_any_kind(self, sdk):
        """#2207: filtering is noise-targeted — genuine prose points and
        decisions (any length/kind) still surface."""
        sdk._create_point("decision", "Use FalkorDB as primary graph store")
        sdk._create_point("observation", "Alpha in production")
        sdk._create_point("statement", "we decided X")
        sdk._create_point("statement", "something happened")

        result = sdk._session_context()
        contents = [p.get("content", "") for p in result["recent_points"]]
        for expected in ("Use FalkorDB as primary graph store",
                         "Alpha in production", "we decided X",
                         "something happened"):
            assert any(expected in c for c in contents), contents
        print("PASS test_digest_keeps_genuine_points_of_any_kind")

    def test_digest_filter_shared_pure_function(self, sdk):
        """#2207: the noise definition is a pure function over content so
        local digest, hosted /v1/context and the CLI share one rule set."""
        from tortoise.sdk import _is_digest_noise
        for noise in (None, "", "---", "***", "...", "* ",
                      "*Gate: filed as child issue via `issue-creation`.",
                      "| Trigger | Must invoke |", "## Header", "> quote",
                      "```python\nx=1\n```", "model: gpt-5",
                      "TORTOISE_DB_URI: docker://:x@localhost:6379/t",
                      "* HARD RULE: Skill Compliance", "1. **Model:** pick X",
                      # #2434 P2-2: lowercase family labels are config/
                      # transcript residue, NOT the SDK's authored shapes —
                      # they stay noise even though the capitalized SDK
                      # spellings below are exempt.
                      "decision: pending", "reason: revert",
                      "option: auto", "finding: x",
                      "approved: scanner-release-2.4.1"):
            assert _is_digest_noise(noise) is True, noise
        for clean in ("Use FalkorDB as primary graph store",
                      "We decided to adopt BSL 1.1 for the engine",
                      "Alpha in production", "we decided X",
                      "claim A", "decision X",
                      "We chose BSL 1.1 because it converts to MPL-2.0 later.",
                      "1. We decided to adopt BFS because it is simpler to operate.",
                      # #2225: the SDK's own label-led decision-writer shapes
                      # (authored spelling: Decision/Approved/Reason/Finding/
                      # Option N — never lowercased by any capture path) are
                      # genuine decisions, never digest noise.
                      "Decision: adopt FalkorDB as the primary graph store",
                      "Approved: scanner-release-2.4.1",
                      "Finding: FalkorDB survives the 10k-node benchmark",
                      "Reason: the migration cost is low",
                      "Option 1: JSON",
                      "2026-09-06: we decided to pin v2.5.1"):
            assert _is_digest_noise(clean) is False, clean
        print("PASS test_digest_filter_shared_pure_function")


# ── #2225 (post-batch bug hunt): SDK decision-writer shapes survive ───
# The digest noise filter (#2207/#2225) must NOT drop the SDK's own
# label-led decision content — 'Decision: …' (file_decision), 'Approved: …'
# (file_human_approval), 'Option N: …' rows and the decide flows'
# 'Reason:'/'Finding:' leads are genuine decisions, not rule/config residue.
# Pre-fix those shapes were filtered as noise, so a decisions-only graph read
# as "no prior sessions" (#2434 review round: reproduced honestly below via
# decide-flow label shapes — file_decision/file_human_approval also write
# Option rows, evidence prose and an Event that masked the second-order bug).

def _digest_contents(sdk) -> list[str]:
    return [p.get("content", "") for p in sdk._session_context()["recent_points"]]


class TestDigestKeepsSdkDecisionShapes:
    """⛔ #15147 S6/S7 — THE TWO WRITERS NO LONGER MINT POINTS, so the digest
    carries them on the surface it already has for non-Point records.

    `write_question` and `record_decision` used to leave a `pointKind: 'decision'`
    Point (plus `option` Points) behind, and these two tests asserted those rows
    survived the #2207 noise filter. Both writers file decision **Events** now
    (design §1), so the record is in `recent_events`, and the only Points they
    still mint are the evidence statements. The product claim of #2225 — a graph
    full of decisions must not read as "no prior sessions" — is unaffected:
    `no_prior_sessions` counts `recent_events` too (`sdk._session_context`), and
    the third test below still proves the filter on the label-led Point shapes
    that DO exist (a decide flow files them through `create_point`).
    """

    def test_write_question_surfaces_the_event_and_its_evidence_claims(self, sdk):
        """The decision is an Event; its evidence is a Point — both in the digest."""
        res = sdk.write_question(
            ["adopt FalkorDB as the primary graph store",
             "keep the current store"],
            ["FalkorDB survives the 10k-node benchmark",
             "the current store times out on write bursts"],
            choice=0,
        )
        ctx = sdk._session_context()
        contents = [p.get("content", "") for p in ctx["recent_points"]]
        assert any("FalkorDB survives the 10k-node benchmark" in c
                   for c in contents), (
            f"the evidence claim is a Point and must reach the digest: {contents}")
        assert any(
            e.get("id") == res["decision_id"] or e.get("eventId") == res["decision_id"]
            for e in ctx["recent_events"]), (
            f"the decision Event is missing from the digest: {ctx['recent_events']}")
        assert not any(p.get("id") == res["decision_id"]
                       for p in ctx["recent_points"]), (
            "the decision is still filed as a Point")

    def test_record_decision_surfaces_the_approval_event(self, sdk):
        """The approval is an Event carrying the artifact; no Point is minted."""
        claim = sdk._create_point("decision", "ship the scanner build to internal testing")
        subj = sdk._create_subject("daniel", "engineer")
        doc = sdk._create_document("scanner-release-2.4.1", "artifact")
        res = sdk.record_decision(
            approver_id=subj["id"],
            artifact_id=doc["id"],
            point_ids=[claim["id"]],
        )
        assert res["decision_point_id"] is None, res
        ctx = sdk._session_context()
        approval = [e for e in ctx["recent_events"]
                    if e.get("id") == res["event_id"]
                    or e.get("eventId") == res["event_id"]]
        assert approval, (
            f"the approval Event is missing from the digest: {ctx['recent_events']}")
        assert approval[0].get("eventKind") == "humanApproval", approval[0]
        assert not any(p.get("id") == res["event_id"]
                       for p in ctx["recent_points"]), (
            "the approval is still filed as a Point")

    def test_decisions_only_graph_is_not_no_prior_sessions(self, sdk):
        """Second-order regression (#2225): a graph whose recent points are
        ALL decide-flow label shapes must NOT report 'no prior sessions' —
        no_prior_sessions is computed AFTER the digest filter, so dropping
        every label-led shape made an all-decision graph read as empty.

        Deliberately NOT via file_decision()/file_human_approval(): those
        writers also leave Option rows, evidence prose and an Event behind,
        which the pre-fix filter let through and masked the second-order bug
        (review #2434 P2-1). The decide flow files its label-led content via
        create_point exactly as below — 'Decision: …' (file_decision),
        'Reason:'/'Finding:' leads (decide-flow research findings) — and with
        no other point kind present every one of them must survive the digest.
        """
        sdk._create_point("decision", "Decision: adopt BSL 1.1 for the engine")
        sdk._create_point("evidence", "Finding: FalkorDB survives the 10k-node benchmark")
        sdk._create_point("evidence", "Reason: it converts to MPL-2.0 later")
        ctx = sdk._session_context()
        assert ctx["no_prior_sessions"] is False, (
            "all-decision graph must not read as empty")
        contents = [p.get("content", "") for p in ctx["recent_points"]]
        assert len(contents) == 3, ctx["recent_points"]
        for shape in ("Decision: adopt BSL 1.1", "Finding: FalkorDB",
                      "Reason: it converts"):
            assert any(shape in c for c in contents), (shape, contents)

    def test_rule_noise_still_filtered_beside_decision_shapes(self, sdk):
        """The #2207 filter keeps working: rule/config residue created in
        the SAME graph as decision shapes never reaches the digest."""
        # ⛔ The label-led Point shape is written DIRECTLY: `write_question` files
        # an Event now (#15147 S6), and the shape this test guards — a Point whose
        # content leads with a decision label — is what a decide flow and any
        # legacy writer still produce through `create_point`.
        sdk._create_point("decision", "Decision: adopt YAML")
        for content in ("---", "*Gate: filed as child issue via `issue-creation`.",
                        "| Trigger | Must invoke |", "model: gpt-5",
                        "TORTOISE_DB_URI: docker://:x@localhost:6379/t",
                        "* HARD RULE: Skill Compliance"):
            sdk._create_point("statement", content)
        contents = _digest_contents(sdk)
        assert any(c.startswith("Decision: adopt YAML") for c in contents), contents
        for noise in ("Gate:", "| Trigger", "model: gpt-5", "TORTOISE_DB_URI",
                      "HARD RULE"):
            assert not any(noise in c for c in contents), (noise, contents)
        assert not any(c.strip() == "---" for c in contents), contents
