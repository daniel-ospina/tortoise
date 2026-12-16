"""#15905 Slice 1 — init-secrets volume + BYO-LLM auto-detection.

One coarse test file (the functionality grain, not per-shape pins): the
BYO-LLM detection pure functions (network stub, no sockets), the boot signal's
"never log a secret" contract, and the actual init-secrets bootstrap program
(the compose service's python script executed against a temp SECRETS_DIR) plus
the compose env contract that makes BYO-LLM reachable in the shipped channel.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import yaml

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


class TestInitSecretsProgram:
    """The compose init-secrets service's OWN program, executed for real."""

    def _run(self, secrets_dir, env_overrides):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        program = compose["services"]["init-secrets"]["command"][0]
        env = {"PATH": os.environ.get("PATH", ""),
               "SECRETS_DIR": str(secrets_dir),
               **env_overrides}
        return subprocess.run([sys.executable, "-c", program], env=env,
                              capture_output=True, text=True)

    def test_generates_private_secrets_idempotently(self, tmp_path):
        r = self._run(tmp_path, {})
        assert r.returncode == 0, r.stderr
        pw_file = tmp_path / "falkordb_password"
        pw = pw_file.read_text().strip()
        assert len(pw) >= 32
        # the URI form is the percent-encoded password the daemon decodes back
        assert (tmp_path / "falkordb_password_uri").read_text().strip() == quote(pw, safe="")
        assert (tmp_path / "tortoise_api_key").read_text().strip()
        # created private from the first syscall (umask), not after a chmod
        assert pw_file.stat().st_mode & 0o777 == 0o600
        assert tmp_path.stat().st_mode & 0o777 == 0o700
        # idempotent: a re-run never rotates existing secrets
        r2 = self._run(tmp_path, {"FALKORDB_PASSWORD": "rotated"})
        assert r2.returncode == 0, r2.stderr
        assert pw_file.read_text().strip() == pw

    def test_adopts_a_percent_encoded_uri_password(self, tmp_path):
        r = self._run(tmp_path, {
            "ADOPT_DB_URI": "docker://:p%40ss@localhost:6379/tortoise"})
        assert r.returncode == 0, r.stderr
        # adopted DECODED (same rule as config.parse_uri_userinfo) for the
        # sidecar, and re-encoded for the daemon's URI so both agree on 'p@ss'
        assert (tmp_path / "falkordb_password").read_text().strip() == "p@ss"
        assert (tmp_path / "falkordb_password_uri").read_text().strip() == "p%40ss"

    def test_refuses_a_password_the_sidecar_cannot_carry(self, tmp_path):
        # the falkordb image expands REDIS_ARGS unquoted — refuse loudly
        r = self._run(tmp_path, {"FALKORDB_PASSWORD": "has space"})
        assert r.returncode != 0
        assert "init-secrets" in r.stderr
        assert not (tmp_path / "falkordb_password").exists()

    def test_no_hardcoded_default_password_in_shipped_config(self):
        assert "--requirepass falkordb" not in (ROOT / "docker-compose.yml").read_text()
        assert "FALKORDB_PASSWORD=falkordb" not in (ROOT / ".env.example").read_text()

    def test_compose_forwards_byo_llm_knobs_into_the_daemon(self):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        env = compose["services"]["tortoise"]["environment"]
        for knob in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OLLAMA_HOST",
                     "LM_STUDIO_URL", "TORTOISE_API_KEY"):
            assert env.get(knob) == "${" + knob + ":-}", knob
        # a host-side `.env` TORTOISE_DB_URI points at localhost (= the container
        # itself) and must never be forwarded into the daemon
        assert "TORTOISE_DB_URI" not in env
