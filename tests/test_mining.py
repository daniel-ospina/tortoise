"""GAP-15 #7003: Conversation mining pipeline tests.

ConversationMiner → extractor → ≥3 EventRecorded events per session.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: I001

from tortoise.api import EventAPI  # noqa: E402, RUF100
from tortoise.log import EventLog  # noqa: E402, RUF100
from tortoise.mining import ConversationMiner  # noqa: E402, RUF100
from tortoise.mining import (  # noqa: E402, RUF100
    EpSafeCommit,
    quarantine_batch,
    list_quarantined,
    batch_status,
    BATCH_STATUS_ACTIVE,  # noqa: F401
    BATCH_STATUS_COMMITTED,
    BATCH_STATUS_QUARANTINED,
)
from tortoise.sdk import TortoiseSDK  # noqa: E402, RUF100


def _tmp(name):
    return os.path.join(tempfile.mkdtemp(prefix="tortoise_"), name)


def _api():
    log = EventLog(_tmp("events.jsonl"))
    return EventAPI(log, initiated_by="extractor", agent_id="test"), log


# ── Gate: ≥3 events per session ──────────────────────────────────

# #1198: committed sample-transcript fixture — the file beta testers run
# `tortoise mine-conversation` against. Module-level so pytest, the fixture
# and the `__main__` block share ONE resolution (no drift if it moves).
SAMPLE_TRANSCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "sample_transcript.txt")


@pytest.fixture
def sample_transcript_path():
    """Path to the committed sample transcript fixture (#1198)."""
    return SAMPLE_TRANSCRIPT


def _read_sample_transcript(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_mine_sample_transcript(sample_transcript_path):
    """#1198 smoke gate: mining the committed sample transcript produces
    ≥3 EventRecorded events (meeting + decision + friction) and draft Points
    carrying Source provenance (provenance.source_id).

    The transcript is the fixture beta testers run `tortoise mine-conversation`
    against — the test pins the behavior the docs promise. The event kinds are
    asserted UNCONDITIONALLY (no "or milestone" escape hatch): the fixture
    must demonstrate the full mix or the docs overpromise.
    """
    source_id = "sample-meeting"
    miner = ConversationMiner()
    api, log = _api()

    transcript = _read_sample_transcript(sample_transcript_path)
    result = miner.mine(transcript, source_id, api)

    # Gate: ≥3 events per session (WF4) — the fixture must demonstrate the
    # full mix the docs advertise: meeting + decision + friction.
    assert result["events"] >= 3, (
        f"Gate failed: {result['events']} events < 3 minimum"
    )
    assert result["points"] > 0, "Expected at least 1 Point"

    # Verify EventRecorded events in log
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]
    assert len(recorded) >= 3, f"Expected ≥3 EventRecorded in log, got {len(recorded)}"

    # Meeting + decision + friction mix (indicator I2 of #1198). Friction is
    # required, not optional — milestone is a fallback for sparse sessions.
    kinds = [e["event"]["eventKind"] for e in recorded]
    assert "meeting" in kinds, f"Expected 'meeting' in event kinds: {kinds}"
    assert "decision" in kinds, f"Expected 'decision' in event kinds: {kinds}"
    assert "friction" in kinds, f"Expected 'friction' in event kinds: {kinds}"

    # Draft Points with Source provenance (indicator I3): every extraction
    # Point enters the log as status=draft and carries provenance.source_id
    # = the meeting's source_id, plus extractedFrom for the Source link.
    points = [e for e in events if e["type"] == "PointAdded"]
    assert len(points) >= 1, "Expected at least 1 PointAdded"
    for ev in points:
        pt = ev["point"]
        assert pt.get("status") == "draft", (
            f"Extraction Point must be draft, got {pt.get('status')}: {pt['content'][:60]}"
        )
        prov = pt.get("provenance") or {}
        assert prov.get("source_id") == source_id, (
            f"Point provenance.source_id must be {source_id!r}, got {prov.get('source_id')}"
        )
        assert pt.get("extractedFrom") == source_id, (
            f"Point extractedFrom must be {source_id!r}, got {pt.get('extractedFrom')}"
        )

    print(f"PASS test_mine_sample_transcript "
          f"({result['events']} events {kinds}, {result['points']} draft points)")


def test_mine_derives_milestone():
    """Milestone fallback (#1198 / ConversationMiner._derive_events): a
    sparse session with a >60-char significant-finding point and no
    decision/friction cues emits a 'milestone' event."""
    miner = ConversationMiner()
    api, log = _api()
    transcript = (
        "Alice: This is a significant discovery for the memory backend, and we "
        "should investigate it thoroughly before the next review cycle.\n"
        "Bob: The investigation will require careful coordination across the "
        "whole team.\n"
    )
    result = miner.mine(transcript, "test_milestone", api)
    recorded = [e for e in log.read_all() if e["type"] == "EventRecorded"]
    kinds = [e["event"]["eventKind"] for e in recorded]
    assert "milestone" in kinds, f"Expected 'milestone' event, got: {kinds}"
    assert result["events"] >= 2, "meeting + milestone expected"
    print(f"PASS test_mine_derives_milestone ({result['events']} events, kinds: {kinds})")


# #1215 P2 c70: the CLI tests below depend on extractor determinism —
# `mine-conversation` never passes --model, so ConversationMiner.
# _make_extractor() returns the heuristic offline MockExtractor
# (extractor.py, no LLM/network). Event counts/kinds are therefore
# reproducible; wiring a model here would make the ≥3-event gate and the
# kind assertions non-deterministic (and the tests would need API keys).
def test_cli_mine_conversation_flow(sample_transcript_path, tmp_path,
                                    monkeypatch, capsys):
    """#1198: the `tortoise mine-conversation` CLI end-to-end on the sample.

    Pins what the quickstart docs promise testers: rc=0 + 'GATE PASSED' on a
    mined transcript, rc=1 on a descoped (<3 events) transcript, rc=1 on a
    missing file. The success path must exit 0 so scripts can chain it.
    """
    from tortoise.__main__ import main

    monkeypatch.chdir(tmp_path)

    # Success: sample transcript mines ≥3 events → rc 0
    rc = main(["mine-conversation", sample_transcript_path,
               "--source-id", "cli-smoke"])
    assert rc == 0, f"mine-conversation must exit 0 on success, got {rc}"
    out = capsys.readouterr().out
    assert "GATE PASSED" in out
    # Parse the emitted [kind] event lines rather than substring-scanning
    # free-form output (a hint line mentioning 'decision' must not pass).
    kinds = re.findall(r"^  \[(\w+)\]", out, re.M)
    assert "meeting" in kinds and "decision" in kinds and "friction" in kinds, (
        f"CLI event lines must include meeting+decision+friction, got {kinds}"
    )
    log_path = tmp_path / "mine-cli-smoke.jsonl"
    assert log_path.exists(), "mining log must be written to cwd"
    # The log the tester gets must actually hold draft Points with Source
    # provenance — not just a passing printout.
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    points = [e["point"] for e in entries if e["type"] == "PointAdded"]
    assert points, "mined log must contain PointAdded entries"
    for pt in points:
        assert pt["status"] == "draft"
        assert pt["provenance"]["source_id"] == "cli-smoke"
        assert pt["extractedFrom"] == "cli-smoke"

    # Descoped: a one-liner yields <3 events → rc 1 (WF4 permanently-descoped)
    sparse = tmp_path / "sparse.txt"
    sparse.write_text("Alice: Hi.\n", encoding="utf-8")
    rc = main(["mine-conversation", str(sparse), "--source-id", "sparse"])
    assert rc == 1, f"descoped session must exit 1, got {rc}"
    assert "GATE FAILED" in capsys.readouterr().out

    # Missing file → rc 1 with the documented stderr note (no crash)
    rc = main(["mine-conversation", "no-such-transcript.txt"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Transcript not found" in err, f"stderr must name the missing file, got: {err!r}"


def test_cli_mine_conversation_gate_boundary(tmp_path, monkeypatch, capsys):
    """#1198: the ≥3-event gate boundary is a fencepost the CLI must honor.

    Exactly 3 events (meeting + 2 decisions, no friction) → rc 0 / GATE
    PASSED; exactly 2 events (meeting + 1 decision) → rc 1 / GATE FAILED.
    """
    from tortoise.__main__ import main

    monkeypatch.chdir(tmp_path)
    three = tmp_path / "three.txt"
    three.write_text(
        "Alice: We decided to use FalkorDB for the memory backend.\n"
        "Bob: We agreed to commit to the Q3 timeline.\n",
        encoding="utf-8",
    )
    rc = main(["mine-conversation", str(three), "--source-id", "three"])
    assert rc == 0, f"exactly 3 events must pass the gate, got rc {rc}"
    assert "GATE PASSED" in capsys.readouterr().out

    two = tmp_path / "two.txt"
    two.write_text(
        "Alice: We decided to use FalkorDB for the memory backend.\n",
        encoding="utf-8",
    )
    rc = main(["mine-conversation", str(two), "--source-id", "two"])
    assert rc == 1, f"2 events must fail the gate, got rc {rc}"
    assert "GATE FAILED" in capsys.readouterr().out


def test_mine_events_have_required_fields():
    """All EventRecorded events have required fields: eventId, eventKind, subject, object."""
    miner = ConversationMiner()
    api, log = _api()

    transcript = (
        "Alice: We decided to use FalkorDB for the memory backend.\n"
        "Bob: I disagree because Postgres would be simpler.\n"
        "Alice: But Postgres graph queries are slow for our use case.\n"
    )

    result = miner.mine(transcript, "test_fields", api)  # noqa: F841
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]

    required = ["eventId", "eventKind", "subject", "object", "startedAt", "participants"]
    for ev in recorded:
        inner = ev["event"]
        for field in required:
            assert field in inner, f"Missing field '{field}' in event {inner.get('eventId')}"
        assert len(inner["eventId"]) > 0, "eventId must not be empty"
        assert len(inner["eventKind"]) > 0, "eventKind must not be empty"

    print(f"PASS test_mine_events_have_required_fields ({len(recorded)} events)")


def test_mine_derives_decisions():
    """Decision language in transcript produces 'decision' events."""
    miner = ConversationMiner()
    api, log = _api()

    transcript = (
        "Alice: We decided to adopt the new pricing model.\n"
        "Alice: I agree with Bob's assessment.\n"
        "Bob: We should commit to the Q3 timeline.\n"
    )

    result = miner.mine(transcript, "test_decisions", api)  # noqa: F841
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]
    kinds = [e["event"]["eventKind"] for e in recorded]

    assert "decision" in kinds, f"Expected 'decision' event, got: {kinds}"
    print(f"PASS test_mine_derives_decisions ({len(recorded)} events, kinds: {kinds})")


def test_mine_derives_friction():
    """Conflict language + NAND operators produce 'friction' events."""
    miner = ConversationMiner()
    api, log = _api()

    transcript = (
        "Alice: We should use React.\n"
        "Bob: However, Vue is simpler and contradicts React's complexity claims.\n"
        "Alice: But React has the larger ecosystem.\n"
    )

    result = miner.mine(transcript, "test_friction", api)  # noqa: F841
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]
    kinds = [e["event"]["eventKind"] for e in recorded]

    # Friction must come from NAND operators and/or conflict-language points.
    # Regression for #325: the friction-language fallback used to be a no-op
    # `pass` — conflict-language friction was never emitted.
    assert "friction" in kinds, f"Expected 'friction' event, got: {kinds}"
    print(f"PASS test_mine_derives_friction ({len(recorded)} events, kinds: {kinds})")



def test_mine_friction_from_conflict_language_without_nand():
    """Regression #325: conflict-language in a point that is NOT covered by a
    NAND operator must still produce a friction event. The old fallback loop
    was a literal `pass` — conflict-language friction was never emitted."""
    miner = ConversationMiner()
    api, log = _api()

    # A single disagreement-cue point, no NAND operators (MockExtractor only
    # emits NAND when two points are in tension — a lone claim has none).
    transcript = "Alice: This approach does not agree with our findings.\n"

    result = miner.mine(transcript, "test_friction_lang", api)  # noqa: F841
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]
    kinds = [e["event"]["eventKind"] for e in recorded]

    assert "friction" in kinds, f"Expected conflict-language friction, got: {kinds}"


def test_mine_sparse_transcript():
    """Transcript with minimal content still produces at least a meeting event."""
    miner = ConversationMiner()
    api, log = _api()

    transcript = (
        "Alice: We should think about the problem more carefully.\n"
    )

    result = miner.mine(transcript, "test_sparse", api)  # noqa: F841
    events = log.read_all()
    recorded = [e for e in events if e["type"] == "EventRecorded"]

    assert len(recorded) >= 1, f"Expected at least meeting event, got {len(recorded)}"
    kinds = [e["event"]["eventKind"] for e in recorded]
    assert "meeting" in kinds, f"Expected meeting event, got {kinds}"
    print(f"PASS test_mine_sparse_transcript ({len(recorded)} events, kinds: {kinds})")

def test_mine_preserves_point_content():
    """Extracted Points are findable in the log with correct provenance."""
    miner = ConversationMiner()
    api, log = _api()

    transcript = (
        "Alice: FalkorDB is the right choice for graph storage.\n"
        "Bob: I agree because it uses the Redis protocol which is battle-tested.\n"
    )

    result = miner.mine(transcript, "test_prov", api)  # noqa: F841
    events = log.read_all()
    points = [e for e in events if e["type"] == "PointAdded"]

    assert len(points) >= 2, f"Expected >=2 Points, got {len(points)}"
    contents = [p["point"]["content"] for p in points]
    assert any("FalkorDB" in c for c in contents), f"No Point mentions FalkorDB: {contents}"
    print(f"PASS test_mine_preserves_point_content ({len(points)} points)")


# ── Phase-4 EP-safe batch commit (#785) ──────────────────────────────
# W-3 gate + batch-level quarantine state machine. Uses FalkorDBLite via
# TortoiseSDK (same embedded projection the pipeline writes through).


def _set_status(sdk, pid, status):
    """Direct status write — test seam for pre-#780 paths.

    create_operator auto-promotes the SOURCE Point to live (#131) and, since
    #5089, writes the operator node's own status too ('live' on the default
    posture, 'draft' under `promote_source=False`). Fixtures that need a
    legacy status-less operator, or a status the door would not write, write it
    directly here.
    """
    sdk._get_proj().g.query(
        "MATCH (n:Point {id:$id}) SET n.status=$st",
        params={"id": pid, "st": status},
    )


@pytest.fixture
def mining_sdk():
    tmpdir = tempfile.mkdtemp(prefix="tortoise_mining_test_")
    sdk = TortoiseSDK(os.path.join(tmpdir, "test.db"))
    yield sdk
    sdk.close()
    # #4096: reclaim this fixture's temp tree on teardown.
    shutil.rmtree(tmpdir, ignore_errors=True)


class TestQuarantineBatch:
    def test_quarantine_marks_batch_and_blocks_promotion(self, mining_sdk):
        sdk = mining_sdk
        p = sdk._create_point("decision", "claim", status="draft", batch_id="b1")
        res = quarantine_batch(sdk._get_proj(), "b1", reason="EP drift (W-3)")
        assert res == {"batch_id": "b1", "blocked": True,
                       "reason": "EP drift (W-3)", "status": "quarantined"}
        assert batch_status(sdk._get_proj(), "b1")["status"] == "quarantined"
        blocked = sdk._promote_point(p["id"])
        assert blocked["blocked"] is True
        assert blocked["reason"] == "batch_quarantined"
        assert blocked["batch_id"] == "b1"

    def test_list_quarantined_only_returns_quarantined(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p = sdk._create_point("decision", "a", status="draft", batch_id="qb1")
        ok = sdk._create_point("decision", "b", status="draft", batch_id="ok1")
        quarantine_batch(proj, "qb1", reason="drift")
        # #779 integration: supply an unchanged grounding snapshot.
        EpSafeCommit(proj, "ok1").run([ok["id"]],
                                      grounding_before=0.5,
                                      grounding_after=0.5)
        assert sdk._get_point(p["id"])["status"] == "draft"
        assert [b["batch_id"] for b in list_quarantined(proj)] == ["qb1"]

    def test_quarantine_is_idempotent_and_requires_reason(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        with pytest.raises(ValueError):
            quarantine_batch(proj, "b1", reason="")
        quarantine_batch(proj, "b1", reason="first")
        q = batch_status(proj, "b1")
        q1 = q["quarantinedAt"]
        quarantine_batch(proj, "b1", reason="second")
        q = batch_status(proj, "b1")
        assert q["reason"] == "second"
        assert q["quarantinedAt"] == q1  # original timestamp preserved

    def test_unknown_batch_has_no_state(self, mining_sdk):
        assert batch_status(mining_sdk._get_proj(), "nope") is None


class TestEpSafeCommit:
    def test_clean_draft_batch_commits(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "d1", status="draft", batch_id="c1")
        p2 = sdk._create_point("decision", "d2", status="draft", batch_id="c1")
        res = EpSafeCommit(proj, "c1", grounding_fn=lambda: 0.5).run(
            [p1["id"], p2["id"]], grounding_before=0.5, grounding_after=0.51)
        assert res["ok"] is True and res["committed"] is True
        assert res["quarantined"] is False
        assert res["checks"]["all_points_draft"] is True
        assert res["checks"]["no_auto_wire"] is True
        assert res["checks"]["grounding"]["status"] == "pass"
        assert batch_status(proj, "c1")["status"] == BATCH_STATUS_COMMITTED

    def test_live_point_in_batch_quarantines(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "x", status="draft", batch_id="q1")
        p2 = sdk._create_point("decision", "y", status="live", batch_id="q1")
        res = EpSafeCommit(proj, "q1").run([p1["id"], p2["id"]])
        assert res["ok"] is False and res["quarantined"] is True
        assert res["checks"]["non_draft_points"][0]["id"] == p2["id"]
        assert batch_status(proj, "q1")["status"] == BATCH_STATUS_QUARANTINED
        assert sdk._promote_point(p1["id"])["reason"] == "batch_quarantined"

    def test_missing_point_fails_closed(self, mining_sdk):
        sdk = mining_sdk
        p = sdk._create_point("decision", "a", status="draft", batch_id="m1")
        res = EpSafeCommit(sdk._get_proj(), "m1").run([p["id"], "no-such-point"])
        assert res["ok"] is False
        assert res["checks"]["non_draft_points"][0] == {
            "id": "no-such-point", "reason": "not_found"}

    def test_auto_wire_operator_node_live_quarantines(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        # draft-to-draft NAND with a LIVE operator node = event-path default
        # leak on main (projection coalesce -> 'live'); #780 fixes this.
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="w1")
        p2 = sdk._create_point("decision", "b", status="draft", batch_id="w1")
        op = sdk._create_operator("NAND", p1["id"], [p2["id"]])
        _set_status(sdk, p1["id"], "draft")
        _set_status(sdk, p2["id"], "draft")
        _set_status(sdk, op["id"], "live")  # event-path leak simulation
        res = EpSafeCommit(proj, "w1").run([p1["id"], p2["id"]])
        assert res["ok"] is False
        assert res["checks"]["auto_wired"][0]["reason"] == "operator_node_live"

    def test_auto_wire_live_endpoint_quarantines(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="w2")
        live = sdk._create_point("decision", "prior", status="live")
        op = sdk._create_operator("IMPL", p1["id"], [live["id"]])
        _set_status(sdk, p1["id"], "draft")
        _set_status(sdk, op["id"], "draft")
        res = EpSafeCommit(proj, "w2").run([p1["id"]])
        assert res["ok"] is False
        assert res["checks"]["auto_wired"][0]["reason"] == "endpoint_live"

    def test_draft_operator_draft_endpoints_is_clean(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="c2")
        p2 = sdk._create_point("decision", "b", status="draft", batch_id="c2")
        op = sdk._create_operator("NAND", p1["id"], [p2["id"]])
        _set_status(sdk, p1["id"], "draft")
        _set_status(sdk, p2["id"], "draft")
        _set_status(sdk, op["id"], "draft")
        # #779 landed: mean_grounding is live — supply an unchanged snapshot.
        res = EpSafeCommit(proj, "c2").run([p1["id"], p2["id"]],
                                           grounding_before=0.5,
                                           grounding_after=0.5)
        assert res["ok"] is True
        assert res["checks"]["no_auto_wire"] is True
        assert res["checks"]["grounding"]["status"] == "pass"

    def test_grounding_drift_over_2pct_quarantines(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="g1")
        p2 = sdk._create_point("decision", "b", status="draft", batch_id="g1")
        res = EpSafeCommit(proj, "g1", grounding_fn=lambda: 0.55).run(
            [p1["id"], p2["id"]], grounding_before=0.5, grounding_after=0.55)
        assert res["ok"] is False
        assert res["checks"]["grounding"]["status"] == "fail"
        assert res["checks"]["grounding"]["drift"] == pytest.approx(0.05)
        assert res["reason"].startswith("W-3 failed: grounding_drift")

    def test_grounding_gate_skip_branch_unit(self, mining_sdk):
        """#779 landed: the DEFAULT grounding_fn resolves mean_grounding, so
        the skip branch is reachable only via a directly-constructed
        EpSafeCommit with an explicitly-None fn (unit-level check)."""
        sdk = mining_sdk
        proj = sdk._get_proj()
        gate = EpSafeCommit(proj, "s1")
        gate._grounding_fn = None  # pre-#779 era seam, unit-level
        check = gate._grounding_check(None, None)
        assert check["status"] == "skipped"
        assert "#779" in check["note"]

    def test_grounding_gate_active_with_default_fn_requires_snapshot(self, mining_sdk):
        """#779 landed: the DEFAULT grounding_fn resolves mean_grounding —
        the gate is active and fails closed without a pre-snapshot."""
        sdk = mining_sdk
        proj = sdk._get_proj()
        p = sdk._create_point("decision", "a", status="draft", batch_id="s2")
        res = EpSafeCommit(proj, "s2").run([p["id"]])
        assert res["ok"] is False
        assert res["checks"]["grounding"]["status"] == "fail"
        assert "grounding_before" in res["checks"]["grounding"]["note"]
        # With an unchanged snapshot the batch commits.
        res2 = EpSafeCommit(proj, "s2").run([p["id"]],
                                            grounding_before=0.5,
                                            grounding_after=0.5)
        assert res2["ok"] is True

    def test_recovery_rerun_pass_unquarantines(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="r1")
        p2 = sdk._create_point("decision", "b", status="draft", batch_id="r1")
        # First run fails W-3 (grounding drift) -> quarantined
        bad = EpSafeCommit(proj, "r1", grounding_fn=lambda: 0.9).run(
            [p1["id"], p2["id"]], grounding_before=0.5, grounding_after=0.9)
        assert bad["quarantined"] is True
        assert sdk._promote_point(p1["id"])["reason"] == "batch_quarantined"
        # Fix the cause (drift resolved) + re-run -> un-quarantined
        good = EpSafeCommit(proj, "r1", grounding_fn=lambda: 0.51).run(
            [p1["id"], p2["id"]], grounding_before=0.5, grounding_after=0.51)
        assert good["ok"] is True and good["recovered"] is True
        assert batch_status(proj, "r1")["status"] == BATCH_STATUS_COMMITTED
        assert list_quarantined(proj) == []
        # Points remain draft until promotion; promotion now allowed
        assert sdk._get_point(p1["id"])["status"] == "draft"
        res = sdk._promote_point(p1["id"])
        assert res["promoted"] is True

    def test_batch_state_defaults_to_active(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        sdk._create_point("decision", "a", status="draft", batch_id="a1")
        p = sdk._create_point("decision", "b", status="draft", batch_id="a1")
        assert batch_status(proj, "a1") is None  # no state until W-3 runs
        assert sdk._promote_point(p["id"])["promoted"] is True  # unregistered batch is not blocked


if __name__ == "__main__":
    test_mine_sample_transcript(SAMPLE_TRANSCRIPT)
    test_mine_events_have_required_fields()
    test_mine_derives_decisions()
    test_mine_derives_friction()
    test_mine_sparse_transcript()
    test_mine_preserves_point_content()
    test_mine_derives_milestone()


class TestEpSafeCommitReviewFixes:
    """#944 code-review regression tests."""

    def test_null_status_operator_node_is_live_leak(self, mining_sdk):
        """The REAL pre-#780 leak shape: operator node with NO status property.
        W-3 must flag operator_node_live — a raw 'live' SET never occurs.

        #5089: the leak shape is now built EXPLICITLY (`REMOVE o.status`) rather
        than relying on `create_operator` to produce it. The default door used
        to leave the operator status-less; it now writes 'live' on the promoting
        posture so that live == replay (a status-less operator was excluded from
        the strict grounding selector while a rebuilt one satisfied it — the
        divergence #5089 closes). The GATE's duty is
        unchanged, and so is this test's purpose: a legacy status-less operator
        must still be caught. Only the way the legacy shape is constructed moved.
        """
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="w2")
        p2 = sdk._create_point("decision", "b", status="draft", batch_id="w2")
        op = sdk._create_operator("NAND", p1["id"], [p2["id"]])
        _set_status(sdk, p1["id"], "draft")
        _set_status(sdk, p2["id"], "draft")
        # #5089: build the legacy leak shape explicitly — the door no longer
        # writes it, but the W-3 gate must still refuse it.
        proj.g.query("MATCH (o:Point {id:$id}) REMOVE o.status",
                     params={"id": op["id"]})
        assert sdk._get_point(op["id"]).get("status") is None
        res = EpSafeCommit(proj, "w2").run([p1["id"], p2["id"]])
        assert res["ok"] is False
        assert res["checks"]["auto_wired"][0]["reason"] == "operator_node_live"

    def test_empty_batch_fails_closed(self, mining_sdk):
        """An all-fail extraction produces zero Points — the gate must
        quarantine, not vacuously commit (plan J-1)."""
        sdk = mining_sdk
        proj = sdk._get_proj()
        res = EpSafeCommit(proj, "empty-batch").run([])
        assert res["ok"] is False
        assert res["quarantined"] is True
        assert "empty_batch" in res["reason"]

    def test_committed_at_written_and_quarantined_at_cleared_on_recovery(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        from tortoise.mining import batch_status, quarantine_batch
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="rec1")
        quarantine_batch(proj, "rec1", reason="EP drift (W-3)")
        q = batch_status(proj, "rec1")
        assert q["status"] == "quarantined"
        assert q["quarantinedAt"] is not None
        res = EpSafeCommit(proj, "rec1").run([p1["id"]],
                                           grounding_before=0.5,
                                           grounding_after=0.5)
        assert res["ok"] is True and res["recovered"] is True
        committed = batch_status(proj, "rec1")
        assert committed["status"] == "committed"
        assert committed["committedAt"] is not None, (
            "committedAt must be written on commit (review #944)"
        )
        assert committed["quarantinedAt"] is None, (
            "quarantinedAt is episode state — must clear on recovery"
        )

    def test_grounding_error_fails_closed(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="g1")

        def boom():
            raise RuntimeError("graph query failed")

        res = EpSafeCommit(proj, "g1", grounding_fn=boom).run(
            [p1["id"]], grounding_before=0.5)
        assert res["ok"] is False
        assert res["checks"]["grounding"]["status"] == "fail"

    def test_grounding_before_required_when_fn_available(self, mining_sdk):
        sdk = mining_sdk
        proj = sdk._get_proj()
        p1 = sdk._create_point("decision", "a", status="draft", batch_id="g2")

        def identity():
            return 0.5

        res = EpSafeCommit(proj, "g2", grounding_fn=identity).run([p1["id"]])
        assert res["ok"] is False
        assert res["checks"]["grounding"]["status"] == "fail"


class TestW3PipelineWiring:
    """#990 — EpSafeCommit enforcement in the extraction pipeline."""

    def test_mine_stamps_batch_id_and_commits(self, mining_sdk):
        """mine_conversation stamps batch_id on extraction Points and runs
        the W-3 gate — a clean batch is committed (additive result keys)."""
        import tortoise.mining as mining
        sdk = mining_sdk
        proj = sdk._get_proj()
        from tortoise.log import EventLog  # noqa: I001
        import tempfile, os  # noqa: E401
        log = EventLog(os.path.join(tempfile.mkdtemp(), "e.jsonl"))
        from tortoise.api import EventAPI
        api = EventAPI(log, initiated_by="extractor", agent_id="t",
                       projection=proj)
        result = mining.mine_conversation(
            "Alice: We decided to move the FalkorDB default port to 16379.\n"
            "Bob: I disagree because changing port 16379 breaks the redis config.\n"
            "Alice: But tortoise#123 tracks the migration work.\n",
            "session_s990a", api)
        assert result["batch_id"], "batch_id must be returned"
        assert result["points"] > 0, "fixture transcript must produce points"
        assert result["batch_status"] == "committed", result
        rows = proj.g.query(
            "MATCH (n:Point) WHERE n.batch_id = $bid RETURN count(n)",
            params={"bid": result["batch_id"]},
        ).result_set
        assert rows[0][0] == result["points"], (
            "every extraction Point must carry the batch_id"
        )

    def test_mine_without_projection_not_gated(self, mining_sdk):
        """Standalone log mode (no projection) skips the gate and says so."""
        import tortoise.mining as mining  # noqa: I001
        from tortoise.log import EventLog
        import tempfile, os  # noqa: E401
        log = EventLog(os.path.join(tempfile.mkdtemp(), "e.jsonl"))
        from tortoise.api import EventAPI
        api = EventAPI(log, initiated_by="extractor", agent_id="t")  # no projection
        result = mining.mine_conversation(
            "We decided to fix tortoise#123 today.", "session_s990b", api)
        assert result["batch_status"] == "not_gated"
        assert "projection" in result["batch_reason"]

    def test_batch_state_survives_rebuild(self, mining_sdk, tmp_path):
        """#990 durability: a quarantined batch stays quarantined after
        wipe+rebuild_all — BOTH the :Batch marker AND the Point.batch_id
        enforcement links (the mining path writes batch_id as a raw graph
        write, not through the event stream — #1025 review P1)."""
        import tortoise.mining as mining  # noqa: I001
        from tortoise.log import EventLog
        from tortoise.api import EventAPI
        import os  # noqa: F401
        sdk = mining_sdk
        proj = sdk._get_proj()
        log = EventLog(str(tmp_path / "events.jsonl"))
        api = EventAPI(log, initiated_by="extractor", agent_id="t",
                       projection=proj)
        result = mining.mine_conversation(
            "Alice: We decided to move the FalkorDB default port to 16379.\n"
            "Bob: I disagree because changing port 16379 breaks the redis config.\n"
            "Alice: But tortoise#123 tracks the migration work.\n",
            "session_s990dur", api)
        assert result["points"] > 0
        batch_id = result["batch_id"]
        mining.quarantine_batch(proj, batch_id, reason="EP drift (W-3)")
        assert mining.batch_status(proj, batch_id)["status"] == "quarantined"

        # Rebuild from the REAL mining event log (points came from PointAdded
        # events that do NOT carry batch_id — only the snapshot restores it).
        rebuilt = proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert rebuilt["events"] >= 1
        bs = mining.batch_status(proj, batch_id)
        assert bs is not None and bs["status"] == "quarantined", (
            "quarantine marker must survive rebuild_all"
        )
        # The ENFORCEMENT link must survive too: promote_point on a mined
        # point of the quarantined batch is still blocked.
        rows = proj.g.query(
            "MATCH (n:Point) WHERE n.batch_id = $bid RETURN n.id LIMIT 1",
            params={"bid": batch_id},
        ).result_set
        assert rows, "Point.batch_id must be restored after rebuild"
        blocked = sdk._promote_point(rows[0][0])
        assert blocked["blocked"] is True
        assert blocked["reason"] == "batch_quarantined", blocked


# ── #7951: the journal ordering contract on the mining lane ─────────────────
#
# The sizing measurement on #7951 flagged `mining.py:883` as a `proj.apply`
# "door" by the `.apply(` scan. On inspection it is NOT an unjournaled door:
# `ConversationMiner._emit_event` appends the EventRecorded envelope to the
# JSONL log FIRST and only then folds it — it already obeys THE JOURNAL
# ORDERING CONTRACT (module top of `tortoise/sdk.py`). This pins that, so a
# future edit cannot quietly invert it, and proves the write reaches the
# journal and survives replay.

class TestMiningJournalOrdering:
    def test_emit_event_journals_before_fold_and_survives_replay(
            self, mining_sdk, tmp_path, monkeypatch):
        import tortoise.mining as mining
        from tortoise.api import EventAPI

        sdk = mining_sdk
        proj = sdk._get_proj()
        log = EventLog(str(tmp_path / "events.jsonl"))
        api = EventAPI(log, initiated_by="extractor", agent_id="t",
                       projection=proj)

        real_apply = type(proj).apply

        def _assert_order(self, event, *a, **kw):
            # the append has ALREADY happened when the fold runs.
            assert [e for e in EventLog(str(tmp_path / "events.jsonl")).read_all()
                    if e.get("type") == "EventRecorded"], (
                "mining folded before appending — contract violated (#7951)")
            return real_apply(self, event, *a, **kw)

        ev = mining.ConversationMiner._make_event(
            event_id="meeting-7951", event_kind="meeting",
            subject="alice", object="session-7951", source="corpus://7951")
        monkeypatch.setattr(type(proj), "apply", _assert_order)
        mining.ConversationMiner._emit_event(api, ev)
        monkeypatch.setattr(type(proj), "apply", real_apply)

        journal = EventLog(str(tmp_path / "events.jsonl")).read_all()
        assert [e for e in journal if e.get("type") == "EventRecorded"], journal
        assert proj.g.query(
            "MATCH (e:Event {eventId:'meeting-7951'}) RETURN count(e)"
        ).result_set[0][0] == 1
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert proj.g.query(
            "MATCH (e:Event {eventId:'meeting-7951'}) RETURN count(e)"
        ).result_set[0][0] == 1, "mining Event did not survive replay (#7951)"


def test_temporal_sweep_isolates_a_refused_candidate(tmp_path, monkeypatch):
    """One refused temporal candidate must not abort the rest of the sweep."""
    import tortoise.probabilistic_supersession as ps
    from tortoise.mining import _evaluate_temporal_candidates

    sdk = TortoiseSDK(db_path=str(tmp_path / "sweep.db"), namespace="test_sweep")
    try:
        g = sdk._get_proj().g
        dead_target = sdk.create_entity("point", "Already replaced")["node"]["id"]
        approved_new = sdk.create_entity("point", "Approved replacement")["node"]["id"]
        ps.approve_and_lock_in_supersession(
            sdk, dead_target, new_id=approved_new, actor_id="u1"
        )
        live_target = sdk.create_entity("point", "Still live")["node"]["id"]
        dead_cand = sdk.create_entity("point", "Challenger of dead target")["node"]["id"]
        live_cand = sdk.create_entity("point", "Challenger of live target")["node"]["id"]
        for cand, target in ((dead_cand, dead_target), (live_cand, live_target)):
            g.query(
                "MATCH (n:Point) WHERE n.id = $c SET n.batch_id = 'sweep-batch', "
                "n.temporal_candidate = true, n.temporal_target_id = $t",
                params={"c": cand, "t": target},
            )
        attempted = []
        real_eval = ps.evaluate_and_record_supersession

        def _spy(*args, **kwargs):
            attempted.append((args[1], args[2]))
            return real_eval(*args, **kwargs)

        monkeypatch.setattr(ps, "evaluate_and_record_supersession", _spy)

        _evaluate_temporal_candidates(g, sdk, "sweep-batch")

        assert (dead_target, dead_cand) in attempted
        assert (live_target, live_cand) in attempted, (
            "the candidate after a refused one was never evaluated"
        )
    finally:
        sdk.close()
