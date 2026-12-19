"""#14198 — semantic prompts, Python temporal/policy checks.

Hindsight 1.3.3 (#7606): hide temporal-order hints from the semantic NLI and
consolidation prompts; the model judges *what* a statement says and Python
decides *when* / whether it is an explicit same-person reversal. Decision A
(owner comment 7678345438) is the policy: only an explicit same-person reversal
supersedes; an implicit contradiction stays competing evidence; arrival order
alone never settles it.
"""
from __future__ import annotations

import re

import pytest

from tortoise import connection_dispatch as cd
from tortoise import extractor_v2 as v2
from tortoise.connection_dispatch import (
    NLI_CONTRADICTION,
    NLI_SUPERSEDE,
    dispatch_connections,
)

_TEMPORAL_ORDER = re.compile(
    r"(?i)\b(?:later|earlier|newer|older|stated after|newer_than_input_facts|"
    r"prior-session)\b")


def test_semantic_prompts_carry_no_temporal_order_hints():
    prompts = [
        v2.render_s2_prompt(),
        v2.render_s4_prompt("S", {}, {}),
        v2.render_s2_prompt(core_only=True),
        v2.render_s4_prompt("S", {}, {}, core_only=True),
        v2.render_s4_prompt("S", {}, {}, delta=True),
        v2.OPERATOR_SEMANTICS_RULE,
    ]
    for prompt in prompts:
        found = _TEMPORAL_ORDER.findall(prompt)
        assert not found, f"temporal-order hint(s) leaked into a prompt: {found}"


def test_connection_dispatch_prompt_carries_no_temporal_update_hint():
    hint = cd._provenance_line(
        {"content": "a", "about_entities": ["x"]},
        {"content": "b", "about_entities": ["x"]}, {})
    assert "explicit update cue" not in hint
    assert "No source identity distinguishes the two sides" in hint


def _batch(a: str, b: str, *, source_a: str | None = "capture",
           source_b: str | None = "capture") -> dict:
    def pt(content: str, src: str | None) -> dict:
        row = {"content": content, "about_entities": ["subject"]}
        if src is not None:
            row["source_ref"] = src
        return row
    return {"points": [pt(a, source_a), pt(b, source_b)],
            "events": [], "entities": [{"name": "subject", "kind": ""}],
            "operators": [], "relations": []}


def _label(value: str):
    def escalate(_id, _text, offered):
        return value if value in offered else None
    return escalate


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The battery is replaceable.", "The battery is not replaceable."),
        ("Kestrel deploys to staging.", "Kestrel deploys to production."),
        ("The office is in Lisbon.", "The office is in Porto."),
    ],
    ids=["negation", "noun-substitution", "implicit-change"],
)
def test_replacement_without_explicit_reversal_stays_competing_evidence(a, b):
    """Same source + model label `replacement`, but no explicit reversal cue:
    Python downgrades to contradiction (no supersession)."""
    out = dispatch_connections(_batch(a, b), escalate=_label("replacement"))
    verdict = out["nand"][0]
    assert verdict["verdict"] == NLI_CONTRADICTION, verdict
    assert out["supersede_pairs"] == []
    assert [o["op_type"] for o in out["operators"]] == ["NAND"]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The office is in Lisbon.", "We moved the office to Porto."),
        ("Priya owns the Northwind renewal.", "Daniel now owns the Northwind renewal."),
        ("Support is 24 hours.", "Support is no longer 24 hours; it is now 8 hours."),
    ],
    ids=["moved", "now", "no-longer"],
)
def test_explicit_same_person_reversal_supersedes(a, b):
    out = dispatch_connections(_batch(a, b), escalate=_label("replacement"))
    assert out["nand"][0]["verdict"] == NLI_SUPERSEDE, out["nand"][0]
    assert len(out["supersede_pairs"]) == 1, out["supersede_pairs"]
    assert [o["op_type"] for o in out["operators"]] == []


@pytest.mark.parametrize(
    "b",
    [
        "The battery is not replaceable, and there is no change to the design.",
        "The battery is not replaceable \u2014 nothing changed in the spec.",
        "The battery is not replaceable; no update was made.",
    ],
    ids=["no-change", "nothing-changed", "no-update"],
)
def test_a_negated_reversal_cue_is_not_an_explicit_reversal(b):
    """A cue the claim itself negates ("no change", "nothing changed") denies
    an update — it does not license a supersession (Decision A)."""
    out = dispatch_connections(
        _batch("The battery is replaceable.", b),
        escalate=_label("replacement"))
    assert out["nand"][0]["verdict"] == NLI_CONTRADICTION, out["nand"][0]
    assert out["supersede_pairs"] == []
    assert [o["op_type"] for o in out["operators"]] == ["NAND"]


@pytest.mark.parametrize(
    "text",
    [
        "The limit hasn't changed; it is 30 days.",
        "The office is not moved.",
        "Nothing was corrected in the spec.",
        "The design saw no major change.",
        "We do not expect there to be any meaningful change to the pricing plan.",
        "The change was completely not made.",
    ],
    ids=["hasnt-changed", "not-moved", "nothing-corrected", "no-major-change",
         "negator-far-before-cue", "post-cue-negator-with-modifier"],
)
def test_a_negated_cue_is_not_an_explicit_reversal(text):
    assert cd._has_explicit_reversal(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "We have no issues and switched to Adyen.",
        "We now have no issue with Adyen.",
        "The move was not made and we switched to Adyen.",
        "We switched to Adyen with no disruption.",
    ],
    ids=["coordinated-clause", "now-no-issue", "negated-first-clause",
         "no-in-a-phrase"],
)
def test_a_negator_outside_the_cues_clause_does_not_erase_it(text):
    assert cd._has_explicit_reversal(text) is True


def test_different_sources_never_replace_even_with_explicit_reversal():
    out = dispatch_connections(
        _batch("The office is in Lisbon.", "We moved the office to Porto.",
               source_a="doc-a", source_b="doc-b"),
        escalate=_label("replacement"))
    verdict = out["nand"][0]
    assert verdict["verdict"] == NLI_CONTRADICTION
    assert verdict.get("provenance_downgraded") is True
    assert out["supersede_pairs"] == []
    assert [o["op_type"] for o in out["operators"]] == ["NAND"]


def test_classifier_repeat_does_not_update_and_real_value_change_still_does():
    prior_24 = {"id": "pt_24", "content": "The crate contains twenty-four jars.",
                "when": "2026-01-01", "about_entities": ["crate"]}
    repeat = v2.classify_consolidation(
        {"content": "The crate contains 24 jars.", "about_entities": ["crate"]},
        [prior_24], entity_mentions=["crate"], current_date="2026-04-01")
    assert repeat.decision == "NOOP", repeat

    prior_6 = {"id": "pt_6", "content": "gym at 6pm", "when": "2026-01-01",
               "about_entities": ["gym"]}
    change = v2.classify_consolidation(
        {"content": "gym at 5pm", "about_entities": ["gym"]},
        [prior_6], entity_mentions=["gym"], current_date="2026-04-01")
    assert change.decision == "UPDATE", change

    # A correction that repeats the correct rule must not retire it.
    prior_14 = {"id": "pt_14", "content": "The travel booking window is 14 days.",
                "when": "2026-01-01", "about_entities": ["travel booking window"]}
    correction = ("The travel booking window is 14 days; the printed seven "
                  "was a printing error and 14 has applied since January 1.")
    d = v2.classify_consolidation(
        {"content": correction, "about_entities": ["travel booking window"]},
        [prior_14], entity_mentions=["travel booking window"],
        current_date="2026-04-01")
    assert d.decision != "UPDATE", d
