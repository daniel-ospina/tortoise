"""#15960 — the operating-model probe must be ABLE to report success.

`tools/operating_model_probe.py` measures the #14936 end goal: does extraction
produce the pack's KINDS, CONNECTED? Three instrument defects made that number
unreachable, so the arm could not be read as evidence either way:

1. **`kind_match` compared a declared kind to a raw ladder cell.** The ladder
   writes its kinds backticked (`` `agent-ops:rule` ``), and 28 rows carry a
   namespace the vocabulary does not own (`core:rule`, `core:statement`). An
   emission never carries a backtick, so the comparison could never be true —
   `0/45` was arithmetic, not a model failure.
2. **It searched `points` only.** Points all carry `pointKind: "statement"`,
   while the typed Objects live in `entities` and the typed Events in `events`,
   so two thirds of the operating model were invisible to the scorer.
3. **The `raw` arm dropped `relations`**, and `_is_linked()` only read
   `about_entities`/`slots` — so a row recovered as a connected entity edge
   scored as an unlinked bare fact.

These are BEHAVIOURAL pins, at the coarsest grain that still discriminates: a
kind that resolves scores a match in whichever bucket it was emitted into; a
population that no assignment could match is not counted as a model miss; an
item connected by a relation or an operator is connected. No golden numbers from
a live run are pinned here — the run is the artifact under measurement, and its
figures move with the model.

Hermetic: a hand-built emit list and a stubbed `run_s2`. No DB, no graph, no
network, no provider key, no model call.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import operating_model_probe as probe

#: A ladder of our own. The REAL ladder is the artifact under measurement: its
#: rows and its kinds are expected to move, so keying a fixture to its sentences
#: would red this suite on an unrelated re-cut.
SYNTHETIC_LADDER = """\
| # | source § | item text | lane | family | kind |
|---|---|---|---|---|---|
| 1 | S1 §1 | the release gate requires a second approval | A | f | `agent-ops:rule` |
| 2 | S1 §2 | we adopted the release gate on friday | A | f | `core:rule` |
| 3 | S1 §3 | we decided to freeze the schema | B | f | `core:decision` |
| 4 | S1 §4 | retention is ninety days | A | f | `core:statement` |
| 5 | S1 §5 | the team observed a latency spike | A | f | `core:observation` |
| 6 | S1 §6 | an item nobody classified | C | f | — |
"""


def _row(i: int, lane: str, text: str, kind: str) -> dict:
    return {"id": i, "lane": lane, "doc": "S1", "location": "S1 §1",
            "text": text, "family": "f", "kind": kind}


def test_a_backticked_or_aliased_ladder_kind_matches_in_every_bucket():
    """The end-goal score on a graph that IS correct must not be zero (#15960).

    The ladder spells its kinds under a namespace it does not own — backticked
    `` `agent-ops:rule` ``, or `` `core:rule` ``/`` `core:statement` `` whose bare
    word is declared on exactly one key — while the emission carries the DECLARED
    spelling. Both sides are resolved, so a spelling that names one declared kind
    is scored as that kind, and the bucket a row was emitted into (a typed Object
    in `entities`, a typed Event in `events`, a claim in `points`) is recorded
    rather than assumed.
    """
    rows = [
        _row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`"),
        _row(2, "A", "we adopted the release gate on friday", "`core:rule`"),
        _row(3, "B", "we decided to freeze the schema", "`core:decision`"),
        _row(4, "A", "retention is ninety days", "`core:statement`"),
    ]
    embed = {
        "entities": [
            {"name": "Release gate", "kind": "agent-ops:rule",
             "description": "the release gate requires a second approval"},
            {"name": "Shipping cadence", "kind": "agent-ops:rule",
             "description": "we adopted the release gate on friday"},
        ],
        "events": [
            {"content": "we decided to freeze the schema", "eventKind": "core:decision"},
        ],
        "points": [
            {"content": "retention is ninety days", "pointKind": "statement"},
        ],
    }

    res = probe.score(rows, embed, 0.45)

    assert all(r["matched"] for r in res["items"]), res["items"]
    # the defect was arithmetic: every one of these was a guaranteed miss
    assert [r["kind_match"] for r in res["items"]] == [True] * 4
    assert [r["bucket"] for r in res["items"]] == ["entity", "entity", "event", "point"]
    # an undeclared spelling that names one declared kind is RESOLVED and reported
    assert res["items"][1]["gold_resolution"] == "alias"
    assert res["items"][1]["gold_resolved_to"] == "agent-ops:rule"
    assert res["items"][3]["gold_resolved_to"] == "statement"
    assert res["all"]["kind_match"] == res["all"]["matched"] == 4
    assert res["all"]["matched_by_bucket"] == {"point": 1, "entity": 2, "event": 1}


def test_an_unmatchable_gold_kind_is_not_counted_as_a_model_miss():
    """Only a row whose gold resolves to a declared kind can be a MISS (#15960).

    An out-of-vocabulary gold (`core:observation` — no declared kind shares the
    word) and an unrated row (`—`) are vocabulary/labelling facts, not model
    failures. Counting them in the denominator is what made a perfect model
    report a capped number, and blaming the model for them is the instrument
    defect this pins.
    """
    rows = [
        _row(1, "A", "we decided to freeze the schema", "`core:decision`"),
        _row(2, "A", "the team observed a latency spike", "`core:observation`"),
        _row(3, "C", "an item nobody classified", "—"),
    ]
    embed = {"events": [{"content": "we decided to freeze the schema",
                         "eventKind": "core:decision"}]}

    res = probe.score(rows, embed, 0.45)

    all_ = res["all"]
    assert all_["total"] == 3
    assert all_["choosable"] == 1, "only the declared gold kind is a candidate"
    assert all_["oov"] == 1 and all_["unrated"] == 1
    assert res["oov_gold_kinds"] == {"core:observation": 1}
    # the population a row sits in is explicit, and the oov/unrated rows are in
    # neither the choosable denominator nor the matched numerator
    assert [r["population"] for r in res["items"]] == ["choosable", "oov", "unrated"]
    assert all_["kind_match_choosable"] == 1
    assert all_["kind_match_choosable"] <= all_["choosable"]
    # and an undeclared label is never scored as a match, even when the emission
    # echoes a kind: nothing declared can equal it
    assert res["items"][1]["kind_match"] is False
    # the rendered report names the vocabulary question instead of silently
    # absorbing it into the score
    assert "out-of-vocabulary" in probe.render("raw", res, "synthetic.md")


@pytest.mark.parametrize(
    ("label", "item", "embed_extra"),
    [
        # an entity that is an endpoint of an emitted entity↔entity relation
        ("relations",
         {"name": "Release gate", "kind": "agent-ops:rule"},
         {"relations": [{"src": "Release gate", "dst": "Retention", "predicate": "dependsOn"}]}),
        # a claim that an operator names as a premise — the inference half of the
        # operating model, which the old `_is_linked()` could not see
        ("operators",
         {"content": "retention is ninety days", "pointKind": "statement"},
         {"operators": [{"src": "retention is ninety days",
                         "dst": "the schema freeze", "op_type": "IMPL"}]}),
        # ...including the nested target edge of a MITIGATES operator
        ("operators",
         {"content": "retention is ninety days", "pointKind": "statement"},
         {"operators": [{"src": "the schema freeze", "dst": "at risk", "op_type": "MITIGATES",
                         "target_edge": {"src": "retention is ninety days",
                                         "dst": "the schema freeze", "op_type": "IMPL"}}]}),
    ],
)
def test_connectivity_is_not_only_about_entities_and_slots(label, item, embed_extra):
    """An item is connected by a relation or an operator, not only by fields (#15960).

    The `raw` arm's edges were discarded before scoring and the predicate below
    only read `about_entities`/`slots`, so a row recovered as an entity-with-an-
    edge — or as a premise of an inference — was reported as an unlinked bare
    fact. A point with no entity, no slot and no edge must still be UNLINKED: the
    predicate has to discriminate, not just return True.
    """
    mine = _row(1, "A", item.get("content") or item["name"], "`agent-ops:rule`")
    lonely = _row(2, "A", "an unrelated claim about nothing", "`agent-ops:rule`")
    embed = {label: [dict(x) for x in embed_extra[label]],
             "points": [item, {"content": "an unrelated claim about nothing",
                              "pointKind": "statement"}]}
    embed.update({k: v for k, v in embed_extra.items() if k != label})

    res = probe.score([mine, lonely], embed, 0.45)

    assert res["items"][0]["matched"], res["items"][0]
    assert res["items"][0]["linked"] is True, (label, res["items"][0])
    assert res["items"][1]["linked"] is False, res["items"][1]


def test_the_preexisting_link_paths_still_count():
    """`about_entities` and filled `slots` remain connectivity (#15960 is additive)."""
    linked_by_entities = {"content": "retention is ninety days",
                          "pointKind": "statement", "about_entities": ["Retention"]}
    linked_by_slots = {"content": "retention is ninety days", "pointKind": "statement",
                       "slots": {"subject": [{"name": "Retention", "kind": "core:other"}]}}
    assert probe._is_linked(linked_by_entities)
    assert probe._is_linked(linked_by_slots)
    assert not probe._is_linked({"content": "retention is ninety days",
                                 "pointKind": "statement"})


def test_the_raw_arm_keeps_every_relation_it_emitted(monkeypatch, tmp_path):
    """The `raw` arm's merge must name `relations`, or the edges die before scoring.

    The arm pieces a document by length and merges each piece's emit list. A
    section the merge dict does not name is silently dropped from EVERY piece —
    so the arm was scored on a graph whose relations had already been thrown
    away, and no per-row connectivity could be attributable to relations at all.
    """
    from tortoise import extractor_v2 as v2

    calls: list[str] = []

    def fake_run_s2(model, story, master=None, **kwargs):
        i = len(calls)
        calls.append(story)
        name = f"Gate {i}"
        return {
            "entities": [{"name": name, "kind": "agent-ops:rule", "description": story}],
            "events": [],
            "points": [],
            "relations": [{"src": name, "dst": name, "predicate": "related"}],
            "operators": [],
        }

    monkeypatch.setattr(v2, "run_s2", fake_run_s2)
    monkeypatch.setattr(probe.S, "_provider_model", lambda: object())

    ladder = tmp_path / "ladder.md"
    ladder.write_text(SYNTHETIC_LADDER)
    source = tmp_path / "source.md"
    source.write_text("the release gate requires a second approval. "
                      "we adopted the release gate on friday.\n")
    out_dir = tmp_path / "om-probe"

    assert probe.main([
        "--ladder", str(ladder), "--source", str(source), "--only-doc", "S1",
        "--arms", "raw", "--piece-chars", "40", "--out-dir", str(out_dir),
    ]) == 0

    assert len(calls) > 1, "the arm must piece a length-bounded document"
    res = json.loads((out_dir / "raw.json").read_text())
    assert res["emitted_relations"] == len(calls), (
        "every piece emitted one relation; a merge that drops the section loses them all")
    assert res["emitted_entities"] == len(calls)
    # and the relation is what makes the recovered row connected
    first = next(r for r in res["items"] if r["id"] == 1)
    assert first["matched"] and first["linked"], first
    assert first["bucket"] == "entity"


def test_a_tool_only_diff_selects_its_own_pins():
    """`tools/` is in NON_PYTHON_PREFIXES, so a tool-only diff selected NOTHING (#1349).

    Measured before the `CORE_ALSO` entry: `select(["tools/operating_model_probe.py"])
    -> surfaces: []`, so the PR that changes the instrument would merge with every
    pin in this file unrun — the `0/45` shape could return unopposed.
    """
    from tools import ci_selection

    manifest = ci_selection.load_manifest()
    result = ci_selection.select(["tools/operating_model_probe.py"], "pull_request", manifest)
    assert "core" in result["surfaces"], result["surfaces"]
    assert "test_14936_operating_model_probe.py" in result["test_files"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
