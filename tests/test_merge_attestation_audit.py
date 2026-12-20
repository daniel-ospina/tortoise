"""Contract tests for the post-merge attestation AUDIT (#11983).

The defect the audit exists for: a merge lands at a head no review evidence covered (#11904,
#12048, #12106, #15666 ...), and afterwards a reader cannot tell from the PR whether the merge
was attested at the head that merged. The audit (`.github/workflows/merge-attestation-audit.yml`
driving `.github/scripts/merge-attestation-audit.js`) answers one question — did a COMPLETED
`ai-review-gate` success cover the merged head at or before `merged_at`? — and when the answer is
no, records the disposition ON THE PR: which head the newest `review recorded:` marker bound and
which head merged.

These tests drive the module's CLI dry-run modes with mocked inputs (no network, no DB, no
falkordb) plus one structural read of the workflow for the two load-bearing API facts (the
`filter=all` read, and that the workflow calls the shared module rather than an inline copy).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / ".github" / "scripts" / "merge-attestation-audit.js"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-attestation-audit.yml"
node = shutil.which("node")

MERGED_AT = "2026-11-12T00:00:00Z"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
MERGE_SHA = "c" * 40


@pytest.fixture(scope="module", autouse=True)
def _node_available() -> None:
    if node is None:
        pytest.skip("node not on PATH — cannot dry-run the audit script")


def cli(*args: str) -> dict:
    proc = subprocess.run([node, str(SCRIPT), *args], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"audit script failed: {proc.stderr}"
    return json.loads(proc.stdout)


def run(
    *,
    check_id: int,
    status: str = "completed",
    conclusion: str | None = "success",
    started_at: str | None = None,
    completed_at: str | None = None,
) -> dict:
    return {
        "id": check_id,
        "name": "ai-review-gate",
        "status": status,
        "conclusion": conclusion,
        "started_at": started_at,
        "completed_at": completed_at,
    }


# --- the merged PR a pushed commit carries -----------------------------------------------


def test_pr_resolution_reads_the_squash_and_merge_subjects_only():
    assert cli("resolve-pr", "fix(ci): a subject (#17003)")["pr_number"] == 17003
    assert cli("resolve-pr", "Merge pull request #1467 from daniel-ospina/fix/x")["pr_number"] == 1467
    for msg in (
        "Merge branch 'main' into feat/x",
        "feat: a thing without a number",
        "",
    ):
        assert cli("resolve-pr", msg)["pr_number"] is None, msg


# --- the one question: was a completed gate success live at the merge? --------------------


def test_attested_only_when_the_live_attempt_was_a_completed_success_by_the_merge():
    # A success that completed BEFORE the merge, and is the newest attempt -> attested.
    attested = cli(
        "decide",
        MERGED_AT,
        json.dumps([run(check_id=11, started_at="2026-11-11T23:50:00Z", completed_at="2026-11-11T23:58:00Z")]),
    )
    assert attested["attested"] is True
    assert attested["state"] == "attested"

    # The #12106 shape: the gate was QUEUED at merge time and only went green after it.
    late = cli(
        "decide",
        MERGED_AT,
        json.dumps([run(check_id=12, started_at="2026-11-12T00:03:00Z", completed_at="2026-11-12T00:05:00Z")]),
    )
    assert late["attested"] is False
    assert late["state"] == "not-started-by-merge"

    # The #13926 shape: the gate had already concluded FAILURE before the merge.
    red = cli(
        "decide",
        MERGED_AT,
        json.dumps([
            run(check_id=13, conclusion="failure",
                started_at="2026-11-11T23:40:00Z", completed_at="2026-11-11T23:41:00Z")
        ]),
    )
    assert red["attested"] is False
    assert red["state"] == "completed-failure"

    # A run that STARTED before the merge and only completed AFTER it reads back (post-merge) as
    # `completed/success` — but it was in flight when the merge landed, so it is NOT attested.
    spanning = cli(
        "decide",
        MERGED_AT,
        json.dumps([
            run(check_id=14, started_at="2026-11-11T23:58:00Z", completed_at="2026-11-12T00:05:00Z")
        ]),
    )
    assert spanning["attested"] is False
    assert spanning["state"] == "not-completed-by-merge"

    # No attempt at all on the merged head.
    absent = cli("decide", MERGED_AT, json.dumps([]))
    assert absent["attested"] is False
    assert absent["state"] == "absent"


def test_a_newer_attempt_live_at_the_merge_supersedes_an_earlier_success():
    # An earlier success followed by a re-run that had not completed at the merge: the check's
    # live state at the merge instant was NOT a completed success (newest attempt by id wins;
    # a re-run adds an attempt and a status rollup would hide it).
    runs = [
        run(check_id=20, started_at="2026-11-11T23:00:00Z", completed_at="2026-11-11T23:10:00Z"),
        run(check_id=21, status="in_progress", conclusion=None, started_at="2026-11-11T23:55:00Z"),
    ]
    d = cli("decide", MERGED_AT, json.dumps(runs))
    assert d["attested"] is False
    assert d["state"] == "not-completed-by-merge"

    # A queued attempt with no timestamps at all cannot be placed in time — and the safe
    # direction is to withhold "attested" EVEN WHEN the live attempt was a completed success.
    withheld_runs = [
        run(check_id=25, started_at="2026-11-11T23:00:00Z", completed_at="2026-11-11T23:10:00Z"),
        run(check_id=26, status="queued", conclusion=None),
    ]
    d_withheld = cli("decide", MERGED_AT, json.dumps(withheld_runs))
    assert d_withheld["attested"] is False
    assert d_withheld["unplaceable_newer"] is True
    assert d_withheld["state"] == "success-withheld-unplaceable-newer"
    withheld_body = cli(
        "body",
        json.dumps({
            "merged_sha": MERGE_SHA,
            "merged_at": MERGED_AT,
            "head_sha": HEAD,
            "decision": d_withheld,
            "marker_head": None,
            "markers": 0,
        }),
    )["body"]
    assert "withheld as NOT attested" in withheld_body
    assert "not a green verdict" not in withheld_body

    # A queued attempt with no timestamps at all cannot be placed in time — and the safe
    # direction is to withhold "attested".
    runs.append(run(check_id=22, status="queued", conclusion=None))
    d2 = cli("decide", MERGED_AT, json.dumps(runs))
    assert d2["attested"] is False
    assert d2["unplaceable_newer"] is True

    # An attempt that went green only AFTER the merge does not make an earlier success stale
    # for the merge instant (the gate state the merge saw was still the completed success).
    post = [
        run(check_id=30, started_at="2026-11-11T23:00:00Z", completed_at="2026-11-11T23:10:00Z"),
        run(check_id=31, started_at="2026-11-12T00:05:00Z", completed_at="2026-11-12T00:07:00Z"),
    ]
    d3 = cli("decide", MERGED_AT, json.dumps(post))
    assert d3["attested"] is True


# --- the disclosure comment ----------------------------------------------------------------


def test_marker_scan_names_the_newest_bound_head_and_none_when_absent():
    older_head = "d" * 40
    body = "review recorded: reviews/1.json verdict=clean @ " + OTHER_HEAD + " (daniel-ospina/tortoise) sig=aa"
    comments = [
        # Passed in NON-chronological order on purpose: the scan must order by created_at, not
        # by the input order, and the newest marker (not the first one read) must win.
        {"created_at": "2026-11-03T00:00:00Z", "body": "review recorded: reviews/1.json verdict=clean @ " + older_head + " (daniel-ospina/tortoise) sig=cc"},
        {"created_at": "2026-11-02T00:00:00Z", "body": body},
        {"created_at": "2026-11-04T00:00:00Z", "body": "unrelated comment"},
    ]
    got = cli("marker", "", json.dumps(comments))
    assert got["marker_head"] == older_head
    assert got["markers"] == 2

    # The body channel is still read when there are no comment markers.
    got_body = cli("marker", body, json.dumps([]))
    assert got_body["marker_head"] == OTHER_HEAD

    # No marker anywhere -> null, never a guessed head.
    got_none = cli("marker", "no markers here", json.dumps(comments[2:]))
    assert got_none["marker_head"] is None
    assert got_none["markers"] == 0


def test_comment_body_records_the_merged_head_the_gate_state_and_the_marker_head():
    decision = cli(
        "decide",
        MERGED_AT,
        json.dumps([run(check_id=41, status="queued", conclusion=None)]),
    )
    out = cli(
        "body",
        json.dumps({
            "merged_sha": MERGE_SHA,
            "merged_at": MERGED_AT,
            "head_sha": HEAD,
            "decision": decision,
            "marker_head": OTHER_HEAD,
            "markers": 2,
        }),
    )
    body = out["body"]
    # The idempotency key is the merged head, so a re-run (or a second payload of the same
    # merge) cannot post a second copy.
    assert out["marker"] == f"<!-- merge-attestation-gap:{HEAD} -->"
    assert body.startswith(out["marker"])
    assert HEAD in body and MERGE_SHA in body and MERGED_AT in body
    assert OTHER_HEAD in body
    assert decision["state"] in body
    assert "no completed `ai-review-gate` success" in body
    # The comment says it does not block or reverse the merge — it is a record, not a gate.
    assert "blocks or reverses the merge" in body

    # No marker on the PR at all: state that plainly rather than leaving a blank cell.
    none_out = cli(
        "body",
        json.dumps({
            "merged_sha": MERGE_SHA,
            "merged_at": MERGED_AT,
            "head_sha": HEAD,
            "decision": decision,
            "marker_head": None,
            "markers": 0,
        }),
    )
    assert "none found in the PR body or its comments" in none_out["body"]


# --- the workflow reads what the decision needs --------------------------------------------


def test_workflow_reads_every_gate_attempt_and_calls_the_shared_module():
    doc = yaml.safe_load(WORKFLOW.read_text())
    triggers = doc.get("on", doc.get(True))
    assert set(triggers) >= {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    script = doc["jobs"]["audit"]["steps"][-1]["with"]["script"]
    # `filter: 'all'` is load-bearing: the default `latest` hides the re-run attempts the
    # decision turns on, and a status rollup of a green commit can carry old reds.
    assert "filter: 'all'" in script or 'filter: "all"' in script
    assert "merge-attestation-audit.js" in script
    # One comment per merged head, keyed on the head sha.
    assert "commentMarker" in script and "already" in script
