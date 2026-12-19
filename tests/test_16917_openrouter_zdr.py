"""#16917 — OpenRouter Zero-Data-Retention + provider routing (off by default).

One behaviour, asserted at the wire body the adapter actually sends: with no
environment configured the request is unchanged (no ``provider`` object); with
``TORTOISE_OPENROUTER_ZDR`` the OpenRouter body carries ``zdr: true`` and
``data_collection: "deny"``; with a routing JSON object it is merged into the
same block and cannot weaken the ZDR keys; non-OpenRouter routes never get the
block.
"""
from __future__ import annotations

import json

import pytest
import requests

from tortoise.model_adapters import (
    DeepSeekDirectModel,
    OpenRouterModel,
    VeniceModel,
)


class _Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {
            "choices": [{"message": {"content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
        }


def _capture_body(monkeypatch):
    bodies: list[dict] = []

    def fake(self_or_url, *args, **kwargs):
        bodies.append(kwargs.get("json", {}))
        return _Resp()

    monkeypatch.setattr(requests.Session, "post", fake)
    return bodies


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("TORTOISE_OPENROUTER_ZDR", "TORTOISE_OPENROUTER_PROVIDER_ROUTING"):
        monkeypatch.delenv(var, raising=False)
    yield


def test_no_provider_block_by_default_and_on_non_openrouter_routes(monkeypatch):
    bodies = _capture_body(monkeypatch)
    OpenRouterModel("deepseek/deepseek-v4-flash").complete(system="s", user="u")
    assert "provider" not in bodies[0]

    # Even with ZDR on, the Venice / DeepSeek-direct endpoints get no block.
    monkeypatch.setenv("TORTOISE_OPENROUTER_ZDR", "1")
    VeniceModel("deepseek/deepseek-v4-flash").complete(system="s", user="u")
    DeepSeekDirectModel("deepseek-v4-flash").complete(system="s", user="u")
    assert "provider" not in bodies[1]
    assert "provider" not in bodies[2]


def test_zdr_and_routing_are_sent_on_the_openrouter_route(monkeypatch):
    bodies = _capture_body(monkeypatch)
    monkeypatch.setenv("TORTOISE_OPENROUTER_ZDR", "1")
    monkeypatch.setenv(
        "TORTOISE_OPENROUTER_PROVIDER_ROUTING",
        json.dumps({"order": ["deepseek"], "allow_fallbacks": False,
                    # a routing blob cannot weaken the ZDR constraint
                    "zdr": False, "data_collection": "allow"}))
    OpenRouterModel("deepseek/deepseek-v4-flash").complete(system="s", user="u")
    assert bodies[0]["provider"] == {
        "order": ["deepseek"],
        "allow_fallbacks": False,
        "zdr": True,
        "data_collection": "deny",
    }


def test_malformed_routing_is_ignored_with_no_provider_block(monkeypatch):
    bodies = _capture_body(monkeypatch)
    monkeypatch.setenv("TORTOISE_OPENROUTER_PROVIDER_ROUTING", "{not json")
    OpenRouterModel("deepseek/deepseek-v4-flash").complete(system="s", user="u")
    assert "provider" not in bodies[0]
