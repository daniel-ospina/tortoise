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

from tortoise import selfhost_llm as llm

ROOT = Path(__file__).resolve().parent.parent


def _stub_tags(name="llama3.2"):
    def _get(url, timeout):
        return {"models": [{"name": name}]}
    return _get


def _stub_unreachable(url, timeout):
    raise ConnectionError("refused")


class TestHostedProviderKeyDetection:
    def test_first_registered_key_wins(self):
        result = llm.detect_hosted_provider({"OPENROUTER_API_KEY": "a",
                                              "OPENAI_API_KEY": "o"})
        assert result == {"provider": "openrouter", "model": None,
                          "source": "OPENROUTER_API_KEY"}

    def test_empty_key_is_not_a_provider(self):
        assert llm.detect_hosted_provider({"DEEPSEEK_API_KEY": ""}) is None

    def test_anthropic_key_is_not_a_provider(self):
        # #722: no tortoise provider reads ANTHROPIC_API_KEY — it must not
        # report an available provider the daemon cannot route.
        assert llm.detect_hosted_provider({"ANTHROPIC_API_KEY": "sk-x"}) is None

    def test_every_reported_provider_key_is_one_the_daemon_consumes(self):
        from tortoise.ingest import _PROVIDERS

        real_keys = {key_env for _url, key_env in _PROVIDERS.values() if key_env}
        reported = {key_env for _name, key_env in llm.hosted_providers()}
        assert reported == real_keys


class TestOllamaDetection:
    def test_base_urls_honour_ollama_host(self):
        urls = llm.ollama_base_urls({"OLLAMA_HOST": "localhost:9999"})
        assert urls == ["http://localhost:9999"]

    def test_default_base_is_the_one_the_consumer_dials(self):
        assert llm.ollama_base_urls({}) == ["http://localhost:11434"]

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


class TestDetectionOrder:
    def test_hosted_key_wins_over_ollama(self):
        result = llm.detect_byo_llm(
            {"OPENAI_API_KEY": "o"}, http_get=_stub_tags())
        assert result["provider"] == "openai"

    def test_ollama_when_no_hosted_key(self):
        result = llm.detect_byo_llm({}, http_get=_stub_tags("m"))
        assert result["provider"] == llm.PROVIDER_OLLAMA
        assert result["model"] == "m"

    def test_none_is_a_dict_not_none(self):
        result = llm.detect_byo_llm({}, http_get=_stub_unreachable)
        assert result == {"provider": None, "model": None, "source": None}


class TestSignalNeverLeaksSecrets:
    def test_signal_never_contains_the_key_value(self):
        result = llm.detect_hosted_provider({"OPENAI_API_KEY": "sk-SUPER-SECRET"})
        message = llm.byo_llm_signal(result)
        assert "sk-SUPER-SECRET" not in message
        assert "openai" in message.lower()

    def test_none_signal_is_actionable(self):
        message = llm.byo_llm_signal(
            {"provider": None, "model": None, "source": None})
        assert "none detected" in message.lower()
        # names only keys the daemon can actually use
        assert "OPENAI_API_KEY" in message
        assert "ANTHROPIC_API_KEY" not in message

    def test_emit_prints_to_stderr_and_returns_the_result(self, capsys):
        result = llm.emit_byo_llm_signal({"OPENAI_API_KEY": "sk-x"})
        assert result["provider"] == "openai"
        err = capsys.readouterr().err
        assert "BYO-LLM" in err
        assert "sk-x" not in err


class TestInitSecretsProgram:
    """The compose init-secrets service's OWN program, executed for real."""

    def _run(self, secrets_dir, env_overrides, preamble=""):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        program = compose["services"]["init-secrets"]["command"][0]
        env = {"PATH": os.environ.get("PATH", ""),
               "SECRETS_DIR": str(secrets_dir),
               **env_overrides}
        return subprocess.run([sys.executable, "-c", preamble + program],
                              env=env, capture_output=True, text=True)

    def test_generates_private_secrets_idempotently(self, tmp_path):
        r = self._run(tmp_path, {})
        assert r.returncode == 0, r.stderr
        pw_file = tmp_path / "falkordb_password"
        pw = pw_file.read_text().strip()
        assert len(pw) >= 32
        # the URI form is the percent-encoded password the daemon decodes back
        assert (tmp_path / "falkordb_password_uri").read_text().strip() == quote(pw, safe="")
        assert (tmp_path / "tortoise_api_key").read_text().strip()
        # final modes are private (the transient window before write_secret's
        # chmod is closed by the program's os.umask — asserted separately)
        assert pw_file.stat().st_mode & 0o777 == 0o600
        assert tmp_path.stat().st_mode & 0o777 == 0o700
        # idempotent: a re-run never rotates existing secrets
        r2 = self._run(tmp_path, {"FALKORDB_PASSWORD": "rotated"})
        assert r2.returncode == 0, r2.stderr
        assert pw_file.read_text().strip() == pw

    def test_umask_is_set_before_any_secret_is_written(self, tmp_path):
        # the program chmods AFTER write_text, so the only thing closing the
        # transient world-readable window is os.umask(0o077) at the top; the
        # final-mode assertions above cannot see a deleted umask call.
        preamble = (
            "import os\n"
            "_real_umask = os.umask\n"
            "def _record_umask(v):\n"
            "    open(os.environ['UMASK_LOG'], 'w').write(str(v))\n"
            "    return _real_umask(v)\n"
            "os.umask = _record_umask\n"
        )
        log = tmp_path / "umask.log"
        r = self._run(tmp_path / "secrets", {"UMASK_LOG": str(log)},
                      preamble=preamble)
        assert r.returncode == 0, r.stderr
        assert log.read_text().strip() == str(0o077)

    def test_external_falkordb_host_never_adopts_a_stale_local_uri(
            self, tmp_path):
        # a non-local FALKORDB_HOST means the operator points at an external
        # DB; a stale local docker:// URI must not become the sidecar's password
        r = self._run(tmp_path, {
            "FALKORDB_HOST": "db.example.com",
            "ADOPT_DB_URI": "docker://:legacy@localhost:6379/tortoise"})
        assert r.returncode == 0, r.stderr
        pw = (tmp_path / "falkordb_password").read_text().strip()
        assert pw != "legacy"
        assert len(pw) >= 32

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

    def test_a_remote_uri_password_is_not_adopted_for_the_local_sidecar(self, tmp_path):
        # a host `.env` may point at an unrelated external DB — its password
        # must neither become this sidecar's password nor abort the stack
        r = self._run(tmp_path, {"ADOPT_DB_URI":
                                 "redis://:p@ss w0rd@db.example.com:6379/tortoise"})
        assert r.returncode == 0, r.stderr
        pw = (tmp_path / "falkordb_password").read_text().strip()
        assert "p@ss w0rd" not in pw
        assert len(pw) >= 32

    def test_ollama_model_honours_ollama_host(self, monkeypatch):
        # detection reports the OLLAMA_HOST source — the consumer OllamaModel
        # must dial that same server
        from tortoise.models import OllamaModel

        monkeypatch.setenv("OLLAMA_HOST", "http://ollama:11434/")
        assert OllamaModel(id="m").base_url == "http://ollama:11434"
        # a whitespace-only value is unset, not "http://"
        monkeypatch.setenv("OLLAMA_HOST", "   ")
        assert OllamaModel(id="m").base_url == "http://localhost:11434"
        # explicit base_url still wins
        assert OllamaModel(id="m", base_url="http://127.0.0.1:9999").base_url == (
            "http://127.0.0.1:9999")

    def test_external_falkordb_password_is_not_adopted_for_the_local_sidecar(
            self, tmp_path):
        r = self._run(tmp_path, {"FALKORDB_HOST": "db.example.com",
                                 "FALKORDB_PASSWORD": "ext$pw with space"})
        assert r.returncode == 0, r.stderr
        pw = (tmp_path / "falkordb_password").read_text().strip()
        assert pw != "ext$pw with space"
        assert len(pw) >= 32

    def test_local_falkordb_password_is_still_adopted(self, tmp_path):
        r = self._run(tmp_path, {"FALKORDB_HOST": "localhost",
                                 "FALKORDB_PASSWORD": "legacy-pw"})
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "falkordb_password").read_text().strip() == "legacy-pw"

    def test_detection_never_raises_when_the_registry_is_unavailable(
            self, monkeypatch, capsys):
        def _boom():
            raise ImportError("registry unavailable")
        monkeypatch.setattr(llm, "hosted_providers", _boom)
        assert llm.detect_hosted_provider({"OPENAI_API_KEY": "k"}) is None
        # and the none-signal still builds, without the key list
        message = llm.byo_llm_signal({"provider": None, "model": None,
                                      "source": None})
        assert "none detected" in message.lower()

    def test_emit_fails_open_even_if_the_registry_breaks(self, monkeypatch, capsys):
        def _boom():
            raise ImportError("registry unavailable")
        monkeypatch.setattr(llm, "hosted_providers", _boom)
        # no real network probe: a developer machine with local Ollama
        # listening would otherwise make this test return `ollama`
        monkeypatch.setattr(llm, "detect_ollama", lambda *a, **k: None)
        result = llm.emit_byo_llm_signal({"OLLAMA_HOST": "http://127.0.0.1:1"})
        assert result == {"provider": None, "model": None, "source": None}
        assert "BYO-LLM" in capsys.readouterr().err

    def test_no_hardcoded_default_password_in_shipped_config(self):
        assert "--requirepass falkordb" not in (ROOT / "docker-compose.yml").read_text()
        assert "FALKORDB_PASSWORD=falkordb" not in (ROOT / ".env.example").read_text()

    def test_compose_forwards_byo_llm_knobs_into_the_daemon(self):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        env = compose["services"]["tortoise"]["environment"]
        for _name, key_env in llm.hosted_providers():
            assert env.get(key_env) == "${" + key_env + ":-}", key_env
        assert env.get("OLLAMA_HOST") == "${OLLAMA_HOST:-}"
        assert env.get("TORTOISE_API_KEY") == "${TORTOISE_API_KEY:-}"
        # a host-side `.env` TORTOISE_DB_URI points at localhost (= the container
        # itself) and must never be forwarded into the daemon
        assert "TORTOISE_DB_URI" not in env
