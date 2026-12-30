"""#15960 — the operating-model probe must be ABLE to report success.

`tools/operating_model_probe.py` measures the #14936 end goal: does extraction
produce the pack's KINDS, CONNECTED? Three instrument defects made that number
unreachable, so the arm could not be read as evidence either way:

1. **`kind_match` compared a declared kind to a raw ladder cell.** The ladder
   writes its kinds backticked (`` `agent-ops:rule` ``), and under a namespace it
   does not declare: 28 rows carry `core:rule` and 25 carry `core:statement`
   (53 over those two spellings, 94 over every `core:*` label). An emission never
   carries a backtick, so the comparison could never be true — `0/45` was
   arithmetic, not a model failure.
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
| 2 | S1 §2 | we adopted the shipping cadence we agreed last quarter on friday | A | f | `core:rule` |
| 3 | S1 §3 | we decided to freeze the schema | B | f | `core:decision` |
| 4 | S1 §4 | retention is ninety days | A | f | `core:statement` |
| 5 | S1 §5 | the team observed a latency spike | A | f | `core:observation` |
| 6 | S1 §6 | an item nobody classified | C | f | — |
"""

#: A vocabulary of our own, for the RESOLUTION behaviour. The rule under test is
#: "a spelling that names exactly one declared kind is scored as that kind", and
#: that rule does not need the live roster: pinning it against today's pack kinds
#: would red this suite the day a second pack declares a `rule`-bearing kind, on a
#: change that is not a defect here.
MENU = {
    "statement": "a claim",
    "agent-ops:rule": "an operational rule",
    "core:decision": "a decision",
    "core:target": "a target",
}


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

    The entity fixture is the shape `OUTPUT_CONTRACT` actually emits —
    ``{name, kind, lifecycle, note}``, with NO `content`/`description` — because a
    fixture with a field the extractor never emits would prove the bucket works
    on a shape that cannot occur (§ `_named_in_row`).
    """
    rows = [
        _row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`"),
        _row(2, "A", "we adopted the shipping cadence we agreed last quarter on friday",
             "`core:rule`"),
        _row(3, "B", "we decided to freeze the schema", "`core:decision`"),
        _row(4, "A", "retention is ninety days", "`core:statement`"),
    ]
    embed = {
        "entities": [
            # the contract shape: a name and an optional note, nothing else
            {"name": "Release gate", "kind": "agent-ops:rule", "lifecycle": "created",
             "note": "requires a second approval"},
            {"name": "Shipping cadence", "kind": "agent-ops:rule", "lifecycle": "created",
             "note": None},
        ],
        "events": [
            {"content": "we decided to freeze the schema", "eventKind": "core:decision"},
        ],
        "points": [
            {"content": "retention is ninety days", "pointKind": "statement"},
        ],
    }

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert all(r["matched"] for r in res["items"]), res["items"]
    # the defect was arithmetic: every one of these was a guaranteed miss
    assert [r["kind_match"] for r in res["items"]] == [True] * 4
    assert [r["bucket"] for r in res["items"]] == ["entity", "entity", "event", "point"]
    # row 2 is a two-word Object NAME contained in the row — the only question a
    # contract-shaped entity can answer, and the open decision #15960 names
    assert res["items"][1]["matched_by"] == "name"
    # ⛔ ALSO "name", not "text": the contract's `note` is never landed — `execute_embed`
    # builds an entity as `{name, kind, passes_frequency_gate}` and `commit_schema.Entity`
    # is `extra="forbid"` — so crediting this row on its `note` scored text the graph
    # discards (round-13 review). Both Objects are credited by NAME containment.
    assert res["items"][0]["matched_by"] == "name"
    # an undeclared spelling that names one declared kind is RESOLVED and reported
    assert res["items"][1]["gold_resolution"] == "alias"
    assert res["items"][1]["gold_resolved_to"] == "agent-ops:rule"
    assert res["items"][3]["gold_resolved_to"] == "statement"
    assert res["all"]["kind_match"] == res["all"]["matched"] == 4
    assert res["all"]["matched_by_bucket"] == {"point": 1, "entity": 2, "event": 1}


def test_a_correctly_typed_item_is_credited_over_a_better_paraphrase():
    """The kind must be read from the item that CARRIES it, not the best text (#15960).

    A row is usually emitted twice: once as the typed object the pack declares,
    and once as a `statement` point paraphrasing it. Crediting the point reported
    `kind_match=False` for a kind that WAS emitted — a false zero of the same
    class as the backticked comparison this suite exists for.
    """
    rows = [_row(1, "A", "we decided to freeze the schema now", "`core:decision`")]
    embed = {
        "events": [{"content": "we decided to freeze the schema",
                    "eventKind": "core:decision"}],
        # the point covers MORE of the row's words than the event does
        "points": [{"content": "we decided to freeze the schema now",
                    "pointKind": "statement"}],
    }

    res = probe.score(rows, embed, 0.45, menu=MENU)

    item = res["items"][0]
    assert item["matched"]
    assert item["bucket"] == "event", item
    assert item["kind_match"] is True, item


def test_a_one_word_object_name_cannot_credit_a_row():
    """Name containment must be specific, or it saturates the metric (#15960).

    A generic one-word Object name (`Team`) appears in nearly every sentence of a
    business document, so crediting on it would report every row as recovered and
    destroy the number's meaning.
    """
    rows = [_row(1, "A", "the team adopted a new cadence", "`core:target`")]
    embed = {"entities": [{"name": "Team", "kind": "core:target"}]}

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert res["items"][0]["matched"] is False, res["items"][0]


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

    res = probe.score(rows, embed, 0.45, menu=MENU)

    all_ = res["all"]
    assert all_["total"] == 3
    assert all_["choosable"] == 1, "only the declared gold kind is a candidate"
    assert all_["oov"] == 1 and all_["unrated"] == 1
    assert res["oov_gold_kinds"] == {"core:observation": 1}
    # the population a row sits in is explicit, and the oov/unrated rows are in
    # neither the choosable denominator nor the matched numerator
    assert [r["population"] for r in res["items"]] == ["choosable", "oov", "unrated"]
    assert all_["kind_match_choosable"] == 1
    # a denominator that counted the unmatchable rows would cap the score on them:
    # every choosable row here matched, so the two numbers must agree
    assert all_["kind_match_choosable"] == all_["choosable"]
    # and an undeclared label is never scored as a match, even when the emission
    # echoes a kind: nothing declared can equal it
    assert res["items"][1]["kind_match"] is False
    # the rendered report CARRIES the vocabulary question instead of silently
    # absorbing it into the score — asserted on the DATA the renderer is handed,
    # not on its wording (a prose pin reddens on any copy edit; `AGENTS.md`)
    assert res["all"]["oov"] == 1 and res["oov_gold_kinds"] == {"core:observation": 1}
    assert "core:observation" in probe.render("raw", res, "synthetic.md")

    # ⛔ the AMBIGUOUS population is a FOURTH denominator and must be separated too.
    # Two declared kinds sharing the bare word make the gold un-assignable, so the row
    # is neither a miss nor choosable; folding it into `oov` (or into `choosable`)
    # turns a vocabulary question back into a model failure — the exact defect this
    # test pins for the other two populations.
    amb_menu = {**MENU, "dev:rule": "a development rule"}  # `rule` now names two kinds
    amb = probe.score([_row(9, "A", "some rule", "`core:rule`")], {},
                      0.45, menu=amb_menu)
    assert amb["items"][0]["population"] == "ambiguous"
    assert amb["all"]["ambiguous"] == 1 and amb["all"]["choosable"] == 0
    assert amb["ambiguous_gold_kinds"] == {"core:rule": 1}
    assert "core:rule" in probe.render("raw", amb, "synthetic.md")


def test_an_object_connected_by_a_relation_endpoint_is_linked():
    """An entity that is an endpoint of a KEPT edge is connected (#15960).

    The `raw` arm's relations were discarded before scoring, so an entity that was
    emitted WITH its edge scored as an unlinked bare fact.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Release gate", "kind": "agent-ops:rule"},
                     {"name": "Retention", "kind": "core:other"}],
        "relations": [{"src": "Release gate", "dst": "Retention",
                       "predicate": "dependsOn"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["bucket"] == "entity" and item["linked"] is True, item


def test_a_claim_named_by_an_operator_is_linked():
    """A claim an operator names is connected — the inference half of the model.

    Both operator shapes count: the direct `src`/`dst` edge, and the nested
    `target_edge` of a `MITIGATES` (which is the edge being mitigated, judged like
    any other).
    """
    for operators in (
        [{"src": "retention is ninety days", "dst": "the schema freeze", "op_type": "IMPL"}],
        [{"src": "the schema freeze", "dst": "at risk", "op_type": "MITIGATES",
          "target_edge": {"src": "retention is ninety days",
                          "dst": "the schema freeze", "op_type": "IMPL"}}],
    ):
        rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
        embed = {
            "points": [{"content": "retention is ninety days", "pointKind": "statement"},
                       {"content": "the schema freeze", "pointKind": "statement"},
                       {"content": "at risk", "pointKind": "statement"}],
            "operators": operators,
        }
        item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]
        assert item["linked"] is True, (operators, item)


def test_an_unconnected_item_stays_unlinked():
    """The predicate must DISCRIMINATE, not merely return True (#15960)."""
    rows = [_row(1, "A", "an unrelated claim about nothing", "`agent-ops:rule`")]
    embed = {"points": [{"content": "an unrelated claim about nothing",
                         "pointKind": "statement"}]}

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["matched"] and item["linked"] is False, item


def test_an_edge_the_writer_would_drop_does_not_connect():
    """Connectivity counts only relations the WRITE PATH keeps (#15960 review).

    Every arm here is one `_assemble_relations` drops — an unresolved endpoint, a
    missing side, a self-relation, a missing `predicate`, an undeclared verb — and
    each was once credited by a mirror of that gate. The probe now ASKS the writer
    (it is a pure function of the emission), so no arm can drift from it.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    base = {"entities": [{"name": "Release gate", "kind": "agent-ops:rule"},
                         {"name": "Retention", "kind": "core:other"}]}

    for relations in (
        [{"src": "Release gate", "dst": "Ghost entity", "predicate": "dependsOn"}],
        [{"src": "Release gate", "predicate": "dependsOn"}],
        [{"src": "Release gate", "dst": "Retention"}],
        [{"src": "Release gate", "dst": "Retention", "predicate": "bamboozles"}],
        [{"src": "Release gate", "dst": "Release gate", "predicate": "related"}],
    ):
        item = probe.score(rows, {**base, "relations": relations},
                           0.45, menu=MENU)["items"][0]
        assert item["linked"] is False, (relations, item)


def test_an_ambiguous_endpoint_fold_does_not_connect():
    """Two entities one FOLD apart make the endpoint AMBIGUOUS, so no edge wires.

    `_resolve_relation_endpoint` returns an emitted name only on a UNIQUE fold
    match — "guessing which one the story meant would attribute an edge to the
    wrong node, which is worse than the missing edge" — so the writer drops it.
    This pins the delegation against a re-derivation that folds with `setdefault`
    and silently picks one; the EXACT-match counterpart (two entities differing
    only in case, both spellings resolving) is a real edge, pinned separately by
    `test_a_case_only_edge_is_a_real_edge_not_a_self_edge`.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Release gate", "kind": "agent-ops:rule"},
                     {"name": "RELEASE GATE", "kind": "core:other"}],
        "relations": [{"src": "release gate", "dst": "RELEASE GATE",
                       "predicate": "related"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["matched"] and item["linked"] is False, item


def test_a_claim_emitted_twice_still_resolves_its_operator_endpoint():
    """A repeated spelling is ONE node, not an ambiguity (#15960 review).

    The writer's fold index dedupes (`if name not in bucket`) and the operator leg
    resolves through the `_norm`-deduped `point_ids`, so the same claim emitted
    twice — the normal case for the `raw` arm, which concatenates pieces without
    dedupe — resolves to its one canonical node and the edge is WIRED. Counting
    the duplicate as two fold hits made the resolver refuse it, so a claim that IS
    an operator's endpoint scored unlinked: the under-count this probe exists to
    remove.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    embed = {
        "points": [{"content": "Retention is ninety days", "pointKind": "statement"},
                   {"content": "Retention is ninety days", "pointKind": "statement"}],
        # a fold-only reference: exact would bypass the ambiguity test entirely
        "operators": [{"src": "retention is ninety days", "dst": "the schema freeze",
                       "op_type": "IMPL"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["matched"] and item["linked"] is True, item

    # ⛔ and the operator leg carries NO ambiguity refusal at all: it resolves
    # through the writer's `point_ids`/`event_ids` dicts, keyed on `_norm`, so two
    # DIFFERENT spellings that fold together are still ONE node there. Applying the
    # relations leg's ambiguity rule here dropped an edge the graph wires.
    two_spellings = {**embed,
                     "points": [{"content": "Retention is ninety days",
                                 "pointKind": "statement"},
                                {"content": "RETENTION IS NINETY DAYS",
                                 "pointKind": "statement"}]}
    item = probe.score(rows, two_spellings, 0.45, menu=MENU)["items"][0]
    assert item["linked"] is True, item


def test_a_single_relation_emitted_where_a_list_was_asked_for_is_kept():
    """A bare triple IS a relation — the writer recovers it, so the probe must too.

    "the realistic mistype (the triple where a list was asked for) was KEPT" reads
    the writer's own note; a reader that turned that mapping into its VALUES (three
    strings) silently lost an edge the product creates.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Release gate", "kind": "agent-ops:rule"},
                     {"name": "Retention", "kind": "core:other"}],
        "relations": {"src": "Release gate", "dst": "Retention",
                      "predicate": "dependsOn"},
    }

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert res["emitted_relations"] == 1 and res["kept_relations"] == 1, res
    assert res["items"][0]["linked"] is True, res["items"][0]

    # ⛔ the two counts must share the WRITER's units. `_relation_candidates` expands
    # a mapping ITEM into its entries, so one list holding one id-keyed mapping is
    # TWO relations to the write path — a second reader called it one and the report
    # contradicted itself: `1 relations (2 the write path would keep)`.
    pair = {**embed,
            "relations": [{"r1": {"src": "Release gate", "dst": "Retention",
                                   "predicate": "dependsOn"},
                           "r2": {"src": "Retention", "dst": "Release gate",
                                   "predicate": "dependsOn"}}]}
    res = probe.score(rows, pair, 0.45, menu=MENU)
    assert res["emitted_relations"] == res["kept_relations"] == 2, res


def test_an_operator_with_one_minted_endpoint_still_connects_the_emitted_side():
    """Operator connectivity is a LOWER bound, and the bound is stated (#15960).

    The writer MINTS an endpoint it cannot resolve (#2552 mint-before-wire), so an
    operator naming one emitted claim and one never-emitted claim IS kept. The probe
    credits the emitted side rather than modelling the mint — under-crediting is the
    honest direction, and the residual is documented at `_operator_endpoints`.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    embed = {
        "points": [{"content": "retention is ninety days", "pointKind": "statement"}],
        "operators": [{"src": "retention is ninety days",
                       "dst": "a claim the model never emitted", "op_type": "IMPL"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["linked"] is True, item


def test_an_operator_naming_an_entity_does_not_connect():
    """An entity is wired through `about_entities`, not through an operator.

    The writer refuses an operator endpoint that names an emitted ENTITY — but only
    through the MINT, which is reached after `_resolve` has already consulted
    `point_ids`/`event_ids`. So the refusal applies to a side that did NOT resolve
    to an emitted claim; the same spelling emitted as a Point as well IS wired, and
    refusing it there would drop an edge the graph carries.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Retention", "kind": "core:other"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement"}],
        "operators": [{"src": "retention is ninety days", "dst": "Retention",
                       "op_type": "IMPL"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["linked"] is False, item

    # the entity spelling is ALSO an emitted claim: the writer resolves it first
    # (`_resolve` -> `point_ids`), so the edge is kept
    both = {**embed,
            "points": embed["points"] + [{"content": "Retention",
                                            "pointKind": "statement"}]}
    item = probe.score(rows, both, 0.45, menu=MENU)["items"][0]
    assert item["linked"] is True, item


def test_the_alias_population_is_disclosed_because_it_raises_the_score():
    """A gold kind reached through an UNDECLARED spelling is a match, and is named.

    It is the one population that RAISES the score by mapping the ladder onto a
    declared kind, so hiding it would let a reader conclude the vocabulary covered
    the row when it did not — the sibling instrument reports it for that reason.
    """
    rows = [_row(1, "A", "we adopted the shipping cadence we agreed last quarter on friday",
                 "`core:rule`")]
    embed = {"entities": [{"name": "Shipping cadence", "kind": "agent-ops:rule"}]}

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert res["alias_gold_kinds"] == {"core:rule -> agent-ops:rule": 1}
    assert res["all"]["alias"] == 1
    # the report carries the alias it resolved — the DATA, not the sentence
    assert "core:rule -> agent-ops:rule" in probe.render("raw", res, "x.md")


def test_an_object_named_by_a_claim_is_connected():
    """An Object is connected when a claim is ABOUT it (#15960 review).

    An entity carries neither `about_entities` nor `slots` — those live on the
    claim that names it — so a per-item read reported every Object as unlinked even
    when a recovered Point was explicitly about it. That is the product's most
    common Object linkage, and the end-goal numerator under-reported it.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Release gate", "kind": "agent-ops:rule",
                      "lifecycle": "created"}],
        "points": [{"content": "a second approval is needed", "pointKind": "statement",
                    "about_entities": ["Release gate"]}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["bucket"] == "entity", item
    assert item["linked"] is True, item

    # ⛔ but `slots.event` is event-as-CONTENT: nothing resolves it against emitted
    # entities (`_SLOT_ENTITY_ROLES` is subject/object, #11021), so a held surface
    # name there is NOT a reference to the Object and must not connect it.
    by_event_slot = {"entities": embed["entities"],
                     "points": [{"content": "a second approval is needed",
                                 "pointKind": "statement",
                                 "slots": {"event": [{"name": "Release gate"}]}}]}
    item = probe.score(rows, by_event_slot, 0.45, menu=MENU)["items"][0]
    assert item["bucket"] == "entity" and item["linked"] is False, item


def test_the_preexisting_link_paths_still_count():
    """`about_entities` and a BOUND slot remain connectivity (#15960 is additive).

    Expressed through `score()` — the probe's OUTPUT — rather than against a private
    helper: that helper has moved its call shape on each of the last commits, so
    pinning it constrains a signature that is legitimately changing rather than a
    behaviour (AGENTS.md, "Tests prove the product works").

    ⛔ Both references must be ones the WRITE PATH actually creates: the entity must
    be EMITTED (Layer 1 compares the name against `payload.entities`), and the slot
    must pass `bind_point_subjects` — a §5 Subject kind for the `subject` role and a
    confidence that BINDS (`decide_binding`, default tau_hi 0.7). The negative halves
    live in `test_a_reference_the_writer_refuses_is_not_connectivity`.

    ⛔ The two arms use DIFFERENT entity kinds on purpose: `about_entities` is the
    topic channel, which the writer SKIPS for a §5 Subject kind (the binder owns that
    edge), so `core:team` is reachable through a slot and `core:target` through
    `about_entities` — crediting either on the other route is an over-count.
    """
    row = _row(1, "A", "retention is ninety days", "`agent-ops:rule`")
    cases = (
        # the topic channel: a non-Subject Object named by the claim
        ({"about_entities": ["Retention"]},
         {"name": "Retention", "kind": "core:target"}),
        # the binder: a Subject-kind entity reached through a BOUND subject slot
        ({"slots": {"subject": [{"name": "Retention", "kind": "core:team",
                                    "confidence": 0.9}]}},
         {"name": "Retention", "kind": "core:team"}),
    )
    for extra, entity in cases:
        item = {"content": "retention is ninety days", "pointKind": "statement", **extra}
        res = probe.score([row], {"entities": [entity], "points": [item]}, 0.45, menu=MENU)
        assert res["items"][0]["matched"], (extra, res["items"][0])
        assert res["items"][0]["linked"] is True, (extra, res["items"][0])
        assert res["dangling_entity_refs"] == [] and res["unbound_refs"] == [], res


@pytest.mark.parametrize("slot_kind, linked", [
    ("apiSpec", False), ("other:apiSpec", False), ("dev:apiSpec", True),
])
def test_event_slot_connectivity_preserves_pack_namespace(slot_kind, linked):
    """A bare kind can pass payload validation but still fail the binder."""
    row = _row(1, "B", "we decided to freeze the schema", "`core:decision`")
    result = probe.score([row], {
        "entities": [{"name": "Payments API", "kind": "dev:apiSpec"}],
        "events": [{"content": "we decided to freeze the schema", "eventKind": "core:decision",
                    "slots": {"object": [{"name": "Payments API", "kind": slot_kind,
                                          "confidence": 0.9}]}}],
    }, 0.45, menu=MENU)
    item, = result["items"]
    assert item["bucket"] == "event" and item["linked"] is linked
    assert bool(result["unbound_refs"]) is not linked


@pytest.mark.parametrize("kind, slot, loose", [
    ("core:naturalPerson", True, False),
    ("core:naturalPerson", False, True),
    ("core:naturalPerson", True, True),
    ("core:Project", False, True),
])
def test_event_object_slot_cannot_bind_the_pre_redirect_kind(kind, slot, loose):
    content = "We agreed to freeze the schema"
    entity = {"name": "acme/repo", "kind": kind}
    event = {"content": content, "eventKind": "decision"}
    if loose:
        event["about_entities"] = [entity["name"]]
    if slot:
        event["slots"] = {"object": [{**entity, "confidence": 0.9}]}
    result = probe.score([_row(1, "B", content, "`core:decision`")], {
        "entities": [entity], "events": [event],
    }, 0.45, menu=MENU)
    item, = result["items"]
    assert item["bucket"] == "event" and item["linked"] is loose
    if slot:
        refusal, = result["unbound_refs"]
        assert "acme/repo" in refusal and "kind_mismatch" in refusal
    else:
        assert not result["unbound_refs"]


@pytest.mark.parametrize("slot, loose, conflicting", [
    (True, False, True), (False, True, True), (True, True, True), (True, True, False),
])
def test_event_topics_do_not_credit_held_classifications(slot, loose, conflicting):
    content = "We agreed to freeze the schema"
    entity = {"name": "Atlas", "kind": "core:plan"}
    entities = [entity]
    if conflicting:
        entities.append({"name": "Atlas", "kind": "core:Project"})
    event = {"content": content, "eventKind": "decision"}
    if loose:
        event["about_entities"] = ["Atlas"]
    if slot:
        event["slots"] = {"object": [{**entity, "confidence": 0.9}]}
    result = probe.score([_row(1, "B", content, "`core:decision`")], {
        "entities": entities, "events": [event],
    }, 0.45, menu=MENU)
    item, = result["items"]
    assert item["bucket"] == "event"
    assert item["linked"] is (not conflicting)
    assert not result["dangling_entity_refs"]
    if conflicting and loose:
        assert "Atlas (kind_conflict: classification held)" in result["unbound_refs"]


@pytest.mark.parametrize(("emitted", "actor", "linked"), [
    ("pm:issue", "dev:issue", False),
    ("core:workflow", "product-strategy:workflow", False),
    ("workflow", "core:workflow", True),
    ("dev:issue", "dev:issue", True),
])
def test_object_actor_requires_a_compatible_emitted_kind(emitted, actor, linked):
    row = _row(1, "A", "retention is ninety days", "`core:statement`")
    ref = {"name": "Retention", "kind": actor, "confidence": 0.9}
    point = {"content": "retention is ninety days", "pointKind": "statement",
             "slots": {"subject": [ref]}}
    result = probe.score([row], {"entities": [{"name": "Retention", "kind": emitted}],
                                 "points": [point]}, 0.45, menu=MENU)
    assert result["items"][0]["matched"]
    assert result["items"][0]["linked"] is linked
    assert bool(result["unbound_refs"]) is not linked


def test_a_reference_the_writer_refuses_is_not_connectivity():
    """A reference must be the one the WRITE PATH creates, or it is not an edge.

    Four arms, each measured on the writer, and the two failure MODES are reported
    separately because they are not the same event:

    * `about_entities` — Layer 1 compares the entry RAW against the emitted entity
      names (the extractor strips the entity name, not the reference), so an unknown
      name, a case variant AND a padded spelling all refuse the WHOLE session
      (`sdk.commit_session` folds `not l1.ok` into `ok=False` without POSTing);
    * a slot reference resolves by ``(name, bare kind)`` and then past
      `bind_point_subjects` — a `subject` whose kind is not a §5 Subject kind, a
      confidence that does not BIND, or a name/kind no entity carries. Those are
      DROPPED by `_resolve_slot_refs`/the binder: the session commits and the row
      just loses the edge, so they are `unbound_refs`, never `dangling_entity_refs`;
    * `slots.event` is event-as-content, outside the topic binder (#1417).
    * a non-string `about_entities` entry is FILTERED by the extractor before the
      payload, so it refuses nothing and credits nothing.
    """
    row = _row(1, "A", "retention is ninety days", "`agent-ops:rule`")
    emitted = {"entities": [{"name": "Retention", "kind": "core:target"}]}
    point = {"content": "retention is ninety days", "pointKind": "statement"}

    # ── session REFUSALS: `about_entities` Layer 1 cannot resolve ────────────────
    for entry in ("Retention policy", "retention", "Retention  policy", "Retention "):
        res = probe.score([row], {**emitted, "points": [{**point, "about_entities": [entry]}]},
                          0.45, menu=MENU)
        assert res["items"][0]["matched"] and res["items"][0]["linked"] is False, \
            (entry, res["items"][0])
        assert res["dangling_entity_refs"] == [entry], (entry, res)
        assert res["unbound_refs"] == [], (entry, res)

    actor = {"name": "Retention", "kind": "core:target", "confidence": 0.9}
    recovered = probe.score([row], {**emitted, "points": [
        {**point, "slots": {"subject": [actor]}}]}, 0.45, menu=MENU)
    assert recovered["items"][0]["linked"] and not recovered["unbound_refs"]

    # ── DROPPED refs: the session commits, the row just loses the edge ──────────
    dropped = (
        # no emitted entity by that name
        {"slots": {"object": [{"name": "Retention policy", "kind": "core:target",
                               "confidence": 0.9}]}},
        # kind disagrees with the emitted entity's
        {"slots": {"object": [{"name": "Retention", "kind": "core:other",
                               "confidence": 0.9}]}},
        # Correcting the actor's role cannot raise its confidence.
        {"slots": {"subject": [{"name": "Retention", "kind": "core:target",
                                "confidence": 0.2}]}},
        # a confidence that does not BIND (`decide_binding` tau_hi)
        {"slots": {"object": [{"name": "Retention", "kind": "core:target",
                               "confidence": 0.2}]}},
        # no confidence at all → fail-closed
        {"slots": {"object": [{"name": "Retention", "kind": "core:target"}]}},
        # a non-string about_entities entry is FILTERED before the payload
        {"about_entities": [{"name": "Retention"}]},
    )
    for extra in dropped:
        res = probe.score([row], {**emitted, "points": [{**point, **extra}]}, 0.45, menu=MENU)
        assert res["items"][0]["matched"] and res["items"][0]["linked"] is False, \
            (extra, res["items"][0])
        assert res["unbound_refs"], (extra, res)
        assert res["dangling_entity_refs"] == [], (extra, res)

    # the diagnostic must name WHY a slot buys nothing — "names no emitted entity" is
    # false for a kind or confidence refusal, and it sends a reader to the wrong code
    mismatched = {"slots": {"object": [{"name": "Retention", "kind": "core:other",
                                        "confidence": 0.9}]}}
    res = probe.score([row], {**emitted, "points": [{**point, **mismatched}]}, 0.45, menu=MENU)
    assert res["unbound_refs"] == [
        "Retention [other] (slot does not resolve against emitted entities)"], res

    # The event role cannot name an entity.
    # ⛔ Each fixture names an emitted ENTITY — the only shape that discriminates:
    # a `slots.event` naming an *event* resolves to nothing under either reading.
    bound_ref = {"name": "Retention", "kind": "core:team", "confidence": 0.9}
    far_entity = {"entities": [{"name": "Retention", "kind": "core:team"}]}
    for ev in ({}, {"events": [{"content": "we froze the schema",
                                "eventKind": "core:decision"}]}):
        res = probe.score([row], {**far_entity,
                                  "points": [{**point, "slots": {"event": [bound_ref]}}], **ev},
                          0.45, menu=MENU)
        assert res["items"][0]["linked"] is False, (ev, res["items"][0])
    # An Event can carry a gated Subject topic.
    res = probe.score([row], {**far_entity,
                              "events": [{"content": "retention is ninety days",
                                          "eventKind": "core:decision",
                                          "slots": {"subject": [bound_ref]}}]},
                      0.45, menu=MENU)
    assert res["items"][0]["bucket"] == "event" and res["items"][0]["linked"] is True, \
        res["items"][0]
    # …and an EVENT slot naming NO emitted entity is DISCLOSED like a Point's, because
    # `_resolve_slot_refs` filters event slots too
    res = probe.score([row], {**far_entity,
                              "events": [{"content": "retention is ninety days",
                                          "eventKind": "core:decision",
                                          "slots": {"object": [{"name": "Ghost gate",
                                                                "kind": "core:target",
                                                                "confidence": 0.9}]}}]},
                      0.45, menu=MENU)
    assert res["unbound_refs"] and "Ghost gate" in res["unbound_refs"][0], res

    # ── a refused SESSION blocks every other route on that row ──────────────────
    # The row is not "one route short": Layer 1 refuses the session, so the operator
    # edge it also carries is not written either.
    wired = {"entities": [{"name": "Retention", "kind": "core:target"}],
             "points": [{**point, "about_entities": ["Ghost gate"]}],
             "operators": [{"src": "retention is ninety days",
                            "dst": "the schema freeze", "op_type": "IMPL"}]}
    res = probe.score([row], wired, 0.45, menu=MENU)
    assert res["items"][0]["matched"] and res["items"][0]["linked"] is False, \
        res["items"][0]
    assert res["dangling_entity_refs"] == ["Ghost gate"], res

    # ── both disclosures reach the REPORT, and they stay in separate modes.
    # Asserted on the ref each list carries and on the two lists being disjoint —
    # NOT on the rendered sentences: a prose pin's only repair on a copy edit is
    # re-pinning the string (`AGENTS.md`, "the code IS the design").
    refused = probe.score([row], {**emitted,
                                  "points": [{**point, "about_entities": ["Ghost gate"]}]},
                          0.45, menu=MENU)
    lost = probe.score([row], {**emitted,
                               "points": [{**point,
                                           "slots": {"object": [{"name": "Retention",
                                                                 "kind": "core:other",
                                                                 "confidence": 0.9}]}}]},
                       0.45, menu=MENU)
    assert refused["dangling_entity_refs"] == ["Ghost gate"], refused
    assert refused["unbound_refs"] == [], refused
    assert lost["dangling_entity_refs"] == [] and lost["unbound_refs"], lost
    # …and each one's own ref is what its report line is built from
    assert "Ghost gate" in probe.render("narrative", refused, "synthetic")


def test_refused_slot_reports_corrected_spelling_without_changing_emission():
    entity = {"name": "Acme Corp", "kind": "core:workflow"}
    ref = dict(entity, confidence=0.2)
    point = {"content": "Acme Corp will ship the plan", "slots": {"object": [ref]}}
    emission = {"entities": [entity, dict(entity, name="Acme CORP")], "points": [point]}
    result = probe.score([], emission, 0.45, menu=MENU)
    assert result["unbound_refs"] == ["Acme CORP [core:workflow] (confidence does not bind)"]
    assert ref["name"] == "Acme Corp"


def test_event_slot_resolution_reports_a_stored_namespace_mismatch():
    ref = {"name": "Retention", "kind": "product-strategy:workflow", "confidence": 0.9}
    event = {"content": "retention is ninety days", "eventKind": "core:decision",
             "slots": {"object": [ref]}}
    row = _row(1, "A", event["content"], event["eventKind"])
    result = probe.score([row], {"events": [event], "entities": [
        {"name": "Retention", "kind": "core:workflow"}]}, 0.45, menu=MENU)
    assert result["items"][0]["matched"] and not result["items"][0]["linked"]
    refusal, = result["unbound_refs"]
    assert "Retention" in refusal and "kind_mismatch" in refusal


@pytest.mark.parametrize("guard,kinds,slot_kind,binds", [
    ("error", ["core:workflow"], "core:workflow", True),
    ("redirect", ["core:workflow"], "core:workflow", False),
    ("normal", ["core:workflow", "core:other"], "core:workflow", True),
    ("normal", ["core:workflow", "core:tool", "product-strategy:workflow"],
     "product-strategy:workflow", False),
])
def test_slot_credit_follows_landed_kind(monkeypatch, guard, kinds, slot_kind, binds):
    from tortoise import kind_guards

    def resolve(name, layer, kind, **kwargs):
        if guard == "error":
            raise ValueError("guard unavailable")
        return kind_guards.GuardDecision(kind_guards.GuardOutcome.REDIRECT, layer, "core:tool")

    if guard != "normal":
        monkeypatch.setattr(kind_guards, "resolve", resolve)
    entities = [{"name": "Retention", "kind": kind} for kind in kinds]
    ref = {"name": "Retention", "kind": slot_kind, "confidence": 0.9}
    point = {"content": "retention is ninety days", "slots": {"object": [ref]}}
    row = _row(1, "A", point["content"], "statement")
    result = probe.score([row], {"entities": entities, "points": [point]}, 0.45, menu=MENU)
    assert result["items"][0]["matched"] and result["items"][0]["linked"] is binds
    assert bool(result["unbound_refs"]) is not binds


def test_the_master_list_is_threaded_into_the_slot_cleaning():
    """`score(master=…)` runs the writer's KIND REPAIR, so the slot resolves (#15960).

    `_clean_slots` repairs a slot kind outside the writable vocabulary to
    `_ENTITY_FALLBACK` (`core:other`) before Layer 1 compares it, and it only does
    that when it is given the master list. `main()` passes the real one; a caller
    that passes nothing leaves the kind unrepaired and scores the slot unbound — the
    under-count residual the module states. This pins the THREADING (the vocabulary
    is a synthetic stub, so a pack re-cut cannot redden it).
    """
    row = _row(1, "A", "retention is ninety days", "`agent-ops:rule`")
    master = {"objects": {"core:other": "anything not otherwise typed"}}
    embed = {
        "entities": [{"name": "Retention", "kind": "core:other"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement",
                    "slots": {"object": [{"name": "Retention", "kind": "acme:widget",
                                          "confidence": 0.9}]}}],
    }

    with_master = probe.score([row], embed, 0.45, menu=MENU, master=master)
    assert with_master["items"][0]["linked"] is True, with_master["items"][0]
    assert with_master["unbound_refs"] == [], with_master

    # without the master the kind is not repaired, so the pair does not resolve
    without = probe.score([row], embed, 0.45, menu=MENU)
    assert without["items"][0]["linked"] is False, without["items"][0]
    assert without["unbound_refs"], without


def test_a_carrier_or_a_subject_name_the_write_path_drops_credits_nothing():
    """Shapes where the probe used to credit an edge the graph never receives — or miss one it does.

    Every arm is measured on the writer, and the two failure MODES stay separate:
    a reference Layer 1 cannot resolve refuses the whole SESSION; everything else
    costs an edge and the session still commits.

    * the `about_entities` VALUE is ITERATED by the extractor, so a bare string
      contributes its CHARACTERS and a bare mapping its KEYS — both refused by Layer 1.
      Wrapping them in a one-element list modelled a container the writer never sees;
    * an `about_entities` entry naming a §5 SUBJECT-kind entity buys NO edge: the
      writer skips the topic channel there (`subject_entity_names`) because the binder
      owns that edge and the binder reads `slots` — so a team named by a claim is
      connected only if a subject slot names it too. ⛔ `is_subject_kind` is a RAW
      comparison, so a CASE VARIANT of a subject kind is NOT one and keeps the edge;
    * a reference carried by a carrier whose content is EMPTY credits nothing — the
      writer drops that carrier whole (#9906) — and a carrier whose content is
      falsy-but-PRESENT (`None`, `0`, `False`) is WRITTEN as its coerced text (#5060),
      so its reference must still credit;
    * a reference carried by an INTRA-BATCH DUPLICATE is not a session refusal —
      points AND events dedupe on `_norm(content)` and the duplicate is skipped before
      the payload, so the surviving session commits and the duplicate's refs die.
      Reporting one as `dangling_entity_refs` claimed the graph receives NOTHING when
      it receives the survivor.
    """
    row = _row(1, "A", "The Retention policy is ninety days", "`agent-ops:rule`")
    entity = {"name": "Retention policy", "kind": "core:target"}
    claim = {"content": "retention is ninety days", "pointKind": "statement"}

    def _run(embed):
        return probe.score([row], embed, 0.45, menu=MENU)

    # ── the CONTAINER is what the writer iterates, not a one-element list ───────
    for container in ("Retention policy", {"name": "Retention policy"}):
        res = _run({"entities": [entity],
                    "points": [{**claim, "about_entities": container}]})
        assert res["items"][0]["linked"] is False, (container, res["items"][0])
        assert res["dangling_entity_refs"], (container, res)
        assert res["unbound_refs"] == [], (container, res)

    # ── a SUBJECT-kind name on the topic channel is no edge ────────────────────
    res = _run({"entities": [{"name": "Acme", "kind": "core:team"}],
                "points": [{**claim, "about_entities": ["Acme"]}]})
    assert res["items"][0]["linked"] is False, res["items"][0]
    assert res["dangling_entity_refs"] == [], res
    assert any("subject-kind" in x for x in res["unbound_refs"]), res
    # …and the SAME entity IS connected through a bound subject slot
    res = _run({"entities": [{"name": "Acme", "kind": "core:team"}],
                "points": [{**claim, "slots": {"subject": [
                    {"name": "Acme", "kind": "core:team", "confidence": 0.9}]}}]})
    assert res["items"][0]["linked"] is True, res["items"][0]

    # ── …but a CASE VARIANT is not a Subject kind, so the edge IS created ──────
    for spelled in ("Core:Team", "core:TEAM"):
        res = _run({"entities": [{"name": "Acme", "kind": spelled}],
                    "points": [{**claim, "about_entities": ["Acme"]}]})
        assert res["items"][0]["linked"] is True, (spelled, res["items"][0])
        assert res["unbound_refs"] == [], (spelled, res)

    # ── a carrier the writer DROPS WHOLE credits nothing … ─────────────────────
    res = _run({"entities": [entity],
                "points": [{"content": "", "pointKind": "statement",
                            "about_entities": ["Retention policy"]}]})
    assert res["items"][0]["matched"] and res["items"][0]["linked"] is False, \
        res["items"][0]
    assert res["dangling_entity_refs"] == [], res

    # ── … while a FALSY-but-present content is written as its coerced text ─────
    for falsy in (None, 0, False):
        res = _run({"entities": [entity],
                    "points": [{"content": falsy, "pointKind": "statement",
                                "about_entities": ["Retention policy"]}]})
        assert res["items"][0]["linked"] is True, (falsy, res["items"][0])
        assert res["dangling_entity_refs"] == [], (falsy, res)

    # ── … and a DUPLICATE carrier never turns into a session refusal ───────────
    for section, kind_key in (("points", "pointKind"), ("events", "eventKind")):
        dup = _run({"entities": [entity], section: [
            {"content": "retention is ninety days", kind_key: "statement"},
            {"content": "retention is ninety days", kind_key: "statement",
             "about_entities": ["Ghost gate"]}]})
        assert dup["dangling_entity_refs"] == [], (section, dup)
    # …and the entity a dropped duplicate event named is NOT credited
    dup_event = _run({"entities": [entity], "points": [], "events": [
        {"content": "retention is ninety days", "eventKind": "core:decision"},
        {"content": "retention is ninety days", "eventKind": "core:decision",
         "about_entities": ["Retention policy"]}]})
    assert dup_event["items"][0]["linked"] is False, dup_event["items"][0]


def test_a_refused_slot_does_not_block_the_other_routes():
    """A refused slot costs connectivity ONLY — the row can still be wired (#15960).

    `_resolve_slot_refs` drops an unresolvable slot and `bind_point_subjects` journals
    the ones its kind/confidence gate refuses; neither refuses Layer 1, so a row that
    ALSO carries a kept operator IS connected through it. A reader that sank every
    route on a refused slot would under-count real edges — and this is the arm that
    separates the two refusal MODES the probe reports.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Retention", "kind": "core:target"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement",
                    "slots": {"object": [{"name": "Ghost gate", "kind": "core:target",
                                          "confidence": 0.9}]}}],
        "operators": [{"src": "retention is ninety days",
                       "dst": "a claim the model never emitted", "op_type": "IMPL"}],
    }

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert res["items"][0]["linked"] is True, res["items"][0]
    assert res["dangling_entity_refs"] == [], res
    assert res["unbound_refs"], res

    # An untyped participant cannot authorize a role correction.
    kind_refused = {**embed,
                    "entities": [{"name": "Retention", "kind": "core:other"}],
                    "points": [{"content": "retention is ninety days",
                                "pointKind": "statement",
                                "slots": {"subject": [{"name": "Retention",
                                                       "kind": "core:other",
                                                       "confidence": 0.9}]}}]}
    res = probe.score(rows, kind_refused, 0.45, menu=MENU)
    assert res["items"][0]["linked"] is True, res["items"][0]
    assert any("Subject kind" in x for x in res["unbound_refs"]), res


def test_a_case_variant_reference_does_not_credit_the_entity_either():
    """The ENTITY route compares raw too — folding there is a false PASS (#15960).

    A `about_entities` entry that differs only in case refuses Layer 1 session-wide, so
    the Object it names is not connected either. Folding on both sides of
    `exact & ref_names` scored the Object `linked=True` from a session nothing writes,
    which is the over-count that matters most: it is the epic's headline.
    """
    rows = [_row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Release Gate", "kind": "core:target"}],
        # case variant: refused by Layer 1, which compares the emitted spelling
        "points": [{"content": "a second approval is needed", "pointKind": "statement",
                    "about_entities": ["release gate"]}],
    }

    res = probe.score(rows, embed, 0.45, menu=MENU)

    assert res["items"][0]["bucket"] == "entity", res["items"][0]
    assert res["items"][0]["linked"] is False, res["items"][0]
    assert res["dangling_entity_refs"] == ["release gate"], res


def test_the_slot_confidence_is_read_after_the_writers_coercion():
    """`_clean_slots` coerces confidence BEFORE the gate — `"0.9"`, `1.5`, `True` bind.

    The binder's `decide_binding` is fail-closed on a non-numeric value, so handing it
    the RAW emission value scored a slot the writer binds as unbound: a false zero in
    `linked` (round-3 review). The probe now reads the writer's own cleaning pass.
    """
    row = _row(1, "A", "retention is ninety days", "`agent-ops:rule`")
    entity = {"name": "Retention", "kind": "core:team"}

    for confidence in ("0.9", 1.5, True, 0.9):
        embed = {"entities": [entity],
                 "points": [{"content": "retention is ninety days",
                             "pointKind": "statement",
                             "slots": {"subject": [{"name": "Retention",
                                                    "kind": "core:team",
                                                    "confidence": confidence}]}}]}
        res = probe.score([row], embed, 0.45, menu=MENU)
        assert res["items"][0]["linked"] is True, (confidence, res["items"][0])
        assert res["unbound_refs"] == [], (confidence, res)

    # ⛔ the writer keys an entity on `kind` ONLY: an entity carrying `objectKind` but no
    # `kind` is keyed `core:other`, so a slot naming its `objectKind` does NOT resolve.
    # Reading `objectKind` here would credit a slot the writer drops.
    object_kind_only = {"entities": [{"name": "Retention", "objectKind": "core:team"}],
                        "points": [{"content": "retention is ninety days",
                                    "pointKind": "statement",
                                    "slots": {"subject": [{"name": "Retention",
                                                           "kind": "core:team",
                                                           "confidence": 0.9}]}}]}
    res = probe.score([row], object_kind_only, 0.45, menu=MENU)
    assert res["items"][0]["linked"] is False, res["items"][0]
    assert res["unbound_refs"], res

    # …and an emitted entity with NO kind defaults to `core:other` before the key set,
    # so a slot naming `core:other` resolves against it
    embed = {"entities": [{"name": "Retention"}],
             "points": [{"content": "retention is ninety days", "pointKind": "statement",
                         "slots": {"object": [{"name": "Retention",
                                               "kind": "core:other",
                                               "confidence": 0.9}]}}]}
    res = probe.score([row], embed, 0.45, menu=MENU)
    assert res["items"][0]["linked"] is True, res["items"][0]
    assert res["unbound_refs"] == [], res


def test_the_operator_identity_is_the_writers_own_fold():
    """`_fold` is `extractor_v2._norm` — `.lower()`, NOT `.casefold()` (#15960 review).

    Both miss the same spellings, but `casefold` folds WIDER: `"straße".casefold() ==
    "strasse".casefold()` while the writer's `lower()` keeps them distinct nodes. The
    operator leg's entity guard reads the fold, so a casefold here silently skips an
    operator the writer keeps — the under-count this probe exists to remove.

    Discriminator: the operator's `src` names only an ENTITY (so the guard decides
    it) and its `dst` names an emitted Point. Under `lower()` the guard does not fire
    and the point is wired; under `casefold()` it folds to the emitted entity, the
    operator is dropped, and the point scores unlinked.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "Straße AG", "kind": "core:target"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement"}],
        "operators": [{"src": "STRASSE AG", "dst": "retention is ninety days",
                       "op_type": "IMPL"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["matched"] and item["bucket"] == "point", item
    assert item["linked"] is True, item


def test_an_operator_the_writer_never_receives_does_not_connect():
    """Only the operator fields and mechanisms the writer reads can connect (#15960).

    `extractor_v2.py` upper-cases `op_type` and drops anything outside
    `IMPL|NAND|COHERENCE|MITIGATES` before resolving an endpoint, and it reads only
    `src`/`dst` — `premises`/`conclusion`/`targets` appear nowhere in that path. A
    reader that accepts them reports an edge the graph never receives.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    points = [{"content": "retention is ninety days", "pointKind": "statement"},
              {"content": "the schema freeze", "pointKind": "statement"}]

    for operator in (
        {"src": "retention is ninety days", "dst": "the schema freeze"},            # no op_type
        {"src": "retention is ninety days", "dst": "the schema freeze", "op_type": "SUPPORTS"},
        {"src": "retention is ninety days", "dst": "the schema freeze", "op_type": None},
        # the aliases the writer does not read
        {"premises": "retention is ninety days", "conclusion": "the schema freeze",
         "op_type": "IMPL"},
        {"premises": ["retention is ninety days"], "targets": ["the schema freeze"],
         "op_type": "IMPL"},
    ):
        item = probe.score(rows, {"points": points, "operators": [operator]},
                           0.45, menu=MENU)["items"][0]
        assert item["matched"], (operator, item)
        assert item["linked"] is False, (operator, item)

    # ⛔ a BARE TRIPLE where a list was asked for is a RELATIONS-only recovery. The
    # pipeline reads `operators` as a sequence and skips every non-dict entry, so the
    # single mapping yields no operator at all and nothing is wired.
    item = probe.score(rows, {"points": points,
                              "operators": {"src": "retention is ninety days",
                                            "dst": "the schema freeze",
                                            "op_type": "IMPL"}},
                       0.45, menu=MENU)["items"][0]
    assert item["matched"] and item["linked"] is False, item


def test_a_mitigates_target_pair_follows_the_writers_drop_and_mint_arms():
    """The MITIGATES target pair decides what the WRITER does, and the probe matches.

    * ABSENT pair — nothing to mint, so `_mitigation_target_warning` returns the
      drop for `not (t_src and t_dst)` and the pass `continue`s before the payload
      append: the whole operator goes, its own edge included.
    * TWO SIDES THAT NAME ONE NODE — a resolved self-pair, or ONE repeated spelling
      the emission never produced (it mints one node, then finds `t_src == t_dst`).
      Dropped too, so nothing it names wires. The repeated spelling is decidable on
      the RAW text only: both sides resolve to nothing.
    * A SIDE NAMING AN EMITTED ENTITY that resolves to no claim — it cannot be
      minted, so the pair never materialises and the whole operator goes.
    * PRESENT but UNRESOLVABLE pair — ⛔ NOT a drop: the #2552 mint pre-pass
      (`extractor_v2.py:14124-14147`) materializes the target_edge endpoints as
      statement Points BEFORE that check, so the operator and its own `src`→`dst`
      edge are KEPT. Treating it as a drop scored the mitigation — and the claim
      it mitigates — as unlinked, an under-count in the direction this probe exists
      to remove.
    """
    rows = [_row(1, "A", "retention is ninety days", "`agent-ops:rule`")]
    points = [{"content": "retention is ninety days", "pointKind": "statement"},
              {"content": "the schema freeze", "pointKind": "statement"}]
    base = {"src": "retention is ninety days", "dst": "the schema freeze",
            "op_type": "MITIGATES"}

    for operator in (
        # no target pair at all — nothing to mint, the operator is dropped
        dict(base),
        # a target pair that resolves to ONE node on both sides — dropped
        {**base, "target_edge": {"src": "retention is ninety days",
                                 "dst": "retention is ninety days", "op_type": "IMPL"}},
        # ONE repeated spelling the emission never produced: it mints ONE node, so
        # the writer finds t_src == t_dst and drops the operator. Decidable on the
        # RAW text only — both sides resolve to nothing.
        {**base, "target_edge": {"src": "ghost one", "dst": "Ghost  One",
                                 "op_type": "IMPL"}},
        # a side naming an emitted ENTITY that resolves to no claim cannot be
        # minted, so the pair never materialises and the whole operator goes
        {**base, "target_edge": {"src": "Retention", "dst": "ghost two",
                                 "op_type": "IMPL"}},
    ):
        item = probe.score(rows, {"points": points, "operators": [operator],
                                  "entities": [{"name": "Retention", "kind": "core:other"}]},
                           0.45, menu=MENU)["items"][0]
        assert item["matched"], (operator, item)
        assert item["linked"] is False, (operator, item)

    # the SAME collapse applies to the operator's OWN endpoints: two unresolved
    # spellings that fold together mint ONE node, so the writer sees a self-edge and
    # drops the operator — its resolvable target pair must not then be credited.
    folded_self = {**base, "src": "ghost claim", "dst": "Ghost  Claim",
                   "target_edge": {"src": "retention is ninety days",
                                   "dst": "the schema freeze", "op_type": "IMPL"}}
    item = probe.score(rows, {"points": points, "operators": [folded_self]},
                       0.45, menu=MENU)["items"][0]
    assert item["linked"] is False, item

    # ...but a pair naming nothing this emission produced is MINTED, so it is kept
    minted = {**base, "target_edge": {"src": "ghost one", "dst": "ghost two",
                                       "op_type": "IMPL"}}
    item = probe.score(rows, {"points": points, "operators": [minted]},
                       0.45, menu=MENU)["items"][0]
    assert item["matched"] and item["linked"] is True, item


def test_connectivity_is_scoped_to_the_bucket_the_edge_actually_reaches():
    """An operator wires ONE node per id space, so a name match is not an edge.

    The writer resolves operators bucket-ORDERED (`point_ids` before `event_ids`)
    and the two id spaces are distinct (`_content_id("pt", …)` vs
    `_content_id("ev", …)`). Dual emission — the typed Event plus a `statement`
    point paraphrasing it — is the NORMAL case here, so crediting an Event because
    a Point of the same text is wired would inflate `matched_and_linked`, the
    epic's end-goal number. The event-only control keeps the fix from becoming an
    over-correction, and the last arm pins the MITIGATES target pair's FOLD
    self-test, which the writer also drops.
    """
    text = "we decided to freeze the schema"
    row = _row(1, "A", text, "`core:decision`")
    wired_by_a_point = {
        "points": [{"content": text, "pointKind": "statement"}],
        "events": [{"content": text, "eventKind": "core:decision"}],
        "operators": [{"src": text, "dst": "something else", "op_type": "IMPL"}],
    }
    item = probe.score([row], wired_by_a_point, 0.45, menu=MENU)["items"][0]
    assert item["bucket"] == "event" and item["linked"] is False, item

    # control: the same text wired as an EVENT does connect the Event
    wired_by_an_event = {
        "points": [{"content": "something else", "pointKind": "statement"}],
        "events": [{"content": text, "eventKind": "core:decision"}],
        "operators": [{"src": text, "dst": "something else", "op_type": "IMPL"}],
    }
    item = probe.score([row], wired_by_an_event, 0.45, menu=MENU)["items"][0]
    assert item["bucket"] == "event" and item["linked"] is True, item

    # a MITIGATES target pair whose two sides are fold-equal spellings is ONE node,
    # so the writer never gets a target edge and drops the whole operator
    mit_row = _row(2, "A", "retention is ninety days", "`agent-ops:rule`")
    mit = {
        "points": [{"content": "retention is ninety days", "pointKind": "statement"},
                   {"content": "RETENTION  IS NINETY DAYS", "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"}],
        "operators": [{"src": "the schema freeze", "dst": "at risk", "op_type": "MITIGATES",
                       "target_edge": {"src": "retention is ninety days",
                                       "dst": "RETENTION  IS NINETY DAYS",
                                       "op_type": "IMPL"}}],
    }
    item = probe.score([mit_row], mit, 0.45, menu=MENU)["items"][0]
    assert item["matched"] and item["linked"] is False, item

    # ⛔ and a HALF-absent pair drops the operator too — the writer's test is
    # `not (t_src and t_dst)`, so ONE missing side is enough. A pair with a resolved
    # `src` and no `dst` must not credit that side (`or` vs `and` on the absent test
    # is otherwise invisible, and it is the over-count direction).
    # The ROW is the point the target pair NAMES, so a credited half-pair shows up as
    # `linked=True` here; a row the pair does not name cannot discriminate `or`/`and`.
    pair_row = _row(3, "A", "the schema freeze", "`agent-ops:rule`")
    for half in ({"src": "the schema freeze"}, {"dst": "the schema freeze"}):
        mit_half = {"points": mit["points"],
                    "operators": [{"src": "the schema freeze", "dst": "at risk",
                                   "op_type": "MITIGATES", "target_edge": half}]}
        item = probe.score([pair_row], mit_half, 0.45, menu=MENU)["items"][0]
        assert item["matched"] and item["linked"] is False, (half, item)


def test_a_case_distinct_object_the_edge_does_not_touch_is_not_linked():
    """A kept relation names its endpoints EXACTLY (#15960 review).

    `apple` and `APPLE` are two Objects, so an edge from `apple` does not touch
    `APPLE`. Folding the endpoint set would credit `APPLE` with connectivity the
    writer never gave it — the false-PASS direction.
    """
    rows = [_row(1, "A", "apple", "`agent-ops:rule`")]
    embed = {
        "entities": [{"name": "apple", "kind": "core:other"},
                     {"name": "APPLE", "kind": "agent-ops:rule"},
                     {"name": "Zeta gate", "kind": "core:other"}],
        "relations": [{"src": "apple", "dst": "Zeta gate", "predicate": "dependsOn"}],
    }

    item = probe.score(rows, embed, 0.45, menu=MENU)["items"][0]

    assert item["bucket"] == "entity" and item["linked"] is False, item


def test_a_case_only_edge_is_a_real_edge_not_a_self_edge():
    """Two Objects differing only in CASE are distinct, so their edge is real.

    `execute_embed` dedupes on `(name, kind)`, so `apple` and `APPLE` are two
    nodes; the writer therefore tests self-relation on RESOLVED names, and a raw
    fold test is recorded there as explicitly wrong (`tortoise/extractor_v2.py`).
    A case-folded test would drop this edge and withdraw it from BOTH endpoints,
    so a correctly-connected row scored as an unlinked bare fact — the same
    false-negative class this PR exists to remove.
    """
    row = _row(1, "A", "apple", "`agent-ops:rule`")
    embed = {"entities": [{"name": "apple", "kind": "agent-ops:rule"},
                          {"name": "APPLE", "kind": "agent-ops:rule"}],
             "relations": [{"src": "apple", "dst": "APPLE", "predicate": "related"}]}

    item = probe.score([row], embed, 0.45, menu=MENU)["items"][0]

    assert item["matched"], item
    assert item["bucket"] == "entity", item
    assert item["linked"] is True, item


def test_the_raw_arm_keeps_every_relation_it_emitted(monkeypatch, tmp_path):
    """The `raw` arm's merge must name `relations`, or the edges die before scoring.

    The arm pieces a document by length and merges each piece's emit list. A
    section the merge dict does not name is silently dropped from EVERY piece —
    so the arm was scored on a graph whose relations had already been thrown
    away, and no per-row connectivity could be attributable to relations at all.
    """
    from tortoise import extractor_v2 as v2

    calls: list[str] = []
    # a contract-shaped emit: entities carry `name`/`kind`/`note`, and the edge is
    # between TWO different names (the write path drops a self-relation).
    note = "the release gate requires a second approval"

    def fake_run_s2(model, story, master=None, **kwargs):
        calls.append(story)
        return {
            "entities": [
                {"name": "Release gate", "kind": "agent-ops:rule", "note": note},
                {"name": "Shipping cadence", "kind": "agent-ops:rule"},
            ],
            "events": [],
            "points": [],
            "relations": [{"src": "Release gate", "dst": "Shipping cadence",
                           "predicate": "dependsOn"}],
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
    assert res["emitted_entities"] == 2
    # ⛔ ONE per unique `(name, kind)`, not one per PIECE: the raw arm extends
    # `entities` once per piece, and `execute_embed` dedupes on `(name, kind)`
    # (`key = (name, kind); if key in seen_entities: continue`), so the graph receives
    # the two Objects once each. Counting per piece said "6 entities" where the writer
    # writes 2 — the over-count this assertion used to PIN (round-10 review).
    # and the relation is what makes the recovered row connected
    first = next(r for r in res["items"] if r["id"] == 1)
    assert first["matched"] and first["linked"], first
    assert first["bucket"] == "entity", first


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


def test_dangling_about_entities_does_not_credit_connectivity():
    """P1 regression: a reference the write path cannot resolve is not connectivity.

    Ordinary shape of the bug — a Point whose `about_entities` names an Object the
    emission never produced. Layer 1 refuses it and the capture POSTs nothing, so
    every row of that session is unwritten; counting the row as `linked` reports
    the opposite of what the graph receives.
    """
    rows = [{"id": 1, "lane": "A", "kind": "`core:statement`",
             "text": "The retry budget resets every 24 hours."}]
    embed = {
        "points": [{"content": "The retry budget resets every 24 hours.",
                    "pointKind": "statement",
                    "about_entities": ["GhostService"]}],
        "entities": [{"name": "RealService", "objectKind": "core:system"}],
        "events": [],
        "relations": [],
        "operators": [],
    }
    res = probe.score(rows, embed, threshold=0.35)
    assert res["all"]["matched"] == 1
    assert res["all"]["linked"] == 0
    assert res["all"]["matched_and_linked"] == 0
    assert res["dangling_entity_refs"] == ["GhostService"], res


def test_mapping_shaped_non_relation_sections_rejected_by_matcher_and_referenced():
    """P2 regression: a mapping section is ZERO items, not its values.

    The writer iterates `entities`/`points`/`events` as a sequence and skips every
    non-dict entry, so a mapping section commits nothing; only `relations` recovers
    the mistype (`_relation_candidates`). Reading it tolerantly here credited items
    the graph never receives.
    """
    rows = [{"id": 1, "lane": "A", "kind": "`core:statement`",
             "text": "Our Q4 target is 40 restaurant accounts by December."}]
    embed = {
        "points": {"p1": {"content": "Our Q4 target is 40 restaurant accounts by December.",
                          "pointKind": "statement",
                          "about_entities": ["Acme"]}},
        "entities": [{"name": "Acme", "objectKind": "core:system"}],
        "events": {},
        "relations": [],
        "operators": [],
    }
    res = probe.score(rows, embed, threshold=0.35)
    assert res["emitted_points"] == 0
    assert res["all"]["matched"] == 0
    assert res["all"]["linked"] == 0
    # ⛔ no private-helper assertion here: `_referenced_names` was deleted with the
    # refactor (dead code), and a pin on the replacement's NAME would be the shape
    # pin AGENTS.md refuses. `matched`/`linked` on the OUTPUT is the behaviour.


def test_the_population_the_credit_path_reads_is_the_one_the_writer_writes():
    """Six arms where credit, disclosure and the COUNTS must follow the write path.

    Each was reproduced against `execute_embed` / `sdk.commit_session`, and each one
    reddens if its fix is reverted — the point of pinning them on the OUTPUT rather
    than on the helper that implements them.

    * a #10360-REFUSED point must not occupy the dedupe key (the writer registers
      `point_ids` at the END of its loop body), so a later same-content point is still
      written and the row still credits;
    * an ENTITY carries no `about_entities` in the payload (`execute_embed` builds
      `{name, kind, passes_frequency_gate}`) and Layer 1 reads the field only on points
      and events — so an entity's own entry can neither buy nor refuse anything;
    * an Event can carry an Object topic through `about_entities` (#8653).
    * the binder's target lookup is LABEL-scoped (`_ROLE_TARGET` → `(n:{label})`), so an
      `object` slot naming a Subject-kind entity cannot bind;
    * a guard REDIRECT changes the landed label, so a redirect-away-from-subject name
      keeps its topic-channel edge (and must not be disclosed as binder-owned);
    * the three `emitted_*` counts are the same population as the rows.
    """
    row = _row(1, "A", "The p95 hit 4.0 seconds", "`agent-ops:rule`")

    # ── a refused point does not claim the dedupe key ─────────────────────────
    survivor = probe.score([row], {"points": [
        {"content": "The p95 hit 4.0 seconds", "quote": "The p95 hit 5.5 seconds",
         "pointKind": "statement"},
        {"content": "The p95 hit 4.0 seconds", "quote": "The p95 hit 4.0 seconds",
         "pointKind": "statement"}]}, 0.45, menu=MENU)
    assert survivor["items"][0]["matched"] is True, survivor["items"][0]
    assert survivor["emitted_points"] == 1, survivor

    # ── an ENTITY's own about_entities neither buys nor refuses ───────────────
    gate_row = _row(2, "A", "Release Gate governs Approvals", "`core:target`")
    ent_about = probe.score([gate_row], {
        "entities": [{"name": "Release Gate", "kind": "core:target",
                      "about_entities": ["Ghost gate"]},
                     {"name": "Approval Policy", "kind": "core:policy"}],
        "relations": [{"src": "Release Gate", "dst": "Approval Policy",
                       "predicate": "dependsOn"}]}, 0.45, menu=MENU)
    assert ent_about["dangling_entity_refs"] == [], ent_about
    assert ent_about["items"][0]["linked"] is True, ent_about["items"][0]

    # A resolved Object topic connects the Event.
    ev_row = _row(3, "A", "the freeze was approved", "`core:decision`")
    freeze_row = _row(4, "A", "Freeze", "`core:target`")
    ev = probe.score([ev_row, freeze_row], {
        "entities": [{"name": "Freeze", "kind": "core:target"}],
        "events": [{"content": "the freeze was approved", "eventKind": "core:decision",
                    "about_entities": ["Freeze"]},
                   {"content": "another claim entirely", "eventKind": "core:decision",
                    "about_entities": ["Ghost gate"]}]}, 0.45, menu=MENU)
    assert ev["items"][0]["linked"] is True, ev["items"][0]
    assert ev["items"][1]["bucket"] == "entity" and ev["items"][1]["linked"] is True
    assert not any("Freeze" in x for x in ev["unbound_refs"]), ev
    # …and the unresolvable one is a SESSION refusal, not also an unbound ref
    assert ev["dangling_entity_refs"] == ["Ghost gate"], ev
    assert not any("Ghost gate" in x for x in ev["unbound_refs"]), ev

    # ── an `object` slot naming a Subject-kind entity cannot bind ─────────────
    obj_row = _row(4, "A", "acme ships widgets", "`agent-ops:rule`")
    obj = probe.score([obj_row], {"entities": [{"name": "Acme", "kind": "core:team"}],
                                  "points": [{"content": "acme ships widgets",
                                              "pointKind": "statement",
                                              "slots": {"object": [
                                                  {"name": "Acme", "kind": "core:team",
                                                   "confidence": 0.9}]}}]},
                      0.45, menu=MENU)
    assert obj["items"][0]["linked"] is False, obj["items"][0]
    assert any(":Subject node" in x for x in obj["unbound_refs"]), obj

    # ── a guard REDIRECT away from the subject label keeps the edge ───────────
    # `acme/repo` declared `core:naturalPerson` LANDs as an Object (`core:Project`),
    # so `subject_entity_names` discards it and the topic channel does write the edge.
    red_row = _row(5, "A", "acme/repo ships retention", "`core:target`")
    red = probe.score([red_row], {"entities": [{"name": "acme/repo",
                                                "kind": "core:naturalPerson"}],
                                  "points": [{"content": "acme/repo ships retention policy",
                                              "pointKind": "statement",
                                              "about_entities": ["acme/repo"]}]},
                      0.45, menu=MENU)
    assert red["items"][0]["linked"] is True, red["items"][0]
    assert red["unbound_refs"] == [], red

    # ── …and the SUBJECT role, the true mirror of the object gate above ───────
    # The SAME `acme/repo` LANDs as an :Object (`core:Project`), and the binder's
    # subject lookup is `MATCH (n:Subject {id:$id})` — so a `subject` slot naming it
    # is journaled `unresolved` and NO `aboutSubject` edge exists. Gating only on the
    # PAYLOAD kind (`is_subject_kind`) credited it: the false-PASS direction.
    subj_row = _row(5, "A", "acme/repo ships retention", "`core:target`")
    subj = probe.score([subj_row], {
        "entities": [{"name": "acme/repo", "kind": "core:naturalPerson"}],
        "points": [{"content": "acme/repo ships retention policy",
                    "pointKind": "statement",
                    "slots": {"subject": [{"name": "acme/repo",
                                            "kind": "core:naturalPerson",
                                            "confidence": 0.9}]}}]}, 0.45, menu=MENU)
    assert subj["items"][0]["linked"] is False, subj["items"][0]
    assert any("LANDed as an :Object" in x for x in subj["unbound_refs"]), subj
    # …while a subject naming an entity that DID land as :Subject still binds
    ok = probe.score([_row(5, "A", "Daniel owns retention", "`core:target`")], {
        "entities": [{"name": "Daniel", "kind": "core:naturalPerson"}],
        "points": [{"content": "Daniel owns retention policy",
                    "pointKind": "statement",
                    "slots": {"subject": [{"name": "Daniel",
                                            "kind": "core:naturalPerson",
                                            "confidence": 0.9}]}}]}, 0.45, menu=MENU)
    assert ok["items"][0]["linked"] is True, ok["items"][0]
    assert ok["unbound_refs"] == [], ok

    # ── the two sections are CLAMPED differently, so the dedupe key differs ───
    # A POINT goes through `_write_span` (token-safe), an EVENT through a hard
    # `[:_MAX_CONTENT]` cut — so two long events that differ only in a numeral
    # straddling the cut are DISTINCT to the writer and one node to a span cut.
    pre = "a" * 992 + " "
    long_a = pre + "12345678 hours of downtime happened on the main cluster today"
    long_b = pre + "22345678 hours of downtime happened on the main cluster today"
    ev_row = _row(6, "A", "hours of downtime happened", "`core:decision`")
    long_ev = probe.score([ev_row], {"events": [
        {"content": long_a, "eventKind": "core:decision"},
        {"content": long_b, "eventKind": "core:decision",
         "about_entities": ["Ghost gate"]}]}, 0.45, menu=MENU)
    assert long_ev["emitted_events"] == 2, long_ev
    assert long_ev["dangling_entity_refs"] == ["Ghost gate"], long_ev

    # ── an operator the writer DROPS on its mechanism is not counted ──────────
    # `execute_embed` refuses an `op_type` outside the four before resolving an
    # endpoint, and the leg already models it — the count must use the same rule.
    dropped_op = probe.score([row], {"operators": [
        {"op_type": "SUPPORTS", "src": "The p95 hit 4.0 seconds",
         "dst": "never emitted"}]}, 0.45, menu=MENU)
    assert dropped_op["emitted_operators"] == 0, dropped_op
    kept_op = probe.score([row], {"operators": [
        {"op_type": "IMPL", "src": "The p95 hit 4.0 seconds",
         "dst": "never emitted"}]}, 0.45, menu=MENU)
    assert kept_op["emitted_operators"] == 1, kept_op

    # ── the counts are the same population as the rows ────────────────────────
    counted = probe.score([row], {"points": [{"content": "", "pointKind": "statement"}],
                                  "entities": [{"name": "Ok", "kind": "core:target"},
                                               {"note": "nameless"}]},
                          0.45, menu=MENU)
    assert counted["emitted_points"] == 0, counted
    assert counted["emitted_entities"] == 1, counted



def test_the_writer_transforms_are_applied_PER_SECTION_not_uniformly():
    """Three more arms where a writer transform was applied to some sections only.

    * a POINT/EVENT kind is never written verbatim: the writer lands
      `pkind or "statement"` and repairs `unclassified` (and, given the vocabulary, any
      out-of-vocabulary kind) to `_POINT_FALLBACK`; an Event likewise lands
      `core:occurrence`. Reading the raw field scored `kind_match=False` for a graph
      that CARRIES the declared kind — a false miss by construction on the rows that
      declare `core:statement`;
    * an ENTITY is deduped on `(name, kind)`, so the `raw` arm's per-piece `extend` is
      ONE node per unique pair, not one per piece;
    * an operator is dropped on MORE than its mechanism: `if not src or not dst or
      src == dst: continue` runs before any endpoint work, so a missing side or a
      self-edge buys nothing and must not be counted as an operator the graph receives.
    """
    row = _row(1, "A", "retention is ninety days", "`core:statement`")

    # ── the point/event KIND the graph lands ──────────────────────────────────
    for declared in (None, "unclassified", "statement"):
        point = {"content": "retention is ninety days"}
        if declared is not None:
            point["pointKind"] = declared
        res = probe.score([row], {"points": [point]}, 0.45, menu=MENU)
        assert res["items"][0]["emitted_kind"] == "statement", (declared, res["items"][0])
        assert res["items"][0]["kind_match"] is True, (declared, res["items"][0])

    # ⛔ the emitted kind, not the score: an EVENT kind is outside the claim-kind
    # vocabulary the gold is resolved against, so only the LANDED default is asserted.
    ev_row = _row(2, "A", "the freeze was approved", "`core:occurrence`")
    ev = probe.score([ev_row], {"events": [{"content": "the freeze was approved"}]},
                     0.45, menu=MENU)
    assert ev["items"][0]["emitted_kind"] == "core:occurrence", ev["items"][0]

    # ── an ENTITY is deduped on (name, kind) ─────────────────────────────────
    ent_row = _row(3, "A", "Retention Policy owns this", "`core:team`")
    dup = probe.score([ent_row], {"entities": [
        {"name": "Retention Policy", "kind": "core:team"}] * 3}, 0.45, menu=MENU)
    assert dup["emitted_entities"] == 1, dup
    # …and a DIFFERENT kind is a different node, exactly as the writer's key says
    two = probe.score([ent_row], {"entities": [
        {"name": "Retention Policy", "kind": "core:team"},
        {"name": "Retention Policy", "kind": "core:organization"}]}, 0.45, menu=MENU)
    assert two["emitted_entities"] == 2, two

    # ── an operator is admitted on its SIDES too, not only its mechanism ─────
    op_row = _row(4, "A", "claim one", "`agent-ops:rule`")
    claim = {"content": "claim one", "pointKind": "statement"}
    for op in ({"op_type": "IMPL", "src": "claim one", "dst": ""},
               {"op_type": "IMPL", "src": "claim one", "dst": "claim one"},
               {"op_type": "SUPPORTS", "src": "claim one", "dst": "claim two"}):
        res = probe.score([op_row], {"points": [claim], "operators": [op]},
                          0.45, menu=MENU)
        assert res["emitted_operators"] == 0, (op, res)
    ok = probe.score([op_row], {"points": [claim],
                                "operators": [{"op_type": "IMPL", "src": "claim one",
                                               "dst": "claim two"}]}, 0.45, menu=MENU)
    assert ok["emitted_operators"] == 1, ok



def test_each_section_is_keyed_on_the_field_the_writer_reads():
    """Five arms where one section's field, key or population was borrowed from another.

    * a POINT's kind is `pointKind` — the writer never reads `kind` there — so an
      emission carrying only `kind` LANDS `statement`; scoring it as the carried kind
      reported a MATCH for a miss. An EVENT mirrors it on `eventKind`;
    * an ENTITY's kind is `kind` (the same field `_entity_payload_kind` keys on), so an
      emission whose `objectKind` disagrees must be scored on `kind`;
    * an operator is admitted on its TARGET PAIR (`MITIGATES` with no pair is dropped)
      and on sides compared in the writer's `_norm` space (two spellings that fold
      together are a self-edge and are dropped);
    * an ENTITY that is `unclassified` and one that is `core:other` are ONE node — the
      sentinel is repaired before the `(name, kind)` key;
    * an operator's endpoints resolve against the PAYLOAD population, so a point the
      `#10360` rule drops cannot claim a spelling the writer resolves to a surviving
      Event.
    """
    # ── the point/event kind field ───────────────────────────────────────────
    pt_row = _row(1, "A", "the release gate requires a second approval", "`agent-ops:rule`")
    pt = probe.score([pt_row], {"points": [{"content": "the release gate requires a second "
                                                       "approval",
                                            "kind": "agent-ops:rule"}]}, 0.45, menu=MENU)
    assert pt["items"][0]["emitted_kind"] == "statement", pt["items"][0]
    assert pt["items"][0]["kind_match"] is False, pt["items"][0]

    # ── the entity kind is `kind`, not `objectKind` ──────────────────────────
    ent_row = _row(2, "A", "Retention Policy owns this", "`core:team`")
    ent = probe.score([ent_row], {"entities": [{"name": "Retention Policy",
                                                "objectKind": "core:team",
                                                "kind": "core:other"}]}, 0.45, menu=MENU)
    assert ent["items"][0]["emitted_kind"] == "core:other", ent["items"][0]

    # ── the operator's target pair and its fold-space sides ──────────────────
    op_row = _row(3, "A", "claim one", "`agent-ops:rule`")
    claim = {"content": "claim one", "pointKind": "statement"}
    no_pair = probe.score([op_row], {"points": [claim], "operators": [
        {"op_type": "MITIGATES", "src": "claim one", "dst": "claim two"}]}, 0.45, menu=MENU)
    assert no_pair["emitted_operators"] == 0, no_pair
    fold_self = probe.score([op_row], {"points": [claim], "operators": [
        {"op_type": "IMPL", "src": "Claim One", "dst": "claim  one"}]}, 0.45, menu=MENU)
    assert fold_self["emitted_operators"] == 0, fold_self

    # ── the entity key is repaired before it is a key ────────────────────────
    dup = probe.score([ent_row], {"entities": [{"name": "Retention Policy",
                                                "kind": "unclassified"},
                                               {"name": "Retention Policy",
                                                "kind": "core:other"}]}, 0.45, menu=MENU)
    assert dup["emitted_entities"] == 1, dup

    # ── a dropped carrier owns no operator endpoint ──────────────────────────
    drop_row = _row(4, "A", "the p95 hit 4.0 seconds", "`core:statement`")
    dropped = probe.score([drop_row], {
        "points": [{"content": "the p95 hit 4.0 seconds",
                    "quote": "the p95 hit 5.5 seconds", "pointKind": "statement"}],
        "events": [{"content": "the p95 hit 4.0 seconds", "eventKind": "core:occurrence"}],
        "operators": [{"op_type": "IMPL", "src": "the p95 hit 4.0 seconds",
                       "dst": "something else"}]}, 0.45, menu=MENU)
    assert dropped["emitted_points"] == 0, dropped
    item = dropped["items"][0]
    assert item["bucket"] == "event" and item["linked"] is True, item



def test_the_entity_kind_name_and_target_pair_use_the_writers_own_rules():
    """Three arms where one reader re-derived what a sibling reader already knew.

    * an entity's LANDED kind is `_entity_payload_kind` — the writer defaults a missing
      kind to `core:other` and repairs the `unclassified` sentinel, and the population
      key already applies both. A second read of the raw field reported `""` for an
      Object the graph types as `core:other`;
    * a falsy-but-PRESENT entity name (`0`, `False`) is WRITABLE as its coerced text —
      the same #5060 contract the `content` read documents — so it must reach the
      population;
    * a `MITIGATES` whose TARGET pair folds to one key is a self edge the writer drops
      (`_mitigation_target_warning` → "target edge not emitted … dropped"), the same gate
      the operator leg applies, so it must not be counted as an admitted operator.
    """
    other_row = _row(1, "A", "Retention Policy owns this", "`core:other`")
    for entity in ({"name": "Retention Policy"},
                   {"name": "Retention Policy", "kind": "unclassified"}):
        res = probe.score([other_row], {"entities": [entity]}, 0.45, menu=MENU)
        # ⛔ the LANDED kind, not the score: `core:other` is not a claim-kind the gold
        # is resolved against, so only the reader is asserted here.
        assert res["items"][0]["emitted_kind"] == "core:other", (entity, res["items"][0])

    falsy_name = probe.score([other_row], {"entities": [{"name": 0,
                                                         "kind": "core:team"}]},
                             0.45, menu=MENU)
    assert falsy_name["emitted_entities"] == 1, falsy_name

    op_row = _row(2, "A", "claim one", "`agent-ops:rule`")
    fold_self = probe.score([op_row], {
        "points": [{"content": "claim one", "pointKind": "statement"}],
        "operators": [{"op_type": "MITIGATES", "src": "claim one",
                       "dst": "the mitigation",
                       "target": {"src": "claim one", "dst": "claim  one"}}]},
        0.45, menu=MENU)
    assert fold_self["emitted_operators"] == 0, fold_self
    distinct = probe.score([op_row], {
        "points": [{"content": "claim one", "pointKind": "statement"}],
        "operators": [{"op_type": "MITIGATES", "src": "claim one",
                       "dst": "the mitigation",
                       "target": {"src": "claim one", "dst": "claim two"}}]},
        0.45, menu=MENU)
    # TWO: the MITIGATES itself plus the target IMPL the writer MATERIALISES onto the
    # payload, because the pair is not already an emitted operator (`extractor_v2`
    # appends it after `_target_emitted`). The output contract declares a MITIGATES as
    # ONE entry carrying `target_edge`, so this offset is the normal shape.
    assert distinct["emitted_operators"] == 2, distinct

    # ── TWO MITIGATES over ONE target pair get ONE materialised IMPL ────────
    # `emitted_edges` ACCUMULATES the materialised target IMPL, so the second
    # MITIGATES over the same pair is not given a second one (`_target_emitted`).
    # Counting each MITIGATES against a STATIC set reported 4 payload operators
    # where the writer appends 3 — the false-PASS direction this module removes.
    shared = probe.score([op_row], {
        "points": [{"content": "claim one", "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"},
                   {"content": "retention is thirty days", "pointKind": "statement"},
                   {"content": "the p95 hit four seconds", "pointKind": "statement"}],
        "operators": [
            {"op_type": "MITIGATES", "src": "claim one",
             "dst": "the schema freeze",
             "target": {"src": "retention is thirty days",
                        "dst": "the p95 hit four seconds"}},
            {"op_type": "MITIGATES", "src": "claim one",
             "dst": "the p95 hit four seconds",
             "target": {"src": "retention is thirty days",
                        "dst": "the p95 hit four seconds"}}]}, 0.45, menu=MENU)
    assert shared["emitted_operators"] == 3, shared

    # ── a target pair spelled with the OTHER form of one node is the same pair ─
    # The writer compares RESOLVED ids, and `_resolve` probes the verbatim ref AND the
    # spelling the graph holds — so an IMPL emitted under the verbatim spelling
    # satisfies `_target_emitted` for a MITIGATES naming the landed one, and no IMPL is
    # materialised. A fold-only ledger saw two pairs and invented one.
    long_form = ("the release gate requires a second approval. "
                 + "context detail " * 100).strip()
    landed = probe._payload_items(
        {"points": [{"content": long_form, "pointKind": "statement"}]},
        "point", "points")[0]["content"]
    assert landed != long_form, landed  # the emit really is clamped
    same_pair = probe.score([op_row], {
        "points": [{"content": long_form, "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"},
                   {"content": "retention is thirty days", "pointKind": "statement"}],
        "operators": [
            {"op_type": "IMPL", "src": long_form,
             "dst": "the schema freeze"},
            {"op_type": "MITIGATES", "src": "retention is thirty days",
             "dst": "the schema freeze",
             "target": {"src": landed,
                        "dst": "the schema freeze"}}]}, 0.45, menu=MENU)
    # an IMPL over the pair is already emitted, so nothing is materialised
    assert same_pair["emitted_operators"] == 2, same_pair

    # ── one node spelled two ways is ONE side, so the self-edge drop applies ─
    # The writer's gate is `src == dst` on RESOLVED ids, so the verbatim spelling and
    # the landed one are a self edge — the operator is dropped, and the count agrees.
    self_split = probe.score([op_row], {
        "points": [{"content": long_form, "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": long_form,
                       "dst": landed}]}, 0.45, menu=MENU)
    assert self_split["emitted_operators"] == 0, self_split

    # ── a NAND's pair is recorded CANONICALIZED, as `emitted_edges` does ──────
    # The writer swaps a NAND whose endpoints carry ordered source turns so the NEWER
    # claim is src, and `emitted_edges.add` happens AFTER the swap. Keying the ledger
    # on the model's own order therefore thought the target pair was already emitted
    # and dropped the IMPL: 2 where the writer appends 3.
    #
    # ⛔ The turns come from `_resolve_source_turn` over the TRANSCRIPT (the quote is
    # the anchor; the emission's `source_turn_id` is advisory), so the arm supplies the
    # transcript the writer would have seen — otherwise it would be scoring an
    # assumption the writer does not make.
    turned = [{"content": "claim one", "pointKind": "statement",
               "quote": "claim one"},
              {"content": "the schema freeze", "pointKind": "statement",
               "quote": "the schema freeze"},
              {"content": "retention is thirty days", "pointKind": "statement"}]
    turns_edus = [{"index": 0, "role": "user", "text": "claim one"},
                  {"index": 1, "role": "user", "text": "the schema freeze"},
                  {"index": 2, "role": "user", "text": "retention is thirty days"}]
    canon_nand = probe.score([op_row], {
        "points": turned,
        "operators": [
            {"op_type": "NAND", "src": "claim one",
             "dst": "the schema freeze"},
            {"op_type": "MITIGATES", "src": "retention is thirty days",
             "dst": "claim one",
             "target": {"src": "claim one", "dst": "the schema freeze"}}]},
        0.45, menu=MENU, edus=turns_edus)
    # NAND (swapped to newer→older) + the materialised IMPL + the MITIGATES
    assert canon_nand["emitted_operators"] == 3, canon_nand

    # ── …with the turns the WRITER derives, not the model's advisory index ──────
    # Same pair, but the quotes anchor A to turn 2 and B to turn 1 while the model
    # DECLARES 0 and 5. The writer's resolver makes the anchor win, so `s_t >= d_t`
    # and nothing is swapped: `emitted_edges` holds (A, B), and a MITIGATES aimed at
    # (B, A) therefore gets an IMPL materialised. Reading the advisory field instead
    # swapped the pair and reported 2 where the writer appends 3.
    contradictory = [{"content": "claim one", "pointKind": "statement",
                      "quote": "claim one", "source_turn_id": 0},
                     {"content": "the schema freeze", "pointKind": "statement",
                      "quote": "the schema freeze", "source_turn_id": 5},
                     {"content": "retention is thirty days", "pointKind": "statement"}]
    # the anchors put A at turn 2 and B at turn 1 — the OPPOSITE order to the
    # `source_turn_id`s the model declared
    anchored_edus = [{"index": 0, "role": "user", "text": "some earlier context"},
                     {"index": 1, "role": "user", "text": "the schema freeze"},
                     {"index": 2, "role": "user", "text": "claim one"}]
    anchored = probe.score([op_row], {
        "points": contradictory,
        "operators": [
            {"op_type": "NAND", "src": "claim one",
             "dst": "the schema freeze"},
            {"op_type": "MITIGATES", "src": "retention is thirty days",
             "dst": "claim one",
             "target": {"src": "the schema freeze", "dst": "claim one"}}]},
        0.45, menu=MENU, edus=anchored_edus)
    assert anchored["emitted_operators"] == 3, anchored

    # ── a MINTED endpoint participates in canonicalisation too ──────────────
    # `turn_by_point` is built over `payload_points` AFTER the #2552 mint pre-pass, and
    # the mint stamps its own `source_turn_id` from the CLAMPED content — so a NAND over
    # refs the emission never carried as points still gets swapped. Leaving minted
    # endpoints out made the target pair look already emitted and dropped an IMPL the
    # payload receives (writer 3, probe 2).
    mint_edus = [{"index": 0, "role": "user",
                  "text": "we always deploy on fridays"},
                 {"index": 1, "role": "user",
                  "text": "deploys moved to tuesdays"}]
    minted = probe.score([op_row], {
        "points": [{"content": "unrelated scaffold", "pointKind": "statement"}],
        "operators": [
            {"op_type": "NAND", "src": "we always deploy on fridays",
             "dst": "deploys moved to tuesdays"},
            {"op_type": "MITIGATES", "src": "unrelated scaffold",
             "dst": "ghost mitigation",
             "target": {"src": "we always deploy on fridays",
                        "dst": "deploys moved to tuesdays"}}]},
        0.45, menu=MENU, edus=mint_edus)
    # NAND (swapped over the MINTED endpoints) + materialised IMPL + MITIGATES
    assert minted["emitted_operators"] == 3, minted

    # ── two refs that CLAMP to one node are ONE side, as the mint keys them ──
    # The mint's node key is `_norm(_write_span(ref, _MAX_CONTENT))`, so two over-cap
    # refs sharing a prefix mint ONE point and the writer's `src == dst` gate drops the
    # operator. Folding the RAW ref kept it and counted an operator nothing receives.
    over = ("alpha bravo charlie " * 100).strip()
    clamped_self = probe.score([op_row], {
        "points": [{"content": "a", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": over,
                       "dst": over + " and one more clause"}]}, 0.45, menu=MENU)
    assert clamped_self["emitted_operators"] == 0, clamped_self

    # ── ONE MINTED node is ONE side: `_resolve` reaches a node ANOTHER ref minted ──
    # The mint pre-pass runs BEFORE the operator pass, so its keys (the clamp, plus the
    # `_norm(ref)` alias when truncation changed it) are in the maps `_resolve` reads.
    # Two refs the writer folds onto one minted node are one side and its `src == dst`
    # gate drops the operator; interning each ref against its OWN key kept them two.
    # (a) the hard-cut form hits another ref's mint key
    budget = "the budget rule says " + "pad " * 244 + "12.5 seconds"
    assert len(budget) > 1000, len(budget)
    cut_hits_mint = probe.score([op_row], {
        "points": [{"content": budget, "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": budget,
                       "dst": budget[:1000]}]}, 0.45, menu=MENU)
    assert cut_hits_mint["emitted_operators"] == 0, cut_hits_mint
    # (b) a ref whose RAW form hits the mint's `_norm(ref)` alias
    spaced = ("ab" + "  ") * 400        # >cap, and its 1000-char clamp folds
    single = ("ab" + " ") * 400         # differently from it
    assert spaced != single
    assert probe._fold(spaced) == probe._fold(single), "fixture must fold together"
    alias_self = probe.score([op_row], {
        "points": [{"content": "a", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": spaced,
                       "dst": single}]}, 0.45, menu=MENU)
    assert alias_self["emitted_operators"] == 0, alias_self

    # ── a falsy-but-PRESENT ref is COERCED by the operator pass ────────────────
    # `src = _resolve(str(o.get("src", "")))` — NO `or ""` — so `0`/`False` become
    # their text, and a point of that text resolves. The MINT pre-pass DOES use
    # `or ""`, so the same ref mints nothing: the asymmetry is the writer's.
    falsy = probe.score([_row(3, "A", "0", "`core:target`")], {
        "points": [{"content": 0, "pointKind": "statement"},
                   {"content": "beta claim", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": 0, "dst": "beta claim"}]},
        0.45, menu=MENU)
    assert falsy["emitted_operators"] == 1, falsy
    # …and a falsy ref the pre-pass never minted resolves to NOTHING, so the writer
    # drops the operator (`if not src or not dst: continue`) and the count must too.
    orphan = probe.score([_row(3, "A", "beta claim", "`core:target`")], {
        "points": [{"content": "beta claim", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": False, "dst": "beta claim"}]},
        0.45, menu=MENU)
    assert orphan["emitted_operators"] == 0, orphan
    assert orphan["items"][0]["linked"] is False, orphan["items"][0]

    # ── the ledger records the pair under the OPERATOR PASS' coercion ─────────
    # `emitted_edges` holds `str(o.get("src", ""))`, so `declared` must too. Reading it
    # with the PRE-PASS' `or ""` registered a pair the writer never records (and missed
    # the one it does), which over-counted or dropped the materialised IMPL.
    ledger_points = [{"content": 0, "pointKind": "statement"},
                     {"content": "beta claim", "pointKind": "statement"},
                     {"content": "alpha claim", "pointKind": "statement"}]
    over = probe.score([_row(5, "A", "0", "`core:target`")], {
        "points": ledger_points,
        "operators": [
            {"op_type": "IMPL", "src": 0, "dst": "beta claim"},
            {"op_type": "MITIGATES", "src": "alpha claim", "dst": "beta claim",
             "target": {"src": 0, "dst": "beta claim"}}]}, 0.45, menu=MENU)
    # the IMPL already covers the target pair, so only the MITIGATES joins it
    assert over["emitted_operators"] == 2, over
    # …and a falsy TARGET ref the pre-pass never minted names a DIFFERENT pair, so the
    # writer materialises the IMPL — while a collapsed `""` looked like a match
    under_points = [*ledger_points, {"content": False, "pointKind": "statement"}]
    under = probe.score([_row(5, "A", "0", "`core:target`")], {
        "points": under_points,
        "operators": [
            {"op_type": "IMPL", "src": 0, "dst": "beta claim"},
            {"op_type": "MITIGATES", "src": "alpha claim", "dst": "beta claim",
             "target": {"src": False, "dst": "beta claim"}}]}, 0.45, menu=MENU)
    assert under["emitted_operators"] == 3, under
    # the same coercion on a MITIGATES' target side
    falsy_target = probe.score([_row(4, "A", "0", "`core:target`")], {
        "points": [{"content": 0, "pointKind": "statement"},
                   {"content": "beta claim", "pointKind": "statement"},
                   {"content": "gamma claim", "pointKind": "statement"}],
        "operators": [{"op_type": "MITIGATES", "src": "beta claim",
                       "dst": "gamma claim",
                       "target": {"src": 0, "dst": "gamma claim"}}]},
        0.45, menu=MENU)
    # the materialised target IMPL + the MITIGATES
    assert falsy_target["emitted_operators"] == 2, falsy_target

    # ── a target side that resolves to NOTHING drops the operator WHOLE ────────
    # `_mitigation_target_warning` refuses a pair with an unresolved side ("target edge
    # not emitted … dropped"), so the MITIGATES and the src/dst edge it would have
    # wired are not there — the leg must credit neither side.
    unresolved_target = probe.score([_row(6, "A", "alpha claim", "`core:target`")], {
        "points": [{"content": "alpha claim", "pointKind": "statement"},
                   {"content": "beta claim", "pointKind": "statement"}],
        "operators": [{"op_type": "MITIGATES", "src": "alpha claim",
                       "dst": "beta claim",
                       "target": {"src": False, "dst": "beta claim"}}]},
        0.45, menu=MENU)
    assert unresolved_target["emitted_operators"] == 0, unresolved_target
    assert unresolved_target["items"][0]["linked"] is False, \
        unresolved_target["items"][0]

    # ── identity is a TOKEN, not a content prefix ─────────────────────────────
    # A minted node lives in the SAME `point_ids` map as emitted content, so `"mint:"`
    # is a legal content prefix. A string sentinel made a point spelled that way look
    # like the mint of another ref — a self-edge that dropped a real operator.
    mint_prefix = probe.score([_row(7, "A", "ghost one", "`core:target`")], {
        "points": [{"content": "mint:ghost one", "pointKind": "statement"},
                   {"content": "beta claim", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": "ghost one",
                       "dst": "mint:ghost one"}]}, 0.45, menu=MENU)
    assert mint_prefix["emitted_operators"] == 1, mint_prefix
    # …and an EVENT spelled that way is bucketed by what it RESOLVES to, not its text
    ev_prefix = probe.score([_row(8, "A", "mint:ev claim", "`core:decision`")], {
        "points": [{"content": "beta claim", "pointKind": "statement"}],
        "events": [{"content": "mint:ev claim", "eventKind": "core:decision"}],
        "operators": [{"op_type": "IMPL", "src": "beta claim",
                       "dst": "mint:ev claim"}]}, 0.45, menu=MENU)
    assert ev_prefix["items"][0]["bucket"] == "event", ev_prefix["items"][0]
    assert ev_prefix["items"][0]["linked"] is True, ev_prefix["items"][0]

    # ── the entity guard keys on the writer's OWN truncated spellings ──────────
    # `_endpoint_keys(ref)` = the ref's truncated/collapsed windows, and the guard set
    # is built the same way from each entity name. A >cap ref that COINCIDES with an
    # entity's window is refused by the mint, so the operator drops and the claim it
    # would have wired is NOT connected. Keying the guard on a raw fold minted a
    # phantom node and credited that edge — count 0, leg credits.
    ent_ref = "Acme" + " " * 1000 + "and more words here"
    guard = probe.score([_row(2, "A", "beta claim", "`core:target`")], {
        "entities": [{"name": "Acme", "kind": "core:other"}],
        "points": [{"content": "beta claim", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": ent_ref,
                       "dst": "beta claim"}]}, 0.45, menu=MENU)
    assert guard["emitted_operators"] == 0, guard
    assert guard["items"][0]["linked"] is False, guard["items"][0]



def test_one_reader_for_an_items_name_and_content():
    """Two arms where one ATTRIBUTE had several readers with different coercions.

    * a falsy-but-PRESENT entity name (`0`) is WRITABLE as its coerced text, so the
      population keeps it while `_name_of`/`_entity_slot_key` used to return `""` — which
      reported a SESSION refusal (`dangling_entity_refs`) and `linked=False` for an
      emission the graph writes. One coercion, the writer's `str(e.get("name", ""))`, now
      serves every reader;
    * an entity is credited on its `name` only: `execute_embed` builds an entity as
      `{name, kind, passes_frequency_gate}`, so the contract's `note` (and `description`,
      `rationale`, `summary`, `content`) never reach the graph and must not credit a row.
    """
    row = _row(1, "A", "retention is ninety days", "`core:target`")
    falsy = probe.score([row], {"entities": [{"name": 0, "kind": "core:target"}],
                                "points": [{"content": "retention is ninety days",
                                            "pointKind": "statement",
                                            "about_entities": ["0"]}]}, 0.45, menu=MENU)
    assert falsy["emitted_entities"] == 1, falsy
    assert falsy["dangling_entity_refs"] == [], falsy
    assert falsy["items"][0]["linked"] is True, falsy["items"][0]

    note_row = _row(2, "A", "quarterly headcount plan", "`core:target`")
    note = probe.score([note_row], {"entities": [{"name": "Zzz Corp", "kind": "core:target",
                                                  "note": "quarterly headcount plan"}],
                                    "points": [{"content": "quarterly headcount plan",
                                                "pointKind": "statement",
                                                "about_entities": ["Zzz Corp"]}]},
                       0.45, menu=MENU)
    # the Object IS emitted, but the row is credited to the POINT whose content is in
    # the graph — never to the Object through its dropped `note`
    assert note["emitted_entities"] == 1, note
    assert [i["bucket"] for i in note["items"]] == ["point"], note



def test_identity_and_text_are_the_fields_the_writer_lands():
    """Four arms where a reported number rested on a field the write path never keeps.

    * a POINT's identity is its CONTENT (`point_ids` is `_norm(content)`-keyed and a
      payload point carries no `name`), so an un-landed `name` must neither claim an
      operator endpoint nor hide the real one;
    * a point/event is credited on `content` ONLY — `pt_entry`/`ev_entry` carry no
      `name`/`description`/`summary`, so a row whose only overlap is one of those scored
      text the graph discards;
    * the SUBJECT set uses the one name coercion, so `{"name": 0}` is a Subject kind the
      topic channel skips (the writer coerces it to `"0"`);
    * an operator whose unresolved side names an emitted ENTITY is dropped by the mint's
      entity guard, so it must not be counted as an operator the graph receives.
    """
    # ── point identity is content ────────────────────────────────────────────
    pt_row = _row(1, "A", "retention is ninety days", "`core:statement`")
    claimed = probe.score([pt_row], {
        "points": [{"content": "retention is ninety days", "name": "Retention",
                    "pointKind": "statement"},
                   {"content": "the schema freeze is agreed", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": "Retention",
                       "dst": "the schema freeze is agreed"}]}, 0.45, menu=MENU)
    assert claimed["items"][0]["linked"] is False, claimed["items"][0]
    wired = probe.score([pt_row], {
        "points": [{"content": "retention is ninety days", "pointKind": "statement"},
                   {"content": "the schema freeze is agreed", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": "retention is ninety days",
                       "dst": "the schema freeze is agreed"}]}, 0.45, menu=MENU)
    assert wired["items"][0]["linked"] is True, wired["items"][0]

    # ── text the graph discards credits nothing ──────────────────────────────
    ev_row = _row(2, "A", "the release gate requires a second approval", "`core:decision`")
    ev = probe.score([ev_row], {"events": [
        {"content": "an unrelated occurrence",
         "summary": "the release gate requires a second approval",
         "eventKind": "core:decision"}]}, 0.45, menu=MENU)
    assert ev["items"][0]["matched"] is False, ev["items"][0]
    dropped_name = probe.score([pt_row], {"points": [
        {"content": "an unrelated claim",
         "name": "retention is ninety days", "pointKind": "statement"}]},
        0.45, menu=MENU)
    assert dropped_name["items"][0]["matched"] is False, dropped_name["items"][0]

    # ── a falsy-but-present name is a Subject kind like any other ────────────
    coerced = probe.score([_row(3, "A", "0 owns retention", "`core:team`")], {
        "entities": [{"name": 0, "kind": "core:team"}],
        "points": [{"content": "0 owns retention", "pointKind": "statement",
                    "about_entities": ["0"]}]}, 0.45, menu=MENU)
    assert coerced["items"][0]["linked"] is False, coerced["items"][0]


    # ── a MITIGATES whose TARGET pair names an emitted Object is dropped whole ──
    # The mint pre-pass applies the entity guard to the target sides too, so the
    # operator never reaches the payload — the leg models it, and the COUNT must not
    # disagree with the leg (round-15 review).
    mit_target = probe.score([_row(5, "A", "retention is ninety days", "`agent-ops:rule`")], {
        "entities": [{"name": "Retention", "kind": "core:other"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"}],
        "operators": [{"op_type": "MITIGATES", "src": "retention is ninety days",
                       "dst": "the schema freeze",
                       "target_edge": {"src": "Retention", "dst": "ghost two",
                                       "op_type": "IMPL"}}]}, 0.45, menu=MENU)
    assert mit_target["emitted_operators"] == 0, mit_target

    # ── the CREDIT text and the operator IDENTITY are the LANDED (clamped) text ──
    filler = "zzz qqq " * 200
    over_cap = filler + "the release gate requires a second approval"
    long_row = _row(6, "A", "the release gate requires a second approval", "`core:statement`")
    long_pt = probe.score([long_row], {"points": [{"content": over_cap,
                                                  "pointKind": "statement"}]},
                          0.45, menu=MENU)
    # the row's words do NOT survive the writer's 1000-char clamp (points: token-safe)
    assert long_pt["items"][0]["matched"] is False, long_pt["items"][0]
    # …and the CREDIT path reads the LANDED text, which is what `point_ids` is keyed on
    landed = probe._payload_items({"points": [{"content": over_cap,
                                               "pointKind": "statement"}]},
                                  "point", "points")[0]["content"]
    assert landed != over_cap and len(landed) <= 1000, (len(landed), over_cap[:40])
    credit_texts = [text for _l, _i, text, _k, _n
                    in probe._candidates({"points": [{"content": over_cap,
                                                      "pointKind": "statement"}]})]
    assert credit_texts == [landed], credit_texts
    # …AND the operator leg resolves the EMITTED spelling of the same claim: the writer
    # probes three forms of a ref (`_norm(ref)`, `ref[:cap]`, `_write_span(ref, cap)`),
    # so a ref spelled as the point's verbatim `content` — the output contract's operator
    # shape — is the edge the graph wires. Pinning only the clamped spelling left the leg
    # back on ONE form with the suite green (round-16 review).
    # the ROW is connected through that edge — the end-goal number, on the ordinary
    # operator shape (a ref spelled as the point's verbatim content)
    # …on a content whose row words DO survive the clamp (they head it), so the row is
    # creditable and the only question is whether the operator EDGE is seen
    over_cap_head = ("the release gate requires a second approval. "
                     + "context detail " * 100).strip()
    wired_over_cap = probe.score([long_row], {
        "points": [{"content": over_cap_head, "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": over_cap_head,
                       "dst": "the schema freeze"}]}, 0.45, menu=MENU)
    assert wired_over_cap["items"][0]["matched"] is True, wired_over_cap["items"][0]
    assert wired_over_cap["items"][0]["linked"] is True, wired_over_cap["items"][0]
    leg_emission = {
        "points": [{"content": over_cap, "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": over_cap,
                       "dst": "the schema freeze"}]}
    leg = probe._operator_endpoints(leg_emission,
                                    probe._emit_identity(leg_emission))
    assert probe._fold("the schema freeze") in leg["point"], leg
    # …and the clamped spelling resolves too (the same rule, the other form)
    clamped_emission = {
        "points": [{"content": over_cap, "pointKind": "statement"},
                   {"content": "the schema freeze", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": landed,
                       "dst": "the schema freeze"}]}
    leg_clamped = probe._operator_endpoints(
        clamped_emission, probe._emit_identity(clamped_emission))
    assert probe._fold("the schema freeze") in leg_clamped["point"], leg_clamped

    # ── a NAMELESS entity is dropped, so a claim naming it fails Layer 1 ───────
    nameless = probe.score([_row(7, "A", "Zzz Corp owns retention", "`core:target`")], {
        "entities": [{"name": "", "content": "Zzz Corp", "kind": "core:target"}],
        "points": [{"content": "Zzz Corp owns retention", "pointKind": "statement",
                    "about_entities": ["Zzz Corp"]}]}, 0.45, menu=MENU)
    assert nameless["emitted_entities"] == 0, nameless
    assert nameless["dangling_entity_refs"] == ["Zzz Corp"], nameless

    # ── an operator naming an emitted ENTITY is refused by the mint ──────────
    ent_op = probe.score([_row(4, "A", "retention is ninety days", "`agent-ops:rule`")], {
        "entities": [{"name": "Retention", "kind": "core:other"}],
        "points": [{"content": "retention is ninety days", "pointKind": "statement"}],
        "operators": [{"op_type": "IMPL", "src": "retention is ninety days",
                       "dst": "Retention"}]}, 0.45, menu=MENU)
    assert ent_op["emitted_operators"] == 0, ent_op



if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
