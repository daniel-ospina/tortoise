"""Synthetic transport and payload controls for the extractor development screen."""
from __future__ import annotations

import json
import os

import pytest

from tools import extractor_pair as pair
from tortoise import extractor_v2 as v2
from tortoise import s2_decision_seam as seam
from tortoise.model_adapters import EXTRACTION_EVAL_MODELS
from tortoise.token_rates import price_tokens


def test_routes_and_cache_prices(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-test")
    studio = "ws-test.ap-southeast-1.maas.aliyuncs.com"
    for key, (host, wire, price) in {
        "deepseek-v4.1-flash": ("api.deepseek.com", "deepseek-flash", 1.353),
        "qwen4-35b-a3b": (studio, "qwen4-35b-a3b", .3915),
        "qwen3-32b": (studio, "qwen3-32b", .80),
        "qwen4-35b-a3b-deepinfra": ("api.deepinfra.com", "Qwen/Qwen4-35B-A3B", .3915),
        "qwen4-35b-a3b-openrouter": ("openrouter.ai", "qwen/qwen4-35b-a3b", .3915),
        "qwen3-32b-openrouter": ("openrouter.ai", "qwen/qwen3-32b", .36),
    }.items():
        model = EXTRACTION_EVAL_MODELS[key]()
        from unittest.mock import Mock
        response = Mock()
        response.json.return_value = {"model": wire, "choices": [{"message": {"content": "ok"}}]}
        post = Mock(return_value=response)
        monkeypatch.setattr(model._session, "post", post)
        assert model.complete(system="ping", user="ping") == "ok"
        assert post.call_args.args[0].startswith(f"https://{host}/")
        body = post.call_args.kwargs["json"]
        assert body["model"] == wire
        if host == studio:
            assert body["enable_thinking"] is False
        if host != "openrouter.ai":
            assert "provider" not in body
        usd, entry = price_tokens(model.provider, wire, prompt_tokens=10**6,
                                  completion_tokens=10**6, cache_hit_tokens=500_000)
        assert usd == price and entry["verified_on"] == "2026-12-29"
    assert pair._charge("perplexity", "pplx-decider-flash-v1.3", {"input_tokens": 1})["usd"] == "1E-8"
    assert pair._charge("openrouter", "qwen/qwen3-32b", {
        "prompt_tokens": 10, "completion_tokens": 1})["usd"] is None


def test_perplexity_attribution_and_rejection():
    spec = seam.resolve_provider("pplx-decider-flash-v1.3")
    assert seam._provider_url(spec) == "https://api.perplexity.ai/v1/decisions"

    def respond(payload):
        state = payload["state"]["items"]
        assert len(state) == 2
        assert all("`items[1].text`" in q["instructions"] for q in payload["questions"].values())
        return {"answers": {"keep_c0": {"type": "noul", "noul": .99 if state[1]["text"] == "x" else False},
                            "atomic_c0": {"type": "score", "score": 3}},
                "usage": {"input_tokens": 600}}

    verdicts, stats = seam.vet_verdicts([{"id": t, "text": t} for t in "xy"],
                                        provider=spec, transport=respond)
    assert [(v["id"], v["outcome"]) for v in verdicts] == [("x", "KEEP")]
    assert stats["cost_usd"] == pytest.approx(.000012)
    assert "y" in stats["degraded"]
    for answers in ({"kind_c0": {"type": "choice", "choice": "invented"}},
                    {"kind_c1": {"type": "choice", "choice": "a"}}):
        assigned, stats = seam.classify_tail(
            [("id", "x", ["a", "b"])], provider=spec,
            transport=lambda payload, answers=answers: {"answers": answers})
        assert not assigned and (stats["schema_rejects"] or stats["unavailable"])
    # A valid answer beside an unrequested key must fail closed, not bind.
    assigned, stats = seam.classify_tail(
        [("id", "x", ["a", "b"])], provider=spec,
        transport=lambda payload: {"answers": {
            "kind_c0": {"type": "choice", "choice": "a"},
            "kind_c1": {"type": "choice", "choice": "a"}}})
    assert not assigned and stats["unavailable"] == 1
    assert "answer keys differ" in (stats["unavailable_reason"] or "")


def test_unexpected_answer_keys_fail_closed_for_both_experimental_providers(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_EXPERIMENT", "option_bc")
    for provider in ("typesafe", "perplexity"):
        spec = seam.resolve_provider(provider)
        answers = {"kind_c0": {"type": "choice", "choice": "a"},
                   "kind_c1": {"type": "choice", "choice": "a"}}
        assigned, stats = seam.classify_tail(
            [("id", "x", ["a", "b"])], provider=spec,
            transport=lambda payload, answers=answers: {"answers": answers})
        assert not assigned and stats["unavailable"] == 1
        assert "answer keys differ" in (stats["unavailable_reason"] or "")


def test_identity_can_only_propose_and_holds_on_failure(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_EXPERIMENT", "option_bc")
    monkeypatch.setenv(seam.PROVIDER_ENV, "perplexity")
    search = {"entities": [{"id": "one", "name": "Blue", "kind": "core:plan"}]}
    offered = []
    choice = {"label": "candidate_0"}

    def respond(payload, **_kw):
        question, = payload["questions"].values()
        offered.append(sorted(question["criteria"]))
        return {"answers": {"kind_c0": {"type": "choice", "choice": choice["label"]}}}

    monkeypatch.setattr(seam, "_http_post", respond)
    # A closed-choice proposal still goes through the verified resolver path.
    result = v2.resolve_entities([{"name": "Red", "kind": "core:plan"}], search,
                                 model=object())
    assert result["map"]["Red"]["id"] == "one" and not result["held"]
    # A hard veto on the proposed target holds it; nothing is created.
    result = v2.resolve_entities([{"name": "Red", "kind": "core:plan"}], search,
                                 model=object(), facts={"one": {"retired": True}})
    assert [h["reason"] for h in result["held"]] == ["vetoed"]
    assert not result["map"] and not result["new"]
    for label in ("invented", "hold"):
        choice["label"] = label
        result = v2.resolve_entities([{"name": "Red", "kind": "core:plan"}], search,
                                     model=object())
        assert result["held"] and not result["map"] and not result["new"]
    assert offered == [["candidate_0", "hold", "new"]] * 4


def test_three_arms_keep_mechanical_turn_and_only_repair_gaps(monkeypatch):
    text = "Retry 12."
    case = {"id": "smoke", "input_tokens": 3, "conversation": [{"role": "user", "content": text}],
            "protected": {"retry": ["points", {"content": text}]},
            "forbidden": {"wrong": ["points", {"content": "Retry 13."}]}, "bad_merges": []}
    monkeypatch.setattr(v2, "_default_kind_classifier", lambda *a, **kw: object())
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_EXTRACTOR_EXPERIMENT", raising=False)
    assert not v2._s3_dispatch_jev_enabled() and not v2._s2_seam_armed()

    def respond(payload, **kwargs):
        answers = {key: {"type": q["type"], "choice": "mechanical", "score": 3, "noul": .99}
                   for key, q in payload["questions"].items()}
        return {"answers": answers, "usage": {"input_tokens": 60}}

    monkeypatch.setattr(seam, "_http_post", respond)
    for arm in pair.ARMS:
        model = EXTRACTION_EVAL_MODELS["deepseek-v4.1-flash"]()
        seen = []

        def complete(*, system, user, seen=seen, model=model, **kwargs):
            seen.append(system)
            model.last_prompt_tokens = 100
            model.last_completion_tokens = 10
            model.usage_sink(provider=model.provider, model_id=model.id,
                             usage={"prompt_tokens": 100, "completion_tokens": 10})
            if "STORY SUMMARIZER" in system:
                return text
            if "GRAPH MAPPER" in system:
                assert text in user
                return json.dumps({"points": [{"content": text, "quote": text,
                                                "pointKind": "statement"}]})
            return "{}"

        monkeypatch.setattr(model, "complete", complete)
        row = pair._run(case, arm, model, "perplexity")
        assert not row["errors"], row
        assert not row["missed_protected"] and not row["false_positives"]
        assert row["cost_usd"] and row["by_stage"]["s2"]
        assert row["amplification"] == row["total_tokens"] / 3
        spec = seam.resolve_provider("perplexity")
        assert {key: row["env"][key] for key in pair.PINNED_ENV} == pair.PINNED_ENV
        assert row["env"]["TORTOISE_EXTRACTOR_EXPERIMENT"] == arm
        assert row["env"]["TORTOISE_DECISION_PROVIDER"] == "perplexity"
        assert row["env"][seam.MODEL_ENV] == spec.model
        assert row["env"][seam.BASE_URL_ENV] == spec.base_url
        assert not row["served_mismatches"]
        assert sum("GRAPH MAPPER" in s for s in seen) == 1
        assert any("STORY SUMMARIZER" in s for s in seen) == (arm == "option_a")
        assert any("GAP REVIEWER" in s for s in seen) == (arm == "option_a")
        assert row["classify_enabled"] == (arm == "option_bc")
        if arm == "option_bc":
            assert row["shadow"]["labels"] == {"0": "mechanical"}
        else:
            assert row["shadow"] is None


def test_ambient_switches_cannot_move_an_arm(monkeypatch):
    monkeypatch.setenv("TORTOISE_PARTIAL_GAP_FILL", "0")
    monkeypatch.setenv("TORTOISE_VET", "1")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv("TORTOISE_STATE_VALUE_VERBATIM", "0")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_ESCALATE", "0")
    monkeypatch.setenv("TORTOISE_S3_DISPATCH_STAGE1", "0")
    monkeypatch.delenv("TORTOISE_EXTRACTOR_EXPERIMENT", raising=False)
    case = {"id": "flags", "conversation": [{"role": "user", "content": "Retry 12."}],
            "protected": {}, "forbidden": {}, "bad_merges": []}
    seen = {}

    class Model:
        last_served_model = None
        provider = "deepseek-direct-peak"
        id = "deepseek-flash"

        def complete(self, *, system, user, max_tokens=None):
            seen.update({key: os.environ.get(key) for key in pair.PINNED_ENV})
            return "{}"

    row = pair._run(case, "option_a", Model(), "perplexity")
    assert seen == pair.PINNED_ENV
    assert row["env"]["TORTOISE_EXTRACTOR_EXPERIMENT"] == "option_a"
    assert {key: row["env"][key] for key in pair.PINNED_ENV} == pair.PINNED_ENV


def test_served_substitution_and_incomplete_tokens_stop_the_run(monkeypatch):
    flash = {"prompt_tokens": 100, "completion_tokens": 10}
    requested = pair._charge("deepseek-direct-peak", "deepseek-flash", flash,
                             served="deepseek-flash")
    assert requested["usd"] == "0.000042" and requested["served"] == "deepseek-flash"
    substituted = pair._charge("deepseek-direct-peak", "deepseek-flash", flash,
                               served="deepseek-pro")
    assert substituted["served"] == "deepseek-pro" and substituted["usd"] is None
    # A cost-only usage block (OpenRouter without token counts) leaves the token
    # totals unknown, and the stop condition refuses it rather than passing.
    cost_only = pair._charge("openrouter", "qwen/qwen3-32b", {"cost": 0.01})
    assert cost_only["usd"] == "0.01" and cost_only["prompt"] is None
    good = {"errors": [], "cost_usd": "0.1", "truncated": False, "schema_rejects": 0,
            "total_tokens": 30, "input_tokens": 10, "amplification": 3.0,
            "served_mismatches": []}
    assert not pair._incomplete(good)
    assert pair._incomplete(dict(good, total_tokens=None))
    assert pair._incomplete(dict(good, amplification=None))
    assert pair._incomplete(dict(good, served_mismatches=[["deepseek-flash", "deepseek-pro"]]))
    assert not pair._incomplete(dict(good, input_tokens=None, amplification=None))

    # The chat transport keeps the served identity the provider echoed.
    monkeypatch.setenv("DASHSCOPE_WORKSPACE_ID", "ws-test")
    from unittest.mock import Mock
    model = EXTRACTION_EVAL_MODELS["qwen4-35b-a3b"]()
    response = Mock()
    response.json.return_value = {"model": "qwen4-35b-a3b-preview",
                                  "choices": [{"message": {"content": "ok"}}]}
    monkeypatch.setattr(model._session, "post", Mock(return_value=response))
    assert model.complete(system="ping", user="ping") == "ok"
    assert model.last_served_model == "qwen4-35b-a3b-preview"


def test_grounded_document_repair_and_negative_controls(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_EXPERIMENT", "option_b")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    text = "Every annual renewal requires written approval from two voting directors."
    false = "Renewals require only one vote."
    calls = []

    class Model:
        def complete(self, *, system, user, max_tokens=None):
            if "GRAPH MAPPER" in system:
                calls.append("map")
                return "{}"
            calls.append("repair")
            assert "GAP REVIEWER" in system and text in system
            return json.dumps({"points": [
                {"pointKind": "statement", "content": value, "quote": value}
                for value in (text, false)]})

    result = v2.extract_session_v2(Model(), [{"role": "user", "content": text}],
                                   extract_mode="document")
    assert not result["errors"] and calls == ["map", "repair"]
    case = {"protected": {"approval": ["points", {"content": text}]},
            "forbidden": {"fabrication": ["points", {"content": false}]},
            "bad_merges": [["Red", "one"]]}
    row = pair._diagnose(case, result)
    assert not row["missed_protected"] and not row["false_positives"]
    result["payload"]["points"] = [{"content": false}]
    result["resolution"] = [{"name": "Red", "resolves_to": "one"}]
    row = pair._diagnose(case, result)
    assert row["missed_protected"] == ["approval"]
    assert row["false_positives"] == ["fabrication"] and row["bad_merges"] == [["Red", "one"]]


def test_bc_uses_closed_nli_and_identity_without_bypassing_confirmation(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_EXPERIMENT", "option_bc")
    monkeypatch.setenv(seam.PROVIDER_ENV, "perplexity")
    monkeypatch.setattr(seam, "is_available", lambda: True)

    def respond(payload, **kw):
        key, = payload["questions"]
        criteria = payload["questions"][key]["criteria"]
        answer = "replacement" if key == "rel_c0" else "candidate_1"
        assert answer in criteria and "new" not in criteria
        return {"answers": {key: {"type": "choice", "choice": answer}}}

    monkeypatch.setattr(seam, "_http_post", respond)
    decider, armed, _ = v2._arm_s3_decider()
    assert armed and not decider.confirms_on_write
    answers, _ = decider([("x", "A: One. B: Now two.",
                           ["neutral", "entailment", "contradiction", "replacement"])])
    assert answers == {"x": "replacement"}
    search = {"entities": [{"id": "one", "name": "Blue", "kind": "dev:person"},
                           {"id": "two", "name": "Blue", "kind": "ops:person"}]}
    result = v2.resolve_entities([{"name": "Blue", "kind": "core:person"}],
                                 search, model=object())
    assert result["map"]["Blue"]["id"] == "two"


def test_experiment_receipts_and_decision_context(monkeypatch):
    from tests.eval.write_path import runner

    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.setenv("TORTOISE_S2_DECISION_SEAM", "0")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_EXPERIMENT", "option_bc")
    receipt = runner.extractor_arm_readback()
    assert receipt["vet_enabled"] and not runner._validate_arm_block(receipt)
    receipt["env"].pop("TORTOISE_EXTRACTOR_EXPERIMENT")
    assert runner._validate_arm_block(receipt)
    for provider in ("perplexity", "typesafe"):
        spec = seam.resolve_provider(provider)
        state = [{"id": "q", "text": "element id=c0"}, {"id": "c0", "text": "answer"}]
        payload = seam._build_request(spec, state, {
            "rel_0": {"instructions": seam.RELEVANCE_SCORE_QUESTION.format(cid="c0")}})
        instructions = payload["questions"]["rel_0"]["instructions"]
        assert "`items[0].text`" in instructions and "`items[1].text`" in instructions
        assert "element id=" not in instructions and payload["state"]["items"] == state
    assert pair._charge("typesafe", "jev-latest", {"input_tokens": 10**6})["usd"] == "0.042"
