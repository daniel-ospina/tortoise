"""Coverage for `tortoise init --api-key` validation branches (#707).

Validates that the CLI classifies validation responses correctly:
- 200 JSON → validated → config saved
- 401/403 → key rejected → hard fail, config NOT saved
- 403 GRAPH_SCOPED_TEAM_SURFACE → VALID graph-bound key → config saved (#15492)
- 404 → misconfigured URL → hard fail with distinct message, config NOT saved
- 5xx/429/408 → transient → retry once, then warn + save
- network errors / http.client failures → warn + save (offline)
- 200 with non-JSON body → unvalidated → hard fail, config NOT saved
- trailing-slash TORTOISE_API_URL → normalized before request
"""
from __future__ import annotations

import io
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from urllib.error import HTTPError, URLError  # noqa: I001
from http.client import IncompleteRead

from tortoise.__main__ import _resolve_config_path, main


def _http_error(code: int, msg: str = "err", body: bytes = b"") -> HTTPError:
    return HTTPError("https://api.premiselabs.co/v1/team", code, msg, {}, io.BytesIO(body))


def _ok_response(body: bytes = b'{"team": "premise"}') -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    return resp


def _global_cfg_path(tmp_path):
    # #10656 (option c): init --api-key writes the user-global store under
    # $HOME; the test cwd stays tmp_path so <cwd>/.tortoise is a separate path.
    return tmp_path / "home" / ".tortoise" / "credentials.json"


def _seed_global(tmp_path, payload: dict):
    cfg = _global_cfg_path(tmp_path)
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(payload))
    cfg.chmod(0o600)
    return cfg


class TestInitApiKeyValidation:
    def _run(self, monkeypatch, tmp_path, urlopen_mock):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.premiselabs.co")
        return main(["init", "--api-key", "tt_testkey"])

    def _config(self, tmp_path):
        cfg = _global_cfg_path(tmp_path)
        return cfg.read_text() if cfg.exists() else None

    # ── valid key (200) → saved ────────────────────────────────
    def test_valid_key_200_saves(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        cfg = self._config(tmp_path)
        assert cfg is not None
        assert '"api_key": "tt_testkey"' in cfg
        assert "API key validated" in capsys.readouterr().out

    # ── 401 / 403 → hard fail, no save ─────────────────────────
    def test_401_hard_fails_no_save(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(401, "Unauthorized", b'{"error":"bad key"}')) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 1
        assert self._config(tmp_path) is None
        err = capsys.readouterr().err
        assert "API rejected the key (401)" in err
        assert "Config NOT saved" in err

    def test_403_hard_fails_no_save(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(403, "Forbidden")) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 1
        assert self._config(tmp_path) is None
        assert "API rejected the key (403)" in capsys.readouterr().err

    def test_graph_scoped_key_403_is_valid_and_saves(self, monkeypatch, tmp_path, capsys):
        # #15492: /v1/team refuses a graph-bound key BY DESIGN (#2114) — that
        # 403 is a valid graph-scoped credential, not a rejected key.
        body = b'{"detail":{"error_code":"GRAPH_SCOPED_TEAM_SURFACE","message":"Graph-scoped keys cannot access team overview."}}'
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(403, "Forbidden", body)):
            rc = self._run(monkeypatch, tmp_path, None)
        assert rc == 0
        cfg = self._config(tmp_path)
        assert cfg is not None and '"api_key": "tt_testkey"' in cfg
        assert "graph-scoped" in capsys.readouterr().out
        # the machine-consumed --json surface reports the same verdict
        monkeypatch.setenv("HOME", str(tmp_path / "home2"))
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(403, "Forbidden", body)):
            rc = main(["init", "--api-key", "tk_graphscoped", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "connected"
        assert payload["graph_scoped"] is True
        assert payload["org_id"] is None
        saved = tmp_path / "home2" / ".tortoise" / "credentials.json"
        assert json.loads(saved.read_text())["api_key"] == "tk_graphscoped"

    # ── transient 5xx/429/408 → retry once → warn + save ───────
    def test_500_transient_retries_then_saves(self, monkeypatch, tmp_path, capsys):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[_http_error(500, "Internal Server Error"), _http_error(500, "Internal Server Error")],
        ) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        assert self._config(tmp_path) is not None
        assert urlopen.call_count == 2  # retried once before giving up
        out = capsys.readouterr().out
        assert "transient error" in out
        assert "Saving config anyway" in out

    def test_500_then_200_retry_succeeds(self, monkeypatch, tmp_path, capsys):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[_http_error(500, "Internal Server Error"), _ok_response()],
        ) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        assert self._config(tmp_path) is not None
        assert urlopen.call_count == 2
        assert "API key validated" in capsys.readouterr().out

    def test_429_transient_warns_saves(self, monkeypatch, tmp_path, capsys):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[_http_error(429, "Too Many Requests"), _http_error(429, "Too Many Requests")],
        ) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        assert self._config(tmp_path) is not None
        assert "Saving config anyway" in capsys.readouterr().out

    # ── 404 → misconfigured URL → hard fail, distinct message ─
    def test_404_misconfigured_url_hard_fails(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(404, "Not Found")) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 1
        assert self._config(tmp_path) is None
        err = capsys.readouterr().err
        assert "API URL appears misconfigured" in err
        assert "Config NOT saved" in err
        assert "API rejected the key" not in err  # distinct from key rejection

    # ── network error → warn + save ────────────────────────────
    def test_network_error_warns_saves(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=URLError("connection refused")) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        assert self._config(tmp_path) is not None
        out = capsys.readouterr().out
        assert "Could not reach" in out
        assert "Saving config anyway" in out

    # ── http.client failure (IncompleteRead) → warn + save ─────
    def test_http_client_exception_warns_saves(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=IncompleteRead(b"partial")) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 0
        assert self._config(tmp_path) is not None
        out = capsys.readouterr().out
        assert "Could not reach" in out
        assert "Saving config anyway" in out

    # ── 200 with non-JSON body → unvalidated → no save ─────────
    def test_non_json_200_not_saved(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response(b"<html>captive portal</html>")) as urlopen:
            rc = self._run(monkeypatch, tmp_path, urlopen)
        assert rc == 1
        assert self._config(tmp_path) is None
        err = capsys.readouterr().err
        assert "non-JSON response" in err
        assert "Config NOT saved" in err

    # ── trailing-slash base URL → normalized before request ────
    def test_trailing_slash_normalized(self, monkeypatch, tmp_path, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.premiselabs.co/")
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()) as urlopen:
            rc = main(["init", "--api-key", "tt_testkey"])
        assert rc == 0
        # Request went to a single-slash path, not //v1/team.
        req_url = urlopen.call_args.args[0].full_url
        assert req_url == "https://api.premiselabs.co/v1/team"
        # Saved config stores the normalized URL.
        cfg = self._config(tmp_path)
        assert cfg is not None
        assert '"api_url": "https://api.premiselabs.co"' in cfg


class TestInitApiKeyEnhancements:
    """#304: init --api-key output enhancements — --json / --harness / --write-mcp-config."""

    def _run(self, monkeypatch, tmp_path, argv):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.premiselabs.co")
        return main(argv)

    def _config(self, tmp_path):
        cfg = _global_cfg_path(tmp_path)
        return cfg.read_text() if cfg.exists() else None

    # ── --json success shape (agent consumption) ──────────────
    def test_json_output_valid_key(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response(b'{"org_id": "team123"}')):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)  # stdout is pure JSON
        assert out["status"] == "connected"
        assert out["org_id"] == "team123"
        assert out["api_url"] == "https://api.premiselabs.co"
        assert out["mcp"]["endpoint"] == "https://api.premiselabs.co/mcp/"
        # #5109: the --json path is machine-consumed by agents, so the header must
        # name the env var — a literal key here is the same leak as stdout.
        assert out["mcp"]["auth_header"] == "Bearer ${TORTOISE_API_KEY}"
        assert set(out["mcp"]["configs"]) == {"claude", "codex", "cursor", "pi"}
        claude = out["mcp"]["configs"]["claude"]
        assert claude["file"] == ".mcp.json"
        assert claude["config"]["mcpServers"]["tortoise"]["type"] == "http"
        assert claude["config"]["mcpServers"]["tortoise"]["headers"]["Authorization"] == "Bearer ${TORTOISE_API_KEY}"
        # cursor shape has no `type` field; codex is a command
        assert "type" not in out["mcp"]["configs"]["cursor"]["config"]["mcpServers"]["tortoise"]
        assert out["mcp"]["configs"]["codex"]["command"].startswith("codex mcp add tortoise")
        assert out["onboarding_prompt_url"] == "https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md"
        assert out["config_path"] == str(_global_cfg_path(tmp_path))
        assert out["next_steps"]
        # config saved to the global store with 600/700 perms, nothing in cwd
        cfg_path = _global_cfg_path(tmp_path)
        assert '"api_key": "tt_testkey"' in cfg_path.read_text()
        assert (cfg_path.stat().st_mode & 0o777) == 0o600
        assert (cfg_path.parent.stat().st_mode & 0o777) == 0o700
        assert not (tmp_path / ".tortoise").exists()

    # ── --json error shapes (all 5 paths → parseable JSON) ────
    def test_json_output_rejected_key(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(403, "Forbidden", b'{"error":"bad key"}')):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_bad", "--json"])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out == {"status": "error", "error": "key_rejected", "http_code": 403,
                       "message": "API rejected the key (403): {\"error\":\"bad key\"}"}
        assert self._config(tmp_path) is None  # hard fail → NOT saved

    def test_json_output_offline(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=URLError("connection refused")):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--json"])
        assert rc == 0  # warn + save (existing behavior)
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "error"
        assert out["error"] == "offline"
        assert "Could not reach" in out["message"]
        assert out["config_saved"] is True
        assert self._config(tmp_path) is not None  # saved anyway

    def test_json_output_transient(self, monkeypatch, tmp_path, capsys):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=[_http_error(500, "Internal Server Error"), _http_error(500, "Internal Server Error")],
        ):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "error"
        assert out["error"] == "transient"
        assert out["http_code"] == 500
        assert out["config_saved"] is True
        assert self._config(tmp_path) is not None

    def test_json_output_bad_url(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", side_effect=_http_error(404, "Not Found")):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--json"])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "error"
        assert out["error"] == "bad_url"
        assert self._config(tmp_path) is None

    # ── --harness filter ──────────────────────────────────────
    def test_harness_filter(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--harness", "claude"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Claude Code" in out
        assert '"type": "http"' in out
        assert "claude mcp add --transport http tortoise" in out
        assert "codex mcp add" not in out  # only the claude config
        assert "Cursor" not in out
        assert "[2] Codex" not in out
        assert "tortoise-onboarding/SKILL.md" in out

    # ── --write-mcp-config ────────────────────────────────────
    def test_write_mcp_config_creates_file(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--harness", "claude", "--write-mcp-config"])
        assert rc == 0
        mcp = json.loads((tmp_path / ".mcp.json").read_text())
        tortoise = mcp["mcpServers"]["tortoise"]
        assert tortoise["type"] == "http"
        assert tortoise["url"] == "https://api.premiselabs.co/mcp/"
        assert tortoise["headers"]["Authorization"] == "Bearer ${TORTOISE_API_KEY}"
        captured = capsys.readouterr()
        assert "Wrote MCP config" in captured.out
        # env-form config → 0600 perms + env-var guidance (#529 shapes, #981)
        assert (tmp_path / ".mcp.json").stat().st_mode & 0o777 == 0o600
        assert "No literal key in the file" in captured.out
        assert "export TORTOISE_API_KEY=" in captured.out

    def test_write_mcp_config_merges_existing(self, monkeypatch, tmp_path, capsys):
        (tmp_path / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "x"}}, "extra": 1}))
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--harness", "pi", "--write-mcp-config"])
        assert rc == 0
        mcp = json.loads((tmp_path / ".mcp.json").read_text())
        assert mcp["extra"] == 1  # other top-level keys preserved
        assert "other" in mcp["mcpServers"]  # other servers preserved
        assert mcp["mcpServers"]["tortoise"]["headers"]["Authorization"] == "Bearer ${TORTOISE_API_KEY}"
        assert "type" not in mcp["mcpServers"]["tortoise"]  # pi env form has no type
        # perms tightened to 0600 even on the merge path (#875 P2)
        assert (tmp_path / ".mcp.json").stat().st_mode & 0o777 == 0o600

    def test_write_mcp_config_no_harness_errors(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_testkey", "--write-mcp-config"])
        assert rc == 1
        assert "--harness required" in capsys.readouterr().err
        assert not (tmp_path / ".mcp.json").exists()

    def test_write_mcp_config_existing_tortoise_entry_warns(self, monkeypatch, tmp_path, capsys):
        # Pre-seed .tortoise with a DIFFERENT key so both runs validate
        # (otherwise the 2nd run short-circuits on already-connected).
        _seed_global(tmp_path, {"api_key": "tt_cfg", "api_url": "https://api.premiselabs.co"})
        (tmp_path / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": {"url": "old"}}}))
        # without --force: refused, file untouched
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--harness", "claude", "--write-mcp-config"])
        assert rc == 1
        assert "already configured" in capsys.readouterr().err
        assert '"url": "old"' in (tmp_path / ".mcp.json").read_text()
        # with --force: overwritten (different key so the 2nd run isn't
        # short-circuited by already-connected)
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey2", "--harness", "claude", "--write-mcp-config", "--force"])
        assert rc == 0
        assert '"url": "old"' not in (tmp_path / ".mcp.json").read_text()

    def test_write_mcp_config_codex_prints_command(self, monkeypatch, tmp_path, capsys):
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--harness", "codex", "--write-mcp-config"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "codex mcp add tortoise --url https://api.premiselabs.co/mcp/ --bearer-token-env-var TORTOISE_API_KEY" in out
        assert not (tmp_path / ".mcp.json").exists()  # codex is command-based

    def test_json_output_with_write_mcp_config_keeps_stdout_pure(self, monkeypatch, tmp_path, capsys):
        # --json + --write-mcp-config: status lines go to stderr so stdout
        # stays machine-parseable JSON (#875 P2).
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--json", "--harness", "claude", "--write-mcp-config"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)  # pure JSON despite the write
        assert out["status"] == "connected"
        assert (tmp_path / ".mcp.json").exists()
        assert (tmp_path / ".mcp.json").stat().st_mode & 0o777 == 0o600

    def test_json_output_with_write_mcp_config_codex_keeps_stdout_pure(self, monkeypatch, tmp_path, capsys):
        # #5109: the codex arm of _write_mcp_config_file emitted its three
        # status lines to stdout even under --json, so json.loads(stdout)
        # raised "Extra data" — the purity the claude arm above already pins.
        # Status must route through status_to_stderr on this arm too.
        with mock.patch("urllib.request.urlopen", return_value=_ok_response()):
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_testkey", "--json", "--harness", "codex", "--write-mcp-config"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)  # pure JSON despite the codex status lines
        assert out["status"] == "connected"
        assert not (tmp_path / ".mcp.json").exists()  # codex is command-based
    # ── already-connected re-runs --write-mcp-config (#875 P2) ──
    def test_already_connected_writes_mcp_config_json(self, monkeypatch, tmp_path, capsys):
        _seed_global(tmp_path, {"api_key": "tt_same", "api_url": "https://api.premiselabs.co"})
        with mock.patch("urllib.request.urlopen") as urlopen:
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_same", "--json", "--harness", "claude", "--write-mcp-config"])
        assert rc == 0
        assert not urlopen.called  # still no API call
        # MCP config WAS written despite the short-circuit
        mcp = json.loads((tmp_path / ".mcp.json").read_text())
        assert mcp["mcpServers"]["tortoise"]["type"] == "http"
        assert mcp["mcpServers"]["tortoise"]["headers"]["Authorization"] == "Bearer ${TORTOISE_API_KEY}"
        # stdout stays pure JSON with the FULL shape (not the partial one)
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "connected"
        assert out["already_connected"] is True
        assert out["api_url"] == "https://api.premiselabs.co"
        assert out["mcp"]["endpoint"] == "https://api.premiselabs.co/mcp/"
        assert set(out["mcp"]["configs"]) == {"claude", "codex", "cursor", "pi"}
        assert out["onboarding_prompt_url"] == "https://app.premiselabs.co/skills/tortoise-onboarding/SKILL.md"
        assert out["next_steps"]
        assert out["config_path"] == str(_global_cfg_path(tmp_path))

    def test_already_connected_writes_mcp_config_human(self, monkeypatch, tmp_path, capsys):
        _seed_global(tmp_path, {"api_key": "tt_same", "api_url": "https://api.premiselabs.co"})
        with mock.patch("urllib.request.urlopen") as urlopen:
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_same", "--harness", "claude", "--write-mcp-config"])
        assert rc == 0
        assert not urlopen.called
        out = capsys.readouterr().out
        assert "Already connected" in out
        assert "Wrote MCP config" in out
        assert (tmp_path / ".mcp.json").exists()

    def test_already_connected_mcp_config_force_needed(self, monkeypatch, tmp_path, capsys):
        # Existing tortoise entry → refused without --force, even on the
        # already-connected path — with the JSON error contract on stdout.
        _seed_global(tmp_path, {"api_key": "tt_same", "api_url": "https://api.premiselabs.co"})
        (tmp_path / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"tortoise": {"url": "old"}}}))
        with mock.patch("urllib.request.urlopen") as urlopen:
            rc = self._run(monkeypatch, tmp_path,
                           ["init", "--api-key", "tt_same", "--json", "--harness", "claude", "--write-mcp-config"])
        assert rc == 1
        assert not urlopen.called
        captured = capsys.readouterr()
        assert "already configured" in captured.err
        out = json.loads(captured.out)
        assert out["status"] == "error"
        assert out["error"] == "mcp_config"
        assert '"url": "old"' in (tmp_path / ".mcp.json").read_text()  # untouched

    # ── already-connected (idempotent, no API call) ───────────
    def test_already_connected_same_key(self, monkeypatch, tmp_path, capsys):
        _seed_global(tmp_path, {"api_key": "tt_same", "api_url": "https://api.premiselabs.co"})
        with mock.patch("urllib.request.urlopen") as urlopen:
            rc = self._run(monkeypatch, tmp_path, ["init", "--api-key", "tt_same"])
        assert rc == 0
        assert not urlopen.called  # no API call
        assert "Already connected" in capsys.readouterr().out


class TestInitGlobalCredentialsOptionC:
    """#10656 option (c): init --api-key writes the global store atomically."""

    def _setup(self, monkeypatch, tmp_path):
        home = tmp_path / "home"
        project = tmp_path / "project"
        home.mkdir()
        project.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("TORTOISE_API_URL", "https://api.premiselabs.co")
        monkeypatch.delenv("TORTOISE_API_KEY", raising=False)
        monkeypatch.chdir(project)
        return home, project, home / ".tortoise" / "credentials.json"

    def test_init_writes_global_store_only_and_config_show_reads_it(
            self, monkeypatch, tmp_path, capsys):
        _home, project, global_cfg = self._setup(monkeypatch, tmp_path)
        key = "tt_" + "12" * 16
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok_response(b'{"org_id": "team-c"}')):
            rc = main(["init", "--api-key", key, "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["config_path"] == str(global_cfg)
        assert not (project / ".tortoise").exists()
        assert global_cfg.is_file()
        assert (global_cfg.stat().st_mode & 0o777) == 0o600
        assert (global_cfg.parent.stat().st_mode & 0o777) == 0o700
        assert json.loads(global_cfg.read_text())["api_key"] == key

        rc = main(["config", "show", "--json"])
        assert rc == 0
        cred = json.loads(capsys.readouterr().out)["credential"]
        assert cred["source"] == str(global_cfg)
        assert cred["org_id"] == "team-c"

    def test_legacy_cwd_store_still_wins_and_init_warns_once(
            self, monkeypatch, tmp_path, capsys):
        _home, project, global_cfg = self._setup(monkeypatch, tmp_path)
        legacy = project / ".tortoise"
        old_key = "tt_old"
        legacy.write_text(json.dumps({
            "api_key": old_key, "api_url": "https://legacy.example.test"}))
        new_key = "tt_" + "12" * 16
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok_response(b'{"org_id": "team-c"}')):
            rc = main(["init", "--api-key", new_key, "--json"])
        assert rc == 0
        captured = capsys.readouterr()
        out = json.loads(captured.out)  # warning did not corrupt stdout
        assert out["config_path"] == str(global_cfg)
        err = captured.err
        assert err.count(str(legacy)) == 1
        assert str(global_cfg) in err
        assert "shadows" in err
        # read precedence unchanged: the legacy file still wins for this dir
        path, _cfg, key, _url = _resolve_config_path()
        assert path == legacy and key == old_key
        assert json.loads(legacy.read_text())["api_key"] == old_key
        assert json.loads(global_cfg.read_text())["api_key"] == new_key

    def test_atomic_write_failure_preserves_previous_store(self, monkeypatch, tmp_path, capsys):
        _home, _project, global_cfg = self._setup(monkeypatch, tmp_path)
        old = {"api_key": "tt_old", "api_url": "https://api.premiselabs.co"}
        global_cfg.parent.mkdir(parents=True)
        global_cfg.write_text(json.dumps(old))
        global_cfg.chmod(0o600)
        new_key = "tt_" + "12" * 16
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok_response(b'{"org_id": "team-c"}')), \
             mock.patch("os.replace", side_effect=OSError("read-only fs")):
            rc = main(["init", "--api-key", new_key])
        assert rc == 1
        captured = capsys.readouterr()
        assert new_key not in captured.out + captured.err
        assert json.loads(global_cfg.read_text()) == old
        store_files = list(global_cfg.parent.iterdir())
        assert store_files == [global_cfg]
        assert all((p.stat().st_mode & 0o777) == 0o600 for p in store_files if p.is_file())

    def test_global_flag_remains_accepted_noop(self, monkeypatch, tmp_path, capsys):
        _home, project, global_cfg = self._setup(monkeypatch, tmp_path)
        key = "tt_" + "12" * 16
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok_response(b'{"org_id": "team-c"}')):
            rc = main(["init", "--api-key", key, "--global"])
        assert rc == 0
        assert not (project / ".tortoise").exists()
        assert json.loads(global_cfg.read_text())["api_key"] == key
        assert str(global_cfg) in capsys.readouterr().out
