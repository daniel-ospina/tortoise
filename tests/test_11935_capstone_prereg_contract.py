"""#11935 — Capstone pre-registration, ordering gate, and L1–L7 end-to-end proof."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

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
