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
from tortoise import llm_choice
from tortoise import s2_decision_seam as s2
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
        # The Stage-1 NLI prompt surface `nli_choose` actually sends (the
        # connection_dispatch JEV rung) — its relation criteria are model
        # instructions too, not just the extraction renderers above.
        s2.NLI_PROMPT,
        s2._NLI_QUESTION,
        *s2._NLI_CRITERIA.values(),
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


class _TwoStageFake:
    def __init__(self, stage1: str, stage2: str) -> None:
        self._stage1 = stage1
        self._stage2 = stage2
        self.stage2_calls = 0
        self.last_cost_usd = 0.0
        self.last_prompt_tokens = 1
        self.last_completion_tokens = 1
        self.model = "fake"
        self.last_route = "fake"

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        if "The fast pass proposed" in user:
            self.stage2_calls += 1
            return self._stage2
        if "replacement" in user:
            return self._stage1
        return "none"


def _escalate_stage2(kind: str, *, newer: str = "B", label: str = "replacement"):
    model = _TwoStageFake(
        "replacement",
        f"REASON: test.\nNEWER: {newer}\nKIND: {kind}\nLABEL: {label}",
    )
    return llm_choice.as_escalate(model=model)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The battery is replaceable.", "The battery is not replaceable."),
        ("Kestrel deploys to staging.", "Kestrel deploys to production."),
        ("The change was made.", "The change was, in practice, never made."),
        ("The policy is in effect.", "We do not think the policy is no longer in effect."),
    ],
    ids=["negation", "noun-substitution", "parenthetical-negation", "negated-no-longer"],
)
def test_stage2_implicit_contradiction_stays_competing_evidence(a, b):
    out = dispatch_connections(
        _batch(a, b), escalate=_escalate_stage2("implicit_contradiction"))
    verdict = out["nand"][0]
    assert verdict["verdict"] == NLI_CONTRADICTION, verdict
    assert out["supersede_pairs"] == []
    assert [o["op_type"] for o in out["operators"]] == ["NAND"]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The service runs on MySQL.", "We migrated the service to Postgres."),
        ("The office is in Lisbon.", "The office relocated to Porto."),
        ("Pricing is $40 per seat.", "We raised the price to $60 per seat."),
        ("The plan costs $40.", "The plan was revised to $60."),
        ("We use Stripe for payments.", "We stopped using Stripe for payments."),
    ],
    ids=["migrated", "relocated", "raised", "revised", "stopped"],
)
def test_stage2_explicit_reversal_supersedes_without_lexical_allowlist(a, b):
    out = dispatch_connections(
        _batch(a, b), escalate=_escalate_stage2("explicit_reversal"))
    assert out["nand"][0]["verdict"] == NLI_SUPERSEDE, out["nand"][0]
    assert len(out["supersede_pairs"]) == 1, out["supersede_pairs"]
    assert [o["op_type"] for o in out["operators"]] == []


def test_different_sources_never_replace_even_with_explicit_reversal():
    out = dispatch_connections(
        _batch("The office is in Lisbon.", "We moved the office to Porto.",
               source_a="doc-a", source_b="doc-b"),
        escalate=_escalate_stage2("explicit_reversal"))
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


def test_s4_contract_and_template_both_advertise_supersedes_kind():
    assert '"supersedes_kind"' in v2.OUTPUT_CONTRACT
    assert '"supersedes_kind"' in v2.S4_TMPL
    assert '"explicit_reversal"' in v2.S4_TMPL
    assert '"implicit_contradiction"' in v2.S4_TMPL
