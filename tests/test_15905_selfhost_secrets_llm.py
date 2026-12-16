"""#15905 Slice 1 — init-secrets volume + BYO-LLM auto-detection.

One coarse test file (the functionality grain, not per-shape pins): the
BYO-LLM detection pure functions (network stub, no sockets), the boot signal's
"never log a secret" contract, and the shipped-artifact facts (compose has no
hardcoded `falkordb` password and carries the init-secrets volume + ollama
profile; the image creates /secrets; the quickstart documents the secret, the
detection order, and the `agent-host` exclusion).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tortoise import selfhost_llm as llm

ROOT = Path(__file__).resolve().parent.parent


def _stub_tags(name="llama3.2"):
    def _get(url, timeout):
        return {"models": [{"name": name}]}
    return _get


def _stub_unreachable(url, timeout):
    raise ConnectionError("refused")


class TestAnthropicAndOpenAIKeyDetection:
    def test_anthropic_key_present(self):
        result = llm.detect_anthropic({"ANTHROPIC_API_KEY": "sk-secret"})
        assert result == {"provider": llm.PROVIDER_ANTHROPIC, "model": None,
                          "source": "ANTHROPIC_API_KEY"}

    def test_anthropic_absent_or_blank(self):
        assert llm.detect_anthropic({}) is None
        assert llm.detect_anthropic({"ANTHROPIC_API_KEY": "   "}) is None

    def test_openai_key_present(self):
        result = llm.detect_openai({"OPENAI_API_KEY": "sk-secret"})
        assert result == {"provider": llm.PROVIDER_OPENAI, "model": None,
                          "source": "OPENAI_API_KEY"}

    def test_openai_absent(self):
        assert llm.detect_openai({}) is None


class TestOllamaDetection:
    def test_base_urls_honour_ollama_host_first(self):
        urls = llm.ollama_base_urls({"OLLAMA_HOST": "localhost:9999"})
        assert urls[0] == "http://localhost:9999"
        # the two in-container reachability defaults still follow.
        assert "http://host.docker.internal:11434" in urls
        assert "http://127.0.0.1:11434" in urls

    def test_base_urls_preserve_an_explicit_scheme(self):
        urls = llm.ollama_base_urls({"OLLAMA_HOST": "http://ollama:11434"})
        assert urls[0] == "http://ollama:11434"

    def test_detects_tags_with_model(self):
        result = llm.detect_ollama({}, http_get=_stub_tags("llama3.2"))
        assert result["provider"] == llm.PROVIDER_OLLAMA
        assert result["model"] == "llama3.2"
        assert result["source"].startswith("http://")

    def test_detects_server_with_no_models_pulled(self):
        def _get(url, timeout):
            return {"models": []}
        result = llm.detect_ollama({}, http_get=_get)
        assert result["provider"] == llm.PROVIDER_OLLAMA
        assert result["model"] is None

    def test_unreachable_is_none(self):
        assert llm.detect_ollama({}, http_get=_stub_unreachable) is None

    def test_non_json_tags_response_is_skipped(self):
        def _get(url, timeout):
            return {"not_models": []}
        assert llm.detect_ollama({}, http_get=_get) is None


class TestLMStudioDetection:
    def test_default_base(self):
        assert llm.lm_studio_base_url({}) == "http://localhost:1234/v1"

    def test_detects_models(self):
        def _get(url, timeout):
            assert url.endswith("/models")
            return {"data": [{"id": "model-1"}]}
        result = llm.detect_lm_studio({}, http_get=_get)
        assert result["provider"] == llm.PROVIDER_LM_STUDIO
        assert result["model"] == "model-1"

    def test_unreachable_is_none(self):
        assert llm.detect_lm_studio({}, http_get=_stub_unreachable) is None


class TestDetectionOrder:
    def test_anthropic_wins_over_openai(self):
        result = llm.detect_byo_llm(
            {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "o"},
            http_get=_stub_tags())
        assert result["provider"] == llm.PROVIDER_ANTHROPIC

    def test_openai_then_ollama_then_lm_studio(self):
        result = llm.detect_byo_llm({"OPENAI_API_KEY": "o"}, http_get=_stub_tags())
        assert result["provider"] == llm.PROVIDER_OPENAI

        result = llm.detect_byo_llm({}, http_get=_stub_tags("m"))
        assert result["provider"] == llm.PROVIDER_OLLAMA

        def _lm(_url, timeout):
            return {"data": [{"id": "m"}]}
        result = llm.detect_byo_llm({}, http_get=_lm)
        # ollama candidates are probed first and fail, then lm studio succeeds
        assert result["provider"] == llm.PROVIDER_LM_STUDIO

    def test_none_is_a_dict_not_none(self):
        result = llm.detect_byo_llm({}, http_get=_stub_unreachable)
        assert result == {"provider": None, "model": None, "source": None}


class TestSignalNeverLeaksSecrets:
    def test_signal_never_contains_the_key_value(self):
        result = llm.detect_anthropic({"ANTHROPIC_API_KEY": "sk-SUPER-SECRET"})
        message = llm.byo_llm_signal(result)
        assert "sk-SUPER-SECRET" not in message
        assert "anthropic" in message.lower()

    def test_none_signal_is_actionable(self):
        message = llm.byo_llm_signal(
            {"provider": None, "model": None, "source": None})
        assert "none detected" in message.lower()
        assert "ANTHROPIC_API_KEY" in message
        assert "OPENAI_API_KEY" in message

    def test_emit_prints_to_stderr_and_returns_the_result(self, capsys):
        result = llm.emit_byo_llm_signal({"ANTHROPIC_API_KEY": "sk-x"})
        assert result["provider"] == llm.PROVIDER_ANTHROPIC
        err = capsys.readouterr().err
        assert "BYO-LLM" in err
        assert "sk-x" not in err


class TestShippedArtifacts:
    def test_compose_has_no_hardcoded_falkordb_password(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        assert "--requirepass falkordb" not in compose
        assert "falkordb_password" in compose
        assert "tortoise-secrets" in compose
        assert "init-secrets" in compose
        assert "service_completed_successfully" in compose
        assert 'profiles: ["ollama"]' in compose
        assert "ollama-data" in compose
        # the adoption path decodes percent-encoded userinfo (same rule as
        # tortoise/config.py::parse_uri_userinfo), not a raw '@' split.
        assert "unquote(" in compose

    def test_compose_forwards_operator_env_into_the_daemon(self):
        # compose `.env` is interpolation-only: the BYO-LLM knobs and an
        # operator's adopted URI/API key reach the daemon only via this map.
        compose = (ROOT / "docker-compose.yml").read_text()
        for knob in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OLLAMA_HOST",
                     "LM_STUDIO_URL", "TORTOISE_DB_URI", "TORTOISE_API_KEY"):
            assert f'{knob}: "${{{knob}:-}}"' in compose, knob

    def test_env_example_ships_no_default_password(self):
        # `cp .env.example .env` + `docker compose up` must not adopt a known
        # default credential.
        env_example = (ROOT / ".env.example").read_text()
        assert "FALKORDB_PASSWORD=falkordb" not in env_example
        assert "docker://:falkordb@localhost:6379/tortoise" not in env_example
        assert "FALKORDB_PASSWORD=\n" in env_example

    def test_image_creates_the_secrets_mount_point(self):
        dockerfile = (ROOT / "Dockerfile.selfhost").read_text()
        assert "mkdir -p /secrets" in dockerfile

    def test_quickstart_documents_secrets_detection_and_agent_host_exclusion(self):
        quickstart = (ROOT / "docs" / "quickstart-selfhosted.md").read_text()
        assert "init-secrets" in quickstart
        assert "/secrets/falkordb_password" in quickstart
        assert "BYO-LLM" in quickstart
        assert "agent-host" in quickstart.lower()
        assert "LM Studio" in quickstart
