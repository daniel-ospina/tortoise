"""``#15635`` — connection-dispatch rung spend carries its cache split.

The dispatch receipt and the session row must agree call-for-call, and a warm
rung (provider-reported cache hits) must not be billed as all-miss input. These
tests walk the two live producers — the ``escalate`` rung (``llm_choice``) and
the ``jev`` rung (``s2_decision_seam`` → ``connection_dispatch``) — into
``stats["llm"]``: totals, per-route bucket, and the pricing provenance.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from tortoise import connection_dispatch, llm_choice
from tortoise import s2_decision_seam as seam
from tortoise.extractor_v2 import _empty_llm_stats, rollup_dispatch_spend
from tortoise.token_rates import price_tokens


class _CacheModel:
    """The one shape ``llm_choice`` asks of a chat model, with a cache split."""

    model = "deepseek-v4-flash"
    last_route = "deepseek"
    last_cost_usd = None
    last_prompt_tokens = 10_000
    last_completion_tokens = 500
    last_cache_hit_tokens = 8_000

    def complete(self, *, system: str, user: str, max_tokens: int) -> str:
        return "neutral" if "neutral" in user else "none"


def _nand_batch() -> dict:
    return {
        "entities": [{"name": "Tortoise",
                      "kind": "product-strategy:product"}],
        "points": [
            {"content": "Tortoise requires PostgreSQL for durable storage.",
             "pointKind": "statement", "about_entities": ["Tortoise"],
             "quote": "requires PostgreSQL"},
            {"content": "Tortoise never uses PostgreSQL for durable storage.",
             "pointKind": "statement", "about_entities": ["Tortoise"],
             "quote": "never uses PostgreSQL"},
        ],
        "events": [], "relations": [],
    }


def _answers(payload: dict) -> dict:
    """Answer every offered choice without proposing a graph-mutating label."""
    answers: dict = {}
    for name, question in (payload.get("questions") or {}).items():
        criteria = question.get("criteria") or {}
        keys = list(criteria)
        chosen = "neutral" if "neutral" in keys else (
            "none" if "none" in keys else (keys[0] if keys else None))
        probs = {k: 0.25 for k in keys}
        if chosen in probs:
            probs[chosen] = 0.5
        answers[name] = {"type": "choice", "choice": chosen,
                         "probabilities": probs}
    return answers


def test_escalate_rung_cache_split_reaches_session_totals_and_route_bucket():
    stats: dict = {}
    escalate = llm_choice.as_escalate(model=_CacheModel(), stats=stats)
    assert escalate("item", "the claim", ["neutral", "none"]) == "neutral"

    assert stats["prompt_cache_hit_tokens"] == 8_000
    assert stats["input_tokens"] == 10_000
    assert stats["output_tokens"] == 500

    llm = _empty_llm_stats()
    rollup_dispatch_spend(llm, None, stats)

    assert llm["prompt_tokens"] == 10_000
    assert llm["completion_tokens"] == 500
    assert llm["prompt_cache_hit_tokens"] == 8_000
    assert llm["prompt_cache_miss_tokens"] == 2_000
    bucket = llm["by_stage"]["dispatch_escalate"]["deepseek"][
        "deepseek-v4-flash"]
    assert bucket["prompt_cache_hit_tokens"] == 8_000
    assert bucket["prompt_cache_miss_tokens"] == 2_000
    assert bucket["prompt_tokens"] == 10_000
    # Priced from the committed table at the cache rate, not the miss rate.
    expected, _ = price_tokens(
        "deepseek", "deepseek-v4-flash", prompt_tokens=10_000,
        completion_tokens=500, cache_hit_tokens=8_000)
    assert expected is not None
    assert llm["cost_usd"] == pytest.approx(expected)
    assert bucket["cost_usd"] == pytest.approx(expected)
    assert llm["calls_priced_from_table"] == 1
    assert llm["cost_source"] == "table"
    assert llm["cost_complete"] is True


def test_jev_rung_cache_split_survives_dispatch_fold_unknown_pricing():
    """A live seam rung has no rate row: tokens and their split are kept, cost
    is declared unknown rather than zeroed."""
    def transport(payload: dict) -> dict:
        return {"model": "jev-1.14.0", "answers": _answers(payload),
                "usage": {"input_tokens": 500, "output_tokens": 40,
                          "prompt_cache_hit_tokens": 300}}

    decider = seam.dispatch_decider(provider="typesafe", transport=transport)
    out = connection_dispatch.dispatch_connections(_nand_batch(),
                                                   decider=decider)
    jev = out["stats"]["jev"]
    assert jev["calls"] >= 1
    assert jev["prompt_cache_hit_tokens"] == 300 * jev["calls"]
    assert jev["input_tokens"] == 500 * jev["calls"]
    assert jev["output_tokens"] == 40 * jev["calls"]

    llm = _empty_llm_stats()
    rollup_dispatch_spend(llm, out["stats"])
    assert llm["prompt_tokens"] == jev["input_tokens"]
    assert llm["completion_tokens"] == 40 * jev["calls"]
    assert llm["prompt_cache_hit_tokens"] == 300 * jev["calls"]
    assert llm["prompt_cache_miss_tokens"] == 200 * jev["calls"]
    bucket = llm["by_stage"]["dispatch_jev"]["typesafe"]["jev-1.14.0"]
    assert bucket["prompt_cache_hit_tokens"] == llm["prompt_cache_hit_tokens"]
    assert bucket["prompt_cache_miss_tokens"] == llm["prompt_cache_miss_tokens"]
    assert llm["cost_usd"] is None
    assert llm["cost_source"] == "unknown"
    assert llm["cost_complete"] is False


def test_dispatch_decider_merges_nli_and_classify_cache_split():
    """A single decider call carrying both an NLI row and a classify row sums
    the cache split across both halves instead of dropping either."""
    calls: list[dict] = []

    def transport(payload: dict) -> dict:
        calls.append(payload)
        return {"model": "jev-1.14.0", "answers": _answers(payload),
                "usage": {"input_tokens": 100, "output_tokens": 10,
                          "prompt_cache_hit_tokens": 60}}

    decider = seam.dispatch_decider(provider="typesafe", transport=transport)
    assignments, stats = decider([
        ("nli:1", "Tortoise ships Mondays. Tortoise never ships Mondays.",
         ["contradiction", "replacement", "entailment", "neutral"]),
        ("part_of:1", "Quickstart is part of Harbor.",
         ["Harbor", "none"]),
    ])
    assert len(calls) == 2
    assert set(assignments) == {"nli:1", "part_of:1"}
    assert stats["calls"] == 2
    assert stats["input_tokens"] == 200
    assert stats["output_tokens"] == 20
    assert stats["prompt_cache_hit_tokens"] == 120


def test_jev_rung_table_prices_cache_hits_through_closed_choice_fold():
    """The 3-round closed-choice fold carries the split and prices it at the
    cache rate."""
    def cached_decider(items):
        item_id, _text, offered = items[0]
        chosen = "neutral" if "neutral" in offered else (
            "none" if "none" in offered else offered[0])
        return {item_id: chosen}, {
            "calls": 1, "input_tokens": 10_000, "output_tokens": 500,
            "prompt_cache_hit_tokens": 8_000, "cost_usd": 0.0,
            "cost_reported": False,
            "provider": "deepseek", "model": "deepseek-v4-flash",
        }

    out = connection_dispatch.dispatch_connections(
        _nand_batch(), decider=cached_decider)
    jev = out["stats"]["jev"]
    assert jev["calls"] >= 1
    assert jev["prompt_cache_hit_tokens"] == 8_000 * jev["calls"]
    assert jev["input_tokens"] == 10_000 * jev["calls"]

    llm = _empty_llm_stats()
    rollup_dispatch_spend(llm, out["stats"])
    expected, _ = price_tokens(
        "deepseek", "deepseek-v4-flash",
        prompt_tokens=jev["input_tokens"],
        completion_tokens=jev["output_tokens"],
        cache_hit_tokens=jev["prompt_cache_hit_tokens"])
    assert expected is not None
    assert llm["cost_usd"] == pytest.approx(expected)
    assert llm["prompt_cache_hit_tokens"] == jev["prompt_cache_hit_tokens"]
    assert llm["prompt_cache_miss_tokens"] == (
        jev["input_tokens"] - jev["prompt_cache_hit_tokens"])
    assert llm["cost_complete"] is True
    assert llm["cost_source"] == "table"

    # An inconsistent split (hits > prompt) falls back to no cache information
    # rather than pricing a negative miss.
    clamped = _empty_llm_stats()
    rollup_dispatch_spend(clamped, None, {
        "calls": 1, "input_tokens": 100, "output_tokens": 10,
        "prompt_cache_hit_tokens": 500, "cost_usd": 0.0,
        "cost_reported": False,
        "provider": "deepseek", "model": "deepseek-v4-flash",
    })
    assert clamped["prompt_cache_hit_tokens"] == 0
    assert clamped["prompt_cache_miss_tokens"] == 100


def test_capture_session_llm_carries_the_escalate_rung_cache_split(monkeypatch):
    """End to end through the real SDK capture door: the escalate rung's warm
    reads reach ``stats["llm"]`` (totals and per-route bucket)."""
    import tortoise.sdk as sdk_mod
    from tortoise.sdk import TortoiseSDK

    claim_a = "Tortoise requires PostgreSQL for durable storage."
    claim_b = "Tortoise never uses PostgreSQL for durable storage."
    embed = {
        "entities": [{"name": "Tortoise",
                      "kind": "product-strategy:product"}],
        "events": [],
        "points": [
            {"content": claim_a, "pointKind": "statement",
             "about_entities": ["Tortoise"], "quote": claim_a},
            {"content": claim_b, "pointKind": "statement",
             "about_entities": ["Tortoise"], "quote": claim_b},
        ],
        "operators": [], "chain_notes": [], "link_before_create": [],
        "relations": [],
    }

    class _Model:
        route = "mock"

        def complete(self, *, system, user, max_tokens=None):
            if "STORY SUMMARIZER" in system:
                return claim_a + " " + claim_b
            if "ENTITY RESOLUTION" in system:
                tail = user.split("NEW ENTITY NAMES:", 1)[-1]
                names = [ln.strip()[2:].strip() for ln in tail.splitlines()
                         if ln.strip().startswith("- ")]
                return json.dumps({"resolutions": [],
                                   "new": [n for n in names
                                           if n and n != "(none)"]})
            return json.dumps(embed)

    armed: list[dict] = []

    def fake_as_escalate(model=None, *, model_id_override=None, stats=None):
        def escalate(item_id: str, text: str, offered):
            stats["attempted"] = int(stats.get("attempted") or 0) + 1
            stats["calls"] = int(stats.get("calls") or 0) + 1
            stats["input_tokens"] = int(stats.get("input_tokens") or 0) + 1_000
            stats["output_tokens"] = int(stats.get("output_tokens") or 0) + 50
            stats["prompt_cache_hit_tokens"] = (
                int(stats.get("prompt_cache_hit_tokens") or 0) + 600)
            stats["provider"] = "deepseek"
            stats["model"] = "deepseek-v4-flash"
            return None

        armed.append(stats)
        return escalate

    monkeypatch.setattr(llm_choice, "as_escalate", fake_as_escalate)
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "1")
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
        monkeypatch.setattr(sdk_mod, "_V2SessionMock", _Model)
        sdk = TortoiseSDK(db_path=str(Path(tmp) / "t.db"))
        res = sdk._capture_session(
            [{"role": "user", "content": claim_a + " " + claim_b}])

    assert armed, "the escalate rung was never armed"
    esc = (res["connection_dispatch"]["stats"].get("escalate") or {})
    calls = int(esc.get("calls") or 0)
    assert calls >= 1, esc
    llm = res["stats"]["llm"]
    assert llm["prompt_cache_hit_tokens"] == 600 * calls
    assert llm["prompt_cache_miss_tokens"] == 400 * calls
    assert llm["completion_tokens"] == 50 * calls
    bucket = llm["by_stage"]["dispatch_escalate"]["deepseek"][
        "deepseek-v4-flash"]
    assert bucket["prompt_cache_hit_tokens"] == 600 * calls
    assert bucket["prompt_cache_miss_tokens"] == 400 * calls
    assert bucket["calls"] == calls
    assert bucket["calls_without_cost"] == 0
    expected, _ = price_tokens(
        "deepseek", "deepseek-v4-flash", prompt_tokens=1_000 * calls,
        completion_tokens=50 * calls, cache_hit_tokens=600 * calls)
    assert expected is not None
    assert bucket["cost_usd"] == pytest.approx(expected)


def test_contradictory_cache_hit_is_clamped_per_call_not_per_rung():
    """One provider-contradictory row (hits > that call's prompt) is dropped
    rather than left to poison the rung aggregate, where the roll-up's clamp
    would zero every other call's valid warm reads."""
    class _Flaky(_CacheModel):
        n = 0

        def complete(self, *, system, user, max_tokens):
            self.n += 1
            if self.n == 1:
                self.last_prompt_tokens, self.last_cache_hit_tokens = 100, 500
            else:
                self.last_prompt_tokens, self.last_cache_hit_tokens = 1_000, 800
            return super().complete(system=system, user=user,
                                    max_tokens=max_tokens)

    stats: dict = {}
    escalate = llm_choice.as_escalate(model=_Flaky(), stats=stats)
    escalate("a", "the claim", ["neutral", "none"])
    escalate("b", "the claim", ["neutral", "none"])
    assert stats["input_tokens"] == 1_100
    assert stats["prompt_cache_hit_tokens"] == 800

    usages = iter([
        {"input_tokens": 100, "output_tokens": 10,
         "prompt_cache_hit_tokens": 500},
        {"input_tokens": 1_000, "output_tokens": 10,
         "prompt_cache_hit_tokens": 800},
    ])

    def transport(payload: dict) -> dict:
        return {"model": "jev-1.14.0", "answers": _answers(payload),
                "usage": next(usages)}

    decider = seam.dispatch_decider(provider="typesafe", transport=transport)
    _assignments, d_stats = decider([
        ("nli:1", "Tortoise ships Mondays. Tortoise never ships Mondays.",
         ["contradiction", "replacement", "entailment", "neutral"]),
        ("part_of:1", "Quickstart is part of Harbor.", ["Harbor", "none"]),
    ])
    assert d_stats["input_tokens"] == 1_100
    assert d_stats["prompt_cache_hit_tokens"] == 800


def test_provider_cache_spelling_and_malformed_hits():
    """The alternate provider spelling is read, and a negative/non-numeric hit
    count is an absence rather than a shaped number, in both producers."""
    def transport(payload: dict) -> dict:
        return {"model": "jev-1.14.0", "answers": _answers(payload),
                "usage": {"input_tokens": 1_000, "output_tokens": 10,
                          "prompt_tokens_details": {"cached_tokens": 700}}}

    items = [
        ("nli:1", "Tortoise ships Mondays. Tortoise never ships Mondays.",
         ["contradiction", "replacement", "entailment", "neutral"]),
        ("part_of:1", "Quickstart is part of Harbor.", ["Harbor", "none"]),
    ]
    decider = seam.dispatch_decider(provider="typesafe", transport=transport)
    _assignments, stats = decider(items)
    assert stats["input_tokens"] == 2_000
    assert stats["prompt_cache_hit_tokens"] == 1_400

    bad = iter([
        {"input_tokens": 500, "output_tokens": 1,
         "prompt_cache_hit_tokens": -50},
        {"input_tokens": 500, "output_tokens": 1,
         "prompt_tokens_details": {"cached_tokens": "junk"}},
    ])
    decider2 = seam.dispatch_decider(
        provider="typesafe",
        transport=lambda payload: {"model": "jev-1.14.0",
                                   "answers": _answers(payload),
                                   "usage": next(bad)})
    _assignments2, bad_stats = decider2(items)
    assert bad_stats["input_tokens"] == 1_000
    assert bad_stats.get("prompt_cache_hit_tokens", 0) == 0

    class _OddModel(_CacheModel):
        last_cache_hit_tokens = True

    esc_stats: dict = {}
    llm_choice.as_escalate(model=_OddModel(), stats=esc_stats)(
        "a", "the claim", ["neutral", "none"])
    assert esc_stats["input_tokens"] == 10_000
    assert esc_stats.get("prompt_cache_hit_tokens", 0) == 0
