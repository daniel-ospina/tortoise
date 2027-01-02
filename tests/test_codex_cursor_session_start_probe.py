"""#16781 — SessionStart install-probe hooks for Codex and Cursor.

Coarse behavioural coverage for the two new registrations and the shipped
hooks:

1. ``tortoise install codex`` / ``install_capture("codex")`` writes both the
   POSIX and Windows SessionStart scripts and registers the nested matcher-group
   entry in ``$CODEX_HOME/hooks.json`` (with Codex's ``commandWindows`` override
   naming ``powershell.exe -NoProfile -ExecutionPolicy Bypass -File``), without
   disturbing the existing SessionEnd/UserPromptSubmit entries; re-running is a
   no-op and the drift detector stays clean.
2. ``install_capture("cursor")`` registers the flat ``sessionStart`` object
   with ``version: 1`` idempotently; ``record off`` keeps the injection script
   and gates the probe through ``capture.harnesses.cursor=false``.
3. Both shipped hooks fire ``session probe --harness <h>`` carrying ONLY the
   harness (no conversation content from the stdin payload), exit 0, and never
   leak probe output onto stdout; Cursor keeps emitting its native
   ``additional_context`` contract.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from tortoise import hook_install
from tortoise.capture_install import install_capture, remove_capture

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_START = REPO_ROOT / "tortoise" / "codex-hooks" / "session-start.sh"
CODEX_START_PS1 = REPO_ROOT / "tortoise" / "codex-hooks" / "session-start.ps1"
CURSOR_START = REPO_ROOT / "tortoise" / "cursor-hooks" / "session-start.sh"

SECRET = "SECRET-CONVERSATION-CONTENT-DO-NOT-SEND"


def _wait_for(predicate, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _fake_tortoise(bindir: Path, log: Path, *, digest: str = "") -> None:
    """A `tortoise` that logs each invocation as delimited blocks."""
    bindir.mkdir(parents=True, exist_ok=True)
    payload = bindir.parent / "digest.txt"
    payload.write_text(digest, encoding="utf-8")
    script = bindir / "tortoise"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "BEGIN\\n" >> {log}\n'
        f'printf "%s\\n" "$@" >> {log}\n'
        f'printf "END\\n" >> {log}\n'
        'if [ "$1" = "context" ]; then cat "' + str(payload) + '"; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def _python3_shim(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    shim = bindir / "python3"
    if not shim.exists():
        shim.symlink_to(sys.executable)


def _log_blocks(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    blocks, cur = [], None
    for line in log.read_text(encoding="utf-8").splitlines():
        if line == "BEGIN":
            cur = []
        elif line == "END":
            if cur is not None:
                blocks.append(cur)
            cur = None
        elif cur is not None:
            cur.append(line)
    return blocks


def _bare_tool_path(bindir: Path) -> Path:
    """A PATH with the shell utilities the hooks need, but no `tortoise`."""
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in ("cat", "tr", "head", "mkdir", "date", "dirname", "sed",
                 "basename", "rm", "env", "mktemp", "sleep", "awk", "grep",
                 "cut", "nohup", "sort", "uniq", "wc", "ls", "pwd", "chmod",
                 "cp", "mv", "bash", "python3"):
        real = shutil.which(tool)
        if real and not (bindir / tool).exists():
            (bindir / tool).symlink_to(real)
    return bindir


def _run_hook(hook: Path, stdin_json: str, *, home: Path, path: str,
              extra_env: dict[str, str] | None = None):
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {
        "HOME": str(home),
        "PATH": path,
        "TMPDIR": str(home / "tmp"),
        "TORTOISE_SRC_DIR": str(home / "no-checkout"),
        "TORTOISE_IMPORT_RECEIPT_DIR": str(home / "state" / "import-receipts"),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["/bin/bash", str(hook)], input=stdin_json, text=True,
        capture_output=True, env=env, timeout=30)


# ── registration ──────────────────────────────────────────────────────────


def test_codex_install_registers_session_start_posix_and_windows_idempotently(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("CODEX_HOME", raising=False)

    res = install_capture("codex", home=home)
    assert res.ok, res.error

    root = home / ".codex"
    doc = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    start_entries = doc["hooks"]["SessionStart"]
    assert len(start_entries) == 1
    (inner,) = start_entries[0]["hooks"]
    assert "matcher" not in start_entries[0], (
        "Codex's nested shape uses a bare matcher group without `matcher`")
    assert inner["type"] == "command"
    sh = root / "hooks" / "tortoise-session-start.sh"
    ps1 = root / "hooks" / "tortoise-session-start.ps1"
    assert inner["command"] == str(sh), inner
    assert os.path.isabs(inner["command"])
    assert sh.read_bytes() == CODEX_START.read_bytes()
    assert ps1.read_bytes() == CODEX_START_PS1.read_bytes()
    assert inner["commandWindows"] == (
        'powershell.exe -NoProfile -ExecutionPolicy Bypass -File '
        f'"{ps1}"'), inner
    # The existing SessionEnd hook is still registered and untouched.
    assert doc["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == str(
        root / "hooks" / "tortoise-session-end.sh")
    assert hook_install.detect_install(root, "codex") == []

    again = install_capture("codex", home=home)
    assert again.ok and again.changed is False, again.actions
    doc2 = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    assert len(doc2["hooks"]["SessionStart"]) == 1
    assert hook_install.upgrade_install(root, "codex").actions == []


def test_cursor_install_registers_session_start_flat_idempotently(
        tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)

    assert install_capture("cursor", home=home).ok
    root = home / ".cursor"
    doc = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    assert doc["version"] == 1
    assert set(doc["hooks"]) == {"sessionStart", "sessionEnd", "postToolUse", "preCompact"}
    entry = doc["hooks"]["sessionStart"][0]
    assert "hooks" not in entry and "matcher" not in entry, entry
    assert entry["command"] == str(root / "hooks" / "tortoise-session-start.sh")
    assert (root / "hooks" / "tortoise-session-start.sh").read_bytes() == (
        CURSOR_START.read_bytes())
    assert hook_install.detect_install(root, "cursor") == []

    again = install_capture("cursor", home=home)
    assert again.ok and again.changed is False, again.actions
    doc2 = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
    assert len(doc2["hooks"]["sessionStart"]) == 1

    # record off keeps the injection half on disk but gates the probe off.
    off = remove_capture("cursor", home=home)
    assert off.ok, off.error
    assert (root / "hooks" / "tortoise-session-start.sh").is_file()
    assert json.loads((root / "hooks.json").read_text())[
        "hooks"]["sessionStart"]
    settings = json.loads(
        (home / ".tortoise" / "settings.json").read_text())
    assert settings["capture"]["harnesses"]["cursor"] is False
    # ...and install / record on re-arms it.
    assert install_capture("cursor", home=home).ok
    settings = json.loads(
        (home / ".tortoise" / "settings.json").read_text())
    assert settings["capture"]["harnesses"]["cursor"] is True


def test_codex_ps1_companion_needs_no_exec_bit(tmp_path, monkeypatch):
    """The Windows companion runs via `powershell.exe -File`, never executed
    directly, so a missing POSIX exec bit is not drift.

    Simulated by clearing the exec bits on the installed `.ps1` — Windows
    `st_mode` carries none and `os.chmod` cannot set them. `detect_install`
    must stay clean and re-install must be a no-op, not an endless
    "restored the exec bit" loop."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert install_capture("codex", home=home).ok
    root = home / ".codex"
    ps1 = root / "hooks" / "tortoise-session-start.ps1"
    os.chmod(ps1, 0o644)

    assert hook_install.detect_install(root, "codex") == []
    again = install_capture("codex", home=home)
    assert again.ok and again.changed is False, again.actions
    assert not (ps1.stat().st_mode & 0o111)


def test_windows_ps1_companion_declares_the_same_contract_and_probe():
    text = CODEX_START_PS1.read_text(encoding="utf-8")
    assert text.startswith("# tortoise-hook-version: 9\n")
    assert hook_install.read_hook_version(CODEX_START_PS1) == 9
    # Assert against EXECUTABLE lines only: the header comments also mention
    # the payload, endpoint and credential names, so a substring check over
    # the whole file stays green even when the body sends the wrong harness
    # or endpoint.
    code = "\n".join(
        line for line in text.splitlines()
        if not line.lstrip().startswith("#"))
    assert '{"harness":"codex"}' in code
    assert "/v1/sessions/install-probe" in code
    assert "$env:TORTOISE_API_KEY" in code
    assert "credentials.json" in code
    assert "$apiUrl = $env:TORTOISE_API_URL" in code, (
        "an env key must take its URL from the env (co-source #2369 D1.1)")
    assert "$apiUrl = [string]$cred.api_url" in code, (
        "a FILE-sourced key must take its URL from the SAME file")
    assert "if (-not $apiUrl -and $cred.api_url)" not in code, (
        "an env-supplied URL must never redirect a stored key")
    assert "exit 0" in code
    assert SECRET not in code


# ── behaviour ─────────────────────────────────────────────────────────────


def test_codex_session_start_fires_probe_without_conversation_content(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _fake_tortoise(bindir, log)
    payload = json.dumps({
        "hook_event_name": "SessionStart",
        "session_id": "s-codex-1",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": str(tmp_path),
        "source": "startup",
        "content": SECRET,
    })

    proc = _run_hook(CODEX_START, payload, home=home,
                     path=f"{bindir}:/usr/bin:/bin")

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", (
        "Codex treats stdout as developer context; the probe half injects "
        "nothing and must print nothing")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        blocks = _log_blocks(log)
        if any(b[:2] == ["session", "probe"] for b in blocks):
            break
        time.sleep(0.05)
    blocks = _log_blocks(log)
    probe = [b for b in blocks if b[:2] == ["session", "probe"]]
    assert probe == [["session", "probe", "--harness", "codex"]], (
        f"expected exactly the install probe with harness codex, got {blocks}")
    assert SECRET not in log.read_text(encoding="utf-8")


def test_codex_session_start_is_fail_open_when_no_reflex_resolves(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    hook = home / ".codex" / "hooks" / "session-start.sh"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(CODEX_START.read_bytes())
    hook.chmod(0o755)
    bindir = _bare_tool_path(tmp_path / "bare-bin")
    payload = json.dumps({"hook_event_name": "SessionStart",
                          "session_id": "s-codex-2", "content": SECRET})

    proc = _run_hook(hook, payload, home=home, path=str(bindir))

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""
    crumb = home / "state" / "capture-errors" / "codex-install.json"
    assert _wait_for(crumb.is_file), "an inert probe install must leave evidence"
    record = json.loads(crumb.read_text(encoding="utf-8"))
    assert record["harness"] == "codex"
    assert record["kind"] == "install-inert"
    assert SECRET not in crumb.read_text(encoding="utf-8")


def test_cursor_session_start_fires_probe_and_keeps_injection_contract(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    hook = home / ".cursor" / "hooks" / "tortoise-session-start.sh"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(CURSOR_START.read_bytes())
    hook.chmod(0o755)
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _fake_tortoise(bindir, log, digest="# Tortoise memory\n- point/pt_1\n")
    _python3_shim(bindir)
    payload = json.dumps({"session_id": "c-1", "composer_mode": "agent",
                          "content": SECRET})

    proc = _run_hook(hook, payload, home=home,
                     path=f"{bindir}:/usr/bin:/bin")

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "additional_context": "# Tortoise memory\n- point/pt_1"}
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        blocks = _log_blocks(log)
        if any(b[:2] == ["session", "probe"] for b in blocks):
            break
        time.sleep(0.05)
    blocks = _log_blocks(log)
    probe = [b for b in blocks if b[:2] == ["session", "probe"]]
    assert probe == [["session", "probe", "--harness", "cursor"]], blocks
    assert any(b and b[0] == "context" for b in blocks), blocks
    assert SECRET not in log.read_text(encoding="utf-8")


def test_cursor_probe_is_gated_off_by_record_off_settings_but_injection_runs(
        tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    hook = home / ".cursor" / "hooks" / "tortoise-session-start.sh"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(CURSOR_START.read_bytes())
    hook.chmod(0o755)
    settings = home / ".tortoise" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(
        {"capture": {"harnesses": {"cursor": False}}}), encoding="utf-8")
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _fake_tortoise(bindir, log, digest="# memory\n")
    _python3_shim(bindir)
    payload = json.dumps({"session_id": "c-gated", "content": SECRET})

    proc = _run_hook(hook, payload, home=home,
                     path=f"{bindir}:/usr/bin:/bin")

    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"additional_context": "# memory"}
    time.sleep(0.5)
    blocks = _log_blocks(log)
    assert any(b and b[0] == "context" for b in blocks), blocks
    assert not any(b[:2] == ["session", "probe"] for b in blocks), (
        "capture.harnesses.cursor=false must keep the install probe off")
    assert SECRET not in log.read_text(encoding="utf-8")


def test_cursor_probe_gate_fails_closed_when_no_interpreter_can_read_settings(
        tmp_path):
    """Unreadable settings gate -> probe stays OFF (#16787).

    When settings.json exists but no interpreter resolves, the user's
    `record off --harness cursor` cannot be confirmed. Failing open there fired
    the install probe past an explicit opt-out; the gate must fail closed.
    """
    home = tmp_path / "home"
    home.mkdir()
    hook = home / ".cursor" / "hooks" / "tortoise-session-start.sh"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(CURSOR_START.read_bytes())
    hook.chmod(0o755)
    settings = home / ".tortoise" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(
        {"capture": {"harnesses": {"cursor": False}}}), encoding="utf-8")
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _fake_tortoise(bindir, log, digest="# memory\n")
    _bare_tool_path(bindir)
    (bindir / "python3").unlink()
    payload = json.dumps({"session_id": "c-nopy", "content": SECRET})

    proc = _run_hook(hook, payload, home=home, path=str(bindir))

    assert proc.returncode == 0, proc.stderr
    time.sleep(0.5)
    blocks = _log_blocks(log)
    assert any(b and b[0] == "context" for b in blocks), blocks
    assert not any(b[:2] == ["session", "probe"] for b in blocks), (
        "an unreadable settings gate must fail closed, not fire the probe")


def test_cursor_probe_gate_fails_closed_on_malformed_settings(tmp_path):
    """A malformed settings.json cannot confirm an opt-out -> probe stays OFF."""
    home = tmp_path / "home"
    home.mkdir()
    hook = home / ".cursor" / "hooks" / "tortoise-session-start.sh"
    hook.parent.mkdir(parents=True)
    hook.write_bytes(CURSOR_START.read_bytes())
    hook.chmod(0o755)
    settings = home / ".tortoise" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{not valid json", encoding="utf-8")
    bindir = tmp_path / "bin"
    log = tmp_path / "argv.log"
    _fake_tortoise(bindir, log, digest="# memory\n")
    _python3_shim(bindir)
    payload = json.dumps({"session_id": "c-bad-settings", "content": SECRET})

    proc = _run_hook(hook, payload, home=home,
                     path=f"{bindir}:/usr/bin:/bin")

    assert proc.returncode == 0, proc.stderr
    time.sleep(0.5)
    blocks = _log_blocks(log)
    assert not any(b[:2] == ["session", "probe"] for b in blocks), (
        "an unreadable settings gate must fail closed, not fire the probe")
