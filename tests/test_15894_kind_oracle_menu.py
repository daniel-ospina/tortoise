"""#15894 — the kind oracle's menu is the WHOLE declared kind vocabulary.

The oracle asks one question of the model: *given this gold sentence, which kind
is it?* (#14936's decisive experiment). That question is only answerable if the
candidate menu actually CONTAINS the gold kind, and it did not: the menu was
built from ``pack_kinds`` + ``points`` only, so every ``core:objects`` /
``core:events`` / ``core:subjects`` kind was absent — and a menu that omits the
answer marks the model wrong for a decision it was never offered. The measured
shape of that defect is arithmetic, not opinion: 41 of 128 rated ladder rows
were unmatchable before the fix, at any model accuracy.

So this pins BROADER BEHAVIOUR than "the menu got bigger":

* every kind section the master list publishes reaches the menu;
* the ``--drop-duplicates`` equivalence (``dev:issue`` ≡ ``pm:issue``) still
  holds, so one row is not unscoreable by ambiguity;
* the three populations — unrated, out-of-vocabulary, in-vocabulary — are
  reported apart, so a stale ladder label (``observation``, ``hypothesis``,
  ``rationale``) can never masquerade as a model miss;
* ``--only-doc ALL`` scores every document's rows.

No number of ladder rows or of matches is pinned here: the ladder is the
artifact under measurement and its value is expected to move. What is pinned is
the property that survives every re-cut — a gold kind either is offered (and a
mismatch is a real miss) or is named as out-of-vocabulary (and is not).

Hermetic: no database, no network, no provider key, no model call.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import kind_oracle as oracle

ROOT = Path(__file__).resolve().parent.parent
LADDER = ROOT / "docs" / "evidence" / "14936" / "granularity-ladder.md"


def _master() -> dict:
    from tortoise import extractor_v2

    return extractor_v2.build_master_list()


def _fake_adjudicate(text_to_kind: dict[str, str]):
    """A stand-in model that assigns each gold sentence its own gold kind."""

    def adjudicate(model, texts, menu, batch: int = 25):
        return [text_to_kind[t] for t in texts]

    return adjudicate


def _run_main(monkeypatch, tmp_path: Path, *extra: str) -> dict:
    """Run the CLI with the model stubbed out; return the emitted JSON."""
    ladder_rows = oracle.S.parse_ladder(LADDER)
    gold = {r["text"]: oracle.bare(r["kind"]) for r in ladder_rows}
    monkeypatch.setattr(oracle.S, "_provider_model", lambda: "stub-model")
    monkeypatch.setattr(oracle, "adjudicate", _fake_adjudicate(gold))
    out = tmp_path / "kind-oracle.json"
    assert oracle.main(["--ladder", str(LADDER), "--out", str(out), *extra]) == 0
    return json.loads(out.read_text())


def test_the_menu_offers_every_declared_kind():
    master = _master()
    menu = oracle.kind_menu(master)
    for section in oracle.KIND_SECTIONS:
        offered = {k for k, v in (master.get(section) or {}).items() if isinstance(v, str)}
        assert offered, f"section {section!r} is empty — the assertion would be vacuous"
        assert offered <= set(menu), f"{section}: {sorted(offered - set(menu))} not offered"

    # The kinds whose absence made ladder rows unmatchable: one from each of the
    # three sections the old menu skipped.
    for kind in ("core:target", "core:decision", "core:team"):
        assert kind in menu, kind


def test_non_string_section_values_are_skipped_and_duplicates_still_collapse():
    master = {"objects": {"core:decision": "a kind", "core:broken": None},
              "points": {"statement": "claim"}, "events": {}, "subjects": {},
              "pack_kinds": {"dev:issue": "an issue", "pm:issue": "the same issue"},
              "document_kinds": {}}
    menu = oracle.kind_menu(master)
    assert "core:decision" in menu and "statement" in menu
    assert "core:broken" not in menu
    assert {"dev:issue", "pm:issue"} <= set(menu)
    deduped = oracle.kind_menu(master, drop_duplicates=True)
    assert "pm:issue" not in deduped, "the declared equivalent must still be removed"
    assert "dev:issue" in deduped


def test_undeclared_gold_labels_are_reported_apart_from_model_misses():
    menu = {"core:decision": "a decision", "statement": "a claim"}
    rows = [
        {"id": 1, "lane": "A", "kind": "`core:decision`", "text": "a"},
        {"id": 2, "lane": "A", "kind": "`core:observation`", "text": "b"},
        {"id": 3, "lane": "B", "kind": "—", "text": "c"},
    ]
    # row 1 is right, row 2 says its own (undeclared) gold, row 3 has no answer
    res = oracle.score_rows(rows, ["decision", "observation", ""], menu)
    assert res["rows"] == 3
    assert res["choosable_rows"] == 1, "only the declared gold kind is a candidate"
    assert res["oov_rows"] == 1 and res["oov_gold_kinds"] == {"observation": 1}
    assert res["unrated_rows"] == 1
    assert res["kind_match_choosable"] == 1
    assert res["kind_match_all"] == 1
    # the whole point: the undeclared label is not a model miss, and the
    # in-vocabulary miss is.
    assert [m["id"] for m in res["misses"]] == []
    assert [m["id"] for m in res["oov_items"]] == [2]
    # and a declared kind matched wrongly IS a miss
    res2 = oracle.score_rows(rows[:1], ["statement"], menu)
    assert [m["id"] for m in res2["misses"]] == [1]


def test_only_doc_all_scores_every_document(monkeypatch, tmp_path):
    everything = _run_main(monkeypatch, tmp_path, "--only-doc", "ALL",
                           "--drop-duplicates")
    one_doc = _run_main(monkeypatch, tmp_path, "--only-doc", "S1",
                        "--drop-duplicates")

    assert everything["rows"] > one_doc["rows"], "ALL must cover more than one document"
    assert {i["id"] for i in one_doc["items"]} <= {i["id"] for i in everything["items"]}

    for res in (everything, one_doc):
        # the three populations partition the rows — a row is never both a
        # candidate and out-of-vocabulary, and nothing silently falls out.
        assert res["choosable_rows"] + res["oov_rows"] + res["unrated_rows"] == res["rows"]
        # the stub answers each gold sentence with its own kind, so every
        # in-vocabulary row matches, and nothing outside the vocabulary can.
        assert res["kind_match_choosable"] == res["choosable_rows"]
        assert res["kind_match_all"] == res["choosable_rows"]
        assert all(not m["unrated"] and m["choosable"] for m in res["misses"])
        assert set(res["oov_gold_kinds"]) == {i["gold_kind"] for i in res["oov_items"]}


def test_a_tool_only_diff_selects_its_own_pins():
    """The instrument's own diff must run the cases that pin it (#1349 class)."""
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    result = ci_selection.select(["tools/kind_oracle.py"], "pull_request", manifest)
    assert "core" in result["surfaces"], result["surfaces"]
    assert "test_15894_kind_oracle_menu.py" in result["test_files"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
