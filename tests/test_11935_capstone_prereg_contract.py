"""#11935 — Capstone pre-registration, ordering gate, and L1–L7 end-to-end proof."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import tools.capstone_reasoning_loop as cap

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_DIR = ROOT / "docs" / "evidence" / "11935-capstone"
PREREG_MD = BUNDLE_DIR / "PRE-REGISTRATION.md"
PREREG_JSON = BUNDLE_DIR / "preregistration.json"
EXPECTED_CRITERIA = ("L1", "L2", "L3", "L4", "L5", "L6", "L7")


def test_preregistration_bundle_exists_is_complete_and_hash_pinned():
    assert PREREG_MD.is_file(), f"missing {PREREG_MD}"
    assert PREREG_JSON.is_file(), f"missing {PREREG_JSON}"
    raw_md = PREREG_MD.read_bytes()
    actual_sha = hashlib.sha256(raw_md).hexdigest()
    doc = json.loads(PREREG_JSON.read_text(encoding="utf-8"))

    assert doc["schema"] == "capstone-preregistration-v1"
    assert doc["issue"] == 11935
    assert doc["epic"] == 11934
    assert tuple(doc["required_criteria"]) == EXPECTED_CRITERIA
    assert doc["document"] == "docs/evidence/11935-capstone/PRE-REGISTRATION.md"
    assert doc["document_sha256"] == actual_sha

    rows = {r["id"]: r for r in doc["criteria"]}
    assert tuple(rows) == EXPECTED_CRITERIA
    for cid in EXPECTED_CRITERIA:
        row = rows[cid]
        for key in ("metric", "denominator", "comparator", "threshold"):
            assert row.get(key) is not None, f"{cid} missing {key}"
            assert "TBD" not in str(row[key]).upper(), f"{cid}.{key} has placeholder"


def test_required_criteria_declares_l1_through_l7():
    assert cap.REQUIRED_CRITERIA == ("L1", "L2", "L3", "L4", "L5", "L6", "L7")
    findings = cap.check_preregistration(PREREG_JSON, repo_root=ROOT)
    assert findings == [], findings


def test_preregistration_hash_mismatch_is_refused(tmp_path):
    md = tmp_path / "PRE-REGISTRATION.md"
    md.write_text("# tampered\n", encoding="utf-8")
    pj = tmp_path / "preregistration.json"
    doc = json.loads(PREREG_JSON.read_text(encoding="utf-8"))
    doc["document"] = "PRE-REGISTRATION.md"
    doc["document_sha256"] = "0" * 64
    pj.write_text(json.dumps(doc), encoding="utf-8")
    findings = cap.check_preregistration(pj, repo_root=tmp_path)
    assert any("document_sha256" in f for f in findings), findings


def _frozen_rows() -> list[dict]:
    """Seven all-GREEN rows carrying the bars the FROZEN bundle declares.

    Built from ``preregistration.json`` rather than literals ON PURPOSE: a
    hand-written fixture would silently disagree with the bar the gate now
    compares against (review finding 2 — the old fixture scored everything on
    ``denominator: 1`` and called that clean).
    """
    bundle = json.loads(PREREG_JSON.read_text(encoding="utf-8"))
    rows = []
    for bar in bundle["criteria"]:
        rows.append({
            "criterion": bar["id"],
            "verdict": "GREEN",
            "evidence_kind": "measurement",
            "numerator": bar["denominator"],
            "denominator": bar["denominator"],
            "metric": bar["metric"],
            "threshold": bar["threshold"],
            "comparator": bar["comparator"],
            "blocked_by": None,
            "details": {"ok": True},
        })
    return rows


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args], cwd=cwd, text=True, stderr=subprocess.STDOUT
    ).strip()


def test_ordering_gate_refuses_same_commit_and_predating_log_and_accepts_postdated(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")

    # 0. Predating log (committed BEFORE prereg) -> UNPREREGISTERED
    early_log = repo / "early.log"
    early_log.write_text("predating\n", encoding="utf-8")
    _git(repo, "add", "early.log")
    _git(repo, "commit", "-m", "log before prereg")

    # 1. Same commit (squash collapse) -> UNPREREGISTERED
    prereg = repo / "PRE-REGISTRATION.md"
    same_log = repo / "same.log"
    prereg.write_text("# prereg\n", encoding="utf-8")
    same_log.write_text("log\n", encoding="utf-8")
    _git(repo, "add", "PRE-REGISTRATION.md", "same.log")
    _git(repo, "commit", "-m", "both together")

    res_early = cap.check_preregistration_ordering(
        prereg, early_log, repo_root=repo, base_ref="main"
    )
    assert res_early["status"] == "UNPREREGISTERED", res_early

    res_same = cap.check_preregistration_ordering(
        prereg, same_log, repo_root=repo, base_ref="main"
    )
    assert res_same["status"] == "UNPREREGISTERED", res_same

    # 2. Strictly post-dated log -> ORDERED
    later_log = repo / "later.log"
    later_log.write_text("scored\n", encoding="utf-8")
    _git(repo, "add", "later.log")
    _git(repo, "commit", "-m", "scored run after prereg")
    res_ok = cap.check_preregistration_ordering(
        prereg, later_log, repo_root=repo, base_ref="main"
    )
    assert res_ok["status"] == "ORDERED", res_ok


def test_ordering_gate_reports_unprovable_on_shallow_clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "test@example.com")
    _git(origin, "config", "user.name", "Test")
    (origin / "PRE-REGISTRATION.md").write_text("# prereg\n", encoding="utf-8")
    _git(origin, "add", "PRE-REGISTRATION.md")
    _git(origin, "commit", "-m", "prereg")
    (origin / "later.log").write_text("scored\n", encoding="utf-8")
    _git(origin, "add", "later.log")
    _git(origin, "commit", "-m", "scored")

    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth=1", f"file://{origin}", str(shallow))
    res = cap.check_preregistration_ordering(
        shallow / "PRE-REGISTRATION.md",
        shallow / "later.log",
        repo_root=shallow,
        base_ref="HEAD",
    )
    assert res["status"] == "UNPROVABLE", res


def test_verdict_checker_refuses_missing_or_red_row(tmp_path):
    rows = _frozen_rows()
    log_ok = tmp_path / "ok.log"
    log_ok.write_text(
        cap.render_verdict_log(
            rows=rows, prereg_sha="a" * 40, run_sha="b" * 40,
            prereg_doc_sha="c" * 64,
        ),
        encoding="utf-8",
    )
    assert cap.check_verdict_log(log_ok, require_green=True) == []

    # Flip L6 to RED without blocker -> fails both blocker rule and --require-green
    rows_bad = [dict(r) for r in rows]
    rows_bad[5]["verdict"] = "RED"
    rows_bad[5]["blocked_by"] = None
    log_bad = tmp_path / "bad.log"
    log_bad.write_text(
        cap.render_verdict_log(
            rows=rows_bad, prereg_sha="a" * 40, run_sha="b" * 40,
            prereg_doc_sha="c" * 64,
        ),
        encoding="utf-8",
    )
    findings = cap.check_verdict_log(log_bad, require_green=True)
    assert any("L6:" in f and "blocked_by" in f for f in findings), findings


def test_require_green_is_discriminated_from_the_blocker_arm(tmp_path):
    """The CLOSING RULE has an assertion that only IT can satisfy.

    ⛔ Review finding 1. The previous fixture flipped L6 to RED *without* a
    blocker, so two independent arms each emitted a string containing ``"L6"``
    — the blocker arm and ``--require-green`` — and ``any("L6" in f …)`` was
    satisfied by either one working alone. Deleting ``if require_green:`` (or
    the blocker arm) left the suite GREEN, so the rule that decides whether
    ``#11934`` closes could be reverted to a no-op undetected.

    Here the row DOES name its blocker, so the blocker arm is silent and only
    ``--require-green`` can red it. The pair of assertions is the
    discrimination: the same log is clean at the row level and refused as a
    closing.
    """
    rows = _frozen_rows()
    rows[5] = dict(rows[5], verdict="RED", blocked_by="L6 fixture: a named cause")
    log = tmp_path / "named-blocker.log"
    log.write_text(
        cap.render_verdict_log(
            rows=rows, prereg_sha="a" * 40, run_sha="b" * 40,
            prereg_doc_sha="c" * 64,
        ),
        encoding="utf-8",
    )
    assert cap.check_verdict_log(log, require_green=False) == []
    findings = cap.check_verdict_log(log, require_green=True)
    assert any("--require-green" in f for f in findings), findings


def test_a_row_scored_off_the_frozen_bar_is_refused(tmp_path):
    """A GREEN row may not re-baseline the bar it is scored against (finding 2).

    The old fixture built every row on ``denominator: 1`` — including L2, whose
    frozen denominator is 576 — and asserted the table was clean, which is the
    hole itself: ``7/7`` on denominators the pre-registration never declared.
    Three legs, each a different way the bar can move: the denominator, the
    comparator, and the threshold.
    """
    def _check(rows, name):
        log = tmp_path / name
        log.write_text(
            cap.render_verdict_log(
                rows=rows, prereg_sha="a" * 40, run_sha="b" * 40,
                prereg_doc_sha="c" * 64,
            ),
            encoding="utf-8",
        )
        return cap.check_verdict_log(log, require_green=True)

    rows = _frozen_rows()
    tampered = [dict(r) for r in rows]
    tampered[1]["denominator"] = 1
    tampered[1]["numerator"] = 1
    findings = _check(tampered, "denominator.log")
    assert any("L2" in f and "denominator" in f and "576" in f
               for f in findings), findings

    tampered = [dict(r) for r in rows]
    tampered[2]["comparator"] = ">="
    findings = _check(tampered, "comparator.log")
    assert any("L3" in f and "comparator" in f for f in findings), findings

    tampered = [dict(r) for r in rows]
    tampered[2]["threshold"] = 6
    findings = _check(tampered, "threshold.log")
    assert any("L3" in f and "threshold" in f for f in findings), findings

    # The untouched frozen bars are clean — the legs above red for the tampering,
    # not because the fixture is wrong.
    assert _check(rows, "clean.log") == []


def test_an_unreadable_bundle_refuses_the_closing_gate(tmp_path):
    """Fail-closed: a gate that cannot read the bar is not a passing gate."""
    rows = _frozen_rows()
    log = tmp_path / "log.log"
    log.write_text(
        cap.render_verdict_log(
            rows=rows, prereg_sha="a" * 40, run_sha="b" * 40,
            prereg_doc_sha="c" * 64,
        ),
        encoding="utf-8",
    )
    findings = cap.check_verdict_log(
        log, require_green=True, prereg_json=tmp_path / "absent.json")
    assert any("unreadable" in f for f in findings), findings


def test_a_blocked_row_publishes_the_pre_registered_denominator():
    """L3's BLOCKED row says 5, the bar the bundle declares — not the table's 6.

    Review finding 4: ``run_l3`` returns ``total=5`` and the bundle freezes 5,
    but the runner table said 6, so a raised exception published ``0/6`` for a
    criterion whose declared denominator is 5 — in the one path where the reader
    has nothing else to go on.
    """
    bundle = json.loads(PREREG_JSON.read_text(encoding="utf-8"))
    declared = {row["id"]: row["denominator"] for row in bundle["criteria"]}
    for cid in EXPECTED_CRITERIA:
        assert cap._declared_total(cid, -1) == declared[cid], cid
    # A drifted literal still resolves to the frozen bar.
    assert cap._declared_total("L3", 6) == 5
