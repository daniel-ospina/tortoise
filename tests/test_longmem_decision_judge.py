"""Hermetic tests for opt-in DecisionModelJudge in tools/longmem_eval/judge.py."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.longmem_eval import judge as lme_judge


def test_official_and_default_judge_models_unchanged():
    assert lme_judge.OFFICIAL_JUDGE_MODEL == "openai:gpt-4o-2024-08-06"
    assert lme_judge.DEFAULT_JUDGE_MODEL == "deepseek:deepseek-v4-flash"


def test_build_judge_decision_fails_closed_without_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(
        "tortoise.s2_decision_seam._dotenv_value", lambda _names: None)
    with pytest.raises(RuntimeError, match="no API key"):
        lme_judge.build_judge("decision:gemini")
    with pytest.raises(ValueError, match="must name a provider"):
        lme_judge.build_judge("decision:")


def test_decision_judge_all_categories_and_batching(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    seen_payloads: list[dict] = []

    def fake_transport(payload: dict) -> dict:
        seen_payloads.append(payload)
        qs = payload.get("questions") or {}
        answers = {}
        for name in qs:
            idx = int(name[1:])
            answers[name] = {
                "type": "choice",
                "choice": "yes" if idx % 2 == 0 else "no",
                "probabilities": {"yes": 0.9 if idx % 2 == 0 else 0.1,
                                  "no": 0.1 if idx % 2 == 0 else 0.9},
            }
        return {"model": "gemini-decision-1", "answers": answers,
                "usage": {"input_tokens": 50}}

    built = lme_judge.build_judge("decision:gemini")
    assert isinstance(built, lme_judge.DecisionModelJudge)
    assert built.provider == "decision:gemini"
    assert built.model_id == "decision:gemini/gemini-decision-1"

    j = lme_judge.DecisionModelJudge(
        "gemini", model_spec="decision:gemini", transport=fake_transport)
    categories = [
        ("single-session-user", False),
        ("single-session-assistant", False),
        ("multi-session", False),
        ("temporal-reasoning", False),
        ("knowledge-update", False),
        ("single-session-preference", False),
        ("single-session-user", True),
    ]
    for qtype, abst in categories:
        assert j.judge(
            question_type=qtype, question="q", answer="a",
            hypothesis="h", abstention=abst) is True
    assert j.ping("hello") == "yes"
    assert j.last_model_served == "gemini-decision-1"

    seen_payloads.clear()
    items = [
        {"question_type": categories[i % len(categories)][0],
         "abstention": categories[i % len(categories)][1],
         "question": f"q{i}", "answer": f"a{i}", "hypothesis": f"h{i}"}
        for i in range(25)
    ]
    verdicts = j.judge_batch(items, batch_size=12)
    assert len(verdicts) == 25
    assert len(seen_payloads) == 3  # 12 + 12 + 1
    assert verdicts[:12] == [i % 2 == 0 for i in range(12)]
    assert verdicts[12:24] == [i % 2 == 0 for i in range(12)]
    assert verdicts[24] is True

    with pytest.raises(ValueError, match="unknown question_type"):
        j.judge(
            question_type="bogus-category", question="q", answer="a",
            hypothesis="h", abstention=False)
    with pytest.raises(ValueError, match="batch_size"):
        j.judge_batch(items, batch_size=0)
