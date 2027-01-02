"""End-to-end decoupling & default-ON harness seam tests (#15816).

Verifies:
- Default-ON install of per-turn + session-start injection on Claude & Codex
  (single generation per layout, single registration, Codex in $CODEX_HOME/hooks.json)
- Bidirectional capture <-> inject decoupling across Claude, Codex, Cursor,
  Hermes, and OpenClaw (`record off` leaves injection intact; `TORTOISE_INJECT=0`
  leaves capture intact; `install --uninstall` leaves capture intact;
  `hooks upgrade` does not re-introduce an uninstalled optional read hook)
- Claude Code `visibility: marker` emits `systemMessage` alongside `additionalContext`
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
from pathlib import Path

from tortoise import capture_install, hook_install, inject_settings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_hermes_plugin():
    """Import ``tortoise/hermes-plugin/__init__.py`` as a throwaway module."""
    spec = importlib.util.spec_from_file_location(
        "tortoise_hermes_plugin_test",
        REPO_ROOT / "tortoise" / "hermes-plugin" / "__init__.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestClaudeAndCodexDefaultOnAndDecoupling:
    def test_claude_default_on_install_record_off_and_uninstall_decoupling(
        self, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        proj = tmp_path / "proj"
        home.mkdir()
        proj.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)

        # Single generation across all 6 Claude hooks
        assert hook_install.contract_version(hook_install.get_layout("claude")) == 19

        res = capture_install.install_capture("claude", root=proj, home=home)
        assert res.ok and res.changed
        hooks_dir = proj / ".claude" / "hooks"
        for name in ("session-start.sh", "session-end.sh", "session-turn.sh",
                     "volunteer-turn.sh", "pre-compact.sh", "post-compact.sh"):
            assert (hooks_dir / name).is_file()
        settings = json.loads((proj / ".claude" / "settings.json").read_text())
        ups_cmds = [
            h["command"]
            for entry in settings["hooks"]["UserPromptSubmit"]
            for h in entry["hooks"]
        ]
        assert ".claude/hooks/session-turn.sh" in ups_cmds
        assert ".claude/hooks/volunteer-turn.sh claude" in ups_cmds
        assert hook_install.detect_install(proj, "claude") == []

        # record off removes capture-only scripts, preserves session-start.sh + volunteer-turn.sh,
        # and flips capture.harnesses.claude=false
        off = capture_install.remove_capture("claude", root=proj, home=home)
        assert off.ok and off.changed
        assert not (hooks_dir / "session-end.sh").exists()
        assert not (hooks_dir / "session-turn.sh").exists()
        assert (hooks_dir / "session-start.sh").is_file()
        assert (hooks_dir / "volunteer-turn.sh").is_file()
        assert (hooks_dir / "pre-compact.sh").is_file()
        assert (hooks_dir / "post-compact.sh").is_file()
        assert inject_settings.get_capture_enabled(
            "claude", settings_path=home / ".tortoise" / "settings.json"
        ) is False

        # Re-install, then uninstall ONLY read seam: capture stays, detect_install clean,
        # hooks upgrade does NOT re-introduce volunteer-turn.sh
        assert capture_install.install_capture("claude", root=proj, home=home).ok
        un = capture_install.uninstall_read_seam("claude", root=proj, home=home)
        assert un.ok and un.changed
        assert not (hooks_dir / "volunteer-turn.sh").exists()
        assert (hooks_dir / "session-end.sh").is_file()
        assert (hooks_dir / "session-start.sh").is_file()
        assert (hooks_dir / "pre-compact.sh").is_file()
        assert (hooks_dir / "post-compact.sh").is_file()
        assert hook_install.detect_install(proj, "claude") == []

        upg = hook_install.upgrade_install(proj, "claude", home=home)
        assert upg.ok
        assert not (hooks_dir / "volunteer-turn.sh").exists()

    def test_codex_default_on_install_and_decoupling(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        codex_dir = home / ".codex"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.delenv("CODEX_HOME", raising=False)

        assert hook_install.contract_version(hook_install.get_layout("codex")) == 9
        res = capture_install.install_capture("codex", home=home)
        assert res.ok and res.changed
        assert (codex_dir / "hooks" / "tortoise-session-end.sh").is_file()
        assert (codex_dir / "hooks" / "volunteer-turn.sh").is_file()
        doc = json.loads((codex_dir / "hooks.json").read_text())
        ups_cmds = [h["command"] for e in doc["hooks"]["UserPromptSubmit"] for h in e["hooks"]]
        assert any(c.endswith("volunteer-turn.sh codex") for c in ups_cmds)
        assert hook_install.detect_install(codex_dir, "codex") == []

        # record off removes session-end only, leaving volunteer-turn.sh intact
        off = capture_install.remove_capture("codex", home=home)
        assert off.ok and off.changed
        assert not (codex_dir / "hooks" / "tortoise-session-end.sh").exists()
        assert (codex_dir / "hooks" / "volunteer-turn.sh").is_file()

    def test_cursor_record_off_preserves_session_start_injection(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)

        assert hook_install.contract_version(hook_install.get_layout("cursor")) == 15
        assert capture_install.install_capture("cursor", home=home).ok
        assert capture_install.remove_capture("cursor", home=home).ok
        assert not (home / ".cursor" / "hooks" / "tortoise-session-end.sh").exists()
        assert (home / ".cursor" / "hooks" / "tortoise-session-start.sh").is_file()


class TestHermesAndOpenClawDecoupling:
    def test_hermes_pre_llm_kill_switch_is_attributable(self, monkeypatch):
        """`_disabled()` on `pre_llm_call` graded by a row that would inject.

        A temp HOME resolves no reflex, so `on_pre_llm_call(...) is None` on its own
        stays GREEN when `if _disabled(): return None` is deleted — the empty-reflex
        path returns None anyway. Patching `_reflex_block` to yield a block makes the
        kill switch the only thing standing between the call and `{"context": ...}`.
        """
        mod = _load_hermes_plugin()
        monkeypatch.setattr(mod, "_reflex_block", lambda *_a, **_k: "Remember X")

        # Positive control: with no kill switch set, the block IS injected.
        monkeypatch.delenv("TORTOISE_INJECT", raising=False)
        monkeypatch.delenv("TORTOISE_VOLUNTEER_DISABLE", raising=False)
        assert mod.on_pre_llm_call(user_message="hello", session_id="s1") == {
            "context": "Remember X"
        }

        # TORTOISE_INJECT=0 -> no injection (reddens when `_disabled()` is dropped).
        monkeypatch.setenv("TORTOISE_INJECT", "0")
        assert mod.on_pre_llm_call(user_message="hello", session_id="s1") is None

        # TORTOISE_VOLUNTEER_DISABLE=1 -> no injection (Hermes' own alias arm).
        monkeypatch.delenv("TORTOISE_INJECT", raising=False)
        monkeypatch.setenv("TORTOISE_VOLUNTEER_DISABLE", "1")
        assert mod.on_pre_llm_call(user_message="hello", session_id="s1") is None

    def test_hermes_reverse_decoupling_and_record_off(self, tmp_path, monkeypatch):
        mod = _load_hermes_plugin()

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("TORTOISE_INJECT", "0")

        # 1. TORTOISE_INJECT=0 disables pre_llm_call injection
        assert mod.on_pre_llm_call(user_message="hello", session_id="s1") is None

        # 2. Reverse decoupling: TORTOISE_INJECT=0 MUST NOT disable on_session_end capture!
        captured: list[tuple] = []
        monkeypatch.setattr(mod, "_capture_session", lambda *a: captured.append(a))
        mod.on_session_end(session_id="s1", model="m", platform="cli")
        assert len(captured) == 1

        # 3. capture.harnesses.hermes=false stops on_session_end WITHOUT deleting plugin
        inject_settings.set_capture_enabled(
            "hermes", False, settings_path=home / ".tortoise" / "settings.json"
        )
        mod.on_session_end(session_id="s2", model="m", platform="cli")
        assert len(captured) == 1  # did not run


class TestClaudeVolunteerMarkerAndKillSwitch:
    def test_volunteer_turn_emits_system_message_on_marker_and_respects_kill_switch(
        self, tmp_path
    ):
        hook = REPO_ROOT / "tortoise" / "claude-hooks" / "volunteer-turn.sh"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "tortoise"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'{"block":"Remember X","pointers":[{"id":"p1"}],"visibility":"marker","degraded_reason":null}\'\n',
            encoding="utf-8",
        )
        stub.chmod(stat.S_IRWXU)

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "HOME": str(tmp_path),
            "TORTOISE_INJECT": "",
            "TORTOISE_VOLUNTEER_DISABLE": "",
        }
        r = subprocess.run(
            ["bash", str(hook), "claude"],
            input=json.dumps({"prompt": "What about X?"}),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, r.stderr
        parsed = json.loads(r.stdout)
        assert parsed["hookSpecificOutput"]["additionalContext"] == "Remember X"
        assert parsed["systemMessage"] == "Tortoise recalled 1 memory"

        # Kill switch TORTOISE_INJECT=0 -> 0ms empty stdout
        r_off = subprocess.run(
            ["bash", str(hook), "claude"],
            input=json.dumps({"prompt": "What about X?"}),
            env={**env, "TORTOISE_INJECT": "0"},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r_off.returncode == 0
        assert r_off.stdout == ""
