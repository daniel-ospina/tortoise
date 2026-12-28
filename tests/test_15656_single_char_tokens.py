"""``#15656`` — one-character tokens survive tokenisation.

``_TOKEN_RE`` used to require a second character, dropping every single-digit
value (``4`` / ``8``) from every token view, so a real value change looked like a
restatement. And a thousands-grouped number lost its leading digit (``2,000`` ->
``000``).
"""
from __future__ import annotations

from tortoise.connection_dispatch import (
    _content_tokens,
    _tokenise,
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
