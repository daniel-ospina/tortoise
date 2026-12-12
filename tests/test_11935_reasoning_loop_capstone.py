"""#11935 — Live throwaway-graph L1–L7 reasoning-loop capstone proof."""
from __future__ import annotations

import json
from pathlib import Path

import tools.capstone_reasoning_loop as cap

ROOT = Path(__file__).resolve().parents[1]
PREREG_JSON = ROOT / "docs" / "evidence" / "11935-capstone" / "preregistration.json"


def test_capstone_runner_proves_l1_through_l7_on_throwaway_graph(tmp_path):
    """End-to-end hermetic execution of L1–L7 on a fresh throwaway graph +
    JSONL journal (zero external network keys)."""
    result = cap.run_capstone(work_dir=tmp_path)
    by_id = {row["criterion"]: row for row in result["rows"]}
    assert tuple(by_id) == cap.REQUIRED_CRITERIA
    for cid in cap.REQUIRED_CRITERIA:
        assert by_id[cid]["verdict"] == "GREEN", f"{cid} not GREEN: {by_id[cid]}"
        assert by_id[cid]["numerator"] == by_id[cid]["denominator"], by_id[cid]

    # Round-trip through rendered verdict log + offline --require-green checker
    log_path = tmp_path / "capstone-test.log"
    log_path.write_text(
        cap.render_verdict_log(
            rows=result["rows"],
            prereg_sha="a" * 40,
            run_sha="b" * 40,
            prereg_doc_sha=json.loads(PREREG_JSON.read_text())["document_sha256"],
            header=result["header"],
        ),
        encoding="utf-8",
    )
    assert cap.check_verdict_log(log_path, require_green=True) == []
