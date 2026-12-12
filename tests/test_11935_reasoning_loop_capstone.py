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


def test_l2_row_reds_when_the_comparator_set_grows_past_the_frozen_bar(monkeypatch):
    """A comparator addition REDS L2 instead of silently re-baselining its bar.

    ⛔ Review finding 2. ``run_l2`` derives its denominator from the product code
    it measures (``len(COMPARATORS) * …``), and ``COMPARATORS`` is a mutable
    mapping — so one added spelling made the row ``594/594`` GREEN while
    ``PRE-REGISTRATION.md`` (``:24``) and ``preregistration.json`` still
    published 576. An edited bar with nothing red.

    The added comparator maps to a REAL operator, so every new cell still passes
    ``compare()`` and the pre-fix row is a clean GREEN: the only thing that can
    red this row is the frozen-bar guard.
    """
    from tortoise import goal_judgement

    monkeypatch.setitem(goal_judgement.COMPARATORS, "\u2248", "<=")
    row = cap.run_l2()
    assert row["verdict"] == "RED", row
    # 11 comparators x 9 relations x 3 states x 2 dwell = 594 live cells, plus
    # the 36 abstract `_Inputs` cells the frozen 576 already counts.
    assert row["denominator"] == 630, row
    assert "pre-registration froze 576" in (row["blocked_by"] or ""), row
    # The guard is the ONLY red: every new cell still answered.
    assert row["details"]["unhandled"] == 0, row["details"]
