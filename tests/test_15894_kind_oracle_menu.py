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

* every CLAIM-kind section the master list publishes reaches the menu — and the
  `document_kinds` section does NOT, because #14936's owner ruling keeps document
  kinds out of a claim chooser (they label a whole `:Source`) and that option was
  measured to cost matches;
* the ``--drop-duplicates`` equivalence (``dev:issue`` ≡ ``pm:issue``) still
  holds, so one row is not unscoreable by ambiguity;
* the three populations — unrated, out-of-vocabulary, in-vocabulary — are
  reported apart, so a stale ladder label (``observation``, ``hypothesis``,
  ``rationale``) can never masquerade as a model miss, and the gated lane is
  split the same way; the gold is RESOLVED to a declared kind rather than
  compared as a bare word, so a spelling that names no declared kind (or two)
  is named instead of scored, and the rows that reach their kind by an
  undeclared spelling are counted separately;
* ``--only-doc ALL`` scores every document's rows.

The ladder used here is a SYNTHETIC one: the real ladder is the artifact under
measurement, so keying a stub to its sentences would make a re-cut red this suite
for a reason that is not a defect.

Hermetic: no database, no network, no provider key, no model call.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import kind_oracle as oracle

#: A small ladder of our own. The REAL ladder is the artifact under measurement:
#: its rows and its kinds are expected to move, so keying a stub to its sentences
#: would red this suite on an unrelated re-cut and make the fixture, not the code,
#: the thing under test.
SYNTHETIC_LADDER = """\
| # | source § | item text | lane | family | kind |
|---|---|---|---|---|---|
| 1 | S1 §1 | alpha sentence | A | f | `core:decision` |
| 2 | S1 §2 | beta sentence | A | f | — |
| 3 | S2 §1 | gamma sentence | B | f | `core:observation` |
| 4 | S2 §2 | delta sentence | C | f | `core:statement` |
| 5 | S3 §1 | epsilon sentence | A | f | `dev:bug` |
| 6 | S3 §2 | zeta sentence | E | f | `core:target` |
"""


def _master() -> dict:
    from tortoise import extractor_v2

    return extractor_v2.build_master_list()


def _fake_adjudicate(text_to_kind: dict[str, str], seen: list[int] | None = None):
    """A stand-in model that assigns each gold sentence its own gold kind."""

    def adjudicate(model, texts, menu, batch: int = 25, max_chars: int = 600):
        if seen is not None:
            seen.append(max_chars)
        return [text_to_kind[t] for t in texts]

    return adjudicate


def _run_main(monkeypatch, tmp_path: Path, *extra: str,
              seen: list[int] | None = None) -> dict:
    """Run the CLI over the synthetic ladder with the model stubbed out."""
    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    gold = {r["text"]: oracle.bare(r["kind"])
            for r in oracle.S.parse_ladder(ladder)}
    monkeypatch.setattr(oracle.S, "_provider_model", lambda: "stub-model")
    monkeypatch.setattr(oracle, "adjudicate", _fake_adjudicate(gold, seen))
    out = tmp_path / "kind-oracle.json"
    assert oracle.main(["--ladder", str(ladder), "--out", str(out), *extra]) == 0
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

    # …and the section the ruling keeps OUT (#14936): a document kind labels a
    # whole `:Source`, and offering one to this chooser is the measured distractor.
    document_kinds = {k for k, v in (master.get("document_kinds") or {}).items()
                      if isinstance(v, str)}
    assert not (document_kinds & set(menu)), sorted(document_kinds & set(menu))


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
    # row 1 is right, row 2 echoes its own (undeclared) gold, row 3 has no answer
    res = oracle.score_rows(rows, ["decision", "observation", ""], menu)
    assert res["rows"] == 3
    assert res["choosable_rows"] == 1, "only the declared gold kind is a candidate"
    assert res["oov_rows"] == 1 and res["oov_gold_kinds"] == {"core:observation": 1}
    assert res["unrated_rows"] == 1
    assert res["kind_match_choosable"] == 1
    # `kind_match_all` keeps the historical numerator: echoing the undeclared gold
    # string counted as a match before this change and still does, so an earlier
    # run stays comparable. The blame separation happens in the reporting below.
    assert res["kind_match_all"] == 2
    # the whole point: the undeclared label is not a model miss, and the
    # in-vocabulary miss is.
    assert [m["id"] for m in res["misses"]] == []
    assert [m["id"] for m in res["oov_items"]] == [2]
    # the gated lane is split the same way, so its denominator cannot cap the
    # score on rows no assignment could match.
    assert res["gated_total"] == 3 and res["gated_choosable"] == 1
    assert res["kind_match_gated_choosable"] == 1
    # and a declared kind matched wrongly IS a miss
    res2 = oracle.score_rows(rows[:1], ["statement"], menu)
    assert [m["id"] for m in res2["misses"]] == [1]
    assert res2["kind_match_choosable"] == 0


def test_only_doc_all_scores_every_document(monkeypatch, tmp_path):
    seen: list[int] = []
    everything = _run_main(monkeypatch, tmp_path, "--only-doc", "ALL",
                           "--drop-duplicates", "--max-chars", "300", seen=seen)
    one_doc = _run_main(monkeypatch, tmp_path, "--only-doc", "S1",
                        "--drop-duplicates")

    # `--max-chars` must reach the prompt build, not be a flag the tool ignores.
    assert seen and all(v == 300 for v in seen), seen

    assert everything["rows"] > one_doc["rows"], "ALL must cover more than one document"
    assert {i["id"] for i in one_doc["items"]} <= {i["id"] for i in everything["items"]}

    for res in (everything, one_doc):
        # the populations partition the rows — a row is never both a candidate
        # and out-of-vocabulary, and nothing silently falls out.
        assert (res["choosable_rows"] + res["oov_rows"] + res["ambiguous_rows"]
                + res["unrated_rows"] == res["rows"])
        # the stub answers each gold sentence with its own kind, so every
        # in-vocabulary row matches and no in-vocabulary row is blamed.
        assert res["kind_match_choosable"] == res["choosable_rows"]
        assert res["kind_match_gated_choosable"] == res["gated_choosable"]
        assert all(not m["unrated"] and m["choosable"] for m in res["misses"])
        assert set(res["oov_gold_kinds"]) == {i["gold_spelling"] for i in res["oov_items"]}


def test_the_gold_is_resolved_to_a_declared_kind_not_matched_as_a_bare_word():
    """A gold spelling reaches a DECLARED kind explicitly, or it is not a candidate.

    Bare-word matching cannot tell a spelling that names exactly one declared kind
    from one that names none or two, and that let an undeclared gold (`core:rule`,
    28 ladder rows) be scored in-vocabulary because another NAMESPACE declared the
    same word (`agent-ops:rule`). The resolution is reported, not assumed, so the
    ladder audit can see how many rows reach their kind by an undeclared spelling.
    """
    menu = {
        "statement": "a claim",
        "agent-ops:rule": "an operational rule",
        "core:workflow": "a procedure",
        "product-strategy:workflow": "a procedure (chain step)",
    }
    rows = [
        {"id": 1, "lane": "A", "kind": "`core:statement`", "text": "a"},
        {"id": 2, "lane": "A", "kind": "`core:workflow`", "text": "b"},
        {"id": 3, "lane": "A", "kind": "`core:nowhere`", "text": "c"},
    ]
    # row 1 answers the only declared kind its word can mean; row 2 answers the
    # OTHER of two declared kinds sharing a word; row 3 names nothing declared.
    res = oracle.score_rows(
        rows, ["statement", "product-strategy:workflow", "core:nowhere"], menu)

    assert res["choosable_rows"] == 2 and res["oov_rows"] == 1
    assert res["alias_rows"] == 1
    assert res["alias_gold_kinds"] == {"core:statement -> statement": 1}
    assert res["oov_gold_kinds"] == {"core:nowhere": 1}
    # the alias is a match, because it resolved to the kind the model named…
    assert res["kind_match_choosable"] == 1
    # …and the wrong one of two same-worded declared kinds is a MISS, even though
    # the bare word is identical (`match_bare` is the pre-fix reading, kept only
    # for comparability, and it credits it).
    assert [m["id"] for m in res["misses"]] == [2]
    # the pre-fix numerator (bare equality) credits all three, which is why it is
    # kept ONLY for comparability and is not the number a ruling should read
    assert res["kind_match_all"] == 3
    assert res["items"][1]["gold_resolved_to"] == "core:workflow"

    # a WORD declared on two kinds is ambiguous, not a candidate and not a miss.
    ambiguous = oracle.score_rows(
        [{"id": 9, "lane": "A", "kind": "`workflow`", "text": "d"}],
        ["core:workflow"], menu)
    assert ambiguous["choosable_rows"] == 0
    assert ambiguous["ambiguous_gold_kinds"] == {"workflow": 1}
    assert ambiguous["misses"] == []


def test_the_decision_list_consumer_reads_every_scope_and_refuses_a_mismatch(
        monkeypatch, tmp_path):
    """The oracle's documented consumer must read what the oracle writes (#15894).

    `tools/kind_miss_decisions.py` indexes the ladder by id; with an
    `--only-doc ALL` run it used to die on the first id outside one document, and
    a mismatched scope still has to name the flag rather than a raw id.
    """
    from tools import kind_miss_decisions as consumer

    def bare_run(scope: str):
        """Score the synthetic ladder, then hand back the pieces to render it.

        The stub answers nothing, so every choosable row is a miss — the
        mismatch case needs misses on ids outside a single document.
        """
        ladder = tmp_path / "ladder.md"
        ladder.write_text(SYNTHETIC_LADDER)
        monkeypatch.setattr(oracle.S, "_provider_model", lambda: "stub-model")
        monkeypatch.setattr(oracle, "adjudicate", lambda *a, **k: [""] * len(a[1]))
        oracle_json = tmp_path / "kind-oracle.json"
        assert oracle.main(["--ladder", str(ladder), "--out", str(oracle_json),
                            "--only-doc", scope]) == 0
        return oracle_json, ladder

    # ALL/ALL: the whole-ladder pairing, and the header takes its size from the
    # oracle JSON instead of a carried literal.
    oracle_json, ladder = bare_run("ALL")
    everything = tmp_path / "misfiles-all.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "ALL", "--out", str(everything)])
    scored = json.loads(oracle_json.read_text())
    assert f"{scored['menu_size']}-kind menu" in everything.read_text()

    # S1/S1: the original one-document flow still works.
    oracle_json, ladder = bare_run("S1")
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(tmp_path / "misfiles-s1.md")])

    # ALL/S1: refuse with the reason, never a bare KeyError on an id.
    oracle_json, ladder = bare_run("ALL")
    with pytest.raises(SystemExit) as exc:
        consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                       "--only-doc", "S1", "--out", str(tmp_path / "x.md")])
    assert "--only-doc" in str(exc.value)
    assert "outside" in str(exc.value)


def test_the_ruling_list_counts_the_blocks_it_renders(monkeypatch, tmp_path):
    """The header's census and the rendered blocks must be ONE population (#15907).

    The header counts a re-score of the run's assignments against the CURRENT
    vocabulary, while the blocks used to come from the run's own stored `misses`
    (scored against the menu it recorded). Once the roster moves the two disagree:
    MISSES ARE COUNTED AND WITHHELD, so the owner rules on a set smaller than the
    one the header described. MEASURED on this baseline re-scored against the
    48-kind menu it records: the file then holds 9 misses, while the census of the
    same assignments against the current vocabulary finds 14.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    # a stored run whose OWN miss list is empty — what a narrower menu produces —
    # over a row the current vocabulary scores as a miss.
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        "items": [{"id": 1, "assigned": "core:other"},
                  {"id": 2, "assigned": "core:other"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    blocks = text.count("## missed ")
    unrated_blocks = text.count("- **gold set proposed** — `—`")
    header = int(re.search(r"(\d+) in-vocabulary miss", text).group(1))
    assert (blocks, unrated_blocks) == (2, 1), text
    assert header == blocks - unrated_blocks, (
        "the header's in-vocabulary count must equal the blocks that document it",
        text)


def test_a_resolved_assignment_is_not_re_scored_from_its_bare_spelling(tmp_path):
    """The census must re-score the RESOLVED assignment, not the bare one (#15907).

    `score_rows()` records `assigned` as the bare spelling, so feeding it back into
    `score_rows()` strips the namespace twice: `workflow`/`issue` are each declared on
    two kinds, and a row the run RESOLVED correctly comes back "ambiguous" — a
    correct classification rendered as a misfile the owner then has to rule on.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(
        "| # | source § | item text | lane | family | kind |\n"
        "|---|---|---|---|---|---|\n"
        "| 1 | S1 §1 | alpha | A | f | `core:workflow` |\n")
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        "items": [{"id": 1, "assigned": "workflow",
                   "assigned_resolved_to": "core:workflow"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    assert "## missed" not in text, text
    assert "0 in-vocabulary misses" in text, text


def test_reading_one_document_as_ALL_refuses_instead_of_misdescribing(tmp_path):
    """An S1 run read as `--only-doc ALL` must refuse, not fall through (#15907).

    The guard walks the run's own miss list, which catches an `ALL` oracle read as S1
    but not the reverse: an S1 run's misses all sit inside the wider scope, so they are
    all readable and the file's per-row assignments simply do not cover it. That used to
    reach the legacy header and tell the reader the JSON carries NO per-row assignments
    — a claim the file itself contradicts.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        "items": [{"id": 1, "assigned": "core:other"},
                  {"id": 2, "assigned": "core:other"}],
    }))

    with pytest.raises(SystemExit) as exc:
        consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                       "--only-doc", "ALL", "--out", str(tmp_path / "x.md")])
    assert "--only-doc" in str(exc.value)
    assert "--only-doc" in str(exc.value)


def test_a_document_kind_is_not_reported_as_out_of_vocabulary(tmp_path):
    """A declared DOCUMENT kind is not a vocabulary gap (#14936's ruling, #15907).

    `dev:architectureDoc` is declared — it is kept out of the CLAIM menu because it
    labels a whole `:Source`, which is not the same as being undeclared. Stamping it
    "no declared kind — out of vocabulary" tells the reader the model invented a kind
    when it reached for a real one — the Source-vs-claim category error the ruling
    is about, misreported as a model failure.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        "items": [{"id": 1, "assigned": "architectureDoc"},
                  {"id": 2, "assigned": "architectureDoc"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    assert "a DOCUMENT kind" in text, text
    assert "`dev:architectureDoc`" in text, text


def test_a_retired_kind_names_its_declared_successor(tmp_path):
    """A retired kind names the successor's DECLARED key, not a bare word (#15643, #15907).

    `LEGACY_KIND_ALIASES` maps `architecture` -> `component`, and `component` is not a
    declared key while `product-strategy:component` is; naming the bare form sends a
    reader to a kind they cannot find. Deleting this branch made the artifact call a
    declared-but-retired kind "no declared kind — out of vocabulary" — the same
    invented-kind misreport the document-kind note exists to prevent.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        "items": [{"id": 1, "assigned": "architecture"},
                  {"id": 2, "assigned": "architecture"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    assert "RETIRED since this run" in text, text
    assert "successor is `product-strategy:component`" in text, text


def test_an_old_format_run_is_read_against_the_pre_15897_construction(tmp_path):
    """A run that recorded only the bare spelling is not called "ambiguous" (row 32).

    The pre-#15897 JSON carries no `assigned_resolved_to`. `workflow` names one kind in
    the 48-key construction those runs were scored with and two in today's vocabulary, so
    reading the bare record against today's kinds alone calls a resolved answer
    "ambiguous" and blames the model for a resolution the run had made (measured: ladder
    row 32). ⚠️ That construction is REBUILT from today's roster and its membership has
    moved since the run, so this pins the reading, not the historical key set.
    """
    from tools import kind_miss_decisions as consumer
    from tortoise import extractor_v2 as v2

    master = v2.build_master_list()
    # the pre-#15897 construction, derived from the roster rather than pinned: the tool
    # only rebuilds it when its size equals the menu size the JSON RECORDS.
    run_menu = {k: d for section in ("pack_kinds", "points")
                for k, d in (master.get(section) or {}).items() if isinstance(d, str)}
    # the key that construction picks for the bare word — the row is scored against gold
    # == that key, so the pre-fix code renders a miss whose TWO SIDES ARE THE SAME KIND.
    gold, _ = oracle.resolve_kind("workflow", run_menu, oracle.kind_index(run_menu))
    assert gold, "the construction must single out one key for the bare word"

    ladder = tmp_path / "ladder.md"
    ladder.write_text(
        "| # | source § | item text | lane | family | kind |\n"
        "|---|---|---|---|---|---|\n"
        f"| 1 | S1 §1 | alpha | A | f | `{gold}` |\n")
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": len(run_menu),
        "misses": [],
        "items": [{"id": 1, "assigned": "workflow"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    # the defect: re-reading the bare record against today's kinds calls a resolved answer
    # "ambiguous", so the row becomes a phantom miss listed against its OWN kind
    assert "## missed" not in text, text
    assert "0 in-vocabulary misses" in text, text
    # and the reading is DISCLOSED by the header, which names the reconstruction
    assert "BARE recorded spelling" in text, text


def test_a_note_is_never_ranked_as_a_competing_kind(tmp_path):
    """The confusion set ranks DECLARED definitions only (#15907).

    When neither side resolves, the block carries a NOTE this tool wrote. Scoring that
    prose against the vocabulary ranks every kind sharing a template word as a rival —
    measured: the unrated note's word `kind` put `core:other` at sim 0.10 in 12 of 25
    blocks, and #15643's note put `product-strategy:interface` beside them.
    """
    from tools import kind_miss_decisions as consumer

    ladder = tmp_path / "ladder.md"
    ladder.write_text(
        "| # | source § | item text | lane | family | kind |\n"
        "|---|---|---|---|---|---|\n"
        "| 1 | S1 §1 | alpha | A | f | — |\n")
    oracle_json = tmp_path / "kind-oracle.json"
    oracle_json.write_text(json.dumps({
        "menu_size": 48,
        "misses": [],
        # NEITHER side resolves: the answer names two declared kinds, the gold is `—`
        "items": [{"id": 1, "assigned": "issue"}],
    }))

    out = tmp_path / "misfiles.md"
    consumer.main(["--oracle", str(oracle_json), "--ladder", str(ladder),
                   "--only-doc", "S1", "--out", str(out)])
    text = out.read_text()

    confusion = text.split("**confusion set**", 1)[1].split("**what research says**", 1)[0]
    assert "(sim " not in confusion, confusion
    assert "core:other" not in confusion, confusion
    assert "*(no declared kind — out of vocabulary)*" not in text, text


def test_the_gated_metric_stays_comparable_with_a_stored_run():
    """`kind_match_gated` is the HISTORICAL bare comparator, reported beside the
    resolved reading (#15907).

    Swapping it to the resolved rule makes a new run incomparable with a stored one —
    the pair printed side by side then comes from two different rules. The divergence
    is the out-of-vocabulary population this instrument exists to name: a spelling
    that names TWO declared kinds matches the bare rule and resolves to neither.
    """
    menu = {"core:workflow": "a sequence", "product-strategy:workflow": "a sequence"}
    res = oracle.score_rows(
        [{"id": 1, "lane": "A", "kind": "`core:workflow`", "text": "x"}],
        ["workflow"], menu)
    assert res["kind_match_gated"] == 1
    assert res["kind_match_gated_choosable"] == 0


def test_a_tool_only_diff_selects_its_own_pins():
    """The instrument's own diff — and its consumer's — must run the cases that pin them.

    #1349 class, and it bit here twice: `tools/` is in `NON_PYTHON_PREFIXES`, so a
    diff to either file selected NO leg until each was named in `CORE_ALSO`. Adding
    the producer without the consumer left the consumer's pin unable to fire on the
    one diff it protects.
    """
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    for changed in ("tools/kind_oracle.py", "tools/kind_miss_decisions.py",
                    "tools/s1_survival.py"):
        result = ci_selection.select([changed], "pull_request", manifest)
        assert "core" in result["surfaces"], (changed, result["surfaces"])
        assert "test_15894_kind_oracle_menu.py" in result["test_files"], changed


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
