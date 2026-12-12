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
    rows = [
        {
            "criterion": cid,
            "verdict": "GREEN",
            "evidence_kind": "measurement",
            "numerator": 1,
            "denominator": 1,
            "metric": "m",
            "threshold": 1,
            "blocked_by": None,
            "details": {"ok": True},
        }
        for cid in cap.REQUIRED_CRITERIA
    ]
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
    log_bad = tmp_path / "bad.log"
    log_bad.write_text(
        cap.render_verdict_log(
            rows=rows_bad, prereg_sha="a" * 40, run_sha="b" * 40,
            prereg_doc_sha="c" * 64,
        ),
        encoding="utf-8",
    )
    findings = cap.check_verdict_log(log_bad, require_green=True)
    assert any("L6" in f for f in findings), findings
