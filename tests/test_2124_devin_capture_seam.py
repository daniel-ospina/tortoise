"""End-to-end verification of Devin CLI two-way hook-spool capture + parse_devin (#2124).

Grades the real shipped artifacts:
1. `tortoise install devin` registers both `UserPromptSubmit` (`volunteer-turn.sh devin`)
   and `Stop` (`devin-hooks/capture-stop.sh`) in `.devin/hooks.v1.json` without a
   `"hooks"` wrapper, preserves foreign hooks, heals stale `capture-stop.sh` paths,
   and keeps `--uninstall` scoped to removing the read hook.
2. Executing `volunteer-turn.sh devin` (`UserPromptSubmit`) + `capture-stop.sh` (`Stop`)
   writes both sides of a multi-turn session into one `0o600` per-session JSONL spool
   file, emits ZERO stdout from `Stop`, respects `TORTOISE_CAPTURE=0`, and preserves
   capture when `TORTOISE_INJECT=0` (bidirectional decoupling).
3. `parse_devin` / `parse_transcript(..., "devin")` groups by `session_id`, orders
   turns stably by timestamp, and deduplicates consecutive identical `(prompt_id, role, text)`
   Stop retries.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from tortoise.session_import import PARSERS, parse_devin, parse_transcript

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_VOL_HOOK = _REPO_ROOT / "tortoise" / "claude-hooks" / "volunteer-turn.sh"
_STOP_HOOK = _REPO_ROOT / "tortoise" / "devin-hooks" / "capture-stop.sh"
_PY = sys.executable


def _run(argv, env, cwd: str | None = None):
    return subprocess.run(
        [_PY, "-m", "tortoise", *argv],
        env=env,
        cwd=cwd or str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_install_devin_registers_stop_capture_merges_heals_and_keeps_uninstall_decoupled(tmp_path):
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    proj = tmp_path / "proj"
    proj.mkdir()

    # Pre-existing foreign Stop hook must survive install & uninstall.
    target = proj / ".devin" / "hooks.v1.json"
    target.parent.mkdir(parents=True)
    target.write_text(
        json.dumps(
            {
                "Stop": [
                    {"hooks": [{"type": "command", "command": "./custom-stop.sh"}]}
                ]
            }
        ),
        encoding="utf-8",
    )

    r1 = _run(["install", "devin", "--dir", str(proj)], env)
    assert r1.returncode == 0, r1.stderr
    cfg = json.loads(target.read_text(encoding="utf-8"))
    assert "hooks" not in cfg
    assert len(cfg["UserPromptSubmit"]) == 1
    assert cfg["UserPromptSubmit"][0]["hooks"][0]["command"].endswith("volunteer-turn.sh devin")
    stop_cmds = [h["command"] for e in cfg["Stop"] for h in e["hooks"]]
    assert "./custom-stop.sh" in stop_cmds
    assert any(c.endswith("capture-stop.sh") for c in stop_cmds)

    # Idempotent reinstall does not duplicate Stop or UserPromptSubmit.
    r2 = _run(["install", "devin", "--dir", str(proj)], env)
    assert r2.returncode == 0, r2.stderr
    cfg2 = json.loads(target.read_text(encoding="utf-8"))
    assert len(cfg2["Stop"]) == 2
    assert len(cfg2["UserPromptSubmit"]) == 1

    # Stale relocated capture-stop.sh path is repaired in place.
    cfg2["Stop"][1]["hooks"][0]["command"] = "/vanished/old/capture-stop.sh"
    target.write_text(json.dumps(cfg2), encoding="utf-8")
    r_heal = _run(["install", "devin", "--dir", str(proj)], env)
    assert r_heal.returncode == 0, r_heal.stderr
    healed = json.loads(target.read_text(encoding="utf-8"))
    assert healed["Stop"][1]["hooks"][0]["command"].endswith("devin-hooks/capture-stop.sh")
    assert Path(healed["Stop"][1]["hooks"][0]["command"]).exists()

    # Uninstall removes BOTH halves this installer wrote (read hook + Stop
    # capture) while leaving the foreign Stop hook in place.
    r_un = _run(["install", "devin", "--dir", str(proj), "--uninstall"], env)
    assert r_un.returncode == 0, r_un.stderr
    after = json.loads(target.read_text(encoding="utf-8"))
    assert "UserPromptSubmit" not in after
    stop_after = [h["command"] for e in after["Stop"] for h in e["hooks"]]
    assert stop_after == ["./custom-stop.sh"], stop_after

    # Uninstall is idempotent and never leaves our Stop hook behind alone.
    r_un2 = _run(["install", "devin", "--dir", str(proj), "--uninstall"], env)
    assert r_un2.returncode == 0, r_un2.stderr
    assert [h["command"] for e in json.loads(target.read_text())["Stop"]
            for h in e["hooks"]] == ["./custom-stop.sh"]


def test_devin_hooks_spool_both_turns_with_0600_and_bidirectional_decoupling(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    spool_dir = tmp_path / "spool"
    env = {
        **os.environ,
        "HOME": str(home),
        "TORTOISE_DEVIN_SPOOL_DIR": str(spool_dir),
        "TORTOISE_INJECT": "0",  # Injection OFF must still spool Devin user turns!
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }

    # Turn 1 user prompt via volunteer-turn.sh devin (with TORTOISE_INJECT=0).
    u1 = subprocess.run(
        ["bash", str(_VOL_HOOK), "devin"],
        input=json.dumps(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "devin-sess-42",
                "prompt_id": "p-1",
                "prompt": "Refactor the connection pool.",
            }
        ),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert u1.returncode == 0, u1.stderr
    assert u1.stdout == ""  # TORTOISE_INJECT=0 suppresses injection output

    # Turn 1 assistant reply via capture-stop.sh (plus a duplicate Stop retry).
    stop_payload = json.dumps(
        {
            "hook_event_name": "Stop",
            "session_id": "devin-sess-42",
            "prompt_id": "p-1",
            "stop_hook_active": False,
            "last_assistant_message": "Refactored the connection pool with bounded retries.",
        }
    )
    for _ in range(2):
        a1 = subprocess.run(
            ["bash", str(_STOP_HOOK)],
            input=stop_payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert a1.returncode == 0, a1.stderr
        assert a1.stdout == ""  # Stop hook must never emit stdout

    files = list(spool_dir.glob("*.jsonl"))
    assert len(files) == 1
    spool_file = files[0]
    mode = stat.S_IMODE(spool_file.stat().st_mode)
    assert mode == 0o600, oct(mode)

    # Parse spool via parse_devin and parse_transcript; duplicate retry collapsed.
    turns = parse_transcript(spool_file, "devin")
    assert turns == [
        {"role": "user", "content": "Refactor the connection pool."},
        {
            "role": "assistant",
            "content": "Refactored the connection pool with bounded retries.",
        },
    ]
    assert "devin" in PARSERS

    # TORTOISE_CAPTURE=0 must suppress spooling completely.
    cap_off_env = {**env, "TORTOISE_CAPTURE": "0"}
    subprocess.run(
        ["bash", str(_STOP_HOOK)],
        input=json.dumps(
            {
                "hook_event_name": "Stop",
                "session_id": "devin-sess-42",
                "prompt_id": "p-2",
                "last_assistant_message": "Should not be captured.",
            }
        ),
        env=cap_off_env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    # ~/.tortoise/settings.json capture.harnesses.devin=false suppresses both
    # hooks' spooling (the per-harness off switch).
    settings_path = home / ".tortoise" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(
        {"capture": {"harnesses": {"devin": False}}}), encoding="utf-8")
    for argv, payload in (
        (["bash", str(_STOP_HOOK)], {
            "hook_event_name": "Stop", "session_id": "devin-sess-42",
            "prompt_id": "p-3", "last_assistant_message": "Nope."}),
        ([ "bash", str(_VOL_HOOK), "devin" ], {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "devin-sess-42", "prompt_id": "p-3",
            "prompt": "Nope."}),
    ):
        subprocess.run(argv, input=json.dumps(payload), env=env,
                       check=True, capture_output=True, text=True, timeout=30)

    # Malformed lines are tolerated, including a non-string role (would raise
    # TypeError if compared unhashable against the role allow-list).
    with spool_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"session_id": "devin-sess-42", "role": ["user"],
                             "text": "corrupt"}) + "\n")
    assert parse_devin(spool_file) == turns


def test_uninstall_preserves_a_foreign_live_capture_stop_hook(tmp_path):
    """Ownership is positive (#2383): another tool's live capture-stop.sh at a
    different path must survive `install devin --uninstall`."""
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "TORTOISE_SECRET_PEPPER": "test-static-pepper",
    }
    proj = tmp_path / "proj"
    target = proj / ".devin" / "hooks.v1.json"
    target.parent.mkdir(parents=True)
    foreign = tmp_path / "vendor" / "capture-stop.sh"
    foreign.parent.mkdir()
    foreign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    doc = {"Stop": [{"hooks": [{"type": "command",
                                "command": str(foreign)}]}]}
    target.write_text(json.dumps(doc), encoding="utf-8")

    r = _run(["install", "devin", "--dir", str(proj), "--uninstall"], env)
    assert r.returncode == 0, r.stderr
    after = json.loads(target.read_text(encoding="utf-8"))
    assert after == doc, after


def test_devin_is_in_the_session_harness_vocabulary():
    """`sessions import --harness devin` POSTs this value verbatim, so both the
    server vocabulary and its spool mirror must accept it (a 422 is permanent)."""
    from tortoise.capture_spool import SESSION_HARNESSES
    from tortoise.hosted_api import _SESSION_HARNESS_VALUES

    assert "devin" in _SESSION_HARNESS_VALUES
    assert "devin" in SESSION_HARNESSES


def test_pyproject_ships_devin_hooks():
    toml_text = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "devin-hooks/*.sh" in toml_text
    assert _STOP_HOOK.is_file()
    assert os.access(_STOP_HOOK, os.X_OK)
