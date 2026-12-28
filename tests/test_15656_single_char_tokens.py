"""``#15656`` — one-character tokens survive tokenisation.

``_TOKEN_RE`` used to require a second character, dropping every single-digit
value (``4`` / ``8``) from every token view, so a real value change looked like a
restatement. And a thousands-grouped number lost its leading digit (``2,000`` ->
``000``).
"""
from __future__ import annotations

from tortoise.connection_dispatch import (
    _build_source_sentence_index,
    _cased_tokens,
    _content_tokens,
    _mentions_name,
    _sentence_tokens,
    _split_clauses_with_tokens,
    _split_sentences,
    _states_containment,
    _tokenise,
    containment_proposal_grounding,
    question_scope,
    triage_pairs,
)


def test_single_digit_values_are_retained_and_answers_differ() -> None:
    assert "4" in _content_tokens("Support is 4 hours.")

    batch = {
        "entities": [{"name": "support", "kind": "core:standard"}],
        "points": [
            {"content": "Support is 4 hours.",
             "about_entities": ["support"]},
            {"content": "Support is 8 hours.",
             "about_entities": ["support"]},
        ],
        "events": [], "operators": [], "relations": [],
    }
    scopes = question_scope(batch, [])
    answers = [a["answer"] for a in scopes[0]["assertions"]]
    assert answers == [frozenset({"4"}), frozenset({"8"})]

    verdicts, _stats = triage_pairs(scopes)
    assert len(verdicts) == 1
    assert verdicts[0]["answers_differ"] is True
    assert verdicts[0]["verdict"] != "neutral"


def test_thousands_separator_is_preserved_as_one_number() -> None:
    assert _tokenise("2,000 seats") == _tokenise("2000 seats") == ["2000", "seats"]
    clauses = _split_clauses_with_tokens(
        "Harbor contains 2,000 seats.", frozenset({"harbor", "2000", "seats"}))
    assert clauses[0][1] == ("harbor", "contains", "2000", "seats")
    assert len(_split_clauses_with_tokens(
        "Unlike 2024, Harbor contains Quickstart.",
        frozenset({"harbor", "quickstart"}))) == 2


def test_cased_tokens_keep_a_one_character_name_distinct() -> None:
    assert _cased_tokens("Product Y") == ["Product", "Y"]
    assert not _mentions_name(
        _cased_tokens("We shipped Product X"), _cased_tokens("Product Y"))


def test_dotted_abbreviations_do_not_inject_sentence_tokens() -> None:
    assert _sentence_tokens(
        "Harbor, e.g. the flagship product, contains Quickstart."
    ) == [["Harbor", "the", "flagship", "product", "contains", "Quickstart"]]
    assert _sentence_tokens("The U.S. team has Quickstart.") == [
        ["The", "team", "has", "Quickstart"]]
    assert _sentence_tokens(
        "The service is hosted in the U.S. Platform teams shipped it."
    ) == [["The", "service", "is", "hosted", "in", "the"],
          ["Platform", "teams", "shipped", "it"]]
    assert _sentence_tokens("Hosted in the U.S.") == [["Hosted", "in", "the"]]
    eg_tokens = _sentence_tokens("We support deployments, e.g. Quickstart.")
    assert eg_tokens == [["We", "support", "deployments", "Quickstart"]]
    assert _mentions_name(eg_tokens[0], _cased_tokens("Quickstart"))
    assert _sentence_tokens("We shipped Product X. Then Harbor arrived.") == [
        ["We", "shipped", "Product", "X"], ["Then", "Harbor", "arrived"]]
    assert _tokenise("Option A. Support is 4.") == [
        "option", "a", "support", "is", "4"]
    assert _tokenise("The U.S.'s policy contains Quickstart.") == [
        "the", "policy", "contains", "quickstart"]
    assert _tokenise("The U.S's policy contains Quickstart.") == [
        "the", "policy", "contains", "quickstart"]
    assert _tokenise("The U.S.'S policy contains Quickstart.") == [
        "the", "policy", "contains", "quickstart"]
    assert _cased_tokens("Harbor\u2019s features") == ["Harbor's", "features"]
    assert _tokenise("The U.S.\u2018s policy contains Quickstart.") == [
        "the", "policy", "contains", "quickstart"]
    assert _tokenise("The U.S.\u02bcs policy contains Quickstart.") == [
        "the", "policy", "contains", "quickstart"]
    assert _tokenise("We shipped to the U.S.A yesterday.") == [
        "we", "shipped", "to", "the", "yesterday"]
    assert _sentence_tokens("We shipped to the U.S.A yesterday.") == [
        ["We", "shipped", "to", "the", "yesterday"]]
    assert _sentence_tokens("Hosted in the U.S, and more.") == [
        ["Hosted", "in", "the", "and", "more"]]
    data_tokens = _sentence_tokens(
        "Data came from the U.S. Platform teams adopted it.")
    assert data_tokens == [["Data", "came", "from", "the"],
                           ["Platform", "teams", "adopted", "it"]]
    assert not _mentions_name(data_tokens[1], _cased_tokens("Platform"))
    assert _sentence_tokens(
        "We ship in the U.S. Platform teams use it.") == [
            ["We", "ship", "in", "the"], ["Platform", "teams", "use", "it"]]
    assert [
        chunk for chunk, _ in _split_sentences(
            "According to the U.S. Treasury, Harbor contains Quickstart.")
        if chunk.strip()
    ] == ["According to the U.S. Treasury, Harbor contains Quickstart"]
    false_containment_batch = {
        "points": [{"content": (
            "Quickstart is part of the U.S. Harbor launched it."),
                    "about_entities": []}],
        "events": [],
    }
    assert _states_containment(
        false_containment_batch, {"items": set()},
        "Quickstart", "Harbor") is None
    guarded_batch = {
        "points": [{"content": (
            "If the plan for Acme, Inc. Enterprise includes Harbor, "
            "Harbor contains Quickstart."), "about_entities": []}],
        "events": [],
    }
    assert _states_containment(
        guarded_batch, {"items": set()}, "Quickstart", "Harbor") is None
    multi_abbrev_batch = {
        "points": [{"content": "Acme Co. Ltd contains Quickstart.",
                    "about_entities": []}],
        "events": [],
    }
    assert _states_containment(
        multi_abbrev_batch, {"items": set()},
        "Quickstart", "Acme Co. Ltd") == "contains"
    assert _tokenise("U.S.A cost") == ["cost"]
    assert _tokenise("U.S.A's") == []
    assert _sentence_tokens("A.B.C. Next") == [["Next"]]
    assert _sentence_tokens("U.S.A, and more") == [["and", "more"]]
    assert "platform teams shipped it" in _build_source_sentence_index(
        ["The service is hosted in the U.S. Platform teams shipped it."])
    for opener, close in (
        (" ", ""),
        (", ", ""),
        ("\u00a0", ""),
        (" \u201c", "\u201d"),
        (" \u2018", "\u2019"),
    ):
        assert _sentence_tokens(
            f"We benchmarked Acme, Inc.{opener}Platform teams shipped "
            f"hot-region compaction.{close}"
        ) == [
            ["We", "benchmarked", "Acme", "Inc"],
            ["Platform", "teams", "shipped", "hot-region", "compaction"]]


def test_containment_evidence_does_not_cross_an_initialism_boundary() -> None:
    for text in (
        "Harbor launched in the U.S. Acme says it contains Quickstart.",
        "Harbor is available in the U.S. The document says it includes "
        "Quickstart.",
    ):
        batch = {
            "points": [{"content": text, "about_entities": []}],
            "events": [],
        }
        grounded = containment_proposal_grounding(
            batch, src="Harbor", dst="Quickstart", predicate="hasPart")
        assert grounded["grounded"] is False


def test_preposition_before_a_multi_token_container_is_not_a_subject() -> None:
    batch = {
        "points": [{"content": "The plan for Product Y has Quickstart.",
                    "about_entities": []}],
        "events": [],
    }
    assert _states_containment(
        batch, {"items": set()}, "Quickstart", "Product Y") is None
