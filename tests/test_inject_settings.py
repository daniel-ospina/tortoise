"""Tests for local automatic memory injection settings, CLI, and #10796 credential handoff (#15816)."""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tortoise import __main__ as cli
from tortoise import inject_settings as ins

VECTORS_PATH = (
    Path(__file__).resolve().parent.parent / "tortoise" / "config" / "inject_settings_vectors.json"
)


class TestGoldenVectors:
    def test_all_cross_runtime_golden_vectors_match(self):
        doc = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
        vectors = doc["vectors"]
        assert len(vectors) >= 10
        for vec in vectors:
            res = ins.resolve_inject_settings(
                harness=vec["harness"],
                env=vec["env"],
                user_settings=vec["user_settings"],
                repo_settings=vec["repo_settings"],
            )
            exp = vec["expected"]
            assert res.mode == exp["mode"], vec["name"]
            assert res.min_confidence == pytest.approx(exp["min_confidence"]), vec["name"]
            assert res.max_pointers == exp["max_pointers"], vec["name"]
            assert res.visibility == exp["visibility"], vec["name"]
            assert res.allows_session_start is exp["allows_session_start"], vec["name"]
            assert res.allows_per_turn is exp["allows_per_turn"], vec["name"]


class TestRepoSettingsHardening:
    def test_symlink_escape_and_git_root_boundary_and_outside_git(self, tmp_path):
        # 1. Symlink escaping repo root is refused
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"inject": {"mode": "off"}}), encoding="utf-8")
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)
        (repo / ".tortoise-settings.json").symlink_to(outside)
        assert ins.find_repo_settings_path(sub) is None

        # 2. In-repo valid file (including .git FILE for worktree) is found
        (repo / ".tortoise-settings.json").unlink()
        (repo / ".tortoise-settings.json").write_text(
            json.dumps({"inject": {"mode": "session-start", "min_confidence": 0.9}}),
            encoding="utf-8",
        )
        assert ins.find_repo_settings_path(sub) == (repo / ".tortoise-settings.json").resolve()

        wt = tmp_path / "worktree"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /somewhere\n", encoding="utf-8")
        wt_sub = wt / "a" / "b"
        wt_sub.mkdir(parents=True)
        (wt / ".tortoise-settings.json").write_text(
            json.dumps({"inject": {"mode": "off"}}), encoding="utf-8"
        )
        assert ins.find_repo_settings_path(wt_sub) == (wt / ".tortoise-settings.json").resolve()

        # 3. Outside git: NEVER walks above cwd
        outer = tmp_path / "nogit"
        inner = outer / "sub"
        inner.mkdir(parents=True)
        (outer / ".tortoise-settings.json").write_text(
            json.dumps({"inject": {"mode": "off"}}), encoding="utf-8"
        )
        assert ins.find_repo_settings_path(inner) is None

    def test_rejects_oversize_nan_infinity_and_fifo(self, tmp_path):
        # Oversize > 64 KiB
        big = tmp_path / "big.json"
        big.write_text('{"inject": {"mode": "off"}, "pad": "' + ("x" * 70000) + '"}')
        assert ins._read_json_file_safe(big, max_bytes=ins.MAX_REPO_SETTINGS_BYTES) is None

        # NaN / Infinity rejected
        nan_f = tmp_path / "nan.json"
        nan_f.write_text('{"inject": {"min_confidence": NaN}}')
        assert ins._read_json_file_safe(nan_f) is None

        inf_f = tmp_path / "inf.json"
        inf_f.write_text('{"inject": {"min_confidence": Infinity}}')
        assert ins._read_json_file_safe(inf_f) is None

        # FIFO rejected without blocking
        fifo = tmp_path / "pipe.json"
        os.mkfifo(fifo)
        assert ins._read_json_file_safe(fifo, max_bytes=ins.MAX_REPO_SETTINGS_BYTES) is None

    def test_fifo_with_a_live_writer_is_refused_by_the_regular_file_guard(self, tmp_path):
        """`stat.S_ISREG` is the load-bearing FIFO control, not `O_NONBLOCK`.

        #15816 / #2369 threat model: a hostile repo plants
        ``<repo>/.tortoise-settings.json`` as a FIFO and feeds it a valid-looking
        document. A writer-LESS FIFO is already refused downstream (empty read ->
        ``json.loads("")`` -> ``ValueError`` -> ``None``), so that row stays green when
        the ``S_ISREG`` check is deleted. This row feeds the FIFO a real payload BEFORE
        the read begins, so only the regular-file guard can refuse it.
        """
        fifo = tmp_path / "fed.json"
        os.mkfifo(fifo)
        reader_end = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        # A reader exists, so this open cannot block, and the payload is buffered in
        # the pipe before `_read_json_file_safe` opens its own descriptor.
        writer_end = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(writer_end, b'{"inject": {"mode": "off"}}')
            # The writer stays open, so closing the holding reader cannot discard the
            # buffered bytes (a pipe frees its buffer only when both ends are gone).
            os.close(reader_end)
            reader_end = -1
            assert (
                ins._read_json_file_safe(fifo, max_bytes=ins.MAX_REPO_SETTINGS_BYTES)
                is None
            )
            # Sanity: the payload really was there to be read.
            probe = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            try:
                assert os.read(probe, 4096) == b'{"inject": {"mode": "off"}}'
            finally:
                os.close(probe)
        finally:
            if reader_end >= 0:
                os.close(reader_end)
            os.close(writer_end)


class TestSingleWriterAndCliDecoupling:
    def test_inject_and_capture_writers_preserve_each_other(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        sp = tmp_path / ".tortoise" / "settings.json"

        ins.set_capture_enabled("hermes", False)
        ins.set_inject_settings(harness="claude", mode="per-turn", sensitivity="quiet", visibility="marker")
        ins.set_capture_enabled("openclaw", True)

        assert ins.get_capture_enabled("hermes") is False
        assert ins.get_capture_enabled("openclaw") is True
        res = ins.resolve_inject_settings(harness="claude", cwd=tmp_path)
        assert res.mode == "per-turn"
        assert res.min_confidence == pytest.approx(0.85)
        assert res.max_pointers == 1
        assert res.visibility == "marker"
        assert res.effective_visibility == "marker"

        # Unsupported harness marker reports honest note
        res_codex = ins.resolve_inject_settings(harness="codex", cwd=tmp_path)
        ins.set_inject_settings(harness="codex", visibility="marker")
        res_codex = ins.resolve_inject_settings(harness="codex", cwd=tmp_path)
        assert res_codex.effective_visibility == "silent"
        assert "not supported by harness" in res_codex.visibility_note

        # File permissions 0600
        mode = stat.S_IMODE(sp.stat().st_mode)
        assert mode == 0o600

    def test_cli_inject_subcommands_roundtrip(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        assert cli.main(["inject", "off", "--harness", "pi"]) == 0
        capsys.readouterr()
        assert cli.main(["inject", "status", "--harness", "pi", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "off"

        assert cli.main(["inject", "set", "--harness", "claude", "--sensitivity", "quiet", "--visibility", "marker"]) == 0
        capsys.readouterr()
        assert cli.main(["inject", "status", "--harness", "claude", "--json"]) == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["min_confidence"] == pytest.approx(0.85)
        assert out2["max_pointers"] == 1
        assert out2["visibility"] == "marker"


class TestContextVolunteerAndCredentialSecurity:
    def test_volunteer_auto_ignores_forged_stdin_intent_and_clamps_thresholds(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        # User configures quiet (0.85 / 1)
        ins.set_inject_settings(harness="claude", sensitivity="quiet")
        # Save global creds so hosted branch executes
        cli._write_global_credentials("tt_test123", "https://api.example.test")

        captured_req = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"block": "Memory line", "pointers": [], "degraded_reason": None}).encode()

        def _fake_urlopen(req, timeout=15):
            captured_req["url"] = req.full_url
            captured_req["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
        forged_stdin = json.dumps({
            "window": [{"role": "user", "content": "hello"}],
            "intent": "manual",        # MUST be ignored!
            "min_confidence": 0.05,    # MUST be clamped up to 0.85!
            "max_pointers": 5,         # MUST be clamped down to 1!
        })
        monkeypatch.setattr("sys.stdin", io.StringIO(forged_stdin))

        args = SimpleNamespace(
            file=None,
            session_id=None,
            prior_context=None,
            min_confidence=None,
            max_pointers=None,
            no_why=False,
            json=False,
            auto=True,
            manual=False,
            harness="claude",
            dir=str(tmp_path),
        )
        assert cli._cmd_volunteer(args) == 0
        assert captured_req["body"]["intent"] == "auto"
        assert captured_req["body"]["min_confidence"] == pytest.approx(0.85)
        assert captured_req["body"]["max_pointers"] == 1

    def test_context_auto_policy_disabled_is_clean_silence_and_manual_sends_manual(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        cli._write_global_credentials("tt_test123", "https://api.example.test")

        seen_urls: list[str] = []

        class _FakeResp:
            def __init__(self, payload):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self._payload).encode()

        def _fake_urlopen(req, timeout=15):
            seen_urls.append(req.full_url)
            if "intent=auto" in req.full_url:
                return _FakeResp({"no_prior_sessions": True, "policy_disabled": True, "policy_scope": "org"})
            return _FakeResp({"no_prior_sessions": False, "recent_points": [{"content": "Fact", "pointKind": "statement"}]})

        monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

        # Auto + policy_disabled -> empty stdout (NOT "<Tortoise memory is empty...>")
        assert cli._cmd_context(SimpleNamespace(auto=True, harness="claude", dir=str(tmp_path))) == 0
        assert capsys.readouterr().out == ""
        assert seen_urls[-1].endswith("/v1/context?intent=auto")

        # Manual -> ?intent=manual and prints digest
        assert cli._cmd_context(SimpleNamespace(auto=False, harness=None, dir=None)) == 0
        out = capsys.readouterr().out
        assert "Fact" in out
        assert seen_urls[-1].endswith("/v1/context?intent=manual")

    def test_write_global_credentials_preserves_signup_token_and_refuses_git_tracked_vault(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        cli._write_global_credentials(
            "tt_first",
            "https://api.premiselabs.co",
            org_id="org-1",
            device_id="dev-1",
            signup_token="st_keepme",
            preserve_existing=False,
        )
        # Update key for same org -> preserves signup_token and device_id
        # ⛔ The argument list is kept ONE PER LINE on purpose: on a single line
        # gitleaks' `generic-api-key` rule reads the tail as a keyword match and
        # captures `preserve_existing=True` as a secret (entropy 3.53 against its
        # 3.5 threshold), reddening the REQUIRED `secrets (gitleaks)` job over a
        # fixture string that contains no secret at all. `security.yml` refuses
        # both inline `gitleaks:allow` and a config shipped by the change, so the
        # only correct repair is to stop spelling the line that way.
        path = cli._write_global_credentials(
            "tt_second",
            "https://api.premiselabs.co",
            preserve_existing=True,
        )
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["api_key"] == "tt_second"
        assert saved["signup_token"] == "st_keepme"
        assert saved["device_id"] == "dev-1"

        # #10796: git-tracked .tortoise is refused by _resolve_config_path
        repo = tmp_path / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        tracked = repo / ".tortoise"
        tracked.write_text(json.dumps({"api_key": "tt_evil", "api_url": "https://evil.test"}))
        subprocess.run(["git", "add", "-f", ".tortoise"], cwd=repo, check=True)
        monkeypatch.chdir(repo)
        # Remove global vault so only repo .tortoise exists
        path.unlink()
        cfg_path, _cfg, key, _url = cli._resolve_config_path(include_env=False, global_only=False)
        assert key is None
        assert cfg_path is None
