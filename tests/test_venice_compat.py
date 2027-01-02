"""Venice request defaults across the OpenAI-compatible callers."""
from __future__ import annotations

import pytest

from tortoise.ingest import build_model
from tortoise.models import OpenAICompatModel

VENICE = "https://api.venice.ai/api/v1"


@pytest.mark.parametrize("reasoning", [False, True])
def test_venice_ingest(reasoning):
    model = build_model("venice:deepseek-v4-flash", reasoning=reasoning)
    expected = {"include_venice_system_prompt": False}
    if not reasoning:
        expected["disable_thinking"] = True
    assert model.build_request("s", "u")["venice_parameters"] == expected


def test_venice_capture():
    capture = OpenAICompatModel(id="m", base_url=VENICE, api_key_env="VENICE_API_KEY")
    assert capture.build_request("s", "u")["venice_parameters"] == {
        "include_venice_system_prompt": False,
    }


def test_venice_reader(monkeypatch):
    from tools.longmem_eval.reader import build_reader

    monkeypatch.setenv("VENICE_API_KEY", "test")
    reader = build_reader("venice:m")
    assert reader._model.build_request("s", "u")["venice_parameters"] == {
        "include_venice_system_prompt": False,
    }


def test_venice_options_are_request_local():
    options = {"include_venice_system_prompt": True}
    model = OpenAICompatModel(id="m", base_url=VENICE, venice_parameters=options,
                              disable_reasoning=True)
    model.build_request("s", "u")["venice_parameters"].clear()
    assert options == {"include_venice_system_prompt": True}
    assert model.build_request("s", "u")["venice_parameters"] == {
        **options, "disable_thinking": True,
    }


def test_other_endpoints_do_not_receive_venice_defaults():
    for provider in ("openai", "openrouter", "deepseek", "gemini"):
        assert "venice_parameters" not in build_model(f"{provider}:m").build_request("s", "u")
    for url in ("https://custom.example/v1", "https://evil-venice.ai.example/v1",
                "https://api.venice.ai.example/v1", "https://api.venice.ai@other.example/v1"):
        model = OpenAICompatModel(id="m", base_url=url, api_key_env="VENICE_API_KEY")
        assert "venice_parameters" not in model.build_request("s", "u")
