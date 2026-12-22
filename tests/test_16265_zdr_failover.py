"""#16265 Workstream A — Western ZDR failover adapters + guarded deploy plumbing.

One coarse behaviour suite per functionality:
  * Fireworks/Together request shape (own endpoints, bearer key, JSON mode,
    temperature 0, suppression, NO OpenRouter provider block, cache-hit usage),
  * strict ordered 3-tier failover Fireworks -> Together -> strict-ZDR
    OpenRouter on 429/5xx/402 and stall cooldown, never round-robin,
  * zero spill to deepseek-direct when a Western ZDR key is configured,
  * legacy DeepSeek/OpenRouter/Venice resolution and rotation unchanged,
  * #8133 registry + deploy provenance lockstep.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import requests

from tests._provider_env import pin_provider_routing_env
from tortoise.model_adapters import (
    _PROVIDER_KEY_ENV,
    _PROVIDER_NAMES,
    _SPEC_FAMILY_PROVIDERS,
    FireworksModel,
    RotatingModel,
    RoutingModel,
    TogetherModel,
    _reset_failover_cooldown,
    build_extractor_model,
    resolve_extractor_provider,
)

FW_URL = "https://api.fireworks.ai/inference/v1/chat/completions"
TG_URL = "https://api.together.xyz/v1/chat/completions"
OR_URL = "https://openrouter.ai/api/v1/chat/completions"
FW_MODEL = "accounts/fireworks/models/deepseek-v4p1-flash"
TG_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    pin_provider_routing_env(monkeypatch)
    _reset_failover_cooldown()
    for var in (
        "TORTOISE_OPENROUTER_ZDR",
        "TORTOISE_OPENROUTER_PROVIDER_ROUTING",
        "TORTOISE_FIREWORKS_MODEL",
        "TORTOISE_TOGETHER_MODEL",
        "TORTOISE_EXTRACTOR_PROVIDER",
        "TORTOISE_EXTRACT_MODEL",
        "TORTOISE_EXTRACTOR_FAILOVER_COOLDOWN",
        "TORTOISE_JSON_MODE",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    _reset_failover_cooldown()


class _Resp:
    def __init__(self, status=200, payload=None, body=""):
        self.status_code = status
        self._payload = payload
        self.text = body

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._payload


def _ok(payload_model="served", usage=None):
    return {
        "model": payload_model,
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 2},
    }


def _error(status, body=""):
    return _Resp(status=status, payload=None, body=body)


def _install_post(monkeypatch, handler):
    calls: list[dict] = []

    def fake_post(self_or_url, *args, **kwargs):
        url = args[0] if args else self_or_url
        headers = kwargs.get("headers", {})
        body = kwargs.get("json", {})
        calls.append({"url": url, "headers": headers, "body": body})
        return handler(url, body, len(calls) - 1)

    monkeypatch.setattr(requests.Session, "post", fake_post)
    return calls


def test_western_adapters_request_shape_no_openrouter_provider_block(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    # OpenRouter ZDR/routing env must NEVER leak a provider block to these lanes.
    monkeypatch.setenv("TORTOISE_OPENROUTER_ZDR", "1")
    monkeypatch.setenv(
        "TORTOISE_OPENROUTER_PROVIDER_ROUTING",
        json.dumps({"only": ["Fireworks"], "allow_fallbacks": False}),
    )
    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))

    for cls, url, key, expected_model in (
        (FireworksModel, FW_URL, "fw-key", FW_MODEL),
        (TogetherModel, TG_URL, "tg-key", TG_MODEL),
    ):
        out = cls("deepseek/deepseek-v4-flash", disable_reasoning=True).complete(
            system="Return a JSON object", user="u")
        assert out == "ok"
        call = calls[-1]
        assert call["url"] == url
        assert call["headers"]["Authorization"] == f"Bearer {key}"
        body = call["body"]
        assert body["model"] == expected_model
        assert body["temperature"] == 0.0
        assert body["response_format"] == {"type": "json_object"}
        if cls is FireworksModel:
            assert body["reasoning_effort"] == "none"
            assert "reasoning" not in body
        else:
            assert body["reasoning"] == {"enabled": False}
            assert "reasoning_effort" not in body
        assert "provider" not in body


@pytest.mark.parametrize(
    "cls", [FireworksModel, TogetherModel], ids=["fireworks", "together"])
def test_western_adapters_send_no_reasoning_fields_when_reasoning_enabled(
        monkeypatch, cls):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))

    assert cls("deepseek/deepseek-v4-flash",
               disable_reasoning=False).complete(system="s", user="u") == "ok"
    body = calls[-1]["body"]
    assert "reasoning" not in body
    assert "reasoning_effort" not in body


@pytest.mark.parametrize(
    "cls", [FireworksModel, TogetherModel], ids=["fireworks", "together"])
def test_western_adapters_thinking_budget_precedes_disable_reasoning(
        monkeypatch, cls):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))

    assert cls("deepseek/deepseek-v4-flash", thinking_budget=64,
               disable_reasoning=True).complete(system="s", user="u") == "ok"
    body = calls[-1]["body"]
    assert body["reasoning"] == {"max_tokens": 64}
    assert "reasoning_effort" not in body


def test_western_adapters_honour_snapshot_env_overrides(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("TORTOISE_FIREWORKS_MODEL", "accounts/fireworks/models/snapshot-x")
    monkeypatch.setenv("TORTOISE_TOGETHER_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash-x")
    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))

    assert FireworksModel("deepseek/deepseek-v4-flash").complete(
        system="s", user="u") == "ok"
    assert TogetherModel("deepseek/deepseek-v4-flash").complete(
        system="s", user="u") == "ok"
    assert calls[0]["body"]["model"] == "accounts/fireworks/models/snapshot-x"
    assert calls[1]["body"]["model"] == "deepseek-ai/DeepSeek-V4.1-Flash-x"


def test_western_adapters_extract_cache_hit_tokens(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    payloads = iter([
        _ok(usage={"prompt_tokens": 10, "completion_tokens": 2,
                   "prompt_tokens_details": {"cached_tokens": 7}}),
        _ok(usage={"prompt_tokens": 12, "completion_tokens": 2,
                   "prompt_cache_hit_tokens": 5}),
    ])
    _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=next(payloads)))

    fw = FireworksModel("deepseek/deepseek-v4-flash")
    fw.complete(system="s", user="u")
    assert fw.last_cache_hit_tokens == 7

    tg = TogetherModel("deepseek/deepseek-v4-flash")
    tg.complete(system="s", user="u")
    assert tg.last_cache_hit_tokens == 5


def _western_model(monkeypatch, *, cooldown_s=300):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_FAILOVER_COOLDOWN", str(cooldown_s))
    return build_extractor_model("deepseek/deepseek-v4-flash", max_tokens=100)


def test_ordered_three_tier_pool_prefers_primary_when_healthy(monkeypatch):
    model = _western_model(monkeypatch)
    assert isinstance(model, RoutingModel)
    assert not isinstance(model, RotatingModel)
    assert [a.provider for a in (model.primary, model.fallback, model.tertiary)] == [
        "fireworks", "together", "openrouter"]
    assert model.primary.id == FW_MODEL
    assert model.fallback.id == TG_MODEL
    assert model.tertiary.id == "deepseek/deepseek-v4-flash"

    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))
    assert model.complete(system="s", user="u") == "ok"
    assert [c["url"] for c in calls] == [FW_URL]
    assert model.route == "fireworks"
    assert model.last_route == "fireworks"
    assert model.failover_used is False


@pytest.mark.parametrize("status", [429, 500, 503])
def test_transient_primary_fails_over_to_secondary_only(monkeypatch, status):
    model = _western_model(monkeypatch)

    def handler(url, body, idx):
        if url == FW_URL:
            return _error(status)
        return _Resp(payload=_ok())

    calls = _install_post(monkeypatch, handler)
    assert model.complete(system="s", user="u") == "ok"
    assert [c["url"] for c in calls] == [FW_URL, TG_URL]
    assert model.route == "together"
    assert model.last_route == "together"
    assert model.failover_used is True


def test_billing_exhaustion_on_both_falls_to_strict_zdr_openrouter(monkeypatch):
    model = _western_model(monkeypatch)
    monkeypatch.setenv("TORTOISE_OPENROUTER_ZDR", "1")
    monkeypatch.setenv(
        "TORTOISE_OPENROUTER_PROVIDER_ROUTING",
        json.dumps({
            "only": ["Fireworks", "Together", "Baseten", "DeepInfra"],
            "allow_fallbacks": False,
        }),
    )

    def handler(url, body, idx):
        if url in (FW_URL, TG_URL):
            return _error(402)
        return _Resp(payload=_ok())

    calls = _install_post(monkeypatch, handler)
    assert model.complete(system="s", user="u") == "ok"
    assert [c["url"] for c in calls] == [FW_URL, TG_URL, OR_URL]
    provider = calls[-1]["body"]["provider"]
    assert provider["zdr"] is True
    assert provider["data_collection"] == "deny"
    assert provider["allow_fallbacks"] is False
    assert model.route == "openrouter"


def test_auth_failure_is_fatal_no_spill(monkeypatch):
    model = _western_model(monkeypatch)
    calls = _install_post(monkeypatch, lambda url, body, idx: _error(401))
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert [c["url"] for c in calls] == [FW_URL]


def test_stall_circuit_breaker_skips_wedged_lanes_in_order(monkeypatch):
    model = _western_model(monkeypatch)
    model.note_stall("fireworks")
    calls = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))
    assert model.complete(system="s", user="u") == "ok"
    assert [c["url"] for c in calls] == [TG_URL]

    model.note_stall("together")
    calls2 = _install_post(monkeypatch, lambda url, body, idx: _Resp(payload=_ok()))
    assert model.complete(system="s", user="u") == "ok"
    assert [c["url"] for c in calls2] == [OR_URL]


def test_two_consecutive_stalls_down_a_lane_even_with_zero_cooldown(monkeypatch):
    class _Stub:
        def __init__(self, provider):
            self.provider = provider
            self.calls = 0
            self.close = lambda: None

        def complete(self, *, system, user, max_tokens=None):
            self.calls += 1
            return f"{self.provider}:ok"

    primary, secondary, tertiary = (
        _Stub("fireworks"), _Stub("together"), _Stub("openrouter"))
    model = RoutingModel(primary, secondary, tertiary=tertiary, cooldown_s=0)
    model.note_stall("fireworks")
    model.note_stall("fireworks")
    assert model.complete(system="s", user="u") == "together:ok"
    assert primary.calls == 0
    assert secondary.calls == 1


def test_western_chain_never_spills_to_deepseek_direct(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw-key")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")

    assert resolve_extractor_provider() == (
        "fireworks", ["fireworks", "together", "openrouter"])

    model = build_extractor_model("deepseek/deepseek-v4-flash")

    def handler(url, body, idx):
        if url in (FW_URL, TG_URL, OR_URL):
            return _error(402)
        return _Resp(payload=_ok())

    calls = _install_post(monkeypatch, handler)
    with pytest.raises(requests.HTTPError):
        model.complete(system="s", user="u")
    assert all("api.deepseek.com" not in c["url"] for c in calls)

    # Together-only (plus legacy DeepSeek key) also excludes deepseek-direct.
    monkeypatch.delenv("FIREWORKS_API_KEY")
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert resolve_extractor_provider() == ("together", ["together"])


def test_explicit_western_provider_missing_key_fails_closed(monkeypatch):
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "fireworks")
    with pytest.raises(ValueError, match="FIREWORKS_API_KEY"):
        resolve_extractor_provider()
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "together")
    with pytest.raises(ValueError, match="TOGETHER_API_KEY"):
        resolve_extractor_provider()


def test_explicit_western_provider_orders_chain_without_legacy_lanes(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "fireworks")
    assert resolve_extractor_provider() == (
        "fireworks", ["fireworks", "together", "openrouter"])
    monkeypatch.setenv("TORTOISE_EXTRACTOR_PROVIDER", "together")
    assert resolve_extractor_provider() == (
        "together", ["together", "fireworks", "openrouter"])


def test_non_flash_spec_does_not_leak_openrouter_id_to_western_lanes(monkeypatch):
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw")
    monkeypatch.setenv("TOGETHER_API_KEY", "tg")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    model = build_extractor_model("deepseek/deepseek-v4-pro")
    assert isinstance(model, RoutingModel)
    assert model.primary.provider == "openrouter"
    assert model.primary.id == "deepseek/deepseek-v4-pro"
    assert model.fallback is None and model.tertiary is None

    # A Western-only deployment cannot serve a non-flash spec unless the
    # snapshot override names a slug the provider serves — fail loud at build,
    # never send an OpenRouter id that 404s fatally at call time.
    monkeypatch.delenv("OPENROUTER_API_KEY")
    with pytest.raises(ValueError, match="TORTOISE_FIREWORKS_MODEL"):
        build_extractor_model("deepseek/deepseek-v4-pro")
    monkeypatch.setenv("TORTOISE_FIREWORKS_MODEL", "accounts/fireworks/models/pro-x")
    tuned = build_extractor_model("deepseek/deepseek-v4-pro")
    assert tuned.primary.id == "accounts/fireworks/models/pro-x"


def test_ask_lane_error_names_only_ask_routable_providers(monkeypatch):
    # VENICE is an ask provider, but cannot serve qwen; its key must not be
    # named as missing and Western keys (not in the ask enum) must not either.
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw")
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY") as exc:
        from tortoise.model_adapters import resolve_reader_provider
        resolve_reader_provider("qwen/qwen3.8-max")
    assert "FIREWORKS_API_KEY" not in str(exc.value)
    assert "TOGETHER_API_KEY" not in str(exc.value)


def test_legacy_providers_keep_existing_resolution_and_rotation(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or")
    monkeypatch.setenv("VENICE_API_KEY", "vz")
    assert resolve_extractor_provider() == (
        "deepseek-direct", ["deepseek-direct", "openrouter", "venice"])
    model = build_extractor_model("deepseek/deepseek-v4-flash")
    assert isinstance(model, RotatingModel)
    assert [p.provider for p in model.providers] == [
        "venice", "openrouter", "deepseek-direct"]

    # Two-provider legacy path still builds the existing RoutingModel shape.
    monkeypatch.delenv("VENICE_API_KEY")
    model2 = build_extractor_model("deepseek/deepseek-v4-flash")
    assert isinstance(model2, RoutingModel)
    assert model2.primary.provider == "deepseek-direct"
    assert model2.fallback.provider == "openrouter"
    assert model2.tertiary is None


def test_registry_and_deploy_provenance_lockstep():
    from tortoise import ingest, sdk

    assert _PROVIDER_KEY_ENV["fireworks"] == "FIREWORKS_API_KEY"
    assert _PROVIDER_KEY_ENV["together"] == "TOGETHER_API_KEY"
    assert "fireworks" in _PROVIDER_NAMES and "together" in _PROVIDER_NAMES
    assert "venice" not in _PROVIDER_NAMES  # #8133 asymmetry preserved
    assert {"fireworks", "together"} <= _SPEC_FAMILY_PROVIDERS["deepseek"]

    assert ingest._PROVIDERS["fireworks"][1] == "FIREWORKS_API_KEY"
    assert ingest._PROVIDERS["together"][1] == "TOGETHER_API_KEY"
    assert sdk._SESSION_LLM_PROVIDER_PRIORITY == (
        "openrouter", "deepseek", "openai", "gemini", "venice",
        "fireworks", "together")
    assert sdk._SESSION_LLM_DEFAULT_MODELS["fireworks"] == FW_MODEL
    assert sdk._SESSION_LLM_DEFAULT_MODELS["together"] == TG_MODEL

    root = Path(__file__).resolve().parent.parent
    manifest = (root / ".github/scripts/fly-managed-secrets.txt").read_text()
    workflow = (root / ".github/workflows/deploy-hosted.yml").read_text()
    fly = (root / "fly.toml").read_text()

    for name in ("FIREWORKS_API_KEY", "TOGETHER_API_KEY"):
        assert any(
            line.split()[:2] == [name, f"gh-secret:{name}"]
            for line in manifest.splitlines()
        )
        assert f"{name}: ${{{{ secrets.{name} }}}}" in workflow
        assert f'ARGS+=({name}="$' + name + '")' in workflow
        assert f'GH_PRESENT="$GH_PRESENT {name}"' in workflow

    assert any(
        line.split()[:2] == ["TORTOISE_OPENROUTER_ZDR", "fly-toml-env"]
        for line in manifest.splitlines()
    )
    assert any(
        line.split()[:2] == ["TORTOISE_OPENROUTER_PROVIDER_ROUTING", "fly-toml-env"]
        for line in manifest.splitlines()
    )
    assert 'TORTOISE_OPENROUTER_ZDR = "1"' in fly
    assert 'allow_fallbacks' in fly
    # The versioned session model default follows the same priority order as
    # sdk._SESSION_LLM_PROVIDER_PRIORITY, so setting a Western-only key cannot
    # ship an openrouter-prefixed override that makes sdk raise.
    assert "TORTOISE_SESSION_LLM_MODEL=fireworks:accounts/fireworks/models/deepseek-v4p1-flash" in workflow
    assert "TORTOISE_SESSION_LLM_MODEL=together:deepseek-ai/DeepSeek-V4.1-Flash" in workflow
